"""Multi-physics simulation skinner, plane slicer, CFD streamlines & SPICE parser.

Ingests real CalculiX `.frd`, VTK legacy `.vtk`, Ngspice/LTspice `.raw`, and
Touchstone `.sNp` files, skins 3D volume meshes to compact boundary surfaces for
browser rendering, slices interior volume meshes on demand, integrates 3D RK4
fluid streamlines, and packages compact 3D velocity grids for GPU particle
advection.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping, Sequence
import math
import pathlib
import re
import struct
from typing import Any
import zlib

try:
  from cad_viewer import gcv_schema  # pylint: disable=g-import-not-at-top
except ImportError:
  import gcv_schema  # pylint: disable=g-import-not-at-top  # type: ignore[no-redef]

_TET4_FACES: tuple[tuple[int, int, int], ...] = (
    (0, 2, 1),
    (0, 1, 3),
    (1, 2, 3),
    (2, 0, 3),
)

_HEX8_FACES: tuple[tuple[int, int, int, int], ...] = (
    (0, 3, 2, 1),
    (4, 5, 6, 7),
    (0, 1, 5, 4),
    (1, 2, 6, 5),
    (2, 3, 7, 6),
    (3, 0, 4, 7),
)

_FRD_FLOAT_RE = re.compile(r"[-+]?\d+\.\d+E[-+]\d+")


def _von_mises(
    sxx: float, syy: float, szz: float, sxy: float, syz: float, szx: float
) -> float:
  """Computes von Mises equivalent stress from 6 Cauchy tensor components."""
  term = (
      (sxx - syy) ** 2
      + (syy - szz) ** 2
      + (szz - sxx) ** 2
      + 6.0 * (sxy * sxy + syz * syz + szx * szx)
  )
  return math.sqrt(max(0.0, 0.5 * term))


def skin_volume_mesh(
    nodes_xyz: Sequence[tuple[float, float, float]],
    tets: Sequence[tuple[int, int, int, int]],
    hexes: Sequence[tuple[int, ...]] = (),
) -> tuple[list[int], list[int]]:
  """Extracts exterior boundary triangles from 3D tet/hex volume elements.

  Faces shared by two adjacent solid elements cancel out, leaving only the
  outer boundary skin (typically 10-50x smaller than the full volume mesh).

  Args:
    nodes_xyz: Ordered 3D nodal coordinates `(x, y, z)`.
    tets: 4-node tetrahedral element connectivity (0-based node indices).
    hexes: Optional 8-node hexahedral element connectivity (0-based).

  Returns:
    Tuple of `(tri_indices, surface_node_mask_ids)` where `tri_indices` is a
    flat list of 0-based vertex indices into `nodes_xyz`.
  """
  del nodes_xyz
  face_counts: dict[tuple[int, ...], tuple[int, tuple[int, ...]]] = {}

  for tet in tets:
    for f0, f1, f2 in _TET4_FACES:
      tri = (tet[f0], tet[f1], tet[f2])
      key = tuple(sorted(tri))
      if key in face_counts:
        face_counts[key] = (face_counts[key][0] + 1, tri)
      else:
        face_counts[key] = (1, tri)

  for hx in hexes:
    if len(hx) < 8:
      continue
    for q0, q1, q2, q3 in _HEX8_FACES:
      quad = (hx[q0], hx[q1], hx[q2], hx[q3])
      key = tuple(sorted(quad))
      if key in face_counts:
        face_counts[key] = (face_counts[key][0] + 1, quad)
      else:
        face_counts[key] = (1, quad)

  tri_indices: list[int] = []
  used_nodes: set[int] = set()
  for count, verts in face_counts.values():
    if count != 1:
      continue
    if len(verts) == 3:
      tri_indices.extend(verts)
      used_nodes.update(verts)
    elif len(verts) == 4:
      tri_indices.extend((verts[0], verts[1], verts[2]))
      tri_indices.extend((verts[0], verts[2], verts[3]))
      used_nodes.update(verts)

  return tri_indices, sorted(used_nodes)


def slice_tet_mesh_plane(
    nodes_xyz: Sequence[tuple[float, float, float]],
    tets: Sequence[tuple[int, int, int, int]],
    scalar_values: Sequence[float],
    plane_normal: tuple[float, float, float],
    plane_offset: float,
) -> dict[str, Any]:
  """Slices a 3D tetrahedral mesh by a plane using marching tetrahedra.

  Computes exact interior cut-plane triangles and interpolated field values on
  the sidecar so the browser never has to hold full interior volume elements.

  Args:
    nodes_xyz: 3D vertex coordinates in mm.
    tets: 4-node tetrahedral elements (0-based indices).
    scalar_values: Per-node scalar field values (e.g. von Mises stress).
    plane_normal: Plane normal `(nx, ny, nz)`.
    plane_offset: Plane distance `d` such that `dot(n, p) - d = 0`.

  Returns:
    Dictionary with `vertices`, `scalars`, `triangle_count`, and scalar bounds.
  """
  nlen = math.sqrt(
      plane_normal[0] ** 2 + plane_normal[1] ** 2 + plane_normal[2] ** 2
  )
  if nlen < 1e-12:
    return {"vertices": [], "scalars": [], "triangle_count": 0}
  nx = plane_normal[0] / nlen
  ny = plane_normal[1] / nlen
  nz = plane_normal[2] / nlen

  signed_d = [
      nx * p[0] + ny * p[1] + nz * p[2] - plane_offset for p in nodes_xyz
  ]
  out_verts: list[float] = []
  out_scalars: list[float] = []

  def _interp(i: int, j: int) -> tuple[tuple[float, float, float], float]:
    di, dj = signed_d[i], signed_d[j]
    denom = di - dj
    t = di / denom if abs(denom) > 1e-12 else 0.5
    pi, pj = nodes_xyz[i], nodes_xyz[j]
    pt = (
        pi[0] + t * (pj[0] - pi[0]),
        pi[1] + t * (pj[1] - pi[1]),
        pi[2] + t * (pj[2] - pi[2]),
    )
    val = scalar_values[i] + t * (scalar_values[j] - scalar_values[i])
    return pt, val

  for tet in tets:
    pos = [idx for idx in tet if signed_d[idx] >= 0.0]
    neg = [idx for idx in tet if signed_d[idx] < 0.0]
    if not pos or not neg:
      continue
    if len(pos) == 1:
      p0 = pos[0]
      pts = [_interp(p0, n_i) for n_i in neg]
      for pt, val in pts:
        out_verts.extend(pt)
        out_scalars.append(val)
    elif len(neg) == 1:
      n0 = neg[0]
      pts = [_interp(n0, p_i) for p_i in pos]
      for pt, val in pts:
        out_verts.extend(pt)
        out_scalars.append(val)
    elif len(pos) == 2 and len(neg) == 2:
      q0 = _interp(pos[0], neg[0])
      q1 = _interp(pos[0], neg[1])
      q2 = _interp(pos[1], neg[1])
      q3 = _interp(pos[1], neg[0])
      for tri_pt in (q0, q1, q2, q0, q2, q3):
        out_verts.extend(tri_pt[0])
        out_scalars.append(tri_pt[1])

  return {
      "vertices": out_verts,
      "scalars": out_scalars,
      "triangle_count": len(out_scalars) // 3,
      "min_scalar": min(out_scalars) if out_scalars else 0.0,
      "max_scalar": max(out_scalars) if out_scalars else 0.0,
  }


def parse_calculix_frd(
    frd_path: str | pathlib.Path,
    *,
    yield_strength_mpa: float = 276.0,
) -> dict[str, Any]:
  """Parses a real CalculiX `.frd` result file into a skinned `.gcv` sim bundle.

  Supports C3D4, C3D10 (corner-subdivided), C3D8, and C3D20 solid elements,
  multiple load/eigenmode steps, DISP vectors, STRESS tensors (von Mises +
  safety factor), TOSTRAIN, and NDTEMP fields.

  Args:
    frd_path: Filesystem path to the CalculiX `.frd` output file.
    yield_strength_mpa: Material yield strength in MPa for safety-factor field.

  Returns:
    JSON-serializable `sim_bundle` dictionary ready for GemCAD Viewport.
  """
  lines = (
      pathlib.Path(frd_path)
      .read_text(encoding="utf-8", errors="replace")
      .splitlines()
  )
  node_id_to_idx: dict[int, int] = {}
  nodes_xyz: list[tuple[float, float, float]] = []
  tets: list[tuple[int, int, int, int]] = []
  hexes: list[tuple[int, ...]] = []

  steps: list[dict[str, Any]] = []
  current_step: dict[str, Any] | None = None
  idx = 0
  total_lines = len(lines)

  while idx < total_lines:
    line = lines[idx]
    if line.startswith("    2C"):
      idx += 1
      while idx < total_lines and not lines[idx].startswith(" -3"):
        row = lines[idx]
        if row.startswith(" -1"):
          nid = int(row[3:13].strip())
          coords = _FRD_FLOAT_RE.findall(row[13:])
          if len(coords) >= 3:
            node_id_to_idx[nid] = len(nodes_xyz)
            nodes_xyz.append(
                (float(coords[0]), float(coords[1]), float(coords[2]))
            )
        idx += 1
    elif line.startswith("    3C"):
      idx += 1
      while idx < total_lines and not lines[idx].startswith(" -3"):
        row = lines[idx]
        if row.startswith(" -1"):
          parts = row[3:].split()
          elem_type = int(parts[1]) if len(parts) > 1 else 0
          idx += 1
          elem_nodes: list[int] = []
          while idx < total_lines and lines[idx].startswith(" -2"):
            elem_nodes.extend(int(tok) for tok in lines[idx][3:].split())
            idx += 1
          mapped = [
              node_id_to_idx[n] for n in elem_nodes if n in node_id_to_idx
          ]
          # CalculiX FRD element codes: 3=C3D4, 6=C3D10, 1=C3D8, 4=C3D20
          if elem_type in (3, 6) and len(mapped) >= 4:
            tets.append((mapped[0], mapped[1], mapped[2], mapped[3]))
          elif elem_type in (1, 4) and len(mapped) >= 8:
            hexes.append(tuple(mapped[:8]))
          continue
        idx += 1
    elif line.startswith("  100C"):
      step_value = 0.0
      val_matches = _FRD_FLOAT_RE.findall(line)
      if val_matches:
        step_value = float(val_matches[0])
      idx += 1
      block_name = ""
      if idx < total_lines and lines[idx].startswith(" -4"):
        block_parts = lines[idx].split()
        block_name = block_parts[1] if len(block_parts) > 1 else ""
      while idx < total_lines and lines[idx].startswith(" -5"):
        idx += 1

      # Start or reuse step matching `step_value`.
      if (
          current_step is None
          or abs(current_step["step_value"] - step_value) > 1e-9
      ):
        current_step = {
            "step_index": len(steps),
            "step_value": step_value,
            "label": f"Step {len(steps) + 1} ({step_value:.4g})",
            "disp": [[0.0, 0.0, 0.0] for _ in nodes_xyz],
            "von_mises_mpa": [0.0 for _ in nodes_xyz],
            "strain_eq": [0.0 for _ in nodes_xyz],
            "temperature_c": [0.0 for _ in nodes_xyz],
            "has_stress": False,
            "has_strain": False,
            "has_temp": False,
        }
        steps.append(current_step)

      while idx < total_lines and not lines[idx].startswith(" -3"):
        row = lines[idx]
        if row.startswith(" -1"):
          nid = int(row[3:13].strip())
          vals = [float(v) for v in _FRD_FLOAT_RE.findall(row[13:])]
          n_idx = node_id_to_idx.get(nid)
          if n_idx is not None:
            if block_name.startswith("DISP") and len(vals) >= 3:
              current_step["disp"][n_idx] = [vals[0], vals[1], vals[2]]
            elif block_name.startswith("STRESS") and len(vals) >= 6:
              vm = _von_mises(
                  vals[0], vals[1], vals[2], vals[3], vals[4], vals[5]
              )
              current_step["von_mises_mpa"][n_idx] = vm
              current_step["has_stress"] = True
            elif "STRAIN" in block_name and len(vals) >= 6:
              eq_str = _von_mises(
                  vals[0], vals[1], vals[2], vals[3], vals[4], vals[5]
              )
              current_step["strain_eq"][n_idx] = eq_str
              current_step["has_strain"] = True
            elif block_name.startswith("NDTEMP") and vals:
              current_step["temperature_c"][n_idx] = vals[0]
              current_step["has_temp"] = True
        idx += 1
    idx += 1

  tri_indices, surface_nodes = skin_volume_mesh(nodes_xyz, tets, hexes)
  # Remap surface-only vertices for compact browser payload.
  old_to_new = {old: new for new, old in enumerate(surface_nodes)}
  skin_verts: list[float] = []
  for old in surface_nodes:
    skin_verts.extend(nodes_xyz[old])
  skin_indices = [old_to_new[i] for i in tri_indices]

  step_payloads: list[dict[str, Any]] = []
  for st in steps:
    disp_flat: list[float] = []
    disp_mag: list[float] = []
    vm_skin: list[float] = []
    sf_skin: list[float] = []
    strain_skin: list[float] = []
    temp_skin: list[float] = []
    for old in surface_nodes:
      dx, dy, dz = st["disp"][old]
      disp_flat.extend((dx, dy, dz))
      disp_mag.append(math.sqrt(dx * dx + dy * dy + dz * dz))
      vm = st["von_mises_mpa"][old]
      vm_skin.append(vm)
      sf_skin.append(min(15.0, yield_strength_mpa / max(vm, 1e-3)))
      strain_skin.append(st["strain_eq"][old])
      temp_skin.append(st["temperature_c"][old])

    fields: dict[str, Any] = {}
    max_disp_mag = max(disp_mag) if disp_mag else 0.0
    if max_disp_mag > 1e-9 or not st["has_temp"]:
      fields["displacement_mm"] = {
          "label": "Total Displacement",
          "unit": "mm",
          "values": disp_mag,
          "min": min(disp_mag) if disp_mag else 0.0,
          "max": max_disp_mag,
          "colormap": "viridis",
      }
    if st["has_stress"]:
      fields["von_mises_mpa"] = {
          "label": "Von Mises Stress",
          "unit": "MPa",
          "values": vm_skin,
          "min": min(vm_skin) if vm_skin else 0.0,
          "max": max(vm_skin) if vm_skin else 0.0,
          "colormap": "turbo",
      }
      fields["safety_factor"] = {
          "label": f"Safety Factor (Sy={yield_strength_mpa:.0f} MPa)",
          "unit": "x",
          "values": sf_skin,
          "min": min(sf_skin) if sf_skin else 0.0,
          "max": max(sf_skin) if sf_skin else 15.0,
          "colormap": "safety_factor",
      }
    if st["has_strain"]:
      fields["equivalent_strain"] = {
          "label": "Equivalent Strain",
          "unit": "mm/mm",
          "values": strain_skin,
          "min": min(strain_skin) if strain_skin else 0.0,
          "max": max(strain_skin) if strain_skin else 0.0,
          "colormap": "turbo",
      }
    if st["has_temp"]:
      fields["temperature_c"] = {
          "label": "Temperature",
          "unit": "°C",
          "values": temp_skin,
          "min": min(temp_skin) if temp_skin else 0.0,
          "max": max(temp_skin) if temp_skin else 0.0,
          "colormap": "thermal",
      }

    step_payloads.append({
        "step_index": st["step_index"],
        "step_value": st["step_value"],
        "label": st["label"],
        "displacement_vec3": disp_flat,
        "fields": fields,
    })

  first_fields = step_payloads[0]["fields"] if step_payloads else {}
  default_field = (
      "von_mises_mpa"
      if "von_mises_mpa" in first_fields
      else "temperature_c"
      if "temperature_c" in first_fields
      else "displacement_mm"
      if "displacement_mm" in first_fields
      else next(iter(first_fields), "displacement_mm")
  )
  return {
      "sim_type": (
          "fea_thermal"
          if (
              "temperature_c" in first_fields
              and "von_mises_mpa" not in first_fields
          )
          else "fea_structural"
      ),
      "solver": "CalculiX ccx",
      "source_file": str(frd_path),
      "node_count_volume": len(nodes_xyz),
      "element_count_volume": len(tets) + len(hexes),
      "skin_vertex_count": len(surface_nodes),
      "skin_triangle_count": len(skin_indices) // 3,
      "skin_vertices": skin_verts,
      "skin_indices": skin_indices,
      "steps": step_payloads,
      "default_field": default_field,
      "boundary_conditions": [],
      # Retain compact volume index for on-demand sidecar interior slicing.
      "_volume_slice_cache": {
          "has_tets": bool(tets),
          "frd_path": str(frd_path),
      },
  }


def _normalize_direction(
    vec: tuple[float, float, float],
) -> tuple[float, float, float]:
  """Returns unit-length direction vector, or `(0, 0, 0)` if near-zero."""
  mag = math.sqrt(vec[0] * vec[0] + vec[1] * vec[1] + vec[2] * vec[2])
  if mag < 1e-9:
    return 0.0, 0.0, 0.0
  return vec[0] / mag, vec[1] / mag, vec[2] / mag


def _touchstone_pair_to_db(fmt: str, val_a: float, val_b: float) -> float:
  """Converts a Touchstone S-parameter value pair to decibels."""
  if fmt == "DB":
    return val_a
  if fmt == "MA":
    return 20.0 * math.log10(max(1e-12, val_a))
  return 20.0 * math.log10(max(1e-12, math.hypot(val_a, val_b)))


def compute_streamlines_rk4(
    grid_dims: tuple[int, int, int],
    bbox_min: tuple[float, float, float],
    bbox_max: tuple[float, float, float],
    velocity_xyz: Sequence[float],
    seeds: Sequence[tuple[float, float, float]],
    *,
    step_size: float = 1.5,
    max_steps: int = 80,
) -> list[dict[str, Any]]:
  """Integrates 3D CFD streamlines via 4th-order Runge-Kutta on a regular grid.

  Args:
    grid_dims: Regular grid resolution `(nx, ny, nz)`.
    bbox_min: World minimum corner `(xmin, ymin, zmin)` in mm.
    bbox_max: World maximum corner `(xmax, ymax, zmax)` in mm.
    velocity_xyz: Flattened `(vx, vy, vz)` array of length `3 * nx * ny * nz`.
    seeds: Initial 3D seed points `(x, y, z)` in mm.
    step_size: Arc-length integration step in mm.
    max_steps: Maximum steps per streamline.

  Returns:
    List of `{points: [x,y,z,...], speeds: [v,...]}` streamline dicts.
  """
  nx, ny, nz = grid_dims
  dx = max(1e-6, bbox_max[0] - bbox_min[0])
  dy = max(1e-6, bbox_max[1] - bbox_min[1])
  dz = max(1e-6, bbox_max[2] - bbox_min[2])

  def _sample(
      x: float, y: float, z: float
  ) -> tuple[float, float, float] | None:
    fx = (x - bbox_min[0]) / dx * (nx - 1)
    fy = (y - bbox_min[1]) / dy * (ny - 1)
    fz = (z - bbox_min[2]) / dz * (nz - 1)
    if fx < 0 or fy < 0 or fz < 0 or fx > nx - 1 or fy > ny - 1 or fz > nz - 1:
      return None
    ix = min(nx - 2, max(0, int(fx)))
    iy = min(ny - 2, max(0, int(fy)))
    iz = min(nz - 2, max(0, int(fz)))
    tx, ty, tz = fx - ix, fy - iy, fz - iz
    out = [0.0, 0.0, 0.0]
    for ox in (0, 1):
      wx = tx if ox else (1.0 - tx)
      for oy in (0, 1):
        wy = ty if oy else (1.0 - ty)
        for oz in (0, 1):
          wz = tz if oz else (1.0 - tz)
          w = wx * wy * wz
          base = (((iz + oz) * ny + (iy + oy)) * nx + (ix + ox)) * 3
          out[0] += w * velocity_xyz[base]
          out[1] += w * velocity_xyz[base + 1]
          out[2] += w * velocity_xyz[base + 2]
    return out[0], out[1], out[2]

  streamlines: list[dict[str, Any]] = []
  for sx, sy, sz in seeds:
    pts: list[float] = [round(sx, 3), round(sy, 3), round(sz, 3)]
    speeds: list[float] = []
    px, py, pz = sx, sy, sz
    v0 = _sample(px, py, pz)
    if v0 is None:
      continue
    speeds.append(round(math.sqrt(v0[0] ** 2 + v0[1] ** 2 + v0[2] ** 2), 4))
    for _ in range(max_steps):
      v1 = _sample(px, py, pz)
      if v1 is None:
        break
      k1 = _normalize_direction(v1)
      if k1 == (0.0, 0.0, 0.0):
        break
      v2 = _sample(
          px + 0.5 * step_size * k1[0],
          py + 0.5 * step_size * k1[1],
          pz + 0.5 * step_size * k1[2],
      )
      if v2 is None:
        break
      k2 = _normalize_direction(v2)
      v3 = _sample(
          px + 0.5 * step_size * k2[0],
          py + 0.5 * step_size * k2[1],
          pz + 0.5 * step_size * k2[2],
      )
      if v3 is None:
        break
      k3 = _normalize_direction(v3)
      v4 = _sample(
          px + step_size * k3[0],
          py + step_size * k3[1],
          pz + step_size * k3[2],
      )
      if v4 is None:
        break
      k4 = _normalize_direction(v4)
      px += (step_size / 6.0) * (k1[0] + 2 * k2[0] + 2 * k3[0] + k4[0])
      py += (step_size / 6.0) * (k1[1] + 2 * k2[1] + 2 * k3[1] + k4[1])
      pz += (step_size / 6.0) * (k1[2] + 2 * k2[2] + 2 * k3[2] + k4[2])
      vn = _sample(px, py, pz)
      if vn is None:
        break
      pts.extend((round(px, 3), round(py, 3), round(pz, 3)))
      speeds.append(round(math.sqrt(vn[0] ** 2 + vn[1] ** 2 + vn[2] ** 2), 4))
    if len(speeds) >= 2:
      streamlines.append({"points": pts, "speeds": speeds})
  return streamlines


def parse_spice_raw(raw_path: str | pathlib.Path) -> dict[str, Any]:
  """Parses a real Ngspice or LTspice `.raw` file (ASCII or binary).

  Args:
    raw_path: Path to the `.raw` SPICE waveform output file.

  Returns:
    Dictionary with `title`, `plot_name`, `is_complex`, `x_name`, `x_values`,
    and `traces` (`[{name, unit, values, phase_deg}]`).
  """
  raw_bytes = pathlib.Path(raw_path).read_bytes()
  is_binary = False
  split_idx = -1
  marker = b""
  for cand_bin in (b"Binary:\r\n", b"Binary:\n"):
    idx_bin = raw_bytes.find(cand_bin)
    if idx_bin >= 0:
      is_binary = True
      split_idx = idx_bin
      marker = cand_bin
      break
  if not is_binary:
    for cand_asc in (b"Values:\r\n", b"Values:\n"):
      idx_asc = raw_bytes.find(cand_asc)
      if idx_asc >= 0:
        split_idx = idx_asc
        marker = cand_asc
        break
  if split_idx < 0:
    raise ValueError(f"Unrecognized SPICE .raw header in {raw_path}")

  header_text = raw_bytes[:split_idx].decode("utf-8", errors="replace")
  body_bytes = raw_bytes[split_idx + len(marker) :]

  title = ""
  plot_name = ""
  flags_str = ""
  num_vars = 0
  num_points = 0
  variables: list[tuple[str, str]] = []
  in_vars = False

  for line in header_text.splitlines():
    low = line.lower().strip()
    if low.startswith("title:"):
      title = line.split(":", 1)[1].strip()
    elif low.startswith("plotname:"):
      plot_name = line.split(":", 1)[1].strip()
    elif low.startswith("flags:"):
      flags_str = line.split(":", 1)[1].strip().lower()
    elif low.startswith("no. variables:"):
      num_vars = int(line.split(":", 1)[1].strip())
    elif low.startswith("no. points:"):
      num_points = int(line.split(":", 1)[1].strip())
    elif low.startswith("variables:"):
      in_vars = True
    elif in_vars and line.strip():
      cols = line.strip().split()
      if len(cols) >= 3:
        variables.append((cols[1], cols[2]))

  is_complex = "complex" in flags_str
  cols_real: list[list[float]] = [[] for _ in range(num_vars)]
  cols_imag: list[list[float]] = [[] for _ in range(num_vars)]

  if is_binary:
    floats_per_var = 2 if is_complex else 1
    stride = num_vars * floats_per_var * 8
    for pt in range(num_points):
      base = pt * stride
      if base + stride > len(body_bytes):
        break
      unpacked = struct.unpack_from(
          f"<{num_vars * floats_per_var}d", body_bytes, base
      )
      for v_idx in range(num_vars):
        if is_complex:
          cols_real[v_idx].append(unpacked[v_idx * 2])
          cols_imag[v_idx].append(unpacked[v_idx * 2 + 1])
        else:
          cols_real[v_idx].append(unpacked[v_idx])
  else:
    tokens = body_bytes.decode("utf-8", errors="replace").split()
    pos = 0
    for _ in range(num_points):
      if pos >= len(tokens):
        break
      pos += 1  # Skip point index token.
      for v_idx in range(num_vars):
        if pos >= len(tokens):
          break
        tok = tokens[pos]
        pos += 1
        if "," in tok:
          re_s, im_s = tok.split(",", 1)
          cols_real[v_idx].append(float(re_s))
          cols_imag[v_idx].append(float(im_s))
        else:
          cols_real[v_idx].append(float(tok))
          if is_complex:
            cols_imag[v_idx].append(0.0)

  x_name = variables[0][0] if variables else "time"
  x_unit = variables[0][1] if variables else "s"
  x_values = cols_real[0] if cols_real else []

  traces: list[dict[str, Any]] = []
  for v_idx in range(1, len(variables)):
    v_name, v_unit = variables[v_idx]
    if is_complex:
      mags_db = [
          20.0 * math.log10(max(1e-12, math.hypot(r, im)))
          for r, im in zip(cols_real[v_idx], cols_imag[v_idx], strict=True)
      ]
      phases_deg = [
          math.degrees(math.atan2(im, r))
          for r, im in zip(cols_real[v_idx], cols_imag[v_idx], strict=True)
      ]
      traces.append({
          "name": v_name,
          "unit": "dB",
          "values": mags_db,
          "phase_deg": phases_deg,
      })
    else:
      traces.append({
          "name": v_name,
          "unit": v_unit,
          "values": cols_real[v_idx],
      })

  return {
      "title": title or pathlib.Path(raw_path).name,
      "plot_name": plot_name,
      "is_complex": is_complex,
      "x_name": x_name,
      "x_unit": x_unit,
      "x_values": x_values,
      "traces": traces,
  }


def parse_touchstone_snp(snp_path: str | pathlib.Path) -> dict[str, Any]:
  """Parses a Touchstone `.s1p`/`.s2p` RF/SI S-parameter file."""
  lines = (
      pathlib.Path(snp_path)
      .read_text(encoding="utf-8", errors="replace")
      .splitlines()
  )
  freq_scale = 1e9
  fmt = "DB"
  freqs_ghz: list[float] = []
  s11_db: list[float] = []
  s21_db: list[float] = []

  for raw in lines:
    line = raw.split("!", 1)[0].strip()
    if not line:
      continue
    if line.startswith("#"):
      toks = line[1:].upper().split()
      if "HZ" in toks:
        freq_scale = 1.0
      elif "KHZ" in toks:
        freq_scale = 1e3
      elif "MHZ" in toks:
        freq_scale = 1e6
      elif "GHZ" in toks:
        freq_scale = 1e9
      for candidate in ("DB", "MA", "RI"):
        if candidate in toks:
          fmt = candidate
      continue
    vals = [float(x) for x in line.split()]
    if len(vals) < 3:
      continue
    freqs_ghz.append(vals[0] * freq_scale / 1e9)

    s11_db.append(_touchstone_pair_to_db(fmt, vals[1], vals[2]))
    if len(vals) >= 5:
      s21_db.append(_touchstone_pair_to_db(fmt, vals[3], vals[4]))

  traces: list[dict[str, Any]] = [
      {"name": "S11 (Return Loss)", "unit": "dB", "values": s11_db},
  ]
  if s21_db:
    traces.append(
        {"name": "S21 (Insertion Loss)", "unit": "dB", "values": s21_db}
    )
  return {
      "title": pathlib.Path(snp_path).name,
      "plot_name": "Touchstone S-Parameters",
      "is_complex": False,
      "x_name": "Frequency",
      "x_unit": "GHz",
      "x_values": freqs_ghz,
      "traces": traces,
  }


_MAX_VTU_XML_BYTES = 128 * 1024 * 1024

_VTK_STRUCT_TYPES: dict[str, tuple[str, int, bool]] = {
    "float32": ("f", 4, True),
    "float64": ("d", 8, True),
    "int8": ("b", 1, False),
    "uint8": ("B", 1, False),
    "int16": ("h", 2, False),
    "uint16": ("H", 2, False),
    "int32": ("i", 4, False),
    "uint32": ("I", 4, False),
    "int64": ("q", 8, False),
    "uint64": ("Q", 8, False),
}


class _VtuB64Reader:
  """Incremental base64 decoder handling VTK concatenated `[hdr][data]` streams."""

  def __init__(self, compact_b64: str) -> None:
    self._s = compact_b64
    self._pos = 0
    self._buf = bytearray()

  def read_at_least(self, total_bytes: int) -> bytes:
    """Decodes just enough 4-char base64 groups (across `=` boundaries) for `total_bytes`."""
    while len(self._buf) < total_bytes and self._pos < len(self._s):
      need = total_bytes - len(self._buf)
      chars = max(4, ((need + 2) // 3) * 4)
      end = min(len(self._s), self._pos + chars)
      eq_idx = self._s.find("=", self._pos, end)
      if eq_idx != -1:
        end = min(len(self._s), self._pos + ((eq_idx - self._pos) // 4 + 1) * 4)
      chunk = self._s[self._pos : end]
      self._pos = end
      if chunk:
        self._buf.extend(base64.b64decode(chunk))
    return bytes(self._buf[:total_bytes])


def _unpack_vtk_payload(
    *,
    raw_bytes: bytes | None,
    b64_text: str | None,
    endian: str,
    hdr_code: str,
    hdr_size: int,
    compressor: str,
    max_decompressed_bytes: int = _MAX_VTU_XML_BYTES,
) -> bytes:
  """Extracts raw uncompressed typed payload bytes from VTK binary/appended storage."""
  comp_lower = compressor.strip().lower()
  if raw_bytes is not None:

    def _slice(n: int) -> bytes:
      return raw_bytes[:n]

  else:
    reader = _VtuB64Reader(b64_text or "")

    def _slice(n: int) -> bytes:
      return reader.read_at_least(n)

  if comp_lower:
    if "zlib" not in comp_lower:
      raise ValueError(f"Unsupported VTK compressor: {compressor!r}")
    hdr0 = _slice(3 * hdr_size)
    if len(hdr0) < 3 * hdr_size:
      return b""
    num_blocks = int(struct.unpack_from(f"{endian}{hdr_code}", hdr0, 0)[0])
    if num_blocks <= 0:
      return b""
    all_hdr_bytes = (3 + num_blocks) * hdr_size
    full_hdr_buf = _slice(all_hdr_bytes)
    if len(full_hdr_buf) < all_hdr_bytes:
      raise ValueError("Truncated VTK compressed binary header.")
    comp_sizes = struct.unpack_from(
        f"{endian}{num_blocks}{hdr_code}", full_hdr_buf, 3 * hdr_size
    )
    total_payload = sum(int(s) for s in comp_sizes)
    full_buf = _slice(all_hdr_bytes + total_payload)
    out = bytearray()
    cur = all_hdr_bytes
    for csz in comp_sizes:
      csz_i = int(csz)
      if csz_i < 0 or cur + csz_i > len(full_buf):
        raise ValueError("Truncated VTK compressed data block.")
      if csz_i > 0:
        remaining = max_decompressed_bytes - len(out)
        if remaining <= 0:
          raise ValueError(
              "VTK compressed payload exceeds"
              f" {max_decompressed_bytes} byte safety limit."
          )
        dobj = zlib.decompressobj()
        chunk = dobj.decompress(full_buf[cur : cur + csz_i], remaining)
        if dobj.unconsumed_tail or not dobj.eof:
          raise ValueError(
              "VTK compressed payload exceeds"
              f" {max_decompressed_bytes} byte safety limit."
          )
        out.extend(chunk)
      cur += csz_i
    return bytes(out)

  hdr_buf = _slice(hdr_size)
  if len(hdr_buf) < hdr_size:
    return b""
  byte_len = int(struct.unpack_from(f"{endian}{hdr_code}", hdr_buf, 0)[0])
  if byte_len <= 0:
    return b""
  if byte_len > max_decompressed_bytes:
    raise ValueError(
        f"VTK binary payload exceeds {max_decompressed_bytes} byte safety"
        " limit."
    )
  full_buf = _slice(hdr_size + byte_len)
  return full_buf[hdr_size : hdr_size + byte_len]


def _decode_vtu_data_array(
    da: Any,
    *,
    endian: str,
    hdr_code: str,
    hdr_size: int,
    compressor: str,
    appended_encoding: str,
    appended_raw: bytes,
    appended_b64: str,
) -> list[float] | list[int]:
  """Decodes a VTK XML `<DataArray>` in ascii, inline binary, or appended mode."""
  vtk_type = (da.attrib.get("type") or "Float32").strip().lower()
  fmt_char, item_size, is_float = _VTK_STRUCT_TYPES.get(
      vtk_type, ("f", 4, True)
  )
  arr_format = (da.attrib.get("format") or "ascii").strip().lower()
  if arr_format == "ascii":
    text = (da.text or "").strip()
    if not text:
      return []
    conv = float if is_float else int
    return [conv(tok) for tok in text.split()]

  if arr_format == "binary":
    compact = "".join((da.text or "").split())
    if not compact:
      return []
    payload = _unpack_vtk_payload(
        raw_bytes=None,
        b64_text=compact,
        endian=endian,
        hdr_code=hdr_code,
        hdr_size=hdr_size,
        compressor=compressor,
    )
  elif arr_format == "appended":
    offset = int((da.attrib.get("offset") or "0").strip())
    if offset < 0:
      raise ValueError(f"Negative VTK AppendedData offset: {offset}")
    if appended_encoding == "raw":
      payload = _unpack_vtk_payload(
          raw_bytes=appended_raw[offset:],
          b64_text=None,
          endian=endian,
          hdr_code=hdr_code,
          hdr_size=hdr_size,
          compressor=compressor,
      )
    else:
      payload = _unpack_vtk_payload(
          raw_bytes=None,
          b64_text=appended_b64[offset:],
          endian=endian,
          hdr_code=hdr_code,
          hdr_size=hdr_size,
          compressor=compressor,
      )
  else:
    raise ValueError(f"Unsupported VTK DataArray format: {arr_format!r}")

  count = len(payload) // item_size
  if count <= 0:
    return []
  return list(struct.unpack_from(f"{endian}{count}{fmt_char}", payload, 0))


def _split_vtu_appended_data(
    raw_bytes: bytes,
) -> tuple[bytes, str, bytes, str]:
  r"""Strips `<AppendedData>` payload out before XML parsing (`encoding="raw"`)."""
  app_open = raw_bytes.find(b"<AppendedData")
  if app_open == -1:
    return raw_bytes, "base64", b"", ""
  tag_end = raw_bytes.find(b">", app_open)
  if tag_end == -1 or raw_bytes[tag_end - 1 : tag_end] == b"/":
    return raw_bytes, "base64", b"", ""
  app_close = raw_bytes.find(b"</AppendedData>", tag_end)
  if app_close == -1:
    return raw_bytes, "base64", b"", ""
  tag_hdr = raw_bytes[app_open : tag_end + 1]
  enc_match = re.search(
      rb'encoding\s*=\s*["\']([^"\']+)["\']', tag_hdr, re.IGNORECASE
  )
  encoding = (
      enc_match.group(1).decode("ascii", errors="ignore").strip().lower()
      if enc_match
      else "base64"
  )
  inner = raw_bytes[tag_end + 1 : app_close]
  us_idx = inner.find(b"_")
  after_us = inner[us_idx + 1 :] if us_idx != -1 else inner
  clean_xml_bytes = raw_bytes[: tag_end + 1] + raw_bytes[app_close:]
  if encoding == "raw":
    return clean_xml_bytes, "raw", after_us, ""
  appended_b64 = "".join(after_us.decode("ascii", errors="ignore").split())
  return clean_xml_bytes, "base64", b"", appended_b64


def parse_vtk_or_vtu(vtk_path: str | pathlib.Path) -> dict[str, Any]:
  """Parses an ASCII legacy `.vtk` or XML `.vtu` FEA/CFD mesh & point fields."""
  fpath = pathlib.Path(vtk_path)
  if fpath.stat().st_size > _MAX_VTU_XML_BYTES:
    raise ValueError(
        f"VTK/VTU file exceeds {_MAX_VTU_XML_BYTES} byte safety limit: {fpath}"
    )
  raw_bytes = fpath.read_bytes()
  points: list[tuple[float, float, float]] = []
  tris: list[int] = []
  tets: list[tuple[int, int, int, int]] = []
  fields: dict[str, list[float]] = {}

  if fpath.suffix.lower() == ".vtu" or raw_bytes.lstrip().startswith(b"<"):
    clean_xml_bytes, app_enc, app_raw, app_b64 = _split_vtu_appended_data(
        raw_bytes
    )
    root = gcv_schema.parse_xml_bytes_safely(
        clean_xml_bytes.decode("utf-8", errors="replace")
    )
    byte_order = (root.attrib.get("byte_order") or "LittleEndian").strip()
    endian = ">" if byte_order.lower() == "bigendian" else "<"
    hdr_type = (root.attrib.get("header_type") or "UInt32").strip().lower()
    hdr_code, hdr_size = ("Q", 8) if hdr_type == "uint64" else ("I", 4)
    compressor = (root.attrib.get("compressor") or "").strip()
    decode_kw = {
        "endian": endian,
        "hdr_code": hdr_code,
        "hdr_size": hdr_size,
        "compressor": compressor,
        "appended_encoding": app_enc,
        "appended_raw": app_raw,
        "appended_b64": app_b64,
    }
    piece = root.find(".//Piece")
    if piece is not None:
      pts_da = piece.find("./Points/DataArray")
      if pts_da is not None:
        nums = [float(x) for x in _decode_vtu_data_array(pts_da, **decode_kw)]
        for i in range(0, len(nums) - 2, 3):
          points.append((nums[i], nums[i + 1], nums[i + 2]))
      conn_vals: list[int] = []
      off_vals: list[int] = []
      type_vals: list[int] = []
      for da in piece.findall("./Cells/DataArray"):
        nm = (da.attrib.get("Name") or "").lower()
        if nm == "connectivity":
          conn_vals = [int(x) for x in _decode_vtu_data_array(da, **decode_kw)]
        elif nm == "offsets":
          off_vals = [int(x) for x in _decode_vtu_data_array(da, **decode_kw)]
        elif nm == "types":
          type_vals = [int(x) for x in _decode_vtu_data_array(da, **decode_kw)]
      prev = 0
      for idx, end in enumerate(off_vals):
        cell = conn_vals[prev:end]
        prev = end
        ctype = (
            type_vals[idx]
            if idx < len(type_vals)
            else (10 if len(cell) == 4 else 5)
        )
        if ctype == 10 and len(cell) == 4:
          tets.append((cell[0], cell[1], cell[2], cell[3]))
        elif len(cell) >= 3:
          for k in range(1, len(cell) - 1):
            tris.extend((cell[0], cell[k], cell[k + 1]))
      for da in piece.findall("./PointData/DataArray"):
        nm = da.attrib.get("Name") or f"field_{len(fields) + 1}"
        ncomp = int(da.attrib.get("NumberOfComponents") or "1")
        vals = [float(x) for x in _decode_vtu_data_array(da, **decode_kw)]
        if not vals:
          continue
        if ncomp == 1:
          fields[nm] = vals
        elif ncomp == 3:
          fields[nm] = [
              math.sqrt(vals[i] ** 2 + vals[i + 1] ** 2 + vals[i + 2] ** 2)
              for i in range(0, len(vals) - 2, 3)
          ]
  else:
    text = raw_bytes.decode("utf-8", errors="replace")
    lines = text.splitlines()
    i = 0
    while i < len(lines):
      up = lines[i].strip().upper()
      if up.startswith("POINTS "):
        npts = int(lines[i].split()[1])
        i += 1
        vals: list[float] = []
        while i < len(lines) and len(vals) < npts * 3:
          vals.extend(float(x) for x in lines[i].split())
          i += 1
        for k in range(0, len(vals) - 2, 3):
          points.append((vals[k], vals[k + 1], vals[k + 2]))
        continue
      if up.startswith("POLYGONS ") or up.startswith("CELLS "):
        ncells = int(lines[i].split()[1])
        i += 1
        for _ in range(ncells):
          if i >= len(lines):
            break
          parts = [int(x) for x in lines[i].split()]
          i += 1
          if len(parts) >= 4:
            cnt = parts[0]
            cell = parts[1 : 1 + cnt]
            if up.startswith("CELLS ") and cnt == 4:
              tets.append((cell[0], cell[1], cell[2], cell[3]))
            elif cnt >= 3:
              for k in range(1, cnt - 1):
                tris.extend((cell[0], cell[k], cell[k + 1]))
        continue
      if up.startswith("SCALARS "):
        sname = lines[i].split()[1]
        i += 1
        if i < len(lines) and lines[i].strip().upper().startswith(
            "LOOKUP_TABLE"
        ):
          i += 1
        svals: list[float] = []
        while i < len(lines) and len(svals) < len(points):
          toks = lines[i].split()
          if not toks:
            i += 1
            continue
          try:
            svals.extend(float(x) for x in toks)
            i += 1
          except ValueError:
            break
        fields[sname] = svals
        continue
      i += 1

  skin_verts: list[float] = []
  if tets and not tris:
    tri_indices, used_nodes = skin_volume_mesh(points, tets)
    old_to_new = {old: new for new, old in enumerate(used_nodes)}
    for idx in used_nodes:
      skin_verts.extend(points[idx])
    skin_indices = [old_to_new[i] for i in tri_indices]
    node_map = used_nodes
  else:
    for p in points:
      skin_verts.extend(p)
    skin_indices = tris
    node_map = list(range(len(points)))

  if not fields:
    fields["Z_Height"] = [p[2] for p in points]

  step_fields: dict[str, Any] = {}
  first_key = ""
  for fname, fvals in fields.items():
    mapped = [fvals[idx] if idx < len(fvals) else 0.0 for idx in node_map]
    lo = min(mapped) if mapped else 0.0
    hi = max(mapped) if mapped else 1.0
    if not first_key:
      first_key = fname
    step_fields[fname] = {
        "label": fname,
        "unit": "",
        "values": mapped,
        "min": lo,
        "max": hi if hi > lo else lo + 1.0,
        "colormap": "turbo",
    }

  return {
      "sim_type": "fea_structural" if tets else "cfd_surface",
      "solver": "VTK/VTU",
      "skin_vertices": skin_verts,
      "skin_indices": skin_indices,
      "default_field": first_key,
      "steps": [{
          "step_index": 0,
          "step_value": 1.0,
          "label": fpath.name,
          "displacement_vec3": [0.0] * len(skin_verts),
          "fields": step_fields,
      }],
      "boundary_conditions": [],
  }
