#!/usr/bin/env python3
# Verified: Windows execution host, Python 3.14, mismatched-load reflection benchmark (2026-10-19):
# zipped the ADS 2027 netlist-run folder + review workspace (25 files) and the PSpice 24.1 run
# folder (5 files).
"""Zip one tool folder with forward-slash arcnames (PowerShell Compress-Archive writes backslashes).

Usage: python zip_tool_folder.py <tool_folder> <out.zip>
For tools without a scripted archive command, for example Clarity 3D Workbench
2024.1
(zip the .3dem, .config, results, and simulation folder as
<SIM-ID>_clarity3d.zip) and
PSpice batch netlists. Solver-agnostic; skips .zip and .lock files.
"""

import os
import sys
import zipfile


def zdir(folder, zpath, skip_ext=(".zip", ".lock")):
  n = 0
  with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
    for dp, _, fns in os.walk(folder):
      for fn in fns:
        if fn.lower().endswith(skip_ext):
          continue
        fp = os.path.join(dp, fn)
        zf.write(fp, arcname=os.path.relpath(fp, folder).replace("\\", "/"))
        n += 1
  print(zpath, n, os.path.getsize(zpath))


if __name__ == "__main__":
  zdir(sys.argv[1], sys.argv[2])
