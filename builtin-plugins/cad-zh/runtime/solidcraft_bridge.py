"""BYO thin MCP proxy bridge for SolidCraft (`solidcraft-cli mcp`).

Discovers user-installed SolidCraft binaries (`solidcraft-cli` / `solidcraft`)
and live desktop control sessions (`127.0.0.1:27878`, including Windows hosts
forwarded over `gemcad_uplink`), and maintains a per-conversation JSON-RPC 2.0
`stdio` session against `solidcraft-cli mcp`.

SolidCraft is strictly Bring-Your-Own (BYO): GemCAD never auto-downloads or
installs external SolidCraft binaries at runtime. When `solidcraft-cli` is not
installed locally, calls return `status="capability_unavailable"` with clear
remediation instructions.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import contextlib
import json
import ntpath
import os
import pathlib
import queue
import shutil
import socket
import subprocess
import threading
import time
from typing import Any

import gemcad_uplink

SOLIDCRAFT_DEFAULT_LIVE_PORT = 27878
SOLIDCRAFT_MCP_PROTOCOL_VERSION = "2024-11-05"
DEFAULT_TIMEOUT_S = 60.0
_LOOPBACK_PROBE_TIMEOUT_S = 0.15
_MAX_STDERR_LINES = 40

SUPPORTED_ACTIONS: frozenset[str] = frozenset({
    "status",
    "list_tools",
    "call_tool",
    "batch",
    "find_commands",
    "inspect_design",
    "measure",
    "screenshot",
    "export",
    "restart",
    "close",
})

_VALID_CONNECT_MODES: frozenset[str] = frozenset({"auto", "live", "headless"})
_STEP_EXTS: frozenset[str] = frozenset({".step", ".stp"})
_STL_EXTS: frozenset[str] = frozenset({".stl", ".3mf"})


def resolve_solidcraft_live_port(explicit_port: int = 0) -> int:
  """Resolves the loopback port for a live SolidCraft desktop session."""
  if explicit_port > 0:
    return int(explicit_port)
  env_port = os.environ.get("GEMCAD_SOLIDCRAFT_PORT", "").strip()
  if env_port.isdigit() and int(env_port) > 0:
    return int(env_port)
  if gemcad_uplink is not None and hasattr(
      gemcad_uplink, "resolve_linux_service_ports"
  ):
    try:
      ports = gemcad_uplink.resolve_linux_service_ports(
          "solidcraft_mcp", (SOLIDCRAFT_DEFAULT_LIVE_PORT,)
      )
      if ports:
        return int(ports[0])
    except OSError:
      pass
  return SOLIDCRAFT_DEFAULT_LIVE_PORT


def is_solidcraft_live_port_open(
    port: int = 0,
    *,
    timeout_s: float = _LOOPBACK_PROBE_TIMEOUT_S,
) -> bool:
  """Returns True when a live SolidCraft control listener responds on TCP."""
  target_port = resolve_solidcraft_live_port(port)
  if target_port <= 0:
    return False
  try:
    with contextlib.closing(
        socket.create_connection(("127.0.0.1", target_port), timeout=timeout_s)
    ):
      return True
  except OSError:
    return False


def _is_windows_abs_path(path_str: str) -> bool:
  r"""Returns True for drive-letter, UNC, or POSIX root paths (not `\bin`)."""
  if (
      len(path_str) >= 3
      and path_str[0].isalpha()
      and path_str[1] == ":"
      and path_str[2] in ("\\", "/")
  ):
    return True
  if path_str.startswith(("\\\\", "//")):
    return True
  # Reject Windows drive-relative paths like `\bin` or `/bin` on real Windows.
  if path_str.startswith("\\"):
    return False
  # Allow POSIX absolute paths (`/usr/bin`, `/tmp/...`) only on POSIX hosts
  # (including cross-OS unit tests that patch `os.name = "nt"` on POSIX).
  return os.path is not ntpath and path_str.startswith("/")


def _is_win_style_non_posix_path(path_str: str) -> bool:
  """Returns True for Windows drive/UNC paths when running on a POSIX host."""
  return not os.path.isabs(path_str) and _is_windows_abs_path(path_str)


def _normalize_windows_literal(path_str: str) -> str:
  """Normalizes a Windows drive/UNC path string consistently across OSes."""
  norm = ntpath.normpath(path_str.replace("/", "\\")).lower()
  if len(norm) > 3 and norm.endswith("\\"):
    norm = norm.rstrip("\\")
  return norm


def _normalize_path_lexical(path_str: str) -> str:
  """Returns a lexical (symlink-unfollowed) normalized path for comparisons."""
  if _is_win_style_non_posix_path(path_str):
    return _normalize_windows_literal(path_str)
  return os.path.normcase(os.path.normpath(os.path.abspath(path_str)))


def _normalize_path_real(path_str: str) -> str:
  """Returns a realpath-resolved normalized path for comparisons."""
  if _is_win_style_non_posix_path(path_str):
    return _normalize_windows_literal(path_str)
  try:
    resolved = os.path.realpath(path_str)
  except (OSError, ValueError):
    resolved = os.path.abspath(path_str)
  return os.path.normcase(os.path.normpath(resolved))


def _is_path_inside_norm_dir(cand_norm: str, dir_norm: str) -> bool:
  """Returns True when normalized `cand_norm` equals or sits under `dir_norm`."""
  if not cand_norm or not dir_norm:
    return False
  if cand_norm == dir_norm:
    return True
  both_win = (
      len(cand_norm) >= 2
      and cand_norm[1] == ":"
      and len(dir_norm) >= 2
      and dir_norm[1] == ":"
  ) or (cand_norm.startswith("\\\\") and dir_norm.startswith("\\\\"))
  path_mod = ntpath if both_win else os.path
  try:
    return path_mod.commonpath([cand_norm, dir_norm]) == dir_norm
  except ValueError:
    return False


def _parent_dir_norms(path_str: str) -> tuple[str, str]:
  """Returns `(lexical_parent_norm, real_parent_norm)` for `path_str`."""
  if _is_win_style_non_posix_path(path_str):
    parent = ntpath.dirname(_normalize_windows_literal(path_str))
    return (parent, parent)
  lex_parent = _normalize_path_lexical(
      os.path.dirname(os.path.abspath(path_str))
  )
  try:
    resolved_path = os.path.realpath(path_str)
  except (OSError, ValueError):
    resolved_path = os.path.abspath(path_str)
  real_parent = _normalize_path_real(os.path.dirname(resolved_path))
  return (lex_parent, real_parent)


def _is_direct_cwd_hit(path_str: str, cwd_real: str, cwd_lex: str) -> bool:
  """Returns True when `path_str` is relative or directly inside CWD."""
  if not path_str:
    return False
  if not _is_windows_abs_path(path_str):
    return True
  raw_dir = (
      ntpath.dirname(path_str)
      if _is_win_style_non_posix_path(path_str)
      else os.path.dirname(path_str)
  )
  if raw_dir in ("", ".", os.curdir):
    return True
  lex_parent, real_parent = _parent_dir_norms(path_str)
  cwd_norms = {n for n in (cwd_real, cwd_lex) if n}
  return lex_parent in cwd_norms or real_parent in cwd_norms


def _is_cwd_relative_entry(entry: str, cwd_real: str, cwd_lex: str) -> bool:
  """Returns True when a PATH entry is empty, `.`, relative, or equals CWD."""
  cleaned = entry.strip().strip('"')
  if not cleaned or cleaned in (".", os.curdir):
    return True
  if not _is_windows_abs_path(cleaned):
    return True
  cwd_norms = {n for n in (cwd_real, cwd_lex) if n}
  if not cwd_norms:
    return False
  return (
      _normalize_path_lexical(cleaned) in cwd_norms
      or _normalize_path_real(cleaned) in cwd_norms
  )


def _is_windows_apps_path(path_str: str) -> bool:
  """Returns True when `path_str` textually targets a `WindowsApps` path."""
  norm = path_str.replace("/", "\\").lower()
  return "\\windowsapps\\" in norm or norm.endswith("\\windowsapps")


def _is_windows_apps_stub(path_str: str) -> bool:
  """Returns True when `path_str` resolves to a `WindowsApps` stub."""
  if not path_str:
    return False
  if _is_windows_apps_path(path_str):
    return True
  try:
    real_p = os.path.realpath(path_str)
  except (OSError, ValueError):
    return False
  return _is_windows_apps_path(real_p)


def safe_which(
    name: str,
    *,
    path: str | None = None,
    allow_cwd_dirs: Sequence[str] = (),
    skip_windows_apps: bool = False,
    which_fn: Callable[..., str | None] | None = None,
) -> str | None:
  r"""Finds `name` on `PATH` without allowing Windows CWD binary lookup.

  On Windows (`os.name == "nt"`), `shutil.which()` searches the current working
  directory (`.`) before `PATH`. This helper strips empty, `.`, relative,
  drive-relative (`\bin`), and CWD entries from `PATH`, passes explicit `path=`
  to `shutil.which()`, and rejects any hit whose direct parent (lexical or
  resolved) is `os.getcwd()` unless it falls inside `allow_cwd_dirs`.

  Args:
    name: Executable name to resolve.
    path: Optional explicit `PATH`-style search string; defaults to
      `os.environ.get("PATH", "")`.
    allow_cwd_dirs: Optional allowlisted directories (e.g. a configured venv or
      install directory) that remain permitted even if located at or under
      `os.getcwd()`.
    skip_windows_apps: When True on Windows, also excludes Microsoft Store
      `WindowsApps` execution-alias stubs.
    which_fn: Optional `shutil.which` callable override for callers and tests.

  Returns:
    Resolved executable path string, or `None` when not found safely.
  """
  if not name or not name.strip():
    return None
  finder = shutil.which if which_fn is None else which_fn
  if os.name != "nt":
    if path is not None:
      try:
        return finder(name, path=path)
      except TypeError:
        return finder(name)
    return finder(name)

  try:
    raw_cwd = os.getcwd()
    cwd_real = _normalize_path_real(raw_cwd)
    cwd_lex = _normalize_path_lexical(raw_cwd)
  except OSError:
    cwd_real = ""
    cwd_lex = ""
  allow_pairs = tuple(
      (_normalize_path_real(d), _normalize_path_lexical(d))
      for d in allow_cwd_dirs
      if d and d.strip()
  )

  def _is_in_allow_dirs(candidate: str) -> bool:
    if not allow_pairs:
      return False
    cand_lex = _normalize_path_lexical(candidate)
    cand_real = _normalize_path_real(candidate)
    return any(
        _is_path_inside_norm_dir(cand_lex, allow_lex)
        or _is_path_inside_norm_dir(cand_real, allow_real)
        for allow_real, allow_lex in allow_pairs
    )

  def _is_allowed_hit(candidate: str) -> bool:
    if not candidate:
      return False
    if skip_windows_apps and _is_windows_apps_stub(candidate):
      return False
    if _is_in_allow_dirs(candidate):
      return True
    if _is_direct_cwd_hit(candidate, cwd_real, cwd_lex):
      return False
    return True

  raw_path = os.environ.get("PATH", "") if path is None else path
  filtered_entries: list[str] = []
  for raw_entry in raw_path.split(os.pathsep):
    entry = raw_entry.strip().strip('"')
    if not entry:
      continue
    if skip_windows_apps and _is_windows_apps_path(entry):
      continue
    if not _is_in_allow_dirs(entry) and _is_cwd_relative_entry(
        entry, cwd_real, cwd_lex
    ):
      continue
    filtered_entries.append(entry)

  if not filtered_entries:
    return None

  filtered_path = os.pathsep.join(filtered_entries)
  try:
    hit = finder(name, path=filtered_path)
  except TypeError:
    # 1-arg test doubles for shutil.which do not accept a `path=` kwarg.
    hit = finder(name)
  if hit and _is_allowed_hit(hit):
    return hit

  # On real Windows, CPython's shutil.which() prepends os.curdir even when
  # `path=` is provided. If a CWD binary or CWD symlink shadowed a legitimate
  # PATH entry, scan `filtered_entries` directly so real binaries on PATH are
  # still found. Never join `name` onto PATH entries when `name` itself contains
  # a directory separator (e.g. `.\tool`, `sub\tool`, or `\bin\tool`).
  has_dir_sep = bool(os.path.dirname(name) or "/" in name or "\\" in name)
  hit_was_cwd_shadow = bool(
      hit
      and not has_dir_sep
      and not _is_in_allow_dirs(hit)
      and _is_direct_cwd_hit(hit, cwd_real, cwd_lex)
  )
  if hit_was_cwd_shadow:
    pathext_raw = os.environ.get("PATHEXT", "").strip() or ".COM;.EXE;.BAT;.CMD"
    pathext = [
        ext.strip()
        for ext in pathext_raw.split(";" if ";" in pathext_raw else os.pathsep)
        if ext.strip()
    ]
    lower_name = name.lower()
    has_ext = any(lower_name.endswith(ext.lower()) for ext in pathext)
    cand_names: list[str] = [name] if has_ext else []
    if not has_ext:
      for ext in pathext:
        for variant in (
            f"{name}{ext.lower()}",
            f"{name}{ext.upper()}",
            f"{name}{ext}",
        ):
          if variant not in cand_names:
            cand_names.append(variant)
    for entry in filtered_entries:
      for cand_name in cand_names:
        cand_path = os.path.join(entry, cand_name)
        if (
            os.path.isfile(cand_path)
            and os.access(cand_path, os.X_OK)
            and _is_allowed_hit(cand_path)
        ):
          return cand_path
  return None


def _candidate_cli_paths() -> tuple[pathlib.Path, ...]:
  """Returns common user-local install locations for `solidcraft-cli`."""
  home = pathlib.Path.home()
  exe_name = "solidcraft-cli.exe" if os.name == "nt" else "solidcraft-cli"
  cands: list[pathlib.Path] = [
      home / ".cargo" / "bin" / exe_name,
      home / ".local" / "bin" / exe_name,
  ]
  if os.name == "nt":
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    prog_files = os.environ.get("ProgramFiles", r"C:\Program Files").strip()
    if local_app:
      cands.append(
          pathlib.Path(local_app) / "Programs" / "SolidCraft" / exe_name
      )
      cands.append(pathlib.Path(local_app) / "SolidCraft" / exe_name)
    if prog_files:
      cands.append(pathlib.Path(prog_files) / "SolidCraft" / exe_name)
  else:
    cands.extend([
        pathlib.Path("/usr/local/bin") / exe_name,
        pathlib.Path("/opt/homebrew/bin") / exe_name,
        pathlib.Path("/usr/bin") / exe_name,
    ])
  return tuple(cands)


def find_solidcraft_cli_binary(explicit_path: str = "") -> str:
  """Locates a user-installed `solidcraft-cli` binary without spawning it."""
  for raw in (
      explicit_path.strip(),
      os.environ.get("GEMCAD_SOLIDCRAFT_CLI", "").strip(),
      os.environ.get("GEMCAD_SOLIDCRAFT_CLI_PATH", "").strip(),
  ):
    if raw:
      cand = pathlib.Path(raw).expanduser()
      if cand.is_file() and os.access(cand, os.X_OK):
        return str(cand)

  names = (
      ("solidcraft-cli.exe", "solidcraft-cli")
      if os.name == "nt"
      else ("solidcraft-cli",)
  )
  for name in names:
    hit = safe_which(name)
    if hit:
      return hit

  for cand in _candidate_cli_paths():
    if cand.is_file() and os.access(cand, os.X_OK):
      return str(cand)
  return ""


def find_solidcraft_desktop_binary() -> str:
  """Locates a user-installed `solidcraft` desktop binary if present."""
  names = (
      ("solidcraft.exe", "solidcraft") if os.name == "nt" else ("solidcraft",)
  )
  for name in names:
    hit = safe_which(name)
    if hit:
      return hit
  home = pathlib.Path.home()
  exe_name = "solidcraft.exe" if os.name == "nt" else "solidcraft"
  for cand in (
      home / ".cargo" / "bin" / exe_name,
      home / ".local" / "bin" / exe_name,
      pathlib.Path("/usr/local/bin") / exe_name,
      pathlib.Path("/opt/homebrew/bin") / exe_name,
  ):
    if cand.is_file() and os.access(cand, os.X_OK):
      return str(cand)
  return ""


def discover_solidcraft_installation(
    *,
    explicit_cli_path: str = "",
    probe_live_port: bool = True,
    live_port: int = 0,
) -> dict[str, Any]:
  """Audits local SolidCraft BYO installation and live desktop bridge state.

  Args:
    explicit_cli_path: Optional explicit override path to `solidcraft-cli`.
    probe_live_port: When True, checks whether SolidCraft's local desktop
      control port (`127.0.0.1:27878` or uplink-forwarded port) is accepting
      connections.
    live_port: Optional explicit loopback TCP port override.

  Returns:
    Structured discovery dictionary describing BYO CLI availability and live
    desktop session status.
  """
  cli_bin = find_solidcraft_cli_binary(explicit_cli_path)
  gui_bin = find_solidcraft_desktop_binary()
  port = resolve_solidcraft_live_port(live_port)
  live_open = (
      is_solidcraft_live_port_open(port) if probe_live_port else False
  )
  return {
      "byo_only": True,
      "available": bool(cli_bin),
      "cli_binary": cli_bin,
      "desktop_binary": gui_bin,
      "live_port": port,
      "live_desktop_connected": live_open,
      "recommended_mode": "live" if live_open else "headless",
      "install_guidance": (
          "SolidCraft is supported as a Bring-Your-Own (BYO) local tool."
          " Install from https://solidcraft.io so `solidcraft-cli` is on PATH"
          " (or set `GEMCAD_SOLIDCRAFT_CLI=/path/to/solidcraft-cli`)."
      ),
  }


def _extract_mcp_error_text(result_obj: Any, target_tool: str) -> str:
  """Extracts human-readable error text from an MCP `isError=True` payload."""
  if isinstance(result_obj, Mapping):
    content = result_obj.get("content")
    texts: list[str] = []
    if isinstance(content, Sequence) and not isinstance(
        content, (str, bytes, bytearray)
    ):
      for item in content:
        if isinstance(item, Mapping):
          txt = item.get("text")
          if isinstance(txt, str) and txt.strip():
            texts.append(txt.strip())
    if texts:
      return "\n".join(texts)
    for key in ("error", "message"):
      val = result_obj.get(key)
      if isinstance(val, str) and val.strip():
        return val.strip()
  return f"SolidCraft MCP tool {target_tool!r} returned isError=True."


def _classify_solidcraft_tool_error(error_text: str, target_tool: str) -> str:
  """Maps a SolidCraft MCP `isError=True` message to a bounded `error_code`."""
  low = (error_text or "").strip().lower()
  tool_low = (target_tool or "").strip().lower()
  if any(
      tok in low
      for tok in (
          "outside the folders",
          "allow_paths",
          "permission denied",
          "access denied",
      )
  ):
    return "solidcraft_path_not_allowed"
  if any(
      tok in low
      for tok in (
          "unknown command",
          "unknown tool",
          "no such command",
          "command not found",
      )
  ):
    return "solidcraft_unknown_command"
  if any(
      tok in low
      for tok in (
          "invalid argument",
          "invalid param",
          "missing required",
          "schema",
          "validation",
      )
  ):
    return "solidcraft_invalid_arguments"
  if tool_low == "export":
    return "solidcraft_export_failed"
  if any(
      tok in low
      for tok in (
          "fillet",
          "chamfer",
          "boolean",
          "brep",
          "sketch",
          "extrude",
          "degenerate",
          "self-intersect",
          "geometry",
          "no active design",
          "no body",
      )
  ):
    return "solidcraft_geometry_error"
  if "export" in low:
    return "solidcraft_export_failed"
  return "solidcraft_mcp_tool_error"


def _extract_exported_artifacts(
    payload: Any,
    fallback_paths: Sequence[str] = (),
) -> dict[str, list[str]]:
  """Collects existing exported `.step`/`.stl`/`.solidcraft` paths from output."""
  candidates: list[str] = [p for p in fallback_paths if p]

  def _walk(obj: Any) -> None:
    if isinstance(obj, str):
      text = obj.strip()
      if text and len(text) < 512 and os.path.sep in text:
        candidates.append(text)
      elif text.startswith("{") and text.endswith("}"):
        try:
          _walk(json.loads(text))
        except ValueError:
          pass
    elif isinstance(obj, Mapping):
      for val in obj.values():
        _walk(val)
    elif isinstance(obj, Sequence) and not isinstance(obj, (bytes, bytearray)):
      for item in obj:
        _walk(item)

  _walk(payload)

  step_files: list[str] = []
  stl_files: list[str] = []
  native_files: list[str] = []
  seen: set[str] = set()
  for raw in candidates:
    try:
      p = pathlib.Path(raw).expanduser()
      if not p.is_file():
        continue
      resolved = str(p.resolve())
    except OSError:
      continue
    if resolved in seen:
      continue
    seen.add(resolved)
    ext = pathlib.Path(resolved).suffix.lower()
    if ext in _STEP_EXTS:
      step_files.append(resolved)
    elif ext in _STL_EXTS:
      stl_files.append(resolved)
    elif ext in (".solidcraft", ".scraft"):
      native_files.append(resolved)

  return {
      "step_files": step_files,
      "stl_files": stl_files,
      "native_files": native_files,
  }


class SolidCraftMcpClient:
  """Persistent newline-delimited JSON-RPC 2.0 stdio client for SolidCraft MCP."""

  def __init__(
      self,
      *,
      workspace_dir: str,
      cli_path: str = "",
      connect_mode: str = "auto",
      live_port: int = 0,
      extra_allow_paths: Sequence[str] = (),
      popen_factory: Any = None,
  ) -> None:
    """Initializes the SolidCraft MCP bridge client."""
    self._workspace_dir = os.path.abspath(os.path.expanduser(workspace_dir))
    os.makedirs(self._workspace_dir, exist_ok=True)
    self._explicit_cli_path = cli_path
    self._connect_mode = (
        connect_mode if connect_mode in _VALID_CONNECT_MODES else "auto"
    )
    self._live_port = int(live_port)
    self._extra_allow_paths = tuple(
        os.path.abspath(os.path.expanduser(p))
        for p in extra_allow_paths
        if str(p).strip()
    )
    self._popen_factory = popen_factory

    self._lock = threading.Lock()
    self._proc: Any = None
    self._stdout_queue: queue.Queue[str | None] = queue.Queue()
    self._stderr_lines: list[str] = []
    self._next_id = 1
    self._initialized = False
    self._active_mode = ""
    self._active_cli_path = ""
    self._active_command: list[str] = []

  @property
  def is_running(self) -> bool:
    """True when the backing `solidcraft-cli mcp` process is alive."""
    return self._proc is not None and self._proc.poll() is None

  @property
  def active_mode(self) -> str:
    """Active connection mode (`'live'`, `'headless'`, or `''`)."""
    return self._active_mode

  def _build_launch_command(
      self, cli_bin: str, mode: str, port: int
  ) -> list[str]:
    """Builds the `solidcraft-cli mcp` argv with `--connect <host:port>` and `--allow-path`."""
    cmd = [cli_bin, "mcp"]
    if mode == "live":
      eff_port = port if port > 0 else SOLIDCRAFT_DEFAULT_LIVE_PORT
      cmd.extend(["--connect", f"127.0.0.1:{eff_port}"])
    allow_paths: list[str] = [self._workspace_dir, *self._extra_allow_paths]
    seen: set[str] = set()
    for allow_p in allow_paths:
      if allow_p and allow_p not in seen:
        seen.add(allow_p)
        cmd.extend(["--allow-path", allow_p])
    return cmd

  def _reader_stdout(self, pipe: Any, out_q: queue.Queue[str | None]) -> None:
    try:
      for line in iter(pipe.readline, ""):
        out_q.put(line)
    except (OSError, ValueError):
      pass
    finally:
      out_q.put(None)

  def _reader_stderr(self, pipe: Any, buf: list[str]) -> None:
    try:
      for line in iter(pipe.readline, ""):
        cleaned = line.rstrip()
        if cleaned:
          buf.append(cleaned)
          if len(buf) > _MAX_STDERR_LINES:
            del buf[:-_MAX_STDERR_LINES]
    except (OSError, ValueError):
      pass

  def _ensure_started_locked(
      self,
      *,
      requested_mode: str = "",
      timeout_s: float = DEFAULT_TIMEOUT_S,
  ) -> dict[str, Any] | None:
    """Starts and handshakes `solidcraft-cli mcp` if not running.

    Args:
      requested_mode: Optional override (`'auto'`, `'live'`, or `'headless'`).
      timeout_s: Handshake timeout in seconds.

    Returns:
      `None` when ready, or a structured error dict if unavailable or failed.
    """
    desired_mode = (
        requested_mode.strip().lower()
        if requested_mode.strip()
        else self._connect_mode
    )
    if desired_mode not in _VALID_CONNECT_MODES:
      return {
          "status": "error",
          "error_code": "solidcraft_invalid_connect_mode",
          "error": (
              f"Invalid connect_mode {requested_mode!r}; expected one of"
              f" {sorted(_VALID_CONNECT_MODES)}."
          ),
      }

    port = resolve_solidcraft_live_port(self._live_port)
    if desired_mode == "auto":
      resolved_mode = (
          "live" if is_solidcraft_live_port_open(port) else "headless"
      )
    else:
      resolved_mode = desired_mode

    if (
        self.is_running
        and self._initialized
        and (not requested_mode or self._active_mode == resolved_mode)
    ):
      return None

    if self.is_running:
      self._close_locked()

    cli_bin = find_solidcraft_cli_binary(self._explicit_cli_path)
    if not cli_bin:
      return {
          "status": "capability_unavailable",
          "error_code": "solidcraft_cli_not_found",
          "tool": "solidcraft_execute",
          "byo_only": True,
          "error": (
              "SolidCraft CLI (`solidcraft-cli`) was not found on PATH or in"
              " standard user install directories."
          ),
          "remediation": (
              "SolidCraft is supported as a Bring-Your-Own (BYO) local tool."
              " Install SolidCraft from https://solidcraft.io (or set"
              " GEMCAD_SOLIDCRAFT_CLI=/path/to/solidcraft-cli), then retry."
          ),
      }

    if resolved_mode == "live" and not is_solidcraft_live_port_open(port):
      return {
          "status": "error",
          "error_code": "solidcraft_live_not_listening",
          "tool": "solidcraft_execute",
          "error": (
              "Live SolidCraft desktop app is not listening on"
              f" 127.0.0.1:{port}."
          ),
          "remediation": (
              "Launch the SolidCraft desktop app (or use"
              " connect_mode='headless' to run headlessly via solidcraft-cli)."
          ),
      }

    cmd = self._build_launch_command(cli_bin, resolved_mode, port)
    self._stdout_queue = queue.Queue()
    self._stderr_lines = []
    try:
      popen_fn = self._popen_factory or subprocess.Popen
      proc = popen_fn(
          cmd,
          stdin=subprocess.PIPE,
          stdout=subprocess.PIPE,
          stderr=subprocess.PIPE,
          text=True,
          encoding="utf-8",
          errors="replace",
          bufsize=1,
          cwd=self._workspace_dir,
      )
    except OSError as err:
      return {
          "status": "error",
          "error_code": "solidcraft_launch_failed",
          "tool": "solidcraft_execute",
          "error": f"Failed to launch `{cli_bin} mcp`: {err}",
          "command": cmd,
      }

    self._proc = proc
    self._active_cli_path = cli_bin
    self._active_mode = resolved_mode
    self._active_command = cmd
    self._next_id = 1
    self._initialized = False

    t_out = threading.Thread(
        target=self._reader_stdout,
        args=(proc.stdout, self._stdout_queue),
        daemon=True,
    )
    t_err = threading.Thread(
        target=self._reader_stderr,
        args=(proc.stderr, self._stderr_lines),
        daemon=True,
    )
    t_out.start()
    t_err.start()

    init_resp = self._send_rpc_locked(
        "initialize",
        {
            "protocolVersion": SOLIDCRAFT_MCP_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "gemcad", "version": "0.5"},
        },
        timeout_s=min(timeout_s, 15.0),
    )
    if init_resp.get("status") != "ok":
      self._close_locked()
      return {
          "status": "error",
          "error_code": (
              "solidcraft_init_timeout"
              if init_resp.get("timed_out")
              else "solidcraft_init_failed"
          ),
          "tool": "solidcraft_execute",
          "error": (
              "SolidCraft MCP initialize handshake failed:"
              f" {init_resp.get('error', 'unknown error')}"
          ),
          "stderr_tail": list(self._stderr_lines[-10:]),
          "command": cmd,
      }

    self._send_notification_locked("notifications/initialized", {})
    self._initialized = True
    return None

  def _send_notification_locked(
      self, method: str, params: Mapping[str, Any]
  ) -> None:
    if not self.is_running or self._proc.stdin is None:
      return
    msg = {"jsonrpc": "2.0", "method": method, "params": dict(params)}
    try:
      self._proc.stdin.write(json.dumps(msg) + "\n")
      self._proc.stdin.flush()
    except OSError:
      pass

  def _send_rpc_locked(
      self,
      method: str,
      params: Mapping[str, Any],
      *,
      timeout_s: float = DEFAULT_TIMEOUT_S,
  ) -> dict[str, Any]:
    """Sends one newline-delimited JSON-RPC 2.0 request and awaits reply."""
    if not self.is_running or self._proc.stdin is None:
      return {
          "status": "error",
          "error_code": "solidcraft_not_running",
          "error": "SolidCraft MCP process is not running.",
      }

    req_id = self._next_id
    self._next_id += 1
    payload = {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": method,
        "params": dict(params),
    }
    try:
      self._proc.stdin.write(json.dumps(payload) + "\n")
      self._proc.stdin.flush()
    except OSError as err:
      return {
          "status": "error",
          "error_code": "solidcraft_ipc_write_failed",
          "error": f"Failed writing JSON-RPC request to solidcraft-cli: {err}",
          "stderr_tail": list(self._stderr_lines[-10:]),
      }

    deadline = time.monotonic() + max(1.0, float(timeout_s))
    while True:
      remaining = deadline - time.monotonic()
      if remaining <= 0:
        return {
            "status": "error",
            "error_code": "solidcraft_rpc_timeout",
            "timed_out": True,
            "error": (
                f"Timed out after {timeout_s:.1f}s waiting for SolidCraft MCP"
                f" response to `{method}`."
            ),
            "stderr_tail": list(self._stderr_lines[-10:]),
        }
      try:
        raw_line = self._stdout_queue.get(timeout=min(remaining, 0.5))
      except queue.Empty:
        continue

      if raw_line is None:
        return {
            "status": "error",
            "error_code": "solidcraft_process_exited",
            "error": (
                "SolidCraft MCP server exited unexpectedly while handling"
                f" `{method}`."
            ),
            "stderr_tail": list(self._stderr_lines[-10:]),
        }

      line = raw_line.strip()
      if not line:
        continue
      try:
        msg = json.loads(line)
      except ValueError:
        continue
      if not isinstance(msg, dict):
        continue
      # Ignore server-initiated notifications while awaiting our response id.
      if msg.get("id") != req_id:
        continue
      if "error" in msg and msg["error"] is not None:
        return {
            "status": "error",
            "error_code": "solidcraft_rpc_error",
            "rpc_error": msg["error"],
            "error": str(
                msg["error"].get("message")
                if isinstance(msg["error"], Mapping)
                else msg["error"]
            ),
            "stderr_tail": list(self._stderr_lines[-10:]),
        }
      return {
          "status": "ok",
          "result": msg.get("result"),
      }

  def _close_locked(self) -> None:
    """Terminates the child process while holding `self._lock`."""
    proc = self._proc
    self._proc = None
    self._initialized = False
    self._active_mode = ""
    if proc is None:
      return
    with contextlib.suppress(OSError):
      if proc.stdin is not None:
        proc.stdin.close()
    if proc.poll() is None:
      with contextlib.suppress(OSError):
        proc.terminate()
      try:
        proc.wait(timeout=2.0)
      except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
          proc.kill()

  def close(self) -> None:
    """Terminates the backing `solidcraft-cli mcp` subprocess cleanly."""
    with self._lock:
      self._close_locked()

  def execute(
      self,
      *,
      action: str = "call_tool",
      mcp_tool_name: str = "",
      arguments: Mapping[str, Any] | None = None,
      commands: Sequence[Mapping[str, Any]] | None = None,
      query: str = "",
      export_path: str = "",
      export_format: str = "",
      connect_mode: str = "",
      timeout_s: float = DEFAULT_TIMEOUT_S,
  ) -> dict[str, Any]:
    """Dispatches a high-level SolidCraft action over the persistent MCP bridge.

    Args:
      action: One of `'status'`, `'list_tools'`, `'call_tool'`, `'batch'`,
        `'find_commands'`, `'inspect_design'`, `'measure'`, `'screenshot'`,
        `'export'`, `'restart'`, or `'close'`.
      mcp_tool_name: Target SolidCraft MCP tool name when `action='call_tool'`.
      arguments: Optional tool argument dictionary forwarded to SolidCraft MCP.
      commands: Optional command sequence for `action='batch'`.
      query: Optional search query for `action='find_commands'`.
      export_path: Optional output path for `action='export'`.
      export_format: Optional format (`'step'`, `'stl'`, `'3mf'`, `'dxf'`,
        `'urdf'`) for `action='export'`.
      connect_mode: `'auto'` (connect live if desktop app listens on `:27878`,
        else headless), `'live'`, or `'headless'`.
      timeout_s: RPC timeout in seconds.

    Returns:
      Structured result dictionary including any exported artifact paths.
    """
    act = (action or "call_tool").strip().lower()
    if act not in SUPPORTED_ACTIONS:
      return {
          "status": "error",
          "error_code": "solidcraft_unsupported_action",
          "tool": "solidcraft_execute",
          "error": (
              f"Unsupported action {action!r}. Supported:"
              f" {sorted(SUPPORTED_ACTIONS)}"
          ),
      }

    if act == "status":
      info = discover_solidcraft_installation(
          explicit_cli_path=self._explicit_cli_path,
          probe_live_port=True,
          live_port=self._live_port,
      )
      info["status"] = "ok" if info["available"] else "capability_unavailable"
      if not info["available"]:
        info["error_code"] = "solidcraft_cli_not_found"
      info["session_running"] = self.is_running
      info["active_mode"] = self._active_mode
      info["workspace_dir"] = self._workspace_dir
      return info

    with self._lock:
      if act == "close":
        was_running = self.is_running
        self._close_locked()
        return {
            "status": "ok",
            "action": "close",
            "was_running": was_running,
        }

      if act == "restart":
        self._close_locked()
        err = self._ensure_started_locked(
            requested_mode=connect_mode, timeout_s=timeout_s
        )
        if err is not None:
          return err
        return {
            "status": "ok",
            "action": "restart",
            "mode": self._active_mode,
            "cli_binary": self._active_cli_path,
            "workspace_dir": self._workspace_dir,
        }

      err = self._ensure_started_locked(
          requested_mode=connect_mode, timeout_s=timeout_s
      )
      if err is not None:
        return err

      if act == "list_tools":
        rpc_res = self._send_rpc_locked("tools/list", {}, timeout_s=timeout_s)
        if rpc_res.get("status") != "ok":
          return {**rpc_res, "tool": "solidcraft_execute", "action": act}
        raw_res = rpc_res.get("result") or {}
        tools = raw_res.get("tools", []) if isinstance(raw_res, Mapping) else []
        return {
            "status": "ok",
            "action": "list_tools",
            "mode": self._active_mode,
            "cli_binary": self._active_cli_path,
            "tool_count": len(tools),
            "tools": tools,
        }

      # Map convenience actions onto SolidCraft's core MCP tool names.
      target_tool = mcp_tool_name.strip()
      tool_args: dict[str, Any] = dict(arguments or {})
      fallback_export_paths: list[str] = []

      if act == "batch":
        target_tool = target_tool or "batch"
        if commands is not None and "commands" not in tool_args:
          tool_args["commands"] = [dict(c) for c in commands]
      elif act == "find_commands":
        target_tool = target_tool or "find_commands"
        if query and "query" not in tool_args:
          tool_args["query"] = query
      elif act == "inspect_design":
        target_tool = target_tool or "inspect_design"
      elif act == "measure":
        target_tool = target_tool or "measure"
      elif act == "screenshot":
        target_tool = target_tool or "screenshot"
      elif act == "export":
        target_tool = target_tool or "export"
        if export_path:
          resolved_out = (
              export_path
              if os.path.isabs(export_path)
              else os.path.join(self._workspace_dir, export_path)
          )
          tool_args.setdefault("path", resolved_out)
          fallback_export_paths.append(resolved_out)
        if export_format:
          tool_args.setdefault("format", export_format)
      elif not target_tool:
        return {
            "status": "error",
            "error_code": "solidcraft_missing_tool_name",
            "tool": "solidcraft_execute",
            "error": (
                "mcp_tool_name is required when action='call_tool' (e.g."
                " 'find_commands', 'call_command', 'batch', 'inspect_design',"
                " 'measure', 'screenshot', 'export')."
            ),
        }

      rpc_res = self._send_rpc_locked(
          "tools/call",
          {"name": target_tool, "arguments": tool_args},
          timeout_s=timeout_s,
      )
      if rpc_res.get("status") != "ok":
        return {
            **rpc_res,
            "tool": "solidcraft_execute",
            "action": act,
            "mcp_tool_name": target_tool,
            "mode": self._active_mode,
        }

      result_obj = rpc_res.get("result")
      is_tool_error = bool(
          isinstance(result_obj, Mapping) and result_obj.get("isError")
      )
      artifacts = _extract_exported_artifacts(
          result_obj, fallback_paths=fallback_export_paths
      )
      out: dict[str, Any] = {
          "status": "error" if is_tool_error else "ok",
          "action": act,
          "mcp_tool_name": target_tool,
          "mode": self._active_mode,
          "cli_binary": self._active_cli_path,
          "workspace_dir": self._workspace_dir,
          "result": result_obj,
          "exported_artifacts": artifacts,
      }
      if is_tool_error:
        err_text = _extract_mcp_error_text(result_obj, target_tool)
        out["error"] = err_text
        out["error_code"] = _classify_solidcraft_tool_error(
            err_text, target_tool
        )
      if artifacts["step_files"]:
        out["active_step_path"] = artifacts["step_files"][0]
        out["viewer_hint"] = (
            "Pass active_step_path to gemcad_viewer_open or"
            " gemcad_query_model_db for 3D inspection or downstream FEA."
        )
      if artifacts["stl_files"]:
        out["active_stl_path"] = artifacts["stl_files"][0]
      return out
