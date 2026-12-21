"""SolidWorks 6-angle + 3-plane section-cut inspection pack renderer."""

# pylint: disable=broad-exception-caught,g-import-not-at-top,import-outside-toplevel

from __future__ import annotations

import json
import math
import os
import time
from typing import Any


def _bb_float(value: Any) -> float:
  if value is None or isinstance(value, bool):
    return 0.0
  try:
    fval = float(value)
    return fval if math.isfinite(fval) else 0.0
  except (TypeError, ValueError, OverflowError):
    return 0.0


def main(cfg: dict[str, Any], host_globals: dict[str, Any]) -> None:
  """Renders multiview, section-cut, isometric, and optional CAE PNGs."""
  from PIL import Image
  from PIL import ImageDraw

  out_dir = str(cfg["rem_dir"])
  target_doc = str(cfg["target_doc"] or "")
  keep_sim = bool(cfg["keep_simulation_plot"])
  views_json = str(cfg["views_json"] or "")
  section_axis = str(cfg["section_axis"] or "").strip().upper()
  safe_offset_mm = _bb_float(cfg["safe_offset_mm"])
  remote_iso = str(cfg["remote_iso"])
  remote_6angle = str(cfg["remote_6angle"])
  remote_section = str(cfg["remote_section"])
  remote_cae = str(cfg["remote_cae"])

  sw_app = host_globals["sw_app"]
  val = host_globals["val"]
  capture_sw_window_pil = host_globals["capture_sw_window_pil"]
  sw_get_exact_bounding_box = host_globals["sw_get_exact_bounding_box"]

  os.makedirs(out_dir, exist_ok=True)
  sw_activate_doc = host_globals.get("sw_activate_doc")
  if target_doc and callable(sw_activate_doc):
    act_r = sw_activate_doc(target_doc, open_if_needed=True, sw_app=sw_app)
    if isinstance(act_r, dict) and not act_r.get("activated", False):
      raise RuntimeError(
          f"Could not activate target_doc {target_doc!r}: {act_r}"
      )

  doc = sw_app.ActiveDoc
  if doc is None:
    raise RuntimeError("No active SolidWorks document to render.")
  rendered_doc_title = str(val(doc, "GetTitle") or "").strip()
  rendered_doc_path = str(val(doc, "GetPathName") or "").strip()

  try:
    v_mgr = doc.ModelViewManager
    v_mgr = v_mgr() if callable(v_mgr) else v_mgr
    if v_mgr is not None:
      rsv = getattr(v_mgr, "RemoveSectionView", None)
      if callable(rsv):
        rsv()
      if not keep_sim:
        amt = getattr(v_mgr, "ActivateModelTab", None)
        if callable(amt):
          amt()
  except Exception:
    pass

  is_live_user_attach = (
      int(host_globals.get("_GEMCAD_ATTACHED_PID", 0) or 0) > 0
  )
  saved_user_cam = None
  if is_live_user_attach:
    try:
      av = doc.ActiveView
      av = av() if callable(av) else av
      if av is not None:
        saved_user_cam = (
            getattr(av, "Orientation3", None),
            getattr(av, "Scale2", None),
            getattr(av, "Translation3", None),
        )
    except Exception:
      saved_user_cam = None

  blank_all_sketches = host_globals.get("blank_all_sketches")
  if not keep_sim and not is_live_user_attach and callable(blank_all_sketches):
    try:
      blank_all_sketches(doc)
    except Exception:
      pass

  default_views: list[dict[str, Any]] = [
      {"named_view": "*Front", "view_id": 1, "label": "Front"},
      {"named_view": "*Top", "view_id": 5, "label": "Top"},
      {"named_view": "*Right", "view_id": 4, "label": "Right"},
      {"named_view": "*Left", "view_id": 3, "label": "Left"},
      {"named_view": "*Back", "view_id": 2, "label": "Back"},
      {"named_view": "*Isometric", "view_id": 7, "label": "Isometric"},
  ]
  std_lookup = {
      "front": ("*Front", 1, "Front"),
      "*front": ("*Front", 1, "Front"),
      "back": ("*Back", 2, "Back"),
      "*back": ("*Back", 2, "Back"),
      "left": ("*Left", 3, "Left"),
      "*left": ("*Left", 3, "Left"),
      "right": ("*Right", 4, "Right"),
      "*right": ("*Right", 4, "Right"),
      "top": ("*Top", 5, "Top"),
      "*top": ("*Top", 5, "Top"),
      "bottom": ("*Bottom", 6, "Bottom"),
      "*bottom": ("*Bottom", 6, "Bottom"),
      "isometric": ("*Isometric", 7, "Isometric"),
      "*isometric": ("*Isometric", 7, "Isometric"),
      "iso": ("*Isometric", 7, "Isometric"),
      "trimetric": ("*Trimetric", 8, "Trimetric"),
      "*trimetric": ("*Trimetric", 8, "Trimetric"),
      "dimetric": ("*Dimetric", 9, "Dimetric"),
      "*dimetric": ("*Dimetric", 9, "Dimetric"),
  }
  view_specs = default_views
  vj_raw = views_json.strip()
  if vj_raw:
    try:
      parsed_vj = json.loads(vj_raw)
      if isinstance(parsed_vj, list) and parsed_vj:
        custom_specs: list[dict[str, Any]] = []
        for it in parsed_vj:
          if isinstance(it, str):
            vn, vid, vlbl = std_lookup.get(
                it.strip().lower(), (it.strip(), -1, it.strip())
            )
            custom_specs.append(
                {"named_view": vn, "view_id": vid, "label": vlbl}
            )
          elif isinstance(it, dict):
            nv_s = str(it.get("named_view") or "").strip()
            vn, vid, vlbl = std_lookup.get(
                nv_s.lower(),
                (nv_s, int(it.get("view_id", -1)), nv_s or "Custom"),
            )
            custom_specs.append({
                "named_view": vn,
                "view_id": vid,
                "rotate_xy_deg": it.get("rotate_xy_deg"),
                "zoom_box_mm": it.get("zoom_box_mm"),
                "label": str(it.get("label") or vlbl or "Custom"),
            })
        if custom_specs:
          view_specs = custom_specs
    except Exception:
      pass

  sw_navigate_viewport = host_globals.get("sw_navigate_viewport")
  captured_tiles: list[tuple[str, Any]] = []
  for vs in view_specs:
    try:
      if vs.get("named_view"):
        doc.ShowNamedView2(vs["named_view"], int(vs.get("view_id", -1)))
      doc.ViewZoomtofit2()
      if vs.get("rotate_xy_deg") and callable(sw_navigate_viewport):
        sw_navigate_viewport(
            rotate_xy_deg=vs.get("rotate_xy_deg"),
            zoom_box_mm=vs.get("zoom_box_mm"),
            doc=doc,
            sw_app=sw_app,
        )
      elif vs.get("zoom_box_mm") and callable(sw_navigate_viewport):
        sw_navigate_viewport(
            zoom_box_mm=vs.get("zoom_box_mm"), doc=doc, sw_app=sw_app
        )
      doc.GraphicsRedraw2()
      time.sleep(0.08)
    except Exception:
      pass
    captured_tiles.append(
        (str(vs.get("label") or "View"), capture_sw_window_pil())
    )

  captured_tiles[-1][1].save(remote_iso, "PNG")
  tile_w, tile_h = 640, 420
  n_cols = min(3, max(1, len(captured_tiles)))
  n_rows = max(1, (len(captured_tiles) + n_cols - 1) // n_cols)
  sheet = Image.new("RGB", (tile_w * n_cols, tile_h * n_rows), (245, 247, 250))
  draw = ImageDraw.Draw(sheet)
  for idx, (label, im_v) in enumerate(captured_tiles):
    col, row = idx % n_cols, idx // n_cols
    x0, y0 = col * tile_w, row * tile_h
    sheet.paste(
        im_v.resize((tile_w, tile_h), Image.Resampling.LANCZOS), (x0, y0)
    )
    draw.rectangle([x0 + 8, y0 + 8, x0 + 220, y0 + 34], fill=(20, 28, 40))
    draw.text((x0 + 16, y0 + 14), label[:28], fill=(255, 255, 255))
  sheet.save(remote_6angle, "PNG")

  bb = sw_get_exact_bounding_box(doc) or {}
  xmid_mm = 0.5 * (_bb_float(bb.get("xmin_mm")) + _bb_float(bb.get("xmax_mm")))
  ymid_mm = 0.5 * (_bb_float(bb.get("ymin_mm")) + _bb_float(bb.get("ymax_mm")))
  zmid_mm = 0.5 * (_bb_float(bb.get("zmin_mm")) + _bb_float(bb.get("zmax_mm")))
  if abs(safe_offset_mm) > 1e-6:
    if section_axis == "X":
      xmid_mm = safe_offset_mm
    elif section_axis == "Y":
      ymid_mm = safe_offset_mm
    elif section_axis == "Z":
      zmid_mm = safe_offset_mm

  section_specs = [
      (
          "Right Plane",
          xmid_mm / 1000.0,
          "*Right",
          4,
          f"X-Mid ({xmid_mm:.1f}mm)",
      ),
      ("Top Plane", ymid_mm / 1000.0, "*Front", 1, f"Y-Mid ({ymid_mm:.1f}mm)"),
      ("Front Plane", zmid_mm / 1000.0, "*Top", 5, f"Z-Mid ({zmid_mm:.1f}mm)"),
  ]
  sec_iso_tiles: list[tuple[str, Any]] = []
  sec_norm_tiles: list[tuple[str, Any]] = []
  v_mgr = doc.ModelViewManager
  v_mgr = v_mgr() if callable(v_mgr) else v_mgr
  for plane_name, off_m, norm_name, norm_id, lbl in section_specs:
    try:
      rsv = getattr(v_mgr, "RemoveSectionView", None)
      if callable(rsv):
        rsv()
    except Exception:
      pass
    try:
      doc.ClearSelection2(True)
      doc.Extension.SelectByID2(plane_name, "PLANE", 0, 0, 0, False, 0, None, 0)
      sv_data = v_mgr.CreateSectionViewData()
      sv_data.FirstOffset = float(off_m)
      sv_data.ShowSectionCap = True
      sv_data.KeepCapColor = not keep_sim
      v_mgr.CreateSectionView(sv_data)
      doc.ClearSelection2(True)
    except Exception:
      pass
    try:
      doc.ShowNamedView2("*Isometric", 7)
      doc.ViewZoomtofit2()
      doc.GraphicsRedraw2()
      time.sleep(0.08)
    except Exception:
      pass
    sec_iso_tiles.append((lbl + " Iso Cutaway", capture_sw_window_pil()))
    try:
      doc.ShowNamedView2(norm_name, norm_id)
      doc.ViewZoomtofit2()
      doc.GraphicsRedraw2()
      time.sleep(0.08)
    except Exception:
      pass
    sec_norm_tiles.append((lbl + " Normal View", capture_sw_window_pil()))
    try:
      rsv = getattr(v_mgr, "RemoveSectionView", None)
      if callable(rsv):
        rsv()
    except Exception:
      pass

  sec_sheet = Image.new("RGB", (tile_w * 3, tile_h * 2), (245, 247, 250))
  sec_draw = ImageDraw.Draw(sec_sheet)
  for idx, (label, im_v) in enumerate(sec_iso_tiles + sec_norm_tiles):
    col, row = idx % 3, idx // 3
    x0, y0 = col * tile_w, row * tile_h
    sec_sheet.paste(
        im_v.resize((tile_w, tile_h), Image.Resampling.LANCZOS), (x0, y0)
    )
    sec_draw.rectangle([x0 + 8, y0 + 8, x0 + 310, y0 + 34], fill=(20, 28, 40))
    sec_draw.text((x0 + 16, y0 + 14), label, fill=(255, 255, 255))
  sec_sheet.save(remote_section, "PNG")

  cae_saved = False
  try:
    doc.ShowNamedView2("*Isometric", 7)
    doc.ViewZoomtofit2()
    doc.GraphicsRedraw2()
    if keep_sim:
      time.sleep(0.08)
      capture_sw_window_pil().save(remote_cae, "PNG")
      cae_saved = True
    if saved_user_cam is not None:
      av2 = doc.ActiveView
      av2 = av2() if callable(av2) else av2
      if av2 is not None:
        if saved_user_cam[0] is not None:
          av2.Orientation3 = saved_user_cam[0]
        if saved_user_cam[1] is not None:
          av2.Scale2 = saved_user_cam[1]
        if saved_user_cam[2] is not None:
          av2.Translation3 = saved_user_cam[2]
        doc.GraphicsRedraw2()
  except Exception:
    pass

  host_globals["result"] = {
      "status": "ok",
      "remote_cae": remote_cae if cae_saved else "",
      "rendered_doc_title": rendered_doc_title,
      "rendered_doc_path": rendered_doc_path,
  }
