# frozen_string_literal: true

require 'spec_helper'
require 'stringio'

RSpec.describe SmarterCSV::Legacy do
  Cc = SmarterCSV::Legacy

  def parse_with(reader, data, chunk_size)
    records = []
    position = 0
    while position < data.bytesize
      size = [chunk_size, data.bytesize - position].min
      records.concat(reader.feed(data.byteslice(position, size)))
      position += size
    end
    records.concat(reader.finish)
    records
  end

  describe 'escape codec' do
    it 'decodes the three defined escapes and keeps other bytes verbatim' do
      expect(Cc.decode('a\\\\b\\nc\\r')).to eq("a\\b\nc\r")
      expect(Cc.decode('plain, "quoted", 01E3')).to eq('plain, "quoted", 01E3')
    end

    it 'rejects dangling and unknown backslash sequences' do
      expect { Cc.decode('abc\\') }
        .to raise_error(Cc::InvalidEscape, /dangling backslash/)
      expect { Cc.decode('a\\q') }
        .to raise_error(Cc::InvalidEscape, /invalid legacy escape/)
      expect { Cc.decode('a\\x41') }
        .to raise_error(Cc::InvalidEscape, /invalid legacy escape/)
    end

    it 'encodes backslash, LF, and CR canonically and round-trips exactly' do
      original = "a\\b\r\nc\nd\r"
      encoded = Cc.encode(original)
      expect(encoded).to eq('a\\\\b\r\nc\\nd\\r')
      expect(Cc.decode(encoded)).to eq(original)
    end
  end

  describe 'record splitting' do
    let(:sample) do
      first = %Q{"a\\r\\nb",c\\nd,e\\r\r\n}
      second = %Q{"literal\\\\n",x\\\\\\ny,01E3\r\n}
      first + second
    end

    it 'is invariant from one-byte chunks through a single large chunk' do
      outcomes = [1, 2, 3, 7, 16_384].map do |chunk_size|
        reader = Cc::Reader.new(StringIO.new(''), row_sep: "\r\n", columns: 3)
        parse_with(reader, sample, chunk_size).map do |record|
          [record.fields, record.start_byte, record.end_byte, record.start_line, record.end_line]
        end
      end
      expect(outcomes.uniq.size).to eq 1
    end

    it 'keeps a quoted CRLF, LF, and trailing CR as field content' do
      records = Cc::Reader.new(StringIO.new(sample), row_sep: "\r\n", columns: 3).read_all
      expect(records[0].fields).to eq ["a\r\nb", "c\nd", "e\r"]
      expect(records[1].fields).to eq ["literal\\n", "x\\\ny", "01E3"]
    end

    it 'preserves the prompt’s two-record example exactly' do
      first = ["a
b", "c
d", "e"]
      second = ["literal\n", "two\\
newline", "01E3"]
      encoded_first = first.map { |v| Cc.encode(v) }.join(',')
      encoded_second = second.map { |v| Cc.encode(v) }.join(',')
      data = "#{encoded_first}\r\n#{encoded_second}\r\n"
      [true, false].each do |acceleration|
        records = Cc::Reader.new(StringIO.new(data), row_sep: "\r\n", columns: 3, acceleration: acceleration).read_all
        expect(records.map(&:fields)).to eq [first, second]
      end
    end

    it 'keeps values verbatim, including leading zeros and surrounding spaces' do
      data = "  42  ,0042,01E3\r\n"
      record = Cc::Reader.new(StringIO.new(data), row_sep: "\r\n", columns: 3).read_all.first
      expect(record.fields).to eq ['  42  ', '0042', '01E3']
    end

    it 'matches the C and pure-Ruby outer parsers' do
      [true, false].each do |acceleration|
        data = %Q{"a""b",x,y\r\n"q\\\\r",z,01E3\r\n}
        reader = Cc::Reader.new(StringIO.new(data), row_sep: "\r\n", columns: 3, acceleration: acceleration)
        expect(reader.read_all.map(&:fields)).to eq [['a"b', 'x', 'y'], ['q\\r', 'z', '01E3']]
      end
    end

    it 'splits the same way under the legacy and standard quote boundaries' do
      data = %Q{"x\r\ny",q\r\n}
      [:standard, :legacy].each do |boundary|
        reader = Cc::Reader.new(StringIO.new(''), row_sep: "\r\n", quote_boundary: boundary)
        records = parse_with(reader, data, 1)
        expect(records.map(&:fields)).to eq [["x\r\ny", 'q']]
      end
    end
  end

  describe 'physical provenance' do
    it 'reports the original byte and line range of each record' do
      data = "a,b\r\nc,d\r\n"
      records = Cc::Reader.new(StringIO.new(data), row_sep: "\r\n", columns: 2).read_all
      expect(records.map(&:byte_range)).to eq [0...5, 5...10]
      expect(records.map(&:line_range)).to eq [1..1, 2..2]
      expect(records.first.source_range.input_identity).not_to be_nil
    end
  end

  describe 'rejections' do
    it 'rejects invalid escape with the original physical range and continues' do
      data = %Q{"a",b\r\n"bad\\q",c\r\n"ok",d\r\n}
      reader = Cc::Reader.new(StringIO.new(data), row_sep: "\r\n", columns: 2, on_reject: :collect)
      records = reader.read_all
      expect(records.map(&:fields)).to eq [['a', 'b'], ['ok', 'd']]
      rejection = reader.rejections.first
      expect(rejection.reason).to eq :invalid_escape
      expect(rejection.byte_range).to eq(7...18)
      expect(rejection.line_range).to eq(2..2)
    end

    it 'rejects an unclosed quote with the range it consumed' do
      data = "a,b\r\n\"oops,1\r\n"
      reader = Cc::Reader.new(StringIO.new(data), row_sep: "\r\n", columns: 2, on_reject: :collect)
      reader.read_all
      rejection = reader.rejections.first
      expect(rejection.reason).to eq :unclosed_quote
      expect(rejection.byte_range).to eq(5...14)
      expect(rejection.raw).to eq "\"oops,1\r\n"
    end

    it 'rejects short rows but keeps long rows when extra columns are allowed' do
      data = "a,b\r\nc,d,e\r\nf\r\n"
      reader = Cc::Reader.new(StringIO.new(data), row_sep: "\r\n", columns: 3, on_reject: :collect)
      records = reader.read_all
      expect(records.map(&:fields)).to eq [%w[c d e]]
      expect(reader.rejections.map(&:reason)).to eq %i[insufficient_columns insufficient_columns]
    end

    it 'raises the underlying error with on_reject: :raise' do
      data = "a\\q,b\r\n"
      reader = Cc::Reader.new(StringIO.new(data), row_sep: "\r\n", on_reject: :raise)
      expect { reader.read_all }.to raise_error(Cc::InvalidEscape)
    end
  end

  describe 'truncation and resume' do
    it 'marks a fully consumed stream complete' do
      reader = Cc::Reader.new(StringIO.new("a,b\r\n"), row_sep: "\r\n", columns: 2)
      reader.read_all
      expect(reader.checkpoint[:complete]).to be true
      expect(reader.checkpoint[:pending_start_byte]).to be_nil
    end

    it 'accepts a final record without a trailing separator when it is complete' do
      reader = Cc::Reader.new(StringIO.new('a,b'), row_sep: "\r\n", columns: 2)
      expect(reader.read_all.map(&:fields)).to eq [%w[a b]]
    end

    it 'rejects a record left open at end of stream and reports its range' do
      reader = Cc::Reader.new(StringIO.new(%Q{"oops\r\n}), row_sep: "\r\n", on_reject: :collect)
      expect(reader.read_all).to be_empty
      rejection = reader.rejections.first
      expect(rejection.reason).to eq :unclosed_quote
      expect(rejection.byte_range).to eq(0...7)
    end

    it 'delivers only complete records while a record is truncated mid-escape' do
      full = %Q{"ok",1\r\n"part\\\\x",2\r\n}
      partial = full.byteslice(0, 16)
      reader = Cc::Reader.new(StringIO.new(''), row_sep: "\r\n", columns: 2, input_identity: :same)
      expect(reader.feed(partial).map(&:fields)).to eq [['ok', '1']]
      expect(reader.pending_range[:start_byte]).to eq 8
      expect(reader.pending_range[:end_byte]).to eq 16
      restarted = Cc::Reader.new(StringIO.new(full), row_sep: "\r\n", columns: 2, input_identity: :same)
      records = restarted.resume_from(reader.checkpoint).read_all
      expect(records.map(&:fields)).to eq [['part\\x', '2']]
      expect(records.first.start_byte).to eq 8
    end

    it 'does not re-deliver records completed before the checkpoint' do
      data = %Q{"a",b\r\n"c",d\r\n}
      first = Cc::Reader.new(StringIO.new(data.byteslice(0, 9)), row_sep: "\r\n", columns: 2, input_identity: :same)
      delivered = first.feed(data.byteslice(0, 9))
      checkpoint = first.checkpoint
      restarted = Cc::Reader.new(StringIO.new(data), row_sep: "\r\n", columns: 2, input_identity: :same)
      resumed = restarted.each_from_checkpoint(checkpoint).to_a
      expect(delivered.map(&:fields)).to eq [['a', 'b']]
      expect(resumed.map(&:fields)).to eq [['c', 'd']]
    end

    it 'advances the checkpoint only for records actually yielded when iteration stops early' do
      data = "a,b\r\n" * 10
      reader = Cc::Reader.new(StringIO.new(data), row_sep: "\r\n", columns: 2, input_identity: :same)
      taken = reader.each.take(3)
      expect(taken.map(&:fields)).to eq [%w[a b]] * 3
      expect(reader.checkpoint[:byte_offset]).to eq 15
      restarted = Cc::Reader.new(StringIO.new(data), row_sep: "\r\n", columns: 2, input_identity: :same)
      expect(restarted.resume_from(reader.checkpoint).read_all.size).to eq 7
    end

    it 'refuses a checkpoint from a different input identity' do
      checkpoint = { format: :legacy_csv, input_identity: :one, byte_offset: 5, record_count: 1 }
      reader = Cc::Reader.new(StringIO.new(''), row_sep: "\r\n", input_identity: :two)
      expect { reader.resume_from(checkpoint) }.to raise_error(Cc::InputIdentityMismatch)
    end
  end

  describe 'single-line writer' do
    it 'emits one physical line per record and round-trips every value' do
      fields = ["a\r\nb", "c\nd", "e\r", "lit\\n", "x\\\ny", '01E3', ' spaced ']
      line = Cc::Writer.render_fields(fields, row_sep: "\r\n")
      expect(line).to end_with("\r\n")
      expect(line.chomp("\r\n")).not_to include("\r")
      expect(line.chomp("\r\n")).not_to include("\n")
      decoded = Cc::Reader.new(StringIO.new(line), row_sep: "\r\n", columns: 7).read_all.first
      expect(decoded.fields).to eq fields
    end

    it 'quotes commas, quotes, and newlines using ordinary CSV rules' do
      fields = ['a,b', 'say "hi"', "line\nbreak"]
      line = Cc::Writer.render_fields(fields, row_sep: "\n")
      expect(line).to eq "\"a,b\",\"say \"\"hi\"\"\",line\\nbreak\n"
    end
  end

  describe 'long stream footprint' do
    it 'does not retain records that were already delivered' do
      row = "a" + (92.chr * 2) + "b,c" + (92.chr * 2) + "q,0042\r\n"
      reader = Cc::Reader.new(StringIO.new(''), row_sep: "\r\n", columns: 3)
      delivered = 0
      before = GC.stat(:heap_live_slots)
      100.times do
        reader.feed(row * 100).each { |_record| delivered += 1 }
      end
      reader.finish
      after = GC.stat(:heap_live_slots)
      expect(delivered).to eq 10_000
      expect(after - before).to be < 50_000
      expect(reader.pending_range).to be_nil
    end
  end

  describe 'public entry points' do
    it 'exposes decode, encode, process, and parse helpers' do
      expect(SmarterCSV.legacy_decode('a\\nb')).to eq "a\nb"
      expect(SmarterCSV.legacy_encode("a\nb")).to eq 'a\\nb'
      data = "a,b\r\n"
      expect(SmarterCSV.legacy_process(StringIO.new(data), row_sep: "\r\n", columns: 2).first.fields).to eq %w[a b]
      expect(SmarterCSV.legacy_parse('a\\nb,c', row_sep: "\n").first).to eq "a\nb"
    end
  end
end
