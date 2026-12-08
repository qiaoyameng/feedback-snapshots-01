# frozen_string_literal: true

require "dry/schema"
require "dry/schema/messages/catalog"
require "tmpdir"

RSpec.describe "message catalog lifecycle" do
  around do |example|
    catalog.reset!
    example.run
  ensure
    catalog.reset!
  end

  def counting_backend(&hook)
    Class.new(Dry::Schema::Messages::YAML) do
      define_singleton_method(:build_from) do |snapshot, options = {}|
        hook.call
        super(snapshot, options)
      end
    end
  end

  def build_schema(backend, path)
    Dry::Schema.Params do
      config.messages.backend = backend
      config.messages.load_paths << path
      required(:name).filled(:string)
    end
  end

  def safely
    yield
    nil
  rescue StandardError => error
    error
  end

  describe "a shared build that fails" do
    it "permits exactly one retry for the same revision" do
      Dir.mktmpdir do |dir|
        path = write_catalog(dir, "errors.yml", "en:\n  dry_schema:\n    errors:\n      filled?: \"OK\"\n")

        attempts = 0
        backend = counting_backend do
          attempts += 1
          raise ::IOError, "read failure #{attempts}" if attempts.equal?(1)
        end

        threads = Array.new(16) do
          Thread.new { safely { build_schema(backend, path) } }
        end

        expect(threads.map(&:value).compact).to be_empty
        expect(attempts).to be(2)
        expect(catalog.builds).to be(1)
      end
    end

    it "does not mask a later revision once the retry is exhausted" do
      Dir.mktmpdir do |dir|
        path = write_catalog(dir, "errors.yml", "en:\n  dry_schema:\n    errors:\n      filled?: \"OK\"\n")

        attempts = 0
        backend = counting_backend do
          attempts += 1
          raise ::IOError, "read failure #{attempts}" if attempts <= 2
        end

        expect(safely { build_schema(backend, path) }).to be_a(::IOError)

        File.write(path, "en:\n  dry_schema:\n    errors:\n      filled?: \"LATEST\"\n")

        fixed = build_schema(backend, path)

        expect(fixed.(name: "").errors.to_h).to eql(name: ["LATEST"])
        expect(attempts).to be(3)
      end
    end
  end

  describe "a waiter that finishes first" do
    it "does not abort the shared build or the other waiters" do
      Dir.mktmpdir do |dir|
        path = write_catalog(dir, "errors.yml", "en:\n  dry_schema:\n    errors:\n      filled?: \"SHARED\"\n")

        attempting = Queue.new
        release = Queue.new

        backend = counting_backend do
          attempting << true
          release.pop
        end

        owner = Thread.new { safely { build_schema(backend, path) } }
        attempting.pop

        waiters = Array.new(6) do
          Thread.new { safely { build_schema(backend, path) } }
        end

        wait_until { catalog.stats[:waits] >= waiters.size }

        waiters.first.kill
        waiters.first.join

        release << true
        owner.join

        survivors = waiters.drop(1).map do |thread|
          thread.join(5) || raise("waiter did not finish")
          thread.value
        end.compact

        expect(survivors).to be_empty
        expect(catalog.builds).to be(1)
        expect(catalog.failures).to be(0)
      end
    end
  end

  describe "retiring a revision" do
    it "reclaims catalogs of retired revisions" do
      Dir.mktmpdir do |dir|
        path = write_catalog(dir, "errors.yml", "en:\n  dry_schema:\n    errors:\n      filled?: \"V0\"\n")

        schemas = []

        5.times do |i|
          File.write(path, "en:\n  dry_schema:\n    errors:\n      filled?: \"V#{i}\"\n")
          schemas << build_schema(Dry::Schema::Messages::YAML, path)
        end

        expect(catalog.size).to be(5)

        schemas.clear
        wait_until(timeout: 5) { 3.times { GC.start }; catalog.size < 5 }
        expect(catalog.size).to be(0)
      end
    end
  end
end

RSpec.describe "recovering from a shared read failure" do
  around do |example|
    catalog.reset!
    example.run
  ensure
    catalog.reset!
  end

  it "retries once for the same version after a shared read failure" do
    Dir.mktmpdir do |dir|
      path = File.join(dir, "errors.yml")
      File.write(path, "en:\n  dry_schema:\n    errors:\n      filled?: \"RECOVERED\"\n")

      attempts = 0
      backend = Class.new(Dry::Schema::Messages::YAML) do
        define_singleton_method(:build_from) do |snapshot, options = {}|
          attempts += 1
          raise ::IOError, "shared read failure" if attempts.equal?(1)

          super(snapshot, options)
        end
      end

      callers = Array.new(8) do
        Thread.new do
          begin
            Dry::Schema.Params do
              config.messages.backend = backend
              config.messages.load_paths << path
              required(:name).filled(:string)
            end
          rescue StandardError => error
            error
          end
        end
      end

      results = callers.map(&:value)

      expect(results.grep(StandardError)).to be_empty
      expect(attempts).to be(2)
      expect(catalog.builds).to be(1)
      expect(results.map { |schema| schema.message_compiler.messages }.uniq(&:object_id).size).to be(1)
    end
  end
end
