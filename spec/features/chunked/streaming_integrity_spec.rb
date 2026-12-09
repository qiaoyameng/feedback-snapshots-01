# frozen_string_literal: true

require 'spec_helper'
require 'stringio'

# Streaming-integrity contracts for chunked processing.
#
# These mirror the real-world "weekly quote archive" shape: forward-only
# supplier streams whose concatenation is one logical weekly archive.  Records
# carry a supplier, item, week and receivable range; they include late
# higher-approval revisions, revocations, and two quotes that share a price but
# have different original numbers.  None of that may be merged away or dropped
# when chunk boundaries move, and a chunk handed to a consumer must stay intact.
describe 'chunked streaming integrity' do
  let(:header) { "supplier,item,week,range,action,price,orig,approval,ver\n" }

  def row(supplier:, item:, week:, range:, action:, price:, orig:, approval:, ver:)
    "#{supplier},#{item},#{week},#{range},#{action},#{price},#{orig},#{approval},#{ver}\n"
  end

  def csv(rows)
    header + rows.join
  end

  def norm(rows)
    rows.map { |h| h.sort.to_h }
  end

  let(:rows) do
    [
      # two quotes, same price, genuinely different original numbers
      row(supplier: 'S1', item: 'I1', week: 'W1', range: 'R1', action: 'quote',
          price: 10, orig: 'O1', approval: 'low', ver: 1),
      row(supplier: 'S1', item: 'I1', week: 'W1', range: 'R1', action: 'quote',
          price: 10, orig: 'O2', approval: 'low', ver: 1),
      # a higher-approval correction that arrives later
      row(supplier: 'S1', item: 'I1', week: 'W1', range: 'R1', action: 'quote',
          price: 12, orig: 'O1', approval: 'high', ver: 2),
      # a legitimate revocation of one original
      row(supplier: 'S1', item: 'I2', week: 'W1', range: 'R1', action: 'quote',
          price: 20, orig: 'O3', approval: 'low', ver: 1),
      row(supplier: 'S1', item: 'I2', week: 'W1', range: 'R1', action: 'revoke',
          price: 20, orig: 'O3', approval: 'low', ver: 2),
    ]
  end

  [true, false].each do |acceleration|
    context "with#{acceleration ? '' : 'out'} acceleration" do
      it 'preserves approvals, revocations, duplicates and conflicts across every chunk_size' do
        expected = norm(SmarterCSV.process(StringIO.new(csv(rows)), acceleration: acceleration).flatten)

        (1..rows.size).each do |chunk_size|
          got = norm(
            SmarterCSV.process(StringIO.new(csv(rows)),
                               acceleration: acceleration, chunk_size: chunk_size).flatten
          )
          expect(got).to eq(expected), "chunk_size=#{chunk_size} changed the archive"
        end
        # The two same-price quotes survive as distinct rows.
        expect(expected.count { |h| h[:price] == 10 }).to eq(2)
        expect(expected.map { |h| h[:orig] }).to include('O1', 'O2', 'O3')
        expect(expected.any? { |h| h[:action] == 'revoke' }).to be true
      end

      it 'parses a quoted field that spans physical lines and the chunk boundary' do
        # The multiline record sits so that its opening line lands on the
        # boundary of a full chunk, and its continuation lines follow it.
        body = +''
        body << row(supplier: 'S1', item: 'I1', week: 'W1', range: 'R1',
                    action: 'quote', price: 10, orig: 'O1', approval: 'low', ver: 1)
        body << "S1,I2,W1,R1,\"note\nspans\nlines\",20,O2,low,1\n"
        body << row(supplier: 'S2', item: 'I3', week: 'W1', range: 'R1',
                    action: 'quote', price: 30, orig: 'O3', approval: 'low', ver: 1)

        plain = SmarterCSV.process(StringIO.new(header + body), acceleration: acceleration)
        [1, 2, 3].each do |chunk_size|
          chunked = SmarterCSV.process(
            StringIO.new(header + body), acceleration: acceleration, chunk_size: chunk_size
          )
          expect(chunked.flatten.map { |h| h[:item] }).to eq(plain.map { |h| h[:item] })
          expect(chunked.flatten.map { |h| h[:range] }).to eq(plain.map { |h| h[:range] })
        end
      end

      it 'does not retain yielded chunks in result memory during block processing' do
        # 12 000 rows streamed in chunks of 400 -> 30 chunks.  Block form must
        # return the chunk count, never accumulate the chunks themselves.
        lines = Array.new(12_000) do |i|
          row(supplier: 'S1', item: "I#{i}", week: 'W1', range: 'R1',
              action: 'quote', price: i, orig: "O#{i}", approval: 'low', ver: 1)
        end
        seen = 0
        chunks = 0
        chunks_seen = SmarterCSV.process(StringIO.new(header + lines.join),
                                         acceleration: acceleration, chunk_size: 400) do |chunk|
          seen += chunk.size
          chunks += 1
        end

        expect(seen).to eq(12_000)
        expect(chunks).to eq(30)
        expect(chunks_seen).to eq(30) # block form returns the chunk count
      end
    end
  end
end
