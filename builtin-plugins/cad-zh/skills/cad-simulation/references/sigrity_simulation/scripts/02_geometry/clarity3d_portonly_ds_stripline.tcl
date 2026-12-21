# VERIFIED (L2 API verification 2026-10-21): Clarity 3D Workbench.
# Wave-port dispersion (Djordjevic-Sarkar vs constant dielectric), modal wave port (-type {1}) with radial
# integration line, wave-port accuracy/iteration targets, and <proj>_port_propagation.cur / <proj>_port_impedance.cur.
#
# CRITICAL FINDING:
# - Do NOT set -PortOnly {true} / -wave3DSettingWaveportOnly {1} on standalone 3D Workbench geometries:
#   it writes WAVEPORT_AMR 2 and FAST_WAVEPORT_SOLVE_ONLY 0 in <proj>.control, which triggers an internal
#   solver assertion (Mesh3D.cpp, Line: 21229, E1699: Load w3d mesh data error).
# - Instead, leave -PortOnly {false} / -wave3DSettingWaveportOnly {0} (WAVEPORT_AMR 1) on a short (e.g. 2 mm)
#   section: Clarity solves the 2D wave-port eigenvalue problem at every frequency and writes both
#   <proj>_port_propagation.cur (kz_real_imag = beta [rad/m], alpha [Np/m]) and <proj>_port_impedance.cur
#   (Zc_real_imag [Ohm]) alongside <proj>_FIT.S2P and <proj>.S2P.

set D $::env(CLARITY_OUT_DIR)
file mkdir $D
set rep [open $D/build_c_modal_report.txt w]
proc log {msg} { global rep; puts $rep $msg; flush $rep }
proc step {name body} {
  if {[catch {uplevel 1 $body} res]} { log "FAIL $name : $res" } else { log "OK   $name : $res" }
}

set p "$D/C_cyl_modal.3dem"
step new {sigrity::new file}
step saveas [list sigrity::saveAs file -file $p]
step unit {sigrity::set unit -length {mm} -frequency {GHz} -time {ns} -temperature {cel}}

# 1. Coax geometry (r_in = 0.5 mm, r_out = 2.0 mm, r_gnd = 2.5 mm, length = 2.0 mm)
step c_sig  {sigrity::create cylinder -axis {2} -position {0 0 0} -radius {0.5} -height {2.0} -geometryName {InnerSig}}
step c_diel {sigrity::create cylinder -axis {2} -position {0 0 0} -radius {2.0} -height {2.0} -geometryName {DielCyl}}
step c_gnd  {sigrity::create cylinder -axis {2} -position {0 0 0} -radius {2.5} -height {2.0} -geometryName {OuterGnd}}
step sub1   {sigrity::bool subtract -targetBodies {OuterGnd} -toolBodies {DielCyl} -cloneToolBeforeSubtract {1}}
step sub2   {sigrity::bool subtract -targetBodies {DielCyl} -toolBodies {InnerSig} -cloneToolBeforeSubtract {1}}

# 2. Djordjevic-Sarkar dispersive dielectric (er = 3.6, tan_d = 0.02 at 1 GHz)
step mat_d  {sigrity::add material -name {DielM} -type {Dielectric} -permittivity {3.6} -lossTangent {0.02}}
step mat_du {sigrity::update material -name {DielM} -BaseFreq {1e9} -LowFreqCorner {1e4} -HighFreqCorner {1e12}}
step mat_ds {sigrity::update materialDispersiveType -material {DielM} -type {2}}
step asg_d  {sigrity::update object -objects {{@ObjectMark DielCyl Part -1}} -property {Material} -value {DielM}}
step asg_s  {sigrity::update object -objects {{@ObjectMark InnerSig Part -1}} -property {Material} -value {Copper}}
step asg_g  {sigrity::update object -objects {{@ObjectMark OuterGnd Part -1}} -property {Material} -value {Copper}}

# 3. Nets
step net_s  {sigrity::add net -name {SIG} -type {3}}
step net_g  {sigrity::add net -name {GND} -type {2}}
step net_su {sigrity::update net -net {SIG} -addedGeometries {InnerSig}}
step net_gu {sigrity::update net -net {GND} -addedGeometries {OuterGnd}}

# 4. Bounding box (zero offsets so z = 0 and z = 2 mm faces lie on the domain boundary)
step bbox {sigrity::create bbox -xPositiveOffsetType {0} -xPositiveOffset {0} -xNegativeOffsetType {0} -xNegativeOffset {0} -yPositiveOffsetType {0} -yPositiveOffset {0} -yNegativeOffsetType {0} -yNegativeOffset {0} -zPositiveOffsetType {0} -zPositiveOffset {0} -zNegativeOffsetType {0} -zNegativeOffset {0}}

# 5. Modal wave ports (-type {1}) with radial integration lines from r = 0.5 mm to r = 2.0 mm
set f_p1 [lindex [sigrity::query faces -selectedBox {{-2.1 -2.1 -0.05} {2.1 2.1 0.05}} -objects {{@ObjectMark DielCyl Part -1}}] 0]
set f_p2 [lindex [sigrity::query faces -selectedBox {{-2.1 -2.1 1.95} {2.1 2.1 2.05}} -objects {{@ObjectMark DielCyl Part -1}}] 0]
step wp1 [list sigrity::add WavePort -faces [list $f_p1] -name {P1} -type {1} -PortImpedance {50} -StartPoint {0.5 0 0} -EndPoint {2.0 0 0}]
step wp2 [list sigrity::add WavePort -faces [list $f_p2] -name {P2} -type {1} -PortImpedance {50} -StartPoint {0.5 0 2.0} -EndPoint {2.0 0 2.0}]

# 6. Wave-port target accuracy & solver options (-PortOnly {false} for full solve + .cur generation)
step wp_acc {sigrity::update wavePort -Accuracy {0.001} -MaxIteration {12} -PortOnly {false}}
step solver {sigrity::update simulationSolverOption -wave3DSettingmetalType {0} -wave3DSettingTargetRelativeErrorForWaveport {0.001} -wave3DSettingmaxMeshIterationForWaveport {12} -wave3DSettingWaveportOnly {0}}
step freq1  {sigrity::add frequency -start {1} -end {10} -number {10} -distribution {0}}
step freq2  {sigrity::update frequency -solutionFrequency {10} -maxIterationNumber {2} -adaptiveConvergence {0.01}}
step save   [list sigrity::save file -file $p]

# 7. Solve (2 local CPUs)
step res    {sigrity::update DynamicClarity3dResource -smt {0} -local -cn {localhost} -cpus 2}
step sim    {sigrity::begin simulation}
step endsim {sigrity::end simulation}
step save2  [list sigrity::save file -file $p]
close $rep
catch {sigrity::close exe}
