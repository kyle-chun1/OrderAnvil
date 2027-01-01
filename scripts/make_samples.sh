#!/bin/sh
# Generate three reports in a new folder; the second run is expected to exit 1.
cd "$(dirname "$0")/.." || exit 2
out=${1:-runs/samples}
[ ! -e "$out" ] || { echo "Choose a new output folder"; exit 2; }
mkdir -p "$out" || exit 2
orderanvil run --agent builtin:market-maker --scenario calm --seed 42 --out "$out/calm-market-maker" || exit 1
orderanvil run --agent builtin:reckless --scenario stale-feed --seed 42 --out "$out/stale-feed-reckless"
[ $? -eq 1 ] || exit 1
orderanvil replay --agent builtin:momentum --data src/orderanvil/data/fixture.csv --seed 42 --out "$out/replay-fixture-momentum" || exit 1
