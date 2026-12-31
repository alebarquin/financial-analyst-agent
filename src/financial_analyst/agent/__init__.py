"""AI analyst agent (Phase 4): LangGraph + Amazon Bedrock over the ingested SEC data.

Deterministic metrics (``metrics.py``) and filing text (``filing_text.py``) feed
a bounded LangGraph tool loop (``graph.py``); red flags are grounded against the
computed numbers (``red_flags.py``) and runs are rate-limited and de-duplicated
(``guardrails.py``). Ships as a container image (``Dockerfile.agent``) because it
needs third-party libraries; the zip-packaged Lambdas never import it.
"""
