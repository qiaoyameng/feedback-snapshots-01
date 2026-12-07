# frozen-string-literal: true

# Versioned, snapshot-consistent work-order feed built on Sequel.
#
# Domain rules (see ticket_feed/README.md for the full walkthrough):
#
# * Every fact about a work order and its tags is kept as an immutable history
#   row carrying the global effective version number (`version`). Updating a
#   ticket, revoking an approval, lowering a score or approving a new tag all
#   append a new row at the next version; old rows stay readable forever.
# * A list opened at version +v+ evaluates every entity as its latest history
#   row with `version <= v`. The page cursor embeds that version, so the same
#   page can be resumed from another connection (or process) against the same
#   retained history and can never see later mutations.
# * Selection and ordering use only APPROVED tags. Each ticket's sort score is
#   the maximum score among its approved tags at that version, ties break by
#   ticket number ascending, and the specific approved tag row that produced the
#   score is returned as `sort_evidence_*` so the caller can see exactly which
#   evidence the order used.
# * Every displayable tag of every ticket on the page is fetched in ONE batch
#   query (`WHERE ticket_no IN (...)`): no per-ticket query and no fetch of
#   tags for tickets outside the page.

require 'json'
require 'sequel'

module TicketFeed
  VERSION = '1.0.0'.freeze

  DEFAULT_PAGE_SIZE = 2
  MAX_PAGE_SIZE = 100

  # Read-only page assembly issues at most: one version-resolution query (only
  # when the caller asks for the newest version), one page/ranking query and
  # one batch detail-tag query.
  MAX_READ_SQL_PER_PAGE = 3

  class Error < StandardError; end
  class InvalidCursor < Error; end
  class UnknownVersion < Error; end
  class PageSizeError < Error; end

  # Opaque, self-contained pagination credential. The token is base64url
  # JSON carrying the pinned version plus the keyset boundary, so any
  # connection with access to the versioned history can resume the exact same
  # snapshot without server-side session state.
  module Cursor
    FORWARD = 'f'.freeze
    BACKWARD = 'b'.freeze

    module_function

    def encode(version:, page_size:, direction:, score:, ticket_no:)
      payload = {
        'v' => version,
        's' => page_size,
        'd' => direction,
        'k' => [score, ticket_no]
      }
      urlsafe_base64_encode(JSON.generate(payload))
    end

    def decode(token)
      raise InvalidCursor, 'missing cursor token' if token.nil? || token.to_s.empty?

      data = JSON.parse(urlsafe_base64_decode(token.to_s))
      boundary = data.fetch('k')

      direction = case data['d']
                  when FORWARD then :forward
                  when BACKWARD then :backward
                  else raise InvalidCursor, "unknown cursor direction: #{data['d'].inspect}"
                  end

      {
        version: Integer(data.fetch('v')),
        page_size: Integer(data.fetch('s')),
        direction: direction,
        score: Integer(boundary.fetch(0)),
        ticket_no: Integer(boundary.fetch(1))
      }
    rescue ArgumentError, JSON::ParserError, KeyError, TypeError => e
      raise InvalidCursor, "malformed pagination cursor: #{e.message}"
    end

    # Base64url via core Array#pack/String#unpack so the package needs no
    # optional base64 gem on newer Ruby versions.
    def urlsafe_base64_encode(binary)
      [binary].pack('m0').tr('+/', '-_').delete('=')
    end

    def urlsafe_base64_decode(encoded)
      padded = encoded.tr('-_', '+/')
      padded << '=' * ((4 - (padded.length % 4)) % 4)
      padded.unpack1('m0')
    end
  end

  # Sequel logger that counts and retains emitted SQL statements. Sequel
  # delivers messages through level methods (`info`/`warn`/`error`), with a
  # duration prefix, so all of them record the raw message.
  class QueryCounter
    attr_reader :messages

    def initialize
      @messages = []
    end

    def log(message)
      record(message)
    end

    def info(message)
      record(message)
    end

    def warn(message)
      record(message)
    end

    def error(message)
      record(message)
    end

    def reset!
      @messages.clear
    end

    def size
      @messages.length
    end

    def select_count
      @messages.count { |message| message =~ /\b(SELECT|WITH)\b/i }
    end

    # Messages with the leading `(0.000000s)` duration / connection prefix
    # stripped, ready for substring assertions on the SQL itself.
    def sql_statements
      @messages.map { |message| message.to_s.sub(/\A\s*\([^)]*\)\s*/, '').sub(/\A\(conn:\s*\d+\)\s*/, '') }
    end

    def to_a
      @messages.dup
    end

    private

    def record(message)
      @messages << message.to_s
    end
  end

  # The feed repository/query service. One instance wraps one Sequel database
  # (and its connection pool); a second instance over a second
  # `Sequel.connect` is the "another connection" used by the acceptance check.
  class Feed
    attr_reader :db, :counter

    def initialize(db, counter = QueryCounter.new)
      @db = db
      @counter = counter
      db.loggers << counter unless db.loggers.include?(counter)
    end

    # ---- schema and history writes ---------------------------------------

    def create_schema!
      statements = [
        <<~SQL,
          CREATE TABLE IF NOT EXISTS feed_versions (
            version INTEGER PRIMARY KEY,
            note TEXT NOT NULL DEFAULT ''
          )
        SQL
        <<~SQL,
          CREATE TABLE IF NOT EXISTS feed_ticket_versions (
            ticket_no INTEGER NOT NULL,
            version   INTEGER NOT NULL,
            title     TEXT NOT NULL,
            PRIMARY KEY (ticket_no, version)
          )
        SQL
        <<~SQL,
          CREATE TABLE IF NOT EXISTS feed_tag_versions (
            tag_id      INTEGER NOT NULL,
            ticket_no   INTEGER NOT NULL,
            version     INTEGER NOT NULL,
            label       TEXT NOT NULL,
            score       INTEGER NOT NULL,
            approved    INTEGER NOT NULL DEFAULT 0,
            displayable INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (tag_id, version)
          )
        SQL
        'CREATE INDEX IF NOT EXISTS idx_feed_tag_versions_ticket_version ON feed_tag_versions(ticket_no, version)',
        'CREATE INDEX IF NOT EXISTS idx_feed_tag_versions_tag_version ON feed_tag_versions(tag_id, version)'
      ]
      statements.each { |statement| db.run(statement) }
      self
    end

    # Register a global effective version. The acceptance scenario seeds
    # versions 10/11/12 explicitly; production code allocates versions from a
    # sequence/transaction.
    def record_version(version, note = '')
      db[:feed_versions].insert(version: version, note: note)
      version
    rescue Sequel::UniqueConstraintViolation
      version
    end

    # Append a ticket fact effective at +version+.
    def record_ticket(ticket_no:, version:, title:)
      db[:feed_ticket_versions].insert(
        ticket_no: ticket_no, version: version, title: title
      )
    end

    # Append a tag state effective at +version+. Revoking an approval, changing
    # a score or granting approval is a new row for the same stable +tag_id+;
    # the previous row remains the as-of truth for older versions.
    def record_tag(tag_id:, ticket_no:, version:, label:, score:, approved:, displayable: true)
      db[:feed_tag_versions].insert(
        tag_id: tag_id,
        ticket_no: ticket_no,
        version: version,
        label: label,
        score: score,
        approved: approved ? 1 : 0,
        displayable: displayable ? 1 : 0
      )
    end

    # The newest published version. A freshly opened list starts here unless
    # the caller pins an explicit version or resumes a cursor.
    def current_version
      db[:feed_versions].max(:version)
    end

    def version_exists?(version)
      !db[:feed_versions].where(version: version).get(:version).nil?
    end

    # ---- reading ----------------------------------------------------------

    # Fetch one page.
    #
    # * `version` pins the snapshot explicitly (Integer).
    # * `cursor` is an opaque credential from a previous page; the version
    #   embedded in it wins over `version`.
    # * With neither, the newest published version is resolved (one query).
    def page(version: nil, cursor: nil, page_size: DEFAULT_PAGE_SIZE)
      size = validate_page_size!(page_size)
      decoded = cursor ? Cursor.decode(cursor) : nil

      pinned_version = decoded ? decoded[:version] : version
      resolved_version = pinned_version ? resolve_explicit_version!(pinned_version) : resolve_current_version!

      boundary = decoded ? { score: decoded[:score], ticket_no: decoded[:ticket_no], direction: decoded[:direction] } : nil
      direction = boundary ? boundary[:direction] : :forward

      raw_rows = fetch_ranked_page(resolved_version, boundary, size)
      fetched_over_limit = raw_rows.length > size

      # Backward queries are emitted in reverse canonical order; restore it.
      page_rows = if direction == :backward
                    raw_rows.first(size).reverse
                  else
                    raw_rows.first(size)
                  end

      items = assemble_items(resolved_version, page_rows)
      cursors = build_cursors(resolved_version, size, items, boundary, direction, fetched_over_limit)

      {
        version: resolved_version,
        page_size: size,
        items: items,
        next_cursor: cursors[:next_cursor],
        prev_cursor: cursors[:prev_cursor],
        has_next: !cursors[:next_cursor].nil?,
        has_prev: !cursors[:prev_cursor].nil?
      }
    end

    # All ticket numbers visible in the pinned snapshot in canonical order,
    # walking next cursors. Convenience for acceptance traversal.
    def all_ticket_numbers(version:, page_size: DEFAULT_PAGE_SIZE)
      numbers = []
      cursor_token = nil
      loop do
        result = page(version: version, cursor: cursor_token, page_size: page_size)
        numbers.concat(result[:items].map { |item| item[:ticket_no] })
        cursor_token = result[:next_cursor]
        break if cursor_token.nil?
      end
      numbers
    end

    private

    def validate_page_size!(page_size)
      size = Integer(page_size)
      raise PageSizeError, "page_size must be between 1 and #{MAX_PAGE_SIZE}" unless size >= 1 && size <= MAX_PAGE_SIZE

      size
    rescue ArgumentError, TypeError
      raise PageSizeError, "invalid page_size: #{page_size.inspect}"
    end

    def resolve_current_version!
      version = current_version
      raise UnknownVersion, 'no published versions found' if version.nil?

      version
    end

    def resolve_explicit_version!(version)
      parsed = Integer(version)
      raise UnknownVersion, "unknown version: #{parsed}" unless version_exists?(parsed)

      parsed
    rescue ArgumentError, TypeError
      raise UnknownVersion, "invalid version: #{version.inspect}"
    end

    # The ranking/page SQL: as-of tag state -> approved-only ranked evidence
    # (window function picks the max approved score per ticket, deterministic
    # by tag_id on ties) -> keyset boundary -> LIMIT size + 1.
    def fetch_ranked_page(version, boundary, page_size)
      tag_state = as_of_tag_state(version)
      ticket_state = as_of_ticket_state(version)

      ranked_approved = tag_state
        .where(Sequel[:feed_tag_versions][:approved] => 1)
        .select(
          Sequel[:feed_tag_versions][:ticket_no].as(:ticket_no),
          Sequel[:feed_tag_versions][:tag_id].as(:evidence_tag_id),
          Sequel[:feed_tag_versions][:version].as(:evidence_version),
          Sequel[:feed_tag_versions][:score].as(:sort_score),
          Sequel.function(:row_number)
            .over(
              partition: Sequel[:feed_tag_versions][:ticket_no],
              order: [Sequel[:feed_tag_versions][:score].desc, Sequel[:feed_tag_versions][:tag_id].asc]
            )
            .as(:rn)
        )

      evidence = db.from(ranked_approved.as(:ranked)).where(rn: 1)

      dataset = db.from(ticket_state.as(:ts))
        .join(evidence.as(:ev), Sequel.lit('ts.ticket_no = ev.ticket_no'))
        .select(
          Sequel[:ts][:ticket_no].as(:ticket_no),
          Sequel[:ts][:title].as(:title),
          Sequel[:ev][:sort_score].as(:sort_score),
          Sequel[:ev][:evidence_tag_id].as(:evidence_tag_id),
          Sequel[:ev][:evidence_version].as(:evidence_version)
        )

      if boundary.nil?
        dataset = dataset.order(Sequel[:ev][:sort_score].desc, Sequel[:ts][:ticket_no].asc)
      elsif boundary[:direction] == :forward
        dataset = dataset.where(keyset_after(boundary)).order(
          Sequel[:ev][:sort_score].desc, Sequel[:ts][:ticket_no].asc
        )
      else
        dataset = dataset.where(keyset_before(boundary)).order(
          Sequel[:ev][:sort_score].asc, Sequel[:ts][:ticket_no].desc
        )
      end

      dataset.limit(page_size + 1).all
    end

    # Latest history row per tag_id at or before +version+.
    def as_of_tag_state(version)
      latest = db[:feed_tag_versions]
        .select(:tag_id, Sequel.function(:max, :version).as(:ver))
        .where(Sequel[:version] <= version)
        .group(:tag_id)

      db[:feed_tag_versions]
        .join(latest.as(:tl), Sequel.lit('feed_tag_versions.tag_id = tl.tag_id AND feed_tag_versions.version = tl.ver'))
    end

    # Latest history row per ticket_no at or before +version+.
    def as_of_ticket_state(version)
      latest = db[:feed_ticket_versions]
        .select(:ticket_no, Sequel.function(:max, :version).as(:ver))
        .where(Sequel[:version] <= version)
        .group(:ticket_no)

      db[:feed_ticket_versions]
        .join(latest.as(:tl), Sequel.lit('feed_ticket_versions.ticket_no = tl.ticket_no AND feed_ticket_versions.version = tl.ver'))
    end

    # Canonical order is (sort_score DESC, ticket_no ASC). Rows strictly after
    # boundary (score, ticket_no). Boundary values come from a decoded cursor
    # and are coerced to integers before interpolation.
    def keyset_after(boundary)
      score = Integer(boundary[:score])
      ticket_no = Integer(boundary[:ticket_no])
      Sequel.lit("(ev.sort_score < #{score} OR (ev.sort_score = #{score} AND ts.ticket_no > #{ticket_no}))")
    end

    # Rows strictly before boundary in canonical order (prev pages).
    def keyset_before(boundary)
      score = Integer(boundary[:score])
      ticket_no = Integer(boundary[:ticket_no])
      Sequel.lit("(ev.sort_score > #{score} OR (ev.sort_score = #{score} AND ts.ticket_no < #{ticket_no}))")
    end

    # One batch query for every displayable tag of every ticket on the page,
    # evaluated at the same pinned version.
    def fetch_displayable_tags(version, ticket_numbers)
      return {} if ticket_numbers.empty?

      rows = as_of_tag_state(version)
        .where(Sequel[:feed_tag_versions][:ticket_no] => ticket_numbers)
        .where(Sequel[:feed_tag_versions][:displayable] => 1)
        .select(
          Sequel[:feed_tag_versions][:tag_id].as(:tag_id),
          Sequel[:feed_tag_versions][:ticket_no].as(:ticket_no),
          Sequel[:feed_tag_versions][:label].as(:label),
          Sequel[:feed_tag_versions][:score].as(:score),
          Sequel[:feed_tag_versions][:approved].as(:approved),
          Sequel[:feed_tag_versions][:version].as(:version)
        )
        .order(Sequel[:feed_tag_versions][:ticket_no].asc, Sequel[:feed_tag_versions][:tag_id].asc)
        .all

      rows.group_by { |row| row[:ticket_no] }
    end

    def assemble_items(version, page_rows)
      ticket_numbers = page_rows.map { |row| row[:ticket_no] }
      tags_by_ticket = fetch_displayable_tags(version, ticket_numbers)

      page_rows.map do |row|
        tags = Array(tags_by_ticket[row[:ticket_no]]).map do |tag|
          {
            tag_id: tag[:tag_id],
            label: tag[:label],
            score: tag[:score],
            approved: tag[:approved] == 1,
            displayable: true,
            version: tag[:version]
          }
        end

        {
          ticket_no: row[:ticket_no],
          title: row[:title],
          sort_score: row[:sort_score],
          sort_evidence_tag_id: row[:evidence_tag_id],
          sort_evidence_version: row[:evidence_version],
          tags: tags
        }
      end
    end

    def build_cursors(version, size, items, boundary, direction, fetched_over_limit)
      return { next_cursor: nil, prev_cursor: nil } if items.empty?

      first = items.first
      last = items.last
      next_cursor = nil
      prev_cursor = nil

      if direction == :forward
        # More canonical rows exist beyond this page.
        if fetched_over_limit
          next_cursor = Cursor.encode(
            version: version, page_size: size, direction: Cursor::FORWARD,
            score: last[:sort_score], ticket_no: last[:ticket_no]
          )
        end
        # A page reached through a forward credential has a predecessor; the
        # very first un-cursored page is the start of the list.
        if boundary
          prev_cursor = Cursor.encode(
            version: version, page_size: size, direction: Cursor::BACKWARD,
            score: first[:sort_score], ticket_no: first[:ticket_no]
          )
        end
      else
        # A backward page can walk further toward the start when the probe
        # returned size+1 reverse-ordered rows.
        if fetched_over_limit
          prev_cursor = Cursor.encode(
            version: version, page_size: size, direction: Cursor::BACKWARD,
            score: first[:sort_score], ticket_no: first[:ticket_no]
          )
        end
        # Always allow stepping forward back toward the anchor page.
        next_cursor = Cursor.encode(
          version: version, page_size: size, direction: Cursor::FORWARD,
          score: last[:sort_score], ticket_no: last[:ticket_no]
        )
      end

      { next_cursor: next_cursor, prev_cursor: prev_cursor }
    end
  end
end
