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

## Freight Archive (quarter / partition)

`Net::FTP::FreightArchive` (also available as top-level `FreightArchive` and
`Net::FTP#freight_archive`) layers a quarter/partition archiving workflow on
top of the existing single-file download API (`Net::FTP#getbinaryfile`). It
handles mixed MLSD/NLST sites, alias entry points that point at the same
business partition, listings that complete normally but omit entries, and
repeated runs with persistent partition receipts.

```ruby
report = FreightArchive.run(
  host: 'ftp.example.com',
  username: 'archive',
  password: 'secret',
  root: '/freight',            # top-level catalog (总目录)
  local_root: '/var/archive'   # data mirror + .freight-archive state
)

report.status_counts
# => {"complete"=>4, "fallback"=>1, "empty"=>1, "incomplete"=>1, "missing"=>1}
report.empty_directories     # directories whose listing read fully with 0 entries
report.fallback_directories  # MLSD unsupported -> NLST listing used
report.incomplete_directories# partial list vs the verified catalog manifest
report.missing_directories   # directory could not be entered (e.g. vanished mid-run)
report.reread_levels         # e.g. ["quarter", "partition"] on a later run
report.complete_coverage?    # every manifest partition reached a settled state
```

How coverage is settled:

- Every candidate directory is really entered (`CWD`) and its canonical
  location is recovered with `PWD`, so an alias route (for example
  `/freight/catalog/east-alias` -> `/freight/2026Q1/east`) merges onto the
  same canonical partition receipt as the quarter path.
- The root may carry a `freight-catalog.json` verified partition manifest
  (`quarters`, `partitions` with `version` and expected `files` with
  sizes/sha256, plus `aliases`). Listing completeness is checked against it,
  which detects a `226` listing that only returned part of the entries.
- Scans get independent statuses: `complete`, `empty`, `fallback` (MLSD
  rejected and NLST used), `incomplete` (manifest gaps or a listing that
  did not read to its end), and `missing`/`failed` for entry errors.
- Receipts live under `<local_root>/.freight-archive/receipts/<quarter>__<partition>.json`
  and record canonical path, real version (from a `VERSION` marker), every
  route, per-file delivery/checksum history and run numbers. Run ledgers are
  stored under `.freight-archive/runs/run-NNNN.json`; the previous run's
  unresolved targets drive explicit re-read records at the quarter and
  partition levels. Fully delivered, checksum-verified files are reused as
  `cached` and stay on the same receipt across runs and alias entries.

The scenario fixture (two-level tiny tree with same-named data, an alias
duplicate partition, an NLST-only directory, an empty directory, a truncated
list and a one-run missing directory) is implemented by
`test/lib/freight_archive_scenario.rb` and the scripted FTP server
`test/lib/freight_archive_scenario_server.rb`. The narrative tests are in
`test/net/ftp/test_freight_archive.rb`, and a runnable two-pass demo is:

```sh
ruby examples/freight_archive_scenario.rb
```

## Development

After checking out the repo, run `bin/setup` to install dependencies. Then, run `rake test` to run the tests. You can also run `bin/console` for an interactive prompt that will allow you to experiment.

To install this gem onto your local machine, run `bundle exec rake install`. To release a new version, update the version number in `version.rb`, and then run `bundle exec rake release`, which will create a git tag for the version, push git commits and tags, and push the `.gem` file to [rubygems.org](https://rubygems.org).

## Contributing

Bug reports and pull requests are welcome on GitHub at https://github.com/ruby/net-ftp.
