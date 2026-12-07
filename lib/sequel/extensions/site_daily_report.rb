# frozen-string-literal: true

# The site_daily_report extension reconciles a site's daily report that is fed
# from two sources at once:
#
# * the legacy interface, which publishes a summary per business day and
#   revision (an expected member roster plus the edition's total amount), and
# * database line items, each carrying its original revision and member number.
#
# A revision may only take over the report once every member on its own roster
# has been matched to a line item of the same revision.  A newer but
# incomplete revision never replaces a usable older one, totals are never
# combined across revisions, and each site is reconciled independently.
module Sequel
  module SiteDailyReport
    # Immutable snapshot of the report currently adopted for one site and
    # business day.
    class View
      # The site and business day the view belongs to.
      attr_reader :site, :business_day

      # The revision whose data backs the report.
      attr_reader :revision

      # +:detail+ when every roster member of the revision has a matching line
      # item, +:summary+ while the report still relies on the legacy summary.
      attr_reader :basis

      # The authoritative total amount of the adopted revision.
      attr_reader :total_amount

      # The roster member numbers of the adopted revision, in roster order.
      attr_reader :members

      # Line item amounts keyed by member number.  Only populated when the
      # basis is +:detail+; partial lines are never presented as adopted.
      attr_reader :lines

      def initialize(site, business_day, revision, basis, total_amount, members, lines, available_members)
        @site = site
        @business_day = business_day
        @revision = revision
        @basis = basis
        @total_amount = total_amount
        @members = members
        @lines = lines
        @available_members = available_members
      end

      # Whether the adopted revision can be reconciled item by item.
      def verified?
        @basis == :detail
      end

      # Roster members whose line item for this revision has already arrived.
      # These items can be reused once the revision becomes complete.
      def available_members
        @members.select{|member| @available_members.include?(member)}
      end

      # Roster members whose line item for this revision is still missing.
      def pending_members
        @members.reject{|member| @available_members.include?(member)}
      end
    end

    # Holds every summary and line item seen for one site and business day and
    # decides which revision currently backs the report.
    class EditionBook
      def initialize
        @summaries = {}
        @details = {}
      end

      # Record a legacy-interface summary: the expected member roster and the
      # total amount of one revision.  Re-applying a summary is idempotent.
      def apply_summary(revision, expected_members, total)
        @summaries[revision] = {
          :members => expected_members.dup,
          :total => total,
        }
      end

      # Record a database line item carrying its original revision and member
      # number.  Duplicate items for the same revision and member overwrite the
      # previous amount instead of being counted twice.
      def apply_detail(revision, member, amount)
        (@details[revision] ||= {})[member] = amount
      end

      # Build the current view, or +nil+ when no summary has arrived yet.
      #
      # A newer revision can take over the report only once every member of
      # its own roster has a same-revision line item.  While no revision is
      # fully matched, the oldest published summary stays in charge, so an
      # incomplete newer revision can never dislodge a usable older one.
      def view(site, business_day)
        return if @summaries.empty?

        complete_revision = @summaries.keys.select do |revision|
          complete?(revision)
        end.max

        if complete_revision
          summary = @summaries[complete_revision]
          lines = @details[complete_revision].select do |member, _|
            summary[:members].include?(member)
          end
          View.new(
            site, business_day, complete_revision, :detail,
            summary[:total], summary[:members].dup, lines, summary[:members]
          )
        else
          revision = @summaries.keys.min
          summary = @summaries[revision]
          available = (@details[revision] || {}).keys
          View.new(
            site, business_day, revision, :summary,
            summary[:total], summary[:members].dup, {}, available
          )
        end
      end

      private

      # A revision is complete only when each member of its own roster has a
      # line item of the same revision.
      def complete?(revision)
        summary = @summaries[revision]
        return false unless summary

        lines = @details[revision] || {}
        summary[:members].all?{|member| lines.key?(member)}
      end
    end

    # Build a registry that keeps every site's reconciliation isolated.
    def self.new
      Registry.new
    end

    # Collects reports across sites and business days.
    class Registry
      def initialize
        @books = {}
      end

      # Feed a legacy-interface summary for one site, business day and revision.
      def apply_summary(site:, business_day:, revision:, expected_members:, total:)
        book(site, business_day).apply_summary(revision, expected_members, total)
      end

      # Feed a database line item with its original revision and member number.
      def apply_detail(site:, business_day:, revision:, member:, amount:)
        book(site, business_day).apply_detail(revision, member, amount)
      end

      # Return the current report view for a site and business day, or +nil+
      # when no summary has been received yet.
      def view(site:, business_day:)
        book = @books[[site, business_day]]
        book.view(site, business_day) if book
      end

      private

      def book(site, business_day)
        @books[[site, business_day]] ||= EditionBook.new
      end
    end
  end
end
