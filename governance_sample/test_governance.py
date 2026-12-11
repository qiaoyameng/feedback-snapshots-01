"""治理样件的可运行复验测试。

运行：
    pytest governance_sample -v
"""

from __future__ import annotations

import json

import pytest

from governance_sample.build_sample import (
    BATCH_AZ,
    BATCH_B,
    BATCH_OTHER,
    CONTRACT_PB,
    CONTRACT_PC,
    EDITION_1,
    EDITION_2,
    build_bundle,
    build_work_orders,
)
from governance_sample.contract import (
    AttachmentVerdict,
    BareLegacyArchive,
    CertificatePage,
    DossierStatus,
    EvidenceNotAvailable,
    LegacyView,
    Role,
    StructuredView,
    UnitEvidence,
    build_dossier,
    evaluate_attachment,
    legacy_payload_bytes,
    to_legacy_array,
    to_structured_dict,
)


@pytest.fixture(scope="module")
def bundle():
    return build_bundle()


# ---------------------------------------------------------------------------
# 首版成品与固定事实
# ---------------------------------------------------------------------------


def test_first_edition_legacy_array_shape(bundle):
    array = to_legacy_array(bundle.edition1)
    assert array == [
        ["A", 3.0],
        ["Z", 0.0],
        ["B", "03"],
        ["C", "03"],
    ]
    for row in array:
        assert len(row) == 2


def test_first_edition_totals_and_counts(bundle):
    assert bundle.edition1.weight_total() == {"kg": 3.0}
    assert bundle.edition1.metric_voucher_count() == 2


def test_zero_value_z_is_confirmed_kg_measurement(bundle):
    z = bundle.edition1.document("Z")
    assert z.numeric == 0.0
    assert z.unit == "kg"
    assert z.role is Role.MEASUREMENT
    assert z.weight_included is True


def test_b_and_c_are_independent_contracts_and_pending(bundle):
    b = bundle.edition1.document("B")
    c = bundle.edition1.document("C")
    assert b.raw_value == c.raw_value == "03"
    assert b.contract_id == CONTRACT_PB
    assert c.contract_id == CONTRACT_PC
    assert b.contract_id != c.contract_id
    assert b.role is Role.PENDING and c.role is Role.PENDING
    assert b.pending_reason and c.pending_reason
    assert b.weight_included is False and c.weight_included is False


def test_every_document_carries_recheckable_fields(bundle):
    for document in bundle.edition1.documents:
        assert document.raw_value
        assert document.contract_id
        assert document.imprint_date
        assert isinstance(document.weight_included, bool)
        if document.role is Role.PENDING:
            assert document.unit is None
            assert document.pending_reason
        else:
            assert document.unit


def test_structured_payload_is_plain_json(bundle):
    payload = to_structured_dict(bundle.edition1)
    restored = json.loads(json.dumps(payload, ensure_ascii=False))
    assert restored["documents"]["A"]["unit"] == "kg"
    assert restored["documents"]["B"]["role"] == "pending"
    assert restored["documents"]["B"]["unit"] is None


# ---------------------------------------------------------------------------
# 旧数组读者的能力边界
# ---------------------------------------------------------------------------


def test_legacy_reader_only_sees_two_slots(bundle):
    view = LegacyView.open(to_legacy_array(bundle.edition1), EDITION_1)
    assert view.slot("A") == ["A", 3.0]
    assert view.slot("B") == ["B", "03"]
    with pytest.raises(EvidenceNotAvailable):
        view.unit("A")


def test_legacy_bytes_identical_across_editions(bundle):
    assert legacy_payload_bytes(bundle.edition1) == legacy_payload_bytes(
        bundle.edition2
    )


def test_legacy_recheck_with_store_attributes_evidence_to_handover(bundle):
    view = LegacyView.open(to_legacy_array(bundle.edition2), EDITION_2)
    result_a = view.recheck("A", bundle.store)
    assert result_a.unit == "kg"
    assert result_a.unit_evidence is UnitEvidence.CONFIRMED
    assert result_a.usable_for_metric_voucher is True
    assert any("交接材料回查" in reason for reason in result_a.reasons)

    result_c = view.recheck("C", bundle.store)
    assert result_c.unit is None
    assert result_c.unit_evidence is UnitEvidence.PENDING
    assert result_c.usable_for_metric_voucher is False


def test_bare_legacy_archive_cannot_claim_unit_or_batch(bundle):
    archive = BareLegacyArchive(legacy_payload_bytes(bundle.edition2))
    result = archive.recheck("A")
    assert result.openable is True
    assert result.legacy_slot == 3.0
    assert result.unit_evidence is UnitEvidence.ABSENT
    assert result.role_confirmed is False
    assert result.usable_for_metric_voucher is False
    assert any("无任何原交接材料" in reason for reason in result.reasons)

    result_b = archive.recheck("B")
    assert result_b.role is Role.PENDING
    assert result_b.batch_id is None


# ---------------------------------------------------------------------------
# 结构化字典读者回查
# ---------------------------------------------------------------------------


def test_structured_reader_recheck_first_edition(bundle):
    view = StructuredView.open(to_structured_dict(bundle.edition1))
    result_a = view.recheck("A", bundle.store)
    assert result_a.unit == "kg"
    assert result_a.role is Role.MEASUREMENT
    assert result_a.usable_for_metric_voucher is True

    result_b = view.recheck("B", bundle.store)
    assert result_b.role is Role.PENDING
    assert result_b.role_confirmed is False
    assert result_b.usable_for_metric_voucher is False


def test_structured_reader_recheck_second_edition(bundle):
    view = StructuredView.open(to_structured_dict(bundle.edition2))
    result_b = view.recheck("B", bundle.store)
    assert result_b.role is Role.BATCH_NUMBER
    assert result_b.role_confirmed is True
    assert result_b.batch_id == BATCH_B
    assert result_b.unit is None
    assert result_b.usable_for_metric_voucher is False
    assert any("批号" in reason for reason in result_b.reasons)

    result_c = view.recheck("C", bundle.store)
    assert result_c.role is Role.PENDING
    assert result_c.role_confirmed is False


# ---------------------------------------------------------------------------
# 第二版补签的不变量
# ---------------------------------------------------------------------------


def test_second_edition_preserves_totals_and_history(bundle):
    assert bundle.edition2.weight_total() == {"kg": 3.0}
    assert bundle.edition2.metric_voucher_count() == 2

    b_new = bundle.edition2.document("B")
    assert b_new.role is Role.BATCH_NUMBER
    assert b_new.raw_value == "03"
    assert b_new.batch_id == BATCH_B
    assert b_new.weight_included is False

    assert bundle.edition2.document("C").role is Role.PENDING
    assert bundle.edition1.document("B").role is Role.PENDING
    assert bundle.edition1.document("B").batch_id is None


def test_other_supplier_archive_unchanged_after_contract_completion(bundle):
    before = bundle.edition1.document("A")
    after = bundle.edition2.document("A")
    assert before == after
    assert bundle.edition2.document("Z") == bundle.edition1.document("Z")
    assert bundle.edition2.weight_total() == bundle.edition1.weight_total()


def test_only_b_source_document_was_reread(bundle):
    assert bundle.reader.read_count() == 1
    assert bundle.reader.read_count("B") == 1
    for doc_id in ("A", "Z", "C"):
        assert bundle.reader.read_count(doc_id) == 0


# ---------------------------------------------------------------------------
# 出口允许附单三种出件
# ---------------------------------------------------------------------------


def test_attachment_three_outcomes(bundle):
    no_attachment, wrong, matched = bundle.attachments

    review_none = evaluate_attachment(bundle.edition2, no_attachment)
    assert review_none.verdict is AttachmentVerdict.NO_ATTACHMENT
    assert review_none.archive_role is None
    assert review_none.legacy_shape_available is True

    review_wrong = evaluate_attachment(bundle.edition2, wrong)
    assert review_wrong.verdict is AttachmentVerdict.ATTACHED_WRONG_DOC
    assert review_wrong.archive_role is None
    assert "批号" in review_wrong.reasons[0]

    review_matched = evaluate_attachment(bundle.edition2, matched)
    assert review_matched.verdict is AttachmentVerdict.ATTACHED_MATCHED
    assert review_matched.archive_role is Role.MEASUREMENT
    assert review_matched.archive_unit == "kg"


def test_matched_attachment_on_b_archives_batch_role(bundle):
    attachment = type(bundle.attachments[2])(
        attachment_id="ATT-B-1",
        claimed_doc_id="B",
        batch_id=BATCH_B,
        imprint_date=bundle.edition2.document("B").imprint_date,
        numeric=None,
        unit=None,
        raw_value="03",
    )
    review = evaluate_attachment(bundle.edition2, attachment)
    assert review.verdict is AttachmentVerdict.ATTACHED_MATCHED
    assert review.archive_role is Role.BATCH_NUMBER
    assert review.archive_unit is None


# ---------------------------------------------------------------------------
# 审计方限页复验卷
# ---------------------------------------------------------------------------


def test_work_orders_share_identical_legacy_bytes(bundle):
    payloads = {receipt.legacy_bytes for receipt in bundle.dossiers.values()}
    assert len(payloads) == 1


def test_dossier_work_order_1_over_capacity(bundle):
    receipt = bundle.dossiers["WO-1"]
    assert receipt.status is DossierStatus.OVER_CAPACITY
    assert receipt.pages_offered == 3
    assert receipt.pages_attached == 2
    assert receipt.confirmable_docs == ("A", "Z")
    assert all(entry.accepted for entry in receipt.entries)


def test_dossier_work_order_2_complete_with_cosigned_page(bundle):
    receipt = bundle.dossiers["WO-2"]
    assert receipt.status is DossierStatus.COMPLETE
    assert receipt.pages_offered == 2
    assert receipt.pages_attached == 2
    assert set(receipt.confirmable_docs) == {"A", "Z", "B"}
    cosigned = next(entry for entry in receipt.entries if entry.page_id == "page-1")
    assert cosigned.doc_ids == ("Z", "B")
    assert cosigned.accepted is True


def test_dossier_work_order_3_batch_mismatch(bundle):
    receipt = bundle.dossiers["WO-3"]
    assert receipt.status is DossierStatus.BATCH_MISMATCH
    assert receipt.pages_offered == 1
    assert receipt.confirmable_docs == ()
    assert any("批次对应失败" in note for note in receipt.reasons)
    lookalike = receipt.entries[0]
    assert lookalike.accepted is False


def test_historical_edition_still_shows_unsigned_batch(bundle):
    pages = build_work_orders()["WO-2"]
    receipt = build_dossier(bundle.edition1, "WO-2-historical", pages, capacity=2)
    assert receipt.status is DossierStatus.BATCH_MISMATCH
    assert receipt.entries[0].accepted is False
    assert "待核" in receipt.entries[0].note


# ---------------------------------------------------------------------------
# 十万条同形记录
# ---------------------------------------------------------------------------


def test_bulk_reread_only_b_and_history_remains_lookupable(bundle):
    assert len(bundle.bulk_edition1.documents) == 100_002
    assert bundle.bulk_reader.read_count() == 1
    assert bundle.bulk_reader.read_count("B") == 1

    assert bundle.bulk_edition1.weight_total() == {"kg": 3.0}
    assert bundle.bulk_edition2.weight_total() == {"kg": 3.0}

    assert bundle.bulk_edition1.document("B").role is Role.PENDING
    assert bundle.bulk_edition2.document("B").role is Role.BATCH_NUMBER
    assert bundle.bulk_edition2.document("B").batch_id == BATCH_B
    assert bundle.bulk_edition2.document("S000001").role is Role.PENDING

    historical_a = bundle.bulk_edition1.document("A")
    assert (historical_a.numeric, historical_a.unit) == (3.0, "kg")


def test_bulk_legacy_arrays_remain_same_shape(bundle):
    sample = to_legacy_array(bundle.bulk_edition1)
    assert sample[:2] == [["A", 3.0], ["Z", 0.0]]
    assert sample[2] == ["B", "03"]
    assert legacy_payload_bytes(bundle.bulk_edition1) is not None
