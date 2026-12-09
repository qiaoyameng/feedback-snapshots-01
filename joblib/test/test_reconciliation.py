"""Tests for the weighted reconciliation board and sealed scroll archive.

The hand-computed cases in this file pin the exact weighted moments, the
banker's-rounding contract and the approval/order semantics described in the
GSB1109-PERSONAL-62989 task prompt.
"""

import json
import tracemalloc
from decimal import Decimal

import pytest

from joblib.reconciliation import (
    Fragment,
    ReconciliationError,
    ReleaseBlockedError,
    ScrollArchive,
    ShiftReconciliationBoard,
    average_fragment_means_naive,
    reconcile,
    reconcile_fragments,
    reconcile_rows,
    round_banker_3,
    weighted_mean,
    weighted_population_covariance,
    weighted_population_variance,
)

# ---------------------------------------------------------------------------
# Banker's rounding
# ---------------------------------------------------------------------------


class TestBankersRounding:
    @pytest.mark.parametrize(
        "value,expected",
        [
            ("1.2345", "1.234"),  # tie, previous digit 4 even -> stay
            ("1.2335", "1.234"),  # tie, previous digit 3 odd -> up to 4
            ("2.3455", "2.346"),  # tie, 5 odd -> round to even 6
            ("2.3445", "2.344"),  # tie, 4 even -> stay
            ("1.23449", "1.234"),
            ("1.23451", "1.235"),
            ("-1.2345", "-1.234"),
            ("-1.2335", "-1.234"),
            ("0.0005", "0.000"),  # tie to even zero
            ("0.0015", "0.002"),  # tie, 1 odd -> 2 even
            ("1000000000000.0005", "1000000000000.000"),
            ("1000000000000.0015", "1000000000000.002"),
        ],
    )
    def test_half_even_ties_and_scale(self, value, expected):
        assert round_banker_3(Decimal(value)) == Decimal(expected)

    def test_round_helper_accepts_float_and_none(self):
        assert round_banker_3(1.2345) == Decimal("1.234")
        assert round_banker_3(None) is None


# ---------------------------------------------------------------------------
# Weighted moments with per-metric missing positions
# ---------------------------------------------------------------------------


HAND_ROWS = [
    {"x": 1, "y": 10, "weight": 1},
    {"x": 3, "y": None, "weight": 2},  # y missing here
    {"x": None, "y": 20, "weight": 1},  # x missing here
    {"x": 5, "y": 30, "weight": 3},
]


class TestWeightedMoments:
    def test_hand_computed_moments(self):
        report = reconcile_rows(HAND_ROWS, version_id="hand")
        rounded = report.to_reconciled_dict()

        x = report.first_metric
        assert x.effective_observations == 3
        assert x.total_weight == pytest.approx(6.0)
        assert x.mean == pytest.approx(22 / 6)
        assert x.population_variance == pytest.approx(20 / 9)
        assert rounded["metrics"]["x"] == {
            "effective_observations": 3,
            "total_weight": "6.000",
            "mean": "3.667",
            "population_variance": "2.222",
            "population_stddev": "1.491",
        }

        y = report.second_metric
        assert y.effective_observations == 3
        assert y.total_weight == pytest.approx(5.0)
        assert y.mean == pytest.approx(24.0)
        assert y.population_variance == pytest.approx(64.0)
        assert rounded["metrics"]["y"]["mean"] == "24.000"
        assert rounded["metrics"]["y"]["population_variance"] == "64.000"

        co = report.coobservation
        assert co.effective_observations == 2
        assert co.total_weight == pytest.approx(4.0)
        assert co.mean_first == pytest.approx(4.0)
        assert co.mean_second == pytest.approx(25.0)
        assert co.population_covariance == pytest.approx(15.0)
        assert co.population_correlation == pytest.approx(1.0)
        assert rounded["coobservation"]["population_covariance"] == "15.000"
        assert rounded["coobservation"]["population_correlation"] == "1.000"

    def test_naive_fragment_average_differs_from_weighted_pool(self):
        low = Fragment(
            "F-LOW",
            [
                {"x": 1, "y": 10, "weight": 1},
                {"x": 3, "y": None, "weight": 2},
                {"x": None, "y": 20, "weight": 1},
            ],
            device="device-a",
        )
        high = Fragment(
            "F-HIGH", [{"x": 5, "y": 30, "weight": 10}], device="device-high"
        )
        fragments = [low, high]

        pooled = reconcile_fragments(fragments)
        naive = average_fragment_means_naive(fragments)

        # The defective schedule gives each fragment one equal vote.
        low_x_mean = reconcile_rows(low.rows).first_metric.mean
        low_y_mean = reconcile_rows(low.rows).second_metric.mean
        assert naive["x"] == pytest.approx((low_x_mean + 5.0) / 2)
        assert naive["y"] == pytest.approx((low_y_mean + 30.0) / 2)

        # The required result pools by actual observation weight.
        assert pooled.first_metric.mean == pytest.approx(57 / 13)
        assert pooled.second_metric.mean == pytest.approx(27.5)
        assert pooled.first_metric.mean != pytest.approx(naive["x"])
        assert pooled.second_metric.mean != pytest.approx(naive["y"])

    def test_trillion_scale_keeps_small_change_and_cov_sign(self):
        trillion = Decimal("1000000000000")
        big_rows = [
            {"x": trillion + Decimal("-3"), "y": 3, "weight": 2},
            {"x": trillion, "y": 0, "weight": 1},
            {"x": trillion + Decimal("3"), "y": -3, "weight": 3},
        ]
        small_rows = [
            {"x": Decimal("-3"), "y": 3, "weight": 2},
            {"x": Decimal(0), "y": 0, "weight": 1},
            {"x": Decimal(3), "y": Decimal("-3"), "weight": 3},
        ]
        big = reconcile_rows(big_rows)
        small = reconcile_rows(small_rows)
        rounded_big = big.to_reconciled_dict()

        # Additive constant must not move variance/covariance at all.
        assert big.first_metric.population_variance == pytest.approx(7.25)
        assert rounded_big["metrics"]["x"]["mean"] == "1000000000000.500"
        assert rounded_big["metrics"]["x"]["population_variance"] == "7.250"
        assert big.coobservation.population_covariance < 0
        assert rounded_big["coobservation"]["population_covariance"].startswith("-")
        assert big.coobservation.population_covariance == pytest.approx(
            small.coobservation.population_covariance
        )
        assert big.coobservation.population_correlation < 0

    def test_missing_everything_and_empty_scope_are_reported(self):
        report = reconcile_rows([{"x": None, "y": None, "weight": 1}])
        rounded = report.to_reconciled_dict()
        assert report.first_metric.effective_observations == 0
        assert rounded["metrics"]["x"]["mean"] is None
        assert report.coobservation.effective_observations == 0
        assert rounded["coobservation"]["population_covariance"] is None


# ---------------------------------------------------------------------------
# Order / completion independence
# ---------------------------------------------------------------------------


class TestOrderIndependence:
    FRAGMENTS = [
        Fragment(
            "DEV-A",
            [
                {"x": 1, "y": 10, "weight": 1},
                {"x": 3, "y": None, "weight": 2},
            ],
            device="device-a",
        ),
        Fragment(
            "DEV-B",
            [
                {"x": None, "y": 20, "weight": 1},
                {"x": 5, "y": 30, "weight": 10},
            ],
            device="device-b",
        ),
        Fragment(
            "DEV-C",
            [{"x": 7, "y": 40, "weight": 4}, {"x": 9, "y": None, "weight": 2}],
            device="device-c",
        ),
    ]

    def test_all_permutations_share_digest_and_rounded_result(self):
        import itertools

        canonical = None
        for order in itertools.permutations(self.FRAGMENTS):
            report = reconcile_fragments(list(order), version_id="v1")
            payload = report.to_reconciled_dict()
            key = (
                report.input_digest,
                report.moments_digest,
                json.dumps(payload, sort_keys=True),
            )
            if canonical is None:
                canonical = key
            assert key == canonical

    def test_threaded_joblib_parallel_matches_sequential(self):
        sequential = reconcile_fragments(self.FRAGMENTS)
        threaded = reconcile_fragments(self.FRAGMENTS, n_jobs=2, backend="threading")
        assert threaded.moments_digest == sequential.moments_digest
        assert threaded.input_digest == sequential.input_digest
        assert threaded.to_reconciled_dict() == sequential.to_reconciled_dict()

    def test_dict_and_tuple_row_inputs_equivalent(self):
        as_dicts = reconcile_rows(HAND_ROWS)
        as_tuples = reconcile_rows(
            [(1, 10, 1), (3, None, 2), (None, 20, 1), (5, 30, 3)]
        )
        assert as_tuples.moments_digest == as_dicts.moments_digest

    def test_chinese_alias_keys_supported(self):
        report = reconcile_rows(
            [
                {"指标x": 1, "指标y": 2, "观测权重": 1},
                {"指标x": 3, "指标y": 4, "权重": 2},
            ],
            metric_names=("指标x", "指标y"),
        )
        assert report.first_metric.effective_observations == 2
        assert report.first_metric.mean == pytest.approx((1 + 6) / 3)


# ---------------------------------------------------------------------------
# Versioned board: correction pair, dual approval, out-of-order arrival
# ---------------------------------------------------------------------------


def _baseline_fragments():
    low = Fragment(
        "F-LOW",
        [
            {"x": 1, "y": 10, "weight": 1},
            {"x": 3, "y": None, "weight": 2},
            {"x": None, "y": 20, "weight": 1},
        ],
        device="device-a",
    )
    high = Fragment(
        "F-HIGH",
        [{"x": 5, "y": 30, "weight": 10}],
        device="device-high",
    )
    return [low, high]


def _new_segment():
    return Fragment(
        "F-NEW",
        [
            {"x": 100, "y": 200, "weight": 1},
            {"x": None, "y": 400, "weight": 2},
            {"x": 102, "y": None, "weight": 1},
        ],
        device="device-new",
    )


class TestCorrectionBoard:
    def test_baseline_numbers_are_hand_computed(self):
        board = ShiftReconciliationBoard()
        record = board.publish_baseline(_baseline_fragments(), version_id="v1")
        rounded = record.report.to_reconciled_dict()
        assert record.kind == "baseline"
        assert board.current_version_id == "v1"
        assert rounded["metrics"]["x"]["mean"] == "4.385"
        assert rounded["metrics"]["x"]["population_variance"] == "1.467"
        assert rounded["metrics"]["y"]["mean"] == "27.500"
        assert rounded["metrics"]["y"]["population_variance"] == "35.417"
        assert rounded["coobservation"]["population_covariance"] == "6.612"
        assert rounded["coobservation"]["population_correlation"] == "1.000"

    def test_gate_blocks_until_both_legs_and_both_approvals(self):
        board = ShiftReconciliationBoard()
        board.publish_baseline(_baseline_fragments(), version_id="v1")

        # New segment arrives first (reverse order), no approvals yet.
        status = board.receive_addition("C-1", _new_segment())
        assert status["legs"]["addition"]["received"] is True
        assert status["legs"]["retraction"]["received"] is False
        assert "retraction_leg_missing" in status["blockers"]
        assert "addition_approval_missing" in status["blockers"]
        with pytest.raises(ReleaseBlockedError) as excinfo:
            board.release_correction("C-1")
        assert "retraction_leg_missing" in excinfo.value.blockers
        assert board.current_version_id == "v1"

        # Retraction arrives; legs complete but no approval.
        board.receive_retraction("C-1", "F-HIGH")
        status = board.correction_status("C-1")
        assert status["ready"] is False
        assert set(status["blockers"]) == {
            "retraction_approval_missing",
            "addition_approval_missing",
        }
        with pytest.raises(ReleaseBlockedError):
            board.release_correction("C-1")
        assert board.get_version("v1").report.version_id == "v1"

        # One approval is not enough ("两张都获准").
        board.grant_approval("C-1", "retraction", approver="lead-a")
        with pytest.raises(ReleaseBlockedError) as excinfo:
            board.release_correction("C-1")
        assert list(excinfo.value.blockers) == ["addition_approval_missing"]
        assert board.current_version_id == "v1"

        board.grant_approval("C-1", "addition", approver="lead-b")
        record = board.release_correction("C-1")
        assert record.version_id == "v2"
        assert record.kind == "correction"
        assert record.parent_version_id == "v1"
        assert board.current_version_id == "v2"

        rounded = record.report.to_reconciled_dict()
        assert rounded["fragment_ids"] == ["F-LOW", "F-NEW"]
        assert rounded["metrics"]["x"] == {
            "effective_observations": 4,
            "total_weight": "5.000",
            "mean": "41.800",
            "population_variance": "2337.360",
            "population_stddev": "48.346",
        }
        assert rounded["metrics"]["y"]["mean"] == "206.000"
        assert rounded["metrics"]["y"]["population_variance"] == "29664.000"
        assert rounded["coobservation"]["population_covariance"] == "4702.500"
        assert rounded["coobservation"]["population_correlation"] == "1.000"
        assert record.approvals == (
            ("retraction", "lead-a"),
            ("addition", "lead-b"),
        )

    def test_confirmed_old_version_remains_queryable_and_unchanged(self):
        board = ShiftReconciliationBoard()
        v1 = board.publish_baseline(_baseline_fragments(), version_id="v1")
        v1_digest = v1.report.moments_digest
        v1_json = v1.report.to_json()

        board.receive_retraction("C-1", "F-HIGH", approved=True, approver="a")
        board.receive_addition("C-1", _new_segment(), approved=True, approver="b")
        v2 = board.release_correction("C-1")

        old = board.get_version("v1")
        assert old.report.moments_digest == v1_digest
        assert old.report.to_json() == v1_json
        assert board.list_version_ids() == ["v1", "v2"]
        assert board.get_version("v2").report.moments_digest == v2.report.moments_digest

    def test_reversed_arrival_order_yields_identical_version(self):
        def run(order):
            board = ShiftReconciliationBoard()
            board.publish_baseline(_baseline_fragments(), version_id="v1")
            if order == "reverse":
                board.receive_addition(
                    "C-1", _new_segment(), approved=True, approver="b"
                )
                board.receive_retraction("C-1", "F-HIGH", approved=True, approver="a")
            else:
                board.receive_retraction("C-1", "F-HIGH", approved=True, approver="a")
                board.receive_addition(
                    "C-1", _new_segment(), approved=True, approver="b"
                )
            return board.release_correction("C-1")

        forward = run("forward")
        reverse = run("reverse")
        assert forward.report.moments_digest == reverse.report.moments_digest
        assert forward.report.input_digest == reverse.report.input_digest
        assert (
            forward.report.to_reconciled_dict() == reverse.report.to_reconciled_dict()
        )

    def test_release_is_idempotent_and_duplicate_events_ignored(self):
        board = ShiftReconciliationBoard()
        board.publish_baseline(_baseline_fragments(), version_id="v1")
        board.receive_retraction("C-1", "F-HIGH", event_id="evt-r-1", approved=True)
        board.receive_retraction("C-1", "F-HIGH", event_id="evt-r-1", approved=True)
        board.receive_addition("C-1", _new_segment(), event_id="evt-a-1", approved=True)
        first = board.release_correction("C-1")
        second = board.release_correction("C-1")
        assert second.version_id == first.version_id == "v2"
        assert board.list_version_ids() == ["v1", "v2"]

    def test_retraction_of_unknown_segment_rejected(self):
        board = ShiftReconciliationBoard()
        board.publish_baseline(_baseline_fragments(), version_id="v1")
        board.receive_retraction("C-1", "GHOST", approved=True)
        board.receive_addition("C-1", _new_segment(), approved=True)
        with pytest.raises(Exception, match="GHOST"):
            board.release_correction("C-1")
        assert board.current_version_id == "v1"

    def test_approval_leg_name_validated(self):
        board = ShiftReconciliationBoard()
        board.publish_baseline(_baseline_fragments())
        with pytest.raises(ValueError):
            board.grant_approval("C-1", "third")


# ---------------------------------------------------------------------------
# Slices of a confirmed version
# ---------------------------------------------------------------------------


class TestVersionSlices:
    def _board_with_three_devices(self):
        board = ShiftReconciliationBoard()
        board.publish_baseline(TestOrderIndependence.FRAGMENTS, version_id="v1")
        return board

    def test_slice_by_device_matches_direct_aggregation(self):
        board = self._board_with_three_devices()
        slice_report = board.slice_current(devices=["device-b"])
        direct = reconcile_fragments(
            [f for f in TestOrderIndependence.FRAGMENTS if f.device == "device-b"]
        )
        assert slice_report.moments_digest == direct.moments_digest
        assert slice_report.fragment_ids == ("DEV-B",)
        assert slice_report.slice_info["selected_fragment_ids"] == ["DEV-B"]

    def test_slice_by_fragment_ids_and_old_version(self):
        board = self._board_with_three_devices()
        board.receive_retraction("C-2", "DEV-B", approved=True)
        board.receive_addition(
            "C-2",
            Fragment("DEV-D", [{"x": 1, "y": 1, "weight": 1}], device="device-d"),
            approved=True,
        )
        board.release_correction("C-2")

        old_slice = board.slice_version("v1", fragment_ids=["DEV-A", "DEV-C"])
        direct = reconcile_fragments(
            [
                f
                for f in TestOrderIndependence.FRAGMENTS
                if f.fragment_id in ("DEV-A", "DEV-C")
            ]
        )
        assert old_slice.moments_digest == direct.moments_digest
        assert board.slice_current(
            devices=["device-d"]
        ).first_metric.mean == pytest.approx(1.0)

    def test_empty_slice_raises(self):
        board = self._board_with_three_devices()
        with pytest.raises(ReconciliationError):
            board.slice_current(devices=["no-such-device"])


# ---------------------------------------------------------------------------
# Disk-backed sealed long scroll
# ---------------------------------------------------------------------------


class TestScrollArchive:
    def test_sealed_ranges_stats_pagination_and_reopen(self, tmp_path):
        archive = ScrollArchive(tmp_path / "scroll")
        archive.append_rows(
            "SEG-1",
            [
                {"x": 1, "y": 10, "weight": 1},
                {"x": 3, "y": None, "weight": 2},
            ],
            device="dev-a",
        )
        archive.append_rows(
            "SEG-2",
            [
                {"x": None, "y": 20, "weight": 1},
                {"x": 5, "y": 30, "weight": 3},
            ],
            device="dev-b",
        )

        assert archive.segment_count == 2
        assert archive.total_records == 4
        full = archive.stats()
        assert full.moments_digest == reconcile_rows(HAND_ROWS).moments_digest

        first_range = archive.stats(up_to_seq=1)
        assert first_range.fragment_ids == ("SEG-1",)
        assert first_range.first_metric.effective_observations == 2
        assert first_range.coobservation.effective_observations == 1

        by_device = archive.stats(devices=["dev-b"])
        assert by_device.fragment_ids == ("SEG-2",)

        page = archive.read_page(limit=3)
        assert len(page.rows) == 3
        assert page.next_cursor == "2:1"
        second = archive.read_page(cursor=page.next_cursor, limit=3)
        assert len(second.rows) == 1
        assert second.next_cursor is None
        assert second.rows[0]["segment_id"] == "SEG-2"

        assert all(result["ok"] for result in archive.verify_digests())

        reopened = ScrollArchive.open(tmp_path / "scroll")
        assert reopened.total_records == 4
        assert reopened.stats().moments_digest == full.moments_digest
        assert all(result["ok"] for result in reopened.verify_digests())

    def test_100k_closed_samples_stream_with_bounded_residency(self, tmp_path):
        def records(count=100_000):
            for index in range(count):
                yield {
                    "x": index,
                    "y": index * 2,
                    "weight": 1,
                    "body": "resident old body text must not be retained",
                }

        archive = ScrollArchive(tmp_path / "big-scroll")
        tracemalloc.start()
        manifest = archive.append_rows("BIG-100K", records())
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        assert manifest.records == 100_000
        assert archive.total_records == 100_000
        assert archive.segment_count == 1
        # Streaming accumulation keeps simultaneous Python allocations tiny;
        # a design that retained all old text would peak at tens of MB.
        assert peak < 64 * 1024 * 1024, peak

        report = archive.stats()
        # x = 0..99999, weight 1: mean 49999.5, population variance
        # (n^2 - 1) / 12 = 833333333.25.
        assert report.first_metric.effective_observations == 100_000
        assert report.first_metric.total_weight == pytest.approx(100_000.0)
        assert report.first_metric.mean == pytest.approx(49999.5)
        assert report.first_metric.population_variance == pytest.approx(833333333.25)
        assert report.to_reconciled_dict()["metrics"]["x"]["mean"] == "49999.500"
        assert (
            report.to_reconciled_dict()["metrics"]["x"]["population_variance"]
            == "833333333.250"
        )
        # y = 2x is perfectly correlated with x.
        assert report.coobservation.population_correlation == pytest.approx(1.0)

        streamed = list(archive.iter_records())
        assert len(streamed) == 100_000
        assert streamed[-1]["x"] == Decimal("99999")

        reopened = ScrollArchive.open(tmp_path / "big-scroll")
        assert reopened.total_records == 100_000
        assert reopened.stats().moments_digest == report.moments_digest


# ---------------------------------------------------------------------------
# JSON contract / end-to-end shape
# ---------------------------------------------------------------------------


class TestJSONContract:
    def test_reconciled_dict_is_json_safe_and_exact(self):
        report = reconcile_rows(HAND_ROWS)
        payload = report.to_reconciled_dict()
        encoded = json.dumps(payload, ensure_ascii=False)
        decoded = json.loads(encoded)
        assert decoded["schema_version"] == "gsb1109.reconciliation/v1"
        assert decoded["metrics"]["x"]["mean"] == "3.667"
        assert isinstance(decoded["input_digest"], str)
        assert len(decoded["input_digest"]) == 64
        # Raw view uses plain floats for programmatic consumers.
        raw = report.to_raw_dict()
        assert isinstance(raw["metrics"]["x"]["mean"], float)
        assert isinstance(raw["coobservation"]["population_covariance"], float)

    def test_board_version_record_serializes(self):
        board = ShiftReconciliationBoard()
        record = board.publish_baseline(_baseline_fragments(), version_id="v1")
        payload = record.to_dict()
        json.dumps(payload, ensure_ascii=False)
        assert payload["version_id"] == "v1"
        assert payload["report"]["coobservation"]["population_covariance"] == "6.612"


class TestFunctionalEntryPoints:
    def test_weighted_helpers_match_hand_computed_values(self):
        values = [1, 3, None, 5]
        weights = [1, 2, 1, 3]
        assert weighted_mean(values, weights) == pytest.approx(22 / 6)
        assert weighted_population_variance(values, weights) == pytest.approx(20 / 9)
        assert weighted_population_covariance(
            [1, 3, None, 5], [10, None, 20, 30], [1, 2, 1, 3]
        ) == pytest.approx(15.0)
        assert weighted_mean([1, 2, 3]) == pytest.approx(2.0)

    def test_covariance_keeps_negative_sign(self):
        cov = weighted_population_covariance([-3, 0, 3], [3, 0, -3], [2, 1, 3])
        assert cov < 0

    def test_reconcile_dispatcher_detects_rows_and_fragments(self):
        rows_report = reconcile(HAND_ROWS)
        assert rows_report.first_metric.effective_observations == 3

        fragments = [
            Fragment("A", HAND_ROWS[:2]),
            Fragment("B", HAND_ROWS[2:]),
        ]
        fragments_report = reconcile(fragments)
        assert fragments_report.fragment_ids == ("A", "B")
        assert (
            fragments_report.moments_digest
            == reconcile_fragments(fragments).moments_digest
        )

        mapping_fragments = [
            {"fragment_id": "A", "rows": HAND_ROWS[:2]},
            {"segment_id": "B", "observations": HAND_ROWS[2:]},
        ]
        assert reconcile(mapping_fragments).fragment_ids == ("A", "B")

    def test_board_history_alias_and_default_correction_id(self):
        board = ShiftReconciliationBoard()
        board.publish_baseline(_baseline_fragments(), version_id="v1")
        board.receive_retraction("C-1", "F-HIGH", approved=True)
        board.receive_addition("C-1", _new_segment(), approved=True)
        record = board.release_correction()
        assert record.version_id == "v2"
        assert [item.version_id for item in board.history] == ["v1", "v2"]
