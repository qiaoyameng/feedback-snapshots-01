# Net::IMAP

Net::IMAP implements Internet Message Access Protocol (IMAP) client
functionality.  The protocol is described in
[RFC3501](https://www.rfc-editor.org/rfc/rfc3501),
[RFC9051](https://www.rfc-editor.org/rfc/rfc9051) and various extensions.

## Installation

Add this line to your application's Gemfile:

```ruby
gem 'net-imap'
```

And then execute:

    $ bundle install

Or install it yourself as:

    $ gem install net-imap

## Usage

### Connect with TLS to port 993

```ruby
hostname = "mail.example.com"
username = "user@example.com"
password = "correct-horse-battery-staple"

imap = Net::IMAP.new(hostname, ssl: true)
imap.authenticate(:plain, username, password)
```

To authenticate with an OAuth2 access token:
```ruby
if imap.auth_capable?(:OAUTHBEARER)
  imap.authenticate(:OAUTHBEARER, username, oauth2_token)
elsif imap.auth_capable?(:XOAUTH2)
  imap.authenticate(:XOAUTH2, username, oauth2_token)
else
  raise "OAuth2 not supported?"
end
```

### List sender and subject of recent messages

```ruby
imap.examine('INBOX')
search_result = imap.uid_search(["SINCE", Date.today - 7])
imap.uid_fetch(search_result, "ENVELOPE").each do |fetch_data|
  envelope = fetch_data.envelope
  puts "#{envelope.from.first.name}: \t#{envelope.subject}"
end
```

### Move messages between two dates to another mailbox

```ruby
source      = "Mail/sent-mail"
destination = "Mail/sent-apr03"

# The "BEFORE" and "AFTER" search criteria are not inclusive.
since  = Date.parse("2003-04-01").prev_day
before = Date.parse("2003-05-01")

if imap.list("", destination).empty?
  imap.create(destination)
end
imap.select(source)
search_result = imap.uid_search(["SINCE", since, "BEFORE", before])
if imap.capable?(:MOVE) || imap.capable?(:IMAP4rev2)
  imap.uid_move(search_result, destination)
else
  # Atomic MOVE is not supported.  Copy, delete, and expunge.
  imap.uid_copy(search_result, destination)
  imap.uid_store(search_result, "+FLAGS", [:Deleted])
  if imap.capable?(:UIDPLUS) || imap.capable?(:IMAP4rev2)
    imap.uid_expunge(search_result)
  else
    # NOTE: This may expunge _other_ deleted messages, too.
    imap.expunge
  end
end
```

## Reassembling partial body fetches into an archive

`Net::IMAP::PartialArchive` reassembles `BODY[section]<offset>` partial
responses for one MIME part, tracks precise coverage and gaps, deduplicates
identical retransmissions, records overlapping byte conflicts, and writes an
archive with a JSON manifest of the real mailbox, message (UID/sequence) and
part (section) identities.

```ruby
identity = Net::IMAP::PartialArchive::Identity.new(
  mailbox: "INBOX", uid: 101, sequence: 5, section: [2], filename: "quote.pdf"
)
part = Net::IMAP::PartialArchive::PartAssembly.new(identity, expected_size: 8, encoding: "base64")
part.add(0, "QUJDR")          # head partial response
part.add(2, "JDR")            # identical retransmission of a covered segment
part.add(4, "RA==")           # tail response, identical overlap
part.decoded_data             # => "ABCD"
part.missing_ranges           # => []
```

A `Session` scopes chunks to one connected round and mailbox; late packets
after a disconnect or mailbox-label change go to `Session#history` instead of
the current round. `PartCatalog` derives identities and confirmed sizes from a
parsed `BODYSTRUCTURE`, and `Archiver` materializes deliverable files while
staging conflicted parts for review.

The deterministic two-round quote-attachment scenario (outer `QUJDRA==` →
`ABCD`, independently empty inner part, conflicting overlap range `[4, 5)`,
precise gap refetch, and a historical late packet) runs with:

```sh
ruby -Ilib bin/quote_archive --root archive
ruby -Ilib test/partial_archive_self_check.rb
```

## Development

After checking out the repo, run `bin/setup` to install dependencies. Then, run
`bin/test` to run the tests. You can also run `bin/console` for an interactive
prompt that will allow you to experiment.

To install this gem onto your local machine, run `bundle exec rake install`. To
release a new version, update the version number in `version.rb`, and then run
`bundle exec rake release`, which will create a git tag for the version, push
git commits and tags, and push the `.gem` file to
[rubygems.org](https://rubygems.org).

## Contributing

Bug reports and pull requests are welcome on GitHub at https://github.com/ruby/net-imap.
