# frozen_string_literal: true

# Dependency-free verification for the GSB1109-PERSONAL-63059 partial
# archive contract.  Runs under plain Ruby (no minitest/test-unit needed):
#
#   ruby -Ilib test/partial_archive_self_check.rb
#   sh .feedback/ruby-env.sh ruby test/partial_archive_self_check.rb

lib_dir = File.expand_path("../lib", __dir__)
$LOAD_PATH.unshift(lib_dir) unless $LOAD_PATH.include?(lib_dir)

require "json"
require "tmpdir"
require "fileutils"

require "net/imap"
require "net/imap/quote_archive_scenario"

PA = Net::IMAP::PartialArchive
Scenario = PA::QuoteArchiveScenario

$checks = 0
$failures = []

def check(condition, message)
  $checks += 1
  unless condition
    $failures << message
    warn "FAIL: #{message}"
  end
end

def check_equal(expected, actual, message)
  check(expected == actual, "#{message} (expected #{expected.inspect}, got #{actual.inspect})")
end

# ---------------------------------------------------------------------------
# Span algebra
# ---------------------------------------------------------------------------
span = PA::Span.new(0, 8)
check_equal [0, 8], span.to_a, "Span#to_a"
check span.include?(4) && !span.include?(8), "Span half-open semantics"
check_equal 1, span.intersection(PA::Span.new(4, 5)).length, "Span intersection length"
check_equal [PA::Span.new(2, 6)], PA::Span.new(0, 8).subtract([PA::Span.new(0, 2), PA::Span.new(6, 8)]),
            "Span subtract yields the precise gap"
check_equal [[0, 5], [5, 8]], PA::Span.union([PA::Span.new(5, 8), PA::Span.new(0, 5)], adjacent: false).map(&:to_a),
            "Span.union sorts disjoint spans"
check_equal [[0, 8]], PA::Span.union([PA::Span.new(0, 5), PA::Span.new(5, 8)]).map(&:to_a),
            "Span.union merges adjacent spans"
check_equal [], PA::Span.new(0, 0).subtract([PA::Span.new(0, 0)]), "zero-length span subtraction is empty"

# ---------------------------------------------------------------------------
# Round 1: clean reassembly of outer QUJDRA== -> ABCD with overlap + resend
# ---------------------------------------------------------------------------
results = Scenario.run(root: Dir.mktmpdir("gsb63059-"))
r1 = results[:round1]
r2 = results[:round2]
gap = results[:gap_refetch]
stale = results[:stale]

outer = r1[:outer]
inner = r1[:inner]

check_equal Scenario::OUTER_TRANSFER, r1[:outer_transfer], "round1 outer transfer reassembled"
check_equal Scenario::OUTER_CONTENT, r1[:outer_content], "round1 outer decodes to ABCD"
check_equal "ABCD", "QUJDRA==".unpack1("m"), "constant QUJDRA== decodes to ABCD"
check_equal :complete, outer.status, "round1 outer status complete"
check outer.complete?, "round1 outer complete?"
check !outer.conflicted?, "round1 outer has no conflicts"
check_equal 8, outer.storage_bytes, "round1 unique transfer storage is 8 bytes"
check_equal 1, outer.retransmissions, "one pure retransmission counted"
check_equal 4, outer.dedup_bytes, "identical overlap bytes deduplicated (3 resend + 1 overlap)"
check_equal [[0, 8]], outer.covered_spans.map(&:to_a), "round1 outer covers full span"
check_equal [], outer.missing_ranges, "round1 outer has no missing ranges"
check_equal :retransmitted, r1[:ingest][1].action, "mid-stream same-segment resend classified retransmitted"
check_equal :stored, r1[:ingest][2].action, "tail chunk with identical overlap classified stored"

# Inner same-named attachment in the forwarded message is genuinely empty.
check_equal :empty, inner.status, "round1 inner status empty"
check inner.empty?, "round1 inner confirmed empty?"
check_equal 0, inner.data.bytesize, "round1 inner transfer is zero bytes"
check_equal 0, inner.storage_bytes, "round1 inner storage zero"
check inner.complete?, "round1 empty part is complete"

# Real identities are recovered and the two same-named parts stay distinct.
outer_id = Scenario.new(Dir.mktmpdir).outer_identity
inner_id = Scenario.new(Dir.mktmpdir).inner_identity
check_equal "INBOX", outer_id.mailbox, "outer real mailbox label"
check_equal 101, outer_id.uid, "outer real UID"
check_equal 5, outer_id.sequence, "outer real sequence"
check_equal [2], outer_id.section, "outer MIME section path"
check_equal "quote.pdf", outer_id.filename, "common attachment filename"
check_equal 102, inner_id.uid, "inner real UID"
check_equal 6, inner_id.sequence, "inner real sequence"
check_equal [1, 2], inner_id.section, "inner nested forwarded-part section"
check_equal "quote.pdf", inner_id.filename, "inner shares the filename"
check outer_id.key != inner_id.key, "same filename but distinct part identity keys"
check outer_id.slug != inner_id.slug, "same filename but distinct archive path slugs"

outer_entry = r1[:report].entries.find { |entry| entry[:identity][:uid] == 101 }
inner_entry = r1[:report].entries.find { |entry| entry[:identity][:uid] == 102 }
check outer_entry[:deliverable] && outer_entry[:decoded_bytes] == 4, "outer manifest entry delivered 4 bytes"
check inner_entry[:deliverable] && inner_entry[:decoded_bytes] == 0, "inner manifest entry delivered 0 bytes"
check File.file?(File.join(r1[:report].run_dir, outer_entry[:path])), "outer file exists on disk"
check File.file?(File.join(r1[:report].run_dir, inner_entry[:path])), "inner empty file exists on disk"
check_equal "ABCD", File.binread(File.join(r1[:report].run_dir, outer_entry[:path])), "outer file content is ABCD"
check_equal 0, File.size(File.join(r1[:report].run_dir, inner_entry[:path])), "inner file is zero bytes on disk"

# ---------------------------------------------------------------------------
# Gap-only ranges can be precisely re-fetched and replays stay free
# ---------------------------------------------------------------------------
check_equal [[2, 6]], gap[:gaps_before], "gap demo identifies exact missing range"
check_equal "BODY[3]<2>", gap[:refetch_requests].first[:attr], "refetch attr targets the precise gap offset"
check_equal 4, gap[:refetch_requests].first[:length], "refetch request length is the gap length"
check_equal [], gap[:gaps_after], "gap closed after precise refetch"
check_equal "ABCD", gap[:decoded_content], "gap-refetched part decodes to ABCD"
check_equal 8, gap[:storage_bytes], "refetch fills storage to unique size"
check_equal :retransmitted, gap[:duplicate_action], "duplicate refetch segment is a valid retransmission"
check_equal 1, gap[:retransmissions], "duplicate counted once as retransmission"
check_equal 8, gap[:part].storage_bytes, "valid retransmission does not grow body storage"

# ---------------------------------------------------------------------------
# Round 2: conflicting overlap -> outer held with ranges; inner still delivered
# ---------------------------------------------------------------------------
r2_outer = r2[:outer]
check_equal :conflict, r2_outer.status, "round2 outer status conflict"
check r2_outer.conflicted?, "round2 outer conflicted?"
check_equal [[4, 5]], r2[:conflict_ranges], "conflict range listed precisely as 4...5"
check_equal [[4, 5]], r2_outer.conflict_ranges, "part conflict_ranges matches"
conflict = r2_outer.conflicts.first
check_equal 4, conflict.differences.first[:offset], "conflicting byte offset"
check_equal 82, conflict.differences.first[:existing], "first-writer overlap byte 'R' = 0x52"
check_equal 87, conflict.differences.first[:incoming], "incoming overlap byte 'W' = 0x57"
check_equal "QUJDRA==", r2[:candidate_transfer], "first-writer candidate keeps the original transfer"
check_equal 1, r2[:report].conflict_entries.size, "exactly one conflicted report entry"
check_equal 1, r2[:report].delivered_entries.size, "only the inner part is delivered in round2"
r2_inner_entry = r2[:report].entries.find { |entry| entry[:identity][:uid] == 102 }
check r2_inner_entry[:deliverable] && r2_inner_entry[:decoded_bytes] == 0,
      "round2 inner empty part still delivered"
r2_outer_entry = r2[:report].entries.find { |entry| entry[:identity][:uid] == 101 }
check !r2_outer_entry[:deliverable], "round2 outer not marked deliverable"
check File.file?(File.join(r2[:report].run_dir, r2_outer_entry[:review_path])),
      "conflicted outer candidate staged under review/"
check File.file?(File.join(r2[:report].run_dir, r2_outer_entry[:conflict_report_path])),
      "conflict report written under review/"
conflict_json = JSON.parse(File.read(File.join(r2[:report].run_dir, r2_outer_entry[:conflict_report_path])))
check_equal [[4, 5]], conflict_json["conflict_ranges"], "conflicts.json lists the range"
check_equal [2], conflict_json["identity"]["section"], "conflict report carries the outer part identity"
check_equal 101, conflict_json["identity"]["uid"], "conflict report carries the outer UID"
check_equal 0, File.size(File.join(r2[:report].run_dir, r2_inner_entry[:path])),
      "round2 inner artifact remains zero bytes"

# ---------------------------------------------------------------------------
# Late packet after disconnect + mailbox label change stays in history
# ---------------------------------------------------------------------------
late = stale[:outcome]
check late.is_a?(PA::LateDelivery), "stale packet yields LateDelivery"
check_equal :mailbox_label_changed, late.reason, "stale reason is mailbox_label_changed"
check_equal 1, stale[:history].size, "exactly one history record"
check_equal "INBOX", late.chunk.identity.mailbox, "late packet still carries the old label"
check_equal Scenario::STALE_MAILBOX, stale[:session].mailbox, "current round uses the changed label"
check stale[:session].current_round.parts.empty?, "changed-label round has no merged parts"
check_equal 5, stale[:accepted_storage_before_disconnect], "old round kept its 5 stored bytes"
old_round_outer = stale[:session].rounds.first.parts.values.find do |part|
  part.identity.uid == 101
end
check_equal 5, old_round_outer.storage_bytes, "late 4 bytes never merged into old round storage"

# Same-label packet after a plain disconnect is also historical.
plain = PA::Session.new(mailbox: "INBOX")
plain.disconnect!
late_same_label = plain.receive(PA::Chunk.new(
  identity: Scenario.new(Dir.mktmpdir).outer_identity, offset: 0, data: "ABCD",
))
check late_same_label.is_a?(PA::LateDelivery) && late_same_label.reason == :disconnected,
      "packet after disconnect with unchanged label is history (:disconnected)"
check plain.history.size == 1 && plain.current_round.parts.empty?,
      "disconnected session does not register the packet"

# ---------------------------------------------------------------------------
# Archive tree / manifest / history artifacts on disk
# ---------------------------------------------------------------------------
archive_root = results.keys # scenario root is internal; re-run into a known tmp root
root = Dir.mktmpdir("gsb63059-archive-")
Scenario.run(root: root)

index = JSON.parse(File.read(File.join(root, "manifest.json")))
check_equal "gsb-quote-archive-index", index["format"], "top-level index manifest"
check_equal Scenario::OUTER_TRANSFER, index["constants"]["outer_transfer_base64"], "index records QUJDRA=="
check_equal Scenario::OUTER_CONTENT, index["constants"]["outer_content"], "index records ABCD"
check File.file?(File.join(root, "round-1-clean", "manifest.json")), "round1 manifest on disk"
check File.file?(File.join(root, "round-2-conflict", "manifest.json")), "round2 manifest on disk"
check File.file?(File.join(root, "reports", "gap-refetch.json")), "gap report on disk"
history_path = File.join(root, "history", "late-deliveries.jsonl")
check File.file?(history_path), "late-deliveries.jsonl on disk"
history_lines = File.readlines(history_path).map { |line| JSON.parse(line) }
check history_lines.size >= 1 && history_lines.all? { |record| record["kind"] == "late_delivery" },
      "history jsonl contains late-delivery records"
check_equal "mailbox_label_changed", history_lines.first["reason"], "history record reason"

r1_manifest = JSON.parse(File.read(File.join(root, "round-1-clean", "manifest.json")))
manifest_outer = r1_manifest["parts"].find { |part| part["identity"]["uid"] == 101 }
check_equal "complete", manifest_outer["status"], "manifest outer status complete"
check_equal 8, manifest_outer["storage_bytes"], "manifest outer unique storage bytes"
check_equal 1, manifest_outer["retransmissions"], "manifest outer retransmission count"
check_equal [[0, 8]], manifest_outer["covered_ranges"], "manifest outer covered ranges"
check_equal [], manifest_outer["missing_ranges"], "manifest outer no missing ranges"
check_equal [2], manifest_outer["identity"]["section"], "manifest outer section"
check_equal "quote.pdf", manifest_outer["identity"]["filename"], "manifest outer filename"
check_equal "INBOX", r1_manifest["round"]["mailbox"], "manifest round records real mailbox"
check r1_manifest["round"]["id"].is_a?(Integer) && r1_manifest["round"]["id"] >= 1, "manifest round id"

# ---------------------------------------------------------------------------
# FetchData adapter: real parsed attribute labels recover identity + offset
# ---------------------------------------------------------------------------
fetch_data = Net::IMAP::FetchData.new(5, {
  "UID" => 101,
  "BODY[2]<0>" => "QUJDR",
})
chunk = PA::FetchAdapter.chunk_from_fetch(fetch_data, mailbox: "INBOX")
check_equal [2], chunk.identity.section, "adapter parses numeric section"
check_equal 0, chunk.offset, "adapter parses partial offset"
check_equal "QUJDR", chunk.data, "adapter carries partial literal"
check_equal 101, chunk.identity.uid, "adapter recovers UID"
check_equal 5, chunk.identity.sequence, "adapter recovers sequence"

nested = Net::IMAP::FetchData.new(6, { "UID" => 102, "BODY[1.2]<4>" => "RA==" })
nested_chunk = PA::FetchAdapter.chunk_from_fetch(nested, mailbox: "INBOX", filename: "quote.pdf")
check_equal [1, 2], nested_chunk.identity.section, "adapter parses nested section 1.2"
check_equal 4, nested_chunk.offset, "adapter parses nested partial offset 4"
check_equal "quote.pdf", nested_chunk.identity.filename, "adapter keeps supplied filename"

parsed = PA::FetchAdapter.parse_attr_key("BODY[1.2]<4>")
check_equal({ section: [1, 2], offset: 4, partial: "4" }, parsed, "parse_attr_key hash")

# End-to-end through a real ResponseParser literal response.
parser = Net::IMAP::ResponseParser.new
parsed_response = parser.parse("* 5 FETCH (UID 101 BODY[2]<0> {5}\r\nQUJDR)\r\n")
parsed_fetch = parsed_response.respond_to?(:attr) ? parsed_response : parsed_response.data
check parsed_fetch.is_a?(Net::IMAP::FetchData), "ResponseParser returns FetchData for partial FETCH"
if parsed_fetch
  parser_chunk = PA::FetchAdapter.chunk_from_fetch(parsed_response, mailbox: "INBOX")
  check_equal "QUJDR", parser_chunk.data, "parsed partial literal bytes survive"
  check_equal 0, parser_chunk.offset, "parsed partial offset recovered"
  check_equal 101, parser_chunk.identity.uid, "parsed response UID recovered"
end

# ---------------------------------------------------------------------------
# BODYSTRUCTURE catalog discovers the real part identities and sizes
# ---------------------------------------------------------------------------
catalog = results[:catalog]
check catalog[:outer_descriptor].is_a?(PA::PartDescriptor), "catalog yields PartDescriptor"
check_equal [2], catalog[:outer_descriptor].section, "catalog discovers outer section [2]"
check_equal 8, catalog[:outer_descriptor].size, "catalog outer confirmed transfer size 8"
check_equal "base64", catalog[:outer_descriptor].encoding, "catalog outer transfer encoding"
check_equal "quote.pdf", catalog[:outer_descriptor].filename, "catalog outer filename"
check_equal [1, 2], catalog[:inner_descriptor].section, "catalog discovers nested inner section [1,2]"
check_equal 0, catalog[:inner_descriptor].size, "catalog independently confirms inner size zero"
check catalog[:inner_descriptor].attachment, "catalog marks inner as attachment"
check_equal 2, catalog[:original_descriptors].size, "catalog lists original text + pdf once each"
check_equal 3, catalog[:forwarded_descriptors].size, "catalog lists forward message + nested text + pdf"

catalog_json_path = File.join(root, "reports", "part-catalog.json")
check File.file?(catalog_json_path), "part-catalog.json written"
catalog_json = JSON.parse(File.read(catalog_json_path))
check_equal [2], catalog_json["original_message"]["attachments"].first["section"],
            "catalog JSON outer section"
check_equal 0, catalog_json["forwarded_message"]["attachments"].first["size"],
            "catalog JSON inner zero size"
check_equal "INBOX", catalog_json["forwarded_message"]["identity"]["mailbox"],
            "catalog JSON records real mailbox"

# ---------------------------------------------------------------------------
# Load-path aliases
# ---------------------------------------------------------------------------
shim = File.join(lib_dir, "partial_archive.rb")
check File.file?(shim), "lib/partial_archive.rb require shim exists"
check_equal PA, PartialArchive, "top-level PartialArchive alias"
check_equal PA::PartAssembly, Net::IMAP::PartialFetchAssembler, "Net::IMAP::PartialFetchAssembler alias"
check_equal PA::PartAssembly, Net::IMAP::PartialRangeAssembler, "Net::IMAP::PartialRangeAssembler alias"
check_equal PA::Archiver, Net::IMAP::QuoteArchive, "Net::IMAP::QuoteArchive alias"
check_equal PA::PartAssembly, Net::IMAP::PartialReassembler, "Net::IMAP::PartialReassembler alias"

# Hash identities are accepted by the reassembler and chunk constructors.
hash_part = PA::PartAssembly.new(
  mailbox: "INBOX", uid: 9, sequence: 9, section: [1], filename: "h.pdf",
  expected_size: 2,
)
hash_part.add(0, "AB")
check_equal "AB", hash_part.data, "PartAssembly accepts keyword identity fields"
hash_positional = PA::PartAssembly.new(
  { mailbox: "INBOX", uid: 9, section: [1] }, expected_size: 2,
)
hash_positional.add(0, "AB")
check_equal "AB", hash_positional.data, "PartAssembly accepts a Hash identity"
hash_chunk = PA::Chunk.new(identity: { mailbox: "INBOX", uid: 9, section: [1] },
                           offset: 0, data: "AB")
check_equal [1], hash_chunk.identity.section, "Chunk accepts a Hash identity"

# ---------------------------------------------------------------------------
summary = "SELF-CHECK #{($failures.empty? ? "PASSED" : "FAILED")}: #{$checks} checks, #{$failures.size} failures"
puts summary
if $failures.any?
  $failures.each { |message| puts " - #{message}" }
  exit 1
end
exit 0
