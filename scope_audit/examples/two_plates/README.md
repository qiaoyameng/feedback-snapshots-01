# Sample input for the scope audit

This example mirrors the prompt's two-plate case:

* plate A was measured and rejected by the supervisor;
* plate B measured samples 1, 2 and 3;
* samples 1 and 2 were submitted twice (once from each of two shards);
* the signed v1 license admits only B/2, so release is `1/1`;
* the signed v2 license adds B/3 as approved but not qualified, so release is
  `1/2`.

```sh
python -m scope_audit run --input scope_audit/examples/two_plates --output /tmp/scope-audit-demo
python -m scope_audit scopes --output /tmp/scope-audit-demo --version v2
python -m scope_audit lookup --output /tmp/scope-audit-demo --version v2 --sample B/2
```

Expected output for `scopes`:

```json
{
  "report_version": "v2",
  "scopes": {
    "planned": {"groups": ["A", "B"], "total": 5},
    "measured": {
      "conflicts": 0,
      "duplicates_collapsed": 2,
      "raw_occurrences": 7,
      "total": 5
    },
    "release": {"denominator": 2, "qualified": 1, "ratio": "1/2", "withdrawn": 0}
  }
}
```
