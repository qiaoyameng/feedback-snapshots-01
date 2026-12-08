"""Site dual-channel CloudEvents intake and formal-receipt reconciliation.

This package implements the acceptance scenario for GSB1109-PERSONAL-62933:

* Two real CloudEvents binding channels (HTTP and AMQP), built on the
  ``cloudevents`` SDK binding converters.
* Layered site identity: the SDK-visible CloudEvents envelope source is kept
  separate from the channel transport marker and from the receipt-adjudicated
  business origin.
* An external issuance authority producing HMAC-signed authorization,
  source-association, equivalence and correction receipts.
* Authorization windows evaluated against the message issuance time so that
  early-issued messages arriving after a scope switch stay valid.
* Merge (``合件``) only when a formally signed equivalence receipt confirms
  that the evidence items are the same business fact.
* Per-channel isolated intake workers so a backlog on one channel cannot
  delay the other, plus idempotent retransmission and versioned correction.
* Hash-chained per-channel receipt journals that can be reopened
  independently, including from a fresh process.

Run the full acceptance with ``.venv/bin/python verify.py``.
"""

__version__ = "1.0.0"
