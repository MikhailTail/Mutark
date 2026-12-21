"""Standalone OpenCASCADE STEP snapshot extractor for `model_db.py`.

Loaded and parameterized by `model_db.extract_step_to_snapshot` via
`script_loader.render_python_script(..., preamble_sources=[
occt_cache.OCCT_CACHE_AND_BBOX_HELPERS_SRC])`.
"""

# pylint: disable=g-import-not-at-top,import-outside-toplevel,broad-exception-caught

from __future__ import annotations

import json
import os
import sys
import time
from typing import Any


def main(cfg: dict[str, Any]) -> None:
  """Extracts bodies, analytic faces, and metadata from a STEP file to stdout."""
  from OCP.BRepAdaptor import BRepAdaptor_Surface
  from OCP.BRepGProp import BRepGProp
  from OCP.GeomAbs import GeomAbs_BSplineSurface
  from OCP.GeomAbs import GeomAbs_Cone
  from OCP.GeomAbs import GeomAbs_Cylinder
  from OCP.GeomAbs import GeomAbs_Plane
  from OCP.GeomAbs import GeomAbs_Sphere
  from OCP.GeomAbs import GeomAbs_Torus
  from OCP.GProp import GProp_GProps
  from OCP.TopAbs import TopAbs_EDGE
  from OCP.TopAbs import TopAbs_FACE
  from OCP.TopAbs import TopAbs_SHELL
  from OCP.TopAbs import TopAbs_SOLID
  from OCP.TopExp import TopExp
  from OCP.TopExp import TopExp_Explorer
  from OCP.TopoDS import TopoDS
  from OCP.TopTools import TopTools_IndexedMapOfShape

  t_start = time.monotonic()
  step_file = str(cfg["step_file"])
  cache_dir = str(cfg["cache_dir"])
  req_detail = str(cfg["req_detail"])
  comp_flt = str(cfg["comp_flt"])
  max_faces = int(cfg["max_faces"])
  soft_budget_s = float(cfg["soft_budget_s"])
  skip_xcaf = bool(cfg.get("skip_xcaf", False))

  load_step_cached = globals()["_occt_load_or_read_step_cached"]
  tight_bbox_fn = globals()["_occt_tight_bbox"]
  box_bounds_fn = globals()["occt_box_bounds"]
  phase_path = str(cfg.get("phase_path") or "")

  def _write_phase(
      phase_name: str, extra: dict[str, Any] | None = None
  ) -> None:
    if not phase_path:
      return
    try:
      rec: dict[str, Any] = {
          "phase": phase_name,
          "elapsed_s": round(time.monotonic() - t_start, 3),
      }
      if extra:
        rec.update(extra)
      with open(phase_path, "w", encoding="utf-8") as pf:
        json.dump(rec, pf)
    except (OSError, TypeError, ValueError) as exc:
      sys.stderr.write(
          f"[occt_model_db_driver] phase write failed ({phase_name}): {exc}\n"
      )

  _write_phase("loading_step_non_xcaf" if skip_xcaf else "loading_step")
  xcaf_components: list[dict[str, Any]] = []
  xcaf_body_comp_ids: list[str] = []
  try:
    shape, cached_names, cached_flags, _ = load_step_cached(
        step_file,
        cache_dir,
        include_shells=True,
        soft_budget_s=soft_budget_s,
        components_out=xcaf_components,
        body_comp_ids_out=xcaf_body_comp_ids,
        skip_xcaf=skip_xcaf,
    )
  except TypeError:
    try:
      shape, cached_names, cached_flags, _ = load_step_cached(
          step_file,
          cache_dir,
          include_shells=True,
          soft_budget_s=soft_budget_s,
          components_out=xcaf_components,
          body_comp_ids_out=xcaf_body_comp_ids,
      )
    except TypeError:
      shape, cached_names, cached_flags, _ = load_step_cached(
          step_file, cache_dir, include_shells=True, soft_budget_s=soft_budget_s
      )
  named_solids: list[tuple[str, Any, bool]] = []
  body_comp_ids: list[str] = []
  if shape is not None and not shape.IsNull():
    solids_raw = []
    exp_s = TopExp_Explorer(shape, TopAbs_SOLID)
    while exp_s.More():
      solids_raw.append(TopoDS.Solid_s(exp_s.Current()))
      exp_s.Next()
    shells_raw = []
    if not solids_raw:
      exp_sh = TopExp_Explorer(shape, TopAbs_SHELL)
      while exp_sh.More():
        shells_raw.append(TopoDS.Shell_s(exp_sh.Current()))
        exp_sh.Next()
    if solids_raw:
      solid_name_list = (
          [nm for nm, flg in zip(cached_names, cached_flags) if flg]
          if len(cached_flags) == len(cached_names)
          else list(cached_names)
      )
      solid_cid_list = (
          [cid for cid, flg in zip(xcaf_body_comp_ids, cached_flags) if flg]
          if len(xcaf_body_comp_ids) == len(cached_flags)
          else list(xcaf_body_comp_ids)
      )
      for idx, s_obj in enumerate(solids_raw):
        nm = (
            solid_name_list[idx]
            if idx < len(solid_name_list)
            else f"Solid_{idx}"
        )
        named_solids.append((nm, s_obj, True))
        body_comp_ids.append(
            solid_cid_list[idx] if idx < len(solid_cid_list) else ""
        )
    elif shells_raw:
      for idx, sh_obj in enumerate(shells_raw):
        nm = cached_names[idx] if idx < len(cached_names) else f"Shell_{idx}"
        named_solids.append((nm, sh_obj, False))
        body_comp_ids.append(
            xcaf_body_comp_ids[idx] if idx < len(xcaf_body_comp_ids) else ""
        )

  components: list[dict[str, Any]] = list(xcaf_components)
  if not components and named_solids:
    for idx, (nm, _, _) in enumerate(named_solids):
      cid = f"step_comp_{idx}"
      components.append({
          "comp_id": cid,
          "parent_id": "",
          "name": nm,
          "part_path": f"/{nm}",
          "coord_frame": "part_local",
          "extra": {"instance_path": nm, "is_assembly": False},
      })
      if idx < len(body_comp_ids) and not body_comp_ids[idx]:
        body_comp_ids[idx] = cid
  comp_path_by_id: dict[str, str] = {
      str(c.get("comp_id") or ""): str(c.get("part_path") or "")
      for c in components
      if isinstance(c, dict) and c.get("comp_id")
  }
  _write_phase(
      "extracting_bodies",
      {"total_solids": len(named_solids), "total_components": len(components)},
  )

  def _bbox(
      s: Any, *, fast: bool = False, face_count: int | None = None
  ) -> list[list[float]]:
    box = tight_bbox_fn(s, face_count=face_count, fast=fast)
    if box.IsVoid():
      return [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0]]
    x0, y0, z0, x1, y1, z1 = box_bounds_fn(box)
    return [
        [round(x0, 4), round(y0, 4), round(z0, 4)],
        [round(x1, 4), round(y1, 4), round(z1, 4)],
    ]

  def _vol_and_area(
      solid: Any, *, fast: bool = False, is_solid: bool = True
  ) -> tuple[Any, Any]:
    vprops = GProp_GProps()
    sprops = GProp_GProps()
    if is_solid:
      if fast:
        try:
          BRepGProp.VolumeProperties_s(solid, vprops, 1e-2)
        except Exception:
          BRepGProp.VolumeProperties_s(solid, vprops)
      else:
        BRepGProp.VolumeProperties_s(solid, vprops)
    if fast:
      try:
        BRepGProp.SurfaceProperties_s(solid, sprops, 1e-2)
      except Exception:
        BRepGProp.SurfaceProperties_s(solid, sprops)
    else:
      BRepGProp.SurfaceProperties_s(solid, sprops)
    return vprops, sprops

  fast_mode = (req_detail == "summary") or (len(named_solids) > 10)
  budget_degraded = False
  summary_fast_mode = False
  filtered_skipped_bodies = 0

  # Pre-compute matching indices so component_filter pushdown skips geometry
  # extraction on non-matching solids and sizes summary_fast_mode accurately.
  matched_indices: set[int] = set()
  for b_idx, (b_name, _, _) in enumerate(named_solids):
    bid = f"step_solid_{b_idx}"
    cid = body_comp_ids[b_idx] if b_idx < len(body_comp_ids) else ""
    cpath = comp_path_by_id.get(cid, "")
    if (
        not comp_flt
        or comp_flt in b_name.lower()
        or comp_flt in bid.lower()
        or (cid and comp_flt in cid.lower())
        or (cpath and comp_flt in cpath.lower())
    ):
      matched_indices.add(b_idx)
    else:
      filtered_skipped_bodies += 1

  active_solid_count = len(matched_indices)
  tight_budget_threshold_s = min(15.0, max(1.0, soft_budget_s * 0.5))

  bodies: list[dict[str, Any]] = []
  faces: list[dict[str, Any]] = []
  total_faces = 0
  matched_faces = 0
  for b_idx, (b_name, solid, is_solid) in enumerate(named_solids):
    if comp_flt and b_idx not in matched_indices:
      continue
    elapsed_now = time.monotonic() - t_start
    remaining_s = soft_budget_s - elapsed_now
    over_budget = remaining_s <= 0.0
    if over_budget:
      budget_degraded = True
    use_summary_fast = req_detail == "summary" and (
        active_solid_count > 500 or remaining_s < tight_budget_threshold_s
    )
    if use_summary_fast:
      summary_fast_mode = True
    face_map = TopTools_IndexedMapOfShape()
    TopExp.MapShapes_s(solid, TopAbs_FACE, face_map)
    f_cnt = int(face_map.Extent())
    edge_map = TopTools_IndexedMapOfShape()
    TopExp.MapShapes_s(solid, TopAbs_EDGE, edge_map)
    e_cnt = int(edge_map.Extent())
    total_faces += f_cnt
    matched_faces += f_cnt
    bid = f"step_solid_{b_idx}"
    cid = body_comp_ids[b_idx] if b_idx < len(body_comp_ids) else ""
    bb_mm = _bbox(
        solid,
        fast=(
            over_budget
            or use_summary_fast
            or (req_detail == "summary" and f_cnt > 200)
        ),
        face_count=f_cnt,
    )
    principal_moments = None
    if over_budget or (use_summary_fast and active_solid_count > 500):
      cm_mm = None
      vol_mm3 = None
      area_mm2 = None
    elif use_summary_fast:
      vprops = GProp_GProps()
      if is_solid:
        try:
          BRepGProp.VolumeProperties_s(solid, vprops, 1e-2)
        except Exception:
          BRepGProp.VolumeProperties_s(solid, vprops)
        cm = vprops.CentreOfMass()
        cm_mm = [round(cm.X(), 4), round(cm.Y(), 4), round(cm.Z(), 4)]
        vol_mm3 = round(float(vprops.Mass()), 4)
      else:
        cm_mm = None
        vol_mm3 = 0.0
      area_mm2 = None
    else:
      vprops, sprops = _vol_and_area(solid, fast=fast_mode, is_solid=is_solid)
      cm = vprops.CentreOfMass() if is_solid else sprops.CentreOfMass()
      cm_mm = [round(cm.X(), 4), round(cm.Y(), 4), round(cm.Z(), 4)]
      vol_mm3 = round(float(vprops.Mass()), 4) if is_solid else 0.0
      area_mm2 = round(float(sprops.Mass()), 4)
      if is_solid:
        try:
          m1, m2, m3 = vprops.PrincipalProperties().Moments()
          principal_moments = sorted(
              [round(float(m1), 4), round(float(m2), 4), round(float(m3), 4)]
          )
        except Exception:
          principal_moments = None
    body_row: dict[str, Any] = {
        "body_id": bid,
        "comp_id": cid,
        "name": b_name,
        "is_solid": bool(is_solid),
        "coord_frame": "part_local",
        "volume_mm3": vol_mm3,
        "area_mm2": area_mm2,
        "centroid_mm": cm_mm,
        "bounding_box_mm": bb_mm,
        "face_count": f_cnt,
        "edge_count": e_cnt,
    }
    if principal_moments is not None:
      body_row["principal_moments"] = principal_moments
    bodies.append(body_row)

  faces_to_extract = matched_faces if comp_flt else total_faces
  want_faces = (
      req_detail != "summary"
      and not budget_degraded
      and faces_to_extract <= max_faces
  )
  detail_level_out = "faces" if want_faces else "summary"
  faces_capped = (req_detail != "summary") and (
      faces_to_extract > max_faces or budget_degraded
  )

  if want_faces:
    f_global = 0
    for b_idx, (_, solid, _) in enumerate(named_solids):
      if b_idx not in matched_indices:
        continue
      if (time.monotonic() - t_start) >= soft_budget_s:
        budget_degraded = True
        faces_capped = True
        break
      bid = f"step_solid_{b_idx}"
      face_map = TopTools_IndexedMapOfShape()
      TopExp.MapShapes_s(solid, TopAbs_FACE, face_map)
      for fi in range(1, face_map.Extent() + 1):
        if (fi & 31) == 0 and (time.monotonic() - t_start) >= soft_budget_s:
          budget_degraded = True
          faces_capped = True
          break
        face = TopoDS.Face_s(face_map.FindKey(fi))
        adapt = BRepAdaptor_Surface(face, True)
        stype_enum = adapt.GetType()
        fprops = GProp_GProps()
        try:
          BRepGProp.SurfaceProperties_s(face, fprops, 1e-2)
        except Exception:
          BRepGProp.SurfaceProperties_s(face, fprops)
        row: dict[str, Any] = {
            "face_id": f"step_face_{f_global}",
            "body_id": bid,
            "coord_frame": "part_local",
            "area_mm2": round(float(fprops.Mass()), 4),
            "bounding_box_mm": _bbox(face, fast=budget_degraded),
        }
        def _pt7(p: Any) -> list[float]:
          return [round(p.X(), 7), round(p.Y(), 7), round(p.Z(), 7)]

        def _dir8(d: Any) -> list[float]:
          return [round(d.X(), 8), round(d.Y(), 8), round(d.Z(), 8)]

        if stype_enum == GeomAbs_Plane:
          pln = adapt.Plane()
          row.update({
              "surf_type": "plane",
              "origin_mm": _pt7(pln.Location()),
              "axis": _dir8(pln.Axis().Direction()),
          })
        elif stype_enum == GeomAbs_Cylinder:
          cyl = adapt.Cylinder()
          r = float(cyl.Radius())
          row.update({
              "surf_type": "cylinder",
              "origin_mm": _pt7(cyl.Location()),
              "axis": _dir8(cyl.Axis().Direction()),
              "radius_mm": round(r, 4),
              "diameter_mm": round(2.0 * r, 4),
          })
        elif stype_enum == GeomAbs_Cone:
          cone = adapt.Cone()
          row.update({
              "surf_type": "cone",
              "origin_mm": _pt7(cone.Location()),
              "axis": _dir8(cone.Axis().Direction()),
              "radius_mm": round(float(cone.RefRadius()), 4),
              "half_angle_rad": round(float(cone.SemiAngle()), 6),
          })
        elif stype_enum == GeomAbs_Sphere:
          sph = adapt.Sphere()
          r = float(sph.Radius())
          row.update({
              "surf_type": "sphere",
              "origin_mm": _pt7(sph.Location()),
              "radius_mm": round(r, 4),
              "diameter_mm": round(2.0 * r, 4),
          })
        elif stype_enum == GeomAbs_Torus:
          tor = adapt.Torus()
          row.update({
              "surf_type": "torus",
              "origin_mm": _pt7(tor.Location()),
              "axis": _dir8(tor.Axis().Direction()),
              "radius_mm": round(float(tor.MinorRadius()), 4),
              "major_radius_mm": round(float(tor.MajorRadius()), 4),
          })
        elif stype_enum == GeomAbs_BSplineSurface:
          row["surf_type"] = "bspline"
        else:
          row["surf_type"] = "other"
        faces.append(row)
        f_global += 1

  _write_phase("writing_snapshot", {"bodies": len(bodies), "faces": len(faces)})
  st = os.stat(step_file)
  native_metadata: dict[str, Any] = {
      "source": "occt_step_extractor",
      "total_solids_in_step": len(named_solids),
      "filtered_skipped_bodies": filtered_skipped_bodies,
      "total_faces": total_faces,
      "faces_capped": faces_capped,
      "budget_degraded": budget_degraded,
      "summary_fast_mode": summary_fast_mode,
      "fast_mode": fast_mode,
      "component_filter": comp_flt,
  }
  if skip_xcaf:
    native_metadata["xcaf_fallback_used"] = True
    native_metadata["xcaf_names_unavailable"] = True
  snapshot_obj = {
      "doc_path": step_file,
      "doc_type": "step",
      "domain": "mcad",
      "units": "mm",
      "coord_frame": "part_local",
      "source_fingerprint": f"{st.st_size}:{int(st.st_mtime_ns)}",
      "detail_level": detail_level_out,
      "components": components,
      "bodies": bodies,
      "faces": faces,
      "native_metadata": native_metadata,
  }
  out_json_path = str(cfg.get("out_json") or "")
  if out_json_path:
    tmp_out = f"{out_json_path}.{os.getpid()}.tmp"
    with open(tmp_out, "w", encoding="utf-8") as wf:
      json.dump(snapshot_obj, wf)
    os.replace(tmp_out, out_json_path)
  else:
    print(json.dumps(snapshot_obj))
