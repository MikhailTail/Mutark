"""Standalone OpenCASCADE STEP-check driver executed in the OCCT venv.

Loaded and parameterized by `step_checker._build_occt_step_check_script` via
`script_loader.render_python_script(..., preamble_sources=[audit_src,
occt_cache.OCCT_CACHE_AND_BBOX_HELPERS_SRC])`.
"""

# pylint: disable=g-import-not-at-top,import-outside-toplevel,broad-exception-caught

from __future__ import annotations

import json
import math
import os
import time
from typing import Any


def _write_checkpoint(out_json: str, payload_obj: dict[str, Any]) -> None:
  """Atomically writes a progress checkpoint JSON file."""
  tmp_out = out_json + ".tmp"
  try:
    with open(tmp_out, "w", encoding="utf-8") as out_f:
      json.dump(payload_obj, out_f)
    os.replace(tmp_out, out_json)
  except Exception:
    pass


def _resolve_solid_idx(
    ref_val: Any, solids: list[Any], solid_names: list[str]
) -> list[int]:
  """Resolves an integer index or name (exact match first, then substring)."""
  if isinstance(ref_val, int):
    if 0 <= ref_val < len(solids):
      return [ref_val]
    return []
  needle = str(ref_val or "").strip().lower()
  if not needle:
    return []
  exact_hits: list[int] = []
  sub_hits: list[int] = []
  for idx in range(len(solids)):
    nm = solid_names[idx] if idx < len(solid_names) else f"solid_{idx}"
    nm_low = str(nm).strip().lower()
    if nm_low == needle:
      exact_hits.append(idx)
    elif needle in nm_low:
      sub_hits.append(idx)
  return exact_hits if exact_hits else sub_hits


def _proj_aabb(
    bb: tuple[float, float, float, float, float, float],
    ax: float,
    ay: float,
    az: float,
) -> tuple[float, float]:
  """Projects the 8 corners of an AABB onto axis `(ax, ay, az)`."""
  xs = (bb[0], bb[3])
  ys = (bb[1], bb[4])
  zs = (bb[2], bb[5])
  vals: list[float] = []
  for x in xs:
    for y in ys:
      for z in zs:
        vals.append(x * ax + y * ay + z * az)
  return min(vals), max(vals)


def _aabb_overlaps(
    a: tuple[float, float, float, float, float, float],
    b: tuple[float, float, float, float, float, float],
    pad: float = 1e-4,
) -> bool:
  """Returns True when two 3D AABBs overlap within `pad`."""
  return (
      a[0] <= b[3] + pad
      and a[3] >= b[0] - pad
      and a[1] <= b[4] + pad
      and a[4] >= b[1] - pad
      and a[2] <= b[5] + pad
      and a[5] >= b[2] - pad
  )


def _extract_sheet_metal_bends(s_obj: Any) -> dict[str, Any] | None:
  """Extracts sharp-bend count and concave inner bend radii from a solid."""
  try:
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepGProp import BRepGProp
    from OCP.BRepLProp import BRepLProp_SLProps
    from OCP.BRepTools import BRepTools
    from OCP.GeomAbs import GeomAbs_Cylinder
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.GProp import GProp_GProps
    from OCP.TopAbs import TopAbs_EDGE
    from OCP.TopAbs import TopAbs_FACE
    from OCP.TopAbs import TopAbs_REVERSED
    from OCP.TopExp import TopExp
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS
    from OCP.TopTools import TopTools_IndexedDataMapOfShapeListOfShape

    sharp_bends = 0
    concave_bend_radii: list[float] = []

    emap = TopTools_IndexedDataMapOfShapeListOfShape()
    TopExp.MapShapesAndAncestors_s(s_obj, TopAbs_EDGE, TopAbs_FACE, emap)

    def _plane_normal_centroid(f_obj: Any):
      surf = BRepAdaptor_Surface(f_obj)
      if surf.GetType() != GeomAbs_Plane:
        return None, None
      d = surf.Plane().Axis().Direction()
      nx, ny, nz = float(d.X()), float(d.Y()), float(d.Z())
      if f_obj.Orientation() == TopAbs_REVERSED:
        nx, ny, nz = -nx, -ny, -nz
      sp = GProp_GProps()
      BRepGProp.SurfaceProperties_s(f_obj, sp)
      cm = sp.CentreOfMass()
      return (nx, ny, nz), (float(cm.X()), float(cm.Y()), float(cm.Z()))

    for ei in range(1, emap.Extent() + 1):
      edge = TopoDS.Edge_s(emap.FindKey(ei))
      flist = emap.FindFromIndex(ei)
      if flist.Extent() != 2:
        continue
      f1 = TopoDS.Face_s(flist.First())
      f2 = TopoDS.Face_s(flist.Last())
      n1, c1 = _plane_normal_centroid(f1)
      n2, c2 = _plane_normal_centroid(f2)
      if n1 is None or n2 is None:
        continue
      dot = n1[0] * n2[0] + n1[1] * n2[1] + n1[2] * n2[2]
      if abs(dot) > 0.966:
        continue
      curv = BRepAdaptor_Curve(edge)
      u_mid = 0.5 * (curv.FirstParameter() + curv.LastParameter())
      mp = curv.Value(u_mid)
      mx, my, mz = float(mp.X()), float(mp.Y()), float(mp.Z())
      p1 = (c2[0] - mx) * n1[0] + (c2[1] - my) * n1[1] + (c2[2] - mz) * n1[2]
      p2 = (c1[0] - mx) * n2[0] + (c1[1] - my) * n2[1] + (c1[2] - mz) * n2[2]
      if p1 > 1e-4 and p2 > 1e-4:
        sharp_bends += 1

    exp_cf = TopExp_Explorer(s_obj, TopAbs_FACE)
    while exp_cf.More():
      cf = TopoDS.Face_s(exp_cf.Current())
      csurf = BRepAdaptor_Surface(cf)
      if csurf.GetType() == GeomAbs_Cylinder:
        umin, umax, vmin, vmax = BRepTools.UVBounds_s(cf)
        sweep = abs(float(umax) - float(umin))
        if math.radians(15.0) < sweep < math.radians(240.0):
          cyl = csurf.Cylinder()
          rad = float(cyl.Radius())
          props = BRepLProp_SLProps(
              csurf, 0.5 * (umin + umax), 0.5 * (vmin + vmax), 1, 1e-6
          )
          if props.IsNormalDefined():
            pn = props.Normal()
            nx, ny, nz = float(pn.X()), float(pn.Y()), float(pn.Z())
            if cf.Orientation() == TopAbs_REVERSED:
              nx, ny, nz = -nx, -ny, -nz
            pt = props.Value()
            ax_loc = cyl.Axis().Location()
            ax_dir = cyl.Axis().Direction()
            dx = float(pt.X()) - float(ax_loc.X())
            dy = float(pt.Y()) - float(ax_loc.Y())
            dz = float(pt.Z()) - float(ax_loc.Z())
            proj = (
                dx * float(ax_dir.X())
                + dy * float(ax_dir.Y())
                + dz * float(ax_dir.Z())
            )
            rx = dx - proj * float(ax_dir.X())
            ry = dy - proj * float(ax_dir.Y())
            rz = dz - proj * float(ax_dir.Z())
            # Concave cylinder: outward normal points toward the axis.
            if (nx * rx + ny * ry + nz * rz) < 0.0:
              concave_bend_radii.append(round(rad, 4))
      exp_cf.Next()

    return {
        "sharp_bend_count": sharp_bends,
        "concave_bend_radii_mm": sorted(concave_bend_radii),
        "min_inner_bend_radius_mm": (
            min(concave_bend_radii) if concave_bend_radii else None
        ),
    }
  except Exception:
    return None


def _run_insertion_path_checks(
    insertion_specs: list[dict[str, Any]],
    solids: list[Any],
    solid_names: list[str],
    solid_aabbs: list[tuple[float, float, float, float, float, float] | None],
    *,
    insertion_tol: float,
    deadline: float,
) -> list[dict[str, Any]]:
  """Sweeps target solids along insertion axes to catch undercut collisions."""
  results: list[dict[str, Any]] = []
  if not insertion_specs or not solids:
    return results

  from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
  from OCP.BRepBuilderAPI import BRepBuilderAPI_Transform
  from OCP.BRepGProp import BRepGProp
  from OCP.gp import gp_Trsf
  from OCP.gp import gp_Vec
  from OCP.GProp import GProp_GProps

  for spec in insertion_specs:
    s_matches = _resolve_solid_idx(spec["solid"], solids, solid_names)
    ax, ay, az = spec["axis"]
    if not s_matches:
      results.append({
          "solid_ref": spec["solid"],
          "axis": spec["axis"],
          "axis_label": spec.get("axis_label", ""),
          "resolved": False,
          "blocked": False,
          "error": f"No solid matched {spec['solid']!r}.",
      })
      continue
    s_idx = s_matches[0]
    s_name = (
        solid_names[s_idx] if s_idx < len(solid_names) else f"solid_{s_idx}"
    )
    s_bb = solid_aabbs[s_idx] if s_idx < len(solid_aabbs) else None
    if s_bb is None:
      results.append({
          "solid_ref": spec["solid"],
          "solid_index": s_idx,
          "solid_name": s_name,
          "axis": spec["axis"],
          "axis_label": spec.get("axis_label", ""),
          "resolved": True,
          "blocked": False,
          "error": "Target solid has empty bounding box.",
      })
      continue
    raw_against = spec.get("against") or []
    if raw_against:
      obs_set: set[int] = set()
      for aref in raw_against:
        for oid in _resolve_solid_idx(aref, solids, solid_names):
          if oid != s_idx:
            obs_set.add(oid)
      obs_indices = sorted(obs_set)
      if not obs_indices:
        results.append({
            "solid_ref": spec["solid"],
            "solid_index": s_idx,
            "solid_name": s_name,
            "axis": spec["axis"],
            "axis_label": spec.get("axis_label", ""),
            "resolved": False,
            "blocked": False,
            "error": f"No obstacle solids matched against={raw_against!r}.",
        })
        continue
    else:
      obs_indices = [j for j in range(len(solids)) if j != s_idx]

    s_min_p, _ = _proj_aabb(s_bb, ax, ay, az)
    max_obs_p = s_min_p
    for oid in obs_indices:
      obb = solid_aabbs[oid] if oid < len(solid_aabbs) else None
      if obb is not None:
        _, o_max = _proj_aabb(obb, ax, ay, az)
        if o_max > max_obs_p:
          max_obs_p = o_max
    auto_travel = max(0.0, max_obs_p - s_min_p + 1.0)
    req_travel = spec.get("max_travel_mm")
    travel_mm = float(req_travel) if req_travel is not None else auto_travel
    steps = int(spec.get("steps") or 16)
    blocked = False
    partial = False
    bool_error = ""
    first_blocked_mm = None
    max_overlap_mm3 = 0.0
    hits: list[dict[str, Any]] = []
    steps_checked = 0

    if travel_mm > 1e-6 and obs_indices:
      for st_i in range(1, steps + 1):
        if time.monotonic() >= deadline:
          partial = True
          break
        t_mm = travel_mm * st_i / float(steps)
        dx = ax * t_mm
        dy = ay * t_mm
        dz = az * t_mm
        shifted_bb = (
            s_bb[0] + dx,
            s_bb[1] + dy,
            s_bb[2] + dz,
            s_bb[3] + dx,
            s_bb[4] + dy,
            s_bb[5] + dz,
        )
        cand_obs = [
            oid
            for oid in obs_indices
            if oid < len(solid_aabbs)
            and solid_aabbs[oid] is not None
            and _aabb_overlaps(shifted_bb, solid_aabbs[oid])
        ]
        steps_checked += 1
        if not cand_obs:
          continue
        trsf = gp_Trsf()
        trsf.SetTranslation(gp_Vec(dx, dy, dz))
        moved = BRepBuilderAPI_Transform(solids[s_idx], trsf, False).Shape()
        step_blocked = False
        for oid in cand_obs:
          if time.monotonic() >= deadline:
            partial = True
            break
          try:
            common = BRepAlgoAPI_Common(moved, solids[oid])
            common.Build()
            has_err = (
                bool(common.HasErrors())
                if hasattr(common, "HasErrors")
                else False
            )
            if not common.IsDone() or has_err:
              bool_error = (
                  f"BRepAlgoAPI_Common failed at travel {round(t_mm, 4)} mm"
                  f" against obstacle solid {oid}."
              )
              break
            cgp = GProp_GProps()
            BRepGProp.VolumeProperties_s(common.Shape(), cgp)
            ovol = abs(float(cgp.Mass()))
          except Exception as exc:
            bool_error = (
                f"BRepAlgoAPI_Common raised at travel {round(t_mm, 4)} mm"
                f" against obstacle solid {oid}: {exc}"
            )
            break
          if ovol > insertion_tol:
            step_blocked = True
            blocked = True
            if first_blocked_mm is None:
              first_blocked_mm = round(t_mm, 4)
            if ovol > max_overlap_mm3:
              max_overlap_mm3 = ovol
            oname = (
                solid_names[oid] if oid < len(solid_names) else f"solid_{oid}"
            )
            hits.append({
                "travel_mm": round(t_mm, 4),
                "obstacle_index": oid,
                "obstacle_name": oname,
                "overlap_volume_mm3": round(ovol, 4),
            })
        if step_blocked or partial or bool_error:
          break

    ins_rec: dict[str, Any] = {
        "solid_ref": spec["solid"],
        "solid_index": s_idx,
        "solid_name": s_name,
        "axis": spec["axis"],
        "axis_label": spec.get("axis_label", ""),
        "resolved": True,
        "obstacle_count": len(obs_indices),
        "travel_mm": round(travel_mm, 4),
        "steps_requested": steps,
        "steps_checked": steps_checked,
        "blocked": blocked,
        "partial": partial,
        "first_blocked_travel_mm": first_blocked_mm,
        "max_overlap_volume_mm3": round(max_overlap_mm3, 4),
        "blocking_hits": hits[:10],
    }
    if bool_error:
      ins_rec["error"] = bool_error
    results.append(ins_rec)

  return results


def main(cfg: dict[str, Any]) -> None:
  """Runs the OpenCASCADE STEP check and writes the result JSON."""
  t0 = time.monotonic()
  step_path = str(cfg["step_path"])
  cache_dir = str(cfg["cache_dir"])
  out_json = str(cfg["output_json_path"])
  check_validity = bool(cfg["check_solid_validity"])
  inner_budget_s = float(cfg["inner_budget_s"])
  max_reported_solids = int(cfg["max_reported_solids"])
  max_dfm_solids = int(cfg["max_dfm_solids"])
  extract_meshes = bool(cfg["extract_meshes"])
  extract_sheet_metal_bends = bool(cfg["extract_sheet_metal_bends"])
  declared_list = list(cfg["declared"])
  contact_tolerance_mm3 = float(cfg["contact_tolerance_mm3"])
  enc_list = cfg.get("enclosure_solid_indices")
  priority_names_low = list(cfg.get("priority_part_names_low") or [])
  insertion_specs = list(cfg.get("insertion_checks") or [])
  insertion_tol = float(cfg.get("insertion_overlap_tol_mm3") or 0.0)
  deadline = t0 + inner_budget_s

  load_step_cached = globals()["_occt_load_or_read_step_cached"]
  tight_bbox_fn = globals()["_occt_tight_bbox"]
  box_bounds_fn = globals()["occt_box_bounds"]
  audit_interference_fn = globals()["_audit_assembly_interference"]

  from OCP.BRepCheck import BRepCheck_Analyzer
  from OCP.BRepGProp import BRepGProp
  from OCP.GProp import GProp_GProps
  from OCP.TopAbs import TopAbs_SHELL
  from OCP.TopAbs import TopAbs_SOLID
  from OCP.TopExp import TopExp_Explorer
  from OCP.TopoDS import TopoDS

  shape, raw_names, raw_flags, cache_hit = load_step_cached(
      step_path, cache_dir, include_shells=True
  )
  solid_names = (
      [nm for nm, flg in zip(raw_names, raw_flags) if flg]
      if len(raw_flags) == len(raw_names) and any(raw_flags)
      else list(raw_names)
  )

  solids: list[Any] = []
  exp_s = TopExp_Explorer(shape, TopAbs_SOLID)
  while exp_s.More():
    solids.append(exp_s.Current())
    exp_s.Next()

  shell_count = 0
  open_shell_count = 0
  exp_sh = TopExp_Explorer(shape, TopAbs_SHELL)
  while exp_sh.More():
    shell_count += 1
    try:
      sh_obj = TopoDS.Shell_s(exp_sh.Current())
      if not sh_obj.Closed():
        open_shell_count += 1
    except Exception:
      pass
    exp_sh.Next()

  _write_checkpoint(
      out_json,
      {
          "checkpoint_phase": "step_loaded",
          "cache_hit": cache_hit,
          "solid_count": len(solids),
          "shell_count": shell_count,
          "open_shell_count": open_shell_count,
          "solid_names": solid_names[:max_reported_solids],
          "occt_elapsed_s": round(time.monotonic() - t0, 3),
      },
  )

  valid_solid_count = 0
  invalid_solid_indices: list[int] = []
  inverted_solid_indices: list[int] = []
  validity_checked_count = 0
  validity_partial = False
  validity_deadline = min(
      deadline, time.monotonic() + max(1.0, inner_budget_s * 0.35)
  )
  total_volume_mm3 = 0.0
  solid_summaries: list[dict[str, Any]] = []
  solid_volumes: list[float] = []
  solid_aabbs: list[tuple[float, float, float, float, float, float] | None] = []
  overall_min = [float("inf"), float("inf"), float("inf")]
  overall_max = [float("-inf"), float("-inf"), float("-inf")]

  def _counts_summary(
      *, is_partial: bool, include_indices: bool = True
  ) -> dict[str, Any]:
    """Builds shared solid/shell/validity summary fields for checkpoints."""
    summary: dict[str, Any] = {
        "cache_hit": cache_hit,
        "solid_count": len(solids),
        "shell_count": shell_count,
        "open_shell_count": open_shell_count,
        "valid_solid_count": valid_solid_count,
        "invalid_solid_count": len(invalid_solid_indices),
        "validity_checked_count": validity_checked_count,
        "validity_partial": is_partial,
        "total_volume_mm3": round(total_volume_mm3, 4),
        "occt_elapsed_s": round(time.monotonic() - t0, 3),
    }
    if include_indices:
      summary["invalid_solid_indices"] = invalid_solid_indices[:100]
      summary["inverted_solid_indices"] = inverted_solid_indices[:100]
    return summary

  for idx, s_obj in enumerate(solids):
    if time.monotonic() >= deadline:
      validity_partial = True
      break
    gp = GProp_GProps()
    BRepGProp.VolumeProperties_s(s_obj, gp)
    raw_vol = float(gp.Mass())
    if raw_vol < -1e-6:
      inverted_solid_indices.append(idx)
    vol = abs(raw_vol)
    total_volume_mm3 += vol
    solid_volumes.append(vol)
    s_box = tight_bbox_fn(s_obj)
    if not s_box.IsVoid():
      sx0, sy0, sz0, sx1, sy1, sz1 = box_bounds_fn(s_box)
      solid_aabbs.append((sx0, sy0, sz0, sx1, sy1, sz1))
      s_bb = [round(v, 4) for v in (sx0, sy0, sz0, sx1, sy1, sz1)]
      overall_min[0] = min(overall_min[0], sx0)
      overall_min[1] = min(overall_min[1], sy0)
      overall_min[2] = min(overall_min[2], sz0)
      overall_max[0] = max(overall_max[0], sx1)
      overall_max[1] = max(overall_max[1], sy1)
      overall_max[2] = max(overall_max[2], sz1)
    else:
      solid_aabbs.append(None)
      s_bb = None
    is_valid = None
    if check_validity:
      if time.monotonic() >= validity_deadline:
        validity_partial = True
      else:
        validity_checked_count += 1
        try:
          is_valid = bool(BRepCheck_Analyzer(s_obj).IsValid())
        except Exception:
          is_valid = False
        if is_valid:
          valid_solid_count += 1
        else:
          invalid_solid_indices.append(idx)
    if idx < max_reported_solids:
      nm = solid_names[idx] if idx < len(solid_names) else f"solid_{idx}"
      solid_summaries.append({
          "index": idx,
          "name": nm,
          "volume_mm3": round(vol, 4),
          "valid": is_valid,
          "bbox_mm": s_bb,
      })
    if (idx + 1) % 10 == 0:
      _write_checkpoint(
          out_json,
          {
              "checkpoint_phase": "solids_in_progress",
              "solids_processed": idx + 1,
              **_counts_summary(is_partial=True),
              "solid_names": solid_names[:max_reported_solids],
              "solids": solid_summaries,
          },
      )

  overall_bbox = None
  overall_dims = None
  if overall_min[0] <= overall_max[0]:
    x0, y0, z0 = overall_min
    x1, y1, z1 = overall_max
    overall_bbox = [round(v, 4) for v in (x0, y0, z0, x1, y1, z1)]
    overall_dims = [
        round(x1 - x0, 4),
        round(y1 - y0, 4),
        round(z1 - z0, 4),
    ]
  elif solids or shell_count:
    all_box = tight_bbox_fn(shape)
    if not all_box.IsVoid():
      x0, y0, z0, x1, y1, z1 = box_bounds_fn(all_box)
      overall_bbox = [round(v, 4) for v in (x0, y0, z0, x1, y1, z1)]
      overall_dims = [
          round(x1 - x0, 4),
          round(y1 - y0, 4),
          round(z1 - z0, 4),
      ]

  _write_checkpoint(
      out_json,
      {
          "checkpoint_phase": "solids_summary",
          **_counts_summary(is_partial=validity_partial),
          "bbox_mm": overall_bbox,
          "dimensions_mm": overall_dims,
          "solid_names": solid_names[:max_reported_solids],
          "solids": solid_summaries,
      },
  )

  rem_total_s = max(0.5, deadline - time.monotonic())
  if extract_meshes:
    rem_budget_s = max(0.5, min(rem_total_s * 0.50, inner_budget_s * 0.45))
  else:
    rem_budget_s = rem_total_s
  pre_vols = solid_volumes if len(solid_volumes) == len(solids) else None
  if len(solid_aabbs) == len(solids) and all(
      b is not None for b in solid_aabbs
  ):
    pre_aabbs = solid_aabbs
  else:
    pre_aabbs = None
  try:
    interference_rep = audit_interference_fn(
        shape,
        declared=declared_list,
        contact_tolerance_mm3=contact_tolerance_mm3,
        enclosure_solid_indices=enc_list,
        audit_budget_s=rem_budget_s,
        precomputed_volumes=pre_vols,
        precomputed_aabbs=pre_aabbs,
    )
  except TypeError:
    interference_rep = audit_interference_fn(
        shape,
        declared=declared_list,
        contact_tolerance_mm3=contact_tolerance_mm3,
        enclosure_solid_indices=enc_list,
        audit_budget_s=rem_budget_s,
    )
  _write_checkpoint(
      out_json,
      {
          "checkpoint_phase": "interference_audit",
          **_counts_summary(is_partial=validity_partial, include_indices=False),
          "bbox_mm": overall_bbox,
          "dimensions_mm": overall_dims,
          "colliding_pair_count": int(
              interference_rep.get("colliding_pair_count") or 0
          ),
      },
  )

  solid_meshes: list[dict[str, Any]] = []
  meshes_partial = False
  if extract_meshes and solids:
    from OCP.BRep import BRep_Tool
    from OCP.BRepMesh import BRepMesh_IncrementalMesh
    from OCP.TopAbs import TopAbs_FACE
    from OCP.TopAbs import TopAbs_REVERSED
    from OCP.TopLoc import TopLoc_Location

    prio_set = set(priority_names_low)
    ordered_indices: list[int] = []
    if prio_set:
      for i in range(len(solids)):
        nm_i = (
            (solid_names[i] if i < len(solid_names) else f"solid_{i}")
            .strip()
            .lower()
        )
        if nm_i in prio_set:
          ordered_indices.append(i)
      seen_idx = set(ordered_indices)
      for i in range(len(solids)):
        if i not in seen_idx:
          ordered_indices.append(i)
    else:
      ordered_indices = list(range(len(solids)))

    mesh_cap = max(max_dfm_solids, len(prio_set) * 2)
    for idx in ordered_indices[:mesh_cap]:
      s_obj = solids[idx]
      if time.monotonic() >= deadline:
        meshes_partial = True
        break
      try:
        BRepMesh_IncrementalMesh(s_obj, 0.25, False, 0.35, True)
      except Exception:
        continue
      verts: list[list[float]] = []
      tris: list[list[int]] = []
      exp_f = TopExp_Explorer(s_obj, TopAbs_FACE)
      while exp_f.More():
        face = TopoDS.Face_s(exp_f.Current())
        loc = TopLoc_Location()
        tri = BRep_Tool.Triangulation_s(face, loc)
        if tri is not None and tri.NbTriangles() > 0:
          trsf = loc.Transformation()
          base_v = len(verts)
          for n_i in range(1, tri.NbNodes() + 1):
            pt = tri.Node(n_i)
            if not loc.IsIdentity():
              pt = pt.Transformed(trsf)
            verts.append([
                round(float(pt.X()), 5),
                round(float(pt.Y()), 5),
                round(float(pt.Z()), 5),
            ])
          is_rev = face.Orientation() == TopAbs_REVERSED
          for t_i in range(1, tri.NbTriangles() + 1):
            i1, i2, i3 = tri.Triangle(t_i).Get()
            if is_rev:
              tris.append([base_v + i1 - 1, base_v + i3 - 1, base_v + i2 - 1])
            else:
              tris.append([base_v + i1 - 1, base_v + i2 - 1, base_v + i3 - 1])
        exp_f.Next()
      nm = solid_names[idx] if idx < len(solid_names) else f"solid_{idx}"
      bend_info = (
          _extract_sheet_metal_bends(s_obj)
          if extract_sheet_metal_bends
          else None
      )
      solid_meshes.append({
          "index": idx,
          "name": nm,
          "vertices": verts,
          "triangles": tris,
          "sheet_metal_bends": bend_info,
      })
    if len(solids) > mesh_cap:
      meshes_partial = True

  insertion_path_results = _run_insertion_path_checks(
      insertion_specs,
      solids,
      solid_names,
      solid_aabbs,
      insertion_tol=insertion_tol,
      deadline=deadline,
  )

  payload = {
      **_counts_summary(is_partial=validity_partial),
      "bbox_mm": overall_bbox,
      "dimensions_mm": overall_dims,
      "solid_names": solid_names[:max_reported_solids],
      "solids": solid_summaries,
      "interference": interference_rep,
      "solid_meshes": solid_meshes,
      "meshes_partial": meshes_partial,
      "insertion_path_results": insertion_path_results,
  }
  with open(out_json, "w", encoding="utf-8") as out_f:
    json.dump(payload, out_f)
