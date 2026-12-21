# Fast <1.5s parallel TCP FlexLM/DSLS license preflight for Windows CAE solvers.
# Constrained Language Mode (CLM) safe: uses Get-Item Env:, Get-Date,
# New-TimeSpan, and native PowerShell operators (-split, -replace, -like),
# and degrades gracefully if TcpClient construction is blocked by CLM.

$licSkip = $false
$licEps = @()
foreach ($ev in @(__ENV_VARS__)) {
  $rawEv = ''
  $envItem = Get-Item -Path ('Env:' + $ev) -ErrorAction SilentlyContinue
  if ($envItem) { $rawEv = [string]$envItem.Value }
  if ($rawEv) {
    foreach ($tok in ($rawEv -split '[,;]+')) {
      $t = ($tok -replace '^\s+|\s+$', '') -replace '^["'']+|["'']+$', ''
      if (-not $t) { continue }
      if ($t -match '^(https?)://(\[[^\]]+\]|[^/:@\s]+)(?::(\d{1,5}))?') {
        $uh = ($Matches[2] -replace '^\[|\]$', '')
        $up = 80
        if ($Matches[1] -ieq 'https') {
          $up = 443
        }
        if ($Matches[3]) {
          $up = [int]$Matches[3]
        }
        $licEps += ,@($uh, $up)
      }
      elseif ($t -match '^(\d*)@([^@:\s]+)$') {
        $epPort = __DEFAULT_PORT__
        if ($Matches[1]) {
          $epPort = [int]$Matches[1]
        }
        $licEps += ,@($Matches[2], $epPort)
      }
      elseif ($t -notmatch '^[A-Za-z]:[\\/]' -and $t -match '^(?:\[([0-9A-Fa-f:]+)\]|([^\s@:/\\]+)):(\d{1,5})$') {
        $hpHost = [string]$Matches[2]
        if ($Matches[1]) {
          $hpHost = [string]$Matches[1]
        }
        $licEps += ,@($hpHost, [int]$Matches[3])
      }
      elseif ($t -match '^[A-Za-z]:[\\/]' -or $t -like '*.lic' -or $t -like '*.dat' -or $t -like '*.alf') {
        if ($t -like '*.alf') {
          $licSkip = $true
        }
        elseif (Test-Path -LiteralPath $t -PathType Leaf -ErrorAction SilentlyContinue) {
          $foundSrv = $false
          $sawDir = $false
          foreach ($ln in (Get-Content -LiteralPath $t -TotalCount 200 -ErrorAction SilentlyContinue)) {
            $s = ($ln -replace '^\s+|\s+$', '')
            if (-not $s -or $s -like '#*') { continue }
            if ($s -match '^SERVER\s+(\S+)\s+\S+(?:\s+(\d+))?') {
              $sh = [string]$Matches[1]
              if ($sh -ieq 'this_host') {
                $licSkip = $true
              }
              else {
                $sp = __DEFAULT_PORT__
                if ($Matches[2]) {
                  $sp = [int]$Matches[2]
                }
                $licEps += ,@($sh, $sp)
                $foundSrv = $true
              }
            }
            else {
              $sawDir = $true
            }
          }
          if (-not $foundSrv -and $sawDir) { $licSkip = $true }
        }
        else {
          $licSkip = $true
        }
      }
    }
  }
}
if (-not $licSkip -and $licEps.Count -eq 0) {
  $licEps = @(__DEFAULT_ENDPOINTS__)
}
if (-not $licSkip -and $licEps.Count -gt 0) {
  $probes = @()
  $tcpBlocked = $false
  foreach ($ep in $licEps) {
    try {
      $tc = New-Object System.Net.Sockets.TcpClient
      $ar = $tc.BeginConnect([string]$ep[0], [int]$ep[1], $null, $null)
      $probes += ,@($tc, $ar, ($ep[0] + ':' + $ep[1]))
    } catch {
      $em = [string]$_.Exception.Message
      if ($em -match 'ConstrainedLanguage|core types|Cannot create type|MethodInvocationNotSupported') {
        $tcpBlocked = $true
      }
    }
  }
  $dl = (Get-Date) + (New-TimeSpan -Seconds __TIMEOUT_S__)
  $anyOk = $false
  while ((Get-Date) -lt $dl -and -not $anyOk -and $probes.Count -gt 0) {
    foreach ($pr in $probes) {
      if ($pr[1].IsCompleted) {
        try {
          $pr[0].EndConnect($pr[1])
          if ($pr[0].Connected) { $anyOk = $true; break }
        } catch {}
      }
    }
    if (-not $anyOk) { Start-Sleep -Milliseconds 35 }
  }
  $checked = @()
  foreach ($pr in $probes) {
    $checked += [string]$pr[2]
    try { $pr[0].Close() } catch {}
  }
  if (-not $tcpBlocked -and -not $anyOk -and $checked.Count -gt 0) {
    $lr = @{
      found = $true
      license_unreachable = $true
      solver_exe = $exe
      license_endpoints_checked = $checked
    }
    Write-Output (__WIN_JSON_MARKER__ + ($lr | ConvertTo-Json -Compress))
    exit 0
  }
}
