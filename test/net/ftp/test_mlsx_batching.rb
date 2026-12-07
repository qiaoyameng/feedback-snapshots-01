# frozen_string_literal: true

require "net/ftp"
require "test/unit"
require "ostruct"


class MLSxBatchingTest < Test::Unit::TestCase
  class FakeControl
    attr_reader :commands

    def initialize(lines)
      @lines = lines.dup
      @commands = []
    end

    def write(line)
      @commands << line.sub(/\r\n\z/, "")
    end

    def readline
      if @lines.empty?
        raise EOFError, "no more fake replies"
      end
      @lines.shift.dup
    end

    def closed?
      false
    end

    def shutdown(*)
    end

    def close
    end

    def read_timeout=(_)
    end

    def read(*)
      ""
    end

    def remote_address
      OpenStruct.new(ip_address: "127.0.0.1", ipv4?: true, ipv6?: false)
    end

    def local_address
      OpenStruct.new(ip_address: "127.0.0.1", ip_port: 0)
    end
  end

  def setup
    @ftp = Net::FTP.new
  end

  def control(lines)
    control = FakeControl.new(lines)
    @ftp.instance_variable_set(:@sock, control)
    @ftp.instance_variable_set(:@bare_sock, control)
    control
  end

  def reply(facts_line, code: "250", trailer: "End", kind: "Listing")
    lines = ["#{code}- #{kind}\r\n"]
    lines << "#{facts_line}\r\n" if facts_line
    lines << "#{code} #{trailer}\r\n"
    lines
  end

  def entry_reply(facts, pathname, **options)
    reply(" #{facts}; #{pathname}", **options)
  end

  def parse(line)
    @ftp.send(:parse_mlsx_entry, line)
  end

  def test_mlst_keeps_leading_space_pathname_with_empty_facts
    control(reply("   日报.csv"))
    entry = @ftp.mlst(" 日报.csv")
    assert_equal(" 日报.csv", entry.pathname)
    assert_equal({}, entry.facts)
    assert_equal(Net::FTP::MLSxEntry::STATUS_EMPTY_FACTS, entry.status)
    assert_equal(true, entry.empty_facts?)
    assert_equal(false, entry.size_zero?)
    assert_equal(false, entry.unconfirmed?)
  end

  def test_mlst_empty_facts_differ_from_real_size_zero
    control(reply("   日报.csv"))
    empty = @ftp.mlst(" 日报.csv")
    assert_equal(Net::FTP::MLSxEntry::STATUS_EMPTY_FACTS, empty.status)

    control(entry_reply("Type=file;Size=0;Unique=Aa", "日报.csv"))
    zero = @ftp.mlst("日报.csv")
    assert_equal(Net::FTP::MLSxEntry::STATUS_SIZE_ZERO, zero.status)
    assert_equal(0, zero.facts["size"])
    assert_equal("Aa", zero.facts["unique"])
  end

  def test_mlst_reply_for_other_pathname_is_unconfirmed
    control(entry_reply("Type=file;Size=12;Unique=Aa", " 日报.csv"))
    entry = @ftp.mlst("日报.csv")
    assert_equal(" 日报.csv", entry.pathname)
    assert_equal(Net::FTP::MLSxEntry::STATUS_UNCONFIRMED, entry.status)
    assert_equal({}, entry.facts)
    assert_equal({"type" => "file", "size" => 12, "unique" => "Aa"},
                 entry.candidate_facts)
    assert_equal(entry.candidate_facts, @ftp.last_mlsx_candidates)
    record = entry.source_records.first
    assert_equal("日报.csv", record.pathname)
    assert_equal(" 日报.csv", record.reply_pathname)
  end

  def test_mlst_failed_multiline_trailer_keeps_evidence_but_no_facts
    control(reply(" Type=file;Size=123;Unique=Aa; 日报.csv",
                  code: "550", trailer: "Failure"))
    entry = @ftp.mlst("日报.csv")
    assert_equal(Net::FTP::MLSxEntry::STATUS_UNCONFIRMED, entry.status)
    assert_equal({}, entry.facts)
    assert_equal({"type" => "file", "size" => 123, "unique" => "Aa"},
                 entry.candidate_facts)
    record = entry.source_records.first
    assert_equal("MLST 日报.csv", record.command)
    assert_equal("550", record.code)
    assert_match(/550 Failure/, record.response)
  end

  def test_mlst_failure_without_entry_line_raises
    control(reply(nil, code: "550", trailer: "No such file"))
    assert_raise(Net::FTPPermError) do
      @ftp.mlst("日报.csv")
    end
  end

  def test_mlsd_and_mlst_parser_shapes
    line = "Type=file;Size=7;Modify=20260102030405; foo bar"
    entry = parse(line)
    assert_equal("foo bar", entry.pathname)
    assert_equal("file", entry.facts["type"])
    assert_equal(7, entry.facts["size"])
    assert_equal(Time.utc(2026, 1, 2, 3, 4, 5), entry.facts["modify"])

    leading = parse("Size=0;Unique=Aa;  日报.csv")
    assert_equal(" 日报.csv", leading.pathname)
    assert_equal(0, leading.facts["size"])
    assert_equal(Net::FTP::MLSxEntry::STATUS_SIZE_ZERO, leading.status)

    empty = parse("  日报.csv")
    assert_equal(" 日报.csv", empty.pathname)
    assert_equal({}, empty.facts)
    assert_equal(Net::FTP::MLSxEntry::STATUS_EMPTY_FACTS, empty.status)

    empty_facts_with_indent = parse(" 日报.csv")
    assert_equal("日报.csv", empty_facts_with_indent.pathname)
    assert_equal({}, empty_facts_with_indent.facts)

    normal = parse("Type=file; 日报.csv")
    assert_equal("日报.csv", normal.pathname)
    assert_equal("file", normal.facts["type"])
  end

  def test_mlsd_entries_carry_source_records
    @ftp.singleton_class.class_eval do
      attr_accessor :fake_mlsd_lines
    end
    lines = [
      "Type=file;Size=5;Unique=Aa; 日报.csv",
      "  日报.csv",
    ]
    @ftp.fake_mlsd_lines = lines
    @ftp.define_singleton_method(:retrlines) do |cmd, &block|
      @fake_mlsd_lines.each { |line| block.call(line, true) }
    end
    entries = @ftp.mlsd(".")
    assert_equal(2, entries.size)
    assert_equal("日报.csv", entries[0].pathname)
    assert_equal(" 日报.csv", entries[1].pathname)
    assert_equal(5, entries[0].facts["size"])
    assert_equal({}, entries[1].facts)
    assert_equal("MLSD .", entries[0].sources.first.command)
    assert_equal(Net::FTP::MLSxEntry::STATUS_CONFIRMED,
                 entries[0].sources.first.status)
  end
end
