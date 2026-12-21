"""Execution body fragment embedded into the Siemens NX live journal wrapper."""

# pylint: disable=broad-exception-caught,exec-used,g-long-ternary,line-too-long,missing-function-docstring,undefined-variable


def _snapshot_live_ui_state(session):
  orig_display = None
  orig_work = None
  orig_view_state = None
  try:
    parts_obj = getattr(session, "Parts", None)
    dp0 = getattr(parts_obj, "Display", None) if parts_obj is not None else None
    if dp0 is not None and not bool(getattr(dp0, "IsDisposed", False)):
      orig_display = dp0
  except Exception:
    orig_display = None
  orig_work = _gemcad_safe_work_part(session)
  cam_part = orig_display if orig_display is not None else orig_work
  if cam_part is not None:
    try:
      mvs0 = getattr(cam_part, "ModelingViews", None)
      wv0 = getattr(mvs0, "WorkView", None) if mvs0 is not None else None
      existing_sec_keys = set()
      try:
        for s_obj in getattr(cam_part, "DynamicSections", ()) or ():
          existing_sec_keys.add((int(getattr(s_obj, "Tag", 0) or 0), id(s_obj)))
      except Exception:
        existing_sec_keys = set()
      if wv0 is not None:
        org0 = getattr(wv0, "Origin", None)
        mat0 = getattr(wv0, "Matrix", None)
        scale0 = getattr(wv0, "Scale", None)
        dyn_vis0 = (
            bool(getattr(wv0, "IsDynamicSectionVisible"))
            if hasattr(wv0, "IsDynamicSectionVisible")
            else None
        )
        active_sec0 = getattr(wv0, "ActiveDynamicSection", None)
        orig_view_state = {
            "origin": org0,
            "matrix": mat0,
            "scale": float(scale0) if scale0 is not None else None,
            "dynamic_section_visible": dyn_vis0,
            "active_dynamic_section": active_sec0,
            "existing_dynamic_section_keys": existing_sec_keys,
        }
    except Exception:
      orig_view_state = None
  return orig_display, orig_work, orig_view_state


def _disable_and_cleanup_dynamic_sections(
    session, cam_part, wv_obj, orig_view_state=None, created_sections=()
):
  changed = False
  orig_dyn_vis = (
      orig_view_state.get("dynamic_section_visible")
      if isinstance(orig_view_state, dict)
      else False
  )
  orig_active_sec = (
      orig_view_state.get("active_dynamic_section")
      if isinstance(orig_view_state, dict)
      else None
  )
  existing_keys = (
      orig_view_state.get("existing_dynamic_section_keys")
      if isinstance(orig_view_state, dict)
      and isinstance(orig_view_state.get("existing_dynamic_section_keys"), set)
      else set()
  )
  target_vis = bool(orig_dyn_vis) if orig_dyn_vis is not None else False
  to_delete = []
  seen_ids = set()
  for sec in created_sections or ():
    if sec is not None and id(sec) not in seen_ids:
      seen_ids.add(id(sec))
      to_delete.append(sec)
  if cam_part is not None and not bool(getattr(cam_part, "IsDisposed", False)):
    try:
      dyn_coll = getattr(cam_part, "DynamicSections", None)
      if dyn_coll is not None:
        for s_obj in list(dyn_coll):
          s_key = (int(getattr(s_obj, "Tag", 0) or 0), id(s_obj))
          if s_key not in existing_keys and id(s_obj) not in seen_ids:
            seen_ids.add(id(s_obj))
            to_delete.append(s_obj)
    except Exception:
      pass
  if wv_obj is not None:
    cur_vis = getattr(wv_obj, "IsDynamicSectionVisible", None)
    if (
        to_delete
        or (cur_vis is not None and bool(cur_vis) != target_vis)
        or (not target_vis)
    ):
      if hasattr(wv_obj, "SetDynamicSectionVisible"):
        try:
          if to_delete or (cur_vis is not None and bool(cur_vis) != target_vis):
            if to_delete:
              for _sec_item in to_delete:
                try:
                  wv_obj.SetDynamicSectionVisible(_sec_item, target_vis)
                  changed = True
                except TypeError:
                  wv_obj.SetDynamicSectionVisible(target_vis)
                  changed = True
                  break
            else:
              wv_obj.SetDynamicSectionVisible(target_vis)
              changed = True
        except Exception:
          pass
      if hasattr(wv_obj, "IsDynamicSectionVisible"):
        try:
          if (
              to_delete
              or bool(getattr(wv_obj, "IsDynamicSectionVisible", False))
              != target_vis
          ):
            wv_obj.IsDynamicSectionVisible = target_vis
            changed = True
        except Exception:
          pass
      if hasattr(wv_obj, "SetSectionClipping") and (
          to_delete or not target_vis
      ):
        try:
          wv_obj.SetSectionClipping(target_vis)
          changed = True
        except Exception:
          pass
      if hasattr(wv_obj, "SetActiveDynamicSection"):
        try:
          if to_delete or not target_vis:
            wv_obj.SetActiveDynamicSection(
                orig_active_sec if target_vis else None
            )
            changed = True
        except Exception:
          pass
  if to_delete and session is not None:
    for s_obj in to_delete:
      if hasattr(s_obj, "SetEnabled"):
        try:
          s_obj.SetEnabled(False)
          changed = True
        except Exception:
          pass
    try:
      upd_mgr = getattr(session, "UpdateManager", None)
      if upd_mgr is not None and hasattr(upd_mgr, "AddObjectsToDeleteList"):
        mark_vis = getattr(
            getattr(NXOpen, "Session", None), "MarkVisibility", None
        )
        inv_vis = (
            getattr(mark_vis, "Invisible", 0) if mark_vis is not None else 0
        )
        del_mark = (
            session.SetUndoMark(inv_vis, "GemCAD: Cleanup Dynamic Section")
            if hasattr(session, "SetUndoMark")
            else None
        )
        upd_mgr.AddObjectsToDeleteList(to_delete)
        if del_mark is not None and hasattr(upd_mgr, "DoUpdate"):
          upd_mgr.DoUpdate(del_mark)
        changed = True
    except Exception:
      pass
  return changed


def _restore_live_ui_state(session, orig_display, orig_work, orig_view_state):
  if session is None:
    return False
  restored = False
  parts_obj = getattr(session, "Parts", None)
  if parts_obj is not None and orig_display is not None:
    try:
      if not bool(getattr(orig_display, "IsDisposed", False)):
        cur_disp = getattr(parts_obj, "Display", None)
        if cur_disp is not orig_display:
          disp_done = False
          if hasattr(parts_obj, "SetActiveDisplay"):
            try:
              parts_obj.SetActiveDisplay(
                  orig_display,
                  NXOpen.DisplayPartOption.AllowAdditional,
                  NXOpen.PartDisplayPartWorkPartOption.SameAsDisplay,
              )
              disp_done = True
            except Exception:
              disp_done = False
          if not disp_done and hasattr(parts_obj, "SetDisplay"):
            try:
              parts_obj.SetDisplay(orig_display, False, False)
              disp_done = True
            except Exception:
              pass
          if disp_done:
            restored = True
    except Exception:
      pass
  if parts_obj is not None and orig_work is not None:
    try:
      if not bool(getattr(orig_work, "IsDisposed", False)):
        cur_work = _gemcad_safe_work_part(session)
        if cur_work is not orig_work and hasattr(parts_obj, "SetWork"):
          parts_obj.SetWork(orig_work)
          restored = True
    except Exception:
      pass
  if orig_view_state is not None:
    cam_part = orig_display if orig_display is not None else orig_work
    if cam_part is None:
      cam_part = _gemcad_safe_work_part(session)
    if cam_part is not None:
      try:
        if not bool(getattr(cam_part, "IsDisposed", False)):
          mvs_r = getattr(cam_part, "ModelingViews", None)
          wv_r = getattr(mvs_r, "WorkView", None) if mvs_r is not None else None
          if _disable_and_cleanup_dynamic_sections(
              session, cam_part, wv_r, orig_view_state=orig_view_state
          ):
            restored = True
          if wv_r is not None:
            orig_mat = orig_view_state.get("matrix")
            orig_org = orig_view_state.get("origin")
            orig_scale = orig_view_state.get("scale")
            if orig_mat is not None:
              if hasattr(wv_r, "Orient"):
                try:
                  wv_r.Orient(orig_mat)
                  restored = True
                except Exception:
                  pass
              try:
                wv_r.Matrix = orig_mat
                restored = True
              except Exception:
                pass
            if orig_org is not None:
              if hasattr(wv_r, "SetOrigin"):
                try:
                  wv_r.SetOrigin(orig_org)
                  restored = True
                except Exception:
                  pass
              try:
                wv_r.Origin = orig_org
                restored = True
              except Exception:
                pass
            if orig_scale is not None:
              if hasattr(wv_r, "SetScale"):
                try:
                  wv_r.SetScale(float(orig_scale))
                  restored = True
                except Exception:
                  pass
              try:
                wv_r.Scale = float(orig_scale)
                restored = True
              except Exception:
                pass
      except Exception:
        pass
  if restored:
    try:
      uf_r = NXOpen.UF.UFSession.GetUFSession()
      if hasattr(uf_r, "Disp") and hasattr(uf_r.Disp, "Refresh"):
        uf_r.Disp.Refresh()
    except Exception:
      pass
  return restored


def _gemcad_is_leaked_nx_builder(obj):
  if obj is None or isinstance(obj, type):
    return False
  try:
    if bool(getattr(obj, "IsDisposed", False)):
      return False
  except Exception:
    pass
  destroy_fn = getattr(obj, "Destroy", None)
  if not callable(destroy_fn):
    return False
  try:
    builder_base = getattr(NXOpen, "Builder", None)
    if isinstance(builder_base, type) and isinstance(obj, builder_base):
      return True
  except Exception:
    pass
  cls = type(obj)
  cls_name = str(getattr(cls, "__name__", "") or "")
  cls_mod = str(getattr(cls, "__module__", "") or "")
  return "NXOpen" in cls_mod and (
      "Builder" in cls_name or "Creator" in cls_name
  )


def _gemcad_destroy_leaked_builders(ns_dict, exc=None, script_filename=""):
  destroyed = 0
  seen = set()
  candidates = []
  if isinstance(ns_dict, dict):
    candidates.extend(ns_dict.values())
  tb = getattr(exc, "__traceback__", None) if exc is not None else None
  while tb is not None:
    try:
      frame = tb.tb_frame
      fn = str(getattr(frame.f_code, "co_filename", "") or "")
      if (not script_filename) or fn in (
          script_filename,
          "<gemcad_live>",
          "<string>",
      ):
        candidates.extend(frame.f_locals.values())
    except Exception:
      pass
    tb = tb.tb_next
  for obj in candidates:
    oid = id(obj)
    if oid in seen:
      continue
    seen.add(oid)
    if not _gemcad_is_leaked_nx_builder(obj):
      continue
    try:
      obj.Destroy()
      destroyed += 1
    except Exception:
      pass
  return destroyed


def _gemcad_clear_nx_abort_flag():
  # Returns True when uf.Abort.ClearAbort() was found and invoked.
  try:
    # NXOpen.UF is a submodule that is not loaded by a bare `import NXOpen`.
    uf_mod = importlib.import_module("NXOpen.UF")
    uf_cls = getattr(uf_mod, "UFSession", None)
    get_uf = (
        getattr(uf_cls, "GetUFSession", None) if uf_cls is not None else None
    )
    if not callable(get_uf):
      return False
    uf_sess = get_uf()
    abort_mod = getattr(uf_sess, "Abort", None)
    clear_fn = (
        getattr(abort_mod, "ClearAbort", None)
        if abort_mod is not None
        else None
    )
    if callable(clear_fn):
      clear_fn()
      return True
  except Exception:
    pass
  return False


def _gemcad_cleanup_failed_live_exec(
    session,
    ns_dict,
    undo_mark,
    active_sketch_before=None,
    *,
    undo_label=None,
    exc=None,
    script_filename="",
    rollback_undo=True,
):
  summary = {
      "destroyed_builders": 0,
      "deactivated_sketch": False,
      "rolled_back_undo_mark": False,
      "abort_clear_attempted": False,
  }
  summary["abort_clear_attempted"] = _gemcad_clear_nx_abort_flag()
  try:
    summary["destroyed_builders"] = _gemcad_destroy_leaked_builders(
        ns_dict, exc=exc, script_filename=script_filename
    )
  except Exception:
    pass
  if session is not None:
    try:
      cur_sketch = getattr(session, "ActiveSketch", None)
      if cur_sketch is not None and cur_sketch is not active_sketch_before:
        sk_cls = getattr(NXOpen, "Sketch", None)
        reorient_cls = (
            getattr(sk_cls, "ViewReorient", None)
            if sk_cls is not None
            else None
        )
        update_cls = (
            getattr(sk_cls, "UpdateLevel", None) if sk_cls is not None else None
        )
        reorient_val = (
            getattr(reorient_cls, "FalseValue", False)
            if reorient_cls is not None
            else False
        )
        update_val = (
            getattr(update_cls, "Model", 0) if update_cls is not None else 0
        )
        if hasattr(cur_sketch, "Deactivate"):
          cur_sketch.Deactivate(reorient_val, update_val)
          summary["deactivated_sketch"] = True
    except Exception:
      pass
    if rollback_undo and undo_mark is not None:
      try:
        mark_alive = _gemcad_does_undo_mark_exist(
            session, undo_mark, undo_label
        )
        if mark_alive and hasattr(session, "UndoToMark"):
          session.UndoToMark(undo_mark, None)
          summary["rolled_back_undo_mark"] = True
      except Exception:
        pass
  return summary


def _execute_cfg_dict(cfg, include_ui=True):
  err_path = cfg.get("error_json") or DEFAULT_ERR
  out_json = cfg.get("out_json") or ""
  user_src = ""
  src_path = ""
  session = None
  ns = None
  undo_mark = None
  undo_label = "GemCAD: Live UI Action"
  skip_undo_for_close_all = False
  active_sketch_before = None
  should_restore_ui = False
  orig_display = None
  orig_work = None
  orig_view_state = None
  try:
    _uf_compat = _gemcad_install_nxopen_compat_shims()
    undo_label = str(cfg.get("undo_label") or "GemCAD: Live UI Action")
    fit_view = bool(cfg.get("fit_view", False))
    undo_last = bool(cfg.get("undo_last", False))
    orient_view = str(cfg.get("orient_view") or "").strip().upper()
    section_plane = str(cfg.get("section_plane") or "").strip().upper()
    section_offset_mm = float(cfg.get("section_offset_mm") or 0.0)
    protect_user = bool(cfg.get("protect_user_session", include_ui))
    capture_views = cfg.get("capture_views") or []
    has_view_section = bool(section_plane) or any(
        isinstance(cv, dict) and str(cv.get("section_plane") or "").strip()
        for cv in capture_views
    )
    should_restore_ui = bool(
        include_ui
        and (
            bool(capture_views)
            or bool(cfg.get("restore_ui_state", False))
            or has_view_section
        )
    )
    session = NXOpen.Session.GetSession()
    _gemcad_clear_nx_abort_flag()
    try:
      active_sketch_before = getattr(session, "ActiveSketch", None)
    except Exception:
      active_sketch_before = None

    if undo_last:
      should_restore_ui = False
      undone = False
      if hasattr(session, "UndoToLastVisibleMark"):
        session.UndoToLastVisibleMark()
        undone = True
      ctx = _extract_live_context(session, include_ui=include_ui)
      payload = {
          "ok": True,
          "undone": undone,
          "result": {"undone": undone, **ctx},
      }
      if out_json:
        _gemcad_write_json_atomic(out_json, payload)
      return payload

    if include_ui:
      orig_display, orig_work, orig_view_state = _snapshot_live_ui_state(
          session
      )

    user_src = str(cfg.get("inline_code") or "")
    src_path = str(cfg.get("script_path") or "")
    if not user_src and src_path and os.path.isfile(src_path):
      with open(src_path, "r", encoding="utf-8") as sf:
        user_src = sf.read()

    has_close_all = _gemcad_has_close_all(user_src)
    skip_undo_for_close_all = bool(has_close_all and not protect_user)
    undo_mark = None
    if not skip_undo_for_close_all:
      try:
        if hasattr(NXOpen.Session, "MarkVisibility"):
          undo_mark = session.SetUndoMark(
              NXOpen.Session.MarkVisibility.Visible, undo_label
          )
      except Exception:
        undo_mark = None

    exec_src = _gemcad_rewrite_nx2412_compat(
        user_src,
        filename=src_path or "<gemcad_live>",
        block_close_all=protect_user,
    )
    active_p = str(cfg.get("active_part_path") or "")
    wp_before = _gemcad_safe_work_part(session)
    if wp_before is None:
      try:
        dp_before = getattr(getattr(session, "Parts", None), "Display", None)
        if dp_before is not None and not bool(
            getattr(dp_before, "IsDisposed", False)
        ):
          wp_before = dp_before
      except Exception:
        wp_before = None
    if not active_p and wp_before is not None:
      try:
        active_p = str(
            getattr(wp_before, "FullPath", "")
            or getattr(wp_before, "Leaf", "")
            or ""
        )
      except Exception:
        active_p = ""

    if (
        exec_src.strip()
        and not skip_undo_for_close_all
        and "OpenBaseDisplay" not in exec_src
        and "NewBaseDisplay" not in exec_src
        and "_gemcad_open_or_activate_part" not in exec_src
        and wp_before is None
        and active_p
    ):
      try:
        _gemcad_open_or_activate_part(
            session,
            active_p,
            create_if_missing=not protect_user,
            make_displayed=True,
            protect_user_session=protect_user,
        )
      except Exception:
        pass
    del wp_before

    result = {}
    ns = {
        "os": os,
        "json": json,
        "sys": sys,
        "NXOpen": NXOpen,
        "session": session,
        "work_dir": str(cfg.get("work_dir") or r"C:\NXWork"),
        "active_part_path": active_p,
        "nx_create_plane": nx_create_plane,
        "nx_create_cylinder": nx_create_cylinder,
        "nx_create_block": nx_create_block,
        "nx_boolean": nx_boolean,
        "nx_save_part_as": nx_save_part_as,
        "nx_ask_min_dist": nx_ask_min_dist,
        "nx_enum_val": nx_enum_val,
        "_install_nx2412_compat_shims": _install_nx2412_compat_shims,
        "uf_compat": _uf_compat,
        "nx_uf": _uf_compat,
        "_gemcad_ensure_solid_body": _gemcad_ensure_solid_body,
        "_gemcad_open_or_activate_part": _gemcad_open_or_activate_part,
        "_gemcad_is_readonly_or_tc": _gemcad_is_readonly_or_tc,
        "_gemcad_safe_ask_bounding_box": _gemcad_safe_ask_bounding_box,
        "_gemcad_get_ask_bounding_box": _gemcad_get_ask_bounding_box,
        "_gemcad_iter_base_features": _gemcad_iter_base_features,
        "_gemcad_set_load_components": _gemcad_set_load_components,
        "_blocked_close_all": _blocked_close_all,
        "protect_user_session": protect_user,
        "result": result,
        "RESULT": result,
    }
    if exec_src.strip():
      exec(compile(exec_src, src_path or "<gemcad_live>", "exec"), ns, ns)
    out_res = ns.get("result", result)
    if isinstance(ns.get("RESULT"), dict) and ns["RESULT"] is not out_res:
      if isinstance(out_res, dict):
        out_res.update(ns["RESULT"])
      else:
        out_res = ns["RESULT"]

    wp_after = _gemcad_safe_work_part(session)
    if (
        undo_mark is not None
        and not skip_undo_for_close_all
        and wp_after is not None
    ):
      try:
        mark_alive = _gemcad_does_undo_mark_exist(
            session, undo_mark, undo_label
        )
        if mark_alive and hasattr(session, "UpdateManager"):
          session.UpdateManager.DoUpdate(undo_mark)
      except Exception:
        pass

    capture_views = cfg.get("capture_views") or []
    image_bg = str(cfg.get("image_background") or "original").strip().lower()
    hide_wcs = bool(cfg.get("hide_wcs", False))
    captured_images = {}

    def _orient_canned(wv_obj, v_name, do_fit):
      if (
          v_name
          and hasattr(NXOpen.View, "Canned")
          and hasattr(wv_obj, "Orient")
      ):
        canned_cls = NXOpen.View.Canned
        canned_map = {
            "ISOMETRIC": getattr(canned_cls, "Isometric", None),
            "TRIMETRIC": getattr(canned_cls, "Trimetric", None),
            "TOP": getattr(canned_cls, "Top", None),
            "FRONT": getattr(canned_cls, "Front", None),
            "RIGHT": getattr(canned_cls, "Right", None),
            "LEFT": getattr(canned_cls, "Left", None),
            "BACK": getattr(canned_cls, "Back", None),
            "BOTTOM": getattr(canned_cls, "Bottom", None),
        }
        c_val = canned_map.get(str(v_name).strip().upper())
        if c_val is not None:
          wv_obj.Orient(c_val, NXOpen.View.ScaleAdjustment.Fit)
      if do_fit and hasattr(wv_obj, "Fit"):
        wv_obj.Fit()

    def _native_nx_capture(out_png_path):
      if not out_png_path:
        return ""
      os.makedirs(os.path.dirname(os.path.abspath(out_png_path)), exist_ok=True)
      try:
        uf_s = NXOpen.UF.UFSession.GetUFSession()
        if hasattr(uf_s, "Disp") and hasattr(uf_s.Disp, "Refresh"):
          uf_s.Disp.Refresh()
      except Exception:
        uf_s = None
      # 1) Native NX UF_DISP_create_image (clean borderless OpenGL viewport PNG)
      try:
        if (
            uf_s is not None
            and hasattr(uf_s, "Disp")
            and hasattr(uf_s.Disp, "CreateImage")
        ):
          disp_mod = getattr(NXOpen.UF, "Disp", None) or getattr(
              NXOpen.UF, "UFDisp", None
          )
          fmt_enum = (
              getattr(disp_mod, "ImageFormat", None)
              if disp_mod is not None
              else None
          )
          bg_enum = (
              getattr(disp_mod, "BackgroundColor", None)
              if disp_mod is not None
              else None
          )
          png_fmt = (
              getattr(fmt_enum, "Png", None)
              or getattr(fmt_enum, "PNG", None)
              or 5
          )
          if image_bg == "white":
            bg_val = (
                getattr(bg_enum, "White", None)
                or getattr(bg_enum, "WHITE", None)
                or 1
            )
          else:
            bg_val = (
                getattr(bg_enum, "Original", None)
                or getattr(bg_enum, "ORIGINAL", None)
                or 2
            )
          stem_path = (
              out_png_path[:-4]
              if out_png_path.lower().endswith(".png")
              else out_png_path
          )
          uf_s.Disp.CreateImage(stem_path, png_fmt, bg_val)
          if (
              os.path.isfile(out_png_path)
              and os.path.getsize(out_png_path) > 100
          ):
            return "nx_native_create_image"
      except Exception:
        pass
      # 2) Native NX ImageExportBuilder fallback (NXOpen.Gateway.ImageExportBuilder)
      try:
        ui_obj = NXOpen.UI.GetUI() if hasattr(NXOpen, "UI") else None
        if ui_obj is not None and hasattr(ui_obj, "CreateImageExportBuilder"):
          ieb = ui_obj.CreateImageExportBuilder()
          try:
            if hasattr(ieb, "FileFormat") and hasattr(ieb, "FileFormats"):
              ieb.FileFormat = getattr(ieb.FileFormats, "Png", ieb.FileFormat)
            if hasattr(ieb, "BackgroundOption") and hasattr(
                ieb, "BackgroundOptions"
            ):
              bg_opt = (
                  getattr(ieb.BackgroundOptions, "CustomColor", None)
                  if image_bg == "white"
                  else getattr(ieb.BackgroundOptions, "Original", None)
              )
              if bg_opt is not None:
                ieb.BackgroundOption = bg_opt
              if image_bg == "white" and hasattr(
                  ieb, "SetCustomBackgroundColor"
              ):
                ieb.SetCustomBackgroundColor([1.0, 1.0, 1.0])
            if hasattr(ieb, "RegionMode"):
              ieb.RegionMode = False
            ieb.FileName = out_png_path
            ieb.Commit()
          finally:
            try:
              ieb.Destroy()
            except Exception:
              pass
          if (
              os.path.isfile(out_png_path)
              and os.path.getsize(out_png_path) > 100
          ):
            return "nx_image_export_builder"
      except Exception:
        pass
      return ""

    def _apply_temp_section_plane(wp_obj, wv_obj, plane_spec, offset_mm=0.0):
      p_key = str(plane_spec or "").strip().upper()
      if not p_key or wp_obj is None or wv_obj is None:
        return None
      normal_map = {
          "X": (1.0, 0.0, 0.0),
          "YZ": (1.0, 0.0, 0.0),
          "Y": (0.0, 1.0, 0.0),
          "XZ": (0.0, 1.0, 0.0),
          "Z": (0.0, 0.0, 1.0),
          "XY": (0.0, 0.0, 1.0),
      }
      n_xyz = normal_map.get(p_key)
      if n_xyz is None:
        return None
      dyn_coll = getattr(wp_obj, "DynamicSections", None)
      if dyn_coll is None or not hasattr(dyn_coll, "CreateSectionBuilder"):
        return None
      sec_b = dyn_coll.CreateSectionBuilder(wv_obj)
      try:
        off = float(offset_mm or 0.0)
        org_pt = NXOpen.Point3d(n_xyz[0] * off, n_xyz[1] * off, n_xyz[2] * off)
        nrm_vec = NXOpen.Vector3d(n_xyz[0], n_xyz[1], n_xyz[2])
        if hasattr(sec_b, "SetOrigin"):
          sec_b.SetOrigin(org_pt)
        if hasattr(sec_b, "SetNormal"):
          sec_b.SetNormal(nrm_vec)
        sec_obj = sec_b.Commit()
        if hasattr(wv_obj, "SetDynamicSectionVisible"):
          try:
            wv_obj.SetDynamicSectionVisible(sec_obj, True)
          except TypeError:
            wv_obj.SetDynamicSectionVisible(True)
        return sec_obj
      finally:
        try:
          sec_b.Destroy()
        except Exception:
          pass

    if wp_after is not None and (
        fit_view or orient_view or capture_views or has_view_section
    ):
      wv = None
      created_temp_sections = []
      wcs_obj = getattr(wp_after, "WCS", None) if hide_wcs else None
      prev_wcs_vis = None
      changed_wcs_vis = False
      if wcs_obj is not None and hasattr(wcs_obj, "Visibility"):
        try:
          prev_wcs_vis = wcs_obj.Visibility
          wcs_obj.Visibility = False
          changed_wcs_vis = True
        except Exception:
          changed_wcs_vis = False
      try:
        wv = wp_after.ModelingViews.WorkView
        if capture_views:
          for cv in capture_views:
            if not isinstance(cv, dict):
              continue
            v_nm = str(cv.get("view") or "").strip().upper()
            v_png = str(cv.get("out_png") or "").strip()
            v_fit = bool(cv.get("refit", True))
            v_sec = (
                str(cv.get("section_plane") or section_plane or "")
                .strip()
                .upper()
            )
            v_off = float(
                cv.get("section_offset_mm")
                if cv.get("section_offset_mm") is not None
                else section_offset_mm
            )
            cur_sec_obj = None
            try:
              if v_sec:
                cur_sec_obj = _apply_temp_section_plane(
                    wp_after, wv, v_sec, v_off
                )
                if cur_sec_obj is not None:
                  created_temp_sections.append(cur_sec_obj)
              _orient_canned(wv, v_nm, v_fit)
              eng = _native_nx_capture(v_png)
              if eng:
                captured_images[v_nm or "VIEW"] = {
                    "path": v_png,
                    "capture_mode": eng,
                }
            finally:
              if v_sec or cur_sec_obj is not None:
                _disable_and_cleanup_dynamic_sections(
                    session,
                    wp_after,
                    wv,
                    orig_view_state=orig_view_state,
                    created_sections=[cur_sec_obj]
                    if cur_sec_obj is not None
                    else (),
                )
        else:
          cur_sec_obj = None
          try:
            if section_plane:
              cur_sec_obj = _apply_temp_section_plane(
                  wp_after, wv, section_plane, section_offset_mm
              )
              if cur_sec_obj is not None:
                created_temp_sections.append(cur_sec_obj)
            _orient_canned(wv, orient_view, fit_view)
          finally:
            if section_plane or cur_sec_obj is not None:
              _disable_and_cleanup_dynamic_sections(
                  session,
                  wp_after,
                  wv,
                  orig_view_state=orig_view_state,
                  created_sections=[cur_sec_obj]
                  if cur_sec_obj is not None
                  else (),
              )
      except Exception:
        pass
      finally:
        if changed_wcs_vis and wcs_obj is not None:
          try:
            wcs_obj.Visibility = prev_wcs_vis
          except Exception:
            pass
        if created_temp_sections or has_view_section:
          _disable_and_cleanup_dynamic_sections(
              session,
              wp_after,
              wv,
              orig_view_state=orig_view_state,
              created_sections=created_temp_sections,
          )

    ctx = _extract_live_context(session, include_ui=include_ui)
    if isinstance(out_res, dict):
      out_res.setdefault("undo_mark_label", undo_label)
      out_res.setdefault("selection_context", ctx["selection_context"])
      out_res.setdefault("work_view", ctx["work_view"])
      out_res.setdefault("part_context", ctx["part_context"])
      if captured_images:
        out_res["captured_images"] = captured_images
      if ctx.get("features") is not None:
        out_res.setdefault("features", ctx["features"])
    user_err_raw = _gemcad_extract_result_error(out_res)
    if user_err_raw:
      cleanup_info = _gemcad_cleanup_failed_live_exec(
          session,
          ns,
          undo_mark,
          active_sketch_before,
          undo_label=undo_label,
          script_filename=src_path or "<gemcad_live>",
          rollback_undo=False,
      )
      user_tb = (
          str(out_res.get("traceback") or "")
          if isinstance(out_res, dict)
          else ""
      )
      enriched_user_err = _gemcad_enrich_nxopen_error(
          user_err_raw, user_tb, user_src
      )
      payload = {
          "ok": False,
          "status": "error",
          "reason": "user_script_error",
          "user_script_error": True,
          "error": enriched_user_err,
          "cleanup": cleanup_info,
          "undo_mark_label": undo_label,
          "captured_images": captured_images,
          "ui_state_restored": bool(should_restore_ui),
          "result": out_res,
          **ctx,
      }
    else:
      payload = {
          "ok": True,
          "undo_mark_label": undo_label,
          "captured_images": captured_images,
          "ui_state_restored": bool(should_restore_ui),
          "result": out_res,
          **ctx,
      }
    if out_json:
      _gemcad_write_json_atomic(out_json, payload)
    return payload
  except Exception as exc:
    tb_txt = traceback.format_exc()
    _src_for_introspect = locals().get("exec_src") or user_src
    rt_introspect = _gemcad_live_runtime_introspect(
        exc, ns, _src_for_introspect, src_path or "<gemcad_live>"
    )
    cleanup_info = _gemcad_cleanup_failed_live_exec(
        session,
        ns,
        undo_mark,
        active_sketch_before,
        undo_label=undo_label,
        exc=exc,
        script_filename=src_path or "<gemcad_live>",
        rollback_undo=(not skip_undo_for_close_all),
    )
    enriched_err = _gemcad_enrich_nxopen_error(exc, tb_txt, user_src)
    err_obj = {
        "ok": False,
        "status": "error",
        "reason": "live_wrapper_error",
        "user_script_error": True,
        "error": enriched_err,
        "cleanup": cleanup_info,
        "traceback": tb_txt,
    }
    if rt_introspect:
      err_obj["runtime_introspection"] = rt_introspect
    try:
      _gemcad_write_json_atomic(err_path, err_obj)
    except Exception:
      pass
    return err_obj
  finally:
    if should_restore_ui and session is not None:
      _restore_live_ui_state(session, orig_display, orig_work, orig_view_state)


def run_payload(*raw_args):
  flat = []
  for item in raw_args:
    if isinstance(item, (list, tuple)):
      flat.extend(item)
    elif item is not None:
      flat.append(item)
  cfg_arg = str(flat[0]).strip() if flat else DEFAULT_CFG
  if cfg_arg.startswith("{"):
    cfg = json.loads(cfg_arg)
  else:
    with open(cfg_arg, "r", encoding="utf-8-sig") as cf:
      cfg = json.load(cf)
  return _execute_cfg_dict(cfg, include_ui=True)


def main():
  gc.collect()
  with open(DEFAULT_CFG, "r", encoding="utf-8-sig") as cf:
    cfg = json.load(cf)
  _execute_cfg_dict(cfg, include_ui=True)


execute_cfg_dict = _execute_cfg_dict


if __name__ == "__main__":
  main()
