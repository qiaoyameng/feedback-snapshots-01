# frozen_string_literal: true

# Recomputes a single request from a source directory, without trusting any
# stored receipt. Use this to check the evidence trail:
#
#   ruby demo/verify.rb SOURCE_DIR "/items?category=a&date=x"
#
# It parses the request line, matches it byte-for-byte in SOURCE_DIR's
# manifest.json, hashes the body, and prints the lossless parameters.

$LOAD_PATH.unshift(File.expand_path('../lib', __dir__))
require 'inventory_fetch'
require 'digest'
require 'json'

if ARGV.length != 2
  warn 'usage: ruby demo/verify.rb SOURCE_DIR "REQUEST_LINE"'
  exit 1
end

source_dir, request_line = ARGV
source = InventoryFetch::SourceDir.new(File.expand_path(source_dir))
entry = source.find(request_line)
unless entry
  warn "no entry for #{request_line.inspect} in #{source_dir}/manifest.json"
  warn "available entries:"
  source.entries.each { |item| warn "  #{item.path}" }
  exit 2
end

body = File.read(File.join(source.root, entry.file))
style = source.normalizer == 'json' ? :csv : :repeat
params = InventoryFetch::Wire.parse(request_line.split('?', 2)[1].to_s, style: style)

puts JSON.pretty_generate(
  'source_dir' => File.expand_path(source_dir),
  'request_line' => request_line,
  'normalizer' => source.normalizer,
  'body_file' => entry.file,
  'status' => entry.status,
  'body_sha256' => Digest::SHA256.hexdigest(body),
  'params' => params.map(&:to_h),
  'body' => JSON.parse(body)
)
