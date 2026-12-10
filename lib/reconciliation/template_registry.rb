# frozen_string_literal: true

require "date"

module Reconciliation
  # Holds the formally registered template editions for every supplier and
  # decides which edition, and therefore which heading interpretation,
  # applies to a document from the issue date recorded on it.
  class TemplateRegistry
    class RegistrationError < StandardError; end

    def initialize
      @versions = Hash.new { |hash, key| hash[key] = [] }
    end

    def register(version)
      versions = @versions[version.supplier_id]
      if versions.any? { |existing| existing.version_id == version.version_id }
        raise RegistrationError,
              "#{version.supplier_id} already has version #{version.version_id}"
      end

      versions << version
      versions.sort_by!(&:effective_from)
      self
    end

    def versions_for(supplier_id)
      @versions[supplier_id].dup
    end

    def registered?(supplier_id)
      @versions.key?(supplier_id) && !@versions[supplier_id].empty?
    end

    def find_version(version_id)
      @versions.each_value do |versions|
        versions.each do |version|
          return version if version.version_id == version_id
        end
      end
      nil
    end

    def supplier_of_version(version_id)
      @versions.each do |supplier_id, versions|
        return supplier_id if versions.any? { |version| version.version_id == version_id }
      end
      nil
    end

    # The newest registered edition already in force on the issue date.
    def version_for(supplier_id, issue_date)
      date = issue_date.is_a?(Date) ? issue_date : Date.parse(issue_date.to_s)
      @versions[supplier_id]
        .select { |version| version.effective_on?(date) }
        .max_by(&:effective_from)
    end

    def interpretation_for(supplier_id, display_heading, issue_date)
      version = version_for(supplier_id, issue_date)
      return nil unless version

      version.concept_for(display_heading)
    end
  end
end
