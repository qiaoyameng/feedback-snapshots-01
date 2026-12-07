#!/usr/bin/env ruby
# frozen_string_literal: true

# Standalone continuation worker: opens the versioned database in a fresh
# process/connection and resumes a page from an opaque cursor credential.
#
# Usage: ruby resume_worker.rb <database_path> <cursor_token> [page_size]
# Prints one JSON page object to stdout. Used by acceptance_test.rb to prove
# the cursor pins the same snapshot across connections AND processes.

REPO_ROOT = File.expand_path('../..', __dir__)
$LOAD_PATH.unshift(File.join(REPO_ROOT, 'lib')) unless $LOAD_PATH.include?(File.join(REPO_ROOT, 'lib'))

begin
  require 'sqlite3'
rescue LoadError
  $LOAD_PATH.unshift(File.join(__dir__, 'driver_shim'))
  require 'sqlite3'
end

require 'json'
require_relative '../lib/ticket_feed'

db_path, cursor_token, page_size = ARGV
raise 'usage: resume_worker.rb <database_path> <cursor_token> [page_size]' unless db_path && cursor_token

db = Sequel.connect("sqlite://#{db_path}")
feed = TicketFeed::Feed.new(db)
page = feed.page(cursor: cursor_token, page_size: (page_size || TicketFeed::DEFAULT_PAGE_SIZE).to_i)
puts JSON.generate(page)
db.disconnect
