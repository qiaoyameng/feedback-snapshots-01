# frozen_string_literal: true

# Convenience entry point for the freight quarter/partition archiver.
# The implementation lives with the Net::FTP library.
require_relative "net/ftp/freight_archive"

# Shortcut so `require "freight_archive"` works as well.
FreightArchive
