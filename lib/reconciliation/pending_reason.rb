# frozen_string_literal: true

module Reconciliation
  # Why an entry could not enter the official books and waits for review.
  module PendingReason
    # Supplier has no registered template, or no edition in force on the
    # issue date.
    TEMPLATE_REGISTRATION_MISSING = "template_registration_missing"
    # Source table carries no issue date, so no edition can be selected.
    ISSUE_DATE_MISSING = "issue_date_missing"
    # Display-normalized heading collides and this is not the approved
    # original column.
    HEADING_COLLISION = "heading_collision"
    # Applicable edition does not register the heading concept.
    HEADING_NOT_INTERPRETED = "heading_not_interpreted"
  end
end
