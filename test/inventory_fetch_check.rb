# frozen_string_literal: true

# Minimal assertion runner for the inventory-fetch additions. The repository's
# normal test command is `bundle exec rspec`; this script exists so the work can
# also be checked in environments where only Ruby's bundled minitest is
# available. It exits non-zero on the first failure.
#
#   ruby -Ilib -Itest test/inventory_fetch_check.rb

$LOAD_PATH.unshift(File.expand_path('../lib', __dir__))
require 'inventory_fetch'
require 'inventory_fetch/requirement'
require 'inventory_fetch/manifest'
require 'inventory_fetch/planner'
require 'inventory_fetch/runner'
require 'json'
require 'digest'
require 'tmpdir'

$failures = []

def check(name)
  yield
  puts "ok   #{name}"
rescue StandardError => e
  $failures << [name, e]
  puts "FAIL #{name}: #{e.message}"
end

def assert(condition, message = 'assertion failed')
  raise message unless condition
end

def assert_equal(expected, actual, message = nil)
  return if expected == actual

  raise(message || "expected #{expected.inspect}, got #{actual.inspect}")
end

def receipt(vendor:, path:, payload:, requirement_ids:, normalizer: 'json')
  body = JSON.generate(payload)
  InventoryFetch::Receipt.new(
    key: path, vendor: vendor, condition_ids: [], requirement_ids: requirement_ids,
    requirement_signatures: [], batch: 'test', query: path.split('?', 2)[1].to_s,
    normalizer: normalizer, path: path, response_code: 200,
    body_sha256: Digest::SHA256.hexdigest(body), payload: payload,
    served_groups: Array(payload['served_groups'])
  )
end

def requirement(vendor, id, match)
  InventoryFetch::Requirement.new(id: id, condition_id: id.split(':').first, vendor: vendor, match: match)
end

# --- Wire parsing ---------------------------------------------------------

check 'wire: unsent key differs from an empty value' do
  absent = InventoryFetch::Wire.parse('category=winter')
  empty = InventoryFetch::Wire.parse('category=winter&date=')
  assert_equal :absent, InventoryFetch::Wire.presence_for(absent, 'date')
  assert_equal :empty, InventoryFetch::Wire.presence_for(empty, 'date')
end

check 'wire: bare key differs from an empty value' do
  assert_equal :bare, InventoryFetch::Wire.parse('date').first.state
  assert_equal :empty, InventoryFetch::Wire.parse('date=').first.state
end

check 'wire: comma arrays split positionally, trailing blank kept' do
  params = InventoryFetch::Wire.parse('category=a,b&date=x,', style: :csv)
  assert_equal %w[a b], InventoryFetch::Wire.values_for(params, 'category')
  assert_equal ['x', ''], InventoryFetch::Wire.values_for(params, 'date')
end

check 'wire: repeated parameters keep their own index' do
  params = InventoryFetch::Wire.parse('date=x&date=')
  assert_equal [['x', :present, 0], ['', :empty, 1]],
               params.map { |param| [param.value, param.state, param.index] }
end

# --- The HTTParty serializer fix -----------------------------------------

check 'normalizer: empty array leaves no parameter' do
  normalizer = HTTParty::Request::JSON_API_QUERY_STRING_NORMALIZER
  assert_equal '', normalizer.call('date' => [])
  assert_equal 'date=', normalizer.call('date' => [''])
end

# --- Vendor semantics ----------------------------------------------------

check 'a: a single-category split does not prove the intersection' do
  both = requirement('a', 'A-1', 'categories' => %w[widgets gadgets], 'operator' => 'intersection')
  single = receipt(vendor: 'a', path: '/items?category%5B%5D=widgets',
                   payload: { 'items' => [{ 'sku' => 'W' }] },
                   requirement_ids: ['A-1'], normalizer: 'rails')
  result = InventoryFetch::Coverage.new(single).evaluate(both)
  assert !result.covered?
  assert result.reasons.join.include?('does not equal')
end

check 'b: a wider union proves a narrower one' do
  wide = receipt(vendor: 'b', path: '/items?category=books,music',
                 payload: { 'items' => [{ 'sku' => 'B' }] },
                 requirement_ids: %w[B-1 B-2])
  narrow = requirement('b', 'B-2', 'categories' => ['books'], 'operator' => 'union')
  assert InventoryFetch::Coverage.new(wide).evaluate(narrow).covered?
end

check 'c: empty date and unsent date do not alias' do
  spring = requirement('c', 'C:spring@=', 'pairs' => [{ 'category' => 'spring', 'date' => '' }])
  clearance = requirement('c', 'C:clearance@~', 'pairs' => [{ 'category' => 'clearance', 'date' => nil }])
  payload = { 'items' => [{ 'sku' => 'S', 'groups' => ['spring@=', 'winter@2026-11-01'] }],
              'served_groups' => ['spring@=', 'winter@2026-11-01'] }
  combined = receipt(vendor: 'c', path: '/items?category=spring,winter,clearance&date=,2026-11-01',
                     payload: payload, requirement_ids: [spring.id, clearance.id])
  coverage = InventoryFetch::Coverage.new(combined)
  assert coverage.evaluate(spring).covered?
  assert !coverage.evaluate(clearance).covered?
  assert_equal ['clearance@~'], coverage.evaluate(clearance).missing_groups
end

check 'c: a lone category past the date array is an unsent date' do
  clearance = requirement('c', 'C:clearance@~', 'pairs' => [{ 'category' => 'clearance', 'date' => nil }])
  repair = receipt(vendor: 'c', path: '/items?category=clearance',
                   payload: { 'items' => [{ 'sku' => 'S', 'groups' => ['clearance@~'] }] },
                   requirement_ids: [clearance.id])
  assert InventoryFetch::Coverage.new(repair).evaluate(clearance).covered?
end

# --- Planner budget ------------------------------------------------------

manifest = InventoryFetch::Manifest.new(
  'vendors' => {
    'a' => { 'base_uri' => 'http://a', 'items_path' => '/items', 'normalizer' => 'rails' },
    'b' => { 'base_uri' => 'http://b', 'items_path' => '/items', 'normalizer' => 'json' },
    'c' => { 'base_uri' => 'http://c', 'items_path' => '/items', 'normalizer' => 'json' }
  },
  'conditions' => {
    'A-1' => { 'vendor' => 'a', 'categories' => %w[widgets gadgets] },
    'C-1' => { 'vendor' => 'c', 'pairs' => [
      { 'category' => 'winter', 'date' => '2026-11-01' },
      { 'category' => 'spring', 'date' => '' }
    ] }
  },
  'batches' => [
    {
      'id' => 'two-slots', 'budget' => 2,
      'requirement_ids' => ['A-1', 'C-1:winter@2026-11-01', 'C-1:spring@='],
      'units' => [
        { 'vendor' => 'a', 'requirement_ids' => ['A-1'],
          'proves_requirement_ids' => ['A-1'], 'reason' => 'intersection' },
        { 'vendor' => 'c',
          'requirement_ids' => ['C-1:winter@2026-11-01', 'C-1:spring@='],
          'proves_requirement_ids' => ['C-1:winter@2026-11-01', 'C-1:spring@='],
          'reason' => 'pair' }
      ]
    }
  ]
)

check 'planner: fits the intersection and the pair into two slots' do
  plan = InventoryFetch::Planner.new(manifest).plan('two-slots')
  assert_equal 2, plan.cost
  assert plan.complete?
  assert_equal %w[a c], plan.requests.map(&:vendor).sort
end

check 'planner: splitting the intersection spends both slots and drops the pair' do
  split = InventoryFetch::Planner.new(manifest).forced_split('two-slots')
  assert_equal 3, split['cost']
  assert_equal [['A-1/gadgets'], ['A-1/widgets']], split['funded'].sort
  assert_equal [['C-1:winter@2026-11-01', 'C-1:spring@=']], split['not_executed']
  assert split['uncovered_requirement_ids'].include?('A-1')
end

# --- End-to-end replay --------------------------------------------------

ROOT = File.expand_path('..', __dir__)
demo_manifest = InventoryFetch::Manifest.load(File.join(ROOT, 'demo', 'manifest.json'))
tmp = Dir.mktmpdir('inventory-fetch')
store = InventoryFetch::ReceiptStore.new(File.join(tmp, 'receipts.jsonl'))
File.write(store.path, File.read(File.join(ROOT, 'demo', 'seed', 'receipts.jsonl')))
runner = InventoryFetch::Runner.new(demo_manifest, store: store, mode: 'replay')

scope = runner.scope_report('batch-stale-cache')
c_batch = runner.run_batch('batch-c-repair')
two_slots = runner.run_batch('batch-two-slots')
stale = runner.run_batch('batch-stale-cache')

check 'stale cache: old books+music result covers B-1 only and one request remains' do
  assert_equal ['B-1'], scope['usable_from_existing'].map { |row| row['requirement_id'] }
  assert_equal ['B-2'], scope['still_missing'].map { |row| row['requirement_id'] }
  assert_equal 1, scope['minimum_request_count']
  assert scope['complete_after_this_round']
end

check 'repair: only the dropped group is redone, history keeps the original' do
  assert c_batch['complete']
  assert_equal ['clearance@~'], c_batch['repairs'].map { |row| row['group'] }
  assert_equal ['/items?category=clearance'], c_batch['repairs'].map { |row| row['sent_path'] }
  originals = store.all.select { |item| item.batch == 'batch-c-repair' && item.repair_for.nil? }
  repairs = store.all.select { |item| item.batch == 'batch-c-repair' && item.repair_for }
  assert_equal 1, originals.length
  assert_equal 1, repairs.length
end

check 'two slots: both requests run inside the budget, no repair needed' do
  assert two_slots['complete']
  assert_equal 2, two_slots['budget_used']
  assert_equal ['/items?category=spring,winter&date=,2026-11-01',
                '/items?category%5B%5D=gadgets&category%5B%5D=widgets'].sort,
               two_slots['executed'].map { |row| row['sent_path'] }.sort
end

check 'stale cache: the carried receipt plus one new request complete the batch' do
  assert stale['complete']
  assert_equal ['B-1'], stale['planned']['preexisting_covered_requirement_ids']
  assert_equal ['B-2'], stale['planned']['newly_covered_requirement_ids']
  assert_equal ['/items?category=books,music'], stale['executed'].map { |row| row['sent_path'] }
end

check 'item lookup: a SKU maps to the conditions whose sent params returned it' do
  item = runner.item_conditions('C-CLEARANCE')
  assert_equal ['C-1'], item['conditions']
  assert_equal [['category', 'present', 0, 'clearance']],
               item['receipts'].first['sent_params'].map { |param| [param['key'], param['state'], param['index'], param['value']] }
end

if $failures.empty?
  puts "\nall checks passed"
else
  warn "\n#{$failures.length} check(s) failed"
  exit 1
end
