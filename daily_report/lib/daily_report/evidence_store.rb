module DailyReport
  class EvidenceStore
    include Support

    MANIFEST_NAME = "evidence_manifest.json"

    def initialize(output_root)
      @output_root = output_root
      @root = File.join(output_root, "evidence")
      @request_dir = File.join(@root, "requests")
      @receipt_dir = File.join(@root, "receipts")
      FileUtils.mkdir_p(@request_dir)
      FileUtils.mkdir_p(@receipt_dir)
      @entries = []
      @hashes = {}
    end

    attr_reader :entries, :hashes

    def ingest_request(item)
      request = item["raw_request"]
      envelope = {
        "evidence_kind" => "original_request",
        "evidence_id" => request["request_id"],
        "source_item_id" => item["item_id"],
        "captured_at" => request["submitted_at"],
        "preservation_note" => "首次未区分同名「东站」时的原始请求，原样留存，不随更名改写。",
        "payload" => request
      }
      write_evidence(File.join(@request_dir, "#{request['request_id']}.json"), envelope,
                     kind: "original_request", evidence_id: request["request_id"],
                     source_id: item["item_id"])
    end

    def ingest_receipt(receipt)
      envelope = {
        "evidence_kind" => "formal_receipt",
        "evidence_id" => receipt["receipt_id"],
        "captured_at" => receipt["issued_at"],
        "preservation_note" => "带地理标识的正式回执原件证据，用于区分甲、乙同名门店。",
        "payload" => receipt
      }
      write_evidence(File.join(@receipt_dir, "#{receipt['receipt_id']}.json"), envelope,
                     kind: "formal_receipt", evidence_id: receipt["receipt_id"],
                     source_id: receipt["receipt_number"])
    end

    def manifest_path
      File.join(@root, MANIFEST_NAME)
    end

    def write_manifest(generated_at)
      manifest = {
        "schema" => "gsb.daily_report.evidence_manifest/v1",
        "generated_at" => generated_at,
        "evidence_root" => "output/evidence",
        "file_count" => @entries.size,
        "files" => @entries.sort_by { |entry| entry["path"] }
      }
      write_json(manifest_path, manifest)
      manifest
    end

    def verify_manifest!
      manifest = load_json(manifest_path)
      failures = []
      manifest["files"].each do |entry|
        absolute = File.join(@output_root, entry["path"])
        unless File.file?(absolute)
          failures << "missing evidence file: #{entry['path']}"
          next
        end
        actual = sha256_file(absolute)
        if actual != entry["sha256"]
          failures << "hash mismatch: #{entry['path']} expected #{entry['sha256']} actual #{actual}"
        end
      end
      raise ScenarioError, "evidence verification failed: #{failures.join('; ')}" unless failures.empty?

      manifest["files"].each_with_object({}) do |entry, hash_map|
        hash_map[entry["evidence_id"]] = entry
      end
    end

    private

    def write_evidence(path, envelope, kind:, evidence_id:, source_id:)
      content = serialize_json(envelope)
      relative_path = "evidence/#{path.delete_prefix(@root + '/')}"
      if File.exist?(path)
        existing = File.binread(path)
        if existing != content.b
          raise EvidenceConflict, "evidence bytes changed for #{evidence_id}; append-only store refuses overwrite"
        end
      else
        File.binwrite(path, content)
      end
      hash = sha256_hex(content)
      @hashes[evidence_id] = hash
      @entries << {
        "path" => relative_path,
        "kind" => kind,
        "evidence_id" => evidence_id,
        "source_id" => source_id,
        "sha256" => hash,
        "bytes" => content.bytesize
      }
      hash
    end
  end
end
