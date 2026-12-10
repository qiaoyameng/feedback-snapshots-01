# frozen_string_literal: true

require "net/imap"
require "test/unit"

class AttachmentArchiveTest < Net::IMAP::TestCase
  AttachmentArchive = Net::IMAP::AttachmentArchive
  ContentDisposition = Net::IMAP::ContentDisposition
  FetchData = Net::IMAP::FetchData

  def quote(language:, body:)
    Net::IMAP::BodyTypeText.new(
      "TEXT", "PLAIN", { "CHARSET" => "UTF-8", "NAME" => "quote.txt" },
      nil, nil, "7BIT", body.bytesize, 1, nil,
      ContentDisposition.new("ATTACHMENT", { "FILENAME" => "quote.txt" }),
      [language], nil, nil
    )
  end

  test "identical content gets one shared entry but separate receipts" do
    zh = quote(language: "zh", body: "same bytes")
    en = quote(language: "en", body: "same bytes")
    zh_data = FetchData.new(
      1, { "UID" => 1, "BODYSTRUCTURE" => zh, "BODY[1]" => "same bytes" }
    )
    en_data = FetchData.new(
      2, { "UID" => 2, "BODYSTRUCTURE" => en, "BODY[1]" => "same bytes" }
    )
    archive = AttachmentArchive.new
    zh_receipt = archive.add(zh_data.body_part(1))
    en_receipt = archive.add(en_data.body_part(1))

    assert_equal 2, archive.count
    assert_equal 1, archive.unique_count
    assert_equal zh_receipt.content_digest, en_receipt.content_digest
    refute_equal zh_receipt.identity_digest, en_receipt.identity_digest
    assert_equal [1], [zh_receipt.uid]
    assert_equal [2], [en_receipt.uid]
    assert_equal ["zh"], zh_receipt.languages
    assert_equal ["en"], en_receipt.languages
    assert_equal "same bytes", archive.content_for(zh_receipt)
    assert_equal "same bytes", archive.content_for(en_receipt)
    assert_equal [zh_receipt, en_receipt],
                 archive.receipts_for_content(zh_receipt)
  end

  test "archives out-of-order fragments with complete provenance" do
    quote = quote(language: "en", body: "0123456789")
    data = FetchData.new(
      1, { "UID" => 1, "BODYSTRUCTURE" => quote }
    )
    data = data.merge(FetchData.new(1, { "UID" => 1, "BODY[1]<5>" => "56789" }))
    data = data.merge(FetchData.new(1, { "UID" => 1, "BODY[1]<0>" => "01234" }))
    part = data.body_part(1)
    assert_equal "0123456789", part.content
    assert_equal :complete, part.presentation
    assert_equal 2, part.content_sources.size
    receipt = AttachmentArchive.new.add(part)
    assert_equal "0123456789", receipt.content
    assert_equal 2, receipt.sources.size
  end

  test "does not archive not-yet-fetched content" do
    quote = quote(language: "en", body: "0123456789")
    data = FetchData.new(1, { "UID" => 1, "BODYSTRUCTURE" => quote })
    archive = AttachmentArchive.new
    receipt = archive.add(data.body_part(1))
    assert_nil receipt.content
    refute receipt.fetched?
    refute archive.complete?
    assert_equal 0, archive.unique_count
  end
end
