# 诊断交付摘要 — GSB1109-PERSONAL-63015

题目：旧 XLS 长单位名在同一处截断并错带相邻条目字符。完整可复核诊断、样卷与字节证据在
`forensic_63015/`（主报告 `forensic_63015/DIAGNOSIS.md`，机器结果 `forensic_63015/out/diagnosis.json`）。

## 结论

- 神谕：首条名称 = `A`×8208 + `甲乙`（8210 字符，SST[0]）；下一条 = `丙公司`（SST[1]）。
- 最早不一致的逻辑字符串：**SST[0]**；受影响源单元格：工作表 `单位名录` 的 **`A1`**
  （LABELSST → `sst_index=0`；坏卷记录头在 Workbook 流偏移 `8425` / 文件偏移 `9961`）。
- 首个发生串字偏差的实际记录：SST 之后的**第一个 CONTINUE（`0x003C`）**，记录头流偏移 `8343`、
  文件偏移 `9879`，接缝首差异在 payload 偏移 1（流字节偏移 `8348`）：
  合法卷 `32 75 59 4E`（甲乙） vs 坏来件卷 `19 4E 6C 51 F8 53`（丙公司 UTF-16LE），
  且该 6 字节与坏卷自身 SST[1] 的字符字节（同一 CONTINUE payload 偏移 10）逐字节相同。
- 定性：**8208 处的记录边界是合法布局，坏的是来件接缝载荷（坏来件）**。两份合法卷在不同记录边界
  （A：8208 处压缩→UTF-16 合法切换；B：UTF-16 在 3000/6000/8208 切分，含富文本 run `[[1,0],[0,12]]`
  与 ExtRst/EXTSST）下，独立解码器与 xlrd 2.0.2 读出的可见文本完全一致且等于神谕。
- `truncated_tail.xls`（10237 字节，比对齐完整卷少 3 字节）明确判定**损坏**：xlrd 原生抛
  `struct.error: unpack requires a buffer of 4 bytes`（尾部 EOF 头仅剩 `0x0A`）；
  截断前 SST[0]/SST[1] 与 `A1/A2` 两条 LABELSST 完整确证，内存补 3 个零字节后 xlrd 读出全部神谕内容。

## 交付物

- 可打开样卷（`file` 识别为 `CDFV2 Microsoft Excel`，xlrd 可开）：
  - `forensic_63015/samples/legal_boundary_a.xls` — 合法卷 A（边界方案 1）
  - `forensic_63015/samples/legal_boundary_b_rt_ext.xls` — 合法卷 B（边界方案 2 + 富文本 + 扩展数据）
  - `forensic_63015/samples/bad_seam_bleed.xls` — 坏来件重放（xlrd 复现 `A1 = A×8208 + 丙公司`）
  - `forensic_63015/samples/truncated_tail.xls` — 末尾少 3 字节的损坏卷（内容保全 + 修复重放）
  - `forensic_63015/samples/MANIFEST.json` — 哈希、偏移与布局元数据
- 工具与证据：`forensic_63015/build_samples.py`（确定性生成器）、`forensic_63015/diagnose.py`
  （13 项自检全过）、`forensic_63015/kit/biffkit.py`（独立 CFB/BIFF/SST 解析）、
  `forensic_63015/seam_probe.py`（畸形接缝探测）、`forensic_63015/out/walk_*.txt`（逐记录十六进制）。
- 仓库测试回放：`tests/test_forensic_63015.py`（6 个测试通过；全仓 `pytest tests` 90 passed）。

## 一键复核

```sh
cd forensic_63015
./replay.sh
# 或分步：
../.venv/bin/python build_samples.py
../.venv/bin/python diagnose.py --check
../.venv/bin/python -m pytest ../tests/test_forensic_63015.py -q
```

结论严格针对上述样卷中可字节级重放的情况；未对工作区之外的原始旧 XLS 私有字节作推断。
