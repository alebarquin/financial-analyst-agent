"""Remediation agent: proposes code fixes for incidents that look like code bugs.

* ``store``: the DynamoDB items (remediation runs, the one-per-incident lock,
  the monthly cap counter) and the AI spend integration. Standard library +
  boto3 only: the API Lambda zip and the agent container both import it.
* ``runner``: the Claude Agent SDK run in GitHub Actions
  (``.github/workflows/remediate.yml`` -> ``scripts/run_remediation.py``) with
  a deterministic safety gate, then a branch + pull request for human review.
  ``claude_agent_sdk`` is imported lazily and is never installed in a Lambda.
"""
