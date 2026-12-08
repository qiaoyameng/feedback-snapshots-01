# frozen_string_literal: true

require "json"

module Backfill
  # The duty log of the backfill job. Every stage writes the same SUCCESS
  # marker, which is exactly why it cannot decide which entry still counts:
  # a hook SUCCESS may have no storage behind it, a store SUCCESS may have
  # lost its confirmation, and a confirm SUCCESS may belong to a transaction
  # that was rolled back later. The diagnostic never reads this log.
  class JobLog
    def initialize(path)
      @io = File.open(path, "a")
      @io.sync = true
      @tick = 0
    end

    def success(stage:, reg:, worker:)
      @tick += 1
      @io.puts(JSON.generate(status: "SUCCESS", stage: stage, reg: reg, worker: worker, ts: @tick))
    end

    def close
      @io.close
    end
  end
end
