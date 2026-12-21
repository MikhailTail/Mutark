# Verified: Cadence PSpice batch (psp_cmd.exe), L2 API verification
# 2026-10-21. Env: CDSROOT.
"""Batch PSpice checks: .FOUR with N harmonics and many .PRINT AC tables.

  python pspice_four_print_batch.py <out_dir> [--f0 1.2345679MEG] [--nharm 20]

Verified findings:
  * Alphanumeric node names in output variables MUST be bracketed: V([CAL]),
    VM([NB1]). Unbracketed V(CAL) gives "ERROR(ORPSIM-15090): FOUR device CAL
    is undefined" and VM(B1) "ERROR(ORPSIM-16306): Must be a two terminal
    device" (the name is read as a device). Numeric node names work without
    brackets.
  * .FOUR <f0> <n> prints n harmonic rows; with .OPTIONS NUMDGT=8 the table has
    9 significant digits.
  * With NUMDGT=8 each AC table holds at most 3 output columns: one .PRINT AC
    with n outputs prints ceil(n/3) tables.
  * VP() is in degrees, wrapped to (-180, 180].
"""

import argparse
import os
import re
import subprocess

ap = argparse.ArgumentParser()
ap.add_argument("out_dir")
ap.add_argument("--f0", default="1.2345679MEG")
ap.add_argument("--nharm", type=int, default=20)
a = ap.parse_args()
os.makedirs(a.out_dir, exist_ok=True)
PSP = os.path.join(os.environ["CDSROOT"], "tools", "bin", "psp_cmd.exe")

four = f"""* .FOUR check: PULSE + SIN + C, {a.nharm} harmonics
.OPTIONS NUMDGT=8
V_CAL CAL 0 SIN(0 1 {a.f0})
R_CAL CAL 0 1k
V_CLK CLK 0 PULSE(0 1 0 1n 1n 404n 810n)
R1 CLK OUT_CLK 100
C1 OUT_CLK 0 100p
.TRAN 0.5n 16.2u 0 0.5n
.FOUR {a.f0} {a.nharm} V([CAL]) V([OUT_CLK])
.PROBE/CSDF
.END
"""
lines = [
    "* many-output AC check: L, C, I AC 1, VP convention",
    ".OPTIONS NUMDGT=8",
]
for i in range(1, 19):
  lines += [
      f"V{i} IN{i} 0 AC 1",
      f"R{i} IN{i} A{i} 50",
      f"L{i} A{i} NB{i} {i}n",
      f"C{i} NB{i} 0 {i}p",
      f"RB{i} NB{i} 0 1MEG",
  ]
lines += [
    "I_T 0 NODEI AC 1",
    "R_T NODEI 0 10",
    "L_T NODEI NODEJ 1n",
    "C_T NODEJ 0 1n",
    "V_RC LAD0 0 AC 1",
    "RLA LAD0 LAD1 1k",
    "CLA LAD1 0 1n",
    "RLB LAD1 LAD2 1k",
    "CLB LAD2 0 1n",
    "RLC LAD2 LAD3 1k",
    "CLC LAD3 0 1n",
    ".AC DEC 1000 1k 1G",
]
n = 1
for _ in range(6):
  outs = []
  for _ in range(3):
    outs += [f"VM([NB{n}])", f"VP([NB{n}])"]
    n += 1
  lines.append(".PRINT AC " + " ".join(outs))
lines += [
    ".PRINT AC VM([NODEI]) VP([NODEI]) VR([NODEI]) VI([NODEI])",
    ".PRINT AC VM([LAD3]) VP([LAD3]) VDB([LAD3])",
    ".PROBE/CSDF",
    ".END",
]
cases = {"four_check.cir": four, "ac_many_outputs.cir": "\n".join(lines) + "\n"}
for fn, txt in cases.items():
  p = os.path.join(a.out_dir, fn)
  with open(p, "w", encoding="utf-8") as f:
    f.write(txt)
  r = subprocess.run(
      [PSP, p], cwd=a.out_dir, capture_output=True, text=True, timeout=900
  )
  with open(p[:-4] + ".out", errors="replace", encoding="utf-8") as f:
    out = f.read()
  errs = re.findall(r"ERROR\(ORPSIM-\d+\).*", out)
  print(fn, "rc", r.returncode, "JOB CONCLUDED" in out, "errors", errs[:3])
  if fn.startswith("four"):
    for blk in out.split("FOURIER COMPONENTS OF TRANSIENT RESPONSE")[1:]:
      rows = re.findall(
          r"^\s+(\d+)\s+(\S+E[+-]\d\d)\s+(\S+E[+-]\d\d)", blk, re.M
      )
      print("  ", blk.split()[0], "harmonic rows", len(rows), "first", rows[:1])
  else:
    tabs = out.split("AC ANALYSIS")[1:]
    counts = [len(re.findall(r"^\s+\d\.\d+E[+-]\d\d\s", t, re.M)) for t in tabs]
    print("   tables", len(tabs), "rows per table", sorted(set(counts)))
