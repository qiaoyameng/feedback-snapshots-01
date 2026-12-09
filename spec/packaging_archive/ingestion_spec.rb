# frozen_string_literal: true

require 'packaging_archive'

[true, false].each do |acceleration|
  RSpec.describe "PackagingArchive ingestion (acceleration=#{acceleration})" do
    let(:ingestion) { PackagingArchive::Ingestion.new(chunk_size: 2, acceleration: acceleration) }

    it 'loads each catalog edition with physical-line provenance' do
      catalog = ingestion.load_catalog('spec/fixtures/packaging_catalog.csv')
      expect(catalog.editions.keys).to contain_exactly('v1', 'v2')
      entry = catalog['v1'].entry_for('A', 'widget')
      expect(entry[:packaging].size).to eq 12
      expect(entry[:source].line).to eq 2
      expect(entry[:source].edition).to eq 'v1'
    end

    it 'streams receptions in bounded chunks instead of materializing the file' do
      chunk_sizes = []
      seen = []
      quarantine = ingestion.receive('spec/fixtures/packaging_reception_old.csv') do |reception, _index|
        chunk_sizes << reception.records.size
        seen.concat(reception.records)
      end
      expect(seen.size).to eq 6
      expect(chunk_sizes).to eq [2, 2, 2]
      expect(quarantine).to be_empty
    end

    it 'keeps the raw physical line on every accepted record' do
      reception, = ingestion.receive_all('spec/fixtures/packaging_reception_old.csv')
      first = reception.by_id['r001']
      expect(first.source.line).to eq 2
      expect(first.source.origin).to end_with('packaging_reception_old.csv')
    end

    it 'quarantines an unparseable row without losing the good rows' do
      reception, quarantine = ingestion.receive_all('spec/fixtures/packaging_reception_quarantine.csv')
      expect(reception.records.map(&:record_id)).to contain_exactly('r201', 'r203')
      expect(quarantine.count).to eq 1
      expect(quarantine.entries.first[:csv_line_number]).to eq 4
    end
  end
end

RSpec.describe PackagingArchive::PackagingUsage do
  let(:catalog) { PackagingArchive::Ingestion.new.load_catalog('spec/fixtures/packaging_catalog.csv') }
  let(:ingestion) { PackagingArchive::Ingestion.new }

  it 'picks the packaging the same spec name is most often observed with' do
    reception, = ingestion.receive_all('spec/fixtures/packaging_reception_old.csv')
    usage = described_class.new
    usage.observe(reception)
    expect(usage.preferred('A', 'widget')).to eq :piece
    expect(usage.counts_for('A', 'widget')).to include(:case => 1, :piece => 2)
  end

  it 'returns nil for a spec that has never been observed' do
    expect(described_class.new.preferred('A', 'unknown')).to be_nil
  end
end
