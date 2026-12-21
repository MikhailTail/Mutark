# Discovers installed commercial CAE / BIM / Industrial Design binaries on Windows.
$r = @{}
$awpRoots = @(Get-ChildItem Env:AWP_ROOT* -ErrorAction SilentlyContinue | Sort-Object Name -Descending | Select-Object -ExpandProperty Value)
$aedtRoots = @(Get-ChildItem Env:ANSYSEM_ROOT* -ErrorAction SilentlyContinue | Sort-Object Name -Descending | Select-Object -ExpandProperty Value)

$ansysAedt = @()
foreach ($er in $aedtRoots) {
  $ansysAedt += (Join-Path $er 'Win64\ansysedt.exe')
  $ansysAedt += (Join-Path $er 'ansysedt.exe')
}
$ansysAedt += @(
  'C:\Program Files\AnsysEM\v*\Win64\ansysedt.exe',
  'C:\Program Files\ANSYS Inc\v*\AnsysEM\Win64\ansysedt.exe',
  'C:\Program Files\ANSYS Inc\v*\AnsysEM\ansysedt.exe',
  'C:\Program Files\ANSYS Inc\v*\v*\AnsysEM\ansysedt.exe',
  'D:\Program Files\AnsysEM\v*\Win64\ansysedt.exe',
  'D:\Program Files\ANSYS Inc\v*\AnsysEM\Win64\ansysedt.exe',
  'D:\Program Files\ANSYS Inc\v*\AnsysEM\ansysedt.exe'
)

$ansysMech = @()
$ansysWb = @()
$ansysFl = @()
foreach ($ar in $awpRoots) {
  $ansysMech += (Join-Path $ar 'ansys\bin\winx64\MAPDL.exe')
  $ansysMech += (Join-Path $ar 'ansys\bin\winx64\ansys[0-9]*.exe')
  $ansysWb += (Join-Path $ar 'Framework\bin\Win64\RunWB2.exe')
  $ansysFl += (Join-Path $ar 'fluent\ntbin\win64\fluent.exe')
}
$ansysMech += @(
  'C:\Program Files\ANSYS Inc\v*\ansys\bin\winx64\MAPDL.exe',
  'C:\Program Files\ANSYS Inc\v*\ansys\bin\winx64\ansys[0-9]*.exe',
  'D:\Program Files\ANSYS Inc\v*\ansys\bin\winx64\MAPDL.exe',
  'D:\Program Files\ANSYS Inc\v*\ansys\bin\winx64\ansys[0-9]*.exe',
  'C:\Program Files\ANSYS Inc\*\ansys\bin\winx64\ansys*.exe'
)
$ansysWb += @(
  'C:\Program Files\ANSYS Inc\v*\Framework\bin\Win64\RunWB2.exe',
  'D:\Program Files\ANSYS Inc\v*\Framework\bin\Win64\RunWB2.exe'
)
$ansysFl += @(
  'C:\Program Files\ANSYS Inc\v*\fluent\ntbin\win64\fluent.exe',
  'D:\Program Files\ANSYS Inc\v*\fluent\ntbin\win64\fluent.exe'
)

$checks = @{
  ansys_aedt = $ansysAedt
  ansys_mechanical = $ansysMech
  ansys_workbench = $ansysWb
  ansys_fluent = $ansysFl
  simcenter_floefd = @(
    'C:\Program Files\Siemens\Simcenter*\FloEFD*\*\bin\efdsolver.exe',
    'C:\Program Files\Siemens\Simcenter*\FloEFD*\bin\efdsolver.exe',
    'C:\Program Files\SOLIDWORKS*\SOLIDWORKS Flow Simulation\binCFW\efdsolver.exe',
    'C:\Program Files\Mentor Graphics\FloEFD*\bin\efdsolver.exe',
    'C:\Program Files\*\FloEFD*\*\bin\efdsolver.exe',
    'C:\Program Files\*\FloEFD*\bin\efdsolver.exe',
    'D:\Program Files\Siemens\Simcenter*\FloEFD*\*\bin\efdsolver.exe',
    'D:\Program Files\Siemens\Simcenter*\FloEFD*\bin\efdsolver.exe',
    'D:\Program Files\SOLIDWORKS*\SOLIDWORKS Flow Simulation\binCFW\efdsolver.exe',
    'D:\Program Files\*\FloEFD*\*\bin\efdsolver.exe',
    'D:\Program Files\*\FloEFD*\bin\efdsolver.exe'
  )
  simulia_abaqus = @(
    'C:\SIMULIA\Commands\abq*.bat',
    'C:\SIMULIA\Commands\abaqus.bat',
    'D:\SIMULIA\Commands\abq*.bat',
    'D:\SIMULIA\Commands\abaqus.bat',
    'C:\Program Files\Dassault Systemes\SimulationServices\*\win_b64\code\bin\ABQLauncher.exe'
  )
  comsol = @(
    'C:\Program Files\COMSOL\COMSOL*\Multiphysics\bin\win64\comsolbatch.exe',
    'C:\Program Files\COMSOL\COMSOL*\Multiphysics\bin\win64\comsol.exe',
    'D:\Program Files\COMSOL\COMSOL*\Multiphysics\bin\win64\comsolbatch.exe',
    'D:\Program Files\COMSOL\COMSOL*\Multiphysics\bin\win64\comsol.exe'
  )
  matlab = @(
    'C:\Program Files\MATLAB\R*\bin\matlab.exe',
    'D:\Program Files\MATLAB\R*\bin\matlab.exe'
  )
  revit = @(
    'C:\Program Files\Autodesk\Revit *\Revit.exe',
    'D:\Program Files\Autodesk\Revit *\Revit.exe'
  )
  navisworks = @(
    'C:\Program Files\Autodesk\Navisworks Manage *\Roamer.exe',
    'C:\Program Files\Autodesk\Navisworks Simulate *\Roamer.exe',
    'C:\Program Files\Autodesk\Navisworks Freedom *\Roamer.exe',
    'C:\Program Files\Autodesk\Navisworks *\Roamer.exe',
    'D:\Program Files\Autodesk\Navisworks Manage *\Roamer.exe',
    'D:\Program Files\Autodesk\Navisworks *\Roamer.exe'
  )
  rhino = @(
    'C:\Program Files\Rhino *\System\Rhino.exe',
    'D:\Program Files\Rhino *\System\Rhino.exe'
  )
  keyshot = @(
    'C:\Program Files\KeyShot*\bin\keyshot.exe',
    'C:\Program Files\KeyShot*\bin\keyshot_headless.exe',
    'D:\Program Files\KeyShot*\bin\keyshot.exe',
    'D:\Program Files\KeyShot*\bin\keyshot_headless.exe'
  )
}
$cmdFallbacks = @{
  ansys_aedt = @('ansysedt')
  ansys_mechanical = @('mapdl', 'ansys262', 'ansys261', 'ansys252', 'ansys251', 'ansys242', 'ansys241', 'ansys')
  ansys_workbench = @('RunWB2')
  ansys_fluent = @('fluent')
  simcenter_floefd = @('efdsolver', 'submit_floefd', 'floefd')
  simulia_abaqus = @('abaqus', 'abq2025', 'abq2024', 'abq2023', 'abq2022')
  comsol = @('comsolbatch', 'comsol')
  matlab = @('matlab')
  rhino = @('Rhino', 'rhino')
  keyshot = @('keyshot', 'keyshot_headless')
}

foreach ($k in $checks.Keys) {
  $hit = ''
  foreach ($pat in $checks[$k]) {
    $m = Get-Item -Path $pat -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | Select-Object -First 1 -ExpandProperty FullName
    if ($m) { $hit = $m; break }
  }
  if (-not $hit -and $cmdFallbacks.ContainsKey($k)) {
    foreach ($cn in $cmdFallbacks[$k]) {
      $gc = Get-Command $cn -ErrorAction SilentlyContinue
      if ($gc -and $gc.Source) { $hit = $gc.Source; break }
    }
  }
  $r[$k] = $hit
}
$r | ConvertTo-Json -Compress
