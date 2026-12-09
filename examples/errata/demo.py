"""End-to-end demo: reconcile, report, issue, reopen, reissue, evidence.

Run from the repository root::

    python examples/errata/demo.py

The demo uses the committed fixtures under ``tests/samples/errata``.  It
writes its scratch report into ``examples/errata/out`` so it never touches
the fixtures.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
SAMPLES = os.path.join(ROOT, "tests", "samples", "errata")
OUT = os.path.join(HERE, "out")
sys.path.insert(0, ROOT)

from errata_recon import (  # noqa: E402
    Journal,
    Reconciler,
    build_origin_index,
    read_approvals,
    read_errata,
    read_pages,
    read_permits,
)


def main() -> int:
    os.makedirs(OUT, exist_ok=True)
    secret = open(os.path.join(SAMPLES, "permit_secret.txt"), encoding="utf-8").read().strip()
    pages = read_pages(os.path.join(SAMPLES, "ledger_main.xls"), page_id="MAIN")
    pages += read_pages(os.path.join(SAMPLES, "ledger_alt.xls"), page_id="ALT")
    errata = read_errata(os.path.join(SAMPLES, "errata.txt"))
    permits = read_permits(os.path.join(SAMPLES, "permits.json"))
    approvals = read_approvals(os.path.join(SAMPLES, "approvals.json"))
    origins = build_origin_index(pages, original_path=os.path.join(SAMPLES, "origins.json"))

    journal_path = os.path.join(OUT, "journal.jsonl")
    journal = Journal(journal_path)
    reconciler = Reconciler(
        pages,
        errata,
        permits,
        approvals,
        origins,
        permit_secret=secret,
        journal=journal,
    )
    reconciler.resolve()
    report = reconciler.report()
    with open(os.path.join(OUT, "report.json"), "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")

    print("Resolutions")
    for errata_id, resolution in reconciler.resolutions.items():
        cell = resolution.current.cell if resolution.current else "-"
        print("  %-8s %-26s %-6s %s" % (errata_id, resolution.status, cell, resolution.reason))

    print("\nPairs")
    for pair_id, decision in reconciler.pair_decisions.items():
        print("  %-6s %-28s %s" % (pair_id, decision.status, decision.reason))

    print("\nPostings")
    for posting in reconciler.postings:
        print("  %-6s %s" % (posting.ticket_id, [entry.entry.errata_id for entry in posting.entries]))

    sample = [entry for entry in errata if entry.errata_id == "ERR-100"][0]
    print("\nJournal cycle for %s" % sample.ticket_id)
    print("  accept   ->", "recorded" if journal.accept_entry(sample) else "already accepted")
    print("  issue    ->", journal.issue(sample.ticket_id, sample.approval_id, amount=sample.old)["status"])
    print("  reopen   ->", journal.reopen(sample.ticket_id, sample.approval_id)["status"])
    print("  reissue  ->", journal.reissue(sample.ticket_id, sample.approval_id)["status"])
    print("  reissue  ->", journal.reissue(sample.ticket_id, sample.approval_id)["status"])
    print("  reopen-reissue ->", journal.reopen_and_reissue(sample.ticket_id, sample.approval_id, amount=sample.old)["status"])
    print("  acceptances retained:", len(journal.acceptances))

    evidence = reconciler.evidence_for_amount("120.00")
    print("\nEvidence for 120.00")
    print("  rows    :", [(row["page_id"], row["cell"]) for row in evidence["rows"]])
    print("  permits :", [permit["permit_id"] for permit in evidence["permits"]])
    print("  postings:", [posting["ticket_id"] for posting in evidence["postings"]])
    with open(os.path.join(OUT, "evidence-120.json"), "w", encoding="utf-8") as handle:
        json.dump(evidence, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
    print("\nArtifacts written under %s" % OUT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
