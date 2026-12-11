# Settlement reconciliation

This package models the north/south daily-close incident. It is a small,
standalone settlement ledger; it does not change the `databases` library.

## Rules

- **A source position is the resume cursor.** Positions are contiguous per
  region. A gap is rejected and does not move the confirmed cursor.
- **Revision decides adoption, business day does not.** A legal correction for
  an earlier business day wins when its `source_revision` is newer. A later
  arrival carrying an older revision can never resurrect the old quantity.
- **A complete manifest is coverage proof, not a balance.** It lists every
  account in the region for the covered scope. Any observed account missing
  from that list is proven absent and retracted at or below the manifest
  revision. An empty list therefore proves the whole region empty.
- **Withdrawals require ownership.** Both the issuing region and the source
  stream must be the region that owns the account. A north-issued ticket
  miswriting south's `B` is recorded as ineligible and cannot reduce the
  south balance. A south-authorized ticket applies once.
- **Progress is confirmed only at publication.** The source item is durable as
  soon as it is posted. If the process stops after posting the B correction but
  before confirming progress, the next publish emits exactly one new close.
  Publishing an unchanged state is idempotent and does not create a duplicate
  close.

## Reference replay

`tests/test_settlement.py` covers the invariants directly. To regenerate the
formal products:

```sh
.venv/bin/python -m settlement.cli --check --output artifacts
.venv/bin/python -m pytest -q -o addopts= tests/test_settlement.py
```

The replay publishes:

| Close | Trigger | Total |
| ---: | --- | ---: |
| 1 | north `A=7`, south `B=5` | 12 |
| 2 | north complete manifest proves `A` absent | 5 |
| 3 | south revision 10 corrects `B` to 8 on business day 9 | 8 |
| 4 | south-authorized withdrawal removes `B` | 0 |

`summary.json` reports the requested reconciliation totals separately as
`reconciliation_totals: [12, 5, 8]`. `published_totals` includes the later
withdrawal close.

The source stream between closes 3 and 4 also carries the south complete
manifest, the north-issued misowned withdrawal, the late stale revision 9
correction, and the earlier `B=5` resend. None changes the adopted balance.
The final balance records both the adopted balance revision (10) and the
applied withdrawal revision (12), so the two are independently auditable.

## Products

- `artifacts/close-NNN.json` — immutable close payload with digest, lines,
  source positions, coverage proofs, withdrawal decisions, and per-event
  adoption decisions.
- `artifacts/close-NNN.md` — human-readable close.
- `artifacts/handoff.json` — resumable receipt with per-region cursor, next
  position, position digest, adopted revision, coverage, and withdrawal
  eligibility.
- `artifacts/handoff.md` — human-readable receipt.
- `artifacts/verification.json` — integrity and invariant checks.
- `artifacts/summary.json` — published totals and close digests.
