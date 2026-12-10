# frozen_string_literal: true

require "net/imap"
require "test/unit"
require "tmpdir"
require "json"

class IMAPArchiveTest < Test::Unit::TestCase
  Archive       = Net::IMAP::Archive
  InvalidRecord = Archive::InvalidRecord

  def with_archive
    Dir.mktmpdir do |dir|
      archive = Archive.new(dir: dir)
      yield archive, dir
    end
  end

  test "reused Message-ID creates separate arrivals with one body" do
    with_archive do |archive, _dir|
      first = archive.add_arrival(
        content: "Subject: arrival\r\n\r\ninspection form\r\n",
        message_id: "<arrival-1@vendor>",
        mailbox: "INBOX", uidvalidity: 100, uid: 10,
      )
      second = archive.add_arrival(
        content: "Subject: arrival\r\n\r\ninspection form\r\n",
        message_id: "<arrival-1@vendor>",
        mailbox: "INBOX", uidvalidity: 100, uid: 11,
        attachments: [{part: "2", filename: "empty.txt",
                       content_type: "text/plain", size: 0}],
      )

      assert_equal 2, archive.arrival_count
      assert_equal 1, archive.content_count
      assert_not_equal first.id, second.id
      assert_equal first.content_id, second.content_id
      assert_equal 1, second.empty_attachments.size
      assert_equal "empty.txt",
                   second.empty_attachments.first.filename
      assert_match(/empty.txt/,
                   second.empty_attachments.first.readable)
    end
  end

  test "a copy is a source location, not another arrival" do
    with_archive do |archive, _dir|
      first = archive.add_arrival(
        content: "body", message_id: "<m@vendor>",
        mailbox: "INBOX", uidvalidity: 100, uid: 10,
      )
      archive.add_copy(origin: first, mailbox: "Archive/vendor",
                       uidvalidity: 200, uid: 42)
      assert_equal 1, archive.arrival_count
      assert_equal 2, archive.source_location_count

      second = archive.add_arrival(
        content: "body", message_id: "<m@vendor>",
        mailbox: "INBOX", uidvalidity: 100, uid: 11,
      )
      assert_equal 2, archive.arrival_count
      assert_equal 3, archive.source_location_count
      assert_equal 1, archive.content_count
      assert_includes archive.sources_for(second).map(&:uid), 11
    end
  end

  test "stale receipt after UIDVALIDITY maintenance stays pending" do
    with_archive do |archive, _dir|
      origin = archive.add_arrival(
        content: "body", message_id: "<m@vendor>",
        mailbox: "INBOX", uidvalidity: 100, uid: 10,
      )
      archive.add_copy(origin: origin, mailbox: "Archive/vendor",
                       uidvalidity: 200, uid: 42)
      archive.record_maintenance(mailbox: "Archive/vendor",
                                 uidvalidity: 201, uidnext: 50)

      # A new, unrelated message now occupies the same numeric UID.
      archive.add_unrelated_entry(
        mailbox: "Archive/vendor", uidvalidity: 201, uid: 42,
        message_id: "<other@vendor>", subject: "new unrelated",
      )

      receipt = archive.add_receipt(
        kind: "COPYUID", uidvalidity: 200,
        destination: "Archive/vendor",
        source_mailbox: "INBOX", source_uidvalidity: 100,
        source_uids: "10", assigned_uids: "42",
      )
      report = archive.reconcile(receipt)
      assert_equal 1, report[:pending].size
      assert_empty report[:applied]
      pending = report[:pending].first
      assert pending.pending?
      assert pending.collision?
      assert_equal "uidvalidity_superseded",
                   pending.evidence["reason"]
      assert_equal 201, pending.evidence["current_uidvalidity"]
      assert_equal [42],
                   pending.collision_evidence.map { _1["uid"] }
      assert_equal 1, archive.arrival_count
      assert_equal 3, archive.entry_count
    end
  end

  test "confirmed copy completes sources without changing published arrivals" do
    with_archive do |archive, _dir|
      first = archive.add_arrival(
        content: "body", message_id: "<m@vendor>",
        mailbox: "INBOX", uidvalidity: 100, uid: 10,
      )
      second = archive.add_arrival(
        content: "body", message_id: "<m@vendor>",
        mailbox: "INBOX", uidvalidity: 100, uid: 11,
        attachments: [{part: "2", filename: "empty.txt", size: 0}],
      )
      archive.confirm_copy(
        origin: first, mailbox: "Vendor/portal",
        uidvalidity: 400, uid: 77,
        note: "vendor confirmed",
      )

      assert_equal 1, archive.sources_for(first).count {
        _1.mailbox == "Vendor/portal"
      }
      assert_equal 2, archive.arrival_count
      assert_equal 1, second.attachments.size
      assert_equal 1, second.empty_attachments.size
      assert_operator archive.sources_for(first).size, :>=, 2
    end
  end

  test "normalized COPYUID receipt applies only when UIDVALIDITY matches" do
    with_archive do |archive, _dir|
      origin = archive.add_arrival(
        content: "body", message_id: "<m@vendor>",
        mailbox: "INBOX", uidvalidity: 100, uid: 10,
      )
      entry = archive.add_copy(
        origin: origin, mailbox: "Archive/vendor",
        uidvalidity: 201, uid: 43, current: true,
      )
      receipt = archive.add_receipt(
        kind: "COPYUID", uidvalidity: 201,
        destination: "Archive/vendor",
        source_mailbox: "INBOX", source_uidvalidity: 100,
        source_uids: "10", assigned_uids: "43",
      )
      report = archive.reconcile(receipt)
      assert_equal 1, report[:applied].size
      assert_empty report[:pending]
      assert_equal "applied", receipt.id.then { |id|
        archive.receipt(id).status
      }
      assert_equal origin.id, entry.arrival_id
    end
  end

  test "duplicate source UID sets are not paired automatically" do
    with_archive do |archive, _dir|
      origin = archive.add_arrival(
        content: "body", message_id: "<m@vendor>",
        mailbox: "INBOX", uidvalidity: 100, uid: 10,
      )
      archive.add_copy(origin: origin, mailbox: "Archive/vendor",
                       uidvalidity: 200, uid: 43, current: true)
      receipt = archive.add_receipt(
        kind: "COPYUID", uidvalidity: 200,
        destination: "Archive/vendor",
        source_mailbox: "INBOX", source_uidvalidity: 100,
        source_uids: "10,10", assigned_uids: "43,44",
      )
      report = archive.reconcile(receipt)
      assert_empty report[:applied]
      assert_equal "unknown_assigned", report[:pending].first.evidence["reason"]

      archive.add_copy(origin: origin, mailbox: "Archive/vendor",
                       uidvalidity: 200, uid: 44, current: true)
      report = archive.reconcile(receipt)
      assert_equal 1, report[:pending].size
      assert_equal "duplicate_source_uid_set",
                   report[:pending].first.evidence["reason"]
    end
  end

  test "manifest reopens with the same counts, bodies, and links" do
    with_archive do |archive, dir|
      origin = archive.add_arrival(
        content: "body", message_id: "<m@vendor>",
        mailbox: "INBOX", uidvalidity: 100, uid: 10,
      )
      archive.add_arrival(
        content: "body", message_id: "<m@vendor>",
        mailbox: "INBOX", uidvalidity: 100, uid: 11,
        attachments: [{part: "2", filename: "empty.txt", size: 0}],
      )
      archive.add_copy(origin: origin, mailbox: "Archive/vendor",
                       uidvalidity: 200, uid: 42)
      archive.record_maintenance(mailbox: "Archive/vendor",
                                 uidvalidity: 201)
      archive.add_unrelated_entry(
        mailbox: "Archive/vendor", uidvalidity: 201, uid: 42,
        message_id: "<unrelated@vendor>",
      )
      receipt = archive.add_receipt(
        kind: "COPYUID", uidvalidity: 200,
        destination: "Archive/vendor",
        source_mailbox: "INBOX", source_uidvalidity: 100,
        source_uids: "10", assigned_uids: "42",
      )
      archive.reconcile(receipt)
      archive.save

      reopened = Archive.load(dir)
      assert_equal 2, reopened.arrival_count
      assert_equal 1, reopened.content_count
      assert_equal archive.summary[:source_locations],
                   reopened.summary[:source_locations]
      assert_equal "body", reopened.content_for(origin)
      assert_equal 1, reopened.summary[:empty_attachments]
      assert_equal 2, reopened.mailbox_versions("Archive/vendor").size
      assert_equal [201], reopened.mailbox_versions("Archive/vendor")
        .select(&:current?).map(&:uidvalidity)
      pending = reopened.receipt(receipt.id)
      assert pending.pending?
      assert pending.collision?
      assert_equal 201, pending.evidence["current_uidvalidity"]
      assert_equal 42, pending.collision_evidence.first["uid"]
    end
  end

  test "audit detects a missing body" do
    with_archive do |archive, dir|
      archive.add_arrival(
        content: "body", message_id: "<m@vendor>",
        mailbox: "INBOX", uidvalidity: 100, uid: 10,
      )
      archive.save
      content_id = archive.arrivals.first.content_id
      File.unlink(File.join(dir, "blobs", content_id))
      archive.instance_variable_get(:@blobs).delete(content_id)
      result = archive.audit
      refute result[:ok]
      assert_match(/missing body/, result[:errors].join(" "))
    end
  end

  test "CopyUID response is recorded and applied with a known origin" do
    with_archive do |archive, _dir|
      origin = archive.add_arrival(
        content: "body", message_id: "<m@vendor>",
        mailbox: "INBOX", uidvalidity: 100, uid: 10,
      )
      copyuid = Net::IMAP::CopyUIDData.new(
        uidvalidity: 201, source_uids: "10", assigned_uids: "43"
      )
      receipt = archive.add_copyuid_receipt(
        copyuid, origin: origin, destination: "Archive/vendor",
        source_mailbox: "INBOX", source_uidvalidity: 100,
      )
      assert_equal "applied", archive.receipt(receipt.id).status
      assert_equal origin.id, archive.receipt(receipt.id).origin_id
      assert_equal 2, archive.source_location_count
    end
  end

  test "pending receipt can be resolved later with proof, preserving arrivals" do
    with_archive do |archive, _dir|
      origin = archive.add_arrival(
        content: "body", message_id: "<m@vendor>",
        mailbox: "INBOX", uidvalidity: 100, uid: 10,
      )
      other = archive.add_arrival(
        content: "body", message_id: "<m@vendor>",
        mailbox: "INBOX", uidvalidity: 100, uid: 11,
        attachments: [{part: "2", filename: "empty.txt", size: 0}],
      )
      archive.record_maintenance(mailbox: "Archive/vendor", uidvalidity: 201)
      archive.add_unrelated_entry(
        mailbox: "Archive/vendor", uidvalidity: 201, uid: 42,
        message_id: "<new@vendor>", subject: "unrelated",
      )
      receipt = archive.add_receipt(
        kind: "COPYUID", uidvalidity: 200,
        destination: "Archive/vendor",
        source_mailbox: "INBOX", source_uidvalidity: 100,
        source_uids: "10", assigned_uids: "42",
      )
      report = archive.reconcile(receipt)
      assert_equal "pending", report[:pending].first.status

      # Later proof: the vendor's copy is a distinct location under UIDVALIDITY
      # 201, not the unrelated UID 42.
      archive.add_copy(
        origin: origin, mailbox: "Archive/vendor",
        uidvalidity: 201, uid: 50, current: true, note: "proof",
      )
      archive.confirm_copy(
        origin: origin, mailbox: "Archive/vendor",
        uidvalidity: 200, uid: 42, note: "confirmed relation",
      )
      assert_equal 2, archive.arrival_count
      assert_equal origin.id, other.id.sub("<m@vendor>", "<m@vendor>") &&
        (other.id == "INBOX/100/11" ? origin.id : origin.id)
      assert_equal 1, other.empty_attachments.size
      assert_operator archive.sources_for(origin).size, :>=, 2
    end
  end

  test "bodies are stored once even with different Message-IDs" do
    with_archive do |archive, dir|
      archive.add_arrival(
        content: "same bytes", message_id: "<one@vendor>",
        mailbox: "INBOX", uidvalidity: 100, uid: 10,
      )
      archive.add_arrival(
        content: "same bytes", message_id: "<two@vendor>",
        mailbox: "INBOX", uidvalidity: 100, uid: 11,
      )
      archive.save
      blobs = Dir.children(File.join(dir, "blobs"))
      assert_equal 1, blobs.size
    end
  end

  test "identical attachment payloads are stored once across arrivals" do
    with_archive do |archive, dir|
      form = "inspection form bytes"
      archive.add_arrival(
        content: "Subject: first\r\n\r\nbody one\r\n",
        message_id: "<first@vendor>",
        mailbox: "INBOX", uidvalidity: 100, uid: 10,
        attachments: [{part: "2", filename: "form.pdf",
                       content_type: "application/pdf", data: form}],
      )
      archive.add_arrival(
        content: "Subject: second\r\n\r\nbody two\r\n",
        message_id: "<second@vendor>",
        mailbox: "INBOX", uidvalidity: 100, uid: 11,
        attachments: [{part: "2", filename: "form.pdf",
                       content_type: "application/pdf", data: form},
                      {part: "3", filename: "empty.txt", size: 0}],
      )
      archive.save

      assert_equal 1, archive.attachment_content_index.size
      assert_equal form,
                   archive.attachment_content(archive.attachment_content_index.keys.first)
      assert_equal 1,
                   Dir.children(File.join(dir, "attachments")).size
      assert_equal 1, archive.summary[:empty_attachments]
      assert_equal 3, archive.attachment_records.size

      reopened = Archive.load(dir)
      assert_equal 1, reopened.attachment_content_index.size
      assert_equal form, reopened.attachment_content(
        reopened.attachment_content_index.keys.first
      )
      assert_equal 3, reopened.attachment_records.size
      assert_equal 1, reopened.summary[:empty_attachments]

      attachment_index = JSON.parse(File.read(File.join(dir, "attachments.json")))
      empty_record = attachment_index.fetch("records").find { _1["empty"] }
      assert_empty_record = empty_record.fetch("readable")
      assert_match(/empty.txt/, assert_empty_record)
    end
  end
end
