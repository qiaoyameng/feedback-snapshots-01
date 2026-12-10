# frozen_string_literal: true

module Net
  class IMAP < Protocol

    # FetchCollection provides helpers for working with the array of FETCH
    # responses returned by Net::IMAP#fetch and Net::IMAP#uid_fetch.
    #
    # A server is allowed to split a message's attributes across several
    # +FETCH+ responses, and may interleave those responses with responses for
    # other messages.  FetchCollection.coalesce combines all of the responses
    # for each message while still preserving every original response as
    # evidence.
    module FetchCollection
      module_function

      # :call-seq: coalesce(responses) -> array of FetchStruct
      #
      # Combines all FETCH responses for the same message into a single result.
      # Results preserve their original order, and each result retains the
      # responses that contributed to it as FetchStruct#sources.
      #
      # +UIDFETCH+ responses are grouped by #uid.  Other +FETCH+ responses are
      # grouped by the +UID+ attribute when it is available, or by #seqno
      # otherwise.
      def coalesce(responses)
        groups = {}
        responses.each do |response|
          key = message_key(response)
          if (previous = groups[key])
            groups[key] = previous.merge(response)
          else
            groups[key] = response
          end
        end
        groups.values
      end

      # :call-seq: merge(response, *responses) -> FetchStruct or nil
      #
      # Merges the given FETCH responses into a single result, even if they
      # are not in the same order or do not have a contiguous set of
      # attributes.  Returns nil when no responses are given.
      def merge(response, *responses)
        (responses.unshift(response)).compact.reduce { |merged, other|
          merged.merge(other)
        }
      end

      # :call-seq: from_responses(responses) -> array of FetchStruct
      #
      # Alias for #coalesce.
      def from_responses(responses) = coalesce(responses)

      # :call-seq: new(responses) -> array of FetchStruct
      #
      # Coalesces +responses+.  FetchCollection itself is a module, so this
      # constructor is provided for convenience.
      def new(responses) = coalesce(responses)

      # Returns a stable key that identifies the message for +response+.
      #
      # A FETCH response which carries a UID is always grouped by that UID.
      # Responses without a UID are grouped by sequence number.  These keys
      # are kept separate so a sequence number can never be mistaken for a
      # UID belonging to a different message.
      def message_key(response)
        case response
        when UIDFetchData
          [:uid, response.uid]
        when FetchData
          uid = response.attr&.fetch("UID", nil)
          uid ? [:uid, uid] : [:seqno, response.seqno]
        else
          [:object, response]
        end
      end
    end

  end
end
