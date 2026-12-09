# Local test setup

From the repository root, install the pinned dependencies and run the focused local baseline.

```sh
BUNDLE_FROZEN=true .feedback/bundle-env install --quiet
.feedback/bundle-env exec rspec -Ilib -Ispec --options /dev/null -r ./spec/spec_helper spec/features/converters/value_converters_spec.rb spec/features/chunked/chunked_spec.rb
```

Measured on macOS in 0.772 seconds. Tests use local fixtures and require no external service.

## Reception acceptance regression (GSB1109-PERSONAL-63005)

The reviewable acceptance suite for the two legacy quote ports (Ruby reader vs the
genuinely enabled native C reader, `:backslash` vs `:double_quotes` dialects),
`#`-comment vs `#`-inside-a-multiline-field semantics, the exact rejection range
of a truncated unclosed row, UTF-8/line-ending/escape/quote bytes at block
boundaries, and chunked delivery with bounded retention lives in:

- `spec/features/acceptance/reception_regression_spec.rb`
- `spec/fixtures/acceptance/` (four deterministic fixtures)

The suite prints `SMARTER_CSV_READER_PORT=native_c|ruby` in its output and fails
the C matrix unless the C context parser is really used. It self-loads the
prebuilt bundle at `.gsb/ruby-extension` when present; to run with the GSB
runtime explicitly:

```sh
TMPDIR="$PWD/.gsb/tmp" \
RUBYLIB="$PWD/.gsb/ruby-extension" \
BUNDLE_GEMFILE="$PWD/.gsb/Gemfile" BUNDLE_PATH="$PWD/.gems" BUNDLE_FROZEN=true \
bundle exec rspec -Ilib -Ispec \
  spec/features/acceptance/reception_regression_spec.rb \
  spec/smarter_csv/guess_line_ending_spec.rb
```

The UTF-8-at-a-read-boundary regression in `guess_line_ending_spec.rb` fails on
the pre-fix `AutoDetection#guess_line_ending` fast counting path with
`ArgumentError: invalid byte sequence in UTF-8` and passes with the byte-safe
counting fix in `lib/smarter_csv/auto_detection.rb`.
