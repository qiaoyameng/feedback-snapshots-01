Signed monthly ledger
=====================

.. module:: msgpack.ledger

The ``msgpack.ledger`` package repackages legacy monthly MessagePack
archives into a signed, re-partitioned publication that can be reopened and
reverse-lookuped without a full scan.

Legacy amounts use either exact integer cents (a MessagePack int) or a
decimal yuan text (a MessagePack str with at most two fractional digits).
Both decode to one exact integer cent value, so totals and the canonical
output never use floating point.

Concepts
--------

* **Occurrence**: one physical appearance of a key in a legacy shard.  A
  key may occur many times, including across different physical shards.
  Every occurrence keeps its source shard id, source offset, length and
  SHA-256 digest.
* **Adoption rule**: the legacy view adopts only the last occurrence of
  each key (``last-wins``).  The manifest records the rule and the adopted
  ordinal explicitly; earlier occurrences are still authenticated.
* **Signed shard**: each re-partitioned shard has its own identity, a
  parent content digest (hash chain), a fixed width per-record index and
  an HMAC-signed footer.  One record is verified with a targeted index row
  read plus one envelope read.
* **Key index**: per-key hash buckets with per-bucket HMACs.  A reverse
  lookup reads one table row and one bucket, never the whole index or the
  manifest.
* **Status**: ``building`` while work is in flight, ``sealed`` only after
  every other artifact and signature is durable.

Publishing and reopening
------------------------

.. code-block:: python

    from msgpack.ledger import Journal, Keychain, Publication, Publisher, Signer

    signer = Signer("key-1", secret)
    keychain = Keychain([("key-1", secret)])
    journal = Journal("journal.msgpack", signer)

    Publisher(
        "publication/",
        [("jan-a.mpk", "phys-a"), ("jan-b.mpk", "phys-b")],
        signer,
    ).publish(journal)

    publication = Publication.open("publication/", keychain)
    publication.verify()          # full cross-check
    result = publication.lookup("acct-1")
    print(result.cents, result.yuan_text)
    print(result.occurrences)     # every appearance, not only the adopted one

Retries are idempotent.  Re-running the same publisher delivers exactly one
``publication.sealed`` event; acknowledgments remain replayable through the
signed event journal.

Guarantees
----------

The verification path rejects, among others:

* tampering with an early duplicate even though the adopted last value is
  unchanged, because every occurrence is bound to its source bytes;
* a duplicate key whose occurrences land in different re-partitioned
  shards, because each envelope carries its ordinal and source shard;
* swapping two byte-identical credentials, because envelope placement and
  provenance are checked, not just content equality;
* an occurrence with no basis in the archived source shard, or a changed
  source shard digest/size;
* an interrupted build whose status is still ``building`` or whose
  signatures are incomplete.

For a 256 MiB archive, ten random reverse lookups are proven by metered
real I/O to read well under one tenth of a sequential scan, while the
streaming builder and the lookup path each stay under 32 MiB of Python
allocation growth.  The scale regression lives in
``test/test_ledger_scale.py``; set ``LEDGER_SCALE_MIB`` to resize it and
``LEDGER_SKIP_SCALE=1`` to skip it.
