# Verified: Clarity 3D Workbench, L2 API verification 2026-10-21 (4 projects solved back to back).
# Solve several saved .3dem projects in one Workbench session (blocking per project).
# Env: CLARITY_OUT_DIR (folder), CLARITY_PROJECTS (space-separated project stems), CLARITY_CPUS (default 8).
# Run: Clarity3DWorkbench.exe -tcl <this.tcl> -b NOGRAPH
set D $::env(CLARITY_OUT_DIR)
set projs $::env(CLARITY_PROJECTS)
set cpus [expr {[info exists ::env(CLARITY_CPUS)] ? $::env(CLARITY_CPUS) : 8}]
set rep [open [file join $D solve_report.txt] a]
proc log {msg} { global rep; puts $rep "[clock format [clock seconds] -gmt 1 -format %H:%M:%S] $msg"; flush $rep }
foreach p $projs {
  set f [file join $D $p.3dem]
  if {[catch {sigrity::open file -file $f} r]} { log "FAIL open $p : $r"; continue } else { log "OK open $p" }
  # Required before begin simulation, else it aborts: "<proj>.config could not be found".
  if {[catch {sigrity::update DynamicClarity3dResource -smt {0} -local -cn {localhost} -cpus $cpus} r]} { log "FAIL resource $p : $r" }
  if {[catch {sigrity::begin simulation -fileName $f} r]} { log "FAIL begin $p : $r" } else { log "OK begin $p" }
  if {[catch {sigrity::end simulation -fileName $f} r]} { log "FAIL end $p : $r" } else { log "OK end $p" }
  if {[catch {sigrity::save file -file $f} r]} { log "FAIL save $p : $r" }
  # A solve that hangs at "Initializing simulation" in <proj>_run.log and writes no _FIT file = license lost.
  log "FIT present: [llength [glob -nocomplain -directory $D ${p}_FIT.S*P]]"
}
log "all done"
close $rep
catch {sigrity::close exe}
