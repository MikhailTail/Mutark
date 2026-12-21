"""Geometry-derived stable B-Rep face identifiers across CAD suites.

Derives deterministic short identifiers (`pln_7b2e4d91`, `cyl_a41f0c82`, etc.)
from analytic surface geometry rather than kernel traversal order or trimmed
extents. Because identifiers depend only on the underlying surface equation,
they survive unrelated edits and re-trims across SOLIDWORKS, Siemens NX,
PTC Creo, Onshape, Autodesk, CATIA, and Open-Source STEP snapshots stored in
`model_db`.

Pure stdlib Python — no OpenCASCADE (`OCP`) dependency required.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import hashlib
import math
from typing import Any

from cad_checks import checker_contract

ID_PRECISION = 6
AXIS_SIGN_EPSILON = 1e-6

_TYPE_ABBREV: Mapping[str, str] = {
    "plane": "pln",
    "cylinder": "cyl",
    "cone": "con",
    "sphere": "sph",
    "torus": "tor",
    "bspline": "bsp",
    "bezier": "bez",
}

Vec3 = tuple[float, float, float]


_opt_float = checker_contract.opt_float


def _normalize_vec3(raw: Sequence[float] | None) -> Vec3 | None:
  if raw is None or len(raw) < 3:
    return None
  x = _opt_float(raw[0])
  y = _opt_float(raw[1])
  z = _opt_float(raw[2])
  if x is None or y is None or z is None:
    return None
  return (x, y, z)


def _unit_vec3(vec: Vec3) -> Vec3 | None:
  mag = math.sqrt(vec[0] * vec[0] + vec[1] * vec[1] + vec[2] * vec[2])
  if mag <= 1e-12:
    return None
  return (vec[0] / mag, vec[1] / mag, vec[2] / mag)


def canonical_axis(direction: Sequence[float]) -> Vec3:
  """Normalizes `direction` and flips it into a canonical positive hemisphere.

  Args:
    direction: Non-zero 3D direction vector.

  Returns:
    Unit 3-tuple whose first component exceeding `AXIS_SIGN_EPSILON` is
    positive (or `(0.0, 0.0, 0.0)` if degenerate).
  """
  vec = _normalize_vec3(direction)
  if vec is None:
    return (0.0, 0.0, 0.0)
  unit = _unit_vec3(vec)
  if unit is None:
    return (0.0, 0.0, 0.0)
  for comp in unit:
    if abs(comp) > AXIS_SIGN_EPSILON:
      return (-unit[0], -unit[1], -unit[2]) if comp < 0.0 else unit
  return unit


def closest_point_on_axis(
    location: Sequence[float], direction: Sequence[float]
) -> Vec3:
  """Returns the point on the infinite axis line nearest the world origin.

  Two coaxial cylinders authored with different origin points along the same
  axis produce identical representatives under this projection.

  Args:
    location: Any point `(x, y, z)` on the axis.
    direction: Non-zero direction vector along the axis.

  Returns:
    Closest point `(x, y, z)` on the axis to `(0, 0, 0)`.
  """
  pt = _normalize_vec3(location)
  if pt is None:
    return (0.0, 0.0, 0.0)
  unit = canonical_axis(direction)
  if unit == (0.0, 0.0, 0.0):
    return pt
  proj = pt[0] * unit[0] + pt[1] * unit[1] + pt[2] * unit[2]
  return (
      pt[0] - proj * unit[0],
      pt[1] - proj * unit[1],
      pt[2] - proj * unit[2],
  )


def _hash_id(type_name: str, values: Sequence[float]) -> str:
  flat = [
      f"{round(float(v), ID_PRECISION) + 0.0:.{ID_PRECISION}f}" for v in values
  ]
  digest = hashlib.sha1(
      "|".join([type_name, *flat]).encode("utf-8")
  ).hexdigest()
  prefix = _TYPE_ABBREV.get(type_name, type_name[:3] or "fac")
  return f"{prefix}_{digest[:8]}"


def stable_face_id(
    surf_type: str,
    *,
    origin: Sequence[float] | None = None,
    axis: Sequence[float] | None = None,
    radius_mm: float | None = None,
    major_radius_mm: float | None = None,
    half_angle_rad: float | None = None,
    area_mm2: float | None = None,
    bbox_center: Sequence[float] | None = None,
) -> tuple[str, bool]:
  """Computes a geometry-derived face identifier and whether it is parametric.

  Args:
    surf_type: Normalized surface kind (`plane`, `cylinder`, `cone`, `sphere`,
      `torus`, `bspline`, etc.).
    origin: Surface anchor/origin/center point in mm.
    axis: Surface normal or axis direction.
    radius_mm: Radius for cylinders/spheres/cones, or minor radius for tori.
    major_radius_mm: Optional major radius for tori.
    half_angle_rad: Optional semi-angle in radians for cones.
    area_mm2: Optional surface area fallback for freeform surfaces.
    bbox_center: Optional fallback center when `origin` is absent.

  Returns:
    Tuple `(stable_id, is_parametric)` where `is_parametric=True` means the ID
    depends only on the untrimmed analytic surface equation.
  """
  kind = str(surf_type or "other").strip().lower()
  orig = _normalize_vec3(origin)
  ax_raw = _normalize_vec3(axis)

  if kind == "plane" and orig is not None and ax_raw is not None:
    unit = _unit_vec3(ax_raw)
    if unit is not None:
      offset = orig[0] * unit[0] + orig[1] * unit[1] + orig[2] * unit[2]
      return _hash_id("plane", (*unit, offset)), True

  if (
      kind == "cylinder"
      and orig is not None
      and ax_raw is not None
      and radius_mm is not None
  ):
    canon = canonical_axis(ax_raw)
    if canon != (0.0, 0.0, 0.0):
      through = closest_point_on_axis(orig, canon)
      return _hash_id("cylinder", (*canon, *through, float(radius_mm))), True

  if kind == "sphere" and orig is not None and radius_mm is not None:
    return _hash_id("sphere", (*orig, float(radius_mm))), True

  if kind == "cone" and orig is not None and ax_raw is not None:
    canon = canonical_axis(ax_raw)
    if canon != (0.0, 0.0, 0.0):
      through = closest_point_on_axis(orig, canon)
      params: list[float] = [*canon, *through]
      if half_angle_rad is not None:
        params.append(float(half_angle_rad))
      if radius_mm is not None:
        params.append(float(radius_mm))
      return _hash_id("cone", params), True

  if kind == "torus" and orig is not None and ax_raw is not None:
    canon = canonical_axis(ax_raw)
    if canon != (0.0, 0.0, 0.0):
      params = [*canon, *orig]
      if major_radius_mm is not None:
        params.append(float(major_radius_mm))
      if radius_mm is not None:
        params.append(float(radius_mm))
      return _hash_id("torus", params), True

  fallback_pt = orig or _normalize_vec3(bbox_center) or (0.0, 0.0, 0.0)
  area_val = float(area_mm2) if area_mm2 is not None else 0.0
  return _hash_id(kind, (*fallback_pt, area_val)), False


def stable_id_from_face_row(row: Mapping[str, Any]) -> tuple[str, bool]:
  """Derives `(stable_id, is_parametric)` directly from a `model_db.faces` row."""
  surf_type = str(row.get("surf_type") or row.get("surface_type") or "other")
  origin = row.get("origin_mm") or row.get("center_mm") or row.get("origin")
  if not isinstance(origin, (list, tuple)) or len(origin) < 3:
    ox = _opt_float(row.get("origin_x"))
    oy = _opt_float(row.get("origin_y"))
    oz = _opt_float(row.get("origin_z"))
    origin = (
        (ox, oy, oz)
        if ox is not None and oy is not None and oz is not None
        else None
    )

  axis = row.get("axis") or row.get("normal")
  if not isinstance(axis, (list, tuple)) or len(axis) < 3:
    ax = _opt_float(row.get("axis_x"))
    ay = _opt_float(row.get("axis_y"))
    az = _opt_float(row.get("axis_z"))
    axis = (
        (ax, ay, az)
        if ax is not None and ay is not None and az is not None
        else None
    )

  rad = _opt_float(row.get("radius_mm"))
  dia = _opt_float(row.get("diameter_mm"))
  if rad is None and dia is not None:
    rad = dia * 0.5

  bbox_center: Vec3 | None = None
  lo_x = _opt_float(row.get("min_x"))
  hi_x = _opt_float(row.get("max_x"))
  lo_y = _opt_float(row.get("min_y"))
  hi_y = _opt_float(row.get("max_y"))
  lo_z = _opt_float(row.get("min_z"))
  hi_z = _opt_float(row.get("max_z"))
  if (
      lo_x is not None
      and hi_x is not None
      and lo_y is not None
      and hi_y is not None
      and lo_z is not None
      and hi_z is not None
  ):
    bbox_center = (
        0.5 * (lo_x + hi_x),
        0.5 * (lo_y + hi_y),
        0.5 * (lo_z + hi_z),
    )
  else:
    raw_bb = row.get("bounding_box_mm") or row.get("bbox")
    if isinstance(raw_bb, (list, tuple)):
      if (
          len(raw_bb) == 2
          and isinstance(raw_bb[0], (list, tuple))
          and isinstance(raw_bb[1], (list, tuple))
          and len(raw_bb[0]) >= 3
          and len(raw_bb[1]) >= 3
      ):
        c_lo = _normalize_vec3(raw_bb[0])
        c_hi = _normalize_vec3(raw_bb[1])
        if c_lo is not None and c_hi is not None:
          bbox_center = (
              0.5 * (c_lo[0] + c_hi[0]),
              0.5 * (c_lo[1] + c_hi[1]),
              0.5 * (c_lo[2] + c_hi[2]),
          )
      elif len(raw_bb) >= 6:
        b_nums = [
            v for v in (_opt_float(x) for x in raw_bb[:6]) if v is not None
        ]
        if len(b_nums) == 6:
          bbox_center = (
              0.5 * (b_nums[0] + b_nums[3]),
              0.5 * (b_nums[1] + b_nums[4]),
              0.5 * (b_nums[2] + b_nums[5]),
          )

  return stable_face_id(
      surf_type,
      origin=origin,
      axis=axis,
      radius_mm=rad,
      major_radius_mm=_opt_float(row.get("major_radius_mm")),
      half_angle_rad=_opt_float(row.get("half_angle_rad")),
      area_mm2=_opt_float(row.get("area_mm2")),
      bbox_center=bbox_center,
  )


def assign_stable_face_ids(
    face_rows: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
  """Returns copies of `face_rows` annotated with unique `stable_id` fields.

  Genuinely coincident faces (for example two split coplanar pads on the same
  plane) are disambiguated with deterministic `#1`, `#2` suffixes and marked
  with `id_ambiguous=True`.

  Args:
    face_rows: Sequence of `model_db.faces`-compatible dicts.

  Returns:
    Annotated list of face dicts with `stable_id`, `id_parametric`, and
    optional `id_ambiguous`.
  """
  enriched: list[dict[str, Any]] = []
  counts: dict[str, int] = {}
  for row in face_rows:
    rec = dict(row)
    sid, is_param = stable_id_from_face_row(row)
    rec["stable_id"] = sid
    rec["id_parametric"] = is_param
    counts[sid] = counts.get(sid, 0) + 1
    enriched.append(rec)

  seen: dict[str, int] = {}
  for rec in enriched:
    base = str(rec["stable_id"])
    if counts[base] == 1:
      continue
    seen[base] = seen.get(base, 0) + 1
    rec["stable_id"] = f"{base}#{seen[base]}"
    rec["id_ambiguous"] = True
  return enriched


def diff_face_sets(
    before_faces: Sequence[Mapping[str, Any]],
    after_faces: Sequence[Mapping[str, Any]],
    *,
    area_tol_pct: float = 0.5,
) -> dict[str, Any]:
  """Compares analytic faces across two revisions using stable geometry IDs.

  Groups coplanar/coaxial faces sharing a base `stable_id` and matches them by
  closest `area_mm2` rather than raw list order so reordering faces across
  exports produces zero false trimmed-area diffs.
  """
  b_groups: dict[str, list[Mapping[str, Any]]] = {}
  for row in before_faces:
    sid, _ = stable_id_from_face_row(row)
    b_groups.setdefault(sid, []).append(row)

  a_groups: dict[str, list[Mapping[str, Any]]] = {}
  for row in after_faces:
    sid, _ = stable_id_from_face_row(row)
    a_groups.setdefault(sid, []).append(row)

  all_base_ids = sorted(set(b_groups) | set(a_groups))
  removed_ids: list[str] = []
  added_ids: list[str] = []
  preserved_count = 0
  trimmed_changed: list[dict[str, Any]] = []

  def _sort_key(r: Mapping[str, Any]) -> tuple[float, float, float, float]:
    area_v = _opt_float(r.get("area_mm2")) or 0.0
    lx = _opt_float(r.get("min_x")) or 0.0
    ly = _opt_float(r.get("min_y")) or 0.0
    lz = _opt_float(r.get("min_z")) or 0.0
    return (area_v, lx, ly, lz)

  for base_id in all_base_ids:
    bl = sorted(b_groups.get(base_id) or (), key=_sort_key)
    al = sorted(a_groups.get(base_id) or (), key=_sort_key)
    multi = len(bl) > 1 or len(al) > 1
    n_pair = min(len(bl), len(al))
    preserved_count += n_pair
    for idx in range(n_pair):
      sid_lbl = f"{base_id}#{idx + 1}" if multi else base_id
      ba = _opt_float(bl[idx].get("area_mm2"))
      aa = _opt_float(al[idx].get("area_mm2"))
      if ba is not None and aa is not None and max(abs(ba), abs(aa)) > 1e-6:
        pct = 100.0 * abs(aa - ba) / max(abs(ba), 1e-6)
        if pct > area_tol_pct:
          trimmed_changed.append({
              "stable_id": sid_lbl,
              "surf_type": str(al[idx].get("surf_type") or ""),
              "before_area_mm2": round(ba, 4),
              "after_area_mm2": round(aa, 4),
              "area_change_pct": round(pct, 3),
          })
    for idx in range(n_pair, len(bl)):
      removed_ids.append(f"{base_id}#{idx + 1}" if multi else base_id)
    for idx in range(n_pair, len(al)):
      added_ids.append(f"{base_id}#{idx + 1}" if multi else base_id)

  return {
      "before_count": len(before_faces),
      "after_count": len(after_faces),
      "preserved_count": preserved_count,
      "trimmed_area_changed": trimmed_changed[:50],
      "added_face_ids": added_ids[:50],
      "removed_face_ids": removed_ids[:50],
  }
