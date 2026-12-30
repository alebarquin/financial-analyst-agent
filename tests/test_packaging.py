"""Guards for the Lambda package (source only, stdlib + boto3 from the runtime)."""

import ast
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from financial_analyst.ingest.runtime import Settings
from financial_analyst.ingest.store import latest_by_period

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "financial_analyst"
ALLOWED_THIRD_PARTY = {"boto3", "botocore", "financial_analyst"}


def _imports(path: Path) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module.split(".")[0])
    return names


@pytest.mark.parametrize("path", sorted(PACKAGE.rglob("*.py")), ids=lambda p: p.name)
def test_lambda_code_uses_only_stdlib_and_boto3(path):
    unexpected = {
        n
        for n in _imports(path)
        if n not in sys.stdlib_module_names and n not in ALLOWED_THIRD_PARTY
    }
    assert not unexpected, f"{path.name} imports {unexpected}"


def test_settings_from_env():
    s = Settings.from_env(
        {
            "TABLE_NAME": "t",
            "QUEUE_URL": "q",
            "TRACKED_FORMS": "10-K, 10-Q,",
            "BACKFILL_YEARS": "3",
            "SEC_MAX_RPS": "2",
        }
    )
    assert s.tracked_forms == ("10-K", "10-Q")
    assert (s.backfill_years, s.sec_max_rps, s.table_name) == (3, 2.0, "t")
    with pytest.raises(ValueError):
        Settings.from_env({"BACKFILL_YEARS": "50"})


def test_latest_by_period_prefers_latest_filing():
    rows = [
        {
            "period_type": "ANNUAL",
            "period_end": "2023-09-30",
            "filed": "2023-11-03",
            "accession": "a",
            "revenue": Decimal(1),
        },
        {
            "period_type": "ANNUAL",
            "period_end": "2023-09-30",
            "filed": "2024-11-01",
            "accession": "b",
            "revenue": Decimal(2),
        },
        {
            "period_type": "ANNUAL",
            "period_end": "2024-09-28",
            "filed": "2024-11-01",
            "accession": "b",
            "revenue": None,
        },
    ]
    latest = latest_by_period(rows)
    assert [r["period_end"] for r in latest] == ["2024-09-28", "2023-09-30"]
    assert latest[1]["revenue"] == Decimal(2)  # restated value from the newer filing
    assert latest[0]["revenue"] is None
