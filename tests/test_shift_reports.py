from datetime import datetime

import pytest

from shift_reports import (
    Capture,
    ReportError,
    ReportPolicy,
    ShiftSchedule,
    build_daily_report,
    coalesce_partial_captures,
    list_releases,
    open_release,
    save_release,
    verify_release,
)


def schedule() -> ShiftSchedule:
    return ShiftSchedule(
        order=("pre", "first", "later"),
        changeovers={"A": "first", "B": "later"},
        lines=("A", "B"),
        night_shifts=("later",),
    )


def capture(line, shift, category, jobs, timeouts, complete=True,
            capture_id=None, received=None, source="live"):
    return Capture(
        capture_id=capture_id or f"{line}-{shift}-{category}",
        line=line,
        shift=shift,
        category=category,
        jobs=jobs,
        timeouts=timeouts,
        received_at=received or datetime(2026, 12, 10, 6),
        complete=complete,
        source=source,
    )


def exact_scenario() -> list:
    return [
        capture("A", "pre", "normal", 100, 20),
        capture("A", "pre", "urgent", 10, 5),
        capture("B", "pre", "normal", 100, 20),
        capture("B", "pre", "urgent", 10, 5),
        capture("A", "first", "normal", 100, 10),
        capture("A", "first", "urgent", 80, 40),
        capture("B", "first", "normal", 100, 20),
        capture("B", "first", "urgent", 10, 5),
    ]


def row_for(report, shift, category, line):
    return next(
        row for row in report["comparisons"]
        if row["shift"] == shift
        and row["category"] == category
        and row["treatment_line"] == line
    )


class TestStratifiedComparison:
    def test_normal_is_a_publishable_ten_point_improvement(self):
        report = build_daily_report(
            "r1", exact_scenario(), schedule(), ReportPolicy()
        )
        normal = row_for(report, "first", "normal", "A")
        assert normal["status"] == "comparable"
        assert normal["publishable"] is True
        assert normal["jobs"] == 100
        assert normal["timeouts"] == 10
        assert normal["control_jobs"] == 100
        assert normal["control_timeouts"] == 20
        assert normal["difference_pp"] == pytest.approx(-10.0)
        assert normal["relative_change"] == pytest.approx(-0.5)
        assert normal["evidence_claim"] == "confirmed_change"
        assert normal["stage"] == "rollout"
        assert "100/20" not in normal["calculation"]

    def test_urgent_difference_is_not_callable_a_change(self):
        report = build_daily_report(
            "r1", exact_scenario(), schedule(), ReportPolicy()
        )
        urgent = row_for(report, "first", "urgent", "A")
        assert urgent["jobs"] == 80
        assert urgent["timeouts"] == 40
        assert urgent["control_jobs"] == 10
        assert urgent["control_timeouts"] == 5
        assert urgent["difference_pp"] == pytest.approx(0.0)
        assert urgent["status"] == "control_below_min_jobs"
        assert urgent["publishable"] is False
        assert urgent["evidence_claim"] == "not_established"
        assert row_for(report, "first", "urgent", "A")["record_id"] not in (
            report["publication"]["publishable_comparison_ids"]
        )

    def test_overall_total_can_reverse_while_stratum_improves(self):
        report = build_daily_report(
            "r1", exact_scenario(), schedule(), ReportPolicy()
        )
        overall = {
            (row["line"], row["shift"]): row
            for row in report["composition"]
            if row["record_type"] == "composition_overall"
        }
        # A's pooled rate rises because urgent volume shifted from 10 to 80
        # jobs, even though normal improved from 20% to 10%.
        assert overall[("A", "pre")]["rate"] == pytest.approx(25 / 110)
        assert overall[("A", "first")]["rate"] == pytest.approx(50 / 180)
        assert overall[("A", "first")]["rate"] > overall[("A", "pre")]["rate"]

    def test_reference_composition_is_recomputable_per_category(self):
        report = build_daily_report(
            "r1", exact_scenario(), schedule(), ReportPolicy()
        )
        composition = {
            (row["line"], row["shift"], row["category"]): row
            for row in report["composition"]
            if row["record_type"] == "composition"
        }
        first_urgent = composition[("A", "first", "urgent")]
        assert first_urgent["jobs"] == 80
        assert first_urgent["timeouts"] == 40
        assert first_urgent["control_jobs"] == 180
        assert first_urgent["detail"]["job_share"] == pytest.approx(80 / 180)
        assert first_urgent["control_rate"] == pytest.approx(50 / 180)

    def test_baselines_do_not_require_another_shift(self):
        report = build_daily_report(
            "r1", exact_scenario(), schedule(), ReportPolicy()
        )
        baselines = {row["record_id"]: row for row in report["baselines"]}
        assert baselines["base:A:normal"]["jobs"] == 100
        assert baselines["base:A:normal"]["timeouts"] == 20
        assert baselines["base:A:normal"]["status"] == "complete"
        assert baselines["base:A:urgent"]["status"] == "insufficient_observation"
        # B changed later, so B has two pre-change shifts available.
        assert baselines["base:B:normal"]["jobs"] == 200
        assert [row["shift"] for row in report["baseline_shifts"]
                if row["line"] == "B" and row["category"] == "normal"] == [
            "pre", "first"
        ]


class TestChangeoverControl:
    def test_control_line_disappears_after_its_own_change(self):
        report = build_daily_report(
            "r1", exact_scenario(), schedule(), ReportPolicy()
        )
        # On "later", both lines have changed, so neither can be a control.
        later = [
            row for row in report["comparisons"] if row["shift"] == "later"
        ]
        assert later
        for row in later:
            assert row["status"] == "no_same_shift_control"
            assert row["publishable"] is False
            assert row["control_jobs"] == 0
        assert "later" in [
            gap["shift"] for gap in report["scope"]["evidence_gaps"]
        ]

    def test_unchanged_before_shift_uses_same_shift_control(self):
        report = build_daily_report(
            "r1", exact_scenario(), schedule(), ReportPolicy()
        )
        phases = {row["shift"]: row for row in report["scope"]["phases"]}
        assert phases["pre"]["changed_lines"] == []
        assert phases["first"]["changed_lines"] == ["A"]
        assert phases["later"]["changed_lines"] == ["A", "B"]
        assert phases["later"]["has_same_shift_control"] is False


class TestLateBackfill:
    def test_partial_shard_does_not_change_a_complete_window(self):
        caps = exact_scenario() + [capture(
            "A", "first", "urgent", 20, 10,
            complete=False,
            capture_id="late-a-urgent",
            received=datetime(2026, 12, 10, 23),
            source="late",
        )]
        report = build_daily_report(
            "r1", caps, schedule(), ReportPolicy()
        )
        urgent = row_for(report, "first", "urgent", "A")
        assert urgent["jobs"] == 80
        assert urgent["timeouts"] == 40
        audit = {
            row["capture_id"]: row for row in report["capture_audit"]
        }
        assert audit["late-a-urgent"]["included"] is False
        assert audit["late-a-urgent"]["reason"] == (
            "partial_shard_below_complete"
        )

    def test_partial_shards_only_sum_without_a_complete_capture(self):
        caps = [
            capture("A", "first", "normal", 50, 5,
                    complete=False, capture_id="n1"),
            capture("A", "first", "normal", 50, 5,
                    complete=False, capture_id="n2"),
            capture("B", "first", "normal", 100, 20),
            capture("A", "first", "urgent", 80, 40),
            capture("B", "first", "urgent", 10, 5),
        ]
        effective, audit = coalesce_partial_captures(caps)
        shard = next(
            item for item in effective
            if item.line == "A" and item.category == "normal"
        )
        assert shard.jobs == 100
        assert shard.timeouts == 10
        assert shard.complete is False
        assert shard.capture_id == "n1+n2"
        report = build_daily_report(
            "r1", caps, schedule(), ReportPolicy()
        )
        row = row_for(report, "first", "normal", "A")
        assert row["status"] == "partial_window"
        assert row["publishable"] is False

    def test_complete_late_capture_replaces_older_complete_one(self):
        later = capture(
            "A", "first", "normal", 100, 12,
            capture_id="revised", received=datetime(2026, 12, 11, 1),
            source="correction",
        )
        caps = exact_scenario() + [later]
        report = build_daily_report(
            "r1", caps, schedule(), ReportPolicy()
        )
        row = row_for(report, "first", "normal", "A")
        assert row["jobs"] == 100
        assert row["timeouts"] == 12
        assert "revised" in row["capture_ids"]
        audit = {item["capture_id"]: item for item in report["capture_audit"]}
        assert audit["A-first-normal"]["included"] is False
        assert audit["A-first-normal"]["reason"] == "superseded_complete"
        assert audit["revised"]["included"] is True

    def test_shard_capture_ids_stay_traceable_to_raw_rows(self):
        caps = [
            capture("A", "first", "normal", 50, 5,
                    complete=False, capture_id="n1"),
            capture("A", "first", "normal", 50, 5,
                    complete=False, capture_id="n2"),
            capture("B", "first", "normal", 100, 20),
        ]
        report = build_daily_report(
            "r1", caps, schedule(), ReportPolicy()
        )
        row = row_for(report, "first", "normal", "A")
        assert row["status"] == "partial_window"
        assert row["capture_ids"] == ["B-first-normal", "n1", "n2"]
        raw_ids = {item["capture_id"] for item in report["capture_audit"]}
        for capture_id in row["capture_ids"]:
            assert capture_id in raw_ids
        detail_ids = {item["record_id"] for item in report["detail_rows"]}
        assert row["record_id"] in detail_ids


    def test_narrow_window_never_alters_a_broader_window(self):
        caps = exact_scenario() + [
            capture(
                "A", "first", "normal", 20, 2,
                capture_id="narrow-a", received=datetime(2026, 12, 10, 23),
                source="late",
            ),
            capture(
                "B", "first", "normal", 20, 4,
                capture_id="narrow-b", received=datetime(2026, 12, 10, 23),
                source="late",
            ),
        ]
        for item in caps:
            if item.capture_id in ("narrow-a", "narrow-b"):
                object.__setattr__(item, "window", "late-window")
        report = build_daily_report(
            "r1", caps, schedule(), ReportPolicy()
        )
        broad = row_for(report, "first", "normal", "A")
        assert broad["window"] == "first"
        assert broad["jobs"] == 100
        assert broad["timeouts"] == 10
        windowed = next(
            row for row in report["comparisons"]
            if row["treatment_line"] == "A"
            and row["category"] == "normal"
            and row["window"] == "late-window"
        )
        assert windowed["jobs"] == 20
        assert windowed["timeouts"] == 2
        assert windowed["publishable"] is False


class TestRelease:
    def test_release_is_immutable_and_reopens_independently(self, tmp_path):
        releases = tmp_path / "releases"
        manifest = save_release(
            releases, "r1", exact_scenario(), schedule(), ReportPolicy(),
            generated_at=datetime(2026, 12, 10, 6),
        )
        assert manifest["release_id"] == "r1"
        assert "report.json" in manifest["files"]

        opened = open_release(releases, "r1")
        assert opened["report"]["release_id"] == "r1"
        assert "cmp:A:first:normal:first" in opened["daily_csv"]
        assert "record_type" in opened["detail_csv"]

        with pytest.raises(ReportError, match="immutable"):
            save_release(
                releases, "r1", exact_scenario(), schedule(), ReportPolicy()
            )

        verification = verify_release(releases, "r1")
        assert verification["ok"] is True
        assert verification["problems"] == []
        assert [item["release_id"] for item in list_releases(releases)] == [
            "r1"
        ]

    def test_later_release_does_not_rewrite_earlier_one(self, tmp_path):
        releases = tmp_path / "releases"
        save_release(
            releases, "before", exact_scenario(), schedule(), ReportPolicy(),
            generated_at=datetime(2026, 12, 10, 6),
        )
        original = open_release(releases, "before")
        original_report = original["report"]

        caps = exact_scenario() + [capture(
            "A", "first", "normal", 0, 0, capture_id="extra",
        )]
        save_release(
            releases, "after", caps, schedule(), ReportPolicy(),
            generated_at=datetime(2026, 12, 10, 12),
        )
        reopened = open_release(releases, "before")
        assert reopened["report"] == original_report
        assert reopened["manifest"] == original["manifest"]

    def test_corrupted_file_fails_verification(self, tmp_path):
        releases = tmp_path / "releases"
        save_release(
            releases, "r1", exact_scenario(), schedule(), ReportPolicy(),
            generated_at=datetime(2026, 12, 10, 6),
        )
        detail = releases / "r1" / "detail.csv"
        detail.write_text(detail.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        with pytest.raises(ReportError, match="digest mismatch"):
            open_release(releases, "r1")

    def test_detail_rows_trace_to_raw_captures_and_calculation(self, tmp_path):
        releases = tmp_path / "releases"
        save_release(
            releases, "r1", exact_scenario(), schedule(), ReportPolicy(),
            generated_at=datetime(2026, 12, 10, 6),
        )
        opened = open_release(releases, "r1")
        report = opened["report"]
        detail = {row["record_id"]: row for row in report["detail_rows"]}
        raw = {row["capture_id"]: row for row in report["capture_audit"]}

        for comparison in report["comparisons"]:
            row = detail[comparison["record_id"]]
            assert row["calculation"] == comparison["calculation"]
            assert row["capture_ids"] == comparison["capture_ids"]
            for capture_id in comparison["capture_ids"]:
                assert capture_id in raw
        assert detail["cmp:A:first:normal:first"]["calculation"] == (
            "(10/100) - (20/100) = 10.0% - 20.0% = -10.0 pp; "
            "relative -50.0%"
        )

    def test_release_id_rejects_path_traversal(self, tmp_path):
        with pytest.raises(ReportError, match="path separators"):
            save_release(
                tmp_path / "releases", "../escape",
                exact_scenario(), schedule(), ReportPolicy(),
            )


class TestValidation:
    def test_timeouts_cannot_exceed_jobs(self):
        with pytest.raises(ReportError, match="exceeds jobs"):
            capture("A", "pre", "normal", 10, 11)

    def test_unknown_shift_is_rejected(self):
        with pytest.raises(ReportError, match="not in the shift order"):
            build_daily_report(
                "r1", [capture("A", "other", "normal", 10, 1)],
                schedule(), ReportPolicy(),
            )

    def test_changeover_cannot_reference_unknown_shift(self):
        with pytest.raises(ReportError, match="unknown shifts"):
            ShiftSchedule(order=("pre",), changeovers={"A": "nope"})
