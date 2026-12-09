# frozen_string_literal: true

module Dry
  module Schema
    module Inventory
      # Base error for the inventory feature.
      class Error < StandardError; end

      # Validation failure from a public schema entry point or a canonical rule.
      class InvalidDocument < Error
        attr_reader :document_id, :errors

        def initialize(document_id, errors, kind: "document")
          @document_id = document_id
          @errors = errors
          super("#{kind} #{document_id.inspect} failed validation: #{errors.inspect}")
        end
      end

      class InvalidBaselineSpec < Error
        attr_reader :errors

        def initialize(errors)
          @errors = errors
          super("baseline carton specification failed validation: #{errors.inspect}")
        end
      end

      class UnknownRevisionType < Error
        attr_reader :revision_id, :type

        def initialize(revision_id, type)
          @revision_id = revision_id
          @type = type
          super("revision #{revision_id.inspect} has unknown type #{type.inspect}")
        end
      end

      # A delivery or revision id was reused with different content.
      class ConflictingDelivery < Error
        attr_reader :kind, :id

        def initialize(kind, id)
          @kind = kind
          @id = id
          super("#{kind} #{id.inspect} was delivered again with different content")
        end
      end

      class UnknownTarget < Error
        attr_reader :revision_id, :item_id

        def initialize(revision_id, item_id)
          @revision_id = revision_id
          @item_id = item_id
          super("revision #{revision_id.inspect} targets unknown item #{item_id.inspect}")
        end
      end

      class PublishedPeriodLocked < Error
        attr_reader :document_id, :business_dates

        def initialize(document_id, business_dates)
          @document_id = document_id
          @business_dates = business_dates
          super(<<~MSG.strip)
            document #{document_id.inspect} would rewrite published daily reports for
            #{business_dates.map(&:to_s).join(", ")}
          MSG
        end
      end

      class UnknownItem < Error
        attr_reader :item_id

        def initialize(item_id)
          @item_id = item_id
          super("unknown item #{item_id.inspect}")
        end
      end

      class ReplayDivergence < Error
        attr_reader :detail

        def initialize(detail)
          @detail = detail
          super("replay diverged: #{detail}")
        end
      end

      # Crash-injection tests use this to stop between durable steps.
      class SimulatedCrash < Error; end
    end
  end
end
