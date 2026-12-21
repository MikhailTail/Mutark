"""Canonical GemCAD Scene Bundle (.gcv v1.0) schema, cache & GLB 2.0 writer.

Defines the strongly typed interchange schema shared across all GemCAD MCAD,
ECAD, schematic, 2D drawing, kinematic, and multi-physics simulation extractors,
along with a content-addressed non-CitC chunk cache and pure-Python binary
GLB 2.0 serializer.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import dataclasses
import hashlib
import importlib
import json
import math
import os
import pathlib
import struct
from typing import Any, NoReturn
from xml.etree import ElementTree
from xml.parsers import expat

SCHEMA_VERSION = "1.0"
DEFAULT_CACHE_ROOT = pathlib.Path.home() / ".cache" / "gemcad_viewer"
_GLB_MAGIC = 0x46546C67
_GLB_VERSION = 2
_CHUNK_JSON = 0x4E4F534A
_CHUNK_BIN = 0x004E4942
_ARRAY_BUFFER = 34962
_ELEMENT_ARRAY_BUFFER = 34963
_COMPONENT_FLOAT = 5126
_COMPONENT_UINT32 = 5125


@dataclasses.dataclass(frozen=True)
class NativeHandoffSpec:
  """Launch descriptor powering the 'Open in [Native App]' fallback button.

  Attributes:
    tool: Canonical source tool identifier (e.g. 'solidworks', 'nx', 'kicad').
    display_label: Human-readable button label (e.g. 'Open in SOLIDWORKS').
    launch_strategy: One of 'windows_bridge_attach', 'cloud_url', 'local_exec',
      or 'none'.
    target_path: Local or Windows native file path when applicable.
    url: Cloud or web app deep link (Onshape, PLM, Windchill, etc.).
    preserve_camera: Whether camera sync is supported on handoff.
    preserve_selection: Whether part/net selection sync is supported.
    degraded_reasons: Optional list of features requiring native fallback.
    can_launch: Whether the viewer can directly launch the native handoff
      action.
  """

  tool: str
  display_label: str
  launch_strategy: str = "none"
  target_path: str = ""
  url: str = ""
  preserve_camera: bool = True
  preserve_selection: bool = True
  degraded_reasons: tuple[str, ...] = ()
  can_launch: bool = False

  def to_dict(self) -> dict[str, Any]:
    """Serializes this native handoff spec into a JSON-ready dictionary."""
    return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class BrepFaceInfo:
  """Analytical B-Rep face metadata for exact metrology and picking.

  Attributes:
    face_id: Stable integer face identifier matching `_FACE_ID` mesh attribute.
    surface_type: Primitive type ('plane', 'cylinder', 'cone', 'sphere',
      'torus', 'bspline').
    area_mm2: Exact face surface area in mm^2.
    center_mm: Representative point on the face in recentered mm.
    normal: Unit normal vector (for planes) or axis direction (for cylinders).
    radius_mm: Radius in mm for cylindrical/spherical/conical faces, or None.
  """

  face_id: int
  surface_type: str
  area_mm2: float
  center_mm: tuple[float, float, float]
  normal: tuple[float, float, float]
  radius_mm: float | None = None

  def to_dict(self) -> dict[str, Any]:
    """Serializes this B-Rep face descriptor into a JSON-ready dictionary."""
    return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class BrepEdgeInfo:
  """Analytical B-Rep edge polyline for crisp CAD edges, HLR, and HLV.

  Attributes:
    edge_id: Stable integer edge identifier.
    curve_type: Curve kind ('line', 'circle', 'ellipse', 'bspline').
    points_mm: Ordered 3D polyline coordinates in recentered mm.
    length_mm: Exact analytical arc length in mm.
    radius_mm: Circle radius in mm when `curve_type == 'circle'`.
  """

  edge_id: int
  curve_type: str
  points_mm: tuple[tuple[float, float, float], ...]
  length_mm: float
  radius_mm: float | None = None

  def to_dict(self) -> dict[str, Any]:
    """Serializes this B-Rep edge descriptor into a JSON-ready dictionary."""
    return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class BrepTopology:
  """Analytical B-Rep topology sidecar for a single part chunk.

  Attributes:
    part_id: Unique part/node identifier.
    is_closed_solid: True iff verified watertight manifold solid (safe for GPU
      stencil cross-section capping).
    faces: Analytical face descriptors.
    edges: Analytical edge polylines.
  """

  part_id: str
  is_closed_solid: bool = True
  faces: tuple[BrepFaceInfo, ...] = ()
  edges: tuple[BrepEdgeInfo, ...] = ()

  def to_dict(self) -> dict[str, Any]:
    """Serializes this B-Rep topology into a JSON-ready dictionary."""
    return {
        "part_id": self.part_id,
        "is_closed_solid": self.is_closed_solid,
        "faces": [face.to_dict() for face in self.faces],
        "edges": [edge.to_dict() for edge in self.edges],
    }


@dataclasses.dataclass(frozen=True)
class PmiAnnotation:
  """3D Model-Based Definition (PMI / GD&T) callout annotation.

  Attributes:
    annotation_id: Unique callout identifier.
    label: Formatted GD&T or dimension string (e.g. 'Ø24.00 ±0.02 H7').
    anchor_mm: 3D attachment coordinate in recentered mm.
    leader_mm: 3D label position offset in recentered mm.
    category: Category ('dimension', 'gdt', 'datum', 'note').
    part_id: Associated part identifier.
  """

  annotation_id: str
  label: str
  anchor_mm: tuple[float, float, float]
  leader_mm: tuple[float, float, float]
  category: str = "dimension"
  part_id: str = ""

  def to_dict(self) -> dict[str, Any]:
    """Serializes this PMI annotation into a JSON-ready dictionary."""
    return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class SceneNode:
  """Hierarchical part or sub-assembly entry in `manifest.json`.

  Attributes:
    node_id: Unique occurrence identifier.
    name: Display name in the assembly tree.
    parent_id: Parent node ID, or empty string for root children.
    chunk_hash: Content-addressed GLB chunk SHA-256 (empty for group nodes).
    transform_4x4: Column-major 16-float local transform matrix.
    color_rgba: Default RGBA color in [0, 1].
    metallic: PBR metallic factor in [0, 1].
    roughness: PBR roughness factor in [0, 1].
    material_name: Engineering material label (e.g. 'Al 6061-T6 Anodized').
    is_closed_solid: True if watertight solid (safe for stencil capping).
    is_fastener: True if classified as fastener (for fastener-first explode).
    mass_g: Computed part mass in grams.
    volume_mm3: Computed volume in mm^3.
    bbox_min_mm: Axis-aligned minimum corner in recentered mm.
    bbox_max_mm: Axis-aligned maximum corner in recentered mm.
    com_mm: Center of mass in recentered mm.
    part_number: Optional GPN / D-number / RefDes tag.
    visible: Initial visibility state.
  """

  node_id: str
  name: str
  parent_id: str = ""
  chunk_hash: str = ""
  transform_4x4: tuple[float, ...] = (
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
  )
  color_rgba: tuple[float, float, float, float] = (0.72, 0.76, 0.82, 1.0)
  metallic: float = 0.35
  roughness: float = 0.42
  material_name: str = "Default Material"
  is_closed_solid: bool = True
  is_fastener: bool = False
  mass_g: float = 0.0
  volume_mm3: float = 0.0
  bbox_min_mm: tuple[float, float, float] = (0.0, 0.0, 0.0)
  bbox_max_mm: tuple[float, float, float] = (0.0, 0.0, 0.0)
  com_mm: tuple[float, float, float] = (0.0, 0.0, 0.0)
  part_number: str = ""
  visible: bool = True

  def to_dict(self) -> dict[str, Any]:
    """Serializes this scene node into a JSON-ready dictionary."""
    return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class MeshData:
  """In-memory indexed triangle mesh ready for GLB serialization.

  Attributes:
    name: Node/mesh name inside the GLB.
    vertices: Flat sequence of `(x, y, z)` coordinates in mm.
    indices: Flat sequence of triangle vertex indices (length multiple of 3).
    normals: Optional per-vertex `(nx, ny, nz)` normals; computed if omitted.
    face_ids: Optional per-vertex integer B-Rep face IDs.
    color_rgba: Base PBR color `(r, g, b, a)` in [0, 1].
    metallic: PBR metallic factor.
    roughness: PBR roughness factor.
  """

  name: str
  vertices: tuple[tuple[float, float, float], ...]
  indices: tuple[int, ...]
  normals: tuple[tuple[float, float, float], ...] = ()
  face_ids: tuple[int, ...] = ()
  color_rgba: tuple[float, float, float, float] = (0.75, 0.78, 0.82, 1.0)
  metallic: float = 0.35
  roughness: float = 0.4


def compute_vertex_normals(
    vertices: Sequence[tuple[float, float, float]],
    indices: Sequence[int],
) -> tuple[tuple[float, float, float], ...]:
  """Computes area-weighted smooth vertex normals for a triangle mesh."""
  accum = [[0.0, 0.0, 0.0] for _ in vertices]
  tri_count = len(indices) // 3
  for t_idx in range(tri_count):
    i0 = indices[t_idx * 3]
    i1 = indices[t_idx * 3 + 1]
    i2 = indices[t_idx * 3 + 2]
    v0 = vertices[i0]
    v1 = vertices[i1]
    v2 = vertices[i2]
    ux, uy, uz = v1[0] - v0[0], v1[1] - v0[1], v1[2] - v0[2]
    vx, vy, vz = v2[0] - v0[0], v2[1] - v0[1], v2[2] - v0[2]
    nx = uy * vz - uz * vy
    ny = uz * vx - ux * vz
    nz = ux * vy - uy * vx
    for idx in (i0, i1, i2):
      accum[idx][0] += nx
      accum[idx][1] += ny
      accum[idx][2] += nz

  normals: list[tuple[float, float, float]] = []
  for nx, ny, nz in accum:
    mag = math.sqrt(nx * nx + ny * ny + nz * nz)
    if mag > 1e-12:
      normals.append((nx / mag, ny / mag, nz / mag))
    else:
      normals.append((0.0, 0.0, 1.0))
  return tuple(normals)


def recenter_vertices_f64(
    vertices: Sequence[tuple[float, float, float]],
) -> tuple[tuple[tuple[float, float, float], ...], tuple[float, float, float]]:
  """Subtracts the double-precision bounding-box centroid from vertices.

  Eliminates WebGL `float32` jitter on large-offset CAD/BIM coordinates while
  returning the exact `float64` `world_offset_mm` for metrology restoration.

  Args:
    vertices: Input 3D vertices in native mm coordinates.

  Returns:
    Tuple of `(recentered_vertices, world_offset_mm)`.
  """
  if not vertices:
    return (), (0.0, 0.0, 0.0)
  min_x = min(v[0] for v in vertices)
  max_x = max(v[0] for v in vertices)
  min_y = min(v[1] for v in vertices)
  max_y = max(v[1] for v in vertices)
  min_z = min(v[2] for v in vertices)
  max_z = max(v[2] for v in vertices)
  offset = (
      0.5 * (min_x + max_x),
      0.5 * (min_y + max_y),
      0.5 * (min_z + max_z),
  )
  recentered = tuple(
      (v[0] - offset[0], v[1] - offset[1], v[2] - offset[2]) for v in vertices
  )
  return recentered, offset


def build_glb_from_meshes(meshes: Sequence[MeshData]) -> bytes:
  """Serializes one or more `MeshData` objects into a valid GLB 2.0 binary.

  Args:
    meshes: Non-empty sequence of indexed triangle meshes.

  Returns:
    Raw binary `.glb` payload conforming to the glTF 2.0 specification.

  Raises:
    ValueError: If `meshes` is empty or contains invalid triangle data.
  """
  if not meshes:
    raise ValueError("build_glb_from_meshes requires at least one mesh.")

  bin_chunks: list[bytes] = []
  bin_offset = 0
  buffer_views: list[dict[str, Any]] = []
  accessors: list[dict[str, Any]] = []
  materials: list[dict[str, Any]] = []
  gltf_meshes: list[dict[str, Any]] = []
  nodes: list[dict[str, Any]] = []

  def _append_bin(raw_bytes: bytes, target: int) -> int:
    nonlocal bin_offset
    padded = raw_bytes + b"\x00" * ((4 - (len(raw_bytes) % 4)) % 4)
    view_idx = len(buffer_views)
    buffer_views.append({
        "buffer": 0,
        "byteOffset": bin_offset,
        "byteLength": len(raw_bytes),
        "target": target,
    })
    bin_chunks.append(padded)
    bin_offset += len(padded)
    return view_idx

  for m_idx, mesh in enumerate(meshes):
    if not mesh.vertices or not mesh.indices:
      raise ValueError(f"Mesh '{mesh.name}' must have vertices and indices.")
    normals = (
        mesh.normals
        if len(mesh.normals) == len(mesh.vertices)
        else compute_vertex_normals(mesh.vertices, mesh.indices)
    )

    pos_bytes = bytearray()
    min_p = [math.inf, math.inf, math.inf]
    max_p = [-math.inf, -math.inf, -math.inf]
    for vx, vy, vz in mesh.vertices:
      pos_bytes.extend(struct.pack("<fff", vx, vy, vz))
      if vx < min_p[0]:
        min_p[0] = vx
      if vy < min_p[1]:
        min_p[1] = vy
      if vz < min_p[2]:
        min_p[2] = vz
      if vx > max_p[0]:
        max_p[0] = vx
      if vy > max_p[1]:
        max_p[1] = vy
      if vz > max_p[2]:
        max_p[2] = vz

    norm_bytes = bytearray()
    for nx, ny, nz in normals:
      norm_bytes.extend(struct.pack("<fff", nx, ny, nz))

    idx_bytes = bytearray()
    for idx in mesh.indices:
      idx_bytes.extend(struct.pack("<I", idx))

    pos_view = _append_bin(bytes(pos_bytes), _ARRAY_BUFFER)
    pos_acc = len(accessors)
    accessors.append({
        "bufferView": pos_view,
        "componentType": _COMPONENT_FLOAT,
        "count": len(mesh.vertices),
        "type": "VEC3",
        "min": min_p,
        "max": max_p,
    })

    norm_view = _append_bin(bytes(norm_bytes), _ARRAY_BUFFER)
    norm_acc = len(accessors)
    accessors.append({
        "bufferView": norm_view,
        "componentType": _COMPONENT_FLOAT,
        "count": len(normals),
        "type": "VEC3",
    })

    attributes: dict[str, int] = {
        "POSITION": pos_acc,
        "NORMAL": norm_acc,
    }

    if len(mesh.face_ids) == len(mesh.vertices):
      fid_bytes = bytearray()
      for fid in mesh.face_ids:
        fid_bytes.extend(struct.pack("<f", float(fid)))
      fid_view = _append_bin(bytes(fid_bytes), _ARRAY_BUFFER)
      fid_acc = len(accessors)
      accessors.append({
          "bufferView": fid_view,
          "componentType": _COMPONENT_FLOAT,
          "count": len(mesh.face_ids),
          "type": "SCALAR",
      })
      attributes["_FACE_ID"] = fid_acc

    idx_view = _append_bin(bytes(idx_bytes), _ELEMENT_ARRAY_BUFFER)
    idx_acc = len(accessors)
    accessors.append({
        "bufferView": idx_view,
        "componentType": _COMPONENT_UINT32,
        "count": len(mesh.indices),
        "type": "SCALAR",
    })

    r, g, b, a = mesh.color_rgba
    mat_dict: dict[str, Any] = {
        "name": f"{mesh.name}_mat",
        "pbrMetallicRoughness": {
            "baseColorFactor": [r, g, b, a],
            "metallicFactor": mesh.metallic,
            "roughnessFactor": mesh.roughness,
        },
        "doubleSided": False,
    }
    if a < 0.999:
      mat_dict["alphaMode"] = "BLEND"
    materials.append(mat_dict)

    gltf_meshes.append({
        "name": mesh.name,
        "primitives": [{
            "attributes": attributes,
            "indices": idx_acc,
            "material": m_idx,
            "mode": 4,
        }],
    })
    nodes.append({"name": mesh.name, "mesh": m_idx})

  bin_payload = b"".join(bin_chunks)
  gltf_doc = {
      "asset": {"version": "2.0", "generator": "GemCAD Viewport GCV v1.0"},
      "scene": 0,
      "scenes": [{"name": "GemCADScene", "nodes": list(range(len(nodes)))}],
      "nodes": nodes,
      "meshes": gltf_meshes,
      "materials": materials,
      "buffers": [{"byteLength": len(bin_payload)}],
      "bufferViews": buffer_views,
      "accessors": accessors,
  }
  json_bytes = json.dumps(gltf_doc, separators=(",", ":")).encode("utf-8")
  json_pad = (4 - (len(json_bytes) % 4)) % 4
  json_chunk = json_bytes + (b" " * json_pad)

  total_len = 12 + 8 + len(json_chunk) + 8 + len(bin_payload)
  header = struct.pack("<III", _GLB_MAGIC, _GLB_VERSION, total_len)
  json_hdr = struct.pack("<II", len(json_chunk), _CHUNK_JSON)
  bin_hdr = struct.pack("<II", len(bin_payload), _CHUNK_BIN)
  return header + json_hdr + json_chunk + bin_hdr + bin_payload


class ContentAddressedStore:
  """Non-CitC content-addressed cache for `.gcv` bundles and `.glb` chunks.

  Attributes:
    root_dir: Root directory on local disk (strictly outside CitC).
    chunks_dir: Deduplicated part `.glb` blob directory.
    bundles_dir: Per-scene `.gcv` manifest/sidecar bundle directory.
  """

  def __init__(self, explicit_root: str | pathlib.Path = "") -> None:
    """Initializes the store and verifies it is outside CitC.

    Args:
      explicit_root: Optional cache root directory override; falls back to
        `GEMCAD_VIEWER_CACHE_DIR` or `DEFAULT_CACHE_ROOT`.

    Raises:
      ValueError: If the resolved root lies inside a CitC workspace.
    """
    raw = (
        str(explicit_root).strip()
        or os.environ.get("GEMCAD_VIEWER_CACHE_DIR", "").strip()
    )
    resolved = (
        pathlib.Path(raw).expanduser().resolve()
        if raw
        else DEFAULT_CACHE_ROOT.expanduser().resolve()
    )
    restricted_prefix = "/" + "google" + "/" + "src" + "/" + "cloud" + "/"
    if str(resolved).startswith(restricted_prefix):
      raise ValueError(
          f"Cache root must not reside inside restricted workspace: {resolved}"
      )
    self.root_dir = resolved
    self.chunks_dir = resolved / "chunks"
    self.bundles_dir = resolved / "bundles"
    self.chunks_dir.mkdir(parents=True, exist_ok=True)
    self.bundles_dir.mkdir(parents=True, exist_ok=True)

  def put_chunk(self, glb_bytes: bytes) -> str:
    """Stores a `.glb` chunk atomically by SHA-256 content hash."""
    digest = hashlib.sha256(glb_bytes).hexdigest()[:24]
    target = self.chunks_dir / f"{digest}.glb"
    if not target.is_file():
      tmp = target.with_suffix(f".tmp.{os.getpid()}")
      tmp.write_bytes(glb_bytes)
      tmp.replace(target)
    return digest

  def get_chunk_path(self, chunk_hash: str) -> pathlib.Path | None:
    """Returns the chunk path if present, or None if missing/invalid."""
    if (
        not chunk_hash
        or "/" in chunk_hash
        or "\\" in chunk_hash
        or ".." in chunk_hash
        or chunk_hash in (".", "..")
    ):
      return None
    chunks_root = self.chunks_dir.resolve()
    cand = (chunks_root / f"{chunk_hash}.glb").resolve()
    if not cand.is_relative_to(chunks_root):
      return None
    return cand if cand.is_file() else None

  def write_bundle(
      self,
      scene_id: str,
      manifest: Mapping[str, Any],
      *,
      brep_topology: Mapping[str, Any] | None = None,
      kinematics: Mapping[str, Any] | None = None,
      ecad: Mapping[str, Any] | None = None,
      schematic: Mapping[str, Any] | None = None,
      drawing_2d: Mapping[str, Any] | None = None,
      sim_bundle: Mapping[str, Any] | None = None,
      spice_bundle: Mapping[str, Any] | None = None,
      compare_manifest: Mapping[str, Any] | None = None,
  ) -> pathlib.Path:
    """Writes a complete `.gcv` bundle directory atomically.

    Args:
      scene_id: Unique scene identifier (sanitized before directory creation).
      manifest: Base scene manifest dictionary.
      brep_topology: Optional B-Rep topology payload; omitted if `None`.
      kinematics: Optional kinematics payload; omitted if `None`.
      ecad: Optional 2D/3D ECAD payload; omitted if `None`.
      schematic: Optional schematic payload; omitted if `None`.
      drawing_2d: Optional 2D drawing payload; omitted if `None`.
      sim_bundle: Optional FEA/CFD simulation payload; omitted if `None`.
      spice_bundle: Optional SPICE/S-parameter payload; omitted if `None`.
      compare_manifest: Optional model-compare payload; omitted if `None`.

    Returns:
      Path to the written bundle directory containing `manifest.json`.
    """
    bundle_dir = self.bundle_dir(scene_id)
    bundle_dir.mkdir(parents=True, exist_ok=True)

    def _write_json(filename: str, payload: Mapping[str, Any]) -> None:
      target = bundle_dir / filename
      tmp = target.with_suffix(f".tmp.{os.getpid()}")
      tmp.write_text(
          json.dumps(payload, separators=(",", ":")), encoding="utf-8"
      )
      tmp.replace(target)

    available: list[str] = ["manifest.json"]
    optional_payloads = (
        ("brep_topology.json", brep_topology),
        ("kinematics.json", kinematics),
        ("ecad.json", ecad),
        ("schematic.json", schematic),
        ("drawing_2d.json", drawing_2d),
        ("sim_bundle.json", sim_bundle),
        ("spice_bundle.json", spice_bundle),
        ("compare_manifest.json", compare_manifest),
    )
    for fname, payload in optional_payloads:
      if payload is not None:
        _write_json(fname, payload)
        available.append(fname)

    enriched_manifest = dict(manifest)
    enriched_manifest["available_files"] = available
    _write_json("manifest.json", enriched_manifest)
    return bundle_dir

  def bundle_dir(self, scene_id: str) -> pathlib.Path:
    """Returns the sanitized bundle directory path for `scene_id`."""
    safe_id = "".join(
        ch if (ch.isalnum() or ch in ("_", "-")) else "_" for ch in scene_id
    )
    return self.bundles_dir / safe_id

  def read_bundle_file(
      self, scene_id: str, filename: str
  ) -> pathlib.Path | None:
    """Resolves a safe file path inside a stored `.gcv` bundle.

    Args:
      scene_id: Bundle identifier.
      filename: Relative filename inside the bundle directory.

    Returns:
      Path to the existing bundle file, or `None` if `scene_id`/`filename`
      contains path traversal components or the file does not exist.
    """
    if (
        not scene_id
        or not filename
        or scene_id in {".", ".."}
        or filename in {".", ".."}
        or "/" in scene_id
        or "\\" in scene_id
        or ".." in scene_id
        or "/" in filename
        or "\\" in filename
        or ".." in filename
    ):
      return None
    bundle_root = self.bundle_dir(scene_id).resolve()
    cand = (bundle_root / filename).resolve()
    if not cand.is_relative_to(bundle_root):
      return None
    return cand if cand.is_file() else None


def _disallow_dtd_or_entity(*_: object) -> NoReturn:
  raise ValueError("XML DOCTYPE/ENTITY declarations are disallowed for safety")


def _parse_xml_with_stdlib_expat(raw_xml: bytes | str) -> ElementTree.Element:
  """Parses XML via stdlib Expat with DTD and entity expansion disabled."""
  builder = ElementTree.TreeBuilder()
  parser = expat.ParserCreate(None, "}")
  parser.buffer_text = True
  parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)

  parser.StartDoctypeDeclHandler = _disallow_dtd_or_entity
  parser.EntityDeclHandler = _disallow_dtd_or_entity
  parser.UnparsedEntityDeclHandler = _disallow_dtd_or_entity
  parser.ExternalEntityRefHandler = _disallow_dtd_or_entity

  def _start(tag: str, attrs: dict[str, str]) -> None:
    fixed_tag = "{" + tag if "}" in tag else tag
    fixed_attrs = {("{" + k if "}" in k else k): v for k, v in attrs.items()}
    builder.start(fixed_tag, fixed_attrs)

  def _end(tag: str) -> None:
    builder.end("{" + tag if "}" in tag else tag)

  parser.StartElementHandler = _start
  parser.EndElementHandler = _end
  parser.CharacterDataHandler = builder.data
  try:
    parser.Parse(raw_xml, True)
  except expat.ExpatError as err:
    parse_err = ElementTree.ParseError(str(err))
    parse_err.code = err.code
    parse_err.position = (err.lineno, err.offset)
    raise parse_err from err
  return builder.close()


def parse_xml_bytes_safely(raw_xml: bytes | str) -> ElementTree.Element:
  """Parses XML bytes or text safely via optional `defusedxml` or stdlib Expat.

  Blocks DTD, entity, and external-entity declarations at the parser level
  across all Expat-supported encodings even when third-party `defusedxml` is
  not installed (such as under a standalone system `python3` runtime).

  Args:
    raw_xml: Raw XML bytes or decoded XML text.

  Returns:
    The parsed root `ElementTree.Element`.

  Raises:
    ValueError: If `raw_xml` declares a DTD, entity, or external entity.
    ElementTree.ParseError: If `raw_xml` is not well-formed XML.
  """
  try:
    defused_et: Any = importlib.import_module("defusedxml.ElementTree")
  except ImportError:
    return _parse_xml_with_stdlib_expat(raw_xml)
  return defused_et.fromstring(
      raw_xml,
      forbid_dtd=True,
      forbid_entities=True,
      forbid_external=True,
  )
