# ConstrainedLanguage-safe Windows solver executable discovery snippet.
# Sets `$exe` to the highest-version matching binary path or '' if not installed.
$exe = ''
$envGlob = __ENV_GLOB__
if ($envGlob) {
  $envRoots = @(Get-ChildItem $envGlob -ErrorAction SilentlyContinue | Sort-Object Name -Descending | Select-Object -ExpandProperty Value)
  foreach ($rootDir in $envRoots) {
    foreach ($rel in @(__ENV_REL_PATHS__)) {
      $m = Get-Item -Path (Join-Path $rootDir $rel) -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | Select-Object -First 1 -ExpandProperty FullName
      if ($m) { $exe = $m; break }
    }
    if ($exe) { break }
  }
}
if (-not $exe) {
  foreach ($pat in @(__PATH_PATTERNS__)) {
    $m = Get-Item -Path $pat -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | Select-Object -First 1 -ExpandProperty FullName
    if ($m) { $exe = $m; break }
  }
}
if (-not $exe) {
  foreach ($cn in @(__CMD_NAMES__)) {
    $gc = Get-Command $cn -ErrorAction SilentlyContinue
    if ($gc -and $gc.Source) { $exe = $gc.Source; break }
  }
}
