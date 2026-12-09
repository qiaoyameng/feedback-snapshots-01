# frozen_string_literal: true

require 'packaging_archive'

RSpec.describe 'reception-driven cutover flow' do
  let(:ingestion) { PackagingArchive::Ingestion.new }
  let(:catalog) { ingestion.load_catalog('spec/fixtures/packaging_catalog.csv') }

  it 'drives return lines from the most-used packaging and confirms both dock truths' do
    old_reception, = ingestion.receive_all('spec/fixtures/packaging_reception_old.csv')
    usage = PackagingArchive::PackagingUsage.new.observe(old_reception)

    # At site A the same spec name is observed more often as loose pieces than cases.
    expect(usage.preferred('A', 'widget')).to eq :piece
    preferred_packaging = usage.preferred_packaging('A', 'widget', catalog: catalog, edition_id: 'v2')
    expect(preferred_packaging).to be_piece

    old_dock = PackagingArchive::Dock.new(name: :old, edition_id: 'v1',
                                          scope: { ['A', 'widget'] => 1 })
    new_dock = PackagingArchive::Dock.new(name: :new, edition_id: 'v2')
    source = PackagingArchive::Source.new(origin: 'return_ticket.csv')

    lines = [12, 12].each_with_index.map do |pieces, index|
      PackagingArchive::ReturnLine.new(line_id: "l#{index + 1}", site: 'A', spec: 'widget',
                                       pieces: pieces, preferred_packaging: preferred_packaging,
                                       source: source)
    end
    work_order = PackagingArchive::ReturnWorkOrder.new(order_id: 'WO-1', lines: lines,
                                                       old_dock: old_dock, new_dock: new_dock)
    plans = PackagingArchive::ReturnPlanner.new(catalog).plan(work_order)
    plan = plans.first

    expect(plan).to be_feasible
    # Every line keeps its independently chosen loose-piece packaging.
    expect(plan.assignments.map(&:unit)).to all(eq(:piece))
    expect(plan.assignments.sum(&:pieces)).to eq 24
    # No whole case reaches the old dock, so its signed case scope is untouched.
    expect(plan.cases_at(:old)).to eq 0
  end

  it 'surfaces the real conflict when the most-used whole-case pack exceeds the old-dock scope' do
    source = PackagingArchive::Source.new(origin: 'history.csv')
    case_heavy = PackagingArchive::Reception.new('history.csv')
    4.times do |index|
      case_heavy.add(PackagingArchive::ReceptionRecord.new(
        record_id: "h#{index}", site: 'A', spec: 'widget', quantity: 2, unit: :case,
        business_date: '2026-03-01', signed_edition: 'v1', source: source
      ))
    end
    case_heavy.add(PackagingArchive::ReceptionRecord.new(
      record_id: 'h9', site: 'A', spec: 'widget', quantity: 25, unit: :piece,
      business_date: '2026-03-02', signed_edition: 'v1', source: source
    ))

    usage = PackagingArchive::PackagingUsage.new.observe(case_heavy)
    case_pack = usage.preferred_packaging('A', 'widget', catalog: catalog, edition_id: 'v1')
    expect(case_pack).to be_case
    expect(case_pack.size).to eq 12

    old_dock = PackagingArchive::Dock.new(name: :old, edition_id: 'v1',
                                          scope: { ['A', 'widget'] => 1 })
    new_dock = PackagingArchive::Dock.new(name: :new, edition_id: 'v2')
    lines = Array.new(3) do |index|
      PackagingArchive::ReturnLine.new(line_id: "l#{index + 1}", site: 'A', spec: 'widget',
                                       pieces: 12, preferred_packaging: case_pack, source: source)
    end
    work_order = PackagingArchive::ReturnWorkOrder.new(order_id: 'WO-2', lines: lines,
                                                       old_dock: old_dock, new_dock: new_dock)
    plan = PackagingArchive::ReturnPlanner.new(catalog).plan(work_order).first

    expect(plan).to be_conflict
    expect(plan.reason).to eq :scope_unattainable
    expect(plan.license_conflict[:requested_cases]).to eq 3
    expect(plan.license_conflict[:overflow]).to eq 2
  end
end
