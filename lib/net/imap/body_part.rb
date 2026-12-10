# frozen_string_literal: true

module Net
  class IMAP < Protocol

    # A MIME body part within a message's +BODYSTRUCTURE+.
    #
    # A BodyPart associates a BodyStructure object with its full MIME part
    # number and the FetchData that contains it.  BodyPart objects are yielded
    # by FetchData#body_parts and can be used to retrieve the part's language,
    # size, and already-fetched content.
    #
    # Part numbers use a dotted string, such as <tt>"1"</tt>,
    # <tt>"1.2"</tt>, <tt>"2.1.3"</tt>.  This is the same form used by
    # FetchData#part and +BODY[...]+ fetch items.
    class BodyPart
      # The BodyStructure for this part.
      attr_reader :body

      # The FetchData which contained #body.
      attr_reader :fetch_data

      # The enclosing BodyPart, when this part is nested within a multipart
      # or message part.
      attr_reader :parent

      # The part number path as an array of integers.
      attr_reader :part_numbers

      def initialize(body:, fetch_data: nil, part_numbers:, parent: nil)
        @body         = body
        @fetch_data   = fetch_data
        @part_numbers = part_numbers.map { Integer(_1) }.freeze
        @parent       = parent
      end

      # The dotted string form of #part_numbers, such as <tt>"1.2"</tt>.
      def number
        part_numbers.join(".")
      end
      alias part_number number
      alias part_number_string number
      alias path number

      # Returns this part's content type as <tt>type/subtype</tt>.
      def content_type
        [body.media_type, body.subtype].compact.join("/")
      end
      alias media_type content_type

      # Returns this part's Content-Type parameters, normalized to a hash.
      def parameters
        body.param || {}
      end
      alias params parameters

      # Returns the part's filename, if one is available.
      #
      # Filenames are taken from the +FILENAME+ Content-Disposition parameter
      # first, and from the +NAME+ Content-Type parameter second.
      def filename
        disposition&.param&.fetch("FILENAME", nil) || parameters["NAME"]
      end
      alias name filename
      alias attachment_filename filename

      # Returns the part's ContentDisposition, or nil.
      def disposition
        body.disposition
      end

      # Returns true when this part has a Content-Disposition of attachment.
      def attachment?
        return false unless disposition || filename
        return true unless disposition
        return false if disposition.dsp_type.nil?
        disposition.dsp_type.casecmp?("attachment") ||
          (disposition.dsp_type.casecmp?("inline") && !filename.nil?)
      end
      alias attachment attachment?

      # Returns the part's declared language, normalized to an array of tags.
      #
      # Returns an empty array when the part itself has no Content-Language.
      # The language of an enclosing message or multipart is _not_ inherited:
      # an unlabeled part must remain unlabeled.
      def languages
        languages_of(body)
      end
      alias language_tags languages

      # Returns the part's first language tag, or nil.
      def language
        languages.first
      end

      # Returns true when this part has at least one language tag.
      def language?
        !language.nil?
      end
      alias has_language? language?

      # Returns this part's declared size in octets, or nil when the server
      # didn't provide it.
      def size
        body.size
      end
      alias bytes size

      # Returns true when every octet of this part is available from
      # #content, including when the part is genuinely empty.
      def fetched?
        case presentation
        when :complete, :empty then true
        else false
        end
      end
      alias available? fetched?
      alias retrieved? fetched?

      # Returns true when this part's body has not been fetched yet.
      def pending?
        presentation == :pending
      end
      alias unfetched? pending?
      alias not_fetched? pending?

      # Returns true when this part has no content and declares a zero size.
      def empty?
        size == 0 && content == ""
      end

      # Returns a state symbol for this part's content:
      #
      # [:empty]    The part was fetched and is genuinely empty.
      # [:complete] The part was fetched and all of its content is available.
      # [:partial]  Only some fragments of the part's content are available.
      # [:pending]  No content for the part has been fetched yet.
      def presentation
        return :pending if content.nil?
        return :empty   if size == 0 && content == ""
        if size
          complete_coverage?(size) ? :complete : :partial
        else
          coverage_start == 0 && contiguous_coverage? ? :complete : :partial
        end
      end
      alias state presentation

      # Returns the part's content, if it has been fetched.
      #
      # Partial +BODY[...]<offset>+ fragments are assembled in offset order.
      # Returns nil when no content has been fetched yet.
      #
      # When fragments leave a gap, the missing octets are represented as
      # +NUL+ bytes but the part remains #partial?.  No gap is invented before
      # the first fragment, so the returned string can be sliced by a caller
      # that has its own offset bookkeeping.
      def content
        fragments = body_fragments
        return if fragments.empty?
        build_content(fragments)
      end
      alias body_content content
      alias data content

      # Returns the part's content decoded according to its
      # Content-Transfer-Encoding, when that encoding is supported.
      #
      # Returns nil when the content has not been fetched.
      def decoded_content
        content&.then { decode_content(_1) }
      end
      alias decoded decoded_content

      # Returns all fetched fragments for this part as [offset, content] pairs,
      # sorted by offset.
      def fragments
        body_fragments.sort_by(&:first)
      end
      alias content_fragments fragments

      # Returns the FETCH source responses that provided content for this
      # part.
      def content_sources
        return [] unless fetch_data
        attr_pattern = body_attr_pattern
        fetch_data.sources.select { |source|
          (source.attr || {}).any? { |name, _| attr_pattern.match?(name) }
        }
      end
      alias fragment_sources content_sources

      def inspect
        "#<%s part=%s type=%s language=%p size=%p state=%s>" % [
          self.class, number, content_type, language, size, presentation
        ]
      end
      alias to_s inspect

      # Yields every leaf BodyPart within +body+.
      #
      # The yielded part numbers are relative to +body+.  Nested
      # MESSAGE/RFC822 parts are traversed, so their encapsulated leaves also
      # receive the correct nested part numbers.
      def self.each(body, fetch_data:, part_numbers: [], parent: nil, &block)
        return enum_for(__method__, body, fetch_data:,
                        part_numbers:, parent:) unless block_given?
        case body
        when BodyTypeMultipart
          if body.parts.nil? || body.parts.empty?
            # A malformed multipart still has one unnamed default part.
            yield self.new(body:, fetch_data:, part_numbers:, parent:)
          else
            multipart_part =
              self.new(body:, fetch_data:, part_numbers:, parent:) if part_numbers.any?
            body.parts.each_with_index do |part, index|
              self.each(part, fetch_data:,
                        part_numbers: [*part_numbers, index + 1],
                        parent: multipart_part, &block)
            end
          end
        when BodyTypeMessage
          message_part = self.new(body:, fetch_data:,
                                  part_numbers:, parent:)
          yield message_part
          if body.body.is_a?(BodyTypeMultipart)
            if body.body.parts.nil? || body.body.parts.empty?
              self.each(body.body, fetch_data:,
                        part_numbers: [*part_numbers, 1],
                        parent: message_part, &block)
            else
              self.each(body.body, fetch_data:,
                        part_numbers:, parent: message_part, &block)
            end
          elsif body.body
            self.each(body.body, fetch_data:,
                      part_numbers: [*part_numbers, 1],
                      parent: message_part, &block)
          end
        else
          part_numbers = [1] if part_numbers.empty?
          yield self.new(body:, fetch_data:, part_numbers:, parent:)
        end
      end

      private

      def languages_of(structure)
        case structure.language
        in nil   then []
        in Array then structure.language.map { _1.to_s }
        in String then [structure.language.to_s]
        end
      end

      def decode_content(str)
        case body.encoding&.upcase
        when "BASE64"
          begin
            require "base64"
            Base64.decode64(str)
          rescue LoadError
            str
          end
        when "QUOTED-PRINTABLE"
          str.gsub(/=\r?\n/n, "").gsub(/=([0-9A-Fa-f]{2})/n) { $1.hex.chr }
        else
          str
        end
      end

      def body_attr_pattern
        /\ABODY\[#{Regexp.escape(number)}(?:\.(?:TEXT|MIME))?\]/ni
      end

      def body_fragments
        return [] unless fetch_data
        attr_pattern = body_attr_pattern
        sources = fetch_data.sources
        sources.flat_map do |source|
          (source.attr || {}).filter_map do |name, value|
            next unless attr_pattern.match?(name)
            offset = fragment_offset(name)
            [offset, value]
          end
        end
      end

      def coverage_start
        body_fragments.map(&:first).min
      end

      def complete_coverage?(expected_size)
        return false unless coverage_start == 0
        covered = 0
        body_fragments.sort_by(&:first).each do |offset, fragment|
          return false if offset > covered
          covered = [covered, offset + fragment.to_s.bytesize].max
        end
        covered >= expected_size
      end

      def contiguous_coverage?
        covered = 0
        body_fragments.sort_by(&:first).each do |offset, fragment|
          return false if offset > covered
          covered = [covered, offset + fragment.to_s.bytesize].max
        end
        true
      end

      def fragment_offset(name)
        if (match = /<(\d+)>\z/n.match(name))
          match[1].to_i
        else
          0
        end
      end

      def build_content(fragments)
        ordered = fragments.sort_by(&:first)
        start   = ordered.first.first
        output  = "".b
        position = start
        ordered.each do |offset, fragment|
          fragment = fragment.to_s.b
          if offset > position
            output << "\0".b * (offset - position)
          elsif offset < position
            skip = position - offset
            next if skip >= fragment.bytesize
            fragment = fragment.byteslice(skip, fragment.bytesize - skip)
          end
          output << fragment
          position = offset + fragment.bytesize
        end
        output
      end
    end

  end
end
