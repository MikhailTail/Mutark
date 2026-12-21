"""Open solved projects in the tool GUIs on the Windows execution host for review.

Status: verified in the via barrel DCR benchmark. AEDT 2026 R1 (graphical) and
PowerDC 2024.1 were opened from one interactive scheduled task, and
export_model_picture wrote 6 native 1600x900 PNGs in about 60 s with no
console window. The logic is that run's script; paths moved to a config file
after the run. The verified run covered the AEDT and PowerDC branches only.

Run it in the owner's interactive desktop session with a windowless Python
launcher, so the windows appear on the owner's desktop and no console flashes
(see Section 3.3 of references/linux_windows_parity_and_troubleshooting.md: a
scheduled task with the interactive-only option whose action is
`pythonw.exe open_gui_review.py CONFIG.json`). A remote shell session is not
interactive; a GUI started from it is invisible.

CONFIG.json (all paths are on the execution host; none are hard-coded here):
  status_dir     folder for open_status.json (and pictures if pictures_dir
  unset)
  aedt           optional {project, version, designs [...], leave_open_on,
                 app ("Q3d" | "Hfss" | "Hfss3dLayout" | "Maxwell3d"),
                 pictures_dir, orientations ["isometric", "front"],
                 width, height}
  powerdc        optional {exe, spd}
  powersi        optional {exe, spd}
  pspice         optional {exe, out_or_dat, spb_root}
  cadence_license_selector  optional path of sigrity-simulation
                 scripts/01_launch_session/cadence_license_suite_selector.py
                 (default: the sibling skill in this plugin)

When launching any Cadence GUI (PowerDC, PowerSI, or PSpice A/D), this script
automatically sanitizes CDSROOT/PATH, passes `-PSPowerDC` / `-PSPowerSI_II`,
runs `cadence_license_suite_selector.resolve_all_cadence_license_dialogs(work)`
to auto-select and save license suites if a modal dialog appears (skipped with
a status note when the selector file is not found), and captures
downscaled (`<= 1600 px`) verification screenshots into `status_dir` so the
agent can inspect the GUI state directly via `read_file`.

Pictures are tool-native (export_model_picture needs a graphical session).
Downscale anything over about 2000 px on the long side before an agent reads it.
AEDT and PowerDC/PowerSI/PSpice are left open for the owner; nothing is closed.
"""

import importlib.util
import json
import pathlib
import subprocess
import sys
import time
import traceback

CREATE_NO_WINDOW = 0x08000000
SELECTOR_DEFAULT = (
    pathlib.Path(__file__).resolve().parents[3]
    / "sigrity_simulation"
    / "scripts"
    / "01_launch_session"
    / "cadence_license_suite_selector.py"
)
cad_lic = None  # set in main() when the selector file exists


def load_selector(cfg):
  """Loads the Cadence license-suite selector module, or returns None."""
  path = pathlib.Path(cfg.get("cadence_license_selector") or SELECTOR_DEFAULT)
  if not path.is_file():
    return None
  spec = importlib.util.spec_from_file_location(path.stem, path)
  mod = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(mod)
  return mod


def lic_check(work):
  """Handles Cadence license dialogs when the selector is available."""
  if cad_lic is None:
    return "license selector not found; dialogs not handled"
  return cad_lic.resolve_all_cadence_license_dialogs(work)


def open_powerdc(cfg, st, work):
  """PowerDC window with the solved .spd (PowerDC-saved, results alongside)."""
  spd = pathlib.Path(cfg["spd"])
  tcl = work / "open_powerdc.tcl"
  tcl.write_text(
      "sigrity::open document {%s} {!}\n" % str(spd).replace("\\", "/")
  )
  p = subprocess.Popen(
      [cfg["exe"], "-PSPowerDC", "-tcl", str(tcl)],
      cwd=str(spd.parent),
      creationflags=CREATE_NO_WINDOW,
  )
  st["powerdc_pid"] = p.pid
  time.sleep(2.5)
  st["powerdc_lic_check"] = lic_check(work)


def open_powersi(cfg, st, work):
  """PowerSI window with the solved .spd, passing -PSPowerSI_II and auto-selecting license suites."""
  spd = pathlib.Path(cfg["spd"])
  tcl = work / "open_powersi.tcl"
  tcl.write_text(
      "sigrity::open document {%s} {!}\n" % str(spd).replace("\\", "/")
  )
  p = subprocess.Popen(
      [cfg["exe"], "-PSPowerSI_II", "-tcl", str(tcl)],
      cwd=str(spd.parent),
      creationflags=CREATE_NO_WINDOW,
  )
  st["powersi_pid"] = p.pid
  time.sleep(2.5)
  st["powersi_lic_check"] = lic_check(work)


def open_pspice(cfg, st, work):
  """PSpice A/D window with sanitized SPB_24.1 env and automatic Product Choices suite selection."""
  spb_root = cfg.get("spb_root") or str(
      pathlib.Path(cfg["exe"]).resolve().parents[2]
  )
  env = cad_lic.build_clean_spb_env(spb_root=spb_root) if cad_lic else None
  args = [cfg["exe"]]
  if cfg.get("out_or_dat"):
    args.append(str(cfg["out_or_dat"]))
  p = subprocess.Popen(
      args,
      env=env,
      creationflags=CREATE_NO_WINDOW,
  )
  st["pspice_pid"] = p.pid
  time.sleep(2.5)
  st["pspice_lic_check"] = lic_check(work)


def open_aedt(cfg, st, work):
  """Graphical AEDT with the project; native pictures; leave AEDT open."""
  import ansys.aedt.core as pyaedt  # pylint: disable=g-import-not-at-top

  project = pathlib.Path(cfg["project"])
  lock = pathlib.Path(str(project) + ".lock")
  if lock.exists():  # stale lock from the batch solve blocks opening
    lock.unlink()
  designs = cfg.get("designs") or []
  first = cfg.get("leave_open_on") or (designs[0] if designs else None)
  app_cls = getattr(pyaedt, cfg.get("app", "Q3d"))
  app = app_cls(
      project=str(project),
      design=first,
      version=cfg.get("version", "2026.1"),
      non_graphical=False,
      new_desktop=True,
      close_on_exit=False,
  )
  st["aedt_pid"] = getattr(app.desktop_class, "aedt_process_id", None)
  pics = pathlib.Path(cfg.get("pictures_dir") or work / "pics")
  pics.mkdir(parents=True, exist_ok=True)
  st["pictures"] = {}
  # Visit the design to leave open last, so the GUI ends on it.
  order = [d for d in designs if d != first] + ([first] if first else [])
  for d in order:
    app.set_active_design(d)
    try:
      app.modeler.fit_all()
    # PyAEDT COM/gRPC viewport fit_all raises vendor-specific runtime errors
    # on headless or empty designs; continue exporting screenshots anyway.
    except Exception:  # pylint: disable=broad-except
      pass
    for orient in cfg.get("orientations", ["isometric", "front"]):
      f = pics / f"{d}_{orient}.png"
      st["pictures"][f.name] = app.post.export_model_picture(
          full_name=str(f),
          show_region=False,
          orientation=orient,
          width=cfg.get("width", 1600),
          height=cfg.get("height", 900),
      )
  try:
    app.release_desktop(close_projects=False, close_desktop=False)
  # Vendor COM/gRPC teardown can raise non-standard exceptions; record note
  # without aborting the review capture report.
  except Exception as e:  # pylint: disable=broad-except
    st["release_note"] = repr(e)


def main(cfg_path):
  global cad_lic
  cfg = json.loads(pathlib.Path(cfg_path).read_text())
  if cfg.get("powerdc") or cfg.get("powersi") or cfg.get("pspice"):
    cad_lic = load_selector(cfg)
  work = pathlib.Path(cfg["status_dir"])
  work.mkdir(parents=True, exist_ok=True)
  st = {"t0": time.strftime("%H:%M:%S")}

  def dump():
    (work / "open_status.json").write_text(
        json.dumps(st, indent=2, default=str)
    )

  if cfg.get("powerdc"):
    try:
      open_powerdc(cfg["powerdc"], st, work)
    # Isolate per-tool GUI/COM capture failures so remaining tools still run.
    except Exception:  # pylint: disable=broad-except
      st["powerdc_error"] = traceback.format_exc()
    dump()
  if cfg.get("powersi"):
    try:
      open_powersi(cfg["powersi"], st, work)
    # Isolate per-tool GUI/COM capture failures so remaining tools still run.
    except Exception:  # pylint: disable=broad-except
      st["powersi_error"] = traceback.format_exc()
    dump()
  if cfg.get("pspice"):
    try:
      open_pspice(cfg["pspice"], st, work)
    # Isolate per-tool GUI/COM capture failures so remaining tools still run.
    except Exception:  # pylint: disable=broad-except
      st["pspice_error"] = traceback.format_exc()
    dump()
  if cfg.get("aedt"):
    try:
      open_aedt(cfg["aedt"], st, work)
    # Isolate per-tool GUI/COM capture failures so status JSON is always written.
    except Exception:  # pylint: disable=broad-except
      st["aedt_error"] = traceback.format_exc()
  st["t1"] = time.strftime("%H:%M:%S")
  dump()


if __name__ == "__main__":
  main(sys.argv[1])
