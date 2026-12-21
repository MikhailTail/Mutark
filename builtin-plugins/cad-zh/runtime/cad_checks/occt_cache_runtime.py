"""Standalone OpenCASCADE binary `.brep` cache and tight-bbox helpers.

Executed inside the isolated OCCT (`OCP`) Python venv subprocesses used by
`model_db.py`, `step_checker.py`, and `cad_checks/visual_diff.py`.
"""

# pylint: disable=g-import-not-at-top,import-outside-toplevel,broad-exception-caught

import os
from typing import Any, Tuple

__all__ = (
    "_occt_evict_brep_cache",
    "occt_box_bounds",
    "_occt_tight_bbox",
    "_occt_load_or_read_step_cached",
)


def _occt_evict_brep_cache(
    cache_dir, max_entries=64, max_bytes=536870912, stale_tmp_s=300.0
):
  """Evicts stale `.tmp` orphans and oldest `.brep`/`.json` cache pairs."""
  if not cache_dir or not os.path.isdir(cache_dir):
    return 0
  import time

  now_t = time.time()
  entries = []
  try:
    names = os.listdir(cache_dir)
  except OSError:
    return 0
  for fname in names:
    if fname.endswith(".tmp"):
      tmp_p = os.path.join(cache_dir, fname)
      try:
        st_tmp = os.lstat(tmp_p)
        if (now_t - float(st_tmp.st_mtime)) >= float(stale_tmp_s):
          os.remove(tmp_p)
      except OSError:
        pass
      continue
    if not fname.endswith(".brep"):
      continue
    stem = fname[:-5]
    brep_p = os.path.join(cache_dir, fname)
    meta_p = os.path.join(cache_dir, f"{stem}.json")
    try:
      st_b = os.stat(brep_p)
      sz = int(st_b.st_size)
      if os.path.isfile(meta_p):
        sz += int(os.stat(meta_p).st_size)
      entries.append((float(st_b.st_mtime), sz, stem))
    except OSError:
      continue
  entries.sort(key=lambda item: item[0])
  total_bytes = sum(item[1] for item in entries)
  evicted = 0
  while entries and (
      len(entries) > max(1, int(max_entries))
      or total_bytes > max(1024, int(max_bytes))
  ):
    _, sz, stem = entries.pop(0)
    total_bytes -= sz
    for ext in (".brep", ".json"):
      try:
        os.remove(os.path.join(cache_dir, f"{stem}{ext}"))
      except OSError:
        pass
    evicted += 1
  return evicted


def _occt_count_faces_bounded(shape_obj, limit):
  """Counts faces on `shape_obj`, stopping early once exceeding `limit`."""
  from OCP.TopAbs import TopAbs_FACE
  from OCP.TopExp import TopExp_Explorer

  cnt = 0
  exp = TopExp_Explorer(shape_obj, TopAbs_FACE)
  while exp.More():
    cnt += 1
    if cnt > limit:
      return cnt
    exp.Next()
  return cnt


def occt_box_bounds(box_obj: Any) -> Tuple[float, ...]:
  """Returns `(xmin, ymin, zmin, xmax, ymax, zmax)` safely across OCP versions.

  Newer `OCP` builds omit the `Bnd_Box::Limits` pybind11 converter so
  `box.Get()` raises `TypeError`; fall back to `CornerMin()` / `CornerMax()`.

  Args:
    box_obj: An OpenCASCADE `Bnd_Box` (or compatible test stub).

  Returns:
    6-tuple `(xmin, ymin, zmin, xmax, ymax, zmax)` of float coordinates.
  """
  try:
    vals = box_obj.Get()
    return tuple(float(v) for v in vals[:6])
  except (TypeError, AttributeError):
    cmin = box_obj.CornerMin()
    cmax = box_obj.CornerMax()
    return (
        float(cmin.X()),
        float(cmin.Y()),
        float(cmin.Z()),
        float(cmax.X()),
        float(cmax.Y()),
        float(cmax.Z()),
    )


def _occt_tight_bbox(
    shape_obj,
    *,
    face_count=None,
    dense_face_threshold=200,
    deflection=0.25,
    fast=False,
):
  """Computes a tight OCCT bounding box with adaptive dense-NURBS fallback."""
  from OCP.Bnd import Bnd_Box
  from OCP.BRepBndLib import BRepBndLib

  box = Bnd_Box()
  if fast:
    BRepBndLib.Add_s(shape_obj, box)
    return box
  if face_count is None:
    face_count = _occt_count_faces_bounded(shape_obj, dense_face_threshold)
  use_tri = int(face_count) > int(dense_face_threshold)
  if use_tri:
    try:
      from OCP.BRepMesh import BRepMesh_IncrementalMesh

      BRepMesh_IncrementalMesh(shape_obj, float(deflection), False, 0.35, True)
    except Exception:
      use_tri = False
  if hasattr(BRepBndLib, "AddOptimal_s"):
    try:
      BRepBndLib.AddOptimal_s(shape_obj, box, bool(use_tri), False)
    except TypeError:
      try:
        BRepBndLib.AddOptimal_s(shape_obj, box)
      except Exception:
        BRepBndLib.Add_s(shape_obj, box)
    except Exception:
      BRepBndLib.Add_s(shape_obj, box)
  if box.IsVoid():
    BRepBndLib.Add_s(shape_obj, box)
  return box


def _occt_read_xcaf_bodies(
    path,
    *,
    include_shells=False,
    components_out=None,
    body_comp_ids_out=None,
):
  """Reads named solids (and optional shells) and assembly tree via XCAF."""
  try:
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPCAFControl import STEPCAFControl_Reader
    from OCP.TCollection import TCollection_ExtendedString
    from OCP.TDataStd import TDataStd_Name
    from OCP.TDF import TDF_Label
    from OCP.TDF import TDF_LabelSequence
    from OCP.TDocStd import TDocStd_Document
    from OCP.TopAbs import TopAbs_SHELL
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopLoc import TopLoc_Location
    from OCP.TopoDS import TopoDS
    from OCP.XCAFDoc import XCAFDoc_DocumentTool
  except Exception:
    return []
  doc = TDocStd_Document(TCollection_ExtendedString("MDTV-XCAF"))
  caf = STEPCAFControl_Reader()
  caf.SetNameMode(True)
  for _opt_setter in (
      "SetColorMode",
      "SetLayerMode",
      "SetPropsMode",
      "SetMaterialMode",
      "SetMatMode",
      "SetGDTMode",
      "SetSHUOMode",
  ):
    _fn_opt = getattr(caf, _opt_setter, None)
    if callable(_fn_opt):
      try:
        _fn_opt(False)
      except Exception:
        pass
  if caf.ReadFile(path) != IFSelect_RetDone:
    return []
  if not caf.Transfer(doc):
    return []
  st = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())

  def _lbl_name(lbl):
    if lbl is None:
      return ""
    is_null = getattr(lbl, "IsNull", None)
    if callable(is_null) and is_null():
      return ""
    name_id = TDataStd_Name.GetID_s()
    # OCCT 7.9.3 OCP FindAttribute/ToExtString can segfault on labels lacking
    # TDataStd_Name or holding an empty TCollection_ExtendedString.
    is_attr = getattr(lbl, "IsAttribute", None)
    if callable(is_attr) and not is_attr(name_id):
      return ""
    attr = TDataStd_Name()
    if lbl.FindAttribute(name_id, attr):
      ext = attr.Get()
      if ext is None:
        return ""
      try:
        ext_len = getattr(ext, "Length", None)
        if callable(ext_len) and ext_len() <= 0:
          return ""
        txt = (ext.ToExtString() or "").strip()
      except (RuntimeError, ValueError, TypeError, AttributeError):
        return ""
      if txt and txt not in (
          "COMPOUND",
          "SOLID",
          "Open CASCADE STEP translator",
      ):
        return txt
    return ""

  out_bodies = []
  comp_counter = [0]

  def _record_component(name, parent_id, path_parts, is_assembly):
    cid = f"step_comp_{comp_counter[0]}"
    comp_counter[0] += 1
    if components_out is not None:
      inst_path = "/".join(path_parts)
      components_out.append({
          "comp_id": cid,
          "parent_id": parent_id,
          "name": name,
          "part_path": f"/{inst_path}" if inst_path else "",
          "coord_frame": "world_asm",
          "extra": {
              "instance_path": inst_path,
              "is_assembly": bool(is_assembly),
          },
      })
    return cid

  def _walk(lbl, loc, inherited, parent_id="", path_parts=(), occ_name=""):
    own_nm = _lbl_name(lbl)
    nm = occ_name or own_nm or inherited
    if st.IsReference_s(lbl):
      ref_lbl = TDF_Label()
      if st.GetReferredShape_s(lbl, ref_lbl):
        ref_nm = occ_name or own_nm or _lbl_name(ref_lbl)
        _walk(
            ref_lbl,
            loc.Multiplied(st.GetLocation_s(lbl)),
            ref_nm or inherited,
            parent_id=parent_id,
            path_parts=path_parts,
            occ_name=ref_nm,
        )
      return
    if st.IsAssembly_s(lbl):
      asm_name = (
          occ_name or own_nm or inherited or f"Assembly_{comp_counter[0]}"
      )
      cur_path = path_parts + (asm_name,)
      cur_cid = _record_component(asm_name, parent_id, cur_path, True)
      comps = TDF_LabelSequence()
      st.GetComponents_s(lbl, comps)
      sub_loc = loc.Multiplied(st.GetLocation_s(lbl))
      for idx in range(1, comps.Length() + 1):
        _walk(
            comps.Value(idx),
            sub_loc,
            asm_name,
            parent_id=cur_cid,
            path_parts=cur_path,
            occ_name="",
        )
      return
    shp = st.GetShape_s(lbl)
    if shp is None or shp.IsNull():
      return
    part_name = nm or f"Part_{comp_counter[0]}"
    cur_path = path_parts + (part_name,)
    cur_cid = _record_component(part_name, parent_id, cur_path, False)
    placed = shp.Moved(loc) if not loc.IsIdentity() else shp
    exp_s = TopExp_Explorer(placed, TopAbs_SOLID)
    s_i = 0
    while exp_s.More():
      base_nm = nm or f"Solid_{len(out_bodies)}"
      final_nm = base_nm if s_i == 0 else f"{base_nm}_{s_i}"
      out_bodies.append((final_nm, TopoDS.Solid_s(exp_s.Current()), True))
      if body_comp_ids_out is not None:
        body_comp_ids_out.append(cur_cid)
      s_i += 1
      exp_s.Next()
    if include_shells and s_i == 0:
      exp_sh = TopExp_Explorer(placed, TopAbs_SHELL)
      sh_i = 0
      while exp_sh.More():
        base_nm = nm or f"Shell_{len(out_bodies)}"
        final_nm = base_nm if sh_i == 0 else f"{base_nm}_{sh_i}"
        out_bodies.append((final_nm, TopoDS.Shell_s(exp_sh.Current()), False))
        if body_comp_ids_out is not None:
          body_comp_ids_out.append(cur_cid)
        sh_i += 1
        exp_sh.Next()

  free_lbls = TDF_LabelSequence()
  st.GetFreeShapes(free_lbls)
  for i in range(1, free_lbls.Length() + 1):
    _walk(free_lbls.Value(i), TopLoc_Location(), "")
  return out_bodies


def _occt_load_or_read_step_cached(
    step_path,
    cache_dir,
    *,
    include_shells=False,
    soft_budget_s=None,
    remaining_budget_s=None,
    max_entries=64,
    max_bytes=536870912,
    components_out=None,
    body_comp_ids_out=None,
    skip_xcaf=False,
):
  """Loads a STEP file from the binary `.brep` cache or parses and caches it."""
  import hashlib
  import json
  import pathlib
  import secrets
  import time
  from OCP.BinTools import BinTools
  from OCP.BRep import BRep_Builder
  from OCP.IFSelect import IFSelect_RetDone
  from OCP.STEPControl import STEPControl_Reader
  from OCP.TopAbs import TopAbs_SHELL
  from OCP.TopAbs import TopAbs_SOLID
  from OCP.TopExp import TopExp_Explorer
  from OCP.TopoDS import TopoDS_Compound
  from OCP.TopoDS import TopoDS_Shape

  _t_load0 = time.monotonic()

  resolved_p = os.path.realpath(step_path)
  st_info = os.stat(resolved_p)
  cache_key = hashlib.sha256(
      f"{resolved_p}|{st_info.st_size}|{st_info.st_mtime_ns}".encode("utf-8")
  ).hexdigest()[:24]
  brep_cache = os.path.join(cache_dir, f"{cache_key}.brep") if cache_dir else ""
  meta_cache = os.path.join(cache_dir, f"{cache_key}.json") if cache_dir else ""

  shape = None
  solid_names = []
  body_is_solid = []
  xcaf_components = []
  xcaf_body_comp_ids = []
  cache_hit = False

  if (
      not skip_xcaf
      and brep_cache
      and os.path.isfile(brep_cache)
      and os.path.isfile(meta_cache)
  ):
    try:
      cached_shape = TopoDS_Shape()
      if (
          BinTools.Read_s(cached_shape, brep_cache)
          and not cached_shape.IsNull()
      ):
        meta = json.loads(pathlib.Path(meta_cache).read_text(encoding="utf-8"))
        cached_has_shells = bool(meta.get("include_shells", False))
        # If caller requested shells and cache was written without shells on a
        # shell-only file (0 solids), miss cache so shells are recovered.
        cached_solids = list(meta.get("solid_names") or [])
        cached_flags = list(meta.get("body_is_solid") or [])
        needs_components_meta = (
            components_out is not None or body_comp_ids_out is not None
        )
        has_components_meta = "components" in meta and "body_comp_ids" in meta
        if (
            (not include_shells)
            or cached_has_shells
            or any(cached_flags)
            or cached_solids
        ) and (not needs_components_meta or has_components_meta):
          shape = cached_shape
          solid_names = cached_solids
          body_is_solid = cached_flags
          xcaf_components = list(meta.get("components") or [])
          xcaf_body_comp_ids = list(meta.get("body_comp_ids") or [])
          cache_hit = True
          try:
            os.utime(brep_cache, None)
          except OSError:
            pass
    except Exception:
      shape = None
      for bad_p in (brep_cache, meta_cache):
        try:
          os.remove(bad_p)
        except OSError:
          pass

  if shape is None:
    if skip_xcaf:
      xcaf_bodies = []
    else:
      xcaf_bodies = _occt_read_xcaf_bodies(
          resolved_p,
          include_shells=True,
          components_out=xcaf_components,
          body_comp_ids_out=xcaf_body_comp_ids,
      )
    if xcaf_bodies:
      comp = TopoDS_Compound()
      builder = BRep_Builder()
      builder.MakeCompound(comp)
      for nm, b_obj, is_s in xcaf_bodies:
        builder.Add(comp, b_obj)
        solid_names.append(nm)
        body_is_solid.append(bool(is_s))
      shape = comp
    else:
      xcaf_components.clear()
      xcaf_body_comp_ids.clear()
      if (
          not skip_xcaf
          and soft_budget_s is not None
          and (time.monotonic() - _t_load0) >= float(soft_budget_s) * 0.6
      ):
        elapsed = round(time.monotonic() - _t_load0, 2)
        limit = round(float(soft_budget_s) * 0.6, 2)
        raise RuntimeError(
            f"STEP XCAF parse exceeded fallback budget ({elapsed}s >= {limit}s)"
        )
      reader = STEPControl_Reader()
      if reader.ReadFile(resolved_p) != IFSelect_RetDone:
        raise RuntimeError(
            f"OpenCASCADE failed to read STEP file: {resolved_p}"
        )
      reader.TransferRoots()
      shape = reader.OneShape()
      exp_s = TopExp_Explorer(shape, TopAbs_SOLID)
      s_idx = 0
      while exp_s.More():
        solid_names.append(f"Solid_{s_idx}")
        body_is_solid.append(True)
        s_idx += 1
        exp_s.Next()
      if s_idx == 0:
        exp_sh = TopExp_Explorer(shape, TopAbs_SHELL)
        sh_idx = 0
        while exp_sh.More():
          solid_names.append(f"Shell_{sh_idx}")
          body_is_solid.append(False)
          sh_idx += 1
          exp_sh.Next()

    eff_rem_budget_s = None
    if remaining_budget_s is not None:
      eff_rem_budget_s = float(remaining_budget_s)
    elif soft_budget_s is not None:
      eff_rem_budget_s = float(soft_budget_s) - (time.monotonic() - _t_load0)
    est_brep_bytes = int(float(st_info.st_size) * 2.5)
    skip_brep_write = (
        bool(skip_xcaf)
        or est_brep_bytes > int(max_bytes)
        or int(st_info.st_size) > 256 * 1024 * 1024
        or (eff_rem_budget_s is not None and eff_rem_budget_s < 15.0)
    )

    if (
        cache_dir
        and not skip_brep_write
        and shape is not None
        and not shape.IsNull()
    ):
      pid = os.getpid()
      nonce = secrets.token_hex(6)
      tmp_brep = f"{brep_cache}.{pid}.{nonce}.tmp"
      tmp_meta = f"{meta_cache}.{pid}.{nonce}.tmp"
      try:
        os.makedirs(cache_dir, mode=0o700, exist_ok=True)
        if os.name != "nt" and not os.path.islink(cache_dir):
          try:
            os.chmod(cache_dir, 0o700)
          except OSError:
            pass
        open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
          open_flags |= os.O_NOFOLLOW
        fd_brep = os.open(tmp_brep, open_flags, 0o600)
        os.close(fd_brep)
        if os.name != "nt":
          try:
            os.chmod(tmp_brep, 0o600)
          except OSError:
            pass
        if BinTools.Write_s(shape, tmp_brep):
          meta_bytes = json.dumps({
              "solid_names": solid_names,
              "body_is_solid": body_is_solid,
              "include_shells": True,
              "components": xcaf_components,
              "body_comp_ids": xcaf_body_comp_ids,
          }).encode("utf-8")
          fd_meta = os.open(tmp_meta, open_flags, 0o600)
          with os.fdopen(fd_meta, "wb") as mf:
            mf.write(meta_bytes)
          if os.name != "nt":
            try:
              os.chmod(tmp_meta, 0o600)
            except OSError:
              pass
          os.replace(tmp_brep, brep_cache)
          os.replace(tmp_meta, meta_cache)
          _occt_evict_brep_cache(
              cache_dir, max_entries=max_entries, max_bytes=max_bytes
          )
        else:
          try:
            os.remove(tmp_brep)
          except OSError:
            pass
      except Exception:
        for stale_tmp in (tmp_brep, tmp_meta):
          try:
            if os.path.lexists(stale_tmp):
              os.remove(stale_tmp)
          except OSError:
            pass

  if components_out is not None:
    components_out.extend(xcaf_components)
  if body_comp_ids_out is not None:
    body_comp_ids_out.extend(xcaf_body_comp_ids)

  return shape, solid_names, body_is_solid, cache_hit
