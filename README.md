# Net::FTP

This class implements the File Transfer Protocol.  If you have used a
command-line FTP program, and are familiar with the commands, you will be
able to use this class easily.  Some extra features are included to take
advantage of Ruby's style and strengths.

## Installation

Add this line to your application's Gemfile:

```ruby
gem 'net-ftp'
```

And then execute:

    $ bundle install

Or install it yourself as:

    $ gem install net-ftp

## Usage

### Example 1

```ruby
ftp = Net::FTP.new('example.com')
ftp.login
files = ftp.chdir('pub/lang/ruby/contrib')
files = ftp.list('n*')
ftp.getbinaryfile('nif.rb-0.91.gz', 'nif.gz', 1024)
ftp.close
```

### Example 2

```ruby
Net::FTP.open('example.com') do |ftp|
  ftp.login
  files = ftp.chdir('pub/lang/ruby/contrib')
  files = ftp.list('n*')
  ftp.getbinaryfile('nif.rb-0.91.gz', 'nif.gz', 1024)
end
```

## Development

After checking out the repo, run `bin/setup` to install dependencies. Then, run `rake test` to run the tests. You can also run `bin/console` for an interactive prompt that will allow you to experiment.

To install this gem onto your local machine, run `bundle exec rake install`. To release a new version, update the version number in `version.rb`, and then run `bundle exec rake release`, which will create a git tag for the version, push git commits and tags, and push the `.gem` file to [rubygems.org](https://rubygems.org).

## Handover Intake

`lib/archive_intake.rb` provides a small, testable intake coordinator for
supplier drops where a payload (`P.csv`) and a handover note (`P.ready`) may
arrive in either order. Notes carry the date, archive number, monotonically
increasing revision, and the SHA-256 of the original bytes. Directories may
not expose `SIZE`, so completeness is judged from the transfer and digest,
not directory metadata.

```ruby
require "archive_intake"

session = ArchiveIntake::Session.new(root: "intake-state")
session.receive_data(path: "2026-12-01/P.csv", bytes: data, complete: true)
receipt = session.receive_note(path: "2026-12-01/P.ready", content: note_text)

receipt.status          # => :issued | :missing | :complete_but_mismatched
receipt.status_label    # => "已出件" | "缺件" | "完整但不匹配"
session.history(date: "2026-12-01", archive_id: "A-001")
```

Key behaviors:

- Complete payloads are stored under their digest, so a payload received
  before its note can still be issued when the note arrives later.
- Reuse across dates is limited to the same archive number. Two archive
  numbers that happen to share a digest keep independent publication and
  review states.
- A partial transfer is recorded as evidence of the attempt but is never
  admitted and never satisfies a note.
- A late, lower-version note is recorded in `history` as `stale` and cannot
  overwrite a revision already issued.
- `ArchiveIntake::CollectionPlan` lists per-file actions (`download`,
  `reuse`, `register_note`, `ambiguous`) and marks unknown-size transfers,
  so a crawl can wait for a note or reuse retained evidence instead of
  re-fetching.

## Contributing

Bug reports and pull requests are welcome on GitHub at https://github.com/ruby/net-ftp.
