# Envelope-first alert routing

`cloudevents.core.routing` decides where an alert goes (and whether it is
rejected) without decoding large payloads when the trustworthy envelope is
already sufficient. It operates on the SDK's existing `KafkaMessage` and
`HTTPMessage` types, so it sees exactly the messages the Kafka binary and HTTP
structured bindings produce.

## Model

* **Kafka binary** messages carry the whole envelope in `ce_` headers. The
  router reads only the headers; the message value is never touched for rules
  that the headers decide.
* **HTTP structured** messages carry the envelope in the body. The router scans
  only the top level of the JSON object and *skips* the `data` / `data_base64`
  member, so the payload dict is never materialized just to find `source`,
  `type`, `specversion`, etc. The full document is still validated, and
  `data_base64` decodability is checked, so a payload that only fails on decode
  is rejected exactly as a full read would reject it.
* Outer transport claims (for example `ce-` headers on a structured request) are
  kept separate from the body envelope. When they disagree, the contract's
  `resolve_conflict` (or `strict_fields`) decides the winner; the router never
  silently trusts either side.

## Decoding budget

`AlertRouter` only calls a full payload read when a `BodyRule` genuinely needs
the decoded value. A body rule may supply an `envelope_confirmed` predicate
that returns the same result the rule would have reached, letting the router
skip the read. `lazy=False` disables those confirmations and is the reference
"full read" mode: it always decodes for body rules, and must produce identical
decisions.

`router.stats().body_decodes` is the observable metric:

* a trusted Kafka-binary message decided by envelope rules contributes `0`,
* a structured message confirmed from a trusted assertion contributes `0`
  (only a structural scan happens),
* a message a body rule must arbitrate contributes `1`.

## Benchmark

`tests/test_core/test_routing/workload.py` generates a mixed Kafka/HTTP
workload (large plain and base64 bodies, corrupt payloads, v0.3 messages,
outer/body envelope conflicts, and body-only rules) and routes every message
twice — once `lazy=False` and once `lazy=True` — to compare:

```
python -m tests.test_core.test_routing.workload --count 100000
python -m tests.test_core.test_routing.workload --count 40000 --mode full
python -m tests.test_core.test_routing.workload --count 40000 --mode lazy
```

The tests in `test_mixed_load.py` assert the acceptance criteria: decision
parity, ≥80% fewer body decodes, mixed-load peak memory below 2/3 of the full
read, and slow-path p95 within 2x.
