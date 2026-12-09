# frozen_string_literal: true

require_relative 'packaging_archive/errors'
require_relative 'packaging_archive/source'
require_relative 'packaging_archive/packaging'
require_relative 'packaging_archive/catalog_edition'
require_relative 'packaging_archive/catalog'
require_relative 'packaging_archive/reception'
require_relative 'packaging_archive/reconciler'
require_relative 'packaging_archive/packaging_usage'
require_relative 'packaging_archive/return_work_order'
require_relative 'packaging_archive/return_planner'
require_relative 'packaging_archive/correction_notice'
require_relative 'packaging_archive/ingestion'

# PackagingArchive keeps old and new packaging catalogs side by side, so every
# signed issuance stays readable under its original case size while new
# receptions resolve against the edition in force on their business date.
module PackagingArchive
  VERSION = '0.1.0'
end
