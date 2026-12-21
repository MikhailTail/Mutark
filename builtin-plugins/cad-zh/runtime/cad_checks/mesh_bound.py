"""Conservative triangle-mesh distance lower-bound kernel.

Provides a pure-stdlib, harness-agnostic implementation of exact point-triangle,
segment-segment, and triangle-triangle distances paired with bounding-sphere
and face-normal separating-axis pruning.

Answers one conservative question for two triangle meshes `M_a` and `M_b` with
optional per-mesh surface-deviation slack:

  Is `dist(M_a, M_b) - slack_a - slack_b > threshold_mm`, and if so, what
  lower bound `L > threshold_mm` certifies that separation?

The bound never over-states the true Euclidean separation, making it suitable
as a fast prefilter before expensive B-Rep distance or boolean operations.
"""

from __future__ import annotations

from collections.abc import Sequence
import dataclasses
import math

_CROSS_EPS = 1e-9
_AXIS_MARGIN_MM = 1e-6
_AXIS_REL_MARGIN = 1e-7
_AXIS_MIN_SINE = 1e-12
_SQRT3 = math.sqrt(3.0)
_DEFAULT_MAX_CANDIDATE_PAIRS = 500_000

Point3 = tuple[float, float, float]
Tri3 = tuple[int, int, int]
TriCorners = tuple[Point3, Point3, Point3]


@dataclasses.dataclass(frozen=True)
class MeshBound:
  """Conservative distance lower-bound result from `mesh_distance_exceeds`.

  Attributes:
    proven: True when `dist(M_a, M_b) - slack_a - slack_b > threshold_mm` is
      certified for every triangle pair.
    lower_bound_mm: Certified lower bound on the slack-adjusted separation when
      `proven` is True, or the tightest witness upper-cut when False.
    candidate_pair_count: Number of triangle pairs that survived sphere pruning.
    exact_pair_count: Number of pairs evaluated with exact triangle-triangle
      distance after separating-axis screening.
  """

  proven: bool
  lower_bound_mm: float
  candidate_pair_count: int = 0
  exact_pair_count: int = 0
  truncated: bool = False


def _sub(a: Point3, b: Point3) -> Point3:
  return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _add(a: Point3, b: Point3) -> Point3:
  return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _scale(a: Point3, s: float) -> Point3:
  return (a[0] * s, a[1] * s, a[2] * s)


def _dot(a: Point3, b: Point3) -> float:
  return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross(a: Point3, b: Point3) -> Point3:
  return (
      a[1] * b[2] - a[2] * b[1],
      a[2] * b[0] - a[0] * b[2],
      a[0] * b[1] - a[1] * b[0],
  )


def _norm(a: Point3) -> float:
  return math.sqrt(a[0] * a[0] + a[1] * a[1] + a[2] * a[2])


def _dist(a: Point3, b: Point3) -> float:
  dx = a[0] - b[0]
  dy = a[1] - b[1]
  dz = a[2] - b[2]
  return math.sqrt(dx * dx + dy * dy + dz * dz)


def triangle_bounding_sphere(tri: TriCorners) -> tuple[Point3, float]:
  """Returns `(centroid, enclosing_radius)` for a single 3D triangle."""
  a, b, c = tri
  cx = (a[0] + b[0] + c[0]) / 3.0
  cy = (a[1] + b[1] + c[1]) / 3.0
  cz = (a[2] + b[2] + c[2]) / 3.0
  center = (cx, cy, cz)
  r = max(_dist(a, center), _dist(b, center), _dist(c, center))
  return center, r


def point_triangle_distance(
    p: Point3, a: Point3, b: Point3, c: Point3
) -> float:
  """Exact Euclidean distance from point `p` to triangle `abc`.

  Uses Voronoi-region closest-point classification (Ericson, Real-Time
  Collision Detection, section 5.1.5) with degenerate-triangle fallback.

  Args:
    p: Query point `(x, y, z)`.
    a: First triangle vertex.
    b: Second triangle vertex.
    c: Third triangle vertex.

  Returns:
    Exact non-negative Euclidean distance from `p` to triangle `abc`.
  """
  ab = _sub(b, a)
  ac = _sub(c, a)
  ap = _sub(p, a)
  d1 = _dot(ab, ap)
  d2 = _dot(ac, ap)
  if d1 <= 0.0 and d2 <= 0.0:
    return _dist(p, a)

  bp = _sub(p, b)
  d3 = _dot(ab, bp)
  d4 = _dot(ac, bp)
  if d3 >= 0.0 and d4 <= d3:
    return _dist(p, b)

  vc = d1 * d4 - d3 * d2
  if vc <= 0.0 and d1 >= 0.0 and d3 <= 0.0:
    denom = d1 - d3
    if denom > 1e-18:
      v = d1 / denom
      return _dist(p, _add(a, _scale(ab, v)))

  cp = _sub(p, c)
  d5 = _dot(ab, cp)
  d6 = _dot(ac, cp)
  if d6 >= 0.0 and d5 <= d6:
    return _dist(p, c)

  vb = d5 * d2 - d1 * d6
  if vb <= 0.0 and d2 >= 0.0 and d6 <= 0.0:
    denom = d2 - d6
    if denom > 1e-18:
      w = d2 / denom
      return _dist(p, _add(a, _scale(ac, w)))

  va = d3 * d6 - d5 * d4
  if va <= 0.0 and (d4 - d3) >= 0.0 and (d5 - d6) >= 0.0:
    denom = (d4 - d3) + (d5 - d6)
    if denom > 1e-18:
      w = (d4 - d3) / denom
      return _dist(p, _add(b, _scale(_sub(c, b), w)))

  denom = va + vb + vc
  if abs(denom) > 1e-18:
    v = vb / denom
    w = vc / denom
    closest = _add(_add(a, _scale(ab, v)), _scale(ac, w))
    return _dist(p, closest)

  return min(
      segment_segment_distance(p, p, a, b),
      segment_segment_distance(p, p, b, c),
      segment_segment_distance(p, p, c, a),
  )


def segment_segment_distance(
    p1: Point3, q1: Point3, p2: Point3, q2: Point3
) -> float:
  """Exact Euclidean distance between line segments `p1q1` and `p2q2`.

  Implements Ericson, Real-Time Collision Detection, section 5.1.9, including
  degenerate zero-length segments.

  Args:
    p1: Start of first segment.
    q1: End of first segment.
    p2: Start of second segment.
    q2: End of second segment.

  Returns:
    Exact non-negative Euclidean distance between the two segments.
  """
  eps = 1e-18
  d1 = _sub(q1, p1)
  d2 = _sub(q2, p2)
  r = _sub(p1, p2)
  a = _dot(d1, d1)
  e = _dot(d2, d2)
  f = _dot(d2, r)

  if a <= eps and e <= eps:
    return _dist(p1, p2)
  if a <= eps:
    s = 0.0
    t = max(0.0, min(1.0, f / e))
  else:
    c = _dot(d1, r)
    if e <= eps:
      t = 0.0
      s = max(0.0, min(1.0, -c / a))
    else:
      b = _dot(d1, d2)
      denom = a * e - b * b
      if denom > eps * max(a * e, 1.0):
        s = max(0.0, min(1.0, (b * f - c * e) / denom))
      else:
        s = 0.0
      t = (b * s + f) / e
      if t < 0.0:
        t = 0.0
        s = max(0.0, min(1.0, -c / a))
      elif t > 1.0:
        t = 1.0
        s = max(0.0, min(1.0, (b - c) / a))

  c1 = _add(p1, _scale(d1, s))
  c2 = _add(p2, _scale(d2, t))
  return _dist(c1, c2)


def segment_crosses_triangle(
    p: Point3, q: Point3, a: Point3, b: Point3, c: Point3
) -> bool:
  """Returns True if segment `pq` intersects triangle `abc` (tolerant)."""
  direction = _sub(q, p)
  e1 = _sub(b, a)
  e2 = _sub(c, a)
  h = _cross(direction, e2)
  det = _dot(e1, h)
  scale = _norm(direction) * _norm(e1) * _norm(e2)
  if abs(det) <= 1e-14 * max(scale, 1e-300):
    return False
  inv_det = 1.0 / det
  s = _sub(p, a)
  u = inv_det * _dot(s, h)
  if u < -_CROSS_EPS or u > 1.0 + _CROSS_EPS:
    return False
  qv = _cross(s, e1)
  v = inv_det * _dot(direction, qv)
  if v < -_CROSS_EPS or u + v > 1.0 + _CROSS_EPS:
    return False
  t = inv_det * _dot(e2, qv)
  return -_CROSS_EPS <= t <= 1.0 + _CROSS_EPS


def _normal_axis_gap(tri_s: TriCorners, tri_t: TriCorners) -> float:
  """Returns non-negative projection gap between `tri_s` and `tri_t` on `tri_s`'s normal."""
  origin = tri_s[0]
  e1 = _sub(tri_s[1], origin)
  e2 = _sub(tri_s[2], origin)
  normal = _cross(e1, e2)
  n_len = _norm(normal)
  if n_len <= 0.0 or n_len <= _AXIS_MIN_SINE * (_norm(e1) * _norm(e2)):
    return 0.0
  unit = _scale(normal, 1.0 / n_len)
  ps = [_dot(_sub(v, origin), unit) for v in tri_s]
  pt = [_dot(_sub(v, origin), unit) for v in tri_t]
  gap = max(min(pt) - max(ps), min(ps) - max(pt))
  return max(gap, 0.0)


def triangle_pair_axis_bound(tri_a: TriCorners, tri_b: TriCorners) -> float:
  """Returns a conservative separating-axis lower bound between two triangles."""
  gap = max(_normal_axis_gap(tri_a, tri_b), _normal_axis_gap(tri_b, tri_a))
  origin = tri_a[0]
  max_comp = 0.0
  for v in (*tri_a, *tri_b):
    max_comp = max(
        max_comp,
        abs(v[0] - origin[0]),
        abs(v[1] - origin[1]),
        abs(v[2] - origin[2]),
    )
  extent = _SQRT3 * max_comp
  return gap - (_AXIS_MARGIN_MM + _AXIS_REL_MARGIN * extent)


def triangle_pair_distance(tri_a: TriCorners, tri_b: TriCorners) -> float:
  """Exact Euclidean distance between triangles `tri_a` and `tri_b`."""
  a0, a1, a2 = tri_a
  b0, b1, b2 = tri_b

  edges_a = ((a0, a1), (a1, a2), (a2, a0))
  edges_b = ((b0, b1), (b1, b2), (b2, b0))
  for pa, qa in edges_a:
    if segment_crosses_triangle(pa, qa, b0, b1, b2):
      return 0.0
  for pb, qb in edges_b:
    if segment_crosses_triangle(pb, qb, a0, a1, a2):
      return 0.0

  best = min(
      point_triangle_distance(a0, b0, b1, b2),
      point_triangle_distance(a1, b0, b1, b2),
      point_triangle_distance(a2, b0, b1, b2),
      point_triangle_distance(b0, a0, a1, a2),
      point_triangle_distance(b1, a0, a1, a2),
      point_triangle_distance(b2, a0, a1, a2),
  )
  if best == 0.0:
    return 0.0
  for pa, qa in edges_a:
    for pb, qb in edges_b:
      d = segment_segment_distance(pa, qa, pb, qb)
      if d < best:
        best = d
        if best == 0.0:
          return 0.0
  return best


def _extract_valid_triangles(
    vertices: Sequence[Sequence[float]], triangles: Sequence[Sequence[int]]
) -> tuple[list[TriCorners], list[Point3], list[float]]:
  """Extracts triangle corners and enclosing spheres for valid indices."""
  n_v = len(vertices)
  pts: list[Point3] = [
      (float(v[0]), float(v[1]), float(v[2])) for v in vertices
  ]
  corners: list[TriCorners] = []
  centers: list[Point3] = []
  radii: list[float] = []
  for tri in triangles:
    if len(tri) < 3:
      continue
    i0, i1, i2 = int(tri[0]), int(tri[1]), int(tri[2])
    if (
        not (0 <= i0 < n_v and 0 <= i1 < n_v and 0 <= i2 < n_v)
        or i0 == i1
        or i1 == i2
        or i2 == i0
    ):
      continue
    tc = (pts[i0], pts[i1], pts[i2])
    ctr, rad = triangle_bounding_sphere(tc)
    corners.append(tc)
    centers.append(ctr)
    radii.append(rad)
  return corners, centers, radii


def _mesh_aabb(
    centers: Sequence[Point3], radii: Sequence[float]
) -> tuple[float, float, float, float, float, float]:
  """Conservative world-axis bounding box derived from triangle spheres."""
  min_x = min(c[0] - r for c, r in zip(centers, radii))
  min_y = min(c[1] - r for c, r in zip(centers, radii))
  min_z = min(c[2] - r for c, r in zip(centers, radii))
  max_x = max(c[0] + r for c, r in zip(centers, radii))
  max_y = max(c[1] + r for c, r in zip(centers, radii))
  max_z = max(c[2] + r for c, r in zip(centers, radii))
  return (min_x, min_y, min_z, max_x, max_y, max_z)


def _aabb_gap(
    box_a: tuple[float, float, float, float, float, float],
    box_b: tuple[float, float, float, float, float, float],
) -> float:
  dx = max(0.0, box_a[0] - box_b[3], box_b[0] - box_a[3])
  dy = max(0.0, box_a[1] - box_b[4], box_b[1] - box_a[4])
  dz = max(0.0, box_a[2] - box_b[5], box_b[2] - box_a[5])
  return math.sqrt(dx * dx + dy * dy + dz * dz)


def _point_in_closed_mesh(
    pt: Point3,
    corners: Sequence[tuple[Point3, Point3, Point3]],
) -> bool:
  """Returns True when `pt` lies strictly inside a closed triangle mesh.

  Uses Möller-Trumbore ray-casting parity along two irrational off-axis
  directions (voting / fallback if a ray hits a triangle edge) so nested
  closed solids are never certified as separated.
  """
  if len(corners) < 4:
    return False
  px, py, pz = pt
  # Three mutually-incommensurable unit rays avoid hitting cube corners or
  # diagonal face seams simultaneously; majority vote gives robust parity.
  dirs = (
      (0.7273197848526658, 0.5186832761090386, 0.4494147198161975),
      (0.3204968917168857, 0.8729300822577783, 0.3677971103399758),
      (0.4789260292588557, 0.2904318873539127, 0.8284196865757966),
  )
  inside_votes = 0
  for dx, dy, dz in dirs:
    hits = 0
    for a, b, c in corners:
      e1x, e1y, e1z = b[0] - a[0], b[1] - a[1], b[2] - a[2]
      e2x, e2y, e2z = c[0] - a[0], c[1] - a[1], c[2] - a[2]
      hx = dy * e2z - dz * e2y
      hy = dz * e2x - dx * e2z
      hz = dx * e2y - dy * e2x
      det = e1x * hx + e1y * hy + e1z * hz
      if abs(det) <= 1e-12:
        continue
      inv_det = 1.0 / det
      sx, sy, sz = px - a[0], py - a[1], pz - a[2]
      u = (sx * hx + sy * hy + sz * hz) * inv_det
      if u < -1e-9 or u > 1.0 + 1e-9:
        continue
      qx = sy * e1z - sz * e1y
      qy = sz * e1x - sx * e1z
      qz = sx * e1y - sy * e1x
      v = (dx * qx + dy * qy + dz * qz) * inv_det
      if v < -1e-9 or (u + v) > 1.0 + 1e-9:
        continue
      t = (e2x * qx + e2y * qy + e2z * qz) * inv_det
      if t > 1e-9:
        hits += 1
    if (hits & 1) == 1:
      inside_votes += 1
  return inside_votes >= 2


def mesh_distance_exceeds(
    verts_a: Sequence[Sequence[float]],
    tris_a: Sequence[Sequence[int]],
    verts_b: Sequence[Sequence[float]],
    tris_b: Sequence[Sequence[int]],
    threshold_mm: float,
    *,
    slack_a_mm: float = 0.0,
    slack_b_mm: float = 0.0,
    max_candidate_pairs: int = _DEFAULT_MAX_CANDIDATE_PAIRS,
) -> MeshBound:
  """Conservatively tests whether `dist(M_a, M_b) - slack > threshold_mm`.

  Checks solid containment when AABBs overlap so nested solids never certify as
  separated, and caps `lower_bound_mm` to `nextafter(threshold_mm, inf)`
  whenever any triangle pair was pruned by the spatial grid so the returned
  lower bound is strictly sound.

  Args:
    verts_a: `(Va, 3)` vertices for mesh A in mm.
    tris_a: `(Ta, 3)` triangle index triples for mesh A.
    verts_b: `(Vb, 3)` vertices for mesh B in mm.
    tris_b: `(Tb, 3)` triangle index triples for mesh B.
    threshold_mm: Minimum clearance distance to certify (mm).
    slack_a_mm: Non-negative chordal/surface deviation slack for mesh A (mm).
    slack_b_mm: Non-negative chordal/surface deviation slack for mesh B (mm).
    max_candidate_pairs: Candidate-pair memory/CPU guard above which the proof
      fails closed (`proven=False`) so callers fall back to exact B-Rep.

  Returns:
    `MeshBound` with `proven=True` only when every triangle pair is certified
    strictly beyond `threshold_mm` after subtracting combined slack and neither
    mesh encloses the other.
  """
  corners_a, centers_a, radii_a = _extract_valid_triangles(verts_a, tris_a)
  corners_b, centers_b, radii_b = _extract_valid_triangles(verts_b, tris_b)
  if not corners_a or not corners_b:
    return MeshBound(proven=False, lower_bound_mm=0.0)

  combined_slack = max(0.0, float(slack_a_mm)) + max(0.0, float(slack_b_mm))
  req_dist = float(threshold_mm) + combined_slack

  # Stage 0: whole-mesh AABB lower bound (O(Ta + Tb)).
  aabb_a = _mesh_aabb(centers_a, radii_a)
  aabb_b = _mesh_aabb(centers_b, radii_b)
  aabb_sep = _aabb_gap(aabb_a, aabb_b)
  if aabb_sep > req_dist:
    return MeshBound(
        proven=True,
        lower_bound_mm=aabb_sep - combined_slack,
        candidate_pair_count=0,
        exact_pair_count=0,
    )

  # Stage 0b: closed-solid containment guard when AABBs overlap so a smaller
  # solid completely inside a larger closed solid cannot return `proven=True`.
  if aabb_sep <= 0.0:
    if _point_in_closed_mesh(corners_a[0][0], corners_b) or (
        _point_in_closed_mesh(corners_b[0][0], corners_a)
    ):
      return MeshBound(
          proven=False,
          lower_bound_mm=0.0,
          candidate_pair_count=0,
          exact_pair_count=0,
      )

  # Stage 1: spatial-grid broad phase on mesh B triangle spheres.
  max_r_b = max(radii_b)
  cell_size = max(1.0, req_dist + max_r_b + max(radii_a))
  inv_cell = 1.0 / cell_size
  grid_b: dict[tuple[int, int, int], list[int]] = {}
  for jb, (cb, rb) in enumerate(zip(centers_b, radii_b)):
    ix0 = math.floor((cb[0] - rb) * inv_cell)
    ix1 = math.floor((cb[0] + rb) * inv_cell)
    iy0 = math.floor((cb[1] - rb) * inv_cell)
    iy1 = math.floor((cb[1] + rb) * inv_cell)
    iz0 = math.floor((cb[2] - rb) * inv_cell)
    iz1 = math.floor((cb[2] + rb) * inv_cell)
    for ix in range(ix0, ix1 + 1):
      for iy in range(iy0, iy1 + 1):
        for iz in range(iz0, iz1 + 1):
          grid_b.setdefault((ix, iy, iz), []).append(jb)

  min_certified = math.inf
  cand_count = 0
  exact_count = 0
  any_pruned_by_grid = False
  total_b = len(corners_b)

  for ia, (ca, ra) in enumerate(zip(centers_a, radii_a)):
    reach_a = ra + req_dist
    ix0 = math.floor((ca[0] - reach_a) * inv_cell)
    ix1 = math.floor((ca[0] + reach_a) * inv_cell)
    iy0 = math.floor((ca[1] - reach_a) * inv_cell)
    iy1 = math.floor((ca[1] + reach_a) * inv_cell)
    iz0 = math.floor((ca[2] - reach_a) * inv_cell)
    iz1 = math.floor((ca[2] + reach_a) * inv_cell)

    seen_b: set[int] = set()
    for ix in range(ix0, ix1 + 1):
      for iy in range(iy0, iy1 + 1):
        for iz in range(iz0, iz1 + 1):
          bucket = grid_b.get((ix, iy, iz))
          if not bucket:
            continue
          for jb in bucket:
            if jb in seen_b:
              continue
            seen_b.add(jb)
            sphere_gap = _dist(ca, centers_b[jb]) - ra - radii_b[jb]
            if sphere_gap > req_dist:
              min_certified = min(min_certified, sphere_gap - combined_slack)
              continue
            cand_count += 1
            if cand_count > max_candidate_pairs:
              return MeshBound(
                  proven=False,
                  lower_bound_mm=0.0,
                  candidate_pair_count=cand_count,
                  exact_pair_count=exact_count,
                  truncated=True,
              )
            axis_lb = triangle_pair_axis_bound(corners_a[ia], corners_b[jb])
            if axis_lb > req_dist:
              min_certified = min(min_certified, axis_lb - combined_slack)
              continue
            exact_count += 1
            exact_d = triangle_pair_distance(corners_a[ia], corners_b[jb])
            adj_d = exact_d - combined_slack
            if adj_d <= threshold_mm:
              return MeshBound(
                  proven=False,
                  lower_bound_mm=max(0.0, adj_d),
                  candidate_pair_count=cand_count,
                  exact_pair_count=exact_count,
              )
            min_certified = min(min_certified, adj_d)
    if len(seen_b) < total_b:
      any_pruned_by_grid = True

  strict_thr = math.nextafter(float(threshold_mm), math.inf)
  if any_pruned_by_grid or math.isinf(min_certified):
    min_certified = min(min_certified, strict_thr)
  return MeshBound(
      proven=True,
      lower_bound_mm=max(strict_thr, min_certified),
      candidate_pair_count=cand_count,
      exact_pair_count=exact_count,
  )
