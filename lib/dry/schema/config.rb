# frozen_string_literal: true

require "dry/core/equalizer"
require "dry/configurable"
require "dry/schema/constants"

module Dry
  module Schema
    # Schema definition configuration class
    #
    # @see DSL#configure
    #
    # @api public
    class Config
      include ::Dry::Configurable
      include ::Dry::Equalizer(:to_h, inspect: false)

      # @!method predicates
      #
      # Return configured predicate registry
      #
      # @return [Schema::PredicateRegistry]
      #
      # @api public
      setting :predicates, default: PredicateRegistry.new, constructor: -> predicates {
        predicates.is_a?(PredicateRegistry) ? predicates : PredicateRegistry.new(predicates)
      }

      # @!method types
      #
      # Return configured container with extra types
      #
      # @return [Hash]
      #
      # @api public
      setting :types, default: ::Dry::Types

      # @!method messages
      #
      # Return configuration for message backend
      #
      # `backend` is `:yaml` (the default), `:i18n`, or an object that responds to
      # `build(options)`, such as a subclass of {Messages::Abstract}. A custom backend's `build`
      # receives only the options for settings defined on {Messages::Abstract}, so settings that a
      # subclass adds keep their defaults unless the subclass sets them.
      #
      # @return [Dry::Configurable::Config]
      #
      # @api public
      setting :messages do
        setting :backend, default: :yaml
        setting :namespace
        setting :load_paths, default: ::Set[DEFAULT_MESSAGES_PATH], constructor: :dup.to_proc
        setting :top_namespace, default: DEFAULT_MESSAGES_ROOT, constructor: :to_s.to_proc
        setting :default_locale
      end

      # @!method validate_keys
      #
      # On/off switch for key validator
      #
      # @return [Boolean]
      #
      # @api public
      setting :validate_keys, default: false

      # @!method source_aliases
      #
      # On/off switch for reading source keys declared with `source:`.
      #
      # When disabled (the default), source keys are ignored and the input
      # is handled exactly as before. When enabled, a key declared as
      #
      #   required(:site).filled(:string, source: :depot)
      #
      # can be read from either `:site` or `:depot`. An explicit `:site`
      # always wins, so a source key never masks a canonical key, and an
      # explicit invalid `:site` is never treated as absent.
      #
      # @return [Boolean]
      #
      # @api public
      setting :source_aliases, default: false

      # @!method key_aliases
      #
      # Alias for {#source_aliases}, for integrations that call the feature
      # "key aliases".
      #
      # @return [Boolean]
      #
      # @api public
      def key_aliases
        config.source_aliases
      end

      # @api public
      def key_aliases=(value)
        config.source_aliases = value
      end

      # @!method input_aliases
      #
      # Alias for {#source_aliases}.
      #
      # @return [Boolean]
      #
      # @api public
      def input_aliases
        config.source_aliases
      end

      # @api public
      def input_aliases=(value)
        config.source_aliases = value
      end

      # @!method source_aliases?
      #
      # Whether source aliases are enabled.
      #
      # @return [Boolean]
      #
      # @api public
      def source_aliases?
        !!config.source_aliases
      end

      # @api private
      def respond_to_missing?(meth, include_private = false)
        super || config.respond_to?(meth, include_private)
      end

      # @api private
      def inspect
        "#<#{self.class} #{to_h.map { |k, v| ["#{k}=", v.inspect] }.map(&:join).join(" ")}>"
      end

      private

      # Forward to the underlying config object
      #
      # @api private
      def method_missing(meth, ...)
        super unless config.respond_to?(meth)
        config.public_send(meth, ...)
      end
    end
  end
end
