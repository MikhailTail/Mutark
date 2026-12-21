# Resolves Simcenter FloEFD .xmlconfig path and builds efdsolver.exe argument list.
$xmlPath = ''
if (Test-Path -LiteralPath $inputPath -PathType Container) {
  $xc = @(Get-ChildItem -LiteralPath $inputPath -Filter '*.xmlconfig' -Recurse -File -ErrorAction SilentlyContinue | Sort-Object { ($_.FullName -split '\\').Count }, FullName | Select-Object -First 1)
  if ($xc) {
    $xmlPath = $xc[0].FullName
  }
}
elseif ($inputPath -like '*.xmlconfig') {
  $xmlPath = $inputPath
}
elseif ($inputPath -like '*.fld') {
  $pDir = Split-Path -Parent $inputPath
  $xc = @(Get-ChildItem -LiteralPath $pDir -Filter '*.xmlconfig' -File -ErrorAction SilentlyContinue | Sort-Object FullName | Select-Object -First 1)
  if ($xc) {
    $xmlPath = $xc[0].FullName
  }
}
else {
  $xmlPath = $inputPath
}
if (-not $xmlPath) {
  $r = @{
    found = $true
    floefd_xmlconfig_missing = $true
    solver_exe = $exe
    input_path = $inputPath
  }
  Write-Output (__WIN_JSON_MARKER__ + ($r | ConvertTo-Json -Compress))
  exit 0
}
if ($xmlPath -match '[&|<>^%!"\r\n]') {
  throw 'Unsafe cmd.exe metacharacters in resolved FloEFD xmlconfig path.'
}
$xmlParent = Split-Path -Parent $xmlPath
if ($xmlParent -and (Test-Path -LiteralPath $xmlParent)) {
  $workDir = $xmlParent
}
$argList = @(__MODE_ARGS__, '/processors:__CORES__', ('/config:' + $xmlPath)__EXTRA_ARGS__)
