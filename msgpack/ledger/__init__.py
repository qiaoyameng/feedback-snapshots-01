"""Signed, re-partitioned MessagePack monthly ledger publications.

The package turns legacy monthly shards, where a key may appear many times
and amounts use either integer cents or decimal yuan text, into a signed
publication that records every occurrence, the explicit last-wins adoption
rule and exact amounts, with random-access reverse lookup back to the
original bytes.
"""

from .errors import (
    FrameError,
    JournalError,
    LedgerError,
    ManifestError,
    PublicationError,
    SignatureError,
)
from .frames import Keychain, ShardReader, ShardWriter, Signer
from .journal import Journal
from .key_index import KeyIndex
from .legacy import ArchiveView, Occurrence, write_legacy_shard
from .money import CENTS, YUAN_TEXT, amount_cents, canonical_yuan_text, decode_amount
from .publication import IOBudget, LookupResult, Publication, PublicationPaths, Publisher
from .signed import load_signed, read_signed, sign_file, verify_signed_file, write_signed

__all__ = [
    "CENTS",
    "FrameError",
    "IOBudget",
    "Journal",
    "JournalError",
    "KeyIndex",
    "Keychain",
    "LedgerError",
    "LookupResult",
    "ManifestError",
    "Occurrence",
    "Publication",
    "PublicationError",
    "PublicationPaths",
    "Publisher",
    "YUAN_TEXT",
    "ShardReader",
    "ShardWriter",
    "Signer",
    "amount_cents",
    "canonical_yuan_text",
    "decode_amount",
    "load_signed",
    "read_signed",
    "sign_file",
    "verify_signed_file",
    "write_legacy_shard",
    "write_signed",
]
