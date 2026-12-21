"""Opt-in geometric fastener clamp-stack and driver-access clearance audit.

Pure-stdlib geometric audit operating on tessellated STEP meshes from any CAD
suite (SOLIDWORKS, Siemens NX, PTC Creo, Onshape, Autodesk, CATIA, or
Build123d). For each declared fastener `{name, source_part, target_part,
origin_mm, axis, ...}`:
  1. Verifies the axis behind `origin_mm` reaches `source_part` and ahead
     reaches `target_part` (catches fasteners placed in free space).
  2. Verifies `source_part` and `target_part` are within `mating_gap_mm`
     (default 0.5 mm; per-fastener overridable for precision datums or
     intentional gasket/washer stacks).
  3. Sweeps a cylindrical driver envelope along `-axis` from `origin_mm` and
     flags obstructions by third-party parts, `target_part` beyond
     `target_entry_clearance_mm`, or overhanging roofs/walls of `source_part`
     beyond `source_flange_clearance_mm`.

All geometric thresholds are per-fastener overridable and scale sensibly from
`nominal_dia_mm` when omitted rather than hardcoding a single M3/3D-printing
scale across micro-electronics (M1.2) and heavy structural (M12+) assemblies.
Per-solid AABB pre-culling and optional `deadline_monotonic` keep assembly
audits bounded.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
import time
from typing import Any

from cad_checks import checker_contract
from cad_checks import mesh_bound

DEFAULT_DRIVER_DIA_MM = 8.0
DEFAULT_DRIVER_LENGTH_MM = 60.0
ORIGIN_REACH_MM = 20.0
ORIGIN_RADIAL_FACTOR = 0.75
ORIGIN_RADIAL_SLACK_MM = 0.5
SOURCE_FLANGE_CLEARANCE_MM = 15.0
TARGET_ENTRY_CLEARANCE_MM = 1.5
MATING_GAP_MM = 0.5
DEFAULT_MIN_HEAD_RADIAL_CLEARANCE_MM = 0.50
DEFAULT_MIN_THREAD_ENGAGEMENT_FACTOR = 1.20
DEFAULT_MIN_BLIND_BOTTOMING_MARGIN_MM = 1.00

VALID_HOLE_CLASSES: frozenset[str] = frozenset({
    "heat_set_insert",
    "press_fit_pin",
    "running_pivot",
    "clearance",
    "tapped",
})

_THREADED_FASTENER_KINDS: frozenset[str] = frozenset({
    "screw",
    "bolt",
    "shcs",
    "bhcs",
    "fhcs",
    "cap_screw",
    "machine_screw",
})

_STACKUP_SPEC_KEYS: frozenset[str] = frozenset({
    "head_dia_mm",
    "head_height_mm",
    "head_wall_clearance_mm",
    "head_protrusion_mm",
    "counterbore_depth_mm",
    "under_sliding_surface",
    "thread_engagement_mm",
    "shank_length_mm",
    "clamped_stack_mm",
    "blind_hole_depth_mm",
    "hole_class",
    "min_head_radial_clearance_mm",
    "min_engagement_factor",
    "min_bottoming_margin_mm",
})

_METRIC_DRIVER_DIA_MM: tuple[tuple[float, float], ...] = (
    (1.2, 3.0),
    (1.4, 3.5),
    (1.6, 4.0),
    (2.0, 4.5),
    (2.5, 5.5),
    (3.0, 6.0),
    (4.0, 7.5),
    (5.0, 9.0),
    (6.0, 10.5),
    (8.0, 13.0),
    (10.0, 16.0),
    (12.0, 19.0),
)


def _metric_driver_dia_mm(nom_dia_mm: float) -> float:
  for std_d, bit_d in _METRIC_DRIVER_DIA_MM:
    if abs(nom_dia_mm - std_d) <= 0.05:
      return bit_d
  return round(max(2.5, 1.5 * nom_dia_mm + 1.5), 2)


Point3 = tuple[float, float, float]
Aabb = tuple[float, float, float, float, float, float]


def _parse_positive_float(raw: Any, default: float) -> float | None:
  if raw is None:
    return default
  if isinstance(raw, bool):
    return None
  try:
    val = float(raw)
  except (TypeError, ValueError):
    return None
  if not math.isfinite(val) or val <= 0.0:
    return None
  return val


def _parse_non_negative_float(raw: Any, default: float) -> float | None:
  if raw is None:
    return default
  if isinstance(raw, bool):
    return None
  try:
    val = float(raw)
  except (TypeError, ValueError):
    return None
  if not math.isfinite(val) or val < 0.0:
    return None
  return val


def _parse_finite_vec3(raw: Any) -> Point3 | None:
  """Parses a 3D numeric vector and rejects non-finite or boolean values."""
  if not isinstance(raw, (list, tuple)) or len(raw) < 3:
    return None
  coords: list[float] = []
  for item in raw[:3]:
    if isinstance(item, bool):
      return None
    try:
      val = float(item)
    except (TypeError, ValueError):
      return None
    if not math.isfinite(val):
      return None
    coords.append(val)
  return (coords[0], coords[1], coords[2])


def _unit_vec(raw: Any) -> Point3 | None:
  vec = _parse_finite_vec3(raw)
  if vec is None:
    return None
  x, y, z = vec
  mag = math.sqrt(x * x + y * y + z * z)
  if not math.isfinite(mag) or mag <= 1e-12:
    return None
  return (x / mag, y / mag, z / mag)


def _compute_mesh_aabb(verts: Sequence[Sequence[float]]) -> Aabb:
  """Returns `(min_x, min_y, min_z, max_x, max_y, max_z)` for `verts`."""
  min_x = min_y = min_z = math.inf
  max_x = max_y = max_z = -math.inf
  for v in verts:
    vx, vy, vz = float(v[0]), float(v[1]), float(v[2])
    if vx < min_x:
      min_x = vx
    if vy < min_y:
      min_y = vy
    if vz < min_z:
      min_z = vz
    if vx > max_x:
      max_x = vx
    if vy > max_y:
      max_y = vy
    if vz > max_z:
      max_z = vz
  return (min_x, min_y, min_z, max_x, max_y, max_z)


def _cylinder_aabb(
    origin: Point3,
    direction: Point3,
    t_start: float,
    t_end: float,
    radius: float,
) -> Aabb:
  """Returns conservative world AABB enclosing a finite cylinder."""
  p0x = origin[0] + direction[0] * t_start
  p0y = origin[1] + direction[1] * t_start
  p0z = origin[2] + direction[2] * t_start
  p1x = origin[0] + direction[0] * t_end
  p1y = origin[1] + direction[1] * t_end
  p1z = origin[2] + direction[2] * t_end
  rx = radius * math.sqrt(max(0.0, 1.0 - direction[0] * direction[0]))
  ry = radius * math.sqrt(max(0.0, 1.0 - direction[1] * direction[1]))
  rz = radius * math.sqrt(max(0.0, 1.0 - direction[2] * direction[2]))
  return (
      min(p0x, p1x) - rx,
      min(p0y, p1y) - ry,
      min(p0z, p1z) - rz,
      max(p0x, p1x) + rx,
      max(p0y, p1y) + ry,
      max(p0z, p1z) + rz,
  )


def _aabbs_overlap(a: Aabb, b: Aabb, margin: float = 0.0) -> bool:
  return (
      a[0] <= b[3] + margin
      and a[3] >= b[0] - margin
      and a[1] <= b[4] + margin
      and a[4] >= b[1] - margin
      and a[2] <= b[5] + margin
      and a[5] >= b[2] - margin
  )


def _segment_triangle_distance(
    p0: Point3, p1: Point3, a: Point3, b: Point3, c: Point3
) -> float:
  """Returns minimum distance (or 0.0 if intersecting) from `p0p1` to `abc`."""
  if mesh_bound.segment_crosses_triangle(p0, p1, a, b, c):
    return 0.0
  return min(
      mesh_bound.point_triangle_distance(p0, a, b, c),
      mesh_bound.point_triangle_distance(p1, a, b, c),
      mesh_bound.segment_segment_distance(p0, p1, a, b),
      mesh_bound.segment_segment_distance(p0, p1, b, c),
      mesh_bound.segment_segment_distance(p0, p1, c, a),
  )


def _segment_mesh_distance(
    p0: Point3,
    p1: Point3,
    verts: Sequence[Sequence[float]],
    tris: Sequence[Sequence[int]],
) -> float:
  """Computes exact minimum Euclidean distance between segment `p0p1` and a mesh."""
  pts: list[Point3] = [(float(v[0]), float(v[1]), float(v[2])) for v in verts]
  n_v = len(pts)
  best = math.inf
  for tri in tris:
    if len(tri) < 3:
      continue
    i0, i1, i2 = int(tri[0]), int(tri[1]), int(tri[2])
    if not (0 <= i0 < n_v and 0 <= i1 < n_v and 0 <= i2 < n_v):
      continue
    d = _segment_triangle_distance(p0, p1, pts[i0], pts[i1], pts[i2])
    if d < best:
      best = d
      if best == 0.0:
        return 0.0
  return best


def _clip_polygon_halfspace(
    poly: Sequence[Point3],
    origin: Point3,
    direction: Point3,
    limit: float,
    *,
    keep_above: bool,
) -> list[Point3]:
  """Clips convex 3D polygon to one axial half-space along `direction`."""
  if not poly:
    return []

  def _signed(pt: Point3) -> float:
    proj = (
        (pt[0] - origin[0]) * direction[0]
        + (pt[1] - origin[1]) * direction[1]
        + (pt[2] - origin[2]) * direction[2]
    )
    return (proj - limit) if keep_above else (limit - proj)

  out: list[Point3] = []
  n = len(poly)
  for i in range(n):
    cur = poly[i]
    nxt = poly[(i + 1) % n]
    s_cur = _signed(cur)
    s_nxt = _signed(nxt)
    in_cur = s_cur >= -1e-9
    in_nxt = s_nxt >= -1e-9
    if in_cur:
      out.append(cur)
    if in_cur != in_nxt:
      denom = s_cur - s_nxt
      if abs(denom) > 1e-12:
        alpha = max(0.0, min(1.0, s_cur / denom))
        out.append((
            cur[0] + alpha * (nxt[0] - cur[0]),
            cur[1] + alpha * (nxt[1] - cur[1]),
            cur[2] + alpha * (nxt[2] - cur[2]),
        ))
  return out


def _cylinder_mesh_radial_clearance(
    origin: Point3,
    approach: Point3,
    t_start: float,
    t_end: float,
    verts: Sequence[Sequence[float]],
    tris: Sequence[Sequence[int]],
    *,
    mesh_aabb: Aabb | None = None,
    cull_radius: float | None = None,
) -> float:
  """Minimum radial distance from a finite flat-ended cylinder axis to a mesh.

  Clips every triangle to `[t_start, t_end]` along `approach` first so parts
  behind the cylinder start cap cannot leak into a capsule end-cap. When
  `mesh_aabb` and `cull_radius` are provided, skips meshes whose AABB is
  completely disjoint from the swept cylinder volume.

  Args:
    origin: Cylinder axis origin `(x, y, z)` in mm.
    approach: Unit vector pointing along the cylinder axis.
    t_start: Axial start coordinate along `approach` in mm.
    t_end: Axial end coordinate along `approach` in mm.
    verts: Mesh vertices `(x, y, z)` in mm.
    tris: Mesh triangle vertex indices `(i0, i1, i2)`.
    mesh_aabb: Optional precomputed mesh AABB for fast coarse rejection.
    cull_radius: Optional radial bound in mm paired with `mesh_aabb`.

  Returns:
    Minimum radial distance in mm from the clipped cylinder axis to the mesh,
    or `math.inf` if no triangles intersect the axial span or AABB.
  """
  if t_end <= t_start:
    return math.inf
  if mesh_aabb is not None and cull_radius is not None:
    cyl_box = _cylinder_aabb(origin, approach, t_start, t_end, cull_radius)
    if not _aabbs_overlap(mesh_aabb, cyl_box, margin=1e-3):
      return math.inf
  eps_slab = min(1e-4, 0.25 * (t_end - t_start))
  t_start_eff = t_start + eps_slab
  p0: Point3 = (
      origin[0] + approach[0] * t_start_eff,
      origin[1] + approach[1] * t_start_eff,
      origin[2] + approach[2] * t_start_eff,
  )
  p1: Point3 = (
      origin[0] + approach[0] * t_end,
      origin[1] + approach[1] * t_end,
      origin[2] + approach[2] * t_end,
  )
  pts: list[Point3] = [(float(v[0]), float(v[1]), float(v[2])) for v in verts]
  n_v = len(pts)
  tri_corners: list[tuple[Point3, Point3, Point3]] = []
  best = math.inf
  for tri in tris:
    if len(tri) < 3:
      continue
    i0, i1, i2 = int(tri[0]), int(tri[1]), int(tri[2])
    if not (0 <= i0 < n_v and 0 <= i1 < n_v and 0 <= i2 < n_v):
      continue
    a0, b0, c0 = pts[i0], pts[i1], pts[i2]
    tri_corners.append((a0, b0, c0))
    # Fast per-triangle open-slab axial rejection so flush coplanar faces at
    # t <= t_start (e.g. a third-party plate behind the screw head) never leak.
    pr0 = (
        (a0[0] - origin[0]) * approach[0]
        + (a0[1] - origin[1]) * approach[1]
        + (a0[2] - origin[2]) * approach[2]
    )
    pr1 = (
        (b0[0] - origin[0]) * approach[0]
        + (b0[1] - origin[1]) * approach[1]
        + (b0[2] - origin[2]) * approach[2]
    )
    pr2 = (
        (c0[0] - origin[0]) * approach[0]
        + (c0[1] - origin[1]) * approach[1]
        + (c0[2] - origin[2]) * approach[2]
    )
    if max(pr0, pr1, pr2) <= t_start_eff or min(pr0, pr1, pr2) > t_end + 1e-9:
      continue
    poly = _clip_polygon_halfspace(
        (a0, b0, c0), origin, approach, t_start_eff, keep_above=True
    )
    if len(poly) < 3:
      continue
    poly = _clip_polygon_halfspace(
        poly, origin, approach, t_end, keep_above=False
    )
    if len(poly) < 3:
      continue
    anchor = poly[0]
    for k in range(1, len(poly) - 1):
      d = _segment_triangle_distance(p0, p1, anchor, poly[k], poly[k + 1])
      if d < best:
        best = d
        if best == 0.0:
          return 0.0
  # Hollow-shell guard: if the driver cylinder lies strictly inside a closed
  # solid block without crossing any boundary triangle, distance is 0.0 mm.
  if best > 0.0 and len(tri_corners) >= 4:
    span = t_end - t_start_eff
    if span > 0.0:
      for frac in (0.02, 0.5, 0.98):
        ts = t_start_eff + frac * span
        sample: Point3 = (
            origin[0] + approach[0] * ts,
            origin[1] + approach[1] * ts,
            origin[2] + approach[2] * ts,
        )
        if mesh_aabb is not None and not (
            mesh_aabb[0] <= sample[0] <= mesh_aabb[3]
            and mesh_aabb[1] <= sample[1] <= mesh_aabb[4]
            and mesh_aabb[2] <= sample[2] <= mesh_aabb[5]
        ):
          continue
        if mesh_bound._point_in_closed_mesh(sample, tri_corners):
          return 0.0
  return best


def _find_matching_solids(
    name: str,
    indexed_meshes: Sequence[tuple[int, str, Mapping[str, Any], Aabb]],
) -> list[tuple[int, str, Mapping[str, Any], Aabb]]:
  exact = [entry for entry in indexed_meshes if entry[1] == name]
  if exact:
    return exact
  low = name.strip().lower()
  return [entry for entry in indexed_meshes if entry[1].strip().lower() == low]


def _parse_finite_float_strict(raw: Any) -> float | None:
  """Parses a finite, non-boolean float (allows negative values)."""
  if raw is None or isinstance(raw, bool):
    return None
  try:
    val = float(raw)
  except (TypeError, ValueError):
    return None
  if not math.isfinite(val):
    return None
  return val


def _stackup_spec_invalid_finding(
    fname: str, message: str, *, assumption_key: str
) -> dict[str, Any]:
  return checker_contract.contextualize_finding(
      {
          "code": "FASTENER-SPEC-INVALID",
          "severity": "error",
          "fastener": fname,
          "message": message,
      },
      failure_class=checker_contract.FAILURE_BLATANT,
      direction="invariant",
      assumption_key=assumption_key,
      assumption_source=checker_contract.SOURCE_INVARIANT,
      interpretation_hint=(
          "Supply valid, finite, non-boolean numeric values in fastener specs."
      ),
  )


def _audit_optional_fastener_stackup(
    spec: Mapping[str, Any],
    *,
    fname: str,
    origin: Point3,
    approach: Point3,
    nom_dia_explicit: float | None,
    indexed_meshes: Sequence[tuple[int, str, Mapping[str, Any], Aabb]],
    excluded_indices: frozenset[int],
    base_head_clr: float,
    has_ovr_head_clr: bool,
    base_eng_factor: float,
    has_ovr_eng_factor: bool,
    base_bot_margin: float,
    has_ovr_bot_margin: bool,
) -> tuple[list[dict[str, Any]], dict[str, Any], str | None]:
  """Evaluates opt-in head clearance, flushness, engagement, and hole class.

  Runs only when a fastener spec supplies optional stack-up fields so existing
  `fasteners_json` callers remain unchanged.

  Args:
    spec: Per-fastener JSON mapping.
    fname: Fastener display label.
    origin: Mating origin `[x, y, z]` in mm (fallback when `head_origin_mm` is
      omitted).
    approach: Unit vector pointing away from the fastener (`-axis`).
    nom_dia_explicit: Explicitly declared `nominal_dia_mm`, or `None` if unset.
    indexed_meshes: Pre-indexed `(solid_idx, name, mesh, aabb)` assembly meshes.
    excluded_indices: Solid indices belonging to source, target, clamped stack,
      or the fastener solid itself (skipped unless `adjacent_parts` is given).
    base_head_clr: Default minimum radial clearance around screw head in mm.
    has_ovr_head_clr: Whether `base_head_clr` came from an explicit override.
    base_eng_factor: Default minimum thread engagement factor (`* D`).
    has_ovr_eng_factor: Whether `base_eng_factor` came from an override.
    base_bot_margin: Default minimum blind-hole bottoming margin in mm.
    has_ovr_bot_margin: Whether `base_bot_margin` came from an override.

  Returns:
    Tuple `(findings, metrics_dict, hole_class_or_none)`.
  """
  f_findings: list[dict[str, Any]] = []
  metrics: dict[str, Any] = {}
  fkind = str(spec.get("fastener_kind") or "screw").strip().lower()
  is_threaded = fkind in _THREADED_FASTENER_KINDS

  raw_head_dia = spec.get("head_dia_mm")
  raw_head_height = spec.get("head_height_mm")
  head_dia = (
      _parse_positive_float(raw_head_dia, 0.0)
      if raw_head_dia is not None
      else None
  )
  head_height = (
      _parse_positive_float(raw_head_height, 0.0)
      if raw_head_height is not None
      else None
  )
  if raw_head_dia is not None and head_dia is None:
    f_findings.append(
        _stackup_spec_invalid_finding(
            fname,
            f"Fastener {fname!r}: Invalid head_dia_mm ({raw_head_dia!r});"
            " expected finite positive number.",
            assumption_key="min_head_radial_clearance_mm",
        )
    )
  if raw_head_height is not None and head_height is None:
    f_findings.append(
        _stackup_spec_invalid_finding(
            fname,
            f"Fastener {fname!r}: Invalid head_height_mm ({raw_head_height!r});"
            " expected finite positive number.",
            assumption_key="head_flushness",
        )
    )

  # Optional head radial clearance against adjacent walls/tracks.
  raw_req_head_clr = spec.get("min_head_radial_clearance_mm")
  has_explicit_head_clr = has_ovr_head_clr
  if raw_req_head_clr is not None:
    parsed_req = _parse_non_negative_float(raw_req_head_clr, base_head_clr)
    if parsed_req is None:
      f_findings.append(
          _stackup_spec_invalid_finding(
              fname,
              f"Fastener {fname!r}: Invalid min_head_radial_clearance_mm"
              f" ({raw_req_head_clr!r}); expected finite non-negative number.",
              assumption_key="min_head_radial_clearance_mm",
          )
      )
      req_head_clr = base_head_clr
    else:
      req_head_clr = parsed_req
      has_explicit_head_clr = True
  else:
    req_head_clr = base_head_clr

  head_wall_clr_mm: float | None = None
  raw_head_wall_clr = spec.get("head_wall_clearance_mm")
  if raw_head_wall_clr is not None:
    head_wall_clr_mm = _parse_finite_float_strict(raw_head_wall_clr)
    if head_wall_clr_mm is None:
      f_findings.append(
          _stackup_spec_invalid_finding(
              fname,
              f"Fastener {fname!r}: Invalid or non-finite"
              f" head_wall_clearance_mm ({raw_head_wall_clr!r}).",
              assumption_key="min_head_radial_clearance_mm",
          )
      )
  elif (
      head_dia is not None
      and head_dia > 0.0
      and head_height is not None
      and head_height > 0.0
      and indexed_meshes
  ):
    raw_head_origin = spec.get("head_origin_mm")
    head_origin = (
        _parse_finite_vec3(raw_head_origin)
        if raw_head_origin is not None
        else origin
    )
    if head_origin is None:
      f_findings.append(
          _stackup_spec_invalid_finding(
              fname,
              f"Fastener {fname!r}: Invalid head_origin_mm"
              f" ({raw_head_origin!r}) for head clearance sweep.",
              assumption_key="min_head_radial_clearance_mm",
          )
      )
    else:
      head_r = 0.5 * head_dia
      cull_r = head_r + req_head_clr
      raw_adj = spec.get("adjacent_parts")
      adjacent_names: set[str] = set()
      if isinstance(raw_adj, str):
        if raw_adj.strip():
          adjacent_names.add(raw_adj.strip().lower())
      elif isinstance(raw_adj, (list, tuple, set, frozenset)):
        adjacent_names = {
            str(n).strip().lower() for n in raw_adj if str(n or "").strip()
        }
      elif raw_adj is not None:
        f_findings.append(
            _stackup_spec_invalid_finding(
                fname,
                f"Fastener {fname!r}: Invalid adjacent_parts ({raw_adj!r});"
                " expected string or sequence of part names.",
                assumption_key="min_head_radial_clearance_mm",
            )
        )
      best_gap: float | None = None
      for solid_idx, nm, pmesh, paabb in indexed_meshes:
        if adjacent_names:
          if nm.strip().lower() not in adjacent_names:
            continue
        elif solid_idx in excluded_indices:
          continue
        radial_d = _cylinder_mesh_radial_clearance(
            head_origin,
            approach,
            0.0,
            head_height,
            pmesh["vertices"],
            pmesh["triangles"],
            mesh_aabb=paabb,
            cull_radius=cull_r,
        )
        gap = radial_d - head_r
        if best_gap is None or gap < best_gap:
          best_gap = gap
      if best_gap is not None and math.isfinite(best_gap):
        head_wall_clr_mm = best_gap

  if head_wall_clr_mm is not None:
    metrics["head_wall_clearance_mm"] = round(head_wall_clr_mm, 3)
    if head_wall_clr_mm < req_head_clr - 1e-4:
      f_findings.append(
          checker_contract.contextualize_threshold_finding(
              {
                  "code": "FASTENER-HEAD-CLEARANCE",
                  "severity": "error",
                  "fastener": fname,
                  "message": (
                      f"Fastener {fname!r}: Screw head radial clearance"
                      f" {head_wall_clr_mm:.3f} mm to adjacent wall/track is"
                      f" below minimum {req_head_clr:.3f} mm."
                  ),
              },
              measured=head_wall_clr_mm,
              threshold=req_head_clr,
              direction="min",
              unit="mm",
              borderline_pct=0.20,
              blatant_factor=2.5,
              assumption_key="min_head_radial_clearance_mm",
              assumption_source=checker_contract.source_if_explicit(
                  has_explicit_head_clr
              ),
              interpretation_hint=(
                  "Shift the bolt circle or pocket wall so the screw head"
                  f" clears adjacent walls by >= {req_head_clr:g} mm."
              ),
          )
      )

  # Optional head flushness below a counterbore / sliding surface.
  protrusion_mm: float | None = None
  raw_protrusion = spec.get("head_protrusion_mm")
  raw_cbore = spec.get("counterbore_depth_mm")
  raw_under_sliding = spec.get("under_sliding_surface")
  if raw_protrusion is not None:
    protrusion_mm = _parse_finite_float_strict(raw_protrusion)
    if protrusion_mm is None:
      f_findings.append(
          _stackup_spec_invalid_finding(
              fname,
              f"Fastener {fname!r}: Invalid or non-finite head_protrusion_mm"
              f" ({raw_protrusion!r}).",
              assumption_key="head_flushness",
          )
      )
  elif head_height is not None and head_height > 0.0:
    if raw_cbore is not None:
      cbore_depth = _parse_non_negative_float(raw_cbore, 0.0)
      if cbore_depth is None:
        f_findings.append(
            _stackup_spec_invalid_finding(
                fname,
                f"Fastener {fname!r}: Invalid counterbore_depth_mm"
                f" ({raw_cbore!r}); expected finite non-negative number.",
                assumption_key="head_flushness",
            )
        )
      elif bool(True if raw_under_sliding is None else raw_under_sliding):
        protrusion_mm = head_height - cbore_depth
    elif isinstance(raw_under_sliding, bool) and raw_under_sliding:
      protrusion_mm = head_height

  if protrusion_mm is not None:
    metrics["head_protrusion_mm"] = round(protrusion_mm, 3)
    if protrusion_mm > 1e-4:
      f_findings.append(
          checker_contract.contextualize_threshold_finding(
              {
                  "code": "FASTENER-HEAD-NOT-FLUSH",
                  "severity": "error",
                  "fastener": fname,
                  "message": (
                      f"Fastener {fname!r}: Screw head protrudes"
                      f" {protrusion_mm:.3f} mm above the sliding/flush"
                      " surface."
                  ),
              },
              measured=protrusion_mm,
              threshold=0.0,
              direction="max",
              unit="mm",
              is_physical_invariant=True,
              assumption_key="head_flushness",
              assumption_source=checker_contract.SOURCE_INVARIANT,
              interpretation_hint=(
                  "Deepen the counterbore/countersink or use a low-head/flat-"
                  "head fastener so the head sits flush below the sliding"
                  " plane."
              ),
          )
      )

  # Optional thread engagement (>= min_engagement_factor * nominal_dia_mm).
  engagement_mm: float | None = None
  raw_engagement = spec.get("thread_engagement_mm")
  if raw_engagement is not None:
    engagement_mm = _parse_finite_float_strict(raw_engagement)
    if engagement_mm is None:
      f_findings.append(
          _stackup_spec_invalid_finding(
              fname,
              f"Fastener {fname!r}: Invalid or non-finite thread_engagement_mm"
              f" ({raw_engagement!r}).",
              assumption_key="min_engagement_factor",
          )
      )
  elif (
      spec.get("shank_length_mm") is not None
      and spec.get("clamped_stack_mm") is not None
  ):
    shank_len = _parse_positive_float(spec.get("shank_length_mm"), 0.0)
    clamped_stack = _parse_non_negative_float(spec.get("clamped_stack_mm"), 0.0)
    if shank_len is None or clamped_stack is None:
      f_findings.append(
          _stackup_spec_invalid_finding(
              fname,
              f"Fastener {fname!r}: Invalid shank_length_mm"
              f" ({spec.get('shank_length_mm')!r}) or clamped_stack_mm"
              f" ({spec.get('clamped_stack_mm')!r}).",
              assumption_key="min_engagement_factor",
          )
      )
    else:
      engagement_mm = shank_len - clamped_stack

  if engagement_mm is not None:
    metrics["thread_engagement_mm"] = round(engagement_mm, 3)
    if is_threaded and nom_dia_explicit is not None and nom_dia_explicit > 0.0:
      raw_eng_factor = spec.get("min_engagement_factor")
      has_explicit_eng = has_ovr_eng_factor
      if raw_eng_factor is not None:
        parsed_eng = _parse_positive_float(raw_eng_factor, base_eng_factor)
        if parsed_eng is None:
          f_findings.append(
              _stackup_spec_invalid_finding(
                  fname,
                  f"Fastener {fname!r}: Invalid min_engagement_factor"
                  f" ({raw_eng_factor!r}); expected finite positive number.",
                  assumption_key="min_engagement_factor",
              )
          )
          eff_factor = base_eng_factor
        else:
          eff_factor = parsed_eng
          has_explicit_eng = True
      else:
        eff_factor = base_eng_factor
      min_eng_mm = eff_factor * nom_dia_explicit
      if engagement_mm < min_eng_mm - 1e-4:
        f_findings.append(
            checker_contract.contextualize_threshold_finding(
                {
                    "code": "FASTENER-INSUFFICIENT-ENGAGEMENT",
                    "severity": "error",
                    "fastener": fname,
                    "message": (
                        f"Fastener {fname!r} (M{nom_dia_explicit:g}): Thread"
                        f" engagement {engagement_mm:.2f} mm is below"
                        f" {eff_factor:g} x D ({min_eng_mm:.2f} mm)."
                    ),
                },
                measured=engagement_mm,
                threshold=min_eng_mm,
                direction="min",
                unit="mm",
                borderline_pct=0.15,
                blatant_factor=2.0,
                assumption_key="min_engagement_factor",
                assumption_source=checker_contract.source_if_explicit(
                    has_explicit_eng
                ),
                interpretation_hint=(
                    "Select a longer screw or thinner flange stack so thread"
                    f" engagement reaches >= {eff_factor:g} x D."
                ),
            )
        )

  # Optional blind-hole bottoming margin.
  raw_blind_depth = spec.get("blind_hole_depth_mm")
  if raw_blind_depth is not None:
    blind_depth = _parse_non_negative_float(raw_blind_depth, 0.0)
    if blind_depth is None:
      f_findings.append(
          _stackup_spec_invalid_finding(
              fname,
              f"Fastener {fname!r}: Invalid blind_hole_depth_mm"
              f" ({raw_blind_depth!r}); expected finite non-negative number.",
              assumption_key="min_bottoming_margin_mm",
          )
      )
    elif engagement_mm is not None:
      bottoming_margin_mm = blind_depth - engagement_mm
      metrics["bottoming_margin_mm"] = round(bottoming_margin_mm, 3)
      raw_bot_margin = spec.get("min_bottoming_margin_mm")
      has_explicit_bot = has_ovr_bot_margin
      if raw_bot_margin is not None:
        parsed_bot = _parse_non_negative_float(raw_bot_margin, base_bot_margin)
        if parsed_bot is None:
          f_findings.append(
              _stackup_spec_invalid_finding(
                  fname,
                  f"Fastener {fname!r}: Invalid min_bottoming_margin_mm"
                  f" ({raw_bot_margin!r}); expected finite non-negative"
                  " number.",
                  assumption_key="min_bottoming_margin_mm",
              )
          )
          req_bot = base_bot_margin
        else:
          req_bot = parsed_bot
          has_explicit_bot = True
      else:
        req_bot = base_bot_margin
      if bottoming_margin_mm < req_bot - 1e-4:
        f_findings.append(
            checker_contract.contextualize_threshold_finding(
                {
                    "code": "FASTENER-BLIND-BOTTOMING",
                    "severity": "error",
                    "fastener": fname,
                    "message": (
                        f"Fastener {fname!r}: Blind-hole bottoming margin"
                        f" {bottoming_margin_mm:.2f} mm is below minimum"
                        f" {req_bot:.2f} mm (risk of bottoming out before"
                        " clamping)."
                    ),
                },
                measured=bottoming_margin_mm,
                threshold=req_bot,
                direction="min",
                unit="mm",
                borderline_pct=0.25,
                blatant_factor=2.5,
                assumption_key="min_bottoming_margin_mm",
                assumption_source=checker_contract.source_if_explicit(
                    has_explicit_bot
                ),
                interpretation_hint=(
                    "Deepen the blind pilot hole or shorten the fastener by"
                    f" one standard length step for >= {req_bot:g} mm bottom"
                    " margin."
                ),
            )
        )

  # Optional hole manufacturing classification tag.
  hole_class: str | None = None
  if spec.get("hole_class") is not None:
    raw_hc = str(spec.get("hole_class") or "").strip().lower()
    if raw_hc in VALID_HOLE_CLASSES:
      hole_class = raw_hc
      metrics["hole_class"] = hole_class
    else:
      f_findings.append(
          _stackup_spec_invalid_finding(
              fname,
              f"Fastener {fname!r}: Invalid hole_class {raw_hc!r}; expected one"
              f" of {sorted(VALID_HOLE_CLASSES)}.",
              assumption_key="hole_class",
          )
      )

  return f_findings, metrics, hole_class


def audit_fasteners_on_meshes(
    fasteners: Sequence[Mapping[str, Any]],
    part_meshes: Sequence[Mapping[str, Any]],
    *,
    deadline_monotonic: float | None = None,
    defaults_override: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Audits fastener seating, mating gap, and screwdriver clearance on meshes.

  Args:
    fasteners: Sequence of fastener spec dicts with `name`, `source_part`,
      `target_part`, `origin_mm` `[x, y, z]`, `axis` `[dx, dy, dz]` (pointing
      from source into target), optional overrides (`nominal_dia_mm`,
      `driver_dia_mm`, `driver_length_mm`, `mating_gap_mm`,
      `source_flange_clearance_mm`, `target_entry_clearance_mm`,
      `origin_reach_mm`, `origin_tol_mm`), and optional stack-up fields
      (`head_dia_mm`, `head_height_mm`, `head_origin_mm` on the under-head
      seating face when `clamped_stack_mm` is non-zero since `origin_mm` is the
      mating plane, `adjacent_parts`, `head_wall_clearance_mm`,
      `head_protrusion_mm`, `counterbore_depth_mm`, `under_sliding_surface`,
      `thread_engagement_mm`, `shank_length_mm`, `clamped_stack_mm`,
      `blind_hole_depth_mm`, `hole_class`, `min_head_radial_clearance_mm`,
      `min_engagement_factor`, `min_bottoming_margin_mm`).
    part_meshes: Sequence of `{name, vertices, triangles}` mesh dicts.
    deadline_monotonic: Optional `time.monotonic()` cutoff to bound runtime.
    defaults_override: Optional checker-wide default overrides for
      `mating_gap_mm`, `driver_dia_mm`, `driver_length_mm`,
      `source_flange_clearance_mm`, `target_entry_clearance_mm`,
      `origin_reach_mm`, `origin_tol_mm`, `min_head_radial_clearance_mm`,
      `min_engagement_factor`, `min_bottoming_margin_mm` (per-fastener fields
      take precedence).

  Returns:
    Structured fastener audit dictionary with `passed`, `fasteners_checked`,
    `partial`, `assumptions`, `failure_context`, `results`, and `findings`.
  """
  ovr = defaults_override if isinstance(defaults_override, Mapping) else {}

  def _parse_ovr(
      key: str,
      parser: Any,
      default_val: float,
  ) -> tuple[float, bool]:
    raw_val = ovr.get(key)
    if raw_val is None:
      return default_val, False
    parsed = parser(raw_val, default_val)
    if parsed is None:
      return default_val, False
    return parsed, True

  base_mating_gap, has_ovr_mating_gap = _parse_ovr(
      "mating_gap_mm", _parse_non_negative_float, MATING_GAP_MM
  )
  base_driver_dia, has_ovr_driver_dia = _parse_ovr(
      "driver_dia_mm", _parse_positive_float, DEFAULT_DRIVER_DIA_MM
  )
  base_driver_len, has_ovr_driver_len = _parse_ovr(
      "driver_length_mm", _parse_positive_float, DEFAULT_DRIVER_LENGTH_MM
  )
  base_flange_clr, has_ovr_flange_clr = _parse_ovr(
      "source_flange_clearance_mm",
      _parse_non_negative_float,
      SOURCE_FLANGE_CLEARANCE_MM,
  )
  base_target_clr, has_ovr_target_clr = _parse_ovr(
      "target_entry_clearance_mm",
      _parse_non_negative_float,
      TARGET_ENTRY_CLEARANCE_MM,
  )
  base_origin_reach, _ = _parse_ovr(
      "origin_reach_mm", _parse_positive_float, ORIGIN_REACH_MM
  )
  parsed_ovr_origin_tol, has_ovr_origin_tol = _parse_ovr(
      "origin_tol_mm", _parse_positive_float, 1.5
  )
  base_head_clr, has_ovr_head_clr = _parse_ovr(
      "min_head_radial_clearance_mm",
      _parse_non_negative_float,
      DEFAULT_MIN_HEAD_RADIAL_CLEARANCE_MM,
  )
  base_eng_factor, has_ovr_eng_factor = _parse_ovr(
      "min_engagement_factor",
      _parse_positive_float,
      DEFAULT_MIN_THREAD_ENGAGEMENT_FACTOR,
  )
  base_bot_margin, has_ovr_bot_margin = _parse_ovr(
      "min_bottoming_margin_mm",
      _parse_non_negative_float,
      DEFAULT_MIN_BLIND_BOTTOMING_MARGIN_MM,
  )

  indexed_meshes: list[tuple[int, str, Mapping[str, Any], Aabb]] = []
  for idx, mesh in enumerate(part_meshes):
    if not isinstance(mesh, Mapping):
      continue
    nm = str(mesh.get("name") or f"solid_{idx}")
    verts = mesh.get("vertices")
    tris = mesh.get("triangles")
    if verts and tris:
      indexed_meshes.append((idx, nm, mesh, _compute_mesh_aabb(verts)))

  findings: list[dict[str, Any]] = []
  results: list[dict[str, Any]] = []
  effective_origin_tols: list[float] = []
  hole_class_counts: dict[str, int] = {k: 0 for k in sorted(VALID_HOLE_CLASSES)}
  unclassified_count = 0
  any_hole_class = False
  any_stackup_checked = False
  partial = False

  for idx, spec in enumerate(fasteners):
    if not isinstance(spec, Mapping):
      continue
    if (
        deadline_monotonic is not None
        and time.monotonic() >= deadline_monotonic
    ):
      partial = True
      findings.append(
          checker_contract.contextualize_finding(
              {
                  "code": "FASTENER-TIME-BUDGET",
                  "severity": "warning",
                  "message": (
                      "Fastener audit reached the time budget after checking"
                      f" {len(results)} of {len(fasteners)} fastener(s)."
                  ),
              },
              failure_class=checker_contract.FAILURE_CONTEXTUAL,
              measured=float(len(results)),
              threshold=float(len(fasteners)),
              direction="min",
              unit="count",
              assumption_key="timeout_s",
              assumption_source=checker_contract.SOURCE_DEFAULT,
              interpretation_hint=(
                  "Time budget expired before auditing every fastener; retry"
                  " with a higher `timeout_s` or audit a smaller subset."
              ),
          )
      )
      break

    fname = str(spec.get("name") or spec.get("id") or f"fastener_{idx}")
    src_name = str(spec.get("source_part") or "").strip()
    tgt_name = str(spec.get("target_part") or "").strip()
    fastener_part_name = str(
        spec.get("part") or spec.get("fastener_part") or ""
    ).strip()
    raw_clamped = spec.get("clamped_parts") or spec.get("intermediate_parts")
    clamped_part_names = (
        [str(p).strip() for p in raw_clamped if str(p).strip()]
        if isinstance(raw_clamped, (list, tuple))
        else []
    )
    raw_origin = spec.get("origin_mm")
    raw_axis = spec.get("axis")

    explicit_nom = spec.get("nominal_dia_mm") is not None
    explicit_driver_dia = spec.get("driver_dia_mm") is not None
    nom_dia_parsed = (
        _parse_positive_float(spec.get("nominal_dia_mm"), 0.0)
        if explicit_nom
        else None
    )
    if explicit_driver_dia:
      driver_dia = _parse_positive_float(
          spec.get("driver_dia_mm"), base_driver_dia
      )
      driver_dia_src = checker_contract.SOURCE_EXPLICIT
      driver_dia_source_label = "explicit"
    elif has_ovr_driver_dia:
      driver_dia = base_driver_dia
      driver_dia_src = checker_contract.SOURCE_EXPLICIT
      driver_dia_source_label = "explicit"
    elif nom_dia_parsed is not None:
      # Use standard metric bit/socket OD table rather than assuming a single
      # 8 mm screwdriver across micro-electronics (M1.2) and heavy bolts (M8+).
      driver_dia = _metric_driver_dia_mm(nom_dia_parsed)
      driver_dia_src = checker_contract.SOURCE_DERIVED
      driver_dia_source_label = "scaled_from_nominal_dia"
    else:
      driver_dia = base_driver_dia
      driver_dia_src = checker_contract.SOURCE_DEFAULT
      driver_dia_source_label = "default"

    driver_len = _parse_positive_float(
        spec.get("driver_length_mm"), base_driver_len
    )
    if explicit_nom:
      nom_dia = nom_dia_parsed
    else:
      nom_dia = (driver_dia * 0.5) if driver_dia is not None else 2.0

    # Scale default source flange clearance for micro screws (< M3) while
    # preserving the full 15 mm allowance for M3+ structural flanges.
    if spec.get("source_flange_clearance_mm") is not None:
      source_flange_clr = _parse_non_negative_float(
          spec.get("source_flange_clearance_mm"), base_flange_clr
      )
    elif has_ovr_flange_clr:
      source_flange_clr = base_flange_clr
    elif explicit_nom and nom_dia is not None:
      source_flange_clr = min(
          SOURCE_FLANGE_CLEARANCE_MM, max(3.0, 5.0 * nom_dia)
      )
    else:
      source_flange_clr = base_flange_clr

    mating_gap_limit = _parse_non_negative_float(
        spec.get("mating_gap_mm"), base_mating_gap
    )
    mating_gap_src = checker_contract.source_if_explicit(
        spec.get("mating_gap_mm") is not None or has_ovr_mating_gap
    )
    target_entry_clr = _parse_non_negative_float(
        spec.get("target_entry_clearance_mm"), base_target_clr
    )
    origin_reach = _parse_positive_float(
        spec.get("origin_reach_mm"), base_origin_reach
    )
    default_origin_tol = (
        max(ORIGIN_RADIAL_FACTOR * nom_dia + ORIGIN_RADIAL_SLACK_MM, 1.5)
        if nom_dia is not None
        else 1.5
    )
    if spec.get("origin_tol_mm") is not None:
      origin_tol = _parse_positive_float(
          spec.get("origin_tol_mm"), default_origin_tol
      )
      origin_tol_src = checker_contract.SOURCE_EXPLICIT
    elif has_ovr_origin_tol:
      origin_tol = parsed_ovr_origin_tol
      origin_tol_src = checker_contract.SOURCE_EXPLICIT
    else:
      origin_tol = default_origin_tol
      origin_tol_src = (
          checker_contract.SOURCE_DERIVED
          if explicit_nom
          else checker_contract.SOURCE_DEFAULT
      )

    f_findings: list[dict[str, Any]] = []
    origin = _parse_finite_vec3(raw_origin)
    axis = _unit_vec(raw_axis)
    if (
        origin is None
        or axis is None
        or driver_dia is None
        or driver_len is None
        or nom_dia is None
        or mating_gap_limit is None
        or source_flange_clr is None
        or target_entry_clr is None
        or origin_reach is None
        or origin_tol is None
    ):
      f_findings.append(
          checker_contract.contextualize_finding(
              {
                  "code": "FASTENER-SPEC-INVALID",
                  "severity": "error",
                  "fastener": fname,
                  "message": (
                      f"Fastener {fname!r} requires finite 3D `origin_mm`,"
                      " finite non-zero `axis`, and valid numeric"
                      " clearance/diameter fields."
                  ),
              },
              failure_class=checker_contract.FAILURE_BLATANT,
              direction="invariant",
              assumption_source=checker_contract.SOURCE_INVARIANT,
              interpretation_hint=(
                  "Malformed fastener specification; fix `origin_mm`, `axis`,"
                  " or numeric clearance fields in `fasteners_json`."
              ),
          )
      )
      findings.extend(f_findings)
      results.append({"name": fname, "passed": False, "findings": f_findings})
      unclassified_count += 1
      continue

    approach: Point3 = (-axis[0], -axis[1], -axis[2])

    src_hits = _find_matching_solids(src_name, indexed_meshes)
    tgt_hits = _find_matching_solids(tgt_name, indexed_meshes)
    if not src_hits or not tgt_hits:
      missing = [
          part
          for part, hits in ((src_name, src_hits), (tgt_name, tgt_hits))
          if not hits
      ]
      f_findings.append(
          checker_contract.contextualize_finding(
              {
                  "code": "FASTENER-PART-MISSING",
                  "severity": "error",
                  "fastener": fname,
                  "message": (
                      f"Fastener {fname!r} references missing mesh part(s):"
                      f" {missing}."
                  ),
              },
              failure_class=checker_contract.FAILURE_BLATANT,
              direction="invariant",
              assumption_source=checker_contract.SOURCE_INVARIANT,
              interpretation_hint=(
                  "Declared part name did not match any solid in the STEP;"
                  " check exact solid names in the STEP summary."
              ),
          )
      )
      findings.extend(f_findings)
      results.append({"name": fname, "passed": False, "findings": f_findings})
      unclassified_count += 1
      continue

    src_key = src_hits[0][1]
    tgt_key = tgt_hits[0][1]
    src_indices = {solid_idx for solid_idx, _, _, _ in src_hits}
    tgt_indices = {solid_idx for solid_idx, _, _, _ in tgt_hits}
    fastener_part_indices = (
        {
            solid_idx
            for solid_idx, _, _, _ in _find_matching_solids(
                fastener_part_name, indexed_meshes
            )
        }
        if fastener_part_name
        else set()
    )
    clamped_indices: set[int] = set()
    for cname in clamped_part_names:
      for solid_idx, _, _, _ in _find_matching_solids(cname, indexed_meshes):
        clamped_indices.add(solid_idx)
    effective_origin_tols.append(round(origin_tol, 3))

    # 1. Axis proximity check to source (along -axis) and target (along +axis).
    src_end: Point3 = (
        origin[0] + approach[0] * origin_reach,
        origin[1] + approach[1] * origin_reach,
        origin[2] + approach[2] * origin_reach,
    )
    tgt_end: Point3 = (
        origin[0] + axis[0] * origin_reach,
        origin[1] + axis[1] * origin_reach,
        origin[2] + axis[2] * origin_reach,
    )
    src_axis_dist = min(
        _segment_mesh_distance(
            origin, src_end, smesh["vertices"], smesh["triangles"]
        )
        for _, _, smesh, _ in src_hits
    )
    tgt_axis_dist = min(
        _segment_mesh_distance(
            origin, tgt_end, tmesh["vertices"], tmesh["triangles"]
        )
        for _, _, tmesh, _ in tgt_hits
    )
    for axis_dir, role, part_key, axis_dist, hint in (
        (
            "approach",
            "source_part",
            src_key,
            src_axis_dist,
            (
                "Large miss (>3x tolerance) indicates a wrong fastener"
                " coordinate/axis or missing boss; a small miss can occur on"
                " oversized clearance slots (override `origin_tol_mm`)."
            ),
        ),
        (
            "forward",
            "target_part",
            tgt_key,
            tgt_axis_dist,
            (
                "Large miss indicates misaligned target hole/boss or flipped"
                " `axis`; a small miss may reflect an oversized slot or long"
                " spacer (check `origin_reach_mm` / `origin_tol_mm`)."
            ),
        ),
    ):
      if axis_dist > origin_tol:
        f_findings.append(
            checker_contract.contextualize_threshold_finding(
                {
                    "code": "FASTENER-ORIGIN-UNSEATED",
                    "severity": "error",
                    "fastener": fname,
                    "message": (
                        f"Fastener {fname!r} {axis_dir} axis misses {role}"
                        f" {part_key!r} by {axis_dist:.2f} mm (limit"
                        f" {origin_tol:.2f} mm)."
                    ),
                },
                measured=axis_dist,
                threshold=origin_tol,
                direction="max",
                unit="mm",
                borderline_pct=0.35,
                blatant_factor=3.0,
                measured_round=3,
                threshold_round=3,
                assumption_key="origin_tol_mm",
                assumption_source=origin_tol_src,
                interpretation_hint=hint,
            )
        )

    # 2. Mating gap between source_part and target_part (<= mating_gap_limit).
    all_pairs_proven_gap = True
    gap_truncated = False
    min_proven_gap_mm = math.inf
    for _, _, smesh, _ in src_hits:
      for _, _, tmesh, _ in tgt_hits:
        gap_bound = mesh_bound.mesh_distance_exceeds(
            smesh["vertices"],
            smesh["triangles"],
            tmesh["vertices"],
            tmesh["triangles"],
            mating_gap_limit,
        )
        if gap_bound.truncated:
          gap_truncated = True
          all_pairs_proven_gap = False
          break
        if not gap_bound.proven:
          all_pairs_proven_gap = False
          break
        min_proven_gap_mm = min(min_proven_gap_mm, gap_bound.lower_bound_mm)
      if not all_pairs_proven_gap:
        break

    # Support 3-part clamped stacks (source -> spacer/washer -> target): if an
    # intermediate solid sits on the fastener axis and contacts both source and
    # target within `mating_gap_limit`, treat the stack as continuously mated.
    if all_pairs_proven_gap and math.isfinite(min_proven_gap_mm):
      for solid_idx, _, pmesh, _ in indexed_meshes:
        if (
            solid_idx in src_indices
            or solid_idx in tgt_indices
            or solid_idx in fastener_part_indices
        ):
          continue
        if (
            _segment_mesh_distance(
                src_end, tgt_end, pmesh["vertices"], pmesh["triangles"]
            )
            > origin_tol
        ):
          continue
        touches_src = any(
            not mesh_bound.mesh_distance_exceeds(
                smesh["vertices"],
                smesh["triangles"],
                pmesh["vertices"],
                pmesh["triangles"],
                mating_gap_limit,
            ).proven
            for _, _, smesh, _ in src_hits
        )
        if not touches_src:
          continue
        touches_tgt = any(
            not mesh_bound.mesh_distance_exceeds(
                pmesh["vertices"],
                pmesh["triangles"],
                tmesh["vertices"],
                tmesh["triangles"],
                mating_gap_limit,
            ).proven
            for _, _, tmesh, _ in tgt_hits
        )
        if touches_tgt:
          clamped_indices.add(solid_idx)
          all_pairs_proven_gap = False
          break

    if gap_truncated:
      partial = True
      f_findings.append(
          checker_contract.contextualize_finding(
              {
                  "code": "FASTENER-GAP-UNVERIFIED",
                  "severity": "warning",
                  "fastener": fname,
                  "message": (
                      f"Mating gap check for {fname!r} between {src_key!r} and"
                      f" {tgt_key!r} exceeded candidate triangle pair cap and"
                      " could not be certified."
                  ),
              },
              failure_class=checker_contract.FAILURE_CONTEXTUAL,
              direction="invariant",
              assumption_key="mating_gap_mm",
              assumption_source=mating_gap_src,
              interpretation_hint=(
                  "High-triangle mesh pair exceeded the conservative distance"
                  " cap; verify seating directly in native CAD or coarsen the"
                  " tessellation."
              ),
          )
      )
    elif all_pairs_proven_gap and math.isfinite(min_proven_gap_mm):
      f_cls, m_ratio = checker_contract.classify_threshold_breach(
          min_proven_gap_mm,
          mating_gap_limit if mating_gap_limit > 0.0 else 0.5,
          direction="max",
          borderline_pct=0.35,
          blatant_factor=4.0,
      )
      f_findings.append(
          checker_contract.contextualize_finding(
              {
                  "code": "FASTENER-MATING-GAP",
                  "severity": "error",
                  "fastener": fname,
                  "message": (
                      f"Fastener {fname!r} joins {src_key!r} and {tgt_key!r},"
                      " which are separated by at least"
                      f" {min_proven_gap_mm:.2f} mm (max mating gap"
                      f" {mating_gap_limit:.2f} mm)."
                  ),
              },
              failure_class=f_cls,
              measured=round(min_proven_gap_mm, 3),
              threshold=round(mating_gap_limit, 3),
              direction="max",
              unit="mm",
              margin_ratio=(m_ratio if mating_gap_limit > 0.0 else None),
              assumption_key="mating_gap_mm",
              assumption_source=mating_gap_src,
              interpretation_hint=(
                  "Check whether the gap is a real unseated/floating part or an"
                  " intentional gasket, washer, standoff, or elastomer isolator"
                  " (if intentional, set `mating_gap_mm` accordingly)."
              ),
          )
      )

    # 3. Swept flat-ended cylindrical driver clearance along `approach` (-axis).
    driver_radius = 0.5 * driver_dia
    blocked_by: list[str] = []
    for solid_idx, part_k, pmesh, paabb in indexed_meshes:
      if solid_idx in fastener_part_indices:
        # Modeled 3D screw solid does not block its own screwdriver.
        continue
      if solid_idx in src_indices or solid_idx in clamped_indices:
        t_start, zone = source_flange_clr, "source"
      elif solid_idx in tgt_indices:
        t_start, zone = target_entry_clr, "target"
      else:
        t_start, zone = 0.0, "other"
      if driver_len <= t_start:
        continue
      d = _cylinder_mesh_radial_clearance(
          origin,
          approach,
          t_start,
          driver_len,
          pmesh["vertices"],
          pmesh["triangles"],
          mesh_aabb=paabb,
          cull_radius=driver_radius,
      )
      if d >= driver_radius - 1e-3:
        continue
      if part_k not in blocked_by:
        blocked_by.append(part_k)
      if zone == "source":
        f_code = "FASTENER-SOURCE-OVERHANG"
        msg = (
            f"Overhanging feature on {part_k!r} blocks Ø{driver_dia:g} mm"
            f" driver approach for {fname!r} beyond {source_flange_clr:g} mm"
            f" flange allowance (clearance {d:.2f} mm < radius"
            f" {driver_radius:.2f} mm)."
        )
        hint = (
            "Zero/tiny radial clearance means solid geometry sits directly over"
            " the screw head; borderline clearance may clear with a slimmer bit"
            " or shorter L-key (override"
            " `driver_dia_mm`/`driver_length_mm`/`source_flange_clearance_mm`)."
        )
      elif zone == "target":
        f_code = "FASTENER-DRIVER-BLOCKED"
        msg = (
            f"Target part {part_k!r} blocks Ø{driver_dia:g} mm driver approach"
            f" for {fname!r} (radial clearance {d:.2f} mm)."
        )
        hint = (
            "Check whether `axis` is inverted (pointing out of the part) or"
            " target geometry genuinely blocks tool access; borderline clips"
            " can be tested with exact bit diameter (`driver_dia_mm`)."
        )
      else:
        f_code = "FASTENER-DRIVER-BLOCKED"
        msg = (
            f"Part {part_k!r} obstructs Ø{driver_dia:g} mm driver approach for"
            f" {fname!r} (radial clearance {d:.2f} mm < radius"
            f" {driver_radius:.2f} mm)."
        )
        hint = (
            "Neighboring part enters the swept tool cylinder; verify assembly"
            " sequence (is the blocker installed AFTER this fastener?) or check"
            " exact tool OD (`driver_dia_mm`)."
        )
      f_findings.append(
          checker_contract.contextualize_threshold_finding(
              {
                  "code": f_code,
                  "severity": "error",
                  "fastener": fname,
                  "blocker": part_k,
                  "message": msg,
              },
              measured=d,
              threshold=driver_radius,
              direction="min",
              unit="mm",
              borderline_pct=0.20,
              blatant_factor=3.0,
              measured_round=3,
              threshold_round=3,
              assumption_key="driver_dia_mm",
              assumption_source=driver_dia_src,
              interpretation_hint=hint,
          )
      )

    # 4. Optional head clearance, flushness, thread engagement, bottoming, and
    # hole-class checks when stack-up fields are supplied on the fastener spec.
    stackup_metrics: dict[str, Any] = {}
    if any(spec.get(k) is not None for k in _STACKUP_SPEC_KEYS):
      any_stackup_checked = True
      excluded_indices = frozenset(
          src_indices | tgt_indices | fastener_part_indices | clamped_indices
      )
      s_findings, stackup_metrics, parsed_hc = _audit_optional_fastener_stackup(
          spec,
          fname=fname,
          origin=origin,
          approach=approach,
          nom_dia_explicit=nom_dia_parsed,
          indexed_meshes=indexed_meshes,
          excluded_indices=excluded_indices,
          base_head_clr=base_head_clr,
          has_ovr_head_clr=has_ovr_head_clr,
          base_eng_factor=base_eng_factor,
          has_ovr_eng_factor=has_ovr_eng_factor,
          base_bot_margin=base_bot_margin,
          has_ovr_bot_margin=has_ovr_bot_margin,
      )
      f_findings.extend(s_findings)
      if parsed_hc is not None:
        any_hole_class = True
        hole_class_counts[parsed_hc] += 1
      else:
        unclassified_count += 1
    else:
      unclassified_count += 1

    findings.extend(f_findings)
    res_entry: dict[str, Any] = {
        "name": fname,
        "source_part": src_key,
        "target_part": tgt_key,
        "passed": not f_findings,
        "source_axis_dist_mm": round(src_axis_dist, 3),
        "target_axis_dist_mm": round(tgt_axis_dist, 3),
        "driver_dia_mm": driver_dia,
        "driver_length_mm": driver_len,
        "blocked_by": blocked_by,
        "assumptions_used": {
            "mating_gap_mm": mating_gap_limit,
            "source_flange_clearance_mm": round(source_flange_clr, 3),
            "target_entry_clearance_mm": target_entry_clr,
            "origin_reach_mm": origin_reach,
            "origin_tol_mm": round(origin_tol, 3),
            "driver_dia_source": driver_dia_source_label,
        },
        "findings": f_findings,
    }
    if stackup_metrics:
      res_entry.update(stackup_metrics)
    results.append(res_entry)

  default_reported_origin_tol = round(
      max(
          ORIGIN_RADIAL_FACTOR * (base_driver_dia * 0.5)
          + ORIGIN_RADIAL_SLACK_MM,
          1.5,
      ),
      3,
  )
  if has_ovr_origin_tol:
    reported_origin_tol = parsed_ovr_origin_tol
  elif effective_origin_tols:
    reported_origin_tol = max(effective_origin_tols)
  else:
    reported_origin_tol = default_reported_origin_tol

  assumptions = {
      "mating_gap_mm": checker_contract.assumption(
          name="mating_gap_mm",
          value=base_mating_gap,
          default=MATING_GAP_MM,
          unit="mm",
          source=checker_contract.source_if_explicit(has_ovr_mating_gap),
          intended_use="Max flush air gap between clamped source/target faces.",
          how_to_override=(
              "fasteners_json[i]['mating_gap_mm'] or"
              " assumptions_json['mating_gap_mm']"
          ),
          when_to_change=(
              "Tighten to 0.05-0.15 mm on CNC datums; raise to 1-3 mm for"
              " gaskets, washers, or rubber isolators."
          ),
      ),
      "driver_dia_mm": checker_contract.assumption(
          name="driver_dia_mm",
          value=base_driver_dia,
          default=DEFAULT_DRIVER_DIA_MM,
          unit="mm",
          source=checker_contract.source_if_explicit(has_ovr_driver_dia),
          intended_use=(
              "Fallback swept bit OD when neither per-fastener `driver_dia_mm`"
              " nor `nominal_dia_mm` is set (explicit"
              " `defaults_override['driver_dia_mm']` overrides"
              " `nominal_dia_mm` scaling)."
          ),
          how_to_override=(
              "fasteners_json[i]['driver_dia_mm'] or"
              " assumptions_json['driver_dia_mm']"
          ),
          when_to_change=(
              "Match actual socket/bit OD (3-4 mm micro screws, 10-16 mm"
              " hex sockets)."
          ),
      ),
      "driver_length_mm": checker_contract.assumption(
          name="driver_length_mm",
          value=base_driver_len,
          default=DEFAULT_DRIVER_LENGTH_MM,
          unit="mm",
          source=checker_contract.source_if_explicit(has_ovr_driver_len),
          intended_use="Coaxial clearance reach above fastener head.",
          how_to_override=(
              "fasteners_json[i]['driver_length_mm'] or"
              " assumptions_json['driver_length_mm']"
          ),
          when_to_change=(
              "Shorten to 15-25 mm for stubby/right-angle/L-key assembly."
          ),
      ),
      "source_flange_clearance_mm": checker_contract.assumption(
          name="source_flange_clearance_mm",
          value=base_flange_clr,
          default=SOURCE_FLANGE_CLEARANCE_MM,
          unit="mm",
          source=checker_contract.source_if_explicit(has_ovr_flange_clr),
          intended_use=(
              "Axial standoff above origin before self-overhang checks trigger"
              " on the source part (auto-scaled when `nominal_dia_mm` is set)."
          ),
          how_to_override=(
              "fasteners_json[i]['source_flange_clearance_mm'] or"
              " assumptions_json['source_flange_clearance_mm']"
          ),
          when_to_change=(
              "Lower on compact thin-wall brackets; raise on deep counterbores."
          ),
      ),
      "target_entry_clearance_mm": checker_contract.assumption(
          name="target_entry_clearance_mm",
          value=base_target_clr,
          default=TARGET_ENTRY_CLEARANCE_MM,
          unit="mm",
          source=checker_contract.source_if_explicit(has_ovr_target_clr),
          intended_use=(
              "Axial standoff above origin before checking target-part"
              " driver-access obstructions."
          ),
          how_to_override=(
              "fasteners_json[i]['target_entry_clearance_mm'] or"
              " assumptions_json['target_entry_clearance_mm']"
          ),
          when_to_change=(
              "Lower for flush countersunk/micro screws; raise for tall"
              " socket-head cap screws."
          ),
      ),
      "origin_tol_mm": checker_contract.assumption(
          name="origin_tol_mm",
          value=reported_origin_tol,
          default=default_reported_origin_tol,
          unit="mm",
          source=checker_contract.source_if_explicit(
              has_ovr_origin_tol, checker_contract.SOURCE_DERIVED
          ),
          intended_use=(
              "Radial snap tolerance from fastener axis to source/target hole"
              " walls (auto-scaled from `nominal_dia_mm` when unset)."
          ),
          how_to_override=(
              "fasteners_json[i]['origin_tol_mm'] or"
              " assumptions_json['origin_tol_mm']"
          ),
          when_to_change=(
              "Raise for oversized clearance slots or tighten for precision"
              " dowel/reamed holes."
          ),
      ),
  }
  if (
      any_stackup_checked
      or has_ovr_head_clr
      or has_ovr_eng_factor
      or has_ovr_bot_margin
  ):
    assumptions["min_head_radial_clearance_mm"] = checker_contract.assumption(
        name="min_head_radial_clearance_mm",
        value=base_head_clr,
        default=DEFAULT_MIN_HEAD_RADIAL_CLEARANCE_MM,
        unit="mm",
        source=checker_contract.source_if_explicit(has_ovr_head_clr),
        intended_use="Minimum radial clearance around screw heads.",
        how_to_override=(
            "fasteners_json[i]['min_head_radial_clearance_mm'] or"
            " assumptions_json['min_head_radial_clearance_mm']"
        ),
        when_to_change="Raise for hex sockets or external-drive wrenches.",
    )
    assumptions["min_engagement_factor"] = checker_contract.assumption(
        name="min_engagement_factor",
        value=base_eng_factor,
        default=DEFAULT_MIN_THREAD_ENGAGEMENT_FACTOR,
        unit="factor",
        source=checker_contract.source_if_explicit(has_ovr_eng_factor),
        intended_use="Minimum thread engagement as a multiple of nominal D.",
        how_to_override=(
            "fasteners_json[i]['min_engagement_factor'] or"
            " assumptions_json['min_engagement_factor']"
        ),
        when_to_change=(
            "Raise to 1.5-2.0xD in soft aluminum/plastic direct threads."
        ),
    )
    assumptions["min_bottoming_margin_mm"] = checker_contract.assumption(
        name="min_bottoming_margin_mm",
        value=base_bot_margin,
        default=DEFAULT_MIN_BLIND_BOTTOMING_MARGIN_MM,
        unit="mm",
        source=checker_contract.source_if_explicit(has_ovr_bot_margin),
        intended_use="Minimum screw-tip clearance above blind-hole floor.",
        how_to_override=(
            "fasteners_json[i]['min_bottoming_margin_mm'] or"
            " assumptions_json['min_bottoming_margin_mm']"
        ),
        when_to_change="Raise for chip-clearance blind tapped holes.",
    )

  report: dict[str, Any] = {
      "passed": not findings and not partial,
      "partial": partial,
      "fasteners_checked": len(results),
      "assumptions": assumptions,
      "failure_context": checker_contract.summarize_failure_context(findings),
      "results": results,
      "findings": findings,
  }
  if any_hole_class:
    report["hole_classification_summary"] = {
        "counts": hole_class_counts,
        "unclassified": unclassified_count,
        "uses_zero_tapping_hardware": (
            not partial
            and hole_class_counts["tapped"] == 0
            and unclassified_count == 0
        ),
    }
  return report
