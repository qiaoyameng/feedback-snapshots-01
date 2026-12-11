"""Unit tests for generation-scoped range coalescing."""

import asyncio

import pytest

from gcsfs.range_reader import RangeReader


DATA = bytes(range(128))


def _success_fetcher(calls, data=DATA):
    async def fetch(ranges):
        calls.extend(ranges)
        return [
            (data[offset : offset + length], [(offset, length)])
            for offset, length in ranges
        ]

    return fetch


@pytest.mark.asyncio
async def test_overlapping_reads_share_source_bytes():
    reader = RangeReader()
    calls = []
    fetch = _success_fetcher(calls)

    first, second = await asyncio.gather(
        reader.read(
            bucket="b",
            object_name="o",
            generation="7",
            start=0,
            end=64,
            fetch=fetch,
        ),
        reader.read(
            bucket="b",
            object_name="o",
            generation="7",
            start=32,
            end=96,
            fetch=fetch,
        ),
    )

    assert first == DATA[0:64]
    assert second == DATA[32:96]
    # [0, 64) and [32, 96) coalesce to one [0, 96) source span: 96 bytes.
    assert calls == [(0, 96)]
    assert sum(length for _, length in calls) == 96

    receipts = reader.receipts()
    assert {receipt.delivered for receipt in receipts} == {first, second}
    assert all(receipt.state == "delivered" for receipt in receipts)


@pytest.mark.asyncio
async def test_different_generations_do_not_share():
    reader = RangeReader()
    calls = []
    fetch = _success_fetcher(calls)

    old, new = await asyncio.gather(
        reader.read(
            bucket="b",
            object_name="o",
            generation="1",
            start=32,
            end=95,
            fetch=fetch,
        ),
        reader.read(
            bucket="b",
            object_name="o",
            generation="2",
            start=32,
            end=95,
            fetch=fetch,
        ),
    )

    assert old == new == DATA[32:95]
    assert sorted(calls) == [(32, 63), (32, 63)]
    assert [receipt.generation for receipt in reader.receipts()] == ["1", "2"]


@pytest.mark.asyncio
async def test_short_response_is_completed_for_same_generation():
    reader = RangeReader()
    calls = []

    async def fetch(ranges):
        calls.extend(ranges)
        out = []
        for offset, length in ranges:
            if offset == 0 and length == 64:
                take = 40
            else:
                take = length
            out.append((DATA[offset : offset + take], [(offset, take)]))
        return out

    result = await reader.read(
        bucket="b",
        object_name="o",
        generation="7",
        start=0,
        end=64,
        fetch=fetch,
    )

    assert result == DATA[0:64]
    assert calls == [(0, 64), (40, 24)]
    receipt = reader.receipts()[0]
    # The receipt records what was read from the source, including the short
    # first response and the tail read that completed the same span.
    assert receipt.network_ranges == ((0, 40), (40, 24))


@pytest.mark.asyncio
async def test_cancel_one_caller_does_not_interrupt_another():
    reader = RangeReader()
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def fetch(ranges):
        calls.extend(ranges)
        started.set()
        await release.wait()
        return [
            (DATA[offset : offset + length], [(offset, length)])
            for offset, length in ranges
        ]

    first = asyncio.create_task(
        reader.read(
            bucket="b",
            object_name="o",
            generation="7",
            start=0,
            end=64,
            fetch=fetch,
        )
    )
    await started.wait()
    second = asyncio.create_task(
        reader.read(
            bucket="b",
            object_name="o",
            generation="7",
            start=32,
            end=95,
            fetch=fetch,
        )
    )
    await asyncio.sleep(0)

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    release.set()
    assert await second == DATA[32:95]

    states = sorted(receipt.state for receipt in reader.receipts())
    assert states == ["cancelled", "delivered"]


@pytest.mark.asyncio
async def test_unavailable_generation_is_auditable_without_refetch():
    reader = RangeReader()
    fetch = _success_fetcher([])

    await reader.read(
        bucket="b",
        object_name="o",
        generation="7",
        start=0,
        end=64,
        fetch=fetch,
    )
    await reader.record_failure(
        bucket="b",
        object_name="o",
        generation="7",
        start=32,
        end=95,
        error=RuntimeError("backend unavailable"),
    )

    audit = reader.audit(generation="7")
    delivered = [receipt for receipt in audit["receipts"] if receipt.delivered_fully]
    assert [receipt.requested for receipt in delivered] == [(0, 64)]
    assert [receipt.requested for receipt in audit["undelivered"]] == [(32, 95)]
    assert audit["known_blocks"] == [(0, 64)]
