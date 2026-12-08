# frozen-string-literal: true

# Lists the four evidence questions and the acceptance checks that answer
# them, so an operator can jump straight to the relevant verdicts instead of
# reading the whole checks.json.
module Acceptance
  module Evidence
    QUESTIONS = [
      {
        question: 'Which database did the real SQL read, before and after decommission?',
        checks: %w[B2 M4 R5 P2 N4],
        reading: 'Schema attribution comes from SQLITE_AUTH events and from the ' \
                 'schema index on EXPLAIN cursor openings (p3 -> PRAGMA database_list). ' \
                 'The connection string is never the evidence.'
      },
      {
        question: 'How does the issue number constrain the version?',
        checks: %w[B4 B5 B5b P4b N5],
        reading: 'issue_no selects a unique write-once binding; the replayed row is ' \
                 'required to agree with that binding on batch, version, amount and ' \
                 'detail digest.  The version is verified, not used as a lookup key.'
      },
      {
        question: 'Are the two result sets a matched pair?',
        checks: %w[P3 P4 P4b],
        reading: 'Header and detail are resolved from the same bound batch, and the ' \
                 'detail sum and digest must reproduce the header.'
      },
      {
        question: 'Why is a passing ordinary query not evidence for decommission?',
        checks: %w[N1 N2 N3 N4],
        reading: 'A compat library that keeps only 9 passes the ordinary daily query ' \
                 'and fails the issued replay.  The same library succeeds only once ' \
                 'the historical snapshot is attached.'
      }
    ].freeze
  end
end
