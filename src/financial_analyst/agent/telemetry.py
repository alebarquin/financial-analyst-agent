"""Structured JSON logs (always redacted) and CloudWatch EMF metrics.

Metrics use the Embedded Metric Format: one JSON line on stdout that
CloudWatch Logs turns into custom metrics. No PutMetricData call, no extra
IAM permission, no extra request cost. One dimension set (``Service``) keeps
the custom-metric count (and cost) fixed.
"""

from __future__ import annotations

import json
import sys
import time
from typing import Any

from financial_analyst.redact import redact

SERVICE = "agent"
METRIC_NAMES = (
    "InputTokens",
    "OutputTokens",
    "EstimatedCostUsd",
    "AnalysisSuccess",
    "AnalysisFailure",
)
_UNITS = {
    "InputTokens": "Count",
    "OutputTokens": "Count",
    "EstimatedCostUsd": "None",
    "AnalysisSuccess": "Count",
    "AnalysisFailure": "Count",
}


def scrub(value: Any) -> Any:
    """Recursively redact strings (account ids, ARNs, e-mails, API hosts)."""
    if isinstance(value, str):
        return redact(value, 2_000)
    if isinstance(value, dict):
        return {str(k): scrub(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [scrub(v) for v in value]
    return value


def _write(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, default=str, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def log_event(message: str, level: str = "INFO", **fields: Any) -> None:
    _write(scrub({"level": level, "service": SERVICE, "message": message, **fields}))


def emit_metrics(namespace: str, values: dict[str, float | int], **properties: Any) -> None:
    """One EMF record. ``properties`` (e.g. ticker) are searchable, not dimensions."""
    metrics = {name: values[name] for name in METRIC_NAMES if name in values}
    if not metrics:
        return
    payload = {
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [
                {
                    "Namespace": namespace,
                    "Dimensions": [["Service"]],
                    "Metrics": [{"Name": n, "Unit": _UNITS[n]} for n in metrics],
                }
            ],
        },
        "Service": SERVICE,
        **metrics,
        **scrub(properties),
    }
    _write(payload)
