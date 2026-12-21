"""Unified SEP-1865 MCP App viewer engine and bridge for GemCAD.

Provides the unified `gemcad_viewer_*` MCP tools (gated behind
`feature_flags.universal_viewer`, default ON) backed directly by the in-process
`cad_viewer` extractors and content-addressed `.gcv` cache — with zero legacy
sidecar process and zero external frontend server requirement.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable, Mapping, Sequence
import ctypes
import dataclasses
import glob
import gzip
import hashlib
import importlib
import io
import json
import ntpath
import os
import pathlib
import platform
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import urllib.parse
import zlib

# pylint: disable=g-import-not-at-top
try:
  import corp_overlay
except ImportError:
  corp_overlay = None  # type: ignore[assignment]
from cad_checks import visual_diff as _cad_visual_diff
# pylint: enable=g-import-not-at-top

_CAD_VIEWER_LAZY_MODULES = frozenset({
    "demo_fixtures",
    "extractors",
    "gcv_schema",
    "session_core",
    "sim_processor",
})
_CAD_VIEWER_IMPORT_LOCK = threading.RLock()


def _unbiased_working_clock_s() -> float:
  """Returns monotonic seconds excluding Windows sleep/hibernate time."""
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


def _report_viewer_mcp_progress(
    path_label: str,
    evt: Mapping[str, Any],
) -> None:
  """Forwards viewer extraction heartbeats to the active MCP progress stream."""
  for mod_name in (
      "google3.learning.gemini.infotasks.physical_engineering.tool_harness.process_liveness",
      "_gemcad_shared_process_liveness",
      "process_liveness",
      "_gemcad_process_liveness",
  ):
    mod = sys.modules.get(mod_name)
    report_fn = (
        getattr(mod, "report_active_progress", None)
        if mod is not None
        else None
    )
    if callable(report_fn):
      phase = str(evt.get("phase") or "loading").replace("_", " ")
      done = int(evt.get("done") or 0)
      total = int(evt.get("total") or 0)
      if phase == "resumed after wake":
        sleep_s = float(evt.get("sleep_gap_s") or 0.0)
        msg = (
            f"Resumed loading {path_label} after system wake (~{sleep_s:.0f}s"
            " asleep)"
        )
        report_fn(
            msg,
            progress=float(done) if total > 0 else None,
            total=float(total) if total > 0 else None,
        )
      elif total > 0:
        pct = min(100, int(round((done / total) * 100.0)))
        msg = (
            f"Loading {path_label}: {phase} ({done}/{total} shapes, {pct}% —"
            " healthy)"
        )
        report_fn(msg, progress=float(done), total=float(total))
      else:
        msg = f"Loading {path_label}: {phase} (healthy)"
        report_fn(msg)
      return


def _get_cad_viewer_module(name: str) -> Any:
  """Lazily imports a `cad_viewer` submodule on first viewer use."""
  cached = globals().get(name)
  if cached is not None:
    return cached
  with _CAD_VIEWER_IMPORT_LOCK:
    cached = globals().get(name)
    if cached is not None:
      return cached
    mod: Any = None
    # pylint: disable=g-import-not-at-top
    match name:
      case "demo_fixtures":
        from cad_viewer import demo_fixtures as mod
      case "extractors":
        from cad_viewer import extractors as mod
      case "gcv_schema":
        from cad_viewer import gcv_schema as mod
      case "session_core":
        from cad_viewer import session_core as mod
      case "sim_processor":
        from cad_viewer import sim_processor as mod
      case _:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    # pylint: enable=g-import-not-at-top
    globals()[name] = mod
    return mod


def __getattr__(name: str) -> Any:  # pylint: disable=invalid-name  # PEP 562
  if name in _CAD_VIEWER_LAZY_MODULES:
    return _get_cad_viewer_module(name)
  raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:  # pylint: disable=invalid-name  # PEP 562
  return sorted(set(globals()) | _CAD_VIEWER_LAZY_MODULES)


DEFAULT_CACHE_DIR = pathlib.Path.home() / ".cache" / "gemcad_viewer"
_LAST_OPENED_STEP_LOCK = threading.Lock()
_LAST_OPENED_STEP_BY_CONV: dict[str, str] = {}
INLINE_VIEWER_RESOURCE_URI = "ui://gemcad/viewer_inline.html"
INLINE_VIEWER_MIME_TYPE = "text/html;profile=mcp-app"
OPEN_IN_AUXPANE_MARKDOWN = f"[Open CAD Viewport]({INLINE_VIEWER_RESOURCE_URI})"
DIRECT_MESH_FILE_VIEWER_EXTENSIONS: frozenset[str] = frozenset((".stl", ".glb"))
WORKSPACE_FILE_VIEWER_EXTENSIONS: tuple[str, ...] = (
    ".stl",
    ".glb",
    ".step",
    ".stp",
    ".iges",
    ".igs",
    ".brep",
    ".obj",
    ".3mf",
    ".dxf",
    ".kicad_pcb",
    ".kicad_sch",
    ".frd",
    ".vtk",
    ".vtu",
    ".raw",
    ".s1p",
    ".s2p",
    ".s4p",
)
PHASE1_FILE_VIEWER_EXTENSIONS: frozenset[str] = frozenset(
    WORKSPACE_FILE_VIEWER_EXTENSIONS
)
PHASE1_FILE_VIEWER_MAX_BYTES = 10 * 1024 * 1024
_MAX_FILE_BLOB_B64_CHARS = (
    ((PHASE1_FILE_VIEWER_MAX_BYTES + 2) // 3) * 4
) + 4096
_MAX_RAW_FILE_BLOB_B64_CHARS = _MAX_FILE_BLOB_B64_CHARS * 2
_SAFE_BLOB_STEM_RE = re.compile(r"[^A-Za-z0-9._-]+")
MAX_CAPTURE_PNG_BYTES = 8 * 1024 * 1024
DEFAULT_CAPTURE_FRESHNESS_S = 300.0
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_DATA_URL_PREFIX = "data:image/png;base64,"
_MAX_INLINE_HTML_BYTES = 10 * 1024 * 1024
_MAX_INLINE_STRUCTURED_MANIFEST_BYTES = 512 * 1024
_MAX_INLINE_OPEN_STRUCTURED_BYTES = 512 * 1024
_MAX_INLINE_SCENE_STRUCTURED_BYTES = 4 * 1024 * 1024
_MAX_INLINE_BUNDLE_BYTES = 8 * 1024 * 1024
_MAX_CHUNK_SLICE_BYTES = 6 * 1024 * 1024
_MAX_SINGLE_SHOT_CHUNK_BYTES = 8 * 1024 * 1024
_MAX_TOTAL_CHUNK_BYTES = 128 * 1024 * 1024
_MAX_CHUNK_BYTES = _MAX_SINGLE_SHOT_CHUNK_BYTES
_MAX_BATCH_CHUNK_BYTES = 6 * 1024 * 1024
_MAX_BATCH_CHUNK_COUNT = 64
_MAX_CHUNK_SIZES_ENTRIES = 512
_MIN_GZIP_CHUNK_BYTES = 1024
_GZIP_COMPRESS_LEVEL = 1
_ALLOWED_CHUNK_ENCODINGS: frozenset[str] = frozenset(("identity", "gzip"))
_ALLOWED_EXTERNAL_LINK_SCHEMES: frozenset[str] = frozenset(
    ("https", "http", "cloud_uri")
)
_SUPPORTED_VIEWER_FORMATS: tuple[str, ...] = (
    ".step",
    ".stp",
    ".iges",
    ".igs",
    ".brep",
    ".stl",
    ".obj",
    ".glb",
    ".3mf",
    ".kicad_pcb",
    ".kicad_sch",
    ".dxf",
    ".frd",
    ".vtk",
    ".vtu",
    ".raw",
    ".s1p",
    ".s2p",
    ".s4p",
    ".3dm",
    ".ifc",
    ".sldprt",
    ".sldasm",
    ".prt",
    ".asm",
    ".brd",
)
# File types `gemcad_viewer_open_native` may hand to the OS default app: the
# viewer formats above, the native CAD/ECAD/CAE sources that the extractors
# record as `native_handoff` targets, and inert documents and images. Anything
# else (executables, scripts, shortcuts, files without an extension) is refused
# because `os.startfile` and `xdg-open` would run it.
_NATIVE_LAUNCH_EXTENSIONS: frozenset[str] = frozenset((
    *_SUPPORTED_VIEWER_FORMATS,
    # Mechanical CAD.
    ".slddrw",
    ".drw",
    ".catpart",
    ".catproduct",
    ".catdrawing",
    ".ipt",
    ".iam",
    ".idw",
    ".f3d",
    ".par",
    ".psm",
    ".x_t",
    ".x_b",
    ".sat",
    ".jt",
    ".fcstd",
    ".scad",
    ".dwg",
    # ECAD.
    ".mcm",
    ".sip",
    ".dsn",
    ".cpm",
    ".csa",
    ".pcbdoc",
    ".schdoc",
    ".prjpcb",
    # CAE, simulation and BIM.
    ".inp",
    ".cir",
    ".aedt",
    ".spd",
    ".cst",
    ".odb",
    ".mph",
    ".rvt",
    ".nwd",
    # Meshes, documents and images.
    ".gltf",
    ".ply",
    ".blend",
    ".pdf",
    ".png",
    ".jpg",
    ".jpeg",
))
# Creo writes versioned files such as `bracket.prt.3`. Require a non-empty stem,
# ASCII digits, and end-of-string (`\Z`) so dotfiles like `.prt.3` or names with
# trailing newlines like `bracket.prt.3\n` are not treated as `.prt`.
_CREO_VERSIONED_NAME_RE = re.compile(
    r"^.+\.(prt|asm|drw)\.[0-9]+\Z", re.IGNORECASE
)
_INLINE_BUNDLE_SPECS: tuple[tuple[str, str], ...] = (
    ("kinematics.json", "kinematics"),
    ("ecad.json", "ecad"),
    ("schematic.json", "schematic"),
    ("drawing_2d.json", "drawing_2d"),
    ("sim_bundle.json", "sim_bundle"),
    ("spice_bundle.json", "spice_bundle"),
    ("compare_manifest.json", "compare_manifest"),
    ("brep_topology.json", "brep_topology"),
)
_INLINE_BUNDLE_KEY_BY_FILENAME: Mapping[str, str] = dict(_INLINE_BUNDLE_SPECS)
_ALLOWED_INLINE_BUNDLE_FILES: frozenset[str] = frozenset(
    ("manifest.json", *(fname for fname, _ in _INLINE_BUNDLE_SPECS))
)
_VALID_CHUNK_HASH_RE = re.compile(r"^[a-fA-F0-9]{8,64}$")
# Match `ContentAddressedStore.bundle_dir()`'s exact safe charset
# (`[A-Za-z0-9_-]`): forbids `.`, `..`, leading `.`, path separators, and
# anchors with `\Z` so trailing newlines cannot bypass `$`.
_VALID_SCENE_ID_RE = re.compile(r"\A[A-Za-z0-9_-]{1,128}\Z")


def _is_valid_scene_id(scene_id: str) -> bool:
  """Returns True when `scene_id` is a safe single-segment scene identifier."""
  return bool(
      scene_id and _VALID_SCENE_ID_RE.match(scene_id) and ".." not in scene_id
  )


def _resolve_contained_path(
    base_dir: pathlib.Path,
    candidate: pathlib.Path,
) -> pathlib.Path | None:
  """Resolves `candidate` and returns it iff strictly contained in `base_dir`."""
  try:
    resolved_base = base_dir.resolve()
    resolved_candidate = candidate.resolve()
  except (OSError, ValueError, RuntimeError):
    return None
  if (
      resolved_candidate == resolved_base
      or not resolved_candidate.is_relative_to(resolved_base)
  ):
    return None
  return resolved_candidate


_RUNFILES_INLINE_HTML_REL_PATH = pathlib.Path(
    "learning/gemini/infotasks/physical_engineering/cad_viewer/"
    "viewer_inline.html"
)


def _make_aux_pane_app_meta(*, title: str | None = None) -> dict[str, Any]:
  """Returns SEP-1865 `_meta.ui` + Antigravity shared `aux_pane` metadata.

  Shared by `gemcad_viewer_open`, `gemcad_viewer_control`,
  `gemcad_viewer_panel`, and `gemcad_viewer_file` so opening a model pops out
  into the Side Panel (`aux_pane`) by default and follow-up edits/controls
  update the active `GemCAD Viewport` tab in place without remounting WebGL.
  External SEP-1865 hosts that do not implement `com.google.antigravity/ui`
  ignore the extension key and continue rendering `_meta.ui.resourceUri`.

  Args:
    title: Optional tab/menu title for the shared `aux_pane` entrypoint. Set on
      the zero-required-argument launcher tool (`gemcad_viewer_panel`) so host
      menus display a single stable title and launch with `{}`.

  Returns:
    Fresh `_meta` mapping placing `tabKey: 'resourceUri'` on the
    `com.google.antigravity/ui` `aux_pane` entrypoint rather than `_meta.ui`.
  """
  entrypoint: dict[str, Any] = {
      "type": "aux_pane",
      "tabKey": "resourceUri",
  }
  if title:
    entrypoint["title"] = title
  return {
      "ui": {
          "resourceUri": INLINE_VIEWER_RESOURCE_URI,
      },
      "com.google.antigravity/ui": {
          "entrypoints": [entrypoint],
      },
  }


def _make_file_viewer_app_meta(
    *,
    extensions: Sequence[str],
    title: str,
) -> dict[str, Any]:
  """Returns SEP-1865 `_meta.ui` + Antigravity native `type: 'file'` metadata."""
  return {
      "ui": {
          "resourceUri": INLINE_VIEWER_RESOURCE_URI,
      },
      "com.google.antigravity/ui": {
          "entrypoints": [{
              "type": "file",
              "title": title,
              "extensions": list(extensions),
          }],
      },
  }


def _make_app_only_meta() -> dict[str, Any]:
  """Returns fresh SEP-1865 app-only visibility metadata."""
  return {"ui": {"visibility": ["app"]}}


VIEWER_MODEL_TOOL_SCHEMAS: tuple[Mapping[str, Any], ...] = (
    {
        "name": "gemcad_viewer_open",
        "description": (
            "Opens or updates a CAD part, assembly, PCB, schematic, 2D drawing,"
            " or simulation result (or demo) in the unified CAD Viewport MCP"
            " App in the Side Panel (shared across follow-up edits without"
            " remounting WebGL). Pass compare_with=<baseline.step> when"
            " comparing two STEP revisions for a 3-way B-Rep visual diff"
            " overlay."
        ),
        "_meta": _make_aux_pane_app_meta(),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path_or_demo": {
                    "type": "string",
                    "description": (
                        "Local file (.step, .stl, .glb, .obj, .3mf,"
                        " .kicad_pcb, .kicad_sch, .dxf, .frd, .vtu, .raw,"
                        " .s2p, .sldprt, .prt, .brd, .3dm, .ifc) or demo ID"
                        " ('robotic_actuator_assembly',"
                        " 'l_bracket_calculix_fea', 'pinfin_coldplate_cfd',"
                        " 'buck_converter_ecad_spice',"
                        " 'precision_dxf_floorplan')."
                    ),
                },
                "tab": {
                    "type": "string",
                    "description": (
                        "Initial tab: '3d', 'pcb_2d', 'schematic',"
                        " 'drawing_2d', 'sim', or 'waveforms'."
                    ),
                },
                "tool_hint": {
                    "type": "string",
                    "description": (
                        "Source tool override (solidworks, nx, creo, onshape,"
                        " allegro, kicad)."
                    ),
                },
                "force_rebuild": {
                    "type": "boolean",
                    "description": (
                        "Leave force_rebuild=False; cache auto-invalidates on"
                        " mtime/size."
                    ),
                },
                "preserve_step_colors": {
                    "type": "boolean",
                    "description": (
                        "Preserve native STEP/XCAF colors (default True)."
                    ),
                    "default": True,
                },
                "compare_with": {
                    "type": "string",
                    "description": (
                        "Optional baseline .step/.stp for 3-way B-Rep diff"
                        " overlay."
                    ),
                },
            },
            "required": [],
        },
    },
    {
        "name": "gemcad_viewer_control",
        "description": (
            "Sends one or more batched viewport commands (camera preset,"
            " visual style, cross-section plane, explode %, joint angle,"
            " simulation step/field, isolate/hide parts, PCB layer/net"
            " highlight, capture) in-place to the mounted CAD Viewport MCP App"
            " without remounting WebGL."
        ),
        "_meta": _make_aux_pane_app_meta(),
        "inputSchema": {
            "type": "object",
            "properties": {
                "calls": {
                    "type": "array",
                    "description": (
                        "Ordered list of `{method, options}` viewport commands."
                    ),
                    "items": {"type": "object"},
                },
            },
            "required": ["calls"],
        },
    },
    {
        "name": "gemcad_viewer_inspect",
        "description": (
            "Returns a compact scene summary, B-Rep metrology/clearance"
            " readout, assembly mate diagnostics, simulation field probe, and"
            " user-picked 3D points (`picked_points`, `last_picked_point`) from"
            " the active conversation's CAD Viewport."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": (
                        "Inspection query: 'summary', 'mates', 'section',"
                        " 'measure', 'sim_stats', 'ecad_summary', or"
                        " 'picked_points'."
                    ),
                },
                "options": {
                    "type": "object",
                    "description": "Optional query parameters.",
                },
                "include_picked_points": {
                    "type": "boolean",
                    "description": (
                        "When True (default), includes normalized user-picked"
                        " 3D points (`picked_points` and `last_picked_point`)"
                        " from the active viewport session."
                    ),
                    "default": True,
                },
            },
        },
    },
    {
        "name": "gemcad_viewer_capture",
        "description": (
            "Returns the latest live WebGL/2D/waveform PNG snapshot stored by"
            " the GemCAD MCP App, or falls back to a headless offline render"
            " with explicit `capture_source` tagging."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "style": {
                    "type": "string",
                    "description": "Optional visual style override.",
                },
                "preset": {
                    "type": "string",
                    "description": "Optional camera preset ('iso','top',etc.).",
                },
                "tab": {
                    "type": "string",
                    "description": "Optional tab filter for stored capture.",
                },
                "annotate": {
                    "type": "boolean",
                    "description": "Include callout annotations when True.",
                },
                "max_age_s": {
                    "type": "number",
                    "description": (
                        "Maximum freshness age (seconds) for reusing a live"
                        " capture before falling back to offline render."
                    ),
                },
            },
        },
    },
    {
        "name": "gemcad_viewer_status",
        "description": (
            "Reports unified MCP App viewer health, bundled"
            " `viewer_inline.html` availability and byte size, active"
            " conversation sessions, cache directory metrics, and supported"
            " formats."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {
                    "type": "string",
                    "description": (
                        "Optional conversation ID to filter active sessions."
                    ),
                },
            },
        },
    },
    {
        "name": "gemcad_viewer_panel",
        "description": (
            "Focuses or opens the unified CAD Viewport MCP App panel and"
            " returns the conversation's active session list and scene"
            " manifest."
        ),
        "_meta": _make_aux_pane_app_meta(title="CAD Viewport"),
        "inputSchema": {
            "type": "object",
            "properties": {
                "scene_id": {
                    "type": "string",
                    "description": (
                        "Optional open scene ID to activate in the panel."
                    ),
                },
                "tab": {
                    "type": "string",
                    "description": "Optional view tab to focus.",
                },
            },
        },
    },
    {
        "name": "gemcad_viewer_file",
        "description": (
            "Lightweight file-viewer entrypoint for local CAD, 3D mesh, 2D DXF,"
            " KiCad PCB/schematic, FEA/CFD, and SPICE/Touchstone files, "
            "rendering directly in the unified GemCAD MCP App with chunked"
            " streaming for large files (> 10 MiB)."
        ),
        "_meta": _make_aux_pane_app_meta(),
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": (
                        "Path to a supported local CAD/ECAD/FEA/SPICE file"
                        " (large files > 10 MiB stream from disk in chunks)."
                    ),
                },
                "force_rebuild": {
                    "type": "boolean",
                    "description": (
                        "When True, rebuilds the cached `.gcv` bundle from"
                        " source."
                    ),
                },
            },
            "required": ["file_path"],
        },
    },
)

VIEWER_APP_ONLY_SCHEMAS: tuple[Mapping[str, Any], ...] = (
    {
        "name": "gemcad_viewer_inline_scene",
        "description": (
            "App-only MCP App helper returning the `.gcv` scene manifest,"
            " companion 2D/ECAD/schematic/drawing/sim/waveform bundles, or an"
            " individual allowlisted bundle JSON file for the viewer."
        ),
        "_meta": _make_app_only_meta(),
        "inputSchema": {
            "type": "object",
            "properties": {
                "scene_id": {
                    "type": "string",
                    "description": "Content-addressed scene ID to fetch.",
                },
                "conversation_id": {
                    "type": "string",
                    "description": "Optional conversation ID for active picks.",
                },
                "bundle_file": {
                    "type": "string",
                    "description": (
                        "Optional allowlisted .gcv bundle JSON filename"
                        " (e.g. ecad.json, schematic.json, drawing_2d.json,"
                        " sim_bundle.json, spice_bundle.json,"
                        " brep_topology.json, compare_manifest.json) to fetch"
                        " individually."
                    ),
                },
            },
        },
    },
    {
        "name": "gemcad_viewer_fetch_chunk",
        "description": (
            "App-only MCP App helper returning one or more binary `.glb` mesh"
            " chunks (or a byte-range slice of a large chunk), optionally"
            " gzip-compressed, as base64 from the local GemCAD Viewport cache."
        ),
        "_meta": _make_app_only_meta(),
        "inputSchema": {
            "type": "object",
            "properties": {
                "chunk_hash": {
                    "type": "string",
                    "description": "Hex SHA-256 chunk hash from the manifest.",
                },
                "chunk_hashes": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional batch of small chunk hashes to pack into a"
                        " single response (up to 6 MiB wire payload)."
                    ),
                },
                "offset_bytes": {
                    "type": "integer",
                    "description": (
                        "Optional 0-based byte offset for multi-slice streaming"
                        " of large `.glb` chunks."
                    ),
                },
                "length_bytes": {
                    "type": "integer",
                    "description": (
                        "Optional maximum slice size in bytes (clamped to"
                        " 6 MiB per call)."
                    ),
                },
                "encoding": {
                    "type": "string",
                    "enum": ["identity", "gzip"],
                    "description": (
                        "Optional wire transfer encoding (`identity` default,"
                        " or `gzip` for cached compressed GLB transfer)."
                    ),
                },
            },
        },
    },
    {
        "name": "gemcad_viewer_record_pick",
        "description": (
            "App-only MCP App helper persisting a 3D mesh click coordinate"
            " from the viewer into the conversation's pick store."
        ),
        "_meta": _make_app_only_meta(),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string"},
                "point_mm": {
                    "type": "array",
                    "items": {"type": "number"},
                },
                "normal": {
                    "type": "array",
                    "items": {"type": "number"},
                },
                "body_id": {"type": "string"},
                "part_name": {"type": "string"},
                "label": {"type": "string"},
                "id": {"type": "string"},
                "clear": {"type": "boolean"},
            },
        },
    },
    {
        "name": "gemcad_viewer_list_sessions",
        "description": (
            "App-only MCP App helper returning open document sessions for the"
            " client-side multi-document tab bar."
        ),
        "_meta": _make_app_only_meta(),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string"},
                "activate_scene_id": {"type": "string"},
                "close_scene_id": {"type": "string"},
            },
        },
    },
    {
        "name": "gemcad_viewer_store_capture",
        "description": (
            "App-only MCP App helper storing a live WebGL, 2D, or waveform PNG"
            " snapshot (base64, <= 8 MiB) atomically into the viewer cache and"
            " optionally exporting a copy to ~/Downloads."
        ),
        "_meta": _make_app_only_meta(),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string"},
                "scene_id": {"type": "string"},
                "png_base64": {"type": "string"},
                "tab": {"type": "string"},
                "width": {"type": "integer"},
                "height": {"type": "integer"},
                "filename": {"type": "string"},
                "save_to_downloads": {"type": "boolean"},
            },
            "required": ["scene_id", "png_base64"],
        },
    },
    {
        "name": "gemcad_viewer_open_native",
        "description": (
            "App-only MCP App helper resolving a scene's native source file or"
            " deep link and launching the user's OS default app when available"
            " or returning safe handoff metadata."
        ),
        "_meta": _make_app_only_meta(),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string"},
                "scene_id": {"type": "string"},
                "tool": {"type": "string"},
                "target_path": {"type": "string"},
                "url": {"type": "string"},
                "launch": {"type": "boolean"},
            },
        },
    },
    {
        "name": "gemcad_viewer_load_file_blob",
        "description": (
            "App-only MCP App helper extracting a workspace file blob (<= 10"
            " MiB, base64-encoded from host `resources/read`) into a cached"
            " `.gcv` viewer scene."
        ),
        "_meta": _make_app_only_meta(),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "content_b64": {"type": "string"},
                "conversation_id": {"type": "string"},
            },
            "required": ["name", "content_b64"],
        },
    },
)

VIEWER_FILE_ENTRYPOINT_SCHEMAS: tuple[Mapping[str, Any], ...] = (
    {
        "name": "gemcad_viewer_open_file",
        "description": (
            "Host file-viewer entrypoint for workspace CAD, 3D mesh, 2D DXF,"
            " KiCad PCB/schematic, FEA/CFD, and SPICE/Touchstone files up to"
            " 10 MiB, streamed from the host via `resources/read` into the CAD"
            " Viewport MCP App."
        ),
        "_meta": _make_file_viewer_app_meta(
            extensions=WORKSPACE_FILE_VIEWER_EXTENSIONS,
            title="CAD Viewer",
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "file": {
                    "type": "object",
                    "description": (
                        "Host-provided workspace file descriptor with `name`"
                        " and `resourceUri` (`antigravity-file://...`)."
                    ),
                    "properties": {
                        "name": {"type": "string"},
                        "resourceUri": {"type": "string"},
                        "mimeType": {"type": "string"},
                        "sizeBytes": {"type": "integer"},
                    },
                    "required": ["resourceUri"],
                },
            },
            "required": ["file"],
        },
    },
)

VIEWER_TOOL_SCHEMAS: tuple[Mapping[str, Any], ...] = (
    VIEWER_MODEL_TOOL_SCHEMAS
    + VIEWER_FILE_ENTRYPOINT_SCHEMAS
    + VIEWER_APP_ONLY_SCHEMAS
)


def _atomic_write_bytes(target: pathlib.Path, data: bytes) -> None:
  """Atomically writes `data` to `target` using a unique temp file + replace."""
  target.parent.mkdir(parents=True, exist_ok=True)
  tmp_path = target.with_name(
      f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"
  )
  try:
    tmp_path.write_bytes(data)
    os.replace(tmp_path, target)
  except Exception:
    try:
      if tmp_path.exists():
        tmp_path.unlink()
    except OSError:
      pass
    raise


def _atomic_write_json(
    target: pathlib.Path, payload: Mapping[str, Any]
) -> None:
  """Atomically serializes `payload` as UTF-8 JSON to `target`."""
  encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
  _atomic_write_bytes(target, encoded)


def resolve_viewer_cache_dir(explicit_dir: str = "") -> pathlib.Path:
  """Resolves the non-CitC, non-plugin-root viewer cache directory.

  Precedence:
    1. `explicit_dir` argument
    2. `GEMCAD_VIEWER_CACHE_DIR` environment variable
    3. `${GEMCAD_DATA_DIR}/viewer_cache` environment variable
    4. `~/.cache/gemcad_viewer`

  Args:
    explicit_dir: Optional override directory path.

  Returns:
    Resolved filesystem path outside CitC workspaces and plugin roots.

  Raises:
    ValueError: If the resolved path is inside `/nonexistent/workspace/` or
      `${GEMCAD_PLUGIN_ROOT}`.
  """
  plugin_root_raw = os.environ.get("GEMCAD_PLUGIN_ROOT", "").strip()
  plugin_root = (
      pathlib.Path(plugin_root_raw).expanduser().resolve()
      if plugin_root_raw
      else None
  )
  raw = (
      explicit_dir.strip()
      or os.environ.get("GEMCAD_VIEWER_CACHE_DIR", "").strip()
  )
  if raw:
    resolved = pathlib.Path(raw).expanduser().resolve()
  else:
    resolved = None
    for env_key in (
        "GEMCAD_DATA_DIR",
        "ANTIGRAVITY_PLUGIN_DATA",
        "PLUGIN_DATA",
    ):
      data_dir = os.environ.get(env_key, "").strip()
      if not data_dir:
        continue
      candidate = pathlib.Path(data_dir).expanduser().resolve()
      if str(candidate).startswith("/nonexistent/workspace/"):
        continue
      if plugin_root is not None and (
          candidate == plugin_root or candidate.is_relative_to(plugin_root)
      ):
        continue
      resolved = candidate / "viewer_cache"
      break
    if resolved is None:
      resolved = DEFAULT_CACHE_DIR.expanduser().resolve()
  if str(resolved).startswith("/nonexistent/workspace/"):
    raise ValueError(
        "GemCAD Viewport cache directory must not reside inside a CitC"
        f" workspace: {resolved}"
    )
  if plugin_root is not None:
    if resolved == plugin_root or resolved.is_relative_to(plugin_root):
      raise ValueError(
          "GemCAD Viewport cache directory must not reside inside"
          f" GEMCAD_PLUGIN_ROOT ({plugin_root}): {resolved}"
      )
  return resolved


def resolve_inline_viewer_html_path(
    explicit_path: str = "",
) -> pathlib.Path | None:
  """Resolves the bundled single-file `viewer_inline.html` MCP App asset.

  Precedence:
    1. `explicit_path` argument
    2. `GEMCAD_VIEWER_INLINE_HTML` env var (or `GEMCAD_VIEWER_INLINE_HTML_PATH`)
    3. `${GEMCAD_PLUGIN_ROOT}/assets/viewer_inline.html`
    4. Sibling `assets/viewer_inline.html` (same dir or parent plugin root)
    5. Blaze runfiles
    `learning/gemini/infotasks/physical_engineering/cad_viewer/viewer_inline.html`

  Args:
    explicit_path: Optional override path for tests or local iteration.

  Returns:
    Path to an existing `viewer_inline.html` file, or `None` if not present.
  """
  env_path = (
      explicit_path.strip()
      or os.environ.get("GEMCAD_VIEWER_INLINE_HTML", "").strip()
      or os.environ.get("GEMCAD_VIEWER_INLINE_HTML_PATH", "").strip()
  )
  if env_path:
    override = pathlib.Path(env_path).expanduser()
    try:
      return override if override.is_file() else None
    except OSError:
      return None

  candidates: list[pathlib.Path] = []
  plugin_root = os.environ.get("GEMCAD_PLUGIN_ROOT", "").strip()
  if plugin_root:
    candidates.append(
        pathlib.Path(plugin_root).expanduser() / "assets" / "viewer_inline.html"
    )

  here = pathlib.Path(__file__).resolve().parent
  candidates.append(here / "assets" / "viewer_inline.html")
  candidates.append(here.parent / "assets" / "viewer_inline.html")

  for env_key in ("RUNFILES_DIR", "TEST_SRCDIR"):
    root_val = os.environ.get(env_key, "").strip()
    if not root_val:
      continue
    rf_root = pathlib.Path(root_val)
    candidates.append(rf_root / "google3" / _RUNFILES_INLINE_HTML_REL_PATH)
    candidates.append(rf_root / _RUNFILES_INLINE_HTML_REL_PATH)

  for parent in here.parents:
    cand_direct = parent / _RUNFILES_INLINE_HTML_REL_PATH
    if cand_direct.is_file():
      candidates.append(cand_direct)
      break
    cand_gen = parent / "blaze-genfiles" / _RUNFILES_INLINE_HTML_REL_PATH
    if cand_gen.is_file():
      candidates.append(cand_gen)
      break
    cand_bin = parent / "blaze-bin" / _RUNFILES_INLINE_HTML_REL_PATH
    if cand_bin.is_file():
      candidates.append(cand_bin)
      break

  if corp_overlay is not None:
    inv_mod = corp_overlay.load_corp_module("corp_inventory")
    extra_fallbacks = (
        getattr(inv_mod, "INTERNAL_VIEWER_INLINE_HTML_FALLBACKS", ())
        if inv_mod is not None
        else ()
    )
    for raw_fallback in extra_fallbacks:
      if raw_fallback:
        candidates.append(pathlib.Path(str(raw_fallback)))

  for cand in candidates:
    try:
      if cand.is_file():
        return cand
    except OSError:
      continue
  return None


def read_inline_viewer_html(explicit_html_path: str = "") -> str:
  """Reads and validates the bundled `viewer_inline.html` UTF-8 contents.

  Args:
    explicit_html_path: Optional override path for tests.

  Returns:
    UTF-8 HTML text of `viewer_inline.html`.

  Raises:
    FileNotFoundError: If `viewer_inline.html` cannot be located.
    ValueError: If `viewer_inline.html` exceeds the 10 MiB resource cap.
  """
  html_path = resolve_inline_viewer_html_path(explicit_html_path)
  if html_path is None:
    raise FileNotFoundError(
        "GemCAD unified viewer bundle (`viewer_inline.html`) not found. Set"
        " GEMCAD_VIEWER_INLINE_HTML or bundle `assets/viewer_inline.html` in"
        " the GemCAD plugin."
    )
  raw_bytes = html_path.read_bytes()
  if len(raw_bytes) > _MAX_INLINE_HTML_BYTES:
    raise ValueError(
        f"viewer_inline.html ({len(raw_bytes)} bytes) exceeds 10 MiB limit."
    )
  return raw_bytes.decode("utf-8")


def _sanitize_capture_filename(
    raw_filename: str, *, scene_id: str, tab: str
) -> str:
  """Returns a safe single-segment `.png` filename for exported captures."""
  base = pathlib.PurePosixPath(raw_filename.replace("\\", "/")).name.strip()
  stem = base[:-4] if base.lower().endswith(".png") else base
  cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_")
  if not cleaned:
    safe_scene = re.sub(r"[^A-Za-z0-9_-]+", "_", scene_id).strip("_") or "scene"
    safe_tab = re.sub(r"[^A-Za-z0-9_-]+", "_", tab).strip("_") or "3d"
    cleaned = f"{safe_scene}_{safe_tab}_snapshot"
  return f"{cleaned[:120]}.png"


def _save_png_to_downloads(
    png_bytes: bytes,
    *,
    raw_filename: str,
    scene_id: str,
    tab: str,
    downloads_dir: pathlib.Path | None = None,
) -> str:
  """Writes `png_bytes` atomically into an existing Downloads directory.

  Args:
    png_bytes: Validated PNG image payload.
    raw_filename: Suggested filename from the viewer UI.
    scene_id: Active scene identifier used as filename fallback.
    tab: Active viewer tab used as filename fallback.
    downloads_dir: Optional override directory for tests.

  Returns:
    String path of the written PNG file, or `""` when no writable Downloads
    directory exists or containment checks reject the target path.
  """
  try:
    target_dir = (
        downloads_dir
        if downloads_dir is not None
        else (pathlib.Path.home() / "Downloads")
    )
    if not target_dir.exists() or not target_dir.is_dir():
      return ""
    resolved_dir = target_dir.resolve(strict=True)
  except (OSError, ValueError, RuntimeError):
    return ""
  if not resolved_dir.is_dir():
    return ""

  safe_name = _sanitize_capture_filename(
      raw_filename, scene_id=scene_id, tab=tab
  )
  stem = safe_name[:-4]
  for idx in range(1000):
    candidate_name = f"{stem}.png" if idx == 0 else f"{stem}_{idx}.png"
    candidate = resolved_dir / candidate_name
    try:
      if candidate.is_symlink() or candidate.exists():
        continue
    except (OSError, ValueError):
      return ""
    contained = _resolve_contained_path(resolved_dir, candidate)
    if contained is None:
      return ""
    try:
      _atomic_write_bytes(contained, png_bytes)
      return str(contained)
    except (OSError, ValueError):
      return ""
  return ""


def _make_inline_viewer_resource_meta() -> dict[str, Any]:
  """Returns fresh SEP-1865 `_meta.ui` resource metadata with explicit CSP."""
  return {
      "ui": {
          "prefersBorder": True,
          "permissions": {
              "clipboardWrite": {},
          },
          "csp": {
              "connectDomains": [],
              "resourceDomains": [],
              "frameDomains": [],
              "baseUriDomains": [],
          },
      }
  }


def list_mcp_app_resources() -> list[dict[str, Any]]:
  """Returns MCP `resources/list` entries exposed for GemCAD MCP Apps."""
  return [{
      "uri": INLINE_VIEWER_RESOURCE_URI,
      "name": "CAD Viewport",
      "description": (
          "Unified interactive 3D/2D/FEA/ECAD/SPICE CAD viewer MCP App"
          " rendered directly from bundled `assets/viewer_inline.html`."
      ),
      "mimeType": INLINE_VIEWER_MIME_TYPE,
      "_meta": _make_inline_viewer_resource_meta(),
  }]


def read_mcp_app_resource(
    uri: str, *, explicit_html_path: str = ""
) -> dict[str, Any] | None:
  """Reads an MCP App `ui://` resource for `resources/read`.

  Args:
    uri: Requested resource URI (e.g. `ui://gemcad/viewer_inline.html`).
    explicit_html_path: Optional override path for tests.

  Returns:
    MCP `ReadResourceResult` dictionary (`{"contents": [...]}`), or `None` when
    `uri` is not a recognized GemCAD UI resource.

  Raises:
    FileNotFoundError: If `viewer_inline.html` cannot be located on disk.
    ValueError: If `viewer_inline.html` exceeds the 10 MiB resource cap.
  """
  if uri.strip() != INLINE_VIEWER_RESOURCE_URI:
    return None
  html_text = read_inline_viewer_html(explicit_html_path)
  return {
      "contents": [{
          "uri": INLINE_VIEWER_RESOURCE_URI,
          "mimeType": INLINE_VIEWER_MIME_TYPE,
          "text": html_text,
          "_meta": _make_inline_viewer_resource_meta(),
      }]
  }


def _coerce_vec3(raw: Any) -> list[float] | None:
  """Coerces a 3-element numeric sequence to `[x, y, z]`, or None if invalid."""
  return _get_cad_viewer_module("session_core").coerce_vec3(raw)


def normalize_picked_point(raw: Any) -> dict[str, Any] | None:
  """Normalizes a single picked-point record, or returns None.

  Args:
    raw: Raw mapping containing picked 3D coordinates and metadata.

  Returns:
    Normalized dictionary `{id, point_mm, normal, body_id, part_name, label}`,
    or None if `raw` is not a mapping with a valid 3D `point_mm` coordinate.
  """
  if not isinstance(raw, Mapping):
    return None
  point_mm = (
      _coerce_vec3(raw.get("point_mm"))
      or _coerce_vec3(raw.get("point"))
      or _coerce_vec3(raw.get("position_mm"))
      or _coerce_vec3((raw.get("x"), raw.get("y"), raw.get("z")))
  )
  if point_mm is None:
    return None
  normal = (
      _coerce_vec3(raw.get("normal"))
      or _coerce_vec3(raw.get("normal_mm"))
      or _coerce_vec3((raw.get("nx"), raw.get("ny"), raw.get("nz")))
  )
  return {
      "id": str(raw.get("id") or raw.get("pick_id") or "").strip(),
      "point_mm": point_mm,
      "normal": normal,
      "body_id": str(raw.get("body_id") or raw.get("node_id") or "").strip(),
      "part_name": (
          str(
              raw.get("part_name")
              or raw.get("node_name")
              or raw.get("name")
              or ""
          ).strip()
      ),
      "label": str(raw.get("label") or "").strip(),
  }


def normalize_picked_points(raw_points: Any) -> list[dict[str, Any]]:
  """Normalizes a sequence of picked-point records."""
  if isinstance(raw_points, (str, bytes)) or not isinstance(
      raw_points, Sequence
  ):
    return []
  normalized: list[dict[str, Any]] = []
  for item in raw_points:
    entry = normalize_picked_point(item)
    if entry is not None:
      normalized.append(entry)
  return normalized


def _summarize_waveform_sim_stats(
    scene_id: str,
    waveform_path: pathlib.Path,
    manifest: Mapping[str, Any],
) -> dict[str, Any]:
  """Summarizes a `waveforms.json` or `spice_bundle.json` file for `sim_stats`."""
  return _get_cad_viewer_module("session_core").summarize_waveform_sim_stats(
      scene_id, waveform_path, manifest
  )


def _parse_png_dimensions(png_bytes: bytes) -> tuple[int, int]:
  """Extracts `(width, height)` from a PNG IHDR chunk, or `(0, 0)`."""
  if len(png_bytes) < 24 or not png_bytes.startswith(_PNG_SIGNATURE):
    return (0, 0)
  width, height = struct.unpack(">II", png_bytes[16:24])
  return (int(width), int(height))


def _encode_rgb_png(width: int, height: int, rgb: bytearray) -> bytes:
  """Encodes an RGB24 bytearray into a valid PNG byte buffer using stdlib."""

  def _chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return (
        struct.pack(">I", len(data))
        + chunk_type
        + data
        + struct.pack(">I", crc)
    )

  stride = width * 3
  rows = bytearray()
  for y_idx in range(height):
    rows.append(0)  # Filter type 0 (None)
    start = y_idx * stride
    rows.extend(rgb[start : start + stride])
  ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
  return (
      _PNG_SIGNATURE
      + _chunk(b"IHDR", ihdr)
      + _chunk(b"IDAT", zlib.compress(bytes(rows), level=6))
      + _chunk(b"IEND", b"")
  )


def _draw_line_rgb(
    rgb: bytearray,
    width: int,
    height: int,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    color: tuple[int, int, int],
) -> None:
  """Draws a Bresenham line segment onto an RGB24 pixel buffer."""
  dx = abs(x1 - x0)
  dy = -abs(y1 - y0)
  sx = 1 if x0 < x1 else -1
  sy = 1 if y0 < y1 else -1
  err = dx + dy
  r_val, g_val, b_val = color
  while True:
    if 0 <= x0 < width and 0 <= y0 < height:
      idx = (y0 * width + x0) * 3
      rgb[idx] = r_val
      rgb[idx + 1] = g_val
      rgb[idx + 2] = b_val
    if x0 == x1 and y0 == y1:
      break
    e2 = 2 * err
    if e2 >= dy:
      err += dy
      x0 += sx
    if e2 <= dx:
      err += dx
      y0 += sy


_MAX_OFFLINE_RENDER_NODES = 2000


def _sample_render_nodes(
    raw_nodes: Any, max_nodes: int = _MAX_OFFLINE_RENDER_NODES
) -> list[Mapping[str, Any]]:
  """Returns at most `max_nodes` mapping nodes using uniform stride sampling."""
  if not isinstance(raw_nodes, Sequence):
    return []
  valid = [node for node in raw_nodes if isinstance(node, Mapping)]
  cap = max(1, int(max_nodes))
  if len(valid) <= cap:
    return valid
  return [valid[(i * len(valid)) // cap] for i in range(cap)]


def _render_offline_wireframe_png(
    manifest: Mapping[str, Any],
    *,
    width: int = 320,
    height: int = 240,
    preset: str = "iso",
    max_nodes: int = _MAX_OFFLINE_RENDER_NODES,
) -> bytes:
  """Renders a deterministic pure-stdlib isometric wireframe PNG of scene nodes."""
  rgb = bytearray([17, 20, 27] * (width * height))
  nodes = _sample_render_nodes(manifest.get("nodes"), max_nodes=max_nodes)
  boxes: list[
      tuple[
          tuple[float, float, float],
          tuple[float, float, float],
          tuple[int, int, int],
      ]
  ] = []
  for node in nodes:
    bmin = _coerce_vec3(node.get("bbox_min_mm"))
    bmax = _coerce_vec3(node.get("bbox_max_mm"))
    if bmin is None or bmax is None:
      continue
    raw_col = node.get("color_rgba")
    if isinstance(raw_col, Sequence) and len(raw_col) >= 3:
      col = (
          max(40, min(255, int(float(raw_col[0]) * 255))),
          max(40, min(255, int(float(raw_col[1]) * 255))),
          max(40, min(255, int(float(raw_col[2]) * 255))),
      )
    else:
      col = (96, 165, 250)
    boxes.append((
        (bmin[0], bmin[1], bmin[2]),
        (bmax[0], bmax[1], bmax[2]),
        col,
    ))

  if not boxes:
    boxes.append(((-25.0, -25.0, -25.0), (25.0, 25.0, 25.0), (96, 165, 250)))

  def _project(pt: tuple[float, float, float]) -> tuple[float, float]:
    px, py, pz = pt
    p_low = preset.strip().lower()
    if p_low == "top":
      return (px, py)
    if p_low == "front":
      return (px, pz)
    if p_low == "right":
      return (py, pz)
    # Default isometric projection
    return (0.866 * (px - py), 0.5 * (px + py) + pz)

  projected_all: list[tuple[float, float]] = []
  for bmin, bmax, _ in boxes:
    for cx in (bmin[0], bmax[0]):
      for cy in (bmin[1], bmax[1]):
        for cz in (bmin[2], bmax[2]):
          projected_all.append(_project((cx, cy, cz)))

  min_u = min(p[0] for p in projected_all)
  max_u = max(p[0] for p in projected_all)
  min_v = min(p[1] for p in projected_all)
  max_v = max(p[1] for p in projected_all)
  span_u = max(1e-3, max_u - min_u)
  span_v = max(1e-3, max_v - min_v)
  pad = 24.0
  scale = min((width - 2 * pad) / span_u, (height - 2 * pad) / span_v)
  mid_u = 0.5 * (min_u + max_u)
  mid_v = 0.5 * (min_v + max_v)

  def _to_px(pt: tuple[float, float, float]) -> tuple[int, int]:
    pu, pv = _project(pt)
    sx = int(round(width * 0.5 + (pu - mid_u) * scale))
    sy = int(round(height * 0.5 - (pv - mid_v) * scale))
    return (sx, sy)

  edges = (
      (0, 1),
      (1, 3),
      (3, 2),
      (2, 0),
      (4, 5),
      (5, 7),
      (7, 6),
      (6, 4),
      (0, 4),
      (1, 5),
      (2, 6),
      (3, 7),
  )
  for bmin, bmax, col in boxes:
    corners = (
        (bmin[0], bmin[1], bmin[2]),
        (bmax[0], bmin[1], bmin[2]),
        (bmin[0], bmax[1], bmin[2]),
        (bmax[0], bmax[1], bmin[2]),
        (bmin[0], bmin[1], bmax[2]),
        (bmax[0], bmin[1], bmax[2]),
        (bmin[0], bmax[1], bmax[2]),
        (bmax[0], bmax[1], bmax[2]),
    )
    pts_px = [_to_px(c) for c in corners]
    for e0, e1 in edges:
      _draw_line_rgb(
          rgb,
          width,
          height,
          pts_px[e0][0],
          pts_px[e0][1],
          pts_px[e1][0],
          pts_px[e1][1],
          col,
      )
  return _encode_rgb_png(width, height, rgb)


def _try_offline_matplotlib_png(
    manifest: Mapping[str, Any],
    *,
    width: int = 320,
    height: int = 240,
    max_nodes: int = _MAX_OFFLINE_RENDER_NODES,
) -> bytes | None:
  """Attempts a thread-safe offline render using optional OO `matplotlib`."""
  try:
    mpl_figure: Any = importlib.import_module("matplotlib.figure")
    mpl_agg: Any = importlib.import_module("matplotlib.backends.backend_agg")
  except Exception:  # pylint: disable=broad-exception-caught
    return None
  try:
    fig = mpl_figure.Figure(figsize=(width / 100.0, height / 100.0), dpi=100)
    mpl_agg.FigureCanvasAgg(fig)
    ax = fig.add_subplot(111)
    ax.set_facecolor("#11141b")
    fig.patch.set_facecolor("#11141b")
    for node in _sample_render_nodes(
        manifest.get("nodes"), max_nodes=max_nodes
    ):
      bmin = _coerce_vec3(node.get("bbox_min_mm"))
      bmax = _coerce_vec3(node.get("bbox_max_mm"))
      if bmin is None or bmax is None:
        continue
      xs = [bmin[0], bmax[0], bmax[0], bmin[0], bmin[0]]
      ys = [bmin[1], bmin[1], bmax[1], bmax[1], bmin[1]]
      ax.plot(xs, ys, color="#60a5fa", linewidth=1.2)
    ax.set_title(
        str(manifest.get("title") or "GemCAD Preview"),
        color="#e8eaed",
        fontsize=9,
    )
    ax.set_aspect("equal", adjustable="datalim")
    ax.tick_params(colors="#9aa0a6", labelsize=7)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=fig.get_facecolor())
    return buf.getvalue()
  except Exception:  # pylint: disable=broad-exception-caught
    return None


@dataclasses.dataclass
class _ConversationSession:
  """Isolated in-process viewer session state for a single conversation.

  Attributes:
    conversation_id: Conversation identifier.
    scene_id: Active `.gcv` scene identifier.
    active_tab: Active viewer tab (`3d`, `pcb_2d`, `schematic`, `drawing_2d`,
      `sim`, `waveforms`).
    manifest: Active scene manifest dictionary.
    updated_at: Unix timestamp of the latest update.
    open_scenes: Ordered list of open document session descriptors.
    picked_points_by_scene: Per-scene chronological list of picked 3D points.
    pick_seq: Monotonic pick ID counter.
    control_history: Recent batched control commands applied to this session.
    captures_by_scene: Latest live captured PNG metadata keyed by `scene_id`.
  """

  conversation_id: str
  scene_id: str = ""
  active_tab: str = "3d"
  manifest: dict[str, Any] = dataclasses.field(default_factory=dict)
  updated_at: float = dataclasses.field(default_factory=time.time)
  open_scenes: list[dict[str, Any]] = dataclasses.field(default_factory=list)
  picked_points_by_scene: dict[str, list[dict[str, Any]]] = dataclasses.field(
      default_factory=dict
  )
  pick_seq: int = 0
  control_history: list[dict[str, Any]] = dataclasses.field(
      default_factory=list
  )
  captures_by_scene: dict[str, dict[str, Any]] = dataclasses.field(
      default_factory=dict
  )


def _is_unc_or_device_path(raw_path: str) -> bool:
  """Returns True if `raw_path` uses a UNC share or Win32 device prefix."""
  if not raw_path:
    return False
  if (
      len(raw_path) >= 2
      and raw_path[0] in ("\\", "/")
      and raw_path[1] in ("\\", "/")
  ):
    return True
  drive, _ = ntpath.splitdrive(raw_path)
  return drive.startswith(("\\\\", "//"))


def _has_disallowed_path_colon(resolved_path: pathlib.Path) -> bool:
  """Returns True if `resolved_path` contains a non-drive colon (e.g. ADS)."""
  if ":" in resolved_path.name:
    return True
  if os.name == "nt" or platform.system().lower() == "windows":
    _, tail = ntpath.splitdrive(str(resolved_path))
    if ":" in tail:
      return True
  return False


def _native_launch_suffix(resolved_path: pathlib.Path) -> str:
  """Returns the lowercase type suffix; Creo `bracket.prt.3` maps to `.prt`."""
  versioned = _CREO_VERSIONED_NAME_RE.search(resolved_path.name)
  if versioned:
    return f".{versioned.group(1).lower()}"
  suffix = resolved_path.suffix.lower()
  # Python 3.14+ returns "." for trailing-dot names like `payload.exe.`; treat
  # that uniformly as no extension across Python 3.10-3.14.
  return "" if suffix == "." else suffix


def _is_native_launch_allowed(resolved_path: pathlib.Path) -> bool:
  """Returns True if `resolved_path` has a CAD, mesh, document or image type.

  Args:
    resolved_path: Path with symlinks already resolved, so a `model.step` link
      to an executable is judged by the executable's own name.
  """
  if _is_unc_or_device_path(str(resolved_path)):
    return False
  if _has_disallowed_path_colon(resolved_path):
    return False
  return _native_launch_suffix(resolved_path) in _NATIVE_LAUNCH_EXTENSIONS


_NON_SCRIPT_CAD_EXTENSIONS: frozenset[str] = frozenset((
    ".step",
    ".stp",
    ".stl",
    ".obj",
    ".glb",
    ".gltf",
    ".3mf",
    ".iges",
    ".igs",
    ".brep",
    ".dxf",
    ".dwg",
    ".frd",
    ".vtu",
    ".vtk",
    ".s1p",
    ".s2p",
    ".s4p",
    ".s8p",
    ".raw",
    ".ifc",
    ".rvt",
    ".nwd",
))
_GENERIC_LINUX_DESKTOP_HANDLERS: frozenset[str] = frozenset((
    "org.gnome.texteditor.desktop",
    "gedit.desktop",
    "org.gnome.gedit.desktop",
    "kate.desktop",
    "org.kde.kate.desktop",
    "kwrite.desktop",
    "mousepad.desktop",
    "leafpad.desktop",
    "pluma.desktop",
    "vim.desktop",
    "nvim.desktop",
    "gvim.desktop",
    "emacs.desktop",
    "nano.desktop",
    "code.desktop",
    "org.gnome.nautilus.desktop",
    "nautilus.desktop",
    "org.kde.dolphin.desktop",
    "thunar.desktop",
))
_GENERIC_LINUX_MIME_TYPES: frozenset[str] = frozenset((
    "text/plain",
    "application/octet-stream",
))


def _linux_has_dedicated_desktop_handler(resolved_path: pathlib.Path) -> bool:
  """Returns True when Linux `xdg-mime` maps `resolved_path` to a real app.

  On remote/virtual Linux desktops, `xdg-open` often exists alongside a dummy
  `DISPLAY` yet routes neutral CAD files (like `.step`) through `text/plain`
  into a text editor. Reject generic text/file-manager fallbacks so the
  viewport hides dead native-launch buttons.

  Args:
    resolved_path: Resolved local file path to query with `xdg-mime`.

  Returns:
    True if a dedicated non-generic desktop handler is registered.
  """
  xdg_mime = shutil.which("xdg-mime")
  if not xdg_mime:
    return False
  try:
    ft_proc = subprocess.run(
        [xdg_mime, "query", "filetype", str(resolved_path)],
        capture_output=True,
        text=True,
        timeout=2.0,
        check=False,
    )
    if ft_proc.returncode != 0:
      return False
    mime_type = ft_proc.stdout.strip().lower()
    if not mime_type:
      return False
    if (
        resolved_path.suffix.lower() in _NON_SCRIPT_CAD_EXTENSIONS
        and mime_type in _GENERIC_LINUX_MIME_TYPES
    ):
      return False
    def_proc = subprocess.run(
        [xdg_mime, "query", "default", mime_type],
        capture_output=True,
        text=True,
        timeout=2.0,
        check=False,
    )
    if def_proc.returncode != 0:
      return False
    desktop_id = def_proc.stdout.strip().lower()
    if not desktop_id or desktop_id in _GENERIC_LINUX_DESKTOP_HANDLERS:
      return False
    return True
  except (OSError, subprocess.SubprocessError):
    return False


def _can_launch_local_file_on_host(
    resolved_path: pathlib.Path | None = None,
) -> bool:
  """Returns True when the current OS session can launch a local desktop app."""
  if os.environ.get("GEMCAD_DISABLE_NATIVE_LAUNCH", "").strip() == "1":
    return False
  sys_name = platform.system().lower()
  if sys_name == "windows":
    return hasattr(os, "startfile")
  if sys_name == "darwin":
    return bool(shutil.which("open"))
  if sys_name == "linux":
    if (
        os.environ.get("SSH_CONNECTION", "").strip()
        or os.environ.get("SSH_CLIENT", "").strip()
    ):
      return False
    has_gui = bool(
        os.environ.get("DISPLAY", "").strip()
        or os.environ.get("WAYLAND_DISPLAY", "").strip()
    )
    if not (has_gui and bool(shutil.which("xdg-open"))):
      return False
    if resolved_path is not None:
      return _linux_has_dedicated_desktop_handler(resolved_path)
    return True
  return False


def _is_native_handoff_launchable_for_tool(
    tool: str, launch_strategy: str, resolved_path: pathlib.Path
) -> bool:
  """Returns True when `tool`/`launch_strategy` can realistically open `resolved_path`."""
  norm_tool = tool.strip().lower()
  norm_strategy = launch_strategy.strip().lower()
  sys_name = platform.system().lower()
  # Commercial Windows CAD bridges cannot be launched via Linux `xdg-open`
  # (only Autodesk Fusion ships a native macOS desktop app).
  if norm_strategy == "windows_bridge_attach":
    if sys_name == "windows":
      return True
    return sys_name == "darwin" and norm_tool == "fusion"
  # Neutral STEP/STL/OBJ/GLB exports fall back to `build123d` ("Open Source
  # Script"); never show a dead "Open Source Script" launcher for non-scripts.
  if norm_tool == "build123d" and resolved_path.suffix.lower() != ".py":
    return False
  return True


def _normalize_viewer_tool_hint(path_str: str, tool_hint: str) -> str:
  """Maps suite-level hints like `autodesk` onto concrete `cad_viewer` tool keys."""
  hint = tool_hint.strip().lower()
  if hint != "autodesk":
    return tool_hint
  suffix = pathlib.Path(path_str.strip().lower()).suffix
  if suffix in (".dxf", ".dwg"):
    return "autocad"
  if suffix in (".ipt", ".iam", ".idw"):
    return "inventor"
  if suffix in (".rvt", ".ifc", ".nwd"):
    return "revit"
  return "fusion"


def enrich_manifest_native_launchability(
    manifest: dict[str, Any], *, is_demo: bool = False
) -> dict[str, Any]:
  """Computes `native_handoff.can_launch` strictly for verified targets.

  Synthetic built-in demos, missing/remote local paths, non-script neutral
  interchange files lacking a dedicated CAD handler, Windows-only bridges on
  Linux, and headless Linux sessions receive `can_launch = False` so the
  viewport toolbar hides the Open-in-App button instead of presenting a dead
  control.

  Args:
    manifest: Scene manifest dict to enrich in place (with shallow copy of
      `native_handoff`).
    is_demo: True when the scene originates from a built-in demo fixture.

  Returns:
    The enriched `manifest` dict.
  """
  raw_handoff = manifest.get("native_handoff")
  if not isinstance(raw_handoff, Mapping):
    return manifest
  handoff = dict(raw_handoff)
  scene_id = str(manifest.get("scene_id") or "").strip()
  if is_demo or scene_id.startswith("demo_"):
    handoff["can_launch"] = False
    manifest["native_handoff"] = handoff
    return manifest

  url = str(handoff.get("url") or "").strip()
  if url:
    scheme = urllib.parse.urlparse(url).scheme.lower()
    handoff["can_launch"] = scheme in ("https", "http")
    manifest["native_handoff"] = handoff
    return manifest

  target_path = str(handoff.get("target_path") or "").strip()
  if not target_path:
    src = manifest.get("source")
    if isinstance(src, Mapping):
      target_path = str(src.get("native_path") or "").strip()
  tool = str(handoff.get("tool") or "").strip()
  launch_strategy = str(handoff.get("launch_strategy") or "").strip()
  can_launch = False
  if (
      target_path
      and "\x00" not in target_path
      and not _is_unc_or_device_path(target_path)
  ):
    try:
      expanded = pathlib.Path(target_path).expanduser()
      if not _is_unc_or_device_path(str(expanded)):
        resolved = expanded.resolve(strict=True)
        can_launch = (
            resolved.is_file()
            and _is_native_launch_allowed(resolved)
            and _is_native_handoff_launchable_for_tool(
                tool, launch_strategy, resolved
            )
            and _can_launch_local_file_on_host(resolved)
        )
    except (OSError, ValueError, RuntimeError):
      can_launch = False
  handoff["can_launch"] = can_launch
  manifest["native_handoff"] = handoff
  return manifest


class _ViewerEngine:
  """Thread-safe in-process GemCAD viewer engine backed by `.gcv` cache."""

  def __init__(self, cache_dir: pathlib.Path) -> None:
    """Initializes the engine on a resolved non-CitC cache directory."""
    self.store = _get_cad_viewer_module("gcv_schema").ContentAddressedStore(
        cache_dir
    )
    self.captures_dir = self.store.root_dir / "captures"
    self.captures_dir.mkdir(parents=True, exist_ok=True)
    self.sessions_dir = self.store.root_dir / "sessions"
    self.sessions_dir.mkdir(parents=True, exist_ok=True)
    self.started_at = time.time()
    self._lock = threading.Lock()
    self._sessions: dict[str, _ConversationSession] = {}
    self._inflight_loads: dict[str, tuple[threading.Event, dict[str, Any]]] = {}

  def _read_bundle_file(
      self, scene_id: str, filename: str
  ) -> pathlib.Path | None:
    """Resolves a bundle file iff `scene_id` is valid and stays in `bundles_dir`."""
    if not _is_valid_scene_id(scene_id):
      return None
    bundle_dir = _resolve_contained_path(
        self.store.bundles_dir, self.store.bundle_dir(scene_id)
    )
    if bundle_dir is None:
      return None
    cand = self.store.read_bundle_file(scene_id, filename)
    if cand is None:
      return None
    return _resolve_contained_path(bundle_dir, cand)

  def _session_file_path(self, cid: str) -> pathlib.Path:
    """Returns the persisted session JSON path for `cid`."""
    digest = hashlib.sha256(cid.encode("utf-8")).hexdigest()[:24]
    return self.sessions_dir / f"sess_{digest}.json"

  def _persist_session_snapshot(self, payload: Mapping[str, Any]) -> None:
    """Atomically writes a conversation's open-scene metadata to disk."""
    cid = str(payload.get("conversation_id") or "").strip()
    if not cid:
      return
    try:
      _atomic_write_json(self._session_file_path(cid), payload)
    except OSError:
      pass

  def _load_persisted_session(self, cid: str) -> _ConversationSession | None:
    """Hydrates a conversation session persisted before a worker reload."""
    target = self._session_file_path(cid)
    if not target.is_file():
      return None
    try:
      raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
      return None
    if not isinstance(raw, Mapping):
      return None

    def _coerce_timestamp(value: Any, fallback: float) -> float:
      if value is None or isinstance(value, bool):
        return fallback
      try:
        return float(value)
      except (TypeError, ValueError):
        return fallback

    raw_scenes = raw.get("open_scenes")
    open_scenes: list[dict[str, Any]] = []
    if isinstance(raw_scenes, list):
      for item in raw_scenes:
        if not isinstance(item, Mapping):
          continue
        sid = str(item.get("scene_id") or "")
        if not _is_valid_scene_id(sid):
          continue
        if self._read_bundle_file(sid, "manifest.json") is None:
          continue
        open_scenes.append({
            "scene_id": sid,
            "title": str(item.get("title") or sid),
            "active_tab": str(item.get("active_tab") or "3d"),
            "default_tab": str(item.get("default_tab") or "3d"),
            "tool": str(item.get("tool") or ""),
            "updated_at": _coerce_timestamp(item.get("updated_at"), 0.0),
        })
    active_sid = str(raw.get("scene_id") or "")
    if active_sid and (
        not _is_valid_scene_id(active_sid)
        or self._read_bundle_file(active_sid, "manifest.json") is None
    ):
      active_sid = ""
    if not active_sid and open_scenes:
      active_sid = str(open_scenes[-1]["scene_id"])
    manifest = self._load_manifest_for_scene(active_sid) if active_sid else {}
    active_tab = str(raw.get("active_tab") or "").strip() or str(
        manifest.get("default_tab") or "3d"
    )
    sess = _ConversationSession(
        conversation_id=cid,
        scene_id=active_sid,
        active_tab=active_tab,
        manifest=manifest,
        open_scenes=open_scenes,
        updated_at=_coerce_timestamp(raw.get("updated_at"), time.time()),
    )
    return sess

  def _session_persist_dict_locked(
      self, sess: _ConversationSession
  ) -> dict[str, Any]:
    """Builds a JSON-serializable snapshot of `sess` (caller holds `_lock`)."""
    return {
        "conversation_id": sess.conversation_id,
        "scene_id": sess.scene_id,
        "active_tab": sess.active_tab,
        "open_scenes": [dict(item) for item in sess.open_scenes],
        "updated_at": sess.updated_at,
    }

  def get_or_create_session(self, conversation_id: str) -> _ConversationSession:
    """Returns the isolated session for `conversation_id`."""
    cid = _get_cad_viewer_module("session_core").normalize_conversation_id(
        conversation_id
    )
    with self._lock:
      sess = self._sessions.get(cid)
      if sess is not None:
        return sess
    hydrated = self._load_persisted_session(cid)
    with self._lock:
      existing = self._sessions.get(cid)
      if existing is not None:
        return existing
      sess = hydrated or _ConversationSession(conversation_id=cid)
      self._sessions[cid] = sess
      return sess

  def _record_open_scene(
      self,
      sess: _ConversationSession,
      scene_id: str,
      manifest: Mapping[str, Any],
      active_tab: str,
  ) -> None:
    """Adds or updates an open-document tab entry on `sess`."""
    _get_cad_viewer_module("session_core").record_open_scene(
        sess.open_scenes,
        scene_id,
        manifest,
        active_tab,
        include_runtime_fields=True,
    )

  def _session_tabs_snapshot(
      self, sess: _ConversationSession
  ) -> list[dict[str, Any]]:
    """Builds a JSON-safe list of open document tabs with `active` flags."""
    return [
        {
            "scene_id": str(item.get("scene_id") or ""),
            "title": str(item.get("title") or item.get("scene_id") or ""),
            "active_tab": str(
                item.get("active_tab") or item.get("default_tab") or "3d"
            ),
            "default_tab": str(
                item.get("default_tab") or item.get("active_tab") or "3d"
            ),
            "tool": str(item.get("tool") or ""),
            "active": str(item.get("scene_id") or "") == sess.scene_id,
        }
        for item in sess.open_scenes
    ]

  def _load_manifest_for_scene(self, scene_id: str) -> dict[str, Any]:
    """Loads `manifest.json` for `scene_id` from the content store if present."""
    if not _is_valid_scene_id(scene_id):
      return {}
    return _get_cad_viewer_module("session_core").load_manifest_for_scene(
        scene_id,
        read_bundle_file=self._read_bundle_file,
        transform=enrich_manifest_native_launchability,
    )

  def _finalize_loaded_scene(
      self,
      conversation_id: str,
      result: Mapping[str, Any],
      tab: str,
      *,
      is_demo: bool = False,
  ) -> dict[str, Any]:
    """Commits a built `.gcv` bundle into session state."""
    manifest = enrich_manifest_native_launchability(
        dict(result["manifest"]), is_demo=is_demo
    )
    scene_id = str(result["scene_id"])
    active_tab = tab or str(manifest.get("default_tab") or "3d")
    sess = self.get_or_create_session(conversation_id)
    with self._lock:
      sess.scene_id = scene_id
      sess.manifest = manifest
      sess.active_tab = active_tab
      sess.updated_at = time.time()
      self._record_open_scene(sess, scene_id, manifest, active_tab)
      sessions_list = self._session_tabs_snapshot(sess)
      self._persist_session_snapshot(self._session_persist_dict_locked(sess))
    return _get_cad_viewer_module("session_core").build_loaded_scene_reply(
        conversation_id=sess.conversation_id,
        scene_id=scene_id,
        manifest=manifest,
        active_tab=active_tab,
        mode="unified_mcp_app",
        sessions=sessions_list,
        fallback_title_to_scene_id=True,
    )

  def load_demo(
      self, conversation_id: str, demo_id: str, tab: str = ""
  ) -> dict[str, Any]:
    """Builds and loads one of the 5 built-in demo scenes."""
    result = _get_cad_viewer_module("demo_fixtures").build_demo_scene(
        demo_id, self.store
    )
    return self._finalize_loaded_scene(
        conversation_id, result, tab, is_demo=True
    )

  def load_path(
      self,
      conversation_id: str,
      path_or_demo: str,
      *,
      tab: str = "",
      tool_hint: str = "",
      force_rebuild: bool = False,
      preserve_step_colors: bool = True,
  ) -> dict[str, Any]:
    """Loads a named demo or local CAD/ECAD/CAE path directly in-process."""
    stripped = path_or_demo.strip()
    if not stripped:
      return {
          "status": "error",
          "error": (
              "Field 'path_or_demo' must be a non-empty file path or demo ID."
          ),
      }
    demo_id = _get_cad_viewer_module("session_core").resolve_demo_id(
        stripped, _get_cad_viewer_module("demo_fixtures").DEMO_CATALOG
    )
    if demo_id is not None:
      try:
        return self.load_demo(conversation_id, demo_id, tab=tab)
      except ValueError as err:
        return {"status": "error", "error": str(err)}

    effective_tool_hint = _normalize_viewer_tool_hint(stripped, tool_hint)
    inflight_key = f"{stripped}|{effective_tool_hint}|{int(force_rebuild)}|{int(preserve_step_colors)}"
    def _extract() -> dict[str, Any]:
      path_label = pathlib.Path(stripped).name or stripped
      ingest_kwargs: dict[str, Any] = {
          "tool_hint": effective_tool_hint,
          "force_rebuild": force_rebuild,
          "on_progress": lambda evt: _report_viewer_mcp_progress(
              path_label, evt
          ),
      }
      if not preserve_step_colors:
        ingest_kwargs["preserve_step_colors"] = False
      ingest_fn = _get_cad_viewer_module("extractors").ingest_path_to_bundle
      try:
        return ingest_fn(
            stripped,
            self.store,
            **ingest_kwargs,
        )
      except TypeError as type_err:
        if "on_progress" not in str(type_err):
          raise
        ingest_kwargs.pop("on_progress", None)
        return ingest_fn(
            stripped,
            self.store,
            **ingest_kwargs,
        )

    try:
      result = _get_cad_viewer_module("session_core").run_single_flight_ingest(
          self._inflight_loads,
          self._lock,
          inflight_key=inflight_key,
          extract_fn=_extract,
          wait_timeout_s=max(300.0, _STEP_OPEN_TOTAL_BUDGET_S + 30.0),
          timeout_label=stripped,
      )
    except Exception as err:  # pylint: disable=broad-exception-caught
      return {"status": "error", "error": str(err)}

    return self._finalize_loaded_scene(conversation_id, result, tab)

  def sanitize_blob_scene(
      self,
      conversation_id: str,
      scene_id: str,
      *,
      display_title: str,
  ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Scrubs ephemeral staging paths from a blob-extracted scene manifest."""
    if not _is_valid_scene_id(scene_id):
      return None, []
    manifest_path = self._read_bundle_file(scene_id, "manifest.json")
    manifest: dict[str, Any] | None = None
    if manifest_path is not None:
      try:
        raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if isinstance(raw_manifest, Mapping):
          manifest = dict(raw_manifest)
          manifest["title"] = display_title
          source_meta = manifest.get("source")
          if isinstance(source_meta, Mapping):
            clean_source = dict(source_meta)
            clean_source["native_path"] = ""
            manifest["source"] = clean_source
          handoff = manifest.get("native_handoff")
          if isinstance(handoff, Mapping):
            clean_handoff = dict(handoff)
            clean_handoff["target_path"] = ""
            clean_handoff["can_launch"] = False
            manifest["native_handoff"] = clean_handoff
          _atomic_write_json(manifest_path, manifest)
          manifest = enrich_manifest_native_launchability(manifest)
      except (OSError, ValueError):
        manifest = None

    sess = self.get_or_create_session(conversation_id)
    with self._lock:
      if manifest is not None and sess.scene_id == scene_id:
        sess.manifest = manifest
      for entry in sess.open_scenes:
        if entry.get("scene_id") == scene_id:
          entry["title"] = display_title
      sess.updated_at = time.time()
      sessions = self._session_tabs_snapshot(sess)
      self._persist_session_snapshot(self._session_persist_dict_locked(sess))
    return manifest, sessions

  def list_sessions(
      self,
      conversation_id: str,
      *,
      activate_scene_id: str = "",
      close_scene_id: str = "",
  ) -> dict[str, Any]:
    """Lists (and optionally activates or closes) open document sessions."""
    sess = self.get_or_create_session(conversation_id)
    target_close = close_scene_id.strip()
    loaded_act_manifest: dict[str, Any] = {}
    if activate_scene_id:
      if not _is_valid_scene_id(activate_scene_id):
        return {
            "status": "error",
            "error": f"Invalid activate_scene_id: {activate_scene_id!r}",
            "conversation_id": sess.conversation_id,
        }
      loaded_act_manifest = self._load_manifest_for_scene(activate_scene_id)
      with self._lock:
        is_open_after_close = any(
            s.get("scene_id") == activate_scene_id
            and s.get("scene_id") != target_close
            for s in sess.open_scenes
        )
      if not loaded_act_manifest and not is_open_after_close:
        return {
            "status": "error",
            "error": f"Unknown scene_id: {activate_scene_id!r}",
            "conversation_id": sess.conversation_id,
        }

    if target_close:
      with self._lock:
        sess.captures_by_scene.pop(target_close, None)
        next_scene_id = _get_cad_viewer_module(
            "session_core"
        ).close_open_scene_locked(sess, target_close, tab_key="active_tab")
      if next_scene_id:
        next_manifest = self._load_manifest_for_scene(next_scene_id)
        with self._lock:
          if sess.scene_id == next_scene_id:
            sess.manifest = next_manifest

    if activate_scene_id:
      target_act = activate_scene_id
      with self._lock:
        sess.scene_id = target_act
        if loaded_act_manifest:
          sess.manifest = loaded_act_manifest
          self._record_open_scene(
              sess,
              target_act,
              loaded_act_manifest,
              str(
                  loaded_act_manifest.get("default_tab")
                  or sess.active_tab
                  or "3d"
              ),
          )
        sess.updated_at = time.time()

    changed = bool(target_close or activate_scene_id)
    with self._lock:
      sessions = self._session_tabs_snapshot(sess)
      active_scene_id = sess.scene_id
      active_tab = sess.active_tab
      if changed:
        self._persist_session_snapshot(self._session_persist_dict_locked(sess))
    return {
        "status": "ok",
        "conversation_id": sess.conversation_id,
        "active_scene_id": active_scene_id,
        "active_tab": active_tab,
        "sessions": sessions,
        "available_demos": [
            d["id"]
            for d in _get_cad_viewer_module("demo_fixtures").DEMO_CATALOG
        ],
    }

  def record_control(
      self, conversation_id: str, calls: Sequence[Any]
  ) -> dict[str, Any]:
    """Validates and records batched viewport control commands for in-place execution."""
    validated: list[dict[str, Any]] = []
    for raw_call in calls:
      if not isinstance(raw_call, Mapping):
        return {
            "status": "error",
            "error": (
                "Each viewport control entry must be an object with 'method'."
            ),
        }
      method = str(
          raw_call.get("method")
          or raw_call.get("action")
          or raw_call.get("command")
          or ""
      ).strip()
      if not method:
        return {
            "status": "error",
            "error": (
                "Viewport control entry is missing non-empty 'method'. Valid"
                " methods include: fitCamera, setCameraPreset, setVisualStyle,"
                " setTab, setSection, setExplode, setJointAngle, setSimConfig,"
                " isolatePart, hidePart, setPartVisible, showAllParts,"
                " focusNode, setCompareMode, toggleLayer, highlightNet."
            ),
        }
      raw_opts = raw_call.get("options")
      if isinstance(raw_opts, Mapping):
        opts = dict(raw_opts)
      else:
        opts = {
            k: v
            for k, v in raw_call.items()
            if k not in ("method", "action", "command", "options")
        }
      validated.append({"method": method, "options": opts})

    sess = self.get_or_create_session(conversation_id)
    tab_changed = False
    with self._lock:
      for call in validated:
        if call["method"] == "setTab":
          next_tab = str(call["options"].get("tab") or "").strip()
          if next_tab and next_tab != sess.active_tab:
            sess.active_tab = next_tab
            tab_changed = True
      sess.control_history.extend(validated)
      sess.control_history = sess.control_history[-100:]
      sess.updated_at = time.time()
      scene_id = sess.scene_id
      active_tab = sess.active_tab
      sessions = self._session_tabs_snapshot(sess)
      if tab_changed:
        self._persist_session_snapshot(self._session_persist_dict_locked(sess))

    structured = {
        "status": "ok",
        "action": "control",
        "conversation_id": sess.conversation_id,
        "scene_id": scene_id,
        "active_tab": active_tab,
        "dispatched_count": len(validated),
        "calls": validated,
        "sessions": sessions,
    }
    return {
        "status": "ok",
        "action": "control",
        "conversation_id": sess.conversation_id,
        "scene_id": scene_id,
        "dispatched_count": len(validated),
        "calls": validated,
        "_mcp_structured_content": structured,
    }

  def record_pick(
      self, conversation_id: str, payload: Mapping[str, Any]
  ) -> dict[str, Any]:
    """Records or clears 3D picked points for `conversation_id`'s active scene."""
    sess = self.get_or_create_session(conversation_id)
    if payload.get("clear"):
      with self._lock:
        sess.picked_points_by_scene.pop(sess.scene_id, None)
        sess.updated_at = time.time()
      res = {
          "status": "ok",
          "conversation_id": sess.conversation_id,
          "scene_id": sess.scene_id,
          "picked_points": [],
          "last_picked_point": None,
      }
      return {**res, "_mcp_structured_content": dict(res)}

    point_mm = _coerce_vec3(payload.get("point_mm"))
    if point_mm is None:
      return {
          "status": "error",
          "error": "Field 'point_mm' must be a 3-element finite numeric array.",
      }
    normal = _coerce_vec3(payload.get("normal")) or [0.0, 0.0, 1.0]
    body_id = str(
        payload.get("body_id") or payload.get("node_id") or ""
    ).strip()
    part_name = str(payload.get("part_name") or "").strip()
    explicit_id = str(payload.get("id") or "").strip()

    with self._lock:
      record, picked_snapshot = _get_cad_viewer_module(
          "session_core"
      ).append_picked_point_locked(
          sess,
          point_mm=point_mm,
          normal=normal,
          body_id=body_id,
          part_name=part_name,
          raw_label=str(payload.get("label") or ""),
          explicit_id=explicit_id,
          strip_label=True,
      )

    res = {
        "status": "ok",
        "conversation_id": sess.conversation_id,
        "scene_id": sess.scene_id,
        "pick": dict(record),
        "picked_points": picked_snapshot,
        "last_picked_point": dict(record),
    }
    return {**res, "_mcp_structured_content": dict(res)}

  def slice_sim_volume(
      self,
      scene_id: str,
      plane_normal: tuple[float, float, float],
      plane_offset: float,
  ) -> dict[str, Any]:
    """Performs interior tetrahedral plane slicing directly on `sim_bundle.json`."""
    return _get_cad_viewer_module("session_core").slice_sim_volume(
        scene_id,
        plane_normal,
        plane_offset,
        read_bundle_file=self._read_bundle_file,
        slice_tet_mesh_plane=_get_cad_viewer_module(
            "sim_processor"
        ).slice_tet_mesh_plane,
        raise_if_missing=False,
    )

  def inspect_session(
      self,
      conversation_id: str,
      query: str = "summary",
      options: Mapping[str, Any] | None = None,
      *,
      include_picked_points: bool = True,
  ) -> dict[str, Any]:
    """Returns compact inspection telemetry directly from cached bundles & picks."""
    sess = self.get_or_create_session(conversation_id)
    with self._lock:
      scene_id = sess.scene_id
      manifest = dict(sess.manifest)
      active_tab = sess.active_tab
      scene_picks = sess.picked_points_by_scene.get(scene_id, ())
      picked_points = normalize_picked_points(scene_picks)
      last_picked = dict(picked_points[-1]) if picked_points else None
    return _get_cad_viewer_module("session_core").inspect_scene(
        conversation_id=sess.conversation_id,
        scene_id=scene_id,
        manifest=manifest,
        active_tab=active_tab,
        picked_points=picked_points,
        last_picked=last_picked,
        query=query,
        options=options,
        read_bundle_file=self._read_bundle_file,
        slice_sim_volume_fn=self.slice_sim_volume,
        get_available_demos=lambda: [
            d["id"]
            for d in _get_cad_viewer_module("demo_fixtures").DEMO_CATALOG
        ],
        attach_picks_to_all=True,
        include_picked_points=include_picked_points,
    )

  def store_capture(
      self,
      conversation_id: str,
      *,
      scene_id: str,
      png_base64: str,
      tab: str = "3d",
      width: int = 0,
      height: int = 0,
      filename: str = "",
      save_to_downloads: bool = False,
  ) -> dict[str, Any]:
    """Validates and atomically persists a live PNG capture (<= 8 MiB)."""
    sess = self.get_or_create_session(conversation_id)
    sid = scene_id if scene_id else sess.scene_id
    if not _is_valid_scene_id(sid):
      return {"status": "error", "error": f"Invalid scene_id: {scene_id!r}"}

    raw_b64 = png_base64.strip()
    if raw_b64.startswith(_PNG_DATA_URL_PREFIX):
      raw_b64 = raw_b64[len(_PNG_DATA_URL_PREFIX) :].strip()
    if not raw_b64:
      return {
          "status": "error",
          "error": "Field 'png_base64' must not be empty.",
      }
    # Fast upper-bound rejection before allocating decoded buffer.
    if len(raw_b64) > (MAX_CAPTURE_PNG_BYTES * 4) // 3 + 128:
      return {
          "status": "error",
          "error": (
              "Captured PNG exceeds maximum"
              f" {MAX_CAPTURE_PNG_BYTES // (1024 * 1024)} MiB limit."
          ),
      }
    try:
      png_bytes = base64.b64decode(raw_b64, validate=True)
    except (binascii.Error, ValueError) as err:
      return {"status": "error", "error": f"Invalid base64 PNG payload: {err}"}
    if not png_bytes:
      return {"status": "error", "error": "Decoded PNG payload is empty."}
    if len(png_bytes) > MAX_CAPTURE_PNG_BYTES:
      return {
          "status": "error",
          "error": (
              f"Captured PNG ({len(png_bytes)} bytes) exceeds"
              f" {MAX_CAPTURE_PNG_BYTES // (1024 * 1024)} MiB limit."
          ),
      }
    if not png_bytes.startswith(_PNG_SIGNATURE):
      return {
          "status": "error",
          "error": "Payload is not a valid PNG image (missing PNG signature).",
      }

    ihdr_w, ihdr_h = _parse_png_dimensions(png_bytes)
    resolved_w = width if width > 0 else ihdr_w
    resolved_h = height if height > 0 else ihdr_h
    resolved_tab = tab.strip() or sess.active_tab or "3d"
    captured_at = time.time()

    png_path = _resolve_contained_path(
        self.captures_dir, self.captures_dir / f"{sid}.png"
    )
    meta_path = _resolve_contained_path(
        self.captures_dir, self.captures_dir / f"{sid}.json"
    )
    if png_path is None or meta_path is None:
      return {
          "status": "error",
          "error": (
              f"Refusing to store capture for scene_id {sid!r} outside captures"
              " directory."
          ),
      }
    _atomic_write_bytes(png_path, png_bytes)
    download_path = ""
    if save_to_downloads:
      download_path = _save_png_to_downloads(
          png_bytes,
          raw_filename=filename,
          scene_id=sid,
          tab=resolved_tab,
      )
    meta = {
        "scene_id": sid,
        "conversation_id": sess.conversation_id,
        "tab": resolved_tab,
        "width": resolved_w,
        "height": resolved_h,
        "size_bytes": len(png_bytes),
        "captured_at": captured_at,
        "image_path": str(png_path),
        **({"download_path": download_path} if download_path else {}),
    }
    _atomic_write_json(meta_path, meta)

    with self._lock:
      sess.captures_by_scene[sid] = dict(meta)
      sess.updated_at = captured_at

    structured = {"status": "ok", **meta}
    return {
        "status": "ok",
        **meta,
        "_mcp_structured_content": structured,
    }

  def capture_session(
      self,
      conversation_id: str,
      options: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Returns a fresh live capture or falls back to a headless offline render."""
    sess = self.get_or_create_session(conversation_id)
    with self._lock:
      scene_id = sess.scene_id
      manifest = dict(sess.manifest)
      active_tab = sess.active_tab
      live_meta = dict(sess.captures_by_scene.get(scene_id, {}))

    if not scene_id:
      return {
          "status": "empty",
          "capture_source": "none",
          "error": "No active scene loaded in this conversation.",
          "conversation_id": sess.conversation_id,
      }
    if not _is_valid_scene_id(scene_id):
      return {
          "status": "error",
          "capture_source": "none",
          "error": f"Invalid scene_id: {scene_id!r}",
          "conversation_id": sess.conversation_id,
      }

    raw_max_age = options.get("max_age_s")
    if (
        isinstance(raw_max_age, (int, float))
        and not isinstance(raw_max_age, bool)
        and raw_max_age >= 0
    ):
      max_age_s = float(raw_max_age)
    else:
      max_age_s = DEFAULT_CAPTURE_FRESHNESS_S
    requested_tab = str(options.get("tab") or "").strip()

    if not live_meta:
      meta_path = _resolve_contained_path(
          self.captures_dir, self.captures_dir / f"{scene_id}.json"
      )
      if meta_path is None:
        return {
            "status": "error",
            "capture_source": "none",
            "error": (
                "Refusing to read capture metadata outside captures directory."
            ),
            "scene_id": scene_id,
            "conversation_id": sess.conversation_id,
        }
      if meta_path.is_file():
        try:
          parsed_meta = json.loads(meta_path.read_text(encoding="utf-8"))
          if isinstance(parsed_meta, Mapping):
            live_meta = dict(parsed_meta)
        except (OSError, ValueError):
          live_meta = {}

    if live_meta:
      captured_at = float(live_meta.get("captured_at") or 0.0)
      stored_tab = str(live_meta.get("tab") or active_tab or "3d")
      raw_image_path = str(
          live_meta.get("image_path") or (self.captures_dir / f"{scene_id}.png")
      )
      png_path = _resolve_contained_path(
          self.captures_dir, pathlib.Path(raw_image_path)
      )
      if png_path is None:
        return {
            "status": "error",
            "capture_source": "none",
            "error": (
                "Refusing to read capture image outside captures directory."
            ),
            "scene_id": scene_id,
            "conversation_id": sess.conversation_id,
        }
      tab_matches = not requested_tab or stored_tab == requested_tab
      if (
          tab_matches
          and png_path.is_file()
          and (time.time() - captured_at) <= max_age_s
      ):
        png_bytes = png_path.read_bytes()
        b64 = base64.b64encode(png_bytes).decode("ascii")
        if stored_tab == "waveforms":
          source_tag = "live_waveforms"
        elif stored_tab in ("pcb_2d", "schematic", "drawing_2d"):
          source_tag = "live_2d"
        else:
          source_tag = "live_webgl"
        return {
            "status": "ok",
            "capture_source": source_tag,
            "scene_id": scene_id,
            "conversation_id": sess.conversation_id,
            "active_tab": stored_tab,
            "width": int(live_meta.get("width") or 0),
            "height": int(live_meta.get("height") or 0),
            "size_bytes": len(png_bytes),
            "captured_at": captured_at,
            "image_path": str(png_path),
            "image_data_url": f"{_PNG_DATA_URL_PREFIX}{b64}",
        }

    # Headless offline fallback render. Avoid cold-importing matplotlib here
    # because building matplotlib's font cache on Windows can exceed MCP call
    # timeouts; only use matplotlib when already imported in-process for the
    # default isometric view, otherwise render directly via the pure-stdlib
    # wireframe PNG path (which also honors `preset`).
    if not manifest:
      manifest = self._load_manifest_for_scene(scene_id)
    preset = str(options.get("preset") or "iso").strip() or "iso"
    offline_bytes: bytes | None = None
    capture_source = "offline_wireframe_png"
    if (
        preset.lower() == "iso"
        and sys.modules.get("matplotlib.pyplot") is not None
    ):
      offline_bytes = _try_offline_matplotlib_png(manifest)
      if offline_bytes is not None:
        capture_source = "offline_matplotlib"
    if offline_bytes is None:
      offline_bytes = _render_offline_wireframe_png(manifest, preset=preset)
      capture_source = "offline_wireframe_png"
    out_path = _resolve_contained_path(
        self.captures_dir, self.captures_dir / f"{scene_id}_offline.png"
    )
    if out_path is None:
      return {
          "status": "error",
          "capture_source": "none",
          "error": (
              "Refusing to write offline capture outside captures directory."
          ),
          "scene_id": scene_id,
          "conversation_id": sess.conversation_id,
      }
    _atomic_write_bytes(out_path, offline_bytes)
    width, height = _parse_png_dimensions(offline_bytes)
    b64 = base64.b64encode(offline_bytes).decode("ascii")
    return {
        "status": "ok",
        "capture_source": capture_source,
        "scene_id": scene_id,
        "conversation_id": sess.conversation_id,
        "active_tab": requested_tab or active_tab or "3d",
        "width": width,
        "height": height,
        "size_bytes": len(offline_bytes),
        "image_path": str(out_path),
        "image_data_url": f"{_PNG_DATA_URL_PREFIX}{b64}",
    }

  def open_native(
      self,
      conversation_id: str,
      arguments: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Resolves a scene's native source path/URL and optionally launches OS app."""
    sess = self.get_or_create_session(conversation_id)
    raw_scene_id = str(arguments.get("scene_id") or "")
    if raw_scene_id and not _is_valid_scene_id(raw_scene_id):
      return {
          "status": "error",
          "error": f"Invalid scene_id: {raw_scene_id!r}",
      }
    with self._lock:
      scene_id = raw_scene_id or sess.scene_id
      manifest = dict(sess.manifest) if scene_id == sess.scene_id else {}
    if scene_id and not manifest:
      manifest = self._load_manifest_for_scene(scene_id)

    raw_handoff = manifest.get("native_handoff")
    handoff: Mapping[str, Any] = (
        raw_handoff if isinstance(raw_handoff, Mapping) else {}
    )
    source_meta = manifest.get("source")
    source_path = (
        str(source_meta.get("native_path") or "")
        if isinstance(source_meta, Mapping)
        else ""
    )

    tool = str(
        handoff.get("tool") or arguments.get("tool") or "native_app"
    ).strip()
    display_label = str(
        handoff.get("display_label") or f"Open in {tool}"
    ).strip()
    launch_strategy = str(
        handoff.get("launch_strategy") or "local_exec"
    ).strip()
    url = str(arguments.get("url") or handoff.get("url") or "").strip()
    manifest_target_path = str(
        handoff.get("target_path") or source_path or ""
    ).strip()
    supplied_target_path = str(arguments.get("target_path") or "").strip()

    if url:
      parsed = urllib.parse.urlparse(url)
      if parsed.scheme.lower() not in _ALLOWED_EXTERNAL_LINK_SCHEMES:
        return {
            "status": "error",
            "error": f"Disallowed external link scheme: {parsed.scheme!r}",
        }
      res = {
          "status": "ok",
          "action": "open_url",
          "scene_id": scene_id,
          "tool": tool,
          "display_label": display_label,
          "url": url,
          "launched": False,
          "message": f"Open {display_label} via host link handler.",
      }
      return {**res, "_mcp_structured_content": dict(res)}

    # Reject NUL bytes and UNC/Win32 device paths before any filesystem call so
    # an attacker-supplied path cannot trigger outbound SMB/WebDAV resolution.
    for candidate_path in (supplied_target_path, manifest_target_path):
      if not candidate_path:
        continue
      if "\x00" in candidate_path:
        return {
            "status": "error",
            "error": "Refusing to open target_path containing NUL byte.",
            "scene_id": scene_id,
            "target_path": candidate_path,
        }
      if _is_unc_or_device_path(candidate_path):
        return {
            "status": "error",
            "error": (
                f"Refusing to open {candidate_path!r}: UNC network shares and"
                " Win32 device namespace paths are not allowed."
            ),
            "scene_id": scene_id,
            "target_path": candidate_path,
        }

    # Bind local launches to the authoritative loaded scene manifest so a
    # prompt-injected caller cannot launch arbitrary paths or probe existence.
    if supplied_target_path and not manifest_target_path:
      return {
          "status": "error",
          "error": (
              "Refusing to open caller-supplied target_path without an"
              " authoritative loaded scene manifest."
          ),
          "scene_id": scene_id,
          "target_path": supplied_target_path,
      }

    target_path = manifest_target_path
    resolved_local: pathlib.Path | None = None
    file_exists = False
    if target_path:
      try:
        raw_local = pathlib.Path(target_path).expanduser()
      except (OSError, ValueError, RuntimeError) as err:
        return {
            "status": "error",
            "error": (
                f"Refusing to open {target_path!r}: failed to resolve path"
                f" strictly ({err})."
            ),
            "scene_id": scene_id,
            "target_path": target_path,
        }
      if _is_unc_or_device_path(str(raw_local)):
        return {
            "status": "error",
            "error": (
                f"Refusing to open {target_path!r}: UNC network shares and"
                " Win32 device namespace paths are not allowed."
            ),
            "scene_id": scene_id,
            "target_path": target_path,
        }
      try:
        resolved_local = raw_local.resolve(strict=True)
        file_exists = resolved_local.is_file()
      except (FileNotFoundError, NotADirectoryError):
        try:
          resolved_local = raw_local.resolve()
        except (OSError, ValueError, RuntimeError):
          resolved_local = raw_local
        file_exists = False
      except (OSError, ValueError, RuntimeError) as err:
        return {
            "status": "error",
            "error": (
                f"Refusing to open {target_path!r}: failed to resolve path"
                f" strictly ({err})."
            ),
            "scene_id": scene_id,
            "target_path": target_path,
        }
    if supplied_target_path and supplied_target_path != target_path:
      mismatch_err = {
          "status": "error",
          "error": (
              "Refusing to open target_path: does not match the loaded"
              " scene's native source path."
          ),
          "scene_id": scene_id,
          "target_path": supplied_target_path,
      }
      if not file_exists or resolved_local is None:
        return mismatch_err
      try:
        supplied_expanded = pathlib.Path(supplied_target_path).expanduser()
      except (OSError, ValueError, RuntimeError):
        return mismatch_err
      if _is_unc_or_device_path(str(supplied_expanded)):
        return mismatch_err
      try:
        supplied_resolved = supplied_expanded.resolve(strict=True)
      except (OSError, ValueError, RuntimeError):
        return mismatch_err
      if os.path.normcase(str(supplied_resolved)) != os.path.normcase(
          str(resolved_local)
      ):
        return mismatch_err
    # Refuse non-allowlisted types outright, even with `launch=False`, so they
    # never reach `os.startfile`/`open`/`xdg-open`.
    if (
        file_exists
        and resolved_local is not None
        and not _is_native_launch_allowed(resolved_local)
    ):
      if _is_unc_or_device_path(str(resolved_local)):
        err_msg = (
            f"Refusing to open {str(resolved_local)!r}: UNC network shares and"
            " Win32 device namespace paths are not allowed."
        )
      elif _has_disallowed_path_colon(resolved_local):
        err_msg = (
            f"Refusing to open {resolved_local.name!r}: alternate data stream"
            " or colon syntax is not allowed."
        )
      else:
        suffix = _native_launch_suffix(resolved_local) or "(no extension)"
        err_msg = (
            f"Refusing to open {resolved_local.name!r}: file type {suffix} is"
            " not an allowed CAD, mesh, document or image type."
        )
      return {
          "status": "error",
          "error": err_msg,
          "scene_id": scene_id,
          "target_path": str(resolved_local),
          "allowed_extensions": sorted(_NATIVE_LAUNCH_EXTENSIONS),
      }
    raw_launch = arguments.get("launch", True)
    allow_launch = (raw_launch is None or bool(raw_launch)) and os.environ.get(
        "GEMCAD_DISABLE_NATIVE_LAUNCH", ""
    ).strip() != "1"
    launched = False
    launch_error = ""
    if (
        file_exists
        and resolved_local is not None
        and allow_launch
        and _is_native_handoff_launchable_for_tool(
            tool, launch_strategy, resolved_local
        )
        and _can_launch_local_file_on_host(resolved_local)
    ):
      sys_name = platform.system().lower()
      try:
        if sys_name == "windows" and hasattr(os, "startfile"):
          os.startfile(str(resolved_local))  # type: ignore[attr-defined]
          launched = True
        elif sys_name == "darwin":
          open_bin = shutil.which("open")
          if open_bin:
            subprocess.Popen(
                [open_bin, str(resolved_local)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            launched = True
        elif sys_name == "linux":
          xdg_bin = shutil.which("xdg-open")
          if xdg_bin:
            subprocess.Popen(
                [xdg_bin, str(resolved_local)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            launched = True
      except OSError as err:
        launch_error = str(err)

    if launched and resolved_local is not None:
      message = f"Launched {display_label} for {resolved_local.name}."
    elif file_exists and resolved_local is not None:
      message = f"Native file ready at {resolved_local} ({display_label})."
    else:
      message = f"Native handoff descriptor prepared for {display_label}."
    res: dict[str, Any] = {
        "status": "ok",
        "action": (
            "launched_native_app" if launched else "native_handoff_metadata"
        ),
        "scene_id": scene_id,
        "tool": tool,
        "display_label": display_label,
        "launch_strategy": launch_strategy,
        "target_path": (
            str(resolved_local) if resolved_local is not None else ""
        ),
        "exists": file_exists,
        "launched": launched,
        "message": message,
    }
    if launch_error:
      res["launch_error"] = launch_error
    return {**res, "_mcp_structured_content": dict(res)}

  def status_snapshot(self, *, conversation_id: str = "") -> dict[str, Any]:
    """Returns unified MCP App viewer health, bundle, cache, and session stats."""
    chunk_files = list(self.store.chunks_dir.glob("*.glb"))
    total_bytes = sum(f.stat().st_size for f in chunk_files if f.is_file())
    html_path = resolve_inline_viewer_html_path()
    html_bytes = html_path.stat().st_size if html_path is not None else 0
    filter_cid = str(conversation_id or "").strip()
    with self._lock:
      active_sessions = {
          cid: {
              "scene_id": s.scene_id,
              "active_tab": s.active_tab,
              "open_scene_count": len(s.open_scenes),
              "sessions": self._session_tabs_snapshot(s),
          }
          for cid, s in self._sessions.items()
          if not filter_cid or cid == filter_cid
      }
    return {
        "status": "ok",
        "mode": "unified_mcp_app",
        "resource_uri": INLINE_VIEWER_RESOURCE_URI,
        "inline_html_available": html_path is not None,
        "inline_html_path": str(html_path) if html_path is not None else "",
        "inline_html_bytes": html_bytes,
        "uptime_s": round(time.time() - self.started_at, 1),
        "cache_dir": str(self.store.root_dir),
        "cached_chunks": len(chunk_files),
        "cache_size_kb": round(total_bytes / 1024.0, 1),
        "active_sessions": active_sessions,
        "available_demos": [
            d["id"]
            for d in _get_cad_viewer_module("demo_fixtures").DEMO_CATALOG
        ],
        "supported_formats": list(_SUPPORTED_VIEWER_FORMATS),
        "phase1_file_viewer": {
            "extensions": sorted(PHASE1_FILE_VIEWER_EXTENSIONS),
            "max_bytes": PHASE1_FILE_VIEWER_MAX_BYTES,
        },
    }


_ENGINE_LOCK = threading.Lock()
_ENGINES_BY_CACHE_DIR: dict[pathlib.Path, _ViewerEngine] = {}


def _get_viewer_engine(explicit_cache_dir: str = "") -> _ViewerEngine:
  """Returns the thread-safe `_ViewerEngine` singleton for a cache directory."""
  cache_dir = resolve_viewer_cache_dir(explicit_cache_dir)
  with _ENGINE_LOCK:
    engine = _ENGINES_BY_CACHE_DIR.get(cache_dir)
    if engine is None:
      engine = _ViewerEngine(cache_dir)
      _ENGINES_BY_CACHE_DIR[cache_dir] = engine
    return engine


def reset_viewer_engines() -> None:
  """Clears cached in-process viewer engine state (intended for unit tests)."""
  with _ENGINE_LOCK:
    _ENGINES_BY_CACHE_DIR.clear()


def _safe_bundle_dir(
    scene_id: str,
    explicit_cache_dir: str = "",
) -> pathlib.Path | None:
  """Resolves `<cache_dir>/bundles/<scene_id>` iff valid and contained."""
  if not _is_valid_scene_id(scene_id):
    return None
  bundles_root = resolve_viewer_cache_dir(explicit_cache_dir) / "bundles"
  return _resolve_contained_path(bundles_root, bundles_root / scene_id)


def _cached_bundle_path(
    scene_id: str,
    filename: str,
    explicit_cache_dir: str = "",
) -> pathlib.Path | None:
  """Resolves `<cache_dir>/bundles/<scene_id>/<filename>` if safe."""
  bundle_dir = _safe_bundle_dir(scene_id, explicit_cache_dir)
  if bundle_dir is None or not filename:
    return None
  return _resolve_contained_path(bundle_dir, bundle_dir / filename)


def _read_cached_bundle_json(
    scene_id: str,
    filename: str,
    explicit_cache_dir: str = "",
    *,
    max_bytes: int | None = None,
) -> dict[str, Any] | None:
  """Reads `<cache_dir>/bundles/<scene_id>/<filename>` safely if present."""
  bundle_path = _cached_bundle_path(scene_id, filename, explicit_cache_dir)
  if bundle_path is None or not bundle_path.is_file():
    return None
  limit_bytes = (
      _MAX_INLINE_STRUCTURED_MANIFEST_BYTES if max_bytes is None else max_bytes
  )
  try:
    raw = bundle_path.read_bytes()
    if len(raw) > limit_bytes:
      return None
    parsed = json.loads(raw.decode("utf-8"))
    return dict(parsed) if isinstance(parsed, Mapping) else None
  except (OSError, ValueError):
    return None


def _read_cached_manifest(
    scene_id: str,
    explicit_cache_dir: str = "",
    *,
    max_bytes: int | None = None,
) -> dict[str, Any] | None:
  """Reads `<cache_dir>/bundles/<scene_id>/manifest.json` safely if present."""
  data = _read_cached_bundle_json(
      scene_id,
      "manifest.json",
      explicit_cache_dir,
      max_bytes=max_bytes,
  )
  if data is None:
    return None
  return enrich_manifest_native_launchability(data)


def _attach_inline_bundles(
    scene_id: str,
    structured: dict[str, Any],
    explicit_cache_dir: str = "",
    *,
    budget_bytes: int = _MAX_INLINE_OPEN_STRUCTURED_BYTES,
) -> None:
  """Attaches cached companion `.gcv` JSON bundles within `budget_bytes`."""
  bundle_dir = _safe_bundle_dir(scene_id, explicit_cache_dir)
  if bundle_dir is None or not bundle_dir.is_dir():
    return
  try:
    used_bytes = len(json.dumps(structured).encode("utf-8"))
  except (TypeError, ValueError):
    used_bytes = 0
  for filename, key in _INLINE_BUNDLE_SPECS:
    if key in structured:
      continue
    bundle_path = _resolve_contained_path(bundle_dir, bundle_dir / filename)
    if bundle_path is None or not bundle_path.is_file():
      continue
    try:
      file_size = bundle_path.stat().st_size
    except OSError:
      continue
    if file_size <= 0 or used_bytes + file_size > budget_bytes:
      continue
    parsed = _read_cached_bundle_json(
        scene_id,
        filename,
        explicit_cache_dir,
        max_bytes=budget_bytes,
    )
    if parsed is not None:
      structured[key] = parsed
      used_bytes += file_size


def _read_single_inline_bundle_file(
    scene_id: str,
    bundle_file: str,
    explicit_cache_dir: str = "",
) -> dict[str, Any]:
  """Reads one allowlisted `.gcv` bundle JSON file for `gemcad_viewer_inline_scene`."""
  if not _is_valid_scene_id(scene_id):
    return {
        "status": "error",
        "error": f"Invalid scene_id format: {scene_id!r}",
    }
  sid = scene_id
  fname = bundle_file.strip()
  if fname not in _ALLOWED_INLINE_BUNDLE_FILES:
    return {
        "status": "error",
        "error": f"Unsupported bundle_file: {bundle_file!r}",
    }
  bundle_path = _cached_bundle_path(sid, fname, explicit_cache_dir)
  if bundle_path is None:
    return {
        "status": "error",
        "error": (
            f"Bundle path for scene_id {scene_id!r} escapes cache directory."
        ),
    }
  if not bundle_path.is_file():
    structured = {
        "status": "not_found",
        "scene_id": sid,
        "bundle_file": fname,
        "data": None,
    }
    return {
        "status": "not_found",
        "scene_id": sid,
        "bundle_file": fname,
        "_mcp_structured_content": structured,
    }
  try:
    raw = bundle_path.read_bytes()
  except OSError as err:
    return {
        "status": "error",
        "error": f"Failed to read bundle {fname} for {sid}: {err}",
    }
  if len(raw) > _MAX_INLINE_BUNDLE_BYTES:
    if fname in _INLINE_BUNDLE_KEY_BY_FILENAME:
      return {
          "status": "ok",
          "scene_id": sid,
          "bundle_file": fname,
          "inline_skipped": True,
          "skipped_reason": "exceeds_inline_limit",
          "size_bytes": len(raw),
          "max_inline_bytes": _MAX_INLINE_BUNDLE_BYTES,
          "_mcp_structured_content": {
              "status": "ok",
              "scene_id": sid,
              "bundle_file": fname,
              "size_bytes": len(raw),
              "max_inline_bytes": _MAX_INLINE_BUNDLE_BYTES,
              "inline_skipped": True,
              "skipped_reason": "exceeds_inline_limit",
              "data": None,
          },
      }
    return {
        "status": "error",
        "error": (
            f"Bundle {fname} ({len(raw)} bytes) exceeds"
            f" {_MAX_INLINE_BUNDLE_BYTES // (1024 * 1024)} MiB inline limit."
        ),
        "scene_id": sid,
        "bundle_file": fname,
    }
  try:
    parsed = json.loads(raw.decode("utf-8"))
  except ValueError as err:
    return {
        "status": "error",
        "error": f"Invalid JSON in bundle {fname} for {sid}: {err}",
    }
  if not isinstance(parsed, Mapping):
    return {
        "status": "error",
        "error": f"Bundle {fname} for {sid} did not contain a JSON object.",
    }
  structured: dict[str, Any] = {
      "status": "ok",
      "scene_id": sid,
      "bundle_file": fname,
      "size_bytes": len(raw),
      "data": dict(parsed),
  }
  bundle_key = _INLINE_BUNDLE_KEY_BY_FILENAME.get(fname)
  if bundle_key:
    structured[bundle_key] = dict(parsed)
  return {
      "status": "ok",
      "scene_id": sid,
      "bundle_file": fname,
      "size_bytes": len(raw),
      "_mcp_structured_content": structured,
  }


def _attach_chunk_sizes(
    manifest: Mapping[str, Any],
    structured: dict[str, Any],
    explicit_cache_dir: str = "",
) -> None:
  """Attaches raw `.glb` chunk byte sizes for inline batching & progress."""
  nodes = manifest.get("nodes")
  if not isinstance(nodes, Sequence):
    return
  chunks_dir = resolve_viewer_cache_dir(explicit_cache_dir) / "chunks"
  chunk_sizes: dict[str, int] = {}
  for node in nodes:
    if len(chunk_sizes) >= _MAX_CHUNK_SIZES_ENTRIES:
      break
    if not isinstance(node, Mapping):
      continue
    raw_hash = str(node.get("chunk_hash") or "").strip().lower()
    if (
        not raw_hash
        or raw_hash in chunk_sizes
        or not _VALID_CHUNK_HASH_RE.match(raw_hash)
    ):
      continue
    chunk_path = chunks_dir / f"{raw_hash}.glb"
    try:
      if chunk_path.is_file():
        chunk_sizes[raw_hash] = chunk_path.stat().st_size
    except OSError:
      continue
  if chunk_sizes:
    structured["chunk_sizes"] = chunk_sizes


def _normalize_chunk_encoding(raw_encoding: Any) -> str | None:
  """Validates optional chunk wire encoding (`identity` or `gzip`)."""
  if raw_encoding is None:
    return "identity"
  if not isinstance(raw_encoding, str):
    return None
  normalized = raw_encoding.strip().lower()
  if not normalized:
    return "identity"
  if normalized in _ALLOWED_CHUNK_ENCODINGS:
    return normalized
  return None


def _resolve_chunk_stream_path(
    chunk_path: pathlib.Path,
    chash: str,
    *,
    want_gzip: bool,
) -> tuple[pathlib.Path, str, int, int]:
  """Resolves raw or cached-gzipped `.glb` stream path and sizes."""
  chunk_stat = chunk_path.stat()
  raw_bytes = chunk_stat.st_size
  if not want_gzip or raw_bytes < _MIN_GZIP_CHUNK_BYTES:
    return (chunk_path, "identity", raw_bytes, raw_bytes)

  gz_path = chunk_path.with_name(f"{chash}.glb.gz")
  try:
    if gz_path.is_file():
      gz_stat = gz_path.stat()
      if (
          gz_stat.st_mtime_ns >= chunk_stat.st_mtime_ns
          and 0 < gz_stat.st_size < raw_bytes
      ):
        return (gz_path, "gzip", gz_stat.st_size, raw_bytes)
  except OSError:
    pass

  try:
    gz_bytes = gzip.compress(
        chunk_path.read_bytes(), compresslevel=_GZIP_COMPRESS_LEVEL
    )
  except OSError:
    return (chunk_path, "identity", raw_bytes, raw_bytes)

  if len(gz_bytes) >= raw_bytes:
    return (chunk_path, "identity", raw_bytes, raw_bytes)

  try:
    _atomic_write_bytes(gz_path, gz_bytes)
    return (gz_path, "gzip", len(gz_bytes), raw_bytes)
  except OSError:
    return (chunk_path, "identity", raw_bytes, raw_bytes)


def _read_cached_chunk_base64(
    chunk_hash: str,
    explicit_cache_dir: str = "",
    *,
    offset_bytes: Any = None,
    length_bytes: Any = None,
    encoding: Any = None,
) -> dict[str, Any]:
  """Reads a `.glb` chunk (or byte-range slice) and encodes it as base64."""
  chash = chunk_hash.strip().lower()
  if not _VALID_CHUNK_HASH_RE.match(chash):
    return {
        "status": "error",
        "error": f"Invalid chunk_hash format: {chunk_hash!r}",
    }
  requested_encoding = _normalize_chunk_encoding(encoding)
  if requested_encoding is None:
    return {
        "status": "error",
        "error": f"Unsupported encoding: {encoding!r}",
    }
  explicit_range = offset_bytes is not None or length_bytes is not None
  if offset_bytes is None:
    offset = 0
  elif isinstance(offset_bytes, bool) or not isinstance(offset_bytes, int):
    return {
        "status": "error",
        "error": f"Invalid offset_bytes: {offset_bytes!r}",
    }
  elif offset_bytes < 0:
    return {
        "status": "error",
        "error": f"offset_bytes must be >= 0, got {offset_bytes}",
    }
  else:
    offset = offset_bytes

  if length_bytes is None:
    requested_len: int | None = None
  elif isinstance(length_bytes, bool) or not isinstance(length_bytes, int):
    return {
        "status": "error",
        "error": f"Invalid length_bytes: {length_bytes!r}",
    }
  elif length_bytes <= 0:
    return {
        "status": "error",
        "error": f"length_bytes must be > 0, got {length_bytes}",
    }
  else:
    requested_len = min(length_bytes, _MAX_CHUNK_SLICE_BYTES)

  cache_dir = resolve_viewer_cache_dir(explicit_cache_dir)
  chunk_path = cache_dir / "chunks" / f"{chash}.glb"
  if not chunk_path.is_file():
    return {
        "status": "error",
        "error": f"GLB chunk not found in viewer cache: {chash}",
        "chunk_hash": chash,
    }
  try:
    raw_size = chunk_path.stat().st_size
  except OSError as err:
    return {"status": "error", "error": f"Failed to stat chunk {chash}: {err}"}
  if raw_size > _MAX_TOTAL_CHUNK_BYTES:
    return {
        "status": "error",
        "error": (
            f"GLB chunk {chash} ({raw_size} bytes) exceeds"
            f" {_MAX_TOTAL_CHUNK_BYTES // (1024 * 1024)} MiB limit."
        ),
        "chunk_hash": chash,
    }
  try:
    stream_path, actual_encoding, total_bytes, raw_bytes = (
        _resolve_chunk_stream_path(
            chunk_path, chash, want_gzip=(requested_encoding == "gzip")
        )
    )
  except OSError as err:
    return {
        "status": "error",
        "error": f"Failed to prepare chunk {chash}: {err}",
    }
  if total_bytes > 0 and offset >= total_bytes:
    return {
        "status": "error",
        "error": (
            f"offset_bytes ({offset}) out of range for chunk {chash}"
            f" ({total_bytes} bytes)."
        ),
        "chunk_hash": chash,
    }

  single_shot_cap = (
      _MAX_CHUNK_SLICE_BYTES
      if actual_encoding == "gzip"
      else _MAX_SINGLE_SHOT_CHUNK_BYTES
  )
  if requested_len is not None:
    slice_len = requested_len
  elif not explicit_range and total_bytes <= single_shot_cap:
    slice_len = total_bytes
  else:
    slice_len = _MAX_CHUNK_SLICE_BYTES

  try:
    with stream_path.open("rb") as fh:
      if offset > 0:
        fh.seek(offset)
      raw = fh.read(slice_len) if slice_len > 0 else b""
  except OSError as err:
    return {"status": "error", "error": f"Failed to read chunk {chash}: {err}"}

  next_offset = offset + len(raw)
  has_more = next_offset < total_bytes
  b64 = base64.b64encode(raw).decode("ascii")
  structured = {
      "status": "ok",
      "chunk_hash": chash,
      "mime_type": "model/gltf-binary",
      "encoding": actual_encoding,
      "size_bytes": len(raw),
      "total_bytes": total_bytes,
      "raw_bytes": raw_bytes,
      "offset_bytes": offset,
      "next_offset": next_offset,
      "has_more": has_more,
      "data_base64": b64,
  }
  return {
      "status": "ok",
      "chunk_hash": chash,
      "encoding": actual_encoding,
      "size_bytes": len(raw),
      "total_bytes": total_bytes,
      "raw_bytes": raw_bytes,
      "offset_bytes": offset,
      "next_offset": next_offset,
      "has_more": has_more,
      "_mcp_structured_content": structured,
  }


def _read_cached_chunks_batch_base64(
    chunk_hashes: Any,
    explicit_cache_dir: str = "",
    *,
    encoding: Any = None,
) -> dict[str, Any]:
  """Packs multiple small `.glb` chunks into one base64 response."""
  if (
      not isinstance(chunk_hashes, Sequence)
      or isinstance(chunk_hashes, (str, bytes))
      or not chunk_hashes
  ):
    return {
        "status": "error",
        "error": "Field 'chunk_hashes' must be a non-empty list of hashes.",
    }
  requested_encoding = _normalize_chunk_encoding(encoding)
  if requested_encoding is None:
    return {
        "status": "error",
        "error": f"Unsupported encoding: {encoding!r}",
    }

  deduped: list[str] = []
  seen: set[str] = set()
  for raw_item in chunk_hashes:
    if not isinstance(raw_item, str):
      return {
          "status": "error",
          "error": f"Invalid chunk_hash in batch: {raw_item!r}",
      }
    chash = raw_item.strip().lower()
    if not _VALID_CHUNK_HASH_RE.match(chash):
      return {
          "status": "error",
          "error": f"Invalid chunk_hash format: {raw_item!r}",
      }
    if chash not in seen:
      seen.add(chash)
      deduped.append(chash)

  if len(deduped) > _MAX_BATCH_CHUNK_COUNT:
    return {
        "status": "error",
        "error": (
            f"Batch size ({len(deduped)}) exceeds maximum"
            f" {_MAX_BATCH_CHUNK_COUNT} chunks per call."
        ),
    }

  chunks_dir = resolve_viewer_cache_dir(explicit_cache_dir) / "chunks"
  want_gzip = requested_encoding == "gzip"
  packed_chunks: dict[str, dict[str, Any]] = {}
  missing_hashes: list[str] = []
  remaining_hashes: list[str] = []
  total_wire_bytes = 0

  for chash in deduped:
    chunk_path = chunks_dir / f"{chash}.glb"
    if not chunk_path.is_file():
      missing_hashes.append(chash)
      continue
    try:
      raw_size = chunk_path.stat().st_size
      if raw_size > _MAX_TOTAL_CHUNK_BYTES:
        remaining_hashes.append(chash)
        continue
      stream_path, actual_encoding, stream_bytes, raw_bytes = (
          _resolve_chunk_stream_path(chunk_path, chash, want_gzip=want_gzip)
      )
      if total_wire_bytes + stream_bytes > _MAX_BATCH_CHUNK_BYTES:
        remaining_hashes.append(chash)
        continue
      wire = stream_path.read_bytes()
    except OSError:
      remaining_hashes.append(chash)
      continue
    total_wire_bytes += len(wire)
    packed_chunks[chash] = {
        "data_base64": base64.b64encode(wire).decode("ascii"),
        "encoding": actual_encoding,
        "size_bytes": len(wire),
        "raw_bytes": raw_bytes,
    }

  structured = {
      "status": "ok",
      "batch": True,
      "chunks": packed_chunks,
      "missing_hashes": missing_hashes,
      "remaining_hashes": remaining_hashes,
      "total_wire_bytes": total_wire_bytes,
  }
  return {
      "status": "ok",
      "batch": True,
      "chunk_count": len(packed_chunks),
      "missing_count": len(missing_hashes),
      "remaining_count": len(remaining_hashes),
      "total_wire_bytes": total_wire_bytes,
      "_mcp_structured_content": structured,
  }


def _clear_step_compare_overlay(
    scene_id: str,
    *,
    explicit_cache_dir: str = "",
) -> bool:
  """Removes stale `compare_manifest.json` when opening without `compare_with`."""
  bundle_dir = _safe_bundle_dir(scene_id, explicit_cache_dir)
  if bundle_dir is None:
    return False
  cmp_target = _resolve_contained_path(
      bundle_dir, bundle_dir / "compare_manifest.json"
  )
  cmp_meta = _resolve_contained_path(
      bundle_dir, bundle_dir / "compare_cache_meta.json"
  )
  removed_any = False
  for stale_p in (cmp_target, cmp_meta):
    if stale_p is not None and stale_p.is_file():
      try:
        stale_p.unlink()
        removed_any = True
      except OSError:
        pass
  manifest_path = _resolve_contained_path(
      bundle_dir, bundle_dir / "manifest.json"
  )
  if manifest_path is not None and manifest_path.is_file():
    try:
      manifest_obj = json.loads(manifest_path.read_text(encoding="utf-8"))
      if isinstance(manifest_obj, dict):
        avail = list(manifest_obj.get("available_files") or ())
        if "compare_manifest.json" in avail:
          manifest_obj["available_files"] = [
              f for f in avail if f != "compare_manifest.json"
          ]
          _atomic_write_json(manifest_path, manifest_obj)
          removed_any = True
    except (OSError, ValueError):
      pass
  return removed_any


def _step_file_cache_fingerprint(abs_path: str) -> list[Any] | None:
  """Returns `[abs_path, mtime_ns, size]` for a STEP file, or None."""
  try:
    st = os.stat(abs_path)
  except OSError:
    return None
  return [abs_path, int(st.st_mtime_ns), int(st.st_size)]


def _compare_manifest_chunks_present(
    compare_manifest: Mapping[str, Any], chunks_dir: pathlib.Path
) -> bool:
  """Returns True when every chunk hash referenced in `compare_manifest` exists."""
  for key in ("added_nodes", "removed_nodes", "unchanged_nodes"):
    nodes = compare_manifest.get(key)
    if not isinstance(nodes, list):
      continue
    for node in nodes:
      if not isinstance(node, Mapping):
        continue
      ch = str(node.get("chunk_hash") or "").strip()
      if ch and (
          not _VALID_CHUNK_HASH_RE.match(ch)
          or not (chunks_dir / f"{ch}.glb").is_file()
      ):
        return False
  return True


def _ensure_compare_manifest_listed(bundle_dir: pathlib.Path) -> None:
  """Ensures `compare_manifest.json` appears in `manifest.json`'s file list."""
  manifest_path = _resolve_contained_path(
      bundle_dir, bundle_dir / "manifest.json"
  )
  if manifest_path is None or not manifest_path.is_file():
    return
  try:
    manifest_obj = json.loads(manifest_path.read_text(encoding="utf-8"))
    if isinstance(manifest_obj, dict):
      avail = list(manifest_obj.get("available_files") or ["manifest.json"])
      if "compare_manifest.json" not in avail:
        avail.append("compare_manifest.json")
        manifest_obj["available_files"] = avail
        _atomic_write_json(manifest_path, manifest_obj)
  except (OSError, ValueError):
    pass


_SIBLING_MESH_EXTS = (".stl", ".glb", ".3mf")


def _find_sibling_mesh_paths(step_path: str, *, limit: int = 5) -> list[str]:
  """Returns nearby `.stl`/`.glb`/`.3mf` meshes next to a `.step` file.

  Prioritizes exact stem matches (e.g., `part.step` -> `part.stl`) for
  preview-only hints when OpenCASCADE is missing, without mutating or
  substituting B-Rep diff targets.

  Args:
    step_path: Path to the target `.step`/`.stp` file.
    limit: Maximum number of sibling mesh paths to return.

  Returns:
    Deterministic list of resolved sibling mesh file paths.
  """
  raw = str(step_path or "").strip()
  if not raw or not raw.lower().endswith((".step", ".stp")):
    return []
  try:
    resolved = pathlib.Path(raw).expanduser().resolve()
    parent = resolved.parent
    if not parent.is_dir():
      return []
    stem_low = resolved.stem.lower()
    exact_matches: list[str] = []
    other_matches: list[str] = []
    for entry in sorted(parent.iterdir(), key=lambda p: p.name.lower()):
      if entry.suffix.lower() not in _SIBLING_MESH_EXTS:
        continue
      try:
        if not entry.is_file():
          continue
      except OSError:
        continue
      if entry.stem.lower() == stem_low:
        exact_matches.append(str(entry))
      else:
        other_matches.append(str(entry))
  except OSError:
    return []
  return (exact_matches + other_matches)[: max(0, int(limit))]


def _attach_step_compare_overlay(
    scene_id: str,
    before_step_path: str,
    after_step_path: str,
    *,
    explicit_cache_dir: str = "",
    force_rebuild: bool = False,
) -> dict[str, Any]:
  """Packs a 3-way B-Rep visual diff into `<cache_dir>/bundles/<scene_id>/`."""
  if _cad_visual_diff is None:
    return {
        "status": "error",
        "ok": False,
        "diff_verified": False,
        "parity_verified": False,
        "do_not_claim_parity": True,
        "error": "cad_checks.visual_diff module unavailable.",
    }
  if not _is_valid_scene_id(scene_id):
    return {
        "status": "error",
        "ok": False,
        "diff_verified": False,
        "parity_verified": False,
        "do_not_claim_parity": True,
        "error": f"Invalid scene_id {scene_id!r}.",
    }
  before_abs = os.path.abspath(os.path.expanduser(before_step_path.strip()))
  after_abs = os.path.abspath(os.path.expanduser(after_step_path.strip()))
  step_exts = (".step", ".stp")
  if not before_abs.lower().endswith(
      step_exts
  ) or not after_abs.lower().endswith(step_exts):
    return {
        "status": "error",
        "ok": False,
        "diff_verified": False,
        "parity_verified": False,
        "do_not_claim_parity": True,
        "error": (
            "`compare_with` requires both `path_or_demo` and `compare_with`"
            " to be local .step/.stp files."
        ),
    }

  cache_dir = resolve_viewer_cache_dir(explicit_cache_dir)
  chunks_dir = cache_dir / "chunks"
  bundle_dir = _safe_bundle_dir(scene_id, explicit_cache_dir)
  if bundle_dir is None:
    return {
        "status": "error",
        "ok": False,
        "diff_verified": False,
        "parity_verified": False,
        "do_not_claim_parity": True,
        "error": f"Bundle directory for scene_id {scene_id!r} escapes cache.",
    }
  cmp_manifest_path = _resolve_contained_path(
      bundle_dir, bundle_dir / "compare_manifest.json"
  )
  cmp_meta_path = _resolve_contained_path(
      bundle_dir, bundle_dir / "compare_cache_meta.json"
  )
  if cmp_manifest_path is None or cmp_meta_path is None:
    return {
        "status": "error",
        "ok": False,
        "diff_verified": False,
        "parity_verified": False,
        "do_not_claim_parity": True,
        "error": f"Compare cache path for scene_id {scene_id!r} escapes cache.",
    }
  before_fp = _step_file_cache_fingerprint(before_abs)
  after_fp = _step_file_cache_fingerprint(after_abs)
  if (
      not force_rebuild
      and before_fp is not None
      and after_fp is not None
      and cmp_manifest_path.is_file()
      and cmp_meta_path.is_file()
  ):
    try:
      cached_meta = json.loads(cmp_meta_path.read_text(encoding="utf-8"))
      cached_cmp = json.loads(cmp_manifest_path.read_text(encoding="utf-8"))
      if (
          isinstance(cached_meta, Mapping)
          and isinstance(cached_cmp, Mapping)
          and cached_meta.get("before") == before_fp
          and cached_meta.get("after") == after_fp
          and _compare_manifest_chunks_present(cached_cmp, chunks_dir)
      ):
        _ensure_compare_manifest_listed(bundle_dir)
        cached_has_diff = bool(cached_meta.get("has_diff", True))
        return {
            "status": "ok",
            "diff_verified": True,
            "parity_verified": not cached_has_diff,
            "has_diff": cached_has_diff,
            "added_volume_mm3": float(
                cached_cmp.get("added_volume_mm3") or 0.0
            ),
            "removed_volume_mm3": float(
                cached_cmp.get("removed_volume_mm3") or 0.0
            ),
            "unchanged_volume_mm3": float(
                cached_cmp.get("unchanged_volume_mm3") or 0.0
            ),
            "diff_summary": str(cached_cmp.get("diff_summary") or ""),
            "compare_manifest": dict(cached_cmp),
            "cache_hit": True,
        }
    except (OSError, ValueError, TypeError):
      pass

  diff_res = _cad_visual_diff.run_step_visual_diff(
      before_abs,
      after_abs,
      include_meshes=True,
      recenter=False,
  )
  if not diff_res.get("ok"):
    err_overlay: dict[str, Any] = {
        "status": str(diff_res.get("status") or "error"),
        "ok": False,
        "diff_verified": False,
        "parity_verified": False,
        "do_not_claim_parity": True,
        "error_code": str(diff_res.get("error_code") or "visual_diff_failed"),
        "error": str(diff_res.get("error") or "3D B-Rep visual diff failed."),
    }
    if diff_res.get("needs_setup"):
      err_overlay["needs_setup"] = True
    for opt_k in ("next_action", "remediation"):
      if diff_res.get(opt_k):
        err_overlay[opt_k] = str(diff_res[opt_k])
    return err_overlay

  chunks_dir.mkdir(parents=True, exist_ok=True)
  bundle_dir.mkdir(parents=True, exist_ok=True)

  def _put_chunk(glb_bytes: bytes) -> str:
    digest = hashlib.sha256(glb_bytes).hexdigest()[:24]
    target = chunks_dir / f"{digest}.glb"
    if not target.is_file():
      _atomic_write_bytes(target, glb_bytes)
    return digest

  compare_manifest = _cad_visual_diff.build_compare_manifest(
      diff_res,
      put_chunk=_put_chunk,
  )
  _atomic_write_json(cmp_manifest_path, compare_manifest)
  if before_fp is not None and after_fp is not None:
    _atomic_write_json(
        cmp_meta_path,
        {
            "before": before_fp,
            "after": after_fp,
            "has_diff": bool(diff_res.get("has_diff")),
        },
    )

  _ensure_compare_manifest_listed(bundle_dir)

  has_diff = bool(diff_res.get("has_diff"))
  return {
      "status": "ok",
      "diff_verified": True,
      "parity_verified": not has_diff,
      "has_diff": has_diff,
      "added_volume_mm3": diff_res.get("added_volume_mm3", 0.0),
      "removed_volume_mm3": diff_res.get("removed_volume_mm3", 0.0),
      "unchanged_volume_mm3": diff_res.get("unchanged_volume_mm3", 0.0),
      "diff_summary": str(diff_res.get("diff_summary") or ""),
      "compare_manifest": compare_manifest,
  }


def _resolve_freecad_cmd() -> str:
  """Returns a headless `freecadcmd` executable when available."""
  explicit = os.environ.get("GEMCAD_FREECAD_CMD", "").strip()
  if explicit and os.path.isfile(explicit):
    return explicit
  for cand in (
      os.path.expanduser("~/.local/bin/freecadcmd"),
      "/opt/FreeCAD/AppRun",
      "/opt/freecad/AppRun",
  ):
    if os.path.isfile(cand) and os.access(cand, os.X_OK):
      return cand
  for bin_name in ("freecadcmd", "FreeCADCmd"):
    hit = shutil.which(bin_name)
    if hit:
      return hit
  return ""


def _prepare_step_tessellation_stl(
    step_path: str,
    *,
    cache_subdir: str,
    explicit_cache_dir: str = "",
) -> tuple[pathlib.Path | None, pathlib.Path | None, bool]:
  """Resolves STEP path and content-addressed STL cache target."""
  try:
    resolved = pathlib.Path(step_path).expanduser().resolve()
    if not resolved.is_file():
      return None, None, False
    if resolved.suffix.lower() not in (".step", ".stp"):
      return None, None, False
    st = resolved.stat()
    cache_root = resolve_viewer_cache_dir(explicit_cache_dir) / cache_subdir
    cache_root.mkdir(parents=True, exist_ok=True)
  except (OSError, ValueError):
    return None, None, False
  digest = hashlib.sha256(
      f"{resolved}:{int(st.st_mtime_ns)}:{int(st.st_size)}".encode("utf-8")
  ).hexdigest()[:16]
  safe_stem = (
      re.sub(r"[^A-Za-z0-9_.-]", "_", resolved.stem).strip("._") or "part"
  )[:80]
  out_stl = cache_root / f"{safe_stem}_{digest}.stl"
  try:
    cached = out_stl.is_file() and out_stl.stat().st_size > 84
  except OSError:
    cached = False
  return resolved, out_stl, cached


def _run_step_tessellation_subprocess(
    build_cmd: Callable[[pathlib.Path], Sequence[str]],
    out_stl: pathlib.Path,
    *,
    timeout_s: float,
    env: Mapping[str, str] | None = None,
) -> str:
  """Runs a headless STEP-to-STL subprocess and atomically caches STL."""
  try:
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{out_stl.stem}.",
        suffix=".tmp.stl",
        dir=str(out_stl.parent),
    )
    os.close(fd)
  except OSError:
    return ""
  staging_stl = pathlib.Path(tmp_name)
  try:
    proc = subprocess.run(
        list(build_cmd(staging_stl)),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=timeout_s,
        env=env,
        check=False,
    )
    if (
        proc.returncode == 0
        and staging_stl.is_file()
        and staging_stl.stat().st_size > 84
    ):
      os.replace(staging_stl, out_stl)
      return str(out_stl)
  except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
    return ""
  finally:
    try:
      if staging_stl.exists():
        staging_stl.unlink()
    except OSError:
      pass
  return ""


def _tessellate_step_with_freecad(
    step_path: str,
    *,
    explicit_cache_dir: str = "",
    timeout_s: float = 45.0,
) -> str:
  """Tessellates a STEP file to a cached STL via FreeCAD when OCP is missing."""
  freecad_bin = _resolve_freecad_cmd()
  if not freecad_bin:
    return ""
  resolved, out_stl, cached = _prepare_step_tessellation_stl(
      step_path,
      cache_subdir="freecad_tess",
      explicit_cache_dir=explicit_cache_dir,
  )
  if resolved is None or out_stl is None:
    return ""
  if cached:
    return str(out_stl)

  with tempfile.TemporaryDirectory(prefix="gemcad_viewer_fc_") as tmp_dir:
    script_path = pathlib.Path(tmp_dir) / "step_to_stl.py"
    fc_env = os.environ.copy()
    fc_env.setdefault("QT_QPA_PLATFORM", "offscreen")

    def _build_freecad_cmd(target_stl: pathlib.Path) -> Sequence[str]:
      script_path.write_text(
          (
              "import FreeCAD, Part\n"
              f"shape = Part.read({str(resolved)!r})\n"
              "try:\n"
              "  import MeshPart\n"
              "  mesh = MeshPart.meshFromShape("
              "Shape=shape, LinearDeflection=0.1, AngularDeflection=0.35,"
              " Relative=False)\n"
              f"  mesh.write({str(target_stl)!r})\n"
              "except Exception:\n"
              f"  shape.exportStl({str(target_stl)!r})\n"
          ),
          encoding="utf-8",
      )
      return [freecad_bin, str(script_path)]

    return _run_step_tessellation_subprocess(
        _build_freecad_cmd,
        out_stl,
        timeout_s=timeout_s,
        env=fc_env,
    )


def _resolve_gmsh_cmd() -> str:
  """Returns a headless `gmsh` CLI executable when available."""
  explicit = os.environ.get("GEMCAD_GMSH_BIN", "").strip()
  if explicit and os.path.isfile(explicit) and os.access(explicit, os.X_OK):
    return explicit
  candidates = [
      os.path.expanduser("~/.local/bin/gmsh"),
      "/Applications/Gmsh.app/Contents/MacOS/gmsh",
  ]
  if os.name == "nt":
    for env_key in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)"):
      base = os.environ.get(env_key, "").strip()
      if not base:
        continue
      sub = (
          os.path.join(glob.escape(base), "Programs", "gmsh*", "gmsh.exe")
          if env_key == "LOCALAPPDATA"
          else os.path.join(glob.escape(base), "gmsh*", "gmsh.exe")
      )
      candidates.extend(sorted(glob.glob(sub), reverse=True))
    candidates.extend(
        sorted(glob.glob(r"C:\Program Files\gmsh*\gmsh.exe"), reverse=True)
    )
  for cand in candidates:
    if os.path.isfile(cand) and os.access(cand, os.X_OK):
      return cand
  return shutil.which("gmsh") or ""


def _tessellate_step_with_gmsh(
    step_path: str,
    *,
    explicit_cache_dir: str = "",
    timeout_s: float = 45.0,
) -> str:
  """Tessellates a STEP file to a cached STL via the isolated `gmsh` CLI."""
  gmsh_bin = _resolve_gmsh_cmd()
  if not gmsh_bin:
    return ""
  resolved, out_stl, cached = _prepare_step_tessellation_stl(
      step_path,
      cache_subdir="gmsh_tess",
      explicit_cache_dir=explicit_cache_dir,
  )
  if resolved is None or out_stl is None:
    return ""
  if cached:
    return str(out_stl)

  return _run_step_tessellation_subprocess(
      lambda target_stl: [
          gmsh_bin,
          "-nopopup",
          "-v",
          "0",
          str(resolved),
          "-2",
          "-format",
          "stl",
          "-o",
          str(target_stl),
      ],
      out_stl,
      timeout_s=timeout_s,
  )


def _parse_bool_arg(val: Any, *, default: bool = True) -> bool:
  """Parses a boolean tool argument cleanly (including string booleans)."""
  return _get_cad_viewer_module("session_core").parse_bool_arg(
      val, default=default
  )


def _normalize_viewer_format_token(path_or_demo: str) -> str:
  """Returns a closed-allowlist format token (`'demo'`, CAD ext, or `'other'`)."""
  raw = (path_or_demo or "").strip()
  if not raw:
    return ""
  if raw.startswith("demo:"):
    return "demo"
  demo_ids = {
      d["id"] for d in _get_cad_viewer_module("demo_fixtures").DEMO_CATALOG
  }
  if raw in demo_ids:
    return "demo"
  ext = _native_launch_suffix(pathlib.Path(raw))
  if ext and (
      ext in _NATIVE_LAUNCH_EXTENSIONS or ext in _SUPPORTED_VIEWER_FORMATS
  ):
    return ext
  return "other"


_STEP_OPEN_TOTAL_BUDGET_S = 600.0
_STEP_FALLBACK_MAX_TIMEOUT_S = 45.0
_STEP_FALLBACK_MIN_BUDGET_S = 5.0


def _build_open_response(
    engine: _ViewerEngine,
    conversation_id: str,
    *,
    path_or_demo: str,
    tab: str,
    tool_hint: str,
    force_rebuild: bool,
    compare_with: str,
    explicit_cache_dir: str,
    action_label: str = "open",
    record_step_history: bool = True,
    preserve_step_colors: bool = True,
) -> dict[str, Any]:
  """Executes an in-process scene open and builds the MCP App payload."""
  extract_t0 = _unbiased_working_clock_s()
  viewer_format = _normalize_viewer_format_token(path_or_demo)
  reply = engine.load_path(
      conversation_id,
      path_or_demo,
      tab=tab,
      tool_hint=tool_hint,
      force_rebuild=force_rebuild,
      preserve_step_colors=preserve_step_colors,
  )
  err_low_open = str(reply.get("error") or "").lower()
  if (
      reply.get("status") == "error"
      and path_or_demo.lower().endswith((".step", ".stp"))
      and (
          "no opencascade (ocp) python runtime was found" in err_low_open
          or "opencascade (ocp) extraction failed" in err_low_open
          or "opencascade (ocp) extraction timed out" in err_low_open
      )
  ):
    tess_via = ""
    tess_stl = ""
    remaining_fc_s = _STEP_OPEN_TOTAL_BUDGET_S - (
        _unbiased_working_clock_s() - extract_t0
    )
    if remaining_fc_s >= _STEP_FALLBACK_MIN_BUDGET_S:
      tess_stl = _tessellate_step_with_freecad(
          path_or_demo,
          explicit_cache_dir=explicit_cache_dir,
          timeout_s=min(_STEP_FALLBACK_MAX_TIMEOUT_S, remaining_fc_s),
      )
    if tess_stl:
      tess_via = "freecadcmd"
    else:
      remaining_gmsh_s = _STEP_OPEN_TOTAL_BUDGET_S - (
          _unbiased_working_clock_s() - extract_t0
      )
      if remaining_gmsh_s >= _STEP_FALLBACK_MIN_BUDGET_S:
        tess_stl = _tessellate_step_with_gmsh(
            path_or_demo,
            explicit_cache_dir=explicit_cache_dir,
            timeout_s=min(_STEP_FALLBACK_MAX_TIMEOUT_S, remaining_gmsh_s),
        )
        if tess_stl:
          tess_via = "gmsh"
    if tess_stl:
      retry_reply = engine.load_path(
          conversation_id,
          tess_stl,
          tab=tab,
          tool_hint=tool_hint,
          force_rebuild=force_rebuild,
      )
      if retry_reply.get("status") == "ok":
        retry_reply["tessellated_via"] = tess_via
        retry_reply["source_step_path"] = str(
            pathlib.Path(path_or_demo).expanduser().resolve()
        )
        if "opencascade (ocp) extraction timed out" in err_low_open:
          ocp_reason = "OpenCASCADE (OCP) extraction timed out"
        elif "opencascade (ocp) extraction failed" in err_low_open:
          ocp_reason = "OpenCASCADE (OCP) extraction failed"
        else:
          ocp_reason = "OpenCASCADE (OCP) Python runtime was unavailable"
        retry_reply.setdefault(
            "warning",
            f"{ocp_reason}; opened STEP via `{tess_via}` STL tessellation"
            " (single-mesh preview).",
        )
        reply = retry_reply

  is_ok = str(reply.get("status") or "") == "ok"
  if is_ok and reply.get("node_count") == 0 and reply.get("degraded_reasons"):
    reply.setdefault(
        "warning",
        "Loaded scene contains 0 3D nodes; inspect `degraded_reasons` or"
        " open the file in its native CAD application.",
    )
  elif reply.get("status") == "error":
    err_low = str(reply.get("error") or "").lower()
    if "no opencascade (ocp) python runtime was found" in err_low:
      reply["status"] = "needs_setup"
      reply["needs_setup"] = True
      reply["error_code"] = "occt_venv_missing"
      reply["next_action"] = (
          "gemcad_setup(adapter='opensource',"
          " install_missing_packages=True, skip_apt=True, core_only=True)"
      )
      sibling_meshes = _find_sibling_mesh_paths(path_or_demo)
      remediation_msg = (
          "Install the local OpenCASCADE (OCP) runtime with one zero-sudo"
          " call via `gemcad_setup(adapter='opensource',"
          " install_missing_packages=True, skip_apt=True, core_only=True)`,"
          " open the model in a connected desktop CAD session, or view an"
          " exported `.stl`/`.glb`/`.3mf` mesh."
      )
      if sibling_meshes:
        reply["sibling_mesh_candidates"] = sibling_meshes
        if (
            pathlib.Path(sibling_meshes[0]).stem.lower()
            == pathlib.Path(path_or_demo).stem.lower()
        ):
          remediation_msg += (
              f" Found sibling mesh {sibling_meshes[0]!r} in the same folder"
              " for preview-only viewing via"
              f" `gemcad_viewer_open(path_or_demo={sibling_meshes[0]!r})`"
              " (preview only; does NOT perform 3D B-Rep diffing)."
          )
      reply["remediation"] = remediation_msg
    else:
      reply.setdefault(
          "remediation",
          "Verify the file path and format, or open the file in a connected"
          " native CAD application.",
      )

  if compare_with and not is_ok:
    reply["diff_verified"] = False
    reply["parity_verified"] = False
    reply["do_not_claim_parity"] = True
    reply["compare_diff"] = {
        "status": str(reply.get("status") or "error"),
        "ok": False,
        "diff_verified": False,
        "parity_verified": False,
        "do_not_claim_parity": True,
        "before_path": compare_with,
        "after_path": path_or_demo,
        "error_code": str(reply.get("error_code") or "viewer_open_failed"),
        "error": (
            "Zero 3D B-Rep visual diff checks ran because opening"
            f" {path_or_demo!r} returned"
            f" {reply.get('error_code') or reply.get('status')!r}. Do NOT"
            " treat this as 'no differences found' or claim geometric parity."
        ),
    }

  extract_ms = round(
      max(0.01, (_unbiased_working_clock_s() - extract_t0) * 1000.0), 2
  )
  if viewer_format:
    reply.setdefault("viewer_format", viewer_format)
  reply.setdefault("extract_ms", extract_ms)
  if is_ok:
    reply["inline_viewer_rendered"] = True
    reply["mode"] = "unified_mcp_app"
    reply["action"] = action_label
    if "node_count" in reply:
      reply.setdefault("part_count", int(reply.get("node_count") or 0))

  scene_id = str(reply.get("scene_id") or "").strip()
  structured: dict[str, Any] = {
      "status": str(reply.get("status") or ""),
      "action": action_label,
      "conversation_id": str(
          reply.get("conversation_id") or conversation_id or "default"
      ),
      "scene_id": scene_id,
      "title": str(reply.get("title") or ""),
      "active_tab": str(reply.get("active_tab") or "3d"),
      "tabs": list(reply.get("tabs") or ()),
      "sessions": list(reply.get("sessions") or ()),
  }
  if reply.get("error"):
    structured["error"] = str(reply.get("error"))
  if reply.get("needs_setup") is not None:
    structured["needs_setup"] = bool(reply.get("needs_setup"))
  if reply.get("sibling_mesh_candidates"):
    structured["sibling_mesh_candidates"] = list(
        reply["sibling_mesh_candidates"]
    )
  for opt_key in ("error_code", "next_action"):
    if reply.get(opt_key):
      structured[opt_key] = str(reply.get(opt_key))
  if scene_id and is_ok:
    prev_step = ""
    resolved_step = ""
    if record_step_history and path_or_demo.lower().endswith((".step", ".stp")):
      resolved_step = str(pathlib.Path(path_or_demo).expanduser().resolve())
      conv_key = str(
          reply.get("conversation_id") or conversation_id or "default"
      )
      with _LAST_OPENED_STEP_LOCK:
        prev_step = _LAST_OPENED_STEP_BY_CONV.get(conv_key, "")
        _LAST_OPENED_STEP_BY_CONV[conv_key] = resolved_step
        while len(_LAST_OPENED_STEP_BY_CONV) > 256:
          _LAST_OPENED_STEP_BY_CONV.pop(next(iter(_LAST_OPENED_STEP_BY_CONV)))
    if compare_with:
      cmp_overlay = _attach_step_compare_overlay(
          scene_id,
          compare_with,
          path_or_demo,
          explicit_cache_dir=explicit_cache_dir,
          force_rebuild=force_rebuild,
      )
      if cmp_overlay.get("status") == "ok":
        cmp_has_diff = bool(cmp_overlay["has_diff"])
        reply["diff_verified"] = True
        reply["parity_verified"] = not cmp_has_diff
        reply["compare_diff"] = {
            "status": "ok",
            "diff_verified": True,
            "parity_verified": not cmp_has_diff,
            "has_diff": cmp_has_diff,
            "added_volume_mm3": cmp_overlay["added_volume_mm3"],
            "removed_volume_mm3": cmp_overlay["removed_volume_mm3"],
            "unchanged_volume_mm3": cmp_overlay["unchanged_volume_mm3"],
            "diff_summary": cmp_overlay["diff_summary"],
        }
      else:
        _clear_step_compare_overlay(
            scene_id, explicit_cache_dir=explicit_cache_dir
        )
        reply["diff_verified"] = False
        reply["parity_verified"] = False
        reply["do_not_claim_parity"] = True
        reply["compare_diff"] = cmp_overlay
        diff_warn = (
            "3D B-Rep visual diff did NOT run"
            f" ({cmp_overlay.get('error_code') or cmp_overlay.get('status')});"
            " do NOT treat the preview as 'no differences found' or claim"
            " geometric parity."
        )
        existing_warn = str(reply.get("warning") or "").strip()
        reply["warning"] = (
            f"{existing_warn} {diff_warn}" if existing_warn else diff_warn
        )
    else:
      _clear_step_compare_overlay(
          scene_id, explicit_cache_dir=explicit_cache_dir
      )
      if (
          resolved_step
          and prev_step
          and prev_step != resolved_step
          and os.path.isfile(prev_step)
      ):
        reply["compare_hint"] = (
            "To inspect exact 3D B-Rep changes vs the previous STEP opened"
            " in this session, call `gemcad_viewer_open(path_or_demo=..."
            f", compare_with={prev_step!r})`."
        )
    manifest = _read_cached_manifest(scene_id, explicit_cache_dir)
    if manifest is not None:
      structured["manifest"] = manifest
      _attach_chunk_sizes(manifest, structured, explicit_cache_dir)
    _attach_inline_bundles(
        scene_id,
        structured,
        explicit_cache_dir,
        budget_bytes=_MAX_INLINE_OPEN_STRUCTURED_BYTES,
    )
  for bool_key in ("diff_verified", "parity_verified", "do_not_claim_parity"):
    if bool_key in reply:
      structured[bool_key] = bool(reply[bool_key])
  reply["_mcp_structured_content"] = structured
  return reply


def _safe_workspace_file_basename(candidate: str) -> str:
  """Strips control chars and path separators to return a safe filename leaf."""
  cleaned = "".join(
      ch for ch in candidate if ord(ch) >= 32 and ord(ch) != 0x7F
  ).strip()
  leaf = cleaned.replace("\\", "/").rsplit("/", 1)[-1].strip()
  if leaf in ("", ".", ".."):
    return ""
  return leaf


def _workspace_file_too_large_error(
    resolved_name: str,
    *,
    size_bytes: int | None = None,
    preview_label: str = "workspace file preview",
) -> dict[str, Any]:
  """Builds a consistent >10 MiB error for base64/URI workspace preview tools."""
  if size_bytes is not None:
    size_mib = size_bytes / (1024.0 * 1024.0)
    size_note = f" ({size_mib:.1f} MiB)"
  else:
    size_note = ""
  payload: dict[str, Any] = {
      "status": "error",
      "error_code": "file_too_large",
      "max_bytes": PHASE1_FILE_VIEWER_MAX_BYTES,
      "error": (
          f"{resolved_name}{size_note} exceeds the 10 MiB limit for"
          f' {preview_label}. Ask the chat assistant to "open'
          f' {resolved_name} in CAD Viewport" to stream large files directly'
          " from disk."
      ),
      "next_action": "gemcad_viewer_open",
      "remediation": (
          "Files larger than 10 MiB exceed the inline base64 workspace preview"
          " limit. Call `gemcad_viewer_open(path_or_demo='<local_file_path>')`"
          " or `gemcad_viewer_file(file_path='<local_file_path>')` to open"
          " directly from disk with chunked streaming."
      ),
  }
  if size_bytes is not None:
    payload["size_bytes"] = size_bytes
  return payload


def _handle_load_file_blob(
    engine: _ViewerEngine,
    conversation_id: str,
    arguments: Mapping[str, Any],
    *,
    explicit_cache_dir: str = "",
) -> dict[str, Any]:
  """Extracts a workspace file blob (<= 10 MiB) into a cached viewer scene."""
  resolved_name = _safe_workspace_file_basename(
      str(arguments.get("name") or "")
  )
  ext = (
      pathlib.PurePosixPath(resolved_name.lower()).suffix
      if resolved_name
      else ""
  )
  if ext not in PHASE1_FILE_VIEWER_EXTENSIONS:
    return {
        "status": "error",
        "error_code": "unsupported_extension",
        "extension": ext,
        "allowed_extensions": list(WORKSPACE_FILE_VIEWER_EXTENSIONS),
        "error": (
            "`gemcad_viewer_load_file_blob` does not support"
            f" {ext or 'files without an extension'!r}."
        ),
    }

  raw_b64 = arguments.get("content_b64")
  if not isinstance(raw_b64, str) or not raw_b64:
    return {
        "status": "error",
        "error_code": "missing_file_content",
        "error": "Field 'content_b64' must be a non-empty base64 string.",
    }
  if len(raw_b64) > _MAX_RAW_FILE_BLOB_B64_CHARS:
    return _workspace_file_too_large_error(resolved_name)
  compact_b64 = "".join(raw_b64.split())
  if not compact_b64:
    return {
        "status": "error",
        "error_code": "missing_file_content",
        "error": "Field 'content_b64' must be a non-empty base64 string.",
    }
  if len(compact_b64) > _MAX_FILE_BLOB_B64_CHARS:
    return _workspace_file_too_large_error(resolved_name)
  try:
    raw_bytes = base64.b64decode(compact_b64, validate=True)
  except (ValueError, binascii.Error):
    return {
        "status": "error",
        "error_code": "invalid_base64",
        "error": "Field 'content_b64' must be valid base64-encoded bytes.",
    }
  if not raw_bytes:
    return {
        "status": "error",
        "error_code": "empty_file",
        "error": f"Workspace file {resolved_name} is empty.",
    }
  if len(raw_bytes) > PHASE1_FILE_VIEWER_MAX_BYTES:
    return _workspace_file_too_large_error(
        resolved_name, size_bytes=len(raw_bytes)
    )

  target_cid = (
      str(arguments.get("conversation_id") or "").strip()
      or conversation_id
      or "default"
  )
  cache_dir = resolve_viewer_cache_dir(explicit_cache_dir)
  cache_dir.mkdir(parents=True, exist_ok=True)
  blob_hash = hashlib.sha256(raw_bytes).hexdigest()[:16]
  safe_stem = (
      _SAFE_BLOB_STEM_RE.sub(
          "_", pathlib.PurePosixPath(resolved_name).stem
      ).strip("._")[:80]
      or f"workspace_{blob_hash}"
  )
  safe_disk_name = f"{safe_stem}{ext}"

  with tempfile.TemporaryDirectory(
      prefix="gemcad_blob_", dir=str(cache_dir)
  ) as tmp_dir:
    tmp_file = pathlib.Path(tmp_dir) / safe_disk_name
    tmp_file.write_bytes(raw_bytes)
    reply = _build_open_response(
        engine,
        target_cid,
        path_or_demo=str(tmp_file),
        tab="",
        tool_hint="",
        force_rebuild=False,
        compare_with="",
        explicit_cache_dir=explicit_cache_dir,
        action_label="file_blob",
        record_step_history=False,
    )
    # Scrub ephemeral staging path from any error string before returning.
    if reply.get("error"):
      tmp_dir_resolved = str(pathlib.Path(tmp_dir).resolve())
      tmp_file_resolved = str(tmp_file.resolve())
      scrubbed_err = (
          str(reply["error"])
          .replace(str(tmp_file), resolved_name)
          .replace(tmp_file_resolved, resolved_name)
          .replace(str(tmp_dir), "<workspace>")
          .replace(tmp_dir_resolved, "<workspace>")
          .replace(safe_disk_name, resolved_name)
      )
      reply["error"] = scrubbed_err
      structured_err = reply.get("_mcp_structured_content")
      if isinstance(structured_err, dict) and structured_err.get("error"):
        structured_err["error"] = scrubbed_err

    scene_id = str(reply.get("scene_id") or "").strip()
    if reply.get("status") == "ok" and scene_id:
      scrubbed_manifest, sessions = engine.sanitize_blob_scene(
          target_cid,
          scene_id,
          display_title=resolved_name,
      )
      reply["title"] = resolved_name
      reply["sessions"] = sessions
      structured = reply.get("_mcp_structured_content")
      if isinstance(structured, dict):
        structured["title"] = resolved_name
        structured["sessions"] = sessions
        if scrubbed_manifest is not None:
          structured["manifest"] = scrubbed_manifest
  return reply


def handle_viewer_tool(
    tool_name: str,
    conversation_id: str,
    arguments: Mapping[str, Any],
    *,
    explicit_cache_dir: str = "",
) -> dict[str, Any]:
  """Dispatches a `gemcad_viewer_*` MCP tool call to the unified viewer engine."""
  engine = _get_viewer_engine(explicit_cache_dir)

  if tool_name == "gemcad_viewer_open":
    path_or_demo = str(
        arguments.get("path_or_demo")
        or arguments.get("file_path")
        or arguments.get("step_path")
        or arguments.get("path")
        or ""
    ).strip()
    compare_with = str(
        arguments.get("compare_with")
        or arguments.get("baseline_step_path")
        or arguments.get("baseline_path")
        or arguments.get("baseline_step")
        or ""
    ).strip()
    return _build_open_response(
        engine,
        conversation_id,
        path_or_demo=path_or_demo,
        tab=str(arguments.get("tab") or "").strip(),
        tool_hint=str(arguments.get("tool_hint") or "").strip(),
        force_rebuild=bool(arguments.get("force_rebuild", False)),
        compare_with=compare_with,
        explicit_cache_dir=explicit_cache_dir,
        action_label="open",
        preserve_step_colors=_parse_bool_arg(
            arguments.get("preserve_step_colors"), default=True
        ),
    )

  if tool_name == "gemcad_viewer_open_file":
    raw_file = arguments.get("file")
    if not isinstance(raw_file, Mapping):
      return {
          "status": "error",
          "error_code": "missing_file_descriptor",
          "error": "Field 'file' must be an object with 'resourceUri'.",
      }
    resource_uri = str(
        raw_file.get("resourceUri") or raw_file.get("resource_uri") or ""
    ).strip()
    parsed_uri = urllib.parse.urlsplit(resource_uri)
    uri_segments = [
        urllib.parse.unquote(seg) for seg in parsed_uri.path.split("/") if seg
    ]
    if (
        not resource_uri
        or any(ch <= " " or ord(ch) == 0x7F for ch in resource_uri)
        or parsed_uri.scheme != "antigravity-file"
        or not parsed_uri.netloc
        or not uri_segments
        or any(seg in (".", "..") for seg in uri_segments)
        or bool(parsed_uri.query)
        or bool(parsed_uri.fragment)
    ):
      return {
          "status": "error",
          "error_code": "invalid_resource_uri",
          "error": (
              "Field 'file.resourceUri' must be a valid"
              " 'antigravity-file://<token>/<name>' URI without query,"
              " fragment, whitespace, or control characters."
          ),
      }

    raw_name = _safe_workspace_file_basename(str(raw_file.get("name") or ""))
    derived_name = _safe_workspace_file_basename(
        urllib.parse.unquote(parsed_uri.path.rsplit("/", 1)[-1])
    )
    raw_ext = pathlib.PurePosixPath(raw_name.lower()).suffix if raw_name else ""
    derived_ext = (
        pathlib.PurePosixPath(derived_name.lower()).suffix
        if derived_name
        else ""
    )
    if (
        (derived_ext and derived_ext not in PHASE1_FILE_VIEWER_EXTENSIONS)
        or (raw_ext and raw_ext not in PHASE1_FILE_VIEWER_EXTENSIONS)
        or (raw_ext and derived_ext and raw_ext != derived_ext)
    ):
      bad_ext = (
          derived_ext
          if derived_ext and derived_ext not in PHASE1_FILE_VIEWER_EXTENSIONS
          else (raw_ext or derived_ext)
      )
      return {
          "status": "error",
          "error_code": "unsupported_extension",
          "extension": bad_ext,
          "allowed_extensions": list(WORKSPACE_FILE_VIEWER_EXTENSIONS),
          "error": (
              "`gemcad_viewer_open_file` does not support"
              f" name={raw_name or derived_name!r}, uri={derived_name!r}."
          ),
      }
    ext = derived_ext or raw_ext
    if ext not in PHASE1_FILE_VIEWER_EXTENSIONS:
      return {
          "status": "error",
          "error_code": "unsupported_extension",
          "extension": ext,
          "allowed_extensions": list(WORKSPACE_FILE_VIEWER_EXTENSIONS),
          "error": (
              "`gemcad_viewer_open_file` does not support"
              f" {ext or 'files without an extension'!r}."
          ),
      }
    raw_size = raw_file.get("sizeBytes")
    if raw_size is not None:
      if (
          isinstance(raw_size, bool)
          or not isinstance(raw_size, int)
          or raw_size < 0
      ):
        return {
            "status": "error",
            "error_code": "invalid_file_size",
            "error": (
                "Field 'file.sizeBytes' must be a non-negative integer when"
                " provided."
            ),
        }
      if raw_size > PHASE1_FILE_VIEWER_MAX_BYTES:
        return _workspace_file_too_large_error(
            raw_name or derived_name or resource_uri,
            size_bytes=raw_size,
            preview_label="direct workspace file preview",
        )
    resolved_name = raw_name or derived_name or f"model{ext}"
    render_mode = (
        "direct_mesh"
        if ext in DIRECT_MESH_FILE_VIEWER_EXTENSIONS
        else "extract_blob"
    )
    file_descriptor = {
        "name": resolved_name,
        "resourceUri": resource_uri,
        "extension": ext,
        "render_mode": render_mode,
    }
    structured = {
        "status": "ok",
        "action": "file_resource",
        "title": resolved_name,
        "file": file_descriptor,
    }
    return {
        "status": "ok",
        "mode": "unified_mcp_app",
        "action": "file_resource",
        "viewer_format": ext,
        "title": resolved_name,
        "file": dict(file_descriptor),
        "_mcp_structured_content": structured,
    }

  if tool_name == "gemcad_viewer_load_file_blob":
    return _handle_load_file_blob(
        engine,
        conversation_id,
        arguments,
        explicit_cache_dir=explicit_cache_dir,
    )

  if tool_name == "gemcad_viewer_file":
    raw_file = str(arguments.get("file_path") or "").strip()
    if not raw_file:
      return {
          "status": "error",
          "error_code": "missing_file_path",
          "error": "Field 'file_path' is required.",
      }
    fpath = pathlib.Path(raw_file).expanduser()
    ext = fpath.suffix.lower()
    if ext not in PHASE1_FILE_VIEWER_EXTENSIONS:
      return {
          "status": "error",
          "error_code": "unsupported_extension",
          "extension": ext,
          "allowed_extensions": list(WORKSPACE_FILE_VIEWER_EXTENSIONS),
          "error": (
              "`gemcad_viewer_file` does not support"
              f" {ext or 'files without an extension'!r}. Use"
              " `gemcad_viewer_open` for native commercial CAD files."
          ),
      }
    if not fpath.is_file():
      return {
          "status": "error",
          "error_code": "file_not_found",
          "file_path": str(fpath),
          "error": f"File not found: {fpath}",
      }
    try:
      file_size = fpath.stat().st_size
    except OSError as err:
      return {
          "status": "error",
          "error_code": "stat_failed",
          "error": f"Failed to inspect file {fpath}: {err}",
      }
    resp = _build_open_response(
        engine,
        conversation_id,
        path_or_demo=str(fpath.resolve()),
        tab="",
        tool_hint="",
        force_rebuild=bool(arguments.get("force_rebuild", False)),
        compare_with="",
        explicit_cache_dir=explicit_cache_dir,
        action_label="file",
    )
    if file_size > PHASE1_FILE_VIEWER_MAX_BYTES and resp.get("status") == "ok":
      resp["large_file_streamed"] = True
      resp["size_bytes"] = file_size
    return resp

  if tool_name == "gemcad_viewer_panel":
    req_scene_id = str(arguments.get("scene_id") or "")
    req_tab = str(arguments.get("tab") or "").strip()
    snap = engine.list_sessions(conversation_id, activate_scene_id=req_scene_id)
    if snap.get("status") != "ok":
      return snap
    active_scene_id = str(snap.get("active_scene_id") or "")
    active_tab = req_tab or str(snap.get("active_tab") or "3d")
    structured: dict[str, Any] = {
        "status": "ok",
        "action": "panel",
        "conversation_id": str(snap["conversation_id"]),
        "scene_id": active_scene_id,
        "active_tab": active_tab,
        "sessions": list(snap["sessions"]),
        "available_demos": list(snap["available_demos"]),
    }
    if active_scene_id:
      manifest = _read_cached_manifest(active_scene_id, explicit_cache_dir)
      if manifest is not None:
        structured["manifest"] = manifest
        structured["title"] = str(manifest.get("title") or active_scene_id)
        structured["tabs"] = list(manifest.get("tabs") or ())
        _attach_chunk_sizes(manifest, structured, explicit_cache_dir)
      _attach_inline_bundles(
          active_scene_id,
          structured,
          explicit_cache_dir,
          budget_bytes=_MAX_INLINE_OPEN_STRUCTURED_BYTES,
      )
    return {
        "status": "ok",
        "mode": "unified_mcp_app",
        "action": "panel",
        "conversation_id": str(snap["conversation_id"]),
        "scene_id": active_scene_id,
        "active_tab": active_tab,
        "sessions": list(snap["sessions"]),
        "available_demos": list(snap["available_demos"]),
        "_mcp_structured_content": structured,
    }

  if tool_name == "gemcad_viewer_inline_scene":
    scene_id = str(arguments.get("scene_id") or "")
    bundle_file = str(arguments.get("bundle_file") or "").strip()
    if bundle_file:
      return _read_single_inline_bundle_file(
          scene_id,
          bundle_file,
          explicit_cache_dir=explicit_cache_dir,
      )
    if scene_id and not _is_valid_scene_id(scene_id):
      return {
          "status": "error",
          "error_code": "invalid_scene_id",
          "error": f"Invalid scene_id format: {scene_id!r}",
          "scene_id": scene_id,
      }
    target_cid = (
        str(arguments.get("conversation_id") or "").strip()
        or conversation_id
        or "default"
    )
    manifest = None
    if scene_id:
      manifest = _read_cached_manifest(
          scene_id,
          explicit_cache_dir,
          max_bytes=_MAX_INLINE_SCENE_STRUCTURED_BYTES,
      )
    if manifest is None:
      manifest_path = None
      if scene_id:
        manifest_path = _cached_bundle_path(
            scene_id, "manifest.json", explicit_cache_dir
        )
      if manifest_path is not None and manifest_path.is_file():
        try:
          manifest_size = manifest_path.stat().st_size
        except OSError:
          manifest_size = 0
        if manifest_size > _MAX_INLINE_SCENE_STRUCTURED_BYTES:
          return {
              "status": "error",
              "error_code": "exceeds_inline_limit",
              "error": (
                  f"Scene manifest for scene_id={scene_id!r} ({manifest_size}"
                  " bytes) exceeds"
                  f" {_MAX_INLINE_SCENE_STRUCTURED_BYTES // (1024 * 1024)} MiB"
                  f" inline limit. Open {OPEN_IN_AUXPANE_MARKDOWN} instead."
              ),
              "scene_id": scene_id,
              "size_bytes": manifest_size,
              "max_inline_bytes": _MAX_INLINE_SCENE_STRUCTURED_BYTES,
              "open_in_auxpane_markdown": OPEN_IN_AUXPANE_MARKDOWN,
          }
      return {
          "status": "error",
          "error_code": "scene_not_found",
          "error": (
              f"Scene manifest not found in cache for scene_id={scene_id!r}"
          ),
          "scene_id": scene_id,
      }
    sessions_snap = engine.list_sessions(target_cid)
    structured = {
        "status": "ok",
        "scene_id": scene_id,
        "conversation_id": target_cid,
        "manifest": manifest,
        "sessions": list(sessions_snap["sessions"]),
    }
    _attach_chunk_sizes(manifest, structured, explicit_cache_dir)
    _attach_inline_bundles(
        scene_id,
        structured,
        explicit_cache_dir,
        budget_bytes=_MAX_INLINE_SCENE_STRUCTURED_BYTES,
    )
    return {
        "status": "ok",
        "scene_id": scene_id,
        "node_count": len(manifest.get("nodes") or ()),
        "_mcp_structured_content": structured,
    }

  if tool_name == "gemcad_viewer_fetch_chunk":
    if arguments.get("chunk_hashes") is not None:
      return _read_cached_chunks_batch_base64(
          arguments.get("chunk_hashes"),
          explicit_cache_dir=explicit_cache_dir,
          encoding=arguments.get("encoding"),
      )
    return _read_cached_chunk_base64(
        str(arguments.get("chunk_hash") or ""),
        explicit_cache_dir=explicit_cache_dir,
        offset_bytes=arguments.get("offset_bytes"),
        length_bytes=arguments.get("length_bytes"),
        encoding=arguments.get("encoding"),
    )

  if tool_name == "gemcad_viewer_record_pick":
    target_cid = (
        str(arguments.get("conversation_id") or "").strip()
        or conversation_id
        or "default"
    )
    return engine.record_pick(target_cid, arguments)

  if tool_name == "gemcad_viewer_list_sessions":
    target_cid = (
        str(arguments.get("conversation_id") or "").strip()
        or conversation_id
        or "default"
    )
    snap = engine.list_sessions(
        target_cid,
        activate_scene_id=str(arguments.get("activate_scene_id") or ""),
        close_scene_id=str(arguments.get("close_scene_id") or "").strip(),
    )
    if snap.get("status") != "ok":
      return snap
    return {**snap, "_mcp_structured_content": dict(snap)}

  if tool_name == "gemcad_viewer_store_capture":
    target_cid = (
        str(arguments.get("conversation_id") or "").strip()
        or conversation_id
        or "default"
    )
    raw_w = arguments.get("width", 0)
    raw_h = arguments.get("height", 0)
    width = (
        int(raw_w)
        if isinstance(raw_w, (int, float)) and not isinstance(raw_w, bool)
        else 0
    )
    height = (
        int(raw_h)
        if isinstance(raw_h, (int, float)) and not isinstance(raw_h, bool)
        else 0
    )
    return engine.store_capture(
        target_cid,
        scene_id=str(arguments.get("scene_id") or ""),
        png_base64=str(arguments.get("png_base64") or ""),
        tab=str(arguments.get("tab") or ""),
        width=width,
        height=height,
        filename=str(arguments.get("filename") or ""),
        save_to_downloads=bool(arguments.get("save_to_downloads", False)),
    )

  if tool_name == "gemcad_viewer_open_native":
    target_cid = (
        str(arguments.get("conversation_id") or "").strip()
        or conversation_id
        or "default"
    )
    return engine.open_native(target_cid, arguments)

  if tool_name == "gemcad_viewer_control":
    raw_calls = arguments.get("calls")
    if isinstance(raw_calls, (str, bytes)) or not isinstance(
        raw_calls, Sequence
    ):
      return {
          "status": "error",
          "error": "Field 'calls' must be a list of viewport command objects.",
      }
    return engine.record_control(conversation_id, raw_calls)

  if tool_name == "gemcad_viewer_inspect":
    opts = arguments.get("options")
    raw_include_picks = arguments.get("include_picked_points")
    include_picked_points = (
        True if raw_include_picks is None else bool(raw_include_picks)
    )
    return engine.inspect_session(
        conversation_id,
        query=str(arguments.get("query") or "summary").strip() or "summary",
        options=dict(opts) if isinstance(opts, Mapping) else None,
        include_picked_points=include_picked_points,
    )

  if tool_name == "gemcad_viewer_capture":
    return engine.capture_session(conversation_id, arguments)

  if tool_name == "gemcad_viewer_status":
    req_cid = str(arguments.get("conversation_id") or "").strip()
    return engine.status_snapshot(conversation_id=req_cid)

  return {"status": "error", "error": f"Unknown viewer tool: {tool_name}"}
