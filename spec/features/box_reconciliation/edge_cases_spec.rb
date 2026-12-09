# frozen_string_literal: true

require 'spec_helper'

describe 'BoxReconciliation edge cases' do
  def box(box_no:, spec:, quantity:, receipt_no:, station: 'S1')
    { box_no: box_no, station: station, actual_spec: spec, sealed_quantity: quantity, receipt_no: receipt_no }
  end

  def batch(batch_id:, spec:, pieces:, station: 'S1')
    { batch_id: batch_id, station: station, actual_spec: spec, pieces: pieces }
  end

  it 'does not assign the same batch twice when two boxes compete for it' do
    boxes = [
      box(box_no: 'B1', spec: 'X', quantity: 2, receipt_no: 'R1'),
      box(box_no: 'B2', spec: 'X', quantity: 2, receipt_no: 'R2')
    ]
    batches = [batch(batch_id: 'L1', spec: 'X', pieces: 2)]

    result = SmarterCSV::BoxReconciliation.problem(boxes: boxes, batches: batches).result
    expect(result.status).to eq :unreconcilable
    expect(result.unserviceable_boxes).to include(hash_including(box_no: 'B1'), hash_including(box_no: 'B2'))
  end

  it 'raises when more witnesses are requested than can exist' do
    boxes = [box(box_no: 'B1', spec: 'X', quantity: 2, receipt_no: 'R1')]
    batches = [batch(batch_id: 'L1', spec: 'X', pieces: 2)]
    problem = SmarterCSV::BoxReconciliation.problem(boxes: boxes, batches: batches)

    expect { problem.witnesses_for(2) }.to raise_error(SmarterCSV::BoxReconciliation::InsufficientWitnesses, /found 1/)
  end

  it 'enumerates two of the six permutations for three interchangeable boxes' do
    boxes = [
      box(box_no: 'B1', spec: 'X', quantity: 2, receipt_no: 'R1'),
      box(box_no: 'B2', spec: 'X', quantity: 2, receipt_no: 'R2'),
      box(box_no: 'B3', spec: 'X', quantity: 2, receipt_no: 'R3')
    ]
    batches = [
      batch(batch_id: 'L1', spec: 'X', pieces: 2),
      batch(batch_id: 'L2', spec: 'X', pieces: 2),
      batch(batch_id: 'L3', spec: 'X', pieces: 2)
    ]
    problem = SmarterCSV::BoxReconciliation.problem(boxes: boxes, batches: batches, open_permits: true)

    expect(problem.result.status).to eq :ambiguous
    expect(problem.witnesses_for(2).length).to eq 2
    fingerprints = problem.witnesses.map do |witness|
      witness.allocations.map { |alloc| [alloc.box_no, alloc.batch_ids] }.sort
    end
    expect(fingerprints.uniq.length).to eq 2
    expect { problem.witnesses_for(7) }.to raise_error(SmarterCSV::BoxReconciliation::InsufficientWitnesses)
  end

  it 'accepts a mixed batch that fills a box only when the whole batch fits' do
    boxes = [box(box_no: 'B1', spec: 'X', quantity: 4, receipt_no: 'R1')]
    batches = [
      batch(batch_id: 'L1', spec: 'X', pieces: 1),
      batch(batch_id: 'L2', spec: 'X', pieces: 3)
    ]
    result = SmarterCSV::BoxReconciliation.problem(boxes: boxes, batches: batches).result
    expect(result.status).to eq :unique
    expect(result.allocation.batch_ids_for('B1')).to contain_exactly('L1', 'L2')
    expect(result.allocation.pieces_for('B1')).to eq 4
  end

  it 'does not use an oversized batch, but a leftover batch makes the set unreconcilable' do
    boxes = [box(box_no: 'B1', spec: 'X', quantity: 4, receipt_no: 'R1')]
    batches = [
      batch(batch_id: 'L1', spec: 'X', pieces: 5),
      batch(batch_id: 'L2', spec: 'X', pieces: 4)
    ]
    problem = SmarterCSV::BoxReconciliation.problem(boxes: boxes, batches: batches)
    result = problem.result

    expect(result.status).to eq :unreconcilable
    expect(result.unplaceable_batches).to include(hash_including(batch_id: 'L1'))
    expect(problem.witnesses).to be_empty
  end

  it 'scopes a station recheck to that station only even when another station is much larger' do
    large_boxes = (1..500).map { |idx| box(box_no: "BIG#{idx}", spec: 'X', quantity: 2, receipt_no: "BR#{idx}", station: 'BIG') }
    large_batches = (1..500).map { |idx| batch(batch_id: "BL#{idx}", spec: 'X', pieces: 2, station: 'BIG') }
    large_permits = (1..500).map { |idx| { box_no: "BIG#{idx}", batch_id: "BL#{idx}", station: 'BIG' } }

    problem = SmarterCSV::BoxReconciliation.problem(
      boxes: large_boxes + [box(box_no: 'B1', spec: 'Y', quantity: 2, receipt_no: 'R1', station: 'S1')],
      batches: large_batches + [batch(batch_id: 'L1', spec: 'Y', pieces: 2, station: 'S1')],
      permits: large_permits + [{ box_no: 'B1', batch_id: 'L1', station: 'S1' }]
    )

    scope = problem.scope_for_station('S1')
    expect(scope.boxes).to eq ['B1']
    expect(scope.batches).to eq ['L1']
    expect(problem.result.status).to eq :unique
    expect(problem.result.allocation.batch_ids_for('BIG1')).to eq ['BL1']
  end

  it 'diagnoses a large hopeless store without searching every combination' do
    boxes = (1..4_000).map do |idx|
      { box_no: "B#{idx}", station: "S#{idx % 40}", actual_spec: 'X', sealed_quantity: 2, receipt_no: "R#{idx}" }
    end
    batches = (1..4_000).map do |idx|
      { batch_id: "L#{idx}", station: "S#{idx % 40}", actual_spec: 'X', pieces: 2 }
    end
    batches << { batch_id: 'ODD', station: 'S0', actual_spec: 'X', pieces: 1 }

    result = SmarterCSV::BoxReconciliation.problem(boxes: boxes, batches: batches).result
    expect(result.status).to eq :unreconcilable
    expect(result.quantity_mismatch.map { |item| item[:station] }).to include 'S0'
  end
end
