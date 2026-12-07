# frozen-string-literal: true
#
# The site_business_day_windows extension supports daily reports whose
# business day is defined by each site's own local time offset.  A site's
# offset rules are recorded as UTC instants at which they took effect.  Rules
# are applied at the actual UTC instant of each event, not by reinterpreting
# the whole business day using the most recently loaded rule.
#
# A business day normally runs from 04:00 local time through 04:00 local
# time on the following date.  If the site changes offset during the day,
# local time can move backwards and the same business day can consist of
# multiple disjoint UTC intervals.  This extension keeps the actual union
# of half-open UTC intervals and never collapses it to one earliest/latest
# pair, so gaps between intervals are not included.
#
# Events for which no historical rule can be verified are not assigned to
# a business day.  They can be queried separately as pending.  The original
# UTC sample range always remains available for rechecking.
#
# Basic usage:
#
#   Sequel.extension :site_business_day_windows
#   DB.extension :site_business_day_windows
#
#   DB.add_site_business_day_rule(
#     :site=>'A',
#     :utc_offset=>'+10:00',
#     :effective_at=>Time.utc(2026, 1, 1)
#   )
#   DB.add_site_business_day_rule(
#     :site=>'A',
#     :utc_offset=>'+08:00',
#     :effective_at=>Time.utc(2026, 4, 2, 19)
#   )
#
#   window = DB.site_business_day_window(
#     :site=>'A', :business_date=>Date.new(2026, 4, 3)
#   )
#   window.utc_ranges
#   # => [2026-04-02 18:00:00 UTC...2026-04-02 19:00:00 UTC,
#   #     2026-04-02 20:00:00 UTC...2026-04-03 20:00:00 UTC]
#
#   report = DB.site_daily_report(
#     :site=>'A', :business_date=>Date.new(2026, 4, 3)
#   )
#   report.count
#   report.sql
#   report.rule_segments
#
# A late backfill uses the same UTC event time and business-day calculation:
#
#   DB.site_daily_incremental_dataset(
#     :site=>'A',
#     :business_date=>Date.new(2026, 4, 3),
#     :utc_from=>Time.utc(2026, 4, 2, 18),
#     :utc_to=>Time.utc(2026, 4, 2, 21)
#   )
#
# Raw UTC samples can be queried without applying a business-day rule:
#
#   DB.site_daily_raw_dataset(
#     :site=>'A',
#     :utc_from=>Time.utc(2026, 4, 2, 18),
#     :utc_to=>Time.utc(2026, 4, 3, 20)
#   )
#
# The default site and timestamp columns are +site+ and +occurred_at+.  Use
# :site_column and :timestamp_column to select different column names.  The
# default source is the +events+ table; use :table, :dataset, or :events to
# select another source.
#
# Related module: Sequel::SiteBusinessDayWindows

module Sequel
  module SiteBusinessDayWindows
    # A single effective offset rule.
    class Rule
      attr_reader :effective_at, :utc_offset, :source, :revision

      def initialize(effective_at, utc_offset, source=nil, revision=nil)
        @effective_at = effective_at
        @utc_offset = utc_offset
        @source = source
        @revision = revision
        freeze
      end

      def offset_string
        SiteBusinessDayWindows.format_utc_offset(@utc_offset)
      end

      def to_h
        {
          :effective_at=>@effective_at,
          :utc_offset=>@utc_offset,
          :offset=>offset_string,
          :source=>@source,
          :revision=>@revision
        }
      end
    end

    # A portion of a candidate UTC range during which one rule is effective.
    class Segment
      attr_reader :start, :finish, :rule

      def initialize(start, finish, rule)
        @start = start
        @finish = finish
        @rule = rule
        freeze
      end

      def range
        @start...@finish
      end

      # True if a rule exists for this segment.
      def has_rule?
        !@rule.nil?
      end

      def to_h
        {
          :utc_start=>@start,
          :utc_end=>@finish,
          :utc_offset=>@rule && @rule.utc_offset,
          :offset=>@rule && @rule.offset_string,
          :effective_at=>@rule && @rule.effective_at,
          :source=>@rule && @rule.source,
          :revision=>@rule && @rule.revision
        }
      end
    end

    # The calculated window for one site and business date.
    class Window
      attr_reader :site, :business_date, :ranges, :segments, :pending_ranges,
        :candidate_range

      def initialize(site, business_date, ranges, segments, pending_ranges, candidate_range=nil)
        @site = site
        @business_date = business_date
        @ranges = ranges.freeze
        @segments = segments.freeze
        @pending_ranges = pending_ranges.freeze
        @candidate_range = candidate_range
        freeze
      end

      # The actual half-open UTC interval union.
      def utc_ranges
        @ranges
      end

      # The rules actually in effect for each portion of the candidate range.
      def rule_segments
        @segments
      end

      # Unique rules that contributed to at least one output range.
      def rules_used
        used = @segments.select{|segment| segment.has_rule? &&
          ((lo = [segment.start, boundary_start(segment.rule)].max) <
           (hi = [segment.finish, boundary_end(segment.rule)].min))}
        used.map{|segment| segment.rule}.uniq
      end

      # True if any portion of the candidate range has no verifiable rule.
      def has_pending?
        !@pending_ranges.empty?
      end

      # True if the window is fully determined by historical rules.
      def complete?
        !has_pending?
      end

      # Return true if the UTC instant falls in one of the output ranges.
      def includes?(utc_time)
        utc_time = utc_time.utc
        @ranges.any?{|range| range.begin <= utc_time && utc_time < range.end}
      end

      alias contains? includes?

      # Classify a UTC instant:
      # :included :: inside one of the real business-day intervals
      # :excluded :: outside the business day, or inside a rule-change gap
      # :pending  :: no verifiable rule covers the instant
      def classify(utc_time)
        utc_time = utc_time.utc
        return :pending if @pending_ranges.any?{|range| range.begin <= utc_time && utc_time < range.end}
        includes?(utc_time) ? :included : :excluded
      end

      # Build a predicate for the actual interval union.
      def sql_condition(timestamp_column)
        SiteBusinessDayWindows.range_condition(timestamp_column, @ranges)
      end

      # Build a predicate for the portions with no verifiable rule.
      def pending_sql_condition(timestamp_column)
        SiteBusinessDayWindows.range_condition(timestamp_column, @pending_ranges)
      end

      def to_h
        {
          :site=>@site,
          :business_date=>@business_date,
          :utc_ranges=>@ranges,
          :rule_segments=>@segments.map(&:to_h),
          :pending_ranges=>@pending_ranges
        }
      end

      private

      def boundary_start(rule)
        @candidate_range ? SiteBusinessDayWindows.local_boundary(@business_date, rule.utc_offset) : Time.at(0)
      end

      def boundary_end(rule)
        SiteBusinessDayWindows.local_boundary(@business_date + 1, rule.utc_offset)
      end
    end

    # A sequence of effective rules for one site.
    class RuleSequence
      attr_reader :site, :rules

      def initialize(site, rules)
        @site = site
        @rules = rules.map{|rule| coerce_rule(rule)}.sort_by{|rule| rule.effective_at}.freeze
        freeze
      end

      # Return the rule effective at the given UTC instant, or nil.
      def rule_at(utc_time)
        utc_time = utc_time.utc
        selected = nil
        @rules.each do |rule|
          break if rule.effective_at > utc_time
          selected = rule
        end
        selected
      end

      # True if the sequence has a rule effective at or before the instant.
      def known_at?(utc_time)
        !rule_at(utc_time).nil?
      end

      # Return the first effective UTC instant.
      def first_effective_at
        @rules.first && @rules.first.effective_at
      end

      # Return the distinct offsets in use.
      def offsets
        @rules.map{|rule| rule.utc_offset}.uniq
      end

      # Return the candidate UTC range that could belong to the business date
      # under any known rule.
      def candidate_range(business_date)
        return nil if @rules.empty?
        starts = offsets.map{|offset| SiteBusinessDayWindows.local_boundary(business_date, offset)}
        ends = offsets.map{|offset| SiteBusinessDayWindows.local_boundary(business_date + 1, offset)}
        [starts.min, ends.max]
      end

      # Return effective rule instants strictly inside the given range.
      def cuts_within(from, to)
        @rules.map{|rule| rule.effective_at}.select{|t| t >= from && t < to}
      end

      # Split the candidate range at all effective rule instants.  Segments
      # before the first known rule have a nil rule and are unverifiable.
      def segments_within(from, to)
        points = ([from] + cuts_within(from, to) + [to]).uniq.sort
        result = []
        points.each_cons(2) do |start, finish|
          next if finish <= start
          result << Segment.new(start, finish, rule_at(start))
        end
        result.freeze
      end

      # Calculate the business-day window.
      def window(business_date)
        candidate = candidate_range(business_date)
        return Window.new(@site, business_date, [], [], [], nil) if candidate.nil?

        from, to = candidate
        segments = segments_within(from, to)

        ranges = []
        pending = []
        segments.each do |segment|
          if segment.has_rule?
            start, finish = business_day_intersection(segment, business_date)
            ranges << (start...finish) if finish > start
          else
            pending << segment.range
          end
        end

        Window.new(@site, business_date, SiteBusinessDayWindows.union_ranges(ranges),
          segments, SiteBusinessDayWindows.union_ranges(pending), candidate)
      end

      private

      def coerce_rule(rule)
        if rule.is_a?(Rule)
          return rule
        end
        rule = rule.dup
        effective_at = rule[:effective_at] || rule['effective_at']
        offset = rule[:utc_offset] || rule['utc_offset']
        raise Error, "site business day rule requires :effective_at" if effective_at.nil?
        raise Error, "site business day rule requires :utc_offset" if offset.nil?
        Rule.new(
          SiteBusinessDayWindows.coerce_utc_time(effective_at),
          SiteBusinessDayWindows.parse_utc_offset(offset),
          rule[:source] || rule['source'],
          rule[:revision] || rule['revision']
        )
      end

      def business_day_intersection(segment, business_date)
        rule = segment.rule
        day_start = SiteBusinessDayWindows.local_boundary(business_date, rule.utc_offset)
        day_end = SiteBusinessDayWindows.local_boundary(business_date + 1, rule.utc_offset)
        [[segment.start, day_start].max, [segment.finish, day_end].min]
      end
    end

    # A signed snapshot of a published daily report.  The snapshot stores the
    # rules, interval union, SQL, and rows that were actually used at the time
    # of publication, so later rule corrections do not rewrite it.
    class Report
      attr_reader :site, :business_date, :ranges, :segments, :rows, :revision,
        :rule_revision, :generated_at, :signature, :sql

      def initialize(opts)
        @site = opts[:site]
        @business_date = SiteBusinessDayWindows.coerce_business_date(opts[:business_date])
        @ranges = (opts[:ranges] || opts[:utc_ranges]).freeze
        @segments = (opts[:segments] || opts[:rule_segments]).freeze
        @rows = opts[:rows].freeze
        @revision = opts[:revision]
        @rule_revision = opts[:rule_revision]
        @generated_at = opts[:generated_at]
        @signature = opts[:signature]
        @sql = opts[:sql]
        freeze
      end

      def utc_ranges
        @ranges
      end

      def rule_segments
        @segments
      end

      def rules_used
        @segments.select{|segment| segment.has_rule?}.map{|segment| segment.rule}.uniq
      end

      def count
        @rows.length
      end

      def signed?
        !@signature.nil?
      end

      def verify(key)
        return false unless signed?
        SiteBusinessDayWindows.sign_report(self, key) == @signature
      end

      def to_h
        {
          :site=>@site,
          :business_date=>@business_date,
          :revision=>@revision,
          :rule_revision=>@rule_revision,
          :generated_at=>@generated_at,
          :utc_ranges=>@ranges,
          :rule_segments=>@segments.map(&:to_h),
          :rows=>@rows,
          :sql=>@sql,
          :signature=>@signature
        }
      end
    end

    # Build a predicate over a set of half-open ranges.  Each range is a
    # separate AND of >= start and < end, and the ranges are combined with
    # OR.  This keeps gaps between ranges out of the query.
    def self.range_condition(timestamp_column, ranges)
      if ranges.empty?
        return SQL::BooleanExpression.new(:'=', 1, 0)
      end
      column = timestamp_column.is_a?(SQL::Expression) ? timestamp_column : Sequel[timestamp_column]
      parts = ranges.map do |range|
        SQL::BooleanExpression.new(:AND,
          SQL::BooleanExpression.new(:>=, column, range.begin.utc),
          SQL::BooleanExpression.new(:<, column, range.end.utc))
      end
      parts.length == 1 ? parts.first : SQL::BooleanExpression.new(:OR, *parts)
    end

    # A condition matching timestamps at or after the given UTC instant.
    def self.after_condition(timestamp_column, utc_time)
      column = timestamp_column.is_a?(SQL::Expression) ? timestamp_column : Sequel[timestamp_column]
      SQL::BooleanExpression.new(:>=, column, utc_time.utc)
    end

    # A condition matching timestamps before the given UTC instant.
    def self.before_condition(timestamp_column, utc_time)
      column = timestamp_column.is_a?(SQL::Expression) ? timestamp_column : Sequel[timestamp_column]
      SQL::BooleanExpression.new(:<, column, utc_time.utc)
    end

    # Merge overlapping or touching half-open ranges.
    def self.union_ranges(ranges)
      sorted = ranges.sort_by{|range| [range.begin, range.end]}
      result = []
      sorted.each do |range|
        next if range.end <= range.begin
        if result.empty? || range.begin > result.last.end
          result << (range.begin...range.end)
        elsif range.end > result.last.end
          result[-1] = (result.last.begin...range.end)
        end
      end
      result.freeze
    end

    # Interpret local 04:00 on the given business date with the given offset
    # as an actual UTC instant.
    def self.local_boundary(business_date, utc_offset)
      Time.new(business_date.year, business_date.month, business_date.day,
        4, 0, 0, utc_offset).utc
    end

    # Return the business date for a UTC instant under an offset.  Local
    # times before 04:00 belong to the previous business date.
    def self.business_date_for(utc_time, utc_offset)
      local = utc_time.utc.getlocal(utc_offset)
      date = Date.new(local.year, local.month, local.day)
      local.hour < 4 ? date - 1 : date
    end

    # Coerce a stored rule hash into a Rule.
    def self.coerce_rule_record(rule)
      return rule if rule.is_a?(Rule)
      Rule.new(
        coerce_utc_time(rule[:effective_at] || rule['effective_at']),
        parse_utc_offset(rule[:utc_offset] || rule['utc_offset']),
        rule[:source] || rule['source'],
        rule[:revision] || rule['revision']
      )
    end

    # Coerce a value to a Date.
    def self.coerce_business_date(value)
      case value
      when Date
        value
      when Time, DateTime
        Date.new(value.year, value.month, value.day)
      else
        Date.parse(value.to_s)
      end
    end

    # Coerce a value to a UTC Time.
    def self.coerce_utc_time(value)
      case value
      when Time
        value.utc
      when DateTime
        value.to_time.utc
      else
        Time.parse(value.to_s).utc
      end
    end

    # Parse an offset given as seconds or as a signed hh:mm string.
    def self.parse_utc_offset(value)
      case value
      when Integer
        value
      when String
        if /\A[+-]\d\d:\d\d\z/.match?(value)
          sign = value.start_with?('-') ? -1 : 1
          value = value[1..-1]
          hours, minutes = value.split(':').map(&:to_i)
          sign * (hours * 3600 + minutes * 60)
        else
          Integer(value)
        end
      else
        Integer(value)
      end
    end

    # Format seconds as a signed hh:mm string.
    def self.format_utc_offset(seconds)
      sign = seconds < 0 ? '-' : '+'
      seconds = seconds.abs
      format('%s%02d:%02d', sign, seconds / 3600, (seconds % 3600) / 60)
    end

    # A stable payload used for signatures.
    def self.report_payload(report)
      require 'json'
      rows = report.rows.map do |row|
        if row.respond_to?(:to_hash)
          row.to_hash.map{|key, value| [key.to_s, value.to_s]}.sort_by(&:first)
        else
          row.to_s
        end
      end
      JSON.generate(
        'site'=>report.site.to_s,
        'business_date'=>report.business_date.iso8601,
        'revision'=>report.revision,
        'rule_revision'=>report.rule_revision.to_s,
        'generated_at'=>report.generated_at.utc.iso8601(6),
        'ranges'=>report.ranges.map{|range| [range.begin.utc.iso8601(6), range.end.utc.iso8601(6)]},
        'segments'=>report.segments.map do |segment|
          [
            segment.respond_to?(:start) ? segment.start.utc.iso8601(6) : Sequel::SiteBusinessDayWindows.coerce_utc_time(segment[:utc_start] || segment['utc_start']).iso8601(6),
            segment.respond_to?(:finish) ? segment.finish.utc.iso8601(6) : Sequel::SiteBusinessDayWindows.coerce_utc_time(segment[:utc_end] || segment['utc_end']).iso8601(6),
            segment.respond_to?(:rule) ? (segment.rule && segment.rule.utc_offset) : (segment[:utc_offset] || segment['utc_offset'])
          ]
        end,
        'rows'=>rows
      )
    end

    # Sign a report payload using HMAC-SHA256.
    def self.sign_report(report, key)
      require 'openssl'
      OpenSSL::HMAC.hexdigest('SHA256', key.to_s, report_payload(report))
    end

    # Database methods added by the extension.
    module DatabaseMethods
      # Add or update a rule for a site.  :effective_at is the actual UTC
      # instant at which the rule takes effect.  Passing :replaces (the
      # revision being corrected) replaces that rule even when the corrected
      # effective instant differs from the original one.  This is how a
      # correction such as moving a cutover from 19:00 to 18:45 UTC is
      # recorded without leaving the mistaken rule in force.
      def add_site_business_day_rule(opts)
        site = opts.fetch(:site)
        rule = SiteBusinessDayWindows::Rule.new(
          SiteBusinessDayWindows.coerce_utc_time(opts.fetch(:effective_at)),
          SiteBusinessDayWindows.parse_utc_offset(opts.fetch(:utc_offset)),
          opts[:source],
          opts[:revision]
        )
        replaced_revision = opts[:replaces]
        @site_business_day_rules ||= {}
        rules = (@site_business_day_rules[site] || []).reject do |existing|
          existing = SiteBusinessDayWindows.coerce_rule_record(existing)
          existing.effective_at == rule.effective_at ||
            (replaced_revision && existing.revision == replaced_revision)
        end
        rules << rule
        @site_business_day_rules[site] = rules.sort_by(&:effective_at)
        rule
      end

      # Return the rule sequence for a site.
      def site_business_day_rules(site=nil)
        @site_business_day_rules ||= {}
        if site
          SiteBusinessDayWindows::RuleSequence.new(site, @site_business_day_rules[site] || [])
        else
          @site_business_day_rules
        end
      end

      # Replace all rules for a site.
      def replace_site_business_day_rules(site, rules)
        @site_business_day_rules ||= {}
        @site_business_day_rules[site] = rules.map do |rule|
          SiteBusinessDayWindows::Rule.new(
            SiteBusinessDayWindows.coerce_utc_time(rule[:effective_at]),
            SiteBusinessDayWindows.parse_utc_offset(rule[:utc_offset]),
            rule[:source],
            rule[:revision]
          )
        end.sort_by(&:effective_at)
        self
      end

      # Calculate the business-day window.  Options:
      # :site :: Site identifier.
      # :business_date :: Date or ISO date string.
      # :rules :: Optional array of rules to use instead of stored rules.
      def site_business_day_window(opts)
        site = opts.fetch(:site)
        business_date = SiteBusinessDayWindows.coerce_business_date(opts[:business_date] || opts[:date])
        sequence = if opts[:rules]
          SiteBusinessDayWindows::RuleSequence.new(site, opts[:rules])
        else
          site_business_day_rules(site)
        end
        sequence.window(business_date)
      end

      # Alias returning the real UTC interval union.
      def site_business_day_ranges(opts)
        site_business_day_window(opts).utc_ranges
      end

      # Return the SQL predicate for the business-day union.
      def site_business_day_sql_condition(opts)
        site_business_day_window(opts).sql_condition(
          opts[:timestamp_column] || :occurred_at
        )
      end

      # Return events assigned to the site's business day.  This is the full
      # and late-backfill query path; both use UTC event time.
      #
      # Options:
      # :site, :business_date :: Same as site_business_day_window.
      # :site_column :: Site column (:site)
      # :timestamp_column :: UTC event column (:occurred_at)
      # :table, :dataset, :events :: Event source (:events)
      # :utc_from, :utc_to :: Optional half-open UTC slice to restrict
      #                        candidates for incremental or late backfill
      # :window :: Optional Window (or Report) to reuse a saved interval
      #            union instead of recalculating from current rules
      # :rules :: Optional rules
      def site_daily_dataset(opts)
        window = opts[:window] || site_business_day_window(opts)
        timestamp_column = opts[:timestamp_column] || :occurred_at
        ds = site_business_day_source(opts)
        ds = ds.where(site_column(opts)=>window.site)
        ds = ds.where(window.sql_condition(timestamp_column))
        ds = apply_utc_slice(ds, opts, timestamp_column)
        ds
      end

      # Incremental query for late-arriving or backfilled events.  The UTC
      # slice only limits which candidates are read; the business-day filter
      # remains the same interval union.
      def site_daily_incremental_dataset(opts)
        raise Error, "site_daily_incremental_dataset requires :utc_from and :utc_to" unless opts[:utc_from] && opts[:utc_to]
        site_daily_dataset(opts)
      end

      # Alias for the late-backfill path.
      def site_daily_backfill_dataset(opts)
        site_daily_incremental_dataset(opts)
      end

      # Raw UTC samples, without assigning a business day.  Includes the start
      # instant and excludes the end instant.
      def site_daily_raw_dataset(opts)
        ds = site_business_day_source(opts)
        timestamp_column = opts[:timestamp_column] || :occurred_at
        ds = ds.where(site_column(opts)=>opts[:site]) if opts[:site]
        ds = apply_utc_slice(ds, opts, timestamp_column, :required=>true)
        ds
      end

      # Events for a site whose timestamp has no verifiable historical rule,
      # or events for a site with no rules at all.
      def site_daily_pending_dataset(opts)
        ds = site_business_day_source(opts)
        timestamp_column = opts[:timestamp_column] || :occurred_at
        ds = ds.where(site_column(opts)=>opts[:site]) if opts[:site]
        ds = apply_utc_slice(ds, opts, timestamp_column)
        @site_business_day_rules ||= {}
        rules = @site_business_day_rules
        if opts[:site]
          site_rules = rules[opts[:site]]
          sequence = SiteBusinessDayWindows::RuleSequence.new(opts[:site], site_rules || [])
          return ds if sequence.rules.empty?
          return ds.where(SiteBusinessDayWindows.before_condition(timestamp_column, sequence.first_effective_at))
        end
        known = rules.map do |known_site, site_rules|
          sequence = SiteBusinessDayWindows::RuleSequence.new(known_site, site_rules || [])
          next if sequence.rules.empty?
          SQL::BooleanExpression.new(:AND,
            SQL::BooleanExpression.new(:'=', Sequel[site_column(opts)], known_site),
            SiteBusinessDayWindows.after_condition(timestamp_column, sequence.first_effective_at))
        end.compact
        return ds if known.empty?
        ds.where(~(known.length == 1 ? known.first : SQL::BooleanExpression.new(:OR, *known)))
      end

      # Count events assigned to the business day.
      def site_daily_count(opts)
        site_daily_dataset(opts).count
      end

      # Run a daily report query and return an immutable report snapshot.
      # :key signs the snapshot.  The snapshot stores the actual SQL and rules.
      # :window reuses a saved interval union instead of recalculating it.
      def site_daily_report(opts)
        window = opts[:window] || site_business_day_window(opts)
        dataset = site_daily_dataset(opts.merge(:window=>window))
        rows = dataset.all
        sql = dataset.sql
        report = SiteBusinessDayWindows::Report.new(
          :site=>window.site,
          :business_date=>window.business_date,
          :ranges=>window.ranges,
          :segments=>window.segments,
          :rows=>rows,
          :revision=>opts[:revision] || 1,
          :rule_revision=>opts[:rule_revision] ||
            window.rules_used.map{|rule| rule.revision}.compact.join(','),
          :generated_at=>opts[:generated_at] || Time.now,
          :sql=>sql,
          :signature=>nil
        )
        if (key = opts[:key])
          report = SiteBusinessDayWindows::Report.new(
            :site=>report.site,
            :business_date=>report.business_date,
            :ranges=>report.ranges,
            :segments=>report.segments,
            :rows=>report.rows,
            :revision=>report.revision,
            :rule_revision=>report.rule_revision,
            :generated_at=>report.generated_at,
            :sql=>report.sql,
            :signature=>SiteBusinessDayWindows.sign_report(report, key)
          )
        end
        report
      end

      # Return the SQL behind a daily report, with the actual interval union.
      def site_daily_report_sql(opts)
        site_daily_dataset(opts).sql
      end

      # Publish a signed report and keep it in the history.  Existing
      # published reports are never changed by later rule corrections.
      def publish_site_daily_report(opts)
        key = opts[:key] or raise Error, "publish_site_daily_report requires :key"
        site = opts.fetch(:site)
        business_date = SiteBusinessDayWindows.coerce_business_date(opts[:business_date] || opts[:date])
        @site_daily_report_history ||= {}
        history = (@site_daily_report_history[[site, business_date]] ||= [])
        revision = history.length + 1
        report = site_daily_report(opts.merge(:revision=>revision))
        history << report
        report
      end

      # Return published reports for a site and business date, oldest first.
      def site_daily_report_history(site, business_date)
        @site_daily_report_history ||= {}
        (@site_daily_report_history[[site, SiteBusinessDayWindows.coerce_business_date(business_date)]] || []).dup
      end

      # Return the latest published report for a site and business date.
      def latest_site_daily_report(site, business_date)
        site_daily_report_history(site, business_date).last
      end

      # Verify a previously published report against its signing key.
      def verify_site_daily_report(report, key)
        report.verify(key)
      end

      # Compute business dates for each row, without changing the caller's
      # normal date/query interface.  Returns an array of hashes with the original
      # row values plus :site_business_date and :site_business_day_status.
      def site_event_attribution(rows_or_dataset, opts={})
        rows = if rows_or_dataset.is_a?(Dataset)
          rows_or_dataset.all
        else
          rows_or_dataset
        end
        site_column_name = site_column(opts)
        timestamp_column_name = timestamp_column(opts)
        rows.map do |row|
          site = row[site_column_name] || row[site_column_name.to_s]
          timestamp = row[timestamp_column_name] || row[timestamp_column_name.to_s]
          sequence = site_business_day_rules(site)
          rule = timestamp && sequence.rule_at(timestamp)
          result = row.dup
          if rule
            result[:site_business_date] = SiteBusinessDayWindows.business_date_for(timestamp, rule.utc_offset)
            result[:site_business_day_status] = :assigned
            result[:site_utc_offset] = rule.utc_offset
            result[:site_rule_effective_at] = rule.effective_at
          else
            result[:site_business_date] = nil
            result[:site_business_day_status] = :pending
            result[:site_utc_offset] = nil
            result[:site_rule_effective_at] = nil
          end
          result
        end
      end

      # Replay a sequence of changes and return a report after each step.
      # Each operation is a hash with a :type:
      #
      # :rule, :correction :: Apply a rule; accepts the same options as
      #                       add_site_business_day_rule.
      # :incremental, :late_backfill :: Insert :row into the event source
      #                                when a writable source is available.
      # :report :: Compute a report without changing state.
      #
      # The final report can be compared with a fresh site_daily_report using
      # the same rules and dataset.  A :generated_at option, if supplied, is
      # used for all reports, which makes signatures comparable.
      def replay_site_daily_report(opts)
        operations = opts[:operations] || []
        site = opts.fetch(:site)
        business_date = SiteBusinessDayWindows.coerce_business_date(opts[:business_date] || opts[:date])
        reports = []
        operations.each do |operation|
          case operation[:type]
          when :rule, :correction, :rule_correction
            add_site_business_day_rule(operation.merge(:site=>operation[:site] || site))
          when :event, :incremental, :late_backfill
            row = operation[:row]
            if row
              ds = site_business_day_source(operation.merge(:dataset=>operation[:dataset] || opts[:dataset]))
              ds.insert(row)
            end
          when :report, nil
            nil
          else
            raise Error, "unknown replay operation type: #{operation[:type].inspect}"
          end
          reports << site_daily_report(opts.merge(:revision=>reports.length + 1))
        end
        reports << site_daily_report(opts.merge(:revision=>reports.length + 1)) if reports.empty?
        reports
      end

      private

      def site_column(opts)
        opts[:site_column] || :site
      end

      def timestamp_column(opts)
        opts[:timestamp_column] || :occurred_at
      end

      def site_business_day_source(opts)
        source = opts[:dataset] || opts[:events] || opts[:table] || :events
        source.is_a?(Dataset) ? source : self[source]
      end

      def apply_utc_slice(ds, opts, timestamp_column, required: false)
        if opts[:utc_from] || opts[:utc_to]
          from = opts[:utc_from] && SiteBusinessDayWindows.coerce_utc_time(opts[:utc_from])
          to = opts[:utc_to] && SiteBusinessDayWindows.coerce_utc_time(opts[:utc_to])
          if from && to
            ds = ds.where(timestamp_column=>from...to)
          elsif from
            ds = ds.where(Sequel[timestamp_column] >= from)
          elsif to
            ds = ds.where(Sequel[timestamp_column] < to)
          end
        elsif required
          raise Error, "raw UTC query requires :utc_from or :utc_to"
        end
        ds
      end
    end
  end

  Database.register_extension(:site_business_day_windows, SiteBusinessDayWindows::DatabaseMethods)
end
