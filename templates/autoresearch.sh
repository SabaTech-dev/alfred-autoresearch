#!/usr/bin/env bash
# autoresearch.sh — hardened wrapper for autoresearch benchmark commands (E1).
#
# This template is the piece that kills the "INFRA declares a script that
# does not exist" failure class: every benchmark invocation is validated
# for lock, timeout, budget and METRIC output before its result is trusted.
#
# Contract:
#   * runs the benchmark under `timeout` (per-iteration wall clock)
#   * fails loudly when the command emits no "METRIC name=value" lines
#   * holds an exclusive lock so two wrappers never run concurrently
#   * enforces a budget: max iterations + optional wall-clock cap
#   * --json appends a machine-readable summary line to stdout
#
# Usage:
#   autoresearch.sh [options] -- <benchmark command...>
#
# Options:
#   -t, --timeout SECONDS     per-iteration timeout (default: 600)
#   -n, --max-iterations N    number of iterations to run (default: 1)
#   -w, --wall-clock SECONDS  wall-clock budget for the whole loop
#                             (default: unlimited)
#   --json                    print a JSON summary line at the end
#   -h, --help                show this help
#
# Environment:
#   AUTORESEARCH_LOCK         lock file path (default: ./.autoresearch-wrapper.lock)
#
# Exit codes:
#   0    success (including a planned budget_exhausted stop)
#   1    validation failure: lock held, no METRIC lines, empty budget
#   2    usage error
#   124  the benchmark command timed out (timeout(1) convention)
#
# NOTE: command arguments after -- are space-joined and re-executed with
# `bash -c`; quote the whole command as a single argument for complex cases.

set -euo pipefail

TIMEOUT=600
MAX_ITERATIONS=1
WALL_CLOCK=""
JSON_MODE=0

usage() {
  sed -n '2,40p' "$0" | sed 's/^# \{0,1\}//'
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    -t|--timeout) TIMEOUT="${2:?--timeout needs a value}"; shift 2 ;;
    -n|--max-iterations) MAX_ITERATIONS="${2:?--max-iterations needs a value}"; shift 2 ;;
    -w|--wall-clock) WALL_CLOCK="${2:?--wall-clock needs a value}"; shift 2 ;;
    --json) JSON_MODE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    --) shift; break ;;
    *) echo "ERROR: unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [ "$#" -eq 0 ]; then
  echo "ERROR: no benchmark command given (use: autoresearch.sh -- <command>)" >&2
  exit 2
fi

CMD="$*"

# 1) Exclusive lock: fail fast instead of queueing behind another wrapper.
LOCK_FILE="${AUTORESEARCH_LOCK:-.autoresearch-wrapper.lock}"
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
  echo "ERROR: another autoresearch instance holds the lock ($LOCK_FILE)" >&2
  exit 1
fi

START_TS=$(date +%s)
ITERATIONS_DONE=0
STATUS="ok"
WORK_DIR=$(mktemp -d)
trap 'rm -rf "$WORK_DIR"' EXIT

i=1
while [ "$i" -le "$MAX_ITERATIONS" ]; do
  # Budget check before each iteration.
  if [ -n "$WALL_CLOCK" ]; then
    ELAPSED=$(( $(date +%s) - START_TS ))
    if [ "$ELAPSED" -ge "$WALL_CLOCK" ]; then
      if [ "$ITERATIONS_DONE" -eq 0 ]; then
        echo "ERROR: wall-clock budget (${WALL_CLOCK}s) exhausted before the first iteration" >&2
        exit 1
      fi
      STATUS="budget_exhausted"
      break
    fi
  fi

  OUT_FILE="$WORK_DIR/iter_${i}.out"
  set +e
  timeout "$TIMEOUT" bash -c "$CMD" >"$OUT_FILE" 2>&1
  CMD_RC=$?
  set -e

  if [ "$CMD_RC" -eq 124 ]; then
    cat "$OUT_FILE" >&2 || true
    echo "ERROR: timeout: command exceeded ${TIMEOUT}s (iteration $i)" >&2
    exit 124
  fi
  if [ "$CMD_RC" -ne 0 ]; then
    cat "$OUT_FILE" >&2 || true
    echo "ERROR: command failed with exit code $CMD_RC (iteration $i)" >&2
    exit "$CMD_RC"
  fi
  if ! grep -q "METRIC " "$OUT_FILE"; then
    cat "$OUT_FILE" >&2 || true
    echo "ERROR: command produced no 'METRIC name=value' lines (iteration $i)" >&2
    exit 1
  fi

  cat "$OUT_FILE"
  ITERATIONS_DONE=$((ITERATIONS_DONE + 1))
  i=$((i + 1))
done

if [ "$ITERATIONS_DONE" -eq 0 ] && [ "$STATUS" = "ok" ]; then
  echo "ERROR: no iterations executed (max_iterations=$MAX_ITERATIONS)" >&2
  exit 1
fi

WALL_SPENT=$(( $(date +%s) - START_TS ))
echo "autoresearch-wrapper: status=$STATUS iterations=$ITERATIONS_DONE wall_clock=${WALL_SPENT}s" >&2

if [ "$JSON_MODE" -eq 1 ]; then
  CMD_JSON=$(printf '%s' "$CMD" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g')
  printf '{"status":"%s","iterations":%d,"wall_clock_seconds":%d,"command":"%s"}\n' \
    "$STATUS" "$ITERATIONS_DONE" "$WALL_SPENT" "$CMD_JSON"
fi

exit 0
