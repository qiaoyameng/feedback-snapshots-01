#!/usr/bin/env ruby
# frozen_string_literal: true

# Builds (or advances) the simulated FTP root for GSB1109-PERSONAL-62848.
#
#   ruby scenario/bin/build_fixture.rb v1       # rebuild root at the v1 stage
#   ruby scenario/bin/build_fixture.rb v2       # rebuild v1 then publish v2 withdrawal
#   ruby scenario/bin/build_fixture.rb --root DIR v2
#
# The default root is scenario/ftp_root next to this script's parent.

require_relative "../lib/gsb_recon/dataset"

root = File.expand_path("../ftp_root", __dir__)
stage = "v2"
arguments = ARGV.dup
while arguments.first&.start_with?("--")
  option = arguments.shift
  case option
  when "--root"
    root = File.expand_path(arguments.shift)
  when "--help", "-h"
    puts File.read(__FILE__).split("\n")[1..12].map { |line| line.sub(/\A# ?/, "") }.join("\n")
    exit 0
  else
    warn "unknown option: #{option}"
    exit 1
  end
end
stage = arguments.shift || stage
stage = stage.to_s.sub(/\Av/, "")

builder = GsbRecon::FixtureBuilder.new(root)
builder.build_v1!
puts "built v1 stage at #{root}"
if stage == "2"
  builder.publish_v2!
  puts "published v2 (withdrawal of #{GsbRecon::Dataset::WEEKLY_D3}) at #{root}"
end

total_files = Dir.glob(File.join(root, "**", "*")).count { |path| File.file?(path) }
puts "fixture files: #{total_files}"
