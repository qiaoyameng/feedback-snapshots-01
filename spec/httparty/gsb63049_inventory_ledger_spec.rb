require 'spec_helper'
require 'net/http'

RSpec.describe HTTParty::InventoryLedger, 'inventory reconciliation' do
  def build_response(path, format, body, content_type, code: 200)
    raw = Net::HTTPResponse::CODE_TO_OBJ[code.to_s].new('1.1', code.to_s, 'OK')
    raw['content-type'] = content_type
    raw.instance_variable_set(:@body, body)
    raw.instance_variable_set(:@read, true)
    request = HTTParty::Request.new(Net::HTTP::Get, path, format: format)
    request.last_response = raw
    HTTParty::Response.new(request, raw, -> { request.send(:parse_response, raw.body) })
  end

  let(:ledger) { described_class.new }
  let(:region) { 'north' }
  let(:batch) { 'B-1' }

  it 'confirms a reported zero without treating an unreported item as zero' do
    ledger.record(
      { body: '{"A":7}', headers: { 'Content-Type' => 'application/json' }, address: 'json-url' },
      region: region, batch: batch, id: 'json'
    )
    ledger.record(
      { body: "item,quantity\nB,0\n", headers: { 'Content-Type' => 'text/csv' }, address: 'csv-url' },
      region: region, batch: batch, id: 'csv'
    )

    receipt = ledger.receipt(region: region, batch: batch)
    expect(receipt.facts).to eq('A' => 7, 'B' => 0)
    expect(receipt.confirmed?).to be true
  end

  it 'keeps the response kind, address and original fields of every entry' do
    ledger.record(
      { body: '{"A":7}', headers: { 'Content-Type' => 'application/json' }, address: 'json-url' },
      region: region, batch: batch, id: 'json'
    )
    ledger.record(
      { body: "item,quantity\nB,0\n", headers: { 'Content-Type' => 'text/csv' }, address: 'csv-url' },
      region: region, batch: batch, id: 'csv'
    )

    receipt = ledger.receipt(region: region, batch: batch)
    expect(receipt.response_kinds).to contain_exactly(:json, :csv)
    expect(receipt.addresses).to eq(%w[json-url csv-url])
    expect(receipt.raw_fields).to eq([{ 'A' => 7 }, [%w[item quantity], %w[B 0]]])
  end

  it 'recalls a legacy batch and a maintenance page by address' do
    ledger.record(
      { body: "item,quantity\nA,9\n", headers: { 'Content-Type' => 'text/csv' }, address: 'legacy-url' },
      region: region, batch: 'B-OLD', id: 'legacy'
    )
    ledger.record(
      { body: '<html><body>Down for maintenance</body></html>',
        headers: { 'Content-Type' => 'text/html' }, address: 'maint-url' },
      region: region, batch: batch, id: 'maint'
    )

    legacy = ledger.recall(address: 'legacy-url').first
    expect(legacy.batch).to eq('B-OLD')
    expect(legacy.items).to eq('A' => 9)
    expect(legacy.raw_fields).to eq([%w[item quantity], %w[A 9]])

    maintenance = ledger.recall(response_kind: :maintenance).first
    expect(maintenance.http_status).to eq(200)
    expect(maintenance.maintenance?).to be true
  end

  it 'keeps a differing formal resend pending with both values and addresses' do
    ledger.record(
      { body: '{"A":7,"B":0}', headers: { 'Content-Type' => 'application/json' }, address: 'first-url' },
      region: region, batch: batch, coverage: 'all', id: 'first'
    )
    ledger.record(
      { body: "item,quantity\nA,9\nB,0\n", headers: { 'Content-Type' => 'text/csv' },
        address: 'resend-url' },
      region: region, batch: batch, coverage: 'all', formal_resend: true, id: 'resend'
    )

    receipt = ledger.receipt(region: region, batch: batch)
    expect(receipt.facts).to eq('B' => 0)
    expect(receipt.pending?).to be true

    pending = receipt.pending.fetch('A')
    expect(pending.values).to eq([7, 9])
    expect(pending.addresses).to eq(%w[first-url resend-url])
  end

  it 'keeps same-named items in a different region independent' do
    ledger.record(
      { body: '{"A":7}', headers: { 'Content-Type' => 'application/json' }, address: 'north-url' },
      region: 'north', batch: batch
    )
    ledger.record(
      { body: '{"A":3}', headers: { 'Content-Type' => 'application/json' }, address: 'south-url' },
      region: 'south', batch: batch
    )

    expect(ledger.facts(region: 'north', batch: batch)).to eq('A' => 7)
    expect(ledger.facts(region: 'south', batch: batch)).to eq('A' => 3)
  end

  it 'does not let a pending maintenance take overwrite published inventory' do
    ledger.record(
      { body: '{"A":7,"B":0}', headers: { 'Content-Type' => 'application/json' }, address: 'json-url' },
      region: region, batch: batch, id: 'json'
    )
    ledger.record(
      { body: '<html><body>Temporarily unavailable</body></html>',
        headers: { 'Content-Type' => 'text/html' }, address: 'maint-url' },
      region: region, batch: batch, id: 'maint'
    )

    expect(ledger.published_facts(region: region, batch: batch)).to eq('A' => 7, 'B' => 0)
    expect(ledger.facts(region: region, batch: batch)).to eq('A' => 7, 'B' => 0)
  end

  it 'reopens the original batch number when legitimate details return' do
    ledger.record(
      { body: '<html><body>System upgrade</body></html>',
        headers: { 'Content-Type' => 'text/html' }, address: 'maint-url' },
      region: region, batch: batch, id: 'maint'
    )
    expect(ledger.state(region: region, batch: batch)).to eq(:pending_take)

    ledger.record(
      { body: "item,quantity\nC,4\n", headers: { 'Content-Type' => 'text/csv' }, address: 'restored-url' },
      region: region, batch: batch, id: 'restored'
    )

    expect(ledger.reopened?(region: region, batch: batch)).to be true
    expect(ledger.receipt(region: region, batch: batch).facts).to eq('C' => 4)
  end

  it 'accepts an HTTParty::Response without changing its fields' do
    response = build_response('http://north.example/inventory.json', :json, '{"A":7}', 'application/json')
    ledger.record(response, region: region, batch: batch)

    receipt = ledger.receipt(region: region, batch: batch)
    expect(receipt.facts).to eq('A' => 7)
    expect(receipt.addresses).to eq(['http://north.example/inventory.json'])
    expect(receipt.raw_fields).to eq([{ 'A' => 7 }])
  end
end
