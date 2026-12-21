"""Windows CAE / BIM / ID binary discovery script (Uplink v2 fast path)."""

from __future__ import annotations

import glob
import json
import os
import shutil


def main() -> None:
  """Discovers installed commercial CAE / BIM / ID binaries via Python."""
  awp_roots = [
      v
      for k, v in sorted(os.environ.items(), reverse=True)
      if k.upper().startswith("AWP_ROOT") and v
  ]

  def _first(pats: list[str]) -> str:
    for pat in pats:
      ms = sorted(glob.glob(pat), reverse=True)
      if ms and os.path.isfile(ms[0]):
        return ms[0]
    return ""

  ansys_mech_awp: list[str] = []
  for root in awp_roots:
    for rel in (
        r"ansys\bin\winx64\MAPDL.exe",
        r"ansys\bin\winx64\ansys[0-9]*.exe",
    ):
      ansys_mech_awp.append(os.path.join(root, rel))

  aedt_roots = []
  for env_name in ("ANSYSEM_ROOT251", "ANSYSEM_ROOT242"):
    env_val = os.environ.get(env_name, "")
    if env_val:
      aedt_roots.append(os.path.join(env_val, "Win64", "ansysedt.exe"))
      aedt_roots.append(os.path.join(env_val, "ansysedt.exe"))

  checks = {
      "ansys_aedt": (
          aedt_roots
          + [
              r"C:\Program Files\AnsysEM\v*\Win64\ansysedt.exe",
              r"C:\Program Files\ANSYS Inc\v*\AnsysEM\Win64\ansysedt.exe",
              r"C:\Program Files\ANSYS Inc\v*\AnsysEM\ansysedt.exe",
              r"C:\Program Files\ANSYS Inc\v*\v*\AnsysEM\ansysedt.exe",
              r"D:\Program Files\AnsysEM\v*\Win64\ansysedt.exe",
              r"D:\Program Files\ANSYS Inc\v*\AnsysEM\Win64\ansysedt.exe",
              r"D:\Program Files\ANSYS Inc\v*\AnsysEM\ansysedt.exe",
          ]
      ),
      "ansys_mechanical": (
          ansys_mech_awp
          + [
              r"C:\Program Files\ANSYS Inc\v*\ansys\bin\winx64\MAPDL.exe",
              r"C:\Program Files\ANSYS Inc\v*\ansys\bin\winx64\ansys[0-9]*.exe",
              r"D:\Program Files\ANSYS Inc\v*\ansys\bin\winx64\MAPDL.exe",
              r"D:\Program Files\ANSYS Inc\v*\ansys\bin\winx64\ansys[0-9]*.exe",
              r"C:\Program Files\ANSYS Inc\*\ansys\bin\winx64\ansys*.exe",
          ]
      ),
      "ansys_workbench": (
          [
              os.path.join(a, r"Framework\bin\Win64\RunWB2.exe")
              for a in awp_roots
          ]
          + [
              r"C:\Program Files\ANSYS Inc\v*\Framework\bin\Win64\RunWB2.exe",
              r"D:\Program Files\ANSYS Inc\v*\Framework\bin\Win64\RunWB2.exe",
          ]
      ),
      "ansys_fluent": (
          [os.path.join(a, r"fluent\ntbin\win64\fluent.exe") for a in awp_roots]
          + [
              r"C:\Program Files\ANSYS Inc\v*\fluent\ntbin\win64\fluent.exe",
              r"D:\Program Files\ANSYS Inc\v*\fluent\ntbin\win64\fluent.exe",
          ]
      ),
      "simcenter_floefd": [
          r"C:\Program Files\Siemens\Simcenter*\FloEFD*\*\bin\efdsolver.exe",
          r"C:\Program Files\Siemens\Simcenter*\FloEFD*\bin\efdsolver.exe",
          (
              r"C:\Program Files\SOLIDWORKS*\SOLIDWORKS Flow"
              r" Simulation\binCFW\efdsolver.exe"
          ),
          r"C:\Program Files\Mentor Graphics\FloEFD*\bin\efdsolver.exe",
          r"C:\Program Files\*\FloEFD*\*\bin\efdsolver.exe",
          r"C:\Program Files\*\FloEFD*\bin\efdsolver.exe",
          r"D:\Program Files\Siemens\Simcenter*\FloEFD*\*\bin\efdsolver.exe",
          r"D:\Program Files\Siemens\Simcenter*\FloEFD*\bin\efdsolver.exe",
          (
              r"D:\Program Files\SOLIDWORKS*\SOLIDWORKS Flow"
              r" Simulation\binCFW\efdsolver.exe"
          ),
          r"D:\Program Files\*\FloEFD*\*\bin\efdsolver.exe",
          r"D:\Program Files\*\FloEFD*\bin\efdsolver.exe",
      ],
      "simulia_abaqus": [
          r"C:\SIMULIA\Commands\abq*.bat",
          r"C:\SIMULIA\Commands\abaqus.bat",
          r"D:\SIMULIA\Commands\abq*.bat",
          r"D:\SIMULIA\Commands\abaqus.bat",
          (
              r"C:\Program Files\Dassault"
              r" Systemes\SimulationServices\*\win_b64\code\bin\ABQLauncher.exe"
          ),
      ],
      "comsol": [
          (
              r"C:\Program"
              r" Files\COMSOL\COMSOL*\Multiphysics\bin\win64\comsolbatch.exe"
          ),
          (
              r"C:\Program"
              r" Files\COMSOL\COMSOL*\Multiphysics\bin\win64\comsol.exe"
          ),
          (
              r"D:\Program"
              r" Files\COMSOL\COMSOL*\Multiphysics\bin\win64\comsolbatch.exe"
          ),
          (
              r"D:\Program"
              r" Files\COMSOL\COMSOL*\Multiphysics\bin\win64\comsol.exe"
          ),
      ],
      "matlab": [
          r"C:\Program Files\MATLAB\R*\bin\matlab.exe",
          r"D:\Program Files\MATLAB\R*\bin\matlab.exe",
      ],
      "revit": [
          r"C:\Program Files\Autodesk\Revit *\Revit.exe",
          r"D:\Program Files\Autodesk\Revit *\Revit.exe",
      ],
      "navisworks": [
          r"C:\Program Files\Autodesk\Navisworks Manage *\Roamer.exe",
          r"C:\Program Files\Autodesk\Navisworks Simulate *\Roamer.exe",
          r"C:\Program Files\Autodesk\Navisworks Freedom *\Roamer.exe",
          r"C:\Program Files\Autodesk\Navisworks *\Roamer.exe",
          r"D:\Program Files\Autodesk\Navisworks Manage *\Roamer.exe",
          r"D:\Program Files\Autodesk\Navisworks *\Roamer.exe",
      ],
      "rhino": [
          r"C:\Program Files\Rhino *\System\Rhino.exe",
          r"D:\Program Files\Rhino *\System\Rhino.exe",
      ],
      "keyshot": [
          r"C:\Program Files\KeyShot*\bin\keyshot.exe",
          r"C:\Program Files\KeyShot*\bin\keyshot_headless.exe",
          r"D:\Program Files\KeyShot*\bin\keyshot.exe",
          r"D:\Program Files\KeyShot*\bin\keyshot_headless.exe",
      ],
  }
  cmd_fallbacks = {
      "ansys_aedt": ("ansysedt",),
      "ansys_mechanical": (
          "mapdl",
          "ansys262",
          "ansys261",
          "ansys252",
          "ansys251",
          "ansys242",
          "ansys241",
          "ansys",
      ),
      "ansys_workbench": ("RunWB2",),
      "ansys_fluent": ("fluent",),
      "simcenter_floefd": ("efdsolver", "submit_floefd", "floefd"),
      "simulia_abaqus": ("abaqus", "abq2025", "abq2024", "abq2023", "abq2022"),
      "comsol": ("comsolbatch", "comsol"),
      "matlab": ("matlab",),
      "rhino": ("Rhino", "rhino"),
      "keyshot": ("keyshot", "keyshot_headless"),
  }
  out = {k: _first(v) for k, v in checks.items()}
  for k, cns in cmd_fallbacks.items():
    if not out.get(k):
      for cn in cns:
        w = shutil.which(cn)
        if w:
          out[k] = w
          break
  print(json.dumps(out))
