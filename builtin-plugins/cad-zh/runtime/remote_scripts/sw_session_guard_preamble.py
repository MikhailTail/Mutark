"""SolidWorks session guard and ROT attachment preamble for `/exec` payloads.

Rendered by `solidworks_adapter._build_session_exec_wrapper` via
`script_loader.render_python_script(..., pass_globals=True)`.
"""

# pylint: disable=broad-exception-caught,g-import-not-at-top,import-outside-toplevel,protected-access

import ntpath as _gc_ntpath
import sys as _gc_sys
import time
from typing import Any


class _GemCadProtectedSwAppProxy:
  """Read/close guard proxy preventing scripts from closing user SW tabs."""

  def __init__(
      self,
      inner: Any,
      *,
      attached_pid: int,
      attached_title: str,
      protect_close: bool,
      protected_titles: list[str],
      protected_stems: list[str],
  ) -> None:
    object.__setattr__(self, "_inner", inner)
    object.__setattr__(self, "_attached_pid", attached_pid)
    object.__setattr__(self, "_attached_title", attached_title)
    object.__setattr__(self, "_protect_close", protect_close)
    object.__setattr__(self, "_protected_titles", protected_titles)
    object.__setattr__(self, "_protected_stems", protected_stems)
    try:
      object.__setattr__(self, "_oleobj_", inner._oleobj_)
    except Exception:
      pass

  def CloseAllDocuments(self, *args: Any, **kwargs: Any) -> bool:  # pylint: disable=invalid-name
    del args, kwargs
    return False

  def ExitApp(self, *args: Any, **kwargs: Any) -> None:  # pylint: disable=invalid-name
    del args, kwargs
    return None

  def DestroyNotify(self, *args: Any, **kwargs: Any) -> int:  # pylint: disable=invalid-name
    del args, kwargs
    return 0

  def CloseDoc(self, name: str = "", *args: Any, **kwargs: Any) -> Any:  # pylint: disable=invalid-name
    """Blocks closing protected user documents while attached."""
    nm = _gc_ntpath.basename(str(name or "")).strip().lower()
    st = _gc_ntpath.splitext(nm)[0]
    prot_titles = object.__getattribute__(self, "_protected_titles")
    prot_stems = object.__getattribute__(self, "_protected_stems")
    if prot_titles:
      if nm in prot_titles or (st and st in prot_stems):
        return None
    elif object.__getattribute__(self, "_protect_close"):
      attached_pid = object.__getattribute__(self, "_attached_pid")
      if not nm or attached_pid > 0:
        return None
      att_title = object.__getattribute__(self, "_attached_title")
      att_st = _gc_ntpath.splitext(_gc_ntpath.basename(att_title.lower()))[0]
      if st and st == att_st:
        return None
    return object.__getattribute__(self, "_inner").CloseDoc(
        name, *args, **kwargs
    )

  def __getattr__(self, name: str) -> Any:
    return getattr(object.__getattribute__(self, "_inner"), name)

  def __setattr__(self, name: str, value: Any) -> None:
    if name in (
        "_inner",
        "_oleobj_",
        "_attached_pid",
        "_attached_title",
        "_protect_close",
        "_protected_titles",
        "_protected_stems",
    ):
      object.__setattr__(self, name, value)
    else:
      setattr(object.__getattribute__(self, "_inner"), name, value)


def _gc_cv(val_or_fn: Any, *args: Any) -> Any:
  return val_or_fn(*args) if callable(val_or_fn) else val_or_fn


def main(cfg: dict[str, Any], host_globals: dict[str, Any]) -> None:
  """Applies ROT attachment and tab-close protection to the SW worker namespace."""
  sw_full_toolkit = host_globals.get("sw_full_toolkit")
  if sw_full_toolkit is not None and not hasattr(sw_full_toolkit, "time"):
    sw_full_toolkit.time = time
  nav_fn = host_globals.get("sw_navigate_viewport")
  if nav_fn is not None and isinstance(
      getattr(nav_fn, "__globals__", None), dict
  ):
    nav_fn.__globals__.setdefault("time", time)

  host_globals["STRICT_REAL_SOLVE"] = True
  host_globals["time"] = time
  rt_init = _gc_sys.modules.get("sw_com_helpers_runtime")
  if rt_init is not None:
    rt_init.STRICT_REAL_SOLVE = True
  hns_init = host_globals.get("_sw_helpers_ns")
  if isinstance(hns_init, dict):
    hns_init["STRICT_REAL_SOLVE"] = True
    hns_init.setdefault("time", time)

  attached_pid = int(cfg["attached_pid"])
  attached_title = str(cfg["attached_doc_title"] or "")
  protect_close = bool(cfg["protect_close"])
  prot_titles = [
      str(t).strip().lower()
      for t in cfg["protected_doc_titles"]
      if str(t).strip()
  ]
  prot_stems = [
      _gc_ntpath.splitext(_gc_ntpath.basename(t))[0] for t in prot_titles
  ]
  preload_helpers = bool(cfg["preload_sw_helpers"])
  inproc_flag = str(cfg.get("local_inproc_bridge_flag") or "")
  is_inproc_bridge = bool(inproc_flag and host_globals.get(inproc_flag))

  host_globals["_GEMCAD_ATTACHED_PID"] = attached_pid
  host_globals["_GEMCAD_ATTACHED_TITLE"] = attached_title
  host_globals["_GEMCAD_PROTECT_CLOSE"] = protect_close
  host_globals["_GEMCAD_PROTECTED_TITLES"] = prot_titles
  host_globals["_GEMCAD_PROTECTED_STEMS"] = prot_stems
  host_globals["_GEMCAD_PRELOAD_HELPERS"] = preload_helpers

  def _wrap_proxy(raw_app: Any) -> Any:
    if not protect_close:
      return raw_app
    return _GemCadProtectedSwAppProxy(
        raw_app,
        attached_pid=attached_pid,
        attached_title=attached_title,
        protect_close=protect_close,
        protected_titles=prot_titles,
        protected_stems=prot_stems,
    )

  if attached_pid > 0:
    import ctypes as _gc_ctypes
    import glob as _gc_glob
    import io as _gc_io
    import os as _gc_os

    _gc_time = time
    try:
      from PIL import Image as _gc_Image
    except ImportError:
      _gc_Image = None
    import pythoncom as _gc_pcom
    import win32com.client as _gc_wc
    import win32gui as _gc_wgui
    import win32process as _gc_wproc
    import win32ui as _gc_wui

    pool_pids: set[int] = set()
    if not is_inproc_bridge:
      for pf in _gc_glob.glob(r"C:\sw_pool\worker_*\sw_pid.txt"):
        try:
          with open(pf, "r", encoding="utf-8") as pfh:
            pool_pids.add(int(pfh.read().strip()))
        except Exception:
          pass

    bound = None
    existing_sw = host_globals.get("sw_app")
    if existing_sw is not None and attached_pid > 0:
      try:
        if int(_gc_cv(existing_sw.GetProcessID) or 0) == attached_pid:
          bound = existing_sw
      except Exception:
        bound = None

    ctx = _gc_pcom.CreateBindCtx(0)
    rot = _gc_pcom.GetRunningObjectTable()
    moniker_target = f"SolidWorks_PID_{attached_pid}"
    if bound is None:
      for mk in rot.EnumRunning():
        try:
          if str(mk.GetDisplayName(ctx, None)).lstrip("!") == moniker_target:
            raw = rot.GetObject(mk)
            disp = _gc_wc.Dispatch(raw.QueryInterface(_gc_pcom.IID_IDispatch))
            if int(_gc_cv(disp.GetProcessID)) == attached_pid:
              bound = disp
              break
        except Exception:
          pass

    if bound is None:
      try:
        act_disp = _gc_wc.GetActiveObject("SldWorks.Application")
        act_pid = int(_gc_cv(act_disp.GetProcessID) or 0)
        if act_pid == attached_pid or (
            act_pid > 0 and act_pid not in pool_pids and not attached_title
        ):
          bound = act_disp
          attached_pid = act_pid
          host_globals["_GEMCAD_ATTACHED_PID"] = attached_pid
      except Exception:
        pass

    if bound is None and attached_title:
      t_stem = _gc_os.path.splitext(attached_title.lower())[0]
      for allow_pool in (False, True):
        for mk in rot.EnumRunning():
          try:
            nm = str(mk.GetDisplayName(ctx, None)).lstrip("!")
            if not nm.startswith("SolidWorks_PID_"):
              continue
            cand_pid = int(nm.split("_")[-1])
            if not allow_pool and cand_pid in pool_pids:
              continue
            raw = rot.GetObject(mk)
            disp = _gc_wc.Dispatch(raw.QueryInterface(_gc_pcom.IID_IDispatch))
            doc_cur = _gc_cv(disp.GetFirstDocument)
            guard = 0
            while doc_cur is not None and guard < 40:
              guard += 1
              dt_str = str(_gc_cv(doc_cur.GetTitle) or "")
              if _gc_os.path.splitext(dt_str.lower())[0] == t_stem:
                bound = disp
                attached_pid = cand_pid
                host_globals["_GEMCAD_ATTACHED_PID"] = attached_pid
                break
              doc_cur = _gc_cv(doc_cur.GetNext)
            if bound is not None:
              break
          except Exception:
            pass
        if bound is not None:
          break

    if bound is None:
      raise RuntimeError(
          f"Attached interactive SolidWorks session (PID {attached_pid}) is no"
          " longer running in Windows ROT. Call"
          " sw_attach_or_open_project(mode='detach') or re-attach to an open"
          " SolidWorks window."
      )

    host_globals["_gc_bound"] = bound
    if (
        not is_inproc_bridge
        and _gc_os.path.isdir(r"C:\sw_pool")
        and r"C:\sw_pool" not in _gc_sys.path
    ):
      _gc_sys.path.insert(0, r"C:\sw_pool")
    try:
      import sw_client_capabilities as _gc_caps
    except Exception:
      _gc_caps = None
    if bool(host_globals.get("_GC_LOAD_SIMULATION", False)):
      try:
        sim_progid = "SldWorks.Simulation"
        if _gc_caps is not None:
          rev_info = _gc_caps.parse_sw_revision(
              str(_gc_cv(bound.RevisionNumber) or "")
          )
          sim_progid = str(
              rev_info.get("simulation_version_progid") or "SldWorks.Simulation"
          )
        if (
            _gc_cv(bound.GetAddInObject, sim_progid) is None
            and _gc_cv(bound.GetAddInObject, "SldWorks.Simulation") is None
        ):
          exe_path = str(
              _gc_cv(bound.GetExecutablePath)
              or r"C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS\SLDWORKS.exe"
          )
          sw_dir = _gc_os.path.dirname(exe_path)
          cos_dll = None
          if _gc_caps is not None:
            cos_dll = (
                _gc_caps.discover_addin_dll(
                    sim_progid, sw_dir, (r"Simulation\cosworks.dll",)
                )
                or _gc_caps.discover_addin_dll(
                    "SldWorks.Simulation",
                    sw_dir,
                    (r"Simulation\cosworks.dll",),
                )
                or _gc_caps.discover_addin_dll(
                    "simulation", sw_dir, (r"Simulation\cosworks.dll",)
                )
            )
          if not cos_dll:
            cos_dll = _gc_os.path.join(sw_dir, "Simulation", "cosworks.dll")
          if cos_dll and _gc_os.path.isfile(cos_dll):
            bound.LoadAddIn(cos_dll)
      except Exception:
        pass

    hwnd_val = 0
    try:
      fr = _gc_cv(bound.Frame)
      if fr is not None:
        hwnd_val = int(_gc_cv(fr.GetHWnd))
    except Exception:
      pass
    if not hwnd_val:
      wins: list[int] = []

      def _find_win(h: int, out: list[int]) -> bool:
        try:
          if _gc_wgui.IsWindowVisible(h):
            _, p = _gc_wproc.GetWindowThreadProcessId(h)
            if p == attached_pid and (
                "SOLIDWORKS" in (_gc_wgui.GetWindowText(h) or "").upper()
                or "Afx:" in (_gc_wgui.GetClassName(h) or "")
            ):
              out.append(int(h))
        except Exception:
          pass
        return True

      try:
        _gc_wgui.EnumWindows(_find_win, wins)
      except Exception:
        pass
      if wins:
        hwnd_val = wins[0]

    sw_app = _wrap_proxy(bound)
    host_globals["sw_app"] = sw_app
    host_globals["swApp"] = sw_app
    host_globals["SW_PID"] = attached_pid
    if hwnd_val:
      host_globals["SW_HWND"] = hwnd_val

    if preload_helpers and "save_doc" not in host_globals:
      hlp_cands = (
          [] if is_inproc_bridge else [r"C:\sw_pool\sw_com_helpers_runtime.py"]
      )
      work_dir = host_globals.get("WORK_DIR") or (
          "" if is_inproc_bridge else r"C:\sw_pool"
      )
      if work_dir:
        hlp_cands.append(
            _gc_os.path.join(work_dir, "..", "sw_com_helpers_runtime.py")
        )
      for hlp_cand in hlp_cands:
        if _gc_os.path.isfile(hlp_cand):
          hlp_ns = dict(host_globals)
          before_ids = {bk: id(bv) for bk, bv in hlp_ns.items()}
          with open(hlp_cand, "r", encoding="utf-8") as hf:
            exec(compile(hf.read(), hlp_cand, "exec"), hlp_ns)  # pylint: disable=exec-used
          for hk, hv in hlp_ns.items():
            if hk == "__builtins__":
              continue
            if hk not in before_ids or id(hv) != before_ids[hk]:
              host_globals[hk] = hv
          host_globals["_sw_helpers_ns"] = hlp_ns
          break
      sw_app = _wrap_proxy(bound)
      host_globals["sw_app"] = sw_app
      host_globals["swApp"] = sw_app
      _gc_sys._bound_worker_sw_app = sw_app  # type: ignore[attr-defined]
      _gc_sys._bound_worker_sw_pid = attached_pid  # type: ignore[attr-defined]
      host_globals["SW_PID"] = attached_pid
      if hwnd_val:
        host_globals["SW_HWND"] = hwnd_val
      try:
        bound.CommandInProgress = False
      except Exception:
        pass

    def _capture_user_pil(hwnd: int = 0, *args: Any, **kwargs: Any) -> Any:
      del args, kwargs
      if _gc_Image is None:
        raise ImportError(
            "Pillow (PIL) is required for SolidWorks viewport capture"
            " (capture_sw_window_pil); install pillow (e.g. via gemcad_setup"
            " or pip install pillow)."
        )
      th = int(hwnd or host_globals.get("SW_HWND") or 0)
      if th <= 0 or not _gc_wgui.IsWindow(th):
        return _gc_Image.new("RGB", (640, 420), (245, 247, 250))
      if _gc_ctypes.windll.user32.IsIconic(th):
        _gc_ctypes.windll.user32.ShowWindow(th, 9)
        _gc_time.sleep(0.15)
      try:
        bound.CommandInProgress = False
        ad = _gc_cv(bound.ActiveDoc)
        if ad is not None:
          ad.GraphicsRedraw2()
        _gc_pcom.PumpWaitingMessages()
        _gc_ctypes.windll.user32.RedrawWindow(
            th, None, 0, 0x0001 | 0x0080 | 0x0100
        )
        _gc_pcom.PumpWaitingMessages()
      except Exception:
        pass
      left, top, right, bottom = _gc_wgui.GetWindowRect(th)
      w, h = max(1, right - left), max(1, bottom - top)
      hdc = _gc_wgui.GetWindowDC(th)
      mfc = _gc_wui.CreateDCFromHandle(hdc)
      sdc = mfc.CreateCompatibleDC()
      bmp = _gc_wui.CreateBitmap()
      bmp.CreateCompatibleBitmap(mfc, w, h)
      sdc.SelectObject(bmp)
      _gc_ctypes.windll.user32.PrintWindow(th, sdc.GetSafeHdc(), 2)
      bi = bmp.GetInfo()
      bs = bmp.GetBitmapBits(True)
      im = _gc_Image.frombuffer(
          "RGB", (bi["bmWidth"], bi["bmHeight"]), bs, "raw", "BGRX", 0, 1
      )
      _gc_wgui.DeleteObject(bmp.GetHandle())
      sdc.DeleteDC()
      mfc.DeleteDC()
      _gc_wgui.ReleaseDC(th, hdc)
      return im

    def _capture_user_png_bytes(
        hwnd: int = 0, *args: Any, **kwargs: Any
    ) -> bytes:
      del args, kwargs
      im = _capture_user_pil(hwnd)
      buf = _gc_io.BytesIO()
      im.save(buf, format="PNG")
      return buf.getvalue()

    host_globals["capture_window_png_bytes"] = _capture_user_png_bytes
    host_globals["capture_sw_window_pil"] = _capture_user_pil

    sw_ftk_now = host_globals.get("sw_full_toolkit")
    if sw_ftk_now is not None:
      sw_ftk_now._get_sw_app = lambda app=None, _s=sw_app: (
          app if app is not None else _s
      )
    rt_now = _gc_sys.modules.get("sw_com_helpers_runtime")
    if rt_now is not None:
      if not hasattr(rt_now, "_gemcad_orig_worker_sw_app"):
        rt_now._gemcad_orig_worker_sw_app = getattr(rt_now, "sw_app", None)
        rt_now._gemcad_orig_worker_pid = getattr(rt_now, "SW_PID", 0)
        rt_now._gemcad_orig_worker_hwnd = getattr(rt_now, "SW_HWND", 0)
      rt_now.sw_app = sw_app
      rt_now.swApp = sw_app
      rt_now.SW_PID = attached_pid
      rt_now.capture_window_png_bytes = _capture_user_png_bytes
      rt_now.capture_sw_window_pil = _capture_user_pil
      if hwnd_val:
        rt_now.SW_HWND = hwnd_val
    hns = host_globals.get("_sw_helpers_ns")
    if isinstance(hns, dict):
      hns["sw_app"] = sw_app
      hns["swApp"] = sw_app
      hns["SW_PID"] = attached_pid
      hns["capture_window_png_bytes"] = _capture_user_png_bytes
      hns["capture_sw_window_pil"] = _capture_user_pil
      if hwnd_val:
        hns["SW_HWND"] = hwnd_val
    if attached_title:
      try:
        cur_doc = _gc_cv(bound.ActiveDoc)
        cur_t = str(_gc_cv(cur_doc.GetTitle) if cur_doc is not None else "")
        if cur_t.lower() != attached_title.lower():
          err_v = _gc_wc.VARIANT(_gc_pcom.VT_BYREF | _gc_pcom.VT_I4, 0)
          bound.ActivateDoc3(attached_title, False, 0, err_v)
      except Exception:
        pass
  elif protect_close:
    rt_now = _gc_sys.modules.get("sw_com_helpers_runtime")
    if rt_now is not None and hasattr(rt_now, "_gemcad_orig_worker_sw_app"):
      if rt_now._gemcad_orig_worker_sw_app is not None:
        rt_now.sw_app = rt_now._gemcad_orig_worker_sw_app
        rt_now.swApp = rt_now._gemcad_orig_worker_sw_app
      if rt_now._gemcad_orig_worker_pid:
        rt_now.SW_PID = rt_now._gemcad_orig_worker_pid
      if rt_now._gemcad_orig_worker_hwnd:
        rt_now.SW_HWND = rt_now._gemcad_orig_worker_hwnd
    sw_app = _wrap_proxy(host_globals.get("sw_app"))
    host_globals["sw_app"] = sw_app
    host_globals["swApp"] = sw_app
    hns = host_globals.get("_sw_helpers_ns")
    if isinstance(hns, dict):
      hns["sw_app"] = sw_app
      hns["swApp"] = sw_app
    sw_ftk_now = host_globals.get("sw_full_toolkit")
    if sw_ftk_now is not None:
      sw_ftk_now._get_sw_app = lambda app=None, _s=sw_app: (
          app if app is not None else _s
      )
