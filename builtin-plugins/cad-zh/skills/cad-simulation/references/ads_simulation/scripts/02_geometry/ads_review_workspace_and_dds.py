# Verified: Keysight ADS 2027 keysight.ads.de + keysight.ads.dds, ADS console python.exe over SSH,
# mismatched-load reflection benchmark, 2026-10-19. VAR block variables are set through the
# ParamRepeated 'Variable Value' = [[name, value], ...].
"""Build an ADS review workspace + schematic from netlist variables and render a Data Display.

Usage: <HPEESOF_DIR>/tools/python/python.exe ads_review_workspace_and_dds.py
<status.json>
Env: HPEESOF_DIR, ADS_TOOL_DIR (tool folder under the local simulation root
that holds
     <stem>.ds from ../04_solve/ads_run_netlist_sparam_dump.py), ADS_STEM
     (default
     mismatched_reflection), CAPTURE_DIR.
Schematic: Term / TLIN / R / GROUND per load, S_Param, VAR. Data Display:
equations, a
single-metric plot with markers at 1 GHz, printed to PDF with
print_pages_by_name(...,
fit_to_page=True) (native DDS render). The solve is NOT repeated; the
netlist-run dataset
is copied into the workspace. Close any ADS GUI that has this workspace open
first: a GUI
process (and its hpeesofemx child) keeps a handle on the folder, and the rebuild
then fails
with "Workspace directory already exists" even after de.close_workspace().
Schematic picture: ../06_capture/ads_rpyc_schematic_grab.py against a running
ADS GUI.
"""

import ctypes
import glob
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time
import traceback
import types

STATUS = pathlib.Path(sys.argv[1])
# pythonw has no std handles; make SetStdHandle accept any handle value so the
# ADS remoting module (which redirects stdout) imports cleanly.
ctypes.windll.kernel32.SetStdHandle.argtypes = [
    ctypes.c_uint32,
    ctypes.c_void_p,
]
ctypes.windll.kernel32.GetStdHandle.restype = ctypes.c_void_p
_log = open(str(STATUS) + ".log", "w", buffering=1)
sys.stdout = sys.stderr = _log

hp = pathlib.Path(os.environ["HPEESOF_DIR"])
os.environ["HPEESOF_DIR"] = str(hp)
os.add_dll_directory(str(hp / "bin"))
os.environ["PATH"] = str(hp / "bin") + os.pathsep + os.environ.get("PATH", "")
os.chdir(
    os.path.expanduser("~")
)  # ADS agsl.dll scans cwd: never start in System32
ADS_DIR = pathlib.Path(
    os.environ["ADS_TOOL_DIR"]
)  # <local_sim_root>/<study folder>/ads_simulation
STEM = os.environ.get("ADS_STEM", "mismatched_reflection")
WRK = ADS_DIR / f"{STEM}_wrk"
LIB, CELL = "review_lib", STEM
CAPS = pathlib.Path(
    os.environ.get("CAPTURE_DIR", ".")
)  # scratch dir on the execution host
VARS = [
    ["z0_line", "50 Ohm"],
    ["td_line", "100 ps"],
    ["f0_line", "1 GHz"],
    ["e_line", "360*f0_line*td_line"],
    ["z0_port", "50 Ohm"],
    ["r_load_25", "25 Ohm"],
    ["r_load_75", "75 Ohm"],
    ["r_load_100", "100 Ohm"],
]
status = {}


def save():
  STATUS.write_text(json.dumps(status, indent=2, default=str), encoding="utf-8")


def session():
  from keysight.ads._de.remoting._mcp_worker import _Session  # pylint: disable=g-import-not-at-top

  ports = []
  for sf in glob.glob(os.path.expanduser(r"~\hpeesof\de\sessions\*.json")):
    d = json.load(open(sf, encoding="utf-8"))
    if d.get("rpyc_port") or d.get("port"):
      ports.append(d.get("rpyc_port") or d.get("port"))
  s = _Session()
  s.connect(port=ports[-1])
  return s


def set_param(inst, name, val):
  for p in inst.parameters:
    if p.name.lower() == name.lower():
      p.value = val
      return True
  return False


try:
  try:
    s = session()
    s._rpyc_conn.execute("import keysight.ads.de as de\ntry:\n    de.close_workspace()\nexcept Exception:\n    pass\n")  # pylint: disable=protected-access
    s.disconnect()
    status["closed_ws"] = True
    time.sleep(2)
  except Exception as e:  # pylint: disable=broad-except
    status["close_ws_skip"] = repr(e)

  from keysight.ads import de  # pylint: disable=g-import-not-at-top
  from keysight.ads.de import db_uu  # pylint: disable=g-import-not-at-top

  shutil.rmtree(WRK, ignore_errors=True)
  ws = de.create_workspace(str(WRK))
  ws.open()
  lib = de.create_new_library(LIB, str(WRK / LIB))
  ws.add_library(LIB, str(WRK / LIB), de.LibraryMode.SHARED)
  lib.setup_schematic_tech()
  d = db_uu.create_schematic(f"{LIB}:{CELL}:schematic")
  dx, dy = 3.0, -3.0
  for idx, r_var in enumerate(["r_load_25", "r_load_75", "r_load_100"]):
    y = idx * dy
    t = d.add_instance(("ads_simulation", "Term", "symbol"), (0.0, y))
    set_param(t, "Num", str(idx + 1))
    set_param(t, "Z", "z0_port")
    d.add_instance(("ads_rflib", "GROUND", "symbol"), (0.0, y - 0.25))
    tl = d.add_instance(("ads_tlines", "TLIN", "symbol"), (dx, y))
    set_param(tl, "Z", "z0_line")
    set_param(tl, "E", "e_line")
    set_param(tl, "F", "f0_line")
    d.add_wire([(0.25, y), (dx, y)])
    rl = d.add_instance(("ads_rflib", "R", "symbol"), (2 * dx, y))
    set_param(rl, "R", r_var)
    d.add_wire([(dx + 1.0, y), (2 * dx, y)])
    d.add_instance(("ads_rflib", "GROUND", "symbol"), (2 * dx + 1.0, y))
  sp = d.add_instance(("ads_simulation", "S_Param", "symbol"), (0.0, 3.0))
  set_param(sp, "Start", "0.01 GHz")
  set_param(sp, "Stop", "10 GHz")
  set_param(sp, "Step", "0.01 GHz")
  var = d.add_instance(("ads_datacmps", "VAR", "symbol"), (2 * dx + 2.0, 3.0))
  try:
    for p in var.parameters:
      if p.name == "Variable Value":
        p.value = VARS
    status["var_value"] = [
        p.value for p in var.parameters if p.name == "Variable Value"
    ]
  except Exception as e:  # pylint: disable=broad-except
    status["var_err"] = repr(e)
  d.save_design()
  ws.close()
  shutil.copy2(ADS_DIR / f"{STEM}.ds", WRK / f"{STEM}.ds")
  status["rebuilt"] = True
  save()

  # Data Display
  sys.modules.setdefault("PySide6", types.SimpleNamespace())
  sys.modules.setdefault(
      "PySide6.QtWidgets", types.SimpleNamespace(QWidget=object)
  )
  import keysight.ads.dds as dds  # pylint: disable=g-import-not-at-top

  font = dds.TextProperties.default_font()
  tp = dds.TextProperties(font=font, size=14)
  f = dds.new_dds_file(STEM, str(WRK))
  f.add_external_dataset_path(str(WRK))
  p0 = f.pages[0]
  for i, (lhs, rhs) in enumerate([
      ("mag_S11_ZL25", "mag(S(1,1))"),
      ("mag_S22_ZL75", "mag(S(2,2))"),
      ("mag_S33_ZL100", "mag(S(3,3))"),
  ]):
    eq = p0.add_equation(f"{lhs} = {rhs}", (200, 120 + 240 * i))
    try:
      eq.text_properties = tp
      eq.calculate()
    except Exception:  # pylint: disable=broad-except
      pass
  f.recalculate_equations()
  p1 = f.new_page("S11_magnitude")
  plt = p1.add_plot(
      location=dds.Rect(top=1500, left=1800, bottom=6800, right=10600),
      traces=["mag_S11_ZL25", "mag_S22_ZL75", "mag_S33_ZL100"],
      title="",
  )
  for i, tr in enumerate(plt.traces):
    try:
      mk = tr.add_marker(f"m{i + 1}", 1.0e9)
      mk.readout_text_properties = tp
      mk.label_text_properties = tp
    except Exception as e:  # pylint: disable=broad-except
      status.setdefault("marker_err", []).append(repr(e))
  f.save(f"{STEM}_results.dds", str(WRK))
  pdf = ADS_DIR / f"{STEM}_dds_S11.pdf"
  f.print_pages_by_name(str(pdf), [p1.name], fit_to_page=True)
  f.close()
  status["dds_pdf"] = pdf.stat().st_size
  save()
  # Schematic window + grab: ../06_capture/ads_rpyc_schematic_grab.py against a running ADS GUI.
  # Owner review of the plot: hpeesofdds.exe <stem>_results.dds opens a standalone Data Display.
except Exception:  # pylint: disable=broad-except
  status["err"] = traceback.format_exc()
status["DONE"] = True
save()
