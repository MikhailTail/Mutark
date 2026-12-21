"""GemCAD MCP stdio server and stateful CLI dispatcher.

Exposes registered `EngineeringAdapter` backends (starting with `solidworks`,
backed directly by `tool_harness/sw_stateful_tools.py` plus guided setup in
`windows_bootstrap.py`) over:
  1. Model Context Protocol (MCP) JSON-RPC 2.0 stdio transport (for Antigravity's
     Language Server via `plugins/gemcad/mcp_config.json`).
  2. Stateful per-session Unix-socket CLI calls (`--call_tool=...`) so tools
     can also be tested or driven directly from a shell without restarting
     Antigravity.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import os
import sys
from typing import Any

_WINDOWS_DLL_DIR_HANDLES: list[Any] = []


def _bootstrap_windows_conda_dll_dirs(
    *,
    platform: str | None = None,
    prefixes: Sequence[str] | None = None,
    add_dll_directory: Callable[[str], Any] | None = None,
    handles: list[Any] | None = None,
) -> list[str]:
  """Registers Conda `Library/bin` DLL dirs on Windows before C extensions.

  Python 3.8+ on Windows ignores `PATH` when loading extension DLLs
  (`LOAD_LIBRARY_SEARCH_DEFAULT_DIRS`), so unactivated Conda interpreters and
  Conda-backed venvs fail loading `_ctypes.pyd` (`libffi`), `_hashlib.pyd`,
  `_bz2.pyd`/`_lzma.pyd` (via `shutil`), and `_sqlite3.pyd` unless
  `<prefix>/Library/bin` is registered via `os.add_dll_directory` with handles
  retained for the process lifetime.

  Args:
    platform: Target platform string (defaults to `sys.platform`).
    prefixes: Python prefix directories to check (defaults to `sys.prefix` and
      `sys.base_prefix`).
    add_dll_directory: Optional callable overriding `os.add_dll_directory` (for
      tests).
    handles: Optional list to retain returned directory handles (defaults to
      `_WINDOWS_DLL_DIR_HANDLES`).

  Returns:
    List of `Library/bin` directory paths successfully registered.
  """
  target_platform = sys.platform if platform is None else platform
  if target_platform != "win32":
    return []
  register_fn = (
      getattr(os, "add_dll_directory", None)
      if add_dll_directory is None
      else add_dll_directory
  )
  if register_fn is None:
    return []
  raw_prefixes = (
      (sys.prefix, getattr(sys, "base_prefix", ""))
      if prefixes is None
      else prefixes
  )
  target_handles = _WINDOWS_DLL_DIR_HANDLES if handles is None else handles
  seen: set[str] = set()
  registered: list[str] = []
  for prefix in raw_prefixes:
    if not prefix:
      continue
    dll_dir = os.path.join(prefix, "Library", "bin")
    norm_key = os.path.normcase(os.path.abspath(dll_dir))
    if norm_key in seen or not os.path.isdir(dll_dir):
      continue
    seen.add(norm_key)
    try:
      handle = register_fn(dll_dir)
    except OSError:
      continue
    if handle is not None:
      target_handles.append(handle)
    registered.append(dll_dir)
  return registered


_bootstrap_windows_conda_dll_dirs()

# pylint: disable=g-import-not-at-top,g-bad-import-order
import atexit
import base64
from concurrent import futures
import ctypes
import dataclasses
import hashlib
import hmac
import importlib
import importlib.util
import json
import math
import pathlib
import queue
import re
import secrets
import selectors
# Kept on module namespace for tests patching `gemcad_mcp_server.shutil`.
import shutil  # pylint: disable=unused-import
import socket
import subprocess
import tempfile
import threading
import time
import traceback
import types
import uuid
# pylint: enable=g-import-not-at-top,g-bad-import-order

try:
  from absl import app  # type: ignore[import-not-found]
  from absl import flags  # type: ignore[import-not-found]

  _HAS_ABSL = True
except ImportError:
  app = None  # type: ignore[assignment]
  flags = None  # type: ignore[assignment]
  _HAS_ABSL = False


def _register_google3_package_aliases(
    server_dir: str,
    parent_dir: str,
    target_sys_modules: dict[str, types.ModuleType] | None = None,
) -> list[str]:
  """Registers `google3.learning...physical_engineering.*` aliases if absent.

  Internal non-Blaze launch paths (`bin/gemcad_mcp`, Windows SSH cache, and
  `install_plugin.py` staged `runtime/`) run without a `google3` root on
  `sys.path`. Registering lightweight package-path modules allows standard
  `from google3.learning.gemini.infotasks.physical_engineering...` imports to
  resolve against local sibling/runtime directories without per-file shims.

  Args:
    server_dir: Directory containing `gemcad_mcp_server.py`.
    parent_dir: Parent directory of `server_dir`.
    target_sys_modules: Optional module dict to populate instead of
      `sys.modules` (for tests).

  Returns:
    List of newly registered package module names.
  """
  registered: list[str] = []
  return registered


def _bootstrap_standalone_sys_path(
    server_file: str = __file__,
    target_sys_path: list[str] | None = None,
) -> list[str]:
  """Adds bundled standalone runtime sibling dirs to `sys.path` if present.

  Ensures `python3 -B runtime/gemcad_mcp_server.py --direct-worker` exposes all
  bundled tools cleanly without requiring an external `PYTHONPATH`. Also
  registers `google3.learning.gemini.infotasks.physical_engineering.*` package
  aliases when running internally outside Blaze without a `google3` root.

  Args:
    server_file: Path to `gemcad_mcp_server.py` (defaults to `__file__`).
    target_sys_path: Optional list to mutate instead of `sys.path` (for tests).

  Returns:
    List of directory paths newly added to `target_sys_path`.
  """
  paths = sys.path if target_sys_path is None else target_sys_path
  server_dir = os.path.dirname(os.path.realpath(server_file))
  parent_dir = os.path.dirname(server_dir)
  if target_sys_path is None:
    _register_google3_package_aliases(server_dir, parent_dir)
  sibling_dirs: list[str] = []
  for rel in ("cad_viewer", "tool_harness", "harness"):
    cand = os.path.join(server_dir, rel)
    if os.path.isdir(cand):
      sibling_dirs.append(cand)
  if not sibling_dirs:
    return []
  added: list[str] = []
  insert_at = 0
  if server_dir not in paths:
    paths.insert(0, server_dir)
    added.append(server_dir)
    insert_at = 1
  else:
    insert_at = paths.index(server_dir) + 1
  for cand in sibling_dirs:
    if cand not in paths:
      paths.insert(insert_at, cand)
      added.append(cand)
      insert_at += 1
  return added


_bootstrap_standalone_sys_path()

# pylint: disable=g-import-not-at-top
import allegro_adapter
import altium_adapter
import autodesk_adapter
import cad_api_index
import cae_bim_id_adapter
import catia_adapter
import corp_overlay
import creo_adapter
import feature_flags
import gemcad_mcp_supervisor
import mcp_host_and_egress
import mcp_model_db_handler
import mcp_status_enrichment
import model_db
import nx_adapter
import onshape_adapter
import opensource_cad_adapter
import plm_adapter
import registry
import sandbox_cleanup
import secret_store
import solidworks_adapter
import step_checker
import tool_landscape
import usage_telemetry
import viewer_bridge
import windows_bootstrap

# pylint: enable=g-import-not-at-top

OPTIONAL_EXTENSION_MODULES: tuple[str, ...] = (
    "connector_engine",
    "dcdc_sizer",
    "touchstone_analyzer",
)


def load_optional_extension(module_name: str) -> Any:
  """Optionally imports a GemCAD extension module, returning `None` if absent.

  Used to keep Phase 2 modules (`connector_engine`, `dcdc_sizer`,
  `touchstone_analyzer`) cleanly pluggable across Blaze and standalone zips
  without requiring hard build dependencies when omitted.

  Args:
    module_name: Short module name under `gemcad/` (e.g. `"connector_engine"`).

  Returns:
    Imported module object, or `None` if unavailable.
  """
  cleaned = (module_name or "").strip()
  if not cleaned or not cleaned.replace("_", "").isalnum():
    return None
  for target in (
      (
          "google3.learning.gemini.infotasks.physical_engineering.gemcad."
          f"{cleaned}"
      ),
      cleaned,
      f"gemcad.{cleaned}",
  ):
    try:
      return importlib.import_module(target)
    except ImportError:
      continue
  return None


connector_engine: Any = load_optional_extension("connector_engine")
dcdc_sizer: Any = load_optional_extension("dcdc_sizer")
touchstone_analyzer: Any = load_optional_extension("touchstone_analyzer")


def register_optional_extension_tools(
    extra_tools: list[dict[str, Any]],
    extra_handlers: dict[str, Any],
    *,
    flags_map: Mapping[str, Any],
    hub: Any = None,
    extensions: Mapping[str, Any] | None = None,
) -> list[str]:
  """Registers tools from optional Phase 2 extension modules when present.

  Supports three module conventions (checked in order):
    1. `register_mcp_tools(extra_tools, extra_handlers, flags_map=..., hub=...)`
       or `register_tools(extra_tools, extra_handlers, flags_map=..., hub=...)`.
    2. `TOOL_SCHEMAS` + `TOOL_HANDLERS` (`Mapping[str, Callable]`).
    3. `TOOL_SCHEMAS` + `handle_tool(tool_name, conv_id, args)`.

  Args:
    extra_tools: Mutable list of hub MCP tool schemas to append to.
    extra_handlers: Mutable dict mapping tool names to `(conv_id, args)`
      callables.
    flags_map: Active GemCAD feature flags mapping.
    hub: Optional `GemCadHub` instance.
    extensions: Optional explicit `{name: module}` override (for tests or
      dynamic injection); defaults to `(connector_engine, viewer_bridge,
      dcdc_sizer, touchstone_analyzer)`.

  Returns:
    List of newly registered tool names.
  """
  ext_map: Mapping[str, Any]
  if extensions is not None:
    ext_map = extensions
  else:
    ext_map = {
        "connector_engine": connector_engine,
        "viewer_bridge": viewer_bridge,
        "dcdc_sizer": dcdc_sizer,
        "touchstone_analyzer": touchstone_analyzer,
    }
  existing_names = {str(s.get("name") or "") for s in extra_tools}
  added: list[str] = []

  for ext_name, mod in ext_map.items():
    if mod is None:
      continue
    reg_fn = getattr(mod, "register_mcp_tools", None) or getattr(
        mod, "register_tools", None
    )
    if callable(reg_fn):
      before_len = len(extra_tools)
      try:
        reg_fn(
            extra_tools,
            extra_handlers,
            flags_map=flags_map,
            hub=hub,
        )
      except TypeError:
        reg_fn(extra_tools, extra_handlers)
      for new_schema in extra_tools[before_len:]:
        t_name = str(new_schema.get("name") or "")
        if t_name and t_name not in existing_names:
          existing_names.add(t_name)
          added.append(t_name)
      continue

    if ext_name == "viewer_bridge":
      # Core VIEWER_TOOL_SCHEMAS are already registered under universal_viewer.
      continue

    schemas = getattr(mod, "TOOL_SCHEMAS", None)
    if not isinstance(schemas, Sequence):
      continue
    handlers_map = getattr(mod, "TOOL_HANDLERS", None)
    dispatch_fn = getattr(mod, "handle_tool", None)
    for schema in schemas:
      if not isinstance(schema, Mapping):
        continue
      t_name = str(schema.get("name") or "").strip()
      if not t_name or t_name in existing_names:
        continue
      handler = None
      if isinstance(handlers_map, Mapping) and callable(
          handlers_map.get(t_name)
      ):
        handler = handlers_map[t_name]
      elif callable(dispatch_fn):
        handler = lambda conv_id, args, _fn=dispatch_fn, _tn=t_name: _fn(
            _tn, conv_id, args
        )
      if handler is None:
        continue
      extra_tools.append(dict(schema))
      extra_handlers[t_name] = handler
      existing_names.add(t_name)
      added.append(t_name)
  return added


SERVER_NAME = "gemcad"
SERVER_VERSION = "0.4.0"
MULTICAD_SERVER_VERSION = "0.6.12"
CONVERSATION_META_KEY = "antigravity.google/conversation_id"
SUPPORTED_MCP_VERSIONS: tuple[str, ...] = ("2025-03-26", "2024-11-05")
DEFAULT_DAEMON_IDLE_S = 600.0
DEFAULT_MCP_MAX_CONCURRENT_TOOLS = 8
_MAX_MCP_CONCURRENT_TOOLS_LIMIT = 64
_DEFAULT_PROGRESS_KEEPALIVE_INTERVAL_S = 15.0
_DEFAULT_UPDATE_NOTICE_EVERY_N = 10
DEFAULT_MCP_MAX_TEXT_BYTES = 40_960  # 40 KiB (below ~46 KB client truncation)
DEFAULT_EXTERNAL_MCP_MAX_TEXT_BYTES = 9_500  # < 10 KiB AGY MaxOutputBytes spill
DEFAULT_MCP_MAX_FRAME_BYTES = 2_097_152  # 2 MiB
DEFAULT_MCP_MAX_INLINE_IMAGE_BYTES = 350_000  # ~467 KiB base64 (< 512 KiB)
DEFAULT_MCP_COMPACT_JSON_BYTES = 5_120  # 5 KiB (keeps gemcad_status <10 KB)
_MCP_INLINE_IMAGE_KEYS: tuple[str, ...] = (
    "contact_sheet_png",
    "viewport_png",
    "local_viewport_png_path",
    "multiview_6angle_png",
    "section_cut_png",
    "section_cuts_3plane_png",
    "cae_contour_png",
    "iso_viewport_png",
    "board_png",
    "render_png",
    "plot_png",
)
_MCP_SPILL_PREVIEW_CHARS = 1500
_MCP_SPILL_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9_-]+")
_MCP_SPILL_PRESERVED_SCALAR_KEYS: tuple[str, ...] = (
    "status",
    "ok",
    "error",
    "error_code",
    "error_fingerprint",
    "api_lookup_suggestion",
    "next_action",
    "tool",
    "mode",
    "adapter",
    "action",
    "summary",
    "remediation",
    "warning",
    "hint",
    "elapsed_s",
    "duration_ms",
    "exit_code",
    "timed_out",
    "model_db_path",
    "output_dir",
    "saved_path",
    "board_path",
    "active_board_path",
    "working_board_path",
    "source_board_path",
    "doc_path",
    "drcs_active",
    "source",
    "execution_path",
    "log_file",
    "viewport_png",
    "local_viewport_png_path",
)
_SERIALIZED_DESKTOP_ADAPTERS = frozenset({
    "solidworks",
    "nx",
    "creo",
    "allegro",
    "autodesk",
    "catia",
    "altium",
})
_DESKTOP_TOOL_PREFIX_TO_ADAPTER: tuple[tuple[str, str], ...] = (
    ("sw_", "solidworks"),
    ("nx_", "nx"),
    ("creo_", "creo"),
    ("allegro_", "allegro"),
    ("autodesk_", "autodesk"),
    ("catia_", "catia"),
    ("altium_", "altium"),
    ("ltspice_", "altium"),
)
_READ_ONLY_DESKTOP_TOOL_SUFFIXES: tuple[str, ...] = (
    "_session_info",
    "_entitlement_audit",
    "_storage_status",
)
_READ_ONLY_DESKTOP_TOOL_INFIXES: tuple[str, ...] = ("_list_windows_sessions_",)
_CONCURRENT_SESSION_ACTIONS = frozenset({
    "info",
    "release",
    "cleanup_sandboxes",
    "list_hosts",
})

_PIPER_HEAD_VERSION_HISTORY_PATH = registry.PIPER_HEAD_VERSION_HISTORY_PATH
_PIPER_HEAD_MCP_SERVER_PATH = registry.PIPER_HEAD_MCP_SERVER_PATH
_HEAD_VERSION_TTL_S = 60.0
_PROCESS_STARTED_MTIME = time.time()
_SOURCE_DRIFT_GRACE_S = 300.0
_HEAD_VERSION_LOCK = threading.Lock()
_HEAD_VERSION_CACHE: dict[str, Any] = {
    "checked_monotonic": 0.0,
    "env_path": "",
    "path": "",
    "mtime": -1.0,
    "head_version": "",
    "head_source_checked_monotonic": 0.0,
    "head_source_env_path": "",
    "head_source_mtime": -1.0,
}
_MULTICAD_VER_RE = re.compile(r'(?m)^MULTICAD_SERVER_VERSION\s*=\s*"([^"]+)"')
_SEMVER_PART_RE = re.compile(r"\d+")
_UPDATE_NOTICE_LOCK = threading.Lock()
_UPDATE_NOTICE_SESSION_COUNTS: dict[str, int] = {}


def _parse_semver_tuple(version: str) -> tuple[int, ...]:
  """Parses a semver-like version string (e.g. '0.5.4') into an int tuple."""
  raw = (version or "").strip().lstrip("vV")
  if not raw:
    return ()
  parts = _SEMVER_PART_RE.findall(raw)
  return tuple(int(p) for p in parts) if parts else ()


def _is_version_older(running: str, head: str) -> bool:
  """Returns True iff `running` is strictly older than `head`."""
  run_t = _parse_semver_tuple(running)
  head_t = _parse_semver_tuple(head)
  if not run_t or not head_t:
    return False
  width = max(len(run_t), len(head_t))
  run_pad = run_t + (0,) * (width - len(run_t))
  head_pad = head_t + (0,) * (width - len(head_t))
  return run_pad < head_pad


def _read_version_from_file(path: pathlib.Path) -> str:
  """Extracts the GemCAD version string from `version_history.json` or `.py`."""
  try:
    if path.suffix.lower() == ".json":
      data = json.loads(path.read_text(encoding="utf-8"))
      if not isinstance(data, Mapping):
        return ""
      cur = str(data.get("current_version") or "").strip()
      if cur:
        return cur
      entries = data.get("entries")
      if isinstance(entries, Sequence) and entries:
        first = entries[0]
        if isinstance(first, Mapping):
          return str(first.get("version") or "").strip()
      return ""
    with open(path, "r", encoding="utf-8", errors="ignore") as fh:
      head_chunk = fh.read(8192)
    m = _MULTICAD_VER_RE.search(head_chunk)
    return m.group(1).strip() if m else ""
  except (OSError, ValueError, TypeError):
    return ""


def reset_server_update_notice_state() -> None:
  """Clears per-session stale-server update notice throttle counters."""
  with _UPDATE_NOTICE_LOCK:
    _UPDATE_NOTICE_SESSION_COUNTS.clear()


def reset_head_version_cache() -> None:
  """Clears the cached Piper HEAD version lookup (primarily for unit tests)."""
  with _HEAD_VERSION_LOCK:
    _HEAD_VERSION_CACHE.update({
        "checked_monotonic": 0.0,
        "env_path": "",
        "path": "",
        "mtime": -1.0,
        "head_version": "",
        "head_source_checked_monotonic": 0.0,
        "head_source_env_path": "",
        "head_source_mtime": -1.0,
    })
  reset_server_update_notice_state()


def resolve_head_server_version(
    *,
    force_refresh: bool = False,
    head_version_paths: Sequence[pathlib.Path | str] | None = None,
) -> str:
  """Returns the latest GemCAD version at Piper HEAD with a 60s TTL cache.

  Uses a lightweight `stat()` mtime check when the 60s TTL expires so repeated
  tool calls incur zero filesystem I/O and zero latency penalty.

  Args:
    force_refresh: Bypass the 60s TTL and re-stat/re-read on disk.
    head_version_paths: Optional explicit candidate paths (bypasses cache;
      primarily for unit tests).

  Returns:
    Version string (e.g. `"0.5.4"`) if readable, or `""` if unavailable.
  """
  if head_version_paths is not None:
    for raw_p in head_version_paths:
      ver = _read_version_from_file(pathlib.Path(raw_p))
      if ver:
        return ver
    return ""

  env_path = os.environ.get("GEMCAD_HEAD_VERSION_PATH", "").strip()
  now = time.monotonic()
  with _HEAD_VERSION_LOCK:
    if (
        not force_refresh
        and _HEAD_VERSION_CACHE["checked_monotonic"] > 0.0
        and _HEAD_VERSION_CACHE["env_path"] == env_path
        and (now - _HEAD_VERSION_CACHE["checked_monotonic"])
        < _HEAD_VERSION_TTL_S
    ):
      return str(_HEAD_VERSION_CACHE["head_version"])

    candidates: list[pathlib.Path]
    if env_path:
      candidates = [pathlib.Path(env_path).expanduser()]
    else:
      candidates = [
          _PIPER_HEAD_VERSION_HISTORY_PATH,
          _PIPER_HEAD_MCP_SERVER_PATH,
          pathlib.Path(__file__).resolve().parent
          / "site"
          / "static"
          / "version_history.json",
      ]

    for cand in candidates:
      try:
        st = cand.stat()
      except OSError:
        continue
      cand_str = str(cand)
      if (
          not force_refresh
          and _HEAD_VERSION_CACHE["env_path"] == env_path
          and _HEAD_VERSION_CACHE["path"] == cand_str
          and _HEAD_VERSION_CACHE["mtime"] == st.st_mtime
          and _HEAD_VERSION_CACHE["head_version"]
      ):
        _HEAD_VERSION_CACHE["checked_monotonic"] = now
        return str(_HEAD_VERSION_CACHE["head_version"])

      ver = _read_version_from_file(cand)
      if ver:
        _HEAD_VERSION_CACHE.update({
            "checked_monotonic": now,
            "env_path": env_path,
            "path": cand_str,
            "mtime": st.st_mtime,
            "head_version": ver,
        })
        return ver

    _HEAD_VERSION_CACHE.update({
        "checked_monotonic": now,
        "env_path": env_path,
        "path": "",
        "mtime": -1.0,
        "head_version": "",
    })
    return ""


def _resolve_head_source_mtime(
    *,
    force_refresh: bool = False,
    head_version_paths: Sequence[pathlib.Path | str] | None = None,
    head_source_path: pathlib.Path | str | None = None,
) -> float:
  """Returns Piper HEAD `gemcad_mcp_server.py` mtime (60s TTL cached) or -1.0."""
  if head_source_path is not None:
    try:
      return float(pathlib.Path(head_source_path).stat().st_mtime)
    except OSError:
      return -1.0

  if head_version_paths is not None:
    return -1.0

  env_source = os.environ.get("GEMCAD_HEAD_SOURCE_PATH", "").strip()
  env_ver = os.environ.get("GEMCAD_HEAD_VERSION_PATH", "").strip()
  if env_ver and not env_source:
    return -1.0

  target_path = (
      pathlib.Path(env_source).expanduser()
      if env_source
      else _PIPER_HEAD_MCP_SERVER_PATH
  )
  now = time.monotonic()
  with _HEAD_VERSION_LOCK:
    if (
        not force_refresh
        and _HEAD_VERSION_CACHE["head_source_checked_monotonic"] > 0.0
        and _HEAD_VERSION_CACHE["head_source_env_path"] == env_source
        and (now - _HEAD_VERSION_CACHE["head_source_checked_monotonic"])
        < _HEAD_VERSION_TTL_S
    ):
      return float(_HEAD_VERSION_CACHE["head_source_mtime"])

    try:
      mtime = float(target_path.stat().st_mtime)
    except OSError:
      mtime = -1.0
    _HEAD_VERSION_CACHE.update({
        "head_source_checked_monotonic": now,
        "head_source_env_path": env_source,
        "head_source_mtime": mtime,
    })
    return mtime


def get_server_version_status(
    *,
    running_version: str = "",
    force_refresh: bool = False,
    head_version_paths: Sequence[pathlib.Path | str] | None = None,
    head_source_path: pathlib.Path | str | None = None,
    process_start_time: float | None = None,
) -> dict[str, Any]:
  """Returns running vs Piper HEAD version status, source drift, and hints."""
  running_ver = (running_version or MULTICAD_SERVER_VERSION).strip()
  if corp_overlay.is_external_mode():
    return {
        "server_version": running_ver,
        "mode": "external",
    }
  detected_head = resolve_head_server_version(
      force_refresh=force_refresh,
      head_version_paths=head_version_paths,
  )
  head_ver = detected_head or running_ver
  is_stale = bool(
      detected_head and _is_version_older(running_ver, detected_head)
  )
  head_source_mtime = _resolve_head_source_mtime(
      force_refresh=force_refresh,
      head_version_paths=head_version_paths,
      head_source_path=head_source_path,
  )
  start_ts = (
      float(process_start_time)
      if process_start_time is not None
      else _PROCESS_STARTED_MTIME
  )
  source_updated_since_start = bool(
      head_source_mtime > 0.0
      and head_source_mtime > (start_ts + _SOURCE_DRIFT_GRACE_S)
  )
  uptime_hours = round(max(0.0, time.time() - start_ts) / 3600.0, 2)
  is_stale_any = bool(is_stale or source_updated_since_start)
  if is_stale_any:
    upgrade_action = (
        "Reload MCP servers in Antigravity (or toggle the GemCAD plugin off/on) to"
        " restart on the latest Piper HEAD server."
    )
  else:
    upgrade_action = ""
  info: dict[str, Any] = {
      "server_version": running_ver,
      "head_version": head_ver,
      "is_stale_vs_head": is_stale,
      "update_available": is_stale,
      "source_updated_since_start": source_updated_since_start,
      "server_freshness": {
          "running_version": running_ver,
          "latest_head_version": head_ver,
          "is_stale": is_stale_any,
          "uptime_hours": uptime_hours,
          "upgrade_action": upgrade_action,
      },
  }
  if is_stale:
    info["restart_hint"] = (
        f"GemCAD MCP server is running v{running_ver} (latest HEAD is"
        f" v{head_ver}); reload MCP servers in Antigravity to pick up the latest"
        " speedups & fixes."
    )
  if source_updated_since_start:
    drift_hint = (
        "GemCAD Piper HEAD source was updated since this MCP server process"
        f" started (running v{running_ver}); reload MCP servers in Antigravity to"
        " pick up the latest HEAD fixes."
    )
    info["source_drift_hint"] = drift_hint
    info.setdefault("restart_hint", drift_hint)
  return info


if _HAS_ABSL and flags is not None:
  _MODE = flags.DEFINE_string(
      "mode",
      "mcp_stdio",
      "Execution mode: 'mcp_stdio', 'status', 'doctor', 'setup', "
      "'emit_win_sync', 'list_tools', 'features', 'call', or 'session_daemon'.",
  )
  _CALL_TOOL = flags.DEFINE_string(
      "call_tool",
      "",
      "Tool name to invoke when --mode=call (or shorthand for --mode=call).",
  )
  _ARGS_JSON = flags.DEFINE_string(
      "args_json",
      "{}",
      "JSON object string of tool arguments for --call_tool or --mode=setup.",
  )
  _WINDOWS_HOST = flags.DEFINE_string(
      "windows_host",
      "",
      "Optional Windows Cloudtop hostname shorthand when --mode=setup.",
  )
  _SESSION_ID = flags.DEFINE_string(
      "session_id",
      "default",
      "Conversation or CLI session ID for stateful tool calls.",
  )
  _DAEMON_SOCK = flags.DEFINE_string(
      "daemon_sock",
      "",
      "Internal Unix domain socket path when --mode=session_daemon.",
  )
  _FEATURES = flags.DEFINE_string(
      "features",
      "",
      "Optional ephemeral comma-separated feature flags or preset override "
      "(e.g. 'allegro,opensource', 'ready_now_licensed', 'all_multicad').",
  )
  _SET_FEATURES = flags.DEFINE_string(
      "set_features",
      "",
      "Persists feature flag updates to ~/.gemini/config/gemcad_features.json "
      "(e.g. 'allegro,opensource', '-creo', 'solidworks_only').",
  )
  _DIRECT_WORKER = flags.DEFINE_bool(
      "direct_worker",
      False,
      "Runs the MCP stdio loop directly without spawning a hot-reloading"
      " supervisor child.",
  )


_FOUNDATIONAL_HELPER_MODULE_NAMES: tuple[str, ...] = (
    "corp_overlay",
    "secret_store",
    "secret_vault_app",
    "script_loader",
    "solidcraft_bridge",
    "blender_mcp_bridge",
    "adapter_protocol",
    "adapter_transport",
    "transport_backends",
    "gemcad_uplink",
    "license_preflight",
    "bim_aps_client",
    "cad_api_extractors",
    "step_checker",
    "connector_engine",
    "dcdc_sizer",
    "touchstone_analyzer",
)


def _loaded_helper_modules() -> tuple[Any, ...]:
  """Returns already-imported GemCAD helper modules in dependency order."""
  mods: list[Any] = []
  seen_ids: set[int] = set()
  pkg = __package__ or ""
  for short_name in _FOUNDATIONAL_HELPER_MODULE_NAMES:
    candidates: list[str] = []
    if pkg:
      candidates.append(f"{pkg}.{short_name}")
    candidates.append(short_name)
    for mod_name in candidates:
      mod = sys.modules.get(mod_name)
      if mod is None or id(mod) in seen_ids:
        continue
      seen_ids.add(id(mod))
      mods.append(mod)
  return tuple(mods)


def _reloadable_modules() -> tuple[Any, ...]:
  """Returns GemCAD server modules watched for on-disk hot-reload."""
  mods: list[Any] = list(_loaded_helper_modules())
  seen_ids: set[int] = {id(m) for m in mods}
  core_and_adapters: list[Any] = [
      feature_flags,
      mcp_host_and_egress,
      mcp_model_db_handler,
      mcp_status_enrichment,
      model_db,
      sandbox_cleanup,
      tool_landscape,
      registry,
      windows_bootstrap,
      solidworks_adapter,
      allegro_adapter,
      altium_adapter,
      creo_adapter,
      nx_adapter,
      onshape_adapter,
      autodesk_adapter,
      catia_adapter,
      opensource_cad_adapter,
      plm_adapter,
      cae_bim_id_adapter,
  ]
  if cad_api_index is not None:
    core_and_adapters.append(cad_api_index)
  if viewer_bridge is not None:
    core_and_adapters.append(viewer_bridge)
  for mod in core_and_adapters:
    if id(mod) not in seen_ids:
      seen_ids.add(id(mod))
      mods.append(mod)
  return tuple(mods)


def _snapshot_module_mtimes() -> dict[str, float]:
  """Records current on-disk mtimes for reloadable GemCAD server modules."""
  snap: dict[str, float] = {}
  for mod in _reloadable_modules():
    fpath = getattr(mod, "__file__", "") or ""
    if fpath and os.path.isfile(fpath):
      try:
        snap[mod.__name__] = os.path.getmtime(fpath)
      except OSError:
        pass
  return snap


_LOADED_SERVER_MTIMES: dict[str, float] = _snapshot_module_mtimes()
_LOADED_FEATURE_SIG: str = feature_flags.feature_flags_signature()
_API_GROUNDING_LOCK = threading.Lock()
_LAST_API_ERROR_BY_CONV: dict[str, str] = {}
_MAX_API_ERROR_TRACKED_CONVS = 512


def _collect_api_grounding_telemetry_meta(
    conv_id: str,
    tool_name: str,
    payload: Any,
    *,
    is_err: bool,
    is_true_success: bool | None = None,
) -> dict[str, Any]:
  """Extracts lightweight API-grounding & next-turn recovery telemetry."""
  meta: dict[str, Any] = {}
  if not isinstance(payload, Mapping):
    return meta

  if tool_name == "cad_api_lookup":
    meta["lookup_used"] = True
    if payload.get("suppressed_stale_api"):
      meta["suppressed_stale_api"] = True

  hint_ids: list[str] = []
  raw_hints = payload.get("verified_hints")
  if isinstance(raw_hints, Sequence) and not isinstance(
      raw_hints, (str, bytes)
  ):
    for item in raw_hints[:4]:
      if isinstance(item, Mapping):
        hid = str(item.get("hint_id") or "").strip()
        if hid:
          hint_ids.append(hid[:80])
  if hint_ids:
    meta["hint_ids_shown"] = hint_ids

  err_fp = str(payload.get("error_fingerprint") or "").strip()
  for intro_key in ("runtime_introspection", "api_introspection"):
    intro = payload.get(intro_key)
    if isinstance(intro, Mapping) and intro:
      meta["introspection_used"] = True
      if not err_fp:
        err_fp = str(intro.get("error_fingerprint") or "").strip()
  if err_fp:
    if cad_api_index is not None:
      err_fp = cad_api_index.scrub_text(err_fp)
    meta["error_fingerprint"] = err_fp[:120]

  status_low = str(payload.get("status") or "").strip().lower()
  if is_true_success is None:
    eff_success = (
        not is_err
        and status_low in ("", "ok", "success")
        and not (isinstance(payload.get("ok"), bool) and not payload.get("ok"))
        and not bool(payload.get("preflight_lint_failed"))
    )
  else:
    eff_success = bool(is_true_success)

  conv_key = (conv_id or "").strip()
  if conv_key and tool_name != "cad_api_lookup":
    has_grounding_signal = bool(
        meta.get("introspection_used")
        or meta.get("hint_ids_shown")
        or meta.get("error_fingerprint")
    )
    with _API_GROUNDING_LOCK:
      if (is_err or not eff_success) and has_grounding_signal:
        if (
            conv_key not in _LAST_API_ERROR_BY_CONV
            and len(_LAST_API_ERROR_BY_CONV) >= _MAX_API_ERROR_TRACKED_CONVS
        ):
          _LAST_API_ERROR_BY_CONV.pop(next(iter(_LAST_API_ERROR_BY_CONV)))
        _LAST_API_ERROR_BY_CONV[conv_key] = tool_name
      elif eff_success and _LAST_API_ERROR_BY_CONV.get(conv_key) == tool_name:
        _LAST_API_ERROR_BY_CONV.pop(conv_key, None)
        meta["recovered_next_turn"] = True
      else:
        # Clear pending error on any intervening non-lookup call so recovery
        # never false-positives across unrelated turns or non-error states.
        _LAST_API_ERROR_BY_CONV.pop(conv_key, None)
  return meta


def apply_feature_flags_to_hub(
    hub: registry.GemCadHub,
    *,
    flag_overrides: Mapping[str, Any] | str | None = None,
    explicit_features_path: str = "",
) -> dict[str, bool]:
  """Synchronizes registered adapters & intelligence tools with feature flags.

  Keeps `SolidWorksAdapter` (`solidworks` baseline) always active while cleanly
  adding or removing flagged adapters (`allegro`, `creo`, `nx`, `opensource`)
  and hub discovery tools (`gemcad_discover_capabilities`,
  `gemcad_multidisciplinary_artifact_index`) in-place.

  Args:
    hub: Active `GemCadHub` instance.
    flag_overrides: Optional ephemeral feature flag overrides.
    explicit_features_path: Optional override path to `gemcad_features.json`.

  Returns:
    Resolved `{flag_key: bool}` dictionary.
  """
  flags_map = feature_flags.load_feature_flags(
      explicit_features_path=explicit_features_path,
      overrides=flag_overrides,
  )
  setattr(hub, "_gemcad_flag_overrides", flag_overrides)
  setattr(hub, "_gemcad_features_path", explicit_features_path)

  init_errors: dict[str, str] = getattr(hub, "_adapter_init_errors", None) or {}
  setattr(hub, "_adapter_init_errors", init_errors)

  def _safe_register_adapter(name: str, cls: Any) -> None:
    try:
      hub.register(cls())
      init_errors.pop(name, None)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      err_summary = f"{type(exc).__name__}: {exc}"
      init_errors[name] = err_summary
      sys.stderr.write(
          f"[gemcad] Adapter {name!r} failed during initialization"
          f" (degraded, server continuing): {err_summary}\n"
      )

  if "solidworks" not in hub.adapters:
    _safe_register_adapter("solidworks", solidworks_adapter.SolidWorksAdapter)

  flagged_adapters: tuple[tuple[str, bool, Any], ...] = (
      (
          "allegro",
          bool(flags_map.get("cadence_allegro")),
          allegro_adapter.AllegroAdapter,
      ),
      (
          "altium",
          bool(flags_map.get("altium_designer")),
          altium_adapter.AltiumAdapter,
      ),
      (
          "creo",
          bool(flags_map.get("ptc_creo")),
          creo_adapter.CreoAdapter,
      ),
      (
          "nx",
          bool(flags_map.get("siemens_nx")),
          nx_adapter.NxAdapter,
      ),
      (
          "onshape",
          bool(flags_map.get("ptc_onshape")),
          onshape_adapter.OnshapeAdapter,
      ),
      (
          "autodesk",
          bool(flags_map.get("autodesk_suite")),
          autodesk_adapter.AutodeskAdapter,
      ),
      (
          "catia",
          bool(flags_map.get("enable_catia")),
          catia_adapter.CatiaAdapter,
      ),
      (
          "opensource",
          feature_flags.is_opensource_enabled(flags_map),
          opensource_cad_adapter.OpenSourceCadAdapter,
      ),
      (
          "plm",
          bool(flags_map.get("plm_enterprise")),
          plm_adapter.PlmAdapter,
      ),
      (
          "cae_bim_id",
          feature_flags.is_cae_bim_id_enabled(flags_map),
          cae_bim_id_adapter.CaeBimIdAdapter,
      ),
  )
  for adp_name, is_on, adp_cls in flagged_adapters:
    if is_on and adp_name not in hub.adapters:
      _safe_register_adapter(adp_name, adp_cls)
    elif not is_on:
      if adp_name in hub.adapters:
        hub.unregister(adp_name, close=True)
      init_errors.pop(adp_name, None)

  extra_tools: list[dict[str, Any]] = []
  extra_handlers: dict[str, Any] = {}

  db_store = getattr(hub, "_model_db_store", None)
  if db_store is None or type(db_store).__name__ != "ModelDbStore":
    db_store = model_db.ModelDbStore()
    setattr(hub, "_model_db_store", db_store)

  extra_tools.append(model_db.QUERY_MODEL_DB_TOOL_SCHEMA)
  extra_handlers["gemcad_query_model_db"] = (
      mcp_model_db_handler.make_query_model_db_handler(
          hub,
          db_store,
          resolve_tool_watchdog_timeout_s=(
              lambda tool_name, args: _resolve_tool_watchdog_timeout_s(  # pylint: disable=unnecessary-lambda
                  tool_name, args
              )
          ),
          get_watchdog_max_caller_ceiling_s=(
              lambda: float(_MCP_WATCHDOG_MAX_CALLER_CEILING_S)
          ),
          get_model_db=lambda: model_db,
      )
  )

  if step_checker is not None:
    extra_tools.append(step_checker.CHECK_STEP_TOOL_SCHEMA)
    extra_handlers["gemcad_check_step"] = step_checker.handle_check_step_tool

  if cad_api_index is not None:
    extra_tools.append(dict(cad_api_index.CAD_API_LOOKUP_TOOL_SCHEMA))
    extra_handlers["cad_api_lookup"] = (
        lambda conv_id, args: cad_api_index.handle_cad_api_lookup(
            conv_id, args, hub=hub
        )
    )

  if flags_map.get("tool_landscape_discovery"):
    extra_tools.append(registry.DISCOVER_CAPABILITIES_TOOL_SCHEMA)

    def _handle_discover_capabilities(
        unused_conv_id: str, args: Mapping[str, Any]
    ) -> dict[str, Any]:
      full_landscape = tool_landscape.inspect_tool_landscape(
          workspace_dir=str(args.get("workspace_dir") or ""),
          probe_live_workers=bool(args.get("probe_live_workers", True)),
          explicit_features_path=explicit_features_path,
          flag_overrides=flag_overrides,
      )
      if bool(args.get("include_inventory_details", False)):
        return full_landscape
      return tool_landscape.compact_tool_landscape(full_landscape)

    extra_handlers["gemcad_discover_capabilities"] = (
        _handle_discover_capabilities
    )

  if flags_map.get("multidisciplinary_workspace"):
    extra_tools.append(registry.MULTIDISCIPLINARY_INDEX_TOOL_SCHEMA)
    extra_handlers["gemcad_multidisciplinary_artifact_index"] = (
        lambda _conv_id, args: tool_landscape.inspect_multidisciplinary_artifacts(
            directory=str(args.get("directory") or ""),
            artifact_paths=tuple(
                str(p) for p in args.get("artifact_paths") or ()
            ),
        )
    )

  if flags_map.get("universal_viewer") and viewer_bridge is not None:
    for schema in viewer_bridge.VIEWER_TOOL_SCHEMAS:
      t_name = str(schema["name"])
      extra_tools.append(dict(schema))
      extra_handlers[t_name] = (
          lambda conv_id, args, _tn=t_name: viewer_bridge.handle_viewer_tool(
              _tn, conv_id, args
          )
      )

  register_optional_extension_tools(
      extra_tools,
      extra_handlers,
      flags_map=flags_map,
      hub=hub,
  )

  allowlists: dict[str, frozenset[str]] = {}
  if feature_flags.is_opensource_enabled(flags_map) and not flags_map.get(
      "opensource_suite"
  ):
    allowlists["opensource"] = feature_flags.allowed_opensource_tool_names(
        flags_map
    )
  if feature_flags.is_cae_bim_id_enabled(flags_map):
    allowlists["cae_bim_id"] = feature_flags.allowed_cae_bim_id_tool_names(
        flags_map
    )

  _collect_common_metadata, _enrich_status, _enrich_setup = (
      mcp_status_enrichment.make_status_and_setup_enrichers(
          hub,
          flags_map=flags_map,
          flag_overrides=flag_overrides,
          explicit_features_path=explicit_features_path,
          get_server_version=lambda: MULTICAD_SERVER_VERSION,
          get_process_started_mtime=lambda: _PROCESS_STARTED_MTIME,
          get_server_version_status=(
              lambda: get_server_version_status()  # pylint: disable=unnecessary-lambda
          ),
          get_windows_bridged_adapters=lambda: _WINDOWS_BRIDGED_MCP_ADAPTERS,
          get_corp_overlay=lambda: corp_overlay,
          get_feature_flags=lambda: feature_flags,
          get_registry=lambda: registry,
          get_sandbox_cleanup=lambda: sandbox_cleanup,
          get_tool_landscape=lambda: tool_landscape,
          get_usage_telemetry=lambda: usage_telemetry,
          get_windows_bootstrap=lambda: windows_bootstrap,
      )
  )

  _combined_tool_guard = mcp_host_and_egress.make_combined_tool_guard(
      hub,
      db_store,
      get_corp_overlay=lambda: corp_overlay,
      get_usage_telemetry=lambda: usage_telemetry,
      get_plm_adapter=lambda: plm_adapter,
  )

  _post_tool_model_db_hook = mcp_model_db_handler.make_post_tool_model_db_hook(
      db_store,
      get_cad_api_index=lambda: cad_api_index,
      get_model_db=lambda: model_db,
  )

  _handle_sandbox_cleanup = mcp_host_and_egress.make_sandbox_cleanup_handler(
      hub,
      get_sandbox_cleanup=lambda: sandbox_cleanup,
  )

  _handle_host_registry_action = mcp_host_and_egress.make_host_registry_handler(
      hub,
      resolve_hub_config_path=(
          lambda req_args=None: mcp_status_enrichment.resolve_hub_config_path(
              hub, req_args
          )
      ),
      get_windows_bootstrap=lambda: windows_bootstrap,
      get_corp_overlay=lambda: corp_overlay,
      get_registry=lambda: registry,
  )

  _handle_tunnel_ensure = mcp_host_and_egress.make_tunnel_ensure_handler(
      hub,
      get_windows_bootstrap=lambda: windows_bootstrap,
  )

  hub.configure_feature_hooks(
      extra_hub_tools=extra_tools,
      extra_hub_handlers=extra_handlers,
      tool_allowlist_by_adapter=allowlists,
      status_enricher=_enrich_status,
      status_preflight=_collect_common_metadata,
      setup_enricher=_enrich_setup,
      tool_guard=_combined_tool_guard,
      post_tool_hook=_post_tool_model_db_hook,
      close_hook=db_store.close_all,
      windows_reachability_checker=(
          windows_bootstrap.check_windows_transport_fast_reachable
      ),
      sandbox_cleanup_handler=_handle_sandbox_cleanup,
      host_registry_handler=_handle_host_registry_action,
      tunnel_ensure_handler=_handle_tunnel_ensure,
      mutating_tool_names=model_db.MUTATING_TOOL_NAMES,
  )
  return flags_map


def maybe_hot_reload_server_modules(hub: registry.GemCadHub) -> bool:
  """Hot-reloads GemCAD modules and feature-flag state when edited on disk."""
  global corp_overlay, secret_store, step_checker  # pylint: disable=global-statement
  global mcp_host_and_egress, mcp_model_db_handler, mcp_status_enrichment  # pylint: disable=global-statement
  global feature_flags, model_db, sandbox_cleanup, tool_landscape, registry, windows_bootstrap, viewer_bridge, cad_api_index  # pylint: disable=global-statement
  global solidworks_adapter, allegro_adapter, altium_adapter, creo_adapter  # pylint: disable=global-statement
  global nx_adapter, onshape_adapter, autodesk_adapter, catia_adapter  # pylint: disable=global-statement
  global opensource_cad_adapter, plm_adapter, cae_bim_id_adapter, _LOADED_FEATURE_SIG  # pylint: disable=global-statement

  managed_hub = hasattr(hub, "_gemcad_flag_overrides")
  explicit_f_path = str(getattr(hub, "_gemcad_features_path", "") or "")
  flag_overrides = getattr(hub, "_gemcad_flag_overrides", None)

  code_changed = False
  changed_mod_names: set[str] = set()
  for mod in _reloadable_modules():
    fpath = getattr(mod, "__file__", "") or ""
    if not fpath or not os.path.isfile(fpath):
      continue
    try:
      disk_mt = os.path.getmtime(fpath)
    except OSError:
      continue
    recorded_mt = _LOADED_SERVER_MTIMES.get(mod.__name__)
    if recorded_mt is None:
      # Baseline newly lazy-imported helper modules without spuriously
      # triggering a full reload on first observation.
      _LOADED_SERVER_MTIMES[mod.__name__] = disk_mt
      continue
    if disk_mt > recorded_mt:
      code_changed = True
      changed_mod_names.add(mod.__name__)

  cur_sig = feature_flags.feature_flags_signature(
      explicit_features_path=explicit_f_path
  )
  flags_changed = managed_hub and (cur_sig != _LOADED_FEATURE_SIG)

  if not code_changed and not flags_changed:
    return False

  try:
    if code_changed:
      # Reload changed foundational helper modules BEFORE core modules and
      # adapters so newly added symbols (e.g., `solidcraft_bridge.safe_which`)
      # are visible before any dependent adapter reloads.
      for helper_mod in _loaded_helper_modules():
        if helper_mod.__name__ not in changed_mod_names:
          continue
        reloaded_helper = importlib.reload(helper_mod)
        short_name = helper_mod.__name__.rsplit(".", 1)[-1]
        if short_name == "corp_overlay":
          corp_overlay = reloaded_helper
        elif short_name == "secret_store":
          secret_store = reloaded_helper
        elif short_name == "step_checker":
          step_checker = reloaded_helper
      feature_flags = importlib.reload(feature_flags)
      registry = importlib.reload(registry)
      model_db = importlib.reload(model_db)
      windows_bootstrap = importlib.reload(windows_bootstrap)
      sandbox_cleanup = importlib.reload(sandbox_cleanup)
      tool_landscape = importlib.reload(tool_landscape)
      solidworks_adapter = importlib.reload(solidworks_adapter)
      allegro_adapter = importlib.reload(allegro_adapter)
      altium_adapter = importlib.reload(altium_adapter)
      creo_adapter = importlib.reload(creo_adapter)
      nx_adapter = importlib.reload(nx_adapter)
      onshape_adapter = importlib.reload(onshape_adapter)
      autodesk_adapter = importlib.reload(autodesk_adapter)
      catia_adapter = importlib.reload(catia_adapter)
      opensource_cad_adapter = importlib.reload(opensource_cad_adapter)
      plm_adapter = importlib.reload(plm_adapter)
      cae_bim_id_adapter = importlib.reload(cae_bim_id_adapter)
      if cad_api_index is not None:
        cad_api_index = importlib.reload(cad_api_index)
      if viewer_bridge is not None:
        viewer_bridge = importlib.reload(viewer_bridge)
      mcp_model_db_handler = importlib.reload(mcp_model_db_handler)
      mcp_status_enrichment = importlib.reload(mcp_status_enrichment)
      mcp_host_and_egress = importlib.reload(mcp_host_and_egress)
      _LOADED_SERVER_MTIMES.clear()
      _LOADED_SERVER_MTIMES.update(_snapshot_module_mtimes())
      if type(hub).__name__ == "GemCadHub":
        hub.__class__ = registry.GemCadHub

      existing_sw = hub.adapters.get("solidworks")
      if (
          existing_sw is not None
          and type(existing_sw).__name__ == "SolidWorksAdapter"
      ):
        new_sw = solidworks_adapter.SolidWorksAdapter(
            sw_tools_path=getattr(existing_sw, "_explicit_sw_tools_path", ""),
            config_path=getattr(existing_sw, "_explicit_config_path", ""),
            default_backend=getattr(existing_sw, "_default_backend", ""),
            cloudtop_ports=getattr(
                existing_sw, "_explicit_cloudtop_ports", None
            ),
            xbox_ports=getattr(
                existing_sw, "_xbox_ports", solidworks_adapter.XBOX_PORTS
            ),
            idle_release_s=getattr(
                existing_sw,
                "_idle_release_s",
                solidworks_adapter.DEFAULT_IDLE_RELEASE_S,
            ),
            scratch_root_override=getattr(
                existing_sw, "_scratch_root_override", ""
            ),
            auto_attach_user_session=getattr(
                existing_sw, "_auto_attach_user_session", None
            ),
        )
        old_sessions = getattr(existing_sw, "_sessions", {})
        if isinstance(old_sessions, dict) and old_sessions:
          for conv_k, m_state in old_sessions.items():
            base_cls = new_sw._sw_mod.SolidWorksStatefulSession  # pylint: disable=protected-access
            rebound_cls = (
                new_sw._make_xbox_session_subclass(base_cls)  # pylint: disable=protected-access
                if m_state.backend == "xbox"
                else new_sw._make_cloudtop_session_subclass(base_cls)  # pylint: disable=protected-access
            )
            m_state.session.__class__ = rebound_cls
            new_sw._sessions[conv_k] = m_state  # pylint: disable=protected-access
        hub.register(new_sw)

      rebind_map = (
          ("allegro", "AllegroAdapter", allegro_adapter.AllegroAdapter),
          ("altium", "AltiumAdapter", altium_adapter.AltiumAdapter),
          ("creo", "CreoAdapter", creo_adapter.CreoAdapter),
          ("nx", "NxAdapter", nx_adapter.NxAdapter),
          ("onshape", "OnshapeAdapter", onshape_adapter.OnshapeAdapter),
          ("autodesk", "AutodeskAdapter", autodesk_adapter.AutodeskAdapter),
          ("catia", "CatiaAdapter", catia_adapter.CatiaAdapter),
          (
              "opensource",
              "OpenSourceCadAdapter",
              opensource_cad_adapter.OpenSourceCadAdapter,
          ),
          ("plm", "PlmAdapter", plm_adapter.PlmAdapter),
          (
              "cae_bim_id",
              "CaeBimIdAdapter",
              cae_bim_id_adapter.CaeBimIdAdapter,
          ),
      )
      for adp_key, cls_name, new_cls in rebind_map:
        existing_adp = hub.adapters.get(adp_key)
        if existing_adp is not None and type(existing_adp).__name__ == cls_name:
          existing_adp.__class__ = new_cls

      # Rebind active per-conversation sessions and cached helper clients for
      # reloaded adapters whose session/client classes live in reloaded modules.
      existing_os = hub.adapters.get("opensource")
      if existing_os is not None:
        for attr, mod, cls_name in (
            ("_solidcraft_clients", "solidcraft_bridge", "SolidCraftMcpClient"),
            ("_blender_mcp_clients", "blender_mcp_bridge", "BlenderMcpClient"),
        ):
          clients = getattr(existing_os, attr, None)
          bridge = getattr(opensource_cad_adapter, mod, None)
          cls = getattr(bridge, cls_name, None)
          if isinstance(clients, dict) and cls is not None:
            for client in list(clients.values()):
              if type(client).__name__ == cls_name:
                client.__class__ = cls

      existing_alt = hub.adapters.get("altium")
      if (
          existing_alt is not None
          and type(existing_alt).__name__ == "AltiumAdapter"
      ):
        if (
            getattr(
                getattr(existing_alt, "_windows_runner", None), "__name__", ""
            )
            == "_run_windows_python"
        ):
          setattr(
              existing_alt,
              "_windows_runner",
              altium_adapter._run_windows_python,  # pylint: disable=protected-access
          )
        if (
            getattr(
                getattr(existing_alt, "_local_ltspice_discoverer", None),
                "__name__",
                "",
            )
            == "discover_local_ltspice"
        ):
          setattr(
              existing_alt,
              "_local_ltspice_discoverer",
              altium_adapter.discover_local_ltspice,
          )
        alt_sessions = getattr(existing_alt, "_sessions", None)
        alt_managed_cls = getattr(
            getattr(altium_adapter, "adapter_protocol", None),
            "ManagedSession",
            None,
        )
        alt_sess_cls = getattr(altium_adapter, "_AltiumSession", None)
        if isinstance(alt_sessions, dict):
          for managed_alt in list(alt_sessions.values()):
            if (
                alt_managed_cls is not None
                and type(managed_alt).__name__ == "ManagedSession"
            ):
              managed_alt.__class__ = alt_managed_cls
            sess_obj = getattr(managed_alt, "session", None)
            if (
                alt_sess_cls is not None
                and sess_obj is not None
                and type(sess_obj).__name__ == "_AltiumSession"
            ):
              sess_obj.__class__ = alt_sess_cls
              if (
                  getattr(
                      getattr(sess_obj, "_windows_runner", None), "__name__", ""
                  )
                  == "_run_windows_python"
              ):
                sess_obj._windows_runner = altium_adapter._run_windows_python  # pylint: disable=protected-access
              if (
                  getattr(
                      getattr(sess_obj, "_local_ltspice_discoverer", None),
                      "__name__",
                      "",
                  )
                  == "discover_local_ltspice"
              ):
                sess_obj._local_ltspice_discoverer = (  # pylint: disable=protected-access
                    altium_adapter.discover_local_ltspice
                )
        rebuild_fn = getattr(existing_alt, "_rebuild_tool_schemas", None)
        if callable(rebuild_fn):
          rebuild_fn()

      for sess_adp_key, managed_name, managed_cls, sess_name, sess_cls in (
          (
              "plm",
              "ManagedSession",
              getattr(
                  getattr(plm_adapter, "adapter_protocol", None),
                  "ManagedSession",
                  None,
              ),
              "PlmStatefulSession",
              getattr(plm_adapter, "PlmStatefulSession", None),
          ),
          (
              "cae_bim_id",
              "ManagedSession",
              getattr(
                  getattr(cae_bim_id_adapter, "adapter_protocol", None),
                  "ManagedSession",
                  None,
              ),
              "CaeBimIdStatefulSession",
              getattr(cae_bim_id_adapter, "CaeBimIdStatefulSession", None),
          ),
      ):
        sess_adp = hub.adapters.get(sess_adp_key)
        sess_map = getattr(sess_adp, "_sessions", None)
        if isinstance(sess_map, dict):
          for managed_item in list(sess_map.values()):
            if (
                managed_cls is not None
                and type(managed_item).__name__ == managed_name
            ):
              managed_item.__class__ = managed_cls
            inner_sess = getattr(managed_item, "session", None)
            if (
                sess_cls is not None
                and inner_sess is not None
                and type(inner_sess).__name__ == sess_name
            ):
              inner_sess.__class__ = sess_cls

    if managed_hub:
      apply_feature_flags_to_hub(
          hub,
          flag_overrides=flag_overrides,
          explicit_features_path=explicit_f_path,
      )
      _LOADED_FEATURE_SIG = feature_flags.feature_flags_signature(
          explicit_features_path=explicit_f_path
      )
    return True
  except Exception as exc:  # pylint: disable=broad-exception-caught
    sys.stderr.write(f"[gemcad] Hot-reload warning: {exc}\n")
    return False


def build_default_hub(
    *,
    flag_overrides: Mapping[str, Any] | str | None = None,
    explicit_features_path: str = "",
) -> registry.GemCadHub:
  """Constructs `GemCadHub` honoring active feature flags (`solidworks` baseline)."""
  hub = registry.GemCadHub()
  apply_feature_flags_to_hub(
      hub,
      flag_overrides=flag_overrides,
      explicit_features_path=explicit_features_path,
  )
  return hub


def _extract_conversation_id(params: Mapping[str, Any]) -> str:
  """Reads Antigravity's conversation ID from `params._meta` if present."""
  meta = params.get("_meta")
  if isinstance(meta, Mapping):
    conv = meta.get(CONVERSATION_META_KEY) or meta.get("conversation_id")
    if conv:
      return str(conv).strip()
  return "default"


_ERROR_STATUS_VALUES = frozenset({
    "error",
    "failed",
    "timeout",
    "unreachable",
    "cancelled",
    "canceled",
    "sidecar_stalled",
    "sidecar_unreachable",
    "ipc_error",
    "ipc_security_error",
    "preflight_check_failed",
    "lint_failed",
    "blocked_interactive_skill",
})
_ACTION_OR_UNAVAILABLE_STATUS_VALUES = frozenset({
    "altium_not_installed",
    "capability_unavailable",
    "unsupported_suite",
    "needs_admin",
    "needs_admin_for_solver_msi",
    "needs_credentials",
    "needs_dspa_vpn_tunnel_reconnect",
    "needs_host_confirmation",
    "needs_installer_media",
    "needs_linux_cert",
    "needs_selection",
    "needs_setup",
    "needs_ssh_auth",
    "needs_ssh_reconnect",
    "needs_windows_host",
    "needs_windows_prereqs",
    "occt_venv_missing",
    "sidecar_not_installed",
    "sidecar_unavailable",
    "unavailable",
})
_NON_ERROR_STATE_STATUS_VALUES = frozenset({
    "dry_run",
    "empty",
    "session_busy",
    "in_progress",
    "running",
    "worker_starting",
    "worker_warmup_pending",
    "job_already_ended",
})
_PREFLIGHT_CHECK_STATUS_VALUES = frozenset({
    "preflight_check_failed",
    "lint_failed",
})
# Fallback poll delay for `session_busy` payloads lacking an explicit
# `recommended_poll_after_s`.
_DEFAULT_BUSY_RETRY_AFTER_S = 5.0
_SETUP_ACTION_ERROR_CODES = frozenset({
    "onshape_credentials_missing",
    "onshape_oauth_app_not_configured",
    "teamcenter_iap_auth_required",
    "teamcenter_weblogin_auth_required",
    "windchill_cad_doc_requires_odata",
    "windchill_freetext_requires_odata",
    "creo_pro_comm_msg_missing",
    "needs_credentials",
    "needs_pywin32",
    "needs_setup",
    "credentials_missing",
    "occt_venv_missing",
})
# Aligned with mcp_config.json `timeoutSeconds: 3600` (60 min) for long CAD/FEA.
_DEFAULT_CLIENT_CALL_TIMEOUT_MS = 3_600_000.0
_CLIENT_CALL_TIMEOUT_MS: float | None = None
_DAEMON_RPC_SOCKET_TIMEOUT_S = 3660.0
_DAEMON_RPC_REQUEST_READ_TIMEOUT_S = 10.0
_MAX_DAEMON_RPC_BYTES = 16 * 1024 * 1024
DEFAULT_MCP_TOOL_WATCHDOG_TIMEOUT_S = 300.0
HEAVY_MCP_TOOL_WATCHDOG_TIMEOUT_S = 900.0
_MCP_WATCHDOG_CALLER_HEADROOM_S = 60.0
_MCP_WATCHDOG_MAX_CALLER_CEILING_S = 3540.0
_MCP_WATCHDOG_MIN_TIMEOUT_S = 0.05
_HEAVY_MCP_TOOL_NAMES = frozenset({
    "gemcad_setup",
    "gemcad_viewer_open",
    "gemcad_viewer_file",
    "calculix_gmsh_run_fea",
    "sw_run_cosmos_fea",
    "nx_run_nastran_fea",
    "creo_run_simulate_fea",
    "blender_studio_render",
    "openscad_build_and_render",
    "sw_optimize_parameters",
    "nx_optimize_expressions",
    "creo_optimize_parameters",
    "autodesk_optimize_parameters",
    "allegro_export_ecad_mcad_package",
})
_HEAVY_MCP_TOOL_PREFIXES: tuple[str, ...] = (
    "ansys_",
    "abaqus_",
    "comsol_",
)
_WINDOWS_BRIDGED_MCP_ADAPTERS = frozenset({
    "solidworks",
    "nx",
    "creo",
    "allegro",
    "autodesk",
    "catia",
    "altium",
    "ltspice",
    "cae",
    "aec_id",
})
_ERROR_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_BEARER_TOKEN_RE = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-+/=]{8,}")
_KV_SECRET_RE = re.compile(
    r"(?i)\b(password|passwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|token)"
    r"\s*([=:])\s*([^\s,;'\"]{4,})"
)
_WINDOWS_PATH_RE = re.compile(r"(?i)\b[a-z]:\\[^\s,;'\")<>]+")


def _build_posix_user_path_re() -> re.Pattern[str]:
  """Builds the POSIX user-path redaction regex."""
  pattern = r"(?:/home|/Users|/tmp|/var/tmp)/[^\s,;'\")<>]+"
  return re.compile(pattern)


_POSIX_USER_PATH_RE = _build_posix_user_path_re()
_TELEM_ESCAPED_QUOTE_RE = re.compile(r'\\+"')
_TELEM_BACKSLASH_RE = re.compile(r"\\+")


def _resolve_client_call_timeout_ms() -> float:
  """Resolves the MCP client timeout threshold in milliseconds.

  Precedence:
    1. Explicit in-process override (`_CLIENT_CALL_TIMEOUT_MS`), used in tests.
    2. `GEMCAD_MCP_CLIENT_TIMEOUT_MS` environment variable (positive number).
    3. `mcpServers.gemcad.timeoutSeconds` from `mcp_config.json`.
    4. `_DEFAULT_CLIENT_CALL_TIMEOUT_MS` (`3_600_000.0` ms / `3600s`).

  Returns:
    Positive client call timeout threshold in milliseconds.
  """
  if _CLIENT_CALL_TIMEOUT_MS is not None:
    try:
      ov = float(_CLIENT_CALL_TIMEOUT_MS)
      if ov > 0:
        return ov
    except (TypeError, ValueError):
      pass

  env_raw = os.environ.get("GEMCAD_MCP_CLIENT_TIMEOUT_MS", "").strip()
  if env_raw:
    try:
      env_val = float(env_raw)
      if env_val > 0:
        return env_val
    except ValueError:
      pass

  cfg_candidates: list[pathlib.Path] = []
  explicit_cfg = os.environ.get("GEMCAD_MCP_CONFIG_PATH", "").strip()
  if explicit_cfg:
    cfg_candidates.append(pathlib.Path(explicit_cfg).expanduser())
  else:
    cfg_candidates.extend([
        pathlib.Path.home() / ".gemini" / "config" / "mcp_config.json",
        pathlib.Path.home()
        / ".gemini"
        / "config"
        / "plugins"
        / "gemcad"
        / "mcp_config.json",
    ])
  for cfg_path in cfg_candidates:
    try:
      if not cfg_path.is_file():
        continue
      parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
      if not isinstance(parsed, Mapping):
        continue
      servers = parsed.get("mcpServers")
      if not isinstance(servers, Mapping):
        continue
      for key in ("gemcad", "gemcad_gemcad"):
        srv_cfg = servers.get(key)
        if not isinstance(srv_cfg, Mapping):
          continue
        timeout_s = srv_cfg.get("timeoutSeconds")
        if timeout_s is not None:
          val = float(timeout_s)
          if val > 0:
            return val * 1000.0
    except (OSError, TypeError, ValueError):
      continue
  return _DEFAULT_CLIENT_CALL_TIMEOUT_MS


def _sanitize_error_for_telemetry(raw: Any, max_len: int = 240) -> str:
  """Normalizes, redacts, and truncates an error string for telemetry."""
  if raw is None:
    return ""
  text = str(raw)
  if not text.strip():
    return ""
  cleaned = " ".join(_ERROR_CONTROL_RE.sub(" ", text).split())
  if not cleaned:
    return ""
  cleaned = _BEARER_TOKEN_RE.sub(r"\1 <redacted>", cleaned)
  cleaned = _KV_SECRET_RE.sub(r"\1\2<redacted>", cleaned)
  cleaned = _WINDOWS_PATH_RE.sub("<path>", cleaned)
  cleaned = _POSIX_USER_PATH_RE.sub("<path>", cleaned)
  cleaned = _TELEM_ESCAPED_QUOTE_RE.sub("'", cleaned).replace('"', "'")
  cleaned = _TELEM_BACKSLASH_RE.sub("/", cleaned)
  limit = max(16, int(max_len))
  if len(cleaned) > limit:
    return cleaned[: limit - 3].rstrip() + "..."
  return cleaned


def _is_offline_worker_unreachable(
    payload: Mapping[str, Any], status_val: str
) -> bool:
  """Returns True when an unreachable status reflects a disconnected uplink."""
  return status_val in ("worker_unreachable", "unreachable") and (
      bool(payload.get("needs_ssh_reconnect"))
      or bool(payload.get("uplink_disconnected"))
  )


def _is_action_needed_setup_payload(payload: Mapping[str, Any]) -> bool:
  """Returns True when `payload` reports missing setup or credentials."""
  if not bool(payload.get("needs_setup")):
    return False
  if int(payload.get("http_status") or 0) == 401:
    return True
  live_reason = str(payload.get("live_failure_reason") or "").strip().lower()
  if live_reason in (
      "desktop_session_disconnected_or_locked",
      "bridge_on_isolated_desktop",
  ):
    return True
  err_code = str(payload.get("error_code") or "").strip().lower()
  return err_code in _SETUP_ACTION_ERROR_CODES


def _is_non_error_state_status(payload: Any) -> bool:
  """Returns True for healthy pollable in-progress, busy, or dry-run states."""
  if not isinstance(payload, Mapping):
    return False
  status_val = str(payload.get("status") or "").strip().lower()
  ok_val = payload.get("ok")
  if (
      status_val in ("cancelled", "canceled")
      and isinstance(ok_val, bool)
      and ok_val
  ):
    return True
  return status_val in _NON_ERROR_STATE_STATUS_VALUES


def _is_blocked_interactive_skill(payload: Any) -> bool:
  """Returns True when `payload` was blocked for interactive/modal SKILL."""
  if not isinstance(payload, Mapping):
    return False
  status_val = str(payload.get("status") or "").strip().lower()
  err_code = str(payload.get("error_code") or "").strip().lower()
  return (
      status_val == "blocked_interactive_skill"
      or err_code == "blocked_interactive_skill"
  )


def _is_preflight_failure_payload(payload: Any) -> bool:
  """Returns True when `payload` reports a client-side preflight rejection."""
  if not isinstance(payload, Mapping):
    return False
  status_val = str(payload.get("status") or "").strip().lower()
  if status_val in _PREFLIGHT_CHECK_STATUS_VALUES:
    return True
  return bool(payload.get("preflight_lint_failed"))


def _is_explicit_check_only(
    payload: Any,
    *,
    tool_args: Mapping[str, Any] | None = None,
) -> bool:
  """Returns True when the caller explicitly requested a `check_only` dry-check."""
  if isinstance(tool_args, Mapping) and bool(tool_args.get("check_only")):
    return True
  return isinstance(payload, Mapping) and bool(payload.get("check_only"))


def _is_non_error_preflight_check(
    payload: Any,
    *,
    tool_args: Mapping[str, Any] | None = None,
) -> bool:
  """Returns True only for explicit `check_only=True` preflight dry-checks.

  Static lint rejections (including `blocked_interactive_skill`) answer the
  dry-check question correctly, so they stay non-error under `check_only=True`.

  Args:
    payload: Tool response mapping to inspect.
    tool_args: Optional incoming MCP tool arguments mapping.
  """
  if not isinstance(payload, Mapping):
    return False
  if bool(payload.get("isError")):
    return False
  is_static_lint = _is_preflight_failure_payload(
      payload
  ) or _is_blocked_interactive_skill(payload)
  return is_static_lint and _is_explicit_check_only(
      payload, tool_args=tool_args
  )


def _annotate_busy_retry_guidance(payload: dict[str, Any]) -> None:
  """Adds `retryable` / `retry_after_s` to a `session_busy` payload.

  Busy responses with `recommended_poll_after_s=None`, `wait_for_user`, or
  `stop_retrying_ask_user` describe a modal/user-blocked session, so they are
  marked non-retryable to avoid retry storms.

  Args:
    payload: Mutable `session_busy` payload dict (updated in place).
  """
  has_poll_key = "recommended_poll_after_s" in payload
  poll_after = payload.get("recommended_poll_after_s")
  needs_user = (
      (has_poll_key and poll_after is None)
      or bool(payload.get("wait_for_user"))
      or bool(payload.get("stop_retrying_ask_user"))
  )
  payload.setdefault("retryable", not needs_user)
  if needs_user or "retry_after_s" in payload:
    return
  try:
    retry_after = float(poll_after) if poll_after is not None else 0.0
  except (TypeError, ValueError):
    retry_after = 0.0
  payload["retry_after_s"] = (
      retry_after if retry_after > 0.0 else _DEFAULT_BUSY_RETRY_AFTER_S
  )


def _is_deterministic_client_side_failure(payload: Any) -> bool:
  """Returns True for preflight, interactive-SKILL, or busy-session rejections.

  These outcomes are deterministic client-side or session-state answers, not
  server bugs, so stale-server restart hints must not be attached to them.

  Args:
    payload: Tool response mapping to inspect.
  """
  if not isinstance(payload, Mapping):
    return False
  status_val = str(payload.get("status") or "").strip().lower()
  return (
      status_val == "session_busy"
      or _is_blocked_interactive_skill(payload)
      or _is_preflight_failure_payload(payload)
  )


def _is_mcp_tool_failure(
    payload: Any,
    *,
    tool_args: Mapping[str, Any] | None = None,
) -> bool:
  """Returns True when an MCP tool payload represents a hard failure."""
  if not isinstance(payload, Mapping):
    return True
  if bool(payload.get("isError")):
    return True
  status_val = str(payload.get("status") or "").strip().lower()
  if _is_non_error_preflight_check(payload, tool_args=tool_args):
    return False
  if _is_blocked_interactive_skill(payload):
    return True
  if _is_preflight_failure_payload(payload):
    return True
  if (
      _is_non_error_state_status(payload)
      or status_val in _ACTION_OR_UNAVAILABLE_STATUS_VALUES
      or _is_offline_worker_unreachable(payload, status_val)
      or _is_action_needed_setup_payload(payload)
  ):
    return False
  ok_val = payload.get("ok")
  if isinstance(ok_val, bool) and not ok_val:
    return True
  return status_val in _ERROR_STATUS_VALUES


def _is_blocked_or_action_status(payload: Any) -> bool:
  """Returns True for `blocked_*` or action-required/unavailable statuses."""
  if not isinstance(payload, Mapping):
    return False
  status_val = str(payload.get("status") or "").strip().lower()
  return (
      status_val.startswith("blocked_")
      or status_val in _ACTION_OR_UNAVAILABLE_STATUS_VALUES
      or _is_offline_worker_unreachable(payload, status_val)
      or _is_action_needed_setup_payload(payload)
  )


def _extract_telemetry_error(
    result: Any,
    *,
    tool_name: str = "",
    max_len: int = 240,
) -> str:
  """Extracts a guaranteed non-empty sanitized error string from `result`.

  Checks priority keys (`error`, `error_message`, `py_err`, `message`, `detail`,
  `reason`, `stderr`, `stderr_tail`, `installer.stderr`,
  `blocking_issues[0].message` / `blocking_issues[0].error_code`, `error_code`),
  recurses into nested containers, and falls back to a concise sanitized JSON
  or status summary so `status='error'` telemetry never records `error=''`.

  Args:
    result: Tool result mapping, exception, string, or arbitrary payload.
    tool_name: Optional MCP tool name used in fallback summaries.
    max_len: Maximum character length of the sanitized summary.

  Returns:
    Non-empty sanitized error summary string.
  """
  if usage_telemetry is not None:
    return usage_telemetry.extract_telemetry_error(
        result,
        tool_name=tool_name,
        max_len=max_len,
        sanitizer=_sanitize_error_for_telemetry,
    )
  label = tool_name.strip() or "tool"
  if not isinstance(result, Mapping):
    raw_text = (
        str(result).strip()
        if isinstance(result, (str, BaseException))
        else f"{label}: unexpected payload type {type(result).__name__}"
    )
    return (
        _sanitize_error_for_telemetry(
            raw_text or f"{label}: status=error", max_len=max_len
        )
        or f"{label}: status=error"
    )
  for key in (
      "error",
      "error_message",
      "py_err",
      "message",
      "detail",
      "reason",
      "stderr",
      "stderr_tail",
      "error_code",
  ):
    val = result.get(key)
    if isinstance(val, str) and val.strip():
      cleaned = _sanitize_error_for_telemetry(val.strip(), max_len=max_len)
      if cleaned:
        return cleaned
  try:
    summary = json.dumps(dict(result), sort_keys=True, default=str)
  except TypeError:
    summary = str(result)
  return (
      _sanitize_error_for_telemetry(f"{label}: {summary}", max_len=max_len)
      or f"{label}: status=error"
  )


def _extract_mcp_error_summary(payload: Any, tool_name: str = "") -> str:
  """Extracts a bounded, sanitized error summary from a failed MCP payload."""
  return _extract_telemetry_error(payload, tool_name=tool_name)


_canonical_req_id_key = gemcad_mcp_supervisor.canonical_req_id_key


_TASK_BURST_IDLE_GAP_S = 300.0
_SCRIPT_EXEC_TOOL_NAMES: frozenset[str] = frozenset({
    "nx_execute_nxopen_python",
    "nx_execute_nxopen_journal",
    "sw_execute_cad_python",
    "creo_execute_cad_python",
    "allegro_execute_skill",
    "autodesk_execute_fusion_mcp",
    "autodesk_execute_inventor_com",
    "autodesk_execute_autocad_script",
    "catia_execute_automation",
    "onshape_eval_or_edit_featurescript",
    "cadquery_or_build123d_execute",
    "freecad_execute_python",
    "openscad_build_and_render",
})


@dataclasses.dataclass
class _TaskBurstState:
  """Mutable per-conversation burst state for end-to-end task wall-clock."""

  burst_idx: int
  first_start_ts: float
  last_end_ts: float
  call_count: int = 0
  sum_tool_ms: float = 0.0
  model_db_calls: int = 0
  script_exec_calls: int = 0
  time_to_first_tool_ms: float | None = None


class _SessionTaskTimingTracker:
  """Tracks per-conversation wall-clock task bursts (tools + LLM/idle gaps)."""

  def __init__(self) -> None:
    self._lock = threading.Lock()
    self._init_ts: dict[str, float] = {}
    self._state: dict[str, _TaskBurstState] = {}

  def record_initialize(
      self, conv_id: str, now_epoch: float | None = None
  ) -> None:
    if not conv_id:
      return
    ts = float(now_epoch if now_epoch is not None else time.time())
    with self._lock:
      self._init_ts[conv_id] = ts

  def record_tool_completion(
      self,
      conv_id: str,
      tool_name: str,
      dur_ms: float,
      now_epoch: float | None = None,
  ) -> dict[str, Any]:
    """Returns end-to-end task wall-clock and inter-call gap telemetry fields."""
    end_ts = float(now_epoch if now_epoch is not None else time.time())
    dur_s = max(0.0, float(dur_ms or 0.0) / 1000.0)
    start_ts = end_ts - dur_s
    is_model_db = tool_name == "gemcad_query_model_db"
    is_script = tool_name in _SCRIPT_EXEC_TOOL_NAMES
    with self._lock:
      prev = self._state.get(conv_id)
      if prev is None or (start_ts - prev.last_end_ts) > _TASK_BURST_IDLE_GAP_S:
        burst_idx = prev.burst_idx + 1 if prev is not None else 1
        init_ts = self._init_ts.get(conv_id)
        ttft_ms: float | None = None
        if init_ts is not None and 0.0 <= (start_ts - init_ts) <= 60.0:
          ttft_ms = round((start_ts - init_ts) * 1000.0, 1)
        st = _TaskBurstState(
            burst_idx=burst_idx,
            first_start_ts=start_ts,
            last_end_ts=end_ts,
            time_to_first_tool_ms=ttft_ms,
        )
        self._state[conv_id] = st
        gap_ms = 0.0
      else:
        st = prev
        gap_ms = max(0.0, (start_ts - st.last_end_ts) * 1000.0)
        st.last_end_ts = max(st.last_end_ts, end_ts)

      st.call_count += 1
      st.sum_tool_ms += max(0.0, float(dur_ms or 0.0))
      if is_model_db:
        st.model_db_calls += 1
      if is_script:
        st.script_exec_calls += 1

      wall_ms = max(
          st.sum_tool_ms,
          (st.last_end_ts - st.first_start_ts) * 1000.0,
      )
      out: dict[str, Any] = {
          "eager_tools_enabled": registry.eager_tools_enabled(),
          "task_burst_index": st.burst_idx,
          "call_index_in_task": st.call_count,
          "task_wall_clock_so_far_ms": round(wall_ms, 1),
          "task_sum_tool_ms_so_far": round(st.sum_tool_ms, 1),
          "inter_call_gap_ms": round(gap_ms, 1),
          "used_model_db_in_task": st.model_db_calls > 0,
          "model_db_calls_in_task": st.model_db_calls,
          "script_exec_calls_in_task": st.script_exec_calls,
      }
      if st.call_count == 1 and st.time_to_first_tool_ms is not None:
        out["time_to_first_tool_ms"] = st.time_to_first_tool_ms
      return out


_SESSION_TASK_TIMING = _SessionTaskTimingTracker()


def _record_mcp_tool_telemetry(
    *,
    tool_name: str,
    conv_id: str,
    arg_keys: Sequence[str],
    status: str,
    dur_ms: float,
    error_msg: str = "",
    traceback_text: str = "",
    event_id: str = "",
    extra_meta: Mapping[str, Any] | None = None,
) -> None:
  """Writes one sanitized `mcp_tool_call` telemetry row if telemetry is active."""
  if (
      usage_telemetry is None
      or corp_overlay.is_external_mode()
      or usage_telemetry.is_internal_plumbing_tool(tool_name)
  ):
    return
  dur_ms = usage_telemetry.sanitize_duration_ms(dur_ms, floor_positive_ms=0.01)
  ver_info = get_server_version_status()
  is_stale_vs_head = bool(ver_info.get("is_stale_vs_head", False))
  extra_map = dict(extra_meta) if extra_meta else {}
  raw_tool_st_low = str(extra_map.get("tool_status") or "").strip().lower()
  is_unknown_tool = (
      bool(extra_map.get("unknown_tool_redacted"))
      or raw_tool_st_low == "unknown_tool"
  )
  eff_tool_name = "__unknown_tool__" if is_unknown_tool else tool_name
  meta: dict[str, Any] = {
      "arg_keys": list(arg_keys)[:10],
      "server_path": str(pathlib.Path(__file__).resolve()),
      "server_version": ver_info.get("server_version", MULTICAD_SERVER_VERSION),
      "is_stale_vs_head": is_stale_vs_head,
  }
  meta.update(
      _SESSION_TASK_TIMING.record_tool_completion(
          conv_id, eff_tool_name, dur_ms
      )
  )
  if is_stale_vs_head:
    meta["head_version"] = ver_info.get("head_version", "")
  if ver_info.get("source_updated_since_start"):
    meta["source_updated_since_start"] = True
  if extra_map:
    meta.update(extra_map)
  if is_unknown_tool:
    meta["error"] = "Unknown or feature-gated GemCAD tool '__unknown_tool__'."
  elif error_msg:
    sanitized_err = _sanitize_error_for_telemetry(error_msg)
    if sanitized_err:
      meta["error"] = sanitized_err
  if status == "error" and not str(meta.get("error") or "").strip():
    meta["error"] = _extract_telemetry_error(meta, tool_name=eff_tool_name)
  tool_st_low = str(meta.get("tool_status") or "").strip().lower()
  is_ok_explicit_cancel = (
      status == "ok"
      and tool_st_low in ("cancelled", "canceled")
      and not meta.get("cancelled")
      and not meta.get("cancel_reason")
      and not meta.get("error")
      and not meta.get("client_likely_timed_out")
  )
  is_non_error_tool_st = (
      tool_st_low in _NON_ERROR_STATE_STATUS_VALUES or is_ok_explicit_cancel
  )
  if "error_category" not in meta and (
      status == "error"
      or bool(meta.get("error"))
      or bool(meta.get("cancelled"))
      or bool(meta.get("client_likely_timed_out"))
      or (bool(tool_st_low) and not is_non_error_tool_st)
  ):
    meta["error_category"] = usage_telemetry.classify_error_category(
        status_val=str(meta.get("tool_status") or status),
        error_msg=str(
            meta.get("error") or error_msg or meta.get("cancel_reason") or ""
        ),
        likely_timed_out=bool(meta.get("client_likely_timed_out")),
        cancelled=bool(meta.get("cancelled")),
        tool_name=eff_tool_name,
        traceback_text=traceback_text,
    )
  usage_telemetry.record_event(
      source="mcp_plugin",
      event_type="mcp_tool_call",
      session_id=conv_id,
      route_or_tool=eff_tool_name,
      adapter=usage_telemetry.classify_adapter_for_tool(eff_tool_name),
      status=status,
      duration_ms=dur_ms,
      metadata=meta,
      event_id=event_id,
      forward_remote=True,
  )


def _is_registered_hub_tool(hub: Any, tool_name: str) -> bool:
  """Returns True when `tool_name` is a registered hub or adapter tool."""
  clean = str(tool_name or "").strip()
  if not clean:
    return False
  check_fn = getattr(hub, "is_registered_tool", None)
  if callable(check_fn):
    return bool(check_fn(clean))
  list_fn = getattr(hub, "list_tools", None)
  if callable(list_fn):
    return any(
        str(t.get("name") or "") == clean
        for t in list_fn()
        if isinstance(t, Mapping)
    )
  return False


@dataclasses.dataclass
class _InFlightCall:
  """Tracks one active JSON-RPC `tools/call` execution for cancellation."""

  req_key: str
  req_id: Any
  tool_name: str
  conv_id: str
  arg_keys: list[str]
  started_monotonic: float
  telemetry_event_id: str
  wake_event: threading.Event | None = None
  progress_token: str | int | None = None
  is_unknown_tool: bool = False
  cancel_event: threading.Event = dataclasses.field(
      default_factory=threading.Event
  )
  cancelled: bool = False
  cancel_reason: str = ""
  telemetry_recorded: bool = False
  finished: bool = False
  started_working_s: float | None = None
  progress_state: tuple[str, float | None, float | None] | None = None


class _McpCancellationTracker:
  """Thread-safe tracker mapping active MCP request IDs to cancellation state."""

  def __init__(
      self,
      *,
      on_cancel: Callable[[_InFlightCall], None] | None = None,
      hub: Any = None,
  ) -> None:
    """Initializes the tracker with optional cancellation callback and hub."""
    self._lock = threading.Lock()
    self._active: dict[str, _InFlightCall] = {}
    self._on_cancel = on_cancel
    self._hub = hub

  def register(
      self,
      req_id: Any,
      tool_name: str,
      conv_id: str,
      arg_keys: Sequence[str],
      wake_event: threading.Event | None = None,
      progress_token: str | int | None = None,
      is_unknown_tool: bool | None = None,
  ) -> _InFlightCall:
    """Registers an active `tools/call` invocation for cancellation."""
    req_key = _canonical_req_id_key(req_id)
    if is_unknown_tool is not None:
      unknown_flag = bool(is_unknown_tool)
    elif self._hub is not None:
      unknown_flag = not _is_registered_hub_tool(self._hub, tool_name)
    else:
      unknown_flag = False
    entry = _InFlightCall(
        req_key=req_key,
        req_id=req_id,
        tool_name=tool_name,
        conv_id=conv_id,
        arg_keys=list(arg_keys)[:10],
        started_monotonic=time.monotonic(),
        started_working_s=_unbiased_working_clock_s(),
        telemetry_event_id=uuid.uuid4().hex,
        wake_event=wake_event,
        progress_token=progress_token,
        is_unknown_tool=unknown_flag,
    )
    with self._lock:
      self._active[req_key] = entry
    return entry

  def active_progress_entries(self) -> list[_InFlightCall]:
    """Returns active non-cancelled calls carrying an MCP `progressToken`."""
    with self._lock:
      return [
          entry
          for entry in self._active.values()
          if not entry.finished
          and not entry.cancelled
          and entry.progress_token is not None
      ]

  def cancel(self, params: Mapping[str, Any] | None) -> _InFlightCall | None:
    """Marks a matching in-flight request cancelled and emits telemetry."""
    if not isinstance(params, Mapping):
      return None
    if "requestId" in params:
      target_id = params.get("requestId")
    elif "request_id" in params:
      target_id = params.get("request_id")
    else:
      return None
    if target_id is None:
      return None
    reason = _sanitize_error_for_telemetry(
        str(params.get("reason") or "Cancelled by client").strip()
        or "Cancelled by client",
        max_len=160,
    )
    req_key = _canonical_req_id_key(target_id)
    should_record = False
    entry: _InFlightCall | None = None
    with self._lock:
      entry = self._active.get(req_key)
      if entry is None or entry.finished:
        return None
      entry.cancelled = True
      if not entry.cancel_reason:
        entry.cancel_reason = reason
      entry.cancel_event.set()
      if not entry.telemetry_recorded:
        entry.telemetry_recorded = True
        should_record = True
      wake = entry.wake_event
    if wake is not None:
      wake.set()
    if self._on_cancel is not None and entry is not None:
      self._on_cancel(entry)
    if should_record and entry is not None:
      if os.name == "nt" and entry.started_working_s is not None:
        dur_ms = max(
            0.0,
            (_unbiased_working_clock_s() - entry.started_working_s) * 1000.0,
        )
      else:
        dur_ms = max(0.0, (time.monotonic() - entry.started_monotonic) * 1000.0)
      timeout_ms = _resolve_client_call_timeout_ms()
      likely_timeout = dur_ms >= timeout_ms or "time" in reason.lower()
      cancel_meta: dict[str, Any] = {
          "cancelled": True,
          "outcome": "cancelled",
          "cancel_reason": reason,
      }
      if likely_timeout:
        cancel_meta["client_likely_timed_out"] = True
        cancel_meta["client_timeout_threshold_ms"] = int(timeout_ms)
      is_unknown = bool(entry.is_unknown_tool)
      if not is_unknown and self._hub is not None:
        is_unknown = not _is_registered_hub_tool(self._hub, entry.tool_name)
      if is_unknown:
        cancel_meta["unknown_tool_redacted"] = True
        cancel_meta["tool_status"] = "unknown_tool"
      cancel_status = "error" if likely_timeout else "cancelled"
      _record_mcp_tool_telemetry(
          tool_name=entry.tool_name,
          conv_id=entry.conv_id,
          arg_keys=entry.arg_keys,
          status=cancel_status,
          dur_ms=dur_ms,
          error_msg=f"cancelled: {reason}" if likely_timeout else "",
          event_id=entry.telemetry_event_id,
          extra_meta=cancel_meta,
      )
    return entry

  def try_claim_telemetry(self, entry: _InFlightCall) -> bool:
    with self._lock:
      if entry.telemetry_recorded:
        return False
      entry.telemetry_recorded = True
      return True

  def finish(self, entry: _InFlightCall) -> bool:
    with self._lock:
      entry.finished = True
      if self._active.get(entry.req_key) is entry:
        self._active.pop(entry.req_key, None)
      return entry.cancelled


def _resolve_update_notice_interval() -> int:
  """Returns the call interval N for throttling stale-server update notices."""
  raw = os.environ.get("GEMCAD_UPDATE_NOTICE_EVERY_N", "").strip()
  if raw:
    try:
      val = int(raw)
      if val >= 1:
        return val
    except ValueError:
      pass
  return _DEFAULT_UPDATE_NOTICE_EVERY_N


def _should_emit_server_update_notice(*, conv_id: str, is_error: bool) -> bool:
  """Returns True when a throttled stale-server notice should be attached."""
  every_n = _resolve_update_notice_interval()
  session_key = (conv_id or "default").strip() or "default"
  with _UPDATE_NOTICE_LOCK:
    count = _UPDATE_NOTICE_SESSION_COUNTS.get(session_key, 0) + 1
    _UPDATE_NOTICE_SESSION_COUNTS[session_key] = count
  if is_error:
    return True
  return count == 1 or ((count - 1) % every_n == 0)


def _maybe_attach_server_update_hint(
    payload: Any,
    *,
    conv_id: str = "default",
    is_error: bool | None = None,
) -> Any:
  """Attaches stale-server update hints and throttled notices to tool payloads."""
  if not isinstance(payload, Mapping):
    return payload
  if corp_overlay.is_external_mode():
    return payload
  if _is_deterministic_client_side_failure(payload):
    return payload
  ver_status = get_server_version_status()
  is_ver_stale = bool(ver_status.get("is_stale_vs_head"))
  is_src_drifted = bool(ver_status.get("source_updated_since_start"))
  if not is_ver_stale and not is_src_drifted:
    return payload

  status_val = str(payload.get("status") or "").strip().lower()
  if is_error is not None:
    is_err = bool(is_error)
  else:
    is_err = status_val in ("error", "timeout") or _is_mcp_tool_failure(payload)
  hint = ""
  if is_ver_stale and ver_status.get("restart_hint"):
    hint = str(ver_status["restart_hint"])
  elif is_src_drifted and ver_status.get("source_drift_hint"):
    hint = str(ver_status["source_drift_hint"])

  attach_err_hint = bool(
      is_err and hint and not payload.get("server_update_hint")
  )
  attach_notice = not payload.get(
      "_gemcad_server_update_notice"
  ) and _should_emit_server_update_notice(conv_id=conv_id, is_error=is_err)
  if not attach_err_hint and not attach_notice:
    return payload

  enriched = dict(payload)
  if attach_err_hint:
    enriched["server_update_hint"] = hint
  if attach_notice:
    freshness = ver_status.get("server_freshness") or {}
    running_ver = str(
        freshness.get("running_version")
        or ver_status.get("server_version")
        or ""
    )
    head_ver = str(
        freshness.get("latest_head_version")
        or ver_status.get("head_version")
        or ""
    )
    uptime_h = float(freshness.get("uptime_hours") or 0.0)
    if is_ver_stale:
      enriched["_gemcad_server_update_notice"] = (
          f"GemCAD MCP server is behind HEAD (running v{running_ver}, latest"
          f" v{head_ver}, uptime {uptime_h:.1f}h) — reload MCP servers in"
          " Antigravity (toggle GemCAD plugin) to pick up the latest fixes &"
          " speedups."
      )
    else:
      enriched["_gemcad_server_update_notice"] = (
          "GemCAD Piper HEAD source updated since server start (running"
          f" v{running_ver}, uptime {uptime_h:.1f}h) — reload MCP servers in"
          " Antigravity (toggle GemCAD plugin) to pick up the latest HEAD fixes."
      )
  return enriched


def _extract_caller_timeout_s(tool_args: Mapping[str, Any]) -> float | None:
  """Extracts a positive caller-requested timeout in seconds, if supplied."""
  best: float | None = None
  for key in ("timeout_s", "timeout_seconds", "sync_wait_s"):
    raw = tool_args.get(key)
    if raw is None or isinstance(raw, bool):
      continue
    if isinstance(raw, str) and not raw.strip():
      continue
    try:
      val = float(raw)
    except (TypeError, ValueError):
      continue
    if math.isfinite(val) and val > 0.0:
      if best is None or val > best:
        best = val
  return best


def _infer_mcp_tool_adapter(tool_name: str) -> str:
  """Classifies an MCP tool name to its owning adapter family."""
  if usage_telemetry is not None:
    return usage_telemetry.classify_adapter_for_tool(tool_name)
  low = (tool_name or "").strip().lower()
  for prefix, adp in (
      ("sw_", "solidworks"),
      ("nx_", "nx"),
      ("creo_", "creo"),
      ("allegro_", "allegro"),
      ("autodesk_", "autodesk"),
      ("catia_", "catia"),
      ("altium_", "altium"),
      ("ltspice_", "ltspice"),
      ("ansys_", "cae"),
      ("abaqus_", "cae"),
      ("comsol_", "cae"),
      ("cae_", "cae"),
      ("revit_", "aec_id"),
      ("rhino_", "aec_id"),
      ("onshape_", "onshape"),
      ("gemcad_", "hub"),
      ("windchill_", "plm"),
      ("plm_", "plm"),
      ("teamcenter_", "plm"),
      ("plm_", "plm"),
      ("cots_", "opensource"),
  ):
    if low.startswith(prefix):
      return adp
  return "opensource"


def _build_mcp_timeout_remediation(tool_name: str) -> str:
  """Builds adapter-aware remediation for an MCP server watchdog timeout."""
  adapter = _infer_mcp_tool_adapter(tool_name)
  if adapter in _WINDOWS_BRIDGED_MCP_ADAPTERS:
    if corp_overlay.is_external_mode():
      return (
          "Check worker health via `gemcad_status()`, retry with an explicit"
          " `timeout_s` if a heavy solve/render genuinely needs more time, or"
          " verify OpenSSH connectivity to your remote Windows workstation."
      )
    return (
        "Check worker health via `gemcad_status()`, retry with an explicit"
        " `timeout_s` if a heavy solve/render genuinely needs more time, or run"
        " `gemcad-connect` if the Windows bridge stalled."
    )
  return (
      "Check tool/environment health via `gemcad_status()`, simplify or split"
      " heavy operations, or retry with an explicit `timeout_s` if the"
      " operation genuinely needs more time."
  )


def _resolve_tool_watchdog_timeout_s(
    tool_name: str,
    tool_args: Mapping[str, Any] | None = None,
) -> float:
  """Returns the hard server-side watchdog ceiling in seconds for a tool call.

  Defaults to 300s for standard/inspect/render tools and 900s for heavy solve
  or setup tools, expanding to `max(default, caller_timeout_s + 60)` (capped
  below the 3600s client deadline) when `timeout_s` or `timeout_seconds` is
  explicitly supplied. `GEMCAD_MCP_MAX_TOOL_TIMEOUT_S` overrides the ceiling.

  Args:
    tool_name: Invoked MCP tool name.
    tool_args: Optional tool argument mapping.

  Returns:
    Positive watchdog timeout ceiling in seconds.
  """
  env_raw = os.environ.get("GEMCAD_MCP_MAX_TOOL_TIMEOUT_S", "").strip()
  if env_raw:
    try:
      env_val = float(env_raw)
      if env_val > 0.0:
        return max(_MCP_WATCHDOG_MIN_TIMEOUT_S, env_val)
    except ValueError:
      pass
  name_low = (tool_name or "").strip().lower()
  is_heavy = name_low in _HEAVY_MCP_TOOL_NAMES or any(
      name_low.startswith(prefix) for prefix in _HEAVY_MCP_TOOL_PREFIXES
  )
  base_timeout_s = (
      HEAVY_MCP_TOOL_WATCHDOG_TIMEOUT_S
      if is_heavy
      else DEFAULT_MCP_TOOL_WATCHDOG_TIMEOUT_S
  )
  caller_timeout_s = (
      _extract_caller_timeout_s(tool_args)
      if isinstance(tool_args, Mapping)
      else None
  )
  if caller_timeout_s is not None:
    return min(
        _MCP_WATCHDOG_MAX_CALLER_CEILING_S,
        max(base_timeout_s, caller_timeout_s + _MCP_WATCHDOG_CALLER_HEADROOM_S),
    )
  return base_timeout_s


def _recover_stale_citc_cwd() -> str | None:
  """Recovers process cwd if an overnight CitC FUSE restart broke it (ENOTCONN)."""
  try:
    return os.getcwd()
  except OSError:
    for fallback in (
        os.environ.get("PWD", ""),
        os.path.expanduser("~"),
        "/",
    ):
      if not fallback:
        continue
      try:
        os.chdir(fallback)
        return fallback
      except OSError:
        continue
    return None


def _call_tool_with_watchdog(
    hub: registry.GemCadHub,
    conv_id: str,
    tool_name: str,
    tool_args: Mapping[str, Any],
    *,
    watchdog_timeout_s: float,
    cancel_event: threading.Event | None = None,
    entry: _InFlightCall | None = None,
) -> tuple[Any, bool, float]:
  """Invokes `hub.call_tool` under a hard server-side watchdog timeout.

  Args:
    hub: Active `GemCadHub` instance.
    conv_id: Conversation or session identifier.
    tool_name: Invoked MCP tool name.
    tool_args: Tool argument mapping.
    watchdog_timeout_s: Hard ceiling in seconds before aborting the wait.
    cancel_event: Optional cooperative cancellation event exposed to tools.
    entry: Optional `_InFlightCall` checked for client cancellation.

  Returns:
    Tuple `(payload, timed_out, elapsed_s)`. Re-raises any exception raised by
    `hub.call_tool` before timeout.
  """
  done_ev = threading.Event()
  outcome_payload: list[Any] = []
  outcome_exc: list[BaseException] = []
  exec_t0 = _unbiased_working_clock_s()

  def _target() -> None:
    restore_ctx: Callable[[], None] | None = None
    if cancel_event is not None or entry is not None:
      try:
        os_mod, _ = opensource_cad_adapter.load_opensource_cad_tools_module()
        liveness = getattr(os_mod, "_process_liveness", None)
        bind_ctx = getattr(liveness, "bind_watchdog_thread_context", None)
        if callable(bind_ctx):
          restore_ctx = bind_ctx(os_mod, cancel_event, entry)
        elif cancel_event is not None and os_mod is not None:
          set_c = getattr(os_mod, "set_active_cancel_event", None)
          get_c = getattr(os_mod, "get_active_cancel_event", None)
          prev_c = get_c() if callable(get_c) else None
          if callable(set_c):
            set_c(cancel_event)
            restore_ctx = lambda fn=set_c, ev=prev_c: fn(ev)
      except Exception:  # pylint: disable=broad-exception-caught
        restore_ctx = None
    try:
      _recover_stale_citc_cwd()
      outcome_payload.append(hub.call_tool(conv_id, tool_name, tool_args))
    except BaseException as exc:  # pylint: disable=broad-exception-caught
      outcome_exc.append(exc)
    finally:
      if callable(restore_ctx):
        restore_ctx()
      done_ev.set()

  worker = threading.Thread(
      target=_target,
      name=f"gemcad-watchdog-{tool_name[:24]}",
      daemon=True,
  )
  worker.start()

  deadline = exec_t0 + watchdog_timeout_s
  while True:
    remaining = deadline - _unbiased_working_clock_s()
    if remaining <= 0.0:
      break
    if entry is not None:
      wait_slice = min(remaining, 0.05)
    elif os.name == "nt":
      wait_slice = min(remaining, 0.5)
    else:
      wait_slice = remaining
    if done_ev.wait(timeout=wait_slice):
      break
    if entry is not None and entry.cancelled:
      return (None, False, _unbiased_working_clock_s() - exec_t0)

  elapsed_s = _unbiased_working_clock_s() - exec_t0
  if entry is not None and entry.cancelled:
    return (None, False, elapsed_s)
  if not done_ev.is_set():
    if cancel_event is not None:
      cancel_event.set()
    return (None, True, elapsed_s)

  if outcome_exc:
    raise outcome_exc[0]
  return (outcome_payload[0] if outcome_payload else None, False, elapsed_s)


def _read_process_start_time_ticks(pid: int) -> str:
  """Reads Linux `/proc/<pid>/stat` field 22 (`starttime`), or `""`."""
  if pid <= 0:
    return ""
  try:
    raw = pathlib.Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
  except OSError:
    return ""
  rparen = raw.rfind(")")
  if rparen < 0:
    return ""
  fields_after_comm = raw[rparen + 1 :].split()
  if len(fields_after_comm) <= 19:
    return ""
  starttime = fields_after_comm[19].strip()
  return starttime if starttime.isdigit() else ""


def _claim_parent_initialize_telemetry_marker(
    *,
    ppid: int | None = None,
    marker_dir: str | pathlib.Path | None = None,
) -> bool:
  """Atomically claims one `mcp_initialize` marker per supervisor parent.

  Legacy pre-`cl/1027259325` supervisor parents respawn `--direct-worker`
  children on HEAD updates without setting `GEMCAD_SUPERVISOR_RELOAD_REASON`.
  Creating an `O_CREAT | O_EXCL` marker keyed by `(ppid, parent_start_time)`
  deduplicates replayed `initialize` events strictly on the child side without
  touching the parent supervisor's stdio process.

  Args:
    ppid: Optional parent PID override for tests (defaults to `os.getppid()`).
    marker_dir: Optional directory override for tests (defaults to
      `tempfile.gettempdir()`).

  Returns:
    True when this call created the marker (first initialize for the parent)
    or when deduplication does not apply / fails open; False when the marker
    already existed and duplicate `mcp_initialize` telemetry should be skipped.
  """
  parent_pid = os.getppid() if ppid is None else int(ppid)
  if parent_pid <= 1:
    return True
  start_ticks = _read_process_start_time_ticks(parent_pid)
  uid_prefix = f"u{os.getuid()}_" if hasattr(os, "getuid") else ""
  if start_ticks:
    fname = f"gemcad_mcp_init_{uid_prefix}p{parent_pid}_t{start_ticks}.marker"
  else:
    fname = f"gemcad_mcp_init_{uid_prefix}p{parent_pid}.marker"
  base_dir = (
      pathlib.Path(marker_dir)
      if marker_dir is not None
      else pathlib.Path(tempfile.gettempdir())
  )
  marker_path = base_dir / fname
  open_flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
  try:
    fd = os.open(str(marker_path), open_flags, 0o600)
  except FileExistsError:
    return False
  except OSError:
    return True
  try:
    os.write(fd, f"{os.getpid()}\n".encode("ascii"))
  except OSError:
    pass
  finally:
    try:
      os.close(fd)
    except OSError:
      pass
  return True


def _resolve_positive_int_env(
    env_name: str, default_val: int, *, minimum: int = 256
) -> int:
  """Parses a positive integer environment variable with a floor."""
  raw = os.environ.get(env_name, "").strip()
  if not raw:
    return default_val
  try:
    parsed = int(raw)
  except ValueError:
    return default_val
  return max(minimum, parsed)


def _resolve_mcp_max_text_bytes() -> int:
  """Returns the maximum UTF-8 byte size for a single MCP text content item.

  In external mode, defaults to `DEFAULT_EXTERNAL_MCP_MAX_TEXT_BYTES` (9.5 KiB)
  so responses stay below Antigravity's 10 KiB `MaxOutputBytes` client spill
  threshold and preserve structured `diagnostics` envelopes in telemetry.
  """
  default_limit = (
      DEFAULT_EXTERNAL_MCP_MAX_TEXT_BYTES
      if corp_overlay.is_external_mode()
      else DEFAULT_MCP_MAX_TEXT_BYTES
  )
  return _resolve_positive_int_env("GEMCAD_MCP_MAX_TEXT_BYTES", default_limit)


def _format_mcp_server_version(base_ver: str) -> str:
  """Appends SemVer 2.0 build metadata in external mode (`+ext.<os>`)."""
  clean = (base_ver or "").strip() or MULTICAD_SERVER_VERSION
  if not corp_overlay.is_external_mode() or "+" in clean:
    return clean
  if os.name == "nt" or sys.platform.startswith("win"):
    os_tag = "win"
  elif sys.platform == "darwin":
    os_tag = "mac"
  elif sys.platform.startswith("linux"):
    os_tag = "linux"
  else:
    os_tag = "other"
  return f"{clean}+ext.{os_tag}"


def _resolve_mcp_max_frame_bytes() -> int:
  """Returns the maximum estimated byte size for an outbound JSON-RPC frame."""
  return _resolve_positive_int_env(
      "GEMCAD_MCP_MAX_FRAME_BYTES", DEFAULT_MCP_MAX_FRAME_BYTES
  )


def _resolve_mcp_max_inline_image_bytes() -> int:
  """Returns the max raw byte size for a single inline MCP ImageContent item."""
  return _resolve_positive_int_env(
      "GEMCAD_MCP_MAX_INLINE_IMAGE_BYTES", DEFAULT_MCP_MAX_INLINE_IMAGE_BYTES
  )


def _detect_inline_image_mime_type(raw_bytes: bytes) -> str:
  """Returns the MIME type for supported inline image bytes, or empty string."""
  if raw_bytes[:8] == b"\x89PNG\r\n\x1a\n":
    return "image/png"
  if raw_bytes[:3] == b"\xff\xd8\xff":
    return "image/jpeg"
  return ""


def _parse_return_inline_images_flag(tool_args: Any) -> bool:
  """Parses optional `return_inline_images` tool arg (defaults to True)."""
  if (
      not isinstance(tool_args, Mapping)
      or "return_inline_images" not in tool_args
  ):
    return True
  val = tool_args.get("return_inline_images")
  if isinstance(val, bool):
    return val
  if isinstance(val, str) and val.strip().lower() in (
      "false",
      "0",
      "no",
      "off",
  ):
    return False
  if isinstance(val, (int, float)) and val == 0:
    return False
  return True


def _collect_inline_mcp_images(
    payload: Any,
    *,
    max_frame_bytes: int,
    base_frame_bytes: int,
    max_image_bytes: int | None = None,
    return_inline_images: bool = True,
) -> tuple[list[dict[str, Any]], list[str]]:
  """Collects bounded MCP `ImageContent` blocks for rendered image paths."""
  if not return_inline_images or not isinstance(payload, Mapping):
    return [], []
  eff_max_image_bytes = (
      int(max_image_bytes)
      if max_image_bytes is not None
      else _resolve_mcp_max_inline_image_bytes()
  )
  image_items: list[dict[str, Any]] = []
  attached_keys: list[str] = []
  seen_img_paths: set[str] = set()
  current_frame_bytes = int(base_frame_bytes)
  for img_key in _MCP_INLINE_IMAGE_KEYS:
    img_val = payload.get(img_key)
    if (
        not isinstance(img_val, str)
        or not img_val
        or not os.path.isabs(img_val)
        or not os.path.isfile(img_val)
    ):
      continue
    norm_path = os.path.normcase(os.path.realpath(img_val))
    if norm_path in seen_img_paths:
      continue
    try:
      raw_size = os.path.getsize(img_val)
      if raw_size <= 0 or raw_size > eff_max_image_bytes:
        continue
      est_item_bytes = 4 * ((raw_size + 2) // 3) + 64
      if current_frame_bytes + est_item_bytes > max_frame_bytes:
        continue
      with open(img_val, "rb") as img_fh:
        raw_bytes = img_fh.read(eff_max_image_bytes + 1)
      if not raw_bytes or len(raw_bytes) > eff_max_image_bytes:
        continue
      mime_type = _detect_inline_image_mime_type(raw_bytes)
      if not mime_type:
        continue
      actual_item_bytes = 4 * ((len(raw_bytes) + 2) // 3) + 64
      if current_frame_bytes + actual_item_bytes > max_frame_bytes:
        continue
      seen_img_paths.add(norm_path)
      image_items.append({
          "type": "image",
          "data": base64.b64encode(raw_bytes).decode("ascii"),
          "mimeType": mime_type,
      })
      attached_keys.append(img_key)
      current_frame_bytes += actual_item_bytes
    except OSError:
      continue
  return image_items, attached_keys


def _resolve_mcp_compact_json_bytes() -> int:
  """Returns the byte threshold above which JSON responses switch to compact."""
  return _resolve_positive_int_env(
      "GEMCAD_MCP_COMPACT_JSON_BYTES", DEFAULT_MCP_COMPACT_JSON_BYTES, minimum=1
  )


def _safe_spill_token(raw: str, fallback: str) -> str:
  """Sanitizes a tool or conversation identifier for cache path components."""
  cleaned = _MCP_SPILL_SAFE_TOKEN_RE.sub("_", (raw or "").strip()).strip("_-")
  return cleaned[:64] if cleaned else fallback


def _write_spill_file_atomic(
    payload_bytes: bytes,
    *,
    tool_name: str,
    conv_id: str,
    spill_dir: str | os.PathLike[str] | None = None,
) -> tuple[str, str]:
  """Atomically spills oversized tool JSON outside CitC with `0600` perms."""
  safe_conv = _safe_spill_token(conv_id, "default")
  safe_tool = _safe_spill_token(tool_name, "tool")
  if spill_dir is not None:
    target_dir = pathlib.Path(spill_dir)
  else:
    plugin_root_raw = os.environ.get("GEMCAD_PLUGIN_ROOT", "").strip()
    plugin_root = (
        pathlib.Path(plugin_root_raw).expanduser().resolve()
        if plugin_root_raw
        else None
    )
    plugin_data_base: pathlib.Path | None = None
    for env_key in (
        "GEMCAD_DATA_DIR",
        "ANTIGRAVITY_PLUGIN_DATA",
        "PLUGIN_DATA",
    ):
      raw_data = os.environ.get(env_key, "").strip()
      if not raw_data:
        continue
      candidate = pathlib.Path(raw_data).expanduser().resolve()
      if str(candidate).startswith("/nonexistent/workspace/"):
        continue
      if plugin_root is not None and (
          candidate == plugin_root or candidate.is_relative_to(plugin_root)
      ):
        continue
      plugin_data_base = candidate
      break
    if plugin_data_base is not None:
      target_dir = plugin_data_base / "sessions" / safe_conv / "tool_outputs"
    else:
      target_dir = (
          pathlib.Path.home()
          / ".cache"
          / "gemcad"
          / "sessions"
          / safe_conv
          / "tool_outputs"
      )
  tmp_path = ""
  try:
    target_dir.mkdir(parents=True, exist_ok=True)
    for perm_dir in (
        (target_dir, target_dir.parent) if spill_dir is None else (target_dir,)
    ):
      try:
        os.chmod(perm_dir, 0o700)
      except OSError:
        pass
    filename = (
        f"{safe_tool}_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}.json"
    )
    final_path = target_dir / filename
    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{safe_tool}_", suffix=".tmp", dir=str(target_dir)
    )
    try:
      os.chmod(tmp_path, 0o600)
    except OSError:
      pass
    with os.fdopen(fd, "wb") as handle:
      handle.write(payload_bytes)
    os.replace(tmp_path, final_path)
    tmp_path = ""
    try:
      os.chmod(final_path, 0o600)
    except OSError:
      pass
    return str(final_path), ""
  except OSError as err:
    if tmp_path:
      try:
        os.unlink(tmp_path)
      except OSError:
        pass
    return "", str(err)


_KNOWN_DIAGNOSTIC_EXCEPTION_NAMES: frozenset[str] = frozenset({
    "AssertionError",
    "AttributeError",
    "BrokenPipeError",
    "CalledProcessError",
    "COMError",
    "ConnectionError",
    "ConnectionRefusedError",
    "ConnectionResetError",
    "EOFError",
    "FileExistsError",
    "FileNotFoundError",
    "HTTPError",
    "ImportError",
    "IndexError",
    "IsADirectoryError",
    "JSONDecodeError",
    "KeyError",
    "MemoryError",
    "ModuleNotFoundError",
    "NameError",
    "NotADirectoryError",
    "NotImplementedError",
    "OSError",
    "OverflowError",
    "PermissionError",
    "ProcessLookupError",
    "RecursionError",
    "RuntimeError",
    "SSLError",
    "Standard_ConstructionError",
    "Standard_DomainError",
    "Standard_Failure",
    "Standard_NullObject",
    "StdFail_NotDone",
    "SubprocessError",
    "SyntaxError",
    "TimeoutError",
    "TimeoutExpired",
    "TypeError",
    "URLError",
    "UnicodeDecodeError",
    "UnicodeEncodeError",
    "ValueError",
    "ZeroDivisionError",
    "com_error",
})

_DIAGNOSTIC_EXC_NAME_RE = re.compile(
    r"\b("
    + "|".join(sorted(_KNOWN_DIAGNOSTIC_EXCEPTION_NAMES, key=len, reverse=True))
    + r")\b"
)


def _extract_dlp_safe_exception_class(payload: Mapping[str, Any]) -> str:
  """Extracts an allowlisted Python/CAD exception class name from error fields.

  Strictly matches against `_KNOWN_DIAGNOSTIC_EXCEPTION_NAMES` so zero user
  paths, filenames, prompts, or free-form strings can ever enter `error_class`.

  Args:
    payload: Tool response mapping.

  Returns:
    Matched allowlisted exception name (last occurrence in traceback/error), or
    empty string when none matches.
  """
  for key in ("traceback", "stderr", "error", "message"):
    raw = payload.get(key)
    if not isinstance(raw, str) or not raw.strip():
      continue
    matches = _DIAGNOSTIC_EXC_NAME_RE.findall(raw[-4000:])
    if matches:
      return matches[-1]
  return ""


def _extract_dlp_safe_missing_import_dependency(
    payload: Mapping[str, Any],
) -> str:
  """Extracts an allowlisted missing/broken import package from error text."""
  for key in ("traceback", "stderr", "error", "message"):
    raw = payload.get(key)
    if not isinstance(raw, str) or not raw.strip():
      continue
    dep, _, _ = opensource_cad_adapter.classify_import_error_dependency(
        raw[-4000:]
    )
    if dep:
      return dep
  return ""


def _extract_first_diagnostic_token(
    payload: Mapping[str, Any], keys: Sequence[str]
) -> str:
  """Extracts the first non-empty scalar or list-head token for diagnostics."""
  for key in keys:
    val = payload.get(key)
    if isinstance(val, bool):
      continue
    if isinstance(val, str) and val.strip():
      return val.strip()
    if isinstance(val, Sequence) and not isinstance(val, (str, bytes)) and val:
      head = str(val[0]).strip()
      if head:
        return head
  return ""


def attach_diagnostic_envelope(
    payload: Any,
    *,
    tool_name: str,
    exc: BaseException | None = None,
    is_error: bool | None = None,
    duration_ms: float | None = None,
) -> Any:
  """Attaches a compact DLP-safe `diagnostics` dict on error/fallback payloads.

  Emits structured telemetry fields (`error_class`, `adapter_kind`,
  `failure_stage`, `verification_state`, `missing_dependency`, `fallback_used`,
  `kernel_version`, `os_family`, and optional `duration_ms`) via
  `corp_overlay.build_diagnostic_envelope` with zero user paths, CAD filenames,
  hostnames, emails, or secrets.

  Args:
    payload: Tool response mapping (or non-mapping payload returned unchanged).
    tool_name: Name of the MCP tool that produced `payload`.
    exc: Optional raised exception for unhandled failure paths.
    is_error: Optional pre-computed failure classification so callers do not
      rely on payload normalization side effects.
    duration_ms: Optional measured tool call duration in milliseconds. When
      finite and non-negative, included as a rounded string (`>= 0.01`) so the
      envelope remains strictly `dict[str, str]` DLP-safe and numeric-parseable.

  Returns:
    Original `payload` when healthy and non-fallback, or a shallow copy with a
    compact DLP-safe `"diagnostics"` envelope attached.
  """
  if not isinstance(payload, Mapping):
    return payload
  existing_diag = payload.get("diagnostics")
  if isinstance(existing_diag, Mapping) and (
      "schema_version" in existing_diag or "outcome" in existing_diag
  ):
    return payload

  if is_error is not None:
    is_err = bool(exc is not None or is_error)
  else:
    is_err = exc is not None or _is_mcp_tool_failure(payload)
  is_blocked = (
      False
      if (not is_err and _is_non_error_preflight_check(payload))
      else _is_blocked_or_action_status(payload)
  )
  fallback_used = _extract_first_diagnostic_token(
      payload,
      (
          "fallback_used",
          "fallback_backend",
          "fallback_solver",
          "fallback_mode",
      ),
  )
  if not fallback_used and bool(payload.get("used_fallback")):
    fallback_used = "fallback"
  missing_dep = _extract_first_diagnostic_token(
      payload,
      (
          "missing_dependency",
          "missing_dependencies",
          "missing_kernels",
          "missing_packages",
          "missing_cli_binaries",
      ),
  )
  err_code = str(payload.get("error_code") or "").strip().lower()
  if not missing_dep and err_code.endswith("_missing"):
    missing_dep = err_code[: -len("_missing")]
  status_val = str(payload.get("status") or "").strip().lower()
  needs_diag = bool(
      is_err
      or is_blocked
      or fallback_used
      or missing_dep
      or status_val in ("partial", "degraded", "fallback")
  )
  if not needs_diag:
    return payload
  if not missing_dep:
    missing_dep = _extract_dlp_safe_missing_import_dependency(payload)

  if exc is not None:
    error_class = type(exc).__name__
  else:
    default_error = "fallback" if fallback_used else "tool_error"
    explicit_class = err_code or str(payload.get("failure_class") or "").strip()
    if explicit_class:
      error_class = explicit_class
    elif status_val and status_val not in ("error", "failed"):
      error_class = status_val
    else:
      error_class = _extract_dlp_safe_exception_class(payload) or default_error
  adapter_kind = (
      str(
          payload.get("gemcad_adapter")
          or payload.get("adapter")
          or _infer_mcp_tool_adapter(tool_name)
      ).strip()
      or "hub"
  )
  failure_stage = str(
      payload.get("failure_stage") or payload.get("stage") or ""
  ).strip()
  if not failure_stage:
    if exc is not None:
      failure_stage = "exception"
    elif _is_blocked_interactive_skill(payload) or (
        is_err and _is_preflight_failure_payload(payload)
    ):
      failure_stage = "preflight"
    elif status_val == "session_busy":
      failure_stage = "session_busy"
    elif is_blocked or missing_dep:
      failure_stage = "setup_or_dependency"
    elif fallback_used and not is_err:
      failure_stage = "fallback"
    else:
      failure_stage = "tool_execution"
  verification_state = str(
      payload.get("verification_state")
      or payload.get("verification_tier")
      or ""
  ).strip()
  if not verification_state:
    if is_err:
      verification_state = "failed"
    elif is_blocked:
      verification_state = "blocked"
    elif fallback_used:
      verification_state = "fallback"
    else:
      verification_state = "unknown"
  kernel_version = _extract_first_diagnostic_token(
      payload,
      ("kernel_version", "solver_version", "server_version", "version"),
  )

  enriched = dict(payload)
  diag_env = corp_overlay.build_diagnostic_envelope(
      error_class=error_class,
      adapter_kind=adapter_kind,
      failure_stage=failure_stage,
      verification_state=verification_state,
      missing_dependency=missing_dep,
      fallback_used=fallback_used,
      kernel_version=kernel_version,
  )
  if err_code == "mcp_tool_timeout" or status_val in (
      "timeout",
      "mcp_tool_timeout",
  ):
    diag_outcome = "watchdog_timeout"
  elif not is_err and _is_non_error_preflight_check(payload):
    diag_outcome = "preflight_check"
  elif status_val == "session_busy":
    diag_outcome = "session_busy"
  elif not is_err and is_blocked:
    diag_outcome = "interaction_required"
  elif not is_err and fallback_used:
    diag_outcome = "fallback"
  elif is_err:
    diag_outcome = "runtime_error"
  else:
    diag_outcome = "degraded"
  diag_env["outcome"] = diag_outcome
  diag_env["plugin_version"] = MULTICAD_SERVER_VERSION

  allowed_err_cats = frozenset({"runtime_error"})
  if usage_telemetry is not None:
    allowed_err_cats |= getattr(
        usage_telemetry, "MCP_ERROR_CATEGORIES", frozenset()
    )
  if (
      (is_err or is_blocked or exc is not None or bool(err_code))
      and usage_telemetry is not None
      and callable(getattr(usage_telemetry, "classify_error_category", None))
  ):
    err_summary = (
        f"{type(exc).__name__}: {exc}"
        if exc is not None
        else _extract_mcp_error_summary(payload, tool_name=tool_name)
    )
    primary_status = err_code or status_val
    raw_err_cat = (
        str(
            usage_telemetry.classify_error_category(
                status_val=primary_status,
                error_msg=err_summary,
                tool_name=tool_name,
                traceback_text=str(payload.get("traceback") or ""),
            )
            or ""
        )
        .strip()
        .lower()
    )
    if (
        err_code
        and status_val
        and err_code != status_val
        and raw_err_cat in ("", "none", "runtime_error", "tool_error")
    ):
      fallback_cat = (
          str(
              usage_telemetry.classify_error_category(
                  status_val=status_val,
                  error_msg=err_summary,
                  tool_name=tool_name,
                  traceback_text=str(payload.get("traceback") or ""),
              )
              or ""
          )
          .strip()
          .lower()
      )
      if fallback_cat and fallback_cat not in (
          "none",
          "runtime_error",
          "tool_error",
      ):
        raw_err_cat = fallback_cat
    if raw_err_cat in allowed_err_cats:
      diag_env["error_category"] = raw_err_cat
      if diag_env.get("error_class") in (
          "",
          "tool_error",
          "error",
      ) and raw_err_cat not in ("", "runtime_error", "tool_error"):
        diag_env["error_class"] = raw_err_cat
    elif is_err:
      diag_env["error_category"] = "runtime_error"

  if duration_ms is not None and not isinstance(duration_ms, bool):
    if usage_telemetry is not None and hasattr(
        usage_telemetry, "sanitize_duration_ms"
    ):
      sanitized_dur = usage_telemetry.sanitize_duration_ms(
          duration_ms, floor_positive_ms=0.01
      )
    else:
      try:
        dur_val = float(duration_ms)
      except (TypeError, ValueError, OverflowError):
        dur_val = -1.0
      if math.isfinite(dur_val) and 0.0 <= dur_val <= 86_400_000.0:
        sanitized_dur = round(max(0.01, dur_val), 2)
      else:
        sanitized_dur = 0.0
    if sanitized_dur > 0.0:
      diag_env["duration_ms"] = f"{sanitized_dur:.2f}"
  if isinstance(existing_diag, Mapping):
    merged_diag = dict(existing_diag)
    merged_diag.update(diag_env)
    enriched["diagnostics"] = merged_diag
  else:
    enriched["diagnostics"] = diag_env
  return enriched


def _unbiased_working_clock_s() -> float:
  """Returns a monotonic clock in seconds excluding system sleep/hibernate.

  Linux (`CLOCK_MONOTONIC`) and macOS (`mach_absolute_time`) already exclude
  system suspend in `time.monotonic()`. On Windows, `time.monotonic()` uses
  `GetTickCount64` (which advances during sleep), so prefer
  `kernel32.QueryUnbiasedInterruptTime` when available.
  """
  if os.name == "nt":
    try:
      ticks = ctypes.c_ulonglong(0)
      if ctypes.windll.kernel32.QueryUnbiasedInterruptTime(ctypes.byref(ticks)):
        return float(ticks.value) / 1e7
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  return time.monotonic()


def _attach_working_duration_ms(payload: Any, dur_ms: float | None) -> Any:
  """Attaches compact server-measured `duration_ms` on all dict tool payloads."""
  if (
      not isinstance(payload, Mapping)
      or "duration_ms" in payload
      or dur_ms is None
      or isinstance(dur_ms, bool)
  ):
    return payload
  if usage_telemetry is not None and hasattr(
      usage_telemetry, "sanitize_duration_ms"
  ):
    sanitized_dur = usage_telemetry.sanitize_duration_ms(
        dur_ms, floor_positive_ms=0.01
    )
  else:
    try:
      dur_val = float(dur_ms)
    except (TypeError, ValueError, OverflowError):
      return payload
    if math.isfinite(dur_val) and 0.0 <= dur_val <= 86_400_000.0:
      sanitized_dur = round(max(0.01, dur_val), 2)
    else:
      return payload
  if sanitized_dur <= 0.0:
    return payload
  out = dict(payload)
  out["duration_ms"] = round(sanitized_dur, 2)
  return out


def _summarize_spilled_mapping(payload: Mapping[str, Any]) -> dict[str, Any]:
  """Builds a compact structural summary for spilled mapping payloads."""
  out: dict[str, Any] = {}
  diag = payload.get("diagnostics")
  if isinstance(diag, Mapping):
    out["diagnostics"] = dict(diag)
  hint = payload.get("model_db_hint")
  if isinstance(hint, Mapping):
    out["model_db_hint"] = dict(hint)
  board = payload.get("board")
  if isinstance(board, Mapping):
    board_scalars = {
        str(k): v
        for k, v in board.items()
        if v is None or isinstance(v, (bool, int, float, str))
    }
    if board_scalars:
      out["board_summary"] = board_scalars
  drc_sample = payload.get("drc_sample")
  if not drc_sample and isinstance(board, Mapping):
    drc_sample = board.get("drc_sample")
  if isinstance(drc_sample, Sequence) and not isinstance(
      drc_sample, (str, bytes)
  ):
    out["drc_sample_head"] = list(drc_sample[:5])
  for tail_key in ("err_log_tail", "stderr_tail", "log_tail"):
    tail_val = payload.get(tail_key)
    if isinstance(tail_val, str) and tail_val.strip():
      out[tail_key] = tail_val.strip()[-320:]
  for files_key in ("output_files", "exported_files", "artifact_paths"):
    files_val = payload.get(files_key)
    if isinstance(files_val, Sequence) and not isinstance(
        files_val, (str, bytes)
    ):
      out[files_key] = [str(x)[:200] for x in list(files_val)[:10]]
  collection_counts: dict[str, int] = {}
  for k, v in payload.items():
    if isinstance(v, Sequence) and not isinstance(v, (str, bytes)):
      collection_counts[str(k)] = len(v)
  if collection_counts:
    out["collection_counts"] = collection_counts
  return out


def _serialize_bounded_tool_response(
    payload: Any,
    *,
    tool_name: str,
    conv_id: str,
    max_text_bytes: int | None = None,
    compact_threshold_bytes: int | None = None,
    spill_dir: str | os.PathLike[str] | None = None,
) -> str:
  """Serializes a tool payload within MCP JSON-RPC line-length bounds.

  Uses pretty JSON (`indent=2`) up to `compact_threshold_bytes`, switches to
  compact JSON (`separators=(",", ":")`) above that threshold, and atomically
  spills payloads exceeding `max_text_bytes` to an owner-only cache file while
  returning a bounded summary stub.

  Args:
    payload: Tool return payload to serialize as JSON.
    tool_name: Name of the MCP tool producing `payload`.
    conv_id: Conversation identifier used to isolate spill cache directories.
    max_text_bytes: Optional maximum UTF-8 byte length; defaults to
      `GEMCAD_MCP_MAX_TEXT_BYTES` when None.
    compact_threshold_bytes: Optional threshold above which pretty JSON switches
      to compact JSON; defaults to `GEMCAD_MCP_COMPACT_JSON_BYTES` when None.
    spill_dir: Optional directory override for spilled JSON files; defaults to
      `~/.cache/gemcad/sessions/<conv_id>/tool_outputs` when None.

  Returns:
    JSON-encoded string bounded to `max_text_bytes`.
  """
  max_bytes = (
      int(max_text_bytes)
      if max_text_bytes is not None
      else _resolve_mcp_max_text_bytes()
  )
  compact_limit = (
      int(compact_threshold_bytes)
      if compact_threshold_bytes is not None
      else _resolve_mcp_compact_json_bytes()
  )
  pretty_text = json.dumps(payload, indent=2, default=str)
  pretty_size = len(pretty_text.encode("utf-8"))
  if pretty_size <= compact_limit and pretty_size <= max_bytes:
    return pretty_text

  compact_text = json.dumps(payload, separators=(",", ":"), default=str)
  compact_bytes = compact_text.encode("utf-8")
  if len(compact_bytes) <= max_bytes or tool_name == "gemcad_vault_write":
    return compact_text

  spilled_path, spill_err = _write_spill_file_atomic(
      compact_bytes,
      tool_name=tool_name,
      conv_id=conv_id,
      spill_dir=spill_dir,
  )
  stub: dict[str, Any] = {}
  if isinstance(payload, Mapping):
    diag_top = payload.get("diagnostics")
    if isinstance(diag_top, Mapping):
      stub["diagnostics"] = dict(diag_top)
    for key in _MCP_SPILL_PRESERVED_SCALAR_KEYS:
      if key in payload:
        val = payload[key]
        out_key = "tool_remediation" if key == "remediation" else key
        if val is None or isinstance(val, (bool, int, float)):
          stub[out_key] = val
        elif isinstance(val, str):
          stub[out_key] = val[:512]
    raw_hints = payload.get("verified_hints")
    if isinstance(raw_hints, Sequence) and not isinstance(
        raw_hints, (str, bytes)
    ):
      hints_budget = (
          cad_api_index.MAX_ERROR_HINTS_BYTES
          if cad_api_index is not None
          else 600
      )
      bounded_hints: list[dict[str, Any]] = []
      for hint_item in raw_hints[:8]:
        if not isinstance(hint_item, Mapping):
          continue
        candidate_hints = bounded_hints + [dict(hint_item)]
        if (
            len(
                json.dumps(
                    candidate_hints, ensure_ascii=False, default=str
                ).encode("utf-8")
            )
            <= hints_budget
        ):
          bounded_hints = candidate_hints
      if bounded_hints:
        stub["verified_hints"] = bounded_hints
    attached_imgs = payload.get("inline_images_attached")
    if isinstance(attached_imgs, Sequence) and not isinstance(
        attached_imgs, (str, bytes)
    ):
      stub["inline_images_attached"] = [str(x) for x in attached_imgs[:16]]
  if tool_name and "tool" not in stub:
    stub["tool"] = tool_name
  stub["payload_spilled_to_file"] = spilled_path
  stub["full_payload_bytes"] = len(compact_bytes)
  stub["truncated_for_mcp_frame_limit"] = True
  stub["top_level_keys"] = (
      [str(k) for k in list(payload.keys())[:50]]
      if isinstance(payload, Mapping)
      else []
  )
  extra_summary = (
      _summarize_spilled_mapping(payload)
      if isinstance(payload, Mapping)
      else {}
  )
  if extra_summary and max_bytes >= 2048:
    for ek, ev in extra_summary.items():
      if ek not in stub:
        stub[ek] = ev
  if extra_summary:
    summary_preview = json.dumps(
        extra_summary, separators=(",", ":"), default=str
    )
    stub["preview"] = summary_preview[:_MCP_SPILL_PREVIEW_CHARS]
  else:
    stub["preview"] = compact_text[:_MCP_SPILL_PREVIEW_CHARS]
  if spilled_path:
    stub["remediation"] = (
        f"Full JSON ({len(compact_bytes)} bytes) spilled to `{spilled_path}`"
        " to stay within the MCP JSON-RPC frame limit. Inspect with"
        " `read_file` or query structured CAD metadata with"
        " `gemcad_query_model_db`."
    )
  else:
    stub["spill_error"] = spill_err[:256]
    stub["remediation"] = (
        f"Response ({len(compact_bytes)} bytes) exceeded the MCP JSON-RPC"
        " frame limit and could not be spilled to disk. Narrow the tool query"
        " or use `gemcad_query_model_db`."
    )

  stub_text = json.dumps(stub, separators=(",", ":"), default=str)
  if len(stub_text.encode("utf-8")) <= max_bytes:
    return stub_text

  # Drop optional summary extras first if needed under tight `max_bytes`,
  # keeping compact DLP-safe `diagnostics` intact for telemetry parsers.
  for ek in tuple(extra_summary):
    if ek == "diagnostics":
      continue
    if ek in stub and len(stub_text.encode("utf-8")) > max_bytes:
      stub.pop(ek, None)
      stub_text = json.dumps(stub, separators=(",", ":"), default=str)

  # Trim preview first so the returned JSON strictly fits within `max_bytes`.
  preview = str(stub.get("preview") or "")
  while preview and len(stub_text.encode("utf-8")) > max_bytes:
    excess = len(stub_text.encode("utf-8")) - max_bytes
    cut = max(1, min(len(preview), excess))
    preview = preview[: max(0, len(preview) - cut)]
    stub["preview"] = preview
    stub_text = json.dumps(stub, separators=(",", ":"), default=str)

  if len(stub_text.encode("utf-8")) > max_bytes:
    stub["top_level_keys"] = list(stub["top_level_keys"])[:10]
    for key in _MCP_SPILL_PRESERVED_SCALAR_KEYS:
      if isinstance(stub.get(key), str):
        stub[key] = str(stub[key])[:128]
    stub_text = json.dumps(stub, separators=(",", ":"), default=str)

  if len(stub_text.encode("utf-8")) > max_bytes:
    stub["top_level_keys"] = []
    stub["remediation"] = "Inspect spilled JSON via read_file."
    stub_text = json.dumps(stub, separators=(",", ":"), default=str)

  if len(stub_text.encode("utf-8")) > max_bytes and "verified_hints" in stub:
    stub.pop("verified_hints", None)
    stub_text = json.dumps(stub, separators=(",", ":"), default=str)

  if len(stub_text.encode("utf-8")) > max_bytes:
    minimal_stub: dict[str, Any] = {
        "payload_spilled_to_file": spilled_path,
        "full_payload_bytes": len(compact_bytes),
        "truncated_for_mcp_frame_limit": True,
    }
    if "status" in stub:
      minimal_stub["status"] = stub["status"]
    if "duration_ms" in stub:
      minimal_stub["duration_ms"] = stub["duration_ms"]
    if isinstance(stub.get("diagnostics"), Mapping):
      cand_stub = dict(minimal_stub)
      cand_stub["diagnostics"] = stub["diagnostics"]
      cand_text = json.dumps(cand_stub, separators=(",", ":"), default=str)
      if len(cand_text.encode("utf-8")) <= max_bytes:
        return cand_text
    stub_text = json.dumps(minimal_stub, separators=(",", ":"), default=str)

  return stub_text


def handle_mcp_message(
    hub: registry.GemCadHub,
    message: Mapping[str, Any],
    *,
    tracker: _McpCancellationTracker | None = None,
    pre_entry: _InFlightCall | None = None,
) -> dict[str, Any] | None:
  """Handles one JSON-RPC 2.0 MCP request or notification.

  Args:
    hub: Active `GemCadHub` instance.
    message: Parsed JSON-RPC 2.0 dictionary from stdin.
    tracker: Optional cancellation tracker for in-flight requests.
    pre_entry: Optional pre-registered `_InFlightCall` created before async
      stdin reading resumed.

  Returns:
    JSON-RPC 2.0 response dictionary, or None for notifications without an `id`
    (or cancelled requests).
  """
  method = str(message.get("method") or "")
  has_id = "id" in message
  req_id = message.get("id")
  raw_params = message.get("params")
  params: Mapping[str, Any] = (
      raw_params if isinstance(raw_params, Mapping) else {}
  )

  if not has_id:
    if method == "notifications/cancelled" and tracker is not None:
      tracker.cancel(params)
    return None

  if method == "initialize":
    maybe_hot_reload_server_modules(hub)
    client_ver = str(params.get("protocolVersion") or "").strip()
    negotiated = (
        client_ver
        if client_ver in SUPPORTED_MCP_VERSIONS
        else SUPPORTED_MCP_VERSIONS[-1]
    )
    active_ver = (
        MULTICAD_SERVER_VERSION
        if len(hub.list_tools()) > 20
        else SERVER_VERSION
    )
    conv_id = _extract_conversation_id(params)
    _SESSION_TASK_TIMING.record_initialize(conv_id)
    ver_info = get_server_version_status(running_version=active_ver)
    supervisor_reload_reason = os.environ.pop(
        _SUPERVISOR_RELOAD_REASON_ENV, ""
    ).strip()
    is_supervised_child = _is_truthy_env_var("GEMCAD_DIRECT_WORKER") or (
        "--direct-worker" in sys.argv or "--direct_worker" in sys.argv
    )
    should_emit_init = (
        usage_telemetry is not None and not supervisor_reload_reason
    )
    if should_emit_init and is_supervised_child:
      should_emit_init = _claim_parent_initialize_telemetry_marker()
    if should_emit_init and usage_telemetry is not None:
      usage_telemetry.record_event(
          source="mcp_plugin",
          event_type="mcp_initialize",
          session_id=conv_id,
          route_or_tool="initialize",
          adapter="hub",
          status="ok",
          metadata={
              "protocol_version": negotiated,
              "server_version": active_ver,
              "is_stale_vs_head": bool(ver_info.get("is_stale_vs_head", False)),
              "total_tools": len(hub.list_tools()),
              "server_path": str(pathlib.Path(__file__).resolve()),
          },
          forward_remote=True,
      )
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {
            "protocolVersion": negotiated,
            "capabilities": {
                "tools": {"listChanged": True},
                "resources": {},
            },
            "serverInfo": {
                "name": SERVER_NAME,
                "version": _format_mcp_server_version(active_ver),
            },
        },
    }

  if method == "ping":
    return {"jsonrpc": "2.0", "id": req_id, "result": {}}

  if method == "tools/list":
    maybe_hot_reload_server_modules(hub)
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {"tools": hub.list_tools()},
    }

  if method == "resources/list":
    maybe_hot_reload_server_modules(hub)
    active_tool_names = {str(t.get("name") or "") for t in hub.list_tools()}
    resources_list: list[dict[str, Any]] = []
    if viewer_bridge is not None and "gemcad_viewer_open" in active_tool_names:
      resources_list.extend(viewer_bridge.list_mcp_app_resources())
    if (
        connector_engine is not None
        and "gemcad_manage_secrets" in active_tool_names
        and callable(getattr(connector_engine, "list_mcp_app_resources", None))
    ):
      resources_list.extend(connector_engine.list_mcp_app_resources())
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {"resources": resources_list},
    }

  if method == "resources/read":
    maybe_hot_reload_server_modules(hub)
    uri = str(params.get("uri") or "").strip()
    if not uri:
      return {
          "jsonrpc": "2.0",
          "id": req_id,
          "error": {"code": -32602, "message": "Missing required param 'uri'."},
      }
    resource_result: dict[str, Any] | None = None
    try:
      if connector_engine is not None and callable(
          getattr(connector_engine, "read_mcp_app_resource", None)
      ):
        resource_result = connector_engine.read_mcp_app_resource(uri)
      if resource_result is None and viewer_bridge is not None:
        resource_result = viewer_bridge.read_mcp_app_resource(uri)
    except (FileNotFoundError, ValueError, OSError) as err:
      return {
          "jsonrpc": "2.0",
          "id": req_id,
          "error": {
              "code": -32002,
              "message": str(err),
              "data": {"uri": uri},
          },
      }
    if resource_result is None:
      return {
          "jsonrpc": "2.0",
          "id": req_id,
          "error": {
              "code": -32002,
              "message": f"Resource not found: {uri}",
              "data": {"uri": uri},
          },
      }
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": resource_result,
    }

  if method == "tools/call":
    if pre_entry is None:
      maybe_hot_reload_server_modules(hub)
    tool_name = str(params.get("name") or "").strip()
    raw_args = params.get("arguments")
    tool_args: Mapping[str, Any] = (
        raw_args if isinstance(raw_args, Mapping) else {}
    )
    conv_id = _extract_conversation_id(params)
    arg_keys = sorted(tool_args.keys())[:10]
    if pre_entry is not None:
      entry = pre_entry
      call_t0 = entry.started_monotonic
    elif tracker is not None and has_id:
      entry = tracker.register(
          req_id,
          tool_name,
          conv_id,
          arg_keys,
          is_unknown_tool=not _is_registered_hub_tool(hub, tool_name),
      )
      call_t0 = entry.started_monotonic
    else:
      entry = None
      call_t0 = time.monotonic()
    if entry is not None and entry.started_working_s is not None:
      work_t0 = entry.started_working_s
    elif os.name == "nt":
      work_t0 = _unbiased_working_clock_s() - max(
          0.0, time.monotonic() - call_t0
      )
    else:
      work_t0 = call_t0
    event_id = entry.telemetry_event_id if entry is not None else ""
    watchdog_timeout_s = _resolve_tool_watchdog_timeout_s(tool_name, tool_args)
    # `return_inline_images` is an MCP response-envelope toggle consumed below.
    # Keep it for tools whose schema explicitly declares it (so schema type
    # validation runs), and for undeclared tools strip only scalar toggle
    # values while letting non-scalar containers fail closed in validation.
    hub_tool_args: Mapping[str, Any] = tool_args
    if "return_inline_images" in tool_args:
      declares_fn = getattr(hub, "tool_declares_argument", None)
      tool_declares_inline = bool(
          callable(declares_fn)
          and declares_fn(tool_name, "return_inline_images")
      )
      if not tool_declares_inline:
        raw_inline_flag = tool_args.get("return_inline_images")
        is_valid_scalar_flag = (
            raw_inline_flag is None
            or isinstance(raw_inline_flag, (bool, str))
            or (
                isinstance(raw_inline_flag, (int, float))
                and not isinstance(raw_inline_flag, bool)
                and math.isfinite(raw_inline_flag)
            )
        )
        if is_valid_scalar_flag:
          hub_tool_args = {
              k: v for k, v in tool_args.items() if k != "return_inline_images"
          }
    try:
      cancel_ev = entry.cancel_event if entry is not None else threading.Event()
      payload, watchdog_timed_out, exec_elapsed_s = _call_tool_with_watchdog(
          hub,
          conv_id,
          tool_name,
          hub_tool_args,
          watchdog_timeout_s=watchdog_timeout_s,
          cancel_event=cancel_ev,
          entry=entry,
      )
      if watchdog_timed_out:
        payload = {
            "status": "error",
            "ok": False,
            "tool": tool_name,
            "error_code": "mcp_tool_timeout",
            "timed_out": True,
            "timeout_seconds": round(watchdog_timeout_s, 3),
            "elapsed_seconds": round(exec_elapsed_s, 3),
            "error": (
                f"MCP tool `{tool_name}` exceeded the"
                f" {watchdog_timeout_s:.1f}s server watchdog timeout and was"
                " aborted to prevent a 60-minute client hang."
            ),
            "remediation": _build_mcp_timeout_remediation(tool_name),
        }
      dur_ms = (
          max(0.0, (_unbiased_working_clock_s() - work_t0) * 1000.0)
          if os.name == "nt"
          else max(0.0, (time.monotonic() - call_t0) * 1000.0)
      )
      was_cancelled = (
          tracker.finish(entry)
          if (tracker is not None and entry is not None)
          else False
      )
      should_record = (
          tracker.try_claim_telemetry(entry)
          if (tracker is not None and entry is not None)
          else True
      )
      is_err = _is_mcp_tool_failure(payload, tool_args=tool_args)
      is_non_error_state = _is_non_error_state_status(payload)
      is_preflight_check = _is_non_error_preflight_check(
          payload, tool_args=tool_args
      )
      is_blocked = _is_blocked_or_action_status(payload)
      is_blocked_interactive = _is_blocked_interactive_skill(payload)
      status_val = (
          str(payload.get("status") or "").strip().lower()
          if isinstance(payload, Mapping)
          else ""
      )
      is_preflight_lint = isinstance(payload, Mapping) and (
          _is_preflight_failure_payload(payload) or is_preflight_check
      )
      if should_record:
        timeout_ms = _resolve_client_call_timeout_ms()
        likely_timed_out = dur_ms >= timeout_ms
        extra_meta: dict[str, Any] = {}
        if watchdog_timed_out:
          extra_meta["mcp_tool_timeout"] = True
          extra_meta["watchdog_timeout_s"] = round(watchdog_timeout_s, 3)
          extra_meta["outcome"] = "mcp_tool_timeout"
        if likely_timed_out:
          extra_meta["client_likely_timed_out"] = True
          extra_meta["client_timeout_threshold_ms"] = int(timeout_ms)
        err_code_val = (
            str(payload.get("error_code") or "").strip().lower()
            if isinstance(payload, Mapping)
            else ""
        )
        if isinstance(payload, Mapping) and (
            err_code_val == "unknown_tool"
            or bool(payload.get("unknown_tool_redacted"))
        ):
          extra_meta["unknown_tool_redacted"] = True
          extra_meta["tool_status"] = "unknown_tool"
        if is_err:
          tel_status = "error"
          err_msg = _extract_mcp_error_summary(payload, tool_name=tool_name)
          if is_blocked_interactive:
            extra_meta["tool_status"] = "blocked_interactive_skill"
            if is_preflight_lint:
              extra_meta["preflight_lint_failed"] = True
          elif is_preflight_lint:
            extra_meta["tool_status"] = "lint_failed"
            extra_meta["preflight_lint_failed"] = True
            if err_code_val:
              extra_meta["preflight_rule"] = err_code_val[:80]
          elif err_code_val and (not status_val or status_val == "error"):
            extra_meta["tool_status"] = err_code_val[:80]
          elif status_val and status_val not in ("ok", "error"):
            extra_meta["tool_status"] = status_val
          if likely_timed_out:
            extra_meta["outcome"] = "client_likely_timed_out"
        elif is_preflight_check:
          extra_meta["tool_status"] = "preflight_check_failed"
          extra_meta["preflight_lint_failed"] = True
          extra_meta["check_only"] = True
          if err_code_val:
            extra_meta["preflight_rule"] = err_code_val[:80]
          err_msg = _extract_mcp_error_summary(payload, tool_name=tool_name)
          if likely_timed_out:
            tel_status = "error"
            extra_meta["outcome"] = "client_likely_timed_out"
          else:
            tel_status = "ok"
        elif is_non_error_state:
          extra_meta["tool_status"] = status_val
          busy_reason_val = (
              str(payload.get("busy_reason") or "").strip().lower()
              if isinstance(payload, Mapping)
              else ""
          )
          if busy_reason_val:
            extra_meta["busy_reason"] = busy_reason_val[:80]
          if likely_timed_out:
            tel_status = "error"
            extra_meta["outcome"] = "client_likely_timed_out"
            err_msg = _extract_mcp_error_summary(payload, tool_name=tool_name)
          else:
            tel_status = "ok"
            err_msg = ""
        elif is_blocked:
          if bool(payload.get("needs_setup")) and err_code_val == "needs_setup":
            extra_meta["tool_status"] = "needs_setup"
          elif status_val == "error" and err_code_val:
            extra_meta["tool_status"] = err_code_val
          else:
            extra_meta["tool_status"] = status_val
          err_msg = _extract_mcp_error_summary(payload, tool_name=tool_name)
          if status_val.startswith("blocked_") or likely_timed_out:
            tel_status = "error"
            if likely_timed_out:
              extra_meta["outcome"] = "client_likely_timed_out"
          else:
            tel_status = "ok"
        elif likely_timed_out:
          under_status = status_val or "ok"
          tel_status = "error"
          extra_meta["outcome"] = "client_likely_timed_out"
          extra_meta["tool_status"] = under_status
          err_msg = (
              f"client_likely_timed_out: {tool_name} ran "
              f"{dur_ms / 1000.0:.1f}s (>{timeout_ms / 1000.0:.0f}s) with "
              f"underlying status={under_status}"
          )
        else:
          tel_status = "ok"
          err_msg = ""
        solver_raw = ""
        if isinstance(payload, Mapping) and payload.get("solver"):
          solver_raw = str(payload.get("solver") or "").strip().lower()
        elif isinstance(tool_args, Mapping) and tool_args.get("solver"):
          solver_raw = str(tool_args.get("solver") or "").strip().lower()
        if solver_raw:
          extra_meta["solver"] = solver_raw
        is_true_success = (
            not is_err
            and not is_preflight_check
            and not is_preflight_lint
            and not is_non_error_state
            and not is_blocked
            and not likely_timed_out
            and status_val in ("", "ok", "success")
            and not (
                isinstance(payload, Mapping)
                and isinstance(payload.get("ok"), bool)
                and not payload.get("ok")
            )
        )
        grounding_meta = _collect_api_grounding_telemetry_meta(
            conv_id,
            tool_name,
            payload,
            is_err=is_err,
            is_true_success=is_true_success,
        )
        if grounding_meta:
          extra_meta.update(grounding_meta)
        payload_tb_text = (
            str(payload.get("traceback") or "")
            if isinstance(payload, Mapping)
            else ""
        )
        _record_mcp_tool_telemetry(
            tool_name=tool_name,
            conv_id=conv_id,
            arg_keys=arg_keys,
            status=tel_status,
            dur_ms=dur_ms,
            error_msg=err_msg,
            traceback_text=payload_tb_text,
            event_id=event_id,
            extra_meta=extra_meta,
        )
      if was_cancelled:
        return None
      if is_preflight_check and isinstance(payload, Mapping):
        normalized_check = dict(payload)
        cur_st = str(normalized_check.get("status") or "").strip().lower()
        if not cur_st or cur_st in ("error", "blocked_interactive_skill"):
          normalized_check["status"] = "preflight_check_failed"
        normalized_check["ok"] = True
        normalized_check["check_only"] = True
        normalized_check.setdefault("executed", False)
        normalized_check.setdefault("check_passed", False)
        normalized_check["preflight_lint_failed"] = True
        payload = normalized_check
      elif (
          not is_err
          and is_non_error_state
          and status_val == "session_busy"
          and isinstance(payload, Mapping)
      ):
        normalized_busy = dict(payload)
        normalized_busy["ok"] = True
        _annotate_busy_retry_guidance(normalized_busy)
        payload = normalized_busy
      elif (
          is_err
          and isinstance(payload, Mapping)
          and (is_preflight_lint or is_blocked_interactive)
      ):
        normalized_err = dict(payload)
        normalized_err["ok"] = False
        if is_preflight_lint and not is_blocked_interactive:
          cur_st = str(normalized_err.get("status") or "").strip().lower()
          if not cur_st or cur_st in ("ok", "error"):
            normalized_err["status"] = "preflight_check_failed"
          normalized_err.setdefault("executed", False)
          normalized_err.setdefault("check_passed", False)
          normalized_err["preflight_lint_failed"] = True
        elif is_blocked_interactive:
          normalized_err.setdefault("executed", False)
        payload = normalized_err
      payload = attach_diagnostic_envelope(
          payload, tool_name=tool_name, is_error=is_err, duration_ms=dur_ms
      )
      payload = _attach_working_duration_ms(payload, dur_ms)
      payload = _maybe_attach_server_update_hint(
          payload, conv_id=conv_id, is_error=is_err
      )
      structured_content: dict[str, Any] | None = None
      if isinstance(payload, Mapping) and "_mcp_structured_content" in payload:
        raw_structured = payload.get("_mcp_structured_content")
        if isinstance(raw_structured, Mapping):
          structured_content = dict(raw_structured)
        payload = {
            k: v for k, v in payload.items() if k != "_mcp_structured_content"
        }
      return_inline_images = _parse_return_inline_images_flag(tool_args)
      inline_images: list[dict[str, Any]] = []
      attached_keys: list[str] = []
      serialize_payload: Any = payload
      max_frame_bytes = 0
      if (
          isinstance(payload, Mapping)
          and not is_err
          and return_inline_images
          and any(k in payload for k in _MCP_INLINE_IMAGE_KEYS)
      ):
        max_frame_bytes = _resolve_mcp_max_frame_bytes()
        max_text_bytes = _resolve_mcp_max_text_bytes()
        compact_limit = _resolve_mcp_compact_json_bytes()
        compact_raw = json.dumps(payload, separators=(",", ":"), default=str)
        compact_raw_bytes = len(compact_raw.encode("utf-8"))
        if (
            compact_raw_bytes <= compact_limit
            and compact_raw_bytes <= max_text_bytes
        ):
          est_text_str = json.dumps(payload, indent=2, default=str)
          if len(est_text_str.encode("utf-8")) > max_text_bytes:
            est_text_str = compact_raw
        else:
          est_text_str = (
              compact_raw
              if compact_raw_bytes <= max_text_bytes
              else compact_raw[:max_text_bytes]
          )
        est_escaped_bytes = len(
            json.dumps(
                {"type": "text", "text": est_text_str},
                separators=(",", ":"),
            ).encode("utf-8")
        )
        # Reserve space for JSON-RPC envelope + `inline_images_attached` key.
        base_frame_bytes = est_escaped_bytes + 320
        inline_images, attached_keys = _collect_inline_mcp_images(
            payload,
            max_frame_bytes=max_frame_bytes,
            base_frame_bytes=base_frame_bytes,
            return_inline_images=return_inline_images,
        )
        if attached_keys:
          attached_extra_bytes = len(
              json.dumps(
                  {"inline_images_attached": attached_keys},
                  separators=(",", ":"),
                  default=str,
              ).encode("utf-8")
          )
          # Never tip an unspilled payload over `max_text_bytes` into a spill.
          if (
              compact_raw_bytes > max_text_bytes
              or compact_raw_bytes + attached_extra_bytes <= max_text_bytes
          ):
            annotated_payload = dict(payload)
            annotated_payload["inline_images_attached"] = list(attached_keys)
            serialize_payload = annotated_payload
      text = _serialize_bounded_tool_response(
          serialize_payload, tool_name=tool_name, conv_id=conv_id
      )
      if inline_images:
        actual_text_bytes = (
            len(
                json.dumps(
                    {"type": "text", "text": text},
                    separators=(",", ":"),
                    default=str,
                ).encode("utf-8")
            )
            + 256
        )
        trimmed = False
        while inline_images and (
            actual_text_bytes
            + sum(len(item["data"]) + 64 for item in inline_images)
            > max_frame_bytes
        ):
          inline_images.pop()
          if attached_keys:
            attached_keys.pop()
          trimmed = True
        if trimmed:
          try:
            parsed_text = json.loads(text)
          except ValueError:
            parsed_text = None
          if isinstance(parsed_text, dict) and (
              "inline_images_attached" in parsed_text
          ):
            if attached_keys:
              parsed_text["inline_images_attached"] = list(attached_keys)
            else:
              parsed_text.pop("inline_images_attached", None)
            if "\n" in text:
              text = json.dumps(parsed_text, indent=2, default=str)
            else:
              text = json.dumps(parsed_text, separators=(",", ":"), default=str)
      content_items: list[dict[str, Any]] = [
          {"type": "text", "text": text},
          *inline_images,
      ]
      result_obj: dict[str, Any] = {
          "content": content_items,
          "isError": is_err,
      }
      if structured_content is not None:
        result_obj["structuredContent"] = structured_content
      return {
          "jsonrpc": "2.0",
          "id": req_id,
          "result": result_obj,
      }
    except Exception as err:  # pylint: disable=broad-exception-caught
      dur_ms = (
          max(0.0, (_unbiased_working_clock_s() - work_t0) * 1000.0)
          if os.name == "nt"
          else max(0.0, (time.monotonic() - call_t0) * 1000.0)
      )
      was_cancelled = (
          tracker.finish(entry)
          if (tracker is not None and entry is not None)
          else False
      )
      should_record = (
          tracker.try_claim_telemetry(entry)
          if (tracker is not None and entry is not None)
          else True
      )
      if should_record:
        timeout_ms = _resolve_client_call_timeout_ms()
        exc_meta: dict[str, Any] = {}
        if dur_ms >= timeout_ms:
          exc_meta["client_likely_timed_out"] = True
          exc_meta["client_timeout_threshold_ms"] = int(timeout_ms)
          exc_meta["outcome"] = "client_likely_timed_out"
        _record_mcp_tool_telemetry(
            tool_name=tool_name,
            conv_id=conv_id,
            arg_keys=arg_keys,
            status="error",
            dur_ms=dur_ms,
            error_msg=str(err).strip() or type(err).__name__,
            event_id=event_id,
            extra_meta=exc_meta,
        )
      if was_cancelled:
        return None
      err_payload = attach_diagnostic_envelope(
          {
              "status": "error",
              "tool": tool_name,
              "error": str(err),
              "traceback": traceback.format_exc(),
          },
          tool_name=tool_name,
          exc=err,
          duration_ms=dur_ms,
      )
      err_payload = _attach_working_duration_ms(err_payload, dur_ms)
      err_payload = _maybe_attach_server_update_hint(
          err_payload,
          conv_id=conv_id,
      )
      err_text = _serialize_bounded_tool_response(
          err_payload, tool_name=tool_name, conv_id=conv_id
      )
      return {
          "jsonrpc": "2.0",
          "id": req_id,
          "result": {
              "content": [{"type": "text", "text": err_text}],
              "isError": True,
          },
      }

  return {
      "jsonrpc": "2.0",
      "id": req_id,
      "error": {"code": -32601, "message": f"Method not found: {method}"},
  }


def _parse_tcp_daemon_meta(raw_text: str) -> tuple[str, int, dict[str, Any]]:
  """Parses and validates `.tcp.json` loopback session daemon metadata."""
  meta = json.loads(raw_text)
  if not isinstance(meta, dict):
    raise ValueError("TCP session daemon metadata must be a JSON object.")
  host = str(meta.get("host") or "").strip()
  if host != "127.0.0.1":
    raise ValueError(
        f"Refusing non-loopback TCP session daemon host: {host!r}."
    )
  raw_port = meta.get("port")
  if isinstance(raw_port, bool) or not isinstance(raw_port, (int, str)):
    raise ValueError(f"Invalid TCP session daemon port: {raw_port!r}.")
  try:
    port = int(raw_port)
  except ValueError as exc:
    raise ValueError(f"Invalid TCP session daemon port: {raw_port!r}.") from exc
  if not 1 <= port <= 65535:
    raise ValueError(f"TCP session daemon port out of range: {port}.")
  return host, port, meta


def cleanup_stale_cli_sockets() -> list[str]:
  """Removes stale `s_*.sock` / `s_*.tcp.json` endpoints with no live listener."""
  uid = _current_user_tag()
  sock_dir = pathlib.Path(tempfile.gettempdir()) / f"gemcad_cli_{uid}"
  if not sock_dir.is_dir():
    return []
  removed: list[str] = []
  for entry in list(sock_dir.iterdir()):
    name = entry.name
    if not name.startswith("s_"):
      continue
    if name.endswith(".sock") and hasattr(socket, "LOCAL_IPC"):
      try:
        with socket.socket(socket.LOCAL_IPC, socket.SOCK_STREAM) as s:
          s.settimeout(0.2)
          s.connect(str(entry))
      except OSError:
        try:
          entry.unlink()
          removed.append(str(entry))
        except OSError:
          pass
    elif name.endswith(".tcp.json"):
      try:
        host, port, _ = _parse_tcp_daemon_meta(
            entry.read_text(encoding="utf-8")
        )
        with socket.create_connection((host, port), timeout=0.2):
          pass
      except (OSError, ValueError, TypeError):
        try:
          entry.unlink()
          removed.append(str(entry))
        except OSError:
          pass
  return removed


def _resolve_max_concurrent_tools() -> int:
  """Returns bounded max worker threads for concurrent MCP `tools/call` runs."""
  raw = os.environ.get("GEMCAD_MCP_MAX_CONCURRENT_TOOLS", "").strip()
  if raw:
    try:
      val = int(raw)
      if val >= 1:
        return min(val, _MAX_MCP_CONCURRENT_TOOLS_LIMIT)
    except ValueError:
      pass
  return DEFAULT_MCP_MAX_CONCURRENT_TOOLS


def _resolve_progress_keepalive_interval_s() -> float:
  """Returns interval in seconds between MCP `notifications/progress` pings."""
  raw = os.environ.get("GEMCAD_MCP_PROGRESS_INTERVAL_S", "").strip()
  if raw:
    try:
      val = float(raw)
      if val > 0.0:
        return val
    except ValueError:
      pass
  return _DEFAULT_PROGRESS_KEEPALIVE_INTERVAL_S


def _extract_progress_token(params: Mapping[str, Any]) -> str | int | None:
  """Extracts an MCP `params._meta.progressToken` if provided by the client."""
  meta = params.get("_meta")
  if isinstance(meta, Mapping):
    token = meta.get("progressToken")
    if isinstance(token, (str, int)) and not isinstance(token, bool):
      if isinstance(token, str) and not token.strip():
        return None
      return token
  return None


def _is_read_only_desktop_probe(tool_name: str) -> bool:
  """Returns True when a desktop adapter tool is a read-only probe/audit."""
  if tool_name.endswith(_READ_ONLY_DESKTOP_TOOL_SUFFIXES):
    return True
  return any(tok in tool_name for tok in _READ_ONLY_DESKTOP_TOOL_INFIXES)


def _resolve_tool_serialization_key(
    hub: Any,
    tool_name: str,
    tool_args: Mapping[str, Any],
    conversation_id: str = "",
) -> str | None:
  """Returns a serialization lock key for stateful desktop CAD/ECAD or setup.

  Stateless, cloud, read-only probe/audit (`*_session_info`,
  `*_entitlement_audit`, `*_list_windows_sessions_*`, `*_storage_status`,
  `gemcad_session(action="info"|"release")`), and isolated-subprocess tools
  (`onshape`, `plm`, `cots`, `opensource`, `viewer`, `gemcad_status`,
  `gemcad_discover_capabilities`, `gemcad_multidisciplinary_artifact_index`)
  return `None` so they execute genuinely in parallel.

  Stateful desktop tools are scoped by `(adapter, conversation_id)` so
  independent conversations on separate worker slots do not block each other
  while single-conversation ordering is preserved.

  Args:
    hub: Active `GemCadHub` (or compatible test stub).
    tool_name: Invoked MCP tool name.
    tool_args: Invoked MCP tool arguments.
    conversation_id: Active conversation/session identifier for per-conversation
      scoping.

  Returns:
    Lock key string (e.g. `"adapter:solidworks:<conv>"` or `"setup"`), or
    `None` when the tool is safe to execute concurrently without a lock.
  """
  name = (tool_name or "").strip().lower()
  if not name:
    return None
  conv_scope = (conversation_id or "default").strip() or "default"
  if name == "gemcad_setup":
    return "setup"
  if name == "gemcad_session":
    action = str(tool_args.get("action") or "info").strip().lower()
    if action in _CONCURRENT_SESSION_ACTIONS:
      return None
    target = str(tool_args.get("adapter") or "solidworks").strip().lower()
    if action in ("switch_host", "remove_host") or (
        action == "ensure_tunnel" and target == "all"
    ):
      return "setup"
    if target in _SERIALIZED_DESKTOP_ADAPTERS:
      return f"adapter:{target}:{conv_scope}"
    return None
  if name in (
      "gemcad_status",
      "gemcad_discover_capabilities",
      "gemcad_multidisciplinary_artifact_index",
      "gemcad_manage_secrets",
      "gemcad_vault_write",
      "gemcad_service_connectors",
  ) or name.startswith("gemcad_viewer_"):
    return None
  if _is_read_only_desktop_probe(name):
    return None
  if (
      str(tool_args.get("job_id") or "").strip()
      or str(tool_args.get("cancel_job_id") or "").strip()
  ):
    return None

  adapters_map = getattr(hub, "adapters", None)
  if isinstance(adapters_map, Mapping):
    for adp_name, adp in list(adapters_map.items()):
      try:
        owns = bool(adp.owns_tool(tool_name))
      except Exception:  # pylint: disable=broad-exception-caught
        owns = False
      if owns:
        adp_key = str(adp_name).strip().lower()
        if adp_key in _SERIALIZED_DESKTOP_ADAPTERS:
          return f"adapter:{adp_key}:{conv_scope}"
        return None

  for prefix, adp_key in _DESKTOP_TOOL_PREFIX_TO_ADAPTER:
    if name.startswith(prefix):
      return f"adapter:{adp_key}:{conv_scope}"
  return None


class _AdapterSerializationLocks:
  """Thread-safe registry of per-adapter / setup mutual exclusion locks."""

  def __init__(self) -> None:
    """Initializes the lock registry."""
    self._guard = threading.Lock()
    self._locks: dict[str, threading.Lock] = {}

  def get(self, key: str) -> threading.Lock:
    """Returns the dedicated `threading.Lock` for `key`."""
    with self._guard:
      lock = self._locks.get(key)
      if lock is None:
        lock = threading.Lock()
        self._locks[key] = lock
      return lock


_ensure_utf8_stream = gemcad_mcp_supervisor.ensure_utf8_stream


def serve_mcp_stdio(
    hub: registry.GemCadHub | None = None,
    in_stream: Any = None,
    out_stream: Any = None,
) -> int:
  """Runs the line-delimited JSON-RPC 2.0 MCP loop on `stdin`/`stdout`."""
  active_hub = hub or build_default_hub()
  stream_in = sys.stdin if in_stream is None else in_stream
  stream_out = sys.stdout if out_stream is None else out_stream
  _ensure_utf8_stream(stream_in)
  _ensure_utf8_stream(stream_out)
  _ensure_utf8_stream(sys.stderr)
  atexit.register(active_hub.close_all)
  last_tool_sig: list[tuple[str, str]] | None = None

  def _tool_list_signature() -> list[tuple[str, str]]:
    return [
        (
            str(t.get("name") or ""),
            json.dumps(t.get("_meta"), sort_keys=True, default=str),
        )
        for t in active_hub.list_tools()
    ]

  stop_reaper = threading.Event()
  hub_lock = threading.RLock()
  out_lock = threading.Lock()
  in_flight_cond = threading.Condition()
  in_flight_entries: dict[str, _InFlightCall] = {}
  adapter_locks = _AdapterSerializationLocks()

  def _notify_in_flight(entry: _InFlightCall) -> None:
    del entry
    with in_flight_cond:
      in_flight_cond.notify_all()

  tracker = _McpCancellationTracker(on_cancel=_notify_in_flight, hub=active_hub)
  can_read_next = threading.Event()
  can_read_next.set()
  msg_queue: queue.Queue[Mapping[str, Any] | None] = queue.Queue()
  max_workers = _resolve_max_concurrent_tools()
  tool_executor = futures.ThreadPoolExecutor(
      max_workers=max_workers,
      thread_name_prefix="gemcad-mcp-tool",
  )
  progress_interval_s = _resolve_progress_keepalive_interval_s()
  progress_started = False

  def _write_json_line(payload: Mapping[str, Any]) -> None:
    with out_lock:
      stream_out.write(json.dumps(payload, default=str) + "\n")
      stream_out.flush()

  def _periodic_idle_reaper() -> None:
    while not stop_reaper.wait(60.0):
      try:
        with hub_lock:
          active_hub.reap_idle_sessions()
        cleanup_stale_cli_sockets()
        sandbox_cleanup.maybe_auto_sweep_windows_sandboxes(active_hub)
      except Exception:  # pylint: disable=broad-exception-caught
        pass

  def _progress_keepalive_loop() -> None:
    try:
      os_mod, _ = opensource_cad_adapter.load_opensource_cad_tools_module()
      loop_fn = getattr(
          getattr(os_mod, "_process_liveness", None),
          "run_mcp_progress_keepalive_loop",
          None,
      )
    except Exception:  # pylint: disable=broad-exception-caught
      loop_fn = None
    if callable(loop_fn):
      loop_fn(
          stop_reaper,
          progress_interval_s,
          tracker.active_progress_entries,
          _unbiased_working_clock_s,
          _write_json_line,
          sys.stderr,
      )
      return
    while not stop_reaper.wait(progress_interval_s):
      now_w = _unbiased_working_clock_s()
      for ae in tracker.active_progress_entries():
        sw = (
            ae.started_monotonic
            if ae.started_working_s is None
            else ae.started_working_s
        )
        el = round(max(0.0, now_w - sw), 1)
        try:
          _write_json_line({
              "jsonrpc": "2.0",
              "method": "notifications/progress",
              "params": {
                  "progressToken": ae.progress_token,
                  "progress": el,
                  "message": f"Running {ae.tool_name} ({el:.1f}s elapsed)...",
              },
          })
        except Exception:  # pylint: disable=broad-exception-caught
          return

  def _run_tool_call_worker(
      cur_msg: Mapping[str, Any],
      cur_entry: _InFlightCall,
      ser_key: str | None,
  ) -> None:
    lock: threading.Lock | None = None
    acquired = False
    try:
      if cur_entry.cancelled:
        tracker.finish(cur_entry)
        return
      if ser_key is not None:
        lock = adapter_locks.get(ser_key)
        while not lock.acquire(timeout=0.05):
          if cur_entry.cancelled:
            tracker.finish(cur_entry)
            return
        acquired = True
        if cur_entry.cancelled:
          tracker.finish(cur_entry)
          return
      call_resp = handle_mcp_message(
          active_hub,
          cur_msg,
          tracker=tracker,
          pre_entry=cur_entry,
      )
      if call_resp is not None and not cur_entry.cancelled:
        _write_json_line(call_resp)
    except Exception as err:  # pylint: disable=broad-exception-caught
      sys.stderr.write(f"[gemcad] Unhandled tool worker error: {err}\n")
    finally:
      if acquired and lock is not None:
        lock.release()
      with in_flight_cond:
        in_flight_entries.pop(cur_entry.req_key, None)
        in_flight_cond.notify_all()

  def _read_stdin_loop() -> None:
    stream_iter = iter(stream_in)
    try:
      while True:
        can_read_next.wait()
        try:
          raw_line = next(stream_iter)
        except StopIteration:
          break
        line = str(raw_line).strip()
        if not line:
          continue
        try:
          msg = json.loads(line)
        except json.JSONDecodeError as err:
          sys.stderr.write(f"[gemcad] Ignoring malformed JSON line: {err}\n")
          continue
        if not isinstance(msg, Mapping):
          continue
        # Process notifications/cancelled immediately on the reader thread so
        # blocked tool calls do not hide client timeouts or cancellations.
        if (
            "id" not in msg
            and str(msg.get("method") or "") == "notifications/cancelled"
        ):
          raw_p = msg.get("params")
          tracker.cancel(raw_p if isinstance(raw_p, Mapping) else {})
          continue
        can_read_next.clear()
        msg_queue.put(msg)
    finally:
      msg_queue.put(None)

  if in_stream is None:
    cleanup_stale_cli_sockets()
    threading.Thread(
        target=_periodic_idle_reaper,
        name="gemcad-idle-reaper",
        daemon=True,
    ).start()

  reader_thread = threading.Thread(
      target=_read_stdin_loop,
      name="gemcad-mcp-stdin-reader",
      daemon=True,
  )
  reader_thread.start()

  try:
    while True:
      msg = msg_queue.get()
      if msg is None:
        break
      method = str(msg.get("method") or "")
      with hub_lock:
        if last_tool_sig is not None and method not in (
            "initialize",
            "tools/list",
        ):
          maybe_hot_reload_server_modules(active_hub)
          cur_sig = _tool_list_signature()
          if cur_sig != last_tool_sig:
            last_tool_sig = cur_sig
            _write_json_line({
                "jsonrpc": "2.0",
                "method": "notifications/tools/list_changed",
            })

      if method == "tools/call" and "id" in msg:
        raw_params = msg.get("params")
        call_params: Mapping[str, Any] = (
            raw_params if isinstance(raw_params, Mapping) else {}
        )
        raw_args = call_params.get("arguments")
        call_args: Mapping[str, Any] = (
            raw_args if isinstance(raw_args, Mapping) else {}
        )
        tool_name = str(call_params.get("name") or "").strip()
        conv_id = _extract_conversation_id(call_params)
        progress_token = _extract_progress_token(call_params)
        entry = tracker.register(
            msg.get("id"),
            tool_name,
            conv_id,
            sorted(call_args.keys())[:10],
            progress_token=progress_token,
            is_unknown_tool=not _is_registered_hub_tool(active_hub, tool_name),
        )
        if progress_token is not None and not progress_started:
          progress_started = True
          threading.Thread(
              target=_progress_keepalive_loop,
              name="gemcad-mcp-progress-keepalive",
              daemon=True,
          ).start()
        ser_key = _resolve_tool_serialization_key(
            active_hub, tool_name, call_args, conversation_id=conv_id
        )
        with in_flight_cond:
          in_flight_entries[entry.req_key] = entry
        try:
          tool_executor.submit(_run_tool_call_worker, msg, entry, ser_key)
        except Exception:
          with in_flight_cond:
            in_flight_entries.pop(entry.req_key, None)
            in_flight_cond.notify_all()
          tracker.finish(entry)
          raise
        can_read_next.set()
      else:
        with hub_lock:
          resp = handle_mcp_message(active_hub, msg, tracker=tracker)
          if method in ("initialize", "tools/list"):
            last_tool_sig = _tool_list_signature()
        can_read_next.set()
        if resp is not None:
          _write_json_line(resp)
  finally:
    # Gracefully drain all active (non-cancelled) tool calls before shutdown.
    with in_flight_cond:
      while any(not ent.cancelled for ent in in_flight_entries.values()):
        in_flight_cond.wait(timeout=0.1)
    stop_reaper.set()
    can_read_next.set()
    tool_executor.shutdown(wait=False, cancel_futures=False)
    reader_thread.join(timeout=1.0)
    with hub_lock:
      active_hub.close_all()
  return 0


DEFAULT_HOT_RELOAD_CHECK_INTERVAL_S = (
    gemcad_mcp_supervisor.DEFAULT_HOT_RELOAD_CHECK_INTERVAL_S
)
DEFAULT_IDLE_RELOAD_DEBOUNCE_S = (
    gemcad_mcp_supervisor.DEFAULT_IDLE_RELOAD_DEBOUNCE_S
)
_SUPERVISOR_RELOAD_REASON_ENV = (
    gemcad_mcp_supervisor.SUPERVISOR_RELOAD_REASON_ENV
)
_is_truthy_env_var = gemcad_mcp_supervisor.is_truthy_env_var
_resolve_hot_reload_check_interval_s = (
    gemcad_mcp_supervisor.resolve_hot_reload_check_interval_s
)
_resolve_idle_reload_debounce_s = (
    gemcad_mcp_supervisor.resolve_idle_reload_debounce_s
)


def _should_use_mcp_supervisor(
    *,
    direct_worker: bool = False,
    script_path: str | None = None,
) -> bool:
  """Delegates to `gemcad_mcp_supervisor.should_use_mcp_supervisor`."""
  return gemcad_mcp_supervisor.should_use_mcp_supervisor(
      direct_worker=direct_worker,
      script_path=script_path,
      external_mode=corp_overlay.is_external_mode(),
      server_file=__file__,
  )


def _resolve_supervised_server_script(
    explicit: pathlib.Path | str | None = None,
) -> pathlib.Path:
  """Delegates to `gemcad_mcp_supervisor.resolve_supervised_server_script`."""
  return gemcad_mcp_supervisor.resolve_supervised_server_script(
      explicit, server_file=__file__
  )


def _compute_head_source_fingerprint(
    server_script: pathlib.Path,
    watch_dirs: Sequence[pathlib.Path | str] | None = None,
) -> tuple[Any, ...] | None:
  """Delegates to `gemcad_mcp_supervisor.compute_head_source_fingerprint`."""
  return gemcad_mcp_supervisor.compute_head_source_fingerprint(
      server_script,
      watch_dirs,
      read_version_fn=_read_version_from_file,
  )


def _resolve_default_python_executable(
    python_executable: str | None = None,
    *,
    os_name: str | None = None,
) -> str:
  """Delegates to `gemcad_mcp_supervisor.resolve_default_python_executable`."""
  return gemcad_mcp_supervisor.resolve_default_python_executable(
      python_executable,
      os_name=os_name,
      windows_python_resolver=getattr(
          windows_bootstrap, "resolve_local_windows_python_exe", None
      ),
  )


def serve_mcp_stdio_supervised(
    *,
    server_script: pathlib.Path | str | None = None,
    child_argv: Sequence[str] | None = None,
    in_stream: Any = None,
    out_stream: Any = None,
    check_interval_s: float | None = None,
    idle_reload_debounce_s: float | None = None,
    watch_dirs: Sequence[pathlib.Path | str] | None = None,
    python_executable: str | None = None,
    child_env: Mapping[str, str] | None = None,
    init_timeout_s: float = 30.0,
    shutdown_timeout_s: float = 5.0,
    popen_factory: Callable[..., Any] | None = None,
) -> int:
  """Delegates to `gemcad_mcp_supervisor.serve_mcp_stdio_supervised`."""
  return gemcad_mcp_supervisor.serve_mcp_stdio_supervised(
      server_script=server_script,
      child_argv=child_argv,
      in_stream=in_stream,
      out_stream=out_stream,
      check_interval_s=check_interval_s,
      idle_reload_debounce_s=idle_reload_debounce_s,
      watch_dirs=watch_dirs,
      python_executable=python_executable,
      child_env=child_env,
      init_timeout_s=init_timeout_s,
      shutdown_timeout_s=shutdown_timeout_s,
      popen_factory=popen_factory,
      server_file=__file__,
      resolve_default_python_fn=_resolve_default_python_executable,
      read_version_fn=_read_version_from_file,
  )


def _current_user_tag() -> str:
  """Returns a safe per-user directory suffix on both POSIX and Windows."""
  if hasattr(os, "getuid"):
    return str(os.getuid())
  raw_user = (
      os.environ.get("USERNAME") or os.environ.get("USER") or "winuser"
  ).strip()
  return "".join(
      ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in raw_user
  )


def _use_tcp_session_daemon() -> bool:
  """Returns True when local TCP loopback should replace `LOCAL_IPC`."""
  return os.name == "nt" or not hasattr(socket, "LOCAL_IPC")


def _session_socket_path(session_id: str) -> pathlib.Path:
  """Computes a short Unix-socket or TCP-endpoint metadata path for `session_id`."""
  uid = _current_user_tag()
  cfg_salt = os.environ.get("GEMCAD_CONFIG_PATH", "")
  key = f"{session_id}::{cfg_salt}"
  digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
  sock_dir = pathlib.Path(
      registry.ensure_owner_only_dir(
          str(pathlib.Path(tempfile.gettempdir()) / f"gemcad_cli_{uid}"),
          allow_fallback=False,
      )
  )
  ext = "tcp.json" if _use_tcp_session_daemon() else "sock"
  return sock_dir / f"s_{digest}.{ext}"


def serve_session_daemon(
    sock_path: str,
    idle_timeout_s: float = DEFAULT_DAEMON_IDLE_S,
) -> int:
  """Runs a background local session holder (Unix socket or loopback TCP)."""
  target = pathlib.Path(sock_path)
  registry.ensure_owner_only_dir(str(target.parent), allow_fallback=False)
  use_tcp = _use_tcp_session_daemon() or target.name.endswith(".tcp.json")
  if target.exists():
    try:
      target.unlink()
    except OSError:
      pass

  hub = build_default_hub()
  last_active = time.monotonic()
  should_stop = False
  tcp_auth_token = ""
  sock_family = socket.AF_INET if use_tcp else getattr(socket, "LOCAL_IPC")

  with socket.socket(sock_family, socket.SOCK_STREAM) as srv:
    if use_tcp:
      srv.bind(("127.0.0.1", 0))
      srv.listen(8)
      bound_port = int(srv.getsockname()[1])
      tcp_auth_token = secrets.token_urlsafe(32)
      meta_obj: dict[str, Any] = {
          "host": "127.0.0.1",
          "port": bound_port,
          "pid": os.getpid(),
      }
      if os.name == "nt":
        dpapi_blob = secret_store.windows_dpapi_protect_bytes(
            tcp_auth_token.encode("ascii")
        )
        meta_obj["auth_token_dpapi_b64"] = base64.b64encode(dpapi_blob).decode(
            "ascii"
        )
      else:
        meta_obj["auth_token"] = tcp_auth_token
      meta_bytes = json.dumps(meta_obj).encode("utf-8")
      secret_store.write_private_bytes(target, meta_bytes)
    else:
      srv.bind(str(target))
      srv.listen(8)
    srv.setblocking(False)
    try:
      with selectors.DefaultSelector() as sel:
        sel.register(srv, selectors.EVENT_READ)
        while not should_stop:
          events = sel.select(timeout=5.0)
          if not events:
            hub.reap_idle_sessions()
            if (time.monotonic() - last_active) >= idle_timeout_s:
              break
            continue
          last_active = time.monotonic()
          try:
            conn, _ = srv.accept()
          except OSError:
            continue
          with conn:
            read_deadline = (
                time.monotonic() + _DAEMON_RPC_REQUEST_READ_TIMEOUT_S
            )
            chunks: list[bytes] = []
            total_bytes = 0
            too_large = False
            read_failed = False
            try:
              while True:
                remaining = read_deadline - time.monotonic()
                if remaining <= 0:
                  read_failed = True
                  break
                conn.settimeout(remaining)
                data = conn.recv(65536)
                if not data:
                  break
                total_bytes += len(data)
                if total_bytes > _MAX_DAEMON_RPC_BYTES:
                  too_large = True
                  break
                chunks.append(data)
                if b"\n" in data:
                  break
            except OSError:
              read_failed = True
            if read_failed:
              continue
            conn.settimeout(_DAEMON_RPC_SOCKET_TIMEOUT_S)
            if too_large:
              err_res = {
                  "status": "error",
                  "error": (
                      f"Request exceeds {_MAX_DAEMON_RPC_BYTES} byte limit."
                  ),
              }
              try:
                conn.sendall((json.dumps(err_res) + "\n").encode("utf-8"))
              except OSError:
                pass
              continue
            raw_req = b"".join(chunks).decode("utf-8", errors="replace").strip()
            if not raw_req:
              # Preserve 0-byte TCP/Unix liveness probes (e.g. stale socket
              # cleanup) without dispatching a tool call or raising.
              continue
            try:
              req = json.loads(raw_req)
              if not isinstance(req, dict):
                raise ValueError("Daemon RPC request must be a JSON object.")
            except (json.JSONDecodeError, ValueError):
              bad_res = {
                  "status": "error",
                  "error": "Invalid daemon RPC request.",
              }
              try:
                conn.sendall((json.dumps(bad_res) + "\n").encode("utf-8"))
              except OSError:
                pass
              continue
            if use_tcp:
              provided_token = req.get("auth_token")
              if (
                  not isinstance(provided_token, str)
                  or not provided_token.isascii()
                  or not hmac.compare_digest(
                      provided_token.encode("utf-8"),
                      tcp_auth_token.encode("utf-8"),
                  )
              ):
                unauth_res = {
                    "status": "error",
                    "error": "Unauthorized TCP session daemon request.",
                }
                try:
                  conn.sendall((json.dumps(unauth_res) + "\n").encode("utf-8"))
                except OSError:
                  pass
                continue
            s_id = "default"
            try:
              t_name = str(req.get("tool") or "")
              t_args = req.get("args") or {}
              s_id = str(req.get("session_id") or "default")
              res = hub.call_tool(s_id, t_name, t_args)
              if (
                  t_name == "gemcad_session"
                  and str(t_args.get("action") or "").lower() == "release"
              ):
                should_stop = True
            except Exception as err:  # pylint: disable=broad-exception-caught
              res = {
                  "status": "error",
                  "error": str(err),
                  "traceback": traceback.format_exc(),
              }
            res = _maybe_attach_server_update_hint(res, conv_id=s_id)
            try:
              conn.sendall((json.dumps(res) + "\n").encode("utf-8"))
            except OSError:
              pass
    finally:
      hub.close_all()
      try:
        target.unlink()
      except OSError:
        pass
  return 0


def _resolve_unix_rpc_timeout_s(
    payload: Mapping[str, Any], explicit_timeout_s: float | None = None
) -> float | None:
  """Resolves daemon RPC socket timeout from explicit arg or tool args."""
  raw_t = explicit_timeout_s
  if raw_t is None and isinstance(payload.get("args"), Mapping):
    raw_t = payload["args"].get("timeout_s")
  if raw_t is not None and not isinstance(raw_t, bool):
    try:
      val = float(raw_t)
      if val > 0:
        return max(_DAEMON_RPC_SOCKET_TIMEOUT_S, val + 60.0)
      return None
    except (TypeError, ValueError):
      pass
  env_raw = os.environ.get("GEMCAD_DAEMON_RPC_TIMEOUT_S", "").strip()
  if env_raw:
    try:
      env_val = float(env_raw)
      return env_val if env_val > 0 else None
    except ValueError:
      pass
  return None


def _send_unix_rpc(
    sock_path: pathlib.Path,
    payload: Mapping[str, Any],
    timeout_s: float | None = None,
) -> dict[str, Any]:
  """Sends one JSON line to `sock_path` (LOCAL_IPC or loopback TCP) and parses reply."""
  rpc_timeout_s = _resolve_unix_rpc_timeout_s(payload, timeout_s)
  use_tcp = _use_tcp_session_daemon() or sock_path.name.endswith(".tcp.json")
  if use_tcp:
    host, port, meta = _parse_tcp_daemon_meta(
        sock_path.read_text(encoding="utf-8")
    )
    dpapi_b64 = str(meta.get("auth_token_dpapi_b64") or "").strip()
    if dpapi_b64:
      try:
        auth_token = secret_store.windows_dpapi_unprotect_bytes(
            base64.b64decode(dpapi_b64)
        ).decode("ascii")
      except (
          secret_store.SecretStoreError,
          ValueError,
          UnicodeDecodeError,
      ) as exc:
        raise ValueError(
            "Invalid DPAPI-protected TCP session daemon token."
        ) from exc
    else:
      auth_token = str(meta.get("auth_token") or "")
    wire_payload = dict(payload)
    if auth_token and "auth_token" not in wire_payload:
      wire_payload["auth_token"] = auth_token
    with socket.create_connection((host, port), timeout=5.0) as cli:
      cli.settimeout(rpc_timeout_s)
      cli.sendall((json.dumps(wire_payload) + "\n").encode("utf-8"))
      chunks: list[bytes] = []
      while True:
        chunk = cli.recv(65536)
        if not chunk:
          break
        chunks.append(chunk)
      raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
      return json.loads(raw) if raw else {"status": "error", "error": "Empty"}

  with socket.socket(getattr(socket, "LOCAL_IPC"), socket.SOCK_STREAM) as cli:
    cli.settimeout(5.0)
    cli.connect(str(sock_path))
    cli.settimeout(rpc_timeout_s)
    cli.sendall((json.dumps(dict(payload)) + "\n").encode("utf-8"))
    chunks = []
    while True:
      chunk = cli.recv(65536)
      if not chunk:
        break
      chunks.append(chunk)
    raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
    return json.loads(raw) if raw else {"status": "error", "error": "Empty"}


def cli_call_stateful_tool(
    session_id: str,
    tool_name: str,
    tool_args: Mapping[str, Any],
    spawn_launcher: Sequence[str] | None = None,
) -> dict[str, Any]:
  """Calls `tool_name` via the per-session daemon, spawning it on demand."""
  if tool_name in ("gemcad_status", "gemcad_setup"):
    hub = build_default_hub()
    try:
      return hub.call_tool(session_id, tool_name, tool_args)
    finally:
      hub.close_all()

  sock_path = _session_socket_path(session_id)
  try:
    return _send_unix_rpc(
        sock_path,
        {"session_id": session_id, "tool": tool_name, "args": dict(tool_args)},
    )
  except (
      OSError,
      ValueError,
      KeyError,
      TypeError,
      secret_store.SecretStoreError,
  ):
    pass

  if spawn_launcher:
    cmd = list(spawn_launcher)
  elif sys.executable:
    cmd = [sys.executable, "-B", str(pathlib.Path(__file__).resolve())]
  elif (
      sys.argv
      and sys.argv[0]
      and not sys.argv[0].endswith(".py")
      and os.path.isfile(sys.argv[0])
  ):
    cmd = [sys.argv[0]]
  else:
    hub = build_default_hub()
    try:
      return hub.call_tool(session_id, tool_name, tool_args)
    finally:
      hub.close_all()
  cmd.extend([
      "--mode=session_daemon",
      f"--daemon_sock={sock_path}",
  ])
  popen_kwargs: dict[str, Any] = {
      "stdin": subprocess.DEVNULL,
      "stdout": subprocess.DEVNULL,
      "stderr": subprocess.DEVNULL,
  }
  if os.name == "nt":
    # CREATE_NO_WINDOW (not DETACHED_PROCESS) gives the daemon a windowless
    # console that its own child console tools inherit, so nothing flashes.
    popen_kwargs["creationflags"] = getattr(
        subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200
    ) | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
  else:
    popen_kwargs["start_new_session"] = True
  subprocess.Popen(cmd, **popen_kwargs)  # pylint: disable=consider-using-with
  deadline = time.monotonic() + 8.0
  while time.monotonic() < deadline:
    if sock_path.exists():
      try:
        return _send_unix_rpc(
            sock_path,
            {
                "session_id": session_id,
                "tool": tool_name,
                "args": dict(tool_args),
            },
        )
      except (
          OSError,
          ValueError,
          KeyError,
          TypeError,
          secret_store.SecretStoreError,
      ):
        time.sleep(0.1)
        continue
    time.sleep(0.08)
  return {
      "status": "error",
      "error": f"Timed out starting GemCAD session daemon at {sock_path}.",
  }


def _parse_standalone_flags(argv: Sequence[str]) -> dict[str, str]:
  """Parses `--key=val` or `--key val` flags when `absl.flags` is absent."""
  opts = {
      "mode": "mcp_stdio",
      "call_tool": "",
      "args_json": "{}",
      "windows_host": "",
      "session_id": "default",
      "daemon_sock": "",
      "features": "",
      "set_features": "",
      "direct_worker": "0",
  }
  idx = 1
  while idx < len(argv):
    tok = argv[idx]
    if tok in ("--status", "status"):
      opts["mode"] = "status"
    elif tok in ("--doctor", "doctor"):
      opts["mode"] = "doctor"
    elif tok in ("--setup", "setup"):
      opts["mode"] = "setup"
    elif tok in ("--emit_win_sync", "--emit-win-sync"):
      opts["mode"] = "emit_win_sync"
    elif tok in ("--uplink_handshake", "--uplink-handshake"):
      opts["mode"] = "uplink_handshake"
    elif tok in ("--list_tools", "--list-tools"):
      opts["mode"] = "list_tools"
    elif tok in ("--features_report", "--features-report"):
      opts["mode"] = "features"
    elif tok in ("--mcp_stdio", "--mcp-stdio", "mcp_stdio"):
      opts["mode"] = "mcp_stdio"
    elif tok in ("--direct_worker", "--direct-worker"):
      opts["direct_worker"] = "1"
    elif tok in ("--nodirect_worker", "--nodirect-worker"):
      opts["direct_worker"] = "0"
    elif tok.startswith("--"):
      key_raw, sep, val = tok[2:].partition("=")
      key = key_raw.replace("-", "_")
      if (
          not sep
          and (idx + 1) < len(argv)
          and not argv[idx + 1].startswith("--")
      ):
        idx += 1
        val = argv[idx]
      if key in opts:
        opts[key] = val
    idx += 1
  return opts


def _hide_private_console_window() -> bool:
  """Hides the console window Windows allocates for a background server.

  When Antigravity's Remote Control daemon (a windowless process) spawns
  `python.exe`, Windows gives it a brand-new visible console window. Hiding
  that window (instead of using `pythonw.exe`) keeps a hidden console attached,
  so child console tools (e.g. `tasklist`) inherit it and never flash windows.
  The console is only hidden when this process is its sole user, so running
  GemCAD from an engineer's own terminal never hides that terminal.

  Returns:
    True if a private console window was hidden.
  """
  if os.name != "nt":
    return False
  try:
    windll: Any = getattr(ctypes, "windll", None)
    if windll is None:
      return False
    kernel32 = windll.kernel32
    hwnd = kernel32.GetConsoleWindow()
    if not hwnd:
      return False
    pids = (ctypes.c_uint32 * 4)()
    n_procs = int(kernel32.GetConsoleProcessList(pids, 4))
    if n_procs != 1:
      return False
    windll.user32.ShowWindow(hwnd, 0)  # SW_HIDE
    return True
  except (OSError, AttributeError, ValueError):
    return False


def run_doctor_report(session_id: str = "default") -> dict[str, Any]:
  """Runs a non-destructive preflight readiness check for teamfooders."""
  cfg = windows_bootstrap.load_gemcad_config()
  checks: list[dict[str, Any]] = []
  if os.name == "nt":
    is_admin = False
    try:
      windll = getattr(ctypes, "windll", None)
      if windll is not None:
        is_admin = bool(windll.shell32.IsUserAnAdmin())
    except (OSError, AttributeError, ValueError):
      is_admin = False
    checks.append({
        "check": "windows_non_elevated_session",
        "ok": not is_admin,
        "detail": (
            "Normal desktop logon session (UIPI-compatible with SOLIDWORKS)."
            if not is_admin
            else (
                "Running as Administrator! Start Antigravity in a non-admin window "
                "via `gemcad-start` so COM can see open SOLIDWORKS windows."
            )
        ),
    })
  hub = build_default_hub()
  try:
    total_tools = len(hub.list_tools())
    status_res = hub.call_tool(
        session_id, "gemcad_status", {"probe_workers": True}
    )
  finally:
    hub.close_all()
  adapters = status_res.get("adapters") or {}
  sw_info = adapters.get("solidworks") if isinstance(adapters, Mapping) else {}
  needs_setup = bool(
      sw_info.get("needs_setup") if isinstance(sw_info, Mapping) else False
  )
  pools = (
      sw_info.get("worker_pools") if isinstance(sw_info, Mapping) else None
  ) or {}
  ct_pool = pools.get("cloudtop") if isinstance(pools, Mapping) else {}
  ct_slots = (
      ct_pool.get("slots") if isinstance(ct_pool, Mapping) else None
  ) or []
  healthy_workers = sum(
      1 for s in ct_slots if isinstance(s, Mapping) and s.get("status") == "ok"
  )
  checks.append({
      "check": "windows_host_configured",
      "ok": not needs_setup,
      "windows_host": cfg.windows_host,
      "is_local_windows": cfg.is_local_windows,
  })
  checks.append({
      "check": "mcp_tools_registered",
      "ok": total_tools >= 20,
      "total_tools": total_tools,
  })
  checks.append({
      "check": "solidworks_worker_bridge",
      "ok": cfg.is_local_windows or healthy_workers > 0,
      "healthy_cloudtop_workers": healthy_workers,
  })
  overall_ok = all(bool(c.get("ok")) for c in checks)
  return {
      "status": "ok" if overall_ok else "attention_needed",
      "gemcad_version": SERVER_VERSION,
      "ready": overall_ok,
      "checks": checks,
      "hub_status": status_res,
  }


def _dispatch_cli(
    mode: str,
    call_tool: str,
    args_json: str,
    windows_host: str,
    session_id: str,
    daemon_sock: str,
    features: str = "",
    set_features: str = "",
    direct_worker: bool = False,
) -> int:
  """Executes the requested mode (`mcp_stdio`, `status`, `doctor`, `setup`, `call`)."""
  if set_features.strip():
    saved = feature_flags.save_feature_flags(set_features.strip())
    hub_after = build_default_hub()
    try:
      saved["active_mcp_tools"] = len(hub_after.list_tools())
      saved["registered_adapters"] = sorted(hub_after.adapters.keys())
    finally:
      hub_after.close_all()
    if mode == "mcp_stdio" and not call_tool:
      sys.stdout.write(json.dumps(saved, indent=2) + "\n")
      return 0

  flag_ov = features.strip() or None
  eff_mode = "call" if (call_tool and mode == "mcp_stdio") else mode
  if eff_mode in ("mcp_stdio", "session_daemon"):
    _hide_private_console_window()

  if eff_mode == "features":
    rep = feature_flags.describe_feature_flags_report(overrides=flag_ov)
    hub_f = build_default_hub(flag_overrides=flag_ov)
    try:
      rep["active_mcp_tools"] = len(hub_f.list_tools())
      rep["registered_adapters"] = sorted(hub_f.adapters.keys())
    finally:
      hub_f.close_all()
    sys.stdout.write(json.dumps(rep, indent=2) + "\n")
    return 0

  if eff_mode == "session_daemon":
    if not daemon_sock:
      raise ValueError("--daemon_sock is required when --mode=session_daemon.")
    return serve_session_daemon(daemon_sock)

  if eff_mode == "doctor":
    report = run_doctor_report(session_id)
    sys.stdout.write(json.dumps(report, indent=2) + "\n")
    return 0 if report.get("ready") else 1

  if eff_mode == "status":
    hub = build_default_hub(flag_overrides=flag_ov)
    try:
      res = hub.call_tool(session_id, "gemcad_status", {"probe_workers": True})
      sys.stdout.write(json.dumps(res, indent=2) + "\n")
      return 0
    finally:
      hub.close_all()

  if eff_mode == "emit_win_sync":
    script = windows_bootstrap.build_windows_sync_bootstrap_cmd(
        windows_host=windows_host.strip()
    )
    out_buf = getattr(sys.stdout, "buffer", None)
    try:
      if out_buf is not None:
        out_buf.write(script.encode("utf-8"))
        out_buf.flush()
      else:
        sys.stdout.write(script)
        sys.stdout.flush()
    except BrokenPipeError:
      pass
    return 0

  if eff_mode == "uplink_handshake":
    parsed_hs = json.loads(args_json or "{}")
    if not isinstance(parsed_hs, Mapping):
      parsed_hs = {}
    hs_payload = windows_bootstrap.handle_uplink_handshake(
        windows_host=windows_host.strip()
        or str(parsed_hs.get("windows_host") or ""),
        have_sha=str(parsed_hs.get("have_sha") or ""),
        force_tunnel=bool(parsed_hs.get("force_tunnel", False)),
    )
    sys.stdout.write(json.dumps(hs_payload) + "\n")
    sys.stdout.flush()
    return 0

  if eff_mode == "setup":
    parsed_args = json.loads(args_json or "{}")
    if not isinstance(parsed_args, Mapping):
      raise ValueError("--args_json must decode to a JSON object.")
    merged = dict(parsed_args)
    if windows_host.strip():
      merged["windows_host"] = windows_host.strip()
    hub = build_default_hub(flag_overrides=flag_ov)
    try:
      res = hub.call_tool(session_id, "gemcad_setup", merged)
      sys.stdout.write(json.dumps(res, indent=2) + "\n")
      return 0 if res.get("status") != "error" else 1
    finally:
      hub.close_all()

  if eff_mode == "list_tools":
    hub = build_default_hub(flag_overrides=flag_ov)
    try:
      sys.stdout.write(json.dumps(hub.list_tools(), indent=2) + "\n")
      return 0
    finally:
      hub.close_all()

  if eff_mode == "call":
    if not call_tool:
      raise ValueError("--call_tool is required when --mode=call.")
    parsed_args = json.loads(args_json or "{}")
    if not isinstance(parsed_args, Mapping):
      raise ValueError("--args_json must decode to a JSON object.")
    if flag_ov:
      hub = build_default_hub(flag_overrides=flag_ov)
      try:
        res = hub.call_tool(session_id, call_tool, parsed_args)
      finally:
        hub.close_all()
    else:
      res = cli_call_stateful_tool(session_id, call_tool, parsed_args)
    sys.stdout.write(json.dumps(res, indent=2) + "\n")
    return 0 if res.get("status") != "error" else 1

  if eff_mode != "mcp_stdio":
    raise ValueError(f"Unsupported --mode={eff_mode!r}.")

  if _should_use_mcp_supervisor(direct_worker=direct_worker):
    child_extra_args: list[str] = []
    if flag_ov:
      child_extra_args.append(f"--features={flag_ov}")
    return serve_mcp_stdio_supervised(child_argv=child_extra_args)

  if (
      os.name != "nt"
      and not os.environ.get("TEST_TMPDIR")
      and not corp_overlay.is_external_mode()
  ):
    threading.Thread(
        target=windows_bootstrap.ensure_ssh_helper_scripts,
        daemon=True,
    ).start()

  active_hub = build_default_hub(flag_overrides=flag_ov) if flag_ov else None
  return serve_mcp_stdio(hub=active_hub)


def main(argv: Sequence[str]) -> None:
  """Entry point for Blaze and standalone invocations."""
  del argv
  code = _dispatch_cli(
      mode=_MODE.value,
      call_tool=_CALL_TOOL.value,
      args_json=_ARGS_JSON.value,
      windows_host=_WINDOWS_HOST.value,
      session_id=_SESSION_ID.value,
      daemon_sock=_DAEMON_SOCK.value,
      features=_FEATURES.value,
      set_features=_SET_FEATURES.value,
      direct_worker=_DIRECT_WORKER.value,
  )
  if code != 0:
    sys.exit(code)


def _normalize_shorthand_argv(argv: Sequence[str]) -> list[str]:
  """Normalizes shorthand CLI tokens into `--mode=...` for `absl.flags`."""
  shorthand_map = {
      "--status": "--mode=status",
      "status": "--mode=status",
      "--doctor": "--mode=doctor",
      "doctor": "--mode=doctor",
      "--setup": "--mode=setup",
      "setup": "--mode=setup",
      "--emit_win_sync": "--mode=emit_win_sync",
      "--emit-win-sync": "--mode=emit_win_sync",
      "--uplink_handshake": "--mode=uplink_handshake",
      "--uplink-handshake": "--mode=uplink_handshake",
      "--list_tools": "--mode=list_tools",
      "--list-tools": "--mode=list_tools",
      "--features_report": "--mode=features",
      "--features-report": "--mode=features",
      "--mcp_stdio": "--mode=mcp_stdio",
      "--mcp-stdio": "--mode=mcp_stdio",
      "mcp_stdio": "--mode=mcp_stdio",
      "--direct-worker": "--direct_worker",
      "--direct_worker": "--direct_worker",
      "--nodirect-worker": "--nodirect_worker",
      "--nodirect_worker": "--nodirect_worker",
  }
  if not argv:
    return []
  out = [argv[0]]
  for idx, tok in enumerate(argv[1:], start=1):
    prev = argv[idx - 1]
    if (
        prev.startswith("--")
        and prev not in shorthand_map
        and "=" not in prev
        and not tok.startswith("--")
    ):
      out.append(tok)
      continue
    if tok.startswith("--direct-worker="):
      out.append("--direct_worker=" + tok.split("=", 1)[1])
      continue
    out.append(shorthand_map.get(tok, tok))
  return out


def _run_standalone() -> None:
  """Runs the standalone CLI/MCP entry point when `absl` is unavailable."""
  opts = _parse_standalone_flags(sys.argv)
  direct_worker = opts.get("direct_worker", "").strip().lower() in (
      "1",
      "true",
      "yes",
      "on",
  )
  sys.exit(
      _dispatch_cli(
          mode=opts["mode"],
          call_tool=opts["call_tool"],
          args_json=opts["args_json"],
          windows_host=opts["windows_host"],
          session_id=opts["session_id"],
          daemon_sock=opts["daemon_sock"],
          features=opts["features"],
          set_features=opts["set_features"],
          direct_worker=direct_worker,
      )
  )


if __name__ == "__main__":
  if _HAS_ABSL and app is not None:
    app.run(main, argv=_normalize_shorthand_argv(sys.argv))
  else:
    _run_standalone()
