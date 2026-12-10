"""Contract tests for the offline fascicle collector.

Run with the standard library (pytest is not part of the local baseline):

    .venv/bin/python -m unittest discover -s tests -v
"""

from __future__ import absolute_import, division, unicode_literals

import json
import os
import shutil
import tempfile
import unittest

from fascicle_collect import (
    Collector,
    PENDING_FETCH,
    PENDING_VERIFICATION,
    CONFIRMED,
    classify_response,
    parse_part,
    scan_page,
)
from fascicle_collect.model import (
    HTTP_ERROR,
    PART,
    PLACEHOLDER,
    UNRECOGNIZED,
)
from fascicle_collect.scenario import (
    A_CONTINUATION_BODY,
    A_HOME_BODY,
    B_EMPTY_PART_BODY,
    B_HOME_BODY,
    B_PLACEHOLDER_BODY,
    C_HOME_BODY,
    C_MISCOVERED_BODY,
    REGISTRY,
    build_transport,
)


class PageScanTests(unittest.TestCase):
    def test_table_anchor_warning_still_yields_real_link(self):
        scan = scan_page(A_HOME_BODY)
        self.assertIn("unexpected-start-tag-implies-table-voodoo",
                      scan.warning_codes)
        registered = [(link.book, link.href) for link in scan.registered_links]
        self.assertIn(("A", "/a/2"), registered)
        unregistered = [(link.book, link.href) for link in scan.unregistered_links]
        self.assertIn((None, "/b/2"), unregistered)

    def test_warning_is_not_a_collection_failure(self):
        scan = scan_page(A_HOME_BODY)
        self.assertTrue(scan.warnings)
        self.assertEqual([link.href for link in scan.registered_links], ["/a/2"])

    def test_b_home_has_no_warning(self):
        scan = scan_page(B_HOME_BODY)
        self.assertEqual(scan.warnings, [])
        self.assertEqual([(link.book, link.href) for link in scan.registered_links],
                         [("B", "/b/2")])


class ResponseClassificationTests(unittest.TestCase):
    def test_http_200_placeholder_is_not_a_part(self):
        result = classify_response(200, B_PLACEHOLDER_BODY)
        self.assertEqual(result.kind, PLACEHOLDER)
        self.assertEqual(result.declared_books, ())
        self.assertEqual(result.parsed.title, "制单中")

    def test_empty_total_zero_is_a_valid_part(self):
        result = classify_response(200, B_EMPTY_PART_BODY)
        self.assertEqual(result.kind, PART)
        self.assertEqual(result.declared_books, ("B",))
        part = result.parsed.parts[0]
        self.assertEqual(part.total, 0)
        self.assertEqual(part.item_count, 0)

    def test_signature_validation_accepts_two_signed_items(self):
        parsed = parse_part(A_CONTINUATION_BODY)
        part = parsed.parts[0]
        self.assertEqual(part.book, "A")
        self.assertEqual(part.page, 2)
        self.assertEqual(part.total, 2)
        self.assertEqual(part.item_count, 2)
        self.assertTrue(all(item.signature_valid for item in part.items))
        self.assertTrue(part.manifest_signature_valid)

    def test_unsigned_nonempty_items_are_rejected(self):
        body = A_CONTINUATION_BODY.replace(
            'data-signature="06da10efc99c6832d197441040ef0c0cb29d6abd6ffbb0edbcdb28d7f7344607"',
            "",
        )
        part = parse_part(body).parts[0]
        self.assertFalse(part.items[0].signature_valid)

    def test_non_200_is_error_regardless_of_body(self):
        result = classify_response(503, B_EMPTY_PART_BODY)
        self.assertEqual(result.kind, HTTP_ERROR)

    def test_unrecognized_body_is_not_a_part(self):
        result = classify_response(200, "<!doctype html><p>no section</p>")
        self.assertEqual(result.kind, UNRECOGNIZED)


class CollectorStateTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.state_path = os.path.join(self.tmpdir, "state.json")

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    def _collector(self):
        return Collector(REGISTRY, build_transport())

    def test_unregistered_link_is_not_used_for_a(self):
        collector = self._collector()
        collector.collect_initial()
        a_candidates = [c["href"] for c in collector.candidates_for("A")]
        self.assertEqual(a_candidates, ["/a/2"])
        self.assertNotIn("/b/2", a_candidates)

    def test_bad_signature_on_nonempty_part_is_retryable(self):
        from fascicle_collect.transport import ReplayTransport, make_response
        from fascicle_collect.scenario import A_HOME_BODY

        bad_a = A_CONTINUATION_BODY.replace(
            "06da10efc99c6832d197441040ef0c0cb29d6abd6ffbb0edbcdb28d7f7344607",
            "0" * 64,
        )
        transport = ReplayTransport({
            "/a/": [make_response("home-a-1", 200, A_HOME_BODY)],
            "/b/": [make_response("home-b-1", 200, B_HOME_BODY)],
            "/c/": [make_response("home-c-1", 200, C_HOME_BODY)],
            "/a/2": [make_response("a-bad", 200, bad_a)],
            "/b/2": [make_response("b-cont-1", 200, B_PLACEHOLDER_BODY),
                     make_response("b-cont-2", 200, B_EMPTY_PART_BODY)],
            "/c/2": [make_response("c-cont-1", 200, C_MISCOVERED_BODY)],
        })
        collector = Collector(REGISTRY, transport)
        collector.collect_initial()
        self.assertEqual(collector.state_of("A"), PENDING_FETCH)
        self.assertIn("invalid item signatures", collector.state["books"]["A"]["reason"])

    def test_initial_states_are_distinct(self):
        collector = self._collector()
        collector.collect_initial()
        self.assertEqual(collector.state_of("A"), CONFIRMED)
        self.assertEqual(collector.state_of("B"), PENDING_FETCH)
        self.assertEqual(collector.state_of("C"), PENDING_VERIFICATION)

    def test_placeholder_keeps_b_pending(self):
        collector = self._collector()
        collector.collect_initial()
        entry = collector.state["books"]["B"]
        self.assertEqual(entry["reason"].split(" ")[0], "placeholder")
        self.assertNotIn("B", collector.state["publications"])

    def test_c_covered_only_by_b_stays_unverified(self):
        collector = self._collector()
        collector.collect_initial()
        entry = collector.state["books"]["C"]
        self.assertIn("declares B, not C", entry["reason"])
        self.assertNotIn("C", collector.state["publications"])

    def test_recovery_only_fetches_outstanding_books(self):
        collector = self._collector()
        collector.collect_initial()
        collector.save(self.state_path)

        resumed = Collector.load(REGISTRY, build_transport(), self.state_path)
        before_a = json.loads(json.dumps(resumed.state["publications"]["A"]))
        a_attempts = json.loads(json.dumps(
            resumed.state["requests"]["/a/2"]["attempts"]
        ))
        resumed.resume()
        resumed.save(self.state_path)

        self.assertEqual(resumed.state_of("B"), CONFIRMED)
        self.assertEqual(resumed.state_of("C"), PENDING_VERIFICATION)
        self.assertEqual(resumed.state["books"]["B"]["confirmed_part"]["total"], 0)
        self.assertEqual(resumed.state["publications"]["A"], before_a)
        self.assertEqual(resumed.state["requests"]["/a/2"]["attempts"], a_attempts)

    def test_resume_is_idempotent_for_confirmed_parts(self):
        collector = self._collector()
        collector.collect_initial()
        collector.save(self.state_path)
        resumed = Collector.load(REGISTRY, build_transport(), self.state_path)
        resumed.resume()
        resumed.save(self.state_path)
        attempt_count = len(resumed.state["requests"]["/b/2"]["attempts"])

        again = Collector.load(REGISTRY, build_transport(), self.state_path)
        again.resume()
        self.assertEqual(
            len(again.state["requests"]["/b/2"]["attempts"]), attempt_count
        )
        self.assertEqual(again.state_of("C"), PENDING_VERIFICATION)


class SharedCandidateTests(unittest.TestCase):
    def test_single_response_covers_only_what_it_declares(self):
        # B also cites C's /c/2 link.  The one /c/2 response declares only B,
        # so the shared receipt confirms B and leaves C pending.
        collector = Collector(REGISTRY, build_transport())
        collector.add_candidate("B", "/c/2", "/b/", "说明", False)
        collector.collect_initial()
        self.assertEqual(collector.state_of("B"), CONFIRMED)
        self.assertEqual(collector.state_of("C"), PENDING_VERIFICATION)
        self.assertEqual(
            len(collector.state["requests"]["/c/2"]["attempts"]), 1
        )

    def test_response_declaring_b_never_confirms_c(self):
        collector = Collector(REGISTRY, build_transport())
        collector.collect_initial()
        c_entry = collector.state["books"]["C"]
        self.assertEqual(c_entry["state"], PENDING_VERIFICATION)
        self.assertEqual(
            collector.state["requests"]["/c/2"]["attempts"][0]
            ["classification"]["declared_books"], ["B"]
        )


if __name__ == "__main__":
    unittest.main()
