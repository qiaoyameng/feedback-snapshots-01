# 旧 CloudEvents schema 撤除判定与交接

本目录是仓库内附的本机工具，用于判定一条旧 CloudEvents schema 是否可以撤除，
并给出可交接的消费范围、阻碍撤除的旧段和证据不足的部分。

它不修改 SDK 本身，只 consume 归档与回执：

- `sdkread.py` 用**两代真实 SDK** 读取同一行数据：`cloudevents.v1`
  （上一代 dict-like API 的兼容层）与 `cloudevents.core`（v2 rewrite）。
  两代读出的 specversion/id/source/type/schema/data 必须一致，否则视为硬错误。
- `archive.py` 只信任磁盘上的密封卷、追加型回执与独立 provenance。
- `coverage.py` 按回执 `recorded_at` 顺序做区间加减。后到的撤销会扣掉先到的批准。
- `inspect.py` 逐卷冷读校验（解压 + 两代 SDK 解析每一行），并按文件身份
  （sha256 + size + mtime + inode）做可恢复检查点；冷读时同时记录每卷实际出现
  的 schema 值，用来证明导出层的 `dataschema` 没有改写冷档里的 `schemaurl`。
- `determine.py` 生成每消费者的可撤范围、受阻段、证据不足段和隐藏依赖。
- `scenario.py` 是可复现的演练数据生成器（26 消费者、1300 卷）。

## 运行

```sh
# 1) 生成可复现的本地档案（26 消费者、780 个旧卷、520 个热卷）
.venv/bin/python -m schema_retirement generate --root .drill/archive

# 2) 全量判定（首次冷读所有旧卷）
.venv/bin/python -m schema_retirement determine \
    --root .drill/archive --out .drill/report.json

# 3) 日常增量判定（复用检查点；只重算回执派生结论）
.venv/bin/python -m schema_retirement determine \
    --root .drill/archive --out .drill/report.json

# 4) 人为要求重读所有冷档（例如审计或怀疑本地冷存被动过）
.venv/bin/python -m schema_retirement determine \
    --root .drill/archive --out .drill/report.json --refresh

# 5) 面向交接人的可读摘要
.venv/bin/python -m schema_retirement explain --report .drill/report.json
```

真实环境中把 `--root` 指向归档目录即可；目录至少包含：

```text
catalog.json              消费者/ 卷清单与密封
volumes/*.jsonl.gz        密封的 CloudEvent JSONL 卷
receipts.jsonl            追加型回执
receipt-provenance.jsonl  回执签名/签署时间
```

## 判定规则

- **可撤范围** = 已签收覆盖区间，扣掉更晚撤销命中的区间，再扣掉受阻断卷的 epoch。
- **证据不足** = 回执缺 provenance、签名时间晚于记录、回执记录的决策日之后、
  未签收的窗口段。看板"全绿"不是批准，不参与判定。
- **阻碍撤除** = 冷卷无法冷读（密封不符、JSON/gzip 损坏、事件数不符），或旧卷
  事件声明了未编目的 `replay_dependencies`。后者即使隐藏卷本地缺失，也照样撤销
  引用卷对应 epoch 的许可。
- **检查点不是结论**。它只保存逐卷冷读结果，并在续跑时按文件身份复用；
  每次判定仍会从回执和目录重算所有 verdict。回执追加不会触发冷档重读。
- **热卷**（`live-access`）不属于旧 schema 归档，不进入可撤范围。
- **导出视图** 只影响展示：`migrated_export` 消费者导出的 `dataschema` 可以是新
  版本，但归档里存储的 `schemaurl` 仍是旧值；判定以存储值为准。

## 本机验证证据

- 26 消费者、1300 卷（780 旧 + 520 热），全量冷读 778 个旧卷通过、2 个损坏被拦。
- 全量判定读取约 953k 字节（密封校验、回执/签名日志与冷读）；无变更的增量判定
  只读约 26.6k 字节（16.6k 回执 + 8k provenance + 1.9k 隐藏卷扫描），约全档的
  4.8%，低于"一成"上限；追加一小段回执后仍低于该上限。
- 只有 4 个消费者（C007–C010）只签收到窗口中间，判定为 `insufficient`；
  另有 4 个隐藏依赖、4 个晚撤销、2 个冷损坏消费者判为 `partial`；其余 12 个
  可整窗撤除，其中 2 个是"批准—撤销—再签收"恢复型。
- 进程被 SIGKILL 后重跑，复用已写检查点，最终与全量判定逐消费者一致。

## 测试

```sh
.venv/bin/python -m pytest -q -o addopts= tests/test_schema_retirement/
```

测试覆盖：区间代数、后到撤销、缺 provenance、两代 SDK 读取与 schemaurl/dataschema
区分、从未签收段、冷损坏卷、隐藏依赖、缺失隐藏卷仍撤许可、增量字节预算、
SIGKILL 续跑一致性和生成器可复现性。

## 交接结论模板

每条消费者按 `report.json` 的字段交接：

```text
consumer:   C0xx
verdict:    retire | partial | insufficient | blocked
retirable:  [from..until] …
blocked:    <volume> (<kind>: <reason>) …
evidence:   <receipt_id>: <reason> …
```

- `retire`：整个签收窗口都可撤，且每个旧卷都能冷读复核。
- `partial`：可撤部分明确，但有明确阻断（撤销段、损坏卷、隐藏依赖）。
- `insufficient`：存在未签收段或回执证据不足，不能按现有签收撤除。
