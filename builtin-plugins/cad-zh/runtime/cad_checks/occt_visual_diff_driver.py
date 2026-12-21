"""Standalone OpenCASCADE 3D B-Rep visual diff driver for `visual_diff.py`.

Loaded and parameterized by `visual_diff.build_step_brep_diff_script` via
`script_loader.render_python_script(..., preamble_sources=[
occt_cache.OCCT_CACHE_AND_BBOX_HELPERS_SRC])`.
"""

# pylint: disable=g-import-not-at-top,import-outside-toplevel,broad-exception-caught

from __future__ import annotations

import hashlib
import json
from typing import Any


def main(cfg: dict[str, Any]) -> None:
  """Computes added/removed/unchanged B-Rep volumes and optional meshes."""
  from OCP.BRep import BRep_Builder
  from OCP.BRep import BRep_Tool
  from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
  from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
  from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse
  from OCP.BRepBuilderAPI import BRepBuilderAPI_Copy
  from OCP.BRepGProp import BRepGProp
  from OCP.BRepMesh import BRepMesh_IncrementalMesh
  from OCP.GProp import GProp_GProps
  from OCP.TopAbs import TopAbs_FACE
  from OCP.TopAbs import TopAbs_REVERSED
  from OCP.TopAbs import TopAbs_SOLID
  from OCP.TopAbs import TopAbs_VERTEX
  from OCP.TopExp import TopExp_Explorer
  from OCP.TopLoc import TopLoc_Location
  from OCP.TopoDS import TopoDS
  from OCP.TopoDS import TopoDS_Compound
  from OCP.TopTools import TopTools_ListOfShape

  before_path = str(cfg["before_step_path"])
  after_path = str(cfg["after_step_path"])
  cache_dir = str(cfg["cache_dir"])
  deflection_mm = float(cfg["deflection_mm"])
  fuzzy_mm = float(cfg["fuzzy_mm"])
  min_vol = max(0.0, float(cfg["min_significant_volume_mm3"]))
  include_meshes = bool(cfg["include_meshes"])
  output_json_path = str(cfg.get("output_json_path") or "")

  load_step_cached = globals()["_occt_load_or_read_step_cached"]
  tight_bbox_fn = globals()["_occt_tight_bbox"]
  box_bounds_fn = globals()["occt_box_bounds"]

  def _read_shape(path: str) -> Any:
    shp, _, _, _ = load_step_cached(path, cache_dir, include_shells=True)
    if shp is None or shp.IsNull():
      raise RuntimeError(f"STEP file produced empty shape: {path}")
    return shp

  def _extract_solids(shp: Any) -> list[Any]:
    out = []
    exp = TopExp_Explorer(shp, TopAbs_SOLID)
    while exp.More():
      out.append(exp.Current())
      exp.Next()
    return out

  def _tight_bbox(s_obj: Any) -> tuple[float, ...]:
    box = tight_bbox_fn(s_obj)
    if box.IsVoid():
      return (0.0,) * 6
    return tuple(box_bounds_fn(box))

  def _surface_area(shp: Any) -> float:
    if shp is None or shp.IsNull():
      return 0.0
    sp = GProp_GProps()
    BRepGProp.SurfaceProperties_s(shp, sp)
    return abs(float(sp.Mass()))

  def _vertex_and_face_digest(s_obj: Any) -> tuple[int, str]:
    pts = set()
    exp_v = TopExp_Explorer(s_obj, TopAbs_VERTEX)
    while exp_v.More():
      pt = BRep_Tool.Pnt_s(TopoDS.Vertex_s(exp_v.Current()))
      pts.add((round(pt.X(), 3), round(pt.Y(), 3), round(pt.Z(), 3)))
      exp_v.Next()
    f_sigs = []
    exp_f = TopExp_Explorer(s_obj, TopAbs_FACE)
    while exp_f.More():
      fp = GProp_GProps()
      BRepGProp.SurfaceProperties_s(exp_f.Current(), fp)
      fc = fp.CentreOfMass()
      f_sigs.append((
          round(abs(float(fp.Mass())), 3),
          round(fc.X(), 3),
          round(fc.Y(), 3),
          round(fc.Z(), 3),
      ))
      exp_f.Next()
    h = hashlib.sha1()
    for p in sorted(pts):
      h.update(f"V{p[0]:.3f},{p[1]:.3f},{p[2]:.3f};".encode("ascii"))
    for fs in sorted(f_sigs):
      h.update(
          f"F{fs[0]:.3f},{fs[1]:.3f},{fs[2]:.3f},{fs[3]:.3f};".encode("ascii")
      )
    return len(f_sigs), h.hexdigest()

  def _solid_fingerprint(s_obj: Any) -> tuple[Any, ...]:
    gp = GProp_GProps()
    BRepGProp.VolumeProperties_s(s_obj, gp)
    vol = abs(float(gp.Mass()))
    cm = gp.CentreOfMass()
    area = _surface_area(s_obj)
    bb = _tight_bbox(s_obj)
    f_cnt, geom_hash = _vertex_and_face_digest(s_obj)
    return (
        round(vol, 3),
        round(area, 3),
        round(float(cm.X()), 3),
        round(float(cm.Y()), 3),
        round(float(cm.Z()), 3),
        tuple(round(float(v), 3) for v in bb),
        f_cnt,
        geom_hash,
    )

  def _make_compound(solids_seq: list[Any]) -> Any:
    if not solids_seq:
      return None
    if len(solids_seq) == 1:
      return solids_seq[0]
    comp = TopoDS_Compound()
    b = BRep_Builder()
    b.MakeCompound(comp)
    for s in solids_seq:
      b.Add(comp, s)
    return comp

  def _solid_volume(shp: Any) -> float:
    if shp is None or shp.IsNull():
      return 0.0
    if not TopExp_Explorer(shp, TopAbs_SOLID).More():
      return 0.0
    props = GProp_GProps()
    BRepGProp.VolumeProperties_s(shp, props)
    return abs(float(props.Mass()))

  def _run_bool(op_cls: Any, shp_a: Any, shp_b: Any) -> Any:
    if shp_a is None or shp_a.IsNull():
      return None
    if shp_b is None or shp_b.IsNull():
      return shp_a if op_cls is BRepAlgoAPI_Cut else None
    copy_a = BRepBuilderAPI_Copy(shp_a, True, False).Shape()
    copy_b = BRepBuilderAPI_Copy(shp_b, True, False).Shape()
    args = TopTools_ListOfShape()
    args.Append(copy_a)
    tools = TopTools_ListOfShape()
    tools.Append(copy_b)
    op = op_cls()
    op.SetArguments(args)
    op.SetTools(tools)
    if hasattr(op, "SetFuzzyValue"):
      op.SetFuzzyValue(fuzzy_mm)
    if hasattr(op, "SetRunParallel"):
      op.SetRunParallel(True)
    if hasattr(op, "SetNonDestructive"):
      op.SetNonDestructive(True)
    op.Build()
    if not op.IsDone() or (hasattr(op, "HasErrors") and op.HasErrors()):
      raise RuntimeError(
          f"OpenCASCADE boolean {op_cls.__name__} failed (IsDone=False)."
      )
    return op.Shape()

  def _prepare_boolean_operand(solids_seq: list[Any]) -> Any:
    if not solids_seq:
      return None
    if len(solids_seq) == 1:
      return solids_seq[0]
    # Fuse overlapping solids within a revision before boolean diffing so
    # OCCT Cut/Common never sees self-intersecting multi-solid compounds.
    boxes = [_tight_bbox(s) for s in solids_seq]
    has_overlap = False
    for i in range(len(boxes)):
      bi = boxes[i]
      for j in range(i + 1, len(boxes)):
        bj = boxes[j]
        if (
            bi[0] <= bj[3] + 1e-3
            and bi[3] >= bj[0] - 1e-3
            and bi[1] <= bj[4] + 1e-3
            and bi[4] >= bj[1] - 1e-3
            and bi[2] <= bj[5] + 1e-3
            and bi[5] >= bj[2] - 1e-3
        ):
          has_overlap = True
          break
      if has_overlap:
        break
    if not has_overlap:
      return _make_compound(solids_seq)
    acc = solids_seq[0]
    for nxt in solids_seq[1:]:
      acc = _run_bool(BRepAlgoAPI_Fuse, acc, nxt)
    return acc

  def _tessellate(shp: Any) -> dict[str, Any] | None:
    if not include_meshes or shp is None or shp.IsNull():
      return None
    copy_shp = BRepBuilderAPI_Copy(shp, False, False).Shape()
    BRepMesh_IncrementalMesh(copy_shp, deflection_mm, False, 0.5, True)
    verts = []
    indices = []
    exp = TopExp_Explorer(copy_shp, TopAbs_FACE)
    while exp.More():
      face = TopoDS.Face_s(exp.Current())
      loc = TopLoc_Location()
      tri = BRep_Tool.Triangulation_s(face, loc)
      if tri is not None and tri.NbTriangles() > 0:
        trsf = loc.Transformation()
        base = len(verts)
        for i in range(1, tri.NbNodes() + 1):
          pt = tri.Node(i)
          if not loc.IsIdentity():
            pt = pt.Transformed(trsf)
          verts.append([round(pt.X(), 4), round(pt.Y(), 4), round(pt.Z(), 4)])
        rev = face.Orientation() == TopAbs_REVERSED
        for t in range(1, tri.NbTriangles() + 1):
          n1, n2, n3 = tri.Triangle(t).Get()
          if rev:
            indices.extend([base + n1 - 1, base + n3 - 1, base + n2 - 1])
          else:
            indices.extend([base + n1 - 1, base + n2 - 1, base + n3 - 1])
      exp.Next()
    if not verts or not indices:
      return None
    return {"vertices": verts, "indices": indices}

  before_shp = _read_shape(before_path)
  after_shp = _read_shape(after_path)
  before_solids = _extract_solids(before_shp)
  after_solids = _extract_solids(after_shp)

  if not before_solids and not after_solids:
    b_area = _surface_area(before_shp)
    a_area = _surface_area(after_shp)
    b_sig = (
        round(b_area, 3),
        _tight_bbox(before_shp),
        _vertex_and_face_digest(before_shp),
    )
    a_sig = (
        round(a_area, 3),
        _tight_bbox(after_shp),
        _vertex_and_face_digest(after_shp),
    )
    shell_changed = b_sig != a_sig
    payload = {
        "status": "ok",
        "is_open_shell": True,
        "open_shell_changed": shell_changed,
        "before_area_mm2": round(b_area, 4),
        "after_area_mm2": round(a_area, 4),
        "before_volume_mm3": 0.0,
        "after_volume_mm3": 0.0,
        "added_volume_mm3": 0.0,
        "removed_volume_mm3": 0.0,
        "unchanged_volume_mm3": 0.0,
        "unchanged_solids_short_circuited": 0,
        "added_mesh": _tessellate(after_shp) if shell_changed else None,
        "removed_mesh": _tessellate(before_shp) if shell_changed else None,
        "unchanged_mesh": None if shell_changed else _tessellate(after_shp),
    }
  else:
    # Short-circuit identical solids in multi-part assemblies before running
    # B-Rep booleans so unchanged hardware does not bog down OCCT.
    matched_unchanged: list[Any] = []
    if len(before_solids) > 1 or len(after_solids) > 1:
      after_by_fp: dict[tuple[Any, ...], list[int]] = {}
      for a_idx, a_s in enumerate(after_solids):
        fp = _solid_fingerprint(a_s)
        after_by_fp.setdefault(fp, []).append(a_idx)
      matched_a: set[int] = set()
      rem_before: list[Any] = []
      for b_s in before_solids:
        fp = _solid_fingerprint(b_s)
        bucket = after_by_fp.get(fp)
        if bucket:
          a_idx = bucket.pop()
          matched_a.add(a_idx)
          matched_unchanged.append(after_solids[a_idx])
        else:
          rem_before.append(b_s)
      rem_after = [
          s for idx, s in enumerate(after_solids) if idx not in matched_a
      ]
    else:
      rem_before = before_solids
      rem_after = after_solids

    rem_b_comp = _prepare_boolean_operand(rem_before)
    rem_a_comp = _prepare_boolean_operand(rem_after)

    added_shp = _run_bool(BRepAlgoAPI_Cut, rem_a_comp, rem_b_comp)
    removed_shp = _run_bool(BRepAlgoAPI_Cut, rem_b_comp, rem_a_comp)
    bool_unchanged = _run_bool(BRepAlgoAPI_Common, rem_b_comp, rem_a_comp)

    unchanged_parts = list(matched_unchanged)
    if (
        bool_unchanged is not None
        and TopExp_Explorer(bool_unchanged, TopAbs_SOLID).More()
    ):
      unchanged_parts.append(bool_unchanged)
    unchanged_shp = _make_compound(unchanged_parts)

    added_vol = _solid_volume(added_shp)
    removed_vol = _solid_volume(removed_shp)
    unchanged_vol = _solid_volume(unchanged_shp)
    vol_ok = (lambda v: v > 0.0) if min_vol == 0.0 else (lambda v: v >= min_vol)

    payload = {
        "status": "ok",
        "is_open_shell": False,
        "before_volume_mm3": round(_solid_volume(before_shp), 6),
        "after_volume_mm3": round(_solid_volume(after_shp), 6),
        "added_volume_mm3": round(added_vol, 6),
        "removed_volume_mm3": round(removed_vol, 6),
        "unchanged_volume_mm3": round(unchanged_vol, 6),
        "unchanged_solids_short_circuited": len(matched_unchanged),
        "added_mesh": _tessellate(added_shp) if vol_ok(added_vol) else None,
        "removed_mesh": (
            _tessellate(removed_shp) if vol_ok(removed_vol) else None
        ),
        "unchanged_mesh": (
            _tessellate(unchanged_shp) if vol_ok(unchanged_vol) else None
        ),
    }

  if output_json_path:
    with open(output_json_path, "w", encoding="utf-8") as out_f:
      json.dump(payload, out_f)
  else:
    print(json.dumps(payload))
