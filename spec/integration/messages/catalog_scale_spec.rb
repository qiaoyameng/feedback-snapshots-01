# frozen_string_literal: true

require "dry/schema"
require "dry/schema/messages/catalog"
require "tmpdir"
require "objspace"

RSpec.describe "shared message catalogs at scale" do
  around do |example|
    catalog.reset!
    example.run
  ensure
    catalog.reset!
  end

  def write_vocabulary(path, version, size: 60_000)
    File.open(path, "w") do |file|
      file.puts "en:"
      file.puts "  dry_schema:"
      file.puts "    errors:"
      file.puts "      filled?: \"VOCAB#{version}\""

      size.times { |n| file.puts "      key#{n}?: \"msg #{n} of v#{version}\"" }
    end
  end

  def schema_for(path, backend = Dry::Schema::Params)
    builder = backend.equal?(Dry::Schema::Params) ? Dry::Schema.method(:Params) : Dry::Schema.method(:JSON)

    builder.call do
      config.messages.load_paths << path
      required(:name).filled(:string)
    end
  end

  it "shares one catalog per signed content across 32 concurrent calls" do
    Dir.mktmpdir do |dir|
      paths = Array.new(4) do |i|
        path = File.join(dir, "vocab-#{i}.yml")
        write_vocabulary(path, i)
        path
      end

      calls = Array.new(32) do |i|
        Thread.new { schema_for(paths[i % 4]) }
      end

      schemas = calls.map(&:value)
      messages = schemas.map { |schema| schema.message_compiler.messages }

      expect(messages.map(&:object_id).uniq.size).to be(4)
      expect(catalog.builds).to be(4)
      expect(catalog.failures).to be(0)

      # One catalog per signed content, even under another 32-caller wave
      later = Array.new(32) do |i|
        Thread.new { schema_for(paths[i % 4]) }
      end.map(&:value)

      expect(later.map { |schema| schema.message_compiler.messages }.uniq(&:object_id).size).to be(4)
      expect(catalog.builds).to be(4)
    end
  end

  it "keeps results per entry point while sharing the signed vocabulary" do
    Dir.mktmpdir do |dir|
      path = File.join(dir, "vocab.yml")
      write_vocabulary(path, "X", size: 100)

      params = schema_for(path)
      json = schema_for(path, Dry::Schema::JSON)

      expect(params.message_compiler.messages).to equal(json.message_compiler.messages)

      expect(params.(name: "42").to_h).to eql(name: "42")
      expect(json.(name: nil).errors.to_h).to eql(name: ["must be a string"])
    end
  end

  it "retries a failed attempt at most once and does not pollute other entries" do
    Dir.mktmpdir do |dir|
      good = File.join(dir, "good.yml")
      write_vocabulary(good, "GOOD", size: 100)

      broken = File.join(dir, "broken.yml")
      File.write(broken, "en:\n  dry_schema:\n    errors:\n      filled?: [\n")

      3.times { expect { schema_for(broken) }.to raise_error(::StandardError) }

      expect(catalog.builds).to be(0)

      schema = schema_for(good)
      expect(schema.(name: "").errors.to_h).to eql(name: ["VOCABGOOD"])
      expect(catalog.builds).to be(1)
    end
  end

  it "releases retired catalogs so memory stops growing with revisions" do
    Dir.mktmpdir do |dir|
      path = File.join(dir, "vocab.yml")

      schemas = []
      12.times do |i|
        write_vocabulary(path, i, size: 1_000)
        schemas << schema_for(path)
        schemas.shift if schemas.size > 1
      end

      expect(catalog.builds).to be(12)

      schemas.clear
      wait_until(timeout: 5) { 3.times { GC.start }; catalog.size <= 1 }
      expect(catalog.size).to be <= 1

      # Further revisions after release don't raise the retained count again
      more = []
      6.times do |i|
        write_vocabulary(path, "more-#{i}", size: 100)
        more << schema_for(path)
        more.shift
      end

      more.clear
      wait_until(timeout: 5) { 3.times { GC.start }; catalog.size <= 1 }
      expect(catalog.size).to be <= 1
    end
  end
end

RSpec.describe "concurrent catalog revisions" do
  around do |example|
    catalog.reset!
    example.run
  ensure
    catalog.reset!
  end

  def gated_backend(started:, release:)
    Class.new(Dry::Schema::Messages::YAML) do
      define_singleton_method(:build_from) do |snapshot, options = {}|
        started << true
        release.pop
        super(snapshot, options)
      end
    end
  end

  def schema_with(backend, path)
    Dry::Schema.Params do
      config.messages.backend = backend
      config.messages.load_paths << path
      required(:name).filled
    end
  end

  it "keeps two revisions building in flight and returns each its own content" do
    Dir.mktmpdir do |dir|
      first = File.join(dir, "first.yml")
      second = File.join(dir, "second.yml")

      File.write(first, "en:\n  dry_schema:\n    errors:\n      filled?: \"OLD-BATCH\"\n")
      File.write(second, "en:\n  dry_schema:\n    errors:\n      filled?: \"NEW-BATCH\"\n")

      started = Queue.new
      release = Queue.new
      backend = gated_backend(started: started, release: release)

      old_call = Thread.new { schema_with(backend, first) }
      new_call = Thread.new { schema_with(backend, second) }

      wait_until(timeout: 5) { catalog.pending.equal?(2) }

      release << true
      release << true

      old_schema = old_call.value
      new_schema = new_call.value

      expect(old_schema.(name: "").errors.to_h).to eql(name: ["OLD-BATCH"])
      expect(new_schema.(name: "").errors.to_h).to eql(name: ["NEW-BATCH"])
      expect(catalog.builds).to be(2)
    end
  end

  it "does not let a failing temporary override pollute concurrent shared calls" do
    Dir.mktmpdir do |dir|
      good = File.join(dir, "good.yml")
      broken = File.join(dir, "broken.yml")

      File.write(good, "en:\n  dry_schema:\n    errors:\n      filled?: \"SHARED\"\n")
      File.write(broken, "en:\n  dry_schema:\n    errors:\n      filled?: [\n")

      failing = Array.new(8) do
        Thread.new do
          begin
            Dry::Schema.Params do
              config.messages.load_paths << broken
              required(:name).filled
            end
          rescue StandardError => error
            error
          end
        end
      end

      passing = Array.new(24) do
        Thread.new do
          Dry::Schema.Params do
            config.messages.load_paths << good
            required(:name).filled
          end
        end
      end

      failures = failing.map(&:value)
      schemas = passing.map(&:value)

      expect(failures.grep(StandardError).size).to be(8)
      expect(schemas.map { |schema| schema.(name: "").errors.to_h }.uniq)
        .to eql([{name: ["SHARED"]}])
      expect(catalog.builds).to be(1)
    end
  end
end
