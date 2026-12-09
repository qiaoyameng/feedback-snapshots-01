# frozen_string_literal: true

require 'spec_helper'

RSpec.describe SmarterCSV::Ledger::Emitter do
  let(:ledger) { SmarterCSV::Ledger.new }
  let(:counter) { SmarterCSV::Ledger::Endpoint.new(:counter) } # old float-precision counter
  let(:archive) { SmarterCSV::Ledger::Endpoint.new(:archive) } # new high-precision archive

  before do
    ledger.register_contract(id: 'C-1', version: 1, columns: [
                             { id: :zip, name: 'zip', type: :identifier },
                             { id: :amount, name: 'amount', type: :amount },
                             { id: :qty, name: 'qty', type: :quantity },
                           ])
    # the counter is still on the old float-era precision: 2 decimal places,
    # 16 significant digits
    ledger.policy.grant(endpoint: :counter, contract: 'C-1', column: :amount, scale: 2, significant_digits: 16)
    # the archive may hold full-precision amounts
    ledger.policy.grant(endpoint: :archive, contract: 'C-1', column: :amount, scale: 8)
  end

  def receive_rows(rows, seq: 1)
    ledger.receive_rows('C-1', rows, batch_seq: seq)
  end

  describe 'round-trip stability' do
    it 'reads back equal values for amounts both endpoints can represent' do
      batch = receive_rows([{ zip: '00123', amount: '1234.56', qty: '7' }])
      [counter, archive].each do |endpoint|
        csv = ledger.emit(batch, endpoint)
        first_read = ledger.receive('C-1', StringIO.new(csv), batch_seq: 2)
        second_read = ledger.receive('C-1', StringIO.new(csv), batch_seq: 3)
        expect(first_read.rows).to eq second_read.rows
        expect(second_read.rows.first[:amount]).to eq BigDecimal('1234.56')
        expect(second_read.rows.first[:zip]).to eq '00123'
      end
    end

    it 'round-trips 9007199254740993.25 exactly through the archive endpoint' do
      batch = receive_rows([{ zip: '1', amount: '9007199254740993.25', qty: '1' }])
      csv = ledger.emit(batch, archive)
      expect(csv).to include('9007199254740993.25')
      reread = ledger.receive('C-1', StringIO.new(csv), batch_seq: 2)
      expect(reread.rows.first[:amount]).to eq BigDecimal('9007199254740993.25')
    end
  end

  describe 'genuine cannot-emit conditions' do
    it 'flags the specific column when 0.005 cannot be emitted at 2 decimal places' do
      batch = receive_rows([{ zip: '1', amount: '0.005', qty: '1' }])
      expect { ledger.emit(batch, counter) }.to raise_error(SmarterCSV::Ledger::UnemittableValueError) do |error|
        expect(error.column_id).to eq :amount
        expect(error.column_name).to eq 'amount'
        expect(error.endpoint).to eq :counter
        expect(error.reason).to eq :scale
        expect(error.value).to eq BigDecimal('0.005')
        expect(error.message).to include('amount').and include('0.005')
      end
    end

    it 'flags values exceeding the granted significant digits (old float-era counter)' do
      batch = receive_rows([{ zip: '1', amount: '9007199254740993.25', qty: '1' }])
      expect { ledger.emit(batch, counter) }.to raise_error(SmarterCSV::Ledger::UnemittableValueError) do |error|
        expect(error.reason).to eq :significant_digits
        expect(error.column_id).to eq :amount
      end
    end

    it 'emits the same value fine to the archive endpoint' do
      batch = receive_rows([{ zip: '1', amount: '9007199254740993.25', qty: '1' }])
      expect { ledger.emit(batch, archive) }.not_to raise_error
    end
  end

  describe 'scope' do
    it 'raises ScopeError when the endpoint has no grant for an amount column' do
      stranger = SmarterCSV::Ledger::Endpoint.new(:stranger)
      batch = receive_rows([{ zip: '1', amount: '1.00', qty: '1' }])
      expect { ledger.emit(batch, stranger) }.to raise_error(SmarterCSV::Ledger::ScopeError) do |error|
        expect(error.column_id).to eq :amount
        expect(error.endpoint).to eq :stranger
      end
    end

    it 'raises ScopeError when the contract is outside the endpoint scope' do
      scoped = SmarterCSV::Ledger::Endpoint.new(:scoped, scope: { 'other-contract' => [:amount] })
      batch = receive_rows([{ zip: '1', amount: '1.00', qty: '1' }])
      expect { ledger.emit(batch, scoped) }.to raise_error(SmarterCSV::Ledger::ScopeError)
    end

    it 'emits only the columns inside the endpoint scope' do
      scoped = SmarterCSV::Ledger::Endpoint.new(:scoped, scope: { 'C-1' => %i[zip qty] })
      batch = receive_rows([{ zip: '00123', amount: '0.005', qty: '2' }])
      csv = ledger.emit(batch, scoped)
      expect(csv.lines.first.strip).to eq 'zip,qty'
      expect(csv).to include("00123,2\n")
    end
  end

  describe 'endpoint-specific headers' do
    it 'writes the endpoint’s own header names without affecting the contract' do
      endpoint = SmarterCSV::Ledger::Endpoint.new(
        :localized,
        headers: { ['C-1', :zip] => 'postleitzahl' }
      )
      ledger.policy.grant(endpoint: :localized, contract: 'C-1', column: :amount, scale: 2)
      batch = receive_rows([{ zip: '00123', amount: '1.00', qty: '1' }])
      csv = ledger.emit(batch, endpoint)
      expect(csv.lines.first.strip).to eq 'postleitzahl,amount,qty'
      # the contract itself is unchanged
      expect(ledger.contract('C-1').column(:zip).name).to eq 'zip'
    end
  end

  describe 'identifier and quantity serialization' do
    it 'writes identifiers literally, quoting when needed' do
      batch = receive_rows([{ zip: '00,123', amount: '1.00', qty: '1' }])
      csv = ledger.emit(batch, counter)
      expect(csv).to include('"00,123"')
      reread = ledger.receive('C-1', StringIO.new(csv), batch_seq: 2)
      expect(reread.rows.first[:zip]).to eq '00,123'
    end
  end
end
