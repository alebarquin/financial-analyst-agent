"""Vendor the ZIP Lambdas' third-party packages (OpenTelemetry) for Terraform.

``data "archive_file" "lambda"`` (infra/envs/dev/ingestion.tf) zips the source
of ``src/financial_analyst`` plus every file of ``infra/envs/dev/.build/lambda-deps``
(git-ignored). This script fills that directory from ``requirements-lambda.txt``:

* ``pip install --target`` with ``--require-hashes --no-deps --only-binary=:all:``
  for ``linux/arm64`` and CPython 3.12 (the oldest runtime using the zip);
* pure-Python wheels only: any compiled file (``.so``) fails the build, because
  the same zip runs on python3.12 (api) and python3.13 (ingest, scheduler) and
  archive_file can only read UTF-8 text files;
* reproducible: install-time metadata that differs between pip versions
  (RECORD, INSTALLER, REQUESTED, direct_url.json), ``bin/`` and ``__pycache__``
  are removed, so the zip hash only changes when a pin changes;
* writes ``.faa-lambda-deps`` with the SHA-256 of requirements-lambda.txt; the
  Terraform precondition refuses to plan with missing or stale vendored files.

Usage (CI, CD and workstations, before ``terraform plan`` / ``apply``)::

    python3 scripts/build_lambda_deps.py

Standard library only (pip of the current interpreter). Touches nothing in AWS.
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REQUIREMENTS = ROOT / "requirements-lambda.txt"
OUTPUT = ROOT / "infra" / "envs" / "dev" / ".build" / "lambda-deps"
MARKER = ".faa-lambda-deps"
PLATFORM = "manylinux2014_aarch64"
PYTHON_VERSION = "3.12"
# Unzipped size guard: the Lambda code package limit is 250 MB, but the point
# is a small cold start. The pinned set is ~2.7 MB.
MAX_BYTES = 6 * 1024 * 1024
INSTALL_METADATA = frozenset({"RECORD", "INSTALLER", "REQUESTED", "direct_url.json"})
COMPILED_SUFFIXES = (".so", ".pyd", ".dylib", ".dll", ".pyc", ".pyo")


class BuildError(RuntimeError):
    pass


def requirements_digest(path: Path = REQUIREMENTS) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def pip_command(requirements: Path, target: Path) -> list[str]:
    return [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--quiet",
        "--disable-pip-version-check",
        "--no-input",
        "--no-cache-dir",
        "--no-compile",
        "--no-deps",
        "--require-hashes",
        "--only-binary=:all:",
        "--platform",
        PLATFORM,
        "--implementation",
        "cp",
        "--python-version",
        PYTHON_VERSION,
        "--target",
        str(target),
        "-r",
        str(requirements),
    ]


def normalize(target: Path) -> None:
    """Remove install-time, platform-specific and cache files."""
    bin_dir = target / "bin"
    if bin_dir.exists():
        shutil.rmtree(bin_dir)
    for path in sorted(target.rglob("__pycache__"), reverse=True):
        shutil.rmtree(path)
    for path in target.glob("*.dist-info/*"):
        if path.name in INSTALL_METADATA:
            path.unlink()


def verify(target: Path, max_bytes: int = MAX_BYTES) -> int:
    """Pure-Python, UTF-8 text files only, within the size guard. Returns the size."""
    total = 0
    for path in sorted(p for p in target.rglob("*") if p.is_file()):
        rel = path.relative_to(target)
        if path.suffix in COMPILED_SUFFIXES:
            raise BuildError(f"compiled file in the vendored packages: {rel}")
        data = path.read_bytes()
        try:
            data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise BuildError(f"non UTF-8 file (archive_file cannot read it): {rel}") from exc
        total += len(data)
    if total > max_bytes:
        raise BuildError(f"vendored packages are {total} bytes (> {max_bytes})")
    return total


def build(requirements: Path = REQUIREMENTS, output: Path = OUTPUT) -> int:
    if output.exists():
        shutil.rmtree(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(  # noqa: S603 - fixed interpreter and arguments
        pip_command(requirements, output), check=False, capture_output=True, text=True
    )
    if result.returncode != 0:
        raise BuildError(f"pip install failed:\n{result.stdout}{result.stderr}")
    normalize(output)
    size = verify(output)
    (output / MARKER).write_text(requirements_digest(requirements) + "\n")
    return size


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--requirements", type=Path, default=REQUIREMENTS)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args(argv)
    try:
        size = build(args.requirements, args.output)
    except BuildError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"vendored {args.requirements.name} into {args.output} ({size / 1024:.0f} KiB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
