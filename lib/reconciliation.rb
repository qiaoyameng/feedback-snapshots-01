# frozen_string_literal: true

require_relative "reconciliation/heading"
require_relative "reconciliation/template_version"
require_relative "reconciliation/template_registry"
require_relative "reconciliation/source_table"
require_relative "reconciliation/entry_status"
require_relative "reconciliation/pending_reason"
require_relative "reconciliation/ledger_entry"
require_relative "reconciliation/snapshot"
require_relative "reconciliation/ledger"
require_relative "reconciliation/delivery/accounting_partition"
require_relative "reconciliation/delivery/page_result"
require_relative "reconciliation/delivery/manifest_decision"
require_relative "reconciliation/delivery/delivery_manifest"

# Reconciliation models receiving supplier CSV tables whose short headings
# change meaning across registered template editions. Values are interpreted
# per registered supplier, issue date and formal template; display-normalized
# heading collisions only let the approved original column reach the books,
# and everything else is held pending with its source and reason.
module Reconciliation
end
