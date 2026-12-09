# frozen_string_literal: true

require 'data_warehouse'

module DWHelpers
  def page(region:, revision:, page_no:, page_count:, record_count:, header:, rows: {}, clears: {})
    DataWarehouse::Page.new(
      region: region, revision: revision, page_no: page_no,
      page_count: page_count, record_count: record_count,
      header: header, rows: rows, clears: clears
    )
  end

  def manifest(*counts)
    counts.each_with_index.map { |count, index| [index + 1, count] }.to_h
  end
end

RSpec.describe DataWarehouse do
  include DWHelpers

  let(:warehouse) { described_class::Warehouse.new }

  describe 'the four ingestion outcomes' do
    let(:snapshot_page) do
      page(region: :north, revision: 1, page_no: 1, page_count: 1, record_count: 1,
           header: %i[device_id weight note],
           rows: { 'd1' => { weight: 10, note: 'ok' } })
    end

    before do
      warehouse.ingest(snapshot_page)
      warehouse.mark_complete(:north, 1, manifest(1))
    end

    it 'treats a column absent from an old header as :missing and keeps the prior fact' do
      patch = page(region: :north, revision: 2, page_no: 1, page_count: 1, record_count: 1,
                   header: %i[device_id weight],
                   rows: { 'd1' => { weight: 12 } })
      warehouse.ingest(patch)
      warehouse.mark_complete(:north, 2, manifest(1))

      expect(warehouse.outcome(:north, 2, 'd1', :note)).to eq :missing
      cell = warehouse.projection.cell('d1', :note)
      expect(cell.value).to eq 'ok'
      expect(cell.revision).to eq 1
      expect(cell.cleared?).to be false
    end

    it 'keeps the prior fact for a header column delivered with a blank cell' do
      blank = page(region: :north, revision: 2, page_no: 1, page_count: 1, record_count: 1,
                   header: %i[device_id weight note],
                   rows: { 'd1' => { weight: 12, note: nil } })
      warehouse.ingest(blank)
      warehouse.mark_complete(:north, 2, manifest(1))

      expect(warehouse.outcome(:north, 2, 'd1', :note)).to eq :missing
      expect(warehouse.projection.cell('d1', :note).value).to eq 'ok'
      expect(warehouse.projection.cell('d1', :weight).value).to eq 12
    end

    it 'stores a genuine zero as :zero rather than an empty or cleared cell' do
      zero_page = page(region: :north, revision: 3, page_no: 1, page_count: 1, record_count: 1,
                       header: %i[device_id weight note],
                       rows: { 'd1' => { weight: 0, note: 'ok' } })
      warehouse.ingest(zero_page)
      warehouse.mark_complete(:north, 3, manifest(1))

      expect(warehouse.outcome(:north, 3, 'd1', :weight)).to eq :zero
      cell = warehouse.projection.cell('d1', :weight)
      expect(cell.zero?).to be true
      expect(cell.cleared?).to be false
      expect(cell.value).to eq 0
    end

    it 'records an approved revocation as :cleared and applies it to the projection' do
      clear_page = page(region: :north, revision: 4, page_no: 1, page_count: 1, record_count: 1,
                        header: %i[device_id weight],
                        rows: { 'd1' => { weight: 12 } },
                        clears: { 'd1' => [:note] })
      warehouse.ingest(clear_page)
      warehouse.mark_complete(:north, 4, manifest(1))

      expect(warehouse.outcome(:north, 4, 'd1', :note)).to eq :cleared
      cell = warehouse.projection.cell('d1', :note)
      expect(cell.cleared?).to be true
      expect(cell.value).to be_nil
      expect(warehouse.delivery_summary(:north, 4)[:cleared_columns]).to eq 1
    end

    it 'reports :pending while the source region has not completed delivery' do
      warehouse.ingest(
        page(region: :south, revision: 1, page_no: 1, page_count: 2, record_count: 1,
             header: %i[device_id weight], rows: { 'd9' => { weight: 5 } })
      )

      expect(warehouse.status(:south, 1)).to eq :pending
      expect(warehouse.outcome(:south, 1, 'd9', :weight)).to eq :pending
      expect(warehouse.pending_regions).to include :south
      expect(warehouse.projection.device?('d9')).to be false
    end

    it 'returns :pending for an unknown delivery and :missing once issued without the device' do
      expect(warehouse.outcome(:north, 9, 'd1', :weight)).to eq :pending

      other = page(region: :east, revision: 1, page_no: 1, page_count: 1, record_count: 1,
                   header: %i[device_id weight], rows: { 'd2' => { weight: 3 } })
      warehouse.ingest(other)
      warehouse.mark_complete(:east, 1, manifest(1))

      expect(warehouse.outcome(:east, 1, 'd1', :weight)).to eq :missing
    end
  end

  describe 'paged deliveries with a separate coverage manifest' do
    it 'keeps revision, page number, record count and coverage list on the issued delivery' do
      warehouse.ingest(
        page(region: :north, revision: 1, page_no: 1, page_count: 2, record_count: 2,
             header: %i[device_id weight], rows: { 'd1' => { weight: 1 }, 'd2' => { weight: 2 } })
      )
      warehouse.ingest(
        page(region: :north, revision: 1, page_no: 2, page_count: 2, record_count: 1,
             header: %i[device_id weight], rows: { 'd3' => { weight: 3 } })
      )
      summary = warehouse.mark_complete(:north, 1, manifest(2, 1)).summary

      expect(summary).to include(
        region: :north, revision: 1, complete: true,
        pages: [1, 2], delivered_records: 3, cleared_columns: 0
      )
      expect(summary[:manifest]).to eq(1 => 2, 2 => 1)
      expect(warehouse.status(:north, 1)).to eq :complete
    end

    it 'refuses to issue when a page is still missing' do
      warehouse.ingest(
        page(region: :north, revision: 1, page_no: 1, page_count: 2, record_count: 1,
             header: %i[device_id weight], rows: { 'd1' => { weight: 1 } })
      )

      expect do
        warehouse.mark_complete(:north, 1, manifest(1, 1))
      end.to raise_error(DataWarehouse::IncompleteDelivery)
      expect(warehouse.status(:north, 1)).to eq :pending
      expect(warehouse.revisions).to be_empty
    end

    it 'refuses to issue when the manifest record count does not match the page' do
      warehouse.ingest(
        page(region: :north, revision: 1, page_no: 1, page_count: 1, record_count: 1,
             header: %i[device_id weight], rows: { 'd1' => { weight: 1 } })
      )

      expect do
        warehouse.mark_complete(:north, 1, manifest(2))
      end.to raise_error(DataWarehouse::IncompleteDelivery)
      expect(warehouse.status(:north, 1)).to eq :pending
    end

    it 'rejects rows carrying columns that are absent from the page header' do
      expect do
        page(region: :north, revision: 1, page_no: 1, page_count: 1, record_count: 1,
             header: %i[device_id weight], rows: { 'd1' => { weight: 1, note: 'x' } })
      end.to raise_error(DataWarehouse::DeliveryMismatch)
    end

    it 'counts records that only carry an explicit clear towards the manifest coverage' do
      clear_only = page(region: :north, revision: 2, page_no: 1, page_count: 1, record_count: 1,
                        header: %i[device_id weight],
                        rows: {}, clears: { 'd1' => [:note] })
      warehouse.ingest(clear_only)
      summary = warehouse.mark_complete(:north, 2, manifest(1)).summary

      expect(summary[:manifest]).to eq(1 => 1)
      expect(summary[:delivered_records]).to eq 1
      expect(summary[:cleared_columns]).to eq 1
      expect(warehouse.projection.cell('d1', :note)).to have_attributes(cleared?: true, revision: 2)
    end
  end

  describe 'a blank first page from a region directory' do
    it 'never wipes already issued regions while the delivery is incomplete' do
      warehouse.ingest(
        page(region: :north, revision: 1, page_no: 1, page_count: 1, record_count: 1,
             header: %i[device_id weight], rows: { 'd1' => { weight: 10 } })
      )
      warehouse.mark_complete(:north, 1, manifest(1))

      warehouse.ingest(
        page(region: :south, revision: 2, page_no: 1, page_count: 3, record_count: 0,
             header: %i[device_id weight], rows: {})
      )

      expect(warehouse.status(:south, 2)).to eq :pending
      projection = warehouse.projection
      expect(projection.device_ids(:north)).to eq ['d1']
      expect(projection.cell('d1', :weight).value).to eq 10
      expect { warehouse.revision(2) }.to raise_error(DataWarehouse::UnknownRevision)
    end

    it 'projects the region normally once the remaining pages and manifest arrive' do
      warehouse.ingest(
        page(region: :south, revision: 1, page_no: 1, page_count: 2, record_count: 0,
             header: %i[device_id weight], rows: {})
      )
      warehouse.ingest(
        page(region: :south, revision: 1, page_no: 2, page_count: 2, record_count: 1,
             header: %i[device_id weight], rows: { 'd2' => { weight: 4 } })
      )
      warehouse.mark_complete(:south, 1, manifest(0, 1))

      expect(warehouse.projection.device_ids(:south)).to eq ['d2']
      expect(warehouse.projection.cell('d2', :weight).value).to eq 4
    end
  end

  describe 'corrections arriving out of revision order' do
    it 'merges by source revision so a high revision with an old header cannot erase signed lower revisions' do
      high = page(region: :north, revision: 3, page_no: 1, page_count: 1, record_count: 1,
                  header: %i[device_id weight],
                  rows: { 'd1' => { weight: 30 } })
      warehouse.ingest(high)
      warehouse.mark_complete(:north, 3, manifest(1))

      first = page(region: :north, revision: 1, page_no: 1, page_count: 1, record_count: 1,
                   header: %i[device_id weight note],
                   rows: { 'd1' => { weight: 10, note: 'signed' } })
      warehouse.ingest(first)
      warehouse.mark_complete(:north, 1, manifest(1))

      second = page(region: :north, revision: 2, page_no: 1, page_count: 1, record_count: 1,
                    header: %i[device_id weight],
                    rows: { 'd1' => { weight: 20 } })
      warehouse.ingest(second)
      warehouse.mark_complete(:north, 2, manifest(1))

      expect(warehouse.revisions).to eq [1, 2, 3]

      rev2 = warehouse.revision(2)
      expect(rev2.cell('d1', :weight).value).to eq 20
      expect(rev2.cell('d1', :weight).revision).to eq 2
      expect(rev2.cell('d1', :note).value).to eq 'signed'
      expect(rev2.cell('d1', :note).revision).to eq 1

      final = warehouse.projection
      expect(final.revision).to eq 3
      expect(final.cell('d1', :weight).value).to eq 30
      expect(final.cell('d1', :weight).revision).to eq 3
      expect(final.cell('d1', :note).value).to eq 'signed'
      expect(final.cell('d1', :note).revision).to eq 1
    end
  end

  describe 'a device moving region with a zero weight and a revoked note' do
    before do
      warehouse.ingest(
        page(region: :north, revision: 1, page_no: 1, page_count: 1, record_count: 1,
             header: %i[device_id weight note],
             rows: { 'd1' => { weight: 10, note: 'movable' } })
      )
      warehouse.mark_complete(:north, 1, manifest(1))

      warehouse.ingest(
        page(region: :south, revision: 2, page_no: 1, page_count: 1, record_count: 1,
             header: %i[device_id weight],
             rows: { 'd1' => { weight: 0 } },
             clears: { 'd1' => [:note] })
      )
      warehouse.mark_complete(:south, 2, manifest(1))
    end

    it 'moves the device and keeps both region subtotals queryable in the same revision' do
      rev2 = warehouse.revision(2)

      expect(rev2.region_of('d1')).to eq :south
      expect(rev2.device_ids(:north)).to be_empty
      expect(rev2.device_ids(:south)).to eq ['d1']
      expect(rev2.subtotal(:north, :weight)).to eq 0
      expect(rev2.subtotal(:south, :weight)).to eq 0
    end

    it 'keeps the genuine zero and the explicit clear distinct' do
      rev2 = warehouse.revision(2)

      expect(rev2.cell('d1', :weight).zero?).to be true
      expect(rev2.cell('d1', :weight).cleared?).to be false
      expect(rev2.cell('d1', :note).cleared?).to be true
      expect(warehouse.outcome(:south, 2, 'd1', :weight)).to eq :zero
      expect(warehouse.outcome(:south, 2, 'd1', :note)).to eq :cleared
    end

    it 'still serves the complete archive of the old region from the historical revision' do
      rev1 = warehouse.revision(1)

      expect(rev1.region_of('d1')).to eq :north
      expect(rev1.device_ids(:north)).to eq ['d1']
      expect(rev1.subtotal(:north, :weight)).to eq 10
      archived = rev1.cell('d1', :note)
      expect(archived.value).to eq 'movable'
      expect(archived.revision).to eq 1
      expect(archived.page_no).to eq 1
      expect(archived.region).to eq :north
    end
  end

  describe 'unfinished submissions, reopened processes and resends' do
    let(:partial) do
      page(region: :north, revision: 1, page_no: 1, page_count: 2, record_count: 1,
           header: %i[device_id weight], rows: { 'd1' => { weight: 1 } })
    end

    it 'never exposes a half delivery as a finished projection' do
      warehouse.ingest(partial)

      expect(warehouse.projection.device?('d1')).to be false
      expect(warehouse.revisions).to be_empty
    end

    it 'accepts an identical resend of the same page idempotently' do
      warehouse.ingest(partial)
      expect { warehouse.ingest(partial) }.not_to raise_error
      expect(warehouse.delivery_summary(:north, 1)[:pages]).to eq [1]
    end

    it 'rejects a conflicting resend of the same page number' do
      warehouse.ingest(partial)
      changed = page(region: :north, revision: 1, page_no: 1, page_count: 2, record_count: 1,
                     header: %i[device_id weight], rows: { 'd1' => { weight: 2 } })

      expect { warehouse.ingest(changed) }.to raise_error(DataWarehouse::DeliveryConflict)
    end

    it 'allows a reopened process to discard the pending inbox and resubmit cleanly' do
      warehouse.ingest(partial)
      fresh = warehouse.reopen(:north, 1)
      expect(fresh.complete?).to be false
      expect(warehouse.status(:north, 1)).to eq :pending

      warehouse.ingest(
        page(region: :north, revision: 1, page_no: 1, page_count: 1, record_count: 1,
             header: %i[device_id weight], rows: { 'd1' => { weight: 7 } })
      )
      warehouse.mark_complete(:north, 1, manifest(1))

      expect(warehouse.projection.cell('d1', :weight).value).to eq 7
    end

    it 'keeps issued deliveries immutable' do
      warehouse.ingest(
        page(region: :north, revision: 1, page_no: 1, page_count: 1, record_count: 1,
             header: %i[device_id weight], rows: { 'd1' => { weight: 1 } })
      )
      warehouse.mark_complete(:north, 1, manifest(1))

      expect { warehouse.reopen(:north, 1) }.to raise_error(DataWarehouse::DeliveryConflict)
    end
  end

  describe 'historical revision snapshots' do
    before do
      warehouse.ingest(
        page(region: :north, revision: 1, page_no: 1, page_count: 1, record_count: 2,
             header: %i[device_id weight note],
             rows: { 'd1' => { weight: 10, note: 'a' }, 'd2' => { weight: 5, note: 'b' } })
      )
      warehouse.mark_complete(:north, 1, manifest(2))

      warehouse.ingest(
        page(region: :north, revision: 2, page_no: 2, page_count: 2, record_count: 1,
             header: %i[device_id weight],
             rows: { 'd1' => { weight: 0 } })
      )
      warehouse.ingest(
        page(region: :north, revision: 2, page_no: 1, page_count: 2, record_count: 1,
             header: %i[device_id weight],
             rows: { 'd2' => { weight: 8 } },
             clears: { 'd2' => [:note] })
      )
      warehouse.mark_complete(:north, 2, manifest(1, 1))
    end

    it 'freezes each revision with its own records and the columns it actually adopted' do
      rev1 = warehouse.revision(1)
      rev2 = warehouse.revision(2)

      expect(rev1.facts_for('d1').keys).to contain_exactly(:weight, :note)
      expect(rev2.adopted_columns('d1')).to eq(weight: 2, note: 1)
      expect(rev2.adopted_columns('d2')).to eq(weight: 2, note: 2)

      expect(rev2.cell('d1', :weight).page_no).to eq 2
      expect(rev2.cell('d1', :weight).zero?).to be true
      expect(rev2.cell('d2', :note).cleared?).to be true
      expect(rev2.cell('d2', :note).page_no).to eq 1
    end

    it 'keeps earlier snapshots immutable after later revisions are issued' do
      rev1 = warehouse.revision(1)

      expect(rev1.cell('d1', :weight).value).to eq 10
      expect(rev1.subtotal(:north, :weight)).to eq 15
      expect(rev1).to be_frozen
      expect { rev1.facts_for('d1')[:weight] = nil }.to raise_error(FrozenError)
    end

    it 'raises for revisions that were never issued' do
      expect { warehouse.revision(99) }.to raise_error(DataWarehouse::UnknownRevision)
    end
  end

  describe 'an empty warehouse' do
    it 'exposes an empty projection without any revision' do
      expect(warehouse.revisions).to be_empty
      expect(warehouse.projection.device?('d1')).to be false
      expect(warehouse.projection.regions).to be_empty
      expect(warehouse.projection.subtotal(:north, :weight)).to eq 0
    end
  end
end
