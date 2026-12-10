"""端到端场景测试：合作站「当前库存」双模式库存归集。

这些测试把题目陈述的每条可核对行为固化为断言，使用 ``fixtures/site``
中的静态站点与内存计数获取器，不依赖网络。

运行（仓库根目录）::

    python3 -m pytest task_tests/test_inventory_scenario.py -q
"""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import inventory  # noqa: E402

SITE = ROOT / "fixtures" / "site"
ORIGIN = "https://coop-inventory.example"


class CountingFetcher:
    """按 URL 提供夹具页面并记录实际调用（模拟同站 HTTP 获取层）。"""

    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def fetch(self, url):
        self.calls.append(url)
        key = url
        if key not in self.pages:
            key = inventory._normalize_page_key(url)
        if key not in self.pages:
            key = Path(inventory._normalize_page_key(url)).name
        return self.pages[key]


@pytest.fixture(scope="module")
def pages():
    result = {}
    for html_file in sorted(SITE.glob("*.html")):
        result["/%s" % html_file.name] = html_file.read_text(encoding="utf-8")
        result[html_file.name] = result["/%s" % html_file.name]
    result[ORIGIN + "/index.html"] = result["/index.html"]
    result[ORIGIN + "/B.html"] = result["/B.html"]
    result[ORIGIN + "/C.html"] = result["/C.html"]
    result[ORIGIN + "/D.html"] = result["/D.html"]
    result[ORIGIN + "/E.html"] = result["/E.html"]
    return result


def _run(mode, pages):
    fetcher = CountingFetcher(pages)
    result = inventory.run_job(
        mode, ORIGIN + "/index.html", fetcher=fetcher, product_id="s1"
    )
    return result, fetcher


def test_script_mode_yields_seven_and_version_one(pages):
    result, fetcher = _run(inventory.SCRIPT, pages)
    assert result["count"] == 7
    assert result["version"] == 1
    assert result["detail_url"] == ORIGIN + "/B.html"
    assert result["column_selection"] == "regular"
    assert "noscript" not in result["column_path"]
    assert fetcher.calls == [ORIGIN + "/index.html", ORIGIN + "/B.html"]


def test_noscript_mode_yields_nine_and_version_two(pages):
    result, fetcher = _run(inventory.NOSCRIPT, pages)
    assert result["count"] == 9
    assert result["version"] == 2
    assert result["detail_url"] == ORIGIN + "/C.html"
    assert result["column_selection"] == "noscript-fallback"
    assert "noscript" in result["column_path"]
    assert fetcher.calls == [ORIGIN + "/index.html", ORIGIN + "/C.html"]


def test_receipt_exposes_nodes_requests_and_versions(pages):
    result, _ = _run(inventory.SCRIPT, pages)
    receipt = result["receipt"]
    assert receipt["kind"] == "inventory-receipt"
    assert receipt["receipt_id"]
    assert {request["role"] for request in receipt["requests"]} == {"home", "detail"}
    assert receipt["versions"] == {"s1": 1}
    node = receipt["column"]["node"]
    assert node["tag"] == "section"
    assert node["attrs"]["data-column"] == "regular"
    assert node["tree"]["tag"] == "section"
    detail = receipt["pages"][1]
    assert detail["products"]["s1"]["version"] == 1
    assert detail["products"]["s1"]["version_path"].endswith("td")


def test_b_noscript_back_home_edge_is_rawtext_in_script_mode(pages):
    result, _ = _run(inventory.SCRIPT, pages)
    structure = result["receipt"]["pages"][1]["structure"]
    blocks = structure["noscript_blocks"]
    assert len(blocks) == 1
    assert blocks[0]["mode_effect"] == "rawtext"
    assert blocks[0]["raw_markup_contains_href"] is True
    assert blocks[0]["in_tree_link_count"] == 0
    assert not any(edge["url"].endswith("/index.html") for edge in structure["all_edges"])

    b_html = pages["/B.html"]
    ns_doc, _ = inventory.parse_html(b_html, inventory.NOSCRIPT)
    ns_structure = inventory.inspect_page_structure(ns_doc, inventory.NOSCRIPT, base_url=ORIGIN + "/B.html")
    ns_block = ns_structure["noscript_blocks"][0]
    assert ns_block["mode_effect"] == "parsed-subtree"
    assert ns_block["in_tree_link_count"] == 1
    assert any(edge["url"] == ORIGIN + "/index.html" for edge in ns_block["in_tree_links"])


def test_c_tail_hint_is_fostered_outside_table_with_d_edge(pages):
    result, _ = _run(inventory.NOSCRIPT, pages)
    tails = result["receipt"]["pages"][1]["structure"]["tail_hints"]
    primary = next(hint for hint in tails if hint.get("primary"))
    assert primary["inside_table"] is False
    assert primary["moved_outside_table"] is True
    assert primary["path"].startswith("html/body/main/p[")
    assert any(link["url"] == ORIGIN + "/D.html" for link in primary["links"])


def test_alternating_jobs_with_cached_home_keep_mode_results(pages):
    sequence, jobs, _ = inventory.run_alternating_sequence(site_root=SITE)
    assert [(job["mode"], job["count"], job["version"]) for job in jobs] == [
        ("script", 7, 1),
        ("noscript", 9, 2),
        ("script", 7, 1),
        ("noscript", 9, 2),
    ]
    assert sequence["duplicate_backend_calls"] == 0
    assert sorted(sequence["unique_backend_urls"]) == sorted(
        [ORIGIN + "/" + name for name in ("index.html", "B.html", "C.html", "D.html")]
    )
    for item in sequence["jobs"]:
        assert len(item["request_urls"]) == 2


def test_two_complete_intakes_are_independent(pages, tmp_path):
    script_intake = {
        "mode": "script",
        "home_url": ORIGIN + "/index.html",
        "pages": {ORIGIN + "/index.html": pages["/index.html"], ORIGIN + "/B.html": pages["/B.html"]},
        "output_dir": str(tmp_path / "a"),
    }
    noscript_intake = {
        "mode": "noscript",
        "home_url": ORIGIN + "/index.html",
        "pages": {ORIGIN + "/index.html": pages["/index.html"], ORIGIN + "/C.html": pages["/C.html"]},
        "output_dir": str(tmp_path / "b"),
    }
    first = inventory.process_intake(script_intake)
    second = inventory.process_intake(noscript_intake)
    assert first["receipt_id"] != second["receipt_id"]
    assert (first["count"], first["version"]) == (7, 1)
    assert (second["count"], second["version"]) == (9, 2)
    assert (tmp_path / "a" / "script-inventory.json").is_file()
    assert (tmp_path / "b" / "noscript-inventory.json").is_file()


def test_other_page_mode_edges_and_settlement_dedup(pages):
    sequence, _, _ = inventory.run_alternating_sequence(site_root=SITE)
    other = sequence["other_page"]
    assert [url.rsplit("/", 1)[-1] for url in other["script_evaluation"]["home_edges"]] == ["index.html"]
    assert [url.rsplit("/", 1)[-1] for url in other["noscript_evaluation"]["fascicle_edges"]] == ["E.html"]
    assert other["backend_fetch_count"] == 1
    settlements = {item["column_key"]: item for item in sequence["settlements"]}
    noscript_settlement = settlements["当前库存@noscript"]
    assert noscript_settlement["settled_url"] == ORIGIN + "/C.html"
    assert noscript_settlement["settled"] is True
    rejected = {item["url"] for item in noscript_settlement["rejected_evaluations"]}
    assert ORIGIN + "/D.html" in rejected
    assert sequence["duplicate_backend_calls"] <= sequence["standalone_baseline"]["duplicate_calls"]


def test_demo_artifacts_are_written_and_self_describing(tmp_path):
    summary, sequence, jobs = inventory.run_demo(output_dir=tmp_path, site_root=SITE)
    out = Path(summary["output_dir"])
    for name in (
        "script_inventory.json",
        "noscript_inventory.json",
        "receipt-script.json",
        "receipt-noscript.json",
        "sequence_report.json",
        "inventory.json",
        "inventory_report.html",
    ):
        assert (out / name).is_file()
    script_receipt = json.loads((out / "receipt-script.json").read_text(encoding="utf-8"))
    assert script_receipt["request_count"] == 2
    report = (out / "inventory_report.html").read_text(encoding="utf-8")
    assert "当前库存" in report
    assert "coop-inventory.example/B.html" in report
    assert "coop-inventory.example/C.html" in report


def test_compatibility_shims_export_same_api():
    import solution
    import catalog

    assert solution.run_job is inventory.run_job
    assert catalog.run_job is inventory.run_job
    assert solution.SCRIPT == inventory.SCRIPT
