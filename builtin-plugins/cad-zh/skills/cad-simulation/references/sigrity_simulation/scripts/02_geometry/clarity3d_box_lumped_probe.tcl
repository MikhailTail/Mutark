# Verified: Clarity 3D Workbench, L2 API verification 2026-10-21 (build A + cavity B solves).
# Parametric box-based structure with sheet lumped ports. Shows the verified calls:
#   create box / bool subtract (tool-body list) / bool unite / create rectangle -axis / update object Material /
#   add net + update net (incl. per-net -enablePec / -metalType) / assign lumpedPort / create bbox with offsets /
#   update simulationSolverOption (metalType, maxmeshTolerance) / multi-band -freqBand.
# Exterior BC: the default outer surface is ABC (Project.xml ExteriorBoundaryCondition="2", <proj>.control BOUNDARY_TYPE 2).
#   -wave3DSettingexteriorBoundaryTyped{xm..zp} only accepts integers, is stored in Project.xml, and is IGNORED by the
#   solver (control BOUNDARY_TYPE_SIDE stays -1); do not use it.
# Run: Clarity3DWorkbench.exe -tcl <this.tcl> -b NOGRAPH   (env CLARITY_OUT_DIR = output folder)
set D $::env(CLARITY_OUT_DIR)
set name probe_ms4
# Geometry (mm): substrate L x W x h, copper t, two traces of width w at +/- s/2 centre offset.
set L 6.0; set W 3.0; set h 0.2; set t 0.035; set w 0.3; set yc 0.4
set er 3.6; set tand 0; set sig 5.8e7
set z0 50; set metal_type 0; set delta_s 0.0005; set max_pass 4
set bands {{linear 1e+08 2e+09 1e+08} {linear 2.5e+09 5e+09 5e+08}}; set f_adapt 5e+09
set off_y 1.0; set off_zp 1.5   ;# bbox offsets (project units)
file mkdir $D
set rep [open [file join $D ${name}_build_report.txt] w]
proc log {msg} { global rep; puts $rep $msg; flush $rep }
proc step {n body} { if {[catch {uplevel 1 $body} r]} { log "FAIL $n : $r" } else { log "OK   $n : $r" } }
proc mm {v} { return "$v mm" }
step new {sigrity::new file}
step saveas {sigrity::saveAs file -file [file join $D $name.3dem]}
step mcu {sigrity::create material -name {Cu_t} -conductivity $sig}
step md {sigrity::create material -name {Diel_t} -permittivity $er -lossTangent $tand}
set y0 [expr {-$W/2.0}]
step sub {sigrity::create box -position "[mm 0]; [mm $y0]; [mm 0]" -XSize [mm $L] -YSize [mm $W] -ZSize [mm $h] -geometryName {Sub}}
step gnd {sigrity::create box -position "[mm 0]; [mm $y0]; [mm -$t]" -XSize [mm $L] -YSize [mm $W] -ZSize [mm $t] -geometryName {Gnd}}
# Two ground holes removed in one subtract call (tool-body list).
step h1 {sigrity::create box -position "[mm [expr {$L/3.0}]]; [mm [expr {$y0+0.2}]]; [mm -$t]" -XSize [mm 0.2] -YSize [mm 0.2] -ZSize [mm $t] -geometryName {Hole1}}
step h2 {sigrity::create box -position "[mm [expr {2*$L/3.0}]]; [mm [expr {$y0+0.2}]]; [mm -$t]" -XSize [mm 0.2] -YSize [mm 0.2] -ZSize [mm $t] -geometryName {Hole2}}
step subtract {sigrity::bool subtract -targetBodies {Gnd} -toolBodies {Hole1 Hole2} -cloneToolBeforeSubtract {0}}
foreach {tr y} [list T1 $yc T2 [expr {-$yc}]] {
  step $tr [list sigrity::create box -position "[mm 0]; [mm [expr {$y-$w/2.0}]]; [mm $h]" -XSize [mm $L] -YSize [mm $w] -ZSize [mm $t] -geometryName $tr]
}
step stub {sigrity::create box -position "[mm [expr {$L/2.0-0.1}]]; [mm [expr {$yc+$w/2.0}]]; [mm $h]" -XSize [mm 0.2] -YSize [mm 0.2] -ZSize [mm $t] -geometryName {Stub}}
step unite {sigrity::bool unite -targetBody {T1} -toolBodies {Stub}}
# Port sheets in x = const planes (axis 0) between ground top (z 0) and trace bottom (z h). Use w = h (square) or check
# which in-plane direction -length/-width take for -axis 0 before relying on non-square sheets.
set k 0
foreach {x y} [list 0 $yc 0 [expr {-$yc}] $L $yc $L [expr {-$yc}]] {
  incr k
  step rect$k [list sigrity::create rectangle -axis {0} -position "[mm $x]; [mm [expr {$y-$w/2.0}]]; [mm 0]" -length [mm $w] -width [mm $h] -geometryName R$k]
}
foreach b {T1 T2 Gnd} { step m_$b [list sigrity::update object -objects [list [list @ObjectMark $b Part -1]] -property {Material} -value {Cu_t}] }
step m_sub {sigrity::update object -objects {{@ObjectMark Sub Part -1}} -property {Material} -value {Diel_t}}
step n1 {sigrity::add net -name {SIG1} -type {3}}; step n2 {sigrity::add net -name {SIG2} -type {3}}; step ng {sigrity::add net -name {GND} -type {2}}
step n1g {sigrity::update net -net {SIG1} -addedGeometries {T1}}
step n2g {sigrity::update net -net {SIG2} -addedGeometries {T2}}
step ngg {sigrity::update net -net {GND} -addedGeometries {Gnd}}
# Optional per-net PEC override (verified in A_pecnet.3dem with global METAL_TYPE 2):
# step n1_pec {sigrity::update net -net {SIG1} -enablePec {true}}
set k 0
foreach {x y} [list 0 $yc 0 [expr {-$yc}] $L $yc $L [expr {-$yc}]] {
  incr k
  step lp$k [list sigrity::assign lumpedPort -name P$k -face [list @NoneBodyMark 1 R$k "[mm $x]; [mm $y]; [mm [expr {$h/2.0}]]"] -impedance $z0 -vector {0; 0; 1}]
}
step bbox {sigrity::create bbox -xPositiveOffsetType {0} -xPositiveOffset {0} -xNegativeOffsetType {0} -xNegativeOffset {0} -yPositiveOffsetType {0} -yPositiveOffset $off_y -yNegativeOffsetType {0} -yNegativeOffset $off_y -zPositiveOffsetType {0} -zPositiveOffset $off_zp -zNegativeOffsetType {0} -zNegativeOffset {0}}
step solver {sigrity::update simulationSolverOption -wave3DSettingmetalType $metal_type -wave3DSettingmaxmeshTolerance $delta_s -wave3DSettingminimumConvergedIterations {1} -wave3DSettingmaxMeshIteration $max_pass -wave3DSettingWaveportOnly {0}}
step freq {sigrity::update simulationFrequencySettingOption -wave3DSettingsolutionfreq $f_adapt -freqBand $bands}
step save {sigrity::save file -file [file join $D $name.3dem]}
close $rep
catch {sigrity::close exe}
