"""Ingest (Phase 2).

* ``scheduler``: daily Lambda that checks SEC EDGAR submissions for the watchlist
  and enqueues one SQS message per new 10-K / 10-Q (plus ``add_company``).
* ``worker``: SQS-triggered Lambda that fetches companyfacts XBRL and the primary
  document, normalizes key line items and stores them in DynamoDB and S3.

Only the standard library and boto3 (provided by the Lambda runtime) are used.
"""
