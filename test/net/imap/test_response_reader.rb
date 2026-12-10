# frozen_string_literal: true

require "net/imap"
require "stringio"
require "test/unit"

class ResponseReaderTest < Net::IMAP::TestCase

  class FakeClient
    def config = @config ||= Net::IMAP.config.new
    def max_response_size = config.max_response_size
  end

  def literal(str) = "{#{str.bytesize}}\r\n#{str}"

  test "#read_response_buffer" do
    client = FakeClient.new
    aaaaaaaaa    = "a" * (20 << 10)
    many_crs     = "\r" * 1000
    many_crlfs   = "\r\n" * 500
    simple       = "* OK greeting\r\n"
    long_line    = "tag ok #{aaaaaaaaa} #{aaaaaaaaa}\r\n"
    literal_aaaa = "* fake #{literal aaaaaaaaa}\r\n"
    literal_crlf = "tag ok #{literal many_crlfs} #{literal many_crlfs}\r\n"
    zero_literal = "tag ok #{literal ""} #{literal ""}\r\n"
    illegal_crs  = "tag ok #{many_crs} #{many_crs}\r\n"
    illegal_lfs  = "tag ok #{literal "\r"}\n#{literal "\r"}\n\r\n"
    zero_padded  = "+ {010}\r\n1234567890\r\n" # NOTE: it's decimal, not octal!
    goofy_zero   = "+ {000}\r\n\r\n"
    io = StringIO.new([
      simple,
      long_line,
      literal_aaaa,
      literal_crlf,
      zero_literal,
      illegal_crs,
      illegal_lfs,
      zero_padded,
      goofy_zero,
      simple,
    ].join)
    rcvr = Net::IMAP::ResponseReader.new(client, io)
    assert_equal simple,       rcvr.read_response_buffer.to_str
    assert_equal long_line,    rcvr.read_response_buffer.to_str
    assert_equal literal_aaaa, rcvr.read_response_buffer.to_str
    assert_equal literal_crlf, rcvr.read_response_buffer.to_str
    assert_equal zero_literal, rcvr.read_response_buffer.to_str
    assert_equal illegal_crs,  rcvr.read_response_buffer.to_str
    assert_equal illegal_lfs,  rcvr.read_response_buffer.to_str
    assert_equal zero_padded,  rcvr.read_response_buffer.to_str
    assert_equal goofy_zero,   rcvr.read_response_buffer.to_str
    assert_equal simple,       rcvr.read_response_buffer.to_str
    assert_equal "",           rcvr.read_response_buffer.to_str
  end

  test "#read_response_buffer with max_response_size" do
    client = FakeClient.new
    client.config.max_response_size = 10
    under = "+ 3456\r\n"
    exact = "+ 345678\r\n"
    very_over     = "+ 3456789 #{?a * (16<<10)}}\r\n"
    slightly_over = "+ 34567890\r\n" # CRLF after the limit
    io = StringIO.new([under, exact, very_over, slightly_over].join, "rb")
    rcvr = Net::IMAP::ResponseReader.new(client, io)
    assert_equal under, rcvr.read_response_buffer.to_str
    assert_equal exact, rcvr.read_response_buffer.to_str
    assert_raise Net::IMAP::ResponseTooLargeError do
      result = rcvr.read_response_buffer
      flunk "Got result: %p" % [result]
    end
    io = StringIO.new(slightly_over, "rb")
    rcvr = Net::IMAP::ResponseReader.new(client, io)
    assert_raise Net::IMAP::ResponseTooLargeError do
      result = rcvr.read_response_buffer
      flunk "Got result: %p" % [result]
    end
  end

  test "#read_response_buffer max_response_size straddling CRLF" do
    barely_over = "+ 3456789\r\n"  # CRLF straddles the boundary
    client = FakeClient.new
    client.config.max_response_size = 10
    io = StringIO.new(barely_over, "rb")
    rcvr = Net::IMAP::ResponseReader.new(client, io)
    assert_raise Net::IMAP::ResponseTooLargeError do
      result = rcvr.read_response_buffer
      flunk "Got result: %p" % [result]
    end
  end

  data(
    bad_int64: "+ {99999999999999999999}\r\ndon't even try to read this...",
  )
  test "#read_response_buffer with invalid literal size" do |invalid|
    client  = FakeClient.new
    client.config.max_response_size = nil # any size is allowed!
    io = StringIO.new(invalid, "rb")
    rcvr = Net::IMAP::ResponseReader.new(client, io)
    assert_raise Net::IMAP::DataFormatError do
      result = rcvr.read_response_buffer
      flunk "Got result: %p" % [result]
    end
    # assert io.closed?
  end

  test "linear performance detecting literal continuation" do
    omit_unless_cruby "flaky on different platforms"
    omit_if(ENV["CI"], "slow and flaky, skipping in CI")

    client = FakeClient.new
    io = StringIO.new "", "rb"
    rcvr = Net::IMAP::ResponseReader.new(client, io)

    sequence = [100, 1_000, 10_000]
    assert_strict_linear_time(sequence, prepare: ->(n) {
      parts = Array.new(n) {|i| "BODY[#{i.succ}] {1}\r\nX" }.join(" ")
      response = "* 1 FETCH (#{parts})\r\n"
      embedded = "#{response}* OK next response\r\n"
      io.string = embedded
      assert_equal response, rcvr.read_response_buffer
      io.rewind
      response
    }) do
      io.rewind
      rcvr.read_response_buffer
    end
  end

  # An IO which only ever returns +chip_size+ bytes (or fewer near EOF) per
  # read call, so literal framing can be exercised across arbitrary byte
  # boundaries, including inside length markers or multibyte characters.
  # Line-oriented #gets still returns a whole separator-terminated line (as
  # a real socket does), truncated only by the given limit.
  class ChunkedIO
    def initialize(string, chip_size = 1)
      @io = StringIO.new(string.b, "rb")
      @chip_size = chip_size
    end

    def gets(sep, limit)
      @io.gets(sep, limit)
    end

    def read(length, buffer = nil)
      chunk = @io.read([length, @chip_size].min)
      return nil if chunk.nil?
      if buffer
        buffer.replace(chunk)
        buffer
      else
        chunk
      end
    end
  end

  def parse(buffer)
    Net::IMAP::ResponseParser.new.parse(buffer)
  end

  def fetch_response(uid, body, extra = "")
    suffix = extra.empty? ? "" : " #{extra}"
    "* 1 FETCH (UID #{uid} BODY[] {#{body.bytesize}}\r\n#{body}#{suffix})\r\n".b
  end

  test "verifies message bodies, zero-byte parts and metadata-only receipts" do
    client = FakeClient.new
    # The first body spans multiple lines and one line is byte-for-byte
    # indistinguishable from a real untagged FETCH response.
    first_body =
      "first line\r\n" \
      "* 2 FETCH (FLAGS (\\Flagged))\r\n" \
      "caf\u00e9 \u{1F4E7}\r\n"
    second_body = "second message body\r\n"
    first  = fetch_response(101, first_body, "BODY[2] {0}\r\n")
    second = fetch_response(102, second_body)
    flags_only = "* 3 FETCH (UID 103 FLAGS (\\Seen \\Flagged))\r\n"
    io = StringIO.new(first + second + flags_only, "rb")
    rcvr = Net::IMAP::ResponseReader.new(client, io)

    first_buffer  = rcvr.read_response_buffer
    second_buffer = rcvr.read_response_buffer
    flags_buffer  = rcvr.read_response_buffer

    first_data = parse(first_buffer).data
    assert_equal 101, first_data.attr["UID"]
    assert_equal first_body.b, first_data.message
    assert_equal first_body.b, first_data.attr["BODY[]"]
    assert_equal "", first_data.attr["BODY[2]"]
    assert first_buffer.include?("* 2 FETCH (FLAGS (\\Flagged))\r\n".b)

    second_data = parse(second_buffer).data
    assert_equal 102, second_data.attr["UID"]
    assert_equal second_body.b, second_data.message

    flags_data = parse(flags_buffer).data
    assert_equal [:Seen, :Flagged], flags_data.flags
    refute flags_data.attr.key?("BODY[]")
  end

  test "length markers, UTF-8 characters and bodies may arrive in fragments" do
    client = FakeClient.new
    body = "caf\u00e9\r\n* OK looks like a response\r\n".b
    response = fetch_response(201, body)
    [1, 2, 3, 5, 7].each do |chip|
      rcvr = Net::IMAP::ResponseReader.new(client, ChunkedIO.new(response, chip))
      assert_equal response, rcvr.read_response_buffer
      parsed = parse(response)
      assert_equal body, parsed.data.message
    end
  end

  test "truncated literal raises PartialResponseError with a resume position" do
    client = FakeClient.new
    body = ("a" * 8) + ("b" * 8)
    response = fetch_response(301, body)
    head = response.byteslice(0, response.index(body.b) + 5)
    rcvr = Net::IMAP::ResponseReader.new(client, StringIO.new(head.b, "rb"))

    error = assert_raise Net::IMAP::PartialResponseError do
      rcvr.read_response_buffer
    end
    assert_equal head.b, error.partial_response
    assert_equal head.b, error.prefix
    assert_equal head.bytesize, error.bytes_read
    assert_equal head.bytesize, error.resume_offset
    assert_equal body.bytesize, error.literal_size
    assert_equal 5, error.literal_bytes_read
    assert_equal head.bytesize...(head.bytesize + body.bytesize - 5),
                 error.continuation_range
  end

  test "confirmed responses remain deliverable after a truncated response" do
    client = FakeClient.new
    complete_before = "* OK earlier complete response\r\n"
    body = "line one\r\n* 1 FETCH (FLAGS (\\Seen))\r\nline three\r\n"
    truncated = fetch_response(401, body)
    truncated = truncated.byteslice(0, truncated.index(body.b) + 7)
    io = StringIO.new(complete_before + truncated, "rb")
    rcvr = Net::IMAP::ResponseReader.new(client, io)

    assert_equal complete_before, rcvr.read_response_buffer
    error = assert_raise(Net::IMAP::PartialResponseError) do
      rcvr.read_response_buffer
    end
    assert_equal truncated.b, error.partial_response
  end

  test "resumes an interrupted response and independently delivers the next" do
    client = FakeClient.new
    body =
      "caf\u00e9\r\n" \
      "* 2 FETCH (FLAGS (\\Flagged))\r\n" \
      "last line\r\n"
    response = fetch_response(501, body)
    literal_start = response.index(body.b)
    # split inside the multibyte UTF-8 character of the body
    prefix = response.byteslice(0, literal_start + 5)
    continuation = response.byteslice(prefix.bytesize..)
    next_response = "A001 OK fetch completed\r\n"

    first_reader = Net::IMAP::ResponseReader.new(
      client, ChunkedIO.new(prefix, 3))
    error = assert_raise(Net::IMAP::PartialResponseError) do
      first_reader.read_response_buffer
    end
    assert_equal prefix.b, error.partial_response

    # simulate reconnecting: a fresh reader over the continuation stream
    second_reader = Net::IMAP::ResponseReader.new(
      client, StringIO.new(continuation + next_response, "rb"))
    completed = second_reader.resume_response_buffer(error.partial_response)
    assert_equal response.b, completed

    reassembled = parse(completed)
    assert_equal 501, reassembled.data.attr["UID"]
    assert_equal body.b, reassembled.data.message

    assert_equal next_response, second_reader.read_response_buffer
  end

  test "resume works when the prefix ended exactly at the literal boundary" do
    client = FakeClient.new
    body = "exact literal fit\r\n"
    response = fetch_response(601, body, "X")
    prefix = response.byteslice(0, response.index(body.b) + body.bytesize)
    continuation = response.byteslice(prefix.bytesize..)
    reader = Net::IMAP::ResponseReader.new(
      client, StringIO.new(continuation, "rb"))
    assert_equal response.b,
                 reader.resume_response_buffer(prefix.b)
  end

  test "a second disconnect retains the enlarged confirmed prefix" do
    client = FakeClient.new
    body = "z" * 20
    response = fetch_response(701, body)
    literal_start = response.index(body.b)
    first_prefix = response.byteslice(0, literal_start + 4)

    first_reader = Net::IMAP::ResponseReader.new(
      client, StringIO.new(first_prefix.b, "rb"))
    first_error = assert_raise(Net::IMAP::PartialResponseError) do
      first_reader.read_response_buffer
    end

    extra = response.byteslice(first_prefix.bytesize, 6)
    second_reader = Net::IMAP::ResponseReader.new(
      client, ChunkedIO.new(extra, 2))
    second_error = assert_raise(Net::IMAP::PartialResponseError) do
      second_reader.resume_response_buffer(first_error.partial_response)
    end
    expected_prefix = response.byteslice(0, first_prefix.bytesize + 6)
    assert_equal expected_prefix.b, second_error.partial_response
    assert_equal expected_prefix.bytesize, second_error.resume_offset
    assert_equal 10, second_error.literal_bytes_read
    assert_equal body.bytesize, second_error.literal_size

    final_reader = Net::IMAP::ResponseReader.new(
      client, StringIO.new(response.byteslice(expected_prefix.bytesize..), "rb"))
    assert_equal response.b,
                 final_reader.resume_response_buffer(second_error.partial_response)
  end

  test "EOF while reading a line raises PartialResponseError without literal" do
    client = FakeClient.new
    prefix = "* OK a line with no CRLF"
    reader = Net::IMAP::ResponseReader.new(
      client, StringIO.new(prefix.b, "rb"))
    error = assert_raise(Net::IMAP::PartialResponseError) do
      reader.read_response_buffer
    end
    assert_equal prefix.b, error.partial_response
    assert_nil error.literal_size
    assert_nil error.literal_bytes_read
    assert_nil error.continuation_range
    assert_equal prefix.bytesize, error.resume_offset
  end

  test "clean EOF before a response still returns an empty buffer" do
    client = FakeClient.new
    reader = Net::IMAP::ResponseReader.new(client, StringIO.new("", "rb"))
    assert_equal "", reader.read_response_buffer
  end

  test "resumes when the disconnect split a literal marker across lines" do
    client = FakeClient.new
    body = "marker split body\r\n"
    response = fetch_response(801, body)
    marker = "{#{body.bytesize}}\r\n"
    marker_pos = response.index(marker)
    # cut inside the literal length marker itself
    cut = marker_pos + marker.bytesize - 2
    prefix = response.byteslice(0, cut)
    reader = Net::IMAP::ResponseReader.new(
      client, StringIO.new(response.byteslice(cut..), "rb"))
    assert_equal response.b, reader.resume_response_buffer(prefix.b)
  end

  test "resumes when the disconnect happened inside the second literal" do
    client = FakeClient.new
    first  = "first literal\r\n"
    second = "second literal\r\n"
    response =
      "* 1 FETCH (BODY[1] {#{first.bytesize}}\r\n#{first}" \
      " BODY[2] {#{second.bytesize}}\r\n#{second})\r\n".b
    cut = response.index(second.b) + 4
    prefix = response.byteslice(0, cut)
    reader = Net::IMAP::ResponseReader.new(
      client, ChunkedIO.new(response.byteslice(cut..), 2))
    assert_equal response, reader.resume_response_buffer(prefix.b)
    parsed = parse(response)
    assert_equal first,  parsed.data.attr["BODY[1]"]
    assert_equal second, parsed.data.attr["BODY[2]"]
  end

  test "a complete prefix resumes without reading the socket" do
    client = FakeClient.new
    response = "* OK nothing more to read\r\n"
    reader = Net::IMAP::ResponseReader.new(client, StringIO.new("", "rb"))
    assert_equal response.b, reader.resume_response_buffer(response.b)
  end

  test "a later disconnect on the resumed socket reports a new resume point" do
    client = FakeClient.new
    body = "q" * 12
    response = fetch_response(901, body)
    first_cut = response.index(body.b) + 3
    first_reader = Net::IMAP::ResponseReader.new(
      client, StringIO.new(response.byteslice(0, first_cut), "rb"))
    first_error = assert_raise(Net::IMAP::PartialResponseError) do
      first_reader.read_response_buffer
    end

    second_cut = first_cut + 5
    second_reader = Net::IMAP::ResponseReader.new(
      client, StringIO.new(response.byteslice(first_cut...second_cut), "rb"))
    second_error = assert_raise(Net::IMAP::PartialResponseError) do
      second_reader.resume_response_buffer(first_error.partial_response)
    end
    assert_equal response.byteslice(0, second_cut).b,
                 second_error.partial_response
    assert_equal second_cut, second_error.resume_offset

    final_reader = Net::IMAP::ResponseReader.new(
      client, StringIO.new(response.byteslice(second_cut..), "rb"))
    assert_equal response.b,
                 final_reader.resume_response_buffer(second_error.partial_response)
  end

  test "rejects a prefix which is not a string" do
    client = FakeClient.new
    reader = Net::IMAP::ResponseReader.new(client, StringIO.new("", "rb"))
    assert_raise(ArgumentError) { reader.resume_response_buffer(nil) }
  end
end
