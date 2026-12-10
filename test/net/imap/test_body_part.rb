# frozen_string_literal: true

require "net/imap"
require "test/unit"

class BodyPartTest < Net::IMAP::TestCase
  BodyPart = Net::IMAP::BodyPart
  FetchData = Net::IMAP::FetchData
  ContentDisposition = Net::IMAP::ContentDisposition

  def quote(language:, body:)
    Net::IMAP::BodyTypeText.new(
      "TEXT", "PLAIN", { "CHARSET" => "UTF-8", "NAME" => "quote.txt" },
      nil, nil, "7BIT", body.bytesize, 1, nil,
      ContentDisposition.new("ATTACHMENT", { "FILENAME" => "quote.txt" }),
      [language], nil, nil
    )
  end

  def empty_attachment
    Net::IMAP::BodyTypeBasic.new(
      "APPLICATION", "OCTET-STREAM", { "NAME" => "empty.bin" },
      nil, nil, "BASE64", 0, nil,
      ContentDisposition.new("ATTACHMENT", { "FILENAME" => "empty.bin" }),
      nil, nil, nil
    )
  end

  def note(body:)
    Net::IMAP::BodyTypeText.new(
      "TEXT", "PLAIN", { "CHARSET" => "UTF-8" },
      nil, nil, "7BIT", body.bytesize, 1, nil,
      nil, nil, nil, nil
    )
  end

  def multipart(*parts, language: nil)
    Net::IMAP::BodyTypeMultipart.new(
      "MULTIPART", "MIXED", parts,
      { "BOUNDARY" => "boundary" }, nil, language, nil, nil
    )
  end

  test "uses actual part numbers for nested forwarded messages" do
    inner = multipart(
      quote(language: "en", body: "hello"),
      note(body: "explanation"),
      language: "en"
    )
    message = Net::IMAP::BodyTypeMessage.new(
      "MESSAGE", "RFC822", { "NAME" => "forwarded.eml" },
      nil, nil, "7BIT", 100, nil, inner, 10, nil, nil, nil, nil
    )
    outer = multipart(
      quote(language: "zh", body: "hello"),
      empty_attachment,
      message,
      language: "zh"
    )
    data = FetchData.new(1, { "UID" => 42, "BODYSTRUCTURE" => outer })
    numbers = data.body_parts.map(&:number)
    assert_equal %w[1 2 3 3.1 3.2], numbers
    assert_equal "zh", data.body_part(1).language
    assert_equal "en", data.body_part("3.1").language
    assert_nil data.body_part("3.2").language
  end

  test "does not inherit the forwarding wrapper's language" do
    inner = multipart(
      quote(language: "en", body: "hello"),
      note(body: "explanation"),
      language: "en"
    )
    message = Net::IMAP::BodyTypeMessage.new(
      "MESSAGE", "RFC822", nil, nil, nil, "7BIT", 100,
      nil, inner, 10, nil, nil, nil, nil
    )
    outer = multipart(message, language: "zh")
    data = FetchData.new(1, { "BODYSTRUCTURE" => outer })
    assert_nil data.body_part("1.2").language
    refute data.body_part("1.2").language?
    assert_equal ["en"], data.body_part("1.1").languages
  end

  test "distinguishes genuinely empty from not yet fetched content" do
    empty = empty_attachment
    data = FetchData.new(1, {
      "BODYSTRUCTURE" => multipart(empty),
      "BODY[1]" => "",
    })
    part = data.body_part(1)
    assert_equal :empty, part.presentation
    assert part.fetched?
    refute part.pending?
    assert part.empty?

    pending = FetchData.new(1,
      { "BODYSTRUCTURE" => multipart(empty) })
    part = pending.body_part(1)
    assert_equal :pending, part.presentation
    refute part.fetched?
    assert part.pending?
    assert_nil part.content
  end

  test "assembles out-of-order fragments" do
    part = quote(language: "en", body: "0123456789")
    data = FetchData.new(1, {
      "BODYSTRUCTURE" => multipart(part),
      "BODY[1]<5>" => "56789",
      "BODY[1]<0>" => "01234",
    })
    body_part = data.body_part(1)
    assert_equal "0123456789", body_part.content
    assert_equal :complete, body_part.presentation
    assert_equal 2, body_part.fragments.size
  end

  test "partial fragments stay partial" do
    part = quote(language: "en", body: "0123456789")
    data = FetchData.new(1, {
      "BODYSTRUCTURE" => multipart(part),
      "BODY[1]<0>" => "01234",
    })
    assert_equal :partial, data.body_part(1).presentation
    refute data.body_part(1).fetched?
  end

  test "attachment detection requires a disposition or filename" do
    note = note(body: "plain text")
    quote = quote(language: "en", body: "hello")
    data = FetchData.new(1, { "BODYSTRUCTURE" => multipart(note, quote) })
    atts = data.attachments.map(&:number)
    assert_equal %w[2], atts
    refute data.body_part(1).attachment?
    assert data.body_part(2).attachment?
  end
end
