# 值班看板（GSB1109-PERSONAL-62978）实现与验收说明

本目录在 **XlsxWriter 3.3.4** 仓库内新增了一个完全自包含的值班看板应用，用主键驱动的
数据模型生成“一册同时查上午与收班量”的两版工作簿，并内置标准库级别的验收器逐条核对
题面要求。**未修改 `xlsxwriter/` 库本身的任何文件。**

## 一句话结论

- 旧版 `output/duty_dashboard_v1_before_correction.xlsx`（V1 上午首次签发）：
  **A 周二 = 0**（原票 `TKT-A-TUE-001`），**B 周三 = 5**（原票 `TKT-B-WED-001`）。
- 新版 `output/duty_dashboard_v2_after_correction.xlsx`（V2 收班更正签发）：
  **A 周二无点**（更正票 `TKT-A-WED-002` 以同一 `report_id=RPT-A-20261208-01`
  把该报量项由“周二 0”更正移到“周三 8”，旧票保留更正链）；
  **B 周三 = 5 + 3 = 8**，点查可回查两张独立原票
  `TKT-B-WED-001`（B站1号泵，上午 5）与 `TKT-B-WED-002`（B站2号泵，收班 3）。
  B 的第二来源还有一条同 `dedupe_key` 的重投流水 `ING-END-B-WED-002-DUP`，
  在来源流水里保留但按 `dedupe_key` 合并，不重复计量。
- 另有 `output/duty_dashboard_robust_keyed.xlsx` 与换布局版
  `output/duty_dashboard_robust_alt_layout.xlsx`，覆盖“插入额外对照日期、
  加入两个同名站 A（`ST-A-EAST` 东区 / `ST-A-WEST` 西区）、更换来源批次”三类演进。

## 运行与验证

```sh
# 推荐：仓库自带 .venv（可编辑安装了本仓库 xlsxwriter）
.venv/bin/python build_duty_dashboard.py

# 或任意 Python 3.8+（脚本会把仓库根加入 sys.path，直接使用仓库内 xlsxwriter；
# 验收器只用标准库 zipfile/ElementTree/sqlite3）
python3 build_duty_dashboard.py

# pytest 验收（系统 Python 装有 pytest/openpyxl 时）
python3 -m pytest -p no:rerunfailures duty_dashboard/test_acceptance.py -v

# 也可以作为模块运行
.venv/bin/python -m duty_dashboard
```

构建会（重新）生成 `output/` 下全部产物并运行 86 项 OOXML 级检查，
结果写入 `output/acceptance_report.txt` 与 `output/acceptance_checks.json`；
任一检查失败时脚本退出码为 1。当前结果：**86/86 PASS，pytest 6/6 PASS**
（openpyxl 也可正常打开全部工作簿，每簿 8 表、2 图、内部超链接齐全）。

## 交付物

| 路径 | 作用 |
| --- | --- |
| `build_duty_dashboard.py` | 根入口：构建 4 本工作簿 + 增量演示 + 验收 |
| `duty_dashboard/model.py` | 主键/枚举/布局画像、`EV\|版本\|站\|日期\|范围` 定位键 |
| `duty_dashboard/store.py` | SQLite 规范库：站点/区域/签发/批次/原始流水/票/范围成员；去重、聚合、单站更正与 SQL 审计 |
| `duty_dashboard/scenario.py` | 题面场景数据（V1/V2/V3）、同名站、对照日期、换批次、增量演示库 |
| `duty_dashboard/builder.py` | XlsxWriter 工作簿生成：8 个工作表、点查超链接、站图/区域图、定义名、地图 |
| `duty_dashboard/verify.py` | 标准库验收器：解析 xlsx XML、图表缓存点、超链接落点、跨图一致性、增量清单 |
| `duty_dashboard/incremental.py` | 单站晚更正的变更集/影响视图清单与 `rebuild_manifest.json` |
| `duty_dashboard/cli.py` / `__main__.py` | 编排入口 / `python -m duty_dashboard` |
| `duty_dashboard/test_acceptance.py` | pytest 回归（端到端 + 逐版 + openpyxl 冒烟） |
| `output/duty_dashboard_v1_before_correction.xlsx` | 两版之旧版（冻结的上午签发范围） |
| `output/duty_dashboard_v2_after_correction.xlsx` | 两版之新版（题面核心断言对象） |
| `output/duty_dashboard_robust_keyed.xlsx` | 稳健性版：周一对照日期 + 同名站 + 批次替换 |
| `output/duty_dashboard_robust_alt_layout.xlsx` | 改布局版：日期列重排（对照列移到末尾）、站序反转 |
| `output/duty_dashboard.sqlite` | 规范主键库（全部事件与更正链） |
| `output/incremental_demo.sqlite` | 复制库上执行的 A 站单票晚更正演示（8→10） |
| `output/rebuild_manifest.json` | 增量更正影响视图 + SQL  trace 审计 |
| `output/link_map_*.json` | 每簿“源单元格 → 证据锚点/定位键”的完整链接映射 |
| `output/build_manifest.json` | 构建清单（每簿 meta、链接数、证据块数） |
| `output/acceptance_report.txt` / `acceptance_checks.json` | 86 项验收结果 |

## 工作簿结构（每本 8 表，标签顺序固定）

1. `封面`：版本号、签发时间、实际签发范围说明、筛区（区域/班次/日期轴）、
   真实覆盖（站点数与 `station_id` 清单、区域数、票数、批次）、主键策略、两图一致性声明、表导航。
2. `站点名册`：`station_id` 主键、**可重复的显示名**、区域、地图坐标；
   每行 A 列与 H 列是指向该站证据块的内部超链接；并注册工作簿定义名
   `STN_<station_id>` → `站点名册!$A$行`。
3. `原票台账`：本版签发范围内每张原票的完整字段（`ticket_id` 主键、
   `report_id`、版本、`correction_of`、来源泵 `source_id`、批次、班次、业务日期、
   数量、`dedupe_key`、接收时间）；V2 另设“历史版本与更正链”区保留被替代的
   `TKT-A-TUE-001`（明确标注不在本版图范围），其 `ticket_id` 仍是可点回的锚点。
4. `来源批次`：批次登记（仅本版范围涉及的批次；换批关系按签发时间截断）+
   原始来件流水（含重投行与“同份重投/独立来件”判定，入册票号链接台账）。
5. `证据回查`：每个“站点 × 日期 × 范围（总览/上午/收班/本站）”一个证据块；
   标题含稳定定位键 `EV|<issuance>|<station_id>|<date>|<scope>`，块内列出全部原票
   （票号链接 `原票台账` 真实主键行，更正自票也可链回），多票时注明相加规则。
6. `看板数据`：机器可读的版本/筛区/覆盖元数据 + 类型化数值矩阵
   （站点合计/上午/收班 + 区域合计）。**两张图都只引用本页矩阵**；
   空白单元格写空（图表 `dispBlanksAs=gap`，缓存中该索引无点），`0` 是真实数值。
7. `值班看板`：人类看板。总览/上午/收班三个“站点行 × 日期列”网格，
   数值单元格是带提示的内部超链接，按主键落到对应证据块；右侧是**站图**
   （带标记折线，序列名引用矩阵表头 `显示名（station_id）`，显示数据标签）。
8. `区域图`：按区域面板绘制的示意地图，站点标记（显示名 + `station_id` +
   当日值）本身即按 `station_id` 链接到本站证据块；右侧附“marker 单元格 →
   station_id → 显示名 → 证据键”索引表；下方是**区域图**（按日区域合计柱图）。

## 题面要求 → 实现/检查对照

| 题面要求 | 实现位置 | 自动检查（`duty_dashboard/verify.py`） |
| --- | --- | --- |
| 一册查上午和收班的量 | 每簿 `值班看板` 三个网格 + `看板数据` 三个矩阵 + 站图 | `V2 班次拆分…`、scope 区块级链接落点检查 |
| 更正把一项报量移到另一日 | 同一 `report_id` 两版本：`TKT-A-TUE-001`(周二,0) → `TKT-A-WED-002`(周三,8)，`correction_of` 链 | `V2 A 周三证据块…且链回旧票`；V1 冻结旧值 |
| 两泵独立来件 vs 同份重投 | 不同 `source_id/dedupe_key` 的 B1=5、B2=3 相加；重投行同 `dedupe_key` 被 UNIQUE 约束合并 | `B 周三…两张原票 5+3=8`、`来源流水保留…同份重投判定`、pytest 精确字典断言 |
| 插额外对照日期后点查跳到同名另一站 | 链接与图范围全部由 `(issuance, station_id, date, scope)` 键解析；布局画像只改列/站顺序；同名站 `ST-A-EAST/WEST` | 三簿 `audit_keyed_links`（源行主键/源列 ISO/所在班次区块 vs 目标键）；同名站 7/9 独立断言；换布局版全量复审 |
| 两版按实际签发范围显示图、已保存值、可回查来源 | 显式 `scope_members(issuance,ticket)`；图缓存来自范围矩阵；台账/证据/链接同源于此；V1 与 V2 分别成簿并按签发时间隔离批次 | V1/V2 各自数十项断言；`V1 冻结簿不含 V2…`、`V2 冻结范围不含替换/对照批次`；直接解析 chart numCache 断言点位 |
| 新版 A 周二无点、B 周三 8 查两张原票 | V2 矩阵 A 周二空；站图 A/B 序列周二缓存无 pt、周三 pt=8；B 证据块两张票 | `V2 站图 A 周二缓存无点、A 周三=8`、`B…=8（两票之和）`、主网格空单元格断言、证据块 `ticket_rows` 精确断言 |
| 站图与区域图版本、筛区、真实覆盖一致 | 共用 `看板数据` 矩阵与同一份 `BuildContext` 元数据；两图标题带版本；序列数=覆盖站点/区域数 | `check_view_consistency`：类别轴逐标签相等、标题同版本、类别与筛区日期轴一一对应、序列数=覆盖数、封面一致 |
| 改布局/加同名站/换批次后旧点旧证据按主键可定位 | 主键不可变；定义名锚点；`batch_tickets` 换批不改 `ticket_id`；alt 布局重排后链接复审；V1 文件永久冻结 | robust 与 alt 两簿全部键链接审计；`更换来源批次后旧 ticket 主键与值仍可定位`；`link_map_*.json` 留存映射 |
| 单站晚更正不重访无关图与全部历史票 | SQLite 索引 + 单报告链事务；`incremental.py` 只列 A 站影响视图；trace 审计 | `rebuild_manifest` 5 项检查：仅 A 受影响、B 在无关清单、`full_ticket_table_scans=0`、演示库 A=10 且 B 仍=8 |

## 设计取舍说明

- XlsxWriter 是只写库，每次渲染生成全新包，无法原地补丁工作簿；因此“增量”落在
  **数据处理与变更规划层**：图表数值只读取按 `(station_id, business_date)` 索引的
  范围聚合（不扫描历史票），证据只按被点击的键加载，更正事务只改一条 `report_id`
  的票链；`rebuild_manifest.json` 明确记录应重建的视图集合。生成的每本工作簿本身
  仍是可独立打开、可归档的冻结签发产物（V1 不会被后续更正改写）。
- 图表中“点查”在 Excel 图表对象上没有原生逐点超链接，因此可点击的点查落点是
  与图表同源数据的看板数值格、地图标记和名册/台账/证据链接；图负责可视化，
  网格/地图标记负责主键导航，二者共享同一矩阵与键集合。
- 验收器直接解析 OOXML（含图表 `numCache` 的 `pt idx/value`、`<hyperlink location>`、
  定义名、drawing→chart 关系），不依赖 Excel，也不依赖 openpyxl；openpyxl 仅用于
  额外的打开冒烟与 pytest。
