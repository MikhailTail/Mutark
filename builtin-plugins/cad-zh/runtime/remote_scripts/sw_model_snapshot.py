"""SolidWorks active-document SQLite Model DB snapshot extractor."""

# pylint: disable=broad-exception-caught

from __future__ import annotations

from typing import Any


def main(cfg: dict[str, Any], host_globals: dict[str, Any]) -> None:
  """Extracts SolidWorks mass, bbox, parameters, components, and analytic faces."""
  sw_app = host_globals["sw_app"]
  comp_flt = str(cfg["comp_flt"] or "")
  eff_detail = str(cfg["eff_detail"] or "auto")
  eff_max_faces = int(cfg["eff_max_faces"])

  doc = sw_app.ActiveDoc
  if doc is None:
    open_docs = 0
    try:
      gd = sw_app.GetDocumentCount
      open_docs = int(gd() if callable(gd) else gd or 0)
    except Exception:
      open_docs = 0
    host_globals["result"] = {
        "no_active_doc": True,
        "open_doc_count": open_docs,
        "error_code": "no_active_document",
        "error": "No active SolidWorks document for model DB snapshot.",
    }
    return
  dt_fn = doc.GetType
  dtype = int(dt_fn() if callable(dt_fn) else dt_fn)
  doc_path = ""
  try:
    gp = doc.GetPathName
    doc_path = str(gp() if callable(gp) else gp or "")
  except Exception:
    doc_path = ""

  is_summary = eff_detail == "summary"
  try:
    ft_audit = (
        host_globals["sw_rebuild_and_audit_feature_tree"](
            doc, force_rebuild=False
        )
        or {}
    )
  except TypeError:
    ft_audit = host_globals["sw_rebuild_and_audit_feature_tree"](doc) or {}
  try:
    mass_info = (
        host_globals["sw_inspect_mass_and_inertia"](
            doc, fast_audit=(is_summary and dtype == 2)
        )
        or {}
    )
  except TypeError:
    mass_info = host_globals["sw_inspect_mass_and_inertia"](doc) or {}
  bbox_info = None
  if isinstance(mass_info, dict) and isinstance(mass_info.get("bbox_mm"), dict):
    bbox_info = mass_info.get("bbox_mm") or None
  if not bbox_info:
    try:
      bbox_info = (
          host_globals["sw_get_exact_bounding_box"](
              doc, fast_assembly_box=(is_summary and dtype == 2)
          )
          or {}
      )
    except TypeError:
      bbox_info = host_globals["sw_get_exact_bounding_box"](doc) or {}
  params_raw = host_globals["sw_get_parameters"](doc) or {}
  if is_summary:
    cyl_info = {}
  else:
    cyl_info = (
        host_globals["sw_inspect_cylindrical_bores_and_holes"](
            doc, component_name=comp_flt
        )
        or {}
    )

  comps_out: list[dict[str, Any]] = []
  if dtype == 2:
    try:
      raw_comps = doc.GetComponents(False) or ()
      for idx_c, cmp in enumerate(raw_comps[:500]):
        cname = str(getattr(cmp, "Name2", "") or f"comp_{idx_c}")
        supp = 0
        try:
          gs = cmp.GetSuppression2
          supp = int(gs() if callable(gs) else gs)
        except Exception:
          supp = 2
        if supp in (1, 4):
          load_st = "lightweight"
        elif supp in (2, 3):
          load_st = "full"
        else:
          load_st = "partial"
        cpath = ""
        try:
          gp2 = cmp.GetPathName
          cpath = str(gp2() if callable(gp2) else gp2 or "")
        except Exception:
          cpath = ""
        comps_out.append({
            "comp_id": cname,
            "name": cname,
            "native_id": cname,
            "part_path": cpath,
            "suppressed": supp == 0,
            "load_state": load_st,
            "coord_frame": "world_asm",
        })
    except Exception:
      pass

  faces_out: list[dict[str, Any]] = []
  want_faces = eff_detail in ("auto", "faces")
  query_brep_fn = host_globals.get("query_brep_entities")
  if want_faces and callable(query_brep_fn):
    try:
      for stype in ("plane", "cylinder", "cone", "sphere", "torus"):
        if len(faces_out) >= eff_max_faces:
          break
        ents = (
            query_brep_fn(
                doc, kind="face", surface_type=stype, component_name=comp_flt
            )
            or ()
        )
        for idx_f, ent in enumerate(ents):
          if len(faces_out) >= eff_max_faces:
            break
          if isinstance(ent, dict):
            faces_out.append({
                "face_id": str(ent.get("face_id") or f"sw_{stype}_{idx_f}"),
                "comp_id": str(ent.get("component_name") or ""),
                "surf_type": stype,
                "coord_frame": "world_asm" if dtype == 2 else "part_local",
                "area_mm2": ent.get("area_mm2"),
                "origin_mm": ent.get("center_mm") or ent.get("origin_mm"),
                "axis": ent.get("axis") or ent.get("normal"),
                "radius_mm": ent.get("radius_mm"),
                "diameter_mm": ent.get("diameter_mm"),
                "bounding_box_mm": ent.get("bounding_box_mm"),
                "extra": ent,
            })
    except Exception:
      pass

  host_globals["result"] = {
      "doc_path": doc_path,
      "doc_type": "assembly" if dtype == 2 else "part",
      "feature_tree_audit": ft_audit,
      "mass_and_inertia": mass_info,
      "bounding_box": bbox_info,
      "parameters": params_raw,
      "cylindrical_bores_and_holes": cyl_info,
      "components": comps_out,
      "faces": faces_out,
  }
