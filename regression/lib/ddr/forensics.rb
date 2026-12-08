# frozen_string_literal: true

require_relative "receipts"
require_relative "world"

module DDR
  # Builds the historical receipt archive used by the regression.  Every receipt
  # is captured from a real Dry::Schema Processor; some are sealed with their
  # rule evidence, others are exported as bare receipts (the incident archive
  # where the producing rule evidence was lost).  The audit then replays the
  # bare receipts against the live candidate Processors (the two headline
  # branches under both inheritance orders plus the remaining dictionary
  # processors) and reports exactly which historical receipts cannot be
  # restored without real rule evidence.
  module ForensicLab
    module_function

    def build(compiler: Compiler.new)
      alpha_resolved = {
        keys: [
          { name: :order_no, presence: :required, type: :string, filled: true },
          { name: :items, presence: :required, array: true, member: :integer }
        ],
        filters: []
      }
      beta_resolved = {
        keys: [
          { name: :order_no, presence: :required, type: :string, filled: true },
          { name: :items, presence: :required, array: true, member: :integer, predicates: { gt: 0 } }
        ],
        filters: [{ name: :items, strategy: :prune_numeric }]
      }
      legacy_max_resolved = {
        keys: [
          { name: :order_no, presence: :required, type: :string, filled: true },
          { name: :items, presence: :required, array: true, predicates: { max_size: 2 } }
        ],
        filters: []
      }
      multi_filled_resolved = {
        keys: [
          { name: :order_no, presence: :required, type: :string, filled: true },
          {
            name: :customer, presence: :required,
            nested: [{ name: :name, presence: :required, type: :string, filled: true }]
          }
        ],
        filters: []
      }

      # History oracles: processors that produced sealed receipts.  The legacy
      # max-size rule has since been evicted from every live entry pool.
      oracle_processors = {
        alpha: compiler.processor_for_resolved(alpha_resolved),
        beta: compiler.processor_for_resolved(beta_resolved),
        legacy_max: compiler.processor_for_resolved(legacy_max_resolved),
        multi_filled: compiler.processor_for_resolved(multi_filled_resolved)
      }

      # Live candidate pool: the actual retained headline entries under both
      # adjustable inheritance orders.
      world_default = World.new(order_profile: :override_last)
      world_reversed = World.new(order_profile: :parent_last)

      candidates = [
        Candidate.new(
          id: "world:invoice_items:typed_array@override_last",
          processor: world_default.current(Headline::PROFILE_ALPHA).processor,
          spec_fingerprint: world_default.current(Headline::PROFILE_ALPHA).spec_fingerprint
        ),
        Candidate.new(
          id: "world:invoice_items:pruned_array@override_last",
          processor: world_default.current(Headline::PROFILE_BETA).processor,
          spec_fingerprint: world_default.current(Headline::PROFILE_BETA).spec_fingerprint
        ),
        Candidate.new(
          id: "world:invoice_items:typed_array@parent_last",
          processor: world_reversed.current(Headline::PROFILE_ALPHA).processor,
          spec_fingerprint: world_reversed.current(Headline::PROFILE_ALPHA).spec_fingerprint
        ),
        Candidate.new(
          id: "world:invoice_items:pruned_array@parent_last",
          processor: world_reversed.current(Headline::PROFILE_BETA).processor,
          spec_fingerprint: world_reversed.current(Headline::PROFILE_BETA).spec_fingerprint
        ),
        Candidate.new(
          id: "lab:onboarding:multi_filled",
          processor: oracle_processors[:multi_filled],
          spec_fingerprint: Canonical.fingerprint(multi_filled_resolved)
        )
      ]

      receipts = []
      rows = []
      reconstructor = Reconstructor.new(compiler)

      capture_sealed = lambda do |id, entry_key, profile, processor, input, resolved_spec, note|
        result = processor.call(input)
        evidence = Evidence.new(
          fingerprint: Canonical.fingerprint(resolved_spec),
          resolved_spec: resolved_spec,
          dry_schema_version: Dry::Schema::VERSION,
          note: note
        )
        Receipt.new(
          id: id, entry_key: entry_key, profile: profile, level: :sealed,
          errors_map: Canonical.receipt_errors(result),
          texts: Canonical.receipt_texts(result),
          paths: Canonical.receipt_paths(result),
          input: input, evidence: evidence
        )
      end

      # --- Sealed receipts with full rule evidence -----------------------
      r01 = capture_sealed.call("FR-01", Headline::ENTRY_KEY, Headline::PROFILE_ALPHA,
                                oracle_processors[:alpha], Headline::ALPHA_TYPE_INPUT,
                                alpha_resolved, "alpha integer type branch v1")
      receipts << r01
      verify01 = reconstructor.verify_evidence(r01)
      rows << row(r01, :evidence_verified, verify01[:status], [], "sealed alpha type receipt")

      r02 = capture_sealed.call("FR-02", Headline::ENTRY_KEY, Headline::PROFILE_BETA,
                                oracle_processors[:beta], Headline::BETA_SHIFT_INPUT,
                                beta_resolved, "beta pruned gt0 branch v1")
      receipts << r02
      verify02 = reconstructor.verify_evidence(r02)
      alignment02 = ReceiptAlignment.inspect(
        r02, Headline::BETA_SHIFT_INPUT,
        oracle_processors[:beta].call(Headline::BETA_SHIFT_INPUT).to_h,
        Headline::BETA_SHIFT_KEEP_MAP
      )
      rows << row(r02, :evidence_verified, verify02[:status], [],
                  "sealed beta shifted receipt", alignment: alignment02)

      r03 = capture_sealed.call("FR-03", "legacy_invoice", :legacy_max,
                               oracle_processors[:legacy_max],
                               { order_no: "OLD-1", items: %w[a b c] },
                               legacy_max_resolved, "evicted legacy max_size rule revision")
      receipts << r03
      verify03 = reconstructor.verify_evidence(r03)
      rows << row(r03, :evidence_verified, verify03[:status], [],
                  "sealed legacy max-size receipt (producer absent from live pool)")

      # --- Bare receipts exported without rule evidence -------------------
      r04 = r01.bare
      r04.id = "FR-04"
      receipts << r04
      recon04 = reconstructor.reconstruct_map(r04, candidates)
      rows << row(r04, :behavioral_reconstruction, recon04[:status], recon04[:matches],
                  "bare alpha type receipt replayed against live candidates")

      r05 = r02.bare
      r05.id = "FR-05"
      receipts << r05
      recon05 = reconstructor.reconstruct_map(r05, candidates)
      alignment05 = ReceiptAlignment.inspect(
        r05, Headline::BETA_SHIFT_INPUT,
        oracle_processors[:beta].call(Headline::BETA_SHIFT_INPUT).to_h,
        Headline::BETA_SHIFT_KEEP_MAP
      )
      rows << row(r05, :behavioral_reconstruction_with_alignment, recon05[:status], recon05[:matches],
                  "bare beta shift receipt; path index is rebased by the prune filter",
                  alignment: alignment05)

      r06 = r03.bare
      r06.id = "FR-06"
      receipts << r06
      recon06 = reconstructor.reconstruct_map(r06, candidates)
      rows << row(r06, :behavioral_reconstruction, recon06[:status], recon06[:matches],
                  "bare legacy max-size receipt; producing rule was evicted from the process")

      # Generic missing-required receipt produced by the shared order_no/items
      # shape under every inheritance resolution.
      r07_result = world_default.current(Headline::PROFILE_ALPHA).call({})
      r07 = Receipt.new(
        id: "FR-07", entry_key: Headline::ENTRY_KEY, profile: :order_ambiguous, level: :bare_map,
        errors_map: Canonical.receipt_errors(r07_result),
        texts: Canonical.receipt_texts(r07_result),
        paths: Canonical.receipt_paths(r07_result),
        input: {}, evidence: nil
      )
      receipts << r07
      recon07 = reconstructor.reconstruct_map(r07, candidates)
      rows << row(r07, :behavioral_reconstruction, recon07[:status], recon07[:matches],
                  "bare missing-required receipt shared by multiple inheritance resolutions")

      # Messages-only archive: no paths and no original input survived.
      r08_source = oracle_processors[:multi_filled].call({})
      r08_text = r08_source.errors.map(&:text).first || "is missing"
      r08 = Receipt.new(
        id: "FR-08", entry_key: :onboarding, profile: :multi_filled, level: :messages_only,
        errors_map: nil,
        texts: Canonical.receipt_texts(r08_source),
        paths: nil, input: nil, evidence: nil
      )
      receipts << r08
      holders = reconstructor.message_text_holders(r08_text, {}, candidates)
      rows << row(r08, :message_only_archive, :insufficient_evidence, holders,
                  "messages-only receipt has no paths/input; the rendered text '#{r08_text}' " \
                  "is also emitted by #{holders.size} live candidates")

      {
        receipts: receipts,
        rows: rows,
        oracle_processors: oracle_processors,
        candidates: candidates,
        worlds: { default: world_default, reversed: world_reversed }
      }
    end

    def row(receipt, kind, status, matches, note, alignment: nil)
      {
        id: receipt.id,
        kind: kind,
        status: status,
        matches: matches,
        note: note,
        receipt_texts: receipt.texts,
        receipt_paths: receipt.paths,
        alignment: alignment
      }
    end
  end
end
