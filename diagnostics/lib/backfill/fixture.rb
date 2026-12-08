# frozen_string_literal: true

require "json"
require "fileutils"
require "digest"

module Backfill
  # Deterministic fixture: 60,000 incoming items of which exactly 200 are
  # anomalous — 100 同号补发 (two items for each of 50 registration numbers,
  # only one from the newly signed original) and 100 词义撤回.
  #
  # Operational faults are injected on top:
  #   - 40 retraction regs carry a legacy transaction that was received,
  #     confirmed and then rolled back, with a vocab value identical to the
  #     re-normalized one (同值 trap). The retraction item itself crashes
  #     after the hook.
  #   - 20 retraction items crash after the hook (2 of them tear the commit
  #     record mid-append).
  #   - 10 genuine reissues crash after the store commit, losing the
  #     confirmation receipt.
  #   - 25 reissue regs let the stale copy win (processed last, latest
  #     job-log SUCCESS) — still not the signed original.
  #
  # Two workers (A/B) interleave to model the two processing processes.
  class Fixture
    NORMAL_REGS = 59_800
    REISSUE_REGS = 50
    RETRACTION_REGS = 100

    STALE_WINS = 25
    GENUINE_WINS = 15
    CONFIRMATION_LOST = 10

    TRAP_ROLLBACK = 40
    NEVER_STORED = 20
    TORN_COMMITS = 2
    DULY_RETRACTED = 40

    TOTAL_ITEMS = NORMAL_REGS + REISSUE_REGS * 2 + RETRACTION_REGS # 60_000

    VOCAB = Array.new(500) { |i| format("NORM-%03d", i) }.freeze

    EXPECTED_EFFECTIVE = NORMAL_REGS + GENUINE_WINS + DULY_RETRACTED # 59_855
    EXPECTED_PENDING = CONFIRMATION_LOST                             # 10
    EXPECTED_REPROCESS = STALE_WINS + TRAP_ROLLBACK + NEVER_STORED   # 85

    attr_reader :expected

    def self.load_materials(dir)
      JSON.parse(File.read(File.join(dir, "signed_materials.json"))).to_h do |reg, material|
        [reg, material.transform_keys(&:to_sym)]
      end
    end

    def self.load_expected(dir)
      JSON.parse(File.read(File.join(dir, "expected.json"))).to_h do |reg, scope|
        [reg, scope.to_sym]
      end
    end

    def initialize(dir)
      @dir = dir
      @expected = {}
    end

    def run
      FileUtils.rm_rf(@dir)
      FileUtils.mkdir_p(@dir)

      store = Store.open(@dir)
      processor = Processor.new
      job_log = JobLog.new(File.join(@dir, "job.log"))
      crashes = {}
      materials = {}

      pipeline = Pipeline.new(processor: processor, store: store, job_log: job_log, crashes: crashes)

      # 旧事务：实收 + 回执，随后被回滚；词表值与后来的重新规范同值。
      TRAP_ROLLBACK.times do |k|
        reg = retraction_reg(k)
        record = pipeline.validate(legacy_item(k))
        content_hash = Hashing.content_hash(record)
        tx = store.begin_tx
        store.stage(tx, record, content_hash)
        store.commit(tx)
        store.receipt(tx, reg, content_hash)
        job_log.success(stage: "confirm", reg: reg, worker: "legacy")
        store.rollback(tx, [reg])
      end

      items = []
      NORMAL_REGS.times do |i|
        reg = normal_reg(i)
        items << [normal_item(i), reg, :material, i.even? ? "A" : "B"]
        @expected[reg] = :effective
      end

      REISSUE_REGS.times do |j|
        reg = reissue_reg(j)
        stale = stale_item(j)
        genuine = genuine_item(j)
        if j < STALE_WINS
          items << [genuine, reg, :material, "A"] << [stale, reg, :stale, "B"]
          @expected[reg] = :reprocess
        elsif j < STALE_WINS + GENUINE_WINS
          items << [stale, reg, :stale, "B"] << [genuine, reg, :material, "A"]
          @expected[reg] = :effective
        else
          items << [stale, reg, :stale, "B"] << [genuine, reg, :material, "A"]
          crashes[[reg, "DOC-R#{j}"]] = :after_store
          @expected[reg] = :pending
        end
      end

      RETRACTION_REGS.times do |k|
        reg = retraction_reg(k)
        if k < TRAP_ROLLBACK
          crashes[[reg, "DOC-X#{k}"]] = :after_hook
          @expected[reg] = :reprocess
        elsif k < TRAP_ROLLBACK + NEVER_STORED
          crashes[[reg, "DOC-X#{k}"]] = k < TRAP_ROLLBACK + TORN_COMMITS ? :during_commit : :after_hook
          @expected[reg] = :reprocess
        else
          @expected[reg] = :effective
        end
        items << [retraction_item(k), reg, :material, k.even? ? "A" : "B"]
      end

      raise "fixture size drift: #{items.size}" unless items.size == TOTAL_ITEMS

      items.each do |item, reg, kind, worker|
        record = pipeline.validate(item)
        materials[reg] = material(record) if kind == :material
        begin
          pipeline.execute(record, worker: worker)
        rescue CrashError
          store.abandon!
          store = Store.open(@dir)
          pipeline = Pipeline.new(processor: processor, store: store, job_log: job_log, crashes: crashes)
        end
        store.maybe_checkpoint
      end

      store.close
      job_log.close

      File.write(File.join(@dir, "signed_materials.json"), JSON.generate(materials))
      File.write(File.join(@dir, "expected.json"), JSON.generate(@expected))
      # 批清单（不全）：只覆盖普通件登记号，诊断不得依赖它。
      File.write(File.join(@dir, "batch_manifest.json"),
                 JSON.generate((0...NORMAL_REGS).map { |i| normal_reg(i) }))
      self
    end

    def normal_reg(i) = format("R1%05d", i)
    def reissue_reg(j) = format("R2%05d", j)
    def retraction_reg(k) = format("R3%05d", k)

    private

    def normal_item(i)
      build_item(reg: normal_reg(i), sense: "sense-n#{i}", vocab: VOCAB[i % VOCAB.size],
                 retracted: false, doc_id: "DOC-N#{i}", signed_at: 100_000 + i)
    end

    def stale_item(j)
      build_item(reg: reissue_reg(j), sense: "sense-stale-#{j}", vocab: VOCAB[(j + 7) % VOCAB.size],
                 retracted: false, doc_id: "STALE-#{j}", signed_at: 50_000 + j)
    end

    def genuine_item(j)
      build_item(reg: reissue_reg(j), sense: "sense-reissued-#{j}", vocab: VOCAB[(j + 7) % VOCAB.size],
                 retracted: false, doc_id: "DOC-R#{j}", signed_at: 90_000 + j)
    end

    def retraction_item(k)
      build_item(reg: retraction_reg(k), sense: "sense-x#{k}", vocab: VOCAB[k % VOCAB.size],
                 retracted: true, doc_id: "DOC-X#{k}", signed_at: 200_000 + k)
    end

    def legacy_item(k)
      build_item(reg: retraction_reg(k), sense: "legacy-sense-#{k}", vocab: VOCAB[k % VOCAB.size],
                 retracted: false, doc_id: "LEGACY-#{k}", signed_at: 1_000 + k)
    end

    def build_item(reg:, sense:, vocab:, retracted:, doc_id:, signed_at:)
      signature = Digest::SHA256.hexdigest(["signed", doc_id, reg, sense, vocab, retracted].join(":"))
      {
        "reg" => reg, "sense" => sense, "vocab" => vocab, "retracted" => retracted,
        "origin" => {"doc_id" => doc_id, "signed_at" => signed_at.to_s, "signature" => signature}
      }
    end

    def material(record)
      {
        content_hash: Hashing.content_hash(record),
        vocab: record[:vocab],
        retracted: record[:retracted],
        doc_id: record[:origin][:doc_id],
        signed_at: record[:origin][:signed_at]
      }
    end
  end
end
