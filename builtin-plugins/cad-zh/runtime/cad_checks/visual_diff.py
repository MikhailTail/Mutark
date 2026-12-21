r"""Exact OpenCASCADE 3D B-Rep visual diff for STEP revisions.

Computes exact 3D boolean deltas between two ISO-10303 `.step`/`.stp` files
exported from any CAD suite (SOLIDWORKS, Siemens NX, PTC Creo, Onshape,
Autodesk, CATIA, or Build123d):
  - Added material (`after \\ before`) rendered in translucent green.
  - Removed material (`before \\ after`) rendered in translucent red.
  - Retained core (`before ∩ after`) rendered as a translucent neutral ghost.

Host Python imports this module with zero OpenCASCADE (`OCP`) dependency; B-Rep
booleans execute inside the isolated OCCT Python venv via a temp driver script
and temp JSON output file (avoiding stdout truncation on large meshes) with
per-solid volume/centroid/AABB short-circuiting so unchanged solids in
multi-part assemblies bypass expensive compound booleans.
"""

from __future__ import annotations

import array
from collections.abc import Callable, Mapping, Sequence
import json
import math
import os
import pathlib
import struct
import subprocess
import sys
import tempfile
from typing import Any, TypedDict

import script_loader
from cad_checks import checker_contract
from cad_checks import occt_cache
from cad_checks import occt_env

DEFAULT_DEFLECTION_MM = 0.2
DEFAULT_FUZZY_VALUE_MM = 1e-3
DEFAULT_VISUAL_DIFF_TIMEOUT_S = 45.0
MIN_SIGNIFICANT_VOLUME_MM3 = 1e-2


class MeshPayload(TypedDict):
  """Raw tessellated triangle mesh with vertices and flat triangle indices."""

  vertices: Sequence[Sequence[float]]
  indices: Sequence[int]


class RecenteredMeshPayload(TypedDict):
  """Mesh payload with explicit vertex and triangle counts."""

  vertices: list[tuple[float, float, float]]
  indices: list[int]
  vertex_count: int
  triangle_count: int


class VisualDiffResult(TypedDict, total=False):
  """Structured response from `run_step_visual_diff`."""

  status: str
  ok: bool
  needs_setup: bool
  verification_ran: bool
  diff_verified: bool
  parity_verified: bool
  do_not_claim_parity: bool
  error_code: str
  error: str
  next_action: str
  remediation: str
  before_path: str
  after_path: str
  has_diff: bool
  before_volume_mm3: float
  after_volume_mm3: float
  added_volume_mm3: float
  removed_volume_mm3: float
  unchanged_volume_mm3: float
  net_volume_delta_mm3: float
  world_offset_mm: list[float]
  unchanged_solids_short_circuited: int
  assumptions: dict[str, Any]
  added_mesh: RecenteredMeshPayload | None
  removed_mesh: RecenteredMeshPayload | None
  unchanged_mesh: RecenteredMeshPayload | None
  diff_summary: str


class CompareNodeRef(TypedDict):
  """Single packed GLB overlay node entry in `compare_manifest.json`."""

  node_id: str
  name: str
  chunk_hash: str


class CompareManifest(TypedDict):
  """3-way comparison manifest matching `cad_viewer`'s schema."""

  label_a: str
  label_b: str
  added_nodes: list[CompareNodeRef]
  removed_nodes: list[CompareNodeRef]
  unchanged_nodes: list[CompareNodeRef]
  added_volume_mm3: float
  removed_volume_mm3: float
  unchanged_volume_mm3: float
  diff_summary: str


ADDED_COLOR_RGBA: tuple[float, float, float, float] = (
    0.133,
    0.773,
    0.369,
    0.55,
)
REMOVED_COLOR_RGBA: tuple[float, float, float, float] = (
    0.937,
    0.267,
    0.267,
    0.55,
)
UNCHANGED_COLOR_RGBA: tuple[float, float, float, float] = (
    0.580,
    0.639,
    0.722,
    0.22,
)


def _resolve_occt_python(
    *,
    env: Mapping[str, str] | None = None,
    home_dir: str | os.PathLike[str] | None = None,
    is_windows: bool | None = None,
    system_venv_dirs: Sequence[str | os.PathLike[str]] | None = None,
) -> str:
  """Returns the Python executable containing Build123d/OCP if installed."""
  return occt_env.resolve_occt_python(
      env=env,
      home_dir=home_dir,
      is_windows=is_windows,
      system_venv_dirs=system_venv_dirs,
  )


def _fmt_vol(val: float) -> str:
  aval = abs(val)
  if 0.0 < aval < 0.05:
    return f"{val:.4g}"
  return f"{val:,.1f}"


def format_diff_summary(
    added_volume_mm3: float,
    removed_volume_mm3: float,
    unchanged_volume_mm3: float,
    *,
    min_significant_volume_mm3: float = MIN_SIGNIFICANT_VOLUME_MM3,
) -> str:
  """Formats a concise human-readable volume delta summary."""
  added = max(0.0, float(added_volume_mm3))
  removed = max(0.0, float(removed_volume_mm3))
  unchanged = max(0.0, float(unchanged_volume_mm3))
  min_vol = max(0.0, float(min_significant_volume_mm3))
  is_significant = (
      (added > 0.0 or removed > 0.0)
      if min_vol == 0.0
      else (added >= min_vol or removed >= min_vol)
  )
  if not is_significant:
    return (
        f"No geometric volume delta (retained {_fmt_vol(unchanged)} mm\u00b3)"
        if unchanged > 0.0
        else "No geometric volume delta"
    )
  net = added - removed
  sign = "+" if net >= 0.0 else ""
  return (
      f"+{_fmt_vol(added)} mm\u00b3 added, -{_fmt_vol(removed)} mm\u00b3"
      f" removed (net {sign}{_fmt_vol(net)} mm\u00b3)"
  )


def recenter_diff_meshes(
    meshes: Mapping[str, MeshPayload | None],
) -> tuple[dict[str, RecenteredMeshPayload | None], tuple[float, float, float]]:
  """Recenters added/removed/unchanged meshes around their shared bbox center.

  Eliminates WebGL float32 jitter on large-offset assemblies while keeping all
  three diff layers aligned in one shared local frame.

  Args:
    meshes: Mapping of layer key (`added`, `removed`, `unchanged`) to
      `MeshPayload` dicts or `None`.

  Returns:
    Tuple `(recentered_meshes, world_offset_mm)`.
  """
  lo = [math.inf, math.inf, math.inf]
  hi = [-math.inf, -math.inf, -math.inf]
  for mesh in meshes.values():
    if not mesh or not mesh.get("vertices") or not mesh.get("indices"):
      continue
    for vertex in mesh.get("vertices") or ():
      if len(vertex) < 3:
        continue
      for axis in range(3):
        val = float(vertex[axis])
        if val < lo[axis]:
          lo[axis] = val
        if val > hi[axis]:
          hi[axis] = val

  if math.isinf(lo[0]):
    return {key: None for key in meshes}, (0.0, 0.0, 0.0)

  offset = (
      round(0.5 * (lo[0] + hi[0]), 5),
      round(0.5 * (lo[1] + hi[1]), 5),
      round(0.5 * (lo[2] + hi[2]), 5),
  )
  return _normalize_world_meshes(meshes, offset=offset), offset


def _normalize_world_meshes(
    meshes: Mapping[str, MeshPayload | None],
    *,
    offset: tuple[float, float, float] = (0.0, 0.0, 0.0),
) -> dict[str, RecenteredMeshPayload | None]:
  """Normalizes meshes with optional shared translation offset."""
  out: dict[str, RecenteredMeshPayload | None] = {}
  ox, oy, oz = offset
  for key, mesh in meshes.items():
    if not mesh or not mesh.get("vertices") or not mesh.get("indices"):
      out[key] = None
      continue
    verts = [
        (
            round(float(vertex[0]) - ox, 5),
            round(float(vertex[1]) - oy, 5),
            round(float(vertex[2]) - oz, 5),
        )
        for vertex in mesh["vertices"]
    ]
    indices = [int(index) for index in mesh["indices"]]
    out[key] = {
        "vertices": verts,
        "indices": indices,
        "vertex_count": len(verts),
        "triangle_count": len(indices) // 3,
    }
  return out


def _pad4(data: bytes, pad_byte: bytes = b"\x00") -> bytes:
  rem = len(data) % 4
  return data if rem == 0 else data + pad_byte * (4 - rem)


def encode_mesh_glb(
    name: str,
    vertices: Sequence[tuple[float, float, float]],
    indices: Sequence[int],
    color_rgba: tuple[float, float, float, float],
) -> bytes:
  """Encodes a single triangle mesh into a self-contained glTF 2.0 `.glb` binary.

  Computes per-vertex area-weighted smooth normals in pure stdlib Python so
  `viewer_bridge` can pack 3-way diff overlay chunks without external packages.

  Args:
    name: Node/mesh name embedded in the glTF JSON chunk.
    vertices: Sequence of 3D vertex positions `(x, y, z)` in mm.
    indices: Flat triangle index list (length multiple of 3).
    color_rgba: Linear RGBA base color factor `(r, g, b, a)` in `[0, 1]`.

  Returns:
    Raw `.glb` binary bytes, or `b""` if the mesh has no triangles.
  """
  n_v = len(vertices)
  n_i = len(indices)
  if n_v == 0 or n_i < 3:
    return b""

  flat_pos: list[float] = []
  min_x = min_y = min_z = math.inf
  max_x = max_y = max_z = -math.inf
  for vx, vy, vz in vertices:
    fx, fy, fz = float(vx), float(vy), float(vz)
    flat_pos.extend((fx, fy, fz))
    if fx < min_x:
      min_x = fx
    if fy < min_y:
      min_y = fy
    if fz < min_z:
      min_z = fz
    if fx > max_x:
      max_x = fx
    if fy > max_y:
      max_y = fy
    if fz > max_z:
      max_z = fz

  nx_acc = [0.0] * n_v
  ny_acc = [0.0] * n_v
  nz_acc = [0.0] * n_v
  clean_idx: list[int] = []
  for k in range(0, n_i - 2, 3):
    i0, i1, i2 = int(indices[k]), int(indices[k + 1]), int(indices[k + 2])
    if not (0 <= i0 < n_v and 0 <= i1 < n_v and 0 <= i2 < n_v):
      continue
    clean_idx.extend((i0, i1, i2))
    v0, v1, v2 = vertices[i0], vertices[i1], vertices[i2]
    e1x, e1y, e1z = v1[0] - v0[0], v1[1] - v0[1], v1[2] - v0[2]
    e2x, e2y, e2z = v2[0] - v0[0], v2[1] - v0[1], v2[2] - v0[2]
    cx = e1y * e2z - e1z * e2y
    cy = e1z * e2x - e1x * e2z
    cz = e1x * e2y - e1y * e2x
    for idx in (i0, i1, i2):
      nx_acc[idx] += cx
      ny_acc[idx] += cy
      nz_acc[idx] += cz

  if not clean_idx:
    return b""

  flat_norm: list[float] = []
  for idx in range(n_v):
    mag = math.sqrt(
        nx_acc[idx] * nx_acc[idx]
        + ny_acc[idx] * ny_acc[idx]
        + nz_acc[idx] * nz_acc[idx]
    )
    if mag > 1e-12:
      flat_norm.extend(
          (nx_acc[idx] / mag, ny_acc[idx] / mag, nz_acc[idx] / mag)
      )
    else:
      flat_norm.extend((0.0, 0.0, 1.0))

  pos_arr = array.array("f", flat_pos)
  norm_arr = array.array("f", flat_norm)
  idx_arr = array.array("I", clean_idx)
  if sys.byteorder != "little":
    pos_arr.byteswap()
    norm_arr.byteswap()
    idx_arr.byteswap()
  pos_bytes = pos_arr.tobytes()
  norm_bytes = norm_arr.tobytes()
  idx_bytes = idx_arr.tobytes()

  pos_pad = _pad4(pos_bytes)
  norm_pad = _pad4(norm_bytes)
  idx_pad = _pad4(idx_bytes)
  bin_blob = pos_pad + norm_pad + idx_pad

  r, g, b, a = (float(c) for c in color_rgba)
  material: dict[str, Any] = {
      "name": f"{name}_mat",
      "pbrMetallicRoughness": {
          "baseColorFactor": [r, g, b, a],
          "metallicFactor": 0.15,
          "roughnessFactor": 0.4,
      },
      "doubleSided": True,
  }
  if a < 0.999:
    material["alphaMode"] = "BLEND"

  gltf: dict[str, Any] = {
      "asset": {"version": "2.0", "generator": "gemcad.visual_diff"},
      "scene": 0,
      "scenes": [{"nodes": [0]}],
      "nodes": [{"name": name, "mesh": 0}],
      "materials": [material],
      "meshes": [{
          "name": name,
          "primitives": [{
              "attributes": {"POSITION": 0, "NORMAL": 1},
              "indices": 2,
              "material": 0,
          }],
      }],
      "buffers": [{"byteLength": len(bin_blob)}],
      "bufferViews": [
          {
              "buffer": 0,
              "byteOffset": 0,
              "byteLength": len(pos_bytes),
              "target": 34962,
          },
          {
              "buffer": 0,
              "byteOffset": len(pos_pad),
              "byteLength": len(norm_bytes),
              "target": 34962,
          },
          {
              "buffer": 0,
              "byteOffset": len(pos_pad) + len(norm_pad),
              "byteLength": len(idx_bytes),
              "target": 34963,
          },
      ],
      "accessors": [
          {
              "bufferView": 0,
              "componentType": 5126,
              "count": n_v,
              "type": "VEC3",
              "min": [min_x, min_y, min_z],
              "max": [max_x, max_y, max_z],
          },
          {
              "bufferView": 1,
              "componentType": 5126,
              "count": n_v,
              "type": "VEC3",
          },
          {
              "bufferView": 2,
              "componentType": 5125,
              "count": len(clean_idx),
              "type": "SCALAR",
          },
      ],
  }
  json_chunk = _pad4(
      json.dumps(gltf, separators=(",", ":")).encode("utf-8"), pad_byte=b" "
  )
  total_len = 12 + 8 + len(json_chunk) + 8 + len(bin_blob)
  header = struct.pack("<4sII", b"glTF", 2, total_len)
  json_hdr = struct.pack("<I4s", len(json_chunk), b"JSON")
  bin_hdr = struct.pack("<I4s", len(bin_blob), b"BIN\x00")
  return header + json_hdr + json_chunk + bin_hdr + bin_blob


def build_step_brep_diff_script(
    before_step_path: str,
    after_step_path: str,
    *,
    deflection_mm: float = DEFAULT_DEFLECTION_MM,
    fuzzy_mm: float = DEFAULT_FUZZY_VALUE_MM,
    include_meshes: bool = True,
    output_json_path: str = "",
    min_significant_volume_mm3: float = MIN_SIGNIFICANT_VOLUME_MM3,
) -> str:
  """Builds a self-contained OCCT Python script for exact STEP B-Rep diffing."""
  return script_loader.render_python_script(
      "occt_visual_diff_driver.py",
      config={
          "before_step_path": before_step_path,
          "after_step_path": after_step_path,
          "cache_dir": occt_cache.default_brep_cache_dir(),
          "deflection_mm": float(deflection_mm),
          "fuzzy_mm": float(fuzzy_mm),
          "min_significant_volume_mm3": max(
              0.0, float(min_significant_volume_mm3)
          ),
          "include_meshes": bool(include_meshes),
          "output_json_path": output_json_path,
      },
      subdir="cad_checks",
      anchor_file=__file__,
      preamble_sources=(occt_cache.OCCT_CACHE_AND_BBOX_HELPERS_SRC,),
  ).strip()


def _visual_diff_error(
    error_code: str,
    error: str,
    *,
    needs_setup: bool = False,
) -> VisualDiffResult:
  """Builds a fail-closed error payload for `run_step_visual_diff`."""
  out: VisualDiffResult = {
      "status": "needs_setup" if needs_setup else "error",
      "ok": False,
      "verification_ran": False,
      "diff_verified": False,
      "parity_verified": False,
      "do_not_claim_parity": True,
      "error_code": error_code,
      "error": error,
  }
  if needs_setup:
    setup_cmd = (
        "gemcad_setup(adapter='opensource',"
        " install_missing_packages=True, skip_apt=True)"
    )
    out["needs_setup"] = True
    out["next_action"] = setup_cmd
    out["remediation"] = (
        f"Bootstrap the local OpenCASCADE venv via `{setup_cmd}` before"
        " claiming geometric parity, or verify mass, volume, bounding box,"
        " and face/body counts via `gemcad_query_model_db(action='diff')` or"
        " native CAD APIs."
    )
  return out


def _occt_missing_error(missing_note: str = "") -> VisualDiffResult:
  """Builds a `needs_setup` response when the OpenCASCADE runtime is absent."""
  note = f" ({missing_note})" if missing_note else ""
  return _visual_diff_error(
      "occt_venv_missing",
      (
          f"OpenCASCADE (OCP) Python runtime not found{note}; zero 3D B-Rep"
          " visual diff or geometric parity checks were executed."
      ),
      needs_setup=True,
  )


def run_step_visual_diff(
    before_step_path: str,
    after_step_path: str,
    *,
    deflection_mm: float = DEFAULT_DEFLECTION_MM,
    timeout_s: float = DEFAULT_VISUAL_DIFF_TIMEOUT_S,
    occt_python: str = "",
    include_meshes: bool = True,
    recenter: bool = True,
    min_significant_volume_mm3: float = MIN_SIGNIFICANT_VOLUME_MM3,
) -> VisualDiffResult:
  """Computes an exact 3D B-Rep visual diff between two local STEP files.

  Args:
    before_step_path: Local path to baseline (Rev A) `.step`/`.stp` file.
    after_step_path: Local path to updated (Rev B) `.step`/`.stp` file.
    deflection_mm: Linear tessellation deflection in mm.
    timeout_s: Bounded subprocess timeout in seconds.
    occt_python: Optional explicit OCCT Python executable path.
    include_meshes: When False, skips tessellation and returns only volume
      deltas (fast scalar mode for `gemcad_check_step`).
    recenter: When True (default), recenters returned meshes around their shared
      midpoint. Set False when overlaying directly on native STEP coordinates in
      `cad_viewer`.
    min_significant_volume_mm3: Minimum added or removed volume in mm^3 to
      classify `has_diff=True` (filters sub-threshold boolean sliver noise).

  Returns:
    Structured JSON-serializable diff dictionary containing exact volume deltas,
    `assumptions`, optional added/removed/unchanged meshes, and summary text.
  """
  before_abs = os.path.abspath(os.path.expanduser(str(before_step_path or "")))
  after_abs = os.path.abspath(os.path.expanduser(str(after_step_path or "")))
  for label, path in (("before", before_abs), ("after", after_abs)):
    if not path or not os.path.isfile(path):
      return _visual_diff_error(
          "file_not_found", f"STEP {label} file not found: {path!r}"
      )

  py_exe = occt_python.strip() or _resolve_occt_python()
  if not py_exe:
    return _occt_missing_error()

  with tempfile.TemporaryDirectory(prefix="gemcad_vdiff_") as tmp_dir:
    driver_path = os.path.join(tmp_dir, "visual_diff_driver.py")
    out_json_path = os.path.join(tmp_dir, "visual_diff_result.json")
    script = build_step_brep_diff_script(
        before_abs,
        after_abs,
        deflection_mm=deflection_mm,
        include_meshes=include_meshes,
        output_json_path=out_json_path,
        min_significant_volume_mm3=min_significant_volume_mm3,
    )
    pathlib.Path(driver_path).write_text(script, encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONSAFEPATH"] = "1"
    env["PYTHONUTF8"] = "1"
    try:
      proc, py_exe, missing_ocp_no_fb = (
          occt_env.run_occt_script_with_ocp_fallback(
              py_exe,
              lambda py_bin: [py_bin, driver_path],
              run_fn=subprocess.run,
              env=env,
              stdin=subprocess.DEVNULL,
              capture_output=True,
              text=True,
              encoding="utf-8",
              errors="replace",
              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
              timeout=max(2.0, float(timeout_s)),
              check=False,
          )
      )
    except subprocess.TimeoutExpired:
      return _visual_diff_error(
          "visual_diff_timeout",
          f"3D B-Rep visual diff timed out after {timeout_s:.1f}s.",
      )
    except (OSError, subprocess.SubprocessError) as exc:
      return _visual_diff_error(
          "visual_diff_failed",
          f"3D B-Rep visual diff subprocess failed: {exc}",
      )

    if proc.returncode != 0:
      if missing_ocp_no_fb:
        return _occt_missing_error("`OCP` missing")
      detail = (proc.stderr or proc.stdout or "").strip()[-400:]
      return _visual_diff_error(
          "visual_diff_failed",
          f"3D B-Rep visual diff failed (rc={proc.returncode}): {detail}",
      )

    try:
      if os.path.isfile(out_json_path):
        raw = json.loads(
            pathlib.Path(out_json_path).read_text(encoding="utf-8")
        )
      elif proc.stdout.strip():
        raw = json.loads(proc.stdout.strip().splitlines()[-1])
      else:
        raise ValueError("Empty output from visual diff driver.")
      if not isinstance(raw, dict):
        raise ValueError(
            "Expected JSON object from visual diff driver, got"
            f" {type(raw).__name__}."
        )
    except (OSError, ValueError, IndexError) as exc:
      return _visual_diff_error(
          "visual_diff_failed",
          f"3D B-Rep visual diff returned invalid JSON: {exc}",
      )

  added_vol = float(raw.get("added_volume_mm3") or 0.0)
  removed_vol = float(raw.get("removed_volume_mm3") or 0.0)
  unchanged_vol = float(raw.get("unchanged_volume_mm3") or 0.0)
  raw_meshes = {
      "added": raw.get("added_mesh"),
      "removed": raw.get("removed_mesh"),
      "unchanged": raw.get("unchanged_mesh"),
  }
  if include_meshes and recenter:
    out_meshes, world_offset = recenter_diff_meshes(raw_meshes)
  elif include_meshes:
    out_meshes = _normalize_world_meshes(raw_meshes)
    world_offset = (0.0, 0.0, 0.0)
  else:
    out_meshes = {"added": None, "removed": None, "unchanged": None}
    world_offset = (0.0, 0.0, 0.0)

  eff_min_vol = max(0.0, float(min_significant_volume_mm3))
  is_open_shell = bool(raw.get("is_open_shell", False))
  if is_open_shell:
    has_diff = bool(raw.get("open_shell_changed", False))
    b_area = float(raw.get("before_area_mm2") or 0.0)
    a_area = float(raw.get("after_area_mm2") or 0.0)
    area_delta = a_area - b_area
    diff_summary_str = (
        f"Open-shell surface diff: before {b_area:,.1f} mm\u00b2, after"
        f" {a_area:,.1f} mm\u00b2 (delta {'+' if area_delta >= 0 else ''}"
        f"{area_delta:,.1f} mm\u00b2)"
        if has_diff
        else f"No open-shell surface delta ({a_area:,.1f} mm\u00b2)"
    )
  else:
    has_diff = (
        (added_vol > 0.0 or removed_vol > 0.0)
        if eff_min_vol == 0.0
        else (added_vol >= eff_min_vol or removed_vol >= eff_min_vol)
    )
    diff_summary_str = format_diff_summary(
        added_vol,
        removed_vol,
        unchanged_vol,
        min_significant_volume_mm3=eff_min_vol,
    )
  assumptions = {
      "min_significant_volume_mm3": checker_contract.assumption(
          name="min_significant_volume_mm3",
          value=eff_min_vol,
          default=MIN_SIGNIFICANT_VOLUME_MM3,
          unit="mm3",
          source=checker_contract.source_if_explicit(
              eff_min_vol != MIN_SIGNIFICANT_VOLUME_MM3
          ),
          intended_use=(
              "Ignores sub-threshold boolean sliver noise in `has_diff`."
          ),
          how_to_override=(
              "run_step_visual_diff(..., min_significant_volume_mm3=...) or"
              " assumptions_json['min_significant_volume_mm3']"
          ),
          when_to_change=(
              "Lower to 1e-4 mm^3 for micro-parts; raise to 0.5-5.0 mm^3 on"
              " large chassis."
          ),
      ),
      "deflection_mm": checker_contract.assumption(
          name="deflection_mm",
          value=deflection_mm,
          default=DEFAULT_DEFLECTION_MM,
          unit="mm",
          source=checker_contract.source_if_explicit(
              deflection_mm != DEFAULT_DEFLECTION_MM
          ),
          intended_use=(
              "Linear tessellation deflection for 3-way `.glb` overlays."
          ),
          how_to_override="run_step_visual_diff(..., deflection_mm=...)",
          when_to_change=(
              "Tighten to 0.02-0.05 mm for tiny features; relax on meter-scale"
              " assemblies."
          ),
      ),
  }
  return {
      "status": "ok",
      "ok": True,
      "verification_ran": True,
      "diff_verified": True,
      "parity_verified": not has_diff,
      "before_path": before_abs,
      "after_path": after_abs,
      "has_diff": has_diff,
      "before_volume_mm3": round(float(raw.get("before_volume_mm3") or 0.0), 6),
      "after_volume_mm3": round(float(raw.get("after_volume_mm3") or 0.0), 6),
      "added_volume_mm3": round(added_vol, 6),
      "removed_volume_mm3": round(removed_vol, 6),
      "unchanged_volume_mm3": round(unchanged_vol, 6),
      "net_volume_delta_mm3": round(added_vol - removed_vol, 6),
      "world_offset_mm": list(world_offset),
      "unchanged_solids_short_circuited": int(
          raw.get("unchanged_solids_short_circuited") or 0
      ),
      "assumptions": assumptions,
      "added_mesh": out_meshes["added"],
      "removed_mesh": out_meshes["removed"],
      "unchanged_mesh": out_meshes["unchanged"],
      "diff_summary": diff_summary_str,
  }


def build_compare_manifest(
    diff_result: VisualDiffResult,
    *,
    encode_glb: Callable[
        [
            str,
            Sequence[tuple[float, float, float]],
            Sequence[int],
            tuple[float, float, float, float],
        ],
        bytes,
    ] = encode_mesh_glb,
    put_chunk: Callable[[bytes], str],
    label_a: str = "",
    label_b: str = "",
) -> CompareManifest:
  """Builds a `cad_viewer` `compare_manifest.json` from a visual diff result.

  Args:
    diff_result: Output dictionary from `run_step_visual_diff`.
    encode_glb: Callable `(name, vertices, indices, color_rgba) -> glb_bytes`.
      Defaults to the built-in stdlib `encode_mesh_glb`.
    put_chunk: Callable `(glb_bytes) -> chunk_hash`.
    label_a: Optional display label for baseline revision.
    label_b: Optional display label for updated revision.

  Returns:
    Dictionary matching `cad_viewer`'s `compare_manifest.json` contract, with
    `added_nodes`, `removed_nodes`, `unchanged_nodes`, and volume deltas.
  """
  eff_a = label_a or os.path.basename(
      str(diff_result.get("before_path") or "Rev A")
  )
  eff_b = label_b or os.path.basename(
      str(diff_result.get("after_path") or "Rev B")
  )

  def _pack_layer(
      mesh: RecenteredMeshPayload | None,
      node_id: str,
      display_name: str,
      rgba: tuple[float, float, float, float],
  ) -> list[CompareNodeRef]:
    if not isinstance(mesh, Mapping):
      return []
    verts = mesh.get("vertices") or ()
    indices = mesh.get("indices") or ()
    if not verts or not indices:
      return []
    pts = [
        (float(vertex[0]), float(vertex[1]), float(vertex[2]))
        for vertex in verts
    ]
    idxs = [int(index) for index in indices]
    glb_bytes = encode_glb(display_name, pts, idxs, rgba)
    if not glb_bytes:
      return []
    chunk_hash = put_chunk(glb_bytes)
    return [{
        "node_id": node_id,
        "name": display_name,
        "chunk_hash": chunk_hash,
    }]

  added_nodes = _pack_layer(
      diff_result.get("added_mesh"),
      "diff_added",
      "Added Geometry",
      ADDED_COLOR_RGBA,
  )
  removed_nodes = _pack_layer(
      diff_result.get("removed_mesh"),
      "diff_removed",
      "Removed Geometry",
      REMOVED_COLOR_RGBA,
  )
  unchanged_nodes = _pack_layer(
      diff_result.get("unchanged_mesh"),
      "diff_unchanged",
      "Unchanged Core",
      UNCHANGED_COLOR_RGBA,
  )

  return {
      "label_a": eff_a,
      "label_b": eff_b,
      "added_nodes": added_nodes,
      "removed_nodes": removed_nodes,
      "unchanged_nodes": unchanged_nodes,
      "added_volume_mm3": round(
          float(diff_result.get("added_volume_mm3") or 0.0), 4
      ),
      "removed_volume_mm3": round(
          float(diff_result.get("removed_volume_mm3") or 0.0), 4
      ),
      "unchanged_volume_mm3": round(
          float(diff_result.get("unchanged_volume_mm3") or 0.0), 4
      ),
      "diff_summary": str(diff_result.get("diff_summary") or ""),
  }
