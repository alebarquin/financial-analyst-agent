"""Versioned runtime AI config (+ audit log) in the single DynamoDB table.

Items:

* ``CONFIG#AI`` / ``CURRENT``            the active config (``version`` = N)
* ``CONFIG#AI`` / ``VERSION#000001`` ...  immutable snapshots, one per save / rollback
* ``AUDIT#AI_CONFIG`` / ``<iso>#<version>``  who changed what, when (``save`` | ``rollback``)
* ``DRY_RUN`` / ``<dry_run_id>``          short-lived dry-run status + result (7-day TTL)

Version 0 is the built-in default (env / ``catalog.DEFAULT_MODEL_ID``) used until
the first save. A save writes the snapshot, the new ``CURRENT`` and the audit
entry in ONE ``TransactWriteItems``; ``CURRENT`` is conditioned on the previous
version, so two concurrent saves can never both win.

Validation is strict and server-side: unknown fields are rejected, integers
must be real integers (no bools, floats or strings) within hard bounds, model
ids must be allowlisted (``catalog.py``) and core nodes cannot be disabled.

Cost controls (``ai_spend.py``, ``guardrails.py``) live here too:
``monthly_ai_warning_usd`` (soft warning + one SNS alert per month),
``monthly_ai_hard_stop_usd`` (automatic analyses are skipped above it) and
``daily_analysis_safety_limit`` (anti-runaway cap on analyses per UTC day) and
``max_triage_runs_per_day`` (incident triage runs per UTC day, default 10).
The remediation agent (GitHub Actions, ``financial_analyst/remediation``) reads
``remediation_model_id`` (one of ``catalog.REMEDIATION_MODEL_IDS``, default
Claude Haiku 4.5; disabled catalog entries such as Claude Haiku 5.5 are
rejected), ``max_remediations_per_month`` (1..50, default 5),
``remediation_effort`` (``low`` | ``medium`` | ``high`` -> ``MAX_THINKING_TOKENS``
0 / 4,000 / 10,000), ``remediation_max_turns`` (5..50, default 25) and
``remediation_max_tokens`` (input + output tokens per run, 20,000..400,000,
default 120,000).
The retired daily caps ``max_analyses_per_day`` / ``max_analyses_per_company_per_day``
(``LEGACY_FIELDS``) are accepted and ignored, so versions saved with them still
load and roll back, and their old values (20 / 3) never limit analyses again.
Shared by the agent (container) and the API Lambda (zip), so this module is
standard library + boto3 only (the zip has no Pydantic; ``tests/test_packaging.py``).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from financial_analyst.agent import catalog, graph_spec

CONFIG_PK = "CONFIG#AI"
CURRENT_SK = "CURRENT"
VERSION_PREFIX = "VERSION#"
AUDIT_PK = "AUDIT#AI_CONFIG"
DRY_RUN_PK = "DRY_RUN"
DRY_RUN_TTL_SECONDS = 7 * 86_400
HISTORY_LIMIT = 15

PROMPT_MAX_CHARS = 4_000
NOTE_MAX_CHARS = 240
ACTOR_MAX_CHARS = 128
AUDIT_PREVIEW_CHARS = 160

# Hard server-side bounds (inclusive) and defaults of the global caps.
BOUNDS: dict[str, tuple[int, int]] = {
    "max_output_tokens": (512, 6_144),
    "max_total_tokens": (8_000, 60_000),
    "max_tool_iterations": (1, 6),
    # Anti-runaway only (loops, replays): the monthly $ hard stop is the real limit.
    "daily_analysis_safety_limit": (1, 1_000),
    # Incident triage runs (kind triage) per UTC day: a separate, small counter.
    "max_triage_runs_per_day": (1, 100),
    # Remediation agent runs (code-fix PRs) per UTC calendar month.
    "max_remediations_per_month": (1, 50),
    # Claude Agent SDK ``max_turns`` and the input + output token budget of one run.
    "remediation_max_turns": (5, 50),
    "remediation_max_tokens": (20_000, 400_000),
}
DEFAULT_CAPS: dict[str, int] = {
    "max_output_tokens": 2_048,
    "max_total_tokens": 40_000,
    "max_tool_iterations": 4,
    "daily_analysis_safety_limit": 200,
    "max_triage_runs_per_day": 10,
    "max_remediations_per_month": 5,
    "remediation_max_turns": 25,
    "remediation_max_tokens": 120_000,
}
# Monthly AI spend thresholds in USD (UTC calendar month), cents precision.
USD_BOUNDS: dict[str, tuple[float, float]] = {
    "monthly_ai_warning_usd": (0.01, 1_000.0),
    "monthly_ai_hard_stop_usd": (0.01, 1_000.0),
}
DEFAULT_USD: dict[str, float] = {
    "monthly_ai_warning_usd": 3.0,
    "monthly_ai_hard_stop_usd": 5.0,
}
COST_FIELDS = (
    "monthly_ai_warning_usd",
    "monthly_ai_hard_stop_usd",
    "daily_analysis_safety_limit",
    "max_triage_runs_per_day",
    "remediation_model_id",
    "max_remediations_per_month",
    "remediation_effort",
    "remediation_max_turns",
    "remediation_max_tokens",
)
# Retired daily caps (20 / day, 3 / company / day): ignored wherever they appear.
LEGACY_FIELDS = ("max_analyses_per_day", "max_analyses_per_company_per_day")

EDITABLE_FIELDS = (
    "default_model_id",
    "default_effort",
    "max_output_tokens",
    "max_total_tokens",
    "max_tool_iterations",
    "monthly_ai_warning_usd",
    "monthly_ai_hard_stop_usd",
    "daily_analysis_safety_limit",
    "max_triage_runs_per_day",
    "remediation_model_id",
    "max_remediations_per_month",
    "remediation_effort",
    "remediation_max_turns",
    "remediation_max_tokens",
    "enabled_nodes",
    "node_overrides",
    "note",
)
META_FIELDS = ("version", "updated_at", "updated_by")
OVERRIDE_FIELDS = ("model_id", "effort", "system_prompt")


class ConfigValidationError(ValueError):
    """The config is invalid; ``errors`` lists safe, field-level messages."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


class ConfigConflictError(RuntimeError):
    """The active version changed since the client loaded it (reload and retry)."""


class ConfigNotFoundError(LookupError):
    """The requested version does not exist."""


class NoChangesError(ValueError):
    """The draft is identical to the active config."""


def utc_iso(now: datetime) -> str:
    return now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def version_sk(version: int) -> str:
    return f"{VERSION_PREFIX}{version:06d}"


def default_enabled_nodes() -> dict[str, bool]:
    return dict.fromkeys(graph_spec.OPTIONAL_NODES, True)


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class NodeConfigOverride:
    model_id: str | None = None
    effort: str | None = None
    system_prompt: str | None = None

    def is_empty(self) -> bool:
        return self.model_id is None and self.effort is None and self.system_prompt is None

    def as_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "effort": self.effort,
            "system_prompt": self.system_prompt,
        }


@dataclass(frozen=True)
class RuntimeAIConfig:
    version: int = 0
    default_model_id: str = catalog.DEFAULT_MODEL_ID
    default_effort: str = catalog.DEFAULT_EFFORT
    max_output_tokens: int = DEFAULT_CAPS["max_output_tokens"]
    max_total_tokens: int = DEFAULT_CAPS["max_total_tokens"]
    max_tool_iterations: int = DEFAULT_CAPS["max_tool_iterations"]
    monthly_ai_warning_usd: float = DEFAULT_USD["monthly_ai_warning_usd"]
    monthly_ai_hard_stop_usd: float = DEFAULT_USD["monthly_ai_hard_stop_usd"]
    daily_analysis_safety_limit: int = DEFAULT_CAPS["daily_analysis_safety_limit"]
    max_triage_runs_per_day: int = DEFAULT_CAPS["max_triage_runs_per_day"]
    remediation_model_id: str = catalog.DEFAULT_REMEDIATION_MODEL_ID
    max_remediations_per_month: int = DEFAULT_CAPS["max_remediations_per_month"]
    remediation_effort: str = catalog.DEFAULT_REMEDIATION_EFFORT
    remediation_max_turns: int = DEFAULT_CAPS["remediation_max_turns"]
    remediation_max_tokens: int = DEFAULT_CAPS["remediation_max_tokens"]
    enabled_nodes: dict[str, bool] = field(default_factory=default_enabled_nodes)
    node_overrides: dict[str, NodeConfigOverride] = field(default_factory=dict)
    updated_at: str | None = None
    updated_by: str | None = None
    note: str | None = None

    # -- per-node resolution (used by graph.py) -----------------------------
    def node_enabled(self, node: str) -> bool:
        if node in graph_spec.CORE_NODES:
            return True
        return bool(self.enabled_nodes.get(node, True))

    def override(self, node: str) -> NodeConfigOverride:
        return self.node_overrides.get(node) or NodeConfigOverride()

    def node_model(self, node: str) -> str:
        return self.override(node).model_id or self.default_model_id

    def node_effort(self, node: str) -> str | None:
        """Effort sent to the node's model; ``None`` for models without effort support."""
        model_id = self.node_model(node)
        if not catalog.supports_effort(model_id):
            return None
        return self.override(node).effort or self.default_effort

    def node_prompt(self, node: str) -> str:
        prompt = self.override(node).system_prompt
        return prompt if prompt else graph_spec.ALL_DEFAULT_PROMPTS.get(node, "")

    def with_run_overrides(self, model_id: str | None, effort: str | None) -> RuntimeAIConfig:
        """Per-run overrides (Step Functions input) on the default model / effort."""
        changes: dict[str, Any] = {}
        if model_id:
            changes["default_model_id"] = model_id
        if effort:
            changes["default_effort"] = effort
        return replace(self, **changes) if changes else self

    # -- serialization -----------------------------------------------------
    def editable_dict(self) -> dict[str, Any]:
        return {
            "default_model_id": self.default_model_id,
            "default_effort": self.default_effort,
            "max_output_tokens": self.max_output_tokens,
            "max_total_tokens": self.max_total_tokens,
            "max_tool_iterations": self.max_tool_iterations,
            "monthly_ai_warning_usd": self.monthly_ai_warning_usd,
            "monthly_ai_hard_stop_usd": self.monthly_ai_hard_stop_usd,
            "daily_analysis_safety_limit": self.daily_analysis_safety_limit,
            "max_triage_runs_per_day": self.max_triage_runs_per_day,
            "remediation_model_id": self.remediation_model_id,
            "max_remediations_per_month": self.max_remediations_per_month,
            "remediation_effort": self.remediation_effort,
            "remediation_max_turns": self.remediation_max_turns,
            "remediation_max_tokens": self.remediation_max_tokens,
            "enabled_nodes": {n: self.node_enabled(n) for n in graph_spec.OPTIONAL_NODES},
            "node_overrides": {
                n: o.as_dict() for n, o in sorted(self.node_overrides.items()) if not o.is_empty()
            },
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            **self.editable_dict(),
            "updated_at": self.updated_at,
            "updated_by": self.updated_by,
            "note": self.note,
        }

    @classmethod
    def builtin(
        cls,
        model_id: str | None = None,
        effort: str | None = None,
        **caps: int,
    ) -> RuntimeAIConfig:
        """Version 0: env / built-in defaults, caps clamped into the hard bounds."""
        values = {**DEFAULT_CAPS, **{k: v for k, v in caps.items() if k in BOUNDS}}
        clamped = {k: min(max(int(v), BOUNDS[k][0]), BOUNDS[k][1]) for k, v in values.items()}
        model = model_id if catalog.is_allowed(model_id) else catalog.DEFAULT_MODEL_ID
        chosen_effort = effort if effort in catalog.EFFORTS else catalog.DEFAULT_EFFORT
        return cls(default_model_id=model, default_effort=chosen_effort, **clamped)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
def _plain(value: Any) -> Any:
    """DynamoDB Decimals -> int (configs hold integers only)."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _opt_text(
    errors: list[str], name: str, value: Any, max_chars: int, *, blank_is_none: bool = True
) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        errors.append(f"{name} must be a string or null")
        return None
    if blank_is_none and not value.strip():
        return None
    if len(value) > max_chars:
        errors.append(f"{name} must be at most {max_chars} characters (got {len(value)})")
        return None
    if any(ord(c) < 32 and c not in "\n\r\t" for c in value):
        errors.append(f"{name} contains control characters")
        return None
    return value


def _model(errors: list[str], name: str, value: Any, *, required: bool) -> str | None:
    if value is None and not required:
        return None
    if not catalog.is_allowed(value):
        errors.append(
            f"{name} must be one of the allowlisted models: {', '.join(catalog.MODEL_IDS)}"
        )
        return None
    return str(value)


def _remediation_model(errors: list[str], value: Any) -> str:
    """An ENABLED remediation model (disabled catalog entries are rejected)."""
    if not catalog.is_remediation_model(value):
        errors.append(catalog.remediation_model_error("remediation_model_id", value))
        return catalog.DEFAULT_REMEDIATION_MODEL_ID
    return str(value)


def _remediation_effort(errors: list[str], value: Any) -> str:
    if value not in catalog.REMEDIATION_EFFORTS:
        errors.append(f"remediation_effort must be one of {', '.join(catalog.REMEDIATION_EFFORTS)}")
        return catalog.DEFAULT_REMEDIATION_EFFORT
    return str(value)


def _effort(errors: list[str], name: str, value: Any, *, required: bool) -> str | None:
    if value is None and not required:
        return None
    if value not in catalog.EFFORTS:
        errors.append(f"{name} must be one of {', '.join(catalog.EFFORTS)}")
        return None
    return str(value)


def _int(errors: list[str], name: str, value: Any) -> int:
    low, high = BOUNDS[name]
    if type(value) is not int:
        errors.append(f"{name} must be an integer between {low} and {high}")
        return DEFAULT_CAPS[name]
    if not low <= value <= high:
        errors.append(f"{name} must be between {low} and {high} (got {value})")
        return DEFAULT_CAPS[name]
    return value


def _usd(errors: list[str], name: str, value: Any) -> float:
    low, high = USD_BOUNDS[name]
    if type(value) not in (int, float) or not math.isfinite(value):
        errors.append(f"{name} must be a number of USD between {low:.2f} and {high:.2f}")
        return DEFAULT_USD[name]
    if not low <= value <= high:
        errors.append(f"{name} must be between {low:.2f} and {high:.2f} USD (got {value})")
        return DEFAULT_USD[name]
    if abs(value * 100 - round(value * 100)) > 1e-6:
        errors.append(f"{name} must have at most 2 decimal places (cents)")
        return DEFAULT_USD[name]
    return round(float(value), 2)


def _enabled_nodes(errors: list[str], value: Any) -> dict[str, bool]:
    nodes = default_enabled_nodes()
    if value is None:
        return nodes
    if not isinstance(value, dict):
        errors.append("enabled_nodes must be an object of node -> true/false")
        return nodes
    for node, enabled in value.items():
        if node in graph_spec.CORE_NODES:
            if enabled is not True:
                errors.append(f"enabled_nodes.{node}: core nodes cannot be disabled")
            continue
        if node not in graph_spec.OPTIONAL_NODES:
            errors.append(
                f"enabled_nodes.{node}: unknown node (optional nodes: "
                f"{', '.join(graph_spec.OPTIONAL_NODES)})"
            )
            continue
        if not isinstance(enabled, bool):
            errors.append(f"enabled_nodes.{node} must be true or false")
            continue
        nodes[node] = enabled
    return nodes


def _node_overrides(errors: list[str], value: Any) -> dict[str, NodeConfigOverride]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        errors.append("node_overrides must be an object of node -> override")
        return {}
    out: dict[str, NodeConfigOverride] = {}
    for node, raw in value.items():
        prefix = f"node_overrides.{node}"
        if node not in graph_spec.ALL_LLM_NODES:
            errors.append(
                f"{prefix}: only LLM nodes can be overridden "
                f"({', '.join(graph_spec.ALL_LLM_NODES)})"
            )
            continue
        if raw is None:
            continue
        if not isinstance(raw, dict):
            errors.append(f"{prefix} must be an object")
            continue
        unknown = sorted(set(raw) - set(OVERRIDE_FIELDS))
        if unknown:
            errors.append(f"{prefix}: unknown field(s) {', '.join(unknown)}")
            continue
        override = NodeConfigOverride(
            model_id=_model(errors, f"{prefix}.model_id", raw.get("model_id"), required=False),
            effort=_effort(errors, f"{prefix}.effort", raw.get("effort"), required=False),
            system_prompt=_opt_text(
                errors, f"{prefix}.system_prompt", raw.get("system_prompt"), PROMPT_MAX_CHARS
            ),
        )
        if not override.is_empty():
            out[node] = override
    return out


def parse_config(data: Any, *, trusted: bool = False) -> RuntimeAIConfig:
    """Validate a config object (client draft, or a stored item when ``trusted``).

    Client drafts may echo the read-only ``version`` / ``updated_at`` /
    ``updated_by`` fields; they are ignored (the server sets them). Missing
    editable fields take their defaults. The retired daily caps
    (``LEGACY_FIELDS``) are dropped, never mapped onto the safety limit.
    Raises ``ConfigValidationError``.
    """
    if not isinstance(data, dict):
        raise ConfigValidationError(["config must be a JSON object"])
    data = {k: v for k, v in _plain(data).items() if k not in LEGACY_FIELDS}
    errors: list[str] = []
    allowed = set(EDITABLE_FIELDS) | set(META_FIELDS)
    unknown = sorted(k for k in data if k not in allowed)
    if unknown:
        errors.append(f"unknown field(s): {', '.join(unknown)}")
    caps = {name: _int(errors, name, data.get(name, DEFAULT_CAPS[name])) for name in BOUNDS}
    usd = {name: _usd(errors, name, data.get(name, DEFAULT_USD[name])) for name in USD_BOUNDS}
    if usd["monthly_ai_warning_usd"] >= usd["monthly_ai_hard_stop_usd"]:
        errors.append("monthly_ai_warning_usd must be below monthly_ai_hard_stop_usd")
    config = RuntimeAIConfig(
        default_model_id=_model(
            errors, "default_model_id", data.get("default_model_id", catalog.DEFAULT_MODEL_ID),
            required=True,
        )
        or catalog.DEFAULT_MODEL_ID,
        default_effort=_effort(
            errors, "default_effort", data.get("default_effort", catalog.DEFAULT_EFFORT),
            required=True,
        )
        or catalog.DEFAULT_EFFORT,
        remediation_model_id=_remediation_model(
            errors, data.get("remediation_model_id", catalog.DEFAULT_REMEDIATION_MODEL_ID)
        ),
        remediation_effort=_remediation_effort(
            errors, data.get("remediation_effort", catalog.DEFAULT_REMEDIATION_EFFORT)
        ),
        enabled_nodes=_enabled_nodes(errors, data.get("enabled_nodes")),
        node_overrides=_node_overrides(errors, data.get("node_overrides")),
        note=_opt_text(errors, "note", data.get("note"), NOTE_MAX_CHARS),
        **caps,  # type: ignore[arg-type]
        **usd,  # type: ignore[arg-type]
    )  # fmt: skip
    if errors:
        raise ConfigValidationError(errors)
    if trusted:
        version = data.get("version", 0)
        config = replace(
            config,
            version=version if type(version) is int and version >= 0 else 0,
            updated_at=data.get("updated_at") if isinstance(data.get("updated_at"), str) else None,
            updated_by=data.get("updated_by") if isinstance(data.get("updated_by"), str) else None,
        )
    return config


# ---------------------------------------------------------------------------
# Diff
# ---------------------------------------------------------------------------
def _flatten(config: RuntimeAIConfig) -> dict[str, Any]:
    data = config.editable_dict()
    flat: dict[str, Any] = {
        k: v for k, v in data.items() if k not in ("enabled_nodes", "node_overrides")
    }
    for node in graph_spec.OPTIONAL_NODES:
        flat[f"enabled_nodes.{node}"] = data["enabled_nodes"][node]
    for node in graph_spec.ALL_LLM_NODES:
        override = config.override(node)
        for name in OVERRIDE_FIELDS:
            flat[f"node_overrides.{node}.{name}"] = getattr(override, name)
    return flat


def diff_configs(old: RuntimeAIConfig, new: RuntimeAIConfig) -> list[dict[str, Any]]:
    """Field-level changes ``[{field, old, new}]`` (version metadata and notes excluded)."""
    before, after = _flatten(old), _flatten(new)
    return [
        {"field": key, "old": before[key], "new": after[key]}
        for key in before
        if before[key] != after[key]
    ]


def _preview(value: Any) -> Any:
    if isinstance(value, str) and len(value) > AUDIT_PREVIEW_CHARS:
        return f"{value[:AUDIT_PREVIEW_CHARS].rstrip()}... ({len(value)} chars)"
    return value


def audit_changes(changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compact copy for the audit log (long prompts reduced to a preview)."""
    return [{**c, "old": _preview(c["old"]), "new": _preview(c["new"])} for c in changes]


def change_summary(changes: list[dict[str, Any]], limit: int = 4) -> str:
    if not changes:
        return "No field changes"
    names = [c["field"] for c in changes]
    head = ", ".join(names[:limit])
    return f"Changed {head}" + (f" and {len(names) - limit} more" if len(names) > limit else "")


# ---------------------------------------------------------------------------
# DynamoDB store
# ---------------------------------------------------------------------------
def _drop_none(value: Any) -> Any:
    """Drop ``None`` (DynamoDB has no null here) and store floats as ``Decimal``."""
    if isinstance(value, dict):
        return {k: _drop_none(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_drop_none(v) for v in value]
    if isinstance(value, float):
        return Decimal(str(value))
    return value


def _with_none(change: dict[str, Any]) -> dict[str, Any]:
    return {"field": change.get("field"), "old": change.get("old"), "new": change.get("new")}


def audit_view(item: dict[str, Any]) -> dict[str, Any]:
    item = _plain(item)
    return {
        "version": item.get("version"),
        "actor": item.get("actor"),
        "changed_at": item.get("changed_at"),
        "action": item.get("action"),
        "summary": item.get("summary"),
        "note": item.get("note"),
        "rollback_of": item.get("rollback_of"),
        "changes": [_with_none(c) for c in item.get("changes") or [] if isinstance(c, dict)],
    }


class RuntimeConfigStore:
    """Reads / writes the config partition. ``table`` is a boto3 Table resource."""

    def __init__(self, table: Any) -> None:
        self.table = table

    # -- reads -------------------------------------------------------------
    def _raw_item(self, sk: str) -> dict[str, Any] | None:
        item = self.table.get_item(Key={"PK": CONFIG_PK, "SK": sk}).get("Item")
        if not item:
            return None
        return {k: v for k, v in item.items() if k in set(EDITABLE_FIELDS) | set(META_FIELDS)}

    def _config_item(self, sk: str) -> RuntimeAIConfig | None:
        data = self._raw_item(sk)
        return parse_config(data, trusted=True) if data is not None else None

    def current(self) -> RuntimeAIConfig | None:
        """The active config, ``None`` before the first save (invalid items raise)."""
        return self._config_item(CURRENT_SK)

    def get_version(self, version: int) -> RuntimeAIConfig:
        config = self._config_item(version_sk(version))
        if config is None:
            raise ConfigNotFoundError(f"config version {version} not found")
        return config

    def list_versions(self, limit: int = HISTORY_LIMIT) -> list[dict[str, Any]]:
        resp = self.table.query(
            KeyConditionExpression=Key("PK").eq(CONFIG_PK) & Key("SK").begins_with(VERSION_PREFIX),
            ScanIndexForward=False,
            Limit=limit,
        )
        out = []
        for item in resp.get("Items", []):
            data = {k: v for k, v in item.items() if k in set(EDITABLE_FIELDS) | set(META_FIELDS)}
            try:
                config = parse_config(data, trusted=True)
            except ConfigValidationError:
                continue  # e.g. a model removed from the allowlist later
            out.append(
                {
                    "version": config.version,
                    "updated_at": config.updated_at,
                    "updated_by": config.updated_by,
                    "note": config.note,
                    "action": item.get("action") or "save",
                    "config": config.as_dict(),
                }
            )
        return out

    def list_audit(self, limit: int = HISTORY_LIMIT) -> list[dict[str, Any]]:
        resp = self.table.query(
            KeyConditionExpression=Key("PK").eq(AUDIT_PK),
            ScanIndexForward=False,
            Limit=limit,
        )
        return [audit_view(item) for item in resp.get("Items", [])]

    # -- writes ------------------------------------------------------------
    def save(
        self,
        draft: RuntimeAIConfig,
        *,
        actor: str,
        base: RuntimeAIConfig,
        now: datetime,
        expected_version: int | None = None,
        action: str = "save",
        rollback_of: int | None = None,
    ) -> tuple[RuntimeAIConfig, dict[str, Any]]:
        """Persist ``draft`` as version ``base.version + 1`` (snapshot + CURRENT + audit)."""
        if expected_version is not None and expected_version != base.version:
            raise ConfigConflictError(
                f"the active config is version {base.version}, not {expected_version}; "
                "reload and try again"
            )
        changes = diff_configs(base, draft)
        if not changes and action == "save":
            raise NoChangesError("the draft is identical to the active config")
        version = base.version + 1
        changed_at = utc_iso(now)
        actor = (actor or "unknown")[:ACTOR_MAX_CHARS]
        stored = replace(draft, version=version, updated_at=changed_at, updated_by=actor)
        summary = (
            f"Rolled back to version {rollback_of}" if action == "rollback" else ""
        ) or change_summary(changes)
        audit = {
            "version": version,
            "actor": actor,
            "changed_at": changed_at,
            "action": action,
            "summary": summary,
            "note": draft.note,
            "rollback_of": rollback_of,
            "changes": audit_changes(changes),
        }
        snapshot = _drop_none({**stored.as_dict(), "action": action})
        name = self.table.name
        try:
            self.table.meta.client.transact_write_items(
                TransactItems=[
                    {
                        "Put": {
                            "TableName": name,
                            "Item": {"PK": CONFIG_PK, "SK": version_sk(version), **snapshot},
                            "ConditionExpression": "attribute_not_exists(PK)",
                        }
                    },
                    {
                        "Put": {
                            "TableName": name,
                            "Item": {"PK": CONFIG_PK, "SK": CURRENT_SK, **snapshot},
                            "ConditionExpression": "attribute_not_exists(PK) OR #v = :prev",
                            "ExpressionAttributeNames": {"#v": "version"},
                            "ExpressionAttributeValues": {":prev": base.version},
                        }
                    },
                    {
                        "Put": {
                            "TableName": name,
                            "Item": _drop_none(
                                {
                                    "PK": AUDIT_PK,
                                    "SK": f"{changed_at}#{version:06d}",
                                    "type": "AI_CONFIG_AUDIT",
                                    **audit,
                                }
                            ),
                        }
                    },
                ]
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "TransactionCanceledException":
                raise ConfigConflictError(
                    "the config was changed concurrently; reload and try again"
                ) from exc
            raise
        return stored, audit

    def rollback(
        self, version: int, *, actor: str, base: RuntimeAIConfig, now: datetime
    ) -> tuple[RuntimeAIConfig, dict[str, Any]]:
        """Restore version ``version`` as a NEW version (history stays append-only)."""
        if version == base.version:
            raise NoChangesError(f"version {version} is already active")
        raw = self._raw_item(version_sk(version))
        if raw is None:
            raise ConfigNotFoundError(f"config version {version} not found")
        target = parse_config(raw, trusted=True)
        # Versions saved before the cost controls existed keep the ACTIVE
        # thresholds: rolling back a prompt must not silently move the budget.
        inherited = {name: getattr(base, name) for name in COST_FIELDS if name not in raw}
        draft = replace(target, note=f"Rollback to version {version}", **inherited)
        return self.save(
            draft, actor=actor, base=base, now=now, action="rollback", rollback_of=version
        )


def load_active_config(
    table: Any, fallback: RuntimeAIConfig, log: Any = None
) -> tuple[RuntimeAIConfig, str]:
    """``(config, source)``: the stored CURRENT config, else ``fallback`` (version 0).

    Never raises: a read error or an invalid stored item (e.g. a model removed
    from the allowlist) falls back to the built-in default and is logged.
    """
    try:
        current = RuntimeConfigStore(table).current()
    except (ClientError, ConfigValidationError) as exc:
        if log is not None:
            log("runtime config unavailable; using built-in default", error=type(exc).__name__)
        return fallback, "fallback"
    if current is None:
        return fallback, "builtin"
    return current, "dynamodb"
