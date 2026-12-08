# frozen_string_literal: true

require "dry/schema"

module Commission
  # 两种原格式各自经过的“实际 Dry::Schema 检验”。
  #
  # 注意：校验的输入不是原始文件哈希，而是经过前置筛选 + 当前显示重排后的
  # 视图载荷（见 DisplayView#payload）。因此 Dry 给出的路径下标是“视图下标”，
  # 必须经 Provenance 才能还原到原签发格位坐标——这正是相邻组错配的根源。
  module Schemas
    VERDICTS = %w[ok fail recheck].freeze

    # JSON 工序表：Dry::Schema.JSON（严格类型，不做参数强转）。
    JSON_SCHEMA = Dry::Schema.JSON do
      required(:format).filled(:string)
      required(:sheet_id).filled(:string)
      required(:title).filled(:string)
      required(:issued_at).filled(:string)
      required(:groups).array(:hash) do
        required(:group_id).filled(:string)
        required(:group_title).filled(:string)
        required(:order).filled(:integer)
        required(:processes).array(:hash) do
          required(:cell).filled(:string)
          required(:display_no).filled(:string)
          required(:code).filled(:string)
          required(:name).filled(:string)
          required(:verdict).filled(:string, included_in?: Commission::Schemas::VERDICTS)
          optional(:torque).maybe(:float)
          optional(:status).maybe(:string)
          optional(:supplement_of).maybe(:string)
          optional(:correction_id).maybe(:string)
        end
      end
    end

    # 旧柜台表单解析后的哈希：Dry::Schema.define（普通哈希严格校验）。
    COUNTER_SCHEMA = Dry::Schema.define do
      required(:format).filled(:string)
      required(:form_id).filled(:string)
      required(:title).filled(:string)
      required(:issued_at).filled(:string)
      required(:groups).array(:hash) do
        required(:group_code).filled(:string)
        required(:group_title).filled(:string)
        required(:order).filled(:integer)
        required(:slots).array(:hash) do
          required(:cell_ref).filled(:string)
          required(:display_no).filled(:string)
          required(:code).filled(:string)
          required(:name).filled(:string)
          required(:verdict).filled(:string, included_in?: Commission::Schemas::VERDICTS)
          optional(:torque).maybe(:float)
          optional(:status).maybe(:string)
          optional(:supplement_of).maybe(:string)
          optional(:correction_id).maybe(:string)
        end
      end
    end

    SCHEMAS = {
      FORMAT_JSON => JSON_SCHEMA,
      FORMAT_COUNTER => COUNTER_SCHEMA
    }.freeze

    # Dry 错误谓词 -> 回执里的局部错误类别。
    #   key?       键不存在          -> missing（原本没填的槽）
    #   filled?    空字符串          -> registered_blank（已登记空格）
    #   str?/float?/int?             -> type（局部类型路径）
    #   included_in?                 -> inclusion（取值不在工序结论枚举内）
    def self.classify(error)
      case error.predicate
      when :key? then "missing"
      when :filled? then "registered_blank"
      when :str?, :float?, :int?, :bool? then "type"
      when :included_in? then "inclusion"
      else error.predicate.to_s
      end
    end

    def self.for(format)
      SCHEMAS.fetch(format) do
        raise ArgumentError, "未知格式 #{format.inspect}"
      end
    end

    # 路径里内层数组的段名（两种格式不同）。
    def self.inner_segment(format)
      case format
      when FORMAT_JSON then :processes
      when FORMAT_COUNTER then :slots
      else raise ArgumentError, format.inspect
      end
    end

    def self.outer_segment(_format)
      :groups
    end
  end
end
