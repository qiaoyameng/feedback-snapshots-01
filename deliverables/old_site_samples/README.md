# 旧站点样件（可复开 DICOM）

这里是苍梧旧台 `CW-LEGACY-01`（虚构站点“苍梧虚构校准站”）写出的 6 个 DICOM
登记样件，均为 Explicit VR Little Endian、带 Part 10 前导与 `DICM`，
可用当前仓库的 pydicom 直接 `dcmread`（默认严格模式即可，无需 `force`）。

| 文件 | 场景 | 关键字段与声明 | 别名原字节（hex） |
| --- | --- | --- | --- |
| `initial_pair/INIT-CW-LEGACY-01_HD-alias_IR58.dcm` | 初始两笔同显示别名·旧台笔 | `(0008,0005)=ISO_IR 6\ISO 2022 IR 58`；`(0043,1003)=曜衡校准` | `1b 24 29 41 ea d7 ba e2 d0 a3 d7 bc` |
| `old_finished/FIN-CW-LEGACY-01_M2-alias_GB18030.dcm` | 未改旧台成品·子件 M-2 自带设置 | `(0008,0005)=GB18030`；`(0043,1003)=拾波校准` | `ca b0 b2 a8 d0 a3 d7 bc` |
| `rename/REN-CW-LEGACY-01_G1-GEN1_original_IR58.dcm` | G-1 改名前真实原记录（保留） | `ISO_IR 6\ISO 2022 IR 58`；`(0043,1003)=导光校准` | `1b 24 29 41 b5 bc b9 e2 d0 a3 d7 bc` |
| `rename/REN-CW-LEGACY-01_G1-GEN2_renamed_IR58.dcm` | G-1 改名 GEN2（原码位范围内） | 同声明；`(0043,1003)=导光定标`；`(0043,1008)=GEN1 文件 SHA-256` | `1b 24 29 41 b5 bc b9 e2 b6 a8 b1 ea` |
| `head_migration/HEAD-H630-PKG_GEN1_parent-IR58.dcm` | 父声明 GEN1 头包 | 顶层 `ISO_IR 6\ISO 2022 IR 58`；`(0043,1007)[0]` 无自带声明→继承，`同衡校准`；`[1]` 自带 `ISO_IR 192`，`同衡校准` | X: `1b 24 29 41 cd ac ba e2 d0 a3 d7 bc`；Y: `e5 90 8c e8 a1 a1 e6 a0 a1 e5 87 86` |
| `head_migration/HEAD-H630-PKG_GEN2_parent-UTF8.dcm` | 父声明更新 GEN2（仅 X 重发） | 顶层 `ISO_IR 192`；`[0]` 继承→UTF-8 重发；`[1]` 自带 UTF-8 原样 | X: `e5 90 8c e8 a1 a1 e6 a0 a1 e5 87 86`；Y: `e5 90 8c e8 a1 a1 e6 a0 a1 e5 87 86` |

复开示例：

```sh
# 字段原始字节（不经重新编码）可由 RawDataElement 取得；
# 解码显示需调用 ds.decode() 或在读取后由 pydicom 字符集流程处理。
../../.venv/bin/python - <<'PY'
from pydicom import dcmread
p = "rename/REN-CW-LEGACY-01_G1-GEN1_original_IR58.dcm"
ds = dcmread(p)
print(ds.StationName, ds.SpecificCharacterSet)
print(ds.get_item(0x00431003).value.hex(" "))  # 实际原字段字节
ds.decode()
print(ds[0x00431003].value)                     # 导光校准
PY
```

每个文件的 SHA-256 见 `../evidence/sha256_manifest.txt`；逐字段证据见
`../evidence/raw_field_bytes.json` 与 `../evidence/TRACEABILITY.md`。
全部名称均为虚构。
