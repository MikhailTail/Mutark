# Verified: Cadence PSpice A/D Probe (pspice.exe <file.csd>), Session 1 pythonw task,
# L2 API verification 2026-10-21 + mismatched-load reflection benchmark: GetMenu(hwnd)==0
# (owner-drawn MFC command bar), VK_INSERT (0x2D) opens Add Traces (#32770), Edit control
# ID 301 receives trace expressions via WM_SETTEXT + EN_CHANGE + BM_CLICK OK, and
# PrintWindow(hwnd, hdc, 2) captures the native waveform window.
# Note: the trailing "Output File" step (menu_id(hwnd, "Output File")) is a no-op /
# UNVERIFIED because GetMenu(hwnd)==0.
"""PSpice A/D Probe review window + native trace picture (any Python with pywin32, Session 1).

Usage: pythonw.exe pspice_probe_add_traces_capture.py <status.json>
Env: CDSROOT (SPB install root), PSPICE_CSD (.csd written by the batch run),
CAPTURE_DIR,
     PSPICE_TRACES (default "V(125) V(175) V(200)", the |Gamma| nodes of
     pspice_bridge_s11_batch.py).
Opens the probe data in PSpice A/D (left open for owner review), adds the trace
set
through the Add Traces dialog, and captures the probe window with PrintWindow.
No numbers are typed onto the pictures.
"""

import ctypes
from ctypes import wintypes
import json
import os
import pathlib
import subprocess
import sys
import time
import traceback

from PIL import Image
import win32con
import win32gui
import win32process
import win32ui

STATUS = pathlib.Path(sys.argv[1])
OUT = pathlib.Path(
    os.environ.get("CAPTURE_DIR", ".")
)  # scratch dir on the execution host
OUT.mkdir(parents=True, exist_ok=True)
CSD = os.environ["PSPICE_CSD"]  # .csd written by the batch run
PSP = os.path.join(os.environ["CDSROOT"], "tools", "bin", "pspice.exe")
status = {}
user32 = ctypes.windll.user32
SendMessageW = user32.SendMessageW
SendMessageW.argtypes = [
    wintypes.HWND,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
]
SendMessageW.restype = wintypes.LPARAM
try:
  ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:  # pylint: disable=broad-except
  pass


def save():
  STATUS.write_text(json.dumps(status, indent=2, default=str), encoding="utf-8")


def clean_env():
  root = os.environ["CDSROOT"]  # SPB install root
  env = dict(os.environ)
  env["CDSROOT"] = root
  env["CDS_INST_DIR"] = root
  keep = [
      p
      for p in env.get("PATH", "").split(";")
      if p
      and not (
          ("cadence" in p.lower() or "sigrity" in p.lower())
          and "spb_" not in p.lower()
      )
  ]
  env["PATH"] = ";".join(
      [
          rf"{root}\tools\bin",
          rf"{root}\tools\pspice",
          rf"{root}\tools\capture",
          rf"{root}\tools\fet\bin",
          rf"{root}\tools\pcb\bin",
          rf"{root}\OpenAccess\bin\win32\opt",
      ]
      + keep
  )
  return env


def wins_of(pid, dialog=None):
  out = []

  def cb(h, _):
    if win32gui.IsWindowVisible(h):
      _, p = win32process.GetWindowThreadProcessId(h)
      t = win32gui.GetWindowText(h)
      if p == pid and t:
        if dialog:
          if dialog.lower() in t.lower():
            out.append(h)
        elif win32gui.GetClassName(h) != "#32770" and "splash" not in t.lower():
          l, tp, r, b = win32gui.GetWindowRect(h)
          if r - l > 300 and b - tp > 200:
            out.append(h)
    return True

  win32gui.EnumWindows(cb, None)
  return out[0] if out else None


def grab(hwnd):
  l, t, r, b = win32gui.GetWindowRect(hwnd)
  w, h = r - l, b - t
  hdc = win32gui.GetWindowDC(hwnd)
  mdc = win32ui.CreateDCFromHandle(hdc)
  sdc = mdc.CreateCompatibleDC()
  bmp = win32ui.CreateBitmap()
  bmp.CreateCompatibleBitmap(mdc, w, h)
  sdc.SelectObject(bmp)
  if not user32.PrintWindow(hwnd, sdc.GetSafeHdc(), 2):
    user32.PrintWindow(hwnd, sdc.GetSafeHdc(), 0)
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
  return im


def menu_id(hwnd, text):
  hm = win32gui.GetMenu(hwnd)
  for i in range(win32gui.GetMenuItemCount(hm) if hm else 0):
    sub = win32gui.GetSubMenu(hm, i)
    if not sub:
      continue
    for j in range(win32gui.GetMenuItemCount(sub)):
      try:
        s = win32gui.GetMenuString(sub, j, win32con.MF_BYPOSITION).replace(
            "&", ""
        )
        if text.lower() in s.lower():
          return win32gui.GetMenuItemID(sub, j)
      except Exception:  # pylint: disable=broad-except
        pass
  return None


def fg(hwnd):
  user32.keybd_event(0x12, 0, 0, 0)
  user32.SetForegroundWindow(hwnd)
  user32.BringWindowToTop(hwnd)
  user32.keybd_event(0x12, 0, 2, 0)


try:
  p = subprocess.Popen(
      [PSP, CSD], env=clean_env(), cwd=str(pathlib.Path(CSD).parent)
  )
  status["pid"] = p.pid
  hwnd = None
  for _ in range(60):
    time.sleep(0.5)
    hwnd = wins_of(p.pid)
    if hwnd:
      break
  status["title"] = win32gui.GetWindowText(hwnd) if hwnd else None
  save()
  time.sleep(3)
  user32.ShowWindow(hwnd, 3)
  time.sleep(1)
  cid = menu_id(hwnd, "Add Trace")
  status["add_trace_cid"] = cid
  if cid:
    win32gui.PostMessage(hwnd, win32con.WM_COMMAND, cid, 0)
  else:
    fg(hwnd)
    user32.keybd_event(0x2D, 0, 0, 0)
    user32.keybd_event(0x2D, 0, 2, 0)
  dlg = None
  for _ in range(30):
    time.sleep(0.3)
    dlg = wins_of(p.pid, "Add Traces")
    if dlg:
      break
  status["dlg"] = bool(dlg)
  if dlg:
    edits = []

    def cb(ch, _):
      if "edit" in win32gui.GetClassName(ch).lower():
        edits.append(
            (win32gui.GetWindowRect(ch)[1], ch, win32gui.GetDlgCtrlID(ch))
        )
      return True

    win32gui.EnumChildWindows(dlg, cb, None)
    edits.sort()
    _, eh, ecid = edits[-1]
    buf = ctypes.create_unicode_buffer(
        os.environ.get("PSPICE_TRACES", "V(125) V(175) V(200)")
    )
    SendMessageW(eh, win32con.WM_SETTEXT, 0, ctypes.addressof(buf))
    SendMessageW(dlg, win32con.WM_COMMAND, (0x0300 << 16) | (ecid & 0xFFFF), eh)
    time.sleep(0.3)
    ok = win32gui.GetDlgItem(dlg, 1)
    SendMessageW(ok, 0x00F5, 0, 0)
    time.sleep(2)
  im = grab(hwnd)
  im.save(OUT / "pspice_probe_traces.png")
  status["probe_png"] = im.size
  save()
  oid = menu_id(hwnd, "Output File")
  status["output_file_cid"] = oid
  if oid:
    win32gui.PostMessage(hwnd, win32con.WM_COMMAND, oid, 0)
    time.sleep(3)
    im2 = grab(hwnd)
    im2.save(OUT / "pspice_output_file.png")
    status["output_file_png"] = im2.size
  status["left_open"] = True
except Exception:  # pylint: disable=broad-except
  status["err"] = traceback.format_exc()
status["DONE"] = True
save()
