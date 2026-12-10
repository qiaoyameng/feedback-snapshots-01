# frozen_string_literal: true

require "digest"
require "fileutils"
require "json"
require "time"

require_relative "../csv" unless defined?(CSV)

class CSV
  # Reconciles metrology CSV files from more than one station into an
  # append-only, exact gram archive.
  #
  # Values are parsed as decimal lexemes, not Ruby floats and not CSV's
  # built-in +:numeric+ converter. A reading keeps its original text,
  # original unit, decimal mark, declared scale, source row, and approved
  # measurement version. Normalised values are exact Rational grams.
  #
  # See doc/csv/measurement_archive.rdoc for the profile, journal, and
  # output format.
  class MeasurementArchive
    class Error < StandardError; end
    class ArchiveError < Error; end
    class ProfileError < Error; end

    SCHEMA_VERSION = 1
  end
end

require_relative "measurement_archive/decimal"
require_relative "measurement_archive/profile"
require_relative "measurement_archive/store"
require_relative "measurement_archive/archive"
