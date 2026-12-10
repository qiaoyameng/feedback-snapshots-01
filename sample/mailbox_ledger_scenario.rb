# frozen_string_literal: true

# Executable walkthrough of the "mailbox generation" reconciliation scenario.
#
# Run from the repository root:
#
#   ruby -Ilib sample/mailbox_ledger_scenario.rb
#
# The script is also a self-check: it raises (and exits non-zero) if any of
# the scenario's invariants no longer hold.  It uses only the Ruby standard
# library plus the net-imap gem from `lib/`.

require_relative "../lib/net/imap"

Ledger = Net::IMAP::MailboxLedger

$checks = 0

def check(condition, description)
  raise "ASSERTION FAILED: #{description}" unless condition

  puts "  ✓ #{description}"
  $checks += 1
end

def flag_set(value)
  flags = value.is_a?(Ledger::Message) ? value.flags : Array(value)
  flags.sort_by { |flag| [flag.class.name, flag.to_s] }
end

puts "== Setup: two mailboxes, independently delivered =="
registry = Ledger::Registry.new
inbox = registry[:INBOX]
sent = registry[:Sent]

check(inbox.is_a?(Ledger), "registry gives each mailbox its own ledger")
check(sent.object_id != inbox.object_id, "INBOX and Sent have separate ledgers")

puts "== Old round (UIDVALIDITY 100): confirmed old number 42 =="
old_evidence = "<confirmed-old-42@example.test>"
keep_evidence = "<confirmed-keep-1@example.test>"

inbox.reconcile(
  generation: 100,
  messages: [
    { uid: 1, evidence: keep_evidence, flags: [:Seen] },
    { uid: 42, evidence: old_evidence, flags: [:Seen] }
  ]
)

old_42 = inbox.message(generation: 100, uid: 42)
check(old_42.evidence == old_evidence, "old UID 42 is the confirmed original message")
check(flag_set(old_42) == %i[Seen], "old UID 42 starts with only \\Seen")

# The other mailbox keeps delivering during the INBOX maintenance.
sent.reconcile(
  generation: 500,
  messages: [{ uid: 9, evidence: "<sent-9@example.test>", flags: [:Seen, :Answered] }]
)
sent.ingest(generation: 500, uid: 9, flags: [:Seen, :Answered, :Flagged])
check(flag_set(sent.message(generation: 500, uid: 9)) == %i[Answered Flagged Seen],
      "the other mailbox accepts its own updates independently")

puts "== Maintenance: new generation (UIDVALIDITY 200) reuses number 42 =="
new_42_evidence = "<brand-new-42@example.test>"

report = inbox.reconcile(
  generation: 200,
  messages: [
    { uid: 7,  evidence: old_evidence, flags: [:Seen] },
    { uid: 8,  evidence: keep_evidence, flags: [:Seen] },
    { uid: 42, evidence: new_42_evidence, flags: [] }
  ]
)

check(report.generation.id == 200, "reconciliation reports the new generation")
check(report.new_uids == [42],
      "the new list contains only the truly new message at reused UID 42 (got #{report.new_uids.inspect})")
check(report.mapping == { 1 => 8, 42 => 7 },
      "confirmed evidence links old UID 42 to its new number 7 (mapping #{report.mapping.inspect})")

link = report.correlations.find { |c| c.evidence == old_evidence }
check(link.old_uid == 42 && link.new_uid == 7,
      "correlation record states old 42 -> new 7 for the same evidence")
check(report.new_messages.all? { |message| message.evidence != old_evidence },
      "the relocated old message is not classified as new")

new_42 = inbox.message(generation: 200, uid: 42)
new_7 = inbox.message(generation: 200, uid: 7)
check(new_42.evidence == new_42_evidence, "new UID 42 is the different, genuinely new mail")
check(new_7.evidence == old_evidence, "new UID 7 is the old message previously confirmed as 42")

puts "== Late old-round flagged return arrives after maintenance =="
late_receipt = inbox.ingest(
  generation: 100,
  uid: 42,
  flags: [:Seen, :Flagged],
  kind: :flags
)

check(late_receipt.generation_id == 100 && late_receipt.uid == 42,
      "the late return is tagged to the old generation and old UID 42")
check(flag_set(old_42) == %i[Flagged Seen],
      "the late return revises only the old round's historical judgment of old 42")
check(old_42.receipts.size == 2,
      "old UID 42 history keeps the baseline receipt plus the late return (size #{old_42.receipts.size})")
check(old_42.receipts.last.flags == [:Seen, :Flagged],
      "the original late receipt remains stored and viewable")

check(flag_set(new_7) == %i[Seen],
      "new UID 7 current state is untouched by the late old-generation return")
check(new_7.receipts.size == 1,
      "new UID 7 history has only its new-generation snapshot")
check(flag_set(new_42) == [],
      "reused new UID 42 is untouched by the old return")
check(new_42.receipts.size == 1,
      "new UID 42 (the new message) has no old-round history")

check(flag_set(sent.message(generation: 500, uid: 9)) == %i[Answered Flagged Seen],
      "the other mailbox's delivery state is unaffected")

puts "== Valid same-generation increment on the relocated message (new UID 7) =="
increment = inbox.ingest(
  generation: 200,
  uid: 7,
  flags: [:Seen, :Flagged],
  kind: :increment
)

check(increment.generation_id == 200 && increment.uid == 7,
      "the increment is scoped to the new generation and UID 7")
check(flag_set(new_7) == %i[Flagged Seen],
      "the increment changes only this message's current state")
check(new_7.receipts.size == 2,
      "the new message history now holds snapshot + increment (size #{new_7.receipts.size})")
check(new_7.receipts.first.kind == :snapshot &&
      flag_set(new_7.receipts.first.flags) == %i[Seen],
      "the original new-generation snapshot receipt remains viewable with its old flags")
check(new_7.receipts.last.flags == [:Seen, :Flagged],
      "the increment receipt is retained verbatim in history")

check(flag_set(new_42) == [] && new_42.receipts.size == 1,
      "the increment does not change the other message at reused UID 42")
check(flag_set(old_42) == %i[Flagged Seen] && old_42.receipts.size == 2,
      "the old generation's historical judgment stays as the late return left it")

history_7 = inbox.history(uid: 7, generation: 200)
check(history_7.size == 2 && history_7.map(&:sequence) == new_7.receipts.map(&:sequence),
      "history query returns the same append-only receipts")

puts "== Daily same-generation path tracks only actual changes =="
changes = inbox.apply_changes(
  [
    { uid: 7, flags: [:Seen, :Flagged] },                 # unchanged projection
    { uid: 8, flags: [:Seen, :Answered] }                 # real flag change
  ],
  generation: 200
)

check(changes.changed_uids == [8],
      "incremental batch reports only the actually changed UID 8 (got #{changes.changed_uids.inspect})")
check(changes.unchanged_messages.map(&:uid) == [7],
      "the no-op update is classified unchanged")
check(flag_set(inbox.message(generation: 200, uid: 8)) == %i[Answered Seen],
      "UID 8 current flags reflect the incremental change")
check(inbox.last_reconciliation.generation.id == 200,
      "daily increments do not trigger a scope re-verification / new generation")

puts "== Round handles and alias entry points =="
old_round = inbox.round(100)
check(old_round.message(42).evidence == old_evidence,
      "Round handle binds operations to the old generation")
old_round.ingest(uid: 42, add_flags: [:Draft])
check(old_42.flagged?(:Draft) && old_42.flagged?(:Flagged),
      "STORE-style +FLAGS delta through the old round updates old 42 only")
check(!new_7.flagged?(:Draft),
      "a delta through the old round cannot reach new UID 7")

check(Net::IMAP::MailboxSync.equal?(Net::IMAP::MailboxLedger),
      "Net::IMAP::MailboxSync is the same ledger class")
check(Net::IMAP::MailboxTracker.equal?(Net::IMAP::MailboxLedger),
      "Net::IMAP::MailboxTracker alias resolves")
check(Net::IMAP::MailboxReconciler.equal?(Net::IMAP::MailboxLedger),
      "Net::IMAP::MailboxReconciler alias resolves")

puts "== Real net-imap response adapter (parsed FETCH) =="
parser = Net::IMAP::ResponseParser.new
untagged = parser.parse("* 7 FETCH (UID 7 FLAGS (\\Seen \\Flagged))\r\n")
check(untagged.is_a?(Net::IMAP::UntaggedResponse) && untagged.name == "FETCH",
      "ResponseParser yields an UntaggedResponse(FETCH)")
parsed = untagged.data
check(parsed.is_a?(Net::IMAP::FetchData), "the wrapped payload is a FetchData")
check(parsed.uid == 7, "FetchData adapter reads UID 7")
check(parsed.flags == [:Seen, :Flagged],
      "wire flag tokens normalize to Net::IMAP symbols (got #{parsed.flags.inspect})")

address = Net::IMAP::Address.new("Sender", nil, "example", "test")
envelope = Net::IMAP::Envelope.new(
  "Mon, 11 Dec 2026 10:00:00 +0800",
  "Relocated message",
  [address], nil, nil, nil, nil, nil, nil,
  old_evidence
)
fetch = Net::IMAP::FetchData.new(
  7,
  { "UID" => 7, "FLAGS" => [:Seen, :Flagged], "ENVELOPE" => envelope }
)
check(fetch.envelope.message_id == old_evidence,
      "adapter extracts stable evidence from ENVELOPE Message-ID")

adapter_ledger = Net::IMAP::MailboxLedger.new("adapter")
adapter_ledger.reconcile(generation: 300, messages: [fetch, untagged])
adapted = adapter_ledger.message(generation: 300, uid: 7)
check(adapted.evidence == old_evidence && flag_set(adapted) == %i[Flagged Seen],
      "FETCH data and wrapped UntaggedResponse feed reconcile directly")
check(adapted.receipts.size == 2 && adapted.receipts.map(&:kind) == %i[snapshot snapshot],
      "each listing return is retained as a historical snapshot receipt")

puts
puts "All #{$checks} scenario checks passed."
