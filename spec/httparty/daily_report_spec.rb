require 'spec_helper'

RSpec.describe HTTParty::DailyReport do
  let(:body) { "store,qty,note\r\n\"A\",3,\"ok\"\r\n\"B\",4,\"two\"\r\n" }

  def fragment(code, uri, body, content_type = 'text/csv')
    http_response = double(code: code.to_s, uri: URI(uri))
    allow(http_response).to receive(:[]).with('content-type').and_return(content_type)
    HTTParty::ResponseFragment.new(body, http_response, nil)
  end

  def response(uri, content_type, body, code: 200)
    double(code: code, uri: URI(uri), media_type: content_type, body: body)
  end

  describe 'a downloaded report' do
    it 'publishes the rows and the address and media type that served them' do
      report = described_class.from_response(
        response('http://example.com/final.csv', 'text/csv', body)
      )

      expect(report.state).to eq(:published)
      expect(report.rows.map(&:to_h)).to eq(
        [{store: 'A', qty: 3, note: 'ok'}, {store: 'B', qty: 4, note: 'two'}]
      )
      expect(report.rows.map(&:origin).map(&:to_s)).to all(eq('http://example.com/final.csv'))
      expect(report.media_type).to eq('text/csv')
    end

    it 'keeps a quoted note that contains the delimiter and a newline' do
      report = described_class.from_response(
        response('http://example.com/final.csv', 'text/csv',
          "store,qty,note\r\n\"A\",3,\"x,y\r\nz\"\r\n")
      )

      expect(report.rows.map(&:to_h)).to eq([{store: 'A', qty: 3, note: "x,y\r\nz"}])
    end

    it 'reports zero rows for a report that is only a valid header' do
      report = described_class.from_response(
        response('http://example.com/final.csv', 'text/csv', "store,qty,note\r\n")
      )

      expect(report.state).to eq(:published)
      expect(report.count).to eq(0)
    end

    it 'reports the original header for an incomplete header' do
      report = described_class.from_response(
        response('http://example.com/final.csv', 'text/csv', "store,qty\r\nA,3\r\n")
      )

      expect(report.state).to eq(:quarantined)
      expect(report.header).to eq(%w[store qty])
      expect(report.reason).to include('store,qty')
    end

    it 'holds an HTML notification as pending rather than publishing it' do
      report = described_class.from_response(
        response('http://example.com/notice', 'text/html', '<h1>later</h1>')
      )

      expect(report.state).to eq(:pending)
      expect(report.count).to eq(0)
      expect(report.pending.map(&:reason)).to eq(['HTML notification'])
    end

    it 'holds a non-success response as pending' do
      report = described_class.from_response(
        response('http://example.com/final.csv', 'text/csv', body, code: 503)
      )

      expect(report.state).to eq(:pending)
      expect(report.pending.map(&:reason)).to eq(['HTTP 503'])
    end

    it 'does not count a redirect body that also looks like CSV' do
      report = described_class.new
      report << fragment(302, 'http://example.com/old', body)
      report << fragment(200, 'http://example.com/final', body)
      report.finish

      expect(report.state).to eq(:published)
      expect(report.rows.map(&:to_h)).to eq(
        [{store: 'A', qty: 3, note: 'ok'}, {store: 'B', qty: 4, note: 'two'}]
      )
      expect(report.rows.map(&:origin).map(&:to_s)).to all(eq('http://example.com/final'))
    end

    it 'drives the stream entry point over the fragments it yields' do
      client = double
      allow(client).to receive(:get) do |_path, _options, &block|
        block.call(fragment(200, 'http://example.com/final', body))
      end

      report = described_class.stream('/final.csv', {}, client: client)

      expect(report.state).to eq(:published)
      expect(report.rows.map(&:to_h)).to eq(
        [{store: 'A', qty: 3, note: 'ok'}, {store: 'B', qty: 4, note: 'two'}]
      )
    end
  end

  describe 'a streamed report' do
    it 'previews complete rows while a later record is still open' do
      report = described_class.new
      outcome = report.feed("store,qty,note\r\n\"A\",3,\"one\"\r\n\"B\",4,\"unfinis")

      expect(outcome.state).to eq(:waiting)
      expect(outcome.preview.map(&:to_h)).to eq([{store: 'A', qty: 3, note: 'one'}])
      expect(report.rows).to be_empty
    end

    it 'agrees with the download entry point on rows, address and media type' do
      streamed = described_class.new(origin: 'http://example.com/final.csv', media_type: 'text/csv')
      body.each_char { |char| streamed.feed(char) }
      streamed.finish

      downloaded = described_class.from_response(
        response('http://example.com/final.csv', 'text/csv', body)
      )

      expect(streamed.rows.map(&:to_h)).to eq(downloaded.rows.map(&:to_h))
      expect(streamed.uri).to eq(downloaded.uri)
      expect(streamed.media_type).to eq(downloaded.media_type)
    end

    it 'produces the same rows no matter where the fragment boundary falls' do
      multiline = "store,qty,note\r\n\"A\",3,\"x,y\r\nz\"\r\n\"B\",4,\"two\"\r\n"
      expected = [
        {store: 'A', qty: 3, note: "x,y\r\nz"},
        {store: 'B', qty: 4, note: 'two'}
      ]

      1.upto(multiline.bytesize - 1) do |split|
        report = described_class.new
        report.feed(multiline.byteslice(0, split))
        report.feed(multiline.byteslice(split..-1))
        report.finish

        expect(report.state).to eq(:published)
        expect(report.rows.map(&:to_h)).to eq(expected)
      end
    end

    it 'publishes only after the whole body and trailing record check out' do
      report = described_class.new
      report.feed("store,qty,note\r\n\"A\",3,\"ok\"\r\n\"B\",4,\"two\"")
      expect(report.rows).to be_empty

      report.finish

      expect(report.state).to eq(:published)
      expect(report.rows.map(&:to_h).last).to eq(store: 'B', qty: 4, note: 'two')
    end

    it 'quarantines the whole item on a trailing quote mismatch but keeps earlier previews' do
      report = described_class.new
      report.feed("store,qty,note\r\n\"A\",3,\"complete\"\r\n")
      report.feed("\"B\",4,\"broken\r\n")
      outcome = report.finish

      expect(outcome.state).to eq(:quarantined)
      expect(outcome.reason).to include('unterminated quoted field')
      expect(report.rows).to be_empty
      expect(report.preview_rows.map(&:to_h)).to eq([{store: 'A', qty: 3, note: 'complete'}])
    end

    it 'keeps staging bytes tied to the open record rather than to short rows' do
      one = described_class.new
      many = described_class.new
      one.feed("store,qty,note\r\n")
      many.feed("store,qty,note\r\n")
      1.times { one.feed("s,2,N\r\n") }
      200.times { many.feed("s,2,N\r\n") }

      expect(one.staged_bytes).to eq(0)
      expect(many.staged_bytes).to eq(0)

      one.feed("s,2,\"partial")
      many.feed("s,2,\"partial")
      expect(many.staged_bytes).to eq(one.staged_bytes)
    end
  end

  describe 'retries' do
    it 'replaces the last pending result instead of listing both' do
      report = described_class.new
      report.hold('HTML notification')
      report.retry_with(response('http://example.com/final.csv', 'text/csv', body))

      expect(report.pending).to be_empty
      expect(report.state).to eq(:published)
      expect(report.rows.size).to eq(2)
    end

    it 'does not double count rows when a full body is resent after an abort' do
      report = described_class.new
      report.feed("store,qty,note\r\n\"A\",3,\"one\"\r\n\"B\",4,\"tw")
      report.abort!

      expect(report.preview_rows.map(&:to_h)).to eq([{store: 'A', qty: 3, note: 'one'}])

      report.feed("store,qty,note\r\n\"A\",3,\"one\"\r\n\"B\",4,\"two\"\r\n", origin: 'http://example.com/old')
      report.finish

      expect(report.state).to eq(:published)
      expect(report.rows.map(&:to_h)).to eq(
        [{store: 'A', qty: 3, note: 'one'}, {store: 'B', qty: 4, note: 'two'}]
      )
      expect(report.rows.map(&:origin).map(&:to_s)).to all(eq('http://example.com/old'))
    end

    it 'quarantines a retry whose row conflicts with an already previewed row' do
      report = described_class.new
      report.feed("store,qty,note\r\n\"A\",3,\"one\"\r\n\"B\",4,\"tw")
      report.abort!
      report.feed("store,qty,note\r\n\"A\",3,\"changed\"\r\n\"B\",4,\"two\"\r\n")
      outcome = report.finish

      expect(outcome.state).to eq(:quarantined)
      expect(outcome.reason).to include('conflicts with a previewed row')
      expect(report.rows).to be_empty
    end

    it 'refuses to publish when a later delivery omits a previewed row' do
      report = described_class.new
      report.feed("store,qty,note\r\n\"A\",3,\"one\"\r\n\"B\",4,\"two\"\r\n")
      report.retry!
      report.feed("store,qty,note\r\n\"A\",3,\"one\"\r\n")
      outcome = report.finish

      expect(outcome.state).to eq(:quarantined)
      expect(outcome.reason).to include('did not repeat every previewed row')
    end
  end

  describe 'quantity validation' do
    {
      'A,-1,note' => 'rejects a negative quantity',
      'A,1.5,note' => 'rejects a fractional quantity',
      'A,3x,note' => 'rejects a non-integer quantity'
    }.each do |row, description|
      it description do
        report = described_class.from_response(
          response('http://example.com/final.csv', 'text/csv', "store,qty,note\r\n#{row}\r\n")
        )

        expect(report.state).to eq(:quarantined)
        expect(report.count).to eq(0)
      end
    end

    it 'accepts zero' do
      report = described_class.from_response(
        response('http://example.com/final.csv', 'text/csv', "store,qty,note\r\nA,0,note\r\n")
      )

      expect(report.state).to eq(:published)
      expect(report.rows.first.to_h).to eq(store: 'A', qty: 0, note: 'note')
    end
  end
end
