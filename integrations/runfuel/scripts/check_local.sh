#!/usr/bin/env bash
# Run the same quality gates as .github/workflows/ci.yml without GitHub Actions.
set -Eeuo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PYTHON="${PYTHON:-python3}"

if ! command -v "$PYTHON" >/dev/null 2>&1; then
  echo "Python was not found. Install Python 3.12 and set PYTHON=python3.12 if needed." >&2
  exit 1
fi

VERSION="$("$PYTHON" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
if [[ "$VERSION" != "3.12" ]]; then
  echo "RunFuel requires Python 3.12; found $VERSION (set PYTHON=python3.12)." >&2
  exit 1
fi

echo "== Installing test and audit dependencies =="
"$PYTHON" -m pip install -e ".[test]" pip-audit

echo "== Compile source =="
"$PYTHON" -m compileall -q src

echo "== Ruff =="
"$PYTHON" -m ruff check src tests --select E4,E7,E9,F

echo "== Pytest =="
"$PYTHON" -m pytest -q

echo "== Dependency audit =="
"$PYTHON" -m pip_audit --skip-editable

echo "All local RunFuel checks passed."
