# frozen_string_literal: true

# Make the in-repo httparty path gem loadable even when the entry point is
# started with plain `ruby` instead of `bundle exec`.
lib_dir = File.expand_path(__dir__)
$LOAD_PATH.unshift(lib_dir) unless $LOAD_PATH.include?(lib_dir)

require 'httparty'

require_relative 'daily_inventory/codes'
require_relative 'daily_inventory/body_parser'
require_relative 'daily_inventory/evidence'
require_relative 'daily_inventory/transport'
require_relative 'daily_inventory/ledger'
require_relative 'daily_inventory/renderer'
require_relative 'daily_inventory/artifacts'
require_relative 'daily_inventory/scenario'
require_relative 'daily_inventory/runner'
require_relative 'daily_inventory/mock_station'
require_relative 'daily_inventory/cli'

# Daily inventory tracking across regions and dates with old/backup stations.
#
# The three delivery windows are `jia-monday`, `jia-tuesday` and `yi-tuesday`.
# The package preserves the actual request URL and the date declared inside
# each body, books every window exactly once by (region, date), surfaces
# cross-source content conflicts instead of hiding them behind arrival order,
# and writes one independently openable HTML + JSONL history per window.
module DailyInventory
  VERSION = '1.0.0'

  # Runs the canonical story with the deterministic scripted transport.
  # `conflict: false` replays the variant where both genuine 甲周二 copies
  # report identical official content.
  def self.run_story(output_dir, conflict: true)
    config = Scenario.plan_config(conflict: conflict)
    transport = ScriptedTransport.from_config(config)
    Runner.new(config, output_dir, transport: transport).run!
  end

  # Runs the canonical three-window plan against real HTTP stations via
  # HTTParty (e.g. the bundled `daily-inventory mock` server).
  def self.run_live(output_dir, old_base:, backup_base:)
    config = Scenario.live_config(old_base: old_base, backup_base: backup_base)
    Runner.new(config, output_dir, transport: HttpartyTransport.new).run!
  end

  # Runs an arbitrary plan hash (or JSON path) with an injected transport.
  def self.run_plan(config, output_dir, transport: nil)
    Runner.new(config, output_dir, transport: transport).run!
  end
end
