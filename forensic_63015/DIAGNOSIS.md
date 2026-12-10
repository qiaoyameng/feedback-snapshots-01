# 诊断报告 GSB1109-PERSONAL-63015

主题：旧 XLS 长单位名在同一记录边界截断并错带相邻条目字符——可重放样卷与根因证据。

## 结论（针对本批样卷可重现的情况）

- 最早不一致的逻辑字符串是 SST 共享串表第 `0` 条，即工作表 `单位名录` 的 **A1** 单元格；正确值为 `8208` 个 `A` 后接「甲乙」（共 8210 字符），下一条 SST[1]/A2 为「丙公司」。
- 坏来件重放卷 `bad_seam_bleed.xls` 中，xlrd 2.0.2 干净复现症状：A1 读成 `8208` 个 `A` 后接「丙公司」（首处字符偏差在逻辑偏移 **8208**，恰为 8208 个 A 结束、「甲乙」应开始的同一位置），A2 仍为「丙公司」。
- 记录顺序上**最早的字节差异**在 SST 记录（`0x00FC`，流偏移 `120`/文件偏移 `1656`）内 SST[0] 的 `cch` 字段（payload 偏移 8，绝对流字节偏移 `132`）：合法卷 `12 20`=8210，坏卷 `13 20`=8211；这是为容纳串入的 3 个字符而做的长度调整。
- 语义上**首个发生串字偏差的实际记录是 SST 之后的第一个 CONTINUE 记录**（`0x003C`，记录头流偏移 `8343`、文件绝对偏移 `9879`；接缝首字节差异在 payload 偏移 1、流字节偏移 `8348`）：该处恢复字符段在合法卷为 `3275594e`（「甲乙」），坏卷为 `194e6c51f853`（「丙公司」的 UTF-16LE），且坏卷该 6 字节与其自身 SST[1] 字符字节（同一 CONTINUE payload 偏移 10）逐字节相同（证实为相邻条目字节串入）。
- 定性：**该处的记录边界布局是合法布局，坏的是来件接缝载荷**。两份合法卷在不同记录边界（A：8208 处压缩→UTF-16 合法切换；B：UTF-16 在 3000/6000/8208 内部切分并含富文本 run 与 ExtRst/EXTSST）下，经独立解码器与 xlrd 读出的可见文本完全一致且等于神谕值；因此 8208 截断点本身不能解释串字，症状来自接缝处被错链/覆盖的相邻记录字节（坏来件）。
- `truncated_tail.xls` 明确判定为**损坏卷**：交付文件仅比完整对齐卷少 `3` 字节（工作表 EOF 记录头末尾的 3 个零字节（记录码 0x000A 的低字节 0x0A 残存为文件最后一字节）），xlrd 原生打开抛 `error: unpack requires a buffer of 4 bytes`；但截断点之前的 SST[0]/SST[1] 与 `单位名录!A1/A2` 两条 LABELSST 均完整确证，向内存补回 3 个缺失零字节后 xlrd 即读出全部神谕内容。

## 样卷清单（均可由 `build_samples.py` 确定性重建）

| 文件 | 大小 | SHA-256(前16) | 边界/内容设计 | xlrd 结果 |
|---|---:|---|---|---|
| `samples/legal_boundary_a.xls` | 10240 | `eb2628acaf6554d8` | 边界在字符8208；压缩A段后 CONTINUE 标志 0x01 切 UTF-16 接「甲乙」，同记录含 SST[1] | 打开，A1/A2 全对 |
| `samples/legal_boundary_b_rt_ext.xls` | 18432 | `9bdf92beba0ab33d` | UTF-16 在 3000/6000/8208 切三条 CONTINUE；2 个富文本 run；ExtRst 跨原始边界；附 EXTSST | 打开，A1/A2 全对；A1 富文本 run=[[1, 0], [0, 12]] |
| `samples/bad_seam_bleed.xls` | 10240 | `f842752ba0745c88` | 与 A 同几何；8208 接缝恢复段被替换为「丙公司」字节并保留真 SST[1] | 打开并复现症状 A1 尾='AAA丙公司' |
| `samples/truncated_tail.xls` | 10237 | `3f1406d59ec5eb55` | 与 A 同内容；经对齐 FORMAT 使流止于 512 边界后，文件末尾仅截 3 字节（EOF 头残 0x0A） | xlrd 抛 error（损坏） |

机器可读清单与全部偏移见 `samples/MANIFEST.json`；逐记录十六进制证据见 `out/walk_<specimen>.txt` 与 `out/diagnosis.json`。

## 最早不一致的逻辑字符串与受影响单元格

- 逻辑串顺序即 SST 索引：`SST[0] = AAAAAAAAAAAAAAAAAAAA…`（8208×A+甲乙，8210 字符），`SST[1] = 丙公司`。
- 坏来件卷 `bad_seam_bleed.xls` 中，引用 `SST[0]` 的源单元格为 **`单位名录!A1`**（row=0,col=0，LABELSST 记录头流偏移 `8425` / 文件绝对偏移 `9961`）；`单位名录!A2` 引用 `SST[1]`（流偏移 `8439` / 文件偏移 `9975`）。
- 合法孪生卷 `legal_boundary_a.xls` 的同一逻辑单元格 LABELSST 位于流偏移 `8423`/`9959`（A1）与 `8437`/`9973`（A2）；坏卷首个 CONTINUE 长 2 字节，其后记录顺移 +2，属同一布局几何下的派生偏移。
- 对坏卷的独立严格解码与 xlrd 一致：`SST[0]` 首处偏差在字符偏移 8208；故最早不一致的逻辑字符串是 **SST[0]**，受影响源单元格是 **`单位名录!A1`**，首个把错字带入逻辑串的实际记录是其后的第一个 CONTINUE（偏移见下节）。

## 合法布局的对照证据（两种不同记录边界，可见文本一致）

| 检查 | 卷 A | 卷 B |
|---|---|---|
| SST 物理记录 | SST + 1 CONTINUE | SST + 4 CONTINUE + EXTSST |
| 8208 点的处理 | 压缩段恰止于 SST 尾；CONTINUE 首字节 `01` 合法切换 UTF-16 接甲乙 | UTF-16 段在 8208 处由 C2→C3 切分，C3 以 `01` 续「甲乙」 |
| 独立解码器 SST[0] | 匹配神谕（8210 字符） | 匹配神谕（8210 字符） |
| xlrd 2.0.2 A1/A2 | 均匹配 | 均匹配 |
| 富文本/扩展 | 无 | A1 run=`[[1,0],[0,12]]`（前12个A加粗，字体1）；fExtSt ExtRst 16 字节；run 数组跨 CONTINUE 按无标志原始语法读取 |

跨边界等价性检查：A1 一致=True；A2 一致=True；两套解码器均等于神谕=True。

## 首个偏差记录与根因字节（坏卷 vs 合法孪生）

两份卷由同一生成器按同一前缀与边界几何产出，逐记录按序配对（共 15 对）。差异共 3 处记录，其中 BOUNDSHEET 的 4 字节 sheet 偏移因坏 CONTINUE 长 2 字节而顺移 +2，属派生指针变化。

**(1) 记录顺序最早的字节差异 —— SST 的 cch 字段**：`SST`，配对序号 6；记录头坏/合法流偏移均为 `120`（文件偏移 `1656`）；payload 首差异在偏移 `8`（绝对流字节 `132`）。

**(2) 根因接缝记录 —— 第一个 CONTINUE**：`CONTINUE`，配对序号 7；记录头流偏移 `8343`（文件偏移 `9879`），长度坏=16/合法=14；payload 首差异偏移 `1`（绝对流字节 `8348`）。

- 配对 #6 `SST`（坏流偏移 120 / 合法 120）：
  - payload 首差异字节偏移 `8`（绝对流 `132`）：坏 `1320004141414141…` vs 合法 `1220004141414141…`
  - 坏窗口 `0200000002000000132000414141414141414141414141414141414141414141`
  - 法窗口 `0200000002000000122000414141414141414141414141414141414141414141`
- 配对 #7 `CONTINUE`（坏流偏移 8343 / 合法 8343）：
  - 字段 length：坏=16 合法=14
  - payload 首差异字节偏移 `1`（绝对流 `8348`）：坏 `194e6c51f8530300…` vs 合法 `3275594e03000119…`
  - 坏窗口 `01194e6c51f853030001194e6c51`
  - 法窗口 `013275594e030001194e6c51f853`
- 配对 #8 `BOUNDSHEET`（坏流偏移 8363 / 合法 8361）：
  - payload 首差异字节偏移 `0`（绝对流 `8367`）：坏 `c320000000000401…` vs 合法 `c120000000000401…`
  - 坏窗口 `c32000000000040155534d4f0d54555f`
  - 法窗口 `c12000000000040155534d4f0d54555f`

出血源证据：坏卷第一个 CONTINUE 中，接缝恢复段字节 `194e6c51f853` 在其 payload 偏移 `1`，而该卷真正的 SST[1]「丙公司」字符字节位于同一 payload 偏移 `10`，两段完全相同=True。

根因链：SST 头声明的串长/选项与物理分段必须满足 CONTINUE 的状态相关语法（续字符数据时 CONTINUE 首字节为编码标志；run 数组与 ExtRst 跨段为原始字节）。合法 A/B 证明该语法在 8208 接缝处可被正确重放；坏卷在同一语法位置放入了属于 SST[1] 的字节，严格解码器与 xlrd 都按表内声明如实得到串字污染——这是**来件数据损坏/接缝错链**，而非 BIFF 记录边界的合法行为，也不是 xlrd 的边界解析缺陷（本仓 xlrd 2.0.2 对全部合法布局读数正确；对任意越界/缺标志/长度失真的畸形接缝则抛 IndexError/struct.error，探测与完整输出见 `seam_probe.py` 与 `out/seam_sweep.txt`）。

## 末尾少字节卷的损坏报告与内容保全

- 来件元数据：原完整文件 `10240` 字节，截断卷 `10237` 字节，移除 `3` 字节；工作表 EOF 记录头末尾的 3 个零字节（记录码 0x000A 的低字节 0x0A 残存为文件最后一字节）
- 对齐构造：自定义 FORMAT(ifmt=164, 格式文本 241 字符, 记录 249 字节) 使 Workbook 流为 8704 字节（512 的整数倍），因此文件物理尾即工作表 EOF 尾，截 3 字节精确落在 EOF 记录头。
- 物理文件 10237 字节，非 512 扇区整数倍（CFB 层告警：{"kind": "cfb_file_tail_not_sector_aligned", "file_size": 10237, "sector_size": 512, "missing_to_next_sector_multiple": 3}）；目录声明 Workbook 流 8704 字节，独立提取仅得 8701 字节（短 3）。
- BIFF 层首处损坏：{"kind": "short_record_header", "offset": 8700, "available": 1, "needed": 4, "code": null, "declared_length": null, "trailing_bytes": "0a"}
- xlrd 原生结果：`opened=False`，`error: unpack requires a buffer of 4 bytes`；捕获 CFB 告警 `WARNING *** file size (10237) not 512 + multiple of sector size (512)`。
- 截断前确证内容（独立记录遍历）：
  - `单位名录!A1`：LABELSST 流偏移 `8672` → SST[0]，值长度 8210，与神谕一致=True
  - `单位名录!A2`：LABELSST 流偏移 `8686` → SST[1]，值长度 3，与神谕一致=True
- 修复重放：在文件尾内存补 `3` 个零字节（补全残存 `0x0A` 所在 EOF 头缺失的 3 字节）后，xlrd 打开成功，A1 匹配=True、A2 匹配=True。

## 复核方法（可重放）

```sh
cd forensic_63015
../.venv/bin/python build_samples.py     # 确定性重建 samples/*.xls 与 MANIFEST.json
../.venv/bin/python diagnose.py --check   # 生成 out/diagnosis.json 与本报告并执行断言
../.venv/bin/python -m pytest ../tests/test_forensic_63015.py -q   # 测试套件内回放
```

也可用仓库自带命令直接读数：

```sh
../.venv/bin/python - <<'PY'
import xlrd
for f in ['legal_boundary_a','legal_boundary_b_rt_ext','bad_seam_bleed']:
    bk = xlrd.open_workbook('samples/%s.xls' % f)
    sh = bk.sheet_by_index(0)
    v = sh.cell_value(0,0)
    print(f, len(v), v[:3], v[-4:], repr(sh.cell_value(1,0)))
PY
```

## 自检断言结果

| 检查 | 结果 | 证据 |
|---|---|---|
| legal_A_opens_in_xlrd_and_matches_oracle | PASS | xlrd 2.0.2 read {'A1': True, 'A2': True} |
| legal_A_independent_sst_matches_oracle | PASS | SST[0] len=8210 tail='AA甲乙' |
| legal_B_opens_and_matches_oracle_at_different_boundaries | PASS | boundary plans differ; xlrd cells match |
| legal_B_rich_runs_and_extension_present | PASS | cell rich runs={'A1': [[1, 0], [0, 12]]} |
| legal_pair_visible_text_identical | PASS | A1/A2 equal across boundary plans and both decoders |
| bad_replay_reproduces_symptom_in_stock_xlrd | PASS | xlrd A1 tail='AAA丙公司' |
| bad_first_deviation_at_logical_offset_8208 | PASS | first mismatch char offset=8208 expected='甲乙' actual='丙公司' |
| bad_earliest_byte_divergence_is_SST_cch | PASS | SST record streamOff=120 cch byte streamOff=132: bad 1320 vs legal 1220 |
| bad_root_cause_seam_record_is_first_CONTINUE | PASS | first CONTINUE streamOff=8343 fileOff=9879; seam payload byte streamOff=8348: bad 194e6c51 vs legal 3275594e |
| bad_seam_bytes_are_the_next_entry_bytes | PASS | {"seam_bytes_hex": "194e6c51f853", "seam_decodes_as": "丙公司", "occurrence_in_first_continue_payload_offset": 1, "genuine_sst1_char_bytes_in_same_continue_offset": 10, "identical_byte_sequences": true} |
| truncated_file_reported_corrupt_by_native_xlrd | PASS | error: unpack requires a buffer of 4 bytes |
| truncated_confirmed_content_preserved | PASS | confirmed LABELSST=[('A1', 0, 8672), ('A2', 1, 8686)]; recovered SST matches oracle=True |
| truncated_inmemory_repair_recovers_oracle | PASS | appended 3 missing header bytes; repair replay matches |

## 范围声明

本诊断的结论严格针对本目录样卷中可字节级重放的四种布局/损坏；未访问也不推断工作区之外那份原始旧 XLS 的私有字节。样卷由 `build_samples.py` 以固定神谕常量确定性生成，任何人可用上述命令重建并复核全部偏移、十六进制证据与阅读器读数。

