# frozen_string_literal: true

module Net
  class IMAP < Protocol

    # Net::IMAP::StoreResult represents the result of Net::IMAP#store and
    # Net::IMAP#uid_store.  It contains the FetchData returned by the server
    # together with the contents of the +MODIFIED+ response code, if any.
    #
    # When a +STORE+ command is sent with the +UNCHANGEDSINCE+
    # {modifier}[https://www.rfc-editor.org/rfc/rfc7162.html#section-3.1.3], the
    # server may fail to apply the change to some of the requested messages.
    # Those messages are reported in the tagged +OK+ response's +MODIFIED+
    # response code, and their +MODIFIED+ set is stored in #modified.  All
    # other messages in the requested set were changed successfully.
    #
    # +StoreResult+ inherits from Array for backward compatibility: it contains
    # the same FetchData objects that #store and #uid_store returned before
    # this class was introduced.
    #
    #   result = imap.uid_store(101..102, "+FLAGS", [:Seen], unchangedsince: 8)
    #   result.modified  #=> Net::IMAP::SequenceSet["102"]
    #   result.each {|data| ... } # only message 101 was changed
    #
    # +MODIFIED+ is only sent when the +UNCHANGEDSINCE+ modifier is used.  For
    # other +STORE+ commands, #modified is empty.
    #
    # See also: Net::IMAP#store, Net::IMAP#uid_store
    class StoreResult < Array
      # Returns a StoreResult populated with +fetches+ and +modified+.
      def self.[](*fetches, modified: SequenceSet.empty)
        new(fetches, modified: modified)
      end

      # A SequenceSet containing the messages that were _not_ changed, due to
      # the +UNCHANGEDSINCE+ mod-sequence.
      #
      # This is empty when the server did not send a +MODIFIED+ response code,
      # which means every message in the requested set was changed (or the
      # command did not use +UNCHANGEDSINCE+).
      attr_reader :modified

      # Returns a StoreResult containing +fetches+ and +modified+.
      #
      # The arguments are the same as for ::[].
      def initialize(fetches = [], modified: SequenceSet.empty)
        if modified.nil?
          modified = SequenceSet.empty
        elsif !modified.equal?(SequenceSet.empty)
          modified = SequenceSet[modified].freeze
          raise DataFormatError, "modified cannot include '*'" if
            modified.include_star?
        end
        super(fetches)
        @modified = modified
      end

      # Returns whether +other+ has the same fetches and the same #modified
      # set.  Array comparison is supported when #modified is empty.
      def ==(other)
        (other.respond_to?(:modified) ? modified == other.modified : modified.empty?) \
          && super
      end

      # Hash equality.  Unlike #==, the order of #modified is not significant.
      def hash = [StoreResult, modified, super].hash

      # Hash equality.  Unlike #==, the order of #modified is not significant.
      def eql?(other)
        StoreResult === other && modified == other.modified && super
      end

      # Returns whether the +STORE+ command failed for any message, i.e.
      # whether #modified is not empty.
      #
      # A failed message was _not_ changed by this command, and its previous
      # flag state (or other attribute value) remains the server's current
      # state.
      def rejected? = !modified.empty?

      # Returns whether the +STORE+ command succeeded for every requested
      # message, i.e. whether #modified is empty.
      def complete? = modified.empty?

      # Returns a string that represents the StoreResult.
      #
      #   Net::IMAP::StoreResult[1, 2, modified: SequenceSet["3"]].inspect
      def inspect
        return super if modified.empty?
        "%s[%s, modified: %p]" % [self.class, super, modified]
      end
    end

  end
end
