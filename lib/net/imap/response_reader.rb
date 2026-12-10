# frozen_string_literal: true

module Net
  class IMAP
    # See https://www.rfc-editor.org/rfc/rfc9051#section-2.2.2
    class ResponseReader # :nodoc:
      include NumValidator

      attr_reader :client

      def initialize(client, sock)
        @client, @sock = client, sock
        # cached config
        @max_response_size = nil
        # response buffer state
        @buff = @literal_size = nil
        # state of the literal which is currently being read
        @active_literal_size = @active_literal_start = nil
        # byte offset at which the line currently being read starts
        @line_start = 0
        # true while the remainder of the current line is still expected
        # (e.g. after a literal, whose content may itself end in CRLF)
        @line_continuation_pending = false
      end

      # Reads a single complete response from the socket.
      #
      # Returns an empty string when the socket is closed before any byte of a
      # new response has been read.
      #
      # Raises PartialResponseError when the socket is closed in the middle of
      # a response.  The bytes which were actually received are retained on the
      # error, so the caller may archive them and complete the response later
      # with #resume_response_buffer on a new connection.
      def read_response_buffer
        @max_response_size = client.max_response_size
        @buff = String.new
        @line_start = 0
        catch :eof do
          while true
            guard_response_too_large!
            read_line
            # check before allocating memory for literal
            guard_response_too_large!
            # EOF in the middle of a line: the response is not complete and
            # must be resumed rather than parsed.
            raise_partial_response_error unless line_done?
            break unless literal_size
            read_literal
          end
        end
        buff
      ensure
        reset_state
      end

      # Continues reading a response which was interrupted by a disconnect,
      # using +prefix+--the raw bytes confirmed before the disconnect, e.g.
      # PartialResponseError#partial_response--and the current (new) socket.
      #
      # The prefix is replayed through the response framing state machine:
      # literal length markers and the literal bytes already received are
      # validated against each other, and any byte inside a declared literal
      # (including bytes which look like response markers) is kept verbatim.
      # The remaining bytes are then read from the socket until the response
      # is complete.
      #
      # Raises PartialResponseError again if the new socket is also closed
      # before the response is complete.  Raises DataFormatError if the prefix
      # is not a valid response prefix.
      def resume_response_buffer(prefix)
        prefix = String.try_convert(prefix) or
          raise ArgumentError, "invalid response prefix: %p" % [prefix]
        @max_response_size = client.max_response_size
        @buff = String.new
        state = replay_prefix(prefix.b)
        return buff if state == :complete
        guard_response_too_large!
        catch :eof do
          case state
          when :in_literal
            read_active_literal_remainder
            # a literal is always followed by the rest of its response line
            read_line
            guard_response_too_large!
            read_literal if literal_size
          when :in_line
            read_rest_of_line
            read_literal if literal_size
          end
          until done?
            guard_response_too_large!
            read_line
            # check before allocating memory for literal
            guard_response_too_large!
            break unless literal_size
            read_literal
          end
        end
        buff
      ensure
        reset_state
      end

      private

      # cached config
      attr_reader :max_response_size

      # response buffer state
      attr_reader :buff, :literal_size

      # state of the literal which is currently being read
      attr_reader :active_literal_size, :active_literal_start

      def bytes_read          = buff.bytesize
      def empty?              = buff.empty?
      def done?               = line_done? && !literal_size &&
                                !line_continuation_pending?
      def line_done?          = buff.end_with?(CRLF)
      def active_literal?     = !active_literal_size.nil?
      def line_continuation_pending? = @line_continuation_pending

      def active_literal_bytes_read
        active_literal? ? bytes_read - active_literal_start : 0
      end

      def get_literal_size(buff)
        buff.end_with?("}\r\n") && buff.rindex(/\{(\d+)\}\r\n\z/n) &&
          coerce_number64($1)
      rescue DataFormatError
        raise DataFormatError, format("invalid response literal size (%s)", $1)
      end

      def read_line
        @line_start = bytes_read
        line = (@sock.gets(CRLF, max_response_remaining) or throw_eof!)
        @literal_size = get_literal_size(line)
        buff << line
        @line_continuation_pending = false if line.end_with?(CRLF)
      end

      # Completes a line whose first bytes were already present in the resumed
      # prefix, re-checking the whole line for a (possibly split) marker.
      def read_rest_of_line
        until line_done?
          chunk = (@sock.gets(CRLF, max_response_remaining) or
            raise_partial_response_error)
          buff << chunk
        end
        line = buff.byteslice(@line_start, bytes_read - @line_start)
        @literal_size = get_literal_size(line)
        @line_continuation_pending = false
      end

      def read_literal
        @active_literal_size  = literal_size
        @active_literal_start = buff.bytesize
        buff << read_exact(literal_size)
        finish_literal
      end

      # Reads the still-missing tail of a literal whose first bytes were
      # already confirmed in the resumed prefix.
      def read_active_literal_remainder
        remaining = active_literal_size - active_literal_bytes_read
        buff << read_exact(remaining) unless remaining.zero?
        finish_literal
      end

      def finish_literal
        @literal_size = nil
        @active_literal_size = nil
        @active_literal_start = nil
        # the remainder of the response line is still expected
        @line_continuation_pending = true
      end

      # Reads exactly +length+ bytes, retrying after short reads, and raises
      # PartialResponseError (retaining the confirmed buffer) on early EOF.
      def read_exact(length)
        result = String.new(capacity: length)
        until result.bytesize == length
          chunk = @sock.read(length - result.bytesize, String.new)
          if chunk.nil? || chunk.empty?
            buff << result unless result.empty?
            raise_partial_response_error
          end
          result << chunk
        end
        result
      end

      # Rebuilds the read state from the raw bytes of an interrupted response.
      # Returns :complete, :in_line or :in_literal.
      def replay_prefix(prefix)
        buff << prefix
        pos = 0
        while pos < bytes_read
          marker = buff.index(CRLF, pos)
          unless marker
            # the prefix ended in the middle of a line
            @line_start = pos
            return :in_line
          end
          line_end = marker + CRLF.bytesize
          size = get_literal_size(buff.byteslice(pos, line_end - pos))
          pos = line_end
          next unless size
          available = bytes_read - pos
          if available < size
            # the prefix ended in the middle of this declared literal
            @literal_size         = size
            @active_literal_size  = size
            @active_literal_start = pos
            return :in_literal
          end
          pos += size
          if pos == bytes_read
            # the prefix ended exactly at a literal boundary; the trailing
            # line of the response has not been confirmed yet
            @active_literal_size  = size
            @active_literal_start = pos - size
            @line_continuation_pending = true
            return :in_literal
          end
        end
        :complete
      end

      def throw_eof!
        throw :eof if empty?
        raise_partial_response_error
      end

      def raise_partial_response_error
        raise PartialResponseError.new(
          partial_response:   buff.dup,
          literal_size:       active_literal_size,
          literal_bytes_read: active_literal? ? active_literal_bytes_read : nil,
        )
      end

      def reset_state
        @buff = @literal_size = nil
        @active_literal_size = @active_literal_start = nil
        @line_start = 0
        @line_continuation_pending = false
      end

      def max_response_remaining = max_response_size &.- bytes_read
      def response_too_large?    = max_response_size &.< min_response_size
      def min_response_size      = bytes_read + min_response_remaining

      def min_response_remaining
        return 0 if done?
        if active_literal?
          active_literal_size - active_literal_bytes_read
        else
          (literal_size || 0) + (empty? ? 3 : 2)
        end
      end

      def guard_response_too_large!
        return unless response_too_large?
        raise ResponseTooLargeError.new(
          max_response_size:, bytes_read:, literal_size:,
        )
      end

    end
  end
end
