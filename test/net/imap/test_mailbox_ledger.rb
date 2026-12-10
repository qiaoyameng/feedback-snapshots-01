# frozen_string_literal: true

require "net/imap"
require "test/unit"

class MailboxLedgerTest < Net::IMAP::TestCase
  Ledger = Net::IMAP::MailboxLedger

  OLD_GENERATION = 100
  NEW_GENERATION = 200
  OLD_UID = 42
  REUSED_UID = 42
  RELOCATED_UID = 7
  OLD_EVIDENCE = "<confirmed-old-42@example.test>"
  NEW_EVIDENCE = "<brand-new-42@example.test>"
  KEEP_EVIDENCE = "<confirmed-keep-1@example.test>"

  def setup_standard_scenario
    @registry = Ledger::Registry.new
    @inbox = @registry[:INBOX]
    @sent = @registry[:Sent]

    @inbox.reconcile(
      generation: OLD_GENERATION,
      messages: [
        { uid: 1, evidence: KEEP_EVIDENCE, flags: [:Seen] },
        { uid: OLD_UID, evidence: OLD_EVIDENCE, flags: [:Seen] }
      ]
    )
    @sent.reconcile(
      generation: 500,
      messages: [{ uid: 9, evidence: "<sent-9@example.test>", flags: [:Seen] }]
    )

    @report = @inbox.reconcile(
      generation: NEW_GENERATION,
      messages: [
        { uid: RELOCATED_UID, evidence: OLD_EVIDENCE, flags: [:Seen] },
        { uid: 8, evidence: KEEP_EVIDENCE, flags: [:Seen] },
        { uid: REUSED_UID, evidence: NEW_EVIDENCE, flags: [] }
      ]
    )
  end

  test "reconcile classifies the reused UID as genuinely new" do
    setup_standard_scenario

    assert_equal [REUSED_UID], @report.new_uids
    assert_equal [REUSED_UID], @report.new_messages.map(&:uid)
    new_message = @inbox.message(generation: NEW_GENERATION, uid: REUSED_UID)
    assert_equal NEW_EVIDENCE, new_message.evidence
    assert_equal [], new_message.flags
  end

  test "confirmed evidence links the old UID 42 to the new UID 7" do
    setup_standard_scenario

    assert_equal({ 1 => 8, OLD_UID => RELOCATED_UID }, @report.mapping)
    link = @report.correlations.find { |c| c.evidence == OLD_EVIDENCE }
    assert_not_nil link
    assert_equal OLD_GENERATION, link.old_generation_id
    assert_equal OLD_UID, link.old_uid
    assert_equal NEW_GENERATION, link.new_generation_id
    assert_equal RELOCATED_UID, link.new_uid
    assert_same @inbox.message(generation: OLD_GENERATION, uid: OLD_UID), link.old_message
    assert_same @inbox.message(generation: NEW_GENERATION, uid: RELOCATED_UID), link.new_message

    relocated = @inbox.message(generation: NEW_GENERATION, uid: RELOCATED_UID)
    assert_equal OLD_EVIDENCE, relocated.evidence
  end

  test "the new list excludes every evidence-correlated relocation" do
    setup_standard_scenario

    assert(@report.new_messages.none? { |message| message.evidence == OLD_EVIDENCE })
    assert(@report.correlated?)
    assert_equal [1, OLD_UID], @report.correlations.map(&:old_uid).sort
  end

  test "a late old-generation flagged return revises only the old historical record" do
    setup_standard_scenario

    receipt = @inbox.ingest(
      generation: OLD_GENERATION,
      uid: OLD_UID,
      flags: [:Seen, :Flagged],
      kind: :flags
    )

    assert_equal OLD_GENERATION, receipt.generation_id
    assert_equal OLD_UID, receipt.uid
    assert_equal [:Seen, :Flagged], receipt.flags

    old_message = @inbox.message(generation: OLD_GENERATION, uid: OLD_UID)
    assert_equal [:Seen, :Flagged], old_message.flags
    assert_equal 2, old_message.receipts.size
    assert_equal :snapshot, old_message.receipts.first.kind
    assert_equal :flags, old_message.receipts.last.kind

    new_relocated = @inbox.message(generation: NEW_GENERATION, uid: RELOCATED_UID)
    assert_equal [:Seen], new_relocated.flags
    assert_equal 1, new_relocated.receipts.size

    new_42 = @inbox.message(generation: NEW_GENERATION, uid: REUSED_UID)
    assert_equal [], new_42.flags
    assert_equal 1, new_42.receipts.size

    assert_equal [:Seen], @sent.message(generation: 500, uid: 9).flags
  end

  test "a valid same-generation increment changes only the current message state" do
    setup_standard_scenario

    @inbox.ingest(
      generation: NEW_GENERATION,
      uid: RELOCATED_UID,
      flags: [:Seen, :Flagged],
      kind: :increment
    )

    relocated = @inbox.message(generation: NEW_GENERATION, uid: RELOCATED_UID)
    assert_equal [:Seen, :Flagged], relocated.flags
    assert_equal 2, relocated.receipts.size

    snapshot = relocated.receipts.first
    assert_equal :snapshot, snapshot.kind
    assert_equal [:Seen], snapshot.flags
    assert_equal [:Seen, :Flagged], relocated.receipts.last.flags

    new_42 = @inbox.message(generation: NEW_GENERATION, uid: REUSED_UID)
    assert_equal [], new_42.flags
    assert_equal 1, new_42.receipts.size

    old_42 = @inbox.message(generation: OLD_GENERATION, uid: OLD_UID)
    assert_equal [:Seen], old_42.flags
    assert_equal 1, old_42.receipts.size
  end

  test "history queries return the append-only receipts across and within generations" do
    setup_standard_scenario
    @inbox.ingest(generation: OLD_GENERATION, uid: OLD_UID, flags: [:Seen, :Flagged])
    @inbox.ingest(generation: NEW_GENERATION, uid: RELOCATED_UID, flags: [:Seen, :Flagged])

    old_history = @inbox.history(OLD_UID, generation: OLD_GENERATION)
    assert_equal 2, old_history.size
    assert_equal [2, 6], old_history.map(&:sequence)
    assert old_history.each_cons(2).all? { |a, b| a.sequence < b.sequence }

    new_history = @inbox.history(RELOCATED_UID, generation: NEW_GENERATION)
    assert_equal 2, new_history.size
    assert_equal [3, 7], new_history.map(&:sequence)

    evidence_history = @inbox.history(evidence: OLD_EVIDENCE)
    assert_equal 4, evidence_history.size
    # Global observation order interleaves the new-generation snapshot with the
    # late old-generation return; routing keeps each one on its own generation.
    assert_equal [OLD_GENERATION, NEW_GENERATION, OLD_GENERATION, NEW_GENERATION],
                 evidence_history.map(&:generation_id)
    late_old = evidence_history.find { |receipt| receipt.sequence == 6 }
    assert_equal :update, late_old.kind
    assert_equal [:Seen, :Flagged], late_old.flags

    assert_equal 7, @inbox.all_receipts.size
    assert_equal (1..7).to_a, @inbox.all_receipts.map(&:sequence)
  end

  test "apply_changes tracks only actual same-generation changes" do
    setup_standard_scenario

    changes = @inbox.apply_changes(
      [
        { uid: RELOCATED_UID, flags: [:Seen] },
        { uid: 8, flags: [:Seen, :Answered] }
      ],
      generation: NEW_GENERATION
    )

    assert_equal [8], changes.changed_uids
    assert_equal [RELOCATED_UID], changes.unchanged_messages.map(&:uid)
    assert changes.changed?
    assert_equal 2, changes.receipts.size
    assert_equal [:Seen, :Answered],
                 @inbox.message(generation: NEW_GENERATION, uid: 8).flags
    assert_equal [:Seen],
                 @inbox.message(generation: NEW_GENERATION, uid: RELOCATED_UID).flags

    assert_equal NEW_GENERATION, @inbox.last_reconciliation.generation.id
  end

  test "STORE-style add and remove flag deltas project onto current state" do
    ledger = Ledger.new("INBOX", clock: -> { Time.utc(2026, 12, 11) })
    ledger.reconcile(generation: 1, messages: [{ uid: 42, evidence: "e", flags: [:Seen] }])

    ledger.ingest(generation: 1, uid: 42, add_flags: [:Flagged])
    message = ledger.message(generation: 1, uid: 42)
    assert_equal %i[Flagged Seen], message.flags.sort
    assert message.flagged?(:Flagged)

    ledger.ingest(generation: 1, uid: 42, remove_flags: [:Seen])
    assert_equal [:Flagged], ledger.message(generation: 1, uid: 42).flags
    assert_equal 3, message.receipts.size
    assert_equal Time.utc(2026, 12, 11), message.receipts.last.at
  end

  test "wire flag tokens are normalized to net-imap symbol representation" do
    assert_equal :Seen, Ledger.normalize_flag("\\Seen")
    assert_equal :Flagged, Ledger.normalize_flag("\\Flagged")
    assert_equal :Seen, Ledger.normalize_flag(:Seen)
    assert_equal "$Forwarded", Ledger.normalize_flag("$Forwarded")
    assert_equal [:Seen, :Flagged], Ledger.normalize_flags(["\\Seen", "\\Flagged"])
    assert_nil Ledger.normalize_flags(nil)
  end

  test "numeric string generation ids coerce to integers" do
    ledger = Ledger.new
    ledger.reconcile(generation: "100", messages: [{ uid: 1, evidence: "e" }])
    assert_equal 100, ledger.current_generation_id
    assert_kind_of Ledger::Generation, ledger.generation("100")
    assert ledger.round("100").message(1)
  end

  test "Round handles scope every operation to one generation" do
    setup_standard_scenario

    old_round = @inbox.round(OLD_GENERATION)
    new_round = @inbox.round(NEW_GENERATION)

    assert_equal OLD_GENERATION, old_round.generation_id
    assert_equal OLD_EVIDENCE, old_round.message(OLD_UID).evidence
    assert_equal OLD_EVIDENCE, new_round.message(RELOCATED_UID).evidence

    old_round.ingest(uid: OLD_UID, flags: ["\\Seen", "\\Draft"])
    assert_equal %i[Draft Seen], old_round.message(OLD_UID).flags.sort
    refute new_round.message(RELOCATED_UID).flagged?(:Draft)
    assert_equal 2, old_round.receipts_for(OLD_UID).size
    assert_equal 1, new_round.receipts_for(RELOCATED_UID).size
  end

  test "Registry keeps mailboxes independent and creates ledgers on demand" do
    registry = Ledger::Registry.new
    inbox = registry["INBOX"]
    assert_same inbox, registry[:INBOX]
    assert registry.key?("INBOX")
    assert_equal ["INBOX"], registry.keys
    assert_equal 1, registry.size

    other = Ledger.new("Archive")
    assert_same other, registry.register("Archive", other)
    assert_same other, registry.fetch("Archive")

    seen = []
    registry.each { |name, ledger| seen << [name, ledger] }
    assert_equal %w[INBOX Archive], seen.map(&:first)

    registry.clear
    assert_equal 0, registry.size
  end

  test "a registered second mailbox keeps delivering through the first box's churn" do
    registry = Ledger::Registry.new
    inbox = registry["inbox"]
    deliveries = registry["deliveries"]

    inbox.reconcile(generation: 1, messages: [{ uid: 42, evidence: "a", flags: [] }])
    inbox.reconcile(generation: 2, messages: [{ uid: 7, evidence: "a", flags: [] },
                                              { uid: 42, evidence: "b", flags: [] }])
    inbox.ingest(generation: 1, uid: 42, flags: [:Flagged])

    deliveries.reconcile(generation: 9, messages: [{ uid: 1, evidence: "d", flags: [:Seen] }])
    deliveries.ingest(generation: 9, uid: 1, flags: [:Seen, :Answered])

    assert_equal [:Seen, :Answered], deliveries.message(generation: 9, uid: 1).flags
    assert_equal 2, deliveries.message(generation: 9, uid: 1).receipts.size
    assert_equal [42], inbox.report.new_uids
  end

  test "FetchData and UntaggedResponse objects are accepted as entries" do
    parser = Net::IMAP::ResponseParser.new
    untagged = parser.parse("* 7 FETCH (UID 7 FLAGS (\\Seen \\Flagged))\r\n")
    assert_kind_of Net::IMAP::UntaggedResponse, untagged

    envelope = Net::IMAP::Envelope.new(
      nil, "Subject", nil, nil, nil, nil, nil, nil, nil, OLD_EVIDENCE
    )
    fetch = Net::IMAP::FetchData.new(
      7, "UID" => 7, "FLAGS" => [:Seen, :Flagged], "ENVELOPE" => envelope
    )

    ledger = Ledger.new
    report = ledger.reconcile(generation: 300, messages: [fetch, untagged])
    assert_equal [7], report.new_uids
    assert_equal [], report.correlations
    message = ledger.message(generation: 300, uid: 7)
    assert_equal OLD_EVIDENCE, message.evidence
    assert_equal [:Seen, :Flagged], message.flags
    assert_equal 2, message.receipts.size
  end

  test "MailboxLedger.build replays ordered rounds" do
    ledger = Ledger.build([
      { generation: 1, messages: [{ uid: 42, evidence: "a", flags: [:Seen] }] },
      { generation: 2, messages: [{ uid: 7, evidence: "a", flags: [:Seen] },
                                    { uid: 42, evidence: "b", flags: [] }] }
    ], mailbox: "INBOX")

    assert_equal "INBOX", ledger.mailbox
    assert_equal [42], ledger.new_uids
    assert_equal({ 42 => 7 }, ledger.mapping)
    assert_equal 2, ledger.generations.size
    assert_equal 3, ledger.all_receipts.size
  end

  test "unknown generation and message raise descriptive errors" do
    ledger = Ledger.new
    assert_raise(Ledger::UnknownGenerationError) do
      ledger.ingest(generation: 999, uid: 1, flags: [:Seen])
    end

    ledger.reconcile(generation: 1, messages: [{ uid: 1, evidence: "e" }])
    assert_raise(Ledger::UnknownMessageError) { ledger.message(generation: 1, uid: 123) }
    assert_nil ledger.find_message(generation: 1, uid: 123)

    assert_raise(ArgumentError) { ledger.reconcile(messages: []) }
    assert_raise(ArgumentError) { ledger.reconcile(generation: 1) }
    assert_raise(ArgumentError) { ledger.ingest(generation: 1) }
  end

  test "same-generation reconciliation refreshes scope without cross-generation reports" do
    ledger = Ledger.new
    ledger.reconcile(generation: 1, messages: [
      { uid: 1, evidence: "a", flags: [:Seen] },
      { uid: 2, evidence: "b", flags: [] }
    ])
    report = ledger.reconcile(generation: 1, messages: [
      { uid: 1, evidence: "a", flags: [:Seen, :Flagged] },
      { uid: 2, evidence: "b", flags: [] }
    ])

    assert_equal [], report.correlations
    assert_equal [1, 2], report.messages.map(&:uid)
    assert_equal [:Seen, :Flagged], ledger.message(generation: 1, uid: 1).flags
    assert_equal 2, ledger.message(generation: 1, uid: 1).receipts.size
    assert_equal 2, ledger.messages(generation: 1).size
  end

  test "missing old messages are reported at a generation boundary" do
    ledger = Ledger.new
    ledger.reconcile(generation: 1, messages: [
      { uid: 1, evidence: "kept", flags: [] },
      { uid: 2, evidence: "gone", flags: [] }
    ])
    report = ledger.reconcile(generation: 2, messages: [
      { uid: 9, evidence: "kept", flags: [] },
      { uid: 42, evidence: "fresh", flags: [] }
    ])

    assert_equal [42], report.new_uids
    assert_equal({ 1 => 9 }, report.mapping)
    assert_equal ["gone"], report.missing.map(&:evidence)
    assert_equal [2], report.missing_uids
  end

  test "compatibility constants and require shims resolve to the ledger" do
    assert_same Ledger, Net::IMAP::MailboxSync
    assert_same Ledger, Net::IMAP::MailboxTracker
    assert_same Ledger, Net::IMAP::MailboxReconciler
    assert_same Ledger, Net::IMAP::MailboxStateLedger
    assert_same Ledger, Net::IMAP::MailboxState
    assert_same Ledger, Net::IMAP::MailboxGeneration

    require "net/imap/mailbox_sync"
    require "net/imap/mailbox_tracker"
    require "net/imap/mailbox_reconciler"
    require "net/imap/mailbox_generation"
    require "net/imap/mailbox_state"
    require "net/imap/mailbox_ledger"
    assert_same Ledger, Net::IMAP::MailboxSync
    assert_same Ledger, Net::IMAP::MailboxGeneration
  end

  test "receipts are immutable value objects with monotonic sequence" do
    setup_standard_scenario
    first = @inbox.all_receipts.first
    assert_kind_of Ledger::Receipt, first
    assert_respond_to first, :sequence
    assert_respond_to first, :generation_id
    assert_respond_to first, :flags
    assert_raise(NoMethodError) { first.sequence = 99 }
  end
end
