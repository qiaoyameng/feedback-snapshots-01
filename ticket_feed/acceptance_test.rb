#!/usr/bin/env ruby
# frozen_string_literal: true

# Acceptance scenario for the versioned, snapshot-consistent Sequel work-order
# feed described in the task.
#
# Run from the repository root:
#
#   ruby ticket_feed/acceptance_test.rb
#
# If the `sqlite3` Ruby gem is installed it is used with the real Sequel
# SQLite adapter. Otherwise the suite falls back to
# ticket_feed/support/driver_shim/sqlite3.rb, a small driver shim backed by the
# system `sqlite3` CLI, so the exact same Sequel SQL runs against a real
# SQLite engine in offline environments.

REPO_ROOT = File.expand_path('..', __dir__)
$LOAD_PATH.unshift(File.join(REPO_ROOT, 'lib')) unless $LOAD_PATH.include?(File.join(REPO_ROOT, 'lib'))

begin
  require 'sqlite3'
  SQLITE_DRIVER_KIND = "sqlite3 gem #{SQLite3::VERSION}"
rescue LoadError
  $LOAD_PATH.unshift(File.join(__dir__, 'support', 'driver_shim'))
  require 'sqlite3'
  SQLITE_DRIVER_KIND = "CLI shim + system sqlite3 (#{SQLite3::VERSION} driver API)"
end

require 'minitest/autorun'
require 'json'
require 'open3'
require 'fileutils'
require_relative 'lib/ticket_feed'

class TicketFeedAcceptanceTest < Minitest::Test
  def setup
    @db_path = File.join(REPO_ROOT, '.gsb', 'tmp', "ticket_feed_acceptance_#{Process.pid}_#{name.gsub(/\W/, '_')}.db")
    FileUtils.mkdir_p(File.dirname(@db_path))
    FileUtils.rm_f(@db_path)
    @db = Sequel.connect("sqlite://#{@db_path}")
    @feed = TicketFeed::Feed.new(@db)
    seed_version_10(@feed)
  end

  def teardown
    @db&.disconnect
    FileUtils.rm_f(@db_path)
  end

  # The exact local dataset from the brief, at effective version 10:
  # tickets 1/2/3 tie at approved-score 100 (tie -> ticket number);
  # ticket 1 has three displayable tags; ticket 2 has a 999-score tag that is
  # NOT approved (must not influence sorting, but must appear in details);
  # ticket 3 has one approved tag; ticket 4 is not yet approved.
  def seed_version_10(feed)
    feed.create_schema!
    feed.record_version(10, 'baseline')
    {
      1 => '工单 1：支付回调超时',
      2 => '工单 2：报表导出失败',
      3 => '工单 3：登录页白屏',
      4 => '工单 4：新功能待审批'
    }.each { |ticket_no, title| feed.record_ticket(ticket_no: ticket_no, version: 10, title: title) }

    # tag_id, ticket_no, label, score, approved
    [
      [11, 1, '支付优先级', 100, true],
      [12, 1, '稳定性', 80, true],
      [13, 1, '文档补全', 30, false],
      [21, 2, '报表数据', 100, true],
      [22, 2, '高分但未批准的标签', 999, false],
      [31, 3, '登录白屏', 100, true],
      [41, 4, '新功能标签', 50, false]
    ].each do |tag_id, ticket_no, label, score, approved|
      feed.record_tag(
        tag_id: tag_id, ticket_no: ticket_no, version: 10,
        label: label, score: score, approved: approved
      )
    end
  end

  def test_01_full_versioned_snapshot_scenario
    puts "\n=================================================================="
    puts " TicketFeed acceptance | driver: #{SQLITE_DRIVER_KIND}"
    puts "=================================================================="

    # ---- Step 1: open version 10, first page of size 2 -------------------
    @feed.counter.reset!
    first_page = @feed.page(version: 10, page_size: 2)
    assert_sql_budget(@feed.counter)

    puts '[v10] first page (size 2): ' + format_page(first_page)
    assert_equal 10, first_page[:version]
    assert_equal [1, 2], ticket_numbers(first_page)
    assert_nil first_page[:prev_cursor], 'the first page has no previous cursor'
    assert first_page[:next_cursor], 'first page must return a continuation credential'

    credential = first_page[:next_cursor]
    decoded = TicketFeed::Cursor.decode(credential)
    assert_equal({ version: 10, page_size: 2, direction: :forward, score: 100, ticket_no: 2 }, decoded)
    puts "[v10] continuation credential decodes to: #{decoded.inspect}"

    ticket_one = find_ticket(first_page, 1)
    ticket_two = find_ticket(first_page, 2)

    # Tie at approved max 100 broken by ticket number: 1 before 2.
    assert_equal 100, ticket_one[:sort_score]
    assert_equal 11, ticket_one[:sort_evidence_tag_id]
    assert_equal 10, ticket_one[:sort_evidence_version]

    # Ticket 1 exposes ALL three displayable tags.
    assert_equal [11, 12, 13], ticket_one[:tags].map { |tag| tag[:tag_id] }
    tags_one = index_tags(ticket_one)
    assert tags_one[11][:approved] && tags_one[11][:score] == 100 && tags_one[11][:version] == 10
    assert tags_one[12][:approved] && tags_one[12][:score] == 80
    refute tags_one[13][:approved] && tags_one[13][:score] == 30

    # Ticket 2's 999-score unapproved tag is returned in details but does NOT
    # become the sort score/evidence.
    assert_equal 100, ticket_two[:sort_score], 'unapproved high score must not drive sorting'
    assert_equal 21, ticket_two[:sort_evidence_tag_id]
    assert_equal 10, ticket_two[:sort_evidence_version]
    tags_two = index_tags(ticket_two)
    assert tags_two[22], 'all displayable tags (including unapproved) must be handed to frontend'
    assert_equal 999, tags_two[22][:score]
    refute tags_two[22][:approved]
    assert tags_two[21][:approved] && tags_two[21][:score] == 100

    # ---- Step 2: publish version 11 with the three mutations --------------
    @feed.record_version(11, 'revoke t3 sole approved tag; lower t1 score; approve t4')
    # (a) revoke ticket 3's only approved tag: new effective row approved=0.
    @feed.record_tag(tag_id: 31, ticket_no: 3, version: 11, label: '登录白屏', score: 100, approved: false)
    # (b) lower ticket 1's actual (evidence) score: tag 11 moves 100 -> 45.
    @feed.record_tag(tag_id: 11, ticket_no: 1, version: 11, label: '支付优先级', score: 45, approved: true)
    # (c) approve the previously excluded ticket 4's tag, at score 90.
    @feed.record_tag(tag_id: 41, ticket_no: 4, version: 11, label: '新功能标签', score: 90, approved: true)
    puts '[v11] mutations published: t3 tag31 revoked; t1 tag11 score 100->45; t4 tag41 approved@90'

    # ---- Step 3: resume the v10 credential on ANOTHER connection ---------
    db2 = Sequel.connect("sqlite://#{@db_path}")
    feed2 = TicketFeed::Feed.new(db2)
    warm_sqlite_adapter(db2) # force the one-time sqlite_version feature probe
    feed2.counter.reset!
    resumed = feed2.page(cursor: credential, page_size: 2)
    assert_sql_budget(feed2.counter)

    puts '[v10 resume on connection #2]: ' + format_page(resumed)
    assert_equal 10, resumed[:version], 'cursor pins the snapshot version'
    assert_equal [3], ticket_numbers(resumed), 'v10 page 2 must still be ticket 3 only'
    assert_nil resumed[:next_cursor], 'ticket 3 is the last v10 ticket at page size 2'
    assert_empty resumed[:items].select { |item| item[:ticket_no] == 4 }, 'ticket 4 must not appear in the v10 snapshot'

    ticket_three = find_ticket(resumed, 3)
    assert_equal 100, ticket_three[:sort_score]
    assert_equal 31, ticket_three[:sort_evidence_tag_id]
    assert_equal 10, ticket_three[:sort_evidence_version]
    assert_equal 1, ticket_three[:tags].length
    tag_31_as_of_v10 = ticket_three[:tags].first
    assert_equal 31, tag_31_as_of_v10[:tag_id]
    assert_equal 100, tag_31_as_of_v10[:score]
    assert tag_31_as_of_v10[:approved], 'the v10 approved row must survive as the as-of detail'
    assert_equal 10, tag_31_as_of_v10[:version], 'detail must come from the v10 history row, not the v11 revocation'

    # Walking the whole v10 list after all v11 changes yields exactly 1,2,3
    # with no loss and no duplication, regardless of page size.
    assert_equal [1, 2, 3], feed2.all_ticket_numbers(version: 10, page_size: 2)
    assert_equal [1, 2, 3], feed2.all_ticket_numbers(version: 10, page_size: 1)
    assert_equal [1, 2, 3], feed2.all_ticket_numbers(version: 10, page_size: 3)

    # Re-reading v10 page 1 on the second connection still shows the old
    # score/evidence for ticket 1 (the v11 lowering is invisible at v10).
    v10_first_again = feed2.page(version: 10, page_size: 2)
    t1_v10_again = find_ticket(v10_first_again, 1)
    assert_equal 100, t1_v10_again[:sort_score]
    assert_equal 11, t1_v10_again[:sort_evidence_tag_id]
    tag11_v10 = index_tags(t1_v10_again)[11]
    assert_equal 100, tag11_v10[:score]
    assert_equal 10, tag11_v10[:version]

    # The credential must even work from a brand-new OS process/connection.
    worker_out = resume_worker_process(credential, 2)
    worker_page = JSON.parse(worker_out, symbolize_names: true)
    assert_equal 10, worker_page[:version]
    assert_equal [3], worker_page[:items].map { |item| item[:ticket_no] }
    assert_equal 100, worker_page[:items].first[:tags].first[:score]
    assert worker_page[:items].first[:tags].first[:approved]

    db2.disconnect

    # ---- Step 4: a freshly opened list starts at the NEW version (11) ------
    @feed.counter.reset!
    new_first = @feed.page(page_size: 2) # no version -> newest published
    assert_sql_budget(@feed.counter)
    assert_equal 11, new_first[:version], 'newly opened list must start from the newest version'
    puts '[v11 new list first page]: ' + format_page(new_first)
    assert_equal [2, 4], ticket_numbers(new_first), 'v11 order: t2(100) > t4(90) > t1(80); t3 excluded'
    assert_nil new_first[:prev_cursor]

    new_t2 = find_ticket(new_first, 2)
    assert_equal 100, new_t2[:sort_score]
    assert_equal 21, new_t2[:sort_evidence_tag_id], 't2 high unapproved tag 22 still ignored'
    new_t4 = find_ticket(new_first, 4)
    assert_equal 90, new_t4[:sort_score]
    assert_equal 41, new_t4[:sort_evidence_tag_id]
    t4_tag = index_tags(new_t4)[41]
    assert t4_tag[:approved] && t4_tag[:score] == 90 && t4_tag[:version] == 11

    # Next page of the new version.
    new_second = @feed.page(cursor: new_first[:next_cursor], page_size: 2)
    puts '[v11 new list next page]: ' + format_page(new_second)
    assert_equal [1], ticket_numbers(new_second)
    t1_v11 = find_ticket(new_second, 1)
    # tag 11 was lowered to 45; tag 12 (80, still approved at its v10 row)
    # is now ticket 1's best approved evidence.
    assert_equal 80, t1_v11[:sort_score]
    assert_equal 12, t1_v11[:sort_evidence_tag_id]
    assert_equal 10, t1_v11[:sort_evidence_version]
    tags_t1_v11 = index_tags(t1_v11)
    assert_equal 45, tags_t1_v11[11][:score]
    assert tags_t1_v11[11][:approved] && tags_t1_v11[11][:version] == 11
    assert_equal 80, tags_t1_v11[12][:score]
    assert tags_t1_v11[12][:approved] && tags_t1_v11[12][:version] == 10

    # Previous page walks back to the same v11 first page, same order/evidence.
    new_prev = @feed.page(cursor: new_second[:prev_cursor], page_size: 2)
    puts '[v11 new list prev page]: ' + format_page(new_prev)
    assert_equal [2, 4], ticket_numbers(new_prev)
    assert_equal page_fingerprint(new_first), page_fingerprint(new_prev)

    # Forward again from the restored previous page lands on the v11 last page.
    new_forward_again = @feed.page(cursor: new_prev[:next_cursor], page_size: 2)
    assert_equal [1], ticket_numbers(new_forward_again)
    assert_equal page_fingerprint(new_second), page_fingerprint(new_forward_again)

    # ---- Step 5: v12 -- one detail tag still live, one revoked ------------
    @feed.record_version(12, 'revoke t1 tag12 approval; tag11 remains approved')
    @feed.record_tag(tag_id: 12, ticket_no: 1, version: 12, label: '稳定性', score: 80, approved: false)

    v12_first = @feed.page(version: 12, page_size: 2)
    assert_equal [2, 4], ticket_numbers(v12_first)
    v12_second = @feed.page(cursor: v12_first[:next_cursor], page_size: 2)
    puts '[v12 page containing t1]: ' + format_page(v12_second)
    assert_equal [1], ticket_numbers(v12_second)

    t1_v12 = find_ticket(v12_second, 1)
    detail = index_tags(t1_v12)

    # Sorting evidence at v12: tag 12 (score 80) is revoked -> excluded;
    # tag 11 (score 45, approved at v11) is the evidence.
    assert_equal 45, t1_v12[:sort_score]
    assert_equal 11, t1_v12[:sort_evidence_tag_id]
    assert_equal 11, t1_v12[:sort_evidence_version]
    refute_equal 12, t1_v12[:sort_evidence_tag_id]

    # The returned details contain BOTH the non-revoked and the revoked tag,
    # each at its own effective version state.
    assert detail[11], 'non-revoked detail tag 11 must be returned'
    assert detail[11][:approved], 'tag 11 stays approved (not revoked)'
    assert_equal 45, detail[11][:score]
    assert_equal 11, detail[11][:version]

    assert detail[12], 'revoked detail tag 12 must still be returned as a displayable tag with revoked state'
    refute detail[12][:approved], 'tag 12 approval was revoked at v12'
    assert_equal 80, detail[12][:score]
    assert_equal 12, detail[12][:version]

    assert detail[13] && !detail[13][:approved]

    # Cross-check the actual returned detail row against the evidence the
    # ranking query adopted: same tag id, same effective version, same score,
    # and it must be approved.
    evidence_tag = detail[t1_v12[:sort_evidence_tag_id]]
    refute_nil evidence_tag
    assert_equal t1_v12[:sort_evidence_version], evidence_tag[:version]
    assert_equal t1_v12[:sort_score], evidence_tag[:score]
    assert evidence_tag[:approved]

    # Invariant: the chosen sort score is exactly the max score among the
    # approved tags actually returned in the details; the revoked higher-score
    # tag must not participate.
    approved_detail_scores = t1_v12[:tags].select { |tag| tag[:approved] }.map { |tag| tag[:score] }
    assert_equal [45], approved_detail_scores
    assert_equal t1_v12[:sort_score], approved_detail_scores.max

    # The original v10 credential still resolves to the immutable v10 page
    # even after v12.
    db3 = Sequel.connect("sqlite://#{@db_path}")
    feed3 = TicketFeed::Feed.new(db3)
    final_resume = feed3.page(cursor: credential, page_size: 2)
    assert_equal 10, final_resume[:version]
    assert_equal [3], ticket_numbers(final_resume)
    assert tag31_still_approved_at_v10(final_resume)
    db3.disconnect

    puts "\nAll scenario assertions passed."
  end

  def test_02_sql_budget_and_batch_tag_fetch_has_no_n_plus_one
    @feed.counter.reset!
    page_size_two = @feed.page(version: 10, page_size: 2)
    count_two = @feed.counter.size
    statements_two = @feed.counter.sql_statements

    assert_operator count_two, :<=, TicketFeed::MAX_READ_SQL_PER_PAGE
    assert_equal 3, count_two, 'explicit-version page = version check + page query + batch tags query'

    # Exactly one statement fetches detail tags, and it is an IN batch.
    tag_queries = statements_two.select { |sql| sql.include?('feed_tag_versions') && sql.include?("AS 'tag_id'") }
    assert_equal 1, tag_queries.length, 'tags must be fetched in a single batch query'
    assert_match(/IN\s*\(\s*1\s*,\s*2\s*\)/, tag_queries.first)
    refute_match(/IN\s*\(\s*1\s*,\s*2\s*,\s*3\s*\)/, tag_queries.first)

    # The ranking query itself uses the approved-only window evidence.
    ranking_sql = statements_two.find { |sql| sql.include?('row_number()') }
    refute_nil ranking_sql
    assert_match(/`feed_tag_versions`\.`approved`\s*=\s*1/, ranking_sql)

    # A page of 3 tickets issues the same bounded number of statements:
    # no per-ticket query is added as the page grows.
    @feed.counter.reset!
    page_size_three = @feed.page(version: 10, page_size: 3)
    assert_equal [1, 2, 3], ticket_numbers(page_size_three)
    count_three = @feed.counter.size
    assert_equal count_two, count_three, 'statement count must not grow with page size (no N+1)'
    tag_queries_three = @feed.counter.sql_statements.select { |sql| sql.include?("AS 'tag_id'") }
    assert_equal 1, tag_queries_three.length
    assert_match(/IN\s*\(\s*1\s*,\s*2\s*,\s*3\s*\)/, tag_queries_three.first)

    # Nil version adds exactly the one current-version resolution query.
    @feed.counter.reset!
    @feed.page(page_size: 2)
    assert_equal 3, @feed.counter.size
    assert @feed.counter.sql_statements.any? { |sql| sql =~ /SELECT\s+max\s*\(/i }
  end

  def test_03_cursor_codec_and_input_validation
    token = TicketFeed::Cursor.encode(
      version: 10, page_size: 2, direction: TicketFeed::Cursor::FORWARD, score: 100, ticket_no: 2
    )
    decoded = TicketFeed::Cursor.decode(token)
    assert_equal 10, decoded[:version]
    assert_equal 2, decoded[:page_size]
    assert_equal :forward, decoded[:direction]
    assert_equal [100, 2], [decoded[:score], decoded[:ticket_no]]

    backward = TicketFeed::Cursor.encode(
      version: 11, page_size: 2, direction: TicketFeed::Cursor::BACKWARD, score: 80, ticket_no: 1
    )
    assert_equal :backward, TicketFeed::Cursor.decode(backward)[:direction]

    assert_raises(TicketFeed::InvalidCursor) { TicketFeed::Cursor.decode(nil) }
    assert_raises(TicketFeed::InvalidCursor) { TicketFeed::Cursor.decode('not-a-cursor') }

    bad_direction = TicketFeed::Cursor.urlsafe_base64_encode(JSON.generate('v' => 10, 's' => 2, 'd' => 'x', 'k' => [1, 2]))
    assert_raises(TicketFeed::InvalidCursor) { TicketFeed::Cursor.decode(bad_direction) }

    assert_raises(TicketFeed::PageSizeError) { @feed.page(version: 10, page_size: 0) }
    assert_raises(TicketFeed::PageSizeError) { @feed.page(version: 10, page_size: 1_000_000) }
    assert_raises(TicketFeed::UnknownVersion) { @feed.page(version: 999) }
  end

  def test_04_deep_backward_traversal_with_ties_has_no_loss_or_duplication
    # Version 10 canonical order is the three-way tie [1, 2, 3]. Walk
    # forward one ticket per page, then walk prev cursors all the way back;
    # the reverse keyset query + size+1 probe must still enumerate exactly.
    forward_numbers = []
    forward_pages = []
    cursor = nil
    loop do
      page = @feed.page(version: 10, cursor: cursor, page_size: 1)
      forward_pages << page
      forward_numbers.concat(ticket_numbers(page))
      cursor = page[:next_cursor]
      break if cursor.nil?
    end
    assert_equal [1, 2, 3], forward_numbers
    assert_equal 3, forward_pages.length

    backward_page_numbers = []
    backward_steps = []
    back_cursor = forward_pages.last[:prev_cursor]
    while back_cursor
      page = @feed.page(cursor: back_cursor, page_size: 1)
      numbers = ticket_numbers(page)
      backward_steps << numbers
      backward_page_numbers.concat(numbers)
      back_cursor = page[:prev_cursor]
    end
    assert_equal [[2], [1]], backward_steps
    assert_equal [2, 1], backward_page_numbers
  end

  private

  def ticket_numbers(page)
    page[:items].map { |item| item[:ticket_no] }
  end

  def find_ticket(page, ticket_no)
    page[:items].find { |item| item[:ticket_no] == ticket_no } or raise "ticket #{ticket_no} not in page: #{page.inspect}"
  end

  def index_tags(ticket)
    ticket[:tags].each_with_object({}) { |tag, acc| acc[tag[:tag_id]] = tag }
  end

  def page_fingerprint(page)
    page[:items].map do |item|
      [item[:ticket_no], item[:sort_score], item[:sort_evidence_tag_id], item[:sort_evidence_version],
       item[:tags].map { |tag| [tag[:tag_id], tag[:score], tag[:approved], tag[:version]] }]
    end
  end

  def format_page(page)
    page[:items].map do |item|
      tags = item[:tags].map { |tag| "##{tag[:tag_id]}(#{tag[:score]}#{tag[:approved] ? '+A' : '-A'}@v#{tag[:version]})" }.join(',')
      "t#{item[:ticket_no]}[score=#{item[:sort_score]},evidence=##{item[:sort_evidence_tag_id]}@v#{item[:sort_evidence_version]}] tags={#{tags}}"
    end.join(' | ') + "  cursor=#{page[:next_cursor] ? 'next' : '-'}#{page[:prev_cursor] ? '/prev' : ''}"
  end

  def assert_sql_budget(counter)
    assert_operator counter.size, :<=, TicketFeed::MAX_READ_SQL_PER_PAGE,
                   "page issued #{counter.size} SQL statements (> #{TicketFeed::MAX_READ_SQL_PER_PAGE}):\n" +
                     counter.sql_statements.map { |sql| "  #{sql}" }.join("\n")
  end

  # Sequel's SQLite adapter lazily probes `SELECT sqlite_version()` once per
  # Database to pick SQL feature variants; force that one-time handshake so
  # per-page counters only contain page-assembly statements.
  def warm_sqlite_adapter(db)
    db.sqlite_version
  rescue StandardError
    nil
  end

  def tag31_still_approved_at_v10(page)
    ticket_three = find_ticket(page, 3)
    tag = ticket_three[:tags].find { |t| t[:tag_id] == 31 }
    tag && tag[:approved] && tag[:score] == 100 && tag[:version] == 10
  end

  def resume_worker_process(token, page_size)
    worker = File.join(__dir__, 'support', 'resume_worker.rb')
    stdout, stderr, status = Open3.capture3(RbConfig.ruby, worker, @db_path, token.to_s, page_size.to_s)
    unless status.success?
      raise "resume worker failed (exit #{status.exitstatus}): #{stderr}\n#{stdout}"
    end

    stdout.strip
  end
end
