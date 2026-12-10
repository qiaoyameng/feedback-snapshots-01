# frozen_string_literal: true

module MeterReconciliation
  module DemoFixture
    module_function

    EVENT_HEADERS = %w[event_no device_id cycle_id shift_date shift occurred_at reading sequence].freeze

    def write_case(root)
      FileUtils.mkdir_p(File.join(root, "corrections"))
      write_devices(File.join(root, "devices.csv"))
      write_work_orders(File.join(root, "work_orders.csv"))
      write_restarts(File.join(root, "restart_results.csv"))
      write_terminal_events(File.join(root, "terminal_events.csv"))
      write_supplement(File.join(root, "handover_supplement.csv"))
      write_late_correction(File.join(root, "corrections", "late_correction_d04.csv"))
      root
    end

    def write_hundred_case(root)
      FileUtils.mkdir_p(root)
      CsvIo.write_csv(
        File.join(root, "devices.csv"), %w[device_id device_name confirmed],
        [{ "device_id" => "D10", "device_name" => "百件常态机台", "confirmed" => "true" }]
      )
      CsvIo.write_csv(
        File.join(root, "work_orders.csv"),
        %w[work_order_id device_id cycle_id opening_total issued_at confirmed cycle_signature],
        [{
          "work_order_id" => "WO-D10-01", "device_id" => "D10", "cycle_id" => "CYC-D10-1",
          "opening_total" => "1000", "issued_at" => "2026-12-12 07:30:00",
          "confirmed" => "true", "cycle_signature" => "SIGN-D10-CYC1"
        }]
      )
      CsvIo.write_csv(File.join(root, "events_hundred.csv"), EVENT_HEADERS, hundred_event_rows)
      root
    end

    def write_devices(path)
      CsvIo.write_csv(
        path, %w[device_id device_name confirmed],
        [
          { "device_id" => "D01", "device_name" => "一号计量机", "confirmed" => "true" },
          { "device_id" => "D02", "device_name" => "二号计量机", "confirmed" => "true" },
          { "device_id" => "D03", "device_name" => "三号计量机", "confirmed" => "true" },
          { "device_id" => "D04", "device_name" => "四号计量机", "confirmed" => "true" }
        ]
      )
    end

    def write_work_orders(path)
      CsvIo.write_csv(
        path,
        %w[work_order_id device_id cycle_id opening_total issued_at confirmed cycle_signature],
        [
          wo("WO-D01-01", "D01", "CYC-D01-20261210", "1000", "2026-12-10 07:30:00", "SIGN-D01-CYC1"),
          wo("WO-D02-01", "D02", "CYC-D02-20261211", "500", "2026-12-11 07:30:00", "SIGN-D02-CYC1"),
          wo("WO-D03-01", "D03", "CYC-D03-20261211", "280", "2026-12-11 08:30:00", "SIGN-D03-CYC1"),
          wo("WO-D04-01", "D04", "CYC-D04-20261211", "1000", "2026-12-11 07:30:00", "SIGN-D04-CYC1")
        ]
      )
    end

    def write_restarts(path)
      CsvIo.write_csv(
        path,
        %w[restart_id device_id cycle_id restarted_at shift baseline_reading confirmed result_ref],
        [
          {
            "restart_id" => "RR-D01-01", "device_id" => "D01", "cycle_id" => "CYC-D01-20261210",
            "restarted_at" => "2026-12-10 18:30:00", "shift" => "B", "baseline_reading" => "0",
            "confirmed" => "true", "result_ref" => "RESTART-RESULT-D01-01"
          },
          {
            "restart_id" => "RR-D01-02", "device_id" => "D01", "cycle_id" => "CYC-D01-20261210",
            "restarted_at" => "2026-12-11 02:00:00", "shift" => "C", "baseline_reading" => "0",
            "confirmed" => "true", "result_ref" => "RESTART-RESULT-D01-02"
          },
          {
            "restart_id" => "RR-D03-01", "device_id" => "D03", "cycle_id" => "CYC-D03-20261211",
            "restarted_at" => "2026-12-11 17:20:00", "shift" => "B", "baseline_reading" => "0",
            "confirmed" => "false", "result_ref" => "RESTART-RESULT-D03-01"
          }
        ]
      )
    end

    def write_terminal_events(path)
      CsvIo.write_csv(path, EVENT_HEADERS, terminal_event_rows)
    end

    def write_supplement(path)
      CsvIo.write_csv(
        path, EVENT_HEADERS,
        [
          event_row("E03", "D01", "CYC-D01-20261210", "2026-12-10", "A",
                    "2026-12-10 15:50:00", "1025", "3"),
          event_row("E04", "D01", "CYC-D01-20261210", "2026-12-10", "B",
                    "2026-12-10 16:40:00", "1040", "4")
        ]
      )
    end

    def write_late_correction(path)
      CsvIo.write_csv(
        path,
        %w[correction_id device_id cycle_id target_event_no old_reading corrected_reading
           approved approved_at reason],
        [{
          "correction_id" => "CR-D04-01", "device_id" => "D04", "cycle_id" => "CYC-D04-20261211",
          "target_event_no" => "H04", "old_reading" => "1040", "corrected_reading" => "1046",
          "approved" => "true", "approved_at" => "2026-12-12 09:30:00",
          "reason" => "迟到正式勘误：H04 点名实际旧读数 1040，获准修订为 1046"
        }]
      )
    end

    def terminal_event_rows
      [
        event_row("E01", "D01", "CYC-D01-20261210", "2026-12-10", "A", "2026-12-10 08:10:00", "1010", "1"),
        event_row("E02", "D01", "CYC-D01-20261210", "2026-12-10", "A", "2026-12-10 11:20:00", "1025", "2"),
        event_row("E03", "D01", "CYC-D01-20261210", "2026-12-10", "A", "2026-12-10 15:50:00", "1025", "3"),
        event_row("E04", "D01", "CYC-D01-20261210", "2026-12-10", "B", "2026-12-10 16:40:00", "1040", "4"),
        event_row("E05", "D01", "CYC-D01-20261210", "2026-12-10", "B", "2026-12-10 20:10:00", "12", "5"),
        event_row("E06", "D01", "CYC-D01-20261210", "2026-12-10", "B", "2026-12-10 22:40:00", "30", "6"),
        event_row("E07", "D01", "CYC-D01-20261210", "2026-12-11", "C", "2026-12-11 00:10:00", "45", "7"),
        event_row("E08", "D01", "CYC-D01-20261210", "2026-12-11", "C", "2026-12-11 07:50:00", "8", "8"),
        event_row("E09", "D01", "CYC-D01-20261210", "2026-12-11", "A", "2026-12-11 09:10:00", "20", "9"),
        event_row("F01", "D02", "CYC-D02-20261211", "2026-12-11", "A", "2026-12-11 08:20:00", "506", "1"),
        event_row("F02", "D02", "CYC-D02-20261211", "2026-12-11", "A", "2026-12-11 15:30:00", "520", "2"),
        event_row("F03", "D02", "CYC-D02-20261211", "2026-12-11", "B", "2026-12-11 17:10:00", "535", "3"),
        event_row("G01", "D03", "CYC-D03-20261211", "2026-12-11", "A", "2026-12-11 09:00:00", "300", "1"),
        event_row("G02", "D03", "CYC-D03-20261211", "2026-12-11", "B", "2026-12-11 17:30:00", "150", "2"),
        event_row("H01", "D04", "CYC-D04-20261211", "2026-12-11", "A", "2026-12-11 08:05:00", "1010", "1"),
        event_row("H02", "D04", "CYC-D04-20261211", "2026-12-11", "A", "2026-12-11 11:30:00", "1020", "2"),
        event_row("H03", "D04", "CYC-D04-20261211", "2026-12-11", "B", "2026-12-11 16:10:00", "1030", "3"),
        event_row("H04", "D04", "CYC-D04-20261211", "2026-12-11", "B", "2026-12-11 19:40:00", "1040", "4"),
        event_row("H05", "D04", "CYC-D04-20261211", "2026-12-12", "C", "2026-12-12 00:20:00", "1050", "5"),
        event_row("H06", "D04", "CYC-D04-20261211", "2026-12-12", "C", "2026-12-12 03:10:00", "1060", "6"),
        event_row("H07", "D04", "CYC-D04-20261211", "2026-12-12", "C", "2026-12-12 06:40:00", "1070", "7"),
        event_row("H08", "D04", "CYC-D04-20261211", "2026-12-12", "C", "2026-12-12 07:55:00", "1080", "8")
      ]
    end

    def hundred_event_rows
      base = Time.local(2026, 12, 12, 8, 0, 0)
      100.times.map do |index|
        number = index + 1
        time = base + index * 15 * 60
        shift_date, shift = shift_for(time)
        event_row(
          format("B%04d", number), "D10", "CYC-D10-1", shift_date, shift,
          time.strftime("%Y-%m-%d %H:%M:%S"), (1000 + number * 3).to_s, number.to_s
        )
      end
    end

    def shift_for(time)
      hour = time.hour
      if hour >= 8 && hour < 16
        [time.strftime("%Y-%m-%d"), "A"]
      elsif hour >= 16
        [time.strftime("%Y-%m-%d"), "B"]
      else
        [time.strftime("%Y-%m-%d"), "C"]
      end
    end

    def event_row(event_no, device_id, cycle_id, shift_date, shift, occurred_at, reading, sequence)
      {
        "event_no" => event_no, "device_id" => device_id, "cycle_id" => cycle_id,
        "shift_date" => shift_date, "shift" => shift, "occurred_at" => occurred_at,
        "reading" => reading, "sequence" => sequence
      }
    end

    def wo(id, device, cycle, opening, issued, signature)
      {
        "work_order_id" => id, "device_id" => device, "cycle_id" => cycle,
        "opening_total" => opening, "issued_at" => issued,
        "confirmed" => "true", "cycle_signature" => signature
      }
    end
  end
end
