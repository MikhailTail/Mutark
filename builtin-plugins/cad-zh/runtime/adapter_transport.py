"""Shared transport, file-lock, health-probe, and shim helpers for GemCAD adapters.

Centralizes pure-stdlib cross-platform boilerplate previously duplicated across
`nx_adapter`, `allegro_adapter`, `creo_adapter`, `catia_adapter`,
`autodesk_adapter`, and `solidworks_adapter` while keeping each adapter's domain
logic flat and mock-compatible.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
import contextlib
import dataclasses
import datetime
import functools
import importlib
import importlib.util
import inspect
import json
import logging as std_logging
import math
import ntpath
import os
import pathlib
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types as py_types
from typing import Any
import urllib.error
import urllib.request

import adapter_protocol
import corp_overlay
import gemcad_uplink
import registry
import transport_backends
import windows_bootstrap
from cad_checks import script_preflight

_fcntl: Any = None
_msvcrt: Any = None
try:
  _fcntl = importlib.import_module("fcntl")
except ImportError:
  pass

try:
  _msvcrt = importlib.import_module("msvcrt")
except ImportError:
  pass


def _is_external_mode() -> bool:
  """Returns True when running in external (non-corporate) mode.

  Delegates to `corp_overlay.is_external_mode()`: True when
  `GEMCAD_EXTERNAL_MODE` is truthy or the internal corp overlay package cannot
  be imported. When `corp_overlay` itself cannot be imported, falls back to
  checking `GEMCAD_EXTERNAL_MODE` or absence of the `corp_transport` overlay so
  every helper and `select_transport_backend()` still agree.

  Use this instead of `transport_backends.is_external_mode()`, which reads only
  the env flag and would leave remediation out of sync with the selected
  transport when the overlay is absent.
  """
  if corp_overlay is not None:
    return bool(corp_overlay.is_external_mode())
  return (
      transport_backends.is_external_mode()
      or transport_backends.try_load_corp_transport_overlay() is None
  )


def is_external_mode() -> bool:
  """Public wrapper around `_is_external_mode` for cross-module callers."""
  return _is_external_mode()


_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_DEAD_CONTROL_SOCKET_MARKERS: tuple[str, ...] = (
    "control socket connect",
    "no such file",
    "connection refused",
)
_SSH_NOISE_LINE_TOKENS: tuple[str, ...] = (
    windows_bootstrap._SSH_NOISE_LINE_TOKENS  # pylint: disable=protected-access
)
sanitize_ssh_error_detail = windows_bootstrap.sanitize_ssh_error_detail


def select_transport_backend(
    config: Any = None,
    *,
    os_name: str | None = None,
    external_mode: bool | None = None,
) -> transport_backends.TransportBackend:
  """Selects the active 3-layer connectivity backend for `config`."""
  eff_external = (
      _is_external_mode() if external_mode is None else bool(external_mode)
  )
  return transport_backends.select_transport_backend(
      config=config,
      os_name=os_name,
      external_mode=eff_external,
  )


def apply_linux_cert_remediation(
    payload: dict[str, Any],
    tun: Mapping[str, Any] | None,
    *,
    host_label: str = "",
    adapter_name: str = "",
) -> dict[str, Any]:
  """Propagates tunnel diagnostics and mode-appropriate SSH remediation."""
  if not isinstance(tun, Mapping):
    return payload
  if tun.get("mode") and "tunnel_mode" not in payload:
    payload["tunnel_mode"] = str(tun["mode"])
  raw_errors = [
      sanitize_ssh_error_detail(str(err))
      for err in tun.get("errors") or []
      if str(err or "").strip()
  ]
  clean_errors = [err for err in raw_errors if err]
  if clean_errors and "tunnel_errors" not in payload:
    payload["tunnel_errors"] = clean_errors

  if _is_external_mode():
    payload.pop("needs_linux_cert", None)
    payload.pop("linux_cert_command", None)
    payload.pop("linux_cert_remediation", None)
    payload.pop("windows_reconnect_command", None)
    if tun.get("needs_linux_cert") or tun.get("needs_ssh_auth"):
      eff_host = (
          host_label
          or str(payload.get("windows_host") or tun.get("windows_host") or "")
          or "<ssh-host>"
      )
      detail = clean_errors[0] if clean_errors else "SSH authentication failed"
      ssh_rem = (
          transport_backends.StandardSshTransport().build_auth_remediation(
              adapter_name=adapter_name,
              host=eff_host,
              detail=detail,
          )
      )
      payload["needs_ssh_auth"] = True
      payload["remediation"] = ssh_rem
      payload["error"] = ssh_rem
    return payload

  if not tun.get("needs_linux_cert"):
    return payload
  cert_cmd = str(tun.get("linux_cert_command") or "rw").strip() or "rw"
  cert_rem = str(
      tun.get("linux_cert_remediation")
      or "Run `rw` (or `ssh_agent`) in your Linux Cloudtop terminal to refresh your CorpSSH certificate."
  ).strip()
  payload["needs_linux_cert"] = True
  payload["linux_cert_command"] = cert_cmd
  payload["linux_cert_remediation"] = cert_rem
  eff_host = (
      host_label
      or str(payload.get("windows_host") or tun.get("windows_host") or "")
      or "your Windows Cloudtop"
  )
  detail = clean_errors[0] if clean_errors else "Permission denied (publickey)"
  setup_hint = (
      f" (or gemcad_setup(adapter={adapter_name!r}))" if adapter_name else ""
  )
  payload["remediation"] = (
      f"{cert_rem} (Or run `gemcad-connect` on Windows for Uplink-only"
      f" mode{setup_hint}.)"
  )
  payload["error"] = (
      f"SSH to {eff_host} failed ({detail}) because your Linux Cloudtop"
      f" CorpSSH certificate is missing or expired. {cert_rem} (Or run"
      " `gemcad-connect` on Windows for Uplink-only mode.)"
  )
  return payload


DEFAULT_IDLE_RELEASE_S = 600.0
DEFAULT_AUTO_DEPLOY_FAIL_COOLDOWN_S = 60.0
DEFAULT_WINDOWS_PROVISIONER_SCRIPT = "gemcad/provision_multicad_windows.ps1"
_HEAD_HARNESS_ROOT = registry.PIPER_HEAD_TOOL_HARNESS_ROOT


def resolve_function_call_timeout_seconds(default: int = 3600) -> int:
  """Resolves Antigravity function_call_timeout_seconds from env or default.

  Args:
    default: Fallback timeout in seconds when env override is unset or invalid.

  Returns:
    Positive timeout in seconds.
  """
  raw = os.environ.get("GEMCAD_FUNCTION_CALL_TIMEOUT_SECONDS", "").strip()
  if raw:
    try:
      val = int(float(raw))
      if val > 0:
        return val
    except ValueError:
      pass
  return default


def try_flock_nb(fd: Any) -> bool:
  """Acquires a non-blocking exclusive file lock across POSIX and Windows.

  Args:
    fd: Open file-like object supporting `fileno()`.

  Returns:
    True if the exclusive non-blocking lock was acquired, False if held.
  """
  if _fcntl is not None:
    try:
      _fcntl.flock(fd.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
      return True
    except (BlockingIOError, OSError):
      return False
  if _msvcrt is not None:
    try:
      fd.seek(0, os.SEEK_END)
      if fd.tell() == 0:
        fd.write("0")
        fd.flush()
      fd.seek(0)
      _msvcrt.locking(fd.fileno(), _msvcrt.LK_NBLCK, 1)
      return True
    except OSError:
      return False
  return True


def funlock(fd: Any) -> None:
  """Releases an advisory file lock across POSIX and Windows.

  Args:
    fd: Open file-like object previously locked with `try_flock_nb`.
  """
  if _fcntl is not None:
    try:
      _fcntl.flock(fd.fileno(), _fcntl.LOCK_UN)
    except OSError:
      pass
    return
  if _msvcrt is not None:
    try:
      fd.seek(0)
      _msvcrt.locking(fd.fileno(), _msvcrt.LK_UNLCK, 1)
    except OSError:
      pass


def pool_lock_dir(suite: str, backend: str = "cloudtop") -> str:
  """Returns the platform-specific worker-pool lock directory for a suite.

  Args:
    suite: Lowercase suite slug (e.g. `"nx"`, `"creo"`, `"allegro"`).
    backend: Execution backend (`"cloudtop"` or `"xbox"`).

  Returns:
    Absolute lock directory path under `tempfile.gettempdir()` on Windows or
    `/tmp` on POSIX.
  """
  suffix = (
      f"{suite}_xbox_worker_pool_locks"
      if backend == "xbox"
      else f"{suite}_worker_pool_locks"
  )
  return (
      os.path.join(tempfile.gettempdir(), suffix)
      if os.name == "nt"
      else f"/tmp/{suffix}"
  )


def best_effort_daemon_detach(
    rpc_fn: Callable[..., Any],
    payload: Mapping[str, Any] | None = None,
    *,
    suite_label: str = "",
    timeout_s: float = 4.0,
) -> tuple[bool, dict[str, Any]]:
  """Sends a best-effort `POST /detach` RPC to a Windows worker daemon.

  Args:
    rpc_fn: Session `_rpc(method, path, payload, timeout=...)` callable.
    payload: Optional JSON body dict sent to `/detach` (defaults to `{}`).
    suite_label: Short suite label used in debug logging on failures.
    timeout_s: Request timeout in seconds.

  Returns:
    Tuple `(daemon_detached, detach_resp)` where `daemon_detached` is True when
    the daemon returned `status == "ok"` and `http_code != 404`, and
    `detach_resp` is the returned dict (or `{}` on non-dict/error responses).
  """
  daemon_detached = False
  detach_resp: dict[str, Any] = {}
  label = f"{suite_label} " if suite_label else ""
  try:
    raw_resp = rpc_fn(
        "POST",
        "/detach",
        dict(payload) if payload is not None else {},
        timeout=timeout_s,
    )
    if isinstance(raw_resp, dict):
      detach_resp = raw_resp
      http_code = int(detach_resp.get("http_code") or 0)
      if detach_resp.get("status") == "ok" and http_code != 404:
        daemon_detached = True
  except urllib.error.HTTPError as exc:
    if exc.code != 404:
      std_logging.debug("Best-effort %s/detach failed: %s", label, exc)
  # Best-effort teardown must isolate arbitrary RPC/transport errors from the
  # local detach flow so caller state is still reset cleanly.
  except Exception as exc:  # pylint: disable=broad-exception-caught
    std_logging.debug("Best-effort %s/detach failed: %s", label, exc)
  return daemon_detached, detach_resp


def probe_slot_lock_held(
    lock_dir: str,
    slot_idx: int,
    port: int | None = None,
    *,
    filename_patterns: Sequence[str] | None = None,
    create_dir: bool = True,
) -> bool:
  """Returns True if another process holds the exclusive worker slot lock.

  Args:
    lock_dir: Directory containing slot `.lock` files.
    slot_idx: Zero-based worker slot index.
    port: Optional loopback port associated with the slot.
    filename_patterns: Optional explicit lock filenames to probe. Defaults to
      `(f"slot_{slot_idx}_{port}.lock", f"slot_{slot_idx}.lock")` when `port` is
      provided, or `(f"worker_slot_{slot_idx}.lock",)` otherwise.
    create_dir: Whether to create `lock_dir` if missing.

  Returns:
    True if any matching lock file is currently locked by another process.
  """
  if create_dir:
    os.makedirs(lock_dir, exist_ok=True)
  if filename_patterns is not None:
    candidates = tuple(filename_patterns)
  elif port is not None:
    candidates = (f"slot_{slot_idx}_{port}.lock", f"slot_{slot_idx}.lock")
  else:
    candidates = (f"worker_slot_{slot_idx}.lock",)

  for fname in candidates:
    lock_path = os.path.join(lock_dir, fname)
    if not os.path.exists(lock_path):
      continue
    try:
      with open(lock_path, "a+", encoding="utf-8") as fd:
        if not try_flock_nb(fd):
          return True
        funlock(fd)
    except OSError:
      continue
  return False


def is_loopback_port_open(port: int, timeout_s: float = 0.1) -> bool:
  """Checks whether a TCP server is accepting connections on `127.0.0.1:port`.

  Args:
    port: Loopback TCP port number.
    timeout_s: Socket connection timeout in seconds.

  Returns:
    True if the TCP handshake succeeds, False otherwise.
  """
  try:
    with socket.create_connection(
        ("127.0.0.1", int(port)), timeout=max(0.02, float(timeout_s))
    ):
      return True
  except OSError:
    return False


_read_loopback_token_file = transport_backends.read_loopback_token_file
loopback_auth_headers = transport_backends.loopback_auth_headers


def http_get_health(
    port: int,
    timeout_s: float = 1.5,
    *,
    opener: Any = None,
    tcp_connect_timeout_s: float | None = None,
    create_connection_fn: Callable[..., Any] | None = None,
    wrap_non_dict_raw: bool = False,
    headers: Mapping[str, str] | None = None,
    auth_env_keys: Sequence[str] | None = None,
) -> dict[str, Any]:
  """Queries loopback worker `GET http://127.0.0.1:<port>/health`.

  Args:
    port: Loopback worker port number.
    timeout_s: HTTP request timeout in seconds.
    opener: Optional `urllib.request.OpenerDirector` override (defaults to
      proxy-free `_LOOPBACK_OPENER`).
    tcp_connect_timeout_s: Optional pre-HTTP TCP fast-fail timeout in seconds.
    create_connection_fn: Optional `socket.create_connection` override
      (preserves adapter test patches).
    wrap_non_dict_raw: When True, wraps non-dict JSON payloads as `{"raw":
      payload}`; otherwise returns `{"status": "unreachable"}`.
    headers: Optional HTTP request headers mapping for authenticated `/health`
      endpoints; sends a plain-URL `GET` when `None` or empty.
    auth_env_keys: Optional ordered token env var names used when `headers` is
      `None`.

  Returns:
    Parsed JSON health dictionary or `{"status": "unreachable", ...}`.
  """
  port_num = int(port)
  eff_timeout = max(0.05, float(timeout_s))
  if tcp_connect_timeout_s is not None:
    tcp_timeout = min(float(tcp_connect_timeout_s), eff_timeout)
    connector = (
        create_connection_fn
        if create_connection_fn is not None
        else socket.create_connection
    )
    try:
      with connector(("127.0.0.1", port_num), timeout=tcp_timeout):
        pass
    except OSError as exc:
      return {"status": "unreachable", "error": str(exc)}

  eff_opener = opener if opener is not None else _LOOPBACK_OPENER
  health_url = f"http://127.0.0.1:{port_num}/health"
  if headers is None:
    eff_headers = (
        loopback_auth_headers(env_keys=auth_env_keys)
        if auth_env_keys is not None
        else loopback_auth_headers()
    )
  else:
    eff_headers = headers
  target: str | urllib.request.Request = health_url
  if eff_headers:
    target = urllib.request.Request(
        health_url, headers=dict(eff_headers), method="GET"
    )
  try:
    with eff_opener.open(target, timeout=eff_timeout) as resp:
      status = getattr(resp, "status", 200)
      if status == 200:
        payload = json.loads(resp.read().decode("utf-8", "replace"))
        if isinstance(payload, dict):
          return payload
        if wrap_non_dict_raw:
          return {"raw": payload}
  except urllib.error.HTTPError as exc:
    out: dict[str, Any] = {
        "status": "unreachable",
        "error": str(exc),
        "http_status": int(getattr(exc, "code", 0) or 0),
    }
    try:
      raw_body = exc.read()
      if raw_body:
        parsed_body = json.loads(raw_body.decode("utf-8", "replace"))
        if isinstance(parsed_body, dict):
          body_status = str(parsed_body.get("status") or "").strip()
          if body_status:
            out["daemon_status"] = body_status
          if "daemon_version" in parsed_body:
            out["daemon_version"] = parsed_body["daemon_version"]
    except Exception:  # pylint: disable=broad-exception-caught
      pass
    return out
  except (OSError, ValueError, urllib.error.URLError) as exc:
    return {"status": "unreachable", "error": str(exc)}
  except Exception as exc:  # pylint: disable=broad-exception-caught
    return {"status": "unreachable", "error": str(exc)}
  return {"status": "unreachable"}


def probe_ports_health_parallel(
    ports: Sequence[int],
    timeout_s: float = 1.2,
    *,
    health_fn: Callable[[int, float], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
  """Queries loopback worker `/health` across all `ports` concurrently.

  Args:
    ports: Sequence of loopback worker ports.
    timeout_s: Per-port timeout in seconds.
    health_fn: Optional `(port, timeout_s) -> dict` callback (defaults to
      `http_get_health`).

  Returns:
    List of health dicts aligned 1:1 with `ports`.
  """
  fn = health_fn if health_fn is not None else http_get_health
  return registry.probe_ports_health_parallel(fn, ports, timeout_s=timeout_s)


def ensure_ssh_port_forwards(
    cfg: Any,
    local_ports: Sequence[int],
    remote_base_port: int,
    *,
    extra_port_pairs: Sequence[tuple[int, int]] = (),
    timeout_s: float = 4.0,
    skip_if_open_fn: Callable[[int], bool] | None = None,
    fail_fast_on_socket_err: bool = True,
    run_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
  """Adds `-O forward` port mappings on an active GemCAD SSH ControlMaster.

  Args:
    cfg: `GemCadConfig`-like object with `is_local_windows`, `windows_host`, and
      `ssh_control_socket`.
    local_ports: Local loopback ports mapped sequentially from
      `remote_base_port`.
    remote_base_port: Base remote Windows port for `local_ports[0]`.
    extra_port_pairs: Optional additional `(local_port, remote_port)` pairs.
    timeout_s: Per-`ssh` command timeout in seconds.
    skip_if_open_fn: Optional predicate returning True when a local port is
      already open and does not need a fresh `-O forward`.
    fail_fast_on_socket_err: Whether to stop forwarding remaining ports if SSH
      reports a missing/refused control socket.
    run_fn: Optional `subprocess.run` replacement (preserves adapter test
      patches).

  Returns:
    Summary dict with `forwarded`, `ports` (or `reason`), `socket`, and
    optional `timed_out`.
  """
  raw_host = str(getattr(cfg, "windows_host", "") or "")
  if getattr(cfg, "is_local_windows", False) or not raw_host.strip():
    return {"forwarded": False, "reason": "local_or_unconfigured"}
  if _is_external_mode():
    return transport_backends.StandardSshTransport().ensure_port_forwards(
        cfg,
        local_ports,
        remote_base_port,
        extra_port_pairs=extra_port_pairs,
        timeout_s=timeout_s,
        skip_if_open_fn=skip_if_open_fn,
        fail_fast_on_socket_err=fail_fast_on_socket_err,
        run_fn=run_fn,
    )
  try:
    host = transport_backends.validate_ssh_host(raw_host)
  except ValueError as exc:
    return {"forwarded": False, "reason": "invalid_host", "error": str(exc)}
  sock = os.path.expanduser(getattr(cfg, "ssh_control_socket", "") or "")
  if not sock or not os.path.exists(sock):
    return {
        "forwarded": False,
        "reason": "control_socket_missing",
        "socket": sock,
    }
  runner = run_fn if run_fn is not None else subprocess.run
  pairs: list[tuple[int, int]] = [
      (int(lport), int(remote_base_port) + idx)
      for idx, lport in enumerate(local_ports)
  ]
  pairs.extend((int(lp), int(rp)) for lp, rp in extra_port_pairs)

  forwarded: list[int] = []
  timed_out = False
  for lport, rport in pairs:
    if skip_if_open_fn is not None and skip_if_open_fn(lport):
      forwarded.append(lport)
      continue
    try:
      proc = runner(
          [
              "ssh",
              "-F",
              "/dev/null",
              "-S",
              sock,
              "-o",
              "ControlMaster=no",
              "-o",
              "BatchMode=yes",
              "-O",
              "forward",
              "-L",
              f"127.0.0.1:{lport}:127.0.0.1:{rport}",
              "--",
              host,
          ],
          check=False,
          capture_output=True,
          text=True,
          timeout=timeout_s,
      )
    except subprocess.TimeoutExpired:
      timed_out = True
      break
    except (OSError, subprocess.SubprocessError):
      break
    if proc.returncode == 0:
      forwarded.append(lport)
    elif fail_fast_on_socket_err:
      err_low = f"{proc.stderr or ''} {proc.stdout or ''}".lower()
      if any(marker in err_low for marker in _DEAD_CONTROL_SOCKET_MARKERS):
        break

  out: dict[str, Any] = {
      "forwarded": bool(forwarded),
      "ports": forwarded,
      "socket": sock,
  }
  if timed_out:
    out["timed_out"] = True
  return out


def install_standalone_import_shims(logger_name: str) -> None:
  """Installs minimal `absl` and `host_sdk` shims when running outside Blaze.

  Args:
    logger_name: Python logger name (e.g., `"gemcad.nx"`) backing the fallback
      `absl.logging` module.
  """
  if "absl" not in sys.modules:
    try:
      importlib.import_module("absl.logging")
    except ImportError:
      absl_pkg = py_types.ModuleType("absl")
      absl_log = py_types.ModuleType("absl.logging")
      logger = std_logging.getLogger(logger_name)
      for attr in ("info", "warning", "error", "debug", "exception"):
        setattr(absl_log, attr, getattr(logger, attr))
      setattr(absl_pkg, "logging", absl_log)
      sys.modules["absl"] = absl_pkg
      sys.modules["absl.logging"] = absl_log

  sdk_mod_name = "_unused_pkg.third_party.host_sdk.sdk.py"
  if f"{sdk_mod_name}.types" not in sys.modules:
    try:
      importlib.import_module(f"{sdk_mod_name}.types")
    except ImportError:
      parts = ["_unused_pkg", "third_party", "host_sdk", "sdk", "py"]
      accum = ""
      parent_mod: py_types.ModuleType | None = None
      for part in parts:
        accum = f"{accum}.{part}" if accum else part
        mod = sys.modules.get(accum)
        if mod is None:
          mod = py_types.ModuleType(accum)
          mod.__path__ = []  # type: ignore[attr-defined]
          sys.modules[accum] = mod
        if parent_mod is not None:
          setattr(parent_mod, part, mod)
        parent_mod = mod

      types_mod = py_types.ModuleType(f"{sdk_mod_name}.types")

      @dataclasses.dataclass
      class _CustomizationSpecStub:
        provider_name: str = ""
        tools: Sequence[Callable[..., Any]] = ()
        strict_argument_validation: bool = False
        function_call_timeout_seconds: int = dataclasses.field(
            default_factory=resolve_function_call_timeout_seconds
        )

      setattr(types_mod, "CustomizationSpec", _CustomizationSpecStub)
      sys.modules[f"{sdk_mod_name}.types"] = types_mod
      if parent_mod is not None:
        setattr(parent_mod, "types", types_mod)


def default_scratch_dir(
    conversation_id: str,
    suite_prefix: str,
    backend: str,
    *,
    fallback_prefix: str = "",
    prefer_brain_dir: bool = False,
) -> str:
  """Resolves an owner-only (`0700`) non-CitC scratch directory for a session.

  Args:
    conversation_id: Conversation or run identifier.
    suite_prefix: Suite slug (e.g., `"nx"`, `"allegro"`, `"solidworks"`).
    backend: Execution backend slug (e.g., `"cloudtop"`, `"xbox"`).
    fallback_prefix: Optional temp-dir prefix on fallback (defaults to
      `f"gemcad_{suite_prefix}_{backend}_"`).
    prefer_brain_dir: When True (SolidWorks), prefers `${GEMCAD_DATA_DIR}`,
      `${ANTIGRAVITY_PLUGIN_DATA}`, or `${PLUGIN_DATA}` scratch when set, then
      falls back to `gemcad_scratch_<uid>`; otherwise uses
      `gemcad_workspaces_<uid>` with a 24-char sanitized conversation slug.

  Returns:
    Absolute path to an existing owner-only scratch directory.
  """
  eff_prefix = fallback_prefix or f"gemcad_{suite_prefix}_{backend}_"
  if prefer_brain_dir:
    safe_conv = _SAFE_ID_RE.sub("_", conversation_id.strip()) or "default"
    plugin_data = (
        os.environ.get("GEMCAD_DATA_DIR", "").strip()
        or os.environ.get("ANTIGRAVITY_PLUGIN_DATA", "").strip()
        or os.environ.get("PLUGIN_DATA", "").strip()
    )
    if plugin_data:
      data_scratch = pathlib.Path(plugin_data).expanduser() / "scratch"
      return registry.ensure_owner_only_scratch_tree(
          str(data_scratch),
          (safe_conv, f"{suite_prefix}_{backend}"),
          fallback_prefix=eff_prefix,
      )
    uid_raw = (
        str(os.getuid())
        if hasattr(os, "getuid")
        else (os.environ.get("USERNAME") or os.environ.get("USER") or "user")
    )
    uid_tag = _SAFE_ID_RE.sub("_", uid_raw).strip("_") or "user"
    fallback_root = (
        pathlib.Path(tempfile.gettempdir()) / f"gemcad_scratch_{uid_tag}"
    )
    return registry.ensure_owner_only_scratch_tree(
        str(fallback_root),
        (safe_conv, f"{suite_prefix}_{backend}"),
        fallback_prefix=eff_prefix,
    )

  safe_conv = _SAFE_ID_RE.sub("_", conversation_id.strip())[:24] or "default"
  uid_raw = (
      str(os.getuid())
      if hasattr(os, "getuid")
      else (os.environ.get("USERNAME") or os.environ.get("USER") or "user")
  )
  uid_tag = _SAFE_ID_RE.sub("_", uid_raw).strip("_") or "user"
  user_root = os.path.join(
      tempfile.gettempdir(), f"gemcad_workspaces_{uid_tag}"
  )
  return registry.ensure_owner_only_scratch_tree(
      user_root,
      (safe_conv, f"{suite_prefix}_{backend}"),
      fallback_prefix=eff_prefix,
  )


def discover_stateful_tools_path(
    tools_filename: str,
    *,
    env_var: str,
    explicit_path: str = "",
    caller_file: str = __file__,
    source_json_key: str = "",
    prefer_plugin_runtime_first: bool = False,
) -> pathlib.Path | None:
  """Locates a suite `*_stateful_tools.py` across workspace, depot, and runtime.

  Args:
    tools_filename: Target filename under `tool_harness/` (for example,
      `"nx_stateful_tools.py"`).
    env_var: Environment variable checked when `explicit_path` is empty.
    explicit_path: Optional explicit filesystem path override.
    caller_file: Calling adapter `__file__` path for sibling lookup.
    source_json_key: Optional key inside `~/.gemini/.../source.json` holding a
      cached path to the tools file.
    prefer_plugin_runtime_first: When True, checks the installed plugin runtime
      directory before local `here/runtime` and `here` fallbacks.

  Returns:
    Resolved `pathlib.Path` when a candidate file exists, or `None` if no
    matching file is found.
  """
  explicit_cands: list[pathlib.Path] = []
  env_tool = explicit_path or os.environ.get(env_var, "")
  if env_tool.strip():
    explicit_cands.append(pathlib.Path(env_tool.strip()).expanduser())

  env_bench = os.environ.get("GEMCAD_BENCHMARK_DIR", "").strip()
  if env_bench:
    explicit_cands.append(
        pathlib.Path(env_bench).expanduser() / "tool_harness" / tools_filename
    )

  if _is_external_mode():
    here_ext = pathlib.Path(caller_file).resolve().parent
    for cand in (
        *explicit_cands,
        here_ext / "tool_harness" / tools_filename,
        here_ext / tools_filename,
        here_ext / "runtime" / tools_filename,
        here_ext.parent / "tool_harness" / tools_filename,
    ):
      try:
        if cand.is_file():
          return cand
      except OSError:
        continue
    return None

  ws_cands: list[pathlib.Path] = []
  here_raw = pathlib.Path(caller_file).parent
  ws_cands.append(here_raw.parent / "tool_harness" / tools_filename)

  cwd_cands: list[pathlib.Path] = []
  pwd_env = os.environ.get("PWD", "")
  if pwd_env:
    cwd_cands.append(pathlib.Path(pwd_env))
  try:
    cwd_cands.append(pathlib.Path(os.getcwd()))
  except OSError:
    pass
  for cwd_cand in cwd_cands:
    try:
      if not str(cwd_cand):
        continue
      for ancestor in (cwd_cand, *cwd_cand.parents):
        if ancestor.name == "google3":
          ws_cands.append(
              ancestor
              / "prototypes"
              / "projects"
              / "physical_engineering"
              / "tool_harness"
              / tools_filename
          )
          break
    except OSError:
      pass

  here = pathlib.Path(caller_file).resolve().parent
  ws_cands.append(here.parent / "tool_harness" / tools_filename)

  fallback_cands: list[pathlib.Path] = []
  if source_json_key:
    src_ptr = (
        pathlib.Path.home()
        / ".gemini"
        / "config"
        / "plugins"
        / "gemcad"
        / "source.json"
    )
    if src_ptr.is_file():
      try:
        ptr = json.loads(src_ptr.read_text(encoding="utf-8"))
        if isinstance(ptr, dict) and ptr.get(source_json_key):
          fallback_cands.append(pathlib.Path(str(ptr[source_json_key])))
      except (OSError, ValueError):
        pass

  plugin_runtime_cand = (
      pathlib.Path.home()
      / ".gemini"
      / "config"
      / "plugins"
      / "gemcad"
      / "runtime"
      / tools_filename
  )
  if prefer_plugin_runtime_first:
    fallback_cands.extend([
        plugin_runtime_cand,
        here / "tool_harness" / tools_filename,
        here / "runtime" / tools_filename,
        here / tools_filename,
    ])
  else:
    fallback_cands.extend([
        here / "tool_harness" / tools_filename,
        here / tools_filename,
        here / "runtime" / tools_filename,
        plugin_runtime_cand,
    ])

  head_path = _HEAD_HARNESS_ROOT / tools_filename
  return registry.select_freshest_tool_path(
      explicit_cands, ws_cands, head_path, fallback_cands
  )


def load_stateful_tools_module(
    module_stem: str,
    *,
    discover_fn: Callable[[str], pathlib.Path | None],
    logger_name: str,
    explicit_path: str = "",
    force_reload: bool = False,
    dynamic_module_name: str = "",
    check_workspace_first: bool = False,
    validate_runfiles_mod: Callable[[Any], bool] | None = None,
) -> tuple[Any, str]:
  """Loads `tool_harness.<module_stem>` via Blaze runfiles or on-disk file.

  Args:
    module_stem: Module basename without `.py` (e.g., `"nx_stateful_tools"`).
    discover_fn: Path discovery function accepting `explicit_path`.
    logger_name: Fallback logger name for standalone import shims.
    explicit_path: Optional explicit filesystem path override.
    force_reload: When True, loads directly from disk even if already imported.
    dynamic_module_name: Module name registered in `sys.modules` for dynamic
      loads; defaults to `f"_gemcad_dynamic_{module_stem}"`.
    check_workspace_first: When True, checks `discover_fn` first and prefers
      Blaze runfiles only when no non-snapshot workspace file is found.
    validate_runfiles_mod: Optional predicate that must return True for an
      imported runfiles module to be accepted.

  Returns:
    Tuple of `(loaded_module, source_path_description)`.

  Raises:
    RuntimeError: If the stateful tools module cannot be located or loaded.
  """
  full_g3_mod = (
      "google3.learning.gemini.infotasks.physical_engineering."
      f"tool_harness.{module_stem}"
  )
  resolved: pathlib.Path | None = None
  if check_workspace_first:
    resolved = discover_fn(explicit_path)
    can_try_runfiles = (
        not explicit_path
        and not force_reload
        and (resolved is None or str(resolved).startswith("/nonexistent/files/"))
    )
  else:
    can_try_runfiles = not explicit_path and not force_reload

  if can_try_runfiles:
    try:
      mod = importlib.import_module(full_g3_mod)
      if validate_runfiles_mod is None or validate_runfiles_mod(mod):
        src_file = str(getattr(mod, "__file__", "google3_runfiles"))
        return mod, src_file
    except ImportError:
      pass

  install_standalone_import_shims(logger_name)
  if not check_workspace_first:
    resolved = discover_fn(explicit_path)
  if resolved is None:
    if check_workspace_first:
      try:
        mod = importlib.import_module(full_g3_mod)
        return mod, str(getattr(mod, "__file__", "google3_runfiles"))
      except ImportError as exc:
        raise RuntimeError(
            f"Could not locate `{module_stem}.py` in Google3 runfiles or"
            " plugin runtime directory."
        ) from exc
    raise RuntimeError(
        f"Could not locate `{module_stem}.py` in Google3 runfiles or"
        " plugin runtime directory."
    )

  mod_name = dynamic_module_name or f"_gemcad_dynamic_{module_stem}"
  spec = importlib.util.spec_from_file_location(mod_name, str(resolved))
  if spec is None or spec.loader is None:
    raise RuntimeError(f"Failed to create module spec for {resolved}")
  module = importlib.util.module_from_spec(spec)
  sys.modules[mod_name] = module
  spec.loader.exec_module(module)
  return module, str(resolved)


def unbiased_working_clock_s() -> float:
  """Returns monotonic seconds excluding Windows sleep/hibernate time."""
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


@dataclasses.dataclass
class ManagedPoolSession:
  """Tracks per-conversation Windows worker lease and idle state.

  Attributes:
    conversation_id: Active conversation or run identifier.
    backend: Execution backend (`"cloudtop"` or `"xbox"`).
    session: Bound suite stateful session instance.
    preferred_slot: Optional preferred 0-based worker slot (`-1` or `None` for
      auto-selection).
    last_used_monotonic: Working-clock timestamp (excluding Windows sleep) of
      the most recent tool call.
    idle_auto_released: True once idle reaping has released the worker lease.
    in_flight_calls: Number of tool invocations currently executing on this
      session (prevents idle reaping mid-call).
    kernel_client: Optional static `KernelClient` wrapping `session`.
  """

  conversation_id: str
  backend: str
  session: Any
  preferred_slot: int | None = -1
  last_used_monotonic: float = dataclasses.field(
      default_factory=unbiased_working_clock_s
  )
  idle_auto_released: bool = False
  in_flight_calls: int = 0
  _in_flight_lock: threading.Lock = dataclasses.field(
      default_factory=threading.Lock, repr=False, compare=False
  )
  kernel_client: adapter_protocol.KernelClient | None = None

  @contextlib.contextmanager
  def track_in_flight(self) -> Iterator[None]:
    """Marks a tool invocation active so idle reaping cannot close it mid-call."""
    with self._in_flight_lock:
      self.in_flight_calls += 1
      self.last_used_monotonic = unbiased_working_clock_s()
      self.idle_auto_released = False
    try:
      yield
    finally:
      with self._in_flight_lock:
        self.last_used_monotonic = unbiased_working_clock_s()
        self.in_flight_calls = max(0, self.in_flight_calls - 1)

  def try_reap_if_idle(
      self,
      *,
      idle_release_s: float,
      close_fn: Callable[[], None],
      is_active_fn: Callable[[], bool] | None = None,
  ) -> bool:
    """Atomically checks idle/in-flight state under lock and closes if idle."""
    with self._in_flight_lock:
      if self.in_flight_calls > 0:
        return False
      if is_active_fn is not None and not is_active_fn():
        return False
      if (
          unbiased_working_clock_s() - self.last_used_monotonic
      ) < idle_release_s:
        return False
      close_fn()
      self.idle_auto_released = True
      return True


def session_in_flight(managed: Any) -> contextlib.AbstractContextManager[None]:
  """Returns `managed.track_in_flight()` when available, else a no-op context."""
  track_fn = getattr(managed, "track_in_flight", None)
  return track_fn() if callable(track_fn) else contextlib.nullcontext()


def annotate_unreachable_session_payload(
    payload: dict[str, Any],
    *,
    adapter_name: str,
    windows_host: str = "",
    is_local_windows: bool = False,
    include_reconnect_when_paired: bool = True,
) -> dict[str, Any]:
  """Tags an unreachable session payload for unpaired Linux vs offline Windows.

  Args:
    payload: Mutable result dictionary (typically
      `status='worker_unreachable'`).
    adapter_name: Canonical suite adapter name (e.g. `'allegro'`, `'creo'`).
    windows_host: Configured remote Windows host, or empty when unpaired.
    is_local_windows: True when running natively inside a Windows host.
    include_reconnect_when_paired: When True and a remote Windows host is
      configured, sets `needs_ssh_reconnect=True`, `uplink_disconnected=True`,
      and `windows_reconnect_command='gemcad-connect'`.

  Returns:
    The updated `payload` dictionary.
  """
  clean_adapter = (adapter_name or "").strip().lower() or "solidworks"
  clean_host = (windows_host or "").strip()
  if _is_external_mode():
    payload.pop("windows_reconnect_command", None)
    payload.pop("uplink_disconnected", None)
    if is_local_windows:
      local_rem = transport_backends.LocalWindowsTransport().build_unreachable_remediation(
          adapter_name=clean_adapter
      )
      payload.setdefault("remediation", local_rem)
      return payload
    ssh_backend = transport_backends.StandardSshTransport()
    if not clean_host:
      payload["needs_setup"] = True
      payload["error_code"] = "needs_setup"
      payload.pop("needs_ssh_reconnect", None)
      setup_rem = ssh_backend.build_unreachable_remediation(
          adapter_name=clean_adapter, host=""
      )
      payload["remediation"] = setup_rem
      if payload.get("windows_host") == "localhost":
        payload["windows_host"] = ""
      cur_err = str(payload.get("error") or "").strip()
      if not cur_err or "gemcad-connect" in cur_err:
        payload["error"] = setup_rem
      return payload
    if include_reconnect_when_paired:
      payload["needs_ssh_reconnect"] = True
      payload.setdefault(
          "remediation",
          ssh_backend.build_unreachable_remediation(
              adapter_name=clean_adapter, host=clean_host
          ),
      )
    return payload
  if not is_local_windows and not clean_host:
    payload["needs_setup"] = True
    payload["error_code"] = "needs_setup"
    payload.pop("needs_ssh_reconnect", None)
    payload.pop("uplink_disconnected", None)
    payload.pop("windows_reconnect_command", None)
    setup_remediation = (
        f"No Windows workstation is paired yet for {clean_adapter}. Ask for the"
        " user's Windows Cloudtop name (docs.local) or have them run"
        " `gemcad-connect` on a gWindows workstation, then call"
        f" gemcad_setup(adapter={clean_adapter!r},"
        " workstation='<windows-host>')."
    )
    payload["remediation"] = setup_remediation
    if payload.get("windows_host") == "localhost":
      payload["windows_host"] = ""
    cur_err = str(payload.get("error") or "").strip()
    if not cur_err or "gemcad-connect" in cur_err:
      payload["error"] = setup_remediation
    if "note" in payload and "gemcad-connect" in str(payload.get("note") or ""):
      payload["note"] = setup_remediation
    return payload
  if not is_local_windows and clean_host and include_reconnect_when_paired:
    payload["needs_ssh_reconnect"] = True
    payload["uplink_disconnected"] = True
    payload.setdefault("windows_reconnect_command", "gemcad-connect")
    payload.setdefault(
        "remediation",
        windows_bootstrap.build_bridge_unreachable_remediation(
            clean_adapter, windows_host=clean_host
        ),
    )
  return payload


class WindowsPoolAdapterBase:
  """Base class unifying lifecycle, health, lease, and setup for Windows pools.

  Subclasses implement suite-specific tool routing and domain overrides while
  inheriting shared configuration loading, port resolution, hot-reload, session
  pooling, SSH port-forward/auto-deploy cooldown handling, `setup`,
  `session_control`, `status`, `reap_idle_sessions`, and `close_all`.
  """

  _SUITE_NAME: str = ""
  _DISPLAY_NAME: str = ""
  _BACKEND_ENV_VAR: str = ""
  _CLOUDTOP_PORTS: tuple[int, ...] = ()
  _REMOTE_BASE_PORT: int = 0
  _XBOX_PORTS: tuple[int, ...] = ()
  _DEFAULT_IDLE_RELEASE_S: float = DEFAULT_IDLE_RELEASE_S
  _HEALTH_PROBE_TIMEOUT_S: float = 1.2
  _PREFLIGHT_PROBE_TIMEOUT_S: float = 2.5
  _PREFLIGHT_LOCAL_PROBE_TIMEOUT_S: float = 2.5
  _PREFLIGHT_POST_DEPLOY_TIMEOUT_S: float = 2.5
  _PREFLIGHT_FORWARD_BEFORE_FIRST_PROBE: bool = True
  _PREFLIGHT_RECORD_TUNNEL_FAILURE_COOLDOWN: bool = True
  _PREFLIGHT_RETURN_ON_DEPLOY_FAILURE: bool = True
  _PREFLIGHT_INCLUDE_UPLINK_DISCONNECTED: bool = True
  _SESSION_CLASS_ATTR: str = ""
  _SESSION_MIXIN: type[Any] | None = None
  _DAEMON_PY_ATTR: str = ""
  _DAEMON_VERSION_ATTR: str = ""
  _LEGACY_TOOL_ALIASES: frozenset[str] = frozenset()
  _MANAGED_SESSION_CLS: type[ManagedPoolSession] = ManagedPoolSession
  _SYNC_WINDOWS_HOST_ON_SESSION: bool = True
  _REBIND_SESSIONS_ON_RELOAD: bool = True
  _DROP_NONE_WITH_NON_NONE_DEFAULT: bool = False
  _FILL_NONE_DEFAULTS: bool = False
  _POOL_PROBE_USES_BUSY: bool = True
  _SLOT_INCLUDE_INSTALLED: bool = True
  _SLOT_INCLUDE_BRIDGE_ONLY: bool = True
  _SLOT_INCLUDE_BUSY_EXECUTING: bool = True
  _SETUP_EARLY_RETURN_ON_NEEDS_WINDOWS_HOST: bool = True
  _SETUP_DEPLOY_ALLOWS_LOCAL_WINDOWS: bool = True
  _PROVISIONER_SCRIPT: str = DEFAULT_WINDOWS_PROVISIONER_SCRIPT
  _SUITE_CONFIG: adapter_protocol.SuiteConfig | None = None

  def __init__(
      self,
      *,
      tools_path: str = "",
      config_path: str = "",
      cloudtop_ports: Sequence[int] | None = None,
      xbox_ports: Sequence[int] | None = None,
      default_backend: str = "",
      idle_release_s: float | None = None,
      scratch_root_override: str = "",
      suite_config: adapter_protocol.SuiteConfig | None = None,
  ) -> None:
    """Initializes shared pool config, stateful tools module, and schemas."""
    self._explicit_suite_config: adapter_protocol.SuiteConfig | None = (
        suite_config if suite_config is not None else self._SUITE_CONFIG
    )
    self._explicit_tools_path = tools_path
    self._explicit_config_path = config_path
    self._config = self._load_initial_config(config_path)
    self._explicit_cloudtop_ports: tuple[int, ...] | None = (
        tuple(int(port) for port in cloudtop_ports)
        if cloudtop_ports is not None
        else None
    )
    eff_xbox = (
        self._suite_config.xbox_ports if xbox_ports is None else xbox_ports
    )
    self._xbox_ports: tuple[int, ...] = tuple(int(port) for port in eff_xbox)
    env_backend = (
        os.environ.get(self._suite_config.backend_env_var, "").strip().lower()
        if self._suite_config.backend_env_var
        else ""
    )
    allowed_backends = (
        ("cloudtop",) if _is_external_mode() else ("cloudtop", "xbox")
    )
    if env_backend in allowed_backends:
      self._default_backend = env_backend
    elif default_backend in allowed_backends:
      self._default_backend = default_backend
    else:
      self._default_backend = (
          self._config.default_backend
          if self._config.default_backend in allowed_backends
          else "cloudtop"
      )
    self._idle_release_s = self._coerce_idle_release_s(idle_release_s)
    self._scratch_root_override = scratch_root_override
    self._mod, self._source_path = self._load_tools_module(tools_path)
    self._loaded_mtime: float = (
        os.path.getmtime(self._source_path)
        if self._source_path and os.path.isfile(self._source_path)
        else 0.0
    )
    self._sessions: dict[str, Any] = {}
    self._tool_schemas: list[dict[str, Any]] = []
    self._legacy_tool_schemas: dict[str, dict[str, Any]] = {}
    self._tool_names: set[str] = set()
    self._auto_deploy_cooldown_s: float = DEFAULT_AUTO_DEPLOY_FAIL_COOLDOWN_S
    self._last_auto_deploy_ts: float = 0.0
    self._last_py_redeploy_target: str = ""
    self._last_py_redeploy_ts: float = 0.0
    self._last_auto_deploy_failed_ts: float = 0.0
    self._last_auto_deploy_error: str = ""
    self._last_auto_deploy_failure_kind: str = ""
    self._rebuild_tool_schemas()

  @property
  def _suite_config(self) -> adapter_protocol.SuiteConfig:
    """Returns `SuiteConfig` from explicit/class config or legacy attributes."""
    if self._explicit_suite_config is not None:
      return self._explicit_suite_config
    return adapter_protocol.SuiteConfig(
        suite_name=self._SUITE_NAME,
        display_name=self._DISPLAY_NAME,
        backend_env_var=self._BACKEND_ENV_VAR,
        cloudtop_ports=self._CLOUDTOP_PORTS,
        remote_base_port=self._REMOTE_BASE_PORT,
        xbox_ports=self._XBOX_PORTS,
        default_idle_release_s=self._DEFAULT_IDLE_RELEASE_S,
        health_probe_timeout_s=self._HEALTH_PROBE_TIMEOUT_S,
        preflight_probe_timeout_s=self._PREFLIGHT_PROBE_TIMEOUT_S,
        preflight_local_probe_timeout_s=self._PREFLIGHT_LOCAL_PROBE_TIMEOUT_S,
        preflight_post_deploy_timeout_s=self._PREFLIGHT_POST_DEPLOY_TIMEOUT_S,
        preflight_forward_before_first_probe=(
            self._PREFLIGHT_FORWARD_BEFORE_FIRST_PROBE
        ),
        preflight_record_tunnel_failure_cooldown=(
            self._PREFLIGHT_RECORD_TUNNEL_FAILURE_COOLDOWN
        ),
        preflight_return_on_deploy_failure=(
            self._PREFLIGHT_RETURN_ON_DEPLOY_FAILURE
        ),
        preflight_include_uplink_disconnected=(
            self._PREFLIGHT_INCLUDE_UPLINK_DISCONNECTED
        ),
        session_class_attr=self._SESSION_CLASS_ATTR,
        daemon_py_attr=self._DAEMON_PY_ATTR,
        daemon_version_attr=self._DAEMON_VERSION_ATTR,
        legacy_tool_aliases=self._LEGACY_TOOL_ALIASES,
        sync_windows_host_on_session=self._SYNC_WINDOWS_HOST_ON_SESSION,
        rebind_sessions_on_reload=self._REBIND_SESSIONS_ON_RELOAD,
        drop_none_with_non_none_default=self._DROP_NONE_WITH_NON_NONE_DEFAULT,
        fill_none_defaults=self._FILL_NONE_DEFAULTS,
        pool_probe_uses_busy=self._POOL_PROBE_USES_BUSY,
        slot_include_installed=self._SLOT_INCLUDE_INSTALLED,
        slot_include_bridge_only=self._SLOT_INCLUDE_BRIDGE_ONLY,
        slot_include_busy_executing=self._SLOT_INCLUDE_BUSY_EXECUTING,
        setup_early_return_on_needs_windows_host=(
            self._SETUP_EARLY_RETURN_ON_NEEDS_WINDOWS_HOST
        ),
        setup_deploy_allows_local_windows=(
            self._SETUP_DEPLOY_ALLOWS_LOCAL_WINDOWS
        ),
        provisioner_script=self._PROVISIONER_SCRIPT,
        use_static_composition=False,
    )

  @property
  def suite_config(self) -> adapter_protocol.SuiteConfig:
    """Typed suite configuration for this adapter."""
    return self._suite_config

  def _coerce_idle_release_s(self, raw_val: float | None) -> float:
    """Coerces `idle_release_s` to a finite float or suite default."""
    default_s = self._suite_config.default_idle_release_s
    if raw_val is None or isinstance(raw_val, bool):
      return default_s
    try:
      parsed = float(raw_val)
      return parsed if math.isfinite(parsed) else default_s
    except (TypeError, ValueError, OverflowError):
      return default_s

  @property
  def name(self) -> str:
    """Short lowercase adapter identifier."""
    return self._suite_config.suite_name

  @property
  def display_name(self) -> str:
    """Human-readable adapter title."""
    return self._suite_config.display_name

  @property
  def transport_backend(self) -> transport_backends.TransportBackend:
    """Active 3-layer connectivity backend for this adapter."""
    return select_transport_backend(config=self._config)

  def _resolve_cloudtop_uplink_ports(self) -> tuple[int, ...]:
    """Resolves Linux Cloudtop service ports via GemCAD uplink."""
    return gemcad_uplink.resolve_linux_service_ports(
        self._suite_config.suite_name, self._suite_config.cloudtop_ports
    )

  @property
  def active_cloudtop_ports(self) -> tuple[int, ...]:
    """Effective Cloudtop loopback ports via explicit override, local, or uplink."""
    if self._explicit_cloudtop_ports is not None:
      return self._explicit_cloudtop_ports
    if self._config.is_local_windows:
      return tuple(
          self._suite_config.remote_base_port + i
          for i in range(len(self._suite_config.cloudtop_ports))
      )
    return self._resolve_cloudtop_uplink_ports()

  def _load_initial_config(
      self, config_path: str
  ) -> windows_bootstrap.GemCadConfig:
    """Loads `GemCadConfig` for adapter initialization."""
    return windows_bootstrap.load_gemcad_config(
        config_path, allow_benchmark_autodetect=False
    )

  def _load_tools_module(
      self,
      explicit_path: str = "",
      force_reload: bool = False,
  ) -> tuple[Any, str]:
    """Loads the suite's stateful tools module; subclasses must override."""
    del explicit_path, force_reload
    raise NotImplementedError(
        f"{type(self).__name__} must implement _load_tools_module()."
    )

  def _lock_dir_for_backend(self, backend: str) -> str:
    """Returns the slot lock directory for `backend`; subclasses must override."""
    del backend
    raise NotImplementedError(
        f"{type(self).__name__} must implement _lock_dir_for_backend()."
    )

  def _default_suite_scratch_dir(
      self, conversation_id: str, backend: str
  ) -> str:
    """Returns default owner-only scratch directory for `(conversation_id, backend)`."""
    return default_scratch_dir(
        conversation_id, self._suite_config.suite_name, backend
    )

  def _public_backend_label(self, backend: str) -> str:
    """Normalizes internal `'cloudtop'` backend label to `'local'` externally."""
    if backend == "cloudtop" and (
        _is_external_mode() or self._config.is_local_windows
    ):
      return "local"
    return backend

  def _resolve_session_scratch_dir(
      self, conversation_id: str, backend: str
  ) -> str:
    """Resolves per-conversation scratch directory respecting overrides."""
    pub_backend = self._public_backend_label(backend)
    if self._scratch_root_override:
      safe_conv = (
          _SAFE_ID_RE.sub("_", conversation_id.strip())[:24] or "default"
      )
      return os.path.join(
          self._scratch_root_override,
          safe_conv,
          f"{self._suite_config.suite_name}_{pub_backend}",
      )
    return self._default_suite_scratch_dir(conversation_id, pub_backend)

  def _probe_single_port_health(
      self, port: int, timeout_s: float = 1.5
  ) -> dict[str, Any]:
    """Queries a single loopback worker `/health` endpoint."""
    return http_get_health(port, timeout_s=timeout_s)

  def _probe_ports_health(
      self, ports: Sequence[int], timeout_s: float = 1.2
  ) -> list[dict[str, Any]]:
    """Queries loopback worker `/health` across `ports` concurrently."""
    return probe_ports_health_parallel(
        ports,
        timeout_s=timeout_s,
        health_fn=self._probe_single_port_health,
    )

  def _is_slot_lock_held(self, lock_dir: str, slot_idx: int, port: int) -> bool:
    """Returns True if another process holds the exclusive worker slot lock."""
    return probe_slot_lock_held(lock_dir, slot_idx, port)

  def _ensure_port_forwards(
      self,
      cfg: windows_bootstrap.GemCadConfig,
      local_ports: Sequence[int],
  ) -> dict[str, Any]:
    """Forwards suite worker ports over an active GemCAD SSH ControlMaster."""
    return ensure_ssh_port_forwards(
        cfg,
        local_ports,
        self._suite_config.remote_base_port,
        timeout_s=4.0,
        skip_if_open_fn=is_loopback_port_open,
        fail_fast_on_socket_err=True,
    )

  def _session_subclass_attrs(self, backend: str) -> dict[str, Any]:
    """Returns extra class attributes attached to the dynamic session class."""
    del backend
    return {}

  def _on_session_post_init(self, session: Any, backend: str) -> None:
    """Optional hook invoked after `super().__post_init__()` on bound sessions."""
    del session, backend

  def _should_skip_lease_port_forwards(self, session: Any) -> bool:
    """Returns True when `_ensure_lease` should skip SSH port forwarding."""
    verified_ts, verified_ports = getattr(
        session, "_verified_healthy_ports", (0.0, frozenset())
    )
    return bool(
        verified_ts > 0.0
        and verified_ports
        and (time.monotonic() - verified_ts) < 5.0
    )

  def _extra_session_init_kwargs(self) -> dict[str, Any]:
    """Returns extra keyword arguments passed when constructing a session."""
    return {}

  def _make_before_lease_hook(self, backend: str) -> Callable[[Any], None]:
    """Returns a pre-lease callback that ensures SSH port forwards."""

    def _before_lease(sess_obj: Any) -> None:
      if (
          not self._should_skip_lease_port_forwards(sess_obj)
          and backend == "cloudtop"
          and self._explicit_cloudtop_ports is None
          and not self._config.is_local_windows
          and self._config.windows_host
      ):
        fwd_info = self._ensure_port_forwards(
            self._config, sess_obj.worker_ports
        )
        setattr(
            sess_obj,
            "_uplink_active_cold_boot_retry",
            isinstance(fwd_info, dict) and fwd_info.get("mode") == "uplink_v2",
        )

    return _before_lease

  def _build_kernel_client(
      self,
      *,
      backend: str,
      worker_ports: Sequence[int],
      lock_dir: str,
      scratch_dir: str,
      preferred_slot: int | None = None,
  ) -> adapter_protocol.KernelClient:
    """Instantiates the suite session directly and wraps it in `KernelClient`."""
    base_cls: Any = getattr(self._mod, self._suite_config.session_class_attr)
    return adapter_protocol.KernelClient.create(
        base_cls,
        backend=backend,
        worker_ports=worker_ports,
        lock_dir=lock_dir,
        scratch_dir=scratch_dir,
        preferred_slot=preferred_slot,
        extra_init_kwargs=self._extra_session_init_kwargs(),
        on_post_init=self._on_session_post_init,
        before_lease=self._make_before_lease_hook(backend),
        legacy_tool_aliases=self._suite_config.legacy_tool_aliases,
    )

  def _make_session_subclass(self, backend: str) -> type[Any]:
    """Builds a backend-bound stateful session subclass with lease forwarding."""
    base_cls: Any = getattr(self._mod, self._suite_config.session_class_attr)
    mixin_cls: Any = self._SESSION_MIXIN
    lock_dir = self._lock_dir_for_backend(backend)
    adapter_ref = self
    extra_attrs = self._session_subclass_attrs(backend)

    def _run_ensure_lease(
        sess_self: Any, super_ensure_lease: Callable[[], int]
    ) -> int:
      leased = int(
          getattr(sess_self, "leased_port", 0)
          or getattr(sess_self, "_leased_port", 0)
          or 0
      )
      if leased > 0:
        return leased
      adapter_ref._make_before_lease_hook(backend)(sess_self)  # pylint: disable=protected-access
      sess_self.lock_dir = lock_dir
      os.makedirs(sess_self.lock_dir, exist_ok=True)
      return super_ensure_lease()

    if mixin_cls is not None:

      class _BoundSession(mixin_cls, base_cls):

        def __post_init__(self: Any) -> None:
          parent_post_init = getattr(super(), "__post_init__", None)
          if parent_post_init is not None:
            parent_post_init()
          adapter_ref._on_session_post_init(self, backend)  # pylint: disable=protected-access

        def _ensure_lease(self: Any) -> int:
          return _run_ensure_lease(self, super()._ensure_lease)

      bound_cls: type[Any] = _BoundSession
    else:

      class _BoundSession(base_cls):

        def __post_init__(self: Any) -> None:
          parent_post_init = getattr(super(), "__post_init__", None)
          if parent_post_init is not None:
            parent_post_init()
          adapter_ref._on_session_post_init(self, backend)  # pylint: disable=protected-access

        def _ensure_lease(self: Any) -> int:
          return _run_ensure_lease(self, super()._ensure_lease)

      bound_cls = _BoundSession

    for attr_name, attr_val in extra_attrs.items():
      setattr(bound_cls, attr_name, attr_val)
    cls_prefix = self._suite_config.suite_name.capitalize() or "Pool"
    bound_cls.__name__ = f"_Bound{cls_prefix}Session"
    return bound_cls

  def _rebuild_tool_schemas(self) -> None:
    """Introspects and caches MCP tool schemas from the bound session class."""
    with tempfile.TemporaryDirectory() as tmp_dir:
      if self._suite_config.use_static_composition:
        probe: Any = self._build_kernel_client(
            backend="cloudtop",
            worker_ports=self.active_cloudtop_ports,
            lock_dir=self._lock_dir_for_backend("cloudtop"),
            scratch_dir=tmp_dir,
        )
      else:
        sess_cls = self._make_session_subclass("cloudtop")
        probe = sess_cls(
            worker_ports=self.active_cloudtop_ports,
            lock_dir=self._lock_dir_for_backend("cloudtop"),
            scratch_dir=tmp_dir,
            **self._extra_session_init_kwargs(),
        )
      methods = probe.as_gemcad_tool_list()
      self._tool_schemas = [registry.function_to_mcp_schema(m) for m in methods]
      self._tool_names = {s["name"] for s in self._tool_schemas}
      legacy_schemas: dict[str, dict[str, Any]] = {}
      probe_target = getattr(probe, "session", probe)
      for alias_name in self._suite_config.legacy_tool_aliases:
        if alias_name in self._tool_names:
          continue
        alias_method = getattr(probe_target, alias_name, None)
        if callable(alias_method):
          legacy_schemas[alias_name] = registry.function_to_mcp_schema(
              alias_method
          )
      self._legacy_tool_schemas = legacy_schemas

  def _iter_managed_sessions(self) -> list[Any]:
    """Returns all live managed sessions eligible for hot-reload rebinding."""
    return list(self._sessions.values())

  def _rebind_session_class(self, managed: Any) -> None:
    """Rebinds an active session's `__class__` after a module hot-reload."""
    if self._suite_config.use_static_composition:
      managed.session.__class__ = getattr(
          self._mod, self._suite_config.session_class_attr
      )
    else:
      managed.session.__class__ = self._make_session_subclass(managed.backend)

  def _maybe_reload_if_stale(self) -> bool:
    """Hot-reloads the stateful tools module if its mtime advanced on disk."""
    if not self._source_path or not os.path.isfile(self._source_path):
      return False
    try:
      disk_mtime = os.path.getmtime(self._source_path)
    except OSError:
      return False
    if disk_mtime <= self._loaded_mtime:
      return False
    try:
      self._mod, self._source_path = self._load_tools_module(
          self._source_path, force_reload=True
      )
      self._loaded_mtime = disk_mtime
      self._rebuild_tool_schemas()
      if self._suite_config.rebind_sessions_on_reload:
        for managed in self._iter_managed_sessions():
          self._rebind_session_class(managed)
      return True
    except Exception:  # pylint: disable=broad-exception-caught
      return False

  def list_tools(self) -> list[dict[str, Any]]:
    """Returns MCP tool schema dicts provided by this adapter."""
    self._maybe_reload_if_stale()
    return [json.loads(json.dumps(s)) for s in self._tool_schemas]

  def get_tool_schema(self, tool_name: str) -> dict[str, Any] | None:
    """Returns the MCP tool schema for `tool_name`, including legacy aliases.

    Args:
      tool_name: MCP tool name or legacy alias to look up.

    Returns:
      A deep-copied MCP tool schema dictionary for `tool_name`, or `None` when
      `tool_name` is not found in the adapter schemas or legacy aliases.
    """
    self._maybe_reload_if_stale()
    for schema in self._tool_schemas:
      if str(schema.get("name") or "") == tool_name:
        return json.loads(json.dumps(schema))
    legacy = self._legacy_tool_schemas.get(tool_name)
    if legacy is not None:
      return json.loads(json.dumps(legacy))
    return None

  def owns_tool(self, tool_name: str) -> bool:
    """Returns True if `tool_name` belongs to this adapter."""
    self._maybe_reload_if_stale()
    return (
        tool_name in self._tool_names
        or tool_name in self._suite_config.legacy_tool_aliases
    )

  def _check_tool_ownership(self, tool_name: str) -> dict[str, Any] | None:
    """Reloads stale tools and returns an error dict if `tool_name` is unowned.

    Args:
      tool_name: Requested MCP tool name.

    Returns:
      Error dictionary when `tool_name` is not owned by this adapter, or `None`
      when dispatch may proceed.
    """
    if not self.owns_tool(tool_name):
      return {
          "status": "error",
          "error": (
              f"Tool {tool_name!r} is not provided by {type(self).__name__}."
          ),
      }
    return None

  def _effective_backend(self, conversation_id: str) -> str:
    """Returns the active session backend for `conversation_id`, or default."""
    existing = self._sessions.get(conversation_id)
    return existing.backend if existing is not None else self._default_backend

  def _tag_result_metadata(
      self,
      payload: dict[str, Any],
      backend: str,
      *,
      include_windows_host: bool = False,
      overwrite_empty_host: bool = False,
  ) -> dict[str, Any]:
    """Attaches standard `gemcad_adapter`, `gemcad_backend`, and host fields."""
    pub_backend = self._public_backend_label(backend)
    payload.setdefault("gemcad_adapter", self.name)
    payload.setdefault("gemcad_backend", pub_backend)
    if (
        include_windows_host
        and backend == "cloudtop"
        and self._config.windows_host
    ):
      if overwrite_empty_host:
        if not str(payload.get("windows_host") or "").strip():
          payload["windows_host"] = self._config.windows_host
      else:
        payload.setdefault("windows_host", self._config.windows_host)
    return payload

  def _error_result(self, backend: str, error: str) -> dict[str, Any]:
    """Builds a standard error result dict tagged with adapter metadata."""
    return {
        "status": "error",
        "gemcad_adapter": self.name,
        "gemcad_backend": self._public_backend_label(backend),
        "error": error,
    }

  def _finish_script_preflight(
      self,
      *,
      conversation_id: str,
      tool_name: str,
      target_label: str,
      arguments: Mapping[str, Any],
      issues: Sequence[Mapping[str, Any]] = (),
      hints: Sequence[str] = (),
  ) -> dict[str, Any] | None:
    """Formats preflight failures or `check_only` success responses.

    Args:
      conversation_id: Active conversation identifier.
      tool_name: MCP tool being preflighted.
      target_label: Human-readable CAD target label for preflight messages.
      arguments: Raw incoming MCP arguments mapping.
      issues: Preflight lint issues reported by `script_preflight` checks.
      hints: Optional advisory hints to include on failure or `check_only` OK.

    Returns:
      Tagged preflight failure or `check_only` OK dictionary when execution
      should short-circuit, or `None` when the tool call should proceed.
    """
    eff_backend = self._effective_backend(conversation_id)
    if issues:
      pre_fail = script_preflight.format_preflight_failure(
          issues,
          tool_name=tool_name,
          target_label=target_label,
      )
      if hints:
        pre_fail["hints"] = list(hints)
      return self._tag_result_metadata(pre_fail, eff_backend)
    if bool(arguments.get("check_only", False)):
      ok_chk = script_preflight.format_preflight_ok(
          tool_name=tool_name,
          target_label=target_label,
          hints=hints,
      )
      return self._tag_result_metadata(ok_chk, eff_backend)
    return None

  def _prepare_tool_invocation(
      self,
      managed: ManagedPoolSession,
      tool_name: str,
      arguments: Mapping[str, Any],
  ) -> tuple[Callable[..., Any], dict[str, Any]]:
    """Marks `managed` active and returns a guarded bound method and coerced kwargs."""
    managed.last_used_monotonic = unbiased_working_clock_s()
    managed.idle_auto_released = False
    raw_method = getattr(managed.session, tool_name)
    kwargs = self._coerce_arguments(raw_method, arguments)

    @functools.wraps(raw_method)
    def _guarded_method(*args: Any, **call_kwargs: Any) -> Any:
      track_fn = getattr(managed, "track_in_flight", None)
      ctx = track_fn() if callable(track_fn) else contextlib.nullcontext()
      with ctx:
        return raw_method(*args, **call_kwargs)

    return _guarded_method, kwargs

  @staticmethod
  def _dispatch_tool_call(
      managed: Any,
      tool_name: str,
      method: Callable[..., Any],
      kwargs: Mapping[str, Any],
  ) -> Any:
    """Invokes a prepared tool call via `KernelClient` when present."""
    kernel_client = getattr(managed, "kernel_client", None)
    if kernel_client is not None:
      with session_in_flight(managed):
        return kernel_client.call_tool(tool_name, kwargs)
    return method(**kwargs)

  @staticmethod
  def _close_managed_session(managed: Any) -> None:
    """Closes a managed session via `KernelClient` when statically composed."""
    kernel_client = getattr(managed, "kernel_client", None)
    if kernel_client is not None:
      kernel_client.close()
    else:
      managed.session.close()

  def _finalize_tool_result(
      self,
      managed: ManagedPoolSession,
      result: Any,
      *,
      overwrite_empty_host: bool = False,
  ) -> dict[str, Any]:
    """Tags dict results with adapter/backend/host or wraps non-dict values."""
    if isinstance(result, dict):
      return self._tag_result_metadata(
          result,
          managed.backend,
          include_windows_host=True,
          overwrite_empty_host=overwrite_empty_host,
      )
    return {"status": "ok", "gemcad_adapter": self.name, "result": result}

  def _get_or_create_session(
      self,
      conversation_id: str,
      *,
      backend: str | None = None,
      preferred_slot: int = -1,
  ) -> Any:
    """Returns the active per-conversation session, creating one if needed."""
    existing = self._sessions.get(conversation_id)
    if existing is not None and (
        backend is None or existing.backend == backend
    ):
      if (
          self._suite_config.sync_windows_host_on_session
          and existing.backend == "cloudtop"
      ):
        if self._config.windows_host:
          setattr(existing.session, "windows_host", self._config.windows_host)
        setattr(
            existing.session,
            "is_local_windows",
            bool(self._config.is_local_windows),
        )
      return existing
    if existing is not None:
      self._close_managed_session(existing)
    eff_backend = backend or self._default_backend
    if _is_external_mode() and eff_backend == "xbox":
      raise ValueError(
          "Backend 'xbox' is unavailable in external mode; use 'local' or"
          " 'windows'."
      )
    ws_dir = self._resolve_session_scratch_dir(conversation_id, eff_backend)
    os.makedirs(ws_dir, exist_ok=True)
    ports = (
        self._xbox_ports
        if eff_backend == "xbox"
        else self.active_cloudtop_ports
    )
    lock_dir = self._lock_dir_for_backend(eff_backend)
    kernel_client: adapter_protocol.KernelClient | None = None
    if self._suite_config.use_static_composition:
      kernel_client = self._build_kernel_client(
          backend=eff_backend,
          worker_ports=ports,
          lock_dir=lock_dir,
          scratch_dir=ws_dir,
          preferred_slot=preferred_slot,
      )
      sess = kernel_client.session
    else:
      sess_cls = self._make_session_subclass(eff_backend)
      sess = sess_cls(
          worker_ports=ports,
          lock_dir=lock_dir,
          scratch_dir=ws_dir,
          preferred_slot=preferred_slot,
          **self._extra_session_init_kwargs(),
      )
    if (
        self._suite_config.sync_windows_host_on_session
        and eff_backend == "cloudtop"
    ):
      if self._config.windows_host:
        setattr(sess, "windows_host", self._config.windows_host)
      setattr(sess, "is_local_windows", bool(self._config.is_local_windows))
    managed = self._MANAGED_SESSION_CLS(
        conversation_id=conversation_id,
        backend=eff_backend,
        session=sess,
        preferred_slot=preferred_slot,
        kernel_client=kernel_client,
    )
    self._sessions[conversation_id] = managed
    return managed

  def _close_conversation_sessions(self, conversation_id: str) -> None:
    """Closes and removes tracked sessions for `conversation_id`."""
    managed = self._sessions.pop(conversation_id, None)
    if managed is not None:
      self._close_managed_session(managed)

  def _coerce_arguments(
      self,
      method: Callable[..., Any],
      raw_args: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Filters, normalizes aliases, and JSON-encodes incoming MCP arguments."""
    return registry.coerce_tool_arguments(
        method,
        raw_args,
        fill_none_defaults=self._suite_config.fill_none_defaults,
        drop_none_with_non_none_default=(
            self._suite_config.drop_none_with_non_none_default
        ),
    )

  def _refresh_windows_host_from_uplink_or_config(self) -> None:
    """Populates an empty `windows_host` from live uplink state or config."""
    if self._config.windows_host or self._config.is_local_windows:
      return
    up_state = gemcad_uplink.get_active_uplink_state(
        require_connected_client=True, verify_http=True
    )
    if up_state is not None:
      client_info = up_state.get("client_info") or {}
      self._config.windows_host = str(
          client_info.get("windows_host") or "uplink-windows"
      )
    elif not self._explicit_config_path:
      reloaded = windows_bootstrap.load_gemcad_config()
      if reloaded.windows_host:
        self._config = reloaded

  def _clear_auto_deploy_cooldown(self) -> None:
    """Clears auto-deploy and tunnel-reconnect failure cooldown state."""
    self._last_auto_deploy_failed_ts = 0.0
    self._last_auto_deploy_error = ""
    self._last_auto_deploy_failure_kind = ""

  def _record_auto_deploy_failure(
      self,
      error_msg: str,
      *,
      failure_kind: str = "worker_unreachable",
  ) -> None:
    """Records a failed tunnel or daemon-deploy attempt to arm cooldown."""
    self._last_auto_deploy_failed_ts = time.monotonic()
    self._last_auto_deploy_error = error_msg
    self._last_auto_deploy_failure_kind = failure_kind

  def _cooldown_remaining_s(self) -> float:
    """Returns remaining auto-deploy/tunnel failure cooldown seconds."""
    failed_ts = float(getattr(self, "_last_auto_deploy_failed_ts", 0.0) or 0.0)
    cooldown_s = float(
        getattr(
            self,
            "_auto_deploy_cooldown_s",
            DEFAULT_AUTO_DEPLOY_FAIL_COOLDOWN_S,
        )
        or 0.0
    )
    if failed_ts <= 0.0 or cooldown_s <= 0.0:
      return 0.0
    return max(0.0, cooldown_s - (time.monotonic() - failed_ts))

  @staticmethod
  def _is_worker_health_busy_or_active(health: Mapping[str, Any]) -> bool:
    """Returns True when `/health` indicates an active job on this worker."""
    if bool(health.get("busy_executing")):
      return True
    if str(health.get("active_job_id") or "").strip():
      return True
    resident = health.get("resident_worker")
    if (
        isinstance(resident, Mapping)
        and str(resident.get("active_job_id") or "").strip()
    ):
      return True
    return False

  @staticmethod
  def _norm_interpreter_path(path_str: str) -> str:
    """Normalizes POSIX or Windows drive paths for interpreter comparisons."""
    cleaned = (path_str or "").strip()
    if not cleaned:
      return ""
    if len(cleaned) >= 2 and cleaned[0].isalpha() and cleaned[1] == ":":
      collapsed = ntpath.normpath(cleaned)
      return (
          re.sub(r"/+", "/", collapsed.replace("\\", "/")).rstrip("/").lower()
      )
    try:
      return os.path.normcase(os.path.abspath(cleaned))
    except OSError:
      return cleaned.replace("\\", "/").lower()

  def _all_online_ports_current(
      self,
      *,
      expected_version: str = "",
      expected_python_exe: str = "",
      timeout_s: float = 2.5,
      session: Any = None,
      force_deploy: bool = False,
  ) -> bool:
    """Returns True if at least one active worker port is online and current."""
    ports_list = list(self.active_cloudtop_ports)
    healths = self._probe_ports_health(ports_list, timeout_s=timeout_s)
    ok_pairs = [
        (int(port), health)
        for port, health in zip(ports_list, healths)
        if health.get("status") == "ok"
    ]
    if not ok_pairs:
      return False
    ok_healths = [health for _, health in ok_pairs]
    has_active_job = any(
        self._is_worker_health_busy_or_active(health) for health in ok_healths
    )
    if (
        expected_version
        and not (has_active_job and not force_deploy)
        and any(
            health.get("daemon_version") != expected_version
            for health in ok_healths
        )
    ):
      last_try = float(getattr(self, "_last_auto_deploy_ts", 0.0) or 0.0)
      if force_deploy or (time.monotonic() - last_try) >= 300.0:
        return False
    expected_py_norm = (
        self._norm_interpreter_path(expected_python_exe)
        if expected_python_exe
        else ""
    )
    if (
        expected_py_norm
        and not (has_active_job and not force_deploy)
        and any(
            str(health.get("python_executable") or "").strip()
            and self._norm_interpreter_path(
                str(health.get("python_executable") or "")
            )
            != expected_py_norm
            for health in ok_healths
        )
    ):
      last_py_target = str(getattr(self, "_last_py_redeploy_target", "") or "")
      last_py_ts = float(getattr(self, "_last_py_redeploy_ts", 0.0) or 0.0)
      if (
          force_deploy
          or last_py_target != expected_py_norm
          or (time.monotonic() - last_py_ts) >= 60.0
      ):
        return False
    if session is not None:
      setattr(
          session,
          "_verified_healthy_ports",
          (time.monotonic(), frozenset(port for port, _ in ok_pairs)),
      )
    return True

  def _build_needs_ssh_reconnect_payload(
      self,
      backend: str,
      *,
      tun: Mapping[str, Any] | None = None,
      cooldown_remaining_s: float = 0.0,
      last_error: str = "",
  ) -> dict[str, Any]:
    """Builds a concise `needs_ssh_reconnect` payload with one clear next step."""
    external = _is_external_mode()
    host_label = self._config.windows_host or (
        "your remote CAD workstation" if external else "your Windows Cloudtop"
    )
    tun_dict = dict(tun or {})
    tun_errors = [
        cleaned
        for err in tun_dict.get("errors") or []
        if (cleaned := sanitize_ssh_error_detail(str(err)))
    ]
    clean_last_error = sanitize_ssh_error_detail(last_error)
    detail = clean_last_error or ("; ".join(tun_errors) if tun_errors else "")
    rem_int = (
        max(1, int(round(cooldown_remaining_s)))
        if cooldown_remaining_s > 0.0
        else 0
    )
    if external:
      single_step = self.transport_backend.build_unreachable_remediation(
          adapter_name=self.name,
          host=self._config.windows_host,
          detail=detail,
      )
    else:
      single_step = (
          "Run `gemcad-connect` in Windows PowerShell or Command Prompt."
      )
    if rem_int > 0:
      err_msg = (
          f"SSH tunnel to {host_label} is disconnected (reconnect cooldown"
          f" active for {rem_int}s: {detail or 'tunnel unreachable'})."
          f" {single_step}"
      )
    elif detail:
      err_msg = (
          f"SSH tunnel to {host_label} is disconnected ({detail})."
          f" {single_step}"
      )
    else:
      err_msg = f"SSH tunnel to {host_label} is disconnected. {single_step}"
    payload: dict[str, Any] = {
        "status": "needs_ssh_reconnect",
        "needs_ssh_reconnect": True,
        "gemcad_adapter": self.name,
        "gemcad_backend": self._public_backend_label(backend),
        "windows_host": self._config.windows_host,
        "auto_deploy_cooldown_active": rem_int > 0,
        "error": err_msg,
        "remediation": single_step,
    }
    if not external:
      payload["windows_reconnect_command"] = "gemcad-connect"
      if self._suite_config.preflight_include_uplink_disconnected:
        payload["uplink_disconnected"] = True
    if rem_int > 0:
      payload["cooldown_remaining_seconds"] = rem_int
      payload["last_auto_deploy_error"] = detail
    if tun_dict.get("mode"):
      payload["tunnel_mode"] = str(tun_dict["mode"])
    if tun_errors:
      payload["tunnel_errors"] = tun_errors
    if tun_dict.get("needs_ssh_auth"):
      payload["needs_ssh_auth"] = True
    apply_linux_cert_remediation(
        payload,
        tun_dict,
        host_label=host_label,
        adapter_name=self.name,
    )
    return payload

  def _build_worker_unreachable_payload(
      self,
      backend: str,
      *,
      error_msg: str,
      cooldown_remaining_s: float = 0.0,
  ) -> dict[str, Any]:
    """Builds a host-aware `worker_unreachable` payload with one next step."""
    external = _is_external_mode()
    host_label = self._config.windows_host or "localhost"
    rem_int = (
        max(1, int(round(cooldown_remaining_s)))
        if cooldown_remaining_s > 0.0
        else 0
    )
    if external:
      remediation = self.transport_backend.build_unreachable_remediation(
          adapter_name=self.name,
          host=self._config.windows_host,
          detail=error_msg,
      )
    else:
      remediation = windows_bootstrap.build_bridge_unreachable_remediation(
          self.name, windows_host=self._config.windows_host
      )
    if rem_int > 0:
      full_error = (
          f"{self.display_name} worker daemon on {host_label} is unreachable"
          f" (auto-deploy cooldown active for {rem_int}s:"
          f" {error_msg or 'deploy failed'}). {remediation}"
      )
    else:
      full_error = error_msg or (
          f"{self.display_name} worker daemon on {host_label} is unreachable."
          f" {remediation}"
      )
    payload: dict[str, Any] = {
        "status": "worker_unreachable",
        "gemcad_adapter": self.name,
        "gemcad_backend": self._public_backend_label(backend),
        "windows_host": self._config.windows_host or "localhost",
        "auto_deploy_cooldown_active": rem_int > 0,
        "last_auto_deploy_error": error_msg,
        "error": full_error,
        "remediation": remediation,
    }
    if not external:
      payload["windows_reconnect_command"] = "gemcad-connect"
    if rem_int > 0:
      payload["cooldown_remaining_seconds"] = rem_int
    return annotate_unreachable_session_payload(
        payload,
        adapter_name=self.name,
        windows_host=self._config.windows_host,
        is_local_windows=self._config.is_local_windows,
        include_reconnect_when_paired=False,
    )

  def _build_cooldown_payload(
      self, backend: str, remaining_s: float
  ) -> dict[str, Any]:
    """Returns the structured offline error payload while cooldown is active."""
    last_err = str(getattr(self, "_last_auto_deploy_error", "") or "")
    kind = str(getattr(self, "_last_auto_deploy_failure_kind", "") or "")
    if kind == "needs_ssh_reconnect":
      return self._build_needs_ssh_reconnect_payload(
          backend, cooldown_remaining_s=remaining_s, last_error=last_err
      )
    return self._build_worker_unreachable_payload(
        backend, error_msg=last_err, cooldown_remaining_s=remaining_s
    )

  def _deploy_pool_daemon(self, expected_version: str) -> dict[str, Any] | None:
    """Deploys this suite's Windows worker daemon when supported."""
    if not hasattr(windows_bootstrap, "deploy_cad_pool_daemon"):
      return None
    self._last_auto_deploy_ts = time.monotonic()
    return windows_bootstrap.deploy_cad_pool_daemon(
        self._config,
        adapter_name=self._suite_config.suite_name,
        daemon_py=getattr(self._mod, self._suite_config.daemon_py_attr, ""),
        local_ports=self.active_cloudtop_ports,
        remote_base_port=self._suite_config.remote_base_port,
        expected_daemon_version=expected_version,
    )

  def _probe_ok_ports(self, timeout_s: float, session: Any = None) -> list[int]:
    """Probes active Cloudtop ports and records healthy ones on `session`."""
    post_ports = list(self.active_cloudtop_ports)
    post_healths = self._probe_ports_health(post_ports, timeout_s=timeout_s)
    ok_ports = [
        int(port)
        for port, health in zip(post_ports, post_healths)
        if health.get("status") == "ok"
    ]
    if ok_ports and session is not None:
      setattr(
          session,
          "_verified_healthy_ports",
          (time.monotonic(), frozenset(ok_ports)),
      )
    return ok_ports

  def _ensure_local_windows_worker_ready(
      self,
      managed: Any,
      *,
      expected_version: str,
      force_deploy: bool,
  ) -> dict[str, Any] | None:
    """Ensures a local Windows worker daemon is running, honoring cooldown."""
    expected_python_exe = ""
    resolve_py_fn = getattr(
        windows_bootstrap, "resolve_local_windows_python_exe", None
    )
    if callable(resolve_py_fn):
      try:
        expected_python_exe = str(resolve_py_fn() or "").strip()
      except TypeError:
        expected_python_exe = ""
    if self._all_online_ports_current(
        expected_version=expected_version,
        expected_python_exe=expected_python_exe,
        timeout_s=self._suite_config.preflight_local_probe_timeout_s,
        session=managed.session,
        force_deploy=force_deploy,
    ):
      self._clear_auto_deploy_cooldown()
      return None
    rem_s = 0.0 if force_deploy else self._cooldown_remaining_s()
    if rem_s > 0.0:
      return self._build_cooldown_payload(managed.backend, rem_s)
    if not hasattr(windows_bootstrap, "deploy_cad_pool_daemon"):
      return None
    if expected_python_exe:
      self._last_py_redeploy_target = self._norm_interpreter_path(
          expected_python_exe
      )
      self._last_py_redeploy_ts = time.monotonic()
    dep_res = self._deploy_pool_daemon(expected_version)
    if self._probe_ok_ports(
        self._suite_config.preflight_post_deploy_timeout_s,
        session=managed.session,
    ):
      self._clear_auto_deploy_cooldown()
      return None
    err_msg = str(
        (dep_res or {}).get("error")
        or (
            f"Failed to start {self._suite_config.suite_name.upper()} worker"
            " daemon."
        )
    )
    self._record_auto_deploy_failure(err_msg, failure_kind="worker_unreachable")
    if self._suite_config.preflight_return_on_deploy_failure:
      return self._build_worker_unreachable_payload(
          managed.backend, error_msg=err_msg
      )
    return None

  def _ensure_remote_windows_worker_ready(
      self,
      managed: Any,
      *,
      expected_version: str,
      force_deploy: bool,
      skip_reconnect_return: bool,
  ) -> dict[str, Any] | None:
    """Ensures tunnel, port forwards, and remote Windows daemon are online."""
    if self._suite_config.preflight_forward_before_first_probe:
      self._ensure_port_forwards(self._config, self.active_cloudtop_ports)
    if self._all_online_ports_current(
        expected_version=expected_version,
        timeout_s=self._suite_config.preflight_probe_timeout_s,
        session=managed.session,
        force_deploy=force_deploy,
    ):
      self._clear_auto_deploy_cooldown()
      return None

    rem_s = 0.0 if force_deploy else self._cooldown_remaining_s()
    if rem_s > 0.0:
      return self._build_cooldown_payload(managed.backend, rem_s)

    tun = windows_bootstrap.ensure_ssh_tunnel(
        self._config, try_open_master=True, adapter=self.name
    )
    if not tun.get("ssh_ready"):
      tun_errors = [str(err) for err in tun.get("errors") or [] if err]
      tun_err_msg = (
          "; ".join(tun_errors)
          or str(tun.get("error") or "")
          or f"SSH tunnel to {self._config.windows_host} is disconnected."
      )
      if self._suite_config.preflight_record_tunnel_failure_cooldown:
        self._record_auto_deploy_failure(
            tun_err_msg, failure_kind="needs_ssh_reconnect"
        )
      if not skip_reconnect_return:
        return self._build_needs_ssh_reconnect_payload(
            managed.backend, tun=tun, last_error=tun_err_msg
        )
      return None

    managed.session.worker_ports = self.active_cloudtop_ports
    if (
        self._suite_config.preflight_forward_before_first_probe
        or tun.get("mode") != "uplink_v2"
    ):
      self._ensure_port_forwards(self._config, self.active_cloudtop_ports)
    if self._all_online_ports_current(
        expected_version=expected_version,
        timeout_s=self._suite_config.preflight_probe_timeout_s,
        session=managed.session,
        force_deploy=force_deploy,
    ):
      self._clear_auto_deploy_cooldown()
      return None

    dep_res = self._deploy_pool_daemon(expected_version)
    if self._probe_ok_ports(
        self._suite_config.preflight_post_deploy_timeout_s,
        session=managed.session,
    ):
      self._clear_auto_deploy_cooldown()
      return None

    if dep_res is not None:
      dep_dict = dep_res if isinstance(dep_res, Mapping) else {}
      err_msg = str(
          dep_dict.get("error")
          or (
              f"Failed to start {self._suite_config.suite_name.upper()} worker"
              f" daemon on {self._config.windows_host}."
          )
      )
      if self._suite_config.preflight_record_tunnel_failure_cooldown and (
          dep_dict.get("needs_ssh_reconnect")
          or dep_dict.get("uplink_disconnected")
          or dep_dict.get("needs_ssh_auth")
      ):
        self._record_auto_deploy_failure(
            err_msg, failure_kind="needs_ssh_reconnect"
        )
        return self._build_needs_ssh_reconnect_payload(
            managed.backend, tun=dep_dict, last_error=err_msg
        )
      self._record_auto_deploy_failure(
          err_msg, failure_kind="worker_unreachable"
      )
      if self._suite_config.preflight_return_on_deploy_failure:
        return self._build_worker_unreachable_payload(
            managed.backend, error_msg=err_msg
        )
    return None

  def _ensure_cloudtop_worker_ready(
      self,
      managed: Any,
      *,
      force_deploy: bool = False,
      skip_reconnect_return: bool = False,
      allow_leased_fast_path: bool = False,
  ) -> dict[str, Any] | None:
    """Ensures a Cloudtop worker daemon is reachable before dispatching a tool.

    Args:
      managed: Active managed session wrapper for the conversation.
      force_deploy: When True, clears and bypasses auto-deploy cooldown.
      skip_reconnect_return: When True, suppresses early `needs_ssh_reconnect`
        return so local-only storage checks can still run.
      allow_leased_fast_path: When True, skips health probing if `managed`
        already holds an active lease in `active_cloudtop_ports`.

    Returns:
      An error/reconnect dict if preflight failed and execution should short-
      circuit, or `None` when ready to invoke the tool.
    """
    self._refresh_windows_host_from_uplink_or_config()
    managed.session.worker_ports = self.active_cloudtop_ports
    expected_version = str(
        getattr(self._mod, self._suite_config.daemon_version_attr, "") or ""
    )
    if force_deploy:
      self._clear_auto_deploy_cooldown()

    leased_port = int(getattr(managed.session, "leased_port", 0) or 0)
    if (
        allow_leased_fast_path
        and not force_deploy
        and leased_port > 0
        and leased_port in self.active_cloudtop_ports
    ):
      self._clear_auto_deploy_cooldown()
      return None

    if self._config.is_local_windows:
      return self._ensure_local_windows_worker_ready(
          managed,
          expected_version=expected_version,
          force_deploy=force_deploy,
      )
    if self._config.windows_host:
      return self._ensure_remote_windows_worker_ready(
          managed,
          expected_version=expected_version,
          force_deploy=force_deploy,
          skip_reconnect_return=skip_reconnect_return,
      )
    return None

  def _extra_setup_fields(self) -> dict[str, Any]:
    """Returns suite-specific fields merged into the `setup()` response."""
    return {}

  def setup(
      self,
      conversation_id: str,
      params: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Runs guided onboarding, SSH port-forwarding, and daemon deployment."""
    if (
        ext_err := registry.validate_external_backend(
            params.get("default_backend"),
            arg_name="default_backend",
            adapter=self.name,
            external_mode=_is_external_mode(),
        )
    ) is not None:
      return ext_err
    self._clear_auto_deploy_cooldown()
    self._last_auto_deploy_ts = 0.0
    self._last_py_redeploy_target = ""
    self._last_py_redeploy_ts = 0.0
    prev_host = self._config.windows_host
    if hasattr(windows_bootstrap, "run_guided_setup"):
      updated_cfg, base_report = windows_bootstrap.run_guided_setup(
          {**params, "adapter": self.name, "deploy_workers": False},
          explicit_config_path=self._explicit_config_path,
      )
      if str(base_report.get("status") or "").strip().lower() == "error":
        return {
            **base_report,
            "adapter": self.name,
            "display_name": self.display_name,
        }
      self._config = updated_cfg
    else:
      self._config = windows_bootstrap.load_gemcad_config(
          self._explicit_config_path
      )
      base_report = {
          "status": "ok",
          "config": self._config.to_dict(
              cloudtop_ports=self.active_cloudtop_ports
          ),
      }

    if self._config.windows_host != prev_host:
      self._close_conversation_sessions(conversation_id)

    base_status = str(base_report.get("status") or "").strip().lower()
    if (
        self._suite_config.setup_early_return_on_needs_windows_host
        and base_status == "needs_windows_host"
    ):
      return {
          **base_report,
          "adapter": self.name,
          "display_name": self.display_name,
          "ssh_port_forwards": {
              "forwarded_ports": [],
              "skipped": True,
              "reason": base_status,
          },
          "worker_deployment": {
              "deployed": False,
              "skipped": True,
              "reason": base_status,
          },
          "bootstrap_report": base_report,
      }

    skip_statuses = (
        "needs_windows_host",
        "needs_host_confirmation",
        "needs_linux_cert",
        "needs_ssh_auth",
        "needs_setup",
    )
    if base_status in skip_statuses:
      fwd_info: dict[str, Any] = {
          "forwarded_ports": [],
          "skipped": True,
          "reason": base_status,
      }
      dep_info: dict[str, Any] = {
          "deployed": False,
          "skipped": True,
          "reason": base_status,
      }
    else:
      fwd_info = self._ensure_port_forwards(
          self._config, self.active_cloudtop_ports
      )
      dep_info = {}
      has_deploy_target = bool(self._config.windows_host) or (
          self._suite_config.setup_deploy_allows_local_windows
          and bool(self._config.is_local_windows)
      )
      if (
          bool(params.get("deploy_workers", True))
          and has_deploy_target
          and hasattr(windows_bootstrap, "deploy_cad_pool_daemon")
      ):
        deploy_kwargs: dict[str, Any] = {}
        pywin32_setup = (
            base_report.get("pywin32_setup")
            if isinstance(base_report, Mapping)
            else None
        )
        if (
            isinstance(base_report, Mapping)
            and bool(base_report.get("needs_restart"))
        ) or (
            isinstance(pywin32_setup, Mapping)
            and bool(pywin32_setup.get("installed"))
        ):
          try:
            sig = inspect.signature(windows_bootstrap.deploy_cad_pool_daemon)
            if "force_restart" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD
                for p in sig.parameters.values()
            ):
              deploy_kwargs["force_restart"] = True
          except (TypeError, ValueError):
            pass
        dep_info = windows_bootstrap.deploy_cad_pool_daemon(
            self._config,
            adapter_name=self._suite_config.suite_name,
            daemon_py=getattr(self._mod, self._suite_config.daemon_py_attr, ""),
            local_ports=self.active_cloudtop_ports,
            remote_base_port=self._suite_config.remote_base_port,
            expected_daemon_version=getattr(
                self._mod, self._suite_config.daemon_version_attr, ""
            ),
            **deploy_kwargs,
        )

    deploy_failed = bool(
        isinstance(dep_info, Mapping)
        and dep_info
        and "deployed" in dep_info
        and not dep_info["deployed"]
        and not dep_info.get("skipped")
    )
    adapter_status = self.status(
        conversation_id=conversation_id,
        probe_workers=(base_status not in skip_statuses) and not deploy_failed,
    )
    setup_status = "ok"
    if base_status in (
        "needs_windows_host",
        "needs_host_confirmation",
        "needs_linux_cert",
    ):
      setup_status = base_status
    res_payload: dict[str, Any] = {
        "status": setup_status,
        "adapter": self.name,
        "display_name": self.display_name,
        **self._extra_setup_fields(),
        "ssh_port_forwards": fwd_info,
        "worker_deployment": dep_info,
        "bootstrap_report": base_report,
        "adapter_status": adapter_status,
    }
    if deploy_failed:
      res_payload["worker_deployment_warning"] = str(
          dep_info.get("error") or "Worker deployment failed."
      )
    return res_payload

  def _release_session_action(self, conversation_id: str) -> dict[str, Any]:
    """Handles `session_control(..., action='release')` for `conversation_id`."""
    managed = self._sessions.get(conversation_id)
    was_leased = bool(
        managed is not None
        and int(getattr(managed.session, "leased_port", 0) or 0) > 0
    )
    if managed is not None:
      self._close_managed_session(managed)
    return {
        "status": "ok",
        "action": "release",
        "adapter": self.name,
        "conversation_id": conversation_id,
        "was_leased": was_leased,
    }

  def session_control(
      self,
      conversation_id: str,
      action: str,
      params: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Performs `info`, `release`, `switch_backend`, `ensure_tunnel`, `reload_tools`."""
    act = action.strip().lower() or "info"
    if act == "info":
      return self.status(conversation_id=conversation_id, probe_workers=True)

    if act == "ensure_tunnel":
      self._clear_auto_deploy_cooldown()
      self._config = windows_bootstrap.load_gemcad_config(
          self._explicit_config_path
      )
      tun = windows_bootstrap.ensure_ssh_tunnel(self._config, adapter=self.name)
      fwd = self._ensure_port_forwards(self._config, self.active_cloudtop_ports)
      st = self.status(conversation_id=conversation_id, probe_workers=True)
      return {
          "status": "ok",
          "action": "ensure_tunnel",
          "tunnel": tun,
          "port_forwards": fwd,
          **st,
      }

    if act == "release":
      return self._release_session_action(conversation_id)

    if act == "switch_backend":
      new_backend = str(params.get("backend") or "").strip().lower()
      if _is_external_mode():
        if (
            ext_err := registry.validate_external_backend(
                new_backend,
                arg_name="backend",
                allow_empty=False,
                external_mode=True,
            )
        ) is not None:
          return ext_err
        new_backend = "cloudtop"
      elif new_backend not in ("cloudtop", "xbox"):
        return {
            "status": "error",
            "error": "backend must be 'cloudtop' or 'xbox'.",
        }
      pref_slot = int(params.get("preferred_slot", -1))
      self._close_conversation_sessions(conversation_id)
      managed = self._get_or_create_session(
          conversation_id, backend=new_backend, preferred_slot=pref_slot
      )
      return {
          "status": "ok",
          "action": "switch_backend",
          "adapter": self.name,
          "conversation_id": conversation_id,
          "backend": managed.backend,
          "preferred_slot": managed.preferred_slot,
          "scratch_dir": managed.session.scratch_dir,
      }

    if act == "reload_tools":
      self._close_conversation_sessions(conversation_id)
      self._mod, self._source_path = self._load_tools_module(
          self._explicit_tools_path, force_reload=True
      )
      self._loaded_mtime = (
          os.path.getmtime(self._source_path)
          if self._source_path and os.path.isfile(self._source_path)
          else 0.0
      )
      self._rebuild_tool_schemas()
      return {
          "status": "ok",
          "action": "reload_tools",
          "adapter": self.name,
          "reloaded_source_path": self._source_path,
          "tool_names": sorted(self._tool_names),
      }

    return {"status": "error", "error": f"Unsupported session action {act!r}."}

  def _extra_pool_slot_fields(
      self, health: Mapping[str, Any]
  ) -> dict[str, Any]:
    """Returns suite-specific fields merged into `_format_pool_slot()`."""
    del health
    return {}

  def _format_pool_slot(
      self,
      *,
      slot_idx: int,
      port: int,
      health: Mapping[str, Any],
      is_own: bool,
      locked_other: bool,
  ) -> dict[str, Any]:
    """Formats a single worker slot dictionary from its `/health` response."""
    slot: dict[str, Any] = {
        "slot": slot_idx,
        "local_port": port,
        "status": health.get("status", "unreachable"),
    }
    if self._suite_config.slot_include_installed:
      slot["installed"] = bool(health.get("installed", False))
    slot.update(self._extra_pool_slot_fields(health))
    if self._suite_config.slot_include_bridge_only:
      slot["bridge_only"] = bool(health.get("bridge_only", False))
    if self._suite_config.slot_include_busy_executing:
      slot["busy_executing"] = bool(health.get("busy_executing", False))
    slot["leased_by_gemcad"] = is_own
    slot["leased_by_other_eval_or_session"] = locked_other
    slot["jobs_completed"] = int(health.get("jobs_completed", 0) or 0)
    return slot

  def _probe_pool(
      self,
      *,
      ports: Sequence[int],
      lock_dir: str,
      own_slot: int | None,
  ) -> dict[str, Any]:
    """Probes health and lock state across all worker slots in a pool."""
    slots: list[dict[str, Any]] = []
    free_healthy = 0
    health_list = self._probe_ports_health(
        ports, timeout_s=self._suite_config.health_probe_timeout_s
    )
    for idx, (port, health) in enumerate(zip(ports, health_list)):
      is_own = own_slot is not None and idx == own_slot
      locked_other = (
          False if is_own else self._is_slot_lock_held(lock_dir, idx, int(port))
      )
      ok = health.get("status") == "ok"
      busy = bool(health.get("busy_executing", False))
      if (
          ok
          and not locked_other
          and (not self._suite_config.pool_probe_uses_busy or not busy)
      ):
        free_healthy += 1
      slots.append(
          self._format_pool_slot(
              slot_idx=idx,
              port=int(port),
              health=health,
              is_own=is_own,
              locked_other=locked_other,
          )
      )
    return {
        "lock_dir": lock_dir,
        "available_slots_count": free_healthy,
        "total_slots": len(ports),
        "slots": slots,
    }

  def _extra_lease_summary_fields(self, session: Any) -> dict[str, Any]:
    """Returns suite-specific fields added to `active_session` in `status()`."""
    del session
    return {}

  def _extra_status_fields(self) -> dict[str, Any]:
    """Returns suite-specific top-level fields added to `status()`."""
    return {}

  def status(
      self,
      conversation_id: str = "default",
      probe_workers: bool = True,
  ) -> dict[str, Any]:
    """Returns live worker pool health, active lease, and sync metadata."""
    self._maybe_reload_if_stale()
    self._config = windows_bootstrap.load_gemcad_config(
        self._explicit_config_path, allow_benchmark_autodetect=False
    )
    managed = self._sessions.get(conversation_id)
    active_backend = managed.backend if managed else self._default_backend

    src_mtime_iso = ""
    if self._loaded_mtime > 0:
      src_mtime_iso = datetime.datetime.fromtimestamp(
          self._loaded_mtime, tz=datetime.timezone.utc
      ).isoformat()

    lease_summary: dict[str, Any] = {"leased": False, "backend": active_backend}
    if managed is not None:
      sess = managed.session
      leased = int(getattr(sess, "leased_port", 0) or 0) > 0
      lease_summary = {
          "leased": leased,
          "backend": managed.backend,
          "leased_slot": sess.leased_slot if leased else None,
          "leased_port": sess.leased_port if leased else None,
          **self._extra_lease_summary_fields(sess),
          "scratch_dir": sess.scratch_dir,
          "idle_seconds": round(
              unbiased_working_clock_s() - managed.last_used_monotonic, 1
          ),
          "idle_auto_released": managed.idle_auto_released,
      }

    pools: dict[str, Any] = {}
    if probe_workers:
      own_slot = (
          lease_summary.get("leased_slot")
          if lease_summary.get("leased")
          else None
      )
      cloudtop_lock_dir = self._lock_dir_for_backend("cloudtop")
      xbox_lock_dir = self._lock_dir_for_backend("xbox")
      pools["cloudtop"] = self._probe_pool(
          ports=self.active_cloudtop_ports,
          lock_dir=cloudtop_lock_dir,
          own_slot=own_slot if active_backend == "cloudtop" else None,
      )
      if active_backend == "xbox" or os.path.isdir(xbox_lock_dir):
        pools["xbox"] = self._probe_pool(
            ports=self._xbox_ports,
            lock_dir=xbox_lock_dir,
            own_slot=own_slot if active_backend == "xbox" else None,
        )

    return {
        "adapter": self.name,
        "display_name": self.display_name,
        "config": self._config.to_dict(
            cloudtop_ports=self.active_cloudtop_ports
        ),
        **self._extra_status_fields(),
        "synced_source_path": self._source_path,
        "synced_source_mtime_utc": src_mtime_iso,
        "tool_count": len(self._tool_schemas),
        "tools": [t["name"] for t in self._tool_schemas],
        "idle_release_seconds": self._idle_release_s,
        "active_session": lease_summary,
        "worker_pools": pools,
    }

  def reap_idle_sessions(self) -> list[str]:
    """Releases worker leases that have exceeded `idle_release_s`."""
    if self._idle_release_s <= 0:
      return []
    reaped: list[str] = []
    for conv_id, managed in list(self._sessions.items()):
      try_reap = getattr(managed, "try_reap_if_idle", None)
      if callable(try_reap):
        if try_reap(
            idle_release_s=self._idle_release_s,
            close_fn=lambda m=managed: self._close_managed_session(m),
            is_active_fn=lambda m=managed: (
                int(getattr(m.session, "leased_port", 0) or 0) > 0
            ),
        ):
          reaped.append(conv_id)
      else:
        if int(getattr(managed, "in_flight_calls", 0) or 0) > 0:
          continue
        if int(getattr(managed.session, "leased_port", 0) or 0) <= 0:
          continue
        if (
            unbiased_working_clock_s() - managed.last_used_monotonic
        ) >= self._idle_release_s:
          self._close_managed_session(managed)
          managed.idle_auto_released = True
          reaped.append(conv_id)
    return reaped

  def close_all(self) -> None:
    """Releases all active worker leases held by this adapter."""
    for managed in list(self._sessions.values()):
      with contextlib.suppress(Exception):
        self._close_managed_session(managed)
    self._sessions.clear()
