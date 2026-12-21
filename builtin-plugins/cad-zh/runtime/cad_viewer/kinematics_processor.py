"""Sidecar kinematics pre-processor: rigid-cluster condensation, DOF & explode.

Prepares raw CAD assembly mates (SOLIDWORKS, Siemens NX, PTC Creo, Onshape,
Inventor, Fusion, FreeCAD) for 60 FPS browser solving by:
  1. Collapsing fixed/rigid fastener clusters via Union-Find into super-bodies.
  2. Detecting redundant/over-constrained mates and badging each mate as
     `SOLVED_LIVE`, `BAKED_TRAJECTORY`, or `LOCKED_UNSUPPORTED`.
  3. Computing smart hierarchical/fastener-first auto-explode vectors & trails.
  4. Compiling reduced kinematic graphs to MuJoCo MJCF XML when needed.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import dataclasses
import math
import types
from typing import Any, TypedDict
from xml.etree import ElementTree

LIVE_SOLVABLE_MATE_TYPES: frozenset[str] = frozenset({
    "fixed",
    "revolute",
    "prismatic",
    "cylindrical",
    "planar",
    "ball",
    "gear",
    "rack_pinion",
    "screw",
    "distance",
    "angle",
    "parallel",
    "perpendicular",
    "concentric",
    "coincident",
    "crank_slider",
})

BAKED_ONLY_MATE_TYPES: frozenset[str] = frozenset({
    "cam_spline",
    "belt_chain",
    "path_complex",
})

_DOF_REMOVED_BY_TYPE: Mapping[str, int] = types.MappingProxyType({
    "fixed": 6,
    "revolute": 5,
    "prismatic": 5,
    "cylindrical": 4,
    "planar": 3,
    "ball": 3,
    "concentric": 4,
    "coincident": 3,
    "distance": 1,
    "angle": 1,
    "parallel": 2,
    "perpendicular": 1,
    "gear": 1,
    "rack_pinion": 1,
    "screw": 5,
    "crank_slider": 5,
})


class RigidClusterDiagnostics(TypedDict):
  """Summary diagnostics emitted by `condense_rigid_clusters`."""

  original_part_count: int
  condensed_cluster_count: int
  moving_cluster_count: int
  solved_live_mates: int
  redundant_mates_pruned: int
  baked_trajectory_mates: int
  locked_unsupported_mates: int
  estimated_remaining_dof: int


class RigidClusterResult(TypedDict):
  """Structured return type for `condense_rigid_clusters`."""

  clusters: dict[str, list[str]]
  node_to_cluster: dict[str, str]
  grounded_clusters: list[str]
  mates: list[dict[str, Any]]
  diagnostics: RigidClusterDiagnostics


@dataclasses.dataclass(frozen=True)
class MateSpec:
  """Canonical cross-CAD assembly mate/joint descriptor.

  Attributes:
    mate_id: Unique mate identifier.
    name: Engineer-facing mate name (e.g. 'Concentric_CrankShaft').
    mate_type: Normalized type ('fixed', 'revolute', 'prismatic', 'gear', etc.).
    body_a: Node ID of parent/reference part.
    body_b: Node ID of constrained/child part.
    anchor_mm: Joint origin in recentered world mm.
    axis: Unit joint axis `(ax, ay, az)`.
    min_limit: Minimum joint limit (radians or mm), or None if unlimited.
    max_limit: Maximum joint limit (radians or mm), or None if unlimited.
    ratio: Gear ratio or screw pitch (mm/rad) when applicable.
    coupled_mate_id: Target mate ID for gear/rack/coupler mates.
    suppressed: Whether the mate is currently suppressed.
    source_type: Original native CAD mate type string.
    crank_length_mm: Crank radius for closed-loop crank-slider linkages.
    rod_length_mm: Connecting rod length for crank-slider linkages.
  """

  mate_id: str
  name: str
  mate_type: str
  body_a: str
  body_b: str
  anchor_mm: tuple[float, float, float] = (0.0, 0.0, 0.0)
  axis: tuple[float, float, float] = (0.0, 0.0, 1.0)
  min_limit: float | None = None
  max_limit: float | None = None
  ratio: float = 1.0
  coupled_mate_id: str = ""
  suppressed: bool = False
  source_type: str = ""
  crank_length_mm: float = 0.0
  rod_length_mm: float = 0.0

  def to_dict(self) -> dict[str, Any]:
    """Serializes this dataclass to a JSON-ready dictionary."""
    return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class ExplodeVector:
  """Per-part disassembly vector and sequence stage.

  Attributes:
    node_id: Target scene node ID.
    vector_mm: Full-explode translation `(dx, dy, dz)` in mm.
    stage: Assembly/disassembly step order (0 = outermost fasteners first).
    trail_start_mm: Assembled part center in mm (for dashed explode trail).
  """

  node_id: str
  vector_mm: tuple[float, float, float]
  stage: int
  trail_start_mm: tuple[float, float, float]

  def to_dict(self) -> dict[str, Any]:
    """Serializes this dataclass to a JSON-ready dictionary."""
    return dataclasses.asdict(self)


def condense_rigid_clusters(
    node_ids: Sequence[str],
    grounded_ids: Sequence[str],
    mates: Sequence[MateSpec],
) -> RigidClusterResult:
  """Collapses fixed/rigidly-mated bodies into rigid super-bodies.

  Uses Union-Find over active `fixed` mates so assemblies with hundreds of
  bolted fasteners collapse into compact moving clusters before browser solving.

  Args:
    node_ids: All scene part node IDs.
    grounded_ids: Node IDs fixed to world ground.
    mates: Raw assembly mate descriptors.

  Returns:
    Dictionary with `clusters` (`cluster_id -> [node_ids]`), `node_to_cluster`,
    `grounded_clusters`, `mates`, and `diagnostics`.
  """
  parent: dict[str, str] = {nid: nid for nid in node_ids}
  grounded_set = set(grounded_ids)

  def _find(item: str) -> str:
    while parent[item] != item:
      parent[item] = parent[parent[item]]
      item = parent[item]
    return item

  def _union(a: str, b: str) -> None:
    ra, rb = _find(a), _find(b)
    if ra == rb:
      return
    # Prefer keeping grounded node as canonical root.
    if rb in grounded_set and ra not in grounded_set:
      parent[ra] = rb
    else:
      parent[rb] = ra

  for mate in mates:
    if mate.suppressed:
      continue
    if mate.mate_type.lower() == "fixed":
      if mate.body_a in parent and mate.body_b in parent:
        _union(mate.body_a, mate.body_b)

  clusters_map: dict[str, list[str]] = {}
  node_to_cluster: dict[str, str] = {}
  for nid in node_ids:
    root = _find(nid)
    cid = f"cluster_{root}"
    clusters_map.setdefault(cid, []).append(nid)
    node_to_cluster[nid] = cid

  grounded_clusters = sorted(
      {node_to_cluster[gid] for gid in grounded_set if gid in node_to_cluster}
  )

  # Deduplicate & classify non-fixed mates between clusters.
  seen_pair_types: set[tuple[str, str, str]] = set()
  classified_mates: list[dict[str, Any]] = []
  redundant_count = 0
  solved_live_count = 0
  baked_count = 0
  locked_count = 0
  total_constraints_removed = 0

  for mate in mates:
    mtype = mate.mate_type.lower()
    ca = node_to_cluster.get(mate.body_a, "")
    cb = node_to_cluster.get(mate.body_b, "")
    status = "SOLVED_LIVE"
    reason = ""

    if mate.suppressed:
      status = "SUPPRESSED"
      reason = "Suppressed by user"
    elif mtype == "fixed":
      status = "CONDENSED_RIGID"
      reason = f"Merged into rigid cluster {ca}"
    elif ca and ca == cb:
      status = "REDUNDANT_INTERNAL"
      reason = "Both bodies belong to the same rigid cluster"
      redundant_count += 1
    else:
      pair_key = (min(ca, cb), max(ca, cb), mtype)
      if pair_key in seen_pair_types and mtype not in ("gear", "rack_pinion"):
        status = "REDUNDANT_PRUNED"
        reason = "Duplicate mate between identical rigid clusters"
        redundant_count += 1
      elif mtype in LIVE_SOLVABLE_MATE_TYPES:
        seen_pair_types.add(pair_key)
        status = "SOLVED_LIVE"
        solved_live_count += 1
        total_constraints_removed += _DOF_REMOVED_BY_TYPE.get(mtype, 1)
      elif mtype in BAKED_ONLY_MATE_TYPES:
        status = "BAKED_TRAJECTORY"
        reason = f"Proprietary mate '{mtype}' uses sampled keyframes"
        baked_count += 1
      else:
        status = "LOCKED_UNSUPPORTED"
        reason = f"Unsupported mate type '{mtype}'; use native fallback"
        locked_count += 1

    entry = mate.to_dict()
    entry["cluster_a"] = ca
    entry["cluster_b"] = cb
    entry["solver_status"] = status
    entry["solver_note"] = reason
    classified_mates.append(entry)

  moving_cluster_count = max(0, len(clusters_map) - len(grounded_clusters))
  estimated_dof = max(0, 6 * moving_cluster_count - total_constraints_removed)

  return {
      "clusters": clusters_map,
      "node_to_cluster": node_to_cluster,
      "grounded_clusters": grounded_clusters,
      "mates": classified_mates,
      "diagnostics": {
          "original_part_count": len(node_ids),
          "condensed_cluster_count": len(clusters_map),
          "moving_cluster_count": moving_cluster_count,
          "solved_live_mates": solved_live_count,
          "redundant_mates_pruned": redundant_count,
          "baked_trajectory_mates": baked_count,
          "locked_unsupported_mates": locked_count,
          "estimated_remaining_dof": estimated_dof,
      },
  }


def compute_auto_explode_steps(
    nodes: Sequence[Mapping[str, Any]],
    *,
    spread_factor: float = 1.65,
) -> list[dict[str, Any]]:
  """Computes hierarchical radial/axial fastener-first explode vectors.

  Args:
    nodes: SceneNode dictionaries containing `node_id`, `bbox_min_mm`,
      `bbox_max_mm`, `is_fastener`, and `chunk_hash`.
    spread_factor: Multiplier controlling radial separation distance.

  Returns:
    List of serialized `ExplodeVector` dictionaries.
  """
  geom_nodes = [n for n in nodes if n.get("chunk_hash")]
  if not geom_nodes:
    return []

  centers: dict[str, tuple[float, float, float]] = {}
  sizes: dict[str, float] = {}
  for node in geom_nodes:
    nid = str(node["node_id"])
    bmin = node.get("bbox_min_mm") or (0.0, 0.0, 0.0)
    bmax = node.get("bbox_max_mm") or (0.0, 0.0, 0.0)
    cx = 0.5 * (float(bmin[0]) + float(bmax[0]))
    cy = 0.5 * (float(bmin[1]) + float(bmax[1]))
    cz = 0.5 * (float(bmin[2]) + float(bmax[2]))
    centers[nid] = (cx, cy, cz)
    dx = float(bmax[0]) - float(bmin[0])
    dy = float(bmax[1]) - float(bmin[1])
    dz = float(bmax[2]) - float(bmin[2])
    sizes[nid] = math.sqrt(dx * dx + dy * dy + dz * dz)

  asm_cx = sum(c[0] for c in centers.values()) / len(centers)
  asm_cy = sum(c[1] for c in centers.values()) / len(centers)
  asm_cz = sum(c[2] for c in centers.values()) / len(centers)
  max_dim = max(sizes.values()) if sizes else 50.0

  results: list[dict[str, Any]] = []
  for idx, node in enumerate(geom_nodes):
    nid = str(node["node_id"])
    cx, cy, cz = centers[nid]
    vx, vy, vz = cx - asm_cx, cy - asm_cy, cz - asm_cz
    dist = math.sqrt(vx * vx + vy * vy + vz * vz)
    is_fastener = bool(node.get("is_fastener", False))

    if dist < 1e-3:
      # Center-aligned core parts explode slightly along +Z/-Z by index.
      dir_x, dir_y, dir_z = 0.0, 0.0, (1.0 if idx % 2 == 0 else -1.0)
      mag = 0.35 * max_dim * spread_factor
    else:
      dir_x, dir_y, dir_z = vx / dist, vy / dist, vz / dist
      mag = max(dist * spread_factor, 0.45 * max_dim)

    if is_fastener:
      mag *= 1.35
      stage = 0
    elif sizes[nid] >= 0.75 * max_dim:
      # Main housing/frame stays anchored near center.
      mag *= 0.2
      stage = 2
    else:
      stage = 1

    results.append(
        ExplodeVector(
            node_id=nid,
            vector_mm=(
                round(dir_x * mag, 3),
                round(dir_y * mag, 3),
                round(dir_z * mag, 3),
            ),
            stage=stage,
            trail_start_mm=(round(cx, 3), round(cy, 3), round(cz, 3)),
        ).to_dict()
    )
  return results


def compile_kinematics_to_mjcf(
    model_name: str,
    condensed: Mapping[str, Any],
) -> str:
  """Compiles a condensed kinematic graph into a valid MuJoCo MJCF XML string."""
  mujoco_el = ElementTree.Element("mujoco", {"model": model_name})
  ElementTree.SubElement(
      mujoco_el, "option", {"gravity": "0 0 -9.81", "timestep": "0.002"}
  )
  worldbody = ElementTree.SubElement(mujoco_el, "worldbody")
  clusters = condensed.get("clusters") or {}
  grounded = set(condensed.get("grounded_clusters") or ())
  mates = condensed.get("mates") or ()

  mate_by_child: dict[str, Mapping[str, Any]] = {}
  for mate in mates:
    if mate.get("solver_status") == "SOLVED_LIVE":
      cb = str(mate.get("cluster_b") or "")
      if cb and cb not in mate_by_child:
        mate_by_child[cb] = mate

  for cluster_id in sorted(clusters.keys()):
    body_el = ElementTree.SubElement(
        worldbody, "body", {"name": cluster_id, "pos": "0 0 0"}
    )
    ElementTree.SubElement(
        body_el,
        "geom",
        {"type": "box", "size": "0.01 0.01 0.01", "rgba": "0.7 0.75 0.8 1"},
    )
    if cluster_id in grounded:
      continue
    mate = mate_by_child.get(cluster_id)
    if mate is not None:
      mtype = str(mate.get("mate_type") or "").lower()
      axis = mate.get("axis") or (0.0, 0.0, 1.0)
      anchor = mate.get("anchor_mm") or (0.0, 0.0, 0.0)
      j_type = "slide" if mtype == "prismatic" else "hinge"
      if mtype == "ball":
        j_type = "ball"
      attrs: dict[str, str] = {
          "name": str(mate.get("mate_id") or f"j_{cluster_id}"),
          "type": j_type,
          "pos": (
              f"{anchor[0]/1000.0:.6f} {anchor[1]/1000.0:.6f}"
              f" {anchor[2]/1000.0:.6f}"
          ),
          "axis": f"{axis[0]:.6f} {axis[1]:.6f} {axis[2]:.6f}",
      }
      if (
          mate.get("min_limit") is not None
          and mate.get("max_limit") is not None
      ):
        attrs["limited"] = "true"
        scale = 0.001 if j_type == "slide" else 1.0
        attrs["range"] = (
            f"{float(mate['min_limit'])*scale:.6f}"
            f" {float(mate['max_limit'])*scale:.6f}"
        )
      ElementTree.SubElement(body_el, "joint", attrs)
    else:
      ElementTree.SubElement(
          body_el, "freejoint", {"name": f"free_{cluster_id}"}
      )

  return ElementTree.tostring(mujoco_el, encoding="unicode")
