"""SolidWorks engineering tool adapter for GemCAD.

Dynamically wraps `tool_harness/sw_stateful_tools.py` so interactive Antigravity
sessions (for both Product Design / Mechanical Engineers and SWEs) and headless
training/eval runs (`run_cad_eval` and `run_vm_cad_eval`)
execute the exact same 13 shared stateful harness tools (`sw_session_info`,
`sw_addin_and_entitlement_audit`, `sw_new_or_open_document`,
`sw_execute_cad_python`, `sw_set_and_verify_material`,
`sw_inspect_brep_and_dfm`,
`sw_run_cosmos_fea`, `sw_assembly_motion_and_kinematics`, `sw_drawing_and_bom`,
`sw_optimize_parameters`, `sw_control_viewport`, `sw_render_inspection_pack`,
`sw_save_and_extract_dossier`) plus 4 hardware/PDM tools
(`sw_list_windows_sessions_and_projects`, `sw_attach_or_open_project`,
`sw_pdm_and_storage_status`, `sw_export_release_package`) = 17 `sw_*` tools,
worker pool ports, and `flock` slot locks without code drift.

Built on a thin SOLIDWORKS & COSMOSWorks COM API passthrough architecture (zero
custom Python PDE/CFD solvers or synthetic fallback numbers) with dynamic
per-client version, TypeLib, add-in DLL, and FlexNet license discovery
(`harness/sw_client_capabilities.py`), while supporting live attachment to
already-open desktop SolidWorks sessions, multi-part `.SLDASM` working copies,
`docs.local` Read-Only / Check-Out safety, and Agile `docs.local` `.STEP` releases.
"""

from __future__ import annotations

import base64
import collections
from collections.abc import Callable, Iterator, Mapping, Sequence
import contextlib
import ctypes
import dataclasses
import datetime
import email.message
import hmac
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
import importlib
import importlib.util
import io
import json
import math
import ntpath
import os
import pathlib
import queue
import re
import secrets
import shutil
import site
import struct
import sys
import tempfile
import threading
import time
import traceback
from typing import Any
import urllib.error
import urllib.request

import adapter_transport
import gemcad_uplink
import license_preflight
import registry
import script_loader
import secret_store
import transport_backends
import windows_bootstrap
from cad_checks import script_preflight


def _is_external_mode() -> bool:
  """Delegates to `registry.is_external_mode()`."""
  return registry.is_external_mode()


CLOUDTOP_PORTS: tuple[int, ...] = (18766, 18767, 18768, 18769)
CLOUDTOP_LOCK_DIR = adapter_transport.pool_lock_dir("sw", "cloudtop")
XBOX_PORTS: tuple[int, ...] = (28766, 28767, 28768, 28769)
XBOX_LOCK_DIR = adapter_transport.pool_lock_dir("sw", "xbox")
DEFAULT_IDLE_RELEASE_S = adapter_transport.DEFAULT_IDLE_RELEASE_S
_EXPLICIT_CAD_FILE_EXTS: tuple[str, ...] = (
    ".sldprt",
    ".sldasm",
    ".slddrw",
    ".step",
    ".stp",
    ".iges",
    ".igs",
    ".x_t",
    ".x_b",
)
_PDM_VAULT_NEW_FILE_WARNING = (
    "Path is inside a SOLIDWORKS PDM vault folder; creating new files inside a "
    "PDM vault folder is typically restricted by vault permissions. Use "
    "mode='working_copy' or a local non-PDM output folder."
)


def _safe_float(val: Any, default: float = 0.0) -> float:
  """Converts `val` to a finite `float` without raising on `None`, bool, or NaN/Inf."""
  if val is None or isinstance(val, bool):
    return default
  try:
    f_val = float(val)
    return f_val if math.isfinite(f_val) else default
  except (TypeError, ValueError, OverflowError):
    return default


def _opt_float(val: Any, default: float | None = None) -> float | None:
  """Converts `val` to optional finite `float`, returning `default` when `None`/NaN/Inf/invalid."""
  if val is None or isinstance(val, bool):
    return default
  if isinstance(val, str) and not val.strip():
    return default
  try:
    f_val = float(val)
    return f_val if math.isfinite(f_val) else default
  except (TypeError, ValueError, OverflowError):
    return default


def _safe_int(val: Any, default: int = 0) -> int:
  """Converts `val` to `int` without raising on `None`, bool, or NaN/Inf."""
  if val is None or isinstance(val, bool):
    return default
  if isinstance(val, int):
    return val
  try:
    f_val = float(val)
    return int(f_val) if math.isfinite(f_val) else default
  except (TypeError, ValueError, OverflowError):
    return default


_resolve_function_call_timeout_seconds = (
    adapter_transport.resolve_function_call_timeout_seconds
)


_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_SW_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_SW_STREAM_SIG = b"\x14\x00\x06\x00\x08\x00"
_SW_VERSION_TAGS = (
    b"\x00\x00\x00\x04",
    b"\x00\x00\x00\x05",
    b"\x00\x00\x00\x06",
    b"\x00\x00\x00\x07",
)


def discover_sw_stateful_tools_path(
    explicit_path: str = "",
) -> pathlib.Path | None:
  """Locates the freshest `sw_stateful_tools.py` across workspace and depot.

  Args:
    explicit_path: Optional explicit path to `sw_stateful_tools.py`; when empty,
      searches env overrides, sibling workspace, current `google3` root, Piper
      HEAD, and the plugin runtime fallback directory in `O(1)` without CitC
      globbing.

  Returns:
    Resolved `pathlib.Path` if found on disk, or None if none exist.
  """
  return adapter_transport.discover_stateful_tools_path(
      "sw_stateful_tools.py",
      env_var="GEMCAD_SW_TOOLS_PATH",
      explicit_path=explicit_path,
      caller_file=__file__,
      source_json_key="sw_tools_path",
      prefer_plugin_runtime_first=True,
  )


_SW_HOT_RELOAD_LOCAL = threading.local()


def is_sw_hot_reload_in_progress() -> bool:
  """Returns True only on the current thread during an explicit hot reload."""
  return bool(getattr(_SW_HOT_RELOAD_LOCAL, "active", False))


def load_sw_stateful_tools_module(
    explicit_path: str = "",
    force_reload: bool = False,
) -> tuple[Any, str]:
  """Loads `sw_stateful_tools` from disk or Blaze runfiles.

  Args:
    explicit_path: Optional override file path to load.
    force_reload: If True, forces loading directly from the on-disk source file
      even if `google3...sw_stateful_tools` was previously imported.

  Returns:
    Tuple of `(sw_stateful_tools_module, resolved_source_description)`.

  Raises:
    RuntimeError: If `sw_stateful_tools` cannot be imported or located.
  """
  if not force_reload:
    return adapter_transport.load_stateful_tools_module(
        "sw_stateful_tools",
        discover_fn=discover_sw_stateful_tools_path,
        logger_name="gemcad.sw",
        explicit_path=explicit_path,
        force_reload=False,
        dynamic_module_name="gemcad_dynamic_sw_stateful_tools",
    )
  prev_active = bool(getattr(_SW_HOT_RELOAD_LOCAL, "active", False))
  _SW_HOT_RELOAD_LOCAL.active = True
  try:
    return adapter_transport.load_stateful_tools_module(
        "sw_stateful_tools",
        discover_fn=discover_sw_stateful_tools_path,
        logger_name="gemcad.sw",
        explicit_path=explicit_path,
        force_reload=True,
        dynamic_module_name="gemcad_dynamic_sw_stateful_tools",
    )
  finally:
    _SW_HOT_RELOAD_LOCAL.active = prev_active


def verify_sw_2024_or_2025_bytes(raw_bytes: bytes) -> tuple[bool, str]:
  """Verifies OLE2 or SolidWorks 2024/2025 3DEXPERIENCE container headers.

  Args:
    raw_bytes: Binary `.SLDPRT` or `.SLDASM` payload bytes.

  Returns:
    Tuple of `(is_valid, detail_message)`.
  """
  size_b = len(raw_bytes)
  if size_b < 8_192:
    return False, f"File too small ({size_b} bytes < 8192 bytes minimum)."
  head = raw_bytes[:64]
  if head[:8] == _SW_OLE2_MAGIC:
    return True, f"Valid OLE2 Compound Document ({size_b} bytes)."
  is_mock = head.startswith(b"SOLIDWOR") or head.lstrip().startswith(b"{")
  if (
      len(head) >= 32
      and not is_mock
      and head[:4] != b"\x00\x00\x00\x00"
      and (head[4:8] in _SW_VERSION_TAGS or _SW_STREAM_SIG in head[8:64])
  ):
    return True, f"Valid SolidWorks 3DEXPERIENCE Container ({size_b} bytes)."
  return False, f"Unrecognized header magic {head[:14].hex()} ({size_b} bytes)."


def _is_local_win_pid_alive(pid: int) -> bool:
  """Checks whether OS process `pid` is still alive on local Windows."""
  if pid <= 0 or os.name != "nt":
    return True
  try:
    windll: Any = getattr(ctypes, "windll", None)
    if windll is None:
      return True
    handle = windll.kernel32.OpenProcess(0x1000, False, int(pid))
    if not handle:
      return False
    try:
      exit_code = ctypes.c_ulong(0)
      if windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
        return int(exit_code.value) == 259  # STILL_ACTIVE
      return True
    finally:
      windll.kernel32.CloseHandle(handle)
  except Exception:  # pylint: disable=broad-exception-caught
    return True


def _probe_slot_lock_held(lock_dir: str, slot_idx: int) -> bool:
  """Checks non-blockingly whether `worker_slot_<slot_idx>.lock` is held."""
  return adapter_transport.probe_slot_lock_held(
      lock_dir, slot_idx, create_dir=False
  )


class _ThreadLocalStreamProxy:
  """Stream proxy routing only active-thread writes to a capture buffer.

  Installed once on `sys.stdout` / `sys.stderr` by `_LocalWindowsComServer` so
  all threads outside an active STA `exec()` call pass straight through to the
  real stream, while STA-thread writes (including `print()`, `import sys`,
  `sw_com_helpers_runtime.py`, and imported modules) capture cleanly without
  corrupting concurrent MCP JSON-RPC stdout frames.
  """

  def __init__(
      self,
      real_stream: Any,
      *,
      local: threading.local | None = None,
  ) -> None:
    """Initializes the proxy around `real_stream`."""
    self._real_stream = real_stream
    self._local = threading.local() if local is None else local

  def _target(self) -> Any:
    override = getattr(self._local, "stream", None)
    return self._real_stream if override is None else override

  @contextlib.contextmanager
  def capture(self, buf: io.StringIO) -> Iterator[None]:
    """Routes writes on the current thread into `buf` for the block."""
    prev = getattr(self._local, "stream", None)
    self._local.stream = buf
    try:
      yield
    finally:
      if prev is None:
        try:
          del self._local.stream
        except AttributeError:
          # Thread-local override already cleared.
          pass
      else:
        self._local.stream = prev

  def write(self, data: str) -> int:
    target = self._target()
    if target is None:
      return 0
    return target.write(data)

  def writelines(self, lines: Any) -> None:
    target = self._target()
    if target is None:
      return
    target.writelines(lines)

  def flush(self) -> None:
    target = self._target()
    if target is None:
      return
    target.flush()

  def __getattr__(self, name: str) -> Any:
    target = self._target()
    if target is None:
      raise AttributeError(name)
    return getattr(target, name)


_STDIO_PROXY_LOCK = threading.Lock()
_STDOUT_CAPTURE_LOCAL = threading.local()
_STDERR_CAPTURE_LOCAL = threading.local()


def _ensure_thread_local_stdio_proxies() -> (
    tuple[_ThreadLocalStreamProxy, _ThreadLocalStreamProxy]
):
  """Ensures active `sys.stdout` and `sys.stderr` are wrapped in proxies."""
  with _STDIO_PROXY_LOCK:
    stdout_proxy = sys.stdout
    if not isinstance(stdout_proxy, _ThreadLocalStreamProxy):
      stdout_proxy = _ThreadLocalStreamProxy(
          stdout_proxy, local=_STDOUT_CAPTURE_LOCAL
      )
      sys.stdout = stdout_proxy  # type: ignore[assignment]
    stderr_proxy = sys.stderr
    if not isinstance(stderr_proxy, _ThreadLocalStreamProxy):
      stderr_proxy = _ThreadLocalStreamProxy(
          stderr_proxy, local=_STDERR_CAPTURE_LOCAL
      )
      sys.stderr = stderr_proxy  # type: ignore[assignment]
    return stdout_proxy, stderr_proxy


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "[::1]"})
_LOOPBACK_TOKEN_HEADER = "X-GemCAD-Token"
# Exec-namespace marker indicating the in-process bridge so shared `/exec`
# preambles keep runtime lookups inside the per-user staging directory.
_LOCAL_INPROC_BRIDGE_FLAG = "GEMCAD_LOCAL_INPROC_BRIDGE"
_STA_STARTUP_TIMEOUT_S = 10.0
_LOCAL_COM_SERVER_TOKENS_LOCK = threading.Lock()
_LOCAL_COM_SERVER_TOKENS: dict[int, str] = {}
_WIN_DRIVE_ROOT_RE = re.compile(r"^[a-zA-Z]:[\\/]*$")
_WIN_DRIVE_RELATIVE_RE = re.compile(r"^[a-zA-Z]:(?![\\/])")


class LocalComBridgeUnavailableError(RuntimeError):
  """Error indicating the in-process SolidWorks COM bridge is unavailable."""


def _local_com_auth_headers_for_port(port: int) -> dict[str, str]:
  """Returns bridge auth headers if `port` belongs to an active local bridge."""
  with _LOCAL_COM_SERVER_TOKENS_LOCK:
    token = _LOCAL_COM_SERVER_TOKENS.get(int(port))
  return {_LOOPBACK_TOKEN_HEADER: token} if token else {}


def _is_valid_port_str(port_part: str) -> bool:
  """Returns True when `port_part` is an ASCII TCP port number in 1..65535."""
  return (
      port_part.isascii()
      and port_part.isdigit()
      and 1 <= int(port_part) <= 65535
  )


def _extract_loopback_host(raw_host: str) -> str:
  """Returns the normalized host portion when `raw_host` has a valid format."""
  host = raw_host.strip().lower()
  if host.startswith("["):
    if host.endswith("]"):
      return host
    if "]:" in host:
      host_only, port_part = host.rsplit(":", 1)
      return host_only if _is_valid_port_str(port_part) else ""
    return ""
  if ":" in host:
    host_only, port_part = host.rsplit(":", 1)
    return host_only if _is_valid_port_str(port_part) else ""
  return host


def _reject_loopback_request(
    headers: email.message.Message,
    *,
    expected_token: str,
    require_token: bool,
    require_json: bool,
) -> tuple[int, str] | None:
  """Validates Origin, loopback Host, JSON Content-Type, and bearer token.

  Args:
    headers: Incoming HTTP request headers.
    expected_token: Per-process bearer token expected on authenticated calls.
    require_token: Whether the request must carry `expected_token`.
    require_json: Whether the request must declare `application/json`.

  Returns:
    `(http_status, error_message)` when the request must be rejected, else
    None.
  """
  if headers.get_all("Origin"):
    return (403, "Cross-origin requests are not permitted")
  host_values = headers.get_all("Host") or []
  if len(host_values) != 1:
    return (403, "Non-loopback Host header rejected")
  host_only = _extract_loopback_host(host_values[0])
  if host_only not in _LOOPBACK_HOSTS:
    return (403, "Non-loopback Host header rejected")
  if require_json:
    content_type = (
        (headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
    )
    if content_type != "application/json":
      return (415, "Content-Type must be application/json")
  if require_token:
    raw_token_header = headers.get(_LOOPBACK_TOKEN_HEADER)
    if raw_token_header is not None:
      supplied = raw_token_header.strip()
    else:
      auth_hdr = (headers.get("Authorization") or "").strip()
      supplied = (
          auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else ""
      )
    if not expected_token or not hmac.compare_digest(
        supplied.encode("utf-8"), expected_token.encode("utf-8")
    ):
      return (401, f"Missing or invalid {_LOOPBACK_TOKEN_HEADER} header")
  return None


def _is_safe_local_appdata_base(raw_base: str) -> bool:
  """Returns True when `raw_base` is an absolute non-root local directory."""
  if not raw_base or raw_base.startswith(("\\\\", "//", "\\")):
    return False
  if _WIN_DRIVE_ROOT_RE.match(raw_base) or _WIN_DRIVE_RELATIVE_RE.match(
      raw_base
  ):
    return False
  candidate = pathlib.Path(raw_base)
  return candidate.is_absolute() and candidate.parent != candidate


def _local_user_runtime_dir() -> str:
  r"""Returns the per-user `%LOCALAPPDATA%\GemCAD\sw_runtime` directory."""
  base = (os.environ.get("LOCALAPPDATA") or "").strip()
  root = (
      pathlib.Path(base)
      if _is_safe_local_appdata_base(base)
      else pathlib.Path.home() / "AppData" / "Local"
  )
  return str(root / "GemCAD" / "sw_runtime")


def _sync_runtime_files_into_dir(
    target: pathlib.Path,
    file_specs: Sequence[tuple[str, str]],
) -> bool:
  """Writes present runtime sources into `target` and removes absent ones.

  Args:
    target: Writable destination directory.
    file_specs: `(filename, content)` pairs for runtime files.

  Returns:
    True when at least one runtime file was staged into `target`.

  Raises:
    OSError: If removing a stale file or writing an updated file fails.
  """
  staged_any = False
  for fname, txt in file_specs:
    dst = target / fname
    if not txt:
      # Drop stale copies so they are never imported or exec'd.
      dst.unlink(missing_ok=True)
      continue
    needs_write = True
    if dst.is_file():
      try:
        needs_write = dst.read_text(encoding="utf-8") != txt
      except (OSError, UnicodeDecodeError):
        # Overwrite corrupt or unreadable copies rather than aborting startup.
        needs_write = True
    if needs_write:
      dst.write_text(txt, encoding="utf-8")
    staged_any = True
  return staged_any


_LOCAL_SW_LICENSE_SPEC = license_preflight.LicensePreflightSpec(
    suite="solidworks",
    env_vars=("SW_D_LICENSE_FILE", "LM_LICENSE_FILE"),
    registry_values=(
        ("HKLM", r"SOFTWARE\FLEXlm License Manager", "SW_D_LICENSE_FILE"),
        ("HKCU", r"Software\FLEXlm License Manager", "SW_D_LICENSE_FILE"),
        ("HKLM", r"SOFTWARE\FLEXlm License Manager", "LM_LICENSE_FILE"),
        ("HKCU", r"Software\FLEXlm License Manager", "LM_LICENSE_FILE"),
    ),
    default_port=25734,
    default_endpoints=(),
    allow_default_endpoints_when_unconfigured=False,
    timeout_s=1.5,
)


class _LocalSwLicenseUnreachableError(RuntimeError):
  """Raised when configured SolidNetWork FlexLM servers fail TCP preflight."""

  def __init__(self, payload: Mapping[str, Any]) -> None:
    self.payload = dict(payload)
    super().__init__(
        str(
            self.payload.get("error")
            or "SOLIDWORKS network license server(s) unreachable via TCP."
        )
    )


_SW_CO_E_CLASSSTRING_HRESULT = -2147221005  # 0x800401F3
_SW_REGDB_E_CLASSNOTREG_HRESULT = -2147221164  # 0x80040154
_SW_WORKING_COPY_TIMEOUT_S = 180.0
_SW_IN_PROGRESS_PROPAGATED_KEYS: tuple[str, ...] = (
    "ok",
    "running",
    "job_id",
    "poll_hint",
    "poll_tool",
    "elapsed_s",
    "exec_timeout_s",
    "timeout_s",
    "remaining_s",
    "remaining_timeout_s",
    "recommended_poll_after_s",
    "sw_pid",
    "process_working",
    "liveness",
)


class _LocalSwNotInstalledError(RuntimeError):
  """Raised when `SldWorks.Application` COM class is not registered."""

  def __init__(self, payload: Mapping[str, Any]) -> None:
    self.payload = dict(payload)
    super().__init__(
        str(
            self.payload.get("error")
            or "SOLIDWORKS COM class (`SldWorks.Application`) is not registered on this Windows host."
        )
    )


def _extract_sw_not_installed_hresult(
    exc: BaseException,
) -> tuple[int, str, str] | None:
  """Classifies missing-COM-class errors on `SldWorks.Application` instantiation.

  Args:
    exc: Exception raised by
      `win32com.client.DispatchEx("SldWorks.Application")`.

  Returns:
    `(signed_hresult, hex_hresult, symbolic_code)` when `exc` indicates
    `CO_E_CLASSSTRING` (`0x800401F3` / `-2147221005`) or `REGDB_E_CLASSNOTREG`
    (`0x80040154` / `-2147221164`), else None.
  """
  candidates: list[Any] = []
  exc_args = getattr(exc, "args", ()) or ()
  if exc_args:
    candidates.append(exc_args[0])
  candidates.append(getattr(exc, "hresult", None))
  candidates.append(getattr(exc, "winerror", None))
  for raw_hr in candidates:
    if isinstance(raw_hr, int) and not isinstance(raw_hr, bool):
      unsigned = raw_hr & 0xFFFFFFFF
      if unsigned == 0x800401F3:
        return (
            _SW_CO_E_CLASSSTRING_HRESULT,
            "0x800401F3",
            "CO_E_CLASSSTRING",
        )
      if unsigned == 0x80040154:
        return (
            _SW_REGDB_E_CLASSNOTREG_HRESULT,
            "0x80040154",
            "REGDB_E_CLASSNOTREG",
        )
  err_low = str(exc).lower()
  if any(
      tok in err_low
      for tok in (
          "-2147221005",
          "0x800401f3",
          "invalid class string",
          "co_e_classstring",
      )
  ):
    return (
        _SW_CO_E_CLASSSTRING_HRESULT,
        "0x800401F3",
        "CO_E_CLASSSTRING",
    )
  if any(
      tok in err_low
      for tok in (
          "-2147221164",
          "0x80040154",
          "class not registered",
          "regdb_e_classnotreg",
      )
  ):
    return (
        _SW_REGDB_E_CLASSNOTREG_HRESULT,
        "0x80040154",
        "REGDB_E_CLASSNOTREG",
    )
  return None


def _build_local_sw_not_installed_payload(
    exc: BaseException,
    *,
    hresult_info: tuple[int, str, str] | None = None,
) -> dict[str, Any]:
  """Builds a non-retryable `capability_unavailable` response for missing SW."""
  resolved = hresult_info or _extract_sw_not_installed_hresult(exc)
  hresult, hresult_hex, symbolic = (
      resolved
      if resolved is not None
      else (_SW_CO_E_CLASSSTRING_HRESULT, "0x800401F3", "CO_E_CLASSSTRING")
  )
  raw_err = f"{type(exc).__name__}: {exc}"
  return {
      "status": "capability_unavailable",
      "ok": False,
      "error_code": "solidworks_not_installed",
      "missing_dependency": "solidworks",
      "retryable": False,
      "do_not_retry": True,
      "com_progid": "SldWorks.Application",
      "hresult": hresult,
      "hresult_hex": hresult_hex,
      "error": (
          "SOLIDWORKS is not installed or its COM class"
          " (`SldWorks.Application`) is not registered on this Windows host"
          f" ({hresult_hex} / {symbolic}: {raw_err})."
      ),
      "remediation": (
          "Install or repair SOLIDWORKS on this Windows host (or re-register"
          " `SLDWORKS.exe /regserver` from an elevated prompt), OR switch to"
          " an available CAD kernel such as Build123d / CadQuery"
          " (`cadquery_or_build123d_execute`), FreeCAD"
          " (`freecad_execute_python`), or Onshape"
          " (`onshape_create_or_open_document`)."
      ),
  }


def _check_local_sw_license_preflight(
    *,
    has_live_session: bool = False,
    env: Mapping[str, str] | None = None,
    read_registry_fn: Callable[[str, str, str], str | None] | None = None,
    probe_fn: Callable[[str, int, float], bool] | None = None,
    allow_in_tests: bool = False,
    force_refresh: bool = False,
) -> dict[str, Any]:
  """Runs fail-open `<1.5s` TCP license preflight before cold `DispatchEx`.

  Strictly fails open when a live SOLIDWORKS session is active, when running
  standalone/external without configured `SW_D_LICENSE_FILE`/`LM_LICENSE_FILE`
  env or registry network servers, or inside hermetic unit tests.

  Args:
    has_live_session: True when a live SOLIDWORKS session is already bound.
    env: Optional environment mapping (defaults to `os.environ`).
    read_registry_fn: Optional injectable Windows registry reader for tests.
    probe_fn: Optional injectable TCP connect probe for tests.
    allow_in_tests: Allow probing even when `TEST_TMPDIR` is set.
    force_refresh: Bypass TTL cache and run fresh probes.

  Returns:
    Structured `license_preflight` result dictionary with `ok`, `status`,
    `reachable`, and on failure `error_code="license_unreachable"`.
  """
  custom_probe = callable(probe_fn)
  spec = (
      dataclasses.replace(
          _LOCAL_SW_LICENSE_SPEC,
          positive_ttl_s=0.0,
          negative_ttl_s=0.0,
      )
      if custom_probe
      else _LOCAL_SW_LICENSE_SPEC
  )
  return license_preflight.check_license_preflight(
      spec,
      env=env,
      read_registry_fn=read_registry_fn,
      probe_fn=probe_fn,
      has_live_session=has_live_session,
      allow_in_tests=allow_in_tests,
      force_refresh=bool(force_refresh or custom_probe),
  )


DEFAULT_LOCAL_SW_MODAL_STALL_TIMEOUT_S = 15.0
DEFAULT_LOCAL_SW_PREEXISTING_MODAL_STALL_TIMEOUT_S = 6.0
_LOCAL_SW_DEFAULT_EXEC_TIMEOUT_S = 120.0
_LOCAL_SW_MAX_EXEC_TIMEOUT_S = 3600.0
_LOCAL_SW_DEFAULT_POLL_WAIT_S = 10.0
_LOCAL_SW_MAX_POLL_WAIT_S = 15.0
_LOCAL_SW_EXEC_LOCK_WAIT_S = 0.05
_LOCAL_SW_JOB_TTL_S = 1800.0
_LOCAL_SW_JOB_MAX_ENTRIES = 64
_LOCAL_SW_PROGRESS_TITLE_TOKENS: tuple[str, ...] = (
    "loading",
    "opening",
    "saving",
    "rebuilding",
    "meshing",
    "solving",
    "progress",
    "initializing",
    "updating",
    "importing",
    "exporting",
)
_LOCAL_SW_BLOCKING_TITLE_OVERRIDE_TOKENS: tuple[str, ...] = (
    "error",
    "warning",
    "failed",
    "cannot",
    "confirm",
    "overwrite",
)


@dataclasses.dataclass
class _LocalWin32DllCache:
  """Process-wide cache for private Win32 `ctypes.WinDLL` handles."""

  orig_windll: Any = dataclasses.field(
      default_factory=lambda: getattr(ctypes, "WinDLL", None)
  )
  orig_winfunctype: Any = dataclasses.field(
      default_factory=lambda: getattr(ctypes, "WINFUNCTYPE", None)
  )
  kernel32: Any = None
  user32_bundle: tuple[Any, Any] | None = None


_WIN32_DLL_CACHE_LOCK = threading.Lock()
_local_win32_dll_cache = _LocalWin32DllCache()


def _get_ctypes_wintypes() -> Any:
  """Returns `ctypes.wintypes`, honoring test stubs patched onto `ctypes`."""
  patched = getattr(ctypes, "wintypes", None)
  if patched is not None:
    return patched
  from ctypes import wintypes  # pylint: disable=g-import-not-at-top

  return wintypes


def _can_cache_local_win32_dll(
    win_dll_cls: Any, wintypes: Any, winfunctype: Any = None
) -> bool:
  """Returns True when real Win32 ctypes handles can be safely cached."""
  if (
      _local_win32_dll_cache.orig_windll is None
      or win_dll_cls is not _local_win32_dll_cache.orig_windll
  ):
    return False
  if (
      winfunctype is not None
      and winfunctype is not _local_win32_dll_cache.orig_winfunctype
  ):
    return False
  return isinstance(wintypes, type(ctypes))


def _load_private_win32_dll(name: str) -> Any:
  """Loads a private `ctypes.WinDLL` handle with `use_last_error=True`."""
  win_dll_cls: Any = getattr(ctypes, "WinDLL", None)
  if not callable(win_dll_cls):
    return None
  try:
    return win_dll_cls(name, use_last_error=True)
  except (OSError, AttributeError, ValueError, TypeError):
    return None


def _get_local_kernel32(wintypes: Any) -> Any:
  """Returns a private `kernel32` handle with 64-bit signatures (cached)."""
  win_dll_cls: Any = getattr(ctypes, "WinDLL", None)
  use_cache = _can_cache_local_win32_dll(win_dll_cls, wintypes)
  if use_cache and _local_win32_dll_cache.kernel32 is not None:
    return _local_win32_dll_cache.kernel32
  with _WIN32_DLL_CACHE_LOCK:
    if use_cache and _local_win32_dll_cache.kernel32 is not None:
      return _local_win32_dll_cache.kernel32
    kernel32 = _load_private_win32_dll("kernel32")
    if kernel32 is None:
      return None
    bool_t = getattr(wintypes, "BOOL", ctypes.c_int)
    _set_ctypes_sig(
        kernel32,
        "QueryUnbiasedInterruptTime",
        [_safe_ctypes_pointer(ctypes.c_uint64)],
        bool_t,
    )
    if use_cache:
      _local_win32_dll_cache.kernel32 = kernel32
    return kernel32


def _get_local_user32_and_enum_proc(
    wintypes: Any, winfunctype: Any
) -> tuple[Any, Any]:
  """Returns `(user32, enum_proc_t)` with 64-bit signatures (cached)."""
  win_dll_cls: Any = getattr(ctypes, "WinDLL", None)
  use_cache = _can_cache_local_win32_dll(win_dll_cls, wintypes, winfunctype)
  if use_cache and _local_win32_dll_cache.user32_bundle is not None:
    return _local_win32_dll_cache.user32_bundle
  with _WIN32_DLL_CACHE_LOCK:
    if use_cache and _local_win32_dll_cache.user32_bundle is not None:
      return _local_win32_dll_cache.user32_bundle
    user32 = _load_private_win32_dll("user32")
    if user32 is None:
      return None, None
    hwnd_t = getattr(wintypes, "HWND", ctypes.c_void_p)
    bool_t = getattr(wintypes, "BOOL", ctypes.c_int)
    lparam_t = getattr(wintypes, "LPARAM", ctypes.c_ssize_t)
    enum_proc_t = winfunctype(bool_t, hwnd_t, lparam_t)
    _configure_local_sw_user32_argtypes(user32, wintypes, enum_proc_t)
    bundle = (user32, enum_proc_t)
    if use_cache:
      _local_win32_dll_cache.user32_bundle = bundle
    return bundle


def _safe_ctypes_pointer(ctype_cls: Any) -> Any:
  """Returns `ctypes.POINTER(ctype_cls)` or `c_void_p` for test stubs."""
  try:
    return ctypes.POINTER(ctype_cls)
  except TypeError:
    return ctypes.c_void_p


def _set_ctypes_sig(
    dll_handle: Any, fn_name: str, argtypes: list[Any], restype: Any
) -> None:
  """Applies argtypes/restype when `fn_name` exists on a private DLL handle."""
  func = getattr(dll_handle, fn_name, None)
  if func is not None:
    with contextlib.suppress(AttributeError, TypeError, ValueError):
      func.argtypes = argtypes
      func.restype = restype


def _configure_local_sw_user32_argtypes(
    user32: Any, wintypes: Any, enum_proc_t: Any
) -> None:
  """Sets explicit 64-bit-safe signatures on a private `user32` handle."""
  hwnd_t = getattr(wintypes, "HWND", ctypes.c_void_p)
  bool_t = getattr(wintypes, "BOOL", ctypes.c_int)
  dword_t = getattr(wintypes, "DWORD", ctypes.c_uint32)
  lpwstr_t = getattr(wintypes, "LPWSTR", ctypes.c_wchar_p)
  uint_t = getattr(wintypes, "UINT", ctypes.c_uint)
  long_t = getattr(wintypes, "LONG", ctypes.c_long)
  lparam_t = getattr(wintypes, "LPARAM", ctypes.c_ssize_t)
  _set_ctypes_sig(user32, "IsWindow", [hwnd_t], bool_t)
  _set_ctypes_sig(user32, "IsWindowVisible", [hwnd_t], bool_t)
  _set_ctypes_sig(user32, "IsWindowEnabled", [hwnd_t], bool_t)
  _set_ctypes_sig(user32, "GetWindowLongW", [hwnd_t, ctypes.c_int], long_t)
  _set_ctypes_sig(
      user32,
      "GetWindowThreadProcessId",
      [hwnd_t, _safe_ctypes_pointer(dword_t)],
      dword_t,
  )
  _set_ctypes_sig(user32, "GetWindow", [hwnd_t, uint_t], hwnd_t)
  _set_ctypes_sig(user32, "GetWindowTextLengthW", [hwnd_t], ctypes.c_int)
  _set_ctypes_sig(
      user32, "GetWindowTextW", [hwnd_t, lpwstr_t, ctypes.c_int], ctypes.c_int
  )
  _set_ctypes_sig(
      user32, "GetClassNameW", [hwnd_t, lpwstr_t, ctypes.c_int], ctypes.c_int
  )
  _set_ctypes_sig(user32, "EnumWindows", [enum_proc_t, lparam_t], bool_t)


def _local_working_clock_s() -> float:
  """Returns an awake-only monotonic clock in seconds (sleep-safe on Windows)."""
  if getattr(os, "name", "") == "nt":
    try:
      wintypes = _get_ctypes_wintypes()
      kernel32 = _get_local_kernel32(wintypes)
      if kernel32 is not None:
        ticks = ctypes.c_uint64(0)
        if kernel32.QueryUnbiasedInterruptTime(ctypes.byref(ticks)):
          return float(ticks.value) / 10_000_000.0
    except (OSError, AttributeError, TypeError, ValueError):
      pass
  return time.monotonic()


def _is_local_sw_progress_dialog(title: str) -> bool:
  """Returns True when `title` matches a transient non-blocking progress UI."""
  low = title.strip().lower()
  if not low or any(
      tok in low for tok in _LOCAL_SW_BLOCKING_TITLE_OVERRIDE_TOKENS
  ):
    return False
  return any(tok in low for tok in _LOCAL_SW_PROGRESS_TITLE_TOKENS)


def _detect_local_sw_blocking_modals(
    sw_pid: int, main_hwnd: int
) -> list[dict[str, Any]]:
  """Enumerates blocking Win32 modal dialogs for a live local SOLIDWORKS window.

  Strictly read-only (`user32` only; zero COM calls, zero clicks/dismissals).

  Args:
    sw_pid: Process ID of the bound `SLDWORKS.exe` instance, or 0 if unbound.
    main_hwnd: Main SOLIDWORKS frame HWND, or 0 if not yet resolved.

  Returns:
    List of blocking dialog dicts (`hwnd`, `pid`, `title`, `class_name`), or an
    empty list on non-Windows hosts or when no blocking modal is open.
  """
  if getattr(os, "name", "") != "nt":
    return []
  try:
    wintypes = _get_ctypes_wintypes()
    winfunctype: Any = getattr(ctypes, "WINFUNCTYPE", None)
    if winfunctype is None:
      return []
    user32, enum_proc_t = _get_local_user32_and_enum_proc(wintypes, winfunctype)
    if user32 is None or enum_proc_t is None:
      return []

    if main_hwnd > 0:
      if not user32.IsWindow(main_hwnd):
        return []
      if user32.IsWindowEnabled(main_hwnd):
        return []

    gw_owner = 4
    gwl_exstyle = -20
    ws_ex_toolwindow = 0x00000080
    found: list[dict[str, Any]] = []

    def _read_text(hwnd_val: int) -> str:
      n = int(user32.GetWindowTextLengthW(hwnd_val) or 0)
      if n <= 0:
        return ""
      buf = ctypes.create_unicode_buffer(min(n, 256) + 1)
      user32.GetWindowTextW(hwnd_val, buf, len(buf))
      return buf.value.strip()

    def _read_class(hwnd_val: int) -> str:
      buf = ctypes.create_unicode_buffer(128)
      user32.GetClassNameW(hwnd_val, buf, len(buf))
      return buf.value.strip()

    def _cb(hwnd_val: int, lparam: int) -> bool:
      del lparam
      if not hwnd_val or hwnd_val == main_hwnd:
        return True
      if not user32.IsWindowVisible(hwnd_val):
        return True
      if not user32.IsWindowEnabled(hwnd_val):
        return True
      ex_style = int(user32.GetWindowLongW(hwnd_val, gwl_exstyle))
      if ex_style & ws_ex_toolwindow:
        return True
      pid = wintypes.DWORD(0)
      user32.GetWindowThreadProcessId(hwnd_val, ctypes.byref(pid))
      if sw_pid > 0 and int(pid.value) != sw_pid:
        return True
      cls_name = _read_class(hwnd_val)
      if cls_name != "#32770":
        return True
      owner = int(user32.GetWindow(hwnd_val, gw_owner) or 0)
      if not owner or user32.IsWindowEnabled(owner):
        return True
      if sw_pid <= 0 and "solidworks" not in _read_text(owner).lower():
        return True
      title = _read_text(hwnd_val)
      if _is_local_sw_progress_dialog(title):
        return True
      found.append({
          "hwnd": int(hwnd_val),
          "pid": int(pid.value),
          "title": title or "(untitled)",
          "class_name": cls_name,
      })
      return True

    user32.EnumWindows(enum_proc_t(_cb), 0)
    return found
  except (OSError, AttributeError, TypeError, ValueError):
    return []


def _compute_modal_poll_slice_s(
    eff_modal_s: float | None, eff_pre_modal_s: float | None
) -> float:
  """Computes the modal-watchdog poll slice in seconds."""
  poll_candidates = [0.5]
  if eff_modal_s is not None:
    poll_candidates.append(max(0.05, eff_modal_s / 2.0))
  if eff_pre_modal_s is not None:
    poll_candidates.append(max(0.05, eff_pre_modal_s / 2.0))
  return min(poll_candidates)


def _resolve_local_sw_modal_stall_timeouts(
    payload: Mapping[str, Any],
) -> tuple[float | None, float | None]:
  """Resolves `(new_modal_s, preexisting_modal_s)` matching `sw_pool_daemon`."""

  def _parse(val: Any, env_key: str, default_s: float) -> float | None:
    raw = val if val is not None else os.environ.get(env_key)
    parsed = _opt_float(raw, None)
    if parsed is None:
      return default_s
    if parsed <= 0.0:
      return None
    return max(0.05, parsed)

  preexisting_raw = payload.get("pre_existing_modal_stall_s")
  if preexisting_raw is None:
    preexisting_raw = payload.get("preexisting_modal_stall_timeout_s")
  return (
      _parse(
          payload.get("modal_stall_timeout_s"),
          "SW_MODAL_STALL_TIMEOUT_S",
          DEFAULT_LOCAL_SW_MODAL_STALL_TIMEOUT_S,
      ),
      _parse(
          preexisting_raw,
          "SW_PREEXISTING_MODAL_STALL_TIMEOUT_S",
          DEFAULT_LOCAL_SW_PREEXISTING_MODAL_STALL_TIMEOUT_S,
      ),
  )


def _format_local_sw_modal_titles(
    dialogs: Sequence[Mapping[str, Any]],
) -> str:
  """Formats up to three blocking SOLIDWORKS modal dialog titles for errors."""
  return (
      ", ".join(repr(str(d.get("title") or "(untitled)")) for d in dialogs[:3])
      or "'(untitled)'"
  )


def _build_local_sw_wedged_modal_response(
    *,
    wedged_op: str,
    wedged_for_s: float,
    eff_sw_pid: int,
    active_dialogs: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
  """Builds a non-retryable `session_busy` payload for a modal-blocked STA."""
  dlg_titles = _format_local_sw_modal_titles(active_dialogs)
  return {
      "status": "session_busy",
      "ok": True,
      "busy": True,
      "busy_reason": "modal_dialog_open",
      "error_code": "sw_modal_dialog_blocked",
      "wait_for_user": True,
      "retryable": False,
      "recommended_poll_after_s": None,
      "stop_retrying_ask_user": True,
      "sta_wedged": True,
      "wedged_op": wedged_op,
      "wedged_for_s": wedged_for_s,
      "sw_pid": eff_sw_pid,
      "non_destructive_timeout": True,
      "user_session_preserved": True,
      "preexisting_modal_blocked": True,
      "blocking_dialogs": [dict(d) for d in active_dialogs],
      "remediation": (
          "Stop issuing SOLIDWORKS COM retries; ask the engineer to dismiss"
          f" the blocking modal dialog ({dlg_titles}) in SOLIDWORKS before"
          " continuing."
      ),
      "error": (
          "SolidWorks COM STA thread is still blocked on prior"
          f" '{wedged_op}' operation ({wedged_for_s:.1f}s since timeout) by"
          f" blocking SOLIDWORKS modal dialog(s) ({dlg_titles}); reporting"
          " without clicking or killing live SLDWORKS."
      ),
  }


def _local_server_closed_error() -> dict[str, Any]:
  """Returns the standard error payload when the local COM bridge is closed."""
  return {
      "status": "error",
      "error": "Local Windows SolidWorks COM server is closed.",
  }


@dataclasses.dataclass
class _LocalSwAsyncJob:
  """Tracks one asynchronous `/exec` job on `_LocalWindowsComServer`.

  Attributes:
    job_id: Unique poll identifier returned in `in_progress` responses.
    req_sw_pid: Explicit SolidWorks PID requested by the caller, or 0.
    poll_tool: Tool name advertised in `poll_hint` for follow-up polls.
    started_at: Awake-only monotonic start timestamp in seconds.
    exec_timeout_s: Active full execution watchdog timeout in seconds.
    done_event: Signaled once `final_result` is stored and `_exec_lock` is
      released, or when `close()` interrupts an in-flight wait.
    final_result: Flat `_call_sta` response recorded when execution finishes.
    finished_at: Awake-only monotonic completion timestamp, or None while the
      job is still running.
  """

  job_id: str
  req_sw_pid: int
  poll_tool: str
  started_at: float
  exec_timeout_s: float
  done_event: threading.Event = dataclasses.field(
      default_factory=threading.Event
  )
  final_result: dict[str, Any] | None = None
  finished_at: float | None = None


def _resolve_local_exec_timeout_s(
    payload: Mapping[str, Any], timeout_s: float | None = None
) -> float:
  """Resolves the bounded-positive local COM execution timeout in seconds."""
  if timeout_s is not None:
    raw_timeout = float(timeout_s)
  else:
    raw_timeout = _safe_float(
        payload.get("timeout_s"), _LOCAL_SW_DEFAULT_EXEC_TIMEOUT_S
    )
  return max(0.05, raw_timeout)


def _build_local_sw_in_progress_response(
    *,
    job_id: str,
    live_pid: int,
    elapsed_s: float,
    exec_timeout_s: float,
    blocking_dialogs: Sequence[Mapping[str, Any]],
    poll_tool: str = "sw_execute_cad_python",
) -> dict[str, Any]:
  """Builds a non-error `in_progress` payload matching `sw_pool_daemon`."""
  rounded_elapsed = round(max(0.0, elapsed_s), 3)
  eff_timeout_s = round(max(0.05, exec_timeout_s), 3)
  remaining_s = round(max(0.0, eff_timeout_s - rounded_elapsed), 2)
  if remaining_s <= 30.0:
    budget_note = (
        f" Watchdog budget: {remaining_s:.1f}s remaining of"
        f" {eff_timeout_s:.1f}s (`timeout_s`); increase `timeout_s` on the next"
        " call if this loop needs longer."
    )
  else:
    budget_note = ""
  eff_poll_tool = poll_tool.strip() or "sw_execute_cad_python"
  if eff_poll_tool == "sw_new_or_open_document":
    poll_call_hint = f"sw_new_or_open_document(job_id={job_id!r})"
  else:
    poll_call_hint = f"sw_execute_cad_python(python_code='', job_id={job_id!r})"
  return {
      "status": "in_progress",
      "ok": True,
      "running": True,
      "job_id": job_id,
      "poll_tool": eff_poll_tool,
      "worker_id": 0,
      "sw_pid": live_pid,
      "elapsed_s": rounded_elapsed,
      "exec_timeout_s": eff_timeout_s,
      "timeout_s": eff_timeout_s,
      "remaining_s": remaining_s,
      "remaining_timeout_s": remaining_s,
      "recommended_poll_after_s": 5,
      "blocking_dialogs": [dict(d) for d in blocking_dialogs],
      "process_working": False,
      "liveness": {},
      "poll_hint": (
          f"Call `{poll_call_hint}` in ~5s to collect the completed SolidWorks"
          f" COM result without interrupting SLDWORKS.{budget_note}"
      ),
  }


def _detect_local_sw_blocking_modals_safe(
    sw_pid: int, main_hwnd: int
) -> list[dict[str, Any]]:
  """Calls `_detect_local_sw_blocking_modals`, returning `[]` on any error."""
  try:
    raw_dialogs = _detect_local_sw_blocking_modals(sw_pid, main_hwnd)
  except Exception:  # pylint: disable=broad-exception-caught
    return []
  return list(raw_dialogs) if raw_dialogs else []


class _LocalWindowsComServer:
  """In-process STA COM worker server when GemCAD runs natively on Windows.

  Binds to `127.0.0.1:0` (ephemeral loopback port) and executes all SOLIDWORKS
  COM operations on a dedicated STA thread (`pythoncom.CoInitialize()`):
  - Never launches `SLDWORKS.exe` on `/health`, `/job_status`, `/read_file`,
    `/write_file`, `/list_dir`, or `/exec` with `allow_no_sw=True`.
  - When a modeling/inspection tool needs `sw_app`, binds non-destructively to
    any already-running user `SLDWORKS.exe` session first (zero extra processes
    spawned, zero window geometry changes, zero tab closures), and only starts a
    single `SLDWORKS.exe` if none is open on the machine.

  Every endpoint requires a loopback `Host`, no `Origin` header, and the
  per-process `X-GemCAD-Token` (or `Authorization: Bearer`) from
  `auth_headers()`; POST requests must declare `Content-Type: application/json`.
  """

  def __init__(self) -> None:
    """Starts the COM STA thread and, only if it initialized, the HTTP bridge.

    Raises:
      LocalComBridgeUnavailableError: If COM STA initialization failed or timed
        out; no HTTP listener is started in that case.
    """
    self._runtime_dir = ""
    self._work_dir = ""
    self._auth_token = secrets.token_urlsafe(32)
    self._jobs_completed = 0
    self._busy = False
    self._exec_lock = threading.Lock()
    self._local_jobs_lock = threading.Lock()
    self._local_jobs: collections.OrderedDict[str, _LocalSwAsyncJob] = (
        collections.OrderedDict()
    )
    self._active_local_job: _LocalSwAsyncJob | None = None
    self._local_job_seq = 0
    self._inflight_lock = threading.Lock()
    self._inflight_op = ""
    self._inflight_started_at = 0.0
    self._sta_wedged = False
    self._sta_wedged_op = ""
    self._sta_wedged_since = 0.0
    self._sw_pid = 0
    self._sw_hwnd = 0
    self._sw_revision = ""
    self._bound_existing_user_sw = False
    self._closed = False
    self._sta_ready = threading.Event()
    self._sta_init_error: str | None = None
    self._req_queue: queue.Queue[
        tuple[str, dict[str, Any], queue.Queue[Any], threading.Event] | None
    ] = queue.Queue()
    self._sta_thread = threading.Thread(
        target=self._sta_loop, name="GemCadLocalWinSTA", daemon=True
    )
    self._sta_thread.start()
    if not self._sta_ready.wait(timeout=_STA_STARTUP_TIMEOUT_S):
      self._closed = True
      self._req_queue.put(None)
      raise LocalComBridgeUnavailableError(
          "Timed out after"
          f" {_STA_STARTUP_TIMEOUT_S:.0f}s waiting for SolidWorks COM STA"
          " thread startup."
      )
    if self._sta_init_error:
      self._closed = True
      self._sta_thread.join(timeout=1.0)
      raise LocalComBridgeUnavailableError(self._sta_init_error)
    owner = self
    auth_token = self._auth_token

    class _Handler(BaseHTTPRequestHandler):

      def log_message(self, fmt: str, *args: Any) -> None:
        del fmt, args

      def _send_json(self, code: int, obj: Mapping[str, Any]) -> None:
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

      def _rejected(self, *, require_token: bool, require_json: bool) -> bool:
        """Sends an error reply and returns True if the request is rejected."""
        rejection = _reject_loopback_request(
            self.headers,
            expected_token=auth_token,
            require_token=require_token,
            require_json=require_json,
        )
        if rejection is None:
          return False
        code, msg = rejection
        self._send_json(code, {"status": "error", "error": msg})
        return True

      def do_GET(self) -> None:  # pylint: disable=invalid-name
        if self._rejected(require_token=True, require_json=False):
          return
        path = self.path.split("?", 1)[0]
        if path == "/health":
          sta_ready = owner.wait_for_sta_ready(timeout_s=0.5)
          com_err = owner.com_init_error
          is_busy, is_wedged, wedged_op, wedged_since = (
              owner.inflight_health_snapshot()
          )
          health_payload: dict[str, Any] = {
              "status": "ok",
              "worker_id": 0,
              "port": owner.port,
              "work_dir": owner._work_dir,
              "sw_pid": owner._sw_pid,
              "sw_alive": True,
              "bridge_only": owner._sw_pid == 0,
              "local_windows_direct_com": True,
              "com_available": sta_ready and com_err is None,
              "busy": is_busy,
              "sw_revision": owner._sw_revision,
              "jobs_completed": owner._jobs_completed,
          }
          if is_wedged:
            health_payload["sta_wedged"] = True
            health_payload["wedged_op"] = wedged_op
            health_payload["wedged_for_s"] = round(
                max(0.0, _local_working_clock_s() - wedged_since), 1
            )
            cur_pid, cur_hwnd = owner.sw_window_target()
            active_dialogs = _detect_local_sw_blocking_modals_safe(
                cur_pid, cur_hwnd
            )
            if active_dialogs:
              health_payload["blocking_dialogs"] = active_dialogs
          if com_err:
            health_payload["com_init_error"] = com_err
          self._send_json(200, health_payload)
          return
        if path == "/capabilities":
          caps = owner._call_sta("capabilities", {})
          if isinstance(caps, Mapping) and caps.get("status") in (
              "error",
              "session_busy",
          ):
            self._send_json(200, dict(caps))
          else:
            self._send_json(200, {"status": "ok", "capabilities": caps})
          return
        self._send_json(404, {"status": "error", "error": "not_found"})

      def do_POST(self) -> None:  # pylint: disable=invalid-name
        if self._rejected(require_token=True, require_json=True):
          return
        raw_len = (self.headers.get("Content-Length") or "0").strip()
        try:
          length = int(raw_len)
        except ValueError:
          self._send_json(
              400, {"status": "error", "error": "Invalid Content-Length"}
          )
          return
        if length < 0:
          self._send_json(
              400, {"status": "error", "error": "Negative Content-Length"}
          )
          return
        raw_body = self.rfile.read(length) if length > 0 else b"{}"
        try:
          body = raw_body.decode("utf-8")
          req = json.loads(body) if body else {}
        except ValueError as err:
          self._send_json(400, {"status": "error", "error": str(err)})
          return
        if not isinstance(req, dict):
          self._send_json(
              400,
              {
                  "status": "error",
                  "error": "Request body must be a JSON object",
              },
          )
          return

        path = self.path.split("?", 1)[0]
        if path == "/read_file":
          fpath = str(req.get("path") or "")
          if not fpath or not os.path.isfile(fpath):
            self._send_json(
                200, {"status": "error", "error": f"File not found: {fpath}"}
            )
            return
          try:
            with open(fpath, "rb") as rf:
              b64 = base64.b64encode(rf.read()).decode("ascii")
            self._send_json(200, {"status": "ok", "data_b64": b64})
          except OSError as err:
            self._send_json(200, {"status": "error", "error": str(err)})
          return

        if path == "/write_file":
          fpath = str(req.get("path") or "")
          b64 = str(req.get("data_b64") or "")
          try:
            os.makedirs(os.path.dirname(os.path.abspath(fpath)), exist_ok=True)
            with open(fpath, "wb") as wf:
              wf.write(base64.b64decode(b64))
            self._send_json(200, {"status": "ok", "path": fpath})
          except OSError as err:
            self._send_json(200, {"status": "error", "error": str(err)})
          return

        if path == "/list_dir":
          dpath = str(req.get("path") or owner._work_dir)
          if not os.path.isdir(dpath):
            self._send_json(200, {"status": "ok", "entries": []})
            return
          entries = []
          for fn in sorted(os.listdir(dpath)):
            fp = os.path.join(dpath, fn)
            try:
              st = os.stat(fp)
              entries.append({
                  "name": fn,
                  "path": fp,
                  "is_dir": os.path.isdir(fp),
                  "size_bytes": st.st_size,
              })
            except OSError:
              continue
          self._send_json(200, {"status": "ok", "entries": entries})
          return

        if path == "/job_status":
          self._send_json(200, owner.handle_job_status(req))
          return

        if path == "/exec":
          if (
              bool(req.get("bypass_com_queue", False))
              and bool(req.get("allow_no_sw", False))
              and not bool(req.get("preload_sw_helpers", True))
          ):
            res = owner._exec_host_script_without_sw(req)
          else:
            res = owner.exec_with_optional_async(req)
          self._send_json(200, res)
          return

        self._send_json(404, {"status": "error", "error": "not_found"})

    http_srv: ThreadingHTTPServer | None = None
    try:
      self._runtime_dir = self._stage_local_runtime_files()
      self._work_dir = os.path.join(self._runtime_dir, "local_com_worker")
      os.makedirs(self._work_dir, exist_ok=True)
      http_srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
      http_srv.daemon_threads = True
      self._http = http_srv
      self.port = int(self._http.server_address[1])
      with _LOCAL_COM_SERVER_TOKENS_LOCK:
        _LOCAL_COM_SERVER_TOKENS[self.port] = self._auth_token
      self._http_thread = threading.Thread(
          target=self._http.serve_forever,
          kwargs={"poll_interval": 0.05},
          name="GemCadLocalWinHTTP",
          daemon=True,
      )
      self._http_thread.start()
    except Exception:
      self._closed = True
      if http_srv is not None:
        bound_port = int(http_srv.server_address[1])
        with _LOCAL_COM_SERVER_TOKENS_LOCK:
          if _LOCAL_COM_SERVER_TOKENS.get(bound_port) == self._auth_token:
            _LOCAL_COM_SERVER_TOKENS.pop(bound_port, None)
        try:
          http_srv.server_close()
        except OSError:
          # Best-effort socket cleanup while propagating startup failure.
          pass
      self._req_queue.put(None)
      self._sta_thread.join(timeout=2.0)
      raise

  def auth_headers(self) -> dict[str, str]:
    """Returns the HTTP headers that authenticate in-process bridge clients."""
    return {_LOOPBACK_TOKEN_HEADER: self._auth_token}

  @staticmethod
  def _stage_local_runtime_files() -> str:
    r"""Stages runtime helper modules into a per-user directory.

    Uses `%LOCALAPPDATA%\GemCAD\sw_runtime` rather than shared `C:\sw_pool` so
    local runtime staging stays scoped to the current user. Falls back to a
    fresh private temp directory if the primary directory is unwritable or any
    stale helper cannot be removed or updated, and adds the directory to
    `sys.path` only when all file updates succeed and at least one file was
    staged.

    Returns:
      The staging directory path.
    """
    raw_sources = windows_bootstrap.load_worker_daemon_and_helpers_sources()
    sources: Mapping[str, str] = (
        raw_sources if isinstance(raw_sources, Mapping) else {}
    )
    file_specs: tuple[tuple[str, str], ...] = (
        ("sw_full_toolkit.py", sources.get("toolkit_py", "")),
        ("sw_client_capabilities.py", sources.get("capabilities_py", "")),
        ("solidworks_sdk.py", sources.get("sdk_py", "")),
        ("sw_tool_catalog.json", sources.get("catalog_json", "")),
        ("sw_com_helpers_runtime.py", sources.get("helpers_py", "")),
    )
    target = pathlib.Path(_local_user_runtime_dir())
    staged_any = False
    synced_ok = False
    try:
      target.mkdir(parents=True, exist_ok=True)
      probe_file = target / f".gemcad_write_probe.{os.getpid()}"
      probe_file.write_text("ok", encoding="utf-8")
      probe_file.unlink(missing_ok=True)
      staged_any = _sync_runtime_files_into_dir(target, file_specs)
      synced_ok = True
    except OSError:
      # Fall back to a fresh private directory so a read-only or locked stale
      # file never remains active in `sys.path` or `self._runtime_dir`.
      target = pathlib.Path(tempfile.mkdtemp(prefix="gemcad_sw_runtime_"))
      try:
        staged_any = _sync_runtime_files_into_dir(target, file_specs)
        synced_ok = True
      except OSError:
        # Never leave partial files or register a partially updated dir.
        for fname, _ in file_specs:
          try:
            (target / fname).unlink(missing_ok=True)
          except OSError:
            pass
        staged_any = False
    t_str = str(target)
    if synced_ok and staged_any and t_str not in sys.path:
      sys.path.insert(0, t_str)
    return t_str

  @property
  def com_init_error(self) -> str | None:
    """Startup error message if COM STA initialization failed, else None."""
    return self._sta_init_error

  def wait_for_sta_ready(self, timeout_s: float = 0.5) -> bool:
    """Waits up to `timeout_s` seconds for COM STA initialization to finish."""
    return self._sta_ready.wait(timeout=max(0.0, float(timeout_s)))

  def inflight_health_snapshot(self) -> tuple[bool, bool, str, float]:
    """Returns `(busy, sta_wedged, wedged_op, wedged_since)` under lock."""
    with self._inflight_lock:
      return (
          self._busy,
          self._sta_wedged,
          self._sta_wedged_op or self._inflight_op or "exec",
          self._sta_wedged_since,
      )

  def sw_window_target(self, req_sw_pid: int = 0) -> tuple[int, int]:
    """Returns `(eff_sw_pid, eff_sw_hwnd)` resolved safely under lock."""
    with self._inflight_lock:
      cur_pid = self._sw_pid
      cur_hwnd = self._sw_hwnd
    eff_pid = req_sw_pid or cur_pid
    eff_hwnd = cur_hwnd if eff_pid == cur_pid else 0
    return eff_pid, eff_hwnd

  def _is_sta_wedged(self) -> bool:
    """Returns True when the STA thread is currently marked wedged."""
    with self._inflight_lock:
      return self._sta_wedged

  def _read_local_job_timeout_s(self, job: _LocalSwAsyncJob) -> float:
    """Returns the current watchdog timeout in seconds for `job`."""
    with self._local_jobs_lock:
      return job.exec_timeout_s

  def _prune_local_jobs_unlocked(self, now_t: float) -> None:
    """Evicts expired/LRU finished jobs; caller holds `_local_jobs_lock`."""
    expired_ids = [
        job_id
        for job_id, job in self._local_jobs.items()
        if job.finished_at is not None
        and (now_t - job.finished_at) >= _LOCAL_SW_JOB_TTL_S
    ]
    for job_id in expired_ids:
      self._local_jobs.pop(job_id, None)
    while len(self._local_jobs) > _LOCAL_SW_JOB_MAX_ENTRIES:
      evict_id = next(
          (
              job_id
              for job_id, job in self._local_jobs.items()
              if job.finished_at is not None
          ),
          None,
      )
      if evict_id is None:
        break
      self._local_jobs.pop(evict_id, None)

  def _build_local_in_progress_response(
      self,
      *,
      job: _LocalSwAsyncJob,
      exec_timeout_s: float,
      now_t: float | None = None,
  ) -> dict[str, Any]:
    """Builds a live `in_progress` snapshot for a running local async job."""
    cur_t = _local_working_clock_s() if now_t is None else now_t
    live_pid, live_hwnd = self.sw_window_target(job.req_sw_pid)
    obs_dialogs = _detect_local_sw_blocking_modals_safe(live_pid, live_hwnd)
    return _build_local_sw_in_progress_response(
        job_id=job.job_id,
        live_pid=live_pid,
        elapsed_s=cur_t - job.started_at,
        exec_timeout_s=exec_timeout_s,
        blocking_dialogs=obs_dialogs,
        poll_tool=job.poll_tool,
    )

  def _build_local_exec_busy_response(
      self, req: Mapping[str, Any]
  ) -> dict[str, Any]:
    """Builds a fast `session_busy` payload matching `sw_pool_daemon`."""
    active_job_id = ""
    busy_started = 0.0
    with self._local_jobs_lock:
      active_job = self._active_local_job
      if active_job is not None:
        busy_started = active_job.started_at
        if active_job.job_id in self._local_jobs:
          active_job_id = active_job.job_id
    if busy_started <= 0.0:
      with self._inflight_lock:
        busy_started = self._inflight_started_at
    busy_elapsed_s = (
        round(max(0.0, _local_working_clock_s() - busy_started), 3)
        if busy_started > 0.0
        else 0.0
    )
    req_sw_pid = _safe_int(
        req.get("attached_sw_pid") or req.get("target_sw_pid"), 0
    )
    live_pid, live_hwnd = self.sw_window_target(req_sw_pid)
    obs_dialogs = _detect_local_sw_blocking_modals_safe(live_pid, live_hwnd)
    busy_err = (
        "Local SOLIDWORKS COM bridge is busy executing an in-flight SOLIDWORKS"
        f" job ({busy_elapsed_s}s elapsed); failing fast instead of blocking"
        " until HTTP timeout."
    )
    if obs_dialogs:
      dlg_titles = _format_local_sw_modal_titles(obs_dialogs)
      busy_err += (
          f" Blocking SOLIDWORKS modal dialog(s) detected: {dlg_titles}."
      )
    busy_resp: dict[str, Any] = {
        "status": "session_busy",
        "ok": True,
        "busy": True,
        "busy_reason": "modal_dialog_open" if obs_dialogs else "sw_worker_busy",
        "wait_for_user": bool(obs_dialogs),
        "recommended_poll_after_s": None if obs_dialogs else 5,
        "error_code": "sw_worker_busy",
        "worker_id": 0,
        "sw_pid": live_pid,
        "job_elapsed_s": busy_elapsed_s,
        "wall_time_s": 0.0,
        "stdout": "",
        "stderr": "",
        "blocking_dialogs": obs_dialogs,
        "error": busy_err,
    }
    if active_job_id:
      busy_resp["active_job_id"] = active_job_id
    if obs_dialogs:
      busy_resp["stop_retrying_ask_user"] = True
      busy_resp["remediation"] = (
          "Stop issuing SOLIDWORKS COM retries while a blocking modal dialog"
          " is open; ask the engineer to dismiss the SOLIDWORKS dialog before"
          " continuing."
      )
    return busy_resp

  def _run_local_async_job(
      self, job: _LocalSwAsyncJob, job_req: dict[str, Any]
  ) -> None:
    """Runs one async `/exec` job and always releases `_exec_lock`."""
    final_result: dict[str, Any] = {
        "status": "error",
        "error": "Local SolidWorks async execution terminated unexpectedly.",
    }
    try:
      raw_result = self._call_sta(
          "exec",
          job_req,
          timeout_s_fn=lambda: self._read_local_job_timeout_s(job),
      )
      if isinstance(raw_result, Mapping):
        final_result = dict(raw_result)
      else:
        final_result = {"status": "ok", "result": raw_result}
    except Exception as exc:  # pylint: disable=broad-exception-caught
      final_result = {
          "status": "error",
          "error": f"{type(exc).__name__}: {exc}",
          "traceback": traceback.format_exc(),
      }
    finally:
      try:
        finished_at = _local_working_clock_s()
        with self._local_jobs_lock:
          job.final_result = final_result
          job.finished_at = finished_at
          if self._active_local_job is job:
            self._active_local_job = None
          if job.job_id in self._local_jobs:
            self._prune_local_jobs_unlocked(finished_at)
      finally:
        try:
          self._exec_lock.release()
        finally:
          job.done_event.set()

  def exec_with_optional_async(self, req: dict[str, Any]) -> dict[str, Any]:
    """Runs `/exec` synchronously or hands off to `/job_status`."""
    if self._closed:
      return self._call_sta("exec", req)
    if not self._exec_lock.acquire(
        blocking=True, timeout=_LOCAL_SW_EXEC_LOCK_WAIT_S
    ):
      return self._build_local_exec_busy_response(req)
    handed_off = False
    try:
      eff_timeout = _resolve_local_exec_timeout_s(req)
      sync_wait_s = _opt_float(req.get("sync_wait_s"), None)
      if (
          sync_wait_s is None
          or sync_wait_s <= 0.0
          or sync_wait_s >= eff_timeout
          or self._closed
          or self._sta_init_error is not None
          or not self._sta_ready.is_set()
          or not self._sta_thread.is_alive()
          or self._is_sta_wedged()
      ):
        return self._call_sta("exec", req)

      raw_poll_tool = req.get("poll_tool")
      poll_tool = (
          raw_poll_tool.strip()
          if isinstance(raw_poll_tool, str) and raw_poll_tool.strip()
          else "sw_execute_cad_python"
      )
      req_sw_pid = _safe_int(
          req.get("attached_sw_pid") or req.get("target_sw_pid"), 0
      )
      started_at = _local_working_clock_s()
      with self._local_jobs_lock:
        if self._closed:
          return _local_server_closed_error()
        self._local_job_seq += 1
        job_id = (
            f"sw-{int(time.time())}-{self._local_job_seq}-"
            f"{secrets.token_hex(3)}"
        )
        job = _LocalSwAsyncJob(
            job_id=job_id,
            req_sw_pid=req_sw_pid,
            poll_tool=poll_tool,
            started_at=started_at,
            exec_timeout_s=eff_timeout,
        )
        self._active_local_job = job

      worker = threading.Thread(
          target=self._run_local_async_job,
          args=(job, dict(req)),
          name=f"GemCadLocalWinAsync-{job_id}",
          daemon=True,
      )
      try:
        worker.start()
      except BaseException:
        with self._local_jobs_lock:
          if self._active_local_job is job:
            self._active_local_job = None
        raise
      handed_off = True

      job.done_event.wait(timeout=sync_wait_s)
      now_handoff = _local_working_clock_s()
      completed_result: dict[str, Any] | None = None
      cur_timeout_s = eff_timeout
      with self._local_jobs_lock:
        if job.finished_at is not None:
          completed_result = dict(job.final_result or {})
        elif self._closed:
          return _local_server_closed_error()
        else:
          self._local_jobs[job_id] = job
          self._local_jobs.move_to_end(job_id)
          self._prune_local_jobs_unlocked(now_handoff)
          cur_timeout_s = job.exec_timeout_s
      if completed_result is not None:
        job.done_event.wait()
        return completed_result
      return self._build_local_in_progress_response(
          job=job,
          exec_timeout_s=cur_timeout_s,
          now_t=now_handoff,
      )
    finally:
      if not handed_off:
        self._exec_lock.release()

  def handle_job_status(self, req: Mapping[str, Any]) -> dict[str, Any]:
    """Polls an in-flight or retained completed async `/exec` job."""
    raw_job_id = req.get("job_id")
    job_id = raw_job_id.strip() if isinstance(raw_job_id, str) else ""
    if not job_id:
      return {
          "status": "error",
          "error_code": "sw_job_not_found",
          "worker_id": 0,
          "job_id": "",
          "error": "Missing or invalid SolidWorks async job_id.",
      }
    raw_poll_wait = req.get("poll_wait_s")
    if raw_poll_wait is None:
      raw_poll_wait = req.get("wait_s")
    poll_wait_s = min(
        _LOCAL_SW_MAX_POLL_WAIT_S,
        max(0.0, _safe_float(raw_poll_wait, _LOCAL_SW_DEFAULT_POLL_WAIT_S)),
    )
    req_ext_timeout_s = _opt_float(req.get("extend_timeout_s"), None)
    now_t = _local_working_clock_s()
    completed_result: dict[str, Any] | None = None
    with self._local_jobs_lock:
      self._prune_local_jobs_unlocked(now_t)
      job = self._local_jobs.get(job_id)
      if job is None:
        return {
            "status": "error",
            "error_code": "sw_job_not_found",
            "worker_id": 0,
            "job_id": job_id,
            "error": (
                f"SolidWorks async job {job_id!r} was not found or has expired."
            ),
        }
      if job.finished_at is not None:
        self._local_jobs.move_to_end(job_id)
        completed_result = dict(job.final_result or {})
      elif self._closed:
        return _local_server_closed_error()
      elif req_ext_timeout_s is not None and (
          req_ext_timeout_s > job.exec_timeout_s
      ):
        new_timeout = min(_LOCAL_SW_MAX_EXEC_TIMEOUT_S, req_ext_timeout_s)
        if new_timeout > job.exec_timeout_s:
          job.exec_timeout_s = new_timeout
    if completed_result is not None:
      job.done_event.wait()
      return completed_result

    if not job.done_event.is_set() and poll_wait_s > 0.0 and not self._closed:
      job.done_event.wait(timeout=poll_wait_s)
    now_after = _local_working_clock_s()
    cur_timeout_s = 0.0
    with self._local_jobs_lock:
      if job.finished_at is not None:
        if job_id in self._local_jobs:
          self._local_jobs.move_to_end(job_id)
        completed_result = dict(job.final_result or {})
      elif self._closed:
        return _local_server_closed_error()
      else:
        cur_timeout_s = job.exec_timeout_s
    if completed_result is not None:
      job.done_event.wait()
      return completed_result
    return self._build_local_in_progress_response(
        job=job,
        exec_timeout_s=cur_timeout_s,
        now_t=now_after,
    )

  def _call_sta(
      self,
      op: str,
      payload: dict[str, Any],
      *,
      timeout_s: float | None = None,
      timeout_s_fn: Callable[[], float] | None = None,
  ) -> Any:
    """Dispatches a bounded-timeout operation onto the COM STA thread."""
    if self._closed:
      return _local_server_closed_error()
    if not self._sta_ready.wait(timeout=5.0):
      return {
          "status": "error",
          "error": "Timed out waiting for SolidWorks COM STA thread startup.",
      }
    if self._sta_init_error:
      return {
          "status": "error",
          "error": self._sta_init_error,
      }
    if not self._sta_thread.is_alive():
      return {
          "status": "error",
          "error": "SolidWorks COM STA worker thread is not running.",
      }
    req_sw_pid = _safe_int(
        payload.get("attached_sw_pid") or payload.get("target_sw_pid"), 0
    )
    wedged_snapshot: tuple[str, float, int, int] | None = None
    with self._inflight_lock:
      if self._sta_wedged:
        wedged_op = self._sta_wedged_op or self._inflight_op or "exec"
        wedged_for_s = round(
            max(0.0, _local_working_clock_s() - self._sta_wedged_since), 1
        )
        cur_pid = self._sw_pid
        cur_hwnd = self._sw_hwnd
        eff_pid = req_sw_pid or cur_pid
        eff_hwnd = cur_hwnd if eff_pid == cur_pid else 0
        wedged_snapshot = (wedged_op, wedged_for_s, eff_pid, eff_hwnd)
    if wedged_snapshot is not None:
      wedged_op, wedged_for_s, eff_sw_pid, eff_sw_hwnd = wedged_snapshot
      active_dialogs = _detect_local_sw_blocking_modals_safe(
          eff_sw_pid, eff_sw_hwnd
      )
      if active_dialogs:
        return _build_local_sw_wedged_modal_response(
            wedged_op=wedged_op,
            wedged_for_s=wedged_for_s,
            eff_sw_pid=eff_sw_pid,
            active_dialogs=active_dialogs,
        )
      return {
          "status": "error",
          "error_code": "com_sta_wedged",
          "sta_wedged": True,
          "wedged_op": wedged_op,
          "wedged_for_s": wedged_for_s,
          "retry_after_s": 15,
          "do_not_poll_in_loop": True,
          "error": (
              "SolidWorks COM STA thread is still blocked on prior"
              f" '{wedged_op}' operation ({wedged_for_s:.1f}s since timeout)."
          ),
          "remediation": (
              "Do NOT tight-poll sw_session_info or other sw_* tools while"
              " wedged. Ask the user to check the SOLIDWORKS window for an open"
              " modal dialog, rebuild prompt, or busy cursor and dismiss it"
              " (or wait >=15s for a heavy rebuild/FEA call to finish);"
              " follow-up calls resume automatically once the blocked COM call"
              " unwinds."
          ),
      }
    eff_timeout = _resolve_local_exec_timeout_s(payload, timeout_s=timeout_s)
    eff_modal_s, eff_pre_modal_s = _resolve_local_sw_modal_stall_timeouts(
        payload
    )
    watch_modals = eff_modal_s is not None or eff_pre_modal_s is not None

    eff_sw_pid, eff_sw_hwnd = self.sw_window_target(req_sw_pid)
    pre_dialogs = (
        _detect_local_sw_blocking_modals(eff_sw_pid, eff_sw_hwnd)
        if watch_modals
        else []
    )
    pre_hwnds: set[int] = set()
    for dialog in pre_dialogs:
      raw_hwnd = _safe_int(dialog.get("hwnd"), 0)
      if raw_hwnd > 0:
        pre_hwnds.add(raw_hwnd)
    reply_q: queue.Queue[Any] = queue.Queue(maxsize=1)
    cancelled = threading.Event()
    self._req_queue.put((op, payload, reply_q, cancelled))
    start_t = _local_working_clock_s()
    deadline = start_t + eff_timeout
    first_seen_new: dict[int, float] = {}
    poll_slice_s = _compute_modal_poll_slice_s(eff_modal_s, eff_pre_modal_s)
    while True:
      if self._closed:
        cancelled.set()
        return _local_server_closed_error()
      if timeout_s_fn is not None:
        extended_timeout = _safe_float(timeout_s_fn(), eff_timeout)
        if extended_timeout > eff_timeout:
          eff_timeout = extended_timeout
          deadline = start_t + eff_timeout
      now_t = _local_working_clock_s()
      rem_s = deadline - now_t
      if rem_s <= 0.0:
        break
      try:
        return reply_q.get(timeout=min(poll_slice_s, rem_s))
      except queue.Empty:
        pass
      if self._closed:
        cancelled.set()
        return _local_server_closed_error()
      if not watch_modals:
        continue
      now_t = _local_working_clock_s()
      eff_sw_pid, eff_sw_hwnd = self.sw_window_target(req_sw_pid)
      cur_dialogs = _detect_local_sw_blocking_modals(eff_sw_pid, eff_sw_hwnd)
      active_new_keys: set[int] = set()
      pre_still_open: list[dict[str, Any]] = []
      stalled_dialogs: list[dict[str, Any]] = []
      preexisting_stalled = False
      stall_limit_s = eff_modal_s
      for dialog in cur_dialogs:
        hwnd = int(dialog.get("hwnd") or 0)
        if hwnd > 0 and hwnd in pre_hwnds:
          pre_still_open.append(dialog)
          continue
        dialog_key = hwnd if hwnd > 0 else hash(str(dialog.get("title") or ""))
        active_new_keys.add(dialog_key)
        seen_at = first_seen_new.setdefault(dialog_key, now_t)
        if eff_modal_s is not None and (now_t - seen_at) >= eff_modal_s:
          stalled_dialogs = cur_dialogs
          break
      for stale_key in list(first_seen_new):
        if stale_key not in active_new_keys:
          first_seen_new.pop(stale_key, None)
      if (
          not stalled_dialogs
          and pre_still_open
          and eff_pre_modal_s is not None
          and (now_t - start_t) >= eff_pre_modal_s
      ):
        stalled_dialogs = pre_still_open
        preexisting_stalled = True
        stall_limit_s = eff_pre_modal_s
      if stalled_dialogs:
        wedge_now = _local_working_clock_s()
        with self._inflight_lock:
          cancelled.set()
          if self._busy or self._inflight_op:
            self._sta_wedged = True
            if not self._sta_wedged_op:
              self._sta_wedged_op = self._inflight_op or op
            if not self._sta_wedged_since:
              self._sta_wedged_since = wedge_now
          is_wedged = bool(self._sta_wedged)
        dlg_titles = _format_local_sw_modal_titles(stalled_dialogs)
        modal_prefix = (
            "pre-existing blocking SOLIDWORKS modal dialog(s)"
            if preexisting_stalled
            else "blocking SOLIDWORKS modal dialog(s)"
        )
        stall_resp: dict[str, Any] = {
            "status": "session_busy",
            "ok": True,
            "busy": True,
            "busy_reason": "modal_dialog_open",
            "error_code": "sw_modal_dialog_blocked",
            "wait_for_user": True,
            "retryable": False,
            "recommended_poll_after_s": None,
            "stop_retrying_ask_user": True,
            "sta_wedged": is_wedged,
            "sw_pid": eff_sw_pid,
            "wall_time_s": round(max(0.0, now_t - start_t), 3),
            "non_destructive_timeout": True,
            "user_session_preserved": True,
            "preexisting_modal_blocked": preexisting_stalled,
            "blocking_dialogs": stalled_dialogs,
            "remediation": (
                "Stop issuing SOLIDWORKS COM retries; ask the engineer to"
                f" dismiss the blocking modal dialog ({dlg_titles}) in"
                " SOLIDWORKS before continuing."
            ),
            "error": (
                f"Local SOLIDWORKS COM bridge detected {modal_prefix}"
                f" ({dlg_titles}) open for >={stall_limit_s}s during '{op}';"
                " reporting without clicking or killing live SLDWORKS."
            ),
        }
        return stall_resp

    now = _local_working_clock_s()
    with self._inflight_lock:
      cancelled.set()
      if self._busy or self._inflight_op:
        self._sta_wedged = True
        if not self._sta_wedged_op:
          self._sta_wedged_op = self._inflight_op or op
        if not self._sta_wedged_since:
          self._sta_wedged_since = now
    return {
        "status": "error",
        "timed_out": True,
        "error_code": "timeout",
        "error": (
            f"SolidWorks COM STA operation '{op}' timed out after"
            f" {eff_timeout:.1f}s."
        ),
        "remediation": (
            "Check the SOLIDWORKS window for an open modal dialog,"
            " save/rebuild prompt, or long feature operation before retrying."
        ),
    }

  def _exec_host_script_without_sw(self, req: dict[str, Any]) -> dict[str, Any]:
    """Runs a non-COM host probe on the HTTP handler thread without STA blocking."""
    t0 = time.perf_counter()
    code_str = str(req.get("python_code") or "")
    pythoncom_mod: Any = None
    win32com_mod: Any = None
    initialized_com = False
    try:
      if (
          "pythoncom" in sys.modules
          or importlib.util.find_spec("pythoncom") is not None
      ):
        pythoncom_mod = importlib.import_module("pythoncom")
        try:
          win32com_mod = importlib.import_module("win32com")
        except Exception:  # pylint: disable=broad-exception-caught
          win32com_mod = None
        pythoncom_mod.CoInitialize()
        initialized_com = True
    except Exception:  # pylint: disable=broad-exception-caught
      pythoncom_mod = None

    stdout_proxy, stderr_proxy = _ensure_thread_local_stdio_proxies()
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    status = "ok"
    err_msg = ""
    ns: dict[str, Any] = {
        "__name__": "__main__",
        "os": os,
        "sys": sys,
        "time": time,
        "json": json,
        "pythoncom": pythoncom_mod,
        "win32com": win32com_mod,
        "sw_app": None,
        "swApp": None,
        "SW_PID": self._sw_pid,
        "SW_HWND": self._sw_hwnd,
        "WORKER_ID": 0,
        "WORK_DIR": self._work_dir,
        _LOCAL_INPROC_BRIDGE_FLAG: True,
    }
    if isinstance(req.get("preset_globals"), dict):
      ns.update(req["preset_globals"])
    try:
      if self._runtime_dir and self._runtime_dir not in sys.path:
        sys.path.insert(0, self._runtime_dir)
      _cc: Any = importlib.import_module("sw_client_capabilities")
      ns["sw_client_capabilities"] = _cc
      if hasattr(_cc, "sw_get_client_capabilities"):
        ns["sw_get_client_capabilities"] = _cc.sw_get_client_capabilities
    except Exception:  # pylint: disable=broad-exception-caught
      pass

    result_val: Any = None
    try:
      with (
          stdout_proxy.capture(out_buf),
          stderr_proxy.capture(err_buf),
      ):
        exec(compile(code_str, "<gemcad_local_bypass_exec>", "exec"), ns)  # pylint: disable=exec-used
      result_val = ns.get("result")
    except Exception:  # pylint: disable=broad-exception-caught
      status = "error"
      err_msg = traceback.format_exc()
    finally:
      ns.clear()
      if initialized_com and pythoncom_mod is not None:
        try:
          pythoncom_mod.CoUninitialize()
        except Exception:  # pylint: disable=broad-exception-caught
          pass

    return {
        "status": status,
        "result": result_val,
        "stdout": out_buf.getvalue(),
        "stderr": err_buf.getvalue(),
        "error": err_msg,
        "viewport_png_b64": None,
        "bypassed_com_queue": True,
        "wall_time_s": round(time.perf_counter() - t0, 4),
    }

  def close(self) -> None:
    """Stops the HTTP bridge, unregisters its token, and exits the STA loop."""
    with self._local_jobs_lock:
      if self._closed:
        return
      self._closed = True
      active_job = self._active_local_job
      running_jobs = [
          job for job in self._local_jobs.values() if job.finished_at is None
      ]
    if active_job is not None:
      active_job.done_event.set()
    for job in running_jobs:
      job.done_event.set()
    with _LOCAL_COM_SERVER_TOKENS_LOCK:
      if _LOCAL_COM_SERVER_TOKENS.get(self.port) == self._auth_token:
        _LOCAL_COM_SERVER_TOKENS.pop(self.port, None)
    try:
      self._http.shutdown()
      self._http.server_close()
    except Exception:  # pylint: disable=broad-exception-caught
      pass
    self._req_queue.put(None)

  def _sta_loop(self) -> None:
    pythoncom: Any = None
    win32com: Any = None
    win32com_client: Any = None
    win32gui: Any = None
    win32process: Any = None
    win32ui: Any = None
    pil_image_mod: Any = None
    windll: Any = getattr(ctypes, "windll", None)
    initialized_com = False
    try:
      if struct.calcsize("P") != 8:
        self._sta_init_error = (
            "SolidWorks local COM requires 64-bit Python (detected 32-bit"
            " interpreter)."
        )
        return
      # Catch broad exceptions because broken pywin32 DLLs or import hooks can
      # raise OSError/ValueError/RuntimeError in addition to ImportError.
      try:
        importlib.invalidate_caches()
        with contextlib.suppress(Exception):
          get_site_pkgs = getattr(site, "getsitepackages", None)
          if callable(get_site_pkgs):
            for sp_dir in get_site_pkgs():
              if sp_dir and os.path.isdir(sp_dir):
                site.addsitedir(sp_dir)
          if getattr(site, "ENABLE_USER_SITE", False):
            user_site = site.getusersitepackages()
            if user_site and os.path.isdir(user_site):
              site.addsitedir(user_site)
        if (
            "pythoncom" not in sys.modules
            and importlib.util.find_spec("pythoncom") is None
        ):
          self._sta_init_error = (
              "SolidWorks local COM requires pywin32 (`pythoncom` module is not"
              " installed)."
          )
          return
        pythoncom = importlib.import_module("pythoncom")
        win32com = importlib.import_module("win32com")
        win32com_client = importlib.import_module("win32com.client")
        win32gui = importlib.import_module("win32gui")
        win32process = importlib.import_module("win32process")
        win32ui = importlib.import_module("win32ui")
      except Exception as exc:  # pylint: disable=broad-exception-caught
        self._sta_init_error = (
            f"SolidWorks local COM dependency unavailable: {exc}"
        )
        return
      # Optional Pillow may fail with ImportError or native DLL OSError; degrade
      # viewport PNG capture gracefully rather than aborting COM STA startup.
      try:
        pil_image_mod = importlib.import_module("PIL.Image")
      except Exception:  # pylint: disable=broad-exception-caught
        pil_image_mod = None
      try:
        pythoncom.CoInitialize()
        initialized_com = True
      except Exception as exc:  # pylint: disable=broad-exception-caught
        self._sta_init_error = f"SolidWorks COM CoInitialize failed: {exc}"
        return
    finally:
      self._sta_ready.set()

    sw_app_holder: dict[str, Any] = {"app": None}

    def _cv(v: Any, *args: Any) -> Any:
      return v(*args) if callable(v) else v

    def _safe_capture_png(
        hwnd: int = 0, preserve_window_layout: bool = True
    ) -> bytes:
      del preserve_window_layout
      if pil_image_mod is None:
        return b""
      target_h = int(hwnd or self._sw_hwnd or 0)
      if target_h <= 0 or windll is None or not win32gui.IsWindow(target_h):
        return b""
      try:
        if windll.user32.IsIconic(target_h):
          windll.user32.ShowWindow(target_h, 9)
          time.sleep(0.15)
        l, t, r, b = win32gui.GetWindowRect(target_h)
        w, h = max(1, r - l), max(1, b - t)
        hwnd_dc = win32gui.GetWindowDC(target_h)
        mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
        save_dc = mfc_dc.CreateCompatibleDC()
        bmp = win32ui.CreateBitmap()
        bmp.CreateCompatibleBitmap(mfc_dc, w, h)
        save_dc.SelectObject(bmp)
        windll.user32.PrintWindow(target_h, save_dc.GetSafeHdc(), 2)
        bmpinfo = bmp.GetInfo()
        bmpstr = bmp.GetBitmapBits(True)
        im = pil_image_mod.frombuffer(
            "RGB",
            (bmpinfo["bmWidth"], bmpinfo["bmHeight"]),
            bmpstr,
            "raw",
            "BGRX",
            0,
            1,
        )
        win32gui.DeleteObject(bmp.GetHandle())
        save_dc.DeleteDC()
        mfc_dc.DeleteDC()
        win32gui.ReleaseDC(target_h, hwnd_dc)
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        return buf.getvalue()
      except Exception:  # pylint: disable=broad-exception-caught
        return b""

    def _find_hwnd_for_pid(pid: int) -> int:
      found: list[int] = []

      def _cb(h: int, _: Any) -> bool:
        try:
          if win32gui.IsWindowVisible(h):
            _, wp = win32process.GetWindowThreadProcessId(h)
            if int(wp) == pid and (
                "SOLIDWORKS" in (win32gui.GetWindowText(h) or "").upper()
                or "Afx:" in (win32gui.GetClassName(h) or "")
            ):
              found.append(int(h))
        except Exception:  # pylint: disable=broad-exception-caught
          pass
        return True

      try:
        win32gui.EnumWindows(_cb, None)
      except Exception:  # pylint: disable=broad-exception-caught
        pass
      return found[0] if found else 0

    def _maybe_load_simulation_addin(sw_obj: Any) -> None:
      """Lazily loads `cosworks.dll` only when Simulation FEA is requested."""
      try:
        _caps: Any = importlib.import_module("sw_client_capabilities")
        rev_s = str(_cv(sw_obj.RevisionNumber) or "")
        if rev_s:
          self._sw_revision = rev_s
        sim_progid = str(
            _caps.parse_sw_revision(rev_s).get("simulation_version_progid")
            or "SldWorks.Simulation"
        )
        if (
            _cv(sw_obj.GetAddInObject, sim_progid) is None
            and _cv(sw_obj.GetAddInObject, "SldWorks.Simulation") is None
        ):
          exe_p = str(_cv(sw_obj.GetExecutablePath) or "")
          if exe_p:
            cos_dll = os.path.join(
                os.path.dirname(exe_p), "Simulation", "cosworks.dll"
            )
            if os.path.isfile(cos_dll):
              sw_obj.LoadAddIn(cos_dll)
      except Exception:  # pylint: disable=broad-exception-caught
        pass

    def _ensure_sw(*, load_simulation: bool = False) -> Any:
      cur = sw_app_holder["app"]
      if cur is not None:
        try:
          _ = _cv(cur.RevisionNumber)
          if load_simulation:
            _maybe_load_simulation_addin(cur)
          return cur
        except Exception:  # pylint: disable=broad-exception-caught
          sw_app_holder["app"] = None
          with self._inflight_lock:
            self._sw_pid = 0
            self._sw_hwnd = 0

      # 1. Prefer binding non-destructively to ANY already-open user SLDWORKS.exe!
      # Avoid reading PID files from shared `C:\sw_pool` in the local bridge.
      pool_pids: set[int] = set()

      ctx = pythoncom.CreateBindCtx(0)
      rot = pythoncom.GetRunningObjectTable()
      bound = None
      bound_pid = 0
      for mk in rot.EnumRunning():
        try:
          nm = str(mk.GetDisplayName(ctx, None)).lstrip("!")
          if not nm.startswith("SolidWorks_PID_"):
            continue
          cand_pid = int(nm.split("_")[-1])
          if cand_pid in pool_pids:
            continue
          raw = rot.GetObject(mk)
          disp = win32com_client.Dispatch(
              raw.QueryInterface(pythoncom.IID_IDispatch)
          )
          _ = _cv(disp.RevisionNumber)
          bound = disp
          bound_pid = cand_pid
          self._bound_existing_user_sw = True
          break
        except Exception:  # pylint: disable=broad-exception-caught
          continue

      if bound is None:
        try:
          disp = win32com_client.GetActiveObject("SldWorks.Application")
          cand_pid = int(_cv(disp.GetProcessID) or 0)
          if cand_pid > 0 and cand_pid not in pool_pids:
            bound = disp
            bound_pid = cand_pid
            self._bound_existing_user_sw = True
        except Exception:  # pylint: disable=broad-exception-caught
          bound = None

      # 2. Only launch a single SLDWORKS.exe if ZERO user sessions are running!
      if bound is None:
        lic_pf = _check_local_sw_license_preflight(has_live_session=False)
        if not lic_pf.get("ok", True):
          raise _LocalSwLicenseUnreachableError(lic_pf)
        try:
          bound = win32com_client.DispatchEx("SldWorks.Application")
        except Exception as dispatch_exc:  # pylint: disable=broad-exception-caught
          not_inst_hr = _extract_sw_not_installed_hresult(dispatch_exc)
          if not_inst_hr is not None:
            raise _LocalSwNotInstalledError(
                _build_local_sw_not_installed_payload(
                    dispatch_exc, hresult_info=not_inst_hr
                )
            ) from dispatch_exc
          raise
        bound.Visible = True
        try:
          bound.CommandInProgress = False
        except Exception:  # pylint: disable=broad-exception-caught
          pass
        bound_pid = int(_cv(bound.GetProcessID) or 0)
        self._bound_existing_user_sw = False

      try:
        self._sw_revision = str(_cv(bound.RevisionNumber) or "")
      except Exception:  # pylint: disable=broad-exception-caught
        pass
      if load_simulation:
        _maybe_load_simulation_addin(bound)

      hwnd = 0
      try:
        fr = _cv(bound.Frame)
        if fr is not None:
          hwnd = int(_cv(fr.GetHWnd) or 0)
      except Exception:  # pylint: disable=broad-exception-caught
        hwnd = 0
      if not hwnd and bound_pid > 0:
        hwnd = _find_hwnd_for_pid(bound_pid)

      with self._inflight_lock:
        self._sw_pid = bound_pid
        self._sw_hwnd = hwnd
      sw_app_holder["app"] = bound
      return bound

    cached_caps_holder: dict[str, Any] = {}
    try:
      while True:
        item = self._req_queue.get()
        if item is None:
          break
        op, req, reply_q, cancelled = item
        with self._inflight_lock:
          if cancelled.is_set():
            continue
          self._busy = True
          self._inflight_op = op
          self._inflight_started_at = _local_working_clock_s()
        try:
          if op == "capabilities":
            _caps = importlib.import_module("sw_client_capabilities")
            caps_out = _caps.sw_get_client_capabilities(
                sw_app=sw_app_holder["app"],
                probe_flexnet=True,
                auto_load_simulation=False,
                include_api_docs_catalog=True,
            )
            if isinstance(caps_out, dict):
              cached_caps_holder.clear()
              cached_caps_holder.update(caps_out)
            reply_q.put(caps_out)
            continue

          t0 = time.perf_counter()
          code_str = str(req.get("python_code") or "")
          allow_no_sw = bool(req.get("allow_no_sw", False))
          preload = bool(req.get("preload_sw_helpers", True))
          close_before = bool(req.get("close_all_before", False))
          want_png = bool(req.get("capture_viewport_png", False))

          if allow_no_sw:
            cur_sw = sw_app_holder["app"]
            if cur_sw is not None:
              try:
                _ = _cv(cur_sw.RevisionNumber)
              except Exception:  # pylint: disable=broad-exception-caught
                sw_app_holder["app"] = None
                with self._inflight_lock:
                  self._sw_pid = 0
                  self._sw_hwnd = 0
                cur_sw = None
          else:
            cur_sw = _ensure_sw(
                load_simulation=bool(req.get("load_simulation", False))
            )
          if (
              close_before
              and cur_sw is not None
              and not self._bound_existing_user_sw
          ):
            try:
              cur_sw.CloseAllDocuments(True)
            except Exception:  # pylint: disable=broad-exception-caught
              pass

          stdout_proxy, stderr_proxy = _ensure_thread_local_stdio_proxies()
          ns: dict[str, Any] = {
              "__name__": "__main__",
              "os": os,
              "sys": sys,
              "time": time,
              "json": json,
              "pythoncom": pythoncom,
              "win32com": win32com,
              "sw_app": cur_sw,
              "swApp": cur_sw,
              "SW_PID": self._sw_pid,
              "SW_HWND": self._sw_hwnd,
              "WORKER_ID": 0,
              "WORK_DIR": self._work_dir,
              _LOCAL_INPROC_BRIDGE_FLAG: True,
              "capture_window_png_bytes": _safe_capture_png,
          }
          try:
            _sdk: Any = importlib.import_module("solidworks_sdk")
            ns["solidworks_sdk"] = _sdk
            ns["SolidWorksSDK"] = _sdk.SolidWorksSDK
          except Exception:  # pylint: disable=broad-exception-caught
            pass
          try:
            _cc: Any = importlib.import_module("sw_client_capabilities")
            ns["sw_client_capabilities"] = _cc
            ns["sw_get_client_capabilities"] = _cc.sw_get_client_capabilities
          except Exception:  # pylint: disable=broad-exception-caught
            pass
          try:
            _ftk: Any = importlib.import_module("sw_full_toolkit")
            if cur_sw is not None:
              _ftk._get_sw_app = lambda app=None, _s=cur_sw: (  # pylint: disable=protected-access
                  app if app is not None else _s
              )
            ns["sw_full_toolkit"] = _ftk
            for k_fn, v_fn in _ftk.__dict__.items():
              if k_fn.startswith("sw_") or k_fn == "SW_TOOL_CATALOG":
                ns[k_fn] = v_fn
          except Exception:  # pylint: disable=broad-exception-caught
            pass

          out_buf = io.StringIO()
          err_buf = io.StringIO()
          status = "ok"
          err_msg = ""
          err_tb = ""
          native_com_err: dict[str, Any] | None = None
          unavail_caps: dict[str, Any] | None = None
          try:
            with (
                stdout_proxy.capture(out_buf),
                stderr_proxy.capture(err_buf),
            ):
              if preload and cur_sw is not None:
                hlp_file = os.path.join(
                    self._runtime_dir, "sw_com_helpers_runtime.py"
                )
                hlp_code = ""
                hlp_filename = hlp_file
                if os.path.isfile(hlp_file):
                  with open(hlp_file, "r", encoding="utf-8") as hf:
                    hlp_code = hf.read()
                else:
                  raw_sources = (
                      windows_bootstrap.load_worker_daemon_and_helpers_sources()
                  )
                  if isinstance(raw_sources, Mapping):
                    hlp_code = str(raw_sources.get("helpers_py") or "")
                    hlp_filename = "<sw_com_helpers_runtime>"
                if not hlp_code:
                  raise RuntimeError(
                      "preload_sw_helpers requested, but"
                      " sw_com_helpers_runtime.py could not be loaded."
                  )
                _helpers_ns = dict(ns)
                _before_helper_ids = {k: id(v) for k, v in _helpers_ns.items()}
                try:
                  exec(compile(hlp_code, hlp_filename, "exec"), _helpers_ns)  # pylint: disable=exec-used
                except Exception as preload_exc:  # pylint: disable=broad-exception-caught
                  raise RuntimeError(
                      "Failed to preload SolidWorks COM helpers"
                      f" ({hlp_filename}): {preload_exc}"
                  ) from preload_exc
                for hk, hv in _helpers_ns.items():
                  if hk == "__builtins__":
                    continue
                  if (
                      hk not in _before_helper_ids
                      or id(hv) != _before_helper_ids[hk]
                  ):
                    ns[hk] = hv
                _helpers_ns["capture_window_png_bytes"] = _safe_capture_png
                ns["capture_window_png_bytes"] = _safe_capture_png
                ns["_sw_helpers_ns"] = _helpers_ns
              exec(compile(code_str, "<gemcad_local_exec>", "exec"), ns)  # pylint: disable=exec-used
          except Exception as exec_exc:  # pylint: disable=broad-exception-caught
            status = "error"
            err_msg = f"{type(exec_exc).__name__}: {exec_exc}"
            err_tb = traceback.format_exc()
            try:
              _cap_mod = ns.get(
                  "sw_client_capabilities"
              ) or importlib.import_module("sw_client_capabilities")
              native_com_err = _cap_mod.extract_native_com_error(exec_exc)
              if not cached_caps_holder:
                fresh_caps = _cap_mod.discover_client_capabilities(
                    sw_app=cur_sw, probe_flexnet=False
                )
                if isinstance(fresh_caps, dict):
                  cached_caps_holder.update(fresh_caps)
              unavail_caps = _cap_mod.match_unavailable_capability_from_context(
                  f"{code_str}\n{err_msg}\n{err_tb}",
                  cached_caps_holder,
              )
            except Exception:  # pylint: disable=broad-exception-caught
              pass
          finally:
            if cur_sw is not None and self._bound_existing_user_sw:
              try:
                cur_sw.CommandInProgress = False
              except Exception:  # pylint: disable=broad-exception-caught
                pass

          png_b64 = None
          eff_hwnd = int(ns.get("SW_HWND") or self._sw_hwnd or 0)
          if want_png and eff_hwnd > 0:
            raw_png = _safe_capture_png(eff_hwnd, preserve_window_layout=True)
            if raw_png:
              png_b64 = base64.b64encode(raw_png).decode("ascii")

          self._jobs_completed += 1
          reply_payload: dict[str, Any] = {
              "status": status,
              "result": ns.get("result"),
              "stdout": out_buf.getvalue(),
              "stderr": err_buf.getvalue(),
              "error": err_msg,
              "viewport_png_b64": png_b64,
              "wall_time_s": round(time.perf_counter() - t0, 4),
          }
          if err_tb:
            reply_payload["traceback"] = err_tb
          if native_com_err is not None:
            reply_payload["native_com_error"] = native_com_err
          if unavail_caps:
            reply_payload["unavailable_capabilities"] = unavail_caps
          reply_q.put(reply_payload)
        except _LocalSwLicenseUnreachableError as lic_err:
          reply_q.put(dict(lic_err.payload))
        except _LocalSwNotInstalledError as not_inst_err:
          reply_q.put(dict(not_inst_err.payload))
        except Exception as outer_err:  # pylint: disable=broad-exception-caught
          reply_q.put({
              "status": "error",
              "error": f"{type(outer_err).__name__}: {outer_err}",
          })
        finally:
          with self._inflight_lock:
            self._busy = False
            self._inflight_op = ""
            self._inflight_started_at = 0.0
            self._sta_wedged = False
            self._sta_wedged_op = ""
            self._sta_wedged_since = 0.0
    finally:
      if initialized_com and pythoncom is not None:
        pythoncom.CoUninitialize()


_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_get_health(port: int, timeout_s: float = 2.0) -> dict[str, Any]:
  """Queries `GET http://127.0.0.1:<port>/health` with a short timeout."""
  return adapter_transport.http_get_health(
      port,
      timeout_s=timeout_s,
      opener=_LOOPBACK_OPENER,
      wrap_non_dict_raw=True,
      headers=_local_com_auth_headers_for_port(port) or None,
      auth_env_keys=(
          "GEMCAD_SW_DAEMON_TOKEN",
          "GEMCAD_DAEMON_TOKEN",
          "GEMCAD_LOOPBACK_TOKEN",
      ),
  )


def _is_daemon_http_reachable_for_bypass(
    health: Mapping[str, Any] | None,
) -> bool:
  """Returns True when `/health` reached a listening SW daemon HTTP server.

  Requires an explicit SolidWorks daemon state (`ok`, `warming_up`,
  `respawning`, or `unhealthy` with `daemon_version`). Bare HTTP 503 or Uplink
  offline payloads (`status="unreachable"` / `"error"`) return False so offline
  hosts still hit the fast `needs_ssh_reconnect` path.
  """
  if not isinstance(health, Mapping):
    return False
  st = str(health.get("status") or "").strip().lower()
  if st in ("ok", "warming_up", "respawning"):
    return True
  daemon_st = str(health.get("daemon_status") or "").strip().lower()
  if daemon_st in ("warming_up", "respawning"):
    return True
  has_daemon_ver = bool(str(health.get("daemon_version") or "").strip())
  if has_daemon_ver and (st == "unhealthy" or daemon_st == "unhealthy"):
    return True
  return False


def _is_non_com_sw_status_probe(
    tool_name: str, arguments: Mapping[str, Any] | None
) -> bool:
  """Returns True for SW status/audit probes that bypass the COM worker queue."""
  if tool_name in (
      "sw_list_windows_sessions_and_projects",
      "sw_pdm_and_storage_status",
  ):
    return True
  if tool_name != "sw_addin_and_entitlement_audit":
    return False
  args = arguments if isinstance(arguments, Mapping) else {}
  raw_orig = args.get("ray_origins_mm_json")
  raw_dirs = args.get("ray_directions_json")
  orig_str = (
      json.dumps(raw_orig)
      if isinstance(raw_orig, (list, tuple))
      else str(raw_orig or "")
  )
  dirs_str = (
      json.dumps(raw_dirs)
      if isinstance(raw_dirs, (list, tuple))
      else str(raw_dirs or "")
  )
  has_active_doc_actions = bool(
      args.get("probe_study_creation")
      or args.get("run_dimxpert")
      or args.get("run_sustainability")
      or (orig_str.strip() and dirs_str.strip())
  )
  return not has_active_doc_actions


def _default_scratch_dir(conversation_id: str, backend: str) -> str:
  """Resolves an owner-only (`0700`) non-CitC scratch directory for `conversation_id`."""
  return adapter_transport.default_scratch_dir(
      conversation_id,
      "solidworks",
      backend,
      fallback_prefix=f"gemcad_sw_{backend}_",
      prefer_brain_dir=True,
  )


_SW_RPC_UNAVAILABLE_MARKERS: tuple[str, ...] = (
    "-2147023174",
    "0x800706ba",
    "rpc server is unavailable",
    "rpc_e_disconnected",
    "-2147417848",
    "0x80010108",
    "object invoked has disconnected",
)


def _is_sw_rpc_unavailable_error(err_text: str) -> bool:
  """Returns True when `err_text` indicates a dead/disconnected COM RPC server."""
  low = str(err_text or "").lower()
  return any(marker in low for marker in _SW_RPC_UNAVAILABLE_MARKERS)


def _build_sw_rpc_unavailable_response(
    sw_pid: int,
    raw_error: str,
    available_user_sessions: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
  """Builds a structured non-destructive response for stale COM RPC handles."""
  out: dict[str, Any] = {
      "status": "error",
      "error_code": "sw_rpc_unavailable",
      "mode": "attach_live",
      "sw_pid": int(sw_pid),
      "user_session_preserved": True,
      "error": (
          f"SolidWorks COM RPC server for PID {int(sw_pid)} is unavailable or"
          " disconnected (the window likely closed, crashed, or restarted"
          " before attachment completed). Verify SolidWorks is open on the"
          " Windows desktop and re-run sw_list_windows_sessions_and_projects()"
          " followed by sw_attach_or_open_project(mode='attach_live'), or pass"
          " windows_file_path=... with mode='working_copy'."
      ),
      "com_detail": str(raw_error or ""),
  }
  if available_user_sessions is not None:
    out["available_user_sessions"] = list(available_user_sessions)
  return out


def _build_session_exec_wrapper(
    orig_code: str,
    *,
    attached_pid: int,
    attached_doc_title: str,
    protect_close: bool,
    capture_attached_png: bool,
    protected_doc_titles: Sequence[str] = (),
    preload_sw_helpers: bool = False,
) -> str:
  """Wraps `/exec` Python code to bind an attached ROT PID & guard user tabs."""
  prot_list = [str(t) for t in protected_doc_titles if str(t).strip()]
  preamble = script_loader.render_python_script(
      "sw_session_guard_preamble.py",
      config={
          "attached_pid": int(attached_pid),
          "attached_doc_title": str(attached_doc_title or ""),
          "protect_close": bool(protect_close),
          "protected_doc_titles": prot_list,
          "preload_sw_helpers": bool(preload_sw_helpers),
          "local_inproc_bridge_flag": _LOCAL_INPROC_BRIDGE_FLAG,
      },
      subdir="remote_scripts",
      anchor_file=__file__,
      pass_globals=True,
  )
  postamble = script_loader.render_python_script(
      "sw_attached_viewport_postamble.py",
      config={
          "capture_attached_png": bool(
              capture_attached_png and attached_pid > 0
          ),
      },
      subdir="remote_scripts",
      anchor_file=__file__,
      pass_globals=True,
  )
  combined = preamble + "\n" + orig_code + "\n" + postamble
  future_re = re.compile(
      r"^[ \t]*from[ \t]+__future__[ \t]+import[ \t]+annotations["
      r" \t]*(?:#.*)?\r?\n?",
      re.MULTILINE,
  )
  cleaned, n_future = future_re.subn("", combined)
  if n_future:
    return "from __future__ import annotations\n\n" + cleaned
  return combined


class _GemCadSessionMixin:
  """Mixin adding live-session attach, multi-part project, PDM, and PLM tools.

  Preserves 100% behavioral parity with `SolidWorksStatefulSession` during
  isolated worker runs while protecting open user tabs whenever attached to an
  engineer's desktop SolidWorks window or editing an in-place project.
  """

  _attached_sw_pid: int = 0
  _attached_doc_title: str = ""
  _protect_user_session: bool = False
  _project_mode: str = "isolated_worker"
  _source_project_path: str = ""
  _working_copy_dir: str = ""
  _protected_user_doc_titles: tuple[str, ...] = ()
  _auto_attach_user_session: bool = False
  _explicitly_detached: bool = False
  _sw_mod: Any = None

  def _attachment_state_file_path(self) -> str:
    ws_dir = str(getattr(self, "local_workspace_dir", "") or "")
    if not ws_dir:
      return ""
    return os.path.join(ws_dir, "gemcad_attachment_state.json")

  def _save_attachment_state(self) -> None:
    """Persists attachment state so CLI and MCP processes stay synchronized."""
    fp = self._attachment_state_file_path()
    if not fp:
      return
    try:
      os.makedirs(os.path.dirname(os.path.abspath(fp)), exist_ok=True)
      payload = {
          "attached_sw_pid": int(self._attached_sw_pid or 0),
          "attached_doc_title": str(self._attached_doc_title or ""),
          "protect_user_session": bool(self._protect_user_session),
          "project_mode": str(self._project_mode or "isolated_worker"),
          "source_project_path": str(self._source_project_path or ""),
          "working_copy_dir": str(self._working_copy_dir or ""),
          "protected_user_doc_titles": list(
              getattr(self, "_protected_user_doc_titles", ()) or ()
          ),
          "explicitly_detached": bool(
              getattr(self, "_explicitly_detached", False)
          ),
          "updated_at": time.time(),
      }
      with open(fp, "w", encoding="utf-8") as sf:
        json.dump(payload, sf, indent=2)
    except OSError:
      pass

  def _load_attachment_state(self) -> None:
    """Reloads persisted attachment state if updated by a sibling process."""
    fp = self._attachment_state_file_path()
    if not fp or not os.path.isfile(fp):
      return
    try:
      with open(fp, "r", encoding="utf-8") as sf:
        data = json.load(sf)
      if isinstance(data, dict):
        self._attached_sw_pid = int(data.get("attached_sw_pid") or 0)
        self._attached_doc_title = str(data.get("attached_doc_title") or "")
        self._protect_user_session = bool(
            data.get("protect_user_session", False)
        )
        self._project_mode = str(data.get("project_mode") or "isolated_worker")
        self._source_project_path = str(data.get("source_project_path") or "")
        self._working_copy_dir = str(data.get("working_copy_dir") or "")
        self._explicitly_detached = bool(data.get("explicitly_detached", False))
        raw_prot = data.get("protected_user_doc_titles")
        if isinstance(raw_prot, list):
          self._protected_user_doc_titles = tuple(
              str(x) for x in raw_prot if str(x).strip()
          )
    except (OSError, ValueError):
      pass

  def _raw_worker_exec(
      self,
      python_code: str,
      *,
      preload_sw_helpers: bool = True,
      timeout_s: float | None = None,
      require_lease: bool = False,
      allow_no_sw: bool = False,
      no_kill_on_timeout: bool = False,
      bind_existing_if_open: bool | None = None,
      bypass_com_queue: bool = False,
  ) -> dict[str, Any]:
    """Executes `python_code` on a background worker without ROT rebinding.

    When `require_lease=False` and no worker slot is currently leased, routes
    the read-only query to any healthy worker port WITHOUT acquiring an
    exclusive flock or calling `CloseAllDocuments(True)`.
    """
    port = getattr(self, "_leased_port", None)
    if not require_lease:
      cand_ports = tuple(
          getattr(self, "worker_ports", CLOUDTOP_PORTS) or CLOUDTOP_PORTS
      )
      att_pid_hint = int(getattr(self, "_attached_sw_pid", 0) or 0)
      need_idle_search = port is None
      unhealthy_leased_port: int | None = None
      leased_health: dict[str, Any] | None = None
      if port is not None and any(int(p) != int(port) for p in cand_ports):
        leased_port_int = int(port)
        leased_health = _http_get_health(leased_port_int, timeout_s=1.5)
        leased_unhealthy = leased_health.get("status") != "ok" or (
            not bypass_com_queue
            and (
                bool(leased_health.get("busy", False))
                or bool(leased_health.get("warming_up", False))
                or (
                    not allow_no_sw
                    and int(leased_health.get("sw_pid") or 0) <= 0
                )
            )
        )
        if leased_unhealthy:
          need_idle_search = True
          unhealthy_leased_port = leased_port_int
      if need_idle_search:
        try:
          self._ensure_ssh_port_forwards()  # type: ignore[attr-defined]
        except Exception:  # pylint: disable=broad-exception-caught
          pass
        probe_ports = [
            int(p)
            for p in cand_ports
            if unhealthy_leased_port is None or int(p) != unhealthy_leased_port
        ]
        health_by_port = dict(
            zip(
                probe_ports,
                adapter_transport.probe_ports_health_parallel(
                    probe_ports, timeout_s=1.5, health_fn=_http_get_health
                ),
                strict=True,
            )
        )
        any_ok_port = None
        any_daemon_http_port = None
        fallback_ok_port = None
        idle_ok_port = None
        matched_idle_port = None
        for p_int in probe_ports:
          h = health_by_port.get(p_int, {})
          if (
              any_daemon_http_port is None
              and _is_daemon_http_reachable_for_bypass(h)
          ):
            any_daemon_http_port = p_int
          if h.get("status") != "ok":
            continue
          if any_ok_port is None:
            any_ok_port = p_int
          is_ready_sw = allow_no_sw or (
              not bool(h.get("warming_up", False))
              and int(h.get("sw_pid") or 0) > 0
          )
          if fallback_ok_port is None and not bool(h.get("warming_up", False)):
            fallback_ok_port = p_int
          if not h.get("busy", False) and is_ready_sw:
            if att_pid_hint > 0 and int(h.get("sw_pid") or 0) == att_pid_hint:
              matched_idle_port = p_int
              break
            if idle_ok_port is None:
              idle_ok_port = p_int
        if (
            any_daemon_http_port is None
            and unhealthy_leased_port is not None
            and _is_daemon_http_reachable_for_bypass(leased_health)
        ):
          any_daemon_http_port = unhealthy_leased_port
        if matched_idle_port is not None:
          port = matched_idle_port
        elif idle_ok_port is not None:
          port = idle_ok_port
        elif bypass_com_queue and any_ok_port is not None:
          port = any_ok_port
        elif bypass_com_queue and any_daemon_http_port is not None:
          port = any_daemon_http_port
        else:
          all_probed_healths: list[dict[str, Any]] = [
              h
              for h in health_by_port.values()
              if isinstance(h, Mapping) and h.get("status") == "ok"
          ]
          if (
              unhealthy_leased_port is not None
              and isinstance(leased_health, Mapping)
              and leased_health.get("status") == "ok"
          ):
            all_probed_healths.append(dict(leased_health))
          if all_probed_healths and all(
              bool(h.get("busy", False)) or bool(h.get("warming_up", False))
              for h in all_probed_healths
          ):
            all_warming = all(
                bool(h.get("warming_up", False)) for h in all_probed_healths
            )
            return {
                "status": "session_busy",
                "ok": True,
                "busy": True,
                "error_code": (
                    "sw_worker_warming_up" if all_warming else "sw_worker_busy"
                ),
                "busy_reason": (
                    "sw_worker_warming_up" if all_warming else "sw_worker_busy"
                ),
                "wait_for_user": False,
                "recommended_poll_after_s": 5 if all_warming else 8,
                "error": (
                    "All reachable SolidWorks workers are currently"
                    + (
                        " warming up."
                        if all_warming
                        else " busy executing another CAD operation."
                    )
                ),
            }
          if fallback_ok_port is not None:
            port = fallback_ok_port
    if port is None:
      port = self.ensure_leased()  # type: ignore[attr-defined]
    exec_body: dict[str, Any] = {
        "python_code": python_code,
        "close_all_before": False,
        "preload_sw_helpers": preload_sw_helpers,
        "allow_no_sw": allow_no_sw,
        "_raw_worker_exec": True,
    }
    if bind_existing_if_open is not None:
      exec_body["bind_existing_if_open"] = bool(bind_existing_if_open)
    elif allow_no_sw:
      exec_body["bind_existing_if_open"] = False
    if no_kill_on_timeout:
      exec_body["no_kill_on_timeout"] = True
    if bypass_com_queue:
      exec_body["bypass_com_queue"] = True
    return self._http_post_json(  # type: ignore[attr-defined]
        port,
        "/exec",
        exec_body,
        timeout_s=timeout_s,
    )

  def _http_post_json(
      self,
      port: int,
      path: str,
      payload: dict[str, Any],
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Intercepts `/exec` when attached to a live session or guarding tabs."""
    self._load_attachment_state()
    eff_payload = dict(payload)
    is_raw = bool(eff_payload.pop("_raw_worker_exec", False))
    suppress_rpc_detach = bool(eff_payload.pop("_suppress_rpc_detach", False))
    attached_pid = int(getattr(self, "_attached_sw_pid", 0) or 0)
    protect_close = bool(getattr(self, "_protect_user_session", False))
    want_attached_png = False

    if path == "/exec" and not is_raw and (attached_pid > 0 or protect_close):
      if protect_close:
        eff_payload["close_all_before"] = False
        eff_payload["protect_user_session"] = True
      if attached_pid > 0:
        eff_payload["allow_no_sw"] = True
        eff_payload["no_kill_on_timeout"] = True
        eff_payload["attached_sw_pid"] = attached_pid
      if attached_pid > 0 and eff_payload.get("capture_viewport_png"):
        want_attached_png = True
        eff_payload["capture_viewport_png"] = False
      eff_payload["python_code"] = _build_session_exec_wrapper(
          str(eff_payload.get("python_code") or ""),
          attached_pid=attached_pid,
          attached_doc_title=str(getattr(self, "_attached_doc_title", "")),
          protect_close=protect_close,
          capture_attached_png=want_attached_png,
          protected_doc_titles=getattr(self, "_protected_user_doc_titles", ())
          or (),
          preload_sw_helpers=bool(eff_payload.get("preload_sw_helpers", False)),
      )
    if (
        path == "/exec"
        and not is_raw
        and attached_pid <= 0
        and (
            bool(getattr(self, "_explicitly_detached", False))
            or str(getattr(self, "_project_mode", ""))
            in ("working_copy", "in_place")
        )
    ):
      # Detached, working-copy, and in-place background workers must stay
      # isolated from any interactive desktop SLDWORKS.exe even when
      # `_protect_user_session` is enabled.
      eff_payload.setdefault("bind_existing_if_open", False)

    resp = super()._http_post_json(port, path, eff_payload, timeout_s=timeout_s)  # type: ignore[misc]
    res_obj = resp.get("result")
    if isinstance(res_obj, dict) and res_obj.get("__gemcad_wrapped__"):
      if res_obj.get("attached_png_b64"):
        resp["viewport_png_b64"] = res_obj["attached_png_b64"]
      resp["result"] = res_obj.get("inner_result")
    if (
        path == "/exec"
        and not is_raw
        and not suppress_rpc_detach
        and attached_pid > 0
    ):
      err_blob = (
          f"{resp.get('error') or ''} {resp.get('traceback') or ''}"
      ).strip()
      if resp.get("status") != "ok" and _is_sw_rpc_unavailable_error(err_blob):
        self._attached_sw_pid = 0
        self._attached_doc_title = ""
        self._project_mode = "isolated_worker"
        self._save_attachment_state()
        try:
          super()._http_post_json(  # type: ignore[misc]
              port,
              "/detach",
              {"prev_pid": attached_pid},
              timeout_s=3.0,
          )
        except Exception:  # pylint: disable=broad-exception-caught
          pass
        out_rpc = _build_sw_rpc_unavailable_response(
            attached_pid,
            str(resp.get("error") or err_blob[:400]),
        )
        out_rpc["detached_stale_pid"] = attached_pid
        return out_rpc
    return resp

  def sw_render_inspection_pack(
      self,
      tag: str = "iter",
      section_axis: str = "Y",
      section_offset_mm: float = 0.0,
      keep_simulation_plot: bool = False,
      views_json: str = "",
      target_doc: str = "",
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Renders multi-angle + 3-plane section sheets without closing user tabs."""
    self._load_attachment_state()
    tag = str(tag or "iter")
    section_axis = str(section_axis or "Y")
    safe_offset_mm = _safe_float(section_offset_mm, 0.0)
    views_json = str(views_json or "")
    target_doc = str(target_doc or "")
    if not getattr(self, "_protect_user_session", False):
      return super().sw_render_inspection_pack(  # type: ignore[misc]
          tag=tag,
          section_axis=section_axis,
          section_offset_mm=safe_offset_mm,
          keep_simulation_plot=keep_simulation_plot,
          views_json=views_json,
          target_doc=target_doc,
          timeout_s=timeout_s,
      )

    port = self.ensure_leased()  # type: ignore[attr-defined]
    safe_tag = re.sub(r"[^a-zA-Z0-9_-]+", "_", tag.strip() or "iter")
    unique_tag = f"{safe_tag}_{int(time.time() * 1000)}_{secrets.token_hex(3)}"
    rem_dir = getattr(self, "_remote_session_dir", "")
    local_ws = getattr(self, "local_workspace_dir", "")
    remote_6angle = f"{rem_dir}\\{unique_tag}_multiview_6angle.png"
    remote_section = f"{rem_dir}\\{unique_tag}_section_cuts_3plane.png"
    remote_iso = f"{rem_dir}\\{unique_tag}_iso_viewport.png"
    remote_cae = f"{rem_dir}\\{unique_tag}_cae_contour.png"
    td_clean = target_doc.strip()

    code = script_loader.render_python_script(
        "sw_render_inspection_pack.py",
        config={
            "rem_dir": rem_dir,
            "target_doc": td_clean,
            "keep_simulation_plot": bool(keep_simulation_plot),
            "views_json": str(views_json or ""),
            "section_axis": str(section_axis or ""),
            "safe_offset_mm": safe_offset_mm,
            "remote_iso": remote_iso,
            "remote_6angle": remote_6angle,
            "remote_section": remote_section,
            "remote_cae": remote_cae,
        },
        subdir="remote_scripts",
        anchor_file=__file__,
        pass_globals=True,
    )
    _eff_render_t = _opt_float(timeout_s, None)
    eff_timeout_s = (
        min(3600.0, max(30.0, _eff_render_t))
        if (_eff_render_t is not None and _eff_render_t > 0.0)
        else 150.0
    )
    resp = self._http_post_json(
        port,
        "/exec",
        {
            "python_code": code,
            "close_all_before": False,
            "preload_sw_helpers": True,
            "timeout_s": eff_timeout_s,
        },
        timeout_s=eff_timeout_s + 20.0,
    )
    res_r = resp.get("result") if isinstance(resp.get("result"), dict) else {}
    rendered_doc_title = str(res_r.get("rendered_doc_title") or "").strip()
    rendered_doc_path = str(res_r.get("rendered_doc_path") or "").strip()
    if resp.get("status") != "ok":
      err_out: dict[str, Any] = {
          "status": resp.get("status", "error"),
          "protected_user_session": True,
          "multiview_6angle_png": "",
          "section_cuts_3plane_png": "",
          "section_cut_png": "",
          "iso_viewport_png": "",
          "cae_contour_png": "",
          "rendered_doc_title": rendered_doc_title,
          "rendered_doc_path": rendered_doc_path,
          "keep_simulation_plot": bool(keep_simulation_plot),
          "error": resp.get("error", ""),
      }
      if resp.get("error_remediation"):
        err_out["error_remediation"] = resp["error_remediation"]
      elif resp.get("status") != "session_busy":
        _sw_m = sys.modules.get(type(self).__bases__[-1].__module__)
        _cls_fn = getattr(_sw_m, "classify_sw_com_error_remediation", None)
        if callable(_cls_fn):
          _rem = _cls_fn(
              str(resp.get("error") or ""),
              str(resp.get("traceback") or ""),
              resp.get("native_com_error")
              if isinstance(resp.get("native_com_error"), dict)
              else None,
          )
          if _rem is not None:
            err_out["error_remediation"] = _rem
      if (
          not err_out.get("error_code")
          and isinstance(err_out.get("error_remediation"), dict)
          and err_out["error_remediation"].get("error_code")
      ):
        err_out["error_code"] = err_out["error_remediation"]["error_code"]
      copy_fn = getattr(self, "_copy_worker_diag_fields", None)
      if callable(copy_fn):
        copy_fn(resp, err_out)
      return err_out
    renders_dir = os.path.join(local_ws, "renders")
    local_6angle = os.path.join(
        renders_dir, f"{unique_tag}_multiview_6angle.png"
    )
    local_section = os.path.join(
        renders_dir, f"{unique_tag}_section_cuts_3plane.png"
    )
    local_iso = os.path.join(renders_dir, f"{unique_tag}_iso_viewport.png")
    local_cae = os.path.join(renders_dir, f"{unique_tag}_cae_contour.png")
    p6 = self.pull_remote_file(remote_6angle, local_6angle)  # type: ignore[attr-defined]
    ps = self.pull_remote_file(remote_section, local_section)  # type: ignore[attr-defined]
    pi = self.pull_remote_file(remote_iso, local_iso)  # type: ignore[attr-defined]
    _sw_m_png = sys.modules.get(type(self).__bases__[-1].__module__)
    _ensure_png_f = getattr(_sw_m_png, "_ensure_png_file", None)
    if callable(_ensure_png_f):
      for _pr, _lp in (
          (p6, local_6angle),
          (ps, local_section),
          (pi, local_iso),
      ):
        if _pr.get("status") == "ok":
          _ensure_png_f(_lp)
    cae_ok_path = ""
    if res_r.get("remote_cae"):
      pc = self.pull_remote_file(remote_cae, local_cae)  # type: ignore[attr-defined]
      if pc.get("status") == "ok":
        if callable(_ensure_png_f):
          _ensure_png_f(local_cae)
        cae_ok_path = local_cae
        setattr(self, "_last_cae_contour_png", local_cae)
        hist = getattr(self, "_cae_contour_png_history", None)
        if isinstance(hist, dict):
          hist[safe_tag] = local_cae
        all_hist = getattr(self, "_cycle_all_cae_contour_pngs", None)
        if isinstance(all_hist, dict):
          all_hist[safe_tag] = local_cae
        try:
          shutil.copy2(
              local_cae, os.path.join(renders_dir, "latest_cae_contour.png")
          )
        except OSError:
          pass
    if pi.get("status") == "ok":
      setattr(self, "_last_viewport_png", local_iso)
    sec_ok_path = local_section if ps.get("status") == "ok" else ""
    return {
        "status": resp.get("status", "ok"),
        "protected_user_session": True,
        "multiview_6angle_png": (
            local_6angle if p6.get("status") == "ok" else ""
        ),
        "section_cuts_3plane_png": sec_ok_path,
        "section_cut_png": sec_ok_path,
        "iso_viewport_png": local_iso if pi.get("status") == "ok" else "",
        "cae_contour_png": cae_ok_path,
        "rendered_doc_title": rendered_doc_title,
        "rendered_doc_path": rendered_doc_path,
        "keep_simulation_plot": bool(keep_simulation_plot),
        "error": resp.get("error", ""),
    }

  def close(self, skip_remote: bool = False) -> None:
    """Releases worker lock without ever closing an attached user session."""
    self._load_attachment_state()
    if (
        self._protect_user_session and self._project_mode == "attach_live"
    ) or int(getattr(self, "_attached_sw_pid", 0) or 0) > 0:
      # Release worker flock only without touching documents or wiping
      # cross-process attachment state on disk.
      lock_fd = getattr(self, "_lock_fd", None)
      if lock_fd is not None:
        adapter_transport.funlock(lock_fd)
        try:
          lock_fd.close()
        except Exception:  # pylint: disable=broad-exception-caught
          pass
      setattr(self, "_lock_fd", None)
      setattr(self, "_leased_port", None)
      setattr(self, "_leased_slot", None)
      return
    self._attached_sw_pid = 0
    self._attached_doc_title = ""
    self._protect_user_session = False
    self._protected_user_doc_titles = ()
    self._project_mode = "isolated_worker"
    try:
      super().close(skip_remote=skip_remote)  # type: ignore[misc]
    except TypeError:
      super().close()  # type: ignore[misc]

  def sw_list_windows_sessions_and_projects(
      self,
      scan_directory: str = "",
      include_on_screen_context: bool = True,
  ) -> dict[str, Any]:
    """Discovers live SolidWorks desktop sessions, open tabs, and CAD vaults.

    Lists running `SLDWORKS.exe` windows, open `.SLDPRT`/`.SLDASM`/`.SLDDRW`
    tabs with Read-Only/unsaved/PDM status, and files in `scan_directory`. When
    `include_on_screen_context=True`, captures `viewport_png` and
    `on_screen_context` (bbox, features, parameters).

    Args:
      scan_directory: Optional Windows folder (e.g. `C:\\SWPDM\\<vault>`) to
        list CAD files and Read-Only/lock status.
      include_on_screen_context: If True, includes `on_screen_context` and
        `viewport_png` for the active on-screen document.

    Returns:
      Dictionary with `user_interactive_sessions`, `background_worker_sessions`,
      `on_screen_context`, `viewport_png`, `storage_roots`, `scanned_files`, and
      `current_attachment`.
    """
    self._load_attachment_state()
    code = script_loader.render_python_script(
        "sw_list_windows_sessions.py",
        config={
            "include_on_screen_context": bool(include_on_screen_context),
            "scan_directory": str(scan_directory or ""),
            "pdm_vault_doc": (
                "SOLIDWORKS PDM Vault (docs.local & docs.local; Read-Only when"
                " Checked In)"
            ),
            "swpdm_root_doc": (
                "docs.local & docs.local (Read-Only when Checked In)"
            ),
            "local_inproc_bridge_flag": _LOCAL_INPROC_BRIDGE_FLAG,
        },
        subdir="remote_scripts",
        anchor_file=__file__,
        pass_globals=True,
    )
    def _try_non_com_list_sessions(
        skipped_reason: str,
        com_error_note: str = "",
    ) -> dict[str, Any] | None:
      """Calls non-COM `/list_sessions` on any reachable worker port."""
      cand_ports_fb = list(
          getattr(self, "worker_ports", CLOUDTOP_PORTS) or CLOUDTOP_PORTS
      )
      leased_p = getattr(self, "_leased_port", None)
      if leased_p is not None and int(leased_p) not in cand_ports_fb:
        cand_ports_fb.insert(0, int(leased_p))
      for p_fb in cand_ports_fb:
        try:
          fb_resp = self._http_post_json(  # type: ignore[attr-defined]
              int(p_fb),
              "/list_sessions",
              {"scan_directory": str(scan_directory or "")},
              timeout_s=8.0,
          )
        except Exception:  # pylint: disable=broad-exception-caught
          continue
        if isinstance(fb_resp, dict) and fb_resp.get("status") == "ok":
          fb_out: dict[str, Any] = {
              "status": "ok",
              "current_attachment": {
                  "project_mode": self._project_mode,
                  "attached_sw_pid": self._attached_sw_pid,
                  "attached_doc_title": self._attached_doc_title,
                  "protect_user_session": self._protect_user_session,
                  "source_project_path": self._source_project_path,
                  "working_copy_dir": self._working_copy_dir,
              },
              "user_interactive_sessions": list(
                  fb_resp.get("user_interactive_sessions") or []
              ),
              "background_worker_sessions": list(
                  fb_resp.get("background_worker_sessions") or []
              ),
              "on_screen_context": None,
              "on_screen_context_skipped_reason": skipped_reason,
              "busy_fallback": True,
              "storage_roots": list(fb_resp.get("storage_roots") or []),
              "scan_directory": str(
                  fb_resp.get("scan_directory") or scan_directory or ""
              ),
              "scanned_files": list(fb_resp.get("scanned_files") or []),
              "project_assembly_tree": fb_resp.get("project_assembly_tree"),
              "worker_busy": bool(fb_resp.get("worker_busy", False)),
              "blocking_dialogs": list(fb_resp.get("blocking_dialogs") or []),
              "error": "",
          }
          if com_error_note:
            fb_out["worker_status_note"] = com_error_note
          return fb_out
      return None

    # Fast non-COM bypass whenever all probed worker ports are busy, warming,
    # respawning, or otherwise returning non-idle HTTP responses (avoids
    # blocking 30-40s in `ensure_leased()` / `_raw_worker_exec` even when
    # `include_on_screen_context=True`).
    if getattr(self, "_leased_port", None) is None:
      ensure_fwd = getattr(self, "_ensure_ssh_port_forwards", None)
      if callable(ensure_fwd):
        try:
          ensure_fwd()
        except Exception:  # pylint: disable=broad-exception-caught
          pass

    probe_ports_fast = tuple(
        getattr(self, "worker_ports", CLOUDTOP_PORTS) or CLOUDTOP_PORTS
    )
    fast_healths = adapter_transport.probe_ports_health_parallel(
        probe_ports_fast, timeout_s=1.0, health_fn=_http_get_health
    )
    any_idle_ready = any(
        h.get("status") == "ok"
        and not bool(h.get("busy", False))
        and not bool(h.get("warming_up", False))
        for h in fast_healths
    )

    def _is_reachable_non_idle_health(h: Mapping[str, Any]) -> bool:
      st = str(h.get("status") or "").strip().lower()
      err_low = str(h.get("error") or "").strip().lower()
      return (
          bool(h.get("busy", False))
          or bool(h.get("warming_up", False))
          or st not in ("", "ok", "unreachable")
          or "http error" in err_low
      )

    any_busy_or_warming = any(
        _is_reachable_non_idle_health(h) for h in fast_healths
    )
    if not any_idle_ready and any_busy_or_warming:
      fast_fb = _try_non_com_list_sessions("worker_com_busy")
      if fast_fb is not None:
        return fast_fb

    try:
      resp = self._raw_worker_exec(
          code,
          preload_sw_helpers=False,
          timeout_s=40.0,
          allow_no_sw=True,
          no_kill_on_timeout=True,
          bind_existing_if_open=False,
      )
    except Exception as exec_err:  # pylint: disable=broad-exception-caught
      err_text = f"{type(exec_err).__name__}: {exec_err}".strip()
      err_low = err_text.lower()
      resp = {
          "status": "error",
          "error_code": (
              "sw_worker_timeout"
              if ("timed out" in err_low or "timeout" in err_low)
              else "worker_com_unavailable"
          ),
          "error": err_text,
      }
    if resp.get("status") != "ok":
      err_code_raw = str(resp.get("error_code") or "").strip().lower()
      err_msg_raw = str(resp.get("error") or "").strip()
      if err_code_raw == "sw_worker_respawning":
        fb_reason = "worker_respawning"
      elif err_code_raw == "sw_worker_busy" or "busy" in err_msg_raw.lower():
        fb_reason = "worker_com_busy"
      elif "timed out" in err_msg_raw.lower() or "timeout" in err_code_raw:
        fb_reason = "com_discovery_timeout"
      else:
        fb_reason = "worker_com_unavailable"
      non_com_fb = _try_non_com_list_sessions(fb_reason, err_msg_raw)
      if non_com_fb is not None:
        return non_com_fb
    payload = (
        dict(resp.get("result")) if isinstance(resp.get("result"), dict) else {}
    )
    png_b64 = str(payload.pop("on_screen_viewport_png_b64", "") or "")
    local_png_path = ""
    if png_b64:
      try:
        png_bytes = base64.b64decode(png_b64)
        _sw_m_os = sys.modules.get(type(self).__bases__[-1].__module__)
        _ensure_png_b = getattr(_sw_m_os, "_ensure_png_bytes", None)
        if callable(_ensure_png_b):
          png_bytes = _ensure_png_b(png_bytes)
        if png_bytes[:8] == b"\x89PNG\r\n\x1a\n":
          local_ws = str(getattr(self, "local_workspace_dir", "") or "")
          if local_ws:
            renders_dir = os.path.join(local_ws, "renders")
            os.makedirs(renders_dir, exist_ok=True)
            local_png_path = os.path.join(renders_dir, "on_screen_viewport.png")
            with open(local_png_path, "wb") as pf:
              pf.write(png_bytes)
            setattr(self, "_last_viewport_png", local_png_path)
      except Exception:  # pylint: disable=broad-exception-caught
        local_png_path = ""
    out_list: dict[str, Any] = {
        "status": resp.get("status", "error"),
        "current_attachment": {
            "project_mode": self._project_mode,
            "attached_sw_pid": self._attached_sw_pid,
            "attached_doc_title": self._attached_doc_title,
            "protect_user_session": self._protect_user_session,
            "source_project_path": self._source_project_path,
            "working_copy_dir": self._working_copy_dir,
        },
        **payload,
        "error": resp.get("error", ""),
    }
    if local_png_path:
      out_list["viewport_png"] = local_png_path
    copy_fn = getattr(self, "_copy_worker_diag_fields", None)
    if callable(copy_fn):
      copy_fn(resp, out_list)
    return out_list

  def _find_open_user_doc_for_path(
      self,
      win_path: str,
      probe: Mapping[str, Any] | None = None,
  ) -> tuple[dict[str, Any] | None, str, dict[str, Any] | None]:
    """Checks if `win_path` (file or folder) is already open in a user session."""
    raw = win_path.strip().strip('"')
    if not raw:
      return None, "", None
    norm_target = ntpath.normcase(
        ntpath.normpath(raw.replace("/", "\\"))
    ).rstrip("\\")
    if not norm_target:
      return None, "", None
    probe_data = (
        dict(probe)
        if isinstance(probe, Mapping)
        else self.sw_list_windows_sessions_and_projects()
    )
    user_list = probe_data.get("user_interactive_sessions") or []
    for sess in user_list:
      if sess.get("rot_registered") is False:
        continue
      for d in sess.get("open_documents") or []:
        dp = str(d.get("path") or "").strip()
        if not dp:
          continue
        norm_dp = ntpath.normcase(
            ntpath.normpath(dp.replace("/", "\\"))
        ).rstrip("\\")
        if norm_dp == norm_target:
          return (
              dict(sess),
              str(d.get("title") or ntpath.basename(dp)),
              dict(d),
          )

    dir_prefix = norm_target + "\\"
    for sess in user_list:
      if sess.get("rot_registered") is False:
        continue
      in_dir_docs: list[dict[str, Any]] = []
      for d in sess.get("open_documents") or []:
        dp = str(d.get("path") or "").strip()
        if not dp:
          continue
        norm_dp = ntpath.normcase(ntpath.normpath(dp.replace("/", "\\")))
        if norm_dp.startswith(dir_prefix):
          in_dir_docs.append(d)
      if in_dir_docs:
        in_dir_docs.sort(
            key=lambda item: (
                0 if str(item.get("doc_type")) == "assembly" else 1,
                0 if bool(item.get("is_active_tab")) else 1,
            )
        )
        best = in_dir_docs[0]
        return (
            dict(sess),
            str(
                best.get("title")
                or ntpath.basename(str(best.get("path") or ""))
            ),
            dict(best),
        )
    return None, "", None

  def _find_open_user_session_for_path(
      self,
      win_path: str,
      probe: Mapping[str, Any] | None = None,
  ) -> tuple[dict[str, Any] | None, str]:
    """Checks if `win_path` (file or folder) is already open in a user session."""
    sess, title, _ = self._find_open_user_doc_for_path(win_path, probe=probe)
    return sess, title

  def sw_attach_or_open_project(
      self,
      mode: str = "auto",
      windows_file_path: str = "",
      linux_file_path: str = "",
      target_sw_pid: int = 0,
      doc_title: str = "",
      force_working_copy: bool = False,
  ) -> dict[str, Any]:
    """Attaches to a live SolidWorks desktop session or opens an existing project.

    Supports four safe workflows for hardware & PD engineers:
    - `attach_live`: Attaches directly to the engineer's already-open desktop
      `SLDWORKS.exe` window (`SolidWorks_PID_<pid>`) WITHOUT ever calling
      `CloseAllDocuments` or disturbing other open/unsaved tabs!
    - `working_copy`: Clones a Checked-In Read-Only SolidWorks PDM vault file,
      `G:\\Shared drives` file, or closed `.SLDPRT`/`.SLDASM`/`.STEP` into an
      isolated writable sandbox (`C:\\sw_pool\\gemcad_sandboxes\\...`). Note:
      if `windows_file_path` is ALREADY open and writable right on the
      engineer's desktop screen, GemCAD automatically attaches to that open
      screen window (`attach_live`) instead of opening a duplicate copy unless
      `force_working_copy=True` is explicitly passed!
    - `in_place`: Opens a writable Windows file directly in place (or attaches
      to the open tab if you already have it open on your desktop),
      automatically
      blocking if the file is Read-Only (`FILE_ATTRIBUTE_READONLY` = Checked-In
      PDM vault file) so GemCAD never bypasses PDM Check-Out locks.
    - `detach`: Detaches from an attached user SolidWorks window cleanly without
      closing any open documents.

    Args:
      mode: One of `'auto'`, `'attach_live'`, `'working_copy'`, `'in_place'`, or
        `'detach'`.
      windows_file_path: Path on Windows workstation (e.g.
        `C:\\SWPDM\\vault\\BracketAssy.SLDASM` or `G:\\Shared
        drives\\...\\Part.SLDPRT`).
      linux_file_path: Optional `.SLDPRT` / `.STEP` path on Linux/macOS (e.g.
        `/path/to/fixture.step`) to upload to Windows.
      target_sw_pid: Optional specific `SLDWORKS.exe` PID for `attach_live`
        (leave `0` to auto-select the engineer's interactive desktop window).
      doc_title: Optional open tab title (e.g. `'ActiveHousing.SLDPRT'`) to
        activate inside an attached SolidWorks window.
      force_working_copy: Set True ONLY when the user explicitly asks to clone a
        separate sandbox copy of a writable file they already have open on
        screen. Leave False (default) so on-screen writable files are edited
        directly in the open window.

    Returns:
      Dictionary describing the active attachment/project mode, open document,
      cloned component files (if `working_copy`), and live B-Rep summary.
    """
    self._load_attachment_state()
    clean_mode = str(mode or "").strip().lower() or "auto"
    initial_mode = clean_mode
    win_path = str(windows_file_path or "").strip()
    lin_path = str(linux_file_path or "").strip()
    req_pid = _safe_int(target_sw_pid, 0)
    explicit_target_pid = req_pid
    req_title = str(doc_title or "").strip()

    if clean_mode == "detach":
      prev_pid = int(self._attached_sw_pid or 0)
      daemon_detached = False
      detach_port = getattr(self, "_leased_port", None)
      if detach_port is None:
        cand_ports = tuple(getattr(self, "worker_ports", ()) or ())
        fallback_port = None
        for cand_p in cand_ports:
          h_info = _http_get_health(int(cand_p), timeout_s=1.0)
          if h_info.get("status") == "ok":
            if fallback_port is None:
              fallback_port = int(cand_p)
            if prev_pid > 0 and int(h_info.get("sw_pid") or 0) == prev_pid:
              detach_port = int(cand_p)
              break
        if detach_port is None:
          detach_port = fallback_port
      if detach_port is not None:
        target_port = int(detach_port)

        def _detach_rpc(
            method: str,
            path: str,
            payload: Mapping[str, Any],
            timeout: float = 4.0,
        ) -> dict[str, Any]:
          del method
          return self._http_post_json(
              target_port, path, dict(payload), timeout_s=timeout
          )

        daemon_detached, detach_resp = (
            adapter_transport.best_effort_daemon_detach(
                _detach_rpc,
                {"prev_pid": prev_pid},
                suite_label="SolidWorks",
                timeout_s=4.0,
            )
        )
      else:
        detach_resp = {}
      self._attached_sw_pid = 0
      self._attached_doc_title = ""
      self._protect_user_session = False
      self._protected_user_doc_titles = ()
      self._explicitly_detached = True
      self._project_mode = "isolated_worker"
      self._save_attachment_state()
      detach_out: dict[str, Any] = {
          "status": "ok",
          "mode": "detach",
          "detached_from_sw_pid": prev_pid,
          "daemon_detached": daemon_detached,
          "message": (
              "Detached cleanly from interactive SolidWorks session without "
              "closing any open tabs."
          ),
      }
      active_sw_cnt = _safe_int(
          (detach_resp or {}).get("active_sldworks_count")
          if isinstance(detach_resp, Mapping)
          else 0,
          0,
      )
      if active_sw_cnt > 0:
        detach_out["active_sldworks_count"] = active_sw_cnt
      if active_sw_cnt >= 3:
        detach_out["gdi_heap_warning"] = (
            f"Detected {active_sw_cnt} concurrent SLDWORKS.exe processes on"
            " Windows. Avoid spawning additional SolidWorks instances to"
            " prevent GDI/Desktop Heap exhaustion; re-attach to an existing"
            " PID or close unused SolidWorks windows."
        )
      return detach_out

    reused_open_user_tab = False
    reused_reason = ""
    cached_probe: dict[str, Any] | None = None
    if (
        clean_mode in ("auto", "in_place", "working_copy")
        and win_path
        and not lin_path
    ):
      cached_probe = self.sw_list_windows_sessions_and_projects()
      matched_sess, matched_title, matched_doc = (
          self._find_open_user_doc_for_path(win_path, probe=cached_probe)
      )
      if matched_sess is not None:
        doc_is_ro = bool(
            (matched_doc or {}).get("file_read_only_on_disk", False)
            or (matched_doc or {}).get("is_opened_read_only", False)
        )
        if clean_mode in ("auto", "in_place") or (
            clean_mode == "working_copy"
            and not bool(force_working_copy)
            and not doc_is_ro
        ):
          clean_mode = "attach_live"
          req_pid = int(matched_sess["sw_pid"])
          req_title = req_title or matched_title
          win_path = ""
          reused_open_user_tab = True
          reused_reason = "writable_file_already_open_on_screen"

    if clean_mode == "auto":
      if req_pid > 0 or (not win_path and not lin_path):
        clean_mode = "attach_live"
      else:
        clean_mode = "working_copy"

    if clean_mode not in ("attach_live", "working_copy", "in_place"):
      return {
          "status": "error",
          "error": (
              f"Unsupported mode {mode!r}. Expected 'auto', 'attach_live', "
              "'working_copy', 'in_place', or 'detach'."
          ),
      }

    # Mode 1: Attach live to engineer's already-open desktop SolidWorks window!
    if clean_mode == "attach_live":
      can_recheck_once = (
          initial_mode in ("auto", "attach_live") and explicit_target_pid <= 0
      )
      last_rpc_pid = 0
      last_rpc_err = ""
      for attach_attempt in range(2):
        probe = (
            cached_probe
            if cached_probe is not None
            else self.sw_list_windows_sessions_and_projects()
        )
        cached_probe = None
        user_list = probe.get("user_interactive_sessions") or []
        probe_err = str(probe.get("error") or "")
        if probe.get("status") != "ok" and _is_sw_rpc_unavailable_error(
            probe_err
        ):
          if attach_attempt == 0 and can_recheck_once:
            last_rpc_pid = req_pid
            last_rpc_err = probe_err
            req_pid = 0
            continue
          return _build_sw_rpc_unavailable_response(
              req_pid, probe_err, available_user_sessions=user_list
          )
        chosen: dict[str, Any] | None = None
        if req_pid > 0:
          all_s = list(user_list) + list(
              probe.get("background_worker_sessions") or []
          )
          chosen = next(
              (s for s in all_s if int(s.get("sw_pid", 0)) == req_pid), None
          )
          if chosen is None:
            return {
                "status": "error",
                "error": (
                    f"SolidWorks PID {req_pid} was not found in Windows ROT."
                ),
                "available_user_sessions": user_list,
            }
        else:
          if not user_list:
            if last_rpc_err:
              return _build_sw_rpc_unavailable_response(
                  last_rpc_pid, last_rpc_err, available_user_sessions=[]
              )
            host_label = (
                "your remote Windows workstation"
                if adapter_transport._is_external_mode()  # pylint: disable=protected-access
                else "your Windows Cloudtop"
            )
            return {
                "status": "error",
                "error": (
                    "No interactive desktop SolidWorks window is currently open"
                    " outside GemCAD's background worker pool. Open your part"
                    f" or assembly in SolidWorks on {host_label}, or"
                    " pass windows_file_path=... with mode='working_copy'."
                ),
            }
          if req_title:
            for sess in user_list:
              for d in sess.get("open_documents") or []:
                t_low = str(d.get("title") or "").lower()
                if (
                    t_low == req_title.lower()
                    or os.path.splitext(t_low)[0]
                    == os.path.splitext(req_title.lower())[0]
                ):
                  chosen = sess
                  req_title = str(d.get("title") or req_title)
                  break
              if chosen is not None:
                break
          if chosen is None:
            non_empty_s = [
                s for s in user_list if int(s.get("open_doc_count") or 0) > 0
            ]
            if len(user_list) == 1:
              chosen = user_list[0]
            elif len(non_empty_s) == 1:
              chosen = non_empty_s[0]
            else:
              return {
                  "status": "needs_selection",
                  "error": (
                      "Multiple interactive SolidWorks windows are open."
                      " Specify target_sw_pid or doc_title to choose which one"
                      " to attach."
                  ),
                  "available_user_sessions": user_list,
              }

        resolved_pid = int(chosen["sw_pid"])
        resolved_title = req_title or str(chosen.get("active_doc_title") or "")
        extra_open_titles: list[str] = []

        if chosen.get("rot_registered") is False:
          # Strict user-session safety: NEVER kill, close, or restart a
          # user-started SolidWorks process! Perform a non-destructive COM bind
          # check (ROT + GetActiveObject) and report if blocked by a modal
          # dialog.
          check_bind_code = script_loader.render_python_script(
              "sw_attach_live_rot.py",
              config={"target_pid": resolved_pid},
              subdir="remote_scripts",
              anchor_file=__file__,
              pass_globals=True,
          )
          bind_resp = self._raw_worker_exec(
              check_bind_code,
              preload_sw_helpers=False,
              timeout_s=15.0,
              allow_no_sw=True,
              no_kill_on_timeout=True,
              bind_existing_if_open=False,
          )
          bind_info = (
              bind_resp.get("result")
              if isinstance(bind_resp.get("result"), dict)
              else {}
          )
          if not bind_info.get("bound_ok"):
            bind_detail = str(
                bind_info.get("bind_error") or bind_resp.get("error") or ""
            )
            if _is_sw_rpc_unavailable_error(bind_detail):
              if attach_attempt == 0 and can_recheck_once:
                last_rpc_pid = resolved_pid
                last_rpc_err = bind_detail
                req_pid = 0
                continue
              return _build_sw_rpc_unavailable_response(
                  resolved_pid, bind_detail, available_user_sessions=user_list
              )
            pre_dlgs = list(bind_info.get("blocking_dialogs") or [])
            ui_resp = bind_info.get("ui_responsive")
            ui_busy_only = (
                isinstance(ui_resp, bool) and not ui_resp and not pre_dlgs
            )
            if pre_dlgs:
              sw_busy_reason = "modal_dialog_open"
            elif ui_busy_only:
              sw_busy_reason = "ui_thread_busy"
            else:
              sw_busy_reason = "com_busy_or_dialog"
            out_busy: dict[str, Any] = {
                "status": "session_busy",
                "ok": True,
                "busy": True,
                "attached": False,
                "busy_reason": sw_busy_reason,
                "wait_for_user": not ui_busy_only,
                "recommended_poll_after_s": 10 if ui_busy_only else None,
                "error_code": "blocked_com_busy_or_dialog",
                "mode": "attach_live",
                "sw_pid": resolved_pid,
                "window_title": str(chosen.get("window_title") or ""),
                "user_session_preserved": True,
                "error": (
                    f"User SolidWorks session (PID {resolved_pid}) is open on"
                    " the desktop, but its COM Automation interface is"
                    " currently unavailable or blocked (for example, a modal"
                    " dialog box, unsaved prompt, property page, or active"
                    " rebuild/export). GemCAD never closes or restarts a"
                    " user-started SolidWorks session. Wait for any active"
                    " operation to finish or ask the user to dismiss any open"
                    " dialog in SolidWorks and retry."
                ),
                "com_detail": bind_detail,
            }
            if pre_dlgs:
              out_busy["blocking_dialogs"] = pre_dlgs
            if bind_info.get("pre_check_aborted"):
              out_busy["pre_check_aborted"] = True
            return out_busy
          if not resolved_title and bind_info.get("active_doc_title"):
            resolved_title = str(bind_info["active_doc_title"])
          for ot in bind_info.get("open_titles") or []:
            if ot:
              extra_open_titles.append(str(ot))

        prot_titles: list[str] = []
        for d in chosen.get("open_documents") or []:
          t_val = str(d.get("title") or "").strip()
          p_val = str(d.get("path") or "").strip()
          if t_val and t_val not in prot_titles:
            prot_titles.append(t_val)
          if p_val:
            bn = ntpath.basename(p_val)
            if bn and bn not in prot_titles:
              prot_titles.append(bn)
        for ot in extra_open_titles:
          if ot and ot not in prot_titles:
            prot_titles.append(ot)

        hosted_wslot = chosen.get("hosted_in_worker_slot")
        if hosted_wslot is not None:
          try:
            wslot_i = int(hosted_wslot)
            cur_slot = getattr(self, "_leased_slot", None)
            if cur_slot is not None and int(cur_slot) != wslot_i:
              lock_fd = getattr(self, "_lock_fd", None)
              if lock_fd is not None:
                adapter_transport.funlock(lock_fd)
                try:
                  lock_fd.close()
                except Exception:  # pylint: disable=broad-exception-caught
                  pass
              setattr(self, "_lock_fd", None)
              setattr(self, "_leased_port", None)
              setattr(self, "_leased_slot", None)
            setattr(self, "preferred_slot", wslot_i)
            setattr(self, "_last_leased_slot", wslot_i)
          except (TypeError, ValueError):
            pass
        self._attached_sw_pid = resolved_pid
        self._attached_doc_title = resolved_title
        self._protect_user_session = True
        self._protected_user_doc_titles = tuple(prot_titles)
        self._explicitly_detached = False
        self._project_mode = "attach_live"
        self._save_attachment_state()

        # If user also passed a windows_file_path while attaching live, activate
        # it if already open, or open it non-destructively as an additional tab!
        attach_code = script_loader.render_python_script(
            "sw_attach_open_doc.py",
            config={
                "win_path": win_path,
                "resolved_title": resolved_title,
            },
            subdir="remote_scripts",
            anchor_file=__file__,
            pass_globals=True,
        )
        port = self.ensure_leased()  # type: ignore[attr-defined]
        exec_res = self._http_post_json(  # type: ignore[attr-defined]
            port,
            "/exec",
            {
                "python_code": attach_code,
                "close_all_before": False,
                "preload_sw_helpers": True,
                "capture_viewport_png": True,
                "no_kill_on_timeout": True,
                "_suppress_rpc_detach": True,
            },
            timeout_s=45.0,
        )
        exec_err_txt = str(exec_res.get("error") or "")
        if exec_res.get("status") != "ok" and _is_sw_rpc_unavailable_error(
            exec_err_txt
        ):
          self._attached_sw_pid = 0
          self._attached_doc_title = ""
          self._protect_user_session = False
          self._protected_user_doc_titles = ()
          self._project_mode = "isolated_worker"
          self._save_attachment_state()
          if attach_attempt == 0 and can_recheck_once:
            last_rpc_pid = resolved_pid
            last_rpc_err = exec_err_txt
            req_pid = 0
            continue
          return _build_sw_rpc_unavailable_response(
              resolved_pid, exec_err_txt, available_user_sessions=user_list
          )
        doc_summary = (
            exec_res.get("result")
            if isinstance(exec_res.get("result"), dict)
            else {}
        )
        if doc_summary.get("title"):
          self._attached_doc_title = str(doc_summary["title"])
          self._save_attachment_state()
        local_att_png = ""
        b64_att = exec_res.get("viewport_png_b64") or doc_summary.get(
            "viewport_png_b64"
        )
        if b64_att:
          try:
            png_bytes = base64.b64decode(b64_att)
            local_ws = str(getattr(self, "local_workspace_dir", "") or "")
            if local_ws and png_bytes[:8] == b"\x89PNG\r\n\x1a\n":
              renders_dir = os.path.join(local_ws, "renders")
              os.makedirs(renders_dir, exist_ok=True)
              local_att_png = os.path.join(
                  renders_dir, "attach_live_viewport.png"
              )
              with open(local_att_png, "wb") as pf:
                pf.write(png_bytes)
              setattr(self, "_last_viewport_png", local_att_png)
          except Exception:  # pylint: disable=broad-exception-caught
            local_att_png = ""
        out_payload: dict[str, Any] = {
            "status": exec_res.get("status", "ok"),
            "mode": "attach_live",
            "attached_sw_pid": self._attached_sw_pid,
            "attached_doc_title": self._attached_doc_title,
            "protect_user_session": True,
            "close_all_documents_blocked": True,
            "open_tabs_in_window": chosen.get("open_documents", []),
            "active_document": doc_summary,
            "error": exec_err_txt,
        }
        if exec_res.get("non_destructive_timeout"):
          out_payload["non_destructive_timeout"] = True
          out_payload["user_session_preserved"] = True
        if local_att_png:
          out_payload["viewport_png"] = local_att_png
        if reused_open_user_tab:
          out_payload["reused_open_user_tab"] = True
          if reused_reason:
            out_payload["reused_reason"] = reused_reason
        copy_fn = getattr(self, "_copy_worker_diag_fields", None)
        if callable(copy_fn):
          copy_fn(exec_res, out_payload)
        return out_payload

    # Modes 2 & 3 operate inside the isolated GemCAD background worker:
    self._attached_sw_pid = 0
    self._attached_doc_title = ""
    self._save_attachment_state()
    port = self.ensure_leased()  # type: ignore[attr-defined]
    run_id = str(getattr(self, "run_id", "gemcad"))

    # Optional upload from Linux / CitC file or multi-file project directory first
    uploaded_linux_files: list[str] = []
    if lin_path:
      lin_resolved = os.path.abspath(os.path.expanduser(lin_path))
      if not os.path.exists(lin_resolved):
        return {
            "status": "error",
            "error": f"Linux path not found: {lin_resolved}",
        }
      cad_exts = (
          ".sldprt",
          ".sldasm",
          ".slddrw",
          ".step",
          ".stp",
          ".iges",
          ".igs",
          ".x_t",
          ".x_b",
      )
      base_fn = os.path.basename(lin_resolved.rstrip("/\\")) or "project"
      stem_clean = _SAFE_ID_RE.sub("_", os.path.splitext(base_fn)[0])[:32]
      stage_dir = (
          rf"C:\sw_pool\gemcad_uploads\{run_id}_{stem_clean}_{int(time.time()) % 10000}"
      )
      if os.path.isdir(lin_resolved):
        for r_dir, d_names, f_names in os.walk(lin_resolved):
          d_names[:] = [
              d for d in d_names if not d.startswith(".") and d != "__pycache__"
          ]
          for fn in sorted(f_names):
            if not fn.startswith("~$") and fn.lower().endswith(cad_exts):
              lp = os.path.join(r_dir, fn)
              rel = os.path.relpath(lp, lin_resolved).replace("/", "\\")
              rp = rf"{stage_dir}\{rel}"
              up_res = self.push_local_file(lp, rp)  # type: ignore[attr-defined]
              if up_res.get("status") != "ok":
                return {
                    "status": "error",
                    "error": f"Failed uploading {lp}: {up_res}",
                }
              uploaded_linux_files.append(rp)
        if not uploaded_linux_files:
          return {
              "status": "error",
              "error": f"No CAD files found in Linux directory: {lin_resolved}",
          }
        win_path = stage_dir
      else:
        parent_dir = os.path.dirname(lin_resolved)
        if lin_resolved.lower().endswith((".sldasm", ".slddrw")):
          for r_dir, d_names, f_names in os.walk(parent_dir):
            d_names[:] = [
                d
                for d in d_names
                if not d.startswith(".") and d != "__pycache__"
            ]
            for fn in sorted(f_names):
              if not fn.startswith("~$") and fn.lower().endswith(cad_exts):
                lp = os.path.join(r_dir, fn)
                rel = os.path.relpath(lp, parent_dir).replace("/", "\\")
                rp = rf"{stage_dir}\{rel}"
                up_res = self.push_local_file(lp, rp)  # type: ignore[attr-defined]
                if up_res.get("status") != "ok":
                  return {
                      "status": "error",
                      "error": f"Failed uploading {lp}: {up_res}",
                  }
                uploaded_linux_files.append(rp)
        else:
          rp = rf"{stage_dir}\{os.path.basename(lin_resolved)}"
          up_res = self.push_local_file(lin_resolved, rp)  # type: ignore[attr-defined]
          if up_res.get("status") != "ok":
            return {
                "status": "error",
                "error": f"Failed uploading {lin_resolved}: {up_res}",
            }
          uploaded_linux_files.append(rp)
        win_path = rf"{stage_dir}\{os.path.basename(lin_resolved)}"
      clean_mode = "working_copy"

    if not win_path:
      return {
          "status": "error",
          "error": (
              "Provide windows_file_path or linux_file_path for "
              f"mode={clean_mode!r}, or use mode='attach_live'."
          ),
      }

    # Resolve multi-file Windows project directory via GetDocumentDependencies2
    # DAG ONLY when opening a directory (skip sibling-directory scan on explicit
    # CAD file paths to avoid multi-minute PDM vault folder crawls).
    discovered_proj_tree = None
    is_explicit_cad_file = (
        win_path.strip().lower().endswith(_EXPLICIT_CAD_FILE_EXTS)
    )
    if not is_explicit_cad_file:
      dir_probe_code = script_loader.render_python_script(
          "sw_preflight_read_only.py",
          config={
              "win_path": win_path,
              "req_title": req_title,
          },
          subdir="remote_scripts",
          anchor_file=__file__,
          pass_globals=True,
      )
      dir_probe_resp = self._http_post_json(
          port,
          "/exec",
          {
              "python_code": dir_probe_code,
              "close_all_before": False,
              "preload_sw_helpers": True,
              "no_kill_on_timeout": True,
          },
          timeout_s=45.0,
      )
      if dir_probe_resp.get("status") == "session_busy":
        busy_probe: dict[str, Any] = {
            "status": "session_busy",
            "mode": clean_mode,
            "project_directory": win_path,
            "error": dir_probe_resp.get("error", ""),
        }
        copy_fn = getattr(self, "_copy_worker_diag_fields", None)
        if callable(copy_fn):
          copy_fn(dir_probe_resp, busy_probe)
        return busy_probe
      dir_probe_info = (
          dir_probe_resp.get("result")
          if isinstance(dir_probe_resp.get("result"), dict)
          else {}
      )
      discovered_proj_tree = dir_probe_info.get("project_assembly_tree")
      if dir_probe_info.get("is_dir"):
        chosen_fp = str(dir_probe_info.get("chosen_file_path") or "").strip()
        if not chosen_fp:
          root_asms = (
              (discovered_proj_tree or {}).get("root_assemblies") or []
              if isinstance(discovered_proj_tree, dict)
              else []
          )
          return {
              "status": "needs_selection",
              "mode": clean_mode,
              "project_directory": win_path,
              "candidate_root_assemblies": root_asms,
              "project_assembly_tree": discovered_proj_tree,
              "error": (
                  f"Project folder {win_path!r} contains {len(root_asms)} root "
                  "assemblies (or multiple standalone parts without a unique "
                  "root assembly). Pass doc_title='<AssemblyName>.SLDASM' or "
                  "point windows_file_path to the specific entry file."
              ),
          }
        win_path = chosen_fp

    if clean_mode == "in_place":
      check_res = self.sw_pdm_and_storage_status(win_path, action="inspect")
      if not check_res.get("exists"):
        return {
            "status": "error",
            "error": f"Windows file does not exist: {win_path}",
        }
      if check_res.get("read_only_checked_in"):
        return {
            "status": "blocked_read_only",
            "mode": "in_place",
            "windows_file_path": win_path,
            "storage_tier": check_res.get("storage_tier", ""),
            "error": (
                f"Refusing to modify {win_path!r} in-place because it is marked"
                " Read-Only (Checked-In to SolidWorks PDM vault or locked)."
                " Either check out the file first in SolidWorks PDM Explorer"
                " (or via sw_pdm_and_storage_status(action='checkout')), OR"
                " call sw_attach_or_open_project(mode='working_copy',"
                " windows_file_path=...) to work safely on an isolated copy."
            ),
            "pdm_status": check_res,
        }
      if check_res.get("has_sw_lock_file"):
        return {
            "status": "blocked_locked",
            "mode": "in_place",
            "windows_file_path": win_path,
            "error": (
                f"SolidWorks lock file (~$) detected alongside {win_path!r}. "
                "If you already have it open on your desktop, use "
                "mode='attach_live' instead; otherwise use mode='working_copy'."
            ),
        }

      self._protect_user_session = False
      self._project_mode = "in_place"
      self._source_project_path = win_path
      self._save_attachment_state()
      open_res = self.sw_new_or_open_document(  # type: ignore[attr-defined]
          file_path=win_path, close_existing=True
      )
      self._protect_user_session = True
      setattr(self, "_last_saved_remote_cad_path", win_path)
      self._save_attachment_state()
      in_place_resp: dict[str, Any] = {
          "status": open_res.get("status", "ok"),
          "mode": "in_place",
          "windows_file_path": win_path,
          "storage_tier": check_res.get("storage_tier", ""),
          "project_assembly_tree": discovered_proj_tree,
          "open_result": open_res.get("result"),
          "error": open_res.get("error", ""),
      }
      if open_res.get("status") == "in_progress":
        for async_key in _SW_IN_PROGRESS_PROPAGATED_KEYS:
          if async_key in open_res:
            in_place_resp[async_key] = open_res[async_key]
      copy_fn = getattr(self, "_copy_worker_diag_fields", None)
      if callable(copy_fn):
        copy_fn(open_res, in_place_resp)
      if check_res.get("storage_tier") == "solidworks_pdm_vault":
        in_place_resp["warning"] = _PDM_VAULT_NEW_FILE_WARNING
      return in_place_resp

    # Mode 3: Safe `working_copy` (clones single part, multi-level .SLDASM via
    # PackAndGo + transitive GetDocumentDependencies2 + sibling project files, or imports .STEP into sandbox!)
    self._protect_user_session = False
    self._project_mode = "working_copy"
    self._source_project_path = win_path
    self._save_attachment_state()
    stem_clean = _SAFE_ID_RE.sub(
        "_", os.path.splitext(os.path.basename(win_path))[0]
    )[:32]
    sandbox_dir = (
        rf"C:\sw_pool\gemcad_sandboxes\{run_id}_{stem_clean}_{int(time.time()) % 10000}"
    )

    clone_code = script_loader.render_python_script(
        "sw_open_working_copy.py",
        config={
            "win_path": win_path,
            "sandbox_dir": sandbox_dir,
        },
        subdir="remote_scripts",
        anchor_file=__file__,
        pass_globals=True,
    )
    wc_payload: dict[str, Any] = {
        "python_code": clone_code,
        "close_all_before": False,
        "preload_sw_helpers": True,
        "capture_viewport_png": True,
        "no_kill_on_timeout": True,
    }
    resolve_sync_fn = getattr(self, "_resolve_sw_sync_wait_s", None)
    if callable(resolve_sync_fn):
      wc_sync_wait = resolve_sync_fn(_SW_WORKING_COPY_TIMEOUT_S - 10.0)
      if wc_sync_wait is not None:
        wc_payload["sync_wait_s"] = wc_sync_wait
        wc_payload["poll_tool"] = "sw_new_or_open_document"
    resp = self._http_post_json(
        port,
        "/exec",
        wc_payload,
        timeout_s=_SW_WORKING_COPY_TIMEOUT_S,
    )
    if resp.get("status") == "session_busy":
      busy_wc: dict[str, Any] = {
          "status": "session_busy",
          "mode": "working_copy",
          "source_path_preserved_untouched": win_path,
          "error": resp.get("error", ""),
      }
      copy_fn = getattr(self, "_copy_worker_diag_fields", None)
      if callable(copy_fn):
        copy_fn(resp, busy_wc)
      return busy_wc
    if resp.get("status") == "in_progress":
      if resp.get("job_id"):
        active_open_jobs = getattr(self, "_active_sw_open_jobs", None)
        if not isinstance(active_open_jobs, dict):
          active_open_jobs = {}
          setattr(self, "_active_sw_open_jobs", active_open_jobs)
        active_open_jobs[str(resp["job_id"])] = {"port": port}
      in_prog_wc: dict[str, Any] = {
          "status": "in_progress",
          "mode": "working_copy",
          "source_path_preserved_untouched": win_path,
          "working_copy_dir": sandbox_dir,
          "error": resp.get("error", ""),
      }
      for async_key in _SW_IN_PROGRESS_PROPAGATED_KEYS:
        if async_key in resp:
          in_prog_wc[async_key] = resp[async_key]
      copy_fn = getattr(self, "_copy_worker_diag_fields", None)
      if callable(copy_fn):
        copy_fn(resp, in_prog_wc)
      return in_prog_wc
    res_dict = (
        resp.get("result") if isinstance(resp.get("result"), dict) else {}
    )
    wc_path = str(res_dict.get("working_copy_path") or "")
    if wc_path:
      self._working_copy_dir = str(res_dict.get("working_copy_dir") or "")
      setattr(self, "_last_saved_remote_cad_path", wc_path)
    self._save_attachment_state()

    local_vp = ""
    if resp.get("viewport_png_b64"):
      try:
        local_vp = os.path.join(
            getattr(self, "local_workspace_dir", ""),
            "renders",
            "working_copy_opened.png",
        )
        with open(local_vp, "wb") as pf:
          pf.write(base64.b64decode(resp["viewport_png_b64"]))
      except OSError:
        local_vp = ""

    wc_out: dict[str, Any] = {
        "status": resp.get("status", "error"),
        "mode": "working_copy",
        "source_path_preserved_untouched": win_path,
        "local_viewport_png": local_vp,
        **res_dict,
        "error": resp.get("error", ""),
    }
    copy_fn = getattr(self, "_copy_worker_diag_fields", None)
    if callable(copy_fn):
      copy_fn(resp, wc_out)
    return wc_out

  def sw_pdm_and_storage_status(
      self,
      windows_path: str = "",
      action: str = "inspect",
  ) -> dict[str, Any]:
    """Inspects local CAD storage tier & PDM Check-Out / lock status.

    Dynamically discovers all local SOLIDWORKS PDM vault roots from Windows
    Registry (`PDMWorks Enterprise\\Databases`, `WOW6432Node\\...\\Databases`,
    `PDMWorks Enterprise\\Vaults`, `Conisio\\Vaults`) and `ConisioLib.EdmVault`
    (`IEdmVault5.GetVaultNameFromPath()`) in addition to `C:\\SWPDM\\<vault>`,
    so custom registered vault mounts are classified accurately.

    Classifies `windows_path` across local and managed CAD storage tiers:
    - `solidworks_pdm_vault` (any registered local PDM vault root such as
      `C:\\SWPDM\\<vault>\\...` or a custom registered vault mount)
    - `google_drive_desktop` (`G:\\Shared drives\\...` / `G:\\My Drive\\...`)
    - `local_windows_folder` (`C:\\Users\\...`, `C:\\sw_pool\\...`)

    Checks the Windows Read-Only attribute (`FILE_ATTRIBUTE_READONLY`, set by
    SolidWorks PDM whenever a vault file is Checked-In / not checked out to
    you), SolidWorks `~$` lock files, vault network reachability, and
    `EdmVault5` COM vault metadata when the SolidWorks PDM client is installed.
    Never auto-checks-in (`UnlockFile`) without explicit human review in PDM
    Explorer.

    Args:
      windows_path: File or folder path on the Windows workstation (optional;
        leave empty to auto-discover registered PDM vaults).
      action: `'inspect'` (default) or `'checkout'` (attempts official PDM
        `LockFile` via `ConisioLib.EdmVault` if logged in; never strips the
        Read-Only bit behind PDM's back).

    Returns:
      Dictionary with `storage_tier`, `pdm_vault_name`, `pdm_vault_root`,
      `discovered_pdm_vaults`, `read_only_checked_in`, `has_sw_lock_file`,
      `pdm_vault_info`, and `recommended_gemcad_mode`.
    """
    raw_windows_path = str(windows_path or "").strip()
    act_clean = str(action or "").strip().lower() or "inspect"
    code = script_loader.render_python_script(
        "sw_pdm_storage_status.py",
        config={
            "raw_windows_path": raw_windows_path,
            "action": act_clean,
            "vpn_client_exe": r"C:\Program Files\VpnClient\vpn_tunnel.exe",
            "vpn_connect_hint": " (after running `vpn_tunnel connect swpdm`)",
        },
        subdir="remote_scripts",
        anchor_file=__file__,
        pass_globals=True,
    )
    resp = self._raw_worker_exec(
        code,
        preload_sw_helpers=False,
        timeout_s=30.0,
        allow_no_sw=True,
        bind_existing_if_open=False,
        no_kill_on_timeout=True,
        bypass_com_queue=True,
    )
    payload = resp.get("result") if isinstance(resp.get("result"), dict) else {}
    out: dict[str, Any] = {
        "status": resp.get("status", "error"),
        **payload,
        "error": resp.get("error", ""),
    }
    copy_fn = getattr(self, "_copy_worker_diag_fields", None)
    if callable(copy_fn):
      copy_fn(resp, out)
    for passthrough_key in (
        "ok",
        "needs_ssh_reconnect",
        "uplink_disconnected",
        "windows_reconnect_command",
        "remediation",
    ):
      if passthrough_key in resp and passthrough_key not in out:
        out[passthrough_key] = resp[passthrough_key]
    if out.get("storage_tier") == "solidworks_pdm_vault":
      out["warning"] = _PDM_VAULT_NEW_FILE_WARNING
    return out

  def sw_new_or_open_document(
      self,
      doc_type: str = "part",
      file_path: str = "",
      close_existing: bool = True,
      activate_doc: str = "",
      timeout_s: float | None = None,
      job_id: str = "",
  ) -> dict[str, Any]:
    """Creates a new MMGS Part/Assembly/Drawing, opens a file or multi-file project directory, or switches active tabs.

    Supports:
    - Non-destructive tab switching (`activate_doc="ArmSubAsm.SLDASM"`):
    switches
      `sw_app.ActiveDoc` via `ISldWorks.ActivateDoc3` without closing sibling
      open project files.
    - Opening a single file or a multi-file project directory (`file_path` on
      Windows OR a local Linux file/folder, automatically staging sibling/nested
      `.SLDPRT` and `.SLDASM` references into `remote_session_dir`). If
      `file_path` is already open in a user-initiated desktop SolidWorks
      session, GemCAD attaches and activates that open tab instead of opening a
      duplicate Read-Only copy. When pointed at a directory, uses
      `ISldWorks.GetDocumentDependencies2` (`sw_inspect_project_assembly_tree`)
      to auto-select the top-level `root_assembly` (or returns
      `status="needs_selection"` with `candidate_root_assemblies` when multiple
      root `.SLDASM`s exist).

    Args:
      doc_type: `"part"` (`.SLDPRT`), `"assembly"` (`.SLDASM`), or `"drawing"`
        (`.SLDDRW`).
      file_path: Optional remote Windows or local Linux file/folder path to
        open. Leave empty (with `activate_doc=""`) to create a new blank
        document.
      close_existing: Whether to close any currently open documents first
        (ignored when `activate_doc` is set or when attached to a user session).
      activate_doc: Optional title, filename, stem, or path of an already-open
        (or sibling project) document to activate via `ActivateDoc3` without
        closing other open tabs.
      timeout_s: Optional explicit timeout in seconds (`None` or `<= 0` uses the
        default worker watchdog).
      job_id: Optional job ID returned by an `in_progress` heavy-open response
        to poll and collect the open result without interrupting it.

    Returns:
      Dictionary with `status`, `doc_type`, `title`, `units`, `world_frame`,
      `open_documents`, and `project_assembly_tree`.
    """
    clean_job_id = str(job_id or "").strip()
    if clean_job_id:
      poll_res = super().sw_new_or_open_document(  # type: ignore[misc]
          doc_type=doc_type,
          file_path=file_path,
          close_existing=close_existing,
          activate_doc=activate_doc,
          timeout_s=timeout_s,
          job_id=clean_job_id,
      )
      if isinstance(poll_res, dict) and poll_res.get("status") == "ok":
        poll_inner = poll_res.get("result")
        if isinstance(poll_inner, dict) and poll_inner.get("working_copy_path"):
          self._working_copy_dir = str(poll_inner.get("working_copy_dir") or "")
          setattr(
              self,
              "_last_saved_remote_cad_path",
              str(poll_inner["working_copy_path"]),
          )
          self._save_attachment_state()
      return poll_res
    self._load_attachment_state()
    doc_type = str(doc_type or "part")
    file_path = str(file_path or "")
    activate_doc = str(activate_doc or "")
    fpath_clean = file_path.strip()
    act_clean = activate_doc.strip()
    if (
        fpath_clean
        and not act_clean
        and not bool(getattr(self, "_explicitly_detached", False))
    ):
      matched_sess, matched_title, matched_doc = (
          self._find_open_user_doc_for_path(fpath_clean)
      )
      doc_is_ro = bool(
          (matched_doc or {}).get("file_read_only_on_disk", False)
          or (matched_doc or {}).get("is_opened_read_only", False)
      )
      if (
          matched_sess is not None
          and matched_title
          and (
              not doc_is_ro
              or int(getattr(self, "_attached_sw_pid", 0) or 0) > 0
              or bool(getattr(self, "_auto_attach_user_session", False))
          )
      ):
        target_pid = int(matched_sess["sw_pid"])
        if int(getattr(self, "_attached_sw_pid", 0) or 0) != target_pid:
          att_res = self.sw_attach_or_open_project(
              mode="attach_live",
              target_sw_pid=target_pid,
              doc_title=matched_title,
          )
          if att_res.get("status") != "ok":
            return att_res
        res_open = super().sw_new_or_open_document(  # type: ignore[misc]
            doc_type=doc_type,
            file_path="",
            close_existing=False,
            activate_doc=matched_title,
            timeout_s=timeout_s,
        )
        if isinstance(res_open, dict):
          res_open["reused_open_user_tab"] = True
          res_open["attached_user_sw_pid"] = int(
              getattr(self, "_attached_sw_pid", 0) or target_pid
          )
        return res_open

    eff_close = bool(close_existing)
    if (
        bool(getattr(self, "_protect_user_session", False))
        or int(getattr(self, "_attached_sw_pid", 0) or 0) > 0
    ):
      eff_close = False

    return super().sw_new_or_open_document(  # type: ignore[misc]
        doc_type=doc_type,
        file_path=file_path,
        close_existing=eff_close,
        activate_doc=activate_doc,
        timeout_s=timeout_s,
        job_id=clean_job_id,
    )

  def sw_export_release_package(
      self,
      output_stem: str = "",
      windows_export_dir: str = "",
      include_step: bool = True,
      include_stl: bool = True,
      target_doc: str = "",
      expected_parts: list[str] | None = None,
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Exports native SolidWorks (+ child assembly parts) + PLM `.STEP` (`AP214`) + `.STL` bundle.

    Packages the active Part or Assembly without disturbing open user tabs:
    - Verified native `.SLDPRT` or `.SLDASM` copy (`swSaveAsOptions_Copy`), plus
      all transitive referenced child `.SLDPRT` / sub-`.SLDASM` files when
      exporting an assembly
    - ISO-10303-214 `.STEP` (`AP214`) neutral B-Rep ready to attach to a
      Part Number / ECO in Agile PLM, Teamcenter, Windchill, or ECAD-MCAD
      exchange
    - Optional combined single-file binary `.STL` mesh
    (`swSTLComponentsIntoOneFile`)
      for 3D printing / prototyping
    - `release_manifest.json` with mass (`g`), bounding box (`mm`), and
      SolidWorks revision metadata, downloaded into
      `local_workspace_dir/releases/`.

    Args:
      output_stem: Filename stem (defaults to the active document's title).
      windows_export_dir: Optional destination directory on Windows (e.g.
        `G:\\Shared drives\\Team\\Releases` or `C:\\Users\\...\\Desktop`).
      include_step: Whether to export ISO 10303 `.STEP` (`AP214`).
      include_stl: Whether to export `.STL`.
      target_doc: Optional open/sibling document title or filename to activate
        first via `ActivateDoc3` without closing other open tabs.
      timeout_s: Optional explicit timeout in seconds (`None` or `<= 0` uses the
        default worker watchdog).

    Returns:
      Dictionary of local and remote file paths, `local_referenced_cad_paths`,
      binary verification status, and PLM / PDM handoff instructions.
    """
    port = self.ensure_leased()  # type: ignore[attr-defined]
    output_stem = str(output_stem or "")
    windows_export_dir = str(windows_export_dir or "")
    rem_base = getattr(self, "_remote_session_dir", "")
    local_ws = getattr(self, "local_workspace_dir", "")
    td_clean = str(target_doc or "").strip()

    code = script_loader.render_python_script(
        "sw_export_release.py",
        config={
            "target_doc": td_clean,
            "output_stem": output_stem,
            "windows_export_dir": windows_export_dir,
            "rem_base": rem_base,
            "include_step": bool(include_step),
            "include_stl": bool(include_stl),
        },
        subdir="remote_scripts",
        anchor_file=__file__,
        pass_globals=True,
    )
    _eff_exp_t = _opt_float(timeout_s, None)
    eff_timeout_s = (
        min(3600.0, max(30.0, _eff_exp_t))
        if (_eff_exp_t is not None and _eff_exp_t > 0.0)
        else 180.0
    )
    resp = self._http_post_json(
        port,
        "/exec",
        {
            "python_code": code,
            "close_all_before": False,
            "preload_sw_helpers": True,
            "timeout_s": eff_timeout_s,
        },
        timeout_s=eff_timeout_s + 20.0,
    )
    if resp.get("status") == "session_busy":
      busy_rel: dict[str, Any] = {
          "status": "session_busy",
          "error": resp.get("error", ""),
      }
      copy_fn = getattr(self, "_copy_worker_diag_fields", None)
      if callable(copy_fn):
        copy_fn(resp, busy_rel)
      return busy_rel
    info = resp.get("result") if isinstance(resp.get("result"), dict) else {}
    stem = str(info.get("stem") or "gemcad_release")
    local_rel_dir = os.path.join(local_ws, "releases", stem)
    os.makedirs(local_rel_dir, exist_ok=True)

    local_native = ""
    native_valid = False
    native_detail = ""
    rem_nat = str(info.get("remote_native_path") or "")
    if rem_nat:
      dst_nat = os.path.join(local_rel_dir, ntpath.basename(rem_nat))
      pull_nat = self.pull_remote_file(rem_nat, dst_nat)  # type: ignore[attr-defined]
      if pull_nat.get("status") == "ok" and os.path.isfile(dst_nat):
        local_native = dst_nat
        with open(dst_nat, "rb") as nf:
          native_valid, native_detail = verify_sw_2024_or_2025_bytes(nf.read())

    local_referenced_cads: list[str] = []
    for rem_ref in info.get("remote_referenced_paths") or []:
      rem_ref_s = str(rem_ref or "").strip()
      if rem_ref_s:
        dst_ref = os.path.join(local_rel_dir, ntpath.basename(rem_ref_s))
        pull_ref = self.pull_remote_file(rem_ref_s, dst_ref)  # type: ignore[attr-defined]
        if pull_ref.get("status") == "ok" and os.path.isfile(dst_ref):
          local_referenced_cads.append(dst_ref)

    local_step = ""
    rem_step = str(info.get("remote_step_path") or "")
    if rem_step:
      dst_step = os.path.join(local_rel_dir, ntpath.basename(rem_step))
      pull_step = self.pull_remote_file(rem_step, dst_step)  # type: ignore[attr-defined]
      if pull_step.get("status") == "ok" and os.path.isfile(dst_step):
        local_step = dst_step

    local_stl = ""
    rem_stl = str(info.get("remote_stl_path") or "")
    if rem_stl:
      dst_stl = os.path.join(local_rel_dir, ntpath.basename(rem_stl))
      pull_stl = self.pull_remote_file(rem_stl, dst_stl)  # type: ignore[attr-defined]
      if pull_stl.get("status") == "ok" and os.path.isfile(dst_stl):
        local_stl = dst_stl

    built_refs: list[str] = []
    for cand in (
        [local_native, rem_nat, stem]
        + list(local_referenced_cads)
        + [str(r) for r in (info.get("remote_referenced_paths") or [])]
    ):
      c_s = str(cand or "").strip()
      if c_s:
        built_refs.append(c_s)
    built_leaves: set[str] = set()
    built_stems: set[str] = set()
    for ref in built_refs:
      leaf_low = ntpath.basename(ref.replace("/", "\\")).strip().lower()
      if leaf_low:
        built_leaves.add(leaf_low)
        stem_low = os.path.splitext(leaf_low)[0]
        if stem_low:
          built_stems.add(stem_low)
    cleaned_expected = [
        str(p).strip() for p in (expected_parts or []) if str(p or "").strip()
    ]
    missing_parts: list[str] = []
    if cleaned_expected:
      for ep in cleaned_expected:
        ep_leaf = ntpath.basename(ep.replace("/", "\\")).strip().lower()
        ep_stem = os.path.splitext(ep_leaf)[0]
        if ep_leaf not in built_leaves and ep_stem not in built_stems:
          missing_parts.append(ep)
      expected_part_count = len(cleaned_expected)
      built_part_count = expected_part_count - len(missing_parts)
      completion_status = "partial" if missing_parts else "complete"
    else:
      expected_part_count = 0
      built_part_count = len(built_stems)
      completion_status = "complete" if built_part_count > 0 else "empty"

    manifest = {
        "exported_at_utc": (
            datetime.datetime.now(tz=datetime.timezone.utc).isoformat()
        ),
        "stem": stem,
        "doc_type": info.get("doc_type", "part"),
        "project_mode": self._project_mode,
        "source_project_path": self._source_project_path,
        "windows_release_dir": info.get("windows_release_dir", ""),
        "local_release_dir": local_rel_dir,
        "local_native_cad_path": local_native,
        "local_referenced_cad_paths": local_referenced_cads,
        "local_step_ap214_path": local_step,
        "local_stl_path": local_stl,
        "native_binary_verified": native_valid,
        "native_binary_detail": native_detail,
        "expected_part_count": expected_part_count,
        "built_part_count": built_part_count,
        "missing_parts": missing_parts,
        "completion_status": completion_status,
        "mass_and_inertia": info.get("mass_and_inertia", {}),
        "bounding_box": info.get("bounding_box", {}),
        "feature_tree_audit": info.get("feature_tree_audit", {}),
        "plm_and_pdm_handoff_guide": {
            "solidworks_pdm_vault": (
                "Review geometry in SolidWorks, copy/save over your Checked-Out"
                " file in C:\\SWPDM\\<vault>\\..., then right-click ->"
                " SOLIDWORKS PDM -> Check In with a revision comment"
                " (docs.local)."
            ),
            "agile_plm_release": (
                "Attach the exported .STEP (AP214) file + 2D PDF drawing to "
                "your Google Part Number (GPN) under an ECO/MCO in Agile PLM "
                "(docs.local)."
            ),
        },
    }
    if info.get("native_save_warning"):
      manifest["native_save_warning"] = str(info["native_save_warning"])
    manifest_path = os.path.join(local_rel_dir, "release_manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as mf:
      json.dump(manifest, mf, indent=2)

    out_rel: dict[str, Any] = {
        "status": resp.get("status", "ok"),
        "manifest_path": manifest_path,
        **manifest,
        "error": resp.get("error", ""),
    }
    if resp.get("error_remediation"):
      out_rel["error_remediation"] = resp["error_remediation"]
    elif out_rel["status"] not in ("ok", "session_busy") and out_rel["error"]:
      _sw_m_rel = sys.modules.get(type(self).__bases__[-1].__module__)
      _cls_rel = getattr(_sw_m_rel, "classify_sw_com_error_remediation", None)
      if callable(_cls_rel):
        _rem_rel = _cls_rel(
            str(out_rel["error"]),
            str(resp.get("traceback") or ""),
            resp.get("native_com_error")
            if isinstance(resp.get("native_com_error"), dict)
            else None,
        )
        if _rem_rel is not None:
          out_rel["error_remediation"] = _rem_rel
    copy_fn = getattr(self, "_copy_worker_diag_fields", None)
    if callable(copy_fn):
      copy_fn(resp, out_rel)
    return out_rel

  # Keep __doc__ unset so inspect.getdoc() inherits base schema descriptions.
  def sw_save_and_extract_dossier(  # pylint: disable=missing-function-docstring
      self,
      filename: str = "submission.SLDPRT",
      claimed_metrics_json: str = "{}",
      target_doc: str = "",
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    sw_mod = self._sw_mod
    if sw_mod is None:
      return super().sw_save_and_extract_dossier(  # type: ignore[misc]
          filename=filename,
          claimed_metrics_json=claimed_metrics_json,
          target_doc=target_doc,
          timeout_s=timeout_s,
      )
    orig_verify = sw_mod.verify_native_solidworks_bytes
    sw_mod.verify_native_solidworks_bytes = verify_sw_2024_or_2025_bytes
    try:
      return super().sw_save_and_extract_dossier(  # type: ignore[misc]
          filename=filename,
          claimed_metrics_json=claimed_metrics_json,
          target_doc=target_doc,
          timeout_s=timeout_s,
      )
    finally:
      sw_mod.verify_native_solidworks_bytes = orig_verify

  def as_gemcad_tool_list(self) -> list[Callable[..., Any]]:
    """Returns the 13 shared harness tools + 4 project/session/PDM/PLM tools."""
    base_tools = list(self.as_tool_list())  # type: ignore[attr-defined]
    return base_tools + [
        self.sw_list_windows_sessions_and_projects,
        self.sw_attach_or_open_project,
        self.sw_pdm_and_storage_status,
        self.sw_export_release_package,
    ]


class SolidWorksAdapter(adapter_transport.WindowsPoolAdapterBase):
  """GemCAD adapter driving SolidWorks on any Windows Cloudtop or XBox."""

  _SUITE_NAME = "solidworks"
  _DISPLAY_NAME = "SolidWorks 2024/2025 + COSMOSWorks"
  _BACKEND_ENV_VAR = "GEMCAD_SW_BACKEND"
  _CLOUDTOP_PORTS = CLOUDTOP_PORTS
  _XBOX_PORTS = XBOX_PORTS
  _FILL_NONE_DEFAULTS = True

  def __init__(
      self,
      *,
      sw_tools_path: str = "",
      config_path: str = "",
      default_backend: str = "",
      cloudtop_ports: Sequence[int] | None = None,
      xbox_ports: Sequence[int] = XBOX_PORTS,
      idle_release_s: float = DEFAULT_IDLE_RELEASE_S,
      scratch_root_override: str = "",
      auto_attach_user_session: bool | None = None,
      auto_recover_rot: bool | None = None,
  ) -> None:
    """Initializes the SolidWorks adapter."""
    self._explicit_sw_tools_path = sw_tools_path
    if auto_attach_user_session is None:
      self._auto_attach_user_session = bool(
          not config_path
          and cloudtop_ports is None
          and os.environ.get("GEMCAD_AUTO_ATTACH_USER_SESSION", "1").strip()
          != "0"
      )
    else:
      self._auto_attach_user_session = bool(auto_attach_user_session)
    if auto_recover_rot is None:
      self._auto_recover_rot = (
          os.environ.get("GEMCAD_SW_AUTO_RECOVER_ROT", "1").strip() != "0"
      )
    else:
      self._auto_recover_rot = bool(auto_recover_rot)
    self._local_com_lock = threading.Lock()
    self._local_com_server: _LocalWindowsComServer | None = None
    self._local_com_init_error = ""
    super().__init__(
        tools_path=sw_tools_path,
        config_path=config_path,
        cloudtop_ports=cloudtop_ports,
        xbox_ports=xbox_ports,
        default_backend=default_backend,
        idle_release_s=idle_release_s,
        scratch_root_override=scratch_root_override,
    )

  @property
  def _sw_mod(self) -> Any:
    return self._mod

  @_sw_mod.setter
  def _sw_mod(self, value: Any) -> None:
    self._mod = value

  def _load_initial_config(
      self, config_path: str
  ) -> windows_bootstrap.GemCadConfig:
    del config_path
    return self._load_config_nonblocking()

  def _load_tools_module(
      self, explicit_path: str = "", force_reload: bool = False
  ) -> tuple[Any, str]:
    return load_sw_stateful_tools_module(
        explicit_path, force_reload=force_reload
    )

  def _lock_dir_for_backend(self, backend: str) -> str:
    return XBOX_LOCK_DIR if backend == "xbox" else CLOUDTOP_LOCK_DIR

  def _default_suite_scratch_dir(
      self, conversation_id: str, backend: str
  ) -> str:
    return _default_scratch_dir(conversation_id, backend)

  def _rebind_session_class(self, managed: Any) -> None:
    base_cls = self._sw_mod.SolidWorksStatefulSession
    managed.session.__class__ = (
        self._make_xbox_session_subclass(base_cls)
        if managed.backend == "xbox"
        else self._make_cloudtop_session_subclass(base_cls)
    )

  def _ensure_local_com_server(self) -> int:
    """Starts the in-process STA COM bridge on Windows without spawning SW.

    Returns:
      The bridge's ephemeral loopback port.

    Raises:
      LocalComBridgeUnavailableError: If COM STA initialization failed, in
        which case no bridge listener is started.
    """
    with self._local_com_lock:
      if self._local_com_server is None:
        try:
          self._local_com_server = _LocalWindowsComServer()
        except LocalComBridgeUnavailableError as exc:
          self._local_com_init_error = str(exc)
          raise
        self._local_com_init_error = ""
      return self._local_com_server.port

  def _local_com_unavailable_response(self) -> dict[str, Any] | None:
    """Returns an error dict when local COM startup fails, else None."""
    try:
      self._ensure_local_com_server()
    except LocalComBridgeUnavailableError as exc:
      err_text = str(exc)
      resp: dict[str, Any] = {
          "status": "error",
          "error_code": "sw_local_com_unavailable",
          "gemcad_adapter": self.name,
          "error": f"SolidWorks local COM bridge is unavailable: {err_text}",
      }
      low_err = err_text.lower()
      is_policy_or_dll_block = any(
          tok in low_err
          for tok in (
              "application control policy",
              "blocked this file",
              "0x800711c7",
              "dll load failed",
          )
      )
      if not is_policy_or_dll_block and any(
          tok in low_err
          for tok in (
              "pythoncom",
              "pywin32",
              "pywintypes",
              "win32com",
              "win32gui",
              "win32process",
              "win32ui",
          )
      ):
        resp["status"] = "needs_setup"
        resp["needs_setup"] = True
        resp["error_code"] = "needs_pywin32"
        resp["next_action"] = (
            'gemcad_setup(adapter="solidworks", auto_install_py_deps=True)'
        )
        py_cmd = sys.executable or "python"
        hint_fn = getattr(
            windows_bootstrap, "build_pywin32_install_command_hint", None
        )
        if callable(hint_fn):
          install_cmd = str(hint_fn(py_cmd))
        else:
          in_venv = sys.prefix != getattr(sys, "base_prefix", sys.prefix)
          user_flag = "" if in_venv else "--user "
          install_cmd = f'"{py_cmd}" -m pip install {user_flag}pywin32 Pillow'
        resp["remediation"] = (
            "Install `pywin32` and `Pillow` into the active 64-bit Windows"
            f" Python interpreter (`{install_cmd}`), or run"
            ' `gemcad_setup(adapter="solidworks", auto_install_py_deps=True)`.'
        )
      return resp
    return None

  @property
  def description(self) -> str:
    if adapter_transport._is_external_mode():  # pylint: disable=protected-access
      host_label = (
          self._config.windows_host or "your remote Windows workstation"
      )
      return (
          "Stateful SolidWorks 2024/2025 CAD, live desktop session attach, PDM "
          "working-copy sandboxes, B-Rep metrology, and Simulation FEA "
          f"on {host_label}."
      )
    host_label = self._config.windows_host or "your Windows Cloudtop"
    return (
        "Stateful SolidWorks 2024/2025 CAD, live desktop session attach, PDM "
        "working-copy sandboxes, B-Rep metrology, COSMOSWorks FEA, and Agile "
        f"PLM STEP export on {host_label} or XBox."
    )

  @property
  def active_cloudtop_ports(self) -> tuple[int, ...]:
    """Returns explicit test ports, local Windows COM ports, or dynamic uplink/worker ports."""
    if self._explicit_cloudtop_ports is not None:
      return self._explicit_cloudtop_ports
    if os.name == "nt" and self._config.is_local_windows:
      try:
        local_p = self._ensure_local_com_server()
      except LocalComBridgeUnavailableError:
        return ()
      return (local_p,)
    return gemcad_uplink.resolve_linux_service_ports(
        "solidworks", self._config.cloudtop_ports
    )

  def setup(
      self,
      conversation_id: str,
      params: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Runs guided non-SWE onboarding, saves config, and updates session."""
    if (
        ext_err := registry.validate_external_backend(
            params.get("default_backend"),
            arg_name="default_backend",
            adapter=self.name,
        )
    ) is not None:
      return ext_err
    prev_host = self._config.windows_host
    updated_cfg, report = windows_bootstrap.run_guided_setup(
        params,
        explicit_config_path=self._explicit_config_path,
    )
    if (
        isinstance(report, Mapping)
        and str(report.get("status") or "").strip().lower() == "error"
    ):
      return dict(report)
    self._config = updated_cfg
    if _is_external_mode():
      self._default_backend = "cloudtop"
    else:
      self._default_backend = (
          updated_cfg.default_backend
          if updated_cfg.default_backend in ("cloudtop", "xbox")
          else "cloudtop"
      )
    if (
        updated_cfg.windows_host != prev_host
        and conversation_id in self._sessions
    ):
      self._release_conversation(conversation_id, save_before_release=False)
      self._sessions.pop(conversation_id, None)
    return report

  def _format_worker_lease_error(
      self,
      exc: RuntimeError,
      *,
      tool_name: str | None = None,
  ) -> dict[str, Any] | None:
    """Formats `SwWorkersRespawningError`/`SwWorkerInitError` as structured JSON."""
    respawning_exc_cls = getattr(self._sw_mod, "SwWorkersRespawningError", None)
    init_exc_cls = getattr(self._sw_mod, "SwWorkerInitError", None)
    copy_diag_fn = getattr(self._sw_mod, "copy_worker_diag_fields", None)
    if respawning_exc_cls is not None and isinstance(exc, respawning_exc_cls):
      out: dict[str, Any] = {
          "status": "session_busy",
          "ok": True,
          "busy": True,
          "busy_reason": "sw_worker_respawning",
          "wait_for_user": False,
          "recommended_poll_after_s": 5,
          "error_code": "sw_worker_respawning",
          "worker_ports": list(getattr(exc, "ports", ())),
          "worker_states": dict(getattr(exc, "states", {})),
          "remediation": "Wait ~5-10s for SolidWorks worker warm-up and retry.",
          "error": str(exc),
      }
      if tool_name:
        out["tool"] = tool_name
      return out
    if init_exc_cls is not None and isinstance(exc, init_exc_cls):
      init_resp = dict(getattr(exc, "response", {}) or {})
      base_init: dict[str, Any] = {
          "status": str(init_resp.get("status") or "error"),
          "worker_port": int(getattr(exc, "port", 0) or 0),
          "error": str(init_resp.get("error") or exc),
      }
      if isinstance(init_resp.get("ok"), bool) and not init_resp.get("ok"):
        base_init["ok"] = False
      if init_resp.get("missing_dependency"):
        base_init["missing_dependency"] = str(init_resp["missing_dependency"])
      if tool_name:
        base_init["tool"] = tool_name
      return (
          copy_diag_fn(init_resp, base_init)
          if callable(copy_diag_fn)
          else {**init_resp, **base_init}
      )
    return None

  def call_tool(
      self,
      conversation_id: str,
      tool_name: str,
      arguments: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Invokes one of the bound SolidWorks CAD / project / FEA tool methods."""
    if ownership_err := self._check_tool_ownership(tool_name):
      return ownership_err

    eff_backend = self._effective_backend(conversation_id)
    is_sw_exec_poll = tool_name == "sw_execute_cad_python" and bool(
        str(arguments.get("job_id") or "").strip()
    )
    is_sw_job_poll = is_sw_exec_poll or (
        tool_name == "sw_new_or_open_document"
        and bool(str(arguments.get("job_id") or "").strip())
    )
    if is_sw_exec_poll and "python_code" not in arguments:
      arguments = dict(arguments)
      arguments["python_code"] = ""
    if tool_name == "sw_execute_cad_python" and not is_sw_exec_poll:
      code_src = registry.extract_code_argument(arguments)
      shared_issues: Sequence[Mapping[str, Any]] = ()
      if not bool(arguments.get("skip_preflight_lint", False)):
        preflight_fn = getattr(self._sw_mod, "preflight_sw_python", None)
        if callable(preflight_fn):
          pre_err = preflight_fn(code_src)
          if pre_err is not None:
            return self._tag_result_metadata(pre_err, eff_backend)
        shared_issues = script_preflight.check_python_script_preflight(
            code_src,
            filename="<sw_exec>",
            check_unimported_stdlib=False,
            check_unbound_local=True,
            check_py311_fstring_backslash=True,
        )
      if pre_res := self._finish_script_preflight(
          conversation_id=conversation_id,
          tool_name=tool_name,
          target_label="SOLIDWORKS",
          arguments=arguments,
          issues=shared_issues,
      ):
        return pre_res
    if (
        eff_backend == "cloudtop"
        and self._explicit_cloudtop_ports is None
    ):
      self._refresh_windows_host_from_uplink_or_config()

    if (
        eff_backend == "cloudtop"
        and not self._config.windows_host
        and not self._config.is_local_windows
        and self._explicit_cloudtop_ports is None
    ):
      if adapter_transport._is_external_mode():  # pylint: disable=protected-access
        needs_setup_error = (
            "GemCAD is not connected to a remote Windows workstation yet. Ask "
            "the user for their Windows host name or IP address and call "
            "gemcad_setup(windows_host=...)."
        )
      else:
        needs_setup_error = (
            "GemCAD is not connected to a Windows Cloudtop yet. Ask the user "
            "for their Windows Cloudtop name (e.g. 'alex-w', visible at "
            "docs.local) and call gemcad_setup(windows_host=...)."
        )
      return {
          "status": "error",
          "needs_setup": True,
          "error_code": "needs_setup",
          "error": needs_setup_error,
      }

    if (
        eff_backend == "cloudtop"
        and self._explicit_cloudtop_ports is None
        and os.name == "nt"
        and self._config.is_local_windows
    ):
      com_unavailable = self._local_com_unavailable_response()
      if com_unavailable is not None:
        return com_unavailable

    managed = self._get_or_create_session(conversation_id)
    with adapter_transport.session_in_flight(managed):
      return self._call_tool_with_managed_session(
          managed=managed,
          conversation_id=conversation_id,
          tool_name=tool_name,
          arguments=arguments,
          is_sw_job_poll=is_sw_job_poll,
      )

  def _call_tool_with_managed_session(
      self,
      *,
      managed: adapter_transport.ManagedPoolSession,
      conversation_id: str,
      tool_name: str,
      arguments: Mapping[str, Any],
      is_sw_job_poll: bool,
  ) -> dict[str, Any]:
    """Executes a SolidWorks tool invocation with `managed` marked in-flight."""
    if managed.backend == "cloudtop" and self._explicit_cloudtop_ports is None:
      managed.session.worker_ports = self.active_cloudtop_ports
    try:
      managed.session._load_attachment_state()  # pylint: disable=protected-access
    except Exception:  # pylint: disable=broad-exception-caught
      pass

    # Fast <1.5s SSH tunnel & active-desktop-session preflight so disconnected
    # tunnels NEVER enter the 97s ensure_leased() retry loop!
    is_non_com_probe = _is_non_com_sw_status_probe(tool_name, arguments)
    if (
        managed.backend == "cloudtop"
        and not self._config.is_local_windows
        and self._explicit_cloudtop_ports is None
        and self._config.windows_host
    ):
      cand_ports = tuple(
          getattr(managed.session, "worker_ports", ())
          or self._config.cloudtop_ports
      )
      reachable_healths: list[dict[str, Any]] = []
      bypass_warming_ports: list[int] = []
      for p in cand_ports:
        h = _http_get_health(int(p), timeout_s=0.6)
        if h.get("status") == "ok":
          reachable_healths.append(h)
        elif is_non_com_probe and _is_daemon_http_reachable_for_bypass(h):
          bypass_warming_ports.append(int(p))
      if not reachable_healths and not bypass_warming_ports:
        tun = windows_bootstrap.ensure_ssh_tunnel(
            self._config, try_open_master=True, adapter=self.name
        )
        if tun.get("ssh_ready"):
          for p in cand_ports:
            h = _http_get_health(int(p), timeout_s=0.8)
            if h.get("status") == "ok":
              reachable_healths.append(h)
            elif is_non_com_probe and _is_daemon_http_reachable_for_bypass(h):
              bypass_warming_ports.append(int(p))
        if (
            not reachable_healths
            and not bypass_warming_ports
            and not tun.get("ssh_ready")
        ):
          if adapter_transport._is_external_mode():  # pylint: disable=protected-access
            ext_host_label = (
                self._config.windows_host or "your remote Windows workstation"
            )
            ext_err = transport_backends.StandardSshTransport().build_unreachable_remediation(
                adapter_name=self.name,
                host=self._config.windows_host,
            )
            reconnect_out = {
                "status": "needs_ssh_reconnect",
                "needs_ssh_reconnect": True,
                "gemcad_adapter": self.name,
                "gemcad_backend": (
                    "local"
                    if managed.backend == "cloudtop"
                    else managed.backend
                ),
                "windows_host": self._config.windows_host,
                "error": ext_err,
                "agent_guidance": (
                    "Ask the user to verify OpenSSH connectivity to their"
                    " remote Windows workstation and ensure the SolidWorks"
                    " worker daemon is running."
                ),
            }
            return adapter_transport.apply_linux_cert_remediation(
                reconnect_out,
                tun,
                host_label=ext_host_label,
                adapter_name=self.name,
            )
          gwin_cmd = windows_bootstrap.build_gwindows_powershell_one_liner(
              self._config
          )
          laptop_cmd = windows_bootstrap.build_laptop_ssh_one_liner(
              self._config
          )
          local_cmd = windows_bootstrap.build_ssh_tunnel_one_liner(self._config)
          reconnect_out = {
              "status": "needs_ssh_reconnect",
              "needs_ssh_reconnect": True,
              "uplink_disconnected": True,
              "gemcad_adapter": self.name,
              "gemcad_backend": managed.backend,
              "windows_host": self._config.windows_host,
              "windows_reconnect_command": "gemcad-connect",
              "windows_first_time_powershell_command": gwin_cmd,
              "linux_or_mac_terminal_command": laptop_cmd,
              "local_cloudtop_command": local_cmd,
              "error": (
                  "The SSH tunnel to your Windows Cloudtop "
                  f"({self._config.windows_host}) is currently disconnected. "
                  "On your Windows machine, open PowerShell or Command Prompt "
                  "and run `gemcad-connect` (and tap your Security Key if it "
                  "blinks), then retry."
              ),
              "agent_guidance": (
                  "Ask the user to run `gemcad-connect` in PowerShell or "
                  "Command Prompt on their Windows machine (or paste "
                  "`windows_first_time_powershell_command` if `gemcad-connect` "
                  "was not yet installed on Windows). NEVER tell a Windows "
                  "PowerShell user to run `~/.local/bin/gemcad-connect` (that "
                  "is a Linux path), and NEVER switch to the headless `xbox` "
                  "backend when the user is asking about a file open on their "
                  "Windows screen."
              ),
          }
          return adapter_transport.apply_linux_cert_remediation(
              reconnect_out,
              tun,
              host_label=self._config.windows_host or "your Windows Cloudtop",
              adapter_name=self.name,
          )
        if (
            not reachable_healths
            and not bypass_warming_ports
            and tun.get("ssh_ready")
        ):
          windows_bootstrap.rehome_bridge_worker_to_active_session(self._config)
      elif not reachable_healths:
        # Non-COM probe with at least one daemon responding HTTP 503
        # (warming_up/respawning): proceed directly to bypass_com_queue.
        pass
      elif all(
          h.get("in_active_desktop_session") is False
          and int(h.get("sw_pid", 0)) <= 0
          for h in reachable_healths
      ):
        windows_bootstrap.rehome_bridge_worker_to_active_session(self._config)
      else:
        if (
            not is_non_com_probe
            and not is_sw_job_poll
            and not bool(arguments.get("wait_if_busy", False))
            and all(
                bool(h.get("busy", False)) or bool(h.get("warming_up", False))
                for h in reachable_healths
            )
        ):
          all_warming = all(
              bool(h.get("warming_up", False)) for h in reachable_healths
          )
          busy_ports = [
              int(h.get("port") or 0)
              for h in reachable_healths
              if int(h.get("port") or 0) > 0
          ]
          return {
              "status": "session_busy",
              "ok": True,
              "busy": True,
              "busy_reason": (
                  "sw_worker_warming_up" if all_warming else "sw_worker_busy"
              ),
              "wait_for_user": False,
              "recommended_poll_after_s": 5 if all_warming else 8,
              "tool": tool_name,
              "gemcad_adapter": self.name,
              "gemcad_backend": self._public_backend_label(managed.backend),
              "windows_host": self._config.windows_host,
              "busy_worker_ports": busy_ports,
              "message": (
                  "All reachable SolidWorks worker(s) on"
                  f" {self._config.windows_host or 'Windows'} are currently"
                  + (
                      " warming up."
                      if all_warming
                      else " busy executing another CAD operation."
                  )
                  + " Retry in a few seconds (or pass `wait_if_busy=True` to"
                  " wait, or call `sw_list_windows_sessions_and_projects` for a"
                  " non-COM session snapshot)."
              ),
          }
        exp_sw_ver = windows_bootstrap.expected_sw_daemon_version()
        last_up_ts = getattr(self, "_last_sw_daemon_upgrade_ts", None)
        if (
            exp_sw_ver
            and any(
                bool(h.get("daemon_version"))
                and h.get("daemon_version") != exp_sw_ver
                for h in reachable_healths
            )
            and all(
                not bool(h.get("busy", False))
                and not bool(h.get("hosting_user_doc", False))
                for h in reachable_healths
            )
            and (
                last_up_ts is None
                or (time.monotonic() - float(last_up_ts)) >= 300.0
            )
        ):
          self._last_sw_daemon_upgrade_ts = time.monotonic()
          windows_bootstrap.deploy_remote_workers(
              self._config,
              bridge_only=all(
                  bool(h.get("bridge_only", False)) for h in reachable_healths
              ),
              warmup_deadline_s=20.0,
          )

    prior_att_pid = int(getattr(managed.session, "_attached_sw_pid", 0) or 0)
    if (
        prior_att_pid > 0
        and os.name == "nt"
        and self._config.is_local_windows
        and not _is_local_win_pid_alive(prior_att_pid)
    ):
      managed.session._attached_sw_pid = 0  # pylint: disable=protected-access
      managed.session._attached_doc_title = ""  # pylint: disable=protected-access
      managed.session._protect_user_session = False  # pylint: disable=protected-access
      managed.session._protected_user_doc_titles = ()  # pylint: disable=protected-access
      managed.session._project_mode = "isolated_worker"  # pylint: disable=protected-access
      try:
        managed.session._save_attachment_state()  # pylint: disable=protected-access
      except Exception:  # pylint: disable=broad-exception-caught
        pass

    # Auto-attach to an unambiguous user-initiated SolidWorks session so GemCAD
    # never spawns duplicate SLDWORKS.exe copies or opens Read-Only duplicates.
    if (
        self._auto_attach_user_session
        and managed.backend == "cloudtop"
        and int(getattr(managed.session, "_attached_sw_pid", 0) or 0) == 0
        and getattr(managed.session, "_project_mode", "isolated_worker")
        == "isolated_worker"
        and not bool(getattr(managed.session, "_explicitly_detached", False))
        and not is_non_com_probe
        and not is_sw_job_poll
        and tool_name != "sw_attach_or_open_project"
    ):
      probe = managed.session.sw_list_windows_sessions_and_projects()
      user_sessions = [
          s
          for s in probe.get("user_interactive_sessions") or []
          if str(s.get("window_title") or "").strip().lower() != "splash"
      ]
      non_empty_user_sessions = [
          s for s in user_sessions if int(s.get("open_doc_count") or 0) > 0
      ]
      eff_single = (
          user_sessions[0]
          if len(user_sessions) == 1
          else (
              non_empty_user_sessions[0]
              if len(non_empty_user_sessions) == 1
              else None
          )
      )
      if eff_single is not None:
        cand_pid = int(eff_single.get("sw_pid") or 0)
        if cand_pid > 0:
          try:
            att_res = managed.session.sw_attach_or_open_project(
                mode="attach_live",
                target_sw_pid=cand_pid,
            )
          except RuntimeError as exc:
            lease_err = self._format_worker_lease_error(
                exc, tool_name=tool_name
            )
            if lease_err is not None:
              return self._tag_result_metadata(
                  lease_err, managed.backend, include_windows_host=True
              )
            raise
          if att_res.get("status") != "ok":
            return self._tag_result_metadata(
                att_res, managed.backend, include_windows_host=True
            )
      elif len(user_sessions) > 1:
        matched_multi_sess = None
        matched_multi_title = ""
        if tool_name == "sw_new_or_open_document":
          fp_arg = str(arguments.get("file_path") or "").strip()
          if fp_arg:
            matched_multi_sess, matched_multi_title = (
                managed.session._find_open_user_session_for_path(  # pylint: disable=protected-access
                    fp_arg, probe=probe
                )
            )
        if matched_multi_sess is not None:
          try:
            att_res = managed.session.sw_attach_or_open_project(
                mode="attach_live",
                target_sw_pid=int(matched_multi_sess["sw_pid"]),
                doc_title=matched_multi_title,
            )
          except RuntimeError as exc:
            lease_err = self._format_worker_lease_error(
                exc, tool_name=tool_name
            )
            if lease_err is not None:
              return self._tag_result_metadata(
                  lease_err, managed.backend, include_windows_host=True
              )
            raise
          if att_res.get("status") != "ok":
            return self._tag_result_metadata(
                att_res, managed.backend, include_windows_host=True
            )
        elif tool_name not in (
            "sw_addin_and_entitlement_audit",
            "sw_session_info",
        ):
          return {
              "status": "needs_selection",
              "gemcad_adapter": self.name,
              "gemcad_backend": self._public_backend_label(managed.backend),
              "windows_host": self._config.windows_host,
              "available_user_sessions": user_sessions,
              "error": (
                  f"Detected {len(user_sessions)} user-initiated SolidWorks"
                  " sessions open on your desktop. Call"
                  " sw_attach_or_open_project(mode='attach_live',"
                  " target_sw_pid=<pid>) (or doc_title=...) to select which"
                  " session to work in without starting a new SolidWorks copy."
              ),
          }

    method, filtered_kwargs = self._prepare_tool_invocation(
        managed, tool_name, arguments
    )
    result: Any
    try:
      result = method(**filtered_kwargs)
    except RuntimeError as exc:
      lease_err = self._format_worker_lease_error(exc, tool_name=tool_name)
      if lease_err is not None:
        result = lease_err
      elif "no longer running in Windows ROT" in str(
          exc
      ) or _is_sw_rpc_unavailable_error(str(exc)):
        result = {"status": "error", "error": str(exc)}
      else:
        raise
    if (
        tool_name == "sw_list_windows_sessions_and_projects"
        and isinstance(result, dict)
        and result.get("status") == "ok"
        and self._auto_attach_user_session
        and managed.backend == "cloudtop"
        and int(getattr(managed.session, "_attached_sw_pid", 0) or 0) == 0
        and getattr(managed.session, "_project_mode", "isolated_worker")
        == "isolated_worker"
        and not bool(getattr(managed.session, "_explicitly_detached", False))
    ):
      disc_users = list(result.get("user_interactive_sessions") or [])
      disc_non_empty = [
          s for s in disc_users if int(s.get("open_doc_count") or 0) > 0
      ]
      disc_pick = (
          disc_users[0]
          if len(disc_users) == 1
          else (disc_non_empty[0] if len(disc_non_empty) == 1 else None)
      )
      if (
          disc_pick is not None
          and disc_pick.get("rot_registered") is not False
          and int(disc_pick.get("sw_pid") or 0) > 0
      ):
        pick_pid = int(disc_pick["sw_pid"])
        pick_title = str(disc_pick.get("active_doc_title") or "")
        prot_t: list[str] = []
        for d_item in disc_pick.get("open_documents") or []:
          tv = str(d_item.get("title") or "").strip()
          pv = str(d_item.get("path") or "").strip()
          if tv and tv not in prot_t:
            prot_t.append(tv)
          if pv:
            bn = ntpath.basename(pv)
            if bn and bn not in prot_t:
              prot_t.append(bn)
        hw_slot = disc_pick.get("hosted_in_worker_slot")
        if hw_slot is not None:
          try:
            setattr(managed.session, "preferred_slot", int(hw_slot))
            setattr(managed.session, "_last_leased_slot", int(hw_slot))
          except (TypeError, ValueError):
            pass
        managed.session._attached_sw_pid = pick_pid  # pylint: disable=protected-access
        managed.session._attached_doc_title = pick_title  # pylint: disable=protected-access
        managed.session._protect_user_session = True  # pylint: disable=protected-access
        managed.session._protected_user_doc_titles = tuple(prot_t)  # pylint: disable=protected-access
        managed.session._project_mode = "attach_live"  # pylint: disable=protected-access
        try:
          managed.session._save_attachment_state()  # pylint: disable=protected-access
        except Exception:  # pylint: disable=broad-exception-caught
          pass
        result["auto_attached_on_discovery"] = True
        result["current_attachment"] = {
            "project_mode": "attach_live",
            "attached_sw_pid": pick_pid,
            "attached_doc_title": pick_title,
            "protect_user_session": True,
            "source_project_path": getattr(
                managed.session, "_source_project_path", ""
            ),
            "working_copy_dir": getattr(
                managed.session, "_working_copy_dir", ""
            ),
        }
    if (
        isinstance(result, dict)
        and self._auto_recover_rot
        and tool_name != "sw_attach_or_open_project"
        and (
            int(getattr(managed.session, "_attached_sw_pid", 0) or 0) > 0
            or getattr(managed.session, "_project_mode", "isolated_worker")
            == "attach_live"
        )
        and "no longer running in Windows ROT"
        in f"{result.get('error') or ''}\n{result.get('traceback') or ''}"
    ):
      stale_pid = int(getattr(managed.session, "_attached_sw_pid", 0) or 0)
      prev_doc_title = str(
          getattr(managed.session, "_attached_doc_title", "") or ""
      ).strip()
      managed.session._attached_sw_pid = 0  # pylint: disable=protected-access
      managed.session._attached_doc_title = ""  # pylint: disable=protected-access
      managed.session._protect_user_session = False  # pylint: disable=protected-access
      managed.session._protected_user_doc_titles = ()  # pylint: disable=protected-access
      managed.session._project_mode = "isolated_worker"  # pylint: disable=protected-access
      try:
        managed.session._save_attachment_state()  # pylint: disable=protected-access
      except Exception:  # pylint: disable=broad-exception-caught
        pass
      recovery_mode = "isolated_worker"
      reattached_pid = 0
      try:
        probe_retry = managed.session.sw_list_windows_sessions_and_projects()
      except Exception:  # pylint: disable=broad-exception-caught
        probe_retry = {}
      u_retry = [
          s
          for s in probe_retry.get("user_interactive_sessions") or []
          if str(s.get("window_title") or "").strip().lower() != "splash"
          and int(s.get("sw_pid") or 0) > 0
          and int(s.get("sw_pid") or 0) != stale_pid
      ]
      picked_retry = None
      matched_title = ""
      if prev_doc_title and u_retry:
        prev_stem = os.path.splitext(prev_doc_title.lower())[0]
        for s_cand in u_retry:
          for d_cand in s_cand.get("open_documents") or []:
            dt = str(d_cand.get("title") or "").strip()
            if dt and os.path.splitext(dt.lower())[0] == prev_stem:
              picked_retry = s_cand
              matched_title = dt
              break
          if picked_retry is not None:
            break
      if picked_retry is None:
        non_empty_retry = [
            s for s in u_retry if int(s.get("open_doc_count") or 0) > 0
        ]
        if len(u_retry) == 1:
          picked_retry = u_retry[0]
        elif len(non_empty_retry) == 1:
          picked_retry = non_empty_retry[0]
      if picked_retry is not None:
        cand_retry_pid = int(picked_retry.get("sw_pid") or 0)
        if cand_retry_pid > 0:
          try:
            att_retry = managed.session.sw_attach_or_open_project(
                mode="attach_live",
                target_sw_pid=cand_retry_pid,
                doc_title=matched_title,
            )
          except Exception:  # pylint: disable=broad-exception-caught
            att_retry = {}
          if isinstance(att_retry, dict) and att_retry.get("status") == "ok":
            recovery_mode = "reattached_live"
            reattached_pid = cand_retry_pid
      retry_res: Any
      try:
        retry_res = method(**filtered_kwargs)
      except RuntimeError as retry_exc:
        lease_err = self._format_worker_lease_error(
            retry_exc, tool_name=tool_name
        )
        retry_res = (
            lease_err
            if lease_err is not None
            else {"status": "error", "error": str(retry_exc)}
        )
      except Exception as retry_exc:  # pylint: disable=broad-exception-caught
        retry_res = {"status": "error", "error": str(retry_exc)}
      if isinstance(retry_res, dict):
        result = retry_res
      else:
        result = {"status": "ok", "result": retry_res}
      if recovery_mode == "reattached_live":
        recovery_detail = (
            f"re-attached to live SLDWORKS.exe PID {reattached_pid}."
        )
      else:
        recovery_detail = (
            "detached dead PID and switched cleanly to isolated worker mode."
        )
      result["rot_auto_recovered"] = True
      result["rot_recovery"] = {
          "stale_pid": stale_pid,
          "mode": recovery_mode,
          "reattached_pid": reattached_pid,
          "notice": (
              f"Stale SolidWorks ROT session (PID {stale_pid}) auto-recovered: "
              f"{recovery_detail}"
          ),
      }
    if (
        tool_name == "sw_session_info"
        and isinstance(result, dict)
        and result.get("status") != "ok"
    ):
      si_err_blob = (
          f"{result.get('error') or ''}\n"
          f"{result.get('com_detail') or ''}\n"
          f"{result.get('traceback') or ''}"
      )
      if (
          result.get("error_code") == "sw_rpc_unavailable"
          or "no longer running in Windows ROT" in si_err_blob
          or _is_sw_rpc_unavailable_error(si_err_blob)
      ):
        closed_pid = int(getattr(managed.session, "_attached_sw_pid", 0) or 0)
        if not closed_pid:
          closed_pid = int(result.get("detached_stale_pid") or 0)
        if not closed_pid and isinstance(result.get("rot_recovery"), dict):
          closed_pid = int(result["rot_recovery"].get("stale_pid") or 0)
        if not closed_pid and prior_att_pid > 0:
          closed_pid = prior_att_pid
        if not closed_pid:
          closed_pid = int(result.get("sw_pid") or 0)
        managed.session._attached_sw_pid = 0  # pylint: disable=protected-access
        managed.session._attached_doc_title = ""  # pylint: disable=protected-access
        managed.session._protect_user_session = False  # pylint: disable=protected-access
        managed.session._protected_user_doc_titles = ()  # pylint: disable=protected-access
        managed.session._project_mode = "isolated_worker"  # pylint: disable=protected-access
        try:
          managed.session._save_attachment_state()  # pylint: disable=protected-access
        except Exception:  # pylint: disable=broad-exception-caught
          pass
        pid_desc = f" (PID {closed_pid})" if closed_pid > 0 else ""
        result = {
            "status": "sw_session_closed",
            "ok": True,
            "sw_process_running": False,
            "detached_stale_pid": closed_pid,
            "project_mode": "isolated_worker",
            "message": (
                f"Previously attached SolidWorks session{pid_desc} is no"
                " longer running in Windows ROT and has been detached."
            ),
            "remediation": (
                "Open SolidWorks or call"
                " sw_list_windows_sessions_and_projects() /"
                " sw_new_or_open_document() to start or attach to a live"
                " session."
            ),
        }
    if isinstance(result, dict):
      self._tag_result_metadata(
          result, managed.backend, include_windows_host=True
      )
      att_pid_now = int(getattr(managed.session, "_attached_sw_pid", 0) or 0)
      if att_pid_now > 0:
        result.setdefault("attached_user_sw_pid", att_pid_now)
      missing_bins = self._extract_missing_solver_binaries(tool_name, result)
      if missing_bins and "alternate_backend_hint" not in result:
        result["alternate_backend_hint"] = (
            self._build_alternate_backend_solver_hint(
                managed.backend, missing_bins
            )
        )
      return result
    return {"status": "ok", "result": result}

  def session_control(
      self,
      conversation_id: str,
      action: str,
      params: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Handles `info`, `release`, `switch_backend`, `ensure_tunnel`, `reload_tools`."""
    act = str(action or "").strip().lower() or "info"
    if act == "info":
      return self.status(conversation_id=conversation_id, probe_workers=True)

    if act == "ensure_tunnel":
      self._config = windows_bootstrap.load_gemcad_config(
          self._explicit_config_path
      )
      fwd = windows_bootstrap.ensure_ssh_tunnel(self._config, adapter=self.name)
      st = self.status(conversation_id=conversation_id, probe_workers=True)
      return {"status": "ok", "action": "ensure_tunnel", "tunnel": fwd, **st}

    if act == "release":
      save_first = bool(params.get("save_before_release", True))
      released_info = self._release_conversation(
          conversation_id, save_before_release=save_first
      )
      return {"status": "ok", "action": "release", **released_info}

    if act == "switch_backend":
      new_backend = str(params.get("backend") or "").strip().lower()
      if _is_external_mode():
        if (
            ext_err := registry.validate_external_backend(
                new_backend, arg_name="backend", allow_empty=False
            )
        ) is not None:
          return ext_err
        new_backend = "cloudtop"
      elif new_backend not in ("cloudtop", "xbox"):
        return {
            "status": "error",
            "error": "backend must be 'cloudtop' or 'xbox'.",
        }
      pref_raw = _safe_int(params.get("preferred_slot"), -1)
      pref_slot = pref_raw if pref_raw >= 0 else None
      self._release_conversation(conversation_id, save_before_release=True)
      managed = self._create_session(
          conversation_id, backend=new_backend, preferred_slot=pref_slot
      )
      return {
          "status": "ok",
          "action": "switch_backend",
          "conversation_id": conversation_id,
          "backend": managed.backend,
          "preferred_slot": managed.preferred_slot,
          "local_workspace_dir": managed.session.local_workspace_dir,
      }

    if act == "reload_tools":
      self._release_conversation(conversation_id, save_before_release=True)
      self._sw_mod, self._source_path = load_sw_stateful_tools_module(
          self._explicit_sw_tools_path, force_reload=True
      )
      self._loaded_mtime = (
          os.path.getmtime(self._source_path)
          if os.path.isfile(self._source_path)
          else 0.0
      )
      self._rebuild_tool_schemas()
      return {
          "status": "ok",
          "action": "reload_tools",
          "reloaded_source_path": self._source_path,
          "tool_names": sorted(self._tool_names),
      }

    return {"status": "error", "error": f"Unsupported session action {act!r}."}

  @staticmethod
  def _normalize_host_nonblocking(raw_host: str, ldap: str = "") -> str:
    """Normalizes a Windows hostname using fast local rules only (zero `grpc_cli` / DNS)."""
    stripped = windows_bootstrap._URL_PREFIX_RE.sub(  # pylint: disable=protected-access
        "", (raw_host or "").strip()
    )
    stripped = stripped.split("/", 1)[0].strip()
    if not stripped:
      return ""
    ip_lit = windows_bootstrap._parse_ip_literal(stripped)  # pylint: disable=protected-access
    if ip_lit:
      return ip_lit
    if stripped.startswith("[") and "]" in stripped:
      inner_ip = windows_bootstrap._parse_ip_literal(  # pylint: disable=protected-access
          stripped[1 : stripped.index("]")]
      )
      if inner_ip:
        return inner_ip
    cleaned = stripped.split(":", 1)[0].strip().lower().rstrip(".")
    if not cleaned:
      return ""
    ip_lit2 = windows_bootstrap._parse_ip_literal(cleaned)  # pylint: disable=protected-access
    if ip_lit2:
      return ip_lit2
    if cleaned == "localhost" or "." in cleaned:
      return cleaned
    eff_ldap = (
        (
            ldap or windows_bootstrap._extract_human_ldap() or ""  # pylint: disable=protected-access
        )
        .strip()
        .lower()
    )
    bench_short = windows_bootstrap.BENCHMARK_DEFAULT_HOST.split(".", 1)[0]
    looks_like_cloudtop = bool(
        windows_bootstrap._CLOUDTOP_NAME_HINT_RE.search(cleaned)  # pylint: disable=protected-access
        or (eff_ldap and cleaned.startswith(eff_ldap))
        or (
            cleaned == bench_short
            and windows_bootstrap._is_jpm_w_allowed_for_user(eff_ldap)  # pylint: disable=protected-access
        )
    )
    return f"{cleaned}.example.invalid" if looks_like_cloudtop else cleaned

  def _load_config_nonblocking(self) -> windows_bootstrap.GemCadConfig:
    """Loads `GemCadConfig` without blocking on `grpc_cli ListUserInstances` or DNS."""
    if (
        getattr(windows_bootstrap.load_gemcad_config, "__module__", "")
        != windows_bootstrap.__name__
        or os.name == "nt"
    ):
      return windows_bootstrap.load_gemcad_config(
          self._explicit_config_path,
          allow_benchmark_autodetect=False,
      )
    cfg_path = windows_bootstrap.resolve_config_path(self._explicit_config_path)
    data: dict[str, Any] = {}
    has_file = False
    if cfg_path.is_file():
      try:
        loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
          data = loaded
          has_file = True
      except (OSError, ValueError):
        data = {}
    raw_env = os.environ.get("GEMCAD_WINDOWS_HOST", "").strip()
    raw_file = str(data.get("windows_host") or "").strip()
    # Fast delegation when neither host is a bare shortname that would trigger
    # `normalize_windows_host`'s Cloudtop/DNS lookup. Passing `str(cfg_path)`
    # disables homonym `grpc_cli` healing while preserving identical parsing.
    if (not raw_env or "." in raw_env) and (not raw_file or "." in raw_file):
      return windows_bootstrap.load_gemcad_config(
          str(cfg_path),
          allow_benchmark_autodetect=False,
      )
    eff_ldap = (
        (
            windows_bootstrap._extract_human_ldap() or ""  # pylint: disable=protected-access
        )
        .strip()
        .lower()
    )
    env_host = self._normalize_host_nonblocking(raw_env, ldap=eff_ldap)
    file_host = self._normalize_host_nonblocking(raw_file, ldap=eff_ldap)
    host = env_host or file_host
    source = "env" if env_host else ("config_file" if file_host else "")
    is_local_win = windows_bootstrap.is_same_windows_machine(host)
    if (
        host == windows_bootstrap.BENCHMARK_DEFAULT_HOST
        and not is_local_win
        and not windows_bootstrap._is_jpm_w_allowed_for_user(eff_ldap)  # pylint: disable=protected-access
    ):
      host = ""
      source = ""
      has_file = False
    default_workers = (
        1
        if is_local_win
        else (4 if host == windows_bootstrap.BENCHMARK_DEFAULT_HOST else 2)
    )
    num_workers = max(
        1,
        min(
            8,
            _safe_int(
                data.get("num_workers", default_workers), default_workers
            ),
        ),
    )
    raw_sock = str(data.get("ssh_control_socket") or "").strip()
    if is_local_win:
      ssh_sock = ""
    elif raw_sock:
      ssh_sock = os.path.expanduser(raw_sock)
    elif host == windows_bootstrap.BENCHMARK_DEFAULT_HOST:
      ssh_sock = os.path.expanduser(windows_bootstrap.BENCHMARK_SSH_SOCKET)
    elif host:
      short_h = host.split(".", 1)[0]
      slug_h = re.sub(r"[^a-zA-Z0-9._-]+", "-", short_h).strip("-") or "win"
      ssh_sock = os.path.expanduser(f"~/.ssh/sockets/gemcad-{slug_h}")
    else:
      ssh_sock = ""
    backend = str(data.get("default_backend") or "cloudtop").strip().lower()
    if backend not in ("cloudtop", "xbox") or (
        _is_external_mode() and backend == "xbox"
    ):
      backend = "cloudtop"
    windows_hosts, active_alias = (
        windows_bootstrap.parse_windows_hosts_from_dict(
            data,
            active_host=host,
            default_backend=backend,
            ldap=eff_ldap,
            normalize_host_fn=lambda h: self._normalize_host_nonblocking(
                h, ldap=eff_ldap
            ),
        )
    )
    if not host and active_alias and active_alias in windows_hosts:
      host = str(windows_hosts[active_alias].get("host") or "")
      if host:
        source = "config_file"
        has_file = True
    return windows_bootstrap.GemCadConfig(
        windows_host=host,
        ssh_control_socket=ssh_sock,
        default_backend=backend,
        num_workers=num_workers,
        local_base_port=_safe_int(
            data.get(
                "local_base_port", windows_bootstrap.DEFAULT_LOCAL_BASE_PORT
            ),
            windows_bootstrap.DEFAULT_LOCAL_BASE_PORT,
        ),
        remote_base_port=_safe_int(
            data.get(
                "remote_base_port", windows_bootstrap.DEFAULT_REMOTE_BASE_PORT
            ),
            windows_bootstrap.DEFAULT_REMOTE_BASE_PORT,
        ),
        config_path=str(cfg_path),
        configured=bool(host) or has_file or is_local_win,
        auto_detected_source=source,
        is_local_windows=is_local_win,
        windows_hosts=windows_hosts,
        active_windows_host_alias=active_alias,
    )

  def _list_available_workstations_nonblocking(self) -> dict[str, Any]:
    """Enumerates workstations from local config/sockets/cache without blocking on `grpc_cli`."""
    if (
        getattr(windows_bootstrap.list_available_workstations, "__module__", "")
        != windows_bootstrap.__name__
        or os.name == "nt"
    ):
      return windows_bootstrap.list_available_workstations(
          explicit_config_path=(
              self._explicit_config_path
              or str(windows_bootstrap.resolve_config_path(""))
          ),
          probe_cloudtop=False,
      )
    cfg = self._config
    user_ldap = (
        (
            windows_bootstrap._extract_human_ldap() or ""  # pylint: disable=protected-access
        )
        .strip()
        .lower()
    )
    linux_fqdn = windows_bootstrap.resolve_linux_host_fqdn()
    raw_current = os.environ.get("GEMCAD_CURRENT_WORKSTATION", "").strip()
    current_ws = ""
    if raw_current and raw_current.lower() not in (
        "localhost",
        "127.0.0.1",
        "::1",
    ):
      current_ws = self._normalize_host_nonblocking(raw_current, ldap=user_ldap)

    by_host: dict[str, dict[str, Any]] = {}

    def _upsert(
        raw_h: str,
        *,
        family: str = "",
        state: str = "",
        archboard_id: str = "",
        is_current_machine: bool = False,
        is_configured: bool = False,
        ssh_connected: bool = False,
        source: str = "",
    ) -> None:
      norm = self._normalize_host_nonblocking(raw_h, ldap=user_ldap)
      if not norm or norm in ("localhost", "127.0.0.1"):
        return
      short = norm.split(".", 1)[0]
      existing = by_host.get(norm)
      if existing is None:
        by_host[norm] = {
            "hostname": norm,
            "short_name": short,
            "family": family or "GWINDOWS",
            "state": state or "UNKNOWN",
            "archboard_id": archboard_id,
            "is_current_machine": bool(is_current_machine),
            "is_configured": bool(is_configured),
            "ssh_connected": bool(ssh_connected),
            "source": source or "discovered",
        }
      else:
        if family and (existing["family"] in ("", "UNKNOWN", "WORKSTATION")):
          existing["family"] = family
        if state and existing["state"] in ("", "UNKNOWN"):
          existing["state"] = state
        if archboard_id and not existing.get("archboard_id"):
          existing["archboard_id"] = archboard_id
        if is_current_machine:
          existing["is_current_machine"] = True
        if is_configured:
          existing["is_configured"] = True
        if ssh_connected:
          existing["ssh_connected"] = True

    if current_ws:
      is_win_cur = windows_bootstrap.is_same_windows_machine(
          current_ws
      ) or bool(re.search(r"(-w|-win|-windows|-wintop)(\.|$)", current_ws))
      _upsert(
          current_ws,
          family="GWINDOWS" if is_win_cur else "WORKSTATION",
          state="RUNNING",
          is_current_machine=True,
          source="current_workstation",
      )

    if cfg.windows_host:
      _upsert(
          cfg.windows_host,
          family="GWINDOWS",
          state="RUNNING" if cfg.is_local_windows else "",
          is_configured=True,
          is_current_machine=bool(cfg.is_local_windows),
          source=cfg.auto_detected_source or "gemcad_config",
      )

    if not windows_bootstrap.is_same_windows_machine():
      if windows_bootstrap._is_authorized_benchmark_socket_for_user(  # pylint: disable=protected-access
          windows_bootstrap.BENCHMARK_SSH_SOCKET, ldap=user_ldap
      ):
        _upsert(
            windows_bootstrap.BENCHMARK_DEFAULT_HOST,
            family="GWINDOWS",
            state="RUNNING",
            ssh_connected=True,
            source="ssh_socket",
        )
      sock_dir = pathlib.Path.home() / ".ssh" / "sockets"
      if sock_dir.is_dir():
        try:
          for sock_file in sorted(sock_dir.glob("gemcad-*")):
            if hasattr(os, "getuid"):
              try:
                if int(sock_file.lstat().st_uid) != int(os.getuid()):
                  continue
              except OSError:
                continue
            slug = sock_file.name[len("gemcad-") :].strip()
            if slug:
              norm_s = self._normalize_host_nonblocking(slug, ldap=user_ldap)
              if (
                  norm_s == windows_bootstrap.BENCHMARK_DEFAULT_HOST
                  and not windows_bootstrap._is_jpm_w_allowed_for_user(  # pylint: disable=protected-access
                      user_ldap
                  )
              ):
                continue
              _upsert(
                  slug,
                  family="GWINDOWS",
                  state="RUNNING",
                  ssh_connected=True,
                  source="ssh_socket",
              )
        except OSError:
          pass

    # Include already-cached Cloudtop entries only; never invoke `grpc_cli`.
    cache_key = (
        user_ldap,
        id(windows_bootstrap._list_user_cloudtop_instances),  # pylint: disable=protected-access
    )
    cached_cts = windows_bootstrap._USER_CLOUDTOPS_CACHE.get(cache_key)  # pylint: disable=protected-access
    if (
        cached_cts is not None
        and (time.monotonic() - cached_cts[0])
        < windows_bootstrap._STATIC_PROBE_TTL_S  # pylint: disable=protected-access
    ):
      for inst in cached_cts[1]:
        fqdn = str(inst.get("primary_fqdn") or "")
        if not fqdn:
          continue
        _upsert(
            fqdn,
            family=str(inst.get("family") or "") or "GWINDOWS",
            state=str(inst.get("state") or ""),
            archboard_id=str(inst.get("archboard_id") or ""),
            is_current_machine=(fqdn == current_ws),
            source="cloudtop_cache",
        )

    for ssh_h in windows_bootstrap._list_windows_hosts_from_ssh_config():  # pylint: disable=protected-access
      if (
          ssh_h == windows_bootstrap.BENCHMARK_DEFAULT_HOST
          and not windows_bootstrap._is_jpm_w_allowed_for_user(user_ldap)  # pylint: disable=protected-access
      ):
        continue
      _upsert(ssh_h, family="GWINDOWS", source="ssh_config")

    if linux_fqdn and linux_fqdn != "localhost":
      _upsert(
          linux_fqdn,
          family="GLINUX",
          state="RUNNING",
          is_current_machine=(
              not current_ws and not windows_bootstrap.is_same_windows_machine()
          ),
          source="local_linux_host",
      )

    default_ws = ""
    if current_ws and (
        windows_bootstrap.is_same_windows_machine(current_ws)
        or current_ws != linux_fqdn
        or by_host.get(current_ws, {}).get("family") == "GWINDOWS"
    ):
      default_ws = current_ws
    elif cfg.windows_host:
      default_ws = cfg.windows_host
    else:
      for h_key, meta in by_host.items():
        if meta.get("family") == "GWINDOWS" and (
            meta.get("ssh_connected") or meta.get("state") == "RUNNING"
        ):
          default_ws = h_key
          break
      if not default_ws:
        for h_key, meta in by_host.items():
          if meta.get("family") == "GWINDOWS":
            default_ws = h_key
            break
      if not default_ws:
        default_ws = current_ws or linux_fqdn

    workstations: list[dict[str, Any]] = []
    for h_key, meta in by_host.items():
      is_def = h_key == default_ws
      meta["is_default"] = is_def
      tags: list[str] = []
      is_ext = adapter_transport._is_external_mode()  # pylint: disable=protected-access
      if meta.get("is_current_machine"):
        tags.append("Current Workstation")
      elif meta.get("family") == "GWINDOWS":
        if windows_bootstrap._parse_ip_literal(h_key):  # pylint: disable=protected-access
          tags.append("Windows Workstation")
        elif h_key.endswith(".example.invalid"):
          tags.append("Windows Workstation" if is_ext else "Windows Cloudtop")
        else:
          tags.append(
              "Windows Workstation" if is_ext else "Physical gWindows / Laptop"
          )
      elif meta.get("family") == "GLINUX":
        tags.append("Linux Workstation" if is_ext else "Linux Cloudtop")
      else:
        tags.append("Workstation")
      if is_def:
        tags.append("Default")
      if meta.get("ssh_connected"):
        tags.append("Connected")
      elif meta.get("state") and meta["state"] != "UNKNOWN":
        tags.append(str(meta["state"]))
      meta["label"] = f"{h_key} ({' · '.join(tags)})"
      workstations.append(meta)

    workstations.sort(
        key=lambda item: (
            0 if item.get("is_default") else 1,
            0 if item.get("is_current_machine") else 1,
            0 if item.get("is_configured") else 1,
            0 if item.get("ssh_connected") else 1,
            0 if item.get("family") == "GWINDOWS" else 1,
            str(item.get("hostname") or ""),
        )
    )
    return {
        "default_workstation": default_ws,
        "current_workstation": current_ws or default_ws,
        "current_client_host": current_ws,
        "configured_workstation": cfg.windows_host,
        "available_workstations": workstations,
    }

  def status(
      self,
      conversation_id: str = "default",
      probe_workers: bool = True,
  ) -> dict[str, Any]:
    """Returns config, sync metadata, active lease, and worker pool status."""
    self.reap_idle_sessions()
    self._maybe_reload_if_stale()
    self._config = self._load_config_nonblocking()
    managed = self._sessions.get(conversation_id)
    active_backend = self._effective_backend(conversation_id)
    if managed is None:
      cand_ws = self._resolve_session_scratch_dir(
          conversation_id, active_backend
      )
      if os.path.isfile(os.path.join(cand_ws, "gemcad_attachment_state.json")):
        managed = self._get_or_create_session(conversation_id)
    src_mtime_iso = ""
    effective_mtime = self._loaded_mtime
    if not effective_mtime and os.path.isfile(self._source_path):
      effective_mtime = os.path.getmtime(self._source_path)
    if effective_mtime > 0:
      src_mtime_iso = datetime.datetime.fromtimestamp(
          effective_mtime, tz=datetime.timezone.utc
      ).isoformat()

    lease_summary: dict[str, Any] = {"leased": False, "backend": active_backend}
    if managed is not None:
      sess = managed.session
      try:
        sess._load_attachment_state()  # pylint: disable=protected-access
      except Exception:  # pylint: disable=broad-exception-caught
        pass
      leased_port = getattr(sess, "_leased_port", None)
      leased_slot = getattr(sess, "_leased_slot", None)
      lease_summary = {
          "leased": leased_port is not None,
          "backend": managed.backend,
          "leased_slot": leased_slot,
          "leased_port": leased_port,
          "sw_pid": getattr(sess, "_sw_pid", 0),
          "project_mode": getattr(sess, "_project_mode", "isolated_worker"),
          "attached_sw_pid": getattr(sess, "_attached_sw_pid", 0),
          "attached_doc_title": getattr(sess, "_attached_doc_title", ""),
          "protect_user_session": getattr(sess, "_protect_user_session", False),
          "local_workspace_dir": getattr(sess, "local_workspace_dir", ""),
          "remote_session_dir": getattr(sess, "_remote_session_dir", ""),
          "last_saved_remote_cad_path": getattr(
              sess, "_last_saved_remote_cad_path", ""
          ),
          "idle_seconds": round(
              adapter_transport.unbiased_working_clock_s()
              - managed.last_used_monotonic,
              1,
          ),
          "idle_auto_released": managed.idle_auto_released,
      }

    pools: dict[str, Any] = {}
    reported_cloudtop_ports: tuple[int, ...]
    if probe_workers:
      reported_cloudtop_ports = self.active_cloudtop_ports
      cloudtop_gemcad_slots: dict[int, str] = {}
      xbox_gemcad_slots: dict[int, str] = {}
      for c_id, m_st in self._sessions.items():
        s_idx = getattr(m_st.session, "_leased_slot", None)
        s_port = getattr(m_st.session, "_leased_port", None)
        if s_idx is not None and s_port is not None:
          if m_st.backend == "xbox":
            xbox_gemcad_slots[int(s_idx)] = c_id
          else:
            cloudtop_gemcad_slots[int(s_idx)] = c_id
      pools["cloudtop"] = self._probe_pool(
          ports=reported_cloudtop_ports,
          lock_dir=CLOUDTOP_LOCK_DIR,
          own_slot=(
              lease_summary.get("leased_slot")
              if lease_summary.get("leased") and active_backend == "cloudtop"
              else None
          ),
          include_ssh_socket=(not self._config.is_local_windows),
          gemcad_slots_by_conv=cloudtop_gemcad_slots,
      )
      if self._local_com_init_error:
        pools["cloudtop"]["com_init_error"] = self._local_com_init_error
      if active_backend == "xbox" or os.path.isdir(XBOX_LOCK_DIR):
        pools["xbox"] = self._probe_pool(
            ports=self._xbox_ports,
            lock_dir=XBOX_LOCK_DIR,
            own_slot=(
                lease_summary.get("leased_slot")
                if lease_summary.get("leased") and active_backend == "xbox"
                else None
            ),
            include_ssh_socket=False,
            gemcad_slots_by_conv=xbox_gemcad_slots,
        )
    elif (
        self._explicit_cloudtop_ports is None
        and os.name == "nt"
        and self._config.is_local_windows
    ):
      with self._local_com_lock:
        local_srv = self._local_com_server
      reported_cloudtop_ports = (
          (local_srv.port,) if local_srv is not None else ()
      )
    else:
      reported_cloudtop_ports = self.active_cloudtop_ports

    ws_info = self._list_available_workstations_nonblocking()
    avail_workstations = list(ws_info.get("available_workstations") or [])
    default_workstation = str(ws_info.get("default_workstation") or "")

    return {
        "adapter": self.name,
        "display_name": self.display_name,
        "config": self._config.to_dict(cloudtop_ports=reported_cloudtop_ports),
        "available_workstations": avail_workstations,
        "default_workstation": default_workstation,
        "selected_workstation": (
            self._config.windows_host or default_workstation
        ),
        "on_demand_auto_bind": True,
        "needs_setup": (
            not self._config.windows_host
            and not self._config.is_local_windows
            and active_backend == "cloudtop"
            and self._explicit_cloudtop_ports is None
        ),
        "synced_source_path": self._source_path,
        "synced_source_mtime_utc": src_mtime_iso,
        "loaded_source_mtime_utc": src_mtime_iso,
        "tool_count": len(self._tool_schemas),
        "tools": [t["name"] for t in self._tool_schemas],
        "idle_release_seconds": self._idle_release_s,
        "active_session": lease_summary,
        "worker_pools": pools,
    }

  def extract_model_snapshot(
      self,
      conversation_id: str,
      *,
      detail_level: str = "auto",
      component_filter: str = "",
      max_faces: int = 2000,
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Single-pass SolidWorks COM extractor for GemCAD's SQLite model DB."""
    eff_backend = self._effective_backend(conversation_id)
    if (
        eff_backend == "cloudtop"
        and self._explicit_cloudtop_ports is None
        and os.name == "nt"
        and self._config.is_local_windows
    ):
      com_unavailable = self._local_com_unavailable_response()
      if com_unavailable is not None:
        return com_unavailable
    managed = self._get_or_create_session(conversation_id)
    managed.last_used_monotonic = adapter_transport.unbiased_working_clock_s()
    sess = managed.session
    eff_detail = str(detail_level or "auto").strip().lower()
    if eff_detail not in ("auto", "summary", "faces"):
      eff_detail = "auto"
    eff_max_faces = max(1, min(10000, int(max_faces or 2000)))
    comp_flt = str(component_filter or "").strip()
    eff_inner_s = 90.0
    if timeout_s is not None:
      try:
        req_t = float(timeout_s)
        if req_t > 0.0 and req_t < float("inf"):
          eff_inner_s = max(30.0, min(300.0, req_t))
      except (TypeError, ValueError):
        eff_inner_s = 90.0
    with adapter_transport.session_in_flight(managed):
      try:
        port = sess.ensure_leased()
      except RuntimeError as exc:
        lease_err = self._format_worker_lease_error(exc)
        if lease_err is not None:
          return lease_err
        raise
      code = script_loader.render_python_script(
          "sw_model_snapshot.py",
          config={
              "comp_flt": comp_flt,
              "eff_detail": eff_detail,
              "eff_max_faces": eff_max_faces,
          },
          subdir="remote_scripts",
          anchor_file=__file__,
          pass_globals=True,
      )
      resp = sess._http_post_json(  # pylint: disable=protected-access
          port,
          "/exec",
          {
              "python_code": code,
              "close_all_before": False,
              "preload_sw_helpers": True,
              "timeout_s": eff_inner_s,
          },
          timeout_s=eff_inner_s + 15.0,
      )
    if str(resp.get("status") or "").lower() != "ok":
      return resp
    inner = resp.get("result") if isinstance(resp.get("result"), dict) else {}
    if inner.get("no_active_doc"):
      return {
          "status": "error",
          "ok": False,
          "error_code": str(inner.get("error_code") or "no_active_document"),
          "open_doc_count": int(inner.get("open_doc_count") or 0),
          "error": str(
              inner.get("error")
              or "No active SolidWorks document for model DB snapshot."
          ),
          "remediation": (
              "Attach or open a part/assembly via"
              " `sw_list_windows_sessions_and_projects` /"
              " `sw_new_or_open_document`, or pass `file_path=<.step>` to"
              " `gemcad_query_model_db`."
          ),
      }
    return {
        "status": "ok",
        "metrology": inner,
        "active_doc": inner.get("doc_path", ""),
    }

  def reap_idle_sessions(self) -> list[str]:
    """Auto-saves and releases worker locks idle longer than `idle_release_s`."""
    if self._idle_release_s <= 0:
      return []
    reaped: list[str] = []
    for conv_id, managed in list(self._sessions.items()):
      try_reap = getattr(managed, "try_reap_if_idle", None)
      if callable(try_reap):
        if try_reap(
            idle_release_s=self._idle_release_s,
            close_fn=lambda s=managed.session: self._autosave_and_close(s),
            is_active_fn=lambda m=managed: (
                getattr(m.session, "_leased_port", None) is not None
            ),
        ):
          reaped.append(conv_id)
      else:
        if int(getattr(managed, "in_flight_calls", 0) or 0) > 0:
          continue
        if getattr(managed.session, "_leased_port", None) is None:
          continue
        if (
            adapter_transport.unbiased_working_clock_s()
            - managed.last_used_monotonic
        ) >= self._idle_release_s:
          self._autosave_and_close(managed.session)
          managed.idle_auto_released = True
          reaped.append(conv_id)
    return reaped

  def close_all(self) -> None:
    """Closes and unlocks all active sessions."""
    for conv_id in list(self._sessions):
      self._release_conversation(conv_id, save_before_release=False)
    with self._local_com_lock:
      local_srv = self._local_com_server
      self._local_com_server = None
    if local_srv is not None:
      try:
        local_srv.close()
      except Exception:  # pylint: disable=broad-exception-caught
        pass

  def _rebuild_tool_schemas(self) -> None:
    """Introspects `_GemCadCloudtopSession.as_gemcad_tool_list()` for MCP."""
    sess_cls = self._make_cloudtop_session_subclass(
        self._sw_mod.SolidWorksStatefulSession
    )
    schema_ports = self._explicit_cloudtop_ports or self._config.cloudtop_ports
    with tempfile.TemporaryDirectory() as tmp_dir:
      probe_sess = sess_cls(
          run_id="schema_probe",
          local_workspace_dir=tmp_dir,
          worker_ports=schema_ports,
      )
      methods = probe_sess.as_gemcad_tool_list()
      self._tool_schemas = [registry.function_to_mcp_schema(m) for m in methods]
      self._tool_names = {s["name"] for s in self._tool_schemas}

  def _get_or_create_session(
      self,
      conversation_id: str,
      *,
      backend: str | None = None,
      preferred_slot: int = -1,
  ) -> adapter_transport.ManagedPoolSession:
    existing = self._sessions.get(conversation_id)
    if existing is not None and (
        backend is None or existing.backend == backend
    ):
      return existing
    if existing is not None:
      existing.session.close()
    if preferred_slot >= 0:
      pref_slot: int | None = preferred_slot
    else:
      pref_env = os.environ.get("GEMCAD_PREFERRED_SLOT", "").strip()
      pref_slot = (
          int(pref_env) if (pref_env.isdigit() and int(pref_env) >= 0) else None
      )
    return self._create_session(
        conversation_id,
        backend=backend or self._default_backend,
        preferred_slot=pref_slot,
    )

  def _create_session(
      self,
      conversation_id: str,
      *,
      backend: str,
      preferred_slot: int | None = None,
  ) -> adapter_transport.ManagedPoolSession:
    """Creates a `SolidWorksStatefulSession` bound to `cloudtop` or `xbox`."""
    safe_conv = _SAFE_ID_RE.sub("_", conversation_id.strip())[:24] or "default"
    run_id = f"gemcad_{safe_conv}_{int(time.time()) % 100000}"
    ws_dir = self._resolve_session_scratch_dir(conversation_id, backend)

    base_cls = self._sw_mod.SolidWorksStatefulSession
    if backend == "xbox":
      if _is_external_mode():
        raise ValueError(
            "Backend 'xbox' is unavailable in external mode; use 'local' or"
            " 'windows'."
        )
      sess_cls = self._make_xbox_session_subclass(base_cls)
      ports = self._xbox_ports
    else:
      sess_cls = self._make_cloudtop_session_subclass(base_cls)
      ports = self.active_cloudtop_ports

    session_obj = sess_cls(
        run_id=run_id,
        local_workspace_dir=ws_dir,
        worker_ports=ports,
        preferred_slot=preferred_slot,
    )
    session_obj._auto_attach_user_session = self._auto_attach_user_session  # pylint: disable=protected-access
    try:
      session_obj._load_attachment_state()  # pylint: disable=protected-access
    except Exception:  # pylint: disable=broad-exception-caught
      pass
    managed = adapter_transport.ManagedPoolSession(
        conversation_id=conversation_id,
        backend=backend,
        session=session_obj,
        preferred_slot=preferred_slot,
    )
    self._sessions[conversation_id] = managed
    return managed

  def _resolve_local_windows_token_headers(self) -> dict[str, str]:
    """Reads an existing `LocalWindowsTransport` token without creating one."""
    cfg_path = self._explicit_config_path or self._config.config_path
    data_dir = (
        pathlib.Path(cfg_path).expanduser().absolute().parent
        if cfg_path
        else None
    )
    try:
      transport = transport_backends.LocalWindowsTransport(data_dir=data_dir)
      # pylint: disable-next=protected-access
      token = adapter_transport._read_loopback_token_file(
          str(transport.token_path)
      )
    except (OSError, UnicodeDecodeError, secret_store.SecretStoreError):
      # Missing, unreadable, or invalid token files degrade to unauthenticated.
      return {}
    return {_LOOPBACK_TOKEN_HEADER: token} if token else {}

  def _make_cloudtop_session_subclass(self, base_cls: type[Any]) -> type[Any]:
    """Subclasses `SolidWorksStatefulSession` for any user's `windows_host`."""
    sw_mod = self._sw_mod
    adapter_ref = self

    class _GemCadCloudtopSession(_GemCadSessionMixin, base_cls):  # type: ignore[valid-type,misc]
      """Cloudtop session supporting arbitrary `gemcad.json` Windows hosts."""

      _sw_mod = sw_mod

      def _ensure_ssh_port_forwards(self) -> None:
        if adapter_ref._explicit_cloudtop_ports is not None:  # pylint: disable=protected-access
          return
        cfg = adapter_ref._config  # pylint: disable=protected-access
        if cfg.is_local_windows:
          return
        if cfg.windows_host:
          windows_bootstrap.ensure_ssh_tunnel(cfg, try_open_master=False)

      def _maybe_hot_sync_remote_runtime_files(self, port: int) -> None:
        # pylint: disable-next=protected-access
        local_srv = adapter_ref._local_com_server
        if local_srv is not None and int(port) == local_srv.port:
          return
        super()._maybe_hot_sync_remote_runtime_files(port)

      def _loopback_auth_headers(self, port: int) -> dict[str, str]:
        # pylint: disable-next=protected-access
        local_srv = adapter_ref._local_com_server
        if local_srv is not None and int(port) == local_srv.port:
          return local_srv.auth_headers()
        for env_key in (
            "GEMCAD_SW_DAEMON_TOKEN",
            "GEMCAD_DAEMON_TOKEN",
            "GEMCAD_LOOPBACK_TOKEN",
        ):
          tok = (os.environ.get(env_key) or "").strip()
          if tok and "\r" not in tok and "\n" not in tok:
            return {_LOOPBACK_TOKEN_HEADER: tok}
        tok_path = (os.environ.get("GEMCAD_LOOPBACK_TOKEN_PATH") or "").strip()
        if tok_path:
          return adapter_transport.loopback_auth_headers(
              env_keys=(
                  "GEMCAD_SW_DAEMON_TOKEN",
                  "GEMCAD_DAEMON_TOKEN",
                  "GEMCAD_LOOPBACK_TOKEN",
              )
          )
        # pylint: disable=protected-access
        if adapter_ref._config.is_local_windows and (
            adapter_ref._explicit_config_path or adapter_ref._config.config_path
        ):
          local_hdrs = adapter_ref._resolve_local_windows_token_headers()
          if local_hdrs or adapter_ref._explicit_config_path:
            return local_hdrs
        # pylint: enable=protected-access
        env_headers = super()._loopback_auth_headers(port)
        if env_headers:
          return env_headers
        # pylint: disable-next=protected-access
        if adapter_ref._config.is_local_windows:
          # pylint: disable-next=protected-access
          return adapter_ref._resolve_local_windows_token_headers()
        return {}

    return _GemCadCloudtopSession

  def _make_xbox_session_subclass(self, base_cls: type[Any]) -> type[Any]:
    """Builds an XBox-isolated subclass of `SolidWorksStatefulSession`."""
    sw_mod = self._sw_mod

    class _GemCadXboxSession(_GemCadSessionMixin, base_cls):  # type: ignore[valid-type,misc]
      """Isolated XBox (`28766..28769`) session using `/tmp/sw_xbox_...`."""

      _sw_mod = sw_mod

      def _ensure_ssh_port_forwards(self) -> None:
        return

      def ensure_leased(self, lease_timeout_s: float | None = None) -> int:
        os.makedirs(XBOX_LOCK_DIR, exist_ok=True)
        orig_lock_dir = sw_mod.LOCK_DIR
        orig_verify = sw_mod.verify_native_solidworks_bytes
        sw_mod.LOCK_DIR = XBOX_LOCK_DIR
        sw_mod.verify_native_solidworks_bytes = verify_sw_2024_or_2025_bytes
        try:
          return super().ensure_leased(lease_timeout_s=lease_timeout_s)
        finally:
          sw_mod.LOCK_DIR = orig_lock_dir
          sw_mod.verify_native_solidworks_bytes = orig_verify

    return _GemCadXboxSession

  def _autosave_and_close(self, session_obj: Any) -> str:
    """Saves isolated worker doc and releases lock in <3s (never touching attached user sessions)."""
    try:
      session_obj._load_attachment_state()  # pylint: disable=protected-access
    except Exception:  # pylint: disable=broad-exception-caught
      pass
    if int(getattr(session_obj, "_attached_sw_pid", 0) or 0) > 0:
      try:
        session_obj.close(skip_remote=True)
      except TypeError:
        session_obj.close()
      except Exception:  # pylint: disable=broad-exception-caught
        pass
      return ""

    port = getattr(session_obj, "_leased_port", None)
    saved_remote = ""
    if port is not None:
      # Fast health pre-check (<0.5s): skip remote save/close when worker is
      # busy or unreachable instead of waiting 25s + 15s on stalled sockets.
      health = _http_get_health(int(port), timeout_s=0.5)
      worker_idle = health.get("status") == "ok" and not bool(
          health.get("busy", False)
      )
      if worker_idle:
        rem_dir = getattr(session_obj, "_remote_session_dir", "")
        autosave_code = script_loader.render_python_script(
            "sw_autosave_and_close.py",
            config={"rem_dir": rem_dir},
            subdir="remote_scripts",
            anchor_file=__file__,
            pass_globals=True,
        )
        try:
          resp = session_obj._http_post_json(  # pylint: disable=protected-access
              port,
              "/exec",
              {
                  "python_code": autosave_code,
                  "close_all_before": False,
                  "preload_sw_helpers": False,
                  "allow_no_sw": True,
                  "bind_existing_if_open": False,
                  "_raw_worker_exec": True,
                  "timeout_s": 2.0,
              },
              timeout_s=2.0,
          )
          res_dict = resp.get("result")
          if isinstance(res_dict, dict) and res_dict.get("autosaved_path"):
            saved_remote = str(res_dict["autosaved_path"])
            setattr(session_obj, "_last_saved_remote_cad_path", saved_remote)
        except Exception:  # pylint: disable=broad-exception-caught
          saved_remote = ""
    try:
      session_obj.close(skip_remote=True)
    except TypeError:
      try:
        session_obj.close()
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    except Exception:  # pylint: disable=broad-exception-caught
      pass
    return saved_remote

  def _release_conversation(
      self,
      conversation_id: str,
      *,
      save_before_release: bool,
  ) -> dict[str, Any]:
    managed = self._sessions.get(conversation_id)
    if managed is None:
      return {"conversation_id": conversation_id, "was_leased": False}
    was_leased = getattr(managed.session, "_leased_port", None) is not None
    autosaved = ""
    if was_leased and save_before_release:
      autosaved = self._autosave_and_close(managed.session)
    else:
      try:
        managed.session.close()
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    return {
        "conversation_id": conversation_id,
        "was_leased": was_leased,
        "autosaved_remote_path": autosaved,
    }

  def _probe_pool(
      self,
      *,
      ports: Sequence[int],
      lock_dir: str,
      own_slot: int | None,
      include_ssh_socket: bool = False,
      gemcad_slots_by_conv: Mapping[int, str] | None = None,
  ) -> dict[str, Any]:
    """Probes worker slots without blocking active eval runs."""
    slots: list[dict[str, Any]] = []
    free_healthy = 0
    conv_map = dict(gemcad_slots_by_conv or {})
    port_list = [int(p) for p in ports]
    health_list = adapter_transport.probe_ports_health_parallel(
        port_list, timeout_s=1.2, health_fn=_http_get_health
    )
    for idx, (port, health) in enumerate(
        zip(port_list, health_list, strict=True)
    ):
      is_own = own_slot is not None and idx == own_slot
      sibling_conv = conv_map.get(idx, "")
      locked_other = False if is_own else _probe_slot_lock_held(lock_dir, idx)
      ok = health.get("status") == "ok"
      busy = bool(health.get("busy", False))
      if ok and not busy and not locked_other:
        free_healthy += 1
      slot_entry: dict[str, Any] = {
          "slot": idx,
          "local_port": port,
          "status": health.get("status", "unknown"),
          "sw_pid": health.get("sw_pid", 0),
          "sw_revision": health.get("sw_revision", ""),
          "bridge_only": bool(health.get("bridge_only", False)),
          "busy_executing": busy,
          "leased_by_gemcad": is_own or bool(sibling_conv),
          "leased_by_other_eval_or_session": locked_other,
          "jobs_completed": health.get("jobs_completed", 0),
      }
      if sibling_conv:
        slot_entry["leased_by_gemcad_conversation"] = sibling_conv
      slots.append(slot_entry)
    info: dict[str, Any] = {
        "windows_host": self._config.windows_host,
        "is_local_windows": bool(self._config.is_local_windows),
        "execution_mode": (
            "local_windows_direct_com"
            if self._config.is_local_windows
            else "remote_ssh_tunnel"
        ),
        "lock_dir": lock_dir,
        "available_slots_count": free_healthy,
        "total_slots": len(ports),
        "slots": slots,
    }
    if include_ssh_socket:
      sock_path = self._config.ssh_control_socket
      info["ssh_control_socket"] = sock_path
      info["ssh_socket_active"] = bool(sock_path and os.path.exists(sock_path))
    return info

  def _extract_missing_solver_binaries(
      self,
      tool_name: str,
      result: Mapping[str, Any],
  ) -> list[str]:
    """Detects whether a tool response hit missing client Simulation solver binaries."""
    missing: list[str] = []
    candidate_dicts: list[Mapping[str, Any]] = [result]
    for sub_key in (
        "cosmos_fea_result",
        "result",
        "entitlement_and_audit",
        "session_state",
    ):
      sub_val = result.get(sub_key)
      if isinstance(sub_val, Mapping):
        candidate_dicts.append(sub_val)

    for cand in candidate_dicts:
      if cand.get("solver_status") == "UNAVAILABLE_SOLVER_MSI" or str(
          cand.get("solver_backend") or ""
      ).startswith("missing_client_solver_msi"):
        for b in cand.get("missing_solver_binaries") or ():
          if b and str(b) not in missing:
            missing.append(str(b))
        if not missing:
          missing.append("hstar.exe")

      if tool_name == "sw_addin_and_entitlement_audit":
        caps = cand.get("client_capabilities")
        if isinstance(caps, Mapping):
          sim_tier = caps.get("simulation_tier")
          ents = (
              sim_tier.get("study_entitlements")
              if isinstance(sim_tier, Mapping)
              else None
          )
          if isinstance(ents, Mapping):
            for st_info in ents.values():
              if (
                  isinstance(st_info, Mapping)
                  and st_info.get("solver_backend_when_called")
                  == "missing_client_solver_msi"
              ):
                for b in st_info.get("missing_solver_binaries") or ():
                  if b and str(b) not in missing:
                    missing.append(str(b))
    return missing

  def _build_alternate_backend_solver_hint(
      self,
      active_backend: str,
      missing_binaries: Sequence[str],
  ) -> dict[str, Any]:
    """Builds non-intrusive cross-backend guidance when a client lacks solver MSI binaries."""
    missing_list = [str(b) for b in missing_binaries if b]
    if adapter_transport._is_external_mode():  # pylint: disable=protected-access
      return {
          "active_backend": (
              "local" if active_backend == "cloudtop" else active_backend
          ),
          "missing_solver_binaries": missing_list,
          "recommended_action": (
              "Install the missing SOLIDWORKS Simulation solver binaries on"
              " the remote Windows workstation and retry."
          ),
          "prohibited_workarounds": (
              "NEVER substitute custom Python FEM/FV PDE solvers or"
              " CreateImportedResultsPlot surrogates."
          ),
      }
    if active_backend != "cloudtop":
      return {
          "active_backend": active_backend,
          "missing_solver_binaries": missing_list,
          "prohibited_workarounds": (
              "NEVER substitute custom Python FEM/FV PDE solvers or "
              "CreateImportedResultsPlot surrogates."
          ),
      }

    xbox_pool = self._probe_pool(
        ports=self._xbox_ports,
        lock_dir=XBOX_LOCK_DIR,
        own_slot=None,
        include_ssh_socket=False,
    )
    online_slots = [
        s for s in xbox_pool.get("slots", []) if s.get("status") == "ok"
    ]
    free_slots = int(xbox_pool.get("available_slots_count", 0))
    leased_other = sum(
        1 for s in online_slots if s.get("leased_by_other_eval_or_session")
    )
    revs = sorted({
        str(s.get("sw_revision")) for s in online_slots if s.get("sw_revision")
    })

    if online_slots and free_slots > 0:
      rec_action = (
          "XBox backend"
          f" (127.0.0.1:{self._xbox_ports[0]}..{self._xbox_ports[-1]},"
          f" SOLIDWORKS revision {', '.join(revs) or '2025'}) has {free_slots}"
          " idle unlocked worker slot(s) online with full Simulation solvers"
          " installed. Call gemcad_session(action='switch_backend',"
          " backend='xbox') to run native COSMOSWorks RunAnalysis()"
          " immediately, or ask the user to enable docs.local on"
          " their Cloudtop and call"
          " gemcad_setup(install_missing_solvers=True)."
      )
    elif online_slots:
      rec_action = (
          f"XBox backend ({len(online_slots)} SOLIDWORKS"
          f" {', '.join(revs) or '2025'} workers online with full Simulation"
          " solvers) is currently leased by an active evaluation"
          f" ({leased_other}/{len(online_slots)} slots locked). Do NOT steal"
          " busy eval locks without user confirmation: ask the user whether to"
          " wait for a free XBox slot or enable docs.local on"
          " Cloudtop and call gemcad_setup(install_missing_solvers=True)."
      )
    else:
      rec_action = (
          "XBox backend is not currently online. Ask the user to enable "
          "docs.local on their Windows Cloudtop and run "
          "gemcad_setup(install_missing_solvers=True) to install the missing "
          "SOLIDWORKS Simulation MSI solver binaries."
      )

    return {
        "alternate_backend": "xbox",
        "xbox_online_workers": len(online_slots),
        "xbox_available_unlocked_slots": free_slots,
        "xbox_leased_by_other_eval_slots": leased_other,
        "xbox_sw_revisions": revs,
        "missing_solver_binaries_on_cloudtop": missing_list,
        "switch_command": (
            "gemcad_session(action='switch_backend', backend='xbox')"
        ),
        "cloudtop_permanent_fix_command": (
            "gemcad_setup(install_missing_solvers=True)"
        ),
        "recommended_action": rec_action,
        "prohibited_workarounds": (
            "NEVER substitute custom Python FEM/FV PDE solvers or "
            "CreateImportedResultsPlot surrogates."
        ),
    }
