# Verified: Clarity 3D Workbench (coax impedance benchmark, 2026-10-18).
# Build a coax with 2 terminal wave ports, set the 3D solver and sweep, save the .3dem.
# Parametric: every value comes from coax_vars.tcl (same folder, or $env(CLARITY_VARS)).
# Usage: Clarity3DWorkbench.exe -tcl clarity3d_coax_build.tcl -b NOGRAPH
# Each sigrity:: call is caught and logged OK/FAIL to $report_file.
set here [file dirname [file normalize [info script]]]
if {[info exists ::env(CLARITY_VARS)]} { source $::env(CLARITY_VARS) } else { source [file join $here coax_vars.tcl] }
set rep [open $report_file w]
proc log {msg} { global rep; puts $rep $msg; flush $rep }
proc step {name body} {
  if {[catch {uplevel 1 $body} res]} { log "FAIL $name : $res" } else { log "OK   $name : $res" }
}
log "start [clock format [clock seconds] -gmt 1]"
step new_file {sigrity::new file}
step save_as {sigrity::saveAs file -file $proj_file}
step mat_cu {sigrity::create material -name $mat_cond -conductivity $sig_cu}
step mat_d {sigrity::create material -name $mat_diel -permittivity $er_d -lossTangent $tand_d}
step cyl_inner {sigrity::create cylinder -axis {2} -height "$l_line mm" -position {0 mm; 0 mm; 0 mm} -radius "$r_in mm" -geometryName {Inner}}
step cyl_diel {sigrity::create cylinder -axis {2} -height "$l_line mm" -position {0 mm; 0 mm; 0 mm} -radius "$r_out mm" -geometryName {Diel}}
step sub_diel {sigrity::bool subtract -targetBodies {Diel} -toolBodies {Inner} -cloneToolBeforeSubtract {1}}
step cyl_shield {sigrity::create cylinder -axis {2} -height "$l_line mm" -position {0 mm; 0 mm; 0 mm} -radius "[expr {$r_out + $t_sh}] mm" -geometryName {Shield}}
step cyl_hole {sigrity::create cylinder -axis {2} -height "$l_line mm" -position {0 mm; 0 mm; 0 mm} -radius "$r_out mm" -geometryName {ShieldHole}}
step sub_shield {sigrity::bool subtract -targetBodies {Shield} -toolBodies {ShieldHole} -cloneToolBeforeSubtract {0}}
step parts {sigrity::query objectNames -type {Part}}
step m_inner {sigrity::update object -objects {{@ObjectMark Inner Part -1}} -property {Material} -value $mat_cond}
step m_shield {sigrity::update object -objects {{@ObjectMark Shield Part -1}} -property {Material} -value $mat_cond}
step m_diel {sigrity::update object -objects {{@ObjectMark Diel Part -1}} -property {Material} -value $mat_diel}
step net_sig {sigrity::add net -name {SIG} -type {3}}
step net_gnd {sigrity::add net -name {GND} -type {2}}
step net_sig_g {sigrity::update net -net {SIG} -addedGeometries {Inner}}
step net_gnd_g {sigrity::update net -net {GND} -addedGeometries {Shield}}
step bbox {sigrity::create bbox -xPositiveOffsetType {0} -xPositiveOffset {0} -xNegativeOffsetType {0} -xNegativeOffset {0} -yPositiveOffsetType {0} -yPositiveOffset {0} -yNegativeOffsetType {0} -yNegativeOffset {0} -zPositiveOffsetType {0} -zPositiveOffset {0} -zNegativeOffsetType {0} -zNegativeOffset {0}}
set rp [expr {($r_in + $r_out) / 2.0}]
step port1 {sigrity::create wavePort -faces [list [list @NoneBodyMark 1 Diel "$rp mm; 0 mm; 0 mm"]] -name {P1} -type {0}}
step port2 {sigrity::create wavePort -faces [list [list @NoneBodyMark 1 Diel "$rp mm; 0 mm; $l_line mm"]] -name {P2} -type {0}}
step solver {sigrity::update simulationSolverOption -wave3DSettingmetalType $metal_type -wave3DSettingmaxmeshTolerance $delta_s -wave3DSettingminimumConvergedIterations $min_conv -wave3DSettingmaxMeshIteration $max_pass -wave3DSettingWaveportOnly {0}}
step freq {sigrity::update simulationFrequencySettingOption -wave3DSettingsolutionfreq $f_adapt -freqBand [list [list linear $f_start $f_stop $f_step]]}
step basic {sigrity::update simulationBasicOptions -enableOutputTouchstone1 {1}}
step save {sigrity::save file -file $proj_file}
log "end [clock format [clock seconds] -gmt 1]"
close $rep
if {$exit_after} { catch {sigrity::close exe} }
