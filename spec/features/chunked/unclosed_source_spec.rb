# frozen_string_literal: true

require 'spec_helper'
require 'stringio'

# When one supplier archive ends with an unclosed quoted field, the reader must
# still deliver every complete group it has already parsed, and must report the
# affected group as an explicit bad row rather than silently emitting a partial
# quote.  Foreign groups are unaffected and are not blocked on that source.
describe 'unclosed quote at the end of one source' do
  [true, false].each do |acceleration|
    context "with#{acceleration ? '' : 'out'} acceleration" do
      it 'keeps complete groups and quarantines the affected group' do
        # Concatenated archive: the good group, then the truncated group.
        # One header only, as when a single supplier stream is dropped.
        csv = "name,group,amount\nc,G2,3\nd,G2,\"4\n"
        reader = SmarterCSV::Reader.new(StringIO.new(csv),
                                        acceleration: acceleration, on_bad_row: :collect)
        result = reader.process

        expect(result.map { |r| r[:name] }).to eq(%w[c])
        expect(result.first[:group]).to eq('G2')
        expect(reader.errors[:bad_row_count]).to eq(1)
        expect(reader.errors[:bad_rows].first[:error_class]).to eq(SmarterCSV::MalformedCSV)
      end

      it 'does not lose already-emitted chunks when a later row is malformed' do
        # One header: the archive is a single supplier stream whose tail is truncated.
        csv = "name,group,amount\n" \
              "a,G1,1\n" \
              "b,G1,2\n" \
              "c,G2,3\n" \
              "d,G2,\"4\n"
        chunks = []
        expect do
          SmarterCSV.process(StringIO.new(csv), acceleration: acceleration, chunk_size: 3) do |chunk, _i|
            chunks << chunk
          end
        end.to raise_error(SmarterCSV::MalformedCSV)

        # The healthy rows parsed before the malformed tail were still delivered.
        expect(chunks.flatten.map { |r| r[:name] }).to eq(%w[a b c])
        expect(chunks.flatten.all? { |r| r[:amount].is_a?(Integer) }).to be true
      end

      it 'reports MalformedCSV by default, without emitting the partial quote' do
        csv = "name,group,amount\nc,G2,3\nd,G2,\"4\n"
        expect do
          SmarterCSV.process(StringIO.new(csv), acceleration: acceleration)
        end.to raise_error(SmarterCSV::MalformedCSV)
      end
    end
  end
end
