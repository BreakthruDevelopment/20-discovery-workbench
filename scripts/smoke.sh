#!/usr/bin/env bash
# Replay-demo smoke, and `--url` for the live check after deploy.
#
# The demo builds its own database in a fresh mkdtemp() directory. This script
# builds another one, points WB_DATABASE at it, and asserts the file is unchanged
# afterwards: the demo ignores that path rather than deleting anything there.
#
# `--url BASE [--build TAG]` is the live gate. Two of its checks exist to catch the one
# failure a post-deploy smoke is for -- the old revision still serving (#22):
#
#   * `--build` is compared against `/healthz`'s `build:` line. Pass the tag `apps.yaml`
#     pins, which is what the stack hands the function as APP_VERSION. Without it the
#     identity of the build that answered is reported and not checked, and the script says so.
#   * `GET /` is compared byte for byte against the committed coverage map, so run this from
#     the revision you deployed. The statement ids and file names are the part of that map
#     that does not change; the line numbers are the part that does, and a grep for the ids
#     passes against a map whose lines have all moved.
set -euo pipefail

root=$(cd "$(dirname "$0")/.." && pwd)
cd "$root"

usage() {
  echo "usage: scripts/smoke.sh [--url BASE_URL [--build EXPECTED_BUILD]]" >&2
  exit 2
}

fail() {
  echo "smoke: $1" >&2
  exit 1
}

if [[ "${1:-}" == "--url" ]]; then
  shift
  [[ $# -ge 1 && -n "${1:-}" ]] || usage
  base=${1%/}
  shift
  expected_build=${WB_EXPECT_BUILD:-}
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --build)
        [[ $# -ge 2 && -n "${2:-}" ]] || usage
        expected_build=$2
        shift 2
        ;;
      *) usage ;;
    esac
  done

  health=$(curl -fsS --max-time 30 "$base/healthz")
  grep -q '^version: 0\.1\.0$' <<<"$health" || fail "/healthz did not report version 0.1.0"
  grep -q '^replay: ok$' <<<"$health" || fail "/healthz did not report replay: ok"
  grep -q '^stop_reason: end_turn$' <<<"$health" || fail "/healthz did not end with end_turn"

  # Exactly one build line, and `${line#build: }` rather than a cut on whitespace: the
  # server sanitises the value, so a second line means something other than this server.
  build_line=$(grep '^build: ' <<<"$health" || true)
  [[ -n "$build_line" ]] || fail "/healthz reported no build line: a revision older than #22"
  [[ $(grep -c '^build: ' <<<"$health") -eq 1 ]] || fail "/healthz reported more than one build"
  build=${build_line#build: }
  if [[ -n "$expected_build" ]]; then
    if [[ "$build" != "$expected_build" ]]; then
      fail "the build that answered is $build, not the expected $expected_build"
    fi
  else
    echo "smoke: build $build answered; pass --build to check it against the deployed tag" >&2
  fi

  # /api/health too: that is the path deploy/aws.sh curls after applying. It re-checks every
  # ten seconds against the deployer's HEALTH_WAIT_SECONDS=150 and only then exits 3, under
  # DEPLOY_STRICT_HEALTH=1 -- which costs that commit two re-attempts at least 25 minutes
  # apart (three attempts in all) and fails the run for every AWS app in it. Checking only
  # /healthz would leave the live smoke green while the gate the deployer actually runs was
  # failing.
  alias_health=$(curl -fsS --max-time 30 "$base/api/health")
  [[ "$alias_health" == "$health" ]] || fail "/api/health answered a different body than /healthz"

  served=$(mktemp)
  trap 'rm -f "$served"' EXIT
  curl -fsS --max-time 30 -o "$served" "$base/"
  committed=$root/workbench/cli/exam_coverage.txt
  if [[ -f "$committed" ]]; then
    # The whole map, line numbers included. `diff` prints what moved before the failure.
    diff -u "$committed" "$served" \
      || fail "GET / is not this revision's committed coverage map"
  else
    # Not run from a checkout, so there is nothing to compare against: the ids and the file
    # names are all that can be asserted, and a stale map passes this branch.
    echo "smoke: no committed map beside the script; checking ids only" >&2
    map=$(cat "$served")
    for id in '1\.2' '1\.3' '5\.3' '5\.6'; do
      grep -q "^$id"$'\t' <<<"$map" || fail "GET / is missing statement ${id//\\/}"
    done
    grep -q 'workbench/coordinator/coordinator.py:' <<<"$map" || fail "GET / names no coordinator"
    grep -q 'workbench/readout/template.py:' <<<"$map" || fail "GET / names no readout template"
  fi
  exit 0
fi

if [[ $# -ne 0 ]]; then
  usage
fi

if ! command -v wb >/dev/null 2>&1; then
  echo "wb is not on PATH" >&2
  exit 1
fi

py=$(dirname "$(command -v wb)")/python
home=$("$py" -c 'import tempfile; print(tempfile.mkdtemp(prefix="wb-smoke-"))')
trap 'rm -rf "$home"' EXIT

export WB_SOURCES_ROOT="$root/sources"
export WB_SMOKE_HOME="$home"
"$py" - <<'PY'
import os
from pathlib import Path

from workbench.core.config import Config
from workbench.core.store import Store

home = Path(os.environ["WB_SMOKE_HOME"])
config = Config(
    database_path=home / "configured.sqlite3",
    sources_root=Path(os.environ["WB_SOURCES_ROOT"]),
)
with Store.open(config) as store:
    store.build()
PY
export WB_DATABASE="$home/configured.sqlite3"

checksums() {
  find "$home" -maxdepth 1 -name 'configured.sqlite3*' -print | sort | while read -r file; do
    cksum "$file"
  done
}

before=$(checksums)
out="$home/demo.out"
wb demo --principal lead-parrott --role lead | tee "$out"

require() {
  local pattern=$1
  if ! grep -q -e "$pattern" "$out"; then
    echo "smoke: expected pattern not in the demo output" >&2
    exit 1
  fi
}

require '^demo: replay$'
require '^documents: 8$'
require 'coverage: 5 question(s), 4 answered, 1 failed'
require 'GAP  q'
require 'claims: 7 verified, 1 not verified'
require 'conflicts: 1'
require 'exception handling: level unknown'
require 'invoice matching: level 2'
require 'recorded_verified: false'
require '^coverage_gaps_present:'
require '^state: final$'
require '^accept_gaps: true$'
require 'HLP-4901'

after=$(checksums)
if [[ "$before" != "$after" ]]; then
  echo "smoke: the configured database was modified" >&2
  exit 1
fi

out2="$home/demo2.out"
wb demo --principal lead-parrott --role lead >"$out2"
if ! cmp -s "$out" "$out2"; then
  echo "smoke: back-to-back demo output differed" >&2
  exit 1
fi
