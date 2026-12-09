# frozen_string_literal: true

require 'date'

describe SmarterCSV::UnitGovernance do
  # The narrative's timeline:
  #   * trade on 2026-04-20 under the old WT=tonne header
  #   * replacement document filed on 2026-05-02 (after the new WT=kilogram header)
  #   * the signed old-column reading must still be reported as 2000 kg
  let(:trade_date) { Date.new(2026, 4, 20) }
  let(:filed_date) { Date.new(2026, 5, 2) }
  let(:switch_date) { Date.new(2026, 5, 1) }

  def old_tonne_rule(effective_to: switch_date, priority: 0)
    SmarterCSV::UnitGovernance::RuleVersion.new(
      rule_id: 'wt-unit', version: 1, column: 'WT', unit: 'tonne', factor: 1000,
      effective_from: Date.new(2026, 1, 1), effective_to: effective_to,
      priority: priority, column_versions: ['v1']
    )
  end

  def new_kilogram_rule(effective_from: switch_date, priority: 0, column_versions: ['v2'])
    SmarterCSV::UnitGovernance::RuleVersion.new(
      rule_id: 'wt-unit', version: 2, column: 'WT', unit: 'kg', factor: 1,
      effective_from: effective_from, priority: priority,
      column_versions: column_versions
    )
  end

  let(:rule_book) do
    SmarterCSV::UnitGovernance::RuleBook.new([old_tonne_rule, new_kilogram_rule])
  end
  let(:engine) { SmarterCSV::UnitGovernance::Engine.new(rule_book) }

  describe 'point-in-time rule resolution' do
    it 'resolves a late-filed document against the rule valid at trade time, not filing time' do
      finding = engine.ingest(
        source_id: 'doc-1', batch_id: 'B1', column: 'WT', column_version: 'v1',
        raw_value: '2', observed_at: trade_date, filed_at: filed_date
      )

      expect(finding.status).to eq :official
      expect(finding.canonical_value).to eq BigDecimal('2000')
      expect(finding.canonical_unit).to eq 'kg'
      expect(finding.unit).to eq 'tonne'
      expect(finding.rule_version).to eq 1
    end

    it 'keeps the signed old-column reading at 2000 kg even after the kilogram header is live' do
      engine.ingest(
        source_id: 'doc-1', batch_id: 'B1', column: 'WT', column_version: 'v1',
        raw_value: '2', observed_at: trade_date, filed_at: filed_date
      )
      signed = engine.issue('doc-1')

      expect(signed.canonical_value).to eq BigDecimal('2000')
      expect(engine.finding('doc-1').canonical_value).to eq BigDecimal('2000')
    end

    it 'exposes the auditable original column, unit and conversion version for official values' do
      finding = engine.ingest(
        source_id: 'doc-1', batch_id: 'B1', column: 'WT', column_version: 'v1',
        raw_value: '2', observed_at: trade_date
      )

      expect(finding.provenance).to eq(
        source_column: 'WT',
        column_version: 'v1',
        unit: 'tonne',
        factor: BigDecimal('1000'),
        canonical_unit: 'kg',
        rule_id: 'wt-unit',
        rule_version: 1
      )
    end

    it 'interprets the same label under the new header version as kilograms' do
      finding = engine.ingest(
        source_id: 'doc-2', batch_id: 'B2', column: 'WT', column_version: 'v2',
        raw_value: '2', observed_at: Date.new(2026, 5, 10)
      )

      expect(finding.status).to eq :official
      expect(finding.canonical_value).to eq BigDecimal('2')
      expect(finding.unit).to eq 'kg'
      expect(finding.rule_version).to eq 2
    end

    it 'treats effective_from as inclusive and effective_to as exclusive' do
      expect(old_tonne_rule.active_on?(Date.new(2026, 4, 30))).to eq true
      expect(old_tonne_rule.active_on?(switch_date)).to eq false
      expect(new_kilogram_rule.active_on?(switch_date)).to eq true
    end
  end

  describe 'unknown column versions have no evidentiary basis' do
    it 'holds WT=2 as pending when no registered rule covers its column version' do
      finding = engine.ingest(
        source_id: 'doc-3', batch_id: 'B1', column: 'WT', column_version: 'vX-unknown',
        raw_value: '2', observed_at: trade_date
      )

      expect(finding.status).to eq :pending
      expect(finding.reason).to eq :missing_rule
      expect(finding.canonical_value).to be_nil
      expect(finding.provenance).to be_nil
    end
  end

  describe 'same-scope unit changes over previously published values' do
    it 'flags a same-priority overlapping kilogram rule as a conflict instead of guessing' do
      conflicting = SmarterCSV::UnitGovernance::RuleVersion.new(
        rule_id: 'wt-unit', version: 3, column: 'WT', unit: 'kg', factor: 1,
        effective_from: Date.new(2026, 2, 1), priority: 0, column_versions: ['v1']
      )
      book = SmarterCSV::UnitGovernance::RuleBook.new([old_tonne_rule, conflicting])

      expect do
        book.official_rule('WT', trade_date, 'v1')
      end.to raise_error(SmarterCSV::UnitGovernance::AmbiguousRuleError) do |error|
        expect(error.column).to eq 'WT'
        expect(error.candidates.map(&:identity)).to contain_exactly('wt-unit@v1', 'wt-unit@v3')
      end
    end

    it 'routes observations covered by conflicting same-priority rules to pending review' do
      conflicting = SmarterCSV::UnitGovernance::RuleVersion.new(
        rule_id: 'wt-unit', version: 3, column: 'WT', unit: 'kg', factor: 1,
        effective_from: Date.new(2026, 2, 1), priority: 0, column_versions: ['v1']
      )
      book = SmarterCSV::UnitGovernance::RuleBook.new([old_tonne_rule, conflicting])
      conflicted_engine = SmarterCSV::UnitGovernance::Engine.new(book)

      finding = conflicted_engine.ingest(
        source_id: 'doc-4', batch_id: 'B1', column: 'WT', column_version: 'v1',
        raw_value: '2', observed_at: trade_date
      )

      expect(finding.status).to eq :pending
      expect(finding.reason).to eq :ambiguous_rule
    end

    it 'accepts a higher-priority registration as the unique official rule' do
      overriding = SmarterCSV::UnitGovernance::RuleVersion.new(
        rule_id: 'wt-unit', version: 3, column: 'WT', unit: 'kg', factor: 1,
        effective_from: Date.new(2026, 2, 1), priority: 10, column_versions: ['v1']
      )
      book = SmarterCSV::UnitGovernance::RuleBook.new([old_tonne_rule, overriding])

      rule = book.official_rule('WT', trade_date, 'v1')
      expect(rule.identity).to eq 'wt-unit@v3'
      expect(rule.unit).to eq 'kg'
    end
  end

  describe 'three-way classification' do
    it 'produces an official finding when exactly one official rule exists' do
      finding = engine.ingest(
        source_id: 'doc-5', column: 'WT', column_version: 'v1',
        raw_value: 2, observed_at: trade_date
      )
      expect(finding).to be_official
      expect(engine.official_findings.map(&:source_id)).to eq ['doc-5']
    end

    it 'holds values without any applicable rule as pending' do
      finding = engine.ingest(
        source_id: 'doc-6', column: 'OTHER', raw_value: '5', observed_at: trade_date
      )
      expect(finding).to be_pending
      expect(finding.reason).to eq :missing_rule
      expect(engine.pending_findings.map(&:source_id)).to eq ['doc-6']
    end

    it 'rejects raw values whose format is not a legal number' do
      %w[abc 1.2.3 2kg].each_with_index do |raw, index|
        finding = engine.ingest(
          source_id: "bad-#{index}", column: 'WT', column_version: 'v1',
          raw_value: raw, observed_at: trade_date
        )
        expect(finding).to be_rejected
        expect(finding.reason).to eq :invalid_format
        expect(finding.canonical_value).to be_nil
      end
      expect(engine.rejected_findings.size).to eq 3
    end

    it 'accepts numeric objects and well-formed decimal strings' do
      integer_finding = engine.ingest(
        source_id: 'num-1', column: 'WT', column_version: 'v1',
        raw_value: 2, observed_at: trade_date
      )
      decimal_finding = engine.ingest(
        source_id: 'num-2', column: 'WT', column_version: 'v1',
        raw_value: '2.5', observed_at: trade_date
      )
      expect(integer_finding).to be_official
      expect(decimal_finding.canonical_value).to eq BigDecimal('2500')
    end
  end

  describe 'issuing and evidence-based reopening' do
    let(:finding) do
      engine.ingest(
        source_id: 'doc-7', batch_id: 'B1', column: 'WT', column_version: 'v1',
        raw_value: '2', observed_at: trade_date, filed_at: filed_date
      )
    end

    it 'only signs official findings and marks them as issued' do
      expect { engine.issue('missing') }.to raise_error(SmarterCSV::UnitGovernance::RuleError)

      pending_finding = engine.ingest(
        source_id: 'doc-pending', column: 'NOPE', raw_value: '1', observed_at: trade_date
      )
      expect { engine.issue(pending_finding.source_id) }
        .to raise_error(SmarterCSV::UnitGovernance::AuthorizationError)

      signed = engine.issue(finding.source_id)
      expect(signed).to be_issued
      expect(signed.canonical_value).to eq BigDecimal('2000')
    end

    it 'reopens an issued report against the evidence valid at the time and preserves its value' do
      engine.issue(finding.source_id)
      reopened = engine.reopen(finding.source_id)

      expect(reopened).not_to be_issued
      expect(reopened.status).to eq :official
      expect(reopened.canonical_value).to eq BigDecimal('2000')
      expect(reopened.unit).to eq 'tonne'
      expect(reopened.rule_version).to eq 1
      expect(reopened.reopened_from).to eq 2
      expect(reopened.sequence).to eq 3
    end

    it 'refuses to reopen a report that was never signed' do
      expect { engine.reopen(finding.source_id) }
        .to raise_error(SmarterCSV::UnitGovernance::AuthorizationError)
    end

    it 'keeps every historical version so the original signed result remains auditable' do
      engine.issue(finding.source_id)
      engine.reopen(finding.source_id)

      history = engine.history(finding.source_id)
      expect(history.map(&:sequence)).to eq [1, 2, 3]
      expect(history[0]).not_to be_issued
      expect(history[1]).to be_issued
      expect(history[1].canonical_value).to eq BigDecimal('2000')
      expect(history.last).not_to be_issued
      expect(engine.finding(finding.source_id).sequence).to eq 3
    end

    it 'allows a reopened report to be signed again' do
      engine.issue(finding.source_id)
      engine.reopen(finding.source_id)
      reissued = engine.issue(finding.source_id)

      expect(reissued).to be_issued
      expect(reissued.sequence).to eq 4
      expect(reissued.canonical_value).to eq BigDecimal('2000')
    end
  end

  describe 'authorized recalculation' do
    let(:authorized_book) do
      # A new authorized kilogram version covers the old header scope from June.
      june_kilogram = SmarterCSV::UnitGovernance::RuleVersion.new(
        rule_id: 'wt-unit', version: 3, column: 'WT', unit: 'kg', factor: 1,
        effective_from: Date.new(2026, 6, 1), priority: 0, column_versions: ['v1']
      )
      SmarterCSV::UnitGovernance::RuleBook.new([old_tonne_rule, new_kilogram_rule, june_kilogram])
    end
    let(:authorized_engine) { SmarterCSV::UnitGovernance::Engine.new(authorized_book) }

    def signed_reading(source_id, batch_id, column: 'WT', column_version: 'v1', raw: '2')
      authorized_engine.ingest(
        source_id: source_id, batch_id: batch_id, column: column,
        column_version: column_version, raw_value: raw, observed_at: trade_date
      )
      authorized_engine.issue(source_id)
    end

    it 'recalculates only issued reports inside the approved batch under the authorized version' do
      signed_reading('s1', 'B1')
      signed_reading('s2', 'B2')

      result = authorized_engine.authorize_recalculation(
        batch_ids: ['B1'], approver: 'supervisor', authorized_at: Date.new(2026, 6, 15)
      )

      expect(result[:recalculated_sources]).to eq ['s1']
      expect(authorized_engine.finding('s1').canonical_value).to eq BigDecimal('2')
      expect(authorized_engine.finding('s1').rule_version).to eq 3
      expect(authorized_engine.finding('s1')).to be_recalculated
      expect(authorized_engine.finding('s1')).to be_issued

      expect(authorized_engine.finding('s2').canonical_value).to eq BigDecimal('2000')
      expect(authorized_engine.finding('s2')).not_to be_recalculated
    end

    it 'leaves unrelated columns untouched even inside the approved batch' do
      signed_reading('wt-row', 'B1')
      length_rule = SmarterCSV::UnitGovernance::RuleVersion.new(
        rule_id: 'len-unit', version: 1, column: 'LEN', unit: 'm', factor: 1,
        effective_from: Date.new(2026, 1, 1)
      )
      authorized_book.add_rule(length_rule)
      authorized_engine.ingest(
        source_id: 'len-row', batch_id: 'B1', column: 'LEN',
        raw_value: '7', observed_at: trade_date
      )
      authorized_engine.issue('len-row')

      authorized_engine.authorize_recalculation(
        batch_ids: ['B1'], approver: 'supervisor',
        authorized_at: Date.new(2026, 6, 15), columns: ['WT']
      )

      expect(authorized_engine.finding('len-row').canonical_value).to eq BigDecimal('7')
      expect(authorized_engine.finding('len-row')).not_to be_recalculated
      expect(authorized_engine.finding('wt-row')).to be_recalculated
    end

    it 'does not touch pending or rejected findings' do
      pending_finding = authorized_engine.ingest(
        source_id: 'p1', batch_id: 'B1', column: 'MYSTERY',
        raw_value: '2', observed_at: trade_date
      )
      rejected_finding = authorized_engine.ingest(
        source_id: 'r1', batch_id: 'B1', column: 'WT', column_version: 'v1',
        raw_value: 'n/a', observed_at: trade_date
      )

      authorized_engine.authorize_recalculation(
        batch_ids: ['B1'], approver: 'supervisor', authorized_at: Date.new(2026, 6, 15)
      )

      expect(authorized_engine.finding(pending_finding.source_id).status).to eq :pending
      expect(authorized_engine.finding(rejected_finding.source_id).status).to eq :rejected
      expect(authorized_engine.history(pending_finding.source_id).size).to eq 1
      expect(authorized_engine.history(rejected_finding.source_id).size).to eq 1
    end

    it 'grows the actual recalculation scope only with batches containing approved changes' do
      signed_reading('s1', 'B1')
      signed_reading('s2', 'B2')

      authorized_engine.authorize_recalculation(
        batch_ids: ['B1'], approver: 'supervisor', authorized_at: Date.new(2026, 6, 15)
      )
      expect(authorized_engine.recalculated_batches.to_a).to eq ['B1']

      # Approving B1 again changes nothing: no additional batch enters the scope.
      authorized_engine.authorize_recalculation(
        batch_ids: ['B1'], approver: 'supervisor', authorized_at: Date.new(2026, 7, 1)
      )
      expect(authorized_engine.recalculated_batches.to_a).to eq ['B1']

      authorized_engine.authorize_recalculation(
        batch_ids: ['B2'], approver: 'supervisor', authorized_at: Date.new(2026, 6, 15)
      )
      expect(authorized_engine.recalculated_batches.to_a.sort).to eq %w[B1 B2]
    end

    it 'does nothing when no newer unique rule exists at the authorization date' do
      signed_reading('s1', 'B1')
      expect(authorized_engine.finding('s1').rule_version).to eq 1

      result = authorized_engine.authorize_recalculation(
        batch_ids: ['B1'], approver: 'supervisor', authorized_at: Date.new(2026, 5, 15)
      )

      expect(result[:recalculated_sources]).to eq []
      expect(authorized_engine.recalculated_batches).to be_empty
      expect(authorized_engine.finding('s1').rule_version).to eq 1
    end

    it 'leaves a report untouched when the authorized-date rule is still conflicting' do
      conflicting = SmarterCSV::UnitGovernance::RuleVersion.new(
        rule_id: 'wt-unit', version: 9, column: 'WT', unit: 'kg', factor: 1,
        effective_from: Date.new(2026, 6, 1), priority: 0, column_versions: ['v1']
      )
      authorized_book.add_rule(conflicting)
      signed_reading('s1', 'B1')

      expect do
        authorized_engine.authorize_recalculation(
          batch_ids: ['B1'], approver: 'supervisor', authorized_at: Date.new(2026, 6, 15)
        )
      end.not_to raise_error

      expect(authorized_engine.finding('s1').rule_version).to eq 1
      expect(authorized_engine.finding('s1')).not_to be_recalculated
      expect(authorized_engine.recalculated_batches).to be_empty
    end

    it 'preserves the pre-recalculation version in the source history' do
      signed_reading('s1', 'B1')
      authorized_engine.authorize_recalculation(
        batch_ids: ['B1'], approver: 'supervisor', authorized_at: Date.new(2026, 6, 15)
      )

      history = authorized_engine.history('s1')
      expect(history.map(&:rule_version)).to eq [1, 1, 3]
      expect(history.first.canonical_value).to eq BigDecimal('2000')
      expect(history.last.canonical_value).to eq BigDecimal('2')
    end
  end

  describe 'evidence fidelity on repeated submissions and reopening' do
    let(:base) do
      {
        source_id: 'doc-8', batch_id: 'B1', column: 'WT', column_version: 'v1',
        raw_value: '2', observed_at: trade_date, filed_at: filed_date
      }
    end

    it 'treats an identical re-submission as idempotent and adds no history version' do
      first = engine.ingest(base)
      again = engine.ingest(base.dup)

      expect(again).to eq first
      expect(engine.history('doc-8').size).to eq 1
    end

    it 'refuses to reuse a source id with different evidence' do
      engine.ingest(base)
      expect do
        engine.ingest(base.merge(raw_value: '3'))
      end.to raise_error(SmarterCSV::UnitGovernance::RuleError, /conflicting evidence/)

      expect(engine.finding('doc-8').raw_value).to eq '2'
      expect(engine.history('doc-8').size).to eq 1
    end

    it 'keeps official, pending and rejected records aligned with the real evidence after reopen cycles' do
      official = engine.ingest(base)
      pending_one = engine.ingest(
        base.merge(source_id: 'doc-9', column_version: 'vX-unknown')
      )
      rejected_one = engine.ingest(
        base.merge(source_id: 'doc-10', raw_value: 'bogus')
      )

      engine.issue(official.source_id)
      engine.reopen(official.source_id)

      expect(engine.finding(official.source_id).status).to eq :official
      expect(engine.finding(official.source_id).canonical_value).to eq BigDecimal('2000')
      expect(engine.finding(pending_one.source_id).status).to eq :pending
      expect(engine.finding(rejected_one.source_id).status).to eq :rejected
      expect(engine.findings.map(&:source_id).sort).to eq %w[doc-10 doc-8 doc-9]
    end
  end

  describe 'the full narrative flow' do
    it 'keeps the April tonne reading at 2000 kg while governing the June kilogram recalculation' do
      # 1. April trade, document only archived in May after the header switch.
      april = engine.ingest(
        source_id: 'april-doc', batch_id: 'B1', column: 'WT', column_version: 'v1',
        raw_value: '2', observed_at: trade_date, filed_at: filed_date
      )
      expect(april.canonical_value).to eq BigDecimal('2000')
      engine.issue('april-doc')

      # 2. An unknown-version WT=2 has no basis and stays pending.
      unknown = engine.ingest(
        source_id: 'unknown-doc', batch_id: 'B1', column: 'WT',
        column_version: 'vX', raw_value: '2', observed_at: trade_date
      )
      expect(unknown).to be_pending

      # 3. A malformed reading is rejected.
      malformed = engine.ingest(
        source_id: 'malformed-doc', batch_id: 'B1', column: 'WT',
        column_version: 'v1', raw_value: 'two', observed_at: trade_date
      )
      expect(malformed).to be_rejected

      # 4. Reopening the signed report reproduces the historical evidence-based result.
      reopened = engine.reopen('april-doc')
      expect(reopened.canonical_value).to eq BigDecimal('2000')
      expect(reopened.provenance[:unit]).to eq 'tonne'
      engine.issue('april-doc')

      # 5. A later authorized kilogram version for the old scope drives a scoped recalculation.
      june_kilogram = SmarterCSV::UnitGovernance::RuleVersion.new(
        rule_id: 'wt-unit', version: 3, column: 'WT', unit: 'kg', factor: 1,
        effective_from: Date.new(2026, 6, 1), priority: 0, column_versions: ['v1']
      )
      rule_book.add_rule(june_kilogram)

      engine.authorize_recalculation(
        batch_ids: ['B1'], approver: 'supervisor', authorized_at: Date.new(2026, 6, 15)
      )

      expect(engine.finding('april-doc').canonical_value).to eq BigDecimal('2')
      expect(engine.finding('april-doc').rule_version).to eq 3
      expect(engine.finding('unknown-doc')).to be_pending
      expect(engine.finding('malformed-doc')).to be_rejected
      expect(engine.recalculated_batches.to_a).to eq ['B1']

      # The original 2000 kg signed result remains verifiable in history.
      original = engine.history('april-doc').first
      expect(original.canonical_value).to eq BigDecimal('2000')
      expect(original.rule_version).to eq 1
    end
  end
end
