"""Thin stateful harness and Windows STA COM worker daemon for CATIA V5 & 3DEXPERIENCE 2026x.

Provides `CatiaStatefulSession` (6 focused MCP tools) and the embedded Windows
HTTP worker daemon (`CATIA_WINDOWS_WORKER_DAEMON_PY`) supporting both:
  1. **Dassault Systemes CATIA V5** (`CNEXT.exe`, `CATIA.Application` COM).
  2. **Dassault Systemes 3DEXPERIENCE / CATIA 2026x** (`3DEXPERIENCE.exe`,
     `CATIA.Application` / `INFITF` COM automation).

Key safety invariants:
  - Dedicated collision-free port range (`19850..19853` Cloudtop, `9850..9853`
    Windows remote, `29850..29853` XBox).
  - STA-serialized COM execution thread with JSON-safe result sanitization on
    the STA thread and Win32 modal dialog enumeration on timeout.
  - Non-destructive live session safety: never kills user-owned `CNEXT.exe` or
    `3DEXPERIENCE.exe`, saves/restores active document & display alerts in
    `try`/`finally`, and isolates closed/read-only `.CATPart`/`.CATProduct`/
    `.3dxml` files in a working copy.
  - Bounded execution timeouts: default 60s, hard ceiling 240s (below the 300s
    MCP watchdog).
"""

from __future__ import annotations

import ast
import base64
from collections.abc import Callable, Mapping, Sequence
import contextlib
import dataclasses
import hashlib
import os
import pathlib
import tempfile
from typing import Any
import urllib.error
import urllib.request
import zlib

# pylint: disable=g-import-not-at-top
try:
  from absl import logging  # type: ignore[import-not-found]
except ImportError:
  import logging as std_logging

  logging = std_logging.getLogger("gemcad.catia")  # type: ignore[assignment]

try:
  from _unused_pkg.third_party.host_sdk.sdk.py import types  # type: ignore[import-not-found]
except ImportError:
  types = None  # type: ignore[assignment]

try:
  from tool_harness import daemon_http_core  # type: ignore[import-not-found]
except ImportError:
  import sys as _dhc_sys

  _dhc_sys.path.append(os.path.dirname(os.path.abspath(__file__)))
  import daemon_http_core  # type: ignore[import-not-found,no-redef]
# pylint: enable=g-import-not-at-top


def _catia_loopback_headers() -> dict[str, str]:
  """Returns `X-GemCAD-Token` headers for CATIA daemon calls."""
  return daemon_http_core.loopback_auth_headers(
      env_keys=(
          "GEMCAD_CATIA_DAEMON_TOKEN",
          "GEMCAD_DAEMON_TOKEN",
          "GEMCAD_LOOPBACK_TOKEN",
      )
  )


_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

DEFAULT_WORKER_PORTS: tuple[int, ...] = (19850, 19851, 19852, 19853)
DEFAULT_REMOTE_BASE_PORT = 9850
DEFAULT_XBOX_PORTS: tuple[int, ...] = (29850, 29851, 29852, 29853)
DEFAULT_EXEC_TIMEOUT_S = 60.0
MAX_EXEC_TIMEOUT_CEILING_S = 240.0
MIN_EXEC_TIMEOUT_S = 5.0
DEFAULT_HEALTH_TIMEOUT_S = 3.0
MAX_TEMP_EXPORT_FETCH_BYTES = 32 * 1024 * 1024


def _sanitize_temp_export_filename(raw_name: str) -> str:
  """Returns a safe plain basename or empty string if traversal/invalid."""
  cleaned = str(raw_name or "").strip()
  if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned:
    return ""
  leaf = pathlib.Path(cleaned).name
  if not leaf or leaf != cleaned or leaf in (".", ".."):
    return ""
  return leaf


CATIA_NATIVE_EXTENSIONS: frozenset[str] = frozenset({
    ".catpart",
    ".catproduct",
    ".catdrawing",
    ".catprocess",
    ".catmaterial",
    ".3dxml",
    ".cgr",
})

CATIA_COM_PROGIDS: tuple[str, ...] = (
    "CATIA.Application",
    "CATIA.Application.1",
)

CATIA_PROCESS_NAMES: tuple[str, ...] = (
    "CNEXT.exe",
    "3DEXPERIENCE.exe",
    "CATIA.exe",
)

LOCK_DIR = (
    "/tmp/catia_worker_pool_locks"
    if os.name != "nt"
    else os.path.join(tempfile.gettempdir(), "catia_worker_pool_locks")
)

_GENERIC_USERS: frozenset[str] = frozenset({
    "",
    "user",
    "root",
    "nobody",
    "administrator",
    "system",
})
_DESTRUCTIVE_LIVE_TOKENS: tuple[tuple[str, str], ...] = (
    (".quit(", "Calling `.Quit()` on a live CATIA session is blocked."),
    ("taskkill", "Invoking `taskkill` on CATIA processes is blocked."),
    ("stop-process", "Invoking `Stop-Process` on CATIA processes is blocked."),
    ("os.kill", "Invoking `os.kill` on CATIA processes is blocked."),
    (
        "plmpropagateservice",
        (
            "Automated ENOVIA PLM save/propagate on a live session is blocked;"
            " keep PLM saves manual."
        ),
    ),
    (
        ".propagate(",
        (
            "Automated ENOVIA PLM `.Propagate()` on a live session is blocked;"
            " keep PLM saves manual."
        ),
    ),
)


def _resolve_function_call_timeout_seconds(default: int = 3600) -> int:
  """Resolves Antigravity function_call_timeout_seconds from env or default."""
  return daemon_http_core.resolve_function_call_timeout_seconds(default)


def resolve_bounded_timeout(
    raw: Any,
    *,
    default_s: float = DEFAULT_EXEC_TIMEOUT_S,
    max_s: float = MAX_EXEC_TIMEOUT_CEILING_S,
    minimum_s: float = MIN_EXEC_TIMEOUT_S,
) -> float:
  """Clamps a caller-supplied timeout into `[minimum_s, max_s]`."""
  return daemon_http_core.resolve_bounded_timeout(
      raw, default_s=default_s, max_s=max_s, minimum_s=minimum_s
  )


def resolve_caller_ldap(explicit_user: str = "") -> str:
  """Resolves the corporate LDAP username of whoever is running the session."""
  return daemon_http_core.resolve_caller_ldap(
      explicit_user,
      env_keys=(
          "GEMCAD_CLIENT_USER",
          "BORG_USER",
          "SUDO_USER",
          "LOGNAME",
          "USER",
          "USERNAME",
      ),
      generic_users=_GENERIC_USERS,
      probe_paths=False,
  )


def analyze_catia_automation_hints(
    code: str,
    *,
    language: str = "python",
    protect_user_session: bool = False,
) -> dict[str, Any]:
  """Runs lightweight static checks and CATIA COM API hints on automation code.

  Args:
    code: Python `win32com` or CATScript source code.
    language: `'python'` or `'catscript'`.
    protect_user_session: When True, flags destructive termination calls.

  Returns:
    Dictionary with `ok`, `syntax_error`, `blocked_reason`, and `hints`.
  """
  lang = (language or "python").strip().lower()
  hints: list[str] = []
  blocked_reason = ""
  lowered = (code or "").lower()

  if protect_user_session:
    for token, reason in _DESTRUCTIVE_LIVE_TOKENS:
      if token in lowered:
        blocked_reason = reason
        break

  if lang == "python":
    try:
      tree = ast.parse(code or "", filename="<catia_automation>")
      compile(tree, "<catia_automation>", "exec")
    except SyntaxError as exc:
      return {
          "ok": False,
          "syntax_error": (
              f"SyntaxError at line {exc.lineno}, col {exc.offset}: {exc.msg}"
          ),
          "blocked_reason": blocked_reason,
          "hints": [
              "Fix Python syntax errors before sending code to the CATIA STA"
              " worker."
          ],
      }
    if ".item(0)" in lowered:
      hints.append(
          "CATIA COM collections (Documents, Bodies, Parameters, Products) use"
          " 1-based indexing (`Item(1)` rather than `Item(0)`)."
      )
    if "win32com.client.dispatch(" in lowered:
      hints.append(
          "Prefer the pre-bound `catia` / `active_doc` variables provided on"
          " the STA thread instead of creating a new `Dispatch` instance."
      )
    if "part.update()" not in lowered and any(
        tok in lowered for tok in ("addnewpad", "addnewpocket", "addnewshaft")
    ):
      hints.append(
          "Call `part.Update()` after creating or modifying PartDesign features"
          " so B-Rep geometry and mass properties refresh."
      )
    if (
        'getsessionservice("search")' in lowered
        or "getsessionservice('search')" in lowered
        or "databasesearch" in lowered
    ):
      hints.append(
          "Synchronous ENOVIA `DatabaseSearch.Search()` inside the STA COM"
          " worker can block on 3DEXPERIENCE server queries; add narrow"
          " attribute criteria (`SetAttributeCriterion`), check open"
          " `catia.Documents` first, and pass an explicit `timeout_s` >= 120."
      )

  return {
      "ok": not blocked_reason,
      "syntax_error": "",
      "blocked_reason": blocked_reason,
      "hints": hints,
  }


def _try_flock_nb(fd_obj: Any) -> bool:
  """Acquires a non-blocking exclusive advisory file lock."""
  return daemon_http_core.try_flock_nb(fd_obj)


def _funlock(fd_obj: Any) -> None:
  """Releases an advisory file lock across POSIX and Windows."""
  daemon_http_core.funlock(fd_obj)


@dataclasses.dataclass
class _FallbackCustomizationSpec:
  provider_name: str = ""
  tools: Sequence[Callable[..., Any]] = ()
  strict_argument_validation: bool = False
  function_call_timeout_seconds: int = _resolve_function_call_timeout_seconds()


def _stamp_catia_daemon_version(daemon_src: str) -> tuple[str, str]:
  """Normalizes, hashes, and stamps `DAEMON_VERSION` idempotently."""
  stamped_src, _, daemon_hash = daemon_http_core.stamp_daemon_version(
      daemon_src,
      "v1_gemcad_catia_",
      "v1_gemcad_catia_placeholder",
  )
  return stamped_src, daemon_hash


CATIA_WINDOWS_WORKER_DAEMON_PY, CATIA_DAEMON_VERSION = (
    daemon_http_core.load_and_stamp_pool_daemon(
        __file__,
        "catia_pool_daemon.py",
        "v1_gemcad_catia_",
        "v1_gemcad_catia_placeholder",
    )
)


def _http_get_worker_health(
    port: int, timeout_s: float = DEFAULT_HEALTH_TIMEOUT_S
) -> dict[str, Any] | None:
  """Queries loopback CATIA worker `/health` with TCP fast-fail."""
  return daemon_http_core.probe_http_health_json(
      _LOOPBACK_OPENER,
      port,
      headers=_catia_loopback_headers(),
      timeout_s=timeout_s,
  )


class CatiaStatefulSession:
  """Thin 6-tool stateful client for Dassault CATIA V5 & 3DEXPERIENCE 2026x.

  Attributes:
    worker_ports: Loopback TCP ports for CATIA worker pool slots.
    lock_dir: Directory storing exclusive per-slot advisory locks.
    scratch_dir: Owner-only local scratch directory for session artifacts.
    preferred_slot: Optional 0-based slot preference (`-1` for auto).
    client_user: Resolved corporate LDAP of the caller.
    windows_host: Paired Windows workstation hostname, if configured.
    is_local_windows: True when running natively on Windows.
    leased_slot: Currently leased slot index (`-1` when unleased).
    leased_port: Currently leased loopback port (`0` when unleased).
    active_document_path: Last known CATIA active document path.
    active_document_name: Last known CATIA active document display name.
    active_mode: Current attachment mode (`idle`, `attach_live`, `working_copy`,
      `in_place`).
    protect_user_session: True when guarding a user-owned live CATIA session.
  """

  def __init__(
      self,
      *,
      worker_ports: Sequence[int] = DEFAULT_WORKER_PORTS,
      lock_dir: str = LOCK_DIR,
      scratch_dir: str = "",
      preferred_slot: int = -1,
      client_user: str = "",
      windows_host: str = "",
      is_local_windows: bool = False,
  ) -> None:
    """Initializes the CATIA stateful session client."""
    self.worker_ports: tuple[int, ...] = tuple(int(p) for p in worker_ports)
    self.lock_dir: str = lock_dir or LOCK_DIR
    self.client_user: str = resolve_caller_ldap(client_user)
    self.windows_host: str = (windows_host or "").strip()
    self.is_local_windows: bool = bool(is_local_windows or os.name == "nt")
    if scratch_dir.strip():
      base_dir = pathlib.Path(scratch_dir).expanduser()
    else:
      base_dir = (
          pathlib.Path(tempfile.gettempdir())
          / f"gemcad_catia_{self.client_user}"
      )
    base_dir.mkdir(parents=True, exist_ok=True)
    self.scratch_dir: str = str(base_dir)
    self.preferred_slot: int = int(preferred_slot)
    self.leased_slot: int = -1
    self.leased_port: int = 0
    self._lock_fd: Any = None
    self.active_document_path: str = ""
    self.active_document_name: str = ""
    self.active_mode: str = "idle"
    self.protect_user_session: bool = False

  def _release_lock(self) -> None:
    if self._lock_fd is not None:
      _funlock(self._lock_fd)
      with contextlib.suppress(OSError):
        self._lock_fd.close()
      self._lock_fd = None

  def _ensure_lease(self) -> int:
    """Acquires an exclusive lock on the first healthy CATIA worker port."""
    if self.leased_port > 0:
      if (
          _http_get_worker_health(
              self.leased_port, timeout_s=DEFAULT_HEALTH_TIMEOUT_S
          )
          is not None
      ):
        return self.leased_port
      self._release_lock()
      self.leased_slot = -1
      self.leased_port = 0

    os.makedirs(self.lock_dir, exist_ok=True)
    slot_indices = list(range(len(self.worker_ports)))
    if 0 <= self.preferred_slot < len(self.worker_ports):
      slot_indices.remove(self.preferred_slot)
      slot_indices.insert(0, self.preferred_slot)

    for idx in slot_indices:
      port = int(self.worker_ports[idx])
      health = _http_get_worker_health(port, timeout_s=DEFAULT_HEALTH_TIMEOUT_S)
      if health is None or health.get("status") != "ok":
        continue
      lock_path = os.path.join(self.lock_dir, f"slot_{idx}_{port}.lock")
      try:
        fd = open(lock_path, "a+", encoding="utf-8")
      except OSError:
        continue
      if not _try_flock_nb(fd):
        fd.close()
        continue
      self._lock_fd = fd
      self.leased_slot = idx
      self.leased_port = port
      return port
    return 0

  def _unreachable_response(
      self, action: str, detail: str = ""
  ) -> dict[str, Any]:
    """Builds structured `needs_ssh_reconnect` or `worker_unreachable` reply."""
    if not self.is_local_windows and self.windows_host:
      return {
          "status": "needs_ssh_reconnect",
          "ok": False,
          "needs_ssh_reconnect": True,
          "uplink_disconnected": True,
          "windows_host": self.windows_host,
          "windows_reconnect_command": "gemcad-connect",
          "error": (
              f"CATIA Windows worker on {self.windows_host} is unreachable"
              f" for {action!r}"
              + (f" ({detail})" if detail else "")
              + ". Run `gemcad-connect` in Windows PowerShell or Command"
              " Prompt."
          ),
          "remediation": (
              "Run `gemcad-connect` on Windows (or `gemcad_setup(adapter="
              "'catia')`) to connect and deploy the CATIA STA worker daemon."
          ),
      }
    unpaired = not self.is_local_windows and not self.windows_host
    out: dict[str, Any] = {
        "status": "worker_unreachable",
        "ok": False,
        "worker_ports": list(self.worker_ports),
        "error": (
            f"No reachable CATIA worker slots on ports {self.worker_ports}"
            f" for {action!r}"
            + (f" ({detail})" if detail else "")
            + "."
        ),
        "remediation": (
            "Run `gemcad_setup(adapter='catia')` to deploy the CATIA Windows"
            " STA worker daemon."
        ),
    }
    if unpaired:
      out["needs_setup"] = True
      out["error_code"] = "needs_setup"
    return out

  def _rpc(
      self,
      action: str,
      payload: Mapping[str, Any] | None = None,
      *,
      timeout_s: float = DEFAULT_EXEC_TIMEOUT_S,
  ) -> dict[str, Any]:
    """Dispatches a JSON RPC request to the leased CATIA Windows worker."""
    eff_timeout = resolve_bounded_timeout(timeout_s)
    port = self._ensure_lease()
    if port <= 0:
      return self._unreachable_response(action)

    req_body = dict(payload or {})
    req_body["action"] = action
    req_body["timeout_s"] = eff_timeout
    ok, res, health_diag = daemon_http_core.loopback_http_json_request(
        _LOOPBACK_OPENER,
        port,
        "/rpc",
        method="POST",
        payload=req_body,
        headers=_catia_loopback_headers(),
        timeout_s=eff_timeout + 5.0,
        health_timeout_s=5.0,
        parse_http_error_json=False,
    )
    if ok:
      if isinstance(res, dict):
        res.setdefault("leased_port", port)
        res.setdefault("leased_slot", self.leased_slot)
        return res
      return {"status": "ok", "result": res, "leased_port": port}
    exc = res.get("exc")
    if not res.get("timed_out"):
      logging.warning(
          "CATIA worker RPC %s on port %s failed: %s", action, port, exc
      )
      return self._unreachable_response(action, str(exc))
    return {
        "status": "timeout",
        "ok": False,
        "error_code": "catia_rpc_timeout",
        "timed_out": True,
        "leased_port": port,
        "action": action,
        "timeout_s": eff_timeout,
        "worker_health": health_diag,
        "error": (
            f"CATIA RPC {action!r} timed out after {eff_timeout:.1f}s"
            f" (worker /health reachable={bool(health_diag)}): {exc}"
        ),
        "remediation": (
            "Check CATIA V5 / 3DEXPERIENCE on Windows for open modal dialogs"
            " or long rebuilds, or verify the GemCAD uplink via"
            " `gemcad-connect`."
        ),
    }

  def catia_session_info(self) -> dict[str, Any]:
    """Returns CATIA V5 / 3DEXPERIENCE worker status, mode, and active document."""
    res = self._rpc("session_info", timeout_s=10.0)
    res.setdefault("daemon_version", CATIA_DAEMON_VERSION)
    res.setdefault("client_user", self.client_user)
    res.setdefault("scratch_dir", self.scratch_dir)
    res.setdefault("worker_ports", list(self.worker_ports))
    return res

  def catia_entitlement_audit(self) -> dict[str, Any]:
    """Audits CATIA V5 (`CNEXT.exe`) / 3DEXPERIENCE install, COM ProgIDs, and DSLS/RLM licenses."""
    res = self._rpc("entitlement_audit", timeout_s=15.0)
    res.setdefault("supported_progids", list(CATIA_COM_PROGIDS))
    res.setdefault("supported_processes", list(CATIA_PROCESS_NAMES))
    return res

  def catia_list_windows_sessions_and_projects(
      self,
      project_dir: str = "",
  ) -> dict[str, Any]:
    """Lists open CATIA V5/3DEXPERIENCE sessions and project files.

    Args:
      project_dir: Directory to scan for CATIA files.

    Returns:
      Dictionary of running processes, dialogs, and CATIA project files.
    """
    return self._rpc(
        "list_sessions_and_projects",
        {"project_dir": project_dir},
        timeout_s=15.0,
    )

  def catia_attach_or_open_project(
      self,
      project_path: str = "",
      mode: str = "attach_live",
      allow_launch: bool = False,
  ) -> dict[str, Any]:
    """Attaches to live CATIA (`attach_live`), opens a safe `working_copy` or `in_place`, or detaches (`detach`).

    Args:
      project_path: Path to `.CATPart`, `.CATProduct`, `.3dxml`, or
        `.CATDrawing` file (optional for `attach_live` or `detach`).
      mode: `'attach_live'`, `'working_copy'`, `'in_place'`, or `'detach'`.
      allow_launch: If True and no CATIA instance is running in non-live mode,
        allows launching via COM `Dispatch`.

    Returns:
      Attachment result dictionary with active mode and document metadata.
    """
    eff_mode = (mode or "attach_live").strip().lower()
    if eff_mode not in ("attach_live", "working_copy", "in_place", "detach"):
      return {
          "status": "error",
          "ok": False,
          "error": (
              f"Unsupported mode {mode!r}; expected 'attach_live',"
              " 'working_copy', 'in_place', or 'detach'."
          ),
      }
    res = self._rpc(
        "attach_or_open",
        {
            "project_path": project_path,
            "mode": eff_mode,
            "allow_launch": bool(allow_launch),
        },
        timeout_s=45.0,
    )
    if res.get("status") == "ok":
      if eff_mode == "detach":
        self.active_mode = "idle"
        self.protect_user_session = False
        self.active_document_name = ""
        self.active_document_path = ""
        self.close()
      else:
        self.active_mode = str(res.get("mode") or eff_mode)
        self.protect_user_session = bool(
            res.get("protect_user_session", eff_mode == "attach_live")
        )
        self.active_document_name = str(res.get("active_document_name") or "")
        self.active_document_path = str(res.get("active_document_path") or "")
    return res

  def catia_execute_automation(
      self,
      code: str,
      language: str = "python",
      timeout_s: float = DEFAULT_EXEC_TIMEOUT_S,
      restore_state: bool = True,
  ) -> dict[str, Any]:
    """Executes Python `win32com` or `CATScript` automation on the CATIA STA COM thread.

    Args:
      code: Python script (with `catia`, `active_doc`, `result` globals) or
        `CATScript` source code.
      language: `'python'` (default) or `'catscript'`.
      timeout_s: Bounded timeout in seconds (default 60s, ceiling 240s).
      restore_state: If True, restores `ActiveDocument` and `DisplayFileAlerts`
        in a `finally` block after execution.

    Returns:
      JSON-safe execution result dictionary from the CATIA STA worker.
    """
    analysis = analyze_catia_automation_hints(
        code,
        language=language,
        protect_user_session=self.protect_user_session,
    )
    if analysis["syntax_error"]:
      return {
          "status": "error",
          "ok": False,
          "preflight_lint_failed": True,
          "error_code": "syntax_error",
          "error": analysis["syntax_error"],
          "hints": analysis["hints"],
      }
    if analysis["blocked_reason"]:
      return {
          "status": "blocked_user_session_guard",
          "ok": False,
          "error": analysis["blocked_reason"],
          "hints": analysis["hints"],
      }
    eff_timeout = resolve_bounded_timeout(timeout_s)
    res = self._rpc(
        "execute_automation",
        {
            "code": code,
            "language": (language or "python").strip().lower(),
            "restore_state": bool(restore_state),
        },
        timeout_s=eff_timeout,
    )
    if analysis["hints"]:
      res.setdefault("api_hints", analysis["hints"])
    return res

  def fetch_temp_export(
      self,
      filename: str,
      local_dest_path: str | pathlib.Path,
      *,
      compress: bool = True,
      timeout_s: float = 30.0,
  ) -> dict[str, Any]:
    """Fetches a staged temp export from the Windows CATIA daemon with SHA-256 verification."""
    res = self._rpc(
        "fetch_temp_export",
        {"filename": str(filename or "").strip(), "compress": bool(compress)},
        timeout_s=timeout_s,
    )
    if res.get("status") != "ok":
      return res
    raw_b64 = str(res.get("data_b64") or "")
    expected_sha = str(res.get("sha256") or "").strip().lower()
    if not raw_b64 or not expected_sha:
      return {
          "status": "error",
          "ok": False,
          "error_code": "invalid_export_payload",
          "error": "CATIA daemon returned incomplete temp export payload.",
      }
    try:
      wire_bytes = base64.b64decode(raw_b64.encode("ascii"))
      if res.get("compressed"):
        decomp = zlib.decompressobj()
        file_bytes = decomp.decompress(
            wire_bytes, MAX_TEMP_EXPORT_FETCH_BYTES + 1
        )
        if (
            len(file_bytes) > MAX_TEMP_EXPORT_FETCH_BYTES
            or decomp.unconsumed_tail
        ):
          return {
              "status": "error",
              "ok": False,
              "error_code": "export_payload_too_large",
              "error": (
                  f"Decompressed CATIA temp export {filename!r} exceeds"
                  f" {MAX_TEMP_EXPORT_FETCH_BYTES} byte limit."
              ),
          }
      else:
        if len(wire_bytes) > MAX_TEMP_EXPORT_FETCH_BYTES:
          return {
              "status": "error",
              "ok": False,
              "error_code": "export_payload_too_large",
              "error": (
                  f"CATIA temp export {filename!r} exceeds"
                  f" {MAX_TEMP_EXPORT_FETCH_BYTES} byte limit."
              ),
          }
        file_bytes = wire_bytes
    except (ValueError, zlib.error) as exc:
      return {
          "status": "error",
          "ok": False,
          "error_code": "corrupt_export_payload",
          "error": f"Failed to decode CATIA temp export {filename!r}: {exc}",
      }
    actual_sha = hashlib.sha256(file_bytes).hexdigest().lower()
    if actual_sha != expected_sha:
      return {
          "status": "error",
          "ok": False,
          "error_code": "export_sha256_mismatch",
          "error": (
              f"SHA-256 mismatch transferring {filename!r}:"
              f" expected {expected_sha}, got {actual_sha}."
          ),
      }
    dest = pathlib.Path(local_dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_dest = dest.with_name(f".{dest.name}.part")
    tmp_dest.write_bytes(file_bytes)
    tmp_dest.replace(dest)
    return {
        "status": "ok",
        "local_path": str(dest),
        "filename": str(res.get("filename") or filename),
        "size_bytes": len(file_bytes),
        "wire_bytes": len(wire_bytes),
        "sha256": actual_sha,
    }

  def catia_inspect_and_export(
      self,
      export_format: str = "",
      export_path: str = "",
      capture_image_path: str = "",
      local_export_dir: str = "",
      capture_temp_image: bool = False,
      timeout_s: float = DEFAULT_EXEC_TIMEOUT_S,
  ) -> dict[str, Any]:
    """Inspects CATIA part/product tree, bounding box, and mass properties, and optionally exports STEP/STL/3DXML or a viewport PNG.

    Args:
      export_format: Optional export format (`'step'`, `'stl'`, `'3dxml'`).
      export_path: Destination Windows path when `export_format` is set. When
        omitted with `export_format` set, stages in Windows temp and transfers
        back to `local_export_dir` (or session `scratch_dir`) with SHA-256
        check.
      capture_image_path: Optional destination Windows PNG path for viewport
        capture.
      local_export_dir: Optional local destination directory on the client host
        for transferred STEP/STL/3DXML/PNG exports.
      capture_temp_image: If True and `capture_image_path` is empty, captures a
        viewport PNG into Windows temp and transfers it locally.
      timeout_s: Bounded timeout in seconds (default 60s, ceiling 240s).

    Returns:
      Inspection dictionary with tree, mass properties, and export paths.
    """
    eff_timeout = resolve_bounded_timeout(timeout_s)
    eff_fmt = (export_format or "").strip().lower()
    eff_exp_path = (export_path or "").strip()
    eff_cap_path = (capture_image_path or "").strip()
    stage_temp_exp = bool(eff_fmt and not eff_exp_path)
    stage_temp_cap = bool(capture_temp_image and not eff_cap_path)
    res = self._rpc(
        "inspect_and_export",
        {
            "export_format": eff_fmt,
            "export_path": eff_exp_path,
            "stage_in_temp_export": stage_temp_exp,
            "capture_image_path": eff_cap_path,
            "capture_temp_image": stage_temp_cap,
        },
        timeout_s=eff_timeout,
    )
    if res.get("status") == "ok":
      if res.get("doc_path"):
        self.active_document_path = str(res["doc_path"])
      if res.get("doc_name"):
        self.active_document_name = str(res["doc_name"])
      dest_dir = pathlib.Path(local_export_dir.strip() or self.scratch_dir)
      raw_exp_name = str(res.get("temp_export_filename") or "").strip()
      if raw_exp_name:
        safe_exp_name = _sanitize_temp_export_filename(raw_exp_name)
        if not safe_exp_name:
          res["export_transfer_error"] = (
              "Rejected unsafe temp_export_filename from daemon:"
              f" {raw_exp_name!r}"
          )
        else:
          xfer = self.fetch_temp_export(
              safe_exp_name,
              dest_dir / safe_exp_name,
              timeout_s=min(eff_timeout, 60.0),
          )
          if xfer.get("status") == "ok":
            res["local_exported_path"] = xfer["local_path"]
            res["exported_sha256"] = xfer["sha256"]
            res["exported_size_bytes"] = xfer["size_bytes"]
          else:
            res["export_transfer_error"] = xfer.get("error", "")
      raw_cap_name = str(res.get("temp_capture_filename") or "").strip()
      if raw_cap_name:
        safe_cap_name = _sanitize_temp_export_filename(raw_cap_name)
        if not safe_cap_name:
          res["capture_transfer_error"] = (
              "Rejected unsafe temp_capture_filename from daemon:"
              f" {raw_cap_name!r}"
          )
        else:
          cap_xfer = self.fetch_temp_export(
              safe_cap_name,
              dest_dir / safe_cap_name,
              timeout_s=min(eff_timeout, 30.0),
          )
          if cap_xfer.get("status") == "ok":
            res["local_captured_image_path"] = cap_xfer["local_path"]
            res["captured_image_sha256"] = cap_xfer["sha256"]
          else:
            res["capture_transfer_error"] = cap_xfer.get("error", "")
    return res

  def as_gemcad_tool_list(self) -> tuple[Callable[..., Any], ...]:
    """Returns the 6 focused CATIA MCP tool callables."""
    return (
        self.catia_session_info,
        self.catia_entitlement_audit,
        self.catia_list_windows_sessions_and_projects,
        self.catia_attach_or_open_project,
        self.catia_execute_automation,
        self.catia_inspect_and_export,
    )

  def close(self) -> None:
    """Releases any held worker slot lock without touching CATIA processes."""
    self._release_lock()
    self.leased_slot = -1
    self.leased_port = 0


def build_catia_customization_spec(session: CatiaStatefulSession) -> Any:
  """Builds the 6-tool Antigravity `CustomizationSpec` for `CatiaStatefulSession`."""
  tools_list = session.as_gemcad_tool_list()
  spec_cls = (
      getattr(types, "CustomizationSpec", None)
      if types is not None
      else _FallbackCustomizationSpec
  )
  if spec_cls is None:
    spec_cls = _FallbackCustomizationSpec
  return spec_cls(
      provider_name="catia_tools",
      tools=tools_list,
      strict_argument_validation=False,
      function_call_timeout_seconds=_resolve_function_call_timeout_seconds(),
  )
