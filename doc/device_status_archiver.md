# DeviceStatusArchiver

`DeviceStatusArchiver` (lib/device_status_archiver.rb) folds time-ordered
CSV windows of device status samples into archived status intervals. It is
built on top of this repository's CSV parser.

## Input

Each window is a CSV document with headers:

```
device_id,time,kind,status,covered_from
```

- `device_id` — device identifier.
- `time` — event time (epoch seconds or ISO8601).
- `kind` — `sample` (a status sample) or `stop` (a stop-sampling notice).
- `status` — status value (samples only).
- `covered_from` — coverage confirmation: the sample confirms the status
  back to this time.

## Semantics

- A status continuing across window boundaries archives as **one**
  interval.
- Two consecutive samples are continuous only when the later sample's
  `covered_from` reaches back to the previous sample's time. Without that
  confirmation a gap is archived — even when both samples carry the same
  status value.
- A stop-sampling notice breaks continuity: the open interval closes at
  the stop time, and coverage claims that would cross the stop are not
  honored. Same-status samples before and after a stop period still show
  a gap.
- Re-sent records (e.g. the previous window's last record repeated in the
  next window) are de-duplicated.
- Late events (e.g. a stop notice arriving in a later window) revise only
  the still-open tail segment of a device. Already closed segments are
  never touched; events older than the sealed frontier are rejected and
  counted in `stats[:rejected_late]`.
- Closed segments are emitted to the sink as soon as they close, so memory
  stays bounded by the open tail per device — not by the archived history.
  At 2M rows/day the archiver streams continuously (see
  benchmark/interval_archiver.rb).
- `snapshot` / `DeviceStatusArchiver.restore` allow stopping and
  restarting mid-stream, even at an open interval. The final archive is
  identical regardless of where window boundaries are placed.
- `reconciliation` balances archived interval durations + declared stop
  gaps + unconfirmed gaps against the source record span per device;
  `reconciled?` reports whether everything adds up.

## Usage

```ruby
require "device_status_archiver"

archiver = DeviceStatusArchiver.new(sink: CSV($stdout))
archiver.load_window(File.open("window_1.csv"))
archiver.load_window(File.open("window_2.csv"))
archiver.flush
archiver.reconciled? # => true
```

With `sink: nil` (default) emitted intervals are retained and inspectable
via `preview`; with a sink (`CSV`, IO, or callable) they stream out and
are forgotten. `preview` shows the current archive: emitted intervals
(retained mode) plus the open tail segments.

## Tests

```
ruby -Ilib -Itest test/device_status_archiver/test_device_status_archiver.rb
```

The tests use test-unit when available and fall back to a minimal bundled
shim (test/lib/mini_test_unit.rb) otherwise.
