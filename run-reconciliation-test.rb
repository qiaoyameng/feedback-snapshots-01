#!/usr/bin/env ruby
# frozen_string_literal: true

$LOAD_PATH.unshift(File.expand_path("lib", __dir__))

Dir.glob(File.expand_path("test/reconciliation/test_*.rb", __dir__)).sort.each do |file|
  require file
end

success =
  [ReconciliationModelTest, LedgerScenarioTest, DeliveryManifestTest].all? do |klass|
    puts "== #{klass}"
    klass.run
  end

exit(success)
