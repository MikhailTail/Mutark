"""BYO thin MCP proxy bridge for the official Blender Lab MCP server.

Discovers user-installed `blender-mcp` binaries (for example under
`~/.blender-mcp/bin/blender-mcp`, `GEMCAD_BLENDER_MCP_BIN`, or `PATH`), the
user's `blender` binary (`GEMCAD_BLENDER_BIN`, `BLENDER_PATH`, macOS app
bundles, standard Windows/Linux installs, or `PATH`), and live Blender Lab MCP
add-on listeners on loopback port `9876` (including Windows hosts forwarded over
`gemcad_uplink`).

Blender Lab MCP (`GPL-3.0-or-later`, Blender 5.1+) is strictly Bring-Your-Own
(BYO): this module never auto-downloads, invokes `pip install`, mutates
`~/.blender-mcp`, or imports `bpy` / `blender_mcp` in-process. When
`blender-mcp` is unavailable, calls return `status="capability_unavailable"`
with official setup guidance and point callers to headless
`blender_studio_render` (which works without an add-on on Blender 4.x/5.x).
"""

from __future__ import annotations

from collections.abc import Mapping
import contextlib
import glob
import json
import os
import pathlib
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from typing import Any

import gemcad_uplink
import solidcraft_bridge

BLENDER_MCP_DEFAULT_HOST = "127.0.0.1"
BLENDER_MCP_DEFAULT_PORT = 9876
BLENDER_MCP_PROTOCOL_VERSION = "2024-11-05"
BLENDER_LAB_MCP_URL = "https://www.blender.org/lab/mcp-server/"
DEFAULT_TIMEOUT_S = 60.0
_LOOPBACK_PROBE_TIMEOUT_S = 0.15
_MAX_STDERR_LINES = 40

_ALLOWED_LOOPBACK_HOSTS: frozenset[str] = frozenset({
    "127.0.0.1",
    "localhost",
    "::1",
})

SUPPORTED_ACTIONS: frozenset[str] = frozenset({
    "status",
    "list_tools",
    "call_tool",
    "execute_code",
    "get_scene_info",
    "restart",
    "close",
})

_EXECUTE_CODE_TOOL_CANDIDATES: tuple[str, ...] = (
    "execute_blender_code",
    "execute_code",
    "blender_execute",
    "run_python_code",
    "run_code",
)

_SCENE_INFO_TOOL_CANDIDATES: tuple[str, ...] = (
    "get_scene_info",
    "scene_info",
    "inspect_scene",
    "get_scene_summary",
)

_VENV_HOME_RE = re.compile(r"^home\s*=\s*(.+)$", re.MULTILINE)
_VERSION_NUM_RE = re.compile(r"\d+")
_FACTORY_SETTINGS_RE = re.compile(r"\bread_factory_settings\s*\(")


def _version_sort_key(path_str: str) -> tuple[tuple[int, ...], str]:
  dir_name = os.path.basename(os.path.dirname(path_str))
  nums = tuple(int(tok) for tok in _VERSION_NUM_RE.findall(dir_name))
  return (nums, path_str)


def _is_executable_file(path_str: str) -> bool:
  if not path_str or not os.path.isfile(path_str):
    return False
  return os.name == "nt" or os.access(path_str, os.X_OK)


def resolve_blender_mcp_host(explicit_host: str = "") -> str:
  """Resolves a loopback-only host for the Blender Lab MCP add-on socket."""
  raw = (
      (explicit_host or "").strip()
      or os.environ.get("BLENDER_MCP_HOST", "").strip()
      or BLENDER_MCP_DEFAULT_HOST
  ).lower()
  if raw in _ALLOWED_LOOPBACK_HOSTS:
    return raw
  return BLENDER_MCP_DEFAULT_HOST


def resolve_blender_mcp_port(explicit_port: int = 0) -> int:
  """Resolves the loopback TCP port for the live Blender Lab MCP add-on."""
  if 1 <= explicit_port <= 65535:
    return int(explicit_port)
  for env_key in ("GEMCAD_BLENDER_MCP_PORT", "BLENDER_MCP_PORT"):
    env_port = os.environ.get(env_key, "").strip()
    if env_port.isdigit() and 1 <= int(env_port) <= 65535:
      return int(env_port)
  if gemcad_uplink is not None and hasattr(
      gemcad_uplink, "resolve_linux_service_ports"
  ):
    try:
      ports = gemcad_uplink.resolve_linux_service_ports(
          "blender_mcp", (BLENDER_MCP_DEFAULT_PORT,)
      )
      if ports and 1 <= int(ports[0]) <= 65535:
        return int(ports[0])
    except OSError:
      pass
  return BLENDER_MCP_DEFAULT_PORT


def is_blender_live_port_open(
    port: int = 0,
    *,
    host: str = "",
    timeout_s: float = _LOOPBACK_PROBE_TIMEOUT_S,
) -> bool:
  """Returns True when a live Blender MCP add-on listens on loopback TCP."""
  if port and not 1 <= port <= 65535:
    return False
  target_host = resolve_blender_mcp_host(host)
  target_port = resolve_blender_mcp_port(port)
  if not 1 <= target_port <= 65535:
    return False
  try:
    with contextlib.closing(
        socket.create_connection((target_host, target_port), timeout=timeout_s)
    ):
      return True
  except (OSError, OverflowError):
    return False


def find_blender_binary() -> str:
  """Locates the user-installed `blender` CLI executable across OSes."""
  for env_key in ("GEMCAD_BLENDER_BIN", "BLENDER_PATH"):
    explicit = os.environ.get(env_key, "").strip()
    if explicit:
      expanded = os.path.expanduser(explicit)
      if _is_executable_file(expanded):
        return expanded

  home = str(pathlib.Path.home())
  if os.name == "nt":
    patterns: list[str] = []
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    prog_files = os.environ.get("ProgramFiles", r"C:\Program Files").strip()
    if local_app:
      patterns.append(
          os.path.join(
              glob.escape(local_app),
              "Programs",
              "Blender Foundation",
              "Blender*",
              "blender.exe",
          )
      )
    if prog_files:
      patterns.append(
          os.path.join(
              glob.escape(prog_files),
              "Blender Foundation",
              "Blender*",
              "blender.exe",
          )
      )
    patterns.extend([
        r"C:\Tools\Blender*\blender.exe",
        r"C:\Tools\Blender*\*\blender.exe",
    ])
    for pattern in patterns:
      for hit in sorted(
          glob.glob(pattern), key=_version_sort_key, reverse=True
      ):
        if _is_executable_file(hit):
          return hit
    return (
        solidcraft_bridge.safe_which(
            "blender", skip_windows_apps=True, which_fn=shutil.which
        )
        or ""
    )

  candidates: list[str] = []
  if sys.platform == "darwin":
    candidates.extend([
        "/Applications/Blender.app/Contents/MacOS/Blender",
        os.path.join(
            home,
            "Applications",
            "Blender.app",
            "Contents",
            "MacOS",
            "Blender",
        ),
    ])
  for pattern in (
      os.path.join(home, ".gemini", "gemcad_tools", "blender*", "blender"),
      os.path.join(home, ".local", "opt", "blender*", "blender"),
      os.path.join(home, ".local", "blender-*", "blender"),
      "/opt/blender*/blender",
  ):
    candidates.extend(
        sorted(glob.glob(pattern), key=_version_sort_key, reverse=True)
    )
  candidates.extend([
      os.path.join(home, ".gemini", "gemcad_tools", "blender", "blender"),
      os.path.join(home, ".local", "opt", "blender", "blender"),
      os.path.join(home, ".local", "bin", "blender"),
      "/opt/blender/blender",
  ])
  for cand in candidates:
    if _is_executable_file(cand):
      return cand
  return solidcraft_bridge.safe_which("blender", which_fn=shutil.which) or ""


def find_blender_mcp_binary(explicit_path: str = "") -> str:
  """Locates a user-installed `blender-mcp` CLI binary without installing it."""
  for raw in (explicit_path, os.environ.get("GEMCAD_BLENDER_MCP_BIN", "")):
    cleaned = raw.strip()
    if cleaned:
      expanded = os.path.expanduser(cleaned)
      if _is_executable_file(expanded):
        return expanded

  home = pathlib.Path.home()
  exe_rel = (
      pathlib.Path("Scripts") / "blender-mcp.exe"
      if os.name == "nt"
      else pathlib.Path("bin") / "blender-mcp"
  )
  candidates = [
      str(home / ".blender-mcp" / exe_rel),
      str(
          home
          / ".local"
          / "bin"
          / ("blender-mcp.exe" if os.name == "nt" else "blender-mcp")
      ),
  ]
  for cand in candidates:
    if _is_executable_file(cand):
      return cand
  return (
      solidcraft_bridge.safe_which(
          "blender-mcp", skip_windows_apps=True, which_fn=shutil.which
      )
      or ""
  )


def derive_venv_blender_paths(cli_binary: str) -> tuple[str, str]:
  """Derives `(blender_path, windows_crt_dir)` from a venv `pyvenv.cfg`."""
  if not cli_binary:
    return ("", "")
  venv_root = pathlib.Path(cli_binary).resolve().parent.parent
  cfg_path = venv_root / "pyvenv.cfg"
  try:
    if not cfg_path.is_file():
      return ("", "")
    text = cfg_path.read_text(encoding="utf-8", errors="replace")
  except OSError:
    return ("", "")
  match = _VENV_HOME_RE.search(text)
  if not match:
    return ("", "")
  home_dir = pathlib.Path(match.group(1).strip())
  # Blender bundles Python at <blender_root>/<ver>/python/bin (or
  # Contents/Resources/<ver>/python/bin on macOS).
  blender_path = ""
  crt_dir = ""
  for rel in (
      ("..", "..", "..", "blender.exe"),
      ("..", "..", "..", "blender"),
      ("..", "..", "..", "..", "MacOS", "Blender"),
      ("..", "..", "blender.exe"),
      ("..", "..", "blender"),
  ):
    cand = home_dir.joinpath(*rel)
    if _is_executable_file(str(cand)):
      blender_path = str(cand)
      break
  if os.name == "nt":
    cand_crt = (
        pathlib.Path(blender_path).parent / "blender.crt"
        if blender_path
        else home_dir.joinpath("..", "..", "..", "blender.crt")
    )
    if cand_crt.is_dir():
      crt_dir = str(cand_crt)
  return (blender_path, crt_dir)


def _resolve_blender_binary_for_mcp(derived_blender: str = "") -> str:
  """Resolves the Blender executable for `blender-mcp` and `status` output."""
  for env_key in ("GEMCAD_BLENDER_BIN", "BLENDER_PATH"):
    explicit = os.environ.get(env_key, "").strip()
    if explicit:
      expanded = os.path.expanduser(explicit)
      if _is_executable_file(expanded):
        return expanded
  if derived_blender and _is_executable_file(derived_blender):
    return derived_blender
  return find_blender_binary()


def discover_blender_mcp_installation(
    *,
    explicit_cli_path: str = "",
    probe_live_port: bool = True,
    live_host: str = "",
    live_port: int = 0,
) -> dict[str, Any]:
  """Returns factual BYO Blender Lab MCP and local Blender availability."""
  cli_bin = find_blender_mcp_binary(explicit_cli_path)
  derived_blender, _ = derive_venv_blender_paths(cli_bin)
  blender_bin = _resolve_blender_binary_for_mcp(derived_blender)
  host = resolve_blender_mcp_host(live_host)
  port = resolve_blender_mcp_port(live_port)
  live_open = (
      is_blender_live_port_open(port, host=host) if probe_live_port else False
  )
  return {
      "available": bool(cli_bin),
      "byo_only": True,
      "cli_binary": cli_bin,
      "blender_binary": blender_bin,
      "derived_blender_path": derived_blender,
      "live_host": host,
      "live_port": port,
      "live_addon_listening": bool(live_open),
      "protocol": "mcp_stdio",
      "official_setup_url": BLENDER_LAB_MCP_URL,
  }


def _extract_mcp_error_text(result_obj: Any, target_tool: str) -> str:
  """Extracts a human-readable error message from an MCP `isError` payload."""
  if isinstance(result_obj, Mapping):
    content = result_obj.get("content")
    if isinstance(content, list):
      texts = [
          str(item.get("text", "")).strip()
          for item in content
          if isinstance(item, Mapping) and str(item.get("text", "")).strip()
      ]
      if texts:
        return "\n".join(texts)
    for key in ("error", "message"):
      val = result_obj.get(key)
      if isinstance(val, str) and val.strip():
        return val.strip()
  return f"Blender MCP tool {target_tool!r} returned isError=True."


class BlenderMcpClient:
  """Persistent newline-delimited JSON-RPC 2.0 stdio client for `blender-mcp`."""

  def __init__(
      self,
      *,
      workspace_dir: str,
      cli_path: str = "",
      live_host: str = "",
      live_port: int = 0,
      popen_factory: Any = None,
  ) -> None:
    """Initializes the lazy Blender Lab MCP proxy client."""
    self._workspace_dir = os.path.abspath(os.path.expanduser(workspace_dir))
    os.makedirs(self._workspace_dir, exist_ok=True)
    self._explicit_cli_path = cli_path
    self._live_host = live_host
    self._live_port = int(live_port)
    self._popen_factory = popen_factory

    self._lock = threading.Lock()
    self._proc: Any = None
    self._stdout_queue: queue.Queue[str | None] = queue.Queue()
    self._stderr_lines: list[str] = []
    self._next_id = 1
    self._initialized = False
    self._active_cli_path = ""
    self._cached_tool_names: tuple[str, ...] = ()

  @property
  def live_host(self) -> str:
    """Configured loopback host override (empty when using defaults)."""
    return self._live_host

  @property
  def live_port(self) -> int:
    """Configured loopback port override (0 when using defaults)."""
    return self._live_port

  @property
  def is_running(self) -> bool:
    """True when the backing `blender-mcp` subprocess is alive."""
    proc = self._proc
    return proc is not None and proc.poll() is None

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

  def _build_env(self, cli_bin: str, host: str, port: int) -> dict[str, str]:
    """Builds the subprocess environment for launching `blender-mcp`."""
    env = dict(os.environ)
    env["BLENDER_MCP_HOST"] = host
    env["BLENDER_MCP_PORT"] = str(port)
    derived_blender, crt_dir = derive_venv_blender_paths(cli_bin)
    blender_bin = _resolve_blender_binary_for_mcp(derived_blender)
    if blender_bin:
      env["BLENDER_PATH"] = blender_bin
    if crt_dir:
      path_key = next(
          (k for k in env if k.upper() == "PATH"),
          "PATH",
      )
      existing_path = env.get(path_key, "")
      env[path_key] = (
          f"{crt_dir}{os.pathsep}{existing_path}" if existing_path else crt_dir
      )
    return env

  def _ensure_started_locked(
      self, *, timeout_s: float = DEFAULT_TIMEOUT_S
  ) -> dict[str, Any] | None:
    """Starts and initializes the `blender-mcp` subprocess if not running."""
    if self.is_running and self._initialized:
      return None
    if self.is_running:
      self._close_locked()

    cli_bin = find_blender_mcp_binary(self._explicit_cli_path)
    if not cli_bin:
      return {
          "status": "capability_unavailable",
          "error_code": "blender_mcp_not_found",
          "tool": "blender_mcp_execute",
          "byo_only": True,
          "error": (
              "Official Blender Lab MCP server (`blender-mcp`) was not found on"
              " PATH or in `~/.blender-mcp`."
          ),
          "remediation": (
              "Blender Lab MCP is supported as a Bring-Your-Own (BYO) tool"
              f" (GPL-3.0-or-later, Blender 5.1+). Follow {BLENDER_LAB_MCP_URL}"
              " (do not install the unrelated PyPI `blender-mcp` package), or"
              " set `GEMCAD_BLENDER_MCP_BIN` to the installed binary. For"
              " headless Blender 4.x/5.x modeling, `.blend` editing, `.glb`"
              " export, and Cycles/EEVEE rendering without an add-on, use"
              " `blender_studio_render`."
          ),
          "official_setup_url": BLENDER_LAB_MCP_URL,
      }

    host = resolve_blender_mcp_host(self._live_host)
    port = resolve_blender_mcp_port(self._live_port)
    cmd = [cli_bin, "--transport", "stdio"]
    env = self._build_env(cli_bin, host, port)
    self._stdout_queue = queue.Queue()
    self._stderr_lines = []
    try:
      popen_fn = self._popen_factory or subprocess.Popen
      popen_kwargs: dict[str, Any] = {
          "stdin": subprocess.PIPE,
          "stdout": subprocess.PIPE,
          "stderr": subprocess.PIPE,
          "text": True,
          "encoding": "utf-8",
          "errors": "replace",
          "bufsize": 1,
          "cwd": self._workspace_dir,
          "env": env,
      }
      if os.name == "nt" and self._popen_factory is None:
        popen_kwargs["creationflags"] = getattr(
            subprocess, "CREATE_NO_WINDOW", 0
        )
      proc = popen_fn(cmd, **popen_kwargs)
    except OSError as err:
      return {
          "status": "error",
          "error_code": "blender_mcp_launch_failed",
          "tool": "blender_mcp_execute",
          "error": f"Failed to launch `{cli_bin} --transport stdio`: {err}",
          "command": cmd,
      }

    self._proc = proc
    self._active_cli_path = cli_bin
    self._next_id = 1
    self._initialized = False
    self._cached_tool_names = ()

    threading.Thread(
        target=self._reader_stdout,
        args=(proc.stdout, self._stdout_queue),
        daemon=True,
    ).start()
    threading.Thread(
        target=self._reader_stderr,
        args=(proc.stderr, self._stderr_lines),
        daemon=True,
    ).start()

    init_resp = self._send_rpc_locked(
        "initialize",
        {
            "protocolVersion": BLENDER_MCP_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "cad-mcp", "version": "0.6"},
        },
        timeout_s=min(timeout_s, 15.0),
    )
    if init_resp.get("status") != "ok":
      self._close_locked()
      return {
          "status": "error",
          "error_code": (
              "blender_mcp_init_timeout"
              if init_resp.get("timed_out")
              else "blender_mcp_init_failed"
          ),
          "tool": "blender_mcp_execute",
          "error": (
              "Blender MCP initialize handshake failed:"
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
    with contextlib.suppress(OSError):
      self._proc.stdin.write(json.dumps(msg) + "\n")
      self._proc.stdin.flush()

  def _send_rpc_locked(
      self,
      method: str,
      params: Mapping[str, Any],
      *,
      timeout_s: float = DEFAULT_TIMEOUT_S,
  ) -> dict[str, Any]:
    """Sends a JSON-RPC 2.0 request and waits for its matching response."""
    if not self.is_running or self._proc.stdin is None:
      return {
          "status": "error",
          "error_code": "blender_mcp_not_running",
          "error": "Blender MCP process is not running.",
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
      stderr_tail = list(self._stderr_lines[-10:])
      self._close_locked()
      return {
          "status": "error",
          "error_code": "blender_mcp_ipc_write_failed",
          "error": f"Failed writing JSON-RPC request to blender-mcp: {err}",
          "stderr_tail": stderr_tail,
      }

    deadline = time.monotonic() + max(1.0, float(timeout_s))
    while True:
      remaining = deadline - time.monotonic()
      if remaining <= 0:
        return {
            "status": "error",
            "error_code": "blender_mcp_rpc_timeout",
            "timed_out": True,
            "error": (
                f"Timed out after {timeout_s:.1f}s waiting for Blender MCP"
                f" response to `{method}`."
            ),
            "stderr_tail": list(self._stderr_lines[-10:]),
        }
      try:
        raw_line = self._stdout_queue.get(timeout=min(remaining, 0.5))
      except queue.Empty:
        continue
      if raw_line is None:
        stderr_tail = list(self._stderr_lines[-10:])
        self._close_locked()
        return {
            "status": "error",
            "error_code": "blender_mcp_process_exited",
            "error": (
                "Blender MCP server exited unexpectedly while handling"
                f" `{method}`."
            ),
            "stderr_tail": stderr_tail,
        }
      line = raw_line.strip()
      if not line:
        continue
      try:
        msg = json.loads(line)
      except ValueError:
        continue
      if not isinstance(msg, dict) or msg.get("id") != req_id:
        continue
      if "error" in msg and msg["error"] is not None:
        return {
            "status": "error",
            "error_code": "blender_mcp_rpc_error",
            "rpc_error": msg["error"],
            "error": str(
                msg["error"].get("message")
                if isinstance(msg["error"], Mapping)
                else msg["error"]
            ),
            "stderr_tail": list(self._stderr_lines[-10:]),
        }
      return {"status": "ok", "result": msg.get("result")}

  def _close_locked(self) -> None:
    """Terminates the active `blender-mcp` subprocess while holding `_lock`."""
    proc = self._proc
    self._proc = None
    self._initialized = False
    self._cached_tool_names = ()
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
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
          proc.wait(timeout=2.0)

  def close(self) -> None:
    """Terminates the backing `blender-mcp` subprocess cleanly."""
    with self._lock:
      self._close_locked()

  def _resolve_tool_name_locked(
      self, candidates: tuple[str, ...], *, timeout_s: float
  ) -> tuple[str, list[str], dict[str, Any] | None]:
    """Resolves the first matching tool name from cached `tools/list` output."""
    if not self._cached_tool_names:
      resp = self._send_rpc_locked("tools/list", {}, timeout_s=timeout_s)
      if resp.get("status") != "ok":
        return ("", [], resp)
      tools = (resp.get("result") or {}).get("tools") or []
      self._cached_tool_names = tuple(
          str(t.get("name", "")) for t in tools if isinstance(t, Mapping)
      )
    avail = list(self._cached_tool_names)
    avail_set = set(avail)
    for cand in candidates:
      if cand in avail_set:
        return (cand, avail, None)
    return ("", avail, None)

  def _call_mcp_tool_locked(
      self,
      target_tool: str,
      arguments: Mapping[str, Any],
      *,
      action: str,
      timeout_s: float,
  ) -> dict[str, Any]:
    """Invokes an MCP tool via `tools/call` and wraps the structured result."""
    resp = self._send_rpc_locked(
        "tools/call",
        {"name": target_tool, "arguments": dict(arguments)},
        timeout_s=timeout_s,
    )
    if resp.get("status") != "ok":
      return {**resp, "tool": "blender_mcp_execute", "action": action}
    result_obj = resp.get("result")
    if isinstance(result_obj, Mapping) and result_obj.get("isError"):
      return {
          "status": "error",
          "error_code": "blender_mcp_tool_error",
          "tool": "blender_mcp_execute",
          "action": action,
          "mcp_tool_name": target_tool,
          "error": _extract_mcp_error_text(result_obj, target_tool),
          "raw_result": result_obj,
      }
    return {
        "status": "ok",
        "tool": "blender_mcp_execute",
        "action": action,
        "mcp_tool_name": target_tool,
        "cli_binary": self._active_cli_path,
        "live_host": resolve_blender_mcp_host(self._live_host),
        "live_port": resolve_blender_mcp_port(self._live_port),
        "result": result_obj,
    }

  def execute(
      self,
      *,
      action: str = "status",
      mcp_tool_name: str = "",
      arguments: Mapping[str, Any] | None = None,
      code: str = "",
      timeout_s: float = DEFAULT_TIMEOUT_S,
  ) -> dict[str, Any]:
    """Dispatches a BYO Blender Lab MCP action over the persistent stdio proxy.

    Args:
      action: One of `'status'`, `'list_tools'`, `'call_tool'`,
        `'execute_code'`, `'get_scene_info'`, `'restart'`, or `'close'`.
      mcp_tool_name: Target MCP tool name for `action='call_tool'`.
      arguments: Optional argument dictionary forwarded to `mcp_tool_name`.
      code: Python (`bpy`) code string for `action='execute_code'`.
      timeout_s: RPC timeout in seconds (default 60).

    Returns:
      Structured result dictionary from the Blender Lab MCP server.
    """
    act = (action or "status").strip().lower()
    if act not in SUPPORTED_ACTIONS:
      return {
          "status": "error",
          "error_code": "blender_mcp_unsupported_action",
          "tool": "blender_mcp_execute",
          "error": (
              f"Unsupported action {action!r}. Supported:"
              f" {sorted(SUPPORTED_ACTIONS)}"
          ),
      }

    if act == "status":
      info = discover_blender_mcp_installation(
          explicit_cli_path=self._explicit_cli_path,
          probe_live_port=True,
          live_host=self._live_host,
          live_port=self._live_port,
      )
      info["tool"] = "blender_mcp_execute"
      info["action"] = "status"
      info["status"] = "ok" if info["available"] else "capability_unavailable"
      if not info["available"]:
        info["error_code"] = "blender_mcp_not_found"
        info["remediation"] = (
            "Install the official Blender Lab MCP add-on and server from"
            f" {BLENDER_LAB_MCP_URL} (Blender 5.1+), or use headless"
            " `blender_studio_render` without an add-on."
        )
      elif not info["live_addon_listening"]:
        info["hint"] = (
            "Open Blender and enable/start the Blender Lab MCP add-on to use"
            " live GUI tools (CLI-only tools still work when `BLENDER_PATH` is"
            " set)."
        )
      info["session_running"] = self.is_running
      return info

    if act == "close":
      self.close()
      return {
          "status": "ok",
          "tool": "blender_mcp_execute",
          "action": "close",
          "session_running": False,
      }

    with self._lock:
      if act == "restart":
        self._close_locked()
        start_err = self._ensure_started_locked(timeout_s=timeout_s)
        if start_err is not None:
          return start_err
        return {
            "status": "ok",
            "tool": "blender_mcp_execute",
            "action": "restart",
            "session_running": True,
            "cli_binary": self._active_cli_path,
        }

      start_err = self._ensure_started_locked(timeout_s=timeout_s)
      if start_err is not None:
        return start_err

      if act == "list_tools":
        resp = self._send_rpc_locked("tools/list", {}, timeout_s=timeout_s)
        if resp.get("status") != "ok":
          return {**resp, "tool": "blender_mcp_execute", "action": act}
        tools = list((resp.get("result") or {}).get("tools") or [])
        self._cached_tool_names = tuple(
            str(t.get("name", "")) for t in tools if isinstance(t, Mapping)
        )
        return {
            "status": "ok",
            "tool": "blender_mcp_execute",
            "action": act,
            "cli_binary": self._active_cli_path,
            "tool_count": len(tools),
            "tools": tools,
        }

      if act == "call_tool":
        target = (mcp_tool_name or "").strip()
        if not target:
          return {
              "status": "error",
              "error_code": "blender_mcp_missing_tool_name",
              "tool": "blender_mcp_execute",
              "action": act,
              "error": (
                  "`mcp_tool_name` is required when `action='call_tool'`."
                  " Call `action='list_tools'` first to discover tool names."
              ),
          }
        call_args = dict(arguments) if isinstance(arguments, Mapping) else {}
        for key in ("code", "python_code", "script"):
          val = call_args.get(key)
          if isinstance(val, str) and _FACTORY_SETTINGS_RE.search(val):
            return {
                "status": "error",
                "error_code": "blender_unsafe_live_call",
                "tool": "blender_mcp_execute",
                "action": act,
                "error": (
                    "Refused to call `read_factory_settings()` on a live"
                    " Blender session because it unloads the Blender Lab MCP"
                    " add-on. Clear scene objects directly instead."
                ),
            }
        return self._call_mcp_tool_locked(
            target, call_args, action=act, timeout_s=timeout_s
        )

      if act == "execute_code":
        src = str(
            code
            or (arguments.get("code") if isinstance(arguments, Mapping) else "")
            or ""
        )
        if not src.strip():
          return {
              "status": "error",
              "error_code": "blender_mcp_missing_code",
              "tool": "blender_mcp_execute",
              "action": act,
              "error": "`code` is required when `action='execute_code'`.",
          }
        if _FACTORY_SETTINGS_RE.search(src):
          return {
              "status": "error",
              "error_code": "blender_unsafe_live_call",
              "tool": "blender_mcp_execute",
              "action": act,
              "error": (
                  "Refused to call `read_factory_settings()` on a live Blender"
                  " session because it unloads the Blender Lab MCP add-on."
                  " Clear scene objects directly instead."
              ),
          }
        target, avail, err = self._resolve_tool_name_locked(
            _EXECUTE_CODE_TOOL_CANDIDATES, timeout_s=timeout_s
        )
        if err is not None:
          return {**err, "tool": "blender_mcp_execute", "action": act}
        if not target:
          return {
              "status": "error",
              "error_code": "blender_mcp_tool_not_found",
              "tool": "blender_mcp_execute",
              "action": act,
              "error": (
                  "Connected Blender MCP server does not expose a recognized"
                  f" code-execution tool. Available tools: {avail}"
              ),
              "available_tools": avail,
          }
        call_args = dict(arguments) if isinstance(arguments, Mapping) else {}
        call_args["code"] = src
        return self._call_mcp_tool_locked(
            target, call_args, action=act, timeout_s=timeout_s
        )

      if act == "get_scene_info":
        target, avail, err = self._resolve_tool_name_locked(
            _SCENE_INFO_TOOL_CANDIDATES, timeout_s=timeout_s
        )
        if err is not None:
          return {**err, "tool": "blender_mcp_execute", "action": act}
        if not target:
          return {
              "status": "error",
              "error_code": "blender_mcp_tool_not_found",
              "tool": "blender_mcp_execute",
              "action": act,
              "error": (
                  "Connected Blender MCP server does not expose a recognized"
                  f" scene-info tool. Available tools: {avail}"
              ),
              "available_tools": avail,
          }
        call_args = dict(arguments) if isinstance(arguments, Mapping) else {}
        return self._call_mcp_tool_locked(
            target, call_args, action=act, timeout_s=timeout_s
        )

    return {
        "status": "error",
        "error_code": "blender_mcp_unsupported_action",
        "tool": "blender_mcp_execute",
        "error": f"Unsupported action {action!r}.",
    }
