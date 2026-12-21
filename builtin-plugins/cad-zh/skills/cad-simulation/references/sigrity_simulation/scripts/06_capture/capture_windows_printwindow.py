# Verified: Windows Session 1 PrintWindow capture of Clarity 3D Workbench and Cadence BNP
# Viewer windows, works while the desktop is locked (coax impedance benchmark, 2026-10-18).
"""Capture top-level windows of a process in Session 1 with PrintWindow.

Usage: pythonw.exe capture_windows_printwindow.py <cfg.json>
cfg: {"title_contains": "Clarity", "out_dir": "<capture dir>", "prefix": "shot",
      "max_px": 1600, "foreground": true, "maximize": false, "pid": optional}
Needs Pillow.
Writes <prefix>_<n>.png (downscaled so max side <= max_px) and
<prefix>_windows.json.
"""

import ctypes
import ctypes.wintypes as wt
import json
import os
import sys
import time

from PIL import Image

cfg = json.load(open(sys.argv[1], encoding="utf-8"))
try:
  ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:  # pylint: disable=broad-except
  pass
u32 = ctypes.windll.user32
g32 = ctypes.windll.gdi32
found = []


def cb(hwnd, _):
  if u32.IsWindowVisible(hwnd):
    n = u32.GetWindowTextLengthW(hwnd)
    if n:
      buf = ctypes.create_unicode_buffer(n + 1)
      u32.GetWindowTextW(hwnd, buf, n + 1)
      pid = wt.DWORD()
      u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
      if cfg.get("pid") and int(cfg["pid"]) != pid.value:
        return True
      if cfg["title_contains"].lower() in buf.value.lower():
        found.append((hwnd, buf.value))
  return True


u32.EnumWindows(ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)(cb), 0)
meta = []
for i, (hwnd, title) in enumerate(found):
  if cfg.get("maximize", False):
    u32.ShowWindow(hwnd, 3)
    time.sleep(1.5)
  if cfg.get("foreground", True):
    u32.keybd_event(0x12, 0, 0, 0)
    u32.SetForegroundWindow(hwnd)
    u32.keybd_event(0x12, 0, 2, 0)
    time.sleep(0.8)
  r = wt.RECT()
  u32.GetWindowRect(hwnd, ctypes.byref(r))
  w, h = r.right - r.left, r.bottom - r.top
  if w <= 0 or h <= 0:
    continue
  hdc = u32.GetWindowDC(hwnd)
  mdc = g32.CreateCompatibleDC(hdc)
  bmp = g32.CreateCompatibleBitmap(hdc, w, h)
  g32.SelectObject(mdc, bmp)
  u32.PrintWindow(hwnd, mdc, 2)

  class BIH(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD),
        ("biWidth", wt.LONG),
        ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD),
        ("biBitCount", wt.WORD),
        ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD),
        ("biXPelsPerMeter", wt.LONG),
        ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD),
        ("biClrImportant", wt.DWORD),
    ]

  bih = BIH(ctypes.sizeof(BIH), w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
  buf = ctypes.create_string_buffer(w * h * 4)
  g32.GetDIBits(mdc, bmp, 0, h, buf, ctypes.byref(bih), 0)
  img = Image.frombuffer("RGBA", (w, h), buf, "raw", "BGRA", 0, 1).convert(
      "RGB"
  )
  g32.DeleteObject(bmp)
  g32.DeleteDC(mdc)
  u32.ReleaseDC(hwnd, hdc)
  s = cfg.get("max_px", 1600) / max(w, h)
  if s < 1:
    img = img.resize((int(w * s), int(h * s)), Image.LANCZOS)
  p = os.path.join(cfg["out_dir"], "%s_%d.png" % (cfg.get("prefix", "shot"), i))
  img.save(p)
  meta.append({
      "hwnd": int(hwnd),
      "title": title,
      "rect": [r.left, r.top, r.right, r.bottom],
      "png": p,
  })
json.dump(
    meta,
    open(
        os.path.join(
            cfg["out_dir"], cfg.get("prefix", "shot") + "_windows.json"
        ),
        "w",
    ),
    indent=1,
)
