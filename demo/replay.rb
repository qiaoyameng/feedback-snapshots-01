# frozen_string_literal: true

# Demo: the inventory team's three vendors and the three tricky batches.
#
#   demo/record.rb   regenerate the replay sources (the "origin" run)
#   demo/replay.rb   replay every batch from demo/sources and write
#                    demo/run/report.json plus the receipt history
#
# Every executed request is reported with the exact request line HTTParty put
# on the wire and the source file it was replayed from, so each claim can be
# recomputed offline from (actual address, source directory).

$LOAD_PATH.unshift(File.expand_path('../lib', __dir__))
require 'inventory_fetch'
require 'inventory_fetch/runner'
require 'json'
require 'fileutils'

ROOT = File.expand_path(__dir__)
MANIFEST = InventoryFetch::Manifest.load(File.join(ROOT, 'manifest.json'))
RUN_DIR = File.join(ROOT, 'run')
REPORT = File.join(RUN_DIR, 'report.json')
SEED = File.join(ROOT, 'seed', 'receipts.jsonl')

FileUtils.rm_rf(RUN_DIR)
FileUtils.mkdir_p(RUN_DIR)
STORE = InventoryFetch::ReceiptStore.new(File.join(RUN_DIR, 'receipts.jsonl'))

# Carry the previous round's receipt into this round's history unchanged.
File.write(STORE.path, File.read(SEED)) if File.exist?(SEED)

runner = InventoryFetch::Runner.new(MANIFEST, store: STORE, mode: 'replay')
report = { 'batches' => {} }

# The stale-cache answer must be computed against the previous round's history,
# before this round adds any receipt: that is the scope the old result really
# covers, and the floor for this round's requests.
report['stale_cache_scope'] = runner.scope_report('batch-stale-cache')

MANIFEST.batches.each do |batch|
  report['batches'][batch['id']] = runner.run_batch(batch['id'])
end

# The two-slot batch: what the naive split would cost and why it cannot finish.
report['forced_split'] = InventoryFetch::Planner.new(MANIFEST).forced_split('batch-two-slots')

# Item provenance: which conditions a SKU belongs to, from actual sent params.
report['items'] = {
  'A-WIDGET' => runner.item_conditions('A-WIDGET'),
  'C-CLEARANCE' => runner.item_conditions('C-CLEARANCE'),
  'B-BOOK' => runner.item_conditions('B-BOOK')
}

File.write(REPORT, JSON.pretty_generate(report))
puts JSON.pretty_generate(report)
