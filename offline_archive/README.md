# 离线封存试办工具（`offline_archive`）

对拷到离线机器的 fsspec 本地缓存做**只读审计、版本裁决与封存**，解决三类
混档风险：同名旧整件、块宽不同的新版分块、以及从未实写过的稀疏洞。

## 它保证什么

- **不把洞里的零当数据**：每个副本先用 `SEEK_DATA/SEEK_HOLE` 枚举真实写入
  区间；文件系统关闭后不保留稀疏（部分沙箱/合成 FS）时，自动降级为以 fsspec
  元数据 `blocks` 为实写权威，并在报告里显式标注 `sparse_detection: false`。
- **逐段核版本**：按各副本块边界切分字节段，段内对每份完整覆盖的副本流式
  计算 sha256。单版本 => `consistent`；多版本 => `conflict`，附可定位原件
  （目录、数据文件、块宽、块号、各自 sha256）与“待核”结论；全是洞 =>
  `missing`，精确给出尚需查的字节范围。
- **回执能裁决冲突**：范围回执（`[start,end)` + sha256，可带来源站点）逐副本
  独立读回比对。匹配的副本裁决为正本并置 `verified`，被否的旧版本保留在
  `rejected_evidence`；同一范围两张回执 sha256 不同 => `receipt-vs-receipt`
  矛盾；所有副本都不匹配 => `receipt-mismatch` 矛盾。未受影响的段维持
  `consistent`，可继续使用。
- **不复制整套缓存、内存有上界**：全部用定长 `pread`/`pwrite` 流式处理，
  额外缓冲约为块长的常数倍；完整件且单一来源时优先 CoW 克隆（APFS
  `clonefile(2)`、Linux `FICLONE`），不产生物理数据副本。
- **真正离线可用**：封存件含数据文件与 `archive-manifest.json`。完整件可由
  `OfflineArchiveReader` 逐段打开并复核全长 sha256；读洞抛 `MissingRangeError`
  而非返回零。测试覆盖“物理移走旧缓存目录后仍能打开复核”。

## 命令行

```sh
# 只读审计（可重复 --cache / --receipt）
python -m offline_archive audit \
  --cache dir_a --cache dir_b --cache dir_c \
  --path data/part.bin --size 33554432 --chunk 262144 \
  --receipt receipt-new.json --receipt receipt-dispute.json \
  --json report.json

# 按裁决实体化封存件（矛盾/缺证段保留为稀疏洞，坐标写入清单）
python -m offline_archive archive \
  --cache dir_a --cache dir_b \
  --path data/part.bin --size 33554432 --chunk 262144 \
  --receipt receipt-new.json --out-dir ./sealed

# 旧缓存移走后的离线复核
python -m offline_archive verify --archive-dir ./sealed
```

## 回执格式

UTF-8 JSON 列表，同一路径可由多份回执、多个站点共同见证：

```json
[
  {
    "path": "data/part.bin",
    "ranges": [
      {"start": 4194304, "end": 5242880, "sha256": "<64 hex>", "source": "station-x"}
    ]
  }
]
```

## 裁决状态

| 状态 | 含义 |
| --- | --- |
| `verified` | 有回执匹配，版本经见证 |
| `consistent` | 单版本、无矛盾，可继续使用 |
| `conflict` | 副本间或回执间矛盾，附原件证据与待核结论 |
| `missing` | 所有副本在该范围都是洞/截断，精确报尚需查范围 |

## 测试

```sh
.venv/bin/python -m pytest offline_archive/tests/ -q
```

测试用真实 `fsspec.caching.MMapCache` 产出稀疏分块，并断言：单次 `pread`
不超过块长、总读量不超过实写区间之和、峰值常驻内存增量低于 48 MiB、封存件
在旧缓存被 `shutil.move` 移走后仍可逐段打开且全长哈希一致。
