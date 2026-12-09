# frozen_string_literal: true

require 'spec_helper'
require 'stringio'

# A forward-only wrapper over several sequentially-arriving blocks that together
# form ONE CSV stream.  `eof?` is true at every block boundary (a transient signal:
# more bytes will arrive from the next block), exactly as a naive multi-source
# adapter or a pipe wrapper reports it.  SmarterCSV must not treat that transient
# signal as end-of-stream when deciding to flush a chunk.
class BlockedStreamIO
  attr_reader :events

  def initialize(parts)
    @parts = parts.map { |s| StringIO.new(s.b) }
    @index = 0
    @events = []
  end

  def gets(sep = $/, limit = nil)
    loop do
      return nil if @index >= @parts.size

      line = limit ? @parts[@index].gets(sep, limit) : @parts[@index].gets(sep)
      if line
        @events << [:row, @index]
        return line
      end
      @events << [:block_end, @index]
      @index += 1
    end
  end

  def read(n = nil)
    loop do
      return nil if @index >= @parts.size

      data = @parts[@index].read(n)
      if data && !data.empty?
        @events << [:read, @index]
        return data
      end
      @events << [:block_end, @index]
      @index += 1
    end
  end

  def readline(sep = $/)
    gets(sep) || raise(EOFError, 'end of file reached')
  end

  def each_char(&block)
    return enum_for(:each_char) unless block_given?

    while (line = gets)
      line.each_char(&block)
    end
  end

  # Transient: true at each block boundary, false once the next block is reached.
  def eof?
    @index >= @parts.size || @parts[@index].eof?
  end

  def external_encoding
    Encoding::UTF_8
  end

  def close; end
end

describe 'chunk emission is independent of transient source EOF' do
  let(:header) { "supplier,item,week,amount\n" }

  def row(id, supplier: 'S1')
    "#{supplier},#{id},W1,10\n"
  end

  def stream_rows(ids)
    ids.map { |id| row(id) }.join
  end

  # The same bytes, split into a different number of arrival blocks.  Because
  # every block ends exactly on a record boundary, splitting must not change
  # which rows land in which chunk.
  [
    %w[I1 I2 I3 I4 I5 I6 I7 I8],
    %w[I1 I2 I3 I4 I5 I6 I7 I8 I9 I10],
  ].each do |ids|
    splits = [
      [ids],
      [ids[0, 1], ids[1..]],
      [ids[0, 3], ids[3, 1], ids[4..]],
      [ids[0, 4], ids[4, 2], ids[6..]],
      [ids[0, ids.size - 1], ids[-1..]],
    ]

    [true, false].each do |acceleration|
      context "with#{acceleration ? '' : 'out'} acceleration, #{ids.size} rows" do
        [1, 2, 3, 4, 5].each do |chunk_size|
          it "keeps chunk_size #{chunk_size} boundaries when blocks move" do
            expected = SmarterCSV.process(
              StringIO.new(header + stream_rows(ids)),
              chunk_size: chunk_size,
              acceleration: acceleration,
            )

            splits.each do |groups|
              parts = groups.each_with_index.map do |group, i|
                (i.zero? ? header : '') + stream_rows(group)
              end
              chunks = SmarterCSV.process(
                BlockedStreamIO.new(parts),
                chunk_size: chunk_size,
                acceleration: acceleration,
              )

              expect(chunks.map(&:size)).to eq(expected.map(&:size))
              expect(chunks.flatten.map { |r| r[:item] }).to eq(ids)
            end
          end
        end

        it 'does not consult eof? to decide a chunk flush' do
          io = BlockedStreamIO.new([header + row('I1') + row('I2'), row('I3')])
          allow(io).to receive(:eof?).and_call_original
          chunks = SmarterCSV.process(io, chunk_size: 2, acceleration: acceleration)

          expect(chunks.map(&:size)).to eq([2, 1])
          expect(io).not_to have_received(:eof?)
        end
      end
    end
  end

  # A consumer that stores chunks (or hands them to an async worker) must keep
  # what it received.  Reusing and clearing one Array after each yield breaks
  # that: every stored chunk aliases the same now-empty Array.
  describe 'block-form chunks are stable snapshots' do
    [true, false].each do |acceleration|
      it "keeps stored chunks intact with#{acceleration ? '' : 'out'} acceleration" do
        stored = []
        ids = %w[I1 I2 I3 I4 I5 I6 I7]
        SmarterCSV.process(StringIO.new(header + stream_rows(ids)), chunk_size: 3, acceleration: acceleration) do |chunk|
          stored << chunk
        end

        expect(stored.map(&:size)).to eq([3, 3, 1])
        expect(stored.flat_map { |c| c.map { |r| r[:item] } }).to eq(ids)
        expect(stored.map(&:object_id).uniq.size).to eq(3)
      end
    end
  end

  # Some async adapters expose only #gets / #read and no #eof?.  The reader
  # must not require #eof? to find the end of a chunk stream.
  describe 'sources that do not implement #eof?' do
    # A forward-only source without #eof?.
    no_eof_class = Class.new do
      def initialize(str)
        @io = StringIO.new(str.b)
      end

      def read(n = nil)
        @io.read(n)
      end

      def gets(sep = $/, limit = nil)
        limit ? @io.gets(sep, limit) : @io.gets(sep)
      end

      def readline(sep = $/)
        @io.readline(sep)
      end

      def external_encoding
        Encoding::UTF_8
      end

      def close; end
    end

    [true, false].each do |acceleration|
      it "chunks the stream with#{acceleration ? '' : 'out'} acceleration" do
        content = header + stream_rows(%w[I1 I2 I3 I4 I5])
        chunks = SmarterCSV.process(no_eof_class.new(content),
                                    acceleration: acceleration, chunk_size: 2)
        expect(chunks.map(&:size)).to eq([2, 2, 1])
        expect(chunks.flatten.map { |r| r[:item] }).to eq(%w[I1 I2 I3 I4 I5])
      end
    end
  end
end
