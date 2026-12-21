# VERIFIED (L2 API verification 2026-10-21): Clarity 3D Workbench.
# Batch setup & solve recipes contained in this script:
#   1. Global PMC exterior boundary (sigrity::update exteriorBoundary -BoundaryCondition {1}, BOUNDARY_TYPE 1)
#   2. Series lumped RLC sheet boundary (sigrity::assign RlcBoundaryCondition ... -IsSerial {true}, SI units;
#      note: parallel RLC -IsSerial {false} was not solved in L2)
#   3. Surface roughness import (.cmx with nested <Huray> and <ModHammerstad> models) and assignment
#      (sigrity::update materialUpperSurfaceRoughness / materialLowerSurfaceRoughness)
#   4. Far-field radiation setup (sigrity::update simulationFunctionRatio -enableFarField {true},
#      sigrity::add farFieldFrequency) and ASCII dump (sigrity::postprocess farFieldFile3D / farFieldFile)
#   5. 20-point logarithmic frequency sweep (-number {20} -distribution {1}); note that the accompanying
#      sigrity::update simulationMeshOption -signalNetMaxEdgeLength call is UNVERIFIED (batch step failed
#      with "Incorrect data type entered.", Project.xml echo only; re-verify before use).
# (Face-assigned PMC/ABC, per-net -enablePec, 60 GHz linear band, and simulationMode 1..5 were verified
# in separate L2 probes; see clarity3d_box_lumped_probe.tcl and the Clarity 3D reference doc.)

set D $::env(CLARITY_OUT_DIR)
file mkdir $D
set rep [open "$D/clarity3d_advanced_setup_report.txt" w]
proc log {msg} { global rep; puts $rep $msg; flush $rep }
proc step {name body} {
  if {[catch {uplevel 1 $body} res]} { log "FAIL $name : $res" } else { log "OK   $name : $res" }
}
proc solve_proj {p} {
  step open_$p [list sigrity::open file $p]
  step res_$p  {sigrity::update DynamicClarity3dResource -smt {0} -local -cn {localhost} -cpus 2}
  step sim_$p  {sigrity::begin simulation}
  step end_$p  {sigrity::end simulation}
  step sav_$p  [list sigrity::save file -file $p]
}

# Helper: build 20 x 15 x 0.5 mm parallel-plate cavity with 1 lumped sheet port at (2.5, 2.5) mm
proc build_base_cavity {p} {
  step new {sigrity::new file}
  step saveas [list sigrity::saveAs file -file $p]
  step unit {sigrity::set unit -length {mm} -frequency {GHz} -time {ns} -temperature {cel}}
  step b_bot {sigrity::create box -position {0 0 -0.1} -XSize {20} -YSize {15} -ZSize {0.1} -geometryName {Bot}}
  step b_top {sigrity::create box -position {0 0 0.5} -XSize {20} -YSize {15} -ZSize {0.1} -geometryName {Top}}
  step b_fil {sigrity::create box -position {0 0 0} -XSize {20} -YSize {15} -ZSize {0.5} -geometryName {Fill}}
  step b_ps  {sigrity::create rectangle -axis {0} -position {2.5 2.5 0} -length {0.5} -width {0.5} -geometryName {Psh}}
  step m_bot {sigrity::update object -objects {{@ObjectMark Bot Part -1}} -property {Material} -value {Copper}}
  step m_top {sigrity::update object -objects {{@ObjectMark Top Part -1}} -property {Material} -value {Copper}}
  step m_fil {sigrity::update object -objects {{@ObjectMark Fill Part -1}} -property {Material} -value {Vacuum}}
  step n_sig {sigrity::add net -name {SIG} -type {3}}
  step n_gnd {sigrity::add net -name {GND} -type {2}}
  step n_su  {sigrity::update net -net {SIG} -addedGeometries {Top}}
  step n_gu  {sigrity::update net -net {GND} -addedGeometries {Bot}}
  step bbox  {sigrity::create bbox -xPositiveOffsetType {0} -xPositiveOffset {0} -xNegativeOffsetType {0} -xNegativeOffset {0} -yPositiveOffsetType {0} -yPositiveOffset {0} -yNegativeOffsetType {0} -yNegativeOffset {0} -zPositiveOffsetType {0} -zPositiveOffset {0} -zNegativeOffsetType {0} -zNegativeOffset {0}}
  set f_top [lindex [sigrity::query faces -selectedBox {{2.4 2.4 0.45} {2.6 3.1 0.55}} -objects {{@ObjectMark Top Part -1}}] 0]
  set f_bot [lindex [sigrity::query faces -selectedBox {{2.4 2.4 -0.05} {2.6 3.1 0.05}} -objects {{@ObjectMark Bot Part -1}}] 0]
  step lport [list sigrity::add LumpedPort -name {P1} -PositiveFaces [list $f_top] -NegativeFaces [list $f_bot] -Impedance {50}]
  step freq1 {sigrity::add frequency -start {5} -end {15} -number {201} -distribution {0}}
  step freq2 {sigrity::update frequency -solutionFrequency {10} -maxIterationNumber {2} -adaptiveConvergence {0.01}}
  step save  [list sigrity::save file -file $p]
}

# 1. Global PMC exterior boundary (BOUNDARY_TYPE 1)
build_base_cavity "$D/B_ext1.3dem"
step ext1_bc {sigrity::update exteriorBoundary -BoundaryCondition {1}}
step ext1_sv [list sigrity::save file -file "$D/B_ext1.3dem"]
solve_proj "$D/B_ext1.3dem"

# 2. Series RLC internal sheet boundary (-Resistance 50 Ohm, -Inductance 1e-9 H, -Capacitance 1e-12 F, -IsSerial true)
build_base_cavity "$D/B_rlc.3dem"
step rlc_ext {sigrity::update exteriorBoundary -BoundaryCondition {1}}
step rlc_sh  {sigrity::create rectangle -axis {0} -position {10 7.5 0} -length {0.5} -width {0.5} -geometryName {RlcSh}}
set rf [lindex [sigrity::query faces -selectedBox {{9.9 7.4 -0.05} {10.1 8.1 0.55}} -objects {{@ObjectMark RlcSh Part -1}}] 0]
step rlc_asg [list sigrity::assign RlcBoundaryCondition -faces [list $rf] -Resistance {50} -Inductance {1e-9} -Capacitance {1e-12} -IsSerial {true} -Point1 {9 7.5 2.5} -Point2 {11 7.5 2.5}]
step rlc_sv  [list sigrity::save file -file "$D/B_rlc.3dem"]
solve_proj "$D/B_rlc.3dem"

# 3. Surface roughness from .cmx material library (Huray + Modified Hammerstad)
build_base_cavity "$D/B_rough.3dem"
step rough_lib [list sigrity::open library -materialFile "$D/rough_lib.cmx"]
step rough_m1  {sigrity::add material -name {Cu_top} -type {Conductor} -conductivity {5.8e7}}
step rough_m2  {sigrity::add material -name {Cu_bot} -type {Conductor} -conductivity {5.8e7}}
step rough_u1  {sigrity::update materialUpperSurfaceRoughness -material {Cu_top} -surfaceRoughness {Huray_test}}
step rough_l2  {sigrity::update materialLowerSurfaceRoughness -material {Cu_bot} -surfaceRoughness {MH_test}}
step rough_o1  {sigrity::update object -objects {{@ObjectMark Top Part -1}} -property {Material} -value {Cu_top}}
step rough_o2  {sigrity::update object -objects {{@ObjectMark Bot Part -1}} -property {Material} -value {Cu_bot}}
step rough_sv  [list sigrity::save file -file "$D/B_rough.3dem"]
solve_proj "$D/B_rough.3dem"

# 4. Far-field setup + BNF/R3D generation + postprocess farFieldFile3D / farFieldFile
build_base_cavity "$D/B_ff.3dem"
step ff_en   {sigrity::update simulationFunctionRatio -enableFarField {true}}
step ff_freq {sigrity::add farFieldFrequency -frequency {10}}
step ff_sv   [list sigrity::save file -file "$D/B_ff.3dem"]
solve_proj "$D/B_ff.3dem"
step ff_pp3d [list sigrity::postprocess farFieldFile3D -bnfFile "$D/B_ff.bnf" -frequencies {1e+10} -thetaDivision {10} -phiDivision {10} -farFieldFile "$D/B_ff_farfield3D.dat"]
step ff_pp2d [list sigrity::postprocess farFieldFile -bnfFile "$D/B_ff.bnf" -frequencies {1e+10} -cutAngle {0} -division {10} -planeType {0} -farFieldFile "$D/B_ff_farfield2D.dat"]

# 5. Logarithmic sweep (-number {20} -distribution {1} = 20 points total);
#    note: log_mesh (-signalNetMaxEdgeLength) is UNVERIFIED (fails in batch with "Incorrect data type entered."; re-verify before use)
build_base_cavity "$D/B_log.3dem"
step log_del  {sigrity::delete frequency -all}
step log_add  {sigrity::add frequency -start {5} -end {15} -number {20} -distribution {1}}
step log_mesh {sigrity::update simulationMeshOption -signalNetMaxEdgeLength {1} -isSignalNetMaxEdgeLength {1} -meshAlgorithm {0}}
step log_sv   [list sigrity::save file -file "$D/B_log.3dem"]
solve_proj "$D/B_log.3dem"

close $rep
catch {sigrity::close exe}
