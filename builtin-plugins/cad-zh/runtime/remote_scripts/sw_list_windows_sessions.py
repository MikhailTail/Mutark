"""SolidWorks desktop session, open-tab, vault, and on-screen context probe."""

# pylint: disable=broad-exception-caught,g-import-not-at-top,import-outside-toplevel,invalid-name

from __future__ import annotations

import base64
import glob
import os
import re
import stat
import subprocess
import sys
import threading
import time
from typing import Any

_SKIP_ON_SCREEN_FEATURES = frozenset({
    "ProfileFeature",
    "OriginProfileFeature",
    "RefPlane",
    "RefAxis",
    "CoordSys",
    "MaterialFolder",
    "SensorFolder",
    "CommentsFolder",
    "FavoriteFolder",
    "HistoryFolder",
    "SelectionSetFolder",
    "DesignBinder",
    "DetailCabinet",
    "LiveSectionFolder",
    "SolidBodyFolder",
    "SurfaceBodyFolder",
    "AmbientLight",
    "DirectionLight",
    "MateGroup",
})


def _cv(v: Any) -> Any:
  return v() if callable(v) else v


def _is_scratch_doc_path(p: Any) -> bool:
  raw = str(p or "").strip()
  if not raw:
    return True
  norm = os.path.normcase(os.path.normpath(raw))
  temp_dir = os.path.normcase(
      os.path.normpath(os.environ.get("TEMP", r"C:\sw_pool\tmp"))
  )
  return any(
      norm.startswith(pfx)
      for pfx in (
          os.path.normcase(r"C:\sw_pool\worker_"),
          os.path.normcase(r"C:\sw_pool\gemcad_sandboxes"),
          os.path.normcase(r"C:\sw_pool\gemcad_uploads"),
          os.path.normcase(r"C:\sw_pool\tmp"),
          temp_dir,
      )
  )


def main(cfg: dict[str, Any], host_globals: dict[str, Any]) -> None:
  """Discovers live SolidWorks desktop sessions, open tabs, vaults, and files."""
  import pythoncom
  import win32com.client
  import win32gui
  import win32process

  include_on_screen_context = bool(cfg["include_on_screen_context"])
  scan_dir = str(cfg["scan_directory"] or "").strip()
  pdm_vault_doc = str(
      cfg.get("pdm_vault_doc")
      or "SOLIDWORKS PDM Vault (Read-Only when Checked In)"
  )
  swpdm_root_doc = str(
      cfg.get("swpdm_root_doc") or "SOLIDWORKS PDM (Read-Only when Checked In)"
  )
  inproc_flag = str(cfg.get("local_inproc_bridge_flag") or "")
  is_inproc_bridge = bool(inproc_flag and host_globals.get(inproc_flag))

  pool_pids: dict[int, int] = {}
  if not is_inproc_bridge:
    for pfile in glob.glob(r"C:\sw_pool\worker_*\sw_pid.txt"):
      try:
        wslot = int(os.path.basename(os.path.dirname(pfile)).split("_")[-1])
        with open(pfile, "r", encoding="utf-8") as pfh:
          wpid = int(pfh.read().strip())
        if wpid > 0:
          pool_pids[wpid] = wslot
      except Exception:
        pass

  def _collect_sw_session_entry(app_i: Any, pid: int) -> dict[str, Any]:
    active_doc = _cv(app_i.ActiveDoc)
    active_title = (
        str(_cv(active_doc.GetTitle)) if active_doc is not None else ""
    )
    open_docs: list[dict[str, Any]] = []
    seen_titles: set[str] = set()
    cur_d = _cv(app_i.GetFirstDocument)
    guard = 0
    while cur_d is not None and guard < 60:
      guard += 1
      t_str = str(_cv(cur_d.GetTitle) or "")
      p_str = str(_cv(cur_d.GetPathName) or "")
      dt_num = int(_cv(cur_d.GetType) or 0)
      dt_label = {1: "part", 2: "assembly", 3: "drawing"}.get(dt_num, "other")
      ro_open = False
      try:
        ro_open = bool(_cv(cur_d.IsOpenedReadOnly))
      except Exception:
        pass
      dirty = False
      try:
        dirty = bool(_cv(cur_d.GetSaveFlag))
      except Exception:
        pass
      disk_ro = False
      if p_str and os.path.exists(p_str):
        disk_ro = not bool(os.stat(p_str).st_mode & stat.S_IWRITE)
      seen_titles.add(t_str.lower())
      open_docs.append({
          "title": t_str,
          "path": p_str,
          "doc_type": dt_label,
          "is_active_tab": t_str == active_title and bool(t_str),
          "is_opened_read_only": ro_open,
          "has_unsaved_changes": dirty,
          "file_read_only_on_disk": disk_ro,
      })
      try:
        cur_d = _cv(cur_d.GetNext)
      except Exception:
        break
    if (
        active_doc is not None
        and active_title
        and active_title.lower() not in seen_titles
    ):
      try:
        ap_str = str(_cv(active_doc.GetPathName) or "")
        adt_num = int(_cv(active_doc.GetType) or 0)
        adt_lbl = {1: "part", 2: "assembly", 3: "drawing"}.get(adt_num, "other")
        adisk_ro = (
            (not bool(os.stat(ap_str).st_mode & stat.S_IWRITE))
            if (ap_str and os.path.exists(ap_str))
            else False
        )
        open_docs.insert(
            0,
            {
                "title": active_title,
                "path": ap_str,
                "doc_type": adt_lbl,
                "is_active_tab": True,
                "is_opened_read_only": False,
                "has_unsaved_changes": False,
                "file_read_only_on_disk": adisk_ro,
            },
        )
      except Exception:
        pass
    return {
        "sw_pid": pid,
        "role": (
            "gemcad_background_worker"
            if pid in pool_pids
            else "user_interactive"
        ),
        "rot_registered": True,
        "worker_slot": pool_pids.get(pid),
        "active_doc_title": active_title,
        "open_doc_count": len(open_docs),
        "open_documents": open_docs,
    }

  user_sessions: list[dict[str, Any]] = []
  worker_sessions_by_pid: dict[int, dict[str, Any]] = {}
  seen_pids: set[int] = set()
  live_sw_ref = host_globals.get("sw_app")
  live_pid_hint = int(host_globals.get("SW_PID") or 0)

  for wpid, wslot in sorted(pool_pids.items(), key=lambda kv: kv[1]):
    seen_pids.add(wpid)
    worker_sessions_by_pid[wpid] = {
        "sw_pid": wpid,
        "role": "gemcad_background_worker",
        "rot_registered": False,
        "worker_slot": wslot,
        "active_doc_title": "",
        "open_doc_count": 0,
        "open_documents": [],
    }

  user_home = os.path.expanduser("~")
  candidate_search_dirs = [
      os.path.join(user_home, "Desktop", "GemCAD_Playground"),
      os.path.join(user_home, "Desktop"),
      os.path.join(user_home, "Documents"),
      os.path.join(user_home, "Downloads"),
  ]
  real_sw_pids: set[int] = set()
  tasklist_ok = False
  try:
    tl = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq SLDWORKS.exe", "/FO", "CSV", "/NH"],
        capture_output=True,
        text=True,
        timeout=4,
        check=False,
    )
    tasklist_ok = tl.returncode == 0
    for row in (tl.stdout or "").splitlines():
      row = row.strip()
      if not row or "sldworks.exe" not in row.lower():
        continue
      cols = [c.strip('"') for c in row.split('","')]
      if len(cols) >= 2 and cols[1].isdigit():
        real_sw_pids.add(int(cols[1]))
  except Exception:
    tasklist_ok = False

  fg_hwnd = 0
  try:
    fg_hwnd = int(win32gui.GetForegroundWindow() or 0)
  except Exception:
    fg_hwnd = 0

  win_meta_by_pid: dict[int, dict[str, Any]] = {}
  z_counter = [0]

  def _enum_sw_win_cb(hwnd: int, extra: Any) -> bool:
    del extra
    try:
      if not win32gui.IsWindowVisible(hwnd):
        return True
      _, wpid_raw = win32process.GetWindowThreadProcessId(hwnd)
      wpid_i = int(wpid_raw or 0)
      if wpid_i <= 0:
        return True
      wcls = str(win32gui.GetClassName(hwnd) or "")
      wtitle = str(win32gui.GetWindowText(hwnd) or "").strip()
      if real_sw_pids:
        if (
            wpid_i not in real_sw_pids
            or not wcls.startswith("Afx:")
            or not wtitle
        ):
          return True
      else:
        if "SOLIDWORKS" not in wtitle.upper() or not wcls.startswith("Afx:"):
          return True
      z_idx = z_counter[0]
      z_counter[0] += 1
      prev = win_meta_by_pid.get(wpid_i)
      if prev is None or len(wtitle) > len(prev["window_title"]):
        win_meta_by_pid[wpid_i] = {
            "window_title": wtitle,
            "hwnd": int(hwnd),
            "is_foreground_window": bool(fg_hwnd and int(hwnd) == fg_hwnd),
            "z_order_rank": prev["z_order_rank"] if prev is not None else z_idx,
        }
    except Exception:
      pass
    return True

  try:
    win32gui.EnumWindows(_enum_sw_win_cb, None)
  except Exception:
    pass

  rot_user_out: dict[int, dict[str, Any]] = {}
  rot_worker_out: dict[int, dict[str, Any]] = {}
  rot_seen_out: set[int] = set()
  rot_lock = threading.Lock()
  rot_timed_out = False

  def _record_rot_session(pid: int, entry: dict[str, Any]) -> None:
    if pid <= 0:
      return
    with rot_lock:
      if pid in rot_seen_out:
        return
      rot_seen_out.add(pid)
      if pid in pool_pids:
        rot_worker_out[pid] = entry
      else:
        rot_user_out[pid] = entry

  has_any_sw_hint = bool(
      real_sw_pids
      or win_meta_by_pid
      or live_sw_ref is not None
      or pool_pids
      or not tasklist_ok
  )

  if has_any_sw_hint:
    cand_rot_pids: list[int] = []

    def _enum_rot_pids_bounded() -> None:
      pythoncom.CoInitialize()
      try:
        ctx0 = pythoncom.CreateBindCtx(0)
        rot0 = pythoncom.GetRunningObjectTable()
        for mk0 in rot0.EnumRunning():
          try:
            nm0 = str(mk0.GetDisplayName(ctx0, None)).lstrip("!")
            if nm0.startswith("SolidWorks_PID_"):
              p0 = int(nm0.split("_")[-1])
              with rot_lock:
                if p0 not in cand_rot_pids:
                  cand_rot_pids.append(p0)
          except Exception:
            pass
      except Exception:
        pass
      finally:
        try:
          pythoncom.CoUninitialize()
        except Exception:
          pass

    rot_enum_t = threading.Thread(target=_enum_rot_pids_bounded, daemon=True)
    rot_enum_t.start()
    rot_enum_t.join(timeout=1.5)
    if rot_enum_t.is_alive():
      rot_timed_out = True

    def _probe_single_rot_pid(target_pid: int) -> None:
      pythoncom.CoInitialize()
      try:
        ctx = pythoncom.CreateBindCtx(0)
        rot = pythoncom.GetRunningObjectTable()
        if target_pid > 0:
          target_nm = f"SolidWorks_PID_{target_pid}"
          for mk in rot.EnumRunning():
            try:
              if str(mk.GetDisplayName(ctx, None)).lstrip("!") != target_nm:
                continue
              raw = rot.GetObject(mk)
              app_i = win32com.client.Dispatch(
                  raw.QueryInterface(pythoncom.IID_IDispatch)
              )
              entry = _collect_sw_session_entry(app_i, target_pid)
              _record_rot_session(target_pid, entry)
              return
            except Exception:
              pass
        else:
          act_sw = win32com.client.GetActiveObject("SldWorks.Application")
          act_pid = 0
          try:
            act_pid = int(_cv(act_sw.GetProcessID) or 0)
          except Exception:
            try:
              fr = _cv(act_sw.Frame)
              hwnd_v = int(_cv(fr.GetHWnd) or 0) if fr is not None else 0
              if hwnd_v > 0:
                _, act_pid = win32process.GetWindowThreadProcessId(hwnd_v)
            except Exception:
              act_pid = 0
          if act_pid > 0:
            entry2 = _collect_sw_session_entry(act_sw, act_pid)
            _record_rot_session(act_pid, entry2)
      except Exception:
        pass
      finally:
        try:
          pythoncom.CoUninitialize()
        except Exception:
          pass

    if not rot_timed_out:
      with rot_lock:
        rot_targets = list(cand_rot_pids) + [0]
      probe_threads = [
          threading.Thread(
              target=_probe_single_rot_pid, args=(tp,), daemon=True
          )
          for tp in rot_targets
      ]
      for pt in probe_threads:
        pt.start()
      deadline = time.monotonic() + 3.5
      for pt in probe_threads:
        rem = max(0.01, deadline - time.monotonic())
        pt.join(timeout=rem)
      if any(pt.is_alive() for pt in probe_threads):
        rot_timed_out = True

    with rot_lock:
      live_pid_already_seen = (
          live_pid_hint > 0 and live_pid_hint in rot_seen_out
      )
    if (
        live_sw_ref is not None
        and not rot_timed_out
        and not live_pid_already_seen
    ):
      live_probe_stream = None
      try:
        live_probe_stream = pythoncom.CoMarshalInterThreadInterfaceInStream(
            pythoncom.IID_IDispatch, live_sw_ref
        )
      except Exception:
        live_probe_stream = None
      if live_probe_stream is not None:

        def _probe_live_sw_bounded() -> None:
          pythoncom.CoInitialize()
          try:
            lapp = win32com.client.Dispatch(
                pythoncom.CoGetInterfaceAndReleaseStream(
                    live_probe_stream, pythoncom.IID_IDispatch
                )
            )
            lpid = int(_cv(lapp.GetProcessID) or live_pid_hint or 0)
            with rot_lock:
              already_seen = lpid in rot_seen_out
            if lpid > 0 and not already_seen:
              lentry = _collect_sw_session_entry(lapp, lpid)
              _record_rot_session(lpid, lentry)
          except Exception:
            pass
          finally:
            try:
              pythoncom.CoUninitialize()
            except Exception:
              pass

        live_pt = threading.Thread(target=_probe_live_sw_bounded, daemon=True)
        live_pt.start()
        live_dl = time.monotonic() + 2.0
        while live_pt.is_alive() and time.monotonic() < live_dl:
          try:
            pythoncom.PumpWaitingMessages()
          except Exception:
            pass
          live_pt.join(timeout=0.02)
        if live_pt.is_alive():
          rot_timed_out = True

  with rot_lock:
    rot_seen_snapshot = set(rot_seen_out)
    rot_worker_snapshot = dict(rot_worker_out)
    rot_user_snapshot = list(rot_user_out.values())
  seen_pids.update(rot_seen_snapshot)
  worker_sessions_by_pid.update(rot_worker_snapshot)
  user_sessions.extend(rot_user_snapshot)

  for s_obj in list(user_sessions) + list(worker_sessions_by_pid.values()):
    wm = win_meta_by_pid.get(int(s_obj.get("sw_pid") or 0))
    if wm is not None:
      s_obj.setdefault("window_title", wm["window_title"])
      s_obj["hwnd"] = wm["hwnd"]
      s_obj["is_foreground_window"] = wm["is_foreground_window"]
      s_obj["z_order_rank"] = wm["z_order_rank"]

  for u_pid, wm in sorted(
      win_meta_by_pid.items(), key=lambda kv: kv[1]["z_order_rank"]
  ):
    if u_pid in rot_seen_snapshot:
      continue
    w_title = wm["window_title"]
    m_br = re.search(r"\[([^\]]+)\]", w_title)
    if m_br:
      parsed_title = m_br.group(1).replace("*", "").strip()
    elif "SOLIDWORKS" not in w_title.upper():
      parsed_title = w_title.replace("*", "").strip()
    else:
      parsed_title = ""
    if u_pid in pool_pids and not parsed_title:
      continue
    open_docs_fb: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    for sdir in candidate_search_dirs:
      if not os.path.isdir(sdir):
        continue
      for fn in sorted(os.listdir(sdir)):
        if not fn.startswith("~$"):
          continue
        real_fn = fn[2:]
        real_fp = os.path.join(sdir, real_fn)
        if os.path.isfile(real_fp) and real_fp not in seen_paths:
          seen_paths.add(real_fp)
          stem = os.path.splitext(real_fn)[0]
          ext_l = os.path.splitext(real_fn)[1].lower()
          if ext_l == ".sldasm":
            dt_lbl = "assembly"
          elif ext_l == ".slddrw":
            dt_lbl = "drawing"
          else:
            dt_lbl = "part"
          disk_ro = not bool(os.stat(real_fp).st_mode & stat.S_IWRITE)
          if parsed_title:
            is_act_tab = (
                stem.lower() == os.path.splitext(parsed_title.lower())[0]
            )
          else:
            is_act_tab = not open_docs_fb
          open_docs_fb.append({
              "title": stem,
              "path": real_fp,
              "doc_type": dt_lbl,
              "is_active_tab": is_act_tab,
              "is_opened_read_only": disk_ro,
              "has_unsaved_changes": False,
              "file_read_only_on_disk": disk_ro,
          })
    if parsed_title and not any(
        os.path.splitext(d["title"].lower())[0]
        == os.path.splitext(parsed_title.lower())[0]
        for d in open_docs_fb
    ):
      matched_fp = ""
      t_stem = os.path.splitext(parsed_title)[0]
      for sdir in candidate_search_dirs:
        if not os.path.isdir(sdir):
          continue
        for ext_c in (".SLDPRT", ".sldprt", ".SLDASM", ".sldasm"):
          cand_p = os.path.join(sdir, t_stem + ext_c)
          if os.path.isfile(cand_p):
            matched_fp = cand_p
            break
        if matched_fp:
          break
      if u_pid in pool_pids and not matched_fp and not open_docs_fb:
        continue
      matched_ro = (
          (not bool(os.stat(matched_fp).st_mode & stat.S_IWRITE))
          if (matched_fp and os.path.exists(matched_fp))
          else False
      )
      open_docs_fb.append({
          "title": t_stem,
          "path": matched_fp,
          "doc_type": (
              "assembly" if matched_fp.lower().endswith(".sldasm") else "part"
          ),
          "is_active_tab": True,
          "is_opened_read_only": False,
          "has_unsaved_changes": "*" in w_title,
          "file_read_only_on_disk": matched_ro,
      })
    if u_pid in pool_pids and not open_docs_fb:
      continue
    user_sessions.append({
        "sw_pid": u_pid,
        "role": "user_interactive",
        "rot_registered": False,
        "com_probe_timed_out": rot_timed_out,
        "window_title": w_title,
        "hwnd": wm["hwnd"],
        "is_foreground_window": wm["is_foreground_window"],
        "z_order_rank": wm["z_order_rank"],
        "worker_slot": pool_pids.get(u_pid),
        "hosted_in_worker_slot": pool_pids.get(u_pid),
        "active_doc_title": (
            parsed_title or (open_docs_fb[0]["title"] if open_docs_fb else "")
        ),
        "open_doc_count": len(open_docs_fb),
        "open_documents": open_docs_fb,
    })

  existing_user_pids = {int(s.get("sw_pid") or 0) for s in user_sessions}
  worker_sessions: list[dict[str, Any]] = []
  for wpid, _ in sorted(pool_pids.items(), key=lambda kv: kv[1]):
    ws_entry = worker_sessions_by_pid[wpid]
    has_ext_user_doc = any(
        str(d.get("path") or "").strip()
        and not _is_scratch_doc_path(d.get("path"))
        for d in ws_entry.get("open_documents") or []
    )
    ws_entry["hosting_user_document"] = has_ext_user_doc
    worker_sessions.append(ws_entry)
    if has_ext_user_doc and wpid not in existing_user_pids:
      promoted = dict(ws_entry)
      promoted["role"] = "user_interactive"
      promoted["hosted_in_worker_slot"] = ws_entry.get("worker_slot")
      promoted["hosting_user_document"] = True
      user_sessions.append(promoted)
      existing_user_pids.add(wpid)

  user_sessions.sort(
      key=lambda s: (
          0 if int(s.get("open_doc_count") or 0) > 0 else 1,
          0 if bool(s.get("is_foreground_window")) else 1,
          int(s.get("z_order_rank", 999)),
      )
  )

  on_screen_context = None
  on_screen_viewport_png_b64 = ""
  on_screen_context_skipped_reason = ""
  if include_on_screen_context and user_sessions:
    prim = user_sessions[0]
    if int(prim.get("open_doc_count") or 0) > 0:
      p_pid = int(prim.get("sw_pid") or 0)
      p_hwnd = int(prim.get("hwnd") or 0)
      doc_ctx_box: dict[str, Any] = {
          "doc_ctx": None,
          "hwnd": p_hwnd,
          "timed_out": False,
      }

      if rot_timed_out or bool(prim.get("com_probe_timed_out")):
        doc_ctx_box["timed_out"] = True
        on_screen_context_skipped_reason = "com_busy"
      else:
        live_sw_stream = None
        if (
            live_sw_ref is not None
            and live_pid_hint > 0
            and live_pid_hint == p_pid
        ):
          try:
            live_sw_stream = pythoncom.CoMarshalInterThreadInterfaceInStream(
                pythoncom.IID_IDispatch, live_sw_ref
            )
          except Exception:
            live_sw_stream = None

        def _collect_on_screen_com_bounded() -> None:
          pythoncom.CoInitialize()
          try:
            os_deadline = time.monotonic() + 7.5
            app_os = None
            if live_sw_stream is not None:
              try:
                app_os = win32com.client.Dispatch(
                    pythoncom.CoGetInterfaceAndReleaseStream(
                        live_sw_stream, pythoncom.IID_IDispatch
                    )
                )
              except Exception:
                app_os = None
            if (
                app_os is None
                and (
                    prim.get("rot_registered") is None
                    or bool(prim.get("rot_registered"))
                )
                and p_pid > 0
            ):
              try:
                ctx_m = pythoncom.CreateBindCtx(0)
                rot_m = pythoncom.GetRunningObjectTable()
                for mkm in rot_m.EnumRunning():
                  try:
                    if (
                        str(mkm.GetDisplayName(ctx_m, None)).lstrip("!")
                        == f"SolidWorks_PID_{p_pid}"
                    ):
                      app_os = win32com.client.Dispatch(
                          rot_m.GetObject(mkm).QueryInterface(
                              pythoncom.IID_IDispatch
                          )
                      )
                      break
                  except Exception:
                    pass
              except Exception:
                app_os = None
            ftk = None
            if (
                not is_inproc_bridge
                and os.path.isdir(r"C:\sw_pool")
                and r"C:\sw_pool" not in sys.path
            ):
              sys.path.insert(0, r"C:\sw_pool")
            try:
              import sw_full_toolkit as ftk
            except Exception:
              ftk = None
            if app_os is None:
              return
            adoc = _cv(app_os.ActiveDoc)
            if adoc is None:
              adoc = _cv(app_os.GetFirstDocument)
            if adoc is None:
              return
            dt_i = int(_cv(adoc.GetType) or 1)
            mat_s = ""
            try:
              mat_s = str(_cv(adoc.MaterialIdName) or "")
            except Exception:
              mat_s = ""
            doc_ctx_local: dict[str, Any] = {
                "title": str(_cv(adoc.GetTitle) or ""),
                "path": str(_cv(adoc.GetPathName) or ""),
                "doc_type": (
                    {1: "part", 2: "assembly", 3: "drawing"}.get(dt_i, "part")
                ),
                "material": mat_s,
                "is_opened_read_only": (
                    bool(_cv(adoc.IsOpenedReadOnly))
                    if hasattr(adoc, "IsOpenedReadOnly")
                    else False
                ),
                "has_unsaved_changes": (
                    bool(_cv(adoc.GetSaveFlag))
                    if hasattr(adoc, "GetSaveFlag")
                    else False
                ),
                "bounding_box_mm": None,
                "mass_and_inertia": None,
                "feature_tree": [],
                "parameters": None,
            }
            doc_ctx_box["doc_ctx"] = doc_ctx_local
            if doc_ctx_box["hwnd"] <= 0:
              try:
                fr_o = _cv(app_os.Frame)
                if fr_o is not None:
                  doc_ctx_box["hwnd"] = int(_cv(fr_o.GetHWnd) or 0)
              except Exception:
                pass
            if ftk is not None and dt_i in (1, 2):
              if time.monotonic() < os_deadline:
                try:
                  doc_ctx_local["bounding_box_mm"] = (
                      ftk.sw_get_exact_bounding_box(adoc)
                  )
                except Exception:
                  pass
              if time.monotonic() < os_deadline:
                try:
                  doc_ctx_local["mass_and_inertia"] = (
                      ftk.sw_inspect_mass_and_inertia(adoc)
                  )
                except Exception:
                  pass
              if time.monotonic() < os_deadline:
                try:
                  doc_ctx_local["parameters"] = ftk.sw_get_parameters(adoc)
                except Exception:
                  pass
            if time.monotonic() < os_deadline:
              ftree: list[dict[str, Any]] = []
              try:
                cf = _cv(adoc.FirstFeature)
                fg = 0
                while (
                    cf is not None
                    and fg < 400
                    and len(ftree) < 80
                    and time.monotonic() < os_deadline
                ):
                  fg += 1
                  try:
                    fty = str(_cv(cf.GetTypeName2) or "")
                    fnm = str(getattr(cf, "Name", "") or "")
                    if fty and fty not in _SKIP_ON_SCREEN_FEATURES:
                      sup_c = getattr(cf, "IsSuppressed", None)
                      ftree.append({
                          "name": fnm,
                          "type": fty,
                          "suppressed": bool(
                              sup_c() if callable(sup_c) else False
                          ),
                      })
                  except Exception:
                    pass
                  cf = _cv(cf.GetNextFeature)
              except Exception:
                pass
              doc_ctx_local["feature_tree"] = ftree
          except Exception:
            pass
          finally:
            try:
              pythoncom.CoUninitialize()
            except Exception:
              pass

        _os_com_thread = threading.Thread(
            target=_collect_on_screen_com_bounded, daemon=True
        )
        _os_com_thread.start()
        os_join_deadline = time.monotonic() + 8.5
        while _os_com_thread.is_alive() and time.monotonic() < os_join_deadline:
          try:
            pythoncom.PumpWaitingMessages()
          except Exception:
            pass
          _os_com_thread.join(timeout=0.02)
        if _os_com_thread.is_alive():
          doc_ctx_box["timed_out"] = True
          on_screen_context_skipped_reason = "com_busy"

      doc_ctx = doc_ctx_box["doc_ctx"]
      p_hwnd = int(doc_ctx_box["hwnd"] or 0)
      if p_hwnd > 0:
        png_box = {"b64": ""}

        def _capture_on_screen_png_bounded() -> None:
          try:
            import ctypes as os_ct
            from ctypes import wintypes as os_wt
            import io as os_io
            from PIL import Image as os_Image

            class _OsRect(os_ct.Structure):
              _fields_ = [
                  ("left", os_ct.c_long),
                  ("top", os_ct.c_long),
                  ("right", os_ct.c_long),
                  ("bottom", os_ct.c_long),
              ]

            class _OsBmih(os_ct.Structure):
              _fields_ = [
                  ("biSize", os_wt.DWORD),
                  ("biWidth", os_ct.c_long),
                  ("biHeight", os_ct.c_long),
                  ("biPlanes", os_wt.WORD),
                  ("biBitCount", os_wt.WORD),
                  ("biCompression", os_wt.DWORD),
                  ("biSizeImage", os_wt.DWORD),
                  ("biXPelsPerMeter", os_ct.c_long),
                  ("biYPelsPerMeter", os_ct.c_long),
                  ("biClrUsed", os_wt.DWORD),
                  ("biClrImportant", os_wt.DWORD),
              ]

            os_u32 = os_ct.windll.user32
            os_g32 = os_ct.windll.gdi32
            os_rc = _OsRect()
            if os_u32.GetWindowRect(p_hwnd, os_ct.byref(os_rc)):
              os_wp = max(1, os_rc.right - os_rc.left)
              os_hp = max(1, os_rc.bottom - os_rc.top)
              if os_wp >= 120 and os_hp >= 120:
                os_sc = 1.0
                try:
                  os_dpi = int(os_u32.GetDpiForWindow(p_hwnd))
                  if os_dpi > 0:
                    os_sc = float(os_dpi) / 96.0
                except Exception:
                  os_sc = 1.0
                os_lw = max(1, int(round(os_wp / os_sc)))
                os_lh = max(1, int(round(os_hp / os_sc)))
                os_hdc = os_u32.GetWindowDC(p_hwnd)
                if os_hdc:
                  try:
                    os_mdc = os_g32.CreateCompatibleDC(os_hdc)
                    os_bm = os_g32.CreateCompatibleBitmap(os_hdc, os_lw, os_lh)
                    os_old = os_g32.SelectObject(os_mdc, os_bm)
                    os_u32.PrintWindow(p_hwnd, os_mdc, 2)
                    os_bmi = _OsBmih()
                    os_bmi.biSize = os_ct.sizeof(_OsBmih)
                    os_bmi.biWidth = os_lw
                    os_bmi.biHeight = -os_lh
                    os_bmi.biPlanes = 1
                    os_bmi.biBitCount = 32
                    os_bmi.biCompression = 0
                    os_buf = os_ct.create_string_buffer(os_lw * os_lh * 4)
                    os_g32.GetDIBits(
                        os_mdc, os_bm, 0, os_lh, os_buf, os_ct.byref(os_bmi), 0
                    )
                    os_g32.SelectObject(os_mdc, os_old)
                    os_g32.DeleteObject(os_bm)
                    os_g32.DeleteDC(os_mdc)
                  finally:
                    os_u32.ReleaseDC(p_hwnd, os_hdc)
                  os_im = os_Image.frombuffer(
                      "RGBA", (os_lw, os_lh), os_buf, "raw", "BGRA", 0, 1
                  ).convert("RGB")
                  os_bio = os_io.BytesIO()
                  os_im.save(os_bio, format="PNG")
                  png_raw = os_bio.getvalue()
                  if png_raw and len(png_raw) >= 1024:
                    png_box["b64"] = base64.b64encode(png_raw).decode("ascii")
          except Exception:
            png_box["b64"] = ""

        _os_png_thread = threading.Thread(
            target=_capture_on_screen_png_bounded, daemon=True
        )
        _os_png_thread.start()
        _os_png_thread.join(timeout=3.0)
        on_screen_viewport_png_b64 = png_box["b64"]

      on_screen_context = {
          "sw_pid": p_pid,
          "window_title": str(prim.get("window_title") or ""),
          "is_foreground_window": bool(prim.get("is_foreground_window", False)),
          "z_order_rank": prim.get("z_order_rank"),
          "hosted_in_worker_slot": prim.get("hosted_in_worker_slot"),
          "rot_registered": bool(prim.get("rot_registered", True)),
          "on_screen_context_timed_out": bool(doc_ctx_box["timed_out"]),
          "active_document": (
              doc_ctx
              or (
                  prim["open_documents"][0]
                  if prim.get("open_documents")
                  else None
              )
          ),
      }
      if on_screen_context_skipped_reason:
        on_screen_context["on_screen_context_skipped_reason"] = (
            on_screen_context_skipped_reason
        )

  storage_roots: list[dict[str, Any]] = []
  net_roots_out: list[dict[str, Any]] = []

  def _probe_network_storage_roots() -> None:
    seen_pdm_roots: set[str] = set()
    try:
      import winreg as pdm_wr

      reg_specs = (
          (
              pdm_wr.HKEY_CURRENT_USER,
              r"Software\SolidWorks\Applications\PDMWorks Enterprise\Vaults",
          ),
          (
              pdm_wr.HKEY_LOCAL_MACHINE,
              r"SOFTWARE\SolidWorks\Applications\PDMWorks Enterprise\Vaults",
          ),
          (
              pdm_wr.HKEY_LOCAL_MACHINE,
              (
                  r"SOFTWARE\WOW6432Node\SolidWorks\Applications\PDMWorks"
                  r" Enterprise\Vaults"
              ),
          ),
          (
              pdm_wr.HKEY_LOCAL_MACHINE,
              r"SOFTWARE\SolidWorks\Applications\PDMWorks Enterprise\Databases",
          ),
          (
              pdm_wr.HKEY_LOCAL_MACHINE,
              (
                  r"SOFTWARE\WOW6432Node\SolidWorks\Applications\PDMWorks"
                  r" Enterprise\Databases"
              ),
          ),
          (pdm_wr.HKEY_CURRENT_USER, r"Software\Conisio\Vaults"),
          (pdm_wr.HKEY_LOCAL_MACHINE, r"SOFTWARE\Conisio\Vaults"),
      )
      for hive, sub in reg_specs:
        try:
          with pdm_wr.OpenKey(hive, sub) as rk:
            nsub = pdm_wr.QueryInfoKey(rk)[0]
            for i in range(nsub):
              try:
                vname = str(pdm_wr.EnumKey(rk, i))
                with pdm_wr.OpenKey(rk, vname) as vk:
                  vroot = ""
                  for val_name in (
                      "Path",
                      "RootPath",
                      "ViewPath",
                      "LocalPath",
                      "VaultRoot",
                      "",
                  ):
                    try:
                      val_raw, _ = pdm_wr.QueryValueEx(vk, val_name)
                      cand = str(val_raw or "").strip().strip('"')
                      if (
                          len(cand) >= 3
                          and cand[1] == ":"
                          and os.path.isdir(cand)
                      ):
                        vroot = cand
                        break
                    except OSError:
                      continue
                  if vroot:
                    rk_norm = vroot.rstrip("\\/").lower()
                    if rk_norm not in seen_pdm_roots:
                      seen_pdm_roots.add(rk_norm)
                      net_roots_out.append({
                          "tier": "solidworks_pdm_vault",
                          "vault_name": vname,
                          "path": vroot,
                          "doc": pdm_vault_doc,
                      })
              except OSError:
                continue
        except OSError:
          continue
    except Exception:
      pass
    try:
      if os.path.isdir(r"C:\SWPDM"):
        vaults = [
            os.path.join(r"C:\SWPDM", d)
            for d in sorted(os.listdir(r"C:\SWPDM"))
            if os.path.isdir(os.path.join(r"C:\SWPDM", d))
        ]
        if r"c:\swpdm" not in seen_pdm_roots:
          net_roots_out.append({
              "tier": "solidworks_pdm_vault",
              "path": r"C:\SWPDM",
              "vault_views": vaults,
              "doc": swpdm_root_doc,
          })
    except Exception:
      pass
    for gd in (r"G:\Shared drives", r"G:\My Drive"):
      try:
        if os.path.isdir(gd):
          net_roots_out.append({
              "tier": "google_drive_desktop",
              "path": gd,
              "doc": (
                  "Google Drive for Desktop (use working_copy mode to avoid"
                  " binary sync conflicts)"
              ),
          })
      except Exception:
        pass

  net_thread = threading.Thread(
      target=_probe_network_storage_roots, daemon=True
  )
  net_thread.start()
  net_thread.join(timeout=2.0)
  storage_roots.extend(list(net_roots_out))
  for sub in ("Documents", "Desktop", "Downloads"):
    cand = os.path.join(user_home, sub)
    if os.path.isdir(cand):
      storage_roots.append({"tier": "local_user_folder", "path": cand})

  scanned_files: list[dict[str, Any]] = []
  project_assembly_tree = None
  if scan_dir and os.path.isdir(scan_dir):
    exts = (
        ".sldprt",
        ".sldasm",
        ".slddrw",
        ".step",
        ".stp",
        ".iges",
        ".igs",
        ".stl",
    )
    scan_root_abs = os.path.abspath(scan_dir)
    for r_dir, d_names, f_names in os.walk(scan_root_abs):
      rel_d = os.path.relpath(r_dir, scan_root_abs)
      depth = 0 if rel_d == "." else (rel_d.count(os.sep) + 1)
      if depth >= 3:
        d_names[:] = []
      else:
        d_names[:] = [
            d
            for d in sorted(d_names)
            if not d.startswith(".")
            and d.lower() not in ("__pycache__", "$recycle.bin")
        ]
      for fn in sorted(f_names):
        if fn.startswith("~$") or not fn.lower().endswith(exts):
          continue
        fp = os.path.join(r_dir, fn)
        if os.path.isfile(fp):
          st = os.stat(fp)
          ro = not bool(st.st_mode & stat.S_IWRITE)
          lock_f = os.path.join(r_dir, "~$" + fn)
          scanned_files.append({
              "name": fn,
              "relative_path": os.path.relpath(fp, scan_root_abs),
              "path": fp,
              "size_bytes": st.st_size,
              "read_only_checked_in": ro,
              "has_sw_lock_file": os.path.exists(lock_f),
          })
    if live_sw_ref is not None and any(
        f["name"].lower().endswith((".sldprt", ".sldasm", ".slddrw"))
        for f in scanned_files
    ):
      if rot_timed_out or on_screen_context_skipped_reason == "com_busy":
        project_assembly_tree = {"skipped_reason": "com_busy"}
      else:
        pt_stream = None
        try:
          pt_stream = pythoncom.CoMarshalInterThreadInterfaceInStream(
              pythoncom.IID_IDispatch, live_sw_ref
          )
        except Exception:
          pt_stream = None
        if pt_stream is not None:
          pt_box: dict[str, Any] = {"tree": None}

          def _inspect_project_tree_bounded() -> None:
            pythoncom.CoInitialize()
            try:
              pt_app = win32com.client.Dispatch(
                  pythoncom.CoGetInterfaceAndReleaseStream(
                      pt_stream, pythoncom.IID_IDispatch
                  )
              )
              if (
                  not is_inproc_bridge
                  and os.path.isdir(r"C:\sw_pool")
                  and r"C:\sw_pool" not in sys.path
              ):
                sys.path.insert(0, r"C:\sw_pool")
              import sw_full_toolkit as sw_ftk

              pt_box["tree"] = sw_ftk.sw_inspect_project_assembly_tree(
                  scan_root_abs, sw_app=pt_app
              )
            except Exception as pt_exc:
              pt_box["tree"] = {"warning": str(pt_exc)}
            finally:
              try:
                pythoncom.CoUninitialize()
              except Exception:
                pass

          pt_thr = threading.Thread(
              target=_inspect_project_tree_bounded, daemon=True
          )
          pt_thr.start()
          pt_dl = time.monotonic() + 5.0
          while pt_thr.is_alive() and time.monotonic() < pt_dl:
            try:
              pythoncom.PumpWaitingMessages()
            except Exception:
              pass
            pt_thr.join(timeout=0.02)
          project_assembly_tree = (
              {"skipped_reason": "com_busy"}
              if pt_thr.is_alive()
              else pt_box["tree"]
          )

  result_payload: dict[str, Any] = {
      "user_interactive_sessions": user_sessions,
      "background_worker_sessions": worker_sessions,
      "on_screen_context": on_screen_context,
      "on_screen_viewport_png_b64": on_screen_viewport_png_b64,
      "storage_roots": storage_roots,
      "scan_directory": scan_dir,
      "scanned_files": scanned_files,
      "project_assembly_tree": project_assembly_tree,
  }
  if on_screen_context_skipped_reason:
    result_payload["on_screen_context_skipped_reason"] = (
        on_screen_context_skipped_reason
    )
  host_globals["result"] = result_payload
