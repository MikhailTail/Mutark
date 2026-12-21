# Exact-PID process-tree cancellation for an async Windows CAE solver job.
$pidNum = __PID__
$runDir = __RUN_DIR__
$hasStart = __HAS_START__
$jobDt = __JOB_DT_EXPR__
$cleanupPaths = __CLEANUP_PATHS_EXPR__
$stopped = $false
$treeKilled = $false
if ($pidNum -gt 0) {
  $p = Get-Process -Id $pidNum -ErrorAction SilentlyContinue
  $pidMatch = $false
  if ($p) {
    $verifiedStart = $false
    $verifiedCmd = $false
    $failedCheck = $false
    if ($hasStart) {
      try {
        if (-not $p.StartTime) {
          $failedCheck = $true
        }
        else {
          $deltaS = ($p.StartTime - $jobDt).TotalSeconds
          if ($deltaS -lt -120 -or $deltaS -gt 120) {
            $failedCheck = $true
          }
          else {
            $verifiedStart = $true
          }
        }
      } catch {
        $failedCheck = $true
      }
    }
    if (-not $failedCheck -and ($p.ProcessName -in @('cmd', 'python', 'pythonw')) -and $runDir) {
      try {
        $cim = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $pidNum) -ErrorAction SilentlyContinue
        if (-not ($cim -and $cim.CommandLine)) {
          $failedCheck = $true
        }
        else {
          $cl = [string]$cim.CommandLine
          $escDir = $runDir -replace '([\[\]\*\?`])', '`$1'
          if ($cl -notlike ('*' + $escDir + '*')) {
            $failedCheck = $true
          }
          else {
            $verifiedCmd = $true
          }
        }
      } catch {
        $failedCheck = $true
      }
    }
    $pidMatch = (-not $failedCheck) -and ($verifiedStart -or $verifiedCmd)
  }
  if ($pidMatch) {
    try {
      & taskkill /T /F /PID $pidNum *> $null
      if ($LASTEXITCODE -eq 0) {
        $stopped = $true
        $treeKilled = $true
      }
    } catch {}
    if (-not $treeKilled) {
      # Non-Admin Windows sessions may deny `taskkill /T`; walk creation-time-
      # verified child PIDs via CIM so PID reuse never kills unrelated sessions.
      try {
        $allProcs = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue)
        $procById = @{}
        foreach ($pr in $allProcs) {
          $prId = [int]$pr.ProcessId
          if ($prId -gt 0) {
            $procById[$prId] = $pr
          }
        }
        $treeIds = @($pidNum)
        $treeCreated = @{}
        if ($procById.ContainsKey($pidNum) -and $procById[$pidNum].CreationDate) {
          $treeCreated[$pidNum] = $procById[$pidNum].CreationDate
        }
        $idx = 0
        while ($idx -lt $treeIds.Count) {
          $curId = $treeIds[$idx]
          $idx = $idx + 1
          $parentCreated = $treeCreated[$curId]
          if (-not $parentCreated) { continue }
          foreach ($pr in $allProcs) {
            if ([int]$pr.ParentProcessId -eq $curId) {
              $cid = [int]$pr.ProcessId
              if ($cid -gt 0 -and ($treeIds -notcontains $cid) -and $pr.CreationDate -and ($pr.CreationDate -ge $parentCreated)) {
                $treeIds += $cid
                $treeCreated[$cid] = $pr.CreationDate
              }
            }
          }
        }
        $i = $treeIds.Count - 1
        while ($i -ge 0) {
          Stop-Process -Id $treeIds[$i] -Force -ErrorAction SilentlyContinue
          $i = $i - 1
        }
        $allExited = $true
        foreach ($tid in $treeIds) {
          $remProc = Get-Process -Id $tid -ErrorAction SilentlyContinue
          if ($remProc) {
            $sameProc = $true
            $origDt = $treeCreated[$tid]
            if ($origDt) {
              try {
                if ($remProc.StartTime) {
                  $diffS = ($remProc.StartTime - $origDt).TotalSeconds
                  if ($diffS -lt -5 -or $diffS -gt 5) {
                    $sameProc = $false
                  }
                }
              } catch {}
            }
            if ($sameProc) {
              $allExited = $false
            }
          }
        }
        if (-not (Get-Process -Id $pidNum -ErrorAction SilentlyContinue)) {
          $stopped = $true
          if ($allExited -and $treeCreated.ContainsKey($pidNum)) {
            $treeKilled = $true
          }
        }
      } catch {}
    }
    if (Get-Process -Id $pidNum -ErrorAction SilentlyContinue) {
      Stop-Process -Id $pidNum -Force -ErrorAction SilentlyContinue
      if (-not (Get-Process -Id $pidNum -ErrorAction SilentlyContinue)) {
        $stopped = $true
      }
    }
  }
}
$cleanedPaths = @()
foreach ($cp in $cleanupPaths) {
  if ($cp -and (Test-Path -LiteralPath $cp -PathType Leaf)) {
    try {
      Remove-Item -LiteralPath $cp -Force -ErrorAction SilentlyContinue
      if (-not (Test-Path -LiteralPath $cp -PathType Leaf)) {
        $cleanedPaths += $cp
      }
    } catch {}
  }
}
$out = @{
  pid = $pidNum
  stopped = $stopped
  process_tree_killed = $treeKilled
  cleaned_paths = $cleanedPaths
}
Write-Output (__WIN_JSON_MARKER__ + ($out | ConvertTo-Json -Compress))
