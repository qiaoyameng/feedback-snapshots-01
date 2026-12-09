.. _weekly_settlement:

Weekly case settlement
======================

A weekly sign-off (``+/-/weekly``) publishes the cases each group takes for a
batch. The signed order gives every group three numbers: an **ideal share** of
seats, a **hard cap** on seats it can really claim, and a **budget** for the
batch. Some cases are approved for more than one group, and cases are reported
to the settlement from several systems.

Filing a case once
------------------

Every filing carries a real case number. ``/-/weekly/<batch>.json`` reports
how many sources filed each real case, and the same case never appears twice
in the actual list, no matter how many systems reported it.

Publishing the allocation
-------------------------

``/-/weekly/<batch>`` previews the allocation that would be signed. The
published allocation satisfies these rules in order:

1. It holds as many cases as fit within ``budget`` and the group caps. This is
   the fullest allocation within budget.
2. Among allocations holding that many cases, it has the smallest total
   absolute deviation between each group's seats and its ideal share.
3. Any remaining tie is settled by the case order: registered impact
   priority, then first received time, then the real case number.

A case approved for several groups is assigned to one group only, so it
spends one seat and one unit of budget.

For example, a batch with ideal shares ``1, 3.4, 1.6`` and a budget of ``6``
where group 1 holds one independent case and one case shared with groups 2
and 3 publishes three seats for group 1, three for group 2 and two for group
3 (total deviation ``0.8``).

Signed versions
---------------

``POST /-/weekly/<batch>/sign`` stores the preview as an immutable version.
``/-/weekly/<batch>/archive`` lists the versions, and
``/-/weekly/<batch>/archive/<revision>`` shows one of them. Its header,
``/archive/<revision>/group/<group>`` drill-down and
``/archive/<revision>.csv`` CSV all read the stored version, so they keep the
same shape from version to version.

A later responsibility vote (``POST /-/weekly/<batch>/late-vote``) is applied
before the next sign-off, so it only changes the new version: earlier
versions keep the archive page, header, drill-down and CSV they were signed
with.

Cases that have been claimed are not offered again. Signing again after a
claim publishes a new version, and the earlier version's totals and signed
evidence remain readable at their own revision.

Data model
----------

The state lives in the internal database, in the ``weekly_batches``,
``weekly_groups``, ``weekly_filings``, ``weekly_cases`` and
``weekly_reports`` tables. The allocation itself is the pure function
``datasette.weekly.allocate()``, and a signed report is rendered back to CSV
from the stored body by ``datasette.weekly.report_csv()``.
