from fsspec.reconcile import (
    ListingEntry,
    ReconciliationLedger,
    SourceDouble,
)


def test_name_and_actual_version_are_kept_apart():
    source = SourceDouble()
    source.put("x", b"aaaa")
    source.put("y", b"bbbb")
    ledger = ReconciliationLedger()

    first = source.list_dir(complete=True)
    coverage = ledger.apply_listing(first, complete=True, scan="scan-0")
    assert coverage.complete is True
    assert coverage.names == ("x", "y")

    assert ledger.read_file(source, "x", scan="scan-0").version == "v1"
    assert ledger.read_file(source, "y", scan="scan-0").version == "v1"
    assert ledger.watermark("x") == ("v1", "scan-0")

    # Same path, same length, new content -> a new in-place version.
    source.mutate("x", b"cccc")
    assert len(source.history("x")[-1][1]) == 4

    # The directory cache still hands back the old manifest.
    stale = source.list_dir(complete=False, use_cache=True)
    assert [(entry.path, entry.version) for entry in stale] == [
        ("x", "v1"),
        ("y", "v1"),
    ]
    ledger.apply_listing(stale, complete=False, scan="inc-1")

    # The stale listing must not overwrite the version actually read.
    record = ledger.read_file(source, "x", scan="inc-1")
    assert record.confirmed is True
    assert record.version == "v2"
    assert ledger.advertised_version("x") == "v1"
    assert ledger.confirmed_versions("x") == ["v1", "v2"]
    assert ledger.is_confirmed("x", "v1")
    assert ledger.is_confirmed("x", "v2")
    assert ledger.watermark("x") == ("v2", "inc-1")


def test_mid_read_version_change_is_unconfirmed_and_does_not_advance_watermark():
    source = SourceDouble()
    source.put("x", b"aaaa")
    ledger = ReconciliationLedger()
    ledger.apply_listing(source.list_dir(complete=True), complete=True, scan="scan-0")
    ledger.read_file(source, "x", scan="scan-0")

    source.mutate("x", b"bbbb")
    ledger.read_file(source, "x", scan="inc-1")
    assert ledger.watermark("x") == ("v2", "inc-1")

    source.schedule_mutation_during_read("x", b"dddd")
    torn_read = ledger.read_file(source, "x", scan="inc-2")

    assert torn_read.confirmed is False
    assert torn_read.version == "v2"
    assert torn_read.reason == "concurrent-version-change"

    # Earlier confirmed versions remain queryable; the checkpoint does not move.
    assert ledger.confirmed_versions("x") == ["v1", "v2"]
    assert ledger.watermark("x") == ("v2", "inc-1")
    assert "concurrent-version-change" in ledger.pending_reasons("x")

    # The source double saw the open at v2 and the close against v3.
    last = source.read_log[-1]
    assert last["opened_version"] == "v2"
    assert last["closed_version"] == "v3"
    assert last["confirmed"] is False


def test_only_a_complete_listing_confirms_absence():
    source = SourceDouble()
    source.put("x", b"aaaa")
    source.put("y", b"bbbb")
    ledger = ReconciliationLedger()
    ledger.apply_listing(source.list_dir(complete=True), complete=True, scan="scan-0")

    # An incremental list missing y is evidence of nothing by itself.
    ledger.apply_listing(
        [ListingEntry("x", source.version_token("x"))],
        complete=False,
        scan="inc-1",
    )
    assert ledger.absence("y") is None
    assert "missing-from-incremental" in ledger.pending_reasons("y")

    # A read error is also parked, never treated as absence.
    source.fail_next_read("x", OSError("transient"))
    failed = ledger.read_file(source, "x", scan="inc-1")
    assert failed.confirmed is False
    assert failed.reason == "read-error:OSError"
    assert "read-error" in ledger.pending_reasons("x")
    assert ledger.watermark("x") is None

    # Full scan without y -> explicitly absent as of this scan.
    source.remove("y")
    source.invalidate_listing_cache()
    full = source.list_dir(complete=True)
    assert [entry.path for entry in full] == ["x"]
    ledger.apply_listing(full, complete=True, scan="full-1")

    absence = ledger.absence("y")
    assert absence is not None
    assert absence.scan == "full-1"
    assert absence.evidence == "complete-listing"
    assert ledger.coverage("full-1").complete is True
    assert "missing-from-incremental" not in ledger.pending_reasons("y")


def test_replaying_an_older_listing_does_not_rebook_absent_name():
    source = SourceDouble()
    source.put("x", b"aaaa")
    source.put("y", b"bbbb")
    ledger = ReconciliationLedger()
    old_list = source.list_dir(complete=True)
    ledger.apply_listing(old_list, complete=True, scan="scan-0")

    source.remove("y")
    source.invalidate_listing_cache()
    ledger.apply_listing(source.list_dir(complete=True), complete=True, scan="full-1")
    absence = ledger.absence("y")
    assert absence is not None

    # Replay the stale manifest (y included) under a new incremental scan id.
    ledger.apply_listing(old_list, complete=False, scan="replay-old")
    assert ledger.absence("y") == absence
    assert ledger.advertised_version("y") == "v1"
    assert all(record.path != "y" for record in ledger.read_records("y"))

    # Replaying the same scan id again is a no-op (same coverage object).
    again = ledger.apply_listing(old_list, complete=True, scan="scan-0")
    assert again is ledger.coverage("scan-0")
    assert ledger.absence("y") == absence


def test_source_double_accounts_for_every_actual_read():
    source = SourceDouble()
    source.put("x", b"aaaa")
    source.put("y", b"bbbb")
    ledger = ReconciliationLedger()
    ledger.apply_listing(source.list_dir(complete=True), complete=True, scan="scan-0")
    ledger.read_file(source, "x", scan="scan-0")
    ledger.read_file(source, "y", scan="scan-0")

    source.mutate("x", b"cccc")
    source.schedule_mutation_during_read("x", b"dddd")
    torn_read = ledger.read_file(source, "x", scan="inc-1")
    assert torn_read.confirmed is False

    touched = [
        (entry["path"], entry["opened_version"], entry["confirmed"])
        for entry in source.read_log
    ]
    assert touched == [
        ("x", "v1", True),
        ("y", "v1", True),
        ("x", "v2", False),
    ]
    # History keeps every version the source ever served.
    assert [version for version, _ in source.history("x")] == ["v1", "v2", "v3"]
    assert source.actual_version("x") == "v3"
