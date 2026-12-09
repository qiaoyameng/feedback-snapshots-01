# frozen_string_literal: true

require 'spec_helper'
require 'tmpdir'

RSpec.describe 'Ledger delivery' do
  let(:ledger) { SmarterCSV::Ledger.new }
  let(:counter) { SmarterCSV::Ledger::Endpoint.new(:counter) }
  let(:archive) { SmarterCSV::Ledger::Endpoint.new(:archive) }

  before do
    ledger.register_contract(id: 'C-1', version: 1, columns: [
                             { id: :code_old, name: 'code', type: :identifier },
                             { id: :code_new, name: 'code', type: :identifier },
                             { id: :amount, name: 'amount', type: :amount },
                           ])
    ledger.register_contract(id: 'C-2', version: 1, columns: [
                             { id: :ref, name: 'ref', type: :identifier },
                             { id: :amount, name: 'amount', type: :amount },
                           ])
    ledger.policy.grant(endpoint: :counter, contract: 'C-1', column: :amount, scale: 2, significant_digits: 16)
    ledger.policy.grant(endpoint: :counter, contract: 'C-2', column: :amount, scale: 2, significant_digits: 16)
    ledger.policy.grant(endpoint: :archive, contract: 'C-1', column: :amount, scale: 8)
    ledger.policy.grant(endpoint: :archive, contract: 'C-2', column: :amount, scale: 8)
  end

  it 'delivers one received batch to both the old-precision counter and the new archive' do
    batch = ledger.receive_rows('C-1', [{ code_old: 'A', code_new: 'B', amount: '10.25' }], batch_seq: 1)
    report = ledger.deliver(batch, endpoints: [counter, archive])

    expect(report).to be_ok
    expect(report).to be_delivered_to(:counter)
    expect(report).to be_delivered_to(:archive)
    expect(report.output_for('C-1', :counter)).to include('10.25')
    expect(report.output_for('C-1', :archive)).to include('10.25')
  end

  it 'scopes a rejection to the affected (contract, endpoint) pair only' do
    # C-1 carries an amount the counter cannot represent; C-2 is fine for both.
    batch_c1 = ledger.receive_rows('C-1', [{ code_old: 'A', code_new: 'B', amount: '9007199254740993.25' }], batch_seq: 1)
    batch_c2 = ledger.receive_rows('C-2', [{ ref: 'R', amount: '42.10' }], batch_seq: 1)

    report = ledger.deliver([batch_c1, batch_c2], endpoints: [counter, archive])

    expect(report).not_to be_ok
    rejection = report.rejection_for('C-1', :counter)
    expect(rejection[:error]).to be_a(SmarterCSV::Ledger::UnemittableValueError)
    expect(rejection[:error].column_id).to eq :amount
    expect(rejection[:batch_seq]).to eq 1

    # the same batch still reaches the archive, and C-2 reaches both endpoints
    expect(report).to be_delivered_to(:archive)
    expect(report.output_for('C-1', :archive)).to include('9007199254740993.25')
    expect(report.output_for('C-2', :counter)).to include('42.1')
    expect(report.output_for('C-2', :archive)).to include('42.1')
  end

  it 'keeps endpoint configurations isolated: renaming one identifier never redefines another in the same table' do
    fancy = SmarterCSV::Ledger::Endpoint.new(
      :fancy,
      headers: { ['C-1', :code_new] => 'code_v2' }
    )
    ledger.policy.grant(endpoint: :fancy, contract: 'C-1', column: :amount, scale: 2)
    batch = ledger.receive_rows('C-1', [{ code_old: '00123', code_new: '00456', amount: '1.00' }], batch_seq: 1)

    csv = ledger.emit(batch, fancy)
    expect(csv.lines.first.strip).to eq 'code,code_v2,amount'
    expect(csv).to include('00123,00456,1')

    # the other identifier in the same table keeps its header and its meaning
    plain = SmarterCSV::Ledger::Endpoint.new(:plain)
    ledger.policy.grant(endpoint: :plain, contract: 'C-1', column: :amount, scale: 2)
    plain_csv = ledger.emit(batch, plain)
    expect(plain_csv.lines.first.strip).to eq 'code,code,amount'
    reread = ledger.receive('C-1', StringIO.new(plain_csv), batch_seq: 2)
    expect(reread.rows.first).to include(code_old: '00123', code_new: '00456')
  end

  it 'publish persists delivered outputs and leaves already-published batches readable after a scoped rejection' do
    Dir.mktmpdir do |dir|
      ledger.archive = SmarterCSV::Ledger::Archive.new(dir)

      good = ledger.receive_rows('C-2', [{ ref: 'R1', amount: '10.00' }], batch_seq: 1)
      first = ledger.publish([good], endpoints: [archive])
      expect(first).to be_ok

      bad = ledger.receive_rows('C-1', [{ code_old: 'A', code_new: 'B', amount: '0.005' }], batch_seq: 2)
      second = ledger.publish([bad], endpoints: [counter, archive])
      expect(second).not_to be_ok
      expect(second.rejection_for('C-1', :counter)[:error]).to be_a(SmarterCSV::Ledger::UnemittableValueError)
      # the archive endpoint accepted the batch (0.005 fits scale 8)
      expect(second.output_for('C-1', :archive)).to include('0.005')

      # the previously published batch is still readable, unchanged
      fetched = ledger.archive.fetch('C-2', 1)
      expect(fetched.rows.first[:amount]).to eq BigDecimal('10.00')
      expect(fetched.rows.first[:ref]).to eq 'R1'
    end
  end

  it 'stores the grants in effect at publish time in the manifest' do
    Dir.mktmpdir do |dir|
      ledger.archive = SmarterCSV::Ledger::Archive.new(dir)
      batch = ledger.receive_rows('C-2', [{ ref: 'R1', amount: '10.00' }], batch_seq: 3)
      ledger.publish([batch], endpoints: [archive])

      manifest = ledger.archive.manifest('C-2', 3)
      expect(manifest['contract_id']).to eq 'C-2'
      expect(manifest['endpoint']).to eq 'archive'
      expect(manifest['grants']['amount']['scale']).to eq 8
      expect(manifest['grants']['amount']['effective_batch']).to eq 0
    end
  end
end
