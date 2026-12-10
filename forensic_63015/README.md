# GSB1109-PERSONAL-63015 — XLS 长名称截断/串字诊断样卷包

本目录是针对题目现象（旧 XLS 中单位名在同一记录边界截断并错带相邻条目字符）构建的
**可重放工作簿样卷 + 字节级诊断工具包**。全部样卷由纯标准库脚本确定性生成，
诊断同时使用自带的独立 BIFF/CFB 解析器与仓库内的 xlrd 2.0.2 交叉验证。

## 神谕（已知正确内容）

- 首条逻辑字符串（SST 索引 0，单元格 `单位名录!A1`）：`"A" * 8208 + "甲乙"`，共 8210 字符。
- 下一条（SST 索引 1，`单位名录!A2`）：`"丙公司"`，3 字符。
- 关键切点：逻辑字符偏移 **8208**（8208 个 A 结束、「甲乙」应开始之处）。

## 样卷

| 文件 | 角色 | 记录边界设计 | 预期读数 |
|---|---|---|---|
| `samples/legal_boundary_a.xls` | 合法卷 A | SST 内 8208 个压缩 A 恰止于记录尾；首个 CONTINUE 以标志 `01` 合法切换 UTF-16 接「甲乙」，同记录含 SST[1] | xlrd 与独立解码器均等于神谕 |
| `samples/legal_boundary_b_rt_ext.xls` | 合法卷 B（不同边界，含富文本/扩展） | 全 UTF-16，在字符 3000/6000/8208 切分；SST[0] 带 2 个富文本 run（前 12 个 A 加粗）与 16 字节 ExtRst（run 数组跨 CONTINUE 走无标志原始语法）；另附 `EXTSST` | 可见文本与 A 完全一致；`sheet.rich_text_runlist_map[(0,0)] == [(1,0),(0,12)]` |
| `samples/bad_seam_bleed.xls` | 坏来件重放 | 与 A 同几何；SST[0] 的 `cch` 改为 8211，首个 CONTINUE 接缝恢复段被替换为「丙公司」UTF-16 字节（与其自身 SST[1] 字节相同），真 SST[1] 保留 | xlrd 2.0.2 干净复现：`A1 = A*8208 + 丙公司`，`A2 = 丙公司` |
| `samples/truncated_tail.xls` | 末尾少字节卷 | 与 A 同内容/边界；插入一个 241 字符自定义 FORMAT 使 Workbook 流恰为 17×512 字节、CFB 文件止于扇区边界，随后文件末尾精确截去 3 字节（工作表 EOF 头的 3 个零字节，残存代码低字节 `0x0A`；文件 10237 字节） | xlrd 抛 `struct.error: unpack requires a buffer of 4 bytes`；截断前 SST 与 A1/A2 全部确证；内存补 3 零字节即恢复神谕 |

`file samples/*.xls` 均识别为 `CDFV2 Microsoft Excel`；xlrd 的 OLE2 解析器可直接打开
三份非截断卷（截断卷按预期在尾部记录处失败）。

## 诊断结论摘要

- 最早不一致的逻辑字符串：**SST[0]**；受影响源单元格：**`单位名录!A1`**（坏卷 LABELSST
  记录头位于 Workbook 流偏移 `8425` / 文件偏移 `9961`）。
- 记录顺序最早的字节差异在 SST 记录（流偏移 `120`）内 SST[0] 的 `cch`：`12 20`(8210) → `13 20`(8211)。
- 首个把错字带入逻辑串的实际记录：SST 之后的**第一个 CONTINUE**（记录头流偏移 `8343`/文件 `9879`，
  接缝首字节差异在 payload 偏移 1、流字节偏移 `8348`）：合法 `32 75 59 4E`（甲乙）
  vs 坏 `19 4E 6C 51 F8 53`（丙公司），且该 6 字节与同 CONTINUE 内真正 SST[1] 字节（payload 偏移 10）相同。
- 定性：**8208 处的记录边界是合法布局**（两份合法卷在不同边界下读数一致）；
  坏卷的问题是**来件接缝载荷被错链/覆盖（坏来件）**，不是边界语法本身，也不是 xlrd 的合法布局解析缺陷。
- 截断卷明确判损，并保全切点前已确证内容；修复重放证明损失仅限末尾 EOF 头 3 字节。

完整可复核报告（含全部偏移、十六进制窗口、13 项自检）：`DIAGNOSIS.md`；
机器可读结果：`out/diagnosis.json`；逐记录转储：`out/walk_<specimen>.txt`；
畸形接缝探测：`out/seam_sweep.txt`。

## 重放方法

```sh
cd forensic_63015
../.venv/bin/python build_samples.py    # 重建 samples/*.xls 与 samples/MANIFEST.json（确定性）
../.venv/bin/python seam_probe.py        # 畸形接缝变异探测 -> out/seam_sweep.txt
../.venv/bin/python diagnose.py --check  # 生成 DIAGNOSIS.md / out/diagnosis.json / walk_*.txt 并跑 13 项断言
../.venv/bin/python -m pytest ../tests/test_forensic_63015.py -q
# 或一键：./replay.sh
```

`build_samples.py` 与 `kit/biffkit.py` 只依赖 Python 标准库；`diagnose.py` 与测试需要
仓库 `.venv` 中的 xlrd（可 `uv pip install -e .` 或使用题目提供的 `.venv`）。

## 目录

```
forensic_63015/
  DIAGNOSIS.md            # 主诊断报告（由 diagnose.py 生成）
  README.md               # 本文件
  replay.sh               # 一键重放
  build_samples.py        # 四份样卷 + MANIFEST 生成器（神谕常量在此）
  diagnose.py             # 独立记录/SST 分析 + xlrd 交叉验证 + 报告/断言
  seam_probe.py           # 接缝畸形变异探测
  kit/
    biffkit.py            # 最小 CFB 写入/读取、BIFF 成帧、记录遍历、严格 SST 解码器
  samples/                # 交付的可打开样卷（生成产物，可随时重建）
    MANIFEST.json
    legal_boundary_a.xls
    legal_boundary_b_rt_ext.xls
    bad_seam_bleed.xls
    truncated_tail.xls
  out/                    # 诊断产物
    diagnosis.json
    diagnosis 报告数据 / walk_*.txt / seam_sweep.txt
../tests/test_forensic_63015.py  # 仓库测试套件内的回放测试
```

## 范围

结论仅针对本包样卷中可字节级重放的布局与损坏；不涉及工作区之外那份原始旧 XLS 的私有字节。
