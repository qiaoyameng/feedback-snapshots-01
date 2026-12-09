# frozen_string_literal: true

require 'spec_helper'

RSpec.describe SmarterCSV::Ledger::Receiver do
  let(:ledger) { SmarterCSV::Ledger.new }

  before do
    ledger.register_contract(id: 'C-1', version: 1, columns: [
                             { id: :zip, name: 'zip', type: :identifier },
                             { id: :ref, name: 'ref', type: :identifier },
                             { id: :amount, name: 'amount', type: :amount },
                             { id: :qty, name: 'qty', type: :quantity },
                             { id: :note, name: 'note', type: :text },
                           ])
  end

  describe 'receiving CSV' do
    it 'keeps identifiers and leading zeros literal' do
      batch = ledger.receive('C-1', StringIO.new("zip,ref,amount,qty,note\n00123,01E3,1.25,7,hello\n"), batch_seq: 1)
      expect(batch.rows.first[:zip]).to eq '00123'
      expect(batch.rows.first[:ref]).to eq '01E3'
    end

    it 'parses amounts as exact BigDecimal, never Float' do
      batch = ledger.receive('C-1', StringIO.new("zip,ref,amount,qty,note\n1,A,9007199254740993.25,1,x\n"), batch_seq: 1)
      amount = batch.rows.first[:amount]
      expect(amount).to be_a(BigDecimal)
      expect(amount).to eq BigDecimal('9007199254740993.25')
    end

    it 'parses quantities as Integer' do
      batch = ledger.receive('C-1', StringIO.new("zip,ref,amount,qty,note\n1,A,1.0,42,x\n"), batch_seq: 1)
      expect(batch.rows.first[:qty]).to eq 42
    end

    it 'reads from a file path' do
      Tempfile.create('ledger') do |file|
        file.write("zip,ref,amount,qty,note\n007,XY,2.50,3,hi\n")
        file.flush
        batch = ledger.receive('C-1', file.path, batch_seq: 1)
        expect(batch.rows.first[:zip]).to eq '007'
      end
    end

    it 'strips a UTF-8 BOM before resolving headers' do
      batch = ledger.receive('C-1', StringIO.new("\xEF\xBB\xBFzip,ref,amount,qty,note\n00123,01E3,1.25,7,hi\n"), batch_seq: 1)
      expect(batch.rows.first[:zip]).to eq '00123'
    end

    it 'raises EmptyFileError for empty input' do
      expect { ledger.receive('C-1', StringIO.new(''), batch_seq: 1) }.to raise_error(SmarterCSV::EmptyFileError)
    end
  end

  describe 'the 01E3 ambiguity' do
    it 'treats 01E3 as a literal identifier in an identifier column' do
      batch = ledger.receive('C-1', StringIO.new("zip,ref,amount,qty,note\n1,01E3,1.0,1,x\n"), batch_seq: 1)
      expect(batch.rows.first[:ref]).to eq '01E3'
    end

    it 'raises IdentifierTypeError for 01E3 in a quantity column without scientific opt-in' do
      expect do
        ledger.receive('C-1', StringIO.new("zip,ref,amount,qty,note\n1,A,1.0,01E3,x\n"), batch_seq: 1)
      end.to raise_error(SmarterCSV::Ledger::IdentifierTypeError, /01E3/)
    end

    it 'accepts 01E3 as 1000 in a quantity column that opted into scientific notation' do
      ledger.register_contract(id: 'C-sci', version: 1, columns: [
                               { id: :qty, name: 'qty', type: :quantity, allows_scientific: true },
                             ])
      batch = ledger.receive('C-sci', StringIO.new("qty\n01E3\n"), batch_seq: 1)
      expect(batch.rows.first[:qty]).to eq 1000
    end
  end

  describe 'receiving in-memory rows' do
    it 'flags an identifier that was numerically converted upstream (00123 -> 123)' do
      expect do
        ledger.receive_rows('C-1', [{ zip: 123, ref: 'A', amount: '1.0', qty: '1', note: 'x' }], batch_seq: 1)
      end.to raise_error(SmarterCSV::Ledger::IdentifierTypeError) do |error|
        expect(error.column_id).to eq :zip
        expect(error.value).to eq 123
      end
    end

    it 'flags a Float in an amount column (lossy by construction)' do
      expect do
        ledger.receive_rows('C-1', [{ zip: '1', ref: 'A', amount: 9007199254740993.25, qty: '1', note: 'x' }], batch_seq: 1)
      end.to raise_error(SmarterCSV::Ledger::ValueTypeError)
    end

    it 'flags a Float in a quantity column as a mis-loaded identifier type' do
      expect do
        ledger.receive_rows('C-1', [{ zip: '1', ref: 'A', amount: '1.0', qty: 1000.0, note: 'x' }], batch_seq: 1)
      end.to raise_error(SmarterCSV::Ledger::IdentifierTypeError)
    end

    it 'raises ValueTypeError for non-numeric text in an amount column' do
      expect do
        ledger.receive('C-1', StringIO.new("zip,ref,amount,qty,note\n1,A,abc,1,x\n"), batch_seq: 1)
      end.to raise_error(SmarterCSV::Ledger::ValueTypeError) do |error|
        expect(error.column_id).to eq :amount
      end
    end

    it 'distinguishes the three conflict states by error class' do
      expect(SmarterCSV::Ledger::ColumnIdentityConflict).to be < SmarterCSV::Ledger::Error
      expect(SmarterCSV::Ledger::UnemittableValueError).to be < SmarterCSV::Ledger::Error
      expect(SmarterCSV::Ledger::IdentifierTypeError).to be < SmarterCSV::Ledger::Error
      expect(SmarterCSV::Ledger::IdentifierTypeError).not_to eq SmarterCSV::Ledger::UnemittableValueError
    end
  end
end
