# frozen_string_literal: true

require 'packaging_archive'

RSpec.describe PackagingArchive::Catalog do
  let(:catalog) { PackagingArchive::Ingestion.new.load_catalog('spec/fixtures/packaging_catalog.csv') }

  it 'keeps site-specific pack sizes for the same printed spec' do
    v1 = catalog['v1']
    expect(v1.packaging(site: 'A', spec: 'widget').size).to eq 12
    expect(v1.packaging(site: 'B', spec: 'widget').size).to eq 8
  end

  it 'resolves the edition in force on a business date' do
    edition, packaging, resolution = catalog.resolve(site: 'A', spec: 'widget', on: '2026-03-01')
    expect(edition.edition).to eq 'v1'
    expect(packaging.size).to eq 12
    expect(resolution).to eq :effective

    edition, packaging, resolution = catalog.resolve(site: 'A', spec: 'widget', on: '2026-06-02')
    expect(edition.edition).to eq 'v2'
    expect(packaging.size).to eq 6
    expect(resolution).to eq :effective
  end

  it 're-reads a signed old table under its original packaging after a new edition is live' do
    edition, packaging, resolution = catalog.resolve(
      site: 'A', spec: 'widget', on: '2026-06-10', edition_id: 'v1'
    )
    expect(edition.edition).to eq 'v1'
    expect(packaging.size).to eq 12
    expect(resolution).to eq :pinned
    expect(catalog['v1'].packaging(site: 'A', spec: 'widget').size).to eq 12
  end

  it 'flags a renamed spec whose unique attribution is lost without rewriting the old edition' do
    catalog.publish_correction(
      edition: 'v3', effective_on: '2026-09-01',
      packagings: [{ site: 'A', spec: 'gadget',
                     packaging: PackagingArchive::Packaging.new(spec: 'gadget', unit: :case, size: 10) }]
    )
    record_edition, packaging, resolution = catalog.resolve(
      site: 'A', spec: 'widget', on: '2026-09-02', edition_id: 'v3'
    )
    expect(record_edition.edition).to eq 'v3'
    expect(packaging).to be_nil
    expect(resolution).to eq :pending_review
    expect(catalog.ambiguous?('A', 'widget')).to be true
    expect(catalog['v1'].packaging(site: 'A', spec: 'widget').size).to eq 12
  end

  it 'scopes a correction to the product, site and keys it carries' do
    catalog.publish_correction(
      edition: 'v3', effective_on: '2026-09-01',
      packagings: [{ site: 'A', spec: 'gadget',
                     packaging: PackagingArchive::Packaging.new(spec: 'gadget', unit: :case, size: 10) }]
    )
    _, gadget, = catalog.resolve(site: 'A', spec: 'gadget', on: '2026-09-02')
    expect(gadget.size).to eq 10

    _, widget_a, = catalog.resolve(site: 'A', spec: 'widget', on: '2026-09-02')
    expect(widget_a.size).to eq 6

    _, widget_b, = catalog.resolve(site: 'B', spec: 'widget', on: '2026-09-02')
    expect(widget_b.size).to eq 8
  end

  it 'falls back to the last edition that defined a spec for late-arriving goods' do
    catalog.publish_correction(
      edition: 'v3', effective_on: '2026-09-01',
      packagings: [{ site: 'A', spec: 'gadget',
                     packaging: PackagingArchive::Packaging.new(spec: 'gadget', unit: :case, size: 10) }]
    )
    edition, packaging, resolution = catalog.resolve(site: 'B', spec: 'widget', on: '2026-09-02')
    expect(edition.edition).to eq 'v2'
    expect(packaging.size).to eq 8
    expect(resolution).to eq :legacy
  end

  it 'refuses to register the same edition twice' do
    expect { catalog.register_edition(catalog['v1']) }.to raise_error(PackagingArchive::DuplicatePackagingError)
  end
end
