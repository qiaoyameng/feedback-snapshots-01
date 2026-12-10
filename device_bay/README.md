# device_bay — 设备仓台架记录登记

Gantry-record registry for the device bay, built on pydicom's `DT`/`DA`
value handling. All timestamps processed here come from fictional device
clocks.

## 记录模型

- `GantryRecord.raw` 原样保存来件的 DICOM DA/DT 字符串（一家厂商只写到
  年月，如 `202603`；另一家写到带偏移的秒，如 `20260401000715+0800`；
  旧件可能只有几个时间成分且无偏移，如 `2026033123`）。
- `record.to_dicom()` 转回 DICOM 时保持同样的精度和偏移状态（经由
  pydicom `DT.original_string`）。
- `record.original_raw` 始终保留首次来件的原始值。

## 按 UTC 月份查询 — `DeviceBay.query_utc_month(year, month)`

返回 `MonthlyReport`，分三类：

- `confirmed`（确定清单）：精度到秒且偏移可知（自带偏移，或有可用地区
  记录可换算）的记录，按 UTC 时刻排序。本地刚过月末、换算后落在前一
  个 UTC 月的记录归入前一月。
- `boundary`（单列）：只给年月等不足秒级精度的记录，其可能 UTC 区间
  与待查月边界相交的，单独列出（含相邻月可能跨入的记录）。
- `insufficient`（证据不足）：缺时区且没有可用地区记录的记录。

地区记录通过 `bay.register_region(vendor, "Asia/Shanghai")` 登记，
记录自身的 `region` 字段优先于厂商级地区记录。

## 按来件声明的本地月份复查 — `bay.query_local_month("2026-04")`

按发送方声明的本地月份返回记录及其原文（当前值与原始值）。

## 晚到更正与月报

- `bay.apply_correction(record_id, new_raw)`：应用月内晚到的更正，
  之后的月度查询立即反映新值；原值保留在 `record.original_raw` 和
  `record.corrections` 中。
- `bay.publish_monthly_report(year, month)`：发布当月月报快照。
- `bay.published_report(year, month)`：重开先前发布的月报，其中
  当时据以判定的原时间保持发布时状态，不受后续更正影响。

## 运行测试

仓库未安装 pydicom 包元数据时，测试借助 `.test-meta/` 下的最小
dist-info：

```sh
PYTHONPATH=src:.test-meta:. python3 -m pytest device_bay/tests/ \
    -q -p no:rerunfailures
```
