"""Capture PowerDC layout/stackup images on the Windows execution host.

Status: verified (straight trace and via barrel DCR benchmarks) for `save
layoutViewWithZoomedRegion`
(layout PNG) and the PrintWindow capture of the main window and the Stackup
dialog; all images non-black. `sigrity::snapshot layer` produced no file in
those runs and is UNVERIFIED.
Policy: report pictures come only from the tool; PowerDC has no batch image
export, so this runs in the GUI session on the execution host (tools with a
native export API, such as AEDT export_model_picture, do not need this).
Image size: the layout PNG is about 3345 x 1271 px. Downscale or crop any
image over about 3000 px on a side before an agent reads it or the report
embeds it.

Run in the user's interactive desktop session (for example a scheduled task with
the "run only when user is logged on" option) using a windowless Python launcher
(pythonw.exe), so no console appears. Requires pywin32 and Pillow.

PowerDC facts this script relies on:
  * Native image export exists only as TCL in a GUI session:
      sigrity::snapshot layer {all|<layer>} -w W -h H -p <file.bmp>
      sigrity::zoom area -left .. -right .. -bottom .. -top ..   (units: mm)
      sigrity::save layoutViewWithZoomedRegion -fileName {<file.png>}
  * The Stackup and Pad Stack dialogs have no image export; open them with
      sigrity::open window stackup | padStack
    and capture the dialog window with PrintWindow (works when the window is
    covered; returns black if the desktop is locked and DWM stops composing).
The PowerDC window is left open afterwards for the engineer to inspect.

Usage: pythonw powerdc_layout_and_dialog_capture.py CONFIG.json
CONFIG keys: powerdc_exe, spd, out_dir, tag, zoom_mm [l, r, b, t],
             layers ["all", ...], windows ["stackup", "padStack"], timeout_s
Writes <out_dir>/<tag>_*.png|bmp and <out_dir>/<tag>_capture_status.json.
"""

import ctypes
import json
import os
import subprocess
import sys
import time

from PIL import Image
import win32con
import win32gui
import win32process
import win32ui

PW_RENDERFULLCONTENT = 2
CREATE_NO_WINDOW = 0x08000000


def _windows_of(pid):
  found = []

  def cb(hwnd, _):
    if win32gui.IsWindowVisible(hwnd):
      _, wpid = win32process.GetWindowThreadProcessId(hwnd)
      if wpid == pid and win32gui.GetWindowText(hwnd):
        found.append(hwnd)
    return True

  win32gui.EnumWindows(cb, None)
  return found


def capture(hwnd, path):
  l, t, r, b = win32gui.GetWindowRect(hwnd)
  w, h = r - l, b - t
  hdc = win32gui.GetWindowDC(hwnd)
  src = win32ui.CreateDCFromHandle(hdc)
  mem = src.CreateCompatibleDC()
  bmp = win32ui.CreateBitmap()
  bmp.CreateCompatibleBitmap(src, w, h)
  mem.SelectObject(bmp)
  ok = ctypes.windll.user32.PrintWindow(
      hwnd, mem.GetSafeHdc(), PW_RENDERFULLCONTENT
  )
  info = bmp.GetInfo()
  img = Image.frombuffer(
      "RGB",
      (info["bmWidth"], info["bmHeight"]),
      bmp.GetBitmapBits(True),
      "raw",
      "BGRX",
      0,
      1,
  )
  img.save(path)
  win32gui.DeleteObject(bmp.GetHandle())
  mem.DeleteDC()
  src.DeleteDC()
  win32gui.ReleaseDC(hwnd, hdc)
  # all-black image -> desktop locked or window not composed
  return bool(ok), img.getextrema() != ((0, 0), (0, 0), (0, 0))


def main(cfg_path):
  cfg = json.load(open(cfg_path))
  out, tag = cfg["out_dir"], cfg["tag"]
  os.makedirs(out, exist_ok=True)
  st = {"start": time.strftime("%H:%M:%S"), "files": {}, "windows": {}}
  spd = cfg["spd"].replace("\\", "/")
  o = out.replace("\\", "/")
  l, r, b, t = cfg["zoom_mm"]
  tcl = [f"sigrity::open document {{{spd}}} {{!}}"]
  for lay in cfg.get("layers", ["all"]):
    tcl.append(
        f"sigrity::snapshot layer {{{lay}}} -w {{1600}} -h {{900}} -p"
        f" {{{o}/{tag}_snapshot_{lay}.bmp}}"
    )
  tcl.append(
      f"sigrity::zoom area -left {{{l} mm}} -right {{{r} mm}} -bottom {{{b}"
      f" mm}} -top {{{t} mm}}"
  )
  tcl.append(
      "sigrity::save layoutViewWithZoomedRegion -fileName"
      f" {{{o}/{tag}_layout_zoom.png}} {{!}}"
  )
  for win in cfg.get("windows", []):
    tcl.append(f"sigrity::open window {win}")
  tcl_path = os.path.join(out, f"{tag}_capture.tcl")
  open(tcl_path, "w").write("\n".join(tcl) + "\n")
  p = subprocess.Popen(
      [cfg["powerdc_exe"], "-PSPowerDC", "-tcl", tcl_path],
      cwd=os.path.dirname(cfg["spd"]),
      creationflags=CREATE_NO_WINDOW,
  )
  st["powerdc_pid"] = p.pid
  deadline = time.time() + cfg.get("timeout_s", 180)
  want = len(cfg.get("windows", [])) + 1
  while time.time() < deadline and len(_windows_of(p.pid)) < want:
    time.sleep(3)
  time.sleep(8)  # let the views finish drawing
  for i, hwnd in enumerate(_windows_of(p.pid)):
    title = win32gui.GetWindowText(hwnd)
    is_main = "PowerDC" in title or "Sigrity" in title
    if is_main:
      win32gui.ShowWindow(hwnd, win32con.SW_MAXIMIZE)
      time.sleep(3)
    path = os.path.join(out, f"{tag}_window_{i}.png")
    ok, nonblack = capture(hwnd, path)
    st["windows"][path] = {
        "title": title,
        "printwindow_ok": ok,
        "non_black": nonblack,
    }
  for f in os.listdir(out):
    if f.startswith(tag) and f.lower().endswith((".bmp", ".png")):
      st["files"][f] = os.path.getsize(os.path.join(out, f))
  st["end"] = time.strftime("%H:%M:%S")
  json.dump(
      st, open(os.path.join(out, f"{tag}_capture_status.json"), "w"), indent=2
  )


if __name__ == "__main__":
  main(sys.argv[1])
