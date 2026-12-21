# Verified: Cadence PSpice batch AC via <CDSROOT>/tools/bin/psp_cmd.exe (full license;
# the demo-license fallback was not needed), Windows execution host, mismatched-load reflection
# benchmark, 2026-10-18. Env: CDSROOT.
"""Directional-bridge S11 of terminated ideal lines with PSpice batch AC analysis.

  python pspice_bridge_s11_batch.py <out_dir> [stem]

Each branch: V_SRC (AC 2 V) -> series z0_port -> T line (z0_line, td_line) ->
load.
A common V_REF (AC 1 V) is the incident wave, so the VCVS E = V(port) - V(ref) =
Gamma.
Edit the .PARAM line to change the line or loads. .OPTIONS NUMDGT=8 raises the
.out
print precision from 4 to 8 digits (|Gamma| 0.3333 -> 0.33333333).

Writes ONLY into <out_dir>:
  <stem>.cir        netlist
  <stem>.out        PSpice native output (three .PRINT AC tables: VM / VDB / VP)
  <stem>.csd        PSpice probe data (.PROBE/CSDF)
  <stem>_run.log    psp_cmd stdout/stderr and license mode
Success = "JOB CONCLUDED" in the .out. Parse it with a regex anchored on the
frequency and the column magnitude pattern so each .PRINT table matches once.
"""

import os
import subprocess
import sys

PSP_CMD = os.path.join(os.environ["CDSROOT"], "tools", "bin", "psp_cmd.exe")
OUT = sys.argv[1]
os.makedirs(OUT, exist_ok=True)
STEM = sys.argv[2] if len(sys.argv) > 2 else "mismatched_reflection"

# Node map: 1 = incident-wave reference (1 V); 25/75/100 = port nodes;
# 26/76/101 = load nodes; 125/175/200 = reflected wave V(port) - V(ref) = Gamma.
CIR = """* Mismatched-load reflection, directional-bridge S11 (PSpice AC)
.PARAM z0_line=50 td_line=100p z0_port=50 r_load_25=25 r_load_75=75 r_load_100=100
.PARAM v_src=2 v_inc=1 r_dum=1MEG
.OPTIONS NUMDGT=8
V_REF 1 0 AC {v_inc}
R_REF 1 0 {r_dum}
* ZL = 25 Ohm
V_SRC25 11 0 AC {v_src}
R_PORT25 11 25 {z0_port}
T_LINE25 25 0 26 0 Z0={z0_line} TD={td_line}
R_LOAD25 26 0 {r_load_25}
E_S11_25 125 0 25 1 1.0
R_DUM25 125 0 {r_dum}
* ZL = 75 Ohm
V_SRC75 12 0 AC {v_src}
R_PORT75 12 75 {z0_port}
T_LINE75 75 0 76 0 Z0={z0_line} TD={td_line}
R_LOAD75 76 0 {r_load_75}
E_S11_75 175 0 75 1 1.0
R_DUM75 175 0 {r_dum}
* ZL = 100 Ohm
V_SRC100 13 0 AC {v_src}
R_PORT100 13 100 {z0_port}
T_LINE100 100 0 101 0 Z0={z0_line} TD={td_line}
R_LOAD100 101 0 {r_load_100}
E_S11_100 200 0 100 1 1.0
R_DUM100 200 0 {r_dum}
.AC LIN 1000 10MEG 10G
.PRINT AC VM(125) VM(175) VM(200)
.PRINT AC VDB(125) VDB(175) VDB(200)
.PRINT AC VP(125) VP(175) VP(200)
.PROBE/CSDF
.END
"""


def run(env, tag, log):
  cir = os.path.join(OUT, STEM + ".cir")
  p = subprocess.run(
      [PSP_CMD, cir],
      cwd=OUT,
      env=env,
      capture_output=True,
      text=True,
      timeout=600,
  )
  log.write(f"== {tag} rc={p.returncode}\n{p.stdout}\n{p.stderr}\n")
  out = os.path.join(OUT, STEM + ".out")
  txt = open(out, errors="ignore").read() if os.path.exists(out) else ""
  return ("JOB CONCLUDED" in txt) and (
      "ERROR" not in txt.upper().split("JOB CONCLUDED")[0][-2000:]
  ), txt


def main():
  with open(os.path.join(OUT, STEM + ".cir"), "w", newline="\r\n") as f:
    f.write(CIR)
  with open(os.path.join(OUT, STEM + "_run.log"), "w") as log:
    env = os.environ.copy()
    ok, txt = run(env, "full-license", log)
    if not ok:
      log.write(
          "full license run failed; retrying with CDN_PSPICE_DEMOLIC=1 (PSpice"
          " Lite)\n"
      )
      env["CDN_PSPICE_DEMOLIC"] = "1"
      ok, txt = run(env, "demo-license", log)
    banner = [l for l in txt.splitlines() if "PSpice" in l][:1]
    log.write(f"ok={ok} banner={banner}\n")
  print("ok", ok, banner)


if __name__ == "__main__":
  main()
