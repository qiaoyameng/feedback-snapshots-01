# GSB1109-PERSONAL-63056 交付说明：日报合并与甲区东站历史更名

题面要求的完整可运行实现与全部产物位于 [`daily_report/`](daily_report/README.md)（Ruby 3.3 标准库，无第三方依赖）。

**结论（与题面口径一致，已由 41 条场景不变量 + 21 项测试断言自动核验）**
- 旧日报 v1（已发财务，冻结快照 `daily_report/output/archive/finance/daily_report_2026-12-08_v1.json`）：甲区原稳定 ID `MD-JIA-DZ-001` 4 件（`LR-20261208-001~004`），乙区 `MD-YI-DZ-002` 6 件（`LR-20261208-005~010`），缺区行 `LR-20261208-011` 继续待核。
- 甲区历史更名签批 `RENAME-JIA-DZ-20261209-01`（2026-12-09 19:40 签署，晚于同日来件入仓）指定业务日 `2026-12-08` 转归新稳定 ID `MD-JIA-DZ-007`；新版 v2 中该 4 件全部转到新 ID，甲原 ID 下为 0，乙仍为 6，缺区行仍待核。
- 重开财务旧副本（`ruby daily_report/bin/daily_report reopen v1`）仍显示旧归属，快照字节不含新 ID，归档哈希一致、不可改写。
- 定向重发包 `daily_report/output/resend/resend_2026-12-08_RENAME-JIA-DZ-20261209-01.json` 只含受影响的 4 条归属更正与期间 `2026-12-08`；显式排除乙区 6 件、缺区 1 行与范围外期间。
- 11 份原始请求与 2 份带地理标识的正式回执原样留存于 `daily_report/output/evidence/` 并登记 SHA-256，报告逐行引用证据哈希。

**一键校验**
```sh
ruby daily_report/bin/daily_report build     # 重建产物并执行 41 条不变量
ruby daily_report/bin/daily_report verify   # 校验既有产物
ruby daily_report/test/run_tests.rb         # 21 项断言 + 双构建确定性比对
ruby daily_report/bin/daily_report reopen v1
```

需求逐条映射、数据 schema 与设计说明见 `daily_report/README.md`。
