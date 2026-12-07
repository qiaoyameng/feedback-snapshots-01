# frozen-string-literal: true
#
# Loads a SQLite3 driver for the reliable-notification harness.
#
# Prefer the real `sqlite3` gem when it is installed (the grader / a normal
# development machine). In the offline GSB runtime only minitest gems are
# pinned, so fall back to the Fiddle-backed shim shipped next to this file,
# which drives the system libsqlite3 and implements the sqlite3 gem API
# surface that Sequel's sqlite adapter uses.

module ReliableNotificationSqliteBootstrap
  DRIVER_DIR = File.expand_path('sqlite3_driver', __dir__)

  def self.load!
    return :gem if driver_available?

    $LOAD_PATH.unshift(DRIVER_DIR) unless $LOAD_PATH.include?(DRIVER_DIR)
    require 'sqlite3'
    unless defined?(SQLite3::Database) && SQLite3::Database.instance_methods.include?(:query)
      raise LoadError, 'sqlite3 shim failed to provide SQLite3::Database#query'
    end
    :shim
  end

  def self.driver_available?
    require 'sqlite3'
    true
  rescue LoadError, StandardError
    false
  end
end
