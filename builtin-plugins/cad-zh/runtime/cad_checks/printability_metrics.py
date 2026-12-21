"""Pure-Python printability geometry metrics (sharp slivers and overhangs).

Harness-agnostic triangle-mesh metrics adapted from FluentCAD's printability
checks, implemented in pure Python stdlib so they run identically in Blaze
hermetic tests and zero-dependency MCP host environments without VTK.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import dataclasses
import math
from typing import Any

# Convex exterior edges sharper than this wedge angle (< 35 deg) with length
# >= 1.0 mm form brittle single-extrusion knife edges / slivers.
SHARP_SLIVER_MIN_WEDGE_DEG = 35.0
SHARP_SLIVER_MIN_EDGE_LEN_MM = 1.0

# Downward-facing overhang limit: cos(135 deg) = -0.70710678..., with 1e-5
# slack so exact 45-degree self-supporting chamfers are not falsely flagged.
DEFAULT_MAX_OVERHANG_DEG = 45.0
OVERHANG_COS_LIMIT = -0.707117
DEFAULT_MAX_OVERHANG_FRACTION = 0.05
DEFAULT_BED_MARGIN_MM = 0.2

Point3 = tuple[float, float, float]
Tri3 = tuple[int, int, int]
Mat3 = tuple[Point3, Point3, Point3]


@dataclasses.dataclass(frozen=True)
class SharpSliverReport:
  """Result of convex knife-edge sliver detection on a triangle mesh.

  Attributes:
    passed: True when zero knife edges violate `threshold_deg`.
    threshold_deg: Minimum permitted convex exterior wedge angle in degrees.
    min_edge_len_mm: Minimum edge length considered in mm.
    knife_edge_count: Number of violating convex manifold edges.
    knife_edge_length_mm: Total length of violating edges in mm.
    min_wedge_angle_deg: Sharpest observed convex wedge angle in degrees, or
      `None` if no convex exterior edges met `min_edge_len_mm`.
    worst_witness_xyz: `[x, y, z]` midpoint of the sharpest violating edge, or
      `None` when `passed` is True.
  """

  passed: bool
  threshold_deg: float
  min_edge_len_mm: float
  knife_edge_count: int
  knife_edge_length_mm: float
  min_wedge_angle_deg: float | None
  worst_witness_xyz: tuple[float, float, float] | None

  def to_dict(self) -> dict[str, Any]:
    """Serializes the report to a JSON-compatible dictionary."""
    return {
        "passed": self.passed,
        "threshold_deg": self.threshold_deg,
        "min_edge_len_mm": self.min_edge_len_mm,
        "knife_edge_count": self.knife_edge_count,
        "knife_edge_length_mm": self.knife_edge_length_mm,
        "min_wedge_angle_deg": self.min_wedge_angle_deg,
        "worst_witness_xyz": (
            list(self.worst_witness_xyz)
            if self.worst_witness_xyz is not None
            else None
        ),
    }


@dataclasses.dataclass(frozen=True)
class OverhangReport:
  """Result of downward-facing overhang analysis relative to a build direction.

  Attributes:
    passed: True when `unsupported_fraction <= max_overhang_fraction`.
    print_up: Unit build-plate normal `(ux, uy, uz)`.
    unsupported_area_mm2: Total area of triangles facing > 45 deg downward above
      the print bed.
    total_area_mm2: Total surface area of the mesh in mm^2.
    unsupported_fraction: Ratio `unsupported_area_mm2 / total_area_mm2`.
    max_overhang_fraction: Maximum permitted unsupported fraction.
    overhang_centroid_mm: Area-weighted centroid `(x, y, z)` of unsupported
      regions, or `None` when `unsupported_area_mm2 == 0`.
    max_overhang_deg: Overhang threshold angle from vertical in degrees.
  """

  passed: bool
  print_up: Point3
  unsupported_area_mm2: float
  total_area_mm2: float
  unsupported_fraction: float
  max_overhang_fraction: float
  overhang_centroid_mm: Point3 | None
  max_overhang_deg: float = DEFAULT_MAX_OVERHANG_DEG
  declared_supported_area_mm2: float = 0.0

  def to_dict(self) -> dict[str, Any]:
    """Serializes the report to a JSON-compatible dictionary."""
    out: dict[str, Any] = {
        "passed": self.passed,
        "print_up": list(self.print_up),
        "max_overhang_deg": self.max_overhang_deg,
        "unsupported_area_mm2": self.unsupported_area_mm2,
        "total_area_mm2": self.total_area_mm2,
        "unsupported_fraction": self.unsupported_fraction,
        "max_overhang_fraction": self.max_overhang_fraction,
        "overhang_centroid_mm": (
            list(self.overhang_centroid_mm)
            if self.overhang_centroid_mm is not None
            else None
        ),
    }
    if self.declared_supported_area_mm2 > 0.0:
      out["declared_supported_area_mm2"] = self.declared_supported_area_mm2
    return out


def _normalize_vec3(vec: Sequence[float], *, label: str = "vector") -> Point3:
  """Validates and normalizes a 3-element vector."""
  if len(vec) != 3:
    raise ValueError(f"{label} must have 3 components, got {vec!r}")
  vx, vy, vz = float(vec[0]), float(vec[1]), float(vec[2])
  norm = math.sqrt(vx * vx + vy * vy + vz * vz)
  if norm <= 1e-12 or not math.isfinite(norm):
    raise ValueError(f"{label} must be finite and non-zero, got {vec!r}")
  return (vx / norm, vy / norm, vz / norm)


def is_default_print_up(print_up: Sequence[float] | None) -> bool:
  """Returns True when `print_up` is `None` or the default `+Z` `(0, 0, 1)`."""
  if print_up is None:
    return True
  if len(print_up) != 3:
    raise ValueError(f"print_up must have 3 components, got {print_up!r}")
  return (
      float(print_up[0]) == 0.0
      and float(print_up[1]) == 0.0
      and float(print_up[2]) == 1.0
  )


def rotation_matrix_to_plus_z(print_up: Sequence[float]) -> Mat3:
  """Returns a 3x3 orthonormal matrix rotating `print_up` onto `(0, 0, 1)`."""
  ux, uy, uz = _normalize_vec3(print_up, label="print_up")
  if abs(ux) <= 1e-12 and abs(uy) <= 1e-12:
    if uz > 0.0:
      return ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
    return ((1.0, 0.0, 0.0), (0.0, -1.0, 0.0), (0.0, 0.0, -1.0))

  # Rodrigues rotation mapping unit u -> z_hat = (0, 0, 1):
  # k = u x z_hat = (uy, -ux, 0), sin_t = ||k||, cos_t = uz.
  sin_t = math.hypot(uy, -ux)
  cos_t = uz
  kx = uy / sin_t
  ky = -ux / sin_t
  one_minus_c = 1.0 - cos_t

  # K = [[0, 0, ky], [0, 0, -kx], [-ky, kx, 0]]
  # K^2 = [[-ky^2, kx*ky, 0], [kx*ky, -kx^2, 0], [0, 0, -(kx^2 + ky^2)]]
  return (
      (
          1.0 - one_minus_c * (ky * ky),
          one_minus_c * (kx * ky),
          sin_t * ky,
      ),
      (
          one_minus_c * (kx * ky),
          1.0 - one_minus_c * (kx * kx),
          -sin_t * kx,
      ),
      (
          -sin_t * ky,
          sin_t * kx,
          1.0 - one_minus_c * (kx * kx + ky * ky),
      ),
  )


def _triangle_normal_area_centroid(
    v0: Point3, v1: Point3, v2: Point3
) -> tuple[Point3, float, Point3]:
  """Returns `(unit_normal, area, centroid)` for a triangle."""
  e1x, e1y, e1z = v1[0] - v0[0], v1[1] - v0[1], v1[2] - v0[2]
  e2x, e2y, e2z = v2[0] - v0[0], v2[1] - v0[1], v2[2] - v0[2]
  nx = e1y * e2z - e1z * e2y
  ny = e1z * e2x - e1x * e2z
  nz = e1x * e2y - e1y * e2x
  mag = math.sqrt(nx * nx + ny * ny + nz * nz)
  centroid = (
      (v0[0] + v1[0] + v2[0]) / 3.0,
      (v0[1] + v1[1] + v2[1]) / 3.0,
      (v0[2] + v1[2] + v2[2]) / 3.0,
  )
  if mag <= 1e-15:
    return ((0.0, 0.0, 0.0), 0.0, centroid)
  return ((nx / mag, ny / mag, nz / mag), 0.5 * mag, centroid)


def weld_vertices(
    vertices: Sequence[Sequence[float]],
    triangles: Sequence[Sequence[int]],
    *,
    quant_mm: float = 1e-5,
) -> tuple[list[Point3], list[Tri3]]:
  """Welds coincident mesh vertices within `quant_mm` and drops degenerate tris."""
  inv_q = 1.0 / max(1e-9, float(quant_mm))
  vert_map: dict[tuple[int, int, int], int] = {}
  welded_verts: list[Point3] = []
  idx_remap: list[int] = []
  for raw_v in vertices:
    vx, vy, vz = float(raw_v[0]), float(raw_v[1]), float(raw_v[2])
    key = (
        int(round(vx * inv_q)),
        int(round(vy * inv_q)),
        int(round(vz * inv_q)),
    )
    mapped = vert_map.get(key)
    if mapped is None:
      mapped = len(welded_verts)
      vert_map[key] = mapped
      welded_verts.append((vx, vy, vz))
    idx_remap.append(mapped)

  n_raw = len(idx_remap)
  welded_tris: list[Tri3] = []
  for raw_t in triangles:
    i0, i1, i2 = int(raw_t[0]), int(raw_t[1]), int(raw_t[2])
    if not (0 <= i0 < n_raw and 0 <= i1 < n_raw and 0 <= i2 < n_raw):
      continue
    w0, w1, w2 = idx_remap[i0], idx_remap[i1], idx_remap[i2]
    if w0 != w1 and w1 != w2 and w0 != w2:
      welded_tris.append((w0, w1, w2))
  return welded_verts, welded_tris


def analyze_sharp_slivers(
    vertices: Sequence[Sequence[float]],
    triangles: Sequence[Sequence[int]],
    *,
    min_wedge_angle_deg: float = SHARP_SLIVER_MIN_WEDGE_DEG,
    min_edge_len_mm: float = SHARP_SLIVER_MIN_EDGE_LEN_MM,
) -> SharpSliverReport:
  """Detects acute convex exterior knife-edge slivers on a triangle mesh.

  Args:
    vertices: Sequence of `(x, y, z)` vertex coordinates in mm.
    triangles: Sequence of `(i0, i1, i2)` triangle vertex indices.
    min_wedge_angle_deg: Minimum permitted convex wedge angle in degrees.
    min_edge_len_mm: Minimum edge length in mm to audit.

  Returns:
    `SharpSliverReport` with violating edge count, total length, and worst
    edge midpoint witness.
  """
  welded_verts, welded_tris = weld_vertices(vertices, triangles)
  if len(welded_tris) < 2 or not welded_verts:
    return SharpSliverReport(
        passed=True,
        threshold_deg=min_wedge_angle_deg,
        min_edge_len_mm=min_edge_len_mm,
        knife_edge_count=0,
        knife_edge_length_mm=0.0,
        min_wedge_angle_deg=None,
        worst_witness_xyz=None,
    )

  normals: list[Point3] = []
  centroids: list[Point3] = []
  edge_to_tris: dict[tuple[int, int], list[int]] = {}
  for tri_idx, (i0, i1, i2) in enumerate(welded_tris):
    normal, area, centroid = _triangle_normal_area_centroid(
        welded_verts[i0], welded_verts[i1], welded_verts[i2]
    )
    normals.append(normal)
    centroids.append(centroid)
    if area <= 1e-12:
      continue
    for ea, eb in ((i0, i1), (i1, i2), (i2, i0)):
      key = (ea, eb) if ea < eb else (eb, ea)
      edge_to_tris.setdefault(key, []).append(tri_idx)

  min_wedge_deg: float | None = None
  worst_witness: Point3 | None = None
  knife_count = 0
  knife_length = 0.0

  for (va_idx, vb_idx), adj in edge_to_tris.items():
    if len(adj) != 2:
      continue
    va = welded_verts[va_idx]
    vb = welded_verts[vb_idx]
    edge_len = math.sqrt(
        (vb[0] - va[0]) ** 2 + (vb[1] - va[1]) ** 2 + (vb[2] - va[2]) ** 2
    )
    if edge_len < min_edge_len_mm:
      continue

    t1, t2 = adj[0], adj[1]
    n1, n2 = normals[t1], normals[t2]
    dot = max(-1.0, min(1.0, n1[0] * n2[0] + n1[1] * n2[1] + n1[2] * n2[2]))
    if dot >= 0.0:
      # Wedge angle >= 90 degrees; cannot be an acute knife edge.
      continue

    mid = (
        0.5 * (va[0] + vb[0]),
        0.5 * (va[1] + vb[1]),
        0.5 * (va[2] + vb[2]),
    )
    c1, c2 = centroids[t1], centroids[t2]
    proj1 = (
        (c2[0] - mid[0]) * n1[0]
        + (c2[1] - mid[1]) * n1[1]
        + (c2[2] - mid[2]) * n1[2]
    )
    proj2 = (
        (c1[0] - mid[0]) * n2[0]
        + (c1[1] - mid[1]) * n2[1]
        + (c1[2] - mid[2]) * n2[2]
    )
    if not (proj1 < -1e-5 and proj2 < -1e-5):
      # Concave interior crease, not an exterior convex knife edge.
      continue

    wedge_deg = 180.0 - math.degrees(math.acos(dot))
    if min_wedge_deg is None or wedge_deg < min_wedge_deg:
      min_wedge_deg = wedge_deg
      worst_witness = (
          round(mid[0], 3) + 0.0,
          round(mid[1], 3) + 0.0,
          round(mid[2], 3) + 0.0,
      )
    if wedge_deg < min_wedge_angle_deg:
      knife_count += 1
      knife_length += edge_len

  return SharpSliverReport(
      passed=(knife_count == 0),
      threshold_deg=min_wedge_angle_deg,
      min_edge_len_mm=min_edge_len_mm,
      knife_edge_count=knife_count,
      knife_edge_length_mm=round(knife_length, 3),
      min_wedge_angle_deg=(
          round(min_wedge_deg, 2) if min_wedge_deg is not None else None
      ),
      worst_witness_xyz=worst_witness if knife_count > 0 else None,
  )


def _parse_support_zone_aabbs(
    declared_support_zones: Sequence[Mapping[str, Any]] | None,
) -> list[tuple[float, float, float, float, float, float]]:
  """Parses optional declared support-zone AABBs (`bbox_mm: [x0..z1]`)."""
  if not declared_support_zones:
    return []
  boxes: list[tuple[float, float, float, float, float, float]] = []
  for zone in declared_support_zones:
    if not isinstance(zone, Mapping):
      continue
    raw = zone.get("bbox_mm")
    if not isinstance(raw, (list, tuple)) or len(raw) != 6:
      continue
    try:
      vals = [float(v) for v in raw]
    except (TypeError, ValueError):
      continue
    if not all(math.isfinite(v) for v in vals):
      continue
    boxes.append((
        min(vals[0], vals[3]),
        min(vals[1], vals[4]),
        min(vals[2], vals[5]),
        max(vals[0], vals[3]),
        max(vals[1], vals[4]),
        max(vals[2], vals[5]),
    ))
  return boxes


def _point_in_any_aabb(
    pt: Point3,
    aabbs: Sequence[tuple[float, float, float, float, float, float]],
    pad: float = 1e-4,
) -> bool:
  px, py, pz = pt
  for x0, y0, z0, x1, y1, z1 in aabbs:
    if (
        x0 - pad <= px <= x1 + pad
        and y0 - pad <= py <= y1 + pad
        and z0 - pad <= pz <= z1 + pad
    ):
      return True
  return False


def count_boundary_half_edges(
    vertices: Sequence[Sequence[float]],
    triangles: Sequence[Sequence[int]],
    *,
    weld_tol_mm: float = 1e-4,
) -> dict[str, Any]:
  """Counts open boundary and non-manifold edges on a welded triangle mesh.

  Args:
    vertices: Sequence of `(x, y, z)` coordinates in mm.
    triangles: Sequence of `(i0, i1, i2)` triangle vertex indices.
    weld_tol_mm: Spatial quantization tolerance in mm for vertex welding.

  Returns:
    Dictionary with `watertight` (`boundary_half_edges == 0` and non-empty),
    `boundary_half_edges`, `non_manifold_edges`, and `triangle_count`.
  """
  _, welded_tris = weld_vertices(vertices, triangles, quant_mm=weld_tol_mm)
  if not welded_tris:
    return {
        "watertight": False,
        "boundary_half_edges": 0,
        "non_manifold_edges": 0,
        "triangle_count": 0,
    }
  directed_counts: dict[tuple[int, int], int] = {}
  undirected_counts: dict[tuple[int, int], int] = {}
  for a, b, c in welded_tris:
    for u, v in ((a, b), (b, c), (c, a)):
      directed_counts[(u, v)] = directed_counts.get((u, v), 0) + 1
      key = (u, v) if u < v else (v, u)
      undirected_counts[key] = undirected_counts.get(key, 0) + 1

  boundary_half_edges = 0
  for (u, v), cnt in directed_counts.items():
    opp = directed_counts.get((v, u), 0)
    if cnt > opp:
      boundary_half_edges += cnt - opp
  non_manifold_edges = sum(1 for c in undirected_counts.values() if c > 2)
  return {
      "watertight": boundary_half_edges == 0 and non_manifold_edges == 0,
      "boundary_half_edges": boundary_half_edges,
      "non_manifold_edges": non_manifold_edges,
      "triangle_count": len(welded_tris),
  }


def analyze_overhangs(
    vertices: Sequence[Sequence[float]],
    triangles: Sequence[Sequence[int]],
    *,
    print_up: Sequence[float] = (0.0, 0.0, 1.0),
    max_overhang_deg: float = DEFAULT_MAX_OVERHANG_DEG,
    max_overhang_fraction: float = DEFAULT_MAX_OVERHANG_FRACTION,
    bed_margin_mm: float = DEFAULT_BED_MARGIN_MM,
    declared_support_zones: Sequence[Mapping[str, Any]] | None = None,
) -> OverhangReport:
  """Measures unsupported downward-facing overhang area above the print bed.

  Args:
    vertices: Sequence of `(x, y, z)` vertex coordinates in mm.
    triangles: Sequence of `(i0, i1, i2)` triangle vertex indices.
    print_up: Build-plate upward normal direction `(ux, uy, uz)`.
    max_overhang_deg: Maximum self-supporting overhang angle from vertical in
      degrees (default 45.0; faces tilting further downward are flagged).
    max_overhang_fraction: Maximum permitted ratio of unsupported to total area.
    bed_margin_mm: Height margin above the lowest bed vertex exempt from
      overhang flagging (surface resting directly on the build plate).
    declared_support_zones: Optional sequence of `{"bbox_mm":
      [x0,y0,z0,x1,y1,z1]}` zones explicitly marked for sacrificial/soluble
      supports.

  Returns:
    `OverhangReport` with unsupported area, ratio, and centroid.
  """
  up = _normalize_vec3(print_up, label="print_up")
  eff_deg = float(max_overhang_deg)
  if not math.isfinite(eff_deg) or eff_deg <= 0.0 or eff_deg >= 90.0:
    raise ValueError(
        f"max_overhang_deg must be in (0, 90), got {max_overhang_deg!r}."
    )
  cos_limit = -math.sin(math.radians(eff_deg)) - 1e-5
  ux, uy, uz = up
  pts: list[Point3] = [
      (float(v[0]), float(v[1]), float(v[2])) for v in vertices
  ]
  if not pts or not triangles:
    return OverhangReport(
        passed=False,
        print_up=up,
        unsupported_area_mm2=0.0,
        total_area_mm2=0.0,
        unsupported_fraction=0.0,
        max_overhang_fraction=max_overhang_fraction,
        overhang_centroid_mm=None,
        max_overhang_deg=eff_deg,
    )

  support_aabbs = _parse_support_zone_aabbs(declared_support_zones)
  bed_height = min(vx * ux + vy * uy + vz * uz for vx, vy, vz in pts)
  n_pts = len(pts)
  total_area = 0.0
  unsup_area = 0.0
  declared_sup_area = 0.0
  wx = 0.0
  wy = 0.0
  wz = 0.0

  for raw_t in triangles:
    i0, i1, i2 = int(raw_t[0]), int(raw_t[1]), int(raw_t[2])
    if not (0 <= i0 < n_pts and 0 <= i1 < n_pts and 0 <= i2 < n_pts):
      continue
    normal, area, centroid = _triangle_normal_area_centroid(
        pts[i0], pts[i1], pts[i2]
    )
    if area <= 0.0:
      continue
    total_area += area
    height = centroid[0] * ux + centroid[1] * uy + centroid[2] * uz
    ndot = normal[0] * ux + normal[1] * uy + normal[2] * uz
    if ndot < cos_limit and height > bed_height + bed_margin_mm:
      if support_aabbs and _point_in_any_aabb(centroid, support_aabbs):
        declared_sup_area += area
        continue
      unsup_area += area
      wx += centroid[0] * area
      wy += centroid[1] * area
      wz += centroid[2] * area

  fraction = (unsup_area / total_area) if total_area > 0.0 else 0.0
  centroid_mm: Point3 | None = None
  if unsup_area > 0.0:
    centroid_mm = (
        round(wx / unsup_area, 3) + 0.0,
        round(wy / unsup_area, 3) + 0.0,
        round(wz / unsup_area, 3) + 0.0,
    )

  return OverhangReport(
      passed=(total_area > 0.0 and fraction <= max_overhang_fraction),
      print_up=(round(ux, 6) + 0.0, round(uy, 6) + 0.0, round(uz, 6) + 0.0),
      unsupported_area_mm2=round(unsup_area, 4),
      total_area_mm2=round(total_area, 4),
      unsupported_fraction=round(fraction, 5),
      max_overhang_fraction=max_overhang_fraction,
      overhang_centroid_mm=centroid_mm,
      max_overhang_deg=eff_deg,
      declared_supported_area_mm2=round(declared_sup_area, 4),
  )
