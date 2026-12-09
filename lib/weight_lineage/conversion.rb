# frozen_string_literal: true

require 'json'
require 'digest'
require_relative 'decimal_helper'

module WeightLineage
  class ConversionCredential
    APPROVED = 'approved'
    PENDING = 'pending'
    REVOKED = 'revoked'

    attr_reader :id, :version, :from_unit, :to_unit, :factor, :status,
                :approved_at, :issued_by, :basis, :batch_id, :source_file

    def initialize(attributes = {})
      @id = attributes['id'] || attributes[:id]
      @version = attributes['version'] || attributes[:version] || @id
      @from_unit = ConversionCredential.normalize_unit(attributes['from_unit'] || attributes[:from_unit])
      @to_unit = ConversionCredential.normalize_unit(attributes['to_unit'] || attributes[:to_unit])
      factor_text = attributes['factor'] || attributes[:factor]
      @factor = DecimalHelper.parse(factor_text) || BigDecimal('1')
      @status = (attributes['status'] || attributes[:status] || PENDING).to_s
      @approved_at = attributes['approved_at'] || attributes[:approved_at]
      @issued_by = attributes['issued_by'] || attributes[:issued_by]
      @basis = attributes['basis'] || attributes[:basis]
      @batch_id = attributes['batch_id'] || attributes[:batch_id]
      @source_file = attributes['source_file'] || attributes[:source_file]
    end

    def approved?
      status == APPROVED
    end

    def identity?
      from_unit == to_unit
    end

    def applies?(from, to)
      ConversionCredential.normalize_unit(from) == from_unit &&
        ConversionCredential.normalize_unit(to) == to_unit
    end

    def convert(value)
      decimal = value.is_a?(BigDecimal) ? value : DecimalHelper.parse(value)
      raise ArgumentError, "cannot convert non-numeric value: #{value.inspect}" if decimal.nil?

      decimal * factor
    end

    def fingerprint
      payload = [id, version, from_unit, to_unit, DecimalHelper.format(factor), status]
      Digest::SHA256.hexdigest(JSON.generate(payload))[0, 16]
    end

    def to_h
      {
        'id' => id,
        'version' => version,
        'from_unit' => from_unit,
        'to_unit' => to_unit,
        'factor' => DecimalHelper.format(factor),
        'status' => status,
        'approved' => approved?,
        'approved_at' => approved_at,
        'issued_by' => issued_by,
        'basis' => basis,
        'batch_id' => batch_id,
        'source_file' => source_file,
        'fingerprint' => fingerprint
      }
    end

    def self.normalize_unit(unit)
      unit.to_s.strip.downcase.gsub(/[\s_()（）]/, '')
    end
  end

  class ConversionRegistry
    attr_reader :credentials, :credential_files

    def initialize(credentials = [], credential_files = [])
      @credentials = credentials
      @credential_files = credential_files
    end

    def self.from_task(task_dir, contract, ledger = nil, state = nil)
      credentials = []
      files = []

      Array(contract.inline_conversions).each do |raw|
        credential = ConversionCredential.new(raw)
        credentials << credential
      end

      Array(contract.conversion_files).each do |relative_path|
        path = File.join(task_dir, relative_path)
        files << { path: relative_path, absolute: path }
        next unless File.file?(path)

        digest = Digest::SHA256.file(path).hexdigest
        ledger&.record_credential_file(relative_path, digest)
        state&.remember_file(relative_path, path, digest)
        payload = JSON.parse(File.read(path))
        raw_credentials =
          case payload
          when Array then payload
          when Hash
            payload['credentials'] || payload[:credentials] || [payload]
          else []
          end
        raw_credentials.each do |raw|
          raw = raw.dup
          raw['source_file'] ||= relative_path
          credentials << ConversionCredential.new(raw)
        end
      end

      new(credentials, files)
    end

    def resolve(from_unit, to_unit, preferred_id = nil)
      from = ConversionCredential.normalize_unit(from_unit)
      to = ConversionCredential.normalize_unit(to_unit)

      if from == to
        identity = ConversionCredential.new(
          'id' => 'IDENTITY_SAME_UNIT',
          'version' => 'self',
          'from_unit' => from,
          'to_unit' => to,
          'factor' => '1',
          'status' => ConversionCredential::APPROVED,
          'basis' => '同一计量单位，无需换算凭据'
        )
        return ConversionResolution.new(identity, BigDecimal('1'), true)
      end

      matches = credentials.select { |credential| credential.applies?(from, to) }
      approved = matches.select(&:approved?)
      preferred = approved.find { |credential| credential.id == preferred_id }
      chosen = preferred || latest_approved(approved)

      if chosen.nil?
        pending = matches.reject(&:approved?)
        reason =
          if pending.any?
            "换算凭据存在但未签批（#{pending.map(&:id).join(', ')}），不能证实 #{from}→#{to}"
          else
            "缺少已批准的 #{from}→#{to} 换算凭据"
          end
        raise UnverifiableConversionError.new(reason, unit_from: from, unit_to: to)
      end

      ConversionResolution.new(chosen, chosen.factor, false)
    end

    def all_for_pair(from_unit, to_unit)
      from = ConversionCredential.normalize_unit(from_unit)
      to = ConversionCredential.normalize_unit(to_unit)
      credentials.select { |credential| credential.applies?(from, to) }
    end

    private

    def latest_approved(approved)
      approved.max_by do |credential|
        [credential.approved_at.to_s, credential.version.to_s, credential.id.to_s]
      end
    end
  end

  class ConversionResolution
    attr_reader :credential, :factor, :identity

    def initialize(credential, factor, identity)
      @credential = credential
      @factor = factor
      @identity = identity
    end

    def normalize(value)
      decimal = DecimalHelper.parse(value)
      return nil if decimal.nil?

      decimal * factor
    end

    def trace
      credential.to_h.merge('applied_factor' => DecimalHelper.format(factor))
    end
  end
end
