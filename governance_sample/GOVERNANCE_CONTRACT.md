# 供应扩展槽双格式治理契约

本契约约束供应扩展槽的**原件（SourceDocument）**、**签发合同（IssuanceContract）**、
两种成品格式与审计复验卷。样件代码在同目录 `contract.py`，可运行场景在
`build_sample.py`，复验测试在 `test_governance.py`。

## 1. 原件必备字段

每张原件必须可回查以下信息，缺一不得入台账：

| 字段 | 含义 |
| --- | --- |
| `doc_id` | 原件号（A、Z、B、C……） |
| `supplier` | 供应方/签单方 |
| `raw_value` | 原件上的原字符串，批号保留前导零（如 `"03"`） |
| `numeric` | 可解析数值；批号类为 `None` |
| `unit` | 已确认单位；含义待核时为 `None` |
| `role` | `measurement` 计量 / `batch_number` 批号 / `pending` 待核 |
| `weight_included` | 是否进入重量合计 |
| `contract_id` | 签发合同；同一供应方不同原件可属独立合同 |
| `batch_id` | 签发批次；未确认时为 `None` |
| `imprint_date` | 印字日期 |
| `pending_reason` | 待核原因；仅待核件填写 |

固定事实：A=3 kg、Z=0 kg 均为计量原件且进入合计；Z 的数值 0 与 A 的 3 享有同等
kg 单位证据。供应方 P 的 B、C 原字符串同为 `"03"`，但分属合同 `CT-PB-002` 与
`CT-PB-003`，首版均为待核，不进合计。首版合计恒为 **3 kg**、有效计量原件 **2 张**。

## 2. 版本与声明规则

1. 台账按版冻结（`Ledger`），版号一经发布不可改写。
2. 合同声明（`Declaration`）**只能追加**，在新版生效；历史版角色与单位结论永久保留。
3. 第二版仅为 B 的合同补一条生效声明：`"03"` 是保留前导零的批号（`batch_number`，
   批号 `LOT-03-B`）；C 无声明，继续 `pending`。
4. 补签后两版合计均为 3 kg、有效计量数均为 2；B 的原字符串与批号角色只在新版可查，
   首版回查仍显示待核。其他供应方已归档内容（A、Z）逐对象不变。

## 3. 双格式成品契约

### 3.1 结构化字典 `structured-slot-dict/v1`

保留第 1 节全部字段，另带 `format` 与 `edition`。字段可直接与同版交接材料逐项核对。

### 3.2 旧数组（固定两格）

每行严格为 `[原件号, 槽内值]`：

- 计量原件槽内放数值：`["A", 3.0]`、`["Z", 0.0]`；
- 其余原件槽内放原字符串：`["B", "03"]`、`["C", "03"]`；
- **不携带单位、含义标志、合同、批号、待核原因**。

两版旧数组规范字节完全相同
（`[["A",3.0],["Z",0.0],["B","03"],["C","03"]]`），含义差异只能从同版交接材料回查。

### 3.3 读者能力边界

- `StructuredView`：可读取全部字段并做证据回查。
- `LegacyView`：只能 `slot()` 取两格；调用 `unit()` 直接抛
  `EvidenceNotAvailable`，禁止从数值或字符串反推单位/含义。
- `BareLegacyArchive`：只有数组字节、无任何原交接材料的旧档。回查结果
  `unit_evidence = absent`、`role_confirmed = false`、
  `usable_for_metric_voucher = false`，并明示“不得冒充已证单位或已确认批号”。

## 4. 回查与计量凭证资格

`RecheckResult` 区分“成品中可打开的字段”与“有材料支撑的证据”：

- `unit_evidence`：`confirmed`（有生效声明）/ `pending`（原件在案待核）/
  `absent`（无交接材料）。
- 计量凭证资格 `usable_for_metric_voucher` 必须同时满足：存在生效声明、
  角色为 `measurement`、单位非空、`weight_included=True`。
- 批号件即使含义已确认，也不作计量凭证；待核件与裸数组件一律不合格。
- 旧数组借助同版台账回查时，结论中必须注明证据来自交接材料而非数组本身。

## 5. 出口允许附单

附单（`Attachment`）自带声称对应原件号、批号、印字日期、数值、单位、原字符串。
`evaluate_attachment` 给出三种互斥结论：

1. **无附单** `no_attachment`：兼容读者仍可按旧形状打开，但无角色/单位可归档。
2. **附单归错原件** `attached_wrong_doc`：批号或其余字段对不上，不得登记角色与单位。
3. **附单正确** `attached_matched`：字段与原件一一对应，兼容读者按旧形状打开，
   归档登记当时角色与单位。

## 6. 审计方限页复验卷

复验卷容量固定为 2 页，凭证页（`CertificatePage`）可一页共同确认多张原件，
每页逐原件声明签发批次（合签页允许覆盖多个批次）。`build_dossier` 回执三态：

| 工单 | 凭证构成 | 回执状态 | 实际附件页数 | 可确认原件 |
| --- | --- | --- | --- | --- |
| WO-1 | A、Z 盖章计量各一页 + B 批号一页 | `over_capacity` | 容量内 2 页（提出 3 页） | A、Z |
| WO-2 | Z+B 合签一页、A 单独一页 | `complete` | 2 页 | A、Z、B |
| WO-3 | 一页形似附单，A 字段全同但来自另一签发批次 | `batch_mismatch` | 1 页（整卷拒收） | 无 |

规则：

- 先查生效声明（历史版 B 无声明时直接记“含义仍待核”），再核签发批次；
- 三份工单的旧数组字节完全相同，结论差异只来自凭证与交接材料；
- 超容量时回执只列容量内实际可附页与可确认原件，禁止给出“三项皆已证”的卷；
- 批次对应失败时整卷不得作为复验凭证，`confirmable_docs` 为空。

## 7. 补签重读纪律

`SourceReader` 记录每次源原件读取。十万条同形 `"03"` 记录中仅 B 获准补签：

- 补签期间源原件读取次数恰为 1，且只读取 B，其余 99,999 条零读取；
- 历史版重量（3 kg）与 A、Z、B 的来料身份继续按已发材料回查；
- 现行版合计保持 3 kg，B 在新版为批号、历史版仍为待核。

## 8. 运行方式

```bash
python -m governance_sample.build_sample       # 场景演示
python -m governance_sample.emit_artifacts      # 写出 artifacts/ 成品文件
pytest governance_sample -v                     # 24 项复验测试
```
