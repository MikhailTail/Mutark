"""SolidWorks non-destructive ROT + Win32 modal-dialog bind check script."""

# pylint: disable=broad-exception-caught,g-import-not-at-top,import-outside-toplevel

from __future__ import annotations

import ctypes
import threading
from typing import Any


def _cv(v: Any) -> Any:
  return v() if callable(v) else v


def main(cfg: dict[str, Any], host_globals: dict[str, Any]) -> None:
  """Checks whether a target SolidWorks PID accepts COM Automation calls."""
  import pythoncom
  import win32com.client
  import win32process

  target_pid = int(cfg["target_pid"])
  state: dict[str, Any] = {
      "bound_ok": False,
      "bind_err": "",
      "active_t": "",
      "open_titles": [],
      "blocking_dialogs": [],
      "ui_responsive": None,
      "pre_check_aborted": False,
  }

  try:
    from ctypes import wintypes

    u32 = ctypes.windll.user32
    main_hw = 0
    pre_dlgs: list[dict[str, Any]] = []
    wcb_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _sw_pre_cb(hw: int, lparam: int) -> bool:
      nonlocal main_hw
      del lparam
      if not u32.IsWindowVisible(hw):
        return True
      pv = wintypes.DWORD(0)
      u32.GetWindowThreadProcessId(hw, ctypes.byref(pv))
      if int(pv.value) != target_pid:
        return True
      cbuf = ctypes.create_unicode_buffer(128)
      u32.GetClassNameW(hw, cbuf, 128)
      cls_name = cbuf.value.strip()
      tlen = u32.GetWindowTextLengthW(hw)
      txt = ""
      if tlen > 0:
        tbuf = ctypes.create_unicode_buffer(tlen + 1)
        u32.GetWindowTextW(hw, tbuf, tlen + 1)
        txt = tbuf.value.strip()
      owner = u32.GetWindow(hw, 4)
      if cls_name == "#32770" or (owner and txt):
        pre_dlgs.append({
            "hwnd": int(hw),
            "pid": target_pid,
            "class_name": cls_name,
            "title": txt,
        })
      elif not main_hw or "solidworks" in txt.lower():
        main_hw = int(hw)
      return True

    u32.EnumWindows(wcb_type(_sw_pre_cb), 0)
    state["blocking_dialogs"] = pre_dlgs
    if main_hw > 0:
      hung = False
      try:
        hung = bool(u32.IsHungAppWindow(wintypes.HWND(main_hw)))
      except Exception:
        hung = False
      if hung:
        state["ui_responsive"] = False
      else:
        res_p = ctypes.c_size_t(0)
        ok_p = u32.SendMessageTimeoutW(
            wintypes.HWND(main_hw),
            0x0000,
            0,
            0,
            0x0002,
            250,
            ctypes.byref(res_p),
        )
        state["ui_responsive"] = bool(ok_p)
  except Exception:
    pass

  def _run_bind_check() -> None:
    pythoncom.CoInitialize()
    try:
      ctx = pythoncom.CreateBindCtx(0)
      rot = pythoncom.GetRunningObjectTable()
      app_obj = None
      for mk in rot.EnumRunning():
        try:
          nm = str(mk.GetDisplayName(ctx, None)).lstrip("!")
          if nm == f"SolidWorks_PID_{target_pid}":
            app_obj = win32com.client.Dispatch(
                rot.GetObject(mk).QueryInterface(pythoncom.IID_IDispatch)
            )
            break
        except Exception:
          pass
      if app_obj is None:
        cand_app = win32com.client.GetActiveObject("SldWorks.Application")
        cand_pid = 0
        try:
          cand_pid = int(_cv(cand_app.GetProcessID) or 0)
        except Exception:
          try:
            fr = _cv(cand_app.Frame)
            hwnd = int(_cv(fr.GetHWnd) or 0) if fr is not None else 0
            if hwnd > 0:
              _, cand_pid = win32process.GetWindowThreadProcessId(hwnd)
          except Exception:
            cand_pid = 0
        if cand_pid in (0, target_pid):
          app_obj = cand_app
      if app_obj is not None:
        ad = _cv(app_obj.ActiveDoc)
        state["active_t"] = (
            str(_cv(ad.GetTitle) or "") if ad is not None else ""
        )
        cur_d = _cv(app_obj.GetFirstDocument)
        guard = 0
        while cur_d is not None and guard < 60:
          guard += 1
          t_s = str(_cv(cur_d.GetTitle) or "")
          if t_s:
            state["open_titles"].append(t_s)
          cur_d = _cv(cur_d.GetNext)
        state["bound_ok"] = True
    except Exception as exc:
      state["bind_err"] = str(exc)
    finally:
      try:
        pythoncom.CoUninitialize()
      except Exception:
        pass

  if state["blocking_dialogs"]:
    state["pre_check_aborted"] = True
    state["bind_err"] = "Pre-check detected blocking SOLIDWORKS modal dialog(s)"
  elif state["ui_responsive"] is not None and not state["ui_responsive"]:
    state["pre_check_aborted"] = True
    state["bind_err"] = (
        "SOLIDWORKS UI thread did not respond to 250ms Win32 WM_NULL ping"
    )
  else:
    bt = threading.Thread(target=_run_bind_check, daemon=True)
    bt.start()
    bt.join(timeout=4.5)
    if bt.is_alive() and not state["bound_ok"]:
      state["bind_err"] = (
          "COM Automation call timed out after 4.5s (modal dialog or busy UI)"
      )

  host_globals["result"] = {
      "bound_ok": state["bound_ok"],
      "active_doc_title": state["active_t"],
      "open_titles": state["open_titles"],
      "bind_error": state["bind_err"],
      "blocking_dialogs": state["blocking_dialogs"],
      "ui_responsive": state["ui_responsive"],
      "pre_check_aborted": state["pre_check_aborted"],
  }
