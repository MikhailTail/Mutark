# Verified: AEDT 2026 R1, PyAEDT 1.5.0 Circuit(..., new_desktop=False, aedt_process_id=PID)
# attach to the open GUI, maximize + ZoomToFit + PrintWindow (2581x1389), mismatched-load
# reflection benchmark, 2026-10-19.
"""Capture the schematic window of a Circuit project that is already open in AEDT on Windows.

Usage: pythonw.exe aedt_attach_schematic_printwindow.py <status.json> <aedt_pid>
Env: AEDT_PROJECT_NAME and AEDT_DESIGN (the open project and design),
CAPTURE_DIR,
     AEDT_VERSION (default 2026.1).
Attaches to the running graphical AEDT, closes report windows, maximizes the
main
window (title prefix "Ansys Electronics Desktop"), zooms the schematic to fit,
captures it with PrintWindow (works while the desktop is locked), and leaves
AEDT
and the project open.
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
PID = int(sys.argv[2])
OUT = pathlib.Path(
    os.environ.get("CAPTURE_DIR", ".")
)  # output scratch directory
user32 = ctypes.windll.user32
ctypes.windll.shcore.SetProcessDpiAwareness(2)
status = {}


def wins(pid):
  out = []

  def cb(h, _):
    p = wintypes.DWORD()
    user32.GetWindowThreadProcessId(h, ctypes.byref(p))
    if p.value == pid and win32gui.GetWindowText(h):
      l, t, r, b = win32gui.GetWindowRect(h)
      out.append({
          "hwnd": h,
          "title": win32gui.GetWindowText(h),
          "vis": bool(win32gui.IsWindowVisible(h)),
          "size": (r - l, b - t),
          "cls": win32gui.GetClassName(h),
      })
    return True

  win32gui.EnumWindows(cb, None)
  return out


def grab(hwnd, path):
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


try:
  from ansys.aedt.core import Circuit  # pylint: disable=g-import-not-at-top

  cir = Circuit(
      project=os.environ["AEDT_PROJECT_NAME"],
      design=os.environ["AEDT_DESIGN"],
      version=os.environ.get("AEDT_VERSION", "2026.1"),
      non_graphical=False,
      new_desktop=False,
      aedt_process_id=PID,
  )
  try:
    cir.odesign.GetModule("ReportSetup").CloseAllReports()
  except Exception:  # pylint: disable=broad-except
    pass
  ed = cir.modeler.schematic.oeditor
  status["windows"] = wins(PID)
  main = [
      w
      for w in status["windows"]
      if w["title"].startswith("Ansys Electronics Desktop")
  ]
  hwnd = main[0]["hwnd"]
  user32.ShowWindow(hwnd, 9)
  time.sleep(0.5)
  user32.ShowWindow(hwnd, 3)
  time.sleep(2)
  ed.ZoomToFit()
  time.sleep(2)
  status["schematic_size"] = grab(hwnd, OUT / "ansys_circuit_schematic.png")
except Exception:  # pylint: disable=broad-except
  status["err"] = traceback.format_exc()
status["DONE"] = True
STATUS.write_text(json.dumps(status, indent=2, default=str), encoding="utf-8")
