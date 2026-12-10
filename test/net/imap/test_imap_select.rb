# frozen_string_literal: true

require "net/imap"
require "test/unit"
require_relative "fake_server"

class IMAPSelectTest < Net::IMAP::TestCase
  include Net::IMAP::FakeServer::TestHelper

  test "#select with condstore" do
    with_fake_server do |server, imap|
      imap.select "inbox", condstore: true
      assert_equal("RUBY0001 SELECT inbox (CONDSTORE)",
                   server.commands.pop.raw.strip)
    end
  end

  test "#examine with condstore" do
    with_fake_server do |server, imap|
      imap.examine "inbox", condstore: true
      assert_equal("RUBY0001 EXAMINE inbox (CONDSTORE)",
                   server.commands.pop.raw.strip)
    end
  end

  test "#select with qresync true enables condstore" do
    with_fake_server do |server, imap|
      imap.select "inbox", qresync: true
      assert_equal("RUBY0001 SELECT inbox (CONDSTORE QRESYNC)",
                   server.commands.pop.raw.strip)
    end
  end

  test "#select with qresync parameters" do
    with_fake_server do |server, imap|
      imap.select "inbox",
                  qresync: {uidvalidity: 3857529045, modseq: 8,
                            known_uids: "1:102"}
      assert_equal(
        "RUBY0001 SELECT inbox " \
        "(CONDSTORE QRESYNC 3857529045 8 1:102)",
        server.commands.pop.raw.strip
      )
    end
  end

  test "#select with qresync parameters and condstore" do
    with_fake_server do |server, imap|
      imap.select "inbox", condstore: true,
                  qresync: {uidvalidity: 3857529045, modseq: 8}
      assert_equal(
        "RUBY0001 SELECT inbox " \
        "(CONDSTORE QRESYNC 3857529045 8)",
        server.commands.pop.raw.strip
      )
    end
  end

  test "#select with matching uidvalidity succeeds" do
    with_fake_server select: "inbox" do |server, imap|
      server.commands.pop
      imap.select "inbox", qresync: {uidvalidity: 3857529045, modseq: 8}
      cmd = server.commands.pop
      assert_equal "SELECT", cmd.name
      assert_equal 3857529045, imap.selected_uidvalidity
    end
  end

  test "#select raises UIDValidityMismatchError on changed uidvalidity" do
    with_fake_server select: "inbox" do |server, imap|
      server.commands.pop
      error = assert_raise(Net::IMAP::UIDValidityMismatchError) do
        imap.select "inbox", qresync: {uidvalidity: 777, modseq: 8}
      end
      assert_equal 777, error.expected
      assert_equal 3857529045, error.actual
      # the server did select the mailbox, so its state must be recorded
      assert imap.connection_state.selected?
      assert_equal 3857529045, imap.selected_uidvalidity
    end
  end

  test "#selected_uidvalidity is nil when nothing is selected" do
    with_fake_server do |server, imap|
      assert_nil imap.selected_uidvalidity
      imap.select "inbox"
      assert_equal 3857529045, imap.selected_uidvalidity
      imap.unselect
      assert_nil imap.selected_uidvalidity
    end
  end

  test "#select rejects known_uids without uidvalidity" do
    assert_raise(ArgumentError) do
      select_modifiers(qresync: {known_uids: "1:5"})
    end
  end

  test "#select rejects uidvalidity without modseq" do
    assert_raise(ArgumentError) do
      select_modifiers(qresync: {uidvalidity: 1})
    end
  end

  test "#select ignores qresync: false" do
    with_fake_server do |server, imap|
      imap.select "inbox", qresync: false
      assert_equal("RUBY0001 SELECT inbox", server.commands.pop.raw.strip)
      imap.select "inbox", condstore: true, qresync: false
      assert_equal("RUBY0002 SELECT inbox (CONDSTORE)",
                   server.commands.pop.raw.strip)
    end
  end

  private

  # Builds SELECT arguments without a server connection.
  def select_modifiers(**kwargs)
    imap = Net::IMAP.allocate
    imap.__send__(:select_modifiers, **kwargs)
  end
end
