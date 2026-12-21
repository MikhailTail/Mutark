# VERIFIED (L2 API verification 2026-10-21): Sigrity PowerDC.
# Headless batch Resistance Measurement (RM) with multi-node CSV pin groups, Accuracy Mode,
# and IR-Drop with VRM/Sink excitation and 2D spatial ASCII grid export.
# Run via:
#   PowerDC.exe -noui -b -PSPowerDC -tcl powerdc_rm_accuracy_irdrop_batch.tcl
# (Legacy wrapper form, not re-run in the L2 campaign:
#   SigritySuiteCon.exe --powerdc -noui -b -PSPowerDC -tcl powerdc_rm_accuracy_irdrop_batch.tcl)
# Requires environment variable PDC_DIR pointing to the directory containing pdc_test.spd,
# pdc_irdrop.spd, and rm_multi.csv.
#
# Format of rm_multi.csv (semicolon-delimited parallel pin groups):
#   Item Name,Measure Type,Positive Pin/Net,Negative Pin/Net,Resistance,inductance
#   R_SINGLE,L2L,U1.1,U2.1,0,0
#   R_MULTI,L2L,U1.1;U1.2,U2.1;U2.2,0,0

set D $::env(PDC_DIR)
set rep [open "$D/pdc_batch_report.txt" w]
proc log {msg} { global rep; puts $rep "[clock format [clock seconds] -format %H:%M:%S -gmt 1] $msg"; flush $rep }
proc step {name body} {
  if {[catch {uplevel 1 $body} res]} { log "FAIL $name : $res" } else { log "OK   $name : $res" }
}

# 1. Resistance Measurement with single-pin and multi-pin (U1.1;U1.2) CSV groups
log "=== 1. PowerDC RM: Single vs Semicolon Multi-Pin Parallel Port ==="
step rm_open  [list sigrity::open document "$D/pdc_test.spd" {!}]
step rm_wf    {sigrity::update workflow -product {PowerDC} -workflowkey {ResistanceMeasurement} {!}}
step rm_warn  {sigrity::update option -suppressWarning {1} {!}}
step rm_mode  {sigrity::set pdcSimMode -ResistanceMeasurement {1} {!}}
step rm_n0    {sigrity::update net selected 0 -all {!}}
step rm_n1    {sigrity::update net selected 1 {SIG} {!}}
step rm_n2    {sigrity::update net selected 1 {GND} {!}}
step rm_mv1   {sigrity::move net {PowerNets} {SIG} {!}}
step rm_mv2   {sigrity::move net {GroundNets} {GND} {!}}
step rm_csv   [list sigrity::add pdcResist -csvfile "$D/rm_multi.csv" {!}]
step rm_temp  {sigrity::update option -GlobalTemperature {20} {!}}
step rm_edge  {sigrity::update option -MaxEdgeLength {5e-5} {!}}
step rm_auto1 {sigrity::update option -AutoSaveSimulationResult {1} -AutoSaveExcelResult {1} {!}}
step rm_auto2 {sigrity::update option -DisableSavingResult2OutputDirectory {0} {!}}
step rm_save1 [list sigrity::save "$D/pdc_rm_saved.spd" {!}]
step rm_sim   {sigrity::begin simulation {!}}
step rm_xml   [list sigrity::save pdcResults "$D/pdc_rm_SimulationResult.xml" {!}]
step rm_save2 [list sigrity::save "$D/pdc_rm_saved.spd" {!}]

# 2. Resistance Measurement with Accuracy Mode (3D via and pad-as-shape mesh refinement)
log "=== 2. PowerDC Accuracy Mode ==="
step acc_open  [list sigrity::open document "$D/pdc_test.spd" {!}]
step acc_wf    {sigrity::update workflow -product {PowerDC} -workflowkey {ResistanceMeasurement} {!}}
step acc_warn  {sigrity::update option -suppressWarning {1} {!}}
step acc_mode  {sigrity::set pdcSimMode -ResistanceMeasurement {1} {!}}
step acc_n0    {sigrity::update net selected 0 -all {!}}
step acc_n1    {sigrity::update net selected 1 {SIG} {!}}
step acc_n2    {sigrity::update net selected 1 {GND} {!}}
step acc_mv1   {sigrity::move net {PowerNets} {SIG} {!}}
step acc_mv2   {sigrity::move net {GroundNets} {GND} {!}}
step acc_set1  {sigrity::set pdcAccuracyMode {1} -MaxEdgeLength {5e-05} -Mesh3DViaSize {0.0001} {!}}
step acc_csv   [list sigrity::add pdcResist -csvfile "$D/rm_multi.csv" {!}]
step acc_temp  {sigrity::update option -GlobalTemperature {20} {!}}
step acc_auto1 {sigrity::update option -AutoSaveSimulationResult {1} -AutoSaveExcelResult {1} {!}}
step acc_auto2 {sigrity::update option -DisableSavingResult2OutputDirectory {0} {!}}
step acc_save1 [list sigrity::save "$D/pdc_acc_saved.spd" {!}]
step acc_sim   {sigrity::begin simulation {!}}
step acc_xml   [list sigrity::save pdcResults "$D/pdc_acc_SimulationResult.xml" {!}]
step acc_save2 [list sigrity::save "$D/pdc_acc_saved.spd" {!}]

# 3. IR-Drop with VRM/Sink excitation and automatic 2D spatial ASCII grid export (-autoExportDist2Txt {1})
# IR-drop method, not for DCR: use section 1 (Resistance Measurement) for any DC resistance.
# Writes <stem>_Result_Files_<ts>/<stem>_Distribution_Text_Files/Current_Density_<Layer>.txt,
# Voltage_<Layer>.txt, Power_Density_<Layer>.txt, and CSVFolder/GlobalViaCurrentDensity.csv
log "=== 3. PowerDC Current Density Export ==="
step cd_open  [list sigrity::open document "$D/pdc_irdrop.spd" {!}]
step cd_wf    {sigrity::update workflow -product {PowerDC} -workflowkey {IRDropAnalysis} {!}}
step cd_warn  {sigrity::update option -suppressWarning {1} {!}}
step cd_n0    {sigrity::update net selected 0 -all {!}}
step cd_n1    {sigrity::update net selected 1 {SIG} {!}}
step cd_n2    {sigrity::update net selected 1 {GND} {!}}
step cd_mv1   {sigrity::move net {PowerNets} {SIG} {!}}
step cd_mv2   {sigrity::move net {GroundNets} {GND} {!}}
step cd_vrm   {sigrity::add pdcVRM -auto -net {SIG,GND} -ckt {U1} -voltage {1} {!}}
step cd_snk   {sigrity::add pdcSink -auto -net {SIG,GND} -ckt {U2} -model {Equal Current} -voltage {1} -current {1} -autoAddNodesOnPads {Enable} {!}}
step cd_con1  {sigrity::add pdcConPlaneLayer {Signal$TOP} {!}}
step cd_con2  {sigrity::add pdcConPlaneLayer {Signal$BOTTOM} {!}}
step cd_dist1 {sigrity::update option -autoExportDist2Txt {1} {!}}
step cd_dist2 {sigrity::update option AutoExportDistFormat {1} {!}}
step cd_auto1 {sigrity::update option -AutoSaveSimulationResult {1} -AutoSaveExcelResult {1} -AutoSavePlotResult {1} {!}}
step cd_auto2 {sigrity::update option -DisableSavingResult2OutputDirectory {0} {!}}
step cd_temp  {sigrity::update option -GlobalTemperature {20} {!}}
step cd_edge  {sigrity::update option -MaxEdgeLength {5e-5} {!}}
step cd_save1 [list sigrity::save "$D/pdc_irdrop_saved.spd" {!}]
step cd_sim   {sigrity::begin simulation {!}}
step cd_xml   [list sigrity::save pdcResults "$D/pdc_irdrop_SimulationResult.xml" {!}]
step cd_save2 [list sigrity::save "$D/pdc_irdrop_saved.spd" {!}]

log "=== PDC BATCH ALL DONE ==="
close $rep
sigrity::exit -nosave {!}
