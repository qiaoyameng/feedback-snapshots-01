# frozen_string_literal: true

module Warehouse
  # Half-open minute intervals [from, to) within one day, measured from 00:00.
  module Clock
    module_function

    def parse(value)
      return nil if value.nil?
      return 1440 if value == "24:00"

      hour, minute = value.split(":").map(&:to_i)
      (hour * 60) + minute
    end

    def label(minutes)
      Kernel.format("%02d:%02d", minutes / 60, minutes % 60)
    end
  end

  module Projection
    DEFAULT_BASE = "启用"
    DAY = [0, 1440].freeze

    module_function

    # Correct projection for one generation.
    #
    # * events are isolated per generation by the caller
    # * ordering is logical source order, never arrival order
    # * report-only re-deliveries are inert
    # * a withdrawal subtracts only its own window from event windows, and
    #   can leave zero, one or two surviving pieces of an event
    def project(events, base: DEFAULT_BASE, as_of: 720, retractions: [])
      cuts = retractions.map { |retraction| normalize(retraction["window"]) }
      prepared = events.filter_map do |event|
        next if event["kind"] == "report_only"
        next if event["window"].nil?

        windows = subtract(event["window"], cuts)
        next if windows.empty?

        event.merge("effective_windows" => windows)
      end
      prepared.sort_by! { |event| order_key(event) }

      marks = [0, 1440]
      prepared.each { |event| event["effective_windows"].each { |window| marks.concat(window) } }
      marks = marks.uniq.sort

      segments = []
      marks.each_cons(2) do |from, to|
        next if to <= from

        status, evidence = resolve(prepared, from)
        previous = segments.last
        if previous && previous["status"] == status
          previous["to"] = to
          previous["sources"] << evidence if evidence
        else
          segments << {
            "from" => from,
            "to" => to,
            "from_label" => Clock.label(from),
            "to_label" => Clock.label(to),
            "status" => status,
            "sources" => evidence ? [evidence] : []
          }
        end
      end

      {
        "segments" => segments,
        "status" => status_at(segments, as_of, base),
        "minutes_by_status" => minutes_by_status(segments)
      }
    end

    # Reproduces the two reported regressions on purpose:
    # * both generations share one arrival-ordered stream, so a late old
    #   event or a report-only re-delivery wins over a newer gen2 status;
    # * a withdrawal is treated as "everything that matches this slot/day",
    #   even though the signed withdrawal only covered a 15-minute window.
    def naive(events, base: DEFAULT_BASE, as_of: 720, retractions: [])
      withdrawn = retractions.any? ? [DAY] : []
      prepared = events.map do |event|
        if event["kind"] == "report_only"
          event.merge(
            "effective_windows" => subtract([0, 1440], withdrawn).any? ? [[0, 1440]] : [],
            "status_intent" => "待核"
          )
        elsif event["window"].nil?
          event.merge("effective_windows" => [])
        else
          event.merge("effective_windows" => subtract(event["window"], withdrawn))
        end
      end
      prepared.sort_by! { |event| [event["received_seq"], event["revision"]] }

      marks = [0, 1440]
      prepared.each { |event| event["effective_windows"].each { |window| marks.concat(window) } }
      marks = marks.uniq.sort

      segments = []
      marks.each_cons(2) do |from, to|
        next if to <= from

        status, evidence = resolve(prepared, from, base)
        previous = segments.last
        if previous && previous["status"] == status
          previous["to"] = to
          previous["sources"] << evidence if evidence
        else
          segments << {
            "from" => from,
            "to" => to,
            "from_label" => Clock.label(from),
            "to_label" => Clock.label(to),
            "status" => status,
            "sources" => evidence ? [evidence] : []
          }
        end
      end
      {
        "segments" => segments,
        "status" => status_at(segments, as_of, base),
        "minutes_by_status" => minutes_by_status(segments)
      }
    end

    def resolve(events, at, base = DEFAULT_BASE)
      state = base
      winner = nil
      events.each do |event|
        next unless event["effective_windows"].any? { |window| at >= window[0] && at < window[1] }
        next if event["status_intent"] == "inherit"

        state = event["status_intent"]
        winner = event
      end
      [state, winner && {
         "event_id" => winner["event_id"],
         "generation" => winner["generation"],
         "source_seq" => winner["source_seq"],
         "revision" => winner["revision"],
         "received_seq" => winner["received_seq"],
         "status_intent" => winner["status_intent"],
         "raw" => winner["evidence"]
       }]
    end

    def order_key(event)
      [event["source_seq"].to_i, event["revision"].to_i, event["received_seq"].to_i]
    end

    def normalize(window)
      [window[0].nil? ? 0 : window[0], window[1].nil? ? 1440 : window[1]]
    end

    def subtract(window, cuts)
      pieces = [normalize(window)]
      cuts.each do |cut|
        next if cut[1] <= cut[0]

        pieces = pieces.flat_map do |piece|
          if cut[1] <= piece[0] || cut[0] >= piece[1]
            [piece]
          else
            result = []
            result << [piece[0], cut[0]] if piece[0] < cut[0]
            result << [cut[1], piece[1]] if cut[1] < piece[1]
            result
          end
        end
        break if pieces.empty?
      end
      pieces.select { |piece| piece[1] > piece[0] }
    end

    def status_at(segments, at, base)
      found = segments.find { |segment| at >= segment["from"] && at < segment["to"] }
      found ? found["status"] : base
    end

    def minutes_by_status(segments)
      tally = Hash.new(0)
      segments.each { |segment| tally[segment["status"]] += segment["to"] - segment["from"] }
      tally
    end
  end
end
