import json
import os
import shutil
import subprocess
import sys

from fsspec.caching import MMapCache
from offline_archive.archive import MANIFEST_NAME, OfflineArchiveReader
from offline_archive.audit import audit_file, sparse_supported

from .conftest import sha256_bytes, version_bytes, write_block_cache

LOGICAL = "data/part.bin"
BIG = 1024 * 1024


def _real_mmap_cache(storage, fn, truth, blocksize, fetch_blocks):
    """用 fsspec 真实 MMapCache 产出稀疏分块缓存（fetcher 由内存提供）。"""

    os.makedirs(storage, exist_ok=True)
    location = os.path.join(storage, fn)
    size = len(truth)

    def fetcher(start, end):
        return truth[start:end]

    cache = MMapCache(
        blocksize=blocksize,
        fetcher=fetcher,
        size=size,
        location=location,
        blocks=set(),
    )
    for block_number in fetch_blocks:
        start = block_number * blocksize
        # 单字节读取只会取该块（MMapCache 按 start_block..end_block 归并）
        data = cache._fetch(start, min(start + 1, size))
        assert data == truth[start:start + 1]
    fetched = set(cache.blocks)
    cache.close()

    detail = {
        "original": LOGICAL,
        "fn": fn,
        "blocks": sorted(fetched),
        "time": 0,
        "uid": "uid-real",
        "blocksize": blocksize,
        "size": size,
    }
    with open(os.path.join(storage, "cache"), "w", encoding="utf-8") as handle:
        json.dump({LOGICAL: detail}, handle)
    return location


def test_real_mmapcache_roundtrip(tmp_path):
    truth = version_bytes("real", 6 * BIG)
    storage = os.path.join(tmp_path, "blockcache")
    _real_mmap_cache(
        storage, "mmap.bin", truth, blocksize=BIG, fetch_blocks=[1, 2]
    )

    result = audit_file(LOGICAL, [storage], size=6 * BIG, chunk_size=BIG)
    assert result.safe == [(BIG, 3 * BIG)]
    assert result.missing == [(0, BIG), (3 * BIG, 6 * BIG)]
    assert result.copies[0].kind == "blocks"
    assert result.copies[0].blocksize == BIG

    out_dir = os.path.join(tmp_path, "sealed")
    from offline_archive.archive import materialize_archive

    outcome = materialize_archive(result, out_dir, chunk_size=BIG)
    assert outcome.complete is False
    with OfflineArchiveReader(out_dir) as reader:
        assert reader.read(BIG, 3 * BIG) == truth[BIG:3 * BIG]


def test_real_mmapcache_different_blocksizes_cross_verify(tmp_path):
    # 两个真实 MMapCache，块宽不同、同版本，重叠段哈希必须一致
    truth = version_bytes("cross", 6 * BIG)
    dir_a = os.path.join(tmp_path, "cache-a")
    dir_b = os.path.join(tmp_path, "cache-b")
    _real_mmap_cache(
        dir_a, "a.bin", truth, BIG, fetch_blocks=[0, 1, 2, 3, 4, 5]
    )
    _real_mmap_cache(
        dir_b, "b.bin", truth, 2 * BIG, fetch_blocks=[0, 1, 2]
    )
    result = audit_file(LOGICAL, [dir_a, dir_b], size=6 * BIG, chunk_size=BIG)
    assert result.complete is True
    assert result.conflicts == []
    assert result.whole_file_digest == sha256_bytes(truth)


def test_real_simplecache_hashed_name_fallback(tmp_path):
    # simplecache 风格：无 cache 元数据，靠 fsspec 哈希名定位整件
    from fsspec.implementations.cache_mapper import create_cache_mapper

    truth = version_bytes("simple", 2 * BIG)
    storage = os.path.join(tmp_path, "simplecache")
    os.makedirs(storage, exist_ok=True)
    hashed = create_cache_mapper(False)(LOGICAL)
    with open(os.path.join(storage, hashed), "wb") as handle:
        handle.write(truth)
    assert not os.path.exists(os.path.join(storage, "cache"))

    result = audit_file(LOGICAL, [storage], size=2 * BIG, chunk_size=BIG)
    assert result.complete is True
    assert result.whole_file_digest == sha256_bytes(truth)


def test_sparse_hole_preserved_or_explicitly_degraded(tmp_path):
    # 在保留稀疏的文件系统上必须识别洞；否则必须显式标注降级而非误判
    truth = version_bytes("hole", 4 * BIG)
    storage = os.path.join(tmp_path, "blockcache")
    _real_mmap_cache(
        storage, "mmap.bin", truth, BIG, fetch_blocks=[0, 3]
    )
    result = audit_file(LOGICAL, [storage], size=4 * BIG, chunk_size=BIG)
    capable = sparse_supported(storage)
    assert result.copies[0].sparse_detection is capable
    if capable:
        assert result.missing == [(BIG, 3 * BIG)]
    else:
        # 降级路径：不支持稀疏时不能伪造 verified，状态需显式可见
        assert result.copies[0].sparse_detection is False


def test_cli_audit_archive_verify(tmp_path):
    size = 4 * BIG
    truth = version_bytes("v1", size)
    storage = os.path.join(tmp_path, "cache-a")
    write_block_cache(
        storage, "f1", size, BIG, blocks=[0, 1, 2, 3], pattern="v1"
    )
    report_path = os.path.join(tmp_path, "report.json")
    out_dir = os.path.join(tmp_path, "sealed")
    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))

    audit_cmd = [
        sys.executable, "-m", "offline_archive", "audit",
        "--cache", storage, "--path", LOGICAL,
        "--size", str(size), "--chunk", str(BIG),
        "--json", report_path,
    ]
    subprocess.run(audit_cmd, cwd=repo_root, check=True, capture_output=True)
    with open(report_path, encoding="utf-8") as handle:
        report = json.load(handle)
    assert report["complete"] is True

    archive_cmd = [
        sys.executable, "-m", "offline_archive", "archive",
        "--cache", storage, "--path", LOGICAL,
        "--size", str(size), "--chunk", str(BIG),
        "--out-dir", out_dir,
    ]
    subprocess.run(archive_cmd, cwd=repo_root, check=True, capture_output=True)
    assert os.path.exists(os.path.join(out_dir, MANIFEST_NAME))

    # 真正移走旧缓存后再 verify
    shutil.move(storage, os.path.join(tmp_path, "moved-cache"))
    verify_cmd = [
        sys.executable, "-m", "offline_archive", "verify",
        "--archive-dir", out_dir,
    ]
    completed = subprocess.run(
        verify_cmd, cwd=repo_root, check=True, capture_output=True, text=True
    )
    verified = json.loads(completed.stdout)
    assert verified["complete"] is True
    assert verified["whole_file_digest"] == sha256_bytes(truth)
    assert verified["hole_ranges"] == []
