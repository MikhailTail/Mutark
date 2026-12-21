"""Process-aware DFM checks (wall thickness, overhangs, slivers, sheet gauge).

Provides harness-agnostic, stdlib-only DFM verification for triangle meshes
extracted from any CAD source (STEP exports from SOLIDWORKS, NX, Creo, Onshape,
Autodesk, CATIA, or Build123d). Designed as a modular, opt-in complement to
native commercial CAD DFM tools.

Key engineering safeguards:
  - Never silently defaults to FDM 3D printing: when `process` is omitted or
    `'general'`, measures and reports wall-thickness quantiles in
    `measurement_only` mode without imposing arbitrary pass/fail cutoffs.
  - Every numeric limit (`min_wall_mm`, `max_wall_mm`, `max_overhang_deg`,
    `min_wedge_angle_deg`) can be explicitly overridden by project specs and
    is tagged with `limit_source`.
  - Uses a uniform 3D spatial grid + Amanatides-Woo DDA ray traversal when
    triangle counts exceed 64, plus optional `deadline_monotonic` enforcement
    so large filleted STEP meshes stay bounded within wall-clock budgets.
"""

from __future__ import annotations

import bisect
from collections.abc import Mapping, Sequence
import dataclasses
import math
import random
import time
from typing import Any

from cad_checks import checker_contract
from cad_checks import printability_metrics
from cad_checks import process_profiles

DEFAULT_WALL_SAMPLES = 400
MIN_WALL_RAY_COVERAGE = 0.75
SHEET_METAL_MAX_GAUGE_SPREAD = 0.15
_GRID_ACCEL_MIN_TRIS = 64
_GRID_MAX_DIM = 24
SUPPORTED_DFM_CHECKS: frozenset[str] = frozenset({
    "wall_thickness",
    "overhangs",
    "sharp_slivers",
    "sheet_metal_gauge",
})

_Point3 = tuple[float, float, float]
_Aabb = tuple[float, float, float, float, float, float]


@dataclasses.dataclass(frozen=True)
class WallThicknessReport:
  """Inward ray-cast wall-thickness summary for a triangle mesh.

  Attributes:
    passed: True when ray coverage is sufficient and measured wall thickness
      satisfies active `min_wall_limit_mm` / `max_wall_limit_mm` bounds (or in
      measurement-only mode when `min_wall_limit_mm <= 0` and no upper bound).
    min_wall_limit_mm: Minimum 1st-percentile wall thickness limit in mm (`0.0`
      in measurement-only mode).
    max_wall_limit_mm: Optional upper wall limit in mm, or `None`.
    sample_count: Number of surface rays cast.
    hit_count: Number of rays intersecting an opposing face.
    ray_coverage: Fraction `hit_count / sample_count`.
    min_mm: Minimum observed wall thickness in mm, or `None` if no hits.
    p01_mm: 1st-percentile wall thickness in mm, or `None` if no hits.
    p10_mm: 10th-percentile wall thickness in mm, or `None` if no hits.
    p50_mm: Median (50th-percentile) wall thickness in mm, or `None` if no hits.
    p90_mm: 90th-percentile wall thickness in mm, or `None` if no hits.
    worst_location_mm: Surface sample `(x, y, z)` of the thinnest measured ray,
      or `None` if no hits.
    partial: True if sampling stopped early due to `deadline_monotonic`.
  """

  passed: bool
  min_wall_limit_mm: float
  max_wall_limit_mm: float | None
  sample_count: int
  hit_count: int
  ray_coverage: float
  min_mm: float | None
  p01_mm: float | None
  p10_mm: float | None
  p50_mm: float | None
  p90_mm: float | None
  worst_location_mm: _Point3 | None
  partial: bool = False
  opposing_skin_hits_mm: tuple[float, ...] = ()
  bbox_extents_mm: tuple[float, float, float] | None = None

  def to_dict(self) -> dict[str, Any]:
    """Serializes the wall-thickness report to a JSON-compatible dictionary."""
    return {
        "passed": self.passed,
        "min_wall_limit_mm": self.min_wall_limit_mm,
        "max_wall_limit_mm": self.max_wall_limit_mm,
        "sample_count": self.sample_count,
        "hit_count": self.hit_count,
        "ray_coverage": self.ray_coverage,
        "min_mm": self.min_mm,
        "p01_mm": self.p01_mm,
        "p10_mm": self.p10_mm,
        "p50_mm": self.p50_mm,
        "p90_mm": self.p90_mm,
        "worst_location_mm": (
            list(self.worst_location_mm)
            if self.worst_location_mm is not None
            else None
        ),
        "partial": self.partial,
    }


@dataclasses.dataclass(frozen=True)
class SheetMetalGaugeReport:
  """Uniform-gauge check result for `sheet_metal` parts.

  Attributes:
    passed: True when median thickness is within `[min_wall_mm, max_wall_mm]`
      and `(p90 - p10) / p50 <= max_spread`.
    median_thickness_mm: Median wall thickness `p50_mm`, or `None`.
    gauge_spread_ratio: `(p90_mm - p10_mm) / p50_mm`, or `None`.
    max_gauge_spread: Maximum permitted gauge spread ratio.
    min_gauge_mm: Minimum permitted sheet gauge in mm.
    max_gauge_mm: Maximum permitted sheet gauge in mm.
    failure_reason: Exact unrounded failure reason (`None` when passed, else
      `"unmeasurable"`, `"gauge_spread"`, `"below_min_gauge"`, or
      `"above_max_gauge"`).
  """

  passed: bool
  median_thickness_mm: float | None
  gauge_spread_ratio: float | None
  max_gauge_spread: float
  min_gauge_mm: float
  max_gauge_mm: float
  failure_reason: str | None = None

  def to_dict(self) -> dict[str, Any]:
    """Serializes the sheet-metal gauge report to a JSON-compatible dict."""
    return {
        "passed": self.passed,
        "median_thickness_mm": self.median_thickness_mm,
        "gauge_spread_ratio": self.gauge_spread_ratio,
        "max_gauge_spread": self.max_gauge_spread,
        "min_gauge_mm": self.min_gauge_mm,
        "max_gauge_mm": self.max_gauge_mm,
        "failure_reason": self.failure_reason,
    }


def _percentile(values: Sequence[float], pct: float) -> float:
  """Linearly interpolated percentile matching `numpy.percentile`."""
  ordered = sorted(float(v) for v in values)
  if not ordered:
    raise ValueError("Cannot compute percentile of empty sequence.")
  if len(ordered) == 1:
    return ordered[0]
  pos = (pct / 100.0) * (len(ordered) - 1)
  lo = int(math.floor(pos))
  hi = int(math.ceil(pos))
  if lo == hi:
    return ordered[lo]
  frac = pos - lo
  return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


def _ray_aabb_interval(
    ox: float,
    oy: float,
    oz: float,
    dx: float,
    dy: float,
    dz: float,
    aabb: _Aabb,
    t_max: float,
) -> tuple[float, float] | None:
  """Returns `(t_enter, t_exit)` for ray `(o + t*d, 0 <= t <= t_max)` vs `aabb`."""
  tmin = 0.0
  tmax = t_max
  for orig, direction, bmin, bmax in (
      (ox, dx, aabb[0], aabb[3]),
      (oy, dy, aabb[1], aabb[4]),
      (oz, dz, aabb[2], aabb[5]),
  ):
    if abs(direction) < 1e-12:
      if orig < bmin or orig > bmax:
        return None
      continue
    inv_d = 1.0 / direction
    t0 = (bmin - orig) * inv_d
    t1 = (bmax - orig) * inv_d
    if t0 > t1:
      t0, t1 = t1, t0
    if t0 > tmin:
      tmin = t0
    if t1 < tmax:
      tmax = t1
    if tmax < tmin:
      return None
  return (tmin, tmax)


def _ray_aabb_hits(
    ox: float,
    oy: float,
    oz: float,
    dx: float,
    dy: float,
    dz: float,
    aabb: _Aabb,
    t_max: float,
) -> bool:
  """Fast slab test checking if ray `(o + t*d, 0 <= t <= t_max)` hits `aabb`."""
  return _ray_aabb_interval(ox, oy, oz, dx, dy, dz, aabb, t_max) is not None


def _moller_trumbore(
    ox: float,
    oy: float,
    oz: float,
    dx: float,
    dy: float,
    dz: float,
    v0: _Point3,
    v1: _Point3,
    v2: _Point3,
    t_min: float,
    t_max: float,
) -> float | None:
  """Returns ray parameter `t` in `[t_min, t_max]` if ray hits triangle, else `None`."""
  e1x, e1y, e1z = v1[0] - v0[0], v1[1] - v0[1], v1[2] - v0[2]
  e2x, e2y, e2z = v2[0] - v0[0], v2[1] - v0[1], v2[2] - v0[2]

  px = dy * e2z - dz * e2y
  py = dz * e2x - dx * e2z
  pz = dx * e2y - dy * e2x
  det = e1x * px + e1y * py + e1z * pz
  if abs(det) < 1e-12:
    return None
  inv_det = 1.0 / det

  tx, ty, tz = ox - v0[0], oy - v0[1], oz - v0[2]
  u = (tx * px + ty * py + tz * pz) * inv_det
  if u < -1e-7 or u > 1.0 + 1e-7:
    return None

  qx = ty * e1z - tz * e1y
  qy = tz * e1x - tx * e1z
  qz = tx * e1y - ty * e1x
  v = (dx * qx + dy * qy + dz * qz) * inv_det
  if v < -1e-7 or (u + v) > 1.0 + 1e-7:
    return None

  t = (e2x * qx + e2y * qy + e2z * qz) * inv_det
  if t_min <= t <= t_max:
    return t
  return None


class _UniformTriangleGrid:
  """Pure-stdlib 3D uniform voxel grid with Amanatides-Woo DDA ray traversal."""

  def __init__(
      self,
      tri_aabbs: Sequence[_Aabb],
      mesh_aabb: _Aabb,
  ) -> None:
    self._mesh_aabb = mesh_aabb
    n_tris = len(tri_aabbs)
    target_dim = max(4, min(_GRID_MAX_DIM, int(round(n_tris ** (1.0 / 3.0)))))
    sx = max(mesh_aabb[3] - mesh_aabb[0], 1e-6)
    sy = max(mesh_aabb[4] - mesh_aabb[1], 1e-6)
    sz = max(mesh_aabb[5] - mesh_aabb[2], 1e-6)
    max_span = max(sx, sy, sz)
    self._nx = max(
        1, min(_GRID_MAX_DIM, int(math.ceil(target_dim * sx / max_span)))
    )
    self._ny = max(
        1, min(_GRID_MAX_DIM, int(math.ceil(target_dim * sy / max_span)))
    )
    self._nz = max(
        1, min(_GRID_MAX_DIM, int(math.ceil(target_dim * sz / max_span)))
    )
    self._min_x, self._min_y, self._min_z = (
        mesh_aabb[0],
        mesh_aabb[1],
        mesh_aabb[2],
    )
    self._cell_x = sx / self._nx
    self._cell_y = sy / self._ny
    self._cell_z = sz / self._nz
    self._inv_x = 1.0 / self._cell_x
    self._inv_y = 1.0 / self._cell_y
    self._inv_z = 1.0 / self._cell_z

    cells: dict[tuple[int, int, int], list[int]] = {}
    for tri_idx, bb in enumerate(tri_aabbs):
      ix0 = max(0, min(self._nx - 1, int((bb[0] - self._min_x) * self._inv_x)))
      iy0 = max(0, min(self._ny - 1, int((bb[1] - self._min_y) * self._inv_y)))
      iz0 = max(0, min(self._nz - 1, int((bb[2] - self._min_z) * self._inv_z)))
      ix1 = max(0, min(self._nx - 1, int((bb[3] - self._min_x) * self._inv_x)))
      iy1 = max(0, min(self._ny - 1, int((bb[4] - self._min_y) * self._inv_y)))
      iz1 = max(0, min(self._nz - 1, int((bb[5] - self._min_z) * self._inv_z)))
      for ix in range(ix0, ix1 + 1):
        for iy in range(iy0, iy1 + 1):
          for iz in range(iz0, iz1 + 1):
            cells.setdefault((ix, iy, iz), []).append(tri_idx)
    self._cells = cells
    self._seen_stamp = [0] * n_tris
    self._ray_seq = 0

  def trace_nearest(
      self,
      ox: float,
      oy: float,
      oz: float,
      dx: float,
      dy: float,
      dz: float,
      src_idx: int,
      ray_eps: float,
      max_ray_t: float,
      tri_verts: Sequence[tuple[_Point3, _Point3, _Point3]],
      tri_aabbs: Sequence[_Aabb],
  ) -> tuple[float | None, int]:
    """Returns `(nearest_t, hit_tri_idx)` in `[ray_eps, max_ray_t]`, or `(None, -1)`."""
    interval = _ray_aabb_interval(
        ox, oy, oz, dx, dy, dz, self._mesh_aabb, max_ray_t
    )
    if interval is None:
      return (None, -1)
    t_enter, t_exit = interval
    px = ox + dx * t_enter
    py = oy + dy * t_enter
    pz = oz + dz * t_enter

    ix = max(0, min(self._nx - 1, int((px - self._min_x) * self._inv_x)))
    iy = max(0, min(self._ny - 1, int((py - self._min_y) * self._inv_y)))
    iz = max(0, min(self._nz - 1, int((pz - self._min_z) * self._inv_z)))

    def _axis_dda(
        pos: float,
        d_comp: float,
        idx: int,
        origin_min: float,
        cell_size: float,
    ) -> tuple[int, float, float]:
      if abs(d_comp) < 1e-12:
        return (0, math.inf, math.inf)
      if d_comp > 0.0:
        next_boundary = origin_min + (idx + 1) * cell_size
        return (1, t_enter + (next_boundary - pos) / d_comp, cell_size / d_comp)
      next_boundary = origin_min + idx * cell_size
      return (-1, t_enter + (next_boundary - pos) / d_comp, -cell_size / d_comp)

    step_x, tmax_x, tdelta_x = _axis_dda(px, dx, ix, self._min_x, self._cell_x)
    step_y, tmax_y, tdelta_y = _axis_dda(py, dy, iy, self._min_y, self._cell_y)
    step_z, tmax_z, tdelta_z = _axis_dda(pz, dz, iz, self._min_z, self._cell_z)

    self._ray_seq += 1
    stamp = self._ray_seq
    seen = self._seen_stamp
    best_t = min(max_ray_t, t_exit)
    best_tri = -1
    cells = self._cells

    while True:
      bucket = cells.get((ix, iy, iz))
      if bucket is not None:
        for tgt_idx in bucket:
          if tgt_idx == src_idx or seen[tgt_idx] == stamp:
            continue
          seen[tgt_idx] = stamp
          if not _ray_aabb_hits(
              ox, oy, oz, dx, dy, dz, tri_aabbs[tgt_idx], best_t
          ):
            continue
          tv0, tv1, tv2 = tri_verts[tgt_idx]
          t_hit = _moller_trumbore(
              ox, oy, oz, dx, dy, dz, tv0, tv1, tv2, ray_eps, best_t
          )
          if t_hit is not None and t_hit < best_t:
            best_t = t_hit
            best_tri = tgt_idx

      if tmax_x <= tmax_y and tmax_x <= tmax_z:
        if tmax_x > best_t:
          break
        ix += step_x
        if ix < 0 or ix >= self._nx:
          break
        tmax_x += tdelta_x
      elif tmax_y <= tmax_z:
        if tmax_y > best_t:
          break
        iy += step_y
        if iy < 0 or iy >= self._ny:
          break
        tmax_y += tdelta_y
      else:
        if tmax_z > best_t:
          break
        iz += step_z
        if iz < 0 or iz >= self._nz:
          break
        tmax_z += tdelta_z

    return (best_t, best_tri) if best_tri >= 0 else (None, -1)


def measure_wall_thickness(
    vertices: Sequence[Sequence[float]],
    triangles: Sequence[Sequence[int]],
    *,
    min_wall_limit_mm: float = 0.0,
    max_wall_limit_mm: float | None = None,
    sample_count: int = DEFAULT_WALL_SAMPLES,
    seed: int = 0,
    deadline_monotonic: float | None = None,
    min_ray_coverage: float = MIN_WALL_RAY_COVERAGE,
) -> WallThicknessReport:
  """Measures local wall thickness by inward ray-casting along surface normals.

  Samples `sample_count` area-weighted points across the mesh surface, offsets
  each ray origin slightly inward along `-normal`, and records the nearest
  opposing triangle intersection using Möller-Trumbore ray-triangle tests
  accelerated with a uniform 3D spatial grid when `len(triangles) > 64`.

  When `min_wall_limit_mm <= 0.0` and `max_wall_limit_mm is None`, runs in
  measurement-only mode (returns exact thickness quantiles and passes whenever
  ray coverage meets `min_ray_coverage`).

  Args:
    vertices: Sequence of `(x, y, z)` vertex coordinates in mm.
    triangles: Sequence of `(i0, i1, i2)` triangle vertex indices.
    min_wall_limit_mm: Minimum permitted 1st-percentile wall thickness in mm
      (`0.0` for measurement-only).
    max_wall_limit_mm: Optional upper wall-thickness bound in mm.
    sample_count: Number of inward rays to cast (default 400).
    seed: Deterministic RNG seed for surface sampling.
    deadline_monotonic: Optional `time.monotonic()` cutoff to bound runtime.
    min_ray_coverage: Minimum fraction of inward rays that must strike an
      opposing wall face for the measurement to pass.

  Returns:
    `WallThicknessReport` with quantiles, ray coverage, and worst witness.
  """
  pts: list[_Point3] = [
      (float(v[0]), float(v[1]), float(v[2])) for v in vertices
  ]
  n_pts = len(pts)
  tri_verts: list[tuple[_Point3, _Point3, _Point3]] = []
  tri_normals: list[_Point3] = []
  tri_aabbs: list[_Aabb] = []
  cum_areas: list[float] = []
  running_area = 0.0

  for raw_t in triangles:
    i0, i1, i2 = int(raw_t[0]), int(raw_t[1]), int(raw_t[2])
    if not (0 <= i0 < n_pts and 0 <= i1 < n_pts and 0 <= i2 < n_pts):
      continue
    v0, v1, v2 = pts[i0], pts[i1], pts[i2]
    e1x, e1y, e1z = v1[0] - v0[0], v1[1] - v0[1], v1[2] - v0[2]
    e2x, e2y, e2z = v2[0] - v0[0], v2[1] - v0[1], v2[2] - v0[2]
    nx = e1y * e2z - e1z * e2y
    ny = e1z * e2x - e1x * e2z
    nz = e1x * e2y - e1y * e2x
    mag = math.sqrt(nx * nx + ny * ny + nz * nz)
    if mag <= 1e-12:
      continue
    tri_verts.append((v0, v1, v2))
    tri_normals.append((nx / mag, ny / mag, nz / mag))
    tri_aabbs.append((
        min(v0[0], v1[0], v2[0]) - 1e-6,
        min(v0[1], v1[1], v2[1]) - 1e-6,
        min(v0[2], v1[2], v2[2]) - 1e-6,
        max(v0[0], v1[0], v2[0]) + 1e-6,
        max(v0[1], v1[1], v2[1]) + 1e-6,
        max(v0[2], v1[2], v2[2]) + 1e-6,
    ))
    running_area += 0.5 * mag
    cum_areas.append(running_area)

  eff_samples = max(1, int(sample_count))
  if running_area <= 0.0 or not tri_verts:
    return WallThicknessReport(
        passed=False,
        min_wall_limit_mm=min_wall_limit_mm,
        max_wall_limit_mm=max_wall_limit_mm,
        sample_count=0,
        hit_count=0,
        ray_coverage=0.0,
        min_mm=None,
        p01_mm=None,
        p10_mm=None,
        p50_mm=None,
        p90_mm=None,
        worst_location_mm=None,
    )

  mesh_aabb: _Aabb = (
      min(b[0] for b in tri_aabbs),
      min(b[1] for b in tri_aabbs),
      min(b[2] for b in tri_aabbs),
      max(b[3] for b in tri_aabbs),
      max(b[4] for b in tri_aabbs),
      max(b[5] for b in tri_aabbs),
  )
  diag = math.sqrt(
      (mesh_aabb[3] - mesh_aabb[0]) ** 2
      + (mesh_aabb[4] - mesh_aabb[1]) ** 2
      + (mesh_aabb[5] - mesh_aabb[2]) ** 2
  )
  ray_eps = max(1e-5, min(1e-3, diag * 1e-5))
  max_ray_t = max(1.0, diag * 1.05)

  n_tris = len(tri_verts)
  grid = (
      _UniformTriangleGrid(tri_aabbs, mesh_aabb)
      if n_tris > _GRID_ACCEL_MIN_TRIS
      else None
  )

  rng = random.Random(seed)
  hits: list[float] = []
  opposing_skin_hits: list[float] = []
  worst_t = math.inf
  worst_pt: _Point3 | None = None
  samples_cast = 0
  partial = False
  extents_mm: tuple[float, float, float] = (
      round(mesh_aabb[3] - mesh_aabb[0], 4),
      round(mesh_aabb[4] - mesh_aabb[1], 4),
      round(mesh_aabb[5] - mesh_aabb[2], 4),
  )

  for sample_idx in range(eff_samples):
    if (
        deadline_monotonic is not None
        and (sample_idx & 15) == 0
        and time.monotonic() >= deadline_monotonic
    ):
      partial = True
      break
    samples_cast += 1
    u_area = rng.random() * running_area
    src_idx = min(bisect.bisect_left(cum_areas, u_area), n_tris - 1)
    r1 = math.sqrt(rng.random())
    r2 = rng.random()
    w0 = 1.0 - r1
    w1 = r1 * (1.0 - r2)
    w2 = r1 * r2
    sv0, sv1, sv2 = tri_verts[src_idx]
    px = w0 * sv0[0] + w1 * sv1[0] + w2 * sv2[0]
    py = w0 * sv0[1] + w1 * sv1[1] + w2 * sv2[1]
    pz = w0 * sv0[2] + w1 * sv1[2] + w2 * sv2[2]
    snx, sny, snz = tri_normals[src_idx]
    dx, dy, dz = -snx, -sny, -snz
    ox = px + dx * ray_eps
    oy = py + dy * ray_eps
    oz = pz + dz * ray_eps

    hit_t: float | None = None
    hit_tri = -1
    if grid is not None:
      hit_t, hit_tri = grid.trace_nearest(
          ox,
          oy,
          oz,
          dx,
          dy,
          dz,
          src_idx,
          ray_eps,
          max_ray_t,
          tri_verts,
          tri_aabbs,
      )
    else:
      best_t = max_ray_t
      for tgt_idx in range(n_tris):
        if tgt_idx == src_idx:
          continue
        if not _ray_aabb_hits(
            ox, oy, oz, dx, dy, dz, tri_aabbs[tgt_idx], best_t
        ):
          continue
        tv0, tv1, tv2 = tri_verts[tgt_idx]
        t_hit = _moller_trumbore(
            ox, oy, oz, dx, dy, dz, tv0, tv1, tv2, ray_eps, best_t
        )
        if t_hit is not None and t_hit < best_t:
          best_t = t_hit
          hit_t = t_hit
          hit_tri = tgt_idx

    if hit_t is not None:
      thickness = hit_t + ray_eps
      hits.append(thickness)
      if hit_tri >= 0:
        tnx, tny, tnz = tri_normals[hit_tri]
        if (snx * tnx + sny * tny + snz * tnz) < -0.85:
          opposing_skin_hits.append(thickness)
      if thickness < worst_t:
        worst_t = thickness
        worst_pt = (
            round(px, 3) + 0.0,
            round(py, 3) + 0.0,
            round(pz, 3) + 0.0,
        )

  denom = float(samples_cast) if samples_cast > 0 else float(eff_samples)
  coverage = len(hits) / denom
  if not hits:
    return WallThicknessReport(
        passed=False,
        min_wall_limit_mm=min_wall_limit_mm,
        max_wall_limit_mm=max_wall_limit_mm,
        sample_count=samples_cast,
        hit_count=0,
        ray_coverage=0.0,
        min_mm=None,
        p01_mm=None,
        p10_mm=None,
        p50_mm=None,
        p90_mm=None,
        worst_location_mm=None,
        partial=partial,
        opposing_skin_hits_mm=(),
        bbox_extents_mm=extents_mm,
    )

  min_val = min(hits)
  p01_val = _percentile(hits, 1.0)
  p10_val = _percentile(hits, 10.0)
  p50_val = _percentile(hits, 50.0)
  p90_val = _percentile(hits, 90.0)

  meets_min = min_wall_limit_mm <= 0.0 or p01_val >= (min_wall_limit_mm - 1e-3)
  meets_max = max_wall_limit_mm is None or p50_val <= (max_wall_limit_mm + 1e-3)
  passed = bool(
      not partial and coverage >= min_ray_coverage and meets_min and meets_max
  )

  return WallThicknessReport(
      passed=passed,
      min_wall_limit_mm=min_wall_limit_mm,
      max_wall_limit_mm=max_wall_limit_mm,
      sample_count=samples_cast,
      hit_count=len(hits),
      ray_coverage=round(coverage, 4),
      min_mm=round(min_val, 3),
      p01_mm=round(p01_val, 3),
      p10_mm=round(p10_val, 3),
      p50_mm=round(p50_val, 3),
      p90_mm=round(p90_val, 3),
      worst_location_mm=worst_pt,
      partial=partial,
      opposing_skin_hits_mm=tuple(opposing_skin_hits),
      bbox_extents_mm=extents_mm,
  )


def check_sheet_metal_gauge(
    wall_report: WallThicknessReport,
    *,
    profile: process_profiles.ProcessProfile,
    max_gauge_spread: float = SHEET_METAL_MAX_GAUGE_SPREAD,
) -> SheetMetalGaugeReport:
  """Verifies uniform sheet-metal gauge from opposing-skin wall measurements.

  Excludes perimeter cut-edge rays (which travel across the full plate width
  rather than through the sheet thickness) by clustering opposing-skin hits
  near the thin sheet mode, and rejects chunky non-sheet solids (e.g. a 4 mm
  cube) whose lateral extents do not exceed `2.5x` the measured gauge.
  """
  min_g = profile.min_wall_mm
  max_g = (
      profile.max_wall_mm
      if profile.max_wall_mm is not None
      else process_profiles.SHEET_METAL_MAX_WALL_MM
  )
  skin_hits = list(wall_report.opposing_skin_hits_mm)
  if len(skin_hits) >= 8:
    base_gauge = _percentile(skin_hits, 25.0)
    # Exclude perimeter cut-edge rays traveling laterally across the sheet.
    filtered_skin = [
        h for h in skin_hits if h <= max(base_gauge * 2.5, max_g * 1.25)
    ]
    skin_coverage_ratio = len(filtered_skin) / float(len(skin_hits))
    if len(filtered_skin) >= 8 and skin_coverage_ratio >= 0.55:
      p10: float | None = _percentile(filtered_skin, 10.0)
      p50: float | None = _percentile(filtered_skin, 50.0)
      p90: float | None = _percentile(filtered_skin, 90.0)
    else:
      p10 = _percentile(skin_hits, 10.0)
      p50 = _percentile(skin_hits, 50.0)
      p90 = _percentile(skin_hits, 90.0)
  else:
    p10 = wall_report.p10_mm
    p50 = wall_report.p50_mm
    p90 = wall_report.p90_mm

  if p10 is None or p50 is None or p90 is None or p50 <= 1e-6:
    return SheetMetalGaugeReport(
        passed=False,
        median_thickness_mm=p50,
        gauge_spread_ratio=None,
        max_gauge_spread=max_gauge_spread,
        min_gauge_mm=min_g,
        max_gauge_mm=max_g,
        failure_reason="unmeasurable",
    )
  spread = (p90 - p10) / p50
  spread_exceeded = spread > max_gauge_spread + 1e-6
  below_min = p50 < min_g - 1e-3
  above_max = p50 > max_g + 1e-3
  not_sheet = False
  if wall_report.bbox_extents_mm is not None:
    s_ext = sorted(wall_report.bbox_extents_mm)
    # A sheet-metal body must be substantially wider than its gauge along at
    # least two principal dimensions (rejects solid cubes / chunky blocks).
    if s_ext[1] < p50 * 2.5 - 1e-3 or s_ext[2] < p50 * 2.5 - 1e-3:
      not_sheet = True
  passed = not (spread_exceeded or below_min or above_max or not_sheet)
  failure_reason: str | None = None
  if not_sheet:
    failure_reason = "not_sheet_geometry"
  elif spread_exceeded:
    failure_reason = "gauge_spread"
  elif below_min:
    failure_reason = "below_min_gauge"
  elif above_max:
    failure_reason = "above_max_gauge"
  return SheetMetalGaugeReport(
      passed=passed,
      median_thickness_mm=round(p50, 3),
      gauge_spread_ratio=round(spread, 4),
      max_gauge_spread=max_gauge_spread,
      min_gauge_mm=min_g,
      max_gauge_mm=max_g,
      failure_reason=failure_reason,
  )


def evaluate_mesh_dfm(
    vertices: Sequence[Sequence[float]],
    triangles: Sequence[Sequence[int]],
    *,
    process: str = "general",
    material: str = "",
    print_up: Sequence[float] = (0.0, 0.0, 1.0),
    checks: Sequence[str] = ("wall_thickness", "overhangs", "sharp_slivers"),
    min_wall_mm: float | None = None,
    max_wall_mm: float | None = None,
    max_overhang_deg: float | None = None,
    min_wedge_angle_deg: float | None = None,
    sample_count: int = DEFAULT_WALL_SAMPLES,
    max_overhang_fraction: float = (
        printability_metrics.DEFAULT_MAX_OVERHANG_FRACTION
    ),
    sheet_metal_max_gauge_spread: float = SHEET_METAL_MAX_GAUGE_SPREAD,
    min_wall_ray_coverage: float = MIN_WALL_RAY_COVERAGE,
    part_name: str = "",
    seed: int = 0,
    deadline_monotonic: float | None = None,
    explicit_sliver_request: bool = False,
    nozzle_width_mm: float | None = None,
    declared_support_zones: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
  """Runs opt-in process-aware DFM checks on one triangle mesh.

  Args:
    vertices: Sequence of `(x, y, z)` mesh coordinates in mm.
    triangles: Sequence of `(i0, i1, i2)` triangle vertex indices.
    process: Manufacturing process (`general`, `cnc`, `sheet_metal`,
      `injection_molding`, `die_casting`, `casting`, `extrusion`,
      `pultruded_cf`, `fdm`, `sla`, `sls`, `mjf`, `cots`, `fastener`). Defaults
      to `'general'` (measurement-only, never silently assuming FDM).
    material: Optional material hint (distinguishes CNC metal vs plastic).
    print_up: Build-up direction `(ux, uy, uz)` for bed-printed overhang checks.
    checks: Subset of `('wall_thickness', 'overhangs', 'sharp_slivers',
      'sheet_metal_gauge')`.
    min_wall_mm: Optional explicit minimum wall limit override in mm.
    max_wall_mm: Optional explicit maximum wall limit override in mm.
    max_overhang_deg: Optional explicit max overhang angle from vertical (deg).
    min_wedge_angle_deg: Optional explicit sharp-sliver wedge angle (deg).
    sample_count: Ray count for wall-thickness sampling.
    max_overhang_fraction: Maximum permitted unsupported overhang ratio.
    sheet_metal_max_gauge_spread: Max permitted IQR/median ratio for sheet metal
      uniform-gauge checks.
    min_wall_ray_coverage: Minimum inward ray hit ratio before warning.
    part_name: Optional part label attached to structured findings.
    seed: Deterministic RNG seed for ray sampling.
    deadline_monotonic: Optional `time.monotonic()` cutoff to bound runtime.
    explicit_sliver_request: True when caller explicitly requested
      `'sharp_slivers'` individually rather than via the `'dfm'` bundle.
    nozzle_width_mm: Optional FDM extruder nozzle diameter in mm; when `process`
      is `'fdm'` and `min_wall_mm` is omitted, derives `3 * nozzle_width_mm`.
    declared_support_zones: Optional sequence of `{"bbox_mm": [x0..z1]}` zones
      explicitly marked for sacrificial/soluble supports during overhang checks.

  Returns:
    JSON-serializable dictionary with `passed`, `process`, `material`,
    `limit_source`, `assumptions`, `failure_context`, per-check sub-reports,
    and contextualized `findings`.
  """
  eff_min_wall_override = min_wall_mm
  derived_nozzle_wall = False
  if (
      eff_min_wall_override is None
      and nozzle_width_mm is not None
      and math.isfinite(float(nozzle_width_mm))
      and float(nozzle_width_mm) > 0.0
      and process_profiles.normalize_process_name(process) == "fdm"
  ):
    eff_min_wall_override = round(3.0 * float(nozzle_width_mm), 4)
    derived_nozzle_wall = True

  profile = process_profiles.resolve_process_profile(
      process,
      material=material,
      min_wall_mm=eff_min_wall_override,
      max_wall_mm=max_wall_mm,
  )
  has_explicit_wall_override = (
      eff_min_wall_override is not None or max_wall_mm is not None
  )
  if has_explicit_wall_override:
    limit_source = "explicit_override"
  elif profile.is_measurement_only:
    limit_source = "measurement_only"
  else:
    limit_source = "process_profile_heuristic"

  if min_wall_mm is not None:
    min_wall_source = checker_contract.SOURCE_EXPLICIT
  elif derived_nozzle_wall:
    min_wall_source = checker_contract.SOURCE_DERIVED
  elif profile.min_wall_mm <= 0.0:
    min_wall_source = checker_contract.SOURCE_UNSET
  else:
    min_wall_source = checker_contract.SOURCE_PROCESS_PROFILE

  if max_wall_mm is not None:
    max_wall_source = checker_contract.SOURCE_EXPLICIT
  elif profile.max_wall_mm is None:
    max_wall_source = checker_contract.SOURCE_UNSET
  else:
    max_wall_source = checker_contract.SOURCE_PROCESS_PROFILE

  sheet_spread_source = checker_contract.source_if_explicit(
      sheet_metal_max_gauge_spread != SHEET_METAL_MAX_GAUGE_SPREAD
  )
  overhang_frac_source = checker_contract.source_if_explicit(
      max_overhang_fraction
      != printability_metrics.DEFAULT_MAX_OVERHANG_FRACTION
  )

  requested = {str(c).strip().lower() for c in checks if str(c).strip()}
  findings: list[dict[str, Any]] = []
  checks_executed: list[str] = []
  partial = False

  wall_report: WallThicknessReport | None = None
  sheet_report: SheetMetalGaugeReport | None = None
  overhang_report: printability_metrics.OverhangReport | None = None
  sliver_report: printability_metrics.SharpSliverReport | None = None

  part_prefix = f"{part_name}: " if part_name else ""
  eff_overhang_deg = (
      float(max_overhang_deg)
      if max_overhang_deg is not None
      else profile.default_max_overhang_deg
  )
  eff_wedge_deg = (
      float(min_wedge_angle_deg)
      if min_wedge_angle_deg is not None
      else printability_metrics.SHARP_SLIVER_MIN_WEDGE_DEG
  )

  if "wall_thickness" in requested or (
      "sheet_metal_gauge" in requested and profile.check_uniform_gauge
  ):
    should_measure_wall = (
        profile.min_wall_mm > 0.0
        or profile.max_wall_mm is not None
        or (profile.is_measurement_only and "wall_thickness" in requested)
    )
    if should_measure_wall:
      checks_executed.append("wall_thickness")
      wall_report = measure_wall_thickness(
          vertices,
          triangles,
          min_wall_limit_mm=profile.min_wall_mm,
          max_wall_limit_mm=profile.max_wall_mm,
          sample_count=sample_count,
          seed=seed,
          deadline_monotonic=deadline_monotonic,
          min_ray_coverage=min_wall_ray_coverage,
      )
      if wall_report.partial:
        partial = True
        findings.append(
            checker_contract.contextualize_finding(
                {
                    "severity": "warning",
                    "check": "dfm_time_budget",
                    "part": part_name,
                    "message": (
                        f"{part_prefix}Wall-thickness ray sampling reached the"
                        f" time budget after {wall_report.sample_count} rays."
                    ),
                },
                failure_class=checker_contract.FAILURE_CONTEXTUAL,
                measured=float(wall_report.sample_count),
                threshold=float(sample_count),
                direction="min",
                unit="count",
                assumption_key="wall_samples",
                assumption_source=checker_contract.SOURCE_DEFAULT,
                interpretation_hint=(
                    "Sampling stopped early on the time budget rather than"
                    " finding bad geometry; increase `timeout_s` or lower"
                    " `assumptions_json['wall_samples']`."
                ),
            )
        )
      else:
        if wall_report.ray_coverage < min_wall_ray_coverage:
          cov_cls = (
              checker_contract.FAILURE_BLATANT
              if wall_report.ray_coverage < 0.25
              else checker_contract.FAILURE_CONTEXTUAL
          )
          cov_sev = (
              "error"
              if (
                  wall_report.ray_coverage < 0.25
                  or not profile.is_measurement_only
              )
              else "warning"
          )
          findings.append(
              checker_contract.contextualize_finding(
                  {
                      "severity": cov_sev,
                      "check": "dfm_wall_thickness",
                      "part": part_name,
                      "message": (
                          f"{part_prefix}Low inward ray coverage"
                          f" ({wall_report.ray_coverage:.0%} <"
                          f" {min_wall_ray_coverage:.0%}); mesh may be open or"
                          " inverted."
                      ),
                  },
                  failure_class=cov_cls,
                  measured=round(wall_report.ray_coverage, 4),
                  threshold=min_wall_ray_coverage,
                  direction="min",
                  unit="ratio",
                  margin_ratio=round(
                      wall_report.ray_coverage
                      / max(min_wall_ray_coverage, 1e-6),
                      4,
                  ),
                  assumption_key="min_wall_ray_coverage",
                  assumption_source=checker_contract.source_if_explicit(
                      min_wall_ray_coverage != MIN_WALL_RAY_COVERAGE
                  ),
                  interpretation_hint=(
                      "Very low ray coverage (<25%) strongly suggests inverted"
                      " face normals or an open shell; moderate coverage loss"
                      " can occur on open sheet surfaces or coarse"
                      " tessellation."
                  ),
              )
          )
        if (
            profile.min_wall_mm > 0.0
            and wall_report.p01_mm is not None
            and wall_report.p01_mm < profile.min_wall_mm - 1e-3
        ):
          loc_note = (
              f" near {list(wall_report.worst_location_mm)} mm"
              if wall_report.worst_location_mm is not None
              else ""
          )
          f_cls, m_ratio = checker_contract.classify_threshold_breach(
              wall_report.p01_mm,
              profile.min_wall_mm,
              direction="min",
              borderline_pct=0.20,
              blatant_factor=2.5,
          )
          if wall_report.p01_mm < 0.2:
            f_cls = checker_contract.FAILURE_BLATANT
          if f_cls == checker_contract.FAILURE_BLATANT:
            hint = (
                f"Wall {wall_report.p01_mm:.2f} mm is severely below the"
                f" {profile.min_wall_mm:.2f} mm limit—likely an unintended thin"
                " sliver or boolean cut-through; inspect the cross-section."
            )
          elif f_cls == checker_contract.FAILURE_BORDERLINE:
            hint = (
                f"Wall {wall_report.p01_mm:.2f} mm is within 20% of the"
                f" {min_wall_source} limit ({profile.min_wall_mm:.2f} mm);"
                " check drawing/supplier capability or override `min_wall_mm`"
                " if thin walls are intentional."
            )
          else:
            hint = (
                f"Wall {wall_report.p01_mm:.2f} mm is meaningfully thinner than"
                f" standard {profile.process} guidance"
                f" ({profile.min_wall_mm:.2f} mm); thicken the wall or confirm"
                " specialized tooling with an explicit `min_wall_mm` override."
            )
          findings.append(
              checker_contract.contextualize_finding(
                  {
                      "severity": "error",
                      "check": "dfm_wall_thickness",
                      "part": part_name,
                      "message": (
                          f"{part_prefix}1st-percentile wall thickness"
                          f" {wall_report.p01_mm:.2f} mm is below"
                          f" {profile.process} minimum"
                          f" {profile.min_wall_mm:.2f} mm{loc_note}."
                      ),
                  },
                  failure_class=f_cls,
                  measured=wall_report.p01_mm,
                  threshold=profile.min_wall_mm,
                  direction="min",
                  unit="mm",
                  margin_ratio=m_ratio,
                  assumption_key="min_wall_mm",
                  assumption_source=min_wall_source,
                  interpretation_hint=hint,
              )
          )
        if (
            profile.max_wall_mm is not None
            and wall_report.p50_mm is not None
            and wall_report.p50_mm > profile.max_wall_mm + 1e-3
        ):
          findings.append(
              checker_contract.contextualize_threshold_finding(
                  {
                      "severity": "error",
                      "check": "dfm_wall_thickness",
                      "part": part_name,
                      "message": (
                          f"{part_prefix}Median wall thickness"
                          f" {wall_report.p50_mm:.2f} mm exceeds"
                          f" {profile.process} maximum"
                          f" {profile.max_wall_mm:.2f} mm."
                      ),
                  },
                  measured=wall_report.p50_mm,
                  threshold=profile.max_wall_mm,
                  direction="max",
                  unit="mm",
                  borderline_pct=0.20,
                  blatant_factor=2.5,
                  assumption_key="max_wall_mm",
                  assumption_source=max_wall_source,
                  interpretation_hint=(
                      f"Thick median wall ({wall_report.p50_mm:.2f} mm vs"
                      f" {profile.max_wall_mm:.2f} mm) risks sink/voids or"
                      " tooling limits for this process; core out thick bosses"
                      " or override `max_wall_mm` if thick plate/resin is"
                      " valid."
                  ),
              )
          )

      if profile.check_uniform_gauge:
        checks_executed.append("sheet_metal_gauge")
        sheet_report = check_sheet_metal_gauge(
            wall_report,
            profile=profile,
            max_gauge_spread=sheet_metal_max_gauge_spread,
        )
        if not sheet_report.passed:
          med_val = sheet_report.median_thickness_mm
          spread_val = sheet_report.gauge_spread_ratio
          reason = sheet_report.failure_reason
          if reason == "unmeasurable" or med_val is None or spread_val is None:
            findings.append(
                checker_contract.contextualize_finding(
                    {
                        "severity": "error",
                        "check": "dfm_sheet_metal_gauge",
                        "part": part_name,
                        "message": (
                            f"{part_prefix}Sheet-metal uniform-gauge check"
                            " could not measure valid wall quantiles."
                        ),
                    },
                    failure_class=checker_contract.FAILURE_CONTEXTUAL,
                    direction="contextual",
                    assumption_key="min_wall_ray_coverage",
                    assumption_source=checker_contract.source_if_explicit(
                        min_wall_ray_coverage != MIN_WALL_RAY_COVERAGE
                    ),
                    interpretation_hint=(
                        "Wall thickness ray-casting returned no usable"
                        " thickness quantiles; inspect mesh closure and normal"
                        " orientation first."
                    ),
                )
            )
          elif reason == "not_sheet_geometry":
            findings.append(
                checker_contract.contextualize_finding(
                    {
                        "severity": "error",
                        "check": "dfm_sheet_metal_gauge",
                        "part": part_name,
                        "message": (
                            f"{part_prefix}Solid block (median thickness"
                            f" {med_val:.2f} mm) does not have thin-sheet"
                            " aspect ratio for sheet-metal fabrication."
                        ),
                    },
                    failure_class=checker_contract.FAILURE_HEURISTIC,
                    measured=med_val,
                    threshold=round(med_val * 2.5, 3),
                    direction="min",
                    unit="mm",
                    assumption_key="min_wall_mm",
                    assumption_source=min_wall_source,
                    interpretation_hint=(
                        "Part proportions resemble a solid block/cube rather"
                        " than formed sheet stock; switch `process` to `cnc`"
                        " or verify the intended sheet dimensions."
                    ),
                )
            )
          elif reason == "gauge_spread":
            findings.append(
                checker_contract.contextualize_threshold_finding(
                    {
                        "severity": "error",
                        "check": "dfm_sheet_metal_gauge",
                        "part": part_name,
                        "message": (
                            f"{part_prefix}Sheet-metal uniform-gauge check"
                            f" failed (median={med_val} mm,"
                            f" spread={spread_val},"
                            f" limit<={sheet_report.max_gauge_spread})."
                        ),
                    },
                    measured=spread_val,
                    threshold=sheet_metal_max_gauge_spread,
                    direction="max",
                    unit="ratio",
                    borderline_pct=0.35,
                    blatant_factor=3.0,
                    assumption_key="sheet_metal_max_gauge_spread",
                    assumption_source=sheet_spread_source,
                    interpretation_hint=(
                        "High thickness spread suggests a non-uniform machined"
                        " or cast body rather than bent sheet stock; if"
                        " hardware or coined ribs cause moderate spread, raise"
                        " `assumptions_json['sheet_metal_max_gauge_spread']`."
                    ),
                )
            )
          elif reason == "below_min_gauge":
            findings.append(
                checker_contract.contextualize_threshold_finding(
                    {
                        "severity": "error",
                        "check": "dfm_sheet_metal_gauge",
                        "part": part_name,
                        "message": (
                            f"{part_prefix}Sheet-metal median gauge"
                            f" {med_val:.2f} mm is below minimum"
                            f" {sheet_report.min_gauge_mm:.2f} mm"
                            f" (spread={spread_val})."
                        ),
                    },
                    measured=med_val,
                    threshold=sheet_report.min_gauge_mm,
                    direction="min",
                    unit="mm",
                    borderline_pct=0.20,
                    blatant_factor=2.5,
                    assumption_key="min_wall_mm",
                    assumption_source=min_wall_source,
                    interpretation_hint=(
                        "Uniform thin sheet stock is below the default"
                        " sheet-metal gauge minimum; select a thicker gauge or"
                        " override `min_wall_mm` for shim/foil stock."
                    ),
                )
            )
          elif reason == "above_max_gauge":
            findings.append(
                checker_contract.contextualize_threshold_finding(
                    {
                        "severity": "error",
                        "check": "dfm_sheet_metal_gauge",
                        "part": part_name,
                        "message": (
                            f"{part_prefix}Sheet-metal median gauge"
                            f" {med_val:.2f} mm exceeds maximum"
                            f" {sheet_report.max_gauge_mm:.2f} mm"
                            f" (spread={spread_val})."
                        ),
                    },
                    measured=med_val,
                    threshold=sheet_report.max_gauge_mm,
                    direction="max",
                    unit="mm",
                    borderline_pct=0.20,
                    blatant_factor=2.5,
                    assumption_key="max_wall_mm",
                    assumption_source=max_wall_source,
                    interpretation_hint=(
                        "Uniform thick plate exceeds typical brake-formed sheet"
                        " gauge; switch process to CNC/plate or override"
                        " `max_wall_mm` for heavy plate forming."
                    ),
                )
            )

  if "overhangs" in requested and (
      profile.requires_bed_overhang_check or max_overhang_deg is not None
  ):
    checks_executed.append("overhangs")
    overhang_report = printability_metrics.analyze_overhangs(
        vertices,
        triangles,
        print_up=print_up,
        max_overhang_deg=eff_overhang_deg,
        max_overhang_fraction=max_overhang_fraction,
        declared_support_zones=declared_support_zones,
    )
    if not overhang_report.passed:
      loc_note = (
          f" near {list(overhang_report.overhang_centroid_mm)} mm"
          if overhang_report.overhang_centroid_mm is not None
          else ""
      )
      findings.append(
          checker_contract.contextualize_threshold_finding(
              {
                  "severity": "error",
                  "check": "dfm_overhangs",
                  "part": part_name,
                  "message": (
                      f"{part_prefix}Unsupported downward-facing overhang (>"
                      f" {eff_overhang_deg:g} deg) covers"
                      f" {overhang_report.unsupported_fraction * 100.0:.1f}% of"
                      " surface area (limit <="
                      f" {max_overhang_fraction * 100.0:.1f}% for"
                      f" {profile.process}){loc_note}."
                  ),
              },
              measured=overhang_report.unsupported_fraction,
              threshold=max_overhang_fraction,
              direction="max",
              unit="ratio",
              borderline_pct=0.50,
              blatant_factor=4.0,
              measured_round=4,
              assumption_key="max_overhang_fraction",
              assumption_source=overhang_frac_source,
              interpretation_hint=(
                  "Bed-print overhang depends strongly on part orientation"
                  " (`print_up`) and whether supports are planned; try"
                  " re-orienting `print_up`, adding chamfers, or overriding"
                  " `max_overhang_deg` / `max_overhang_fraction`."
              ),
          )
      )

  run_slivers = "sharp_slivers" in requested and (
      profile.requires_sharp_sliver_check
      or min_wedge_angle_deg is not None
      or explicit_sliver_request
  )
  if run_slivers:
    checks_executed.append("sharp_slivers")
    sliver_report = printability_metrics.analyze_sharp_slivers(
        vertices,
        triangles,
        min_wedge_angle_deg=eff_wedge_deg,
    )
    if not sliver_report.passed:
      loc_note = (
          f" near {list(sliver_report.worst_witness_xyz)} mm"
          if sliver_report.worst_witness_xyz is not None
          else ""
      )
      min_ang = sliver_report.min_wedge_angle_deg
      s_cls = (
          checker_contract.FAILURE_BORDERLINE
          if (min_ang is not None and min_ang >= eff_wedge_deg * 0.8)
          else checker_contract.FAILURE_CONTEXTUAL
      )
      sliver_sev = (
          "error"
          if (
              profile.requires_sharp_sliver_check
              or min_wedge_angle_deg is not None
          )
          else "warning"
      )
      findings.append(
          checker_contract.contextualize_finding(
              {
                  "severity": sliver_sev,
                  "check": "dfm_sharp_slivers",
                  "part": part_name,
                  "message": (
                      f"{part_prefix}Detected {sliver_report.knife_edge_count}"
                      " sharp convex knife edge(s) (min wedge"
                      f" {sliver_report.min_wedge_angle_deg} deg <"
                      f" {sliver_report.threshold_deg} deg){loc_note}."
                  ),
              },
              failure_class=s_cls,
              measured=min_ang,
              threshold=sliver_report.threshold_deg,
              direction="min",
              unit="deg",
              margin_ratio=(
                  round(min_ang / max(sliver_report.threshold_deg, 1e-6), 4)
                  if min_ang is not None
                  else None
              ),
              assumption_key="min_wedge_angle_deg",
              assumption_source=checker_contract.source_if_explicit(
                  min_wedge_angle_deg is not None
              ),
              interpretation_hint=(
                  "Sharp convex wedges are fragile on FDM/SLA prints, but may"
                  " be intentional chamfers, blades, or aerodynamic edges;"
                  " verify intent or tune `min_wedge_angle_deg`."
              ),
          )
      )

  assumptions: dict[str, Any] = {
      "process": checker_contract.assumption(
          name="process",
          value=profile.process,
          default="general",
          unit="",
          source=(
              checker_contract.SOURCE_UNSET
              if profile.process == "general"
              else checker_contract.SOURCE_EXPLICIT
          ),
          intended_use=(
              "Selects process-specific wall/overhang/sliver defaults;"
              " `'general'` measures without enforcing arbitrary FDM cutoffs."
          ),
          how_to_override="gemcad_check_step(..., process='cnc'|...)",
          when_to_change=(
              "Pass the true manufacturing process when known, or leave"
              " `'general'` for measurement-only audits."
          ),
      ),
      "min_wall_mm": checker_contract.assumption(
          name="min_wall_mm",
          value=profile.min_wall_mm if profile.min_wall_mm > 0.0 else None,
          default=None,
          unit="mm",
          source=min_wall_source,
          intended_use=(
              f"Minimum manufacturable wall thickness for {profile.process!r}."
          ),
          how_to_override=(
              "gemcad_check_step(..., min_wall_mm=...) or"
              " assumptions_json['min_wall_mm']"
          ),
          when_to_change=(
              "Override with the part drawing or supplier minimum wall spec."
          ),
      ),
      "max_wall_mm": checker_contract.assumption(
          name="max_wall_mm",
          value=profile.max_wall_mm,
          default=None,
          unit="mm",
          source=max_wall_source,
          intended_use=(
              f"Maximum recommended wall thickness for {profile.process!r}."
          ),
          how_to_override=(
              "gemcad_check_step(..., max_wall_mm=...) or"
              " assumptions_json['max_wall_mm']"
          ),
          when_to_change=(
              "Adjust to resin/casting supplier sink limits or press-brake"
              " capacity."
          ),
      ),
      "wall_samples": checker_contract.assumption(
          name="wall_samples",
          value=sample_count,
          default=DEFAULT_WALL_SAMPLES,
          unit="count",
          source=checker_contract.source_if_explicit(
              sample_count != DEFAULT_WALL_SAMPLES
          ),
          intended_use="Monte Carlo inward ray count per solid.",
          how_to_override="assumptions_json['wall_samples']",
          when_to_change=(
              "Raise to 800-1500 to resolve tiny ribs or borderline thin walls."
          ),
      ),
      "min_wall_ray_coverage": checker_contract.assumption(
          name="min_wall_ray_coverage",
          value=min_wall_ray_coverage,
          default=MIN_WALL_RAY_COVERAGE,
          unit="ratio",
          source=checker_contract.source_if_explicit(
              min_wall_ray_coverage != MIN_WALL_RAY_COVERAGE
          ),
          intended_use=(
              "Minimum inward ray hit coverage required for reliable"
              " wall-thickness quantiles on closed solids."
          ),
          how_to_override=(
              "evaluate_mesh_dfm(..., min_wall_ray_coverage=...) or"
              " assumptions_json['min_wall_ray_coverage']"
          ),
          when_to_change=(
              "Lower for intentionally open sheet shells or inspect mesh"
              " normals if coverage drops sharply."
          ),
      ),
  }
  if "overhangs" in checks_executed:
    assumptions["max_overhang_deg"] = checker_contract.assumption(
        name="max_overhang_deg",
        value=eff_overhang_deg,
        default=profile.default_max_overhang_deg,
        unit="deg",
        source=checker_contract.source_if_explicit(
            max_overhang_deg is not None,
            checker_contract.SOURCE_PROCESS_PROFILE,
        ),
        intended_use=(
            "Self-supporting overhang angle from vertical for bed-printed"
            " parts."
        ),
        how_to_override=(
            "gemcad_check_step(..., max_overhang_deg=...) or"
            " assumptions_json['max_overhang_deg']"
        ),
        when_to_change=(
            "Raise to 55-60 deg for tuned cooling/supports; lower to 35-40 deg"
            " for warp-prone polymers."
        ),
    )
    assumptions["max_overhang_fraction"] = checker_contract.assumption(
        name="max_overhang_fraction",
        value=max_overhang_fraction,
        default=printability_metrics.DEFAULT_MAX_OVERHANG_FRACTION,
        unit="ratio",
        source=overhang_frac_source,
        intended_use=(
            "Max fraction of total surface area allowed to overhang"
            " unsupported."
        ),
        how_to_override="assumptions_json['max_overhang_fraction']",
        when_to_change=(
            "Raise to 0.15-0.30 when sacrificial/soluble supports are planned."
        ),
    )
    if declared_support_zones:
      assumptions["declared_support_zones"] = checker_contract.assumption(
          name="declared_support_zones",
          value=len(declared_support_zones),
          default=0,
          unit="count",
          source=checker_contract.SOURCE_EXPLICIT,
          intended_use=(
              "Explicitly declared sacrificial/soluble support-zone AABBs"
              " exempted from unsupported overhang checks."
          ),
          how_to_override="assumptions_json['declared_support_zones']",
          when_to_change=(
              "Remove or narrow support zones for support-free printability."
          ),
      )
  if "sharp_slivers" in checks_executed:
    assumptions["min_wedge_angle_deg"] = checker_contract.assumption(
        name="min_wedge_angle_deg",
        value=eff_wedge_deg,
        default=printability_metrics.SHARP_SLIVER_MIN_WEDGE_DEG,
        unit="deg",
        source=checker_contract.source_if_explicit(
            min_wedge_angle_deg is not None
        ),
        intended_use=(
            "Minimum convex wedge angle to avoid fragile printed knife edges."
        ),
        how_to_override="assumptions_json['min_wedge_angle_deg']",
        when_to_change=(
            "Lower or skip for intentional cutting edges or machined chamfers."
        ),
    )
  if "sheet_metal_gauge" in checks_executed:
    assumptions["sheet_metal_max_gauge_spread"] = checker_contract.assumption(
        name="sheet_metal_max_gauge_spread",
        value=sheet_metal_max_gauge_spread,
        default=SHEET_METAL_MAX_GAUGE_SPREAD,
        unit="ratio",
        source=checker_contract.source_if_explicit(
            sheet_metal_max_gauge_spread != SHEET_METAL_MAX_GAUGE_SPREAD
        ),
        intended_use="Max IQR/median thickness spread for uniform sheet stock.",
        how_to_override="assumptions_json['sheet_metal_max_gauge_spread']",
        when_to_change=(
            "Raise to 0.25-0.35 on parts with coining, ribs, or PEM inserts."
        ),
    )

  if (
      derived_nozzle_wall
      and "wall_thickness" in checks_executed
      and nozzle_width_mm is not None
  ):
    assumptions["nozzle_width_mm"] = checker_contract.assumption(
        name="nozzle_width_mm",
        value=float(nozzle_width_mm),
        default=None,
        unit="mm",
        source=checker_contract.SOURCE_EXPLICIT,
        intended_use=(
            "Derives 3x nozzle-width minimum wall thickness for FDM prints when"
            " `min_wall_mm` is unset."
        ),
        how_to_override="assumptions_json['nozzle_width_mm']",
        when_to_change=(
            "Set to the printer nozzle diameter (e.g. 0.4, 0.6, or 0.8 mm) on"
            " FDM parts."
        ),
    )

  has_error = any(f.get("severity") == "error" for f in findings)
  out: dict[str, Any] = {
      "passed": not has_error and not partial,
      "partial": partial,
      "part": part_name,
      "process": profile.process,
      "material": material,
      "limit_source": limit_source,
      "min_wall_limit_mm": profile.min_wall_mm,
      "max_wall_limit_mm": profile.max_wall_mm,
      "checks_executed": checks_executed,
      "assumptions": assumptions,
      "failure_context": checker_contract.summarize_failure_context(findings),
      "findings": findings,
  }
  if limit_source == "measurement_only":
    out["assumptions_note"] = (
        "Measurement-only mode (no manufacturing process specified): raw wall"
        " thickness quantiles are reported without enforcing arbitrary FDM or"
        " process cutoffs. Pass `process` (e.g. 'cnc', 'injection_molding',"
        " 'sheet_metal', 'fdm') or explicit `min_wall_mm`/`max_wall_mm`"
        " overrides to gate against target manufacturing rules."
    )
  elif limit_source == "process_profile_heuristic":
    out["assumptions_note"] = (
        f"Baseline heuristic limits for process={profile.process!r}; override"
        " with `min_wall_mm`/`max_wall_mm`/`max_overhang_deg` when supplier or"
        " drawing requirements differ."
    )
  if wall_report is not None:
    out["wall_thickness"] = wall_report.to_dict()
  if sheet_report is not None:
    out["sheet_metal_gauge"] = sheet_report.to_dict()
  if overhang_report is not None:
    out["overhangs"] = overhang_report.to_dict()
  if sliver_report is not None:
    out["sharp_slivers"] = sliver_report.to_dict()
  return out
