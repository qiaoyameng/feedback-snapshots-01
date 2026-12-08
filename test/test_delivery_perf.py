"""Acceptance guard: small batches beside a long unsealed batch."""

import os

import msgpack
from msgpack.delivery import DeliveryEngine


def _event(**values):
    return msgpack.packb(values, use_bin_type=True)


def _flat_batches(count, rows, device="small"):
    names = [f"s{batch}" for batch in range(count)]
    chunks = []
    for name in names:
        chunks.append(_event(type="dict", device=device, batch=name, version=1, fields=["v"]))
        for index in range(rows):
            chunks.append(
                _event(
                    type="row", device=device, batch=name, row=index, dict=1, values=[index, name]
                )
            )
        chunks.append(_event(type="seal", device=device, batch=name, rows=rows))
    return names, b"".join(chunks)


def _run(prefix, count, rows):
    names, payload = _flat_batches(count, rows)
    engine = DeliveryEngine()
    began = {}
    ended = {}
    clock = _Clock()
    if prefix:
        _inject_long(engine, prefix)
    chunk_size = 4096
    for offset in range(0, len(payload), chunk_size):
        engine.feed(payload[offset : offset + chunk_size])
        start = clock.now()
        for processed in engine.process():
            batch = processed.event.get("batch")
            if batch in names:
                began.setdefault(batch, start)
            for receipt in processed.confirmations:
                if receipt.batch in names:
                    ended[receipt.batch] = clock.now()
    latencies = [ended[name] - began[name] for name in names if name in ended]
    return latencies


class _Clock:
    def now(self):
        import time

        return time.perf_counter()


def _inject_long(engine, rows):
    engine.feed(_event(type="dict", device="long", batch="L", version=1, fields=["v"]))
    engine.process()
    payload = b"".join(
        _event(type="row", device="long", batch="L", row=index, dict=1, values=[index])
        for index in range(rows)
    )
    engine.feed(payload)
    engine.process()


def _p95(values):
    ordered = sorted(values)
    index = max(0, int(0.95 * len(ordered)) - 1)
    return ordered[index]


def test_long_unsealed_batch_does_not_double_small_p95():
    if os.environ.get("GSB_SKIP_PERF"):
        return
    count, rows, long_rows = 600, 6, 5000
    independent = _p95(_run(0, count, rows))
    pressured = _p95(_run(long_rows, count, rows))
    assert pressured <= 2 * independent, (independent, pressured)
