# frozen_string_literal: true

require "test/unit"
require "tmpdir"
require "fileutils"

$LOAD_PATH.unshift(File.expand_path("../../../lib", __dir__))
require "net/imap"

MC = Net::IMAP::MailboxCollect

class MailboxCollectTest < Test::Unit::TestCase
  BOX_A = "Box-A-empty-search"
  BOX_B = "Box-B-paged-mismatch"
  BOX_C = "Box-C-count-only"
  SHARED = "shared-conn"

  def message(position, uid, subject = "message-#{position}")
    body = "Subject: #{subject}\r\nMessage-ID: <#{uid}@example>\r\n\r\nbody #{position}\r\n"
    MC::Message.new(position: position, seqno: position, uid: uid,
                    subject: subject, size: body.bytesize,
                    sha256: MC::RangeSupport.sha256_hex(body), body: body)
  end

  def canonical_trace
    MC::Trace.build(source: "test-canonical") do |trace|
      trace.query_spec(mailbox: BOX_A, kind: :search,
                       criteria: ["ALL"], pagination: :complete, attributes: ["UID"])
      trace.query_spec(mailbox: BOX_B, kind: :sequence_fetch, page_size: 2,
                       pagination: :fixed_pages, attributes: ["UID", "BODY.PEEK[]"])
      trace.query_spec(mailbox: BOX_C, kind: :sequence_fetch, page_size: 2,
                       pagination: :tail_window, attributes: ["UID", "BODY.PEEK[]"])

      trace.count(mailbox: BOX_A, exists: 0, source: :select)
      trace.request(mailbox: BOX_A, request_id: "A-SEARCH", tag: "A1",
                    command: "SEARCH ALL", complete: true)
      trace.page(mailbox: BOX_A, request_id: "A-SEARCH", tag: "A1",
                 command: "SEARCH ALL", empty: true, complete: true)
      trace.request(mailbox: BOX_A, request_id: "A-FETCH", tag: "A2",
                    command: "FETCH 1:* (UID)", set: "1:*", complete: true)
      trace.page(mailbox: BOX_A, request_id: "A-FETCH", tag: "A2",
                 command: "FETCH 1:* (UID)", set: "1:*", empty: true, complete: true)

      trace.count(mailbox: BOX_B, conn: SHARED, exists: 6, source: :select)
      trace.request(mailbox: BOX_B, conn: SHARED, request_id: "B1", tag: "B1T",
                    command: "FETCH 1:2 (UID BODY.PEEK[])", set: "1:2", ordinal_range: 1..2)
      trace.page(mailbox: BOX_B, conn: SHARED, request_id: "B1", tag: "B1T",
                 command: "FETCH 1:2", set: "1:2", covered_range: 1..2,
                 items: [message(1, 101), message(2, 102)])
      trace.request(mailbox: BOX_B, conn: SHARED, request_id: "B2", tag: "B2T",
                    command: "FETCH 3:4", set: "3:4", ordinal_range: 3..4)
      trace.page(mailbox: BOX_B, conn: SHARED, request_id: "B2", tag: "B2T",
                 command: "FETCH 3:4", set: "3:4", covered_range: 3..4, empty: true)
      trace.request(mailbox: BOX_B, conn: SHARED, request_id: "B3", tag: "B3T",
                    command: "FETCH 5:6", set: "5:6", ordinal_range: 5..6)
      trace.page(mailbox: BOX_B, conn: SHARED, request_id: "B3", tag: "B3T",
                 command: "FETCH 5:6", set: "5:6", covered_range: 3..4, empty: true,
                 origin_request_id: "B2", note: "mismatched old empty page")

      trace.switch(conn: SHARED, from_mailbox: BOX_B, to_mailbox: BOX_C)
      trace.count(mailbox: BOX_C, conn: SHARED, exists: 5, source: :select)
      trace.request(mailbox: BOX_C, conn: SHARED, request_id: "C1", tag: "C1T",
                    command: "FETCH 1:2", set: "1:2", ordinal_range: 1..2)
      trace.page(mailbox: BOX_C, conn: SHARED, request_id: "C1", tag: "C1T",
                 command: "FETCH 1:2", set: "1:2", covered_range: 1..2,
                 items: [message(1, 201), message(2, 202)])
      trace.count(mailbox: BOX_C, conn: SHARED, exists: 5, source: :status,
                  confirmed_remaining: 3..5)

      trace.page(mailbox: BOX_B, conn: SHARED, arrived_mailbox: BOX_C,
                 request_id: "B1", tag: "B1T", covered_range: 1..2,
                 items: [message(1, 101), message(2, 102)],
                 note: "stale B page after switch")
      trace.page(mailbox: BOX_B, conn: SHARED, arrived_mailbox: BOX_C,
                 request_id: "B2", tag: "B2T", covered_range: 3..4, empty: true,
                 note: "stale B empty page after switch")
    end
  end

  def seeded_archive(root)
    archive = MC::ArchiveStore.new(root: root)
    archive.seed_message!(BOX_B, 1, message(1, 101).body, uid: 101)
    archive.seed_message!(BOX_B, 2, message(2, 102).body, uid: 102)
    archive.seed_message!(BOX_C, 1, message(1, 201).body, uid: 201)
    archive.seed_message!(BOX_C, 2, message(2, 202).body, uid: 202)
    archive
  end

  def test_aliases_are_loaded
    assert_equal MC, Net::IMAP::Collection
    assert_equal MC::Collector, Net::IMAP::MailboxCollector
  end

  def test_three_zero_sources_and_settlements
    archive = MC::ArchiveStore.new
    audit = MC.audit(canonical_trace, archive: archive)

    assert_equal :closed_confirmed_empty, audit[BOX_A].settlement
    assert_includes audit[BOX_A].findings.map(&:kind), MC::ZERO_COMPLETE_SEARCH_EMPTY
    assert audit[BOX_A].complete_empty_fetch?

    assert_equal :recovery_required, audit[BOX_B].settlement
    b_kinds = audit[BOX_B].findings.map(&:kind)
    assert_includes b_kinds, MC::ZERO_PAGED_EMPTY_REMAINING
    assert_includes b_kinds, MC::ZERO_MISMATCHED_PAGE
    assert_equal [3, 4, 5, 6], audit[BOX_B].audit_unconfirmed_positions

    assert_equal :recovery_required, audit[BOX_C].settlement
    assert_includes audit[BOX_C].findings.map(&:kind), MC::ZERO_COUNT_ONLY
    assert_equal [3, 4, 5], audit[BOX_C].audit_unconfirmed_positions
  end

  def test_complete_search_empty_alone_settles_box
    trace = MC::Trace.build do |t|
      t.count(mailbox: "Solo", exists: 0)
      t.request(mailbox: "Solo", request_id: "r1", tag: "t1", command: "SEARCH ALL", complete: true)
      t.page(mailbox: "Solo", request_id: "r1", tag: "t1", command: "SEARCH ALL", empty: true, complete: true)
    end
    audit = MC.audit(trace)
    assert_equal :closed_confirmed_empty, audit["Solo"].settlement
    assert_nil audit["Solo"].audit_unconfirmed_positions
  end

  def test_bounded_empty_page_never_closes_its_range
    trace = MC::Trace.build do |t|
      t.count(mailbox: "Paged", exists: 4)
      t.request(mailbox: "Paged", request_id: "r1", tag: "t1",
                command: "FETCH 1:2", set: "1:2", ordinal_range: 1..2)
      t.page(mailbox: "Paged", request_id: "r1", tag: "t1",
             command: "FETCH 1:2", covered_range: 1..2, empty: true)
    end
    audit = MC.audit(trace)
    ledger = audit["Paged"]
    assert_equal :matched_empty_bounded, ledger.pages.first.association
    assert_equal [1, 2, 3, 4], ledger.audit_unconfirmed_positions
    assert_equal :recovery_required, ledger.settlement
  end

  def test_mismatched_empty_page_retains_original_association
    trace = MC::Trace.build do |t|
      t.count(mailbox: "M", exists: 6)
      t.request(mailbox: "M", request_id: "old", tag: "old-tag",
                command: "FETCH 3:4", set: "3:4", ordinal_range: 3..4)
      t.request(mailbox: "M", request_id: "cur", tag: "cur-tag",
                command: "FETCH 5:6", set: "5:6", ordinal_range: 5..6)
      t.page(mailbox: "M", request_id: "cur", tag: "cur-tag",
             command: "FETCH 5:6", covered_range: 3..4, empty: true,
             origin_request_id: "old")
    end
    ledger = MC.audit(trace)["M"]
    mismatch = ledger.mismatched_pages.first
    assert_equal :range_mismatch, mismatch.association
    assert_equal "cur", mismatch.wire_request_id
    assert_equal "old", mismatch.origin_request_id
    assert_equal 3..4, mismatch.content_range
    assert_equal 5..6, mismatch.wire_range
    assert_equal [1, 2, 3, 4, 5, 6], ledger.audit_unconfirmed_positions
  end

  def test_shared_connection_stale_pages_stay_in_origin_ledger
    audit = MC.audit(canonical_trace)
    c_ledger = audit[BOX_C]
    assert_equal 2, c_ledger.foreign_arrivals.size
    assert c_ledger.foreign_arrivals.all? { |item| item[:origin_mailbox] == BOX_B }
    assert_equal [1, 2], c_ledger.matched_positions.to_a.sort

    b_ledger = audit[BOX_B]
    associations = b_ledger.cross_scope_routed.map { |account| account[:association] }
    assert_includes associations, :duplicate_stale
    assert_includes associations, :stale_foreign
    assert_equal [1, 2], b_ledger.matched_positions.to_a.sort
  end

  def test_planner_reuses_each_query_representation_and_skips_archive
    Dir.mktmpdir do |root|
      archive = seeded_archive(root)
      audit = MC.audit(canonical_trace, archive: archive)
      plan = MC::RecoveryPlanner.new(audit, archive: archive).plan

      assert_equal [], plan.requests_for(BOX_A)
      assert_equal ["3:4", "5:6"], plan.requests_for(BOX_B).map(&:sequence_set)
      assert_equal ["3:5"], plan.requests_for(BOX_C).map(&:sequence_set)
      assert_equal [1, 2], plan.skipped_archived[BOX_B]
      assert_equal [1, 2], plan.skipped_archived[BOX_C]

      b_query = plan.requests_for(BOX_B).first.query
      assert_equal :fixed_pages, b_query.pagination
      assert_equal 2, b_query.page_size
      c_query = plan.requests_for(BOX_C).first.query
      assert_equal :tail_window, c_query.pagination
    end
  end

  def test_count_alone_does_not_skip_empty_or_unverified_positions
    trace = MC::Trace.build do |t|
      t.query_spec(mailbox: "Count", kind: :sequence_fetch, page_size: 2,
                   pagination: :fixed_pages)
      t.count(mailbox: "Count", exists: 5, source: :status)
      t.request(mailbox: "Count", request_id: "p1", tag: "t1",
                command: "FETCH 1:2", set: "1:2", ordinal_range: 1..2)
      t.page(mailbox: "Count", request_id: "p1", tag: "t1",
             covered_range: 1..2, items: [message(1, 301), message(2, 302)])
    end
    archive = MC::ArchiveStore.new
    audit = MC.audit(trace, archive: archive)
    plan = MC::RecoveryPlanner.new(audit, archive: archive).plan
    assert_equal ["3:4", "5"], plan.requests_for("Count").map(&:sequence_set)
  end

  def test_runner_recovers_outstanding_and_persists_archive
    Dir.mktmpdir do |root|
      archive = seeded_archive(root)
      audit = MC.audit(canonical_trace, archive: archive)
      plan = MC::RecoveryPlanner.new(audit, archive: archive).plan
      server = MC::ScriptedConnection.new(
        BOX_A => { messages: [] },
        BOX_B => { messages: (1..6).map { |pos| message(pos, 100 + pos) } },
        BOX_C => { messages: (1..5).map { |pos| message(pos, 200 + pos) } }
      )
      result = MC::RecoveryRunner.new(server, archive: archive).run(plan)

      assert result.success?, result.anomalies.inspect
      assert_equal ["3:4", "5:6"], server.fetch_sets_for(BOX_B)
      assert_equal ["3:5"], server.fetch_sets_for(BOX_C)
      assert_equal [3, 4, 5, 6], result.resolved_positions(BOX_B)
      assert_equal [3, 4, 5], result.resolved_positions(BOX_C)
      assert_equal (1..6).to_a, archive.confirmed_positions(BOX_B)
      assert_equal (1..5).to_a, archive.confirmed_positions(BOX_C)

      second = MC::RecoveryPlanner.new(audit, archive: archive).plan
      assert_equal [], second.actions
      remaining = result.remaining_unconfirmed(audit)
      assert_equal [], remaining[BOX_B]
      assert_equal [], remaining[BOX_C]
    end
  end

  def test_runner_rejects_out_of_range_page_and_retries
    connection = Class.new do
      attr_reader :requests

      def initialize
        @requests = []
      end

      def select(mailbox); @requests << [:select, mailbox]; 3; end

      def fetch(set, _attributes = MC::DEFAULT_FETCH_ATTRIBUTES)
        @requests << [:fetch, set]
        [MC::ScriptedConnection::ScriptedFetch.new(
          seqno: 99, attr: { "UID" => 999, "BODY[]" => "wrong-range" }
        )]
      end
    end.new

    trace = MC::Trace.build do |t|
      t.query_spec(mailbox: "Bad", kind: :sequence_fetch, page_size: 2)
      t.count(mailbox: "Bad", exists: 4)
    end
    audit = MC.audit(trace)
    plan = MC::RecoveryPlanner.new(audit, archive: MC::ArchiveStore.new).plan
    assert_equal ["1:2", "3:4"], plan.actions.map(&:sequence_set)

    archive = MC::ArchiveStore.new
    result = MC::RecoveryRunner.new(connection, archive: archive).run(plan)
    refute result.success?
    assert_equal 4, result.anomalies.size
    assert_equal 2, result.unresolved_actions.size
    assert_equal [[:select, "Bad"], [:fetch, "1:2"], [:fetch, "1:2"],
                  [:fetch, "3:4"], [:fetch, "3:4"]], connection.requests
    assert_equal [], archive.confirmed_positions("Bad")
  end

  def test_runner_retries_empty_recovery_page
    connection = Class.new do
      def select(_mailbox); 1; end
      def fetch(_set, _attrs = nil); []; end
    end.new
    trace = MC::Trace.build do |t|
      t.query_spec(mailbox: "EmptyRec", kind: :sequence_fetch, page_size: 1)
      t.count(mailbox: "EmptyRec", exists: 1)
    end
    audit = MC.audit(trace)
    plan = MC::RecoveryPlanner.new(audit, archive: MC::ArchiveStore.new).plan
    result = MC::RecoveryRunner.new(connection, archive: MC::ArchiveStore.new).run(plan)
    refute result.success?
    assert_equal 2, result.anomalies.size
    assert_equal :empty_recovery_page, result.anomalies.first[:kind]
  end

  def test_file_archive_survives_new_store_and_never_rereads
    Dir.mktmpdir do |root|
      archive = MC::ArchiveStore.new(root: root)
      archive.seed_message!(BOX_B, 1, message(1, 101).body, uid: 101)
      assert archive.confirmed?(BOX_B, 1)
      assert File.file?(File.join(root, MC::RangeSupport.slug(BOX_B), "1.json"))

      reopened = MC::ArchiveStore.new(root: root)
      assert reopened.confirmed?(BOX_B, 1)
      assert_equal [1], reopened.confirmed_positions(BOX_B)

      trace = MC::Trace.build do |t|
        t.query_spec(mailbox: BOX_B, kind: :sequence_fetch, page_size: 2,
                     pagination: :fixed_pages)
        t.count(mailbox: BOX_B, exists: 2)
      end
      audit = MC.audit(trace, archive: reopened)
      plan = MC::RecoveryPlanner.new(audit, archive: reopened).plan
      assert_equal ["2"], plan.actions.map(&:sequence_set)
    end
  end

  def test_trace_json_roundtrip
    trace = canonical_trace
    restored = MC::Trace.from_json(trace.to_json)
    assert_equal trace.events.size, restored.events.size
    assert_equal trace.queries.keys.sort, restored.queries.keys.sort
    mismatch_event = restored.events.find { |event| event.kind == :page && event.origin_request_id == "B2" }
    assert_equal [3, 4], mismatch_event.covered_range
  end

  def test_audit_ledger_is_json_safe
    audit = MC.audit(canonical_trace)
    json = JSON.generate(audit.to_h)
    reparsed = JSON.parse(json)
    assert_equal 3, reparsed["mailboxes"].size
    b_box = reparsed["mailboxes"].find { |box| box["mailbox"] == BOX_B }
    assert_equal [3, 4, 5, 6], b_box["unconfirmed_positions"]
  end
end
