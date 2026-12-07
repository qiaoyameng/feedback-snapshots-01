import json

import pytest

import fsspec
from fsspec.partition import (
    GLOBAL_REGION,
    PENDING,
    Attribution,
    Expansion,
    ManifestError,
    PartitionManifest,
    ReceiptBook,
    ReceiptLine,
    ReceiptLineError,
    SnapshotConflict,
    build_manifest,
    expand_directory,
    read_manifest,
    write_manifest,
)


@pytest.fixture
def store():
    fs = fsspec.filesystem("memory")
    fs.store.clear()
    fs.pseudo_dirs.clear()
    fs.pseudo_dirs.append("")
    try:
        yield fs
    finally:
        fs.store.clear()
        fs.pseudo_dirs.clear()
        fs.pseudo_dirs.append("")


def put(fs, paths, data=b"same-bytes"):
    for path in paths:
        fs.pipe_file(path, data)


def line(path, receipt, original, revision, region=None, declared=None):
    item = {
        "path": path,
        "receipt": receipt,
        "original": original,
        "revision": revision,
    }
    if region is not None:
        item["region"] = region
    if declared is not None:
        item["region_declared"] = declared
    return item


def test_three_paths_make_two_facts(store):
    """Legacy + explicit GLOBAL + a receipt copy: three paths, two facts."""
    put(
        store,
        [
            "/legacy/t1@v1.csv",
            "/new/GLOBAL/t1@v1.csv",
            "/copy/t1@v1.csv",
        ],
    )
    book = ReceiptBook(
        [
            line("/legacy/t1@v1.csv", "R-LEGACY", "t1", "v1", declared=False),
            line("/new/GLOBAL/t1@v1.csv", "R-GLOBAL", "t1", "v1", region="GLOBAL"),
            line("/copy/t1@v1.csv", "R-GLOBAL", "t1", "v1", region="GLOBAL"),
        ]
    )

    legacy = expand_directory("/legacy", fs=store, receipts=book, layout="legacy")
    new = expand_directory(
        "/new", fs=store, receipts=book, region_names=["North", "South"], layout="new"
    )
    copy = expand_directory("/copy", fs=store, receipts=book, layout="legacy")

    assert len(legacy.facts) == 1
    assert legacy.facts[0].attribution == Attribution.OMITTED
    assert legacy.facts[0].partition == GLOBAL_REGION

    assert len(new.facts) == 1
    assert new.facts[0].attribution == Attribution.GLOBAL

    manifest = PartitionManifest()
    for expansion in (legacy, new, copy):
        manifest.append(expansion)

    archived = manifest.archived()
    assert len(archived) == 2
    facts = {fact.receipt: fact for fact in archived.facts}
    assert set(facts) == {"R-LEGACY", "R-GLOBAL"}
    assert facts["R-LEGACY"].attribution == Attribution.OMITTED
    assert facts["R-GLOBAL"].attribution == Attribution.GLOBAL
    # the copy signed under the same receipt identity is one fact, not two
    assert facts["R-GLOBAL"].sources == ("/new/GLOBAL/t1@v1.csv", "/copy/t1@v1.csv")
    assert facts["R-GLOBAL"].identity == "t1@v1"


def test_identical_bytes_do_not_merge_across_receipts(store):
    """The same bytes in another receipt scope stay a separate fact."""
    put(store, ["/a/feed/t1@v1.csv", "/b/feed/t1@v1.csv"])
    book = ReceiptBook(
        [
            line("/a/feed/t1@v1.csv", "R-A", "t1", "v1"),
            line("/b/feed/t1@v1.csv", "R-B", "t1", "v1"),
        ]
    )
    a = expand_directory("/a", fs=store, receipts=book, layout="legacy")
    b = expand_directory("/b", fs=store, receipts=book, layout="legacy")
    manifest = PartitionManifest()
    manifest.append(a)
    manifest.append(b)
    assert len(manifest.archived()) == 2


def test_same_receipt_same_identity_merges_only_matching_paths(store):
    """A receipted copy merges with its original; an unsigned path does not."""
    put(store, ["/feed/t1@v1.csv", "/copy/t1@v1.csv", "/loose/t1@v1.csv"])
    store.pipe_file("/feed/_SUCCESS", b"")
    store.pipe_file("/feed/checksums.json", b"{}")
    book = ReceiptBook(
        [
            line("/feed/t1@v1.csv", "R-1", "t1", "v1"),
            line("/copy/t1@v1.csv", "R-1", "t1", "v1"),
        ]
    )
    expansion = expand_directory("/", fs=store, receipts=book, layout="legacy")
    fact = expansion.facts[0]
    assert set(fact.sources) == {"/feed/t1@v1.csv", "/copy/t1@v1.csv"}
    assert [entry.path for entry in expansion.quarantine] == ["/loose/t1@v1.csv"]


def test_scope_says_north_directory_says_south_quarantines(store):
    """A receipt written for North cannot be filed under South."""
    put(store, ["/new/GLOBAL/t1@v1.csv", "/south/South/t1@v1.csv"])
    book = ReceiptBook(
        [
            line("/new/GLOBAL/t1@v1.csv", "R-GLOBAL", "t1", "v1", region="GLOBAL"),
            line("/south/South/t1@v1.csv", "R-NORTH", "t1", "v1", region="North"),
        ]
    )
    new = expand_directory(
        "/new", fs=store, receipts=book, region_names=["North", "South"], layout="new"
    )
    south = expand_directory(
        "/south",
        fs=store,
        receipts=book,
        region_names=["North", "South"],
        layout="new",
    )
    assert len(south.facts) == 0
    held = south.quarantine[0]
    assert held.reason == "region_mismatch"
    assert held.declared_region == "North"
    assert held.observed_region == "South"
    assert held.status == PENDING

    manifest = PartitionManifest()
    manifest.append(new)
    manifest.append(south)
    # the existing GLOBAL row must not be replaced by the quarantined path
    assert [fact.path for fact in manifest.archived()] == ["/new/GLOBAL/t1@v1.csv"]
    assert [entry.path for entry in manifest.pending().quarantine] == [
        "/south/South/t1@v1.csv"
    ]


def test_quarantine_never_displaces_archived_row(store):
    put(store, ["/new/GLOBAL/t1@v1.csv", "/south/South/t1@v1.csv"])
    book = ReceiptBook(
        [
            line("/new/GLOBAL/t1@v1.csv", "R-GLOBAL", "t1", "v1", region="GLOBAL"),
            line("/south/South/t1@v1.csv", "R-NORTH", "t1", "v1", region="North"),
        ]
    )
    manifest = PartitionManifest()
    manifest.append(
        expand_directory(
            "/new",
            fs=store,
            receipts=book,
            region_names=["North", "South"],
            layout="new",
        )
    )
    manifest.append(
        expand_directory(
            "/south",
            fs=store,
            receipts=book,
            region_names=["North", "South"],
            layout="new",
        )
    )
    assert manifest.pending().facts == ()
    assert manifest.pending().quarantine[0].reason == "region_mismatch"


def test_original_attribution_correction_is_a_new_revision(store):
    put(store, ["/legacy/t1@v1.csv", "/new/GLOBAL/t1@v1.csv"])
    book = ReceiptBook(
        [
            line("/legacy/t1@v1.csv", "R-LEGACY", "t1", "v1"),
            line("/new/GLOBAL/t1@v1.csv", "R-GLOBAL", "t1", "v1", region="GLOBAL"),
        ]
    )
    manifest = PartitionManifest()
    manifest.append(
        expand_directory("/legacy", fs=store, receipts=book, layout="legacy")
    )
    manifest.append(
        expand_directory(
            "/new",
            fs=store,
            receipts=book,
            region_names=["North", "South"],
            layout="new",
        )
    )
    before = manifest.archived().facts
    manifest.correct(
        "/legacy/t1@v1.csv", region="South", note="directory was mislabelled"
    )
    after = manifest.archived().facts
    assert len(after) == 2
    corrected = after[0]
    assert corrected.attribution == Attribution.REGION
    assert corrected.region == "South"
    assert corrected.corrected_from == {
        "revision": 2,
        "region": None,
        "attribution": "omitted",
    }
    # Original revision still says what it said.
    assert manifest.archived(revision=2).facts[0].region is None
    # The GLOBAL row is untouched.
    assert after[1] == before[1]


def test_correction_rejects_ambiguous_identity(store):
    put(store, ["/feed/t1@v1.csv"])
    book = ReceiptBook([line("/feed/t1@v1.csv", "R-1", "t1", "v1")])
    manifest = build_manifest("/feed", fs=store, receipts=book, layout="legacy")
    manifest.correct("/feed/t1@v1.csv", attribution="unknown")
    with pytest.raises(KeyError):
        manifest.correct("missing", attribution="unknown")


def test_replay_reads_archived_and_pending_with_old_receipt(store):
    put(store, ["/new/GLOBAL/t1@v1.csv"])
    book = ReceiptBook(
        [line("/new/GLOBAL/t1@v1.csv", "R-1", "t1", "v1", region="GLOBAL")]
    )
    manifest = PartitionManifest()
    manifest.append(
        expand_directory(
            "/new",
            fs=store,
            receipts=book,
            region_names=["North", "South"],
            layout="new",
            region_depth=1,
        )
    )
    # Replay must still use the receipt copy archived with revision 1.
    view = manifest.replay(1)
    assert len(view.facts) == 1
    assert view.facts[0].receipt == "R-1"
    assert view.facts[0].credential.receipt == "R-1"
    assert view.facts[0].credential.source == "archived"
    assert len(view.receipts) == 1
    assert view.receipts.lines()[0].receipt == "R-1"


def test_manifest_round_trip_and_partition_replay(store):
    put(store, ["/legacy/t1@v1.csv"])
    book = ReceiptBook([line("/legacy/t1@v1.csv", "R-1", "t1", "v1", declared=False)])
    manifest = build_manifest("/legacy", fs=store, receipts=book, layout="legacy")
    store.pipe_file("/manifest.json", manifest.to_json().encode())
    again = read_manifest("/manifest.json", fs=store)
    assert again.to_dict() == manifest.to_dict()
    archived = again.archived()
    pending = again.pending()
    assert len(archived) == 1
    assert len(pending) == 0
    assert archived.facts[0].credential.receipt == "R-1"
    assert archived.facts[0].partition == GLOBAL_REGION
    assert archived.facts[0].attribution == Attribution.OMITTED


def test_written_manifest_refuses_to_replace_an_archive(store):
    put(store, ["/legacy/t1@v1.csv"])
    book = ReceiptBook([line("/legacy/t1@v1.csv", "R-1", "t1", "v1", declared=False)])
    manifest = build_manifest("/legacy", fs=store, receipts=book, layout="legacy")
    path = manifest.write("/manifest.json", fs=store)
    with pytest.raises(SnapshotConflict):
        manifest.write_snapshot(path, fs=store)


def test_old_snapshot_remains_replayable_after_new_revision(store):
    put(store, ["/legacy/t1@v1.csv", "/new/GLOBAL/t2@v2.csv"])
    book = ReceiptBook(
        [
            line("/legacy/t1@v1.csv", "R-1", "t1", "v1", declared=False),
            line("/new/GLOBAL/t2@v2.csv", "R-2", "t2", "v2", region="GLOBAL"),
        ]
    )
    manifest = PartitionManifest()
    first = manifest.append(
        expand_directory("/legacy", fs=store, receipts=book, layout="legacy")
    )
    assert first.revision == 1
    manifest.write("/manifest.json", fs=store)
    snapshot = store.cat_file("/manifest.json")
    archived_first = PartitionManifest.from_json(snapshot).archived()
    assert len(archived_first) == 1
    manifest.append(
        expand_directory(
            "/new", fs=store, receipts=book, region_names=["North"], layout="new"
        )
    )
    manifest.correct("/legacy/t1@v1.csv", region="North")
    assert len(manifest.replay(1).facts) == 1
    assert manifest.replay(1).facts[0].region is None
    assert len(manifest.archived().facts) == 2


def test_unreceipted_path_is_pending_not_archived(store):
    put(store, ["/legacy/t1@v1.csv", "/legacy/t2@v2.csv"])
    book = ReceiptBook([line("/legacy/t1@v1.csv", "R-1", "t1", "v1", declared=False)])
    expansion = expand_directory("/legacy", fs=store, receipts=book, layout="legacy")
    assert [fact.original for fact in expansion.facts] == ["t1"]
    assert [entry.path for entry in expansion.quarantine] == ["/legacy/t2@v2.csv"]
    assert expansion.quarantine[0].reason == "unreceipted"


def test_receipt_only_paths_are_declared_not_observed(store):
    put(store, ["/legacy/a@1.csv"])
    book = ReceiptBook([line("/legacy/a@1.csv", "R", "a", "1", declared=False)])
    expansion = expand_directory("/legacy", fs=store, receipts=book, layout="legacy")
    assert expansion.facts[0].original == "a"
    assert expansion.facts[0].revision == "1"


def test_regions_without_declaration_are_classified(store):
    put(store, ["/new/North/a@1.csv", "/new/South/b@2.csv"])
    book = ReceiptBook(
        [
            line("/new/North/a@1.csv", "R1", "a", "1"),
            line("/new/South/b@2.csv", "R2", "b", "2"),
        ]
    )
    expansion = expand_directory(
        "/new",
        fs=store,
        receipts=book,
        region_names=["North", "South"],
        layout="new",
        region_depth=1,
    )
    regions = {(fact.region, fact.attribution) for fact in expansion.facts}
    assert regions == {
        ("South", Attribution.REGION),
        ("North", Attribution.REGION),
    }


def test_unknown_directory_region_is_not_guessed(store):
    put(store, ["/new/Acme/a@1.csv"])
    book = ReceiptBook([line("/new/Acme/a@1.csv", "R", "a", "1")])
    expansion = expand_directory(
        "/new",
        fs=store,
        receipts=book,
        region_names=["North", "South"],
        layout="new",
        region_depth=1,
    )
    fact = expansion.facts[0]
    assert fact.attribution == Attribution.UNKNOWN
    assert fact.region == "Acme"
    assert fact.status == PENDING
    assert expansion.quarantine == ()


def test_legacy_omission_keeps_receipt_region_out_of_attribution(store):
    """A receipt region fills the fact partition but not the directory state."""
    put(store, ["/legacy/feed/a@1.csv"])
    book = ReceiptBook([line("/legacy/feed/a@1.csv", "R-N", "a", "1", region="North")])
    expansion = expand_directory("/legacy", fs=store, receipts=book, layout="legacy")
    fact = expansion.facts[0]
    assert fact.attribution == Attribution.OMITTED
    assert fact.region == "North"
    assert fact.partition == "North"


def test_receipt_region_with_no_region_directory_is_quarantined(store):
    """A layout that should have a region but omits it stays pending."""
    put(store, ["/new/t1@v1.csv"])
    book = ReceiptBook([line("/new/t1@v1.csv", "R-N", "t1", "v1", region="North")])
    expansion = expand_directory(
        "/new", fs=store, receipts=book, region_names=["North", "South"], layout="new"
    )
    held = expansion.quarantine[0]
    assert held.reason == "region_omitted"
    assert held.declared_region == "North"
    assert expansion.facts == ()


def test_identity_mismatch_is_quarantined(store):
    put(store, ["/legacy/a@1.csv"])
    book = ReceiptBook([line("/legacy/a@1.csv", "R", "a", "2")])
    expansion = expand_directory("/legacy", fs=store, receipts=book, layout="legacy")
    held = expansion.quarantine[0]
    assert held.reason == "identity_mismatch"
    assert held.declared_identity == "a@2"
    assert held.observed_identity == "a@1"
    assert expansion.facts == ()


def test_manifest_from_json_rejects_ambiguous_revision_order():
    document = {
        "format": "fsspec-partition-manifest",
        "version": 1,
        "revisions": [
            {"revision": 2, "operation": "expand", "facts": []},
            {"revision": 1, "operation": "expand", "facts": []},
        ],
    }
    with pytest.raises(ManifestError):
        PartitionManifest.from_dict(document)


def test_receipt_line_validation():
    with pytest.raises(ReceiptLineError):
        ReceiptLine(path="", receipt="R", original="a", revision="1")
    with pytest.raises(ReceiptLineError):
        ReceiptLine(path="p", receipt="", original="a", revision="1")
    with pytest.raises(ReceiptLineError):
        ReceiptLine(path="p", receipt="R", original="", revision="1")


def test_resolve_reports_source_paths_and_credentials(store):
    put(
        store,
        [
            "/legacy/t1@v1.csv",
            "/new/GLOBAL/t1@v1.csv",
            "/copy/t1@v1.csv",
            "/south/South/t1@v1.csv",
        ],
    )
    book = ReceiptBook(
        [
            line("/legacy/t1@v1.csv", "R-LEGACY", "t1", "v1", declared=False),
            line("/new/GLOBAL/t1@v1.csv", "R-GLOBAL", "t1", "v1", region="GLOBAL"),
            line("/copy/t1@v1.csv", "R-GLOBAL", "t1", "v1", region="GLOBAL"),
            line("/south/South/t1@v1.csv", "R-NORTH", "t1", "v1", region="North"),
        ]
    )
    manifest = PartitionManifest()
    manifest.append(
        expand_directory("/legacy", fs=store, receipts=book, layout="legacy")
    )
    manifest.append(
        expand_directory(
            "/new",
            fs=store,
            receipts=book,
            region_names=["North", "South"],
            layout="new",
        )
    )
    manifest.append(expand_directory("/copy", fs=store, receipts=book, layout="legacy"))
    manifest.append(
        expand_directory(
            "/south",
            fs=store,
            receipts=book,
            region_names=["North", "South"],
            layout="new",
        )
    )
    global_fact = manifest.resolve(receipt="R-GLOBAL")
    assert len(global_fact) == 1
    assert global_fact.facts[0].sources == ("/new/GLOBAL/t1@v1.csv", "/copy/t1@v1.csv")
    assert global_fact.credentials[global_fact.facts[0].path].source == "live"
    south = manifest.resolve(path="/south/South/t1@v1.csv")
    assert south.facts == ()
    assert south.quarantine[0].reason == "region_mismatch"
    assert south.quarantine[0].declared_region == "North"
    assert south.quarantine[0].observed_region == "South"


def test_manifest_json_is_deterministic_and_self_contained():
    book = ReceiptBook([line("/p/a@1.csv", "R", "a", "1")])
    manifest = PartitionManifest()
    manifest.append(Expansion("/p", (), (), book))
    first = json.loads(manifest.to_json())
    assert first["format"] == "fsspec-partition-manifest"
    assert first["revisions"][0]["receipts"]["lines"][0]["receipt"] == "R"


def test_write_manifest_separates_supplier_and_destination(store):
    put(store, ["/feed/a@1.csv"])
    book = ReceiptBook([line("/feed/a@1.csv", "R", "a", "1", declared=False)])
    destination = write_manifest(
        "/manifest.json", supplier="/feed", fs=store, receipts=book, layout="legacy"
    )
    assert destination == "/manifest.json"
    again = read_manifest("/manifest.json", fs=store)
    assert again.archived().facts[0].receipt == "R"
    with pytest.raises(SnapshotConflict):
        write_manifest(
            "/manifest.json",
            manifest=again,
            fs=store,
            overwrite=False,
        )


def test_correction_with_ambiguous_identity_requires_receipt(store):
    put(store, ["/one/a@1.csv", "/two/a@1.csv"])
    book = ReceiptBook(
        [
            line("/one/a@1.csv", "R1", "a", "1"),
            line("/two/a@1.csv", "R2", "a", "1"),
        ]
    )
    manifest = PartitionManifest()
    manifest.append(expand_directory("/one", fs=store, receipts=book, layout="legacy"))
    manifest.append(expand_directory("/two", fs=store, receipts=book, layout="legacy"))
    with pytest.raises(ManifestError, match="ambiguous"):
        manifest.correct("a@1", region="North")
    manifest.correct("R2:a@1", region="North")
    assert manifest.archived().find(receipt="R2")[0].region == "North"
    assert manifest.archived().find(receipt="R1")[0].region is None
