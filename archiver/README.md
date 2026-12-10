# MailboxArchiver

A notification-driven, multi-mailbox IMAP archiver built on `net/imap`.
Mail is fetched **on notification** (IDLE `EXISTS`) instead of by blind
polling, with a guaranteed independent inspection for every mailbox.

## Behavior

- **Fetch on notification.** Each mailbox is served by its own worker
  thread and IMAP connection.  The worker idles and reconciles only when
  the server announces new mail.
- **Duplicate notifications never add downloads.**  Re-announced messages
  (a repeated `EXISTS` in one IDLE, or a replayed notification after
  reconnect) are deduplicated by UID knowledge: they stay visible in the
  per-mailbox notification history, flagged as duplicates, but they never
  trigger another fetch.
- **Reconnect completes unconfirmed bodies.**  A message is *confirmed*
  only after its body has been handed to the store and the store returned
  (durable confirm).  If the connection drops while a body is still being
  archived, the UID stays *pending* and is re-fetched to completion after
  reconnect.  Already confirmed messages remain usable and are never
  re-fetched.
- **Independent inspection every 30 seconds.**  Every mailbox is
  reconciled by a conclusive poll at most `poll_interval` seconds
  (default `MailboxArchiver::DEFAULT_POLL_INTERVAL`, 30) after its last
  conclusive check — even if another mailbox is still receiving at that
  moment, because workers never share connections or threads.
- **Settlement page.**  `archiver.settlements` returns, per mailbox, one
  `Settlement` per conclusive check (`:reconnect`, `:notify`, `:poll`)
  with `started_at`, `completed_at`, the newly confirmed UIDs and the
  delay since the previous check.  Plain empty windows settle too, so a
  quiet period always has an explicit, timestamped outcome.
- **Handover page.**  `archiver.handover` returns, per mailbox, a
  `MailboxReport` with the confirmed UID range (`confirmed_range`, e.g.
  `"1:2"`), the unfinished position (`pending_position`, the lowest
  discovered-but-unconfirmed UID, or `nil`), the final received count
  (`received_count`) and the full notification history.

## Usage

```ruby
store = MailboxArchiver::MemoryStore.new # replace with a durable store
archiver = MailboxArchiver.new(store: store)
archiver.add_mailbox("INBOX", host: "imap.example.com", port: 993,
                     ssl: true, user: "u", password: "secret",
                     poll_interval: 30, confirmed: restored_uids)
archiver.start
# ... later ...
archiver.stop
archiver.handover    # => { "INBOX" => MailboxReport }
archiver.settlements # => { "INBOX" => [Settlement, ...] }
```

The store only has to respond to `store(mailbox, uid, body)` and return
once the message is durably persisted; storing the same UID twice must be
idempotent.  `confirmed:` restores the confirmed UID set of a previous
run so confirmed messages are never downloaded again.

For tests, `add_mailbox` accepts an `imap_factory:` callable
(`->(host:, port:, ssl:) { ... }`) returning a connected `Net::IMAP`,
which allows running whole scenarios over UNIX socketpairs with no
network at all.

## Test

`archiver/test/test_mailbox_archiver.rb` scripts two fake IMAP servers
(busy + quiet mailbox) and verifies the full round: doubled IDLE
notification for one message, a silently arrived message, a dropped
connection mid-archive, the replayed notification after reconnect,
deduplicated downloads, completion of the unconfirmed body, the
independent in-interval inspection of the quiet mailbox, and the
settlement/handover pages (including empty windows).

```sh
ruby archiver/test/test_mailbox_archiver.rb   # standalone, no test framework
rake test                                     # or as part of the suite
```
