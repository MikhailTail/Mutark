# Status & log-tail poll for a detached async Windows CAE solver job.
$pidNum = __PID__
$runDir = __RUN_DIR__
$outLog = __OUT_LOG__
$stdoutLog = __STDOUT_LOG__
$stderrLog = __STDERR_LOG__
$solverKey = __SOLVER_KEY__
$expectedOutPath = __EXPECTED_OUTPUT_PATH__
$outputDir = __OUTPUT_DIR__
$exportFormat = __EXPORT_FORMAT__
$outputBaseName = __OUTPUT_BASE_NAME__
$inputPath = __INPUT_PATH__
$hasStart = __HAS_START__
$jobDt = __JOB_DT_EXPR__
$minDtExpr = __MIN_DT_EXPR__

$running = $false
if ($pidNum -gt 0) {
  $proc = Get-Process -Id $pidNum -ErrorAction SilentlyContinue
  if ($proc) {
    $running = $true
    if ($hasStart) {
      try {
        if (-not $proc.StartTime) {
          $running = $false
        }
        else {
          $deltaS = ($proc.StartTime - $jobDt).TotalSeconds
          if ($deltaS -lt -120 -or $deltaS -gt 120) {
            $running = $false
          }
        }
      } catch {
        $running = $false
      }
    }
    if ($running -and ($proc.ProcessName -in @('cmd', 'python', 'pythonw')) -and $runDir) {
      try {
        $cim = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $pidNum) -ErrorAction SilentlyContinue
        if (-not ($cim -and $cim.CommandLine)) {
          $running = $false
        }
        else {
          $cl = [string]$cim.CommandLine
          $escDir = $runDir -replace '([\[\]\*\?`])', '`$1'
          if ($cl -notlike ('*' + $escDir + '*')) {
            $running = $false
          }
        }
      } catch {
        $running = $false
      }
    }
  }
}

$logText = ''
if ($outLog -and (Test-Path -LiteralPath $outLog)) {
  $logText = (Get-Content -LiteralPath $outLog -Tail 200 -ErrorAction SilentlyContinue) -join "`n"
}
$stdoutTail = ''
if ($stdoutLog -and (Test-Path -LiteralPath $stdoutLog)) {
  $stdoutTail = (Get-Content -LiteralPath $stdoutLog -Tail 120 -ErrorAction SilentlyContinue) -join "`n"
}
$stderrTail = ''
if ($stderrLog -and (Test-Path -LiteralPath $stderrLog)) {
  $stderrTail = (Get-Content -LiteralPath $stderrLog -Tail 80 -ErrorAction SilentlyContinue) -join "`n"
}

$infoJsonPath = ''
$infoJsonText = ''
$datText = ''
$verifiedOutPath = ''
$verifiedOutSize = 0
if ($solverKey -eq 'simcenter_floefd') {
  if ($runDir -and (Test-Path -LiteralPath $runDir)) {
    $ij = @(Get-ChildItem -LiteralPath $runDir -Filter '*.info.json' -Recurse -File -ErrorAction SilentlyContinue | Where-Object { $_.LastWriteTime -ge $minDtExpr } | Sort-Object LastWriteTime -Descending | Select-Object -First 1)
    if ($ij) {
      $infoJsonPath = [string]$ij[0].FullName
      $infoJsonText = [string](Get-Content -LiteralPath $infoJsonPath -Raw -ErrorAction SilentlyContinue)
    }
  }
} elseif ($solverKey -eq 'simulia_abaqus') {
  if ($outLog) {
    $datPath = ($outLog -replace '\.[^.\\/]+$', '') + '.dat'
    if ($datPath -and (Test-Path -LiteralPath $datPath)) {
      $datText = (Get-Content -LiteralPath $datPath -Tail 400 -ErrorAction SilentlyContinue) -join "`n"
    }
  }
} elseif ($solverKey -eq 'revit' -or $solverKey -eq 'navisworks') {
  if ($runDir -and (Test-Path -LiteralPath $runDir)) {
    $bimResPath = Join-Path $runDir 'gemcad_bim_export_result.json'
    if (Test-Path -LiteralPath $bimResPath) {
      $infoJsonPath = [string]$bimResPath
      $infoJsonText = [string](Get-Content -LiteralPath $bimResPath -Raw -Encoding UTF8 -ErrorAction SilentlyContinue)
    }
  }
  $normInput = ''
  if ($inputPath) {
    $normInput = ($inputPath -replace '^\s+|\s+$', '') -replace '\\+$', ''
    try {
      if (Test-Path -LiteralPath $inputPath -PathType Leaf) {
        $inFi = Get-Item -LiteralPath $inputPath -ErrorAction SilentlyContinue
        if ($inFi) { $normInput = [string]$inFi.FullName }
      }
    } catch {}
  }
  $basePrefix = ''
  if ($outputBaseName) {
    $basePrefix = [string]$outputBaseName
  } elseif ($expectedOutPath) {
    $leafName = Split-Path -Path $expectedOutPath -Leaf
    $basePrefix = $leafName -replace '\.[^.\\/]+$', ''
  }
  $escBase = $basePrefix -replace '([\[\]\*\?`])', '`$1'
  if ($expectedOutPath -and (Test-Path -LiteralPath $expectedOutPath -PathType Leaf)) {
    $fi = Get-Item -LiteralPath $expectedOutPath -ErrorAction SilentlyContinue
    if ($fi -and ($fi.LastWriteTime -ge $minDtExpr) -and ([int64]$fi.Length -gt 0) -and ((-not $normInput) -or ([string]$fi.FullName -ne $normInput))) {
      $verifiedOutPath = $fi.FullName
      $verifiedOutSize = [int64]$fi.Length
    }
  }
  if (-not $verifiedOutPath -and $outputDir -and $exportFormat -and (Test-Path -LiteralPath $outputDir -PathType Container)) {
    $cand = @(Get-ChildItem -LiteralPath $outputDir -Filter ('*.' + $exportFormat) -File -ErrorAction SilentlyContinue | Where-Object { ($_.LastWriteTime -ge $minDtExpr) -and ([int64]$_.Length -gt 0) -and ((-not $normInput) -or ([string]$_.FullName -ne $normInput)) -and ((-not $escBase) -or ([string]$_.Name -like ($escBase + '*'))) } | Sort-Object LastWriteTime -Descending | Select-Object -First 1)
    if ($cand) {
      $verifiedOutPath = $cand[0].FullName
      $verifiedOutSize = [int64]$cand[0].Length
    }
  }
}

$exitCode = $null
if ($runDir) {
  $ecFile = Join-Path $runDir 'gemcad_exitcode.txt'
  if (Test-Path -LiteralPath $ecFile) {
    $ecTxt = Get-Content -LiteralPath $ecFile -Raw -ErrorAction SilentlyContinue
    $ecTrim = if ($ecTxt) { $ecTxt -replace '^\s+|\s+$', '' } else { '' }
    if ($ecTrim -match '^-?\d+$') {
      $exitCode = [int]$ecTrim
    }
  }
}

$arts = @()
if ($runDir -and (Test-Path -LiteralPath $runDir)) {
  $arts = @(Get-ChildItem -LiteralPath $runDir -File -ErrorAction SilentlyContinue | Select-Object -ExpandProperty FullName)
}

$res = @{
  running = $running
  pid = $pidNum
  returncode = $exitCode
  log_text = $logText
  stdout_tail = $stdoutTail
  stderr_tail = $stderrTail
  artifacts = $arts
}
if ($solverKey -eq 'simcenter_floefd') {
  $res['info_json_path'] = $infoJsonPath
  $res['info_json_text'] = $infoJsonText
} elseif ($solverKey -eq 'simulia_abaqus') {
  $res['dat_text'] = $datText
} elseif ($solverKey -eq 'revit' -or $solverKey -eq 'navisworks') {
  $res['info_json_path'] = $infoJsonPath
  $res['info_json_text'] = $infoJsonText
  $res['verified_output_path'] = $verifiedOutPath
  $res['verified_output_size_bytes'] = $verifiedOutSize
}
Write-Output (__WIN_JSON_MARKER__ + ($res | ConvertTo-Json -Compress -Depth 4))
