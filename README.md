# CSV

This library provides a complete interface to CSV files and data. It offers tools to enable you to read and write to and from Strings or IO objects, as needed.

## Installation

Add this line to your application's Gemfile:

```ruby
gem 'csv'
```

And then execute:

    $ bundle

Or install it yourself as:

    $ gem install csv

## Usage

```ruby
require "csv"

CSV.foreach("path/to/file.csv") do |row|
  # use row here...
end
```

## Documentation

- [API](https://ruby.github.io/csv/):  all classes, methods, and constants.
- [Recipes](https://ruby.github.io/csv/doc/csv/recipes/recipes_rdoc.html):  specific code for specific tasks.

## Development

After checking out the repo, run `ruby run-test.rb` to check if your changes can pass the test.

To install this gem onto your local machine, run `bundle exec rake install`. To release a new version, update the version number in `version.rb`, and then run `bundle exec rake release`, which will create a git tag for the version, push git commits and tags, and push the `.gem` file to [rubygems.org](https://rubygems.org).

## Contributing

Bug reports and pull requests are welcome on GitHub at https://github.com/ruby/csv.

### NOTE: About RuboCop

We don't use RuboCop because we can manage our coding style by ourselves. We want to accept small fluctuations in our coding style because we use Ruby.
Please do not submit issues and PRs that aim to introduce RuboCop in this repository.

## License

The gem is available as open source under the terms of [Ruby's license](COPYING) or the [2-Clause BSD License](LICENSE.txt).

See [COPYING](COPYING) and [LICENSE.txt](LICENSE.txt) for details.

## Archive

`CSV::Archive` is an opt-in layer for device archive scrolls. It leaves
regular CSV parsing and generation unchanged.

```ruby
records = CSV::Archive.read(
  scroll,
  headers: ["id", "note", "count"],
  types: ["identifier", "text", "integer"],
  identity: "id",
)
record = records.first
record.identity          #=> "007" (leading zeros preserved)
record["count"]          #=> 7
record.quoted            #=> [true, true, false]
record.byte_range        #=> 0...scroll.bytesize
record.fields[1].raw     #=> "\"note\""
```

A record whose quoted note is still open at the end of the available bytes
stays pending. Complete it with a page that starts at the confirmed boundary:

```ruby
reader = CSV::Archive.reader(headers: ["id", "note", "count"],
                             types: ["identifier", "text", "integer"],
                             identity: "id")
reader.feed(scroll)
record = reader.next_record
reader.continue(CSV::Archive.page(body, offset: reader.pending.offset,
                                  prefix: "tail", receipt: record.receipt))
```

A page with the wrong position or a non-matching prefix raises
`CSV::Archive::MismatchError`, which reports the original scroll offset and
line number. `CSV::Archive::Emitter` emits each confirmed record once, so a
reorder or a recovery never sends a confirmed record again.
