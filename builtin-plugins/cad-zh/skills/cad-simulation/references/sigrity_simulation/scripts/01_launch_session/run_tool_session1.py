# Verified: Windows Session 1 launcher used for Clarity 3D Workbench build, solve, and
# GUI tasks and for BNP Viewer (coax impedance benchmark, 2026-10-18).
"""Launch a Cadence tool command line from a JSON config and log its result.

Usage: pythonw.exe run_tool_session1.py <cfg.json>
cfg: {"cmd": [exe, args...], "cwd": dir, "log": path, "wait": true}
Batch Clarity 3D example: cmd =
["<SIGRITY_ROOT>/tools/bin/Clarity3DWorkbench.exe",
  "-tcl", "<script.tcl>", "-b", "NOGRAPH"]; drop "-b NOGRAPH" and set wait=false
to leave the GUI open for owner review. Paths come from the cfg file.
Runs with CREATE_NO_WINDOW (no console flash in Session 1). When wait is true it
waits and appends rc + stdout/stderr tail to the log; else it logs the PID.
"""

import json
import subprocess
import sys
import time

cfg = json.load(open(sys.argv[1], encoding="utf-8"))
log = open(cfg["log"], "a", encoding="utf-8")
log.write(
    time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    + " start "
    + json.dumps(cfg["cmd"])
    + "\n"
)
log.flush()
flags = 0x08000000  # CREATE_NO_WINDOW
p = subprocess.Popen(
    cfg["cmd"],
    cwd=cfg.get("cwd"),
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    creationflags=flags,
)
log.write("pid %d\n" % p.pid)
log.flush()
if cfg.get("wait", True):
  out, _ = p.communicate()
  log.write("rc %s\n" % p.returncode)
  log.write((out or b"").decode("utf-8", "replace")[-20000:] + "\n")
log.write(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + " done\n")
log.close()
