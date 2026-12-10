# 当前 UTF-8 检索目录

新目录把各工作站按各自 `SpecificCharacterSet` 写出的别名解码后统一为
Unicode NFC 的 UTF-8 文本供检索，但每条记录都保留回到原始 DICOM 写入的
指针（样件路径、标签定位、声明、原始字节、哈希）。

## 文件

- `aliases_utf8.json` — 主目录（含全部 9 笔字段记录与 5 组查询演示）。
- `aliases.csv` — 表格版（UTF-8 BOM）。
- `aliases.sqlite` — SQLite：
  - 表 `aliases`：每行一笔字段写入；
  - 索引 `idx_alias_utf8`、`idx_registration`；
  - 虚表 `alias_fts`：FTS5 + trigram 分词，支持中文≥3 字子串检索。
- `search_catalog.py` — 零依赖查询 CLI（Python 3.9+ 标准库）。
- `search_demo_results.json` — 规定查询的实际命中快照。

## 查询

```sh
python3 search_catalog.py search 曜衡校准                 # 两笔同显示别名
python3 search_catalog.py search 同衡校准                # 当前 GEN2 头包两处
python3 search_catalog.py search 导光校准 --include-history   # 回到 G-1 GEN1 原记录
python3 search_catalog.py search CAL-G1 --contains      # 按英文/部件码子串
python3 search_catalog.py list --status current
python3 search_catalog.py search 曜衡校准 --json
```

SQLite 直接查询：

```sh
sqlite3 aliases.sqlite "SELECT occ_id, alias_utf8, workstation_id, raw_field_hex \
                        FROM aliases WHERE alias_utf8 LIKE '%曜衡%';"
sqlite3 aliases.sqlite "SELECT occ_id FROM alias_fts WHERE alias_fts MATCH '衡校准';"
```

说明：默认只检索 `catalog_status=current` 的 6 笔当前写入；`history` 代次
（G-1 GEN1、头包 GEN1 的 X/Y）需显式 `--include-history`，它们是签收溯源
所需的真实旧写入，不参与当前别名的“现行值”，但永远保留在证据台账中。
