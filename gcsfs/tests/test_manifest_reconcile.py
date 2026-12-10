import pytest

from gcsfs.manifest_reconcile import COMPLETE, OPEN, ManifestRegistry


class TestThreeZoneScenario:
    """The 甲/乙/丙 reconciliation story, driven through one registry."""

    def test_reports_match_each_zone_delivery_state(self):
        registry = ManifestRegistry()

        # 甲's previous generation was fully confirmed and remains readable.
        registry.apply_manifest("jia", 1, {"x": 1, "y": 1})
        registry.deliver("jia", "x", 1)
        registry.deliver("jia", "y", 1)
        assert registry.is_complete("jia")

        # The new root manifest looks complete, but both paths still read
        # generation 1 when the generation-2 children are delivered.
        registry.apply_manifest("jia", 2, {"x": 2, "y": 2})
        registry.deliver("jia", "x", 2, observed_generation=1)
        registry.deliver("jia", "y", 2, observed_generation=1)

        registry.apply_manifest("yi", 1, {"p": 1, "q": 1})
        registry.deliver("yi", "p", 1)
        registry.deliver("yi", "q", 1)

        registry.apply_manifest("bing", 1, {"m": 1, "n": 1})
        registry.deliver("bing", "m", 1)

        assert not registry.is_complete("jia")
        assert registry.is_complete("yi")
        assert not registry.is_complete("bing")

        jia = registry.report("jia")
        assert jia.state == OPEN
        assert jia.confirmed_generation == 1
        assert jia.confirmed == {"x": 1, "y": 1}
        assert jia.missing == {"x": 2, "y": 2}
        assert jia.stale == {"x": 2, "y": 2}

        yi = registry.report("yi")
        assert yi.state == COMPLETE
        assert yi.confirmed_generation == 1
        assert yi.confirmed == {"p": 1, "q": 1}
        assert yi.missing == {}
        assert yi.stale == {}

        bing = registry.report("bing")
        assert bing.state == OPEN
        assert bing.missing == {"n": 1}
        assert bing.stale == {}
        assert bing.confirmed == {}

    def test_settled_zone_keeps_counters_through_redelivery(self):
        registry = ManifestRegistry()
        registry.apply_manifest("yi", 1, {"p": 1, "q": 1})
        registry.deliver("yi", "p", 1, payload=b"p")
        registry.deliver("yi", "q", 1, payload=b"q")

        before = registry.report("yi")
        assert before.received_count == 2
        assert before.read_count == 2

        report = registry.deliver("yi", "p", 1, payload=b"p-again")

        assert report.state == COMPLETE
        assert report.received_count == 2
        assert report.read_count == 2

    def test_jia_completes_only_when_promised_generation_is_read(self):
        registry = ManifestRegistry()
        registry.apply_manifest("jia", 2, {"x": 2, "y": 2})
        registry.deliver("jia", "x", 2, observed_generation=1)
        registry.deliver("jia", "y", 2, observed_generation=1)

        # The new root manifest is re-sent; nothing readable has changed.
        registry.apply_manifest("jia", 2, {"x": 2, "y": 2})
        assert registry.report("jia").missing == {"x": 2, "y": 2}

        # A late copy of the old child still serves generation 1.
        registry.deliver("jia", "x", 2, observed_generation=1)
        assert not registry.is_complete("jia")
        assert registry.report("jia").missing == {"x": 2, "y": 2}

        # Only once the actual reads return the promised generation does it settle.
        registry.deliver("jia", "x", 2, observed_generation=2)
        assert registry.report("jia").missing == {"y": 2}
        registry.deliver("jia", "y", 2, observed_generation=2)

        report = registry.report("jia")
        assert report.state == COMPLETE
        assert report.confirmed_generation == 2
        assert report.confirmed == {"x": 2, "y": 2}
        assert report.missing == {}
        assert report.stale == {}

    def test_bing_shows_only_the_outstanding_scope(self):
        registry = ManifestRegistry()
        registry.apply_manifest("bing", 1, {"m": 1, "n": 1})
        registry.deliver("bing", "m", 1)

        assert registry.resume_plan("bing") == {"n": 1}
        registry.deliver("bing", "n", 1)
        assert registry.is_complete("bing")
        assert registry.resume_plan("bing") == {}


class TestPayloadSharingAndReceipts:
    def test_payload_stored_once_but_each_zone_gets_a_receipt(self):
        registry = ManifestRegistry()
        payload = object()

        registry.apply_manifest("jia", 1, {"shared": 7})
        registry.deliver("jia", "shared", 7, payload=payload)
        registry.apply_manifest("yi", 1, {"shared": 7})
        registry.deliver("yi", "shared", 7)

        assert registry.payload_count == 1
        assert registry.payload("shared", 7) is payload
        assert registry.coverage_receipts("shared", 7) == {("shared", 7): ["jia", "yi"]}

    def test_receipts_are_tracked_per_object_generation(self):
        registry = ManifestRegistry()
        registry.apply_manifest("jia", 1, {"x": 1})
        registry.apply_manifest("yi", 2, {"x": 2})

        assert registry.coverage_receipts("x") == {("x", 1): ["jia"], ("x", 2): ["yi"]}
        assert registry.coverage_receipts() == {
            ("x", 1): ["jia"],
            ("x", 2): ["yi"],
        }

    def test_manifest_announcement_itself_records_coverage(self):
        registry = ManifestRegistry()
        registry.apply_manifest("jia", 1, {"x": 1})

        assert registry.coverage_receipts("x", 1) == {("x", 1): ["jia"]}
        assert not registry.is_complete("jia")


class TestResumeAndNewGenerations:
    def test_resume_plan_only_lists_still_missing_pairs(self):
        registry = ManifestRegistry()
        registry.apply_manifest("jia", 3, {"a": 3, "b": 3, "c": 3})
        registry.deliver("jia", "a", 3)
        registry.deliver("jia", "b", 3, observed_generation=2)

        assert registry.resume_plan("jia") == {"b": 3, "c": 3}

        registry.deliver("jia", "b", 3)
        registry.deliver("jia", "c", 3)
        assert registry.resume_plan("jia") == {}
        assert registry.is_complete("jia")

    def test_new_manifest_reopens_settled_zone_but_keeps_old_account(self):
        registry = ManifestRegistry()
        registry.apply_manifest("yi", 1, {"p": 1})
        registry.deliver("yi", "p", 1)
        assert registry.is_complete("yi")

        report = registry.apply_manifest("yi", 2, {"p": 2})

        assert report.state == OPEN
        assert report.confirmed_generation == 1
        assert report.confirmed == {"p": 1}
        assert report.missing == {"p": 2}
        assert report.stale == {"p": 2}

        registry.deliver("yi", "p", 2)
        settled = registry.report("yi")
        assert settled.state == COMPLETE
        assert settled.confirmed_generation == 2
        assert settled.confirmed == {"p": 2}

    def test_reapplying_same_manifest_keeps_settled_region_settled(self):
        registry = ManifestRegistry()
        registry.apply_manifest("yi", 1, {"p": 1})
        registry.deliver("yi", "p", 1)

        report = registry.apply_manifest("yi", 1, {"p": 1})
        assert report.state == COMPLETE
        assert report.received_count == 1
        assert report.read_count == 1


class TestReportsAreSnapshots:
    def test_report_dicts_do_not_mutate_registry_state(self):
        registry = ManifestRegistry()
        registry.apply_manifest("jia", 1, {"x": 1})
        report = registry.report("jia")
        report.manifest.clear()
        report.missing.clear()

        assert registry.report("jia").manifest == {"x": 1}
        assert registry.report("jia").missing == {"x": 1}

    def test_reports_covers_every_announced_zone(self):
        registry = ManifestRegistry()
        registry.apply_manifest("jia", 1, {"x": 1})
        registry.apply_manifest("yi", 1, {"y": 1})

        assert set(registry.reports()) == {"jia", "yi"}


class TestManifestValidation:
    def test_generation_must_be_integer(self):
        registry = ManifestRegistry()
        with pytest.raises(TypeError):
            registry.apply_manifest("jia", 1, {"x": "1"})
