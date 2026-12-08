# frozen_string_literal: true

require "fileutils"

module Warehouse
  module Tmp
    module_function

    def base
      File.expand_path("../../tmp", __dir__)
    end

    def root(name)
      path = File.join(base, name)
      FileUtils.rm_rf(path)
      FileUtils.mkdir_p(path)
      path
    end
  end
end
