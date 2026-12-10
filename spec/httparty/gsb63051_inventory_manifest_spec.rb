# frozen_string_literal: true

require 'spec_helper'
require 'zlib'
require 'stringio'

module InventoryManifestSpecHelpers
  def gzip_bytes(data)
    io = StringIO.new
    writer = Zlib::GzipWriter.new(io)
    writer.write(data)
    writer.close
    io.string
  end

  def split_bytes(data, size)
    chunks = []
    index = 0
    while index < data.bytesize
      chunks << data.byteslice(index, size)
      index += size
    end
    chunks
  end

  def inventory_csv(rows, header = 'sku,name,quantity')
    text = +"#{header}\n".b
    rows.each do |row|
      line =
        if row.is_a?(Array)
          row.map { |cell| cell.is_a?(String) && cell.encoding == Encoding::GB18030 ? cell : cell.to_s }.join(',')
        else
          row.to_s
        end
      text << line.b
      text << "\n".b
    end
    text
  end
end

RSpec.describe HTTParty::InventoryManifest do
  include InventoryManifestSpecHelpers

  let(:utf8_csv) do
    +"sku,name,quantity\n".b.tap do |text|
      text << "SKU-1001,#{'库存清单-螺丝M3'.encode('GB18030')},120\n".b
      text << "SKU-1002,#{'库存清单-螺母M3'.encode('GB18030')},80\n".b
      text << "SKU-1003,#{'库存清单-垫片'.encode('GB18030')},\n".b
    end
  end
  let(:utf8_conflict_headers) do
    {
      'Content-Type' => 'text/csv; charset=utf-8',
      'Content-Encoding' => 'gzip',
      'X-Manifest-Id' => 'copy-encoding'
    }
  end
  let(:csv_headers) { { 'Content-Type' => 'text/csv; charset=utf-8', 'Content-Encoding' => 'gzip' } }

  describe '.call' do
    context 'when the response is healthy but the manifest has only a compliant header' do
      let(:empty_csv) { "sku,name,quantity\n".b }
      let(:receipt) { described_class.call(gzip_bytes(empty_csv), csv_headers, id: 'copy-empty') }

      it 'classifies the header-only manifest as :empty rather than a failure' do
        expect(receipt.status).to eq(:empty)
        expect(receipt).to be_empty
        expect(receipt).to be_success
        expect(receipt).not_to be_failed
        expect(receipt.rows).to eq([])
      end

      it 'records the original byte length and adopted encoding source' do
        expect(receipt.original_byte_length).to eq(empty_csv.bytesize)
        expect(receipt.wire_byte_length).to eq(gzip_bytes(empty_csv).bytesize)
        expect(receipt.encoding_source).to eq(:header)
        expect(receipt[:status]).to eq(:empty)
        expect(receipt[:original_byte_length]).to eq(empty_csv.bytesize)
      end
    end

    context 'when the charset declaration conflicts with the GB18030 body' do
      let(:receipt) { described_class.call(gzip_bytes(utf8_csv), utf8_conflict_headers) }

      it 'reports a character interpretation error but preserves recoverable rows' do
        expect(receipt.status).to eq(:encoding_error)
        expect(receipt).to be_encoding_error
        expect(receipt.encoding_conflict?).to be(true)
        expect(receipt.encoding_source).to eq(:body)
        expect(receipt.adopted_charset).to eq('GB18030')
        expect(receipt.declared_charset).to eq('utf-8')
        expect(receipt.original_byte_length).to eq(utf8_csv.bytesize)
        expect(receipt.rows.size).to eq(2)
        expect(receipt.rows.first['sku']).to eq('SKU-1001')
        expect(receipt.rows.first['name']).to eq('库存清单-螺丝M3')
      end

      it 'segregates rows whose business field is genuinely missing' do
        expect(receipt.incomplete_rows.size).to eq(1)
        issue = receipt.incomplete_rows.first
        expect(issue.missing_fields).to eq(['quantity'])
        expect(issue.data['sku']).to eq('SKU-1003')
        expect(receipt.all_rows.size).to eq(3)
        expect(receipt.errors).to include(a_hash_including(kind: :encoding))
      end

      it 'delivers the same rows when the declaration honestly names GBK' do
        honest = described_class.call(
          gzip_bytes(utf8_csv),
          'Content-Type' => 'text/csv; charset=gbk',
          'Content-Encoding' => 'gzip'
        )
        expect(honest.status).to eq(:ok)
        expect(honest.encoding_source).to eq(:header)
        expect(honest.encoding_conflict?).to be(false)
        expect(honest.rows.size).to eq(2)
        expect(honest.rows.last['name']).to eq('库存清单-螺母M3')
      end

      it 'sniffs the encoding when no charset is declared' do
        sniffed = described_class.call(gzip_bytes(utf8_csv), 'Content-Encoding' => 'gzip')
        expect(sniffed.status).to eq(:ok)
        expect(sniffed.encoding_source).to eq(:body)
        expect(sniffed.rows.first['name']).to eq('库存清单-螺丝M3')
      end
    end

    context 'when the compressed response was truncated after its first half' do
      let(:rows) do
        (1..24).map { |i| format("SKU-%04d,商品%02d,%d", i, i, i * 10) }
      end
      let(:full_csv) { inventory_csv(rows) }
      let(:truncated) { gzip_bytes(full_csv).byteslice(0, (gzip_bytes(full_csv).bytesize * 0.5).to_i) }
      let(:receipt) { described_class.call(truncated, csv_headers) }

      it 'classifies compression failure with a truncation reason' do
        expect(receipt.status).to eq(:compression_failed)
        expect(receipt).to be_compression_failed
        expect(receipt.compression_error[:reason]).to eq(:truncated)
      end

      it 'keeps the complete rows that arrived in the prefix' do
        expect(receipt.rows.size >= 3).to be(true)
        expect(receipt.rows.all? { |row| row['sku'] =~ /\ASKU-\d{4}\z/ }).to be(true)
        expect(receipt.wire_byte_length).to eq(truncated.bytesize)
      end
    end

    context 'when business fields are missing in some rows only' do
      let(:csv) do
        "sku,name,quantity\nSKU-1,正常商品,10\n,无SKU商品,5\nSKU-3,缺数量,\nSKU-4,另一个正常,7\n".b
      end
      let(:receipt) { described_class.call(csv, 'Content-Type' => 'text/csv; charset=utf-8') }

      it 'processes the remaining rows normally' do
        expect(receipt.status).to eq(:ok)
        expect(receipt.rows.map { |row| row['sku'] }).to eq(%w[SKU-1 SKU-4])
        expect(receipt.incomplete_rows.map { |issue| issue.data['sku'] }).to eq([nil, 'SKU-3'])
        expect(receipt.incomplete_rows.first.missing_fields).to include('sku')
        expect(receipt.incomplete_rows.last.missing_fields).to include('quantity')
      end

      it 'allows narrowing the required fields explicitly' do
        narrow = described_class.call(
          csv,
          'Content-Type' => 'text/csv; charset=utf-8',
          required_fields: ['quantity']
        )
        expect(narrow.rows.size).to eq(3)
        expect(narrow.rows.map { |row| row['quantity'] }).to eq(%w[10 5 7])
        expect(narrow.incomplete_rows.size).to eq(1)
        expect(narrow.incomplete_rows.first.data['sku']).to eq('SKU-3')
      end
    end
  end

  describe 'segmented arrival' do
    let(:rows) { (1..24).map { |i| format("SKU-%04d,商品%02d,%d", i, i, i * 10) } }
    let(:full_csv) { inventory_csv(rows) }
    let(:payload) { gzip_bytes(full_csv) }
    let(:headers) { csv_headers }
    let(:one_shot) { described_class.call(payload, headers) }

    it 'gives the same business result as the normal entry for every chunk size' do
      [1, 3, 7, 64].each do |chunk_size|
        stream = described_class.stream(headers)
        chunks = split_bytes(payload, chunk_size)
        prefix = chunks.first([1, chunks.size / 2].max)
        prefix.each { |chunk| stream << chunk }

        expect(stream).not_to be_settled
        expect(stream.result).to be_nil
        expect(stream).to be_receiving

        chunks.drop(prefix.size).each { |chunk| stream << chunk }
        segmented = stream.finish

        expect(segmented).to eq(one_shot)
        expect(stream.state).to eq(:complete)
        expect(stream.finish).to eq(segmented)
      end
    end

    it 'never settles a prefix that has not received the tail' do
      stream = described_class.stream(headers)
      stream << payload.byteslice(0, 40)
      expect(stream).to be_receiving
      expect(stream).not_to be_settled
      expect(stream.result).to be_nil

      stream << payload.byteslice(40..-1)
      receipt = stream.finish
      expect(receipt.status).to eq(:ok)
      expect(receipt.rows.size).to eq(24)
      expect(receipt).to eq(one_shot)
    end

    it 'accepts HTTParty::ResponseFragment segments' do
      fragment = HTTParty::ResponseFragment.new(full_csv, nil, nil)
      stream = described_class.stream('Content-Type' => 'text/csv; charset=utf-8')
      stream << fragment
      receipt = stream.finish
      expect(receipt.status).to eq(:ok)
      expect(receipt.rows.size).to eq(24)
    end

    it 'collects all segments through the segments helper' do
      receipt = described_class.segments(split_bytes(payload, 13), headers)
      expect(receipt).to eq(one_shot)
    end
  end

  describe 'HTTParty::Response integration' do
    it 'builds a receipt from a Response-like object' do
      body = "sku,name,quantity\nSKU-1,螺丝,2\n".b
      response = Struct.new(:body, :headers).new(gzip_bytes(body), csv_headers)
      receipt = described_class.from_response(response)
      expect(receipt.status).to eq(:ok)
      expect(receipt.rows.first['name']).to eq('螺丝')
      expect(described_class.call(response)).to eq(receipt)
    end
  end

  describe HTTParty::InventoryManifest::Batch do
    it 'recovers only the affected manifest copy' do
      empty_gz = gzip_bytes("sku,name,quantity\n".b)
      conflict_gz = gzip_bytes(utf8_csv)
      rows = (1..24).map { |i| format("SKU-%04d,商品%02d,%d", i, i, i * 10) }
      good_gz = gzip_bytes(inventory_csv(rows))
      truncated_gz = good_gz.byteslice(0, (good_gz.bytesize * 0.5).to_i)

      initial_fetches = []
      fetcher = lambda do |id|
        initial_fetches << id
        case id
        when 'empty' then [empty_gz, csv_headers]
        when 'conflict' then [conflict_gz, utf8_conflict_headers]
        when 'truncated' then [truncated_gz, csv_headers]
        end
      end

      batch = described_class.batch(fetcher: fetcher)
      batch.register('empty')
      batch.register('conflict')
      batch.register('truncated')
      batch.ingest_all

      expect(batch.statuses).to include('empty' => :empty)
      expect(batch.statuses['conflict']).to eq(:encoding_error)
      expect(batch.statuses['truncated']).to eq(:compression_failed)
      expect(batch.failed_ids.sort).to eq(%w[conflict truncated])

      recovery_fetches = []
      batch.instance_variable_set(:@fetcher, lambda do |id|
        recovery_fetches << id
        [good_gz, csv_headers]
      end)

      untouched_conflict = batch['conflict']
      untouched_empty = batch['empty']
      recovered = batch.recover('truncated')

      expect(recovered.status).to eq(:ok)
      expect(recovered.rows.size).to eq(24)
      expect(recovery_fetches).to eq(['truncated'])
      expect(batch.recovery_count('truncated')).to eq(1)
      expect(batch['conflict']).to be(untouched_conflict)
      expect(batch['empty']).to be(untouched_empty)
      expect(initial_fetches.uniq.sort).to eq(%w[conflict empty truncated])
    end
  end

  describe 'namespace aliases' do
    it 'exposes the compact Inventory namespace and aliases' do
      expect(HTTParty::InventoryManifest).to eq(HTTParty::Manifest)
      expect(HTTParty::Inventory).to be_a(Module)
      expect(HTTParty::Inventory::Manifest).to eq(HTTParty::InventoryManifest)
      expect(HTTParty::InventoryStream).to eq(HTTParty::InventoryManifest::Stream)
      expect(HTTParty::InventoryBatch).to eq(HTTParty::InventoryManifest::Batch)
      expect(::InventoryManifest).to eq(HTTParty::InventoryManifest)
      receipt = HTTParty::Inventory.parse("a,b\n1,2\n", 'Content-Type' => 'text/csv')
      expect(receipt.status).to eq(:ok)
    end
  end
end
