"""SolidWorks live-attach document activation/open & inspection script."""

# pylint: disable=broad-exception-caught,g-import-not-at-top,import-outside-toplevel

from __future__ import annotations

import os
from typing import Any

_SKIP_FEATURE_TYPES = frozenset({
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


def main(cfg: dict[str, Any], host_globals: dict[str, Any]) -> None:
  """Activates or opens a file in an attached SolidWorks session and inspects it."""
  sw_app = host_globals["sw_app"]
  fpath = str(cfg["win_path"] or "")
  req_t = str(cfg["resolved_title"] or "")

  inspect_tree_fn = host_globals.get("sw_inspect_project_assembly_tree")
  list_open_fn = host_globals.get("sw_list_open_documents")
  activate_doc_fn = host_globals.get("sw_activate_doc")
  open_doc_fn = host_globals.get("sw_open_doc")

  if fpath and os.path.isdir(fpath) and callable(inspect_tree_fn):
    pt_live = inspect_tree_fn(fpath, sw_app=sw_app)
    if isinstance(pt_live, dict) and pt_live.get("recommended_entry_file"):
      fpath = str(pt_live["recommended_entry_file"])

  if fpath and os.path.isfile(fpath):
    already_open_t = ""
    if callable(list_open_fn):
      norm_fp = os.path.normcase(os.path.normpath(fpath))
      for od in list_open_fn(sw_app=sw_app):
        odp = str(od.get("path") or "").strip()
        if odp and os.path.normcase(os.path.normpath(odp)) == norm_fp:
          already_open_t = str(od.get("title") or os.path.basename(fpath))
          break
    if already_open_t and callable(activate_doc_fn):
      activate_doc_fn(already_open_t, open_if_needed=False, sw_app=sw_app)
    elif callable(open_doc_fn):
      open_doc_fn(fpath, sw_app=sw_app, silent=True)
  elif req_t:
    if callable(activate_doc_fn):
      activate_doc_fn(req_t, open_if_needed=False, sw_app=sw_app)
    else:
      try:
        import pythoncom
        import win32com.client

        err_v = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
        sw_app.ActivateDoc3(req_t, False, 0, err_v)
      except Exception:
        pass

  doc = sw_app.ActiveDoc
  host_globals["doc"] = doc
  info: dict[str, Any] = {"has_active_doc": doc is not None}
  if doc is not None:
    t_val = doc.GetTitle
    p_val = getattr(doc, "GetPathName", None)
    dt_val = getattr(doc, "GetType", None)
    ro_val = getattr(doc, "IsOpenedReadOnly", None)
    dt_i = int(dt_val() if callable(dt_val) else (dt_val or 1))
    info["title"] = t_val() if callable(t_val) else str(t_val)
    info["path"] = str(p_val() if callable(p_val) else (p_val or ""))
    if dt_i == 2:
      info["doc_type"] = "assembly"
    elif dt_i == 3:
      info["doc_type"] = "drawing"
    else:
      info["doc_type"] = "part"
    info["is_opened_read_only"] = bool(ro_val() if callable(ro_val) else ro_val)
    if dt_i == 2:
      try:
        info["component_count"] = len(list(doc.GetComponents(False) or []))
      except Exception:
        info["component_count"] = 0
    try:
      info["mass_and_inertia"] = host_globals["sw_inspect_mass_and_inertia"](
          doc
      )
      info["bounding_box"] = host_globals["sw_get_exact_bounding_box"](doc)
    except Exception as exc:
      info["inspection_note"] = str(exc)
    get_params_fn = host_globals.get("sw_get_parameters")
    if dt_i in (1, 2) and callable(get_params_fn):
      try:
        info["parameters"] = get_params_fn(doc)
      except Exception:
        pass
    try:
      ft_list: list[dict[str, Any]] = []
      cf = doc.FirstFeature
      cf = cf() if callable(cf) else cf
      guard = 0
      while cf is not None and guard < 400 and len(ft_list) < 80:
        guard += 1
        try:
          fty_fn = cf.GetTypeName2
          fty = str(fty_fn() if callable(fty_fn) else (fty_fn or ""))
          fnm = str(getattr(cf, "Name", "") or "")
          if fty and fty not in _SKIP_FEATURE_TYPES:
            sup_fn = getattr(cf, "IsSuppressed", None)
            ft_list.append({
                "name": fnm,
                "type": fty,
                "suppressed": bool(sup_fn() if callable(sup_fn) else False),
            })
        except Exception:
          pass
        nf = cf.GetNextFeature
        cf = nf() if callable(nf) else nf
      info["feature_tree"] = ft_list
    except Exception:
      pass

  if callable(list_open_fn):
    info["open_documents"] = list_open_fn(sw_app=sw_app)
  host_globals["result"] = info
