# frozen_string_literal: true

require 'spec_helper'

RSpec.describe SmarterCSV::Ledger::PrecisionPolicy do
  subject(:policy) { SmarterCSV::Ledger::PrecisionPolicy.new }

  it 'returns nil when nothing was granted' do
    expect(policy.effective_grant(endpoint: :e, contract: 'C', column: :a, batch: 0)).to be_nil
  end

  it 'applies a grant from its effective batch onwards' do
    policy.grant(endpoint: :e, contract: 'C', column: :a, scale: 2, effective_batch: 5)
    expect(policy.effective_grant(endpoint: :e, contract: 'C', column: :a, batch: 4)).to be_nil
    expect(policy.effective_grant(endpoint: :e, contract: 'C', column: :a, batch: 5).scale).to eq 2
    expect(policy.effective_grant(endpoint: :e, contract: 'C', column: :a, batch: 100).scale).to eq 2
  end

  it 'keeps historical batches queryable under the old scope after a wider grant arrives' do
    policy.grant(endpoint: :e, contract: 'C', column: :a, scale: 2, effective_batch: 0)
    policy.grant(endpoint: :e, contract: 'C', column: :a, scale: 8, effective_batch: 10)

    expect(policy.effective_grant(endpoint: :e, contract: 'C', column: :a, batch: 3).scale).to eq 2
    expect(policy.effective_grant(endpoint: :e, contract: 'C', column: :a, batch: 10).scale).to eq 8
    expect(policy.history.size).to eq 2
  end

  it 'widening one column leaves other columns and other endpoints untouched' do
    policy.grant(endpoint: :e, contract: 'C', column: :a, scale: 2)
    policy.grant(endpoint: :e, contract: 'C', column: :b, scale: 2)
    policy.grant(endpoint: :e, contract: 'C', column: :a, scale: 8, effective_batch: 10)

    expect(policy.effective_grant(endpoint: :e, contract: 'C', column: :b, batch: 10).scale).to eq 2
    expect(policy.effective_grant(endpoint: :other, contract: 'C', column: :a, batch: 10)).to be_nil
  end

  it 'snapshots the grants in effect for a batch' do
    policy.grant(endpoint: :e, contract: 'C', column: :a, scale: 2)
    policy.grant(endpoint: :e, contract: 'C', column: :b, scale: 4, effective_batch: 3)
    snapshot = policy.snapshot(endpoint: :e, contract: 'C', batch: 5)
    expect(snapshot.keys).to contain_exactly(:a, :b)
    expect(snapshot[:a].scale).to eq 2
    expect(snapshot[:b].scale).to eq 4
  end

  it 'validates grant bounds' do
    expect { policy.grant(endpoint: :e, contract: 'C', column: :a, scale: -1) }.to raise_error(ArgumentError)
    expect { policy.grant(endpoint: :e, contract: 'C', column: :a, significant_digits: 2.5) }.to raise_error(ArgumentError)
    expect { policy.grant(endpoint: :e, contract: 'C', column: :a, effective_batch: -1) }.to raise_error(ArgumentError)
  end
end
