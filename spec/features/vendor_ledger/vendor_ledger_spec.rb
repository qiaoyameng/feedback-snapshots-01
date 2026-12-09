# frozen_string_literal: true

require 'tmpdir'
require 'json'
require 'securerandom'
require 'smarter_csv/vendor_ledger'

FIXTURES = 'spec/fixtures'

# Two supplier deliveries with wide, month-per-column layouts. Duplicate printed
# headers ("March") are disambiguated only by the position-signed manifests, never
# by header name.
DUP_CSV = "#{FIXTURES}/vendor_delivery_dup_march.csv"
DUP_MANIFEST = "#{FIXTURES}/vendor_delivery_dup_march.manifest.json"
REORDERED_CSV = "#{FIXTURES}/vendor_delivery_reordered.csv"
REORDERED_MANIFEST = "#{FIXTURES}/vendor_delivery_reordered.manifest.json"
MISSING_CSV = "#{FIXTURES}/vendor_delivery_missing_col.csv"
MISSING_MANIFEST = "#{FIXTURES}/vendor_delivery_missing_col.manifest.json"
CORRECTION_CSV = "#{FIXTURES}/vendor_delivery_correction.csv"
CORRECTION_MANIFEST = "#{FIXTURES}/vendor_delivery_correction.manifest.json"
LATE_CSV = "#{FIXTURES}/vendor_delivery_late_old.csv"
LATE_MANIFEST = "#{FIXTURES}/vendor_delivery_late_old.manifest.json"
CONFLICT_CSV = "#{FIXTURES}/vendor_delivery_conflict.csv"
CONFLICT_MANIFEST = "#{FIXTURES}/vendor_delivery_conflict.manifest.json"
OTHER_CSV = "#{FIXTURES}/vendor_delivery_other_supplier.csv"
OTHER_MANIFEST = "#{FIXTURES}/vendor_delivery_other_supplier.manifest.json"

RSpec.describe SmarterCSV::VendorLedger do
  around(:each) do |example|
    Dir.mktmpdir do |dir|
      @dir = dir
      example.run
    end
  end

  def new_ledger(name = 'ledger')
    described_class.new(File.join(@dir, "#{name}.json"))
  end

  describe 'the two delivery files' do
    it 'both parse cleanly through SmarterCSV, including the multiline cell' do
      expect { SmarterCSV.process(DUP_CSV, verbose: :quiet) }.not_to raise_error
      rows = SmarterCSV.process(REORDERED_CSV, verbose: :quiet, remove_empty_values: false, convert_values_to_numeric: false)
      expect(rows.size).to eq(3)
      expect(rows.first[:handoff]).to include("Handoff batch B-2025-03B\n")
    end
  end

  describe 'position-signed duplicate headers' do
    it 'keeps the 2024 effective zero and the 2025 blank in separate columns' do
      report = new_ledger.apply_batch(DUP_CSV, DUP_MANIFEST, chunk_size: 1)
      expect(report.slice(:zero, :blank, :missing, :value)).to eq(zero: 1, blank: 1, missing: 0, value: 2)

      zero_record = new_ledger.find_record(supplier: 'Acme', contract: 'C-100', period: '2024-03', unit: 'kWh')
      expect(zero_record['raw_value']).to eq('0')
      expect(zero_record['state']).to eq('zero')
      expect(zero_record['value']).to eq(0)

      blank_history = new_ledger.history(supplier: 'Acme', contract: 'C-100', period: '2025-03', unit: 'kWh')
      expect(blank_history.map { |record| record['state'] }).to eq(['blank'])
      expect(new_ledger.find_record(supplier: 'Acme', contract: 'C-100', period: '2025-03', unit: 'kWh')).to be_nil
    end

    it 'never matches the two March columns by their duplicated name' do
      new_ledger.apply_batch(DUP_CSV, DUP_MANIFEST)
      glob_2024 = new_ledger.find_record(supplier: 'Glob', contract: 'C-200', period: '2024-03', unit: 'kWh')
      glob_2025 = new_ledger.find_record(supplier: 'Glob', contract: 'C-200', period: '2025-03', unit: 'kWh')
      expect(glob_2024['raw_value']).to eq('40')
      expect(glob_2025['raw_value']).to eq('12')
      expect(glob_2024['source']['position']).to eq(3)
      expect(glob_2025['source']['position']).to eq(4)
    end
  end

  describe 'reordered physical layout and unsigned columns' do
    it 'maps periods by physical position and skips columns that were not signed' do
      report = new_ledger('fresh').apply_batch(REORDERED_CSV, REORDERED_MANIFEST, chunk_size: 2)
      expect(report[:unsigned]).to eq(3) # the January column on each of the three rows
      expect(report[:registered]).to eq(3) # Acme/Glob 2025-03 plus Ivy 2024-03
      expect(report[:superseded]).to eq(0)

      ledger = new_ledger('sequenced')
      ledger.apply_batch(DUP_CSV, DUP_MANIFEST)
      follow_up = ledger.apply_batch(REORDERED_CSV, REORDERED_MANIFEST)
      expect(follow_up[:superseded]).to eq(1) # Glob 2025-03 replaces the value from batch A
      expect(ledger.find_record(supplier: 'Acme', contract: 'C-100', period: '2025-03', unit: 'kWh')['raw_value']).to eq('7')
      expect(ledger.find_record(supplier: 'Ivy', contract: 'C-300', period: '2024-03', unit: 'kWh')['raw_value']).to eq('5')
      # Unsigned January never produces a 2025-01 record.
      expect(ledger.find_record(supplier: 'Glob', contract: 'C-200', period: '2025-01', unit: 'kWh')).to be_nil
    end
  end

  describe 'wide receipt round-trip' do
    it 'reproduces the original column order, blanks, missing columns and per-cell provenance' do
      ledger = new_ledger
      ledger.apply_batch(DUP_CSV, DUP_MANIFEST)
      receipt = ledger.build_receipt(DUP_CSV, DUP_MANIFEST, output_dir: @dir)

      expect(File.read(receipt[:wide])).to eq(File.read(DUP_CSV))
      cells = JSON.parse(File.read(receipt[:cells]))
      acme = cells.select { |cell| cell['csv_line'] == 2 }.map { |cell| [cell['position'], cell['state'], cell['source']['position']] }
      expect(acme).to eq([[1, 'value', 1], [2, 'value', 2], [3, 'zero', 3], [4, 'blank', 4]])
    end

    it 'separates a missing trailing column from an explicitly blank cell' do
      receipt = new_ledger.build_receipt(MISSING_CSV, MISSING_MANIFEST, output_dir: @dir)
      grouped = receipt[:exceptions]
      expect(grouped['zero'].first['raw_value']).to eq('0')
      expect(grouped['blank'].first['raw_value']).to eq('')
      expect(grouped['missing'].first['raw_value']).to be_nil
      # The short Glob row keeps its original width instead of gaining a trailing comma.
      expect(File.readlines(receipt[:wide]).last).to eq("Glob,C-200,40\n")
    end
  end

  describe 'version and ownership rules' do
    let(:ledger) do
      new_ledger.tap do |instance|
        instance.apply_batch(DUP_CSV, DUP_MANIFEST)
        instance.apply_batch(REORDERED_CSV, REORDERED_MANIFEST)
      end
    end

    it 'applies a later signed correction but keeps the superseded value in history' do
      report = ledger.apply_batch(CORRECTION_CSV, CORRECTION_MANIFEST)
      expect(report.slice(:superseded, :confirmed_new)).to eq(superseded: 2, confirmed_new: 1)
      current = ledger.find_record(supplier: 'Glob', contract: 'C-200', period: '2025-03', unit: 'kWh')
      expect(current['raw_value']).to eq('18')
      history = ledger.history(supplier: 'Glob', contract: 'C-200', period: '2025-03', unit: 'kWh')
      expect(history.map { |record| [record['raw_value'], record['status']] })
        .to include(['15', 'superseded'], ['18', 'confirmed'])
    end

    it 'rejects a late-arriving older version without overwriting the confirmed value' do
      report = ledger.apply_batch(LATE_CSV, LATE_MANIFEST)
      expect(report[:late_duplicates]).to eq(1)
      current = ledger.find_record(supplier: 'Glob', contract: 'C-200', period: '2025-03', unit: 'kWh')
      expect(current['raw_value']).to eq('15')
      expect(ledger.history(supplier: 'Glob', contract: 'C-200', period: '2025-03', unit: 'kWh').map { |record| record['status'] })
        .to include('late_duplicate')
    end

    it 'flags same-version conflicting values with both sources and keeps the old confirmed value' do
      report = ledger.apply_batch(CONFLICT_CSV, CONFLICT_MANIFEST)
      expect(report[:conflicts]).to eq(1)
      dispute = ledger.conflicts.first
      expect(dispute['incoming']['source']['file']).to eq('vendor_delivery_conflict.csv')
      expect(dispute['existing']['source']['file']).to eq('vendor_delivery_reordered.csv')
      expect(dispute['kept_confirmed']['raw_value']).to eq('15')
      expect(ledger.find_record(supplier: 'Glob', contract: 'C-200', period: '2025-03', unit: 'kWh')['raw_value']).to eq('15')
    end

    it 'keeps same-named contracts of different suppliers independent' do
      ledger.apply_batch(OTHER_CSV, OTHER_MANIFEST)
      acme = ledger.find_record(supplier: 'Acme', contract: 'C-100', period: '2024-03', unit: 'kWh')
      other = ledger.find_record(supplier: 'OtherCorp', contract: 'C-100', period: '2024-03', unit: 'kWh')
      expect(acme['raw_value']).to eq('0')
      expect(other['raw_value']).to eq('22')
    end
  end

  describe 'memory release and real re-reading' do
    it 'evicts acknowledged contracts from resident memory and verifies them from disk' do
      ledger = new_ledger
      ledger.apply_batch(DUP_CSV, DUP_MANIFEST)
      ledger.apply_batch(REORDERED_CSV, REORDERED_MANIFEST)
      expect(ledger.resident_record_count).to eq(5)

      released = ledger.acknowledge('B-2025-03A')
      expect(released).to eq(2)
      evicted_key = ['Acme', 'C-100', '2024-03', 'kWh']
      expect(ledger.resident_keys).not_to include(evicted_key)
      expect(ledger.evicted_key_count).to eq(2)

      long_path = ledger.export_long_table(File.join(@dir, 'long.csv'))
      expect(ledger.totals).to eq(
        'C-100|2025-03|kWh' => 7,
        'C-200|2025-03|kWh' => 15,
        'C-300|2024-03|kWh' => 5,
      )
      expect(ledger.totals_from_artifact(long_path)).to eq(
        'C-100|2024-03|kWh' => 0,
        'C-100|2025-03|kWh' => 7,
        'C-200|2024-03|kWh' => 40,
        'C-200|2025-03|kWh' => 15,
        'C-300|2024-03|kWh' => 5,
      )
    end

    it 'does not hydrate evicted values on reopen and still blocks late old versions' do
      store_path = File.join(@dir, 'reopen.json')
      ledger = described_class.new(store_path)
      ledger.apply_batch(DUP_CSV, DUP_MANIFEST)
      ledger.acknowledge('B-2025-03A')

      reopened = described_class.reopen(store_path)
      expect(reopened.resident_record_count).to eq(0)
      expect(reopened.evicted_key_count).to eq(3)
      # Value comes from a real on-disk read, not resident memory.
      expect(reopened.find_record(supplier: 'Acme', contract: 'C-100', period: '2024-03', unit: 'kWh')['raw_value']).to eq('0')
      expect(reopened.resident_record_count).to eq(0)

      old_late = File.join(@dir, 'late.csv')
      old_manifest = File.join(@dir, 'late.json')
      File.write(old_late, "Supplier,Contract,March\nAcme,C-100,99\n")
      File.write(old_manifest, JSON.generate(
        batch_id: 'B-OLD', issued_at: '2025-03-01T00:00:00Z', file: 'late.csv',
        columns: [
          { position: 1, header: 'Supplier', kind: 'key', key_field: 'supplier' },
          { position: 2, header: 'Contract', kind: 'key', key_field: 'contract' },
          { position: 3, header: 'March', kind: 'measure', period: '2024-03', unit: 'kWh', signed: true },
        ],
      ))
      report = reopened.apply_batch(old_late, old_manifest)
      expect(report[:late_duplicates]).to eq(1)
      expect(reopened.resident_record_count).to eq(0)
      expect(reopened.find_record(supplier: 'Acme', contract: 'C-100', period: '2024-03', unit: 'kWh')['raw_value']).to eq('0')
    end

    it 'lets a newer signed correction of an evicted period re-enter memory without duplicating the long table' do
      ledger = new_ledger
      ledger.apply_batch(DUP_CSV, DUP_MANIFEST)
      ledger.acknowledge('B-2025-03A')

      correction_csv = File.join(@dir, 'corr.csv')
      correction_manifest = File.join(@dir, 'corr.json')
      File.write(correction_csv, "Supplier,Contract,March\nAcme,C-100,8\n")
      File.write(correction_manifest, JSON.generate(
        batch_id: 'B-NEW', issued_at: '2025-06-01T00:00:00Z', file: 'corr.csv',
        columns: [
          { position: 1, header: 'Supplier', kind: 'key', key_field: 'supplier' },
          { position: 2, header: 'Contract', kind: 'key', key_field: 'contract' },
          { position: 3, header: 'March', kind: 'measure', period: '2024-03', unit: 'kWh', signed: true },
        ],
      ))
      report = ledger.apply_batch(correction_csv, correction_manifest)
      expect(report[:superseded]).to eq(1)
      expect(ledger.resident_record_count).to eq(1)

      long_path = ledger.export_long_table(File.join(@dir, 'long.csv'))
      rows = SmarterCSV.process(long_path, verbose: :quiet)
      acme_rows = rows.select { |row| row[:supplier] == 'Acme' && row[:period] == '2024-03' }
      expect(acme_rows.map { |row| row[:value] }).to eq([8])
    end
  end

  describe 'chunk size comparison' do
    it 'delivers identical registered results while start/chunk counts vary by chunk size' do
      comparison = described_class::ChunkBenchmark.compare(
        DUP_CSV, DUP_MANIFEST, chunk_sizes: [1, 2, 100],
        ledger_factory: -> { described_class.new(File.join(@dir, "bench-#{SecureRandom.hex(4)}.json")) },
      )
      expect(comparison.map { |row| row[:on_start] }).to all(eq(1))
      expect(comparison.map { |row| row[:chunks_emitted] }).to eq([3, 2, 1])
      expect(comparison.map { |row| row[:rows_delivered] }).to all(eq(3))
      expect(comparison.map { |row| row[:registered] }).to all(eq(3))
      expect(comparison.map { |row| row[:corrections] }).to all(eq(0))
    end

    it 'reaches the same corrections regardless of chunk size' do
      comparison = described_class::ChunkBenchmark.compare(
        CORRECTION_CSV, CORRECTION_MANIFEST, chunk_sizes: [1, 2, 100],
        ledger_factory: lambda {
          described_class.new(File.join(@dir, "corr-#{SecureRandom.hex(4)}.json")).tap do |ledger|
            ledger.apply_batch(DUP_CSV, DUP_MANIFEST)
            ledger.apply_batch(REORDERED_CSV, REORDERED_MANIFEST)
          end
        },
      )
      # The correction file has a header plus three data rows = four parsed chunks at chunk_size 1.
      expect(comparison.map { |row| row[:chunks_emitted] }).to eq([4, 2, 1])
      expect(comparison.map { |row| row[:corrections] }).to all(eq(2))
      expect(comparison.map { |row| row[:registered] }).to all(eq(3))
      expect(comparison.map { |row| row[:conflicts] }).to all(eq(0))
    end
  end
end
