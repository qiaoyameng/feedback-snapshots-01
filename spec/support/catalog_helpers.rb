# frozen_string_literal: true

module CatalogHelpers
  def catalog
    Dry::Schema::Messages::Catalog
  end

  def write_catalog(dir, name, body)
    path = File.join(dir, name)
    File.write(path, body)
    path
  end

  def params_for(path, body = "required(:name).filled(:string)")
    Dry::Schema.Params do
      config.messages.load_paths << path
      instance_eval(body)
    end
  end

  def capture_error
    yield
    nil
  rescue StandardError => error
    error
  end

  def wait_until(timeout: 2)
    deadline = Process.clock_gettime(Process::CLOCK_MONOTONIC) + timeout

    until yield
      if Process.clock_gettime(Process::CLOCK_MONOTONIC) > deadline
        raise "condition not met within #{timeout}s"
      end

      sleep 0.005
    end
  end
end

RSpec.configure do |config|
  config.include CatalogHelpers
end
