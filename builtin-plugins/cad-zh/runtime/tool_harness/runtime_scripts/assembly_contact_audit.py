import math as _audit_math
import time as _audit_time

_CONTACT_TOL_MM = 0.002
_NEAR_MISS_MAX_MM = 0.10
_AABB_PRUNE_MM = 0.15
_OVERLAP_MIN_MM3 = 1e-2
_MESH_DEFLECTION_MM = 0.01
_SAMPLE_SPACING_MM = 0.5
_MAX_TRI_SUBDIV = 64
_MAX_SAMPLES_PER_SOLID = 25000


def _occt_box_bounds(box_obj):
  """Returns `(xmin, ymin, zmin, xmax, ymax, zmax)` safely across OCP versions."""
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


def _sample_solid_surfaces(
    solids, deadline=None, active_indices=None, aabbs=None
):
  # Samples each active solid's surface (mesh nodes plus a scale-aware
  # barycentric grid on large triangles) so any surface point is within
  # 0.6 * effective_spacing + deflection of a sample. Returns None when
  # numpy/scipy or a face triangulation is missing, or when the wall-clock
  # deadline is reached.
  try:
    import numpy as np
    from scipy.spatial import cKDTree
    from OCP.BRep import BRep_Tool
    from OCP.BRepMesh import BRepMesh_IncrementalMesh
    from OCP.TopAbs import TopAbs_FACE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopLoc import TopLoc_Location
    from OCP.TopoDS import TopoDS
  except ImportError:
    return None
  active_set = None if active_indices is None else set(active_indices)
  out = {
      "np": np,
      "points": [],
      "face_ids": [],
      "faces": [],
      "trees": [],
      "spacings": [],
      "mesh_deflections": [],
  }
  for s_idx, s_obj in enumerate(solids):
    if active_set is not None and s_idx not in active_set:
      out["points"].append(None)
      out["face_ids"].append(None)
      out["faces"].append([])
      out["trees"].append(None)
      out["spacings"].append(_SAMPLE_SPACING_MM)
      out["mesh_deflections"].append(_MESH_DEFLECTION_MM)
      continue
    if deadline is not None and _audit_time.monotonic() >= deadline:
      return None
    diag = 0.0
    if aabbs is not None and s_idx < len(aabbs):
      box_coords = aabbs[s_idx]
      dx = max(0.0, float(box_coords[3]) - float(box_coords[0]))
      dy = max(0.0, float(box_coords[4]) - float(box_coords[1]))
      dz = max(0.0, float(box_coords[5]) - float(box_coords[2]))
      diag = _audit_math.sqrt(dx * dx + dy * dy + dz * dz)
    else:
      try:
        from OCP.Bnd import Bnd_Box
        from OCP.BRepBndLib import BRepBndLib

        s_box = Bnd_Box()
        if hasattr(BRepBndLib, "AddOptimal_s"):
          try:
            BRepBndLib.AddOptimal_s(s_obj, s_box, False, False)
          except TypeError:
            try:
              BRepBndLib.AddOptimal_s(s_obj, s_box)
            except Exception:
              BRepBndLib.Add_s(s_obj, s_box)
          except Exception:
            BRepBndLib.Add_s(s_obj, s_box)
        if not hasattr(s_box, "IsVoid") or s_box.IsVoid():
          BRepBndLib.Add_s(s_obj, s_box)
        box_coords = _occt_box_bounds(s_box)
        dx = max(0.0, float(box_coords[3]) - float(box_coords[0]))
        dy = max(0.0, float(box_coords[4]) - float(box_coords[1]))
        dz = max(0.0, float(box_coords[5]) - float(box_coords[2]))
        diag = _audit_math.sqrt(dx * dx + dy * dy + dz * dz)
      except Exception:
        diag = 0.0
    spacing = max(_SAMPLE_SPACING_MM, diag / 200.0)
    mesh_def = (
        _MESH_DEFLECTION_MM
        if diag <= 250.0
        else min(0.25, max(_MESH_DEFLECTION_MM, diag / 10000.0))
    )
    effective_spacing = spacing
    BRepMesh_IncrementalMesh(s_obj, mesh_def, False, 0.3, True)
    pts, fids, faces = [], [], []
    solid_sample_count = 0
    exp = TopExp_Explorer(s_obj, TopAbs_FACE)
    while exp.More():
      if deadline is not None and _audit_time.monotonic() >= deadline:
        return None
      face = TopoDS.Face_s(exp.Current())
      exp.Next()
      loc = TopLoc_Location()
      tri = BRep_Tool.Triangulation_s(face, loc)
      if tri is None:
        return None
      if hasattr(loc, "IsIdentity") and loc.IsIdentity():
        nodes = []
        for k in range(1, tri.NbNodes() + 1):
          p = tri.Node(k)
          nodes.append((p.X(), p.Y(), p.Z()))
      else:
        trsf = loc.Transformation()
        nodes = []
        for k in range(1, tri.NbNodes() + 1):
          p = tri.Node(k).Transformed(trsf)
          nodes.append((p.X(), p.Y(), p.Z()))
      nodes = np.array(nodes, dtype=float).reshape(-1, 3)
      f_id = len(faces)
      faces.append(face)
      pts.append(nodes)
      fids.append(np.full(len(nodes), f_id))
      solid_sample_count += len(nodes)
      if tri.NbTriangles() == 0:
        continue
      corners = (
          np.array(
              [tri.Triangle(k).Get() for k in range(1, tri.NbTriangles() + 1)]
          )
          - 1
      )
      verts = nodes[corners]
      edge = np.max(
          np.linalg.norm(verts - np.roll(verts, 1, axis=1), axis=2), axis=1
      )
      for t_idx in np.nonzero(edge > spacing)[0]:
        if deadline is not None and _audit_time.monotonic() >= deadline:
          return None
        edge_len = float(edge[t_idx])
        remaining = _MAX_SAMPLES_PER_SOLID - solid_sample_count
        if remaining <= 0:
          effective_spacing = max(effective_spacing, edge_len)
          continue
        n = min(
            _MAX_TRI_SUBDIV,
            max(1, int(_audit_math.ceil(edge_len / spacing))),
        )
        tri_pts = (n + 1) * (n + 2) // 2
        if tri_pts > remaining:
          k_max = int((_audit_math.sqrt(1.0 + 8.0 * remaining) - 3.0) // 2.0)
          if k_max < 1:
            effective_spacing = max(effective_spacing, edge_len)
            continue
          n = min(n, k_max)
        effective_spacing = max(effective_spacing, edge_len / n)
        ii, jj = np.meshgrid(np.arange(n + 1), np.arange(n + 1))
        keep = (ii + jj) <= n
        w = np.stack(
            [ii[keep] / n, jj[keep] / n, (n - ii[keep] - jj[keep]) / n], axis=1
        )
        grid = w @ verts[t_idx]
        pts.append(grid)
        fids.append(np.full(len(grid), f_id))
        solid_sample_count += len(grid)
    if not pts:
      return None
    points = np.vstack(pts)
    out["points"].append(points)
    out["face_ids"].append(np.concatenate(fids))
    out["faces"].append(faces)
    out["trees"].append(cKDTree(points))
    out["spacings"].append(effective_spacing)
    out["mesh_deflections"].append(mesh_def)
  return out


def _summarize_contact_graph(
    volumes, records, declared=(), extra=None, contact_tolerance_mm3=0.0
):
  # volumes: per-solid volume in mm3. records: measured candidate pairs as
  # {"a", "b", "overlap_mm3", "overlap_area_mm2", "distance_mm"}; pairs pruned
  # by bounding boxes are absent. declared: parsed press-fit specs.
  raw_tol = float(contact_tolerance_mm3 or 0.0)
  contact_tol = raw_tol if (raw_tol > 0.0 and raw_tol != float("inf")) else 0.0
  n_sol = len(volumes)
  spec_by_pair = {tuple(d["solids"]): d for d in declared}
  parent = list(range(n_sol))

  def _find(x):
    while parent[x] != x:
      parent[x] = parent[parent[x]]
      x = parent[x]
    return x

  collisions, nominal_contacts, accepted, near_miss, unmet = [], [], [], [], []
  contact_pairs = 0
  seen_declared = set()
  for rec in records:
    a, b = rec["a"], rec["b"]
    vol = float(rec.get("overlap_mm3") or 0.0)
    dist = rec.get("distance_mm")
    spec = spec_by_pair.get((a, b))
    if spec is not None:
      seen_declared.add((a, b))
    edge = False
    if vol > _OVERLAP_MIN_MM3:
      edge = True
      area = float(rec.get("overlap_area_mm2") or 0.0)
      pen = 2.0 * vol / area if area > 0.0 else float("inf")
      entry = {
          "solid_a_index": a,
          "solid_b_index": b,
          "interference_volume_mm3": round(vol, 4),
          "penetration_depth_est_mm": (
              round(pen, 4) if pen != float("inf") else None
          ),
          "likely_nominal_contact": vol < 1.0,
      }
      ok = (
          spec is not None
          and pen <= spec["max_penetration_mm"]
          and (spec["max_volume_mm3"] is None or vol <= spec["max_volume_mm3"])
      )
      if ok:
        entry["note"] = spec["note"]
        accepted.append(entry)
      elif spec is None and contact_tol > 0.0 and vol <= contact_tol:
        nominal_contacts.append(entry)
      else:
        if spec is not None:
          entry["declared_press_fit_exceeded"] = {
              "max_penetration_mm": spec["max_penetration_mm"],
              "max_volume_mm3": spec["max_volume_mm3"],
          }
        collisions.append(entry)
    elif dist is not None and dist <= _CONTACT_TOL_MM:
      edge = True
      contact_pairs += 1
    elif dist is not None and dist <= _NEAR_MISS_MAX_MM:
      near_miss.append({
          "solid_a_index": a,
          "solid_b_index": b,
          "gap_mm": round(dist, 6),
          "gap_um": round(dist * 1000.0, 2),
      })
    if spec is not None and vol <= _OVERLAP_MIN_MM3:
      unmet.append({
          "solids": [a, b],
          "reason": "declared press-fit has no overlap",
          "gap_mm": None if dist is None else round(dist, 6),
      })
    if edge:
      ra, rb = _find(a), _find(b)
      if ra != rb:
        parent[ra] = rb

  for pair in spec_by_pair:
    if pair not in seen_declared:
      reason = (
          "solid index out of range"
          if max(pair) >= n_sol
          else "declared press-fit has no overlap"
      )
      unmet.append({"solids": list(pair), "reason": reason, "gap_mm": None})

  groups = {}
  for i in range(n_sol):
    groups.setdefault(_find(i), []).append(i)
  comps = sorted(
      groups.values(), key=lambda c: (-sum(volumes[i] for i in c), c[0])
  )
  comp_of = {}
  for c_idx, comp in enumerate(comps):
    for i in comp:
      comp_of[i] = c_idx

  # (a, b) -> (gap_mm, exact). Exact distances win; otherwise keep the
  # tightest lower bound.
  dist_lookup = {}
  for rec in list(records) + list(extra or []):
    key = (rec["a"], rec["b"])
    prev = dist_lookup.get(key)
    if rec.get("distance_mm") is not None:
      cand = (rec["distance_mm"], True)
      if prev is None or not prev[1] or cand[0] < prev[0]:
        dist_lookup[key] = cand
    elif rec.get("distance_lb_mm") is not None:
      cand = (rec["distance_lb_mm"], False)
      if prev is None or (not prev[1] and cand[0] > prev[0]):
        dist_lookup[key] = cand

  def _nearest(members, targets):
    best = None
    for (a, b), (dist, exact) in dist_lookup.items():
      if a in members and b in targets:
        cand = (dist, a, b, exact)
      elif b in members and a in targets:
        cand = (dist, b, a, exact)
      else:
        continue
      if best is None or cand < best:
        best = cand
    return best

  def _gap_fields(best):
    if best is None:
      return {"gap_mm": None, "gap_um": None}
    if not best[3]:
      return {
          "gap_mm": None,
          "gap_um": None,
          "gap_mm_at_least": round(best[0], 4),
      }
    return {"gap_mm": round(best[0], 6), "gap_um": round(best[0] * 1000.0, 2)}

  main = set(comps[0]) if comps else set()
  disconnected, floating = [], []
  for comp in comps[1:]:
    members = set(comp)
    best = _nearest(members, main)
    disconnected.append({
        "solid_indices": comp[:50],
        "solid_count": len(comp),
        "volume_mm3": round(sum(volumes[i] for i in comp), 4),
        "bridge_to_main": (
            None
            if best is None
            else {
                "from_solid": best[1],
                "to_solid": best[2],
                **_gap_fields(best),
            }
        ),
    })
    for i in comp:
      others = set(range(n_sol)) - members
      best_i = _nearest({i}, others)
      floating.append({
          "solid_index": i,
          "component": comp_of[i],
          "nearest_solid": None if best_i is None else best_i[2],
          **_gap_fields(best_i),
      })

  near_miss.sort(key=lambda r: r["gap_mm"])
  max_vol = max([c["interference_volume_mm3"] for c in collisions] or [0.0])
  return {
      "solid_count": n_sol,
      "colliding_pair_count": len(collisions),
      "nominal_contact_pair_count": len(nominal_contacts),
      "contact_tolerance_mm3": round(contact_tol, 4),
      "max_interference_volume_mm3": round(max_vol, 4),
      "interference_free": len(collisions) == 0,
      "colliding_pairs": collisions[:25],
      "nominal_contact_pairs": nominal_contacts[:25],
      "declared_interference_pairs": accepted[:50],
      "declared_interference_unmet": unmet[:50],
      "contact_tolerance_mm": _CONTACT_TOL_MM,
      "near_miss_max_mm": _NEAR_MISS_MAX_MM,
      "contact_pair_count": contact_pairs,
      "mechanically_connected": len(comps) <= 1,
      "connected_component_count": len(comps),
      "disconnected_components": disconnected[:25],
      "floating_solids": floating[:50],
      "near_miss_gap_count": len(near_miss),
      "near_miss_gaps": near_miss[:50],
  }


def _audit_assembly_interference(
    wrapped_shape,
    declared=(),
    contact_tolerance_mm3=0.0,
    enclosure_solid_indices=None,
    containment_tolerance_mm=0.05,
    audit_budget_s=25.0,
    precomputed_volumes=None,
    precomputed_aabbs=None,
):
  contact_tol = 0.0
  t_start = _audit_time.monotonic()
  budget_val = None
  if audit_budget_s is not None and not isinstance(audit_budget_s, bool):
    try:
      _raw_b = float(audit_budget_s)
      if _raw_b >= 0.0 and _raw_b != float("inf"):
        budget_val = _raw_b
    except (TypeError, ValueError):
      budget_val = None
  deadline = (t_start + budget_val) if budget_val is not None else None
  try:
    raw_tol = float(contact_tolerance_mm3 or 0.0)
    contact_tol = (
        raw_tol if (raw_tol > 0.0 and raw_tol != float("inf")) else 0.0
    )
    from OCP.Bnd import Bnd_Box
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepBndLib import BRepBndLib
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape
    from OCP.BRepGProp import BRepGProp
    from OCP.Extrema import Extrema_ExtFlag_MIN
    from OCP.GProp import GProp_GProps
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    def _tight_aabb(shape_obj):
      box = Bnd_Box()
      if hasattr(BRepBndLib, "AddOptimal_s"):
        try:
          BRepBndLib.AddOptimal_s(shape_obj, box, False, False)
        except TypeError:
          try:
            BRepBndLib.AddOptimal_s(shape_obj, box)
          except Exception:
            BRepBndLib.Add_s(shape_obj, box)
        except Exception:
          BRepBndLib.Add_s(shape_obj, box)
      if not hasattr(box, "IsVoid") or box.IsVoid():
        BRepBndLib.Add_s(shape_obj, box)
      return _occt_box_bounds(box)

    solids = []
    exp = TopExp_Explorer(wrapped_shape, TopAbs_SOLID)
    while exp.More():
      solids.append(exp.Current())
      exp.Next()
    n_sol = len(solids)
    total_pairs = n_sol * (n_sol - 1) // 2
    if (
        precomputed_volumes is not None
        and precomputed_aabbs is not None
        and len(precomputed_volumes) == n_sol
        and len(precomputed_aabbs) == n_sol
        and all(bb is not None and len(bb) == 6 for bb in precomputed_aabbs)
    ):
      volumes = [float(v) for v in precomputed_volumes]
      aabbs = [tuple(float(c) for c in bb) for bb in precomputed_aabbs]
    else:
      volumes, aabbs = [], []
      for s_obj in solids:
        gp = GProp_GProps()
        BRepGProp.VolumeProperties_s(s_obj, gp)
        volumes.append(abs(float(gp.Mass())))
        aabbs.append(_tight_aabb(s_obj))

    def _aabb_gap(i, j):
      a, b = aabbs[i], aabbs[j]
      return max(
          0.0,
          b[0] - a[3],
          a[0] - b[3],
          b[1] - a[4],
          a[1] - b[4],
          b[2] - a[5],
          a[2] - b[5],
      )

    def _min_distance(shape_a, shape_b):
      dss = BRepExtrema_DistShapeShape()
      dss.LoadS1(shape_a)
      dss.LoadS2(shape_b)
      dss.SetFlag(Extrema_ExtFlag_MIN)
      if hasattr(dss, "SetMultiThread"):
        dss.SetMultiThread(True)
      dss.Perform()
      return float(dss.Value()) if dss.IsDone() else None

    candidate_pairs = []
    active_indices_set = set()
    if n_sol > 1:
      for i in range(n_sol):
        for j in range(i + 1, n_sol):
          if _aabb_gap(i, j) <= _AABB_PRUNE_MM:
            candidate_pairs.append((i, j))
            active_indices_set.add(i)
            active_indices_set.add(j)
    active_indices = sorted(active_indices_set)
    candidate_set = set(candidate_pairs)

    budget_exceeded = False
    samples = None
    if candidate_pairs:
      if deadline is not None and _audit_time.monotonic() >= deadline:
        budget_exceeded = True
      else:
        sampling_deadline = deadline
        if budget_val is not None and budget_val > 0.0:
          sub_dl = t_start + 0.4 * budget_val
          sampling_deadline = (
              min(deadline, sub_dl) if deadline is not None else sub_dl
          )
        try:
          samples = _sample_solid_surfaces(
              solids,
              deadline=sampling_deadline,
              active_indices=active_indices,
              aabbs=aabbs,
          )
        except TypeError:
          try:
            samples = _sample_solid_surfaces(solids, deadline=sampling_deadline)
          except TypeError:
            samples = _sample_solid_surfaces(solids)
        if deadline is not None and _audit_time.monotonic() >= deadline:
          budget_exceeded = True
    spacings = samples.get("spacings") if isinstance(samples, dict) else None
    mesh_defs = (
        samples.get("mesh_deflections") if isinstance(samples, dict) else None
    )

    def _pair_margin(i, j):
      # Sample covering radius plus twice the per-solid mesh deflection (safety
      # factor), accounting for scale-aware spacing and deflection on large solids.
      def_i = (
          float(mesh_defs[i])
          if mesh_defs is not None and i < len(mesh_defs)
          else _MESH_DEFLECTION_MM
      )
      def_j = (
          float(mesh_defs[j])
          if mesh_defs is not None and j < len(mesh_defs)
          else _MESH_DEFLECTION_MM
      )
      if spacings is not None and i < len(spacings) and j < len(spacings):
        sp_i = float(spacings[i])
        sp_j = float(spacings[j])
        return max(
            0.6 * sp_i + 0.6 * sp_j + 2.0 * (def_i + def_j),
            max(sp_i, sp_j) + 2.0 * (def_i + def_j),
        )
      return 2.0 * (0.6 * _SAMPLE_SPACING_MM + def_i + def_j)

    def _run_common_op(shape_a, shape_b):
      try:
        from OCP.TopTools import TopTools_ListOfShape

        op = BRepAlgoAPI_Common()
        if (
            hasattr(op, "SetArguments")
            and hasattr(op, "SetTools")
            and hasattr(op, "Build")
        ):
          args_list = TopTools_ListOfShape()
          args_list.Append(shape_a)
          tools_list = TopTools_ListOfShape()
          tools_list.Append(shape_b)
          op.SetArguments(args_list)
          op.SetTools(tools_list)
          if hasattr(op, "SetRunParallel"):
            op.SetRunParallel(True)
          op.Build()
          return op
      except (ImportError, AttributeError, TypeError):
        pass
      return BRepAlgoAPI_Common(shape_a, shape_b)

    def _point_inside(i, j):
      # True if a boundary vertex of solid i lies strictly inside solid j.
      from OCP.BRep import BRep_Tool
      from OCP.BRepClass3d import BRepClass3d_SolidClassifier
      from OCP.TopAbs import TopAbs_IN, TopAbs_VERTEX
      from OCP.TopoDS import TopoDS

      a, b = aabbs[i], aabbs[j]
      if volumes[i] > volumes[j] or any(
          a[k] < b[k] - 1e-3 or a[k + 3] > b[k + 3] + 1e-3 for k in range(3)
      ):
        return False
      exp_v = TopExp_Explorer(solids[i], TopAbs_VERTEX)
      if not exp_v.More():
        return False
      pnt = BRep_Tool.Pnt_s(TopoDS.Vertex_s(exp_v.Current()))
      cls = BRepClass3d_SolidClassifier(solids[j], pnt, 1e-6)
      return cls.State() == TopAbs_IN

    def _faces_near(i, j, thr_ij):
      # Returns (min sample distance, faces of i with a sample within `thr_ij`
      # of any sample of j, (face of i, face of j) holding the closest
      # sample pair).
      np = samples["np"]
      lo = np.array(aabbs[j][:3]) - thr_ij
      hi = np.array(aabbs[j][3:]) + thr_ij
      pts = samples["points"][i]
      mask = np.all((pts >= lo) & (pts <= hi), axis=1)
      if not mask.any():
        return float("inf"), [], None
      d_i, idx = samples["trees"][j].query(
          pts[mask], k=1, distance_upper_bound=thr_ij
      )
      hit = d_i <= thr_ij
      if not hit.any():
        return float("inf"), [], None
      fids_hit = samples["face_ids"][i][mask][hit]
      best = int(np.argmin(d_i[hit]))
      seed = (int(fids_hit[best]), int(samples["face_ids"][j][idx[hit][best]]))
      return float(d_i[hit][best]), sorted(set(fids_hit.tolist())), seed

    def _near_faces(i, j):
      # Mesh pre-filter: returns (lower bound on the distance, faces of i,
      # faces of j, closest sample face pair). If the two solids come within
      # the near-miss band, the closest-point pair lies on these faces: each
      # surface point has a sample within margin_ij / 2, so its face has a
      # sample within `thr_ij` of the other solid's samples.
      margin_ij = _pair_margin(i, j)
      thr_ij = _NEAR_MISS_MAX_MM + margin_ij
      d_ij, faces_i, seed = _faces_near(i, j, thr_ij)
      if not faces_i:
        return thr_ij - margin_ij, [], [], None
      _, faces_j, _ = _faces_near(j, i, thr_ij)
      if not faces_j:
        return thr_ij - margin_ij, [], [], None
      return d_ij - margin_ij, faces_i, faces_j, seed

    def _compound(i, face_idx):
      from OCP.BRep import BRep_Builder
      from OCP.TopoDS import TopoDS_Compound

      comp = TopoDS_Compound()
      builder = BRep_Builder()
      builder.MakeCompound(comp)
      for f_idx in face_idx:
        builder.Add(comp, samples["faces"][i][f_idx])
      return comp

    records, bool_failed, dist_failed = [], [], []
    checked = dist_checked = pairs_checked = 0
    if not candidate_pairs:
      pairs_checked = total_pairs
    else:
      for i in range(n_sol):
        if budget_exceeded:
          break
        for j in range(i + 1, n_sol):
          if deadline is not None and _audit_time.monotonic() >= deadline:
            budget_exceeded = True
            break
          pairs_checked += 1
          if (i, j) not in candidate_set:
            continue
          lb_ij, faces_i, faces_j, seed = (0.0, None, None, None)
          if (
              samples is not None
              and samples["points"][i] is not None
              and samples["points"][j] is not None
          ):
            lb_ij, faces_i, faces_j, seed = _near_faces(i, j)
          # Exact surface distance first (it is 0 for touching or crossing
          # surfaces); the costly boolean only runs when it can find overlap.
          dss_failed = False
          if faces_i is None:
            dist_checked += 1
            dist_ij = _min_distance(solids[i], solids[j])
            dss_failed = dist_ij is None
          elif not faces_i or lb_ij > _NEAR_MISS_MAX_MM:
            dist_ij = None
          else:
            dist_checked += 1
            # Cheap check on the closest sampled face pair first: if those two
            # faces touch, the solids touch and the full face subsets are moot.
            dist_ij = _min_distance(
                samples["faces"][i][seed[0]], samples["faces"][j][seed[1]]
            )
            if dist_ij is None or dist_ij > _CONTACT_TOL_MM:
              dist_ij = _min_distance(
                  _compound(i, faces_i), _compound(j, faces_j)
              )
            dss_failed = dist_ij is None
            # The face subsets are exact for gaps inside the near-miss band.
            if dist_ij is not None and dist_ij > _NEAR_MISS_MAX_MM:
              lb_ij, dist_ij = _NEAR_MISS_MAX_MM, None
          if dss_failed:
            dist_failed.append([i, j])
          ax0, ay0, az0, ax1, ay1, az1 = aabbs[i]
          bx0, by0, bz0, bx1, by1, bz1 = aabbs[j]
          boxes_overlap = not (
              ax1 <= bx0 + 1e-4
              or bx1 <= ax0 + 1e-4
              or ay1 <= by0 + 1e-4
              or by1 <= ay0 + 1e-4
              or az1 <= bz0 + 1e-4
              or bz1 <= az0 + 1e-4
          )
          surfaces_touch = dss_failed or (
              dist_ij is not None and dist_ij <= _CONTACT_TOL_MM
          )
          vol_ij = area_ij = 0.0
          # Separated surfaces can only overlap if one solid sits inside the
          # other.
          if boxes_overlap and (
              surfaces_touch or _point_inside(i, j) or _point_inside(j, i)
          ):
            checked += 1
            common_op = _run_common_op(solids[i], solids[j])
            if common_op.IsDone():
              gp = GProp_GProps()
              BRepGProp.VolumeProperties_s(common_op.Shape(), gp)
              vol_ij = abs(float(gp.Mass()))
              if vol_ij > _OVERLAP_MIN_MM3:
                gp_s = GProp_GProps()
                BRepGProp.SurfaceProperties_s(common_op.Shape(), gp_s)
                area_ij = abs(float(gp_s.Mass()))
                dist_ij = 0.0
            else:
              bool_failed.append([i, j])
          records.append({
              "a": i,
              "b": j,
              "overlap_mm3": vol_ij,
              "overlap_area_mm2": area_ij,
              "distance_mm": dist_ij,
              "distance_lb_mm": max(lb_ij, 0.0),
          })

    rep = _summarize_contact_graph(
        volumes, records, declared, contact_tolerance_mm3=contact_tol
    )
    # Components with no measured neighbor: use the bounding-box gap to the
    # nearest solid outside the component as a lower bound on the gap.
    extra = []
    if not budget_exceeded:
      for comp in rep["disconnected_components"]:
        if comp["bridge_to_main"] is not None:
          continue
        members = set(comp["solid_indices"])
        for j in range(n_sol):
          if j not in members:
            for i in members:
              extra.append({
                  "a": min(i, j),
                  "b": max(i, j),
                  "distance_lb_mm": _aabb_gap(i, j),
              })
    if extra:
      rep = _summarize_contact_graph(
          volumes, records, declared, extra, contact_tolerance_mm3=contact_tol
      )
    rep["checked_pairs"] = checked
    rep["pairs_checked"] = pairs_checked
    rep["total_pairs"] = total_pairs
    rep["partial_audit"] = bool(budget_exceeded)
    rep["budget_exceeded"] = bool(budget_exceeded)
    rep["audit_budget_s"] = (
        round(budget_val, 3) if budget_val is not None else None
    )
    rep["audit_elapsed_s"] = round(_audit_time.monotonic() - t_start, 3)
    rep["distance_checked_pairs"] = dist_checked
    rep["mesh_prefilter"] = samples is not None
    rep["boolean_failed_pairs"] = bool_failed[:25]
    rep["distance_failed_pairs"] = dist_failed[:25]
    if budget_exceeded:
      rep[
          "warning"
      ] = (
          "Assembly interference audit reached its %.1fs time budget after"
          " checking %d/%d solid pair(s) (partial_audit=True). Exported STEP,"
          " metrology, and renders were preserved; pass"
          " run_interference_audit=False to skip auditing or set"
          " GEMCAD_INTERFERENCE_AUDIT_BUDGET_S to adjust the budget."
          % (
              budget_val if budget_val is not None else 0.0,
              pairs_checked,
              total_pairs,
          )
      )
    if bool_failed or dist_failed:
      # Fail closed: an unmeasured pair may hide an overlap or a gap.
      rep["interference_free"] = False
      rep["mechanically_connected"] = False
      rep["audit_error"] = (
          "BRepAlgoAPI_Common failed on %d pair(s); BRepExtrema distance"
          " failed on %d pair(s)" % (len(bool_failed), len(dist_failed))
      )
    enc_raw = []
    if enclosure_solid_indices is not None:
      if isinstance(enclosure_solid_indices, str):
        enc_raw = [
            int(tok.strip())
            for tok in enclosure_solid_indices.split(",")
            if tok.strip()
        ]
      else:
        enc_raw = [int(v) for v in enclosure_solid_indices]
    valid_enc = sorted({idx for idx in enc_raw if 0 <= idx < n_sol})
    invalid_enc = sorted({idx for idx in enc_raw if idx < 0 or idx >= n_sol})
    protruding_solids = []
    enc_bbox = None
    if valid_enc:
      c_tol = max(0.0, float(containment_tolerance_mm or 0.05))
      enc_x0 = min(aabbs[k][0] for k in valid_enc)
      enc_y0 = min(aabbs[k][1] for k in valid_enc)
      enc_z0 = min(aabbs[k][2] for k in valid_enc)
      enc_x1 = max(aabbs[k][3] for k in valid_enc)
      enc_y1 = max(aabbs[k][4] for k in valid_enc)
      enc_z1 = max(aabbs[k][5] for k in valid_enc)
      enc_bbox = [
          round(enc_x0, 4),
          round(enc_y0, 4),
          round(enc_z0, 4),
          round(enc_x1, 4),
          round(enc_y1, 4),
          round(enc_z1, 4),
      ]
      valid_enc_set = set(valid_enc)
      for i in range(n_sol):
        if i in valid_enc_set:
          continue
        sx0, sy0, sz0, sx1, sy1, sz1 = aabbs[i]
        overshoots = {}
        if enc_x0 - sx0 > c_tol:
          overshoots["-x_mm"] = round(enc_x0 - sx0, 4)
        if sx1 - enc_x1 > c_tol:
          overshoots["+x_mm"] = round(sx1 - enc_x1, 4)
        if enc_y0 - sy0 > c_tol:
          overshoots["-y_mm"] = round(enc_y0 - sy0, 4)
        if sy1 - enc_y1 > c_tol:
          overshoots["+y_mm"] = round(sy1 - enc_y1, 4)
        if enc_z0 - sz0 > c_tol:
          overshoots["-z_mm"] = round(enc_z0 - sz0, 4)
        if sz1 - enc_z1 > c_tol:
          overshoots["+z_mm"] = round(sz1 - enc_z1, 4)
        if overshoots:
          protruding_solids.append({
              "solid_index": i,
              "max_overshoot_mm": round(max(overshoots.values()), 4),
              "axis_overshoot_mm": overshoots,
              "solid_bbox_mm": [round(v, 4) for v in aabbs[i]],
          })
    rep["enclosure_solid_indices"] = valid_enc
    if invalid_enc:
      rep["invalid_enclosure_solid_indices"] = invalid_enc
    rep["enclosure_containment_checked"] = bool(valid_enc)
    rep["enclosure_bbox_mm"] = enc_bbox
    rep["protruding_solid_count"] = len(protruding_solids)
    rep["protruding_solids"] = protruding_solids[:50]
    rep["enclosure_contained"] = len(protruding_solids) == 0
    rep["spatial_audit_passed"] = bool(
        rep.get("interference_free", False)
        and rep.get("mechanically_connected", False)
        and not protruding_solids
        and not rep.get("audit_error")
        and not budget_exceeded
    )
    return rep
  except Exception as exc:
    return {
        "solid_count": 0,
        "checked_pairs": 0,
        "pairs_checked": 0,
        "total_pairs": 0,
        "partial_audit": False,
        "budget_exceeded": False,
        "colliding_pair_count": 0,
        "nominal_contact_pair_count": 0,
        "contact_tolerance_mm3": round(contact_tol, 4),
        "max_interference_volume_mm3": 0.0,
        "interference_free": False,
        "colliding_pairs": [],
        "nominal_contact_pairs": [],
        "mechanically_connected": False,
        "connected_component_count": 0,
        "enclosure_solid_indices": [],
        "enclosure_containment_checked": False,
        "enclosure_bbox_mm": None,
        "protruding_solid_count": 0,
        "protruding_solids": [],
        "enclosure_contained": False,
        "spatial_audit_passed": False,
        "audit_error": "%s: %s" % (type(exc).__name__, exc),
    }
