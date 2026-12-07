"""End-to-end supplier expansion and warehouse identity replay.

Run from the repository root::

    python examples/partition_manifest.py

The four stages mirror the operational story:

1. Expand one legacy supplier tree (region omitted) and one new tree (explicit
   ``GLOBAL``), plus a receipted copy of the global deliverable.  Three paths
   resolve to two facts.
2. Append a delivery whose receipt says ``North`` but whose directory says
   ``South``.  It is quarantined and the already archived ``GLOBAL`` row stays.
3. Correct the original legacy fact's directory attribution.  The correction
   is a new revision, not an edit of the old snapshot.
4. Read archived and pending partitions by path and by original identity, show
   the actual source paths and adopted credential, then replay revision 1 from
   its archived receipt book.
"""

from __future__ import annotations

import json

import fsspec
from fsspec.partition import PartitionManifest, ReceiptBook, expand_directory


def main():
    fs = fsspec.filesystem("memory")
    fs.store.clear()
    fs.pseudo_dirs.clear()
    fs.pseudo_dirs.append("")

    # ---- supplied bytes -------------------------------------------------
    paths = {
        "/legacy/feed/t1@v1.csv": b"identical",
        "/new/GLOBAL/t1@v1.csv": b"identical",
        "/copy/t1@v1.csv": b"identical",
        "/south/South/t2@v2.csv": b"new-bytes",
    }
    for path, payload in paths.items():
        fs.pipe_file(path, payload)

    # ---- source receipt book --------------------------------------------
    book = ReceiptBook(
        [
            {
                "path": "/legacy/feed/t1@v1.csv",
                "receipt": "R-LEGACY-1",
                "original": "t1",
                "revision": "v1",
                "region_declared": False,
            },
            {
                "path": "/new/GLOBAL/t1@v1.csv",
                "receipt": "R-GLOBAL-1",
                "original": "t1",
                "revision": "v1",
                "region": "GLOBAL",
            },
            {
                # copy signed under the same original and revision appears in
                # the same receipt scope: it is the same deliverable
                "path": "/copy/t1@v1.csv",
                "receipt": "R-GLOBAL-1",
                "original": "t1",
                "revision": "v1",
                "region": "GLOBAL",
            },
            {
                "path": "/south/South/t2@v2.csv",
                "receipt": "R-NORTH-7",
                "original": "t2",
                "revision": "v2",
                "region": "North",
            },
        ]
    )

    manifest = PartitionManifest()

    # ---- stage 1: legacy, explicit global, and a copy -------------------
    legacy = expand_directory(
        "/legacy",
        fs=fs,
        receipts=book,
        layout="legacy",  # this supplier tree always omits the region level
    )
    new = expand_directory(
        "/new",
        fs=fs,
        receipts=book,
        region_names=["North", "South"],
        layout="new",  # this supplier tree always writes GLOBAL or a region
    )
    copy = expand_directory(
        "/copy",
        fs=fs,
        receipts=book,
        layout="auto",
    )
    for expansion in (legacy, new, copy):
        manifest.append(expansion)

    print("stage 1 archived facts")
    for fact in manifest.archived():
        print(
            " ",
            fact.path,
            fact.attribution.value,
            fact.partition,
            fact.receipt,
            fact.sources,
        )

    # ---- stage 2: receipt scope says North, directory says South --------
    south = expand_directory(
        "/south",
        fs=fs,
        receipts=book,
        region_names=["North", "South"],
        layout="new",
    )
    manifest.append(south)
    print("\nstage 2 pending")
    for entry in manifest.pending().quarantine:
        print(
            " ",
            entry.path,
            entry.reason,
            "declared=",
            entry.declared_region,
            "observed=",
            entry.observed_region,
        )
    print(
        "archived GLOBAL row still",
        manifest.archived().find(receipt="R-GLOBAL-1")[0].path,
    )

    # ---- stage 3: correct the original directory attribution -----------
    manifest.correct(
        "R-LEGACY-1:t1@v1",
        region="South",
        note="the legacy original belonged to the South receipt scope",
    )
    print("\nstage 3 corrected facts")
    for fact in manifest.archived():
        print(" ", fact.path, fact.region, fact.corrected_from)

    # ---- stage 4: read both partitions and replay the old snapshot ------
    print("\nstage 4 resolve by receipt")
    resolution = manifest.resolve(receipt="R-GLOBAL-1")
    for fact in resolution.facts:
        print(" ", fact.path)
        print("   actual paths:", fact.source_paths)
        print("   credential:", fact.credential.to_dict())
    for name in ("archived", "pending"):
        view = manifest.partition(name)
        print(f"\n{name}: {len(view.facts)} facts, {len(view.quarantine)} pending")
        print(json.dumps(view.to_dict(), indent=2, sort_keys=True))

    print("\nreplay revision 1 from its own receipt book")
    first = manifest.replay(1)
    for fact in first.facts:
        print(" ", fact.path, "credential source", fact.credential.source)
    print(" receipt lines:", len(first.receipts))

    document = manifest.to_json()
    fs.pipe_file("/manifest.json", document.encode())
    print("\nmanifest digest", manifest.digest)
    print("manifest exists", fs.exists("/manifest.json"))


if __name__ == "__main__":
    main()
