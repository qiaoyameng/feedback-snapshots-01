# frozen_string_literal: true

# Requiring this file switches the new-format integration on. Removing it
# (and the two files it pulls in) removes the gen2 ingestion path; already
# signed gen2 documents remain readable through Warehouse::Archive.
require_relative "gen2_schema"
require_relative "gen2_events"
require_relative "../integration"

module Warehouse
  Integration.enable_gen2!
end
