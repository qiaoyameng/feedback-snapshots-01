# Copyright 2026-present MongoDB, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Regression tests for BSON value provenance (data lineage)."""

from __future__ import annotations

import base64
import datetime
import json
import subprocess
import sys
import unittest
import uuid

sys.path[0:0] = [""]

from bson import (
    Binary,
    ByteRange,
    Code,
    CodecOptions,
    DBRef,
    Decimal128,
    Int64,
    MaxKey,
    MinKey,
    ObjectId,
    Regex,
    Timestamp,
    decode,
    decode_all,
    decode_provenance,
    diff_archives,
    encode,
    has_c,
    same_display_groups,
)
from bson.binary import STANDARD
from bson.codec_options import TypeDecoder, TypeRegistry
from bson.errors import InvalidBSON
from bson.raw_bson import RawBSONDocument
from test import UnitTest

_OID = ObjectId("556df68b6e32ab21a95e0785")


class _BinaryAsText(TypeDecoder):
    """Decode subtype-0 binary payloads as UTF-8 text."""

    bson_type = bytes

    def transform_bson(self, value: bytes) -> str:
        return value.decode("utf-8")


class _StrippedBinaryAsText(TypeDecoder):
    """Decode binary payloads as stripped text, hiding trailing-space changes."""

    bson_type = bytes

    def transform_bson(self, value: bytes) -> str:
        return value.decode("utf-8").strip()


def _all_types_document() -> dict:
    return {
        "_id": _OID,
        "double": 1.5,
        "string": "Q7",
        "embedded": {"k": 2},
        "array": [1, "two", b"x", {"deep": Int64(9)}],
        "binary": Binary(b"abc", 0),
        "old_binary": Binary(b"inner", 2),
        "boolean": True,
        "datetime": datetime.datetime(2020, 1, 1),
        "null": None,
        "regex": Regex("^a", "i"),
        "dbref": DBRef("coll", 7, "db"),
        "code": Code("return 1"),
        "code_w_scope": Code("return x", {"x": 1}),
        "int32": 5,
        "int64": Int64(2**40),
        "timestamp": Timestamp(5, 6),
        "decimal128": Decimal128("1.25"),
        "min_key": MinKey(),
        "max_key": MaxKey(),
        "uuid": uuid.UUID("12345678-1234-5678-1234-567812345678"),
    }


_ALL_TYPES_OPTIONS = CodecOptions(uuid_representation=STANDARD)


def _expected_display(decoded: object, path: tuple[str | int, ...]) -> object:
    """Walk ``path`` through an ordinary decode, honoring DBRef/Code reshaping."""
    current = decoded
    for part in path:
        if isinstance(current, DBRef) and part in ("$ref", "$id", "$db"):
            attribute = {"$ref": "collection", "$id": "id", "$db": "database"}[part]
            current = getattr(current, attribute)
        elif isinstance(current, Code) and part == "scope":
            current = current.scope
        else:
            current = current[part]  # type: ignore[index]
    return current


def _serialize(registries):
    return [
        [
            list(record.path),
            record.bson_type,
            record.subtype,
            list(record.element_range),
            list(record.value_range),
        ]
        for registry in registries
        for record in registry.records
    ]


class TestProvenanceRecords(UnitTest):
    def test_ranges_cover_real_bytes(self):
        raw = encode(_all_types_document(), codec_options=_ALL_TYPES_OPTIONS)
        registry = decode_provenance(raw, _ALL_TYPES_OPTIONS)[0]
        self.assertEqual(registry.document_range, ByteRange(0, len(raw)))
        for record in registry.records:
            self.assertTrue(0 <= record.element_range.start < record.element_range.end <= len(raw))
            self.assertTrue(
                record.element_range.start
                <= record.value_range.start
                <= record.value_range.end
                <= record.element_range.end
            )
            self.assertEqual(raw[record.element_range.start], record.bson_type)
            self.assertEqual(
                registry.element_bytes(record),
                raw[record.element_range.start : record.element_range.end],
            )
            self.assertEqual(
                registry.value_bytes(record),
                raw[record.value_range.start : record.value_range.end],
            )

    def test_display_matches_ordinary_decode(self):
        document = _all_types_document()
        raw = encode(document, codec_options=_ALL_TYPES_OPTIONS)
        decoded = decode(raw, codec_options=_ALL_TYPES_OPTIONS)
        registry = decode_provenance(raw, _ALL_TYPES_OPTIONS)[0]
        for record in registry.records:
            self.assertEqual(_expected_display(decoded, record.path), record.display, record.path)

    def test_value_ranges_for_key_types(self):
        raw = encode(_all_types_document(), codec_options=_ALL_TYPES_OPTIONS)
        registry = decode_provenance(raw, _ALL_TYPES_OPTIONS)[0]
        self.assertEqual(registry.value_bytes(registry.for_path(("string",))[0]), b"Q7")
        self.assertEqual(registry.value_bytes(registry.for_path(("binary",))[0]), b"abc")
        old_binary = registry.for_path(("old_binary",))[0]
        self.assertEqual(old_binary.subtype, 2)
        self.assertEqual(registry.value_bytes(old_binary), b"inner")
        self.assertEqual(registry.value_bytes(registry.for_path(("array", 2))[0]), b"x")
        self.assertEqual(registry.for_path(("array", 0))[0].bson_type_name, "int32")
        uuid_record = registry.for_path(("uuid",))[0]
        self.assertEqual(uuid_record.bson_type_name, "binary")
        self.assertEqual(uuid_record.subtype, 4)
        scope_record = registry.for_path(("code_w_scope", "scope", "x"))[0]
        self.assertEqual(scope_record.display, 1)
        self.assertEqual(scope_record.bson_type_name, "int32")

    def test_deprecated_symbol_and_undefined(self):
        # size + type 0x0e + "sym\0" + strlen + "Q7\0" + eoo
        symbol_document = b"\x11\x00\x00\x00\x0esym\x00\x03\x00\x00\x00Q7\x00\x00"
        symbol_registry = decode_provenance(symbol_document)[0]
        symbol_record = symbol_registry.for_path(("sym",))[0]
        self.assertEqual(symbol_record.bson_type_name, "symbol")
        self.assertEqual(symbol_record.display, "Q7")
        self.assertEqual(symbol_registry.value_bytes(symbol_record), b"Q7")

        undefined_document = b"\x0a\x00\x00\x00\x06und\x00\x00"
        undefined_record = decode_provenance(undefined_document)[0].for_path(("und",))[0]
        self.assertEqual(undefined_record.bson_type_name, "undefined")
        self.assertEqual(undefined_record.value_range.size, 0)
        self.assertIsNone(undefined_record.display)

    def test_same_display_groups_are_distinguishable(self):
        options = CodecOptions(type_registry=TypeRegistry([_BinaryAsText()]))
        stream = encode({"_id": "roll-1", "device": "Q7"}) + encode(
            {"_id": "roll-2", "envelope": {"payload": b"Q7"}, "label": "Q7"}
        )
        first, second = decode_provenance(stream, options)
        self.assertEqual(first.same_display_groups(), {})

        groups = second.same_display_groups()
        self.assertEqual(set(groups), {"'Q7'"})
        paths = {record.path for record in groups["'Q7'"]}
        self.assertEqual(paths, {("envelope", "payload"), ("label",)})
        binary_record = second.for_path(("envelope", "payload"))[0]
        string_record = second.for_path(("label",))[0]
        self.assertEqual(binary_record.bson_type_name, "binary")
        self.assertEqual(binary_record.subtype, 0)
        self.assertEqual(string_record.bson_type_name, "string")
        self.assertIsNone(string_record.subtype)
        self.assertNotEqual(binary_record.value_range, string_record.value_range)
        self.assertEqual(second.value_bytes(binary_record), b"Q7")
        self.assertEqual(second.value_bytes(string_record), b"Q7")
        self.assertEqual({record.display for record in groups["'Q7'"]}, {"Q7"})

    def test_ranges_stable_across_codec_options(self):
        options = CodecOptions(type_registry=TypeRegistry([_BinaryAsText()]))
        stream = encode({"_id": 1, "payload": b"Q7", "label": "Q7"})
        with_decoder = decode_provenance(stream, options)[0]
        without_decoder = decode_provenance(stream)[0]
        self.assertEqual(
            [record.value_range for record in with_decoder.records],
            [record.value_range for record in without_decoder.records],
        )
        self.assertEqual(
            [record.element_range for record in with_decoder.records],
            [record.element_range for record in without_decoder.records],
        )
        self.assertNotEqual(with_decoder.codec_signature, without_decoder.codec_signature)
        self.assertEqual(with_decoder.for_path(("payload",))[0].display, "Q7")
        self.assertEqual(without_decoder.for_path(("payload",))[0].display, b"Q7")

    def test_ordinary_decode_output_is_unchanged(self):
        options = CodecOptions(type_registry=TypeRegistry([_BinaryAsText()]))
        stream = encode({"_id": "roll-1", "device": "Q7"}) + encode(
            {"_id": "roll-2", "envelope": {"payload": b"Q7"}, "label": "Q7"}
        )
        before = decode_all(stream, options)
        decode_provenance(stream, options)
        self.assertEqual(before, decode_all(stream, options))

    def test_source_buffer_is_not_mutated(self):
        options = CodecOptions(type_registry=TypeRegistry([_BinaryAsText()]))
        stream = bytearray(encode({"_id": 1, "payload": b"Q7"}))
        snapshot = bytes(stream)
        decode_provenance(stream, options)
        self.assertEqual(bytes(stream), snapshot)

    def test_multi_document_stream_offsets(self):
        first = encode({"_id": "a"})
        second = encode({"_id": "b"})
        third = encode({"_id": "c"})
        stream = first + second + third
        boundaries = [0, len(first), len(first) + len(second), len(stream)]
        expected_ranges = [
            ByteRange(boundaries[index], boundaries[index + 1]) for index in range(3)
        ]
        registries = decode_provenance(stream)
        self.assertEqual([registry.document_id for registry in registries], ["a", "b", "c"])
        self.assertEqual([registry.document_index for registry in registries], [0, 1, 2])
        self.assertEqual([registry.document_range for registry in registries], expected_ranges)
        for registry in registries:
            self.assertEqual(
                registry.source,
                stream[registry.document_range.start : registry.document_range.end],
            )

    def test_at_offset_and_with_display(self):
        raw = encode({"_id": 1, "label": "Q7", "other": "Q7"})
        registry = decode_provenance(raw)[0]
        label_record = registry.for_path(("label",))[0]
        self.assertEqual(registry.at_offset(label_record.value_range.start).path, ("label",))
        self.assertIsNone(registry.at_offset(0))
        self.assertEqual(
            {record.path for record in registry.with_display("Q7")},
            {("label",), ("other",)},
        )

    def test_raw_bson_document_class(self):
        options = CodecOptions(document_class=RawBSONDocument)
        raw = encode({"_id": 1, "embedded": {"k": b"Q7"}})
        registry = decode_provenance(raw, options)[0]
        self.assertEqual(registry.for_path(("embedded", "k"))[0].display, b"Q7")

    def test_empty_stream_and_errors(self):
        self.assertEqual(decode_provenance(b""), [])
        with self.assertRaises(InvalidBSON):
            decode_provenance(encode({"_id": 1})[:-2])
        with self.assertRaisesRegex(TypeError, "codec_options"):
            decode_provenance(
                encode({"_id": 1}),
                codec_options=object(),  # type: ignore[arg-type]
            )


class TestCrossDocumentManifest(UnitTest):
    def _two_rolls(self):
        options = CodecOptions(type_registry=TypeRegistry([_BinaryAsText()]))
        stream = encode({"_id": "roll-1", "device": "Q7"}) + encode(
            {"_id": "roll-2", "envelope": {"payload": b"Q7"}, "label": "Q7"}
        )
        return options, stream

    def test_manifest_chains_three_equal_looking_sites(self):
        options, stream = self._two_rolls()
        groups = same_display_groups(decode_provenance(stream, options))
        self.assertEqual(set(groups), {"'Q7'"})
        links = groups["'Q7'"]
        self.assertEqual(len(links), 3)
        self.assertEqual(
            {(link.registry.document_id, link.record.path) for link in links},
            {
                ("roll-1", ("device",)),
                ("roll-2", ("envelope", "payload")),
                ("roll-2", ("label",)),
            },
        )
        self.assertEqual({link.origin for link in links}, {link.origin for link in links})
        self.assertEqual({link.record.bson_type_name for link in links}, {"string", "binary"})
        self.assertEqual({link.raw_value for link in links}, {b"Q7"})

    def test_manifest_distinguishes_documents_even_with_shared_paths(self):
        # The same field path in two documents with identical raw bytes is
        # still two distinct origins (different documents/ranges).
        stream = encode({"_id": "a", "v": "Q7"}) + encode({"_id": "b", "v": "Q7"})
        groups = same_display_groups(decode_provenance(stream))
        links = groups["'Q7'"]
        self.assertEqual({link.registry.document_id for link in links}, {"a", "b"})
        self.assertEqual(
            {link.registry.document_range for link in links},
            {
                ByteRange(0, len(encode({"_id": "a", "v": "Q7"}))),
                ByteRange(
                    len(encode({"_id": "a", "v": "Q7"})),
                    len(stream),
                ),
            },
        )

    def test_no_false_agreement_when_values_differ(self):
        stream = encode({"_id": 1, "a": "Q7"}) + encode({"_id": 2, "b": "Q8"})
        self.assertEqual(same_display_groups(decode_provenance(stream)), {})


class TestProvenanceDiff(UnitTest):
    def _rolls(self):
        options = CodecOptions(type_registry=TypeRegistry([_StrippedBinaryAsText()]))
        old_stream = encode({"_id": "roll-1", "device": "Q7"}) + encode(
            {"_id": "roll-2", "envelope": {"payload": b"Q7"}, "label": "Q7"}
        )
        new_stream = encode({"_id": "roll-1", "device": "Q7"}) + encode(
            {"_id": "roll-2", "envelope": {"payload": b"Q7  "}, "label": "Q7"}
        )
        return options, old_stream, new_stream

    def test_correction_changes_only_affected_links(self):
        options, old_stream, new_stream = self._rolls()
        old_registries = decode_provenance(old_stream, options)
        new_registries = decode_provenance(new_stream, options)
        diffs = diff_archives(old_registries, new_registries)
        self.assertEqual(list(diffs), ["roll-2"])

        diff = diffs["roll-2"]
        changed_paths = {link.path for link in diff.changed}
        self.assertIn(("envelope", "payload"), changed_paths)
        self.assertNotIn(("label",), changed_paths)
        unchanged_paths = {record.path for record in diff.unchanged}
        self.assertIn(("label",), unchanged_paths)
        self.assertIn(("_id",), unchanged_paths)

        link = next(changed for changed in diff.changed if changed.path == ("envelope", "payload"))
        # The raw value changed while its displayed text did not.
        self.assertEqual(link.old.display, link.new.display)
        self.assertEqual(link.new.display, "Q7")
        self.assertEqual(old_registries[1].value_bytes(link.old), b"Q7")
        self.assertEqual(new_registries[1].value_bytes(link.new), b"Q7  ")
        self.assertNotEqual(link.old_range, link.new_range)

    def test_preserved_links_are_bidirectionally_queryable(self):
        options, old_stream, new_stream = self._rolls()
        diff = diff_archives(
            decode_provenance(old_stream, options),
            decode_provenance(new_stream, options),
        )["roll-2"]
        self.assertEqual(diff.record_for(("label",), "old").display, "Q7")
        self.assertEqual(diff.record_for(("label",), "new").display, "Q7")
        payload_link = next(link for link in diff.changed if link.path == ("envelope", "payload"))
        self.assertEqual(
            diff.record_for(("envelope", "payload"), "old").value_range,
            payload_link.old_range,
        )
        self.assertEqual(
            diff.record_for(("envelope", "payload"), "new").value_range,
            payload_link.new_range,
        )
        self.assertIsNone(diff.record_for(("does", "not", "exist"), "old"))
        with self.assertRaisesRegex(ValueError, "old.*new"):
            diff.record_for(("label",), "future")

    def test_verification_is_bounded_by_affected_documents(self):
        old_stream = b"".join(
            encode({"_id": index, "meta": {"v": b"x" * 8}, "n": index}) for index in range(1000)
        )
        new_stream = b"".join(
            encode(
                {
                    "_id": index,
                    "meta": {"v": (b"y" if index == 500 else b"x") * 8},
                    "n": index,
                }
            )
            for index in range(1000)
        )
        diffs = diff_archives(decode_provenance(old_stream), decode_provenance(new_stream))
        self.assertEqual(list(diffs), [500])
        diff = diffs[500]
        self.assertEqual(
            {link.path for link in diff.changed},
            {("meta",), ("meta", "v")},
        )
        # Only the corrected leaf payload counts; the container and the other
        # 999 documents contribute nothing.
        self.assertEqual(diff.verification_byte_count, 8)
        self.assertEqual(diff.affected_paths, {("meta",), ("meta", "v")})

    def test_offset_shift_still_pairs_by_id(self):
        old_stream = encode({"_id": "a", "v": "x"}) + encode({"_id": "b", "v": b"01"})
        new_stream = encode({"_id": "a", "v": "longer-value"}) + encode({"_id": "b", "v": b"01"})
        diffs = diff_archives(decode_provenance(old_stream), decode_provenance(new_stream))
        self.assertEqual(set(diffs), {"a"})
        old_second = decode_provenance(old_stream)[1]
        new_second = decode_provenance(new_stream)[1]
        self.assertNotEqual(old_second.document_range.start, new_second.document_range.start)
        self.assertEqual(
            old_second.for_path(("v",))[0].value_range,
            new_second.for_path(("v",))[0].value_range,
        )

    def test_unchanged_field_offset_shift_is_version_correct(self):
        # An earlier field changes length, shifting the later unchanged
        # field's offset without changing its raw value. Both directions of
        # the preserved link must resolve to version-correct ranges.
        old_stream = encode({"_id": "d", "early": "ab", "later": "Q7"})
        new_stream = encode({"_id": "d", "early": "abcdefgh", "later": "Q7"})
        old_registry = decode_provenance(old_stream)[0]
        new_registry = decode_provenance(new_stream)[0]
        diff = old_registry.diff(new_registry)
        self.assertNotIn(("later",), {link.path for link in diff.changed})

        old_record = diff.record_for(("later",), "old")
        new_record = diff.record_for(("later",), "new")
        assert old_record is not None
        assert new_record is not None
        self.assertEqual(old_record.value_range, old_registry.for_path(("later",))[0].value_range)
        self.assertEqual(new_record.value_range, new_registry.for_path(("later",))[0].value_range)
        self.assertNotEqual(old_record.value_range, new_record.value_range)
        self.assertEqual(old_registry.value_bytes(old_record), b"Q7")
        self.assertEqual(new_registry.value_bytes(new_record), b"Q7")

    def test_added_and_removed_documents(self):
        old_stream = encode({"_id": "a", "v": 1})
        new_stream = encode({"_id": "a", "v": 1}) + encode({"_id": "b", "v": 2})
        diffs = diff_archives(decode_provenance(old_stream), decode_provenance(new_stream))
        self.assertEqual(list(diffs), ["b"])
        self.assertEqual({record.path for record in diffs["b"].added}, {("_id",), ("v",)})
        self.assertEqual(diffs["b"].changed, [])

        reverse = diff_archives(decode_provenance(new_stream), decode_provenance(old_stream))
        self.assertEqual({record.path for record in reverse["b"].removed}, {("_id",), ("v",)})

    def test_index_fallback_without_ids(self):
        old_stream = encode({"v": 1})
        new_stream = encode({"v": 2})
        diffs = diff_archives(decode_provenance(old_stream), decode_provenance(new_stream))
        self.assertEqual(list(diffs), [0])
        self.assertEqual(diffs[0].changed[0].path, ("v",))

    def test_signature_mismatch_rejected(self):
        text_options = CodecOptions(type_registry=TypeRegistry([_BinaryAsText()]))
        old = decode_provenance(encode({"_id": 1, "v": b"Q7"}))[0]
        new = decode_provenance(encode({"_id": 1, "v": b"Q7"}), text_options)[0]
        with self.assertRaisesRegex(ValueError, "different codec options"):
            old.diff(new)


# Decodes the bytes fed on stdin with the C extension disabled and prints the
# recorded lineage ranges as JSON.
_PURE_PYTHON_CHILD = """
import base64
import json
import sys
from importlib.abc import MetaPathFinder

class BlockCBson(MetaPathFinder):
    def find_spec(self, name, path, target=None):
        if name == "bson._cbson":
            raise ImportError("C extension disabled for this run")
        return None

sys.meta_path.insert(0, BlockCBson())
import bson
from bson import CodecOptions, decode_provenance
from bson.binary import STANDARD

stream = base64.b64decode(sys.stdin.read())
registries = decode_provenance(
    stream, CodecOptions(uuid_representation=STANDARD)
)
print(json.dumps({"has_c": bson.has_c(), "records": [
    [list(r.path), r.bson_type, r.subtype, list(r.element_range),
     list(r.value_range)]
    for registry in registries for r in registry.records
]}))
"""


class TestProvenanceBuildParity(UnitTest):
    @unittest.skipUnless(has_c(), "parity check needs the C extension enabled")
    def test_ranges_identical_with_and_without_c_extension(self):
        stream = encode(_all_types_document(), codec_options=_ALL_TYPES_OPTIONS) + encode(
            {"_id": 2, "s": "Q7"}
        )
        expected = _serialize(decode_provenance(stream, _ALL_TYPES_OPTIONS))

        result = subprocess.run(
            [sys.executable, "-c", _PURE_PYTHON_CHILD],
            input=base64.b64encode(stream).decode(),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertFalse(payload["has_c"])
        self.assertEqual(payload["records"], expected)


if __name__ == "__main__":
    unittest.main()
