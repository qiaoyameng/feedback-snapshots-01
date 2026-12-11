"""Build the replayable fixture for the retention review.

Run ``python -m kombu.retention.demo`` from the repository root.  The
fixture is generated under ``examples/retention/evidence`` so every
read-back in the demonstration touches real files on disk.
"""
from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path

from kombu.retention.model import (
    Ack,
    ArtifactVersion,
    CopyBundle,
    CopyMember,
    InputRequirement,
    Obligation,
    Original,
    ReadContract,
    Scenario,
)

AS_OF = date(2026, 12, 12)
DEFAULT_RUNTIME = "2026.12"
LEGACY_RUNTIME = "2025.06"

FINANCE_LEGACY_CONTRACT = "finance-report-2024.11"
FINANCE_CURRENT_CONTRACT = "finance-report-2026.12"
QUALITY_LEGACY_CONTRACT = "quality-report-legacy-v1"
QUALITY_CURRENT_CONTRACT = "quality-report-2026.12"
DAILY_INPUT_CONTRACT = "daily-input-2026.12"
RAW_CONTRACT = "raw-message-2026.12"

CONTRACTS = {
    FINANCE_LEGACY_CONTRACT: ReadContract(
        contract_id=FINANCE_LEGACY_CONTRACT,
        family="finance",
        format_tag="finance-report/2024.11",
        required_keys=("format_tag", "period", "totals"),
        supported_runtimes=(DEFAULT_RUNTIME, LEGACY_RUNTIME),
        description="Finance history product (2024.11 layout).",
    ),
    FINANCE_CURRENT_CONTRACT: ReadContract(
        contract_id=FINANCE_CURRENT_CONTRACT,
        family="finance",
        format_tag="finance-report/2026.12",
        required_keys=("format_tag", "period", "totals"),
        supported_runtimes=(DEFAULT_RUNTIME,),
        description=(
            "Current finance product; it cannot serve 2024.11 history."),
    ),
    QUALITY_LEGACY_CONTRACT: ReadContract(
        contract_id=QUALITY_LEGACY_CONTRACT,
        family="quality",
        format_tag="quality-report/legacy-v1",
        required_keys=("format_tag", "batch", "checks"),
        supported_runtimes=(LEGACY_RUNTIME,),
        description=(
            "Old quality reader contract.  It only opens the legacy "
            "layout on the old runtime."),
    ),
    QUALITY_CURRENT_CONTRACT: ReadContract(
        contract_id=QUALITY_CURRENT_CONTRACT,
        family="quality",
        format_tag="quality-report/2026.12",
        required_keys=("format_tag", "batch", "checks"),
        supported_runtimes=(DEFAULT_RUNTIME,),
        description="Current quality report, new layout.",
    ),
    DAILY_INPUT_CONTRACT: ReadContract(
        contract_id=DAILY_INPUT_CONTRACT,
        family="daily-input",
        format_tag="daily-input/2026.12",
        required_keys=("format_tag", "day", "rows"),
        supported_runtimes=(DEFAULT_RUNTIME,),
        description="Independent archive of message N's original input.",
    ),
    RAW_CONTRACT: ReadContract(
        contract_id=RAW_CONTRACT,
        family="raw",
        format_tag="raw-message/2026.12",
        required_keys=("format_tag", "message_id"),
        supported_runtimes=(DEFAULT_RUNTIME,),
        description="Short-term original message envelope.",
    ),
}


def digest(payload: dict[str, object]) -> str:
    return hashlib.sha256(_payload_bytes(payload)).hexdigest()


def _payload_bytes(payload: dict[str, object]) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")


def _write(root: Path, relative: str, payload: dict[str, object]) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_payload_bytes(payload))
    return path


def _payloads() -> dict[str, dict[str, object]]:
    return {
        "M/finance-report@2024.11": {
            "format_tag": "finance-report/2024.11",
            "period": "2024-11",
            "totals": {"revenue": 1200, "cost": 800},
        },
        "M/finance-report@2025.11": {
            "format_tag": "finance-report/2024.11",
            "period": "2025-11",
            "totals": {"revenue": 1500, "cost": 900},
        },
        "M/finance-report@2026.12": {
            "format_tag": "finance-report/2026.12",
            "period": "2026-12",
            "totals": {"revenue": 1800, "cost": 1000},
        },
        "M/finance-input@2024.11": {
            "format_tag": "raw-message/2026.12",
            "message_id": "M/finance-input/2024-11",
            "body": "retained original input for finance 2024.11",
        },
        "M/quality-report@legacy-v1": {
            "format_tag": "quality-report/legacy-v1",
            "batch": "M-2025-06",
            "checks": {"passed": 41, "failed": 0},
        },
        "M/quality-report@2026.12": {
            "format_tag": "quality-report/2026.12",
            "batch": "M-2026-12",
            "checks": {"passed": 57, "failed": 0},
        },
        "M/quality-report@legacy-v1-new-content": {
            "format_tag": "quality-report/2026.12",
            "batch": "M-2025-06",
            "checks": {"passed": 41, "failed": 0},
        },
        "M/quality-report@same-name-new-format": {
            "format_tag": "quality-report/2026.12",
            "batch": "M-legacy-name",
            "checks": {"passed": 2, "failed": 1},
        },
        "N/daily-input@2026.12": {
            "format_tag": "daily-input/2026.12",
            "day": "2026-12-11",
            "rows": 320,
        },
    }


def build(
    root: Path | str = "examples/retention/evidence",
    *,
    finance_history_runtime: str = DEFAULT_RUNTIME,
    quality_runtime: str = LEGACY_RUNTIME,
    partial_quality: bool = False,
    quality_legacy_full: bool = False,
    finance_product: str = "current",
    finance_input_missing: bool = False,
    finance_history_missing: bool = False,
) -> Scenario:
    """Generate files and return the scenario.

    Keyword switches exercise the failure modes the review must survive:
    rolling back to the old runtime, a partially written copy, a missing
    legacy quality copy, or a same-named copy in the new format.
    """
    root = Path(root)
    payloads = _payloads()
    if finance_input_missing:
        payloads["M/finance-input@2024.11"] = {
            "format_tag": "finance-report/2026.12",
            "period": "2024-11",
            "totals": {"revenue": 1200, "cost": 800},
        }
    if finance_history_missing:
        payloads["M/finance-report@2024.11"] = {
            "format_tag": "finance-report/2026.12",
            "period": "2024-11",
            "totals": {"revenue": 1200, "cost": 800},
        }
    if not quality_legacy_full:
        payloads["M/quality-report@legacy-v1"] = payloads[
            "M/quality-report@legacy-v1-new-content"]
    if finance_product == "old-only":
        payloads["M/finance-report@2026.12"] = {
            "format_tag": "finance-report/2024.11",
            "period": "2026-12",
            "totals": {"revenue": 1800, "cost": 1000},
        }

    def write(key: str) -> Path:
        return _write(root, key, payloads[key])

    versions = {
        ("M", "finance-history-2024.11"): ArtifactVersion(
            artifact="M",
            version="finance-history-2024.11",
            consumer="finance",
            contract_id=FINANCE_LEGACY_CONTRACT,
            expected_digest=digest(payloads["M/finance-report@2024.11"]),
            input_requirement=InputRequirement(
                contract_id=RAW_CONTRACT,
                artifact="M",
                version="finance-history-2024.11",
                expected_digest=digest(payloads["M/finance-input@2024.11"]),
            ),
            impact=(
                "2024.11 finance history loses its original input; only the "
                "current finance product remains readable"),
            note="readable product plus readable original input",
        ),
        ("M", "finance-history-2025.11"): ArtifactVersion(
            artifact="M",
            version="finance-history-2025.11",
            consumer="finance",
            contract_id=FINANCE_LEGACY_CONTRACT,
            expected_digest=digest(payloads["M/finance-report@2025.11"]),
            impact="2025.11 finance history cannot be rebuilt",
            note="history version inside retention",
        ),
        ("M", "finance-current-2026.12"): ArtifactVersion(
            artifact="M",
            version="finance-current-2026.12",
            consumer="finance",
            contract_id=FINANCE_CURRENT_CONTRACT,
            expected_digest=digest(payloads["M/finance-report@2026.12"]),
            impact="current finance product cannot be rebuilt",
            note="current product; opening it does not cover old versions",
        ),
        ("M", "quality-legacy-v1"): ArtifactVersion(
            artifact="M",
            version="quality-legacy-v1",
            consumer="quality",
            contract_id=QUALITY_LEGACY_CONTRACT,
            expected_digest=digest(payloads["M/quality-report@legacy-v1"]),
            impact=(
                "the on-call rota loses the old quality report it can still "
                "open"),
            note="old quality layout, old reader contract",
        ),
        ("M", "quality-current-2026.12"): ArtifactVersion(
            artifact="M",
            version="quality-current-2026.12",
            consumer="quality",
            contract_id=QUALITY_CURRENT_CONTRACT,
            expected_digest=digest(payloads["M/quality-report@2026.12"]),
            impact="current quality report cannot be rebuilt",
            note="current quality product",
        ),
        ("N", "daily-report-2026.12"): ArtifactVersion(
            artifact="N",
            version="daily-report-2026.12",
            consumer="daily-report",
            contract_id=DAILY_INPUT_CONTRACT,
            expected_digest=digest(payloads["N/daily-input@2026.12"]),
            output_required=False,
            input_requirement=InputRequirement(
                contract_id=DAILY_INPUT_CONTRACT,
                artifact="N",
                version="daily-report-2026.12",
                expected_digest=digest(payloads["N/daily-input@2026.12"]),
            ),
            impact=(
                "the daily report can only be re-run from the short-term "
                "original"),
            note="independent input archive exists",
        ),
    }

    finance_legacy = CopyMember(
        member_id="finance-legacy-bundle",
        artifact="M",
        version="finance-history-2024.11",
        path=write("M/finance-report@2024.11"),
        contract_id=FINANCE_LEGACY_CONTRACT,
        runtime=finance_history_runtime,
        state="complete",
        independent=True,
        input_path=write("M/finance-input@2024.11"),
        input_contract_id=RAW_CONTRACT,
    )
    finance_2025 = CopyMember(
        member_id="finance-2025-bundle",
        artifact="M",
        version="finance-history-2025.11",
        path=write("M/finance-report@2025.11"),
        contract_id=FINANCE_LEGACY_CONTRACT,
        runtime=finance_history_runtime,
        state="complete",
        independent=True,
    )
    finance_current = CopyMember(
        member_id="finance-current-bundle",
        artifact="M",
        version="finance-current-2026.12",
        path=write("M/finance-report@2026.12"),
        contract_id=FINANCE_CURRENT_CONTRACT,
        runtime=DEFAULT_RUNTIME,
        state="complete",
        independent=True,
    )
    quality_current = CopyMember(
        member_id="quality-current-bundle",
        artifact="M",
        version="quality-current-2026.12",
        path=write("M/quality-report@2026.12"),
        contract_id=QUALITY_CURRENT_CONTRACT,
        runtime=DEFAULT_RUNTIME,
        state="partial" if partial_quality else "complete",
        independent=True,
    )
    quality_legacy = CopyMember(
        member_id="quality-legacy-bundle",
        artifact="M",
        version="quality-legacy-v1",
        path=write("M/quality-report@legacy-v1"),
        contract_id=QUALITY_LEGACY_CONTRACT,
        runtime=quality_runtime,
        state="complete",
        independent=True,
    )
    quality_control = CopyMember(
        member_id="quality-same-name-control",
        artifact="M",
        version="quality-legacy-v1",
        path=write("M/quality-report@same-name-new-format"),
        contract_id=QUALITY_CURRENT_CONTRACT,
        runtime=LEGACY_RUNTIME,
        state="complete",
        independent=True,
        is_control=True,
        control_for="M",
        note=(
            "same-named file in the new format; kept as a negative control "
            "for the old reader contract"),
    )
    daily_input = CopyMember(
        member_id="daily-input-archive",
        artifact="N",
        version="daily-report-2026.12",
        path=write("N/daily-input@2026.12"),
        contract_id=DAILY_INPUT_CONTRACT,
        runtime=DEFAULT_RUNTIME,
        state="complete",
        independent=True,
        input_path=write("N/daily-input@2026.12"),
        input_contract_id=DAILY_INPUT_CONTRACT,
    )

    originals = (
        Original(
            original_id="M-original",
            size_bytes=4096,
            retention_until=date(2027, 6, 30),
            short_term=True,
            acks=(
                Ack("finance", "2026-12-12T02:10:00Z", "M-finance-ack"),
                Ack("quality", "2026-12-12T02:11:00Z", "M-quality-ack"),
            ),
            obligations=(
                Obligation(
                    "M", "finance-history-2024.11", date(2027, 6, 30),
                    impact=(
                        "2024.11 finance history loses its original input; "
                        "only the current finance product stays readable"),
                ),
                Obligation(
                    "M", "finance-history-2025.11", date(2027, 6, 30),
                    impact="2025.11 finance history cannot be rebuilt",
                ),
                Obligation(
                    "M", "finance-current-2026.12", date(2026, 12, 31),
                    impact="current finance product cannot be rebuilt",
                ),
                Obligation(
                    "M", "quality-legacy-v1", date(2027, 3, 31),
                    impact=(
                        "on-call cannot open the old quality report with the "
                        "old reader"),
                ),
                Obligation(
                    "M", "quality-current-2026.12", date(2026, 12, 31),
                    impact="current quality report cannot be rebuilt",
                ),
            ),
            description="original message M, retained only in the cabinet",
        ),
        Original(
            original_id="N-original",
            size_bytes=1024,
            retention_until=date(2026, 12, 31),
            short_term=True,
            acks=(
                Ack("daily-report", "2026-12-12T02:20:00Z", "N-daily-ack"),
            ),
            obligations=(
                Obligation(
                    "N", "daily-report-2026.12", date(2026, 12, 31),
                    impact=(
                        "the daily report can only be re-run while the "
                        "short-term original is retained"),
                ),
            ),
            description="original message N",
        ),
    )

    bundles = (
        CopyBundle(
            bundle_id="mixed-bundle",
            location="cabinet://mixed/M",
            members=(finance_legacy, quality_current),
        ),
        CopyBundle(
            bundle_id="finance-bundle",
            location="cabinet://finance/M",
            members=(finance_2025, finance_current),
        ),
        CopyBundle(
            bundle_id="quality-bundle",
            location="cabinet://quality/M",
            members=(quality_legacy, quality_control),
        ),
        CopyBundle(
            bundle_id="daily-bundle",
            location="cabinet://daily/N",
            members=(daily_input,),
        ),
    )

    return Scenario(
        name="personal-63118",
        description=(
            "Shorten short-term retention for originals M and N; only N may "
            "be released at the start."),
        as_of=AS_OF,
        default_runtime=DEFAULT_RUNTIME,
        contracts=CONTRACTS,
        versions=versions,
        originals=originals,
        bundles=bundles,
        source_path=root,
    )
