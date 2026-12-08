#!/usr/bin/env ruby
# frozen-string-literal: true

# Acceptance runner.  Prints one line per check and exits non-zero if any
# check fails.  Re-running it rebuilds acceptance/work from scratch, so the
# exercise is repeatable without a cleanup step.
#
#   ruby -Ilib acceptance/run_acceptance.rb
#
# The system Ruby on macOS ships with the sqlite3 binding; the pinned Ruby 4
# toolchain used by .feedback does not.  This script therefore prefers the
# system Ruby when the current interpreter cannot load sqlite3.
require 'rbconfig'

ROOT = File.expand_path('..', __dir__)
LIB = File.join(ROOT, 'lib')
ACCEPTANCE_LIB = File.join(ROOT, 'acceptance', 'lib')

def runnable?(interpreter)
  env = { 'GEM_HOME' => nil, 'GEM_PATH' => nil, 'RUBYOPT' => nil, 'BUNDLE_GEMFILE' => nil, 'BUNDLE_PATH' => nil }
  system(env, interpreter, '-I', LIB, '-I', ACCEPTANCE_LIB, '-e',
         'require "sequel"; require "sqlite3"; require "rehearsal"',
         out: File::NULL, err: File::NULL)
end

interpreter = RbConfig.ruby
unless runnable?(interpreter)
  system_ruby = '/usr/bin/ruby'
  abort 'no Ruby with both sequel and sqlite3 bindings found' unless File.executable?(system_ruby) && runnable?(system_ruby)
  env = { 'GEM_HOME' => nil, 'GEM_PATH' => nil, 'RUBYOPT' => nil, 'BUNDLE_GEMFILE' => nil, 'BUNDLE_PATH' => nil }
  exec(env, system_ruby, '-I', LIB, '-I', ACCEPTANCE_LIB, File.join(ROOT, 'acceptance', 'run_acceptance.rb'), *ARGV)
end

$LOAD_PATH.unshift(File.join(ROOT, 'lib'))
$LOAD_PATH.unshift(File.join(ROOT, 'acceptance', 'lib'))
require 'rehearsal'
require 'evidence'

rehearsal = Acceptance::Rehearsal.new(ROOT)
result = rehearsal.run

result[:checks].each do |entry|
  status = entry[:ok] ? 'PASS' : 'FAIL'
  puts format('%-4s %-3s %s', status, entry[:id], entry[:description])
  unless entry[:ok]
    puts "       expected: #{entry[:expected].inspect}"
    puts "       actual:   #{entry[:actual].inspect}"
  end
end

puts
puts "#{result[:passed]} passed, #{result[:failed]} failed"
puts

by_id = result[:checks].each_with_object({}) { |entry, memo| memo[entry[:id]] = entry }
Acceptance::Evidence::QUESTIONS.each do |item|
  verdicts = item[:checks].map { |id| by_id[id] }
  ok = verdicts.compact.all? { |entry| entry[:ok] } && verdicts.none?(&:nil?)
  puts "#{ok ? 'PASS' : 'FAIL'} - #{item[:question]}"
  puts "       checks: #{item[:checks].join(', ')}"
  puts "       #{item[:reading]}"
end

puts
puts "artefacts: #{result[:work_dir]}"
exit(result[:ok] ? 0 : 1)
