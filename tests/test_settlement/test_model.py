#  Copyright 2018-Present The CloudEvents Authors
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain a
#    copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

import json
from typing import Any

import pytest

from cloudevents.settlement.model import (
    EvidenceRecord,
    Manifest,
    Receipt,
    SourceGap,
    SourceRange,
    canonical_json,
    sign_payload,
    verify_signature,
)


def test_source_range_validation_and_span() -> None:
    span = SourceRange("source-a", 3, 7)
    assert span.span == 5
    assert span.contains(5)
    assert not span.contains(8)
    with pytest.raises(ValueError):
        SourceRange("source-a", 9, 1)


def test_canonical_json_is_deterministic() -> None:
    payload = {"b": 1, "a": [3, 1, 2], "c": {"z": 1, "y": 2}}
    assert canonical_json(payload) == canonical_json(json.loads(json.dumps(payload)))
    assert canonical_json(payload) == b'{"a":[3,1,2],"b":1,"c":{"y":2,"z":1}}'


def test_hmac_roundtrip_rejects_tampering() -> None:
    body = canonical_json({"x": 1})
    signature = sign_payload(body, b"secret")
    assert verify_signature(body, signature, b"secret")
    assert not verify_signature(body, signature, b"other")
    assert not verify_signature(canonical_json({"x": 2}), signature, b"secret")


def _manifest(**overrides: Any) -> Manifest:
    values = {
        "business_day": "2026-12-08",
        "version": 1,
        "sealed_at": "2026-12-09T00:10:00+00:00",
        "based_on_version": None,
        "sources": (SourceRange("source-a", 1, 4),),
        "gaps": (SourceGap("source-a", 5, 5),),
        "receipts": (Receipt("source-a", 4, 4, "e4", "2026-12-09T00:09:00+00:00"),),
        "valid_count": 4,
        "revision_count": 1,
        "duplicate_skips": 0,
        "statistics": {"valid_count": 4, "total_qty": 40},
        "snapshot_checks": ("full-replay", "source-a:5"),
        "carried_statistics": None,
        "evidence": (EvidenceRecord("e1", "source-a", 1, "t", "h1", "now", True),),
        "event_digest": "digest",
        "receipts_digest": "receipt-digest",
        "previous_manifest_digest": None,
    }
    values.update(overrides)
    return Manifest(**values)


def test_manifest_sign_verify_and_json_roundtrip() -> None:
    signed = _manifest().sign(b"secret")
    assert signed.verify(b"secret")
    restored = Manifest.from_dict(json.loads(signed.to_json()))
    assert restored.digest() == signed.digest()
    assert restored.verify(b"secret")
    assert restored.gaps == (SourceGap("source-a", 5, 5),)


def test_manifest_signature_fails_after_tampering() -> None:
    signed = _manifest().sign(b"secret")
    tampered = Manifest(**{**signed.__dict__, "valid_count": signed.valid_count + 1})
    assert not tampered.verify(b"secret")
    assert tampered.digest() != signed.digest()
