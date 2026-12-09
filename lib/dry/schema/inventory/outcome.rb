# frozen_string_literal: true

module Dry
  module Schema
    module Inventory
      Outcome = Struct.new(:status, :document_id, :revision_id, :item_ids, :event, :replay, keyword_init: true) do
        def accepted?
          status == :accepted
        end

        def duplicate?
          status == :duplicate
        end
      end

      ReplayedProjection = Struct.new(:projection, :stats) do
        def seq
          projection.seq
        end
      end

      RestartOutcome = Struct.new(:applied_events, :stats)

      RebuildOutcome = Struct.new(:replay_stats, :persist_stats)
    end
  end
end
