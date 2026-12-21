#!/usr/bin/env bash
# License preflight: is at least one license server reachable, and is a seat free?
#
# Status: verified in the straight trace DCR benchmark (Cadence PowerDC seat
# check, Ansys server probe).
# A reachable port is not enough: when every seat is checked out the solver still
# fails (exit 254 for headless PowerDC). See Section 4 of
# references/linux_windows_parity_and_troubleshooting.md.
#
# Usage:
#   license_preflight.sh LICENSE_VAR FEATURE [LMUTIL]
#     LICENSE_VAR  name of the env var holding "port@host[:port@host...]",
#                  for example CDS_LIC_FILE or ANSYSLMD_LICENSE_FILE
#     FEATURE      FlexLM feature to count seats for (for example PowerDC);
#                  use "-" to skip the seat check
#     LMUTIL       path to lmutil (from the user's site config); optional
# Exit: 0 = at least one server up and a seat free (or seat check skipped),
#       2 = no server reachable, 3 = no free seat, 4 = usage error.
# Never prints the license variable's value.
#
#   license_preflight.sh --from-log PER_RUN_LOG
#     Seat check from a solver's per-run log, for hosts where lmstat cannot
#     resolve the license server's internal host name (HOST_NOT_FOUND) even
#     though checkout works (seen on the Windows execution host in the
#     straight trace DCR benchmark).
#     "Fetch License" followed by "is loaded" = seat obtained (exit 0);
#     "No license available" = no seat (exit 3).
set -u
if [ "${1:-}" = "--from-log" ]; then
  log=${2:?PER_RUN_LOG}
  if grep -q "No license available" "$log"; then echo "no seat (from log)"; exit 3; fi
  if grep -q "Fetch License" "$log" && grep -q "is loaded" "$log"; then
    echo "seat obtained (from log)"; exit 0
  fi
  echo "log inconclusive: $log"; exit 4
fi
var=${1:?LICENSE_VAR}; feature=${2:?FEATURE}; lmutil=${3:-}
spec=${!var:-}
[ -z "$spec" ] && { echo "$var is not set"; exit 4; }

up=0; total=0
IFS=':' read -r -a entries <<<"$spec"
for e in "${entries[@]}"; do
  [[ "$e" == *@* ]] || continue
  port=${e%%@*}; host=${e#*@}; total=$((total + 1))
  if timeout 5 bash -c "</dev/tcp/$host/$port" 2>/dev/null; then
    up=$((up + 1))
  fi
done
echo "license servers reachable: $up of $total"
[ "$up" -eq 0 ] && exit 2

if [ "$feature" = "-" ] || [ -z "$lmutil" ]; then
  echo "seat check skipped"
  exit 0
fi
line=$(timeout 120 "$lmutil" lmstat -c "$spec" -f "$feature" 2>/dev/null |
  awk -v f="$feature" '$0 ~ "Users of " f')
issued=$(sed -n 's/.*Total of \([0-9]*\) licenses\{0,1\} issued.*/\1/p' <<<"$line")
in_use=$(sed -n 's/.*Total of \([0-9]*\) licenses\{0,1\} in use.*/\1/p' <<<"$line")
echo "$feature seats: issued=${issued:-?} in_use=${in_use:-?}"
if [ -n "$issued" ] && [ -n "$in_use" ] && [ "$in_use" -lt "$issued" ]; then
  exit 0
fi
exit 3
