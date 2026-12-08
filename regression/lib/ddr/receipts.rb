# frozen_string_literal: true

require_relative "canonical"
require_relative "compiler"

module DDR
  # A serialized failure receipt ("失败回执").
  #
  # level:
  #   :sealed        - captured with full rule evidence (resolved spec + fp)
  #   :bare_map      - only the rendered error map + original input survive
  #   :messages_only - only flat message texts survive (no paths, no input)
  Receipt = Struct.new(
    :id, :entry_key, :profile, :level,
    :errors_map, :texts, :paths, :input, :evidence,
    keyword_init: true
  ) do
    def bare
      return self unless level == :sealed

      Receipt.new(
        id: id,
        entry_key: entry_key,
        profile: profile,
        level: :bare_map,
        errors_map: errors_map,
        texts: texts,
        paths: paths,
        input: input,
        evidence: nil
      )
    end

    def messages_only
      Receipt.new(
        id: id,
        entry_key: entry_key,
        profile: profile,
        level: :messages_only,
        errors_map: nil,
        texts: texts,
        paths: nil,
        input: nil,
        evidence: nil
      )
    end
  end

  # Real rule evidence attached to a historical receipt: the exact resolved
  # dictionary spec and its content fingerprint.  This is what makes a
  # receipt restorable when the producing entry has since been replaced.
  Evidence = Struct.new(:fingerprint, :resolved_spec, :dry_schema_version, :note, keyword_init: true)

  # A candidate actual Processor that a bare receipt can be replayed against.
  Candidate = Struct.new(:id, :processor, :spec_fingerprint, keyword_init: true)

  # Replays receipts against real Processors and classifies restorability.
  class Reconstructor
    def initialize(compiler = Compiler.new)
      @compiler = compiler
    end

    # Sealed receipts: rebuild the processor from the evidence spec and replay.
    def verify_evidence(receipt)
      return { status: :no_evidence } unless receipt.evidence

      processor = @compiler.processor_for_resolved(receipt.evidence.resolved_spec)
      result = processor.call(receipt.input)
      reproduced = Canonical.receipt_errors(result)

      if Canonical.json(reproduced) == Canonical.json(receipt.errors_map)
        { status: :verified, fingerprint: receipt.evidence.fingerprint }
      else
        { status: :evidence_mismatch, reproduced: reproduced }
      end
    rescue StandardError => error
      { status: :evidence_error, error: "#{error.class}: #{error.message}" }
    end

    # Bare map receipt + original input: replay every candidate and report how
    # many distinct actual Processors reproduce the identical receipt.
    def reconstruct_map(receipt, candidates)
      if receipt.input.nil? || receipt.errors_map.nil?
        return { status: :insufficient_evidence, matches: [] }
      end

      matches = candidates.each_with_object([]) do |candidate, acc|
        result = candidate.processor.call(receipt.input)
        if Canonical.json(Canonical.receipt_errors(result)) == Canonical.json(receipt.errors_map)
          acc << candidate.id
        end
      end

      status =
        case matches.size
        when 0 then :unresolved
        when 1 then :unique
        else :ambiguous
        end

      { status: status, matches: matches }
    end

    # Message-only receipts cannot be replayed (no input/paths); we can still
    # count how many live candidates are capable of emitting the same text
    # when given the archived source input (supplied separately by the lab).
    def message_text_holders(text, input, candidates)
      candidates.each_with_object([]) do |candidate, acc|
        result = candidate.processor.call(input)
        acc << candidate.id if result.errors.map(&:text).include?(text)
      end
    end
  end

  # Checks whether a receipt path still points at the same item in the
  # original payload after a filtering branch reindexed the array.
  module ReceiptAlignment
    module_function

    # For every error path whose final segment is an array index, compare the
    # value reachable in the original input with the value in the processed
    # output, and (optionally) translate the pruned index through keep_map.
    def inspect(receipt, original_input, processed_output, keep_map = nil)
      rows = Array(receipt.paths).map do |path|
        segments = path.map { |segment| segment.is_a?(String) ? segment.to_sym : segment }
        index = segments.last
        next unless index.is_a?(Integer) && segments.length >= 2

        original_value = original_input.dig(*segments)
        output_value = processed_output.dig(*segments)

        original_segments = segments.dup
        if keep_map && index.is_a?(Integer) && keep_map.is_a?(Array)
          original_index = keep_map[index]
          original_segments[-1] = original_index if original_index
        end
        original_path = original_segments

        {
          receipt_path: path,
          receipt_index: index,
          value_at_receipt_path_in_original: original_value,
          value_at_receipt_path_in_output: output_value,
          reindexed_original_path: original_path,
          shifted: keep_map ? original_path != path : false
        }
      end
      rows.compact
    end
  end
end
