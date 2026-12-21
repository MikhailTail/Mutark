# Verified: AEDT 2026 R1 graphical, PyAEDT 1.5.0, Windows pythonw task, mismatched-load
# reflection benchmark, 2026-10-19: ReportSetup.ExportImageToFile works. The schematic
# PrintWindow in this file grabbed a 237x39 strip because the main window was not up yet;
# take the schematic picture with aedt_attach_schematic_printwindow.py instead.
"""Ansys Circuit GUI review + native report picture (Windows pythonw).

Usage: pythonw.exe aedt_circuit_open_and_capture.py <status.json>
Env: AEDT_PROJECT (path to solved .aedt project), CAPTURE_DIR,
     AEDT_DESIGN (default: project stem), AEDT_VERSION (default 2026.1),
     AEDT_REPORT (default S11_magnitude).
Opens the solved project in a graphical AEDT (left open for owner review),
tidies the
report legend, and exports the report with ReportSetup.ExportImageToFile.
"""

import ctypes
from ctypes import wintypes
import json
import os
import pathlib
import sys
import time
import traceback

from PIL import Image
import win32gui
import win32ui

STATUS = pathlib.Path(sys.argv[1])
OUT = pathlib.Path(
    os.environ.get("CAPTURE_DIR", ".")
)  # output scratch directory
OUT.mkdir(parents=True, exist_ok=True)
PROJ = os.environ["AEDT_PROJECT"]  # path to solved .aedt project
DESIGN = os.environ.get("AEDT_DESIGN", pathlib.Path(PROJ).stem)
VERSION = os.environ.get("AEDT_VERSION", "2026.1")
REPORT = os.environ.get("AEDT_REPORT", "S11_magnitude")
status = {}
user32 = ctypes.windll.user32
try:
  ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:  # pylint: disable=broad-except
  pass


def save():
  STATUS.write_text(json.dumps(status, indent=2, default=str), encoding="utf-8")


def print_window(hwnd, path):
  l, t, r, b = win32gui.GetWindowRect(hwnd)
  w, h = r - l, b - t
  hdc = win32gui.GetWindowDC(hwnd)
  mdc = win32ui.CreateDCFromHandle(hdc)
  sdc = mdc.CreateCompatibleDC()
  bmp = win32ui.CreateBitmap()
  bmp.CreateCompatibleBitmap(mdc, w, h)
  sdc.SelectObject(bmp)
  user32.PrintWindow(hwnd, sdc.GetSafeHdc(), 2)
  info = bmp.GetInfo()
  im = Image.frombuffer(
      "RGB",
      (info["bmWidth"], info["bmHeight"]),
      bmp.GetBitmapBits(True),
      "raw",
      "BGRX",
      0,
      1,
  )
  win32gui.DeleteObject(bmp.GetHandle())
  sdc.DeleteDC()
  mdc.DeleteDC()
  win32gui.ReleaseDC(hwnd, hdc)
  im.save(path)
  return im.size


def main_window(pid):
  found = []

  def cb(hwnd, _):
    if win32gui.IsWindowVisible(hwnd):
      p = wintypes.DWORD()
      user32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
      if p.value == pid:
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        if r - l > 400 and b - t > 300:
          found.append(((r - l) * (b - t), hwnd, win32gui.GetWindowText(hwnd)))
    return True

  win32gui.EnumWindows(cb, None)
  found.sort(reverse=True)
  return found[0] if found else None


try:
  from ansys.aedt.core import Circuit, Desktop  # pylint: disable=g-import-not-at-top

  lock = pathlib.Path(PROJ + ".lock")
  if lock.exists():
    lock.unlink()
  d = Desktop(
      version=VERSION,
      non_graphical=False,
      new_desktop=True,
      close_on_exit=False,
  )
  pid = d.aedt_process_id
  status["aedt_pid"] = pid
  cir = Circuit(
      project=PROJ,
      design=DESIGN,
      version=VERSION,
      non_graphical=False,
      new_desktop=False,
      remove_lock=True,
  )
  rep = cir.odesign.GetModule("ReportSetup")
  status["reports"] = list(rep.GetAllReportNames())
  try:
    rep.ChangeProperty([
        "NAME:AllTabs",
        [
            "NAME:Legend",
            ["NAME:PropServers", REPORT + ":Legend"],
            [
                "NAME:ChangedProps",
                ["NAME:Show Solution Name", "Value:=", False],
                ["NAME:Show Variation Key", "Value:=", False],
            ],
        ],
    ])
  except Exception as e:  # pylint: disable=broad-except
    status["legend_warn"] = repr(e)
  png_report = OUT / f"ansys_circuit_{REPORT}.png"
  rep.ExportImageToFile(REPORT, str(png_report), 1800, 1000)
  status["report_png"] = png_report.stat().st_size
  try:
    rep.CloseAllReports()
  except Exception:  # pylint: disable=broad-except
    pass
  ed = cir.modeler.schematic.oeditor
  time.sleep(2)
  win = main_window(pid)
  if win:
    _, hwnd, title = win
    user32.ShowWindow(hwnd, 3)
    time.sleep(1.5)
    try:
      ed.ZoomToFit()
    except Exception:  # pylint: disable=broad-except
      pass
    time.sleep(1.5)
    status["schematic_size"] = print_window(
        hwnd, OUT / "ansys_circuit_schematic.png"
    )
    status["title"] = title
  status["left_open"] = True
except Exception:  # pylint: disable=broad-except
  status["err"] = traceback.format_exc()
status["DONE"] = True
save()
# AEDT intentionally left running with the project open for owner review.
