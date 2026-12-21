"""Universal tool-by-tool `.gcv` extractors & native-app handoff registry.

Supports direct Linux-native ingestion for neutral & open-source formats
(.step/.stp, .stl, .obj, .glb, .kicad_pcb, .kicad_sch, .dxf, .frd, .raw, .sNp),
in-browser non-SAB WASM passthrough for .3dm (Rhino) and .ifc (BIM), optional
dynamic URI fast-path hooks, and full native-app handoff descriptors across
every commercial tool in GemCAD.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import ctypes
import dataclasses
import hashlib
import importlib
import io
import json
import logging
import math
import os
import pathlib
import queue
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
from typing import Any, IO, NoReturn
import urllib.parse
from xml.etree import ElementTree
from xml.parsers import expat
import zipfile

try:
  from cad_viewer import gcv_schema
  from cad_viewer import kinematics_processor
  from cad_viewer import sim_processor
  from cad_checks import occt_env  # pylint: disable=g-import-not-at-top
except ImportError:
  import gcv_schema  # type: ignore[no-redef]
  import kinematics_processor  # type: ignore[no-redef]
  import sim_processor  # type: ignore[no-redef]

  try:
    from cad_checks import occt_env  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  except ImportError:
    _viewer_parent = pathlib.Path(__file__).resolve().parent.parent
    for _cand_parent in (_viewer_parent, _viewer_parent / "gemcad"):
      if (_cand_parent / "cad_checks" / "occt_env.py").is_file():
        if str(_cand_parent) not in sys.path:
          sys.path.insert(0, str(_cand_parent))
        break
    from cad_checks import occt_env  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top

_TOOL_REGISTRY: Mapping[str, tuple[str, str]] = types.MappingProxyType({
    "solidworks": ("Open in SOLIDWORKS", "windows_bridge_attach"),
    "nx": ("Open in Siemens NX", "windows_bridge_attach"),
    "creo": ("Open in PTC Creo", "windows_bridge_attach"),
    "catia": ("Open in CATIA V5 / 3DEXPERIENCE", "windows_bridge_attach"),
    "onshape": ("Open in Onshape", "cloud_url"),
    "autodesk": ("Open in Autodesk", "windows_bridge_attach"),
    "inventor": ("Open in Autodesk Inventor", "windows_bridge_attach"),
    "fusion": ("Open in Autodesk Fusion", "windows_bridge_attach"),
    "autocad": ("Open in AutoCAD", "windows_bridge_attach"),
    "allegro": ("Open in Cadence Allegro", "windows_bridge_attach"),
    "dehdl": ("Open in Cadence DE-HDL", "windows_bridge_attach"),
    "cloud_uri": ("Open External PCB/3D Viewer", "cloud_url"),
    "altium": ("Open in Altium Designer", "windows_bridge_attach"),
    "ltspice": ("Open in LTspice", "windows_bridge_attach"),
    "kicad": ("Open in KiCad", "local_exec"),
    "freecad": ("Open in FreeCAD", "local_exec"),
    "openscad": ("Open in OpenSCAD", "local_exec"),
    "build123d": ("Open Source Script", "local_exec"),
    "calculix": ("Open CalculiX Deck", "local_exec"),
    "ngspice": ("Open Ngspice Netlist", "local_exec"),
    "mujoco": ("Open in MuJoCo Simulate", "local_exec"),
    "blender": ("Open in Blender", "local_exec"),
    "ansys": ("Open in Ansys Workbench", "windows_bridge_attach"),
    "sigrity": ("Open in Cadence Sigrity", "windows_bridge_attach"),
    "ads": ("Open in Keysight ADS", "windows_bridge_attach"),
    "cst": ("Open in CST Studio", "windows_bridge_attach"),
    "abaqus": ("Open in Abaqus/CAE", "windows_bridge_attach"),
    "comsol": ("Open in COMSOL", "local_exec"),
    "rhino": ("Open in Rhino 3D", "windows_bridge_attach"),
    "revit": ("Open in Revit / BIM 360", "cloud_url"),
    "plm": ("Open in PLM Web Portal", "cloud_url"),
})

_EXT_TO_TOOL: Mapping[str, str] = types.MappingProxyType({
    ".sldprt": "solidworks",
    ".sldasm": "solidworks",
    ".slddrw": "solidworks",
    ".prt": "nx",
    ".asm": "creo",
    ".drw": "creo",
    ".catpart": "catia",
    ".catproduct": "catia",
    ".catdrawing": "catia",
    ".ipt": "inventor",
    ".iam": "inventor",
    ".idw": "inventor",
    ".f3d": "fusion",
    ".dwg": "autocad",
    ".dxf": "autocad",
    ".brd": "allegro",
    ".mcm": "allegro",
    ".sip": "allegro",
    ".cpm": "dehdl",
    ".csa": "dehdl",
    ".dsn": "allegro",
    ".pcbdoc": "altium",
    ".schdoc": "altium",
    ".prjpcb": "altium",
    ".kicad_pcb": "kicad",
    ".kicad_sch": "kicad",
    ".fcstd": "freecad",
    ".scad": "openscad",
    ".step": "build123d",
    ".stp": "build123d",
    ".stl": "build123d",
    ".obj": "build123d",
    ".glb": "blender",
    ".blend": "blender",
    ".frd": "calculix",
    ".inp": "calculix",
    ".vtu": "calculix",
    ".vtk": "calculix",
    ".raw": "ngspice",
    ".cir": "ngspice",
    ".s1p": "ads",
    ".s2p": "ads",
    ".s4p": "ads",
    ".3dm": "rhino",
    ".ifc": "revit",
    ".rvt": "revit",
    ".nwd": "revit",
    ".xml": "mujoco",
    ".aedt": "ansys",
    ".spd": "sigrity",
    ".cst": "cst",
    ".odb": "abaqus",
    ".mph": "comsol",
})

_CREO_VERSION_RE = re.compile(r"\.(prt|asm|drw)\.\d+$", re.IGNORECASE)
_SEXP_TOKEN_RE = re.compile(r'\(|\)|"[^"\\]*(?:\\.[^"\\]*)*"|[^\s()]+')
_STEP_COLOUR_RGB_RE = re.compile(
    r"COLOUR_RGB\s*\(\s*'[^']*'\s*,\s*"
    r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*,\s*"
    r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*,\s*"
    r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*\)",
    re.IGNORECASE,
)
_DEFAULT_STEP_FALLBACK_COLOR: tuple[float, float, float, float] = (
    0.68,
    0.72,
    0.78,
    1.0,
)


def infer_tool_from_path(path_str: str, tool_hint: str = "") -> str:
  """Infers canonical GemCAD tool key from an explicit hint, URL, or suffix."""
  hint = tool_hint.strip().lower()
  if hint in _TOOL_REGISTRY:
    return hint
  low = path_str.strip().lower()
  if low.startswith("cloud_uri://"):
    return "cloud_uri"
  parsed = urllib.parse.urlparse(low)
  host = (parsed.hostname or "").lower()
  if host == "onshape.com" or host.endswith(".onshape.com"):
    return "onshape"
  if _CREO_VERSION_RE.search(low):
    return "creo"
  suffix = pathlib.Path(low).suffix
  return _EXT_TO_TOOL.get(suffix, "build123d")


def build_native_handoff(
    path_str: str,
    *,
    tool_hint: str = "",
    url: str = "",
    degraded_reasons: Sequence[str] = (),
) -> gcv_schema.NativeHandoffSpec:
  """Builds a consistent `NativeHandoffSpec` for the fallback toolbar button."""
  tool = infer_tool_from_path(path_str, tool_hint)
  label, strategy = _TOOL_REGISTRY.get(
      tool, ("Open in Native App", "local_exec")
  )
  resolved_url = url
  if not resolved_url and path_str.startswith(("http://", "https://")):
    resolved_url = path_str
  return gcv_schema.NativeHandoffSpec(
      tool=tool,
      display_label=label,
      launch_strategy=strategy,
      target_path="" if resolved_url else path_str,
      url=resolved_url,
      degraded_reasons=tuple(degraded_reasons),
  )


def _resolve_cloud_uri_uri(model_id_or_url: str) -> dict[str, Any]:
  """Resolves a `cloud_uri://` URI via optional `corp_overlay` hook.

  When an optional `corp_overlay` module exposing `load_corp_module` is
  installed in the runtime, delegates to its `cloud_uri_fastpath` overlay.
  Otherwise returns a clean unsupported-URI descriptor with zero internal
  hostnames or binaries.

  Args:
    model_id_or_url: A `cloud_uri://` URI, model ID, or URL to resolve.

  Returns:
    A descriptor mapping resolved by the optional `cloud_uri_fastpath` overlay,
    or an `unsupported_uri` status dictionary when the overlay is unavailable.
  """
  overlay_mod: Any = None
  try:
    corp_overlay = importlib.import_module("corp_overlay")
    loader = getattr(corp_overlay, "load_corp_module", None)
    if callable(loader):
      overlay_mod = loader("cloud_uri_fastpath")
  except (ImportError, AttributeError, RuntimeError):
    overlay_mod = None

  if overlay_mod is not None:
    resolver = getattr(overlay_mod, "resolve_cloud_uri_uri", None) or getattr(
        overlay_mod, "resolve_cloud_uri_fastpath", None
    )
    if callable(resolver):
      resolved = resolver(model_id_or_url)
      if isinstance(resolved, Mapping):
        return dict(resolved)

  clean_id = model_id_or_url.strip()
  if "#model=" in clean_id:
    clean_id = clean_id.split("#model=", 1)[1].split("&", 1)[0]
  clean_id = clean_id.removeprefix("cloud_uri://").strip("/")
  error_msg = (
      f"Unsupported URI {model_id_or_url!r}: the optional `cloud_uri_fastpath`"
      " overlay is not installed in this environment. Export the model to a"
      " local .step, .stl, .glb, or .kicad_pcb file to open it directly."
  )
  return {
      "status": "unsupported_uri",
      "supported": False,
      "model_id": clean_id,
      "uri": model_id_or_url,
      "error": error_msg,
      "handoff": (
          build_native_handoff(
              model_id_or_url,
              tool_hint="cloud_uri",
              degraded_reasons=(error_msg,),
          ).to_dict()
      ),
  }


def resolve_cloud_uri_fastpath(
    model_id_or_url: str,
) -> dict[str, Any]:
  """Resolves a custom `cloud_uri://` URI via the optional overlay hook."""
  return _resolve_cloud_uri_uri(model_id_or_url)


def _parse_sexp(text: str) -> list[Any]:
  """Parses a KiCad S-expression document into nested Python lists."""
  stack: list[list[Any]] = [[]]
  for match in _SEXP_TOKEN_RE.finditer(text):
    tok = match.group(0)
    if tok == "(":
      new_list: list[Any] = []
      stack[-1].append(new_list)
      stack.append(new_list)
    elif tok == ")":
      if len(stack) > 1:
        stack.pop()
    elif tok.startswith('"') and tok.endswith('"'):
      stack[-1].append(tok[1:-1].replace('\\"', '"'))
    else:
      stack[-1].append(tok)
  return stack[0]


def _sexp_find_all(expr: Sequence[Any], tag: str) -> list[list[Any]]:
  return [
      item
      for item in expr
      if isinstance(item, list) and item and item[0] == tag
  ]


def _sexp_find_one(expr: Sequence[Any], tag: str) -> list[Any] | None:
  for item in expr:
    if isinstance(item, list) and item and item[0] == tag:
      return item
  return None


def parse_kicad_pcb(pcb_path: str | pathlib.Path) -> dict[str, Any]:
  """Parses a real `.kicad_pcb` S-expression board into a 2D/3D ECAD bundle."""
  text = pathlib.Path(pcb_path).read_text(encoding="utf-8", errors="replace")
  roots = _parse_sexp(text)
  board = roots[0] if roots and isinstance(roots[0], list) else []

  nets: dict[int, str] = {}
  for net_el in _sexp_find_all(board, "net"):
    if len(net_el) >= 3:
      try:
        nets[int(net_el[1])] = str(net_el[2])
      except ValueError:
        pass

  layers: list[dict[str, Any]] = []
  layers_el = _sexp_find_one(board, "layers")
  _layer_colors = {
      "F.Cu": "#e03e36",
      "In1.Cu": "#d9a520",
      "In2.Cu": "#2ca58d",
      "B.Cu": "#3b82f6",
      "F.SilkS": "#f8fafc",
      "F.Silkscreen": "#f8fafc",
      "B.SilkS": "#cbd5e1",
      "F.Mask": "#166534",
      "B.Mask": "#14532d",
      "Edge.Cuts": "#facc15",
  }
  if layers_el:
    for item in layers_el[1:]:
      if isinstance(item, list) and len(item) >= 3:
        lname = str(item[1])
        ltype = str(item[2])
        layers.append({
            "id": int(item[0]) if str(item[0]).isdigit() else len(layers),
            "name": lname,
            "type": ltype,
            "color": _layer_colors.get(lname, "#94a3b8"),
            "visible": True,
        })

  outline: list[dict[str, float]] = []
  for gr_line in _sexp_find_all(board, "gr_line"):
    layer_el = _sexp_find_one(gr_line, "layer")
    if layer_el and len(layer_el) >= 2 and str(layer_el[1]) == "Edge.Cuts":
      st = _sexp_find_one(gr_line, "start")
      en = _sexp_find_one(gr_line, "end")
      if st and en and len(st) >= 3 and len(en) >= 3:
        outline.append({
            "x1": float(st[1]),
            "y1": float(st[2]),
            "x2": float(en[1]),
            "y2": float(en[2]),
        })
  for gr_rect in _sexp_find_all(board, "gr_rect"):
    layer_el = _sexp_find_one(gr_rect, "layer")
    if layer_el and len(layer_el) >= 2 and str(layer_el[1]) == "Edge.Cuts":
      st = _sexp_find_one(gr_rect, "start")
      en = _sexp_find_one(gr_rect, "end")
      if st and en and len(st) >= 3 and len(en) >= 3:
        x1, y1 = float(st[1]), float(st[2])
        x2, y2 = float(en[1]), float(en[2])
        outline.extend([
            {"x1": x1, "y1": y1, "x2": x2, "y2": y1},
            {"x1": x2, "y1": y1, "x2": x2, "y2": y2},
            {"x1": x2, "y1": y2, "x2": x1, "y2": y2},
            {"x1": x1, "y1": y2, "x2": x1, "y2": y1},
        ])
  for gr_circle in _sexp_find_all(board, "gr_circle"):
    layer_el = _sexp_find_one(gr_circle, "layer")
    if layer_el and len(layer_el) >= 2 and str(layer_el[1]) == "Edge.Cuts":
      ct = _sexp_find_one(gr_circle, "center")
      en = _sexp_find_one(gr_circle, "end")
      if ct and en and len(ct) >= 3 and len(en) >= 3:
        cx, cy = float(ct[1]), float(ct[2])
        rad = math.hypot(float(en[1]) - cx, float(en[2]) - cy)
        segs = 64
        for s_i in range(segs):
          a0 = (2.0 * math.pi * s_i) / segs
          a1 = (2.0 * math.pi * (s_i + 1)) / segs
          outline.append({
              "x1": round(cx + rad * math.cos(a0), 4),
              "y1": round(cy + rad * math.sin(a0), 4),
              "x2": round(cx + rad * math.cos(a1), 4),
              "y2": round(cy + rad * math.sin(a1), 4),
          })

  traces: list[dict[str, Any]] = []
  for seg in _sexp_find_all(board, "segment"):
    st = _sexp_find_one(seg, "start")
    en = _sexp_find_one(seg, "end")
    wd = _sexp_find_one(seg, "width")
    ly = _sexp_find_one(seg, "layer")
    nt = _sexp_find_one(seg, "net")
    if st and en and len(st) >= 3 and len(en) >= 3:
      raw_net = str(nt[1]) if nt and len(nt) >= 2 else "0"
      net_name = (
          nets.get(int(raw_net), f"NET_{raw_net}")
          if raw_net.isdigit()
          else raw_net
      )
      traces.append({
          "x1": float(st[1]),
          "y1": float(st[2]),
          "x2": float(en[1]),
          "y2": float(en[2]),
          "width_mm": float(wd[1]) if wd and len(wd) >= 2 else 0.25,
          "layer": str(ly[1]) if ly and len(ly) >= 2 else "F.Cu",
          "net": net_name,
      })

  vias: list[dict[str, Any]] = []
  for via in _sexp_find_all(board, "via"):
    at = _sexp_find_one(via, "at")
    sz = _sexp_find_one(via, "size")
    dr = _sexp_find_one(via, "drill")
    nt = _sexp_find_one(via, "net")
    if at and len(at) >= 3:
      raw_net = str(nt[1]) if nt and len(nt) >= 2 else "0"
      net_name = (
          nets.get(int(raw_net), f"NET_{raw_net}")
          if raw_net.isdigit()
          else raw_net
      )
      vias.append({
          "x": float(at[1]),
          "y": float(at[2]),
          "size_mm": float(sz[1]) if sz and len(sz) >= 2 else 0.6,
          "drill_mm": float(dr[1]) if dr and len(dr) >= 2 else 0.3,
          "net": net_name,
      })

  components: list[dict[str, Any]] = []
  pads: list[dict[str, Any]] = []
  for fp in _sexp_find_all(board, "footprint"):
    at = _sexp_find_one(fp, "at")
    fx = float(at[1]) if at and len(at) >= 3 else 0.0
    fy = float(at[2]) if at and len(at) >= 3 else 0.0
    frot = float(at[3]) if at and len(at) >= 4 else 0.0
    rad = math.radians(-frot)
    cos_r, sin_r = math.cos(rad), math.sin(rad)

    refdes = ""
    value = ""
    for prop in _sexp_find_all(fp, "property"):
      if len(prop) >= 3:
        if prop[1] == "Reference":
          refdes = str(prop[2])
        elif prop[1] == "Value":
          value = str(prop[2])
    for fp_txt in _sexp_find_all(fp, "fp_text"):
      if len(fp_txt) >= 3:
        if fp_txt[1] == "reference" and not refdes:
          refdes = str(fp_txt[2])
        elif fp_txt[1] == "value" and not value:
          value = str(fp_txt[2])

    fp_layer_el = _sexp_find_one(fp, "layer")
    fp_layer = str(fp_layer_el[1]) if fp_layer_el else "F.Cu"
    fp_pads: list[dict[str, Any]] = []
    for pad in _sexp_find_all(fp, "pad"):
      pat = _sexp_find_one(pad, "at")
      psz = _sexp_find_one(pad, "size")
      pnt = _sexp_find_one(pad, "net")
      ply = _sexp_find_one(pad, "layers")
      if pat and len(pat) >= 3:
        lx, ly = float(pat[1]), float(pat[2])
        wx = fx + lx * cos_r - ly * sin_r
        wy = fy + lx * sin_r + ly * cos_r
        pw = float(psz[1]) if psz and len(psz) >= 3 else 0.8
        ph = float(psz[2]) if psz and len(psz) >= 3 else 0.8
        p_net = str(pnt[2]) if pnt and len(pnt) >= 3 else ""
        p_layers = [str(x) for x in ply[1:]] if ply else [fp_layer]
        pad_obj = {
            "refdes": refdes,
            "pin": str(pad[1]) if len(pad) >= 2 else "",
            "x": round(wx, 4),
            "y": round(wy, 4),
            "w_mm": pw,
            "h_mm": ph,
            "shape": str(pad[3]) if len(pad) >= 4 else "rect",
            "net": p_net,
            "layer": p_layers[0] if p_layers else fp_layer,
        }
        pads.append(pad_obj)
        fp_pads.append(pad_obj)

    if fp_pads:
      min_x = min(p["x"] - 0.5 * p["w_mm"] for p in fp_pads) - 0.5
      max_x = max(p["x"] + 0.5 * p["w_mm"] for p in fp_pads) + 0.5
      min_y = min(p["y"] - 0.5 * p["h_mm"] for p in fp_pads) - 0.5
      max_y = max(p["y"] + 0.5 * p["h_mm"] for p in fp_pads) + 0.5
    else:
      min_x, max_x, min_y, max_y = fx - 2.0, fx + 2.0, fy - 2.0, fy + 2.0

    components.append({
        "refdes": refdes or f"U{len(components) + 1}",
        "value": value,
        "footprint": str(fp[1]) if len(fp) >= 2 else "",
        "x": fx,
        "y": fy,
        "rotation_deg": frot,
        "layer": fp_layer,
        "bbox_mm": [
            round(min_x, 3),
            round(min_y, 3),
            round(max_x, 3),
            round(max_y, 3),
        ],
        "nets": sorted({p["net"] for p in fp_pads if p["net"]}),
    })

  all_xs = [seg["x1"] for seg in outline] + [seg["x2"] for seg in outline]
  all_ys = [seg["y1"] for seg in outline] + [seg["y2"] for seg in outline]
  if not all_xs:
    all_xs = [p["x"] for p in pads] or [0.0, 50.0]
    all_ys = [p["y"] for p in pads] or [0.0, 35.0]

  cu_layers = [ly for ly in layers if ly["name"].endswith(".Cu")]
  if not cu_layers:
    cu_layers = [{"name": "F.Cu"}, {"name": "B.Cu"}]
  stackup: list[dict[str, Any]] = [
      {
          "name": "F.Mask",
          "kind": "soldermask",
          "thickness_mm": 0.025,
          "color": "#166534",
      },
  ]
  for idx, cu in enumerate(cu_layers):
    stackup.append({
        "name": cu["name"],
        "kind": "copper",
        "thickness_mm": 0.035,
        "color": _layer_colors.get(cu["name"], "#d97706"),
    })
    if idx < len(cu_layers) - 1:
      stackup.append({
          "name": f"FR4_Core_{idx + 1}",
          "kind": "dielectric",
          "thickness_mm": 0.45 if len(cu_layers) > 2 else 1.5,
          "er": 4.2,
          "color": "#4d5d3b",
      })
  stackup.append({
      "name": "B.Mask",
      "kind": "soldermask",
      "thickness_mm": 0.025,
      "color": "#14532d",
  })

  return {
      "board_name": pathlib.Path(pcb_path).stem,
      "source_file": str(pcb_path),
      "bounds_mm": [min(all_xs), min(all_ys), max(all_xs), max(all_ys)],
      "layers": layers,
      "stackup": stackup,
      "outline": outline,
      "traces": traces,
      "vias": vias,
      "pads": pads,
      "components": components,
      "nets": sorted({v for v in nets.values() if v}),
      "drc_markers": [],
  }


def _kicad_sym_to_sheet(
    lx: float,
    ly: float,
    sx: float,
    sy: float,
    ang_deg: float,
    mirror: str = "",
) -> tuple[float, float]:
  """Transforms KiCad lib_symbol local (Y-up) coords into sheet (Y-down) mm."""
  x, y = lx, ly
  if mirror == "x":
    y = -y
  elif mirror == "y":
    x = -x
  rad = math.radians(ang_deg)
  ca, sa = math.cos(rad), math.sin(rad)
  rx = x * ca - y * sa
  ry = x * sa + y * ca
  return (sx + rx, sy - ry)


def parse_kicad_sch(sch_path: str | pathlib.Path) -> dict[str, Any]:
  """Parses a real `.kicad_sch` S-expression schematic with full lib_symbols."""
  text = pathlib.Path(sch_path).read_text(encoding="utf-8", errors="replace")
  roots = _parse_sexp(text)
  sch = roots[0] if roots and isinstance(roots[0], list) else []

  # 1. Parse embedded `lib_symbols` for real IC bodies, passive graphics & pins.
  lib_defs: dict[str, dict[str, Any]] = {}
  lib_sec = _sexp_find_one(sch, "lib_symbols")
  if lib_sec:
    for lsym in _sexp_find_all(lib_sec, "symbol"):
      if len(lsym) < 2 or not isinstance(lsym[1], str):
        continue
      lib_id = str(lsym[1])
      rects: list[dict[str, Any]] = []
      polylines: list[dict[str, Any]] = []
      circles: list[dict[str, Any]] = []
      pins: list[dict[str, Any]] = []

      # KiCad puts graphics & pins inside nested unit sub-symbols (e.g. R_H_0_1)
      sub_blocks = [lsym] + _sexp_find_all(lsym, "symbol")
      for blk in sub_blocks:
        for r in _sexp_find_all(blk, "rectangle"):
          st = _sexp_find_one(r, "start")
          en = _sexp_find_one(r, "end")
          fill_el = _sexp_find_one(r, "fill")
          fill_type = "none"
          if fill_el:
            ft = _sexp_find_one(fill_el, "type")
            if ft and len(ft) >= 2:
              fill_type = str(ft[1])
          if st and en and len(st) >= 3 and len(en) >= 3:
            rects.append({
                "x1": float(st[1]),
                "y1": float(st[2]),
                "x2": float(en[1]),
                "y2": float(en[2]),
                "fill": fill_type,
            })
        for pl in _sexp_find_all(blk, "polyline"):
          pts_el = _sexp_find_one(pl, "pts")
          if pts_el:
            xys = _sexp_find_all(pts_el, "xy")
            if len(xys) >= 2:
              polylines.append({
                  "pts": [
                      [float(p[1]), float(p[2])] for p in xys if len(p) >= 3
                  ],
              })
        for ci in _sexp_find_all(blk, "circle"):
          ctr = _sexp_find_one(ci, "center")
          rad = _sexp_find_one(ci, "radius")
          if ctr and rad and len(ctr) >= 3 and len(rad) >= 2:
            circles.append({
                "cx": float(ctr[1]),
                "cy": float(ctr[2]),
                "r": float(rad[1]),
            })
        for pin in _sexp_find_all(blk, "pin"):
          at = _sexp_find_one(pin, "at")
          len_el = _sexp_find_one(pin, "length")
          name_el = _sexp_find_one(pin, "name")
          num_el = _sexp_find_one(pin, "number")
          if not at or len(at) < 3:
            continue
          px, py = float(at[1]), float(at[2])
          pang = float(at[3]) if len(at) >= 4 else 0.0
          plen = float(len_el[1]) if (len_el and len(len_el) >= 2) else 2.54
          pname = str(name_el[1]) if (name_el and len(name_el) >= 2) else ""
          pnum = str(num_el[1]) if (num_el and len(num_el) >= 2) else ""
          hide_name = (
              pname == "~"
              or bool(
                  name_el
                  and _sexp_find_one(
                      _sexp_find_one(name_el, "effects") or [], "hide"
                  )
              )
              or bool(name_el and _sexp_find_one(name_el, "hide"))
          )
          hide_num = (
              pnum == "~"
              or bool(
                  num_el
                  and _sexp_find_one(
                      _sexp_find_one(num_el, "effects") or [], "hide"
                  )
              )
              or bool(num_el and _sexp_find_one(num_el, "hide"))
          )
          pins.append({
              "x": px,
              "y": py,
              "ang": pang,
              "len": plen,
              "name": "" if hide_name else pname,
              "num": "" if hide_num else pnum,
          })

      lib_defs[lib_id] = {
          "rects": rects,
          "polylines": polylines,
          "circles": circles,
          "pins": pins,
      }

  wires: list[dict[str, Any]] = []
  for wire in _sexp_find_all(sch, "wire"):
    pts_el = _sexp_find_one(wire, "pts")
    if pts_el:
      xys = _sexp_find_all(pts_el, "xy")
      if len(xys) >= 2:
        wires.append({
            "x1": float(xys[0][1]),
            "y1": float(xys[0][2]),
            "x2": float(xys[1][1]),
            "y2": float(xys[1][2]),
            "net": "",
        })

  labels: list[dict[str, Any]] = []
  for tag in ("label", "global_label", "net_label", "hierarchical_label"):
    for lbl in _sexp_find_all(sch, tag):
      at = _sexp_find_one(lbl, "at")
      if at and len(lbl) >= 2 and len(at) >= 3:
        ang = float(at[3]) if len(at) >= 4 else 0.0
        eff = _sexp_find_one(lbl, "effects") or []
        just_el = _sexp_find_one(eff, "justify")
        just_tokens = [str(t) for t in (just_el[1:] if just_el else [])]
        justify = (
            "right"
            if ("right" in just_tokens or abs(ang - 180.0) < 1.0)
            else "left"
        )
        font_el = _sexp_find_one(eff, "font") or []
        size_el = _sexp_find_one(font_el, "size")
        size_mm = float(size_el[1]) if (size_el and len(size_el) >= 2) else 1.27
        labels.append({
            "name": str(lbl[1]),
            "x": float(at[1]),
            "y": float(at[2]),
            "angle": ang,
            "justify": justify,
            "size_mm": size_mm,
            "kind": tag,
        })

  # Propagate net labels onto touching orthogonal wire segments.
  for _ in range(4):
    for wire in wires:
      if wire["net"]:
        continue
      for lbl in labels:
        if (
            abs(wire["x1"] - lbl["x"]) < 1.5
            and abs(wire["y1"] - lbl["y"]) < 1.5
        ) or (
            abs(wire["x2"] - lbl["x"]) < 1.5
            and abs(wire["y2"] - lbl["y"]) < 1.5
        ):
          wire["net"] = lbl["name"]
          break
      if wire["net"]:
        continue
      for other in wires:
        if not other["net"]:
          continue
        pts_a = ((wire["x1"], wire["y1"]), (wire["x2"], wire["y2"]))
        pts_b = ((other["x1"], other["y1"]), (other["x2"], other["y2"]))
        matched = False
        for pa in pts_a:
          for pb in pts_b:
            if abs(pa[0] - pb[0]) < 0.6 and abs(pa[1] - pb[1]) < 0.6:
              matched = True
              break
          if matched:
            break
        if matched:
          wire["net"] = other["net"]
          break

  # Optional top-level sheet text annotations / zone labels
  texts: list[dict[str, Any]] = []
  for txt in _sexp_find_all(sch, "text"):
    at = _sexp_find_one(txt, "at")
    if at and len(txt) >= 2 and len(at) >= 3:
      eff = _sexp_find_one(txt, "effects") or []
      font_el = _sexp_find_one(eff, "font") or []
      size_el = _sexp_find_one(font_el, "size")
      size_mm = float(size_el[1]) if (size_el and len(size_el) >= 2) else 1.6
      texts.append({
          "text": str(txt[1]),
          "x": float(at[1]),
          "y": float(at[2]),
          "size_mm": size_mm,
      })

  symbols: list[dict[str, Any]] = []
  for sym in _sexp_find_all(sch, "symbol"):
    lib_id_el = _sexp_find_one(sym, "lib_id")
    at = _sexp_find_one(sym, "at")
    if not lib_id_el or not at or len(at) < 3:
      continue
    lib_id = str(lib_id_el[1])
    sx, sy = float(at[1]), float(at[2])
    sang = float(at[3]) if len(at) >= 4 else 0.0
    mir_el = _sexp_find_one(sym, "mirror")
    mirror = str(mir_el[1]) if (mir_el and len(mir_el) >= 2) else ""

    refdes = ""
    value = ""
    ref_pos: list[float] | None = None
    val_pos: list[float] | None = None
    for prop in _sexp_find_all(sym, "property"):
      if len(prop) >= 3:
        pat = _sexp_find_one(prop, "at")
        peff = _sexp_find_one(prop, "effects") or []
        hidden = bool(_sexp_find_one(peff, "hide"))
        if prop[1] == "Reference":
          refdes = str(prop[2])
          if pat and len(pat) >= 3 and not hidden:
            ref_pos = [float(pat[1]), float(pat[2])]
        elif prop[1] == "Value":
          value = str(prop[2])
          if pat and len(pat) >= 3 and not hidden:
            val_pos = [float(pat[1]), float(pat[2])]

    # Transform embedded lib_symbol graphics & pins into sheet mm coordinates
    ldef = lib_defs.get(lib_id)
    shapes: list[dict[str, Any]] = []
    out_pins: list[dict[str, Any]] = []
    bxs: list[float] = []
    bys: list[float] = []
    if ldef is not None:
      for r in ldef["rects"]:
        x1, y1 = _kicad_sym_to_sheet(r["x1"], r["y1"], sx, sy, sang, mirror)
        x2, y2 = _kicad_sym_to_sheet(r["x2"], r["y2"], sx, sy, sang, mirror)
        shapes.append({
            "kind": "rect",
            "x1": round(min(x1, x2), 3),
            "y1": round(min(y1, y2), 3),
            "x2": round(max(x1, x2), 3),
            "y2": round(max(y1, y2), 3),
            "fill": r["fill"],
        })
        bxs.extend([x1, x2])
        bys.extend([y1, y2])
      for pl in ldef["polylines"]:
        tpts = []
        for pt in pl["pts"]:
          tx, ty = _kicad_sym_to_sheet(pt[0], pt[1], sx, sy, sang, mirror)
          tpts.append([round(tx, 3), round(ty, 3)])
          bxs.append(tx)
          bys.append(ty)
        if len(tpts) >= 2:
          shapes.append({"kind": "poly", "pts": tpts})
      for ci in ldef["circles"]:
        cx, cy = _kicad_sym_to_sheet(ci["cx"], ci["cy"], sx, sy, sang, mirror)
        cr = ci["r"]
        shapes.append({
            "kind": "circle",
            "cx": round(cx, 3),
            "cy": round(cy, 3),
            "r": round(cr, 3),
        })
        bxs.extend([cx - cr, cx + cr])
        bys.extend([cy - cr, cy + cr])
      for pin in ldef["pins"]:
        px1, py1 = _kicad_sym_to_sheet(pin["x"], pin["y"], sx, sy, sang, mirror)
        prad = math.radians(pin["ang"])
        ex_loc = pin["x"] + math.cos(prad) * pin["len"]
        ey_loc = pin["y"] + math.sin(prad) * pin["len"]
        px2, py2 = _kicad_sym_to_sheet(ex_loc, ey_loc, sx, sy, sang, mirror)
        out_pins.append({
            "x1": round(px1, 3),
            "y1": round(py1, 3),
            "x2": round(px2, 3),
            "y2": round(py2, 3),
            "name": pin["name"],
            "num": pin["num"],
        })
        bxs.extend([px1, px2])
        bys.extend([py1, py2])

    sw = (
        (max(bxs) - min(bxs))
        if bxs
        else (16.0 if refdes.startswith("U") else 10.0)
    )
    sh = (
        (max(bys) - min(bys))
        if bys
        else (14.0 if refdes.startswith("U") else 7.0)
    )
    sym_entry: dict[str, Any] = {
        "refdes": refdes or f"SYM{len(symbols) + 1}",
        "value": value,
        "lib_id": lib_id,
        "x": round(sx, 3),
        "y": round(sy, 3),
        "w": round(max(4.0, sw), 3),
        "h": round(max(4.0, sh), 3),
        "shapes": shapes,
        "pins": out_pins,
    }
    if ref_pos is not None:
      sym_entry["ref_pos"] = [round(ref_pos[0], 3), round(ref_pos[1], 3)]
    if val_pos is not None:
      sym_entry["val_pos"] = [round(val_pos[0], 3), round(val_pos[1], 3)]
    symbols.append(sym_entry)

  junctions: list[dict[str, float]] = []
  for junc in _sexp_find_all(sch, "junction"):
    at = _sexp_find_one(junc, "at")
    if at and len(at) >= 3:
      junctions.append({"x": float(at[1]), "y": float(at[2])})

  xs = (
      [w["x1"] for w in wires]
      + [w["x2"] for w in wires]
      + [s["x"] - s["w"] * 0.5 for s in symbols]
      + [s["x"] + s["w"] * 0.5 for s in symbols]
      + [label["x"] for label in labels]
      + [t["x"] for t in texts]
      + [t["x"] + len(t["text"]) * t["size_mm"] * 0.7 for t in texts]
  ) or [0.0, 200.0]
  ys = (
      [w["y1"] for w in wires]
      + [w["y2"] for w in wires]
      + [s["y"] - s["h"] * 0.5 for s in symbols]
      + [s["y"] + s["h"] * 0.5 for s in symbols]
      + [label["y"] for label in labels]
      + [t["y"] - t["size_mm"] for t in texts]
      + [t["y"] + t["size_mm"] for t in texts]
  ) or [0.0, 120.0]

  # Respect declared KiCad paper size (e.g. A4/A3/A2) if all content fits cleanly,
  # or expand to contain all content + texts with generous drafting margin.
  paper_sizes = {
      "A4": (297.0, 210.0),
      "A3": (420.0, 297.0),
      "A2": (594.0, 420.0),
      "A1": (841.0, 594.0),
      "USLetter": (279.4, 215.9),
      "USLegal": (355.6, 215.9),
  }
  b_x0 = min(xs) - 20.0
  b_y0 = min(ys) - 20.0
  b_x1 = max(xs) + 20.0
  b_y1 = max(ys) + 20.0
  paper_el = _sexp_find_one(sch, "paper")
  if paper_el and len(paper_el) >= 2:
    pname = str(paper_el[1])
    if pname in paper_sizes:
      pw, ph = paper_sizes[pname]
      b_x0 = min(0.0, b_x0)
      b_y0 = min(0.0, b_y0)
      b_x1 = max(pw, b_x1)
      b_y1 = max(ph, b_y1)

  return {
      "sheets": [{
          "sheet_id": "sheet_1",
          "title": pathlib.Path(sch_path).stem,
          "bounds": [b_x0, b_y0, b_x1, b_y1],
          "symbols": symbols,
          "wires": wires,
          "labels": labels,
          "junctions": junctions,
          "texts": texts,
      }],
      "source_file": str(sch_path),
  }


_DXF_MTEXT_TOKEN_RE = re.compile(
    r"\\\\|\\\{|\\\}|\\~|\\P|\\[LlOoKk]"
    r"|\\S([^;^#/]+)[#^/]([^;]*);"
    r"|\\[ACFfHQTpWacfhqtpw][^;]*;"
    r"|[{}]"
)
_DXF_SPECIAL_CHAR_RE = re.compile(r"%%([cCdDpP%])")
_DXF_INSUNITS: Mapping[int, str] = types.MappingProxyType({
    1: "in",
    2: "ft",
    4: "mm",
    5: "cm",
    6: "m",
})
_DXF_ACI_COLORS: Mapping[int, str] = types.MappingProxyType({
    1: "#ef4444",
    2: "#eab308",
    3: "#22c55e",
    4: "#06b6d4",
    5: "#60a5fa",
    6: "#e879f9",
    7: "#e2e8f0",
    8: "#94a3b8",
    9: "#cbd5e1",
})
_DXF_MTEXT_ATTACHMENT: Mapping[int, tuple[str, str]] = types.MappingProxyType({
    1: ("left", "top"),
    2: ("center", "top"),
    3: ("right", "top"),
    4: ("left", "middle"),
    5: ("center", "middle"),
    6: ("right", "middle"),
    7: ("left", "bottom"),
    8: ("center", "bottom"),
    9: ("right", "bottom"),
})
_DXF_FALLBACK_PALETTE: tuple[str, ...] = (
    "#38bdf8",
    "#f59e0b",
    "#22c55e",
    "#e879f9",
    "#f87171",
    "#94a3b8",
)
_MAX_DXF_BLOCK_DEPTH = 4
_MAX_DXF_BLOCK_VISITS = 50_000
_MAX_DXF_EXPANDED_ENTITIES = 200_000


@dataclasses.dataclass
class _DxfExpandBudget:
  """Tracks bounded block visits and emitted entities during DXF expansion.

  Nested block expansion (`depth > 0`) raises `ValueError` if it exceeds
  `max_visits` (protecting against exponential INSERT block bombs), while
  exceeding `max_emitted` gracefully truncates the preview with a warning so
  large legitimate drawings still render in the 2D viewer.
  """

  visits: int = 0
  block_visits: int = 0
  emitted: int = 0
  max_visits: int = dataclasses.field(
      default_factory=lambda: _MAX_DXF_BLOCK_VISITS
  )
  max_emitted: int = dataclasses.field(
      default_factory=lambda: _MAX_DXF_EXPANDED_ENTITIES
  )
  truncated: bool = False
  truncation_reason: str = ""

  def record_visit(self, *, depth: int = 0) -> bool:
    if self.truncated or self.emitted >= self.max_emitted:
      self.truncated = True
      if not self.truncation_reason:
        self.truncation_reason = (
            f"DXF preview truncated at {self.max_emitted} entities to keep"
            " interactive 2D rendering responsive."
        )
      return False
    self.visits += 1
    if depth > 0:
      self.block_visits += 1
      if self.block_visits > self.max_visits:
        raise ValueError(
            f"DXF block entity visit budget exceeded ({self.max_visits})."
        )
    return True

  def record_emitted(self, count: int) -> int:
    if count <= 0:
      return 0
    remaining = self.max_emitted - self.emitted
    if count > remaining:
      self.truncated = True
      if not self.truncation_reason:
        self.truncation_reason = (
            f"DXF preview truncated at {self.max_emitted} entities to keep"
            " interactive 2D rendering responsive."
        )
      kept = max(0, remaining)
      self.emitted += kept
      return kept
    self.emitted += count
    return count


def _try_dxf_float(raw_value: str) -> float | None:
  """Parses a single finite float string, returning `None` if invalid."""
  try:
    value = float(raw_value)
  except ValueError:
    return None
  return value if math.isfinite(value) else None


def _safe_dxf_float(
    props: Mapping[int, Sequence[str]],
    code: int,
    default: float = 0.0,
) -> float:
  """Parses the first float value for a DXF group code, falling back safely."""
  raw = props.get(code)
  if not raw:
    return default
  parsed = _try_dxf_float(raw[0])
  return parsed if parsed is not None else default


def _safe_dxf_int(
    props: Mapping[int, Sequence[str]],
    code: int,
    default: int = 0,
) -> int:
  """Parses the first integer value for a DXF group code, falling back safely."""
  raw = props.get(code)
  if not raw:
    return default
  parsed = _try_dxf_float(raw[0])
  if parsed is None:
    return default
  try:
    return int(parsed)
  except (ValueError, OverflowError):
    return default


def _replace_dxf_mtext_token(match: re.Match[str]) -> str:
  """Strips DXF MTEXT formatting codes while preserving literal text."""
  token = match.group(0)
  if token == "\\\\":
    return "\\"
  if token == "\\{":
    return "{"
  if token == "\\}":
    return "}"
  if token in ("\\~", "\\P"):
    return " "
  if match.group(1) is not None:
    numerator = match.group(1)
    denominator = match.group(2) or ""
    return f"{numerator}/{denominator}" if denominator else numerator
  return ""


def _replace_dxf_special_char(match: re.Match[str]) -> str:
  """Translates DXF `%%` character escapes to their standard symbols."""
  code = match.group(1).lower()
  if code == "c":
    return "Ø"
  if code == "d":
    return "°"
  if code == "p":
    return "±"
  return "%"


def _clean_dxf_text(raw: str) -> str:
  """Normalizes DXF TEXT/MTEXT control sequences to clean display text."""
  cleaned = _DXF_MTEXT_TOKEN_RE.sub(_replace_dxf_mtext_token, raw)
  cleaned = _DXF_SPECIAL_CHAR_RE.sub(_replace_dxf_special_char, cleaned)
  return cleaned.strip()


@dataclasses.dataclass(frozen=True)
class _DxfAffine2D:
  """Immutable 2D affine transform (`[a b tx; c d ty; 0 0 1]`)."""

  a: float = 1.0
  b: float = 0.0
  c: float = 0.0
  d: float = 1.0
  tx: float = 0.0
  ty: float = 0.0

  @classmethod
  def from_block_insert(
      cls,
      base_x: float,
      base_y: float,
      ins_x: float,
      ins_y: float,
      sx: float = 1.0,
      sy: float = 1.0,
      rot_deg: float = 0.0,
  ) -> _DxfAffine2D:
    """Builds the affine matrix mapping block-local space to parent space."""
    if abs(rot_deg) > 1e-9:
      rad = math.radians(rot_deg)
      cos_a = math.cos(rad)
      sin_a = math.sin(rad)
    else:
      cos_a = 1.0
      sin_a = 0.0
    a = cos_a * sx
    b = -sin_a * sy
    c = sin_a * sx
    d = cos_a * sy
    tx = ins_x - (a * base_x + b * base_y)
    ty = ins_y - (c * base_x + d * base_y)
    return cls(a=a, b=b, c=c, d=d, tx=tx, ty=ty)

  def compose(self, child: _DxfAffine2D) -> _DxfAffine2D:
    """Returns `self ∘ child` (applies `child`, then `self`)."""
    return _DxfAffine2D(
        a=self.a * child.a + self.b * child.c,
        b=self.a * child.b + self.b * child.d,
        c=self.c * child.a + self.d * child.c,
        d=self.c * child.b + self.d * child.d,
        tx=self.a * child.tx + self.b * child.ty + self.tx,
        ty=self.c * child.tx + self.d * child.ty + self.ty,
    )

  def apply(self, x: float, y: float) -> tuple[float, float]:
    """Transforms a 2D point `(x, y)`."""
    return self.a * x + self.b * y + self.tx, self.c * x + self.d * y + self.ty

  def apply_vec(self, vx: float, vy: float) -> tuple[float, float]:
    """Transforms a 2D direction vector `(vx, vy)` without translation."""
    return self.a * vx + self.b * vy, self.c * vx + self.d * vy

  @property
  def determinant(self) -> float:
    return self.a * self.d - self.b * self.c

  @property
  def y_scale(self) -> float:
    return math.hypot(self.b, self.d)

  @property
  def avg_scale(self) -> float:
    return 0.5 * (math.hypot(self.a, self.c) + self.y_scale)


def _parse_dxf_sections(
    pairs: Sequence[tuple[int, str]],
) -> tuple[
    dict[str, dict[int, list[str]]],
    dict[str, tuple[str, bool]],
    dict[str, tuple[float, float, list[tuple[str, dict[int, list[str]]]]]],
    list[tuple[str, dict[int, list[str]]]],
]:
  """Splits DXF group-code pairs into HEADER, LAYER table, BLOCKS, ENTITIES."""
  header_vars: dict[str, dict[int, list[str]]] = {}
  layer_table: dict[str, tuple[str, bool]] = {}
  blocks: dict[
      str, tuple[float, float, list[tuple[str, dict[int, list[str]]]]]
  ] = {}
  model_entities: list[tuple[str, dict[int, list[str]]]] = []

  section: str | None = None
  idx = 0
  total = len(pairs)
  while idx < total:
    code, val = pairs[idx]
    if code == 0 and val == "SECTION":
      if idx + 1 < total and pairs[idx + 1][0] == 2:
        section = pairs[idx + 1][1]
        idx += 2
        continue
    if code == 0 and val == "ENDSEC":
      section = None
      idx += 1
      continue

    if section == "HEADER":
      if code == 9:
        var_name = val
        var_props: dict[int, list[str]] = {}
        idx += 1
        while idx < total and pairs[idx][0] not in (0, 9):
          var_props.setdefault(pairs[idx][0], []).append(pairs[idx][1])
          idx += 1
        header_vars[var_name] = var_props
        continue
      idx += 1
      continue

    if section == "TABLES":
      if code == 0 and val == "TABLE":
        table_name = ""
        idx += 1
        while idx < total and not (
            pairs[idx][0] == 0 and pairs[idx][1] in ("ENDTAB", "ENDSEC")
        ):
          t_code, t_val = pairs[idx]
          if t_code == 2 and not table_name:
            table_name = t_val
            idx += 1
            continue
          if table_name == "LAYER" and t_code == 0 and t_val == "LAYER":
            l_props: dict[int, list[str]] = {}
            idx += 1
            while idx < total and pairs[idx][0] != 0:
              l_props.setdefault(pairs[idx][0], []).append(pairs[idx][1])
              idx += 1
            lname = l_props.get(2, [""])[0]
            if lname:
              raw_aci = _safe_dxf_int(l_props, 62, 7)
              flags = _safe_dxf_int(l_props, 70, 0)
              visible = raw_aci > 0 and not (flags & 1)
              hex_color = _DXF_ACI_COLORS.get(abs(raw_aci), "")
              layer_table[lname] = (hex_color, visible)
            continue
          idx += 1
        if idx < total and pairs[idx][0] == 0 and pairs[idx][1] == "ENDTAB":
          idx += 1
        continue
      idx += 1
      continue

    if section == "BLOCKS":
      if code == 0 and val == "BLOCK":
        blk_props: dict[int, list[str]] = {}
        idx += 1
        while idx < total and pairs[idx][0] != 0:
          blk_props.setdefault(pairs[idx][0], []).append(pairs[idx][1])
          idx += 1
        blk_name = blk_props.get(2, [""])[0]
        base_x = _safe_dxf_float(blk_props, 10, 0.0)
        base_y = _safe_dxf_float(blk_props, 20, 0.0)
        blk_ents: list[tuple[str, dict[int, list[str]]]] = []
        while idx < total and not (
            pairs[idx][0] == 0 and pairs[idx][1] in ("ENDBLK", "ENDSEC")
        ):
          if pairs[idx][0] == 0:
            etype = pairs[idx][1]
            e_props: dict[int, list[str]] = {}
            idx += 1
            while idx < total and pairs[idx][0] != 0:
              e_props.setdefault(pairs[idx][0], []).append(pairs[idx][1])
              idx += 1
            blk_ents.append((etype, e_props))
            continue
          idx += 1
        if blk_name and not blk_name.startswith(
            ("*Model_Space", "*Paper_Space")
        ):
          blocks[blk_name] = (base_x, base_y, blk_ents)
        if idx < total and pairs[idx][0] == 0 and pairs[idx][1] == "ENDBLK":
          idx += 1
          while idx < total and pairs[idx][0] != 0:
            idx += 1
        continue
      idx += 1
      continue

    if section == "ENTITIES":
      if code == 0:
        etype = val
        e_props = {}
        idx += 1
        while idx < total and pairs[idx][0] != 0:
          e_props.setdefault(pairs[idx][0], []).append(pairs[idx][1])
          idx += 1
        model_entities.append((etype, e_props))
        continue
      idx += 1
      continue

    idx += 1

  return header_vars, layer_table, blocks, model_entities


def _build_dxf_arrowhead_polygon(
    tip_x: float,
    tip_y: float,
    dir_x: float,
    dir_y: float,
    length: float,
    layer: str,
) -> dict[str, Any]:
  """Builds a standard 3:1 filled DXF arrowhead triangle pointing at tip."""
  half_width = length / 6.0
  base_x = tip_x + dir_x * length
  base_y = tip_y + dir_y * length
  perp_x = -dir_y * half_width
  perp_y = dir_x * half_width
  return {
      "kind": "polygon",
      "layer": layer,
      "points": [
          [tip_x, tip_y],
          [base_x + perp_x, base_y + perp_y],
          [base_x - perp_x, base_y - perp_y],
      ],
      "filled": True,
  }


def _synthesize_fallback_dxf_dimension(
    props: Mapping[int, Sequence[str]],
    layer: str,
    header_vars: Mapping[str, Mapping[int, Sequence[str]]],
) -> list[dict[str, Any]]:
  """Synthesizes native-scaled DXF dimension geometry when no `*D` block exists."""
  measurement_sys = _safe_dxf_int(header_vars.get("$MEASUREMENT", {}), 70, 1)
  default_txt = 0.18 if measurement_sys == 0 else 2.5
  raw_scale = _safe_dxf_float(header_vars.get("$DIMSCALE", {}), 40, 1.0)
  dimscale = raw_scale if raw_scale > 0.0 else 1.0
  dimtxt = (
      _safe_dxf_float(header_vars.get("$DIMTXT", {}), 40, default_txt)
      * dimscale
  )
  dimasz = (
      _safe_dxf_float(header_vars.get("$DIMASZ", {}), 40, default_txt)
      * dimscale
  )
  dimexe = (
      _safe_dxf_float(header_vars.get("$DIMEXE", {}), 40, default_txt * 0.5)
      * dimscale
  )
  dimexo = (
      _safe_dxf_float(header_vars.get("$DIMEXO", {}), 40, default_txt * 0.25)
      * dimscale
  )
  dimgap = (
      abs(
          _safe_dxf_float(header_vars.get("$DIMGAP", {}), 40, default_txt * 0.5)
      )
      * dimscale
  )
  dimdec = max(0, min(8, _safe_dxf_int(header_vars.get("$DIMDEC", {}), 70, 2)))

  dim_type = _safe_dxf_int(props, 70, 0) & 0x0F
  raw_override = props.get(1, [""])[0]
  has_actual = 42 in props
  actual_val = _safe_dxf_float(props, 42, 0.0) if has_actual else None

  def _format_dim_label(measured: float, prefix: str = "") -> str:
    value_str = f"{measured:.{dimdec}f}"
    if not raw_override or raw_override == "<>":
      return f"{prefix}{value_str}"
    if "<>" in raw_override:
      return _clean_dxf_text(raw_override.replace("<>", value_str))
    return _clean_dxf_text(raw_override)

  out: list[dict[str, Any]] = []

  if dim_type in (3, 4):
    # Diameter (3) or Radius (4) dimension using (10,20) and (15,25).
    p1_x = _safe_dxf_float(props, 10, 0.0)
    p1_y = _safe_dxf_float(props, 20, 0.0)
    p2_x = _safe_dxf_float(props, 15, p1_x)
    p2_y = _safe_dxf_float(props, 25, p1_y)
    dx = p2_x - p1_x
    dy = p2_y - p1_y
    seg_len = math.hypot(dx, dy)
    if seg_len <= 1e-9:
      return out
    ux, uy = dx / seg_len, dy / seg_len
    out.append({
        "kind": "line",
        "layer": layer,
        "x1": p1_x,
        "y1": p1_y,
        "x2": p2_x,
        "y2": p2_y,
    })
    if dimasz > 0.0 and seg_len >= dimasz * 1.5:
      out.append(
          _build_dxf_arrowhead_polygon(p2_x, p2_y, -ux, -uy, dimasz, layer)
      )
      if dim_type == 3:
        out.append(
            _build_dxf_arrowhead_polygon(p1_x, p1_y, ux, uy, dimasz, layer)
        )
    mid_x = _safe_dxf_float(props, 11, 0.5 * (p1_x + p2_x))
    mid_y = _safe_dxf_float(props, 21, 0.5 * (p1_y + p2_y))
    measured = actual_val if actual_val is not None else seg_len
    prefix = "Ø" if dim_type == 3 else "R"
    label = _format_dim_label(measured, prefix=prefix)
    if label:
      out.append({
          "kind": "text",
          "layer": layer,
          "x": mid_x,
          "y": mid_y,
          "text": label,
          "height": dimtxt,
          "align": "center",
          "baseline": "middle",
      })
    return out

  if dim_type not in (0, 1):
    return out

  # Linear/Rotated (0) or Aligned (1) dimension.
  p1_x = _safe_dxf_float(props, 13, 0.0)
  p1_y = _safe_dxf_float(props, 23, 0.0)
  p2_x = _safe_dxf_float(props, 14, 0.0)
  p2_y = _safe_dxf_float(props, 24, 0.0)
  anchor_x = _safe_dxf_float(props, 10, p2_x)
  anchor_y = _safe_dxf_float(props, 20, p2_y)

  if dim_type == 1:
    span_x = p2_x - p1_x
    span_y = p2_y - p1_y
    span_len = math.hypot(span_x, span_y)
    if span_len <= 1e-9:
      return out
    ux, uy = span_x / span_len, span_y / span_len
    angle_deg = math.degrees(math.atan2(uy, ux))
  else:
    angle_deg = _safe_dxf_float(props, 50, 0.0)
    rad = math.radians(angle_deg)
    ux, uy = math.cos(rad), math.sin(rad)

  nx, ny = -uy, ux
  d1 = (anchor_x - p1_x) * nx + (anchor_y - p1_y) * ny
  d2 = (anchor_x - p2_x) * nx + (anchor_y - p2_y) * ny
  q1_x, q1_y = p1_x + d1 * nx, p1_y + d1 * ny
  q2_x, q2_y = p2_x + d2 * nx, p2_y + d2 * ny

  # Extension lines offset from definition points by dimexo and past by dimexe.
  for orig_x, orig_y, proj_x, proj_y, proj_d in (
      (p1_x, p1_y, q1_x, q1_y, d1),
      (p2_x, p2_y, q2_x, q2_y, d2),
  ):
    if abs(proj_d) > 1e-9:
      sign = 1.0 if proj_d > 0.0 else -1.0
      start_off = min(dimexo, abs(proj_d)) * sign
      ext_start_x = orig_x + start_off * nx
      ext_start_y = orig_y + start_off * ny
      ext_end_x = proj_x + dimexe * sign * nx
      ext_end_y = proj_y + dimexe * sign * ny
      out.append({
          "kind": "line",
          "layer": layer,
          "x1": ext_start_x,
          "y1": ext_start_y,
          "x2": ext_end_x,
          "y2": ext_end_y,
      })

  # Dimension line (broken around centered text using $DIMGAP) and arrowheads.
  dim_dx = q2_x - q1_x
  dim_dy = q2_y - q1_y
  dim_len = math.hypot(dim_dx, dim_dy)
  mid_x = _safe_dxf_float(props, 11, 0.5 * (q1_x + q2_x))
  mid_y = _safe_dxf_float(props, 21, 0.5 * (q1_y + q2_y))
  measured = actual_val if actual_val is not None else dim_len
  label = _format_dim_label(measured)

  if dim_len > 1e-9:
    dux, duy = dim_dx / dim_len, dim_dy / dim_len
    # Project text onto the dimension line to break it around centered text.
    rel_mx = mid_x - q1_x
    rel_my = mid_y - q1_y
    text_t = rel_mx * dux + rel_my * duy
    text_perp = abs(rel_mx * (-duy) + rel_my * dux)
    half_gap = 0.5 * len(label) * dimtxt * 0.62 + dimgap if label else 0.0
    if (
        label
        and text_perp < dimtxt * 0.75
        and half_gap > 0.0
        and text_t - half_gap > dimasz
        and text_t + half_gap < dim_len - dimasz
    ):
      g1_x = q1_x + (text_t - half_gap) * dux
      g1_y = q1_y + (text_t - half_gap) * duy
      g2_x = q1_x + (text_t + half_gap) * dux
      g2_y = q1_y + (text_t + half_gap) * duy
      out.append({
          "kind": "line",
          "layer": layer,
          "x1": q1_x,
          "y1": q1_y,
          "x2": g1_x,
          "y2": g1_y,
      })
      out.append({
          "kind": "line",
          "layer": layer,
          "x1": g2_x,
          "y1": g2_y,
          "x2": q2_x,
          "y2": q2_y,
      })
    else:
      out.append({
          "kind": "line",
          "layer": layer,
          "x1": q1_x,
          "y1": q1_y,
          "x2": q2_x,
          "y2": q2_y,
      })
    if dimasz > 0.0 and dim_len >= dimasz * 2.0:
      out.append(
          _build_dxf_arrowhead_polygon(q1_x, q1_y, dux, duy, dimasz, layer)
      )
      out.append(
          _build_dxf_arrowhead_polygon(q2_x, q2_y, -dux, -duy, dimasz, layer)
      )

  if label:
    text_rot = angle_deg % 360.0
    if 90.0 < text_rot <= 270.0:
      text_rot = (text_rot + 180.0) % 360.0
    text_ent: dict[str, Any] = {
        "kind": "text",
        "layer": layer,
        "x": mid_x,
        "y": mid_y,
        "text": label,
        "height": dimtxt,
        "align": "center",
        "baseline": "middle",
    }
    if abs(text_rot) > 1e-6:
      text_ent["rotation_deg"] = text_rot
    out.append(text_ent)
  return out


def _transform_dxf_arc_angles(
    start_deg: float,
    end_deg: float,
    xform: _DxfAffine2D,
) -> tuple[float, float]:
  """Transforms CCW DXF arc start/end angles under an affine 2D transform."""
  if abs(end_deg - start_deg) >= 360.0 - 1e-9:
    return 0.0, 360.0

  def _map_angle(deg: float) -> float:
    rad = math.radians(deg)
    vx, vy = xform.apply_vec(math.cos(rad), math.sin(rad))
    if math.hypot(vx, vy) <= 1e-9:
      return deg % 360.0
    return math.degrees(math.atan2(vy, vx)) % 360.0

  t_start = _map_angle(start_deg)
  t_end = _map_angle(end_deg)
  # Odd reflection (det < 0) reverses CCW orientation, so swap endpoints.
  if xform.determinant < 0.0:
    return t_end, t_start
  return t_start, t_end


def _apply_dxf_xform_to_entities(
    entities: Sequence[dict[str, Any]],
    xform: _DxfAffine2D,
) -> list[dict[str, Any]]:
  """Transforms synthesized fallback 2D entities through an affine matrix."""
  if xform == _DxfAffine2D():
    return list(entities)
  transformed: list[dict[str, Any]] = []
  for ent in entities:
    kind = ent.get("kind")
    if kind == "line":
      x1, y1 = xform.apply(ent["x1"], ent["y1"])
      x2, y2 = xform.apply(ent["x2"], ent["y2"])
      transformed.append({**ent, "x1": x1, "y1": y1, "x2": x2, "y2": y2})
    elif kind == "polygon":
      pts = [list(xform.apply(pt[0], pt[1])) for pt in ent["points"]]
      transformed.append({**ent, "points": pts})
    elif kind == "text":
      px, py = xform.apply(ent["x"], ent["y"])
      rot_rad = math.radians(ent.get("rotation_deg", 0.0))
      vx, vy = xform.apply_vec(math.cos(rot_rad), math.sin(rot_rad))
      new_rot = (
          math.degrees(math.atan2(vy, vx)) % 360.0
          if math.hypot(vx, vy) > 1e-9
          else 0.0
      )
      updated: dict[str, Any] = {
          **ent,
          "x": px,
          "y": py,
          "height": ent["height"] * xform.y_scale,
      }
      if abs(new_rot) > 1e-6:
        updated["rotation_deg"] = new_rot
      else:
        updated.pop("rotation_deg", None)
      transformed.append(updated)
    else:
      transformed.append(dict(ent))
  return transformed


def _emit_dxf_entity(
    etype: str,
    props: Mapping[int, Sequence[str]],
    blocks: Mapping[
        str,
        tuple[float, float, Sequence[tuple[str, Mapping[int, Sequence[str]]]]],
    ],
    header_vars: Mapping[str, Mapping[int, Sequence[str]]],
    *,
    budget: _DxfExpandBudget | None = None,
    parent_layer: str | None = None,
    xform: _DxfAffine2D = _DxfAffine2D(),
    depth: int = 0,
    visited_blocks: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
  """Converts a single DXF entity (including DIMENSION/INSERT blocks) to 2D."""
  active_budget = budget if budget is not None else _DxfExpandBudget()
  if not active_budget.record_visit(depth=depth):
    return []
  raw_layer = props.get(8, ["0"])[0]
  layer = parent_layer if (parent_layer and raw_layer == "0") else raw_layer

  def _finish(emitted_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    kept = active_budget.record_emitted(len(emitted_items))
    return emitted_items[:kept] if kept < len(emitted_items) else emitted_items

  if etype == "LINE":
    x1, y1 = xform.apply(_safe_dxf_float(props, 10), _safe_dxf_float(props, 20))
    x2, y2 = xform.apply(_safe_dxf_float(props, 11), _safe_dxf_float(props, 21))
    return _finish([{
        "kind": "line",
        "layer": layer,
        "x1": x1,
        "y1": y1,
        "x2": x2,
        "y2": y2,
    }])

  if etype == "CIRCLE":
    cx, cy = xform.apply(_safe_dxf_float(props, 10), _safe_dxf_float(props, 20))
    radius = abs(_safe_dxf_float(props, 40, 1.0)) * xform.avg_scale
    return _finish([{
        "kind": "circle",
        "layer": layer,
        "cx": cx,
        "cy": cy,
        "r": radius,
    }])

  if etype == "ARC":
    cx, cy = xform.apply(_safe_dxf_float(props, 10), _safe_dxf_float(props, 20))
    radius = abs(_safe_dxf_float(props, 40, 1.0)) * xform.avg_scale
    start_deg, end_deg = _transform_dxf_arc_angles(
        _safe_dxf_float(props, 50, 0.0),
        _safe_dxf_float(props, 51, 360.0),
        xform,
    )
    return _finish([{
        "kind": "arc",
        "layer": layer,
        "cx": cx,
        "cy": cy,
        "r": radius,
        "start_deg": start_deg,
        "end_deg": end_deg,
    }])

  if etype == "SOLID":
    p0 = xform.apply(_safe_dxf_float(props, 10), _safe_dxf_float(props, 20))
    p1 = xform.apply(_safe_dxf_float(props, 11), _safe_dxf_float(props, 21))
    p2 = xform.apply(_safe_dxf_float(props, 12), _safe_dxf_float(props, 22))
    has_p3 = 13 in props or 23 in props
    p3 = (
        xform.apply(_safe_dxf_float(props, 13), _safe_dxf_float(props, 23))
        if has_p3
        else p2
    )
    # DXF SOLID vertices are stored in Z-order (P0, P1, P2, P3); triangle sets
    # P3 == P2, while quads use perimeter order (P0, P1, P3, P2).
    if math.hypot(p3[0] - p2[0], p3[1] - p2[1]) <= 1e-9:
      pts = [[p0[0], p0[1]], [p1[0], p1[1]], [p2[0], p2[1]]]
    else:
      pts = [[p0[0], p0[1]], [p1[0], p1[1]], [p3[0], p3[1]], [p2[0], p2[1]]]
    return _finish([{
        "kind": "polygon",
        "layer": layer,
        "points": pts,
        "filled": True,
    }])

  if etype in ("TEXT", "MTEXT"):
    if etype == "MTEXT":
      raw_text = "".join(props.get(3, [])) + "".join(props.get(1, []))
      attach = _safe_dxf_int(props, 71, 1)
      align, baseline = _DXF_MTEXT_ATTACHMENT.get(attach, ("left", "top"))
      px, py = xform.apply(
          _safe_dxf_float(props, 10), _safe_dxf_float(props, 20)
      )
      dir_x = _safe_dxf_float(props, 11, 0.0)
      dir_y = _safe_dxf_float(props, 21, 0.0)
      if (11 in props or 21 in props) and math.hypot(dir_x, dir_y) > 1e-9:
        text_rot = math.degrees(math.atan2(dir_y, dir_x))
      else:
        text_rot = _safe_dxf_float(props, 50, 0.0)
    else:
      raw_text = props.get(1, [""])[0]
      h_align = _safe_dxf_int(props, 72, 0)
      v_align = _safe_dxf_int(props, 73, 0)
      text_rot = _safe_dxf_float(props, 50, 0.0)
      if h_align in (3, 5) and (11 in props or 21 in props):
        x10 = _safe_dxf_float(props, 10)
        y20 = _safe_dxf_float(props, 20)
        x11 = _safe_dxf_float(props, 11)
        y21 = _safe_dxf_float(props, 21)
        px, py = xform.apply(0.5 * (x10 + x11), 0.5 * (y20 + y21))
        align = "center"
        if math.hypot(x11 - x10, y21 - y20) > 1e-9:
          text_rot = math.degrees(math.atan2(y21 - y20, x11 - x10))
      else:
        if (h_align != 0 or v_align != 0) and (11 in props or 21 in props):
          px, py = xform.apply(
              _safe_dxf_float(props, 11), _safe_dxf_float(props, 21)
          )
        else:
          px, py = xform.apply(
              _safe_dxf_float(props, 10), _safe_dxf_float(props, 20)
          )
        align = (
            "center"
            if h_align in (1, 4)
            else ("right" if h_align == 2 else "left")
        )
      if h_align == 4:
        baseline = "middle"
      elif v_align == 1:
        baseline = "bottom"
      elif v_align == 2:
        baseline = "middle"
      elif v_align == 3:
        baseline = "top"
      else:
        baseline = "alphabetic"

    cleaned = _clean_dxf_text(raw_text)
    if not cleaned:
      return []
    height = abs(_safe_dxf_float(props, 40, 2.5)) * xform.y_scale
    rot_rad = math.radians(text_rot)
    vx, vy = xform.apply_vec(math.cos(rot_rad), math.sin(rot_rad))
    total_rot = (
        math.degrees(math.atan2(vy, vx)) % 360.0
        if math.hypot(vx, vy) > 1e-9
        else 0.0
    )
    ent: dict[str, Any] = {
        "kind": "text",
        "layer": layer,
        "x": px,
        "y": py,
        "text": cleaned,
        "height": height,
        "align": align,
        "baseline": baseline,
    }
    if abs(total_rot) > 1e-6:
      ent["rotation_deg"] = total_rot
    return _finish([ent])

  if etype == "LWPOLYLINE":
    poly_pts: list[tuple[float, float]] = []
    for raw_x, raw_y in zip(props.get(10, []), props.get(20, [])):
      px = _try_dxf_float(raw_x)
      py = _try_dxf_float(raw_y)
      if px is not None and py is not None:
        poly_pts.append(xform.apply(px, py))
    closed = bool(_safe_dxf_int(props, 70, 0) & 1)
    if closed and len(poly_pts) >= 2:
      poly_pts.append(poly_pts[0])
    return _finish([
        {
            "kind": "line",
            "layer": layer,
            "x1": poly_pts[s_i][0],
            "y1": poly_pts[s_i][1],
            "x2": poly_pts[s_i + 1][0],
            "y2": poly_pts[s_i + 1][1],
        }
        for s_i in range(len(poly_pts) - 1)
    ])

  def _expand_block_ref(
      block_name: str,
      insert_x: float,
      insert_y: float,
      scale_x: float = 1.0,
      scale_y: float = 1.0,
      rotation_deg: float = 0.0,
  ) -> list[dict[str, Any]]:
    blk_base_x, blk_base_y, blk_ents = blocks[block_name]
    child_xform = xform.compose(
        _DxfAffine2D.from_block_insert(
            blk_base_x,
            blk_base_y,
            insert_x,
            insert_y,
            scale_x,
            scale_y,
            rotation_deg,
        )
    )
    expanded: list[dict[str, Any]] = []
    next_visited = visited_blocks | {block_name}
    for sub_type, sub_props in blk_ents:
      if active_budget.truncated:
        break
      expanded.extend(
          _emit_dxf_entity(
              sub_type,
              sub_props,
              blocks,
              header_vars,
              budget=active_budget,
              parent_layer=layer,
              xform=child_xform,
              depth=depth + 1,
              visited_blocks=next_visited,
          )
      )
    return expanded

  if etype in ("DIMENSION", "INSERT"):
    block_name = props.get(2, [""])[0]
    can_expand = (
        bool(block_name)
        and block_name in blocks
        and block_name not in visited_blocks
        and depth < _MAX_DXF_BLOCK_DEPTH
    )
    if etype == "DIMENSION":
      if can_expand:
        expanded = _expand_block_ref(
            block_name,
            _safe_dxf_float(props, 12, 0.0),
            _safe_dxf_float(props, 22, 0.0),
        )
        if expanded or active_budget.truncated:
          return expanded
      return _finish(
          _apply_dxf_xform_to_entities(
              _synthesize_fallback_dxf_dimension(props, layer, header_vars),
              xform,
          )
      )
    if can_expand:
      return _expand_block_ref(
          block_name,
          _safe_dxf_float(props, 10, 0.0),
          _safe_dxf_float(props, 20, 0.0),
          _safe_dxf_float(props, 41, 1.0),
          _safe_dxf_float(props, 42, 1.0),
          _safe_dxf_float(props, 50, 0.0),
      )

  return []


def parse_ascii_dxf(dxf_path: str | pathlib.Path) -> dict[str, Any]:
  """Parses an ASCII AutoCAD `.dxf` file into a layered 2D vector drawing."""
  lines = (
      pathlib.Path(dxf_path)
      .read_text(encoding="utf-8", errors="replace")
      .splitlines()
  )
  pairs: list[tuple[int, str]] = []
  idx = 0
  while idx + 1 < len(lines):
    try:
      code = int(lines[idx].strip())
    except ValueError:
      idx += 1
      continue
    pairs.append((code, lines[idx + 1].strip()))
    idx += 2

  header_vars, layer_table, blocks, model_entities = _parse_dxf_sections(pairs)
  insunits = _safe_dxf_int(header_vars.get("$INSUNITS", {}), 70, 0)
  measurement = _safe_dxf_int(header_vars.get("$MEASUREMENT", {}), 70, 1)
  default_unit = "in" if measurement == 0 else "mm"
  unit = _DXF_INSUNITS.get(insunits, default_unit)

  entities: list[dict[str, Any]] = []
  layers_seen: set[str] = set()
  budget = _DxfExpandBudget()
  for etype, props in model_entities:
    if budget.truncated:
      break
    emitted = _emit_dxf_entity(etype, props, blocks, header_vars, budget=budget)
    for ent in emitted:
      layers_seen.add(ent["layer"])
    entities.extend(emitted)

  layers = []
  for i, lname in enumerate(sorted(layers_seen or {"0"})):
    table_color, visible = layer_table.get(lname, ("", True))
    layers.append({
        "name": lname,
        "color": (
            table_color or _DXF_FALLBACK_PALETTE[i % len(_DXF_FALLBACK_PALETTE)]
        ),
        "visible": visible,
    })

  all_x: list[float] = []
  all_y: list[float] = []
  for ent in entities:
    if ent["kind"] == "line":
      all_x.extend((ent["x1"], ent["x2"]))
      all_y.extend((ent["y1"], ent["y2"]))
    elif ent["kind"] in ("circle", "arc"):
      all_x.extend((ent["cx"] - ent["r"], ent["cx"] + ent["r"]))
      all_y.extend((ent["cy"] - ent["r"], ent["cy"] + ent["r"]))
    elif ent["kind"] == "polygon":
      for pt in ent.get("points", ()):
        all_x.append(pt[0])
        all_y.append(pt[1])
    elif ent["kind"] == "text":
      all_x.append(ent["x"])
      all_y.append(ent["y"])

  if all_x and all_y:
    min_x, max_x = min(all_x), max(all_x)
    min_y, max_y = min(all_y), max(all_y)
    pad = max(max(max_x - min_x, max_y - min_y) * 0.08, 1e-3)
    bounds = [min_x - pad, min_y - pad, max_x + pad, max_y + pad]
  else:
    bounds = [-10.0, -10.0, 110.0, 110.0]

  sheet: dict[str, Any] = {
      "sheet_id": "dxf_model",
      "title": pathlib.Path(dxf_path).name,
      "unit": unit,
      "bounds": bounds,
      "layers": layers,
      "entities": entities,
      "balloons": [],
  }
  result: dict[str, Any] = {
      "sheets": [sheet],
      "source_file": str(dxf_path),
  }
  if budget.truncated:
    sheet["truncated"] = True
    result["truncated"] = True
    if budget.truncation_reason:
      sheet["warnings"] = [budget.truncation_reason]
      result["warnings"] = [budget.truncation_reason]
  return result


def parse_stl_mesh(stl_path: str | pathlib.Path) -> gcv_schema.MeshData:
  """Parses a binary or ASCII `.stl` file into `MeshData`."""
  raw = pathlib.Path(stl_path).read_bytes()
  verts: list[tuple[float, float, float]] = []
  indices: list[int] = []

  is_binary = False
  if len(raw) >= 84:
    tri_count = struct.unpack_from("<I", raw, 80)[0]
    if 84 + tri_count * 50 == len(raw):
      is_binary = True

  if is_binary:
    tri_count = struct.unpack_from("<I", raw, 80)[0]
    offset = 84
    for _ in range(tri_count):
      offset += 12  # Skip face normal.
      v0 = struct.unpack_from("<fff", raw, offset)
      v1 = struct.unpack_from("<fff", raw, offset + 12)
      v2 = struct.unpack_from("<fff", raw, offset + 24)
      offset += 38  # 36 vertex bytes + 2 attribute bytes.
      base = len(verts)
      verts.extend((v0, v1, v2))
      indices.extend((base, base + 1, base + 2))
  else:
    text = raw.decode("utf-8", errors="replace")
    cur_tri: list[tuple[float, float, float]] = []
    for line in text.splitlines():
      stripped = line.strip()
      if stripped.startswith("vertex "):
        parts = stripped.split()
        if len(parts) >= 4:
          cur_tri.append((float(parts[1]), float(parts[2]), float(parts[3])))
          if len(cur_tri) == 3:
            base = len(verts)
            verts.extend(cur_tri)
            indices.extend((base, base + 1, base + 2))
            cur_tri = []

  recentered, _ = gcv_schema.recenter_vertices_f64(verts)
  return gcv_schema.MeshData(
      name=pathlib.Path(stl_path).stem,
      vertices=recentered,
      indices=tuple(indices),
  )


def parse_obj_mesh(obj_path: str | pathlib.Path) -> gcv_schema.MeshData:
  """Parses a Wavefront `.obj` file into `MeshData`."""
  raw_verts: list[tuple[float, float, float]] = []
  indices: list[int] = []
  for line in (
      pathlib.Path(obj_path)
      .read_text(encoding="utf-8", errors="replace")
      .splitlines()
  ):
    parts = line.strip().split()
    if not parts:
      continue
    if parts[0] == "v" and len(parts) >= 4:
      raw_verts.append((float(parts[1]), float(parts[2]), float(parts[3])))
    elif parts[0] == "f" and len(parts) >= 4:
      face_idx = [int(tok.split("/")[0]) - 1 for tok in parts[1:]]
      for k in range(1, len(face_idx) - 1):
        indices.extend((face_idx[0], face_idx[k], face_idx[k + 1]))
  recentered, _ = gcv_schema.recenter_vertices_f64(raw_verts)
  return gcv_schema.MeshData(
      name=pathlib.Path(obj_path).stem,
      vertices=recentered,
      indices=tuple(indices),
  )


_MAX_3MF_MODEL_BYTES = 512 * 1024 * 1024
_MAX_3MF_ARCHIVE_MODEL_BYTES = 1024 * 1024 * 1024
_THREEMF_STREAM_CHUNK_BYTES = 64 * 1024
_MAX_3MF_COMPONENT_DEPTH = 32
_MAX_3MF_TRAVERSAL_VISITS = 50_000
_MAX_3MF_EMITTED_MESHES = 10_000
_MAX_3MF_EMITTED_VERTICES = 10_000_000
_MAX_3MF_PARSED_VERTICES = _MAX_3MF_EMITTED_VERTICES
_MAX_3MF_PARSED_TRIANGLES = 20_000_000
_MAX_3MF_PARSED_OBJECTS = 50_000
_MAX_3MF_PARSED_COMPONENTS = 200_000
_MAX_3MF_MATERIAL_GROUPS = 10_000
_MAX_3MF_MATERIAL_ENTRIES = 100_000
_MAX_3MF_TRIANGLE_COLOR_REFS = 1024
_HEX_COLOR_RE = re.compile(r"^[0-9a-fA-F]{6}([0-9a-fA-F]{2})?$")

_THREEMF_FALLBACK_PALETTE: tuple[tuple[float, float, float, float], ...] = (
    (0.32, 0.56, 0.84, 1.0),
    (0.84, 0.48, 0.24, 1.0),
    (0.24, 0.68, 0.46, 1.0),
    (0.72, 0.42, 0.76, 1.0),
    (0.82, 0.68, 0.24, 1.0),
    (0.24, 0.72, 0.76, 1.0),
    (0.78, 0.34, 0.38, 1.0),
    (0.56, 0.62, 0.70, 1.0),
)


@dataclasses.dataclass(frozen=True)
class _Parsed3mfObject:
  """Parsed `<object>` resource record from a 3MF `.model` XML entry."""

  name: str
  vertices: tuple[tuple[float, float, float], ...]
  indices: tuple[int, ...]
  color: tuple[float, float, float, float] | None
  components: tuple[tuple[str, tuple[float, ...] | None], ...]


@dataclasses.dataclass
class _Streaming3mfObject:
  """Mutable `<object>` accumulator populated while streaming 3MF XML."""

  depth: int
  explicit_id: str
  name: str
  pid: str | None
  pindex: str | None
  vertices: list[tuple[float, float, float]] = dataclasses.field(
      default_factory=list
  )
  indices: list[int] = dataclasses.field(default_factory=list)
  components: list[tuple[str, tuple[float, ...] | None]] = dataclasses.field(
      default_factory=list
  )
  triangle_color_refs: list[tuple[str, str | None]] = dataclasses.field(
      default_factory=list
  )
  seen_triangle_pids: set[str] = dataclasses.field(default_factory=set)


@dataclasses.dataclass
class _Streaming3mfMaterialGroup:
  """Mutable `<basematerials>`/`<colorgroup>` accumulator during streaming."""

  depth: int
  tag_name: str
  group_id: str
  palette: list[tuple[float, float, float, float]] = dataclasses.field(
      default_factory=list
  )


@dataclasses.dataclass
class _Streaming3mfParseCounts:
  """Archive-wide parsed byte & element counters enforced while streaming."""

  model_bytes: int = 0
  vertices: int = 0
  triangles: int = 0
  objects: int = 0
  components: int = 0
  material_groups: int = 0
  material_entries: int = 0


@dataclasses.dataclass(frozen=True)
class _Emitted3mfMesh:
  """World-transformed mesh instance emitted from a 3MF build hierarchy."""

  name: str
  vertices: tuple[tuple[float, float, float], ...]
  indices: tuple[int, ...]
  color: tuple[float, float, float, float] | None


def _xml_local_tag_name(tag: str) -> str:
  """Returns the lowercased local XML tag name stripped of any namespace."""
  return tag.rsplit("}", 1)[-1].lower()


def _disallow_3mf_dtd_or_entity(*_: object) -> NoReturn:
  raise ValueError("XML DOCTYPE/ENTITY declarations are disallowed for safety")


def _parse_3mf_hex_color(
    raw: str,
) -> tuple[float, float, float, float] | None:
  """Parses `#RRGGBB` or `#RRGGBBAA` hex color attributes from 3MF XML.

  Args:
    raw: Raw hex attribute string (with or without a leading `#`).

  Returns:
    Normalized `(r, g, b, a)` floats in `[0.0, 1.0]`, or `None` if `raw` is
    empty, not 6 or 8 ASCII hex digits, or contains signs/whitespace.
  """
  hex_val = raw.strip().lstrip("#")
  if not _HEX_COLOR_RE.fullmatch(hex_val):
    return None
  red = int(hex_val[0:2], 16) / 255.0
  green = int(hex_val[2:4], 16) / 255.0
  blue = int(hex_val[4:6], 16) / 255.0
  alpha = int(hex_val[6:8], 16) / 255.0 if len(hex_val) == 8 else 1.0
  return (red, green, blue, alpha)


def _parse_3mf_matrix(raw: str | None) -> tuple[float, ...] | None:
  """Parses a 12-float 3MF affine row-major transform matrix.

  Args:
    raw: Whitespace-separated 12-float transform attribute, or `None` if the
      attribute is omitted on the XML element.

  Returns:
    A 12-float tuple `(m00..m32)`, or `None` when `raw` is `None`, empty, does
    not contain 12 numbers, or contains any non-finite value.
  """
  if not raw:
    return None
  parts = raw.split()
  if len(parts) != 12:
    return None
  try:
    vals = tuple(float(token) for token in parts)
  except ValueError:
    return None
  return vals if all(math.isfinite(val) for val in vals) else None


def _compose_3mf_matrices(
    outer: tuple[float, ...] | None,
    inner: tuple[float, ...] | None,
) -> tuple[float, ...] | None:
  """Composes two 3MF 4x3 affine transforms (`v * inner * outer`).

  Args:
    outer: Parent 12-float affine matrix, or `None` to denote identity.
    inner: Child 12-float affine matrix, or `None` to denote identity.

  Returns:
    The composed 12-float affine matrix, or `None` if both inputs are `None`.
  """
  if outer is None:
    return inner
  if inner is None:
    return outer
  o00, o01, o02, o10, o11, o12, o20, o21, o22, o30, o31, o32 = outer
  i00, i01, i02, i10, i11, i12, i20, i21, i22, i30, i31, i32 = inner
  return (
      i00 * o00 + i01 * o10 + i02 * o20,
      i00 * o01 + i01 * o11 + i02 * o21,
      i00 * o02 + i01 * o12 + i02 * o22,
      i10 * o00 + i11 * o10 + i12 * o20,
      i10 * o01 + i11 * o11 + i12 * o21,
      i10 * o02 + i11 * o12 + i12 * o22,
      i20 * o00 + i21 * o10 + i22 * o20,
      i20 * o01 + i21 * o11 + i22 * o21,
      i20 * o02 + i21 * o12 + i22 * o22,
      i30 * o00 + i31 * o10 + i32 * o20 + o30,
      i30 * o01 + i31 * o11 + i32 * o21 + o31,
      i30 * o02 + i31 * o12 + i32 * o22 + o32,
  )


def _apply_3mf_matrix(
    vertices: Sequence[tuple[float, float, float]],
    matrix: tuple[float, ...] | None,
) -> tuple[tuple[float, float, float], ...]:
  """Transforms `(x, y, z)` vertices using a 3MF 4x3 affine matrix.

  Args:
    vertices: Input vertex coordinates.
    matrix: 12-float 3MF affine matrix, or `None` to return `vertices` unchanged
      (identity transform).

  Returns:
    Tuple of transformed `(x, y, z)` vertex coordinates.
  """
  if matrix is None:
    return tuple(vertices)
  m00, m01, m02, m10, m11, m12, m20, m21, m22, m30, m31, m32 = matrix
  return tuple(
      (
          x * m00 + y * m10 + z * m20 + m30,
          x * m01 + y * m11 + z * m21 + m31,
          x * m02 + y * m12 + z * m22 + m32,
      )
      for x, y, z in vertices
  )


def _lookup_3mf_color(
    material_groups: Mapping[str, list[tuple[float, float, float, float]]],
    pid: str | None,
    pindex: str | None,
) -> tuple[float, float, float, float] | None:
  """Resolves `(pid, pindex)` against parsed 3MF material/color groups.

  Args:
    material_groups: Mapping of `<basematerials>`/`<colorgroup>` IDs to RGBA
      palettes.
    pid: Material/color group ID attribute, or `None` if unspecified.
    pindex: Zero-based index string within the group, or `None` (defaults to 0).

  Returns:
    Matched `(r, g, b, a)` tuple, falling back to index `0` when `pindex` is
    out of range or non-numeric, or `None` when `pid` is `None`, unknown, or
    maps to an empty group.
  """
  if not pid:
    return None
  group = material_groups.get(pid)
  if not group:
    return None
  try:
    idx = int(pindex or "0")
  except ValueError:
    idx = 0
  if 0 <= idx < len(group):
    return group[idx]
  return group[0]


def _append_3mf_mesh(
    emitted_meshes: list[_Emitted3mfMesh],
    total_vertices: list[int],
    name: str,
    vertices: tuple[tuple[float, float, float], ...],
    indices: tuple[int, ...],
    color: tuple[float, float, float, float] | None,
) -> None:
  """Appends an emitted 3MF mesh while enforcing global mesh/vertex caps."""
  if len(emitted_meshes) >= _MAX_3MF_EMITTED_MESHES:
    raise ValueError(
        f"3MF archive exceeds {_MAX_3MF_EMITTED_MESHES} emitted meshes."
    )
  total_vertices[0] += len(vertices)
  if total_vertices[0] > _MAX_3MF_EMITTED_VERTICES:
    raise ValueError(
        f"3MF archive exceeds {_MAX_3MF_EMITTED_VERTICES} emitted vertices."
    )
  emitted_meshes.append(
      _Emitted3mfMesh(
          name=name,
          vertices=vertices,
          indices=indices,
          color=color,
      )
  )


def _emit_3mf_object(
    objects: Mapping[str, _Parsed3mfObject],
    emitted_meshes: list[_Emitted3mfMesh],
    object_id: str,
    matrix: tuple[float, ...] | None,
    inherited_name: str,
    visited: frozenset[str],
    *,
    depth: int = 0,
    total_vertices: list[int],
    traversal_visits: list[int],
) -> None:
  """Recursively instantiates a 3MF object or component hierarchy.

  Args:
    objects: Map of 3MF resource object IDs to parsed object records.
    emitted_meshes: Output list appended with transformed mesh instances.
    object_id: Resource ID of the object to instantiate.
    matrix: Accumulated 12-float parent affine transform, or `None` for
      identity.
    inherited_name: Fallback name propagated from parent objects, or `""` when
      unnamed.
    visited: Set of ancestor object IDs along the active recursion path to break
      direct cycles.
    depth: Current `<component>` nesting depth.
    total_vertices: Single-element accumulator tracking total emitted vertices
      across the entire 3MF archive.
    traversal_visits: Single-element accumulator bounding total recursive node
      visits across meshless and meshed components alike.

  Raises:
    ValueError: If component nesting depth, total traversal visits, total
      emitted mesh count, or total emitted vertex count exceeds safety caps.
  """
  if depth > _MAX_3MF_COMPONENT_DEPTH:
    raise ValueError(
        f"3MF component nesting exceeds {_MAX_3MF_COMPONENT_DEPTH} levels."
    )
  traversal_visits[0] += 1
  if traversal_visits[0] > _MAX_3MF_TRAVERSAL_VISITS:
    raise ValueError(
        f"3MF component traversal exceeds {_MAX_3MF_TRAVERSAL_VISITS} visits."
    )
  if object_id in visited:
    return
  obj_record = objects.get(object_id)
  if obj_record is None:
    return
  propagated_name = obj_record.name or inherited_name
  if obj_record.vertices and obj_record.indices:
    _append_3mf_mesh(
        emitted_meshes,
        total_vertices,
        propagated_name or f"Object_{object_id}",
        _apply_3mf_matrix(obj_record.vertices, matrix),
        obj_record.indices,
        obj_record.color,
    )
  for child_id, child_matrix in obj_record.components:
    _emit_3mf_object(
        objects,
        emitted_meshes,
        child_id,
        _compose_3mf_matrices(matrix, child_matrix),
        propagated_name,
        visited | {object_id},
        depth=depth + 1,
        total_vertices=total_vertices,
        traversal_visits=traversal_visits,
    )


class _Streaming3mfModelParser:
  """Bounded, XXE-safe streaming Expat parser for a 3MF `.model` XML stream."""

  def __init__(
      self,
      *,
      counts: _Streaming3mfParseCounts | None = None,
  ) -> None:
    """Initializes streaming state with archive-wide element accumulators."""
    self._counts = counts if counts is not None else _Streaming3mfParseCounts()
    self._depth = 0
    self._active_objects: list[_Streaming3mfObject] = []
    self._active_material_groups: list[_Streaming3mfMaterialGroup] = []
    self._material_groups: dict[
        str, list[tuple[float, float, float, float]]
    ] = {}
    self._raw_objects: dict[str, _Streaming3mfObject] = {}
    self._object_order: list[str] = []
    self._raw_build_items: list[tuple[str, tuple[float, ...] | None]] = []

  def parse_stream(self, stream: IO[bytes], entry_name: str) -> tuple[
      dict[str, _Parsed3mfObject],
      list[str],
      list[tuple[str, tuple[float, ...] | None]],
  ]:
    """Streams XML chunks from `stream` into a hardened Expat parser.

    Args:
      stream: Binary stream for a `.model` archive entry.
      entry_name: Archive entry path used in error diagnostics.

    Returns:
      Tuple `(objects, object_order, build_items)` ready for build emission.

    Raises:
      ValueError: If uncompressed bytes, parsed geometry counts, build items,
        or forbidden DTD/ENTITY declarations violate safety bounds.
      ElementTree.ParseError: If the XML stream is not well-formed.
    """
    parser = expat.ParserCreate(None, "}")
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    parser.StartDoctypeDeclHandler = _disallow_3mf_dtd_or_entity
    parser.EntityDeclHandler = _disallow_3mf_dtd_or_entity
    parser.UnparsedEntityDeclHandler = _disallow_3mf_dtd_or_entity
    parser.ExternalEntityRefHandler = _disallow_3mf_dtd_or_entity
    parser.StartElementHandler = self._on_start_element
    parser.EndElementHandler = self._on_end_element

    bytes_read = 0
    chunk_size = max(1, _THREEMF_STREAM_CHUNK_BYTES)
    try:
      while True:
        entry_remaining = _MAX_3MF_MODEL_BYTES - bytes_read
        archive_remaining = (
            _MAX_3MF_ARCHIVE_MODEL_BYTES - self._counts.model_bytes
        )
        remaining = min(entry_remaining, archive_remaining)
        to_read = min(chunk_size, remaining + 1)
        chunk = stream.read(to_read)
        if not chunk:
          break
        bytes_read += len(chunk)
        self._counts.model_bytes += len(chunk)
        if bytes_read > _MAX_3MF_MODEL_BYTES:
          raise ValueError(
              f"3MF entry '{entry_name}' exceeds {_MAX_3MF_MODEL_BYTES} byte"
              " limit."
          )
        if self._counts.model_bytes > _MAX_3MF_ARCHIVE_MODEL_BYTES:
          raise ValueError(
              "3MF archive exceeds cumulative"
              f" {_MAX_3MF_ARCHIVE_MODEL_BYTES} byte XML limit."
          )
        parser.Parse(chunk, False)
      parser.Parse(b"", True)
    except expat.ExpatError as err:
      parse_err = ElementTree.ParseError(str(err))
      parse_err.code = err.code
      parse_err.position = (err.lineno, err.offset)
      raise parse_err from err

    return self._finalize()

  def _on_start_element(self, tag: str, attrs: Mapping[str, str]) -> None:
    """Processes an Expat start-element event during 3MF XML streaming."""
    self._depth += 1
    local_tag = _xml_local_tag_name(tag)

    if self._active_objects and self._handle_object_child(
        self._active_objects[-1], local_tag, attrs
    ):
      return

    if local_tag == "object":
      self._counts.objects += 1
      if self._counts.objects > _MAX_3MF_PARSED_OBJECTS:
        raise ValueError(
            f"3MF archive exceeds {_MAX_3MF_PARSED_OBJECTS} parsed objects."
        )
      self._active_objects.append(
          _Streaming3mfObject(
              depth=self._depth,
              explicit_id=attrs.get("id", ""),
              name=attrs.get("name", ""),
              pid=attrs.get("pid"),
              pindex=attrs.get("pindex"),
          )
      )
    elif local_tag in ("basematerials", "colorgroup"):
      self._counts.material_groups += 1
      if self._counts.material_groups > _MAX_3MF_MATERIAL_GROUPS:
        raise ValueError(
            f"3MF archive exceeds {_MAX_3MF_MATERIAL_GROUPS} material groups."
        )
      self._active_material_groups.append(
          _Streaming3mfMaterialGroup(
              depth=self._depth,
              tag_name=local_tag,
              group_id=attrs.get("id", ""),
          )
      )
    elif local_tag in ("base", "color") and self._active_material_groups:
      self._handle_material_palette_entry(local_tag, attrs)
    elif local_tag == "item":
      item_object_id = attrs.get("objectid", "")
      if item_object_id:
        if len(self._raw_build_items) >= _MAX_3MF_TRAVERSAL_VISITS:
          raise ValueError(
              f"3MF component traversal exceeds {_MAX_3MF_TRAVERSAL_VISITS}"
              " visits."
          )
        self._raw_build_items.append((
            item_object_id,
            _parse_3mf_matrix(attrs.get("transform")),
        ))

  def _handle_object_child(
      self,
      active_obj: _Streaming3mfObject,
      local_tag: str,
      attrs: Mapping[str, str],
  ) -> bool:
    """Handles `<vertex>`, `<triangle>`, and `<component>` inside `<object>`."""
    if local_tag == "vertex":
      self._counts.vertices += 1
      if self._counts.vertices > _MAX_3MF_PARSED_VERTICES:
        raise ValueError(
            f"3MF archive exceeds {_MAX_3MF_PARSED_VERTICES} parsed vertices."
        )
      active_obj.vertices.append((
          float(attrs.get("x", "0")),
          float(attrs.get("y", "0")),
          float(attrs.get("z", "0")),
      ))
      return True
    if local_tag == "triangle":
      self._counts.triangles += 1
      if self._counts.triangles > _MAX_3MF_PARSED_TRIANGLES:
        raise ValueError(
            f"3MF archive exceeds {_MAX_3MF_PARSED_TRIANGLES} parsed triangles."
        )
      active_obj.indices.extend((
          int(attrs["v1"]),
          int(attrs["v2"]),
          int(attrs["v3"]),
      ))
      tri_pid = attrs.get("pid")
      if (
          tri_pid
          and tri_pid not in active_obj.seen_triangle_pids
          and len(active_obj.triangle_color_refs) < _MAX_3MF_TRIANGLE_COLOR_REFS
      ):
        active_obj.seen_triangle_pids.add(tri_pid)
        active_obj.triangle_color_refs.append((tri_pid, attrs.get("p1")))
      return True
    if local_tag == "component":
      component_id = attrs.get("objectid", "")
      if component_id:
        self._counts.components += 1
        if self._counts.components > _MAX_3MF_PARSED_COMPONENTS:
          raise ValueError(
              f"3MF archive exceeds {_MAX_3MF_PARSED_COMPONENTS} parsed"
              " components."
          )
        active_obj.components.append((
            component_id,
            _parse_3mf_matrix(attrs.get("transform")),
        ))
      return True
    return False

  def _handle_material_palette_entry(
      self, local_tag: str, attrs: Mapping[str, str]
  ) -> None:
    """Appends a direct `<base>` or `<color>` entry to the active palette."""
    group = self._active_material_groups[-1]
    if self._depth != group.depth + 1 or not group.group_id:
      return
    if local_tag == "base" and group.tag_name == "basematerials":
      color = _parse_3mf_hex_color(attrs.get("displaycolor", ""))
    elif local_tag == "color" and group.tag_name == "colorgroup":
      color = _parse_3mf_hex_color(attrs.get("color", ""))
    else:
      return
    if color is not None:
      self._counts.material_entries += 1
      if self._counts.material_entries > _MAX_3MF_MATERIAL_ENTRIES:
        raise ValueError(
            f"3MF archive exceeds {_MAX_3MF_MATERIAL_ENTRIES} material"
            " palette entries."
        )
      group.palette.append(color)

  def _on_end_element(self, tag: str) -> None:
    """Closes active `<object>` and material group accumulators on end tags."""
    del tag
    depth = self._depth
    self._depth -= 1
    if self._active_objects and self._active_objects[-1].depth == depth:
      finished = self._active_objects.pop()
      object_id = finished.explicit_id or f"__anon_{len(self._raw_objects) + 1}"
      self._raw_objects[object_id] = finished
      self._object_order.append(object_id)
      return
    if (
        self._active_material_groups
        and self._active_material_groups[-1].depth == depth
    ):
      group = self._active_material_groups.pop()
      if group.group_id and group.palette:
        self._material_groups[group.group_id] = group.palette

  def _finalize(
      self,
  ) -> tuple[
      dict[str, _Parsed3mfObject],
      list[str],
      list[tuple[str, tuple[float, ...] | None]],
  ]:
    """Resolves material/color references and filters valid build items."""
    objects: dict[str, _Parsed3mfObject] = {}
    for object_id, raw_obj in self._raw_objects.items():
      resolved_color = _lookup_3mf_color(
          self._material_groups, raw_obj.pid, raw_obj.pindex
      )
      if resolved_color is None:
        for tri_pid, tri_p1 in raw_obj.triangle_color_refs:
          resolved_color = _lookup_3mf_color(
              self._material_groups, tri_pid, tri_p1
          )
          if resolved_color is not None:
            break
      objects[object_id] = _Parsed3mfObject(
          name=raw_obj.name,
          vertices=tuple(raw_obj.vertices),
          indices=tuple(raw_obj.indices),
          color=resolved_color,
          components=tuple(raw_obj.components),
      )
      raw_obj.vertices.clear()
      raw_obj.indices.clear()
    build_items = [item for item in self._raw_build_items if item[0] in objects]
    return objects, self._object_order, build_items


def _build_3mf_mesh_data(
    emitted_meshes: Sequence[_Emitted3mfMesh],
) -> list[gcv_schema.MeshData]:
  """Converts emitted 3MF meshes into `MeshData` with palette fallbacks."""
  multi_part = len(emitted_meshes) > 1
  meshes: list[gcv_schema.MeshData] = []
  for idx, emitted in enumerate(emitted_meshes):
    explicit_color = emitted.color
    if explicit_color is not None:
      meshes.append(
          gcv_schema.MeshData(
              name=emitted.name,
              vertices=emitted.vertices,
              indices=emitted.indices,
              color_rgba=explicit_color,
          )
      )
    elif multi_part:
      meshes.append(
          gcv_schema.MeshData(
              name=emitted.name,
              vertices=emitted.vertices,
              indices=emitted.indices,
              color_rgba=_THREEMF_FALLBACK_PALETTE[
                  idx % len(_THREEMF_FALLBACK_PALETTE)
              ],
          )
      )
    else:
      meshes.append(
          gcv_schema.MeshData(
              name=emitted.name,
              vertices=emitted.vertices,
              indices=emitted.indices,
          )
      )
  return meshes


def parse_3mf_meshes(tmf_path: str | pathlib.Path) -> list[gcv_schema.MeshData]:
  """Parses a `.3mf` archive into colored, build-transformed `MeshData`."""
  emitted_meshes: list[_Emitted3mfMesh] = []
  total_vertices = [0]
  traversal_visits = [0]
  parse_counts = _Streaming3mfParseCounts()
  with zipfile.ZipFile(tmf_path, "r") as zf:
    model_entries = [
        nm for nm in zf.namelist() if nm.lower().endswith(".model")
    ]
    for entry in model_entries:
      with zf.open(entry, "r") as stream:
        model_parser = _Streaming3mfModelParser(counts=parse_counts)
        objects, object_order, build_items = model_parser.parse_stream(
            stream, entry
        )

      if build_items:
        for item_object_id, item_matrix in build_items:
          _emit_3mf_object(
              objects,
              emitted_meshes,
              item_object_id,
              item_matrix,
              "",
              frozenset(),
              total_vertices=total_vertices,
              traversal_visits=traversal_visits,
          )
      else:
        for object_id in object_order:
          obj_record = objects[object_id]
          if obj_record.vertices and obj_record.indices:
            _append_3mf_mesh(
                emitted_meshes,
                total_vertices,
                obj_record.name or f"Object_{object_id}",
                obj_record.vertices,
                obj_record.indices,
                obj_record.color,
            )

  return _build_3mf_mesh_data(emitted_meshes)


def _mesh_bounds(
    vertices: Sequence[tuple[float, float, float]],
) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
  if not vertices:
    return (0.0, 0.0, 0.0), (0.0, 0.0, 0.0)
  return (
      (
          min(v[0] for v in vertices),
          min(v[1] for v in vertices),
          min(v[2] for v in vertices),
      ),
      (
          max(v[0] for v in vertices),
          max(v[1] for v in vertices),
          max(v[2] for v in vertices),
      ),
  )


def _normalize_rgba_color(raw: object) -> list[float] | None:
  """Validates and normalizes an RGB or RGBA sequence into clamped floats.

  Args:
    raw: Candidate 3- or 4-element RGB/RGBA sequence.

  Returns:
    A 4-element `[r, g, b, a]` list clamped to `[0.0, 1.0]`, or `None` when
    `raw` is not a 3- or 4-element non-string sequence or contains `bool`,
    non-numeric, or non-finite entries.
  """
  if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
    return None
  if len(raw) not in (3, 4):
    return None
  values: list[float] = []
  for item in raw:
    if isinstance(item, bool) or not isinstance(item, (int, float)):
      return None
    fval = float(item)
    if not math.isfinite(fval):
      return None
    values.append(min(1.0, max(0.0, fval)))
  if len(values) == 3:
    values.append(1.0)
  return values


def parse_step_colour_rgb(
    step_path: str | pathlib.Path,
) -> Sequence[tuple[float, float, float, float]]:
  """Extracts distinct ISO-10303-21 `COLOUR_RGB` entries from a STEP file.

  Args:
    step_path: Path to an ASCII `.step` / `.stp` file.

  Returns:
    Ordered list of unique `(r, g, b, 1.0)` RGBA tuples clamped to `[0.0, 1.0]`.
  """
  path = pathlib.Path(step_path)
  if not path.is_file():
    return []
  try:
    text = path.read_text(encoding="utf-8", errors="replace")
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


def preserve_step_node_colors(
    nodes: Sequence[Mapping[str, Any]],
    step_path: str | pathlib.Path | None = None,
) -> list[dict[str, Any]]:
  """Preserves STEP/XCAF part colors on extracted nodes with clean fallback.

  When OpenCASCADE XCAF color metadata is present on a node (`xcaf_color_rgba`
  or `color_rgba`), the real RGB/RGBA color is preserved verbatim rather than
  overwritten with a default palette color. When a node has no valid XCAF color,
  falls back to STEP `COLOUR_RGB` metadata (if present on `step_path`) or the
  neutral default fallback color.

  Args:
    nodes: Raw node dictionaries returned by STEP extraction.
    step_path: Optional source `.step`/`.stp` path used only when a node lacks
      XCAF color metadata.

  Returns:
    List of normalized node dictionaries with valid `color_rgba` and
    `color_source` fields.
  """
  step_rgb_palette: Sequence[tuple[float, float, float, float]] | None = None
  normalized: list[dict[str, Any]] = []
  for idx, raw_node in enumerate(nodes):
    node = dict(raw_node)
    existing_source = str(node.get("color_source") or "").strip().lower()
    xcaf_rgba = _normalize_rgba_color(node.get("xcaf_color_rgba"))
    node_rgba = _normalize_rgba_color(node.get("color_rgba"))

    if xcaf_rgba is not None:
      node["color_rgba"] = xcaf_rgba
      node["color_source"] = "xcaf"
    elif node_rgba is not None and existing_source != "fallback":
      node["color_rgba"] = node_rgba
      node["color_source"] = existing_source or "xcaf"
    else:
      if step_rgb_palette is None and step_path is not None:
        step_rgb_palette = parse_step_colour_rgb(step_path)
      if step_rgb_palette:
        chosen = step_rgb_palette[idx if idx < len(step_rgb_palette) else 0]
        node["color_rgba"] = list(chosen)
        node["color_source"] = "step_rgb"
      elif node_rgba is not None:
        node["color_rgba"] = node_rgba
        node["color_source"] = "fallback"
      else:
        node["color_rgba"] = list(_DEFAULT_STEP_FALLBACK_COLOR)
        node["color_source"] = "fallback"
    normalized.append(node)
  return normalized


_OCP_PYTHON_ENV_VARS = occt_env._OCCT_PYTHON_ENV_VARS  # pylint: disable=protected-access
_OCP_VENV_ENV_VARS = occt_env._OCCT_VENV_ENV_VARS  # pylint: disable=protected-access
_OCP_DATA_DIR_ENV_VARS = occt_env._OCCT_DATA_DIR_ENV_VARS  # pylint: disable=protected-access
_OCP_PIPE_READ_BYTES = 65536
_is_existing_file = occt_env._is_usable_python_executable  # pylint: disable=protected-access
_expand_user_path = occt_env._expand_user_path  # pylint: disable=protected-access
_venv_python_candidates = occt_env._venv_python_candidates  # pylint: disable=protected-access


def _anchor_path(path: pathlib.Path) -> pathlib.Path | None:
  """Returns an absolute path without dereferencing symlinks, or `None`."""
  try:
    return path.absolute()
  except OSError:
    return None


def _find_ocp_python(
    *,
    env: Mapping[str, str] | None = None,
    home_dir: pathlib.Path | None = None,
    is_windows: bool | None = None,
) -> pathlib.Path | None:
  """Locates the GemCAD OpenCASCADE (`OCP`) virtualenv Python if installed."""
  resolved = occt_env.resolve_occt_python(
      env=env,
      home_dir=home_dir,
      is_windows=is_windows,
      system_venv_dirs=(),
  )
  return pathlib.Path(resolved) if resolved else None


_OCP_STEP_EXTRACTOR_SCRIPT = (
    pathlib.Path(__file__).resolve().parent / "step_ocp_extractor.py"
)
_OCP_FALLBACK_PROBE_TLS = threading.local()
_is_missing_ocp_module_error = occt_env.is_missing_ocp_error


def _iter_fallback_ocp_python_candidates(
    *,
    env: Mapping[str, str] | None = None,
    home_dir: pathlib.Path | None = None,
    is_windows: bool | None = None,
) -> list[pathlib.Path]:
  """Collects extended local/system Python executables that may host `OCP`."""
  cands = [
      pathlib.Path(p)
      for p in occt_env.iter_occt_python_candidates(
          env=env,
          home_dir=home_dir,
          is_windows=is_windows,
          include_extended_fallbacks=True,
      )
  ]
  if env is not None and sys.executable:
    win = (os.name == "nt") if is_windows is None else is_windows
    sys_py = pathlib.Path(sys.executable)
    if _is_existing_file(sys_py, is_windows=win):
      anchored = _anchor_path(sys_py)
      if anchored is not None:
        seen = {os.path.normcase(os.path.abspath(str(p))) for p in cands}
        if os.path.normcase(os.path.abspath(str(anchored))) not in seen:
          cands.append(anchored)
  return cands


def _is_windows_store_python_stub(py_path: pathlib.Path) -> bool:
  """Returns True for Microsoft Store zero-byte App Execution Alias shims."""
  return occt_env._windows_apps_stub_or_unusable(py_path, is_windows=True)  # pylint: disable=protected-access


def _python_imports_ocp(
    py_path: pathlib.Path, *, timeout_s: float = 5.0
) -> bool:
  """Returns True when `py_path` can `import OCP` cleanly."""
  return occt_env.python_has_module(
      str(py_path),
      "OCP",
      timeout_s=timeout_s,
      run_fn=subprocess.run,
  )


def _find_working_ocp_python(
    *,
    failed_python: pathlib.Path | None = None,
    env: Mapping[str, str] | None = None,
    home_dir: pathlib.Path | None = None,
    is_windows: bool | None = None,
    max_probe_s: float = 10.0,
) -> pathlib.Path | None:
  """Returns the first extended candidate Python executable able to import `OCP`."""
  skip_keys: set[str] = set()
  if failed_python is not None:
    skip_keys.add(os.path.normcase(os.path.abspath(str(failed_python))))
    try:
      skip_keys.add(os.path.normcase(os.path.realpath(str(failed_python))))
    except OSError:
      pass
  deadline = time.monotonic() + max(0.5, float(max_probe_s))
  for cand in _iter_fallback_ocp_python_candidates(
      env=env, home_dir=home_dir, is_windows=is_windows
  ):
    if _is_windows_store_python_stub(cand):
      continue
    cand_keys = {os.path.normcase(os.path.abspath(str(cand)))}
    try:
      cand_keys.add(os.path.normcase(os.path.realpath(str(cand))))
    except OSError:
      pass
    if cand_keys & skip_keys:
      continue
    remaining = deadline - time.monotonic()
    if remaining <= 0:
      break
    if _python_imports_ocp(cand, timeout_s=min(5.0, remaining)):
      return cand
  return None


def _pump_pipe_to_queue(
    stream: IO[bytes],
    stream_name: str,
    event_queue: queue.Queue[tuple[str, bytes | None]],
) -> None:
  """Reads pipe chunks into `event_queue` until EOF, then closes `stream`."""
  try:
    while True:
      if isinstance(stream, io.BufferedIOBase):
        chunk = stream.read1(_OCP_PIPE_READ_BYTES)
      else:
        chunk = stream.read(_OCP_PIPE_READ_BYTES)
      if not chunk:
        break
      event_queue.put((stream_name, chunk))
  except (OSError, ValueError):
    # Pipe closed or broken while subprocess was terminating.
    pass
  finally:
    try:
      stream.close()
    except (OSError, ValueError):
      # Ignore close errors on already-closed or broken pipes.
      pass
    event_queue.put((stream_name, None))


def _consume_ocp_stderr_lines(
    stderr_buf: bytes,
    stderr_lines: list[str],
    last_progress: dict[str, Any],
    on_progress: Callable[[dict[str, Any]], None] | None,
) -> tuple[bytes, dict[str, Any]]:
  """Parses complete NDJSON progress lines and diagnostics from `stderr_buf`."""
  while b"\n" in stderr_buf:
    raw_line, stderr_buf = stderr_buf.split(b"\n", 1)
    line_str = raw_line.decode("utf-8", errors="replace").strip()
    if not line_str:
      continue
    try:
      evt = json.loads(line_str)
    except ValueError:
      stderr_lines.append(line_str)
      continue
    if isinstance(evt, dict) and evt.get("event") == "progress":
      last_progress = evt
      if on_progress is not None:
        on_progress(evt)
    else:
      stderr_lines.append(line_str)
  return stderr_buf, last_progress


def _run_ocp_extractor_subprocess(
    ocp_py: pathlib.Path,
    helper: pathlib.Path,
    step_path: pathlib.Path,
    store: gcv_schema.ContentAddressedStore,
    *,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    stall_timeout_s: float = 90.0,
    max_total_s: float = 210.0,
    max_active_s: float | None = None,
    active_extension_step_s: float = 60.0,
    preserve_step_colors: bool = True,
) -> tuple[dict[str, Any] | None, str]:
  """Runs one `step_ocp_extractor.py` subprocess and returns `(parsed, stderr_tail)`."""
  cmd = [
      str(ocp_py),
      str(helper),
      str(step_path),
      str(store.chunks_dir),
      "--deflection",
      "0.05",
      "--angular-deflection",
      "0.10",
  ]
  if not preserve_step_colors:
    cmd.append("--no-colors")
  last_progress: dict[str, Any] = {"phase": "starting", "done": 0, "total": 0}
  stdout_chunks: list[bytes] = []
  stderr_lines: list[str] = []
  stderr_buf = b""

  try:
    proc = subprocess.Popen(
        cmd,
        cwd=tempfile.gettempdir(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
  except OSError as err:
    logging.warning(
        "OCP STEP extraction launch error for %s: %s", step_path, err
    )
    return None, str(err)

  if proc.stdout is None or proc.stderr is None:
    for stream in (proc.stdout, proc.stderr):
      if stream is not None:
        try:
          stream.close()
        except (OSError, ValueError):
          # Ignore close errors while tearing down partial pipes.
          pass
    try:
      proc.kill()
      proc.wait(timeout=2.0)
    except (OSError, subprocess.SubprocessError):
      # Best-effort cleanup if subprocess pipes were unavailable.
      pass
    return None, ""

  def _unbiased_clock_s() -> float:
    if os.name == "nt":
      try:
        ticks = ctypes.c_uint64(0)
        if ctypes.windll.kernel32.QueryUnbiasedInterruptTime(  # type: ignore[attr-defined]
            ctypes.byref(ticks)
        ):
          return float(ticks.value) / 10_000_000.0
      except (AttributeError, OSError):
        pass
    return time.monotonic()

  start_t = _unbiased_clock_s()
  last_activity = start_t
  prev_wall_t = time.time()
  prev_work_t = start_t
  eff_max_total_s = float(max_total_s)
  if max_active_s is not None:
    hard_active_ceiling_s = max(eff_max_total_s, float(max_active_s))
  elif eff_max_total_s >= 60.0:
    hard_active_ceiling_s = max(eff_max_total_s, 600.0)
  else:
    hard_active_ceiling_s = eff_max_total_s
  ext_step_s = max(1.0, float(active_extension_step_s))
  progress_events_seen = 0
  prev_ext_progress_events = 0
  last_progress_marker = ("starting", 0, 0)
  event_queue: queue.Queue[tuple[str, bytes | None]] = queue.Queue()
  stdout_thread = threading.Thread(
      target=_pump_pipe_to_queue,
      args=(proc.stdout, "stdout", event_queue),
      name="ocp-stdout-reader",
      daemon=True,
  )
  stderr_thread = threading.Thread(
      target=_pump_pipe_to_queue,
      args=(proc.stderr, "stderr", event_queue),
      name="ocp-stderr-reader",
      daemon=True,
  )
  stalled = False

  try:
    stdout_thread.start()
    stderr_thread.start()
    open_streams = 2
    while open_streams > 0:
      now = _unbiased_clock_s()
      now_wall = time.time()
      wall_delta = now_wall - prev_wall_t
      work_delta = max(0.0, now - prev_work_t)
      sleep_gap_s = wall_delta - work_delta
      prev_wall_t = now_wall
      prev_work_t = now
      if wall_delta > 0.0 and sleep_gap_s >= 15.0:
        logging.info(
            "System sleep/wake detected during OCP STEP extraction of %s"
            " (~%.1fs asleep); resetting stall timer and preserving awake"
            " budget.",
            step_path,
            sleep_gap_s,
        )
        last_activity = now
        if on_progress is not None:
          on_progress({
              "event": "progress",
              "phase": "resumed_after_wake",
              "sleep_gap_s": round(sleep_gap_s, 1),
              "done": int(last_progress.get("done") or 0),
              "total": int(last_progress.get("total") or 0),
              "healthy": True,
          })

      elapsed_total = now - start_t
      elapsed_idle = now - last_activity
      if elapsed_total > eff_max_total_s:
        max_healthy_idle_s = min(30.0, max(1.0, stall_timeout_s / 2.0))
        can_extend = (
            eff_max_total_s < hard_active_ceiling_s
            and progress_events_seen > prev_ext_progress_events
            and elapsed_idle < max_healthy_idle_s
        )
        if can_extend:
          prev_ext_progress_events = progress_events_seen
          eff_max_total_s = min(
              hard_active_ceiling_s, eff_max_total_s + ext_step_s
          )
          logging.info(
              "Extending OCP STEP extraction ceiling to %.1fs on %s (healthy"
              " progress: %s).",
              eff_max_total_s,
              step_path,
              last_progress,
          )
          if on_progress is not None:
            on_progress({
                "event": "progress",
                "phase": str(last_progress.get("phase") or "tessellating"),
                "done": int(last_progress.get("done") or 0),
                "total": int(last_progress.get("total") or 0),
                "extended_ceiling_s": round(eff_max_total_s, 1),
                "healthy": True,
            })
        else:
          stalled = True
          logging.warning(
              "OCP STEP extraction exceeded hard ceiling %.1fs on %s; killing"
              " PID %d",
              eff_max_total_s,
              step_path,
              proc.pid,
          )
          proc.kill()
          break

      if elapsed_idle > stall_timeout_s:
        try:
          stream_name, chunk = event_queue.get_nowait()
        except queue.Empty:
          stalled = True
          logging.warning(
              "OCP STEP extraction stalled after %.1fs with no progress on %s"
              " (last progress: %s); killing PID %d",
              elapsed_idle,
              step_path,
              last_progress,
              proc.pid,
          )
          proc.kill()
          break
      else:
        remaining = min(
            stall_timeout_s - elapsed_idle,
            eff_max_total_s - elapsed_total,
        )
        poll_timeout = min(0.5, max(0.01, remaining))
        try:
          stream_name, chunk = event_queue.get(timeout=poll_timeout)
        except queue.Empty:
          continue

      if chunk is None:
        open_streams -= 1
        continue

      last_activity = _unbiased_clock_s()
      if stream_name == "stdout":
        stdout_chunks.append(chunk)
      else:
        stderr_buf += chunk
        stderr_buf, last_progress = _consume_ocp_stderr_lines(
            stderr_buf, stderr_lines, last_progress, on_progress
        )
        new_marker = (
            str(last_progress.get("phase") or ""),
            int(last_progress.get("done") or 0),
            int(last_progress.get("total") or 0),
        )
        if new_marker != last_progress_marker:
          last_progress_marker = new_marker
          progress_events_seen += 1
    proc.wait(timeout=5.0)
  except (OSError, subprocess.SubprocessError) as err:
    logging.warning("OCP STEP extraction error for %s: %s", step_path, err)
    try:
      proc.kill()
      proc.wait(timeout=2.0)
    except (OSError, subprocess.SubprocessError):
      # Best-effort cleanup after subprocess failure.
      pass
    return None, str(err)
  finally:
    if proc.poll() is None:
      try:
        proc.kill()
        proc.wait(timeout=2.0)
      except (OSError, subprocess.SubprocessError):
        # Best-effort cleanup if the loop exited via an unexpected exception.
        pass
    join_deadline = time.monotonic() + (0.5 if stalled else 1.0)
    for thread, stream in (
        (stdout_thread, proc.stdout),
        (stderr_thread, proc.stderr),
    ):
      if thread.is_alive():
        thread.join(timeout=max(0.0, join_deadline - time.monotonic()))
      if not thread.is_alive():
        try:
          stream.close()
        except (OSError, ValueError):
          # Stream was already closed by the reader thread.
          pass

  if stalled:
    return None, "\n".join(stderr_lines[-5:])
  if stderr_buf.strip():
    stderr_lines.append(stderr_buf.decode("utf-8", errors="replace").strip())
  stderr_tail = "\n".join(stderr_lines[-5:])
  stdout_text = (
      b"".join(stdout_chunks).decode("utf-8", errors="replace").strip()
  )
  if proc.returncode != 0 or not stdout_text:
    logging.warning(
        "OCP STEP extraction failed (rc=%d) for %s: %s",
        proc.returncode,
        step_path,
        stderr_tail,
    )
    return None, stderr_tail
  try:
    parsed = json.loads(stdout_text)
  except ValueError as err:
    logging.warning(
        "Invalid JSON from OCP extractor for %s: %s", step_path, err
    )
    return None, stderr_tail
  return (
      parsed if isinstance(parsed, dict) and parsed.get("ok") else None
  ), stderr_tail


def _extract_step_with_ocp(
    step_path: pathlib.Path,
    store: gcv_schema.ContentAddressedStore,
    *,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    stall_timeout_s: float = 90.0,
    max_total_s: float = 210.0,
    preserve_step_colors: bool = True,
) -> dict[str, Any] | None:
  """Tessellates a real `.step`/`.stp` B-Rep assembly using OCP XCAF.

  Uses two daemon reader threads feeding a `queue.Queue` (portable across POSIX
  and Windows pipes, avoiding `selectors` which rejects Windows pipes with
  WinError 10038) with a progress-aware stall watchdog: resets the stall timer
  on every NDJSON progress heartbeat emitted to `stderr` (or any `stdout`
  bytes), so healthy large assemblies finish cleanly while genuinely hung
  processes are terminated quickly.

  Args:
    step_path: Path to the STEP/IGES/BREP file to tessellate.
    store: Target non-CitC `ContentAddressedStore` for `.glb` chunk output.
    on_progress: Optional callback invoked with parsed progress heartbeat dicts.
    stall_timeout_s: Max seconds allowed without progress before killing.
    max_total_s: Hard upper bound in seconds for the entire extraction.
    preserve_step_colors: When True (default), extracts STEP/XCAF colors.

  Returns:
    Parsed JSON result dictionary containing `nodes`, `brep_topology`, and
    bounding box metadata, or `None` if the local OCP virtualenv is unavailable
    or subprocess extraction fails.
  """
  _OCP_FALLBACK_PROBE_TLS.missing_ocp_without_fallback = False
  helper = _OCP_STEP_EXTRACTOR_SCRIPT
  if not helper.is_file():
    return None
  ocp_py = _find_ocp_python()
  if ocp_py is None:
    ocp_py = _find_working_ocp_python()
  if ocp_py is None:
    _OCP_FALLBACK_PROBE_TLS.missing_ocp_without_fallback = True
    return None
  parsed, stderr_tail = _run_ocp_extractor_subprocess(
      ocp_py,
      helper,
      step_path,
      store,
      on_progress=on_progress,
      stall_timeout_s=stall_timeout_s,
      max_total_s=max_total_s,
      preserve_step_colors=preserve_step_colors,
  )
  if parsed is not None:
    return parsed
  if _is_missing_ocp_module_error(stderr_tail):
    fallback_py = _find_working_ocp_python(failed_python=ocp_py)
    if fallback_py is not None:
      retry_parsed, _ = _run_ocp_extractor_subprocess(
          fallback_py,
          helper,
          step_path,
          store,
          on_progress=on_progress,
          stall_timeout_s=stall_timeout_s,
          max_total_s=max_total_s,
          preserve_step_colors=preserve_step_colors,
      )
      return retry_parsed
    _OCP_FALLBACK_PROBE_TLS.missing_ocp_without_fallback = True
  return None


def _find_sibling_with_exts(
    fpath: pathlib.Path, exts: Sequence[str]
) -> pathlib.Path | None:
  """Finds a sibling file sharing `fpath.stem` with any extension in `exts`."""
  stem_low = fpath.stem.lower()
  try:
    for cand in fpath.parent.iterdir():
      if (
          cand.is_file()
          and cand.stem.lower() == stem_low
          and cand.suffix.lower() in exts
      ):
        return cand
  except OSError:
    pass
  return None


def _find_native_part_file(assembly_path: pathlib.Path, part_name: str) -> str:
  """Read-only lookup for an existing same-folder `.SLDPRT`/`.STEP` part file."""
  stem_low = part_name.strip().lower()
  if not stem_low:
    return ""
  try:
    for ext in (".sldprt", ".prt", ".ipt", ".step", ".stp"):
      for cand in assembly_path.parent.iterdir():
        if (
            cand.is_file()
            and cand.stem.lower() == stem_low
            and cand.suffix.lower() == ext
        ):
          return str(cand)
  except OSError:
    pass
  return ""


def ingest_path_to_bundle(
    path_str: str,
    store: gcv_schema.ContentAddressedStore,
    *,
    tool_hint: str = "",
    force_rebuild: bool = False,
    preserve_step_colors: bool = True,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
  """Ingests a single CAD/ECAD/CAE file read-only into a cached `.gcv` bundle.

  Never modifies, moves, or reorganizes user files and never crawls unrelated
  directories to create shadow multi-file groupings.

  Args:
    path_str: Local filesystem path or supported URI (`https://`, etc.).
    store: Target non-CitC `ContentAddressedStore`.
    tool_hint: Optional explicit source tool name.
    force_rebuild: When True, removes any stale cached bundle files before
      re-ingesting from source.
    preserve_step_colors: When True (default), extracts STEP/XCAF colors.
    on_progress: Optional callback receiving progress heartbeat dicts during
      long extractions.

  Returns:
    Dictionary containing `scene_id`, `manifest`, and `bundle_dir`.

  Raises:
    RuntimeError: If neutral B-Rep STEP/IGES/BREP extraction fails or returns
      no geometry.
  """
  scene_key = (
      f"{path_str}|{tool_hint}"
      if preserve_step_colors
      else f"{path_str}|{tool_hint}|nocolor"
  )
  scene_hash = hashlib.sha256(scene_key.encode("utf-8")).hexdigest()[:16]
  scene_id = f"scene_{scene_hash}"
  if force_rebuild:
    stale_dir = store.bundle_dir(scene_id)
    if stale_dir.is_dir():
      shutil.rmtree(stale_dir, ignore_errors=True)
  else:
    cached_manifest_path = store.read_bundle_file(scene_id, "manifest.json")
    if cached_manifest_path is not None:
      try:
        cached_manifest = json.loads(
            cached_manifest_path.read_text(encoding="utf-8")
        )
        src_meta = cached_manifest.get("source") or {}
        src_path = pathlib.Path(path_str).expanduser()
        if src_path.is_file():
          st = src_path.stat()
          if (
              src_meta.get("source_mtime_ns") == st.st_mtime_ns
              and src_meta.get("source_size") == st.st_size
          ):
            return {
                "scene_id": scene_id,
                "manifest": cached_manifest,
                "bundle_dir": str(cached_manifest_path.parent),
            }
      except (OSError, ValueError):
        pass
  tool = infer_tool_from_path(path_str, tool_hint)

  def _emit_bundle(
      *,
      title: str,
      source_tool: str,
      native_path: str,
      native_handoff: Mapping[str, Any],
      tabs: list[str],
      default_tab: str,
      unit_system: str = "mm",
      nodes: list[dict[str, Any]] | None = None,
      source_extra: Mapping[str, Any] | None = None,
      manifest_extra: Mapping[str, Any] | None = None,
      **bundle_kwargs: Any,
  ) -> dict[str, Any]:
    source_dict: dict[str, Any] = {
        "tool": source_tool,
        "native_path": native_path,
        "unit_system": unit_system,
        "up_axis": "Z",
        "world_offset_mm": [0.0, 0.0, 0.0],
    }
    if source_extra:
      source_dict.update(source_extra)
    manifest: dict[str, Any] = {
        "schema_version": gcv_schema.SCHEMA_VERSION,
        "scene_id": scene_id,
        "title": title,
        "source": source_dict,
        "native_handoff": native_handoff,
        **(manifest_extra or {}),
        "tabs": tabs,
        "default_tab": default_tab,
        "nodes": [] if nodes is None else nodes,
        "pmi_annotations": [],
    }
    bdir = store.write_bundle(scene_id, manifest, **bundle_kwargs)
    return {"scene_id": scene_id, "manifest": manifest, "bundle_dir": str(bdir)}

  if tool == "cloud_uri":
    fp = _resolve_cloud_uri_uri(path_str)
    if fp.get("status") == "unsupported_uri" or not fp.get("supported", True):
      raise ValueError(
          str(fp.get("error") or f"Unsupported URI scheme: {path_str}")
      )
    model_id = str(fp.get("model_id") or path_str)
    if isinstance(fp.get("handoff"), Mapping):
      handoff_dict = dict(fp["handoff"])
    else:
      handoff_dict = build_native_handoff(
          path_str,
          tool_hint="cloud_uri",
          url=str(fp.get("viewer_url") or ""),
      ).to_dict()
    return _emit_bundle(
        title=f"External Fast-Path: {model_id}",
        source_tool="cloud_uri",
        native_path=path_str,
        native_handoff=handoff_dict,
        manifest_extra={"cloud_uri_fastpath": fp},
        tabs=["3d", "pcb_2d", "schematic"],
        default_tab="3d",
    )

  fpath = pathlib.Path(path_str).expanduser()
  ext = fpath.suffix.lower()
  handoff = build_native_handoff(str(fpath), tool_hint=tool_hint)

  if ext == ".kicad_pcb" and fpath.is_file():
    return _emit_bundle(
        title=f"{fpath.name}",
        source_tool="kicad",
        native_path=str(fpath),
        native_handoff=handoff.to_dict(),
        tabs=["pcb_2d"],
        default_tab="pcb_2d",
        ecad=parse_kicad_pcb(fpath),
    )

  # Native neutral B-Rep (.step/.stp/.iges/.igs/.brep) OR closed CAD binary
  # with same-stem neutral B-Rep export in the same folder.
  step_source: pathlib.Path | None = None
  effective_tool = tool
  if ext in (".step", ".stp", ".iges", ".igs", ".brep") and fpath.is_file():
    step_source = fpath
    sw_sib = _find_sibling_with_exts(fpath, (".sldasm", ".sldprt"))
    if sw_sib is not None and not tool_hint:
      effective_tool = "solidworks"
      handoff = build_native_handoff(str(sw_sib), tool_hint="solidworks")
  elif (
      ext in (".sldasm", ".sldprt", ".iam", ".ipt", ".prt", ".asm")
      and fpath.is_file()
  ):
    step_source = _find_sibling_with_exts(
        fpath, (".step", ".stp", ".iges", ".igs", ".brep")
    )

  if step_source is not None:
    ocp_t0 = time.monotonic()
    _OCP_FALLBACK_PROBE_TLS.missing_ocp_without_fallback = False
    ocp_res = _extract_step_with_ocp(
        step_source,
        store,
        on_progress=on_progress,
        preserve_step_colors=preserve_step_colors,
    )
    if ocp_res and ocp_res.get("nodes"):
      if ocp_res.get("colors_resolved") or not preserve_step_colors:
        step_nodes = [dict(node) for node in ocp_res["nodes"]]
      else:
        step_nodes = preserve_step_node_colors(ocp_res["nodes"], step_source)
      for node in step_nodes:
        part_native = _find_native_part_file(fpath, str(node.get("name", "")))
        if part_native:
          node["native_part_path"] = part_native
      kin_bundle = {
          "clusters": {},
          "node_to_cluster": {},
          "grounded_clusters": [],
          "explode_vectors": ocp_res.get("explode_vectors", []),
          "mates": [],
      }
      try:
        src_stat = fpath.stat()
        src_mtime_ns = src_stat.st_mtime_ns
        src_size = src_stat.st_size
      except OSError:
        src_mtime_ns = 0
        src_size = 0
      return _emit_bundle(
          title=f"{fpath.name}",
          source_tool=effective_tool,
          native_path=str(fpath),
          native_handoff=handoff.to_dict(),
          tabs=["3d"],
          default_tab="3d",
          nodes=step_nodes,
          source_extra={
              "source_mtime_ns": src_mtime_ns,
              "source_size": src_size,
          },
          brep_topology=ocp_res.get("brep_topology"),
          kinematics=kin_bundle,
      )
    if step_source == fpath:
      ocp_elapsed_s = time.monotonic() - ocp_t0
      missing_ocp_no_fb = bool(
          getattr(
              _OCP_FALLBACK_PROBE_TLS, "missing_ocp_without_fallback", False
          )
      )
      if not _find_ocp_python() or missing_ocp_no_fb:
        raise RuntimeError(
            f"Failed to extract 3D B-Rep geometry from {fpath.name}: no"
            " OpenCASCADE (OCP) Python runtime was found. Open the model in a"
            " connected desktop CAD session or install the open-source CAD"
            " runtime via `gemcad_setup(adapter='opensource')`."
        )
      if ocp_elapsed_s >= 10.0:
        raise RuntimeError(
            f"Failed to extract 3D B-Rep geometry from {fpath.name}:"
            " OpenCASCADE (OCP) extraction timed out after"
            f" {ocp_elapsed_s:.1f}s. Try opening a smaller subassembly STEP or"
            " inspecting the model in a connected desktop CAD session."
        )
      raise RuntimeError(
          f"Failed to extract 3D B-Rep geometry from {fpath.name}: OpenCASCADE"
          " (OCP) extraction failed or produced 0 parts. Verify the STEP file"
          " or inspect the model in a connected desktop CAD session."
      )

  if ext == ".kicad_sch" and fpath.is_file():
    return _emit_bundle(
        title=f"KiCad Schematic: {fpath.name}",
        source_tool="kicad",
        native_path=str(fpath),
        native_handoff=handoff.to_dict(),
        tabs=["schematic"],
        default_tab="schematic",
        schematic=parse_kicad_sch(fpath),
    )

  if ext == ".dxf" and fpath.is_file():
    drawing = parse_ascii_dxf(fpath)
    dxf_unit = (
        drawing["sheets"][0].get("unit", "mm")
        if drawing.get("sheets")
        else "mm"
    )
    return _emit_bundle(
        title=f"AutoCAD DXF: {fpath.name}",
        source_tool="autocad",
        native_path=str(fpath),
        native_handoff=handoff.to_dict(),
        unit_system=dxf_unit,
        tabs=["drawing_2d"],
        default_tab="drawing_2d",
        drawing_2d=drawing,
    )

  if ext in (".frd", ".vtk", ".vtu") and fpath.is_file():
    sim_bundle = (
        sim_processor.parse_calculix_frd(fpath)
        if ext == ".frd"
        else sim_processor.parse_vtk_or_vtu(fpath)
    )
    return _emit_bundle(
        title=f"{fpath.name}",
        source_tool="calculix" if ext == ".frd" else tool,
        native_path=str(fpath),
        native_handoff=handoff.to_dict(),
        tabs=["sim", "3d"],
        default_tab="sim",
        sim_bundle=sim_bundle,
    )

  if ext in (".raw", ".s1p", ".s2p", ".s4p") and fpath.is_file():
    spice = (
        sim_processor.parse_spice_raw(fpath)
        if ext == ".raw"
        else sim_processor.parse_touchstone_snp(fpath)
    )
    return _emit_bundle(
        title=f"Waveforms: {fpath.name}",
        source_tool=tool,
        native_path=str(fpath),
        native_handoff=handoff.to_dict(),
        unit_system="SI",
        tabs=["waveforms"],
        default_tab="waveforms",
        spice_bundle={"plots": [spice]},
    )

  if ext == ".3mf" and fpath.is_file():
    meshes = parse_3mf_meshes(fpath)
    nodes_list: list[dict[str, Any]] = []
    for idx, mesh in enumerate(meshes):
      chunk_hash = store.put_chunk(gcv_schema.build_glb_from_meshes([mesh]))
      bmin, bmax = _mesh_bounds(mesh.vertices)
      node = gcv_schema.SceneNode(
          node_id=f"part_{idx + 1}",
          name=mesh.name,
          chunk_hash=chunk_hash,
          color_rgba=mesh.color_rgba,
          bbox_min_mm=bmin,
          bbox_max_mm=bmax,
      )
      nodes_list.append(node.to_dict())
    kin = {
        "clusters": {},
        "node_to_cluster": {},
        "grounded_clusters": [],
        "explode_vectors": kinematics_processor.compute_auto_explode_steps(
            nodes_list
        ),
        "mates": [],
    }
    return _emit_bundle(
        title=f"{fpath.name}",
        source_tool=tool,
        native_path=str(fpath),
        native_handoff=handoff.to_dict(),
        tabs=["3d"],
        default_tab="3d",
        nodes=nodes_list,
        kinematics=kin,
    )

  if ext in (".stl", ".obj", ".glb") and fpath.is_file():
    if ext == ".glb":
      chunk_hash = store.put_chunk(fpath.read_bytes())
      bmin, bmax = (-50.0, -50.0, -50.0), (50.0, 50.0, 50.0)
    else:
      mesh = parse_stl_mesh(fpath) if ext == ".stl" else parse_obj_mesh(fpath)
      chunk_hash = store.put_chunk(gcv_schema.build_glb_from_meshes([mesh]))
      bmin, bmax = _mesh_bounds(mesh.vertices)
    node_dict = gcv_schema.SceneNode(
        node_id="part_root",
        name=fpath.stem,
        chunk_hash=chunk_hash,
        bbox_min_mm=bmin,
        bbox_max_mm=bmax,
    ).to_dict()
    kin = {
        "explode_vectors": kinematics_processor.compute_auto_explode_steps(
            [node_dict]
        ),
        "mates": [],
    }
    return _emit_bundle(
        title=f"3D Model: {fpath.name}",
        source_tool=tool,
        native_path=str(fpath),
        native_handoff=handoff.to_dict(),
        tabs=["3d"],
        default_tab="3d",
        nodes=[node_dict],
        kinematics=kin,
    )

  # Commercial proprietary binary without active Windows bridge: provide
  # structured fallback manifest so the user gets 1-click native handoff.
  degraded_handoff = build_native_handoff(
      str(fpath),
      tool_hint=tool_hint,
      degraded_reasons=(
          (
              f"Native {tool} file requires connected {tool} extractor or"
              " neutral STEP/GLB export; click 'Open in Native App' to inspect"
              " directly."
          ),
      ),
  )
  return _emit_bundle(
      title=f"{fpath.name} ({tool.upper()})",
      source_tool=tool,
      native_path=str(fpath),
      native_handoff=degraded_handoff.to_dict(),
      tabs=["3d"],
      default_tab="3d",
  )
