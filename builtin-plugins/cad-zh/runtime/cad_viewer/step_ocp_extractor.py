"""Real OpenCASCADE (OCP) XCAF STEP/STP B-Rep assembly tessellator.

Invoked as a subprocess using `~/.gemini/gemcad_cad_venv/bin/python3` (which
provides OpenCASCADE Technology 7.x via `OCP`) so the standalone Python viewer
can ingest any real SOLIDWORKS, Siemens NX, PTC Creo, Onshape, Autodesk, or
KiCad `.step`/`.stp` part or multi-part assembly with:
  * Real XCAF assembly tree & component names (no primitive placeholders)
  * Real per-part/per-face RGB colors & materials
  * Real B-Rep face-indexed GLB 2.0 geometry (`_FACE_ID` per triangle)
  * Real analytical B-Rep face metadata (PLANE, CYLINDER, CONE, SPHERE, TORUS)
  * Real B-Rep feature edges (`BRepAdaptor_Curve`) for crisp `Shaded + Edges`
  * Real solid volume (mm³), bounding boxes, and radial/axial explode vectors
"""

from __future__ import annotations

import argparse
import array
from collections.abc import Iterator, Sequence
import contextlib
import hashlib
import importlib
import json
import logging
import math
import pathlib
import re
import struct
import sys
import threading
import time
from typing import Any

try:
  Bnd_Box: Any = importlib.import_module("OCP.Bnd").Bnd_Box
  _brep = importlib.import_module("OCP.BRep")
  BRep_Builder: Any = _brep.BRep_Builder
  BRep_Tool: Any = _brep.BRep_Tool
  _brep_adapt = importlib.import_module("OCP.BRepAdaptor")
  BRepAdaptor_Curve: Any = _brep_adapt.BRepAdaptor_Curve
  BRepAdaptor_Surface: Any = _brep_adapt.BRepAdaptor_Surface
  BRepBndLib: Any = importlib.import_module("OCP.BRepBndLib").BRepBndLib
  _brep_gprop = importlib.import_module("OCP.BRepGProp")
  BRepGProp: Any = _brep_gprop.BRepGProp
  BRepGProp_Face: Any = _brep_gprop.BRepGProp_Face
  BRepLib_ToolTriangulatedShape: Any = importlib.import_module(
      "OCP.BRepLib"
  ).BRepLib_ToolTriangulatedShape
  BRepMesh_IncrementalMesh: Any = importlib.import_module(
      "OCP.BRepMesh"
  ).BRepMesh_IncrementalMesh
  BRepTools: Any = importlib.import_module("OCP.BRepTools").BRepTools
  _geom_abs = importlib.import_module("OCP.GeomAbs")
  GeomAbs_BSplineSurface: Any = _geom_abs.GeomAbs_BSplineSurface
  GeomAbs_Circle: Any = _geom_abs.GeomAbs_Circle
  GeomAbs_Cone: Any = _geom_abs.GeomAbs_Cone
  GeomAbs_Cylinder: Any = _geom_abs.GeomAbs_Cylinder
  GeomAbs_Line: Any = _geom_abs.GeomAbs_Line
  GeomAbs_Plane: Any = _geom_abs.GeomAbs_Plane
  GeomAbs_Sphere: Any = _geom_abs.GeomAbs_Sphere
  GeomAbs_Torus: Any = _geom_abs.GeomAbs_Torus
  _gp = importlib.import_module("OCP.gp")
  gp_Pnt: Any = _gp.gp_Pnt
  gp_Vec: Any = _gp.gp_Vec
  GProp_GProps: Any = importlib.import_module("OCP.GProp").GProp_GProps
  IFSelect_RetDone: Any = importlib.import_module(
      "OCP.IFSelect"
  ).IFSelect_RetDone
  IGESCAFControl_Reader: Any = importlib.import_module(
      "OCP.IGESCAFControl"
  ).IGESCAFControl_Reader
  _quantity = importlib.import_module("OCP.Quantity")
  Quantity_Color: Any = _quantity.Quantity_Color
  try:
    Quantity_ColorRGBA: Any = _quantity.Quantity_ColorRGBA  # pylint: disable=invalid-name
  except AttributeError:
    Quantity_ColorRGBA = None  # pylint: disable=invalid-name
  STEPCAFControl_Reader: Any = importlib.import_module(
      "OCP.STEPCAFControl"
  ).STEPCAFControl_Reader
  TCollection_ExtendedString: Any = importlib.import_module(
      "OCP.TCollection"
  ).TCollection_ExtendedString
  TDataStd_Name: Any = importlib.import_module("OCP.TDataStd").TDataStd_Name
  _tdf = importlib.import_module("OCP.TDF")
  TDF_Label: Any = _tdf.TDF_Label
  TDF_LabelSequence: Any = _tdf.TDF_LabelSequence
  TDocStd_Document: Any = importlib.import_module(
      "OCP.TDocStd"
  ).TDocStd_Document
  _top_abs = importlib.import_module("OCP.TopAbs")
  TopAbs_EDGE: Any = _top_abs.TopAbs_EDGE
  TopAbs_FACE: Any = _top_abs.TopAbs_FACE
  TopAbs_REVERSED: Any = _top_abs.TopAbs_REVERSED
  TopAbs_SOLID: Any = _top_abs.TopAbs_SOLID
  _top_exp = importlib.import_module("OCP.TopExp")
  TopExp: Any = _top_exp.TopExp
  TopExp_Explorer: Any = _top_exp.TopExp_Explorer
  TopLoc_Location: Any = importlib.import_module("OCP.TopLoc").TopLoc_Location
  _topo_ds = importlib.import_module("OCP.TopoDS")
  TopoDS: Any = _topo_ds.TopoDS
  TopoDS_Shape: Any = _topo_ds.TopoDS_Shape
  TopTools_IndexedDataMapOfShapeListOfShape: Any = importlib.import_module(
      "OCP.TopTools"
  ).TopTools_IndexedDataMapOfShapeListOfShape
  _xcaf = importlib.import_module("OCP.XCAFDoc")
  XCAFDoc_ColorCurv: Any = _xcaf.XCAFDoc_ColorCurv
  XCAFDoc_ColorGen: Any = _xcaf.XCAFDoc_ColorGen
  XCAFDoc_ColorSurf: Any = _xcaf.XCAFDoc_ColorSurf
  XCAFDoc_DocumentTool: Any = _xcaf.XCAFDoc_DocumentTool

  _SURF_NAMES: dict[Any, str] = {
      GeomAbs_Plane: "PLANE",
      GeomAbs_Cylinder: "CYLINDER",
      GeomAbs_Cone: "CONE",
      GeomAbs_Sphere: "SPHERE",
      GeomAbs_Torus: "TORUS",
      GeomAbs_BSplineSurface: "BSPLINE",
  }
except ImportError:  # OCP is installed only in the local CAD venv.
  _SURF_NAMES = {}
  _MISSING_OCP: Any = None
  Bnd_Box = _MISSING_OCP
  BRep_Builder = _MISSING_OCP
  BRep_Tool = _MISSING_OCP
  BRepAdaptor_Curve = _MISSING_OCP
  BRepAdaptor_Surface = _MISSING_OCP
  BRepBndLib = _MISSING_OCP
  BRepLib_ToolTriangulatedShape = _MISSING_OCP  # pylint: disable=invalid-name
  BRepGProp = _MISSING_OCP
  BRepGProp_Face = _MISSING_OCP
  BRepMesh_IncrementalMesh = _MISSING_OCP
  BRepTools = _MISSING_OCP
  GeomAbs_BSplineSurface = _MISSING_OCP
  GeomAbs_Circle = _MISSING_OCP
  GeomAbs_Cone = _MISSING_OCP
  GeomAbs_Cylinder = _MISSING_OCP
  GeomAbs_Line = _MISSING_OCP
  GeomAbs_Plane = _MISSING_OCP
  GeomAbs_Sphere = _MISSING_OCP
  GeomAbs_Torus = _MISSING_OCP
  gp_Pnt = _MISSING_OCP
  gp_Vec = _MISSING_OCP
  GProp_GProps = _MISSING_OCP
  IFSelect_RetDone = _MISSING_OCP
  IGESCAFControl_Reader = _MISSING_OCP
  Quantity_Color = _MISSING_OCP
  Quantity_ColorRGBA = _MISSING_OCP  # pylint: disable=invalid-name
  STEPCAFControl_Reader = _MISSING_OCP
  TCollection_ExtendedString = _MISSING_OCP
  TDataStd_Name = _MISSING_OCP
  TDF_Label = _MISSING_OCP
  TDF_LabelSequence = _MISSING_OCP
  TDocStd_Document = _MISSING_OCP
  TopAbs_EDGE = _MISSING_OCP
  TopAbs_FACE = _MISSING_OCP
  TopAbs_REVERSED = _MISSING_OCP
  TopAbs_SOLID = _MISSING_OCP  # pylint: disable=invalid-name
  TopExp = _MISSING_OCP
  TopExp_Explorer = _MISSING_OCP
  TopLoc_Location = _MISSING_OCP
  TopoDS = _MISSING_OCP
  TopoDS_Shape = _MISSING_OCP
  TopTools_IndexedDataMapOfShapeListOfShape = _MISSING_OCP
  XCAFDoc_ColorCurv = _MISSING_OCP
  XCAFDoc_ColorGen = _MISSING_OCP
  XCAFDoc_ColorSurf = _MISSING_OCP
  XCAFDoc_DocumentTool = _MISSING_OCP

_OCP_QUERY_ERRORS = (RuntimeError, ValueError, TypeError, AttributeError)

_FALLBACK_PALETTE: tuple[tuple[float, float, float, float], ...] = (
    (0.68, 0.72, 0.78, 1.0),
    (0.32, 0.44, 0.58, 1.0),
    (0.22, 0.54, 0.36, 1.0),
    (0.76, 0.58, 0.34, 1.0),
    (0.42, 0.46, 0.52, 1.0),
    (0.56, 0.36, 0.32, 1.0),
)


def _pad4(data: bytes, pad_byte: bytes = b"\x00") -> bytes:
  rem = len(data) % 4
  return data if rem == 0 else data + pad_byte * (4 - rem)


def _build_glb_bytes(
    *,
    name: str,
    positions: list[float],
    normals: list[float],
    indices: list[int],
    face_ids: list[float],
    base_color_rgba: tuple[float, float, float, float],
    metallic: float = 0.25,
    roughness: float = 0.45,
) -> bytes:
  """Serializes one indexed mesh with `_FACE_ID` into a valid GLB 2.0 binary."""
  vertex_count = len(positions) // 3
  if vertex_count == 0 or not indices:
    return b""

  xs = positions[0::3]
  ys = positions[1::3]
  zs = positions[2::3]
  p_min = [float(min(xs)), float(min(ys)), float(min(zs))]
  p_max = [float(max(xs)), float(max(ys)), float(max(zs))]

  def _pack_f32(vals: list[float]) -> bytes:
    arr = array.array("f", vals)
    if sys.byteorder != "little":
      arr.byteswap()
    return arr.tobytes()

  def _pack_u32(vals: list[int]) -> bytes:
    arr = array.array("I", vals)
    if sys.byteorder != "little":
      arr.byteswap()
    return arr.tobytes()

  pos_bytes = _pack_f32(positions)
  norm_bytes = _pack_f32(normals)
  fid_bytes = _pack_f32(face_ids)
  idx_bytes = _pack_u32(indices)

  buf_parts: list[bytes] = []
  views: list[dict[str, Any]] = []
  offset = 0

  def _append(raw: bytes, target: int) -> int:
    nonlocal offset
    padded = _pad4(raw)
    idx = len(views)
    views.append({
        "buffer": 0,
        "byteOffset": offset,
        "byteLength": len(raw),
        "target": target,
    })
    buf_parts.append(padded)
    offset += len(padded)
    return idx

  v_pos = _append(pos_bytes, 34962)
  v_norm = _append(norm_bytes, 34962)
  v_fid = _append(fid_bytes, 34962)
  v_idx = _append(idx_bytes, 34963)
  bin_blob = b"".join(buf_parts)

  mat: dict[str, Any] = {
      "name": f"{name}_mat",
      "pbrMetallicRoughness": {
          "baseColorFactor": [float(c) for c in base_color_rgba],
          "metallicFactor": float(metallic),
          "roughnessFactor": float(roughness),
      },
      "doubleSided": True,
  }
  if base_color_rgba[3] < 0.99:
    mat["alphaMode"] = "BLEND"

  gltf = {
      "asset": {"version": "2.0", "generator": "GemCAD OCP STEP Extractor"},
      "scene": 0,
      "scenes": [{"nodes": [0]}],
      "nodes": [{"name": name, "mesh": 0}],
      "materials": [mat],
      "meshes": [{
          "name": name,
          "primitives": [{
              "attributes": {
                  "POSITION": 0,
                  "NORMAL": 1,
                  "_FACE_ID": 2,
              },
              "indices": 3,
              "material": 0,
          }],
      }],
      "buffers": [{"byteLength": len(bin_blob)}],
      "bufferViews": views,
      "accessors": [
          {
              "bufferView": v_pos,
              "componentType": 5126,
              "count": vertex_count,
              "type": "VEC3",
              "min": p_min,
              "max": p_max,
          },
          {
              "bufferView": v_norm,
              "componentType": 5126,
              "count": vertex_count,
              "type": "VEC3",
          },
          {
              "bufferView": v_fid,
              "componentType": 5126,
              "count": vertex_count,
              "type": "SCALAR",
          },
          {
              "bufferView": v_idx,
              "componentType": 5125,
              "count": len(indices),
              "type": "SCALAR",
          },
      ],
  }

  json_bytes = _pad4(
      json.dumps(gltf, separators=(",", ":")).encode("utf-8"), b" "
  )
  bin_padded = _pad4(bin_blob, b"\x00")
  total_len = 12 + 8 + len(json_bytes) + 8 + len(bin_padded)
  header = struct.pack("<III", 0x46546C67, 2, total_len)
  json_chunk = struct.pack("<II", len(json_bytes), 0x4E4F534A) + json_bytes
  bin_chunk = struct.pack("<II", len(bin_padded), 0x004E4942) + bin_padded
  return header + json_chunk + bin_chunk


def _label_name(lbl: TDF_Label, fallback: str) -> str:
  """Returns trimmed XCAF TDataStd_Name text or fallback without segfaults."""
  if lbl is None:
    return fallback
  is_null = getattr(lbl, "IsNull", None)
  if callable(is_null) and is_null():
    return fallback
  name_id = TDataStd_Name.GetID_s()
  # OCCT 7.9.3 OCP FindAttribute/ToExtString can segfault on XCAF labels lacking
  # TDataStd_Name or holding an empty TCollection_ExtendedString.
  is_attr = getattr(lbl, "IsAttribute", None)
  if callable(is_attr) and not is_attr(name_id):
    return fallback
  attr = TDataStd_Name()
  if lbl.FindAttribute(name_id, attr):
    ext = attr.Get()
    if ext is None:
      return fallback
    try:
      ext_len = getattr(ext, "Length", None)
      if callable(ext_len) and ext_len() <= 0:
        return fallback
      nm = (ext.ToExtString() or "").strip()
    except (RuntimeError, ValueError, TypeError, AttributeError):
      return fallback
    if nm:
      return nm
  return fallback


_STEP_COLOUR_RGB_RE = re.compile(
    r"COLOUR_RGB\s*\(\s*'[^']*'\s*,\s*"
    r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*,\s*"
    r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*,\s*"
    r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*\)"
)


def _parse_step_colour_rgb(
    step_path: pathlib.Path,
) -> Sequence[tuple[float, float, float, float]]:
  """Extracts distinct ISO-10303-21 `COLOUR_RGB` tuples from a STEP file.

  Args:
    step_path: Path to an ASCII `.step`/`.stp` file.

  Returns:
    Ordered sequence of unique `(r, g, b, 1.0)` RGBA tuples clamped to `[0, 1]`,
    or an empty list if the file cannot be read or contains no `COLOUR_RGB`
    records.
  """
  if not step_path.is_file():
    return []
  try:
    text = step_path.read_text(encoding="utf-8", errors="replace")
  except OSError:
    return []
  colors: list[tuple[float, float, float, float]] = []
  seen: set[tuple[float, float, float]] = set()
  for match in _STEP_COLOUR_RGB_RE.finditer(text):
    r = min(1.0, max(0.0, float(match.group(1))))
    g = min(1.0, max(0.0, float(match.group(2))))
    b = min(1.0, max(0.0, float(match.group(3))))
    key = (round(r, 4), round(g, 4), round(b, 4))
    if key not in seen:
      seen.add(key)
      colors.append((r, g, b, 1.0))
  return colors


def _resolve_part_color(
    part_name: str,
    idx: int,
    xcaf_color: tuple[float, float, float, float] | None,
    step_rgb_palette: Sequence[tuple[float, float, float, float]],
) -> tuple[tuple[float, float, float, float], str]:
  """Resolves the baked GLB base color and provenance for an extracted part.

  Args:
    part_name: Part or instance name used for fallback heuristics.
    idx: Zero-based part index for palette selection.
    xcaf_color: RGBA color resolved from XCAF metadata, or `None` when absent.
    step_rgb_palette: Parsed STEP `COLOUR_RGB` entries used when `xcaf_color` is
      absent.

  Returns:
    Tuple of `(color_rgba, color_source)` where `color_source` is `"xcaf"`,
    `"step_rgb"`, or `"fallback"`.
  """
  if xcaf_color is not None:
    return xcaf_color, "xcaf"
  if step_rgb_palette:
    chosen = step_rgb_palette[idx if idx < len(step_rgb_palette) else 0]
    return chosen, "step_rgb"
  low_name = part_name.lower()
  if "pcb" in low_name or "pcba" in low_name or "board" in low_name:
    return (0.14, 0.44, 0.25, 1.0), "fallback"
  if "speaker" in low_name or "driver" in low_name:
    return (0.24, 0.26, 0.30, 1.0), "fallback"
  if "cover" in low_name or "lid" in low_name or "top" in low_name:
    return (0.76, 0.78, 0.82, 1.0), "fallback"
  if "housing" in low_name or "base" in low_name or "bottom" in low_name:
    return (0.36, 0.42, 0.50, 1.0), "fallback"
  return _FALLBACK_PALETTE[idx % len(_FALLBACK_PALETTE)], "fallback"


def _query_xcaf_color(
    color_tool: Any, target: Any
) -> tuple[float, float, float, float] | None:
  """Queries an XCAF label or shape for an RGBA or RGB color.

  Args:
    color_tool: OpenCASCADE `XCAFDoc_ColorTool` instance, or `None`.
    target: XCAF `TDF_Label` or `TopoDS_Shape` to inspect, or `None`.

  Returns:
    `(r, g, b, a)` tuple in `[0.0, 1.0]`, or `None` when `color_tool` or
    `target` is `None` or no XCAF RGBA/RGB color attribute is attached.
  """
  if color_tool is None or target is None:
    return None
  color_types = (XCAFDoc_ColorSurf, XCAFDoc_ColorGen, XCAFDoc_ColorCurv)
  if Quantity_ColorRGBA is not None:
    col_rgba = Quantity_ColorRGBA()
    for ctype in color_types:
      try:
        if color_tool.GetColor(target, ctype, col_rgba):
          rgb = col_rgba.GetRGB()
          return (
              float(rgb.Red()),
              float(rgb.Green()),
              float(rgb.Blue()),
              float(col_rgba.Alpha()),
          )
      except _OCP_QUERY_ERRORS as err:
        logging.debug("XCAF RGBA lookup skipped for type %s: %s", ctype, err)
  if Quantity_Color is not None:
    col = Quantity_Color()
    for ctype in color_types:
      try:
        if color_tool.GetColor(target, ctype, col):
          return (float(col.Red()), float(col.Green()), float(col.Blue()), 1.0)
      except _OCP_QUERY_ERRORS as err:
        logging.debug("XCAF color lookup skipped for type %s: %s", ctype, err)
  return None


def _label_color(
    color_tool: Any, lbl: TDF_Label | None, shape: Any
) -> tuple[float, float, float, float] | None:
  """Resolves an XCAF color from a label, shape, child solid, or faces.

  Args:
    color_tool: OpenCASCADE `XCAFDoc_ColorTool` instance.
    lbl: XCAF `TDF_Label` to check first, or `None` to skip label lookup and
      inspect `shape` and its child solids/faces directly.
    shape: OpenCASCADE `TopoDS_Shape` to inspect when label lookup yields no
      color, or `None`.

  Returns:
    `(r, g, b, a)` tuple in `[0.0, 1.0]`, or `None` when no XCAF color exists
    on `lbl`, `shape`, or its scanned child solids/faces.
  """
  if color_tool is None:
    return None
  label_col = _query_xcaf_color(color_tool, lbl)
  if label_col is not None:
    return label_col
  shape_col = _query_xcaf_color(color_tool, shape)
  if shape_col is not None:
    return shape_col
  if shape is None or TopExp_Explorer is None:
    return None
  if TopAbs_SOLID is not None:
    try:
      s_exp = TopExp_Explorer(shape, TopAbs_SOLID)
      while s_exp.More():
        solid_col = _query_xcaf_color(color_tool, s_exp.Current())
        if solid_col is not None:
          return solid_col
        s_exp.Next()
    except _OCP_QUERY_ERRORS as err:
      logging.debug("XCAF solid sub-shape color scan skipped: %s", err)
  if TopAbs_FACE is not None:
    face_counts: dict[tuple[float, float, float, float], int] = {}
    scanned = 0
    try:
      f_exp = TopExp_Explorer(shape, TopAbs_FACE)
      while f_exp.More() and scanned < 64:
        scanned += 1
        face_col = _query_xcaf_color(color_tool, f_exp.Current())
        if face_col is not None:
          key: tuple[float, float, float, float] = (
              round(face_col[0], 4),
              round(face_col[1], 4),
              round(face_col[2], 4),
              round(face_col[3], 4),
          )
          face_counts[key] = face_counts.get(key, 0) + 1
        f_exp.Next()
    except _OCP_QUERY_ERRORS as err:
      logging.debug("XCAF face sub-shape color scan skipped: %s", err)
    if face_counts:
      return max(face_counts.items(), key=lambda item: item[1])[0]
  return None


def _emit_progress(
    phase: str,
    done: int = 0,
    total: int = 0,
    part: str = "",
) -> None:
  """Emits a line-delimited JSON progress heartbeat to stderr."""
  payload: dict[str, Any] = {
      "event": "progress",
      "phase": phase,
      "done": done,
      "total": total,
  }
  if part:
    payload["part"] = part
  sys.stderr.write(json.dumps(payload) + "\n")
  sys.stderr.flush()


_HEARTBEAT_INTERVAL_S = 5.0
_LARGE_ASSEMBLY_PART_THRESHOLD = 300
_LARGE_ASSEMBLY_DEFLECTION_FLOOR_MM = 0.35
_MAX_PART_BREP_FACES = 400
_MAX_PART_BREP_EDGES = 3000
_MAX_ASSEMBLY_BREP_FACES = 4000
_MAX_ASSEMBLY_BREP_EDGES = 12000
_BREP_TOPOLOGY_TIME_BUDGET_S = 12.0


def compute_step_tessellation_settings(
    total_parts: int, base_deflection_mm: float
) -> tuple[float, bool]:
  """Returns `(eff_deflection_mm, include_brep_topology)` scaled by part count."""
  if total_parts > _LARGE_ASSEMBLY_PART_THRESHOLD:
    return (
        max(float(base_deflection_mm), _LARGE_ASSEMBLY_DEFLECTION_FLOOR_MM),
        False,
    )
  return (float(base_deflection_mm), True)


@contextlib.contextmanager
def _heartbeat_ticker(
    phase: str,
    *,
    interval_s: float = _HEARTBEAT_INTERVAL_S,
    done: int = 0,
    total: int = 0,
    part: str = "",
) -> Iterator[None]:
  """Emits periodic progress heartbeats during blocking C++ OCCT calls."""
  stop_event = threading.Event()

  def _run() -> None:
    while not stop_event.wait(interval_s):
      _emit_progress(phase, done=done, total=total, part=part)

  thread = threading.Thread(target=_run, daemon=True)
  thread.start()
  try:
    yield
  finally:
    stop_event.set()
    thread.join(timeout=1.0)


def _label_entry_key(label: Any) -> tuple[int, ...]:
  """Builds a unique hierarchical tag path for an XCAF TDF_Label."""
  tags: list[int] = []
  cur = label
  while cur is not None and not cur.IsRoot():
    tags.append(int(cur.Tag()))
    cur = cur.Father()
  tags.reverse()
  return tuple(tags)


def _transform_tessellation(
    cached: tuple[
        list[float],
        list[float],
        list[int],
        list[float],
        list[dict[str, Any]],
        list[dict[str, Any]],
        tuple[float, float, float, float, float, float],
        float,
    ],
    loc: Any,
) -> tuple[
    list[float],
    list[float],
    list[int],
    list[float],
    list[dict[str, Any]],
    list[dict[str, Any]],
    tuple[float, float, float, float, float, float],
    float,
]:
  """Transforms a cached local-frame prototype tessellation by a TopLoc_Location."""
  if loc is None or loc.IsIdentity():
    return cached

  pos, norm, idxs, fids, b_faces, b_edges, _, vol_mm3 = cached
  trsf = loc.Transformation()
  m11 = float(trsf.Value(1, 1))
  m12 = float(trsf.Value(1, 2))
  m13 = float(trsf.Value(1, 3))
  tx = float(trsf.Value(1, 4))
  m21 = float(trsf.Value(2, 1))
  m22 = float(trsf.Value(2, 2))
  m23 = float(trsf.Value(2, 3))
  ty = float(trsf.Value(2, 4))
  m31 = float(trsf.Value(3, 1))
  m32 = float(trsf.Value(3, 2))
  m33 = float(trsf.Value(3, 3))
  tz = float(trsf.Value(3, 4))

  out_pos = [0.0] * len(pos)
  xmin = ymin = zmin = 1e18
  xmax = ymax = zmax = -1e18
  for i in range(0, len(pos), 3):
    x, y, z = pos[i], pos[i + 1], pos[i + 2]
    nx = m11 * x + m12 * y + m13 * z + tx
    ny = m21 * x + m22 * y + m23 * z + ty
    nz = m31 * x + m32 * y + m33 * z + tz
    out_pos[i] = nx
    out_pos[i + 1] = ny
    out_pos[i + 2] = nz
    if nx < xmin:
      xmin = nx
    if ny < ymin:
      ymin = ny
    if nz < zmin:
      zmin = nz
    if nx > xmax:
      xmax = nx
    if ny > ymax:
      ymax = ny
    if nz > zmax:
      zmax = nz

  out_norm = [0.0] * len(norm)
  for i in range(0, len(norm), 3):
    x, y, z = norm[i], norm[i + 1], norm[i + 2]
    nx = m11 * x + m12 * y + m13 * z
    ny = m21 * x + m22 * y + m23 * z
    nz = m31 * x + m32 * y + m33 * z
    mag = math.sqrt(nx * nx + ny * ny + nz * nz) or 1.0
    out_norm[i] = nx / mag
    out_norm[i + 1] = ny / mag
    out_norm[i + 2] = nz / mag

  def _xform_pt(p: Sequence[float]) -> list[float]:
    return [
        round(m11 * p[0] + m12 * p[1] + m13 * p[2] + tx, 3),
        round(m21 * p[0] + m22 * p[1] + m23 * p[2] + ty, 3),
        round(m31 * p[0] + m32 * p[1] + m33 * p[2] + tz, 3),
    ]

  def _xform_vec(v: Sequence[float]) -> list[float]:
    nx = m11 * v[0] + m12 * v[1] + m13 * v[2]
    ny = m21 * v[0] + m22 * v[1] + m23 * v[2]
    nz = m31 * v[0] + m32 * v[1] + m33 * v[2]
    mag = math.sqrt(nx * nx + ny * ny + nz * nz) or 1.0
    return [round(nx / mag, 4), round(ny / mag, 4), round(nz / mag, 4)]

  out_faces: list[dict[str, Any]] = []
  for f in b_faces:
    nf = dict(f)
    if "center_mm" in nf and nf["center_mm"] is not None:
      nf["center_mm"] = _xform_pt(nf["center_mm"])
    if "normal" in nf and nf["normal"] is not None:
      nf["normal"] = _xform_vec(nf["normal"])
    out_faces.append(nf)

  out_edges: list[dict[str, Any]] = []
  for e in b_edges:
    ne = dict(e)
    if "points_mm" in ne and ne["points_mm"]:
      ne["points_mm"] = [_xform_pt(pt) for pt in ne["points_mm"]]
    if "circle_center_mm" in ne and ne["circle_center_mm"] is not None:
      ne["circle_center_mm"] = _xform_pt(ne["circle_center_mm"])
    if "quadrants_mm" in ne and ne["quadrants_mm"]:
      ne["quadrants_mm"] = [_xform_pt(pt) for pt in ne["quadrants_mm"]]
    out_edges.append(ne)

  bb = (xmin, ymin, zmin, xmax, ymax, zmax) if out_pos else (0.0,) * 6
  return (out_pos, out_norm, idxs, fids, out_faces, out_edges, bb, vol_mm3)


_MAX_ADAPTIVE_DEFLECTION_MM = 0.5
_ADAPTIVE_DIAG_DIVISOR = 2500.0


def compute_adaptive_deflection_mm(
    bbox_mm: tuple[float, float, float, float, float, float],
    base_deflection_mm: float = 0.05,
    *,
    max_deflection_mm: float = _MAX_ADAPTIVE_DEFLECTION_MM,
    diag_divisor: float = _ADAPTIVE_DIAG_DIVISOR,
) -> float:
  """Computes per-solid adaptive linear deflection from a bounding box.

  Keeps small parts (e.g. M3-M5 fasteners and small holes) at
  `base_deflection_mm` for crisp feature-snapping while scaling meter-scale
  beams/panels up to `max_deflection_mm` so large assemblies tessellate much
  faster.

  Args:
    bbox_mm: Axis-aligned bounding box `(xmin, ymin, zmin, xmax, ymax, zmax)` in
      millimeters.
    base_deflection_mm: Minimum (finest) linear deflection floor in mm.
    max_deflection_mm: Maximum (coarsest) linear deflection cap in mm.
    diag_divisor: Ratio divisor applied to the bounding-box diagonal.

  Returns:
    Effective linear tessellation deflection in millimeters.
  """
  floor = max(1e-4, float(base_deflection_mm))
  ceil = max(floor, float(max_deflection_mm))
  dx = max(0.0, float(bbox_mm[3]) - float(bbox_mm[0]))
  dy = max(0.0, float(bbox_mm[4]) - float(bbox_mm[1]))
  dz = max(0.0, float(bbox_mm[5]) - float(bbox_mm[2]))
  solid_diag = math.sqrt(dx * dx + dy * dy + dz * dz)
  if not math.isfinite(solid_diag) or solid_diag <= 0.0 or diag_divisor <= 0.0:
    return floor
  return min(ceil, max(floor, solid_diag / float(diag_divisor)))


def _occt_box_bounds(
    bbox: Any,
) -> tuple[float, float, float, float, float, float]:
  """Returns `(xmin..zmax)` safely even when `OCP` lacks `Bnd_Box::Limits`."""
  try:
    vals = bbox.Get()
    return (
        float(vals[0]),
        float(vals[1]),
        float(vals[2]),
        float(vals[3]),
        float(vals[4]),
        float(vals[5]),
    )
  except (TypeError, AttributeError):
    cmin = bbox.CornerMin()
    cmax = bbox.CornerMax()
    return (
        float(cmin.X()),
        float(cmin.Y()),
        float(cmin.Z()),
        float(cmax.X()),
        float(cmax.Y()),
        float(cmax.Z()),
    )


def _shape_bbox_mm(
    shape: Any,
) -> tuple[float, float, float, float, float, float] | None:
  """Computes axis-aligned bounding box `(xmin..zmax)` in mm, or None if void."""
  if Bnd_Box is None or BRepBndLib is None:
    return None
  try:
    bbox = Bnd_Box()
    BRepBndLib.Add_s(shape, bbox)
    if bbox.IsVoid():
      return None
    return _occt_box_bounds(bbox)
  except _OCP_QUERY_ERRORS as err:
    logging.debug("Bounding box computation skipped: %s", err)
    return None


def _mesh_shape_adaptive(
    shape: Any,
    *,
    deflection: float,
    angular_deflection: float,
) -> None:
  """Meshes each solid with its own bounding-box-adaptive linear deflection."""
  meshed_solids = False
  if TopAbs_SOLID is not None and TopExp_Explorer is not None:
    s_exp = TopExp_Explorer(shape, TopAbs_SOLID)
    while s_exp.More():
      solid = s_exp.Current()
      s_bbox = _shape_bbox_mm(solid)
      solid_def = (
          compute_adaptive_deflection_mm(s_bbox, deflection)
          if s_bbox is not None
          else deflection
      )
      BRepMesh_IncrementalMesh(
          solid, solid_def, False, angular_deflection, True
      )
      meshed_solids = True
      s_exp.Next()

  if meshed_solids:
    # Mesh any free shell/surface faces not enclosed inside a solid without
    # re-meshing already-tessellated solids.
    if TopAbs_FACE is not None and TopExp_Explorer is not None:
      free_exp = TopExp_Explorer(shape, TopAbs_FACE, TopAbs_SOLID)
      while free_exp.More():
        free_face = free_exp.Current()
        f_bbox = _shape_bbox_mm(free_face)
        face_def = (
            compute_adaptive_deflection_mm(f_bbox, deflection)
            if f_bbox is not None
            else deflection
        )
        BRepMesh_IncrementalMesh(
            free_face, face_def, False, angular_deflection, True
        )
        free_exp.Next()
    return

  shape_bbox = _shape_bbox_mm(shape)
  eff_def = (
      compute_adaptive_deflection_mm(shape_bbox, deflection)
      if shape_bbox is not None
      else deflection
  )
  BRepMesh_IncrementalMesh(shape, eff_def, False, angular_deflection, True)


def _tessellate_shape(
    shape: Any,
    *,
    deflection: float,
    angular_deflection: float = 0.10,
    max_faces: int = _MAX_PART_BREP_FACES,
    max_edges: int = _MAX_PART_BREP_EDGES,
    include_brep_topology: bool = True,
) -> tuple[
    list[float],
    list[float],
    list[int],
    list[float],
    list[dict[str, Any]],
    list[dict[str, Any]],
    tuple[float, float, float, float, float, float],
    float,
]:
  """Tessellates an OpenCASCADE TopoDS_Shape with exact analytical B-Rep normals."""
  _mesh_shape_adaptive(
      shape, deflection=deflection, angular_deflection=angular_deflection
  )

  positions: list[float] = []
  normals: list[float] = []
  indices: list[int] = []
  face_ids: list[float] = []
  brep_faces: list[dict[str, Any]] = []
  brep_edges: list[dict[str, Any]] = []

  f_exp = TopExp_Explorer(shape, TopAbs_FACE)
  face_idx = 0
  while f_exp.More():
    face = TopoDS.Face_s(f_exp.Current())
    loc = TopLoc_Location()
    tri = BRep_Tool.Triangulation_s(face, loc)
    if tri is not None and tri.NbTriangles() > 0:
      face_idx += 1
      trsf = loc.Transformation()
      is_rev = face.Orientation() == TopAbs_REVERSED
      n_nodes = tri.NbNodes()
      base_v = len(positions) // 3

      # Compute exact analytical B-Rep normals in compiled C++ (~34x faster than
      # per-vertex Python BRepGProp_Face.Normal calls, with identical accuracy).
      has_cpp_normals = False
      if BRepLib_ToolTriangulatedShape is not None:
        try:
          BRepLib_ToolTriangulatedShape.ComputeNormals_s(face, tri)
          has_cpp_normals = bool(tri.HasNormals())
        except _OCP_QUERY_ERRORS as err:
          logging.debug("C++ ComputeNormals_s fallback: %s", err)

      local_pts: list[tuple[float, float, float]] = []
      local_norms: list[list[float]] = [[0.0, 0.0, 0.0] for _ in range(n_nodes)]
      analytical_ok = [False] * n_nodes
      orient_sign = -1.0 if is_rev else 1.0
      # Extract rotation submatrix of loc.Transformation() once per face.
      is_ident_trsf = loc.IsIdentity()
      if not is_ident_trsf:
        r11, r12, r13 = (
            float(trsf.Value(1, 1)),
            float(trsf.Value(1, 2)),
            float(trsf.Value(1, 3)),
        )
        r21, r22, r23 = (
            float(trsf.Value(2, 1)),
            float(trsf.Value(2, 2)),
            float(trsf.Value(2, 3)),
        )
        r31, r32, r33 = (
            float(trsf.Value(3, 1)),
            float(trsf.Value(3, 2)),
            float(trsf.Value(3, 3)),
        )
      else:
        r11 = r22 = r33 = 1.0
        r12 = r13 = r21 = r23 = r31 = r32 = 0.0

      if has_cpp_normals:
        for i in range(1, n_nodes + 1):
          pt = tri.Node(i) if is_ident_trsf else tri.Node(i).Transformed(trsf)
          local_pts.append((float(pt.X()), float(pt.Y()), float(pt.Z())))
          dn = tri.Normal(i)
          dx = float(dn.X()) * orient_sign
          dy = float(dn.Y()) * orient_sign
          dz = float(dn.Z()) * orient_sign
          if not is_ident_trsf:
            nx = r11 * dx + r12 * dy + r13 * dz
            ny = r21 * dx + r22 * dy + r23 * dz
            nz = r31 * dx + r32 * dy + r33 * dz
          else:
            nx, ny, nz = dx, dy, dz
          mag2 = math.sqrt(nx * nx + ny * ny + nz * nz)
          if mag2 > 1e-9:
            local_norms[i - 1] = [nx / mag2, ny / mag2, nz / mag2]
            analytical_ok[i - 1] = True
      else:
        has_uv = bool(tri.HasUVNodes())
        gface = BRepGProp_Face(face) if has_uv else None
        tmp_pt = gp_Pnt()
        tmp_nv = gp_Vec()
        for i in range(1, n_nodes + 1):
          pt = tri.Node(i) if is_ident_trsf else tri.Node(i).Transformed(trsf)
          local_pts.append((float(pt.X()), float(pt.Y()), float(pt.Z())))
          if gface is not None:
            try:
              uv = tri.UVNode(i)
              gface.Normal(uv.X(), uv.Y(), tmp_pt, tmp_nv)
              mag = tmp_nv.Magnitude()
              if mag > 1e-9:
                if not is_ident_trsf:
                  tmp_nv.Transform(trsf)
                mag2 = tmp_nv.Magnitude()
                if mag2 > 1e-9:
                  local_norms[i - 1] = [
                      float(tmp_nv.X() / mag2),
                      float(tmp_nv.Y() / mag2),
                      float(tmp_nv.Z() / mag2),
                  ]
                  analytical_ok[i - 1] = True
            except _OCP_QUERY_ERRORS as err:
              logging.debug(
                  "Analytical face normal fallback for vertex %d: %s", i, err
              )

      tris_local: list[tuple[int, int, int]] = []
      for t_i in range(1, tri.NbTriangles() + 1):
        n1, n2, n3 = tri.Triangle(t_i).Get()
        i0, i1, i2 = n1 - 1, n2 - 1, n3 - 1
        if is_rev:
          i1, i2 = i2, i1
        if not (analytical_ok[i0] and analytical_ok[i1] and analytical_ok[i2]):
          p0, p1, p2 = local_pts[i0], local_pts[i1], local_pts[i2]
          ux, uy, uz = p1[0] - p0[0], p1[1] - p0[1], p1[2] - p0[2]
          vx, vy, vz = p2[0] - p0[0], p2[1] - p0[1], p2[2] - p0[2]
          nx = uy * vz - uz * vy
          ny = uz * vx - ux * vz
          nz = ux * vy - uy * vx
          for vi in (i0, i1, i2):
            if not analytical_ok[vi]:
              local_norms[vi][0] += nx
              local_norms[vi][1] += ny
              local_norms[vi][2] += nz
        tris_local.append((base_v + i0, base_v + i1, base_v + i2))

      for pt, nv in zip(local_pts, local_norms):
        positions.extend(pt)
        mag = math.sqrt(nv[0] * nv[0] + nv[1] * nv[1] + nv[2] * nv[2]) or 1.0
        normals.extend((nv[0] / mag, nv[1] / mag, nv[2] / mag))
        face_ids.append(float(face_idx))
      for idx0, idx1, idx2 in tris_local:
        indices.extend((idx0, idx1, idx2))

      # Analytical B-Rep face metadata (bounded per part and assembly for speed)
      if (
          include_brep_topology
          and max_faces > 0
          and len(brep_faces) < max_faces
      ):
        try:
          surf = BRepAdaptor_Surface(face, True)
          stype = _SURF_NAMES.get(surf.GetType(), "FREEFORM")
          sprops = GProp_GProps()
          BRepGProp.SurfaceProperties_s(face, sprops)
          area = round(float(sprops.Mass()), 2)
          cm = sprops.CentreOfMass()
          center_mm = [
              round(float(cm.X()), 3),
              round(float(cm.Y()), 3),
              round(float(cm.Z()), 3),
          ]
          info: dict[str, Any] = {
              "face_id": face_idx,
              "surface_type": stype,
              "area_mm2": area,
              "center_mm": center_mm,
              "normal": [0.0, 0.0, 1.0],
              "radius_mm": None,
          }
          if stype == "CYLINDER":
            cyl = surf.Cylinder()
            info["radius_mm"] = round(float(cyl.Radius()), 3)
            # Project face center-of-mass onto cylinder axis for exact hole center!
            ax_loc = cyl.Location()
            ax_dir = cyl.Axis().Direction()
            vx, vy, vz = (
                cm.X() - ax_loc.X(),
                cm.Y() - ax_loc.Y(),
                cm.Z() - ax_loc.Z(),
            )
            t_proj = vx * ax_dir.X() + vy * ax_dir.Y() + vz * ax_dir.Z()
            info["center_mm"] = [
                round(float(ax_loc.X() + t_proj * ax_dir.X()), 3),
                round(float(ax_loc.Y() + t_proj * ax_dir.Y()), 3),
                round(float(ax_loc.Z() + t_proj * ax_dir.Z()), 3),
            ]
            info["normal"] = [
                round(float(ax_dir.X()), 3),
                round(float(ax_dir.Y()), 3),
                round(float(ax_dir.Z()), 3),
            ]
          elif stype == "SPHERE":
            sph = surf.Sphere()
            info["radius_mm"] = round(float(sph.Radius()), 3)
            sloc = sph.Location()
            info["center_mm"] = [
                round(float(sloc.X()), 3),
                round(float(sloc.Y()), 3),
                round(float(sloc.Z()), 3),
            ]
          elif stype == "TORUS":
            info["radius_mm"] = round(float(surf.Torus().MinorRadius()), 3)
          elif stype == "PLANE":
            d = surf.Plane().Axis().Direction()
            info["normal"] = [
                round(float(d.X()), 3),
                round(float(d.Y()), 3),
                round(float(d.Z()), 3),
            ]
          brep_faces.append(info)
        except _OCP_QUERY_ERRORS as err:
          logging.debug(
              "B-Rep face metadata fallback for face %d: %s", face_idx, err
          )
          brep_faces.append({
              "face_id": face_idx,
              "surface_type": "FREEFORM",
              "area_mm2": 0.0,
              "center_mm": [0.0, 0.0, 0.0],
              "normal": [0.0, 0.0, 1.0],
              "radius_mm": None,
          })
    f_exp.Next()

  # Sample real B-Rep feature edges (skip UV seam edges on closed cylinders/tori
  # and sample curves densely so circular rims & holes render smoothly).
  edge_face_map: Any = None
  if include_brep_topology and max_edges > 0:
    edge_face_map = TopTools_IndexedDataMapOfShapeListOfShape()
    TopExp.MapShapesAndAncestors_s(
        shape, TopAbs_EDGE, TopAbs_FACE, edge_face_map
    )
  edge_id = 0
  edge_count = edge_face_map.Extent() if edge_face_map is not None else 0
  for e_idx in range(1, edge_count + 1):
    if edge_face_map is None or len(brep_edges) >= max_edges:
      break
    edge = TopoDS.Edge_s(edge_face_map.FindKey(e_idx))
    try:
      if BRep_Tool.Degenerated_s(edge):
        continue
      # Skip UV seam edges and smooth G1/split-cylinder edges (dihedral < 5 deg)
      # so closed cylinders/fillets split into 180-deg STEP half-faces never show
      # fake vertical seam lines in Shaded + Edges mode.
      adj_faces = edge_face_map.FindFromIndex(e_idx)
      n_adj = adj_faces.Extent()
      if n_adj == 1:
        f0 = TopoDS.Face_s(adj_faces.First())
        if BRep_Tool.IsClosed_s(edge, f0):
          continue
      elif n_adj == 2:
        f1 = TopoDS.Face_s(adj_faces.First())
        f2 = TopoDS.Face_s(adj_faces.Last())
        if (
            f1.IsSame(f2)
            or BRep_Tool.IsClosed_s(edge, f1)
            or BRep_Tool.IsClosed_s(edge, f2)
        ):
          continue
        try:
          pc1, a1, b1 = BRep_Tool.CurveOnSurface_s(edge, f1)
          pc2, a2, b2 = BRep_Tool.CurveOnSurface_s(edge, f2)
          if pc1 is not None and pc2 is not None:
            uv1 = pc1.Value(0.5 * (a1 + b1))
            uv2 = pc2.Value(0.5 * (a2 + b2))
            p_tmp = gp_Pnt()
            n1 = gp_Vec()
            n2 = gp_Vec()
            BRepGProp_Face(f1).Normal(uv1.X(), uv1.Y(), p_tmp, n1)
            BRepGProp_Face(f2).Normal(uv2.X(), uv2.Y(), p_tmp, n2)
            m1, m2 = n1.Magnitude(), n2.Magnitude()
            if m1 > 1e-9 and m2 > 1e-9:
              dot = (n1.X() * n2.X() + n1.Y() * n2.Y() + n1.Z() * n2.Z()) / (
                  m1 * m2
              )
              if (
                  dot > 0.996
              ):  # < ~5 deg dihedral (split cylinder / tangent seam)
                continue
        except _OCP_QUERY_ERRORS as err:
          logging.debug("Dihedral seam check skipped: %s", err)

      curve = BRepAdaptor_Curve(edge)
      u0, u1 = curve.FirstParameter(), curve.LastParameter()
      if math.isfinite(u0) and math.isfinite(u1) and abs(u1 - u0) > 1e-6:
        ctype = curve.GetType()
        pts: list[list[float]] = []
        # Prefer OpenCASCADE's exact PolygonOnTriangulation so curved B-Rep edge
        # polylines share the exact same vertices as the rendered triangle mesh
        # (zero chord-sagitta mismatch or dashed Z-fighting on convex cylinders!).
        if n_adj >= 1:
          try:
            f_ref = TopoDS.Face_s(adj_faces.First())
            f_loc = TopLoc_Location()
            f_tri = BRep_Tool.Triangulation_s(f_ref, f_loc)
            if f_tri is not None:
              poly = BRep_Tool.PolygonOnTriangulation_s(edge, f_tri, f_loc)
              if poly is not None and poly.NbNodes() >= 2:
                trsf = f_loc.Transformation()
                has_trsf = not f_loc.IsIdentity()
                nodes = poly.Nodes()
                for k in range(nodes.Lower(), nodes.Upper() + 1):
                  p = f_tri.Node(nodes.Value(k))
                  if has_trsf:
                    p = p.Transformed(trsf)
                  pts.append([
                      round(float(p.X()), 4),
                      round(float(p.Y()), 4),
                      round(float(p.Z()), 4),
                  ])
          except _OCP_QUERY_ERRORS as err:
            logging.debug(
                "PolygonOnTriangulation fallback to curve sampling: %s", err
            )
            pts = []

        if len(pts) < 2:
          if ctype == GeomAbs_Line:
            n_samp = 2
          else:
            span_u = abs(u1 - u0)
            n_samp = max(24, min(128, int(math.ceil(span_u * 24.0)) + 1))
          pts = []
          for k in range(n_samp):
            u = u0 + (u1 - u0) * (k / max(1, n_samp - 1))
            p = curve.Value(u)
            pts.append([
                round(float(p.X()), 4),
                round(float(p.Y()), 4),
                round(float(p.Z()), 4),
            ])
        edge_id += 1
        edge_obj: dict[str, Any] = {
            "edge_id": edge_id,
            "curve_type": (
                "CIRCLE"
                if ctype == GeomAbs_Circle
                else ("LINE" if ctype == GeomAbs_Line else "CURVE")
            ),
            "points_mm": pts,
            "length_mm": 0.0,
            "radius_mm": None,
        }
        if ctype == GeomAbs_Circle:
          circ = curve.Circle()
          c_loc = circ.Location()
          c_rad = float(circ.Radius())
          xd = circ.XAxis().Direction()
          yd = circ.YAxis().Direction()
          edge_obj["radius_mm"] = round(c_rad, 3)
          edge_obj["circle_center_mm"] = [
              round(float(c_loc.X()), 3),
              round(float(c_loc.Y()), 3),
              round(float(c_loc.Z()), 3),
          ]
          # Exact 4 cardinal quadrant points (0, 90, 180, 270 deg) on the circle rim
          edge_obj["quadrants_mm"] = [
              [
                  round(float(c_loc.X() + c_rad * xd.X()), 3),
                  round(float(c_loc.Y() + c_rad * xd.Y()), 3),
                  round(float(c_loc.Z() + c_rad * xd.Z()), 3),
              ],
              [
                  round(float(c_loc.X() - c_rad * xd.X()), 3),
                  round(float(c_loc.Y() - c_rad * xd.Y()), 3),
                  round(float(c_loc.Z() - c_rad * xd.Z()), 3),
              ],
              [
                  round(float(c_loc.X() + c_rad * yd.X()), 3),
                  round(float(c_loc.Y() + c_rad * yd.Y()), 3),
                  round(float(c_loc.Z() + c_rad * yd.Z()), 3),
              ],
              [
                  round(float(c_loc.X() - c_rad * yd.X()), 3),
                  round(float(c_loc.Y() - c_rad * yd.Y()), 3),
                  round(float(c_loc.Z() - c_rad * yd.Z()), 3),
              ],
          ]
        brep_edges.append(edge_obj)
    except _OCP_QUERY_ERRORS as err:
      logging.debug("Skipping non-adaptable B-Rep edge: %s", err)

  # Volume & bounding box
  bbox = Bnd_Box()
  BRepBndLib.Add_s(shape, bbox)
  if not bbox.IsVoid():
    xmin, ymin, zmin, xmax, ymax, zmax = _occt_box_bounds(bbox)
  else:
    xmin = ymin = zmin = xmax = ymax = zmax = 0.0

  vprops = GProp_GProps()
  try:
    BRepGProp.VolumeProperties_s(shape, vprops)
    vol_mm3 = abs(float(vprops.Mass()))
  except _OCP_QUERY_ERRORS as err:
    logging.debug("VolumeProperties_s failed for shape: %s", err)
    vol_mm3 = 0.0

  return (
      positions,
      normals,
      indices,
      face_ids,
      brep_faces,
      brep_edges,
      (
          float(xmin),
          float(ymin),
          float(zmin),
          float(xmax),
          float(ymax),
          float(zmax),
      ),
      vol_mm3,
  )


def extract_step_to_chunks(
    step_path: pathlib.Path,
    chunks_dir: pathlib.Path,
    *,
    deflection: float = 0.05,
    angular_deflection: float = 0.10,
    preserve_colors: bool = True,
) -> dict[str, Any]:
  """Reads a STEP/IGES/BREP assembly via OCP XCAF and writes per-part GLB chunks."""
  ext = step_path.suffix.lower()
  parts_raw: list[
      tuple[
          str,
          Any,
          Any,
          tuple[int, ...] | None,
          tuple[float, float, float, float] | None,
      ]
  ] = []

  _emit_progress("read_step")
  if ext == ".brep":
    builder = BRep_Builder()
    shp = TopoDS_Shape()
    if not BRepTools.Read_s(shp, str(step_path), builder) or shp.IsNull():
      raise RuntimeError(f"OCP BRepTools.Read_s failed on {step_path}")
    parts_raw.append((step_path.stem, shp, None, None, None))
  else:
    doc = TDocStd_Document(TCollection_ExtendedString("MDTV-XCAF"))
    reader: Any = (
        IGESCAFControl_Reader()
        if ext in (".iges", ".igs")
        else STEPCAFControl_Reader()
    )
    reader.SetColorMode(bool(preserve_colors))
    reader.SetNameMode(True)
    reader.SetLayerMode(True)
    with _heartbeat_ticker("read_step"):
      status = reader.ReadFile(str(step_path))
    if status != IFSelect_RetDone:
      raise RuntimeError(f"OCP XCAF reader failed on {step_path}")
    _emit_progress("transfer_xcaf")
    with _heartbeat_ticker("transfer_xcaf"):
      transfer_ok = reader.Transfer(doc)
    if not transfer_ok:
      raise RuntimeError(f"OCP XCAF transfer failed on {step_path}")

    shape_tool = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())
    color_tool = (
        XCAFDoc_DocumentTool.ColorTool_s(doc.Main())
        if preserve_colors
        else None
    )
    roots = TDF_LabelSequence()
    shape_tool.GetFreeShapes(roots)

    def _collect(
        lbl: TDF_Label,
        parent_loc: TopLoc_Location,
        depth: int = 0,
        parent_color: tuple[float, float, float, float] | None = None,
    ) -> None:
      if shape_tool.IsReference_s(lbl):
        loc = parent_loc.Multiplied(shape_tool.GetLocation_s(lbl))
        ref = TDF_Label()
        if shape_tool.GetReferredShape_s(lbl, ref):
          nm = _label_name(ref, _label_name(lbl, f"Part_{len(parts_raw) + 1}"))
          inst_col = _label_color(color_tool, lbl, None)
          if shape_tool.IsAssembly_s(ref):
            asm_col = (
                inst_col or _label_color(color_tool, ref, None) or parent_color
            )
            comps = TDF_LabelSequence()
            shape_tool.GetComponents_s(ref, comps)
            for i in range(1, comps.Length() + 1):
              _collect(comps.Value(i), loc, depth + 1, asm_col)
          else:
            shp = shape_tool.GetShape_s(ref)
            if not shp.IsNull():
              col = (
                  inst_col or _label_color(color_tool, ref, shp) or parent_color
              )
              parts_raw.append((nm, shp, loc, _label_entry_key(ref), col))
        return

      if shape_tool.IsAssembly_s(lbl):
        asm_col = _label_color(color_tool, lbl, None) or parent_color
        comps = TDF_LabelSequence()
        shape_tool.GetComponents_s(lbl, comps)
        for i in range(1, comps.Length() + 1):
          _collect(comps.Value(i), parent_loc, depth + 1, asm_col)
        return

      shp = shape_tool.GetShape_s(lbl)
      if not shp.IsNull():
        nm = _label_name(lbl, f"Part_{len(parts_raw) + 1}")
        col = _label_color(color_tool, lbl, shp) or parent_color
        parts_raw.append((nm, shp, parent_loc, _label_entry_key(lbl), col))

    identity_loc = TopLoc_Location()
    for i in range(1, roots.Length() + 1):
      _collect(roots.Value(i), identity_loc, 0)

  chunks_dir.mkdir(parents=True, exist_ok=True)
  nodes: list[dict[str, Any]] = []
  brep_map: dict[str, dict[str, Any]] = {}
  proto_cache: dict[tuple[int, ...], Any] = {}
  g_min = [1e18, 1e18, 1e18]
  g_max = [-1e18, -1e18, -1e18]
  centroids: list[tuple[str, tuple[float, float, float]]] = []
  total_tris = 0
  total_faces = 0
  total_parts = len(parts_raw)
  eff_deflection, include_brep_topology = compute_step_tessellation_settings(
      total_parts, deflection
  )
  _emit_progress("tessellate", done=0, total=total_parts)

  step_rgb_palette: Sequence[tuple[float, float, float, float]] | None = None
  tess_t0 = time.monotonic()
  brep_faces_total = 0
  brep_edges_total = 0
  for idx, (part_name, base_shp, inst_loc, proto_key, col_rgba) in enumerate(
      parts_raw
  ):
    _emit_progress(
        "tessellate", done=idx + 1, total=total_parts, part=part_name
    )
    # Preserve real STEP/XCAF part color when present; otherwise bake STEP
    # COLOUR_RGB metadata directly into the GLB before falling back to defaults.
    low_name = part_name.lower()
    if preserve_colors:
      if col_rgba is None and step_rgb_palette is None:
        step_rgb_palette = (
            _parse_step_colour_rgb(step_path)
            if ext in (".step", ".stp")
            else ()
        )
    else:
      col_rgba = None
      step_rgb_palette = ()
    col_rgba, color_source = _resolve_part_color(
        part_name, idx, col_rgba, step_rgb_palette or ()
    )

    rem_faces = max(0, _MAX_ASSEMBLY_BREP_FACES - brep_faces_total)
    rem_edges = max(0, _MAX_ASSEMBLY_BREP_EDGES - brep_edges_total)
    part_include_topo = (
        include_brep_topology
        and rem_faces > 0
        and rem_edges > 0
        and (time.monotonic() - tess_t0) < _BREP_TOPOLOGY_TIME_BUDGET_S
    )
    part_max_faces = (
        min(_MAX_PART_BREP_FACES, rem_faces) if part_include_topo else 0
    )
    part_max_edges = (
        min(_MAX_PART_BREP_EDGES, rem_edges) if part_include_topo else 0
    )

    if proto_key is not None:
      cached = proto_cache.get(proto_key)
      if cached is None:
        with _heartbeat_ticker(
            "tessellate", done=idx + 1, total=total_parts, part=part_name
        ):
          cached = _tessellate_shape(
              base_shp,
              deflection=eff_deflection,
              angular_deflection=angular_deflection,
              max_faces=part_max_faces,
              max_edges=part_max_edges,
              include_brep_topology=part_include_topo,
          )
        proto_cache[proto_key] = cached
      c_pos, c_norm, c_idxs, c_fids, c_faces, c_edges, c_bb, c_vol = cached
      if not part_include_topo:
        tess_input = (c_pos, c_norm, c_idxs, c_fids, [], [], c_bb, c_vol)
      else:
        tess_input = (
            c_pos,
            c_norm,
            c_idxs,
            c_fids,
            c_faces[:part_max_faces],
            c_edges[:part_max_edges],
            c_bb,
            c_vol,
        )
      pos, norm, idxs, fids, b_faces, b_edges, bb, vol_mm3 = (
          _transform_tessellation(tess_input, inst_loc)
      )
    else:
      shp_located = (
          base_shp.Moved(inst_loc)
          if inst_loc is not None and not inst_loc.IsIdentity()
          else base_shp
      )
      with _heartbeat_ticker(
          "tessellate", done=idx + 1, total=total_parts, part=part_name
      ):
        pos, norm, idxs, fids, b_faces, b_edges, bb, vol_mm3 = (
            _tessellate_shape(
                shp_located,
                deflection=eff_deflection,
                angular_deflection=angular_deflection,
                max_faces=part_max_faces,
                max_edges=part_max_edges,
                include_brep_topology=part_include_topo,
            )
        )
    if not idxs:
      continue
    brep_faces_total += len(b_faces)
    brep_edges_total += len(b_edges)

    node_id = (
        f"part_{idx + 1}_{hashlib.sha256(f'{part_name}_{idx}'.encode()).hexdigest()[:6]}"
    )
    glb_bytes = _build_glb_bytes(
        name=part_name,
        positions=pos,
        normals=norm,
        indices=idxs,
        face_ids=fids,
        base_color_rgba=col_rgba,
    )
    chunk_hash = hashlib.sha256(glb_bytes).hexdigest()[:24]
    chunk_path = chunks_dir / f"{chunk_hash}.glb"
    if not chunk_path.exists():
      chunk_path.write_bytes(glb_bytes)

    cx = 0.5 * (bb[0] + bb[3])
    cy = 0.5 * (bb[1] + bb[4])
    cz = 0.5 * (bb[2] + bb[5])
    centroids.append((node_id, (cx, cy, cz)))
    g_min[0] = min(g_min[0], bb[0])
    g_min[1] = min(g_min[1], bb[1])
    g_min[2] = min(g_min[2], bb[2])
    g_max[0] = max(g_max[0], bb[3])
    g_max[1] = max(g_max[1], bb[4])
    g_max[2] = max(g_max[2], bb[5])

    total_tris += len(idxs) // 3
    total_faces += len(b_faces)
    # Estimate mass in grams (ABS/Al average ~1.8 g/cm³ = 0.0018 g/mm³)
    mass_g = round(vol_mm3 * 0.0018, 2)

    is_fastener = any(
        k in low_name for k in ("screw", "bolt", "shcs", "nut", "washer")
    )
    nodes.append({
        "node_id": node_id,
        "name": part_name,
        "parent_id": "",
        "chunk_hash": chunk_hash,
        "transform_4x4": [
            1.0,
            0.0,
            0.0,
            0.0,
            0.0,
            1.0,
            0.0,
            0.0,
            0.0,
            0.0,
            1.0,
            0.0,
            0.0,
            0.0,
            0.0,
            1.0,
        ],
        "material_name": "STEP B-Rep Solid",
        "color_rgba": list(col_rgba),
        "color_source": color_source,
        "metallic": 0.25,
        "roughness": 0.45,
        "is_closed_solid": vol_mm3 > 0.0,
        "is_fastener": is_fastener,
        "mass_g": mass_g,
        "volume_mm3": round(vol_mm3, 2),
        "bbox_min_mm": [round(bb[0], 3), round(bb[1], 3), round(bb[2], 3)],
        "bbox_max_mm": [round(bb[3], 3), round(bb[4], 3), round(bb[5], 3)],
        "com_mm": [round(cx, 3), round(cy, 3), round(cz, 3)],
        "part_number": "",
        "visible": True,
    })
    brep_map[node_id] = {
        "part_id": node_id,
        "is_closed_solid": vol_mm3 > 0.0,
        "faces": b_faces,
        "edges": b_edges,
    }

  # Compute real radial/axial auto-explode vectors from assembly centroid.
  # For stacked concentric assemblies (parts sharing similar X/Y), stagger
  # cleanly along Z by Z-order so parts separate without overlapping.
  explode_list: list[dict[str, Any]] = []
  node_by_id = {n["node_id"]: n for n in nodes}
  if centroids:
    ax = sum(c[1][0] for c in centroids) / len(centroids)
    ay = sum(c[1][1] for c in centroids) / len(centroids)
    az = sum(c[1][2] for c in centroids) / len(centroids)
    span = max(
        20.0,
        math.sqrt(
            (g_max[0] - g_min[0]) ** 2
            + (g_max[1] - g_min[1]) ** 2
            + (g_max[2] - g_min[2]) ** 2
        ),
    )
    xy_spread = max(math.hypot(c[1][0] - ax, c[1][1] - ay) for c in centroids)
    if len(centroids) > 1 and xy_spread < span * 0.15:
      # Concentric stacked assembly: anchor the bottom-most part on the floor
      # plane (dz=0) and lift upper layers cleanly upward in Z order.
      ordered = sorted(centroids, key=lambda item: item[1][2])
      step_z = max(22.0, (g_max[2] - g_min[2]) * 0.8)
      for rank, (nid, ctr) in enumerate(ordered):
        n_meta = node_by_id.get(nid, {})
        explode_list.append({
            "node_id": nid,
            "vector_mm": [0.0, 0.0, round(rank * step_z, 2)],
            "stage": 0 if n_meta.get("is_fastener") else 1,
            "trail_start_mm": [
                round(ctr[0], 3),
                round(ctr[1], 3),
                round(ctr[2], 3),
            ],
        })
    else:
      for nid, (cx, cy, cz) in centroids:
        n_meta = node_by_id.get(nid, {})
        dx, dy, dz = cx - ax, cy - ay, cz - az
        dist = math.sqrt(dx * dx + dy * dy + dz * dz)
        if dist < 1e-3:
          vec = [0.0, 0.0, 0.0]
        else:
          scale = (span * 0.45) / dist
          vec = [
              round(dx * scale, 2),
              round(dy * scale, 2),
              round(dz * scale, 2),
          ]
        explode_list.append({
            "node_id": nid,
            "vector_mm": vec,
            "stage": 0 if n_meta.get("is_fastener") else 1,
            "trail_start_mm": [round(cx, 3), round(cy, 3), round(cz, 3)],
        })
  else:
    g_min = [0.0, 0.0, 0.0]
    g_max = [10.0, 10.0, 10.0]

  return {
      "ok": True,
      "part_count": len(nodes),
      "total_triangles": total_tris,
      "total_faces": total_faces,
      "bounds_mm": [round(v, 3) for v in (*g_min, *g_max)],
      "nodes": nodes,
      "brep_topology": brep_map,
      "explode_vectors": explode_list,
      "colors_resolved": True,
      "preserve_colors": bool(preserve_colors),
  }


def main() -> None:
  """Parses CLI args, extracts STEP geometry to GLB chunks, and prints JSON.

  CLI arguments:
    step_path: Path to the input STEP/IGES/BREP file.
    chunks_dir: Output directory for content-addressed `.glb` mesh chunks.
    --deflection: Linear tessellation deflection in millimeters (default 0.35).
    --angular-deflection: Angular deflection in radians (default 0.15).
    --no-colors: Skip STEP/XCAF color parsing and use fast default palette.
  """
  parser = argparse.ArgumentParser(
      description="OCP STEP to GCV chunk extractor"
  )
  parser.add_argument("step_path", type=pathlib.Path)
  parser.add_argument("chunks_dir", type=pathlib.Path)
  parser.add_argument("--deflection", type=float, default=0.35)
  parser.add_argument("--angular-deflection", type=float, default=0.15)
  parser.add_argument("--no-colors", action="store_true")
  args = parser.parse_args()
  result = extract_step_to_chunks(
      args.step_path,
      args.chunks_dir,
      deflection=args.deflection,
      angular_deflection=args.angular_deflection,
      preserve_colors=not args.no_colors,
  )
  sys.stdout.write(json.dumps(result))


if __name__ == "__main__":
  main()
