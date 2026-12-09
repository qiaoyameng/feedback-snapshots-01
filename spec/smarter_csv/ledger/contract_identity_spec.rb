# frozen_string_literal: true

require 'spec_helper'

RSpec.describe 'Ledger column identity' do
  let(:ledger) { SmarterCSV::Ledger.new }

  # Old and new contract versions share two same-named columns whose physical
  # order swapped between versions.
  before do
    ledger.register_contract(id: 'C-2', version: 1, columns: [
                             { id: :code_old, name: 'code', type: :identifier },
                             { id: :code_new, name: 'code', type: :identifier },
                             { id: :amount, name: 'amount', type: :amount },
                           ])
    ledger.register_contract(id: 'C-2', version: 2, columns: [
                             { id: :code_new, name: 'code', type: :identifier },
                             { id: :code_old, name: 'code', type: :identifier },
                             { id: :amount, name: 'amount', type: :amount },
                           ])
  end

  it 'resolves same-named columns to their true identities by contract version' do
    csv = "code,code,amount\nA1,B2,10.50\n"
    v1_batch = ledger.receive('C-2', StringIO.new(csv), version: 1, batch_seq: 1)
    v2_batch = ledger.receive('C-2', StringIO.new(csv), version: 2, batch_seq: 1)

    expect(v1_batch.rows.first).to include(code_old: 'A1', code_new: 'B2')
    expect(v2_batch.rows.first).to include(code_new: 'A1', code_old: 'B2')
  end

  it 'lets every batch answer which real column a value came from' do
    batch = ledger.receive('C-2', StringIO.new("code,code,amount\nA1,B2,10.50\n"), version: 1, batch_seq: 7)
    expect(batch.column_identity(0).id).to eq :code_old
    expect(batch.column_identity(1).id).to eq :code_new
    expect(batch.column_identity(:code_new).name).to eq 'code'
    expect(batch.position_of(:code_new)).to eq 1
    expect(batch.contract.version).to eq 1
    expect(batch.source_headers).to eq %w[code code amount]
  end

  it 'raises ColumnIdentityConflict when the physical order belongs to another version' do
    # file laid out for v1 (code_old first), read against v2 expectations
    # with a distinguishable middle column
    ledger.register_contract(id: 'C-3', version: 1, columns: [
                             { id: :a, name: 'alpha', type: :identifier },
                             { id: :b, name: 'beta', type: :identifier },
                           ])
    expect do
      ledger.receive('C-3', StringIO.new("beta,alpha\nB1,A1\n"), batch_seq: 1)
    end.to raise_error(SmarterCSV::Ledger::ColumnIdentityConflict) do |error|
      expect(error.contract_id).to eq 'C-3'
      expect(error.header).to eq 'beta'
      expect(error.position).to eq 0
      expect(error.expected).to eq :a
      expect(error.message).to include('beta')
    end
  end

  it 'raises ColumnIdentityConflict on column count mismatch' do
    expect do
      ledger.receive('C-2', StringIO.new("code,amount\nA1,10.5\n"), version: 1, batch_seq: 1)
    end.to raise_error(SmarterCSV::Ledger::ColumnIdentityConflict)
  end

  it 'raises ColumnIdentityConflict for unknown headers' do
    expect do
      ledger.receive('C-2', StringIO.new("code,code,wat\nA1,B2,10.5\n"), version: 1, batch_seq: 1)
    end.to raise_error(SmarterCSV::Ledger::ColumnIdentityConflict) do |error|
      expect(error.header).to eq 'wat'
    end
  end

  it 'defaults to the highest registered contract version' do
    expect(ledger.contract('C-2').version).to eq 2
  end

  it 'raises UnknownContract for unregistered contracts' do
    expect { ledger.contract('nope') }.to raise_error(SmarterCSV::Ledger::UnknownContract)
    expect { ledger.contract('C-2', version: 99) }.to raise_error(SmarterCSV::Ledger::UnknownContract)
  end

  it 'rejects duplicate column ids within one contract' do
    expect do
      SmarterCSV::Ledger::Contract.new('bad', columns: [
                                         { id: :x, name: 'one', type: :identifier },
                                         { id: :x, name: 'two', type: :identifier },
                                       ])
    end.to raise_error(ArgumentError, /duplicate column ids/)
  end
end
