#!/usr/bin/env bash
# kiln demo: cold build, no-op, early cutoff, real change, env change, tamper.
set -euo pipefail
cd "$(dirname "$0")"
DEMO="$(mktemp -d)/report"
cp -r examples/report "$DEMO"
echo "demo project: $DEMO"
echo

run() { echo "\$ $*"; "$@"; echo; }

echo "== 1. Cold build: all five targets run (banner and clean in parallel)"
run python3 -m kiln -C "$DEMO" build
cat "$DEMO/build/bundle.txt"
echo

echo "== 2. Rebuild with nothing changed: contents match, so nothing runs"
run python3 -m kiln -C "$DEMO" build

echo "== 3. Comment-only edit to the raw data"
echo "# exported again on friday" >> "$DEMO/data/raw.csv"
echo "clean rebuilds, but its output is byte-identical, so early cutoff"
echo "keeps stats, report, and bundle clean:"
run python3 -m kiln -C "$DEMO" build

echo "== 4. A real data change, explained before building"
sed -i.bak 's/fri,201/fri,260/' "$DEMO/data/raw.csv" && rm -f "$DEMO/data/raw.csv.bak"
run python3 -m kiln -C "$DEMO" explain clean
run python3 -m kiln -C "$DEMO" build --dry-run
run python3 -m kiln -C "$DEMO" build

echo "== 5. Env vars are part of the fingerprint"
run env REPORT_TITLE="Q4 report" python3 -m kiln -C "$DEMO" build

echo "== 6. Hand-editing a generated file is detected"
echo "tampered" >> "$DEMO/build/stats.json"
run python3 -m kiln -C "$DEMO" status

echo "== The dependency graph"
run python3 -m kiln -C "$DEMO" graph
echo "demo done. Project left at $DEMO"
