from __future__ import annotations

from pathlib import Path

import pytest

from parsel.catalog import (
    AcceptanceError,
    BranchStatus,
    CatalogSpec,
    CatalogStore,
    Collector,
    FetchFailedError,
    IncompleteListError,
    accept_manifest,
    accept_response,
    verify_provenance,
)
from parsel.catalog.cli import main as cli_main
from parsel.catalog.model import FetchOutcome, canonical_request, request_key
from parsel.catalog.store import ResponseConflict


def _spec(name: str) -> CatalogSpec:
    return CatalogSpec(
        name=name,
        column=f"col-{name}",
        index_branch_xpath="//branch",
        product_xpath="//product",
        field_queries={
            "sku": "./sku/text()",
            "name": "./name/text()",
        },
        successor_xpath=f"//next[@catalog='{name}']",
        sku_field="sku",
        successor_param="page",
        face_xpath="//face[@id='{face}']",
        media="xml",
    )


SPECS = {"A": _spec("A"), "B": _spec("B")}


def _page(
    *,
    products: list[tuple[str, str]] | None = None,
    nexts: dict[str, str] | None = None,
    faces: list[str] | None = None,
) -> bytes:
    parts = ['<?xml version="1.0" encoding="utf-8"?>', "<page>"]
    parts.extend(f'<face id="{face}"/>' for face in faces or [])
    parts.append("<products>")
    for sku, label in products or []:
        parts.append(f"<product><sku>{sku}</sku><name>{label}</name></product>")
    parts.append("</products>")
    for catalog, href in (nexts or {}).items():
        parts.append(f'<next catalog="{catalog}" href="{href}"/>')
    parts.append("</page>")
    return "".join(parts).encode("utf-8")


def _index(branches: list[dict]) -> bytes:
    parts = ['<?xml version="1.0"?>', "<index>"]
    for branch in branches:
        attrs = " ".join(f'{k}="{v}"' for k, v in branch.items())
        parts.append(f"<branch {attrs}/>")
    parts.append("</index>")
    return "".join(parts).encode("utf-8")


class OfflineFetcher:
    """Maps canonical request keys to queued outcomes and counts real calls."""

    def __init__(self, pages: dict[str, bytes], content_type: str = "application/xml"):
        self.pages = {canonical_request(k): v for k, v in pages.items()}
        self.content_type = content_type
        self.calls: list[str] = []
        self.failures: dict[str, int] = {}

    def fail_next(self, key: str, times: int = 1) -> None:
        self.failures[canonical_request(key)] = times

    def __call__(self, ticket):
        key = ticket.request_key
        self.calls.append(key)
        lookup = canonical_request(ticket.url, ticket.params)
        remaining = self.failures.get(lookup, 0)
        if remaining:
            self.failures[lookup] = remaining - 1
            return FetchOutcome(ok=False, status=503, error="simulated 503")
        body = self.pages.get(lookup)
        if body is None:
            return FetchOutcome(ok=False, status=404, error="not staged")
        return FetchOutcome(
            ok=True, body=body, status=200, content_type=self.content_type
        )


BASE = "https://example.test"


def _make_collector(tmp_path: Path, fetcher) -> tuple[Collector, CatalogStore]:
    store = CatalogStore(tmp_path / "archive")
    return Collector(store, SPECS, fetcher), store


def test_shared_response_is_fetched_once_and_interpreted_per_catalog(tmp_path):
    s_url = f"{BASE}/S?page=1"
    a2 = f"{BASE}/A2"
    b2 = f"{BASE}/B2"
    pages = {
        f"{BASE}/indexA": _index(
            [
                {
                    "column": "col-A",
                    "face": "main",
                    "href": s_url,
                    "page": "1",
                }
            ]
        ),
        f"{BASE}/indexB": _index(
            [
                {
                    "column": "col-B",
                    "face": "main",
                    "href": s_url,
                    "page": "1",
                }
            ]
        ),
        s_url: _page(nexts={"A": a2, "B": b2}, faces=["main"]),
        a2: _page(products=[("A-1", "alpha")], faces=["main"]),
        b2: _page(products=[("B-1", "beta"), ("B-2", "gamma")], faces=["main"]),
    }
    fetcher = OfflineFetcher(pages)
    collector, store = _make_collector(tmp_path, fetcher)

    collector.fetch_index("A", "2026-11", f"{BASE}/indexA")
    collector.fetch_index("B", "2026-11", f"{BASE}/indexB")
    collector.collect("A", "2026-11")
    collector.collect("B", "2026-11")

    shared_key = request_key(s_url)
    assert fetcher.calls.count(shared_key) == 1
    assert store.get_response(shared_key) is not None
    contexts = store.contexts_for(shared_key)
    assert any(c.startswith("A/2026-11/") for c in contexts)
    assert any(c.startswith("B/2026-11/") for c in contexts)
    assert len({row["raw_path"] for row in store.list_responses()}) == len(
        store.list_responses()
    )

    a_records = store.records_for("A", "2026-11")
    b_records = store.records_for("B", "2026-11")
    assert [r["sku"] for r in a_records] == ["A-1"]
    assert [r["sku"] for r in b_records] == ["B-1", "B-2"]
    for row in (*a_records, *b_records):
        assert row["raw_path"] == store.get_response(shared_key)["raw_path"] or (
            row["catalog"] in {"A", "B"}
        )
    assert store.is_complete("A", "2026-11")
    assert store.is_complete("B", "2026-11")


def test_empty_page_with_valid_successor_keeps_walking(tmp_path):
    s_url = f"{BASE}/empty?page=1"
    nxt = f"{BASE}/filled"
    fetcher = OfflineFetcher(
        {
            f"{BASE}/idx": _index(
                [{"column": "col-A", "face": "main", "href": s_url, "page": "1"}]
            ),
            s_url: _page(nexts={"A": nxt}, faces=["main"]),
            nxt: _page(products=[("X-1", "only item")], faces=["main"]),
        }
    )
    collector, store = _make_collector(tmp_path, fetcher)
    collector.fetch_index("A", "2026-11", f"{BASE}/idx")
    statuses = collector.collect("A", "2026-11")

    assert set(statuses.values()) == {BranchStatus.TERMINATED}
    edges = store.edges_for("A", "2026-11", next(iter(statuses)))
    assert [e["successor_url"] for e in edges] == [nxt, None]
    assert [r["sku"] for r in store.records_for("A", "2026-11")] == ["X-1"]


def test_interruption_after_saving_s_resumes_without_losing_or_duplicating(tmp_path):
    s_url = f"{BASE}/S?page=1"
    a2 = f"{BASE}/A2"
    b2 = f"{BASE}/B2"
    pages = {
        f"{BASE}/indexA": _index(
            [{"column": "col-A", "face": "main", "href": s_url, "page": "1"}]
        ),
        f"{BASE}/indexB": _index(
            [{"column": "col-B", "face": "main", "href": s_url, "page": "1"}]
        ),
        s_url: _page(nexts={"A": a2, "B": b2}, faces=["main"]),
        a2: _page(products=[("A-1", "alpha")], faces=["main"]),
        b2: _page(products=[("B-1", "beta")], faces=["main"]),
    }
    fetcher = OfflineFetcher(pages)
    archive = tmp_path / "archive"
    collector, store = _make_collector(tmp_path, fetcher)
    index_a = collector.fetch_index("A", "2026-11", f"{BASE}/indexA")
    collector.fetch_index("B", "2026-11", f"{BASE}/indexB")

    collector.collect("A", "2026-11")
    b_branch = index_a.branches[0]
    b_branches = store.get_branches("B", "2026-11")
    b_branch_id = b_branches[0]["branch_id"]

    # Simulate a crash: S is saved and visited for B but its edge is missing.
    ticket = store.issue_ticket(
        "B", "2026-11", b_branch_id, s_url, {"page": "1"}, kind="start"
    )
    page = store.save_response(
        ticket,
        FetchOutcome(
            ok=True,
            body=pages[canonical_request(s_url)],
            content_type="application/xml",
        ),
    )
    store.mark_visit("B", "2026-11", b_branch_id, page)
    assert store.pending_interpretations("B", "2026-11")
    store.close()

    with CatalogStore(archive) as reopened:
        resume_collector = Collector(reopened, SPECS, OfflineFetcher(pages))
        report = resume_collector.resume("B", "2026-11")

        assert report["replayed"] == [request_key(s_url)]
        assert report["complete"] is True
        b_edges = reopened.edges_for("B", "2026-11", b_branch_id)
        a_edges_before = len(reopened.edges_for("A", "2026-11", b_branch.branch_id))
        b_records = reopened.records_for("B", "2026-11")
        assert [r["sku"] for r in b_records] == ["B-1"]

        # A second resume must not write any line twice.
        second = resume_collector.resume("B", "2026-11")
        assert second["replayed"] == []
        assert (
            len(reopened.edges_for("A", "2026-11", b_branch.branch_id))
            == a_edges_before
        )
        assert len(reopened.edges_for("B", "2026-11", b_branch_id)) == len(b_edges)
        assert len(reopened.records_for("B", "2026-11")) == len(b_records)
        assert reopened.pending_interpretations("B", "2026-11") == []


def test_late_retry_stays_in_old_issue_and_new_issue_refetch_plan(tmp_path):
    s_url = f"{BASE}/S"
    b2 = f"{BASE}/B2"
    old_index = _index(
        [{"column": "col-B", "face": "main", "href": s_url, "page": "1"}]
    )
    fetcher = OfflineFetcher(
        {
            f"{BASE}/indexB-old": old_index,
            f"{BASE}/indexB-new": _index(
                [
                    # identical parameters: stored S response is reusable
                    {"column": "col-B", "face": "main", "href": s_url, "page": "1"},
                    # changed pagination parameter: must refetch
                    {"column": "col-B", "face": "main", "href": s_url, "page": "3"},
                    # newly added branch: must refetch
                    {
                        "column": "col-B",
                        "face": "extra",
                        "href": f"{BASE}/X",
                        "page": "9",
                    },
                ]
            ),
            f"{s_url}?page=1": _page(nexts={"B": b2}, faces=["main"]),
            b2: _page(products=[("B-old", "old issue")], faces=["main"]),
            f"{s_url}?page=3": _page(products=[("B-new", "new issue")], faces=["main"]),
            f"{BASE}/X?page=9": _page(
                products=[("B-extra", "added branch")], faces=["extra"]
            ),
        }
    )
    collector, store = _make_collector(tmp_path, fetcher)
    old = collector.fetch_index("B", "2026-11", f"{BASE}/indexB-old")
    old_branch = old.branches[0]

    # First attempt at the successor fails and a retry stays in flight.
    fetcher.fail_next(b2, times=1)
    statuses = collector.collect("B", "2026-11")
    assert statuses[old_branch.branch_id] == BranchStatus.AWAITING
    failed = store.failed_tickets("B", "2026-11")
    assert len(failed) == 1
    retry_ticket = collector.issue_retry(failed[0]["ticket_id"])
    assert retry_ticket.issue == "2026-11"
    assert [t["ticket_id"] for t in store.open_tickets("B", "2026-11")] == [
        retry_ticket.ticket_id
    ]

    # Catalog B switches issue while the retry is still in flight.
    store.supersede_issue("B", "2026-11")
    new_index = collector.fetch_index("B", "2026-12", f"{BASE}/indexB-new")
    plan = collector.reuse_plan(list(new_index.branches))
    reusable_keys = {item.request_key for item in plan.reusable}
    assert request_key(s_url, {"page": "1"}) in reusable_keys
    assert len(plan.refetch) == 2
    assert all("no stored response" in item.reason for item in plan.refetch)
    refetch_faces = {item.branch.face for item in plan.refetch}
    assert refetch_faces == {"main", "extra"}

    # The late retry belongs to the old issue and may only supplement it.
    late = accept_response(
        store,
        retry_ticket.ticket_id,
        OfflineFetcher(
            {b2: _page(products=[("B-old", "old issue")], faces=["main"])}
        ).pages[canonical_request(b2)],
        content_type="application/xml",
    )
    assert late["ok"] is True
    old_rows = store.records_for("B", "2026-11")
    assert [r["sku"] for r in old_rows] == []  # successor page not walked yet
    collector.walk_branch("B", "2026-11", old_branch)
    assert [r["sku"] for r in store.records_for("B", "2026-11")] == ["B-old"]
    assert store.records_for("B", "2026-12") == []
    assert store.open_tickets("B", "2026-11") == []

    # Reusing the identical S response for a same-parameter branch needs no fetch.
    calls_before = len(fetcher.calls)
    same_param_branch = next(
        branch for branch in new_index.branches if dict(branch.params) == {"page": "1"}
    )
    _page_meta, interpretation = collector.interpret_stored(
        "B", "2026-12", same_param_branch, same_param_branch.request_key
    )
    assert interpretation.successor_url == b2
    assert len(fetcher.calls) == calls_before


def test_conflicting_bytes_for_same_request_are_rejected(tmp_path):
    fetcher = OfflineFetcher({f"{BASE}/p": _page()})
    _collector, store = _make_collector(tmp_path, fetcher)
    ticket = store.issue_ticket("A", "i", "b1", f"{BASE}/p", {}, kind="start")
    store.save_response(
        ticket,
        FetchOutcome(
            ok=True,
            body=b'<?xml version="1.0"?><page/>',
            content_type="application/xml",
        ),
    )
    second = store.issue_ticket("B", "i", "b2", f"{BASE}/p", {}, kind="start")
    with pytest.raises(ResponseConflict):
        store.save_response(
            second,
            FetchOutcome(
                ok=True,
                body=b'<?xml version="1.0"?><page>x</page>',
                content_type="application/xml",
            ),
        )


def test_cycle_dead_successor_and_missing_face_produce_concrete_gaps(tmp_path):
    c1, c2 = f"{BASE}/C1", f"{BASE}/C2"
    d1, d2 = f"{BASE}/D1", f"{BASE}/D2"
    m1 = f"{BASE}/M1"
    good1, good2 = f"{BASE}/G1", f"{BASE}/G2"
    fetcher = OfflineFetcher(
        {
            f"{BASE}/idxA": _index(
                [{"column": "col-A", "face": "main", "href": good1, "page": "1"}]
            ),
            f"{BASE}/idxB": _index(
                [
                    {"column": "cycle", "face": "main", "href": c1, "page": "1"},
                    {"column": "dead", "face": "main", "href": d1, "page": "1"},
                    {"column": "missing", "face": "promo", "href": m1, "page": "1"},
                ]
            ),
            good1: _page(nexts={"A": good2}, faces=["main"]),
            f"{good1}?page=1": _page(nexts={"A": good2}, faces=["main"]),
            good2: _page(products=[("A-ok", "fine")], faces=["main"]),
            c1: _page(nexts={"B": c2}, faces=["main"]),
            f"{c1}?page=1": _page(nexts={"B": c2}, faces=["main"]),
            c2: _page(nexts={"B": c1}, faces=["main"]),
            d1: _page(nexts={"B": d2}, faces=["main"]),
            f"{d1}?page=1": _page(nexts={"B": d2}, faces=["main"]),
            m1: _page(products=[("M-1", "no face here")]),
            f"{m1}?page=1": _page(products=[("M-1", "no face here")]),
        }
    )
    fetcher.fail_next(d2, times=99)
    collector, store = _make_collector(tmp_path, fetcher)
    collector.fetch_index("A", "2026-11", f"{BASE}/idxA")
    collector.fetch_index("B", "2026-11", f"{BASE}/idxB")
    collector.collect("A", "2026-11")
    statuses = collector.collect("B", "2026-11")

    assert BranchStatus.CYCLE in statuses.values()
    assert BranchStatus.AWAITING in statuses.values()
    assert BranchStatus.MISSING in statuses.values()

    awaiting = next(
        row
        for row in store.get_branches("B", "2026-11")
        if row["status"] == BranchStatus.AWAITING.value
    )
    failed_ticket = store.failed_tickets("B", "2026-11")[0]
    retry_ticket = collector.issue_retry(failed_ticket["ticket_id"])
    with pytest.raises(FetchFailedError, match=r"simulated 503"):
        collector.retry(retry_ticket.ticket_id)
    assert store.failed_tickets("B", "2026-11")
    collector.mark_dead(
        "B", "2026-11", awaiting["branch_id"], "all retries exhausted for D2"
    )

    gaps = store.gaps("B", "2026-11")
    kinds = {gap.kind for gap in gaps}
    assert kinds == {"cycle", "dead_successor", "missing_face"}
    cycle_gap = next(gap for gap in gaps if gap.kind == "cycle")
    assert len(cycle_gap.chain) == 2
    assert cycle_gap.chain[0] == request_key(c1, {"page": "1"})
    assert cycle_gap.chain[1] == request_key(c2)
    assert cycle_gap.url.startswith(f"{BASE}/C")
    dead_gap = next(gap for gap in gaps if gap.kind == "dead_successor")
    assert "retries exhausted" in dead_gap.detail
    missing_gap = next(gap for gap in gaps if gap.kind == "missing_face")
    assert "promo" in missing_gap.detail

    with pytest.raises(IncompleteListError) as exc:
        store.publish("B", "2026-11")
    assert {gap.kind for gap in exc.value.gaps} == kinds

    # The other, fully collected catalog still publishes.
    manifest_a = accept_manifest(store, "A", "2026-11")
    assert manifest_a["ok"] is True
    assert manifest_a["record_count"] == 1
    manifest_b = accept_manifest(store, "B", "2026-11")
    assert manifest_b["ok"] is False
    assert {gap["kind"] for gap in manifest_b["gaps"]} == kinds


def test_acceptance_entry_points_request_manifest_and_provenance(tmp_path):
    s_url = f"{BASE}/S?page=1"
    nxt = f"{BASE}/N"
    fetcher = OfflineFetcher(
        {
            f"{BASE}/idx": _index(
                [{"column": "col-A", "face": "main", "href": s_url, "page": "1"}]
            ),
            s_url: _page(nexts={"A": nxt}, faces=["main"]),
            nxt: _page(products=[("A-1", "alpha"), ("A-2", "beta")], faces=["main"]),
        }
    )
    collector, store = _make_collector(tmp_path, fetcher)
    collector.fetch_index("A", "2026-11", f"{BASE}/idx")
    collector.collect("A", "2026-11")

    # Request-receiving entry point guards ticket state.
    ticket = store.issue_ticket(
        "A", "2026-11", "ghost", f"{BASE}/ghost", {}, kind="successor"
    )
    accepted = accept_response(
        store,
        ticket.ticket_id,
        _page(products=[("G-1", "ghost")]),
        content_type="application/xml",
    )
    assert accepted["body_hash"]
    assert accepted["raw_path"]
    with pytest.raises(AcceptanceError):
        accept_response(store, ticket.ticket_id, _page())
    with pytest.raises(AcceptanceError):
        accept_response(store, "t_unknown", _page())

    # Manifest acceptance re-derives the digest from disk.
    result = accept_manifest(store, "A", "2026-11")
    assert result["ok"] is True
    assert result["checks"] == {
        "manifest_exists": True,
        "digest_matches": True,
        "all_branches_terminated": True,
        "archive_ok": True,
    }

    # Provenance walks a published record back to the stored original bytes.
    record_id = store.records_for("A", "2026-11")[0]["record_id"]
    provenance = verify_provenance(store, record_id)
    assert provenance["ok"] is True
    assert provenance["stored_hash_matches"] is True
    assert provenance["re_extractable_at_position"] is True
    assert "A-1" in provenance["node_preview"]
    assert Path(provenance["raw_path"]).exists()

    # Tampering with the archived byte is detected locally.
    blob = Path(provenance["raw_path"])
    blob.write_bytes(blob.read_bytes() + b" ")
    assert store.verify()["ok"] is False
    assert any("hash mismatch" in problem for problem in store.verify()["problems"])


def test_cli_exposes_local_acceptance_commands(tmp_path):
    archive = tmp_path / "archive"
    store = CatalogStore(archive)
    ticket = store.issue_ticket("A", "i", "b", f"{BASE}/cli", {}, kind="start")
    store.close()
    body_path = tmp_path / "body.xml"
    body_path.write_bytes(_page(products=[("C-1", "cli")]))

    rc = cli_main(
        [
            "--store",
            str(archive),
            "accept-response",
            "--ticket",
            ticket.ticket_id,
            "--body",
            str(body_path),
            "--content-type",
            "application/xml",
        ]
    )
    assert rc == 0
    rc = cli_main(["--store", str(archive), "tickets"])
    assert rc == 0
    rc = cli_main(["--store", str(archive), "verify-archive"])
    assert rc == 0
