# frozen_string_literal: true

require 'spec_helper'

describe 'BoxReconciliation input normalization' do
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

  def batch(batch_id:, spec:, pieces:, station: 'S1', display: nil)
    {
      batch_id: batch_id,
      station: station,
      actual_spec: spec,
      display_name: display || spec,
      pieces: pieces
    }
  end

  describe 're-scan' do
    it 'collapses a repeated reading of the same receipt to one box' do
      boxes = [
        box(box_no: 'B1', spec: 'X', quantity: 2, receipt_no: 'R1'),
        box(box_no: 'B1', spec: 'X', quantity: 2, receipt_no: 'R1')
      ]
      problem = SmarterCSV::BoxReconciliation.problem(boxes: boxes, batches: [batch(batch_id: 'L1', spec: 'X', pieces: 2)])
      expect(problem.boxes.length).to eq 1
      expect(problem.boxes.first.active_receipt_no).to eq 'R1'
      expect(problem.result.status).to eq :unique
    end

    it 'refuses contradictory readings of one receipt rather than guessing' do
      boxes = [
        box(box_no: 'B1', spec: 'X', quantity: 2, receipt_no: 'R1'),
        box(box_no: 'B1', spec: 'Y', quantity: 2, receipt_no: 'R1')
      ]
      expect do
        SmarterCSV::BoxReconciliation.problem(boxes: boxes, batches: [])
      end.to raise_error(SmarterCSV::BoxReconciliation::InputError, /contradictory/)
    end
  end

  describe 'formal correction' do
    it 'lets a signed correction supersede the original receipt' do
      boxes = [
        box(box_no: 'B1', spec: 'X', quantity: 2, receipt_no: 'R1'),
        box(box_no: 'B1', spec: 'X', quantity: 3, receipt_no: 'R2', correction_ticket: 'C1')
      ]
      problem = SmarterCSV::BoxReconciliation.problem(boxes: boxes, batches: [batch(batch_id: 'L1', spec: 'X', pieces: 3)])
      expect(problem.boxes.first.sealed_quantity).to eq 3
      expect(problem.boxes.first.active_receipt_no).to eq 'R2'
      expect(problem.boxes.first.superseded_receipts).to eq ['R1']
      expect(problem.result.status).to eq :unique
    end

    it 'applies the correction regardless of which record arrived first' do
      original = box(box_no: 'B1', spec: 'X', quantity: 2, receipt_no: 'R1', arrival: 9)
      corrected = box(box_no: 'B1', spec: 'X', quantity: 3, receipt_no: 'R2', correction_ticket: 'C1', arrival: 1)

      [original, corrected].permutation(2).each do |pair|
        problem = SmarterCSV::BoxReconciliation.problem(boxes: pair, batches: [batch(batch_id: 'L1', spec: 'X', pieces: 3)])
        expect(problem.boxes.first.active_receipt_no).to eq 'R2'
      end
    end

    it 'does not accept a correction ticket masquerading as a re-scan' do
      boxes = [
        box(box_no: 'B1', spec: 'X', quantity: 2, receipt_no: 'R1'),
        box(box_no: 'B1', spec: 'X', quantity: 2, receipt_no: 'R2')
      ]
      expect do
        SmarterCSV::BoxReconciliation.problem(boxes: boxes, batches: [])
      end.to raise_error(SmarterCSV::BoxReconciliation::InputError, /multiple receipts/)
    end
  end

  describe 'arrival order independence' do
    it 'returns the same unique allocation for every permutation of inputs' do
      boxes = [
        box(box_no: 'B1', spec: 'X', quantity: 3, receipt_no: 'R1'),
        box(box_no: 'B2', spec: 'Y', quantity: 2, receipt_no: 'R2')
      ]
      batches = [
        batch(batch_id: 'L1', spec: 'X', pieces: 1),
        batch(batch_id: 'L2', spec: 'X', pieces: 2),
        batch(batch_id: 'L3', spec: 'Y', pieces: 2)
      ]
      permits = [
        { box_no: 'B1', batch_id: 'L1', station: 'S1' },
        { box_no: 'B1', batch_id: 'L2', station: 'S1' },
        { box_no: 'B2', batch_id: 'L3', station: 'S1' }
      ]

      fingerprints = boxes.permutation(2).flat_map do |box_pair|
        batches.permutation(3).first(2).map do |batch_triple|
          problem = SmarterCSV::BoxReconciliation.problem(boxes: box_pair, batches: batch_triple, permits: permits)
          result = problem.result
          [result.status, result.allocation.to_h[:boxes].map { |alloc| [alloc[:box_no], alloc[:batch_ids]] }]
        end
      end

      expect(fingerprints.uniq.length).to eq 1
      expect(fingerprints.first.first).to eq :unique
    end

    it 'keeps the witness set identical for every permutation' do
      boxes = [
        box(box_no: 'B1', spec: 'X', quantity: 2, receipt_no: 'R1'),
        box(box_no: 'B2', spec: 'X', quantity: 2, receipt_no: 'R2')
      ]
      batches = [
        batch(batch_id: 'L1', spec: 'X', pieces: 2),
        batch(batch_id: 'L2', spec: 'X', pieces: 2)
      ]

      fingerprints = boxes.permutation(2).flat_map do |pair|
        batches.permutation(2).map do |permuted|
          result = SmarterCSV::BoxReconciliation.problem(boxes: pair, batches: permuted, open_permits: true).result
          result.witnesses.map { |witness| witness.allocations.map { |alloc| [alloc.box_no, alloc.batch_ids] }.sort }.sort
        end
      end

      expect(fingerprints.uniq.length).to eq 1
    end
  end

  describe 'wide archive / station-local re-verification' do
    it 'rebuilds only the station whose permit ticket changed' do
      archive = SmarterCSV::BoxReconciliation.archive

      archive.put_boxes('S1', [box(box_no: 'B1', spec: 'X', quantity: 2, receipt_no: 'R1', station: 'S1')])
      archive.put_batches('S1', [batch(batch_id: 'L1', spec: 'X', pieces: 3, station: 'S1')])
      archive.put_permits('S1', [{ box_no: 'B1', batch_id: 'L1', station: 'S1' }])

      archive.put_boxes('S2', [box(box_no: 'B2', spec: 'Y', quantity: 2, receipt_no: 'R2', station: 'S2')])
      archive.put_batches('S2', [batch(batch_id: 'L2', spec: 'Y', pieces: 2, station: 'S2')])
      archive.put_permits('S2', [{ box_no: 'B2', batch_id: 'L2', station: 'S2' }])

      first = archive.reverify(all: true)
      expect(first.touched).to contain_exactly('S1', 'S2')
      expect(first['S1'].result.status).to eq :unreconcilable
      expect(first['S2'].result.status).to eq :unique

      archive.put_permits('S2', [{ box_no: 'B2', batch_id: 'L2', station: 'S2' }])
      second = archive.reverify
      caches = archive.instance_variable_get(:@problems)

      expect(second.touched).to contain_exactly('S2')
      expect(second['S1']).to equal(first['S1'])
      expect(caches['S1']).to equal(first['S1'])

      archive.put_batches('S2', [batch(batch_id: 'L2', spec: 'Y', pieces: 2, station: 'S2')])
      third = archive.reverify
      expect(third.touched).to contain_exactly('S2')
      expect(third['S1']).to equal(first['S1'])
      expect(third['S1'].result.status).to eq :unreconcilable
      expect(third['S2'].result.status).to eq :unique

      expect(archive.touched_inputs(['S1'])).to contain_exactly(
        [:box, 'B1', 'S1'],
        [:batch, 'L1', 'S1']
      )
    end
  end
end
