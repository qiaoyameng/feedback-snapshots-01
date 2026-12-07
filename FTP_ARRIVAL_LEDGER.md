# FTP 到货账 (FTP Arrival Ledger)

Reference implementation for the GSB1109-PERSONAL-62842 scenario, built on the
`net-ftp` gem in this repository.

## What it guarantees

- **Shared byte originals** — originals are stored content-addressed by
  SHA-256 (`<root>/objects/<shard>/<digest>`). Two suppliers delivering
  byte-identical files share one physical original and one digest.
- **Sign-off records (签收记录)** — every confirmed delivery creates an
  immutable `Signoff` carrying `supplier` (供方), `directory` (目录),
  `archive_no` (档号) and `revision` (递增修订号), plus digest, size, FTP
  reply code and timestamp.
- **Current page** — `Ledger#current` returns the sign-off with the highest
  revision rank for the `(supplier, directory, archive_no)` chain. Arrival
  order is irrelevant: revision 3 received before revision 2 still leaves
  revision 3 as the current pointer.
- **Report pinning** — `freeze_report` binds a financial report to one exact
  sign-off and therefore to that original digest. `read_report` returns the
  pinned bytes even after the supplier withdraws the revision.
- **Reference lifecycle** — each original has reference edges of three kinds:
  `history` (one per sign-off), `current` (one per chain pointer) and
  `report` (one per live report). Freezing adds a report edge;
  `revoke_report` removes exactly that edge. Withdrawal only marks the
  revision recalled; it never deletes the sign-off history.
- **Garbage collection** — `Ledger#gc!` mark-sweeps the content store and
  deletes only objects with no history/current/report edge, then sweeps
  staging leftovers. Shared and pinned originals are always retained.
- **Success-reply gating** — `FtpGateway#deliver` uploads via `Net::FTP`
  (binary, passive by default, staging path supplied by the caller). The
  sign-off is recorded only after `storbinary` returns and the final `226`
  reply has been read. A broken transfer, a non-2xx reply or a closed control
  connection raises `FtpArrivalLedger::IncompleteUploadError` and creates no
  sign-off and no reference. Replaying the same success receipt is
  idempotent on the natural key
  `(supplier, directory, archive_no, revision)`.

## Files

- `lib/ftp_arrival_ledger.rb` — the library: value objects,
  `ContentStore`, `Ledger`, `FtpGateway` and the `Service` facade.
- `lib/net/ftp/arrival_ledger.rb` — `require "net/ftp/arrival_ledger"` shim
  exposing `Net::FTP::ArrivalLedger`, `Net::FTP::ArrivalGateway` and
  `Net::FTP::ArrivalService`.
- `test/ftp_arrival_ledger_test.rb` — test-unit suite: domain/reference/GC
  tests, a gateway failure stub test, and the full narrative against a real
  loopback TCP scripted FTP service (`ScriptedArrivalFtpService`) that can
  cut a STOR short without sending `226` and persists the half piece in its
  temp area.
- `bin/verify_arrival_ledger` — dependency-free executable acceptance
  scenario. It drives the real `Net::FTP` client and the real gateway over a
  scripted in-process FTP service built on `Socket.pair` (no TCP bind
  required), asserting all 35 scenario checks.

## Run the verification

Fast in-process acceptance (works in restricted sandboxes; uses the workspace
Ruby/gem environment):

```sh
ruby bin/verify_arrival_ledger
```

Test-unit suite (the TCP scenario needs permission to bind loopback ports,
which the grading environment provides):

```sh
ruby -Ilib test/ftp_arrival_ledger_test.rb
# or, with the project dependencies installed:
bundle exec rake test
```

Run only the socket-free domain tests:

```sh
ruby -Ilib test/ftp_arrival_ledger_test.rb \
  --name '/test_(two_suppliers_share|signoff_records_carry|current_points|replaying_success|non_success_receipt|published_report_pins|revoking_report|gc_reclaims|filesystem_store|gateway_wraps|net_ftp_namespace)/'
```

## Scenario walkthrough (as encoded)

1. 甲 and 乙 each deliver archive `1` revision `1` with bytes `X` → one shared
   `X` object, two sign-offs.
2. Report `FIN-REPORT-001` is frozen on 甲's revision 1 → report edge to `X`.
3. 甲 revision 3 (`Z`) completes first with `226` → current for 甲 becomes
   revision 3 (`Z`).
4. 甲 revision 2 (`Y`) is first written to the temp area; the connection drops
   after a partial transfer with no success reply → `IncompleteUploadError`,
   no sign-off, no reference; the scripted service keeps the 8-byte half file.
5. Revision 2 (`Y`) is fully retransmitted and succeeds → sign-off rev 2;
   current for 甲 stays rev 3 (`Z`); history lists `X`, `Y`, `Z` by revision.
6. Replaying 甲 revision 1's captured `226` receipt changes nothing
   (idempotent).
7. Current reads: 甲 → `Z`; 乙 → `X`.
8. 乙 sends `Y` as its revision 2 → the `Y` object is shared with 甲's
   revision 2; 乙 current → `Y`.
9. 甲 and 乙 withdraw their revision 1; the frozen report still verifies `X`.
10. The report is revoked → its `X` reference is released; `gc!` reclaims an
    unreferenced orphan but keeps `X` (two history edges), `Y` and `Z`
    (history/current edges).
