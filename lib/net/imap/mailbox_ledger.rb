# frozen_string_literal: true

require "monitor"
require "net/protocol"

module Net
  class IMAP < Protocol

    # = Mailbox generation ledger
    #
    # # MailboxLedger tracks one mailbox across the identifier "generations"
    # that a server assigns after maintenance.  A generation is one stable era of
    # message identifiers, keyed by the IMAP +UIDVALIDITY+ value: within a
    # generation a UID always names the same message, but when the mailbox is
    # rebuilt the UID space is handed out again and old numbers may be reused
    # for different messages.
    #
    # The ledger separates three concerns that a naive UID map conflates:
    #
    # 1. *Generations and current state.*  Every generation keeps its own
    #    {Message} records keyed by `[generation_id, uid]`.  The same UID in
    #    two generations is therefore never the same record: old UID 42 and
    #    the new UID 42 are distinct messages even though their numbers match.
    #
    # 2. *Stable evidence correlation.*  When a new generation is fully listed,
    #    each message is matched to the old generation by confirmed, immutable
    #    message evidence (for example the RFC 5322 +Message-ID+, an
    #    +EMAILID+, or any caller-supplied evidence key).  The old message at
    #    UID 42 that reappears at UID 7 is a *correlated* relocation; the new
    #    message that owns UID 42 in the new generation has no prior evidence
    #    and is therefore genuinely *new*.
    #
    # 3. *Append-only receipts.*  Every observed return ({Receipt}, e.g. a
    #    +FETCH+ response carrying +FLAGS+) is stored in the history of the
    #    exact message and generation it belongs to.  Ingesting a valid
    #    increment projects the receipt onto that message's current state only;
    #    earlier receipts remain available through {Message#receipts} and
    #    {MailboxLedger#history}.  A receipt from an old generation that arrives
    #    late is routed to the old generation's record and can only revise that
    #    historical judgment -- it never mutates the current generation's state.
    #
    # Synchronization scope follows the operational rule in the scenario:
    #
    # * Within one generation, daily synchronization ingests only actual
    #   changes ({#ingest} / {#apply_changes}); the full range is not rechecked.
    # * Only when a new generation appears does {#reconcile} verify the whole
    #   mailbox scope and produce the categorized new list ({Reconciliation}).
    # * {Registry} keeps independent ledgers per mailbox, so maintenance and
    #   late returns for one box never block or alter another mailbox's
    #   delivery.
    #
    # The engine is transport-independent: entries may be plain Hashes,
    # {Receipt} objects, or duck-typed +Net::IMAP::FetchData+/UIDFetchData+
    # responses (which expose +uid+, +flags+, +envelope+ and +attr+).
    #
    # == Quick example
    #
    #   ledger = Net::IMAP::MailboxLedger.new("INBOX")
    #
    #   # Old generation (UIDVALIDITY 100): message A is confirmed at UID 42.
    #   ledger.reconcile(generation: 100, messages: [
    #     { uid: 42, evidence: "<a@example>", flags: [:Seen] },
    #   ])
    #
    #   # Maintenance rebuilds the box (UIDVALIDITY 200): A is now UID 7 and
    #   # a brand-new message C owns the reused UID 42.
    #   report = ledger.reconcile(generation: 200, messages: [
    #     { uid: 7,  evidence: "<a@example>", flags: [:Seen] },
    #     { uid: 42, evidence: "<c@example>", flags: [] },
    #   ])
    #
    #   report.new_uids                       # => [42]
    #   report.mapping                        # => {42 => 7}
    #
    #   # The old round's final flag return arrives late, tagged to gen 100.
    #   ledger.ingest(generation: 100, uid: 42, flags: [:Seen, :Flagged])
    #   ledger.message(generation: 100, uid: 42).flags
    #                                         # => [:Seen, :Flagged]
    #   ledger.message(generation: 200, uid: 7).flags
    #                                         # => [:Seen] (untouched)
    #   ledger.message(generation: 200, uid: 42).evidence
    #                                         # => "<c@example>"
    #
    #   # A valid same-generation increment updates only the current message.
    #   ledger.ingest(generation: 200, uid: 7, flags: [:Seen, :Flagged])
    #   ledger.message(generation: 200, uid: 7).flags
    #                                         # => [:Seen, :Flagged]
    #   ledger.message(generation: 200, uid: 7).receipts.size
    #                                         # => 2 (snapshot + increment)
    class MailboxLedger

      # Raised when a receipt or scope listing names a generation the ledger
      # has no record of.
      class UnknownGenerationError < StandardError; end

      # Raised when an update or lookup targets a UID that is unknown inside
      # the named generation.
      class UnknownMessageError < StandardError; end

      # Raised when evidence correlation is requested but no stable evidence
      # can be resolved for an entry.
      class EvidenceRequiredError < StandardError; end

      # One identifier generation (one UIDVALIDITY epoch) of a mailbox.
      Generation = Data.define(:id, :ordinal, :label) do
        # The IMAP UIDVALIDITY value of this generation.
        def uidvalidity = id

        # Alias for {#id}, emphasizing the generation key.
        def generation_id = id

        def to_s = "generation #{id.inspect}##{ordinal}"

        def inspect = "#<#{self.class} id=#{id.inspect} ordinal=#{ordinal}>"
      end

      # An immutable observed return -- a "receipt" from one round, such as a
      # +FETCH+ response carrying a message's flags.  Receipts are never
      # mutated; the current state of a {Message} is only a projection over
      # its receipts.
      Receipt = Data.define(
        :sequence, :generation_id, :uid, :evidence, :kind,
        :flags, :modseq, :at, :source
      ) do
        # Returns the reported flags as a normalized frozen array, or +nil+
        # when the return did not carry flags.
        def reported_flags = flags

        def to_h
          super
        end
      end

      # The correlation between one occurrence of the same confirmed message in
      # an old generation and its relocated occurrence in a new generation.
      Correlation = Data.define(
        :evidence, :old_generation_id, :old_uid,
        :new_generation_id, :new_uid, :old_message, :new_message
      ) do
        # The old-generation UID that was renumbered.
        def old_number = old_uid

        # The new-generation UID the old message was linked to.
        def new_number = new_uid
      end

      # The categorized result of a full scope reconciliation at a generation
      # boundary.
      class Reconciliation
        attr_reader :generation,
                    :previous_generation,
                    :messages,
                    :new_messages,
                    :correlations,
                    :missing

        def initialize(generation:, messages:, new_messages:,
                       correlations:, missing:, previous_generation: nil)
          @generation = generation
          @previous_generation = previous_generation
          @messages = messages.freeze
          @new_messages = new_messages.freeze
          @correlations = correlations.freeze
          @missing = missing.freeze
        end

        # UIDs in the new generation that have no confirmed old evidence.
        def new_uids = new_messages.map(&:uid)

        # The genuinely new entries of the new list (alias for {#new_messages}).
        def new_list = new_messages

        # Alias for {#new_messages}, emphasizing additions to the list.
        alias added new_messages

        # UID pairs for relocated old messages: `[old_uid, new_uid]`.
        def relocated_pairs = correlations.map { |c| [c.old_uid, c.new_uid] }

        # Mapping from old-generation UID to new-generation UID for the
        # messages that were linked by evidence.  For the canonical scenario
        # this is `{42 => 7}`.
        def mapping
          correlations.to_h { |c| [c.old_uid, c.new_uid] }
        end

        # Evidence keys that were correlated across the generation change.
        def correlated_evidence = correlations.map(&:evidence)

        # Messages from the previous scope that are absent from the new listing.
        def missing_messages = missing

        def missing_uids = missing.map(&:uid)

        def correlated? = !correlations.empty?

        def new? = !new_messages.empty?

        def summary
          {
            generation_id: generation.id,
            total: messages.size,
            new_uids: new_uids,
            mapping: mapping,
            missing_uids: missing_uids,
          }
        end

        def inspect
          "#<#{self.class} gen=#{generation.id.inspect} " \
            "new=#{new_uids.inspect} mapping=#{mapping.inspect}>"
        end
      end

      # The current state of one message inside exactly one generation.
      #
      # +flags+ and +modseq+ are the current projection; {#receipts} is the
      # append-only history of every return observed for this occurrence.
      class Message
        attr_reader :generation, :uid, :receipts, :attrs

        # Stable confirmed evidence linking this occurrence to the same message
        # in another generation.
        attr_accessor :evidence

        # The current complete flag set (normalized).
        attr_accessor :flags

        # The highest CONDSTORE modification sequence seen for this message.
        attr_accessor :modseq

        def initialize(generation:, uid:, evidence: nil, flags: [],
                       modseq: nil, attrs: {})
          @generation = generation
          @uid = uid
          @evidence = evidence
          @flags = MailboxLedger.normalize_flags(flags) || []
          @modseq = modseq
          @attrs = attrs.dup
          @receipts = []
        end

        # The generation id this occurrence belongs to.
        def generation_id = generation.id

        # Composite key used internally: `[generation_id, uid]`.
        def key = [generation_id, uid]

        # Append a receipt to this message's history.
        def add_receipt(receipt)
          @receipts << receipt
          self
        end

        # Replace the current flag set with a complete reported set (FETCH
        # semantics).
        def replace_flags!(new_flags)
          @flags = MailboxLedger.normalize_flags(new_flags) || []
        end

        # Add flag tokens using STORE `+FLAGS` semantics.
        def add_flags!(tokens)
          @flags = (@flags + Array(tokens).map { |f| MailboxLedger.normalize_flag(f) }).uniq
        end

        # Remove flag tokens using STORE `-FLAGS` semantics.
        def remove_flags!(tokens)
          removed = Array(tokens).map { |f| MailboxLedger.normalize_flag(f) }
          @flags = @flags.reject { |flag| removed.include?(flag) }
        end

        # Whether the current flag set contains +token+ (normalized).
        def flagged?(token)
          normalized = MailboxLedger.normalize_flag(token)
          @flags.include?(normalized)
        end

        # Alias for {#receipts}: the full historical return log.
        def history = receipts

        alias events receipts
        alias log receipts

        def inspect
          "#<#{self.class} gen=#{generation_id.inspect} uid=#{uid} " \
            "evidence=#{evidence.inspect} flags=#{flags.inspect} " \
            "receipts=#{receipts.size}>"
        end
      end

      # The result of an incremental {MailboxLedger#apply_changes} batch.
      ChangeSet = Data.define(:receipts, :changed_messages, :unchanged_messages) do
        def changed_uids = changed_messages.map(&:uid)

        def changed? = !changed_messages.empty?

        def empty? = receipts.empty?
      end

      # A generation-bound handle ("round") for ergonomic scenario driving:
      #
      #   old_round = ledger.round(100)
      #   old_round.ingest(uid: 42, flags: [:Flagged])
      #   new_round = ledger.round(200)
      #   new_round.reconcile(messages: [...])
      #
      # Every operation is scoped to the handle's generation, so a late return
      # through the old round can never target the new generation's UID space.
      class Round
        def initialize(ledger, generation_id)
          @ledger = ledger
          @generation_id = ledger.coerce_generation_id(generation_id)
        end

        attr_reader :ledger, :generation_id

        def generation = @ledger.generation(@generation_id)

        def reconcile(messages = nil, **options)
          @ledger.reconcile(messages, generation: @generation_id, **options)
        end

        def ingest(receipt = nil, **options)
          @ledger.ingest(receipt, generation: @generation_id, **options)
        end

        def apply_changes(updates, **options)
          @ledger.apply_changes(updates, generation: @generation_id, **options)
        end

        def message(uid = nil, **options)
          @ledger.message(uid, generation: @generation_id, **options)
        end

        def find_message(uid = nil, **options)
          @ledger.find_message(uid, generation: @generation_id, **options)
        end

        def messages = @ledger.messages(generation: @generation_id)

        def history(uid = nil, **options)
          @ledger.history(uid, generation: @generation_id, **options)
        end

        def receipts_for(uid)
          @ledger.receipts_for(uid, generation: @generation_id)
        end

        def to_s = "#<#{self.class} mailbox=#{@ledger.mailbox.inspect} generation=#{@generation_id.inspect}>"
      end

      # Independent ledgers for several mailboxes.  Each mailbox name maps to
      # its own {MailboxLedger}; activity in one box never affects another.
      class Registry
        def initialize
          @ledgers = {}
          @lock = Monitor.new
        end

        # Returns the ledger for +mailbox+, creating one on first access.
        def [](mailbox)
          key = mailbox_key(mailbox)
          @lock.synchronize do
            @ledgers[key] ||= MailboxLedger.new(key)
          end
        end

        # Returns the existing ledger for +mailbox+ or +nil+.
        def fetch(mailbox)
          @lock.synchronize { @ledgers[mailbox_key(mailbox)] }
        end

        alias ledger []

        # Registers an existing +ledger+ (or any {MailboxLedger}) under
        # +mailbox+.
        def register(mailbox, ledger)
          @lock.synchronize { @ledgers[mailbox_key(mailbox)] = ledger }
          ledger
        end

        def key?(mailbox)
          @lock.synchronize { @ledgers.key?(mailbox_key(mailbox)) }
        end

        def keys
          @lock.synchronize { @ledgers.keys.dup }
        end

        def each(&block)
          return enum_for(:each) unless block_given?

          @lock.synchronize { @ledgers.dup }.each(&block)
        end

        def size
          @lock.synchronize { @ledgers.size }
        end

        def clear
          @lock.synchronize { @ledgers.clear }
        end

        private

        def mailbox_key(mailbox)
          mailbox.respond_to?(:name) ? mailbox.name.to_s : mailbox.to_s
        end
      end

      DEFAULT_MAILBOX = "INBOX"

      # Normalizes a flag token into the representation used by Net::IMAP:
      # system flags (written `\Seen` on the wire) become capitalized symbols
      # (`:Seen`); keyword flags remain strings; symbols pass through.
      def self.normalize_flag(flag)
        case flag
        when Symbol then flag
        when String
          if flag.start_with?("\\")
            flag[1..].capitalize.to_sym
          else
            flag
          end
        else
          flag
        end
      end

      # Normalizes a flag collection into a frozen-free array of normalized
      # tokens.  Returns +nil+ when +flags+ is +nil+ so callers can distinguish
      # "no flags reported" from an empty flag set.
      def self.normalize_flags(flags)
        return nil if flags.nil?

        Array(flags).map { |flag| normalize_flag(flag) }
      end

      # Builds a ledger from ordered rounds.  Each round is a Hash with
      # `:generation` (or `:uidvalidity`) and `:messages`; rounds are reconciled
      # in order.  Useful for reproducing a complete maintenance scenario in
      # one call.
      def self.build(rounds, mailbox: DEFAULT_MAILBOX, **options)
        ledger = new(mailbox, **options)
        Array(rounds).each do |round|
          round = round.to_h
          generation = round[:generation] || round["generation"] ||
                       round[:uidvalidity] || round["uidvalidity"]
          messages = round[:messages] || round["messages"] ||
                     round[:entries] || round["entries"]
          ledger.reconcile(messages, generation: generation)
        end
        ledger
      end

      # Creates a new per-mailbox ledger.
      #
      # +mailbox+ is the mailbox identity (name or object responding to
      # +#name+).  +evidence_normalizer+ is an optional callable applied to
      # evidence keys before equality comparison; the default compares evidence
      # opaquely.  +clock+ is an optional zero-arg callable returning the
      # timestamp stored on receipts (defaults to +Time.now+).
      def initialize(mailbox = DEFAULT_MAILBOX, evidence_normalizer: nil, clock: nil)
        @mailbox = mailbox.respond_to?(:name) ? mailbox.name.to_s : mailbox.to_s
        @evidence_normalizer = evidence_normalizer || ->(evidence) { evidence }
        @clock = clock || -> { Time.now }
        @lock = Monitor.new
        @generations = {}
        @generation_ids = []
        @messages = {}
        @evidence_messages = {}
        @receipts = []
        @sequence = 0
        @current_generation_id = nil
        @last_reconciliation = nil
      end

      attr_reader :mailbox, :last_reconciliation

      # The generation currently considered active (the newest reconciled
      # round), or +nil+ before any reconciliation.
      def current_generation
        @generations[@current_generation_id]
      end

      alias current current_generation

      # The newest known generation (alias for {#current_generation}).
      alias latest_generation current_generation

      # The current generation id.
      def current_generation_id
        @current_generation_id
      end

      # All known generations in the order they first appeared.
      def generations
        @lock.synchronize { @generation_ids.map { |id| @generations[id] } }
      end

      # Fetches a generation by id (UIDVALIDITY value or {Generation}).
      def generation(id)
        gen_id = coerce_generation_id(id)
        @lock.synchronize { @generations[gen_id] }
      end

      alias epoch generation

      # Returns a generation-bound {Round} handle for +id+.
      def round(id)
        Round.new(self, id)
      end

      # Coerces a generation identifier (Integer UIDVALIDITY, numeric string,
      # or {Generation}) into the internal hash key.
      def coerce_generation_id(id)
        return nil if id.nil?
        return id.id if id.is_a?(Generation)
        if id.is_a?(String) && id.match?(/\A\d+\z/)
          id.to_i
        else
          id
        end
      end

      # Reconciles a complete mailbox scope listing for one generation.
      #
      # When +generation+ is a new identifier (a generation change), the new
      # generation's messages are correlated against every earlier generation
      # by confirmed evidence and a {Reconciliation} is returned classifying
      # each new listing entry as genuinely new or as a relocated old message.
      # When +generation+ already exists, the listing performs a full scope
      # check of that same generation and refreshes its projected state.
      #
      # +listing+ may be an Array of Hashes, {Receipt}/{Message} objects, or
      # duck-typed +Net::IMAP::FetchData+ responses.  Each entry may carry
      # `:uid`, `:evidence`, `:flags`, and `:modseq`.
      def reconcile(listing = nil, generation: nil, uidvalidity: nil, **options)
        @lock.synchronize do
          generation_id = coerce_generation_id(
            generation || uidvalidity || options[:generation_id]
          )
          listing ||= options[:messages] || options[:entries] || options[:listing]
          raise ArgumentError, "reconcile requires a generation id" if generation_id.nil?
          raise ArgumentError, "reconcile requires a listing" if listing.nil?

          is_new_generation = !@generations.key?(generation_id)
          generation_record = ensure_generation!(generation_id)
          previous_generation =
            if is_new_generation && @generation_ids.size >= 2
              @generations[@generation_ids[-2]]
            elsif is_new_generation
              nil
            else
              generation_record
            end

          entries = Array(listing).map { |item| coerce_entry(item, default_kind: :snapshot) }
          messages_by_key = {}
          entries.each do |entry|
            message = upsert_snapshot!(generation_record, entry)
            messages_by_key[[generation_record.id, entry[:uid]]] = message
          end
          messages = messages_by_key.values

          correlations =
            if is_new_generation
              build_correlations!(messages, generation_id)
            else
              []
            end

          correlated_uids = correlations.map(&:new_uid)
          new_messages = messages.reject { |message| correlated_uids.include?(message.uid) }

          missing =
            if is_new_generation && previous_generation
              find_missing!(previous_generation, messages)
            else
              []
            end

          @current_generation_id = newest_generation_id_locked

          report = Reconciliation.new(
            generation: generation_record,
            previous_generation: previous_generation,
            messages: messages,
            new_messages: new_messages,
            correlations: correlations,
            missing: missing
          )
          @last_reconciliation = report
          report
        end
      end

      alias resync reconcile
      alias full_sync reconcile
      alias sync reconcile
      alias sync_scope reconcile
      alias rebuild_listing reconcile

      # Ingests one observed return (a receipt / FETCH-style update).
      #
      # +receipt+ may be a {Receipt}, a Hash, or a FetchData-like object;
      # keyword arguments override its fields.  The target is resolved as
      # `[generation, uid]`: an explicit +generation+ (or the receipt's own
      # generation) routes a late old-round return to the old generation's
      # record, while the default is the current generation for daily updates.
      #
      # The receipt is always appended to the message's history.  When it
      # carries flags they become the message's current flag set (FETCH
      # semantics); +add_flags+/+remove_flags+ apply STORE-style deltas.  Only
      # the targeted message's current state changes.
      def ingest(receipt = nil, generation: nil, uid: nil, flags: nil,
                 evidence: nil, modseq: nil, kind: nil,
                 add_flags: nil, remove_flags: nil, **attrs)
        @lock.synchronize do
          entry = coerce_entry(receipt, default_kind: :update)
          generation_id = coerce_generation_id(
            generation || entry[:generation_id] || @current_generation_id
          )
          unless @generations.key?(generation_id)
            raise UnknownGenerationError,
                  "no generation recorded for id #{generation_id.inspect}"
          end

          uid_value = uid || entry[:uid]
          raise ArgumentError, "ingest requires a uid" if uid_value.nil?

          message = @messages[[generation_id, uid_value]]
          unless message
            generation_record = @generations[generation_id]
            message = Message.new(
              generation: generation_record,
              uid: uid_value,
              evidence: evidence || entry[:evidence],
              flags: flags || entry[:flags] || [],
              modseq: modseq || entry[:modseq],
              attrs: attrs.empty? ? entry[:attrs] : attrs.merge(entry[:attrs])
            )
            @messages[[generation_id, uid_value]] = message
            index_evidence!(message)
          end

          reported_flags = flags || entry[:flags]
          reported_modseq = modseq || entry[:modseq]
          receipt_kind = kind || entry[:kind] || :update

          receipt_record = append_receipt!(
            generation_id,
            message,
            kind: receipt_kind,
            flags: reported_flags,
            modseq: reported_modseq,
            source: entry[:source]
          )
          message.add_receipt(receipt_record)

          project_current_state!(
            message,
            flags: reported_flags,
            add_flags: add_flags || entry[:add_flags],
            remove_flags: remove_flags || entry[:remove_flags],
            modseq: reported_modseq
          )
          receipt_record
        end
      end

      alias observe ingest
      alias record ingest
      alias receive ingest
      alias record_receipt ingest
      alias apply_receipt ingest
      alias push_receipt ingest
      alias apply_update ingest

      # Applies a batch of incremental updates for one generation (default: the
      # current generation) and reports which messages actually changed.  This
      # is the daily same-generation path: only the supplied changes are
      # touched; the mailbox scope is not rechecked.
      def apply_changes(updates, generation: nil)
        generation_id = coerce_generation_id(generation || @current_generation_id)
        receipts = []
        changed = []
        unchanged = []

        Array(updates).each do |update|
          entry = coerce_entry(update, default_kind: :increment)
          uid_value = entry[:uid]
          before = find_message_locked(generation_id, uid_value)&.flags&.dup

          receipt_record = ingest(update, generation: generation_id)
          receipts << receipt_record

          message = find_message_locked(generation_id, uid_value)
          after = message&.flags
          if before.nil? || !same_flags?(before, after)
            changed << message
          else
            unchanged << message
          end
        end

        ChangeSet.new(
          receipts: receipts,
          changed_messages: changed.compact,
          unchanged_messages: unchanged.compact
        )
      end

      alias apply_updates apply_changes
      alias track_changes apply_changes
      alias incremental_sync apply_changes

      # Returns the message at +uid+ in +generation+ (default current), or the
      # message carrying +evidence+.  Raises {UnknownMessageError} when absent.
      # Accepts `message(uid)`, `message(uid:, generation:)` and
      # `message(evidence:)`.
      def message(*args, generation: nil, evidence: nil, uid: nil, **options)
        found = find_message(*args, generation: generation, evidence: evidence,
                             uid: uid, **options)
        raise UnknownMessageError, "message not found" unless found

        found
      end

      # Nil-safe lookup; see {#message}.
      def find_message(*args, generation: nil, evidence: nil, uid: nil, **options)
        uid_value = uid
        if uid_value.nil? && !args.empty?
          first = args.first
          if first.is_a?(Hash)
            generation ||= first[:generation] || first["generation"] || first[:gen]
            evidence ||= first[:evidence] || first["evidence"]
            uid_value = first[:uid] || first["uid"]
          else
            uid_value = first
          end
        end
        evidence ||= options[:evidence]
        generation ||= options[:generation] || options[:gen]
        @lock.synchronize do
          if evidence
            find_message_by_evidence_locked(evidence, coerce_generation_id(generation))
          else
            find_message_locked(coerce_generation_id(generation || @current_generation_id), uid_value)
          end
        end
      end

      alias lookup find_message

      # All messages in a generation (default current), in listing order.
      def messages(generation: nil)
        generation_id = coerce_generation_id(generation || @current_generation_id)
        @lock.synchronize do
          @messages.values.select { |message| message.generation_id == generation_id }
        end
      end

      # All receipts across every generation, in global observation order.
      def receipts
        @lock.synchronize { @receipts.dup }
      end

      alias all_receipts receipts

      # History query:
      # * `history` -- every receipt in the ledger.
      # * `history(uid, generation:)` -- one message's receipt log.
      # * `history(evidence:, generation:)` -- receipts for an evidence key
      #   (across generations when +generation+ is omitted).
      def history(uid = nil, generation: nil, evidence: nil, **options)
        evidence ||= options[:evidence]
        uid ||= options[:uid]
        generation ||= options[:generation] || options[:gen]

        if evidence
          normalized = normalize_evidence(evidence)
          @lock.synchronize do
            @receipts.select do |receipt|
              next false unless receipt.evidence && normalize_evidence(receipt.evidence) == normalized
              next false if generation && receipt.generation_id != coerce_generation_id(generation)
              true
            end
          end
        elsif uid
          receipts_for(uid, generation: generation)
        else
          all_receipts
        end
      end

      alias events history
      alias receipt_history history

      # Returns the append-only receipts of the message at +uid+ in
      # +generation+ (default current generation).
      def receipts_for(uid, generation: nil)
        message_record = find_message(uid, generation: generation)
        message_record ? message_record.receipts.dup : []
      end

      # The most recent reconciliation report, or +nil+.
      def report = @last_reconciliation

      # UIDs classified as genuinely new by the most recent reconciliation.
      def new_uids = @last_reconciliation&.new_uids || []

      # Messages classified as genuinely new by the most recent reconciliation.
      def new_messages = @last_reconciliation&.new_messages || []

      # The genuinely new entries in the latest new list.
      def new_list = new_messages

      # Correlations produced by the most recent reconciliation.
      def correlations = @last_reconciliation&.correlations || []

      # Aliases for the relocated-message correlations.
      alias relocations correlations
      alias moved correlations

      # Entries classified as new by the latest reconciliation.
      alias added new_messages

      # Old-UID => new-UID mapping from the most recent generation transition.
      def mapping = @last_reconciliation&.mapping || {}

      def inspect
        "#<#{self.class} mailbox=#{@mailbox.inspect} " \
          "generations=#{@generation_ids.size} messages=#{@messages.size} " \
          "receipts=#{@receipts.size} current=#{@current_generation_id.inspect}>"
      end

      private

      def normalize_evidence(evidence)
        @evidence_normalizer.call(evidence)
      end

      # True for parser wrappers such as +Net::IMAP::UntaggedResponse+ that
      # carry a +FetchData+ payload, without requiring the response parser
      # submodule to be loaded when this file is used standalone.
      def wrapped_fetch_response?(item)
        item.respond_to?(:data) && item.respond_to?(:name) &&
          item.data.respond_to?(:attr)
      end

      def same_flags?(before, after)
        MailboxLedger.normalize_flags(before)&.sort ==
          MailboxLedger.normalize_flags(after)&.sort
      end

      def ensure_generation!(generation_id)
        @generations[generation_id] ||= begin
          ordinal = @generation_ids.size + 1
          @generation_ids << generation_id
          Generation.new(id: generation_id, ordinal: ordinal, label: "generation-#{ordinal}")
        end
      end

      def newest_generation_id_locked
        return nil if @generation_ids.empty?

        @generation_ids.max_by { |id| @generations[id].ordinal }
      end

      def index_evidence!(message)
        return if message.evidence.nil?

        key = normalize_evidence(message.evidence)
        @evidence_messages[key] ||= []
        @evidence_messages[key] << message unless @evidence_messages[key].include?(message)
      end

      def find_message_locked(generation_id, uid)
        return nil if generation_id.nil? || uid.nil?

        @messages[[generation_id, uid]]
      end

      def find_message_by_evidence_locked(evidence, generation_id)
        matches = @evidence_messages[normalize_evidence(evidence)] || []
        if generation_id
          matches.reverse.find { |message| message.generation_id == generation_id }
        else
          matches.last
        end
      end

      def latest_prior_message_for_evidence_locked(evidence, before_generation_id)
        matches = @evidence_messages[normalize_evidence(evidence)] || []
        prior_ids = @generation_ids.reject { |id| id == before_generation_id }
        prior_ordinals = prior_ids.to_h { |id| [id, @generations[id].ordinal] }
        matches
          .select { |message| message.generation_id != before_generation_id }
          .max_by { |message| prior_ordinals[message.generation_id] || 0 }
      end

      def coerce_entry(item, default_kind:)
        if wrapped_fetch_response?(item)
          return coerce_entry(item.data, default_kind: default_kind)
        end

        case item
        when Receipt
          {
            generation_id: item.generation_id,
            uid: item.uid,
            evidence: item.evidence,
            flags: item.flags,
            modseq: item.modseq,
            kind: item.kind || default_kind,
            source: item,
            attrs: {},
            add_flags: nil,
            remove_flags: nil,
          }
        when Message
          {
            generation_id: item.generation_id,
            uid: item.uid,
            evidence: item.evidence,
            flags: item.flags,
            modseq: item.modseq,
            kind: default_kind,
            source: item,
            attrs: item.attrs,
            add_flags: nil,
            remove_flags: nil,
          }
        when Hash
          coerce_hash_entry(item, default_kind)
        else
          coerce_object_entry(item, default_kind)
        end
      end

      def coerce_hash_entry(hash, default_kind)
        keys = hash.transform_keys(&:to_s)
        {
          generation_id: pick_hash_value(keys, "generation", "generation_id", "uidvalidity", "generation_id"),
          uid: pick_hash_value(keys, "uid", "unique_id", "id"),
          evidence: pick_hash_value(keys, "evidence", "message_id", "message-id", "messageid", "emailid"),
          flags: pick_hash_value(keys, "flags", "flag"),
          modseq: pick_hash_value(keys, "modseq", "mod_seq", "modsequence"),
          kind: pick_hash_value(keys, "kind", "type") || default_kind,
          source: hash[:source] || hash["source"],
          attrs: hash[:attrs] || hash["attrs"] || {},
          add_flags: pick_hash_value(keys, "add_flags", "add"),
          remove_flags: pick_hash_value(keys, "remove_flags", "remove"),
        }
      end

      def pick_hash_value(keys, *names)
        names.each do |name|
          return keys[name] if keys.key?(name) && !keys[name].nil?
        end
        nil
      end

      def coerce_object_entry(object, default_kind)
        uid = object.respond_to?(:uid) ? object.uid : nil
        uid ||= object.attr&.[]("UID") if object.respond_to?(:attr)

        flags =
          if object.respond_to?(:flags)
            object.flags
          elsif object.respond_to?(:attr)
            object.attr&.[]("FLAGS")
          end

        evidence = extract_object_evidence(object)
        modseq =
          (object.respond_to?(:modseq) ? object.modseq : nil) ||
          (object.respond_to?(:attr) ? object.attr&.[]("MODSEQ") : nil)

        {
          generation_id: object.respond_to?(:generation_id) ? object.generation_id : nil,
          uid: uid,
          evidence: evidence,
          flags: flags,
          modseq: modseq,
          kind: default_kind,
          source: object,
          attrs: object.respond_to?(:attr) ? object.attr : {},
          add_flags: nil,
          remove_flags: nil,
        }
      end

      def extract_object_evidence(object)
        return object.evidence if object.respond_to?(:evidence) && object.evidence
        if object.respond_to?(:envelope) && object.envelope&.message_id
          return object.envelope.message_id
        end
        return object.emailid if object.respond_to?(:emailid) && object.emailid

        attr = object.respond_to?(:attr) ? object.attr : nil
        return nil unless attr

        attr["EMAILID"] ||
          attr["MESSAGE-ID"] ||
          attr["Message-ID"] ||
          attr["BODY[HEADER.FIELDS (MESSAGE-ID)]"]
      end

      def upsert_snapshot!(generation_record, entry)
        key = [generation_record.id, entry[:uid]]
        message = @messages[key] || Message.new(
          generation: generation_record,
          uid: entry[:uid],
          evidence: entry[:evidence],
          flags: entry[:flags] || [],
          modseq: entry[:modseq],
          attrs: entry[:attrs]
        )

        if @messages.key?(key)
          message.evidence = entry[:evidence] if entry[:evidence]
          message.modseq = entry[:modseq] if entry[:modseq]
          message.replace_flags!(entry[:flags] || [])
          message.attrs.merge!(entry[:attrs]) if entry[:attrs].is_a?(Hash)
        end

        receipt_record = append_receipt!(
          generation_record.id,
          message,
          kind: :snapshot,
          flags: entry[:flags] || [],
          modseq: entry[:modseq],
          source: entry[:source]
        )
        message.add_receipt(receipt_record)

        @messages[key] = message
        index_evidence!(message)
        message
      end

      def append_receipt!(generation_id, message, kind:, flags:, modseq:, source:)
        @sequence += 1
        Receipt.new(
          sequence: @sequence,
          generation_id: generation_id,
          uid: message.uid,
          evidence: message.evidence,
          kind: kind,
          flags: flags.nil? ? nil : MailboxLedger.normalize_flags(flags)&.freeze,
          modseq: modseq,
          at: @clock.call,
          source: source
        ).tap { |receipt| @receipts << receipt }
      end

      def project_current_state!(message, flags:, add_flags:, remove_flags:, modseq:)
        if flags
          message.replace_flags!(flags)
        elsif add_flags || remove_flags
          message.add_flags!(add_flags) if add_flags
          message.remove_flags!(remove_flags) if remove_flags
        end
        return unless modseq

        message.modseq = [message.modseq || modseq, modseq].max
      end

      def build_correlations!(messages, new_generation_id)
        messages.filter_map do |message|
          next unless message.evidence

          prior = latest_prior_message_for_evidence_locked(
            message.evidence, new_generation_id
          )
          next unless prior

          Correlation.new(
            evidence: message.evidence,
            old_generation_id: prior.generation_id,
            old_uid: prior.uid,
            new_generation_id: new_generation_id,
            new_uid: message.uid,
            old_message: prior,
            new_message: message
          )
        end
      end

      def find_missing!(previous_generation, new_messages)
        previous_messages =
          @messages.values.select { |message| message.generation_id == previous_generation.id }
        new_evidence = new_messages.filter_map { |message| message.evidence && normalize_evidence(message.evidence) }
        new_uids = new_messages.map(&:uid)

        previous_messages.reject do |old_message|
          if old_message.evidence
            new_evidence.include?(normalize_evidence(old_message.evidence))
          else
            new_uids.include?(old_message.uid)
          end
        end
      end
    end

    # Compatibility entry points for callers that name the feature by its
    # synchronization, tracking, generation, or state role.  These are the
    # same {MailboxLedger} class, so nested types and all methods are identical.
    MailboxSync = MailboxLedger
    MailboxTracker = MailboxLedger
    MailboxReconciler = MailboxLedger
    MailboxStateLedger = MailboxLedger
    MailboxState = MailboxLedger
    MailboxGeneration = MailboxLedger
    MessageLedger = MailboxLedger
    MailboxRoster = MailboxLedger

    # Per-mailbox registry entry point for callers that prefer the
    # `MailboxRegistry` name over `MailboxLedger::Registry`.
    MailboxRegistry = MailboxLedger::Registry

  end
end
