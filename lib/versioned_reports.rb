# frozen_string_literal: true

require 'time'
require_relative 'versioned_reports/models'
require_relative 'versioned_reports/materializer'
require_relative 'versioned_reports/reader'
require_relative 'versioned_reports/ledger'

module VersionedReports
  VERSION = '0.1.0'

  module_function

  # 便捷构造：一份全量底稿报文。
  def full_packet(packet_id:, business_date:, baseline:, edition:, lines:, received_at:)
    Packet.new(packet_id: packet_id, business_date: business_date, baseline: baseline,
               edition: edition, kind: :full, payload: { lines: lines },
               received_at: received_at)
  end

  # 便捷构造：一份局部更正报文。amends_edition 明示它更正的版次。
  def correction_packet(packet_id:, business_date:, baseline:, edition:, amends_edition:,
                        lines:, received_at:)
    Packet.new(packet_id: packet_id, business_date: business_date, baseline: baseline,
               edition: edition, kind: :correction,
               payload: { amends_edition: amends_edition, lines: lines },
               received_at: received_at)
  end

  # 便捷构造：一份同一请求内的跨区转移报文，同时引用两份地区基线。
  def transfer_packet(packet_id:, business_date:, baselines:, moves:, received_at:)
    Packet.new(packet_id: packet_id, business_date: business_date,
               baseline: baselines.join('+'), edition: nil, kind: :transfer,
               payload: { baselines: baselines, moves: moves },
               received_at: received_at)
  end
end
