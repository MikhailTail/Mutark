# Verified: Clarity 3D Workbench (coax impedance benchmark, 2026-10-18; 4 min 47 s
# for 485k unknowns on 8 CPUs). Open the saved .3dem, write the local computer-resource config
# (without it begin simulation aborts: "Clarity 3D setup configuration file <proj>.config could
# not be found"), solve (end simulation blocks until done), save.
# Usage: Clarity3DWorkbench.exe -tcl clarity3d_solve.tcl -b NOGRAPH
set here [file dirname [file normalize [info script]]]
if {[info exists ::env(CLARITY_VARS)]} { source $::env(CLARITY_VARS) } else { source [file join $here .. 02_geometry coax_vars.tcl] }
set rep [open $solve_report_file w]
proc log {msg} { global rep; puts $rep $msg; flush $rep }
log "start [clock format [clock seconds] -gmt 1]"
if {[catch {sigrity::open file -file $proj_file} r]} { log "FAIL open : $r" } else { log "OK open" }
if {[catch {sigrity::update DynamicClarity3dResource -smt {0} -local -cn {localhost} -cpus $n_cpus} r]} { log "FAIL resource : $r" } else { log "OK resource $r" }
log "config exists: [file exists [file rootname $proj_file].config]"
if {[catch {sigrity::begin simulation -fileName $proj_file} r]} { log "FAIL begin : $r" } else { log "OK begin simulation" }
if {[catch {sigrity::end simulation -fileName $proj_file} r]} { log "FAIL end : $r" } else { log "OK end simulation" }
if {[catch {sigrity::save file -file $proj_file} r]} { log "FAIL save : $r" } else { log "OK save" }
log "end [clock format [clock seconds] -gmt 1]"
close $rep
catch {sigrity::close exe}
