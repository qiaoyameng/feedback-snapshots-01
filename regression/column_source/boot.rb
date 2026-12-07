# frozen_string_literal: true

# Bootstraps the reusable column-source regression:
#   * puts the repository's own `lib/` on the load path so the workspace
#     Sequel is used (no installed sequel gem required);
#   * loads the real `sqlite3` gem when available, otherwise installs the
#     small load shim so Sequel's SQLite adapter classes (and therefore the
#     exact SQLite SQL dialect) are available for Dataset#sql generation;
#   * requires the tracer, the real-SQLite read-back gateway and the
#     settlement scenario engine.
#
# Real query execution never depends on the shim: `SqliteGateway` drives the
# system SQLite engine through the `sqlite3` CLI (or the sqlite3 gem path if
# a future backend is added).

require "pathname"

module ColumnSourceRegression
  REGRESSION_DIR = Pathname.new(__dir__).cleanpath
  REPO_ROOT = REGRESSION_DIR.parent.parent.cleanpath
  SUPPORT_DIR = REGRESSION_DIR
end

repo_lib = ColumnSourceRegression::REPO_ROOT.join("lib").to_s
$LOAD_PATH.unshift(repo_lib) unless $LOAD_PATH.include?(repo_lib)

begin
  require "sqlite3"
  ColumnSourceRegression::SQLITE_DRIVER = :gem
rescue LoadError
  shim_dir = ColumnSourceRegression::REGRESSION_DIR.join("sqlite3_shim").to_s
  $LOAD_PATH.unshift(shim_dir)
  require "sqlite3"
  ColumnSourceRegression::SQLITE_DRIVER = :load_shim
end

require "sequel"
require "sequel/adapters/sqlite"

require "json"
require "open3"
require "fileutils"
require "date"

require_relative "sqlite_readback"
require_relative "column_source_tracer"
require_relative "settlement_scenario"
