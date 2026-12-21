# Verified: Ansys Electronics Desktop 2026 R1 (HFSS 3D), PyAEDT 1.7.0 not needed, Windows,
# L2 API verification 2026-10-21.
#   1) All-design `-batchsolve`: solved four HFSS designs (Terminal + Modal, interpolating / discrete /
#      single-point sweeps) sequentially; a design that fails (e.g. internal radiation boundary) is logged as
#      "Simulation completed with execution error" and the batch continues to completion ("Stopping Batch Run").
#   2) Single-design `-batchsolve <design>:Nominal`: verified on a pristine copy of the 4-design project
#      (`-batchsolve M_ports:Nominal`), solving ONLY `M_ports` (`M_ports.results` populated with adaptive +
#      sweep `.sd`, `.EMConvData`, `.profile`, while the other 3 designs remained unsolved).
"""Batch-solve an AEDT project (all designs or one design; single-setup target is UNVERIFIED) and poll the batch log.

Usage (run on Windows, e.g. as a detached background process):
  python aedt_batchsolve_designs.py <cfg.json>
cfg keys:
  {"ansysedt": "<AnsysEM root>/ansysedt.exe",   # or env ANSYSEM_ROOT261
   "project": "<dir>/<name>.aedt",
   "target": "",                    # "" = every design; "<design>:Nominal" =
   one design (verified);
                                    # "<design>:Nominal:<setup>" = one setup
                                    # (UNVERIFIED: not run in the L2 campaign)
   "cores": 4, "first_poll_s": 60, "poll_s": 30, "timeout_s": 7200}
Writes <project dir>/<name>_batch.log (AEDT -LogFile) and prints a JSON summary:
  per-design status from the log lines "Project:<p>, Design:<d> ... Normal
  completion" or
  "... completed with execution error".
"""

import json
import os
import re
import subprocess
import sys
import time

CFG = json.load(open(sys.argv[1]))
EXE = CFG.get("ansysedt") or os.path.join(
    os.environ["ANSYSEM_ROOT261"], "ansysedt.exe"
)
PROJ = os.path.normpath(CFG["project"])
LOGF = os.path.splitext(PROJ)[0] + "_batch.log"
cmd = [EXE, "-ng", "-LogFile", LOGF, "-batchsolve"]
if CFG.get("target"):
  # Verified syntax: -batchsolve <designName>:Nominal <project>
  # (<designName>:Nominal:<SetupName> is UNVERIFIED: not run in the L2 campaign)
  cmd.append(CFG["target"])
cmd += ["-machinelist", f"list=localhost:1:{int(CFG.get('cores', 4))}", PROJ]
if os.path.exists(LOGF):
  os.remove(LOGF)
proc = subprocess.Popen(
    cmd, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
)
print("started pid", proc.pid, " ".join(cmd), flush=True)

t0 = time.time()
time.sleep(CFG.get("first_poll_s", 60))
while proc.poll() is None and time.time() - t0 < CFG.get("timeout_s", 7200):
  time.sleep(CFG.get("poll_s", 30))
if proc.poll() is None:
  proc.kill()  # only the PID started here

status = {}
text = open(LOGF, errors="ignore").read() if os.path.exists(LOGF) else ""
for m in re.finditer(
    r"Design:(\S+) \([^)]*\), (Normal completion|Simulation completed with"
    r" execution error)",
    text,
):
  status[m.group(1)] = "ok" if m.group(2).startswith("Normal") else "error"
errors = re.findall(r"\[error\][^\r\n]*", text)
print(
    json.dumps(
        {
            "returncode": proc.returncode,
            "elapsed_s": round(time.time() - t0),
            "designs": status,
            "errors": errors[:10],
            "stopped": "Stopping Batch Run" in text,
        },
        indent=1,
    )
)
