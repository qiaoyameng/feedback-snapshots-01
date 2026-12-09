# frozen_string_literal: true

require 'packaging_archive'

RSpec.describe PackagingArchive do
  let(:catalog) { PackagingArchive::Ingestion.new.load_catalog('spec/fixtures/packaging_catalog.csv') }
  let(:ingestion) { PackagingArchive::Ingestion.new }
  let(:reconciler) { PackagingArchive::Reconciler.new(catalog) }

  describe 'whole case equivalence' do
    let(:pack_a) { catalog['v1'].packaging(site: 'A', spec: 'widget') }

    it 're-reads exactly divisible pieces as whole cases' do
      expect(described_class.whole_case_equivalent(24, pack_a)).to eq 2
      expect(described_class.whole_case_equivalent(48, pack_a)).to eq 4
    end

    it 'never rounds a remainder up to a whole case' do
      expect(described_class.whole_case_equivalent(25, pack_a)).to be_nil
      expect(described_class.whole_case_equivalent(23, pack_a)).to be_nil
    end
  end

  describe 'reconciling the old reception' do
    let(:result) { reconciler.reconcile(ingestion.receive_all('spec/fixtures/packaging_reception_old.csv').first) }

    it 'offers two legal formats only when the equivalence is exact' do
      line = result.find('r002')
      expect(line).to be_dual
      expect(line.pieces).to eq 24
      expect(line.representations).to include(
        { unit: :piece, quantity: 24, exact: true },
        { unit: :case, quantity: 2, exact: true, size: 12 }
      )
    end

    it 'keeps non-divisible pieces loose with their true origin' do
      line = result.find('r003')
      expect(line).to be_loose
      expect(line.pieces).to eq 25
      expect(line.representations).to contain_exactly({ unit: :piece, quantity: 25, exact: true })
      expect(line.source.origin).to end_with('packaging_reception_old.csv')
      expect(line.source.line).to eq 4
    end

    it 'translates an old case line with the site-specific case size' do
      line_a = result.find('r001')
      line_b = result.find('r004')
      expect(line_a.pieces).to eq 24
      expect(line_b.pieces).to eq 16
      expect(line_a.representations.find { |f| f[:unit] == :case }[:quantity]).to eq 2
    end

    it 'quarantines records whose site or spec has no catalog attribution' do
      line = result.find('r006')
      expect(line).to be_conflict
      expect(line.reason).to include('C')
      expect(line.source.line).to eq 7
    end

    it 'round-trips every dual line in both directions' do
      expect(result.verified?).to be true
    end
  end

  describe 'reconciling the new reception' do
    let(:result) { reconciler.reconcile(ingestion.receive_all('spec/fixtures/packaging_reception_new.csv').first) }

    it 'resolves unsigned rows against the edition in force' do
      expect(result.find('r101').edition_id).to eq 'v2'
      expect(result.find('r101').packaging.size).to eq 6
      expect(result.find('r101')).to be_dual
    end

    it 'honors the signed old edition even after the new catalog is live' do
      line = result.find('r105')
      expect(line.edition_id).to eq 'v1'
      expect(line.packaging.size).to eq 12
      expect(line).to be_dual
      expect(line.representations.find { |f| f[:unit] == :case }[:quantity]).to eq 4
    end

    it 'keeps a remainder loose under the new pack size' do
      expect(result.find('r103')).to be_loose
    end
  end

  describe 'ambiguous attribution after a catalog re-sign' do
    it 'holds the line for review without rewriting the old issuance' do
      catalog.publish_correction(
        edition: 'v3', effective_on: '2026-09-01',
        packagings: [{ site: 'A', spec: 'gadget',
                       packaging: PackagingArchive::Packaging.new(spec: 'gadget', unit: :case, size: 8) }]
      )
      source = PackagingArchive::Source.new(origin: 'ticket.csv', line: 5)
      reception = PackagingArchive::Reception.new('ticket.csv')
      reception.add(PackagingArchive::ReceptionRecord.new(
        record_id: 'x1', site: 'A', spec: 'widget', quantity: 24, unit: :piece,
        business_date: '2026-09-02', signed_edition: 'v3', source: source
      ))

      line = PackagingArchive::Reconciler.new(catalog).reconcile(reception).find('x1')
      expect(line).to be_conflict
      expect(line.reason).to eq :ambiguous_attribution
      expect(line.edition_id).to eq 'v3'
      expect(line.source.line).to eq 5
      expect(catalog['v1'].packaging(site: 'A', spec: 'widget').size).to eq 12
    end
  end
end
