# Reliable repair-notification publishing for Sequel

This directory contains the executable acceptance scenario for the
`reliable_notifications` Sequel extension added in
`lib/sequel/extensions/reliable_notifications.rb`.

It implements the transactional outbox + recovery publisher + idempotent
receiver needed by the repair-backfill → aggregation-job workflow described in
the task:

- Releasing a savepoint does not commit the outer transaction. Notification
  rows are inserted in the **same transaction** as the backfill facts, so an
  outer rollback (or a rolled-back inner savepoint) removes the candidate
  notification together with the facts. Only committed versions are ever
  visible to the publisher.
- Every notification carries a stable `notification_id` and the
  `(batch_key, version)` identity of the committed fact version. A lost
  acknowledgement triggers a resend of the **same** message (same identity
  and payload; only the attempt counter changes).
- The recovery entry point `Publisher#recover!` (also `run_once`,
  `publish_pending`, and `Publisher.recover(db, transport:)`) scans every
  non-`acked` row after a restart and redelivers.
- Per batch, versions are delivered in `(version, id)` order and the publisher
  stops at the first unconfirmed head, so a later version cannot overtake a
  v1 still awaiting acknowledgement. Other batches are processed
  independently and are not blocked.
- The receiver `Inbox` dedupes by `notification_id` and by
  `(batch_key, version)`; the business aggregation block runs at most once per
  version. Duplicate deliveries get an acknowledgement with
  `"status" => "duplicate"` using the original identity.

## Files

- `lib/sequel/extensions/reliable_notifications.rb` — the extension
  (`Outbox`, `Publisher`, `Inbox`, `Message`, `TcpTransport`, `TcpReceiver`).
- `spec/extensions/reliable_notifications_spec.rb` — Minitest coverage
  (real SQLite via the shim, scripted transports, socketpair protocol).
- `spec/support/reliable_notifications/sqlite3_driver/sqlite3.rb` — a
  `sqlite3`-gem-compatible driver backed by the system libsqlite3 through
  Fiddle, used only when the real `sqlite3` gem is unavailable (the offline
  GSB runtime pins only minitest gems).
- `spec/support/reliable_notifications/sqlite_shim_bootstrap.rb` — prefers
  the real `sqlite3` gem, otherwise loads the shim.
- `spec/support/reliable_notifications/scripted_receiver.rb` — scriptable
  local receiver (`:ack` / `:drop` after apply / `[:hold, seconds]`) with
  durable delivery and application ledgers, plus the in-process transport and
  the threaded TCP receiver helper.
- `examples/reliable_repair_notification_acceptance.rb` — the end-to-end
  scenario with 48 asserted checks and the three-ledger reconciliation.

## Run the acceptance scenario

```sh
# Default transport is "auto": real loopback TCP when bind(2) is permitted,
# otherwise the deterministic in-process JSON-channel with identical framing
# and ack-loss/timeout semantics.
bundle exec ruby examples/reliable_repair_notification_acceptance.rb

# Force the real TCP loopback receiver + sender (use in a normal terminal or
# an unsandboxed runner):
bundle exec ruby examples/reliable_repair_notification_acceptance.rb --transport=tcp
```

The script uses a real SQLite database for both the source/outbox side and the
receiver side under `.gsb/tmp/reliable_notification_acceptance/`
(`source.sqlite3`, `receiver.sqlite3`, `report.json`). It exits `0` only when
all checks pass.

The same scenario can be inspected independently with the system SQLite CLI:

```sh
sqlite3 .gsb/tmp/reliable_notification_acceptance/source.sqlite3 \
  "SELECT batch_key, version, status, attempts FROM reliable_notifications ORDER BY id;"
sqlite3 .gsb/tmp/reliable_notification_acceptance/receiver.sqlite3 \
  "SELECT batch_key, version, notification_id FROM repair_summary ORDER BY 1,2;"
```

## Run the unit/integration spec

```sh
bundle exec ruby -Ilib -Ispec spec/extensions/reliable_notifications_spec.rb
# or, as part of the extension/plugin aggregate:
bundle exec ruby -w spec/plugin_spec.rb
```

The INET loopback test skips automatically where binding sockets is denied;
the JSON-line protocol is additionally exercised over `Socket.pair`, which
runs in the locked-down agent sandbox.

## Operational recovery entry

`bin/sequel-reliable-publisher` is the standalone recovery command (one pass by
default, `--watch INTERVAL` for a daemon). It opens the outbox database,
ensures the table exists, and runs `Publisher#recover!`:

```sh
bin/sequel-reliable-publisher --db sqlite:///var/data/repair.sqlite3 \
  --host aggregation.local --port 9100
bin/sequel-reliable-publisher --db postgres://localhost/repair \
  --host 127.0.0.1 --port 9000 --watch 5
```

It exits `1` when any notification remains unconfirmed after the pass, so a
scheduler/restart loop can retry the same original messages.

## API sketch

```ruby
DB.extension :reliable_notifications
DB.create_reliable_notification_tables!(create_inbox: true)

outbox = DB.reliable_notifications_outbox
DB.transaction do
  DB[:repair_facts].insert(batch_key: "B1", version: 1, digest: "...")
  outbox.enqueue(batch_key: "B1", version: 1,
                 notification_id: "nid-b1-v1",
                 payload: { "fact" => { ... } })
end

transport = Sequel::ReliableNotifications::TcpTransport.new("127.0.0.1", 9000,
                                                              read_timeout: 5)
DB.reliable_notifications_publisher(transport).recover!   # recovery/resume entry

# Receiver side (separate aggregation process):
inbox = receiver_db.reliable_notifications_inbox
inbox.create_tables!
server = Sequel::ReliableNotifications::TcpReceiver.new(
  inbox, business_apply: ->(message) { aggregate(message) }
).start
```

## Verified scenario (this workspace run)

The acceptance script reproduces the full narrative and reports
`Checks: 48 run, 0 failed` (`ACCEPTANCE_RESULT: ALL CHECKS PASSED`):

1. Savepoint released then outer rollback — `B-ROLLBACK-A@1` fact and
   `nid-rollback-a-v1` notification absent.
2. Real commit of `B1@v1`; receiver applies durably then drops the ack —
   sender records `AckMissing`, outbox stays `in_flight` at attempt 1.
3. `B1@v2` and `B2@v1` commit in separate transactions.
4. Restarted publisher redelivers `nid-b1-v1` with the same identity/payload;
   receiver returns `duplicate`; then `B1@v2` and `B2@v1` are delivered.
5. `B-BLOCK@v1` ack times out (controlled hold); `B-BLOCK@v2` is withheld;
   independent `B-OTHER@v1` is delivered and applied in the meantime; after
   healthy recovery `B-BLOCK@v1` is confirmed as duplicate and `B-BLOCK@v2`
   proceeds.
6. Inner savepoint rollback drops candidate `nid-cand-inner`; the outer
   transaction's legitimate `B-OUTER-OK@1`/`nid-outer-ok-v1` commits and is
   delivered.

Three reconciled ledgers (also cross-checked with the system `sqlite3` CLI):

- 落库版本: exactly the 7 committed `(batch, version)` facts and 7 outbox
  rows; all outbox rows `acked`; `nid-b1-v1` and `nid-pb-v1` show 2 attempts.
- 实际投递: exactly 9 ordered sends with the expected sequence
  (`b1-v1#1 ack_lost`, `b1-v1#2 duplicate`, `b1-v2#1`, `b2-v1#1`,
  `pb-v1#1 timeout`, `ob-v1#1`, `pb-v1#2 duplicate`, `pb-v2#1`,
  `outer-ok-v1#1`); both rolled-back candidates never sent; resends preserve
  identity and payload.
- 业务应用: 7 `repair_summary` rows, exactly 7 `business_apply_calls`
  (one per version despite duplicate deliveries), 7 inbox rows and 7
  `reliable_batch_versions` rows; source and receiver digests match per
  version.
