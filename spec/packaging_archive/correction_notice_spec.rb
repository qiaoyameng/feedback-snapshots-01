# frozen_string_literal: true

require 'packaging_archive'
require 'tempfile'

RSpec.describe PackagingArchive::CorrectionNotice do
  let(:catalog) { PackagingArchive::Ingestion.new.load_catalog('spec/fixtures/packaging_catalog.csv') }
  let(:ingestion) { PackagingArchive::Ingestion.new }

  let(:v3) do
    PackagingArchive::CatalogEdition.new(
      edition: 'v3', effective_on: '2026-09-01',
      packagings: [{ site: 'A', spec: 'widget',
                     packaging: PackagingArchive::Packaging.new(spec: 'widget', unit: :case, size: 8) }]
    )
  end

  it 'notifies only the product, source batch and physical lines that truly change' do
    catalog.register_edition(v3)
    reception, = ingestion.receive_all('spec/fixtures/packaging_reception_correction.csv')

    notice = described_class.new(catalog).analyze(v3, reception)
    expect(notice.edition).to eq 'v3'
    expect(notice.affected_products).to contain_exactly(['A', 'widget'])
    expect(notice.affected_lines.map { |line| line.record.record_id }).to contain_exactly('n001', 'n002', 'n003')
    expect(notice.affected_sources.size).to eq 1
    expect(notice.affected_sources.keys.first).to end_with('packaging_reception_correction.csv')
    expect(notice.affected_sources.values.first).to eq [2, 3, 4]
    changed = notice.affected_lines.find { |line| line.record.record_id == 'n001' }
    expect(changed.from_packaging.size).to eq 6
    expect(changed.to_packaging.size).to eq 8
  end

  it 'leaves rows dated before the correction on the prior packaging' do
    catalog.register_edition(v3)
    reception, = ingestion.receive_all('spec/fixtures/packaging_reception_correction.csv')

    notice = described_class.new(catalog).analyze(v3, reception)
    expect(notice.affected_lines.map { |line| line.record.record_id }).not_to include('n006')
  end

  it 'preserves signed old tables instead of re-packaging them' do
    catalog.register_edition(v3)
    reception, = ingestion.receive_all('spec/fixtures/packaging_reception_correction.csv')

    notice = described_class.new(catalog).analyze(v3, reception)
    expect(notice.preserved_records.map(&:record_id)).to contain_exactly('n005')
    preserved = reception.by_id['n005']
    _, packaging, = catalog.resolve(site: 'A', spec: 'widget',
                                    on: preserved.business_date, edition_id: preserved.signed_edition)
    expect(packaging.size).to eq 12
  end

  it 'lets another site keep shipping independently' do
    catalog.register_edition(v3)
    correction_reception, = ingestion.receive_all('spec/fixtures/packaging_reception_correction.csv')
    old_reception, = ingestion.receive_all('spec/fixtures/packaging_reception_old.csv')

    notice = described_class.new(catalog).analyze(v3, [correction_reception, old_reception])
    expect(notice.affected_products.map(&:first).uniq).to contain_exactly('A')
    expect(notice.unaffected_sites).to include('B', 'C')
  end

  it 'keeps same-batch specs whose packaging did not change open for review' do
    unchanged = PackagingArchive::CatalogEdition.new(
      edition: 'v4', effective_on: '2026-09-01',
      packagings: [
        { site: 'A', spec: 'widget',
          packaging: PackagingArchive::Packaging.new(spec: 'widget', unit: :case, size: 8) },
        { site: 'A', spec: 'gadget',
          packaging: PackagingArchive::Packaging.new(spec: 'gadget', unit: :piece) },
      ]
    )
    catalog.register_edition(unchanged)
    reception = PackagingArchive::Reception.new('manual.csv')
    reception.add(PackagingArchive::ReceptionRecord.new(
      record_id: 'g1', site: 'A', spec: 'gadget', quantity: 5, unit: :piece,
      business_date: '2026-09-02',
      source: PackagingArchive::Source.new(origin: 'manual.csv', line: 2)
    ))

    notice = described_class.new(catalog).analyze(unchanged, reception)
    expect(notice.affected_lines).to be_empty
    expect(notice.review_records.map(&:record_id)).to contain_exactly('g1')
  end
end

RSpec.describe 'bounded streaming footprint' do
  it 'keeps chunk resident size constant as the file grows' do
    file = Tempfile.new(['long_reception', '.csv'])
    file.write("record_id,site,spec,quantity,unit,business_date,signed_edition\n")
    2000.times { |index| file.write("r#{index},A,widget,24,piece,2026-06-02,\n") }
    file.close

    ingestion = PackagingArchive::Ingestion.new(chunk_size: 100)
    observed_sizes = []
    total = 0
    ingestion.receive(file.path) do |reception, _index|
      observed_sizes << reception.records.size
      total += reception.records.size
    end

    expect(total).to eq 2000
    expect(observed_sizes.uniq).to contain_exactly(100)
    expect(observed_sizes.size).to eq 20
  end
end
