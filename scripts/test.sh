#!/usr/bin/env bash
# Run the offline unit suite against a THROWAWAY state root.
#
# Why this exists: `python -m unittest discover -s tests` imports the test
# modules as top-level names, so `tests/__init__.py` never executes and cannot
# redirect anything. Without YMIR_DATA_DIR set here, the suite writes the live
# checkout: data/provider_health.json, data/route_shadow.jsonl,
# data/dealership/cache.json and rows appended to the hash-chained
# data/audit.sqlite3. scripts/selfupdate.sh runs this suite inside the
# production tree, which is the worst moment to mutate live state.
#
# tests/test_isolation.py fails loudly if the suite is ever run without this,
# so an unsafe run is a red test rather than silent corruption.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${YMIR_PY:-$DIR/.venv/bin/python}"
[ -x "$PY" ] || PY="python3"

SANDBOX="$(mktemp -d "${TMPDIR:-/tmp}/ymir-tests-XXXXXX")"
trap 'rm -rf "$SANDBOX"' EXIT
mkdir -p "$SANDBOX/data" "$SANDBOX/work"

export YMIR_DATA_DIR="$SANDBOX"

cd "$DIR"
exec "$PY" -m unittest discover -s tests -t . "$@"
