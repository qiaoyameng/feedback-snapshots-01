"""Runnable settlement sample: produces both export products as artifacts.

Scenario (分段恢复样件):

1. Seed two contracts: id "007" (string) with text amount "1.230" yuan, and
   id 7 (integer) with integer amount 123 fen.
2. Publish revision 1 and export its first settlement segment, then the
   connection aborts mid-export.
3. While disconnected, the second row changes from 123 to 125 fen and
   revision 2 is published.
4. Reopening revision 1 still yields 123 fen, revision 2 yields 125 fen;
   both the plain two-column and the settlement raw-value products can be
   opened per revision.
5. Downloaded segments are posted into the ledger; a duplicated delivery of
   the same segment posts only once.

Run: ``python -m settlement_samples.demo <output-dir>``
"""

import argparse
import asyncio
import csv
import io
import json
import sys
from pathlib import Path
from typing import List

import aiosqlite

from . import exports, ledger, store
from .model import KIND_INTEGER, KIND_TEXT, Segment, format_milli

SEGMENT_SIZE = 1  # one row per segment keeps the recovery scenario explicit


async def _collect(db: aiosqlite.Connection, revision: int) -> List[Segment]:
    return [s async for s in store.iter_segments(db, revision, SEGMENT_SIZE)]


async def _write_segments(outdir: Path, segments: List[Segment]) -> None:
    outdir.mkdir(parents=True, exist_ok=True)
    for segment in segments:
        path = outdir / f"segment-{segment.index:03d}.json"
        path.write_text(exports.render_segment(segment), encoding="utf-8")


async def run_demo(outdir: Path) -> dict:
    db_path = outdir / "demo.db"
    async with aiosqlite.connect(db_path) as db:
        await store.init_db(db)
        await store.add_contract(db, KIND_TEXT, "007", KIND_TEXT, "1.230", note="")
        await store.add_contract(db, KIND_INTEGER, 7, KIND_INTEGER, 123, note=None)

        rev1 = await store.publish_revision(db)

        # Revision 1, first segment is out; then the connection aborts.
        rev1_first = (await _collect(db, rev1))[:1]
        await _write_segments(outdir / "settlement" / f"rev{rev1}", rev1_first)
        # ... connection aborted; remaining segments of rev1 are not sent.

        # While disconnected: 123 -> 125 fen, revision 2 is published.
        await store.update_contract_amount(db, 2, 125)
        rev2 = await store.publish_revision(db)

        # Reopen both revisions of the settlement raw-value product.
        rev1_segments = await _collect(db, rev1)
        rev2_segments = await _collect(db, rev2)
        await _write_segments(outdir / "settlement" / f"rev{rev1}", rev1_segments)
        await _write_segments(outdir / "settlement" / f"rev{rev2}", rev2_segments)

        # Plain two-column product, open per revision as well.
        plain_dir = outdir / "plain"
        plain_dir.mkdir(parents=True, exist_ok=True)
        for revision, segments in ((rev1, rev1_segments), (rev2, rev2_segments)):
            rows = [row for segment in segments for row in segment.rows]
            text = exports.render_plain(rows)
            (plain_dir / f"rev{revision}.csv").write_text(text, encoding="utf-8")

        # New three-column display product for the latest revision.
        display_dir = outdir / "display"
        display_dir.mkdir(parents=True, exist_ok=True)
        rows = [row for segment in rev2_segments for row in segment.rows]
        text = exports.render_display(rows)
        (display_dir / f"rev{rev2}.csv").write_text(text, encoding="utf-8")

        # Re-post the downloaded rev1 segments; the first one is delivered
        # twice and must only post once.
        posted = skipped = 0
        seg_dir = outdir / "settlement" / f"rev{rev1}"
        downloads = [seg_dir / f"segment-{s.index:03d}.json" for s in rev1_segments]
        downloads.append(downloads[0])  # duplicated delivery
        for path in downloads:
            segment = exports.parse_segment(path.read_text(encoding="utf-8"))
            p, s = await ledger.post_segment(db, segment)
            posted += p
            skipped += s

        entries = await ledger.ledger_entries(db)
        ledger_text = io.StringIO()
        writer = csv.writer(ledger_text, lineterminator="\n")
        writer.writerow(["revision", "segment", "row_seq", "id", "amount_yuan"])
        for revision, segment_index, row_seq, _id_kind, id_value, milli in entries:
            writer.writerow(
                [revision, segment_index, row_seq, id_value, format_milli(milli)]
            )
        (outdir / "ledger.csv").write_text(ledger_text.getvalue(), encoding="utf-8")

        manifest = {
            "revisions": [rev1, rev2],
            "segment_size": SEGMENT_SIZE,
            "settlement_segments": {
                f"rev{rev1}": len(rev1_segments),
                f"rev{rev2}": len(rev2_segments),
            },
            "ledger": {"posted": posted, "skipped": skipped, "entries": len(entries)},
        }
        (outdir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return manifest


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="settlement_samples.demo")
    parser.add_argument("outdir", type=Path, help="artifact output directory")
    args = parser.parse_args(argv)
    args.outdir.mkdir(parents=True, exist_ok=True)
    manifest = asyncio.run(run_demo(args.outdir))
    print(f"artifacts written to {args.outdir}")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
