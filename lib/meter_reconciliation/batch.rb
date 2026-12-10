# frozen_string_literal: true

module MeterReconciliation
  class VersionStore
    attr_reader :current_id, :sequence

    def initialize
      @versions = {}
      @order = []
      @current_id = nil
      @sequence = 0
    end

    def next_id
      format("B%04d", @sequence + 1)
    end

    def publish(version)
      raise DuplicateVersionError, "version #{version.id} already exists" if @versions.key?(version.id)

      @versions[version.id] = version
      @order << version.id
      @current_id = version.id
      @sequence = version.sequence
      version
    end

    def get(version_id)
      @versions[version_id] || raise(UnknownVersionError, "unknown batch version: #{version_id}")
    end

    def find(version_id)
      @versions[version_id]
    end

    def current
      @versions[@current_id]
    end

    def history
      @order.map { |version_id| @versions[version_id] }
    end

    def diff(from_id, to_id)
      get(from_id).diff_against(get(to_id))
    end

    def to_h
      { "current_id" => current_id, "sequence" => sequence, "versions" => history.map(&:to_h) }
    end

    def self.from_h(hash)
      store = new
      (hash["versions"] || []).each do |version_h|
        version = BatchVersion.from_h(version_h)
        store.publish(version)
      end
      store.instance_variable_set(:@current_id, hash["current_id"]) if hash["current_id"]
      store
    end
  end

  class BatchBuilder
    def initialize(ledger)
      @ledger = ledger
    end

    def build(version_id, sequence, kind:, trigger:, parent:, recompute_scope:, input_summary:)
      all_keys = @ledger.group_keys.sort
      scope = recompute_scope.nil? ? all_keys : recompute_scope.map(&:to_s)
      reread_by_group = Hash.new(0)
      reread_by_shift = Hash.new(0)
      applied_correction_ids = []

      groups = all_keys.map do |group_key|
        if scope.include?(group_key)
          events = @ledger.inbox.events_for_group(group_key)
          group = Engine.build_group(group_key, events, @ledger, reread_by_group, reread_by_shift)
          applied_correction_ids.concat(group.applied_correction_ids)
          annotate_changes!(group, parent)
          stamp_version!(group, version_id)
          group
        else
          carried = parent&.group(group_key)
          carried ? carry_forward(carried, version_id) : nil
        end
      end.compact

      replacements = parent ? ReplacementBuilder.build(parent, groups, version_id) : []

      stats = {
        "recomputed_groups" => scope & all_keys,
        "carried_groups" => all_keys - scope,
        "reread_rows_by_group" => reread_by_group,
        "reread_rows_by_shift" => reread_by_shift,
        "reread_total" => reread_by_group.values.sum
      }

      BatchVersion.new(
        id: version_id, sequence: sequence, kind: kind, trigger: trigger,
        created_at: @ledger.now_iso, parent_id: parent&.id, groups: groups,
        replacements: replacements, stats: stats,
        applied_correction_ids: applied_correction_ids.uniq,
        input_summary: input_summary || {}
      )
    end

    private

    def annotate_changes!(group, parent)
      return unless parent

      old_lines = MeterReconciliation.index_by(parent.group(group.group_key)&.lines || [], &:line_key)
      group.lines.each do |line|
        old_line = old_lines[line.line_key]
        line.change =
          if old_line.nil?
            "added"
          elsif old_line.reading != line.reading || old_line.increment != line.increment ||
                old_line.status != line.status
            line.correction_id ? "replaced" : "recomputed"
          else
            "unchanged"
          end
      end
    end

    def stamp_version!(group, version_id)
      group.lines.each { |line| line.version_id = version_id }
    end

    def carry_forward(parent_group, version_id)
      lines = parent_group.lines.map do |line|
        copied = IncrementLine.from_h(line.to_h)
        copied.version_id = version_id
        copied.change = "unchanged"
        copied
      end
      GroupResult.new(
        group_key: parent_group.group_key, device_id: parent_group.device_id,
        cycle_id: parent_group.cycle_id, status: parent_group.status, lines: lines,
        issues: parent_group.issues, credentials: parent_group.credentials,
        reread_rows: 0, applied_correction_ids: parent_group.applied_correction_ids
      )
    end
  end

  class ReplacementBuilder
    def self.build(parent, new_groups, new_version_id)
      new_group_by_key = MeterReconciliation.index_by(new_groups, &:group_key)
      parent_by_key = MeterReconciliation.index_by(parent.lines, &:line_key)

      targets = new_groups.flat_map(&:lines).select do |line|
        line.change == "replaced" && line.correction_id
      end

      targets.map do |target|
        group_key = "#{target.device_id}|#{target.cycle_id}"
        group_lines = new_group_by_key[group_key]&.lines || []
        ordered_keys = group_lines.map(&:line_key)
        target_index = ordered_keys.index(target.line_key) || 0
        follower_keys = group_lines[(target_index + 1)..]
                        .select { |line| line.change == "recomputed" }
                        .map(&:line_key)

        old_target = parent_by_key[target.line_key]
        Replacement.new(
          line_key: target.line_key, device_id: target.device_id, cycle_id: target.cycle_id,
          event_no: target.event_no, correction_id: target.correction_id,
          old_version_id: parent.id, new_version_id: new_version_id, kind: "replaced_reading",
          old_reading: old_target&.reading, new_reading: target.reading,
          old_increment: old_target&.increment, new_increment: target.increment,
          followers: follower_keys
        )
      end
    end
  end
end
