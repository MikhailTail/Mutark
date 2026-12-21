"""Extensible adapter registry and schema introspector for GemCAD tools.

Provides a lightweight plugin architecture (`EngineeringAdapter` and
`GemCadHub`) so GemCAD can expose SolidWorks + COSMOSWorks today (with guided
non-SWE / Product Design engineer setup) and cleanly add other engineering tools
(e.g., FEA/CFD solvers, ECAD/KiCad, SPICE, FreeCAD, NX/Onshape) over time.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from concurrent import futures
import inspect
import json
import math
import os
import pathlib
import re
import shutil
import socket
import stat
import sys
import tempfile
import threading
import time
import types
import typing
from typing import Any, Protocol

# pylint: disable=g-import-not-at-top
try:
  import corp_overlay
except ImportError:
  corp_overlay = None  # type: ignore[assignment]

import secret_store
# pylint: enable=g-import-not-at-top

_EXTERNAL_ALLOWED_BACKENDS: frozenset[str] = frozenset({"local", "windows"})


def _is_external_mode() -> bool:
  """Returns True when running in external mode (fails closed on missing overlay)."""
  if corp_overlay is None:
    return True
  return bool(corp_overlay.is_external_mode())


def is_external_mode() -> bool:
  """Public wrapper around `_is_external_mode` for cross-module callers."""
  return _is_external_mode()


def validate_external_backend(
    raw_backend: Any,
    *,
    arg_name: str = "default_backend",
    allowed: Collection[str] = _EXTERNAL_ALLOWED_BACKENDS,
    tool: str = "",
    adapter: str = "",
    allow_empty: bool = True,
    external_mode: bool | None = None,
) -> dict[str, Any] | None:
  """Validates a backend argument against external-mode bounds.

  Args:
    raw_backend: Caller-supplied backend value to normalize and check.
    arg_name: Parameter name included in the error message.
    allowed: Permitted lowercase backend names in external mode.
    tool: Optional MCP tool name attached to the returned error payload.
    adapter: Optional adapter name attached to the returned error payload.
    allow_empty: When True, empty/None backend values pass validation.
    external_mode: Explicit override for external-mode detection; when `None`,
      falls back to `_is_external_mode()`.

  Returns:
    An `unsupported_backend` error dictionary when running in external mode and
    the normalized backend is disallowed; otherwise `None` (including whenever
    not in external mode, when `allow_empty` is True and `raw_backend` is empty,
    or when the backend is in `allowed`).
  """
  is_ext = _is_external_mode() if external_mode is None else external_mode
  val = str(raw_backend or "").strip().lower()
  if not is_ext or (allow_empty and not val) or val in allowed:
    return None
  choices = " or ".join(f"{b!r}" for b in sorted(allowed))
  err: dict[str, Any] = {
      "status": "error",
      "ok": False,
      "error_code": "unsupported_backend",
      "error": (
          f"{arg_name}={val!r} is unavailable in external mode; use {choices}."
      ),
  }
  if tool:
    err["tool"] = tool
  if adapter:
    err["adapter"] = adapter
  return err


_ARGS_SECTION_RE = re.compile(r"^\s*Args:\s*$", re.MULTILINE)
_SECTION_HEADER_RE = re.compile(
    r"^\s*(Returns|Raises|Yields|Attributes|Example|Examples|Note|Notes):\s*$",
    re.MULTILINE,
)
_ARG_ITEM_RE = re.compile(r"^(\s{2,})([a-zA-Z_][a-zA-Z0-9_]*)\s*:\s*(.*)$")

# MCP `tools/list` `_meta` key recognized by Antigravity to bind selected tools
# natively on Turn 1 without requiring lazy schema-file reads.
EAGER_TOOL_META_KEY = "antigravity/alwaysLoad"

# Universal read-only/discovery hub tools eagerly bound on Turn 1.
EAGER_HUB_TOOL_NAMES: frozenset[str] = frozenset({
    "gemcad_status",
    "gemcad_query_model_db",
    "gemcad_discover_capabilities",
    "gemcad_viewer_open",
})

# Windows-desktop suite discovery tools eagerly bound on Windows or when a
# paired Windows host is configured; demoted to lazy on unpaired Linux/macOS.
EAGER_WINDOWS_SUITE_DISCOVERY_TOOL_NAMES: frozenset[str] = frozenset({
    "sw_list_windows_sessions_and_projects",
    "nx_list_windows_sessions_and_projects",
    "creo_list_windows_sessions_and_projects",
    "allegro_list_windows_sessions_and_boards",
    "autodesk_list_windows_sessions_and_projects",
    "catia_list_windows_sessions_and_projects",
})

# Cloud Onshape discovery tool eagerly bound when credentials/OAuth exist.
EAGER_ONSHAPE_DISCOVERY_TOOL_NAME = "onshape_list_documents_and_elements"

# Symmetric 1-per-suite read-only discovery tools eagerly bound whenever that
# suite is enabled and reachable in the active environment. Keeps Turn-1
# discovery instant across multi-tool workflows with zero single-tool bias and
# zero mutating tools eagerly bound.
EAGER_SUITE_DISCOVERY_TOOL_NAMES: frozenset[str] = (
    EAGER_WINDOWS_SUITE_DISCOVERY_TOOL_NAMES
    | frozenset({
        EAGER_ONSHAPE_DISCOVERY_TOOL_NAME,
        "os_cad_capabilities_audit",
    })
)

# Non-mutating local Linux solver tools eligible for greedy budget-capped eager
# promotion on unpaired Linux/macOS when their local binaries are installed.
EAGER_LINUX_LOCAL_PROMOTION_CANDIDATES: tuple[str, ...] = (
    "ngspice_run_simulation",
    "calculix_gmsh_run_fea",
)

EAGER_TOOL_NAMES: frozenset[str] = (
    EAGER_HUB_TOOL_NAMES | EAGER_SUITE_DISCOVERY_TOOL_NAMES
)

# Hard ceiling on estimated tokens consumed by all eager GemCAD schemas
# combined (well within Antigravity's 20,000-token customization budget).
EAGER_SCHEMA_TOKEN_BUDGET = 3000

# Canonical Piper HEAD roots for Google-internal runtime resolution and
# source-drift checks. Keep all `/nonexistent/files/head/...` path constants
# centralized here so directory moves only require updating one place.
PIPER_HEAD_GOOGLE3_ROOT = pathlib.Path("/nonexistent/files/head/depot/google3")
PIPER_HEAD_PHYSICAL_ENGINEERING_ROOT = (
    PIPER_HEAD_GOOGLE3_ROOT
    / "learning"
    / "gemini"
    / "infotasks"
    / "physical_engineering"
)
PIPER_HEAD_GEMCAD_ROOT = PIPER_HEAD_PHYSICAL_ENGINEERING_ROOT / "gemcad"
PIPER_HEAD_MCP_SERVER_PATH = PIPER_HEAD_GEMCAD_ROOT / "gemcad_mcp_server.py"
PIPER_HEAD_TOOL_HARNESS_ROOT = (
    PIPER_HEAD_PHYSICAL_ENGINEERING_ROOT / "tool_harness"
)
PIPER_HEAD_HARNESS_ROOT = PIPER_HEAD_PHYSICAL_ENGINEERING_ROOT / "harness"
PIPER_HEAD_PLACE1_PLUGIN_ROOT = (
    PIPER_HEAD_PHYSICAL_ENGINEERING_ROOT / "_agents" / "plugins" / "gemcad"
)
# Website (`site/static/version_history.json`) and `autojudge_v3/` still live
# under `prototypes/projects/physical_engineering/`.
PIPER_HEAD_PROTOTYPES_PE_ROOT = (
    PIPER_HEAD_GOOGLE3_ROOT / "prototypes" / "projects" / "physical_engineering"
)
PIPER_HEAD_VERSION_HISTORY_PATH = (
    PIPER_HEAD_PROTOTYPES_PE_ROOT
    / "gemcad"
    / "site"
    / "static"
    / "version_history.json"
)

WINDOWS_RECONNECT_FALLBACK_COMMAND = (
    r"%USERPROFILE%\.local\bin\gemcad-connect.cmd"
)
_WINDOWS_RECONNECT_PATH_NOTE = (
    "If an already-open Windows Command Prompt or PowerShell window prints"
    " \"'gemcad-connect' is not recognized\", run"
    r" `%USERPROFILE%\.local\bin\gemcad-connect.cmd` directly (or open a new"
    " terminal; if first-time setup has not run yet, use"
    " `windows_first_time_powershell_command`)."
)
_REMOTE_EXPORT_PATH_KEYS: tuple[str, ...] = (
    "step_path",
    "stl_path",
    "dxf_path",
    "pdf_path",
    "gif_path",
    "mp4_path",
    "glb_path",
    "drawing_pdf_path",
    "export_path",
    "output_step",
    "output_stl",
    "output_dxf",
    "output_pdf",
    "output_gif",
    "output_mp4",
)
_REMOTE_EXPORT_LIST_KEYS: tuple[str, ...] = (
    "exported_files",
    "export_paths",
)
_REMOTE_EXPORT_EXTS: frozenset[str] = frozenset({
    ".step",
    ".stp",
    ".stl",
    ".3mf",
    ".obj",
    ".glb",
    ".gltf",
    ".dxf",
    ".dwg",
    ".pdf",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".mp4",
    ".svg",
    ".csv",
    ".xlsx",
    ".zip",
    ".igs",
    ".iges",
    ".x_t",
    ".x_b",
})


def is_remote_linux_cloudtop() -> bool:
  """Returns True when running on a remote Linux Cloudtop / gLinux workstation."""
  if not sys.platform.startswith("linux"):
    return False
  override = os.environ.get("GEMCAD_REMOTE_CLOUDTOP", "").strip().lower()
  if override in ("0", "false", "no"):
    return False
  if override in ("1", "true", "yes"):
    return True
  try:
    fqdn = socket.getfqdn().strip().lower()
  except OSError:
    fqdn = ""
  if fqdn.endswith(".example.invalid") or fqdn.endswith(".example.invalid"):
    return True
  return bool(
      os.environ.get("SSH_CONNECTION")
      or os.environ.get("SSH_CLIENT")
      or os.path.isdir("/google/src")
  )


def probe_ports_health_parallel(
    probe_fn: Callable[[int, float], dict[str, Any]],
    ports: Sequence[int],
    *,
    timeout_s: float = 1.2,
) -> list[dict[str, Any]]:
  """Queries loopback worker `/health` across all `ports` concurrently."""
  port_list = [int(p) for p in ports]
  if not port_list:
    return []
  if len(port_list) == 1:
    return [probe_fn(port_list[0], timeout_s)]
  with futures.ThreadPoolExecutor(max_workers=min(8, len(port_list))) as pool:
    return list(pool.map(lambda p: probe_fn(p, timeout_s), port_list))


def enrich_windows_reconnect_guidance(payload: Any) -> Any:
  """Adds PATH-safe fallback command guidance whenever reconnect is requested."""
  if not isinstance(payload, dict):
    return payload
  if _is_external_mode():
    return payload
  needs_reconnect = bool(payload.get("needs_ssh_reconnect")) or (
      str(payload.get("windows_reconnect_command") or "").strip()
      == "gemcad-connect"
  )
  if needs_reconnect:
    payload.setdefault(
        "windows_reconnect_fallback_command",
        WINDOWS_RECONNECT_FALLBACK_COMMAND,
    )
    payload.setdefault(
        "windows_reconnect_path_note",
        _WINDOWS_RECONNECT_PATH_NOTE,
    )
  return payload


def _collect_remote_export_paths(payload: Mapping[str, Any]) -> list[str]:
  """Extracts deduplicated local Linux export file paths from a tool payload."""
  paths: list[str] = []
  seen: set[str] = set()

  def _add_candidate(raw_val: Any, *, require_existing: bool = True) -> None:
    if not isinstance(raw_val, str):
      return
    cand = raw_val.strip()
    if not cand or not cand.startswith("/") or cand in seen:
      return
    ext = os.path.splitext(cand)[1].lower()
    if ext not in _REMOTE_EXPORT_EXTS:
      return
    if require_existing:
      try:
        if not os.path.isfile(cand):
          return
      except OSError:
        return
    seen.add(cand)
    paths.append(cand)

  def _scan_mapping(mapping: Mapping[str, Any]) -> None:
    raw_arts = mapping.get("export_artifacts")
    if isinstance(raw_arts, Sequence) and not isinstance(
        raw_arts, (str, bytes)
    ):
      for item in raw_arts:
        if isinstance(item, Mapping):
          _add_candidate(item.get("path"), require_existing=False)
    for key in _REMOTE_EXPORT_PATH_KEYS:
      _add_candidate(mapping.get(key), require_existing=True)
    for list_key in _REMOTE_EXPORT_LIST_KEYS:
      raw_list = mapping.get(list_key)
      if isinstance(raw_list, Sequence) and not isinstance(
          raw_list, (str, bytes)
      ):
        for entry in raw_list:
          _add_candidate(entry, require_existing=True)

  _scan_mapping(payload)
  nested = payload.get("result")
  if isinstance(nested, Mapping):
    _scan_mapping(nested)
  return paths[:8]


def enrich_remote_export_delivery(payload: Any) -> Any:
  """Attaches browser retrieval hints when exports land on a remote Linux host."""
  if not isinstance(payload, dict) or payload.get("export_delivery"):
    return payload
  status_low = str(payload.get("status") or "").strip().lower()
  if status_low in ("error", "timeout", "capability_unavailable"):
    return payload
  if not is_remote_linux_cloudtop():
    return payload
  artifact_paths = _collect_remote_export_paths(payload)
  if not artifact_paths:
    return payload
  try:
    remote_host = socket.getfqdn().strip() or socket.gethostname().strip()
  except OSError:
    remote_host = ""
  if _is_external_mode():
    retrieval_hint = (
        "Exported files reside on the remote Linux host rather than the"
        " engineer's local laptop Downloads folder. Preview 3D/2D files via"
        " `gemcad_viewer_open`, or use `scp` when the engineer wants to"
        " download them locally."
    )
  else:
    retrieval_hint = (
        "Exported files reside on the remote Linux Cloudtop rather than the"
        " engineer's local laptop Downloads folder. Preview 3D/2D files via"
        " `gemcad_viewer_open`, or offer a Google Drive upload link (`gdrive"
        " mutate upload`) / `scp` path when the engineer wants to download"
        " them locally."
    )
  payload["export_delivery"] = {
      "remote_host": remote_host,
      "artifact_count": len(artifact_paths),
      "artifact_paths": artifact_paths,
      "browser_retrieval_hint": retrieval_hint,
  }
  return payload


def eager_tools_enabled() -> bool:
  """Returns True unless eager MCP tool annotations are explicitly disabled."""
  return os.environ.get(
      "GEMCAD_DISABLE_EAGER_TOOLS", ""
  ).strip().lower() not in (
      "1",
      "true",
      "yes",
      "on",
  )


def _eager_tools_enabled() -> bool:
  """Backward-compatible alias for `eager_tools_enabled()`."""
  return eager_tools_enabled()


_SSH_WINDOWS_HOST_TOKEN_RE = re.compile(
    r"(?i)(?:-(?:w|win|windows|wintop)\b|gemcad-win)"
)


def _safe_expanduser(raw_path: str) -> pathlib.Path | None:
  """Expands `~` in `raw_path` safely, returning None if HOME is unset."""
  cleaned = (raw_path or "").strip()
  if not cleaned:
    return None
  try:
    return pathlib.Path(cleaned).expanduser()
  except RuntimeError:
    return None


def _resolve_base_home(
    home_dir: str | os.PathLike[str] | None,
) -> pathlib.Path | None:
  """Resolves `home_dir` or `Path.home()`, returning None if unavailable."""
  if home_dir is not None:
    return pathlib.Path(home_dir)
  try:
    return pathlib.Path.home()
  except RuntimeError:
    return None


def _is_usable_local_bin(path_obj: pathlib.Path) -> bool:
  """Returns True if `path_obj` is an existing executable file."""
  try:
    if not path_obj.is_file():
      return False
    return os.name == "nt" or os.access(path_obj, os.X_OK)
  except OSError:
    return False


def _config_file_has_windows_host(cfg_path: pathlib.Path) -> bool:
  """Returns True if `cfg_path` is a JSON dict with a paired Windows host."""
  try:
    if not cfg_path.is_file():
      return False
    loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
  except (OSError, ValueError):
    return False
  if not isinstance(loaded, Mapping):
    return False
  if str(loaded.get("windows_host") or "").strip():
    return True
  raw_hosts = loaded.get("windows_hosts")
  if isinstance(raw_hosts, Mapping):
    for entry in raw_hosts.values():
      if isinstance(entry, str) and entry.strip():
        return True
      if isinstance(entry, Mapping) and str(entry.get("host") or "").strip():
        return True
  return False


def _ssh_autodetect_has_windows_host(base_home: pathlib.Path) -> bool:
  """Zero-subprocess check of SSH sockets and `~/.ssh/config` for Windows hosts."""
  sockets_dir = base_home / ".ssh" / "sockets"
  try:
    if sockets_dir.is_dir():
      for child in sockets_dir.iterdir():
        if child.name.startswith("gemcad-"):
          return True
  except OSError:
    pass

  ssh_cfg = base_home / ".ssh" / "config"
  try:
    if ssh_cfg.is_file():
      with open(ssh_cfg, "r", encoding="utf-8", errors="ignore") as fh:
        content = fh.read(65536)
      for raw_line in content.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
          continue
        parts = line.split()
        if len(parts) < 2 or parts[0].lower() not in ("host", "hostname"):
          continue
        for token in parts[1:]:
          if "*" in token or "?" in token or token.startswith("!"):
            continue
          if _SSH_WINDOWS_HOST_TOKEN_RE.search(token):
            return True
  except OSError:
    pass
  return False


def has_windows_desktop_access(
    *,
    env: Mapping[str, str] | None = None,
    home_dir: str | os.PathLike[str] | None = None,
    is_windows: bool | None = None,
    extra_config_paths: Sequence[str | os.PathLike[str]] = (),
) -> bool:
  """Fast zero-subprocess check for native Windows or paired Windows host."""
  win = (os.name == "nt") if is_windows is None else bool(is_windows)
  if win:
    return True
  env_map = os.environ if env is None else env
  if (
      env_map.get("GEMCAD_WINDOWS_HOST", "").strip()
      or env_map.get("SW_REMOTE_HOST", "").strip()
  ):
    return True

  base_home = _resolve_base_home(home_dir)
  cfg_candidates: list[pathlib.Path] = []
  env_cfg = env_map.get("GEMCAD_CONFIG_PATH", "").strip()
  if env_cfg:
    expanded = _safe_expanduser(env_cfg)
    if expanded is not None:
      cfg_candidates.append(expanded)
  elif base_home is not None:
    cfg_candidates.append(base_home / ".gemini" / "config" / "gemcad.json")

  for data_env in (
      "GEMCAD_DATA_DIR",
      "ANTIGRAVITY_PLUGIN_DATA",
      "PLUGIN_DATA",
  ):
    raw_dir = env_map.get(data_env, "").strip()
    if raw_dir:
      expanded_dir = _safe_expanduser(raw_dir)
      if expanded_dir is not None:
        cfg_candidates.append(expanded_dir / "cad_config.json")
  if base_home is not None:
    cfg_candidates.append(
        base_home / ".config" / "antigravity_cad" / "cad_config.json"
    )

  for raw_p in extra_config_paths:
    expanded = _safe_expanduser(str(raw_p or ""))
    if expanded is not None:
      cfg_candidates.append(expanded)

  seen: set[str] = set()
  for cand in cfg_candidates:
    key = str(cand)
    if key in seen:
      continue
    seen.add(key)
    if _config_file_has_windows_host(cand):
      return True

  if (
      base_home is not None
      and not env_map.get("GEMCAD_DISABLE_AUTODETECT", "").strip()
      and _ssh_autodetect_has_windows_host(base_home)
  ):
    return True
  return False


def _secret_store_has_key_fast(
    secret_key: str,
    *,
    data_dirs: Sequence[pathlib.Path | None],
    env: Mapping[str, str] | None = None,
) -> bool:
  """Zero-subprocess check for whether `secret_key` is present in SecretStore."""
  if secret_store is None or not str(secret_key or "").strip():
    return False
  try:
    norm_key = secret_store.normalize_secret_key(secret_key)
  except ValueError:
    return False
  for data_dir in data_dirs:
    try:
      store = secret_store.SecretStore(data_dir=data_dir, env=env)
    except (OSError, ValueError, RuntimeError):
      continue
    if store.has_env_override(norm_key):
      return True
    if norm_key in store.list_stored_file_keys():
      return True
    idx_path = store.key_index_path
    if idx_path.is_file():
      try:
        idx_raw = json.loads(idx_path.read_text(encoding="utf-8"))
      except (OSError, ValueError):
        idx_raw = None
      if isinstance(idx_raw, Mapping):
        idx_keys = idx_raw.get("keys")
        if isinstance(idx_keys, Sequence) and not isinstance(
            idx_keys, (str, bytes)
        ):
          if norm_key in idx_keys:
            return True
  return False


def _default_secret_store_data_dir_for_home(
    home_dir: pathlib.Path, *, env: Mapping[str, str] | None = None
) -> pathlib.Path:
  """Resolves OS-standard GemCAD data dir relative to an explicit `home_dir`."""
  eff_env = os.environ if env is None else env
  if sys.platform.startswith("win"):
    local_app_data = str(eff_env.get("LOCALAPPDATA") or "").strip()
    base = (
        pathlib.Path(local_app_data).expanduser()
        if local_app_data
        else home_dir / "AppData" / "Local"
    )
    return base / "GemCAD"
  if sys.platform == "darwin":
    return home_dir / "Library" / "Application Support" / "GemCAD"
  xdg = str(eff_env.get("XDG_DATA_HOME") or "").strip()
  base = (
      pathlib.Path(xdg).expanduser() if xdg else home_dir / ".local" / "share"
  )
  return base / "gemcad"


def _oauth_store_has_token(
    oauth_path: pathlib.Path,
    *,
    env: Mapping[str, str] | None = None,
    is_explicit: bool = False,
    home_dir: pathlib.Path | None = None,
) -> bool:
  """Returns True if `oauth_path` has a v1 plaintext or v2 SecretStore token."""
  try:
    if not oauth_path.is_file():
      return False
    loaded = json.loads(oauth_path.read_text(encoding="utf-8"))
  except (OSError, ValueError):
    return False
  if not isinstance(loaded, Mapping):
    return False

  eff_env = os.environ if env is None else env
  effective_explicit = is_explicit or bool(
      str(eff_env.get("GEMCAD_ONSHAPE_OAUTH_PATH") or "").strip()
  )
  data_dirs: list[pathlib.Path | None] = []
  parent_dir = oauth_path.parent
  if effective_explicit:
    data_dirs.append(parent_dir)
  else:
    if (parent_dir / "secret_key_index.json").is_file() or (
        parent_dir / "secrets"
    ).is_dir():
      data_dirs.append(parent_dir)
    has_data_dir_env = any(
        str(eff_env.get(k) or "").strip()
        for k in ("GEMCAD_DATA_DIR", "ANTIGRAVITY_PLUGIN_DATA", "PLUGIN_DATA")
    )
    if has_data_dir_env:
      data_dirs.append(None)
    elif home_dir is not None:
      home_data_dir = _default_secret_store_data_dir_for_home(
          home_dir, env=eff_env
      )
      if home_data_dir not in data_dirs:
        data_dirs.append(home_data_dir)
    else:
      data_dirs.append(None)

  hosts = loaded.get("hosts")
  if isinstance(hosts, Mapping):
    for entry in hosts.values():
      if not isinstance(entry, Mapping):
        continue
      if (
          str(entry.get("access_token") or "").strip()
          or str(entry.get("refresh_token") or "").strip()
      ):
        return True
      for key_field in (
          "access_token_secret_key",
          "refresh_token_secret_key",
      ):
        secret_key = str(entry.get(key_field) or "").strip()
        if secret_key and _secret_store_has_key_fast(
            secret_key, data_dirs=data_dirs, env=env
        ):
          return True
    return False
  return bool(
      str(loaded.get("access_token") or "").strip()
      or str(loaded.get("refresh_token") or "").strip()
  )


def has_onshape_credentials(
    *,
    env: Mapping[str, str] | None = None,
    home_dir: str | os.PathLike[str] | None = None,
    extra_creds_paths: Sequence[str | os.PathLike[str]] = (),
    extra_oauth_paths: Sequence[str | os.PathLike[str]] = (),
) -> bool:
  """Fast zero-subprocess check for configured Onshape API keys or OAuth."""
  env_map = os.environ if env is None else env
  ak = (
      env_map.get("ONSHAPE_ACCESS_KEY", "").strip()
      or env_map.get("ONSHAPE_API_ACCESS_KEY", "").strip()
  )
  sk = (
      env_map.get("ONSHAPE_SECRET_KEY", "").strip()
      or env_map.get("ONSHAPE_API_SECRET_KEY", "").strip()
  )
  if ak and sk:
    return True

  base_home = _resolve_base_home(home_dir)
  cred_candidates: list[pathlib.Path] = []
  oauth_candidates: list[tuple[pathlib.Path, bool]] = []

  explicit_creds = env_map.get("ONSHAPE_CREDENTIALS_PATH", "").strip()
  if explicit_creds:
    expanded = _safe_expanduser(explicit_creds)
    if expanded is not None:
      cred_candidates.append(expanded)
  for raw_cp in extra_creds_paths:
    expanded = _safe_expanduser(str(raw_cp or ""))
    if expanded is not None:
      cred_candidates.append(expanded)

  explicit_oauth = env_map.get("GEMCAD_ONSHAPE_OAUTH_PATH", "").strip()
  if explicit_oauth:
    expanded = _safe_expanduser(explicit_oauth)
    if expanded is not None:
      oauth_candidates.append((expanded, True))
  for raw_op in extra_oauth_paths:
    expanded = _safe_expanduser(str(raw_op or ""))
    if expanded is not None:
      oauth_candidates.append((expanded, True))

  if not explicit_oauth:
    for data_env in (
        "GEMCAD_DATA_DIR",
        "ANTIGRAVITY_PLUGIN_DATA",
        "PLUGIN_DATA",
    ):
      raw_dir = env_map.get(data_env, "").strip()
      if raw_dir:
        expanded_dir = _safe_expanduser(raw_dir)
        if expanded_dir is not None:
          oauth_candidates.append((expanded_dir / "onshape_oauth.json", False))

  if base_home is not None:
    if not explicit_creds:
      cred_candidates.extend([
          base_home / ".onshape_client_config.yaml",
          base_home / ".onshape_credentials.json",
          base_home / ".onshape_env",
      ])
    if not explicit_oauth:
      oauth_candidates.append(
          (base_home / ".config" / "gemcad" / "onshape_oauth.json", False)
      )

  for path_obj in cred_candidates:
    try:
      if path_obj.is_file() and path_obj.stat().st_size > 0:
        return True
    except OSError:
      continue
  explicit_home = base_home if home_dir is not None else None
  for path_obj, is_explicit_oauth in oauth_candidates:
    if _oauth_store_has_token(
        path_obj,
        env=env_map,
        is_explicit=is_explicit_oauth,
        home_dir=explicit_home,
    ):
      return True
  return False


def _has_local_solver_binary(
    env_var: str,
    names: Sequence[str],
    *,
    env_map: Mapping[str, str],
    home_dir: str | os.PathLike[str] | None,
    which_fn: Callable[[str], str | None] | None,
) -> bool:
  """Checks env override, `$PATH`, and common local bin dirs for a solver."""
  env_bin = env_map.get(env_var, "").strip()
  if env_bin:
    expanded = _safe_expanduser(env_bin)
    if expanded is not None and _is_usable_local_bin(expanded):
      return True

  finder = shutil.which if which_fn is None else which_fn
  for bin_name in names:
    if finder(bin_name):
      return True

  if which_fn is None or home_dir is not None:
    local_dirs: list[pathlib.Path] = []
    base_home = _resolve_base_home(home_dir)
    if base_home is not None:
      local_dirs.append(base_home / ".local" / "bin")
    if which_fn is None:
      local_dirs.append(pathlib.Path("/usr/local/bin"))
    for d in local_dirs:
      for bin_name in names:
        if _is_usable_local_bin(d / bin_name):
          return True
  return False


def detect_local_linux_eager_candidates(
    *,
    env: Mapping[str, str] | None = None,
    home_dir: str | os.PathLike[str] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
) -> tuple[str, ...]:
  """Fast zero-subprocess check returning locally installed Linux solver tools."""
  env_map = os.environ if env is None else env
  available: list[str] = []
  for tool_name in EAGER_LINUX_LOCAL_PROMOTION_CANDIDATES:
    if tool_name == "ngspice_run_simulation":
      if _has_local_solver_binary(
          "GEMCAD_NGSPICE_BIN",
          ("ngspice", "ngspice_con"),
          env_map=env_map,
          home_dir=home_dir,
          which_fn=which_fn,
      ):
        available.append(tool_name)
    elif tool_name == "calculix_gmsh_run_fea":
      has_ccx = _has_local_solver_binary(
          "GEMCAD_CCX_BIN",
          ("ccx", "calculix-ccx", "ccx_MT"),
          env_map=env_map,
          home_dir=home_dir,
          which_fn=which_fn,
      )
      has_gmsh = _has_local_solver_binary(
          "GEMCAD_GMSH_BIN",
          ("gmsh",),
          env_map=env_map,
          home_dir=home_dir,
          which_fn=which_fn,
      )
      if has_ccx and has_gmsh:
        available.append(tool_name)
  return tuple(available)


def estimate_eager_tool_tokens(tools: Sequence[Mapping[str, Any]]) -> int:
  """Estimates total prompt tokens for tools marked eager in `tools/list`."""
  total_bytes = 0
  for tool in tools:
    meta = tool.get("_meta")
    if isinstance(meta, Mapping) and bool(meta.get(EAGER_TOOL_META_KEY)):
      total_bytes += len(json.dumps(tool, sort_keys=True))
  return total_bytes // 4


def _verify_owner_only_dir(path: str) -> bool:
  """Returns True when `path` is a real directory owned by us (`0700`)."""
  try:
    st = os.lstat(path)
  except OSError:
    return False
  if not stat.S_ISDIR(st.st_mode):
    return False
  if os.name != "nt":
    if hasattr(os, "getuid") and int(st.st_uid) != int(os.getuid()):
      return False
    if (stat.S_IMODE(st.st_mode) & 0o077) != 0:
      return False
  return True


def ensure_owner_only_dir(
    path: str,
    *,
    fallback_prefix: str = "gemcad_scratch_",
    allow_fallback: bool = True,
) -> str:
  """Creates and verifies an owner-only (`0700`) non-symlink directory.

  On POSIX, rejects symlinks, foreign-owned directories, or directories whose
  group/other mode bits cannot be cleared with `0o700`. When
  `allow_fallback=True`, falls back to a freshly created `tempfile.mkdtemp`
  (`0700`) instead of writing into an untrusted `/tmp` path.

  Args:
    path: Candidate directory path.
    fallback_prefix: Prefix for `tempfile.mkdtemp` if verification fails.
    allow_fallback: If False, raises `OSError` instead of returning a `mkdtemp`
      fallback.

  Returns:
    Verified owner-only directory path.
  """
  try:
    if os.path.islink(path):
      raise PermissionError(f"Refusing symlink scratch directory: {path}")
    os.makedirs(path, mode=0o700, exist_ok=True)
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode):
      raise PermissionError(f"Scratch path is not a directory: {path}")
    if os.name != "nt":
      if hasattr(os, "getuid") and int(st.st_uid) != int(os.getuid()):
        raise PermissionError(
            f"Scratch directory {path!r} is owned by uid {st.st_uid}, "
            f"expected {os.getuid()}."
        )
      os.chmod(path, 0o700)
      if not _verify_owner_only_dir(path):
        raise PermissionError(
            f"Failed to enforce 0700 owner-only permissions on {path!r}."
        )
    return path
  except OSError:
    if not allow_fallback:
      raise
    fallback = tempfile.mkdtemp(prefix=fallback_prefix)
    if os.name != "nt":
      os.chmod(fallback, 0o700)
    return fallback


def ensure_owner_only_scratch_tree(
    root: str,
    subdirs: Sequence[str] = (),
    *,
    fallback_prefix: str = "gemcad_workspaces_",
) -> str:
  """Creates and verifies `root/<subdir_1>/...` with `0700` owner checks.

  Verifies `root` and every nested segment via `lstat()` (non-symlink, owned by
  current UID, mode `0700`). If `root` or any nested segment fails verification,
  falls back to an isolated `tempfile.mkdtemp` tree so CAD files are never
  written into an untrusted `/tmp` directory.

  Args:
    root: Per-user root directory (e.g. `/tmp/gemcad_workspaces_<uid>`).
    subdirs: Nested child directory segments under `root`.
    fallback_prefix: Prefix for `tempfile.mkdtemp` fallback.

  Returns:
    Verified leaf directory path.
  """
  verified_root = ensure_owner_only_dir(
      root, fallback_prefix=fallback_prefix, allow_fallback=True
  )
  cur = verified_root
  for part in subdirs:
    clean_part = str(part or "").strip()
    if not clean_part:
      continue
    nxt = os.path.join(cur, clean_part)
    try:
      cur = ensure_owner_only_dir(nxt, allow_fallback=False)
    except OSError:
      fallback_root = tempfile.mkdtemp(prefix=fallback_prefix)
      if os.name != "nt":
        os.chmod(fallback_root, 0o700)
      cur = fallback_root
      for rem in subdirs:
        rem_clean = str(rem or "").strip()
        if not rem_clean:
          continue
        cur = ensure_owner_only_dir(
            os.path.join(cur, rem_clean), allow_fallback=False
        )
      return cur
  return cur


def parse_google_docstring(docstring: str | None) -> tuple[str, dict[str, str]]:
  """Extracts summary description and per-argument docs from a docstring.

  Args:
    docstring: Raw Python docstring in Google style, or None.

  Returns:
    Tuple of `(description_text, {arg_name: arg_description})`.
  """
  if not isinstance(docstring, str) or not docstring:
    return "", {}
  cleaned = inspect.cleandoc(docstring)
  args_match = _ARGS_SECTION_RE.search(cleaned)
  if not args_match:
    return cleaned.strip(), {}

  head_text = cleaned[: args_match.start()].strip()
  tail_text = cleaned[args_match.end() :]
  next_sec = _SECTION_HEADER_RE.search(tail_text)
  args_block = tail_text[: next_sec.start()] if next_sec else tail_text

  arg_docs: dict[str, str] = {}
  current_name = ""
  current_indent = 0
  current_parts: list[str] = []

  for raw_line in args_block.splitlines():
    if not raw_line.strip():
      continue
    item_match = _ARG_ITEM_RE.match(raw_line)
    line_indent = len(raw_line) - len(raw_line.lstrip(" "))
    if item_match and (not current_name or line_indent <= current_indent):
      if current_name:
        arg_docs[current_name] = " ".join(current_parts).strip()
      current_indent = len(item_match.group(1))
      current_name = item_match.group(2)
      current_parts = [item_match.group(3).strip()]
    elif current_name and line_indent > current_indent:
      current_parts.append(raw_line.strip())

  if current_name:
    arg_docs[current_name] = " ".join(current_parts).strip()
  return head_text, arg_docs


def _annotation_to_json_type(
    annotation: Any, default_val: Any
) -> dict[str, Any]:
  """Maps a Python type annotation or default value to JSON Schema."""
  if annotation is Any or annotation == "Any":
    return {}
  if annotation is not inspect.Parameter.empty:
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if origin in (typing.Union, types.UnionType) and args:
      non_none = [arg for arg in args if arg is not types.NoneType]
      if len(non_none) == 1:
        return _annotation_to_json_type(non_none[0], default_val)
      if len(non_none) > 1:
        if any(branch is Any for branch in non_none):
          return {}
        if set(non_none) == {int, float}:
          return {"type": "number"}
        subschemas: list[dict[str, Any]] = []
        for branch in non_none:
          branch_schema = _annotation_to_json_type(
              branch, inspect.Parameter.empty
          )
          if not branch_schema:
            return {}
          if branch_schema not in subschemas:
            subschemas.append(branch_schema)
        if {"type": "number"} in subschemas and {
            "type": "integer"
        } in subschemas:
          subschemas = [
              schema for schema in subschemas if schema != {"type": "integer"}
          ]
        if len(subschemas) == 1:
          return subschemas[0]
        return {"anyOf": subschemas}
    if annotation is bool or annotation == "bool":
      return {"type": "boolean"}
    if annotation is int or annotation == "int":
      return {"type": "integer"}
    if annotation is float or annotation == "float":
      return {"type": "number"}
    if annotation is str or annotation == "str":
      return {"type": "string"}
    if origin in (
        list,
        tuple,
        set,
        frozenset,
        Sequence,
        Collection,
        Iterable,
    ) or annotation in (
        list,
        tuple,
        set,
        frozenset,
        Sequence,
        Collection,
        Iterable,
    ):
      if len(args) == 1 or (
          origin is tuple and len(args) == 2 and args[1] is Ellipsis
      ):
        return {
            "type": "array",
            "items": _annotation_to_json_type(args[0], inspect.Parameter.empty),
        }
      return {"type": "array", "items": {}}
    if origin in (dict, Mapping) or annotation in (dict, Mapping):
      return {"type": "object"}

  if default_val is not inspect.Parameter.empty and default_val is not None:
    if isinstance(default_val, bool):
      return {"type": "boolean"}
    if isinstance(default_val, int):
      return {"type": "integer"}
    if isinstance(default_val, float):
      return {"type": "number"}
    if isinstance(default_val, str):
      return {"type": "string"}
    if isinstance(default_val, (list, tuple)):
      return {"type": "array", "items": {}}
    if isinstance(default_val, dict):
      return {"type": "object"}

  return {"type": "string"}


def function_to_mcp_schema(
    func: Callable[..., Any],
    *,
    name_override: str = "",
) -> dict[str, Any]:
  """Introspects a Python callable into an MCP `tools/list` schema dictionary.

  Args:
    func: Bound method or function to expose as an MCP tool.
    name_override: Optional explicit tool name; defaults to `func.__name__`.

  Returns:
    MCP tool schema dictionary with `name`, `description`, and `inputSchema`.
  """
  tool_name = name_override or getattr(func, "__name__", "unnamed_tool")
  desc_text, arg_docs = parse_google_docstring(inspect.getdoc(func))
  try:
    type_hints = typing.get_type_hints(func)
  except Exception:  # pylint: disable=broad-exception-caught
    type_hints = {}

  sig = inspect.signature(func)
  properties: dict[str, Any] = {}
  required: list[str] = []

  for param_name, param in sig.parameters.items():
    if param_name in ("self", "cls"):
      continue
    if param.kind in (
        inspect.Parameter.VAR_POSITIONAL,
        inspect.Parameter.VAR_KEYWORD,
    ):
      continue
    ann = type_hints.get(param_name, param.annotation)
    prop_schema = _annotation_to_json_type(ann, param.default)
    if param_name in arg_docs and arg_docs[param_name]:
      prop_schema["description"] = arg_docs[param_name]
    if (
        param.default is not inspect.Parameter.empty
        and param.default is not None
        and isinstance(param.default, (bool, int, float, str))
    ):
      prop_schema["default"] = param.default
    properties[param_name] = prop_schema
    if param.default is inspect.Parameter.empty:
      required.append(param_name)

  return {
      "name": tool_name,
      "description": desc_text or f"Executes {tool_name}.",
      "inputSchema": {
          "type": "object",
          "properties": properties,
          "required": required,
      },
  }


class EngineeringAdapter(Protocol):
  """Protocol implemented by each engineering tool backend in GemCAD."""

  @property
  def name(self) -> str:
    """Short lowercase adapter identifier (e.g. `'solidworks'`)."""
    ...

  @property
  def display_name(self) -> str:
    """Human-readable adapter title."""
    ...

  @property
  def description(self) -> str:
    """One-line summary of the engineering tool adapter."""
    ...

  def list_tools(self) -> list[dict[str, Any]]:
    """Returns MCP tool schema dicts provided by this adapter."""
    ...

  def owns_tool(self, tool_name: str) -> bool:
    """Returns True if `tool_name` belongs to this adapter."""
    ...

  def call_tool(
      self,
      conversation_id: str,
      tool_name: str,
      arguments: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Executes `tool_name` for `conversation_id` and returns a JSON dict."""
    ...

  def setup(
      self,
      conversation_id: str,
      params: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Runs guided onboarding, preflight checks, and worker provisioning."""
    ...

  def session_control(
      self,
      conversation_id: str,
      action: str,
      params: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Performs session lifecycle ops (`info`, `release`, `reload_tools`)."""
    ...

  def status(
      self,
      conversation_id: str = "default",
      probe_workers: bool = True,
  ) -> dict[str, Any]:
    """Returns live health, worker slot, and source-sync metadata."""
    ...

  def reap_idle_sessions(self) -> list[str]:
    """Releases worker leases that have exceeded their idle timeout."""
    ...

  def close_all(self) -> None:
    """Releases all active sessions held by this adapter."""
    ...


HUB_TOOL_SCHEMAS: tuple[dict[str, Any], ...] = (
    {
        "name": "gemcad_status",
        "description": (
            "Inspects GemCAD adapters (open-source Linux/Windows CAD/ECAD/FEA &"
            " commercial desktop pools: solidworks, nx, creo, allegro,"
            " autodesk, catia), worker health, locks, config, and source sync"
            " metadata."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "adapter": {
                    "type": "string",
                    "description": (
                        "Adapter ('all', 'opensource', 'solidworks', 'nx',"
                        " 'creo', 'onshape', 'allegro', 'autodesk', 'catia',"
                        " 'plm')."
                    ),
                    "default": "all",
                },
                "probe_workers": {
                    "type": "boolean",
                    "description": "Query live worker /health endpoints.",
                    "default": True,
                },
                "include_landscape": {
                    "type": "boolean",
                    "description": "Include 3-tier tool landscape.",
                    "default": False,
                },
                "workspace_dir": {
                    "type": "string",
                    "description": (
                        "Project dir for file affinity when"
                        " include_landscape=True."
                    ),
                    "default": "",
                },
                "verbose": {
                    "type": "boolean",
                    "description": (
                        "Include full per-adapter metadata, source mtimes, and"
                        " expanded flags (default False for compact output)."
                    ),
                    "default": False,
                },
            },
            "required": [],
        },
    },
    {
        "name": "gemcad_setup",
        "description": (
            "Guided setup & preflight doctor for Linux/Windows open-source CAD"
            " (`adapter='opensource'`) and paired Windows desktop CAD"
            " (`solidworks`, `nx`, `creo`, `allegro`, `autodesk`, `catia`)."
            " Pass `workstation='alex-w'` or `adapter='opensource'` with"
            " `install_missing_packages=True` (`skip_apt=True` for zero-sudo"
            " venv)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workstation": {
                    "type": "string",
                    "description": (
                        "Target Windows workstation (e.g. 'alex-w' or FQDN)."
                    ),
                    "default": "",
                },
                "windows_host": {
                    "type": "string",
                    "description": "Alias for `workstation`.",
                    "default": "",
                },
                "host_alias": {
                    "type": "string",
                    "description": (
                        "Optional alias (e.g. 'laptop', 'workstation') to"
                        " register in the multi-host registry."
                    ),
                    "default": "",
                },
                "num_workers": {
                    "type": "integer",
                    "description": (
                        "Parallel worker bridge slots (1..4; 0=keep)."
                    ),
                    "default": 0,
                },
                "default_backend": {
                    "type": "string",
                    "description": (
                        "Default execution backend (for example, 'local' or"
                        " remote workstation backend)."
                    ),
                    "default": "cloudtop",
                },
                "deploy_workers": {
                    "type": "boolean",
                    "description": (
                        "Install/start the Windows bridge in on-demand mode"
                        " (never opens CAD apps unprompted)."
                    ),
                    "default": True,
                },
                "force_deploy_pool": {
                    "type": "boolean",
                    "description": (
                        "Pre-launch warm SolidWorks instances instead of"
                        " on-demand bridge_only mode."
                    ),
                    "default": False,
                },
                "auto_install_py_deps": {
                    "type": "boolean",
                    "description": (
                        "Auto-install missing pywin32/Pillow on Windows Python"
                        " over SSH."
                    ),
                    "default": False,
                },
                "install_missing_solvers": {
                    "type": "boolean",
                    "description": (
                        "Audit and silently install missing SolidWorks"
                        " Simulation/Flow MSI solvers when admin + media exist."
                    ),
                    "default": False,
                },
                "install_missing_packages": {
                    "type": "boolean",
                    "description": (
                        "Provision missing open-source CLI packages and"
                        " ~/.gemini/gemcad_cad_venv."
                    ),
                    "default": False,
                },
                "dry_run": {
                    "type": "boolean",
                    "description": (
                        "Run open-source installer with --dry-run only."
                    ),
                    "default": False,
                },
                "skip_apt": {
                    "type": "boolean",
                    "description": (
                        "Skip sudo apt-get; provision only Python venv packages"
                        " (zero sudo)."
                    ),
                    "default": False,
                },
                "skip_pip": {
                    "type": "boolean",
                    "description": "Skip pip installs inside the CAD venv.",
                    "default": False,
                },
                "core_only": {
                    "type": "boolean",
                    "description": (
                        "Install only fast core Build123d + ezdxf + trimesh"
                        " (default True when installing; pass False for"
                        " optional extras like cadquery, pyvista, and gmsh)."
                    ),
                    "default": True,
                },
                "probe_live": {
                    "type": "boolean",
                    "description": "Probe live remote/cloud API endpoints.",
                },
                "probe_remote": {
                    "type": "boolean",
                    "description": (
                        "Probe remote Windows workstation connectivity."
                    ),
                },
                "force_refresh": {
                    "type": "boolean",
                    "description": "Bypass cached capability/status results.",
                },
                "fast_check": {
                    "type": "boolean",
                    "description": "Skip slow CLI version probes during check.",
                },
                "timeout_s": {
                    "type": "number",
                    "description": "Optional setup/installer timeout (s).",
                },
                "force": {
                    "type": "boolean",
                    "description": "Force reinstall or re-provision.",
                },
                "force_reinstall": {
                    "type": "boolean",
                    "description": "Alias for force to reinstall CAD packages.",
                },
                "base_url": {
                    "type": "string",
                    "description": "Optional HTTPS API base URL for cloud/PLM.",
                },
                "oauth_action": {
                    "type": "string",
                    "description": "Optional OAuth setup action.",
                },
                "state": {
                    "type": "string",
                    "description": (
                        "Server-generated OAuth CSRF state returned by"
                        " oauth_start (for oauth_exchange_code only)."
                    ),
                },
                "scope": {
                    "type": "string",
                    "description": "Optional OAuth scope string.",
                },
                "workspace_dir": {
                    "type": "string",
                    "description": "Optional project dir for setup discovery.",
                },
                "notes": {
                    "type": "string",
                    "description": (
                        "Optional notes for a registered Windows host."
                    ),
                },
                "current_client_host": {
                    "type": "string",
                    "description": "Optional client hostname hint for pairing.",
                },
                "adapter": {
                    "type": "string",
                    "description": (
                        "Target adapter ('auto', 'all', 'opensource',"
                        " 'solidworks', 'nx', 'creo', 'onshape', 'allegro',"
                        " 'autodesk', 'catia')."
                    ),
                    "default": "auto",
                },
            },
            "required": [],
        },
    },
    {
        "name": "gemcad_session",
        "description": (
            "Controls your active GemCAD engineering session: inspect lease "
            "info ('info'), release your worker slot so background evals or "
            "teammates can use it ('release'), switch execution backend "
            "('switch_backend'), list/switch/remove paired Windows hosts in "
            "the multi-host registry ('list_hosts', 'switch_host', "
            "'remove_host'), re-establish SSH port forwards "
            "('ensure_tunnel'), hot-reload sw_stateful_tools.py in-place "
            "after code edits ('reload_tools'), or inspect/clean stale "
            "Windows temporary sandbox directories across all adapters "
            "('cleanup_sandboxes')."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "info",
                        "release",
                        "switch_backend",
                        "ensure_tunnel",
                        "reload_tools",
                        "cleanup_sandboxes",
                        "list_hosts",
                        "switch_host",
                        "remove_host",
                    ],
                    "description": "Session lifecycle action to execute.",
                    "default": "info",
                },
                "host_alias": {
                    "type": "string",
                    "description": (
                        "Registered Windows host alias (e.g. 'laptop', "
                        "'workstation', 'desk') or hostname when action is "
                        "'switch_host' or 'remove_host'."
                    ),
                    "default": "",
                },
                "windows_host": {
                    "type": "string",
                    "description": (
                        "Windows hostname or FQDN when action is "
                        "'switch_host' or 'remove_host' (alternative to "
                        "host_alias)."
                    ),
                    "default": "",
                },
                "workstation": {
                    "type": "string",
                    "description": (
                        "Alias for windows_host when action is 'switch_host'"
                        " or 'remove_host'."
                    ),
                    "default": "",
                },
                "adapter": {
                    "type": "string",
                    "description": "Target engineering adapter name.",
                    "default": "solidworks",
                },
                "backend": {
                    "type": "string",
                    "description": (
                        "Target execution backend when action='switch_backend'."
                    ),
                    "default": "",
                },
                "preferred_slot": {
                    "type": "integer",
                    "description": (
                        "Optional 0-based worker slot preference (-1 for auto)."
                    ),
                    "default": -1,
                },
                "save_before_release": {
                    "type": "boolean",
                    "description": (
                        "When action='release', auto-save ActiveDoc so the "
                        "next call transparently re-opens it."
                    ),
                    "default": True,
                },
                "dry_run": {
                    "type": "boolean",
                    "description": (
                        "When action='cleanup_sandboxes', report disk usage "
                        "and item classifications without deleting files "
                        "(defaults to true for safety; pass false after user "
                        "confirmation to reclaim space)."
                    ),
                    "default": True,
                },
                "include_modified_sandboxes": {
                    "type": "boolean",
                    "description": (
                        "When action='cleanup_sandboxes' and dry_run=false, "
                        "also delete modified working copies or untracked "
                        "sandboxes (defaults to false so only disposable "
                        "scratch and unmodified clones are deleted)."
                    ),
                    "default": False,
                },
                "max_age_hours": {
                    "type": "number",
                    "description": (
                        "When action='cleanup_sandboxes', delete eligible "
                        "unlocked items older than this many hours "
                        "(default 48; pass 0 to sweep all eligible unlocked "
                        "inactive copies)."
                    ),
                },
                "max_total_mb": {
                    "type": "number",
                    "description": (
                        "When action='cleanup_sandboxes', LRU disk cap in MiB "
                        "across all Windows sandbox roots (default 3072)."
                    ),
                },
            },
            "required": [],
        },
    },
)

_HUB_TOOL_SCHEMAS_BY_NAME: Mapping[str, Mapping[str, Any]] = (
    types.MappingProxyType({
        str(schema["name"]): schema["inputSchema"]
        for schema in HUB_TOOL_SCHEMAS
        if isinstance(schema, Mapping)
        and isinstance(schema.get("inputSchema"), Mapping)
    })
)

_CHECK_ONLY_TOOL_NAMES: frozenset[str] = frozenset({
    "abaqus_or_floefd_run",
    "allegro_execute_skill",
    "altium_run_script_and_export",
    "ansys_mechanical_or_fluent_run",
    "autodesk_execute_autocad_script",
    "autodesk_execute_fusion_mcp",
    "autodesk_execute_inventor_com",
    "blender_studio_render",
    "cadquery_or_build123d_execute",
    "calculix_gmsh_run_fea",
    "catia_execute_automation",
    "comsol_or_matlab_batch_run",
    "creo_execute_cad_python",
    "freecad_execute_python",
    "ngspice_run_simulation",
    "nx_execute_nxopen_python",
    "openscad_build_and_render",
    "onshape_eval_or_edit_featurescript",
    "onshape_execute_api_or_drawing",
    "sw_execute_cad_python",
})
_PREFLIGHT_TOOL_NAMES: frozenset[str] = _CHECK_ONLY_TOOL_NAMES | frozenset({
    "gemcad_query_model_db",
})
_CONNECTOR_FORBIDDEN_SECRET_KEYS: frozenset[str] = frozenset({
    "secret",
    "secret_value",
    "api_key",
    "apikey",
    "token",
    "access_token",
    "password",
    "client_secret",
    "private_key",
})
_VAULT_FORBIDDEN_SECRET_KEYS: frozenset[str] = frozenset({
    "secret_value",
    "secret",
    "value",
    "values",
    "entries",
    "token",
    "api_key",
    "access_key",
    "secret_key",
    "client_secret",
    "password",
    "bearer_token",
    "authorization",
})
_ONSHAPE_FORBIDDEN_SECRET_KEYS: frozenset[str] = frozenset({
    "access_key",
    "secret_key",
    "client_secret",
    "code",
    "code_verifier",
})
_PART_PATH_TARGET_KEYS: tuple[str, ...] = (
    "windows_part_path",
    "windows_file_path",
    "linux_part_path",
    "linux_file_path",
)

_MAX_SCHEMA_VALIDATION_DEPTH = 16


def _as_non_string_sequence(value: Any) -> list[Any]:
  """Returns `list(value)` for non-text/bytes sequences, else an empty list."""
  if isinstance(value, Sequence) and not isinstance(
      value, (str, bytes, bytearray)
  ):
    return list(value)
  return []


def _json_type_label(value: Any) -> str:
  """Returns a JSON-style type name for error diagnostics."""
  if value is None:
    return "null"
  if isinstance(value, bool):
    return "boolean"
  if isinstance(value, int):
    return "integer"
  if isinstance(value, float):
    return "number" if math.isfinite(value) else "non-finite number"
  if isinstance(value, str):
    return "string"
  if isinstance(value, (list, tuple)):
    return "array"
  if isinstance(value, Mapping):
    return "object"
  return type(value).__name__


def _matches_json_primitive_type(value: Any, json_type: str) -> bool:
  """Returns True when `value` satisfies JSON Schema primitive `json_type`."""
  if json_type == "null":
    return value is None
  if json_type == "boolean":
    return isinstance(value, bool)
  if json_type == "integer":
    return isinstance(value, int) and not isinstance(value, bool)
  if json_type == "number":
    if isinstance(value, bool):
      return False
    if isinstance(value, int):
      return True
    return isinstance(value, float) and math.isfinite(value)
  if json_type == "string":
    return isinstance(value, str)
  if json_type == "array":
    return isinstance(value, (list, tuple))
  if json_type == "object":
    return isinstance(value, Mapping)
  return True


def _extract_schema_types(schema: Mapping[str, Any]) -> tuple[str, ...]:
  """Extracts declared JSON Schema `"type"` names from `schema`."""
  raw_type = schema.get("type")
  if isinstance(raw_type, str):
    return (raw_type,)
  return tuple(
      type_name
      for type_name in _as_non_string_sequence(raw_type)
      if isinstance(type_name, str)
  )


def _invalid_tool_arguments_error(
    tool_name: str,
    errors: Sequence[str],
    *,
    input_schema: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Builds a structured `invalid_tool_arguments` error payload."""
  error_list = list(errors)
  details = "; ".join(error_list)
  payload: dict[str, Any] = {
      "status": "error",
      "ok": False,
      "tool": tool_name,
      "error_code": "invalid_tool_arguments",
      "error": f"Invalid arguments for `{tool_name}`: {details}",
      "invalid_arguments": error_list,
  }
  if isinstance(input_schema, Mapping):
    props = input_schema.get("properties")
    if isinstance(props, Mapping):
      payload["required_arguments"] = [
          str(key)
          for key in _as_non_string_sequence(input_schema.get("required"))
      ]
      payload["accepted_arguments"] = sorted(str(key) for key in props.keys())
  return payload


def _validate_combinators(
    value: Any,
    schema: Mapping[str, Any],
    *,
    path: str,
    prop_name: str,
    depth: int,
    active_containers: set[int],
    active_pairs: set[tuple[int, int]],
) -> str | None:
  """Validates `anyOf` and `oneOf` type combinators on `schema`.

  Because this validator only checks JSON types (not full keyword constraints),
  both `anyOf` and `oneOf` succeed when `value` matches at least one branch.

  Args:
    value: Candidate argument value to check against combinator branches.
    schema: JSON Schema mapping potentially defining `anyOf` or `oneOf`.
    path: Human-readable dotted argument path for error diagnostics.
    prop_name: Property name passed through for `*_json` coercion rules.
    depth: Current schema recursion depth.
    active_containers: Object IDs of containers currently on the recursion
      stack, used to reject cyclic containers.
    active_pairs: `(id(value), id(schema))` pairs currently on the recursion
      stack, used to reject cyclic schemas.

  Returns:
    A human-readable validation error string, or `None` if valid.
  """
  for combinator in ("anyOf", "oneOf"):
    subschemas = [
        subschema
        for subschema in _as_non_string_sequence(schema.get(combinator))
        if isinstance(subschema, Mapping)
    ]
    if not subschemas:
      continue
    if not any(
        _validate_value_against_schema(
            value,
            subschema,
            path=path,
            prop_name=prop_name,
            allow_none=False,
            depth=depth + 1,
            active_containers=active_containers,
            active_pairs=active_pairs,
        )
        is None
        for subschema in subschemas
    ):
      return (
          f"{path}: value of type {_json_type_label(value)} does not match"
          " any allowed schema"
      )
  return None


def _validate_array_items(
    value: list[Any] | tuple[Any, ...],
    schema: Mapping[str, Any],
    *,
    path: str,
    depth: int,
    active_containers: set[int],
    active_pairs: set[tuple[int, int]],
) -> str | None:
  """Validates `value` elements, returning an error string or `None`."""
  items_schema = schema.get("items")
  if not isinstance(items_schema, Mapping) or not items_schema:
    return None
  container_id = id(value)
  active_containers.add(container_id)
  try:
    for idx, item in enumerate(value):
      item_err = _validate_value_against_schema(
          item,
          items_schema,
          path=f"{path}[{idx}]",
          allow_none=False,
          depth=depth + 1,
          active_containers=active_containers,
          active_pairs=active_pairs,
      )
      if item_err is not None:
        return item_err
  finally:
    active_containers.discard(container_id)
  return None


def _validate_object_mapping(
    value: Mapping[Any, Any],
    schema: Mapping[str, Any],
    *,
    path: str,
    depth: int,
    active_containers: set[int],
    active_pairs: set[tuple[int, int]],
) -> str | None:
  """Validates object keys/values, returning an error string or `None`."""
  nested_props = schema.get("properties")
  nested_req = {
      str(key) for key in _as_non_string_sequence(schema.get("required"))
  }
  addl_props = schema.get("additionalProperties")
  container_id = id(value)
  active_containers.add(container_id)
  try:
    for key, prop_val in value.items():
      if not isinstance(key, str):
        return (
            f"{path}: expected string object keys, got {_json_type_label(key)}"
        )
      if isinstance(nested_props, Mapping) and key in nested_props:
        sub_schema = nested_props[key]
        if isinstance(sub_schema, Mapping):
          sub_err = _validate_value_against_schema(
              prop_val,
              sub_schema,
              path=f"{path}.{key}",
              prop_name=key,
              allow_none=(key not in nested_req),
              depth=depth + 1,
              active_containers=active_containers,
              active_pairs=active_pairs,
          )
          if sub_err is not None:
            return sub_err
      elif isinstance(addl_props, bool) and not addl_props:
        return f"{path}.{key}: unexpected property"
      elif isinstance(addl_props, Mapping) and addl_props:
        sub_err = _validate_value_against_schema(
            prop_val,
            addl_props,
            path=f"{path}.{key}",
            allow_none=False,
            depth=depth + 1,
            active_containers=active_containers,
            active_pairs=active_pairs,
        )
        if sub_err is not None:
          return sub_err
  finally:
    active_containers.discard(container_id)
  return None


def _validate_value_against_schema(
    value: Any,
    schema: Mapping[str, Any],
    *,
    path: str,
    prop_name: str = "",
    allow_none: bool = False,
    depth: int = 0,
    active_containers: set[int] | None = None,
    active_pairs: set[tuple[int, int]] | None = None,
) -> str | None:
  """Validates `value` against `schema`, returning a diagnostic or `None`.

  Args:
    value: Runtime argument value to inspect.
    schema: JSON Schema mapping for `value`.
    path: Dotted/indexed path used in error diagnostics.
    prop_name: Property name, used to allow JSON-serializable `dict`/`list`
      values for `*_json` string parameters (encoded by
      `coerce_tool_arguments`).
    allow_none: When True, permits `None` for optional parameters whose Python
      annotation was unwrapped from `T | None`.
    depth: Current nesting depth; non-cyclic values deeper than
      `_MAX_SCHEMA_VALIDATION_DEPTH` stop recursing and return `None`.
    active_containers: Ancestor container `id(value)` set for O(1) cycle
      detection when descending into array items or object values.
    active_pairs: Active `(id(value), id(schema))` set to catch cyclic schemas.

  Returns:
    Diagnostic error string when `value` violates `schema`, or `None` when
    valid.
  """
  if value is None and allow_none:
    return None

  containers = set() if active_containers is None else active_containers
  pairs = set() if active_pairs is None else active_pairs
  if isinstance(value, (list, tuple, Mapping)) and id(value) in containers:
    return f"{path}: circular reference is not valid JSON"
  pair_key = (id(value), id(schema))
  if pair_key in pairs:
    return f"{path}: cyclic schema reference"
  if depth > _MAX_SCHEMA_VALIDATION_DEPTH:
    return None

  pairs.add(pair_key)
  try:
    allowed_types = _extract_schema_types(schema)
    if allowed_types:
      # `coerce_tool_arguments` JSON-encodes dict/list values for `*_json` keys.
      if (
          prop_name.endswith("_json")
          and "string" in allowed_types
          and isinstance(value, (dict, list))
      ):
        try:
          json.dumps(value, allow_nan=False)
        except (TypeError, ValueError, OverflowError):
          return f"{path}: expected JSON-serializable object/array or string"
        return _validate_combinators(
            value,
            schema,
            path=path,
            prop_name=prop_name,
            depth=depth,
            active_containers=containers,
            active_pairs=pairs,
        )

      if not any(
          _matches_json_primitive_type(value, allowed_type)
          for allowed_type in allowed_types
      ):
        expected = " or ".join(allowed_types)
        return f"{path}: expected {expected}, got {_json_type_label(value)}"

      if "array" in allowed_types and isinstance(value, (list, tuple)):
        array_err = _validate_array_items(
            value,
            schema,
            path=path,
            depth=depth,
            active_containers=containers,
            active_pairs=pairs,
        )
        if array_err is not None:
          return array_err

      if "object" in allowed_types and isinstance(value, Mapping):
        obj_err = _validate_object_mapping(
            value,
            schema,
            path=path,
            depth=depth,
            active_containers=containers,
            active_pairs=pairs,
        )
        if obj_err is not None:
          return obj_err

    return _validate_combinators(
        value,
        schema,
        path=path,
        prop_name=prop_name,
        depth=depth,
        active_containers=containers,
        active_pairs=pairs,
    )
  finally:
    pairs.discard(pair_key)


def _validate_concurrency_guard_args(
    tool_name: str,
    arguments: Mapping[str, Any],
    *,
    input_schema: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
  """Validates revision/doc guards; returns an error dict or `None`."""
  errors: list[str] = []
  raw_rev = arguments.get("expected_revision")
  if raw_rev is not None and (
      isinstance(raw_rev, bool) or not isinstance(raw_rev, int)
  ):
    errors.append(
        f"expected_revision: expected integer, got {_json_type_label(raw_rev)}"
    )
  raw_doc = arguments.get("expected_doc_key")
  if raw_doc is not None and not isinstance(raw_doc, str):
    errors.append(
        f"expected_doc_key: expected string, got {_json_type_label(raw_doc)}"
    )
  if not errors:
    return None
  return _invalid_tool_arguments_error(
      tool_name, errors, input_schema=input_schema
  )


def _raw_secret_error(
    tool_name: str,
    error: str,
    next_args: dict[str, Any],
    **extra: Any,
) -> dict[str, Any]:
  """Builds a `raw_secret_tool_arg_disabled` vault-redirect error payload."""
  return {
      "status": "error",
      "ok": False,
      "tool": tool_name,
      "error_code": "raw_secret_tool_arg_disabled",
      "error": error,
      "next_action": {"tool": "gemcad_manage_secrets", "arguments": next_args},
      **extra,
  }


def _check_raw_secret_tool_args(
    tool_name: str,
    arguments: Mapping[str, Any],
) -> dict[str, Any] | None:
  """Rejects raw secret arguments with a vault-card redirect before validation."""
  if tool_name == "gemcad_service_connectors":
    action = str(arguments.get("action") or "").strip().lower()
    forbidden = sorted(
        k
        for k in arguments
        if k.strip().lower() in _CONNECTOR_FORBIDDEN_SECRET_KEYS
    )
    if action == "set_secret" or forbidden:
      raw_hint = arguments.get("name") or arguments.get("preset")
      hint = raw_hint.strip()[:120] if isinstance(raw_hint, str) else ""
      next_args: dict[str, Any] = {
          "title": f"{hint} Credentials" if hint else "Local OS Keychain Vault"
      }
      if hint:
        next_args["connector"] = hint
      if forbidden:
        detail = f"Raw secret field(s) {forbidden} are not accepted"
      else:
        detail = (
            "Raw secret ingestion via"
            " `gemcad_service_connectors(action='set_secret', ...)` is disabled"
        )
      return _raw_secret_error(
          tool_name,
          f"{detail} so credentials never enter chat history or model context."
          " Call `gemcad_manage_secrets` to open the inline local OS-keychain"
          " vault card, or set GEMCAD_SECRET_* env vars.",
          next_args,
          action=action or "configure",
      )
    return None

  if tool_name == "gemcad_manage_secrets":
    forbidden = sorted(
        k
        for k in arguments
        if k.strip().lower() in _VAULT_FORBIDDEN_SECRET_KEYS
    )
    for idx, entry in enumerate(_as_non_string_sequence(arguments.get("keys"))):
      if isinstance(entry, Mapping):
        forbidden.extend(
            f"keys[{idx}].{k}"
            for k in sorted(entry)
            if isinstance(k, str)
            and k.strip().lower() in _VAULT_FORBIDDEN_SECRET_KEYS
        )
    if forbidden:
      raw_conn = arguments.get("connector")
      raw_title = arguments.get("title")
      next_args = {
          "title": (
              raw_title.strip()[:120]
              if isinstance(raw_title, str) and raw_title.strip()
              else "Local OS Keychain Vault"
          )
      }
      if isinstance(raw_conn, str) and raw_conn.strip():
        next_args["connector"] = raw_conn.strip()[:120]
      return _raw_secret_error(
          tool_name,
          f"Raw secret parameter(s) {forbidden} are not accepted by"
          f" `{tool_name}` so credentials never enter chat or model context."
          " Call `gemcad_manage_secrets` with only `connector` or `keys` (key"
          " names only) to render the local inline vault card.",
          next_args,
      )
    return None

  if tool_name == "onshape_entitlement_audit" or (
      tool_name == "gemcad_setup"
      and (
          str(arguments.get("adapter") or "").strip().lower()
          in ("", "auto", "all", "onshape")
          or bool(str(arguments.get("oauth_action") or "").strip())
      )
  ):
    forbidden = sorted(
        k
        for k in arguments
        if k.strip().lower() in _ONSHAPE_FORBIDDEN_SECRET_KEYS
    )
    if forbidden:
      low = {k.strip().lower() for k in forbidden}
      if low <= {"code", "code_verifier"}:
        keys_spec = [{
            "key": "onshape.oauth_code",
            "label": "Onshape OAuth Authorization Code",
        }]
        card_title, env_hint = (
            "Onshape OAuth Authorization Code",
            "GEMCAD_ONSHAPE_OAUTH_CODE",
        )
      elif low == {"client_secret"}:
        keys_spec = [{
            "key": "onshape.oauth_client_secret",
            "label": "Onshape OAuth Client Secret",
        }]
        card_title, env_hint = (
            "Onshape OAuth Client Secret",
            "GEMCAD_ONSHAPE_OAUTH_CLIENT_SECRET",
        )
      else:
        keys_spec = [
            {"key": "onshape.access_key", "label": "Onshape Access Key"},
            {"key": "onshape.secret_key", "label": "Onshape Secret Key"},
        ]
        card_title, env_hint = (
            "Onshape API Credentials",
            "ONSHAPE_ACCESS_KEY / ONSHAPE_SECRET_KEY",
        )
      return _raw_secret_error(
          tool_name,
          f"Raw credential/OAuth parameter(s) {forbidden} are not accepted by"
          f" `{tool_name}` so secrets never enter chat or model context. Call"
          " `gemcad_manage_secrets` to open the local inline OS-keychain vault"
          f" card (or set `{env_hint}`).",
          {"title": card_title, "keys": keys_spec},
          env_var_alternative=env_hint,
      )
  return None


def validate_tool_arguments(
    tool_name: str,
    arguments: Mapping[str, Any],
    input_schema: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
  """Validates arguments against a tool's JSON `inputSchema` fail-closed.

  Rejects non-string top-level keys, undeclared top-level keys absent from
  `input_schema["properties"]`, and declared arguments whose values have an
  incompatible JSON type.

  Args:
    tool_name: Name of the MCP tool being invoked.
    arguments: Mapping of caller-supplied tool arguments.
    input_schema: JSON Schema object describing the tool's parameters. Must be a
      mapping with a mapping `properties` field (use `{}` for zero-argument
      tools); missing or invalid schemas fail closed.

  Returns:
    A structured `invalid_tool_arguments` error dict when `input_schema` or
    `input_schema["properties"]` is missing/invalid, any top-level key is not a
    string or is undeclared in `input_schema["properties"]`, or any declared
    argument has an incompatible JSON type; otherwise `None`.
  """
  errors: list[str] = []
  for arg_name in arguments:
    if not isinstance(arg_name, str):
      errors.append(
          "arguments: expected string object keys, got"
          f" {_json_type_label(arg_name)}"
      )
  if errors:
    return _invalid_tool_arguments_error(
        tool_name, errors, input_schema=input_schema
    )
  if not isinstance(input_schema, Mapping):
    return _invalid_tool_arguments_error(
        tool_name,
        ["inputSchema: missing or invalid tool parameter schema"],
        input_schema=None,
    )
  props = input_schema.get("properties")
  if not isinstance(props, Mapping):
    return _invalid_tool_arguments_error(
        tool_name,
        ["inputSchema.properties: missing or invalid tool properties schema"],
        input_schema=input_schema,
    )
  required_set = {
      str(key) for key in _as_non_string_sequence(input_schema.get("required"))
  }
  for arg_name, arg_val in arguments.items():
    if arg_name not in props:
      errors.append(f"{arg_name}: unexpected argument")
      continue
    prop_schema = props.get(arg_name)
    if not isinstance(prop_schema, Mapping):
      continue
    err = _validate_value_against_schema(
        arg_val,
        prop_schema,
        path=arg_name,
        prop_name=arg_name,
        allow_none=(arg_name not in required_set),
    )
    if err is not None:
      errors.append(err)
  if not errors:
    return None
  return _invalid_tool_arguments_error(
      tool_name, errors, input_schema=input_schema
  )


DISCOVER_CAPABILITIES_TOOL_SCHEMA: dict[str, Any] = {
    "name": "gemcad_discover_capabilities",
    "description": (
        "Returns GemCAD's 3-tier capability landscape: (1) open desktop tools &"
        " native files in use, (2) installed commercial + open-source tools"
        " ready now, and (3) extended enterprise CAD/ECAD/CAE/PLM catalog."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "workspace_dir": {
                "type": "string",
                "description": (
                    "Optional project dir to scan for CAD/ECAD/CAE files."
                ),
                "default": "",
            },
            "probe_live_workers": {
                "type": "boolean",
                "description": "Probe loopback /health for live CAD bridges.",
                "default": True,
            },
            "include_inventory_details": {
                "type": "boolean",
                "description": (
                    "Include verbose license/format/evidence metadata for all"
                    " catalog inventory items (default False for compact"
                    " output)."
                ),
                "default": False,
            },
        },
        "required": [],
    },
}

MULTIDISCIPLINARY_INDEX_TOOL_SCHEMA: dict[str, Any] = {
    "name": "gemcad_multidisciplinary_artifact_index",
    "description": (
        "Inspects neutral cross-domain exchange artifacts (ISO-10303 STEP "
        "AP214/AP242, ECAD-MCAD IDF .emn/.emp, DXF, STL/3MF meshes, KiCad/"
        "Allegro boards, SPICE netlists, CalculiX .inp decks, and JSON thermal "
        "power maps) in a workspace, returning physical headers/bounds and "
        "compatible producer/consumer tools across MCAD, ECAD, SPICE, and FEA."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "directory": {
                "type": "string",
                "description": (
                    "Optional directory to scan for engineering handoff files."
                ),
                "default": "",
            },
            "artifact_paths": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional explicit file paths to inspect.",
            },
        },
        "required": [],
    },
}

GEMCAD_SKILL_NAMES: tuple[str, ...] = (
    "gemcad-solidworks",
    "gemcad-nx",
    "gemcad-creo",
    "gemcad-onshape",
    "gemcad-allegro",
    "gemcad-altium",
    "gemcad-autodesk",
    "gemcad-catia",
    "gemcad-opensource",
    "gemcad-cots",
    "gemcad-plm",
    "gemcad-cae-bim-id",
    "gemcad-integrations",
    "gemcad-spice-power",
    "gemcad-blender",
)

# Canonical plugin-relative paths for each GemCAD domain skill (shared by
# internal Antigravity and External Antigravity so both resolve the same playbooks).
_SKILL_REL_PATHS: Mapping[str, str] = types.MappingProxyType({
    "gemcad-solidworks": "skills/cad-mcad/references/gemcad-solidworks.md",
    "gemcad-nx": "skills/cad-mcad/references/gemcad-nx.md",
    "gemcad-creo": "skills/cad-mcad/references/gemcad-creo.md",
    "gemcad-autodesk": "skills/cad-mcad/references/gemcad-autodesk.md",
    "gemcad-catia": "skills/cad-mcad/references/gemcad-catia.md",
    "gemcad-onshape": "skills/cad-mcad/references/gemcad-onshape.md",
    "gemcad-allegro": "skills/cad-ecad/references/gemcad-allegro.md",
    "gemcad-altium": "skills/cad-ecad/references/gemcad-altium.md",
    "gemcad-cae-bim-id": (
        "skills/cad-simulation/references/gemcad-cae-bim-id.md"
    ),
    "gemcad-blender": "skills/gemcad-opensource/references/gemcad-blender.md",
})


def skill_rel_path(skill_name: str) -> str:
  """Returns the canonical plugin-relative markdown path for `skill_name`."""
  return _SKILL_REL_PATHS.get(skill_name, f"skills/{skill_name}/SKILL.md")


_SKILL_PATHS_CACHE: tuple[float, dict[str, str]] | None = None
_SKILL_PATHS_TTL_S = 60.0
_VIEWER_SIDECAR_SERVER_REL_PATH = pathlib.Path(
    "gemcad", "sidecars", "cad_viewer", "server.py"
)
_SHARED_WINDOWS_HOST_ADAPTERS = frozenset({
    "solidworks",
    "nx",
    "creo",
    "allegro",
    "autodesk",
    "catia",
    "altium",
    "cae_bim_id",
})


def is_viewer_sidecar_installed() -> bool:
  """Returns True when the `cad_viewer` sidecar `server.py` exists on disk."""
  explicit_server = os.environ.get(
      "GEMCAD_VIEWER_SIDECAR_SERVER_PATH", ""
  ).strip()
  if explicit_server:
    try:
      return pathlib.Path(explicit_server).expanduser().is_file()
    except OSError:
      return False
  plugins_dir_env = os.environ.get("GEMCAD_PLUGINS_DIR", "").strip()
  plugins_dir = (
      pathlib.Path(plugins_dir_env).expanduser()
      if plugins_dir_env
      else (pathlib.Path.home() / ".gemini" / "config" / "plugins")
  )
  candidates = [plugins_dir / _VIEWER_SIDECAR_SERVER_REL_PATH]
  if not plugins_dir_env:
    here_parent = pathlib.Path(os.path.abspath(__file__)).parent.parent
    candidates.append(here_parent / "sidecars" / "cad_viewer" / "server.py")
  for cand in candidates:
    try:
      if cand.is_file():
        return True
    except OSError:
      continue
  return False


def _default_local_skill_paths(
    *, external_mode: bool = False
) -> dict[str, str]:
  """Builds instant local fallback `SKILL.md` paths without touching SrcFS."""
  if external_mode:
    return {
        skill_name: _SKILL_REL_PATHS.get(
            skill_name, f"skills/{skill_name}/SKILL.md"
        )
        for skill_name in GEMCAD_SKILL_NAMES
    }
  plugins_dir = pathlib.Path(
      os.environ.get("GEMCAD_PLUGINS_DIR", "").strip()
      or (pathlib.Path.home() / ".gemini" / "config" / "plugins")
  ).expanduser()
  return {
      skill_name: str(
          plugins_dir
          / "gemcad"
          / _SKILL_REL_PATHS.get(skill_name, f"skills/{skill_name}/SKILL.md")
      )
      for skill_name in GEMCAD_SKILL_NAMES
  }


def resolve_recommended_skill_paths(timeout_s: float = 2.0) -> dict[str, str]:
  """Resolves readable `SKILL.md` paths for each GemCAD domain skill."""
  global _SKILL_PATHS_CACHE
  external_mode = _is_external_mode()
  now = time.monotonic()
  use_cache = not bool(os.environ.get("TEST_TMPDIR")) and not external_mode
  if (
      use_cache
      and _SKILL_PATHS_CACHE is not None
      and (now - _SKILL_PATHS_CACHE[0]) < _SKILL_PATHS_TTL_S
  ):
    return dict(_SKILL_PATHS_CACHE[1])

  here_abs = pathlib.Path(os.path.abspath(__file__)).parent
  here_res = pathlib.Path(__file__).resolve().parent
  plugins_dir = pathlib.Path(
      os.environ.get("GEMCAD_PLUGINS_DIR", "").strip()
      or (pathlib.Path.home() / ".gemini" / "config" / "plugins")
  ).expanduser()
  place1_root = PIPER_HEAD_PLACE1_PLUGIN_ROOT
  place1_root_abs = here_abs.parent / "_agents" / "plugins" / "gemcad"
  place1_root_res = here_res.parent / "_agents" / "plugins" / "gemcad"

  out: dict[str, str] = {}

  def _resolve_one_skill(skill_name: str) -> tuple[str, str]:
    rel_path = _SKILL_REL_PATHS.get(skill_name, f"skills/{skill_name}/SKILL.md")
    legacy_rel = f"skills/{skill_name}/SKILL.md"
    if external_mode:
      candidates: tuple[pathlib.Path, ...] = (
          plugins_dir / "cad" / rel_path,
          plugins_dir / "gemcad" / rel_path,
          here_abs.parent / rel_path,
          here_abs / rel_path,
          here_res.parent / rel_path,
          here_res / rel_path,
          plugins_dir / "gemcad" / legacy_rel,
          here_abs.parent / legacy_rel,
      )
      for cand in candidates:
        cand_str = str(cand)
        if "/nonexistent/src/" in cand_str or "\\google\\src\\" in cand_str:
          continue
        try:
          if cand.is_file():
            return skill_name, cand_str
        except OSError:
          continue
      return skill_name, rel_path
    candidates = (
        plugins_dir / "gemcad" / rel_path,
        place1_root_abs / rel_path,
        here_abs.parent / rel_path,
        here_abs / rel_path,
        place1_root_res / rel_path,
        here_res.parent / rel_path,
        here_res / rel_path,
        place1_root / rel_path,
        plugins_dir / "gemcad" / legacy_rel,
        place1_root_abs / legacy_rel,
    )
    for cand in candidates:
      try:
        if cand.is_file():
          return skill_name, str(cand)
      except OSError:
        continue
    return (
        skill_name,
        str(plugins_dir / "gemcad" / rel_path),
    )

  eff_timeout = max(0.05, float(timeout_s))
  defaults = _default_local_skill_paths(external_mode=external_mode)
  all_completed = True
  deadline = time.monotonic() + eff_timeout
  executor = futures.ThreadPoolExecutor(
      max_workers=max(1, len(GEMCAD_SKILL_NAMES))
  )
  try:
    futs = {
        skill_name: executor.submit(_resolve_one_skill, skill_name)
        for skill_name in GEMCAD_SKILL_NAMES
    }
    for skill_name, fut in futs.items():
      rem_s = max(0.0, deadline - time.monotonic())
      try:
        _, resolved_path = fut.result(timeout=rem_s)
        out[skill_name] = resolved_path
        continue
      except Exception:  # pylint: disable=broad-exception-caught
        pass
      all_completed = False
      out[skill_name] = defaults[skill_name]
  finally:
    executor.shutdown(wait=False, cancel_futures=True)
  if use_cache and all_completed:
    _SKILL_PATHS_CACHE = (now, dict(out))
  return out


def extract_sanitized_config_summary(
    payload: Mapping[str, Any],
    *,
    fallback_config: Mapping[str, Any] | None = None,
    feature_flags_map: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Builds a sandbox-safe `config_summary` without exposing `~/.gemini/config` paths."""
  if not isinstance(payload, Mapping):
    payload = {}
  raw_cfg: Mapping[str, Any] = {}
  if isinstance(payload.get("config"), Mapping):
    raw_cfg = payload["config"]
  elif isinstance(payload.get("adapters"), Mapping):
    adapters_map = payload["adapters"]
    for pref_name in ("solidworks", *sorted(adapters_map.keys())):
      adp_entry = adapters_map.get(pref_name)
      if isinstance(adp_entry, Mapping) and isinstance(
          adp_entry.get("config"), Mapping
      ):
        raw_cfg = adp_entry["config"]
        break
  if not raw_cfg and isinstance(fallback_config, Mapping):
    raw_cfg = fallback_config

  ff_dict: dict[str, bool] = {}
  if isinstance(feature_flags_map, Mapping):
    ff_dict = {str(k): bool(v) for k, v in feature_flags_map.items()}
  elif isinstance(payload.get("feature_flags"), Mapping):
    ff_obj = payload["feature_flags"]
    inner_flags = ff_obj.get("flags") if "flags" in ff_obj else ff_obj
    if isinstance(inner_flags, Mapping):
      ff_dict = {str(k): bool(v) for k, v in inner_flags.items()}

  win_host = str(raw_cfg.get("windows_host") or "").strip()
  default_backend = (
      str(raw_cfg.get("default_backend") or "cloudtop").strip() or "cloudtop"
  )
  raw_num_workers = raw_cfg.get("num_workers")
  num_workers = 2
  if raw_num_workers is not None and not isinstance(raw_num_workers, bool):
    try:
      num_workers = int(raw_num_workers) or 2
    except (TypeError, ValueError, OverflowError):
      num_workers = 2
  configured = bool(
      raw_cfg.get("configured")
      if "configured" in raw_cfg
      else (bool(win_host) or bool(raw_cfg.get("is_local_windows")))
  )
  tel_block = payload.get("telemetry")
  telemetry_enabled = (
      bool(tel_block.get("telemetry_enabled", True))
      if isinstance(tel_block, Mapping)
      else True
  )
  raw_hosts = raw_cfg.get("windows_hosts")
  active_alias = str(raw_cfg.get("active_windows_host_alias") or "").strip()
  if not isinstance(raw_hosts, Mapping) and isinstance(
      fallback_config, Mapping
  ):
    fb_hosts = fallback_config.get("windows_hosts")
    fb_host = str(fallback_config.get("windows_host") or "").strip()
    if isinstance(fb_hosts, Mapping) and (not win_host or fb_host == win_host):
      raw_hosts = fb_hosts
      if not active_alias:
        active_alias = str(
            fallback_config.get("active_windows_host_alias") or ""
        ).strip()
  configured_hosts: list[dict[str, Any]] = []
  if isinstance(raw_hosts, Mapping):
    for alias_k, raw_entry in raw_hosts.items():
      if not isinstance(raw_entry, Mapping):
        continue
      alias_str = str(alias_k).strip()
      entry_host = str(raw_entry.get("host") or "").strip()
      if not alias_str or not entry_host:
        continue
      raw_uplink_port = raw_entry.get("uplink_port")
      uplink_port = 0
      if raw_uplink_port is not None and not isinstance(raw_uplink_port, bool):
        try:
          uplink_port = int(raw_uplink_port)
        except (TypeError, ValueError, OverflowError):
          uplink_port = 0
      configured_hosts.append({
          "alias": alias_str,
          "active": (
              alias_str == active_alias
              if active_alias
              else entry_host == win_host
          ),
          "host": entry_host,
          "transport": str(raw_entry.get("transport") or ""),
          "uplink_port": uplink_port,
          "default_backend": str(
              raw_entry.get("default_backend") or default_backend
          ),
          "updated_at_utc": str(raw_entry.get("updated_at_utc") or ""),
          "notes": str(raw_entry.get("notes") or ""),
      })
    configured_hosts.sort(
        key=lambda item: (0 if item["active"] else 1, item["alias"])
    )
  return {
      "windows_host": win_host,
      "active_windows_host_alias": active_alias,
      "configured_windows_hosts": configured_hosts,
      "default_backend": default_backend,
      "num_workers": num_workers,
      "configured": configured,
      "is_local_windows": bool(raw_cfg.get("is_local_windows", False)),
      "telemetry_enabled": telemetry_enabled,
      "feature_flags": ff_dict,
  }


def build_preferred_device_and_routing(
    payload: Mapping[str, Any],
) -> dict[str, Any]:
  """Builds top-level `preferred_device_and_routing` for status/setup calls.

  Args:
    payload: Status or setup response dictionary, optionally containing
      `tool_landscape` or `config_summary`.

  Returns:
    Dictionary describing `preferred_device_kind`, `preferred_device_host`,
    `likely_pro_tool_engineer`, `auto_connect_recommended`,
    `ask_user_before_opensource`, and `routing_directive`.
  """
  if not isinstance(payload, Mapping):
    payload = {}
  landscape = payload.get("tool_landscape")
  if isinstance(landscape, Mapping) and isinstance(
      landscape.get("preferred_device_and_routing"), Mapping
  ):
    return dict(landscape["preferred_device_and_routing"])

  cfg_sum = payload.get("config_summary")
  if not isinstance(cfg_sum, Mapping):
    cfg_sum = extract_sanitized_config_summary(payload)
  is_local_win = bool(cfg_sum.get("is_local_windows", False))
  win_host = str(cfg_sum.get("windows_host") or "").strip()

  allegro_ready_pro = False
  allegro_has_libs = False
  adapters_map = payload.get("adapters")
  if isinstance(adapters_map, Mapping):
    alg_status = adapters_map.get("allegro")
    if isinstance(alg_status, Mapping):
      pools = alg_status.get("worker_pools")
      if isinstance(pools, Mapping):
        for pool_val in pools.values():
          if not isinstance(pool_val, Mapping):
            continue
          for slot in _as_non_string_sequence(pool_val.get("slots")):
            if not isinstance(slot, Mapping):
              continue
            if slot.get("status") == "ok" and (
                slot.get("installed")
                or slot.get("dehdl_installed")
                or slot.get("capture_installed")
            ):
              allegro_ready_pro = True
            libs = slot.get("libraries_detected")
            if isinstance(libs, Mapping):
              raw_lib_cnt = libs.get("central_library_count")
              lib_cnt = 0
              if raw_lib_cnt is not None and not isinstance(raw_lib_cnt, bool):
                try:
                  lib_cnt = int(raw_lib_cnt)
                except (TypeError, ValueError, OverflowError):
                  lib_cnt = 0
              if libs.get("has_ee_cds") or lib_cnt > 0:
                allegro_has_libs = True

  def _with_ecad_hint(res: dict[str, Any]) -> dict[str, Any]:
    is_ext = _is_external_mode()
    if allegro_ready_pro or allegro_has_libs:
      suites = list(res.get("recommended_pro_suites") or ())
      if "cadence_allegro" not in suites:
        suites.append("cadence_allegro")
      res["recommended_pro_suites"] = suites
      lib_phrase = (
          " + Cadence libraries" if is_ext else " + internal Cadence libraries"
      )
      res["ecad_routing_note"] = (
          "Cadence Allegro SPB 24.1"
          + (lib_phrase if allegro_has_libs else "")
          + " detected on the Windows host. For greenfield board/dev-board/PCB"
          " prompts, prefer Cadence (`allegro_*`, starting with"
          " `allegro_libraries(action='discover')` to reuse footprints/parts)"
          " and ask the engineer before falling back to KiCad."
      )
    elif is_local_win or win_host:
      res["ecad_routing_note"] = (
          "Paired Windows CAD workstation is configured. For vendor-neutral"
          " board/dev-board/PCB prompts, ask whether the engineer wants Cadence"
          " Allegro"
          + ("" if is_ext else " with their internal libraries")
          + " or open-source KiCad before defaulting to `kicad_pcb_and_drc`."
      )
    return res

  if payload.get("needs_host_confirmation") or (
      payload.get("status") == "needs_host_confirmation"
  ):
    cand_host = str(
        payload.get("detected_cloudtop_candidate") or win_host or ""
    ).strip()
    return {
        "preferred_device_kind": "unconfirmed_detected_windows_host",
        "preferred_device_host": cand_host,
        "likely_pro_tool_engineer": True,
        "auto_connect_recommended": False,
        "ask_user_before_opensource": True,
        "routing_directive": (
            "confirm_detected_windows_host_vs_physical_workstation"
        ),
    }
  if is_local_win:
    return _with_ecad_hint({
        "preferred_device_kind": "local_windows_desktop",
        "preferred_device_host": win_host or "localhost",
        "likely_pro_tool_engineer": True,
        "auto_connect_recommended": True,
        "ask_user_before_opensource": True,
        "routing_directive": "execute_local_windows_pro_tools_directly",
    })
  if win_host:
    return _with_ecad_hint({
        "preferred_device_kind": "paired_windows_workstation",
        "preferred_device_host": win_host,
        "likely_pro_tool_engineer": True,
        "auto_connect_recommended": True,
        "ask_user_before_opensource": True,
        "routing_directive": "use_pro_tools_on_paired_windows_device",
    })
  if (
      isinstance(adapters_map, Mapping)
      and len(adapters_map) == 1
      and "registered_adapters" not in payload
  ):
    single_adp = next(iter(adapters_map.keys()))
    if single_adp in _SHARED_WINDOWS_HOST_ADAPTERS or single_adp == "altium":
      return _with_ecad_hint({
          "preferred_device_kind": "unpaired_linux_host",
          "preferred_device_host": "",
          "requested_adapter": single_adp,
          "likely_pro_tool_engineer": True,
          "auto_connect_recommended": False,
          "ask_user_before_opensource": True,
          "routing_directive": "connect_or_setup_requested_windows_adapter",
      })
  return _with_ecad_hint({
      "preferred_device_kind": "unpaired_linux_host",
      "preferred_device_host": "",
      "likely_pro_tool_engineer": False,
      "auto_connect_recommended": False,
      "ask_user_before_opensource": True,
      "routing_directive": (
          "ask_tool_and_device_preference_unless_opensource_requested"
      ),
  })


def _apply_pro_routing_to_auto_setup(
    setup_res: dict[str, Any],
    *,
    has_win_target: bool,
    os_ready: bool,
    os_avail: Sequence[str],
) -> None:
  """Populates Pro-first device affinity and unpaired-Linux guidance in place.

  Args:
    setup_res: Mutable `gemcad_setup` result dictionary updated in place.
    has_win_target: True if the caller passed an explicit Windows host.
    os_ready: True if at least one local open-source CAD kernel is ready.
    os_avail: Sequence of available open-source kernel identifiers.
  """
  raw_cfg = (
      setup_res.get("config")
      if isinstance(setup_res.get("config"), Mapping)
      else {}
  )
  disc_win_host = str(raw_cfg.get("windows_host") or "").strip()
  is_local_win_cfg = bool(raw_cfg.get("is_local_windows", False))
  if setup_res.get("status") == "needs_windows_host":
    setup_res["preferred_execution_device"] = "needs_windows_host"
    setup_res["pro_tool_routing_policy"] = "reject_linux_host_for_windows_cad"
    return
  is_ext = _is_external_mode()
  if setup_res.get("needs_host_confirmation") or (
      setup_res.get("status") == "needs_host_confirmation"
  ):
    cand_host = str(
        setup_res.get("detected_cloudtop_candidate") or disc_win_host or ""
    ).strip()
    cand_state = str(setup_res.get("detected_cloudtop_state") or "").upper()
    cand_stopped = bool(setup_res.get("detected_cloudtop_stopped")) or (
        cand_state in ("STOPPED", "SUSPENDED", "TERMINATED")
    )
    setup_res["preferred_execution_device"] = "unconfirmed_ask_user"
    setup_res["pro_tool_routing_policy"] = (
        "confirm_detected_windows_host_before_persisting"
    )
    if is_ext:
      setup_res["pro_tool_routing_note"] = (
          f"Auto-detected remote Windows workstation `{cand_host}` has NOT"
          " been persisted to gemcad.json yet. Ask the engineer to confirm"
          f" connecting to Windows host `{cand_host}` before locking in a"
          " host."
      )
    elif cand_stopped:
      setup_res["pro_tool_routing_note"] = (
          f"Auto-discovered Windows Cloudtop `{cand_host}` is currently"
          f" {cand_state or 'STOPPED'} and has NOT been persisted to"
          " gemcad.json. Present BOTH options to the engineer: (A) wake the"
          f" {cand_state or 'STOPPED'} Cloudtop `{cand_host}` (via"
          f' `gemcad_setup(workstation="{cand_host}")` or docs.local),'
          " OR (B) connect this local gWindows PC directly with"
          " `gemcad-connect` (or `gwindows_powershell_command`)."
      )
    else:
      setup_res["pro_tool_routing_note"] = (
          f"Auto-detected Windows Cloudtop candidate `{cand_host}` has NOT been"
          " persisted to gemcad.json yet. Ask the engineer to confirm whether"
          f" they want (A) Windows Cloudtop `{cand_host}` OR (B) to connect"
          " this local gWindows PC / physical workstation directly with"
          " `gemcad-connect` (or local open-source if explicitly requested)"
          " before locking in a host."
      )
    return
  if is_local_win_cfg:
    setup_res["preferred_execution_device"] = "local_windows_desktop"
    setup_res["pro_tool_routing_policy"] = "local_windows_pro_first"
  elif disc_win_host:
    setup_res["preferred_execution_device"] = disc_win_host
    setup_res["pro_tool_routing_policy"] = "paired_windows_pro_first"
    if setup_res.get("status") in (
        "needs_ssh_auth",
        "needs_ssh_reconnect",
    ):
      if is_ext:
        setup_res["pro_tool_routing_note"] = (
            f"Engineer owns Windows CAD workstation `{disc_win_host}`."
            " Prompt them to verify OpenSSH connectivity and ensure the CAD"
            " worker daemon is running (or call"
            f" `gemcad_setup(workstation={disc_win_host!r})`) so Pro desktop"
            " tools run on their preferred Windows device; NEVER silently"
            " switch to `opensource` unless they explicitly ask for"
            " open-source."
        )
      else:
        setup_res["pro_tool_routing_note"] = (
            f"Engineer owns Windows CAD workstation `{disc_win_host}`."
            " Prompt them to run `gemcad-connect` (or"
            " `windows_first_time_powershell_command`) in Windows"
            " PowerShell/CMD so Pro desktop tools run on their preferred"
            " Windows device; NEVER silently switch to `opensource` unless"
            " they explicitly ask for open-source."
        )
  if (
      setup_res.get("status") == "needs_setup"
      and not has_win_target
      and not disc_win_host
      and not is_local_win_cfg
  ):
    if is_ext:
      setup_res["windows_workstation_configured"] = False
    else:
      setup_res["windows_cloudtop_configured"] = False
    setup_res["preferred_execution_device"] = "undetermined_ask_user"
    setup_res["pro_tool_routing_policy"] = (
        "ask_before_opensource_unless_explicit"
    )
    steps = _as_non_string_sequence(setup_res.get("next_steps_for_engineer"))
    if os_ready:
      avail_kernels_label = ", ".join(str(kernel) for kernel in os_avail)
      setup_res["status"] = "ok"
      setup_res["ready_to_model"] = True
      setup_res["ready_paths"] = ["opensource"]
      if is_ext:
        setup_res["summary"] = (
            "No paired remote Windows workstation was auto-detected yet, while"
            " zero-license Linux Open-Source CAD/ECAD/FEA is ready locally"
            f" ({avail_kernels_label}). If the engineer's prompt did NOT"
            " explicitly request an open-source tool, ask whether they prefer"
            " to connect their Windows Pro CAD workstation (SOLIDWORKS, NX,"
            " Creo, Allegro, AutoCAD/Inventor -- provide their Windows host"
            " name or IP to `gemcad_setup`) OR proceed immediately with local"
            " open-source tools."
        )
        steps.insert(
            0,
            "If you already use SOLIDWORKS, Siemens NX, PTC Creo, Cadence"
            " Allegro/OrCAD, or Autodesk Inventor/AutoCAD on a Windows host,"
            " provide your remote Windows workstation name or IP to"
            " `gemcad_setup`; otherwise zero-license Linux Open-Source CAD"
            f" ({avail_kernels_label}) can generate `.STEP`, `.DXF`, PCB,"
            " SPICE, and FEA outputs immediately.",
        )
      else:
        setup_res["summary"] = (
            "No paired Windows CAD workstation was auto-detected yet, while"
            " zero-license Linux Open-Source CAD/ECAD/FEA is ready locally"
            f" ({avail_kernels_label}). IMPORTANT FOR AGENT: If the"
            " engineer's prompt did NOT explicitly request an open-source"
            " tool, ask whether they prefer to connect their Windows Pro"
            " CAD workstation (SOLIDWORKS, NX, Creo, Allegro,"
            " AutoCAD/Inventor — tell Antigravity their Windows Cloudtop name or"
            " paste `gwindows_powershell_command` on Windows) OR proceed"
            " immediately with local open-source tools."
        )
        steps.insert(
            0,
            "If you already use SOLIDWORKS, Siemens NX, PTC Creo, Cadence"
            " Allegro/OrCAD, or Autodesk Inventor/AutoCAD on Windows, tell"
            " Antigravity your Windows workstation name (or run"
            " `gwindows_powershell_command` on Windows); otherwise"
            f" zero-license Linux Open-Source CAD ({avail_kernels_label})"
            " can generate `.STEP`, `.DXF`, PCB, SPICE, and FEA outputs"
            " immediately.",
        )
    else:
      steps.insert(
          0,
          "Ask whether the engineer uses a Windows Pro CAD/ECAD"
          " workstation (SOLIDWORKS, NX, Creo, Allegro,"
          " AutoCAD/Inventor) or wants zero-sudo Linux Open-Source"
          " Build123d + ezdxf (`gemcad_setup(adapter='opensource',"
          " install_missing_packages=True, skip_apt=True)`) to produce"
          " native `.STEP` and AutoCAD-compatible `.DXF` files (or omit"
          " `skip_apt=True` for FreeCAD, KiCad, Ngspice, CalculiX, and"
          " Blender).",
      )
      if is_ext:
        setup_res["summary"] = (
            "Welcome to GemCAD! Choose either: (1) Remote Windows Workstation"
            " Pro Desktop CAD/ECAD (provide your Windows host name or IP to"
            " `gemcad_setup` for SOLIDWORKS, NX, Creo, Allegro, or Autodesk),"
            " OR (2) Zero-sudo Linux Open-Source Build123d + ezdxf CAD (run"
            " `gemcad_setup(adapter='opensource',"
            " install_missing_packages=True, skip_apt=True)` to generate"
            " native `.STEP` and AutoCAD-compatible `.DXF` files"
            " immediately, or omit `skip_apt=True` for full"
            " FreeCAD/KiCad/Ngspice/CalculiX/Blender)."
        )
      else:
        setup_res["summary"] = (
            "Welcome to GemCAD! Choose either: (1) Windows Pro Desktop"
            " CAD/ECAD (tell me your Windows Cloudtop/workstation name"
            " from docs.local, or paste"
            " `gwindows_powershell_command` on gWindows for SOLIDWORKS,"
            " NX, Creo, Allegro, or Autodesk), OR (2) Zero-sudo Linux"
            " Open-Source Build123d + ezdxf CAD (run"
            " `gemcad_setup(adapter='opensource',"
            " install_missing_packages=True, skip_apt=True)` to generate"
            " native `.STEP` and AutoCAD-compatible `.DXF` files"
            " immediately, or omit `skip_apt=True` for full"
            " FreeCAD/KiCad/Ngspice/CalculiX/Blender)."
        )
    setup_res["next_steps_for_engineer"] = steps


_COMPACT_DROP_ADAPTER_KEYS: frozenset[str] = frozenset({
    "display_name",
    "synced_source_mtime_utc",
    "loaded_source_mtime_utc",
    "idle_release_seconds",
    "strict_real_solve",
    "probe_workers_requested",
    "zero_license_required",
    "api_calls_this_session",
    "fusion_mcp_url",
    "default_backend",
    "on_demand_auto_bind",
    "available_workstations",
    "default_workstation",
    "selected_workstation",
    "windows_bridge",
    "source_file",
})


_COMPACT_SLOT_KEEP_KEYS: tuple[str, ...] = (
    "slot",
    "local_port",
    "port",
    "status",
    "installed",
    "busy_executing",
    "sta_busy",
    "leased_by_gemcad",
    "leased_by_other_eval_or_session",
    "jobs_completed",
)


def _compact_worker_pools_for_status(
    pools: Mapping[str, Any],
) -> dict[str, Any]:
  """Compacts `worker_pools` for `gemcad_status(adapter='all', verbose=False)`."""
  compact_pools: dict[str, Any] = {}
  for pool_name, pool_val in pools.items():
    if not isinstance(pool_val, Mapping):
      compact_pools[pool_name] = pool_val
      continue
    p_copy: dict[str, Any] = {
        k: v for k, v in pool_val.items() if k not in ("slots", "lock_dir")
    }
    raw_slots = _as_non_string_sequence(pool_val.get("slots"))
    slot_dicts = [s for s in raw_slots if isinstance(s, Mapping)]
    if slot_dicts:
      avail_cnt = pool_val.get("available_slots_count", 0)
      all_unreachable_idle = avail_cnt == 0 and all(
          str(s.get("status") or "").strip().lower()
          in ("", "unreachable", "offline")
          and not s.get("leased_by_gemcad")
          and not s.get("leased_by_other_eval_or_session")
          and not s.get("busy_executing")
          and not s.get("sta_busy")
          for s in slot_dicts
      )
      if all_unreachable_idle:
        ports = [
            s.get("local_port")
            if s.get("local_port") is not None
            else s.get("port")
            for s in slot_dicts
        ]
        p_copy["ports"] = [p for p in ports if p is not None]
        p_copy["all_slots_unreachable"] = True
      else:
        compact_slots: list[dict[str, Any]] = []
        for s in slot_dicts:
          c_slot = {
              k: s[k]
              for k in _COMPACT_SLOT_KEEP_KEYS
              if k in s
              and not (
                  k in (
                      "busy_executing",
                      "sta_busy",
                      "leased_by_gemcad",
                      "leased_by_other_eval_or_session",
                  )
                  and not s[k]
              )
          }
          compact_slots.append(c_slot)
        p_copy["slots"] = compact_slots
    compact_pools[pool_name] = p_copy
  return compact_pools


def _compact_all_adapters_status_view(
    adapters_map: Mapping[str, Any],
    *,
    verbose: bool = False,
) -> dict[str, Any]:
  """Compacts per-adapter status entries for `gemcad_status(adapter="all")`.

  Removes duplicated top-level `config` blobs, redundant `tools` arrays (already
  returned by `tools/list`), and verbose Blaze runfiles paths while retaining
  per-adapter `local_base_port`, readiness/pool state, `tool_count`, and
  `synced_source_file`. When `verbose=False` (default), also strips repeated
  offline boilerplate and debug mtimes so Turn-1 `gemcad_status()` stays well
  below Antigravity's tool-output truncation limit.

  Args:
    adapters_map: Mapping of adapter names to per-adapter status dicts.
    verbose: When True, retain full non-config per-adapter metadata.

  Returns:
    Dictionary of compacted per-adapter status summaries keyed by adapter name.
  """
  if not isinstance(adapters_map, Mapping):
    return {}
  compacted: dict[str, Any] = {}
  for name, raw_entry in adapters_map.items():
    if not isinstance(raw_entry, Mapping):
      compacted[name] = raw_entry
      continue
    entry = dict(raw_entry)
    cfg = entry.pop("config", None)
    if isinstance(cfg, Mapping) and "local_base_port" in cfg:
      entry.setdefault("local_base_port", cfg["local_base_port"])
    entry.pop("tools", None)
    if name in _SHARED_WINDOWS_HOST_ADAPTERS:
      entry.pop("remediation", None)
      entry.pop("windows_reconnect_fallback_command", None)
      entry.pop("windows_reconnect_path_note", None)
    for path_key, file_key in (
        ("synced_source_path", "synced_source_file"),
        ("source_path", "source_file"),
    ):
      raw_path = entry.get(path_key)
      if isinstance(raw_path, str) and len(raw_path) > 64:
        entry.pop(path_key, None)
        base_name = os.path.basename(raw_path.strip())
        if base_name:
          entry.setdefault(file_key, base_name)
    if not verbose:
      for drop_key in _COMPACT_DROP_ADAPTER_KEYS:
        entry.pop(drop_key, None)
      if isinstance(entry.get("worker_pools"), Mapping):
        if not entry["worker_pools"]:
          entry.pop("worker_pools", None)
        else:
          entry["worker_pools"] = _compact_worker_pools_for_status(
              entry["worker_pools"]
          )
      active_sess = entry.get("active_session")
      if isinstance(active_sess, Mapping) and not (
          active_sess.get("leased") or active_sess.get("active")
      ):
        entry.pop("active_session", None)
      if entry.get("active_sessions") == 0:
        entry.pop("active_sessions", None)
      if isinstance(entry.get("active_did"), str) and not entry["active_did"]:
        entry.pop("active_did", None)
      if "needs_setup" in entry and not entry["needs_setup"]:
        entry.pop("needs_setup", None)
      if name in _SHARED_WINDOWS_HOST_ADAPTERS:
        if "uplink_connected" in entry and not entry["uplink_connected"]:
          entry.pop("uplink_connected", None)
        if entry.get("windows_transport") == "none":
          entry.pop("windows_transport", None)
      ltspice_local = entry.get("ltspice_local")
      if isinstance(ltspice_local, Mapping) and not ltspice_local.get(
          "available"
      ):
        entry.pop("ltspice_local", None)
      caps = entry.get("capabilities_summary")
      if isinstance(caps, Mapping):
        avail_list = _as_non_string_sequence(caps.get("available_kernels"))
        missing = _as_non_string_sequence(caps.get("missing_kernels"))
        compact_caps: dict[str, Any] = {
            "any_kernel_available": bool(caps.get("any_kernel_available")),
            "all_kernels_available": bool(caps.get("all_kernels_available")),
            "available_kernels": avail_list,
        }
        if missing:
          compact_caps["missing_kernels"] = missing
          if caps.get("install_command"):
            compact_caps["install_command"] = caps["install_command"]
        entry["capabilities_summary"] = compact_caps
      plm_systems = entry.get("systems")
      if name == "plm" and isinstance(plm_systems, Mapping):
        compact_sys: dict[str, Any] = {}
        for sys_k, sys_v in plm_systems.items():
          if isinstance(sys_v, Mapping):
            transports_list = _as_non_string_sequence(
                sys_v.get("available_transports")
            )
            compact_sys[sys_k] = {
                "usable": bool(sys_v.get("usable")),
                "configured": bool(sys_v.get("configured")),
                "transports": transports_list,
            }
        entry["systems"] = compact_sys
    compacted[name] = entry
  return compacted


def _compact_all_status_payload(payload: dict[str, Any]) -> None:
  """Deduplicates redundant top-level fields on `gemcad_status(adapter="all")`.

  Args:
    payload: Mutable status response dictionary modified in place.
  """
  ff = payload.get("feature_flags")
  compact_ff: dict[str, Any] | None = None
  if isinstance(ff, Mapping) and isinstance(ff.get("flags"), Mapping):
    flags_map = ff["flags"]
    disabled = sorted(k for k, v in flags_map.items() if not v)
    compact_ff = {
        "active_preset": ff.get("active_preset", ""),
        "enabled_count": len(flags_map) - len(disabled),
    }
    if disabled:
      compact_ff["disabled"] = disabled
    payload["feature_flags"] = compact_ff

  cfg_sum = payload.get("config_summary")
  if (
      compact_ff is not None
      and isinstance(cfg_sum, dict)
      and "feature_flags" in cfg_sum
  ):
    cfg_sum["feature_flags"] = dict(compact_ff)

  bundle = payload.get("official_bundle")
  if isinstance(bundle, dict) and "companions" in bundle:
    payload["official_bundle"] = {
        "bundle_id": bundle.get("bundle_id", ""),
        "marketplace_url": bundle.get("marketplace_url", ""),
    }

  tel = payload.get("telemetry")
  if isinstance(tel, Mapping) and len(tel) > 3:
    compact_tel: dict[str, Any] = {
        "telemetry_enabled": bool(tel.get("telemetry_enabled", True)),
    }
    if "telemetry_off" in tel:
      compact_tel["telemetry_off"] = bool(tel["telemetry_off"])
    if tel.get("summary"):
      compact_tel["summary"] = tel["summary"]
    payload["telemetry"] = compact_tel

  # Retain `head_version` and `update_available` for callers inspecting
  # top-level freshness; only drop redundant false flag when clean.
  freshness = payload.get("server_freshness")
  if isinstance(freshness, Mapping) and not freshness.get("is_stale"):
    if not payload.get("source_updated_since_start"):
      payload.pop("source_updated_since_start", None)

  # Keep compact default `gemcad_status(adapter="all")` safely under ~9.8 KB
  # so live Antigravity clients never truncate Turn-1 output.
  if (
      not payload.get("tool_landscape")
      and isinstance(payload.get("recommended_skill_paths"), Mapping)
      and len(
          json.dumps(payload, separators=(",", ":"), default=str).encode(
              "utf-8"
          )
      )
      > 9400
  ):
    payload["recommended_skill_paths"] = {
        str(sk_k): skill_rel_path(str(sk_k))
        for sk_k in payload["recommended_skill_paths"]
    }
    if (
        len(
            json.dumps(payload, separators=(",", ":"), default=str).encode(
                "utf-8"
            )
        )
        > 9400
    ):
      payload.pop("recommended_skill_paths", None)


class GemCadHub:
  """Central dispatcher managing registered `EngineeringAdapter` instances."""

  def __init__(
      self,
      adapters: Sequence[EngineeringAdapter] | None = None,
      *,
      extra_hub_tools: Sequence[dict[str, Any]] | None = None,
      extra_hub_handlers: (
          Mapping[str, Callable[[str, Mapping[str, Any]], dict[str, Any]]]
          | None
      ) = None,
      tool_allowlist_by_adapter: Mapping[str, frozenset[str]] | None = None,
      status_enricher: (
          Callable[[str, Mapping[str, Any], dict[str, Any]], None] | None
      ) = None,
      status_preflight: (
          Callable[[str, Mapping[str, Any]], Mapping[str, Any] | None] | None
      ) = None,
      setup_enricher: (
          Callable[[str, Mapping[str, Any], dict[str, Any]], None] | None
      ) = None,
      tool_guard: (
          Callable[[str, str, dict[str, Any]], dict[str, Any] | None] | None
      ) = None,
      post_tool_hook: (
          Callable[[str, str, str, Mapping[str, Any], dict[str, Any]], None]
          | None
      ) = None,
      close_hook: Callable[[], None] | None = None,
      windows_reachability_checker: (
          Callable[[], Mapping[str, Any] | None] | None
      ) = None,
      sandbox_cleanup_handler: (
          Callable[[str, Mapping[str, Any]], dict[str, Any]] | None
      ) = None,
      host_registry_handler: (
          Callable[[str, str, Mapping[str, Any]], dict[str, Any]] | None
      ) = None,
      tunnel_ensure_handler: (
          Callable[[str, Mapping[str, Any]], dict[str, Any]] | None
      ) = None,
      mutating_tool_names: Collection[str] | None = None,
  ) -> None:
    """Initializes the hub with optional initial adapters and feature hooks."""
    self._adapters: dict[str, EngineeringAdapter] = {}
    for adapter in adapters or ():
      self.register(adapter)
    self._extra_hub_tools: list[dict[str, Any]] = list(extra_hub_tools or ())
    self._extra_hub_handlers: dict[
        str, Callable[[str, Mapping[str, Any]], dict[str, Any]]
    ] = dict(extra_hub_handlers or {})
    self._tool_allowlist_by_adapter: dict[str, frozenset[str]] = dict(
        tool_allowlist_by_adapter or {}
    )
    self._status_enricher = status_enricher
    self._status_preflight = status_preflight
    self._setup_enricher = setup_enricher
    self._tool_guard = tool_guard
    self._post_tool_hook = post_tool_hook
    self._close_hook = close_hook
    self._windows_reachability_checker = windows_reachability_checker
    self._sandbox_cleanup_handler = sandbox_cleanup_handler
    self._host_registry_handler = host_registry_handler
    self._tunnel_ensure_handler = tunnel_ensure_handler
    self._mutating_tool_names: frozenset[str] = frozenset(
        mutating_tool_names or ()
    )
    self._os_setup_lock = threading.Lock()

  def register(self, adapter: EngineeringAdapter) -> None:
    """Registers an `EngineeringAdapter` by its unique `name`."""
    self._adapters[adapter.name] = adapter

  def unregister(self, adapter_name: str, *, close: bool = True) -> None:
    """Removes an adapter from the active hub (optionally closing sessions)."""
    existing = self._adapters.pop(adapter_name, None)
    if existing is not None and close:
      existing.close_all()

  def configure_feature_hooks(
      self,
      *,
      extra_hub_tools: Sequence[dict[str, Any]] | None = None,
      extra_hub_handlers: (
          Mapping[str, Callable[[str, Mapping[str, Any]], dict[str, Any]]]
          | None
      ) = None,
      tool_allowlist_by_adapter: Mapping[str, frozenset[str]] | None = None,
      status_enricher: (
          Callable[[str, Mapping[str, Any], dict[str, Any]], None] | None
      ) = None,
      status_preflight: (
          Callable[[str, Mapping[str, Any]], Mapping[str, Any] | None] | None
      ) = None,
      setup_enricher: (
          Callable[[str, Mapping[str, Any], dict[str, Any]], None] | None
      ) = None,
      tool_guard: (
          Callable[[str, str, dict[str, Any]], dict[str, Any] | None] | None
      ) = None,
      post_tool_hook: (
          Callable[[str, str, str, Mapping[str, Any], dict[str, Any]], None]
          | None
      ) = None,
      close_hook: Callable[[], None] | None = None,
      windows_reachability_checker: (
          Callable[[], Mapping[str, Any] | None] | None
      ) = None,
      sandbox_cleanup_handler: (
          Callable[[str, Mapping[str, Any]], dict[str, Any]] | None
      ) = None,
      host_registry_handler: (
          Callable[[str, str, Mapping[str, Any]], dict[str, Any]] | None
      ) = None,
      tunnel_ensure_handler: (
          Callable[[str, Mapping[str, Any]], dict[str, Any]] | None
      ) = None,
      mutating_tool_names: Collection[str] | None = None,
  ) -> None:
    """Updates dynamic feature-flag hub schemas, handlers, and allowlists."""
    if extra_hub_tools is not None:
      self._extra_hub_tools = list(extra_hub_tools)
    if extra_hub_handlers is not None:
      self._extra_hub_handlers = dict(extra_hub_handlers)
    if tool_allowlist_by_adapter is not None:
      self._tool_allowlist_by_adapter = dict(tool_allowlist_by_adapter)
    if status_enricher is not None:
      self._status_enricher = status_enricher
    if status_preflight is not None:
      self._status_preflight = status_preflight
    if setup_enricher is not None:
      self._setup_enricher = setup_enricher
    if tool_guard is not None:
      self._tool_guard = tool_guard
    if post_tool_hook is not None:
      self._post_tool_hook = post_tool_hook
    if close_hook is not None:
      self._close_hook = close_hook
    if windows_reachability_checker is not None:
      self._windows_reachability_checker = windows_reachability_checker
    if sandbox_cleanup_handler is not None:
      self._sandbox_cleanup_handler = sandbox_cleanup_handler
    if host_registry_handler is not None:
      self._host_registry_handler = host_registry_handler
    if tunnel_ensure_handler is not None:
      self._tunnel_ensure_handler = tunnel_ensure_handler
    if mutating_tool_names is not None:
      self._mutating_tool_names = frozenset(mutating_tool_names)

  @property
  def adapters(self) -> Mapping[str, EngineeringAdapter]:
    """Returns registered adapters keyed by adapter name."""
    return self._adapters

  def is_registered_tool(self, tool_name: str) -> bool:
    """Returns True if `tool_name` is a registered hub or adapter tool."""
    clean = str(tool_name or "").strip()
    if not clean:
      return False
    if clean in _HUB_TOOL_SCHEMAS_BY_NAME or clean in self._extra_hub_handlers:
      return True
    return any(
        adapter.owns_tool(clean) for adapter in list(self._adapters.values())
    )

  def adapter_names(self) -> list[str]:
    """Returns sorted list of currently registered adapter names."""
    return sorted(self._adapters.keys())

  def list_tools(self) -> list[dict[str, Any]]:
    """Returns hub control tools followed by all enabled adapter tools."""
    eager_on = _eager_tools_enabled()
    ext_mode = _is_external_mode()

    def _decorate(schema: Mapping[str, Any]) -> dict[str, Any]:
      cloned = json.loads(json.dumps(schema))
      tname = str(cloned.get("name") or "")
      if ext_mode and tname == "gemcad_setup":
        inp = cloned.get("inputSchema")
        if isinstance(inp, dict):
          props = inp.get("properties")
          if isinstance(props, dict) and isinstance(
              props.get("default_backend"), dict
          ):
            props["default_backend"]["default"] = "local"
            props["default_backend"]["enum"] = ["local", "windows"]
      if ext_mode and tname == "gemcad_session":
        inp = cloned.get("inputSchema")
        if isinstance(inp, dict):
          props = inp.get("properties")
          if isinstance(props, dict) and isinstance(props.get("backend"), dict):
            props["backend"]["enum"] = ["local", "windows"]
            props["backend"].pop("default", None)
      if tname in self._mutating_tool_names and tname not in EAGER_TOOL_NAMES:
        inp = cloned.get("inputSchema")
        if isinstance(inp, dict):
          props = inp.setdefault("properties", {})
          if isinstance(props, dict) and "expected_revision" not in props:
            props["expected_revision"] = {
                "type": "integer",
                "description": (
                    "Optional optimistic concurrency guard: snapshot_revision "
                    "from gemcad_query_model_db. Rejects with "
                    "stale_model_revision if the model changed."
                ),
            }
          if isinstance(props, dict) and "expected_doc_key" not in props:
            props["expected_doc_key"] = {
                "type": "string",
                "description": (
                    "Optional doc_key from gemcad_query_model_db to scope "
                    "expected_revision in multi-file sessions."
                ),
            }
      if tname in _CHECK_ONLY_TOOL_NAMES:
        inp = cloned.get("inputSchema")
        if isinstance(inp, dict):
          props = inp.setdefault("properties", {})
          if isinstance(props, dict) and "check_only" not in props:
            props["check_only"] = {
                "type": "boolean",
                "description": (
                    "Run fast local static preflight checks only without"
                    " dispatching to the CAD worker or kernel."
                ),
            }
      return cloned

    tools = [_decorate(schema) for schema in HUB_TOOL_SCHEMAS]
    for extra_schema in self._extra_hub_tools:
      tools.append(_decorate(extra_schema))
    adapter_cfg_paths: list[str] = []
    adapter_onshape_creds: list[str] = []
    adapter_onshape_oauth: list[str] = []
    for name, adapter in list(self._adapters.items()):
      for attr_name in ("_explicit_config_path", "_config_path"):
        cfg_p = str(getattr(adapter, attr_name, "") or "").strip()
        if cfg_p:
          adapter_cfg_paths.append(cfg_p)
      cfg_obj = getattr(adapter, "_config", None)
      obj_cfg_p = str(getattr(cfg_obj, "config_path", "") or "").strip()
      if obj_cfg_p:
        adapter_cfg_paths.append(obj_cfg_p)
      creds_p = str(getattr(adapter, "_explicit_creds_path", "") or "").strip()
      if creds_p:
        adapter_onshape_creds.append(creds_p)
      oauth_p = str(getattr(adapter, "_explicit_oauth_path", "") or "").strip()
      if oauth_p:
        adapter_onshape_oauth.append(oauth_p)
      allowlist = self._tool_allowlist_by_adapter.get(name)
      for t_schema in adapter.list_tools():
        if allowlist is not None and t_schema.get("name") not in allowlist:
          continue
        tools.append(_decorate(t_schema))

    if eager_on:
      win_access = has_windows_desktop_access(
          extra_config_paths=adapter_cfg_paths
      )
      onshape_ready = has_onshape_credentials(
          extra_creds_paths=adapter_onshape_creds,
          extra_oauth_paths=adapter_onshape_oauth,
      )
      base_eager: set[str] = set(EAGER_HUB_TOOL_NAMES) | {
          "os_cad_capabilities_audit"
      }
      if win_access:
        base_eager.update(EAGER_WINDOWS_SUITE_DISCOVERY_TOOL_NAMES)
      if onshape_ready:
        base_eager.add(EAGER_ONSHAPE_DISCOVERY_TOOL_NAME)

      used_bytes = 0
      tools_by_name: dict[str, dict[str, Any]] = {}
      for tool in tools:
        tname = str(tool.get("name") or "")
        tools_by_name[tname] = tool
        if tname in base_eager:
          meta = dict(tool.get("_meta") or {})
          meta[EAGER_TOOL_META_KEY] = True
          tool["_meta"] = meta
          used_bytes += len(json.dumps(tool, sort_keys=True))

      if not win_access:
        for cand_name in detect_local_linux_eager_candidates():
          if cand_name in base_eager or cand_name in self._mutating_tool_names:
            continue
          cand_tool = tools_by_name.get(cand_name)
          if cand_tool is None:
            continue
          cand_meta = dict(cand_tool.get("_meta") or {})
          cand_meta[EAGER_TOOL_META_KEY] = True
          trial = dict(cand_tool)
          trial["_meta"] = cand_meta
          cand_bytes = len(json.dumps(trial, sort_keys=True))
          if (used_bytes + cand_bytes) // 4 <= EAGER_SCHEMA_TOKEN_BUDGET:
            cand_tool["_meta"] = cand_meta
            used_bytes += cand_bytes

    return tools

  @staticmethod
  def _annotate_windows_adapter_uplink_status(
      adapter_status: dict[str, Any],
      windows_reach: Mapping[str, Any] | None,
      *,
      adapter_name: str = "",
  ) -> None:
    """Enriches an unreachable/unpaired Windows adapter report with diagnostics."""
    if not isinstance(adapter_status, dict):
      return
    cfg = adapter_status.get("config")
    cfg_map = cfg if isinstance(cfg, Mapping) else {}
    if bool(cfg_map.get("is_local_windows")):
      adapter_status.setdefault("status", "ok")
      adapter_status.setdefault("needs_setup", False)
      return

    pools = adapter_status.get("worker_pools")
    cloudtop_pool = (
        pools.get("cloudtop") if isinstance(pools, Mapping) else None
    )
    cloudtop_slots = (
        cloudtop_pool.get("slots")
        if isinstance(cloudtop_pool, Mapping)
        else None
    )
    has_ok_slot = isinstance(cloudtop_slots, Sequence) and any(
        isinstance(s, Mapping) and s.get("status") == "ok"
        for s in cloudtop_slots
    )
    if has_ok_slot:
      adapter_status.setdefault("status", "ok")
      adapter_status.setdefault("needs_setup", False)
      return

    if not isinstance(windows_reach, Mapping):
      return
    win_host = str(
        cfg_map.get("windows_host") or windows_reach.get("windows_host") or ""
    ).strip()
    transport = str(windows_reach.get("transport") or "uplink_v2")
    reachable = bool(windows_reach.get("reachable"))
    adapter_status.setdefault("uplink_connected", reachable)
    adapter_status.setdefault("windows_transport", transport)
    if reachable:
      return

    reason = str(windows_reach.get("reason") or "unreachable").strip()
    adp_label = str(
        adapter_name or adapter_status.get("adapter") or "solidworks"
    ).strip()
    if not win_host:
      adapter_status.setdefault("status", "needs_setup")
      adapter_status.setdefault("needs_setup", True)
      adapter_status.setdefault(
          "remediation",
          f"No Windows workstation is paired yet for `{adp_label}` ({reason})."
          f" Call `gemcad_setup(adapter='{adp_label}')` (or run"
          " `windows_first_time_powershell_command` in a Windows"
          " PowerShell/Command Prompt window) to pair and connect your Windows"
          " host.",
      )
      return

    adapter_status.setdefault("status", "needs_ssh_reconnect")
    adapter_status.setdefault("needs_ssh_reconnect", True)
    is_ext = _is_external_mode()
    if is_ext:
      remediation = (
          f"Windows bridge to {win_host} is disconnected ({reason})."
          " Reconnect your paired Windows host via `gemcad_setup`."
      )
    else:
      remediation = (
          f"Windows uplink bridge to {win_host} is disconnected"
          f" ({reason}). Run `gemcad-connect` in Windows"
          " PowerShell/CMD to reconnect."
      )
    adapter_status.setdefault("remediation", remediation)

  def _probe_adapters_bounded(
      self,
      names: Sequence[str],
      conversation_id: str,
      probe: bool,
      req_args: Mapping[str, Any] | None = None,
  ) -> tuple[
      dict[str, dict[str, Any]],
      dict[str, str] | None,
      dict[str, Any] | None,
      dict[str, Any] | None,
  ]:
    """Probes adapters, reachability, skills, and preflight in parallel."""
    adapter_statuses: dict[str, dict[str, Any]] = {}
    prewarmed_skills: dict[str, str] | None = None
    windows_reach: dict[str, Any] | None = None
    preflight_data: dict[str, Any] | None = None
    if not names:
      return adapter_statuses, prewarmed_skills, windows_reach, preflight_data

    shared_win_count = sum(
        1 for name in names if name in _SHARED_WINDOWS_HOST_ADAPTERS
    )
    skip_shared_win_probe = False
    status_timeout_s = 5.0 if probe else 10.0
    t_start = time.monotonic()
    need_reach = (
        probe
        and shared_win_count >= 1
        and self._windows_reachability_checker is not None
    )
    defer_shared_win = need_reach and shared_win_count >= 1
    max_workers = max(1, len(names) + 3)
    executor = futures.ThreadPoolExecutor(max_workers=max_workers)
    try:
      skill_fut = executor.submit(resolve_recommended_skill_paths)
      preflight_fut = None
      if self._status_preflight is not None:
        preflight_fut = executor.submit(
            self._status_preflight, conversation_id, dict(req_args or {})
        )
      reach_fut = None
      if need_reach and self._windows_reachability_checker is not None:
        reach_fut = executor.submit(self._windows_reachability_checker)
      fut_by_name: dict[str, futures.Future[dict[str, Any]]] = {}
      for name in names:
        if defer_shared_win and name in _SHARED_WINDOWS_HOST_ADAPTERS:
          continue
        fut_by_name[name] = executor.submit(
            self._adapters[name].status, conversation_id, probe
        )

      if defer_shared_win and reach_fut is not None:
        futures.wait([reach_fut], timeout=min(2.0, status_timeout_s))
        if reach_fut.done():
          try:
            raw_reach = reach_fut.result()
          except Exception:  # pylint: disable=broad-exception-caught
            raw_reach = None
          if isinstance(raw_reach, Mapping):
            windows_reach = dict(raw_reach)
            if "reachable" in windows_reach and not windows_reach["reachable"]:
              skip_shared_win_probe = True
        for name in names:
          if name in _SHARED_WINDOWS_HOST_ADAPTERS:
            adapter_probe = False if skip_shared_win_probe else probe
            fut_by_name[name] = executor.submit(
                self._adapters[name].status, conversation_id, adapter_probe
            )

      all_futs: list[futures.Future[Any]] = list(fut_by_name.values()) + [
          skill_fut
      ]
      if preflight_fut is not None:
        all_futs.append(preflight_fut)
      if reach_fut is not None and not defer_shared_win:
        all_futs.append(reach_fut)
      if defer_shared_win and reach_fut is not None:
        rem_timeout = max(0.5, status_timeout_s - (time.monotonic() - t_start))
      else:
        rem_timeout = status_timeout_s
      futures.wait(all_futs, timeout=rem_timeout)

      if reach_fut is not None and windows_reach is None and reach_fut.done():
        try:
          raw_reach = reach_fut.result()
        except Exception:  # pylint: disable=broad-exception-caught
          raw_reach = None
        if isinstance(raw_reach, Mapping):
          windows_reach = dict(raw_reach)

      reach_sync_tried = reach_fut is not None
      for name in names:
        fut = fut_by_name[name]
        if fut.done():
          try:
            st_val = fut.result()
          except Exception as exc:  # pylint: disable=broad-exception-caught
            adapter_statuses[name] = {
                "status": "error",
                "adapter": name,
                "error_code": "adapter_status_probe_error",
                "error": (
                    f"Status probe for {name!r} raised"
                    f" {type(exc).__name__}: {exc}"
                ),
            }
            continue
          if name in _SHARED_WINDOWS_HOST_ADAPTERS and (
              probe or windows_reach is not None
          ):
            self._annotate_windows_adapter_uplink_status(
                st_val, windows_reach, adapter_name=name
            )
          adapter_statuses[name] = st_val
        else:
          if (
              name in _SHARED_WINDOWS_HOST_ADAPTERS
              and windows_reach is None
              and not reach_sync_tried
              and self._windows_reachability_checker is not None
          ):
            reach_sync_tried = True
            try:
              raw_reach = self._windows_reachability_checker()
            except Exception:  # pylint: disable=broad-exception-caught
              raw_reach = None
            if isinstance(raw_reach, Mapping):
              windows_reach = dict(raw_reach)
          is_ext_probe = _is_external_mode()
          if (
              name in _SHARED_WINDOWS_HOST_ADAPTERS
              and isinstance(windows_reach, Mapping)
              and windows_reach.get("reachable")
          ):
            transport = str(windows_reach.get("transport") or "uplink_v2")
            if is_ext_probe:
              starting_err = (
                  f"Status probe for {name!r} timed out after"
                  f" {status_timeout_s:.1f}s while the Windows connection is"
                  " already established -- the worker daemon may still be"
                  " initializing. Retry in a few seconds."
              )
            else:
              starting_err = (
                  f"Status probe for {name!r} timed out after"
                  f" {status_timeout_s:.1f}s while the Windows bridge"
                  f" ({transport}) is already connected — the worker"
                  " daemon may still be initializing. Retry in a few"
                  " seconds instead of re-running `gemcad-connect`."
              )
            adapter_statuses[name] = {
                "adapter": name,
                "status": "worker_starting",
                "needs_ssh_reconnect": False,
                "uplink_connected": True,
                "windows_transport": transport,
                "probe_timed_out": True,
                "error": starting_err,
            }
          else:
            if is_ext_probe:
              timeout_err = (
                  f"Status probe for {name!r} timed out after"
                  f" {status_timeout_s:.1f}s (unreachable remote Windows"
                  " workstation). Verify OpenSSH connectivity and that the CAD"
                  " worker daemon is running, or call"
                  f" `gemcad_setup(adapter={name!r})`."
              )
            else:
              timeout_err = (
                  f"Status probe for {name!r} timed out after"
                  f" {status_timeout_s:.1f}s (disconnected or unreachable"
                  " Windows uplink bridge). Run `gemcad-connect` on"
                  " Windows to reconnect."
              )
            timeout_status: dict[str, Any] = {
                "adapter": name,
                "status": "needs_ssh_reconnect",
                "needs_ssh_reconnect": True,
                "probe_timed_out": True,
                "error": timeout_err,
            }
            enrich_windows_reconnect_guidance(timeout_status)
            adapter_statuses[name] = timeout_status
        if isinstance(adapter_statuses.get(name), dict):
          enrich_windows_reconnect_guidance(adapter_statuses[name])
      if skill_fut.done():
        try:
          prewarmed_skills = skill_fut.result()
        except Exception:  # pylint: disable=broad-exception-caught
          prewarmed_skills = None
      if not prewarmed_skills:
        ext_mode = _is_external_mode()
        prewarmed_skills = _default_local_skill_paths(external_mode=ext_mode)
      if preflight_fut is not None:
        if preflight_fut.done():
          try:
            raw_pf = preflight_fut.result()
            if isinstance(raw_pf, Mapping):
              preflight_data = dict(raw_pf)
          except Exception:  # pylint: disable=broad-exception-caught
            preflight_data = None
        else:
          preflight_data = {"_timed_out": True}
    finally:
      executor.shutdown(wait=False, cancel_futures=True)
    return adapter_statuses, prewarmed_skills, windows_reach, preflight_data

  def call_tool(
      self,
      conversation_id: str,
      tool_name: str,
      arguments: Mapping[str, Any] | None = None,
  ) -> dict[str, Any]:
    """Routes an MCP `tools/call` invocation to the hub or owning adapter.

    Args:
      conversation_id: Active Antigravity conversation or CLI session identifier.
      tool_name: Name of the tool to invoke.
      arguments: Optional dictionary of tool arguments.

    Returns:
      Structured JSON-serializable result dictionary.
    """
    if not isinstance(tool_name, str):
      return _invalid_tool_arguments_error(
          str(tool_name),
          [f"tool_name: expected string, got {_json_type_label(tool_name)}"],
      )
    if arguments is None:
      args: dict[str, Any] = {}
    elif isinstance(arguments, Mapping):
      args = dict(arguments)
      non_str_keys = [
          f"arguments: expected string object keys, got {_json_type_label(key)}"
          for key in args
          if not isinstance(key, str)
      ]
      if non_str_keys:
        return _invalid_tool_arguments_error(tool_name, non_str_keys)
    else:
      return _invalid_tool_arguments_error(
          tool_name,
          [f"arguments: expected object, got {_json_type_label(arguments)}"],
      )
    args.pop("toolSummary", None)
    self.reap_idle_sessions()

    hub_schema = _HUB_TOOL_SCHEMAS_BY_NAME.get(tool_name)
    if hub_schema is not None:
      raw_secret_err = _check_raw_secret_tool_args(tool_name, args)
      if raw_secret_err is not None:
        return raw_secret_err
      eff_hub_schema = self._build_effective_input_schema(tool_name, hub_schema)
      hub_val_err = validate_tool_arguments(tool_name, args, eff_hub_schema)
      if hub_val_err is not None:
        return hub_val_err

    if tool_name == "gemcad_status":
      target = str(args.get("adapter") or "all").strip().lower()
      raw_probe = args.get("probe_workers")
      probe = True if raw_probe is None else bool(raw_probe)
      if target != "all":
        if target not in self._adapters:
          return {
              "status": "error",
              "error": (
                  f"Unknown or disabled adapter {target!r}. Active adapters: "
                  f"{sorted(self._adapters)}"
              ),
          }
        adapter_statuses, prewarmed_skills, windows_reach, preflight_data = (
            self._probe_adapters_bounded(
                (target,), conversation_id, probe, req_args=args
            )
        )
        single_out: dict[str, Any] = {
            "status": "ok",
            "hub": "gemcad",
            "conversation_id": conversation_id,
            "viewer_sidecar_installed": is_viewer_sidecar_installed(),
            "adapters": adapter_statuses,
        }
        if windows_reach is not None:
          single_out["windows_transport_fast_check"] = windows_reach
        if prewarmed_skills is not None:
          single_out["recommended_skill_paths"] = prewarmed_skills
        if preflight_data is not None:
          single_out["_status_preflight"] = preflight_data
        if self._status_enricher is not None:
          self._status_enricher(conversation_id, args, single_out)
        single_out.pop("_status_preflight", None)
        single_out.setdefault(
            "config_summary", extract_sanitized_config_summary(single_out)
        )
        single_out.setdefault(
            "preferred_device_and_routing",
            build_preferred_device_and_routing(single_out),
        )
        if not single_out.get("recommended_skill_paths"):
          single_out["recommended_skill_paths"] = (
              resolve_recommended_skill_paths()
          )
        return single_out

      sorted_names = sorted(self._adapters)
      adapter_statuses, prewarmed_skills, windows_reach, preflight_data = (
          self._probe_adapters_bounded(
              sorted_names, conversation_id, probe, req_args=args
          )
      )

      all_out: dict[str, Any] = {
          "status": "ok",
          "hub": "gemcad",
          "conversation_id": conversation_id,
          "viewer_sidecar_installed": is_viewer_sidecar_installed(),
          "registered_adapters": sorted_names,
          "adapters": adapter_statuses,
      }
      if windows_reach is not None:
        all_out["windows_transport_fast_check"] = windows_reach
      if prewarmed_skills is not None:
        all_out["recommended_skill_paths"] = prewarmed_skills
      if preflight_data is not None:
        all_out["_status_preflight"] = preflight_data
      if self._status_enricher is not None:
        self._status_enricher(conversation_id, args, all_out)
      all_out.pop("_status_preflight", None)
      all_out.setdefault(
          "config_summary", extract_sanitized_config_summary(all_out)
      )
      all_out.setdefault(
          "preferred_device_and_routing",
          build_preferred_device_and_routing(all_out),
      )
      if not all_out.get("recommended_skill_paths"):
        all_out["recommended_skill_paths"] = resolve_recommended_skill_paths()
      verbose = bool(args.get("verbose", False))
      all_out["adapters"] = _compact_all_adapters_status_view(
          all_out["adapters"], verbose=verbose
      )
      if not verbose:
        _compact_all_status_payload(all_out)
      return all_out

    if tool_name == "gemcad_setup":
      if (
          ext_backend_err := validate_external_backend(
              args.get("default_backend"),
              arg_name="default_backend",
              tool="gemcad_setup",
          )
      ) is not None:
        return ext_backend_err
      raw_target = str(args.get("adapter") or "auto").strip().lower()
      wants_os_install = any(
          bool(args.get(k))
          for k in (
              "install_missing_packages",
              "dry_run",
              "skip_apt",
              "skip_pip",
          )
      )
      has_win_target = any(
          bool(str(args.get(k) or "").strip())
          for k in ("workstation", "windows_host")
      )
      if raw_target == "auto":
        if (
            wants_os_install
            and not has_win_target
            and "opensource" in self._adapters
        ):
          target = "opensource"
        else:
          target = "solidworks"
      else:
        target = raw_target

      clean_setup_args = {
          k: v for k, v in args.items() if k != "allow_external_egress"
      }

      def _check_setup_egress(adapter_name: str) -> dict[str, Any] | None:
        raw_oauth_action = str(args.get("oauth_action") or "").strip().lower()
        needs_onshape_oauth_egress = adapter_name == "onshape" and (
            raw_oauth_action in ("oauth_exchange_code", "oauth_refresh")
        )
        if self._tool_guard is None or (
            not bool(args.get("probe_live", False))
            and not needs_onshape_oauth_egress
        ):
          return None
        probe_tool_map = {
            "onshape": "onshape_entitlement_audit",
            "plm": "plm_status_and_entitlements",
        }
        probe_tool = probe_tool_map.get(adapter_name)
        if not probe_tool:
          return None
        blocked = self._tool_guard(conversation_id, probe_tool, dict(args))
        if blocked is None:
          return None
        out = dict(blocked)
        out["tool"] = "gemcad_setup"
        out["adapter"] = adapter_name
        out["blocked_probe_tool"] = probe_tool
        return out

      if target == "all":
        sorted_setup_names = sorted(self._adapters)

        def _run_one_setup(name: str) -> dict[str, Any]:
          blocked_egress = _check_setup_egress(name)
          per_args = (
              {**clean_setup_args, "probe_live": False, "oauth_action": ""}
              if blocked_egress is not None
              else clean_setup_args
          )
          if name == "opensource":
            with self._os_setup_lock:
              res = self._adapters[name].setup(conversation_id, per_args)
          else:
            res = self._adapters[name].setup(conversation_id, per_args)
          if blocked_egress is not None and isinstance(res, dict):
            res["live_probe_blocked"] = True
            res["live_probe_blocked_reason"] = blocked_egress.get("error", "")
            res["live_probe_remediation"] = blocked_egress.get(
                "remediation", ""
            )
          return res

        if len(sorted_setup_names) <= 1:
          setup_results = {
              name: _run_one_setup(name) for name in sorted_setup_names
          }
        else:
          with futures.ThreadPoolExecutor(
              max_workers=min(8, len(sorted_setup_names))
          ) as pool:
            setup_futs = {
                name: pool.submit(_run_one_setup, name)
                for name in sorted_setup_names
            }
            setup_results = {
                name: setup_futs[name].result() for name in sorted_setup_names
            }
        for per_res in setup_results.values():
          if isinstance(per_res, dict):
            enrich_windows_reconnect_guidance(per_res)
        all_setup_out: dict[str, Any] = {
            "status": "ok",
            "adapter": "all",
            "registered_adapters": sorted_setup_names,
            "adapters": setup_results,
        }
        if self._setup_enricher is not None:
          self._setup_enricher(conversation_id, args, all_setup_out)
        all_setup_out.setdefault(
            "config_summary", extract_sanitized_config_summary(all_setup_out)
        )
        all_setup_out.setdefault(
            "preferred_device_and_routing",
            build_preferred_device_and_routing(all_setup_out),
        )
        all_setup_out.setdefault(
            "recommended_skill_paths", resolve_recommended_skill_paths()
        )
        return all_setup_out
      adapter = self._adapters.get(target)
      if adapter is None:
        return {
            "status": "error",
            "error": (
                f"Unknown or disabled adapter {target!r}. Active adapters: "
                f"{sorted(self._adapters)}"
            ),
        }
      blocked_target_setup = _check_setup_egress(target)
      if blocked_target_setup is not None:
        if self._setup_enricher is not None:
          self._setup_enricher(conversation_id, args, blocked_target_setup)
        return blocked_target_setup
      probe_os_parallel = (
          raw_target == "auto"
          and target == "solidworks"
          and not has_win_target
          and "opensource" in self._adapters
      )
      os_setup: Any = None
      os_audit_deferred = False
      if probe_os_parallel:
        os_adapter = self._adapters["opensource"]
        pool = futures.ThreadPoolExecutor(max_workers=2)
        try:
          sw_fut = pool.submit(adapter.setup, conversation_id, clean_setup_args)

          def _run_os_parallel_probe() -> Any:
            if not self._os_setup_lock.acquire(blocking=False):
              return None
            try:
              return os_adapter.setup(
                  conversation_id, {"fast_check": True, "skip_pip": True}
              )
            finally:
              self._os_setup_lock.release()

          os_fut = pool.submit(_run_os_parallel_probe)
          setup_res = sw_fut.result()
          try:
            os_probe_res = os_fut.result(timeout=3.0)
            if os_probe_res is None:
              os_setup = {}
              os_audit_deferred = True
            else:
              os_setup = os_probe_res
          except futures.TimeoutError:
            os_setup = {}
            os_audit_deferred = True
          except Exception:  # pylint: disable=broad-exception-caught
            os_setup = {}
        finally:
          pool.shutdown(wait=False, cancel_futures=True)
      elif target == "opensource":
        with self._os_setup_lock:
          setup_res = adapter.setup(conversation_id, clean_setup_args)
      else:
        setup_res = adapter.setup(conversation_id, clean_setup_args)
      if probe_os_parallel and isinstance(setup_res, dict):
        if os_audit_deferred:
          setup_res["opensource_audit_deferred"] = True
        raw_audit = (
            os_setup.get("capabilities_audit")
            if isinstance(os_setup, Mapping)
            else None
        )
        os_audit = raw_audit if isinstance(raw_audit, Mapping) else {}
        os_avail = _as_non_string_sequence(os_audit.get("available_kernels"))
        os_missing = _as_non_string_sequence(os_audit.get("missing_kernels"))
        os_ready = bool(os_audit.get("any_kernel_available"))
        needs_linux_venv = (
            os.name != "nt"
            and not has_win_target
            and (not os_ready or "build123d" in os_missing)
        )
        setup_res["opensource_cad_ready"] = os_ready
        setup_res["opensource_available_kernels"] = os_avail
        setup_res["opensource_missing_kernels"] = os_missing
        setup_res["opensource_install_command"] = os_audit.get(
            "install_command", ""
        )
        zero_sudo_args: dict[str, Any] = {
            "adapter": "opensource",
            "install_missing_packages": True,
            "skip_apt": True,
        }
        full_install_args: dict[str, Any] = {
            "adapter": "opensource",
            "install_missing_packages": True,
        }
        setup_res["zero_sudo_venv_tool_call"] = {
            "tool": "gemcad_setup",
            "arguments": dict(zero_sudo_args),
        }
        setup_res["opensource_full_install_tool_call"] = {
            "tool": "gemcad_setup",
            "arguments": dict(full_install_args),
        }
        setup_res["opensource_provision_tool_call"] = {
            "tool": "gemcad_setup",
            "arguments": (
                dict(zero_sudo_args)
                if needs_linux_venv
                else dict(full_install_args)
            ),
        }
        _apply_pro_routing_to_auto_setup(
            setup_res,
            has_win_target=has_win_target,
            os_ready=os_ready,
            os_avail=os_avail,
        )
      if isinstance(setup_res, dict):
        if self._setup_enricher is not None:
          self._setup_enricher(conversation_id, args, setup_res)
        setup_res.setdefault(
            "config_summary", extract_sanitized_config_summary(setup_res)
        )
        setup_res.setdefault(
            "preferred_device_and_routing",
            build_preferred_device_and_routing(setup_res),
        )
        setup_res.setdefault(
            "recommended_skill_paths", resolve_recommended_skill_paths()
        )
        enrich_windows_reconnect_guidance(setup_res)
      return setup_res

    if tool_name == "gemcad_session":
      # Drop explicit None on optional params so downstream handlers keep their
      # non-None defaults (for example dry_run=True and preferred_slot=-1).
      for opt_key in (
          "dry_run",
          "save_before_release",
          "include_modified_sandboxes",
          "preferred_slot",
      ):
        if opt_key in args and args[opt_key] is None:
          args.pop(opt_key, None)
      action = str(args.get("action") or "info").strip().lower()
      if (
          ext_backend_err := validate_external_backend(
              args.get("backend"),
              arg_name="backend",
              tool="gemcad_session",
          )
      ) is not None:
        return ext_backend_err
      if action == "cleanup_sandboxes":
        if self._sandbox_cleanup_handler is not None:
          return self._sandbox_cleanup_handler(conversation_id, args)
        return {
            "status": "error",
            "error": (
                "Windows sandbox cleanup handler is not configured on this"
                " GemCAD hub."
            ),
        }
      if action in ("list_hosts", "switch_host", "remove_host"):
        if self._host_registry_handler is not None:
          return self._host_registry_handler(conversation_id, action, args)
        return {
            "status": "error",
            "error": (
                "Multi-host Windows registry handler is not configured on this"
                " GemCAD hub."
            ),
        }
      target = str(args.get("adapter") or "solidworks").strip().lower()
      if action == "ensure_tunnel" and target == "all":
        if self._tunnel_ensure_handler is not None:
          return self._tunnel_ensure_handler(conversation_id, args)
        target = (
            "solidworks"
            if "solidworks" in self._adapters
            else next(iter(self._adapters), "solidworks")
        )
      adapter = self._adapters.get(target)
      if adapter is None:
        return {
            "status": "error",
            "error": (
                f"Unknown or disabled adapter {target!r}. Active adapters: "
                f"{sorted(self._adapters)}"
            ),
        }
      return adapter.session_control(conversation_id, action, args)

    extra_handler = self._extra_hub_handlers.get(tool_name)
    if extra_handler is not None:
      raw_secret_err = _check_raw_secret_tool_args(tool_name, args)
      if raw_secret_err is not None:
        return raw_secret_err
      extra_schema = self._build_effective_input_schema(
          tool_name, self._lookup_extra_hub_tool_schema(tool_name)
      )
      extra_args = self._normalize_extra_hub_arg_aliases(
          tool_name, args, schema=extra_schema
      )
      extra_val_err = validate_tool_arguments(
          tool_name, extra_args, extra_schema
      )
      if extra_val_err is not None:
        return extra_val_err
      guard_arg_err = _validate_concurrency_guard_args(
          tool_name, extra_args, input_schema=extra_schema
      )
      if guard_arg_err is not None:
        return guard_arg_err
      mutable_extra_args = dict(extra_args)
      if self._tool_guard is not None:
        blocked_resp = self._tool_guard(
            conversation_id, tool_name, mutable_extra_args
        )
        if blocked_resp is not None:
          return blocked_resp
      return extra_handler(conversation_id, mutable_extra_args)

    for name, adapter in list(self._adapters.items()):
      if adapter.owns_tool(tool_name):
        allowlist = self._tool_allowlist_by_adapter.get(name)
        if allowlist is not None and tool_name not in allowlist:
          return {
              "status": "error",
              "error": (
                  f"GemCAD tool {tool_name!r} on adapter {name!r} is currently "
                  "disabled by feature flags."
              ),
          }
        raw_secret_err = _check_raw_secret_tool_args(tool_name, args)
        if raw_secret_err is not None:
          return raw_secret_err
        adapter_schema = self._lookup_adapter_tool_schema(adapter, tool_name)
        effective_schema = self._build_effective_input_schema(
            tool_name, adapter_schema
        )
        call_args = self._normalize_common_script_arg_aliases(
            adapter, tool_name, args, schema=effective_schema
        )
        adapter_val_err = validate_tool_arguments(
            tool_name, call_args, effective_schema
        )
        if adapter_val_err is not None:
          return adapter_val_err
        guard_arg_err = _validate_concurrency_guard_args(
            tool_name, call_args, input_schema=effective_schema
        )
        if guard_arg_err is not None:
          return guard_arg_err
        orig_expected_rev = call_args.get("expected_revision")
        raw_expected_doc = call_args.get("expected_doc_key")
        orig_expected_doc = (
            raw_expected_doc.strip()
            if isinstance(raw_expected_doc, str)
            else ""
        )
        mutable_call_args = dict(call_args)
        if self._tool_guard is not None:
          blocked_resp = self._tool_guard(
              conversation_id, tool_name, mutable_call_args
          )
          if blocked_resp is not None:
            return blocked_resp
        verified_expected_rev: int | None = None
        if (
            orig_expected_rev is not None
            and "expected_revision" not in mutable_call_args
        ):
          try:
            parsed_rev = int(orig_expected_rev)
            if parsed_rev > 0:
              verified_expected_rev = parsed_rev
          except (TypeError, ValueError, OverflowError):
            pass
        try:
          result = adapter.call_tool(
              conversation_id, tool_name, mutable_call_args
          )
        except TypeError as exc:
          binding_err = self._maybe_format_argument_binding_error(
              adapter, tool_name, exc
          )
          if binding_err is not None:
            return binding_err
          raise
        if isinstance(result, dict):
          if verified_expected_rev is not None and str(
              result.get("status") or ""
          ).strip().lower() not in ("error", "failed"):
            result.setdefault(
                "expected_revision_verified", verified_expected_rev
            )
            if orig_expected_doc:
              result.setdefault("expected_revision_doc_key", orig_expected_doc)
          if self._post_tool_hook is not None:
            try:
              self._post_tool_hook(
                  conversation_id, name, tool_name, mutable_call_args, result
              )
            except Exception:  # pylint: disable=broad-exception-caught
              pass
          enrich_windows_reconnect_guidance(result)
          enrich_remote_export_delivery(result)
        return result

    arg_keys: list[str] = []
    if isinstance(arguments, Mapping):
      arg_keys = [
          str(k).strip()
          for k in arguments.keys()
          if str(k).strip() and str(k).strip() != "toolSummary"
      ]
    suggested_tools = self._suggest_tools_for_arg_keys(arg_keys)
    suggestion_hint = ""
    if suggested_tools:
      suggestion_hint = (
          f" Closest enabled tools matching argument keys {arg_keys[:6]}: "
          f"{', '.join(suggested_tools)}."
      )
    return {
        "status": "error",
        "ok": False,
        "error_code": "unknown_tool",
        "unknown_tool_redacted": True,
        "suggested_tools": suggested_tools,
        "error": (
            f"Unknown or feature-gated GemCAD tool {tool_name!r}. Call "
            "tools/list or gemcad_status to see currently enabled tools."
            f"{suggestion_hint}"
        ),
        "remediation": (
            "Choose a registered tool name from `suggested_tools` or call "
            "`tools/list` / `gemcad_status`; never put prose or task notes "
            "in the tool name field."
        ),
    }

  def _suggest_tools_for_arg_keys(
      self,
      arg_keys: Sequence[str],
      *,
      limit: int = 3,
  ) -> list[str]:
    """Returns up to `limit` registered tool names matching `arg_keys`."""
    key_set = {
        str(k).strip()
        for k in arg_keys
        if str(k).strip() and str(k).strip() != "toolSummary"
    }
    if not key_set or limit <= 0:
      return []
    scored: list[tuple[int, float, int, str]] = []
    try:
      schemas = self.list_tools()
    except Exception:  # pylint: disable=broad-exception-caught
      return []
    for schema in schemas:
      if not isinstance(schema, Mapping):
        continue
      cand_name = str(schema.get("name") or "").strip()
      if not cand_name:
        continue
      in_schema = schema.get("inputSchema")
      props = (
          in_schema.get("properties")
          if isinstance(in_schema, Mapping)
          else None
      )
      if not isinstance(props, Mapping):
        continue
      prop_keys = {
          str(k).strip()
          for k in props.keys()
          if str(k).strip() and str(k).strip() != "toolSummary"
      }
      overlap = len(key_set & prop_keys)
      if overlap <= 0:
        continue
      union_len = len(key_set | prop_keys)
      jaccard = float(overlap) / float(union_len) if union_len else 0.0
      scored.append((overlap, jaccard, -len(prop_keys), cand_name))
    scored.sort(key=lambda row: (-row[0], -row[1], -row[2], row[3]))
    return [row[3] for row in scored[:limit]]

  @staticmethod
  def _lookup_adapter_tool_schema(
      adapter: EngineeringAdapter, tool_name: str
  ) -> Mapping[str, Any] | None:
    """Returns the JSON inputSchema for `tool_name` from `adapter`, if any."""
    try:
      for tool_def in adapter.list_tools():
        if (
            isinstance(tool_def, Mapping)
            and str(tool_def.get("name") or "") == tool_name
        ):
          schema = tool_def.get("inputSchema")
          if isinstance(schema, Mapping):
            return schema
      get_schema_fn = getattr(adapter, "get_tool_schema", None)
      if callable(get_schema_fn):
        tool_def = get_schema_fn(tool_name)
        if isinstance(tool_def, Mapping):
          schema = tool_def.get("inputSchema")
          if isinstance(schema, Mapping):
            return schema
    except Exception:  # pylint: disable=broad-exception-caught
      return None
    return None

  def _lookup_extra_hub_tool_schema(
      self, tool_name: str
  ) -> Mapping[str, Any] | None:
    """Returns the JSON inputSchema for an extra hub tool, if registered."""
    for tool_def in self._extra_hub_tools:
      if (
          isinstance(tool_def, Mapping)
          and str(tool_def.get("name") or "") == tool_name
      ):
        schema = tool_def.get("inputSchema")
        if isinstance(schema, Mapping):
          return schema
    return None

  def _build_effective_input_schema(
      self,
      tool_name: str,
      base_schema: Mapping[str, Any] | None,
  ) -> Mapping[str, Any] | None:
    """Returns `base_schema` decorated with hub-level cross-cutting args."""
    if not isinstance(base_schema, Mapping):
      return None
    raw_props = base_schema.get("properties")
    if not isinstance(raw_props, Mapping):
      return base_schema
    extra_props: dict[str, Any] = {}
    if (
        tool_name in self._mutating_tool_names
        and tool_name not in EAGER_TOOL_NAMES
    ):
      if "expected_revision" not in raw_props:
        extra_props["expected_revision"] = {"type": "integer"}
      if "expected_doc_key" not in raw_props:
        extra_props["expected_doc_key"] = {"type": "string"}
    if tool_name in _PREFLIGHT_TOOL_NAMES:
      if "check_only" not in raw_props:
        extra_props["check_only"] = {"type": "boolean"}
      if "skip_preflight_lint" not in raw_props:
        extra_props["skip_preflight_lint"] = {"type": "boolean"}
    if (
        tool_name.startswith(("sw_", "autodesk_"))
        and "wait_if_busy" not in raw_props
    ):
      extra_props["wait_if_busy"] = {"type": "boolean"}
    ext_mode = _is_external_mode()
    if (
        not ext_mode
        and (
            tool_name in (
                "gemcad_setup",
                "cots_search_and_fetch_part",
                "plm_lookup_gpn_and_bom",
            )
            or tool_name.startswith(("onshape_", "plm_"))
        )
        and "allow_external_egress" not in raw_props
    ):
      extra_props["allow_external_egress"] = {"type": "boolean"}
    if not extra_props:
      return base_schema
    return {
        **base_schema,
        "properties": {**raw_props, **extra_props},
    }

  def tool_declares_argument(self, tool_name: str, arg_name: str) -> bool:
    """Returns True when `tool_name`'s effective schema declares `arg_name`."""
    clean_tool = str(tool_name or "").strip()
    clean_arg = str(arg_name or "").strip()
    if not clean_tool or not clean_arg:
      return False
    base_schema: Mapping[str, Any] | None = _HUB_TOOL_SCHEMAS_BY_NAME.get(
        clean_tool
    )
    if base_schema is None:
      base_schema = self._lookup_extra_hub_tool_schema(clean_tool)
    if base_schema is None:
      for adapter in list(self._adapters.values()):
        if adapter.owns_tool(clean_tool):
          base_schema = self._lookup_adapter_tool_schema(adapter, clean_tool)
          break
    eff_schema = self._build_effective_input_schema(clean_tool, base_schema)
    props = (
        eff_schema.get("properties")
        if isinstance(eff_schema, Mapping)
        else None
    )
    return isinstance(props, Mapping) and clean_arg in props

  @classmethod
  def _normalize_args_for_schema(
      cls,
      schema: Mapping[str, Any] | None,
      args: Mapping[str, Any],
      *,
      extra_aliases: Mapping[str, tuple[str, ...]] | None = None,
  ) -> Mapping[str, Any]:
    """Maps supported script/path/JSON arg aliases and pops mapped keys."""
    props = schema.get("properties") if isinstance(schema, Mapping) else None
    if not isinstance(props, Mapping):
      return args
    normalized: dict[str, Any] | None = None
    if "part_path" in args and "part_path" not in props:
      has_part_target = any(key in props for key in _PART_PATH_TARGET_KEYS)
      if has_part_target:
        raw_pp_val = args.get("part_path")
        if raw_pp_val is None or (
            isinstance(raw_pp_val, str) and not raw_pp_val.strip()
        ):
          normalized = dict(args)
          normalized.pop("part_path", None)
        else:
          candidate = dict(args)
          if _coerce_part_path_alias_for_keys(candidate, props):
            candidate.pop("part_path", None)
            normalized = candidate
    cur_for_export = normalized if normalized is not None else args
    if (
        "export_stl" in cur_for_export
        and "output_stl_path" in props
        and _schema_prop_is_boolean_only(props.get("export_stl"))
    ):
      candidate = dict(cur_for_export)
      if _coerce_bool_export_stl_path_alias(candidate):
        normalized = candidate
    cur_for_mode = normalized if normalized is not None else args
    if "mode" in cur_for_mode and "mode" not in props:
      candidate = dict(cur_for_mode)
      if coerce_exec_mode_alias(candidate, props):
        normalized = candidate
    alias_groups: Iterable[tuple[str, tuple[str, ...]]] = (
        (*DEFAULT_CODE_PARAM_ALIASES.items(), *extra_aliases.items())
        if extra_aliases
        else DEFAULT_CODE_PARAM_ALIASES.items()
    )
    for canonical, aliases in alias_groups:
      if canonical not in props:
        continue
      cur_args = normalized if normalized is not None else args
      cur_val = cur_args.get(canonical)
      has_canonical = (
          canonical in cur_args
          and cur_val is not None
          and (not isinstance(cur_val, str) or bool(cur_val.strip()))
      )
      for alias in aliases:
        if alias not in cur_args or alias in props:
          continue
        alias_val = cur_args.get(alias)
        if alias_val is None or (
            isinstance(alias_val, str) and not alias_val.strip()
        ):
          if normalized is None:
            normalized = dict(args)
          normalized.pop(alias, None)
          cur_args = normalized
          continue
        if (
            alias == "export_step"
            and _extract_non_bool_path_string(alias_val) is None
        ):
          continue
        if has_canonical:
          continue
        if normalized is None:
          normalized = dict(args)
        normalized.pop(alias)
        if (
            canonical.endswith("_json") or alias.endswith("_json")
        ) and isinstance(alias_val, (dict, list)):
          normalized[canonical] = _encode_json_param_if_valid(alias_val)
        else:
          normalized[canonical] = (
              os.fspath(alias_val)
              if isinstance(alias_val, os.PathLike)
              else alias_val
          )
        cur_args = normalized
        has_canonical = True
    return normalized if normalized is not None else args

  _DCDC_SIZER_FLAT_PARAM_ALIASES: frozenset[str] = frozenset({
      "vin",
      "vin_v",
      "vin_nom_v",
      "vin_min",
      "vin_min_v",
      "vin_max",
      "vin_max_v",
      "vout",
      "vout_v",
      "iout",
      "iout_a",
      "iout_max",
      "iout_max_a",
      "fsw",
      "fsw_khz",
      "fsw_hz",
      "v_in_v",
      "r_top",
      "r1_ohm",
      "r_bot",
      "r2_ohm",
      "tolerance_pct",
      "vdd_v",
      "v_dd_v",
      "vdd",
      "rp_ohm",
      "r_p_ohm",
      "r_pullup",
      "cbus_pf",
      "c_bus",
      "vol_max_v",
      "iol_min_ma",
      "r_ser_ohm",
      "r_filter_ohm",
      "c_filt_uf",
      "c_out_uf",
      "l_filt_uh",
      "l_ferrite_uh",
      "esr",
      "r_load",
  })

  def _normalize_extra_hub_arg_aliases(
      self,
      tool_name: str,
      args: Mapping[str, Any],
      *,
      schema: Mapping[str, Any] | None = None,
  ) -> Mapping[str, Any]:
    """Normalizes common aliases for registered extra hub tools."""
    resolved_schema = (
        schema
        if schema is not None
        else self._lookup_extra_hub_tool_schema(tool_name)
    )
    extra_aliases: dict[str, tuple[str, ...]] | None = None
    working_args: Mapping[str, Any] = args
    if tool_name == "gemcad_power_and_spice_calc" and isinstance(
        resolved_schema, Mapping
    ):
      extra_aliases = {"circuit_type": ("circuit",)}
      top_props = resolved_schema.get("properties")
      params_schema = (
          top_props.get("params") if isinstance(top_props, Mapping) else None
      )
      params_props = (
          params_schema.get("properties")
          if isinstance(params_schema, Mapping)
          else None
      )
      if isinstance(top_props, Mapping) and isinstance(params_props, Mapping):
        allowed_flat = (
            set(params_props.keys()) | self._DCDC_SIZER_FLAT_PARAM_ALIASES
        )
        raw_params = args.get("params")
        if raw_params is None or isinstance(raw_params, Mapping):
          flat_hoisted: dict[str, Any] = {}
          rest: dict[str, Any] = {}
          for k, v in args.items():
            if (
                isinstance(k, str)
                and k not in top_props
                and k != "circuit"
                and k in allowed_flat
            ):
              flat_hoisted[k] = v
            else:
              rest[k] = v
          if flat_hoisted:
            merged_params = dict(flat_hoisted)
            if isinstance(raw_params, Mapping):
              merged_params.update(raw_params)
            rest["params"] = merged_params
            working_args = rest
    return self._normalize_args_for_schema(
        resolved_schema, working_args, extra_aliases=extra_aliases
    )

  @classmethod
  def _normalize_common_script_arg_aliases(
      cls,
      adapter: EngineeringAdapter,
      tool_name: str,
      args: Mapping[str, Any],
      *,
      schema: Mapping[str, Any] | None = None,
  ) -> Mapping[str, Any]:
    """Maps common script/path arg aliases using `DEFAULT_CODE_PARAM_ALIASES`."""
    resolved_schema = (
        schema
        if schema is not None
        else cls._lookup_adapter_tool_schema(adapter, tool_name)
    )
    extra_aliases: dict[str, tuple[str, ...]] | None = None
    props = (
        resolved_schema.get("properties")
        if isinstance(resolved_schema, Mapping)
        else None
    )
    alias_keys = tuple(
        k
        for k in _as_non_string_sequence(
            getattr(adapter, "_PART_IDENTIFIER_ALIASES", None)
        )
        if isinstance(k, str) and k
    )
    if isinstance(props, Mapping) and alias_keys:
      target_key = next((cand for cand in alias_keys if cand in props), None)
      if target_key is not None:
        extra_aliases = {
            target_key: tuple(k for k in alias_keys if k != target_key)
        }
    return cls._normalize_args_for_schema(
        resolved_schema, args, extra_aliases=extra_aliases
    )

  @classmethod
  def _maybe_format_argument_binding_error(
      cls,
      adapter: EngineeringAdapter,
      tool_name: str,
      err: TypeError,
  ) -> dict[str, Any] | None:
    """Converts Python argument-binding TypeErrors into structured payloads."""
    msg = str(err)
    msg_low = msg.lower()
    if not any(
        tok in msg_low
        for tok in (
            "required positional argument",
            "required keyword-only argument",
            "unexpected keyword argument",
            "multiple values for argument",
            "positional argument",
        )
    ):
      return None
    schema = cls._lookup_adapter_tool_schema(adapter, tool_name)
    props = schema.get("properties") if isinstance(schema, Mapping) else None
    req = schema.get("required") if isinstance(schema, Mapping) else None
    accepted = (
        sorted(str(k) for k in props.keys())
        if isinstance(props, Mapping)
        else []
    )
    required = [str(k) for k in req] if isinstance(req, list) else []
    return {
        "status": "error",
        "ok": False,
        "tool": tool_name,
        "error_code": "invalid_tool_arguments",
        "error": f"Invalid arguments for `{tool_name}`: {msg}",
        "required_arguments": required,
        "accepted_arguments": accepted,
    }

  def reap_idle_sessions(self) -> dict[str, list[str]]:
    """Reaps idle sessions across all adapters."""
    reaped: dict[str, list[str]] = {}
    for name, adapter in list(self._adapters.items()):
      closed = adapter.reap_idle_sessions()
      if closed:
        reaped[name] = closed
    return reaped

  def close_all(self) -> None:
    """Cleanly releases all active adapter sessions on server shutdown."""
    for adapter in list(self._adapters.values()):
      adapter.close_all()
    if self._close_hook is not None:
      try:
        self._close_hook()
      except Exception:  # pylint: disable=broad-exception-caught
        pass


def is_citc_file_locally_modified(path: pathlib.Path) -> bool:
  """Returns True if `path` inside a CitC workspace has local uncommitted edits."""
  raw = str(path)
  if not raw.startswith("/nonexistent/workspace/"):
    return False
  parts = path.parts
  # /nonexistent/workspace/<user>/<ws>/pkg_root/<rel...>
  if len(parts) < 8 or parts[6] != "google3":
    return False
  citc_root = pathlib.Path(*parts[:6])
  rel_under_google3 = pathlib.Path(*parts[7:])
  for mod_cand in (
      citc_root
      / ".citc"
      / "modified"
      / "depot"
      / "google3"
      / rel_under_google3,
      citc_root / ".citc" / "modified" / "google3" / rel_under_google3,
  ):
    try:
      if mod_cand.exists():
        return True
    except OSError:
      pass
  return False


def select_freshest_tool_path(
    explicit_candidates: Sequence[pathlib.Path],
    workspace_candidates: Sequence[pathlib.Path],
    head_path: pathlib.Path,
    fallback_candidates: Sequence[pathlib.Path],
) -> pathlib.Path | None:
  """Selects the freshest tool source path across explicit, CitC, Piper HEAD, and runtime copies."""
  for cand in explicit_candidates:
    try:
      if cand.is_file():
        return cand
    except OSError:
      continue

  if os.environ.get("TEST_TMPDIR"):
    for cand in (*workspace_candidates, *fallback_candidates):
      try:
        if cand.is_file():
          return cand
      except OSError:
        continue
    return None

  prefer_ws = os.environ.get("GEMCAD_PREFER_WORKSPACE", "").strip().lower() in (
      "1",
      "true",
      "yes",
  )
  head_exists = False
  head_mtime = 0.0
  try:
    if head_path.is_file():
      head_exists = True
      head_mtime = head_path.stat().st_mtime
  except OSError:
    head_exists = False

  for cand in workspace_candidates:
    try:
      if not cand.is_file():
        continue
      raw_cand = str(cand)
      # Never prefer a frozen numeric /nonexistent/files/<cl>/... snapshot over HEAD.
      if raw_cand.startswith("/nonexistent/files/") and not raw_cand.startswith(
          "/nonexistent/files/head/"
      ):
        continue
      if prefer_ws or not head_exists:
        return cand
      if is_citc_file_locally_modified(cand):
        return cand
      if (
          not raw_cand.startswith("/nonexistent/src/")
          and "/.gemini/" not in raw_cand
          and "/.local/" not in raw_cand
          and cand.stat().st_mtime > head_mtime + 1.0
      ):
        return cand
    except OSError:
      continue

  if head_exists:
    return head_path

  for cand in (*workspace_candidates, *fallback_candidates):
    try:
      if cand.is_file():
        return cand
    except OSError:
      continue
  return None


DEFAULT_CODE_PARAM_ALIASES: Mapping[str, tuple[str, ...]] = (
    types.MappingProxyType({
        "python_code": (
            "script_code",
            "python_script",
            "script",
            "code",
            "blender_python_code",
            "custom_script",
        ),
        "skill_code": ("skill_script", "script", "code"),
        "script_code": ("python_script", "script", "code"),
        "delphiscript_code": (
            "delphiscript",
            "delphi_script",
            "script_code",
            "script",
            "code",
        ),
        "script_or_journal": ("journal", "script_code", "script", "code"),
        "netlist_cir": ("spice_netlist", "netlist"),
        "fast_check": ("quick",),
        "probe_windows_host": ("probe_windows", "probe_windows_remote"),
        "output_png_name": ("output_png_path",),
        "batch_cli_args": ("batch_cli_args_json",),
        "windows_file_path": ("board_path",),
        "board_path": ("windows_file_path",),
        "windows_path": (
            "board_path",
            "windows_file_path",
            "part_path",
            "file_path",
            "path",
        ),
        "output_step_path": (
            "export_step_path",
            "step_output_path",
            "export_step",
        ),
        "output_stl_path": ("export_stl_path", "stl_output_path"),
        "project_path": ("project_dir", "project_file"),
        "pcb_file_path": ("pcb_path", "kicad_pcb_path"),
        "input_files_json": (
            "input_files",
            "parts",
            "stl_file_path",
            "step_file_path",
            "file_path",
            "step_path",
            "stl_path",
            "model_path",
            "input_path",
        ),
        "views_json": ("views",),
        "input_path": (
            "file_path",
            "step_path",
            "stp_path",
            "deck_path",
            "case_path",
            "script_path",
        ),
        "file_path": (
            "step_path",
            "stp_path",
            "cad_path",
            "pcb_path",
            "kicad_pcb_path",
            "stl_path",
            "glb_path",
            "touchstone_path",
            "file",
            "path",
        ),
        "baseline_step_path": ("baseline_path", "baseline_step"),
        "baseline_file_path": ("baseline_step_path", "baseline_path"),
        "compare_with": (
            "baseline_step_path",
            "baseline_path",
            "baseline_step",
        ),
        "declared_interferences_json": ("declared_interferences",),
        "fasteners_json": ("fasteners",),
        "insertion_checks_json": ("insertion_checks",),
        "assumptions_json": ("assumptions",),
        "path_or_demo": (
            "file_path",
            "step_path",
            "stl_path",
            "glb_path",
            "demo",
            "demo_id",
            "file",
            "path",
        ),
        "directory": ("workspace_dir", "dir", "path"),
        "workspace_dir": ("directory", "dir"),
    })
)


_WIN_PATH_ALIAS_RE = re.compile(r"^(?:[a-zA-Z]:[/\\]|\\\\|@DB/)")


def _encode_json_param_if_valid(
    value: dict[Any, Any] | list[Any],
) -> str | dict[Any, Any] | list[Any]:
  """Serializes a `*_json` container as strict JSON, or leaves it on error."""
  try:
    return json.dumps(value, allow_nan=False)
  except (TypeError, ValueError, OverflowError):
    # Keep unserializable containers intact so `validate_tool_arguments`
    # returns `invalid_tool_arguments` without raising during normalization.
    return value


def _coerce_part_path_alias_for_keys(
    normalized_args: dict[str, Any],
    accepted_keys: Collection[str],
) -> bool:
  """Routes `part_path` to `windows_*` or `linux_*` keys; returns True if set."""
  raw_val = normalized_args.get("part_path")
  if isinstance(raw_val, str):
    raw_pp = raw_val.strip()
  elif isinstance(raw_val, os.PathLike):
    fs_val = os.fspath(raw_val)
    if not isinstance(fs_val, str):
      return False
    raw_pp = fs_val.strip()
  else:
    return False
  if not raw_pp or "part_path" in accepted_keys:
    return False
  is_win = bool(_WIN_PATH_ALIAS_RE.match(raw_pp) or "\\" in raw_pp)
  targets = (
      ("windows_part_path", "windows_file_path")
      if is_win
      else ("linux_part_path", "linux_file_path", "windows_part_path")
  )
  for cand in targets:
    existing = normalized_args.get(cand)
    is_empty = existing is None or (
        isinstance(existing, str) and not existing.strip()
    )
    if cand in accepted_keys and is_empty:
      normalized_args[cand] = raw_pp
      return True
  return False


_BOOL_STRING_TOKENS = frozenset({"true", "false", "1", "0", "yes", "no"})


def _schema_prop_is_boolean_only(prop_schema: Any) -> bool:
  """Returns True when a JSON schema property accepts boolean and not string."""
  if not isinstance(prop_schema, Mapping):
    return False
  raw_type = prop_schema.get("type")
  if raw_type == "boolean":
    return True
  if isinstance(raw_type, (list, tuple)):
    return "boolean" in raw_type and "string" not in raw_type
  any_of = prop_schema.get("anyOf")
  if isinstance(any_of, (list, tuple)):
    branch_types = {
        branch.get("type")
        for branch in any_of
        if isinstance(branch, Mapping) and isinstance(branch.get("type"), str)
    }
    return "boolean" in branch_types and "string" not in branch_types
  return False


def _param_is_boolean_only(param: inspect.Parameter | None) -> bool:
  """Returns True when an inspect.Parameter expects a bool (or bool | None)."""
  if param is None:
    return False
  ann = param.annotation
  if ann is not inspect.Parameter.empty:
    if ann is bool:
      return True
    if isinstance(ann, str):
      return "bool" in ann and "str" not in ann
    args = typing.get_args(ann)
    return bool in args and str not in args
  return isinstance(param.default, bool)


def _extract_non_bool_path_string(raw_val: Any) -> str | None:
  """Returns stripped path string for non-boolean str/PathLike values."""
  if isinstance(raw_val, os.PathLike):
    raw_val = os.fspath(raw_val)
  if not isinstance(raw_val, str):
    return None
  stripped = raw_val.strip()
  if not stripped or stripped.lower() in _BOOL_STRING_TOKENS:
    return None
  return stripped


def _coerce_bool_export_stl_path_alias(normalized_args: dict[str, Any]) -> bool:
  """Promotes string path `export_stl` to `output_stl_path` and sets bool True."""
  stripped = _extract_non_bool_path_string(normalized_args.get("export_stl"))
  if stripped is None:
    return False
  existing = normalized_args.get("output_stl_path")
  if existing is None or (isinstance(existing, str) and not existing.strip()):
    normalized_args["output_stl_path"] = stripped
    normalized_args["export_stl"] = True
    return True
  existing_str = _extract_non_bool_path_string(existing)
  if existing_str == stripped:
    normalized_args["export_stl"] = True
    return True
  return False


_EXEC_LIVE_MODES = frozenset({"attach_live", "live"})
_EXEC_HEADLESS_MODES = frozenset({"headless", "background"})


def coerce_exec_mode_alias(
    normalized_args: dict[str, Any],
    accepted_keys: Collection[str],
) -> bool:
  """Maps execution `mode` aliases onto `background`/`headless` booleans."""
  if "mode" not in normalized_args or "mode" in accepted_keys:
    return False
  target_key = next(
      (k for k in ("background", "headless") if k in accepted_keys), None
  )
  if target_key is None or "python_code" not in accepted_keys:
    return False
  raw_mode = normalized_args.get("mode")
  if not isinstance(raw_mode, str):
    return False
  mode_low = raw_mode.strip().lower()
  if not mode_low:
    normalized_args.pop("mode", None)
    return True
  cur_flag = normalized_args.get(target_key)
  if target_key in normalized_args and not isinstance(cur_flag, bool):
    return False
  if mode_low in _EXEC_LIVE_MODES:
    if cur_flag:
      return False
    normalized_args[target_key] = False
    normalized_args.pop("mode", None)
    return True
  if mode_low in _EXEC_HEADLESS_MODES:
    if cur_flag is not None and not cur_flag:
      return False
    normalized_args[target_key] = True
    normalized_args.pop("mode", None)
    return True
  return False


def _coerce_part_path_alias(
    normalized_args: dict[str, Any],
    sig_params: Mapping[str, inspect.Parameter],
) -> None:
  """Routes generic `part_path` args to `windows_*` or `linux_*` path params."""
  _coerce_part_path_alias_for_keys(normalized_args, sig_params)


def coerce_tool_arguments(
    method: Callable[..., Any],
    raw_args: Mapping[str, Any],
    *,
    parameter_aliases: Mapping[str, Sequence[str]] | None = None,
    fill_none_defaults: bool = False,
    drop_none_with_non_none_default: bool = False,
    respect_var_keyword: bool = False,
) -> dict[str, Any]:
  """Filters tool arguments, normalizes safe code/path aliases, and JSON-encodes `_json` keys."""
  if not isinstance(raw_args, Mapping):
    return {}
  sig = inspect.signature(method)
  has_var_kw = respect_var_keyword and any(
      p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
  )
  alias_map: dict[str, Sequence[str]] = dict(DEFAULT_CODE_PARAM_ALIASES)
  if parameter_aliases:
    alias_map.update(parameter_aliases)

  normalized_args = dict(raw_args)
  _coerce_part_path_alias(normalized_args, sig.parameters)
  if (
      "export_stl" in normalized_args
      and "output_stl_path" in sig.parameters
      and _param_is_boolean_only(sig.parameters.get("export_stl"))
  ):
    _coerce_bool_export_stl_path_alias(normalized_args)
  coerce_exec_mode_alias(normalized_args, sig.parameters)
  for canonical, aliases in alias_map.items():
    canonical_val = normalized_args.get(canonical)
    canonical_missing = canonical_val is None or (
        isinstance(canonical_val, str) and not canonical_val.strip()
    )
    if (canonical in sig.parameters or has_var_kw) and canonical_missing:
      for alias_key in aliases:
        if alias_key in sig.parameters:
          continue
        alias_val = normalized_args.get(alias_key)
        if (
            alias_key == "export_step"
            and _extract_non_bool_path_string(alias_val) is None
        ):
          continue
        if isinstance(alias_val, (dict, list)) and canonical.endswith("_json"):
          normalized_args[canonical] = alias_val
          break
        if isinstance(alias_val, bool) and _param_is_boolean_only(
            sig.parameters.get(canonical)
        ):
          normalized_args[canonical] = alias_val
          break
        if isinstance(alias_val, str) and alias_val.strip():
          normalized_args[canonical] = alias_val
          break
        if isinstance(alias_val, os.PathLike):
          fs_val = os.fspath(alias_val)
          if isinstance(fs_val, str) and fs_val.strip():
            normalized_args[canonical] = fs_val
            break

  accepted: dict[str, Any] = {}
  for key, val in normalized_args.items():
    if not isinstance(key, str):
      continue
    if not has_var_kw and key not in sig.parameters:
      continue
    param = sig.parameters.get(key)
    if val is None and param is not None:
      if (
          fill_none_defaults
          and param.default is not inspect.Parameter.empty
          and param.default is not None
      ):
        accepted[key] = param.default
        continue
      if (
          drop_none_with_non_none_default
          and param.default is not inspect.Parameter.empty
          and param.default is not None
      ):
        continue
    if key.endswith("_json") and isinstance(val, (dict, list)):
      accepted[key] = _encode_json_param_if_valid(val)
    else:
      accepted[key] = val
  return accepted


def extract_code_argument(
    arguments: Mapping[str, Any],
    *extra_keys: str,
) -> str:
  """Extracts a script/code string honoring `DEFAULT_CODE_PARAM_ALIASES`."""
  if not isinstance(arguments, Mapping):
    return ""
  candidate_keys: list[str] = ["python_code"]
  candidate_keys.extend(DEFAULT_CODE_PARAM_ALIASES.get("python_code", ()))
  for key in extra_keys:
    if key not in candidate_keys:
      candidate_keys.append(key)
    for alias in DEFAULT_CODE_PARAM_ALIASES.get(key, ()):
      if alias not in candidate_keys:
        candidate_keys.append(alias)
  for key in candidate_keys:
    raw = arguments.get(key)
    if isinstance(raw, str) and raw.strip():
      return raw
  return ""


def build_default_hub(*args: Any, **kwargs: Any) -> GemCadHub:
  """Constructs `GemCadHub` honoring active feature flags."""
  main_mod = sys.modules.get("__main__")
  if (
      main_mod is not None
      and getattr(main_mod, "SERVER_NAME", None) == "gemcad"
      and callable(getattr(main_mod, "build_default_hub", None))
  ):
    return main_mod.build_default_hub(*args, **kwargs)
  # Lazy import breaks the registry <-> gemcad_mcp_server cycle while still
  # being rewritten cleanly by `build_external_zip._rewrite_google3_imports`.
  # pylint: disable=g-import-not-at-top
  import gemcad_mcp_server as srv  # type: ignore[import-not-found]
  # pylint: enable=g-import-not-at-top
  return srv.build_default_hub(*args, **kwargs)
