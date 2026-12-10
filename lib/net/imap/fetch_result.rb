# frozen_string_literal: true

module Net
  class IMAP < Protocol

    # Net::IMAP::FetchResult represents the result of a QRESYNC resynchronizing
    # +UID FETCH (VANISHED)+
    # {command}[rdoc-ref:Net::IMAP#uid_fetch].  It contains the FetchData
    # returned by the server together with the +VANISHED (EARLIER)+ responses.
    #
    # +FetchResult+ inherits from Array for backward compatibility: it contains
    # the same FetchData objects that #uid_fetch returned before this class was
    # introduced.
    #
    #   result = imap.uid_fetch(101..105, %w[FLAGS MODSEQ],
    #                           changedsince: 8, vanished: true)
    #   result.vanished  #=> [#<VanishedData uids=102,104 earlier=true>]
    #   result.each {|data| ... } # only messages 101,103,105 still exist
    #
    # Every UID in #vanished was permanently removed since the
    # +CHANGEDSINCE+ mod-sequence.  Cached state for those UIDs must be
    # discarded; the remaining UIDs in #fetches can be updated in place.
    #
    # See also: Net::IMAP#uid_fetch, VanishedData
    class FetchResult < Array
      # Returns a FetchResult populated with +fetches+ and +vanished+.
      def self.[](*fetches, vanished: [])
        new(fetches, vanished: vanished)
      end

      # An Array of VanishedData for the messages that were permanently removed
      # from the mailbox.
      #
      # This is only populated for QRESYNC resynchronizing fetches, i.e. when
      # Net::IMAP#uid_fetch was called with <tt>vanished: true</tt>.  Otherwise
      # it is empty.
      attr_reader :vanished

      # Returns a FetchResult containing +fetches+ and +vanished+.
      def initialize(fetches = [], vanished: [])
        vanished = Array(vanished).map {|data|
          VanishedData === data or
            raise TypeError, "expected VanishedData, got #{data.class}"
          data
        }
        super(fetches)
        @vanished = vanished.freeze
      end

      # A shortcut for collecting every UID in #vanished into one SequenceSet.
      #
      # Returns SequenceSet.empty when #vanished is empty.
      def vanished_uids
        @vanished_uids ||= vanished.reduce(SequenceSet.empty) {|set, data|
          set | data.uids
        }
      end

      # Returns whether +other+ has the same fetches and the same #vanished
      # responses.  Array comparison is supported when #vanished is empty.
      def ==(other)
        (other.respond_to?(:vanished) ? vanished == other.vanished
                                      : vanished.empty?) \
          && super
      end

      # Hash equality for FetchResult.
      def hash = [FetchResult, vanished, super].hash

      # Hash equality for FetchResult.
      def eql?(other)
        FetchResult === other && vanished == other.vanished && super
      end

      # Returns a string that represents the FetchResult.
      def inspect
        return super if vanished.empty?
        "%s[%s, vanished: %p]" % [self.class, super, vanished]
      end
    end

  end
end
