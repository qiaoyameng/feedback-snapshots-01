# 供应商周报出件 · 对账变更清单

- 运行编号：`canonical-demo`
- 开始：2026-12-09T21:38:40+00:00；结束：2026-12-09T21:38:40+00:00
- 收件目录：`/Users/guo/Documents/GSB/1109/batches/personal-116-20261210/control/questions/GSB1109-PERSONAL-63013/workspace/weekly_close_demo/inbox`
- 账册目录：`/Users/guo/Documents/GSB/1109/batches/personal-116-20261210/control/questions/GSB1109-PERSONAL-63013/workspace/weekly_close_demo/state`

## 运行汇总

| 指标 | 数量 |
| --- | --- |
| 上传批次总数 | 7 |
| 接受批次 | 5 |
| 拒绝批次 | 1 |
| 重复上传（不增版次/交易） | 1 |
| 真实新增记录 | 13 |
| 更正记录 | 2 |
| 撤销记录 | 1 |
| 批次级拒绝 | 1 |
| 行级拒绝/排除 | 4 |

## 一、真实新增（add）

| 供应方 | 服务日 | 区域 | 记录号 | 新增值（规范字段） | 原件坐标 | 批次/版次 |
| --- | --- | --- | --- | --- | --- | --- |
| ALPHA | 2026-12-07 | R1 | ALPHA-A-001 | record_id=ALPHA-A-001, service_day=2026-12-07, region=R1, item=甲料, quantity=5, amount=500 | ALPHA周报W1!R12C1 | ALPHA_weekly_20261207_v1.xls / v1 |
| ALPHA | 2026-12-07 | R1 | ALPHA-B-002 | record_id=ALPHA-B-002, service_day=2026-12-07, region=R1, item=乙料, quantity=10, amount=1000 | ALPHA周报W1!R13C1 | ALPHA_weekly_20261207_v1.xls / v1 |
| ALPHA | 2026-12-07 | R1 | ALPHA-D-004 | record_id=ALPHA-D-004, service_day=2026-12-07, region=R1, item=丁料, quantity=3, amount=300 | ALPHA周报W1!R14C1 | ALPHA_weekly_20261207_v1.xls / v1 |
| ALPHA | 2026-12-08 | R2 | ALPHA-C-003 | record_id=ALPHA-C-003, service_day=2026-12-08, region=R2, item=丙料, quantity=7, amount=700 | ALPHA周报W1!R17C1 | ALPHA_weekly_20261207_v1.xls / v1 |
| ALPHA | 2026-12-08 | R2 | ALPHA-E-005 | record_id=ALPHA-E-005, service_day=2026-12-08, region=R2, item=戊料, quantity=2, amount=200 | ALPHA周报W1!R18C1 | ALPHA_weekly_20261207_v1.xls / v1 |
| BETA | 2026-12-07 | R1 | BETA-M-01 | record_id=BETA-M-01, service_day=2026-12-07, region=R1, item=螺栓, quantity=100, amount=1000 | BETA周报W1!R12C1 | BETA_weekly_20261207_v1.xls / v1 |
| BETA | 2026-12-07 | R1 | BETA-M-02 | record_id=BETA-M-02, service_day=2026-12-07, region=R1, item=螺母, quantity=200, amount=400 | BETA周报W1!R13C1 | BETA_weekly_20261207_v1.xls / v1 |
| BETA | 2026-12-08 | R3 | BETA-R3-01 | record_id=BETA-R3-01, service_day=2026-12-08, region=R3, item=垫片, quantity=50, amount=250 | BETA周报W1!R16C1 | BETA_weekly_20261207_v1.xls / v1 |
| BETA | 2026-12-08 | R3 | BETA-R3-02 | record_id=BETA-R3-02, service_day=2026-12-08, region=R3, item=弹簧, quantity=30, amount=300 | BETA周报W1!R17C1 | BETA_weekly_20261207_v1.xls / v1 |
| GAMMA | 2026-12-07 | R1 | GAMMA-M-01 | record_id=GAMMA-M-01, service_day=2026-12-07, region=R1, item=铜件, quantity=4, amount=400 | GAMMA周报W1!R12C1 | GAMMA_weekly_20261207_v1.xls / v1 |
| GAMMA | 2026-12-08 | R1 | GAMMA-G-01 | record_id=GAMMA-G-01, service_day=2026-12-08, region=R1, item=铝件, quantity=8, amount=800, remark=原价 | GAMMA周报W1!R15C1 | GAMMA_weekly_20261207_v1.xls / v1 |
| GAMMA | 2026-12-08 | R1 | GAMMA-G-02 | record_id=GAMMA-G-02, service_day=2026-12-08, region=R1, item=钢件, quantity=1, amount=50 | GAMMA周报W1!R16C1 | GAMMA_weekly_20261207_v1.xls / v1 |
| ALPHA | 2026-12-07 | R1 | ALPHA-N-009 | record_id=ALPHA-N-009, service_day=2026-12-07, region=R1, item=新料, quantity=2, amount=200, remark=周一新版新增 | ALPHA周一新版v2!R14C1 | ALPHA_mon_20261207_v2_signed.xls / v2 |

## 二、更正（correct，旧值→新值）

| 供应方 | 服务日 | 记录号 | 变更字段 | 旧值→新值 | 新件坐标 | 原账证据 |
| --- | --- | --- | --- | --- | --- | --- |
| ALPHA | 2026-12-07 | ALPHA-B-002 | quantity, amount | quantity: '10'→'12'; amount: '1000'→'1200' | ALPHA周一新版v2!R12C1 | ALPHA周报W1!R13C1 |
| GAMMA | 2026-12-08 | GAMMA-G-01 | quantity, amount, remark, op | quantity: '8'→'9'; amount: '800'→'900'; remark: '原价'→'单价调整'; op: ''→'更正' | GAMMA周二明细v2!R11C1 | GAMMA周报W1!R15C1 |

## 三、撤销（cancel，完整新版覆盖范围内消失的记录）

> 撤销仅发生在签明完整的全量新版所实际覆盖的服务日内；未被新版覆盖的服务日（如原周二来件）保持原版可查。

| 供应方 | 服务日 | 区域 | 记录号 | 撤销前值 | 原账坐标 | 撤销依据（新件） |
| --- | --- | --- | --- | --- | --- | --- |
| ALPHA | 2026-12-07 | R1 | ALPHA-A-001 | record_id=ALPHA-A-001, service_day=2026-12-07, region=R1, item=甲料, quantity=5, amount=500 | ALPHA周报W1!R12C1 | ALPHA_mon_20261207_v2_signed.xls（v2）覆盖 2026-12-07 且不含该记录 |

## 四、拒绝范围（reject，不入账/不撤账）

### 4.1 批次级拒绝（覆盖证明不完整等）

| 文件 | 供应方/版次 | 拒绝原因 | 说明 | 覆盖证据 |
| --- | --- | --- | --- | --- |
| BETA_R3_supplement_blank_first_page.xls | BETA / v2 | missing_signature, incomplete_page_boundaries, blank_first_page, declared_page_count_short | 全量报告未获完整覆盖证明，不能替换或冲销任何已入账服务日。 | complete=False；reasons=missing_signature,incomplete_page_boundaries,blank_first_page,declared_page_count_short；segments=1；first_page_blank=True |

### 4.2 行级拒绝与排除（尾部总计疑似交易号等）

| 来源文件 | 坐标 | 原因 | 事实 |
| --- | --- | --- | --- |
| ALPHA_weekly_20261207_v1.xls | ALPHA周报W1!R19C7 | tail_total_lookalike_string | 尾部总计行 ALPHA周报W1!R19C1（标签“尾部总计”）的 ALPHA周报W1!R19C7 含疑似交易号“TXN-20261208-TAIL-0007”；该字符串位于总计块，按汇总行处理，不得作为实收记录入账。 |
| BETA_weekly_20261207_v1.xls | BETA周报W1!R18C7 | tail_total_lookalike_string | 尾部总计行 BETA周报W1!R18C1（标签“尾部总计”）的 BETA周报W1!R18C7 含疑似交易号“TXN-20261208-BETA-TAIL-0003”；该字符串位于总计块，按汇总行处理，不得作为实收记录入账。 |
| GAMMA_weekly_20261207_v1.xls | GAMMA周报W1!R17C7 | tail_total_lookalike_string | 尾部总计行 GAMMA周报W1!R17C1（标签“尾部总计”）的 GAMMA周报W1!R17C7 含疑似交易号“TXN-20261208-GAMMA-TAIL-0004”；该字符串位于总计块，按汇总行处理，不得作为实收记录入账。 |
| ALPHA_mon_20261207_v2_signed.xls | ALPHA周一新版v2!R15C7 | tail_total_lookalike_string | 尾部总计行 ALPHA周一新版v2!R15C1（标签“尾部总计”）的 ALPHA周一新版v2!R15C7 含疑似交易号“TXN-20261207-V2-TAIL-0002”；该字符串位于总计块，按汇总行处理，不得作为实收记录入账。 |

## 五、重复上传（幂等）

| 文件 | 指纹 | 首次处理状态 | 结果 |
| --- | --- | --- | --- |
| ALPHA_mon_20261207_v2_signed.xls | `34bd862bc81579ae…` | accepted | 识别为同一批字节，未新增版次或交易 |

## 六、覆盖证明与实际替换日

| 文件 | 类型 | 签署 | 摘要校验 | 声明覆盖日 | 页段 | 裁决 | 实际替换范围 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| ALPHA_weekly_20261207_v1.xls | full | 是:周签 | True | 2026-12-07, 2026-12-08 | 2 | 接受 | ALPHA/2026-12-07→E-ALPHA-2026-12-07-1, ALPHA/2026-12-08→E-ALPHA-2026-12-08-1 |
| BETA_weekly_20261207_v1.xls | full | 是:李签 | True | 2026-12-07, 2026-12-08 | 2 | 接受 | BETA/2026-12-07→E-BETA-2026-12-07-1, BETA/2026-12-08→E-BETA-2026-12-08-1 |
| GAMMA_weekly_20261207_v1.xls | full | 是:赵签 | True | 2026-12-07, 2026-12-08 | 2 | 接受 | GAMMA/2026-12-07→E-GAMMA-2026-12-07-1, GAMMA/2026-12-08→E-GAMMA-2026-12-08-1 |
| ALPHA_mon_20261207_v2_signed.xls | full | 是:周签 | True | 2026-12-07 | 1 | 接受 | ALPHA/2026-12-07→E-ALPHA-2026-12-07-2 |
| GAMMA_tue_detail_20261208_v2.xls | detail | 是:赵签 | True | 2026-12-08 | 1 | 接受 | GAMMA/2026-12-08→E-GAMMA-2026-12-08-2 |
| BETA_R3_supplement_blank_first_page.xls | full | 否 | — | 2026-12-08 | 1 | 拒绝 | （无） |
| ALPHA_mon_20261207_v2_signed.xls | full | 是:周签 | True | 2026-12-07 | 1 | 重复（首次 accepted） | 重复上传，本次未替换（首次状态 accepted） |

## 七、中断可见性与当前对外版本

新版仅在覆盖证明充分确证后于单个事务内切换 `(供应方, 服务日)` 指针；提交前中断会整体回滚，对外仍读取完整旧版。重复上传不产生新版次。

| 供应方 | 服务日 | 当前版次UID | 序号 | 报表版次 | 方式 | 记录数 |
| --- | --- | --- | --- | --- | --- | --- |
| ALPHA | 2026-12-07 | E-ALPHA-2026-12-07-2 | 2 | v2 | full | 3 |
| ALPHA | 2026-12-08 | E-ALPHA-2026-12-08-1 | 1 | v1 | full | 2 |
| BETA | 2026-12-07 | E-BETA-2026-12-07-1 | 1 | v1 | full | 2 |
| BETA | 2026-12-08 | E-BETA-2026-12-08-1 | 1 | v1 | full | 2 |
| GAMMA | 2026-12-07 | E-GAMMA-2026-12-07-1 | 1 | v1 | full | 1 |
| GAMMA | 2026-12-08 | E-GAMMA-2026-12-08-2 | 2 | v2 | detail | 2 |

逐条坐标对账见 `reconciliation.md` / `reconciliation.json`。
