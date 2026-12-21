# Verified: Ansys Circuit 2026 R1 (Nexxim LNA), PyAEDT 1.5.0, Windows pythonw task,
# mismatched-load reflection benchmark, 2026-10-18 (solve 11 s).
"""N terminated ideal lines in Ansys Circuit (Nexxim LNA): build, solve, export, archive.

Run with the Python environment that has PyAEDT:
  pythonw.exe circuit_terminated_lines_lna.py <cfg.json>
cfg:
  {"out_dir": "<tool folder>", "log": "<log file>",
   "stem": "terminated_lines",            optional, file-name stem
   "version": "2026.1",                   optional, AEDT version
   "z0_line": "50ohm", "td_line": "100ps", optional line parameters
   "loads_ohm": [25, 75, 100],            optional, one port/line/load per value
   "sweep": "LIN 0.01GHz 10GHz 0.01GHz"}  optional LNA sweep

Writes ONLY into out_dir:
  <stem>.aedt (+ .aedtresults)    solved project
  <stem>_report_S11.csv           AEDT report export (mag + dB of each S(Pn,Pn))
  <stem>.s<N>p                    AEDT Touchstone export
  <stem>_netlist.cir              Nexxim netlist, if AEDT left one in the
  results
  <stem>.aedtz                    AEDT archive with results
"""

import glob
import json
import os
import shutil
import sys
import traceback

CFG = json.load(open(sys.argv[1]))
OUT = CFG["out_dir"]
LOG = open(CFG["log"], "w", buffering=1)
sys.stdout = LOG
sys.stderr = LOG

from ansys.aedt.core import Circuit, Desktop  # pylint: disable=g-import-not-at-top

STEM = CFG.get("stem", "terminated_lines")
VERSION = CFG.get("version", "2026.1")
PROJ = os.path.join(OUT, STEM + ".aedt")
DESIGN = CFG.get("design", STEM)
SETUP = "LNA_Setup"
SWEEP = CFG.get("sweep", "LIN 0.01GHz 10GHz 0.01GHz")
# (port, line, resistor, load variable, value, schematic y) per load; rows 0.03 m apart.
LOADS = tuple(
    (f"Port{r:g}", f"TL{r:g}", f"R{r:g}", f"r_load_{r:g}", r, 0.08 - 0.03 * i)
    for i, r in enumerate(CFG.get("loads_ohm", [25, 75, 100]))
)


def lr_pins(comp):
  return sorted(comp.pins, key=lambda p: p.location[0])


def main():
  os.makedirs(OUT, exist_ok=True)
  for p in (PROJ, PROJ + ".lock"):
    if os.path.exists(p):
      os.remove(p)
  shutil.rmtree(PROJ + "results", ignore_errors=True)
  # PyAEDT 1.5.0 may still attach to an AEDT already running on the desktop even with
  # new_desktop=True (it logs "Returning found Desktop session with PID ...").
  desktop = Desktop(version=VERSION, non_graphical=True, new_desktop=True)
  try:
    cir = Circuit(
        project=PROJ,
        design=DESIGN,
        version=VERSION,
        non_graphical=True,
        new_desktop=False,
    )
    cir["z0_line"] = CFG.get("z0_line", "50ohm")
    cir["td_line"] = CFG.get("td_line", "100ps")
    for *_, r_var, r_val, _y in LOADS:
      cir[r_var] = f"{r_val:g}ohm"
    sch = cir.modeler.schematic
    for port_name, tl_name, r_name, r_var, _, y in LOADS:
      p = sch.create_interface_port(port_name, location=[0.02, y])
      tl = sch.create_component(
          name=tl_name,
          component_library="Ideal Distributed",
          component_name="TRLTD_NX",
          location=[0.045, y],
      )
      tl.set_property("Z0", "z0_line")
      tl.set_property("TD", "td_line")
      rl = sch.create_resistor(r_name, value=r_var, location=[0.07, y])
      gnd = sch.create_gnd(location=[0.085, y - 0.008])
      tl_l, tl_r = lr_pins(tl)
      rl_l, rl_r = lr_pins(rl)
      sch.create_wire([p.pins[0].location, tl_l.location])
      sch.create_wire([tl_r.location, rl_l.location])
      rl_r.connect_to_component(gnd.pins[0], use_wire=True)
    setup = cir.create_setup(SETUP)
    setup.props["SweepDefinition"]["Data"] = SWEEP
    setup.update()
    print(
        "port impedances (default 50 Ohm interface ports):",
        [getattr(p, "impedance", None) for p in cir.excitation_objects.values()]
        if hasattr(cir, "excitation_objects")
        else "n/a",
    )
    ok = cir.analyze_setup(SETUP)
    print("analyze_setup", ok)

    exprs = []
    for port_name, *_ in LOADS:
      exprs += [
          f"mag(S({port_name},{port_name}))",
          f"dB(S({port_name},{port_name}))",
      ]
    cir.post.create_report(
        expressions=exprs,
        setup_sweep_name=SETUP,
        domain="Sweep",
        plot_name="S11_export",
    )
    cir.post.export_report_to_csv(OUT, "S11_export")
    src = os.path.join(OUT, "S11_export.csv")
    dst = os.path.join(OUT, STEM + "_report_S11.csv")
    if os.path.exists(dst):
      os.remove(dst)
    os.replace(src, dst)
    print("report csv", dst, os.path.getsize(dst))
    # Single-metric |S11| plot for the deck (native AEDT report).
    cir.post.create_report(
        expressions=[f"mag(S({p},{p}))" for p, *_ in LOADS],
        setup_sweep_name=SETUP,
        domain="Sweep",
        plot_name="S11_magnitude",
    )
    ts = os.path.join(OUT, f"{STEM}.s{len(LOADS)}p")
    r = cir.export_touchstone(setup=SETUP, output_file=ts)
    print("touchstone", r, os.path.exists(ts))
    cir.save_project()
    nets = sorted(
        glob.glob(
            os.path.join(PROJ + "results", "**", "*.cir"), recursive=True
        ),
        key=os.path.getmtime,
    )
    if nets:
      shutil.copy2(nets[-1], os.path.join(OUT, STEM + "_netlist.cir"))
      print("netlist", nets[-1])
    aedtz = os.path.join(OUT, STEM + ".aedtz")
    if os.path.exists(aedtz):
      os.remove(aedtz)
    cir.archive_project(project_path=aedtz, include_results_file=True)
    print("aedtz", os.path.exists(aedtz))
    cir.close_project(save=False)
    print("DONE")
  except Exception:  # pylint: disable=broad-except
    traceback.print_exc()
    print("FAILED")
  finally:
    try:
      desktop.release_desktop(close_projects=True, close_on_exit=True)
    except Exception:  # pylint: disable=broad-except
      traceback.print_exc()


main()
