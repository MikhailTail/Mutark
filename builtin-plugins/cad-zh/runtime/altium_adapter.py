"""Altium Designer + LTspice ECAD & analog SPICE adapter for GemCAD.

Provides a 6-tool `EngineeringAdapter` (`altium`) gated behind the
`altium_designer` feature flag:
  1. `altium_session_info`: inspects local/Windows installations for Altium
     Designer (`X2.EXE`), LTspice (`LTspice.exe` / `XVIIx64.exe` / Wine /
     native Linux), active Altium desktop sessions, and live dispatcher /
     BYO `eda-agent` IPC status.
  2. `altium_entitlement_audit`: audits Altium license availability, project
     read-only / lock / VCS / managed-PLM (Altium 365, ENOVIA, `.DbLib`)
     guards, and LTspice binary availability.
  3. `altium_inspect_project_and_bom`: parses Altium `.PrjPcb` INI-format
     project files, read-only `.DbLib`/`.SVNDbLib` database library schemas
     (with credential redaction), managed PLM/A365 signals, existing
     BOM/netlist/STEP exports, and optional headless Altium-to-KiCad
     conversion for Linux Viewport / `model_db` inspection.
  4. `altium_run_script_and_export`: runs Altium DelphiScript / `.OutJob` via
     the Windows bridge on a safe working copy to export ISO-10303 `.STEP`,
     Gerbers, IPC-2581, BOM CSV, and PDF schematics.
  5. `altium_live_command`: communicates with a lean, reviewed persistent
     DelphiScript dispatcher (`gemcad_altium_dispatcher.pas`) inside a live
     Altium session over atomic file IPC (with managed-project mutation guards
     and automatic pre-edit backup snapshots).
  6. `ltspice_run_simulation`: runs real headless LTspice (`-b` batch mode on
     Windows or Wine/Linux) on `.cir`/`.sp`/`.net`/`.asc` inputs with `.log`
     `.meas` parsing and `.raw` waveform summary (`STRICT_REAL_SOLVE =
     True`, zero synthetic numbers).
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping, Sequence
import csv
import datetime
import hashlib
import io
import json
import math
import os
import pathlib
import re
import shutil
import stat
import struct
import subprocess
import tempfile
import time
from typing import Any
import zipfile

import adapter_protocol
import gemcad_uplink
import license_preflight
import registry
import script_loader
import windows_bootstrap
from cad_checks import script_preflight

ADAPTER_NAME = "altium"
ADAPTER_DISPLAY_NAME = "Altium Designer + LTspice (ECAD & Analog SPICE)"
STRICT_REAL_SOLVE = True
DEFAULT_IDLE_RELEASE_S = 1800.0
DEFAULT_WINDOWS_PROBE_CACHE_TTL_S = 20.0
MAX_STAGED_PROJECT_ARCHIVE_BYTES = 32 * 1024 * 1024
MAX_PULLED_ARTIFACT_ARCHIVE_BYTES = 16 * 1024 * 1024

_ALTIUM_PROJECT_EXTS = frozenset({".prjpcb", ".libpkg"})
_COMPLETION_SENTINEL_FILENAME = "gemcad_done.json"
_STARTED_SENTINEL_FILENAME = "gemcad_started.json"
_DEFAULT_HANDOFF_START_TIMEOUT_S = 25.0
_DEFAULT_ALTIUM_SYNC_WAIT_S = 30.0


def _resolve_altium_sync_wait_s(timeout_s: float) -> float | None:
  """Resolves bounded sync wait before Altium export hands off to `job_id`."""
  raw = os.environ.get("GEMCAD_ALTIUM_SYNC_WAIT_S", "").strip()
  if raw:
    try:
      sync_s = float(raw)
    except ValueError:
      sync_s = _DEFAULT_ALTIUM_SYNC_WAIT_S
  else:
    sync_s = _DEFAULT_ALTIUM_SYNC_WAIT_S
  if sync_s <= 0.0 or float(timeout_s) <= sync_s:
    return None
  return sync_s


_DELPHISCRIPT_CLIENT_EXIT_PLACEHOLDER = "{ __GEMCAD_CLIENT_EXIT_PLACEHOLDER__ }"

ALTIUM_TOOL_NAMES: tuple[str, ...] = (
    "altium_session_info",
    "altium_entitlement_audit",
    "altium_inspect_project_and_bom",
    "altium_run_script_and_export",
    "altium_live_command",
    "ltspice_run_simulation",
)

DEFAULT_WINDOWS_LIVE_IPC_DIR = r"C:\cad_pool\gemcad_altium_ipc"
DEFAULT_WINDOWS_LIVE_BACKUP_DIR = r"C:\cad_pool\gemcad_altium_backups"
DEFAULT_WINDOWS_SANDBOX_ROOT = r"C:\cad_pool\gemcad_sandboxes"
_LOCALAPPDATA_ALTIUM_IPC_SUBDIR = "altium_ipc"
_LOCALAPPDATA_ALTIUM_BACKUP_SUBDIR = "altium_backups"
_LOCALAPPDATA_SANDBOX_SUBDIR = "sandboxes"


def _is_windows_os() -> bool:
  """Returns True when running natively on Windows (`os.name == 'nt'`)."""
  return os.name == "nt"


def _join_windows_path(base: str, *parts: str) -> str:
  """Joins `parts` onto a Windows or POSIX directory path consistently."""
  if "\\" in base or (len(base) >= 2 and base[1] == ":"):
    trimmed = base.replace("/", "\\").rstrip("\\")
    clean_parts = [
        p.replace("/", "\\").strip("\\")
        for p in parts
        if p and p.replace("/", "\\").strip("\\")
    ]
    return "\\".join([trimmed, *clean_parts])
  return os.path.join(base, *parts)


def _is_drive_or_fs_root(path: str) -> bool:
  r"""Returns True if `path` names a drive or filesystem root (`C:\`, `/`)."""
  stripped = path.rstrip("\\/")
  if not stripped:
    return True
  if len(stripped) == 2 and stripped[1] == ":":
    return True
  return os.path.dirname(path) == path


def _is_existing_dir_writable(path: str) -> bool:
  """Returns True if `path` already exists as a writable directory."""
  if not path or not os.path.isdir(path):
    return False
  try:
    with tempfile.NamedTemporaryFile(
        dir=path, prefix=".gemcad_write_probe_", delete=True
    ):
      return True
  except OSError:
    return False


def _is_directory_writable(path: str) -> bool:
  r"""Returns True if `path` or its existing non-root parent dir is writable.

  Never walks past the immediate parent or probe-writes into a drive/filesystem
  root (such as `C:\`), so machines without an existing `C:\cad_pool` fall back
  to `%LOCALAPPDATA%\GemCAD\...` rather than creating a top-level pool folder.

  Args:
    path: Target directory path to check for local writability.

  Returns:
    True when `path` or its existing non-root parent allows file creation.
  """
  if not path or _is_drive_or_fs_root(path):
    return False
  cleaned = path.rstrip("\\/")
  if os.path.exists(cleaned):
    return _is_existing_dir_writable(cleaned)
  parent = os.path.dirname(cleaned)
  if not parent or parent == cleaned or _is_drive_or_fs_root(parent):
    return False
  return _is_existing_dir_writable(parent)


def _localappdata_gemcad_subdir(
    subdir: str, *, env: Mapping[str, str] | None = None
) -> str:
  r"""Returns `%LOCALAPPDATA%\GemCAD\<subdir>` with safe user/temp fallbacks."""
  env_map = os.environ if env is None else env
  local_app = env_map.get("LOCALAPPDATA", "").strip()
  if local_app:
    return _join_windows_path(local_app, "GemCAD", subdir)
  user_profile = env_map.get("USERPROFILE", "").strip()
  if user_profile:
    return _join_windows_path(
        user_profile, "AppData", "Local", "GemCAD", subdir
    )
  return os.path.join(tempfile.gettempdir(), "GemCAD", subdir)


def _resolve_windows_live_dir(
    *,
    explicit_dir: str = "",
    env_var: str,
    default_dir: str,
    fallback_subdir: str,
    is_local_windows: bool | None = None,
    env: Mapping[str, str] | None = None,
    writability_checker: Callable[[str], bool] | None = None,
) -> str:
  r"""Resolves a Windows Altium live directory with non-admin fallback.

  Preserves backward compatibility when an explicit path/env var is configured
  or when `C:\cad_pool` is already present and writable on local Windows.
  Falls back to `%LOCALAPPDATA%\GemCAD\<fallback_subdir>` only when running
  locally on Windows and `default_dir` is not writable.

  Args:
    explicit_dir: Optional caller-supplied override path.
    env_var: Environment variable name checked for an explicit override.
    default_dir: Default Windows directory under `C:\cad_pool`.
    fallback_subdir: Leaf folder under `%LOCALAPPDATA%\GemCAD\`.
    is_local_windows: Optional override for local Windows detection, or `None`
      to check `os.name == "nt"`.
    env: Optional environment mapping override, or `None` to use `os.environ`.
    writability_checker: Optional callable testing directory writability, or
      `None` to use `_is_directory_writable`.

  Returns:
    Resolved directory path string.
  """
  if explicit_dir.strip():
    return explicit_dir.strip()
  env_map = os.environ if env is None else env
  env_val = env_map.get(env_var, "").strip()
  if env_val:
    return env_val
  local_win = _is_windows_os() if is_local_windows is None else is_local_windows
  if not local_win:
    return default_dir
  checker = (
      _is_directory_writable
      if writability_checker is None
      else writability_checker
  )
  if checker(default_dir):
    return default_dir
  return _localappdata_gemcad_subdir(fallback_subdir, env=env_map)


def _resolve_windows_live_ipc_dir(
    explicit_ipc_dir: str = "",
    *,
    is_local_windows: bool | None = None,
    default_dir: str = DEFAULT_WINDOWS_LIVE_IPC_DIR,
    env: Mapping[str, str] | None = None,
    writability_checker: Callable[[str], bool] | None = None,
) -> str:
  """Resolves the Windows Altium live dispatcher IPC directory."""
  return _resolve_windows_live_dir(
      explicit_dir=explicit_ipc_dir,
      env_var="GEMCAD_ALTIUM_IPC_DIR",
      default_dir=default_dir,
      fallback_subdir=_LOCALAPPDATA_ALTIUM_IPC_SUBDIR,
      is_local_windows=is_local_windows,
      env=env,
      writability_checker=writability_checker,
  )


def _resolve_windows_live_backup_dir(
    explicit_backup_dir: str = "",
    *,
    is_local_windows: bool | None = None,
    default_dir: str = DEFAULT_WINDOWS_LIVE_BACKUP_DIR,
    env: Mapping[str, str] | None = None,
    writability_checker: Callable[[str], bool] | None = None,
) -> str:
  """Resolves the Windows Altium pre-edit backup directory."""
  return _resolve_windows_live_dir(
      explicit_dir=explicit_backup_dir,
      env_var="GEMCAD_ALTIUM_BACKUP_DIR",
      default_dir=default_dir,
      fallback_subdir=_LOCALAPPDATA_ALTIUM_BACKUP_SUBDIR,
      is_local_windows=is_local_windows,
      env=env,
      writability_checker=writability_checker,
  )


def _resolve_windows_sandbox_root(
    explicit_sandbox_root: str = "",
    *,
    is_local_windows: bool | None = None,
    default_dir: str = DEFAULT_WINDOWS_SANDBOX_ROOT,
    env: Mapping[str, str] | None = None,
    writability_checker: Callable[[str], bool] | None = None,
) -> str:
  """Resolves the Windows Altium working-copy sandbox root directory."""
  return _resolve_windows_live_dir(
      explicit_dir=explicit_sandbox_root,
      env_var="GEMCAD_ALTIUM_SANDBOX_DIR",
      default_dir=default_dir,
      fallback_subdir=_LOCALAPPDATA_SANDBOX_SUBDIR,
      is_local_windows=is_local_windows,
      env=env,
      writability_checker=writability_checker,
  )


ALTIUM_DISPATCHER_VERSION = "1.0.2"
ALTIUM_CONVERTER_BLAZE_TARGET = (
    ""
    "data/altium_to_kicad:convert_altium_project"
)

ALTIUM_LIVE_READ_ACTIONS: frozenset[str] = frozenset({
    "install_dispatcher",
    "status",
    "ping",
    "get_session_state",
    "list_documents",
    "list_components",
    "list_nets",
    "list_rules",
    "get_board_info",
    "cross_probe_select",
    "capture_screenshot",
    "stop_dispatcher",
})

ALTIUM_LIVE_EXPORT_ACTIONS: frozenset[str] = frozenset({
    "run_drc",
    "export_step",
    "export_bom",
    "export_gerber",
    "export_ipc2581",
})

ALTIUM_LIVE_MUTATING_ACTIONS: frozenset[str] = frozenset({
    "move_component",
    "rotate_component",
    "set_component_parameter",
    "save_document",
})

ALTIUM_LIVE_ALL_ACTIONS: frozenset[str] = (
    ALTIUM_LIVE_READ_ACTIONS
    | ALTIUM_LIVE_EXPORT_ACTIONS
    | ALTIUM_LIVE_MUTATING_ACTIONS
)

_CONN_SECRET_RE = re.compile(
    r"(?i)(password|pwd|secret|token|user\s*id|uid)\s*=\s*([^;\"'\r\n]*)"
)

SUPPORTED_EXPORT_FORMATS: tuple[str, ...] = (
    "step",
    "gerber",
    "ipc2581",
    "bom_csv",
    "pdf_schematic",
)

_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_SECTION_RE = re.compile(r"^\[([^\]]+)\]\s*$")
_MEAS_LINE_RE = re.compile(
    r"^\s*([a-zA-Z_][a-zA-Z0-9_.\-]*)\s*:\s*(.+?)\s*=\s*(.+?)\s*$"
)
_MEAS_FAIL_RE = re.compile(
    r'^\s*Measurement\s+"([^"]+)"\s+FAIL', re.IGNORECASE
)
_ELAPSED_RE = re.compile(
    r"Total\s+elapsed\s+time\s*:\s*([0-9]+(?:\.[0-9]+)?)\s*seconds",
    re.IGNORECASE,
)
_COMPLEX_DB_RE = re.compile(
    r"\(\s*([+-]?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)\s*dB\s*,\s*"
    r"([+-]?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)",
    re.IGNORECASE,
)
_FLOAT_PREFIX_RE = re.compile(
    r"^([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)"
)


def _resolve_sessions_root(scratch_root_override: str = "") -> str:
  """Returns a writable scratch root outside CitC for Altium/LTspice runs."""
  if scratch_root_override.strip():
    resolved = os.path.abspath(os.path.expanduser(scratch_root_override))
    os.makedirs(resolved, exist_ok=True)
    return resolved

  explicit_env = os.environ.get("GEMCAD_ALTIUM_SESSIONS_DIR", "").strip()
  if explicit_env:
    resolved = os.path.abspath(os.path.expanduser(explicit_env))
    os.makedirs(resolved, exist_ok=True)
    return resolved

  test_tmpdir = os.environ.get("TEST_TMPDIR", "").strip()
  if test_tmpdir:
    root = os.path.abspath(os.path.join(test_tmpdir, "gemcad_altium_sessions"))
    os.makedirs(root, exist_ok=True)
    return root

  base = (
      "/tmp"
      if (os.name != "nt" and os.path.isdir("/tmp"))
      else tempfile.gettempdir()
  )
  root = os.path.abspath(os.path.join(base, "gemcad_altium_sessions"))
  os.makedirs(root, exist_ok=True)
  return root


def _parse_export_formats(
    export_formats: Sequence[str] | str | None,
) -> tuple[list[str], list[str]]:
  """Normalizes requested export format names into `(valid, invalid)` lists."""
  if export_formats is None:
    raw_items = ["step", "bom_csv"]
  elif isinstance(export_formats, str):
    raw_items = [p.strip() for p in export_formats.split(",") if p.strip()]
  else:
    raw_items = [str(p).strip() for p in export_formats if str(p).strip()]

  alias_map = {
      "step": "step",
      "stp": "step",
      "3d": "step",
      "gerber": "gerber",
      "gerbers": "gerber",
      "gbr": "gerber",
      "ipc2581": "ipc2581",
      "ipc-2581": "ipc2581",
      "ipc_2581": "ipc2581",
      "bom": "bom_csv",
      "bom_csv": "bom_csv",
      "csv": "bom_csv",
      "pdf": "pdf_schematic",
      "pdf_schematic": "pdf_schematic",
      "schematic_pdf": "pdf_schematic",
  }
  valid: list[str] = []
  invalid: list[str] = []
  for item in raw_items:
    norm = alias_map.get(item.lower())
    if norm is None:
      invalid.append(item)
    elif norm not in valid:
      valid.append(norm)
  return valid, invalid


def _parse_ini_sections(
    path: pathlib.Path,
) -> list[tuple[str, dict[str, str]]]:
  """Parses an Altium INI file into ordered `(section, key_values)` pairs."""
  raw_text = path.read_text(encoding="utf-8-sig", errors="replace")
  sections: list[tuple[str, dict[str, str]]] = []
  current_sec = ""
  current_kv: dict[str, str] = {}
  for raw_line in raw_text.splitlines():
    line = raw_line.strip()
    if not line or line.startswith((";", "#")):
      continue
    sec_m = _SECTION_RE.match(line)
    if sec_m:
      if current_sec:
        sections.append((current_sec, current_kv))
      current_sec = sec_m.group(1).strip()
      current_kv = {}
      continue
    if "=" in line and current_sec:
      key, val = line.split("=", 1)
      current_kv[key.strip()] = val.strip()
  if current_sec:
    sections.append((current_sec, current_kv))
  return sections


def parse_prjpcb_file(prjpcb_path: str) -> dict[str, Any]:
  """Parses an Altium `.PrjPcb` INI-format project file locally.

  Resiliently handles UTF-8 BOMs, CRLF endings, `%` characters, and duplicate
  keys that break Python's strict `configparser`.

  Args:
    prjpcb_path: Local path to an Altium `.PrjPcb` project file.

  Returns:
    Structured dictionary with `design`, `documents`, `documents_by_kind`,
    `variants`, `parameters`, `output_groups`, and `summary`.
  """
  path = pathlib.Path(prjpcb_path).expanduser().resolve()
  if not path.is_file():
    return {
        "status": "error",
        "error": f"Altium project file not found: {path}",
        "project_path": str(path),
    }

  sections = _parse_ini_sections(path)

  proj_dir = path.parent
  design_meta: dict[str, str] = {}
  documents: list[dict[str, Any]] = []
  variants: list[dict[str, Any]] = []
  parameters: dict[str, str] = {}
  output_groups: list[dict[str, Any]] = []
  by_kind: dict[str, list[dict[str, Any]]] = {
      "schematics": [],
      "pcbs": [],
      "outjobs": [],
      "libraries": [],
      "scripts": [],
      "other_documents": [],
  }

  for sec_name, kv in sections:
    low_sec = sec_name.lower()
    if low_sec == "design":
      design_meta.update(kv)
    elif low_sec.startswith("document"):
      raw_doc = kv.get("DocumentPath", "").strip()
      if not raw_doc:
        continue
      norm_rel = raw_doc.replace("\\", "/")
      resolved_doc = (proj_dir / norm_rel).resolve()
      ext = pathlib.Path(norm_rel).suffix.lower()
      if ext == ".schdoc":
        kind = "schematics"
      elif ext == ".pcbdoc":
        kind = "pcbs"
      elif ext == ".outjob":
        kind = "outjobs"
      elif ext in (".schlib", ".pcblib", ".intlib", ".dblib", ".svndblib"):
        kind = "libraries"
      elif ext in (".prjscr", ".pas", ".vbs", ".js", ".bas"):
        kind = "scripts"
      else:
        kind = "other_documents"

      exists_on_disk = resolved_doc.is_file()
      size_bytes = resolved_doc.stat().st_size if exists_on_disk else 0
      doc_entry = {
          "section": sec_name,
          "document_path": raw_doc,
          "resolved_path": str(resolved_doc),
          "filename": pathlib.Path(norm_rel).name,
          "extension": ext,
          "kind": kind,
          "exists_on_disk": exists_on_disk,
          "size_bytes": size_bytes,
          "annotation_enabled": kv.get("AnnotationEnabled", ""),
      }
      documents.append(doc_entry)
      by_kind[kind].append(doc_entry)
    elif low_sec.startswith("projectvariant"):
      variants.append({
          "section": sec_name,
          "description": kv.get("Description", ""),
          "unique_id": kv.get("UniqueID", ""),
          "allow_fabrication": kv.get("AllowFabrication", ""),
          "param_variation_count": kv.get("ParamVariationCount", ""),
      })
    elif low_sec.startswith("parameter"):
      p_name = kv.get("Name", "").strip()
      if p_name:
        parameters[p_name] = kv.get("Value", "")
    elif low_sec.startswith("outputgroup"):
      output_groups.append({
          "section": sec_name,
          "name": kv.get("Name", ""),
          "description": kv.get("Description", ""),
          "target_type": kv.get("TargetType", ""),
      })

  missing_docs = [d["document_path"] for d in documents if not d["exists_on_disk"]]
  return {
      "status": "ok",
      "project_path": str(path),
      "project_dir": str(proj_dir),
      "project_name": path.stem,
      "design": design_meta,
      "documents": documents,
      "documents_by_kind": by_kind,
      "variants": variants,
      "parameters": parameters,
      "output_groups": output_groups,
      "summary": {
          "total_documents": len(documents),
          "schematic_count": len(by_kind["schematics"]),
          "pcb_count": len(by_kind["pcbs"]),
          "outjob_count": len(by_kind["outjobs"]),
          "library_count": len(by_kind["libraries"]),
          "script_count": len(by_kind["scripts"]),
          "variant_count": len(variants),
          "parameter_count": len(parameters),
          "missing_documents_count": len(missing_docs),
          "missing_documents": missing_docs,
      },
  }


def parse_bom_csv(bom_path: str, *, max_rows: int = 200) -> dict[str, Any]:
  """Parses an Altium BOM CSV/TSV file into a structured summary."""
  path = pathlib.Path(bom_path).expanduser().resolve()
  if not path.is_file():
    return {
        "status": "error",
        "error": f"BOM file not found: {path}",
        "path": str(path),
    }

  text = path.read_text(encoding="utf-8-sig", errors="replace")
  lines = [ln for ln in text.splitlines() if ln.strip()]
  if not lines:
    return {
        "status": "ok",
        "path": str(path),
        "columns": [],
        "row_count": 0,
        "total_component_instances": 0,
        "rows": [],
    }

  sample = "\n".join(lines[:10])
  delimiter = ","
  try:
    dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    delimiter = dialect.delimiter
  except csv.Error:
    if "\t" in lines[0]:
      delimiter = "\t"
    elif ";" in lines[0] and "," not in lines[0]:
      delimiter = ";"

  reader = csv.DictReader(lines, delimiter=delimiter)
  columns = [c.strip() for c in (reader.fieldnames or []) if c is not None]
  rows: list[dict[str, str]] = []
  total_rows = 0
  total_qty = 0
  unique_comments: set[str] = set()
  unique_mpns: set[str] = set()

  def _find_col(row_dict: Mapping[str, str], keys: Sequence[str]) -> str:
    low_map = {k.lower(): v for k, v in row_dict.items()}
    for k in keys:
      if k in low_map and low_map[k]:
        return low_map[k]
    return ""

  for raw_row in reader:
    cleaned = {
        str(k).strip(): str(v or "").strip()
        for k, v in raw_row.items()
        if k is not None
    }
    if not any(cleaned.values()):
      continue
    total_rows += 1
    qty_str = _find_col(cleaned, ("quantity", "qty", "count"))
    if qty_str.isdigit():
      total_qty += int(qty_str)
    else:
      des_str = _find_col(cleaned, ("designator", "designators", "refdes"))
      if des_str:
        total_qty += len([p for p in des_str.split(",") if p.strip()])
      else:
        total_qty += 1
    comment = _find_col(cleaned, ("comment", "value", "description"))
    if comment:
      unique_comments.add(comment)
    mpn = _find_col(
        cleaned,
        (
            "mpn",
            "manufacturer part number",
            "mfg part number",
            "part number",
            "manufacturer_part_number",
        ),
    )
    if mpn:
      unique_mpns.add(mpn)
    if len(rows) < max(1, int(max_rows)):
      rows.append(cleaned)

  return {
      "status": "ok",
      "path": str(path),
      "filename": path.name,
      "size_bytes": path.stat().st_size,
      "columns": columns,
      "row_count": total_rows,
      "truncated": total_rows > len(rows),
      "total_component_instances": total_qty,
      "unique_comment_count": len(unique_comments),
      "unique_mpn_count": len(unique_mpns),
      "rows": rows,
  }


def inspect_project_read_only_guards(project_path: str) -> dict[str, Any]:
  """Inspects read-only bits, Altium lock files, and VCS/A365 workspace markers."""
  cleaned = (project_path or "").strip()
  if not cleaned:
    return {
        "probed_path": "",
        "exists": False,
        "recommended_mode": "working_copy",
    }

  path = pathlib.Path(cleaned).expanduser()
  exists = path.exists()
  is_file = path.is_file()
  is_dir = path.is_dir()
  read_only = False
  lock_files: list[str] = []
  has_history_dir = False
  vcs_markers: list[str] = []

  if exists:
    try:
      st_mode = path.stat().st_mode
      read_only = not bool(st_mode & stat.S_IWUSR)
    except OSError:
      read_only = True

    scan_dir = path if is_dir else path.parent
    if scan_dir.is_dir():
      try:
        for entry in sorted(scan_dir.iterdir()):
          name = entry.name
          low = name.lower()
          if (
              low.endswith(".lck")
              or low.endswith(".lock")
              or (
                  name.startswith("~")
                  and low.endswith((".schdoc", ".pcbdoc", ".prjpcb", ".libpkg"))
              )
          ):
            lock_files.append(str(entry))
          elif low == "history" and entry.is_dir():
            has_history_dir = True
          elif low in (".git", ".svn", ".a365"):
            vcs_markers.append(name)
      except OSError:
        pass

  reasons: list[str] = []
  if read_only:
    reasons.append("target_path_is_read_only")
  if lock_files:
    reasons.append("altium_lock_or_temp_files_present")
  if vcs_markers:
    reasons.append(f"vcs_workspace_detected:{','.join(vcs_markers)}")

  return {
      "probed_path": str(path),
      "exists": exists,
      "is_file": is_file,
      "is_dir": is_dir,
      "read_only": read_only,
      "lock_files": lock_files[:50],
      "has_history_dir": has_history_dir,
      "vcs_markers": vcs_markers,
      "guard_reasons": reasons,
      "recommended_mode": "working_copy",
  }


def redact_connection_string(raw: str) -> str:
  """Redacts credentials (`Password`, `Pwd`, `User ID`, `Token`) from DB strings."""
  if not raw:
    return ""
  return _CONN_SECRET_RE.sub(r"\1=[REDACTED]", raw)


def parse_dblib_file(dblib_path: str) -> dict[str, Any]:
  """Parses an Altium `.DbLib` / `.SVNDbLib` database library file read-only.

  Scrubs any embedded DB credentials from `ConnectionString` before returning
  database type, table schemas, symbol/footprint root paths, and field
  mappings (e.g. `MPN`, `Manufacturer`, `Library Ref`, `Footprint Ref`).

  Args:
    dblib_path: Local path to a `.DbLib` or `.SVNDbLib` file.

  Returns:
    Structured read-only database library metadata dictionary.
  """
  path = pathlib.Path(dblib_path).expanduser().resolve()
  if not path.is_file():
    return {
        "status": "error",
        "error": f"Database library file not found: {path}",
        "path": str(path),
    }

  sections = _parse_ini_sections(path)

  db_type = ""
  conn_redacted = ""
  is_svn_dblib = path.suffix.lower() == ".svndblib"
  tables: list[dict[str, Any]] = []
  field_mappings: list[dict[str, str]] = []

  for sec_name, kv in sections:
    low_sec = sec_name.lower()
    if low_sec in ("outputdatabaselinkfile", "databaselinkfile", "settings"):
      if kv.get("LibraryDatabaseType"):
        db_type = kv["LibraryDatabaseType"]
      if kv.get("ConnectionString"):
        conn_redacted = redact_connection_string(kv["ConnectionString"])
    elif low_sec.startswith("table"):
      t_name = kv.get("TableName", "").strip()
      if t_name:
        tables.append({
            "section": sec_name,
            "table_name": t_name,
            "enabled": kv.get("Enabled", "True").lower() != "false",
            "key_field": kv.get("KeyField", ""),
            "symbols_path": (
                kv.get("SymbolsPath", "") or kv.get("LibraryPath", "")
            ),
            "footprints_path": kv.get("FootprintsPath", ""),
        })
    elif low_sec.startswith("fieldmap"):
      db_field = kv.get("DatabaseFieldName", "").strip()
      design_param = kv.get("DesignParameterName", "").strip()
      if db_field or design_param:
        field_mappings.append({
            "database_field": db_field,
            "design_parameter": design_param,
            "table_name": kv.get("TableName", ""),
        })

  if not db_type and conn_redacted:
    low_conn = conn_redacted.lower()
    if "mysql" in low_conn:
      db_type = "MySQL"
    elif "sql server" in low_conn or "mssql" in low_conn:
      db_type = "SQL Server"
    elif "sqlite" in low_conn:
      db_type = "SQLite"
    elif "postgres" in low_conn:
      db_type = "PostgreSQL"

  return {
      "status": "ok",
      "path": str(path),
      "filename": path.name,
      "kind": "svndblib" if is_svn_dblib else "dblib",
      "database_type": db_type,
      "connection_string_redacted": conn_redacted,
      "table_count": len(tables),
      "tables": tables[:60],
      "field_mapping_count": len(field_mappings),
      "field_mappings": field_mappings[:80],
  }


def inspect_managed_environment(
    project_path: str,
    prjpcb_parsed: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Detects enterprise PLM, Altium 365, Vault, SVN, and `.DbLib` signals.

  Provides read-only awareness of managed component libraries and server-backed
  projects (e.g. Waymo ENOVIA/MySQL DB Lib/SVN, PIE Robotics & Wing Altium 365)
  so agents reuse real library metadata and never mutate checked-in server
  documents in place.

  Args:
    project_path: Path to an Altium `.PrjPcb` file or project directory.
    prjpcb_parsed: Optional pre-parsed output of `parse_prjpcb_file`.

  Returns:
    Structured managed-environment summary including `is_managed`, `systems`,
    `dblib_summaries`, `mutation_policy`, and `warnings`.
  """
  guards = inspect_project_read_only_guards(project_path)
  systems: list[str] = []
  warnings: list[str] = []
  dblib_paths: list[pathlib.Path] = []
  a365_signals: list[str] = []
  plm_signals: list[str] = []

  cleaned = (project_path or "").strip()
  scan_dir: pathlib.Path | None = None
  if cleaned:
    p = pathlib.Path(cleaned).expanduser()
    if p.is_dir():
      scan_dir = p
    elif p.parent.is_dir():
      scan_dir = p.parent

  vcs_markers = set(str(m).lower() for m in guards.get("vcs_markers") or ())
  if ".a365" in vcs_markers:
    a365_signals.append("marker:.a365")
  if ".svn" in vcs_markers:
    systems.append("svn")
  if ".git" in vcs_markers:
    systems.append("git")

  parsed_map = prjpcb_parsed if isinstance(prjpcb_parsed, Mapping) else {}
  design_meta = parsed_map.get("design") or {}
  params_meta = parsed_map.get("parameters") or {}

  for bucket_name, bucket in (
      ("design", design_meta),
      ("parameters", params_meta),
  ):
    if not isinstance(bucket, Mapping):
      continue
    for k, v in bucket.items():
      k_low = str(k).lower()
      v_str = str(v)
      v_low = v_str.lower()
      if (
          k_low in (
              "vaultguid",
              "itemguid",
              "revisionguid",
              "servername",
              "workspaceurl",
              "managedprojectguid",
          )
          and v_str.strip()
      ) or "365.altium.com" in v_low:
        a365_signals.append(f"{bucket_name}:{k}")
      if any(
          tok in k_low or tok in v_low
          for tok in ("enovia", "3dexperience", "plm_id", "plm_rev", "arena")
      ):
        plm_signals.append(f"{bucket_name}:{k}")

  # Collect referenced .DbLib / .SVNDbLib files from .PrjPcb and project dir.
  seen_dblib: set[str] = set()
  docs_by_kind = parsed_map.get("documents_by_kind") or {}
  for lib_doc in docs_by_kind.get("libraries") or ():
    if not isinstance(lib_doc, Mapping):
      continue
    ext = str(lib_doc.get("extension") or "").lower()
    rpath = str(lib_doc.get("resolved_path") or "")
    if ext in (".dblib", ".svndblib") and rpath and rpath not in seen_dblib:
      seen_dblib.add(rpath)
      cand = pathlib.Path(rpath)
      if cand.is_file():
        dblib_paths.append(cand)

  if scan_dir is not None and scan_dir.is_dir():
    try:
      for entry in sorted(scan_dir.iterdir()):
        low_name = entry.name.lower()
        if entry.is_file() and entry.suffix.lower() in (".dblib", ".svndblib"):
          rp = str(entry.resolve())
          if rp not in seen_dblib:
            seen_dblib.add(rp)
            dblib_paths.append(entry)
        elif low_name in (".enovia", ".3dx", "enovia.xml"):
          plm_signals.append(f"marker:{entry.name}")
    except OSError:
      pass

  dblib_summaries: list[dict[str, Any]] = []
  for db_p in dblib_paths[:10]:
    parsed_db = parse_dblib_file(str(db_p))
    if parsed_db.get("status") == "ok":
      dblib_summaries.append(parsed_db)
      db_kind = parsed_db.get("kind", "dblib")
      db_type = str(parsed_db.get("database_type") or "").lower()
      tag = f"{db_type}_{db_kind}" if db_type else db_kind
      if tag not in systems:
        systems.append(tag)

  if a365_signals and "altium_365_or_vault" not in systems:
    systems.insert(0, "altium_365_or_vault")
  if plm_signals and "enterprise_plm" not in systems:
    systems.insert(0, "enterprise_plm")
  if guards.get("read_only") and "read_only_filesystem" not in systems:
    systems.append("read_only_filesystem")

  is_managed = bool(
      a365_signals
      or plm_signals
      or ".svn" in vcs_markers
      or guards.get("read_only")
  )
  if is_managed:
    warnings.append(
        "Managed/server-backed Altium project detected"
        f" ({', '.join(systems)}). Use working-copy exports or check out in"
        " PLM/Altium 365 before applying live mutations."
    )
  if dblib_summaries:
    warnings.append(
        f"Found {len(dblib_summaries)} database library definition(s)"
        " (.DbLib/.SVNDbLib). Reuse table/MPN/footprint mappings read-only"
        " rather than inventing unmanaged footprints."
    )

  return {
      "is_managed": is_managed,
      "systems": systems,
      "altium_365_signals": a365_signals,
      "plm_signals": plm_signals,
      "dblib_count": len(dblib_summaries),
      "dblib_summaries": dblib_summaries,
      "read_only": bool(guards.get("read_only", False)),
      "lock_file_count": len(guards.get("lock_files") or ()),
      "mutation_policy": (
          "checkout_required_or_working_copy"
          if is_managed
          else "backup_recommended"
      ),
      "warnings": warnings,
  }


def discover_altium_to_kicad_converter() -> dict[str, Any]:
  """Discovers available headless Altium-to-KiCad conversion paths on this host."""
  env_bin = os.environ.get("GEMCAD_ALTIUM_TO_KICAD_BIN", "").strip()
  prebuilt_bin = ""
  if env_bin:
    p = pathlib.Path(env_bin).expanduser()
    if p.is_file() and os.access(p, os.X_OK):
      prebuilt_bin = str(p)

  if not prebuilt_bin:
    on_path = shutil.which("convert_altium_project")
    if on_path:
      prebuilt_bin = on_path

  google3_root = ""
  try:
    cwd = pathlib.Path(os.getcwd())
    for anc in (cwd, *cwd.parents):
      if anc.name == "google3":
        google3_root = str(anc)
        break
  except OSError:
    pass


  kicad_cli = shutil.which("kicad-cli") or ""
  blaze_cli = "/nonexistent/releases/arca9-local-blaze-cli/blaze-for-agents"
  has_blaze = bool(
      google3_root
      and os.path.isfile(blaze_cli)
      and os.access(blaze_cli, os.X_OK)
  )

  return {
      "prebuilt_binary": prebuilt_bin,
      "kicad_cli": kicad_cli,
      "blaze_for_agents": blaze_cli if has_blaze else "",
      "google3_root": google3_root,
      "blaze_target": ALTIUM_CONVERTER_BLAZE_TARGET,
      "available": bool(prebuilt_bin or kicad_cli or has_blaze),
  }


def convert_altium_to_kicad_headless(
    project_path: str,
    output_dir: str,
    *,
    allow_blaze_fallback: bool = False,
    timeout_s: float = 180.0,
) -> dict[str, Any]:
  """Converts an Altium project to KiCad headlessly for zero-license Linux inspection.

  Tries in order:
    1. Prebuilt `convert_altium_project` binary (full `.SchDoc` + `.PcbDoc` +
       embedded 3D STEP + DRC/ERC rule conversion via cl/1013416893).
    2. Direct `kicad-cli pcb import --format altium` on discovered `.PcbDoc`
       files when `kicad-cli` is installed locally.
    3. Optional `blaze-for-agents run
    //learning/.../altium_to_kicad:convert_altium_project`
       when `allow_blaze_fallback=True` inside a google3 workspace.

  Args:
    project_path: Local path to an Altium `.PrjPcb`, `.PcbDoc`, or project dir.
    output_dir: Destination directory for converted KiCad artifacts.
    allow_blaze_fallback: When True, permits invoking `blaze-for-agents run` if
      no prebuilt binary or `kicad-cli` is present.
    timeout_s: Subprocess timeout in seconds.

  Returns:
    Structured conversion result with generated `.kicad_pcb`, `.kicad_sch`,
    `.step` paths and viewer/model_db hints.
  """
  src = pathlib.Path(project_path).expanduser().resolve()
  if not src.exists():
    return {
        "status": "error",
        "error": f"Altium path not found: {src}",
    }

  out_dir = pathlib.Path(output_dir).expanduser().resolve()
  out_dir.mkdir(parents=True, exist_ok=True)
  disc = discover_altium_to_kicad_converter()

  cmd: list[str] = []
  method = ""
  cwd = str(out_dir)

  if disc["prebuilt_binary"]:
    method = "convert_altium_project_binary"
    cmd = [
        disc["prebuilt_binary"],
        f"--input_path={src}",
        f"--output_dir={out_dir}",
    ]
    if disc["kicad_cli"]:
      cmd.append(f"--kicad_cli_bin={disc['kicad_cli']}")
  else:
    # Check for direct .PcbDoc import via local kicad-cli before Blaze.
    pcb_files: list[pathlib.Path] = []
    if src.is_file() and src.suffix.lower() == ".pcbdoc":
      pcb_files = [src]
    elif src.is_dir():
      pcb_files = sorted(
          p
          for p in src.iterdir()
          if p.is_file() and p.suffix.lower() == ".pcbdoc"
      )
    elif src.parent.is_dir():
      pcb_files = sorted(
          p
          for p in src.parent.iterdir()
          if p.is_file() and p.suffix.lower() == ".pcbdoc"
      )

    if disc["kicad_cli"] and pcb_files:
      method = "kicad_cli_pcb_import"
      out_pcb = out_dir / f"{pcb_files[0].stem}.kicad_pcb"
      cmd = [
          disc["kicad_cli"],
          "pcb",
          "import",
          "--format",
          "altium",
          "-o",
          str(out_pcb),
          str(pcb_files[0]),
      ]
    elif allow_blaze_fallback and disc["blaze_for_agents"]:
      method = "blaze_convert_altium_project"
      cwd = disc["google3_root"]
      cmd = [
          disc["blaze_for_agents"],
          "run",
          ALTIUM_CONVERTER_BLAZE_TARGET,
          "--",
          f"--input_path={src}",
          f"--output_dir={out_dir}",
      ]
      if disc["kicad_cli"]:
        cmd.append(f"--kicad_cli_bin={disc['kicad_cli']}")
    else:
      return {
          "status": "converter_unavailable",
          "discovery": disc,
          "remediation": (
              "Install `kicad-cli` (KiCad 10), set"
              " `GEMCAD_ALTIUM_TO_KICAD_BIN`, or pass"
              " `allow_blaze_converter=True` inside google3 to run"
              f" `{ALTIUM_CONVERTER_BLAZE_TARGET}`."
          ),
      }

  try:
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=max(10.0, float(timeout_s)),
        check=False,
    )
  except subprocess.TimeoutExpired as err:
    timeout_msg, _ = windows_bootstrap.format_subprocess_timeout_error(
        err,
        label="Headless Altium-to-KiCad conversion",
    )
    return {
        "status": "timeout",
        "error_category": "timeout",
        "method": method,
        "command": cmd,
        "error": timeout_msg,
    }
  except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as err:
    return {
        "status": "error",
        "method": method,
        "command": cmd,
        "error": f"Headless Altium-to-KiCad conversion failed: {err}",
    }

  kicad_pcbs = sorted(str(p) for p in out_dir.rglob("*.kicad_pcb"))
  kicad_schs = sorted(str(p) for p in out_dir.rglob("*.kicad_sch"))
  step_files = sorted(
      str(p)
      for p in out_dir.rglob("*")
      if p.is_file() and p.suffix.lower() in (".step", ".stp")
  )
  ok = proc.returncode == 0 and bool(kicad_pcbs or kicad_schs)
  res: dict[str, Any] = {
      "status": "ok" if ok else "error",
      "method": method,
      "command": cmd,
      "returncode": proc.returncode,
      "output_dir": str(out_dir),
      "kicad_pcb_files": kicad_pcbs,
      "kicad_sch_files": kicad_schs,
      "step_files": step_files,
      "stdout_tail": (proc.stdout or "")[-1200:].strip(),
      "stderr_tail": (proc.stderr or "")[-1200:].strip(),
  }
  if kicad_pcbs:
    res["primary_kicad_pcb"] = kicad_pcbs[0]
    res["viewer_hint"] = (
        "Open `primary_kicad_pcb` with `gemcad_viewer_open` or query nets/DRCs"
        " with `gemcad_query_model_db(file_path=primary_kicad_pcb)`."
    )
  return res


def discover_local_ltspice() -> dict[str, Any]:
  """Discovers a real LTspice executable locally (native or via Wine)."""
  env_bin = os.environ.get("GEMCAD_LTSPICE_BIN", "").strip()
  if env_bin:
    p = pathlib.Path(env_bin).expanduser()
    if p.is_file():
      is_exe = p.suffix.lower() == ".exe" and os.name != "nt"
      wine_bin = shutil.which("wine64") or shutil.which("wine") or ""
      if is_exe and not wine_bin:
        return {
            "available": False,
            "binary_path": str(p),
            "execution_mode": "wine_missing",
            "wine_binary": "",
            "note": (
                "GEMCAD_LTSPICE_BIN points to a Windows .exe on Linux, but"
                " `wine`/`wine64` was not found on PATH."
            ),
        }
      return {
          "available": True,
          "binary_path": str(p),
          "execution_mode": (
              "wine"
              if is_exe
              else ("native_windows" if os.name == "nt" else "native_linux")
          ),
          "wine_binary": wine_bin if is_exe else "",
      }

  if os.name == "nt":
    local_app = os.environ.get("LOCALAPPDATA", "")
    prog_files = os.environ.get("ProgramFiles", r"C:\Program Files")
    win_cands = [
        os.path.join(local_app, "Programs", "ADI", "LTspice", "LTspice.exe"),
        os.path.join(prog_files, "ADI", "LTspice", "LTspice.exe"),
        os.path.join(prog_files, "LTC", "LTspiceXVII", "XVIIx64.exe"),
        os.path.join(prog_files, "LTC", "LTspiceXVII", "XVIIx86.exe"),
    ]
    for cand in win_cands:
      if cand and os.path.isfile(cand):
        return {
            "available": True,
            "binary_path": cand,
            "execution_mode": "native_windows",
            "wine_binary": "",
        }
    for name in ("LTspice.exe", "XVIIx64.exe", "ltspice"):
      hit = shutil.which(name)
      if hit:
        return {
            "available": True,
            "binary_path": hit,
            "execution_mode": "native_windows",
            "wine_binary": "",
        }
    return {
        "available": False,
        "binary_path": "",
        "execution_mode": "missing",
        "wine_binary": "",
    }

  # POSIX / Linux: check native wrapper first, then Wine + standard install paths.
  for name in ("ltspice", "LTspice"):
    hit = shutil.which(name)
    if hit:
      return {
          "available": True,
          "binary_path": hit,
          "execution_mode": "native_linux",
          "wine_binary": "",
      }

  wine_bin = shutil.which("wine64") or shutil.which("wine") or ""
  if wine_bin:
    wine_prefix = pathlib.Path(
        os.environ.get("WINEPREFIX", "").strip()
        or str(pathlib.Path.home() / ".wine")
    ).expanduser()
    user_name = os.environ.get("USER", "user")
    wine_cands = [
        wine_prefix
        / "drive_c"
        / "users"
        / user_name
        / "AppData"
        / "Local"
        / "Programs"
        / "ADI"
        / "LTspice"
        / "LTspice.exe",
        wine_prefix
        / "drive_c"
        / "Program Files"
        / "ADI"
        / "LTspice"
        / "LTspice.exe",
        wine_prefix
        / "drive_c"
        / "Program Files"
        / "LTC"
        / "LTspiceXVII"
        / "XVIIx64.exe",
    ]
    for cand in wine_cands:
      if cand.is_file():
        return {
            "available": True,
            "binary_path": str(cand),
            "execution_mode": "wine",
            "wine_binary": wine_bin,
        }

  return {
      "available": False,
      "binary_path": "",
      "execution_mode": "missing",
      "wine_binary": wine_bin,
  }


def _delphiscript_escape(value: str) -> str:
  """Escapes single quotes for DelphiScript string literals."""
  return value.replace("'", "''")


def _delphiscript_sentinel_epilogue_lines(
    sentinel_win_path: str,
    *,
    status_var: str = "StatusMsg",
    exit_on_complete: bool = False,
) -> list[str]:
  """Builds DelphiScript Finally epilogue writing `gemcad_done.json`."""
  lines = [
      "    DoneList := TStringList.Create;",
      "    Try",
      '      DoneList.Add(\'{"status": "\' + ' + status_var + " + '\"}');",
      (
          "     "
          f" DoneList.SaveToFile('{_delphiscript_escape(sentinel_win_path)}');"
      ),
      "    Finally",
      "      DoneList.Free;",
      "    End;",
  ]
  if exit_on_complete:
    lines.append("    RunProcess('Client:Exit');")
  else:
    lines.append(f"    {_DELPHISCRIPT_CLIENT_EXIT_PLACEHOLDER}")
  return lines


def _delphiscript_started_prologue_lines(
    started_win_path: str,
) -> list[str]:
  """Builds DelphiScript prologue lines writing `gemcad_started.json`."""
  if not started_win_path.strip():
    return []
  return [
      "  DoneList := TStringList.Create;",
      "  Try",
      '    DoneList.Add(\'{"status": "started"}\');',
      f"    DoneList.SaveToFile('{_delphiscript_escape(started_win_path)}');",
      "  Finally",
      "    DoneList.Free;",
      "  End;",
  ]


def _wrap_delphiscript_with_sentinel(
    pas_code: str,
    *,
    entry_proc: str,
    sentinel_win_path: str,
    started_sentinel_win_path: str = "",
    exit_on_complete: bool = False,
) -> tuple[str, str]:
  """Wraps a custom DelphiScript procedure to always write `gemcad_done.json`."""
  safe_proc = _SAFE_ID_RE.sub("_", entry_proc.strip()) or "RunGemCadExport"
  wrapper_proc = "GemCadSentinelWrapper"
  wrapper_lines = [
      "",
      "{ Auto-generated GemCAD completion-sentinel wrapper }",
      f"Procedure {wrapper_proc};",
      "Var",
      "  DoneList  : TStringList;",
      "  StatusMsg : String;",
      "Begin",
      "  StatusMsg := 'ok';",
      *_delphiscript_started_prologue_lines(started_sentinel_win_path),
      "  Try",
      f"    {safe_proc};",
      "  Finally",
      *_delphiscript_sentinel_epilogue_lines(
          sentinel_win_path,
          status_var="StatusMsg",
          exit_on_complete=exit_on_complete,
      ),
      "  End;",
      "End;",
      "",
  ]
  return pas_code.rstrip() + "\n" + "\n".join(wrapper_lines), wrapper_proc


def _classify_altium_project_path(project_path: str) -> dict[str, Any]:
  """Classifies `project_path` as a local Linux path vs a Windows path."""
  raw = (project_path or "").strip()
  is_windows_path = bool(
      (len(raw) >= 2 and raw[0].isalpha() and raw[1] == ":")
      or raw.startswith("\\\\")
  )
  is_local_linux_path = bool(not is_windows_path and raw.startswith(("/", "~")))
  if is_local_linux_path:
    expanded = pathlib.Path(raw).expanduser()
    exists = expanded.exists()
    resolved = str(expanded.resolve()) if exists else str(expanded)
    return {
        "project_path_kind": "linux_local",
        "is_local_linux_path": True,
        "local_path_exists": exists,
        "resolved_local_path": resolved,
        "is_dir": expanded.is_dir() if exists else False,
    }
  return {
      "project_path_kind": (
          "windows_path" if is_windows_path else "relative_path"
      ),
      "is_local_linux_path": False,
      "local_path_exists": None,
      "resolved_local_path": "",
      "is_dir": False,
  }


def _find_project_entry_in_dir(
    project_dir: pathlib.Path,
) -> pathlib.Path | None:
  """Finds `.PrjPcb` (preferred) or `.LibPkg` inside `project_dir`."""
  found = sorted(
      (
          p
          for p in project_dir.iterdir()
          if p.is_file() and p.suffix.lower() in _ALTIUM_PROJECT_EXTS
      ),
      key=lambda p: (0 if p.suffix.lower() == ".prjpcb" else 1, p.name.lower()),
  )
  return found[0] if found else None


def _pack_local_project_zip_b64(
    local_target: pathlib.Path,
    *,
    outjob_path: str = "",
    max_bytes: int = MAX_STAGED_PROJECT_ARCHIVE_BYTES,
) -> tuple[str, str, int, list[str]]:
  """Packs a local Linux Altium project directory into a base64 zip archive."""
  resolved_target = local_target.expanduser().resolve()
  if resolved_target.is_dir():
    src_dir = resolved_target
    entry_file = _find_project_entry_in_dir(src_dir)
    if entry_file is None:
      pcbs = sorted(
          p
          for p in src_dir.iterdir()
          if p.is_file() and p.suffix.lower() == ".pcbdoc"
      )
      entry_file = pcbs[0] if pcbs else None
    rel_project_file = (
        entry_file.relative_to(src_dir).as_posix()
        if entry_file is not None
        else "Project.PrjPcb"
    )
  else:
    src_dir = resolved_target.parent
    rel_project_file = resolved_target.name

  buf = io.BytesIO()
  included_files: list[str] = []
  with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
    for root_dir, dirnames, filenames in os.walk(src_dir):
      dirnames[:] = sorted(
          d
          for d in dirnames
          if d not in (
              ".git",
              ".svn",
              ".hg",
              "__pycache__",
              "History",
              "__Previews",
          )
      )
      root_path = pathlib.Path(root_dir)
      for fname in sorted(filenames):
        fpath = root_path / fname
        if fpath.is_symlink():
          continue
        try:
          rel_path = fpath.resolve().relative_to(src_dir)
        except (OSError, ValueError):
          continue
        arcname = rel_path.as_posix()
        zf.write(fpath, arcname=arcname)
        included_files.append(arcname)

    if outjob_path.strip():
      outjob_info = _classify_altium_project_path(outjob_path)
      if (
          outjob_info["is_local_linux_path"]
          and outjob_info["local_path_exists"]
      ):
        outjob_local = pathlib.Path(outjob_info["resolved_local_path"])
        if outjob_local.is_file() and not outjob_local.is_symlink():
          try:
            outjob_local.relative_to(src_dir)
          except ValueError:
            if outjob_local.name not in included_files:
              zf.write(outjob_local, arcname=outjob_local.name)
              included_files.append(outjob_local.name)

  zip_bytes = buf.getvalue()
  if len(zip_bytes) > max_bytes:
    raise ValueError(
        f"Local Altium project archive ({len(zip_bytes)} bytes) exceeds"
        f" staging limit ({max_bytes} bytes)."
    )
  return (
      base64.b64encode(zip_bytes).decode("ascii"),
      rel_project_file,
      len(zip_bytes),
      included_files,
  )


def generate_altium_export_delphiscript(
    *,
    project_win_path: str,
    output_win_dir: str,
    export_formats: Sequence[str],
    outjob_win_path: str = "",
    entry_proc: str = "RunGemCadExport",
    sentinel_win_path: str = "",
    started_sentinel_win_path: str = "",
    exit_on_complete: bool = False,
) -> tuple[str, str]:
  """Generates an Altium DelphiScript (`.pas`) and `.PrjScr` wrapper."""
  safe_proc = _SAFE_ID_RE.sub("_", entry_proc.strip()) or "RunGemCadExport"
  fmt_set = set(export_formats)
  esc = _delphiscript_escape
  has_sentinel = bool(sentinel_win_path.strip())
  indent = "    " if has_sentinel else "  "

  lines: list[str] = [
      "{ Auto-generated by GemCAD Altium Designer Adapter }",
      f"Procedure {safe_proc};",
      "Var",
      "  Workspace : IWorkspace;",
      "  Project   : IProject;",
  ]
  if has_sentinel:
    lines.extend([
        "  DoneList  : TStringList;",
        "  StatusMsg : String;",
    ])
  lines.append("Begin")
  if has_sentinel:
    lines.extend([
        "  StatusMsg := 'ok';",
        *_delphiscript_started_prologue_lines(started_sentinel_win_path),
        "  Try",
        "    Workspace := GetWorkspace;",
        "    If Workspace = Nil Then",
        "    Begin",
        "      StatusMsg := 'error:workspace_nil';",
        "      Exit;",
        "    End;",
        (
            "    Project :="
            f" Workspace.DM_OpenProject('{esc(project_win_path)}', True);"
        ),
        "    If Project = Nil Then",
        "    Begin",
        "      StatusMsg := 'error:project_open_failed';",
        "      Exit;",
        "    End;",
        "    Project.DM_Compile;",
    ])
  else:
    lines.extend([
        "  Workspace := GetWorkspace;",
        "  If Workspace = Nil Then Exit;",
        (
            f"  Project := Workspace.DM_OpenProject('{esc(project_win_path)}',"
            " True);"
        ),
        "  If Project = Nil Then Exit;",
        "  Project.DM_Compile;",
    ])

  if outjob_win_path.strip():
    lines.extend([
        f"{indent}ResetParameters;",
        f"{indent}AddStringParameter('FileName', '{esc(outjob_win_path)}');",
        f"{indent}AddStringParameter('OutputPath', '{esc(output_win_dir)}');",
        f"{indent}RunProcess('WorkspaceManager:GenerateReport');",
    ])

  if "step" in fmt_set:
    step_out = output_win_dir.rstrip("\\") + "\\board_3d.step"
    lines.extend([
        f"{indent}ResetParameters;",
        f"{indent}AddStringParameter('Format', 'STEP');",
        f"{indent}AddStringParameter('FileName', '{esc(step_out)}');",
        f"{indent}AddStringParameter('ExportMode', 'SingleFile');",
        f"{indent}RunProcess('PCB:Export3D');",
    ])

  if "gerber" in fmt_set:
    lines.extend([
        f"{indent}ResetParameters;",
        f"{indent}AddStringParameter('OutputPath', '{esc(output_win_dir)}');",
        f"{indent}RunProcess('PCB:SetupPreferences');",
        f"{indent}RunProcess('PCB:GenerateGerber');",
    ])

  if "ipc2581" in fmt_set:
    ipc_out = output_win_dir.rstrip("\\") + "\\board_ipc2581.xml"
    lines.extend([
        f"{indent}ResetParameters;",
        f"{indent}AddStringParameter('FileName', '{esc(ipc_out)}');",
        f"{indent}RunProcess('PCB:ExportIPC2581');",
    ])

  if "bom_csv" in fmt_set:
    bom_out = output_win_dir.rstrip("\\") + "\\bom.csv"
    lines.extend([
        f"{indent}ResetParameters;",
        f"{indent}AddStringParameter('ReportMode', 'BOM');",
        f"{indent}AddStringParameter('FileFormat', 'CSV');",
        f"{indent}AddStringParameter('FileName', '{esc(bom_out)}');",
        f"{indent}RunProcess('WorkspaceManager:GenerateReport');",
    ])

  if "pdf_schematic" in fmt_set:
    pdf_out = output_win_dir.rstrip("\\") + "\\schematics.pdf"
    lines.extend([
        f"{indent}ResetParameters;",
        f"{indent}AddStringParameter('FileName', '{esc(pdf_out)}');",
        f"{indent}RunProcess('WorkspaceManager:Print');",
    ])

  if has_sentinel:
    lines.append("  Finally")
    lines.extend(
        _delphiscript_sentinel_epilogue_lines(
            sentinel_win_path,
            status_var="StatusMsg",
            exit_on_complete=exit_on_complete,
        )
    )
    lines.append("  End;")
  elif exit_on_complete:
    lines.append("  RunProcess('Client:Exit');")

  lines.extend([
      "End;",
      "",
  ])

  pas_code = "\n".join(lines)
  prjscr = (
      "[Design]\n"
      "Version=1.0\n"
      "HierarchyMode=0\n"
      "[Document1]\n"
      "DocumentPath=gemcad_export.pas\n"
  )
  return pas_code, prjscr


def generate_altium_live_dispatcher_delphiscript(
    *,
    ipc_win_dir: str = DEFAULT_WINDOWS_LIVE_IPC_DIR,
    poll_interval_ms: int = 100,
) -> tuple[str, str]:
  r"""Generates the reviewed persistent DelphiScript live dispatcher + `.PrjScr`.

  Uses plain `KEY=VALUE` `.ini` request files (`request.<req_id>.ini`, read via
  DelphiScript's built-in `TStringList.Values[...]`) so it runs identically
  across Altium Designer 21 through 25 without brittle DelphiScript JSON
  parsing, and writes atomic `response.<req_id>.tmp` -> `.json` responses while
  keeping Altium responsive via `Application.ProcessMessages`.

  Args:
    ipc_win_dir: Windows IPC folder path (default
      `C:\cad_pool\gemcad_altium_ipc`).
    poll_interval_ms: Polling sleep interval in milliseconds (clamped 50..1000).

  Returns:
    Tuple `(dispatcher_pas_code, prjscr_text)`.
  """
  esc = _delphiscript_escape
  ipc_clean = ipc_win_dir.rstrip("\\") or DEFAULT_WINDOWS_LIVE_IPC_DIR
  poll_ms = max(50, min(1000, int(poll_interval_ms)))
  ver = ALTIUM_DISPATCHER_VERSION

  pas_lines = [
      "{ GemCAD Altium Designer Persistent Live Dispatcher }",
      f"{{ Version: {ver} | Protocol: atomic KEY=VALUE .ini -> .json }}",
      "",
      "Var",
      "  GemCadDispatcherRunning : Boolean;",
      "  GemFindFilesStatus : String;",
      "  GemLastStep : String;",
      "",
      "Function _GemJsonEsc(S : String) : String;",
      "Var",
      "  I : Integer;",
      "  C : Char;",
      "  R : String;",
      "Begin",
      "  R := '';",
      "  For I := 1 To Length(S) Do",
      "  Begin",
      "    C := S[I];",
      "    If C = '\\' Then R := R + '\\\\'",
      "    Else If C = '\"' Then R := R + '\\\"'",
      "    Else If C = #13 Then R := R + '\\r'",
      "    Else If C = #10 Then R := R + '\\n'",
      "    Else If C = #9 Then R := R + '\\t'",
      "    Else R := R + C;",
      "  End;",
      "  Result := R;",
      "End;",
      "",
      "Procedure _GemWriteAtomic(FilePath : String; Payload : String);",
      "Var",
      "  TmpPath : String;",
      "  OutList : TStringList;",
      "Begin",
      "  TmpPath := FilePath + '.tmp';",
      "  OutList := TStringList.Create;",
      "  Try",
      "    OutList.Text := Payload;",
      "    OutList.SaveToFile(TmpPath);",
      "    If FileExists(FilePath) Then DeleteFile(FilePath);",
      "    RenameFile(TmpPath, FilePath);",
      "  Finally",
      "    OutList.Free;",
      "  End;",
      "End;",
      "",
      "Procedure _GemWriteHeartbeat(IpcDir : String);",
      "Var",
      "  Ws : IWorkspace;",
      "  Proj : IProject;",
      "  Board : IPCB_Board;",
      "  ProjPath : String;",
      "  BoardPath : String;",
      "  JsonTxt : String;",
      "Begin",
      "  ProjPath := '';",
      "  BoardPath := '';",
      "  GemFindFilesStatus := 'untested';",
      "  Ws := GetWorkspace;",
      "  If Ws <> Nil Then",
      "  Begin",
      "    Proj := Ws.DM_FocusedProject;",
      "    If Proj <> Nil Then ProjPath := Proj.DM_ProjectFullPath;",
      "  End;",
      "  Board := Nil;",
      "  If PCBServer <> Nil Then Board := PCBServer.GetCurrentPCBBoard;",
      "  If Board <> Nil Then BoardPath := Board.FileName;",
      "  JsonTxt := '{'",
      f'    + \'"status":"alive","version":"{esc(ver)}",\'',
      (
          '    + \'"findfiles_status":"\' + _GemJsonEsc(GemFindFilesStatus) +'
          " '\",'"
      ),
      "    + '\"focused_project\":\"' + _GemJsonEsc(ProjPath) + '\",'",
      "    + '\"active_board\":\"' + _GemJsonEsc(BoardPath) + '\",'",
      (
          '    + \'"timestamp":"\' +'
          " _GemJsonEsc(FormatDateTime('yyyy-mm-dd\"T\"hh:nn:ss', Now)) + '\"'"
      ),
      "    + '}';",
      "  _GemWriteAtomic(IpcDir + '\\heartbeat.json', JsonTxt);",
      "End;",
      "",
      (
          "Function _GemHandleRequest(Req : TStringList; IpcDir : String) :"
          " String;"
      ),
      "Var",
      "  Act : String;",
      "  Ws : IWorkspace;",
      "  Proj : IProject;",
      "  Doc : IDocument;",
      "  Board : IPCB_Board;",
      "  Iter : IPCB_BoardIterator;",
      "  Comp : IPCB_Component;",
      "  Net : IPCB_Net;",
      "  Rule : IPCB_Rule;",
      "  Designator : String;",
      "  OutPath : String;",
      "  Items : String;",
      "  I : Integer;",
      "  Cnt : Integer;",
      "  XMm : Double;",
      "  YMm : Double;",
      "  RotDeg : Double;",
      "  PName : String;",
      "  PVal : String;",
      "Begin",
      "  GemLastStep := 's0_init';",
      "  Act := LowerCase(Trim(Req.Values['action']));",
      "  If Act = 'ping' Then",
      "  Begin",
      (
          "    Result :="
          f' \'{{"status":"ok","action":"ping","version":"{esc(ver)}"}}\';'
      ),
      "    Exit;",
      "  End;",
      "  If Act = 'stop_dispatcher' Then",
      "  Begin",
      "    GemCadDispatcherRunning := False;",
      (
          "    Result :="
          ' \'{"status":"ok","action":"stop_dispatcher","stopped":true}\';'
      ),
      "    Exit;",
      "  End;",
      "  GemLastStep := 's1_get_workspace';",
      "  Ws := GetWorkspace;",
      "  GemLastStep := 's2_check_ws';",
      "  If Ws = Nil Then",
      "  Begin",
      '    Result := \'{"status":"error","error":"workspace_nil"}\';',
      "    Exit;",
      "  End;",
      "  GemLastStep := 's3_focused_project';",
      "  Proj := Ws.DM_FocusedProject;",
      "  GemLastStep := 's4_pcb_server';",
      "  Board := Nil;",
      "  If PCBServer <> Nil Then Board := PCBServer.GetCurrentPCBBoard;",
      "  GemLastStep := 's5_dispatch_' + Act;",
      "  If Act = 'get_session_state' Then",
      "  Begin",
      "    Items := '';",
      "    If Proj <> Nil Then Items := Proj.DM_ProjectFullPath;",
      "    OutPath := '';",
      "    If Board <> Nil Then OutPath := Board.FileName;",
      '    Result := \'{"status":"ok","action":"get_session_state",\'',
      "      + '\"focused_project\":\"' + _GemJsonEsc(Items) + '\",'",
      "      + '\"active_board\":\"' + _GemJsonEsc(OutPath) + '\"}';",
      "    Exit;",
      "  End;",
      "  If Act = 'list_documents' Then",
      "  Begin",
      "    If Proj = Nil Then",
      "    Begin",
      '      Result := \'{"status":"error","error":"no_focused_project"}\';',
      "      Exit;",
      "    End;",
      "    Items := '';",
      "    For I := 0 To Proj.DM_LogicalDocumentCount - 1 Do",
      "    Begin",
      "      Doc := Proj.DM_LogicalDocuments(I);",
      "      If I > 0 Then Items := Items + ',';",
      (
          '      Items := Items + \'{"name":"\' + _GemJsonEsc(Doc.DM_FileName)'
          " + '\",'"
      ),
      "        + '\"kind\":\"' + _GemJsonEsc(Doc.DM_DocumentKind) + '\",'",
      "        + '\"full_path\":\"' + _GemJsonEsc(Doc.DM_FullPath) + '\"}';",
      "    End;",
      (
          "    Result :="
          ' \'{"status":"ok","action":"list_documents","documents":[\' + Items'
          " + ']}';"
      ),
      "    Exit;",
      "  End;",
      "  If Act = 'get_board_info' Then",
      "  Begin",
      "    If Board = Nil Then",
      "    Begin",
      '      Result := \'{"status":"error","error":"no_active_pcb_board"}\';',
      "      Exit;",
      "    End;",
      '    Result := \'{"status":"ok","action":"get_board_info",\'',
      "      + '\"file_name\":\"' + _GemJsonEsc(Board.FileName) + '\",'",
      (
          "      + '\"layer_count\":' +"
          " IntToStr(Board.LayerStack.SignalLayerCount) + '}';"
      ),
      "    Exit;",
      "  End;",
      "  If Act = 'list_components' Then",
      "  Begin",
      "    If Board = Nil Then",
      "    Begin",
      '      Result := \'{"status":"error","error":"no_active_pcb_board"}\';',
      "      Exit;",
      "    End;",
      "    Items := '';",
      "    Cnt := 0;",
      "    Iter := Board.BoardIterator_Create;",
      "    Iter.AddFilter_ObjectSet(MkSet(eComponentObject));",
      "    Iter.AddFilter_LayerSet(AllLayers);",
      "    Try",
      "      Comp := Iter.FirstPCBObject;",
      "      While (Comp <> Nil) And (Cnt < 500) Do",
      "      Begin",
      "        If Cnt > 0 Then Items := Items + ',';",
      (
          '        Items := Items + \'{"designator":"\' +'
          " _GemJsonEsc(Comp.Name.Text) + '\",'"
      ),
      "          + '\"footprint\":\"' + _GemJsonEsc(Comp.Pattern) + '\",'",
      (
          "          + '\"x_mm\":' + FloatToStr(CoordToMMs(Comp.x -"
          " Board.XOrigin)) + ','"
      ),
      (
          "          + '\"y_mm\":' + FloatToStr(CoordToMMs(Comp.y -"
          " Board.YOrigin)) + ','"
      ),
      "          + '\"rotation_deg\":' + FloatToStr(Comp.Rotation) + '}';",
      "        Cnt := Cnt + 1;",
      "        Comp := Iter.NextPCBObject;",
      "      End;",
      "    Finally",
      "      Board.BoardIterator_Destroy(Iter);",
      "    End;",
      (
          '    Result := \'{"status":"ok","action":"list_components","count":\''
          " + IntToStr(Cnt) + ',\"components\":[' + Items + ']}';"
      ),
      "    Exit;",
      "  End;",
      "  If Act = 'list_nets' Then",
      "  Begin",
      "    If Board = Nil Then",
      "    Begin",
      '      Result := \'{"status":"error","error":"no_active_pcb_board"}\';',
      "      Exit;",
      "    End;",
      "    Items := '';",
      "    Cnt := 0;",
      "    Iter := Board.BoardIterator_Create;",
      "    Iter.AddFilter_ObjectSet(MkSet(eNetObject));",
      "    Iter.AddFilter_LayerSet(AllLayers);",
      "    Try",
      "      Net := Iter.FirstPCBObject;",
      "      While (Net <> Nil) And (Cnt < 1000) Do",
      "      Begin",
      "        If Cnt > 0 Then Items := Items + ',';",
      "        Items := Items + '\"' + _GemJsonEsc(Net.Name) + '\"';",
      "        Cnt := Cnt + 1;",
      "        Net := Iter.NextPCBObject;",
      "      End;",
      "    Finally",
      "      Board.BoardIterator_Destroy(Iter);",
      "    End;",
      (
          '    Result := \'{"status":"ok","action":"list_nets","count":\' +'
          " IntToStr(Cnt) + ',\"nets\":[' + Items + ']}';"
      ),
      "    Exit;",
      "  End;",
      "  If Act = 'list_rules' Then",
      "  Begin",
      "    If Board = Nil Then",
      "    Begin",
      '      Result := \'{"status":"error","error":"no_active_pcb_board"}\';',
      "      Exit;",
      "    End;",
      "    Items := '';",
      "    Cnt := 0;",
      "    Iter := Board.BoardIterator_Create;",
      "    Iter.AddFilter_ObjectSet(MkSet(eRuleObject));",
      "    Iter.AddFilter_LayerSet(AllLayers);",
      "    Try",
      "      Rule := Iter.FirstPCBObject;",
      "      While (Rule <> Nil) And (Cnt < 500) Do",
      "      Begin",
      "        If Cnt > 0 Then Items := Items + ',';",
      (
          '        Items := Items + \'{"name":"\' + _GemJsonEsc(Rule.Name) +'
          " '\",'"
      ),
      (
          "          + '\"enabled\":' + LowerCase(BoolToStr(Rule.Enabled,"
          " True)) + '}';"
      ),
      "        Cnt := Cnt + 1;",
      "        Rule := Iter.NextPCBObject;",
      "      End;",
      "    Finally",
      "      Board.BoardIterator_Destroy(Iter);",
      "    End;",
      (
          '    Result := \'{"status":"ok","action":"list_rules","count":\' +'
          " IntToStr(Cnt) + ',\"rules\":[' + Items + ']}';"
      ),
      "    Exit;",
      "  End;",
      "  If Act = 'cross_probe_select' Then",
      "  Begin",
      "    Designator := Trim(Req.Values['designator']);",
      "    ResetParameters;",
      "    AddStringParameter('ObjectKind', 'Component');",
      "    AddStringParameter('Designator', Designator);",
      "    RunProcess('PCB:Jump');",
      (
          "    Result :="
          ' \'{"status":"ok","action":"cross_probe_select","designator":"\' +'
          " _GemJsonEsc(Designator) + '\"}';"
      ),
      "    Exit;",
      "  End;",
      "  If Act = 'run_drc' Then",
      "  Begin",
      "    ResetParameters;",
      "    RunProcess('PCB:RunDesignRuleCheck');",
      '    Result := \'{"status":"ok","action":"run_drc"}\';',
      "    Exit;",
      "  End;",
      "  If Act = 'export_step' Then",
      "  Begin",
      "    OutPath := Trim(Req.Values['output_path']);",
      "    If OutPath = '' Then OutPath := IpcDir + '\\live_board_3d.step';",
      "    ResetParameters;",
      "    AddStringParameter('Format', 'STEP');",
      "    AddStringParameter('FileName', OutPath);",
      "    AddStringParameter('ExportMode', 'SingleFile');",
      "    RunProcess('PCB:Export3D');",
      (
          "    Result :="
          ' \'{"status":"ok","action":"export_step","output_path":"\' +'
          " _GemJsonEsc(OutPath) + '\"}';"
      ),
      "    Exit;",
      "  End;",
      "  If Act = 'export_bom' Then",
      "  Begin",
      "    OutPath := Trim(Req.Values['output_path']);",
      "    If OutPath = '' Then OutPath := IpcDir + '\\live_bom.csv';",
      "    ResetParameters;",
      "    AddStringParameter('ReportMode', 'BOM');",
      "    AddStringParameter('FileFormat', 'CSV');",
      "    AddStringParameter('FileName', OutPath);",
      "    RunProcess('WorkspaceManager:GenerateReport');",
      (
          "    Result :="
          ' \'{"status":"ok","action":"export_bom","output_path":"\' +'
          " _GemJsonEsc(OutPath) + '\"}';"
      ),
      "    Exit;",
      "  End;",
      "  If Act = 'export_ipc2581' Then",
      "  Begin",
      "    OutPath := Trim(Req.Values['output_path']);",
      "    If OutPath = '' Then OutPath := IpcDir + '\\live_ipc2581.xml';",
      "    ResetParameters;",
      "    AddStringParameter('FileName', OutPath);",
      "    RunProcess('PCB:ExportIPC2581');",
      (
          "    Result :="
          ' \'{"status":"ok","action":"export_ipc2581","output_path":"\' +'
          " _GemJsonEsc(OutPath) + '\"}';"
      ),
      "    Exit;",
      "  End;",
      "  If (Act = 'move_component') Or (Act = 'rotate_component') Then",
      "  Begin",
      "    If Board = Nil Then",
      "    Begin",
      '      Result := \'{"status":"error","error":"no_active_pcb_board"}\';',
      "      Exit;",
      "    End;",
      "    Designator := Trim(Req.Values['designator']);",
      "    Comp := Board.GetPcbComponentByRefDes(Designator);",
      "    If Comp = Nil Then",
      "    Begin",
      (
          "      Result :="
          ' \'{"status":"error","error":"component_not_found","designator":"\''
          " + _GemJsonEsc(Designator) + '\"}';"
      ),
      "      Exit;",
      "    End;",
      "    PCBServer.PreProcess;",
      (
          "    PCBServer.SendMessageToRobots(Comp.I_ObjectAddress, c_Broadcast,"
          " PCBM_BeginModify, c_NoEventData);"
      ),
      "    If Act = 'move_component' Then",
      "    Begin",
      (
          "      XMm := StrToFloatDef(Req.Values['x_mm'], CoordToMMs(Comp.x -"
          " Board.XOrigin));"
      ),
      (
          "      YMm := StrToFloatDef(Req.Values['y_mm'], CoordToMMs(Comp.y -"
          " Board.YOrigin));"
      ),
      "      Comp.x := Board.XOrigin + MMsToCoord(XMm);",
      "      Comp.y := Board.YOrigin + MMsToCoord(YMm);",
      "    End",
      "    Else",
      "    Begin",
      (
          "      RotDeg := StrToFloatDef(Req.Values['rotation_deg'],"
          " Comp.Rotation);"
      ),
      "      Comp.Rotation := RotDeg;",
      "    End;",
      (
          "    PCBServer.SendMessageToRobots(Comp.I_ObjectAddress, c_Broadcast,"
          " PCBM_EndModify, c_NoEventData);"
      ),
      "    PCBServer.PostProcess;",
      "    Board.GraphicallyInvalidate;",
      (
          '    Result := \'{"status":"ok","action":"\' + Act +'
          ' \'","designator":"\' + _GemJsonEsc(Designator) + \'"}\';'
      ),
      "    Exit;",
      "  End;",
      "  If Act = 'set_component_parameter' Then",
      "  Begin",
      "    Designator := Trim(Req.Values['designator']);",
      "    PName := Trim(Req.Values['param_name']);",
      "    PVal := Req.Values['param_value'];",
      "    ResetParameters;",
      "    AddStringParameter('Designator', Designator);",
      "    AddStringParameter('ParameterName', PName);",
      "    AddStringParameter('ParameterValue', PVal);",
      "    RunProcess('Sch:ModifyObject');",
      (
          "    Result :="
          ' \'{"status":"ok","action":"set_component_parameter","designator":"\''
          " + _GemJsonEsc(Designator) + '\"}';"
      ),
      "    Exit;",
      "  End;",
      "  If Act = 'save_document' Then",
      "  Begin",
      "    ResetParameters;",
      "    RunProcess('WorkspaceManager:SaveObject');",
      '    Result := \'{"status":"ok","action":"save_document"}\';',
      "    Exit;",
      "  End;",
      (
          "  Result :="
          ' \'{"status":"error","error":"unsupported_action","action":"\' +'
          " _GemJsonEsc(Act) + '\"}';"
      ),
      "End;",
      "",
      "Procedure StopGemCadDispatcher;",
      "Begin",
      "  GemCadDispatcherRunning := False;",
      "End;",
      "",
      (
          "Procedure _GemProcessSingleRequestFile(ReqPath : String; ReqId :"
          " String; IpcDir : String);"
      ),
      "Var",
      "  RespPath : String;",
      "  ReqList : TStringList;",
      "  RespJson : String;",
      "Begin",
      "  If Not FileExists(ReqPath) Then Exit;",
      "  If ReqId <> '' Then",
      "    RespPath := IpcDir + '\\response.' + ReqId + '.json'",
      "  Else",
      "    RespPath := IpcDir + '\\response.json';",
      "  ReqList := TStringList.Create;",
      "  Try",
      "    ReqList.LoadFromFile(ReqPath);",
      "    Try",
      "      RespJson := _GemHandleRequest(ReqList, IpcDir);",
      "    Except",
      (
          "      RespJson :="
          ' \'{"status":"error","error":"delphiscript_runtime_exception","step":"\''
          " + _GemJsonEsc(GemLastStep) + '\"}';"
      ),
      "    End;",
      "    _GemWriteAtomic(RespPath, RespJson);",
      "  Finally",
      "    ReqList.Free;",
      "    If FileExists(ReqPath) Then DeleteFile(ReqPath);",
      "  End;",
      "End;",
      "",
      "Procedure StartGemCadDispatcher;",
      "Var",
      "  IpcDir : String;",
      "  StopFlag : String;",
      "  SingleReq : String;",
      "  FileList : TStringList;",
      "  I : Integer;",
      "  ReqPath : String;",
      "  FName : String;",
      "  ReqId : String;",
      "  Ticks : Integer;",
      "Begin",
      f"  IpcDir := '{esc(ipc_clean)}';",
      "  If Not DirectoryExists(IpcDir) Then ForceDirectories(IpcDir);",
      "  StopFlag := IpcDir + '\\stop.flag';",
      "  If FileExists(StopFlag) Then DeleteFile(StopFlag);",
      "  GemCadDispatcherRunning := True;",
      "  GemFindFilesStatus := 'untested';",
      "  GemLastStep := 'init';",
      "  Ticks := 0;",
      "  FileList := TStringList.Create;",
      "  Try",
      "    Try",
      "      FindFiles(IpcDir + '\\', '*.json', faAnyFile, False, FileList);",
      "      GemFindFilesStatus := 'ok_count_' + IntToStr(FileList.Count);",
      "    Except",
      "      GemFindFilesStatus := 'exception_fallback_single_req';",
      "    End;",
      "  Finally",
      "    FileList.Free;",
      "  End;",
      "  _GemWriteHeartbeat(IpcDir);",
      "  While GemCadDispatcherRunning Do",
      "  Begin",
      "    If FileExists(StopFlag) Then",
      "    Begin",
      "      GemCadDispatcherRunning := False;",
      "      Break;",
      "    End;",
      "    FileList := TStringList.Create;",
      "    Try",
      "      Try",
      "        FindFiles(IpcDir + '\\', '*.ini', faAnyFile, False, FileList);",
      "      Except",
      "        FileList.Clear;",
      "      End;",
      "      For I := 0 To FileList.Count - 1 Do",
      "      Begin",
      "        If Not GemCadDispatcherRunning Then Break;",
      "        ReqPath := FileList.Strings[I];",
      "        FName := ExtractFileName(ReqPath);",
      (
          "        If (Pos('request.', LowerCase(FName)) = 1) And"
          " (Length(FName) > 12) Then"
      ),
      "        Begin",
      "          ReqId := Copy(FName, 9, Length(FName) - 12);",
      "          _GemProcessSingleRequestFile(ReqPath, ReqId, IpcDir);",
      "        End;",
      "      End;",
      "    Finally",
      "      FileList.Free;",
      "    End;",
      "    SingleReq := IpcDir + '\\request.ini';",
      "    If GemCadDispatcherRunning And FileExists(SingleReq) Then",
      "      _GemProcessSingleRequestFile(SingleReq, '', IpcDir);",
      "    Ticks := Ticks + 1;",
      "    If (Ticks Mod 30) = 0 Then _GemWriteHeartbeat(IpcDir);",
      "    Application.ProcessMessages;",
      f"    Sleep({poll_ms});",
      "  End;",
      "End;",
      "",
  ]
  pas_code = "\n".join(pas_lines)
  prjscr = (
      "[Design]\n"
      "Version=1.0\n"
      "HierarchyMode=0\n"
      "[Document1]\n"
      "DocumentPath=gemcad_altium_dispatcher.pas\n"
  )
  return pas_code, prjscr


def parse_ltspice_log(log_text: str) -> dict[str, Any]:
  """Parses LTspice `.log` text for `.meas` results, errors, warnings, and timing."""
  measurements: dict[str, dict[str, Any]] = {}
  warnings: list[str] = []
  errors: list[str] = []
  elapsed_s: float | None = None
  circuit_banner = ""

  for raw_line in log_text.splitlines():
    line = raw_line.strip()
    if not line:
      continue
    if not circuit_banner and line.lower().startswith("circuit:"):
      circuit_banner = line.split(":", 1)[1].strip()
      continue

    el_m = _ELAPSED_RE.search(line)
    if el_m:
      try:
        elapsed_s = float(el_m.group(1))
      except ValueError:
        pass
      continue

    low = line.lower()
    if (
        low.startswith("fatal error:")
        or low.startswith("error on line")
        or "could not open" in low
        or "singular matrix" in low
    ):
      errors.append(line)
      continue
    if (
        low.startswith("warning:")
        or "direct newton iteration" in low
        or "heightened def con" in low
    ):
      warnings.append(line)
      continue

    fail_m = _MEAS_FAIL_RE.match(line)
    if fail_m:
      m_name = fail_m.group(1).strip()
      measurements[m_name] = {
          "status": "failed",
          "raw": line,
      }
      continue

    meas_m = _MEAS_LINE_RE.match(line)
    if meas_m:
      m_name = meas_m.group(1).strip()
      if m_name.lower() in (
          "circuit",
          "date",
          "direct newton iteration",
          "total elapsed time",
          "tnom",
          "temp",
          "method",
          "totiter",
          "traniter",
          "tranpoints",
          "accept",
          "rejected",
          "matrix size",
          "fillins",
          "solver",
      ):
        continue
      expr = meas_m.group(2).strip()
      rhs = meas_m.group(3).strip()
      entry: dict[str, Any] = {
          "status": "ok",
          "expression": expr,
          "raw_value": rhs,
      }
      cdb = _COMPLEX_DB_RE.search(rhs)
      if cdb:
        entry["magnitude_db"] = float(cdb.group(1))
        entry["phase_deg"] = float(cdb.group(2))
      else:
        flt = _FLOAT_PREFIX_RE.match(rhs)
        if flt:
          entry["value"] = float(flt.group(1))
      measurements[m_name] = entry

  return {
      "circuit": circuit_banner,
      "elapsed_time_s": elapsed_s,
      "measurements": measurements,
      "measurement_count": len(measurements),
      "warnings": warnings[:50],
      "errors": errors[:50],
  }


def _decode_raw_header_bytes(
    raw_bytes: bytes,
) -> tuple[str, int, str]:
  """Locates `Binary:` or `Values:` marker and decodes an LTspice `.raw` header.

  LTspice XVII / 24 writes UTF-16LE headers for binary `.raw` files, whereas
  `-ascii` mode or older builds write UTF-8/ASCII headers.

  Args:
    raw_bytes: Complete bytes of the `.raw` file.

  Returns:
    Tuple of `(header_text, data_offset_bytes, mode)` where `mode` is
    `"binary"`, `"ascii"`, or `"unknown"`.
  """
  # Check UTF-16LE markers first (LTspice XVII/24 binary .raw default).
  for marker_txt, mode in (("Binary:\n", "binary"), ("Values:\n", "ascii")):
    m16 = marker_txt.encode("utf-16-le")
    idx = raw_bytes.find(m16)
    if idx >= 0:
      header_bytes = raw_bytes[:idx]
      return (
          header_bytes.decode("utf-16-le", errors="replace"),
          idx + len(m16),
          mode,
      )
    m16_crlf = marker_txt.replace("\n", "\r\n").encode("utf-16-le")
    idx = raw_bytes.find(m16_crlf)
    if idx >= 0:
      header_bytes = raw_bytes[:idx]
      return (
          header_bytes.decode("utf-16-le", errors="replace"),
          idx + len(m16_crlf),
          mode,
      )

  # Check UTF-8 / ASCII markers.
  for marker_b, mode in (
      (b"Binary:\r\n", "binary"),
      (b"Binary:\n", "binary"),
      (b"Values:\r\n", "ascii"),
      (b"Values:\n", "ascii"),
  ):
    idx = raw_bytes.find(marker_b)
    if idx >= 0:
      return (
          raw_bytes[:idx].decode("utf-8", errors="replace"),
          idx + len(marker_b),
          mode,
      )

  return raw_bytes[:4096].decode("utf-8", errors="replace"), len(raw_bytes), "unknown"


def _summarize_real_series(
    values: Sequence[float],
    *,
    max_preview_points: int = 16,
) -> dict[str, Any]:
  """Computes min/max/first/last/mean and downsampled preview for a real vector."""
  n = len(values)
  if n == 0:
    return {"point_count": 0}
  step = max(1, n // max(1, max_preview_points))
  preview = [values[i] for i in range(0, n, step)][:max_preview_points]
  return {
      "point_count": n,
      "min": min(values),
      "max": max(values),
      "first": values[0],
      "last": values[-1],
      "mean": sum(values) / float(n),
      "preview": preview,
  }


def _summarize_complex_series(
    values: Sequence[complex],
    *,
    max_preview_points: int = 16,
) -> dict[str, Any]:
  """Computes magnitude & dB summary for a complex AC sweep vector."""
  n = len(values)
  if n == 0:
    return {"point_count": 0}
  mags = [abs(v) for v in values]

  def _to_db(mag: float) -> float:
    return 20.0 * math.log10(max(mag, 1e-30))

  step = max(1, n // max(1, max_preview_points))
  preview_mag = [mags[i] for i in range(0, n, step)][:max_preview_points]
  return {
      "point_count": n,
      "min_mag": min(mags),
      "max_mag": max(mags),
      "first_mag_db": round(_to_db(mags[0]), 4),
      "last_mag_db": round(_to_db(mags[-1]), 4),
      "preview_mag": preview_mag,
  }


def parse_ltspice_raw(
    raw_path: str,
    *,
    max_preview_points: int = 16,
) -> dict[str, Any]:
  """Parses an LTspice `.raw` file (ASCII or Binary, UTF-8 or UTF-16LE)."""
  path = pathlib.Path(raw_path).expanduser().resolve()
  if not path.is_file():
    return {
        "status": "error",
        "error": f"LTspice .raw file not found: {path}",
        "path": str(path),
    }

  raw_bytes = path.read_bytes()
  header_text, data_offset, data_mode = _decode_raw_header_bytes(raw_bytes)
  meta: dict[str, str] = {}
  variables: list[dict[str, Any]] = []
  in_vars = False

  for raw_line in header_text.splitlines():
    line = raw_line.strip()
    if not line:
      continue
    if line.lower().startswith("variables:"):
      in_vars = True
      continue
    if in_vars:
      parts = line.split()
      if len(parts) >= 3 and parts[0].isdigit():
        variables.append({
            "index": int(parts[0]),
            "name": parts[1],
            "type": parts[2],
        })
      continue
    if ":" in line:
      k, v = line.split(":", 1)
      meta[k.strip()] = v.strip()

  n_vars = int(meta.get("No. Variables") or len(variables) or 0)
  n_points = int(meta.get("No. Points") or 0)
  flags_str = meta.get("Flags", "").lower()
  is_complex = "complex" in flags_str
  is_double = "double" in flags_str

  summaries: dict[str, dict[str, Any]] = {}
  parsed_points = 0

  if n_vars > 0 and n_points > 0 and data_mode == "ascii":
    data_text = raw_bytes[data_offset:].decode("utf-8", errors="replace")
    if is_complex:
      c_cols: list[list[complex]] = [[] for _ in range(n_vars)]
      cur_vals: list[complex] = []
      for raw_line in data_text.splitlines():
        line = raw_line.strip()
        if not line:
          continue
        tokens = line.split()
        val_tok = tokens[-1]
        if "," in val_tok:
          re_s, im_s = val_tok.split(",", 1)
          try:
            cur_vals.append(complex(float(re_s), float(im_s)))
          except ValueError:
            continue
        else:
          try:
            cur_vals.append(complex(float(val_tok), 0.0))
          except ValueError:
            continue
        if len(cur_vals) == n_vars:
          for vi in range(n_vars):
            c_cols[vi].append(cur_vals[vi])
          cur_vals = []
      parsed_points = len(c_cols[0]) if c_cols else 0
      for vi, var in enumerate(variables[:n_vars]):
        summaries[var["name"]] = {
            "type": var["type"],
            **_summarize_complex_series(
                c_cols[vi], max_preview_points=max_preview_points
            ),
        }
    else:
      r_cols: list[list[float]] = [[] for _ in range(n_vars)]
      cur_r: list[float] = []
      for raw_line in data_text.splitlines():
        line = raw_line.strip()
        if not line:
          continue
        tokens = line.split()
        try:
          val = float(tokens[-1])
        except ValueError:
          continue
        cur_r.append(val)
        if len(cur_r) == n_vars:
          for vi in range(n_vars):
            r_cols[vi].append(cur_r[vi])
          cur_r = []
      parsed_points = len(r_cols[0]) if r_cols else 0
      for vi, var in enumerate(variables[:n_vars]):
        summaries[var["name"]] = {
            "type": var["type"],
            **_summarize_real_series(
                r_cols[vi], max_preview_points=max_preview_points
            ),
        }
  elif n_vars > 0 and n_points > 0 and data_mode == "binary":
    payload = raw_bytes[data_offset:]
    if is_complex:
      # Complex binary records: each variable is 2 float64s (16 bytes).
      rec_fmt = "<" + ("dd" * n_vars)
      rec_size = struct.calcsize(rec_fmt)
      c_cols = [[] for _ in range(n_vars)]
      avail = min(n_points, len(payload) // rec_size) if rec_size > 0 else 0
      for pt in range(avail):
        unpacked = struct.unpack_from(rec_fmt, payload, pt * rec_size)
        for vi in range(n_vars):
          c_cols[vi].append(complex(unpacked[2 * vi], unpacked[2 * vi + 1]))
      parsed_points = avail
      for vi, var in enumerate(variables[:n_vars]):
        summaries[var["name"]] = {
            "type": var["type"],
            **_summarize_complex_series(
                c_cols[vi], max_preview_points=max_preview_points
            ),
        }
    else:
      # Real binary records: var 0 (time/x-axis) is float64; vars 1..N-1 are
      # float64 if `double` flag is set else float32.
      tail_fmt = ("d" if is_double else "f") * (n_vars - 1)
      rec_fmt = "<d" + tail_fmt
      rec_size = struct.calcsize(rec_fmt)
      r_cols = [[] for _ in range(n_vars)]
      avail = min(n_points, len(payload) // rec_size) if rec_size > 0 else 0
      for pt in range(avail):
        unpacked = struct.unpack_from(rec_fmt, payload, pt * rec_size)
        for vi in range(n_vars):
          # LTspice encodes negative time steps with sign flips on compressed
          # waveforms; preserve absolute time for var 0 only when needed.
          r_cols[vi].append(float(unpacked[vi]))
      parsed_points = avail
      for vi, var in enumerate(variables[:n_vars]):
        summaries[var["name"]] = {
            "type": var["type"],
            **_summarize_real_series(
                r_cols[vi], max_preview_points=max_preview_points
            ),
        }

  return {
      "status": "ok",
      "path": str(path),
      "size_bytes": len(raw_bytes),
      "data_mode": data_mode,
      "title": meta.get("Title", ""),
      "date": meta.get("Date", ""),
      "plotname": meta.get("Plotname", ""),
      "flags": meta.get("Flags", ""),
      "is_complex": is_complex,
      "num_variables": n_vars,
      "declared_points": n_points,
      "parsed_points": parsed_points,
      "variables": variables,
      "waveforms": summaries,
  }


def _uplink_connected_hosts(uplink_state: Mapping[str, Any]) -> list[str]:
  """Returns non-empty connected Windows hostnames from an Uplink v2 state."""
  return [
      str(host).strip()
      for host in uplink_state.get("connected_hosts") or ()
      if str(host).strip()
  ]


def _uplink_supports_remote_python(
    uplink_state: Mapping[str, Any] | None,
    windows_host: str,
) -> bool:
  """Returns True when an active Uplink v2 client can run Python on host."""
  if not isinstance(uplink_state, Mapping) or not uplink_state.get(
      "client_connected"
  ):
    return False
  cfg_host = str(windows_host or "").strip()
  if not cfg_host:
    return False
  client_info = uplink_state.get("client_info")
  if not isinstance(client_info, Mapping):
    return False
  cinfo_host = str(client_info.get("windows_host") or "").strip()
  if not cinfo_host or not gemcad_uplink.windows_hosts_match(
      cfg_host, cinfo_host
  ):
    return False
  supports_py = bool(client_info.get("supports_run_python", False))
  supports_ps = bool(client_info.get("supports_run_powershell", False))
  return supports_py or supports_ps


def _check_windows_bridge_ready(
    cfg: windows_bootstrap.GemCadConfig,
) -> tuple[bool, str]:
  """Returns `(ready, reason)` for executing Python on the paired Windows host."""
  if cfg.is_local_windows:
    return True, "local_windows"
  if not cfg.windows_host:
    return False, "unconfigured_windows_host"
  uplink_state = gemcad_uplink.get_active_uplink_state(
      require_connected_client=True, verify_http=True
  )
  if uplink_state is not None:
    if _uplink_supports_remote_python(uplink_state, cfg.windows_host):
      return True, "uplink_v2_ready"
    # In multi-host broker sessions, `client_info` reflects only the currently
    # selected host. When `cfg.windows_host` is connected under a different
    # active selection, switch the broker host and re-check its capabilities.
    client_info = uplink_state.get("client_info")
    cinfo_host = (
        str(client_info.get("windows_host") or "").strip()
        if isinstance(client_info, Mapping)
        else ""
    )
    already_selected = bool(
        cinfo_host
        and gemcad_uplink.windows_hosts_match(cfg.windows_host, cinfo_host)
    )
    if not already_selected and any(
        gemcad_uplink.windows_hosts_match(cfg.windows_host, host)
        for host in _uplink_connected_hosts(uplink_state)
    ):
      if gemcad_uplink.select_broker_windows_host(cfg.windows_host):
        refreshed_state = gemcad_uplink.get_active_uplink_state(
            require_connected_client=True, verify_http=True
        )
        if _uplink_supports_remote_python(refreshed_state, cfg.windows_host):
          return True, "uplink_v2_ready"
    # Fail closed while Uplink v2 is active: `_run_remote_powershell_python`
    # routes through the active Uplink v2 broker (I-100) rather than outbound
    # SSH, so falling back to `ssh_control_socket` would hit the wrong host.
    return False, "needs_ssh_reconnect"
  sock = os.path.expanduser(cfg.ssh_control_socket or "")
  if not sock or not os.path.exists(sock):
    return False, "needs_ssh_reconnect"
  return True, "ssh_control_socket_ready"


def _run_windows_python(
    cfg: windows_bootstrap.GemCadConfig,
    python_code: str,
    *,
    timeout_s: float = 45.0,
) -> dict[str, Any]:
  """Executes `python_code` on Windows via local, Uplink v2, or SSH helper."""
  ready, reason = _check_windows_bridge_ready(cfg)
  if not ready:
    return {
        "returncode": -1,
        "stdout": "",
        "stderr": reason,
        "bridge_status": reason,
    }
  if reason == "uplink_v2_ready" and cfg.windows_host:
    if not gemcad_uplink.select_broker_windows_host(cfg.windows_host):
      return {
          "returncode": -1,
          "stdout": "",
          "stderr": (
              "Failed to select Windows host"
              f" {cfg.windows_host!r} on the active Uplink v2 broker."
          ),
          "bridge_status": "uplink_host_selection_failed",
      }
  return windows_bootstrap._run_remote_powershell_python(  # pylint: disable=protected-access
      cfg,
      python_code,
      timeout_s=timeout_s,
  )


def _bridge_not_ready_response(
    cfg: windows_bootstrap.GemCadConfig,
    reason: str,
    **extra: Any,
) -> dict[str, Any]:
  """Builds a `needs_ssh_reconnect` or `needs_setup` bridge error payload."""
  return {
      "status": (
          "needs_ssh_reconnect"
          if reason == "needs_ssh_reconnect"
          else "needs_setup"
      ),
      "adapter": ADAPTER_NAME,
      "strict_real_solve": STRICT_REAL_SOLVE,
      "windows_host": cfg.windows_host,
      "reason": reason,
      **extra,
  }


def _parse_remote_stdout_json(
    res: Mapping[str, Any],
    source_label: str,
    *,
    empty_error: str,
    **error_fields: Any,
) -> tuple[bool, dict[str, Any]]:
  """Parses the last non-empty JSON line from remote runner `stdout`.

  Args:
    res: Remote runner output dict containing `stdout`.
    source_label: Short label identifying the remote runner in error messages.
    empty_error: Error message used when `stdout` has no non-empty lines.
    **error_fields: Optional metadata fields merged into error payloads.

  Returns:
    `(True, parsed_dict)` when the final non-empty `stdout` line is a JSON
    object, or `(False, error_payload)` on empty, invalid, or non-object output.
  """
  stdout_lines = [
      ln.strip() for ln in (res.get("stdout") or "").splitlines() if ln.strip()
  ]
  if not stdout_lines:
    return False, {"status": "error", **error_fields, "error": empty_error}
  try:
    parsed = json.loads(stdout_lines[-1])
  except ValueError as err:
    return False, {
        "status": "error",
        **error_fields,
        "error": f"Invalid JSON from {source_label}: {err}",
    }
  if not isinstance(parsed, dict):
    return False, {
        "status": "error",
        **error_fields,
        "error": (
            f"Expected JSON object from {source_label}, got"
            f" {type(parsed).__name__}."
        ),
    }
  return True, parsed


_WIN32_PROCESS_ENUM_SNIPPET = script_loader.load_script_source(
    "win32_process_enum.py",
    subdir="remote_scripts",
    anchor_file=__file__,
)

_WIN32_PRIVATE_ACL_PREAMBLE = script_loader.load_script_source(
    "win32_private_acl_preamble.py",
    subdir="remote_scripts",
    anchor_file=__file__,
)

_LICENSE_PREFLIGHT_PREAMBLE = re.sub(
    r'^\s*r?"""[\s\S]*?"""\s*',
    "",
    license_preflight.get_license_preflight_preamble_source(),
    count=1,
)

_WIN32_DETACHED_X2_PREAMBLE = script_loader.render_python_script(
    "altium_detached_x2_spawn.py",
    subdir="remote_scripts",
    anchor_file=__file__,
    entrypoint="",
    preamble_sources=(
        _WIN32_PROCESS_ENUM_SNIPPET,
        _WIN32_PRIVATE_ACL_PREAMBLE,
        _LICENSE_PREFLIGHT_PREAMBLE,
    ),
)

_WINDOWS_PROBE_SCRIPT = script_loader.render_python_script(
    "altium_windows_probe.py",
    subdir="remote_scripts",
    anchor_file=__file__,
    preamble_sources=(_WIN32_PROCESS_ENUM_SNIPPET,),
)

_WIN32_ALTIUM_COLLECT_ARTIFACTS_SNIPPET = script_loader.load_script_source(
    "altium_collect_artifacts.py",
    subdir="remote_scripts",
    anchor_file=__file__,
)

_WIN32_ALTIUM_POLL_PREAMBLE = script_loader.render_python_script(
    "altium_poll_job.py",
    subdir="remote_scripts",
    anchor_file=__file__,
    entrypoint="",
    preamble_sources=(
        _WIN32_PROCESS_ENUM_SNIPPET,
        _WIN32_ALTIUM_COLLECT_ARTIFACTS_SNIPPET,
    ),
)

_DEFAULT_ALTIUM_STARTUP_STALL_S = 45.0
_ALTIUM_POLL_RETRY_TIMEOUT_S = 15.0


def _collect_blocking_dialogs_from_processes(
    processes: Sequence[Any],
) -> list[dict[str, Any]]:
  """Flattens unique Win32 modal/blocking dialog records from process dicts."""
  dialogs: list[dict[str, Any]] = []
  seen: set[tuple[Any, Any, str]] = set()
  for proc_rec in processes or ():
    if not isinstance(proc_rec, Mapping):
      continue
    for dlg in proc_rec.get("BlockingDialogs") or ():
      if not isinstance(dlg, Mapping):
        continue
      key = (dlg.get("pid"), dlg.get("hwnd"), str(dlg.get("title") or ""))
      if key in seen:
        continue
      seen.add(key)
      dialogs.append(dict(dlg))
  return dialogs


def _finalize_altium_export_result(
    remote_out: dict[str, Any],
    *,
    local_output_dir: str = "",
    max_pull_bytes: int = MAX_PULLED_ARTIFACT_ARCHIVE_BYTES,
) -> dict[str, Any]:
  """Unpacks pulled remote artifacts and normalizes early-exit diagnostics."""
  pulled_b64 = str(remote_out.pop("pulled_artifacts_zip_b64", "") or "")
  pulled_skipped = remote_out.pop("pulled_artifacts_skipped", None)
  if isinstance(pulled_skipped, list) and pulled_skipped:
    remote_out["artifacts_pull_skipped"] = pulled_skipped
  if pulled_b64 and local_output_dir.strip():
    out_root = pathlib.Path(local_output_dir).expanduser().resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    local_artifacts: list[dict[str, Any]] = []
    try:
      raw_zip = base64.b64decode(pulled_b64.encode("ascii"))
      total_unpacked = 0
      with zipfile.ZipFile(io.BytesIO(raw_zip), "r") as zf:
        for member in zf.infolist():
          if member.is_dir():
            continue
          rel_norm = member.filename.replace("\\", "/").lstrip("/")
          if not rel_norm or ".." in pathlib.PurePosixPath(rel_norm).parts:
            continue
          dest_p = (out_root / rel_norm).resolve()
          if not dest_p.is_relative_to(out_root):
            continue
          if total_unpacked + max(0, int(member.file_size)) > (
              max_pull_bytes * 4
          ):
            remote_out.setdefault("artifacts_pull_skipped", []).append({
                "relative_path": rel_norm,
                "size_bytes": int(member.file_size),
                "reason": "unpacked_size_limit",
            })
            continue
          dest_p.parent.mkdir(parents=True, exist_ok=True)
          h_obj = hashlib.sha256()
          size_written = 0
          with zf.open(member, "r") as src_f, open(dest_p, "wb") as dst_f:
            while True:
              chunk = src_f.read(65536)
              if not chunk:
                break
              if total_unpacked + size_written + len(chunk) > (
                  max_pull_bytes * 4
              ):
                raise ValueError("Pulled artifact unpacked byte limit exceeded")
              dst_f.write(chunk)
              h_obj.update(chunk)
              size_written += len(chunk)
          total_unpacked += size_written
          local_artifacts.append({
              "path": str(dest_p),
              "relative_path": rel_norm,
              "filename": dest_p.name,
              "size_bytes": size_written,
              "sha256": h_obj.hexdigest(),
          })
      remote_out["local_output_dir"] = str(out_root)
      remote_out["local_artifacts"] = local_artifacts
      remote_out["artifacts_pulled_to_output_dir"] = bool(local_artifacts)
    except (OSError, ValueError, zipfile.BadZipFile) as pull_err:
      remote_out["artifacts_pull_error"] = str(pull_err)

  if remote_out.get("error_code") == "altium_process_exited_without_sentinel":
    remote_out["ok"] = False
    started = bool(remote_out.get("started_detected"))
    tails = remote_out.get("artifact_log_tails")
    if isinstance(tails, dict) and tails:
      err_txt = str(remote_out.get("error") or "")
      if "Output:" not in err_txt:
        first_name, first_tail = next(iter(tails.items()))
        snippet = str(first_tail).strip()[-240:]
        if snippet:
          remote_out["error"] = f"{err_txt} ({first_name}: {snippet})".strip()
    if not remote_out.get("remediation") or (
        started
        and "Verify DelphiScript syntax/entry" in str(
            remote_out.get("remediation") or ""
        )
    ):
      if started:
        remote_out["remediation"] = (
            "Altium X2.EXE started executing the DelphiScript"
            " (started_detected=True) and exited mid-run before writing"
            f" {_COMPLETION_SENTINEL_FILENAME}. Inspect partial"
            " `local_artifacts` / `artifacts` and `artifact_log_tails`,"
            " isolate any failing OutJob or export step into smaller batches,"
            " and re-run."
        )
      else:
        remote_out["remediation"] = (
            "Verify DelphiScript syntax/entry procedure name and Altium"
            " license state, then re-run."
        )
  if remote_out.get("status") in ("error", "timeout"):
    remote_out["ok"] = False
  if (
      remote_out.get("status") == "timeout"
      and not remote_out.get("poll_timed_out")
      and not remote_out.get("remediation")
  ):
    started = bool(remote_out.get("started_detected"))
    has_artifacts = bool(
        remote_out.get("local_artifacts")
        or remote_out.get("artifacts")
        or remote_out.get("artifact_log_tails")
    )
    if started:
      art_note = ""
      if has_artifacts:
        art_note = (
            " Partial artifacts/logs were collected (`local_artifacts` /"
            " `artifact_log_tails`)."
        )
      remote_out["remediation"] = (
          "Altium X2.EXE started running the DelphiScript"
          " (started_detected=True) before timing out (common for large PCB"
          " polygon rebuilds, Batch DRC, or 3D STEP exports)."
          f"{art_note} Increase `timeout_s` (for example `timeout_s=600`) or"
          " split heavy operations (polygon repour, DRC, STEP/Gerber export)"
          " into separate calls."
      )
    else:
      remote_out["remediation"] = (
          "Altium X2.EXE did not report starting the DelphiScript before"
          " timing out (may still be launching, loading libraries, checking out"
          " a license, or waiting on a dialog). Inspect"
          " `active_altium_sessions` via"
          " `altium_session_info`, dismiss any startup/"
          "license dialog, or retry with a higher `timeout_s`."
      )
  elif remote_out.get(
      "error_code"
  ) == "altium_delphiscript_error" and not remote_out.get("remediation"):
    remote_out["remediation"] = (
        "Inspect `sentinel_data` and `artifact_log_tails` for the failing"
        " DelphiScript statement or API call, verify project/board state, and"
        " re-run."
    )
  blocking_dialogs = _collect_blocking_dialogs_from_processes(
      remote_out.get("active_altium_sessions") or ()
  )
  if blocking_dialogs:
    remote_out["blocking_dialogs"] = blocking_dialogs
    dlg_titles = ", ".join(
        repr(str(d.get("title") or d.get("class_name") or "#32770"))
        for d in blocking_dialogs[:4]
    )
    dlg_hint = (
        f" Blocking Win32 modal dialog(s) detected on X2.EXE: {dlg_titles}."
        " Ask the user to dismiss the modal dialog in Altium Designer before"
        " retrying."
    )
    if remote_out.get("status") in (
        "timeout",
        "session_busy",
        "error",
        "in_progress",
    ):
      cur_rem = str(remote_out.get("remediation") or "").strip()
      if "Blocking Win32 modal dialog" not in cur_rem:
        remote_out["remediation"] = f"{cur_rem}{dlg_hint}".strip()
  return remote_out


class _AltiumSession:
  """Per-conversation Altium Designer + LTspice stateful tool session."""

  def __init__(
      self,
      *,
      conversation_id: str,
      scratch_dir: str,
      config_loader: Callable[[], windows_bootstrap.GemCadConfig],
      windows_runner: Callable[..., dict[str, Any]] = _run_windows_python,
      local_ltspice_discoverer: Callable[[], dict[str, Any]] = (
          discover_local_ltspice
      ),
      probe_cache_ttl_s: float = DEFAULT_WINDOWS_PROBE_CACHE_TTL_S,
  ) -> None:
    self.conversation_id = conversation_id
    self.scratch_dir = scratch_dir
    os.makedirs(self.scratch_dir, exist_ok=True)
    self._config_loader = config_loader
    self._windows_runner = windows_runner
    self._local_ltspice_discoverer = local_ltspice_discoverer
    self._probe_cache_ttl_s = max(0.0, float(probe_cache_ttl_s))
    self._probe_cache: (
        tuple[tuple[str, bool, str, str], float, dict[str, Any]] | None
    ) = None
    self.last_project_path = ""
    self.last_ltspice_sim = ""

  def _probe_windows_altium(
      self, probe_remote: bool, *, force_refresh: bool = False
  ) -> dict[str, Any]:
    """Probes local or remote Windows host for Altium Designer & LTspice."""
    cfg = self._config_loader()
    if not probe_remote:
      return {
          "probed": False,
          "windows_host": cfg.windows_host,
          "is_local_windows": cfg.is_local_windows,
      }
    ready, reason = _check_windows_bridge_ready(cfg)
    if not ready:
      self._probe_cache = None
      return {
          "probed": False,
          "bridge_status": reason,
          "windows_host": cfg.windows_host,
          "is_local_windows": cfg.is_local_windows,
      }
    cache_key = (
        cfg.windows_host,
        cfg.is_local_windows,
        os.path.expanduser(cfg.ssh_control_socket or ""),
        reason,
    )
    now = time.monotonic()
    if (
        not force_refresh
        and self._probe_cache_ttl_s > 0.0
        and self._probe_cache is not None
    ):
      cached_key, cached_at, cached_data = self._probe_cache
      if (
          cached_key == cache_key
          and (now - cached_at) < self._probe_cache_ttl_s
      ):
        return dict(cached_data)

    res = self._windows_runner(cfg, _WINDOWS_PROBE_SCRIPT, timeout_s=30.0)
    if res.get("returncode") != 0:
      return {
          "probed": False,
          "bridge_status": res.get("bridge_status", "remote_probe_failed"),
          "returncode": res.get("returncode"),
          "stderr": (res.get("stderr") or "").strip()[:500],
          "windows_host": cfg.windows_host,
      }
    stdout_lines = [
        ln.strip()
        for ln in (res.get("stdout") or "").splitlines()
        if ln.strip()
    ]
    if not stdout_lines:
      return {
          "probed": False,
          "bridge_status": "empty_probe_output",
          "windows_host": cfg.windows_host,
      }
    try:
      data = json.loads(stdout_lines[-1])
    except ValueError as err:
      return {
          "probed": False,
          "bridge_status": f"invalid_probe_json:{err}",
          "windows_host": cfg.windows_host,
      }
    data["probed"] = True
    data["bridge_status"] = "connected"
    data["windows_host"] = cfg.windows_host or "localhost"
    if self._probe_cache_ttl_s > 0.0:
      self._probe_cache = (cache_key, time.monotonic(), dict(data))
    return data

  def altium_session_info(
      self,
      probe_remote: bool = True,
      force_refresh: bool = False,
  ) -> dict[str, Any]:
    """Inspects Altium Designer (`X2.EXE`), LTspice, and active sessions.

    Probes the local host and (when paired) the Windows workstation for Altium
    Designer (`X2.EXE`), LTspice (`LTspice.exe` / `XVIIx64.exe` / Wine /
    native Linux), and currently running Altium/LTspice desktop sessions.

    Args:
      probe_remote: If True (default), probes the paired Windows workstation
        over the GemCAD SSH bridge when configured.
      force_refresh: If True, bypasses the per-session Windows probe cache.

    Returns:
      Structured session, installation, and active-process metadata dictionary.
    """
    cfg = self._config_loader()
    local_ltspice = self._local_ltspice_discoverer()
    win_probe = self._probe_windows_altium(
        probe_remote=probe_remote, force_refresh=force_refresh
    )

    active_procs = win_probe.get("active_processes") or []
    active_altium = [
        p
        for p in active_procs
        if str(p.get("ProcessName") or "").lower() == "x2"
    ]
    active_ltspice = [
        p
        for p in active_procs
        if str(p.get("ProcessName") or "").lower()
        in ("ltspice", "xviix64", "xviix86")
    ]

    status = "ok"
    if (
        probe_remote
        and cfg.windows_host
        and not cfg.is_local_windows
        and win_probe.get("bridge_status") == "needs_ssh_reconnect"
    ):
      status = "needs_ssh_reconnect"

    return {
        "status": status,
        "adapter": ADAPTER_NAME,
        "conversation_id": self.conversation_id,
        "scratch_dir": self.scratch_dir,
        "last_project_path": self.last_project_path,
        "last_ltspice_sim": self.last_ltspice_sim,
        "strict_real_solve": STRICT_REAL_SOLVE,
        "windows_host": cfg.windows_host,
        "is_local_windows": cfg.is_local_windows,
        "altium_installation": {
            "installed": bool(win_probe.get("altium_installed", False)),
            "primary_exe": str(win_probe.get("altium_primary_exe") or ""),
            "executables": list(win_probe.get("altium_executables") or ()),
            "windows_probe_status": str(
                win_probe.get("bridge_status")
                or ("not_probed" if not probe_remote else "unknown")
            ),
        },
        "active_altium_sessions": active_altium,
        "blocking_dialogs": _collect_blocking_dialogs_from_processes(
            active_altium
        ),
        "active_ltspice_sessions": active_ltspice,
        "live_dispatcher": dict(win_probe.get("live_dispatcher") or {}),
        "headless_converter": discover_altium_to_kicad_converter(),
        "ltspice_installation": {
            "local": local_ltspice,
            "windows_installed": bool(
                win_probe.get("ltspice_installed", False)
            ),
            "windows_primary_exe": str(
                win_probe.get("ltspice_primary_exe") or ""
            ),
            "any_available": bool(
                local_ltspice.get("available")
                or win_probe.get("ltspice_installed")
            ),
        },
        **(
            {
                "reconnect_hint": (
                    "Run `gemcad-connect` in Windows PowerShell/CMD to"
                    f" reconnect `{cfg.windows_host}` for live Altium Designer"
                    " (`X2.EXE`) inspection and export."
                )
            }
            if status == "needs_ssh_reconnect"
            else {}
        ),
    }

  def altium_entitlement_audit(
      self,
      project_path: str = "",
      probe_remote: bool = True,
      force_refresh: bool = False,
  ) -> dict[str, Any]:
    """Audits Altium license availability, project guards, and LTspice binaries.

    Checks local/remote Altium Designer licensing indicators, inspects read-only
    permissions and Altium lock/VCS markers on `project_path`, and verifies
    whether a real LTspice solver binary is available locally or on Windows.

    Args:
      project_path: Optional path to an Altium `.PrjPcb` / `.LibPkg` file or
        project folder to audit for read-only permissions, `.lck`/`~` lock
        files, and VCS guards.
      probe_remote: If True (default), probes the paired Windows workstation for
        Altium installation and `.alf`/license server configuration.
      force_refresh: If True, bypasses the per-session Windows probe cache.

    Returns:
      Structured entitlement, read-only guard, and LTspice readiness audit.
    """
    cfg = self._config_loader()
    local_ltspice = self._local_ltspice_discoverer()
    win_probe = self._probe_windows_altium(
        probe_remote=probe_remote, force_refresh=force_refresh
    )
    guards = inspect_project_read_only_guards(project_path)
    managed_env = inspect_managed_environment(project_path)

    lic_env = dict(win_probe.get("license_env") or {})
    for env_k in ("ALTIUM_LICENSE_SERVER", "AD_LICENSE_SERVER"):
      if not lic_env.get(env_k) and os.environ.get(env_k):
        lic_env[env_k] = os.environ[env_k]
    lic_files = list(win_probe.get("license_files") or ())
    has_license_signal = bool(
        any(str(v).strip() for v in lic_env.values()) or lic_files
    )

    return {
        "status": "ok",
        "adapter": ADAPTER_NAME,
        "strict_real_solve": STRICT_REAL_SOLVE,
        "altium_license": {
            "altium_installed_on_windows": bool(
                win_probe.get("altium_installed", False)
            ),
            "windows_probe_status": str(
                win_probe.get("bridge_status") or "not_probed"
            ),
            "license_env_vars": lic_env,
            "standalone_alf_files": lic_files,
            "license_configured_signal": has_license_signal,
            "license_service": (
                "Corporate Altium Designer license portal (team-scoped"
                " on-demand / private license server)"
            ),
        },
        "project_guards": guards,
        "managed_environment": managed_env,
        "ltspice_availability": {
            "license_required": False,
            "local": local_ltspice,
            "windows_installed": bool(
                win_probe.get("ltspice_installed", False)
            ),
            "windows_primary_exe": str(
                win_probe.get("ltspice_primary_exe") or ""
            ),
            "ready_now": bool(
                local_ltspice.get("available")
                or win_probe.get("ltspice_installed")
            ),
        },
        "provisioning_guidance": {
            "altium_designer": (
                "IT support ticket / docs.local ECAD onboarding;"
                " connect Windows workstation via `gemcad-connect`."
            ),
            "ltspice": (
                "Freeware from Analog Devices (no license required). Install"
                " LTspice on Windows Cloudtop or under Wine on Linux, or set"
                " GEMCAD_LTSPICE_BIN."
            ),
            "windows_host": cfg.windows_host,
        },
    }

  def altium_inspect_project_and_bom(
      self,
      project_path: str,
      include_existing_exports: bool = True,
      max_bom_rows: int = 200,
      headless_convert_to_kicad: bool = False,
      allow_blaze_converter: bool = False,
  ) -> dict[str, Any]:
    """Parses an Altium `.PrjPcb` project locally and inspects existing exports.

    Reads the INI-format `.PrjPcb` file (documents, variants, parameters,
    `.SchDoc`/`.PcbDoc`/`.OutJob` inventory), inspects read-only managed
    library / PLM / Altium 365 signals (`.DbLib`/`.SVNDbLib` with credential
    redaction), optionally scans existing BOM/netlist/STEP/Gerber/IPC-2581/PDF
    exports, and optionally runs headless Altium-to-KiCad conversion for
    zero-license Linux inspection in GemCAD Viewport / `gemcad_query_model_db`.

    Args:
      project_path: Local path to an Altium `.PrjPcb` file or a directory
        containing an Altium project.
      include_existing_exports: If True (default), scans for and parses existing
        BOM CSVs, netlists, STEP models, Gerbers, IPC-2581, and PDFs.
      max_bom_rows: Maximum BOM rows to include per discovered BOM CSV file.
      headless_convert_to_kicad: If True, invokes headless Altium-to-KiCad
        conversion (prebuilt `convert_altium_project`, `kicad-cli pcb import`,
        or optional source-build converter) into the session scratch directory.
      allow_blaze_converter: If True alongside `headless_convert_to_kicad`,
        allows invoking a configured source-build converter command when no
        prebuilt binary or `kicad-cli` is available.

    Returns:
      Structured project manifest, document inventory, managed environment,
      guards, export scan, and optional headless KiCad conversion report.
    """
    target = pathlib.Path(project_path).expanduser().resolve()
    if not target.exists():
      return {
          "status": "error",
          "error": f"Path does not exist: {target}",
          "project_path": str(target),
      }

    prjpcb_file: pathlib.Path | None = None
    if target.is_file() and target.suffix.lower() in _ALTIUM_PROJECT_EXTS:
      prjpcb_file = target
      proj_dir = target.parent
    elif target.is_dir():
      proj_dir = target
      prjpcb_file = _find_project_entry_in_dir(target)
    else:
      proj_dir = target.parent

    if prjpcb_file is not None:
      parsed = parse_prjpcb_file(str(prjpcb_file))
      if parsed.get("status") != "ok":
        return parsed
      self.last_project_path = str(prjpcb_file)
    else:
      # Directory without a .PrjPcb: still inventory any .SchDoc / .PcbDoc files.
      schs = [
          str(p)
          for p in sorted(proj_dir.iterdir())
          if p.is_file() and p.suffix.lower() == ".schdoc"
      ]
      pcbs = [
          str(p)
          for p in sorted(proj_dir.iterdir())
          if p.is_file() and p.suffix.lower() == ".pcbdoc"
      ]
      parsed = {
          "status": "ok",
          "project_path": str(target),
          "project_dir": str(proj_dir),
          "project_name": proj_dir.name,
          "prjpcb_found": False,
          "design": {},
          "documents": [],
          "documents_by_kind": {
              "schematics": [
                  {"filename": pathlib.Path(p).name, "resolved_path": p}
                  for p in schs
              ],
              "pcbs": [
                  {"filename": pathlib.Path(p).name, "resolved_path": p}
                  for p in pcbs
              ],
              "outjobs": [],
              "libraries": [],
              "scripts": [],
              "other_documents": [],
          },
          "variants": [],
          "parameters": {},
          "output_groups": [],
          "summary": {
              "total_documents": len(schs) + len(pcbs),
              "schematic_count": len(schs),
              "pcb_count": len(pcbs),
              "outjob_count": 0,
              "library_count": 0,
              "script_count": 0,
              "variant_count": 0,
              "parameter_count": 0,
              "missing_documents_count": 0,
              "missing_documents": [],
          },
      }
      self.last_project_path = str(target)

    guards = inspect_project_read_only_guards(str(prjpcb_file or target))
    exports_report: dict[str, Any] = {
        "scanned": False,
        "bom_files": [],
        "netlist_files": [],
        "step_files": [],
        "gerber_files": [],
        "ipc2581_files": [],
        "pdf_files": [],
    }

    if include_existing_exports and proj_dir.is_dir():
      exports_report["scanned"] = True
      scan_dirs = [proj_dir]
      for sub in sorted(proj_dir.iterdir()):
        if sub.is_dir() and any(
            tok in sub.name.lower()
            for tok in ("project outputs", "output", "export", "bom", "gerber")
        ):
          scan_dirs.append(sub)

      seen_paths: set[str] = set()
      gerber_exts = {
          ".gbr",
          ".gtl",
          ".gbl",
          ".gtp",
          ".gbp",
          ".gto",
          ".gbo",
          ".gts",
          ".gbs",
          ".gko",
          ".gm1",
          ".drl",
          ".txt",
      }
      for sdir in scan_dirs:
        try:
          entries = sorted(sdir.iterdir())
        except OSError:
          continue
        for entry in entries:
          if not entry.is_file():
            continue
          ep_str = str(entry.resolve())
          if ep_str in seen_paths:
            continue
          seen_paths.add(ep_str)
          ext = entry.suffix.lower()
          low_name = entry.name.lower()
          if ext in (".csv", ".tsv") and (
              "bom" in low_name or "bill" in low_name or "parts" in low_name
          ):
            exports_report["bom_files"].append(
                parse_bom_csv(ep_str, max_rows=max_bom_rows)
            )
          elif ext in (".net", ".edf", ".ipc", ".cir"):
            exports_report["netlist_files"].append({
                "path": ep_str,
                "filename": entry.name,
                "size_bytes": entry.stat().st_size,
            })
          elif ext in (".step", ".stp"):
            exports_report["step_files"].append({
                "path": ep_str,
                "filename": entry.name,
                "size_bytes": entry.stat().st_size,
            })
          elif ext == ".xml" and ("ipc" in low_name or "2581" in low_name):
            exports_report["ipc2581_files"].append({
                "path": ep_str,
                "filename": entry.name,
                "size_bytes": entry.stat().st_size,
            })
          elif ext == ".pdf":
            exports_report["pdf_files"].append({
                "path": ep_str,
                "filename": entry.name,
                "size_bytes": entry.stat().st_size,
            })
          elif ext in gerber_exts and ext != ".txt":
            exports_report["gerber_files"].append({
                "path": ep_str,
                "filename": entry.name,
                "size_bytes": entry.stat().st_size,
            })

    parsed["project_guards"] = guards
    parsed["managed_environment"] = inspect_managed_environment(
        str(prjpcb_file or target), prjpcb_parsed=parsed
    )
    parsed["existing_exports"] = exports_report
    if headless_convert_to_kicad:
      conv_out = os.path.join(
          self.scratch_dir,
          "kicad_converted_"
          + (
              _SAFE_ID_RE.sub("_", str(parsed.get("project_name") or "altium"))[
                  :32
              ]
              or "altium"
          ),
      )
      parsed["headless_kicad_conversion"] = convert_altium_to_kicad_headless(
          str(prjpcb_file or target),
          conv_out,
          allow_blaze_fallback=allow_blaze_converter,
      )
    return parsed

  def _jobs_registry_dir(self) -> pathlib.Path:
    """Returns shared owner-only dir for disk-persisted Altium async jobs."""
    return (
        pathlib.Path(os.path.dirname(os.path.abspath(self.scratch_dir)))
        / "_altium_async_jobs"
    )

  @staticmethod
  def _safe_job_stem(job_id: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9._-]+", "_", str(job_id or "").strip())[:96]
    if not clean or clean in (".", ".."):
      return ""
    return clean

  def _persist_export_job(
      self, job_id: str, job_record: Mapping[str, Any]
  ) -> None:
    """Atomically persists an active Altium export job descriptor to disk."""
    stem = self._safe_job_stem(job_id)
    if not stem:
      return
    reg_dir = self._jobs_registry_dir()
    try:
      reg_dir.mkdir(parents=True, exist_ok=True)
      try:
        os.chmod(reg_dir, 0o700)
      except OSError:
        pass
      target = reg_dir / f"{stem}.json"
      tmp_f = reg_dir / f".{stem}.{os.getpid()}.{os.urandom(3).hex()}.tmp"
      tmp_f.write_text(
          json.dumps(dict(job_record), default=str), encoding="utf-8"
      )
      try:
        os.chmod(tmp_f, 0o600)
      except OSError:
        pass
      os.replace(tmp_f, target)
      cutoff = time.time() - 86400.0
      for old_p in reg_dir.glob("*.json"):
        try:
          if old_p != target and old_p.stat().st_mtime < cutoff:
            old_p.unlink()
        except OSError:
          pass
    except OSError:
      pass

  def _load_persisted_export_job(self, job_id: str) -> dict[str, Any] | None:
    """Loads a persisted Altium export job descriptor across MCP restarts."""
    stem = self._safe_job_stem(job_id)
    if not stem:
      return None
    target = self._jobs_registry_dir() / f"{stem}.json"
    if not target.is_file():
      return None
    try:
      data = json.loads(target.read_text(encoding="utf-8"))
      return data if isinstance(data, dict) else None
    except (OSError, ValueError):
      return None

  def _delete_persisted_export_job(self, job_id: str) -> None:
    """Removes a completed Altium export job descriptor from disk."""
    stem = self._safe_job_stem(job_id)
    if not stem:
      return
    target = self._jobs_registry_dir() / f"{stem}.json"
    try:
      if target.is_file():
        target.unlink()
    except OSError:
      pass

  @classmethod
  def _compute_altium_running_liveness(
      cls,
      *,
      remote_out: Mapping[str, Any],
      prev_sample: Mapping[str, Any] | None,
      now_epoch_s: float,
      allow_client_exit: bool,
      startup_stall_s: float = _DEFAULT_ALTIUM_STARTUP_STALL_S,
  ) -> tuple[dict[str, Any], dict[str, Any]]:
    """Computes cross-poll Altium CPU/I/O liveness and headless startup stall."""
    raw_act = remote_out.get("process_activity")
    act = raw_act if isinstance(raw_act, Mapping) else {}
    avail = bool(act.get("available"))
    cur_cpu = float(act.get("cpu_time_s") or 0.0)
    cur_io = int(act.get("io_total_bytes") or 0)
    proc_cnt = int(act.get("proc_tree_count") or 0)
    raw_arts = remote_out.get("artifacts")
    arts = raw_arts if isinstance(raw_arts, Sequence) else ()
    cur_art_count = len(arts)
    cur_art_bytes = sum(
        int(a.get("size_bytes") or 0) for a in arts if isinstance(a, Mapping)
    )
    elapsed_s = float(remote_out.get("elapsed_s") or 0.0)
    started_detected = bool(remote_out.get("started_detected"))

    cpu_delta_s = 0.0
    io_delta_bytes = 0
    poll_interval_s = 0.0
    last_active_epoch_s = now_epoch_s
    consecutive_zero_cpu_polls = 0
    made_progress = True

    if isinstance(prev_sample, Mapping) and prev_sample:
      prev_ts = float(prev_sample.get("sampled_epoch_s") or now_epoch_s)
      poll_interval_s = max(0.0, now_epoch_s - prev_ts)
      prev_last_act = float(prev_sample.get("last_active_epoch_s") or prev_ts)
      prev_art_bytes = int(prev_sample.get("artifact_total_bytes") or 0)
      prev_art_count = int(prev_sample.get("artifact_count") or 0)
      art_grew = (
          cur_art_bytes > prev_art_bytes or cur_art_count > prev_art_count
      )
      if avail and bool(prev_sample.get("available")):
        prev_cpu = float(prev_sample.get("cpu_time_s") or 0.0)
        prev_io = int(prev_sample.get("io_total_bytes") or 0)
        cpu_delta_s = max(0.0, cur_cpu - prev_cpu)
        io_delta_bytes = max(0, cur_io - prev_io)
        made_progress = bool(
            cpu_delta_s >= 0.05 or io_delta_bytes > 0 or art_grew
        )
        if made_progress:
          consecutive_zero_cpu_polls = 0
          last_active_epoch_s = now_epoch_s
        else:
          consecutive_zero_cpu_polls = (
              int(prev_sample.get("consecutive_zero_cpu_polls") or 0) + 1
          )
          last_active_epoch_s = prev_last_act
      else:
        made_progress = True
        last_active_epoch_s = now_epoch_s
    elif avail and cur_cpu < 0.05 and cur_art_count == 0:
      consecutive_zero_cpu_polls = 1

    idle_s = max(0.0, now_epoch_s - last_active_epoch_s) if avail else 0.0
    startup_stalled = bool(
        allow_client_exit
        and (not started_detected)
        and elapsed_s >= max(1.0, float(startup_stall_s))
        and avail
        and cpu_delta_s < 0.05
        and (
            consecutive_zero_cpu_polls >= 2
            or (consecutive_zero_cpu_polls >= 1 and idle_s >= 10.0)
            or (prev_sample is None and cur_cpu < 0.05)
        )
    )
    if startup_stalled:
      state = "startup_stalled"
    elif avail and (consecutive_zero_cpu_polls >= 3 and idle_s >= 45.0):
      state = "idle_suspected"
    elif avail:
      state = "computing"
    else:
      state = "unknown"

    process_working = bool(
        state == "computing"
        and (
            cpu_delta_s >= 0.05
            or io_delta_bytes > 0
            or prev_sample is None
            or idle_s < 15.0
        )
    )
    liveness_out: dict[str, Any] = {
        "state": state,
        "metrics_available": avail,
        "process_working": process_working,
        "poll_interval_s": round(poll_interval_s, 2),
        "cpu_time_s": round(cur_cpu, 3),
        "cpu_delta_s": round(cpu_delta_s, 3),
        "io_total_bytes": cur_io,
        "io_delta_bytes": io_delta_bytes,
        "proc_tree_count": proc_cnt,
        "idle_s": round(idle_s, 2),
        "consecutive_zero_cpu_polls": consecutive_zero_cpu_polls,
        "startup_stalled": startup_stalled,
    }
    if startup_stalled:
      liveness_out["advisory"] = (
          "Fresh headless Altium X2.EXE has not started the DelphiScript"
          f" (started_detected=False) after {elapsed_s:.0f}s and is parked at"
          f" {cpu_delta_s:.2f}s CPU delta — likely blocked by a Session-0"
          " DelphiScript compile-error or modal dialog. Cancel cleanly with"
          " `altium_run_script_and_export(action='cancel',"
          " cancel_job_id=...)` to inspect logs and fix the script instead of"
          " waiting for the full timeout."
      )
    elif state == "idle_suspected":
      liveness_out["advisory"] = (
          f"Altium X2.EXE showed zero CPU/I/O progress for {idle_s:.0f}s"
          " (process left untouched). It may be waiting on a modal dialog"
          " (e.g. Batch DRC / Save confirmation); cancel cleanly with"
          " `altium_run_script_and_export(action='cancel',"
          " cancel_job_id=...)` to harvest already-written artifacts."
      )
    next_sample: dict[str, Any] = {
        "sampled_epoch_s": round(now_epoch_s, 3),
        "last_active_epoch_s": round(last_active_epoch_s, 3),
        "available": avail,
        "cpu_time_s": round(cur_cpu, 4),
        "io_total_bytes": cur_io,
        "proc_tree_count": proc_cnt,
        "artifact_count": cur_art_count,
        "artifact_total_bytes": cur_art_bytes,
        "consecutive_zero_cpu_polls": consecutive_zero_cpu_polls,
    }
    return liveness_out, next_sample

  def _cancel_altium_export_job(
      self,
      *,
      job_id: str,
      collect_partial_artifacts: bool = True,
  ) -> dict[str, Any]:
    """Cancels an active Altium export job via exact `/PID` teardown."""
    active_jobs = getattr(self, "_active_export_jobs", None)
    if not isinstance(active_jobs, dict):
      active_jobs = {}
      self._active_export_jobs = active_jobs
    if job_id not in active_jobs:
      persisted = self._load_persisted_export_job(job_id)
      if persisted is not None:
        active_jobs[job_id] = persisted
    if job_id not in active_jobs:
      return {
          "status": "error",
          "ok": False,
          "adapter": ADAPTER_NAME,
          "error_code": "altium_job_not_found",
          "job_id": job_id,
          "error": (
              f"Altium export job {job_id!r} was not found or has already"
              " finished."
          ),
          "remediation": (
              "Re-run `altium_run_script_and_export(project_path=...)` to"
              " start a fresh export."
          ),
      }
    job = active_jobs[job_id]
    cfg = self._config_loader()
    ready, reason = _check_windows_bridge_ready(cfg)
    if not ready:
      return _bridge_not_ready_response(cfg, reason, job_id=job_id)
    cancel_cfg: dict[str, Any] = {
        "sandbox_dir": job["win_sandbox_dir"],
        "output_dir": job["win_output_dir"],
        "sentinel_path": job["win_sentinel_path"],
        "started_sentinel_path": job.get("win_started_sentinel_path", ""),
        "preexisting_x2_pids": job["preexisting_x2_pids"],
        "spawned_pid": job.get("spawned_pid"),
        "started_epoch": float(job.get("started_epoch") or 0.0),
        "collect_partial_artifacts": bool(collect_partial_artifacts),
        "pull_artifacts": bool(
            collect_partial_artifacts and job.get("pull_artifacts", False)
        ),
        "max_pull_bytes": MAX_PULLED_ARTIFACT_ARCHIVE_BYTES,
    }
    cancel_runner = script_loader.render_python_script(
        "altium_poll_job.py",
        config=cancel_cfg,
        subdir="remote_scripts",
        anchor_file=__file__,
        entrypoint="run_altium_cancel_job",
        preamble_sources=(
            _WIN32_PROCESS_ENUM_SNIPPET,
            _WIN32_ALTIUM_COLLECT_ARTIFACTS_SNIPPET,
        ),
    )

    def _make_cancel_timeout_resp(error_msg: str) -> dict[str, Any]:
      return {
          "status": "timeout",
          "ok": False,
          "error_code": "altium_poll_timeout",
          "error_category": "timeout",
          "poll_timed_out": True,
          "adapter": ADAPTER_NAME,
          "job_id": job_id,
          "error": error_msg,
          "remediation": (
              "Windows cancel command timed out before Altium responded."
              " Check `gemcad_status(adapter='altium', probe_workers=True)`"
              " and retry cancellation with"
              " `altium_run_script_and_export(action='cancel',"
              f" cancel_job_id={job_id!r})`."
          ),
      }

    try:
      res = self._windows_runner(cfg, cancel_runner, timeout_s=30.0)
    except subprocess.TimeoutExpired as err:
      return _make_cancel_timeout_resp(
          f"Altium cancel command timed out after {err.timeout}s."
      )
    has_stdout = bool((res.get("stdout") or "").strip())
    err_txt = (
        res.get("stderr") or ""
    ).strip() or "Failed to cancel Altium export job."
    if res.get("returncode") != 0 or not has_stdout:
      is_cancel_timeout = bool(res.get("timed_out")) or (
          "timed out" in err_txt.lower() or "timeout" in err_txt.lower()
      )
      if is_cancel_timeout:
        return _make_cancel_timeout_resp(err_txt)
      return {
          "status": "error",
          "ok": False,
          "adapter": ADAPTER_NAME,
          "job_id": job_id,
          "error": err_txt,
      }
    ok, remote_out = _parse_remote_stdout_json(
        res,
        "Altium cancel job",
        empty_error=err_txt,
        adapter=ADAPTER_NAME,
        job_id=job_id,
        ok=False,
    )
    if not ok:
      return remote_out
    spawned_was_running = bool(remote_out.get("spawned_pid_was_running"))
    terminated_pid = remote_out.get("terminated_spawned_pid")
    tk_rc = remote_out.get("taskkill_returncode")
    tk_timed_out = bool(remote_out.get("taskkill_timed_out"))
    tk_nonzero = tk_rc is not None and int(tk_rc) != 0
    termination_unconfirmed = spawned_was_running and (
        terminated_pid is None
        or tk_timed_out
        or tk_nonzero
        or not remote_out.get("termination_confirmed", True)
        or not remote_out.get("cancelled", True)
        or not remote_out.get("ok", True)
    )
    if termination_unconfirmed:
      spid_lbl = remote_out.get("spawned_pid") or job.get("spawned_pid")
      remote_out["status"] = "error"
      remote_out["ok"] = False
      remote_out["cancelled"] = False
      remote_out["termination_confirmed"] = False
      remote_out["user_requested_cancel"] = True
      remote_out["error_code"] = (
          "altium_cancel_timeout" if tk_timed_out else "altium_cancel_failed"
      )
      if not remote_out.get("error"):
        if tk_timed_out:
          remote_out["error"] = (
              f"Timed out terminating running Altium PID {spid_lbl}; job"
              f" {job_id!r} was kept active so you can poll or retry cancel."
          )
        elif tk_nonzero:
          remote_out["error"] = (
              f"taskkill for running Altium PID {spid_lbl} returned non-zero"
              f" exit code {tk_rc}; job {job_id!r} was kept active so you can"
              " poll or retry cancel."
          )
        else:
          remote_out["error"] = (
              f"Could not confirm termination of running Altium PID {spid_lbl};"
              f" job {job_id!r} was kept active so you can poll or retry"
              " cancel."
          )
      remote_out["remediation"] = (
          f"Altium PID {spid_lbl} may still be running and job {job_id!r}"
          " remains tracked. Poll with"
          f" `altium_run_script_and_export(job_id={job_id!r})` or retry"
          " cancellation with `altium_run_script_and_export(action='cancel',"
          f" cancel_job_id={job_id!r})`."
      )
    else:
      active_jobs.pop(job_id, None)
      self._delete_persisted_export_job(job_id)
      remote_out["status"] = "cancelled"
      remote_out["ok"] = True
      remote_out["cancelled"] = True
      remote_out["termination_confirmed"] = True
      remote_out["user_requested_cancel"] = True
    remote_out["adapter"] = ADAPTER_NAME
    remote_out["strict_real_solve"] = STRICT_REAL_SOLVE
    remote_out["job_id"] = job_id
    remote_out["export_formats"] = job["valid_fmts"]
    remote_out["local_delphiscript_path"] = str(job["pas_local"])
    remote_out["local_prjscr_path"] = str(job["prjscr_local"])
    _finalize_altium_export_result(
        remote_out,
        local_output_dir=str(job.get("local_output_dir") or ""),
    )
    return remote_out

  def _poll_altium_export_job(
      self,
      *,
      job_id: str,
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Polls an in-progress Windows Altium export job without interrupting X2."""
    active_jobs = getattr(self, "_active_export_jobs", None)
    if not isinstance(active_jobs, dict):
      active_jobs = {}
      self._active_export_jobs = active_jobs
    if job_id not in active_jobs:
      persisted = self._load_persisted_export_job(job_id)
      if persisted is not None:
        active_jobs[job_id] = persisted
    if job_id not in active_jobs:
      return {
          "status": "error",
          "ok": False,
          "adapter": ADAPTER_NAME,
          "error_code": "altium_job_not_found",
          "job_id": job_id,
          "error": (
              f"Altium export job {job_id!r} was not found or has expired."
          ),
          "remediation": (
              "Re-run `altium_run_script_and_export(project_path=...)` to"
              " start a fresh export."
          ),
      }
    job = active_jobs[job_id]
    cfg = self._config_loader()
    ready, reason = _check_windows_bridge_ready(cfg)
    if not ready:
      return _bridge_not_ready_response(cfg, reason, job_id=job_id)
    raw_prev_timeout = float(job.get("timeout_s") or 300.0)
    prev_timeout_s = (
        max(0.5, raw_prev_timeout) if math.isfinite(raw_prev_timeout) else 300.0
    )
    if timeout_s is not None:
      raw_req_timeout = float(timeout_s)
      req_timeout_s = (
          max(0.5, raw_req_timeout)
          if math.isfinite(raw_req_timeout)
          else prev_timeout_s
      )
      if req_timeout_s > prev_timeout_s:
        job["timeout_s"] = req_timeout_s
        raw_deadline = float(job.get("deadline_epoch") or 0.0)
        raw_started = float(job.get("started_epoch") or time.time())
        deadline_epoch = raw_deadline if math.isfinite(raw_deadline) else 0.0
        started_epoch = (
            raw_started if math.isfinite(raw_started) else time.time()
        )
        job["deadline_epoch"] = max(
            deadline_epoch, started_epoch + req_timeout_s
        )
        self._persist_export_job(job_id, job)
    else:
      req_timeout_s = prev_timeout_s
    now_epoch = time.time()
    raw_job_deadline = float(job.get("deadline_epoch") or now_epoch)
    job_deadline = (
        raw_job_deadline if math.isfinite(raw_job_deadline) else now_epoch
    )
    rem_budget_s = max(0.0, job_deadline - now_epoch)
    poll_wait_s = min(3.0, req_timeout_s, max(0.5, rem_budget_s))
    poll_payload = json.dumps({
        "sandbox_dir": job["win_sandbox_dir"],
        "output_dir": job["win_output_dir"],
        "sentinel_path": job["win_sentinel_path"],
        "started_sentinel_path": job.get("win_started_sentinel_path", ""),
        "handoff_start_s": float(job.get("handoff_start_s") or 0.0),
        "preexisting_x2_pids": job["preexisting_x2_pids"],
        "spawned_pid": job.get("spawned_pid"),
        "detach_method": str(job.get("detach_method") or ""),
        "allow_client_exit": bool(job["allow_client_exit"]),
        "poll_wait_s": poll_wait_s,
        "expired": rem_budget_s <= 0.0,
        "started_epoch": float(job["started_epoch"]),
        "timeout_s": float(job["timeout_s"]),
        "pull_artifacts": bool(job.get("pull_artifacts", False)),
        "max_pull_bytes": MAX_PULLED_ARTIFACT_ARCHIVE_BYTES,
    })
    poll_runner = (
        _WIN32_ALTIUM_POLL_PREAMBLE
        + "\n"
        + "import hashlib, json, os, signal, subprocess, time\n"
        + f"cfg = json.loads({poll_payload!r})\n"
        + "sb = cfg['sandbox_dir']\n"
        + "out_dst = cfg['output_dir']\n"
        + "sentinel_path = cfg['sentinel_path']\n"
        + "started_sentinel_path = str(cfg.get('started_sentinel_path') or"
        " '')\n"
        + "sentinel_detected = False\n"
        + "sentinel_data = {}\n"
        + "def _read_sentinel():\n"
        + "  global sentinel_detected, sentinel_data\n"
        + "  if not os.path.isfile(sentinel_path): return False\n"
        + "  try:\n"
        + "    raw_s = open(sentinel_path, 'r', encoding='utf-8',"
        " errors='replace').read().strip()\n"
        + "    if raw_s:\n"
        + "      try: sentinel_data = json.loads(raw_s)\n"
        + "      except ValueError: sentinel_data = {'raw': raw_s}\n"
        + "      sentinel_detected = True\n"
        + "      return True\n"
        + "  except OSError: pass\n"
        + "  return False\n"
        + "deadline = time.monotonic() + float(cfg.get('poll_wait_s') or 1.0)\n"
        + "while time.monotonic() < deadline:\n"
        + "  if _read_sentinel(): break\n"
        + "  time.sleep(0.25)\n"
        + "if not sentinel_detected: _read_sentinel()\n"
        + "started_detected = bool(started_sentinel_path and"
        " os.path.isfile(started_sentinel_path))\n"
        + "active_after = _find_active_processes(('x2',))\n"
        + "active_x2_pids = {int(p['Id']) for p in active_after if"
        " str(p.get('ProcessName') or '').lower() == 'x2'}\n"
        + "preexisting_set = {int(p) for p in (cfg.get('preexisting_x2_pids')"
        " or ())}\n"
        + "other_new_x2_pids = active_x2_pids - preexisting_set\n"
        + "spawned_pid = cfg.get('spawned_pid')\n"
        + "spawned_alive = True\n"
        + "if spawned_pid is not None:\n"
        + "  if os.name == 'nt':\n"
        + "    spawned_alive = (int(spawned_pid) in active_x2_pids) or"
        " bool(other_new_x2_pids)\n"
        + "  else:\n"
        + "    try:\n"
        + "      os.kill(int(spawned_pid), 0)\n"
        + "      spawned_alive = True\n"
        + "    except OSError:\n"
        + "      spawned_alive = bool(other_new_x2_pids)\n"
        + "if (not sentinel_detected) and bool(cfg.get('allow_client_exit'))"
        " and (not spawned_alive):\n"
        + "  for _ in range(5):\n"
        + "    if _read_sentinel(): break\n"
        + "    time.sleep(0.1)\n"
        + "  if not sentinel_detected: _read_sentinel()\n"
        + "elapsed_s = round(max(0.0, time.time() -"
        " float(cfg['started_epoch'])), 2)\n"
        + "handoff_start_s = float(cfg.get('handoff_start_s') or 0.0)\n"
        + "process_exited_early = (not sentinel_detected) and"
        " bool(cfg.get('allow_client_exit')) and (spawned_pid is not None)"
        " and (not spawned_alive)\n"
        + "single_instance_stuck = (not sentinel_detected) and"
        " (not started_detected) and (not cfg.get('allow_client_exit')) and"
        " (handoff_start_s > 0.0) and (elapsed_s >= handoff_start_s)\n"
        + "is_terminal = bool(sentinel_detected or cfg.get('expired') or"
        " process_exited_early or single_instance_stuck)\n"
        + "terminated_spawned_pid = None\n"
        + "if is_terminal and spawned_pid is not None and int(spawned_pid) not"
        " in preexisting_set and int(spawned_pid) in active_x2_pids:\n"
        + "  _spid = int(spawned_pid)\n"
        + "  try:\n"
        + "    if os.name == 'nt':\n"
        + "      subprocess.run(['taskkill', '/PID', str(_spid), '/T', '/F'],"
        " check=False, stdout=subprocess.DEVNULL,"
        " stderr=subprocess.DEVNULL, timeout=5.0, creationflags=0x08000000)\n"
        + "    else:\n"
        + "      os.kill(_spid, signal.SIGTERM)\n"
        + "    terminated_spawned_pid = _spid\n"
        + "  except OSError:\n"
        + "    pass\n"
        + "if terminated_spawned_pid is not None:\n"
        + "  active_after = _find_active_processes(('x2',))\n"
        + "  active_x2_pids = {int(p['Id']) for p in active_after if"
        " str(p.get('ProcessName') or '').lower() == 'x2'}\n"
        + "proc_activity = _sample_altium_process_activity(int(spawned_pid))"
        " if (not is_terminal and spawned_pid is not None and spawned_alive)"
        " else {'available': False, 'proc_tree_count': 0}\n"
        + "artifacts, artifact_log_tails, pulled_zip_b64, pulled_skipped ="
        " _collect_altium_artifacts(\n"
        + "    out_dst,\n"
        + "    is_terminal=is_terminal,\n"
        + "    sentinel_detected=sentinel_detected,\n"
        + "    pull_artifacts=bool(cfg.get('pull_artifacts')),\n"
        + "    max_pull_bytes=int(cfg.get('max_pull_bytes') or 0),\n"
        + ")\n"
        + "stdout_txt = ''\n"
        + "stderr_txt = ''\n"
        + "if is_terminal:\n"
        + "  for _lf, _key in ((os.path.join(sb, 'x2_stdout.log'), 'o'),"
        " (os.path.join(sb, 'x2_stderr.log'), 'e')):\n"
        + "    try:\n"
        + "      if os.path.isfile(_lf):\n"
        + "        _txt = open(_lf, 'r', encoding='utf-8',"
        " errors='replace').read()[-1000:]\n"
        + "        if _key == 'o': stdout_txt = _txt\n"
        + "        else: stderr_txt = _txt\n"
        + "    except OSError: pass\n"
        + "out_payload = {\n"
        + "    'sandbox_dir': sb,\n"
        + "    'output_dir': out_dst,\n"
        + "    'sentinel_path': sentinel_path,\n"
        + "    'sentinel_detected': sentinel_detected,\n"
        + "    'started_detected': started_detected,\n"
        + "    'sentinel_data': sentinel_data,\n"
        + "    'preexisting_x2_pids': cfg['preexisting_x2_pids'],\n"
        + "    'active_altium_sessions': active_after,\n"
        + "    'process_activity': proc_activity,\n"
        + "    'artifacts': artifacts,\n"
        + "    'elapsed_s': elapsed_s,\n"
        + "}\n"
        + "if cfg.get('detach_method'): out_payload['detach_method'] ="
        " str(cfg['detach_method'])\n"
        + "if stdout_txt: out_payload['stdout'] = stdout_txt\n"
        + "if stderr_txt: out_payload['stderr'] = stderr_txt\n"
        + "if artifact_log_tails: out_payload['artifact_log_tails'] ="
        " artifact_log_tails\n"
        + "if pulled_zip_b64: out_payload['pulled_artifacts_zip_b64'] ="
        " pulled_zip_b64\n"
        + "if pulled_skipped: out_payload['pulled_artifacts_skipped'] ="
        " pulled_skipped\n"
        + "if terminated_spawned_pid is not None:\n"
        + "  out_payload['terminated_spawned_pid'] = terminated_spawned_pid\n"
        + "if sentinel_detected:\n"
        + "  s_stat = str(sentinel_data.get('status') or 'ok')\n"
        + "  if s_stat.lower().startswith('error'):\n"
        + "    out_payload['status'] = 'error'\n"
        + "    out_payload['ok'] = False\n"
        + "    out_payload['error_code'] = 'altium_delphiscript_error'\n"
        + "    out_payload['error'] = f'Altium DelphiScript reported"
        " {s_stat}'\n"
        + "  else:\n"
        + "    out_payload['status'] = 'ok'\n"
        + "elif process_exited_early:\n"
        + "  out_payload['status'] = 'error'\n"
        + "  out_payload['ok'] = False\n"
        + "  out_payload['error_code'] ="
        " 'altium_process_exited_without_sentinel'\n"
        + "  _diag_tail = (stderr_txt or stdout_txt).strip()[-240:]\n"
        + "  _diag_suffix = f' Output: {_diag_tail}' if _diag_tail else ''\n"
        + "  _dm = str(cfg.get('detach_method') or '')\n"
        + "  _dm_suffix = f', detach_method={_dm}' if _dm else ''\n"
        + "  out_payload['error'] = ('Altium X2.EXE exited before writing the'"
        " ' completion sentinel (started_detected='"
        " f'{started_detected}{_dm_suffix}).{_diag_suffix}')\n"
        + "  out_payload['remediation'] = ('Verify DelphiScript syntax/entry'"
        " ' procedure name and Altium license state, then re-run.')\n"
        + "elif single_instance_stuck:\n"
        + "  out_payload['status'] = 'session_busy'\n"
        + "  out_payload['ok'] = True\n"
        + "  out_payload['busy'] = True\n"
        + "  out_payload['wait_for_user'] = True\n"
        + "  out_payload['single_instance_busy'] = True\n"
        + "  out_payload['busy_reason'] ="
        " 'altium_single_instance_gui_busy_or_modal'\n"
        + "  out_payload['message'] = ('Pre-existing Altium X2.EXE did not'"
        " f' start the DelphiScript after {elapsed_s:.0f}s (likely blocked'"
        " ' by a modal dialog or busy GUI).')\n"
        + "elif cfg.get('expired'):\n"
        + "  out_payload['status'] = 'timeout'\n"
        + "  out_payload['ok'] = False\n"
        + "  out_payload['error_code'] = 'altium_script_timeout'\n"
        + "  out_payload['error_category'] = 'timeout'\n"
        + "  out_payload['error'] = f\"Altium script execution timed out"
        " after {cfg['timeout_s']}s waiting for completion sentinel.\"\n"
        + "else:\n"
        + "  out_payload['status'] = 'in_progress'\n"
        + "  out_payload['ok'] = True\n"
        + "  out_payload['running'] = True\n"
        + "  out_payload['recommended_poll_after_s'] = 5\n"
        + "print(json.dumps(out_payload))\n"
    )

    def _make_poll_timeout_resp(
        error_msg: str, *, retried: bool
    ) -> dict[str, Any]:
      return {
          "status": "timeout",
          "ok": False,
          "error_code": "altium_poll_timeout",
          "error_category": "timeout",
          "poll_timed_out": True,
          "poll_retry_attempted": retried,
          "adapter": ADAPTER_NAME,
          "job_id": job_id,
          "error": error_msg,
          "remediation": (
              "Windows status poll timed out before Altium responded; the"
              " detached X2.EXE job may still be running. Check"
              " `gemcad_status(adapter='altium', probe_workers=True)` and"
              f" re-poll `altium_run_script_and_export(job_id={job_id!r})`"
              " (or cancel cleanly with `action='cancel',"
              f" cancel_job_id={job_id!r}`) instead of re-submitting a"
              " duplicate export."
          ),
          "poll_hint": (
              f"Call `altium_run_script_and_export(job_id={job_id!r})` once the"
              " Windows bridge responds (or cancel with `action='cancel',"
              f" cancel_job_id={job_id!r}`)."
          ),
      }

    # Bounded 1-retry transport resilience (15s + 15s within the 30s budget)
    # absorbs transient SSH status-poll drops without re-running Altium.
    res: dict[str, Any] = {}
    poll_retry_attempted = False
    for attempt in range(2):
      try:
        res = self._windows_runner(
            cfg, poll_runner, timeout_s=_ALTIUM_POLL_RETRY_TIMEOUT_S
        )
      except subprocess.TimeoutExpired as err:
        if attempt == 0:
          poll_retry_attempted = True
          continue
        return _make_poll_timeout_resp(
            f"Altium status poll timed out after {err.timeout}s.",
            retried=True,
        )
      has_stdout = bool((res.get("stdout") or "").strip())
      err_txt = (
          res.get("stderr") or ""
      ).strip() or "Failed to poll Altium export job."
      is_poll_timeout = (res.get("returncode") != 0 or not has_stdout) and (
          bool(res.get("timed_out"))
          or "timed out" in err_txt.lower()
          or "timeout" in err_txt.lower()
      )
      if is_poll_timeout:
        if attempt == 0:
          poll_retry_attempted = True
          continue
        return _make_poll_timeout_resp(err_txt, retried=True)
      break

    has_stdout = bool((res.get("stdout") or "").strip())
    err_txt = (
        res.get("stderr") or ""
    ).strip() or "Failed to poll Altium export job."
    if res.get("returncode") != 0 or not has_stdout:
      if res.get("returncode") != 0:
        return {
            "status": "error",
            "ok": False,
            "adapter": ADAPTER_NAME,
            "job_id": job_id,
            "error": err_txt,
        }
    ok, remote_out = _parse_remote_stdout_json(
        res,
        "Altium status poll",
        empty_error=err_txt,
        adapter=ADAPTER_NAME,
        job_id=job_id,
        ok=False,
    )
    if not ok:
      return remote_out
    if poll_retry_attempted:
      remote_out["poll_retry_attempted"] = True
    remote_out["adapter"] = ADAPTER_NAME
    remote_out["strict_real_solve"] = STRICT_REAL_SOLVE
    remote_out["job_id"] = job_id
    remote_out["export_formats"] = job["valid_fmts"]
    remote_out["local_delphiscript_path"] = str(job["pas_local"])
    remote_out["local_prjscr_path"] = str(job["prjscr_local"])
    if remote_out.get("status") == "in_progress":
      liveness_out, next_sample = self._compute_altium_running_liveness(
          remote_out=remote_out,
          prev_sample=job.get("last_liveness_sample"),
          now_epoch_s=time.time(),
          allow_client_exit=bool(job.get("allow_client_exit")),
      )
      job["last_liveness_sample"] = next_sample
      self._persist_export_job(job_id, job)
      remote_out["process_liveness"] = liveness_out
      remote_out["process_working"] = bool(liveness_out.get("process_working"))
      if liveness_out.get("startup_stalled"):
        remote_out["startup_stalled"] = True
        remote_out["startup_stall_reason"] = (
            "startup_stalled_likely_compile_or_modal_error"
        )
        remote_out["remediation"] = liveness_out.get("advisory", "")
      remote_out["poll_hint"] = (
          f"Call `altium_run_script_and_export(job_id={job_id!r})` in ~5s to"
          " collect completed Altium artifacts without interrupting X2.EXE, or"
          " cancel cleanly with `altium_run_script_and_export(action='cancel',"
          f" cancel_job_id={job_id!r})`."
      )
    else:
      active_jobs.pop(job_id, None)
      self._delete_persisted_export_job(job_id)
    _finalize_altium_export_result(
        remote_out,
        local_output_dir=str(job.get("local_output_dir") or ""),
    )
    return remote_out

  def altium_run_script_and_export(
      self,
      project_path: str = "",
      export_formats: Sequence[str] | str = ("step", "bom_csv"),
      outjob_path: str = "",
      delphiscript_code: str = "",
      delphiscript_entry: str = "RunGemCadExport",
      output_dir: str = "",
      mode: str = "working_copy",
      timeout_s: float | None = None,
      check_only: bool = False,
      skip_preflight_lint: bool = False,
      handoff_start_timeout_s: float | None = None,
      job_id: str = "",
      action: str = "",
      cancel_job_id: str = "",
      collect_partial_artifacts: bool = True,
  ) -> dict[str, Any]:
    """Runs Altium DelphiScript / `.OutJob` on a safe working copy to export deliverables.

    Clones the project into a sandbox working copy on Windows (never modifying
    the engineer's original project directory in place) and invokes Altium
    Designer (`X2.EXE -RScriptingSystem:RunScript(...)`) to export ISO-10303
    `.STEP`, Gerbers, IPC-2581, BOM CSV, and/or PDF schematics.

    Args:
      project_path: Path to the `.PrjPcb` (or `.PcbDoc`) file (optional when
        polling or cancelling an in-flight `job_id`).
      export_formats: Sequence or comma-separated list of export targets
        (`'step'`, `'gerber'`, `'ipc2581'`, `'bom_csv'`, `'pdf_schematic'`).
      outjob_path: Optional path to an Altium `.OutJob` file to execute.
      delphiscript_code: Optional custom DelphiScript `.pas` source; if empty,
        GemCAD generates a standard export script for `export_formats`.
      delphiscript_entry: Entry procedure name in the DelphiScript (default
        `'RunGemCadExport'`).
      output_dir: Optional output directory for exported artifacts.
      mode: Execution mode: `'working_copy'` (default, clones to sandbox before
        running `X2.EXE`) or `'dry_run'` (generates DelphiScript & CLI plan
        locally without launching Altium).
      timeout_s: Maximum execution timeout in seconds (default 300).
      check_only: If True, runs <1 ms DelphiScript and argument preflight checks
        without staging files or launching Altium.
      skip_preflight_lint: If True, skips static DelphiScript preflight checks.
      handoff_start_timeout_s: Optional max wait (seconds) for an already-open
        single-instance `X2.EXE` GUI to begin executing the script before
        returning non-error `status='session_busy'` (defaults to 25s when
        `timeout_s >= 30s`).
      job_id: Optional job ID returned by an `in_progress` response to poll and
        collect exported artifacts without interrupting a running Altium job.
      action: Optional lifecycle action: `''`/`'run'` (default launch or poll
        when `job_id` is set), `'status'`/`'poll'`, or `'cancel'` (cleanly
        terminates ONLY the spawned `X2.EXE` PID via exact `/PID` teardown
        without touching pre-existing user GUI sessions, and harvests already
        written partial artifacts).
      cancel_job_id: Optional active `job_id` to cancel immediately (shorthand
        for `action='cancel', job_id=...`).
      collect_partial_artifacts: When cancelling an active job, if True
        (default) harvests and pulls any already-written partial artifacts.

    Returns:
      Structured export manifest with generated script paths, CLI command, and
      verified exported artifacts (or `in_progress` / `cancelled` /
      `session_busy` / `needs_ssh_reconnect`).
    """
    norm_action = str(action or "").strip().lower()
    clean_cancel_id = str(cancel_job_id or "").strip()
    clean_job_id = str(job_id or "").strip()
    if norm_action not in ("", "run", "status", "poll", "cancel"):
      return {
          "status": "error",
          "ok": False,
          "adapter": ADAPTER_NAME,
          "error_code": "invalid_arguments",
          "error": (
              f"Unsupported action {action!r}; expected '', 'run', 'status',"
              " 'poll', or 'cancel'."
          ),
      }
    if norm_action in ("status", "poll"):
      if not clean_job_id:
        return {
            "status": "error",
            "ok": False,
            "adapter": ADAPTER_NAME,
            "error_code": "invalid_arguments",
            "error": f"Provide `job_id` when `action={norm_action!r}`.",
        }
      return self._poll_altium_export_job(
          job_id=clean_job_id, timeout_s=timeout_s
      )
    if clean_cancel_id or norm_action == "cancel":
      target_cancel_id = clean_cancel_id or clean_job_id
      if not target_cancel_id:
        return {
            "status": "error",
            "ok": False,
            "adapter": ADAPTER_NAME,
            "error_code": "invalid_arguments",
            "error": (
                "Provide `cancel_job_id` or `job_id` when `action='cancel'`."
            ),
        }
      return self._cancel_altium_export_job(
          job_id=target_cancel_id,
          collect_partial_artifacts=bool(collect_partial_artifacts),
      )
    if clean_job_id:
      return self._poll_altium_export_job(
          job_id=clean_job_id, timeout_s=timeout_s
      )
    if timeout_s is None:
      eff_timeout_s = 300.0
    else:
      raw_timeout_s = float(timeout_s)
      eff_timeout_s = (
          max(0.5, raw_timeout_s) if math.isfinite(raw_timeout_s) else 300.0
      )
    if not str(project_path or "").strip():
      return {
          "status": "error",
          "ok": False,
          "adapter": ADAPTER_NAME,
          "error": (
              "`project_path` is required unless polling an active `job_id`."
          ),
      }
    valid_fmts, invalid_fmts = _parse_export_formats(export_formats)
    if invalid_fmts:
      return {
          "status": "error",
          "error": (
              f"Unsupported export_formats: {invalid_fmts}. Supported:"
              f" {list(SUPPORTED_EXPORT_FORMATS)}"
          ),
      }
    if not valid_fmts and not delphiscript_code.strip() and not outjob_path.strip():
      return {
          "status": "error",
          "error": (
              "Specify at least one export format, outjob_path, or"
              " delphiscript_code."
          ),
      }

    norm_mode = (mode or "working_copy").strip().lower()
    if norm_mode not in ("working_copy", "dry_run"):
      return {
          "status": "error",
          "error": (
              f"Unsupported mode {mode!r}; use 'working_copy' (safe sandbox"
              " clone) or 'dry_run'."
          ),
      }

    if delphiscript_code.strip() and not bool(skip_preflight_lint):
      pas_issues = script_preflight.check_delphiscript_preflight(
          delphiscript_code,
          entry_proc=delphiscript_entry,
      )
      if pas_issues:
        pre_fail = script_preflight.format_preflight_failure(
            pas_issues,
            tool_name="altium_run_script_and_export",
            target_label="Altium DelphiScript",
        )
        pre_fail["adapter"] = ADAPTER_NAME
        pre_fail["strict_real_solve"] = STRICT_REAL_SOLVE
        return pre_fail
    if bool(check_only):
      ok_chk = script_preflight.format_preflight_ok(
          tool_name="altium_run_script_and_export",
          target_label="Altium DelphiScript",
      )
      ok_chk["adapter"] = ADAPTER_NAME
      ok_chk["export_formats"] = valid_fmts
      ok_chk["mode"] = norm_mode
      return ok_chk

    run_id = datetime.datetime.now(datetime.timezone.utc).strftime(
        "altium_export_%Y%m%d_%H%M%S"
    )
    local_run_dir = pathlib.Path(
        output_dir.strip() or os.path.join(self.scratch_dir, run_id)
    ).expanduser()
    local_run_dir.mkdir(parents=True, exist_ok=True)

    path_info = _classify_altium_project_path(project_path)
    is_local_linux_path = bool(path_info["is_local_linux_path"])
    local_path_exists = path_info["local_path_exists"]

    cfg_probe: windows_bootstrap.GemCadConfig | None = None
    is_local_win = _is_windows_os()
    if is_local_win:
      cfg_probe = self._config_loader()
      if cfg_probe.windows_host and not cfg_probe.is_local_windows:
        is_local_win = False
    win_sandbox_root = _resolve_windows_sandbox_root(
        is_local_windows=is_local_win
    )
    win_sandbox_dir = _join_windows_path(win_sandbox_root, run_id)
    win_output_dir = _join_windows_path(win_sandbox_dir, "exports")
    win_sentinel_path = _join_windows_path(
        win_sandbox_dir, _COMPLETION_SENTINEL_FILENAME
    )
    win_started_sentinel_path = _join_windows_path(
        win_sandbox_dir, _STARTED_SENTINEL_FILENAME
    )

    proj_rel_win = (
        os.path.basename(project_path.replace("\\", "/")) or "Project.PrjPcb"
    )
    if is_local_linux_path and local_path_exists:
      resolved_local = pathlib.Path(path_info["resolved_local_path"])
      if resolved_local.is_dir():
        found_entry = _find_project_entry_in_dir(resolved_local)
        if found_entry is not None:
          proj_rel_win = found_entry.name
      else:
        proj_rel_win = resolved_local.name

    win_proj_copy = _join_windows_path(win_sandbox_dir, "project", proj_rel_win)
    win_outjob_copy = ""
    if outjob_path.strip():
      outjob_name = os.path.basename(outjob_path.replace(chr(92), "/"))
      win_outjob_copy = _join_windows_path(
          win_sandbox_dir, "project", outjob_name
      )

    if delphiscript_code.strip():
      pas_code, effective_entry_proc = _wrap_delphiscript_with_sentinel(
          delphiscript_code,
          entry_proc=delphiscript_entry,
          sentinel_win_path=win_sentinel_path,
          started_sentinel_win_path=win_started_sentinel_path,
          exit_on_complete=False,
      )
      prjscr_code = (
          "[Design]\nVersion=1.0\nHierarchyMode=0\n"
          "[Document1]\nDocumentPath=gemcad_export.pas\n"
      )
    else:
      effective_entry_proc = (
          _SAFE_ID_RE.sub("_", delphiscript_entry.strip()) or "RunGemCadExport"
      )
      pas_code, prjscr_code = generate_altium_export_delphiscript(
          project_win_path=win_proj_copy,
          output_win_dir=win_output_dir,
          export_formats=valid_fmts,
          outjob_win_path=win_outjob_copy,
          entry_proc=effective_entry_proc,
          sentinel_win_path=win_sentinel_path,
          started_sentinel_win_path=win_started_sentinel_path,
          exit_on_complete=False,
      )

    pas_local = local_run_dir / "gemcad_export.pas"
    prjscr_local = local_run_dir / "gemcad_export.PrjScr"
    pas_local.write_text(pas_code, encoding="utf-8")
    prjscr_local.write_text(prjscr_code, encoding="utf-8")

    prjscr_win_path = _join_windows_path(
        win_sandbox_dir, "gemcad_export.PrjScr"
    )
    script_arg = (
        "-RScriptingSystem:RunScript("
        f"ProjectName={prjscr_win_path}|"
        f"ProcName=gemcad_export.pas>{effective_entry_proc})"
    )

    if norm_mode == "dry_run":
      dry_warnings: list[str] = []
      if is_local_linux_path:
        if local_path_exists:
          staging_strategy = "auto_stage_linux_zip"
          will_auto_stage = True
        else:
          staging_strategy = "linux_path_missing"
          will_auto_stage = False
          dry_warnings.append(
              "Local Linux project_path does not exist:"
              f" {path_info['resolved_local_path']!r}. Provide an existing"
              " local Linux path to auto-stage or a Windows path on the"
              " remote workstation."
          )
      else:
        staging_strategy = "windows_local_copytree"
        will_auto_stage = False
      return {
          "status": "dry_run",
          "adapter": ADAPTER_NAME,
          "mode": "dry_run",
          "strict_real_solve": STRICT_REAL_SOLVE,
          "project_path": project_path,
          "project_path_kind": path_info["project_path_kind"],
          "is_local_linux_path": is_local_linux_path,
          "local_path_exists": local_path_exists,
          "will_auto_stage_to_windows": will_auto_stage,
          "staging_strategy": staging_strategy,
          "warnings": dry_warnings,
          "export_formats": valid_fmts,
          "working_copy_sandbox_dir": win_sandbox_dir,
          "sentinel_path": win_sentinel_path,
          "local_script_dir": str(local_run_dir),
          "delphiscript_path": str(pas_local),
          "prjscr_path": str(prjscr_local),
          "altium_cli_arg": script_arg,
      }

    cfg = cfg_probe if cfg_probe is not None else self._config_loader()
    ready, reason = _check_windows_bridge_ready(cfg)
    if not ready:
      return _bridge_not_ready_response(
          cfg,
          reason,
          delphiscript_path=str(pas_local),
          prjscr_path=str(prjscr_local),
          altium_cli_arg=script_arg,
          next_step=(
              "Run `gemcad-connect` in Windows PowerShell/CMD to connect your"
              " Windows workstation before executing Altium Designer exports."
          ),
      )

    project_zip_b64 = ""
    staged_archive_bytes = 0
    staged_files: list[str] = []
    if is_local_linux_path and not cfg.is_local_windows:
      if not local_path_exists:
        return {
            "status": "error",
            "adapter": ADAPTER_NAME,
            "strict_real_solve": STRICT_REAL_SOLVE,
            "project_path": project_path,
            "project_path_kind": "linux_local",
            "error": (
                "Local Linux project_path does not exist and cannot be staged"
                f" to Windows: {path_info['resolved_local_path']!r}"
            ),
            "delphiscript_path": str(pas_local),
        }
      try:
        project_zip_b64, rel_proj_posix, staged_archive_bytes, staged_files = (
            _pack_local_project_zip_b64(
                pathlib.Path(path_info["resolved_local_path"]),
                outjob_path=outjob_path,
            )
        )
      except (OSError, ValueError) as stage_err:
        return {
            "status": "error",
            "adapter": ADAPTER_NAME,
            "strict_real_solve": STRICT_REAL_SOLVE,
            "project_path": project_path,
            "error": (
                f"Failed to stage local Linux project for Windows: {stage_err}"
            ),
            "delphiscript_path": str(pas_local),
        }
      rel_proj_win = rel_proj_posix.replace("/", "\\")
      if rel_proj_win != proj_rel_win and not delphiscript_code.strip():
        win_proj_copy = _join_windows_path(
            win_sandbox_dir, "project", rel_proj_win
        )
        pas_code, prjscr_code = generate_altium_export_delphiscript(
            project_win_path=win_proj_copy,
            output_win_dir=win_output_dir,
            export_formats=valid_fmts,
            outjob_win_path=win_outjob_copy,
            entry_proc=effective_entry_proc,
            sentinel_win_path=win_sentinel_path,
            started_sentinel_win_path=win_started_sentinel_path,
            exit_on_complete=False,
        )
        pas_local.write_text(pas_code, encoding="utf-8")
        prjscr_local.write_text(prjscr_code, encoding="utf-8")

    # Execute on Windows via safe working-copy staging + completion-sentinel
    # Popen polling + single-instance X2.EXE safety guard.
    explicit_handoff_start = handoff_start_timeout_s is not None
    if handoff_start_timeout_s is not None:
      eff_handoff_start_s = max(0.0, float(handoff_start_timeout_s))
    elif eff_timeout_s >= 30.0:
      eff_handoff_start_s = min(_DEFAULT_HANDOFF_START_TIMEOUT_S, eff_timeout_s)
    else:
      eff_handoff_start_s = 0.0
    eff_sync_wait_s = _resolve_altium_sync_wait_s(eff_timeout_s)
    live_ipc_dir = _resolve_windows_live_ipc_dir(is_local_windows=is_local_win)
    payload = json.dumps({
        "source_project_path": project_path,
        "project_zip_b64": project_zip_b64,
        "sandbox_dir": win_sandbox_dir,
        "output_dir": win_output_dir,
        "sentinel_path": win_sentinel_path,
        "started_sentinel_path": win_started_sentinel_path,
        "handoff_start_timeout_s": eff_handoff_start_s,
        "explicit_handoff_start": explicit_handoff_start,
        "sync_wait_s": float(eff_sync_wait_s or 0.0),
        "pas_code": pas_code,
        "prjscr_code": prjscr_code,
        "exit_placeholder": _DELPHISCRIPT_CLIENT_EXIT_PLACEHOLDER,
        "script_arg": script_arg,
        "timeout_s": eff_timeout_s,
        "live_ipc_dir": live_ipc_dir,
        "pull_artifacts": not cfg.is_local_windows,
        "max_pull_bytes": MAX_PULLED_ARTIFACT_ARCHIVE_BYTES,
    })
    remote_runner = (
        _WIN32_DETACHED_X2_PREAMBLE
        + "\n"
        + _WIN32_ALTIUM_COLLECT_ARTIFACTS_SNIPPET
        + "\n"
        + "import base64, glob, hashlib, io, json, shutil, signal, subprocess,"
        " time, zipfile\n"
        + f"cfg = json.loads({payload!r})\n"
        + "def find_x2():\n"
        + "  for root in (os.environ.get('ProgramFiles', r'C:\\Program Files'),"
        + " os.environ.get('ProgramFiles(x86)', r'C:\\Program Files (x86)')):\n"
        + "    hits = sorted(glob.glob(os.path.join(root, 'Altium', '*',"
        " 'X2.EXE')), reverse=True)\n"
        + "    if hits: return hits[0]\n"
        + "    direct = os.path.join(root, 'Altium', 'X2.EXE')\n"
        + "    if os.path.isfile(direct): return direct\n"
        + "  return ''\n"
        + "x2 = find_x2()\n"
        + "if not x2:\n"
        + "  print(json.dumps({'status': 'altium_not_installed', 'error':"
        " 'X2.EXE not found under Program Files\\\\Altium'}))\n"
        + "  raise SystemExit(0)\n"
        + "sb = cfg['sandbox_dir']\n"
        + "proj_dst = os.path.join(sb, 'project')\n"
        + "out_dst = cfg['output_dir']\n"
        + "sentinel_path = cfg['sentinel_path']\n"
        + "started_sentinel_path = cfg.get('started_sentinel_path') or ''\n"
        + "handoff_start_s = float(cfg.get('handoff_start_timeout_s') or 0.0)\n"
        + "explicit_handoff_start = bool(cfg.get('explicit_handoff_start'))\n"
        + "sync_wait_s = float(cfg.get('sync_wait_s') or 0.0)\n"
        + "os.makedirs(proj_dst, exist_ok=True)\n"
        + "os.makedirs(out_dst, exist_ok=True)\n"
        + "staged_from_linux = bool(cfg.get('project_zip_b64'))\n"
        + "if staged_from_linux:\n"
        + "  proj_dst_abs = os.path.abspath(proj_dst)\n"
        + "  with"
        " zipfile.ZipFile(io.BytesIO(base64.b64decode(cfg['project_zip_b64'])),"
        " 'r') as zf:\n"
        + "    for member in zf.infolist():\n"
        + "      if member.is_dir(): continue\n"
        + "      dest_p = os.path.abspath(os.path.join(proj_dst_abs,"
        " member.filename))\n"
        + "      if not (dest_p == proj_dst_abs or"
        " dest_p.startswith(proj_dst_abs + os.sep)):\n"
        + "        print(json.dumps({'status': 'error', 'error': f'Unsafe"
        " staged archive path: {member.filename}'}))\n"
        + "        raise SystemExit(0)\n"
        + "      os.makedirs(os.path.dirname(dest_p), exist_ok=True)\n"
        + "      with zf.open(member, 'r') as src_f, open(dest_p, 'wb') as"
        " dst_f:\n"
        + "        shutil.copyfileobj(src_f, dst_f)\n"
        + "else:\n"
        + "  src = cfg['source_project_path']\n"
        + "  if not os.path.exists(src):\n"
        + "    print(json.dumps({'status': 'error', 'error': f'Project not"
        " found on Windows: {src}'}))\n"
        + "    raise SystemExit(0)\n"
        + "  src_dir = src if os.path.isdir(src) else os.path.dirname(src)\n"
        + "  shutil.copytree(src_dir, proj_dst, dirs_exist_ok=True,"
        " ignore=shutil.ignore_patterns('History', '__Previews', '.git',"
        " '.svn', '.hg', '__pycache__', '*.zip.bak'))\n"
        + "try:\n"
        + "  _alt_fmap = {}\n"
        + "  for _ar, _ads, _afs in os.walk(sb):\n"
        + "    for _afn in _afs:\n"
        + "      if _afn == '.gemcad_clone_manifest.json': continue\n"
        + "      _afp = os.path.join(_ar, _afn)\n"
        + "      try:\n"
        + "        _ast = os.stat(_afp)\n"
        + "        _alt_fmap[os.path.relpath(_afp, sb).replace('\\\\', '/')] = "
        + "{'size': int(_ast.st_size), 'mtime_ns': int(_ast.st_mtime_ns)}\n"
        + "      except OSError: pass\n"
        + "  with open(os.path.join(sb, '.gemcad_clone_manifest.json'), 'w',"
        + " encoding='utf-8') as _amf:\n"
        + "    json.dump({'schema_version': 1, 'adapter': 'altium',"
        + " 'source_origin': 'linux_upload' if staged_from_linux else"
        + " 'windows_file', 'source_path': str(cfg.get('source_project_path')"
        + " or ''), 'cloned_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ',"
        + " time.gmtime()), 'files': _alt_fmap}, _amf)\n"
        + "except Exception: pass\n"
        + "active_before = _find_active_processes(('x2',))\n"
        + "preexisting_x2_pids = sorted({int(p['Id']) for p in active_before if"
        " str(p.get('ProcessName') or '').lower() == 'x2'})\n"
        + "allow_client_exit = (len(preexisting_x2_pids) == 0)\n"
        + "final_pas = cfg['pas_code'].replace(\n"
        + "    cfg['exit_placeholder'],\n"
        + "    \"RunProcess('Client:Exit');\" if allow_client_exit else"
        " cfg['exit_placeholder'],\n"
        + ")\n"
        + "with open(os.path.join(sb, 'gemcad_export.pas'), 'w',"
        " encoding='utf-8') as f: f.write(final_pas)\n"
        + "with open(os.path.join(sb, 'gemcad_export.PrjScr'), 'w',"
        " encoding='utf-8') as f: f.write(cfg['prjscr_code'])\n"
        + "if os.path.isfile(sentinel_path):\n"
        + "  try: os.unlink(sentinel_path)\n"
        + "  except OSError: pass\n"
        + "if started_sentinel_path and"
        " os.path.isfile(started_sentinel_path):\n"
        + "  try: os.unlink(started_sentinel_path)\n"
        + "  except OSError: pass\n"
        + "child_env = dict(os.environ)\n"
        + "child_env['PYTHONUTF8'] = '1'\n"
        + "x2_stdout_log = os.path.join(sb, 'x2_stdout.log')\n"
        + "x2_stderr_log = os.path.join(sb, 'x2_stderr.log')\n"
        + "try:\n"
        + "  proc, detach_method, breakaway_denied = _spawn_altium_x2(\n"
        + "      x2, cfg['script_arg'], sb, x2_stdout_log, x2_stderr_log,\n"
        + "      child_env, allow_async_detach=(sync_wait_s > 0.0),\n"
        + "      has_live_session=bool(preexisting_x2_pids))\n"
        + "except AltiumLicenseUnreachableError as _lic_err:\n"
        + "  print(json.dumps(_lic_err.payload))\n"
        + "  raise SystemExit(0)\n"
        + "loop_t0 = time.monotonic()\n"
        + "total_timeout_s = max(1.0, float(cfg['timeout_s']))\n"
        + "deadline = loop_t0 + total_timeout_s\n"
        + "sync_deadline = (loop_t0 + sync_wait_s) if (sync_wait_s > 0.0 and"
        " sync_wait_s < total_timeout_s) else None\n"
        + "sentinel_detected = False\n"
        + "started_detected = False\n"
        + "single_instance_busy = False\n"
        + "handed_off_async = False\n"
        + "sentinel_data = {}\n"
        + "def _read_sentinel():\n"
        + "  global sentinel_detected, sentinel_data\n"
        + "  if not os.path.isfile(sentinel_path):\n"
        + "    return False\n"
        + "  try:\n"
        + "    raw_s = open(sentinel_path, 'r', encoding='utf-8',"
        " errors='replace').read().strip()\n"
        + "    if raw_s:\n"
        + "      try: sentinel_data = json.loads(raw_s)\n"
        + "      except ValueError: sentinel_data = {'raw': raw_s}\n"
        + "      sentinel_detected = True\n"
        + "      return True\n"
        + "  except OSError:\n"
        + "    pass\n"
        + "  return False\n"
        + "child_failed_early = False\n"
        + "process_exited_early = False\n"
        + "child_exit_at = None\n"
        + "while time.monotonic() < deadline:\n"
        + "  if (not started_detected) and started_sentinel_path and"
        " os.path.isfile(started_sentinel_path):\n"
        + "    started_detected = True\n"
        + "  if _read_sentinel():\n"
        + "    break\n"
        + "  now_m = time.monotonic()\n"
        + "  rc_poll = proc.poll()\n"
        + "  if rc_poll is not None:\n"
        + "    _new_x2_alive = False\n"
        + "    if allow_client_exit:\n"
        + "      _cur_x2 = {int(p['Id']) for p in"
        " _find_active_processes(('x2',)) if str(p.get('ProcessName') or"
        " '').lower() == 'x2'}\n"
        + "      _new_x2_alive = bool(_cur_x2 - set(preexisting_x2_pids))\n"
        + "      if not _new_x2_alive:\n"
        + "        for _ in range(5):\n"
        + "          if _read_sentinel(): break\n"
        + "          time.sleep(0.1)\n"
        + "        if not sentinel_detected: _read_sentinel()\n"
        + "        if not sentinel_detected:\n"
        + "          process_exited_early = True\n"
        + "        break\n"
        + "    if (not _new_x2_alive) and rc_poll != 0:\n"
        + "      if child_exit_at is None:\n"
        + "        child_exit_at = now_m\n"
        + "      elif (now_m - child_exit_at) >= 2.0:\n"
        + "        _read_sentinel()\n"
        + "        child_failed_early = not sentinel_detected\n"
        + "        break\n"
        + "  if (handoff_start_s > 0.0 and (not started_detected) and"
        " ((not allow_client_exit) or explicit_handoff_start) and"
        " (now_m - loop_t0) >= handoff_start_s):\n"
        + "    single_instance_busy = True\n"
        + "    break\n"
        + "  if (sync_deadline is not None and now_m >= sync_deadline):\n"
        + "    handed_off_async = True\n"
        + "    break\n"
        + "  time.sleep(0.25)\n"
        + "timed_out = (not sentinel_detected) and (not single_instance_busy)"
        " and (not handed_off_async) and (not child_failed_early) and"
        " (not process_exited_early) and"
        " ((proc.poll() is None) or (not allow_client_exit))\n"
        + "terminated_spawned_pid = None\n"
        + "if sentinel_detected:\n"
        + "  if allow_client_exit and proc.poll() is None:\n"
        + "    try: proc.wait(timeout=5.0)\n"
        + "    except subprocess.TimeoutExpired:\n"
        + "      if int(proc.pid) not in preexisting_x2_pids:\n"
        + "        terminated_spawned_pid = int(proc.pid)\n"
        + "        proc.terminate()\n"
        + "        try: proc.wait(timeout=3.0)\n"
        + "        except subprocess.TimeoutExpired: proc.kill()\n"
        + "  elif (not allow_client_exit) and proc.poll() is None:\n"
        + "    try: proc.wait(timeout=1.0)\n"
        + "    except subprocess.TimeoutExpired:\n"
        + "      if proc.poll() is None and int(proc.pid) not in"
        " preexisting_x2_pids:\n"
        + "        terminated_spawned_pid = int(proc.pid)\n"
        + "        proc.terminate()\n"
        + "        try: proc.wait(timeout=3.0)\n"
        + "        except subprocess.TimeoutExpired: proc.kill()\n"
        + "elif timed_out or child_failed_early or single_instance_busy:\n"
        + "  if proc.poll() is None and proc.pid not in preexisting_x2_pids:\n"
        + "    terminated_spawned_pid = int(proc.pid)\n"
        + "    proc.terminate()\n"
        + "    try: proc.wait(timeout=3.0)\n"
        + "    except subprocess.TimeoutExpired: proc.kill()\n"
        + "stdout_txt = ''\n"
        + "stderr_txt = ''\n"
        + "rc = proc.poll()\n"
        + "try:\n"
        + "  if os.path.isfile(x2_stdout_log):\n"
        + "    stdout_txt = open(x2_stdout_log, 'r', encoding='utf-8',"
        " errors='replace').read()\n"
        + "  if os.path.isfile(x2_stderr_log):\n"
        + "    stderr_txt = open(x2_stderr_log, 'r', encoding='utf-8',"
        " errors='replace').read()\n"
        + "except OSError:\n"
        + "  pass\n"
        + "is_terminal = not handed_off_async\n"
        + "artifacts, artifact_log_tails, pulled_zip_b64, pulled_skipped ="
        " _collect_altium_artifacts(\n"
        + "    out_dst,\n"
        + "    is_terminal=is_terminal,\n"
        + "    sentinel_detected=sentinel_detected,\n"
        + "    pull_artifacts=bool(cfg.get('pull_artifacts')),\n"
        + "    max_pull_bytes=int(cfg.get('max_pull_bytes') or 0),\n"
        + ")\n"
        + "active_after = _find_active_processes(('x2',))\n"
        + "spawned_x2_pids = sorted({int(p['Id']) for p in active_after if"
        " str(p.get('ProcessName') or '').lower() == 'x2' and int(p['Id']) not"
        " in preexisting_x2_pids})\n"
        + "live_dispatcher_running = False\n"
        + "live_dispatcher_heartbeat_age_s = None\n"
        + "if preexisting_x2_pids and (timed_out or child_failed_early):\n"
        + "  _hb_path = os.path.join(str(cfg.get('live_ipc_dir') or ''),"
        " 'heartbeat.json')\n"
        + "  if _hb_path and os.path.isfile(_hb_path):\n"
        + "    try:\n"
        + "      live_dispatcher_heartbeat_age_s = round(max(0.0,"
        " time.time() - os.path.getmtime(_hb_path)), 2)\n"
        + "      live_dispatcher_running ="
        " (live_dispatcher_heartbeat_age_s <= 60.0)\n"
        + "    except OSError:\n"
        + "      pass\n"
        + "notice = ''\n"
        + "if preexisting_x2_pids:\n"
        + "  notice = f'Pre-existing Altium X2.EXE session(s) detected (PIDs"
        " {preexisting_x2_pids}); preserved user GUI without invoking"
        " Client:Exit or terminating pre-existing X2.EXE.'\n"
        + "out_payload = {\n"
        + "    'returncode': rc,\n"
        + "    'x2_exe': x2,\n"
        + "    'sandbox_dir': sb,\n"
        + "    'output_dir': out_dst,\n"
        + "    'sentinel_path': sentinel_path,\n"
        + "    'sentinel_detected': sentinel_detected,\n"
        + "    'started_detected': started_detected,\n"
        + "    'sentinel_data': sentinel_data,\n"
        + "    'staged_from_linux': staged_from_linux,\n"
        + "    'preexisting_x2_pids': preexisting_x2_pids,\n"
        + "    'spawned_x2_pids': spawned_x2_pids,\n"
        + "    'detach_method': detach_method,\n"
        + "    'breakaway_denied': breakaway_denied,\n"
        + "    'terminated_spawned_pid': terminated_spawned_pid,\n"
        + "    'live_dispatcher_running': live_dispatcher_running,\n"
        + "    'live_dispatcher_heartbeat_age_s':"
        " live_dispatcher_heartbeat_age_s,\n"
        + "    'client_exit_appended': allow_client_exit,\n"
        + "    'single_instance_notice': notice,\n"
        + "    'active_altium_sessions': active_after,\n"
        + "    'artifacts': artifacts,\n"
        + "    'stdout': (stdout_txt or '')[:1000],\n"
        + "    'stderr': (stderr_txt or '')[:1000],\n"
        + "}\n"
        + "if artifact_log_tails: out_payload['artifact_log_tails'] ="
        " artifact_log_tails\n"
        + "if pulled_zip_b64: out_payload['pulled_artifacts_zip_b64'] ="
        " pulled_zip_b64\n"
        + "if pulled_skipped: out_payload['pulled_artifacts_skipped'] ="
        " pulled_skipped\n"
        + "if handed_off_async:\n"
        + "  out_payload['status'] = 'in_progress'\n"
        + "  out_payload['ok'] = True\n"
        + "  out_payload['running'] = True\n"
        + "  out_payload['started_detected'] = bool(started_detected)\n"
        + "  out_payload['spawned_pid'] = int(proc.pid)\n"
        + "  out_payload['elapsed_s'] = round(max(0.0,"
        " time.monotonic() - loop_t0), 2)\n"
        + "  out_payload['recommended_poll_after_s'] = 5\n"
        + "elif single_instance_busy:\n"
        + "  out_payload['status'] = 'session_busy'\n"
        + "  out_payload['ok'] = True\n"
        + "  out_payload['busy'] = True\n"
        + "  out_payload['wait_for_user'] = True\n"
        + "  out_payload['single_instance_busy'] = True\n"
        + "  out_payload['busy_reason'] = ("
        "'altium_single_instance_gui_busy_or_modal' if preexisting_x2_pids"
        " else 'altium_startup_or_dialog_blocked')\n"
        + "  out_payload['message'] = (\n"
        + "      f'Pre-existing Altium X2.EXE PID(s) {preexisting_x2_pids}"
        " did not accept the -RScriptingSystem:RunScript handoff within"
        " {handoff_start_s:.0f}s (likely blocked by a modal dialog, license"
        " prompt, or busy GUI).'\n"
        + "  )\n"
        + "  out_payload['remediation'] = (\n"
        + "      'Dismiss any modal dialog or close unused Altium X2.EXE"
        " sessions and retry, or use `altium_live_command` if the live"
        " Dispatcher bridge is running.'\n"
        + "  )\n"
        + "elif timed_out or child_failed_early or process_exited_early:\n"
        + "  out_payload['ok'] = False\n"
        + "  if child_failed_early or process_exited_early:\n"
        + "    out_payload['status'] = 'error'\n"
        + "    out_payload['error_code'] ="
        " 'altium_process_exited_without_sentinel'\n"
        + "    _diag_tail = (stderr_txt or stdout_txt).strip()[-240:]\n"
        + "    _diag_suffix = f' Output: {_diag_tail}' if _diag_tail else ''\n"
        + "    if child_failed_early:\n"
        + "      out_payload['error'] = (\n"
        + "          f'Altium script launcher exited early with returncode"
        " {rc}'"
        " ' without writing completion sentinel'\n"
        + "          f' (started_detected={started_detected}).{_diag_suffix}'\n"
        + "      )\n"
        + "    else:\n"
        + "      out_payload['error'] = (\n"
        + "          'Altium X2.EXE exited before writing the completion"
        " sentinel'\n"
        + "          f' (started_detected={started_detected}).{_diag_suffix}'\n"
        + "      )\n"
        + "  else:\n"
        + "    out_payload['status'] = 'timeout'\n"
        + "    out_payload['error_code'] = 'altium_script_timeout'\n"
        + "    out_payload['error_category'] = 'timeout'\n"
        + "    out_payload['error'] = f\"Altium script execution timed out"
        " after {cfg['timeout_s']}s waiting for completion sentinel.\"\n"
        + "  if preexisting_x2_pids:\n"
        + "    out_payload['single_instance_timeout'] = True\n"
        + "    if live_dispatcher_running:\n"
        + "      out_payload['remediation'] = (\n"
        + "          f'Pre-existing Altium X2.EXE PID(s) {preexisting_x2_pids}'"
        " f' blocked unattended -RScriptingSystem:RunScript handoff, but"
        " the live Dispatcher bridge IS running (heartbeat age"
        " {live_dispatcher_heartbeat_age_s}s). Use"
        ' altium_live_command(action="status"|"list_documents"|'
        '"export_step"|"export_bom") directly instead of retrying'
        " altium_run_script_and_export.'\n"
        + "      )\n"
        + "    else:\n"
        + "      out_payload['remediation'] = (\n"
        + "          f'Pre-existing Altium X2.EXE PID(s) {preexisting_x2_pids}'"
        " ' prevented unattended Client:Exit and may have blocked"
        " -RScriptingSystem:RunScript handoff (e.g., modal dialog, license"
        " prompt, or single-instance idle UI). Ask the user to dismiss any"
        " blocking dialog or close unused X2.EXE sessions, or use"
        " altium_live_command if the live Dispatcher bridge is running"
        " instead of retrying 180s script launches.'\n"
        + "      )\n"
        + "elif sentinel_detected:\n"
        + "  s_stat = str(sentinel_data.get('status') or 'ok')\n"
        + "  if s_stat.lower().startswith('error'):\n"
        + "    out_payload['status'] = 'error'\n"
        + "    out_payload['ok'] = False\n"
        + "    out_payload['error_code'] = 'altium_delphiscript_error'\n"
        + "    out_payload['error'] = f'Altium DelphiScript reported"
        " {s_stat}'\n"
        + "  else:\n"
        + "    out_payload['status'] = 'ok'\n"
        + "else:\n"
        + "  out_payload['status'] = 'ok' if rc == 0 else 'error'\n"
        + "print(json.dumps(out_payload))\n"
    )

    eff_runner_wait_s = (
        max(eff_sync_wait_s, eff_handoff_start_s)
        if eff_sync_wait_s is not None
        else eff_timeout_s
    )
    try:
      res = self._windows_runner(
          cfg, remote_runner, timeout_s=max(50.0, eff_runner_wait_s + 20.0)
      )
    except subprocess.TimeoutExpired as err:
      return {
          "status": "timeout",
          "ok": False,
          "error_category": "timeout",
          "adapter": ADAPTER_NAME,
          "strict_real_solve": STRICT_REAL_SOLVE,
          "error": (
              f"Altium Windows export bridge timed out after {err.timeout}s."
          ),
          "artifacts": [],
          "active_altium_sessions": [],
          "staged_from_linux": bool(project_zip_b64),
          "local_delphiscript_path": str(pas_local),
          "local_prjscr_path": str(prjscr_local),
      }
    if res.get("returncode") != 0:
      err_txt = (res.get("stderr") or "Windows export execution failed").strip()
      is_bridge_timeout = (
          "timed out" in err_txt.lower() or "timeout" in err_txt.lower()
      )
      out_err: dict[str, Any] = {
          "status": "timeout" if is_bridge_timeout else "error",
          "ok": False,
          "adapter": ADAPTER_NAME,
          "strict_real_solve": STRICT_REAL_SOLVE,
          "error": err_txt,
          "returncode": res.get("returncode"),
          "delphiscript_path": str(pas_local),
      }
      if is_bridge_timeout:
        out_err["error_category"] = "timeout"
        out_err["artifacts"] = []
        out_err["active_altium_sessions"] = []
      return out_err
    ok, remote_out = _parse_remote_stdout_json(
        res,
        "Windows export runner",
        empty_error="Empty response from Windows Altium export runner.",
        adapter=ADAPTER_NAME,
        ok=False,
    )
    if not ok:
      return remote_out
    remote_out["adapter"] = ADAPTER_NAME
    remote_out["strict_real_solve"] = STRICT_REAL_SOLVE
    remote_out["export_formats"] = valid_fmts
    remote_out["local_delphiscript_path"] = str(pas_local)
    remote_out["local_prjscr_path"] = str(prjscr_local)
    if project_zip_b64:
      remote_out["staged_from_linux"] = True
      remote_out["staged_archive_bytes"] = staged_archive_bytes
      remote_out["staged_file_count"] = len(staged_files)
    if remote_out.get("status") == "in_progress":
      active_jobs = getattr(self, "_active_export_jobs", None)
      if not isinstance(active_jobs, dict):
        active_jobs = {}
        self._active_export_jobs = active_jobs
      now_ep = time.time()
      prior_elapsed = max(0.0, float(remote_out.get("elapsed_s") or 0.0))
      started_ep = now_ep - prior_elapsed
      active_jobs[run_id] = {
          "job_id": run_id,
          "win_sandbox_dir": str(
              remote_out.get("sandbox_dir") or win_sandbox_dir
          ),
          "win_output_dir": str(remote_out.get("output_dir") or win_output_dir),
          "win_sentinel_path": str(
              remote_out.get("sentinel_path") or win_sentinel_path
          ),
          "win_started_sentinel_path": win_started_sentinel_path,
          "handoff_start_s": float(eff_handoff_start_s),
          "preexisting_x2_pids": list(
              remote_out.get("preexisting_x2_pids") or []
          ),
          "spawned_pid": remote_out.get("spawned_pid"),
          "detach_method": str(remote_out.get("detach_method") or ""),
          "allow_client_exit": bool(remote_out.get("client_exit_appended")),
          "valid_fmts": valid_fmts,
          "pas_local": str(pas_local),
          "prjscr_local": str(prjscr_local),
          "local_output_dir": str(local_run_dir),
          "pull_artifacts": not cfg.is_local_windows,
          "started_epoch": started_ep,
          "deadline_epoch": started_ep + max(30.0, eff_timeout_s),
          "timeout_s": eff_timeout_s,
      }
      self._persist_export_job(run_id, active_jobs[run_id])
      remote_out["job_id"] = run_id
      remote_out["poll_hint"] = (
          f"Call `altium_run_script_and_export(job_id={run_id!r})` in ~5s to"
          " collect completed Altium artifacts without interrupting X2.EXE."
      )
    _finalize_altium_export_result(
        remote_out,
        local_output_dir=str(local_run_dir),
    )
    return remote_out

  def ltspice_run_simulation(
      self,
      netlist_or_schematic: str = "",
      input_path: str = "",
      analysis_label: str = "sim",
      execution_target: str = "auto",
      timeout_s: float = 120.0,
      ascii_raw: bool = True,
  ) -> dict[str, Any]:
    """Runs real headless LTspice (`-b` batch mode) and parses `.log`/`.raw`.

    Strict real-solver passthrough: executes
    the real LTspice binary locally (native Windows, Linux wrapper, or Wine) or
    on the paired Windows workstation, then parses `.log` `.meas` directives and
    `.raw` waveform statistics. Never synthesizes or approximates SPICE values.

    Args:
      netlist_or_schematic: Raw SPICE netlist text (`.cir`) OR path to a
        `.cir`/`.sp`/`.net`/`.asc` file.
      input_path: Optional explicit path to a `.cir`/`.sp`/`.net`/`.asc` file.
      analysis_label: Base filename stem for generated `.cir`/`.log`/`.raw`
        files in the conversation scratch directory.
      execution_target: Where to run LTspice: `'auto'` (prefer local, fallback
        to paired Windows bridge), `'local'`, or `'windows'`.
      timeout_s: Maximum solver timeout in seconds (default 120).
      ascii_raw: If True (default), passes `-ascii` to LTspice so `.raw` output
        is written in portable ASCII format (binary `.raw` is also parsed).

    Returns:
      Structured simulation result with `.log` `.meas` values, warnings/errors,
      and `.raw` waveform summaries.
    """
    safe_label = _SAFE_ID_RE.sub("_", analysis_label.strip()) or "sim"
    run_stamp = datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y%m%d_%H%M%S_%f"
    )
    run_dir = pathlib.Path(self.scratch_dir) / f"ltspice_{safe_label}_{run_stamp}"
    run_dir.mkdir(parents=True, exist_ok=True)

    src_file: pathlib.Path | None = None
    explicit_in = input_path.strip()
    if explicit_in:
      cand = pathlib.Path(explicit_in).expanduser().resolve()
      if not cand.is_file():
        return {
            "status": "error",
            "adapter": ADAPTER_NAME,
            "strict_real_solve": STRICT_REAL_SOLVE,
            "error": f"LTspice input file not found: {cand}",
        }
      src_file = cand
    elif netlist_or_schematic.strip():
      raw_arg = netlist_or_schematic.strip()
      if "\n" not in raw_arg and os.path.isfile(os.path.expanduser(raw_arg)):
        src_file = pathlib.Path(raw_arg).expanduser().resolve()
      else:
        cir_path = run_dir / f"{safe_label}.cir"
        cir_text = raw_arg
        if ".end" not in cir_text.lower():
          cir_text = cir_text.rstrip() + "\n.end\n"
        cir_path.write_text(cir_text, encoding="utf-8")
        src_file = cir_path
    else:
      return {
          "status": "error",
          "adapter": ADAPTER_NAME,
          "strict_real_solve": STRICT_REAL_SOLVE,
          "error": (
              "Provide either `netlist_or_schematic` (SPICE netlist text or"
              " file path) or `input_path`."
          ),
      }

    # Copy external input file into run_dir so LTspice writes .log/.raw locally
    # without dirtying the user's source folder.
    if src_file.parent.resolve() != run_dir.resolve():
      staged_input = run_dir / src_file.name
      shutil.copy2(src_file, staged_input)
    else:
      staged_input = src_file

    target_mode = (execution_target or "auto").strip().lower()
    if target_mode not in ("auto", "local", "windows"):
      return {
          "status": "error",
          "adapter": ADAPTER_NAME,
          "error": "execution_target must be 'auto', 'local', or 'windows'.",
      }

    local_lt = self._local_ltspice_discoverer()
    if target_mode in ("auto", "local") and local_lt.get("available"):
      return self._run_ltspice_local(
          staged_input=staged_input,
          run_dir=run_dir,
          local_lt=local_lt,
          timeout_s=float(timeout_s),
          ascii_raw=bool(ascii_raw),
      )

    if target_mode in ("auto", "windows"):
      cfg = self._config_loader()
      ready, reason = _check_windows_bridge_ready(cfg)
      if ready:
        return self._run_ltspice_windows(
            cfg=cfg,
            staged_input=staged_input,
            run_dir=run_dir,
            timeout_s=float(timeout_s),
            ascii_raw=bool(ascii_raw),
        )
      if target_mode == "windows":
        return _bridge_not_ready_response(
            cfg,
            reason,
            next_step=(
                "Run `gemcad-connect` in Windows PowerShell/CMD to execute"
                " LTspice on your Windows workstation."
            ),
        )

    return {
        "status": "solver_unavailable",
        "adapter": ADAPTER_NAME,
        "strict_real_solve": STRICT_REAL_SOLVE,
        "error": (
            "No real LTspice executable found locally (native or Wine) and no"
            " live Windows bridge is connected. Strict real solver mode refuses"
            " to synthesize SPICE results."
        ),
        "local_probe": local_lt,
        "remediation": (
            "Install LTspice on your Windows Cloudtop and connect with"
            " `gemcad-connect`, install LTspice under Wine / set"
            " GEMCAD_LTSPICE_BIN, or explicitly request"
            " `ngspice_run_simulation` if open-source Ngspice is acceptable."
        ),
    }

  def _run_ltspice_local(
      self,
      *,
      staged_input: pathlib.Path,
      run_dir: pathlib.Path,
      local_lt: Mapping[str, Any],
      timeout_s: float,
      ascii_raw: bool,
  ) -> dict[str, Any]:
    """Executes local LTspice (native or Wine) in `-b` batch mode."""
    bin_path = str(local_lt["binary_path"])
    exec_mode = str(local_lt["execution_mode"])
    flags: list[str] = ["-b"]
    if ascii_raw:
      flags.append("-ascii")
    if exec_mode == "wine":
      wine_bin = str(local_lt["wine_binary"])
      cmd = [wine_bin, bin_path, *flags, str(staged_input)]
    else:
      cmd = [bin_path, *flags, str(staged_input)]

    t0 = time.monotonic()
    try:
      proc = subprocess.run(
          cmd,
          cwd=str(run_dir),
          stdin=subprocess.DEVNULL,
          check=False,
          capture_output=True,
          text=True,
          encoding="utf-8",
          errors="replace",
          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
          timeout=timeout_s,
      )
    except subprocess.TimeoutExpired:
      return {
          "status": "timeout",
          "adapter": ADAPTER_NAME,
          "strict_real_solve": STRICT_REAL_SOLVE,
          "solver_binary": bin_path,
          "execution_mode": exec_mode,
          "timeout_s": timeout_s,
          "input_file": str(staged_input),
      }
    except (OSError, UnicodeDecodeError) as err:
      return {
          "status": "error",
          "adapter": ADAPTER_NAME,
          "strict_real_solve": STRICT_REAL_SOLVE,
          "solver_binary": bin_path,
          "execution_mode": exec_mode,
          "error": str(err),
      }
    wall_s = round(time.monotonic() - t0, 3)

    return self._collect_ltspice_outputs(
        staged_input=staged_input,
        run_dir=run_dir,
        solver_binary=bin_path,
        execution_mode=exec_mode,
        returncode=proc.returncode,
        stdout=proc.stdout or "",
        stderr=proc.stderr or "",
        wall_time_s=wall_s,
    )

  def _run_ltspice_windows(
      self,
      *,
      cfg: windows_bootstrap.GemCadConfig,
      staged_input: pathlib.Path,
      run_dir: pathlib.Path,
      timeout_s: float,
      ascii_raw: bool,
  ) -> dict[str, Any]:
    """Executes LTspice `-b` on the paired Windows workstation and fetches outputs."""
    input_b64 = base64.b64encode(staged_input.read_bytes()).decode("ascii")
    remote_code = script_loader.render_python_script(
        "altium_ltspice_run.py",
        config={
            "filename": staged_input.name,
            "input_b64": input_b64,
            "ascii_raw": ascii_raw,
            "timeout_s": timeout_s,
        },
        subdir="remote_scripts",
        anchor_file=__file__,
    )

    t0 = time.monotonic()
    res = self._windows_runner(
        cfg, remote_code, timeout_s=max(60.0, timeout_s + 30.0)
    )
    wall_s = round(time.monotonic() - t0, 3)
    if res.get("returncode") != 0:
      return {
          "status": "error",
          "adapter": ADAPTER_NAME,
          "strict_real_solve": STRICT_REAL_SOLVE,
          "execution_mode": "windows_bridge",
          "error": (res.get("stderr") or "Windows LTspice bridge error").strip(),
      }
    ok, remote_out = _parse_remote_stdout_json(
        res,
        "Windows LTspice runner",
        empty_error="Empty output from Windows LTspice runner.",
        adapter=ADAPTER_NAME,
    )
    if not ok:
      return remote_out
    if remote_out.get("status") == "solver_unavailable":
      remote_out["adapter"] = ADAPTER_NAME
      remote_out["strict_real_solve"] = STRICT_REAL_SOLVE
      return remote_out

    stem = staged_input.with_suffix("")
    if remote_out.get("log_b64"):
      stem.with_suffix(".log").write_bytes(
          base64.b64decode(remote_out["log_b64"])
      )
    if remote_out.get("raw_b64"):
      stem.with_suffix(".raw").write_bytes(
          base64.b64decode(remote_out["raw_b64"])
      )

    return self._collect_ltspice_outputs(
        staged_input=staged_input,
        run_dir=run_dir,
        solver_binary=str(remote_out.get("solver_binary") or ""),
        execution_mode="windows_bridge",
        returncode=int(remote_out.get("returncode", 0)),
        stdout=str(remote_out.get("stdout") or ""),
        stderr=str(remote_out.get("stderr") or ""),
        wall_time_s=wall_s,
    )

  def _collect_ltspice_outputs(
      self,
      *,
      staged_input: pathlib.Path,
      run_dir: pathlib.Path,
      solver_binary: str,
      execution_mode: str,
      returncode: int,
      stdout: str,
      stderr: str,
      wall_time_s: float,
  ) -> dict[str, Any]:
    """Parses `.log` and `.raw` artifacts produced by LTspice."""
    stem = staged_input.with_suffix("")
    log_path = stem.with_suffix(".log")
    raw_path = stem.with_suffix(".raw")

    log_parsed: dict[str, Any] = {
        "circuit": "",
        "elapsed_time_s": None,
        "measurements": {},
        "measurement_count": 0,
        "warnings": [],
        "errors": [],
    }
    log_excerpt = ""
    if log_path.is_file():
      raw_log_bytes = log_path.read_bytes()
      if raw_log_bytes.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in raw_log_bytes[:64]:
        log_text = raw_log_bytes.decode("utf-16", errors="replace")
      else:
        log_text = raw_log_bytes.decode("utf-8", errors="replace")
      log_parsed = parse_ltspice_log(log_text)
      log_excerpt = log_text[:2000]

    raw_summary: dict[str, Any] = {}
    if raw_path.is_file():
      raw_summary = parse_ltspice_raw(str(raw_path))

    has_errors = bool(returncode != 0 or log_parsed.get("errors"))
    self.last_ltspice_sim = str(staged_input)

    return {
        "status": "error" if has_errors else "ok",
        "adapter": ADAPTER_NAME,
        "strict_real_solve": STRICT_REAL_SOLVE,
        "solver_binary": solver_binary,
        "execution_mode": execution_mode,
        "returncode": returncode,
        "wall_time_s": wall_time_s,
        "run_dir": str(run_dir),
        "input_file": str(staged_input),
        "log_file": str(log_path) if log_path.is_file() else "",
        "raw_file": str(raw_path) if raw_path.is_file() else "",
        "circuit": log_parsed["circuit"],
        "elapsed_time_s": log_parsed["elapsed_time_s"],
        "measurements": log_parsed["measurements"],
        "measurement_count": log_parsed["measurement_count"],
        "warnings": log_parsed["warnings"],
        "errors": log_parsed["errors"],
        "raw_summary": raw_summary,
        "log_excerpt": log_excerpt,
        "stdout": stdout[:500],
        "stderr": stderr[:500],
    }

  def altium_live_command(
      self,
      action: str,
      params: Mapping[str, Any] | None = None,
      project_path: str = "",
      ipc_dir: str = "",
      mode: str = "live",
      backup_before_edit: bool = True,
      allow_managed_edit: bool = False,
      timeout_s: float = 30.0,
  ) -> dict[str, Any]:
    r"""Dispatches a curated verb to GemCAD's live Altium `Dispatcher.pas` bridge.

    Eliminates LLM-authored DelphiScript for routine inspection, cross-probing,
    exports, and guarded local edits by exchanging atomic `request.<id>.ini` ->
    `response.<id>.json` messages with `gemcad_altium_dispatcher.pas` running
    inside an active Altium Designer (`X2.EXE`) window.

    Args:
      action: Curated verb from `ALTIUM_LIVE_ALL_ACTIONS` (read-only:
        `'install_dispatcher'`, `'status'`, `'ping'`, `'get_session_state'`,
        `'list_documents'`, `'list_components'`, `'list_nets'`, `'list_rules'`,
        `'get_board_info'`, `'cross_probe_select'`, `'capture_screenshot'`,
        `'stop_dispatcher'`; export/check: `'run_drc'`, `'export_step'`,
        `'export_bom'`, `'export_gerber'`, `'export_ipc2581'`; guarded edits:
        `'move_component'`, `'rotate_component'`, `'set_component_parameter'`,
        `'save_document'`).
      params: Optional flat key-value parameters for the action (e.g.
        `{"designator": "U1", "x_mm": 25.0, "y_mm": 12.5}`).
      project_path: Optional project path used for managed-PLM / Altium 365
        mutation safety checks before mutating actions.
      ipc_dir: Optional Windows IPC folder override (defaults to
        `C:\cad_pool\gemcad_altium_ipc` when present and writable, falling back
        to `%LOCALAPPDATA%\GemCAD\altium_ipc` on local Windows).
      mode: `'live'` (default; execute over Windows bridge) or `'dry_run'`
        (generate dispatcher script / `.ini` request locally without touching
        Windows).
      backup_before_edit: When True (default), snapshots active project files to
        `C:\cad_pool\gemcad_altium_backups\` (or
        `%LOCALAPPDATA%\GemCAD\altium_backups\` on local Windows when
        `C:\cad_pool` is absent or not writable) before applying mutating verbs.
      allow_managed_edit: When False (default), blocks mutating verbs on Altium
        365 / ENOVIA / SVN / read-only projects so checked-in designs are never
        modified out-of-band.
      timeout_s: Wait timeout in seconds for the live dispatcher response.

    Returns:
      Structured response dictionary from the live dispatcher or dry-run plan.
    """
    act = (action or "").strip().lower()
    if act not in ALTIUM_LIVE_ALL_ACTIONS:
      return {
          "status": "error",
          "adapter": ADAPTER_NAME,
          "error": (
              f"Unsupported live action {action!r}. Supported:"
              f" {sorted(ALTIUM_LIVE_ALL_ACTIONS)}"
          ),
      }

    norm_mode = (mode or "live").strip().lower()
    if norm_mode not in ("live", "dry_run"):
      return {
          "status": "error",
          "adapter": ADAPTER_NAME,
          "error": f"Unsupported mode {mode!r}; use 'live' or 'dry_run'.",
      }

    cfg_probe: windows_bootstrap.GemCadConfig | None = None
    is_local_win = _is_windows_os()
    if is_local_win:
      cfg_probe = self._config_loader()
      if cfg_probe.windows_host and not cfg_probe.is_local_windows:
        is_local_win = False
    target_ipc_dir = _resolve_windows_live_ipc_dir(
        ipc_dir, is_local_windows=is_local_win
    )
    is_mutating = act in ALTIUM_LIVE_MUTATING_ACTIONS
    effective_proj = project_path.strip() or self.last_project_path

    # Managed-PLM / Altium 365 / SVN / read-only mutation safety guard.
    managed_check: dict[str, Any] = {}
    if is_mutating and effective_proj:
      managed_check = inspect_managed_environment(effective_proj)
      if managed_check.get("is_managed") and not allow_managed_edit:
        return {
            "status": "blocked_managed_project",
            "adapter": ADAPTER_NAME,
            "action": act,
            "project_path": effective_proj,
            "managed_environment": managed_check,
            "error": (
                f"Blocked live mutating action `{act}` on managed/server-backed"
                f" Altium project ({', '.join(managed_check['systems'])})."
            ),
            "remediation": (
                "Check out the document in Altium 365 / ENOVIA / SVN and pass"
                " `allow_managed_edit=True`, or use"
                " `altium_run_script_and_export(mode='working_copy')` for"
                " non-destructive sandbox runs."
            ),
        }

    def _runner_failure_payload(
        res: Mapping[str, Any], default_bstat: str
    ) -> dict[str, Any]:
      bstat = str(res.get("bridge_status") or default_bstat)
      err_txt = str(res.get("stderr") or bstat).strip()[:500]
      is_explicit_timeout = bool(res.get("timed_out"))
      is_timeout_text = is_explicit_timeout or ("timed out" in err_txt.lower())
      out_err: dict[str, Any] = {
          "status": (
              "needs_ssh_reconnect"
              if bstat == "needs_ssh_reconnect"
              else ("timeout" if is_explicit_timeout else "error")
          ),
          "action": act,
          "error": err_txt,
      }
      if is_timeout_text and bstat != "needs_ssh_reconnect":
        out_err["error_category"] = "timeout"
      return out_err

    if act == "install_dispatcher":
      pas_code, prjscr_text = generate_altium_live_dispatcher_delphiscript(
          ipc_win_dir=target_ipc_dir
      )
      local_stage = pathlib.Path(self.scratch_dir) / "altium_live_dispatcher"
      local_stage.mkdir(parents=True, exist_ok=True)
      local_pas = local_stage / "gemcad_altium_dispatcher.pas"
      local_prjscr = local_stage / "gemcad_altium_dispatcher.PrjScr"
      local_pas.write_text(pas_code, encoding="utf-8")
      local_prjscr.write_text(prjscr_text, encoding="utf-8")
      win_pas_path = _join_windows_path(
          target_ipc_dir, "gemcad_altium_dispatcher.pas"
      )
      win_prjscr_path = _join_windows_path(
          target_ipc_dir, "gemcad_altium_dispatcher.PrjScr"
      )
      launch_steps = (
          "In Altium Designer: File -> Run Script -> Browse ->"
          f" {win_prjscr_path} -> StartGemCadDispatcher"
      )
      if norm_mode == "dry_run":
        return {
            "status": "ok",
            "mode": "dry_run",
            "action": act,
            "dispatcher_version": ALTIUM_DISPATCHER_VERSION,
            "ipc_dir": target_ipc_dir,
            "local_pas_path": str(local_pas),
            "local_prjscr_path": str(local_prjscr),
            "launch_instructions": launch_steps,
        }

      cfg = cfg_probe if cfg_probe is not None else self._config_loader()
      pas_b64 = base64.b64encode(pas_code.encode("utf-8")).decode("ascii")
      prj_b64 = base64.b64encode(prjscr_text.encode("utf-8")).decode("ascii")
      win_install_py = script_loader.render_python_script(
          "altium_live_install.py",
          config={
              "ipc_dir": target_ipc_dir,
              "pas_b64": pas_b64,
              "prj_b64": prj_b64,
          },
          subdir="remote_scripts",
          anchor_file=__file__,
          preamble_sources=(_WIN32_PRIVATE_ACL_PREAMBLE,),
      )
      res = self._windows_runner(cfg, win_install_py, timeout_s=45.0)
      if res.get("returncode") != 0:
        err_payload = _runner_failure_payload(res, "windows_install_failed")
        err_payload.update({
            "local_pas_path": str(local_pas),
            "local_prjscr_path": str(local_prjscr),
            "remediation": (
                "Verify SSH bridge health via `altium_session_info` or copy"
                " `local_pas_path` and `local_prjscr_path` into"
                f" {target_ipc_dir}."
            ),
        })
        return err_payload
      return {
          "status": "ok",
          "mode": "live",
          "action": act,
          "dispatcher_version": ALTIUM_DISPATCHER_VERSION,
          "ipc_dir": target_ipc_dir,
          "windows_pas_path": win_pas_path,
          "windows_prjscr_path": win_prjscr_path,
          "launch_instructions": launch_steps,
      }

    if act == "status":
      win_probe = self._probe_windows_altium(
          probe_remote=(norm_mode != "dry_run"), force_refresh=True
      )
      live_disp = dict(win_probe.get("live_dispatcher") or {})
      return {
          "status": "ok",
          "action": "status",
          "ipc_dir": target_ipc_dir,
          "live_dispatcher": live_disp,
          "bridge_status": win_probe.get("bridge_status", "not_probed"),
      }

    # Build plain KEY=VALUE .ini payload (safe across AD 21..AD 25).
    req_id = datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y%m%d_%H%M%S_%f"
    )
    kv_lines = [f"action={act}"]
    for k, v in sorted((params or {}).items()):
      safe_k = _SAFE_ID_RE.sub("_", str(k).strip())
      if not safe_k:
        continue
      safe_v = str(v).replace("\r", " ").replace("\n", " ")
      kv_lines.append(f"{safe_k}={safe_v}")
    ini_payload = "\n".join(kv_lines) + "\n"

    if norm_mode == "dry_run":
      return {
          "status": "ok",
          "mode": "dry_run",
          "action": act,
          "request_id": req_id,
          "ipc_dir": target_ipc_dir,
          "is_mutating": is_mutating,
          "backup_before_edit": bool(is_mutating and backup_before_edit),
          "ini_payload": ini_payload,
          "managed_environment": managed_check,
      }

    cfg = cfg_probe if cfg_probe is not None else self._config_loader()
    ini_b64 = base64.b64encode(ini_payload.encode("utf-8")).decode("ascii")
    do_backup = bool(is_mutating and backup_before_edit)
    wait_s = max(2.0, min(120.0, float(timeout_s)))

    target_backup_dir = _resolve_windows_live_backup_dir(
        is_local_windows=is_local_win
    )
    allow_backup_fallback = not bool(
        os.environ.get("GEMCAD_ALTIUM_BACKUP_DIR", "").strip()
    )

    win_dispatch_py = script_loader.render_python_script(
        "altium_live_dispatch.py",
        config={
            "ipc_dir": target_ipc_dir,
            "req_id": req_id,
            "act": act,
            "do_backup": do_backup,
            "backup_root": target_backup_dir,
            "allow_backup_fallback": allow_backup_fallback,
            "wait_s": wait_s,
            "ini_b64": ini_b64,
        },
        subdir="remote_scripts",
        anchor_file=__file__,
        preamble_sources=(_WIN32_PRIVATE_ACL_PREAMBLE,),
    )

    res = self._windows_runner(cfg, win_dispatch_py, timeout_s=wait_s + 15.0)
    if res.get("returncode") != 0:
      return _runner_failure_payload(res, "windows_dispatch_failed")

    ok, outer = _parse_remote_stdout_json(
        res,
        "Windows live bridge",
        empty_error="Empty output from Windows live Altium dispatcher bridge.",
        action=act,
    )
    if not ok:
      return outer

    if outer.get("status") == "dispatcher_busy":
      in_flight = list(outer.get("in_flight_requests") or [])
      hb_age = outer.get("heartbeat_age_s")
      return {
          "status": "session_busy",
          "ok": True,
          "busy": True,
          "busy_reason": "altium_dispatcher_busy",
          "wait_for_user": False,
          "recommended_poll_after_s": 5,
          "error_code": "altium_dispatcher_busy",
          "action": act,
          "ipc_dir": target_ipc_dir,
          "backup_dir": outer.get("backup_dir", ""),
          "heartbeat_age_s": hb_age,
          "in_flight_requests": in_flight,
          "error": (
              "Altium Designer live dispatcher (`gemcad_altium_dispatcher.pas`)"
              f" is alive (heartbeat age {hb_age}s) and busy executing another"
              " command."
          ),
          "remediation": (
              "Wait a few seconds for the active Altium command to finish and"
              " poll again."
          ),
      }

    if outer.get("status") == "dispatcher_timeout":
      fast_failed = bool(outer.get("fast_failed"))
      hb_age = outer.get("heartbeat_age_s")
      if fast_failed:
        err_msg = (
            "Altium Designer live dispatcher (`gemcad_altium_dispatcher.pas`)"
            " is not running (heartbeat missing or stale"
            + (f", age {hb_age}s" if hb_age is not None else "")
            + "); skipped wait."
        )
      else:
        err_msg = (
            f"Timed out after {wait_s:.1f}s waiting for"
            " `gemcad_altium_dispatcher.pas` inside Altium Designer."
        )
      return {
          "status": "dispatcher_not_running",
          "action": act,
          "ipc_dir": target_ipc_dir,
          "backup_dir": outer.get("backup_dir", ""),
          "fast_failed": fast_failed,
          "heartbeat_age_s": hb_age,
          "error": err_msg,
          "remediation": (
              "Run `altium_live_command(action='install_dispatcher')`, then in"
              " Altium choose File -> Run Script ->"
              f" {target_ipc_dir}\\gemcad_altium_dispatcher.PrjScr ->"
              " StartGemCadDispatcher."
          ),
      }

    resp_inner = outer.get("response") or {}
    return {
        "status": str(resp_inner.get("status") or "ok"),
        "action": act,
        "request_id": req_id,
        "ipc_dir": target_ipc_dir,
        "backup_dir": outer.get("backup_dir", ""),
        "response": resp_inner,
    }

  def close(self) -> None:
    """Releases per-conversation in-memory state."""
    return None


class AltiumAdapter(adapter_protocol.ManagedSessionAdapterBase[_AltiumSession]):
  """GemCAD `EngineeringAdapter` for Altium Designer + LTspice."""

  _TOOL_METHOD_NAMES = ALTIUM_TOOL_NAMES
  _REAP_SKIP_NONPOSITIVE_TTL = True
  _SESSION_CONTROL_REJECT_UNKNOWN = True
  _UNKNOWN_ACTION_LABEL = "Altium"

  def __init__(
      self,
      *,
      config_path: str = "",
      idle_release_s: float = DEFAULT_IDLE_RELEASE_S,
      scratch_root_override: str = "",
      windows_runner: Callable[..., dict[str, Any]] = _run_windows_python,
      local_ltspice_discoverer: Callable[[], dict[str, Any]] = (
          discover_local_ltspice
      ),
      probe_cache_ttl_s: float = DEFAULT_WINDOWS_PROBE_CACHE_TTL_S,
  ) -> None:
    self._explicit_config_path = config_path
    self._scratch_root = _resolve_sessions_root(scratch_root_override)
    self._windows_runner = windows_runner
    self._local_ltspice_discoverer = local_ltspice_discoverer
    self._probe_cache_ttl_s = max(0.0, float(probe_cache_ttl_s))
    self._config = windows_bootstrap.load_gemcad_config(
        config_path, allow_benchmark_autodetect=False
    )
    self._init_managed_sessions(idle_release_s=idle_release_s)

  @property
  def name(self) -> str:
    return ADAPTER_NAME

  @property
  def display_name(self) -> str:
    return ADAPTER_DISPLAY_NAME

  @property
  def description(self) -> str:
    host_label = self._config.windows_host or "your Windows workstation"
    return (
        "6-tool Altium Designer + LTspice ECAD/SPICE adapter for `.PrjPcb` /"
        " `.SchDoc` / `.PcbDoc` / `.DbLib` inspection (with optional headless"
        " Linux Altium-to-KiCad conversion), safe working-copy DelphiScript /"
        " `.OutJob` exports, a reviewed persistent DelphiScript live dispatcher"
        f" bridge on {host_label}, and strict real headless LTspice (`-b`)"
        " analog circuit simulation."
    )

  def _load_config(self) -> windows_bootstrap.GemCadConfig:
    self._config = windows_bootstrap.load_gemcad_config(
        self._explicit_config_path, allow_benchmark_autodetect=False
    )
    return self._config

  def _conversation_scratch_dir(self, conversation_id: str) -> str:
    return self._conversation_subdir(
        self._scratch_root, conversation_id, max_len=48
    )

  def _make_session(self, conversation_id: str) -> _AltiumSession:
    return _AltiumSession(
        conversation_id=conversation_id,
        scratch_dir=self._conversation_scratch_dir(conversation_id),
        config_loader=self._load_config,
        windows_runner=self._windows_runner,
        local_ltspice_discoverer=self._local_ltspice_discoverer,
        probe_cache_ttl_s=self._probe_cache_ttl_s,
    )

  def call_tool(
      self,
      conversation_id: str,
      tool_name: str,
      arguments: Mapping[str, Any],
  ) -> dict[str, Any]:
    if not self.owns_tool(tool_name):
      return {
          "status": "error",
          "error": f"AltiumAdapter does not own tool {tool_name!r}.",
      }
    managed = self._touch_session(conversation_id)
    fn = getattr(managed.session, tool_name)
    filtered = registry.coerce_tool_arguments(fn, arguments)
    result = fn(**filtered)
    return result if isinstance(result, dict) else {"result": result}

  def setup(
      self,
      conversation_id: str,
      params: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Runs Altium Designer + LTspice preflight and Windows bridge check."""
    probe_remote = bool(params.get("probe_remote", True))
    cfg = self._load_config()
    raw_host = str(
        params.get("workstation") or params.get("windows_host") or ""
    ).strip()
    if raw_host and hasattr(
        windows_bootstrap, "detect_glinux_host_for_windows_setup"
    ):
      cloudtop_mocked = (
          getattr(
              windows_bootstrap._list_user_cloudtop_instances, "__name__", ""  # pylint: disable=protected-access
          )
          != "_list_user_cloudtop_instances"
      )
      probe_ct = (not bool(self._explicit_config_path)) or cloudtop_mocked
      is_linux, checked_host, linux_src, detected_gwindows = (
          windows_bootstrap.detect_glinux_host_for_windows_setup(
              raw_host, probe_cloudtop=probe_ct
          )
      )
      if is_linux:
        rej = windows_bootstrap.build_glinux_host_rejection_report(
            cfg,
            rejected_host=checked_host,
            detection_source=linux_src,
            detected_gwindows_hosts=detected_gwindows,
            requested_adapter=self.name,
        )
        return {
            **rej,
            "adapter": self.name,
            "display_name": self.display_name,
        }
    managed = self._get_or_create_session(conversation_id)
    force_refresh = bool(params.get("force_refresh", False))
    info = managed.session.altium_session_info(
        probe_remote=probe_remote, force_refresh=force_refresh
    )
    audit = managed.session.altium_entitlement_audit(
        probe_remote=probe_remote, force_refresh=False
    )
    return {
        "status": info.get("status", "ok"),
        "adapter": self.name,
        "display_name": self.display_name,
        "config": cfg.to_dict(),
        "session_info": info,
        "entitlement_audit": audit,
        "ready_for_local_inspection": True,
        "ready_for_ltspice": bool(
            audit["ltspice_availability"].get("ready_now", False)
        ),
        "ready_for_altium_export": bool(
            info["altium_installation"].get("installed", False)
        ),
    }

  def _session_control_ensure_tunnel(
      self, conversation_id: str
  ) -> dict[str, Any]:

    def _clear_probe_cache() -> None:
      managed = self._sessions.get(conversation_id)
      if managed is not None and hasattr(managed.session, "_probe_cache"):
        managed.session._probe_cache = None  # pylint: disable=protected-access

    return windows_bootstrap.run_adapter_ensure_tunnel_action(
        self.name,
        lambda: self.status(
            conversation_id=conversation_id, probe_workers=True
        ),
        config_loader=self._load_config,
        clear_cache_fn=_clear_probe_cache,
    )

  def _session_control_release(
      self, conversation_id: str, was_active: bool
  ) -> dict[str, Any]:
    return {
        "status": "ok",
        "action": "release",
        "adapter": self.name,
        "conversation_id": conversation_id,
        "was_active": was_active,
    }

  def _session_control_reload_tools(self) -> dict[str, Any]:
    self._rebuild_tool_schemas()
    return {
        "status": "ok",
        "action": "reload_tools",
        "adapter": self.name,
        "tool_names": sorted(self._tool_names),
    }

  def status(
      self,
      conversation_id: str = "default",
      probe_workers: bool = True,
  ) -> dict[str, Any]:
    """Returns live Altium/LTspice readiness, config, and session metadata."""
    cfg = self._load_config()
    local_lt = self._local_ltspice_discoverer()
    managed = self._sessions.get(conversation_id)
    active_session: dict[str, Any] = {"active": False}
    if managed is not None:
      active_session = {
          "active": not managed.idle_auto_released,
          "scratch_dir": managed.session.scratch_dir,
          "last_project_path": managed.session.last_project_path,
          "last_ltspice_sim": managed.session.last_ltspice_sim,
          "idle_seconds": round(
              time.monotonic() - managed.last_used_monotonic, 1
          ),
      }

    bridge_ready, bridge_reason = _check_windows_bridge_ready(cfg)
    return {
        "adapter": self.name,
        "display_name": self.display_name,
        "config": cfg.to_dict(),
        "strict_real_solve": STRICT_REAL_SOLVE,
        "tool_count": len(self._tool_schemas),
        "tools": [t["name"] for t in self._tool_schemas],
        "windows_bridge": {
            "ready": bridge_ready,
            "status": bridge_reason,
            "windows_host": cfg.windows_host,
        },
        "ltspice_local": local_lt,
        "probe_workers_requested": bool(probe_workers),
        "active_session": active_session,
    }

  def extract_model_snapshot(
      self,
      conversation_id: str,
      *,
      detail_level: str = "auto",
      component_filter: str = "",
      max_faces: int = 2000,
  ) -> dict[str, Any]:
    """Extracts the latest converted `.kicad_pcb` or exported `.step` artifact."""
    del detail_level, component_filter
    managed = self._touch_session(conversation_id)
    scratch = pathlib.Path(managed.session.scratch_dir)
    if not scratch.is_dir():
      return {
          "status": "error",
          "ok": False,
          "error": "No Altium scratch artifacts exist yet.",
      }
    # pylint: disable=g-import-not-at-top
    import model_db as _mdb
    # pylint: enable=g-import-not-at-top
    cands = sorted(
        (
            p
            for p in scratch.rglob("*")
            if p.is_file()
            and p.suffix.lower() in (".kicad_pcb", ".step", ".stp")
        ),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for cand in cands:
      ext = cand.suffix.lower()
      if ext == ".kicad_pcb":
        snap = _mdb.extract_kicad_pcb_to_snapshot(str(cand))
        if snap is not None:
          return snap
      elif ext in (".step", ".stp"):
        snap = _mdb.extract_step_to_snapshot(str(cand), max_faces=max_faces)
        if snap is not None:
          return snap
    return {
        "status": "error",
        "ok": False,
        "error": (
            "No indexable .kicad_pcb or .step/.stp artifact found in the active"
            " Altium session; run altium_inspect_project_and_bom with"
            " headless_convert_to_kicad=True or altium_run_script_and_export"
            " first."
        ),
    }
