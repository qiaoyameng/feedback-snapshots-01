# frozen_string_literal: true

module SmarterCSV
  module BoxReconciliation
    # A physical box, after re-scan / correction readings have been collapsed.
    class Box
      attr_reader :box_no, :station, :actual_spec, :display_name, :sealed_quantity,
                  :receipt_no, :active_receipt_no, :source_receipts,
                  :correction_ticket, :superseded_receipts

      def initialize(box_no:, station:, actual_spec:, display_name:, sealed_quantity:,
                     receipt_no:, active_receipt_no:, source_receipts:,
                     correction_ticket:, superseded_receipts:)
        @box_no = box_no
        @station = station
        @actual_spec = actual_spec
        @display_name = display_name
        @sealed_quantity = sealed_quantity
        @receipt_no = receipt_no
        @active_receipt_no = active_receipt_no
        @source_receipts = source_receipts
        @correction_ticket = correction_ticket
        @superseded_receipts = superseded_receipts
        freeze
      end

      def to_h
        {
          box_no: box_no,
          station: station,
          actual_spec: actual_spec,
          display_name: display_name,
          sealed_quantity: sealed_quantity,
          receipt_no: receipt_no,
          active_receipt_no: active_receipt_no,
          source_receipts: source_receipts,
          correction_ticket: correction_ticket,
          superseded_receipts: superseded_receipts
        }
      end
    end

    # One indivisible lot of loose pieces.
    class Batch
      attr_reader :batch_id, :station, :actual_spec, :display_name, :pieces

      def initialize(batch_id:, station:, actual_spec:, display_name:, pieces:)
        @batch_id = batch_id
        @station = station
        @actual_spec = actual_spec
        @display_name = display_name
        @pieces = pieces
        freeze
      end

      def to_h
        {
          batch_id: batch_id,
          station: station,
          actual_spec: actual_spec,
          display_name: display_name,
          pieces: pieces
        }
      end
    end

    # One permit edge: +batch_id+ may be packed into +box_no+.
    class Permit
      attr_reader :box_no, :batch_id, :station

      def initialize(box_no:, batch_id:, station:)
        @box_no = box_no
        @batch_id = batch_id
        @station = station
        freeze
      end

      def key
        [box_no, batch_id]
      end
    end

    # The result of normalizing raw input. +open_permits+ means every
    # station/spec-compatible batch is allowed into every box.
    class Normalized
      attr_reader :boxes, :batches, :permits, :open_permits, :warnings

      def initialize(boxes:, batches:, permits:, open_permits:, warnings:)
        @boxes = boxes
        @batches = batches
        @permits = permits
        @open_permits = open_permits
        @warnings = warnings
        freeze
      end
    end

    # A single complete allocation. Every box is filled to its sealed quantity,
    # every batch appears exactly once, and no batch is split.
    class Witness
      attr_reader :allocations

      def initialize(allocations:, problem:)
        @allocations = allocations
        @problem = problem
        freeze
      end

      def batch_ids_for(box_no)
        allocation = @allocations.find { |item| item.box_no == box_no }
        allocation ? allocation.batch_ids : []
      end

      def pieces_for(box_no)
        allocation = @allocations.find { |item| item.box_no == box_no }
        allocation ? allocation.pieces : 0
      end

      def allocation_for(box_no)
        @allocations.find { |item| item.box_no == box_no }
      end

      def balanced?
        seen = {}
        allocations.each do |allocation|
          box = @problem.boxes_by_no[allocation.box_no]
          return false unless box
          return false unless allocation.pieces == box.sealed_quantity
          return false if allocation.batch_ids.include?(nil)
          return false unless allocation.batch_ids.uniq.length == allocation.batch_ids.length

          allocation.batch_ids.each do |batch_id|
            return false if seen[batch_id]

            seen[batch_id] = true
            batch = @problem.batches_by_id[batch_id]
            return false unless batch
            return false unless batch.station == box.station
            return false unless batch.actual_spec == box.actual_spec
          end
        end
        seen.length == @problem.batches.length
      end

      def to_h
        {
          boxes: allocations.map(&:to_h),
          balanced: balanced?
        }
      end
    end

    # The batches assigned to one box inside one witness.
    class Allocation
      attr_reader :box_no, :batch_ids, :pieces

      def initialize(box_no:, batch_ids:, pieces:)
        @box_no = box_no
        @batch_ids = batch_ids
        @pieces = pieces
        freeze
      end

      def to_h
        { box_no: box_no, batch_ids: batch_ids, pieces: pieces }
      end
    end
  end
end
