Short-term original retention review
===================================

This is a local, replayable procedure for deciding which originals in the
independent retention cabinet may have their short-term retention shortened.
It is deliberately not driven by delivery ACKs and not driven by a file merely
being openable.

Run from the repository root
----------------------------

.. code-block:: sh

    .venv/bin/python -m examples.retention.cli --reset
    .venv/bin/python -m examples.retention.cli --reset --quality-legacy-full
    .venv/bin/python -m examples.retention.cli --reset --capacity 2048
    .venv/bin/python -m examples.retention.cli --reset --partial-quality
    .venv/bin/python -m examples.retention.cli --reset --runtime 2025.06
    .venv/bin/python -m examples.retention.cli --reset --runtime 2026.12
    .venv/bin/python -m examples.retention.cli --reset --finance-product old-only
    .venv/bin/python -m examples.retention.cli --reset --finance-input-missing
    .venv/bin/python -m examples.retention.cli --reset --recheck
    .venv/bin/python -m examples.retention.cli --release N-original --json
    .venv/bin/python -m examples.retention.cli --reset --quality-legacy-full \
        --release M-original --json

The fixture is materialized under ``examples/retention/evidence``.  Every
decision is produced by reading those files from disk, parsing them, checking
the version's ``format_tag`` and required keys, and comparing a SHA-256 digest
with the version's expected digest.  Deleting or editing a file therefore
changes the verdict; nothing is hard-coded per report.

Decision rules
--------------

1. An ACK is audit evidence only.  It never contributes to a release basis.
2. An original may be released only if every version still inside its
   retention window has, for each role the version requires, a complete and
   independent read-back that passes that version's own contract.
3. A version may require an output copy, an original-input copy, or both.
   The two roles may live in different members of the same bundle.
4. "Openable" is not enough.  The file must parse with the contract that
   belongs to the version being checked.  A current product that opens does
   not cover an older version that is still inside retention.
5. Retention dates are per version, not per original.  A missing version that
   has already left retention does not hold the original.
6. Partial writes, digest mismatches, wrong formats, unsupported runtimes and
   non-independent copies are all blockers.
7. Same-named files that do not satisfy the old reader contract are kept as
   negative controls.  They must remain visible in the recheck output and
   must never be counted as usable copies.

The baseline fixture
--------------------

Original ``M`` has two ACKs, from finance and quality.  It still holds because
the quality legacy copy is the same name but the new format: the old reader
returns ``wrong-format``.  ``M`` therefore stays even though both consumers
acknowledged delivery.  Original ``N`` is released at the start because its
original input has an independent, digest-verified archive and the daily report
can be rebuilt from it.

The ``--quality-legacy-full`` switch writes a real legacy-format copy.  With
that copy read back through the legacy contract, both of M's consumer
dependencies hold and ``M`` becomes releasable.  The run prints each read
(path, contract, digest) as the release basis.

The ``--finance-product old-only`` switch models the mixed copy: one file that
restores old-format finance while the quality member is new format.  Finance
history can be satisfied from the old-format member while quality is satisfied
from the new-format member; the two roles are evaluated separately.

Office recheck procedure
------------------------

1. Regenerate the fixture with ``--reset`` so no stale file is reused.
2. Run ``--recheck``.  For each version, confirm:
   - the version is listed with its own contract and required roles;
   - every required role shows ``status=ok``, ``digest_match=True`` and
     ``independent=True``;
   - the control block still shows the same-named file failing the old
     contract (``wrong-format``), proving the check is not name-based.
3. Re-run with ``--runtime`` set to the old runtime to simulate an in-flight
   rollback.  An explicit ``--runtime`` forces every read through that reader
   (even when it equals the current runtime).  Omitting ``--runtime`` reads
   each copy with the runtime recorded for that copy.  Any version that can no
   longer be read must keep its original; ``--recheck`` lists it as not
   reconstructable.
4. Re-run with ``--partial-quality``.  The partially written copy must block
   release and the impacted version must still name its original.
5. Only after steps 2-4 pass, use ``--release <original> --json`` with the
   same switches as the recheck run (the command rebuilds the fixture, so
   omitting them restores the baseline and can flip the verdict).  Attach
   the JSON to the change record.  It contains the per-role paths, contract
   ids, digests and ``accepted`` flags for every dependency.  Each obligation
   is grouped by version and names the original that still holds it; the
   batch report prints the same mapping as ``depends[<original>]``.

Capacity batches
----------------

``--capacity`` takes the bytes available in the short-term cabinet batch.  The
report separates:

- ``released``: originals with independent read-back evidence that fit in the
  batch;
- ``deferred_capacity``: originals that could be released but do not fit; the
  impact says no version is lost yet;
- ``held``: originals that must stay because a version cannot be reconstructed;
- ``freed_bytes`` and ``unused_bytes``: the exact space accounting;
- ``impacts``: for held originals, the versions that would be lost; for
  deferred ones, the space needed and the fact that nothing is lost yet;
- ``missing_originals``: for held originals, the exact versions that still
  depend on them after the batch;
- ``dependencies``: for deferred originals, the versions they still support
  while the batch waits for space.

With the baseline fixture and ``--capacity 2048``, ``M`` is not yet
releasable (legacy quality still fails), so only ``N`` (1024 bytes) is
released and 1024 bytes remain unused.  With ``--quality-legacy-full
--capacity 2048``, ``N`` is released and ``M`` (4096 bytes) is deferred:
1024 bytes remain unused and ``dependencies[M-original]`` lists the versions
M still supports; nothing is lost yet.  If the batch is smaller than every
evidenced original, nothing is released and ``missing_originals`` /
``dependencies`` name the versions that still depend on each original.
