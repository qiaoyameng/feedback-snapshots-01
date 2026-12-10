"""Tests for archive_collector, modelling the combined-TOC archive site.

Scenario: an archive site glues the TOCs of volumes 甲 and 乙 into one
HTML page.  Both volumes are currently at page 2; their TOC rows point
at the same address, which only publishes 甲's page 3.  乙's "下一册"
entry is a footnote that html5lib foster-parents out of the table.
"""

import pytest

from archive_collector import (
    ArchiveCollector,
    DictFetcher,
    parse_toc,
)

ROOT_A = "http://archive.example/root-a/"
ROOT_C = "http://archive.example/root-c/"

JIA_PAGE3_URL = ROOT_A + "page3.html"
YI_NEXT_URL = ROOT_A + "yi-next.html"
BING_PAGE3_URL = ROOT_C + "page3.html"

COMBINED_TOC = """
<html><body>
<table>
  <tr><th>册</th><th>当前页</th><th>续页</th></tr>
  <tr><td>甲</td><td>2</td><td><a href="page3.html">下一页</a></td></tr>
  <tr><td>乙</td><td>2</td><td><a href="page3.html">下一页</a></td></tr>
  <a href="yi-next.html" data-volume="乙">乙 下一册</a>
</table>
</body></html>
"""

JIA_PAGE3 = """
<html><body>
<article data-volume="甲" data-page="3">甲 第3页 正文</article>
</body></html>
"""

BING_TOC = """
<html><body>
<table>
  <tr><td>丙</td><td>2</td><td><a href="page3.html">下一页</a></td></tr>
</table>
</body></html>
"""

BING_PAGE3 = """
<html><body>
<article data-volume="丙" data-page="3">丙 第3页 正文</article>
</body></html>
"""

DUPLICATE_TOC = """
<html><body>
<table>
  <tr><td>甲</td><td>2</td><td><a href="page3.html">下一页</a></td></tr>
  <tr><td>甲</td><td>2</td><td><a href="page3.html">下一页</a></td></tr>
</table>
</body></html>
"""


def make_collector():
    fetcher = DictFetcher({JIA_PAGE3_URL: JIA_PAGE3, BING_PAGE3_URL: BING_PAGE3})
    return ArchiveCollector(fetcher), fetcher


def test_footnote_foster_parented_outside_table():
    toc = parse_toc(COMBINED_TOC, ROOT_A)

    rows = [e for e in toc.entries if e.in_table]
    footnotes = [e for e in toc.entries if not e.in_table]

    assert {(e.volume, e.expected_page) for e in rows} == {("甲", 3), ("乙", 3)}
    assert all("table" in e.position for e in rows)

    assert len(footnotes) == 1
    footnote = footnotes[0]
    assert footnote.volume == "乙"
    assert footnote.label == "乙 下一册"
    assert footnote.url == YI_NEXT_URL
    # Foster-parented: the footnote sits outside the table in the tree,
    # and its recorded position still traces exactly where it landed.
    assert "table" not in footnote.position
    assert footnote.position == "/html[1]/body[1]/a[1]"


def test_shared_body_fetched_once_for_both_volumes():
    collector, fetcher = make_collector()
    report = collector.collect(COMBINED_TOC, ROOT_A)

    assert fetcher.requests.count(JIA_PAGE3_URL) == 1
    assert collector.fetch_count(JIA_PAGE3_URL) == 1
    assert report.requested.count(JIA_PAGE3_URL) == 1


def test_coverage_tracked_per_volume():
    collector, _ = make_collector()
    collector.collect(COMBINED_TOC, ROOT_A)

    assert collector.coverage("甲") == [1, 2, 3]
    assert collector.coverage("乙") == [1, 2]
    assert collector.is_covered("甲", 3)
    assert not collector.is_covered("乙", 3)


def test_records_confirm_jia_and_keep_yi_pending():
    collector, _ = make_collector()
    collector.collect(COMBINED_TOC, ROOT_A)

    confirmed = collector.confirmations(volume="甲")
    assert [(c.page, c.url) for c in confirmed] == [(3, JIA_PAGE3_URL)]
    assert confirmed[0].in_table

    pending = collector.pending(volume="乙")
    assert {p.expected_page for p in pending} == {3}
    assert {p.reason for p in pending} == {"not-published", "fetch-failed"}
    # The footnote-sourced pointer stays traceable in the pending record.
    footnote_pending = [p for p in pending if not p.in_table]
    assert len(footnote_pending) == 1
    assert footnote_pending[0].url == YI_NEXT_URL
    assert footnote_pending[0].position == "/html[1]/body[1]/a[1]"


def test_unambiguous_single_volume_toc_submittable():
    collector, _ = make_collector()
    collector.collect(COMBINED_TOC, ROOT_A)

    submission = collector.submit_toc("甲")
    assert submission.volume == "甲"
    assert submission.coverage == (1, 2, 3)
    assert all(e.in_table for e in submission.entries)

    # 乙's continuation pointer is a foster-parented footnote, so its
    # TOC is not an unambiguous single-volume TOC.
    assert not collector.submittable("乙")
    with pytest.raises(ValueError):
        collector.submit_toc("乙")


def test_same_relative_address_from_other_root_fetched_independently():
    collector, fetcher = make_collector()
    collector.collect(COMBINED_TOC, ROOT_A)

    # 甲's receipt covers only 甲; 丙 has no coverage from it.
    assert collector.receipt(JIA_PAGE3_URL).published == frozenset({("甲", 3)})
    assert collector.coverage("丙") == []

    collector.collect(BING_TOC, ROOT_C)

    # The same relative address from another root resolves to a new
    # absolute URL and is fetched on its own.
    assert collector.fetch_count(BING_PAGE3_URL) == 1
    assert collector.fetch_count(JIA_PAGE3_URL) == 1
    assert collector.receipt(BING_PAGE3_URL).published == frozenset({("丙", 3)})
    assert collector.coverage("丙") == [1, 2, 3]
    assert collector.coverage("甲") == [1, 2, 3]


def test_duplicate_enqueue_same_round_single_request():
    collector, fetcher = make_collector()
    report = collector.collect(DUPLICATE_TOC, ROOT_A)

    assert fetcher.requests.count(JIA_PAGE3_URL) == 1
    assert report.requested == (JIA_PAGE3_URL,)
    assert collector.coverage("甲") == [1, 2, 3]


def test_successful_receipt_reused_across_rounds():
    collector, fetcher = make_collector()
    collector.collect(COMBINED_TOC, ROOT_A)
    collector.collect(COMBINED_TOC, ROOT_A)

    assert fetcher.requests.count(JIA_PAGE3_URL) == 1
    # A failed fetch is not cached and may be retried in a later round,
    # but still at most once per round.
    assert fetcher.requests.count(YI_NEXT_URL) == 2
