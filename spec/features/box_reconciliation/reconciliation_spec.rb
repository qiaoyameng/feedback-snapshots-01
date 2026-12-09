# frozen_string_literal: true

require 'spec_helper'

describe 'BoxReconciliation' do
  def box(box_no:, spec:, quantity:, receipt_no:, display: nil, station: 'S1', **extra)
    {
      box_no: box_no,
      station: station,
      actual_spec: spec,
      display_name: display || spec,
      sealed_quantity: quantity,
      receipt_no: receipt_no
    }.merge(extra)
  end

  def batch(batch_id:, spec:, pieces:, station: 'S1', display: nil, **extra)
    {
      batch_id: batch_id,
      station: station,
      actual_spec: spec,
      display_name: display || spec,
      pieces: pieces
    }.merge(extra)
  end

  describe 'display-name collision' do
    it 'does not bridge two different specs that share one display abbreviation' do
      boxes = [
        box(box_no: 'B1', spec: 'SPEC-A/10', quantity: 2, receipt_no: 'R1', display: 'A10'),
        box(box_no: 'B2', spec: 'SPEC-B/10', quantity: 2, receipt_no: 'R2', display: 'A10')
      ]
      batches = [
        batch(batch_id: 'L1', spec: 'SPEC-A/10', pieces: 2, display: 'A10'),
        batch(batch_id: 'L2', spec: 'SPEC-B/10', pieces: 2, display: 'A10')
      ]

      result = SmarterCSV::BoxReconciliation.problem(boxes: boxes, batches: batches).result
      expect(result.status).to eq :unique
      expect(result.allocation.batch_ids_for('B1')).to eq ['L1']
      expect(result.allocation.batch_ids_for('B2')).to eq ['L2']
    end

    it 'reports unreconcilable when the only same-name batch has the wrong spec' do
      boxes = [box(box_no: 'B1', spec: 'SPEC-A/10', quantity: 2, receipt_no: 'R1', display: 'A10')]
      batches = [batch(batch_id: 'L1', spec: 'SPEC-B/10', pieces: 2, display: 'A10')]

      result = SmarterCSV::BoxReconciliation.problem(boxes: boxes, batches: batches).result
      expect(result.status).to eq :unreconcilable
      expect(result.unserviceable_boxes).to include(hash_including(station: 'S1', actual_spec: 'SPEC-A/10'))
      expect(result.unplaceable_batches).to include(hash_including(batch_id: 'L1', actual_spec: 'SPEC-B/10'))
    end
  end

  describe 'indivisible batches' do
    it 'accepts a single batch that exactly fills a box' do
      boxes = [box(box_no: 'B1', spec: 'X', quantity: 2, receipt_no: 'R1')]
      batches = [batch(batch_id: 'L1', spec: 'X', pieces: 2)]
      result = SmarterCSV::BoxReconciliation.problem(boxes: boxes, batches: batches).result
      expect(result.status).to eq :unique
      expect(result.allocation.batch_ids_for('B1')).to eq ['L1']
    end

    it 'does not split one batch across two boxes' do
      boxes = [
        box(box_no: 'B1', spec: 'X', quantity: 1, receipt_no: 'R1'),
        box(box_no: 'B2', spec: 'X', quantity: 1, receipt_no: 'R2')
      ]
      batches = [batch(batch_id: 'L1', spec: 'X', pieces: 2)]
      result = SmarterCSV::BoxReconciliation.problem(boxes: boxes, batches: batches).result
      expect(result.status).to eq :unreconcilable
      expect(result.unplaceable_batches).to include(hash_including(batch_id: 'L1', reason: :no_permitted_box))
    end

    it 'rejects a batch larger than any box' do
      boxes = [box(box_no: 'B1', spec: 'X', quantity: 2, receipt_no: 'R1')]
      batches = [batch(batch_id: 'L1', spec: 'X', pieces: 4)]
      result = SmarterCSV::BoxReconciliation.problem(boxes: boxes, batches: batches).result
      expect(result.status).to eq :unreconcilable
      expect(result.unplaceable_batches.map { |item| item[:batch_id] }).to eq ['L1']
    end
  end

  describe 'ambiguity' do
    it 'exposes two genuinely balanced allocations for two 2-piece boxes and two 2-piece batches' do
      boxes = [
        box(box_no: 'B1', spec: 'X', quantity: 2, receipt_no: 'R1'),
        box(box_no: 'B2', spec: 'X', quantity: 2, receipt_no: 'R2')
      ]
      batches = [
        batch(batch_id: 'L1', spec: 'X', pieces: 2),
        batch(batch_id: 'L2', spec: 'X', pieces: 2)
      ]
      result = SmarterCSV::BoxReconciliation.problem(boxes: boxes, batches: batches, open_permits: true).result
      expect(result.status).to eq :ambiguous
      expect(result.witnesses.length).to eq 2
      expect(result.witnesses.map { |witness| witness.batch_ids_for('B1') }.sort).to eq [['L1'], ['L2']]
      expect(result.witnesses.all?(&:balanced?)).to be true
    end

    it 'reports the unique allocation when only one batch is permitted into one box' do
      boxes = [
        box(box_no: 'B1', spec: 'X', quantity: 2, receipt_no: 'R1'),
        box(box_no: 'B2', spec: 'X', quantity: 2, receipt_no: 'R2')
      ]
      batches = [
        batch(batch_id: 'L1', spec: 'X', pieces: 2),
        batch(batch_id: 'L2', spec: 'X', pieces: 2)
      ]
      permits = [
        { box_no: 'B1', batch_id: 'L1', station: 'S1' },
        { box_no: 'B2', batch_id: 'L2', station: 'S1' }
      ]
      result = SmarterCSV::BoxReconciliation.problem(boxes: boxes, batches: batches, permits: permits).result
      expect(result.status).to eq :unique
      expect(result.allocation.batch_ids_for('B1')).to eq ['L1']
      expect(result.allocation.batch_ids_for('B2')).to eq ['L2']
    end

    it 'cannot complete the full set when both batches are permitted into only one box' do
      boxes = [
        box(box_no: 'B1', spec: 'X', quantity: 2, receipt_no: 'R1'),
        box(box_no: 'B2', spec: 'X', quantity: 2, receipt_no: 'R2')
      ]
      batches = [
        batch(batch_id: 'L1', spec: 'X', pieces: 2),
        batch(batch_id: 'L2', spec: 'X', pieces: 2)
      ]
      permits = [
        { box_no: 'B1', batch_id: 'L1', station: 'S1' },
        { box_no: 'B1', batch_id: 'L2', station: 'S1' }
      ]
      result = SmarterCSV::BoxReconciliation.problem(boxes: boxes, batches: batches, permits: permits).result
      expect(result.status).to eq :unreconcilable
      expect(result.unserviceable_boxes).to include(hash_including(box_no: 'B2', reason: :no_permitted_batch))
      expect(result.batches).to contain_exactly('L1', 'L2')
      expect(result.boxes).to contain_exactly('B1', 'B2')
    end
  end

  describe 'no solution diagnosis' do
    it 'names a quantity mismatch even when every batch has a permitted box' do
      boxes = [box(box_no: 'B1', spec: 'X', quantity: 3, receipt_no: 'R1')]
      batches = [batch(batch_id: 'L1', spec: 'X', pieces: 2)]
      result = SmarterCSV::BoxReconciliation.problem(boxes: boxes, batches: batches).result
      expect(result.status).to eq :unreconcilable
      expect(result.quantity_mismatch).to include(hash_including(station: 'S1', actual_spec: 'X', box_pieces: 3, batch_pieces: 2))
      expect(result.boxes).to eq ['B1']
      expect(result.batches).to eq ['L1']
    end

    it 'does not mistake two stations with the same spec for a cross-station pool' do
      boxes = [box(box_no: 'B1', spec: 'X', quantity: 2, receipt_no: 'R1', station: 'S1')]
      batches = [batch(batch_id: 'L1', spec: 'X', pieces: 2, station: 'S2')]
      result = SmarterCSV::BoxReconciliation.problem(boxes: boxes, batches: batches).result
      expect(result.status).to eq :unreconcilable
      expect(result.unserviceable_boxes).to include(hash_including(station: 'S1'))
      expect(result.unplaceable_batches).to include(hash_including(batch_id: 'L1', station: 'S2'))
    end
  end
end
