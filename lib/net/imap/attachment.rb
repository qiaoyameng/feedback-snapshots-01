# frozen_string_literal: true

require "digest"

module Net
  class IMAP < Protocol

    # An AttachmentReceipt records how one attachment was retrieved from a
    # message, independently of the attachment's content.
    #
    # Two attachments may have exactly the same content.  When that happens,
    # AttachmentArchive can store the bytes once while each receipt continues
    # to identify its own message, part number, language, and source.
    class AttachmentReceipt
      # The BodyPart which was downloaded.
      attr_reader :part

      # The FetchData which provided #part (and its content, when fetched).
      attr_reader :fetch_data

      # The message UID, when known.
      attr_reader :uid

      # The message sequence number, when known.
      attr_reader :seqno

      # The dotted MIME part number, such as <tt>"3.1"</tt>.
      attr_reader :part_number

      # The attachment's language tags.
      attr_reader :languages

      # The URI or other location label for this receipt, when one was given.
      attr_reader :location

      def initialize(part:, fetch_data: nil, uid: nil, location: nil)
        @part        = part
        @fetch_data  = fetch_data || part.fetch_data
        @uid         = uid || @fetch_data&.uid
        @seqno       = @fetch_data.respond_to?(:seqno) ? @fetch_data.seqno : nil
        @part_number = part.number
        @languages   = part.languages.dup.freeze
        @location    = location
      end

      # Returns the attachment's filename.
      def filename; part.filename end

      # Returns the attachment's content type.
      def content_type; part.content_type end

      # Returns the attachment's declared size in octets.
      def size; part.size end
      alias bytes size

      # Returns the downloaded content, assembled from all fetched fragments.
      def content; part.content end

      # Returns the downloaded content after Content-Transfer-Encoding
      # decoding.
      def decoded_content; part.decoded_content end

      # Returns the attachment's presentation state.
      def presentation; part.presentation end
      alias state presentation

      # Returns true when the attachment's content is complete or empty.
      def fetched?; part.fetched? end

      # Returns the raw FETCH responses which provided the attachment's
      # content.
      def sources; part.content_sources end
      alias receipts sources
      alias evidence sources
      alias provenance sources

      # Returns a digest over the attachment's identity (not its content).
      # Receipts for different parts must have different identity digests,
      # even when their content is identical.
      def identity_digest
        @identity_digest ||= Digest::SHA256.hexdigest(
          [uid, seqno, part_number, filename, languages.join(",")].join("\x00")
        ).freeze
      end
      alias receipt_digest identity_digest
      alias provenance_digest identity_digest

      # Returns a digest over the attachment's downloaded content.
      def content_digest
        return if content.nil?
        Digest::SHA256.hexdigest(content.to_s.b)
      end
      alias downloaded_digest content_digest

      # Returns true when +other+ has the same identity.
      def same_identity?(other)
        identity_digest == other.identity_digest
      end

      def inspect
        "#<%s uid=%p part=%s filename=%p languages=%p size=%p state=%s>" % [
          self.class, uid, part_number, filename, languages, size, presentation
        ]
      end
      alias to_s inspect
    end

    # AttachmentArchive stores the content of attachments retrieved from one or
    # more messages.
    #
    # Content is deduplicated by digest, so attachments with identical bytes
    # share the archived content.  Every attachment still gets its own
    # AttachmentReceipt, preserving the message UID, part number, language,
    # and source response for each.
    #
    #   archive = Net::IMAP::AttachmentArchive.new
    #   fetch_data.attachments.each {|part| archive.add(part) }
    #   archive.count         # number of distinct attachments
    #   archive.unique_count  # number of distinct content blobs
    class AttachmentArchive
      # The shared archived content for one digest.
      #
      # * #digest:   the content digest
      # * #content:  the shared content bytes
      # * #receipts: all attachment receipts for this content
      Entry = Data.define(:digest, :content, :receipts) do
        def size; receipts.size end
        alias count size
      end

      def initialize
        @entries  = {}
        @receipts = []
      end

      # Adds an attachment part to the archive and returns its receipt.
      #
      # +part+ may be a BodyPart or an AttachmentReceipt.
      def add(part, uid: nil, location: nil)
        receipt =
          if part.is_a?(AttachmentReceipt)
            part
          else
            AttachmentReceipt.new(part:, uid:, location:)
          end
        digest = content_digest(receipt.content)
        unless digest.nil?
          entry  = @entries[digest]
          if entry
            entry.receipts << receipt
            entry.receipts.freeze
          else
            @entries[digest] = Entry.new(
              digest:, content: receipt.content, receipts: [receipt]
            )
          end
        end
        @receipts << receipt
        receipt
      end
      alias << add
      alias store add

      # Adds all BodyParts in +fetch_data+ which look like attachments.
      #
      # Returns the receipts that were added.
      def add_attachments(fetch_data, uid: nil)
        fetch_data.attachments.map { |part| add(part, uid:) }
      end
      alias add_parts add_attachments

      # Returns all attachment receipts, in insertion order.
      def receipts; @receipts.dup end
      alias attachments receipts
      alias entries_metadata receipts

      # Returns the distinct shared content digests.
      def digests; @entries.keys end

      # Returns the archived content for +digest+.
      def content_for_digest(digest)
        @entries[digest]&.content
      end

      # Returns the content archived for +receipt+.
      def content_for(receipt)
        content_for_digest(
          receipt.respond_to?(:content_digest) ?
            receipt.content_digest : content_digest(receipt.content)
        )
      end

      # Returns all receipts which share the same content as +receipt_or_content+.
      def receipts_for_content(content_or_receipt)
        digest =
          if content_or_receipt.respond_to?(:content)
            content_digest(content_or_receipt.content)
          else
            content_digest(content_or_receipt)
          end
        @entries[digest]&.receipts&.dup || []
      end

      # Returns the stored Entry for +receipt+, including the shared content
      # and all receipts for it.
      def entry_for(receipt)
        @entries[content_digest(receipt.content)]
      end

      # Returns the number of distinct content entries.
      def unique_count
        @entries.size
      end

      # Returns the number of attachment receipts.
      def count
        @receipts.size
      end
      alias size count

      # Returns true when every archived attachment was fully fetched.
      def complete?
        @receipts.all?(&:fetched?)
      end

      def content_digest(content)
        return if content.nil?
        Digest::SHA256.hexdigest(content.to_s.b)
      end
      alias digest_for_content content_digest
      alias digest content_digest

      def inspect
        "#<%s receipts=%d unique=%d>" % [
          self.class, count, unique_count
        ]
      end
      alias to_s inspect
    end

  end
end
