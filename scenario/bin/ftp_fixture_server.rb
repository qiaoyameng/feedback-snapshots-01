#!/usr/bin/env ruby
# frozen_string_literal: true

# Standalone TCP FTP server for the GSB1109-PERSONAL-62848 scenario root.
#
#   ruby scenario/bin/ftp_fixture_server.rb --root scenario/ftp_root --port 2121
#
# On a machine where binding localhost TCP is allowed, point the reconciler at
# it with:
#   ruby -Ilib scenario/bin/run_demo.rb --transport tcp --port 2121

require_relative "../lib/gsb_recon/dataset"
require_relative "../lib/gsb_recon/ftp_server"

root = File.expand_path("../ftp_root", __dir__)
host = "127.0.0.1"
port = GsbRecon::Dataset::CONTROL_PORT

while ARGV.first&.start_with?("--")
  option = ARGV.shift
  case option
  when "--root" then root = File.expand_path(ARGV.shift)
  when "--host" then host = ARGV.shift
  when "--port" then port = ARGV.shift.to_i
  when "--help", "-h"
    puts "usage: #{$PROGRAM_NAME} [--root DIR] [--host H] [--port P]"
    exit 0
  else
    warn "unknown option: #{option}"
    exit 1
  end
end

unless File.directory?(root)
  warn "FTP root does not exist: #{root} (run scenario/bin/build_fixture.rb v2 first)"
  exit 1
end

GsbRecon::FtpServer.run_tcp(root: root, host: host, port: port)
