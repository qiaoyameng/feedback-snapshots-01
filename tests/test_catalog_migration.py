"""Tests for the reviewable JMESPath -> JSONPath catalog migration bundle.

The suite exercises the real captured records and the real engines installed in
the environment. JSONPath-specific assertions skip when neither optional
backend is available; the committed review artifacts are checked directly so
the migration verdict remains reproducible from the repository alone.
"""

from __future__ import annotations

import json
from pathlib import Path

import jmespath
import pytest

from catalog_migration.backends import (
    available_jsonpath_backends,
    run_jmespath,
    run_jsonpath,
)
from catalog_migration.compare import (
    diagnose_reattach,
    naive_positional_reattach,
    strict_deep_equal,
)
from catalog_migration.fragments import load_record
from catalog_migration.gate import DECISION_MIGRATE, DECISION_RETAIN, decide_config
from catalog_migration.model import load_manifest
from catalog_migration.policy import effective_action
from catalog_migration.replay import main as replay_main
from catalog_migration.replay import run_replay
from catalog_migration.snapshot import verify_snapshot

REPO_ROOT = Path(__file__).resolve().parents[1]
MIGRATION_DIR = REPO_ROOT / "migration"
MANIFEST_PATH = MIGRATION_DIR / "manifest.json"
REPORTS_DIR = MIGRATION_DIR / "reports"

JSONPATH_BACKENDS = [
    info.name for info in available_jsonpath_backends() if info.available
]
HAS_JSONPATH = bool(JSONPATH_BACKENDS)

pytestmark = pytest.mark.skipif(
    not (REPO_ROOT / "migration" / "manifest.json").exists(),
    reason="migration bundle is not present in this checkout",
)


@pytest.fixture(scope="module")
def manifest():
    return load_manifest(MANIFEST_PATH)


@pytest.fixture(scope="module")
def replay_payload(tmp_path_factory):
    out_dir = tmp_path_factory.mktemp("replay")
    return run_replay(
        manifest_path=MANIFEST_PATH,
        records_root=MIGRATION_DIR,
        out_dir=out_dir,
        backends="auto",
    )


def _config(payload, config_id):
    return next(
        config for config in payload["configs"] if config["config_id"] == config_id
    )


def _field_report(config_payload, field_name):
    return next(
        report
        for report in config_payload["field_reports"]
        if report["field"] == field_name
    )


# ---------------------------------------------------------------------------
# Manifest contract
# ---------------------------------------------------------------------------


class TestManifest:
    def test_manifest_loads_with_four_configs(self, manifest):
        assert [config.id for config in manifest.configs] == [
            "CAT-CORE-001",
            "CAT-HTML-ESC-003",
            "CAT-CLEAR-TRAP-002",
            "CAT-FILTER-NULL-004",
        ]

    def test_every_field_has_old_new_and_parent_key(self, manifest):
        for config in manifest.configs:
            assert config.parent.key
            assert config.parent.jmes_collection
            assert config.parent.jsonpath_collection
            assert config.fields
            for field in config.fields:
                assert field.old_query
                assert field.new_query
                assert (
                    field.old_query != field.new_query
                    or field.scope == "document_filter"
                )

    def test_html_config_declares_correct_and_decoy_fragments(self, manifest):
        html_config = manifest.config("CAT-HTML-ESC-003")
        assert html_config.source_kind == "html_embedded_json"
        assert html_config.fragment is not None
        assert html_config.fragment.xpath == "//div[@id='embedded-catalog']/text()"
        assert len(html_config.fragment.decoy_selectors) == 2

    def test_record_files_exist(self, manifest):
        for config in manifest.configs:
            assert (manifest.base_dir / config.record).exists()
        assert (manifest.base_dir / manifest.edge_record).exists()


# ---------------------------------------------------------------------------
# Type-strict comparison and receiver semantics
# ---------------------------------------------------------------------------


class TestSemanticsPrimitives:
    def test_strict_equality_distinguishes_zero_false_and_none(self):
        assert strict_deep_equal(0, 0)
        assert strict_deep_equal(False, False)
        assert not strict_deep_equal(0, False)
        assert not strict_deep_equal(1, True)
        assert strict_deep_equal([0, False, None, "x"], [0, False, None, "x"])
        assert not strict_deep_equal([0], [False])

    def test_receiver_actions(self, manifest):
        profile = manifest.receiver_profiles["explicit_null_clears"]
        assert effective_action(True, None, profile)["action"] == "clear"
        assert effective_action(False, None, profile)["action"] == "preserve"
        assert effective_action(True, 0, profile)["action"] == "set"
        assert effective_action(True, False, profile)["action"] == "set"
        keeper = manifest.receiver_profiles["missing_column_preserves"]
        assert effective_action(True, None, keeper)["action"] == "preserve"
        assert effective_action(False, None, keeper)["action"] == "preserve"


# ---------------------------------------------------------------------------
# Required edge-case response: 0, false, explicit null, missing, duplicates
# ---------------------------------------------------------------------------


class TestEdgeCases:
    def test_jmespath_projection_drops_nulls_but_keeps_zero_and_false(self):
        data = json.loads(
            (MIGRATION_DIR / "records" / "edge_cases.json").read_text("utf-8")
        )
        counts = run_jmespath("items[*].count", data)
        assert counts.values == [0, 1, 2, 3, 4]
        flags = run_jmespath("items[*].flag", data)
        assert flags.values == [True, False, True, True, False]
        assert [type(value).__name__ for value in flags.values] == [
            "bool",
            "bool",
            "bool",
            "bool",
            "bool",
        ]
        null_column = run_jmespath("items[*].cleared_column", data)
        assert null_column.values == []
        missing_column = run_jmespath("items[*].absent_column", data)
        assert missing_column.values == []

    @pytest.mark.skipif(not HAS_JSONPATH, reason="no JSONPath backend installed")
    @pytest.mark.parametrize("backend", JSONPATH_BACKENDS)
    def test_jsonpath_null_missing_zero_false_duplicates(self, backend):
        data = json.loads(
            (MIGRATION_DIR / "records" / "edge_cases.json").read_text("utf-8")
        )
        counts = run_jsonpath(backend, "$.items[*].count", data)
        assert counts.values == [0, 1, 2, 3, 4]
        flags = run_jsonpath(backend, "$.items[*].flag", data)
        assert flags.values == [True, False, True, True, False]
        nulls = run_jsonpath(backend, "$.items[*].cleared_column", data)
        assert nulls.values == [None]
        missing = run_jsonpath(backend, "$.items[*].absent_column", data)
        assert missing.values == []
        tags = run_jsonpath(backend, "$.items[*].tags", data)
        assert tags.values[4] == ["sale", "sale", "new", "sale"]
        assert tags.values[4].count("sale") == 3


# ---------------------------------------------------------------------------
# Escaped HTML must be parsed from the correct fragment before comparison
# ---------------------------------------------------------------------------


class TestEscapedHtmlFragment:
    def test_correct_fragment_decodes_and_parses(self, manifest):
        config = manifest.config("CAT-HTML-ESC-003")
        bundle = load_record(config, MIGRATION_DIR)
        assert bundle.fragment is not None
        assert bundle.fragment.raw_escape_marker is True
        parsed_ids = [product["product_id"] for product in bundle.data["products"]]
        assert parsed_ids == ["P-5001", "P-5002", "P-5003"]
        first = bundle.data["products"][0]
        assert first["price"] == 0
        assert first["is_active"] is False
        assert first["tags"] == ["audio", "sale", "sale"]
        assert first["description"] == "<strong>清仓</strong> & 包邮"

    def test_decoy_fragments_are_distinguishable(self, manifest):
        config = manifest.config("CAT-HTML-ESC-003")
        bundle = load_record(config, MIGRATION_DIR)
        decoys = bundle.fragment.decoy_results
        assert any(
            "P-DECOY-ESCAPED" in text
            for text in decoys[config.fragment.decoy_selectors[0]]
        )
        assert any(
            "P-SCRIPT-DECOY" in text
            for text in decoys[config.fragment.decoy_selectors[1]]
        )

    def test_raw_escaped_text_is_not_json(self):
        html_text = (MIGRATION_DIR / "records" / "catalog_escaped.html").read_text(
            "utf-8"
        )
        assert "&quot;" in html_text
        escaped_blob = html_text.split('<div id="embedded-catalog"', 1)[1].split(
            ">", 1
        )[1]
        escaped_json = escaped_blob.split("</div>", 1)[0]
        with pytest.raises(json.JSONDecodeError):
            json.loads(escaped_json)

    @pytest.mark.skipif(not HAS_JSONPATH, reason="no JSONPath backend installed")
    def test_html_fields_match_between_versions(self, manifest):
        config = manifest.config("CAT-HTML-ESC-003")
        bundle = load_record(config, MIGRATION_DIR)
        backend = JSONPATH_BACKENDS[0]
        for field in config.fields:
            old = run_jmespath(field.old_query, bundle.data).values
            new = run_jsonpath(backend, field.new_query, bundle.data).values
            assert strict_deep_equal(old, new), field.name


# ---------------------------------------------------------------------------
# Parent-record reattachment trap
# ---------------------------------------------------------------------------


class TestParentReattachTrap:
    def test_naive_zip_misroutes_clear_onto_wrong_parent(self, manifest):
        config = manifest.config("CAT-CLEAR-TRAP-002")
        bundle = load_record(config, MIGRATION_DIR)
        parents = jmespath.search(config.parent.jmes_collection, bundle.data)
        keys = [parent[config.parent.key] for parent in parents]
        old_flat = run_jmespath(
            next(f for f in config.fields if f.name == "clearance_price").old_query,
            bundle.data,
        ).values
        naive = naive_positional_reattach(keys, old_flat)
        pairs = {item["parent_key"]: item["attributed_value"] for item in naive}
        # The explicit clear on P-2002 is masked by the duplicate 100 from P-2003.
        assert pairs["P-2002"] == 100
        assert pairs["P-2003"] == 0

        truth = {
            parent[config.parent.key]: {
                "source_state": (
                    "absent"
                    if "clearance_price" not in parent
                    else "null"
                    if parent["clearance_price"] is None
                    else "value:int"
                ),
                "source_value": parent.get("clearance_price"),
                "action": "clear"
                if parent.get("clearance_price", "MISSING") is None
                and "clearance_price" in parent
                else "preserve"
                if "clearance_price" not in parent
                else "set",
            }
            for parent in parents
        }
        misroutes = diagnose_reattach(naive, truth)
        kinds = {(item["parent_key"], item["kind"]) for item in misroutes}
        assert ("P-2002", "clear_masked_or_rerouted") in kinds
        assert ("P-2003", "value_crossed_parents") in kinds

    @pytest.mark.skipif(not HAS_JSONPATH, reason="no JSONPath backend installed")
    def test_filter_null_membership_differs_between_engines(self):
        data = json.loads(
            (MIGRATION_DIR / "records" / "catalog_trap.json").read_text("utf-8")
        )
        old = run_jmespath("products[?clearance_price == null].product_id", data).values
        new = run_jsonpath(
            JSONPATH_BACKENDS[0],
            "$.products[?(@.clearance_price == null)].product_id",
            data,
        ).values
        assert old == ["P-2002", "P-2004"]
        assert new == ["P-2002"]


# ---------------------------------------------------------------------------
# End-to-end replay decisions and audit artifacts
# ---------------------------------------------------------------------------


class TestReplayEndToEnd:
    @pytest.mark.skipif(not HAS_JSONPATH, reason="no JSONPath backend installed")
    def test_replay_decisions_split_by_atomic_policy(self, replay_payload):
        summary = replay_payload["summary"]
        assert set(summary["migrated"]) == {"CAT-CORE-001", "CAT-HTML-ESC-003"}
        assert set(summary["retained"]) == {"CAT-CLEAR-TRAP-002", "CAT-FILTER-NULL-004"}
        assert summary["snapshot_verified"] is True
        trap = _config(replay_payload, "CAT-CLEAR-TRAP-002")
        assert trap["decision"]["decision"] == DECISION_RETAIN
        reasons = {block["reason"] for block in trap["decision"]["blocking_reasons"]}
        assert {
            "null_semantics_drift",
            "parent_reattach_hazard",
            "value_drift",
        } <= reasons
        core = _config(replay_payload, "CAT-CORE-001")
        assert core["decision"]["decision"] == DECISION_MIGRATE
        for field_decision in core["decision"]["field_decisions"]:
            assert field_decision["equivalent_on_ran_backends"] is True

    def test_every_replay_record_states_version_and_backend(self, replay_payload):
        assert replay_payload["replay_schema"]
        assert replay_payload["run_id"]
        assert replay_payload["ran_backends"] == JSONPATH_BACKENDS or not HAS_JSONPATH
        for config in replay_payload["configs"]:
            for report in config["field_reports"]:
                assert report["old"]["engine"] == "jmespath"
                assert report["old"]["backend"] == "jmespath"
                assert report["old"]["version"]
                for backend, summary in report["new_by_backend"].items():
                    assert summary["engine"] == "jsonpath"
                    assert summary["backend"] == backend
        assert replay_payload["environment"]["jmespath"]

    def test_artifacts_written_to_out_dir(self, tmp_path):
        run_replay(
            manifest_path=MANIFEST_PATH,
            records_root=MIGRATION_DIR,
            out_dir=tmp_path,
        )
        assert (tmp_path / "replay-latest.json").exists()
        assert (tmp_path / "decisions.json").exists()
        assert (tmp_path / "published-old-snapshot.json").exists()
        assert (tmp_path / "replay-report.md").exists()
        report_text = (tmp_path / "replay-report.md").read_text("utf-8")
        assert "CAT-CLEAR-TRAP-002" in report_text
        assert "jsonpath-rfc9535" in report_text
        assert "P-2002" in report_text

    def test_committed_review_artifacts_match_expected_verdicts(self):
        decisions = json.loads((REPORTS_DIR / "decisions.json").read_text("utf-8"))
        verdicts = {
            item["config_id"]: item["decision"] for item in decisions["decisions"]
        }
        assert verdicts["CAT-CORE-001"] == DECISION_MIGRATE
        assert verdicts["CAT-HTML-ESC-003"] == DECISION_MIGRATE
        assert verdicts["CAT-CLEAR-TRAP-002"] == DECISION_RETAIN
        assert verdicts["CAT-FILTER-NULL-004"] == DECISION_RETAIN
        latest = json.loads((REPORTS_DIR / "replay-latest.json").read_text("utf-8"))
        assert latest["summary"]["snapshot_verified"] is True
        assert latest["ran_backends"]  # the committed run used a real backend
        report = (REPORTS_DIR / "replay-report.md").read_text("utf-8")
        for phrase in (
            "父记录配回陷阱诊断",
            "旧版已发布值快照与重开核对",
            "后端矩阵",
            "边界响应验证",
        ):
            assert phrase in report

    def test_snapshot_verify_cli_and_tamper_detection(self, tmp_path):
        snapshot = REPORTS_DIR / "published-old-snapshot.json"
        ok = verify_snapshot(snapshot, MANIFEST_PATH, MIGRATION_DIR)
        assert ok["ok"] is True
        assert ok["mismatch_count"] == 0

        tampered = tmp_path / "snapshot.json"
        data = json.loads(snapshot.read_text("utf-8"))
        data["entries"][0]["published_value"] = "TAMPERED"
        tampered.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
        bad = verify_snapshot(tampered, MANIFEST_PATH, MIGRATION_DIR)
        assert bad["ok"] is False
        assert bad["mismatch_count"] >= 1

    def test_cli_verify_snapshot_command(self, capsys):
        exit_code = replay_main(
            [
                "verify-snapshot",
                "--manifest",
                str(MANIFEST_PATH),
                "--records-root",
                str(MIGRATION_DIR),
                "--snapshot",
                str(REPORTS_DIR / "published-old-snapshot.json"),
            ]
        )
        assert exit_code == 0
        output = json.loads(capsys.readouterr().out)
        assert output["ok"] is True


# ---------------------------------------------------------------------------
# Gate atomicity is unit-tested independently of the data
# ---------------------------------------------------------------------------


class TestGateAtomicity:
    def _good_report(self, field="price", query="$.products[*].price"):
        return {
            "field": field,
            "new_query": query,
            "reasons": [],
            "equivalent": True,
            "new_by_backend": {"python-jsonpath": {"values": [1], "version": "2.0.2"}},
            "flat_checks": {
                "python-jsonpath": {
                    "values_match": True,
                    "types_match": True,
                    "order_match": True,
                    "counts_match": True,
                }
            },
        }

    def test_one_bad_field_retains_whole_config(self):
        good = self._good_report("price")
        bad = self._good_report("clearance_price", "$.products[*].clearance_price")
        bad["reasons"] = ["null_semantics_drift", "parent_reattach_hazard"]
        decision = decide_config(
            "CAT-X", [good, bad], ["python-jsonpath"], ["python-jsonpath"]
        )
        assert decision["decision"] == DECISION_RETAIN
        blocking_fields = {item["field"] for item in decision["blocking_reasons"]}
        assert "clearance_price" in blocking_fields
        assert all(item["field"] != "price" for item in decision["blocking_reasons"])

    def test_all_good_fields_migrate(self):
        decision = decide_config(
            "CAT-Y",
            [self._good_report("price"), self._good_report("tags")],
            ["python-jsonpath"],
            ["python-jsonpath"],
        )
        assert decision["decision"] == DECISION_MIGRATE
        assert decision["blocking_reasons"] == []

    def test_no_backend_means_unverified(self):
        decision = decide_config("CAT-Z", [self._good_report()], [], [])
        assert decision["decision"] == DECISION_RETAIN
        assert any(
            item["reason"] == "query_error" for item in decision["blocking_reasons"]
        )
