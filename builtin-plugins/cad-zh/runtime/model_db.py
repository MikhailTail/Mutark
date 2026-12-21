"""Shared relational SQLite model index for GemCAD MCAD and ECAD suites.

Provides a thin, read-only SQL inspection layer (`gemcad_query_model_db`)
backed by per-conversation, per-adapter SQLite snapshots stored in owner-only
(`0700`) local scratch directories (never inside CitC).

Key design invariants:
  - Multi-tool by default: a single conversation can index models across NX,
    SolidWorks, Creo, Onshape, Autodesk, Open-Source/STEP, Allegro, and KiCad
    simultaneously without cross-tool interference or single-tool bias.
  - Lossless vendor richness: every canonical table includes `extra_json` and
    every `.db` includes `native_metadata`, so tool-specific audits (e.g.
    SolidWorks bore continuity, NX JournalIdentifiers/PartUnits, Onshape
    microversionId/featureStates, Creo FeatTypeName, Allegro stackup) are
    preserved alongside normalized cross-app SQL columns.
  - Large-assembly safety: Tier-1 metadata (`components`, `bodies`, `features`,
    `parameters`, `mates_constraints`) stays fast; Tier-2 B-Rep `faces` and
    3D `bbox_rtree` are auto-populated only up to `MAX_AUTO_FACES` (2,000) or
    when scoped to a `component_filter`. Lightweight/partial PDM components
    are recorded with explicit `load_state` without forcing downloads.
  - Fail-closed read-only SQL: queries open SQLite via `mode=ro`, set
    `PRAGMA query_only = ON`, install an authorizer blocking writes/DDL/ATTACH,
    and enforce strict row, byte, and wall-clock query deadline caps.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, MutableMapping, Sequence
import contextlib
import dataclasses
import hashlib
import json
import logging
import math
import os
import pathlib
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
from typing import Any
import uuid

import registry
import script_loader
from cad_checks import brep_features
from cad_checks import change_footprint
from cad_checks import occt_cache
from cad_checks import occt_env

MAX_AUTO_FACES = 2000
MAX_EXPLICIT_FACES = 12000
MAX_BATCH_QUERIES = 12
DEFAULT_QUERY_MAX_ROWS = 200
HARD_QUERY_MAX_ROWS = 500
DEFAULT_QUERY_MAX_BYTES = 32768
HARD_QUERY_MAX_BYTES = 131072
DEFAULT_QUERY_TIMEOUT_S = 5.0
HARD_QUERY_TIMEOUT_S = 30.0
_MIN_QUERY_TIMEOUT_S = 0.01
_SQLITE_PROGRESS_HANDLER_OPS = 1000
_SQLITE_INTERRUPT_CODE = getattr(sqlite3, "SQLITE_INTERRUPT", 9)
DEFAULT_STEP_EXTRACT_TIMEOUT_S = 45.0
DEFAULT_STEP_SYNC_WAIT_S = 45.0
DEFAULT_STEP_BG_MIN_TIMEOUT_S = 300.0
MAX_STEP_BG_TIMEOUT_S = 600.0
_STEP_JOB_COMPLETED_TTL_S = 600.0
_STEP_JOB_COMPLETED_MAX_ENTRIES = 16
_STEP_JOB_POLL_WAIT_S = 10.0
_STEP_ISO_SCAN_MAX_BYTES = 32 * 1024 * 1024
_STEP_ISO_SCAN_MAX_S = 0.45
_SLEEP_WAKE_GAP_THRESHOLD_S = 15.0


def _unbiased_working_clock_s() -> float:
  """Returns awake-only monotonic seconds (excluding Windows sleep/hibernate)."""
  if os.name == "nt":
    try:
      import ctypes  # pylint: disable=g-import-not-at-top

      ticks = ctypes.c_uint64(0)
      if ctypes.windll.kernel32.QueryUnbiasedInterruptTime(  # type: ignore[attr-defined]
          ctypes.byref(ticks)
      ):
        return float(ticks.value) / 10_000_000.0
    except (AttributeError, OSError):
      pass
  return time.monotonic()


_STEP_ISO_SCAN_MAX_NAMES = 60
_STEP_ISO_SCAN_MAX_NAME_CHARS = 160
_STEP_ISO_SCAN_CHUNK_BYTES = 1024 * 1024
_STEP_ISO_SCAN_OVERLAP_BYTES = 1024
_ISO_CTRL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]+")
_STEP_SNAPSHOT_CACHE_SCHEMA_VERSION = 2
_STEP_SNAPSHOT_CACHE_MAX_ENTRIES = 64
_STEP_SNAPSHOT_CACHE_MAX_BYTES = 256 * 1024 * 1024
_STEP_SNAPSHOT_CACHE_TLS = threading.local()
_orig_subprocess_run = subprocess.run

_SAFE_SEGMENT_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_RTREE_QUERY_HINT_RE = re.compile(r"\b(bbox_rtree|bbox_index)\b", re.IGNORECASE)
_NUM_RE = re.compile(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")
_ISO_PRODUCT_RE = re.compile(
    rb"\bPRODUCT\s*\(\s*'((?:''|[^'])*)'\s*,\s*'((?:''|[^'])*)'",
    re.IGNORECASE,
)
_ISO_NAUO_RE = re.compile(
    rb"\bNEXT_ASSEMBLY_USAGE_OCCURRENCE\s*\(\s*'((?:''|[^'])*)'\s*,\s*'((?:''|[^'])*)'",
    re.IGNORECASE,
)
_ISO_GENERIC_NAMES: frozenset[str] = frozenset({
    "",
    "COMPOUND",
    "SOLID",
    "NONE",
    "OPEN CASCADE STEP TRANSLATOR",
})

# SQLite authorizer action codes permitted for read-only queries.
_ALLOWED_SQLITE_ACTIONS: frozenset[int] = frozenset(
    code
    for code in (
        getattr(sqlite3, "SQLITE_SELECT", -1),
        getattr(sqlite3, "SQLITE_READ", -1),
        getattr(sqlite3, "SQLITE_FUNCTION", -1),
        getattr(sqlite3, "SQLITE_RECURSIVE", -1),
    )
    if code >= 0
)

# Tool names that mutate active CAD/ECAD state (mark snapshot dirty lazily).
MUTATING_TOOL_NAMES: frozenset[str] = frozenset({
    "nx_new_or_open_document",
    "nx_attach_or_open_project",
    "nx_execute_nxopen_python",
    "nx_execute_nxopen_journal",
    "nx_set_and_verify_material",
    "nx_optimize_expressions",
    "sw_new_or_open_document",
    "sw_attach_or_open_project",
    "sw_execute_cad_python",
    "sw_set_and_verify_material",
    "sw_optimize_parameters",
    "creo_new_or_open_document",
    "creo_attach_or_open_project",
    "creo_execute_cad_python",
    "creo_set_and_verify_material",
    "creo_optimize_parameters",
    "onshape_create_or_open_document",
    "onshape_manage_variables",
    "onshape_create_native_features",
    "onshape_eval_or_edit_featurescript",
    "onshape_set_material_and_metadata",
    "onshape_assembly_inspect_and_edit",
    "onshape_import_cad",
    "autodesk_new_or_open_document",
    "autodesk_attach_or_open_project",
    "autodesk_execute_fusion_mcp",
    "autodesk_execute_inventor_com",
    "autodesk_execute_autocad_script",
    "autodesk_optimize_parameters",
    "catia_attach_or_open_project",
    "catia_execute_automation",
    "allegro_new_or_open_board",
    "allegro_attach_or_open_board",
    "allegro_execute_skill",
    "allegro_place_and_route_primitives",
    "cadquery_or_build123d_execute",
    "freecad_execute_python",
    "openscad_build_and_render",
    "kicad_pcb_and_drc",
    "solidcraft_execute",
    "blender_mcp_execute",
    "altium_live_command",
})

CANONICAL_DDL_SUMMARY = """-- MCAD tables (all geometry normalized to mm; native fields preserved in extra_json)
meta(doc_key, adapter, doc_path, doc_type, domain, units, coord_frame, revision, source_fingerprint, detail_level, is_dirty, extracted_at, partial_load_count)
native_metadata(key, value_json)
components(comp_id, parent_id, name, native_id, part_path, suppressed, load_state, coord_frame, transform_4x4_json, min_x, min_y, min_z, max_x, max_y, max_z, dx_mm, dy_mm, dz_mm, mass_g, volume_mm3, material, extra_json)
bodies(body_id, comp_id, name, native_id, is_solid, coord_frame, volume_mm3, area_mm2, mass_g, centroid_x, centroid_y, centroid_z, min_x, min_y, min_z, max_x, max_y, max_z, dx_mm, dy_mm, dz_mm, face_count, edge_count, extra_json)
features(feat_id, comp_id, order_idx, name, native_id, feat_type, suppressed, error_status, parent_ids_json, origin_x, origin_y, origin_z, dir_x, dir_y, dir_z, min_x, min_y, min_z, max_x, max_y, max_z, extra_json)
parameters(param_id, comp_id, feat_id, name, formula_rhs, value_num, value_text, units, native_units, is_driven, owner_type, extra_json)
faces(face_id, body_id, comp_id, native_id, surf_type, coord_frame, area_mm2, origin_x, origin_y, origin_z, axis_x, axis_y, axis_z, radius_mm, diameter_mm, min_x, min_y, min_z, max_x, max_y, max_z, extra_json)
mates_constraints(mate_id, asm_comp_id, name, native_id, mate_type, comp_a, comp_b, status, value_num, units, extra_json)
bbox_index(rowid, entity_type, entity_id, min_x, max_x, min_y, max_y, min_z, max_z)
bbox_rtree(id, min_x, max_x, min_y, max_y, min_z, max_z)  -- broad-phase AABB only; join id = bbox_index.rowid
-- ECAD tables (Allegro / KiCad / Altium)
ecad_layers(layer_id, name, layer_type, order_idx, thickness_mm, material, dielectric_const, extra_json)
ecad_components(refdes, footprint, part_name, layer, x_mm, y_mm, rotation_deg, min_x, min_y, max_x, max_y, pin_count, extra_json)
ecad_nets(net_id, name, pin_count, cline_count, via_count, unrouted_count, extra_json)
ecad_drcs(drc_id, drc_type, severity, layer, net_a, net_b, x_mm, y_mm, actual_mm, required_mm, description, extra_json)"""


def _parse_canonical_table_columns(
    ddl_summary: str,
) -> dict[str, tuple[str, ...]]:
  """Extracts `{table_name: (col1, col2, ...)}` from `CANONICAL_DDL_SUMMARY`."""
  table_cols: dict[str, tuple[str, ...]] = {}
  for line in ddl_summary.splitlines():
    stripped = line.strip()
    if not stripped or stripped.startswith("--") or "(" not in stripped:
      continue
    tbl_name, rest = stripped.split("(", 1)
    cols_part = rest.split(")", 1)[0]
    cols = tuple(c.strip() for c in cols_part.split(",") if c.strip())
    if tbl_name.strip() and cols:
      table_cols[tbl_name.strip()] = cols
  return table_cols


_CANONICAL_TABLE_COLUMNS: dict[str, tuple[str, ...]] = (
    _parse_canonical_table_columns(CANONICAL_DDL_SUMMARY)
)
_TABLE_IDENT_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\b")
_FACES_ALIAS_ERR_RE = re.compile(
    r"(?::\s*|\.)(?:[nc][xyz]\b|(?:normal|centroid)_[A-Za-z0-9_]*)"
)


def _is_sqlite_interrupted_error(exc: sqlite3.DatabaseError) -> bool:
  """Returns True when `exc` represents SQLite `SQLITE_INTERRUPT`."""
  if not isinstance(exc, sqlite3.OperationalError):
    return False
  err_code = getattr(exc, "sqlite_errorcode", None)
  if err_code is not None:
    return (err_code & 0xFF) == _SQLITE_INTERRUPT_CODE
  return str(exc).strip().lower() == "interrupted"


def _build_sql_error_details(
    exc: sqlite3.DatabaseError,
    query_str: str,
    *,
    domain: str = "",
    timed_out: bool = False,
    timeout_s: float | None = None,
) -> dict[str, Any]:
  """Builds structured SQL error details for timeout, auth, or schema errors.

  Args:
    exc: SQLite database error raised during execution.
    query_str: SQL query string that failed.
    domain: Optional domain hint (`"mcad"` or `"ecad"`) for schema hints.
    timed_out: True if the query deadline progress handler triggered an abort.
    timeout_s: Effective query deadline in seconds. When `None`, the timeout
      error text refers to the `"configured"` deadline and omits `"timeout_s"`.

  Returns:
    JSON-serializable error payload dict with `status`, `ok`, `error_code`,
    `error`, and error-specific remediation or `table_columns` hints.
  """
  if timed_out and _is_sqlite_interrupted_error(exc):
    limit_desc = f"{timeout_s:g}s" if timeout_s is not None else "configured"
    timeout_out: dict[str, Any] = {
        "status": "error",
        "ok": False,
        "error_code": "sql_query_timeout",
        "error": (
            f"SQLite query exceeded the {limit_desc} deadline and was"
            " interrupted."
        ),
        "remediation": (
            "Add selective WHERE filters, bound recursive CTE depth, avoid"
            " unconstrained cross-joins, or narrow the query with LIMIT."
        ),
    }
    if timeout_s is not None:
      timeout_out["timeout_s"] = timeout_s
    return timeout_out

  err_txt = str(exc)
  low_err = err_txt.lower()
  is_auth = (
      "not authorized" in low_err
      or "authorization denied" in low_err
      or "readonly" in low_err
  )
  out: dict[str, Any] = {
      "status": "error",
      "ok": False,
      "error_code": "read_only_sql_violation" if is_auth else "sql_error",
      "error": f"SQLite query failed: {err_txt}",
  }
  if is_auth:
    if "pragma" in (query_str or "").lower():
      out["remediation"] = (
          "SQLite `PRAGMA` statements are blocked by the read-only authorizer;"
          " inspect `schema_ddl` or call `action='schema'` instead of"
          " `PRAGMA table_info(...)`."
      )
    else:
      out["remediation"] = (
          "Only read-only `SELECT` queries are permitted against `schema_ddl`"
          " (writes, DDL, `ATTACH`, and `PRAGMA` statements are blocked by the"
          " SQLite authorizer)."
      )
    return out

  matched_tables: list[str] = []
  seen: set[str] = set()
  for tok in _TABLE_IDENT_RE.findall(query_str or ""):
    low_tok = tok.lower()
    if low_tok in _CANONICAL_TABLE_COLUMNS and low_tok not in seen:
      seen.add(low_tok)
      matched_tables.append(low_tok)
  has_explicit_table = bool(matched_tables)
  if not matched_tables:
    if (domain or "").strip().lower() == "ecad":
      matched_tables = [
          tbl for tbl in _CANONICAL_TABLE_COLUMNS if tbl.startswith("ecad_")
      ]
    else:
      matched_tables = [
          tbl for tbl in _CANONICAL_TABLE_COLUMNS if not tbl.startswith("ecad_")
      ]
  if matched_tables:
    out["table_columns"] = {
        tbl: list(_CANONICAL_TABLE_COLUMNS[tbl]) for tbl in matched_tables
    }
    hint = (
        "Verify exact column/table names in `table_columns` or call"
        " `action='schema'`."
    )
    if has_explicit_table:
      schema_snippets = [
          f"{tbl}({', '.join(_CANONICAL_TABLE_COLUMNS[tbl])})"
          for tbl in matched_tables[:2]
      ]
      hint += f" Schema: {'; '.join(schema_snippets)}."
    if any(tbl.startswith("ecad_") for tbl in matched_tables) and (
        "no such column: value" in low_err or "no such column: name" in low_err
    ):
      hint += (
          " Note: `ecad_components` stores part numbers/values in"
          " `part_name` / `extra_json` (no `value` column), and `ecad_drcs`"
          " uses `drc_type` / `description` (no `name` column)."
      )
    if (
        "faces" in matched_tables
        and "no such column:" in low_err
        and _FACES_ALIAS_ERR_RE.search(low_err)
    ):
      hint += (
          " Note: `faces` exposes surface normal/origin as"
          " `axis_x, axis_y, axis_z` and `origin_x, origin_y, origin_z` and"
          " bounds `min_x..max_z` (no `nx`/`normal_*` or `cx`/`centroid_*`),"
          " while `bodies` exposes `centroid_x, centroid_y, centroid_z`."
      )
    out["remediation"] = hint
  return out


QUERY_MODEL_DB_TOOL_SCHEMA: dict[str, Any] = {
    "name": "gemcad_query_model_db",
    "description": (
        "Read-only SQLite snapshot of active CAD/ECAD models (NX, SolidWorks,"
        " Creo, Onshape, Autodesk, Open-Source/STEP, Allegro, KiCad) without"
        " scripts. Tables: meta, native_metadata, components (comp_id,"
        " parent_id, name), bodies (body_id, name, volume_mm3, area_mm2,"
        " min_x..max_z), features, parameters, faces (surf_type, area_mm2,"
        " radius_mm, diameter_mm), mates_constraints, bbox_index, bbox_rtree,"
        " ecad_layers (order_idx, name, layer_type, thickness_mm),"
        " ecad_components (refdes, footprint, part_name, layer, x_mm, y_mm,"
        " extra_json), ecad_nets (name, pin_count, unrouted_count), ecad_drcs"
        " (drc_type, severity, layer, net_a, net_b, description). Omit sql or"
        " action='schema' for columns/counts; pass sql or queries={k:SELECT}."
        " Diff: pin_baseline or baseline_file_path + diff(declared_scope);"
        " visual: gemcad_viewer_open(compare_with=...) or"
        " gemcad_check_step(baseline_step_path=...)."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "sql": {
                "type": "string",
                "description": "Read-only SELECT. Omit for schema/counts.",
                "default": "",
            },
            "queries": {
                "type": "object",
                "additionalProperties": {"type": "string"},
                "description": "Up to 12 SELECTs ({label: sql}).",
            },
            "adapter": {
                "type": "string",
                "description": "Target adapter.",
                "default": "",
            },
            "action": {
                "type": "string",
                "enum": [
                    "query",
                    "schema",
                    "list_models",
                    "refresh",
                    "diff",
                    "pin_baseline",
                ],
                "description": "Operation mode.",
                "default": "query",
            },
            "declared_scope": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Expected changed parts.",
            },
            "shape_tolerance_pct": {
                "type": "number",
                "description": "Diff vol/area tol (%).",
            },
            "position_tolerance_mm": {
                "type": "number",
                "description": "Diff shift tol (mm).",
            },
            "refresh": {
                "type": "boolean",
                "description": "Force fresh extract.",
                "default": False,
            },
            "detail_level": {
                "type": "string",
                "enum": ["auto", "summary", "faces"],
                "description": "summary, faces, or auto.",
                "default": "auto",
            },
            "component_filter": {
                "type": "string",
                "description": "Component/body filter.",
                "default": "",
            },
            "file_path": {
                "type": "string",
                "description": "Local .step/.stp/.kicad_pcb.",
                "default": "",
            },
            "baseline_file_path": {
                "type": "string",
                "description": "Prior file for diff.",
                "default": "",
            },
            "max_rows": {
                "type": "integer",
                "description": "Max rows (200; cap 500).",
                "default": DEFAULT_QUERY_MAX_ROWS,
            },
            "timeout_s": {
                "type": "number",
                "description": "Extract timeout (s).",
            },
            "job_id": {
                "type": "string",
                "description": "STEP job_id to poll.",
            },
            "sync_wait_s": {
                "type": "number",
                "description": "Sync wait (s) before handoff.",
            },
            "cancel_job_id": {
                "type": "string",
                "description": "STEP job_id to cancel.",
            },
        },
        "required": [],
    },
}

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
  doc_key TEXT PRIMARY KEY,
  adapter TEXT NOT NULL,
  doc_path TEXT NOT NULL DEFAULT '',
  doc_type TEXT NOT NULL DEFAULT '',
  domain TEXT NOT NULL DEFAULT 'mcad',
  units TEXT NOT NULL DEFAULT 'mm',
  coord_frame TEXT NOT NULL DEFAULT 'world_asm',
  revision INTEGER NOT NULL DEFAULT 1,
  source_fingerprint TEXT NOT NULL DEFAULT '',
  detail_level TEXT NOT NULL DEFAULT 'summary',
  is_dirty INTEGER NOT NULL DEFAULT 0,
  extracted_at REAL NOT NULL DEFAULT 0.0,
  partial_load_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS native_metadata (
  key TEXT PRIMARY KEY,
  value_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS components (
  comp_id TEXT PRIMARY KEY,
  parent_id TEXT NOT NULL DEFAULT '',
  name TEXT NOT NULL DEFAULT '',
  native_id TEXT NOT NULL DEFAULT '',
  part_path TEXT NOT NULL DEFAULT '',
  suppressed INTEGER NOT NULL DEFAULT 0,
  load_state TEXT NOT NULL DEFAULT 'full',
  coord_frame TEXT NOT NULL DEFAULT 'world_asm',
  transform_4x4_json TEXT NOT NULL DEFAULT '',
  min_x REAL, min_y REAL, min_z REAL,
  max_x REAL, max_y REAL, max_z REAL,
  dx_mm REAL, dy_mm REAL, dz_mm REAL,
  mass_g REAL,
  volume_mm3 REAL,
  material TEXT NOT NULL DEFAULT '',
  extra_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS bodies (
  body_id TEXT PRIMARY KEY,
  comp_id TEXT NOT NULL DEFAULT '',
  name TEXT NOT NULL DEFAULT '',
  native_id TEXT NOT NULL DEFAULT '',
  is_solid INTEGER NOT NULL DEFAULT 1,
  coord_frame TEXT NOT NULL DEFAULT 'part_local',
  volume_mm3 REAL,
  area_mm2 REAL,
  mass_g REAL,
  centroid_x REAL, centroid_y REAL, centroid_z REAL,
  min_x REAL, min_y REAL, min_z REAL,
  max_x REAL, max_y REAL, max_z REAL,
  dx_mm REAL, dy_mm REAL, dz_mm REAL,
  face_count INTEGER,
  edge_count INTEGER,
  extra_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS features (
  feat_id TEXT PRIMARY KEY,
  comp_id TEXT NOT NULL DEFAULT '',
  order_idx INTEGER NOT NULL DEFAULT 0,
  name TEXT NOT NULL DEFAULT '',
  native_id TEXT NOT NULL DEFAULT '',
  feat_type TEXT NOT NULL DEFAULT '',
  suppressed INTEGER NOT NULL DEFAULT 0,
  error_status TEXT NOT NULL DEFAULT '',
  parent_ids_json TEXT NOT NULL DEFAULT '[]',
  origin_x REAL, origin_y REAL, origin_z REAL,
  dir_x REAL, dir_y REAL, dir_z REAL,
  min_x REAL, min_y REAL, min_z REAL,
  max_x REAL, max_y REAL, max_z REAL,
  extra_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS parameters (
  param_id TEXT PRIMARY KEY,
  comp_id TEXT NOT NULL DEFAULT '',
  feat_id TEXT NOT NULL DEFAULT '',
  name TEXT NOT NULL DEFAULT '',
  formula_rhs TEXT NOT NULL DEFAULT '',
  value_num REAL,
  value_text TEXT NOT NULL DEFAULT '',
  units TEXT NOT NULL DEFAULT '',
  native_units TEXT NOT NULL DEFAULT '',
  is_driven INTEGER NOT NULL DEFAULT 0,
  owner_type TEXT NOT NULL DEFAULT '',
  extra_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS faces (
  face_id TEXT PRIMARY KEY,
  body_id TEXT NOT NULL DEFAULT '',
  comp_id TEXT NOT NULL DEFAULT '',
  native_id TEXT NOT NULL DEFAULT '',
  surf_type TEXT NOT NULL DEFAULT '',
  coord_frame TEXT NOT NULL DEFAULT 'part_local',
  area_mm2 REAL,
  origin_x REAL, origin_y REAL, origin_z REAL,
  axis_x REAL, axis_y REAL, axis_z REAL,
  radius_mm REAL,
  diameter_mm REAL,
  min_x REAL, min_y REAL, min_z REAL,
  max_x REAL, max_y REAL, max_z REAL,
  extra_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS mates_constraints (
  mate_id TEXT PRIMARY KEY,
  asm_comp_id TEXT NOT NULL DEFAULT '',
  name TEXT NOT NULL DEFAULT '',
  native_id TEXT NOT NULL DEFAULT '',
  mate_type TEXT NOT NULL DEFAULT '',
  comp_a TEXT NOT NULL DEFAULT '',
  comp_b TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT '',
  value_num REAL,
  units TEXT NOT NULL DEFAULT '',
  extra_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS bbox_index (
  rowid INTEGER PRIMARY KEY AUTOINCREMENT,
  entity_type TEXT NOT NULL,
  entity_id TEXT NOT NULL,
  min_x REAL NOT NULL, max_x REAL NOT NULL,
  min_y REAL NOT NULL, max_y REAL NOT NULL,
  min_z REAL NOT NULL, max_z REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS ecad_layers (
  layer_id TEXT PRIMARY KEY,
  name TEXT NOT NULL DEFAULT '',
  layer_type TEXT NOT NULL DEFAULT '',
  order_idx INTEGER NOT NULL DEFAULT 0,
  thickness_mm REAL,
  material TEXT NOT NULL DEFAULT '',
  dielectric_const REAL,
  extra_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS ecad_components (
  refdes TEXT PRIMARY KEY,
  footprint TEXT NOT NULL DEFAULT '',
  part_name TEXT NOT NULL DEFAULT '',
  layer TEXT NOT NULL DEFAULT '',
  x_mm REAL, y_mm REAL,
  rotation_deg REAL,
  min_x REAL, min_y REAL, max_x REAL, max_y REAL,
  pin_count INTEGER,
  extra_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS ecad_nets (
  net_id TEXT PRIMARY KEY,
  name TEXT NOT NULL DEFAULT '',
  pin_count INTEGER,
  cline_count INTEGER,
  via_count INTEGER,
  unrouted_count INTEGER,
  extra_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS ecad_drcs (
  drc_id TEXT PRIMARY KEY,
  drc_type TEXT NOT NULL DEFAULT '',
  severity TEXT NOT NULL DEFAULT '',
  layer TEXT NOT NULL DEFAULT '',
  net_a TEXT NOT NULL DEFAULT '',
  net_b TEXT NOT NULL DEFAULT '',
  x_mm REAL, y_mm REAL,
  actual_mm REAL, required_mm REAL,
  description TEXT NOT NULL DEFAULT '',
  extra_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_components_name ON components(name);
CREATE INDEX IF NOT EXISTS idx_bodies_comp ON bodies(comp_id);
CREATE INDEX IF NOT EXISTS idx_features_type ON features(feat_type);
CREATE INDEX IF NOT EXISTS idx_features_name ON features(name);
CREATE INDEX IF NOT EXISTS idx_parameters_name ON parameters(name);
CREATE INDEX IF NOT EXISTS idx_faces_surf_type ON faces(surf_type);
CREATE INDEX IF NOT EXISTS idx_faces_body ON faces(body_id);
CREATE INDEX IF NOT EXISTS idx_bbox_entity ON bbox_index(entity_type, entity_id);
CREATE INDEX IF NOT EXISTS idx_ecad_nets_name ON ecad_nets(name);
CREATE INDEX IF NOT EXISTS idx_ecad_drcs_type ON ecad_drcs(drc_type);
"""

_RTREE_DDL = """
CREATE VIRTUAL TABLE IF NOT EXISTS bbox_rtree USING rtree(
  id,
  min_x, max_x,
  min_y, max_y,
  min_z, max_z
);
"""

_COUNT_TABLES: tuple[str, ...] = (
    "components",
    "bodies",
    "features",
    "parameters",
    "faces",
    "mates_constraints",
    "ecad_layers",
    "ecad_components",
    "ecad_nets",
    "ecad_drcs",
)


def _safe_float(val: Any) -> float | None:
  """Converts `val` to a finite float, or returns None."""
  if val is None or isinstance(val, bool):
    return None
  try:
    out = float(val)
    return out if math.isfinite(out) else None
  except (TypeError, ValueError):
    return None


def _safe_int(val: Any) -> int | None:
  """Converts `val` to an int, or returns None."""
  if val is None or isinstance(val, bool):
    return None
  try:
    return int(val)
  except (TypeError, ValueError):
    fval = _safe_float(val)
    return int(fval) if fval is not None else None


def _safe_json(val: Any) -> str:
  """Serializes `val` to compact JSON safely."""
  try:
    return json.dumps(val, sort_keys=True, default=str)
  except (TypeError, ValueError):
    return "{}"


def _as_mapping(val: Any) -> Mapping[str, Any]:
  """Returns `val` if it is a Mapping, otherwise an empty dict."""
  return val if isinstance(val, Mapping) else {}


def _as_list(val: Any) -> list[Any]:
  """Returns a shallow list copy if `val` is a non-string Sequence."""
  if isinstance(val, Sequence) and not isinstance(val, (str, bytes)):
    return list(val)
  return []


def _parse_bbox6(raw: Any) -> tuple[float, float, float, float, float, float] | None:
  """Normalizes `[[min_x,min_y,min_z],[max_x,max_y,max_z]]`, 6-tuple, or dict."""
  if raw is None:
    return None
  if isinstance(raw, Mapping):
    lo_x = _safe_float(raw.get("min_x", raw.get("xmin_mm", raw.get("lowX"))))
    lo_y = _safe_float(raw.get("min_y", raw.get("ymin_mm", raw.get("lowY"))))
    lo_z = _safe_float(raw.get("min_z", raw.get("zmin_mm", raw.get("lowZ"))))
    hi_x = _safe_float(raw.get("max_x", raw.get("xmax_mm", raw.get("highX"))))
    hi_y = _safe_float(raw.get("max_y", raw.get("ymax_mm", raw.get("highY"))))
    hi_z = _safe_float(raw.get("max_z", raw.get("zmax_mm", raw.get("highZ"))))
    if (
        lo_x is not None
        and lo_y is not None
        and lo_z is not None
        and hi_x is not None
        and hi_y is not None
        and hi_z is not None
    ):
      return (
          min(lo_x, hi_x),
          min(lo_y, hi_y),
          min(lo_z, hi_z),
          max(lo_x, hi_x),
          max(lo_y, hi_y),
          max(lo_z, hi_z),
      )
    dx = _safe_float(raw.get("dx_mm", raw.get("size_x_mm", raw.get("dx"))))
    dy = _safe_float(raw.get("dy_mm", raw.get("size_y_mm", raw.get("dy"))))
    dz = _safe_float(raw.get("dz_mm", raw.get("size_z_mm", raw.get("dz"))))
    if dx is not None and dy is not None and dz is not None:
      return (0.0, 0.0, 0.0, abs(dx), abs(dy), abs(dz))
    return None
  if isinstance(raw, (list, tuple)):
    if (
        len(raw) == 2
        and isinstance(raw[0], (list, tuple))
        and isinstance(raw[1], (list, tuple))
        and len(raw[0]) >= 3
        and len(raw[1]) >= 3
    ):
      raw6 = (
          _safe_float(raw[0][0]),
          _safe_float(raw[0][1]),
          _safe_float(raw[0][2]),
          _safe_float(raw[1][0]),
          _safe_float(raw[1][1]),
          _safe_float(raw[1][2]),
      )
      clean = [v for v in raw6 if v is not None]
      if len(clean) == 6:
        return (
            min(clean[0], clean[3]),
            min(clean[1], clean[4]),
            min(clean[2], clean[5]),
            max(clean[0], clean[3]),
            max(clean[1], clean[4]),
            max(clean[2], clean[5]),
        )
    if len(raw) >= 6:
      raw6 = tuple(_safe_float(raw[i]) for i in range(6))
      clean = [v for v in raw6 if v is not None]
      if len(clean) == 6:
        return (
            min(clean[0], clean[3]),
            min(clean[1], clean[4]),
            min(clean[2], clean[5]),
            max(clean[0], clean[3]),
            max(clean[1], clean[4]),
            max(clean[2], clean[5]),
        )
  return None


def _sanitize_slug(raw: str, fallback: str = "default") -> str:
  cleaned = _SAFE_SEGMENT_RE.sub("_", str(raw or "").strip()).strip("._-")
  return cleaned[:48] if cleaned else fallback


def _doc_key_for(adapter: str, doc_path: str = "") -> str:
  adp = _sanitize_slug(adapter.lower(), "unknown")
  if not doc_path:
    return f"{adp}:active"
  leaf = pathlib.PureWindowsPath(str(doc_path).replace("/", "\\")).name
  digest = hashlib.sha256(str(doc_path).encode("utf-8")).hexdigest()[:8]
  return f"{adp}:{_sanitize_slug(leaf, 'doc')}_{digest}"


def doc_key_for_path(adapter: str, doc_path: str = "") -> str:
  """Returns the canonical `doc_key` for `(adapter, doc_path)`."""
  return _doc_key_for(adapter, doc_path)


def local_file_fingerprint(file_path: str) -> str:
  """Returns `<size>:<mtime_ns>` for an existing local file, or `""`."""
  resolved = os.path.abspath(os.path.expanduser(str(file_path or "")))
  if not resolved or not os.path.isfile(resolved):
    return ""
  try:
    st = os.stat(resolved)
  except OSError:
    return ""
  return f"{st.st_size}:{int(st.st_mtime_ns)}"


@contextlib.contextmanager
def bypass_step_snapshot_cache() -> Iterator[None]:
  """Temporarily bypasses shared STEP snapshot cache reads on this thread."""
  prev = bool(getattr(_STEP_SNAPSHOT_CACHE_TLS, "bypass", False))
  _STEP_SNAPSHOT_CACHE_TLS.bypass = True
  try:
    yield
  finally:
    _STEP_SNAPSHOT_CACHE_TLS.bypass = prev


def _resolve_plugin_data_dir() -> str:
  """Returns writable `${PLUGIN_DATA}` when configured outside `${PLUGIN_ROOT}`."""
  plugin_root_raw = str(os.environ.get("GEMCAD_PLUGIN_ROOT") or "").strip()
  plugin_root = (
      os.path.realpath(os.path.expanduser(plugin_root_raw))
      if plugin_root_raw
      else ""
  )
  for env_key in ("GEMCAD_DATA_DIR", "ANTIGRAVITY_PLUGIN_DATA", "PLUGIN_DATA"):
    raw = str(os.environ.get(env_key) or "").strip()
    if not raw:
      continue
    resolved = os.path.realpath(os.path.expanduser(raw))
    if plugin_root and (
        resolved == plugin_root or resolved.startswith(plugin_root + os.sep)
    ):
      continue
    return resolved
  return ""


def default_step_snapshot_cache_dir() -> str:
  """Returns the shared cross-session STEP snapshot cache directory."""
  override = str(os.environ.get("GEMCAD_MODEL_DB_STEP_CACHE_DIR") or "").strip()
  if override:
    return os.path.abspath(os.path.expanduser(override))
  plugin_data = _resolve_plugin_data_dir()
  if plugin_data:
    return os.path.join(plugin_data, "model_db_step_snapshots")
  test_tmpdir = str(os.environ.get("TEST_TMPDIR") or "").strip()
  if test_tmpdir:
    return os.path.join(
        os.path.abspath(test_tmpdir), "gemcad_model_db_step_cache"
    )
  return os.path.join(
      os.path.expanduser("~/.cache"), "gemcad", "model_db_step_snapshots"
  )


def _step_snapshot_cache_stem(
    resolved_path: str, cur_fp: str, comp_flt: str
) -> str:
  """Computes a stable 24-hex cache stem from realpath, fingerprint, filter."""
  real_p = os.path.realpath(resolved_path)
  raw = (
      f"v{_STEP_SNAPSHOT_CACHE_SCHEMA_VERSION}|{real_p}|{cur_fp}|{comp_flt}"
  ).encode("utf-8")
  return hashlib.sha256(raw).hexdigest()[:24]


def _evict_step_snapshot_cache(
    cache_dir: str,
    *,
    max_entries: int = _STEP_SNAPSHOT_CACHE_MAX_ENTRIES,
    max_bytes: int = _STEP_SNAPSHOT_CACHE_MAX_BYTES,
) -> int:
  """Evicts oldest cached STEP snapshot JSON files beyond count/byte bounds."""
  if not cache_dir or not os.path.isdir(cache_dir):
    return 0
  entries: list[tuple[float, int, str]] = []
  try:
    names = os.listdir(cache_dir)
  except OSError:
    return 0
  for fname in names:
    if not fname.endswith(".json") or ".tmp." in fname:
      continue
    fpath = os.path.join(cache_dir, fname)
    try:
      st = os.stat(fpath)
      entries.append((float(st.st_mtime), int(st.st_size), fpath))
    except OSError:
      continue
  entries.sort(key=lambda item: item[0])
  total_bytes = sum(item[1] for item in entries)
  evicted = 0
  while entries and (
      len(entries) > max(1, int(max_entries))
      or total_bytes > max(1024, int(max_bytes))
  ):
    _, sz, fpath = entries.pop(0)
    total_bytes -= sz
    with contextlib.suppress(OSError):
      os.remove(fpath)
    evicted += 1
  return evicted


def _filter_snapshot_faces_by_component(
    snap: Mapping[str, Any], comp_flt: str
) -> dict[str, Any]:
  """Derives a component-filtered STEP snapshot from a full cached snapshot."""
  out = dict(snap)
  flt_low = str(comp_flt or "").strip().lower()
  comp_path_by_id: dict[str, str] = {}
  for comp in snap.get("components") or ():
    if not isinstance(comp, Mapping):
      continue
    cid = str(comp.get("comp_id") or "")
    if cid:
      comp_path_by_id[cid] = str(
          comp.get("part_path") or comp.get("name") or ""
      )
  matched_body_ids: set[str] = set()
  matched_bodies: list[Mapping[str, Any]] = []
  all_bodies = [b for b in snap.get("bodies") or () if isinstance(b, Mapping)]
  for body in all_bodies:
    bid = str(body.get("body_id") or "")
    bname = str(body.get("name") or "")
    cid = str(body.get("comp_id") or "")
    cpath = comp_path_by_id.get(cid, "")
    if (
        flt_low in bname.lower()
        or flt_low in bid.lower()
        or (cid and flt_low in cid.lower())
        or (cpath and flt_low in cpath.lower())
    ):
      matched_body_ids.add(bid)
      matched_bodies.append(body)
  out["bodies"] = matched_bodies
  out["faces"] = [
      f
      for f in snap.get("faces") or ()
      if isinstance(f, Mapping)
      and str(f.get("body_id") or "") in matched_body_ids
  ]
  raw_meta = snap.get("native_metadata")
  meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
  meta["component_filter"] = flt_low
  meta["total_solids_in_step"] = int(
      meta.get("total_solids_in_step") or len(all_bodies)
  )
  meta["filtered_skipped_bodies"] = max(
      0, len(all_bodies) - len(matched_bodies)
  )
  meta["snapshot_cache_hit"] = True
  meta["snapshot_cache_derived_filter"] = True
  out["native_metadata"] = meta
  return out


def _is_owner_only_cache_dir(path: str) -> bool:
  """Returns True when `path` is a non-symlink owner-only (0700) directory."""
  try:
    st = os.lstat(path)
  except OSError:
    return False
  if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
    return False
  if os.name != "nt":
    if hasattr(os, "getuid") and int(st.st_uid) != int(os.getuid()):
      return False
    if (st.st_mode & 0o077) != 0:
      return False
  return True


def _is_owner_only_regular_file(path: str) -> bool:
  """Returns True when `path` is a non-symlink owner-only regular file."""
  try:
    st = os.lstat(path)
  except OSError:
    return False
  if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
    return False
  if os.name != "nt":
    if hasattr(os, "getuid") and int(st.st_uid) != int(os.getuid()):
      return False
    if (st.st_mode & 0o077) != 0:
      return False
  return True


def load_cached_step_snapshot(
    step_path: str,
    *,
    detail_level: str = "auto",
    component_filter: str = "",
    max_faces: int = MAX_AUTO_FACES,
    cache_dir: str = "",
) -> dict[str, Any] | None:
  """Loads a valid cross-session cached STEP snapshot if present on disk."""
  resolved = os.path.abspath(os.path.expanduser(str(step_path or "")))
  cur_fp = local_file_fingerprint(resolved)
  if not resolved or not cur_fp:
    return None
  cdir = (
      os.path.abspath(os.path.expanduser(cache_dir))
      if cache_dir
      else default_step_snapshot_cache_dir()
  )
  if not cdir or _is_citc_path(cdir) or not _is_owner_only_cache_dir(cdir):
    return None

  req_detail = str(detail_level or "auto").strip().lower()
  if req_detail not in ("auto", "summary", "faces"):
    req_detail = "auto"
  eff_max_faces = (
      MAX_EXPLICIT_FACES
      if (req_detail == "faces" and int(max_faces) <= MAX_AUTO_FACES)
      else int(max_faces)
  )
  comp_flt = str(component_filter or "").strip().lower()

  def _read_entry(fpath: str) -> dict[str, Any] | None:
    if not _is_owner_only_regular_file(fpath):
      return None
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
      fd = os.open(fpath, open_flags)
    except OSError:
      return None
    try:
      st_fd = os.fstat(fd)
      if not stat.S_ISREG(st_fd.st_mode):
        os.close(fd)
        return None
      if os.name != "nt" and (
          (hasattr(os, "getuid") and int(st_fd.st_uid) != int(os.getuid()))
          or (st_fd.st_mode & 0o077) != 0
      ):
        os.close(fd)
        return None
      fh = os.fdopen(fd, "r", encoding="utf-8")
    except OSError:
      with contextlib.suppress(OSError):
        os.close(fd)
      return None
    try:
      with fh:
        loaded = json.load(fh)
        if os.utime in os.supports_fd:
          with contextlib.suppress(OSError):
            os.utime(fh.fileno(), None)
    except (OSError, ValueError):
      return None
    if not isinstance(loaded, dict):
      return None
    if str(loaded.get("source_fingerprint") or "") != cur_fp:
      return None
    raw_nm = loaded.get("native_metadata")
    nm = dict(raw_nm) if isinstance(raw_nm, Mapping) else {}
    if bool(nm.get("budget_degraded")):
      return None
    if os.utime not in os.supports_fd and _is_owner_only_regular_file(fpath):
      with contextlib.suppress(OSError):
        os.utime(fpath, None)
    nm["snapshot_cache_hit"] = True
    loaded["native_metadata"] = nm
    loaded["doc_path"] = resolved
    return loaded

  def _satisfies_request(snap: Mapping[str, Any]) -> bool:
    nm = snap.get("native_metadata")
    nm_map = nm if isinstance(nm, Mapping) else {}
    cached_detail = str(snap.get("detail_level") or "summary").strip().lower()
    faces_capped = bool(nm_map.get("faces_capped"))
    total_faces = _safe_int(nm_map.get("total_faces"))
    if cached_detail == "faces":
      if not faces_capped or req_detail == "summary":
        return True
      return total_faces is not None and total_faces > eff_max_faces
    if req_detail == "summary":
      return True
    return bool(
        faces_capped and total_faces is not None and total_faces > eff_max_faces
    )

  full_stem = _step_snapshot_cache_stem(resolved, cur_fp, "")
  if comp_flt:
    # A full uncapped faces snapshot strictly contains every component's faces.
    full_faces = _read_entry(os.path.join(cdir, f"{full_stem}_faces.json"))
    if full_faces is not None:
      nm_full = full_faces.get("native_metadata")
      if isinstance(nm_full, Mapping) and not bool(nm_full.get("faces_capped")):
        return _filter_snapshot_faces_by_component(full_faces, comp_flt)
    flt_stem = _step_snapshot_cache_stem(resolved, cur_fp, comp_flt)
    for slot in ("faces", "summary"):
      cand = _read_entry(os.path.join(cdir, f"{flt_stem}_{slot}.json"))
      if cand is not None and _satisfies_request(cand):
        return cand
    return None

  for slot in ("faces", "summary"):
    cand = _read_entry(os.path.join(cdir, f"{full_stem}_{slot}.json"))
    if cand is not None and _satisfies_request(cand):
      return cand
  return None


def save_cached_step_snapshot(
    step_path: str,
    snapshot: Mapping[str, Any],
    *,
    component_filter: str = "",
    cache_dir: str = "",
) -> str:
  """Atomically saves a clean STEP snapshot to the shared cross-session cache."""
  if not isinstance(snapshot, Mapping):
    return ""
  resolved = os.path.abspath(os.path.expanduser(str(step_path or "")))
  cur_fp = local_file_fingerprint(resolved)
  if not resolved or not cur_fp:
    return ""
  if str(snapshot.get("source_fingerprint") or "") != cur_fp:
    return ""
  raw_nm = snapshot.get("native_metadata")
  if isinstance(raw_nm, Mapping) and bool(raw_nm.get("budget_degraded")):
    return ""
  cdir = (
      os.path.abspath(os.path.expanduser(cache_dir))
      if cache_dir
      else default_step_snapshot_cache_dir()
  )
  if not cdir or _is_citc_path(cdir):
    return ""
  try:
    cdir = registry.ensure_owner_only_scratch_tree(
        cdir, fallback_prefix="gemcad_model_db_step_cache_"
    )
  except (OSError, PermissionError):
    return ""
  comp_flt = str(component_filter or "").strip().lower()
  stem = _step_snapshot_cache_stem(resolved, cur_fp, comp_flt)
  slot = (
      "faces"
      if str(snapshot.get("detail_level") or "").strip().lower() == "faces"
      else "summary"
  )
  target = os.path.join(cdir, f"{stem}_{slot}.json")
  tmp_path = f"{target}.tmp.{os.getpid()}.{time.time_ns()}"
  payload = dict(snapshot)
  if isinstance(raw_nm, Mapping):
    clean_nm = dict(raw_nm)
    clean_nm.pop("snapshot_cache_hit", None)
    clean_nm.pop("snapshot_cache_derived_filter", None)
    payload["native_metadata"] = clean_nm
  try:
    with open(tmp_path, "w", encoding="utf-8") as fh:
      json.dump(payload, fh, separators=(",", ":"))
    with contextlib.suppress(OSError):
      os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, target)
    _evict_step_snapshot_cache(cdir)
    return target
  except (OSError, TypeError, ValueError):
    with contextlib.suppress(OSError):
      if os.path.exists(tmp_path):
        os.remove(tmp_path)
    return ""


def _default_base_dir() -> str:
  override = str(os.environ.get("GEMCAD_MODEL_DB_DIR") or "").strip()
  if override:
    root = os.path.abspath(os.path.expanduser(override))
  else:
    plugin_data = _resolve_plugin_data_dir()
    if plugin_data:
      root = os.path.join(plugin_data, "model_db")
    else:
      uid = os.getuid() if hasattr(os, "getuid") else "user"
      root = os.path.join(tempfile.gettempdir(), f"gemcad_model_db_{uid}")
  return registry.ensure_owner_only_scratch_tree(
      root, fallback_prefix="gemcad_model_db_"
  )


def _sqlite_read_only_authorizer(
    action: int,
    arg1: str | None,
    arg2: str | None,
    db_name: str | None,
    trigger_name: str | None,
) -> int:
  """Fail-closed SQLite authorizer allowing strictly read-only SELECTs."""
  del arg1, arg2, db_name, trigger_name
  if action in _ALLOWED_SQLITE_ACTIONS:
    return sqlite3.SQLITE_OK
  return sqlite3.SQLITE_DENY


@dataclasses.dataclass
class _QueryDeadlineState:
  """Tracks whether a SQLite progress handler tripped its query deadline.

  Attributes:
    timed_out: True once the progress handler interrupts execution past its
      deadline.
  """

  timed_out: bool = False


def _resolve_query_timeout_s(timeout_s: float | None) -> float:
  """Resolves and clamps a SQLite query deadline to valid bounds.

  Args:
    timeout_s: Requested deadline in seconds. `None`, booleans, unparseable
      values, `NaN`, and non-positive values fall back to
      `DEFAULT_QUERY_TIMEOUT_S`; `+inf` and oversized positive integers clamp to
      `HARD_QUERY_TIMEOUT_S`.

  Returns:
    Effective deadline in `[_MIN_QUERY_TIMEOUT_S, HARD_QUERY_TIMEOUT_S]`.
  """
  if timeout_s is None or isinstance(timeout_s, bool):
    return DEFAULT_QUERY_TIMEOUT_S
  try:
    parsed = float(timeout_s)
  except OverflowError:
    if isinstance(timeout_s, int) and timeout_s > 0:
      return HARD_QUERY_TIMEOUT_S
    return DEFAULT_QUERY_TIMEOUT_S
  except (TypeError, ValueError):
    return DEFAULT_QUERY_TIMEOUT_S
  if math.isnan(parsed) or parsed <= 0.0:
    return DEFAULT_QUERY_TIMEOUT_S
  if math.isinf(parsed):
    return HARD_QUERY_TIMEOUT_S
  return max(_MIN_QUERY_TIMEOUT_S, min(HARD_QUERY_TIMEOUT_S, parsed))


@contextlib.contextmanager
def _sqlite_query_deadline(
    conn: sqlite3.Connection,
    timeout_s: float,
) -> Iterator[_QueryDeadlineState]:
  """Installs a monotonic SQLite progress handler that interrupts past deadline.

  Always clears the progress handler via `conn.set_progress_handler(None, 0)`
  on exit so subsequent queries on `conn` are unaffected.

  Args:
    conn: Open SQLite connection to guard.
    timeout_s: Wall-clock deadline in seconds (already clamped).

  Returns:
    Context manager yielding `_QueryDeadlineState` for the guarded execution.
  """
  state = _QueryDeadlineState()
  deadline = time.monotonic() + timeout_s

  def _check_deadline() -> int:
    if time.monotonic() >= deadline:
      state.timed_out = True
      return 1
    return 0

  conn.set_progress_handler(_check_deadline, _SQLITE_PROGRESS_HANDLER_OPS)
  try:
    yield state
  finally:
    conn.set_progress_handler(None, 0)


_WINDOWS_DRIVE_PATH_RE = re.compile(r"^[a-zA-Z]:[\\/]")
_DEFAULT_SQLITE_BACKUP_TIMEOUT_S = 5.0
_SQLITE_BACKUP_SLEEP_S = 0.05
_SQLITE_BACKUP_BUSY_CODES: frozenset[int] = frozenset((
    getattr(sqlite3, "SQLITE_BUSY", 5),
    getattr(sqlite3, "SQLITE_LOCKED", 6),
))


def _rewrite_sqlite_uri_authority(uri: str) -> str:
  """Rewrites non-empty `file://<host>/...` authority to SQLite `file:////`."""
  if uri.startswith("file://") and not uri.startswith("file:///"):
    return f"file:////{uri[len('file://'):]}"
  return uri


def _normalize_windows_sqlite_uri(raw: str) -> str:
  r"""Converts a Windows drive/UNC/extended path into a SQLite `?mode=ro` URI.

  Strips `\\?\UNC\` (to `\\`) and `\\?\` extended-length prefixes before
  percent-escaping via `PureWindowsPath.as_uri()`, and rewrites UNC
  `file://<host>/...` authorities to SQLite's empty-authority `file:////...`
  form so SQLite does not reject them with `invalid uri authority`.

  Args:
    raw: Windows filesystem path string.

  Returns:
    Percent-escaped SQLite read-only `file:` URI string.
  """
  cleaned = raw
  upper = cleaned.upper()
  if upper.startswith(("\\\\?\\UNC\\", "//?/UNC/")):
    cleaned = "\\\\" + cleaned[8:]
  elif upper.startswith(("\\\\?\\", "//?/")):
    cleaned = cleaned[4:]
  uri = _rewrite_sqlite_uri_authority(pathlib.PureWindowsPath(cleaned).as_uri())
  return f"{uri}?mode=ro"


def _sqlite_readonly_uri(path: str | os.PathLike[str]) -> str:
  """Returns a percent-escaped SQLite read-only `file://` URI for `path`."""
  raw = os.fspath(path)
  if (
      os.name == "nt"
      or raw.startswith(("\\\\", "//?/"))
      or _WINDOWS_DRIVE_PATH_RE.match(raw)
  ):
    if os.name == "nt":
      with contextlib.suppress(OSError):
        raw = str(pathlib.Path(raw).resolve())
    return _normalize_windows_sqlite_uri(raw)
  uri = _rewrite_sqlite_uri_authority(pathlib.Path(raw).resolve().as_uri())
  return f"{uri}?mode=ro"


def _connect_sqlite_readonly(
    path: str | os.PathLike[str], *, timeout: float = 5.0
) -> sqlite3.Connection:
  """Opens `path` read-only via a percent-escaped SQLite `file:` URI."""
  return sqlite3.connect(_sqlite_readonly_uri(path), uri=True, timeout=timeout)


def _remove_sqlite_temp_files(base_path: str) -> None:
  """Removes a temporary SQLite database file and any journal/WAL sidecars."""
  for suffix in ("", "-wal", "-shm", "-journal"):
    candidate = f"{base_path}{suffix}"
    if os.path.exists(candidate):
      with contextlib.suppress(OSError):
        os.remove(candidate)


def _backup_sqlite_db(
    src_path: str,
    dst_path: str,
    *,
    timeout_s: float = _DEFAULT_SQLITE_BACKUP_TIMEOUT_S,
) -> None:
  """Atomically copies `src_path` into WAL-enabled `dst_path` via backup API.

  Enforces a bounded wall-clock timeout via the SQLite backup progress callback
  because CPython's `Connection.backup()` otherwise loops indefinitely on
  persistent `SQLITE_BUSY` / `SQLITE_LOCKED` status codes.

  Args:
    src_path: Source staged SQLite database path.
    dst_path: Destination SQLite database path.
    timeout_s: Maximum seconds to wait on `SQLITE_BUSY` / `SQLITE_LOCKED`.

  Raises:
    sqlite3.OperationalError: If `dst_path` remains locked past `timeout_s`.
  """
  eff_timeout = max(0.05, float(timeout_s))
  deadline = time.monotonic() + eff_timeout

  def _check_busy_deadline(status: int, remaining: int, total: int) -> None:
    del remaining, total
    if status in _SQLITE_BACKUP_BUSY_CODES and time.monotonic() >= deadline:
      raise sqlite3.OperationalError(
          f"SQLite online backup to {dst_path!r} timed out after"
          f" {eff_timeout:.1f}s while waiting for database lock."
      )

  src_conn = sqlite3.connect(src_path, timeout=eff_timeout)
  try:
    dst_conn = sqlite3.connect(dst_path, timeout=eff_timeout)
    try:
      mode_row = dst_conn.execute("PRAGMA journal_mode").fetchone()
      if not mode_row or str(mode_row[0]).lower() != "wal":
        dst_conn.execute("PRAGMA journal_mode=WAL").fetchall()
      src_conn.backup(
          dst_conn,
          sleep=min(_SQLITE_BACKUP_SLEEP_S, eff_timeout),
          progress=_check_busy_deadline,
      )
    finally:
      dst_conn.close()
  finally:
    src_conn.close()
  if os.name != "nt":
    with contextlib.suppress(OSError):
      os.chmod(dst_path, 0o600)


def _publish_sqlite_snapshot(tmp_path: str, db_path: str) -> None:
  """Publishes staged `tmp_path` to `db_path` without blocking open readers.

  On initial creation (`db_path` absent), atomically moves `tmp_path` into place
  with `os.replace`, falling back to WAL online `backup()` if `os.replace`
  raises `PermissionError` (e.g., Windows file-lock contention). When `db_path`
  already exists, updates it in place via WAL-mode SQLite online `backup()` so
  open read-only connections on Windows never hit `PermissionError` and POSIX
  readers never suffer stale `-wal` replay; if the existing file is corrupt or
  not a SQLite database, removes stale sidecars and replaces it.

  Args:
    tmp_path: Path to the staged temporary SQLite snapshot file.
    db_path: Destination SQLite database file path.
  """
  if os.name != "nt":
    os.chmod(tmp_path, 0o600)

  if os.path.exists(db_path):
    try:
      _backup_sqlite_db(tmp_path, db_path)
      return
    except sqlite3.DatabaseError as exc:
      err_lower = str(exc).lower()
      if "not a database" not in err_lower and "malformed" not in err_lower:
        raise
      for suffix in ("-wal", "-shm", "-journal"):
        sidecar = f"{db_path}{suffix}"
        if os.path.exists(sidecar):
          with contextlib.suppress(OSError):
            os.remove(sidecar)
      os.replace(tmp_path, db_path)
      return

  try:
    os.replace(tmp_path, db_path)
  except PermissionError:
    _backup_sqlite_db(tmp_path, db_path)


def _init_db_schema(conn: sqlite3.Connection) -> bool:
  """Creates canonical MCAD/ECAD tables and optional R-Tree virtual table."""
  conn.executescript(_SCHEMA_SQL)
  has_rtree = False
  try:
    conn.executescript(_RTREE_DDL)
    has_rtree = True
  except sqlite3.OperationalError:
    has_rtree = False
  return has_rtree


_RTREE_FALLBACK_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS bbox_rtree (
  id INTEGER PRIMARY KEY,
  min_x REAL, max_x REAL,
  min_y REAL, max_y REAL,
  min_z REAL, max_z REAL
);
"""


def validate_sql_against_canonical_schema(
    sql: str = "",
    queries: Mapping[str, str] | None = None,
    *,
    domain: str = "",
    timeout_s: float | None = DEFAULT_QUERY_TIMEOUT_S,
) -> dict[str, Any] | None:
  """Validates read-only SQL against the canonical model DB schema in <1 ms.

  Compiles and runs each query against an empty in-memory SQLite database with
  the exact canonical `_SCHEMA_SQL` + `bbox_rtree` schema and read-only
  authorizer so syntax errors, typos in table/column names, and read-only write
  violations fail in <1 ms BEFORE any 3-50s CAD/STEP extraction runs.

  Args:
    sql: Single read-only SQL string (ignored when `queries` is non-empty).
    queries: Optional named batch `{label: sql}` mapping (max 12 entries).
    domain: Optional domain hint (`"mcad"` or `"ecad"`) for remediation hints.
    timeout_s: Maximum wall-clock seconds per query (clamped to `0.01..30.0`;
      `None`, `NaN`, or non-positive values use `DEFAULT_QUERY_TIMEOUT_S`).

  Returns:
    Non-error `status="preflight_check_failed"` dict when any query is invalid,
    or `None` when all provided SQL queries compile cleanly.
  """
  eff_timeout_s = _resolve_query_timeout_s(timeout_s)
  batch_mode = isinstance(queries, Mapping) and bool(queries)
  items: list[tuple[str, str]] = []
  if batch_mode and queries is not None:
    items = [
        (str(k).strip(), str(v or "").strip())
        for k, v in queries.items()
        if str(k).strip()
    ]
    if len(items) > MAX_BATCH_QUERIES:
      return {
          "status": "preflight_check_failed",
          "ok": True,
          "executed": False,
          "check_passed": False,
          "preflight_lint_failed": True,
          "tool": "gemcad_query_model_db",
          "error_code": "batch_too_large",
          "error": (
              f"queries batch has {len(items)} entries; maximum is"
              f" {MAX_BATCH_QUERIES}."
          ),
          "remediation": (
              f"Split `queries` into batches of at most {MAX_BATCH_QUERIES}"
              " named SELECT statements."
          ),
          "schema_ddl": CANONICAL_DDL_SUMMARY,
      }
  else:
    q_single = str(sql or "").strip()
    if q_single:
      items = [("sql", q_single)]

  if not items:
    return None

  conn = sqlite3.connect(":memory:")
  try:
    has_rtree = _init_db_schema(conn)
    if not has_rtree:
      conn.executescript(_RTREE_FALLBACK_TABLE_DDL)
    conn.execute("PRAGMA query_only = ON")
    if has_rtree:
      try:
        conn.execute("SELECT 1 FROM bbox_rtree LIMIT 0").fetchall()
      except sqlite3.DatabaseError:
        pass
    conn.set_authorizer(_sqlite_read_only_authorizer)

    failed_queries: dict[str, dict[str, Any]] = {}
    first_detail: dict[str, Any] | None = None
    for label, q_str in items:
      if not q_str:
        continue
      deadline_state: _QueryDeadlineState | None = None
      try:
        with _sqlite_query_deadline(conn, eff_timeout_s) as deadline_state:
          with contextlib.closing(conn.execute(q_str)):
            pass
      except sqlite3.DatabaseError as exc:
        detail = _build_sql_error_details(
            exc,
            q_str,
            domain=domain,
            timed_out=bool(deadline_state and deadline_state.timed_out),
            timeout_s=eff_timeout_s,
        )
        failed_queries[label] = detail
        if first_detail is None:
          first_detail = detail
    if not failed_queries or first_detail is None:
      return None

    out: dict[str, Any] = {
        "status": "preflight_check_failed",
        "ok": True,
        "executed": False,
        "check_passed": False,
        "preflight_lint_failed": True,
        "tool": "gemcad_query_model_db",
        "error_code": str(first_detail.get("error_code") or "sql_error"),
        "error": (
            "Fast SQL schema preflight caught an invalid query before CAD"
            f" extraction: {first_detail.get('error', '')}"
        ),
        "schema_ddl": CANONICAL_DDL_SUMMARY,
    }
    if "timeout_s" in first_detail:
      out["timeout_s"] = first_detail["timeout_s"]
    if "table_columns" in first_detail:
      out["table_columns"] = first_detail["table_columns"]
    if "remediation" in first_detail:
      out["remediation"] = first_detail["remediation"]
    else:
      out["remediation"] = (
          "Fix the read-only SELECT statement against `schema_ddl` or call"
          " `action='schema'`."
      )
    if batch_mode:
      out["failed_labels"] = list(failed_queries.keys())
      out["failed_queries"] = failed_queries
    return out
  finally:
    conn.close()


def _is_citc_path(path: str) -> bool:
  norm = os.path.abspath(os.path.expanduser(str(path or "")))
  return norm.startswith("/nonexistent/workspace/") or norm.startswith(
      "/Volumes/nonexistent/workspace/"
  )


def _preserve_ecad_topology_from_prev_db(
    conn: sqlite3.Connection,
    prev_db_path: str,
    expected_doc_key: str,
    *,
    has_rtree: bool,
) -> None:
  """Copies prior `ecad_layers`, `ecad_components`, and `ecad_nets` on DRC-only updates."""
  if not prev_db_path or not os.path.isfile(prev_db_path):
    return
  try:
    prev_conn = _connect_sqlite_readonly(prev_db_path)
  except sqlite3.Error:
    return
  try:
    row = prev_conn.execute("SELECT doc_key FROM meta LIMIT 1").fetchone()
    if not row or str(row[0] or "") != expected_doc_key:
      return
    layer_rows = prev_conn.execute(
        "SELECT layer_id, name, layer_type, order_idx, thickness_mm,"
        " material, dielectric_const, extra_json FROM ecad_layers"
    ).fetchall()
    if layer_rows:
      conn.executemany(
          "INSERT OR REPLACE INTO ecad_layers VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
          layer_rows,
      )
    comp_rows = prev_conn.execute(
        "SELECT refdes, footprint, part_name, layer, x_mm, y_mm,"
        " rotation_deg, min_x, min_y, max_x, max_y, pin_count, extra_json"
        " FROM ecad_components"
    ).fetchall()
    if comp_rows:
      conn.executemany(
          "INSERT OR REPLACE INTO ecad_components VALUES"
          " (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
          comp_rows,
      )
      for c_row in comp_rows:
        refdes = str(c_row[0] or "")
        ex0, ey0, ex1, ey1 = c_row[7], c_row[8], c_row[9], c_row[10]
        if (
            ex0 is not None
            and ex1 is not None
            and ey0 is not None
            and ey1 is not None
        ):
          lo_x, hi_x = (ex0, ex1) if ex0 <= ex1 else (ex1, ex0)
          lo_y, hi_y = (ey0, ey1) if ey0 <= ey1 else (ey1, ey0)
          cur = conn.execute(
              "INSERT INTO bbox_index(entity_type, entity_id, min_x,"
              " max_x, min_y, max_y, min_z, max_z) VALUES (?, ?, ?, ?, ?,"
              " ?, ?, ?)",
              ("ecad_component", refdes, lo_x, hi_x, lo_y, hi_y, 0.0, 0.0),
          )
          if has_rtree and cur.lastrowid is not None:
            conn.execute(
                "INSERT INTO bbox_rtree"
                "(id, min_x, max_x, min_y, max_y, min_z, max_z)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (cur.lastrowid, lo_x, hi_x, lo_y, hi_y, 0.0, 0.0),
            )
    net_rows = prev_conn.execute(
        "SELECT net_id, name, pin_count, cline_count, via_count,"
        " unrouted_count, extra_json FROM ecad_nets"
    ).fetchall()
    if net_rows:
      conn.executemany(
          "INSERT OR REPLACE INTO ecad_nets VALUES (?, ?, ?, ?, ?, ?, ?)",
          net_rows,
      )
  except sqlite3.Error:
    return
  finally:
    prev_conn.close()


def _natural_sort_key(text: str) -> tuple[tuple[int, int | str], ...]:
  """Sorts numeric suffixes naturally (`step_solid_2` before `step_solid_10`)."""
  parts = re.split(r"(\d+)", text)
  return tuple(
      (0, int(tok)) if tok.isdigit() else (1, tok) for tok in parts if tok
  )


def _read_revision_state_from_conn(
    conn: sqlite3.Connection,
) -> dict[str, Any] | None:
  """Reads body signatures, features, and analytic faces from an open DB."""
  meta_row = conn.execute(
      "SELECT revision, detail_level FROM meta LIMIT 1"
  ).fetchone()
  if meta_row is None:
    return None
  prev_rev = int(meta_row[0] or 0)
  prev_detail_level = str(meta_row[1] or "")

  bodies: dict[str, Any] = {}
  name_counts: dict[str, int] = {}
  body_rows = conn.execute(
      "SELECT body_id, name, volume_mm3, area_mm2, centroid_x, centroid_y,"
      " centroid_z, min_x, min_y, min_z, max_x, max_y, max_z, face_count,"
      " edge_count, extra_json FROM bodies"
  ).fetchall()
  body_rows.sort(key=lambda r: _natural_sort_key(str(r[0] or "")))
  for row in body_rows:
    raw_name = str(row[1] or row[0] or "body")
    name_counts[raw_name] = name_counts.get(raw_name, 0) + 1
    part_key = (
        raw_name
        if name_counts[raw_name] == 1
        else f"{raw_name}#{name_counts[raw_name]}"
    )
    body_payload: dict[str, Any] = {
        "volume_mm3": row[2],
        "area_mm2": row[3],
        "centroid_x": row[4],
        "centroid_y": row[5],
        "centroid_z": row[6],
        "min_x": row[7],
        "min_y": row[8],
        "min_z": row[9],
        "max_x": row[10],
        "max_y": row[11],
        "max_z": row[12],
        "face_count": row[13],
        "edge_count": row[14],
    }
    if row[15]:
      with contextlib.suppress(ValueError, TypeError):
        extra = json.loads(str(row[15]))
        if isinstance(extra, Mapping) and extra.get("principal_moments"):
          body_payload["principal_moments"] = extra["principal_moments"]
    bodies[part_key] = change_footprint.signature_from_body_row(body_payload)

  features: list[dict[str, Any]] = []
  for row in conn.execute(
      "SELECT feat_id, name, feat_type, suppressed, error_status"
      " FROM features ORDER BY order_idx, feat_id"
  ).fetchall():
    features.append({
        "feat_id": str(row[0] or ""),
        "name": str(row[1] or ""),
        "feat_type": str(row[2] or ""),
        "suppressed": bool(row[3]),
        "error_status": str(row[4] or ""),
    })

  faces: list[dict[str, Any]] = []
  face_cnt = int(conn.execute("SELECT COUNT(*) FROM faces").fetchone()[0])
  if 0 < face_cnt <= MAX_AUTO_FACES:
    for row in conn.execute(
        "SELECT surf_type, area_mm2, origin_x, origin_y, origin_z,"
        " axis_x, axis_y, axis_z, radius_mm, diameter_mm,"
        " min_x, min_y, min_z, max_x, max_y, max_z, extra_json FROM faces"
    ).fetchall():
      face_dict: dict[str, Any] = {
          "surf_type": str(row[0] or ""),
          "area_mm2": row[1],
          "origin_x": row[2],
          "origin_y": row[3],
          "origin_z": row[4],
          "axis_x": row[5],
          "axis_y": row[6],
          "axis_z": row[7],
          "radius_mm": row[8],
          "diameter_mm": row[9],
          "min_x": row[10],
          "min_y": row[11],
          "min_z": row[12],
          "max_x": row[13],
          "max_y": row[14],
          "max_z": row[15],
      }
      if row[16]:
        with contextlib.suppress(ValueError, TypeError):
          fextra = json.loads(str(row[16]))
          if isinstance(fextra, Mapping):
            if fextra.get("half_angle_rad") is not None:
              face_dict["half_angle_rad"] = fextra["half_angle_rad"]
            if fextra.get("major_radius_mm") is not None:
              face_dict["major_radius_mm"] = fextra["major_radius_mm"]
      faces.append(face_dict)

  if face_cnt > MAX_AUTO_FACES:
    faces_omitted_reason = "capped_over_max_auto_faces"
  elif face_cnt == 0:
    faces_omitted_reason = (
        "summary_no_faces"
        if prev_detail_level == "summary"
        else "no_faces_recorded"
    )
  else:
    faces_omitted_reason = ""

  return {
      "revision": prev_rev,
      "detail_level": prev_detail_level,
      "face_count": face_cnt,
      "faces_omitted_reason": faces_omitted_reason,
      "bodies": bodies,
      "features": features,
      "faces": faces,
  }


def _read_revision_state_from_db(db_path: str) -> dict[str, Any] | None:
  """Reads body signatures, features, and analytic faces from a prior snapshot."""
  if not db_path or not os.path.isfile(db_path):
    return None
  try:
    prev_conn = _connect_sqlite_readonly(db_path)
  except sqlite3.Error:
    return None
  try:
    return _read_revision_state_from_conn(prev_conn)
  except sqlite3.Error:
    return None
  finally:
    prev_conn.close()


def _empty_model_db_hint(adapter: str) -> str:
  """Returns an actionable indexing hint when no snapshot is indexed yet."""
  adp_low = str(adapter or "").strip().lower()
  adapter_index_hints = {
      "allegro": (
          "Run allegro_inspect_board_and_stackup (or pass refresh=True with an"
          " active Allegro session) to index the board first."
      ),
      "solidworks": (
          "Run sw_inspect_brep_and_dfm (or pass refresh=True with an active"
          " SOLIDWORKS session) to index the model first."
      ),
      "nx": (
          "Run nx_inspect_brep_and_dfm (or pass refresh=True with an active NX"
          " session) to index the model first."
      ),
      "creo": (
          "Run creo_inspect_brep_and_dfm (or pass refresh=True with an active"
          " Creo session) to index the model first."
      ),
      "autodesk": (
          "Run autodesk_inspect_brep_and_dfm (or pass refresh=True with an"
          " active Inventor/Fusion session) to index the model first."
      ),
      "catia": (
          "Run catia_inspect_and_export (or pass refresh=True with an active"
          " CATIA session) to index the model first."
      ),
      "opensource": (
          "Pass file_path='/path/to/model.step' (or .kicad_pcb) to index a"
          " local file."
      ),
  }
  return adapter_index_hints.get(
      adp_low,
      "Open/inspect a model or pass refresh=True / file_path=... to index a"
      " snapshot first.",
  )


def _compute_state_diff_payload(
    before_state: Mapping[str, Any],
    after_state: Mapping[str, Any],
    *,
    entry: Mapping[str, Any],
    baseline_mode: str,
    declared_scope: Sequence[str] | None = None,
    shape_tolerance_pct: float = change_footprint.SHAPE_TOLERANCE_PCT,
    position_tolerance_mm: float = change_footprint.POSITION_TOLERANCE_MM,
    extra_fields: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Computes a structured change-footprint payload for two state snapshots."""
  p_faces = before_state.get("faces") or ()
  c_faces = after_state.get("faces") or ()
  if p_faces and c_faces:
    face_diff: dict[str, Any] | None = brep_features.diff_face_sets(
        p_faces, c_faces
    )
  elif (
      p_faces
      or c_faces
      or before_state.get("face_count", 0) > MAX_AUTO_FACES
      or after_state.get("face_count", 0) > MAX_AUTO_FACES
      or before_state.get("faces_omitted_reason")
      or after_state.get("faces_omitted_reason")
  ):
    reasons = [
        reason
        for reason in (
            before_state.get("faces_omitted_reason"),
            after_state.get("faces_omitted_reason"),
        )
        if reason
    ]
    face_diff = {
        "skipped": True,
        "reason": reasons[0] if reasons else "asymmetric_face_sets",
        "before_face_count": before_state.get("face_count", 0),
        "after_face_count": after_state.get("face_count", 0),
    }
  else:
    face_diff = None

  report = change_footprint.compute_change_footprint(
      before_state.get("bodies") or {},
      after_state.get("bodies") or {},
      before_features=before_state.get("features") or (),
      after_features=after_state.get("features") or (),
      declared_scope=declared_scope,
      shape_tolerance_pct=shape_tolerance_pct,
      position_tolerance_mm=position_tolerance_mm,
  )
  out: dict[str, Any] = {
      "status": "ok",
      "ok": True,
      "adapter": entry["adapter"],
      "doc_key": entry["doc_key"],
      "doc_path": entry["doc_path"],
      "baseline_mode": baseline_mode,
      "before_revision": before_state.get("revision"),
      "after_revision": after_state.get("revision"),
      **report,
  }
  if extra_fields:
    out.update(extra_fields)
  if face_diff is not None:
    out["face_diff"] = face_diff
  return out


def _entry_priority_key(entry: Mapping[str, Any]) -> tuple[bool, float]:
  """Ranks non-baseline active entries ahead of reference baselines."""
  return (
      not bool(entry.get("is_reference_baseline", False)),
      float(entry.get("extracted_at", 0.0)),
  )


class ModelDbStore:
  """Thread-safe manager for per-conversation, multi-tool SQLite model DBs.

  Attributes:
    base_dir: Owner-only (`0700`) root directory outside CitC holding `.sqlite3`
      snapshot files.
  """

  def __init__(self, base_dir: str = "") -> None:
    """Initializes the store under an owner-only local scratch directory."""
    if base_dir and _is_citc_path(base_dir):
      raise PermissionError(
          f"Refusing to store CAD model SQLite DBs inside CitC: {base_dir!r}"
      )
    self.base_dir = (
        registry.ensure_owner_only_scratch_tree(
            base_dir, fallback_prefix="gemcad_model_db_"
        )
        if base_dir
        else _default_base_dir()
    )
    self._lock = threading.RLock()
    # Maps (conversation_id, adapter, doc_key) -> entry metadata dict.
    self._entries: dict[tuple[str, str, str], dict[str, Any]] = {}
    # Maps (conversation_id, adapter) -> monotonically increasing revision.
    self._adapter_rev: dict[tuple[str, str], int] = {}
    # Maps (conversation_id, adapter) -> most recently active doc_key.
    self._adapter_active: dict[tuple[str, str], str] = {}
    # Maps conversation_id -> most recently active (adapter, doc_key).
    self._last_active: dict[str, tuple[str, str]] = {}
    # Maps (conversation_id, adapter, doc_key) -> previous/current revision data.
    self._revision_history: dict[tuple[str, str, str], dict[str, Any]] = {}
    # Conversations already hydrated from existing SQLite files under base_dir.
    self._hydrated_convs: set[str] = set()

  def _hydrate_conversation_from_disk(self, conversation_id: str) -> None:
    """Loads persisted SQLite snapshot metadata for `conversation_id`."""
    with self._lock:
      if conversation_id in self._hydrated_convs:
        return
      self._hydrated_convs.add(conversation_id)
      conv_slug = _sanitize_slug(conversation_id, "default")
      conv_dir = os.path.join(self.base_dir, conv_slug)
      if not os.path.isdir(conv_dir):
        return
      try:
        names = sorted(os.listdir(conv_dir))
      except OSError:
        return
      best_active: tuple[tuple[bool, float], str, str] | None = None
      best_by_adapter: dict[str, tuple[tuple[bool, float], str]] = {}
      for fname in names:
        if not fname.endswith(".sqlite3"):
          continue
        full_path = os.path.join(conv_dir, fname)
        if not os.path.isfile(full_path):
          continue
        with contextlib.suppress(sqlite3.Error, ValueError, OSError):
          conn = _connect_sqlite_readonly(full_path)
          try:
            row = conn.execute(
                "SELECT doc_key, adapter, doc_path, doc_type, domain, units,"
                " coord_frame, revision, source_fingerprint, detail_level,"
                " is_dirty, extracted_at, partial_load_count FROM meta LIMIT 1"
            ).fetchone()
            has_rtree = bool(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE name = 'bbox_rtree'"
                    " LIMIT 1"
                ).fetchone()
            )
            faces_capped = False
            total_faces: int | None = None
            is_reference_baseline = False
            for nm_key in (
                "faces_capped",
                "total_faces",
                "is_reference_baseline",
            ):
              nm_row = conn.execute(
                  "SELECT value_json FROM native_metadata WHERE key = ?",
                  (nm_key,),
              ).fetchone()
              if nm_row and nm_row[0] is not None:
                with contextlib.suppress(ValueError):
                  parsed_nm = json.loads(str(nm_row[0]))
                  if nm_key == "faces_capped":
                    faces_capped = bool(parsed_nm)
                  elif nm_key == "total_faces":
                    total_faces = _safe_int(parsed_nm)
                  else:
                    is_reference_baseline = bool(parsed_nm)
            row_counts: dict[str, int] = {}
            for tbl in (
                "components",
                "bodies",
                "features",
                "parameters",
                "faces",
                "mates_constraints",
                "ecad_layers",
                "ecad_components",
                "ecad_nets",
                "ecad_drcs",
            ):
              with contextlib.suppress(sqlite3.Error):
                cnt_row = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()
                if cnt_row is not None:
                  row_counts[tbl] = int(cnt_row[0])
          finally:
            conn.close()
          if not row:
            continue
          doc_key = str(row[0] or "").strip()
          adp = str(row[1] or "unknown").strip().lower()
          if not doc_key:
            continue
          rev = int(row[7] or 1)
          ext_at = float(row[11] or 0.0)
          entry_key = (conversation_id, adp, doc_key)
          if entry_key not in self._entries:
            self._entries[entry_key] = {
                "conversation_id": conversation_id,
                "adapter": adp,
                "doc_key": doc_key,
                "doc_path": str(row[2] or ""),
                "doc_type": str(row[3] or "unknown"),
                "domain": str(row[4] or "mcad"),
                "units": str(row[5] or "mm"),
                "coord_frame": str(row[6] or "model_world_mm"),
                "revision": rev,
                "source_fingerprint": str(row[8] or ""),
                "detail_level": str(row[9] or "summary"),
                "faces_capped": faces_capped,
                "total_faces": total_faces,
                "is_dirty": bool(row[10]),
                "dirty_reason": "",
                "extracted_at": ext_at,
                "partial_load_count": int(row[12] or 0),
                "has_rtree": has_rtree,
                "is_reference_baseline": is_reference_baseline,
                "row_counts": row_counts,
                "db_path": full_path,
            }
          prev_rev = int(self._adapter_rev.get((conversation_id, adp), 0))
          if rev > prev_rev:
            self._adapter_rev[(conversation_id, adp)] = rev
          prio = (not is_reference_baseline, ext_at)
          prev_adp_best = best_by_adapter.get(adp)
          if prev_adp_best is None or prio > prev_adp_best[0]:
            best_by_adapter[adp] = (prio, doc_key)
          if best_active is None or prio > best_active[0]:
            best_active = (prio, adp, doc_key)
      for adp, (_, dkey) in best_by_adapter.items():
        if (conversation_id, adp) not in self._adapter_active:
          self._adapter_active[(conversation_id, adp)] = dkey
      if best_active is not None and conversation_id not in self._last_active:
        self._last_active[conversation_id] = (best_active[1], best_active[2])

  def _db_path(self, conversation_id: str, adapter: str, doc_key: str) -> str:
    conv_slug = _sanitize_slug(conversation_id, "default")
    conv_dir = registry.ensure_owner_only_scratch_tree(
        self.base_dir,
        (conv_slug,),
        fallback_prefix="gemcad_model_db_conv_",
    )
    raw_key = f"{adapter}_{doc_key}"
    file_slug = _sanitize_slug(raw_key, "model")
    if len(raw_key) > 48:
      key_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:10]
      file_slug = f"{file_slug[:37]}_{key_hash}"
    return os.path.join(conv_dir, f"{file_slug}.sqlite3")

  def write_snapshot(
      self,
      conversation_id: str,
      adapter: str,
      snapshot: Mapping[str, Any],
      *,
      doc_key: str = "",
      set_active: bool = True,
  ) -> dict[str, Any]:
    """Atomically writes a normalized MCAD/ECAD snapshot into SQLite.

    Args:
      conversation_id: Active conversation/session ID.
      adapter: Owning adapter name (`nx`, `solidworks`, `creo`, `onshape`,
        `autodesk`, `opensource`, `allegro`, etc.).
      snapshot: Normalized dictionary containing optional keys `doc_path`,
        `doc_type`, `domain`, `units`, `coord_frame`, `source_fingerprint`,
        `detail_level`, `native_metadata`, `components`, `bodies`, `features`,
        `parameters`, `faces`, `mates_constraints`, `ecad_layers`,
        `ecad_components`, `ecad_nets`, `ecad_drcs`.
      doc_key: Optional stable document key; defaults to derived key from
        `adapter` and `doc_path`.
      set_active: Whether to update `_last_active` for this conversation
        (defaults to True; set False when indexing reference baselines).

    Returns:
      Summary dict with `db_path`, `adapter`, `doc_key`, `revision`,
      `row_counts`, `has_rtree`, and `partial_load_count`.
    """
    adp = str(adapter or "unknown").strip().lower()
    doc_path = str(snapshot.get("doc_path") or "").strip()
    eff_key = doc_key.strip() or _doc_key_for(adp, doc_path)
    with self._lock:
      self._hydrate_conversation_from_disk(conversation_id)
      entry_key = (conversation_id, adp, eff_key)
      prev = self._entries.get(entry_key, {})
      db_path = prev.get("db_path") or self._db_path(
          conversation_id, adp, eff_key
      )
      prev_rev_state = (
          _read_revision_state_from_db(db_path)
          if os.path.isfile(db_path)
          else None
      )
      prev_adp_rev = int(self._adapter_rev.get((conversation_id, adp), 0))
      disk_rev = (
          int(prev_rev_state.get("revision") or 0)
          if prev_rev_state is not None
          else 0
      )
      revision = max(int(prev.get("revision", 0)), prev_adp_rev, disk_rev) + 1
      self._adapter_rev[(conversation_id, adp)] = revision
      prev_pinned_baseline: dict[str, Any] | None = None
      if os.path.isfile(db_path):
        with contextlib.suppress(sqlite3.Error, ValueError):
          p_conn = _connect_sqlite_readonly(db_path)
          try:
            p_row = p_conn.execute(
                "SELECT value_json FROM native_metadata"
                " WHERE key = 'pinned_baseline_state'"
            ).fetchone()
            if p_row and p_row[0]:
              parsed_pin = json.loads(str(p_row[0]))
              if isinstance(parsed_pin, dict):
                prev_pinned_baseline = parsed_pin
          finally:
            p_conn.close()
      tmp_path = f"{db_path}.tmp.{os.getpid()}.{time.time_ns()}"
      extracted_at = time.time()

      components = list(snapshot.get("components") or ())
      bodies = list(snapshot.get("bodies") or ())
      features = list(snapshot.get("features") or ())
      parameters = list(snapshot.get("parameters") or ())
      faces = list(snapshot.get("faces") or ())
      mates = list(snapshot.get("mates_constraints") or ())
      ecad_layers = list(snapshot.get("ecad_layers") or ())
      ecad_components = list(snapshot.get("ecad_components") or ())
      ecad_nets = list(snapshot.get("ecad_nets") or ())
      ecad_drcs = list(snapshot.get("ecad_drcs") or ())
      native_meta = (
          dict(snapshot.get("native_metadata") or {})
          if isinstance(snapshot.get("native_metadata"), Mapping)
          else {}
      )

      partial_load_count = sum(
          1
          for c in components
          if isinstance(c, Mapping)
          and str(c.get("load_state") or "full").strip().lower()
          in ("partial", "lightweight", "unloaded")
      )

      domain = str(snapshot.get("domain") or "").strip().lower()
      if not domain:
        domain = (
            "ecad"
            if (ecad_layers or ecad_components or ecad_nets or ecad_drcs)
            and not (bodies or features or faces)
            else "mcad"
        )
      doc_type = str(snapshot.get("doc_type") or "").strip()
      units = str(snapshot.get("units") or "mm").strip() or "mm"
      coord_frame = (
          str(snapshot.get("coord_frame") or "world_asm").strip() or "world_asm"
      )
      detail_level = (
          str(snapshot.get("detail_level") or "").strip()
          or ("faces" if faces else "summary")
      )
      fingerprint = str(snapshot.get("source_fingerprint") or "").strip()
      initial_dirty = bool(snapshot.get("is_dirty", False))
      dirty_reason = str(snapshot.get("dirty_reason") or "").strip() or (
          "partial_passive_snapshot" if initial_dirty else ""
      )

      is_reference_baseline = not bool(set_active)
      try:
        conn = sqlite3.connect(tmp_path)
        try:
          has_rtree = _init_db_schema(conn)
          with conn:
            conn.execute(
                "INSERT OR REPLACE INTO meta VALUES "
                "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    eff_key,
                    adp,
                    doc_path,
                    doc_type,
                    domain,
                    units,
                    coord_frame,
                    revision,
                    fingerprint,
                    detail_level,
                    1 if initial_dirty else 0,
                    extracted_at,
                    partial_load_count,
                ),
            )
            for mk, mv in native_meta.items():
              conn.execute(
                  "INSERT OR REPLACE INTO native_metadata(key, value_json) "
                  "VALUES (?, ?)",
                  (str(mk), _safe_json(mv)),
              )
            conn.execute(
                "INSERT OR REPLACE INTO native_metadata(key, value_json) "
                "VALUES (?, ?)",
                ("is_reference_baseline", _safe_json(is_reference_baseline)),
            )

            bbox_rows: list[
                tuple[str, str, float, float, float, float, float, float]
            ] = []

            for idx, comp in enumerate(components):
              if not isinstance(comp, Mapping):
                continue
              cid = str(
                  comp.get("comp_id") or comp.get("name") or f"comp_{idx}"
              )
              bb = _parse_bbox6(comp.get("bbox") or comp.get("bounding_box_mm"))
              lo_x, lo_y, lo_z, hi_x, hi_y, hi_z = (
                  bb if bb is not None else (None, None, None, None, None, None)
              )
              dx = (
                  round(hi_x - lo_x, 4)
                  if lo_x is not None and hi_x is not None
                  else _safe_float(comp.get("dx_mm"))
              )
              dy = (
                  round(hi_y - lo_y, 4)
                  if lo_y is not None and hi_y is not None
                  else _safe_float(comp.get("dy_mm"))
              )
              dz = (
                  round(hi_z - lo_z, 4)
                  if lo_z is not None and hi_z is not None
                  else _safe_float(comp.get("dz_mm"))
              )
              conn.execute(
                  "INSERT OR REPLACE INTO components VALUES "
                  "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (
                      cid,
                      str(comp.get("parent_id") or ""),
                      str(comp.get("name") or cid),
                      str(comp.get("native_id") or ""),
                      str(comp.get("part_path") or ""),
                      1 if comp.get("suppressed") else 0,
                      str(comp.get("load_state") or "full"),
                      str(comp.get("coord_frame") or coord_frame),
                      _safe_json(comp.get("transform_4x4"))
                      if comp.get("transform_4x4") is not None
                      else str(comp.get("transform_4x4_json") or ""),
                      lo_x,
                      lo_y,
                      lo_z,
                      hi_x,
                      hi_y,
                      hi_z,
                      dx,
                      dy,
                      dz,
                      _safe_float(comp.get("mass_g")),
                      _safe_float(comp.get("volume_mm3")),
                      str(comp.get("material") or ""),
                      _safe_json(comp.get("extra") or {}),
                  ),
              )
              if bb is not None:
                bbox_rows.append(
                    ("component", cid, bb[0], bb[3], bb[1], bb[4], bb[2], bb[5])
                )

            for idx, body in enumerate(bodies):
              if not isinstance(body, Mapping):
                continue
              bid = str(
                  body.get("body_id")
                  or body.get("native_id")
                  or body.get("name")
                  or f"body_{idx}"
              )
              bb = _parse_bbox6(
                  body.get("bbox")
                  or body.get("bounding_box_mm")
                  or body.get("bounding_box")
              )
              lo_x, lo_y, lo_z, hi_x, hi_y, hi_z = (
                  bb if bb is not None else (None, None, None, None, None, None)
              )
              dims = _as_mapping(body.get("dimensions_mm"))
              dx = (
                  round(hi_x - lo_x, 4)
                  if lo_x is not None and hi_x is not None
                  else _safe_float(dims.get("dx", body.get("dx_mm")))
              )
              dy = (
                  round(hi_y - lo_y, 4)
                  if lo_y is not None and hi_y is not None
                  else _safe_float(dims.get("dy", body.get("dy_mm")))
              )
              dz = (
                  round(hi_z - lo_z, 4)
                  if lo_z is not None and hi_z is not None
                  else _safe_float(dims.get("dz", body.get("dz_mm")))
              )
              cent = body.get("centroid_mm")
              cx = (
                  _safe_float(cent[0])
                  if isinstance(cent, (list, tuple)) and len(cent) >= 3
                  else _safe_float(body.get("centroid_x"))
              )
              cy = (
                  _safe_float(cent[1])
                  if isinstance(cent, (list, tuple)) and len(cent) >= 3
                  else _safe_float(body.get("centroid_y"))
              )
              cz = (
                  _safe_float(cent[2])
                  if isinstance(cent, (list, tuple)) and len(cent) >= 3
                  else _safe_float(body.get("centroid_z"))
              )
              raw_body_extra = body.get("extra")
              body_extra = (
                  dict(raw_body_extra)
                  if isinstance(raw_body_extra, Mapping)
                  else {}
              )
              if body.get("principal_moments") is not None:
                body_extra["principal_moments"] = body["principal_moments"]
              conn.execute(
                  "INSERT OR REPLACE INTO bodies VALUES (?, ?, ?, ?, ?, ?, ?,"
                  " ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (
                      bid,
                      str(body.get("comp_id") or ""),
                      str(body.get("name") or bid),
                      str(
                          body.get("native_id")
                          or body.get("journal_identifier")
                          or ""
                      ),
                      1 if body.get("is_solid", True) else 0,
                      str(body.get("coord_frame") or coord_frame),
                      _safe_float(body.get("volume_mm3")),
                      _safe_float(body.get("area_mm2")),
                      _safe_float(body.get("mass_g")),
                      cx,
                      cy,
                      cz,
                      lo_x,
                      lo_y,
                      lo_z,
                      hi_x,
                      hi_y,
                      hi_z,
                      dx,
                      dy,
                      dz,
                      _safe_int(body.get("face_count")),
                      _safe_int(body.get("edge_count")),
                      _safe_json(body_extra),
                  ),
              )
              if bb is not None:
                bbox_rows.append(
                    ("body", bid, bb[0], bb[3], bb[1], bb[4], bb[2], bb[5])
                )

            for idx, feat in enumerate(features):
              if not isinstance(feat, Mapping):
                continue
              fid = str(
                  feat.get("feat_id")
                  or feat.get("native_id")
                  or feat.get("journal_identifier")
                  or feat.get("feature_id")
                  or feat.get("name")
                  or f"feat_{idx}"
              )
              bb = _parse_bbox6(feat.get("bbox") or feat.get("bounding_box_mm"))
              lo_x, lo_y, lo_z, hi_x, hi_y, hi_z = (
                  bb if bb is not None else (None, None, None, None, None, None)
              )
              orig = feat.get("origin_mm") or feat.get("origin")
              ox = (
                  _safe_float(orig[0])
                  if isinstance(orig, (list, tuple)) and len(orig) >= 3
                  else _safe_float(feat.get("origin_x"))
              )
              oy = (
                  _safe_float(orig[1])
                  if isinstance(orig, (list, tuple)) and len(orig) >= 3
                  else _safe_float(feat.get("origin_y"))
              )
              oz = (
                  _safe_float(orig[2])
                  if isinstance(orig, (list, tuple)) and len(orig) >= 3
                  else _safe_float(feat.get("origin_z"))
              )
              dvec = feat.get("direction") or feat.get("dir")
              vx = (
                  _safe_float(dvec[0])
                  if isinstance(dvec, (list, tuple)) and len(dvec) >= 3
                  else _safe_float(feat.get("dir_x"))
              )
              vy = (
                  _safe_float(dvec[1])
                  if isinstance(dvec, (list, tuple)) and len(dvec) >= 3
                  else _safe_float(feat.get("dir_y"))
              )
              vz = (
                  _safe_float(dvec[2])
                  if isinstance(dvec, (list, tuple)) and len(dvec) >= 3
                  else _safe_float(feat.get("dir_z"))
              )
              conn.execute(
                  "INSERT OR REPLACE INTO features VALUES "
                  "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (
                      fid,
                      str(feat.get("comp_id") or ""),
                      int(feat.get("order_idx", idx)),
                      str(feat.get("name") or fid),
                      str(
                          feat.get("native_id")
                          or feat.get("journal_identifier")
                          or feat.get("feature_id")
                          or ""
                      ),
                      str(
                          feat.get("feat_type")
                          or feat.get("feature_type")
                          or feat.get("type_name")
                          or feat.get("type")
                          or ""
                      ),
                      1 if feat.get("suppressed") else 0,
                      str(
                          feat.get("error_status")
                          or feat.get("status")
                          or ""
                      ),
                      _safe_json(feat.get("parent_ids") or []),
                      ox,
                      oy,
                      oz,
                      vx,
                      vy,
                      vz,
                      lo_x,
                      lo_y,
                      lo_z,
                      hi_x,
                      hi_y,
                      hi_z,
                      _safe_json(feat.get("extra") or {}),
                  ),
              )
              if bb is not None:
                bbox_rows.append(
                    ("feature", fid, bb[0], bb[3], bb[1], bb[4], bb[2], bb[5])
                )

            for idx, param in enumerate(parameters):
              if not isinstance(param, Mapping):
                continue
              pname = str(param.get("name") or f"param_{idx}")
              pid = str(param.get("param_id") or f"{param.get('comp_id', '')}:{pname}")
              val_num = _safe_float(param.get("value_num", param.get("value")))
              val_txt = str(
                  param.get("value_text")
                  if param.get("value_text") is not None
                  else ("" if val_num is not None else param.get("value", ""))
              )
              conn.execute(
                  "INSERT OR REPLACE INTO parameters VALUES "
                  "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (
                      pid,
                      str(param.get("comp_id") or ""),
                      str(param.get("feat_id") or ""),
                      pname,
                      str(
                          param.get("formula_rhs")
                          or param.get("expression")
                          or ""
                      ),
                      val_num,
                      val_txt,
                      str(param.get("units") or ""),
                      str(
                          param.get("native_units")
                          or param.get("units")
                          or ""
                      ),
                      1 if param.get("is_driven") else 0,
                      str(param.get("owner_type") or ""),
                      _safe_json(param.get("extra") or {}),
                  ),
              )

            valid_faces = [f for f in faces if isinstance(f, Mapping)]
            annotated_faces = (
                brep_features.assign_stable_face_ids(valid_faces)
                if valid_faces
                else []
            )
            for idx, face in enumerate(annotated_faces):
              fc_id = str(
                  face.get("face_id")
                  or face.get("native_id")
                  or f"face_{idx}"
              )
              bb = _parse_bbox6(face.get("bbox") or face.get("bounding_box_mm"))
              lo_x, lo_y, lo_z, hi_x, hi_y, hi_z = (
                  bb if bb is not None else (None, None, None, None, None, None)
              )
              orig = face.get("origin_mm") or face.get("center_mm") or face.get("origin")
              ox = (
                  _safe_float(orig[0])
                  if isinstance(orig, (list, tuple)) and len(orig) >= 3
                  else _safe_float(face.get("origin_x"))
              )
              oy = (
                  _safe_float(orig[1])
                  if isinstance(orig, (list, tuple)) and len(orig) >= 3
                  else _safe_float(face.get("origin_y"))
              )
              oz = (
                  _safe_float(orig[2])
                  if isinstance(orig, (list, tuple)) and len(orig) >= 3
                  else _safe_float(face.get("origin_z"))
              )
              axis = face.get("axis") or face.get("normal")
              ax = (
                  _safe_float(axis[0])
                  if isinstance(axis, (list, tuple)) and len(axis) >= 3
                  else _safe_float(face.get("axis_x"))
              )
              ay = (
                  _safe_float(axis[1])
                  if isinstance(axis, (list, tuple)) and len(axis) >= 3
                  else _safe_float(face.get("axis_y"))
              )
              az = (
                  _safe_float(axis[2])
                  if isinstance(axis, (list, tuple)) and len(axis) >= 3
                  else _safe_float(face.get("axis_z"))
              )
              rad = _safe_float(face.get("radius_mm"))
              dia = _safe_float(face.get("diameter_mm"))
              if rad is None and dia is not None:
                rad = round(dia * 0.5, 6)
              if dia is None and rad is not None:
                dia = round(rad * 2.0, 6)
              raw_face_extra = face.get("extra")
              face_extra = (
                  dict(raw_face_extra)
                  if isinstance(raw_face_extra, Mapping)
                  else {}
              )
              if face.get("stable_id"):
                face_extra.setdefault("stable_id", face["stable_id"])
                face_extra.setdefault(
                    "id_parametric", bool(face.get("id_parametric", False))
                )
              if face.get("id_ambiguous"):
                face_extra["id_ambiguous"] = True
              if face.get("half_angle_rad") is not None:
                face_extra["half_angle_rad"] = _safe_float(
                    face.get("half_angle_rad")
                )
              if face.get("major_radius_mm") is not None:
                face_extra["major_radius_mm"] = _safe_float(
                    face.get("major_radius_mm")
                )
              conn.execute(
                  "INSERT OR REPLACE INTO faces VALUES (?, ?, ?, ?, ?, ?, ?, ?,"
                  " ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (
                      fc_id,
                      str(face.get("body_id") or ""),
                      str(face.get("comp_id") or ""),
                      str(face.get("native_id") or ""),
                      str(
                          face.get("surf_type")
                          or face.get("surface_type")
                          or ""
                      ),
                      str(face.get("coord_frame") or coord_frame),
                      _safe_float(face.get("area_mm2")),
                      ox,
                      oy,
                      oz,
                      ax,
                      ay,
                      az,
                      rad,
                      dia,
                      lo_x,
                      lo_y,
                      lo_z,
                      hi_x,
                      hi_y,
                      hi_z,
                      _safe_json(face_extra),
                  ),
              )
              if bb is not None:
                bbox_rows.append(
                    ("face", fc_id, bb[0], bb[3], bb[1], bb[4], bb[2], bb[5])
                )

            for idx, mate in enumerate(mates):
              if not isinstance(mate, Mapping):
                continue
              mid = str(mate.get("mate_id") or mate.get("name") or f"mate_{idx}")
              conn.execute(
                  "INSERT OR REPLACE INTO mates_constraints VALUES "
                  "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (
                      mid,
                      str(mate.get("asm_comp_id") or ""),
                      str(mate.get("name") or mid),
                      str(mate.get("native_id") or ""),
                      str(mate.get("mate_type") or mate.get("type") or ""),
                      str(mate.get("comp_a") or ""),
                      str(mate.get("comp_b") or ""),
                      str(mate.get("status") or ""),
                      _safe_float(mate.get("value_num", mate.get("value"))),
                      str(mate.get("units") or ""),
                      _safe_json(mate.get("extra") or {}),
                  ),
              )

            for etype, eid, x0, x1, y0, y1, z0, z1 in bbox_rows:
              cur = conn.execute(
                  "INSERT INTO bbox_index"
                  "(entity_type, entity_id, min_x, max_x, min_y, max_y, min_z, max_z) "
                  "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                  (etype, eid, x0, x1, y0, y1, z0, z1),
              )
              if has_rtree and cur.lastrowid is not None:
                conn.execute(
                    "INSERT INTO bbox_rtree"
                    "(id, min_x, max_x, min_y, max_y, min_z, max_z) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (cur.lastrowid, x0, x1, y0, y1, z0, z1),
                )

            for idx, lyr in enumerate(ecad_layers):
              if not isinstance(lyr, Mapping):
                continue
              lid = str(lyr.get("layer_id") or lyr.get("name") or f"layer_{idx}")
              conn.execute(
                  "INSERT OR REPLACE INTO ecad_layers VALUES "
                  "(?, ?, ?, ?, ?, ?, ?, ?)",
                  (
                      lid,
                      str(lyr.get("name") or lid),
                      str(lyr.get("layer_type") or lyr.get("type") or ""),
                      int(lyr.get("order_idx", idx)),
                      _safe_float(lyr.get("thickness_mm")),
                      str(lyr.get("material") or ""),
                      _safe_float(lyr.get("dielectric_const")),
                      _safe_json(lyr.get("extra") or {}),
                  ),
              )

            for idx, ecomp in enumerate(ecad_components):
              if not isinstance(ecomp, Mapping):
                continue
              refdes = str(ecomp.get("refdes") or ecomp.get("name") or f"U{idx}")
              ex0 = _safe_float(ecomp.get("min_x"))
              ey0 = _safe_float(ecomp.get("min_y"))
              ex1 = _safe_float(ecomp.get("max_x"))
              ey1 = _safe_float(ecomp.get("max_y"))
              conn.execute(
                  "INSERT OR REPLACE INTO ecad_components VALUES "
                  "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (
                      refdes,
                      str(ecomp.get("footprint") or ""),
                      str(ecomp.get("part_name") or ""),
                      str(ecomp.get("layer") or ""),
                      _safe_float(ecomp.get("x_mm")),
                      _safe_float(ecomp.get("y_mm")),
                      _safe_float(ecomp.get("rotation_deg")),
                      ex0,
                      ey0,
                      ex1,
                      ey1,
                      _safe_int(ecomp.get("pin_count")),
                      _safe_json(ecomp.get("extra") or {}),
                  ),
              )
              if (
                  ex0 is not None
                  and ex1 is not None
                  and ey0 is not None
                  and ey1 is not None
              ):
                lo_x, hi_x = (ex0, ex1) if ex0 <= ex1 else (ex1, ex0)
                lo_y, hi_y = (ey0, ey1) if ey0 <= ey1 else (ey1, ey0)
                cur = conn.execute(
                    "INSERT INTO bbox_index(entity_type, entity_id, min_x,"
                    " max_x, min_y, max_y, min_z, max_z) VALUES (?, ?, ?, ?, ?,"
                    " ?, ?, ?)",
                    (
                        "ecad_component",
                        refdes,
                        lo_x,
                        hi_x,
                        lo_y,
                        hi_y,
                        0.0,
                        0.0,
                    ),
                )
                if has_rtree and cur.lastrowid is not None:
                  conn.execute(
                      "INSERT INTO bbox_rtree"
                      "(id, min_x, max_x, min_y, max_y, min_z, max_z) "
                      "VALUES (?, ?, ?, ?, ?, ?, ?)",
                      (cur.lastrowid, lo_x, hi_x, lo_y, hi_y, 0.0, 0.0),
                  )

            for idx, net in enumerate(ecad_nets):
              if not isinstance(net, Mapping):
                continue
              nname = str(net.get("name") or f"NET_{idx}")
              nid = str(net.get("net_id") or nname)
              conn.execute(
                  "INSERT OR REPLACE INTO ecad_nets VALUES (?, ?, ?, ?, ?, ?, ?)",
                  (
                      nid,
                      nname,
                      _safe_int(net.get("pin_count")),
                      _safe_int(net.get("cline_count")),
                      _safe_int(net.get("via_count")),
                      _safe_int(net.get("unrouted_count")),
                      _safe_json(net.get("extra") or {}),
                  ),
              )

            for idx, drc in enumerate(ecad_drcs):
              if not isinstance(drc, Mapping):
                continue
              did = str(drc.get("drc_id") or f"drc_{idx}")
              conn.execute(
                  "INSERT OR REPLACE INTO ecad_drcs VALUES "
                  "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (
                      did,
                      str(drc.get("drc_type") or drc.get("type") or ""),
                      str(drc.get("severity") or "error"),
                      str(drc.get("layer") or ""),
                      str(drc.get("net_a") or ""),
                      str(drc.get("net_b") or ""),
                      _safe_float(drc.get("x_mm")),
                      _safe_float(drc.get("y_mm")),
                      _safe_float(drc.get("actual_mm")),
                      _safe_float(drc.get("required_mm")),
                      str(drc.get("description") or ""),
                      _safe_json(drc.get("extra") or {}),
                  ),
              )

            if (
                snapshot.get("preserve_unspecified_ecad_topology")
                and not ecad_layers
                and not ecad_components
                and not ecad_nets
            ):
              _preserve_ecad_topology_from_prev_db(
                  conn, db_path, eff_key, has_rtree=has_rtree
              )

          if prev_pinned_baseline is not None:
            with conn:
              conn.execute(
                  "INSERT OR REPLACE INTO native_metadata(key, value_json)"
                  " VALUES (?, ?)",
                  ("pinned_baseline_state", _safe_json(prev_pinned_baseline)),
              )

          rev_hist_record: dict[str, Any] | None = None
          if prev_rev_state is not None:
            cur_rev_state = _read_revision_state_from_conn(conn)
            if cur_rev_state is not None:
              prev_faces = prev_rev_state["faces"]
              cur_faces = cur_rev_state["faces"]
              if prev_faces and cur_faces:
                face_diff = brep_features.diff_face_sets(prev_faces, cur_faces)
              elif (
                  prev_faces
                  or cur_faces
                  or prev_rev_state.get("face_count", 0) > MAX_AUTO_FACES
                  or cur_rev_state.get("face_count", 0) > MAX_AUTO_FACES
              ):
                reasons = [
                    reason
                    for reason in (
                        prev_rev_state.get("faces_omitted_reason"),
                        cur_rev_state.get("faces_omitted_reason"),
                    )
                    if reason
                ]
                face_diff = {
                    "skipped": True,
                    "reason": reasons[0] if reasons else "asymmetric_face_sets",
                    "before_face_count": prev_rev_state.get("face_count", 0),
                    "after_face_count": cur_rev_state.get("face_count", 0),
                }
              else:
                face_diff = None
              rev_hist_record = {
                  "before_revision": prev_rev_state["revision"],
                  "after_revision": revision,
                  "before_bodies": prev_rev_state["bodies"],
                  "after_bodies": cur_rev_state["bodies"],
                  "before_features": prev_rev_state["features"],
                  "after_features": cur_rev_state["features"],
                  "face_diff": face_diff,
              }
              diff_rep = change_footprint.compute_change_footprint(
                  prev_rev_state["bodies"],
                  cur_rev_state["bodies"],
                  before_features=prev_rev_state["features"],
                  after_features=cur_rev_state["features"],
              )
              diff_rep["before_revision"] = prev_rev_state["revision"]
              diff_rep["after_revision"] = revision
              if face_diff is not None:
                diff_rep["face_diff"] = face_diff
              with conn:
                conn.execute(
                    "INSERT OR REPLACE INTO native_metadata(key, value_json)"
                    " VALUES (?, ?)",
                    ("last_change_footprint", _safe_json(diff_rep)),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO native_metadata(key, value_json)"
                    " VALUES (?, ?)",
                    ("last_revision_history", _safe_json(rev_hist_record)),
                )

          row_counts = {}
          for tbl in _COUNT_TABLES:
            cnt = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
            if cnt > 0:
              row_counts[tbl] = int(cnt)
          # Enable WAL before closing so initial `os.replace` publishes a
          # self-contained WAL database with no lingering sidecars.
          conn.execute("PRAGMA journal_mode=WAL").fetchall()
        finally:
          conn.close()

        _publish_sqlite_snapshot(tmp_path, db_path)
      finally:
        _remove_sqlite_temp_files(tmp_path)

      if rev_hist_record is not None:
        self._revision_history[entry_key] = rev_hist_record

      faces_capped = bool(native_meta.get("faces_capped", False))
      total_faces_val = _safe_int(native_meta.get("total_faces"))
      meta_record = {
          "conversation_id": conversation_id,
          "adapter": adp,
          "doc_key": eff_key,
          "doc_path": doc_path,
          "doc_type": doc_type,
          "domain": domain,
          "units": units,
          "coord_frame": coord_frame,
          "revision": revision,
          "source_fingerprint": fingerprint,
          "detail_level": detail_level,
          "faces_capped": faces_capped,
          "total_faces": total_faces_val,
          "is_dirty": initial_dirty,
          "dirty_reason": dirty_reason,
          "extracted_at": extracted_at,
          "partial_load_count": partial_load_count,
          "has_rtree": has_rtree,
          "is_reference_baseline": is_reference_baseline,
          "row_counts": row_counts,
          "db_path": db_path,
      }
      self._entries[entry_key] = meta_record
      if set_active or (conversation_id, adp) not in self._adapter_active:
        self._adapter_active[(conversation_id, adp)] = eff_key
      if set_active or conversation_id not in self._last_active:
        self._last_active[conversation_id] = (adp, eff_key)
      return dict(meta_record)

  def mark_dirty(
      self,
      conversation_id: str,
      adapter: str,
      *,
      reason: str = "",
      doc_key: str = "",
  ) -> int:
    """Marks indexed model(s) for `(conversation_id, adapter)` dirty lazily.

    Returns the number of snapshots marked dirty.
    """
    adp = str(adapter or "").strip().lower()
    count = 0
    with self._lock:
      self._hydrate_conversation_from_disk(conversation_id)
      for (cid, entry_adp, entry_key), entry in self._entries.items():
        if cid != conversation_id or entry_adp != adp:
          continue
        if doc_key and entry_key != doc_key:
          continue
        entry["is_dirty"] = True
        entry["dirty_reason"] = reason or "model_mutated"
        db_path = str(entry.get("db_path") or "")
        if db_path and os.path.isfile(db_path):
          with contextlib.suppress(sqlite3.Error):
            conn = sqlite3.connect(db_path, timeout=5.0)
            try:
              with conn:
                conn.execute("UPDATE meta SET is_dirty = 1")
            finally:
              conn.close()
        count += 1
    return count

  def get_entry(
      self,
      conversation_id: str,
      adapter: str = "",
      doc_key: str = "",
  ) -> dict[str, Any] | None:
    """Returns metadata for the matching or most recently active snapshot."""
    adp = str(adapter or "").strip().lower()
    with self._lock:
      self._hydrate_conversation_from_disk(conversation_id)
      if adp and doc_key:
        hit = self._entries.get((conversation_id, adp, doc_key))
        return dict(hit) if hit is not None else None
      if adp:
        active_key = self._adapter_active.get((conversation_id, adp))
        if active_key:
          hit = self._entries.get((conversation_id, adp, active_key))
          if hit is not None:
            return dict(hit)
        cands = [
            e
            for (cid, e_adp, _), e in self._entries.items()
            if cid == conversation_id and e_adp == adp
        ]
        if not cands:
          return None
        cands.sort(key=_entry_priority_key, reverse=True)
        return dict(cands[0])
      last = self._last_active.get(conversation_id)
      if last is not None:
        hit = self._entries.get((conversation_id, last[0], last[1]))
        if hit is not None:
          return dict(hit)
      cands = [
          e for (cid, _, _), e in self._entries.items() if cid == conversation_id
      ]
      if not cands:
        return None
      cands.sort(key=_entry_priority_key, reverse=True)
      return dict(cands[0])

  def list_models(self, conversation_id: str) -> list[dict[str, Any]]:
    """Lists all indexed models in `conversation_id` across all adapters."""
    with self._lock:
      self._hydrate_conversation_from_disk(conversation_id)
      out = [
          {
              "adapter": e["adapter"],
              "doc_key": e["doc_key"],
              "doc_path": e["doc_path"],
              "doc_type": e["doc_type"],
              "domain": e["domain"],
              "units": e["units"],
              "coord_frame": e["coord_frame"],
              "revision": e["revision"],
              "detail_level": e["detail_level"],
              "is_dirty": bool(e["is_dirty"]),
              "partial_load_count": int(e["partial_load_count"]),
              "row_counts": dict(e["row_counts"]),
              "extracted_at": e["extracted_at"],
          }
          for (cid, _, _), e in self._entries.items()
          if cid == conversation_id
      ]
      out.sort(key=lambda x: float(x.get("extracted_at", 0.0)), reverse=True)
      return out

  def pin_baseline(
      self,
      conversation_id: str,
      *,
      adapter: str = "",
      doc_key: str = "",
  ) -> dict[str, Any]:
    """Pins the current indexed revision as a persistent multi-edit baseline."""
    entry = self.get_entry(conversation_id, adapter=adapter, doc_key=doc_key)
    if entry is None:
      hint = _empty_model_db_hint(adapter)
      return {
          "status": "empty",
          "ok": False,
          "indexed": False,
          "error": (
              "No model snapshot is indexed yet to pin as baseline"
              + (f" (adapter={adapter!r})" if adapter else "")
              + f". {hint}"
          ),
          "next_action": hint,
          "indexed_models": self.list_models(conversation_id),
      }
    db_path = str(entry.get("db_path") or "")
    cur_state = _read_revision_state_from_db(db_path)
    if cur_state is None:
      return {
          "status": "error",
          "ok": False,
          "error": f"Unable to read snapshot state from {db_path!r}.",
      }
    try:
      conn = sqlite3.connect(db_path, timeout=5.0)
      try:
        with conn:
          conn.execute(
              "INSERT OR REPLACE INTO native_metadata(key, value_json)"
              " VALUES (?, ?)",
              ("pinned_baseline_state", _safe_json(cur_state)),
          )
      finally:
        conn.close()
    except sqlite3.Error as exc:
      return {
          "status": "error",
          "ok": False,
          "error": f"Failed to persist pinned baseline to {db_path!r}: {exc}",
      }
    return {
        "status": "ok",
        "ok": True,
        "adapter": entry["adapter"],
        "doc_key": entry["doc_key"],
        "doc_path": entry["doc_path"],
        "pinned_revision": cur_state["revision"],
        "body_count": len(cur_state["bodies"]),
        "feature_count": len(cur_state["features"]),
        "face_count": len(cur_state["faces"]),
        "message": (
            f"Pinned revision {cur_state['revision']} as persistent baseline"
            " for multi-edit `action='diff'` audits."
        ),
    }

  def diff_last_revision(
      self,
      conversation_id: str,
      *,
      adapter: str = "",
      doc_key: str = "",
      declared_scope: Sequence[str] | None = None,
      shape_tolerance_pct: float = change_footprint.SHAPE_TOLERANCE_PCT,
      position_tolerance_mm: float = change_footprint.POSITION_TOLERANCE_MM,
  ) -> dict[str, Any]:
    """Computes the change footprint against a pinned baseline or last revision.

    Persists revision history in SQLite `native_metadata` so `action='diff'`
    survives MCP server reloads and multi-step edits (when `pin_baseline` is
    used). Works identically across all indexed CAD adapters (SOLIDWORKS, NX,
    Creo, Onshape, Autodesk, CATIA, Open-Source STEP).

    Args:
      conversation_id: Active conversation ID.
      adapter: Optional adapter filter.
      doc_key: Optional document key.
      declared_scope: Optional part names expected to change. When omitted,
        returns a factual advisory diff without scope-violation findings.
      shape_tolerance_pct: Relative tolerance (%) on volume/area invariants.
      position_tolerance_mm: Centroid/bbox shift tolerance (mm).

    Returns:
      Structured JSON-serializable change-footprint dictionary including
      `assumptions`, `failure_context`, and contextualized `findings`.
    """
    entry = self.get_entry(conversation_id, adapter=adapter, doc_key=doc_key)
    if entry is None:
      hint = _empty_model_db_hint(adapter)
      return {
          "status": "empty",
          "ok": False,
          "indexed": False,
          "error": (
              "No model snapshot is indexed yet for this conversation"
              + (f" (adapter={adapter!r})" if adapter else "")
              + f". {hint}"
          ),
          "next_action": hint,
          "indexed_models": self.list_models(conversation_id),
      }
    entry_key = (conversation_id, str(entry["adapter"]), str(entry["doc_key"]))
    db_path = str(entry.get("db_path") or "")

    # Prefer persistent pinned baseline when present so multi-edit loops diff
    # against the pre-task state rather than overwriting after edit #2.
    pinned_state: dict[str, Any] | None = None
    persisted_hist: dict[str, Any] | None = None
    if db_path and os.path.isfile(db_path):
      with contextlib.suppress(sqlite3.Error, ValueError):
        ro_conn = _connect_sqlite_readonly(db_path)
        try:
          for key_name in ("pinned_baseline_state", "last_revision_history"):
            row = ro_conn.execute(
                "SELECT value_json FROM native_metadata WHERE key = ?",
                (key_name,),
            ).fetchone()
            if row and row[0]:
              parsed_obj = json.loads(str(row[0]))
              if isinstance(parsed_obj, dict):
                if key_name == "pinned_baseline_state":
                  pinned_state = parsed_obj
                else:
                  persisted_hist = parsed_obj
        finally:
          ro_conn.close()

    if pinned_state is not None:
      cur_state = _read_revision_state_from_db(db_path)
      if cur_state is not None:
        return _compute_state_diff_payload(
            pinned_state,
            cur_state,
            entry=entry,
            baseline_mode="pinned",
            declared_scope=declared_scope,
            shape_tolerance_pct=shape_tolerance_pct,
            position_tolerance_mm=position_tolerance_mm,
        )

    baseline_mode = "previous"
    hist: dict[str, Any] | None = None
    with self._lock:
      hist = self._revision_history.get(entry_key)
    if hist is None and persisted_hist is not None:
      hist = persisted_hist

    if hist is None:
      return {
          "status": "ok",
          "ok": True,
          "adapter": entry["adapter"],
          "doc_key": entry["doc_key"],
          "doc_path": entry["doc_path"],
          "current_revision": entry["revision"],
          "verdict": change_footprint.VERDICT_NO_BASELINE,
          "message": (
              "Only one snapshot revision has been indexed so far; refresh"
              " after an edit (or call action='pin_baseline' before editing)"
              " to compute a revision diff."
          ),
      }
    report = change_footprint.compute_change_footprint(
        hist["before_bodies"],
        hist["after_bodies"],
        before_features=hist["before_features"],
        after_features=hist["after_features"],
        declared_scope=declared_scope,
        shape_tolerance_pct=shape_tolerance_pct,
        position_tolerance_mm=position_tolerance_mm,
    )
    out: dict[str, Any] = {
        "status": "ok",
        "ok": True,
        "adapter": entry["adapter"],
        "doc_key": entry["doc_key"],
        "doc_path": entry["doc_path"],
        "baseline_mode": baseline_mode,
        "before_revision": hist["before_revision"],
        "after_revision": hist["after_revision"],
        **report,
    }
    if hist.get("face_diff") is not None:
      out["face_diff"] = hist["face_diff"]
    return out

  def diff_entries(
      self,
      conversation_id: str,
      *,
      before_adapter: str = "",
      before_doc_key: str = "",
      after_adapter: str = "",
      after_doc_key: str = "",
      declared_scope: Sequence[str] | None = None,
      shape_tolerance_pct: float = change_footprint.SHAPE_TOLERANCE_PCT,
      position_tolerance_mm: float = change_footprint.POSITION_TOLERANCE_MM,
  ) -> dict[str, Any]:
    """Computes a structured diff between two separate indexed model entries."""
    before_entry = self.get_entry(
        conversation_id, adapter=before_adapter, doc_key=before_doc_key
    )
    if before_entry is None:
      hint = _empty_model_db_hint(before_adapter)
      return {
          "status": "empty",
          "ok": False,
          "indexed": False,
          "error": (
              "No baseline model snapshot is indexed for comparison"
              + (f" (adapter={before_adapter!r})" if before_adapter else "")
              + f". {hint}"
          ),
          "next_action": hint,
          "indexed_models": self.list_models(conversation_id),
      }
    after_entry = self.get_entry(
        conversation_id, adapter=after_adapter, doc_key=after_doc_key
    )
    if after_entry is None:
      hint = _empty_model_db_hint(after_adapter)
      return {
          "status": "empty",
          "ok": False,
          "indexed": False,
          "error": (
              "No target model snapshot is indexed for comparison"
              + (f" (adapter={after_adapter!r})" if after_adapter else "")
              + f". {hint}"
          ),
          "next_action": hint,
          "indexed_models": self.list_models(conversation_id),
      }
    before_state = _read_revision_state_from_db(
        str(before_entry.get("db_path") or "")
    )
    after_state = _read_revision_state_from_db(
        str(after_entry.get("db_path") or "")
    )
    if before_state is None or after_state is None:
      return {
          "status": "error",
          "ok": False,
          "error": "Unable to read snapshot state for cross-file diff.",
      }
    return _compute_state_diff_payload(
        before_state,
        after_state,
        entry=after_entry,
        baseline_mode="baseline_entry",
        declared_scope=declared_scope,
        shape_tolerance_pct=shape_tolerance_pct,
        position_tolerance_mm=position_tolerance_mm,
        extra_fields={
            "baseline_adapter": before_entry["adapter"],
            "baseline_doc_key": before_entry["doc_key"],
            "baseline_doc_path": before_entry["doc_path"],
        },
    )

  def check_expected_revision(
      self,
      conversation_id: str,
      adapter: str,
      expected_revision: int,
      *,
      doc_key: str = "",
  ) -> dict[str, Any] | None:
    """Enforces optimistic concurrency on batch mutations.

    Args:
      conversation_id: Active conversation ID.
      adapter: Adapter name.
      expected_revision: Revision observed when querying the `.db` (`<= 0`
        disables the check for backward compatibility).
      doc_key: Optional document key.

    Returns:
      None if valid, or a structured `stale_model_revision` error dict.
    """
    if expected_revision <= 0:
      return None
    entry = self.get_entry(conversation_id, adapter=adapter, doc_key=doc_key)
    if entry is None:
      return {
          "status": "error",
          "ok": False,
          "error_code": "stale_model_revision",
          "expected_revision": expected_revision,
          "current_revision": 0,
          "error": (
              f"No indexed model snapshot exists for adapter {adapter!r}; "
              "refresh via gemcad_query_model_db(refresh=True) before "
              "applying revision-checked mutations."
          ),
      }
    cur_rev = int(entry.get("revision", 0))
    if bool(entry.get("is_dirty")) or cur_rev != expected_revision:
      return {
          "status": "error",
          "ok": False,
          "error_code": "stale_model_revision",
          "expected_revision": expected_revision,
          "current_revision": cur_rev,
          "is_dirty": bool(entry.get("is_dirty")),
          "error": (
              f"Model snapshot revision mismatch for {adapter!r} "
              f"(expected {expected_revision}, current {cur_rev}, "
              f"is_dirty={bool(entry.get('is_dirty'))}). Re-query "
              "gemcad_query_model_db(refresh=True) before mutating."
          ),
      }
    return None

  def query_sql(
      self,
      conversation_id: str,
      sql: str,
      *,
      adapter: str = "",
      doc_key: str = "",
      max_rows: int = DEFAULT_QUERY_MAX_ROWS,
      max_bytes: int = DEFAULT_QUERY_MAX_BYTES,
      timeout_s: float | None = DEFAULT_QUERY_TIMEOUT_S,
  ) -> dict[str, Any]:
    """Executes a strictly read-only SQL query against the indexed model `.db`.

    Args:
      conversation_id: Active conversation ID.
      sql: Read-only SELECT query string.
      adapter: Optional adapter filter.
      doc_key: Optional document key.
      max_rows: Maximum rows returned (clamped to `1..500`).
      max_bytes: Maximum serialized row payload bytes.
      timeout_s: Maximum wall-clock seconds for SQLite execution (clamped to
        `0.01..30.0`; `None`, `NaN`, or non-positive values use
        `DEFAULT_QUERY_TIMEOUT_S`).

    Returns:
      Structured JSON-serializable query result dictionary.
    """
    entry = self.get_entry(conversation_id, adapter=adapter, doc_key=doc_key)
    query_str = str(sql or "").strip()
    if entry is None:
      hint = _empty_model_db_hint(adapter)
      msg = (
          "No model snapshot is indexed yet for this conversation"
          + (f" (adapter={adapter!r})" if adapter else "")
          + f". {hint}"
      )
      if not query_str:
        return {
            "status": "empty",
            "ok": True,
            "indexed": False,
            "adapter": str(adapter or "").strip().lower(),
            "message": msg,
            "next_action": hint,
            "indexed_models": self.list_models(conversation_id),
            "schema_ddl": CANONICAL_DDL_SUMMARY,
        }
      return {
          "status": "empty",
          "ok": False,
          "indexed": False,
          "error": msg,
          "next_action": hint,
          "indexed_models": self.list_models(conversation_id),
          "schema_ddl": CANONICAL_DDL_SUMMARY,
      }

    db_path = str(entry["db_path"])
    if not os.path.isfile(db_path):
      return {
          "status": "error",
          "ok": False,
          "error": f"Indexed model DB file is missing: {db_path}",
      }

    eff_max_rows = max(1, min(HARD_QUERY_MAX_ROWS, int(max_rows or DEFAULT_QUERY_MAX_ROWS)))
    eff_max_bytes = max(1024, min(HARD_QUERY_MAX_BYTES, int(max_bytes or DEFAULT_QUERY_MAX_BYTES)))
    eff_timeout_s = _resolve_query_timeout_s(timeout_s)
    if not query_str:
      return {
          "status": "ok",
          "ok": True,
          "adapter": entry["adapter"],
          "doc_key": entry["doc_key"],
          "doc_path": entry["doc_path"],
          "domain": entry["domain"],
          "units": entry["units"],
          "coord_frame": entry["coord_frame"],
          "snapshot_revision": entry["revision"],
          "detail_level": entry["detail_level"],
          "freshness": "dirty_needs_refresh" if entry["is_dirty"] else "current",
          "has_rtree": bool(entry["has_rtree"]),
          "partial_load_count": int(entry["partial_load_count"]),
          "row_counts": dict(entry["row_counts"]),
          "schema_ddl": CANONICAL_DDL_SUMMARY,
      }

    t0 = time.monotonic()
    deadline_state: _QueryDeadlineState | None = None
    conn = _connect_sqlite_readonly(db_path)
    try:
      conn.execute("PRAGMA query_only = ON")
      # Warm R-tree virtual table xConnect on the already-read-only connection
      # before installing the strict SELECT-only authorizer (SQLite's rtree
      # xConnect prepares internal shadow-table statements on first touch).
      if entry.get("has_rtree"):
        try:
          conn.execute("SELECT 1 FROM bbox_rtree LIMIT 0").fetchall()
        except sqlite3.DatabaseError:
          pass
      conn.set_authorizer(_sqlite_read_only_authorizer)
      with _sqlite_query_deadline(conn, eff_timeout_s) as deadline_state:
        with contextlib.closing(conn.execute(query_str)) as cur:
          columns = [desc[0] for desc in cur.description or ()]
          fetched = cur.fetchmany(eff_max_rows + 1)
      rows_out: list[dict[str, Any]] = []
      truncated = False
      byte_acc = 2
      if len(fetched) > eff_max_rows:
        truncated = True
        fetched = fetched[:eff_max_rows]
      for raw_row in fetched:
        row_dict = {
            col: raw_row[i] for i, col in enumerate(columns)
        }
        row_sz = len(json.dumps(row_dict, default=str)) + 2
        if rows_out and (byte_acc + row_sz > eff_max_bytes):
          truncated = True
          break
        rows_out.append(row_dict)
        byte_acc += row_sz
      elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
      out: dict[str, Any] = {
          "status": "ok",
          "ok": True,
          "adapter": entry["adapter"],
          "doc_key": entry["doc_key"],
          "doc_path": entry["doc_path"],
          "domain": entry["domain"],
          "units": entry["units"],
          "coord_frame": entry["coord_frame"],
          "snapshot_revision": entry["revision"],
          "detail_level": entry["detail_level"],
          "freshness": "dirty_needs_refresh" if entry["is_dirty"] else "current",
          "elapsed_ms": elapsed_ms,
          "columns": columns,
          "row_count": len(rows_out),
          "truncated": truncated,
          "rows": rows_out,
      }
      if int(entry["partial_load_count"]) > 0:
        out["partial_load_warning"] = (
            f"{entry['partial_load_count']} component(s) in this assembly are "
            "partially loaded or lightweight; their geometry may be omitted "
            "until explicitly loaded."
        )
      if bool(entry.get("faces_capped")):
        tot_f = entry.get("total_faces")
        out["faces_capped"] = True
        if tot_f is not None:
          out["total_faces"] = tot_f
        out["faces_capped_warning"] = (
            "Face extraction was auto-capped at summary level "
            f"(total_faces={tot_f}, auto_limit={MAX_AUTO_FACES}); pass "
            "detail_level='faces' (optionally with component_filter='...') to "
            "extract analytic faces."
        )
      if _RTREE_QUERY_HINT_RE.search(query_str):
        if entry.get("domain") == "ecad":
          out["broad_phase_warning"] = (
              "bbox_rtree / bbox_index uses 2D axis-aligned pad/courtyard "
              "bounding boxes (AABB) for broad-phase filtering only; verify "
              "exact copper/silkscreen clearances with PCB DRC."
          )
        else:
          out["broad_phase_warning"] = (
              "bbox_rtree / bbox_index uses axis-aligned bounding boxes (AABB) "
              "for broad-phase filtering only; verify exact clearances or "
              "interferences with native B-Rep tools."
          )
      return out
    except sqlite3.DatabaseError as exc:
      return {
          **_build_sql_error_details(
              exc,
              query_str,
              domain=str(entry.get("domain") or ""),
              timed_out=bool(deadline_state and deadline_state.timed_out),
              timeout_s=eff_timeout_s,
          ),
          "adapter": entry["adapter"],
          "snapshot_revision": entry["revision"],
          "schema_ddl": CANONICAL_DDL_SUMMARY,
      }
    finally:
      conn.close()

  def query_sql_batch(
      self,
      conversation_id: str,
      queries: Mapping[str, str],
      *,
      adapter: str = "",
      doc_key: str = "",
      max_rows: int = DEFAULT_QUERY_MAX_ROWS,
      max_bytes: int = DEFAULT_QUERY_MAX_BYTES,
      timeout_s: float | None = DEFAULT_QUERY_TIMEOUT_S,
  ) -> dict[str, Any]:
    """Executes up to `MAX_BATCH_QUERIES` named read-only SELECTs on one conn.

    Args:
      conversation_id: Active conversation ID.
      queries: Mapping of `{label: sql_select_query}` (max 12 entries).
      adapter: Optional adapter filter.
      doc_key: Optional document key.
      max_rows: Maximum rows returned per query (clamped to `1..500`).
      max_bytes: Maximum serialized row payload bytes per query.
      timeout_s: Maximum wall-clock seconds per query (clamped to `0.01..30.0`;
        `None`, `NaN`, or non-positive values use `DEFAULT_QUERY_TIMEOUT_S`).

    Returns:
      Structured JSON-serializable batch query result dictionary.
    """
    entry = self.get_entry(conversation_id, adapter=adapter, doc_key=doc_key)
    if entry is None:
      hint = _empty_model_db_hint(adapter)
      return {
          "status": "empty",
          "ok": False,
          "indexed": False,
          "error": (
              "No model snapshot is indexed yet for this conversation"
              + (f" (adapter={adapter!r})" if adapter else "")
              + f". {hint}"
          ),
          "next_action": hint,
          "indexed_models": self.list_models(conversation_id),
          "schema_ddl": CANONICAL_DDL_SUMMARY,
      }

    db_path = str(entry["db_path"])
    if not os.path.isfile(db_path):
      return {
          "status": "error",
          "ok": False,
          "error": f"Indexed model DB file is missing: {db_path}",
      }

    items = [
        (str(k).strip(), str(v or "").strip())
        for k, v in queries.items()
        if str(k).strip()
    ]
    if not items:
      return self.query_sql(
          conversation_id,
          "",
          adapter=adapter,
          doc_key=doc_key,
          max_rows=max_rows,
          max_bytes=max_bytes,
          timeout_s=timeout_s,
      )
    if len(items) > MAX_BATCH_QUERIES:
      return {
          "status": "error",
          "ok": False,
          "error_code": "batch_too_large",
          "error": (
              f"queries batch has {len(items)} entries; maximum is "
              f"{MAX_BATCH_QUERIES}."
          ),
          "adapter": entry["adapter"],
          "snapshot_revision": entry["revision"],
      }

    eff_max_rows = max(
        1, min(HARD_QUERY_MAX_ROWS, int(max_rows or DEFAULT_QUERY_MAX_ROWS))
    )
    eff_max_bytes = max(
        1024,
        min(HARD_QUERY_MAX_BYTES, int(max_bytes or DEFAULT_QUERY_MAX_BYTES)),
    )
    eff_timeout_s = _resolve_query_timeout_s(timeout_s)
    t0 = time.monotonic()
    conn = _connect_sqlite_readonly(db_path)
    results_map: dict[str, dict[str, Any]] = {}
    failed_labels: list[str] = []
    has_rtree_query = False
    try:
      conn.execute("PRAGMA query_only = ON")
      if entry.get("has_rtree"):
        try:
          conn.execute("SELECT 1 FROM bbox_rtree LIMIT 0").fetchall()
        except sqlite3.DatabaseError:
          pass
      conn.set_authorizer(_sqlite_read_only_authorizer)

      for label, query_str in items:
        if not query_str:
          results_map[label] = {
              "status": "error",
              "ok": False,
              "error_code": "empty_sql",
              "error": "Query string is empty.",
          }
          failed_labels.append(label)
          continue
        if _RTREE_QUERY_HINT_RE.search(query_str):
          has_rtree_query = True
        q_t0 = time.monotonic()
        deadline_state: _QueryDeadlineState | None = None
        try:
          with _sqlite_query_deadline(conn, eff_timeout_s) as deadline_state:
            with contextlib.closing(conn.execute(query_str)) as cur:
              columns = [desc[0] for desc in cur.description or ()]
              fetched = cur.fetchmany(eff_max_rows + 1)
          rows_out: list[dict[str, Any]] = []
          truncated = False
          byte_acc = 2
          if len(fetched) > eff_max_rows:
            truncated = True
            fetched = fetched[:eff_max_rows]
          for raw_row in fetched:
            row_dict = {col: raw_row[i] for i, col in enumerate(columns)}
            row_sz = len(json.dumps(row_dict, default=str)) + 2
            if rows_out and (byte_acc + row_sz > eff_max_bytes):
              truncated = True
              break
            rows_out.append(row_dict)
            byte_acc += row_sz
          results_map[label] = {
              "status": "ok",
              "ok": True,
              "elapsed_ms": round((time.monotonic() - q_t0) * 1000.0, 2),
              "columns": columns,
              "row_count": len(rows_out),
              "truncated": truncated,
              "rows": rows_out,
          }
        except sqlite3.DatabaseError as exc:
          results_map[label] = _build_sql_error_details(
              exc,
              query_str,
              domain=str(entry.get("domain") or ""),
              timed_out=bool(deadline_state and deadline_state.timed_out),
              timeout_s=eff_timeout_s,
          )
          failed_labels.append(label)
    finally:
      conn.close()

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    all_failed = len(failed_labels) == len(items)
    any_failed = bool(failed_labels)
    out: dict[str, Any] = {
        "status": (
            "error" if all_failed else ("partial_error" if any_failed else "ok")
        ),
        "ok": not any_failed,
        "adapter": entry["adapter"],
        "doc_key": entry["doc_key"],
        "doc_path": entry["doc_path"],
        "domain": entry["domain"],
        "units": entry["units"],
        "coord_frame": entry["coord_frame"],
        "snapshot_revision": entry["revision"],
        "detail_level": entry["detail_level"],
        "freshness": "dirty_needs_refresh" if entry["is_dirty"] else "current",
        "elapsed_ms": elapsed_ms,
        "query_count": len(items),
        "results": results_map,
    }
    if failed_labels:
      out["failed_queries"] = failed_labels
      out["schema_ddl"] = CANONICAL_DDL_SUMMARY
    if int(entry["partial_load_count"]) > 0:
      out["partial_load_warning"] = (
          f"{entry['partial_load_count']} component(s) in this assembly are "
          "partially loaded or lightweight; their geometry may be omitted "
          "until explicitly loaded."
      )
    if bool(entry.get("faces_capped")):
      tot_f = entry.get("total_faces")
      out["faces_capped"] = True
      if tot_f is not None:
        out["total_faces"] = tot_f
      out["faces_capped_warning"] = (
          "Face extraction was auto-capped at summary level "
          f"(total_faces={tot_f}, auto_limit={MAX_AUTO_FACES}); pass "
          "detail_level='faces' (optionally with component_filter='...') to "
          "extract analytic faces."
      )
    if has_rtree_query:
      if entry.get("domain") == "ecad":
        out["broad_phase_warning"] = (
            "bbox_rtree / bbox_index uses 2D axis-aligned pad/courtyard "
            "bounding boxes (AABB) for broad-phase filtering only; verify "
            "exact copper/silkscreen clearances with PCB DRC."
        )
      else:
        out["broad_phase_warning"] = (
            "bbox_rtree / bbox_index uses axis-aligned bounding boxes (AABB) "
            "for broad-phase filtering only; verify exact clearances or "
            "interferences with native B-Rep tools."
        )
    return out

  def cleanup_conversation(self, conversation_id: str) -> None:
    """Removes cached SQLite files for `conversation_id`."""
    conv_slug = _sanitize_slug(conversation_id, "default")
    conv_dir = os.path.join(self.base_dir, conv_slug)
    with self._lock:
      keys_to_drop = [k for k in self._entries if k[0] == conversation_id]
      for key in keys_to_drop:
        self._entries.pop(key, None)
      for adp_key in [
          k for k in self._adapter_active if k[0] == conversation_id
      ]:
        self._adapter_active.pop(adp_key, None)
      for rev_key in [k for k in self._adapter_rev if k[0] == conversation_id]:
        self._adapter_rev.pop(rev_key, None)
      self._last_active.pop(conversation_id, None)
      self._hydrated_convs.discard(conversation_id)
    if os.path.isdir(conv_dir):
      with contextlib.suppress(OSError):
        shutil.rmtree(conv_dir)

  def close_all(self) -> None:
    """Releases and cleans up all conversation snapshot directories."""
    with self._lock:
      conv_ids = sorted({cid for cid, _, _ in self._entries})
    for cid in conv_ids:
      self.cleanup_conversation(cid)


def _snapshot_from_nx_payload(
    tool_name: str, payload: Mapping[str, Any]
) -> dict[str, Any] | None:
  """Extracts canonical MCAD snapshot fields from an NX tool reply."""
  inner = (
      payload.get("result")
      if isinstance(payload.get("result"), Mapping)
      else payload
  )
  if not isinstance(inner, Mapping):
    return None
  part_ctx = _as_mapping(inner.get("part_context"))
  doc_path = str(
      inner.get("part_path")
      or part_ctx.get("full_path")
      or payload.get("part_path")
      or payload.get("live_active_part")
      or payload.get("active_part_path")
      or payload.get("windows_part_path")
      or ""
  ).strip()
  raw_bodies = inner.get("bodies")
  raw_feats = inner.get("features")
  raw_exprs = inner.get("expressions") or inner.get("live_expressions")
  raw_comps = inner.get("components")
  raw_faces = inner.get("faces")
  bbox_overall = inner.get("bounding_box_mm")
  if not any((
      raw_bodies,
      raw_feats,
      raw_exprs,
      raw_comps,
      raw_faces,
      bbox_overall,
      inner.get("solid_body_count") is not None,
  )):
    return None

  bodies_out: list[dict[str, Any]] = []
  if isinstance(raw_bodies, Sequence) and not isinstance(raw_bodies, (str, bytes)):
    for idx, bd in enumerate(raw_bodies):
      if not isinstance(bd, Mapping):
        continue
      extra = {
          k: v
          for k, v in bd.items()
          if k
          not in (
              "body_id",
              "comp_id",
              "name",
              "journal_identifier",
              "native_id",
              "bounding_box_mm",
              "dimensions_mm",
              "volume_mm3",
              "area_mm2",
              "mass_g",
              "centroid_mm",
              "face_count",
              "edge_count",
          )
      }
      bodies_out.append({
          "body_id": str(
              bd.get("body_id")
              or bd.get("journal_identifier")
              or bd.get("name")
              or f"nx_body_{idx}"
          ),
          "comp_id": str(bd.get("comp_id") or ""),
          "name": str(bd.get("name") or bd.get("journal_identifier") or f"Body_{idx}"),
          "native_id": str(
              bd.get("native_id") or bd.get("journal_identifier") or ""
          ),
          "is_solid": bool(bd.get("is_solid", True)),
          "coord_frame": str(bd.get("coord_frame") or "part_local"),
          "volume_mm3": bd.get("volume_mm3"),
          "area_mm2": bd.get("area_mm2"),
          "mass_g": bd.get("mass_g"),
          "centroid_mm": bd.get("centroid_mm"),
          "bounding_box_mm": bd.get("bounding_box_mm"),
          "dimensions_mm": bd.get("dimensions_mm"),
          "face_count": bd.get("face_count"),
          "edge_count": bd.get("edge_count"),
          "extra": extra,
      })
  elif bbox_overall is not None or inner.get("volume_mm3") is not None:
    bodies_out.append({
        "body_id": "nx_aggregate_solid",
        "name": "AggregateSolid",
        "native_id": doc_path,
        "is_solid": True,
        "coord_frame": "part_local",
        "volume_mm3": inner.get("volume_mm3"),
        "area_mm2": inner.get("surface_area_mm2"),
        "mass_g": inner.get("mass_g"),
        "centroid_mm": inner.get("centroid_mm"),
        "bounding_box_mm": bbox_overall,
        "face_count": inner.get("face_count"),
        "edge_count": inner.get("edge_count"),
        "extra": {
            "solid_body_count": inner.get("solid_body_count"),
            "density_kg_m3": inner.get("density_kg_m3"),
        },
    })

  feats_out: list[dict[str, Any]] = []
  if isinstance(raw_feats, Sequence) and not isinstance(raw_feats, (str, bytes)):
    for idx, ft in enumerate(raw_feats):
      if not isinstance(ft, Mapping):
        continue
      feats_out.append({
          "feat_id": str(
              ft.get("feat_id")
              or ft.get("journal_identifier")
              or ft.get("name")
              or f"nx_feat_{idx}"
          ),
          "comp_id": str(ft.get("comp_id") or ""),
          "order_idx": int(ft.get("order_idx", idx)),
          "name": str(ft.get("name") or ft.get("journal_identifier") or ""),
          "native_id": str(
              ft.get("native_id") or ft.get("journal_identifier") or ""
          ),
          "feat_type": str(ft.get("feature_type") or ft.get("feat_type") or ""),
          "suppressed": bool(ft.get("suppressed", False)),
          "error_status": str(ft.get("error_status") or ""),
          "parent_ids": ft.get("parent_ids") or [],
          "origin_mm": ft.get("origin_mm"),
          "direction": ft.get("direction"),
          "bounding_box_mm": ft.get("bounding_box_mm"),
          "extra": {
              k: v
              for k, v in ft.items()
              if k
              not in (
                  "feat_id",
                  "comp_id",
                  "order_idx",
                  "name",
                  "native_id",
                  "journal_identifier",
                  "feature_type",
                  "feat_type",
                  "suppressed",
                  "error_status",
                  "parent_ids",
                  "origin_mm",
                  "direction",
                  "bounding_box_mm",
              )
          },
      })

  params_out: list[dict[str, Any]] = []
  if isinstance(raw_exprs, Mapping):
    for ek, ev in raw_exprs.items():
      if isinstance(ev, Mapping):
        params_out.append({
            "name": str(ek),
            "formula_rhs": str(ev.get("formula_rhs") or ev.get("rhs") or ""),
            "value_num": _safe_float(ev.get("value_num", ev.get("value"))),
            "value_text": str(ev.get("value_text") or ""),
            "units": str(ev.get("units") or ""),
            "native_units": str(ev.get("native_units") or ev.get("units") or ""),
            "is_driven": bool(ev.get("is_driven", False)),
            "owner_type": str(ev.get("owner_type") or "expression"),
            "extra": dict(ev),
        })
      else:
        params_out.append({
            "name": str(ek),
            "value_num": _safe_float(ev),
            "value_text": "" if _safe_float(ev) is not None else str(ev),
            "units": "mm",
            "owner_type": "expression",
        })
  elif isinstance(raw_exprs, Sequence) and not isinstance(raw_exprs, (str, bytes)):
    for item in raw_exprs:
      if isinstance(item, Mapping):
        params_out.append(dict(item))

  native_meta: dict[str, Any] = {"source_tool": tool_name}
  for k in ("dfm_checks", "update_errors", "update_error_message", "part_units", "applied"):
    if k in inner:
      native_meta[k] = inner[k]

  return {
      "doc_path": doc_path,
      "doc_type": str(inner.get("doc_type") or ("assembly" if raw_comps else "part")),
      "domain": "mcad",
      "units": "mm",
      "coord_frame": str(inner.get("coord_frame") or "part_local"),
      "source_fingerprint": str(inner.get("source_fingerprint") or ""),
      "detail_level": "faces" if raw_faces else "summary",
      "native_metadata": native_meta,
      "components": _as_list(raw_comps),
      "bodies": bodies_out,
      "features": feats_out,
      "parameters": params_out,
      "faces": _as_list(raw_faces),
      "mates_constraints": _as_list(inner.get("mates_constraints")),
  }


def _snapshot_from_sw_payload(
    tool_name: str, payload: Mapping[str, Any]
) -> dict[str, Any] | None:
  """Extracts canonical MCAD snapshot fields from a SolidWorks tool reply."""
  inner = (
      payload.get("metrology")
      or payload.get("brep_and_dfm")
      or payload.get("parameter_optimization")
      or payload.get("result")
      or payload
  )
  if not isinstance(inner, Mapping):
    return None
  ft_audit = _as_mapping(inner.get("feature_tree_audit"))
  mass_info = _as_mapping(inner.get("mass_and_inertia"))
  bbox_info = _as_mapping(inner.get("bounding_box"))
  cyl_info = _as_mapping(inner.get("cylindrical_bores_and_holes"))
  raw_params = inner.get("parameters")
  if not any((ft_audit, mass_info, bbox_info, cyl_info, raw_params)):
    return None

  doc_type = str(inner.get("doc_type") or "part")
  doc_path = str(
      payload.get("active_doc")
      or inner.get("doc_path")
      or inner.get("active_doc")
      or ""
  ).strip()
  bodies_out: list[dict[str, Any]] = []
  if isinstance(inner.get("bodies"), Sequence) and not isinstance(
      inner.get("bodies"), (str, bytes)
  ):
    bodies_out = [dict(b) for b in inner["bodies"] if isinstance(b, Mapping)]
  elif bbox_info or mass_info:
    bodies_out.append({
        "body_id": "sw_active_body",
        "name": "ActiveBody",
        "is_solid": True,
        "coord_frame": "world_asm" if doc_type == "assembly" else "part_local",
        "mass_g": mass_info.get("mass_g"),
        "volume_mm3": mass_info.get("volume_mm3"),
        "area_mm2": mass_info.get("surface_area_mm2"),
        "centroid_mm": mass_info.get("center_of_mass_mm"),
        "bounding_box": bbox_info,
        "extra": {
            "solid_body_count": inner.get("solid_body_count"),
            "mass_and_inertia": mass_info,
        },
    })

  feats_out: list[dict[str, Any]] = []
  raw_feats = ft_audit.get("features") or inner.get("features")
  if isinstance(raw_feats, Sequence) and not isinstance(raw_feats, (str, bytes)):
    for idx, ft in enumerate(raw_feats):
      if not isinstance(ft, Mapping):
        continue
      err_code = ft.get("error_code", 0)
      feats_out.append({
          "feat_id": str(ft.get("name") or f"sw_feat_{idx}"),
          "order_idx": idx,
          "name": str(ft.get("name") or ""),
          "native_id": str(ft.get("name") or ""),
          "feat_type": str(ft.get("type_name") or ft.get("feat_type") or ""),
          "suppressed": bool(ft.get("suppressed", False)),
          "error_status": (
              str(ft.get("error_status") or f"error_code={err_code}")
              if err_code
              else "OK"
          ),
          "extra": dict(ft),
      })

  params_out: list[dict[str, Any]] = []
  if isinstance(raw_params, Mapping):
    for pk, pv in raw_params.items():
      if isinstance(pv, Mapping):
        params_out.append({
            "name": str(pk),
            "value_num": _safe_float(pv.get("value_mm", pv.get("value"))),
            "units": str(pv.get("units") or "mm"),
            "formula_rhs": str(pv.get("equation") or ""),
            "extra": dict(pv),
        })
      else:
        params_out.append({
            "name": str(pk),
            "value_num": _safe_float(pv),
            "units": "mm",
        })
  elif isinstance(raw_params, Sequence) and not isinstance(
      raw_params, (str, bytes)
  ):
    for p_item in raw_params:
      if isinstance(p_item, Mapping):
        params_out.append({
            "name": str(p_item.get("name") or p_item.get("full_name") or ""),
            "value_num": _safe_float(
                p_item.get("value_mm", p_item.get("value"))
            ),
            "units": str(p_item.get("units") or "mm"),
            "extra": dict(p_item),
        })

  faces_out: list[dict[str, Any]] = []
  if isinstance(inner.get("faces"), Sequence) and not isinstance(
      inner.get("faces"), (str, bytes)
  ):
    faces_out = [dict(f) for f in inner["faces"] if isinstance(f, Mapping)]
  else:
    cyl_list = (
        cyl_info.get("cylindrical_faces")
        or cyl_info.get("bores")
        or cyl_info.get("holes")
        or ()
    )
    if isinstance(cyl_list, Sequence) and not isinstance(cyl_list, (str, bytes)):
      for idx, cf in enumerate(cyl_list):
        if not isinstance(cf, Mapping):
          continue
        faces_out.append({
            "face_id": str(cf.get("face_id") or f"sw_cyl_{idx}"),
            "comp_id": str(cf.get("component_name") or ""),
            "surf_type": "cylinder",
            "diameter_mm": cf.get("diameter_mm"),
            "radius_mm": cf.get("radius_mm"),
            "origin_mm": cf.get("center_mm"),
            "axis": cf.get("axis"),
            "extra": dict(cf),
        })

  native_meta: dict[str, Any] = {"source_tool": tool_name}
  for key in (
      "bore_continuity_audit",
      "dfm_preflight_audit",
      "envelope_check",
      "assembly_interference",
      "assembly_kinematics",
      "section_properties",
      "open_documents",
  ):
    if inner.get(key) is not None:
      native_meta[key] = inner[key]

  return {
      "doc_path": doc_path,
      "doc_type": doc_type,
      "domain": "mcad",
      "units": "mm",
      "coord_frame": "world_asm" if doc_type == "assembly" else "part_local",
      "detail_level": "faces" if faces_out else "summary",
      "native_metadata": native_meta,
      "components": _as_list(inner.get("components")),
      "bodies": bodies_out,
      "features": feats_out,
      "parameters": params_out,
      "faces": faces_out,
      "mates_constraints": _as_list(inner.get("mates_constraints")),
  }


def _snapshot_from_creo_payload(
    tool_name: str, payload: Mapping[str, Any]
) -> dict[str, Any] | None:
  """Extracts canonical MCAD snapshot fields from a PTC Creo tool reply."""
  inner = (
      payload.get("result")
      if isinstance(payload.get("result"), Mapping)
      else payload
  )
  if not isinstance(inner, Mapping):
    return None
  if not any(
      inner.get(k) is not None
      for k in ("bounding_box", "features", "parameters", "dimensions", "mass")
  ):
    return None
  doc_path = str(inner.get("file_name") or inner.get("model_path") or "").strip()
  feats_out: list[dict[str, Any]] = []
  raw_feats = inner.get("features")
  if isinstance(raw_feats, Sequence) and not isinstance(raw_feats, (str, bytes)):
    for idx, ft in enumerate(raw_feats):
      if not isinstance(ft, Mapping):
        continue
      fid = str(ft.get("id") or ft.get("feat_id") or f"creo_feat_{idx}")
      feats_out.append({
          "feat_id": fid,
          "order_idx": idx,
          "name": str(ft.get("name") or f"Feat_{fid}"),
          "native_id": fid,
          "feat_type": str(ft.get("type") or ft.get("feat_type") or ""),
          "suppressed": bool(ft.get("suppressed", False)),
          "error_status": str(ft.get("status", "")),
          "extra": dict(ft),
      })
  params_out: list[dict[str, Any]] = []
  for p_field, owner in (("parameters", "parameter"), ("dimensions", "dimension")):
    raw_p = inner.get(p_field)
    if isinstance(raw_p, Mapping):
      for pk, pv in raw_p.items():
        params_out.append({
            "name": str(pk),
            "value_num": _safe_float(pv),
            "value_text": "" if _safe_float(pv) is not None else str(pv),
            "owner_type": owner,
        })
  bodies_out = []
  if inner.get("bounding_box") is not None or inner.get("mass") is not None:
    bodies_out.append({
        "body_id": "creo_active_model",
        "name": doc_path or "ActiveModel",
        "native_id": doc_path,
        "is_solid": True,
        "coord_frame": "part_local",
        "mass_g": _safe_float(inner.get("mass")),
        "volume_mm3": _safe_float(inner.get("volume")),
        "area_mm2": _safe_float(inner.get("surface_area")),
        "bounding_box": inner.get("bounding_box"),
    })
  return {
      "doc_path": doc_path,
      "doc_type": "assembly" if doc_path.lower().endswith(".asm") else "part",
      "domain": "mcad",
      "units": "mm",
      "coord_frame": "part_local",
      "detail_level": "faces" if inner.get("faces") else "summary",
      "native_metadata": {
          "source_tool": tool_name,
          "feature_count": inner.get("feature_count"),
      },
      "components": _as_list(inner.get("components")),
      "bodies": bodies_out,
      "features": feats_out,
      "parameters": params_out,
      "faces": _as_list(inner.get("faces")),
  }


def _snapshot_from_onshape_payload(
    tool_name: str, payload: Mapping[str, Any]
) -> dict[str, Any] | None:
  """Extracts canonical MCAD snapshot fields from a PTC Onshape tool reply."""
  if not isinstance(payload, Mapping):
    return None
  if not any(
      payload.get(k) is not None
      for k in ("parts", "features", "variables", "occurrences", "bounding_box_mm")
  ):
    return None
  did = str(payload.get("did") or "")
  wvm = str(payload.get("wvm") or "w")
  wvmid = str(payload.get("wvmid") or "")
  eid = str(payload.get("eid") or "")
  doc_path = str(payload.get("ui_url") or f"onshape://{did}/{wvm}/{wvmid}/{eid}")
  microversion = str(payload.get("microversion_id") or payload.get("microversionId") or "")

  bodies_out: list[dict[str, Any]] = []
  raw_parts = payload.get("parts")
  if isinstance(raw_parts, Sequence) and not isinstance(raw_parts, (str, bytes)):
    for idx, pt in enumerate(raw_parts):
      if not isinstance(pt, Mapping):
        continue
      vol_cm3 = _safe_float(pt.get("volume_cm3"))
      bodies_out.append({
          "body_id": str(pt.get("part_id") or f"onshape_part_{idx}"),
          "name": str(pt.get("name") or f"Part_{idx}"),
          "native_id": str(pt.get("part_id") or ""),
          "is_solid": str(pt.get("body_type") or "solid").lower() == "solid",
          "coord_frame": "part_local",
          "mass_g": _safe_float(pt.get("mass_g")),
          "volume_mm3": round(vol_cm3 * 1000.0, 4) if vol_cm3 is not None else None,
          "bounding_box": pt.get("bounding_box_mm") or payload.get("bounding_box_mm"),
          "extra": dict(pt),
      })

  feats_out: list[dict[str, Any]] = []
  raw_feats = payload.get("features")
  if isinstance(raw_feats, Sequence) and not isinstance(raw_feats, (str, bytes)):
    for idx, ft in enumerate(raw_feats):
      if not isinstance(ft, Mapping):
        continue
      fid = str(ft.get("feature_id") or ft.get("featureId") or f"os_feat_{idx}")
      feats_out.append({
          "feat_id": fid,
          "order_idx": idx,
          "name": str(ft.get("name") or fid),
          "native_id": fid,
          "feat_type": str(ft.get("feature_type") or ft.get("featureType") or ""),
          "suppressed": bool(ft.get("suppressed", False)),
          "error_status": str(ft.get("status") or "OK"),
          "extra": dict(ft),
      })

  params_out: list[dict[str, Any]] = []
  raw_vars = payload.get("variables")
  if isinstance(raw_vars, Sequence) and not isinstance(raw_vars, (str, bytes)):
    for item in raw_vars:
      if not isinstance(item, Mapping):
        continue
      expr = str(item.get("expression") or item.get("value") or "")
      num_m = _NUM_RE.search(expr)
      params_out.append({
          "name": str(item.get("name") or ""),
          "formula_rhs": expr,
          "value_num": _safe_float(num_m.group(0)) if num_m else None,
          "value_text": expr,
          "owner_type": "variable",
          "extra": dict(item),
      })
  elif isinstance(raw_vars, Mapping):
    for vk, vv in raw_vars.items():
      params_out.append({
          "name": str(vk),
          "formula_rhs": str(vv),
          "value_num": _safe_float(vv),
          "value_text": str(vv),
          "owner_type": "variable",
      })

  comps_out: list[dict[str, Any]] = []
  raw_occ = payload.get("occurrences") or payload.get("instances")
  if isinstance(raw_occ, Sequence) and not isinstance(raw_occ, (str, bytes)):
    for idx, occ in enumerate(raw_occ):
      if not isinstance(occ, Mapping):
        continue
      comps_out.append({
          "comp_id": str(occ.get("id") or occ.get("path") or f"occ_{idx}"),
          "name": str(occ.get("name") or f"Instance_{idx}"),
          "native_id": str(occ.get("id") or ""),
          "suppressed": bool(occ.get("suppressed", False)),
          "transform_4x4": occ.get("transform"),
          "extra": dict(occ),
      })

  return {
      "doc_path": doc_path,
      "doc_type": "assembly" if comps_out else "part_studio",
      "domain": "mcad",
      "units": "mm",
      "coord_frame": "world_asm" if comps_out else "part_local",
      "source_fingerprint": microversion,
      "detail_level": "faces" if payload.get("faces") else "summary",
      "native_metadata": {
          "source_tool": tool_name,
          "did": did,
          "wvm": wvm,
          "wvmid": wvmid,
          "eid": eid,
          "microversion_id": microversion,
          "feature_error_count": payload.get("feature_error_count"),
      },
      "components": comps_out,
      "bodies": bodies_out,
      "features": feats_out,
      "parameters": params_out,
      "faces": _as_list(payload.get("faces")),
  }


def _snapshot_from_autodesk_payload(
    tool_name: str, payload: Mapping[str, Any]
) -> dict[str, Any] | None:
  """Extracts canonical MCAD snapshot fields from an Autodesk tool reply."""
  metrics = (
      payload.get("geometry_metrics")
      if isinstance(payload.get("geometry_metrics"), Mapping)
      else {}
  )
  params_map = (
      payload.get("parameters_after")
      or payload.get("parameters")
      or {}
  )
  if not metrics and not (isinstance(params_map, Mapping) and params_map):
    return None
  doc_path = str(
      payload.get("inspected_file")
      or payload.get("step_path")
      or payload.get("document_path")
      or payload.get("document_name")
      or ""
  ).strip()
  param_details = (
      payload.get("parameter_details")
      if isinstance(payload.get("parameter_details"), Mapping)
      else {}
  )
  params_out = []
  if isinstance(params_map, Mapping):
    for k, v in params_map.items():
      det = param_details.get(k) if isinstance(param_details, Mapping) else None
      if isinstance(det, Mapping):
        if "unit" in det:
          raw_unit = det["unit"]
        elif "units" in det:
          raw_unit = det["units"]
        else:
          raw_unit = None
        unit_str = "mm" if raw_unit is None else str(raw_unit)
      else:
        unit_str = "mm"
      expr_str = (
          str(det.get("expression") or v)
          if isinstance(det, Mapping)
          else str(v)
      )
      params_out.append({
          "name": str(k),
          "value_num": _safe_float(v),
          "expression": expr_str,
          "units": unit_str,
          "owner_type": "parameter",
      })
  bodies_out = []
  raw_bodies = payload.get("bodies")
  if isinstance(raw_bodies, Sequence) and not isinstance(
      raw_bodies, (str, bytes)
  ):
    for idx, b in enumerate(raw_bodies):
      if not isinstance(b, Mapping):
        continue
      bodies_out.append({
          "body_id": str(b.get("body_id") or f"autodesk_body_{idx}"),
          "name": str(b.get("name") or f"AutodeskBody_{idx}"),
          "is_solid": bool(b.get("is_solid", True)),
          "coord_frame": "part_local",
          "volume_mm3": b.get("volume_mm3"),
          "area_mm2": b.get("surface_area_mm2") or b.get("area_mm2"),
          "mass_g": b.get("mass_g"),
          "bounding_box": (
              b.get("bounding_box_mm")
              or (metrics.get("bounding_box_mm") if metrics else None)
              or {}
          ),
          "face_count": b.get("face_count"),
          "edge_count": b.get("edge_count"),
          "extra": dict(b),
      })
  if not bodies_out and metrics:
    bodies_out.append({
        "body_id": "autodesk_active_body",
        "name": pathlib.Path(doc_path).stem if doc_path else "AutodeskBody",
        "is_solid": True,
        "coord_frame": "part_local",
        "volume_mm3": metrics.get("volume_mm3"),
        "area_mm2": metrics.get("surface_area_mm2"),
        "mass_g": payload.get("mass_g"),
        "bounding_box": metrics.get("bounding_box_mm") or metrics,
        "face_count": metrics.get("face_count"),
        "edge_count": metrics.get("edge_count"),
        "extra": dict(metrics),
    })
  components_out = []
  raw_comps = payload.get("components")
  if isinstance(raw_comps, Sequence) and not isinstance(
      raw_comps, (str, bytes)
  ):
    for idx, comp in enumerate(raw_comps):
      if isinstance(comp, Mapping):
        components_out.append({
            "comp_id": str(comp.get("comp_id") or f"adsk_comp_{idx}"),
            "name": str(comp.get("name") or f"Component_{idx}"),
            "is_suppressed": bool(comp.get("suppressed", False)),
            "extra": dict(comp),
        })
  doc_type = str(
      payload.get("doc_type") or ("assembly" if components_out else "part")
  )
  return {
      "doc_path": doc_path,
      "doc_type": doc_type,
      "domain": "mcad",
      "units": "mm",
      "coord_frame": "part_local",
      "detail_level": "summary",
      "native_metadata": {
          "source_tool": tool_name,
          "dfm_audit": payload.get("dfm_audit"),
          "timeline_errors": payload.get("timeline_errors"),
      },
      "components": components_out,
      "bodies": bodies_out,
      "parameters": params_out,
  }


def _snapshot_from_allegro_payload(
    tool_name: str, payload: Mapping[str, Any]
) -> dict[str, Any] | None:
  """Extracts canonical ECAD snapshot fields from an Allegro tool reply."""
  inner = (
      payload.get("result")
      if isinstance(payload.get("result"), Mapping)
      else payload
  )
  if not isinstance(inner, Mapping):
    return None
  raw_board = inner.get("board")
  board_info: Mapping[str, Any] = (
      raw_board if isinstance(raw_board, Mapping) else {}
  )
  if (
      not any(
          inner.get(k) is not None
          for k in (
              "layers",
              "ecad_layers",
              "components",
              "ecad_components",
              "nets",
              "ecad_nets",
              "drcs",
              "ecad_drcs",
              "board_path",
              "active_board_path",
              "stdout",
          )
      )
      and not board_info
  ):
    return None
  doc_path = str(
      inner.get("board_path")
      or inner.get("active_board_path")
      or board_info.get("design_path")
      or payload.get("board_path")
      or payload.get("active_board_path")
      or ""
  ).strip()
  raw_drcs = list(inner.get("ecad_drcs") or inner.get("drcs") or ())
  if not raw_drcs and isinstance(board_info.get("drc_sample"), Sequence):
    for idx, sample in enumerate(board_info.get("drc_sample") or ()):
      if not isinstance(sample, Mapping):
        continue
      xy = sample.get("xy")
      x_val = (
          _safe_float(xy[0])
          if isinstance(xy, (list, tuple)) and len(xy) >= 2
          else _safe_float(sample.get("x_mm"))
      )
      y_val = (
          _safe_float(xy[1])
          if isinstance(xy, (list, tuple)) and len(xy) >= 2
          else _safe_float(sample.get("y_mm"))
      )
      raw_drcs.append({
          "drc_id": str(sample.get("drc_id") or f"drc_{idx}"),
          "drc_type": str(
              sample.get("drc_type") or sample.get("name") or "DRC"
          ),
          "severity": str(sample.get("severity") or "error"),
          "layer": str(sample.get("layer") or ""),
          "net_a": str(sample.get("net_a") or ""),
          "net_b": str(sample.get("net_b") or ""),
          "x_mm": x_val,
          "y_mm": y_val,
          "actual_mm": _safe_float(sample.get("actual_mm")),
          "required_mm": _safe_float(sample.get("required_mm")),
          "description": str(sample.get("description") or ""),
          "extra": dict(sample),
      })
  native_meta: dict[str, Any] = {
      "source_tool": tool_name,
      "raw_summary": (
          inner.get("stdout")
          or inner.get("summary")
          or inner.get("value")
          or ""
      ),
  }
  if inner.get("source"):
    native_meta["source"] = str(inner.get("source"))
  if inner.get("execution_path"):
    native_meta["execution_path"] = str(inner.get("execution_path"))
  if board_info:
    native_meta["board_summary"] = dict(board_info)
  has_topology_keys = any(
      k in inner
      for k in (
          "ecad_layers",
          "layers",
          "ecad_components",
          "components",
          "ecad_nets",
          "nets",
      )
  )
  has_drc_keys = bool(
      "ecad_drcs" in inner
      or "drcs" in inner
      or "drcs_active" in inner
      or "drc_sample" in inner
      or raw_drcs
  )
  return {
      "doc_path": doc_path,
      "doc_type": "pcb",
      "domain": "ecad",
      "units": "mm",
      "coord_frame": "board_xy",
      "detail_level": "summary",
      "source_fingerprint": str(inner.get("source_fingerprint") or ""),
      "native_metadata": native_meta,
      "ecad_layers": list(
          inner.get("ecad_layers") or inner.get("layers") or ()
      ),
      "ecad_components": list(
          inner.get("ecad_components") or inner.get("components") or ()
      ),
      "ecad_nets": list(inner.get("ecad_nets") or inner.get("nets") or ()),
      "ecad_drcs": raw_drcs,
      "preserve_unspecified_ecad_topology": bool(
          has_drc_keys and not has_topology_keys
      ),
  }


def _snapshot_from_catia_payload(
    tool_name: str, payload: Mapping[str, Any]
) -> dict[str, Any] | None:
  """Extracts canonical MCAD snapshot fields from a CATIA tool reply."""
  if not any(
      payload.get(k)
      for k in (
          "components",
          "bodies",
          "parameters",
          "mass_properties",
          "bounding_box_mm",
      )
  ):
    return None
  doc_path = str(
      payload.get("doc_path") or payload.get("doc_name") or ""
  ).strip()
  doc_type = str(payload.get("doc_type") or "part").strip()
  raw_mass = payload.get("mass_properties")
  mass_props: Mapping[str, Any] = (
      raw_mass if isinstance(raw_mass, Mapping) else {}
  )
  raw_cog = mass_props.get("cog_mm")
  cog_mm = (
      raw_cog
      if isinstance(raw_cog, (list, tuple)) and len(raw_cog) == 3
      else None
  )
  bbox = payload.get("bounding_box_mm")
  bodies_out: list[dict[str, Any]] = []
  for idx, body in enumerate(payload.get("bodies") or ()):
    if not isinstance(body, Mapping):
      continue
    entry = dict(body)
    entry.setdefault("body_id", f"catia_body_{idx}")
    entry.setdefault("is_solid", True)
    entry.setdefault("coord_frame", "part_local")
    if idx == 0:
      if (
          entry.get("volume_mm3") is None
          and mass_props.get("volume_mm3") is not None
      ):
        entry["volume_mm3"] = mass_props.get("volume_mm3")
      if (
          entry.get("area_mm2") is None
          and mass_props.get("area_mm2") is not None
      ):
        entry["area_mm2"] = mass_props.get("area_mm2")
      if entry.get("mass_g") is None and mass_props.get("mass_g") is not None:
        entry["mass_g"] = mass_props.get("mass_g")
      if cog_mm is not None and entry.get("centroid_x") is None:
        entry["centroid_x"] = cog_mm[0]
        entry["centroid_y"] = cog_mm[1]
        entry["centroid_z"] = cog_mm[2]
      if entry.get("bounding_box_mm") is None and bbox is not None:
        entry["bounding_box_mm"] = bbox
    bodies_out.append(entry)
  if not bodies_out and (mass_props or bbox is not None):
    fallback_body: dict[str, Any] = {
        "body_id": "catia_active_body",
        "name": str(payload.get("doc_name") or "CatiaBody"),
        "is_solid": True,
        "coord_frame": "part_local",
        "volume_mm3": mass_props.get("volume_mm3"),
        "area_mm2": mass_props.get("area_mm2"),
        "mass_g": mass_props.get("mass_g"),
        "bounding_box_mm": bbox,
    }
    if cog_mm is not None:
      fallback_body["centroid_x"] = cog_mm[0]
      fallback_body["centroid_y"] = cog_mm[1]
      fallback_body["centroid_z"] = cog_mm[2]
    bodies_out.append(fallback_body)
  return {
      "doc_path": doc_path,
      "doc_type": doc_type,
      "domain": "mcad",
      "units": str(payload.get("units") or "mm"),
      "coord_frame": "world_asm" if doc_type == "assembly" else "part_local",
      "detail_level": "summary",
      "components": list(payload.get("components") or ()),
      "bodies": bodies_out,
      "features": list(payload.get("features") or ()),
      "parameters": list(payload.get("parameters") or ()),
      "native_metadata": {
          "source_tool": tool_name,
          "doc_name": str(payload.get("doc_name") or ""),
          "mass_properties": dict(mass_props),
      },
  }


def _is_partial_passive_mcad_snapshot(
    tool_name: str, snapshot: Mapping[str, Any]
) -> bool:
  """Returns True when a passive MCAD tool reply has no bodies/components/faces."""
  if str(tool_name or "").strip().lower() == "extract_model_snapshot":
    return False
  domain = str(snapshot.get("domain") or "mcad").strip().lower()
  if domain != "mcad":
    return False
  return not bool(
      snapshot.get("bodies")
      or snapshot.get("components")
      or snapshot.get("faces")
  )


def snapshot_from_tool_result(
    adapter: str, tool_name: str, payload: Mapping[str, Any]
) -> dict[str, Any] | None:
  """Passively normalizes a tool result into a snapshot dict when possible.

  Returns None if the payload does not carry inspectable model data.
  """
  if not isinstance(payload, Mapping):
    return None
  status = str(payload.get("status") or "").strip().lower()
  if status in (
      "error",
      "needs_ssh_reconnect",
      "worker_unreachable",
      "blocked_external_egress",
  ):
    return None
  adp = str(adapter or "").strip().lower()
  snap: dict[str, Any] | None = None
  if adp == "nx":
    snap = _snapshot_from_nx_payload(tool_name, payload)
  elif adp == "solidworks":
    snap = _snapshot_from_sw_payload(tool_name, payload)
  elif adp == "creo":
    snap = _snapshot_from_creo_payload(tool_name, payload)
  elif adp == "onshape":
    snap = _snapshot_from_onshape_payload(tool_name, payload)
  elif adp == "autodesk":
    snap = _snapshot_from_autodesk_payload(tool_name, payload)
  elif adp == "catia":
    snap = _snapshot_from_catia_payload(tool_name, payload)
  elif adp == "allegro":
    snap = _snapshot_from_allegro_payload(tool_name, payload)
  elif adp == "opensource":
    step_path = str(
        payload.get("step_path")
        or payload.get("exported_step")
        or ""
    ).strip()
    if step_path and os.path.isfile(step_path):
      snap = extract_step_to_snapshot(step_path)
    if snap is None:
      pcb_path = str(payload.get("pcb_path") or "").strip()
      if pcb_path and os.path.isfile(pcb_path):
        snap = extract_kicad_pcb_to_snapshot(pcb_path)
  if snap is not None and _is_partial_passive_mcad_snapshot(tool_name, snap):
    snap["is_dirty"] = True
    snap["dirty_reason"] = f"partial_passive_snapshot:{tool_name}"
  return snap


def _resolve_occt_python(
    *,
    env: Mapping[str, str] | None = None,
    home_dir: str | os.PathLike[str] | None = None,
    is_windows: bool | None = None,
    system_venv_dirs: Sequence[str | os.PathLike[str]] | None = None,
) -> str:
  """Delegates OCCT/Build123d Python discovery to `cad_checks.occt_env`."""
  return occt_env.resolve_occt_python(
      env=env,
      home_dir=home_dir,
      is_windows=is_windows,
      system_venv_dirs=system_venv_dirs,
  )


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


LARGE_STEP_SIZE_THRESHOLD_BYTES = 15 * 1024 * 1024
MAX_AUTO_STEP_EXTRACT_TIMEOUT_S = 180.0


def _resolve_step_extract_timeout_s(
    timeout_s: float | None = None,
    *,
    file_size_bytes: int | None = None,
) -> float:
  """Resolves STEP extraction timeout with env override and file-size scaling."""
  if timeout_s is not None and not isinstance(timeout_s, bool):
    try:
      explicit = float(timeout_s)
      if math.isfinite(explicit) and explicit > 0.0:
        return explicit
    except (TypeError, ValueError):
      pass
  env_raw = os.environ.get("GEMCAD_MODEL_DB_STEP_TIMEOUT_S", "").strip()
  if env_raw:
    try:
      env_val = float(env_raw)
      if math.isfinite(env_val) and env_val > 0.0:
        return env_val
    except ValueError:
      pass
  if (
      file_size_bytes is not None
      and int(file_size_bytes) >= LARGE_STEP_SIZE_THRESHOLD_BYTES
  ):
    size_mb = float(file_size_bytes) / (1024.0 * 1024.0)
    scaled = round(DEFAULT_STEP_EXTRACT_TIMEOUT_S + ((size_mb - 10.0) * 1.5), 1)
    return min(
        MAX_AUTO_STEP_EXTRACT_TIMEOUT_S,
        max(DEFAULT_STEP_EXTRACT_TIMEOUT_S, scaled),
    )
  return DEFAULT_STEP_EXTRACT_TIMEOUT_S


def _extract_step_with_freecad(
    freecad_bin: str,
    resolved: str,
    *,
    req_detail: str,
    comp_flt: str,
    eff_max_faces: int,
    eff_timeout_s: float,
    error_out: MutableMapping[str, Any] | None,
) -> dict[str, Any] | None:
  """Extracts STEP geometry via FreeCAD's bundled OpenCASCADE kernel."""
  with tempfile.TemporaryDirectory(prefix="gemcad_fc_step_") as tmp_dir:
    out_json = os.path.join(tmp_dir, "step_snapshot.json")
    script_path = os.path.join(tmp_dir, "extract_step.py")
    fc_script = script_loader.render_python_script(
        "freecad_model_db_driver.py",
        config={
            "step_file": resolved,
            "out_json": out_json,
            "req_detail": req_detail,
            "comp_flt": comp_flt,
            "max_faces": eff_max_faces,
            "soft_budget_s": round(max(5.0, float(eff_timeout_s) * 0.65), 3),
        },
        subdir="cad_checks",
        anchor_file=__file__,
    )
    with open(script_path, "w", encoding="utf-8") as wf:
      wf.write(fc_script)
    fc_env = os.environ.copy()
    fc_env.setdefault("QT_QPA_PLATFORM", "offscreen")
    try:
      proc = subprocess.run(
          [freecad_bin, script_path],
          stdin=subprocess.DEVNULL,
          capture_output=True,
          text=True,
          encoding="utf-8",
          errors="replace",
          timeout=eff_timeout_s,
          env=fc_env,
          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
          check=False,
      )
    except subprocess.TimeoutExpired:
      if error_out is not None:
        error_out["error_code"] = "step_extract_timeout"
        error_out["timeout_s"] = eff_timeout_s
        error_out["error"] = (
            f"STEP extraction via FreeCAD timed out after {eff_timeout_s:.1f}s"
            f" for {os.path.basename(resolved)!r}"
            f" (detail_level={req_detail!r})."
        )
      return None
    except (OSError, subprocess.SubprocessError) as exc:
      if error_out is not None:
        error_out["error_code"] = "step_extract_failed"
        error_out["error"] = (
            "FreeCAD STEP extraction subprocess failed for"
            f" {os.path.basename(resolved)!r}: {exc}"
        )
      return None
    if not os.path.isfile(out_json):
      if error_out is not None:
        detail = (
            (proc.stderr or "").strip()[-400:]
            or (proc.stdout or "").strip()[-200:]
            or f"exit code {proc.returncode}"
        )
        error_out["error_code"] = "step_extract_failed"
        error_out["returncode"] = proc.returncode
        error_out["error"] = (
            f"FreeCAD STEP extraction failed for {os.path.basename(resolved)!r}"
            f" (rc={proc.returncode}): {detail}"
        )
      return None
    try:
      with open(out_json, "r", encoding="utf-8") as rf:
        return json.load(rf)
    except (OSError, ValueError) as exc:
      if error_out is not None:
        error_out["error_code"] = "step_extract_failed"
        error_out["error"] = (
            "FreeCAD STEP extraction produced invalid JSON for"
            f" {os.path.basename(resolved)!r}: {exc}"
        )
      return None


def scan_step_iso10303_metadata(
    step_path: str,
    *,
    max_scan_bytes: int = _STEP_ISO_SCAN_MAX_BYTES,
    max_scan_s: float = _STEP_ISO_SCAN_MAX_S,
    max_names: int = _STEP_ISO_SCAN_MAX_NAMES,
) -> dict[str, Any]:
  """Scans ISO-10303-21 text for real `PRODUCT` and occurrence names only.

  Pure-Python bounded read-only metadata pre-scan used when large STEP files
  hand off asynchronously or time out, so callers can narrow `component_filter`
  immediately. Never synthesizes geometry, coordinates, or mass properties.

  Args:
    step_path: Path to a local `.step`/`.stp` file.
    max_scan_bytes: Hard cap on bytes scanned from the file.
    max_scan_s: Hard wall-clock cap in seconds for the metadata scan.
    max_names: Maximum distinct product / occurrence names to collect.

  Returns:
    Dict with `product_names_sample`, `assembly_occurrence_sample`,
    `product_count_scanned`, `scan_truncated`, and `file_size_bytes`.
  """
  resolved = os.path.abspath(os.path.expanduser(str(step_path or "")))
  out: dict[str, Any] = {
      "product_names_sample": [],
      "assembly_occurrence_sample": [],
      "product_count_scanned": 0,
      "scan_truncated": False,
      "file_size_bytes": 0,
  }
  if not resolved or not os.path.isfile(resolved):
    return out
  try:
    file_size = int(os.path.getsize(resolved))
  except OSError:
    return out
  out["file_size_bytes"] = file_size

  t0 = time.monotonic()
  eff_max_bytes = max(4096, int(max_scan_bytes))
  eff_max_s = max(0.05, float(max_scan_s))
  eff_max_names = max(1, int(max_names))
  products: list[str] = []
  seen_products: set[str] = set()
  occurrences: list[str] = []
  seen_occ: set[str] = set()
  product_count = 0
  scanned_bytes = 0
  truncated = False

  def _clean_step_str(raw_b: bytes) -> str:
    txt = raw_b.decode("latin-1", errors="replace").replace("''", "'")
    txt = _ISO_CTRL_CHAR_RE.sub(" ", txt).strip()
    if len(txt) > _STEP_ISO_SCAN_MAX_NAME_CHARS:
      txt = txt[:_STEP_ISO_SCAN_MAX_NAME_CHARS].rstrip()
    return txt

  try:
    with open(resolved, "rb") as rf:
      carry = b""
      while scanned_bytes < eff_max_bytes:
        if (time.monotonic() - t0) >= eff_max_s:
          truncated = True
          break
        to_read = min(_STEP_ISO_SCAN_CHUNK_BYTES, eff_max_bytes - scanned_bytes)
        chunk = rf.read(to_read)
        if not chunk:
          break
        scanned_bytes += len(chunk)
        carry_len = len(carry)
        buf = carry + chunk
        for m in _ISO_PRODUCT_RE.finditer(buf):
          if m.end() <= carry_len:
            continue
          product_count += 1
          p_id = _clean_step_str(m.group(1))
          p_nm = _clean_step_str(m.group(2))
          cand = p_nm if p_nm.upper() not in _ISO_GENERIC_NAMES else p_id
          if cand and cand.upper() not in _ISO_GENERIC_NAMES:
            low = cand.lower()
            if low not in seen_products and len(products) < eff_max_names:
              seen_products.add(low)
              products.append(cand)
        if len(occurrences) < eff_max_names:
          for m in _ISO_NAUO_RE.finditer(buf):
            if m.end() <= carry_len:
              continue
            o_id = _clean_step_str(m.group(1))
            o_nm = _clean_step_str(m.group(2))
            cand = o_nm if o_nm.upper() not in _ISO_GENERIC_NAMES else o_id
            if cand and cand.upper() not in _ISO_GENERIC_NAMES:
              low = cand.lower()
              if low not in seen_occ and len(occurrences) < eff_max_names:
                seen_occ.add(low)
                occurrences.append(cand)
        if len(products) >= eff_max_names and len(occurrences) >= eff_max_names:
          if scanned_bytes < file_size:
            truncated = True
          break
        carry = buf[-_STEP_ISO_SCAN_OVERLAP_BYTES:]
      if scanned_bytes < file_size:
        truncated = True
  except OSError:
    return out

  out["product_names_sample"] = products
  out["assembly_occurrence_sample"] = occurrences
  out["product_count_scanned"] = product_count
  out["scan_truncated"] = truncated
  return out


@dataclasses.dataclass
class _StepExtractJob:
  """Tracks one background OpenCASCADE STEP snapshot extraction subprocess."""

  job_id: str
  dedup_key: str
  conv_id: str
  adapter: str
  doc_key: str
  step_path: str
  step_size_bytes: int
  detail_level: str
  component_filter: str
  max_faces: int
  py_exe: str
  started_at: float
  deadline_ts: float
  sync_wait_s: float
  proc: subprocess.Popen[Any]
  tmp_dir: str
  script_path: str
  out_json_path: str
  phase_path: str
  stdout_log_path: str
  stderr_log_path: str
  stdout_fh: Any = None
  stderr_fh: Any = None
  killed_by_reaper: bool = False
  cancelled: bool = False
  iso_metadata_cache: dict[str, Any] | None = None
  skip_xcaf: bool = False
  respawning_non_xcaf: bool = False
  primary_xcaf_crash_rc: int | None = None
  primary_xcaf_crash_signal: str = ""


_MIN_NON_XCAF_FALLBACK_BUDGET_S = 5.0
_RETRYABLE_NON_XCAF_SIGNAL_NAMES = frozenset({
    "SIGSEGV",
    "SIGABRT",
    "SIGBUS",
    "SIGFPE",
    "SIGILL",
})
_WINDOWS_OCCT_CRASH_CODES: dict[int, tuple[str, bool]] = {
    0xC0000005: ("STATUS_ACCESS_VIOLATION", True),
    -1073741819: ("STATUS_ACCESS_VIOLATION", True),
    0xC00000FD: ("STATUS_STACK_OVERFLOW", True),
    -1073741571: ("STATUS_STACK_OVERFLOW", True),
    0xC0000409: ("STATUS_STACK_BUFFER_OVERRUN", True),
    -1073740791: ("STATUS_STACK_BUFFER_OVERRUN", True),
}
_POSIX_SHELL_SIGNAL_CODES: dict[int, tuple[str, bool]] = {
    132: ("SIGILL", True),
    134: ("SIGABRT", True),
    135: ("SIGBUS", True),
    136: ("SIGFPE", True),
    137: ("SIGKILL", False),
    139: ("SIGSEGV", True),
}


def _classify_occt_crash_returncode(rc: int | None) -> tuple[str, bool]:
  """Classifies native OCCT crash return codes into `(signal_name, retryable_non_xcaf)`."""
  if rc is None or rc == 0:
    return ("", False)
  if rc in _WINDOWS_OCCT_CRASH_CODES:
    return _WINDOWS_OCCT_CRASH_CODES[rc]
  if rc in _POSIX_SHELL_SIGNAL_CODES:
    return _POSIX_SHELL_SIGNAL_CODES[rc]
  if rc < 0:
    sig_num = -rc
    try:
      sig_name = signal.Signals(sig_num).name
    except ValueError:
      sig_name = f"SIG{sig_num}"
    return (sig_name, sig_name in _RETRYABLE_NON_XCAF_SIGNAL_NAMES)
  return ("", False)


def _enrich_step_snapshot_with_xcaf_fallback(
    snap: dict[str, Any],
    resolved: str,
    *,
    primary_rc: int | None,
    primary_signal: str,
    iso_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """Annotates a non-XCAF fallback snapshot with crash context and ISO-10303 names."""
  nm = snap.get("native_metadata")
  if not isinstance(nm, dict):
    nm = {}
    snap["native_metadata"] = nm
  nm["xcaf_fallback_used"] = True
  nm["xcaf_names_unavailable"] = True
  if primary_rc is not None:
    nm["primary_xcaf_crash_rc"] = int(primary_rc)
  if primary_signal:
    nm["primary_xcaf_crash_signal"] = primary_signal
  scan = (
      iso_meta
      if iso_meta is not None
      else scan_step_iso10303_metadata(resolved)
  )
  if scan.get("product_names_sample"):
    nm["step_product_names_sample"] = list(scan["product_names_sample"][:40])
    nm["step_metadata_scan"] = scan
  return snap


def _build_step_extract_crash_result(
    resolved: str,
    *,
    rc: int,
    crash_signal: str,
    req_detail: str,
    stderr_tail: str = "",
    stdout_tail: str = "",
    job_id: str = "",
    last_phase: dict[str, Any] | None = None,
    iso_meta: dict[str, Any] | None = None,
    fallback_attempted: bool = False,
    fallback_error: str = "",
    primary_rc: int | None = None,
    primary_signal: str = "",
) -> dict[str, Any]:
  """Builds a structured native OCCT crash payload with ISO-10303 metadata."""
  base = os.path.basename(resolved)
  phase_name = str((last_phase or {}).get("phase") or "").strip()
  phase_note = f" during phase {phase_name!r}" if phase_name else ""
  fb_note = (
      " (non-XCAF STEPControl_Reader fallback also failed)"
      if fallback_attempted
      else ""
  )
  detail = stderr_tail or stdout_tail or f"exit code {rc}"
  msg = (
      f"OpenCASCADE crashed with {crash_signal} (rc={rc}) while indexing"
      f" {base!r}{phase_note}{fb_note}: {detail}"
  )
  scan = (
      iso_meta
      if iso_meta is not None
      else scan_step_iso10303_metadata(resolved)
  )
  has_names = bool(scan.get("product_names_sample"))
  if has_names:
    names_hint = (
        " Pure-Python ISO-10303-21 PRODUCT names are included in"
        " `step_product_names_sample`."
    )
  else:
    names_hint = ""
  if crash_signal == "SIGKILL":
    remediation = (
        f"OpenCASCADE was killed with SIGKILL (rc={rc}, commonly host OOM on"
        " large STEP assemblies)."
        f"{names_hint} Inspect the assembly in a connected native desktop CAD"
        " session (NX/SolidWorks/Creo) or export a smaller sub-assembly STEP."
    )
  else:
    detail_hint = (
        " Inspect"
        if req_detail == "summary"
        else " Retry with `detail_level='summary'` or inspect"
    )
    remediation = (
        f"OpenCASCADE crashed with {crash_signal} (rc={rc}) while importing"
        f" {base!r}{fb_note}.{names_hint}{detail_hint} the model in a"
        " connected native desktop CAD session (NX/SolidWorks/Creo) or"
        " re-export a smaller sub-assembly STEP."
    )
  res: dict[str, Any] = {
      "status": "error",
      "ok": False,
      "error_code": "step_extract_crashed",
      "returncode": rc,
      "crash_signal": crash_signal,
      "xcaf_fallback_attempted": bool(fallback_attempted),
      "error": msg,
      "remediation": remediation,
  }
  if job_id:
    res["job_id"] = job_id
  if phase_name:
    res["last_phase"] = phase_name
  if fallback_error:
    res["xcaf_fallback_error"] = fallback_error
  if primary_rc is not None:
    res["primary_xcaf_crash_rc"] = int(primary_rc)
  if primary_signal:
    res["primary_xcaf_crash_signal"] = primary_signal
  if has_names:
    res["step_product_names_sample"] = list(scan["product_names_sample"][:40])
    res["step_metadata_scan"] = scan
  return res


_STEP_EXTRACT_JOBS_LOCK = threading.Lock()
_ACTIVE_STEP_EXTRACT_JOBS: dict[str, _StepExtractJob] = {}
_STEP_EXTRACT_JOBS_BY_DEDUP: dict[str, str] = {}
_FINALIZING_STEP_EXTRACT_JOBS: dict[
    str, tuple[_StepExtractJob, threading.Event]
] = {}
_COMPLETED_STEP_EXTRACT_JOBS: dict[str, tuple[float, dict[str, Any]]] = {}


def _close_step_extract_job_handles(job: _StepExtractJob) -> None:
  for attr in ("stdout_fh", "stderr_fh"):
    fh = getattr(job, attr, None)
    if fh is not None:
      setattr(job, attr, None)
      with contextlib.suppress(OSError):
        fh.close()


def _terminate_step_extract_proc(proc: subprocess.Popen[Any]) -> None:
  """Terminates ONLY the exact spawned child OCCT subprocess."""
  if proc.poll() is not None:
    return
  with contextlib.suppress(OSError):
    proc.terminate()
  try:
    proc.wait(timeout=1.5)
  except subprocess.TimeoutExpired:
    with contextlib.suppress(OSError):
      proc.kill()
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
      proc.wait(timeout=1.5)


def _cleanup_step_extract_job(job: _StepExtractJob) -> None:
  _close_step_extract_job_handles(job)
  if job.tmp_dir and os.path.isdir(job.tmp_dir):
    shutil.rmtree(job.tmp_dir, ignore_errors=True)


def _read_step_extract_phase(phase_path: str) -> dict[str, Any]:
  if not phase_path or not os.path.isfile(phase_path):
    return {}
  try:
    parsed = json.loads(
        pathlib.Path(phase_path).read_text(encoding="utf-8", errors="replace")
    )
    return parsed if isinstance(parsed, dict) else {}
  except (OSError, ValueError):
    return {}


def _read_step_extract_log_tail(log_path: str, max_chars: int = 400) -> str:
  if not log_path or not os.path.isfile(log_path):
    return ""
  try:
    txt = (
        pathlib.Path(log_path)
        .read_text(encoding="utf-8", errors="replace")
        .strip()
    )
    return txt[-max_chars:] if txt else ""
  except OSError:
    return ""


def _evict_completed_step_extract_jobs_unlocked(now_mono: float) -> None:
  """Evicts expired or oldest completed STEP jobs beyond the entry cap."""
  stale_completed = [
      jid
      for jid, (done_ts, _) in _COMPLETED_STEP_EXTRACT_JOBS.items()
      if (now_mono - done_ts) > _STEP_JOB_COMPLETED_TTL_S
  ]
  for jid in stale_completed:
    _COMPLETED_STEP_EXTRACT_JOBS.pop(jid, None)
  max_entries = max(1, int(_STEP_JOB_COMPLETED_MAX_ENTRIES))
  if len(_COMPLETED_STEP_EXTRACT_JOBS) > max_entries:
    excess = len(_COMPLETED_STEP_EXTRACT_JOBS) - max_entries
    oldest = sorted(
        _COMPLETED_STEP_EXTRACT_JOBS.items(), key=lambda item: item[1][0]
    )
    for jid, _ in oldest[:excess]:
      _COMPLETED_STEP_EXTRACT_JOBS.pop(jid, None)


def _record_completed_step_extract_job_unlocked(
    job_id: str,
    payload: dict[str, Any],
    *,
    now_mono: float | None = None,
) -> None:
  """Caches a completed STEP job result while enforcing TTL and entry cap."""
  ts = _unbiased_working_clock_s() if now_mono is None else now_mono
  _COMPLETED_STEP_EXTRACT_JOBS[job_id] = (ts, payload)
  _evict_completed_step_extract_jobs_unlocked(ts)


def _reap_expired_step_extract_jobs_unlocked(
    now_mono: float,
) -> list[tuple[_StepExtractJob, threading.Event]]:
  """Removes expired completed entries and overdue running or finished jobs."""
  _evict_completed_step_extract_jobs_unlocked(now_mono)

  reaped: list[tuple[_StepExtractJob, threading.Event]] = []
  for jid, job in list(_ACTIVE_STEP_EXTRACT_JOBS.items()):
    if now_mono >= job.deadline_ts:
      if job.proc.poll() is None:
        job.killed_by_reaper = True
      _ACTIVE_STEP_EXTRACT_JOBS.pop(jid, None)
      if _STEP_EXTRACT_JOBS_BY_DEDUP.get(job.dedup_key) == jid:
        _STEP_EXTRACT_JOBS_BY_DEDUP.pop(job.dedup_key, None)
      fin_ev = threading.Event()
      _FINALIZING_STEP_EXTRACT_JOBS[jid] = (job, fin_ev)
      reaped.append((job, fin_ev))
  return reaped


def _finish_reaped_step_extract_jobs(
    reaped: Sequence[tuple[_StepExtractJob, threading.Event]],
) -> None:
  """Terminates/finalizes reaped jobs, caching outcomes before cleanup."""
  for job, fin_ev in reaped:
    res: dict[str, Any] | None = None
    try:
      if job.killed_by_reaper:
        _terminate_step_extract_proc(job.proc)
      res = _finalize_completed_step_extract_job(
          job, allow_slow_fallbacks=False
      )
    finally:
      with _STEP_EXTRACT_JOBS_LOCK:
        if res is not None:
          _record_completed_step_extract_job_unlocked(job.job_id, res)
        fin_cur = _FINALIZING_STEP_EXTRACT_JOBS.get(job.job_id)
        if fin_cur is not None and fin_cur[1] is fin_ev:
          _FINALIZING_STEP_EXTRACT_JOBS.pop(job.job_id, None)
      fin_ev.set()


def _build_step_extract_in_progress_payload(
    job: _StepExtractJob, *, now_mono: float
) -> dict[str, Any]:
  """Builds a non-error `in_progress` handoff payload for a running STEP job."""
  phase_info = _read_step_extract_phase(job.phase_path)
  phase_name = str(phase_info.get("phase") or "extracting_step")
  elapsed_s = round(max(0.0, now_mono - job.started_at), 3)
  bg_budget_s = round(max(1.0, job.deadline_ts - job.started_at), 1)
  if job.iso_metadata_cache is None:
    job.iso_metadata_cache = scan_step_iso10303_metadata(job.step_path)
  iso_meta = job.iso_metadata_cache
  payload: dict[str, Any] = {
      "status": "in_progress",
      "ok": True,
      "running": True,
      "job_id": job.job_id,
      "file_path": job.step_path,
      "file_size_bytes": job.step_size_bytes,
      "detail_level": job.detail_level,
      "component_filter": job.component_filter,
      "phase": phase_name,
      "elapsed_s": elapsed_s,
      "sync_wait_s": round(job.sync_wait_s, 1),
      "timeout_s": bg_budget_s,
      "recommended_poll_after_s": 5,
      "poll_hint": (
          f"STEP extraction is still running in the background ({phase_name})."
          f" Call `gemcad_query_model_db(job_id={job.job_id!r})` in ~5s to"
          " collect the indexed SQLite snapshot without restarting OpenCASCADE"
          f" parsing, or pass `cancel_job_id={job.job_id!r}` to cancel."
      ),
  }
  for extra_k in ("total_solids", "total_components", "bodies", "faces"):
    if extra_k in phase_info:
      payload[extra_k] = phase_info[extra_k]
  if job.skip_xcaf:
    payload["xcaf_fallback_used"] = True
    if job.primary_xcaf_crash_rc is not None:
      payload["primary_xcaf_crash_rc"] = int(job.primary_xcaf_crash_rc)
    if job.primary_xcaf_crash_signal:
      payload["primary_xcaf_crash_signal"] = job.primary_xcaf_crash_signal
      payload["poll_hint"] = (
          f"Primary XCAF import crashed with {job.primary_xcaf_crash_signal};"
          " lighter non-XCAF STEPControl_Reader fallback is running"
          f" ({phase_name}). Call"
          f" `gemcad_query_model_db(job_id={job.job_id!r})` in ~5s to collect"
          " the indexed SQLite snapshot, or pass"
          f" `cancel_job_id={job.job_id!r}` to cancel."
      )
  if iso_meta.get("product_names_sample"):
    payload["step_product_names_sample"] = list(
        iso_meta["product_names_sample"][:40]
    )
    payload["step_metadata_scan"] = iso_meta
  return payload


def _build_step_extract_timeout_result(
    resolved: str,
    *,
    eff_timeout_s: float,
    req_detail: str,
    stderr_tail: str = "",
    job_id: str = "",
    iso_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """Builds a structured timeout error payload with ISO-10303 metadata sample."""
  msg = (
      f"STEP extraction for {os.path.basename(resolved)!r} timed out after"
      f" {eff_timeout_s:.1f}s (detail_level={req_detail!r})."
  )
  if stderr_tail:
    msg = f"{msg} stderr: {stderr_tail}"
  scan = (
      iso_meta
      if iso_meta is not None
      else scan_step_iso10303_metadata(resolved)
  )
  res: dict[str, Any] = {
      "status": "error",
      "ok": False,
      "error_code": "step_extract_timeout",
      "timeout_s": eff_timeout_s,
      "error": msg,
  }
  if job_id:
    res["job_id"] = job_id
  if scan.get("product_names_sample"):
    res["step_product_names_sample"] = list(scan["product_names_sample"][:40])
    res["step_metadata_scan"] = scan
  return res


def _respawn_step_extract_job_non_xcaf(
    job: _StepExtractJob,
    *,
    primary_rc: int,
    primary_signal: str,
) -> tuple[bool, str]:
  """Respawns a crashed XCAF job once using lighter non-XCAF `STEPControl_Reader`."""
  _close_step_extract_job_handles(job)
  for stale_p in (job.out_json_path, job.phase_path):
    if stale_p and os.path.isfile(stale_p):
      with contextlib.suppress(OSError):
        os.remove(stale_p)
  rem_budget_s = max(1.0, job.deadline_ts - _unbiased_working_clock_s())
  fb_script_path = os.path.join(job.tmp_dir, "driver_non_xcaf.py")
  fb_stdout_path = os.path.join(job.tmp_dir, "stdout_non_xcaf.log")
  fb_stderr_path = os.path.join(job.tmp_dir, "stderr_non_xcaf.log")
  script = script_loader.render_python_script(
      "occt_model_db_driver.py",
      config={
          "step_file": job.step_path,
          "cache_dir": occt_cache.default_brep_cache_dir(),
          "req_detail": job.detail_level,
          "comp_flt": job.component_filter,
          "max_faces": job.max_faces,
          "soft_budget_s": round(max(5.0, float(rem_budget_s) * 0.75), 3),
          "out_json": job.out_json_path,
          "phase_path": job.phase_path,
          "skip_xcaf": True,
      },
      subdir="cad_checks",
      anchor_file=__file__,
      preamble_sources=(occt_cache.OCCT_CACHE_AND_BBOX_HELPERS_SRC,),
  )
  stdout_fh: Any = None
  stderr_fh: Any = None
  try:
    pathlib.Path(fb_script_path).write_text(script, encoding="utf-8")
    stdout_fh = open(fb_stdout_path, "wb")
    stderr_fh = open(fb_stderr_path, "wb")
    proc = subprocess.Popen(
        [job.py_exe, fb_script_path],
        stdin=subprocess.DEVNULL,
        stdout=stdout_fh,
        stderr=stderr_fh,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
  except (OSError, subprocess.SubprocessError) as exc:
    for fh in (stdout_fh, stderr_fh):
      if fh is not None:
        with contextlib.suppress(OSError):
          fh.close()
    return (False, str(exc))
  with _STEP_EXTRACT_JOBS_LOCK:
    job.proc = proc
    job.script_path = fb_script_path
    job.stdout_log_path = fb_stdout_path
    job.stderr_log_path = fb_stderr_path
    job.stdout_fh = stdout_fh
    job.stderr_fh = stderr_fh
    job.primary_xcaf_crash_rc = primary_rc
    job.primary_xcaf_crash_signal = primary_signal
    job.skip_xcaf = True
  return (True, "")


def _finalize_completed_step_extract_job(
    job: _StepExtractJob,
    *,
    allow_slow_fallbacks: bool = True,
) -> dict[str, Any]:
  """Reads output from a finished background STEP extraction subprocess."""
  rc = job.proc.poll()
  _close_step_extract_job_handles(job)
  last_phase = _read_step_extract_phase(job.phase_path)
  try:
    if job.killed_by_reaper:
      return _build_step_extract_timeout_result(
          job.step_path,
          eff_timeout_s=round(max(1.0, job.deadline_ts - job.started_at), 1),
          req_detail=job.detail_level,
          stderr_tail=_read_step_extract_log_tail(job.stderr_log_path),
          job_id=job.job_id,
          iso_meta=job.iso_metadata_cache,
      )
    parsed_snap: Any = None
    if rc == 0 and os.path.isfile(job.out_json_path):
      try:
        parsed_snap = json.loads(
            pathlib.Path(job.out_json_path).read_text(
                encoding="utf-8", errors="replace"
            )
        )
      except (OSError, ValueError) as exc:
        return {
            "status": "error",
            "ok": False,
            "job_id": job.job_id,
            "error_code": "step_extract_failed",
            "error": (
                "STEP extraction produced invalid JSON for"
                f" {os.path.basename(job.step_path)!r}: {exc}"
            ),
        }
    elif rc == 0 and os.path.isfile(job.stdout_log_path):
      try:
        raw_out = (
            pathlib.Path(job.stdout_log_path)
            .read_text(encoding="utf-8", errors="replace")
            .strip()
        )
      except OSError as exc:
        return {
            "status": "error",
            "ok": False,
            "job_id": job.job_id,
            "error_code": "step_extract_failed",
            "error": (
                "Failed to read STEP extraction stdout log for"
                f" {os.path.basename(job.step_path)!r}: {exc}"
            ),
        }
      if raw_out:
        try:
          parsed_snap = json.loads(raw_out.splitlines()[-1])
        except (ValueError, IndexError):
          parsed_snap = None

    if isinstance(parsed_snap, dict):
      if job.skip_xcaf:
        _enrich_step_snapshot_with_xcaf_fallback(
            parsed_snap,
            job.step_path,
            primary_rc=job.primary_xcaf_crash_rc,
            primary_signal=job.primary_xcaf_crash_signal,
            iso_meta=job.iso_metadata_cache,
        )
      save_cached_step_snapshot(
          job.step_path, parsed_snap, component_filter=job.component_filter
      )
      return {
          "status": "completed",
          "ok": True,
          "job_id": job.job_id,
          "snapshot": parsed_snap,
          "adapter": job.adapter,
          "doc_key": job.doc_key,
          "step_path": job.step_path,
          "component_filter": job.component_filter,
          "detail_level": job.detail_level,
          "elapsed_s": round(
              max(0.0, _unbiased_working_clock_s() - job.started_at), 3
          ),
      }

    stderr_tail = _read_step_extract_log_tail(job.stderr_log_path, 400)
    stdout_tail = _read_step_extract_log_tail(job.stdout_log_path, 200)
    combined = f"{stderr_tail}\n{stdout_tail}"
    if occt_env.is_missing_ocp_error(combined):
      fallback_err_payload: dict[str, Any] | None = None
      if allow_slow_fallbacks:
        fallback_py = occt_env.find_working_occt_python(
            failed_python=job.py_exe
        )
        if fallback_py:
          fb_err: dict[str, Any] = {}
          fb_snap = _run_sync_occt_step_extract(
              fallback_py,
              job.step_path,
              req_detail=job.detail_level,
              comp_flt=job.component_filter,
              eff_max_faces=job.max_faces,
              eff_timeout_s=max(
                  15.0, job.deadline_ts - _unbiased_working_clock_s()
              ),
              error_out=fb_err,
          )
          if fb_snap is not None:
            return {
                "status": "completed",
                "ok": True,
                "job_id": job.job_id,
                "snapshot": fb_snap,
                "adapter": job.adapter,
                "doc_key": job.doc_key,
                "step_path": job.step_path,
                "component_filter": job.component_filter,
                "detail_level": job.detail_level,
                "elapsed_s": round(
                    max(0.0, _unbiased_working_clock_s() - job.started_at), 3
                ),
            }
          if fb_err:
            fallback_err_payload = {
                "status": "error",
                "ok": False,
                **fb_err,
                "job_id": job.job_id,
            }
        freecad_bin = _resolve_freecad_cmd()
        if freecad_bin:
          fc_err: dict[str, Any] = {}
          fc_snap = _extract_step_with_freecad(
              freecad_bin,
              job.step_path,
              req_detail=job.detail_level,
              comp_flt=job.component_filter,
              eff_max_faces=job.max_faces,
              eff_timeout_s=max(
                  15.0, job.deadline_ts - _unbiased_working_clock_s()
              ),
              error_out=fc_err,
          )
          if fc_snap is not None:
            save_cached_step_snapshot(
                job.step_path, fc_snap, component_filter=job.component_filter
            )
            return {
                "status": "completed",
                "ok": True,
                "job_id": job.job_id,
                "snapshot": fc_snap,
                "adapter": job.adapter,
                "doc_key": job.doc_key,
                "step_path": job.step_path,
                "component_filter": job.component_filter,
                "detail_level": job.detail_level,
                "elapsed_s": round(
                    max(0.0, _unbiased_working_clock_s() - job.started_at), 3
                ),
            }
          if fc_err and fallback_err_payload is None:
            fallback_err_payload = {
                "status": "error",
                "ok": False,
                **fc_err,
                "job_id": job.job_id,
            }
      if fallback_err_payload is not None:
        return fallback_err_payload
      return {
          "status": "error",
          "ok": False,
          "job_id": job.job_id,
          "error_code": "occt_venv_missing",
          "error": (
              "OpenCASCADE (OCP/build123d) Python venv lacks `OCP`; cannot"
              f" index STEP file {job.step_path!r}."
          ),
      }
    crash_sig, _ = _classify_occt_crash_returncode(rc)
    if crash_sig:
      assert rc is not None
      return _build_step_extract_crash_result(
          job.step_path,
          rc=rc,
          crash_signal=crash_sig,
          req_detail=job.detail_level,
          stderr_tail=stderr_tail,
          stdout_tail=stdout_tail,
          job_id=job.job_id,
          last_phase=last_phase,
          iso_meta=job.iso_metadata_cache,
          fallback_attempted=job.skip_xcaf,
          primary_rc=job.primary_xcaf_crash_rc,
          primary_signal=job.primary_xcaf_crash_signal,
      )
    detail = stderr_tail or stdout_tail or f"exit code {rc}"
    err_res: dict[str, Any] = {
        "status": "error",
        "ok": False,
        "job_id": job.job_id,
        "error_code": "step_extract_failed",
        "returncode": rc,
        "error": (
            f"STEP extraction failed for {os.path.basename(job.step_path)!r}"
            f" (rc={rc}): {detail}"
        ),
    }
    if job.skip_xcaf:
      err_res["xcaf_fallback_attempted"] = True
      if job.primary_xcaf_crash_rc is not None:
        err_res["primary_xcaf_crash_rc"] = int(job.primary_xcaf_crash_rc)
      if job.primary_xcaf_crash_signal:
        err_res["primary_xcaf_crash_signal"] = job.primary_xcaf_crash_signal
      scan = (
          job.iso_metadata_cache
          if job.iso_metadata_cache is not None
          else scan_step_iso10303_metadata(job.step_path)
      )
      if scan.get("product_names_sample"):
        err_res["step_product_names_sample"] = list(
            scan["product_names_sample"][:40]
        )
        err_res["step_metadata_scan"] = scan
    return err_res
  finally:
    _cleanup_step_extract_job(job)


def _build_step_extract_cancelled_payload(
    job: _StepExtractJob,
) -> dict[str, Any]:
  """Builds the structured response for a cancelled background STEP job."""
  return {
      "status": "cancelled",
      "ok": True,
      "job_id": job.job_id,
      "cancelled": True,
      "file_path": job.step_path,
  }


def cancel_step_extract_job(job_id: str) -> dict[str, Any]:
  """Cancels a running background STEP extraction job by exact child PID."""
  clean_id = str(job_id or "").strip()
  if not clean_id:
    return {
        "status": "error",
        "ok": False,
        "error_code": "invalid_arguments",
        "error": "Provide a non-empty `cancel_job_id`.",
    }
  cancelled_payload: dict[str, Any] | None = None
  cancelled_respawning = False
  with _STEP_EXTRACT_JOBS_LOCK:
    now_mono = _unbiased_working_clock_s()
    job = _ACTIVE_STEP_EXTRACT_JOBS.pop(clean_id, None)
    if job is not None:
      job.cancelled = True
      if _STEP_EXTRACT_JOBS_BY_DEDUP.get(job.dedup_key) == clean_id:
        _STEP_EXTRACT_JOBS_BY_DEDUP.pop(job.dedup_key, None)
      cancelled_payload = _build_step_extract_cancelled_payload(job)
      _record_completed_step_extract_job_unlocked(
          clean_id, cancelled_payload, now_mono=now_mono
      )
    else:
      fin_entry = _FINALIZING_STEP_EXTRACT_JOBS.get(clean_id)
      if fin_entry is not None and fin_entry[0].respawning_non_xcaf:
        fin_job = fin_entry[0]
        fin_job.cancelled = True
        cancelled_respawning = True
        cancelled_payload = _build_step_extract_cancelled_payload(fin_job)
        _record_completed_step_extract_job_unlocked(
            clean_id, cancelled_payload, now_mono=now_mono
        )
    reaped = _reap_expired_step_extract_jobs_unlocked(now_mono)
  _finish_reaped_step_extract_jobs(reaped)
  if cancelled_respawning:
    assert cancelled_payload is not None
    return dict(cancelled_payload)
  if job is None:
    return {
        "status": "ok",
        "ok": True,
        "job_id": clean_id,
        "cancelled": False,
        "message": (
            f"STEP extraction job {clean_id!r} was not active (already"
            " finished or expired)."
        ),
    }
  _terminate_step_extract_proc(job.proc)
  _cleanup_step_extract_job(job)
  assert cancelled_payload is not None
  return dict(cancelled_payload)


def _wait_for_finalizing_step_extract_job(
    clean_id: str,
    fin_entry: tuple[_StepExtractJob, threading.Event],
    *,
    wait_s: float,
) -> dict[str, Any] | None:
  """Waits up to `wait_s` for finalization; returns result or progress."""
  fin_job, fin_ev = fin_entry
  if wait_s > 0.0:
    fin_ev.wait(timeout=wait_s)
  with _STEP_EXTRACT_JOBS_LOCK:
    completed_entry = _COMPLETED_STEP_EXTRACT_JOBS.get(clean_id)
    still_finalizing = _FINALIZING_STEP_EXTRACT_JOBS.get(clean_id) is fin_entry
  if completed_entry is not None:
    return dict(completed_entry[1])
  if fin_job.cancelled:
    return _build_step_extract_cancelled_payload(fin_job)
  if still_finalizing:
    return _build_step_extract_in_progress_payload(
        fin_job, now_mono=_unbiased_working_clock_s()
    )
  return None


def poll_step_extract_job(
    job_id: str,
    *,
    timeout_s: float | None = None,
    wait_s: float | None = None,
) -> dict[str, Any]:
  """Polls an active or recently completed background STEP extraction job."""
  clean_id = str(job_id or "").strip()
  now_mono = _unbiased_working_clock_s()
  eff_wait = _STEP_JOB_POLL_WAIT_S
  if wait_s is not None and not isinstance(wait_s, bool):
    try:
      parsed_w = float(wait_s)
      if math.isfinite(parsed_w):
        eff_wait = min(MAX_STEP_BG_TIMEOUT_S, max(0.0, parsed_w))
    except (TypeError, ValueError):
      pass
  parsed_to_ext: float | None = None
  if timeout_s is not None and not isinstance(timeout_s, bool):
    try:
      cand_to = float(timeout_s)
      if math.isfinite(cand_to) and cand_to > 0.0:
        parsed_to_ext = min(MAX_STEP_BG_TIMEOUT_S, cand_to)
    except (TypeError, ValueError):
      parsed_to_ext = None
  with _STEP_EXTRACT_JOBS_LOCK:
    # Apply caller timeout extension BEFORE reaping so an overdue job the
    # caller explicitly extends is not killed right before extension applies.
    target_active = _ACTIVE_STEP_EXTRACT_JOBS.get(clean_id)
    if target_active is not None and parsed_to_ext is not None:
      requested_deadline = target_active.started_at + parsed_to_ext
      if requested_deadline > target_active.deadline_ts:
        target_active.deadline_ts = requested_deadline
    reaped = _reap_expired_step_extract_jobs_unlocked(now_mono)
    job = _ACTIVE_STEP_EXTRACT_JOBS.get(clean_id)
    fin_entry_wait = (
        None if job is not None else _FINALIZING_STEP_EXTRACT_JOBS.get(clean_id)
    )
    completed_entry = (
        None
        if (job is not None or fin_entry_wait is not None)
        else _COMPLETED_STEP_EXTRACT_JOBS.get(clean_id)
    )
  _finish_reaped_step_extract_jobs(reaped)

  if fin_entry_wait is not None:
    waited_res = _wait_for_finalizing_step_extract_job(
        clean_id, fin_entry_wait, wait_s=eff_wait
    )
    if waited_res is not None:
      return waited_res
    with _STEP_EXTRACT_JOBS_LOCK:
      completed_entry = _COMPLETED_STEP_EXTRACT_JOBS.get(clean_id)
      active_after_wait = _ACTIVE_STEP_EXTRACT_JOBS.get(clean_id)
    if completed_entry is not None:
      return dict(completed_entry[1])
    if active_after_wait is not None:
      return _build_step_extract_in_progress_payload(
          active_after_wait, now_mono=_unbiased_working_clock_s()
      )
  if completed_entry is not None:
    return dict(completed_entry[1])
  if job is None:
    return {
        "status": "error",
        "ok": False,
        "error_code": "step_extract_job_not_found",
        "job_id": clean_id,
        "error": (
            f"Background STEP extraction job {clean_id!r} was not found or"
            " has expired."
        ),
        "remediation": (
            "Re-run `gemcad_query_model_db(file_path=...)` to start a fresh"
            " STEP extraction."
        ),
    }

  if job.proc.poll() is None:
    poll_deadline = now_mono + eff_wait
    prev_wall = time.time()
    prev_work = _unbiased_working_clock_s()
    while job.proc.poll() is None:
      cur_work = _unbiased_working_clock_s()
      rem_hard = job.deadline_ts - cur_work
      rem_poll = poll_deadline - cur_work
      if rem_hard <= 0.0 or rem_poll <= 0.0:
        break
      wait_step = min(1.0, rem_hard, rem_poll)
      with contextlib.suppress(subprocess.TimeoutExpired):
        job.proc.wait(timeout=wait_step)
      after_work = _unbiased_working_clock_s()
      after_wall = time.time()
      gap_s = (after_wall - prev_wall) - max(0.0, after_work - prev_work)
      prev_wall, prev_work = after_wall, after_work
      if gap_s >= _SLEEP_WAKE_GAP_THRESHOLD_S:
        logging.info(
            "Sleep/wake detected while polling STEP extract job %s (~%.1fs"
            " asleep); preserving awake budget.",
            job.job_id,
            gap_s,
        )

  now_after = _unbiased_working_clock_s()
  rem_wait_s = max(0.0, eff_wait - (now_after - now_mono))
  if job.cancelled:
    return _build_step_extract_cancelled_payload(job)
  if job.proc.poll() is None:
    if now_after >= job.deadline_ts:
      fin_ev_to: threading.Event | None = None
      other_fin_entry: tuple[_StepExtractJob, threading.Event] | None = None
      claimed: _StepExtractJob | None = None
      deadline_extended = False
      with _STEP_EXTRACT_JOBS_LOCK:
        target = _ACTIVE_STEP_EXTRACT_JOBS.get(job.job_id)
        if (
            target is not None
            and _unbiased_working_clock_s() < target.deadline_ts
        ):
          deadline_extended = True
        elif target is not None:
          claimed = _ACTIVE_STEP_EXTRACT_JOBS.pop(job.job_id, None)
        if claimed is not None:
          if (
              _STEP_EXTRACT_JOBS_BY_DEDUP.get(claimed.dedup_key)
              == claimed.job_id
          ):
            _STEP_EXTRACT_JOBS_BY_DEDUP.pop(claimed.dedup_key, None)
          fin_ev_to = threading.Event()
          _FINALIZING_STEP_EXTRACT_JOBS[claimed.job_id] = (claimed, fin_ev_to)
        elif not deadline_extended:
          other_fin_entry = _FINALIZING_STEP_EXTRACT_JOBS.get(clean_id)
      if not deadline_extended:
        if claimed is not None and fin_ev_to is not None:
          to_res: dict[str, Any] | None = None
          try:
            claimed.killed_by_reaper = True
            _terminate_step_extract_proc(claimed.proc)
            to_res = _finalize_completed_step_extract_job(claimed)
          finally:
            with _STEP_EXTRACT_JOBS_LOCK:
              if to_res is not None:
                _record_completed_step_extract_job_unlocked(
                    claimed.job_id, to_res
                )
              fin_cur = _FINALIZING_STEP_EXTRACT_JOBS.get(claimed.job_id)
              if fin_cur is not None and fin_cur[1] is fin_ev_to:
                _FINALIZING_STEP_EXTRACT_JOBS.pop(claimed.job_id, None)
            fin_ev_to.set()
          if to_res is not None:
            return to_res
        if other_fin_entry is not None:
          waited_to = _wait_for_finalizing_step_extract_job(
              clean_id, other_fin_entry, wait_s=rem_wait_s
          )
          if waited_to is not None:
            return waited_to
        with _STEP_EXTRACT_JOBS_LOCK:
          done_hit = _COMPLETED_STEP_EXTRACT_JOBS.get(clean_id)
          active_hit_to = _ACTIVE_STEP_EXTRACT_JOBS.get(clean_id)
        if done_hit is not None:
          return dict(done_hit[1])
        if active_hit_to is not None:
          return _build_step_extract_in_progress_payload(
              active_hit_to, now_mono=_unbiased_working_clock_s()
          )
        if job.cancelled:
          return _build_step_extract_cancelled_payload(job)
    if job.cancelled:
      return _build_step_extract_cancelled_payload(job)
    return _build_step_extract_in_progress_payload(job, now_mono=now_after)

  fin_ev_done: threading.Event | None = None
  other_done_entry: tuple[_StepExtractJob, threading.Event] | None = None
  with _STEP_EXTRACT_JOBS_LOCK:
    claimed_done = _ACTIVE_STEP_EXTRACT_JOBS.pop(job.job_id, None)
    if claimed_done is not None:
      if (
          _STEP_EXTRACT_JOBS_BY_DEDUP.get(claimed_done.dedup_key)
          == claimed_done.job_id
      ):
        _STEP_EXTRACT_JOBS_BY_DEDUP.pop(claimed_done.dedup_key, None)
      _, maybe_retry_non_xcaf = _classify_occt_crash_returncode(
          claimed_done.proc.poll()
      )
      if (
          maybe_retry_non_xcaf
          and not claimed_done.skip_xcaf
          and not claimed_done.killed_by_reaper
          and not claimed_done.cancelled
          and (claimed_done.deadline_ts - _unbiased_working_clock_s())
          >= _MIN_NON_XCAF_FALLBACK_BUDGET_S
      ):
        claimed_done.respawning_non_xcaf = True
      fin_ev_done = threading.Event()
      _FINALIZING_STEP_EXTRACT_JOBS[claimed_done.job_id] = (
          claimed_done,
          fin_ev_done,
      )
    else:
      other_done_entry = _FINALIZING_STEP_EXTRACT_JOBS.get(clean_id)
  if claimed_done is None:
    if job.cancelled:
      return _build_step_extract_cancelled_payload(job)
    if other_done_entry is not None:
      waited_done = _wait_for_finalizing_step_extract_job(
          clean_id, other_done_entry, wait_s=rem_wait_s
      )
      if waited_done is not None:
        return waited_done
    with _STEP_EXTRACT_JOBS_LOCK:
      done_hit = _COMPLETED_STEP_EXTRACT_JOBS.get(clean_id)
      active_hit = _ACTIVE_STEP_EXTRACT_JOBS.get(clean_id)
    if done_hit is not None:
      return dict(done_hit[1])
    if active_hit is not None:
      return _build_step_extract_in_progress_payload(
          active_hit, now_mono=_unbiased_working_clock_s()
      )
    if job.cancelled:
      return _build_step_extract_cancelled_payload(job)
    return {
        "status": "error",
        "ok": False,
        "error_code": "step_extract_job_not_found",
        "job_id": clean_id,
        "error": (
            f"Background STEP extraction job {clean_id!r} completed"
            " concurrently."
        ),
    }
  respawned_non_xcaf = False
  done_res: dict[str, Any] | None = None
  try:
    done_rc = claimed_done.proc.poll()
    crash_sig, retryable_non_xcaf = _classify_occt_crash_returncode(done_rc)
    rem_budget_s = claimed_done.deadline_ts - _unbiased_working_clock_s()
    if (
        retryable_non_xcaf
        and not claimed_done.skip_xcaf
        and not claimed_done.killed_by_reaper
        and not claimed_done.cancelled
        and rem_budget_s >= _MIN_NON_XCAF_FALLBACK_BUDGET_S
    ):
      assert done_rc is not None
      last_phase_primary = _read_step_extract_phase(claimed_done.phase_path)
      stderr_primary = _read_step_extract_log_tail(
          claimed_done.stderr_log_path, 400
      )
      stdout_primary = _read_step_extract_log_tail(
          claimed_done.stdout_log_path, 200
      )
      ok_spawn, spawn_err = _respawn_step_extract_job_non_xcaf(
          claimed_done, primary_rc=done_rc, primary_signal=crash_sig
      )
      if ok_spawn:
        respawned_non_xcaf = True
      else:
        done_res = _build_step_extract_crash_result(
            claimed_done.step_path,
            rc=done_rc,
            crash_signal=crash_sig,
            req_detail=claimed_done.detail_level,
            stderr_tail=stderr_primary,
            stdout_tail=stdout_primary,
            job_id=claimed_done.job_id,
            last_phase=last_phase_primary,
            iso_meta=claimed_done.iso_metadata_cache,
            fallback_attempted=True,
            fallback_error=spawn_err,
        )
        _cleanup_step_extract_job(claimed_done)
    elif claimed_done.cancelled:
      done_res = _build_step_extract_cancelled_payload(claimed_done)
      _cleanup_step_extract_job(claimed_done)
    else:
      done_res = _finalize_completed_step_extract_job(claimed_done)
  finally:
    with _STEP_EXTRACT_JOBS_LOCK:
      claimed_done.respawning_non_xcaf = False
      if respawned_non_xcaf and not claimed_done.cancelled:
        _ACTIVE_STEP_EXTRACT_JOBS[claimed_done.job_id] = claimed_done
        _STEP_EXTRACT_JOBS_BY_DEDUP[claimed_done.dedup_key] = (
            claimed_done.job_id
        )
      elif done_res is not None and not claimed_done.cancelled:
        _record_completed_step_extract_job_unlocked(
            claimed_done.job_id, done_res
        )
      fin_cur = _FINALIZING_STEP_EXTRACT_JOBS.get(claimed_done.job_id)
      if (
          fin_ev_done is not None
          and fin_cur is not None
          and fin_cur[1] is fin_ev_done
      ):
        _FINALIZING_STEP_EXTRACT_JOBS.pop(claimed_done.job_id, None)
    if fin_ev_done is not None:
      fin_ev_done.set()
  if respawned_non_xcaf:
    if claimed_done.cancelled:
      _terminate_step_extract_proc(claimed_done.proc)
      _cleanup_step_extract_job(claimed_done)
      return _build_step_extract_cancelled_payload(claimed_done)
    return poll_step_extract_job(
        clean_id,
        timeout_s=timeout_s,
        wait_s=max(0.0, eff_wait - (_unbiased_working_clock_s() - now_mono)),
    )
  if claimed_done.cancelled:
    return _build_step_extract_cancelled_payload(claimed_done)
  assert done_res is not None
  return done_res


def _run_sync_occt_step_extract(
    py_exe: str,
    resolved: str,
    *,
    req_detail: str,
    comp_flt: str,
    eff_max_faces: int,
    eff_timeout_s: float,
    error_out: MutableMapping[str, Any] | None,
    skip_xcaf: bool = False,
    allow_non_xcaf_fallback: bool = True,
) -> dict[str, Any] | None:
  """Synchronous `subprocess.run` OCCT STEP extractor."""
  t_start = time.monotonic()
  script = script_loader.render_python_script(
      "occt_model_db_driver.py",
      config={
          "step_file": resolved,
          "cache_dir": occt_cache.default_brep_cache_dir(),
          "req_detail": req_detail,
          "comp_flt": comp_flt,
          "max_faces": eff_max_faces,
          "soft_budget_s": round(max(5.0, float(eff_timeout_s) * 0.65), 3),
          "skip_xcaf": bool(skip_xcaf),
      },
      subdir="cad_checks",
      anchor_file=__file__,
      preamble_sources=(occt_cache.OCCT_CACHE_AND_BBOX_HELPERS_SRC,),
  )
  try:
    proc, py_exe, missing_ocp_no_fb = (
        occt_env.run_occt_script_with_ocp_fallback(
            py_exe,
            lambda py_bin: [py_bin, "-c", script],
            run_fn=subprocess.run,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=eff_timeout_s,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
    )
  except subprocess.TimeoutExpired as exc:
    if error_out is not None:
      stderr_raw = exc.stderr
      stderr_txt = (
          stderr_raw.decode("utf-8", errors="replace")
          if isinstance(stderr_raw, (bytes, bytearray))
          else str(stderr_raw or "")
      ).strip()
      tail = stderr_txt[-400:] if stderr_txt else ""
      to_res = _build_step_extract_timeout_result(
          resolved,
          eff_timeout_s=eff_timeout_s,
          req_detail=req_detail,
          stderr_tail=tail,
      )
      error_out.update(to_res)
    return None
  except (OSError, subprocess.SubprocessError) as exc:
    if error_out is not None:
      error_out["error_code"] = "step_extract_failed"
      error_out["error"] = (
          "STEP extraction subprocess failed for"
          f" {os.path.basename(resolved)!r}: {exc}"
      )
    return None
  if proc.returncode != 0 or not proc.stdout.strip():
    if missing_ocp_no_fb:
      freecad_bin = _resolve_freecad_cmd()
      if freecad_bin:
        fc_snap = _extract_step_with_freecad(
            freecad_bin,
            resolved,
            req_detail=req_detail,
            comp_flt=comp_flt,
            eff_max_faces=eff_max_faces,
            eff_timeout_s=eff_timeout_s,
            error_out=error_out,
        )
        if fc_snap is not None:
          save_cached_step_snapshot(
              resolved, fc_snap, component_filter=comp_flt
          )
        return fc_snap
      if error_out is not None:
        error_out["error_code"] = "occt_venv_missing"
        error_out["error"] = (
            "OpenCASCADE (OCP/build123d) Python venv lacks `OCP`; cannot index"
            f" STEP file {resolved!r}."
        )
      return None
    stderr_tail = (proc.stderr or "").strip()[-400:]
    stdout_tail = (proc.stdout or "").strip()[-200:]
    crash_sig, retryable_non_xcaf = _classify_occt_crash_returncode(
        proc.returncode
    )
    if crash_sig:
      remaining_s = float(eff_timeout_s) - (time.monotonic() - t_start)
      if (
          retryable_non_xcaf
          and allow_non_xcaf_fallback
          and not skip_xcaf
          and remaining_s >= _MIN_NON_XCAF_FALLBACK_BUDGET_S
      ):
        fb_err: dict[str, Any] = {}
        fb_snap = _run_sync_occt_step_extract(
            py_exe,
            resolved,
            req_detail=req_detail,
            comp_flt=comp_flt,
            eff_max_faces=eff_max_faces,
            eff_timeout_s=remaining_s,
            error_out=fb_err,
            skip_xcaf=True,
            allow_non_xcaf_fallback=False,
        )
        if fb_snap is not None:
          _enrich_step_snapshot_with_xcaf_fallback(
              fb_snap,
              resolved,
              primary_rc=proc.returncode,
              primary_signal=crash_sig,
          )
          save_cached_step_snapshot(
              resolved, fb_snap, component_filter=comp_flt
          )
          return fb_snap
        if error_out is not None:
          crash_res = _build_step_extract_crash_result(
              resolved,
              rc=proc.returncode,
              crash_signal=crash_sig,
              req_detail=req_detail,
              stderr_tail=stderr_tail,
              stdout_tail=stdout_tail,
              fallback_attempted=True,
              fallback_error=str(fb_err.get("error") or ""),
          )
          error_out.update(crash_res)
        return None
      if error_out is not None:
        crash_res = _build_step_extract_crash_result(
            resolved,
            rc=proc.returncode,
            crash_signal=crash_sig,
            req_detail=req_detail,
            stderr_tail=stderr_tail,
            stdout_tail=stdout_tail,
            fallback_attempted=bool(skip_xcaf),
        )
        error_out.update(crash_res)
      return None
    if error_out is not None:
      detail = stderr_tail or stdout_tail or f"exit code {proc.returncode}"
      error_out["error_code"] = "step_extract_failed"
      error_out["returncode"] = proc.returncode
      error_out["error"] = (
          f"STEP extraction failed for {os.path.basename(resolved)!r}"
          f" (rc={proc.returncode}): {detail}"
      )
    return None
  try:
    parsed_snap = json.loads(proc.stdout.strip().splitlines()[-1])
  except (ValueError, IndexError) as exc:
    if error_out is not None:
      error_out["error_code"] = "step_extract_failed"
      error_out["error"] = (
          "STEP extraction produced invalid JSON for"
          f" {os.path.basename(resolved)!r}: {exc}"
      )
    return None
  if isinstance(parsed_snap, dict):
    if not skip_xcaf:
      save_cached_step_snapshot(
          resolved, parsed_snap, component_filter=comp_flt
      )
    return parsed_snap
  return None


def _start_or_poll_step_extract_popen(
    py_exe: str,
    resolved: str,
    *,
    step_size_bytes: int,
    req_detail: str,
    comp_flt: str,
    eff_max_faces: int,
    eff_timeout_s: float,
    sync_wait_s: float | None,
    conv_id: str,
    adapter: str,
    doc_key: str,
) -> dict[str, Any]:
  """Spawns or reuses a background OCCT STEP extraction job with bounded sync wait."""
  parsed_sync: float | None = None
  if sync_wait_s is not None and not isinstance(sync_wait_s, bool):
    try:
      cand_sync = float(sync_wait_s)
      if math.isfinite(cand_sync) and cand_sync >= 0.0:
        parsed_sync = cand_sync
    except (TypeError, ValueError):
      parsed_sync = None
  bg_timeout_s = min(
      MAX_STEP_BG_TIMEOUT_S,
      max(
          float(eff_timeout_s),
          DEFAULT_STEP_BG_MIN_TIMEOUT_S,
          parsed_sync or 0.0,
      ),
  )
  eff_sync_s = (
      min(parsed_sync, bg_timeout_s)
      if parsed_sync is not None
      else min(DEFAULT_STEP_SYNC_WAIT_S, float(eff_timeout_s), bg_timeout_s)
  )
  fp = local_file_fingerprint(resolved)
  dedup_key = hashlib.sha256(
      (
          f"{resolved}|{fp}|{req_detail}|{comp_flt}|{eff_max_faces}"
          f"|{adapter}|{doc_key}"
      ).encode("utf-8")
  ).hexdigest()[:24]

  now_mono = _unbiased_working_clock_s()
  with _STEP_EXTRACT_JOBS_LOCK:
    reaped = _reap_expired_step_extract_jobs_unlocked(now_mono)
    existing_jid = _STEP_EXTRACT_JOBS_BY_DEDUP.get(dedup_key, "")
    existing_job = (
        _ACTIVE_STEP_EXTRACT_JOBS.get(existing_jid) if existing_jid else None
    )
  _finish_reaped_step_extract_jobs(reaped)

  if existing_job is not None:
    reused_res = poll_step_extract_job(
        existing_job.job_id, timeout_s=bg_timeout_s, wait_s=eff_sync_s
    )
    if (
        str(reused_res.get("status") or "") != "cancelled"
        and str(reused_res.get("error_code") or "")
        != "step_extract_job_not_found"
    ):
      return reused_res

  tmp_dir = tempfile.mkdtemp(prefix="gemcad_mdb_step_")
  script_path = os.path.join(tmp_dir, "driver.py")
  out_json_path = os.path.join(tmp_dir, "snapshot.json")
  phase_path = os.path.join(tmp_dir, "phase.json")
  stdout_log_path = os.path.join(tmp_dir, "stdout.log")
  stderr_log_path = os.path.join(tmp_dir, "stderr.log")
  script = script_loader.render_python_script(
      "occt_model_db_driver.py",
      config={
          "step_file": resolved,
          "cache_dir": occt_cache.default_brep_cache_dir(),
          "req_detail": req_detail,
          "comp_flt": comp_flt,
          "max_faces": eff_max_faces,
          "soft_budget_s": round(max(5.0, float(bg_timeout_s) * 0.75), 3),
          "out_json": out_json_path,
          "phase_path": phase_path,
      },
      subdir="cad_checks",
      anchor_file=__file__,
      preamble_sources=(occt_cache.OCCT_CACHE_AND_BBOX_HELPERS_SRC,),
  )
  stdout_fh: Any = None
  stderr_fh: Any = None
  try:
    pathlib.Path(script_path).write_text(script, encoding="utf-8")
    stdout_fh = open(stdout_log_path, "wb")
    stderr_fh = open(stderr_log_path, "wb")
    proc = subprocess.Popen(
        [py_exe, script_path],
        stdin=subprocess.DEVNULL,
        stdout=stdout_fh,
        stderr=stderr_fh,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
  except (OSError, subprocess.SubprocessError) as exc:
    for fh in (stdout_fh, stderr_fh):
      if fh is not None:
        with contextlib.suppress(OSError):
          fh.close()
    shutil.rmtree(tmp_dir, ignore_errors=True)
    return {
        "status": "error",
        "ok": False,
        "error_code": "step_extract_failed",
        "error": (
            "STEP extraction subprocess failed for"
            f" {os.path.basename(resolved)!r}: {exc}"
        ),
    }

  job_id = f"mdb_step_{uuid.uuid4().hex[:12]}"
  started_at = _unbiased_working_clock_s()
  job = _StepExtractJob(
      job_id=job_id,
      dedup_key=dedup_key,
      conv_id=conv_id,
      adapter=adapter,
      doc_key=doc_key,
      step_path=resolved,
      step_size_bytes=step_size_bytes,
      detail_level=req_detail,
      component_filter=comp_flt,
      max_faces=eff_max_faces,
      py_exe=py_exe,
      started_at=started_at,
      deadline_ts=started_at + bg_timeout_s,
      sync_wait_s=eff_sync_s,
      proc=proc,
      tmp_dir=tmp_dir,
      script_path=script_path,
      out_json_path=out_json_path,
      phase_path=phase_path,
      stdout_log_path=stdout_log_path,
      stderr_log_path=stderr_log_path,
      stdout_fh=stdout_fh,
      stderr_fh=stderr_fh,
  )
  winner_jid = ""
  with _STEP_EXTRACT_JOBS_LOCK:
    cur_jid = _STEP_EXTRACT_JOBS_BY_DEDUP.get(dedup_key, "")
    if cur_jid and cur_jid in _ACTIVE_STEP_EXTRACT_JOBS:
      winner_jid = cur_jid
    else:
      _ACTIVE_STEP_EXTRACT_JOBS[job_id] = job
      _STEP_EXTRACT_JOBS_BY_DEDUP[dedup_key] = job_id
  if winner_jid:
    _terminate_step_extract_proc(proc)
    _cleanup_step_extract_job(job)
    return poll_step_extract_job(
        winner_jid, timeout_s=bg_timeout_s, wait_s=eff_sync_s
    )

  return poll_step_extract_job(
      job_id, timeout_s=bg_timeout_s, wait_s=eff_sync_s
  )


def extract_step_to_snapshot_async(
    step_path: str,
    *,
    detail_level: str = "auto",
    component_filter: str = "",
    max_faces: int = MAX_AUTO_FACES,
    timeout_s: float | None = None,
    error_out: MutableMapping[str, Any] | None = None,
    sync_wait_s: float | None = None,
    allow_async_handoff: bool = False,
    async_handoff_out: MutableMapping[str, Any] | None = None,
    conv_id: str = "",
    adapter: str = "opensource",
    doc_key: str = "",
) -> dict[str, Any] | None:
  """Extracts exact B-Rep solids, XCAF names, and analytic faces from `.STEP`.

  Uses OpenCASCADE (`OCP` / `build123d`) inside the isolated CAD venv when
  available, and falls back to headless `freecadcmd` (bundled OpenCASCADE) when
  the OCP venv is not installed. When `allow_async_handoff=True` and
  `subprocess.run` is unpatched, long STEP extractions hand off cleanly to a
  resumable background `job_id` after `sync_wait_s` instead of discarding OCCT
  transfer progress.

  Args:
    step_path: Path to the local `.step` or `.stp` file.
    detail_level: `'auto'`, `'summary'`, or `'faces'`.
    component_filter: Optional case-insensitive solid/body name substring.
    max_faces: Maximum face rows to extract before falling back to summary.
    timeout_s: Optional explicit timeout in seconds; when `None`, honors
      `GEMCAD_MODEL_DB_STEP_TIMEOUT_S` or `DEFAULT_STEP_EXTRACT_TIMEOUT_S`.
    error_out: Optional mutable mapping populated with structured `error_code`
      and `error` details when extraction fails and `None` is returned.
    sync_wait_s: Optional sync wait window (seconds) before returning a
      non-error `in_progress` + `job_id` handoff when
      `allow_async_handoff=True`.
    allow_async_handoff: Enables background `job_id` handoff on slow STEP files.
    async_handoff_out: Optional mutable mapping populated with the `in_progress`
      handoff payload when background extraction continues past `sync_wait_s`.
    conv_id: Optional conversation ID recorded on background extraction jobs.
    adapter: Optional adapter name recorded on background extraction jobs.
    doc_key: Optional doc key recorded on background extraction jobs.

  Returns:
    Normalized snapshot dict on success, or `None` if the file is missing, the
    OCCT venv is unavailable, extraction handed off asynchronously, or
    extraction fails/times out.
  """
  resolved = os.path.abspath(os.path.expanduser(str(step_path or "")))
  if not resolved or not os.path.isfile(resolved):
    if error_out is not None:
      error_out["error_code"] = "file_not_found"
      error_out["error"] = f"STEP file not found: {step_path!r}"
    return None
  try:
    step_size_bytes = os.path.getsize(resolved)
  except OSError:
    step_size_bytes = None
  eff_timeout_s = _resolve_step_extract_timeout_s(
      timeout_s, file_size_bytes=step_size_bytes
  )
  req_detail = str(detail_level or "auto").strip().lower()
  if req_detail not in ("auto", "summary", "faces"):
    req_detail = "auto"
  eff_max_faces = (
      MAX_EXPLICIT_FACES
      if (req_detail == "faces" and int(max_faces) <= MAX_AUTO_FACES)
      else int(max_faces)
  )
  comp_flt = str(component_filter or "").strip().lower()

  if not bool(getattr(_STEP_SNAPSHOT_CACHE_TLS, "bypass", False)):
    cached_snap = load_cached_step_snapshot(
        resolved,
        detail_level=req_detail,
        component_filter=comp_flt,
        max_faces=eff_max_faces,
    )
    if cached_snap is not None:
      return cached_snap

  py_exe = _resolve_occt_python()
  if not py_exe:
    freecad_bin = _resolve_freecad_cmd()
    if freecad_bin:
      fc_snap = _extract_step_with_freecad(
          freecad_bin,
          resolved,
          req_detail=req_detail,
          comp_flt=comp_flt,
          eff_max_faces=eff_max_faces,
          eff_timeout_s=eff_timeout_s,
          error_out=error_out,
      )
      if fc_snap is not None:
        save_cached_step_snapshot(resolved, fc_snap, component_filter=comp_flt)
      return fc_snap
    if error_out is not None:
      error_out["error_code"] = "occt_venv_missing"
      error_out["error"] = (
          "OpenCASCADE (OCP/build123d) Python venv not found; cannot index"
          f" STEP file {resolved!r}."
      )
    return None

  if allow_async_handoff and subprocess.run is _orig_subprocess_run:
    job_res = _start_or_poll_step_extract_popen(
        py_exe,
        resolved,
        step_size_bytes=int(step_size_bytes or 0),
        req_detail=req_detail,
        comp_flt=comp_flt,
        eff_max_faces=eff_max_faces,
        eff_timeout_s=eff_timeout_s,
        sync_wait_s=sync_wait_s,
        conv_id=conv_id,
        adapter=adapter,
        doc_key=doc_key,
    )
    job_st = str(job_res.get("status") or "").strip().lower()
    if job_st == "completed" and isinstance(job_res.get("snapshot"), dict):
      return job_res["snapshot"]
    if job_st == "in_progress":
      if async_handoff_out is not None:
        async_handoff_out.update(job_res)
      return None
    if error_out is not None:
      error_out.update(job_res)
    return None

  return _run_sync_occt_step_extract(
      py_exe,
      resolved,
      req_detail=req_detail,
      comp_flt=comp_flt,
      eff_max_faces=eff_max_faces,
      eff_timeout_s=eff_timeout_s,
      error_out=error_out,
  )


def extract_step_to_snapshot(
    step_path: str,
    *,
    detail_level: str = "auto",
    component_filter: str = "",
    max_faces: int = MAX_AUTO_FACES,
    timeout_s: float | None = None,
    error_out: MutableMapping[str, Any] | None = None,
) -> dict[str, Any] | None:
  """Extracts exact B-Rep solids, XCAF names, and analytic faces from `.STEP`."""
  return extract_step_to_snapshot_async(
      step_path,
      detail_level=detail_level,
      component_filter=component_filter,
      max_faces=max_faces,
      timeout_s=timeout_s,
      error_out=error_out,
      allow_async_handoff=False,
  )


_default_extract_step_to_snapshot = extract_step_to_snapshot


def _extract_balanced_sexp(text: str, start_idx: int) -> str:
  """Extracts a single balanced S-expression starting at `start_idx`."""
  depth = 0
  in_quote = False
  escaped = False
  n = len(text)
  for i in range(start_idx, n):
    ch = text[i]
    if in_quote:
      if escaped:
        escaped = False
      elif ch == "\\":
        escaped = True
      elif ch == '"':
        in_quote = False
      continue
    if ch == '"':
      in_quote = True
    elif ch == "(":
      depth += 1
    elif ch == ")":
      depth -= 1
      if depth == 0:
        return text[start_idx : i + 1]
  return text[start_idx:]


def _rotate_kicad_point(
    lx: float, ly: float, fx: float, fy: float, rot_deg: float
) -> tuple[float, float]:
  """Transforms footprint-local `(lx, ly)` to board coordinates (KiCad Y-down)."""
  if not rot_deg:
    return fx + lx, fy + ly
  rad = math.radians(rot_deg)
  c = math.cos(rad)
  s = math.sin(rad)
  return fx + lx * c + ly * s, fy - lx * s + ly * c


def extract_kicad_pcb_to_snapshot(pcb_path: str) -> dict[str, Any] | None:
  """Parses a local `.kicad_pcb` S-expression file into an ECAD snapshot."""
  resolved = os.path.abspath(os.path.expanduser(str(pcb_path or "")))
  if not resolved or not os.path.isfile(resolved):
    return None
  try:
    text = pathlib.Path(resolved).read_text(encoding="utf-8", errors="replace")
    st = os.stat(resolved)
  except OSError:
    return None

  layers: list[dict[str, Any]] = []
  nets_by_id: dict[str, dict[str, Any]] = {}
  pin_counts_by_net: dict[str, int] = {}
  cline_counts_by_net: dict[str, int] = {}
  via_counts_by_net: dict[str, int] = {}
  comps: list[dict[str, Any]] = []

  for m in re.finditer(r'\(\s*(\d+)\s+"([^"]+)"\s+([a-zA-Z_]+)', text):
    layers.append({
        "layer_id": m.group(1),
        "name": m.group(2),
        "layer_type": m.group(3),
        "order_idx": int(m.group(1)),
    })

  for m in re.finditer(r'\(\s*net\s+(\d+)\s+"([^"]*)"\s*\)', text):
    nid = m.group(1)
    nname = m.group(2).strip()
    if nid == "0" and not nname:
      continue
    if nid not in nets_by_id:
      nets_by_id[nid] = {
          "net_id": nid,
          "name": nname or f"NET_{nid}",
      }

  for sm in re.finditer(r"\(\s*(?:segment|arc)\b", text):
    sblk = _extract_balanced_sexp(text, sm.start())
    nm = re.search(r"\(\s*net\s+(\d+)\s*\)", sblk)
    if nm:
      nid = nm.group(1)
      cline_counts_by_net[nid] = cline_counts_by_net.get(nid, 0) + 1

  for vm in re.finditer(r"\(\s*via\b", text):
    vblk = _extract_balanced_sexp(text, vm.start())
    nm = re.search(r"\(\s*net\s+(\d+)\s*\)", vblk)
    if nm:
      nid = nm.group(1)
      via_counts_by_net[nid] = via_counts_by_net.get(nid, 0) + 1

  fp_iter = list(re.finditer(r'\(\s*(?:footprint|module)\s+"([^"]+)"', text))
  for idx, fm in enumerate(fp_iter):
    block = _extract_balanced_sexp(text, fm.start())
    fp_name = fm.group(1)
    layer_m = re.search(r'\(\s*layer\s+"([^"]+)"', block)
    at_m = re.search(
        r'\(\s*at\s+([-+]?\d+(?:\.\d+)?)\s+([-+]?\d+(?:\.\d+)?)'
        r'(?:\s+([-+]?\d+(?:\.\d+)?))?\s*\)',
        block,
    )
    ref_m = re.search(
        r'\(\s*(?:fp_text\s+reference|property\s+"Reference")\s+"([^"]+)"',
        block,
    )
    val_m = re.search(
        r'\(\s*(?:fp_text\s+value|property\s+"Value")\s+"([^"]+)"',
        block,
    )
    fx = _safe_float(at_m.group(1)) if at_m else None
    fy = _safe_float(at_m.group(2)) if at_m else None
    frot = (
        _safe_float(at_m.group(3))
        if at_m and at_m.group(3) is not None
        else 0.0
    )
    frot_val = float(frot or 0.0)

    bx_vals: list[float] = []
    by_vals: list[float] = []
    pad_count = 0
    for pm in re.finditer(r"\(\s*pad\s+", block):
      pad_count += 1
      pblk = _extract_balanced_sexp(block, pm.start())
      pnet_m = re.search(r'\(\s*net\s+(\d+)(?:\s+"[^"]*")?\s*\)', pblk)
      if pnet_m:
        nid = pnet_m.group(1)
        if nid != "0" or nid in nets_by_id:
          pin_counts_by_net[nid] = pin_counts_by_net.get(nid, 0) + 1
      if fx is not None and fy is not None:
        pat_m = re.search(
            r"\(\s*at\s+([-+]?\d+(?:\.\d+)?)\s+([-+]?\d+(?:\.\d+)?)"
            r"(?:\s+([-+]?\d+(?:\.\d+)?))?\s*\)",
            pblk,
        )
        psz_m = re.search(
            r"\(\s*size\s+([-+]?\d+(?:\.\d+)?)\s+([-+]?\d+(?:\.\d+)?)\s*\)",
            pblk,
        )
        if pat_m:
          plx = float(pat_m.group(1))
          ply = float(pat_m.group(2))
          prot = (
              float(pat_m.group(3)) if pat_m.group(3) is not None else frot_val
          )
          gx, gy = _rotate_kicad_point(plx, ply, fx, fy, frot_val)
          if psz_m:
            sx = abs(float(psz_m.group(1)))
            sy = abs(float(psz_m.group(2)))
            prad = math.radians(prot)
            hx = 0.5 * (abs(sx * math.cos(prad)) + abs(sy * math.sin(prad)))
            hy = 0.5 * (abs(sx * math.sin(prad)) + abs(sy * math.cos(prad)))
          else:
            hx, hy = 0.0, 0.0
          bx_vals.extend((gx - hx, gx + hx))
          by_vals.extend((gy - hy, gy + hy))

    if fx is not None and fy is not None:
      for cm in re.finditer(r"\(\s*fp_(?:rect|line)\b", block):
        cblk = _extract_balanced_sexp(block, cm.start())
        if "CrtYd" not in cblk:
          continue
        for pt_tag in ("start", "end"):
          pt_m = re.search(
              rf"\(\s*{pt_tag}\s+([-+]?\d+(?:\.\d+)?)\s+([-+]?\d+(?:\.\d+)?)\s*\)",
              cblk,
          )
          if pt_m:
            gx, gy = _rotate_kicad_point(
                float(pt_m.group(1)), float(pt_m.group(2)), fx, fy, frot_val
            )
            bx_vals.append(gx)
            by_vals.append(gy)

    min_x = round(min(bx_vals), 4) if bx_vals else fx
    max_x = round(max(bx_vals), 4) if bx_vals else fx
    min_y = round(min(by_vals), 4) if by_vals else fy
    max_y = round(max(by_vals), 4) if by_vals else fy
    comps.append({
        "refdes": ref_m.group(1) if ref_m else f"FP_{idx}",
        "footprint": fp_name,
        "part_name": val_m.group(1) if val_m else "",
        "layer": layer_m.group(1) if layer_m else "",
        "x_mm": fx,
        "y_mm": fy,
        "rotation_deg": frot_val,
        "min_x": min_x,
        "min_y": min_y,
        "max_x": max_x,
        "max_y": max_y,
        "pin_count": pad_count,
    })

  nets: list[dict[str, Any]] = []
  for nid, net_rec in nets_by_id.items():
    pins = pin_counts_by_net.get(nid, 0)
    clines = cline_counts_by_net.get(nid, 0)
    nets.append({
        "net_id": nid,
        "name": net_rec["name"],
        "pin_count": pins,
        "cline_count": clines,
        "via_count": via_counts_by_net.get(nid, 0),
        "unrouted_count": (
            max(0, pins - 1) if (pins >= 2 and clines == 0) else 0
        ),
    })

  return {
      "doc_path": resolved,
      "doc_type": "kicad_pcb",
      "domain": "ecad",
      "units": "mm",
      "coord_frame": "board_xy",
      "source_fingerprint": f"{st.st_size}:{int(st.st_mtime_ns)}",
      "detail_level": "summary",
      "native_metadata": {"source": "kicad_sexpr_parser"},
      "ecad_layers": layers,
      "ecad_components": comps,
      "ecad_nets": nets,
      "ecad_drcs": [],
  }
