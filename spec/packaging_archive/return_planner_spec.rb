# frozen_string_literal: true

require 'packaging_archive'

RSpec.describe PackagingArchive::ReturnPlanner do
  let(:catalog) { PackagingArchive::Ingestion.new.load_catalog('spec/fixtures/packaging_catalog.csv') }
  let(:planner) { described_class.new(catalog) }
  let(:source) { PackagingArchive::Source.new(origin: 'return_ticket.csv') }

  let(:old_case_pack) { catalog['v1'].packaging(site: 'A', spec: 'widget') }
  let(:new_case_pack) { catalog['v2'].packaging(site: 'A', spec: 'widget') }
  let(:loose_pack) { PackagingArchive::Packaging.new(spec: 'widget', unit: :piece) }

  let(:old_dock) do
    PackagingArchive::Dock.new(name: :old, edition_id: 'v1',
                               scope: { ['A', 'widget'] => 1 })
  end
  let(:new_dock) { PackagingArchive::Dock.new(name: :new, edition_id: 'v2') }

  def line(line_id, site:, spec:, pieces:, preferred_packaging:)
    PackagingArchive::ReturnLine.new(line_id: line_id, site: site, spec: spec, pieces: pieces,
                                     preferred_packaging: preferred_packaging, source: source)
  end

  def order(lines)
    PackagingArchive::ReturnWorkOrder.new(order_id: 'WO-1', lines: lines,
                                          old_dock: old_dock, new_dock: new_dock)
  end

  it 'splits lines across the two docks while keeping the signed old-dock scope' do
    work_order = order([
      line('l1', site: 'A', spec: 'widget', pieces: 12, preferred_packaging: old_case_pack),
      line('l2', site: 'A', spec: 'widget', pieces: 12, preferred_packaging: new_case_pack),
    ])
    plan = planner.plan(work_order).first
    expect(plan).to be_feasible

    old_assignment = plan.assignments.find { |a| a.dock.name == :old }
    new_assignment = plan.assignments.find { |a| a.dock.name == :new }
    expect(old_assignment.unit).to eq :case
    expect(old_assignment.packaging.size).to eq 12
    expect(old_assignment.quantity).to eq 1
    expect(new_assignment.unit).to eq :case
    expect(new_assignment.packaging.size).to eq 6
    expect(new_assignment.quantity).to eq 2
    expect(plan.cases_at(:old)).to eq 1
    expect(plan.cases_at(:new)).to eq 2
  end

  it 'preserves the original lines and reports the true license conflict when scope cannot hold' do
    work_order = order(
      Array.new(3) { |index|
        line("l#{index + 1}", site: 'A', spec: 'widget', pieces: 12, preferred_packaging: old_case_pack)
      }
    )
    plan = planner.plan(work_order).first
    expect(plan).to be_conflict
    expect(plan.reason).to eq :scope_unattainable
    expect(plan.assignments).to be_empty
    expect(plan.license_conflict[:scope]).to eq 1
    expect(plan.license_conflict[:requested_cases]).to eq 3
    expect(plan.license_conflict[:overflow]).to eq 2
  end

  it 'rejects a whole-case preference that no dock can exactly accept' do
    work_order = order([
      line('l1', site: 'A', spec: 'widget', pieces: 25, preferred_packaging: old_case_pack),
    ])
    plan = planner.plan(work_order).first
    expect(plan).to be_conflict
    expect(plan.reason).to eq :preference_unattainable
    expect(plan.assignments).to be_empty
  end

  it 'accepts loose pieces without touching the case scope' do
    work_order = order([
      line('l1', site: 'A', spec: 'widget', pieces: 12, preferred_packaging: old_case_pack),
      line('l2', site: 'A', spec: 'widget', pieces: 13, preferred_packaging: loose_pack),
    ])
    plan = planner.plan(work_order).first
    expect(plan).to be_feasible
    loose = plan.assignments.find { |a| a.line.line_id == 'l2' }
    expect(loose.unit).to eq :piece
    expect(loose.pieces).to eq 13
    expect(plan.cases_at(:old)).to eq 1
  end

  it 'reports the true accepted pieces and cases at each dock' do
    work_order = order([
      line('l1', site: 'A', spec: 'widget', pieces: 12, preferred_packaging: old_case_pack),
      line('l2', site: 'A', spec: 'widget', pieces: 12, preferred_packaging: new_case_pack),
      line('l3', site: 'B', spec: 'widget', pieces: 16,
           preferred_packaging: catalog['v1'].packaging(site: 'B', spec: 'widget')),
    ])
    plans = planner.plan(work_order)
    expect(planner.conservation_verified?(plans, work_order)).to be true
    totals = planner.dock_totals(plans)
    expect(totals[:old][:pieces] + totals[:new][:pieces]).to eq 40
    expect(totals[:old][:pieces]).to eq 28
    expect(totals[:old][:cases][['A', 'widget']]).to eq 1
    expect(totals[:old][:cases][['B', 'widget']]).to eq 2
    expect(totals[:new][:cases][['A', 'widget']]).to eq 2
  end

  it 'keeps sealed conflict groups out of the dock totals' do
    work_order = order([
      *Array.new(3) { |index|
        line("l#{index + 1}", site: 'A', spec: 'widget', pieces: 12, preferred_packaging: old_case_pack)
      },
      line('l4', site: 'B', spec: 'widget', pieces: 16,
           preferred_packaging: catalog['v1'].packaging(site: 'B', spec: 'widget')),
    ])
    plans = planner.plan(work_order)
    expect(plans.map(&:reason).compact).to contain_exactly(:scope_unattainable)
    totals = planner.dock_totals(plans)
    expect(totals[:old][:pieces] + totals[:new][:pieces]).to eq 16
  end

  it 'fails a group whose spec exists on neither pinned edition' do
    work_order = order([
      line('l1', site: 'Z', spec: 'widget', pieces: 12, preferred_packaging: old_case_pack),
    ])
    plan = planner.plan(work_order).first
    expect(plan).to be_conflict
    expect(plan.reason).to eq :no_accepting_dock
  end
end
