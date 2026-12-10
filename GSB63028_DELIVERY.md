# GSB1109-PERSONAL-63028 — 双语校准台 DICOM 部件别名登记（交付入口）

本仓库在 pydicom 基线之上完成了题目要求的全部数据与校验交付。**主入口是
[`deliverables/README.md`](deliverables/README.md)**，逐条对账见
[`deliverables/evidence/TRACEABILITY.md`](deliverables/evidence/TRACEABILITY.md)。

- 当前可查的 UTF-8 检索结果：[`deliverables/current_catalog/`](deliverables/current_catalog/)
  （`aliases_utf8.json` / `aliases.csv` / `aliases.sqlite` / 零依赖 `search_catalog.py`）。
- 能复开的旧站点 DICOM 样件：[`deliverables/old_site_samples/`](deliverables/old_site_samples/)
  （6 个样件，含初始同显别名旧台笔、未改 GB18030 成品、G-1 改名两代、父声明迁移两代）。
- 跨站点新台对证件：[`deliverables/cross_site_samples/`](deliverables/cross_site_samples/)。
- 证据与自动校验：[`deliverables/evidence/`](deliverables/evidence/)
  （`ledger.json`、`raw_field_bytes.json`、`sha256_manifest.txt`、`verification_report.txt`）。
- 生成/审计代码：[`gsb63028_registry/`](gsb63028_registry/)（`spec.py` 为唯一事实源）；
  场景测试：[`tests/test_gsb63028_alias_registry.py`](tests/test_gsb63028_alias_registry.py)。

```sh
.venv/bin/python -m gsb63028_registry build     # 确定性重建全部交付物
.venv/bin/python -m gsb63028_registry verify      # 10 项不变量独立审计（当前 10/10 PASS）
.venv/bin/python -m pytest -q tests/test_gsb63028_alias_registry.py
python3 deliverables/current_catalog/search_catalog.py search 曜衡校准
```

全部设备、站点与部件名称均为虚构（见各交付物中的 FICTIONAL/虚构 声明与 C10 扫描）。

说明：`tests/test_dataset.py`、`tests/test_filereader.py`、`tests/test_fileset.py`
中少数失败用例源于沙箱无法下载上游 `pydicom-data` 测试数据（若干 `.dcm` 夹具缺失，
读取器拿到 `None` 路径），与本次新增交付无关；本次新增的 9 个场景测试与
61 个 `tests/test_charset.py` 用例全部通过。
