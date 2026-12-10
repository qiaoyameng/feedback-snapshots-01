# Legacy Single-Line Exchange Format

Some legacy synchronizers exchange business records as ordinary CSV, with the
restriction that each record occupies exactly one physical line. Field values may
contain line feeds, carriage returns, backslashes, quotes, and commas. The outer
CSV layer uses normal delimiter and quoting rules; a second, field-level escape
protocol keeps embedded line breaks out of the physical line.

SmarterCSV exposes this format as `SmarterCSV::Legacy` (also `SmarterCSV::LegacyReader`
and `SmarterCSV::LegacyWriter`).

## Field escapes

| In the field | Meaning |
|---|---|
| `\\` | one backslash |
| `\n` | LF (0x0A) |
| `\r` | CR (0x0D) |

Every other backslash sequence is invalid and causes the record to be rejected.
Encoding is canonical: a backslash, LF, and CR are always written as `\\`, `\n`,
and `\r`, so `decode(encode(value)) == value` for every field.

Values are preserved verbatim. Unlike the normal SmarterCSV pipeline, the legacy
reader does not strip whitespace, remove empty fields, or convert numbers — so
`"0042"` stays `"0042"` and `"01E3"` stays a string.

## Reading

```ruby
rows = SmarterCSV.legacy_process('exchange.csv', columns: 3)

rows.each do |record|
  p record.fields          # ["...", "...", "..."] — decoded values
  p record.byte_range      # 0...17 — original physical byte range
  p record.line_range      # 1..1  — original physical line range
end
```

The lower-level API streams a non-seekable source, one chunk at a time:

```ruby
reader = SmarterCSV::Legacy::Reader.new(io, columns: 3, on_reject: :collect)

reader.each do |record|
  sink.write(record.fields)
end

reader.rejections.each do |rejection|
  log(rejection.reason, rejection.byte_range, rejection.message)
end
```

`Reader#feed(chunk)` returns only complete records. A record split across chunk
boundaries stays pending until it is complete; nothing is emitted from a
half-received record. The output — one record per input record, field values,
and byte/line ranges — is identical whether the source is fed one byte at a time
or in large blocks.

## Rejections

| Reason | Cause |
|---|---|
| `:invalid_escape` | a dangling backslash or an escape other than `\\`, `\n`, `\r` |
| `:unclosed_quote` | the record ends while a quoted field is still open |
| `:insufficient_columns` | fewer fields than `columns:` / `headers:` requires |
| `:excess_columns` | more fields than required when `allow_extra_columns: false` |
| `:invalid_encoding` | bytes that are invalid in the configured encoding |

Each rejection carries the rejected record's original physical range plus
`fields` (when decoding got far enough), `field_index`, and `escape_offset`
(for invalid escapes). `on_reject:` accepts `:collect` (default for
`SmarterCSV.legacy_process`), `:raise`, `:skip`, or a callable.

## Checkpoints and resume

```ruby
checkpoint = reader.checkpoint
# => { format: :legacy_csv, input_identity: ..., byte_offset: 7,
#      record_count: 1, physical_record_count: 1, complete: false,
#      pending_start_byte: 7, pending_end_byte: 16, ... }

resumed = SmarterCSV::Legacy::Reader.new(io, input_identity: same_identity)
resumed.resume_from(checkpoint).each do |record|
  # only records that were not delivered before the checkpoint
end
```

`byte_offset` is the start of the first not-yet-delivered record. Resuming replays
from there, so previously delivered complete records are not delivered again.
`pending_range` reports the not-yet-valid tail when a record is truncated mid-byte,
mid-escape, or mid-quote.

A checkpoint from a different `input_identity:` raises `InputIdentityMismatch`.
The default identity is the expanded path for path inputs; supply an explicit
identity for streams.

## Writing

`SmarterCSV::Legacy::Writer` emits exactly one physical line per record:

```ruby
line = SmarterCSV::Legacy::Writer.render_fields(['a,b', "line\nbreak"], row_sep: "\n")
# => "\"a,b\",line\\nbreak\n"

SmarterCSV.legacy_write(records, row_sep: "\n")
```

The writer encodes each field first, then applies normal CSV quoting to the
encoded text, so embedded line breaks, commas, and quotes cannot break the
one-record-per-line guarantee.

## Memory

The reader keeps only the undelivered current record plus bounded chunk buffers.
Records already yielded are not retained; streaming a long source does not grow
peak resident memory with the number of records already sent.
