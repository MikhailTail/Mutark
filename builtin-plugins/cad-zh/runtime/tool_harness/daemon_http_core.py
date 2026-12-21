"""Shared HTTP auth, JSON framing, and Win32 helpers for CAD pool daemons."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator, Mapping, MutableMapping, Sequence
from concurrent import futures as _futures
import contextlib
import ctypes
import dataclasses
import getpass
import hashlib
import hmac
from http import client as http_client
from http import server as http_server
import importlib
import json
import math
import os
import pathlib
import queue
import re
import secrets
import socket
import stat
import subprocess
import sys
import threading
import time
import traceback
import types
from typing import Any
import urllib.error
import urllib.request

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "[::1]"})


def unbiased_working_clock_s() -> float:
  """Returns monotonic seconds excluding Windows sleep/hibernate time.

  On Linux and macOS, `time.monotonic()` already pauses during suspend.
  On Windows, `time.monotonic()` (`GetTickCount64`) advances while the machine
  sleeps; `QueryUnbiasedInterruptTime` excludes sleep/hibernate time.
  """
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


AUTH_TOKEN_HEADER = "X-GemCAD-Token"
_TOKEN_EXEMPT_GET_PATHS = ("/health", "/status")
DEFAULT_MAX_POST_BODY_BYTES = 24 * 1024 * 1024
_SAFE_FILENAME_TOKEN_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MULTI_UNDERSCORE_RE = re.compile(r"_+")
_LDAP_UNSAFE_CHARS_RE = re.compile(r"[^a-zA-Z0-9._-]")

_GENERIC_CLIENT_USERS = frozenset({"user", "system", "administrator"})
_GENERIC_LDAP_USERS = frozenset({
    "",
    "user",
    "root",
    "nobody",
    "daemon",
    "system",
    "localservice",
    "networkservice",
    "administrator",
    "defaultaccount",
    "guest",
})
_DEFAULT_LDAP_ENV_KEYS = (
    "GEMCAD_CLIENT_USER",
    "BORG_USER",
    "KOKORO_BUILD_INITIATOR",
    "BUILD_USER",
    "SUDO_USER",
    "LOGNAME",
    "USER",
    "USERNAME",
)
_CORPAGENT_PREFIX_RE = re.compile(
    r"^(?:corpagent-eng-|corpagent-lean-|corpagent-)", re.IGNORECASE
)
_USER_PATH_PATTERNS = (
    re.compile(r"/home/([a-zA-Z0-9._-]+)(?:/|$)"),
    re.compile(r"/Users/([a-zA-Z0-9._-]+)(?:/|$)"),
)
_DAEMON_VERSION_LINE_RE = re.compile(
    r'^DAEMON_VERSION\s*=\s*["\'][^"\']+["\']', re.MULTILINE
)
_DEFAULT_LOOPBACK_ENV_KEYS = ("GEMCAD_DAEMON_TOKEN", "GEMCAD_LOOPBACK_TOKEN")
LOOPBACK_TOKEN_FILENAME = "loopback_worker.token"
_LOOPBACK_DATA_DIR_ENV_KEYS = (
    "GEMCAD_DATA_DIR",
    "ANTIGRAVITY_PLUGIN_DATA",
    "PLUGIN_DATA",
)
_WIN_EPOCH_DELTA_S = 11644473600.0
_WM_GETTEXT = 0x000D
_WM_GETTEXTLENGTH = 0x000E
_SMTO_ABORTIFHUNG = 0x0002
_DEFAULT_WM_GETTEXT_TIMEOUT_MS = 150
_MAX_WM_GETTEXT_CHARS = 4096
_MAX_WIN32_CHILD_CONTROLS = 48
_MAX_WIN32_CHILD_WM_PROBES = 24
_WIN32_EDIT_LIKE_CLASSES = frozenset({"edit", "combobox", "scintilla"})
_MODAL_BUTTON_LABELS = frozenset({
    "ok",
    "cancel",
    "yes",
    "no",
    "retry",
    "ignore",
    "abort",
    "close",
    "help",
    "continue",
    "apply",
    "back",
    "next",
    "finish",
    "browse",
    "browse...",
    "save",
    "don't save",
    "do not save",
})
_WIN32_READONLY_USER32_LOCK = threading.Lock()
_WIN32_READONLY_USER32: Any = None

_posix_pwd: Any = None
_posix_fcntl: Any = None
_win_msvcrt: Any = None
for _mod_attr, _mod_name in (
    ("_posix_pwd", "pwd"),
    ("_posix_fcntl", "fcntl"),
    ("_win_msvcrt", "msvcrt"),
):
  try:
    globals()[_mod_attr] = importlib.import_module(_mod_name)
  except ImportError:
    pass


@dataclasses.dataclass(frozen=True)
class Win32ProcessRecord:
  """Snapshot entry for a matching Windows process.

  Attributes:
    pid: OS process identifier.
    parent_pid: Parent process identifier.
    exe_name: Process executable filename from the snapshot.
    exe_path: Full executable path when queried, else empty string.
    create_time_epoch: Process start timestamp in Unix seconds, or None.
    extra: Optional per-process metadata returned by `on_process_handle`.
  """

  pid: int
  parent_pid: int
  exe_name: str
  exe_path: str
  create_time_epoch: float | None = None
  extra: Mapping[str, Any] = dataclasses.field(default_factory=dict)


def _is_valid_token(value: str) -> bool:
  return bool(value) and "\r" not in value and "\n" not in value


def _is_daemon_token_env_key(key: str) -> bool:
  upper = key.upper()
  return upper in (
      "GEMCAD_DAEMON_TOKEN",
      "GEMCAD_LOOPBACK_TOKEN",
      "GEMCAD_LOOPBACK_TOKEN_PATH",
  ) or (upper.startswith("GEMCAD_") and upper.endswith("_DAEMON_TOKEN"))


def strip_daemon_token_env(
    env: Mapping[str, str] | None = None,
) -> dict[str, str]:
  """Returns a copy of `env` with all GemCAD daemon token env vars removed."""
  src = os.environ if env is None else env
  return {k: v for k, v in src.items() if not _is_daemon_token_env_key(k)}


def scrub_process_daemon_token_env(
    environ: MutableMapping[str, str] | None = None,
) -> None:
  """Removes GemCAD daemon token env vars from `environ` in place."""
  target = os.environ if environ is None else environ
  for key in [k for k in list(target.keys()) if _is_daemon_token_env_key(k)]:
    target.pop(key, None)


_MAX_TOKEN_FILE_BYTES = 4096


def _read_token_file(token_path: str) -> str:
  """Reads a bounded single-line token from a regular file, else `""`."""
  if not token_path:
    return ""
  if os.name == "nt" and os.path.islink(token_path):
    return ""
  flags = (
      os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
  )
  try:
    fd = os.open(token_path, flags)
  except OSError:
    return ""
  try:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
      return ""
    raw = os.read(fd, _MAX_TOKEN_FILE_BYTES + 1)
  except OSError:
    return ""
  finally:
    try:
      os.close(fd)
    except OSError:
      pass
  if len(raw) > _MAX_TOKEN_FILE_BYTES:
    return ""
  try:
    val = raw.decode("utf-8-sig").strip()
  except UnicodeDecodeError:
    return ""
  return val if _is_valid_token(val) else ""


def parse_worker_cli_args(
    argv: Sequence[str], *, default_port: int, default_worker_id: int = 0
) -> tuple[int, int, bool, str]:
  """Parses `<worker_id> <port> [--bridge_only] [--bind_all]` CLI arguments."""
  positional: list[str] = []
  idx = 1
  while idx < len(argv):
    tok = str(argv[idx]).strip()
    if tok in ("--client_user", "--auth_token", "--auth-token"):
      idx += 2
    elif tok.startswith("--"):
      idx += 1
    else:
      positional.append(tok)
      idx += 1
  worker_id = int(positional[0]) if positional else default_worker_id
  listen_port = int(positional[1]) if len(positional) > 1 else default_port
  bind_host = "0.0.0.0" if "--bind_all" in argv else "127.0.0.1"
  return worker_id, listen_port, "--bridge_only" in argv, bind_host


def resolve_client_user(argv: Sequence[str], environ: Mapping[str, str]) -> str:
  """Resolves the human client username from `--client_user` or environment."""
  idx = 1
  while idx < len(argv):
    arg = str(argv[idx]).strip()
    if arg.startswith("--client_user=") and (
        val := arg.split("=", 1)[1].strip()
    ):
      return val
    if arg == "--client_user" and idx + 1 < len(argv):
      val = str(argv[idx + 1]).strip()
      if val and not val.startswith("--"):
        return val
      idx += 1
    idx += 1
  for env_key in ("GEMCAD_CLIENT_USER", "USER", "USERNAME"):
    val = (environ.get(env_key) or "").strip()
    if val and val.lower() not in _GENERIC_CLIENT_USERS:
      return val
  return (environ.get("USERNAME") or "user").strip() or "user"


def resolve_daemon_auth_token(
    argv: Sequence[str],
    environ: Mapping[str, str],
    env_keys: Sequence[str] = _DEFAULT_LOOPBACK_ENV_KEYS,
    *,
    include_loopback_token_path: bool = False,
) -> str:
  """Resolves bearer token, returning `""` if unconfigured or failing closed."""
  cli_configured = False
  idx = 1
  while idx < len(argv):
    tok = str(argv[idx]).strip()
    if tok.startswith(("--auth_token=", "--auth-token=")):
      cli_configured = True
      if _is_valid_token(val := tok.split("=", 1)[1].strip()):
        return val
    elif tok in ("--auth_token", "--auth-token"):
      cli_configured = True
      if idx + 1 < len(argv):
        idx += 1
        if _is_valid_token(val := str(argv[idx]).strip()):
          return val
    idx += 1
  if cli_configured:
    return secrets.token_urlsafe(32)

  env_configured = False
  for env_key in env_keys:
    if env_key in environ:
      env_configured = True
      if val := (environ.get(env_key) or "").strip():
        return val if _is_valid_token(val) else secrets.token_urlsafe(32)
  if include_loopback_token_path and "GEMCAD_LOOPBACK_TOKEN_PATH" in environ:
    env_configured = True
    token = _read_token_file(
        (environ.get("GEMCAD_LOOPBACK_TOKEN_PATH") or "").strip()
    )
    if token:
      return token
  return secrets.token_urlsafe(32) if env_configured else ""


def loopback_auth_headers(
    environ: Mapping[str, str] | None = None,
    *,
    env_keys: Sequence[str] = _DEFAULT_LOOPBACK_ENV_KEYS,
    explicit_token: str = "",
) -> dict[str, str]:
  """Builds `X-GemCAD-Token` headers from explicit token, env, or file.

  Resolution order (strictly read-only; never creates token files):
    1. `explicit_token` when non-empty and valid.
    2. First valid non-empty value in `env_keys`.
    3. `GEMCAD_LOOPBACK_TOKEN_PATH` file when configured (does not fall through
       to data-dir defaults if explicitly set to an unreadable path).
    4. `${data_dir}/loopback_worker.token` for the first non-empty env var in
       `GEMCAD_DATA_DIR`, `ANTIGRAVITY_PLUGIN_DATA`, `PLUGIN_DATA`.

  Args:
    environ: Environment mapping to read token keys from, or `None` to use
      `os.environ`.
    env_keys: Ordered environment variable names checked for non-empty tokens.
    explicit_token: Caller-supplied token taking precedence over environment and
      token-file fallbacks.

  Returns:
    Single-entry `{AUTH_TOKEN_HEADER: token}` dict, or `{}` if unconfigured.
  """
  if _is_valid_token(clean_explicit := explicit_token.strip()):
    return {AUTH_TOKEN_HEADER: clean_explicit}
  eff_env = os.environ if environ is None else environ
  for env_key in env_keys:
    if _is_valid_token(val := (eff_env.get(env_key) or "").strip()):
      return {AUTH_TOKEN_HEADER: val}
  token_path = (eff_env.get("GEMCAD_LOOPBACK_TOKEN_PATH") or "").strip()
  if token_path:
    token = _read_token_file(token_path)
    return {AUTH_TOKEN_HEADER: token} if token else {}
  for data_dir_key in _LOOPBACK_DATA_DIR_ENV_KEYS:
    data_dir = (eff_env.get(data_dir_key) or "").strip()
    if data_dir:
      candidate = os.path.join(
          os.path.expanduser(data_dir), LOOPBACK_TOKEN_FILENAME
      )
      token = _read_token_file(candidate)
      return {AUTH_TOKEN_HEADER: token} if token else {}
  if os.name == "nt":
    home_dir = (
        (eff_env.get("USERPROFILE") or eff_env.get("HOME") or "").strip()
        if environ is not None
        else os.path.expanduser("~")
    )
    win_candidates: list[str] = []
    if home_dir:
      win_candidates.append(
          os.path.join(
              home_dir, ".config", "antigravity_cad", LOOPBACK_TOKEN_FILENAME
          )
      )
    local_app_data = (eff_env.get("LOCALAPPDATA") or "").strip()
    if local_app_data:
      win_candidates.append(
          os.path.join(
              os.path.expanduser(local_app_data),
              "GemCAD",
              LOOPBACK_TOKEN_FILENAME,
          )
      )
    elif home_dir:
      win_candidates.append(
          os.path.join(
              home_dir,
              "AppData",
              "Local",
              "GemCAD",
              LOOPBACK_TOKEN_FILENAME,
          )
      )
    for candidate in win_candidates:
      token = _read_token_file(candidate)
      if token:
        return {AUTH_TOKEN_HEADER: token}
  return {}


def _is_valid_tcp_port(p: str) -> bool:
  return p.isascii() and p.isdigit() and 1 <= int(p) <= 65535


def extract_loopback_host(raw_host: str) -> str:
  """Extracts normalized lowercase hostname for valid `host[:port]`."""
  host = raw_host.strip().lower()
  if host.startswith("["):
    if host.endswith("]"):
      return host
    if "]:" in host:
      h, p = host.rsplit(":", 1)
      return h if _is_valid_tcp_port(p) else ""
    return ""
  if ":" in host:
    h, p = host.rsplit(":", 1)
    return h if _is_valid_tcp_port(p) else ""
  return host


def _get_header_values(headers: Any, name: str) -> list[str]:
  """Returns all occurrences of HTTP header `name`, preserving empty values."""
  get_all = getattr(headers, "get_all", None)
  if callable(get_all):
    return list(get_all(name) or ())
  val = headers.get(name)
  return [] if val is None else [val]


def validate_request(
    headers: Any,
    path: str,
    *,
    auth_token: str,
    is_post: bool,
    bind_host: str = "127.0.0.1",
    token_exempt_get_paths: Sequence[str] = _TOKEN_EXEMPT_GET_PATHS,
    bind_all_error_hint: str = "--auth_token / GEMCAD_DAEMON_TOKEN",
) -> tuple[int, str] | None:
  """Validates Origin, Host, JSON Content-Type, and bearer token headers.

  Args:
    headers: HTTP request header mapping supporting `.get` and optional
      `.get_all`.
    path: Request target path (may include query string).
    auth_token: Expected bearer token, or empty string when token auth is off.
    is_post: Whether the request uses HTTP POST (enforces JSON Content-Type).
    bind_host: Daemon bind address; enforces loopback Host when `"127.0.0.1"`.
    token_exempt_get_paths: Normalized GET route paths exempt from token auth.
    bind_all_error_hint: Flag/env hint included when `--bind_all` lacks auth.

  Returns:
    None when valid, or `(http_status, error_message)` if rejected.
  """
  if _get_header_values(headers, "Origin"):
    return (403, "Cross-origin requests are not permitted")
  hosts = _get_header_values(headers, "Host")
  raw_host = hosts[0] if len(hosts) == 1 else ""
  bad_host_count = len(hosts) != 1

  if bind_host == "127.0.0.1":
    if bad_host_count or extract_loopback_host(raw_host) not in _LOOPBACK_HOSTS:
      return (403, "Non-loopback Host header rejected")
  elif not auth_token:
    return (403, f"Non-loopback --bind_all requires {bind_all_error_hint}")

  if is_post:
    ctype_vals = _get_header_values(headers, "Content-Type")
    raw_ctype = str(ctype_vals[0]) if len(ctype_vals) == 1 else ""
    ctype = raw_ctype.split(";", 1)[0].strip().lower()
    if ctype != "application/json":
      return (415, "Content-Type must be application/json")

  token_exempt = not is_post and path.split("?", 1)[0] in token_exempt_get_paths
  if auth_token and not token_exempt:
    token_vals = _get_header_values(headers, AUTH_TOKEN_HEADER)
    if len(token_vals) > 1:
      return (401, f"Missing or invalid {AUTH_TOKEN_HEADER} header")
    if token_vals:
      supplied = str(token_vals[0]).strip()
    else:
      auth_vals = _get_header_values(headers, "Authorization")
      if len(auth_vals) > 1:
        return (401, f"Missing or invalid {AUTH_TOKEN_HEADER} header")
      auth_hdr = str(auth_vals[0]).strip() if auth_vals else ""
      supplied = (
          auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else ""
      )
    if not hmac.compare_digest(
        supplied.encode("utf-8"), auth_token.encode("utf-8")
    ):
      return (401, f"Missing or invalid {AUTH_TOKEN_HEADER} header")
  return None


def send_json(handler: Any, code: int, payload: Mapping[str, Any]) -> None:
  """Serializes `payload` as JSON and writes the HTTP response to `handler`."""
  try:
    raw = json.dumps(payload, default=str).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(raw)))
    handler.send_header("Connection", "close")
    handler.end_headers()
    handler.wfile.write(raw)
  except (
      BrokenPipeError,
      ConnectionAbortedError,
      ConnectionResetError,
      OSError,
  ):
    pass


def read_json_post_body(
    handler: Any, *, max_body_bytes: int = DEFAULT_MAX_POST_BODY_BYTES
) -> tuple[dict[str, Any] | None, tuple[int, str] | None]:
  """Reads and parses a bounded JSON object body from an HTTP POST request.

  Args:
    handler: `BaseHTTPRequestHandler`-compatible handler with `.headers` and
      `.rfile`.
    max_body_bytes: Maximum accepted request body length in bytes.

  Returns:
    `(parsed_dict, None)` on success, or `(None, (http_status, error_message))`
    when the request headers, size, or JSON payload are invalid.
  """
  if _get_header_values(handler.headers, "Transfer-Encoding"):
    return (None, (400, "Unsupported Transfer-Encoding"))
  cl_vals = _get_header_values(handler.headers, "Content-Length")
  if len(cl_vals) > 1:
    return (None, (400, "Duplicate Content-Length"))
  try:
    length = int((handler.headers.get("Content-Length") or "0").strip())
  except ValueError:
    return (None, (400, "Invalid Content-Length"))
  if length < 0:
    return (None, (400, "Negative Content-Length"))
  if length > max_body_bytes:
    return (None, (413, f"Request body exceeds limit ({max_body_bytes} bytes)"))
  raw = handler.rfile.read(length) if length > 0 else b"{}"
  try:
    body_text = raw.decode("utf-8")
    parsed = json.loads(body_text) if body_text else {}
  except (UnicodeDecodeError, ValueError) as exc:
    return (None, (400, str(exc)))
  if not isinstance(parsed, dict):
    return (None, (400, "Request body must be a JSON object"))
  return (parsed, None)


class AuthenticatedDaemonHandler(http_server.BaseHTTPRequestHandler):
  """Base HTTP handler with auth validation, JSON framing, and quiet logs."""

  _bind_all_hint = "--auth_token / GEMCAD_DAEMON_TOKEN"
  _max_post_body_bytes = DEFAULT_MAX_POST_BODY_BYTES

  def _auth_settings(self) -> tuple[str, str]:
    return ("", "127.0.0.1")

  def log_message(
      self, format: str, *args: Any  # pylint: disable=redefined-builtin
  ) -> None:
    """Suppresses default BaseHTTPRequestHandler stderr request logging."""
    del format, args

  def _send_json(self, code: int, payload: Mapping[str, Any]) -> None:
    send_json(self, code, payload)

  def _reject_if_untrusted(self, *, is_post: bool) -> bool:
    """Rejects untrusted/unauthenticated requests and sends a JSON error."""
    auth_token, bind_host = self._auth_settings()
    err = validate_request(
        self.headers,
        self.path,
        auth_token=auth_token,
        is_post=is_post,
        bind_host=bind_host,
        bind_all_error_hint=self._bind_all_hint,
    )
    if err is None:
      return False
    self._send_json(err[0], {"status": "error", "error": err[1]})
    return True

  def is_request_authenticated(self) -> bool:
    """Returns True when auth is disabled or this request has a valid token."""
    auth_token, bind_host = self._auth_settings()
    if not auth_token:
      return True
    return (
        validate_request(
            self.headers,
            self.path,
            auth_token=auth_token,
            is_post=False,
            bind_host=bind_host,
            token_exempt_get_paths=(),
            bind_all_error_hint=self._bind_all_hint,
        )
        is None
    )

  def _read_json_post_body(self) -> dict[str, Any] | None:
    """Reads a JSON POST body; sends error and returns `None` on failure."""
    body, err = read_json_post_body(
        self, max_body_bytes=self._max_post_body_bytes
    )
    if err is not None:
      self._send_json(err[0], {"status": "error", "error": err[1]})
      return None
    return body


def normalize_optional_timeout(
    raw: Any, minimum_s: float = 5.0
) -> float | None:
  """Parses a positive finite timeout clamped up to `minimum_s`, else `None`."""
  if (
      raw is None
      or isinstance(raw, bool)
      or (isinstance(raw, str) and not raw.strip())
  ):
    return None
  try:
    val = float(raw)
  except (TypeError, ValueError):
    return None
  return max(minimum_s, val) if math.isfinite(val) and val > 0.0 else None


def _resolve_env_timeout(
    environ: Mapping[str, str], env_key: str, minimum_s: float
) -> float | None:
  """Parses an optional timeout env var clamped to `minimum_s`.

  Args:
    environ: Environment variable mapping to query.
    env_key: Variable name holding an optional timeout in seconds.
    minimum_s: Lower bound applied to valid positive numeric values.

  Returns:
    Positive finite timeout clamped up to `minimum_s`, or `None` when `env_key`
    is empty, unset, or invalid.
  """
  if not env_key:
    return None
  return normalize_optional_timeout(
      (environ.get(env_key) or "").strip(), minimum_s
  )


def resolve_bounded_timeout(
    raw: Any,
    default_s: float = 60.0,
    max_s: float | None = 240.0,
    minimum_s: float = 5.0,
    *,
    default_env_key: str = "",
    max_env_key: str = "",
    environ: Mapping[str, str] | None = None,
) -> float:
  """Resolves a timeout clamped into `[minimum_s, effective_max]`.

  Args:
    raw: Optional caller-supplied timeout value; falls back to env/default when
      invalid or omitted.
    default_s: Fallback timeout in seconds when `raw` and `default_env_key` are
      unset.
    max_s: Optional static upper ceiling in seconds, or `None` to leave uncapped
      unless `max_env_key` sets a ceiling.
    minimum_s: Lower bound in seconds applied to resolved values.
    default_env_key: Optional env var overriding `default_s`.
    max_env_key: Optional env var overriding `max_s`.
    environ: Environment mapping to read env keys from, or `None` to use
      `os.environ`.

  Returns:
    Finite timeout in seconds bounded below by `minimum_s` and above by any
    configured maximum.
  """
  eff_env = os.environ if environ is None else environ
  env_max = _resolve_env_timeout(eff_env, max_env_key, minimum_s)
  eff_max = env_max
  if eff_max is None and max_s is not None:
    eff_max = max(minimum_s, float(max_s))
  parsed = normalize_optional_timeout(raw, minimum_s)
  if parsed is not None:
    return min(parsed, eff_max) if eff_max is not None else parsed
  env_default = _resolve_env_timeout(eff_env, default_env_key, minimum_s)
  eff_default = (
      env_default
      if env_default is not None
      else max(minimum_s, float(default_s))
  )
  return min(eff_default, eff_max) if eff_max is not None else eff_default


_STALL_DISABLED_TOKENS = frozenset({"0", "off", "false", "none", "disabled"})


def resolve_optional_stall_s(
    explicit_s: float | None,
    env_var: str,
    default_s: float | None,
    *,
    minimum_s: float = 2.0,
) -> float | None:
  """Resolves an optional stall timeout (`<=0` or `'off'` disables).

  Args:
    explicit_s: Caller-supplied threshold in seconds, or `None` to fall back to
      `env_var` and then `default_s`. Non-positive values disable the check.
    env_var: Environment variable name checked when `explicit_s` is `None`.
    default_s: Default threshold in seconds when neither `explicit_s` nor
      `env_var` provides a valid value, or `None` to disable by default.
    minimum_s: Lower bound applied to enabled positive thresholds.

  Returns:
    Positive threshold clamped to at least `minimum_s`, or `None` when disabled.
  """
  if explicit_s is not None:
    try:
      val = float(explicit_s)
    except (TypeError, ValueError):
      return default_s
    return max(minimum_s, val) if val > 0.0 else None
  raw = os.environ.get(env_var, "").strip()
  if raw:
    if raw.lower() in _STALL_DISABLED_TOKENS:
      return None
    try:
      val = float(raw)
    except ValueError:
      return default_s
    return max(minimum_s, val) if val > 0.0 else None
  if default_s is None or default_s <= 0.0:
    return None
  return max(minimum_s, float(default_s))


def sanitize_for_json(
    value: Any,
    *,
    name_attrs: Sequence[str] = (),
    depth: int = 0,
    max_depth: int = 8,
) -> Any:
  """Converts COM wrappers and Python values into JSON-safe primitives."""
  if depth > max_depth:
    return str(value)
  if value is None or isinstance(value, (bool, int, str)):
    return value
  if isinstance(value, float):
    return None if (math.isnan(value) or math.isinf(value)) else value
  if isinstance(value, pathlib.Path):
    return str(value)
  if isinstance(value, bytes):
    return value.decode("utf-8", errors="replace")
  if isinstance(value, dict):
    return {
        str(k): sanitize_for_json(
            v, name_attrs=name_attrs, depth=depth + 1, max_depth=max_depth
        )
        for k, v in value.items()
    }
  if isinstance(value, (list, tuple, set, frozenset)):
    return [
        sanitize_for_json(
            x, name_attrs=name_attrs, depth=depth + 1, max_depth=max_depth
        )
        for x in value
    ]
  for attr in name_attrs:
    try:
      got = getattr(value, attr, None)
      if isinstance(got, str) and got:
        return f"<{type(value).__name__}: {got}>"
    # COM proxies raise arbitrary pywintypes/dispatch errors on attribute reads.
    except Exception:  # pylint: disable=broad-exception-caught
      continue
  try:
    return str(value)
  # Fallback stringification must not raise on live COM objects.
  except Exception:  # pylint: disable=broad-exception-caught
    return f"<{type(value).__name__}>"


def probe_tcp(host: str, port: int, timeout_s: float = 0.6) -> bool:
  """Returns True when a TCP connection to `(host, port)` succeeds."""
  try:
    with socket.create_connection((host, int(port)), timeout=timeout_s):
      return True
  except OSError:
    return False


def probe_tcp_targets(
    targets: Sequence[tuple[str, int]],
    probe_fn: Callable[[str, int], bool],
    deadline_s: float = 1.2,
) -> dict[tuple[str, int], bool]:
  """Probes `(host, port)` targets concurrently under a wall-clock deadline."""
  if not targets:
    return {}
  eff_deadline = (
      float(deadline_s) if deadline_s and float(deadline_s) > 0 else 1.2
  )
  pool = _futures.ThreadPoolExecutor(
      max_workers=min(8, max(1, len(targets))),
      thread_name_prefix="gemcad-tcp-probe",
  )
  try:
    fut_map = {
        pool.submit(probe_fn, h, int(p)): (h.lower(), int(p))
        for h, p in targets
    }
    done, _ = _futures.wait(fut_map.keys(), timeout=eff_deadline)
    out: dict[tuple[str, int], bool] = {}
    for fut, key in fut_map.items():
      if fut in done:
        try:
          out[key] = bool(fut.result())
        # Probe futures treat unexpected socket errors as unreachable.
        except Exception:  # pylint: disable=broad-exception-caught
          out[key] = False
      else:
        fut.cancel()
        out[key] = False
    return out
  finally:
    pool.shutdown(wait=False, cancel_futures=True)


def _query_image_path_w(k32: Any, wintypes: Any, h_proc: Any) -> str:
  buf = ctypes.create_unicode_buffer(1024)
  sz = wintypes.DWORD(1024)
  if k32.QueryFullProcessImageNameW(h_proc, 0, buf, ctypes.byref(sz)):
    return str(buf.value or "")
  return ""


def _read_process_metadata(
    k32: Any,
    wintypes: Any,
    pid: int,
    *,
    query_image_path: bool,
    query_times: bool,
    on_process_handle: Callable[[Any, int], Mapping[str, Any]] | None,
) -> tuple[str, float | None, dict[str, Any]]:
  """Queries optional image path, creation time, and callback data for a PID.

  Args:
    k32: Loaded `ctypes.windll.kernel32` module handle.
    wintypes: `ctypes.wintypes` module used to construct Win32 structs.
    pid: Target Windows process identifier.
    query_image_path: Whether to resolve the process executable path.
    query_times: Whether to query the process creation epoch timestamp.
    on_process_handle: Optional `(handle, pid)` callback returning extra
      metadata, or `None`.

  Returns:
    Tuple `(exe_path, create_time_epoch, extra)`, with `create_time_epoch` set
    to `None` when disabled or unavailable.
  """
  exe_path, create_epoch, extra = "", None, {}
  if not (query_image_path or query_times or on_process_handle is not None):
    return exe_path, create_epoch, extra
  hp = k32.OpenProcess(0x1000, False, pid)
  if not hp:
    return exe_path, create_epoch, extra
  try:
    if query_image_path:
      exe_path = _query_image_path_w(k32, wintypes, hp)
    if query_times:
      ft = [wintypes.FILETIME() for _ in range(4)]
      if k32.GetProcessTimes(hp, *[ctypes.byref(x) for x in ft]):
        c100 = (int(ft[0].dwHighDateTime) << 32) | int(ft[0].dwLowDateTime)
        if c100 > 0:
          create_epoch = round((c100 / 1e7) - _WIN_EPOCH_DELTA_S, 3)
    if on_process_handle is not None:
      extra = dict(on_process_handle(hp, pid) or {})
  finally:
    k32.CloseHandle(hp)
  return exe_path, create_epoch, extra


def iter_win32_processes(
    target_exe_names: Collection[str],
    *,
    strip_ext: bool = False,
    query_image_path: bool = True,
    query_times: bool = False,
    on_process_handle: Callable[[Any, int], Mapping[str, Any]] | None = None,
    raise_on_error: bool = False,
) -> list[Win32ProcessRecord]:
  """Enumerates Windows processes matching any name in `target_exe_names`.

  Args:
    target_exe_names: Case-insensitive executable names to match.
    strip_ext: Whether to strip `.exe` when comparing/storing `exe_name`.
    query_image_path: Whether to populate `Win32ProcessRecord.exe_path`.
    query_times: Whether to populate `create_time_epoch` via `GetProcessTimes`.
    on_process_handle: Optional `(handle, pid)` callback producing extra
      per-process fields, or `None` to skip.
    raise_on_error: Whether Toolhelp32 API failures raise `OSError` instead of
      returning an empty list.

  Returns:
    List of matching `Win32ProcessRecord` entries (empty on non-Windows).
  """
  if os.name != "nt":
    return []
  found: list[Win32ProcessRecord] = []
  targets = {name.lower() for name in target_exe_names}
  try:
    from ctypes import wintypes  # pylint: disable=g-import-not-at-top

    class _PE32W(ctypes.Structure):
      _fields_ = [
          ("dwSize", wintypes.DWORD),
          ("cntUsage", wintypes.DWORD),
          ("th32ProcessID", wintypes.DWORD),
          ("th32DefaultHeapID", ctypes.c_size_t),
          ("th32ModuleID", wintypes.DWORD),
          ("cntThreads", wintypes.DWORD),
          ("th32ParentProcessID", wintypes.DWORD),
          ("pcPriClassBase", wintypes.LONG),
          ("dwFlags", wintypes.DWORD),
          ("szExeFile", wintypes.WCHAR * 260),
      ]

    windll: Any = getattr(ctypes, "windll", None)
    if windll is None:
      return []
    k32 = windll.kernel32
    snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
    if not snap or snap == wintypes.HANDLE(-1).value:
      if raise_on_error:
        raise OSError("CreateToolhelp32Snapshot failed")
      return []
    try:
      pe = _PE32W()
      pe.dwSize = ctypes.sizeof(_PE32W)  # pylint: disable=invalid-name
      ok = k32.Process32FirstW(snap, ctypes.byref(pe))
      if not ok and raise_on_error:
        raise OSError("Process32FirstW failed")
      while ok:
        raw_exe = str(pe.szExeFile or "")
        cmp_name = (
            os.path.splitext(raw_exe)[0].lower()
            if strip_ext
            else raw_exe.lower()
        )
        pid = int(pe.th32ProcessID)
        if cmp_name in targets and pid > 0:
          exe_path, create_epoch, extra = _read_process_metadata(
              k32,
              wintypes,
              pid,
              query_image_path=query_image_path,
              query_times=query_times,
              on_process_handle=on_process_handle,
          )
          found.append(
              Win32ProcessRecord(
                  pid=pid,
                  parent_pid=int(pe.th32ParentProcessID),
                  exe_name=raw_exe,
                  exe_path=exe_path,
                  create_time_epoch=create_epoch,
                  extra=extra,
              )
          )
        ok = k32.Process32NextW(snap, ctypes.byref(pe))
    finally:
      k32.CloseHandle(snap)
  except OSError:
    if raise_on_error:
      raise
    return found
  # ctypes/Win32 failures outside OSError degrade to partial snapshot results.
  except Exception:  # pylint: disable=broad-exception-caught
    return found
  return found


def _load_win32_user32_and_kernel32(
    *, prefer_private_windll: bool = True
) -> tuple[Any, Any]:
  """Returns `(user32, kernel32)` handles, preferring private `WinDLL`."""
  if prefer_private_windll:
    win_dll_cls: Any = getattr(ctypes, "WinDLL", None)
    if callable(win_dll_cls):
      try:
        return (
            win_dll_cls("user32", use_last_error=True),
            win_dll_cls("kernel32", use_last_error=True),
        )
      # Test stubs or partial Win32 environments may reject private WinDLL load.
      except (OSError, AttributeError, ValueError, TypeError):
        pass
  windll: Any = getattr(ctypes, "windll", None)
  if windll is None:
    return None, None
  return getattr(windll, "user32", None), getattr(windll, "kernel32", None)


def _is_private_windll_handle(dll_handle: Any, attr_name: str) -> bool:
  """Returns True when `dll_handle` is a private `WinDLL`, not `windll`."""
  if dll_handle is None:
    return False
  shared_windll = getattr(ctypes, "windll", None)
  if shared_windll is None:
    return callable(getattr(ctypes, "WinDLL", None))
  return dll_handle is not getattr(shared_windll, attr_name, None)


def _safe_ctypes_pointer(ctype_cls: Any) -> Any:
  """Returns `ctypes.POINTER(ctype_cls)` or `c_void_p` for test stubs."""
  try:
    return ctypes.POINTER(ctype_cls)
  except TypeError:
    return ctypes.c_void_p


def _set_ctypes_sig(
    dll_handle: Any, fn_name: str, argtypes: list[Any], restype: Any
) -> None:
  """Applies argtypes/restype when `fn_name` exists on `dll_handle`."""
  func = getattr(dll_handle, fn_name, None)
  if func is not None:
    with contextlib.suppress(AttributeError, TypeError, ValueError):
      func.argtypes = argtypes
      func.restype = restype


def _configure_kernel32_argtypes(kernel32: Any, wintypes: Any) -> None:
  """Sets 64-bit-safe ctypes signatures on a private `kernel32` handle."""
  if not _is_private_windll_handle(kernel32, "kernel32"):
    return
  dword_t = getattr(wintypes, "DWORD", ctypes.c_uint32)
  bool_t = getattr(wintypes, "BOOL", ctypes.c_int)
  lpwstr_t = getattr(wintypes, "LPWSTR", ctypes.c_wchar_p)
  _set_ctypes_sig(
      kernel32, "OpenProcess", [dword_t, bool_t, dword_t], ctypes.c_void_p
  )
  _set_ctypes_sig(
      kernel32,
      "QueryFullProcessImageNameW",
      [ctypes.c_void_p, dword_t, lpwstr_t, _safe_ctypes_pointer(dword_t)],
      bool_t,
  )
  _set_ctypes_sig(kernel32, "CloseHandle", [ctypes.c_void_p], bool_t)


def _configure_user32_argtypes(
    user32: Any,
    wintypes: Any,
    enum_proc_t: Any,
    *,
    configure_owner_enabled: bool = False,
) -> None:
  """Sets 64-bit-safe ctypes signatures on a private `user32` handle."""
  if not _is_private_windll_handle(user32, "user32"):
    return
  hwnd_t = getattr(wintypes, "HWND", ctypes.c_void_p)
  bool_t = getattr(wintypes, "BOOL", ctypes.c_int)
  dword_t = getattr(wintypes, "DWORD", ctypes.c_uint32)
  lpwstr_t = getattr(wintypes, "LPWSTR", ctypes.c_wchar_p)
  uint_t = getattr(wintypes, "UINT", ctypes.c_uint)
  lparam_t = getattr(wintypes, "LPARAM", ctypes.c_ssize_t)
  rect_t = getattr(wintypes, "RECT", None)
  _set_ctypes_sig(user32, "IsWindowVisible", [hwnd_t], bool_t)
  _set_ctypes_sig(
      user32,
      "GetWindowThreadProcessId",
      [hwnd_t, _safe_ctypes_pointer(dword_t)],
      dword_t,
  )
  _set_ctypes_sig(
      user32, "GetClassNameW", [hwnd_t, lpwstr_t, ctypes.c_int], ctypes.c_int
  )
  _set_ctypes_sig(
      user32, "GetWindowTextW", [hwnd_t, lpwstr_t, ctypes.c_int], ctypes.c_int
  )
  _set_ctypes_sig(user32, "GetWindowTextLengthW", [hwnd_t], ctypes.c_int)
  _set_ctypes_sig(user32, "GetWindow", [hwnd_t, uint_t], hwnd_t)
  _set_ctypes_sig(user32, "IsIconic", [hwnd_t], bool_t)
  if rect_t is not None:
    _set_ctypes_sig(
        user32, "GetWindowRect", [hwnd_t, _safe_ctypes_pointer(rect_t)], bool_t
    )
  _set_ctypes_sig(
      user32, "EnumChildWindows", [hwnd_t, enum_proc_t, lparam_t], bool_t
  )
  if configure_owner_enabled:
    _set_ctypes_sig(user32, "IsWindowEnabled", [hwnd_t], bool_t)
  _set_ctypes_sig(user32, "IsHungAppWindow", [hwnd_t], bool_t)
  _set_ctypes_sig(
      user32,
      "SendMessageTimeoutW",
      [
          hwnd_t,
          uint_t,
          ctypes.c_size_t,
          ctypes.c_void_p,
          uint_t,
          uint_t,
          _safe_ctypes_pointer(ctypes.c_size_t),
      ],
      ctypes.c_ssize_t,
  )
  _set_ctypes_sig(user32, "EnumWindows", [enum_proc_t, lparam_t], bool_t)


def _collect_win32_pid_subtree(
    kernel32: Any,
    wintypes: Any,
    root_pid: int,
    *,
    exe_by_pid_out: dict[int, str] | None = None,
) -> list[int]:
  """Returns sorted `[root_pid, ...descendant_pids]` via Toolhelp32."""

  class _ProcEntry32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_void_p),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]

  if _is_private_windll_handle(kernel32, "kernel32"):
    _set_ctypes_sig(
        kernel32,
        "CreateToolhelp32Snapshot",
        [wintypes.DWORD, wintypes.DWORD],
        ctypes.c_void_p,
    )
    _set_ctypes_sig(
        kernel32,
        "Process32FirstW",
        [ctypes.c_void_p, ctypes.c_void_p],
        wintypes.BOOL,
    )
    _set_ctypes_sig(
        kernel32,
        "Process32NextW",
        [ctypes.c_void_p, ctypes.c_void_p],
        wintypes.BOOL,
    )
    _set_ctypes_sig(kernel32, "CloseHandle", [ctypes.c_void_p], wintypes.BOOL)

  children_by_parent: dict[int, list[int]] = {}
  snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
  if snapshot and snapshot != ctypes.c_void_p(-1).value:
    try:
      entry = _ProcEntry32W()
      setattr(entry, "dwSize", ctypes.sizeof(_ProcEntry32W))
      has_next = bool(kernel32.Process32FirstW(snapshot, ctypes.byref(entry)))
      while has_next:
        child_pid = int(entry.th32ProcessID or 0)
        parent_pid = int(entry.th32ParentProcessID or 0)
        if child_pid > 0:
          children_by_parent.setdefault(parent_pid, []).append(child_pid)
          if exe_by_pid_out is not None:
            exe_by_pid_out[child_pid] = (
                str(entry.szExeFile or "").strip().lower()
            )
        has_next = bool(kernel32.Process32NextW(snapshot, ctypes.byref(entry)))
    finally:
      kernel32.CloseHandle(snapshot)

  pids_seen: set[int] = {root_pid}
  stack: list[int] = [root_pid]
  while stack:
    current_pid = stack.pop()
    for child_pid in children_by_parent.get(current_pid, ()):
      if child_pid not in pids_seen:
        pids_seen.add(child_pid)
        stack.append(child_pid)
  return sorted(pids_seen)


def _query_win32_proc_cpu_io(
    kernel32: Any, wintypes: Any, io_counters_cls: Any, pid: int
) -> tuple[bool, float, int, int]:
  """Reads CPU seconds, R/W I/O bytes, and other I/O bytes for one PID."""
  proc_handle = kernel32.OpenProcess(0x1000, False, pid)
  if not proc_handle:
    return False, 0.0, 0, 0
  cpu_s = 0.0
  io_rw = 0
  io_other = 0
  got_sample = False
  try:
    exit_code = wintypes.DWORD(0)
    if (
        not kernel32.GetExitCodeProcess(proc_handle, ctypes.byref(exit_code))
        or int(exit_code.value) != 259
    ):
      return False, 0.0, 0, 0
    created_ft = wintypes.FILETIME()
    exited_ft = wintypes.FILETIME()
    kernel_ft = wintypes.FILETIME()
    user_ft = wintypes.FILETIME()
    if kernel32.GetProcessTimes(
        proc_handle,
        ctypes.byref(created_ft),
        ctypes.byref(exited_ft),
        ctypes.byref(kernel_ft),
        ctypes.byref(user_ft),
    ):
      kernel_ticks = (int(kernel_ft.dwHighDateTime) << 32) | int(
          kernel_ft.dwLowDateTime
      )
      user_ticks = (int(user_ft.dwHighDateTime) << 32) | int(
          user_ft.dwLowDateTime
      )
      cpu_s = (kernel_ticks + user_ticks) / 1e7
      got_sample = True
    io_counters = io_counters_cls()
    if kernel32.GetProcessIoCounters(proc_handle, ctypes.byref(io_counters)):
      io_rw = int(io_counters.ReadTransferCount) + int(
          io_counters.WriteTransferCount
      )
      io_other = int(io_counters.OtherTransferCount)
      got_sample = True
  finally:
    kernel32.CloseHandle(proc_handle)
  return got_sample, cpu_s, io_rw, io_other


def sample_win32_process_tree_activity(
    root_pid: int,
    *,
    exclude_child_exes: Collection[str] = (),
) -> dict[str, Any]:
  """Samples aggregate Win32 process-tree CPU time and Read/Write/Other I/O.

  Args:
    root_pid: Root OS process identifier whose subtree is sampled.
    exclude_child_exes: Optional case-insensitive executable filenames ignored
      for descendant child processes (never excludes `root_pid` itself).

  Returns:
    Metrics dict with `available`, `root_pid`, `pids`, `proc_tree_count`,
    `cpu_time_s`, `io_total_bytes`, `io_rw_bytes`, and `io_other_bytes`
    (`available=False` on error/non-Windows).
  """
  pid_int = int(root_pid or 0)
  if os.name != "nt" or pid_int <= 0:
    return {
        "available": False,
        "root_pid": pid_int,
        "pids": [pid_int] if pid_int > 0 else [],
    }
  try:
    from ctypes import wintypes  # pylint: disable=g-import-not-at-top

    _, raw_k32 = _load_win32_user32_and_kernel32()
    kernel32: Any = raw_k32
    if kernel32 is None:
      return {"available": False, "root_pid": pid_int, "pids": [pid_int]}

    class _IoCounters(ctypes.Structure):
      _fields_ = [
          ("ReadOperationCount", ctypes.c_uint64),
          ("WriteOperationCount", ctypes.c_uint64),
          ("OtherOperationCount", ctypes.c_uint64),
          ("ReadTransferCount", ctypes.c_uint64),
          ("WriteTransferCount", ctypes.c_uint64),
          ("OtherTransferCount", ctypes.c_uint64),
      ]

    if _is_private_windll_handle(kernel32, "kernel32"):
      _configure_kernel32_argtypes(kernel32, wintypes)
      _set_ctypes_sig(
          kernel32,
          "GetExitCodeProcess",
          [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)],
          wintypes.BOOL,
      )
      _set_ctypes_sig(
          kernel32,
          "GetProcessTimes",
          [
              ctypes.c_void_p,
              ctypes.POINTER(wintypes.FILETIME),
              ctypes.POINTER(wintypes.FILETIME),
              ctypes.POINTER(wintypes.FILETIME),
              ctypes.POINTER(wintypes.FILETIME),
          ],
          wintypes.BOOL,
      )
      _set_ctypes_sig(
          kernel32,
          "GetProcessIoCounters",
          [ctypes.c_void_p, ctypes.POINTER(_IoCounters)],
          wintypes.BOOL,
      )

    excluded_exes = {
        str(exe).strip().lower() for exe in exclude_child_exes if exe
    }
    exe_by_pid: dict[int, str] = {}
    if excluded_exes:
      target_pids = _collect_win32_pid_subtree(
          kernel32, wintypes, pid_int, exe_by_pid_out=exe_by_pid
      )
    else:
      target_pids = _collect_win32_pid_subtree(kernel32, wintypes, pid_int)
    total_cpu_s = 0.0
    total_io_rw_bytes = 0
    total_io_other_bytes = 0
    sampled_pids: list[int] = []
    for proc_pid in target_pids:
      if (
          excluded_exes
          and proc_pid != pid_int
          and exe_by_pid.get(proc_pid, "") in excluded_exes
      ):
        continue
      got_sample, cpu_s, proc_io_rw, proc_io_other = _query_win32_proc_cpu_io(
          kernel32, wintypes, _IoCounters, proc_pid
      )
      if got_sample:
        sampled_pids.append(proc_pid)
        total_cpu_s += cpu_s
        total_io_rw_bytes += proc_io_rw
        total_io_other_bytes += proc_io_other
    total_io_bytes = total_io_rw_bytes + total_io_other_bytes
    return {
        "available": bool(sampled_pids),
        "root_pid": pid_int,
        "pids": sampled_pids or [pid_int],
        "proc_tree_count": len(sampled_pids),
        "cpu_time_s": round(total_cpu_s, 4),
        "io_total_bytes": int(total_io_bytes),
        "io_rw_bytes": int(total_io_rw_bytes),
        "io_other_bytes": int(total_io_other_bytes),
    }
  except (OSError, AttributeError, ValueError, TypeError, ctypes.ArgumentError):
    return {"available": False, "root_pid": pid_int, "pids": [pid_int]}


def _is_win32_edit_like_class(class_name: str) -> bool:
  cls_low = str(class_name or "").strip().lower()
  return cls_low in _WIN32_EDIT_LIKE_CLASSES or cls_low.startswith("richedit")


def _read_win32_window_text(
    user32: Any, hwnd: Any, *, max_chars: int = _MAX_WM_GETTEXT_CHARS
) -> str:
  text_len = int(user32.GetWindowTextLengthW(hwnd) or 0)
  if text_len <= 0:
    return ""
  buf_cap = min(text_len, max(1, int(max_chars))) + 1
  text_buf = ctypes.create_unicode_buffer(buf_cap)
  user32.GetWindowTextW(hwnd, text_buf, buf_cap)
  return text_buf.value.strip()


def read_win32_window_text_readonly(
    user32: Any,
    hwnd: Any,
    *,
    class_name: str = "",
    timeout_ms: int = _DEFAULT_WM_GETTEXT_TIMEOUT_MS,
    max_chars: int = _MAX_WM_GETTEXT_CHARS,
    fallback_on_empty_caption: bool = True,
    timed_out_out: list[bool] | None = None,
) -> str:
  """Reads Win32 window/control text without ever blocking on a hung window.

  Uses non-blocking `GetWindowTextW` first. For edit-like controls
  (`Edit`/`ComboBox`/`RichEdit`/`Scintilla`) or cross-process child controls
  whose stored caption is empty, falls back to a strictly read-only, bounded
  `SendMessageTimeoutW(WM_GETTEXT, SMTO_ABORTIFHUNG)` skipped immediately when
  `IsHungAppWindow(hwnd)` is true.

  Args:
    user32: Loaded `user32` ctypes handle.
    hwnd: Target Win32 window/control handle.
    class_name: Optional Win32 class name for edit-control detection.
    timeout_ms: Per-message `SendMessageTimeoutW` timeout in milliseconds.
    max_chars: Maximum characters to read.
    fallback_on_empty_caption: Whether to issue bounded `WM_GETTEXT` when
      `GetWindowTextW` returns empty text.
    timed_out_out: Optional 1-element list set to `[True]` if
      `SendMessageTimeoutW` fails/times out so callers can stop probing sibling
      controls on a slow dialog.

  Returns:
    Stripped control/window text, or `""` on error/unavailable text.
  """
  if user32 is None or not hwnd:
    return ""
  eff_max = max(1, int(max_chars))
  try:
    caption = _read_win32_window_text(user32, hwnd, max_chars=eff_max)
  except Exception:  # pylint: disable=broad-exception-caught
    caption = ""
  is_edit_like = _is_win32_edit_like_class(class_name)
  need_wm_gettext = is_edit_like or (fallback_on_empty_caption and not caption)
  if not need_wm_gettext or not hasattr(user32, "SendMessageTimeoutW"):
    return caption
  try:
    from ctypes import wintypes  # pylint: disable=g-import-not-at-top

    win_hwnd: Any = wintypes.HWND(int(hwnd))
  except Exception:  # pylint: disable=broad-exception-caught
    win_hwnd = int(hwnd)
  try:
    if hasattr(user32, "IsHungAppWindow") and user32.IsHungAppWindow(win_hwnd):
      return caption
  except Exception:  # pylint: disable=broad-exception-caught
    return caption
  eff_timeout_ms = max(50, int(timeout_ms))
  try:
    len_res = ctypes.c_size_t(0)
    if not user32.SendMessageTimeoutW(
        win_hwnd,
        _WM_GETTEXTLENGTH,
        0,
        0,
        _SMTO_ABORTIFHUNG,
        eff_timeout_ms,
        ctypes.byref(len_res),
    ):
      if timed_out_out is not None and timed_out_out:
        timed_out_out[0] = True
      return caption
    text_len = int(len_res.value or 0)
    if text_len <= 0:
      return "" if is_edit_like else caption
    buf_cap = min(text_len, eff_max) + 1
    buf = ctypes.create_unicode_buffer(buf_cap)
    copied = ctypes.c_size_t(0)
    if not user32.SendMessageTimeoutW(
        win_hwnd,
        _WM_GETTEXT,
        ctypes.c_size_t(buf_cap),
        ctypes.byref(buf),
        _SMTO_ABORTIFHUNG,
        eff_timeout_ms,
        ctypes.byref(copied),
    ):
      if timed_out_out is not None and timed_out_out:
        timed_out_out[0] = True
      return caption
    return buf.value.strip() or caption
  except Exception:  # pylint: disable=broad-exception-caught
    return caption


def _get_cached_readonly_user32() -> Any:
  """Returns a lazily cached private `user32` handle with safe text argtypes."""
  global _WIN32_READONLY_USER32
  if os.name != "nt":
    return None
  with _WIN32_READONLY_USER32_LOCK:
    if _WIN32_READONLY_USER32 is not None:
      return _WIN32_READONLY_USER32
    raw_u32, _ = _load_win32_user32_and_kernel32()
    if raw_u32 is None:
      return None
    try:
      from ctypes import wintypes  # pylint: disable=g-import-not-at-top

      if _is_private_windll_handle(raw_u32, "user32"):
        hwnd_t = getattr(wintypes, "HWND", ctypes.c_void_p)
        bool_t = getattr(wintypes, "BOOL", ctypes.c_int)
        lpwstr_t = getattr(wintypes, "LPWSTR", ctypes.c_wchar_p)
        uint_t = getattr(wintypes, "UINT", ctypes.c_uint)
        _set_ctypes_sig(
            raw_u32,
            "GetWindowTextW",
            [hwnd_t, lpwstr_t, ctypes.c_int],
            ctypes.c_int,
        )
        _set_ctypes_sig(raw_u32, "GetWindowTextLengthW", [hwnd_t], ctypes.c_int)
        _set_ctypes_sig(raw_u32, "IsHungAppWindow", [hwnd_t], bool_t)
        _set_ctypes_sig(
            raw_u32,
            "SendMessageTimeoutW",
            [
                hwnd_t,
                uint_t,
                ctypes.c_size_t,
                ctypes.c_void_p,
                uint_t,
                uint_t,
                _safe_ctypes_pointer(ctypes.c_size_t),
            ],
            ctypes.c_ssize_t,
        )
    except Exception:  # pylint: disable=broad-exception-caught
      pass
    _WIN32_READONLY_USER32 = raw_u32
    return _WIN32_READONLY_USER32


def read_win32_hwnd_text_readonly(
    hwnd: Any,
    *,
    class_name: str = "",
    timeout_ms: int = _DEFAULT_WM_GETTEXT_TIMEOUT_MS,
    max_chars: int = _MAX_WM_GETTEXT_CHARS,
    fallback_on_empty_caption: bool = True,
    user32: Any = None,
    timed_out_out: list[bool] | None = None,
) -> str:
  """Convenience wrapper calling `read_win32_window_text_readonly` with cached `user32`."""
  u32 = user32 if user32 is not None else _get_cached_readonly_user32()
  if u32 is None or not hwnd:
    return ""
  return read_win32_window_text_readonly(
      u32,
      hwnd,
      class_name=class_name,
      timeout_ms=timeout_ms,
      max_chars=max_chars,
      fallback_on_empty_caption=fallback_on_empty_caption,
      timed_out_out=timed_out_out,
  )


def _is_generic_modal_button_text(text: str) -> bool:
  cleaned = " ".join(str(text or "").replace("&", "").split()).strip().lower()
  return not cleaned or cleaned in _MODAL_BUTTON_LABELS


def format_blocking_dialog_summaries(
    dialogs: Sequence[Mapping[str, Any]] | None,
    *,
    max_dialogs: int = 3,
    max_body_chars: int = 160,
) -> str:
  """Formats concise dialog titles plus non-button body snippets for error logs."""
  if not dialogs:
    return ""
  parts: list[str] = []
  for dlg in list(dialogs)[: max(1, int(max_dialogs))]:
    if not isinstance(dlg, Mapping):
      continue
    title = str(dlg.get("title") or "(untitled)").strip() or "(untitled)"
    title_low = title.lower()
    raw_snippets: list[str] = []
    direct_text = str(dlg.get("text") or "").strip()
    if direct_text:
      raw_snippets.append(direct_text)
    raw_texts = dlg.get("texts")
    if isinstance(raw_texts, Sequence) and not isinstance(
        raw_texts, (str, bytes)
    ):
      for item in raw_texts:
        s_item = str(item or "").strip()
        if s_item:
          raw_snippets.append(s_item)
    raw_children = dlg.get("children")
    if isinstance(raw_children, Sequence) and not isinstance(
        raw_children, (str, bytes)
    ):
      for child in raw_children:
        if not isinstance(child, Mapping):
          continue
        ccls = str(child.get("class_name") or "").strip().lower()
        if "button" in ccls:
          continue
        ctxt = str(child.get("text") or "").strip()
        if ctxt:
          raw_snippets.append(ctxt)
    body_parts: list[str] = []
    seen_low: set[str] = {title_low}
    for snip in raw_snippets:
      norm = " ".join(snip.split()).strip()
      if not norm or _is_generic_modal_button_text(norm):
        continue
      norm_low = norm.lower()
      if norm_low in seen_low:
        continue
      seen_low.add(norm_low)
      body_parts.append(norm)
    if body_parts:
      body_joined = " | ".join(body_parts)
      if len(body_joined) > max_body_chars:
        body_joined = body_joined[: max(1, max_body_chars - 3)].rstrip() + "..."
      parts.append(f"{title!r} ({body_joined!r})")
    else:
      parts.append(repr(title))
  return ", ".join(parts)


def _read_win32_class_name(u32: Any, hwnd: Any) -> str:
  cbuf = ctypes.create_unicode_buffer(256)
  u32.GetClassNameW(hwnd, cbuf, 256)
  return cbuf.value.strip()


def _read_win32_rect_info(
    u32: Any,
    wintypes: Any,
    hwnd: Any,
    primary_w: int,
    primary_h: int,
) -> tuple[list[int], bool, bool]:
  """Reads window bounds, off-primary-monitor status, and minimized state."""
  rect_list: list[int] = []
  off_primary, minimized = False, False
  with contextlib.suppress(Exception):
    minimized = bool(u32.IsIconic(hwnd))
  with contextlib.suppress(Exception):
    rc = wintypes.RECT()
    if u32.GetWindowRect(hwnd, ctypes.byref(rc)):
      rect_list = [int(rc.left), int(rc.top), int(rc.right), int(rc.bottom)]
      if primary_w > 0 and primary_h > 0:
        cx, cy = (rc.left + rc.right) / 2.0, (rc.top + rc.bottom) / 2.0
        off_primary = bool(
            cx < 0
            or cy < 0
            or cx >= primary_w
            or cy >= primary_h
            or rc.right <= 0
            or rc.bottom <= 0
            or rc.left >= primary_w
            or rc.top >= primary_h
        )
  return rect_list, off_primary, minimized


def _enum_win32_children(
    u32: Any, enum_proc_t: Any, hwnd: Any
) -> list[dict[str, Any]]:
  """Collects visible non-empty child controls for a Win32 parent window."""
  children: list[dict[str, Any]] = []
  wm_probes_used = [0]
  wm_timed_out = [False]

  def _child_cb(chwnd: Any, clparam: Any) -> bool:
    del clparam
    if len(children) >= _MAX_WIN32_CHILD_CONTROLS:
      return False
    try:
      if not u32.IsWindowVisible(chwnd):
        return True
      class_name = _read_win32_class_name(u32, chwnd)
      allow_wm = (
          not wm_timed_out[0] and wm_probes_used[0] < _MAX_WIN32_CHILD_WM_PROBES
      )
      caption = _read_win32_window_text(u32, chwnd)
      need_wm = _is_win32_edit_like_class(class_name) or not caption
      if need_wm and allow_wm and hasattr(u32, "SendMessageTimeoutW"):
        wm_probes_used[0] += 1
        ctxt = read_win32_window_text_readonly(
            u32,
            chwnd,
            class_name=class_name,
            timed_out_out=wm_timed_out,
        )
      else:
        ctxt = caption
      if not ctxt:
        return True
      children.append({
          "hwnd": int(chwnd),
          "class_name": class_name,
          "text": ctxt,
      })
    # Individual child Win32 handle queries must not abort EnumChildWindows.
    except Exception:  # pylint: disable=broad-exception-caught
      pass
    return True

  u32.EnumChildWindows(hwnd, enum_proc_t(_child_cb), 0)
  return children


def enum_win32_windows(
    target_pids: Collection[int] | None = None,
    *,
    exe_names: Collection[str] = (),
    include_title: bool = False,
    include_class: bool = False,
    include_owner: bool = False,
    include_owner_enabled: bool = False,
    skip_owned: bool = False,
    include_classes: Collection[str] = (),
    exclude_classes: Collection[str] = (),
    include_rect: bool = False,
    include_children: bool = False,
    default_title: str = "",
    skip_window_fn: Callable[[str, str, int], bool] | None = None,
) -> list[dict[str, Any]]:
  """Enumerates visible Win32 windows matching PIDs or executable names.

  Args:
    target_pids: Collection of positive PIDs to include, or `None` to inspect
      all PIDs (optionally filtered by `exe_names`).
    exe_names: Case-insensitive executable filenames matched when `exe_names` is
      non-empty.
    include_title: Whether to include window title text (`title`).
    include_class: Whether to include Win32 class name (`class_name`).
    include_owner: Whether to include owner HWND (`owner_hwnd`).
    include_owner_enabled: Whether to query `IsWindowEnabled` on `owner_hwnd`
      and populate `owner_enabled` (`None` when unowned).
    skip_owned: Whether to exclude windows that have an owner window.
    include_classes: Case-sensitive class names to retain when non-empty.
    exclude_classes: Lowercase window class names to omit.
    include_rect: Whether to include `rect`, `off_primary_monitor`, and
      `minimized` metadata.
    include_children: Whether to enumerate visible child controls (`children`).
    default_title: Fallback title used when `title` is empty.
    skip_window_fn: Optional predicate `(title, cls, owner_hwnd) -> bool`
      returning `True` to skip a window, or `None`.

  Returns:
    List of per-window metadata dicts (empty on non-Windows).
  """
  if os.name != "nt":
    return []
  pids = {int(p) for p in target_pids or () if int(p) > 0}
  names_set = {n.lower() for n in exe_names}
  include_cls_set = {str(c) for c in include_classes}
  if target_pids is not None and not pids and not names_set:
    return []
  rows: list[dict[str, Any]] = []
  try:
    from ctypes import wintypes  # pylint: disable=g-import-not-at-top

    raw_u32, raw_k32 = _load_win32_user32_and_kernel32()
    u32: Any = raw_u32
    k32: Any = raw_k32
    winfunctype: Any = getattr(ctypes, "WINFUNCTYPE", None)
    if u32 is None or winfunctype is None:
      return []
    enum_proc_t = winfunctype(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    _configure_user32_argtypes(
        u32,
        wintypes,
        enum_proc_t,
        configure_owner_enabled=include_owner_enabled,
    )
    if k32 is not None:
      _configure_kernel32_argtypes(k32, wintypes)
    primary_w, primary_h = 0, 0
    if include_rect:
      try:
        primary_w = int(u32.GetSystemMetrics(0) or 0)
        primary_h = int(u32.GetSystemMetrics(1) or 0)
      # GetSystemMetrics failure disables off-monitor checks cleanly.
      except Exception:  # pylint: disable=broad-exception-caught
        primary_w, primary_h = 0, 0

    def _cb(hwnd: Any, lparam: Any) -> bool:
      del lparam
      try:
        if not u32.IsWindowVisible(hwnd):
          return True
        pid_v = wintypes.DWORD(0)
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_v))
        pid = int(pid_v.value)
        if pid <= 0 or (pids and pid not in pids):
          return True
        need_owner = (
            include_owner
            or include_owner_enabled
            or skip_owned
            or skip_window_fn is not None
        )
        owner = int(u32.GetWindow(hwnd, 4) or 0) if need_owner else 0
        if skip_owned and owner:
          return True
        cls_name = ""
        if (
            include_class
            or include_cls_set
            or exclude_classes
            or skip_window_fn is not None
        ):
          cls_name = _read_win32_class_name(u32, hwnd)
          if include_cls_set and cls_name not in include_cls_set:
            return True
          if cls_name in exclude_classes:
            return True
        exe_path, pname = "", ""
        if names_set:
          if k32 is None:
            return True
          hp = k32.OpenProcess(0x1000, False, pid)
          if hp:
            try:
              exe_path = _query_image_path_w(k32, wintypes, hp)
            finally:
              k32.CloseHandle(hp)
          pname = os.path.splitext(os.path.basename(exe_path))[0].lower()
          if pname not in names_set:
            return True
        title = ""
        if include_title or skip_window_fn is not None:
          title = _read_win32_window_text(u32, hwnd) or default_title
        if skip_window_fn is not None and skip_window_fn(
            title, cls_name, owner
        ):
          return True
        row: dict[str, Any] = {
            "hwnd": int(hwnd),
            "pid": pid,
            "class_name": cls_name,
            "title": title,
            "owner_hwnd": owner,
            "exe_path": exe_path,
            "exe_stem": pname,
        }
        if include_owner_enabled:
          row["owner_enabled"] = (
              bool(u32.IsWindowEnabled(owner)) if owner else None
          )
        if include_rect:
          rect_list, off_primary, minimized = _read_win32_rect_info(
              u32, wintypes, hwnd, primary_w, primary_h
          )
          row["off_primary_monitor"] = off_primary
          row["minimized"] = minimized
          if rect_list:
            row["rect"] = rect_list
        if include_children:
          row["children"] = _enum_win32_children(u32, enum_proc_t, hwnd)
        rows.append(row)
      # Per-HWND ctypes errors must not abort top-level EnumWindows.
      except Exception:  # pylint: disable=broad-exception-caught
        pass
      return True

    u32.EnumWindows(enum_proc_t(_cb), 0)
  # Non-fatal Win32 ctypes teardown/setup errors return collected rows.
  except Exception:  # pylint: disable=broad-exception-caught
    return rows
  return rows


def probe_win32_windows_responsive(
    hwnds: Sequence[int], timeout_ms: int = 250
) -> bool | None:
  """Probes whether Win32 GUI window handles pump `WM_NULL`.

  Args:
    hwnds: Sequence of positive Win32 window handles (`HWND` integers).
    timeout_ms: Per-window `SendMessageTimeoutW` timeout in milliseconds.

  Returns:
    True if responsive, False if hung/timed out, or None on non-Windows, empty
    `hwnds`, or ctypes error.
  """
  valid_hwnds = [int(hw) for hw in hwnds if isinstance(hw, int) and hw > 0]
  if os.name != "nt" or not valid_hwnds:
    return None
  try:
    from ctypes import wintypes  # pylint: disable=g-import-not-at-top

    windll: Any = getattr(ctypes, "windll", None)
    if windll is None:
      return None
    u32 = windll.user32
    eff_timeout = max(50, int(timeout_ms))
    for hw in valid_hwnds:
      try:
        if u32.IsHungAppWindow(wintypes.HWND(hw)):
          return False
      # IsHungAppWindow is unavailable/unsupported on some window stubs.
      except Exception:  # pylint: disable=broad-exception-caught
        pass
      res = ctypes.c_size_t(0)
      if not u32.SendMessageTimeoutW(
          wintypes.HWND(hw),
          0x0000,
          0,
          0,
          0x0002,
          eff_timeout,
          ctypes.byref(res),
      ):
        return False
    return True
  # ctypes/user32 probe failure falls back to indeterminate (None).
  except Exception:  # pylint: disable=broad-exception-caught
    return None


def _build_spin_anchor_ends(tail: str, max_unit_len: int) -> list[int]:
  """Returns ordered candidate slice end indices for repeating-tail checks."""
  n = len(tail)
  ends: list[int] = [n]
  search_start = max(0, n - max_unit_len)
  tail_slice = tail[search_start:]

  def _add(pos: int) -> None:
    if 0 < pos < n and pos not in ends:
      ends.append(pos)

  nl_rel = tail_slice.rfind("\n")
  if nl_rel >= 0:
    _add(search_start + nl_rel + 1)
  for delim in (":", "?", ">"):
    d_rel = tail_slice.rfind(delim)
    if d_rel >= 0:
      pos = search_start + d_rel + 1
      if pos < n and tail[pos] == " ":
        _add(pos + 1)
      _add(pos)
  sp_rel = tail_slice.rfind(" ")
  if sp_rel >= 0:
    _add(search_start + sp_rel + 1)
  return ends


def _canonicalize_spin_unit(unit: str) -> str:
  """Rotates a cyclic repeating unit so its natural delimiter lands at the end."""
  p = len(unit)
  if p <= 1:
    return unit
  doubled = unit + unit
  nl_idx = unit.find("\n")
  if nl_idx >= 0:
    shift = (nl_idx + 1) % p
    return unit[shift:] + unit[:shift]
  for delim in (": ", "? ", "> "):
    d_idx = doubled.find(delim, 0, p)
    if d_idx >= 0:
      shift = (d_idx + len(delim)) % p
      return unit[shift:] + unit[:shift]
  for delim in (":", "?", ">"):
    d_idx = unit.find(delim)
    if d_idx >= 0:
      shift = (d_idx + 1) % p
      return unit[shift:] + unit[:shift]
  return unit


def _is_cyclic_unit_match(unit_a: str, unit_b: str) -> bool:
  """Returns True when two repeating units are equal or cyclic rotations."""
  if not unit_a or not unit_b:
    return False
  if unit_a == unit_b or unit_a.strip() == unit_b.strip():
    return True
  return len(unit_a) == len(unit_b) and unit_b in (unit_a + unit_a)


def detect_repeating_output_spin(
    text: str,
    *,
    min_unit_len: int = 4,
    max_unit_len: int = 96,
    min_repeats: int = 16,
    min_total_chars: int = 96,
    min_alpha_chars: int = 2,
    min_unique_chars: int = 3,
    window_chars: int = 4096,
) -> dict[str, Any] | None:
  """Detects a contiguous repeating text unit at the tail of CLI output.

  Tool-agnostic detector for interactive prompt loops and stdout/stderr spin
  loops (e.g. a CLI reading `EOF` on `stdin=DEVNULL` and printing the same
  prompt indefinitely). Rejects progress dots (`.....`), rule banners
  (`=====`), numeric arrays, incrementing solver iterations, and any stream
  that has already moved on to non-matching output.

  Args:
    text: Raw stdout or stderr text (or bounded tail).
    min_unit_len: Minimum repeating unit length in characters.
    max_unit_len: Maximum repeating unit length in characters.
    min_repeats: Minimum contiguous repetitions at the tail.
    min_total_chars: Minimum total repeated character span.
    min_alpha_chars: Minimum alphabetic characters required in the unit.
    min_unique_chars: Minimum distinct non-whitespace characters in the unit.
    window_chars: Maximum trailing characters inspected.

  Returns:
    Dict `{unit, unit_display, repeats, repeated_chars}` on detection, else
    `None`.
  """
  if not text:
    return None
  eff_min_u = max(4, int(min_unit_len))
  eff_max_u = max(eff_min_u, int(max_unit_len))
  eff_min_r = max(2, int(min_repeats))
  eff_min_tot = max(eff_min_u * eff_min_r, int(min_total_chars))
  tail = str(text)[-max(eff_min_tot + eff_max_u, int(window_chars)) :]
  tail = tail.replace("\r\n", "\n").replace("\r", "\n")
  if len(tail) < eff_min_tot:
    return None

  for end in _build_spin_anchor_ends(tail, eff_max_u):
    if end < eff_min_tot:
      continue
    rem = tail[end:]
    max_p = min(eff_max_u, end // eff_min_r)
    for period in range(eff_min_u, max_p + 1):
      unit = tail[end - period : end]
      if tail[end - 2 * period : end - period] != unit:
        continue
      if rem and not unit.startswith(rem):
        continue
      # Require a primitive period so short numeric tokens (e.g. "0.0000e+00 ")
      # cannot bypass `min_alpha_chars` by repeating two copies as one unit.
      if (unit + unit).find(unit, 1) != len(unit):
        continue
      unit_stripped = unit.strip()
      if len(unit_stripped) < eff_min_u:
        continue
      if sum(1 for ch in unit_stripped if ch.isalpha()) < min_alpha_chars:
        continue
      non_ws = {ch for ch in unit_stripped if not ch.isspace()}
      if len(non_ws) < min_unique_chars:
        continue
      repeats = 2
      cursor = end - 2 * period
      while cursor >= period and tail[cursor - period : cursor] == unit:
        repeats += 1
        cursor -= period
      repeated_chars = repeats * period
      if repeats >= eff_min_r and repeated_chars >= eff_min_tot:
        canon_unit = _canonicalize_spin_unit(unit)
        canon_stripped = canon_unit.strip()
        return {
            "unit": canon_unit,
            "unit_display": " ".join(canon_stripped.split())[:120],
            "repeats": repeats,
            "repeated_chars": repeated_chars,
        }
  return None


class RepeatingOutputSpinTracker:
  """Confirms sustained repeating output spin across consecutive poll samples.

  Requires the exact same repeating tail unit to persist while the spinning
  stream's own byte counter actively grows across `min_confirm_growth_polls`
  subsequent polls with zero non-stream artifact progress and zero healthy
  non-repeating progress on sibling streams. Protects healthy long-running
  solvers that print a burst of identical warnings and then proceed to silent
  compute, sibling-stream progress, or artifact writes.
  """

  def __init__(
      self,
      *,
      min_confirm_growth_polls: int = 2,
      min_unit_len: int = 4,
      max_unit_len: int = 96,
      min_repeats: int = 16,
      min_total_chars: int = 96,
      window_chars: int = 4096,
  ) -> None:
    self.min_confirm_growth_polls = max(1, int(min_confirm_growth_polls))
    self.min_unit_len = int(min_unit_len)
    self.max_unit_len = int(max_unit_len)
    self.min_repeats = int(min_repeats)
    self.min_total_chars = int(min_total_chars)
    self.window_chars = int(window_chars)
    self._last_unit: str | None = None
    self._last_stream_idx: int | None = None
    self._last_bytes: int = 0
    self._prev_stream_bytes: tuple[int, ...] | None = None
    self._growth_polls: int = 0

  def reset(self) -> None:
    """Clears accumulated spin state."""
    self._last_unit = None
    self._last_stream_idx = None
    self._last_bytes = 0
    self._prev_stream_bytes = None
    self._growth_polls = 0

  def _clear_match(self) -> None:
    """Clears the active spin match while preserving per-stream byte history."""
    self._last_unit = None
    self._last_stream_idx = None
    self._last_bytes = 0
    self._growth_polls = 0

  def observe(
      self,
      *stream_tails: str,
      total_output_bytes: int | None = None,
      stream_bytes: Sequence[int] | None = None,
      artifact_progressed: bool = False,
  ) -> dict[str, Any] | None:
    """Evaluates one poll sample and returns spin metadata once confirmed."""
    n_streams = len(stream_tails)
    use_per_stream = (
        stream_bytes is not None
        and n_streams > 0
        and len(stream_bytes) == n_streams
    )
    if use_per_stream:
      cur_bytes = tuple(max(0, int(b or 0)) for b in stream_bytes or ())
      prev_bytes: tuple[int, ...] | None = None
      if (
          self._prev_stream_bytes is not None
          and len(self._prev_stream_bytes) == n_streams
      ):
        prev_bytes = self._prev_stream_bytes
      if artifact_progressed:
        self._clear_match()
        self._prev_stream_bytes = cur_bytes
        return None
      hits: list[dict[str, Any] | None] = []
      for tail in stream_tails:
        if not tail:
          hits.append(None)
          continue
        hits.append(
            detect_repeating_output_spin(
                tail,
                min_unit_len=self.min_unit_len,
                max_unit_len=self.max_unit_len,
                min_repeats=self.min_repeats,
                min_total_chars=self.min_total_chars,
                window_chars=self.window_chars,
            )
        )
      # If any sibling stream emitted healthy non-repeating output since the
      # prior poll, reset spin tracking so a frozen warning burst on stderr
      # never falsely aborts healthy stdout solver progress.
      if prev_bytes is not None and any(
          hits[i] is None and cur_bytes[i] > prev_bytes[i]
          for i in range(n_streams)
      ):
        self._clear_match()
        self._prev_stream_bytes = cur_bytes
        return None
      spinning_idxs = [i for i, h in enumerate(hits) if h is not None]
      if not spinning_idxs:
        self._clear_match()
        self._prev_stream_bytes = cur_bytes
        return None
      growing_spinning = (
          [i for i in spinning_idxs if cur_bytes[i] > prev_bytes[i]]
          if prev_bytes is not None
          else []
      )
      if self._last_stream_idx in growing_spinning:
        chosen_idx = self._last_stream_idx
      elif growing_spinning:
        chosen_idx = growing_spinning[0]
      elif self._last_stream_idx in spinning_idxs:
        chosen_idx = self._last_stream_idx
      else:
        chosen_idx = spinning_idxs[0]
      assert chosen_idx is not None
      hit = hits[chosen_idx]
      assert hit is not None
      raw_unit = str(hit["unit"])
      cur_stream_b = cur_bytes[chosen_idx]
      self._prev_stream_bytes = cur_bytes
      if (
          self._last_stream_idx != chosen_idx
          or self._last_unit is None
          or not _is_cyclic_unit_match(raw_unit, self._last_unit)
      ):
        self._last_stream_idx = chosen_idx
        self._last_unit = raw_unit
        self._last_bytes = cur_stream_b
        self._growth_polls = 0
        return None
      if cur_stream_b > self._last_bytes:
        self._growth_polls += 1
        self._last_bytes = cur_stream_b
      if self._growth_polls >= self.min_confirm_growth_polls:
        confirmed = dict(hit)
        confirmed["confirmed_growth_polls"] = self._growth_polls
        confirmed["total_output_bytes"] = sum(cur_bytes)
        confirmed["stream_index"] = chosen_idx
        confirmed["stream_output_bytes"] = cur_stream_b
        return confirmed
      return None

    out_b = max(0, int(total_output_bytes or 0))
    if artifact_progressed:
      self.reset()
      return None
    hit = None
    for tail in stream_tails:
      if not tail:
        continue
      cand = detect_repeating_output_spin(
          tail,
          min_unit_len=self.min_unit_len,
          max_unit_len=self.max_unit_len,
          min_repeats=self.min_repeats,
          min_total_chars=self.min_total_chars,
          window_chars=self.window_chars,
      )
      if cand is not None:
        hit = cand
        break
    if hit is None:
      self.reset()
      return None
    raw_unit = str(hit["unit"])
    if self._last_unit is None or not _is_cyclic_unit_match(
        raw_unit, self._last_unit
    ):
      self._last_unit = raw_unit
      self._last_bytes = out_b
      self._growth_polls = 0
      return None
    if out_b > self._last_bytes:
      self._growth_polls += 1
      self._last_bytes = out_b
    if self._growth_polls >= self.min_confirm_growth_polls:
      confirmed = dict(hit)
      confirmed["confirmed_growth_polls"] = self._growth_polls
      confirmed["total_output_bytes"] = out_b
      return confirmed
    return None


def _load_co_located_source(
    anchor_file: str,
    filename: str,
    *,
    subdir: str = "tool_harness",
) -> str:
  """Loads a sibling or runtime-bundled file relative to `anchor_file`."""
  raw_dir = pathlib.Path(anchor_file).parent
  res_dir = pathlib.Path(anchor_file).resolve().parent
  candidates: list[pathlib.Path] = []
  for base in (raw_dir, res_dir):
    candidates.extend([
        base / filename,
        base / "runtime" / filename,
        base.parent / subdir / filename,
    ])
    if subdir:
      candidates.append(base / subdir / filename)
  for cand in candidates:
    try:
      if cand.is_file():
        return cand.read_text(encoding="utf-8")
    except OSError:
      continue
  searched = ", ".join(str(c) for c in candidates)
  raise FileNotFoundError(
      f"Unable to locate standalone daemon source {filename!r} relative to"
      f" {anchor_file} (searched: {searched})"
  )


def stamp_daemon_version(
    daemon_src: str,
    prefix: str,
    placeholder_ver: str = "",
    *,
    extra_hash_payload: str = "",
) -> tuple[str, str, str]:
  """Computes an idempotent SHA-256 hash and stamps `DAEMON_VERSION`."""
  canonical = daemon_src
  if placeholder_ver:
    canonical = _DAEMON_VERSION_LINE_RE.sub(
        f'DAEMON_VERSION = "{placeholder_ver}"',
        daemon_src,
        count=1,
    )
  hash_input = (
      canonical + extra_hash_payload if extra_hash_payload else canonical
  )
  daemon_hash = hashlib.sha256(hash_input.encode("utf-8")).hexdigest()[:12]
  daemon_version = f"{prefix}{daemon_hash}"
  stamped = _DAEMON_VERSION_LINE_RE.sub(
      f"DAEMON_VERSION = {daemon_version!r}",
      daemon_src,
      count=1,
  )
  return stamped, daemon_version, daemon_hash


_RUNTIME_INTROSPECT_SENTINEL = '"__GEMCAD_RUNTIME_INTROSPECT_SOURCE__"'


def hydrate_runtime_introspect_sentinel(
    anchor_file: str, daemon_src: str
) -> str:
  """Hydrates `__GEMCAD_RUNTIME_INTROSPECT_SOURCE__` from `runtime_scripts`."""
  if _RUNTIME_INTROSPECT_SENTINEL not in daemon_src:
    return daemon_src
  raw_dir = pathlib.Path(anchor_file).parent
  res_dir = pathlib.Path(anchor_file).resolve().parent
  introspect_src = ""
  for base in (raw_dir, res_dir):
    for cand in (
        base / "runtime_scripts" / "runtime_introspect.py",
        base / "tool_harness" / "runtime_scripts" / "runtime_introspect.py",
        base.parent
        / "tool_harness"
        / "runtime_scripts"
        / "runtime_introspect.py",
    ):
      try:
        if cand.is_file():
          introspect_src = cand.read_text(encoding="utf-8")
          break
      except OSError:
        continue
    if introspect_src:
      break
  if not introspect_src:
    return daemon_src
  return daemon_src.replace(
      _RUNTIME_INTROSPECT_SENTINEL, repr(introspect_src), 1
  )


def load_and_stamp_pool_daemon(
    anchor_file: str,
    filename: str,
    prefix: str,
    placeholder_ver: str = "",
    *,
    subdir: str = "tool_harness",
    hydrate_runtime_introspect: bool = False,
    extra_hash_payload: str = "",
) -> tuple[str, str]:
  """Loads a co-located daemon `.py` file and stamps its `DAEMON_VERSION`."""
  raw_src = _load_co_located_source(anchor_file, filename, subdir=subdir)
  if hydrate_runtime_introspect:
    raw_src = hydrate_runtime_introspect_sentinel(anchor_file, raw_src)
  stamped, daemon_version, _ = stamp_daemon_version(
      raw_src,
      prefix,
      placeholder_ver,
      extra_hash_payload=extra_hash_payload,
  )
  return stamped, daemon_version


def resolve_function_call_timeout_seconds(
    default: int = 3600,
    environ: Mapping[str, str] | None = None,
) -> int:
  """Resolves `GEMCAD_FUNCTION_CALL_TIMEOUT_SECONDS` from env or `default`.

  Args:
    default: Fallback timeout in seconds when the env var is unset or invalid.
    environ: Environment mapping to read from, or `None` to use `os.environ`.

  Returns:
    Positive integer timeout in seconds.
  """
  eff_env = os.environ if environ is None else environ
  raw = eff_env.get("GEMCAD_FUNCTION_CALL_TIMEOUT_SECONDS", "").strip()
  if raw:
    try:
      val = int(float(raw))
      if val > 0:
        return val
    except ValueError:
      pass
  return default


def try_flock_nb(fd_obj: Any) -> bool:
  """Acquires a non-blocking exclusive advisory lock on POSIX or Windows."""
  if _posix_fcntl is not None:
    try:
      _posix_fcntl.flock(
          fd_obj.fileno(), _posix_fcntl.LOCK_EX | _posix_fcntl.LOCK_NB
      )
      return True
    except (BlockingIOError, OSError):
      return False
  if _win_msvcrt is not None:
    try:
      fd_obj.seek(0, os.SEEK_END)
      if fd_obj.tell() == 0:
        fd_obj.write("0")
        fd_obj.flush()
      fd_obj.seek(0)
      _win_msvcrt.locking(fd_obj.fileno(), _win_msvcrt.LK_NBLCK, 1)
      return True
    except OSError:
      return False
  return True


def funlock(fd_obj: Any) -> None:
  """Releases an exclusive advisory lock on POSIX or Windows."""
  if _posix_fcntl is not None:
    try:
      _posix_fcntl.flock(fd_obj.fileno(), _posix_fcntl.LOCK_UN)
    except OSError:
      pass
  elif _win_msvcrt is not None:
    try:
      fd_obj.seek(0)
      _win_msvcrt.locking(fd_obj.fileno(), _win_msvcrt.LK_UNLCK, 1)
    except OSError:
      pass


def ensure_within_dir(
    target: pathlib.Path,
    root: pathlib.Path,
    *,
    error_message: str | None = None,
) -> pathlib.Path:
  """Resolves `target` and verifies it remains strictly inside `root`.

  Args:
    target: Candidate filesystem path to validate.
    root: Allowed root directory path.
    error_message: Optional custom exception message raised when `target`
      resolves outside `root`, or `None` to use a default message.

  Returns:
    Resolved `pathlib.Path` for `target` inside `root.resolve()`.

  Raises:
    ValueError: `target` resolves outside `root`.
  """
  root_res = root.resolve()
  target_res = target.resolve()
  if not target_res.is_relative_to(root_res):
    raise ValueError(
        error_message
        or f"Refusing path outside allowed directory `{root_res}`: {target_res}"
    )
  return target_res


def sanitize_filename_token(raw: str, default: str = "item") -> str:
  """Sanitizes untrusted filename tokens to `[A-Za-z0-9._-]+` without `..`.

  Args:
    raw: Untrusted caller-supplied filename or identifier string.
    default: Fallback token returned when sanitization yields an empty string.

  Returns:
    Sanitized path-safe filename token string.
  """
  cleaned = _SAFE_FILENAME_TOKEN_RE.sub("_", (raw or "").strip())
  while ".." in cleaned:
    cleaned = cleaned.replace("..", "_")
  cleaned = _MULTI_UNDERSCORE_RE.sub("_", cleaned).strip("._-")
  return cleaned or default


class ProtectedComProxy:
  """Structurally blocks destructive methods on live COM/runtime objects.

  Attributes:
    _target: Underlying COM or runtime object wrapped by this proxy.
    _blocked_attrs: Lowercase attribute names blocked when accessed.
  """

  def __init__(self, target: Any, blocked_attrs: frozenset[str]) -> None:
    """Wraps `target` and blocks case-insensitive attributes in `blocked_attrs`.

    Args:
      target: Live COM application or collection object to protect.
      blocked_attrs: Must contain lowercase attribute names (`name.lower()`) to
        block on attribute access.
    """
    object.__setattr__(self, "_target", target)
    object.__setattr__(self, "_blocked_attrs", blocked_attrs)

  def __getattr__(self, name: str) -> Any:
    blocked = object.__getattribute__(self, "_blocked_attrs")
    if name.lower() in blocked:
      raise PermissionError(
          f"Calling `{name}` is blocked while protect_user_session=True."
      )
    val = getattr(object.__getattribute__(self, "_target"), name)
    if name.lower() == "documents" and val is not None:
      return ProtectedComProxy(val, frozenset({"closeall"}))
    return val

  def __setattr__(self, name: str, value: Any) -> None:
    setattr(object.__getattribute__(self, "_target"), name, value)

  def __iter__(self) -> Iterator[Any]:
    return iter(object.__getattribute__(self, "_target"))

  def __len__(self) -> int:
    return len(object.__getattribute__(self, "_target"))

  def __getitem__(self, key: Any) -> Any:
    return object.__getattribute__(self, "_target")[key]

  def __contains__(self, item: Any) -> bool:
    return item in object.__getattribute__(self, "_target")

  def __bool__(self) -> bool:
    return bool(object.__getattribute__(self, "_target"))


def kill_pid_tree(pid: int, *, timeout_s: float = 8.0) -> None:
  """Terminates a Windows PID subtree via `taskkill /F /T /PID`.

  Args:
    pid: Positive OS process ID to terminate; non-positive PIDs or non-Windows
      hosts return without action.
    timeout_s: Subprocess timeout in seconds passed to `taskkill`.
  """
  pid_int = int(pid or 0)
  if pid_int <= 0 or os.name != "nt":
    return
  with contextlib.suppress(OSError, subprocess.SubprocessError):
    subprocess.run(
        ["taskkill", "/F", "/T", "/PID", str(pid_int)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
        timeout=float(timeout_s),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def kill_process_tree(
    proc: Any,
    *,
    kill_children: bool = True,
    taskkill_timeout_s: float = 10.0,
    wait_timeout_s: float = 5.0,
) -> None:
  """Terminates a child process and, on Windows, its spawned subtree.

  Args:
    proc: `subprocess.Popen`-compatible process handle, stub without `.poll()`,
      or `None` (no-op).
    kill_children: Whether to terminate descendants via `kill_pid_tree` on
      Windows before killing `proc`.
    taskkill_timeout_s: Subprocess timeout in seconds for `taskkill`.
    wait_timeout_s: Timeout in seconds passed to `proc.wait(...)`.
  """
  if proc is None:
    return
  pid = getattr(proc, "pid", None)
  if kill_children and isinstance(pid, int) and pid > 0:
    kill_pid_tree(pid, timeout_s=taskkill_timeout_s)
  with contextlib.suppress(OSError, subprocess.SubprocessError):
    poll_fn = getattr(proc, "poll", None)
    if not callable(poll_fn) or poll_fn() is None:
      proc.kill()
  with contextlib.suppress(OSError, subprocess.SubprocessError):
    proc.wait(timeout=float(wait_timeout_s))


def _classify_probe_exception(exc: BaseException) -> str:
  """Classifies an exception raised during loopback `/health` probing."""
  if isinstance(exc, urllib.error.HTTPError):
    raw_body = ""
    with contextlib.suppress(OSError):
      raw_body = exc.read().decode("utf-8", "replace")
    with contextlib.closing(exc):
      pass
    if exc.code == 503 and "uplink_client_disconnected" in raw_body.lower():
      return "uplink_client_disconnected"
    if exc.code == 504:
      return "timeout"
    return f"http_{exc.code}"
  if _is_timeout_exception(exc):
    return "timeout"
  return "refused"


def probe_http_health_status(
    opener: Any,
    port: int,
    *,
    headers: Mapping[str, str] | None = None,
    timeout_s: float = 1.0,
) -> tuple[str, dict[str, Any] | None]:
  """Probes loopback `/health` and returns `(status_tag, parsed_json)`.

  Args:
    opener: URL opener object exposing `.open(request, timeout=...)`.
    port: Loopback TCP port of the worker HTTP endpoint.
    headers: Optional HTTP headers sent on the `/health` GET request, or `None`
      for no extra headers.
    timeout_s: HTTP probe timeout in seconds.

  Returns:
    Tuple `(status_tag, parsed_dict)` where `status_tag` is `"ok"`,
    `"uplink_client_disconnected"`, `"timeout"`, `"refused"`, or
    `"http_<code>"`. `parsed_dict` is the parsed JSON object on HTTP 200, or
    `None` when `status_tag != "ok"` or the HTTP 200 body is empty, non-JSON,
    or not a JSON object.
  """
  req = urllib.request.Request(
      f"http://127.0.0.1:{int(port)}/health",
      headers=dict(headers or {}),
      method="GET",
  )
  try:
    with opener.open(req, timeout=float(timeout_s)) as resp:
      status = int(getattr(resp, "status", 200))
      if status != 200:
        return f"http_{status}", None
      raw = ""
      read_fn = getattr(resp, "read", None)
      if callable(read_fn):
        raw_bytes = read_fn()
        if isinstance(raw_bytes, bytes):
          raw = raw_bytes.decode("utf-8", "replace")
      parsed: Any = None
      if raw:
        with contextlib.suppress(ValueError):
          parsed = json.loads(raw)
      return "ok", (parsed if isinstance(parsed, dict) else None)
  except (
      OSError,
      TimeoutError,
      urllib.error.HTTPError,
      urllib.error.URLError,
      http_client.HTTPException,
      ValueError,
  ) as exc:
    return _classify_probe_exception(exc), None


def probe_http_health_json(
    opener: Any,
    port: int,
    *,
    headers: Mapping[str, str] | None = None,
    timeout_s: float = 1.0,
    tcp_timeout_s: float | None = 0.35,
) -> dict[str, Any] | None:
  """Probes a loopback worker HTTP `/health` endpoint with TCP fast-fail.

  Args:
    opener: URL opener object exposing `.open(request, timeout=...)`.
    port: Loopback TCP port of the worker HTTP endpoint.
    headers: Optional HTTP headers sent on the `/health` GET request, or `None`
      for no extra headers.
    timeout_s: Total HTTP probe timeout in seconds.
    tcp_timeout_s: Optional TCP fast-fail probe timeout in seconds before HTTP
      GET, or `None` to skip the TCP fast-fail probe.

  Returns:
    Parsed JSON dict on HTTP 200, or None when unreachable or invalid JSON.
  """
  port_num = int(port)
  eff_timeout = max(0.05, float(timeout_s))
  if tcp_timeout_s is not None and not probe_tcp(
      "127.0.0.1",
      port_num,
      timeout_s=min(float(tcp_timeout_s), eff_timeout),
  ):
    return None
  status_tag, payload = probe_http_health_status(
      opener, port_num, headers=headers, timeout_s=eff_timeout
  )
  return payload if status_tag == "ok" else None


def _normalize_ldap_candidate(
    raw: str,
    *,
    strip_corpagent_prefix: bool = True,
    max_len: int = 20,
) -> str:
  """Normalizes an OS/env identity candidate into an ASCII LDAP identifier."""
  cleaned = raw.strip()
  if not cleaned:
    return ""
  cleaned = cleaned.split("\\")[-1].split("@", 1)[0].strip()
  if strip_corpagent_prefix:
    cleaned = _CORPAGENT_PREFIX_RE.sub("", cleaned)
  cleaned = _LDAP_UNSAFE_CHARS_RE.sub("", cleaned)
  return cleaned[: max(1, int(max_len))]


_PWD_UNSET: Any = object()


def resolve_caller_ldap(
    explicit_user: str | None = "",
    env: Mapping[str, str] | None = None,
    *,
    env_keys: Sequence[str] = _DEFAULT_LDAP_ENV_KEYS,
    generic_users: Collection[str] = _GENERIC_LDAP_USERS,
    strip_corpagent_prefix: bool = True,
    max_len: int = 20,
    probe_paths: bool = True,
    return_generic_fallback: bool = False,
    pwd_mod: Any = _PWD_UNSET,
) -> str:
  """Resolves the corporate LDAP username of whoever is running the session.

  Args:
    explicit_user: Optional explicit caller username (`None` treats it as unset
      and falls back to env/OS identity).
    env: Environment mapping to inspect, or `None` to use `os.environ` and local
      OS user lookups.
    env_keys: Ordered environment variable names checked for usernames.
    generic_users: Service/system account names ignored in favor of human users.
    strip_corpagent_prefix: Whether to strip `corpagent-*` prefixes.
    max_len: Maximum character length of the normalized LDAP identifier.
    probe_paths: Whether to extract usernames from `HOME`/`PWD`/home paths.
    return_generic_fallback: Whether to return a generic account name when no
      non-generic candidate is found (before falling back to `"user"`).
    pwd_mod: Optional `pwd` module override for unit testing.

  Returns:
    Sanitized non-empty LDAP username string (or `"user"` fallback).
  """
  eff_env = os.environ if env is None else env
  eff_pwd = _posix_pwd if pwd_mod is _PWD_UNSET else pwd_mod
  generic_lower = {u.lower() for u in generic_users}
  raw_candidates: list[str] = []
  if explicit_user and explicit_user.strip():
    if return_generic_fallback:
      norm_exp = _normalize_ldap_candidate(
          explicit_user,
          strip_corpagent_prefix=strip_corpagent_prefix,
          max_len=max_len,
      )
      if norm_exp:
        return norm_exp
    raw_candidates.append(explicit_user)
  for env_key in env_keys:
    val = eff_env.get(env_key, "").strip()
    if val:
      raw_candidates.append(val)
  if env is None:
    if eff_pwd is not None and hasattr(os, "getuid"):
      with contextlib.suppress(KeyError, OSError):
        raw_candidates.append(eff_pwd.getpwuid(os.getuid()).pw_name)
    with contextlib.suppress(Exception):
      raw_candidates.append(getpass.getuser())

  fallback_generic = ""
  for raw in raw_candidates:
    norm = _normalize_ldap_candidate(
        raw, strip_corpagent_prefix=strip_corpagent_prefix, max_len=max_len
    )
    if not norm:
      continue
    if norm.lower() in generic_lower:
      if not fallback_generic:
        fallback_generic = norm
      continue
    return norm

  if probe_paths:
    path_probes: list[str] = [eff_env.get("HOME", ""), eff_env.get("PWD", "")]
    if env is None:
      with contextlib.suppress(OSError):
        path_probes.append(os.getcwd())
      with contextlib.suppress(RuntimeError, OSError):
        path_probes.append(str(pathlib.Path.home()))
    for p_str in path_probes:
      norm_path = p_str.replace("\\", "/")
      for pat in _USER_PATH_PATTERNS:
        m = pat.search(norm_path)
        if m:
          norm = _normalize_ldap_candidate(
              m.group(1),
              strip_corpagent_prefix=strip_corpagent_prefix,
              max_len=max_len,
          )
          if norm and norm.lower() not in generic_lower:
            return norm

  return (fallback_generic if return_generic_fallback else "") or "user"


@contextlib.contextmanager
def com_sta_context() -> Iterator[None]:
  """Initializes Windows COM STA for the enclosed block when on Windows.

  Handles missing `pythoncom` and `RPC_E_CHANGED_MODE` (when the calling thread
  is already initialized in another COM apartment) without calling
  `CoUninitialize()` for an apartment this scope did not initialize.
  """
  pythoncom: Any = None
  if os.name == "nt":
    try:
      pythoncom = importlib.import_module("pythoncom")
      pythoncom.CoInitialize()
    # Non-COM test stubs, missing pywin32, or RPC_E_CHANGED_MODE (-2147417850)
    # when the thread already joined another COM apartment fail cleanly without
    # registering an apartment owned by this scope.
    except Exception:  # pylint: disable=broad-exception-caught
      pythoncom = None
  try:
    yield
  finally:
    if pythoncom is not None:
      try:
        pythoncom.CoUninitialize()
      # Teardown errors during COM apartment shutdown must not mask body errors.
      except Exception:  # pylint: disable=broad-exception-caught
        pass


class ComStaExecutor:
  """Dedicated COM Single-Threaded Apartment (STA) executor with modal watchdog.

  Attributes:
    state: Suite-specific mutable state object owned by this executor.
  """

  def __init__(
      self,
      state: Any,
      *,
      thread_name: str = "com-sta",
      pass_state_to_fn: bool = False,
      sanitize_result_fn: Callable[[Any], Any] | None = None,
      poll_queue_stop: bool = False,
      error_code_prefix: str = "com",
      suite_label: str = "CAD",
      stop_retrying_ask_user: bool = False,
  ) -> None:
    """Starts a dedicated COM STA worker thread bound to `state`.

    Args:
      state: Suite-specific mutable state object passed to `fn` when
        `pass_state_to_fn=True`.
      thread_name: Name assigned to the background STA worker thread.
      pass_state_to_fn: Whether submitted callables accept `(state)` instead of
        zero arguments.
      sanitize_result_fn: Optional callable applied to each result on the STA
        thread, or `None` to leave results untouched.
      poll_queue_stop: Whether the worker polls `queue.get(timeout=0.2)` to
        notice `stop()` without a sentinel.
      error_code_prefix: Prefix for `error_code` fields (`<prefix>_sta_*`).
      suite_label: Human-readable CAD suite label used in error messages.
      stop_retrying_ask_user: Whether busy/modal payloads include
        `stop_retrying_ask_user` and `wait_for_user` hints.
    """
    self.state = state
    self._pass_state_to_fn = pass_state_to_fn
    self._sanitize_result_fn = sanitize_result_fn
    self._poll_queue_stop = poll_queue_stop
    self._error_code_prefix = error_code_prefix
    self._suite_label = suite_label
    self._stop_retrying_ask_user = stop_retrying_ask_user
    self._queue: queue.Queue[Any] = queue.Queue()
    self._stop = threading.Event()
    self._idle_event = threading.Event()
    self._idle_event.set()
    self._busy_lock = threading.Lock()
    self._busy_action = ""
    self._busy_since = 0.0
    self._thread = threading.Thread(
        target=self._run_loop, name=thread_name, daemon=True
    )
    self._thread.start()

  def is_busy(self) -> bool:
    """Returns True while an STA callable is currently executing."""
    return not self._idle_event.is_set()

  def busy_seconds(self) -> float:
    """Returns elapsed seconds for the in-flight STA task, or 0.0 when idle."""
    with self._busy_lock:
      if self._idle_event.is_set() or self._busy_since <= 0.0:
        return 0.0
      return round(max(0.0, time.monotonic() - self._busy_since), 2)

  def _run_loop(self) -> None:
    """Executes submitted STA COM callables sequentially on the COM thread."""
    with com_sta_context():
      while not self._stop.is_set():
        if self._poll_queue_stop:
          try:
            item = self._queue.get(timeout=0.2)
          except queue.Empty:
            continue
        else:
          item = self._queue.get()
        if item is None:
          break
        fn, fut, action_name = item
        with self._busy_lock:
          self._busy_action = action_name or "rpc"
          self._busy_since = time.monotonic()
          self._idle_event.clear()
        if hasattr(self.state, "busy_executing"):
          self.state.busy_executing = True
        try:
          raw = fn(self.state) if self._pass_state_to_fn else fn()
          if hasattr(self.state, "jobs_completed"):
            self.state.jobs_completed += 1
          if self._sanitize_result_fn is not None:
            raw = self._sanitize_result_fn(raw)
          if not fut.done():
            fut.set_result(raw)
        # Keep STA loop alive if worker callback raises.
        except Exception as exc:  # pylint: disable=broad-exception-caught
          if hasattr(self.state, "last_error"):
            self.state.last_error = str(exc)
          if not fut.done():
            fut.set_result({
                "status": "error",
                "ok": False,
                "error": str(exc),
                "traceback": traceback.format_exc(),
            })
        finally:
          if hasattr(self.state, "busy_executing"):
            self.state.busy_executing = False
          with self._busy_lock:
            self._busy_action = ""
            self._busy_since = 0.0
            self._idle_event.set()

  def _enumerate_blocking_dialogs(self) -> list[dict[str, Any]]:
    return []

  def _is_progress_dialog(self, title: str) -> bool:
    del title
    return False

  def _resolve_stall_timeouts(
      self,
      modal_stall_timeout_s: float | None,
      pre_existing_modal_stall_s: float | None,
  ) -> tuple[float | None, float | None]:
    return modal_stall_timeout_s, pre_existing_modal_stall_s

  def build_busy_payload(self, action_name: str = "rpc") -> dict[str, Any]:
    """Builds a structured non-error `session_busy` response payload.

    Args:
      action_name: Name of the incoming RPC action rejected while busy.

    Returns:
      Non-error `session_busy` payload with current busy duration and dialogs.
    """
    with self._busy_lock:
      prev_action = self._busy_action or "previous_call"
    busy_s = self.busy_seconds()
    dialogs = self._enumerate_blocking_dialogs()
    payload: dict[str, Any] = {
        "status": "session_busy",
        "ok": True,
        "busy": True,
        "busy_reason": "modal_dialog_open" if dialogs else "sta_worker_busy",
        "error_code": f"{self._error_code_prefix}_sta_busy",
        "action": action_name,
        "previous_busy_action": prev_action,
        "sta_busy": True,
        "sta_busy_seconds": busy_s,
        "blocking_dialogs": dialogs,
        "user_processes_untouched": True,
        "recommended_poll_after_s": None if dialogs else 5,
        "error": (
            f"{self._suite_label} STA COM action `{action_name}` skipped:"
            f" previous COM call ({prev_action}) is still executing after"
            f" {busy_s:.1f}s (user {self._suite_label} process was NOT killed)."
        ),
    }
    if self._stop_retrying_ask_user:
      payload["wait_for_user"] = bool(dialogs)
      payload["stop_retrying_ask_user"] = True
    return payload

  def _build_modal_timeout_payload(
      self,
      *,
      action_name: str,
      pre_existing: bool,
      stall_limit_s: float,
      elapsed_s: float,
      dialogs: list[dict[str, Any]],
  ) -> dict[str, Any]:
    """Formats a fast-fail payload when a blocking modal stalls the STA call."""
    titles = format_blocking_dialog_summaries(dialogs) or "'(untitled)'"
    prefix = "Pre-existing " if pre_existing else ""
    payload: dict[str, Any] = {
        "status": "error",
        "ok": False,
        "error_code": f"{self._error_code_prefix}_modal_dialog_timeout",
        "stall_detected": True,
        "action": action_name,
        "elapsed_s": round(elapsed_s, 2),
        "sta_busy": not self._idle_event.is_set(),
        "sta_busy_seconds": self.busy_seconds(),
        "blocking_dialogs": dialogs,
        "user_processes_untouched": True,
        "error": (
            f"{prefix}{self._suite_label} modal dialog ({titles}) blocked COM"
            f" STA for >={stall_limit_s:.1f}s during `{action_name}`."
        ),
    }
    if pre_existing:
      payload["preexisting_modal_blocked"] = True
    if self._stop_retrying_ask_user:
      payload["stop_retrying_ask_user"] = True
    return payload

  def _build_timeout_payload(
      self, *, action_name: str, eff_timeout: float
  ) -> dict[str, Any]:
    """Formats a timeout payload when the STA Future exceeds `eff_timeout`."""
    return {
        "status": "timeout",
        "ok": False,
        "error_code": f"{self._error_code_prefix}_sta_timeout",
        "action": action_name,
        "sta_busy": not self._idle_event.is_set(),
        "sta_busy_seconds": self.busy_seconds(),
        "blocking_dialogs": self._enumerate_blocking_dialogs(),
        "user_processes_untouched": True,
        "error": (
            f"{self._suite_label} STA COM action `{action_name}` timed out"
            f" after {eff_timeout:.1f}s."
        ),
    }

  def _normalize_call_timeout(self, timeout_s: float) -> float:
    return float(timeout_s)

  def _format_result(self, out: Any) -> dict[str, Any]:
    return out if isinstance(out, dict) else {"status": "ok", "result": out}

  def _wait_future_with_modal_watch(
      self,
      future: _futures.Future[Any],
      *,
      action_name: str,
      eff_timeout: float,
      eff_modal_s: float | None,
      eff_pre_modal_s: float | None,
      pre_hwnds: set[int],
  ) -> dict[str, Any]:
    """Waits for `future` while monitoring blocking Win32 modal dialogs."""
    start_time = unbiased_working_clock_s()
    deadline = start_time + eff_timeout
    first_seen_new: dict[int, float] = {}
    while True:
      now = unbiased_working_clock_s()
      remaining_s = deadline - now
      if remaining_s <= 0.0:
        break
      try:
        return self._format_result(future.result(timeout=min(0.5, remaining_s)))
      except _futures.TimeoutError:
        pass
      now = unbiased_working_clock_s()
      if eff_modal_s is None and eff_pre_modal_s is None:
        continue
      current_dialogs = [
          dialog
          for dialog in self._enumerate_blocking_dialogs()
          if not self._is_progress_dialog(str(dialog.get("title") or ""))
      ]
      active_new_keys: set[int] = set()
      pre_still_open: list[dict[str, Any]] = []
      for dialog in current_dialogs:
        hwnd = int(dialog.get("hwnd") or 0)
        if hwnd > 0 and hwnd in pre_hwnds:
          pre_still_open.append(dialog)
          continue
        dialog_key = hwnd if hwnd > 0 else hash(str(dialog.get("title") or ""))
        active_new_keys.add(dialog_key)
        seen_at = first_seen_new.setdefault(dialog_key, now)
        if eff_modal_s is not None and (now - seen_at) >= eff_modal_s:
          return self._build_modal_timeout_payload(
              action_name=action_name,
              pre_existing=False,
              stall_limit_s=eff_modal_s,
              elapsed_s=now - start_time,
              dialogs=current_dialogs,
          )
      for stale_key in list(first_seen_new):
        if stale_key not in active_new_keys:
          first_seen_new.pop(stale_key, None)
      if (
          pre_still_open
          and not active_new_keys
          and eff_pre_modal_s is not None
          and (now - start_time) >= eff_pre_modal_s
      ):
        return self._build_modal_timeout_payload(
            action_name=action_name,
            pre_existing=True,
            stall_limit_s=eff_pre_modal_s,
            elapsed_s=now - start_time,
            dialogs=pre_still_open,
        )
    return self._build_timeout_payload(
        action_name=action_name, eff_timeout=eff_timeout
    )

  def call(
      self,
      fn: Callable[..., Any],
      *,
      timeout_s: float = 60.0,
      action_name: str = "rpc",
      modal_stall_timeout_s: float | None = None,
      pre_existing_modal_stall_s: float | None = None,
  ) -> dict[str, Any]:
    """Submits `fn` to the STA thread with busy check and modal watch.

    Args:
      fn: Callable executed on the COM STA thread.
      timeout_s: Maximum wall-clock wait in seconds before returning a timeout
        payload.
      action_name: Logical action name surfaced in busy/timeout payloads.
      modal_stall_timeout_s: Optional threshold in seconds for new blocking
        dialogs, or `None` to defer to executor defaults / disable.
      pre_existing_modal_stall_s: Optional threshold in seconds when
        pre-existing dialogs stay open, or `None` to defer to executor defaults
        / disable.

    Returns:
      Structured result dictionary from `fn`, or a `session_busy` / error /
      timeout payload dictionary.
    """
    eff_timeout = self._normalize_call_timeout(timeout_s)
    if not self._idle_event.is_set():
      if not self._idle_event.wait(timeout=min(eff_timeout, 0.25)):
        return self.build_busy_payload(action_name=action_name)
    pre_dialogs = self._enumerate_blocking_dialogs()
    pre_hwnds = {
        int(dialog.get("hwnd") or 0)
        for dialog in pre_dialogs
        if int(dialog.get("hwnd") or 0) > 0
    }
    eff_modal_s, eff_pre_modal_s = self._resolve_stall_timeouts(
        modal_stall_timeout_s, pre_existing_modal_stall_s
    )
    future: _futures.Future[Any] = _futures.Future()
    self._queue.put((fn, future, action_name))
    return self._wait_future_with_modal_watch(
        future,
        action_name=action_name,
        eff_timeout=eff_timeout,
        eff_modal_s=eff_modal_s,
        eff_pre_modal_s=eff_pre_modal_s,
        pre_hwnds=pre_hwnds,
    )

  def stop(self) -> None:
    """Signals the dedicated STA thread to exit cleanly."""
    self._stop.set()
    self._queue.put(None)


def _is_timeout_exception(exc: BaseException) -> bool:
  """Returns True if an exception represents a socket/URL/RPC timeout."""
  reason_obj = getattr(exc, "reason", None)
  return (
      isinstance(exc, (TimeoutError, socket.timeout))
      or isinstance(reason_obj, (TimeoutError, socket.timeout))
      or "timed out" in str(exc).lower()
  )


def _handle_loopback_request_exc(
    exc: BaseException,
    opener: Any,
    port: int,
    path: str,
    health_headers: Mapping[str, str] | None,
    health_timeout_s: float,
) -> tuple[bool, dict[str, Any], dict[str, Any]]:
  """Classifies a loopback request exception and probes `/health` on timeout.

  Args:
    exc: Exception raised while performing the loopback HTTP request.
    opener: URL opener object exposing `.open(request, timeout=...)`.
    port: Loopback TCP port targeted by the original request.
    path: Request path used to skip recursive `/health` probes.
    health_headers: Optional headers sent on the diagnostic `/health` GET, or
      `None` for no extra headers.
    health_timeout_s: Diagnostic `/health` timeout in seconds.

  Returns:
    Tuple `(False, error_info_dict, health_diag_dict)`.
  """
  if not _is_timeout_exception(exc):
    return False, {"timed_out": False, "exc": exc}, {}
  health_diag: dict[str, Any] = {}
  if path.split("?", 1)[0] != "/health":
    health_diag = (
        probe_http_health_json(
            opener,
            port,
            headers=health_headers,
            timeout_s=health_timeout_s,
            tcp_timeout_s=None,
        )
        or {}
    )
  return False, {"timed_out": True, "exc": exc}, health_diag


def loopback_http_json_request(
    opener: Any,
    port: int,
    path: str,
    *,
    method: str = "POST",
    payload: Mapping[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
    health_headers: Mapping[str, str] | None = None,
    timeout_s: float = 60.0,
    health_timeout_s: float = 5.0,
    parse_http_error_json: bool = True,
    tag_http_error_fields: bool = False,
    on_uplink_disconnect: Callable[[], Any] | None = None,
) -> tuple[bool, Any, dict[str, Any]]:
  """Sends a loopback HTTP JSON request with HTTP-error and timeout handling.

  Args:
    opener: URL opener object exposing `.open(request, timeout=...)`.
    port: Loopback TCP port of the target daemon.
    path: HTTP request path starting with `/`.
    method: HTTP method (`"GET"` or `"POST"`).
    payload: Optional JSON-serializable body dict for `POST` requests, or `None`
      for bodyless requests.
    headers: Optional HTTP headers mapping, or `None` for defaults only.
    health_headers: Optional headers for timeout `/health` probes, or `None` to
      reuse `headers`.
    timeout_s: Main HTTP request timeout in seconds.
    health_timeout_s: Diagnostic `/health` probe timeout in seconds.
    parse_http_error_json: Whether to parse JSON-object bodies from `HTTPError`
      responses as returned dicts (`True`) instead of failing.
    tag_http_error_fields: Whether parsed `HTTPError` dicts get default
      `"status": "error"` and `"http_code"` keys.
    on_uplink_disconnect: Optional zero-arg callback invoked on HTTP 503
      `uplink_client_disconnected`, or `None`.

  Returns:
    Tuple `(ok, parsed_or_error_info, health_diag)`.
  """
  eff_headers = dict(headers or {})
  data: bytes | None = None
  if payload is not None:
    data = json.dumps(payload).encode("utf-8")
    eff_headers.setdefault("Content-Type", "application/json")
  req = urllib.request.Request(
      f"http://127.0.0.1:{int(port)}{path}",
      data=data,
      headers=eff_headers,
      method=method,
  )
  eff_health_hdrs = health_headers if health_headers is not None else headers
  try:
    with opener.open(req, timeout=float(timeout_s)) as resp:
      return True, json.loads(resp.read().decode("utf-8", "replace")), {}
  except urllib.error.HTTPError as exc:
    if parse_http_error_json:
      raw_err = ""
      with contextlib.suppress(OSError):
        raw_err = exc.read().decode("utf-8", "replace")
      if exc.code == 503 and "uplink_client_disconnected" in raw_err.lower():
        if on_uplink_disconnect is not None:
          on_uplink_disconnect()
      parsed_err: Any = None
      if raw_err:
        with contextlib.suppress(ValueError):
          parsed_err = json.loads(raw_err)
      if isinstance(parsed_err, dict):
        if tag_http_error_fields:
          parsed_err.setdefault("status", "error")
          parsed_err.setdefault("http_code", exc.code)
        with contextlib.closing(exc):
          pass
        return True, parsed_err, {}
      return False, {"timed_out": False, "exc": exc}, {}
    return _handle_loopback_request_exc(
        exc, opener, port, path, eff_health_hdrs, health_timeout_s
    )
  except (TimeoutError, socket.timeout, urllib.error.URLError) as exc:
    return _handle_loopback_request_exc(
        exc, opener, port, path, eff_health_hdrs, health_timeout_s
    )
  except (OSError, ValueError) as exc:
    return False, {"timed_out": False, "exc": exc}, {}


class ReusableThreadingHTTPServer(http_server.ThreadingHTTPServer):
  """ThreadingHTTPServer configured for fast restart and exclusive Win32 bind."""

  # On Windows, SO_REUSEADDR (`allow_reuse_address = True`) allows two
  # processes to bind the exact same loopback port simultaneously, routing
  # requests unpredictably across processes. Use SO_EXCLUSIVEADDRUSE on nt.
  allow_reuse_address = os.name != "nt"
  daemon_threads = True

  def server_bind(self) -> None:
    if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
      with contextlib.suppress(OSError):
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    super().server_bind()


class SingleRpcDaemonHandler(AuthenticatedDaemonHandler):
  """Shared `/shutdown` and `/rpc` POST handling for STA worker daemons."""

  def _on_shutdown(self) -> None:
    """Stops daemon worker resources and initiates HTTP server shutdown."""

  def _dispatch_rpc_body(self, body: dict[str, Any]) -> dict[str, Any]:
    """Executes one validated `/rpc` JSON payload and returns response JSON."""
    raise NotImplementedError

  def do_POST(self) -> None:  # pylint: disable=invalid-name
    """Handles POST `/rpc` and `/shutdown` requests."""
    if self._reject_if_untrusted(is_post=True):
      return
    path = self.path.split("?", 1)[0]
    body = self._read_json_post_body()
    if body is None:
      return
    if path == "/shutdown":
      self._on_shutdown()
      self._send_json(
          200,
          {
              "status": "ok",
              "shutting_down": True,
              "user_processes_untouched": True,
          },
      )
      srv = getattr(self, "server", None)
      if srv is not None:
        threading.Thread(target=srv.shutdown, daemon=True).start()
      return
    if path == "/rpc":
      self._send_json(200, self._dispatch_rpc_body(body))
      return
    self._send_json(404, {"status": "error", "error": f"Unknown path: {path}"})


def start_authenticated_guest_bridge(
    daemon_request_fn: Callable[..., tuple[int, Any]],
    *,
    local_port: int,
    guest_daemon_port: int,
    initial_health: Mapping[str, Any] | None = None,
    require_auth_token: str = "",
    max_body_bytes: int = 16 * 1024 * 1024,
    port_probe_count: int = 4,
    post_timeout_s: float = 260.0,
    thread_name_prefix: str = "bridge",
    enable_health_cache: bool = False,
) -> tuple[http_server.ThreadingHTTPServer, int]:
  """Starts a validated loopback bridge forwarding GET/POST to a guest daemon.

  Enforces `Origin`, loopback `Host`, JSON `Content-Type`, `Transfer-Encoding`
  rejection, bounded body size, and `X-GemCAD-Token` on all non-exempt routes.

  Args:
    daemon_request_fn: Callable implementing guest daemon HTTP relay requests.
    local_port: Preferred loopback port to bind on the host.
    guest_daemon_port: Target daemon port inside the Windows guest.
    initial_health: Optional initial `/health` payload used to seed cache.
    require_auth_token: Bearer token enforced and forwarded when non-empty.
    max_body_bytes: Maximum accepted POST body size in bytes.
    port_probe_count: Consecutive candidate ports probed before falling back to
      an ephemeral port (`0`).
    post_timeout_s: Request timeout forwarded on relayed `POST` calls.
    thread_name_prefix: Prefix assigned to the background server thread name.
    enable_health_cache: Whether `/health` 200 OK payloads are cached/served.

  Returns:
    Tuple of `(http_server, bound_local_port)`.
  """
  health_lock = threading.Lock()
  cached_health: dict[str, Any] = {}
  if (
      enable_health_cache
      and isinstance(initial_health, Mapping)
      and initial_health.get("status") == "ok"
  ):
    cached_health.update(initial_health)
  expected_token = require_auth_token.strip()

  class _GuestBridgeHandler(AuthenticatedDaemonHandler):
    """Validates loopback callers and relays GET/POST requests to guest."""

    _max_post_body_bytes = max_body_bytes

    def _auth_settings(self) -> tuple[str, str]:
      return expected_token, "127.0.0.1"

    def _forward_auth_headers(self, *, is_post: bool) -> dict[str, str] | None:
      """Returns token headers to relay, or `None` when unneeded."""
      if not expected_token:
        return None
      supplied = (self.headers.get(AUTH_TOKEN_HEADER) or "").strip()
      if supplied:
        return {AUTH_TOKEN_HEADER: supplied}
      token_exempt = (
          not is_post and self.path.split("?", 1)[0] in _TOKEN_EXEMPT_GET_PATHS
      )
      return None if token_exempt else {AUTH_TOKEN_HEADER: expected_token}

    def do_GET(self) -> None:  # pylint: disable=invalid-name
      """Validates and forwards a GET request to the guest daemon."""
      if self._reject_if_untrusted(is_post=False):
        return
      if enable_health_cache and self.path == "/health":
        with health_lock:
          cached_snap = (
              dict(cached_health)
              if cached_health.get("status") == "ok"
              else None
          )
        if cached_snap is not None:
          self._send_json(200, cached_snap)
          return
      forward_headers = self._forward_auth_headers(is_post=False)
      try:
        st, resp = daemon_request_fn(
            "GET",
            self.path,
            timeout=90.0,
            daemon_port=guest_daemon_port,
            extra_headers=forward_headers,
        )
        if (
            enable_health_cache
            and self.path == "/health"
            and st == 200
            and isinstance(resp, dict)
            and resp.get("status") == "ok"
        ):
          with health_lock:
            cached_health.clear()
            cached_health.update(resp)
        self._send_json(st, resp)
      # Guest transport failures return JSON 502 rather than dropping socket.
      except Exception as exc:  # pylint: disable=broad-exception-caught
        self._send_json(502, {"status": "error", "error": str(exc)})

    def do_POST(self) -> None:  # pylint: disable=invalid-name
      """Validates and forwards a JSON POST request to the guest daemon."""
      if self._reject_if_untrusted(is_post=True):
        return
      body = self._read_json_post_body()
      if body is None:
        return
      forward_headers = self._forward_auth_headers(is_post=True)
      try:
        st, resp = daemon_request_fn(
            "POST",
            self.path,
            payload=body,
            timeout=post_timeout_s,
            daemon_port=guest_daemon_port,
            extra_headers=forward_headers,
        )
        self._send_json(st, resp)
      # Guest transport failures return JSON 502 rather than dropping socket.
      except Exception as exc:  # pylint: disable=broad-exception-caught
        self._send_json(502, {"status": "error", "error": str(exc)})

  server: http_server.ThreadingHTTPServer | None = None
  candidate_ports = (
      (0,)
      if local_port <= 0
      else range(local_port, local_port + max(1, port_probe_count))
  )
  for cand_port in candidate_ports:
    try:
      server = ReusableThreadingHTTPServer(
          ("127.0.0.1", cand_port), _GuestBridgeHandler
      )
      break
    except OSError:
      continue
  if server is None:
    server = ReusableThreadingHTTPServer(("127.0.0.1", 0), _GuestBridgeHandler)
  bound_port = int(server.server_address[1])
  threading.Thread(
      target=server.serve_forever,
      name=f"{thread_name_prefix}_{bound_port}_to_{guest_daemon_port}",
      daemon=True,
  ).start()
  return server, bound_port


# ---------------------------------------------------------------------------
# Shared Pool Daemon Runtime, Identity, Rendering, Async-Job & Tool Helpers
# ---------------------------------------------------------------------------

_RESERVED_CLIENT_USERS = frozenset({
    "user",
    "root",
    "system",
    "administrator",
    "guest",
    "defaultaccount",
    "wdagutilityaccount",
    "nobody",
    "localservice",
    "networkservice",
})
_VALID_CLIENT_USER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,19}$")


def ensure_sibling_runtime_paths(caller_file: str | None) -> None:
  """Appends daemon directory and packaged parent (`runtime/`) to `sys.path`."""
  if not caller_file:
    return
  try:
    here = pathlib.Path(caller_file).resolve().parent
    cands: list[pathlib.Path] = []
    if here != here.parent:
      cands.append(here)
    parent = here.parent
    if parent != parent.parent and (
        here.name in ("harness", "tool_harness")
        or (parent / "license_preflight.py").is_file()
        or (parent / "corp_overlay.py").is_file()
    ):
      cands.append(parent)
    for cand in cands:
      cand_str = str(cand)
      if cand_str and cand_str not in sys.path:
        sys.path.append(cand_str)
  except OSError:
    pass


def load_runtime_introspect_module(
    source_sentinel: str,
    module_name: str,
    caller_file: str | None,
) -> Any:
  """Loads `runtime_introspect` from hydrated sentinel or sibling file."""
  try:
    if (
        isinstance(source_sentinel, str)
        and source_sentinel
        and not source_sentinel.startswith("__GEMCAD_")
    ):
      mod = types.ModuleType(module_name)
      exec(  # pylint: disable=exec-used
          compile(source_sentinel, "<runtime_introspect>", "exec"),
          mod.__dict__,
      )
      return mod
    if caller_file:
      caller_path = pathlib.Path(caller_file)
      if caller_path.is_file():
        here = caller_path.resolve().parent
        for cand in (
            here / "runtime_scripts" / "runtime_introspect.py",
            here / "runtime_introspect.py",
        ):
          if cand.is_file():
            src = cand.read_text(encoding="utf-8")
            mod = types.ModuleType(module_name)
            exec(compile(src, str(cand), "exec"), mod.__dict__)  # pylint: disable=exec-used
            return mod
  except BaseException:  # pylint: disable=broad-exception-caught
    return None
  return None


def is_external_mode(
    corp_overlay: Any,
    env: Mapping[str, Any] | None = None,
    *,
    check_sentinel: bool = True,
) -> bool:
  """Returns True when external mode is active (never inject internal defaults)."""
  if check_sentinel:
    eff_env = os.environ if env is None else env
    raw = str(eff_env.get("GEMCAD_EXTERNAL_MODE") or "").strip().lower()
  elif env is not None and "GEMCAD_EXTERNAL_MODE" in env:
    raw = str(env.get("GEMCAD_EXTERNAL_MODE") or "").strip().lower()
  else:
    raw = str(os.environ.get("GEMCAD_EXTERNAL_MODE") or "").strip().lower()
  if raw in ("1", "true", "yes", "on"):
    return True
  if corp_overlay is not None:
    if check_sentinel:
      sentinel = getattr(corp_overlay, "_SENTINEL_OVERLAY_MODULE", None)
      loader = getattr(corp_overlay, "_import_overlay_submodule", None)
      if callable(loader) and sentinel:
        try:
          return loader(sentinel) is None
        except Exception:  # pylint: disable=broad-exception-caught
          return True
    if hasattr(corp_overlay, "is_external_mode"):
      try:
        if not check_sentinel:
          try:
            return bool(corp_overlay.is_external_mode(env=env))
          except TypeError:
            return bool(corp_overlay.is_external_mode())
        return bool(corp_overlay.is_external_mode())
      except Exception:  # pylint: disable=broad-exception-caught
        return True
  return True


def get_corp_default_license_endpoints(
    corp_overlay: Any,
    suite: str,
    env: Mapping[str, Any] | None = None,
    *,
    pass_env: bool = False,
) -> tuple[tuple[str, int], ...]:
  """Returns default license endpoints for `suite` via `corp_overlay`, or ()."""
  if corp_overlay is None or not hasattr(
      corp_overlay, "get_corp_default_license_endpoints"
  ):
    return ()
  try:
    if pass_env:
      try:
        return tuple(
            corp_overlay.get_corp_default_license_endpoints(suite, env=env)
        )
      except TypeError:
        return tuple(corp_overlay.get_corp_default_license_endpoints(suite))
    return tuple(corp_overlay.get_corp_default_license_endpoints(suite))
  except Exception:  # pylint: disable=broad-exception-caught
    return ()


def sanitize_client_user(client_user: str) -> str:
  """Validates and normalizes a client username, rejecting reserved names."""
  raw = (client_user or "").strip()
  if not raw or ".." in raw or raw.endswith("."):
    return ""
  if not _VALID_CLIENT_USER_RE.fullmatch(raw):
    return ""
  if raw.lower() in _RESERVED_CLIENT_USERS:
    return ""
  return raw


def get_windows_username(
    *,
    posix_fallback: str | None = None,
    win_default: str = "",
) -> str:
  """Returns the active Windows username via Win32 `GetUserNameW` or env."""
  if posix_fallback is not None and os.name != "nt":
    return os.environ.get("USER", posix_fallback)
  try:
    buf = ctypes.create_unicode_buffer(256)
    size = ctypes.c_ulong(256)
    if ctypes.windll.advapi32.GetUserNameW(buf, ctypes.byref(size)):  # type: ignore[attr-defined]
      return buf.value
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  return os.environ.get("USERNAME", win_default)


def draw_thick_rgb_line(
    buf: bytearray,
    w: int,
    h: int,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    col: tuple[int, int, int],
) -> None:
  """Draws a 3x3-thick Bresenham line into a tightly packed RGB `bytearray`."""
  dx = abs(x1 - x0)
  dy = -abs(y1 - y0)
  sx = 1 if x0 < x1 else -1
  sy = 1 if y0 < y1 else -1
  err = dx + dy
  cr, cg, cb = col
  while True:
    if 1 <= x0 < w - 1 and 1 <= y0 < h - 1:
      for oy in (-1, 0, 1):
        for ox in (-1, 0, 1):
          idx = ((y0 + oy) * w + (x0 + ox)) * 3
          buf[idx] = cr
          buf[idx + 1] = cg
          buf[idx + 2] = cb
    if x0 == x1 and y0 == y1:
      break
    e2 = 2 * err
    if e2 >= dy:
      err += dy
      x0 += sx
    if e2 <= dx:
      err += dx
      y0 += sy


def persist_async_job_json(
    fpath: str,
    record: Mapping[str, Any],
    *,
    max_history: int = 32,
) -> None:
  """Atomically writes an async job record JSON file and prunes old files."""
  if not fpath:
    return
  try:
    jdir = os.path.dirname(fpath)
    effective_jdir = jdir or "."
    if jdir:
      os.makedirs(jdir, exist_ok=True)
    if os.name != "nt":
      dir_st = os.lstat(effective_jdir)
      if not stat.S_ISDIR(dir_st.st_mode) or dir_st.st_uid != os.getuid():
        return
      if jdir:
        with contextlib.suppress(OSError):
          os.chmod(jdir, 0o700)
    tmp_p = f"{fpath}.{os.getpid()}.{secrets.token_hex(3)}.tmp"
    raw = json.dumps(record, default=str).encode("utf-8")
    tmp_created = False
    try:
      open_flags = (
          os.O_WRONLY
          | os.O_CREAT
          | os.O_EXCL
          | getattr(os, "O_NOFOLLOW", 0)
          | getattr(os, "O_BINARY", 0)
      )
      fd = os.open(tmp_p, open_flags, 0o600)
      tmp_created = True
      try:
        with os.fdopen(fd, "wb") as fh:
          fd = -1
          fh.write(raw)
      finally:
        if fd >= 0:
          with contextlib.suppress(OSError):
            os.close(fd)
      os.replace(tmp_p, fpath)
      tmp_created = False
    finally:
      if tmp_created:
        with contextlib.suppress(OSError):
          os.unlink(tmp_p)
    if max_history > 0:
      try:
        files = sorted(
            (
                os.path.join(effective_jdir, fn)
                for fn in os.listdir(effective_jdir)
                if fn.endswith(".json")
            ),
            key=os.path.getmtime,
            reverse=True,
        )
        for stale_p in files[max_history:]:
          with contextlib.suppress(OSError):
            os.remove(stale_p)
      except OSError:
        pass
  except Exception:  # pylint: disable=broad-exception-caught
    pass


def load_async_job_json(fpath: str) -> dict[str, Any] | None:
  """Loads a persisted async job record JSON dict, or `None` on failure."""
  if not fpath:
    return None
  if os.name == "nt" and os.path.islink(fpath):
    return None
  flags = (
      os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
  )
  try:
    fd = os.open(fpath, flags)
  except OSError:
    return None
  try:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
      return None
    if os.name != "nt" and st.st_uid != os.getuid():
      return None
    with os.fdopen(fd, "rb") as fh:
      fd = -1
      raw = fh.read()
  except Exception:  # pylint: disable=broad-exception-caught
    return None
  finally:
    if fd >= 0:
      with contextlib.suppress(OSError):
        os.close(fd)
  try:
    parsed = json.loads(raw.decode("utf-8", errors="replace"))
    return parsed if isinstance(parsed, dict) else None
  except Exception:  # pylint: disable=broad-exception-caught
    return None


def check_flexnet_license_preflight_failure(
    lic_probe: Any,
    *,
    suite: str,
    remote_flag_key: str,
    license_preflight_mod: Any,
    is_ext: bool,
    internal_remediation: str,
    fallback_error_prefix: str,
    fallback_error_suffix: str,
    fallback_remediation: str,
    elapsed_s: float = 0.0,
    env: Mapping[str, Any] | None = None,
    extra_fields: Mapping[str, Any] | None = None,
    include_cache_hit: bool = False,
) -> dict[str, Any] | None:
  """Returns canonical `license_unreachable` payload if cold launch must abort."""
  if (
      not isinstance(lic_probe, dict)
      or lic_probe.get("skipped")
      or not lic_probe.get(remote_flag_key)
      or lic_probe.get("any_tcp_reachable")
  ):
    return None
  eff_env = os.environ if env is None else env
  force_var = (
      getattr(license_preflight_mod, "GLOBAL_FORCE_ENV_VAR", "")
      if license_preflight_mod is not None
      else "GEMCAD_FORCE_LICENSE_PREFLIGHT"
  )
  force_preflight = str(eff_env.get(force_var) or "").strip().lower() in (
      "1",
      "true",
      "yes",
      "on",
  )
  if str(eff_env.get("TEST_TMPDIR") or "").strip() and not force_preflight:
    return None

  unreach = list(lic_probe.get("unreachable_endpoints") or [])
  srv_reach = dict(lic_probe.get("server_reachability") or {})
  checked_tuples = list(lic_probe.get("checked_endpoint_tuples") or [])
  checked_strs = list(lic_probe.get("checked_endpoints") or [])
  elapsed_ms = float(
      lic_probe.get("elapsed_ms", max(0.0, float(elapsed_s)) * 1000.0)
  )
  remediation = "" if is_ext else internal_remediation
  merged_extra: dict[str, Any] = {
      "elapsed_s": round(max(0.0, float(elapsed_s)), 3),
      "unreachable_endpoints": unreach,
      "server_reachability": srv_reach,
  }
  if extra_fields:
    merged_extra.update(extra_fields)
  probe_results = {
      f"{h}:{p}": bool(srv_reach.get(f"{p}@{h}", False))
      for h, p in checked_tuples
  }
  if license_preflight_mod is not None:
    kwargs: dict[str, Any] = {
        "elapsed_ms": elapsed_ms,
        "remediation": remediation,
        "probe_results": probe_results or None,
        "extra_fields": merged_extra,
    }
    if include_cache_hit:
      kwargs["cache_hit"] = bool(lic_probe.get("cache_hit", False))
    return license_preflight_mod.build_license_unreachable_payload(
        suite,
        checked_tuples or checked_strs or unreach,
        **kwargs,
    )
  checked_out = (
      checked_strs or [f"{h}:{p}" for h, p in checked_tuples] or unreach
  )
  return {
      "status": "error",
      "ok": False,
      "reachable": False,
      "error_code": "license_unreachable",
      "suite": suite,
      "checked_endpoints": checked_out,
      "license_endpoints_checked": list(checked_out),
      "elapsed_ms": round(elapsed_ms, 2),
      "error": (
          fallback_error_prefix
          + ", ".join(unreach or checked_out)
          + fallback_error_suffix
      ),
      "remediation": remediation or fallback_remediation,
      **merged_extra,
  }


# ---------------------------------------------------------------------------
# Allegro SKILL Static Safety Helpers (shared by daemon & stateful tools)
# ---------------------------------------------------------------------------

_BLOCKING_SKILL_FUNCTIONS: tuple[str, ...] = (
    "axlUIConfirm",
    "axlUIConfirmEx",
    "axlUIYesNo",
    "axlUIYesNoCancel",
    "axlUIPrompt",
    "axlUIViewFile",
    "axlUIGetUserData",
    "axlUIEditFile",
    "axlDMFileBrowse",
    "axlDMDirectoryBrowse",
    "axlFormCreate",
    "axlFormDisplay",
    "axlEnterPoint",
    "axlEnterPath",
    "axlEnterString",
    "axlEnterBox",
    "axlEnterEvent",
    "axlEnterAngle",
    "axlEnterDist",
    "axlSelect",
    "axlSingleSelectPoint",
    "axlOSExit",
)
_BLOCKING_SKILL_ALT = "|".join(
    re.escape(fn) for fn in _BLOCKING_SKILL_FUNCTIONS
)
_BLOCKING_PREFIX_RE = re.compile(
    rf"(?<![A-Za-z0-9_?'])({_BLOCKING_SKILL_ALT})\s*\("
)
_BLOCKING_LISP_RE = re.compile(rf"\(\s*({_BLOCKING_SKILL_ALT})(?=[\s)])")
_SINGLE_SELECT_BOX_INTERACTIVE_PREFIX_RE = re.compile(
    r"(?<![A-Za-z0-9_?'])axlSingleSelectBox\s*\(\s*(?:\)|nil(?:\s|,|\)))"
)
_SINGLE_SELECT_BOX_INTERACTIVE_LISP_RE = re.compile(
    r"\(\s*axlSingleSelectBox(?:\s*\)|\s+nil(?:\s|\)))"
)
_EXIT_PREFIX_RE = re.compile(r"(?<![A-Za-z0-9_?'])exit\s*\(")
_EXIT_LISP_RE = re.compile(r"(?:^|[\s;])\(\s*exit\s*\)")
_SAVE_DESIGN_PREFIX_RE = re.compile(r"(?<![A-Za-z0-9_?'])axlSaveDesign\s*\(")
_SAVE_DESIGN_LISP_RE = re.compile(r"\(\s*axlSaveDesign(?=[\s)])")
_DRY_RUN_FORBIDDEN_PREFIX_RE = re.compile(
    r"(?<![A-Za-z0-9_?'])(axlSaveDesign|axlOpenDesign|axlOpenDesignForBatch)\s*\("
)
_DRY_RUN_FORBIDDEN_LISP_RE = re.compile(
    r"\(\s*(axlSaveDesign|axlOpenDesign|axlOpenDesignForBatch)(?=[\s)])"
)
_DESIGN_OPEN_OR_CREATE_RE = re.compile(
    r"(?<![A-Za-z0-9_?'])(?:axlOpenDesign|axlOpenDesignForBatch|axlNewDesign|"
    r"axlCreateNewDesign|axlSaveDesign|load[iqs]?|evalfile)\b"
)
_BOARD_DB_QUERY_OR_MUTATION_RE = re.compile(
    r"(?<![A-Za-z0-9_?'])(?:axlDBGetDesign|axlDBGetShapes|axlDBGetExtents|"
    r"axlGetXSection|axlVisibleGet|axlVisibleDesign|axlDBCreateNet|"
    r"axlDBCreatePath|axlDBCreateShape|axlDBCreateVia|axlDBCreatePin|"
    r"axlDBCreateComponent|axlDBCreateSymbol|axlDRCUpdate|axlSelectByName|"
    r"axlSetFindFilter|axlGetFindFilter|axlDBFindByName|axlClearSelSet)\b"
)


def strip_skill_comments(code: str, *, strip_strings: bool = True) -> str:
  """Strips SKILL comments (and optionally string literals) with spaces."""
  out: list[str] = []
  n = len(code)
  i = 0
  in_str = False
  escape = False
  in_line_comment = False
  in_block_comment = False
  while i < n:
    ch = code[i]
    nxt = code[i + 1] if i + 1 < n else ""
    if in_line_comment:
      if ch == "\n":
        in_line_comment = False
        out.append("\n")
      else:
        out.append(" ")
      i += 1
      continue
    if in_block_comment:
      if ch == "*" and nxt == "/":
        in_block_comment = False
        out.extend((" ", " "))
        i += 2
      else:
        out.append("\n" if ch == "\n" else " ")
        i += 1
      continue
    if in_str:
      if not strip_strings:
        out.append(ch)
      if escape:
        escape = False
      elif ch == "\\":
        escape = True
      elif ch == '"':
        in_str = False
      if strip_strings:
        out.append("\n" if ch == "\n" else " ")
      i += 1
      continue
    if ch == ";":
      in_line_comment = True
      out.append(" ")
      i += 1
      continue
    if ch == "/" and nxt == "*":
      in_block_comment = True
      out.extend((" ", " "))
      i += 2
      continue
    if ch == '"':
      in_str = True
      out.append(" " if strip_strings else ch)
      i += 1
      continue
    out.append(ch)
    i += 1
  return "".join(out)


def skill_requires_active_board(code: str) -> bool:
  """Returns True when SKILL queries/mutates a board without opening one."""
  stripped = strip_skill_comments(code or "", strip_strings=True)
  if _DESIGN_OPEN_OR_CREATE_RE.search(stripped):
    return False
  return bool(_BOARD_DB_QUERY_OR_MUTATION_RE.search(stripped))


def check_skill_dry_run_safety(
    code: str, *, mode: str = "dry_run=True"
) -> dict[str, Any]:
  """Rejects explicit DB save/open calls that cancel Allegro transactions."""
  stripped = strip_skill_comments(code, strip_strings=True)
  hits: list[str] = []
  for pattern in (_DRY_RUN_FORBIDDEN_PREFIX_RE, _DRY_RUN_FORBIDDEN_LISP_RE):
    for match in pattern.finditer(stripped):
      fn = match.group(1)
      if fn not in hits:
        hits.append(fn)
  if hits:
    return {
        "ok": False,
        "forbidden_calls": hits,
        "error": (
            f"SKILL call(s) {hits} cancel active Allegro DB transactions"
            f" (`axlDBTransactionStart`) and cannot be used with `{mode}`."
        ),
    }
  return {"ok": True, "forbidden_calls": []}


def check_skill_non_interactive_safety(code: str) -> dict[str, Any]:
  """Detects SKILL calls that block headless `-nograph` execution on modal UI."""
  stripped = strip_skill_comments(code, strip_strings=True)
  hits: list[str] = []
  for match in _BLOCKING_PREFIX_RE.finditer(stripped):
    fn = match.group(1)
    if fn not in hits:
      hits.append(fn)
  for match in _BLOCKING_LISP_RE.finditer(stripped):
    fn = match.group(1)
    if fn not in hits:
      hits.append(fn)
  if _SINGLE_SELECT_BOX_INTERACTIVE_PREFIX_RE.search(
      stripped
  ) or _SINGLE_SELECT_BOX_INTERACTIVE_LISP_RE.search(stripped):
    if "axlSingleSelectBox" not in hits:
      hits.append("axlSingleSelectBox")
  if _EXIT_PREFIX_RE.search(stripped) or _EXIT_LISP_RE.search(stripped):
    if "exit" not in hits:
      hits.append("exit")
  has_save = bool(
      _SAVE_DESIGN_PREFIX_RE.search(stripped)
      or _SAVE_DESIGN_LISP_RE.search(stripped)
  )
  if has_save and not re.search(r"\?noconfirm\b", stripped, re.IGNORECASE):
    hits.append("axlSaveDesign (missing ?noConfirm t)")
  if hits:
    return {
        "ok": False,
        "blocking_calls": hits,
        "error": (
            "SKILL script invokes interactive/modal or early-exit call(s) that"
            " hang or abort headless Allegro `-nograph` batch execution: "
            + ", ".join(hits)
            + ". Remove UI/prompt/exit calls and use `?noConfirm t` on"
            " `axlSaveDesign` (or let `mutating=True` auto-save). To inspect"
            " or stage an interactive menu script into the user's workspace"
            " without executing it headlessly, stage it via"
            " `auxiliary_files_json` (or write it cleanly without calling"
            " `load(...)` on it)."
        ),
    }
  return {"ok": True, "blocking_calls": []}


# ---------------------------------------------------------------------------
# Console Stream Helpers (shared by Autodesk daemon & stateful tools)
# ---------------------------------------------------------------------------

_DEFAULT_CONSOLE_STREAM_MAX_BYTES = 1024 * 1024


def decode_console_output(raw: bytes | str | None) -> str:
  """Decodes Windows CLI output, handling UTF-16LE from `accoreconsole.exe`."""
  if raw is None:
    return ""
  if isinstance(raw, str):
    return raw.replace("\x00", "")
  if not raw:
    return ""
  if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
    return (
        raw.decode("utf-16", errors="replace")
        .lstrip("\ufeff")
        .replace("\x00", "")
    )
  if len(raw) >= 4 and raw.count(b"\x00") > (len(raw) // 4):
    padded = raw if len(raw) % 2 == 0 else raw + b"\x00"
    return (
        padded.decode("utf-16-le", errors="replace")
        .lstrip("\ufeff")
        .replace("\x00", "")
    )
  return raw.decode("utf-8", errors="replace").replace("\x00", "")


def drain_bytes_stream_bounded(
    stream: Any,
    chunks: list[bytes],
    byte_counter: list[int],
    lock: threading.Lock,
    dropped_bytes_box: list[int] | None = None,
    *,
    max_bytes: int = _DEFAULT_CONSOLE_STREAM_MAX_BYTES,
) -> None:
  """Drains a binary subprocess pipe into bounded tail chunks."""
  if stream is None:
    return
  total_b = 0
  read_fn = getattr(stream, "read1", stream.read)
  try:
    while True:
      chunk = read_fn(4096)
      if not chunk:
        break
      with lock:
        byte_counter[0] += len(chunk)
        chunks.append(chunk)
        total_b += len(chunk)
        while total_b > max_bytes and len(chunks) > 1:
          dropped = chunks.pop(0)
          total_b -= len(dropped)
          if dropped_bytes_box is not None:
            dropped_bytes_box[0] += len(dropped)
  except (OSError, ValueError):
    pass


def join_aligned_console_chunks(
    chunks: list[bytes],
    dropped_bytes: int = 0,
    *,
    tail_chunk_limit: int | None = None,
    tail_byte_limit: int | None = None,
) -> bytes:
  """Joins buffered console chunks aligned to an even UTF-16LE byte offset."""
  if not chunks:
    return b""
  start_offset = max(0, int(dropped_bytes))
  if tail_byte_limit is not None and tail_byte_limit > 0:
    acc = 0
    keep_from = len(chunks)
    for idx in range(len(chunks) - 1, -1, -1):
      acc += len(chunks[idx])
      keep_from = idx
      if acc >= tail_byte_limit:
        break
    if keep_from > 0:
      start_offset += sum(len(c) for c in chunks[:keep_from])
    raw = b"".join(chunks[keep_from:])
    if len(raw) > tail_byte_limit:
      trim = len(raw) - tail_byte_limit
      start_offset += trim
      raw = raw[trim:]
  elif tail_chunk_limit is not None and len(chunks) > tail_chunk_limit:
    start_offset += sum(len(c) for c in chunks[:-tail_chunk_limit])
    raw = b"".join(chunks[-tail_chunk_limit:])
  else:
    raw = b"".join(chunks)
  if start_offset % 2 == 1 and len(raw) >= 2:
    raw = raw[1:]
  return raw


def collect_aligned_console_streams(
    proc: Any,
    t_out: threading.Thread,
    t_err: threading.Thread,
    out_chunks: list[bytes],
    err_chunks: list[bytes],
    out_dropped_box: list[int],
    err_dropped_box: list[int],
    out_lock: threading.Lock,
    *,
    join_timeout: float = 2.0,
) -> tuple[str, str]:
  """Joins stdout/stderr reader threads, closes pipes, and decodes output."""
  t_out.join(timeout=join_timeout)
  t_err.join(timeout=join_timeout)
  for pipe, thr in ((proc.stdout, t_out), (proc.stderr, t_err)):
    if pipe is not None and not thr.is_alive():
      with contextlib.suppress(OSError):
        pipe.close()
  with out_lock:
    return (
        decode_console_output(
            join_aligned_console_chunks(out_chunks, out_dropped_box[0])
        ),
        decode_console_output(
            join_aligned_console_chunks(err_chunks, err_dropped_box[0])
        ),
    )


# ---------------------------------------------------------------------------
# NX Window Title & License Endpoint Helpers (shared by daemon & stateful tools)
# ---------------------------------------------------------------------------

_NX_WINDOW_GENERIC_SEGMENTS = frozenset({
    "nx",
    "siemens nx",
    "modeling",
    "gateway",
    "drafting",
    "manufacturing",
    "assemblies",
    "sheet metal",
    "nx sheet metal",
    "simulation",
    "pre/post",
    "shape studio",
    "routing",
    "inspection",
    "mechatronics concept designer",
    "pcb exchange",
    "no part",
    "read only",
    "read-only",
})
_NX_TITLE_BADGE_RE = re.compile(
    r"(?:\s*(?:\((?:modified|read[- ]?only|work|display|displayed|"
    r"partially\s+loaded)\)|\[(?:modified|read[- ]?only|work|display|"
    r"displayed)\])|\*)+$",
    flags=re.IGNORECASE,
)


def strip_nx_title_part_annotations(raw_token: str) -> str:
  """Strips chained `(Modified)` / `(Read-Only)` / `(Work)` / `[Work]` / `*`."""
  cleaned = str(raw_token or "").strip()
  while True:
    nxt = _NX_TITLE_BADGE_RE.sub("", cleaned).strip()
    if nxt == cleaned:
      break
    cleaned = nxt
  return cleaned


def extract_outer_bracket_content(title: str) -> str:
  """Extracts outermost `[...]` segment, handling nested tags like `[Work]`."""
  start = title.find("[")
  if start == -1:
    return ""
  depth = 0
  for idx in range(start, len(title)):
    ch = title[idx]
    if ch == "[":
      depth += 1
    elif ch == "]":
      depth -= 1
      if depth == 0:
        return title[start + 1 : idx]
  end = title.rfind("]")
  if end > start:
    return title[start + 1 : end]
  return ""


def parse_nx_window_part_info(
    window_titles: Sequence[str],
    discovered_files: Sequence[str] | None = None,
    recent_history_parts: Sequence[str] | None = None,
) -> dict[str, str]:
  """Extracts open part name and path from live `ugraf.exe` window titles."""
  raw_candidate = ""
  for raw_title in window_titles or ():
    title = str(raw_title or "").strip()
    if not title:
      continue
    bracket_inner = extract_outer_bracket_content(title)
    if bracket_inner:
      inner = strip_nx_title_part_annotations(bracket_inner)
      if inner and inner.lower() not in _NX_WINDOW_GENERIC_SEGMENTS:
        raw_candidate = inner
        break
      if inner.lower() == "no part":
        continue
    segments = [
        strip_nx_title_part_annotations(seg)
        for seg in re.split(r"\s+-\s+", title)
        if seg.strip()
    ]
    part_segments: list[str] = []
    for seg in segments:
      low_seg = seg.lower()
      if low_seg in _NX_WINDOW_GENERIC_SEGMENTS:
        continue
      if re.fullmatch(r"(?:siemens\s+)?nx(?:\s+\d+(?:\.\d+)*)?", low_seg):
        continue
      part_segments.append(seg)
    if part_segments:
      raw_candidate = " - ".join(part_segments)
      break

  if not raw_candidate:
    return {"open_part_name": "", "open_part_title": "", "live_active_part": ""}

  is_windows_path = bool(
      re.search(r"^[A-Za-z]:[\\/]", raw_candidate)
      or raw_candidate.startswith("\\\\")
      or "\\" in raw_candidate
  )
  is_unix_path = bool(raw_candidate.startswith(("/", "./", "../", "~/")))
  is_teamcenter = bool(
      raw_candidate.upper().startswith(("@DB", "%UGMGR"))
      or ("/" in raw_candidate and not is_windows_path and not is_unix_path)
  )
  if is_teamcenter:
    return {
        "open_part_name": raw_candidate,
        "open_part_title": raw_candidate,
        "live_active_part": raw_candidate,
    }
  if is_windows_path or is_unix_path:
    leaf = pathlib.PureWindowsPath(raw_candidate.replace("/", "\\")).name
    stem = os.path.splitext(leaf)[0] or raw_candidate
    return {
        "open_part_name": stem,
        "open_part_title": leaf or raw_candidate,
        "live_active_part": raw_candidate,
    }

  has_prt_ext = raw_candidate.lower().endswith(".prt")
  part_title = raw_candidate if has_prt_ext else f"{raw_candidate}.prt"
  part_stem = os.path.splitext(part_title)[0]
  target_low = part_title.lower()
  stem_low = part_stem.lower()
  for pool in (recent_history_parts or (), discovered_files or ()):
    for cand_path in pool:
      p_str = str(cand_path or "").strip()
      if not p_str:
        continue
      cand_leaf = pathlib.PureWindowsPath(p_str.replace("/", "\\")).name.lower()
      cand_stem = os.path.splitext(cand_leaf)[0]
      if cand_leaf == target_low or (
          cand_leaf.endswith(".prt") and cand_stem == stem_low
      ):
        return {
            "open_part_name": part_stem,
            "open_part_title": (
                pathlib.PureWindowsPath(p_str.replace("/", "\\")).name
            ),
            "live_active_part": p_str,
        }
  return {
      "open_part_name": part_stem,
      "open_part_title": part_title,
      "live_active_part": part_title,
  }


def resolve_nx_non_serving_license_hosts(
    corp_overlay: Any,
    env: Mapping[str, Any] | None = None,
) -> frozenset[str]:
  """Returns non-NX default license hosts (empty in external mode)."""
  if is_external_mode(corp_overlay, env=env, check_sentinel=False):
    return frozenset()
  hosts: set[str] = set()
  nx_hosts = {
      str(h).lower()
      for h, _ in get_corp_default_license_endpoints(
          corp_overlay, "nx", env=env, pass_env=True
      )
  }
  for h, _ in get_corp_default_license_endpoints(
      corp_overlay, "creo", env=env, pass_env=True
  ):
    hl = str(h).strip().lower()
    if hl and hl not in nx_hosts:
      hosts.add(hl)
  return frozenset(hosts)


def resolve_nx_corp_default_endpoints(
    corp_overlay: Any,
    loopback_endpoints: Sequence[tuple[str, int]],
    env: Mapping[str, Any] | None = None,
) -> tuple[tuple[str, int], ...]:
  """Returns default NX license endpoints ONLY in internal mode."""
  if is_external_mode(corp_overlay, env=env, check_sentinel=False):
    return ()
  base = list(
      get_corp_default_license_endpoints(
          corp_overlay, "nx", env=env, pass_env=True
      )
  )
  if not base:
    return ()
  seen: set[tuple[str, int]] = set()
  deduped: list[tuple[str, int]] = []
  for host, port in (*base, *loopback_endpoints):
    key = (str(host).lower(), int(port))
    if key not in seen:
      seen.add(key)
      deduped.append((str(host), int(port)))
  return tuple(deduped)
