"""Offline sample for a generation-pinned archive handover.

The module models the two things an interrupted object-archive batch leaves
behind: partial products on disk and claim receipts that may lag them.  It is
deliberately offline: :class:`SampleSource` is a small versioned object store
that records every read attempt, so a handover can be checked on a laptop
without credentials or a live bucket.

Two rules drive the sample:

* A claim is pinned to one object generation.  Every read made on behalf of
  the old batch -- product verification, resume reads, retries -- carries that
  generation.  A newer generation is only visible to a separate
  ``purpose="daily-current"`` read and is never written into the old product.
* The product is written before the receipt.  A crash can therefore leave a
  product ahead of its receipt (the reported A1 interruption), never a receipt
  claiming bytes that are not on disk.  Reopening verifies the landed prefix
  against the pinned generation and resumes from the verified length.

Run ``python -m gcsfs.tests.handover_sample`` to print the sample report.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path


class GenerationUnavailable(FileNotFoundError):
    """The source no longer retains the pinned generation."""


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class ReadRecord:
    """One attempted read, including reads that failed."""

    purpose: str
    bucket: str
    name: str
    generation: int | None
    start: int
    end: int
    outcome: str
    bytes_returned: int

    def as_dict(self):
        return {
            "purpose": self.purpose,
            "object": f"{self.bucket}/{self.name}",
            "generation": self.generation,
            "range": [self.start, self.end],
            "outcome": self.outcome,
            "bytes": self.bytes_returned,
        }


class SampleSource:
    """A versioned object store that retains only selected generations.

    ``current`` names the generation served to an unpinned read, like a normal
    live object.  ``retained`` is the set of historical generations still
    readable; a pinned read of anything else fails with
    :class:`GenerationUnavailable`.
    """

    def __init__(self):
        self._versions: dict[tuple[str, str, int], bytes] = {}
        self._current: dict[tuple[str, str], int] = {}
        self._retained: set[tuple[str, str, int]] = set()
        self.reads: list[ReadRecord] = []

    def put(self, bucket, name, generation, data, *, current=True):
        key = (bucket, name, generation)
        self._versions[key] = bytes(data)
        self._retained.add(key)
        if current:
            self._current[(bucket, name)] = generation

    def retain(self, bucket, name, generation):
        self._retained.add((bucket, name, generation))

    def drop(self, bucket, name, generation):
        self._retained.discard((bucket, name, generation))

    def current_generation(self, bucket, name):
        return self._current[(bucket, name)]

    def size(self, bucket, name, generation):
        return len(self._versions[(bucket, name, generation)])

    def read(self, bucket, name, generation=None, start=0, end=None, *, purpose):
        """Read ``[start, end)`` from a pinned generation, or the current one."""
        requested = generation
        if generation is None:
            generation = self._current[(bucket, name)]
        key = (bucket, name, generation)
        if key not in self._retained:
            self.reads.append(
                ReadRecord(
                    purpose=purpose,
                    bucket=bucket,
                    name=name,
                    generation=requested,
                    start=start,
                    end=-1 if end is None else end,
                    outcome="generation-unavailable",
                    bytes_returned=0,
                )
            )
            raise GenerationUnavailable(
                f"{bucket}/{name} generation {generation} is not retained"
            )
        data = self._versions[key]
        end = len(data) if end is None else min(end, len(data))
        chunk = data[start:end]
        self.reads.append(
            ReadRecord(
                purpose=purpose,
                bucket=bucket,
                name=name,
                generation=generation,
                start=start,
                end=end,
                outcome="ok",
                bytes_returned=len(chunk),
            )
        )
        return chunk


@dataclass
class ClaimReceipt:
    """Durable claim state for one object.

    ``committed_bytes`` is the receipt's view of the product.  It can lag the
    product after a crash; the product length is the recoverable truth.  The
    generation and coverage fields are never rewritten from a newer version.
    """

    bucket: str
    name: str
    generation: int
    target_size: int
    product: str
    committed_bytes: int = 0
    status: str = "claimed"
    prefix_bytes: int = 0
    listed_objects: list[str] = field(default_factory=list)
    next_page_token: str | None = None
    missing_ranges: list[list[int]] = field(default_factory=list)
    unknown_coverage: list[str] = field(default_factory=list)
    product_sha256: str | None = None

    @property
    def path(self):
        return Path(self.product)

    def as_dict(self):
        return {
            "object": f"{self.bucket}/{self.name}",
            "generation": self.generation,
            "target_size": self.target_size,
            "product": self.product,
            "product_bytes": self.path.stat().st_size if self.path.exists() else 0,
            "committed_bytes": self.committed_bytes,
            "status": self.status,
            "prefix_bytes": self.prefix_bytes,
            "listed_objects": list(self.listed_objects),
            "next_page_token": self.next_page_token,
            "missing_ranges": [list(r) for r in self.missing_ranges],
            "unknown_coverage": list(self.unknown_coverage),
            "product_sha256": self.product_sha256,
        }


class Handover:
    """Resume pinned claims from a work directory.

    Products and receipts live side by side.  Receipts are replaced atomically
    so a crash cannot publish a half-written receipt.
    """

    def __init__(self, source: SampleSource, workdir):
        self.source = source
        self.workdir = Path(workdir)
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.receipts: dict[str, ClaimReceipt] = {}
        self.notes: list[str] = []

    # -- durable state -------------------------------------------------
    def _receipt_path(self, name):
        return self.workdir / f"claim-{name}.json"

    def save(self, receipt: ClaimReceipt):
        payload = receipt.as_dict()
        tmp = self._receipt_path(receipt.name).with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, self._receipt_path(receipt.name))

    def claim(
        self,
        bucket,
        name,
        generation,
        target_size,
        *,
        prefix=b"",
        listed_objects=(),
        next_page_token=None,
        status="claimed",
    ):
        product = self.workdir / f"{name}.part"
        if prefix:
            product.write_bytes(prefix)
        receipt = ClaimReceipt(
            bucket=bucket,
            name=name,
            generation=generation,
            target_size=target_size,
            product=str(product),
            committed_bytes=0,
            status=status,
            prefix_bytes=len(prefix),
            listed_objects=list(listed_objects),
            next_page_token=next_page_token,
        )
        self.receipts[name] = receipt
        self.save(receipt)
        return receipt

    def load(self, name):
        payload = json.loads(self._receipt_path(name).read_text())
        receipt = ClaimReceipt(
            bucket=payload["object"].split("/", 1)[0],
            name=name,
            generation=payload["generation"],
            target_size=payload["target_size"],
            product=payload["product"],
            committed_bytes=payload["committed_bytes"],
            status=payload["status"],
            prefix_bytes=payload["prefix_bytes"],
            listed_objects=payload["listed_objects"],
            next_page_token=payload["next_page_token"],
            missing_ranges=payload["missing_ranges"],
            unknown_coverage=payload["unknown_coverage"],
            product_sha256=payload["product_sha256"],
        )
        self.receipts[name] = receipt
        return receipt

    # -- resume --------------------------------------------------------
    def settle(self, receipt: ClaimReceipt, *, block_size=4096, verify_ahead=True):
        """Drive one pinned claim to ``settled`` or leave it auditable.

        A product longer than ``committed_bytes`` is a product-ahead crash.
        Its landed prefix is verified against the pinned generation before any
        new bytes are read, so the resume fetches only the gap.  A pinned
        generation that is no longer retained is never replaced by a newer one;
        the receipt keeps whatever prefix landed and records the rest as
        missing, with the reason attached.
        """
        path = receipt.path
        landed = path.stat().st_size if path.exists() else 0
        if verify_ahead and landed > receipt.committed_bytes:
            self.notes.append(
                f"{receipt.name}: product {landed}B ahead of receipt "
                f"{receipt.committed_bytes}B; verifying landed prefix"
            )
            try:
                expected = self.source.read(
                    receipt.bucket,
                    receipt.name,
                    receipt.generation,
                    0,
                    landed,
                    purpose="verify-product",
                )
            except GenerationUnavailable:
                # The prefix cannot be re-derived, but it is still what the
                # old batch landed. Keep it and make the gap explicit.
                receipt.committed_bytes = landed
                receipt.status = "pending-generation-missing"
                receipt.missing_ranges = [[landed, receipt.target_size]]
                receipt.unknown_coverage = self._unknown_coverage(receipt)
                self.save(receipt)
                self.notes.append(
                    f"{receipt.name}: generation {receipt.generation} no longer "
                    f"retained; kept {landed}B prefix, cannot verify it"
                )
                return receipt
            actual = path.read_bytes()
            if actual != expected:
                # Keep the bytes for forensics; never publish a mismatched prefix.
                receipt.status = "pending-prefix-mismatch"
                receipt.missing_ranges = [[0, receipt.target_size]]
                receipt.unknown_coverage = self._unknown_coverage(receipt)
                self.save(receipt)
                self.notes.append(f"{receipt.name}: landed prefix failed verification")
                return receipt
            receipt.committed_bytes = landed

        while receipt.committed_bytes < receipt.target_size:
            start = receipt.committed_bytes
            end = min(start + block_size, receipt.target_size)
            try:
                chunk = self.source.read(
                    receipt.bucket,
                    receipt.name,
                    receipt.generation,
                    start,
                    end,
                    purpose="resume",
                )
            except GenerationUnavailable:
                receipt.status = "pending-generation-missing"
                receipt.missing_ranges = [[start, receipt.target_size]]
                receipt.unknown_coverage = self._unknown_coverage(receipt)
                self.save(receipt)
                return receipt
            if len(chunk) != end - start:
                receipt.status = "pending-short-read"
                receipt.missing_ranges = [[start, receipt.target_size]]
                receipt.unknown_coverage = self._unknown_coverage(receipt)
                self.save(receipt)
                return receipt
            with open(path, "ab") as f:
                f.write(chunk)
                f.flush()
                os.fsync(f.fileno())
            receipt.committed_bytes = end
            # Product first, receipt second: a crash here leaves product-ahead.
            self.save(receipt)

        body = path.read_bytes()
        if len(body) != receipt.target_size:
            receipt.status = "pending-short-product"
            receipt.missing_ranges = [[len(body), receipt.target_size]]
            self.save(receipt)
            return receipt
        receipt.status = "settled"
        receipt.missing_ranges = []
        receipt.unknown_coverage = []
        receipt.product_sha256 = _digest(body)
        self.save(receipt)
        return receipt

    def _unknown_coverage(self, receipt):
        unknown = []
        if receipt.next_page_token is not None:
            unknown.append(f"{receipt.bucket}/page-after-{receipt.next_page_token}")
        for name in receipt.listed_objects:
            if name != receipt.name:
                unknown.append(f"{receipt.bucket}/{name}: body not held")
        return unknown

    def mark_coverage_unknown(self, receipt: ClaimReceipt, pages):
        receipt.unknown_coverage = list(pages)
        receipt.status = "pending"
        self.save(receipt)

    def daily_current_read(self, bucket, name, *, start=0, end=None):
        """Routine read of the live generation; never settles an old claim."""
        return self.source.read(
            bucket, name, None, start, end, purpose="daily-current"
        )

    def products(self):
        return sorted(p.name for p in self.workdir.glob("*.part"))


def build_sample(root):
    """Create the A/B sample used by the report and tests.

    A1: generation 7, 8192 bytes, front half already landed, receipt at 0.
    B1: generation 3, 2048 bytes, only the first 1024 bytes kept; the source
        now retains only generation 4, and B listing has only its first page.
    """
    root = Path(root)
    source = SampleSource()

    a1_gen7 = (b"0123456789abcdef" * 512)[:8192]
    source.put("A", "A1", 6, b"A1-older-generation" * 64, current=False)
    source.put("A", "A1", 7, a1_gen7)

    b1_gen3 = (b"B1-gen3-prefix-" * 128)[:2048]
    b1_gen4 = (b"B1-gen4-current-" * 192)[:3072]
    source.put("B", "B1", 3, b1_gen3, current=False)
    source.put("B", "B1", 4, b1_gen4)
    source.drop("B", "B1", 3)  # source now retains only generation 4
    source.put("B", "B2", 4, b"B2 current body")

    handover = Handover(source, root)
    handover.claim(
        "A",
        "A1",
        7,
        len(a1_gen7),
        prefix=a1_gen7[:4096],
        listed_objects=["A1"],
        next_page_token=None,
    )
    handover.claim(
        "B",
        "B1",
        3,
        len(b1_gen3),
        prefix=b1_gen3[:1024],
        listed_objects=["B1", "B2"],
        next_page_token="page-2",
        status="pending",
    )
    return source, handover


def run_sample(root):
    """Run the before/after/reopen sequence and return a plain report."""
    source, handover = build_sample(root)
    a1 = handover.load("A1")
    b1 = handover.load("B1")

    before = {
        "A1": a1.as_dict(),
        "B1": b1.as_dict(),
        "products": handover.products(),
    }

    a1 = handover.settle(a1)
    b1 = handover.settle(b1)
    b1.unknown_coverage = handover._unknown_coverage(b1)
    handover.save(b1)

    # A routine read of the live generation is allowed, but is labelled so it
    # can never be mistaken for bytes that settle the generation-3 claim.
    daily_b1 = handover.daily_current_read("B", "B1")
    after_reads = list(source.reads)

    # Reopen from disk: no state carried in memory.
    reopened = Handover(source, root)
    a1_again = reopened.settle(reopened.load("A1"))
    b1_again = reopened.load("B1")
    reopened.settle(b1_again)
    reopen_reads = source.reads[len(after_reads) :]

    report = {
        "before": before,
        "after": {
            "A1": a1.as_dict(),
            "B1": b1.as_dict(),
            "daily_current": {
                "object": "B/B1",
                "generation": source.current_generation("B", "B1"),
                "bytes": len(daily_b1),
                "admissible_for": ["daily-current"],
                "settled_into_old_batch": False,
            },
            "products": handover.products(),
        },
        "reopen": {
            "A1": a1_again.as_dict(),
            "A1_resume_reads": sum(
                1 for r in reopen_reads if r.name == "A1" and r.purpose == "resume"
            ),
            "A1_reads": len([r for r in reopen_reads if r.name == "A1"]),
            "B1": b1_again.as_dict(),
            "B1_reads": len([r for r in reopen_reads if r.name == "B1"]),
        },
        "reads": [r.as_dict() for r in source.reads],
        "notes": handover.notes,
    }
    return report


def _count_reads(reads, name, *, purpose=None):
    return sum(
        1
        for r in reads
        if r.name == name and (purpose is None or r.purpose == purpose)
    )


def format_report(report):
    """Render the report as stable, line-oriented text for a handover note."""
    lines = ["== before =="]
    for name in ("A1", "B1"):
        state = report["before"][name]
        lines.append(
            f"{name}: gen={state['generation']} product={state['product_bytes']}B "
            f"receipt_committed={state['committed_bytes']}B status={state['status']}"
        )
    lines.append("== after ==")
    for name in ("A1", "B1"):
        state = report["after"][name]
        lines.append(
            f"{name}: gen={state['generation']} product={state['product_bytes']}B "
            f"committed={state['committed_bytes']}B status={state['status']} "
            f"sha256={state['product_sha256']} missing={state['missing_ranges']} "
            f"unknown={state['unknown_coverage']}"
        )
    daily = report["after"]["daily_current"]
    lines.append(
        f"daily B/B1: gen={daily['generation']} bytes={daily['bytes']} "
        f"settled_into_old_batch={daily['settled_into_old_batch']}"
    )
    lines.append("== reads ==")
    for read in report["reads"]:
        lines.append(
            f"{read['purpose']:16} {read['object']} gen={read['generation']} "
            f"[{read['range'][0]},{read['range'][1]}) {read['outcome']} "
            f"{read['bytes']}B"
        )
    lines.append("== reopen ==")
    lines.append(f"A1 products={report['after']['products']}")
    lines.append(
        f"A1 status={report['reopen']['A1']['status']} "
        f"read_count={report['reopen']['A1_reads']} "
        f"resume_reads={report['reopen']['A1_resume_reads']}"
    )
    lines.append(
        f"B1 status={report['reopen']['B1']['status']} "
        f"read_count={report['reopen']['B1_reads']} "
        f"missing={report['reopen']['B1']['missing_ranges']}"
    )
    if report["notes"]:
        lines.append("== notes ==")
        lines.extend(report["notes"])
    return "\n".join(lines)


def main():
    import tempfile

    with tempfile.TemporaryDirectory() as root:
        print(format_report(run_sample(root)))


if __name__ == "__main__":
    main()
