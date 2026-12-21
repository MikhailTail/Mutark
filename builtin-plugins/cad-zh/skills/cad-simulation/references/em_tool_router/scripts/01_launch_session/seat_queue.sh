#!/usr/bin/env bash
# Run queued solver cases one at a time, waiting for a free license seat.
#
# Status: verified in the straight trace DCR benchmark as a queue (the PowerDC
# solve itself never got a seat, so the run step below is UNVERIFIED for
# PowerDC).
# Rules learned the hard way:
#   * hold at most one seat: run cases serially;
#   * retry only on "No license available"; stop on parse errors such as
#     "Incomplete SPD file" (retrying a broken input burns seat windows);
#   * judge success by the result file, not the exit code.
#
# Usage:
#   seat_queue.sh MAX_WAIT_MIN RUN_CMD CASE [CASE ...]
#     RUN_CMD  a script taking one case name, writing results under runs/CASE/
#              (a wrapper around the vendor batch launcher)
# Reads LICENSE_VAR, FEATURE, LMUTIL, RESULT_GLOB from the environment
# (RESULT_GLOB example: "CSVFolder/Sink.csv").
set -u
here=$(cd "$(dirname "$0")" && pwd)
max_wait=${1:?MAX_WAIT_MIN}; run_cmd=${2:?RUN_CMD}; shift 2
deadline=$(( $(date +%s) + max_wait * 60 ))
status_file=${STATUS_FILE:-seat_queue.status}
log() { echo "[$(date -u +%H:%M:%S)] $*" | tee -a "$status_file"; }

for c in "$@"; do
  while :; do
    if "$here/license_preflight.sh" "$LICENSE_VAR" "$FEATURE" "${LMUTIL:-}" >>"$status_file"; then
      "$run_cmd" "$c" >>"$status_file" 2>&1
      if find "runs/$c" -path "*${RESULT_GLOB}" 2>/dev/null | grep -q .; then
        log "$c OK"; break
      fi
      if grep -rqsE 'Incomplete SPD file|At line [0-9]+' "runs/$c"/*.log; then
        log "$c PARSE ERROR: fix the input, not retrying"; break
      fi
      log "$c FAILED without result; see runs/$c"
    fi
    [ "$(date +%s)" -gt "$deadline" ] && { log "TIMEOUT waiting for a seat"; exit 3; }
    sleep 180
  done
done
log "QUEUE DONE"
