# VERIFIED (L2 API verification 2026-10-21): Sigrity PowerSI.
# Headless batch S-parameter extraction and TraceCheck impedance/coupling/RLGC check.
# Run via:
#   PowerSI.exe -noui -b -tcl powersi_extract_and_tracecheck_batch.tcl
# Requires environment variable PSI_DIR pointing to the directory containing the .spd files.

set D $::env(PSI_DIR)
set rep [open "$D/psi_batch_report.txt" w]
proc log {msg} { global rep; puts $rep $msg; flush $rep }
proc step {name body} {
  if {[catch {uplevel 1 $body} res]} { log "FAIL $name : $res" } else { log "OK   $name : $res" }
}
log "start [clock format [clock seconds] -gmt 1]"

# 1. S-parameter extraction (writes <c>_saved_<mmddyy>_<hhmmss>_<pid>_S.s<N>p and .bnp)
foreach c {psiA psiB psiB_cu} {
  log "=== EXTRACTION $c ==="
  step ${c}_open    [list sigrity::open document "$D/$c.spd" {!}]
  step ${c}_wf      {sigrity::update workflow -product {PowerSI} -workflowkey {EXTRACTION} {!}}
  step ${c}_ts      {sigrity::update option -ResultFileHasTouchstone {1} {!}}
  step ${c}_me      {sigrity::update option -maxEdgeLength {0.5mm} {!}}
  step ${c}_save1   [list sigrity::save "$D/${c}_saved.spd" {!}]
  step ${c}_sim     {sigrity::begin simulation {!}}
  step ${c}_save2   [list sigrity::save "$D/${c}_saved.spd" {!}]
  step ${c}_close   [list sigrity::close document "$D/${c}_saved.spd" {!}]
}

# 2. TraceCheck on microstrip (PEC Conductivity=0 vs Cu Conductivity=5.8e7 S/m)
# Writes <tc>_Trace/<tc>_ImpSum_<ts>.csv, <tc>_ImpDetailed_<ts>.csv, and TraceCKResult_<ts>.xml
foreach tc {psi_tc_ms_pec psi_tc_ms_cu} {
  log "=== TRACECHECK $tc ==="
  step ${tc}_open   [list sigrity::open document "$D/$tc.spd" {!}]
  step ${tc}_wf     {sigrity::update workflow -product {PowerSI} -workflowkey {TraceCheck} {!}}
  step ${tc}_sel    {sigrity::update net selected 1 {SIG} {!}}
  step ${tc}_opt    {sigrity::update option -isCoupline {1} -isImpedance {1} -netsForTraceCheck {allSignal} {!}}
  step ${tc}_save1  [list sigrity::save "$D/${tc}_saved.spd" {!}]
  step ${tc}_sim    {sigrity::begin simulation {!}}
  step ${tc}_save2  [list sigrity::save "$D/${tc}_saved.spd" {!}]
  step ${tc}_close  [list sigrity::close document "$D/${tc}_saved.spd" {!}]
}

log "end [clock format [clock seconds] -gmt 1]"
close $rep
catch {sigrity::exit -nosave {!}}
exit 0
