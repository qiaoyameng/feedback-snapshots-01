# frozen_string_literal: true

require 'spec_helper'
require 'tmpdir'

RSpec.describe SmarterCSV::Ledger::Archive do
  let(:ledger) { SmarterCSV::Ledger.new }
  let(:endpoint) { SmarterCSV::Ledger::Endpoint.new(:archive) }

  before do
    ledger.register_contract(id: 'C-1', version: 1, columns: [
                             { id: :zip, name: 'zip', type: :identifier },
                             { id: :amount, name: 'amount', type: :amount },
                             { id: :qty, name: 'qty', type: :quantity },
                           ])
    ledger.register_contract(id: 'C-2', version: 1, columns: [
                             { id: :ref, name: 'ref', type: :identifier },
                             { id: :total, name: 'total', type: :amount },
                           ])
    ledger.policy.grant(endpoint: :archive, contract: 'C-1', column: :amount, scale: 2)
    ledger.policy.grant(endpoint: :archive, contract: 'C-2', column: :total, scale: 2)
  end

  def publish(contract_id, rows, seq:)
    batch = ledger.receive_rows(contract_id, rows, batch_seq: seq)
    report = ledger.publish([batch], endpoints: [endpoint])
    expect(report).to be_ok
    batch
  end

  around do |example|
    Dir.mktmpdir { |dir| @dir = dir; ledger.archive = SmarterCSV::Ledger::Archive.new(dir); example.run }
  end

  it 'fetches historical batches under the grants in effect when they were published' do
    publish('C-1', [{ zip: '00123', amount: '10.25', qty: '1' }], seq: 1)

    # a wider grant arrives later, effective from batch 2
    ledger.policy.grant(endpoint: :archive, contract: 'C-1', column: :amount, scale: 8, effective_batch: 2)
    publish('C-1', [{ zip: '00456', amount: '0.005', qty: '2' }], seq: 2)

    old_manifest = ledger.archive.manifest('C-1', 1)
    new_manifest = ledger.archive.manifest('C-1', 2)
    expect(old_manifest['grants']['amount']['scale']).to eq 2
    expect(new_manifest['grants']['amount']['scale']).to eq 8

    # both remain readable, each with its true values
    expect(ledger.archive.fetch('C-1', 1).rows.first[:amount]).to eq BigDecimal('10.25')
    expect(ledger.archive.fetch('C-1', 2).rows.first[:amount]).to eq BigDecimal('0.005')
  end

  describe 'partial correction' do
    before do
      publish('C-1', [{ zip: '00123', amount: '10.25', qty: '1' }], seq: 1)
      publish('C-1', [{ zip: '00456', amount: '20.50', qty: '2' }], seq: 2)
      publish('C-2', [{ ref: 'R1', total: '99.99' }], seq: 1)
    end

    it 'rewrites only the rows the block changes and keeps untouched batches byte-identical' do
      untouched_path = File.join(@dir, 'C-1', 'batch_000001.csv')
      other_contract_path = File.join(@dir, 'C-2', 'batch_000001.csv')
      untouched_before = File.read(untouched_path)
      other_before = File.read(other_contract_path)

      stats = ledger.archive.correct('C-1', fields: [:amount]) do |row, ctx|
        { amount: row[:amount] + 1 } if ctx[:batch_seq] == 2
      end

      expect(stats[:files_scanned]).to eq 2 # only C-1's two batches were opened
      expect(stats[:files_rewritten]).to eq 1
      expect(stats[:rows_changed]).to eq 1

      expect(File.read(untouched_path)).to eq untouched_before
      expect(File.read(other_contract_path)).to eq other_before
      expect(ledger.archive.fetch('C-1', 2).rows.first[:amount]).to eq BigDecimal('21.50')
      expect(ledger.archive.fetch('C-1', 1).rows.first[:amount]).to eq BigDecimal('10.25')
    end

    it 'casts only the listed fields; other fields reach the block as raw strings' do
      seen_types = nil
      ledger.archive.correct('C-1', fields: [:amount]) do |row, _ctx|
        seen_types = [row[:amount].class, row[:qty].class, row[:zip].class]
        nil
      end
      expect(seen_types).to eq [BigDecimal, String, String]
    end

    it 'marks corrected manifests and leaves unchanged ones alone' do
      ledger.archive.correct('C-1', fields: [:amount]) do |row, ctx|
        { amount: row[:amount] } if ctx[:batch_seq] == 1 && row[:amount] == BigDecimal('10.25')
      end
      expect(ledger.archive.manifest('C-1', 1)['corrected_at']).not_to be_nil
      expect(ledger.archive.manifest('C-1', 2)['corrected_at']).to be_nil
    end

    it 'does not rewrite any file when the block changes nothing' do
      before = Dir[File.join(@dir, '**', '*.csv')].to_h { |p| [p, File.read(p)] }
      stats = ledger.archive.correct('C-1', fields: [:amount]) { |_row, _ctx| nil }
      expect(stats[:files_rewritten]).to eq 0
      before.each { |path, content| expect(File.read(path)).to eq content }
    end

    it 'stays within the 128 MiB extra peak headroom while correcting a large archive' do
      require 'objspace'
      rows = Array.new(20_000) { |i| { zip: format('%05d', i), amount: format('%d.%02d', i, i % 100), qty: i.to_s } }
      3.times { |i| publish('C-1', rows, seq: 10 + i) }

      GC.start
      baseline = ObjectSpace.memsize_of_all
      peak = baseline
      stats = ledger.archive.correct('C-1', fields: [:amount]) do |row, ctx|
        # sample the live Ruby heap mid-stream (every 1000 rows to keep it fast)
        if (ctx[:row_number] % 1000).zero?
          current = ObjectSpace.memsize_of_all
          peak = current if current > peak
        end
        ctx[:batch_seq] == 11 ? { amount: row[:amount] + 1 } : nil
      end
      extra = peak - baseline

      expect(stats[:rows_examined]).to eq 60_002 # 3 large batches + the 2 one-row batches from the setup
      expect(extra).to be < SmarterCSV::Ledger::Archive::MEMORY_HEADROOM_BYTES
    end
  end
end
