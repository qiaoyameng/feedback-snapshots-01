# frozen_string_literal: true

# Records the demo's replayable source directories.
#
# This is the "origin" run. It defines what each vendor answers for a given
# request line, including the case where vendor c silently drops one group.
# The evidence run (demo/replay.rb) only reads these bytes from disk.

$LOAD_PATH.unshift(File.expand_path('../lib', __dir__))
require 'inventory_fetch'
require 'inventory_fetch/runner'
require 'json'
require 'fileutils'

ROOT = File.expand_path(__dir__)
MANIFEST = InventoryFetch::Manifest.load(File.join(ROOT, 'manifest.json'))

RESPONSES = {
  'a' => lambda do |requirements|
    categories = requirements.flat_map(&:categories).sort
    if categories == %w[gadgets widgets]
      {
        'items' => [
          { 'sku' => 'A-WIDGET', 'groups' => ['A-1'], 'source' => 'vendor-a/intersection' },
          { 'sku' => 'A-GADGET', 'groups' => ['A-1'], 'source' => 'vendor-a/intersection' }
        ],
        'served_groups' => ['A-1']
      }
    else
      { 'items' => [], 'served_groups' => [] }
    end
  end,
  'b' => lambda do |_requirements|
    {
      'items' => [
        { 'sku' => 'B-BOOK', 'groups' => ['B-1'], 'source' => 'vendor-b/union' },
        { 'sku' => 'B-MUSIC', 'groups' => ['B-1'], 'source' => 'vendor-b/union' }
      ],
      'served_groups' => ['B-1']
    }
  end,
  # Vendor c is recorded as omitting the unsent-date group from a combined
  # three-pair response, but serving it when asked on its own. That models the
  # under-reported group the inventory team saw.
  'c' => lambda do |requirements|
    pairs = requirements.map(&:pair)
    served = if pairs.length >= 3
               pairs.reject { |(_category, date)| date == InventoryFetch::Condition::UNSENT }
             else
               pairs
             end
    items = served.map do |(category, date)|
      {
        'sku' => "C-#{category.upcase}",
        'groups' => [InventoryFetch::Condition.group_key(category, date)],
        'source' => "vendor-c/#{category}/#{date == InventoryFetch::Condition::UNSENT ? 'unsent' : date}"
      }
    end
    groups = served.map { |category, date| InventoryFetch::Condition.group_key(category, date) }
    { 'items' => items, 'served_groups' => groups }
  end
}.freeze

writers = MANIFEST.source_dirs.to_h do |vendor, dir|
  full = File.expand_path(dir, ROOT)
  FileUtils.rm_rf(full)
  [vendor, InventoryFetch::SourceWriter.new(full, normalizer: MANIFEST.normalizer(vendor))]
end

recorded = []

record = lambda do |vendor, requirements|
  writer = writers.fetch(vendor)
  payload = RESPONSES.fetch(vendor).call(requirements)
  transport = InventoryFetch::Transport.new do |raw|
    body = writer.respond(raw.path, payload)
    response = Net::HTTPOK.new('1.1', '200', 'OK')
    response['content-type'] = 'application/json'
    response.instance_variable_set(:@body, body)
    response.instance_variable_set(:@read, true)
    response
  end
  execution = InventoryFetch::Execution.new(
    vendor: vendor,
    base_uri: MANIFEST.base_uri(vendor),
    path: MANIFEST.items_path(vendor),
    transport: transport,
    normalizer: MANIFEST.normalizer(vendor)
  )
  execution.call(requirements)
  recorded << { 'vendor' => vendor, 'path' => transport.last_path }
end

requirements = MANIFEST.all_requirements
find = ->(id) { requirements.find { |requirement| requirement.id == id } }

# batch-c-repair: one three-group request, whose response drops clearance.
record.call('c', [find.call('C-1:winter@2026-11-01'), find.call('C-1:spring@='), find.call('C-1:clearance@~')])

# The repair for clearance alone: no date sent at all, not an empty date.
record.call('c', [find.call('C-1:clearance@~')])

# batch-two-slots: vendor a intersection and the two-value vendor c request.
record.call('a', [find.call('A-1')])
record.call('c', [find.call('C-1:winter@2026-11-01'), find.call('C-1:spring@=')])

# batch-b-union
record.call('b', [find.call('B-1')])

puts JSON.pretty_generate(recorded)
