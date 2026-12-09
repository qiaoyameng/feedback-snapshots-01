# 设备测量档案交接 · 精度/类型丢失回归报告

本报告由 `measurement_handoff` 回归引擎生成，对同一份 BSON 测量档案
分别重放两条交接路径：**普通 JSON**（数值归一化为 binary64）与
**Canonical Extended JSON**（类型包装、逐值保留）。每条发生记录
（occurrence）独立成行，记录原始 BSON 类型、各检查点证据、第一次
丢失精度/类型的环节、可证区间与入库判定。

## 1. 运行总览

- 记录总数：**24**
- 结果摘要指纹（与卷数/次序无关）：`09b9fe09ea6fd051…`
- 碰撞组：6，其中来源已错的危险组：**4**
- 含异常标记的记录：20
- 追踪内存峰值：0.15 MiB（预算 64 MiB）；进程 RSS 峰值：25.64 MiB
- 处理卷次序：volume-000.bson, volume-001.bson

## 2. 重点事件逐条核对（固定 SPEC 件）

| 发生 ID | 原始类型 | 原始精确值 | 原始判定 | 普通 JSON 路径 | Canonical EJSON 路径 |
|---|---|---|---|---|---|
| `SPEC-BND-LOW` | `bson_decimal128` | `99.99999999999999999999999999` | 接纳 | 首失环节=plain_json_coerce（普通 JSON 数值归一化(转 float64)）<br>终点类型/值=`bson_double:100.0`<br>判定=接纳 | 首失环节=无丢失<br>终点类型/值=`bson_decimal128:99.99999999999999999999999999`<br>判定=接纳 |
| `SPEC-BND-HIGH` | `bson_decimal128` | `100.00000000000000000000000001` | 超范围拒收 | 首失环节=plain_json_coerce（普通 JSON 数值归一化(转 float64)）<br>终点类型/值=`bson_double:100.0`<br>判定=接纳；资格翻转 | 首失环节=无丢失<br>终点类型/值=`bson_decimal128:100.00000000000000000000000001`<br>判定=超范围拒收 |
| `SPEC-T42-I32` | `bson_int32` | `42` | 接纳 | 首失环节=plain_json_coerce（普通 JSON 数值归一化(转 float64)）<br>终点类型/值=`bson_double:42.0`<br>判定=接纳 | 首失环节=无丢失<br>终点类型/值=`bson_int32:42`<br>判定=接纳 |
| `SPEC-T42-I64` | `bson_int64` | `42` | 接纳 | 首失环节=plain_json_coerce（普通 JSON 数值归一化(转 float64)）<br>终点类型/值=`bson_double:42.0`<br>判定=接纳 | 首失环节=无丢失<br>终点类型/值=`bson_int64:42`<br>判定=接纳 |
| `SPEC-T42-DEC` | `bson_decimal128` | `42` | 接纳 | 首失环节=plain_json_coerce（普通 JSON 数值归一化(转 float64)）<br>终点类型/值=`bson_double:42.0`<br>判定=接纳 | 首失环节=无丢失<br>终点类型/值=`bson_decimal128:42`<br>判定=接纳 |
| `SPEC-T42-DBL` | `bson_double` | `42.0` | 接纳 | 首失环节=无丢失<br>终点类型/值=`bson_double:42.0`<br>判定=接纳 | 首失环节=无丢失<br>终点类型/值=`bson_double:42.0`<br>判定=接纳 |
| `SPEC-BIG-I64-A` | `bson_int64` | `9007199254740992` | 超范围拒收 | 首失环节=plain_json_coerce（普通 JSON 数值归一化(转 float64)）<br>终点类型/值=`bson_double:9007199254740992.0`<br>判定=超范围拒收 | 首失环节=无丢失<br>终点类型/值=`bson_int64:9007199254740992`<br>判定=超范围拒收 |
| `SPEC-BIG-I64-B` | `bson_int64` | `9007199254740993` | 超范围拒收 | 首失环节=plain_json_coerce（普通 JSON 数值归一化(转 float64)）<br>终点类型/值=`bson_double:9007199254740992.0`<br>判定=超范围拒收 | 首失环节=无丢失<br>终点类型/值=`bson_int64:9007199254740993`<br>判定=超范围拒收 |
| `SPEC-NEG0-DBL` | `bson_double` | `-0.0` | 接纳 | 首失环节=无丢失<br>终点类型/值=`bson_double:-0.0`<br>判定=接纳 | 首失环节=无丢失<br>终点类型/值=`bson_double:-0.0`<br>判定=接纳 |
| `SPEC-POS0-DBL` | `bson_double` | `0.0` | 接纳 | 首失环节=无丢失<br>终点类型/值=`bson_double:0.0`<br>判定=接纳 | 首失环节=无丢失<br>终点类型/值=`bson_double:0.0`<br>判定=接纳 |
| `SPEC-NEG0-DEC` | `bson_decimal128` | `-0` | 接纳 | 首失环节=plain_json_coerce（普通 JSON 数值归一化(转 float64)）<br>终点类型/值=`bson_double:-0.0`<br>判定=接纳 | 首失环节=无丢失<br>终点类型/值=`bson_decimal128:-0`<br>判定=接纳 |
| `SPEC-DBL-BND-LOW` | `bson_double` | `99.99999999999999` | 接纳 | 首失环节=无丢失<br>终点类型/值=`bson_double:99.99999999999999`<br>判定=接纳 | 首失环节=无丢失<br>终点类型/值=`bson_double:99.99999999999999`<br>判定=接纳 |
| `SPEC-DBL-BND-HIGH` | `bson_double` | `100.00000000000001` | 超范围拒收 | 首失环节=无丢失<br>终点类型/值=`bson_double:100.00000000000001`<br>判定=超范围拒收 | 首失环节=无丢失<br>终点类型/值=`bson_double:100.00000000000001`<br>判定=超范围拒收 |
| `SPEC-I32-BND-LOW` | `bson_int32` | `99` | 接纳 | 首失环节=plain_json_coerce（普通 JSON 数值归一化(转 float64)）<br>终点类型/值=`bson_double:99.0`<br>判定=接纳 | 首失环节=无丢失<br>终点类型/值=`bson_int32:99`<br>判定=接纳 |
| `SPEC-I32-BND-HIGH` | `bson_int32` | `100` | 接纳 | 首失环节=plain_json_coerce（普通 JSON 数值归一化(转 float64)）<br>终点类型/值=`bson_double:100.0`<br>判定=接纳 | 首失环节=无丢失<br>终点类型/值=`bson_int32:100`<br>判定=接纳 |
| `SPEC-I64-MIN` | `bson_int64` | `-9223372036854775808` | 超范围拒收 | 首失环节=plain_json_coerce（普通 JSON 数值归一化(转 float64)）<br>终点类型/值=`bson_double:-9.223372036854776e+18`<br>判定=超范围拒收 | 首失环节=无丢失<br>终点类型/值=`bson_int64:-9223372036854775808`<br>判定=超范围拒收 |
| `SPEC-I64-MAX` | `bson_int64` | `9223372036854775807` | 超范围拒收 | 首失环节=plain_json_coerce（普通 JSON 数值归一化(转 float64)）<br>终点类型/值=`bson_double:9.223372036854776e+18`<br>判定=超范围拒收 | 首失环节=无丢失<br>终点类型/值=`bson_int64:9223372036854775807`<br>判定=超范围拒收 |
| `SPEC-DEC-HIPREC` | `bson_decimal128` | `1.2345678901234567890123456789` | 接纳 | 首失环节=plain_json_coerce（普通 JSON 数值归一化(转 float64)）<br>终点类型/值=`bson_double:1.2345678901234567`<br>判定=接纳 | 首失环节=无丢失<br>终点类型/值=`bson_decimal128:1.2345678901234567890123456789`<br>判定=接纳 |
| `SPEC-NULL` | `bson_null` | `null` | 挂起·明确空 | 首失环节=无丢失<br>终点类型/值=`bson_null:null`<br>判定=挂起·明确空 | 首失环节=无丢失<br>终点类型/值=`bson_null:null`<br>判定=挂起·明确空 |
| `SPEC-MISSING` | `not_reported` | `—` | 挂起·未上报 | 首失环节=无丢失<br>终点类型/值=`not_reported:—`<br>判定=挂起·未上报 | 首失环节=无丢失<br>终点类型/值=`not_reported:—`<br>判定=挂起·未上报 |
| `SPEC-RECEIPT-OK` | `display_receipt` | `设备回条 T-8812 2026-12-01T08:00:00Z 读数=98.60 ℃ 状态=正常` | 挂起·回条未确证 | 首失环节=无丢失<br>终点类型/值=`display_receipt:设备回条 T-8812 2026-12-01T08:00:00Z 读数=98.60 ℃ 状态=正常`<br>判定=挂起·回条未确证 | 首失环节=无丢失<br>终点类型/值=`display_receipt:设备回条 T-8812 2026-12-01T08:00:00Z 读数=98.60 ℃ 状态=正常`<br>判定=挂起·回条未确证 |
| `SPEC-RECEIPT-BND` | `display_receipt` | `回条 #R-009 2026-11-30 17:42 读数 99.99999999999999999999999999 （仅显示回条，无原始 BSON）` | 挂起·回条未确证 | 首失环节=无丢失<br>终点类型/值=`display_receipt:回条 #R-009 2026-11-30 17:42 读数 99.99999999999999999999999999 （仅显示回条，无原始 BSON）`<br>判定=挂起·回条未确证 | 首失环节=无丢失<br>终点类型/值=`display_receipt:回条 #R-009 2026-11-30 17:42 读数 99.99999999999999999999999999 （仅显示回条，无原始 BSON）`<br>判定=挂起·回条未确证 |
| `SPEC-RECEIPT-NONUM` | `display_receipt` | `回条 #R-010 读数缺失（仪表无显示，未上报数值）` | 挂起·回条未确证 | 首失环节=无丢失<br>终点类型/值=`display_receipt:回条 #R-010 读数缺失（仪表无显示，未上报数值）`<br>判定=挂起·回条未确证 | 首失环节=无丢失<br>终点类型/值=`display_receipt:回条 #R-010 读数缺失（仪表无显示，未上报数值）`<br>判定=挂起·回条未确证 |
| `SPEC-RECEIPT-NEG0` | `display_receipt` | `历史回条 #R-011 显示 -0.0 ℃` | 挂起·回条未确证 | 首失环节=无丢失<br>终点类型/值=`display_receipt:历史回条 #R-011 显示 -0.0 ℃`<br>判定=挂起·回条未确证 | 首失环节=无丢失<br>终点类型/值=`display_receipt:历史回条 #R-011 显示 -0.0 ℃`<br>判定=挂起·回条未确证 |

> 历史回条件（`SPEC-RECEIPT-*`、`GEN-RCPT-*`）的 `receipt_text` 原文
> 保存在 ledger 行内，`evidence_verified=false`，判定均为挂起，
> 不会从显示字符串反推 BSON 数字类型。

## 3. 第一次丢失环节统计

### 普通 JSON 路径

| 首失环节 | 条数 |
|---|---:|
| plain_json_coerce（普通 JSON 数值归一化(转 float64)） | 13 |
| 无丢失 | 11 |

| 丢失性质 | 条数 |
|---|---:|
| `none` | 11 |
| `precision_and_type` | 5 |
| `type` | 8 |

入库资格相对原始判定发生翻转的记录数：**1**

### Canonical EJSON 路径

| 首失环节 | 条数 |
|---|---:|
| 无丢失 | 24 |

| 丢失性质 | 条数 |
|---|---:|
| `none` | 24 |

入库资格相对原始判定发生翻转的记录数：**0**

## 4. 入库判定分布

| 判定 | 原始 BSON 直入 | 普通 JSON 回灌 | Canonical EJSON 回灌 |
|---|---:|---:|---:|
| 接纳 (`accepted`) | 12 | 13 | 12 |
| 超范围拒收 (`rejected_out_of_range`) | 6 | 5 | 6 |
| 挂起·明确空 (`hold_explicit_null`) | 1 | 1 | 1 |
| 挂起·未上报 (`hold_not_reported`) | 1 | 1 | 1 |
| 挂起·回条未确证 (`hold_unverified_receipt`) | 4 | 4 | 4 |

## 5. 终点同值碰撞组（危险 4 / 保留型 2）

危险组定义：同一路径下终点数值相同，但组内至少一条发生在该路径上已丢失
类型或精度（即“终点碰巧一致、来源已经错了”）。每组逐条列出发生 ID。

- **[plain_json] 终点键 `-0`** 标签=cross_original_type, endpoint_equal_but_lineage_lost；发生：`SPEC-NEG0-DBL`, `SPEC-NEG0-DEC`
    - `SPEC-NEG0-DBL` 原始类型=`bson_double` 原值=`-0.0` 原判定=接纳 → 终点=`bson_double:-0.0` 首失=`无丢失` 判定=接纳
    - `SPEC-NEG0-DEC` 原始类型=`bson_decimal128` 原值=`-0` 原判定=接纳 → 终点=`bson_double:-0.0` 首失=`plain_json_coerce（普通 JSON 数值归一化(转 float64)）` 判定=接纳
- **[plain_json] 终点键 `100`** 标签=cross_original_type, precision_collision, endpoint_equal_but_lineage_lost, eligibility_flip；发生：`SPEC-BND-HIGH`, `SPEC-BND-LOW`, `SPEC-I32-BND-HIGH`
    - `SPEC-BND-HIGH` 原始类型=`bson_decimal128` 原值=`100.00000000000000000000000001` 原判定=超范围拒收 → 终点=`bson_double:100.0` 首失=`plain_json_coerce（普通 JSON 数值归一化(转 float64)）` 判定=接纳（资格翻转）
    - `SPEC-BND-LOW` 原始类型=`bson_decimal128` 原值=`99.99999999999999999999999999` 原判定=接纳 → 终点=`bson_double:100.0` 首失=`plain_json_coerce（普通 JSON 数值归一化(转 float64)）` 判定=接纳
    - `SPEC-I32-BND-HIGH` 原始类型=`bson_int32` 原值=`100` 原判定=接纳 → 终点=`bson_double:100.0` 首失=`plain_json_coerce（普通 JSON 数值归一化(转 float64)）` 判定=接纳
- **[plain_json] 终点键 `42`** 标签=cross_original_type, endpoint_equal_but_lineage_lost；发生：`SPEC-T42-DBL`, `SPEC-T42-DEC`, `SPEC-T42-I32`, `SPEC-T42-I64`
    - `SPEC-T42-DBL` 原始类型=`bson_double` 原值=`42.0` 原判定=接纳 → 终点=`bson_double:42.0` 首失=`无丢失` 判定=接纳
    - `SPEC-T42-DEC` 原始类型=`bson_decimal128` 原值=`42` 原判定=接纳 → 终点=`bson_double:42.0` 首失=`plain_json_coerce（普通 JSON 数值归一化(转 float64)）` 判定=接纳
    - `SPEC-T42-I32` 原始类型=`bson_int32` 原值=`42` 原判定=接纳 → 终点=`bson_double:42.0` 首失=`plain_json_coerce（普通 JSON 数值归一化(转 float64)）` 判定=接纳
    - `SPEC-T42-I64` 原始类型=`bson_int64` 原值=`42` 原判定=接纳 → 终点=`bson_double:42.0` 首失=`plain_json_coerce（普通 JSON 数值归一化(转 float64)）` 判定=接纳
- **[plain_json] 终点键 `9007199254740992`** 标签=precision_collision, endpoint_equal_but_lineage_lost；发生：`SPEC-BIG-I64-A`, `SPEC-BIG-I64-B`
    - `SPEC-BIG-I64-A` 原始类型=`bson_int64` 原值=`9007199254740992` 原判定=超范围拒收 → 终点=`bson_double:9007199254740992.0` 首失=`plain_json_coerce（普通 JSON 数值归一化(转 float64)）` 判定=超范围拒收
    - `SPEC-BIG-I64-B` 原始类型=`bson_int64` 原值=`9007199254740993` 原判定=超范围拒收 → 终点=`bson_double:9007199254740992.0` 首失=`plain_json_coerce（普通 JSON 数值归一化(转 float64)）` 判定=超范围拒收

### 类型不同但数值相同、Canonical 路径完整保留的组（示例）

- [canonical_ejson] `-0`：`SPEC-NEG0-DBL`, `SPEC-NEG0-DEC` 原始类型=bson_decimal128, bson_double
- [canonical_ejson] `42`：`SPEC-T42-DBL`, `SPEC-T42-DEC`, `SPEC-T42-I32`, `SPEC-T42-I64` 原始类型=bson_decimal128, bson_double, bson_int32, bson_int64

## 6. 复现方式

```sh
# 固定事件小集（快速核对叙事中的全部事故件）
.venv/bin/python -m measurement_handoff.cli demo --out measurement_handoff_output/demo
# 十万条混合测量 + 分卷/次序一致性 + 64 MiB 内存预算（完整验收电池）
.venv/bin/python -m measurement_handoff.cli check
# 任意两次运行的结果比对
.venv/bin/python -m measurement_handoff.cli compare RUN_A/results RUN_B/results
# 单独测量十万条流水线的追踪内存峰值
.venv/bin/python -m measurement_handoff.cli memory-probe --total 100000
```

