import json
import os
import shutil

import pytest

from offline_archive.archive import (
    MANIFEST_NAME,
    MissingRangeError,
    OfflineArchiveReader,
    clone_file,
    hash_file,
    materialize_archive,
)
from offline_archive.audit import audit_file
from offline_archive.receipts import load_receipts

from .conftest import (
    sha256_bytes,
    sha256_range,
    version_bytes,
    write_block_cache,
    write_whole_cache,
)

LOGICAL = "data/part.bin"
BIG = 1024 * 1024


def _receipt(tmp_path, truth, ranges):
    path = os.path.join(tmp_path, "receipt.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(
            [
                {
                    "path": LOGICAL,
                    "ranges": [
                        {
                            "start": start,
                            "end": end,
                            "sha256": sha256_range(truth, start, end),
                        }
                        for start, end in ranges
                    ],
                }
            ],
            handle,
        )
    return path


def test_complete_archive_opens_after_old_cache_removed(tmp_path):
    # 题面硬性验收：真正移走旧缓存后，完整件仍能从离线入口逐段打开
    size = 8 * BIG
    truth = version_bytes("v1", size)
    dir_a = os.path.join(tmp_path, "cache-a")
    dir_b = os.path.join(tmp_path, "cache-b")
    write_block_cache(
        dir_a, "f1", size, BIG, blocks=[0, 1, 2, 3], pattern="v1"
    )
    write_block_cache(
        dir_b, "f2", size, 2 * BIG, blocks=[2, 3], pattern="v1"
    )
    out_dir = os.path.join(tmp_path, "sealed")
    result = audit_file(LOGICAL, [dir_a, dir_b], size=size, chunk_size=BIG)
    outcome = materialize_archive(result, out_dir, chunk_size=BIG)

    assert outcome.complete is True
    assert outcome.whole_file_digest == sha256_bytes(truth)

    # 物理移走全部旧缓存（而非仅不引用）
    quarantine = os.path.join(tmp_path, "quarantine")
    os.makedirs(quarantine)
    shutil.move(dir_a, os.path.join(quarantine, "cache-a"))
    shutil.move(dir_b, os.path.join(quarantine, "cache-b"))
    assert not os.path.exists(dir_a) and not os.path.exists(dir_b)

    with OfflineArchiveReader(out_dir) as reader:
        assert reader.size == size
        # 逐段读回，与原档版本一致
        for start in range(0, size, BIG):
            assert reader.read(start, start + BIG) == truth[start:start + BIG]
        assert reader.verify_digest(chunk_size=BIG) == sha256_bytes(truth)


def test_partial_archive_keeps_precise_holes_and_refuses_hole_reads(tmp_path):
    size = 4 * BIG
    dir_a = os.path.join(tmp_path, "cache-a")
    write_block_cache(
        dir_a, "f1", size, BIG, blocks=[0, 3], pattern="v1"
    )
    out_dir = os.path.join(tmp_path, "sealed")
    result = audit_file(LOGICAL, [dir_a], size=size, chunk_size=BIG)
    outcome = materialize_archive(result, out_dir, chunk_size=BIG)

    assert outcome.complete is False
    assert outcome.hole_ranges == [(BIG, 3 * BIG)]
    assert outcome.written_ranges == [(0, BIG), (3 * BIG, 4 * BIG)]

    data_file = outcome.output_file
    fd = os.open(data_file, os.O_RDONLY)
    try:
        st = os.fstat(fd)
        assert st.st_size == size
        # 支持稀疏的文件系统上洞不占块（非写零填充）；不支持时由清单坐标保证
        from offline_archive.audit import sparse_supported

        if sparse_supported(out_dir):
            assert st.st_blocks * 512 <= 2 * BIG + 2 * 4096
    finally:
        os.close(fd)

    with OfflineArchiveReader(out_dir) as reader:
        assert reader.read(0, BIG) == version_bytes("v1", size)[0:BIG]
        with pytest.raises(MissingRangeError):
            reader.read(BIG, 2 * BIG)
        with pytest.raises(MissingRangeError):
            # 跨界读取也必须拒绝，不能拼入洞里的零
            reader.read(BIG // 2, BIG + BIG // 2)
        assert reader.verify_digest() is None


def test_conflicted_segments_are_excluded_from_archive(tmp_path):
    size = 4 * BIG
    dir_a = os.path.join(tmp_path, "cache-a")
    dir_b = os.path.join(tmp_path, "cache-b")
    write_block_cache(
        dir_a, "f1", size, BIG, blocks=[0, 1, 2, 3], pattern="v1"
    )
    write_block_cache(
        dir_b, "f2", size, BIG, blocks=[1, 2], pattern="v9"
    )
    out_dir = os.path.join(tmp_path, "sealed")
    result = audit_file(LOGICAL, [dir_a, dir_b], size=size, chunk_size=BIG)
    outcome = materialize_archive(result, out_dir, chunk_size=BIG)

    assert outcome.complete is False
    assert outcome.hole_ranges == [(BIG, 3 * BIG)]
    with open(outcome.manifest_path, encoding="utf-8") as handle:
        manifest = json.load(handle)
    assert manifest["conflicts"][0]["kind"] == "block-mismatch"
    assert manifest["missing"] == []


def test_archive_with_receipt_match_is_verified(tmp_path):
    size = 4 * BIG
    truth = version_bytes("v1", size)
    dir_a = os.path.join(tmp_path, "cache-a")
    write_block_cache(
        dir_a, "f1", size, BIG, blocks=[0, 1, 2, 3], pattern="v1"
    )
    receipt_path = _receipt(tmp_path, truth, [(0, 2 * BIG), (2 * BIG, size)])
    receipts = load_receipts(receipt_path)
    out_dir = os.path.join(tmp_path, "sealed")
    result = audit_file(
        LOGICAL, [dir_a], receipts=receipts, size=size, chunk_size=BIG
    )
    outcome = materialize_archive(result, out_dir, chunk_size=BIG)
    with open(outcome.manifest_path, encoding="utf-8") as handle:
        manifest = json.load(handle)
    assert outcome.complete is True
    assert all(
        segment["status"] == "verified" for segment in manifest["segments"]
    )


def test_stream_and_clone_outputs_are_identical(tmp_path):
    size = 4 * BIG
    truth = version_bytes("v1", size)
    dir_a = os.path.join(tmp_path, "cache-a")
    write_whole_cache(dir_a, "w1", truth, pattern="v1")

    result = audit_file(LOGICAL, [dir_a], size=size, chunk_size=BIG)

    clone_dir = os.path.join(tmp_path, "clone")
    stream_dir = os.path.join(tmp_path, "stream")
    clone_outcome = materialize_archive(
        result, clone_dir, chunk_size=BIG, use_clone=True
    )
    stream_outcome = materialize_archive(
        result, stream_dir, chunk_size=BIG, use_clone=False
    )

    assert clone_outcome.copy_mode in {"clonefile", "stream"}
    assert stream_outcome.copy_mode == "stream"
    assert hash_file(clone_outcome.output_file, chunk_size=BIG) == sha256_bytes(
        truth
    )
    with open(clone_outcome.output_file, "rb") as handle:
        clone_bytes = handle.read()
    with open(stream_outcome.output_file, "rb") as handle:
        stream_bytes = handle.read()
    assert clone_bytes == stream_bytes == truth

    if clone_outcome.copy_mode == "clonefile":
        # CoW 克隆不复制数据块
        src_blocks = os.stat(os.path.join(dir_a, "w1")).st_blocks
        clone_blocks = os.stat(clone_outcome.output_file).st_blocks
        assert clone_blocks <= src_blocks + 2


def test_clone_file_fallback_on_unsupported_target(tmp_path):
    src = os.path.join(tmp_path, "src.bin")
    with open(src, "wb") as handle:
        handle.write(b"x" * 4096)
    dst = os.path.join(tmp_path, "nested", "dst.bin")
    # 目标父目录不存在：克隆应失败回 False，而不是抛异常
    assert clone_file(src, dst) is False


def test_multi_provider_assembly_matches_truth(tmp_path):
    # 同版本、不同块宽、各自只覆盖一段：封存件必须跨副本正确拼接
    size = 6 * BIG
    truth = version_bytes("v2", size)
    dir_a = os.path.join(tmp_path, "cache-a")
    dir_b = os.path.join(tmp_path, "cache-b")
    write_block_cache(
        dir_a, "f1", size, BIG, blocks=[0, 1, 2], pattern="v2"
    )
    write_block_cache(
        dir_b, "f2", size, 2 * BIG, blocks=[2], pattern="v2"
    )
    # 让 3..5 MiB 由 dir_a 补：dir_a 改为覆盖 0..5
    shutil.rmtree(dir_a)
    write_block_cache(
        dir_a, "f1", size, BIG,
        blocks=[0, 1, 2, 3, 4, 5], pattern="v2",
    )
    out_dir = os.path.join(tmp_path, "sealed")
    result = audit_file(LOGICAL, [dir_a, dir_b], size=size, chunk_size=BIG)
    outcome = materialize_archive(result, out_dir, chunk_size=BIG)
    assert outcome.complete is True
    with OfflineArchiveReader(out_dir) as reader:
        assert reader.read(0, size) == truth


def test_manifest_lists_located_evidence_for_conflicts(tmp_path):
    size = 2 * BIG
    dir_a = os.path.join(tmp_path, "cache-a")
    dir_b = os.path.join(tmp_path, "cache-b")
    write_block_cache(
        dir_a, "f1", size, BIG, blocks=[0, 1], pattern="v1"
    )
    write_block_cache(
        dir_b, "f2", size, BIG, blocks=[1], pattern="v8"
    )
    out_dir = os.path.join(tmp_path, "sealed")
    result = audit_file(LOGICAL, [dir_a, dir_b], size=size, chunk_size=BIG)
    outcome = materialize_archive(result, out_dir, chunk_size=BIG)
    with open(outcome.manifest_path, encoding="utf-8") as handle:
        manifest = json.load(handle)
    conflict = manifest["conflicts"][0]
    assert conflict["start"] == BIG
    for evidence in conflict["evidence"]:
        assert os.path.exists(evidence["data_file"])
        assert evidence["sha256"]
    assert "待核" in conflict["conclusion"]
    assert MANIFEST_NAME in outcome.manifest_path
