# frozen_string_literal: true

require "json"
require "fileutils"

require "net/imap"
require_relative "partial_archive"

module Net
  class IMAP
    module PartialArchive
      # Reproduces the two-round quote-attachment archive described by the
      # task:
      #
      # * round one delivers the outer attachment (original message) as the
      #   transfer representation +QUJDRA==+, reassembled from a head and a
      #   tail partial response with an identical overlap plus a mid-stream
      #   retransmission, decoding to +ABCD+; the same-named inner attachment
      #   in the forwarded message is independently confirmed as zero bytes;
      # * a gap-only part demonstrates precise range re-fetch;
      # * round two gives different bytes on the overlap: the outer part is
      #   held for review with its conflict range listed, while the empty
      #   inner part is still delivered;
      # * a late packet arriving after disconnect and a mailbox-label change
      #   is diverted to history and never counted as a continuation.
      #
      # {#run} writes an archive tree with per-run JSON manifests and a top
      # level index, and returns a result hash containing the sessions,
      # reports and derived values for callers and tests.
      class QuoteArchiveScenario
        COMMON_FILENAME = "quote.pdf"
        MAILBOX = "INBOX"
        UIDVALIDITY = 1_765_000_000

        # Base64 transfer of the outer attachment's real content "ABCD".
        OUTER_TRANSFER = "QUJDRA==".b
        OUTER_CONTENT = "ABCD".b

        OUTER_UID = 101
        OUTER_SEQUENCE = 5
        OUTER_SECTION = [2]

        INNER_UID = 102
        INNER_SEQUENCE = 6
        INNER_SECTION = [1, 2]

        GAP_UID = 103
        GAP_SEQUENCE = 7
        GAP_SECTION = [3]

        STALE_MAILBOX = "Archive/Quotes"
        STALE_UIDVALIDITY = 999

        def self.run(root:)
          new(root).run
        end

        def initialize(root)
          @root = File.expand_path(root)
          @results = {}
        end

        def run
          FileUtils.mkdir_p(@root)
          @results[:catalog] = run_catalog_discovery
          @results[:round1] = run_clean_round
          @results[:gap_refetch] = run_gap_refetch
          @results[:round2] = run_conflict_round
          @results[:stale] = run_stale_packet
          write_index
          @results
        end

        def outer_identity
          @outer_identity ||= Identity.new(
            mailbox: MAILBOX,
            uidvalidity: UIDVALIDITY,
            uid: OUTER_UID,
            sequence: OUTER_SEQUENCE,
            section: OUTER_SECTION,
            filename: COMMON_FILENAME,
          )
        end

        def inner_identity
          @inner_identity ||= Identity.new(
            mailbox: MAILBOX,
            uidvalidity: UIDVALIDITY,
            uid: INNER_UID,
            sequence: INNER_SEQUENCE,
            section: INNER_SECTION,
            filename: COMMON_FILENAME,
          )
        end

        def gap_identity
          @gap_identity ||= Identity.new(
            mailbox: MAILBOX,
            uidvalidity: UIDVALIDITY,
            uid: GAP_UID,
            sequence: GAP_SEQUENCE,
            section: GAP_SECTION,
            filename: "gap.pdf",
          )
        end

        private

        # Builds the parsed BODYSTRUCTURE trees exactly as Net::IMAP's
        # ResponseParser would produce them for the original message and the
        # forwarded copy, then discovers the real part identities, sections,
        # transfer encodings and confirmed sizes.
        def run_catalog_discovery
          original_structure = Net::IMAP::BodyTypeMultipart.new(
            "MULTIPART", "MIXED",
            [
              Net::IMAP::BodyTypeText.new(
                "TEXT", "PLAIN", { "CHARSET" => "UTF-8" }, nil, nil, "7BIT", 11, 1,
                nil, nil, nil, nil, nil,
              ),
              Net::IMAP::BodyTypeBasic.new(
                "APPLICATION", "PDF", { "NAME" => COMMON_FILENAME }, nil, nil,
                "BASE64", OUTER_TRANSFER.bytesize, nil,
                Net::IMAP::ContentDisposition.new("ATTACHMENT", { "FILENAME" => COMMON_FILENAME }),
                nil, nil, nil,
              ),
            ],
            nil, nil, nil, nil, nil,
          )

          forwarded_inner_structure = Net::IMAP::BodyTypeMultipart.new(
            "MULTIPART", "MIXED",
            [
              Net::IMAP::BodyTypeText.new(
                "TEXT", "PLAIN", nil, nil, nil, "7BIT", 5, 1, nil, nil, nil, nil, nil,
              ),
              Net::IMAP::BodyTypeBasic.new(
                "APPLICATION", "PDF", nil, nil, nil, "BASE64", 0, nil,
                Net::IMAP::ContentDisposition.new("ATTACHMENT", { "FILENAME" => COMMON_FILENAME }),
                nil, nil, nil,
              ),
            ],
            nil, nil, nil, nil, nil,
          )
          forwarded_structure = Net::IMAP::BodyTypeMultipart.new(
            "MULTIPART", "MIXED",
            [
              Net::IMAP::BodyTypeMessage.new(
                "MESSAGE", "RFC822", nil, nil, nil, "7BIT", 123,
                nil, forwarded_inner_structure, 3, nil, nil, nil, nil, nil,
              ),
            ],
            nil, nil, nil, nil, nil,
          )

          original_descriptors = PartCatalog.describe(
            original_structure, mailbox: MAILBOX, uid: OUTER_UID,
            sequence: OUTER_SEQUENCE, uidvalidity: UIDVALIDITY,
          )
          forwarded_descriptors = PartCatalog.describe(
            forwarded_structure, mailbox: MAILBOX, uid: INNER_UID,
            sequence: INNER_SEQUENCE, uidvalidity: UIDVALIDITY,
          )

          catalog = {
            original_message: {
              identity: outer_identity.to_h,
              attachments: original_descriptors.select(&:attachment).map { |d| descriptor_h(d) },
            },
            forwarded_message: {
              identity: inner_identity.to_h,
              attachments: forwarded_descriptors.select(&:attachment).map { |d| descriptor_h(d) },
            },
          }

          FileUtils.mkdir_p(File.join(@root, "reports"))
          File.binwrite(File.join(@root, "reports", "part-catalog.json"),
                        JSON.pretty_generate(catalog) + "\n")

          outer_descriptor = original_descriptors.find { |d| d.section == OUTER_SECTION }
          inner_descriptor = forwarded_descriptors.find { |d| d.section == INNER_SECTION }
          raise "catalog did not discover outer part" unless outer_descriptor
          raise "catalog did not discover inner part" unless inner_descriptor
          raise "catalog outer identity mismatch" unless outer_descriptor.identity == outer_identity
          raise "catalog inner identity mismatch" unless inner_descriptor.identity == inner_identity
          raise "catalog outer size mismatch" unless outer_descriptor.size == OUTER_TRANSFER.bytesize
          raise "catalog inner size mismatch" unless inner_descriptor.size == 0

          catalog.merge(
            original_descriptors: original_descriptors,
            forwarded_descriptors: forwarded_descriptors,
            outer_descriptor: outer_descriptor,
            inner_descriptor: inner_descriptor,
          )
        end

        def descriptor_h(descriptor)
          {
            identity: descriptor.identity.to_h,
            section: descriptor.section,
            filename: descriptor.filename,
            size: descriptor.size,
            encoding: descriptor.encoding,
            media_type: descriptor.media_type,
            subtype: descriptor.subtype,
            attachment: descriptor.attachment,
          }
        end

        def run_clean_round
          session = Session.new(mailbox: MAILBOX, uidvalidity: UIDVALIDITY)
          outer = session.part(outer_identity,
                               expected_size: OUTER_TRANSFER.bytesize,
                               encoding: "base64")
          inner = session.part(inner_identity, expected_size: 0)
          inner.confirm_size(0, source: "BODYSTRUCTURE (#{inner_identity.part_attr} size=0)")

          head = session.receive(Chunk.new(
            identity: outer_identity, offset: 0, data: "QUJDR",
            source: "FETCH #{OUTER_SEQUENCE} (BODY[2]<0>)",
          ))
          replayed = session.receive(Chunk.new(
            identity: outer_identity, offset: 2, data: "JDR",
            source: "FETCH #{OUTER_SEQUENCE} (BODY[2]<2>) retransmission",
          ))
          tail = session.receive(Chunk.new(
            identity: outer_identity, offset: 4, data: "RA==",
            source: "FETCH #{OUTER_SEQUENCE} (BODY[2]<4>)",
          ))
          empty = session.receive(Chunk.new(
            identity: inner_identity, offset: 0, data: "",
            source: "FETCH #{INNER_SEQUENCE} (BODY[1.2]<0>) empty literal",
          ))

          report = Archiver.new(@root).export(
            session, "round-1-clean",
            encodings: { outer_identity.key => "base64" },
          )

          {
            session: session,
            report: report,
            outer: outer,
            inner: inner,
            ingest: [head, replayed, tail, empty],
            outer_transfer: outer.data,
            outer_content: outer.decoded_data,
            inner_content: inner.data,
          }
        end

        def run_gap_refetch
          part = PartAssembly.new(gap_identity,
                                  expected_size: OUTER_TRANSFER.bytesize,
                                  encoding: "base64")
          part.add(0, "QU", source: "head partial")
          part.add(6, "==", source: "tail partial")
          gaps_before = part.missing_ranges.dup
          requests = part.refetch_requests.map(&:to_h)

          refetched = part.add(2, "JDRA", source: "precise gap re-fetch BODY[3]<2>")
          duplicate = part.add(2, "JDRA", source: "valid retransmission of the refetched segment")

          FileUtils.mkdir_p(File.join(@root, "reports"))
          gap_report = {
            identity: gap_identity.to_h,
            transfer: OUTER_TRANSFER,
            gaps_before: gaps_before,
            refetch_requests: requests,
            gaps_after: part.missing_ranges,
            refetch_action: refetched.action,
            duplicate_action: duplicate.action,
            retransmissions: part.retransmissions,
            storage_bytes: part.storage_bytes,
            decoded_content: part.decoded_data,
          }
          File.binwrite(File.join(@root, "reports", "gap-refetch.json"),
                        JSON.pretty_generate(gap_report) + "\n")

          gap_report.merge(part: part)
        end

        def run_conflict_round
          session = Session.new(mailbox: MAILBOX, uidvalidity: UIDVALIDITY)
          outer = session.part(outer_identity,
                               expected_size: OUTER_TRANSFER.bytesize,
                               encoding: "base64")
          inner = session.part(inner_identity, expected_size: 0)
          inner.confirm_size(0, source: "BODYSTRUCTURE (BODY[1.2] size=0)")

          session.receive(Chunk.new(
            identity: outer_identity, offset: 0, data: "QUJDR",
            source: "round-2 FETCH #{OUTER_SEQUENCE} (BODY[2]<0>)",
          ))
          conflict_chunk = session.receive(Chunk.new(
            identity: outer_identity, offset: 4, data: "WA==",
            source: "round-2 FETCH #{OUTER_SEQUENCE} (BODY[2]<4>) conflicting overlap",
          ))
          session.receive(Chunk.new(
            identity: inner_identity, offset: 0, data: "",
            source: "round-2 FETCH #{INNER_SEQUENCE} (BODY[1.2]<0>) empty literal",
          ))

          report = Archiver.new(@root).export(
            session, "round-2-conflict",
            encodings: { outer_identity.key => "base64" },
          )

          {
            session: session,
            report: report,
            outer: outer,
            inner: inner,
            conflict_chunk: conflict_chunk,
            conflict_ranges: outer.conflict_ranges,
            candidate_transfer: outer.candidate_data,
          }
        end

        def run_stale_packet
          session = Session.new(mailbox: MAILBOX, uidvalidity: UIDVALIDITY)
          session.receive(Chunk.new(
            identity: outer_identity, offset: 0, data: "QUJDR",
            source: "old connection round 1",
          ))
          accepted_part = session.current_round.part_for(outer_identity)
          accepted_storage = accepted_part.storage_bytes

          session.disconnect!
          session.open_round(mailbox: STALE_MAILBOX, uidvalidity: STALE_UIDVALIDITY)

          late_chunk = Chunk.new(
            identity: outer_identity, offset: 5, data: "LATE",
            source: "late response from disconnected connection",
          )
          outcome = session.receive(late_chunk)

          report = Archiver.new(@root).export(session, "stale-late-packet")

          {
            session: session,
            report: report,
            outcome: outcome,
            history: session.history,
            accepted_storage_before_disconnect: accepted_storage,
            old_round_parts: session.rounds.first.parts.values.map(&:to_h),
          }
        end

        def write_index
          index = {
            format: "gsb-quote-archive-index",
            format_version: 1,
            generated_at: Time.now.utc.iso8601,
            scenario: "GSB1109-PERSONAL-63059",
            constants: {
              outer_transfer_base64: OUTER_TRANSFER,
              outer_content: OUTER_CONTENT,
              common_filename: COMMON_FILENAME,
            },
            catalog: {
              report: "reports/part-catalog.json",
              outer_section: OUTER_SECTION,
              outer_size: OUTER_TRANSFER.bytesize,
              inner_section: INNER_SECTION,
              inner_size: 0,
            },
            rounds: {
              "round-1-clean": {
                manifest: "round-1-clean/manifest.json",
                outer: round1_summary,
                inner: inner_summary(@results[:round1]),
              },
              "gap-refetch": { report: "reports/gap-refetch.json" },
              "round-2-conflict": {
                manifest: "round-2-conflict/manifest.json",
                outer: conflict_summary,
                inner: inner_summary(@results[:round2]),
              },
              "stale-late-packet": {
                manifest: "stale-late-packet/manifest.json",
                history: "history/late-deliveries.jsonl",
                reason: @results[:stale][:outcome].reason,
              },
            },
          }
          File.binwrite(File.join(@root, "manifest.json"),
                        JSON.pretty_generate(index) + "\n")
        end

        def round1_summary
          result = @results[:round1]
          entry = result[:report].entries.find { |entry| entry[:identity][:uid] == OUTER_UID }
          {
            identity: outer_identity.to_h,
            status: result[:outer].status,
            transfer: result[:outer_transfer],
            decoded_content: result[:outer_content],
            storage_bytes: result[:outer].storage_bytes,
            retransmissions: result[:outer].retransmissions,
            overlap_dedup_bytes: result[:outer].dedup_bytes,
            file: entry&.fetch(:path, nil),
            decoded_bytes: entry&.fetch(:decoded_bytes, nil),
          }
        end

        def inner_summary(round_result)
          entry = round_result[:report].entries.find do |entry|
            entry[:identity][:uid] == INNER_UID
          end
          {
            identity: inner_identity.to_h,
            status: round_result[:inner].status,
            content_bytes: round_result[:inner].data.bytesize,
            confirmed_empty: round_result[:inner].empty?,
            file: entry&.fetch(:path, nil),
          }
        end

        def conflict_summary
          result = @results[:round2]
          entry = result[:report].entries.find { |entry| entry[:identity][:uid] == OUTER_UID }
          {
            identity: outer_identity.to_h,
            status: result[:outer].status,
            conflict_ranges: result[:conflict_ranges],
            candidate_transfer: result[:candidate_transfer],
            review_path: entry&.fetch(:review_path, nil),
            conflict_report: entry&.fetch(:conflict_report_path, nil),
            deliverable: entry&.fetch(:deliverable, false),
          }
        end
      end
    end
  end
end
