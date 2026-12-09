# frozen_string_literal: true

module SmarterCSV
  module BoxReconciliation
    # Thrown by witnesses_for when more witnesses are requested than exist.
    class InsufficientWitnesses < SmarterCSV::Error; end

    # The precisely matched box / loose-batch problem.
    #
    # A batch is indivisible: it may only be consumed whole by exactly one box. A box
    # is satisfied only when the batches assigned to it add up to its sealed quantity.
    # Matching is always on (station, actual_spec); display names never participate.
    #
    # The solver reports:
    #
    #   * +allocation+ for the unique allocation when one exists;
    #   * +witnesses+ for up to two genuinely balanced allocations when two exist;
    #   * +diagnosis+ naming the batches and boxes that cannot be honoured together.
    #
    # The result does not depend on input arrival order.
    class Problem
      attr_reader :normalized, :boxes, :batches, :warnings

      def self.from_input(boxes:, batches:, permits: nil, open_permits: false)
        Input.normalize(
          boxes: boxes,
          batches: batches,
          permits: permits || [],
          open_permits: permits.nil? || open_permits
        )
      end

      def initialize(boxes:, batches:, permits: nil, open_permits: false, normalized: nil)
        @normalized = normalized || self.class.from_input(
          boxes: boxes, batches: batches, permits: permits, open_permits: open_permits
        )
        @boxes = @normalized.boxes
        @batches = @normalized.batches
        @permits = @normalized.permits
        @open_permits = @normalized.open_permits
        @warnings = @normalized.warnings
        @witnesses = nil
      end

      def boxes_by_no
        @boxes_by_no ||= @boxes.to_h { |box| [box.box_no, box] }
      end

      def batches_by_id
        @batches_by_id ||= @batches.to_h { |batch| [batch.batch_id, batch] }
      end

      def batches_by_spec
        @batches_by_spec ||= @batches.group_by { |batch| [batch.station, batch.actual_spec] }
      end

      def permitted_by_box
        @permitted_by_box ||= @permits.group_by(&:box_no).transform_values do |permits|
          permits.filter_map { |permit| batches_by_id[permit.batch_id] }.sort_by(&:batch_id)
        end
      end

      def permitted_by_batch
        @permitted_by_batch ||= @permits.group_by(&:batch_id).transform_values do |permits|
          permits.map(&:box_no).sort
        end
      end

      def permit?(box_no, batch_id)
        return true if @open_permits

        @permit_keys ||= @permits.to_h { |permit| [permit.key, true] }
        @permit_keys.key?([box_no, batch_id])
      end

      # See Outcome and Diagnosis for the two possible result shapes.
      def result
        found = witnesses
        if found.empty?
          Diagnosis.new(problem: self, diagnosis: diagnose)
        else
          Outcome.new(problem: self, witnesses: found)
        end
      end

      def allocation
        result.allocation
      end

      def witnesses
        @witnesses ||= enumerate_witnesses(2)
      end

      def witnesses_for(count = 2)
        found = enumerate_witnesses(count)
        if found.length < count
          raise InsufficientWitnesses, "requested #{count} witnesses, found #{found.length}"
        end

        found
      end

      # The range of boxes / batches that a station-level permit change can touch.
      def scope_for_station(station)
        Scope.new(
          boxes: @boxes.select { |box| box.station == station }.map(&:box_no),
          batches: @batches.select { |batch| batch.station == station }.map(&:batch_id)
        )
      end

      def to_h
        {
          boxes: @boxes.map(&:to_h),
          batches: @batches.map(&:to_h),
          permits: @permits.map(&:key),
          open_permits: @open_permits,
          warnings: @warnings
        }
      end

      private

      # Exact cover via an explicit-stack DFS. Every batch is used exactly once, so a
      # complete path is a balanced allocation. The search stops after +limit+ found,
      # so asking for two witnesses is cheap. Iteration order is sorted, so the
      # outcome is independent of arrival order.
      def enumerate_witnesses(limit)
        @witness_cache ||= {}
        return @witness_cache[limit].dup if @witness_cache.key?(limit)

        @witness_cache[limit] = solve(limit)
      end

      def solve(limit)
        @found = []
        return @found unless totals_match?

        @boxes_sorted = @boxes.sort_by do |box|
          [candidate_batches(box).length, box.box_no.to_s, box.station.to_s]
        end
        @assignments = Array.new(@boxes_sorted.length) { [] }

        enumerate_boxes(limit)
        @found
      end

      # Exact cover requires the total pieces of each (station, actual_spec) group to
      # equal the total sealed capacity of that group. Checking this first turns many
      # hopeless large sets into an immediate diagnosis instead of a long search.
      def totals_match?
        box_capacity = Hash.new(0)
        @boxes.each { |box| box_capacity[[box.station, box.actual_spec]] += box.sealed_quantity }
        batch_pieces = Hash.new(0)
        @batches.each { |batch| batch_pieces[[batch.station, batch.actual_spec]] += batch.pieces }
        box_capacity.keys.sort == batch_pieces.keys.sort &&
          box_capacity.all? { |key, total| batch_pieces[key] == total }
      end

      # Explicit-stack DFS over boxes. Each frame carries a *path* of the batch ids
      # chosen at every box so far, plus the count of batches consumed so far. When a
      # box has only one way to fill itself in the current branch (the common case for
      # a large archive), that move is committed in place instead of being pushed as a
      # choice point, which keeps a store with one batch per box linear.
      def enumerate_boxes(limit)
        stack = [{ index: 0, count: 0, choices: nil, choice_index: 0, path: {}, used: {} }]

        until stack.empty?
          frame = stack.pop

          if frame[:index] == @boxes_sorted.length
            next unless frame[:count] == @batches.length

            @assignments = @boxes_sorted.each_with_index.map do |_box, index|
              (frame[:path][index] || []).sort
            end
            witness = build_witness
            @found << witness if witness.balanced?
            next
          end

          if frame[:choices].nil?
            box = @boxes_sorted[frame[:index]]
            frame[:choices] = fill_subsets(box, frame[:used])
            frame[:choice_index] = 0
          end

          # Commit a forced single choice and advance without a choice point.
          if frame[:choices].length == 1
            subset = frame[:choices].first
            subset.each { |batch| frame[:used][batch.batch_id] = true }
            frame[:count] += subset.length
            frame[:path] = frame[:path].merge(frame[:index] => subset.map(&:batch_id))
            frame[:index] += 1
            frame[:choices] = nil
            frame[:choice_index] = 0
            stack << frame
            next
          end

          next if frame[:choice_index] >= frame[:choices].length

          subset = frame[:choices][frame[:choice_index]]
          frame[:choice_index] += 1
          stack << frame.dup

          new_used = frame[:used].dup
          subset.each { |batch| new_used[batch.batch_id] = true }
          new_path = frame[:path].merge(frame[:index] => subset.map(&:batch_id))
          stack << {
            index: frame[:index] + 1,
            count: frame[:count] + subset.length,
            choices: nil,
            choice_index: 0,
            path: new_path,
            used: new_used
          }

          break if @found.length >= limit
        end
      end

      # Every available subset of the box's candidates that exactly fills it.
      def fill_subsets(box, used)
        candidates = candidate_batches(box).reject { |batch| used.key?(batch.batch_id) }
        subsets = []
        stack = [{ position: 0, remaining: box.sealed_quantity, chosen: [] }]

        until stack.empty?
          frame = stack.pop
          if frame[:remaining].zero?
            subsets << frame[:chosen]
            next
          end

          frame[:position].upto(candidates.length - 1) do |position|
            batch = candidates[position]
            next if batch.pieces > frame[:remaining]

            stack << {
              position: position + 1,
              remaining: frame[:remaining] - batch.pieces,
              chosen: frame[:chosen] + [batch]
            }
          end
        end
        subsets
      end

      def candidate_batches(box)
        @candidates ||= {}
        @candidates[[box.box_no, box.station, box.actual_spec]] ||=
          if @open_permits
            batches_by_spec[[box.station, box.actual_spec]] || []
          else
            (permitted_by_box[box.box_no] || []).select do |batch|
              batch.station == box.station && batch.actual_spec == box.actual_spec
            end
          end
      end

      def build_witness
        allocations = @boxes_sorted.each_with_index.map do |box, index|
          batch_ids = @assignments[index].sort
          pieces = batch_ids.sum { |batch_id| batches_by_id[batch_id].pieces }
          Allocation.new(box_no: box.box_no, batch_ids: batch_ids, pieces: pieces)
        end
        Witness.new(allocations: allocations, problem: self)
      end

      def diagnose
        box_kinds = @boxes.group_by { |box| [box.station, box.actual_spec, box.sealed_quantity] }
        batch_kinds = batches_by_spec

        unserviceable = box_kinds.keys.reject do |station, spec, quantity|
          batch_kinds.key?([station, spec]) &&
            batch_kinds[[station, spec]].sum(&:pieces) >= quantity
        end.map do |station, spec, quantity|
          { station: station, actual_spec: spec, sealed_quantity: quantity, reason: :no_matching_batch }
        end

        # A box can also be starved even when matching batches exist: for example both
        # batches are permitted into the same box, leaving the second box with none.
        permitted_for_box = @boxes.select do |box|
          next false if @open_permits

          (permitted_by_box[box.box_no] || []).any? do |batch|
            batch.station == box.station && batch.actual_spec == box.actual_spec &&
              batch.pieces <= box.sealed_quantity
          end
        end
        no_permitted_batches = (@boxes - permitted_for_box).map do |box|
          { box_no: box.box_no, station: box.station, actual_spec: box.actual_spec, reason: :no_permitted_batch }
        end
        unserviceable.concat(no_permitted_batches)

        box_pieces_by_spec = Hash.new(0)
        @boxes.each do |box|
          box_pieces_by_spec[[box.station, box.actual_spec]] += box.sealed_quantity
        end

        unplaceable = @batches.reject do |batch|
          next false if @open_permits

          (permitted_by_batch[batch.batch_id] || []).any? do |box_no|
            box = boxes_by_no[box_no]
            box && box.station == batch.station && box.actual_spec == batch.actual_spec &&
              box.sealed_quantity >= batch.pieces
          end
        end.map do |batch|
          { batch_id: batch.batch_id, station: batch.station, actual_spec: batch.actual_spec, pieces: batch.pieces, reason: :no_permitted_box }
        end

        quantity_mismatch = []
        box_pieces_by_spec.each do |(station, spec), capacity|
          total = batch_kinds.fetch([station, spec], []).sum(&:pieces)
          next if total == capacity

          quantity_mismatch << {
            station: station,
            actual_spec: spec,
            box_pieces: capacity,
            batch_pieces: total,
            reason: :quantity_mismatch
          }
        end
        batch_kinds.each do |(station, spec), batches|
          next if box_pieces_by_spec.key?([station, spec])

          quantity_mismatch << {
            station: station,
            actual_spec: spec,
            box_pieces: 0,
            batch_pieces: batches.sum(&:pieces),
            reason: :quantity_mismatch
          }
        end

        {
          message: 'no joint allocation exists',
          boxes: @boxes.map(&:box_no),
          batches: @batches.map(&:batch_id),
          unserviceable_boxes: unserviceable,
          unplaceable_batches: unplaceable,
          quantity_mismatch: quantity_mismatch
        }
      end
    end

    # A convenience wrapper around a station-scoped recheck.
    class Scope
      attr_reader :boxes, :batches

      def initialize(boxes:, batches:)
        @boxes = boxes.sort
        @batches = batches.sort
        freeze
      end

      def to_h
        { boxes: boxes, batches: batches }
      end
    end
  end
end
