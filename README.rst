=====================================================
s3transfer - An Amazon S3 Transfer Manager for Python
=====================================================

S3transfer is a Python library for managing Amazon S3 transfers.
This project is maintained and published by Amazon Web Services.

.. note::

  This project is not currently GA. If you are planning to use this code in
  production, make sure to lock to a minor version as interfaces may break
  from minor version to minor version. For a basic, stable interface of
  s3transfer, try the interfaces exposed in `boto3 <https://docs.aws.amazon.com/boto3/latest/guide/s3.html>`__

Transfer accounting
===================

``s3transfer.accounting`` exposes two independently recomputable measures
for reporting systems:

* ``wire_bytes`` counts request and response payload bytes this process
  actually moved. Upload retries increase it because the body is read again;
  server-side copies contribute zero because they send no local body.
* ``settled_bytes`` counts only the final artifact acknowledged by S3. For a
  multipart transfer it is the sum of the parts selected by the completion
  receipt, not every part response that succeeded along the way.

The ledger journals compact request and artifact receipts. A daily report can
be reopened from the journal alone, and a job that lost its completion
receipt can be backfilled with locally signed evidence without retaining the
request body in memory::

    ledger = TransferManager(client).accounting
    report = ledger.daily_report()
    evidence = ledger.evidence(job_id)
    ledger.backfill_artifact(job_id, byte_count=size, etag='"etag"')
