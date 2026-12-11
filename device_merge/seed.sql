-- Deterministic seed for the four merge combinations.
--
-- A      : signed confirmation; maintenance refs can move; two live acceptance
--          records share the same period and genuinely conflict.
-- B      : signed confirmation; maintenance and inspection periods do not
--          conflict; every real reference can move to one canonical device.
-- CP-NAME: same displayed device number across two plants only.  Independent.
-- ONE-SIDED: one mapping row has a target number, the other side is blank.
--
-- Timestamps are deliberately fixed so preflight output, replay output and
-- historical reports are byte-stable between fresh runs.

PRAGMA foreign_keys = ON;

INSERT INTO meta (key, value) VALUES
    ('dataset_version', 'GSB1109-PERSONAL-63098-v1'),
    ('batch_clock', '2026-12-12T09:00:00Z');

INSERT INTO device (id, device_no, display_name, plant_code, source_system, status, merged_into_id, created_at) VALUES
    (1, 'A-1001', 'A 线主传动', 'PLANT-01', 'EAM-MAIN', 'active', NULL, '2024-01-05T08:00:00Z'),
    (2, 'A-1001-old', 'A 线主传动（旧号）', 'PLANT-01', 'EAM-LEGACY', 'active', NULL, '2019-03-11T08:00:00Z'),
    (3, 'B-2001', 'B 线冷却泵', 'PLANT-01', 'EAM-MAIN', 'active', NULL, '2024-02-01T08:00:00Z'),
    (4, 'B-2001-old', 'B 线冷却泵（旧号）', 'PLANT-01', 'EAM-LEGACY', 'active', NULL, '2018-07-19T08:00:00Z'),
    (5, 'C-3001', 'C 线包装机', 'PLANT-01', 'EAM-MAIN', 'active', NULL, '2024-03-01T08:00:00Z'),
    (6, 'C-3001', 'C 线包装机', 'PLANT-02', 'EAM-PLANT2', 'active', NULL, '2024-03-01T08:00:00Z'),
    (7, 'D-4001', 'D 线空压机', 'PLANT-01', 'EAM-MAIN', 'active', NULL, '2024-04-01T08:00:00Z'),
    (8, 'D-4001-old', 'D 线空压机（旧号）', 'PLANT-01', 'EAM-LEGACY', 'active', NULL, '2017-05-01T08:00:00Z');

INSERT INTO merge_candidate (id, group_code, device_a_id, device_b_id, mapping_id, relation_hint, note) VALUES
    (1, 'A', 1, 2, NULL, 'signed_confirmation_with_acceptance_conflict',
        '签单确认同一设备；维修引用可转，两条同时段验收记录冲突且没有批准覆盖。'),
    (2, 'B', 3, 4, NULL, 'signed_confirmation_clean',
        '签单确认同一设备；维修和检验时段均不冲突。'),
    (3, 'CP-NAME', 5, 6, NULL, 'cross_plant_same_display_only',
        '仅跨厂显示相同编号，没有签单，属于两台独立设备。'),
    (4, 'ONE-SIDED', 7, 8, 1, 'mapping_only_one_side',
        '映射只有一侧编号，另一侧目标为空，留待核对。');

INSERT INTO signed_confirmation
    (id, group_code, canonical_device_id, retired_device_id, document_no, signed_by, signed_at, decision)
VALUES
    (1, 'A', 1, 2, 'SIGN-A-2026-001', '张工', '2026-09-01T02:00:00Z', 'same_device'),
    (2, 'B', 3, 4, 'SIGN-B-2026-002', '李工', '2026-09-02T02:00:00Z', 'same_device');

INSERT INTO device_mapping
    (id, group_code, source_system, source_device_no, target_system, target_device_no, plant_code, note)
VALUES
    (1, 'ONE-SIDED', 'EAM-LEGACY', 'D-4001-old', 'EAM-MAIN', NULL, 'PLANT-01',
        '旧系统编号存在，目标系统编号缺失；不推断为同一设备。');

INSERT INTO maintenance (id, business_ref, device_id, period_start, period_end, summary) VALUES
    (1, 'WO-A-100', 1, '2026-01-10T00:00:00Z', '2026-01-12T00:00:00Z', 'A 电机季度保养'),
    (2, 'WO-A-OLD-77', 2, '2026-02-03T00:00:00Z', '2026-02-04T00:00:00Z', '旧号侧更换轴承'),
    (3, 'WO-B-200', 3, '2026-03-01T00:00:00Z', '2026-03-02T00:00:00Z', 'B 泵体密封更换'),
    (4, 'WO-B-OLD-88', 4, '2026-04-01T00:00:00Z', '2026-04-02T00:00:00Z', '旧号侧联轴器校正'),
    (5, 'WO-B-OLD-89', 4, '2026-04-10T00:00:00Z', '2026-04-11T00:00:00Z', '旧号侧电机绝缘检查');

INSERT INTO inspection (id, business_ref, device_id, period_start, period_end, result) VALUES
    (1, 'INSP-B-300', 3, '2026-05-05T00:00:00Z', '2026-05-06T00:00:00Z', '合格'),
    (2, 'INSP-B-OLD-99', 4, '2026-06-05T00:00:00Z', '2026-06-06T00:00:00Z', '合格');

INSERT INTO acceptance (id, business_ref, device_id, period_start, period_end, result, status) VALUES
    (1, 'ACC-A-001', 1, '2026-07-01T00:00:00Z', '2026-07-03T00:00:00Z', '验收通过（主号）', 'active'),
    (2, 'ACC-A-OLD-002', 2, '2026-07-01T00:00:00Z', '2026-07-03T00:00:00Z', '验收通过（旧号）', 'active'),
    (3, 'ACC-B-003', 3, '2026-08-01T00:00:00Z', '2026-08-02T00:00:00Z', '验收通过（主号）', 'active'),
    (4, 'ACC-B-OLD-004', 4, '2026-08-10T00:00:00Z', '2026-08-11T00:00:00Z', '验收通过（旧号）', 'active'),
    (5, 'ACC-CP-005', 5, '2026-09-01T00:00:00Z', '2026-09-02T00:00:00Z', '验收通过（一厂）', 'active'),
    (6, 'ACC-CP-006', 6, '2026-09-01T00:00:00Z', '2026-09-02T00:00:00Z', '验收通过（二厂）', 'active');

INSERT INTO reference_history
    (ref_type, ref_id, device_id, device_no_snapshot, valid_from, valid_to,
     valid_from_batch_id, valid_to_batch_id)
VALUES
    ('maintenance', 1, 1, 'A-1001', '2026-01-10T00:00:00Z', NULL, NULL, NULL),
    ('maintenance', 2, 2, 'A-1001-old', '2026-02-03T00:00:00Z', NULL, NULL, NULL),
    ('maintenance', 3, 3, 'B-2001', '2026-03-01T00:00:00Z', NULL, NULL, NULL),
    ('maintenance', 4, 4, 'B-2001-old', '2026-04-01T00:00:00Z', NULL, NULL, NULL),
    ('maintenance', 5, 4, 'B-2001-old', '2026-04-10T00:00:00Z', NULL, NULL, NULL),
    ('inspection', 1, 3, 'B-2001', '2026-05-05T00:00:00Z', NULL, NULL, NULL),
    ('inspection', 2, 4, 'B-2001-old', '2026-06-05T00:00:00Z', NULL, NULL, NULL),
    ('acceptance', 1, 1, 'A-1001', '2026-07-01T00:00:00Z', NULL, NULL, NULL),
    ('acceptance', 2, 2, 'A-1001-old', '2026-07-01T00:00:00Z', NULL, NULL, NULL),
    ('acceptance', 3, 3, 'B-2001', '2026-08-01T00:00:00Z', NULL, NULL, NULL),
    ('acceptance', 4, 4, 'B-2001-old', '2026-08-10T00:00:00Z', NULL, NULL, NULL),
    ('acceptance', 5, 5, 'C-3001', '2026-09-01T00:00:00Z', NULL, NULL, NULL),
    ('acceptance', 6, 6, 'C-3001', '2026-09-01T00:00:00Z', NULL, NULL, NULL);
