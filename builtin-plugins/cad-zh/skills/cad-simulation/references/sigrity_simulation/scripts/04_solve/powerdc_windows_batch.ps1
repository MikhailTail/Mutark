# Run one Cadence PowerDC case headless on the Windows execution host.
# The default -ResultFile Sink.csv is the IR-drop method, not for DCR.
#
# Status: verified on the Windows execution host in the straight trace and via
# barrel DCR benchmarks
# (Cadence Sigrity PowerDC) with IR-drop workflow scripts (-ResultFile
# Sink.csv, the default). For DC resistance run the Resistance Measurement
# workflow with -ResultFile Resis.csv (the RM workflow itself is verified in the
# via barrel DCR benchmark; this wrapper has not yet been used with -ResultFile
# Resis.csv).
#
# Usage (on the execution host, from an SSH session or a scheduled task):
#   powershell -NoProfile -File powerdc_windows_batch.ps1 -CaseDir <local_sim_root>\<study>\cadence_powerdc -Case <study>_powerdc -PowerDcExe <path from site config>
#
# Rules learned in the straight trace and via barrel DCR benchmarks:
#   * The exit code is not trustworthy (0 even when the TCL aborts). Success
#     means CSVFolder\<ResultFile> exists (Sink.csv for IR-drop, Resis.csv for
#     the RM workflow).
#   * License and parse errors appear only in the per-run log
#     <case>_<date>_<time>_<pid>.log next to the .spd, not on stdout.
#   * Use Start-Process -Wait so the solver finishes before results are read.
#   * Poll on the expected solve time; never wait on one long timer. An L1 /
#     simple case solves in about 20 s, so the first check is at 60 s
#     (-FirstPollSeconds), then every -PollSeconds. The polling loop was added
#     after those runs and has not run yet (UNVERIFIED); the rest is verified.
param(
  [Parameter(Mandatory = $true)][string]$CaseDir,
  [Parameter(Mandatory = $true)][string]$Case,
  [Parameter(Mandatory = $true)][string]$PowerDcExe,
  [int]$TimeoutMinutes = 20,
  [int]$FirstPollSeconds = 60,
  [int]$PollSeconds = 60,
  [string]$ResultFile = 'Sink.csv'
)
$ProgressPreference = 'SilentlyContinue'
$tcl = Join-Path $CaseDir "$Case.tcl"
if (-not (Test-Path $tcl)) { Write-Output "missing TCL: $tcl"; exit 4 }

$start = Get-Date
$p = Start-Process -FilePath $PowerDcExe `
  -ArgumentList @('-noui', '-b', '-PSPowerDC', '-tcl', "`"$tcl`"") `
  -WorkingDirectory $CaseDir -PassThru -WindowStyle Hidden
$wait = $FirstPollSeconds
while (-not $p.WaitForExit($wait * 1000)) {
  $el = [int]((Get-Date) - $start).TotalSeconds
  $done = Get-ChildItem -Path $CaseDir -Recurse -Filter $ResultFile -ErrorAction SilentlyContinue |
    Select-Object -First 1
  Write-Output "poll t=${el}s running=yes result=$([bool]$done)"
  if ($el -ge $TimeoutMinutes * 60) {
    Stop-Process -Id $p.Id -Force
    Write-Output "TIMEOUT after $TimeoutMinutes min"
    exit 5
  }
  $wait = $PollSeconds
}
$elapsed = [int]((Get-Date) - $start).TotalSeconds
Write-Output "exit=$($p.ExitCode) elapsed=${elapsed}s (exit code alone proves nothing)"

$sink = Get-ChildItem -Path $CaseDir -Recurse -Filter $ResultFile -ErrorAction SilentlyContinue |
  Select-Object -First 1
$log = Get-ChildItem -Path $CaseDir -Filter "$Case*_*.log" -ErrorAction SilentlyContinue |
  Sort-Object LastWriteTime -Descending | Select-Object -First 1
if ($log) {
  Write-Output "per-run log: $($log.FullName)"
  Select-String -Path $log.FullName -Pattern 'Fetch License', 'No license available',
    "isn't supported", 'Incomplete SPD file', 'is loaded' |
    Select-Object -First 10 | ForEach-Object { Write-Output "  $($_.Line.Trim())" }
}
if ($sink) { Write-Output "OK: $($sink.FullName)"; exit 0 }
Write-Output "FAILED: no $ResultFile; read the per-run log above"
exit 2
