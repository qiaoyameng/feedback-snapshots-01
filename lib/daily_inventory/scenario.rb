# frozen_string_literal: true

module DailyInventory
  # The canonical story from the task statement, encoded as a deterministic
  # runnable scenario:
  #
  #   1. 甲周一 was already delivered by the old station -> seed evidence,
  #      zero HTTP requests for that window.
  #   2. 甲周二 jumps to the date-omitting backup URL. Its first body actually
  #      declares Monday (misdated decoy). The old-station 甲周二 result from
  #      the migration window arrives next (late in-flight source). The backup
  #      later serves the genuine 甲周二.
  #   3. 乙周二 is still served normally by the old station and settles.
  #   4. The two genuine 甲周二 contents may differ (conflict mode, default) or
  #      be identical (deduplication mode).
  #
  # The same plan is used by the real-HTTP `run-live` command and by the
  # built-in mock station; the ScriptedTransport replays it without sockets.
  module Scenario
    module_function

    OLD_BASE = 'http://old-station.example'.freeze
    BACKUP_BASE = 'http://backup-station.example'.freeze

    OLD_JIA_MONDAY_URL = "#{OLD_BASE}/reports/jia/monday".freeze
    OLD_JIA_TUESDAY_URL = "#{OLD_BASE}/reports/jia/tuesday".freeze
    OLD_YI_TUESDAY_URL = "#{OLD_BASE}/reports/yi/tuesday".freeze
    BACKUP_JIA_LATEST_URL = "#{BACKUP_BASE}/reports/jia".freeze

    def jia_monday_old_body
      {
        'schema' => 'daily-inventory-report/v1',
        'station' => 'old',
        'region' => 'jia', 'region_label' => '甲',
        'date' => 'monday', 'date_label' => '周一',
        'report_id' => 'JIA-MON-OLD-20261207',
        'revision' => 1,
        'issued_at' => '2026-12-07T18:00:00+08:00',
        'inventory' => [
          { 'sku' => 'rice', 'name' => '大米', 'quantity' => 100, 'unit' => '袋' },
          { 'sku' => 'flour', 'name' => '面粉', 'quantity' => 50, 'unit' => '袋' },
          { 'sku' => 'oil', 'name' => '食用油', 'quantity' => 24, 'unit' => '桶' }
        ]
      }
    end

    # The backup station's first reply to the date-less `/reports/jia` call is
    # a stale document whose own body declares Monday.
    def backup_jia_first_monday_body
      body = jia_monday_old_body.dup
      body['station'] = 'backup'
      body['report_id'] = 'JIA-MON-BACKUP-STALE-20261207'
      body['revision'] = 3
      body['issued_at'] = '2026-12-07T20:10:00+08:00'
      body['note'] = '备用站省略日期的最新档第一份，正文实际标周一'
      body
    end

    def old_jia_tuesday_body(conflict: true)
      rice = conflict ? 120 : 120
      {
        'schema' => 'daily-inventory-report/v1',
        'station' => 'old',
        'region' => 'jia', 'region_label' => '甲',
        'date' => 'tuesday', 'date_label' => '周二',
        'report_id' => 'JIA-TUE-OLD-20261208',
        'revision' => 1,
        'issued_at' => '2026-12-08T18:00:00+08:00',
        'inventory' => [
          { 'sku' => 'rice', 'name' => '大米', 'quantity' => rice, 'unit' => '袋' },
          { 'sku' => 'flour', 'name' => '面粉', 'quantity' => 60, 'unit' => '袋' },
          { 'sku' => 'oil', 'name' => '食用油', 'quantity' => 30, 'unit' => '桶' }
        ]
      }
    end

    def backup_jia_tuesday_body(conflict: true)
      rice = conflict ? 128 : 120
      {
        'schema' => 'daily-inventory-report/v1',
        'station' => 'backup',
        'region' => 'jia', 'region_label' => '甲',
        'date' => 'tuesday', 'date_label' => '周二',
        'report_id' => 'JIA-TUE-BACKUP-20261208',
        'revision' => 2,
        'issued_at' => '2026-12-08T19:30:00+08:00',
        'inventory' => [
          { 'sku' => 'rice', 'name' => '大米', 'quantity' => rice, 'unit' => '袋' },
          { 'sku' => 'flour', 'name' => '面粉', 'quantity' => 60, 'unit' => '袋' },
          { 'sku' => 'oil', 'name' => '食用油', 'quantity' => 30, 'unit' => '桶' }
        ]
      }
    end

    def old_yi_tuesday_body
      {
        'schema' => 'daily-inventory-report/v1',
        'station' => 'old',
        'region' => 'yi', 'region_label' => '乙',
        'date' => 'tuesday', 'date_label' => '周二',
        'report_id' => 'YI-TUE-OLD-20261208',
        'revision' => 1,
        'issued_at' => '2026-12-08T18:05:00+08:00',
        'inventory' => [
          { 'sku' => 'water', 'name' => '矿泉水', 'quantity' => 200, 'unit' => '瓶' },
          { 'sku' => 'noodle', 'name' => '方便面', 'quantity' => 80, 'unit' => '箱' }
        ]
      }
    end

    # The run plan for the three windows. Source order is the story's arrival
    # order for the deterministic scripted transport.
    def plan_config(conflict: true, name: 'GSB1109-PERSONAL-63050-story')
      {
        'name' => name,
        'scenario_id' => 'GSB1109-PERSONAL-63050',
        'conflict_mode' => conflict,
        'windows' => [
          {
            'key' => 'jia-monday',
            'label' => '甲·周一',
            'predelivered' => {
              'window_key' => 'jia-monday',
              'station' => 'old',
              'role' => 'old_station_already_delivered',
              'requested_url' => OLD_JIA_MONDAY_URL,
              'actual_url' => OLD_JIA_MONDAY_URL,
              'status' => 200,
              'requested_at' => '2026-12-07T18:00:00+08:00',
              'completed_at' => '2026-12-07T18:00:01+08:00',
              'body' => jia_monday_old_body
            }
          },
          {
            'key' => 'jia-tuesday',
            'label' => '甲·周二',
            'sources' => [
              {
                'window_key' => 'jia-tuesday',
                'station' => 'backup',
                'role' => 'fallback_date_omitted_first_reply',
                'url' => BACKUP_JIA_LATEST_URL,
                'note' => '跳到省略日期的备用站；该 URL 不带日期参数'
              },
              {
                'window_key' => 'jia-tuesday',
                'station' => 'old',
                'role' => 'late_result_during_migration',
                'url' => OLD_JIA_TUESDAY_URL,
                'note' => '迁移途中才回来的甲周二旧站结果'
              },
              {
                'window_key' => 'jia-tuesday',
                'station' => 'backup',
                'role' => 'backup_later_official_tuesday',
                'url' => BACKUP_JIA_LATEST_URL,
                'note' => '备用站后来补发的真正甲周二'
              }
            ]
          },
          {
            'key' => 'yi-tuesday',
            'label' => '乙·周二',
            'sources' => [
              {
                'window_key' => 'yi-tuesday',
                'station' => 'old',
                'role' => 'old_station_still_serves',
                'url' => OLD_YI_TUESDAY_URL,
                'note' => '乙周二仍能从旧站正常取'
              }
            ]
          }
        ],
        'scripts' => scripts(conflict: conflict)
      }
    end

    # URL -> ordered scripted responses consumed by ScriptedTransport.
    def scripts(conflict: true)
      {
        BACKUP_JIA_LATEST_URL => [
          { 'status' => 200, 'body' => backup_jia_first_monday_body },
          { 'status' => 200, 'body' => backup_jia_tuesday_body(conflict: conflict) }
        ],
        OLD_JIA_TUESDAY_URL => [
          { 'status' => 200, 'body' => old_jia_tuesday_body(conflict: conflict), 'delay_ms' => 0 }
        ],
        OLD_YI_TUESDAY_URL => [
          { 'status' => 200, 'body' => old_yi_tuesday_body }
        ]
      }
    end

    # Live plan against a running MockStation (or any pair of stations that
    # implements the same paths). Bases are substituted; response contents are
    # served by the servers, so conflict mode is controlled server-side.
    def live_config(old_base:, backup_base:, name: 'daily-inventory-live')
      old_base = old_base.delete_suffix('/')
      backup_base = backup_base.delete_suffix('/')
      {
        'name' => name,
        'scenario_id' => 'GSB1109-PERSONAL-63050-live',
        'windows' => [
          {
            'key' => 'jia-monday',
            'label' => '甲·周一',
            'predelivered' => {
              'window_key' => 'jia-monday',
              'station' => 'old',
              'role' => 'old_station_already_delivered',
              'requested_url' => "#{old_base}/reports/jia/monday",
              'actual_url' => "#{old_base}/reports/jia/monday",
              'status' => 200,
              'body' => jia_monday_old_body
            }
          },
          {
            'key' => 'jia-tuesday',
            'label' => '甲·周二',
            'sources' => [
              { 'window_key' => 'jia-tuesday', 'station' => 'backup',
                'role' => 'fallback_date_omitted_first_reply',
                'url' => "#{backup_base}/reports/jia" },
              { 'window_key' => 'jia-tuesday', 'station' => 'old',
                'role' => 'late_result_during_migration',
                'url' => "#{old_base}/reports/jia/tuesday" },
              { 'window_key' => 'jia-tuesday', 'station' => 'backup',
                'role' => 'backup_later_official_tuesday',
                'url' => "#{backup_base}/reports/jia" }
            ]
          },
          {
            'key' => 'yi-tuesday',
            'label' => '乙·周二',
            'sources' => [
              { 'window_key' => 'yi-tuesday', 'station' => 'old',
                'role' => 'old_station_still_serves',
                'url' => "#{old_base}/reports/yi/tuesday" }
            ]
          }
        ]
      }
    end
  end
end
