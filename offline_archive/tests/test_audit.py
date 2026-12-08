import json
import os
import resource

import pytest

from offline_archive.audit import (
    STATUS_CONFLICT,
    STATUS_CONSISTENT,
    STATUS_VERIFIED,
    _metadata_extents,
    audit_file,
    data_extents,
    sparse_supported,
)
from offline_archive.receipts import load_receipts

from .conftest import (
    sha256_bytes,
    sha256_range,
    version_bytes,
    write_block_cache,
    write_sparse,
    write_whole_cache,
)

LOGICAL = "data/part.bin"
BIG = 1024 * 1024


def _merge(intervals):
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def make_receipt(tmp_path, ranges, name="receipt.json"):
    path = os.path.join(tmp_path, name)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(
            [
                {
                    "path": LOGICAL,
                    "ranges": [
                        {
                            "start": start,
                            "end": end,
                            "sha256": digest,
                            **({"source": source} if source else {}),
                        }
                        for start, end, digest, source in ranges
                    ],
                }
            ],
            handle,
        )
    return path


def test_data_extents_distinguishes_holes(tmp_path):
    path = os.path.join(tmp_path, "sparse.bin")
    write_sparse(path, 8 * BIG, {BIG: b"x" * BIG, 4 * BIG: b"y" * BIG})
    fd = os.open(path, os.O_RDONLY)
    try:
        extents, holes, sparse_ok = data_extents(fd, 8 * BIG)
    finally:
        os.close(fd)
    assert sparse_ok  # lseek 语义可用
    if sparse_supported(str(tmp_path)):
        # 保留稀疏的文件系统：精确识别两段实写、两处洞
        assert extents == [(BIG, 2 * BIG), (4 * BIG, 5 * BIG)]
        assert (0, BIG, "sparse") in holes
    else:
        # 沙箱关闭后整体分配：lseek 仍成功但只剩一个全区间，
        # 能力探测必须报 False，由审计走元数据回退而非盲信
        assert sparse_supported(str(tmp_path)) is False
        assert extents == [(0, 8 * BIG)]


def test_metadata_fallback_recovers_holes_when_sparse_lost(tmp_path):
    storage = os.path.join(tmp_path, "cache-a")
    write_block_cache(
        storage, "f1", size=4 * BIG, blocksize=BIG, blocks=[1, 2],
        pattern="v1",
    )
    detail = {
        "blocks": [1, 2],
        "blocksize": BIG,
        "size": 4 * BIG,
    }
    data_file = os.path.join(storage, "f1")
    actual_size = os.path.getsize(data_file)
    extents, holes = _metadata_extents(detail, actual_size, 4 * BIG)
    assert extents == [(BIG, 3 * BIG)]
    assert (0, BIG, "metadata-implied-hole") in holes
    assert (3 * BIG, 4 * BIG, "metadata-implied-hole") in holes


def test_hole_zeros_are_reported_missing_not_verified(tmp_path):
    # 单个稀疏副本：只有中段实写，洞在读回时是零，但绝不允许当有效数据
    storage = os.path.join(tmp_path, "cache-a")
    write_block_cache(
        storage, "f1", size=4 * BIG, blocksize=BIG, blocks=[1, 2],
        pattern="v1",
    )
    result = audit_file(LOGICAL, [storage], size=4 * BIG, chunk_size=BIG)

    assert result.missing == [(0, BIG), (3 * BIG, 4 * BIG)]
    assert all(
        status != STATUS_VERIFIED for status in result.segment_status.values()
    )
    assert result.complete is False
    # 洞的零没有被当成某版本：无矛盾、无 safe 覆盖洞
    assert result.safe == [(BIG, 3 * BIG)]
    hole_report = next(h for h in result.holes if h["source"].endswith("f1"))
    assert [0, BIG] in hole_report["ranges"]


def test_different_blocksize_same_version_is_consistent(tmp_path):
    # 两份不同块宽的新版分块，内容来自同一版本 => 重叠处哈希一致
    size = 6 * BIG
    dir_a = os.path.join(tmp_path, "cache-a")
    dir_b = os.path.join(tmp_path, "cache-b")
    write_block_cache(
        dir_a, "f1", size, blocksize=BIG, blocks=[0, 1, 2, 3, 4, 5],
        pattern="v2",
    )
    write_block_cache(
        dir_b, "f2", size, blocksize=2 * BIG, blocks=[0, 1, 2],
        pattern="v2",
    )
    result = audit_file(LOGICAL, [dir_a, dir_b], size=size, chunk_size=BIG)

    assert result.conflicts == []
    assert result.missing == []
    assert result.complete is True
    assert result.safe == [(0, size)]
    assert result.whole_file_digest == sha256_bytes(version_bytes("v2", size))
    assert {c.blocksize for c in result.copies} == {BIG, 2 * BIG}


def test_block_content_conflict_is_localized_with_evidence(tmp_path):
    # 重叠处两站报不同内容；未受影响的部分仍可继续用
    size = 4 * BIG
    dir_a = os.path.join(tmp_path, "cache-a")
    dir_b = os.path.join(tmp_path, "cache-b")
    write_block_cache(
        dir_a, "f1", size, BIG, blocks=[0, 1, 2, 3], pattern="v1"
    )
    write_block_cache(
        dir_b, "f2", size, BIG, blocks=[1, 2], pattern="v3"
    )
    result = audit_file(LOGICAL, [dir_a, dir_b], size=size, chunk_size=BIG)

    conflict_ranges = _merge(
        (c.start, c.end) for c in result.conflicts
    )
    assert conflict_ranges == [(BIG, 3 * BIG)]
    assert all(c.kind == "block-mismatch" for c in result.conflicts)
    for conflict in result.conflicts:
        assert len(conflict.evidence) == 2
        digests = {e["sha256"] for e in conflict.evidence}
        assert len(digests) == 2
        # 证据可定位到具体目录、数据文件、块宽、块号
        for evidence in conflict.evidence:
            assert os.path.exists(evidence["data_file"])
            assert evidence["blocksize"] == BIG
            assert evidence["block_number"] in (1, 2)
        assert "待核" in conflict.conclusion
    # 未受影响段继续可用
    assert result.safe == [(0, BIG), (3 * BIG, 4 * BIG)]
    assert result.complete is False


def test_precise_missing_range_when_union_has_gap(tmp_path):
    # 几份副本看似覆盖全长，但 [2MiB,3MiB) 在所有副本里都是洞
    size = 4 * BIG
    dir_a = os.path.join(tmp_path, "cache-a")
    dir_b = os.path.join(tmp_path, "cache-b")
    write_block_cache(
        dir_a, "f1", size, BIG, blocks=[0, 1, 3], pattern="v1"
    )
    write_block_cache(
        dir_b, "f2", size, BIG, blocks=[0, 3], pattern="v1"
    )
    result = audit_file(LOGICAL, [dir_a, dir_b], size=size, chunk_size=BIG)

    assert result.missing == [(2 * BIG, 3 * BIG)]
    assert result.conflicts == []
    assert result.complete is False


def test_metadata_claim_with_sparse_hole_is_dropped(tmp_path):
    # 元数据声称块 2 已缓存，但稀疏文件里并未实写。
    # 该判定依赖真实稀疏探测；不支持稀疏的文件系统上跳过。
    from offline_archive.audit import sparse_supported

    if not sparse_supported(str(tmp_path)):
        pytest.skip("当前文件系统关闭后不保留稀疏洞，无法做此判定")
    storage = os.path.join(tmp_path, "cache-a")
    write_block_cache(
        storage, "f1", 4 * BIG, BIG, blocks=[0, 1, 3], pattern="v1"
    )
    meta_path = os.path.join(storage, "cache")
    with open(meta_path, encoding="utf-8") as handle:
        meta = json.load(handle)
    meta[LOGICAL]["blocks"] = [0, 1, 2, 3]
    with open(meta_path, "w", encoding="utf-8") as handle:
        json.dump(meta, handle)

    result = audit_file(LOGICAL, [storage], size=4 * BIG, chunk_size=BIG)
    assert result.missing == [(2 * BIG, 3 * BIG)]
    claim_ranges = [(c.start, c.end) for c in result.claims]
    assert (2 * BIG, 3 * BIG) not in claim_ranges


def test_receipt_match_verifies_range_via_readback(tmp_path):
    size = 4 * BIG
    truth = version_bytes("v1", size)
    storage = os.path.join(tmp_path, "cache-a")
    write_block_cache(
        storage, "f1", size, BIG, blocks=[0, 1, 2, 3], pattern="v1"
    )
    receipt_path = make_receipt(
        tmp_path,
        [
            (0, BIG, sha256_range(truth, 0, BIG), "station-a"),
            (2 * BIG, 3 * BIG, sha256_range(truth, 2 * BIG, 3 * BIG),
             "station-b"),
        ],
    )
    receipts = load_receipts(receipt_path)
    result = audit_file(
        LOGICAL, [storage], receipts=receipts, size=size, chunk_size=BIG
    )

    assert result.verified == [(0, BIG), (2 * BIG, 3 * BIG)]
    assert (BIG, 2 * BIG) in result.safe
    assert result.complete is True
    checks = {(c["start"], c["end"]): c["verdict"]
              for c in result.receipt_checks}
    assert checks == {(0, BIG): "match", (2 * BIG, 3 * BIG): "match"}
    # 读回量被记录，且来自实际副本
    check = result.receipt_checks[0]
    assert check["read_bytes"] == BIG
    assert check["served_by"]


def test_receipt_mismatch_becomes_located_conflict(tmp_path):
    size = 2 * BIG
    storage = os.path.join(tmp_path, "cache-a")
    write_block_cache(
        storage, "f1", size, BIG, blocks=[0, 1], pattern="v1"
    )
    wrong = sha256_bytes(b"definitely not the cached content")
    receipt_path = make_receipt(
        tmp_path, [(0, BIG, wrong, "station-a")]
    )
    receipts = load_receipts(receipt_path)
    result = audit_file(
        LOGICAL, [storage], receipts=receipts, size=size, chunk_size=BIG
    )

    mismatch = next(
        c for c in result.conflicts if c.kind == "receipt-mismatch"
    )
    assert (mismatch.start, mismatch.end) == (0, BIG)
    actual = next(e for e in mismatch.evidence if e["source"].endswith("f1"))
    assert actual["sha256"] == sha256_range(version_bytes("v1", size), 0, BIG)
    assert result.segment_status[0] == STATUS_CONFLICT
    # 未见证段不受牵连
    assert result.segment_status[1] == STATUS_CONSISTENT


def test_receipt_adjudicates_local_version_conflict(tmp_path):
    # 旧整件 v1 与新版分块 v2 在重叠处冲突；回执匹配 v2，应裁决 v2 为正本，
    # 否掉 v1，并把被否版本作为可定位证据保留
    size = 4 * BIG
    truth_v2 = version_bytes("v2", size)
    dir_old = os.path.join(tmp_path, "old-whole")
    dir_new = os.path.join(tmp_path, "new-blocks")
    write_whole_cache(dir_old, "old.bin", version_bytes("v1", size),
                      pattern="v1")
    write_block_cache(
        dir_new, "new.bin", size, BIG, blocks=[0, 1, 2, 3], pattern="v2"
    )
    # 回执只见证块 1：这一处本地冲突应被裁决；块 2 仍是未裁决冲突
    receipt_path = make_receipt(
        tmp_path,
        [(BIG, 2 * BIG, sha256_range(truth_v2, BIG, 2 * BIG), "station-x")],
    )
    receipts = load_receipts(receipt_path)
    result = audit_file(
        LOGICAL, [dir_old, dir_new], receipts=receipts,
        size=size, chunk_size=BIG,
    )

    # 块 1 经回执裁决为已见证，且服务于新版副本
    assert (BIG, 2 * BIG) in result.verified
    check = next(
        c for c in result.receipt_checks
        if (c["start"], c["end"]) == (BIG, 2 * BIG)
    )
    assert check["verdict"] == "match"
    assert check["served_by"].endswith("new.bin")
    rejected_sources = {e["source"] for e in check["rejected_evidence"]}
    assert any(s.endswith("old.bin") for s in rejected_sources)

    # 块 1 的块级矛盾已被裁决移除；块 2、3 的相邻矛盾保留待核
    remaining = _merge((c.start, c.end) for c in result.conflicts)
    assert (BIG, 2 * BIG) not in remaining
    assert (2 * BIG, 4 * BIG) in remaining
    # 块 0 无回执但两版冲突，仍为矛盾
    assert (0, BIG) in remaining


def test_two_stations_reporting_different_content(tmp_path):
    size = BIG
    storage = os.path.join(tmp_path, "cache-a")
    write_block_cache(storage, "f1", size, BIG, blocks=[0], pattern="v1")
    receipt_path = make_receipt(
        tmp_path,
        [
            (0, BIG, sha256_bytes(b"station-a-version"), "station-a"),
            (0, BIG, sha256_bytes(b"station-b-version"), "station-b"),
        ],
    )
    receipts = load_receipts(receipt_path)
    result = audit_file(
        LOGICAL, [storage], receipts=receipts, size=size, chunk_size=BIG
    )

    conflict = next(
        c for c in result.conflicts if c.kind == "receipt-vs-receipt"
    )
    assert {e["source"] for e in conflict.evidence} == {
        "station-a",
        "station-b",
    }
    check = result.receipt_checks[0]
    assert check["verdict"] == "contradictory-receipts"


def test_whole_copy_and_block_copy_cross_check(tmp_path):
    size = 3 * BIG
    truth = version_bytes("v1", size)
    dir_whole = os.path.join(tmp_path, "whole")
    dir_blocks = os.path.join(tmp_path, "blocks")
    write_whole_cache(dir_whole, "w1", truth, pattern="v1")
    write_block_cache(
        dir_blocks, "b1", size, BIG, blocks=[0, 1, 2], pattern="v1"
    )
    result = audit_file(
        LOGICAL, [dir_whole, dir_blocks], size=size, chunk_size=BIG
    )
    assert result.complete is True
    assert {c.kind for c in result.copies} == {"whole", "blocks"}
    assert result.whole_file_digest == sha256_bytes(truth)


def test_truncated_copy_reports_truncation_hole(tmp_path):
    storage = os.path.join(tmp_path, "cache-a")
    path = os.path.join(storage, "f1")
    os.makedirs(storage, exist_ok=True)
    write_sparse(path, 4 * BIG, {0: version_bytes("v1", 2 * BIG)},
                 truncate_to=2 * BIG)
    meta = {
        LOGICAL: {
            "original": LOGICAL,
            "fn": "f1",
            "blocks": [0, 1],
            "time": 0,
            "uid": "uid-v1",
            "blocksize": BIG,
            "size": 4 * BIG,
        }
    }
    with open(os.path.join(storage, "cache"), "w", encoding="utf-8") as handle:
        json.dump(meta, handle)

    result = audit_file(LOGICAL, [storage], size=4 * BIG, chunk_size=BIG)
    assert result.missing == [(2 * BIG, 4 * BIG)]
    hole = result.holes[0]
    assert "truncated" in hole["reasons"]


def test_streaming_memory_is_bounded_and_holes_are_not_read(
    tmp_path, read_tracker
):
    # 60 MiB 表观长度，两份副本各自只实写少量块；块长 256 KiB
    size = 60 * BIG
    chunk = 256 * 1024
    dir_a = os.path.join(tmp_path, "cache-a")
    dir_b = os.path.join(tmp_path, "cache-b")
    write_block_cache(
        dir_a, "f1", size, BIG, blocks=[0, 2, 59], pattern="v1"
    )
    write_block_cache(
        dir_b, "f2", size, 2 * BIG, blocks=[0, 29], pattern="v1"
    )

    import gc

    gc.collect()
    before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    result = audit_file(LOGICAL, [dir_a, dir_b], size=size, chunk_size=chunk)
    after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss

    # 单次读取绝不超过块长：额外缓冲内存有硬上界
    assert read_tracker.max_pread <= chunk
    # 总读量远小于表观全长（洞不读），更不可能复制整套缓存
    extent_bytes = 3 * BIG + 2 * (2 * BIG)
    assert read_tracker.total_read <= extent_bytes
    assert read_tracker.total_read < size
    # 峰值常驻内存增长低于 48 MiB 红线
    assert after - before < 48 * 1024 * 1024
    # 缺证范围精确：副本并集为 [0,3MiB) 与 [58MiB,60MiB)，
    # 中间 [3MiB,58MiB) 在所有副本里都是洞，必须如实报出
    assert result.missing == [(3 * BIG, 58 * BIG)]
    covered = result.coverage()
    assert covered == [(0, 3 * BIG), (58 * BIG, 60 * BIG)]
    covered_union = sum(end - start for start, end in covered)
    assert covered_union <= extent_bytes


def test_audit_report_is_json_serializable(tmp_path):
    size = 2 * BIG
    storage = os.path.join(tmp_path, "cache-a")
    write_block_cache(
        storage, "f1", size, BIG, blocks=[0], pattern="v1"
    )
    result = audit_file(LOGICAL, [storage], size=size, chunk_size=BIG)
    payload = result.to_dict()
    text = json.dumps(payload, ensure_ascii=False)
    assert json.loads(text)["size"] == size


def test_missing_path_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        audit_file(LOGICAL, [str(tmp_path)], size=BIG)
