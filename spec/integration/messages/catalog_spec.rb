# frozen_string_literal: true

require "dry/schema"
require "dry/schema/messages/catalog"
require "tmpdir"

RSpec.describe Dry::Schema::Messages::Catalog do
  around do |example|
    catalog.reset!
    example.run
  ensure
    catalog.reset!
  end

  describe "sharing one signed catalog" do
    it "shares a YAML catalog between Params and JSON processors of the same content" do
      params = Dry::Schema.Params { required(:name).filled(:string) }
      json = Dry::Schema.JSON { required(:name).filled(:string) }

      expect(params.message_compiler.messages).to equal(json.message_compiler.messages)
      expect(params.(name: "").errors.to_h).to eql(name: ["must be filled"])
      expect(json.(name: nil).errors.to_h).to eql(name: ["must be a string"])
    end

    it "builds one catalog once for many concurrently created processors" do
      before = catalog.builds

      threads = Array.new(32) do
        Thread.new { Dry::Schema.Params { required(:name).filled(:string) } }
      end

      schemas = threads.map(&:value)
      messages = schemas.map { |schema| schema.message_compiler.messages }

      expect(messages.map(&:object_id).uniq.size).to be(1)
      expect(catalog.builds - before).to be <= 1
    end

    it "keeps per-call temporary overrides isolated from shared catalogs" do
      Dir.mktmpdir do |dir|
        one = write_catalog(dir, "one.yml", "en:\n  dry_schema:\n    errors:\n      filled?: \"ONE\"\n")
        two = write_catalog(dir, "two.yml", "en:\n  dry_schema:\n    errors:\n      filled?: \"TWO\"\n")

        first = params_for(one, "required(:name).filled")
        second = params_for(two, "required(:name).filled")

        expect(first.(name: "").errors.to_h).to eql(name: ["ONE"])
        expect(second.(name: "").errors.to_h).to eql(name: ["TWO"])
        expect(first.(name: "").errors.to_h).to eql(name: ["ONE"])
        expect(second.message_compiler.messages.config.load_paths).to include(two)
      end
    end

    it "keeps params coercion and JSON types per processor while errors keep nested paths" do
      params = Dry::Schema.Params { required(:age).value(:integer) }
      json = Dry::Schema.JSON do
        required(:user).hash do
          required(:age).value(:integer)
        end
      end

      expect(params.(age: "42").to_h).to eql(age: 42)
      expect(json.(user: {age: "42"}).errors.to_h)
        .to eql(user: {age: ["must be an integer"]})
    end
  end

  describe "revisions" do
    it "resolves both in-flight revisions independently" do
      Dir.mktmpdir do |dir|
        path = write_catalog(dir, "errors.yml", "en:\n  dry_schema:\n    errors:\n      filled?: \"FIRST\"\n")
        first = params_for(path, "required(:name).filled")

        expect(first.(name: "").errors.to_h).to eql(name: ["FIRST"])

        File.write(path, "en:\n  dry_schema:\n    errors:\n      filled?: \"SECOND\"\n")
        second = params_for(path, "required(:name).filled")

        expect(first.(name: "").errors.to_h).to eql(name: ["FIRST"])
        expect(second.(name: "").errors.to_h).to eql(name: ["SECOND"])

        results = Array.new(32) do |i|
          Thread.new { (i.even? ? first : second).(name: "").errors.to_h }
        end.map(&:value)

        expect(results.map { |r| r[:name].first }.tally)
          .to eql("FIRST" => 16, "SECOND" => 16)
      end
    end

    it "shares a failure, retries it once, and never masks a later revision" do
      Dir.mktmpdir do |dir|
        path = write_catalog(dir, "errors.yml", "en:\n  dry_schema:\n    errors:\n      filled?: [\n")

        failures = Thread.new { err = nil; 8.times { |_| err ||= capture_error { params_for(path) } }; err }
        expect(failures.value).to be_a(StandardError)
        expect(catalog.builds).to be(0)

        File.write(path, "en:\n  dry_schema:\n    errors:\n      filled?: \"SECOND\"\n")

        fixed = params_for(path, "required(:name).filled")
        expect(fixed.(name: "").errors.to_h).to eql(name: ["SECOND"])
        expect(catalog.builds).to be >= 1
      end
    end
  end
end
