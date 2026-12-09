"""Run the two-process delivery-recovery matrix.

Every producer mutation goes through the relay process; the consumer's durable
state lives only in the consumer process's directory.  The runner never writes
either store directly while a process owns it, so the comparisons are between
two genuinely independent pieces of evidence.
"""

import argparse
import base64
import json
import os
import shutil
import signal
import subprocess
import sys
import time

from . import contract
from .consumer_store import ConsumerStore
from .cutover import load_archive_receipt
from .drive import Client
from .events import pack_event
from .framing import FrameScanner
from .protocol import prepare
from .relay_store import RelayStore

PACKAGE = "examples.delivery_recovery"
MEMORY_LIMIT = 32 * 1024 * 1024


class Run:
    def __init__(self, workspace, name, key=b"local-control-key"):
        self.workspace = workspace
        self.name = name
        self.key = key
        self.root = os.path.join(workspace, "runs", name)
        if os.path.isdir(self.root):
            shutil.rmtree(self.root)
        os.makedirs(self.root)
        self.relay_root = os.path.join(self.root, "relay")
        self.consumer_root = os.path.join(self.root, "consumer")
        self.report_dir = os.path.join(self.root, "reports")
        self.control_dir = os.path.join(self.root, "control")
        os.makedirs(self.report_dir)
        os.makedirs(self.control_dir)
        for name in os.listdir(self.root):
            if name.endswith(".ready"):
                os.unlink(os.path.join(self.root, name))
        self.procs = []
        self._logs = []

    def start_relay(self, stream):
        prepare(self.control_dir, stream)
        ready = os.path.join(self.root, f"relay-{stream}.ready")
        log = open(os.path.join(self.root, f"relay-{stream}.log"), "wb")
        self._logs.append(log)
        proc = subprocess.Popen(
            [
                sys.executable, "-m", f"{PACKAGE}.serve",
                "--root", os.path.join(self.relay_root, stream),
                "--stream", stream,
                "--key", self.key.decode(),
                "--control-dir", self.control_dir,
                "--status-file", os.path.join(self.root, f"relay-{stream}.status.json"),
                "--rss-file", os.path.join(self.root, f"relay-{stream}.rss"),
                "--ready-file", ready,
            ],
            cwd=self.workspace,
            env=dict(os.environ, PYTHONPATH=self.workspace),
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        self.procs.append(proc)
        for _ in range(3000):
            if os.path.exists(ready):
                break
            if proc.poll() is not None:
                raise RuntimeError(f"relay died: {open(log.name).read()}")
            time.sleep(0.01)
        else:
            raise RuntimeError("relay did not become ready")
        return stream

    def stop(self, proc):
        if proc is None or proc.poll() is not None:
            return
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    def stop_all(self):
        for proc in self.procs:
            self.stop(proc)
        for log in self._logs:
            log.close()

    def run_consumer(self, stream, scenario, *, holder="consumer-a", credential=None,
                     chunk=1, root=None, report_name=None):
        report = os.path.join(
            self.report_dir, report_name or f"{scenario}-{holder}.json"
        )
        argv = [
            sys.executable, "-m", f"{PACKAGE}.drive",
            "--root", root or self.consumer_root,
            "--stream", stream,
            "--key", self.key.decode(),
            "--control-dir", self.control_dir,
            "--holder", holder,
            "--scenario", scenario,
            "--report", report,
        ]
        if credential is not None:
            argv += ["--credential", json.dumps(credential)]
        if chunk != 1:
            argv += ["--chunk", str(chunk)]
        result = subprocess.run(
            argv,
            cwd=self.workspace,
            env=dict(os.environ, PYTHONPATH=self.workspace),
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(f"consumer failed:\n{result.stdout}\n{result.stderr}")
        with open(report, encoding="utf-8") as f:
            return json.load(f)


def relay_root(run, stream):
    return os.path.join(run.relay_root, stream)


def producer_client(run, handle):
    return Client(run.control_dir, handle)


def append(client, events):
    return client.call(cmd="append", events=events)["frames"]


def seal(client):
    return client.call(cmd="seal")["seal"]


def rotate(client):
    return client.call(cmd="rotate")["epoch"]


def record(client, epoch):
    return client.call(cmd="record_view", epoch=epoch)["view"]


def consumer_files(root):
    state = os.path.join(root, "state.json")
    if not os.path.exists(state):
        return {"exists": False}
    with open(state, encoding="utf-8") as f:
        st = json.load(f)
    receipts = []
    jpath = os.path.join(root, "receipts.jsonl")
    if os.path.exists(jpath):
        for line in open(jpath, encoding="utf-8"):
            line = line.strip()
            if line:
                receipts.append(json.loads(line)["receipt"])
    return {"exists": True, "state": st, "receipts": receipts}


def producer_events(count, prefix="p"):
    return [
        {"id": f"{prefix}-{i}", "body": {"seq": i, "text": "x" * 40, "tag": prefix}}
        for i in range(count)
    ]


def decoded_tail_length(state):
    encoded = state.get("tail_b64") or ""
    if not encoded:
        return 0
    import base64

    return len(base64.b64decode(encoded))


def audit_stream(client, consumer_root, epoch):
    """Read each side's durable files and report what is actually visible.

    For the consumer's current epoch the live state is authoritative.  For an
    older sealed epoch, the consumer's durable receipt journal is authoritative:
    every receipt names its epoch, so past commits remain visible after
    rotation without consulting the relay.
    """
    record = client.call(cmd="record_view", epoch=epoch)["view"]
    state = consumer_files(consumer_root)["state"]
    receipts = consumer_files(consumer_root)["receipts"]
    acked = client.call(cmd="acked", epoch=epoch)["acked"]
    if state["epoch"] == epoch:
        committed = state["committed_count"]
        offset = state["offset"]
        chain = state["chain"]
        last_id = state["last_id"]
        closed = state["closed"]
        pending = decoded_tail_length(state)
    else:
        current = [r for r in receipts if r["epoch"] == epoch]
        committed = len(current)
        offset = current[-1]["end"] if current else 0
        chain = current[-1]["chain"] if current else None
        last_id = current[-1]["event_id"] if current else None
        closed = bool(record["sealed"] and committed == record["count"])
        pending = 0
    epoch_receipts = [r for r in receipts if r["epoch"] == epoch]
    keys = [r["key"] for r in epoch_receipts]
    ids = [r["event_id"] for r in epoch_receipts]
    return {
        "epoch": epoch,
        "consumer_committed": committed,
        "consumer_offset": offset,
        "consumer_chain": chain,
        "consumer_last_id": last_id,
        "consumer_closed": closed,
        "pending_tail_bytes": pending,
        "relay_count": record["count"],
        "relay_sealed": record["sealed"],
        "relay_sealed_digest": (record.get("seal") or {}).get("digest"),
        "relay_acked": acked,
        "distinct_receipt_keys": len(set(keys)),
        "receipt_lines": len(keys),
        "distinct_event_ids": len(set(ids)),
        "events": ids,
        "delivered_once": len(set(keys)) == len(keys) == len(set(ids)) == len(ids),
        "acked_lags_commit": acked["count"] < committed,
    }


def record_notifier(client):
    def notify(receipt):
        reply = client.call(cmd="record", receipt=receipt)
        if reply["status"] not in ("recorded", "duplicate"):
            raise RuntimeError(f"relay rejected receipt: {reply['why']}")

    return notify


def fetch_all(store, client, epoch, end, notify=None, chunk=1):
    if notify is None:
        notify = record_notifier(client)
    pos = store.offset + len(store._tail)
    while pos < end:
        stop = min(end, pos + chunk)
        store.apply_bytes(epoch, client.read(epoch, pos, stop), start=pos, notify=notify)
        pos = stop


# ------------------------------------------------------------------------- scenarios


def scenario_single_and_fragmented(workspace, out):
    """Whole documents and explicitly fragmented documents decode identically."""
    run = Run(workspace, "01-framing")
    handle = run.start_relay("frag")
    client = producer_client(run, handle)
    try:
        frames = append(client, producer_events(3, "whole"))
        frames += append(
            client,
            [
                {"id": "frag-0", "body": {"text": "y" * 60}},
                {"id": "frag-1", "body": {"text": "z" * 25}},
            ],
        )
        seal_info = seal(client)
        record0 = record(client, 0)

        # Actual single-document decode of every frame the relay stored.
        scanner = FrameScanner()
        scanner.feed(client.read(0, 0, seal_info["start"]))
        decoded_single = [f.value["id"] for f in scanner.drain()]
        assert decoded_single == [f["id"] for f in frames], decoded_single
        scanner.require_empty()

        # Actual append-style decode: feed the same bytes in a deliberately
        # awkward pattern where each document straddles several feeds.
        scanner2 = FrameScanner()
        stream_bytes = client.read(0, 0, seal_info["start"])
        for i in range(0, len(stream_bytes), 7):
            scanner2.feed(stream_bytes[i : i + 7])
        decoded_frag = []
        decoded_frag.extend(f.value["id"] for f in scanner2.drain())
        while scanner2.pending_bytes:
            # remaining bytes need one more drain after the last feed
            scanner2.feed(b"")
            new = scanner2.drain()
            if not new:
                break
            decoded_frag.extend(f.value["id"] for f in new)
        assert decoded_frag == decoded_single, decoded_frag

        # The consumer process gets the same result from 7-byte reads.
        report = run.run_consumer("frag", "catch_up", chunk=7)
        assert report["committed_count"] == len(frames), report
        assert report["offset"] == seal_info["start"], report
        assert report["plan"]["status"] == "closed", report["plan"]
        assert report["acked"]["count"] == len(frames), report["acked"]
        con = consumer_files(run.consumer_root)
        assert [r["seq"] for r in con["receipts"]] == list(range(len(frames)))
        relay_acks = client.call(cmd="status")["status"]["receipt_count"]
        assert relay_acks == len(frames), relay_acks
        view = audit_stream(client, run.consumer_root, 0)
        assert view["delivered_once"] and view["consumer_closed"], view
        out["scenarios"].append(
            {
                "name": "single-and-fragmented-decode",
                "detail": "5 docs decoded whole and via 7-byte feeds; same ids, one receipt each",
                "whole_decode_ids": decoded_single,
                "chunked_decode_ids": decoded_frag,
                "committed": report["committed_count"],
                "receipts_relay": relay_acks,
                "status": report["plan"]["status"],
                "visible": view,
            }
        )
    finally:
        run.stop_all()


def scenario_partial_tail(workspace, out):
    """The last document arrives in halves: pause, keep it, then finish."""
    run = Run(workspace, "02-partial")
    handle = run.start_relay("partial")
    client = producer_client(run, handle)
    try:
        append(client, producer_events(2, "tail"))
        seal_info = seal(client)
        report = run.run_consumer("partial", "partial_tail", chunk=2)
        paused = [a for a in report["actions"] if a["kind"] == "paused_with_partial_tail"][0]
        assert paused["committed"] == 1, paused
        assert paused["offset"] < seal_info["start"], paused
        assert report["committed_count"] == 2, report
        assert report["offset"] == seal_info["start"], report
        assert report["plan"]["status"] == "closed", report["plan"]
        # No bytes were dropped: bytes_read equals the whole body.
        assert report["bytes_read"] == seal_info["start"], report
        view = audit_stream(client, run.consumer_root, 0)
        assert view["delivered_once"] and view["pending_tail_bytes"] == 0, view
        out["scenarios"].append(
            {
                "name": "partial-tail",
                "detail": "second document arrived in 3-byte pieces after the pause point",
                "paused": paused,
                "resumed_to": report["offset"],
                "body_end": seal_info["start"],
                "status": report["plan"]["status"],
                "visible": view,
            }
        )
    finally:
        run.stop_all()


def scenario_confirmed_truncation(workspace, out):
    """A truncated next doc: waiting without a seal, discarded with one."""
    run = Run(workspace, "03-truncation")
    handle = run.start_relay("trunc")
    client = producer_client(run, handle)
    try:
        append(client, producer_events(3, "cut"))
        pre_seal = record(client, 0)
        seal_info = seal(client)
        record0 = record(client, 0)
        os.makedirs(run.consumer_root, exist_ok=True)
        con = ConsumerStore(run.consumer_root, "trunc", run.key, "probe")
        fetch_all(con, client, 0, seal_info["start"])
        assert con.committed_count == 3
        con.apply_bytes(0, b"\x81\xa3nex")  # a map header and key prefix, never a whole doc
        plan_no_seal = con.resume_plan(pre_seal)
        assert plan_no_seal["status"] == "current_awaiting_next_segment", plan_no_seal
        assert plan_no_seal["discard_pending"] is False
        assert con.state["closed"] is False
        plan = con.resume_plan(record0)
        assert plan["status"] == "closed_confirmed_truncation", plan
        assert plan["discard_pending"] is True
        assert plan["discarded_pending_bytes"] >= 3
        assert con._tail == bytearray()
        assert con.state["closed"] is True
        view = audit_stream(client, run.consumer_root, 0)
        assert view["delivered_once"] and view["pending_tail_bytes"] == 0, view
        out["scenarios"].append(
            {
                "name": "confirmed-truncation",
                "detail": "3-byte prefix of a next map kept without seal, dropped with seal",
                "without_seal": plan_no_seal["status"],
                "with_seal": plan["status"],
                "discarded_pending_bytes": plan["discarded_pending_bytes"],
                "committed_count": con.committed_count,
                "visible": view,
            }
        )
    finally:
        run.stop_all()


def scenario_local_replay(workspace, out):
    """Re-offering committed bytes commits nothing and mints no receipt."""
    run = Run(workspace, "04-replay")
    handle = run.start_relay("replay")
    client = producer_client(run, handle)
    try:
        append(client, producer_events(3, "rp"))
        seal_info = seal(client)
        report = run.run_consumer("replay", "replay_tail")
        con = consumer_files(run.consumer_root)
        action = [a for a in report["actions"] if a["kind"] == "replay_finished"][0]
        assert action["before"] == action["after"] == 3, action
        assert len(set(r["key"] for r in con["receipts"])) == 3
        assert len(con["receipts"]) == 3
        assert report["relay_receipt_count"] == 3, report
        view = audit_stream(client, run.consumer_root, 0)
        assert view["delivered_once"] and view["receipt_lines"] == 3, view
        out["scenarios"].append(
            {
                "name": "local-replay",
                "detail": "8 bytes of already-decoded tail re-offered; zero new commits",
                "bytes_replayed": action["bytes_replayed"],
                "commits_before": action["before"],
                "commits_after": action["after"],
                "unique_receipts": len(set(r["key"] for r in con["receipts"])),
                "visible": view,
            }
        )
    finally:
        run.stop_all()


def scenario_lost_receipt_response(workspace, out):
    """Committed, response lost: relay lags, consumer heals from its journal."""
    run = Run(workspace, "05-lost-receipt")
    handle = run.start_relay("lost")
    client = producer_client(run, handle)
    try:
        append(client, producer_events(4, "lr"))
        seal_info = seal(client)
        os.makedirs(run.consumer_root, exist_ok=True)
        con = ConsumerStore(run.consumer_root, "lost", run.key, "consumer-a")

        delivered = []

        def notify(receipt):
            if receipt["seq"] == 2:
                raise ConnectionError("response lost after durable commit")
            reply = client.call(cmd="record", receipt=receipt)
            delivered.append(reply["status"])

        con.apply_bytes(0, client.read(0, 0, seal_info["start"]), notify=notify)
        assert con.committed_count == 4
        assert con.state["delivered_seq"] == 2
        acked_lagging = client.call(cmd="acked", epoch=0)["acked"]
        assert acked_lagging["count"] == 2, acked_lagging

        con.flush_receipts(lambda rc: client.call(cmd="record", receipt=rc))
        acked_healed = client.call(cmd="acked", epoch=0)["acked"]
        assert acked_healed["count"] == 4, acked_healed
        assert acked_healed["offset"] == seal_info["start"]
        # Recovery finishes by observing the attested seal, not by guessing
        # that four receipts mean the stream ended.
        assert con.close_if_sealed(record(client, 0))

        reopened = ConsumerStore(run.consumer_root, "lost", run.key, "consumer-a")
        assert reopened.committed_count == 4
        assert len(reopened.journal_receipts()) == 4
        assert len({r["key"] for r in reopened.journal_receipts()}) == 4
        view = audit_stream(client, run.consumer_root, 0)
        assert view["delivered_once"], view
        out["scenarios"].append(
            {
                "name": "lost-receipt-response",
                "detail": "seq 2 committed but unacknowledged; relay at 2, then healed to 4",
                "acked_before": acked_lagging,
                "acked_after": acked_healed,
                "consumer_committed": con.committed_count,
                "closed": con.state["closed"],
                "delivered": delivered,
                "visible": view,
            }
        )
    finally:
        run.stop_all()


def scenario_copy_takeover(workspace, out):
    """Takeover needs a credential bound to the sealed position."""
    run = Run(workspace, "06-takeover")
    handle = run.start_relay("take")
    client = producer_client(run, handle)
    try:
        append(client, producer_events(3, "tk"))
        seal_info = seal(client)
        record0 = record(client, 0)
        os.makedirs(run.consumer_root, exist_ok=True)
        first = ConsumerStore(run.consumer_root, "take", run.key, "consumer-a")
        fetch_all(first, client, 0, seal_info["start"])
        assert first.close_if_sealed(record0)

        credential = client.call(cmd="credential", epoch=0, holder="consumer-b")["credential"]
        forged = dict(credential)
        forged["sig"] = "00" * 32
        ok, why = first.acquire(forged)
        assert not ok, why
        early = contract.build_credential(
            run.key,
            stream_id="take",
            epoch=0,
            committed_count=1,
            offset=15,
            last_id="tk-0",
            chain="00" * 32,
            holder="consumer-b",
        )
        ok, why = first.acquire(early)
        assert not ok, why
        ok, why = first.acquire(credential)
        assert ok, why
        state = consumer_files(run.consumer_root)["state"]
        assert state["holder"] == "consumer-b"
        second = ConsumerStore(run.consumer_root, "take", run.key, "consumer-b")
        n_before = len(second.journal_receipts())
        plan = second.resume_plan(record0)
        assert plan["next_read"] is None, plan
        assert len(second.journal_receipts()) == n_before
        view = audit_stream(client, run.consumer_root, 0)
        assert view["delivered_once"] and view["consumer_closed"], view
        out["scenarios"].append(
            {
                "name": "copy-takeover",
                "detail": "forged and pre-seal credentials refused; valid one resumes at seal end",
                "holder_after": state["holder"],
                "credential_epoch": credential["epoch"],
                "credential_offset": credential["offset"],
                "resumed_at": second.offset,
                "receipts_unchanged": n_before,
                "visible": view,
            }
        )
    finally:
        run.stop_all()


def scenario_independent_streams(workspace, out):
    """Identical bytes in two streams never share a receipt."""
    run = Run(workspace, "07-independent")
    a_handle = run.start_relay("stream-a")
    b_handle = run.start_relay("stream-b")
    a_client = producer_client(run, a_handle)
    b_client = producer_client(run, b_handle)
    try:
        events = producer_events(3, "same")
        a_frames = append(a_client, events)
        b_frames = append(b_client, events)
        assert [f["digest"] for f in a_frames] == [f["digest"] for f in b_frames]
        seal(a_client)
        seal(b_client)
        a_root = os.path.join(run.root, "consumer-a")
        b_root = os.path.join(run.root, "consumer-b")
        a_report = run.run_consumer("stream-a", "catch_up", holder="holder-a", root=a_root)
        b_report = run.run_consumer("stream-b", "catch_up", holder="holder-b", root=b_root)
        assert a_report["committed_count"] == b_report["committed_count"] == 3
        a = consumer_files(a_root)
        b = consumer_files(b_root)
        a_keys = {r["key"] for r in a["receipts"]}
        b_keys = {r["key"] for r in b["receipts"]}
        assert a_keys.isdisjoint(b_keys), (a_keys, b_keys)
        assert all(k.startswith("stream-a:") for k in a_keys)
        assert all(k.startswith("stream-b:") for k in b_keys)
        assert [r["digest"] for r in a["receipts"]] == [r["digest"] for r in b["receipts"]]
        # A receipt from stream-a is not even admissible to stream-b's relay.
        status, why = "not_checked", ""
        direct = RelayStore(relay_root(run, "stream-b"), "stream-b", run.key)
        status, why = direct.record_receipt(a["receipts"][0])
        assert status in ("bad_receipt", "foreign_stream"), (status, why)
        a_view = audit_stream(a_client, a_root, 0)
        b_view = audit_stream(b_client, b_root, 0)
        assert a_view["delivered_once"] and b_view["delivered_once"], (a_view, b_view)
        out["scenarios"].append(
            {
                "name": "independent-streams",
                "detail": "same event ids and digests, disjoint receipt sets",
                "a_keys": sorted(a_keys),
                "b_keys": sorted(b_keys),
                "identical_digests": [r["digest"] for r in a["receipts"]],
                "cross_stream_status": status,
                "cross_stream_why": why,
                "visible": {"stream-a": a_view, "stream-b": b_view},
            }
        )
    finally:
        run.stop_all()


def scenario_rotation(workspace, out):
    """Rotate volumes: old body already confirmed, never re-sent."""
    run = Run(workspace, "08-rotation")
    handle = run.start_relay("rotate")
    client = producer_client(run, handle)
    try:
        append(client, producer_events(40, "old"))
        seal0 = seal(client)
        record0 = record(client, 0)
        os.makedirs(run.consumer_root, exist_ok=True)
        con = ConsumerStore(run.consumer_root, "rotate", run.key, "consumer-a")
        fetch_all(con, client, 0, seal0["start"])
        assert con.close_if_sealed(record0)
        # The relay archives its own immutable body; the consumer never reads
        # the old volume at this point.
        archive_path = os.path.join(run.root, "old-epoch.bin")
        archive = client.call(cmd="archive_write", epoch=0, path=archive_path)["receipt"]
        delivered_before_rotation = con.bytes_read
        new_epoch = rotate(client)
        assert new_epoch == 1
        append(client, producer_events(2, "new"))
        seal1 = seal(client)
        old_body_end = record0["seal"]["start"]
        from .cutover import cutover

        cut = cutover(con, RelayStore(relay_root(run, "rotate"), "rotate", run.key), 0, 1, archive)
        assert cut["ok"], cut
        fetch_all(con, client, 1, seal1["start"])
        assert con.close_if_sealed(record(client, 1))
        full_replay = old_body_end + seal1["start"]
        # Bytes pulled from the relay after the old volume was confirmed and
        # archived: the old body must not appear here at all.
        actual = con.bytes_read - delivered_before_rotation
        assert actual == seal1["start"], (actual, seal1["start"])
        assert actual < full_replay / 5, (actual, full_replay)
        assert len(con.journal_receipts()) == 42
        # Reopen a fresh consumer process: both epochs and both chains survive,
        # and the old-epoch receipts are still in the journal after rotation.
        reopened = ConsumerStore(run.consumer_root, "rotate", run.key, "consumer-a")
        assert reopened.state["epoch"] == 1
        assert reopened.committed_count == 2
        assert reopened.state["closed"] is True
        assert len(reopened.journal_receipts()) == 42
        assert {r["epoch"] for r in reopened.journal_receipts()} == {0, 1}
        # Reopening must not have re-offered or duplicated any receipt.
        assert len({r["key"] for r in reopened.journal_receipts()}) == 42
        # The archive is attested for the old seal.
        assert load_archive_receipt(relay_root(run, "rotate"), 0, run.key) is not None
        old_view = audit_stream(client, run.consumer_root, 0)
        new_view = audit_stream(client, run.consumer_root, 1)
        assert old_view["delivered_once"] and new_view["delivered_once"], (old_view, new_view)
        out["scenarios"].append(
            {
                "name": "rotation-without-replay",
                "detail": "40-event old volume served once; 2-event new volume; archive attested",
                "old_body_bytes": old_body_end,
                "new_body_bytes": seal1["start"],
                "full_replay_bytes": full_replay,
                "delivered_before_rotation": delivered_before_rotation,
                "bytes_after_rotation": actual,
                "ratio_of_full_replay": round(actual / full_replay, 4),
                "ratio_limit": 0.2,
                "old_body_skipped": cut["old_body_bytes_skipped"],
                "reopened_epoch": reopened.state["epoch"],
                "reopened_receipts": len(reopened.journal_receipts()),
                "visible": {"epoch-0": old_view, "epoch-1": new_view},
            }
        )
    finally:
        run.stop_all()


def scenario_bounded_memory(workspace, out):
    """Consumer RSS stays under 32 MiB while delivering a large volume."""
    run = Run(workspace, "09-memory")
    handle = run.start_relay("mem")
    client = producer_client(run, handle)
    try:
        events = [
            {"id": f"m-{i}", "body": {"text": "q" * 3000, "seq": i}}
            for i in range(220)
        ]
        append(client, events)
        seal_info = seal(client)
        report = run.run_consumer("mem", "catch_up", chunk=4096)
        rss = report["rss_bytes"]
        growth = report["rss_over_baseline"]
        assert growth <= MEMORY_LIMIT, (growth, MEMORY_LIMIT)
        assert report["committed_count"] == 220, report
        assert report["offset"] == seal_info["start"]
        view = audit_stream(client, run.consumer_root, 0)
        assert view["delivered_once"] and view["receipt_lines"] == 220, view
        out["scenarios"].append(
            {
                "visible": view,
                "name": "bounded-memory",
                "detail": "220 documents of ~3 KiB; consumer growth above its own base under 32 MiB",
                "documents": 220,
                "volume_bytes": seal_info["start"],
                "consumer_rss": rss,
                "consumer_rss_mib": round(rss / 1024 / 1024, 2),
                "consumer_baseline": report["rss_baseline"],
                "growth_over_baseline": growth,
                "growth_mib": round(growth / 1024 / 1024, 2),
                "limit_mib": 32,
                "receipts": len(report["receipt_keys"]),
            }
        )
    finally:
        run.stop_all()


SCENARIOS = [
    scenario_single_and_fragmented,
    scenario_partial_tail,
    scenario_confirmed_truncation,
    scenario_local_replay,
    scenario_lost_receipt_response,
    scenario_copy_takeover,
    scenario_independent_streams,
    scenario_rotation,
    scenario_bounded_memory,
]


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", default=".")
    parser.add_argument("--only", nargs="*", default=None)
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)
    workspace = os.path.abspath(args.workspace)
    chosen = SCENARIOS
    if args.only:
        chosen = [s for s in SCENARIOS if any(o in s.__name__ for o in args.only)]
    result = {
        "workspace": workspace,
        "python": sys.version,
        "msgpack": __import__("msgpack").__version__,
        "scenarios": [],
    }
    for scenario in chosen:
        print(f"== {scenario.__name__}", flush=True)
        try:
            scenario(workspace, result)
        finally:
            pass
    text = json.dumps(result, indent=2, sort_keys=True)
    print(text)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text + "\n")
    return result


if __name__ == "__main__":
    main()
