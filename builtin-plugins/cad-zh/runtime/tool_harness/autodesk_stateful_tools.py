"""Stateful Autodesk CAD/BIM suite (Fusion, Inventor, AutoCAD, Revit, Help MCP).

Provides a unified 12-tool stateful session (`AutodeskStatefulSession`) across
the most widely used Autodesk engineering tools on both Windows and macOS:
  1. **Autodesk Fusion Built-In Local MCP (`127.0.0.1:27182/mcp`, Win &
  macOS)**:
     - Zero-click `<MCPServerEnabled Value="1"/>` auto-configuration across
       Windows `%APPDATA%` and macOS `~/Library/Application Support` (including
       per-user hash subdirectories `Options/*/NMachineSpecificOptions.xml` and
       custom `<MCPServerPort>` discovery).
     - Dynamic `tools/list` discovery and `Mcp-Session-Id` reuse so script,
       viewport, and documentation calls work across Fusion MCP schema updates
       (with raw HTTP/1.0 TCP fallback for `NsMCP10` chunked framing bugs and
       non-blocking UI guards for `messageBox` / `inputBox` / `selectEntity`).
  2. **Autodesk Inventor Professional (`Inventor.Application` STA COM)**:
     - Standalone Windows STA COM worker daemon (`autodesk_pool_daemon.py` on
       `:18816..18819` / `:8816..8819` / `:28816..28819`) plus local in-process
       Windows fallback for `.ipt`, `.iam`, `.idw`, `.ipn` script execution,
       case- and unit-preserving parameter sweeps, B-Rep/assembly inspection,
       viewport capture, and native STEP/STL export.
  3. **Autodesk AutoCAD & Verticals (`accoreconsole.exe` &
  `AutoCAD.Application`)**:
     - Headless `.scr`/AutoLISP execution with optional `/i <input.dwg>`
     support,
       live `AutoCAD.Application` COM attachment, AutoCAD Mechanical/Electrical/
       Civil 3D discovery, explicit AutoCAD LT diagnostics, and DWG TrueView.
  4. **Autodesk Revit / BIM Discovery & Official Product Help MCP**:
     - Detects local Revit installations & Revit MCP Technical Preview add-ins,
       and integrates Autodesk's public zero-auth Product Help MCP endpoint
       (`https://developer.api.autodesk.com/knowledge/public/v1/mcp`) covering
       110+ Autodesk products (Fusion, AutoCAD, Inventor, Revit, Civil 3D, APS).
  5. **Strict Fail-Closed Execution (Zero Placeholder Fallbacks)**:
     - Never synthesizes stub STEP/STL/DXF files or 1x1 placeholder PNGs when
       desktop Autodesk kernels are offline.
"""

from __future__ import annotations

import ast
import base64
from collections.abc import Callable, Iterator, Mapping, Sequence
import contextlib
import dataclasses
import glob
import hashlib
import importlib
import importlib.util
import io
import ipaddress
import json
import math
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib

try:
  from _unused_pkg.third_party.host_sdk.sdk.py import types  # type: ignore[import-not-found]
except ImportError:
  types = None  # type: ignore[assignment]

# pylint: disable=g-import-not-at-top
try:
  from cad_checks import occt_env
except ImportError:
  try:
    from cad_checks import occt_env  # type: ignore[no-redef]
  except ImportError:
    try:
      from gemcad.cad_checks import occt_env  # type: ignore[no-redef]
    except ImportError:
      occt_env = None  # type: ignore[assignment]

try:
  import corp_overlay
except ImportError:
  try:
    import corp_overlay  # type: ignore[no-redef]
  except ImportError:
    corp_overlay = None  # type: ignore[assignment]

try:
  import connector_engine
except ImportError:
  try:
    import connector_engine  # type: ignore[no-redef]
  except ImportError:
    try:
      from gemcad import connector_engine  # type: ignore[no-redef]
    except ImportError:
      connector_engine = None  # type: ignore[assignment]

# pylint: disable=g-import-not-at-top
try:
  from tool_harness import daemon_http_core  # type: ignore[import-not-found]
except ImportError:
  try:
    _dhc_mod = importlib.import_module("daemon_http_core")
  except ImportError:
    _dhc_path = (
        pathlib.Path(__file__).resolve().with_name("daemon_http_core.py")
    )
    _dhc_spec = importlib.util.spec_from_file_location(
        "daemon_http_core", str(_dhc_path)
    )
    if _dhc_spec is None or _dhc_spec.loader is None:
      raise
    _dhc_mod = importlib.util.module_from_spec(_dhc_spec)
    sys.modules["daemon_http_core"] = _dhc_mod
    _dhc_spec.loader.exec_module(_dhc_mod)
  daemon_http_core = _dhc_mod  # type: ignore[assignment,no-redef]
# pylint: enable=g-import-not-at-top


def _autodesk_loopback_headers(explicit_token: str = "") -> dict[str, str]:
  """Returns `X-GemCAD-Token` headers for Autodesk daemon calls."""
  return daemon_http_core.loopback_auth_headers(
      env_keys=(
          "GEMCAD_AUTODESK_DAEMON_TOKEN",
          "GEMCAD_DAEMON_TOKEN",
          "GEMCAD_LOOPBACK_TOKEN",
      ),
      explicit_token=explicit_token,
  )


def _is_external_mode() -> bool:
  if corp_overlay is not None and hasattr(corp_overlay, "is_external_mode"):
    return bool(corp_overlay.is_external_mode())
  return True


(
    AUTODESK_WINDOWS_WORKER_DAEMON_PY,
    AUTODESK_DAEMON_VERSION,
) = daemon_http_core.load_and_stamp_pool_daemon(
    __file__, "autodesk_pool_daemon.py", "v2_gemcad_autodesk_"
)

_DESTRUCTIVE_LIVE_TOKENS: tuple[tuple[str, str], ...] = (
    (".quit(", "Calling `.Quit()` on a live Autodesk session is blocked."),
    ("taskkill", "Invoking `taskkill` on Autodesk processes is blocked."),
    (
        "stop-process",
        "Invoking `Stop-Process` on Autodesk processes is blocked.",
    ),
    ("os.kill", "Invoking `os.kill` on Autodesk processes is blocked."),
)
_AUTOCAD_DESTRUCTIVE_CMD_RE = re.compile(
    r'(?:^|[\s(\'";])[_.]*(?:quit|exit|closeall)(?=$|[\s)\'";])',
    re.IGNORECASE,
)
_BLOCKED_COM_ATTRS = frozenset({"quit", "closeall"})
_BLOCKED_OS_ATTRS = frozenset(
    {"kill", "system", "popen", "execl", "execv", "spawnl", "spawnv"}
)
_MAX_INLINE_RPC_BYTES = 12 * 1024 * 1024


_sanitize_filename_token = daemon_http_core.sanitize_filename_token


_decode_console_output = daemon_http_core.decode_console_output


_ensure_within_dir = daemon_http_core.ensure_within_dir
_ProtectedComProxy = daemon_http_core.ProtectedComProxy
_AUTOCAD_OUTPUT_MAX_BYTES = 1024 * 1024
_AUTOCAD_LOCAL_SPIN_POLL_S = 1.0


def _drain_bytes_stream_bounded(
    stream: Any,
    chunks: list[bytes],
    byte_counter: list[int],
    lock: threading.Lock,
    dropped_bytes_box: list[int] | None = None,
) -> None:
  """Drains a binary subprocess pipe into bounded tail chunks."""
  daemon_http_core.drain_bytes_stream_bounded(
      stream,
      chunks,
      byte_counter,
      lock,
      dropped_bytes_box,
      max_bytes=_AUTOCAD_OUTPUT_MAX_BYTES,
  )


_join_aligned_console_chunks = daemon_http_core.join_aligned_console_chunks


def _run_local_accoreconsole_with_spin_guard(
    cmd: Sequence[str],
    *,
    cwd: str,
    timeout_s: float,
    target_dxf: pathlib.Path,
    scr_path: pathlib.Path,
) -> tuple[int, str, str, dict[str, Any] | None]:
  """Runs local `accoreconsole.exe` with bounded streaming and spin detection."""
  popen_kwargs: dict[str, Any] = {
      "cwd": cwd,
      "env": daemon_http_core.strip_daemon_token_env(),
      "stdin": subprocess.DEVNULL,
      "stdout": subprocess.PIPE,
      "stderr": subprocess.PIPE,
  }
  if os.name == "nt":
    popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
  proc = subprocess.Popen(list(cmd), **popen_kwargs)
  out_chunks: list[bytes] = []
  err_chunks: list[bytes] = []
  out_dropped_box = [0]
  err_dropped_box = [0]
  out_bytes_box = [0]
  err_bytes_box = [0]
  out_lock = threading.Lock()
  t_out = threading.Thread(
      target=_drain_bytes_stream_bounded,
      args=(proc.stdout, out_chunks, out_bytes_box, out_lock, out_dropped_box),
      daemon=True,
  )
  t_err = threading.Thread(
      target=_drain_bytes_stream_bounded,
      args=(proc.stderr, err_chunks, err_bytes_box, out_lock, err_dropped_box),
      daemon=True,
  )
  t_out.start()
  t_err.start()

  def _collect_streams(join_timeout: float = 2.0) -> tuple[str, str]:
    return daemon_http_core.collect_aligned_console_streams(
        proc,
        t_out,
        t_err,
        out_chunks,
        err_chunks,
        out_dropped_box,
        err_dropped_box,
        out_lock,
        join_timeout=join_timeout,
    )

  t0 = time.monotonic()
  deadline = t0 + max(0.1, float(timeout_s))
  poll_interval_s = max(0.01, float(_AUTOCAD_LOCAL_SPIN_POLL_S))
  last_chk = t0
  prev_dxf_sig: tuple[int, int] | None = None
  spin_tracker = daemon_http_core.RepeatingOutputSpinTracker()
  stall_payload: dict[str, Any] | None = None
  timed_out = False

  try:
    while True:
      if proc.poll() is not None:
        break
      now = time.monotonic()
      if now >= deadline:
        timed_out = True
        break
      if (now - last_chk) >= poll_interval_s:
        last_chk = now
        with out_lock:
          stream_out_b = out_bytes_box[0]
          stream_err_b = err_bytes_box[0]
          cur_out_txt = _decode_console_output(
              _join_aligned_console_chunks(
                  out_chunks, out_dropped_box[0], tail_byte_limit=16384
              )
          )
          cur_err_txt = _decode_console_output(
              _join_aligned_console_chunks(
                  err_chunks, err_dropped_box[0], tail_byte_limit=16384
              )
          )
        cur_dxf_sig: tuple[int, int] | None = None
        if target_dxf.is_file():
          with contextlib.suppress(OSError):
            st_dxf = target_dxf.stat()
            cur_dxf_sig = (int(st_dxf.st_size), int(st_dxf.st_mtime_ns))
        dxf_changed = cur_dxf_sig is not None and cur_dxf_sig != prev_dxf_sig
        prev_dxf_sig = cur_dxf_sig
        spin_hit = spin_tracker.observe(
            cur_out_txt,
            cur_err_txt,
            stream_bytes=(stream_out_b, stream_err_b),
            artifact_progressed=dxf_changed,
        )
        if spin_hit is not None:
          spin_unit = str(
              spin_hit.get("unit_display") or spin_hit.get("unit") or ""
          ).strip()
          spin_repeats = int(spin_hit.get("repeats") or 0)
          daemon_http_core.kill_pid_tree(int(getattr(proc, "pid", 0) or 0))
          with contextlib.suppress(Exception):
            proc.kill()
          with contextlib.suppress(Exception):
            proc.wait(timeout=2.0)
          so_s, se_s = _collect_streams(join_timeout=1.5)
          stall_payload = {
              "status": "error",
              "ok": False,
              "error_code": "autocad_output_spin_stall",
              "stall_detected": True,
              "prompt_detected": spin_unit,
              "spin_unit": spin_unit,
              "spin_repeats": spin_repeats,
              "elapsed_s": round(now - t0, 2),
              "scr_path": str(scr_path),
              "stdout_tail": so_s[-1500:],
              "stderr_tail": se_s[-800:],
              "error": (
                  "accoreconsole.exe entered a repeating output spin"
                  f" ({spin_unit!r} repeated {spin_repeats}+ times across"
                  " consecutive polls with zero DXF output progress); aborted"
                  " fast instead of waiting for full timeout."
              ),
              "remediation": (
                  "Inspect `stdout_tail` / `stderr_tail`; ensure the AutoCAD"
                  " .scr script supplies every expected prompt argument/blank"
                  " line and ends cleanly with `QUIT` / `Y`."
              ),
          }
          break
      time.sleep(min(0.05, poll_interval_s, max(0.005, deadline - now)))
  finally:
    if proc.poll() is None:
      daemon_http_core.kill_pid_tree(int(getattr(proc, "pid", 0) or 0))
      with contextlib.suppress(Exception):
        proc.kill()
      with contextlib.suppress(Exception):
        proc.wait(timeout=2.0)

  if stall_payload is not None:
    return -1, "", "", stall_payload
  stdout_txt, stderr_txt = _collect_streams(join_timeout=2.0)
  if timed_out:
    return (
        -1,
        stdout_txt,
        stderr_txt,
        {
            "status": "error",
            "ok": False,
            "error_code": "timeout",
            "error": (
                f"accoreconsole.exe timed out after {timeout_s:.1f}s running"
                f" {scr_path}."
            ),
            "scr_path": str(scr_path),
            "stdout_tail": stdout_txt[-1200:],
        },
    )
  return int(proc.returncode or 0), stdout_txt, stderr_txt, None


def _check_destructive_python_ast(tree: ast.AST) -> str:
  """Inspects a parsed Python AST for destructive live-session termination."""
  for node in ast.walk(tree):
    if isinstance(node, ast.Attribute):
      if node.attr.lower() in _BLOCKED_COM_ATTRS:
        return f"Calling `.{node.attr}` on a live Autodesk session is blocked."
      if (
          isinstance(node.value, ast.Name)
          and node.value.id == "os"
          and node.attr.lower() in _BLOCKED_OS_ATTRS
      ):
        return (
            f"Invoking `os.{node.attr}` on a live Autodesk session is blocked."
        )
      if isinstance(node.value, ast.Name) and node.value.id == "subprocess":
        return (
            "Invoking `subprocess` while editing a live Autodesk session is"
            " blocked."
        )
    elif isinstance(node, ast.Import):
      for alias in node.names:
        if alias.name == "subprocess" or alias.name.startswith("subprocess."):
          return (
              "Importing `subprocess` while editing a live Autodesk session is"
              " blocked."
          )
    elif isinstance(node, ast.ImportFrom):
      if (node.module or "").split(".")[0] == "subprocess":
        return (
            "Importing from `subprocess` while editing a live Autodesk session"
            " is blocked."
        )
      if (node.module or "") == "os":
        for alias in node.names:
          if alias.name.lower() in _BLOCKED_OS_ATTRS:
            return (
                f"Importing `os.{alias.name}` while editing a live Autodesk"
                " session is blocked."
            )
    elif isinstance(node, ast.Call):
      if (
          isinstance(node.func, ast.Name)
          and node.func.id == "getattr"
          and len(node.args) >= 2
          and isinstance(node.args[1], ast.Constant)
          and isinstance(node.args[1].value, str)
          and node.args[1].value.lower()
          in (_BLOCKED_COM_ATTRS | _BLOCKED_OS_ATTRS)
      ):
        return (
            f"Dynamic destructive lookup `getattr(..., {node.args[1].value!r})`"
            " is blocked on a live Autodesk session."
        )
    elif isinstance(node, ast.Constant) and isinstance(node.value, str):
      low_val = node.value.lower()
      if "taskkill" in low_val or "stop-process" in low_val:
        return (
            "Invoking process-termination commands on a live Autodesk session"
            " is blocked."
        )
  return ""


def preflight_autocad_com_commands(
    script_commands: str,
    *,
    protect_user_session: bool = True,
) -> dict[str, Any] | None:
  """Blocks session-terminating commands sent to a live AutoCAD COM session."""
  if not protect_user_session or not (script_commands or "").strip():
    return None
  match = _AUTOCAD_DESTRUCTIVE_CMD_RE.search(script_commands)
  if match:
    tok = match.group(0).strip()
    return {
        "status": "blocked_user_session_guard",
        "ok": False,
        "error_code": "blocked_user_session_guard",
        "error": (
            f"Live AutoCAD COM command `{tok}` is blocked while"
            " protect_user_session=True."
        ),
        "remediation": (
            "Remove QUIT/EXIT/CLOSEALL commands when driving a live AutoCAD"
            " COM session, or use headless `accoreconsole.exe` batch mode."
        ),
    }
  return None


def preflight_autodesk_python(
    python_code: str,
    *,
    target: str = "fusion_mcp",
    protect_user_session: bool = False,
) -> dict[str, Any] | None:
  """Runs <1 ms local Python AST & safety check before Autodesk RPC."""
  src = python_code or ""
  if not src.strip():
    return None
  is_inventor = target == "inventor"
  filename = "<inventor_com>" if is_inventor else "<fusion_mcp>"
  label = "Autodesk Inventor" if is_inventor else "Autodesk Fusion MCP"
  try:
    tree = ast.parse(src, filename=filename)
    compile(tree, filename, "exec")
  except SyntaxError as exc:
    return {
        "status": "error",
        "ok": False,
        "preflight_lint_failed": True,
        "error_code": "syntax_error",
        "error": (
            f"Python SyntaxError at line {exc.lineno}, col {exc.offset}:"
            f" {exc.msg}"
        ),
        "remediation": (
            f"Fix Python syntax errors before executing against {label}."
        ),
    }
  if protect_user_session:
    ast_reason = _check_destructive_python_ast(tree)
    if ast_reason:
      return {
          "status": "blocked_user_session_guard",
          "ok": False,
          "error_code": "blocked_user_session_guard",
          "error": ast_reason,
          "remediation": (
              "Remove process-termination or `.Quit()` calls when editing "
              "a live user-owned Autodesk session."
          ),
      }
    low = src.lower()
    for token, reason in _DESTRUCTIVE_LIVE_TOKENS:
      if token in low:
        return {
            "status": "blocked_user_session_guard",
            "ok": False,
            "error_code": "blocked_user_session_guard",
            "error": reason,
            "remediation": (
                "Remove process-termination or `.Quit()` calls when editing "
                "a live user-owned Autodesk session."
            ),
        }
  return None


def _resolve_function_call_timeout_seconds(default: int = 3600) -> int:
  """Resolves Antigravity function_call_timeout_seconds from env or default."""
  return daemon_http_core.resolve_function_call_timeout_seconds(default)


def _normalize_optional_timeout(
    raw: Any, minimum_s: float = 5.0
) -> float | None:
  """Parses optional positive timeout_s, returning None for unbounded runs."""
  return daemon_http_core.normalize_optional_timeout(raw, minimum_s=minimum_s)


@dataclasses.dataclass
class _FallbackCustomizationSpec:
  provider_name: str = ""
  tools: Sequence[Callable[..., Any]] = ()
  strict_argument_validation: bool = False
  function_call_timeout_seconds: int = _resolve_function_call_timeout_seconds()


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
  """Disables automatic HTTP redirects to prevent SSRF redirect pivots."""

  def redirect_request(
      self,
      req: urllib.request.Request,
      fp: Any,
      code: int,
      msg: str,
      headers: Any,
      newurl: str,
  ) -> urllib.request.Request | None:
    del req, fp, code, msg, headers, newurl
    return None


_LOOPBACK_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), _NoRedirectHandler()
)
_PUBLIC_OPENER: urllib.request.OpenerDirector | None = (
    connector_engine.build_pinned_opener(redirect_handler=_NoRedirectHandler())
    if connector_engine is not None
    else None
)
_ALLOW_LOOPBACK_HELP_MCP_FOR_TESTING: bool = False
_HELP_MCP_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_HELP_MCP_ALLOWED_DOMAINS: tuple[str, ...] = ("autodesk.com",)
_HELP_MCP_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_HELP_MCP_NAT64_WELL_KNOWN_NET = ipaddress.ip_network("64:ff9b::/96")
_HELP_MCP_NAT64_LOCAL_NET = ipaddress.ip_network("64:ff9b:1::/48")
_HELP_MCP_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def _redact_url_for_display(url: str) -> str:
  """Strips userinfo, query strings, and fragments for safe error/log output."""
  raw = str(url or "").strip()
  if not raw:
    return ""
  try:
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme and parsed.netloc:
      return urllib.parse.urlunsplit(
          (parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], parsed.path, "", "")
      )
  except ValueError:
    pass
  no_q = raw.split("?", 1)[0].split("#", 1)[0]
  if "://" in no_q:
    scheme_part, rest = no_q.split("://", 1)
    host_part, sep, path_part = rest.partition("/")
    return f"{scheme_part}://{host_part.rsplit('@', 1)[-1]}{sep}{path_part}"
  return "<invalid-url>"


def _is_non_public_ip(
    addr: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
  """Returns True when `addr` is private, loopback, link-local, or non-public."""
  unwrapped: ipaddress.IPv4Address | ipaddress.IPv6Address = addr
  if isinstance(unwrapped, ipaddress.IPv6Address):
    if unwrapped in _HELP_MCP_NAT64_WELL_KNOWN_NET:
      unwrapped = ipaddress.IPv4Address(int(unwrapped) & 0xFFFFFFFF)
    elif unwrapped in _HELP_MCP_NAT64_LOCAL_NET:
      return True
    elif unwrapped.ipv4_mapped is not None:
      unwrapped = unwrapped.ipv4_mapped
    elif unwrapped.sixtofour is not None or unwrapped.teredo is not None:
      return True
  if (
      not unwrapped.is_global
      or unwrapped.is_private
      or unwrapped.is_loopback
      or unwrapped.is_link_local
      or unwrapped.is_multicast
      or unwrapped.is_reserved
      or unwrapped.is_unspecified
  ):
    return True
  return (
      isinstance(unwrapped, ipaddress.IPv4Address)
      and unwrapped in _HELP_MCP_CGNAT_NET
  )


def _parse_help_mcp_ip_literal(
    host: str,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
  """Parses standard IPv4/IPv6 or legacy dotted/octal/hex IPv4 literals."""
  cleaned = host.strip().strip("[]").split("%", 1)[0]
  if not cleaned:
    return None
  try:
    return ipaddress.ip_address(cleaned)
  except ValueError:
    pass
  # Also catch legacy inet_aton forms such as 127.1, 0177.0.0.1, 2130706433.
  parts = cleaned.split(".")
  if 1 <= len(parts) <= 4:
    nums: list[int] = []
    for part in parts:
      if not part or part.startswith(("+", "-")):
        return None
      try:
        if part.startswith(("0x", "0X")):
          val = int(part, 16)
        elif len(part) > 1 and part.startswith("0"):
          val = int(part, 8)
        else:
          val = int(part, 10)
      except ValueError:
        return None
      if val < 0:
        return None
      nums.append(val)
    if len(nums) == 1 and nums[0] <= 0xFFFFFFFF:
      return ipaddress.IPv4Address(nums[0])
    if len(nums) == 2 and nums[0] <= 0xFF and nums[1] <= 0xFFFFFF:
      return ipaddress.IPv4Address((nums[0] << 24) | nums[1])
    if (
        len(nums) == 3
        and nums[0] <= 0xFF
        and nums[1] <= 0xFF
        and nums[2] <= 0xFFFF
    ):
      return ipaddress.IPv4Address((nums[0] << 24) | (nums[1] << 16) | nums[2])
    if len(nums) == 4 and all(v <= 0xFF for v in nums):
      return ipaddress.IPv4Address(
          (nums[0] << 24) | (nums[1] << 16) | (nums[2] << 8) | nums[3]
      )
  return None


def _is_allowed_autodesk_help_hostname(hostname: str) -> bool:
  """Returns True strictly for valid ASCII `autodesk.com` or `*.autodesk.com`."""
  if (
      not hostname
      or len(hostname) > 253
      or not hostname.isascii()
      or hostname.startswith(".")
      or hostname.endswith(".")
  ):
    return False
  low = hostname.lower()
  if not all(_HELP_MCP_DNS_LABEL_RE.match(lbl) for lbl in low.split(".")):
    return False
  return any(
      low == dom or low.endswith(f".{dom}") for dom in _HELP_MCP_ALLOWED_DOMAINS
  )


def _prepare_validated_help_mcp_request(
    url: str,
    *,
    body: bytes,
    headers: Mapping[str, str],
) -> tuple[urllib.request.OpenerDirector, urllib.request.Request]:
  """Validates `url` against SSRF/allowlist/userinfo and builds pinned request."""
  safe_url = _redact_url_for_display(url)
  if not url or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in url):
    raise ValueError(f"Unsupported Autodesk Product Help MCP URL: {safe_url!r}")
  parsed = urllib.parse.urlparse(url)
  scheme = (parsed.scheme or "").lower()
  if scheme not in ("http", "https"):
    raise ValueError(f"Unsupported Autodesk Product Help MCP URL: {safe_url!r}")
  if (
      parsed.username is not None
      or parsed.password is not None
      or "@" in (parsed.netloc or "")
  ):
    raise ValueError(
        "Autodesk Product Help MCP URL must not include embedded credentials:"
        f" {safe_url!r}"
    )
  port = parsed.port or (443 if scheme == "https" else 80)
  raw_host = (parsed.hostname or "").strip().lower()
  if not raw_host:
    raise ValueError(f"Unsupported Autodesk Product Help MCP URL: {safe_url!r}")
  if raw_host in _HELP_MCP_LOOPBACK_HOSTS:
    if not _ALLOW_LOOPBACK_HELP_MCP_FOR_TESTING:
      raise ValueError(
          "Loopback Autodesk Product Help MCP URLs are disabled outside tests:"
          f" {safe_url!r}"
      )
    if connector_engine is None or _PUBLIC_OPENER is None:
      raise RuntimeError(
          "connector_engine is required for pinned Autodesk Product Help MCP"
          " requests."
      )
    try:
      lb_infos = socket.getaddrinfo(raw_host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
      raise ValueError(
          f"Failed to resolve loopback Help MCP host {raw_host!r}: {exc}"
      ) from exc
    lb_ips: list[str] = []
    seen_lb: set[str] = set()
    for _, _, _, _, sockaddr in lb_infos:
      ip_str = str(sockaddr[0])
      resolved = _parse_help_mcp_ip_literal(ip_str)
      if resolved is None or not resolved.is_loopback:
        raise ValueError(
            "Blocked loopback Help MCP host resolving to non-loopback IP:"
            f" {raw_host!r} -> {resolved or ip_str}"
        )
      norm_ip = str(resolved)
      if norm_ip not in seen_lb:
        seen_lb.add(norm_ip)
        lb_ips.append(norm_ip)
    if not lb_ips:
      raise ValueError(
          f"Failed to resolve loopback IPs for Help MCP host {raw_host!r}."
      )
    req = connector_engine.make_pinned_request(
        url,
        data=body,
        headers=dict(headers),
        method="POST",
        pinned_ips=lb_ips,
    )
    return _PUBLIC_OPENER, req

  host_no_dot = raw_host.rstrip(".")
  ip_literal = _parse_help_mcp_ip_literal(host_no_dot)
  if ip_literal is not None:
    if _is_non_public_ip(ip_literal):
      raise ValueError(
          f"Blocked non-public Autodesk Product Help MCP host: {raw_host!r}"
      )
    raise ValueError(
        "Autodesk Product Help MCP host must be an allowlisted Autodesk"
        f" domain, not an IP literal: {raw_host!r}"
    )
  if not _is_allowed_autodesk_help_hostname(raw_host):
    raise ValueError(
        f"Blocked non-allowlisted Autodesk Product Help MCP host: {raw_host!r}"
    )
  if scheme != "https":
    raise ValueError(
        "HTTPS is required for non-loopback Autodesk Product Help MCP URLs:"
        f" {safe_url!r}"
    )
  if connector_engine is None or _PUBLIC_OPENER is None:
    raise RuntimeError(
        "connector_engine is required for SSRF-pinned Autodesk Product Help"
        " MCP requests."
    )
  try:
    addr_infos = socket.getaddrinfo(raw_host, port, type=socket.SOCK_STREAM)
  except OSError as exc:
    raise ValueError(
        "Failed to resolve validated public IPs for Autodesk Product Help MCP"
        f" host {raw_host!r}: {exc}"
    ) from exc
  pinned_ips: list[str] = []
  seen_ips: set[str] = set()
  for _, _, _, _, sockaddr in addr_infos:
    ip_str = str(sockaddr[0])
    resolved_ip = _parse_help_mcp_ip_literal(ip_str)
    if resolved_ip is None or _is_non_public_ip(resolved_ip):
      raise ValueError(
          "Blocked Autodesk Product Help MCP host resolving to non-public IP:"
          f" {raw_host!r} -> {resolved_ip or ip_str}"
      )
    norm_ip = str(resolved_ip)
    if norm_ip not in seen_ips:
      seen_ips.add(norm_ip)
      pinned_ips.append(norm_ip)
  if not pinned_ips:
    raise ValueError(
        "Failed to resolve validated public IPs for Autodesk Product Help MCP"
        f" host {raw_host!r}."
    )
  req = connector_engine.make_pinned_request(
      url,
      data=body,
      headers=dict(headers),
      method="POST",
      pinned_ips=pinned_ips,
  )
  return _PUBLIC_OPENER, req


DEFAULT_WORKER_PORTS: tuple[int, ...] = (18816, 18817, 18818, 18819)
DEFAULT_REMOTE_BASE_PORT = 8816
DEFAULT_XBOX_PORTS: tuple[int, ...] = (28816, 28817, 28818, 28819)
DEFAULT_FUSION_MCP_PORT = 27182
DEFAULT_FUSION_BASE_URL = f"http://127.0.0.1:{DEFAULT_FUSION_MCP_PORT}"
AUTODESK_HELP_MCP_URL = (
    "https://developer.api.autodesk.com/knowledge/public/v1/mcp"
)
AUTODESK_OFFICIAL_MCP_DOCS_URL = "https://help.autodesk.com/view/ADSKMCP"
_AUTODESK_HELP_PRODUCT_ALIASES: Mapping[str, str] = {
    "fusion": "FSN",
    "fusion360": "FSN",
    "fusion_360": "FSN",
    "inventor": "INVPROSA",
    "inventor_pro": "INVPROSA",
    "inventor_professional": "INVPROSA",
    "inventor_nastran": "NINCAD",
    "autocad": "ACD",
    "autocad_mac": "ACDMAC",
    "autocad_lt": "ACDLT",
    "autocad_mechanical": "AMECH_PP",
    "autocad_electrical": "ACAD_E",
    "autocad_architecture": "ARCHDESK",
    "civil3d": "CIV3D",
    "civil_3d": "CIV3D",
    "revit": "RVT",
    "revit_lt": "RVTLT",
    "dwg_trueview": "PLC0000037",
    "trueview": "PLC0000037",
    "vault": "VLTM",
    "navisworks": "NAVMAN",
    "navisworks_freedom": "NAVFREE",
    "navisworks_manage": "NAVMAN",
    "navisworks_simulate": "NAVSIM",
    "aps": "A360WS",
}
_FUSION_PRODUCT_CODES = frozenset({"fusion", "fusion360", "fusion_360", "fsn"})
_LOCAL_FUSION_DOCS_TIMEOUT_S = 5.0
MCP_PROTOCOL_VERSION = "2025-03-26"
_MCP_LEGACY_PROTOCOL_VERSION = "2024-11-05"

LOCK_DIR = (
    "/tmp/autodesk_worker_pool_locks"
    if os.name != "nt"
    else os.path.join(tempfile.gettempdir(), "autodesk_worker_pool_locks")
)

# Verified CLH adskflex triad (used strictly in internal corporate mode).
CLH_ADSKFLEX_TRIAD = (
    "27005@license-server.local.example.invalid;"
    "27005@license-server.local.example.invalid;"
    "27005@license-server.local"
)
UNIFIED_ADSKFLEX_LICENSE_FILE = (
    f"27005@127.0.0.1;27005@10.0.2.2;{CLH_ADSKFLEX_TRIAD}"
)
INVENTOR_STEP_TRANSLATOR_CLSID = "{90AF7F40-0C01-11D5-8E83-0010B541CD80}"
INVENTOR_STL_TRANSLATOR_CLSID = "{533E9A98-FC3B-11D4-8E7E-0010B541CD80}"

_GENERIC_GUEST_USERS = frozenset(
    {"", "user", "root", "nobody", "administrator", "system"}
)

_NONBLOCKING_FUSION_UI_PRELUDE = """import adsk.core, adsk.fusion, adsk.cam, json, traceback

def _gemcad_patch_nonblocking_ui():
    try:
        _app = adsk.core.Application.get()
        _ui = _app.userInterface if _app else None
        if _ui and not getattr(_ui, "_gemcad_nonblocking_patched", False):
            def _nonblocking_message_box(text, title="", buttons=0, icon=0):
                print(f"[ui.messageBox] {title}: {text}" if title else f"[ui.messageBox] {text}")
                return getattr(adsk.core.DialogResults, "DialogOK", 0)
            def _nonblocking_input_box(prompt, title="", defaultValue=""):
                print(f"[ui.inputBox] {title}: {prompt}" if title else f"[ui.inputBox] {prompt}")
                return [defaultValue, False]
            def _nonblocking_select_entity(prompt="", filter_str="", *args, **kwargs):
                filt = filter_str or kwargs.get("selectionFilter", "")
                print(f"[ui.selectEntity] {prompt}" + (f" (filter={filt})" if filt else ""))
                return None
            _ui.messageBox = _nonblocking_message_box
            _ui.inputBox = _nonblocking_input_box
            _ui.selectEntity = _nonblocking_select_entity
            _ui._gemcad_nonblocking_patched = True
    except Exception:
        pass
_gemcad_patch_nonblocking_ui()

def _gemcad_unlink_leaked_fusion_stdout():
    try:
        import sys as _sys
        for _attr in ("stdout", "stderr"):
            _w = getattr(_sys, _attr, None)
            if type(_w).__name__ != "_NsSanitizedWriter":
                continue
            _cur = getattr(_w, "_original", None)
            _hops = 0
            while (
                _cur is not None
                and type(_cur).__name__ == "_NsSanitizedWriter"
                and _hops < 4096
            ):
                _cur = getattr(_cur, "_original", None)
                _hops += 1
            if _hops > 0 and _cur is not None:
                _w._original = _cur
    except Exception:
        pass
_gemcad_unlink_leaked_fusion_stdout()
"""

_FUSION_INSPECT_SCRIPT = """import adsk.core, adsk.fusion, json

app = adsk.core.Application.get()
doc = app.activeDocument if app else None
design = adsk.fusion.Design.cast(app.activeProduct) if app else None
if design is None:
  raise RuntimeError('No active Fusion design.')

root = design.rootComponent
# Use a mutable accumulator dict so `_accum_body` works both top-level and
# when wrapped inside `def run(_context: str):`.
_acc = {
    'vol_mm3': 0.0,
    'area_mm2': 0.0,
    'mass_g': 0.0,
    'solid_count': 0,
    'face_count': 0,
    'edge_count': 0,
    'min_x': None,
    'min_y': None,
    'min_z': None,
    'max_x': None,
    'max_y': None,
    'max_z': None,
    'weighted_cog': [0.0, 0.0, 0.0],
    'cog_weight': 0.0,
}
seen_tokens = set()
bodies_summary = []

def _accum_body(body, owner_name):
  tok = getattr(body, 'entityToken', None)
  if tok and tok in seen_tokens:
    return
  if tok:
    seen_tokens.add(tok)
  if not getattr(body, 'isSolid', True):
    return
  _acc['solid_count'] += 1
  b_vol = float(getattr(body, 'volume', 0.0) or 0.0) * 1000.0
  b_area = float(getattr(body, 'area', 0.0) or 0.0) * 100.0
  _acc['vol_mm3'] += b_vol
  _acc['area_mm2'] += b_area
  b_faces = int(body.faces.count) if getattr(body, 'faces', None) else 0
  b_edges = int(body.edges.count) if getattr(body, 'edges', None) else 0
  _acc['face_count'] += b_faces
  _acc['edge_count'] += b_edges
  b_mass = 0.0
  b_mat = ''
  try:
    mat = getattr(body, 'material', None)
    if mat is not None:
      b_mat = str(getattr(mat, 'name', '') or '')
  except Exception:
    pass
  try:
    pp = body.physicalProperties
    if pp:
      b_mass = float(getattr(pp, 'mass', 0.0) or 0.0) * 1000.0
      _acc['mass_g'] += b_mass
      com = getattr(pp, 'centerOfMass', None)
      w = b_mass if b_mass > 0 else b_vol
      if com and w > 0:
        _acc['weighted_cog'][0] += float(com.x) * 10.0 * w
        _acc['weighted_cog'][1] += float(com.y) * 10.0 * w
        _acc['weighted_cog'][2] += float(com.z) * 10.0 * w
        _acc['cog_weight'] += w
  except Exception:
    pass
  b_bbox = {}
  try:
    bb = body.boundingBox
    if bb and bb.minPoint and bb.maxPoint:
      bx0, by0, bz0 = float(bb.minPoint.x) * 10.0, float(bb.minPoint.y) * 10.0, float(bb.minPoint.z) * 10.0
      bx1, by1, bz1 = float(bb.maxPoint.x) * 10.0, float(bb.maxPoint.y) * 10.0, float(bb.maxPoint.z) * 10.0
      b_bbox = {
          'min_x': round(bx0, 3), 'min_y': round(by0, 3), 'min_z': round(bz0, 3),
          'max_x': round(bx1, 3), 'max_y': round(by1, 3), 'max_z': round(bz1, 3),
      }
      _acc['min_x'] = bx0 if _acc['min_x'] is None else min(_acc['min_x'], bx0)
      _acc['min_y'] = by0 if _acc['min_y'] is None else min(_acc['min_y'], by0)
      _acc['min_z'] = bz0 if _acc['min_z'] is None else min(_acc['min_z'], bz0)
      _acc['max_x'] = bx1 if _acc['max_x'] is None else max(_acc['max_x'], bx1)
      _acc['max_y'] = by1 if _acc['max_y'] is None else max(_acc['max_y'], by1)
      _acc['max_z'] = bz1 if _acc['max_z'] is None else max(_acc['max_z'], bz1)
  except Exception:
    pass
  if len(bodies_summary) < 100:
    entry = {
        'name': str(getattr(body, 'name', '') or f"Body_{_acc['solid_count']}"),
        'component': owner_name,
        'volume_mm3': round(b_vol, 3),
        'surface_area_mm2': round(b_area, 3),
        'mass_g': round(b_mass, 3),
        'face_count': b_faces,
        'edge_count': b_edges,
    }
    if b_mat:
      entry['material'] = b_mat
    if b_bbox:
      entry['bbox_mm'] = b_bbox
    bodies_summary.append(entry)

for b in root.bRepBodies:
  _accum_body(b, root.name)

components_summary = []
try:
  for occ in root.allOccurrences:
    occ_name = str(getattr(occ, 'fullPathName', '') or getattr(occ, 'name', ''))
    comp_bodies = 0
    for b in occ.bRepBodies:
      _accum_body(b, occ_name)
      comp_bodies += 1
    if len(components_summary) < 200:
      components_summary.append({
          'name': occ_name,
          'visible': bool(getattr(occ, 'isVisible', True)),
          'body_count': comp_bodies,
      })
except Exception:
  pass

bbox_mm = {}
if _acc['min_x'] is not None and _acc['max_x'] is not None:
  bbox_mm = {
      'min_x': round(_acc['min_x'], 3), 'min_y': round(_acc['min_y'], 3), 'min_z': round(_acc['min_z'], 3),
      'max_x': round(_acc['max_x'], 3), 'max_y': round(_acc['max_y'], 3), 'max_z': round(_acc['max_z'], 3),
      'dx': round(_acc['max_x'] - _acc['min_x'], 3),
      'dy': round(_acc['max_y'] - _acc['min_y'], 3),
      'dz': round(_acc['max_z'] - _acc['min_z'], 3),
  }

cog_mm = (
    [round(c / _acc['cog_weight'], 3) for c in _acc['weighted_cog']]
    if _acc['cog_weight'] > 0
    else None
)

params_flat = {}
param_details = {}
try:
  for p in design.userParameters:
    pname = str(getattr(p, 'name', '') or '')
    if pname:
      params_flat[pname] = str(getattr(p, 'expression', '') or '')
      param_details[pname] = {
          'name': pname,
          'expression': str(getattr(p, 'expression', '') or ''),
          'unit': str(getattr(p, 'unit', '') or ''),
          'value_internal': float(getattr(p, 'value', 0.0) or 0.0),
          'kind': 'user',
      }
except Exception:
  pass

timeline_errors = []
try:
  tl = design.timeline
  for i in range(int(tl.count)):
    item = tl.item(i)
    hs = getattr(item, 'healthState', 0)
    if hs and int(hs) != 0:
      timeline_errors.append({
          'index': i,
          'name': str(getattr(item, 'name', '') or f'Item_{i}'),
          'health_state': int(hs),
          'error_message': str(getattr(item, 'errorOrWarningMessage', '') or ''),
      })
except Exception:
  pass

print(json.dumps({
    'document_name': doc.name if doc else '',
    'doc_type': 'assembly' if components_summary else 'part',
    'default_units': design.unitsManager.defaultLengthUnits if design.unitsManager else 'mm',
    'solid_count': _acc['solid_count'],
    'volume_mm3': round(_acc['vol_mm3'], 3),
    'surface_area_mm2': round(_acc['area_mm2'], 3),
    'area_mm2': round(_acc['area_mm2'], 3),
    'mass_g': round(_acc['mass_g'], 3),
    'face_count': _acc['face_count'],
    'edge_count': _acc['edge_count'],
    'bounding_box_mm': bbox_mm,
    'center_of_mass_mm': cog_mm,
    'bodies': bodies_summary,
    'components': components_summary,
    'parameters': params_flat,
    'parameter_details': param_details,
    'timeline_errors': timeline_errors,
}))
"""


def resolve_caller_ldap(explicit_user: str | None = None) -> str:
  """Resolves the username of whoever is running the session."""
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
      generic_users=_GENERIC_GUEST_USERS,
      strip_corpagent_prefix=False,
      max_len=20,
  )


def ensure_fusion_run_entrypoint(code: str) -> str:
  """Wraps a Fusion Python script in `def run(_context: str):` with UI guards."""
  future_lines: list[str] = []
  body_lines: list[str] = []
  for line in code.splitlines():
    if line.lstrip().startswith("from __future__ import "):
      future_lines.append(line.lstrip())
    else:
      body_lines.append(line)
  header = ("\n".join(future_lines) + "\n\n") if future_lines else ""
  body_text = "\n".join(body_lines)
  trimmed = body_text.strip()
  for line in body_lines:
    if line.startswith("def run("):
      return header + _NONBLOCKING_FUSION_UI_PRELUDE + "\n" + body_text + "\n"
  lines = [
      header + _NONBLOCKING_FUSION_UI_PRELUDE,
      "",
      "def run(_context: str):",
  ]
  if not trimmed:
    lines.append("    pass")
  else:
    for line in body_lines:
      lines.append("    " + line)
  return "\n".join(lines) + "\n"


def _fusion_options_roots(home_dir: str = "") -> list[pathlib.Path]:
  """Returns candidate Autodesk Neutron Platform Options parent directories."""
  base_home = (
      pathlib.Path(home_dir).expanduser()
      if home_dir.strip()
      else pathlib.Path.home()
  )
  roots: list[pathlib.Path] = []
  appdata = os.environ.get("APPDATA", "").strip()
  if appdata:
    roots.append(
        pathlib.Path(appdata) / "Autodesk" / "Neutron Platform" / "Options"
    )
  roots.extend([
      base_home
      / "AppData"
      / "Roaming"
      / "Autodesk"
      / "Neutron Platform"
      / "Options",
      base_home
      / "Library"
      / "Application Support"
      / "Autodesk"
      / "Neutron Platform"
      / "Options",
      base_home
      / "Library"
      / "Containers"
      / "com.autodesk.mas.fusion360"
      / "Data"
      / "Library"
      / "Application Support"
      / "Autodesk"
      / "Neutron Platform"
      / "Options",
  ])
  deduped: list[pathlib.Path] = []
  seen: set[str] = set()
  for root in roots:
    key = str(root)
    if key not in seen:
      seen.add(key)
      deduped.append(root)
  return deduped


def candidate_fusion_options_xml_paths(
    home_dir: str = "",
) -> list[pathlib.Path]:
  """Returns candidate `NMachineSpecificOptions.xml` paths (Win & macOS).

  Includes per-user hash subdirectories
  (`Options/*/NMachineSpecificOptions.xml`) before root-level fallbacks so
  Fusion's actual user profile XML is updated.

  Args:
    home_dir: Optional user home directory override (defaults to current user).

  Returns:
    Deduplicated candidate paths to `NMachineSpecificOptions.xml`.
  """
  paths: list[pathlib.Path] = []
  seen: set[str] = set()
  for opt_root in _fusion_options_roots(home_dir):
    if opt_root.is_dir():
      with contextlib.suppress(OSError):
        for sub in sorted(opt_root.iterdir()):
          if sub.is_dir():
            cand = sub / "NMachineSpecificOptions.xml"
            if cand.is_file() or sub.name:
              c_str = str(cand)
              if c_str not in seen:
                seen.add(c_str)
                paths.append(cand)
    direct = opt_root / "NMachineSpecificOptions.xml"
    d_str = str(direct)
    if d_str not in seen:
      seen.add(d_str)
      paths.append(direct)
  return paths


def _decode_options_xml_bytes(raw: bytes) -> tuple[str, str]:
  """Decodes UTF-16 (LE/BE with or without BOM) or UTF-8 Options XML."""
  if len(raw) >= 2:
    if (raw[0] == 0xFF and raw[1] == 0xFE) or (
        raw[0] == 0xFE and raw[1] == 0xFF
    ):
      return raw.decode("utf-16"), "utf-16"
    if raw[0] == 0x3C and raw[1] == 0x00:
      return raw.decode("utf-16-le"), "utf-16"
    if raw[0] == 0x00 and raw[1] == 0x3C:
      return raw.decode("utf-16-be"), "utf-16"
  try:
    txt = raw.decode("utf-8")
    if "<" in txt:
      return txt, "utf-8"
  except UnicodeDecodeError:
    pass
  return raw.decode("utf-16", errors="replace"), "utf-16"


def discover_local_fusion_mcp_port(home_dir: str = "") -> int:
  """Discovers configured Fusion local MCP port from Options XML, else 27182."""
  for cand in candidate_fusion_options_xml_paths(home_dir):
    if not cand.is_file():
      continue
    try:
      txt, _ = _decode_options_xml_bytes(cand.read_bytes())
      match = re.search(r"MCPServerPort[^>]*Value=[\"'](\d+)[\"']", txt)
      if match:
        port = int(match.group(1))
        if 1024 <= port <= 65535:
          return port
    except (OSError, ValueError):
      continue
  return DEFAULT_FUSION_MCP_PORT


def configure_fusion_mcp_options_xml(
    options_file_path: str | pathlib.Path,
    *,
    enabled: bool = True,
) -> dict[str, Any]:
  """Sets `<MCPServerEnabled Value="1"/>` in Fusion's Options XML."""
  target = pathlib.Path(options_file_path).expanduser()
  val_str = "1" if enabled else "0"
  write_encoding = "utf-16"
  root: ET.Element | None = None

  if target.is_file():
    try:
      raw_bytes = target.read_bytes()
      decoded_str, write_encoding = _decode_options_xml_bytes(raw_bytes)
      normalized = re.sub(
          r'encoding=["\']UTF-16["\']',
          'encoding="UTF-8"',
          decoded_str,
          flags=re.IGNORECASE,
      )
      parsed_root = ET.fromstring(normalized)
      if parsed_root.tag == "OptionGroups":
        root = parsed_root
    except (OSError, ET.ParseError):
      root = None

  if root is None:
    root = ET.Element("OptionGroups")

  gen_group = root.find("GeneralOptionGroup")
  if gen_group is None:
    gen_group = ET.SubElement(
        root,
        "GeneralOptionGroup",
        {
            "SchemaVersion": "2",
            "ToolTip": "General options",
            "UserName": "General options",
        },
    )

  mcp_elem = gen_group.find("MCPServerEnabled")
  if mcp_elem is None:
    mcp_elem = ET.SubElement(
        gen_group,
        "MCPServerEnabled",
        {
            "ToolTip": (
                "Enables external AI tools to access your Fusion session"
                " via MCP"
            ),
            "UserName": "Fusion MCP Server\n(runs locally on this device)",
            "Value": val_str,
        },
    )
  else:
    mcp_elem.set("Value", val_str)

  with contextlib.suppress(AttributeError):
    ET.indent(root, space="  ")
  body_xml = ET.tostring(root, encoding="unicode")
  enc_header = "UTF-16" if write_encoding == "utf-16" else "UTF-8"
  full_xml = (
      f'<?xml version="1.0" encoding="{enc_header}" standalone="no" ?>\n'
      f"{body_xml}\n"
  )
  try:
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(full_xml.encode(write_encoding))
    return {
        "status": "ok",
        "options_file": str(target),
        "mcp_server_enabled": enabled,
        "encoding": write_encoding,
    }
  except OSError as exc:
    return {
        "status": "error",
        "options_file": str(target),
        "error": str(exc),
    }


def _extract_json_rpc_payload(raw: bytes) -> bytes:
  """Extracts the JSON-RPC object from JSON, SSE `data:`, or chunked output."""
  trimmed = raw.strip()
  if not trimmed:
    return trimmed
  if b"data:" in trimmed:
    current_lines: list[bytes] = []
    last_event = b""
    for raw_line in trimmed.splitlines():
      line = raw_line.strip()
      if not line:
        cand = b"\n".join(current_lines).strip()
        if cand.startswith(b"{"):
          last_event = cand
        current_lines.clear()
        continue
      if line.startswith(b"data:"):
        current_lines.append(line[5:].strip())
    cand = b"\n".join(current_lines).strip()
    if cand.startswith(b"{"):
      last_event = cand
    if last_event:
      return last_event
  first_brace = trimmed.find(b"{")
  last_brace = trimmed.rfind(b"}")
  if 0 <= first_brace < last_brace:
    return trimmed[first_brace : last_brace + 1]
  return trimmed


_FUSION_HANDSHAKE_TIMEOUT_S = 8.0
_FUSION_NOTIFY_TIMEOUT_S = 4.0
_FUSION_LIST_TOOLS_TIMEOUT_S = 6.0
_FUSION_WEDGED_PROBE_TIMEOUT_S = 3.0
_FUSION_LOOPBACK_CONNECT_TIMEOUT_S = 1.5


def _remaining_deadline_budget(
    deadline: float | None,
    cap_s: float | None = None,
    fallback_s: float | None = None,
) -> float | None:
  """Returns remaining seconds before `deadline`, optionally capped at `cap_s`.

  Args:
    deadline: Monotonic deadline timestamp in seconds, or `None` for an
      unbounded call without a shared deadline.
    cap_s: Optional upper bound in seconds for this sub-operation, or `None` to
      use the full remaining budget.
    fallback_s: Timeout in seconds returned when both `deadline` and `cap_s` are
      `None`, or `None` to leave the call unbounded.

  Returns:
    Remaining budget in seconds (capped at `cap_s` when provided), or `None`
    only when `deadline`, `cap_s`, and `fallback_s` are all `None`.

  Raises:
    TimeoutError: If `deadline` is set and <= 0.0s remains.
  """
  if deadline is None:
    return cap_s if cap_s is not None else fallback_s
  rem = deadline - time.monotonic()
  if rem <= 0.0:
    raise TimeoutError("Fusion MCP call exceeded its timeout budget.")
  return min(rem, cap_s) if cap_s is not None else rem


class FusionMCPFastFailTimeoutError(TimeoutError):
  """Raised when a wedged-session pre-flight liveness probe times out."""

  fast_failed: bool = True


class FusionMCPClient:
  """Streamable HTTP MCP client for Autodesk Fusion's local MCP server.

  Supports dynamic `tools/list` schema negotiation, `Mcp-Session-Id` reuse with
  automatic re-handshake on expiry, and raw HTTP/1.0 TCP fallback for Fusion's
  `NsMCP10` C++ `httplib::Server` malformed `Transfer-Encoding: chunked` issue.
  """

  def __init__(
      self,
      base_url: str = "",
      timeout_s: float | None = None,
  ) -> None:
    raw_url = (
        base_url.strip()
        or os.environ.get("GEMCAD_FUSION_URL", "").strip()
        or os.environ.get("JANUS_FUSION_URL", "").strip()
        or f"http://127.0.0.1:{discover_local_fusion_mcp_port()}"
    )
    cleaned = raw_url.rstrip("/")
    if cleaned.endswith("/mcp"):
      cleaned = cleaned[:-4]
    self.base_url = cleaned or DEFAULT_FUSION_BASE_URL
    self.timeout_s = _normalize_optional_timeout(timeout_s)
    self._state_lock = threading.RLock()
    self._next_id = 0
    self._use_raw_tcp = False
    self._session_id: str = ""
    self._initialized_url: str = ""
    self._discovered_tools: dict[str, dict[str, Any]] | None = None
    self._last_ok_monotonic: float = 0.0
    self._wedged_since: float = 0.0
    self._deadline_tls = threading.local()

  def _resolve_public_timeout(self, timeout_s: float | None) -> float | None:
    """Normalizes public `timeout_s`, falling back to `self.timeout_s` if <= 0."""
    if timeout_s is None:
      return self.timeout_s
    norm = _normalize_optional_timeout(timeout_s, minimum_s=0.05)
    return norm if norm is not None else self.timeout_s

  def _compute_hop_deadline(
      self, timeout_s: float | None
  ) -> tuple[float | None, float | None]:
    """Propagates an active deadline without re-inflating sub-50ms budgets."""
    active: float | None = getattr(self._deadline_tls, "deadline", None)
    if active is not None:
      rem = _remaining_deadline_budget(active, None, None)
      if rem is not None and timeout_s is not None and timeout_s > 0.0:
        hop_t = min(rem, float(timeout_s))
      else:
        hop_t = rem
      if hop_t is None:
        return active, None
      return min(active, time.monotonic() + hop_t), hop_t
    eff_t = self._resolve_public_timeout(timeout_s)
    deadline = (time.monotonic() + eff_t) if eff_t is not None else None
    return deadline, eff_t

  @contextlib.contextmanager
  def _push_deadline(self, deadline: float | None) -> Iterator[float | None]:
    """Scopes an active monotonic deadline across internal client hops."""
    prev: float | None = getattr(self._deadline_tls, "deadline", None)
    if prev is not None and deadline is not None:
      eff: float | None = min(prev, deadline)
    elif deadline is not None:
      eff = deadline
    else:
      eff = prev
    self._deadline_tls.deadline = eff
    try:
      yield eff
    finally:
      self._deadline_tls.deadline = prev

  @property
  def is_wedged(self) -> bool:
    """Returns True when the most recent Fusion MCP RPC timed out."""
    with self._state_lock:
      return self._wedged_since > 0.0

  @property
  def wedged_for_s(self) -> float:
    """Seconds elapsed since the Fusion MCP client entered wedged state."""
    with self._state_lock:
      wedged_since = self._wedged_since
    if wedged_since <= 0.0:
      return 0.0
    return round(max(0.0, time.monotonic() - wedged_since), 1)

  def reset_session(self, *, clear_wedged: bool = True) -> None:
    """Clears cached MCP session and discovered tool metadata."""
    with self._state_lock:
      self._session_id = ""
      self._initialized_url = ""
      self._discovered_tools = None
      self._last_ok_monotonic = 0.0
      if clear_wedged:
        self._wedged_since = 0.0

  def is_session_hot(self, *, max_age_s: float = 5.0) -> bool:
    """Returns True if an initialized MCP session succeeded recently."""
    mcp_url = f"{self.base_url}/mcp"
    with self._state_lock:
      return bool(
          self._session_id
          and self._initialized_url == mcp_url
          and self._last_ok_monotonic > 0.0
          and (time.monotonic() - self._last_ok_monotonic) <= max_age_s
      )

  def probe_http(self, *, timeout_s: float = 1.0) -> bool:
    """Verifies an actual HTTP server responds on `self.base_url`.

    Unlike a raw TCP connect (which falsely succeeds on idle SSH `-L 27182`
    tunnels whose remote Windows port is closed and immediately sends EOF),
    this sends a minimal HTTP/1.0 request and requires an `HTTP/` status line.

    Args:
      timeout_s: Connect and read timeout in seconds.

    Returns:
      True iff an HTTP server replied with an `HTTP/` response prefix.
    """
    parsed = urllib.parse.urlparse(self.base_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or DEFAULT_FUSION_MCP_PORT
    req = (
        f"GET /mcp HTTP/1.0\r\nHost: {host}:{port}\r\nConnection: close\r\n\r\n"
    ).encode("ascii")
    try:
      with socket.create_connection((host, port), timeout=timeout_s) as sock:
        sock.settimeout(timeout_s)
        sock.sendall(req)
        head = sock.recv(16)
      return head.startswith(b"HTTP/")
    except OSError:
      return False

  def _alloc_id(self) -> int:
    with self._state_lock:
      self._next_id += 1
      return self._next_id

  def _raw_tcp_post(
      self,
      mcp_url: str,
      session_id: str,
      body_bytes: bytes,
      *,
      timeout_s: float | None = None,
  ) -> tuple[bytes, str, int]:
    """Raw HTTP/1.0 TCP POST bypassing `urllib`/`http.client` framing errors."""
    eff_t = timeout_s if timeout_s is not None else self.timeout_s
    parsed = urllib.parse.urlparse(mcp_url)
    host_port = parsed.netloc or f"127.0.0.1:{DEFAULT_FUSION_MCP_PORT}"
    if ":" in host_port:
      host, port_s = host_port.rsplit(":", 1)
      port = int(port_s)
    else:
      host, port = host_port, 80
    req_path = parsed.path or "/mcp"
    headers = [
        f"POST {req_path} HTTP/1.0",
        f"Host: {host_port}",
        "Content-Type: application/json",
        "Accept: application/json, text/event-stream",
    ]
    if session_id:
      headers.append(f"Mcp-Session-Id: {session_id}")
    headers.append(f"Content-Length: {len(body_bytes)}")
    headers.append("Connection: close")
    header_bytes = ("\r\n".join(headers) + "\r\n\r\n").encode("utf-8")

    is_loopback = host.strip("[]").lower() in ("127.0.0.1", "localhost", "::1")
    connect_cap = _FUSION_LOOPBACK_CONNECT_TIMEOUT_S if is_loopback else 5.0
    connect_t = connect_cap if eff_t is None else min(connect_cap, float(eff_t))
    deadline = (time.monotonic() + float(eff_t)) if eff_t is not None else None
    try:
      with socket.create_connection((host, port), timeout=connect_t) as sock:
        if deadline is not None:
          rem = deadline - time.monotonic()
          if rem <= 0.0:
            raise TimeoutError("deadline elapsed before request write")
          sock.settimeout(rem)
        else:
          sock.settimeout(None)
        sock.sendall(header_bytes + body_bytes)
        chunks: list[bytes] = []
        while True:
          if deadline is not None:
            rem = deadline - time.monotonic()
            if rem <= 0.0:
              raise TimeoutError("deadline elapsed while reading response")
            sock.settimeout(rem)
          buf = sock.recv(65536)
          if not buf:
            break
          chunks.append(buf)
    except TimeoutError as t_err:
      raise TimeoutError(
          f"Fusion MCP call timed out after {eff_t}s: {t_err}"
      ) from t_err
    raw_resp = b"".join(chunks)
    sep = b"\r\n\r\n"
    idx = raw_resp.find(sep)
    if idx < 0:
      sep = b"\n\n"
      idx = raw_resp.find(sep)
    if idx < 0:
      return raw_resp, "", 200
    hdr_text = raw_resp[:idx].decode("latin-1", errors="replace")
    body_section = raw_resp[idx + len(sep) :]
    status_code = 200
    resp_session_id = ""
    for line_idx, raw_line in enumerate(hdr_text.splitlines()):
      line = raw_line.strip()
      if line_idx == 0 and line.startswith("HTTP/"):
        parts = line.split()
        if len(parts) >= 2 and parts[1].isdigit():
          status_code = int(parts[1])
      elif ":" in line:
        k, v = line.split(":", 1)
        if k.strip().lower() == "mcp-session-id":
          resp_session_id = v.strip()
    return body_section, resp_session_id, status_code

  def _send_json_rpc(
      self,
      mcp_url: str,
      session_id: str,
      payload: Mapping[str, Any],
      *,
      expect_response: bool = True,
      timeout_s: float | None = None,
  ) -> tuple[dict[str, Any] | None, str]:
    active_deadline: float | None = getattr(
        self._deadline_tls, "deadline", None
    )
    if active_deadline is not None:
      rem = _remaining_deadline_budget(active_deadline, None, None)
      if rem is not None and timeout_s is not None and timeout_s > 0.0:
        eff_timeout_s: float | None = min(rem, float(timeout_s))
      else:
        eff_timeout_s = rem
    else:
      eff_timeout_s = self._resolve_public_timeout(timeout_s)
    body_bytes = json.dumps(payload).encode("utf-8")
    raw_body = b""
    resp_session_id = ""
    status_code = 200

    t_start = time.monotonic()
    try:
      if self._use_raw_tcp:
        raw_body, resp_session_id, status_code = self._raw_tcp_post(
            mcp_url, session_id, body_bytes, timeout_s=eff_timeout_s
        )
      else:
        req = urllib.request.Request(
            mcp_url,
            data=body_bytes,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                **({"Mcp-Session-Id": session_id} if session_id else {}),
            },
        )
        try:
          with _LOOPBACK_OPENER.open(req, timeout=eff_timeout_s) as resp:
            raw_body = resp.read()
            resp_session_id = resp.headers.get("Mcp-Session-Id", "") or ""
            status_code = int(resp.status)
        except TimeoutError as t_err:
          raise TimeoutError(
              f"Fusion MCP call timed out after {eff_timeout_s}s: {t_err}"
          ) from t_err
        except urllib.error.HTTPError as http_err:
          # Outside a wedged recovery probe, an HTTP reply (e.g. expired
          # session 400/404) shows the server is responsive; inside a probe we
          # keep `_wedged_since` intact until re-initialization completes.
          if not getattr(self._deadline_tls, "in_wedged_probe", False):
            with self._state_lock:
              self._wedged_since = 0.0
          err_body = http_err.read().decode("utf-8", "replace").strip()
          raise RuntimeError(
              f"Fusion MCP server returned HTTP {http_err.code}: {err_body}"
          ) from http_err
        except urllib.error.URLError as url_err:
          if isinstance(getattr(url_err, "reason", None), TimeoutError):
            raise TimeoutError(
                f"Fusion MCP call timed out after {eff_timeout_s}s: {url_err}"
            ) from url_err
          raise RuntimeError(
              f"Could not reach Autodesk Fusion MCP server at {self.base_url}. "
              "Enable Preferences > General > API > Fusion MCP Server (or set "
              "<MCPServerEnabled Value='1'/> in NMachineSpecificOptions.xml): "
              f"{url_err}"
          ) from url_err
        # Broad catch required because urllib/http.client can raise diverse
        # framing errors (IncompleteRead, BadStatusLine, RemoteDisconnected,
        # ValueError) against Fusion's NsMCP10 C++ server when Transfer-Encoding
        # chunked headers wrap unchunked JSON.
        except Exception as raw_exc:  # pylint: disable=broad-exception-caught
          self._use_raw_tcp = True
          rem_t: float | None = None
          if eff_timeout_s is not None:
            rem_t = eff_timeout_s - (time.monotonic() - t_start)
            if rem_t <= 0.0:
              raise TimeoutError(
                  f"Fusion MCP call timed out after {eff_timeout_s}s before"
                  " raw TCP fallback."
              ) from raw_exc
          raw_body, resp_session_id, status_code = self._raw_tcp_post(
              mcp_url, session_id, body_bytes, timeout_s=rem_t
          )
    except TimeoutError:
      with self._state_lock:
        if self._wedged_since <= 0.0:
          self._wedged_since = time.monotonic()
      raise

    if status_code < 400 or not getattr(
        self._deadline_tls, "in_wedged_probe", False
    ):
      with self._state_lock:
        self._wedged_since = 0.0
    eff_session_id = resp_session_id or session_id
    if status_code >= 400:
      raise RuntimeError(
          f"Fusion MCP server returned HTTP {status_code}: "
          f"{raw_body.decode('utf-8', 'replace').strip()}"
      )
    if not expect_response or not raw_body.strip():
      return None, eff_session_id

    extracted = _extract_json_rpc_payload(raw_body)
    parsed = json.loads(extracted.decode("utf-8", "replace"))
    return (parsed if isinstance(parsed, dict) else None), eff_session_id

  def _ensure_initialized(
      self, *, force: bool = False, timeout_s: float | None = None
  ) -> str:
    """Initializes the Fusion MCP HTTP session and negotiates tool schemas."""
    mcp_url = f"{self.base_url}/mcp"
    with self._state_lock:
      if not force and self._initialized_url == mcp_url:
        return self._session_id

    hop_deadline, _ = self._compute_hop_deadline(timeout_s)
    last_err: Exception | None = None
    with self._push_deadline(hop_deadline) as deadline:
      for proto_ver in (MCP_PROTOCOL_VERSION, _MCP_LEGACY_PROTOCOL_VERSION):
        init_req = {
            "jsonrpc": "2.0",
            "id": self._alloc_id(),
            "method": "initialize",
            "params": {
                "protocolVersion": proto_ver,
                "capabilities": {},
                "clientInfo": {
                    "name": "gemcad-autodesk-adapter",
                    "version": "2.0.0",
                },
            },
        }
        init_t = _remaining_deadline_budget(
            deadline, _FUSION_HANDSHAKE_TIMEOUT_S, _FUSION_HANDSHAKE_TIMEOUT_S
        )
        try:
          init_resp, session_id = self._send_json_rpc(
              mcp_url, "", init_req, expect_response=True, timeout_s=init_t
          )
        except RuntimeError as exc:
          last_err = exc
          if (
              proto_ver == MCP_PROTOCOL_VERSION
              and "protocol" in str(exc).lower()
          ):
            continue
          raise
        if init_resp and init_resp.get("error"):
          err_obj = init_resp["error"]
          msg = str(err_obj.get("message") or "")
          if proto_ver == MCP_PROTOCOL_VERSION and "protocol" in msg.lower():
            last_err = RuntimeError(msg)
            continue
          raise RuntimeError(
              f"Fusion MCP initialize error ({err_obj.get('code')}): {msg}"
          )
        notify_req = {
            "jsonrpc": "2.0",
            "method": "notifications/initialized",
        }
        notify_t = _remaining_deadline_budget(
            deadline, _FUSION_NOTIFY_TIMEOUT_S, _FUSION_NOTIFY_TIMEOUT_S
        )
        with contextlib.suppress(RuntimeError):
          self._send_json_rpc(
              mcp_url,
              session_id,
              notify_req,
              expect_response=False,
              timeout_s=notify_t,
          )
        with self._state_lock:
          self._session_id = session_id
          self._initialized_url = mcp_url
        return session_id

    raise last_err or RuntimeError("Fusion MCP initialize failed.")

  def _probe_wedged_recovery(self, *, deadline: float | None = None) -> None:
    """Fast-fails in <=3s when a prior RPC timed out and Fusion is still hung."""
    with self._state_lock:
      prev_wedged = self._wedged_since
      initialized_url = self._initialized_url
    if prev_wedged <= 0.0:
      return
    probe_t = _remaining_deadline_budget(
        deadline,
        _FUSION_WEDGED_PROBE_TIMEOUT_S,
        _FUSION_WEDGED_PROBE_TIMEOUT_S,
    )
    raw_probe_deadline = (
        (time.monotonic() + probe_t) if probe_t is not None else deadline
    )
    mcp_url = f"{self.base_url}/mcp"
    prev_in_probe = bool(getattr(self._deadline_tls, "in_wedged_probe", False))
    self._deadline_tls.in_wedged_probe = True
    try:
      with self._push_deadline(raw_probe_deadline) as probe_deadline:
        if initialized_url == mcp_url:
          try:
            self.list_tools(force_refresh=True, timeout_s=probe_t)
          except RuntimeError as exc:
            msg_l = str(exc).lower()
            if "http 400" in msg_l or "http 404" in msg_l or "session" in msg_l:
              self.reset_session(clear_wedged=False)
              rem_probe_t = _remaining_deadline_budget(
                  probe_deadline,
                  _FUSION_WEDGED_PROBE_TIMEOUT_S,
                  _FUSION_WEDGED_PROBE_TIMEOUT_S,
              )
              self._ensure_initialized(force=True, timeout_s=rem_probe_t)
            else:
              raise
        else:
          self._ensure_initialized(force=True, timeout_s=probe_t)
    except TimeoutError as t_err:
      with self._state_lock:
        if self._wedged_since <= 0.0:
          self._wedged_since = prev_wedged
        wedged_s = self.wedged_for_s
      raise FusionMCPFastFailTimeoutError(
          "Fusion MCP server is still unresponsive after a prior timeout"
          f" ({wedged_s:.1f}s ago); fast-failed liveness probe after"
          f" {probe_t:.1f}s."
      ) from t_err
    finally:
      self._deadline_tls.in_wedged_probe = prev_in_probe
    with self._state_lock:
      self._wedged_since = 0.0

  def list_tools(
      self, *, force_refresh: bool = False, timeout_s: float | None = None
  ) -> dict[str, dict[str, Any]]:
    """Queries `tools/list` on the Fusion MCP server and caches tool schemas."""
    with self._state_lock:
      if not force_refresh and self._discovered_tools is not None:
        return dict(self._discovered_tools)
    hop_deadline, eff_t = self._compute_hop_deadline(timeout_s)
    mcp_url = f"{self.base_url}/mcp"
    with self._push_deadline(hop_deadline) as deadline:
      session_id = self._ensure_initialized(
          timeout_s=_remaining_deadline_budget(
              deadline, _FUSION_HANDSHAKE_TIMEOUT_S, _FUSION_HANDSHAKE_TIMEOUT_S
          )
      )
      req = {
          "jsonrpc": "2.0",
          "id": self._alloc_id(),
          "method": "tools/list",
          "params": {},
      }
      resp, new_sid = self._send_json_rpc(
          mcp_url,
          session_id,
          req,
          expect_response=True,
          timeout_s=_remaining_deadline_budget(deadline, None, eff_t),
      )
    tools_map: dict[str, dict[str, Any]] = {}
    if resp and isinstance(resp.get("result"), Mapping):
      for item in resp["result"].get("tools") or ():
        if isinstance(item, Mapping) and item.get("name"):
          tools_map[str(item["name"])] = dict(item)
    with self._state_lock:
      if new_sid:
        self._session_id = new_sid
      self._discovered_tools = tools_map
    return dict(tools_map)

  def call_tool(
      self,
      tool_name: str,
      arguments: Mapping[str, Any] | None = None,
      *,
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Invokes `tool_name` on Fusion MCP with automatic session re-handshake."""
    hop_deadline, eff_t = self._compute_hop_deadline(timeout_s)
    with self._push_deadline(hop_deadline) as deadline:
      self._probe_wedged_recovery(deadline=deadline)
      mcp_url = f"{self.base_url}/mcp"
      for attempt in range(2):
        session_id = self._ensure_initialized(
            force=(attempt > 0),
            timeout_s=_remaining_deadline_budget(
                deadline,
                _FUSION_HANDSHAKE_TIMEOUT_S,
                _FUSION_HANDSHAKE_TIMEOUT_S,
            ),
        )
        call_req = {
            "jsonrpc": "2.0",
            "id": self._alloc_id(),
            "method": "tools/call",
            "params": {
                "name": tool_name,
                "arguments": dict(arguments or {}),
            },
        }
        try:
          call_resp, new_sid = self._send_json_rpc(
              mcp_url,
              session_id,
              call_req,
              expect_response=True,
              timeout_s=_remaining_deadline_budget(deadline, None, eff_t),
          )
          if new_sid:
            with self._state_lock:
              self._session_id = new_sid
        except RuntimeError as exc:
          if attempt == 0 and (
              "HTTP 400" in str(exc)
              or "HTTP 404" in str(exc)
              or "session" in str(exc).lower()
          ):
            self.reset_session(clear_wedged=False)
            continue
          raise
        if not call_resp:
          raise RuntimeError(
              f"Empty response from Fusion MCP server for tool {tool_name!r}"
          )
        if call_resp.get("error"):
          err_obj = call_resp["error"]
          msg = str(err_obj.get("message") or "")
          if attempt == 0 and "session" in msg.lower():
            self.reset_session(clear_wedged=False)
            continue
          raise RuntimeError(
              f"Fusion MCP tool {tool_name!r} error ({err_obj.get('code')}):"
              f" {msg}"
          )
        result = call_resp.get("result")
        with self._state_lock:
          self._last_ok_monotonic = time.monotonic()
        return result if isinstance(result, dict) else {}
    return {}

  def _resolve_script_tool_and_args(
      self,
      wrapped_code: str,
      *,
      read_only: bool = False,
      deadline: float | None = None,
  ) -> tuple[str, dict[str, Any]]:
    """Selects the Fusion MCP script tool & payload shape from `tools/list`."""
    discovered: dict[str, dict[str, Any]] = {}
    list_t = _remaining_deadline_budget(
        deadline, _FUSION_LIST_TOOLS_TIMEOUT_S, _FUSION_LIST_TOOLS_TIMEOUT_S
    )
    try:
      discovered = self.list_tools(timeout_s=list_t)
    except TimeoutError:
      raise
    except (RuntimeError, OSError, ValueError):
      discovered = {}

    if not discovered or "fusion_mcp_execute" in discovered:
      script_obj: dict[str, Any] = {"script": wrapped_code}
      if read_only:
        script_obj["readOnly"] = True
      return "fusion_mcp_execute", {
          "featureType": "script",
          "object": script_obj,
      }

    for candidate in (
        "execute_fusion_script",
        "run_fusion_script",
        "execute_python",
        "execute_script",
        "run_script",
    ):
      if candidate in discovered:
        schema = discovered[candidate].get("inputSchema") or {}
        props = (
            schema.get("properties") if isinstance(schema, Mapping) else {}
        ) or {}
        if "code" in props:
          args: dict[str, Any] = {"code": wrapped_code}
        elif "python_code" in props:
          args = {"python_code": wrapped_code}
        else:
          args = {"script": wrapped_code}
        if read_only and "readOnly" in props:
          args["readOnly"] = True
        elif read_only and "read_only" in props:
          args["read_only"] = True
        return candidate, args

    # Fallback: match any discovered tool containing 'script' or 'execute'.
    for tname, tinfo in discovered.items():
      low = tname.lower()
      if "script" in low or "execute" in low:
        schema = tinfo.get("inputSchema") or {}
        props = (
            schema.get("properties") if isinstance(schema, Mapping) else {}
        ) or {}
        key = "code" if "code" in props else "script"
        return tname, {key: wrapped_code}

    script_obj = {"script": wrapped_code}
    if read_only:
      script_obj["readOnly"] = True
    return "fusion_mcp_execute", {
        "featureType": "script",
        "object": script_obj,
    }

  def execute_python(
      self,
      code: str,
      *,
      read_only: bool = False,
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Executes an `adsk.core`/`adsk.fusion`/`adsk.cam` script inside Fusion."""
    hop_deadline, eff_t = self._compute_hop_deadline(timeout_s)
    with self._push_deadline(hop_deadline) as deadline:
      self._probe_wedged_recovery(deadline=deadline)
      wrapped = ensure_fusion_run_entrypoint(code)
      tool_name, tool_args = self._resolve_script_tool_and_args(
          wrapped, read_only=read_only, deadline=deadline
      )
      res = self.call_tool(
          tool_name,
          tool_args,
          timeout_s=_remaining_deadline_budget(deadline, None, eff_t),
      )
    texts: list[str] = []
    for block in res.get("content") or ():
      if isinstance(block, Mapping) and block.get("text"):
        texts.append(str(block["text"]))
    combined = "\n".join(texts).strip()
    is_err = bool(res.get("isError"))
    err_detail = ""
    effective_stdout = combined
    parsed_json: Any = None

    envelope: Any = None
    if combined.startswith("{"):
      with contextlib.suppress(ValueError):
        envelope = json.loads(combined)

    # Autodesk Fusion 2707+ `fusion_mcp_execute` wraps Python stdout/tracebacks
    # in `{"success": true, "message": "<stdout>"}` or
    # `{"success": false, "error": "<traceback>"}` without setting `isError`.
    if (
        isinstance(envelope, Mapping)
        and isinstance(envelope.get("success"), bool)
        and set(envelope).issubset({"success", "message", "error", "result"})
    ):
      if not envelope["success"]:
        is_err = True
        err_detail = str(
            envelope.get("error") or envelope.get("message") or combined
        ).strip()
        effective_stdout = str(envelope.get("message") or "").strip()
      else:
        effective_stdout = str(envelope.get("message") or "").strip()
        parsed_json = _parse_json_stdout(effective_stdout)
        if parsed_json is None and envelope.get("result") is not None:
          raw_res_field = envelope["result"]
          if isinstance(raw_res_field, str):
            parsed_json = _parse_json_stdout(raw_res_field)
          elif isinstance(raw_res_field, (dict, list)):
            parsed_json = raw_res_field
    else:
      parsed_json = _parse_json_stdout(combined)
      if is_err:
        err_detail = combined

    modal_err = _extract_fusion_modal_dialog_error(res)
    if modal_err:
      return _build_fusion_modal_dialog_busy_payload(
          modal_err,
          fusion_mcp_tool=tool_name,
          stdout=effective_stdout,
          raw_result=res,
      )

    payload: dict[str, Any] = {
        "status": "error" if is_err else "ok",
        "ok": not is_err,
        "fusion_mcp_tool": tool_name,
        "stdout": effective_stdout,
        "parsed": parsed_json,
        "raw_result": res,
    }
    if is_err:
      payload["error"] = (
          err_detail or combined or "Fusion script execution failed"
      )
    return payload

  def undo_or_redo(
      self,
      action: str,
      *,
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Executes Fusion undo or redo under a single shared deadline."""
    act = action.strip().lower()
    if act not in ("undo", "redo"):
      raise ValueError(f"Unsupported undo/redo action: {action!r}")
    hop_deadline, eff_t = self._compute_hop_deadline(timeout_s)
    with self._push_deadline(hop_deadline) as deadline:
      self._probe_wedged_recovery(deadline=deadline)
      discovered: dict[str, dict[str, Any]] = {}
      list_t = _remaining_deadline_budget(
          deadline, _FUSION_LIST_TOOLS_TIMEOUT_S, _FUSION_LIST_TOOLS_TIMEOUT_S
      )
      try:
        discovered = self.list_tools(timeout_s=list_t)
      except TimeoutError:
        raise
      except (RuntimeError, OSError, ValueError):
        discovered = {}
      rem_t = _remaining_deadline_budget(deadline, None, eff_t)
      if not discovered or "fusion_mcp_update" in discovered:
        res = self.call_tool(
            "fusion_mcp_update", {"featureType": act}, timeout_s=rem_t
        )
        modal_err = _extract_fusion_modal_dialog_error(res)
        if modal_err:
          return _build_fusion_modal_dialog_busy_payload(
              modal_err,
              fusion_mcp_tool="fusion_mcp_update",
              raw_result=res,
              extra={"action": act},
          )
        return {"status": "ok", "action": act, "result": res}
      cmd = "Undo" if act == "undo" else "Redo"
      res = self.execute_python(
          "import adsk.core\n"
          "app = adsk.core.Application.get()\n"
          f"print(app.executeTextCommand({cmd!r}))\n",
          read_only=False,
          timeout_s=rem_t,
      )
      if res.get("status") == "session_busy":
        busy_out = dict(res)
        busy_out["action"] = act
        busy_out["result"] = res
        return busy_out
      return {"status": res.get("status", "ok"), "action": act, "result": res}


_FUSION_CHUNKED_EXPORT_MAX_BYTES = 32 * 1024 * 1024
_FUSION_MODAL_DIALOG_ERROR_TOKEN = "while a command dialog is open"


def _is_fusion_modal_dialog_error(text: str) -> bool:
  """Returns True when Fusion MCP rejected a call due to an open modal dialog."""
  return _FUSION_MODAL_DIALOG_ERROR_TOKEN in str(text or "").lower()


def _extract_fusion_modal_dialog_error(raw_result: Mapping[str, Any]) -> str:
  """Returns the Fusion modal-dialog error string from a raw MCP result, if any."""
  if not isinstance(raw_result, Mapping):
    return ""
  texts: list[str] = []
  for block in raw_result.get("content") or ():
    if isinstance(block, Mapping) and block.get("text"):
      texts.append(str(block["text"]))
  combined = "\n".join(texts).strip()
  if not combined:
    return ""
  is_err = bool(raw_result.get("isError"))
  envelope: Any = None
  if combined.startswith("{"):
    with contextlib.suppress(ValueError):
      envelope = json.loads(combined)
  if isinstance(envelope, Mapping):
    success_val = envelope.get("success")
    is_bool_success = isinstance(success_val, bool)
    if is_bool_success and success_val and not is_err:
      return ""
    err_candidate = str(
        envelope.get("error") or envelope.get("message") or ""
    ).strip()
    is_envelope_err = (
        (is_bool_success and not success_val)
        or is_err
        or bool(envelope.get("error"))
    )
    if is_envelope_err and _is_fusion_modal_dialog_error(err_candidate):
      return err_candidate
  if is_err and _is_fusion_modal_dialog_error(combined):
    return combined
  return ""


def _build_fusion_modal_dialog_busy_payload(
    error_text: str,
    *,
    fusion_mcp_tool: str,
    stdout: str = "",
    raw_result: Mapping[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Builds a non-retryable `session_busy` payload for an open Fusion dialog."""
  payload: dict[str, Any] = {
      "status": "session_busy",
      "ok": True,
      "busy": True,
      "busy_reason": "modal_dialog_open",
      "error_code": "fusion_modal_dialog_blocked",
      "wait_for_user": True,
      "stop_retrying_ask_user": True,
      "recommended_poll_after_s": None,
      "retryable": False,
      "user_session_preserved": True,
      "fusion_mcp_tool": fusion_mcp_tool,
      "stdout": stdout,
      "parsed": None,
      "raw_result": (
          dict(raw_result) if isinstance(raw_result, Mapping) else raw_result
      ),
      "error": error_text,
      "remediation": (
          "Stop issuing Autodesk Fusion retries; ask the user to close or"
          " commit the active Fusion command dialog before continuing."
      ),
  }
  if extra:
    payload.update(extra)
  return payload


def _parse_json_stdout(text: str) -> Any:
  """Parses JSON from full stdout or the last valid JSON line."""
  stripped = text.strip()
  if not stripped:
    return None
  if stripped.startswith(("{", "[")):
    with contextlib.suppress(ValueError):
      return json.loads(stripped)
  for line in reversed(stripped.splitlines()):
    cand = line.strip()
    if (cand.startswith("{") and cand.endswith("}")) or (
        cand.startswith("[") and cand.endswith("]")
    ):
      with contextlib.suppress(ValueError):
        return json.loads(cand)
  return None


class AutodeskHelpMCPClient:
  """Zero-auth Streamable HTTP client for Autodesk's official Product Help MCP.

  Queries `https://developer.api.autodesk.com/knowledge/public/v1/mcp` covering
  110+ Autodesk products (Fusion, AutoCAD, Inventor, Revit, Civil 3D, Vault,
  Navisworks, and Autodesk Platform Services).
  """

  def __init__(
      self,
      mcp_url: str = "",
      timeout_s: float = 15.0,
  ) -> None:
    self.mcp_url = (
        mcp_url.strip()
        or os.environ.get("GEMCAD_AUTODESK_HELP_MCP_URL", "").strip()
        or AUTODESK_HELP_MCP_URL
    )
    self.timeout_s = max(3.0, float(timeout_s))
    self._lock = threading.RLock()
    self._next_id = 0
    self._session_id: str = ""
    self._initialized: bool = False

  def reset_session(self, expected_session_id: str | None = None) -> None:
    """Clears cached Help MCP initialization state.

    Args:
      expected_session_id: When provided, clears state only if the cached
        session ID still matches `expected_session_id` so a stale thread's 404
        cannot wipe a session freshly renewed by another thread.
    """
    with self._lock:
      if (
          expected_session_id is not None
          and self._session_id != expected_session_id
      ):
        return
      self._initialized = False
      self._session_id = ""

  def _alloc_id(self) -> int:
    with self._lock:
      self._next_id += 1
      return self._next_id

  def _post(
      self,
      session_id: str,
      payload: Mapping[str, Any],
      *,
      expect_response: bool = True,
      timeout_s: float | None = None,
  ) -> tuple[dict[str, Any] | None, str]:
    """Posts a JSON-RPC payload to the Autodesk Product Help MCP endpoint."""
    eff_t = self.timeout_s if timeout_s is None else max(3.0, float(timeout_s))
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "User-Agent": "GemCAD-Autodesk-Help-Client/2.0",
    }
    if session_id:
      headers["Mcp-Session-Id"] = session_id
    safe_url = _redact_url_for_display(self.mcp_url)
    opener, req = _prepare_validated_help_mcp_request(
        self.mcp_url, body=body, headers=headers
    )
    try:
      with opener.open(req, timeout=eff_t) as resp:
        raw = resp.read()
        new_sid = resp.headers.get("Mcp-Session-Id", "") or session_id
    except TimeoutError as t_err:
      raise TimeoutError(
          f"Autodesk Product Help MCP timed out after {eff_t:.1f}s"
          f" ({safe_url}): {t_err}"
      ) from t_err
    except urllib.error.HTTPError as http_err:
      err_body = http_err.read().decode("utf-8", "replace").strip()
      raise RuntimeError(
          f"Autodesk Help MCP returned HTTP {http_err.code}: {err_body}"
      ) from http_err
    except urllib.error.URLError as url_err:
      if isinstance(getattr(url_err, "reason", None), TimeoutError):
        raise TimeoutError(
            f"Autodesk Product Help MCP timed out after {eff_t:.1f}s"
            f" ({safe_url}): {url_err}"
        ) from url_err
      raise
    if not expect_response or not raw.strip():
      return None, new_sid
    extracted = _extract_json_rpc_payload(raw)
    parsed = json.loads(extracted.decode("utf-8", "replace"))
    return (parsed if isinstance(parsed, dict) else None), new_sid

  def _ensure_initialized(
      self, *, force: bool = False, timeout_s: float | None = None
  ) -> str:
    """Initializes the Help MCP session once per client instance."""
    with self._lock:
      if not force and self._initialized:
        return self._session_id
    init_req = {
        "jsonrpc": "2.0",
        "id": self._alloc_id(),
        "method": "initialize",
        "params": {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {
                "name": "gemcad-autodesk-help",
                "version": "2.0.0",
            },
        },
    }
    init_resp, sid = self._post(
        "", init_req, expect_response=True, timeout_s=timeout_s
    )
    if init_resp and init_resp.get("error"):
      raise RuntimeError(
          f"Autodesk Help MCP initialize error: {init_resp['error']}"
      )
    with contextlib.suppress(RuntimeError):
      self._post(
          sid,
          {"jsonrpc": "2.0", "method": "notifications/initialized"},
          expect_response=False,
          timeout_s=timeout_s,
      )
    with self._lock:
      if not force and self._initialized and self._session_id:
        return self._session_id
      self._session_id = sid
      self._initialized = True
      return sid

  def call_tool(
      self,
      tool_name: str,
      arguments: Mapping[str, Any] | None = None,
      *,
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Invokes `tool_name` on Autodesk Product Help MCP with session reuse."""
    for attempt in range(2):
      sid = self._ensure_initialized(timeout_s=timeout_s)
      call_req = {
          "jsonrpc": "2.0",
          "id": self._alloc_id(),
          "method": "tools/call",
          "params": {
              "name": tool_name,
              "arguments": dict(arguments or {}),
          },
      }
      try:
        resp, new_sid = self._post(
            sid, call_req, expect_response=True, timeout_s=timeout_s
        )
        if new_sid and new_sid != sid:
          with self._lock:
            if self._initialized and (
                not self._session_id or self._session_id == sid
            ):
              self._session_id = new_sid
      except RuntimeError as exc:
        if attempt == 0 and (
            "HTTP 400" in str(exc)
            or "HTTP 404" in str(exc)
            or "session" in str(exc).lower()
        ):
          self.reset_session(expected_session_id=sid)
          continue
        raise
      if not resp:
        raise RuntimeError(
            f"Empty response from Autodesk Help MCP ({tool_name})"
        )
      if resp.get("error"):
        err_str = str(resp["error"])
        if attempt == 0 and "session" in err_str.lower():
          self.reset_session(expected_session_id=sid)
          continue
        raise RuntimeError(
            f"Autodesk Help MCP error ({tool_name}): {resp['error']}"
        )
      result = resp.get("result")
      return result if isinstance(result, dict) else {}
    return {}


def _probe_tcp_port(host: str, port: int, timeout_s: float = 0.35) -> bool:
  """Returns True if `host:port` accepts a TCP connection within `timeout_s`."""
  return daemon_http_core.probe_tcp(host, port, timeout_s=timeout_s)


def _http_get_worker_health(
    port: int, timeout_s: float = 1.0
) -> dict[str, Any] | None:
  """Probes a remote/local Autodesk worker HTTP `/health` endpoint."""
  return daemon_http_core.probe_http_health_json(
      _LOOPBACK_OPENER,
      port,
      headers=_autodesk_loopback_headers(),
      timeout_s=timeout_s,
  )


def _http_post_worker_rpc(
    port: int,
    payload: Mapping[str, Any],
    *,
    timeout_s: float = 60.0,
    auth_token: str = "",
) -> dict[str, Any]:
  """Posts a JSON RPC payload to a live Autodesk worker daemon."""
  ok, res, _ = daemon_http_core.loopback_http_json_request(
      _LOOPBACK_OPENER,
      int(port),
      "/rpc",
      payload=payload,
      headers=_autodesk_loopback_headers(explicit_token=auth_token),
      timeout_s=max(5.0, float(timeout_s)),
      parse_http_error_json=False,
  )
  if not ok:
    raise res["exc"]
  return (
      res if isinstance(res, dict) else {"status": "ok", "raw": json.dumps(res)}
  )


def _find_opensource_venv_python(
    *,
    env: Mapping[str, str] | None = None,
    home_dir: str | os.PathLike[str] | None = None,
    is_windows: bool | None = None,
    system_venv_dirs: Sequence[str | os.PathLike[str]] | None = None,
) -> str:
  """Locates the isolated OpenCASCADE / ezdxf Python interpreter when present."""
  if occt_env is None:
    return ""
  return occt_env.resolve_occt_python(
      env=env,
      home_dir=home_dir,
      is_windows=is_windows,
      system_venv_dirs=system_venv_dirs,
  )


def _expand_dxf_output_placeholder(
    script_commands: str, target_dxf: pathlib.Path
) -> str:
  """Expands `{DXF_OUTPUT_PATH}` in AutoCAD scripts, quoting spaces safely."""
  out = script_commands
  target_str = str(target_dxf)
  quoted = f'"{target_str}"'
  replacement = quoted if any(ch.isspace() for ch in target_str) else target_str
  for placeholder in ("{DXF_OUTPUT_PATH}", "{{GEMCAD_DXF_OUTPUT_PATH}}"):
    if placeholder not in out:
      continue
    pattern = re.compile(
        rf'"{re.escape(placeholder)}"|{re.escape(placeholder)}'
    )
    out = pattern.sub(
        lambda m: (
            quoted
            if m.group(0).startswith('"') and m.group(0).endswith('"')
            else replacement
        ),
        out,
    )
  return out


def _rollback_missing_parameters(
    params: dict[str, Any],
    before: Mapping[str, Any],
    missing_names: Sequence[str],
) -> None:
  """Restores or removes keys in `params` that did not exist in CAD."""
  for name in missing_names:
    if name in before:
      params[name] = before[name]
    else:
      params.pop(name, None)


def _discover_local_binaries() -> dict[str, Any]:
  """Discovers local Autodesk installations on Windows or macOS."""
  bins: dict[str, Any] = {
      "inventor_exe": "",
      "accoreconsole_exe": "",
      "acad_exe": "",
      "acadlt_exe": "",
      "civil3d_exe": "",
      "fusion_app_or_exe": "",
      "revit_exe": "",
      "navisworks_exe": "",
      "dwg_trueview_exe": "",
      "vault_exe": "",
      "revit_mcp_addins": [],
  }
  if os.name == "nt":
    for drv in ("C:", "D:", "E:"):
      if not bins["inventor_exe"]:
        hits = sorted(
            glob.glob(
                rf"{drv}\Program Files\Autodesk\Inventor *\Bin\Inventor.exe"
            ),
            reverse=True,
        )
        if hits:
          bins["inventor_exe"] = hits[0]
      if not bins["accoreconsole_exe"]:
        hits = sorted(
            glob.glob(
                rf"{drv}\Program Files\Autodesk\AutoCAD *\accoreconsole.exe"
            ),
            reverse=True,
        )
        if hits:
          bins["accoreconsole_exe"] = hits[0]
      if not bins["acad_exe"]:
        hits = sorted(
            glob.glob(rf"{drv}\Program Files\Autodesk\AutoCAD *\acad.exe"),
            reverse=True,
        )
        for h in hits:
          if "civil 3d" in h.lower() and not bins["civil3d_exe"]:
            bins["civil3d_exe"] = h
          elif not bins["acad_exe"]:
            bins["acad_exe"] = h
      if not bins["acadlt_exe"]:
        hits = sorted(
            glob.glob(rf"{drv}\Program Files\Autodesk\AutoCAD LT *\acadlt.exe"),
            reverse=True,
        )
        if hits:
          bins["acadlt_exe"] = hits[0]
      if not bins["revit_exe"]:
        hits = sorted(
            glob.glob(rf"{drv}\Program Files\Autodesk\Revit *\Revit.exe"),
            reverse=True,
        )
        if hits:
          bins["revit_exe"] = hits[0]
      if not bins["navisworks_exe"]:
        for pat in (
            rf"{drv}\Program Files\Autodesk\Navisworks Manage *\Roamer.exe",
            rf"{drv}\Program Files\Autodesk\Navisworks Simulate *\Roamer.exe",
            rf"{drv}\Program Files\Autodesk\Navisworks Freedom *\Roamer.exe",
            rf"{drv}\Program Files\Autodesk\Navisworks *\Roamer.exe",
        ):
          hits = sorted(glob.glob(pat), reverse=True)
          if hits:
            bins["navisworks_exe"] = hits[0]
            break
      if not bins["dwg_trueview_exe"]:
        hits = sorted(
            glob.glob(
                rf"{drv}\Program Files\Autodesk\DWG TrueView *\dwgviewr.exe"
            ),
            reverse=True,
        )
        if hits:
          bins["dwg_trueview_exe"] = hits[0]
      if not bins["vault_exe"]:
        hits = sorted(
            glob.glob(
                rf"{drv}\Program Files\Autodesk\Vault"
                r" *\Explorer\Connectivity.VaultPro.exe"
            ),
            reverse=True,
        )
        if hits:
          bins["vault_exe"] = hits[0]
      if not bins["fusion_app_or_exe"]:
        for pat in (
            (
                rf"{drv}\Program"
                r" Files\Autodesk\webdeploy\production\*\Fusion360.exe"
            ),
            rf"{drv}\Program Files\Autodesk\webdeploy\production\*\Fusion.exe",
            (
                rf"{drv}\Program"
                r" Files\Autodesk\webdeploy\production\*\FusionLauncher.exe"
            ),
            rf"{drv}\Program Files\Autodesk\Autodesk Fusion*\Fusion*.exe",
        ):
          hits = sorted(glob.glob(pat), reverse=True)
          if hits:
            bins["fusion_app_or_exe"] = hits[0]
            break
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app and not bins["fusion_app_or_exe"]:
      for pat in (
          os.path.join(
              local_app,
              "Autodesk",
              "webdeploy",
              "production",
              "*",
              "Fusion360.exe",
          ),
          os.path.join(
              local_app,
              "Autodesk",
              "webdeploy",
              "production",
              "*",
              "Fusion.exe",
          ),
          os.path.join(
              local_app,
              "Autodesk",
              "webdeploy",
              "production",
              "*",
              "FusionLauncher.exe",
          ),
      ):
        hits = sorted(glob.glob(pat), reverse=True)
        if hits:
          bins["fusion_app_or_exe"] = hits[0]
          break
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
      bins["revit_mcp_addins"] = sorted(
          glob.glob(
              os.path.join(
                  appdata, "Autodesk", "Revit", "Addins", "*", "*MCP*.addin"
              )
          )
      )
  elif sys.platform == "darwin":
    home = pathlib.Path.home()
    for cand in (
        home / "Applications" / "Autodesk Fusion.app",
        home / "Applications" / "Autodesk Fusion 360.app",
        pathlib.Path("/Applications/Autodesk Fusion.app"),
        pathlib.Path("/Applications/Autodesk Fusion 360.app"),
    ):
      if cand.exists():
        bins["fusion_app_or_exe"] = str(cand)
        break
    for hit in sorted(
        glob.glob("/Applications/Autodesk/AutoCAD */AutoCAD*.app"), reverse=True
    ):
      if "lt" in hit.lower() and not bins["acadlt_exe"]:
        bins["acadlt_exe"] = hit
      elif not bins["acad_exe"]:
        bins["acad_exe"] = hit
  return bins


def _autodesk_unavailable_error(
    *,
    operation: str,
    error_code: str = "autodesk_kernel_unavailable",
    detail: str = "",
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Builds a fail-closed error payload when Autodesk CAD is unavailable."""
  suffix = f" ({detail})" if detail else ""
  if _is_external_mode():
    remediation = (
        "Start Autodesk Fusion locally (Windows or macOS) with Preferences > "
        "General > API > Fusion MCP Server enabled on 127.0.0.1:27182, or "
        "connect a Windows workstation running Inventor / AutoCAD, or use "
        "`cadquery_or_build123d_execute` / `gemcad_check_step` for open-source "
        "OpenCASCADE geometry."
    )
  else:
    remediation = (
        "Start Autodesk Fusion with local MCP (:27182) on Windows/macOS, "
        "connect a Windows workstation running Inventor or AutoCAD "
        "(`accoreconsole.exe`) via `gemcad-connect`, or explicitly run "
        "open-source tools (`cadquery_or_build123d_execute` / "
        "`gemcad_check_step`) for zero-license OpenCASCADE geometry."
    )
  payload: dict[str, Any] = {
      "status": "error",
      "ok": False,
      "error_code": error_code,
      "operation": operation,
      "error": (
          f"Autodesk native backend unavailable for `{operation}`{suffix}. "
          "Placeholder or synthetic STEP/STL/DXF/PNG outputs are disabled."
      ),
      "remediation": remediation,
  }
  if extra:
    payload.update(extra)
  return payload


_PYWIN32_MISSING_TOKENS: tuple[str, ...] = (
    "pywintypes",
    "pythoncom",
    "win32com",
    "pywin32",
)


_PYWIN32_POLICY_OR_DLL_BLOCK_TOKENS: tuple[str, ...] = (
    "application control policy",
    "blocked this file",
    "0x800711c7",
    "dll load failed",
)


def _is_missing_pywin32_error(exc: BaseException) -> bool:
  """Returns True when `exc` is a ModuleNotFoundError for missing `pywin32`."""
  if not isinstance(exc, ModuleNotFoundError):
    return False
  low_msg = str(exc).lower()
  if any(tok in low_msg for tok in _PYWIN32_POLICY_OR_DLL_BLOCK_TOKENS):
    return False
  mod_name = str(getattr(exc, "name", "") or "").lower()
  return any(
      tok in mod_name or tok in low_msg for tok in _PYWIN32_MISSING_TOKENS
  )


def _autodesk_missing_pywin32_response(
    *,
    operation: str,
    detail: str = "",
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Returns a structured `needs_setup` response when `pywin32` is missing."""
  py_cmd = sys.executable or "python"
  install_cmd = ""
  for mod_path in (
      "google3.learning.gemini.infotasks.physical_engineering.gemcad.external_runtime.windows_bootstrap",
      "external_runtime.windows_bootstrap",
      "gemcad.external_runtime.windows_bootstrap",
      "windows_bootstrap",
  ):
    try:
      wb_mod = importlib.import_module(mod_path)
    except ImportError:
      continue
    hint_fn = getattr(wb_mod, "build_pywin32_install_command_hint", None)
    if callable(hint_fn):
      install_cmd = str(hint_fn(py_cmd))
      break
  if not install_cmd:
    in_venv = sys.prefix != getattr(sys, "base_prefix", sys.prefix)
    user_flag = "" if in_venv else "--user "
    install_cmd = f'"{py_cmd}" -m pip install {user_flag}pywin32 Pillow'
  suffix = f" ({detail})" if detail else ""
  payload: dict[str, Any] = {
      "status": "needs_setup",
      "needs_setup": True,
      "ok": False,
      "error_code": "needs_pywin32",
      "next_action": (
          'gemcad_setup(adapter="autodesk", auto_install_py_deps=True)'
      ),
      "operation": operation,
      "error": (
          f"Autodesk COM automation for `{operation}` requires `pywin32`"
          f"{suffix}."
      ),
      "remediation": (
          "Install `pywin32` and `Pillow` into the active 64-bit Windows"
          f" Python interpreter (`{install_cmd}`), or run"
          ' `gemcad_setup(adapter="autodesk", auto_install_py_deps=True)`.'
      ),
  }
  if extra:
    payload.update(extra)
  return payload


class AutodeskStatefulSession:
  """Stateful 12-tool session for Autodesk Fusion, Inventor, AutoCAD & Revit."""

  def __init__(
      self,
      *,
      worker_ports: Sequence[int] = DEFAULT_WORKER_PORTS,
      fusion_base_url: str = "",
      fusion_mcp_url: str = "",
      help_mcp_url: str = "",
      work_dir: str = "",
      scratch_dir: str = "",
      lock_dir: str = LOCK_DIR,
      preferred_slot: int = -1,
      client_user: str = "",
  ) -> None:
    self.worker_ports: tuple[int, ...] = tuple(int(p) for p in worker_ports)
    eff_fusion_url = (fusion_base_url or fusion_mcp_url).strip()
    if eff_fusion_url.endswith("/mcp"):
      eff_fusion_url = eff_fusion_url[:-4]
    self.fusion_client = FusionMCPClient(base_url=eff_fusion_url)
    self.help_client = AutodeskHelpMCPClient(mcp_url=help_mcp_url)
    self.client_user = resolve_caller_ldap(client_user)
    eff_work_dir = work_dir.strip() or scratch_dir.strip()
    base_tmp = (
        pathlib.Path(eff_work_dir).expanduser()
        if eff_work_dir
        else pathlib.Path(tempfile.gettempdir())
        / f"gemcad_autodesk_{self.client_user}"
    )
    base_tmp.mkdir(parents=True, exist_ok=True)
    self.work_dir = base_tmp
    self.scratch_dir = str(base_tmp)
    self.lock_dir = lock_dir or LOCK_DIR
    self.preferred_slot = int(preferred_slot)
    self.leased_slot: int = -1
    self.leased_port: int = 0
    self.active_document_path: str = ""
    self.active_app_flavor: str = "autodesk_fusion"
    self.protect_user_session: bool = True
    self.parameters: dict[str, Any] = {
        "LENGTH_MM": 110.0,
        "WIDTH_MM": 76.0,
        "THICKNESS_MM": 10.0,
        "BOSS_OD_MM": 44.0,
        "BOSS_HEIGHT_MM": 22.0,
        "BORE_ID_MM": 20.0,
        "HOLE_DIA_MM": 6.6,
        "SPAN_X_MM": 84.0,
        "SPAN_Y_MM": 50.0,
    }
    self.last_metrics: dict[str, Any] = {}

  @property
  def fusion_mcp_url(self) -> str:
    return f"{self.fusion_client.base_url}/mcp"

  @fusion_mcp_url.setter
  def fusion_mcp_url(self, value: str) -> None:
    cleaned = (value or "").strip().rstrip("/")
    if cleaned.endswith("/mcp"):
      cleaned = cleaned[:-4]
    if cleaned and cleaned != self.fusion_client.base_url:
      self.fusion_client.base_url = cleaned
      self.fusion_client.reset_session()

  def _prefer_inventor_over_fusion(self, probe: Mapping[str, Any]) -> bool:
    """Returns True when active flavor is Inventor and a worker is online."""
    return bool(
        self.active_app_flavor == "autodesk_inventor"
        and probe.get("windows_worker")
    )

  def _is_fusion_fast_online(self) -> bool:
    """Fast-path Fusion MCP reachability check without scanning worker ports."""
    if self.active_app_flavor != "autodesk_fusion":
      return False
    if self.fusion_client.is_session_hot(max_age_s=5.0):
      return True
    parsed_fusion = urllib.parse.urlparse(self.fusion_client.base_url)
    fusion_host = parsed_fusion.hostname or "127.0.0.1"
    fusion_port = parsed_fusion.port or DEFAULT_FUSION_MCP_PORT
    if not _probe_tcp_port(fusion_host, fusion_port, timeout_s=0.3):
      return False
    return self.fusion_client.probe_http(timeout_s=1.0)

  def _fetch_remote_fusion_export_via_worker(
      self,
      filename: str,
      dest_path: pathlib.Path,
  ) -> bool:
    """Fetches a remote Fusion export from `%TEMP%/gemcad_fusion_exports/`."""
    live_worker = self._find_live_worker()
    if not live_worker:
      return False
    try:
      rpc_res = _http_post_worker_rpc(
          int(live_worker["port"]),
          {
              "action": "fetch_temp_export",
              "filename": filename,
              "compress": True,
          },
          timeout_s=45.0,
      )
    except Exception:  # pylint: disable=broad-exception-caught
      return False
    if rpc_res.get("status") != "ok" or not rpc_res.get("data_b64"):
      return False
    try:
      wire = base64.b64decode(str(rpc_res["data_b64"]))
      raw = zlib.decompress(wire) if rpc_res.get("compressed") else wire
      expected_sha = str(rpc_res.get("sha256") or "")
      if expected_sha and hashlib.sha256(raw).hexdigest() != expected_sha:
        return False
      dest_path.parent.mkdir(parents=True, exist_ok=True)
      dest_path.write_bytes(raw)
      return True
    except Exception:  # pylint: disable=broad-exception-caught
      return False

  def _fetch_remote_fusion_file_chunked(
      self,
      remote_path: str,
      expected_size: int,
      dest_path: pathlib.Path,
      *,
      max_bytes: int = 32 * 1024 * 1024,
      chunk_bytes: int = 32 * 1024,
  ) -> bool:
    """Streams an exported file >650 KB from Fusion under its 1 MiB stdout cap."""
    if not remote_path or expected_size <= 0 or expected_size > max_bytes:
      return False
    chunks: list[bytes] = []
    offset = 0
    while offset < expected_size:
      read_len = min(chunk_bytes, expected_size - offset)
      chunk_script = (
          "import base64, json\n"
          f"with open({remote_path!r}, 'rb') as _f:\n"
          f"  _f.seek({offset})\n"
          f"  _data = _f.read({read_len})\n"
          "print(json.dumps({'b64': base64.b64encode(_data).decode('ascii'),"
          " 'n': len(_data)}))\n"
      )
      res = self.fusion_client.execute_python(
          chunk_script, read_only=True, timeout_s=30.0
      )
      parsed = res.get("parsed") if isinstance(res, Mapping) else None
      if (
          res.get("status") != "ok"
          or not isinstance(parsed, Mapping)
          or not parsed.get("b64")
      ):
        return False
      raw_chunk = base64.b64decode(str(parsed["b64"]))
      if not raw_chunk:
        break
      chunks.append(raw_chunk)
      offset += len(raw_chunk)
    full_bytes = b"".join(chunks)
    if len(full_bytes) != expected_size:
      return False
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    dest_path.write_bytes(full_bytes)
    return True

  def _find_live_worker(self) -> dict[str, Any] | None:
    """Finds the first healthy Autodesk STA worker daemon port."""
    checked: set[int] = set()
    for p in (
        *self.worker_ports,
        DEFAULT_REMOTE_BASE_PORT,
        *DEFAULT_XBOX_PORTS,
    ):
      port_num = int(p)
      if port_num in checked:
        continue
      checked.add(port_num)
      # Closed ports reject fast via the 0.35s TCP pre-probe inside
      # `_http_get_worker_health`, while open XBox/SSH-tunneled Windows workers
      # need >= 3s for HTTP `/health` round-trips.
      health = _http_get_worker_health(port_num, timeout_s=3.0)
      if health is not None and health.get("status") == "ok":
        self.leased_port = port_num
        return {"port": port_num, "health": health}
    return None

  def _probe_environment(self) -> dict[str, Any]:
    """Probes live Fusion MCP, Windows STA worker daemon, and local installs."""
    parsed_fusion = urllib.parse.urlparse(self.fusion_client.base_url)
    fusion_host = parsed_fusion.hostname or "127.0.0.1"
    fusion_port = parsed_fusion.port or DEFAULT_FUSION_MCP_PORT

    live_worker = self._find_live_worker()
    worker_health = (live_worker or {}).get("health") or {}
    worker_fusion_port = int(
        worker_health.get("fusion_mcp_port") or DEFAULT_FUSION_MCP_PORT
    )
    worker_fusion_flag = worker_health.get("fusion_mcp_listening_27182")
    if (
        sys.platform not in ("win32", "darwin")
        and isinstance(worker_fusion_flag, bool)
        and not worker_fusion_flag
        and fusion_port == worker_fusion_port
    ):
      fusion_mcp_reachable = False
    elif _probe_tcp_port(fusion_host, fusion_port, timeout_s=0.3):
      fusion_mcp_reachable = self.fusion_client.probe_http(timeout_s=1.0)
    else:
      fusion_mcp_reachable = False

    local_bins = _discover_local_binaries()

    return {
        "host_platform": sys.platform,
        "fusion_mcp_url": f"{self.fusion_client.base_url}/mcp",
        "fusion_mcp_online": fusion_mcp_reachable,
        "autodesk_help_mcp_url": self.help_client.mcp_url,
        "windows_worker": live_worker,
        "local_windows_binaries": local_bins,
        "opensource_fallback_python": _find_opensource_venv_python(),
    }

  def autodesk_session_info(self) -> dict[str, Any]:
    """Returns current Autodesk session state, live endpoints, and active doc."""
    probe = self._probe_environment()
    fusion_tools: list[str] = []
    if probe["fusion_mcp_online"]:
      with contextlib.suppress(Exception):
        fusion_tools = sorted(self.fusion_client.list_tools(timeout_s=3.0))
    return {
        "status": "ok",
        "daemon_version": AUTODESK_DAEMON_VERSION,
        "client_user": self.client_user,
        "work_dir": str(self.work_dir),
        "active_app_flavor": self.active_app_flavor,
        "active_document_path": self.active_document_path,
        "protect_user_session": self.protect_user_session,
        "parameters": dict(self.parameters),
        "fusion_discovered_tools": fusion_tools,
        "environment": probe,
    }

  def autodesk_entitlement_audit(
      self,
      *,
      configure_fusion_mcp: bool = True,
      custom_options_xml_path: str = "",
  ) -> dict[str, Any]:
    """Audits Autodesk installs, Fusion local MCP config, and licensing state."""
    xml_results: list[dict[str, Any]] = []
    if configure_fusion_mcp:
      targets: list[pathlib.Path] = (
          [pathlib.Path(custom_options_xml_path).expanduser()]
          if custom_options_xml_path.strip()
          else []
      )
      for cand in candidate_fusion_options_xml_paths():
        if cand.is_file() or cand.parent.is_dir():
          if cand not in targets:
            targets.append(cand)
      for target in targets:
        xml_results.append(
            configure_fusion_mcp_options_xml(target, enabled=True)
        )

    probe = self._probe_environment()
    fusion_licensing: dict[str, Any] | None = None
    if probe.get("fusion_mcp_online"):
      with contextlib.suppress(Exception):
        lic_res = self.fusion_client.call_tool(
            "fusion_mcp_read", {"queryType": "licensing"}, timeout_s=5.0
        )
        for blk in lic_res.get("content") or ():
          if isinstance(blk, Mapping) and str(blk.get("text") or "").startswith(
              "{"
          ):
            parsed_lic = json.loads(str(blk["text"]))
            if isinstance(parsed_lic, dict):
              fusion_licensing = parsed_lic
              break
    local_bins = probe.get("local_windows_binaries") or {}
    worker_health = (probe.get("windows_worker") or {}).get("health") or {}
    detected_products = {
        "fusion": bool(
            probe["fusion_mcp_online"]
            or local_bins.get("fusion_app_or_exe")
            or worker_health.get("fusion_installed")
        ),
        "inventor": bool(
            local_bins.get("inventor_exe")
            or worker_health.get("inventor_installed")
        ),
        "autocad": bool(
            local_bins.get("accoreconsole_exe")
            or local_bins.get("acad_exe")
            or worker_health.get("autocad_installed")
        ),
        "autocad_lt": bool(
            local_bins.get("acadlt_exe")
            or worker_health.get("autocad_lt_installed")
        ),
        "civil3d": bool(
            local_bins.get("civil3d_exe")
            or worker_health.get("civil3d_installed")
        ),
        "revit": bool(
            local_bins.get("revit_exe") or worker_health.get("revit_installed")
        ),
        "navisworks": bool(
            local_bins.get("navisworks_exe")
            or worker_health.get("navisworks_installed")
        ),
        "dwg_trueview": bool(
            local_bins.get("dwg_trueview_exe")
            or worker_health.get("dwg_trueview_installed")
        ),
        "vault": bool(
            local_bins.get("vault_exe") or worker_health.get("vault_installed")
        ),
    }

    if _is_external_mode():
      user_lic_env = os.environ.get("ADSKFLEX_LICENSE_FILE", "").strip()
      return {
          "status": "ok",
          "mode": "external",
          "host_platform": sys.platform,
          "detected_products": detected_products,
          "fusion_mcp": {
              "url": probe["fusion_mcp_url"],
              "online": probe["fusion_mcp_online"],
              "configured_options_xml": xml_results,
              "licensing": fusion_licensing,
              "enable_steps": (
                  "In Autodesk Fusion (Windows or macOS), open Preferences > "
                  "General > API and enable 'Fusion MCP Server (runs locally "
                  "on this device)'."
              ),
          },
          "autodesk_help_mcp": {
              "url": self.help_client.mcp_url,
              "auth_required": False,
              "official_mcp_hub": AUTODESK_OFFICIAL_MCP_DOCS_URL,
          },
          "licensing": {
              "adskflex_license_file_env": user_lic_env,
              "named_user_sso_note": (
                  "Autodesk Fusion, Inventor, AutoCAD, Civil 3D, and Revit "
                  "authenticate via your signed-in Autodesk Account or Flex "
                  "tokens / local FlexNet server."
              ),
          },
          "environment_probe": probe,
      }

    return {
        "status": "ok",
        "mode": "internal",
        "client_user": self.client_user,
        "detected_products": detected_products,
        "autodesk_help_mcp": {
            "url": self.help_client.mcp_url,
            "auth_required": False,
            "official_mcp_hub": AUTODESK_OFFICIAL_MCP_DOCS_URL,
        },
        "adskflex_license_config": {
            "ADSKFLEX_LICENSE_FILE": UNIFIED_ADSKFLEX_LICENSE_FILE,
            "triad_servers": [
                {
                    "host": "license-server.local.example.invalid",
                    "lmgrd_port": 27005,
                    "vendor_port": 2080,
                    "status": "live_quorum_member",
                },
                {
                    "host": "license-server.local.example.invalid",
                    "lmgrd_port": 27005,
                    "vendor_port": 2080,
                    "status": "live_quorum_member",
                },
                {
                    "host": "license-server.local",
                    "lmgrd_port": 27005,
                    "vendor_port": 2080,
                    "status": "degraded_refusing_connections_listed_last",
                },
            ],
            "active_clh_entitlements": [{
                "package": "64300ACD_F",
                "feature": "87919ACD_2025_0F (AutoCAD 2020-2025)",
                "seats": 1,
                "expires": "14-may-2027",
                "source": (
                    "repo/ops/spo/clh/linuxtriad_google/adskflex/adskflex.lic"
                ),
            }],
            "missing_clh_floating_features": [
                (
                    "INVNTOR / PDMCOL (Autodesk Inventor Professional — 0 seats"
                    " in adskflex.lic; provisioned as Hybrid Named-User via"
                    " docs.local & docs.local)"
                ),
                (
                    "REVIT / AECCOL (Autodesk Revit / AEC Collection — 0 seats"
                    " in adskflex.lic; provisioned via GDC ACC"
                    " gdc.corp-partner.google.com or Hybrid Named-User)"
                ),
            ],
        },
        "pkgmgr_and_provisioning_matrix": {
            "dwg_trueview": {
                "install_command": "pkgmgr -noconfirm install dwg_trueview",
                "blueprint": (
                    "repo/ops/winops/packaging/pkgmgr/enterprise_software_packaging/autodesk/dwg_trueview/dwg_trueview.blueprint"
                ),
                "license_required": False,
                "status": "ready_in_pkgmgr_softwarecenter",
            },
            "autocad_lt": {
                "request_url": "docs.local (Product ID S16491)",
                "pkgmgr_package": None,
                "noel_exception": (
                    "docs.local (365-day 3D Mechanical CAD"
                    " exception)"
                ),
                "status": "hybrid_named_user_mytech",
            },
            "inventor_professional": {
                "request_url": (
                    "docs.local / MyTech"
                    " (docs.local Hybrid Software)"
                ),
                "pkgmgr_package": None,
                "noel_exception": (
                    "docs.local (365-day 3D Mechanical CAD"
                    " exception)"
                ),
                "automation_api": (
                    "Inventor.Application / InvRO.exe COM (pywin32) + APS"
                    " Design Automation API"
                ),
                "status": "hybrid_named_user_or_aps_cloud",
            },
            "fusion_360": {
                "vsa_status": (
                    "Restricted to personal/non-confidential makerspace"
                    " projects per docs.local (mandatory"
                    " Autodesk cloud storage)"
                ),
                "native_mcp_server": (
                    "http://127.0.0.1:27182/mcp (Autodesk Fusion 2601.1.34+"
                    " built-in NsMCP10 server, enabled via <MCPServerEnabled"
                    " Value='1'/> in NMachineSpecificOptions.xml)"
                ),
                "configured_options_xml": xml_results,
                "licensing": fusion_licensing,
            },
        },
        "environment_probe": probe,
    }

  def autodesk_list_windows_sessions_and_projects(
      self,
      *,
      project_dir: str = "",
  ) -> dict[str, Any]:
    """Lists running Autodesk sessions (Fusion, Inventor, AutoCAD, Revit) & files."""
    probe = self._probe_environment()
    scan_root = (
        pathlib.Path(project_dir).expanduser()
        if project_dir.strip()
        else self.work_dir
    )
    discovered_files: list[dict[str, Any]] = []
    autodesk_exts = {
        ".ipt": "Autodesk Inventor Part",
        ".iam": "Autodesk Inventor Assembly",
        ".idw": "Autodesk Inventor Drawing",
        ".ipn": "Autodesk Inventor Presentation",
        ".f3d": "Autodesk Fusion Archive",
        ".f3z": "Autodesk Fusion Distributed Archive",
        ".dwg": "AutoCAD / TrueView DWG Drawing",
        ".dxf": "AutoCAD DXF Drawing Exchange",
        ".rvt": "Autodesk Revit BIM Model",
        ".rfa": "Autodesk Revit Family",
        ".nwd": "Autodesk Navisworks Model",
        ".nwc": "Autodesk Navisworks Cache",
        ".nwf": "Autodesk Navisworks File Set",
        ".ifc": "IFC OpenBIM Model",
        ".fbx": "Autodesk FBX 3D Asset",
        ".step": "ISO-10303 STEP B-Rep",
        ".stp": "ISO-10303 STEP B-Rep",
    }
    if scan_root.is_dir():
      with contextlib.suppress(OSError):
        for idx, entry in enumerate(sorted(scan_root.iterdir())):
          if idx >= 150:
            break
          if entry.is_file():
            ext = entry.suffix.lower()
            if ext in autodesk_exts:
              discovered_files.append({
                  "name": entry.name,
                  "path": str(entry),
                  "format": autodesk_exts[ext],
                  "size_bytes": entry.stat().st_size,
              })

    worker_sessions: dict[str, Any] | None = None
    if probe["windows_worker"]:
      with contextlib.suppress(Exception):
        worker_sessions = _http_post_worker_rpc(
            int(probe["windows_worker"]["port"]),
            {"action": "list_sessions", "project_dir": project_dir},
            timeout_s=15.0,
        )
    if isinstance(worker_sessions, Mapping):
      seen_paths = {str(f.get("path") or "") for f in discovered_files}
      for wf in worker_sessions.get("project_files") or ():
        if isinstance(wf, Mapping):
          wpath = str(wf.get("path") or "")
          if wpath and wpath not in seen_paths:
            seen_paths.add(wpath)
            discovered_files.append(dict(wf))

    fusion_design_info: dict[str, Any] | None = None
    if probe["fusion_mcp_online"]:
      with contextlib.suppress(Exception):
        res = self.fusion_client.execute_python(
            "import adsk.core, json\n"
            "app = adsk.core.Application.get()\n"
            "doc = app.activeDocument if app else None\n"
            "print(json.dumps({'document_name': doc.name if doc else ''}))\n",
            read_only=True,
            timeout_s=10.0,
        )
        if isinstance(res.get("parsed"), dict):
          fusion_design_info = res["parsed"]

    return {
        "status": "ok",
        "host_platform": sys.platform,
        "scanned_directory": str(scan_root),
        "fusion_mcp_online": probe["fusion_mcp_online"],
        "active_fusion_document": fusion_design_info,
        "windows_worker": probe["windows_worker"],
        "windows_worker_sessions": worker_sessions,
        "local_windows_binaries": probe["local_windows_binaries"],
        "project_files": discovered_files,
        "active_document_path": self.active_document_path,
    }

  def autodesk_attach_or_open_project(
      self,
      *,
      project_path: str = "",
      mode: str = "auto",
      force_working_copy: bool = False,
  ) -> dict[str, Any]:
    """Attaches to a live Autodesk session (`attach_live`) or safe `working_copy`."""
    cleaned = project_path.strip()
    is_vault_or_readonly = False
    if cleaned:
      low = cleaned.lower().replace("\\", "/")
      if any(
          marker in low
          for marker in (
              "/vault/",
              "/autodesk vault/",
              "/vaultworkspace/",
              "/vault_workspace/",
              "/windchill/",
          )
      ):
        is_vault_or_readonly = True
      elif os.path.exists(cleaned) and not os.access(cleaned, os.W_OK):
        is_vault_or_readonly = True

    eff_mode = mode.strip().lower() or "auto"
    if force_working_copy or is_vault_or_readonly or eff_mode == "working_copy":
      eff_mode = "working_copy"
    else:
      eff_mode = "attach_live"
    self.protect_user_session = eff_mode == "attach_live"

    probe = self._probe_environment()
    worker_synced = False
    if probe["windows_worker"]:
      with contextlib.suppress(Exception):
        rpc_res = _http_post_worker_rpc(
            int(probe["windows_worker"]["port"]),
            {
                "action": "attach_or_open",
                "project_path": cleaned,
                "mode": eff_mode,
                "force_working_copy": force_working_copy,
            },
            timeout_s=20.0,
        )
        if rpc_res.get("status") == "ok":
          worker_synced = True
          if rpc_res.get("active_document_path"):
            self.active_document_path = str(rpc_res["active_document_path"])
          need_local_wc = (
              eff_mode == "working_copy"
              and bool(cleaned)
              and os.path.exists(cleaned)
              and not rpc_res.get("copied_files")
          )
          if not need_local_wc:
            rpc_res["worker_synced"] = True
            return rpc_res

    copied_files: list[str] = []
    if cleaned and os.path.exists(cleaned):
      src_p = pathlib.Path(cleaned).expanduser()
      if eff_mode == "working_copy":
        wc_dir = self.work_dir / "working_copy"
        wc_dir.mkdir(parents=True, exist_ok=True)
        if src_p.is_file():
          dst_p = wc_dir / src_p.name
          shutil.copy2(src_p, dst_p)
          with contextlib.suppress(OSError):
            os.chmod(dst_p, 0o644)
          self.active_document_path = str(dst_p)
          copied_files.append(str(dst_p))
        elif src_p.is_dir():
          for f in sorted(src_p.iterdir()):
            if f.is_file():
              dst_p = wc_dir / f.name
              shutil.copy2(f, dst_p)
              with contextlib.suppress(OSError):
                os.chmod(dst_p, 0o644)
              copied_files.append(str(dst_p))
              if not self.active_document_path:
                self.active_document_path = str(dst_p)
      else:
        self.active_document_path = str(src_p)

    return {
        "status": "ok",
        "mode": eff_mode,
        "vault_or_readonly_detected": is_vault_or_readonly,
        "worker_synced": worker_synced,
        "active_document_path": self.active_document_path,
        "copied_files": copied_files,
    }

  def autodesk_new_or_open_document(
      self,
      *,
      document_name: str = "Autodesk_Bracket.ipt",
      app_flavor: str = "auto",
      parameters_json: str = "",
  ) -> dict[str, Any]:
    """Creates or opens a native Autodesk Fusion, Inventor, or AutoCAD doc."""
    if parameters_json.strip():
      with contextlib.suppress(ValueError):
        parsed_p = json.loads(parameters_json)
        if isinstance(parsed_p, Mapping):
          for k, v in parsed_p.items():
            key_s = str(k).strip()
            if not key_s:
              continue
            try:
              self.parameters[key_s] = float(v)
            except (ValueError, TypeError):
              self.parameters[key_s] = str(v)

    doc_name = document_name.strip() or "Autodesk_Bracket.ipt"
    ext = pathlib.Path(doc_name).suffix.lower()
    if app_flavor.strip().lower() not in ("", "auto"):
      self.active_app_flavor = app_flavor.strip().lower()
    elif ext in (".ipt", ".iam", ".idw", ".ipn"):
      self.active_app_flavor = "autodesk_inventor"
    elif ext in (".dwg", ".dxf"):
      self.active_app_flavor = "autodesk_autocad"
    else:
      self.active_app_flavor = "autodesk_fusion"

    if (
        self.active_app_flavor == "autodesk_fusion"
        and self._is_fusion_fast_online()
    ):
      res = self.autodesk_execute_fusion_mcp(
          action="execute_python",
          python_code=(
              "import adsk.core, json\napp = adsk.core.Application.get()\ndoc ="
              " app.documents.add(adsk.core.DocumentTypes.FusionDesignDocumentType)\nprint(json.dumps({'document_name':"
              " doc.name if doc else ''}))\n"
          ),
      )
      if res.get("status") == "ok":
        self.active_document_path = doc_name
        return {
            "status": "ok",
            "execution_mode": "autodesk_fusion_mcp",
            "active_app_flavor": self.active_app_flavor,
            "active_document_path": self.active_document_path,
            "parameters": dict(self.parameters),
            "result": res,
        }
      return res

    probe = self._probe_environment()
    if (
        self.active_app_flavor == "autodesk_fusion"
        and probe["fusion_mcp_online"]
    ):
      res = self.autodesk_execute_fusion_mcp(
          action="execute_python",
          python_code=(
              "import adsk.core, json\napp = adsk.core.Application.get()\ndoc ="
              " app.documents.add(adsk.core.DocumentTypes.FusionDesignDocumentType)\nprint(json.dumps({'document_name':"
              " doc.name if doc else ''}))\n"
          ),
      )
      if res.get("status") == "ok":
        self.active_document_path = doc_name
        return {
            "status": "ok",
            "execution_mode": "autodesk_fusion_mcp",
            "active_app_flavor": self.active_app_flavor,
            "active_document_path": self.active_document_path,
            "parameters": dict(self.parameters),
            "result": res,
        }
      return res

    if self.active_app_flavor == "autodesk_inventor":
      if probe["windows_worker"]:
        try:
          rpc_res = _http_post_worker_rpc(
              int(probe["windows_worker"]["port"]),
              {
                  "action": "new_or_open",
                  "document_name": doc_name,
                  "app_flavor": "autodesk_inventor",
              },
              timeout_s=60.0,
          )
          if rpc_res.get("status") == "ok":
            self.active_document_path = str(
                rpc_res.get("active_document_path") or doc_name
            )
            rpc_res["active_app_flavor"] = self.active_app_flavor
            rpc_res["parameters"] = dict(self.parameters)
          return rpc_res
        except Exception as exc:  # pylint: disable=broad-exception-caught
          return _autodesk_unavailable_error(
              operation="autodesk_new_or_open_document",
              detail=f"Inventor worker RPC failed: {exc}",
              extra={"active_app_flavor": self.active_app_flavor},
          )
      if os.name == "nt":
        try:
          with daemon_http_core.com_sta_context():
            inv_app: Any = None
            try:
              win32com_client = importlib.import_module("win32com.client")
              inv_app = win32com_client.Dispatch("Inventor.Application")
              doc_path = (
                  pathlib.Path(doc_name).expanduser()
                  if os.path.isabs(doc_name)
                  else self.work_dir / doc_name
              )
              if doc_path.is_file():
                inv_app.Documents.Open(str(doc_path))
              else:
                doc_type = 12291 if ext == ".iam" else 12290
                inv_app.Documents.Add(doc_type, "", True)
              self.active_document_path = str(doc_path)
              return {
                  "status": "ok",
                  "execution_mode": "native_inventor_com",
                  "active_app_flavor": self.active_app_flavor,
                  "active_document_path": self.active_document_path,
                  "parameters": dict(self.parameters),
              }
            finally:
              del inv_app
        except Exception as com_exc:  # pylint: disable=broad-exception-caught
          if _is_missing_pywin32_error(com_exc):
            return _autodesk_missing_pywin32_response(
                operation="autodesk_new_or_open_document",
                detail=f"Inventor COM failed: {com_exc}",
                extra={"active_app_flavor": self.active_app_flavor},
            )
          return _autodesk_unavailable_error(
              operation="autodesk_new_or_open_document",
              detail=f"Inventor COM failed: {com_exc}",
              extra={"active_app_flavor": self.active_app_flavor},
          )

    return _autodesk_unavailable_error(
        operation="autodesk_new_or_open_document",
        detail=(
            f"no live {self.active_app_flavor} session reachable"
            " (fusion_mcp_online=False)"
        ),
        extra={
            "active_app_flavor": self.active_app_flavor,
            "environment": probe,
        },
    )

  def _query_autodesk_help_mcp(
      self,
      *,
      search_query: str = "",
      product_code: str = "",
      release_code: str = "",
      locale: str = "en_US",
      list_products: bool = False,
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Queries Autodesk's official public zero-auth Product Help MCP."""
    eff_t = 15.0 if timeout_s is None else float(timeout_s)
    norm_locale = (locale or "en_US").strip().replace("-", "_") or "en_US"
    raw_prod = product_code.strip()
    norm_prod = _AUTODESK_HELP_PRODUCT_ALIASES.get(raw_prod.lower(), raw_prod)
    try:
      safe_ep = _redact_url_for_display(self.help_client.mcp_url)
      if list_products:
        res = self.help_client.call_tool(
            "get_available_products", {}, timeout_s=eff_t
        )
        if res.get("isError"):
          return {
              "status": "error",
              "ok": False,
              "source": "autodesk_product_help_mcp",
              "endpoint": safe_ep,
              "error": str(res.get("content") or res),
          }
        return {
            "status": "ok",
            "source": "autodesk_product_help_mcp",
            "endpoint": safe_ep,
            "result": res,
        }
      args: dict[str, Any] = {
          "query": search_query or "Fusion Python API UserParameters",
          "locale": norm_locale,
      }
      if norm_prod:
        args["product_code"] = norm_prod
      if release_code.strip():
        args["release_code"] = release_code.strip()
      res = self.help_client.call_tool(
          "search_help_content", args, timeout_s=eff_t
      )
      if res.get("isError"):
        return {
            "status": "error",
            "ok": False,
            "source": "autodesk_product_help_mcp",
            "endpoint": safe_ep,
            "query": args["query"],
            "product_code": norm_prod,
            "error": str(res.get("content") or res),
        }
      return {
          "status": "ok",
          "source": "autodesk_product_help_mcp",
          "endpoint": safe_ep,
          "query": args["query"],
          "product_code": norm_prod,
          "result": res,
      }
    except TimeoutError as exc:
      safe_ep = _redact_url_for_display(self.help_client.mcp_url)
      return {
          "status": "timeout",
          "ok": False,
          "error_code": "autodesk_help_mcp_timeout",
          "source": "autodesk_product_help_mcp",
          "endpoint": safe_ep,
          "error": str(exc),
          "remediation": (
              "Autodesk Product Help MCP timed out"
              f" ({safe_ep}). Check outbound HTTPS/proxy"
              " connectivity or consult the `gemcad-autodesk` skill reference"
              " instead of retrying repeatedly."
          ),
      }
    except Exception as exc:  # pylint: disable=broad-exception-caught
      safe_ep = _redact_url_for_display(self.help_client.mcp_url)
      return {
          "status": "error",
          "ok": False,
          "error_code": "autodesk_help_mcp_unreachable",
          "source": "autodesk_product_help_mcp",
          "endpoint": safe_ep,
          "error": str(exc),
          "remediation": (
              "Autodesk Product Help MCP is unreachable"
              f" ({safe_ep}). Check outbound HTTPS/proxy"
              " connectivity or consult the `gemcad-autodesk` skill reference."
          ),
      }

  def _fusion_mcp_timeout_response(
      self, t_exc: BaseException
  ) -> dict[str, Any]:
    """Builds a structured timeout response with Fusion modal-dialog guidance."""
    payload: dict[str, Any] = {
        "status": "timeout",
        "ok": False,
        "error_code": "fusion_mcp_timeout",
        "fusion_mcp_url": f"{self.fusion_client.base_url}/mcp",
        "error": str(t_exc),
        "remediation": (
            "Autodesk Fusion did not reply before the timeout. Check the Fusion"
            " window for an open modal dialog, active command prompt, or busy"
            " compute operation, dismiss it, and retry (or pass a larger"
            " `timeout_s` for heavy geometry)."
        ),
    }
    if self.fusion_client.is_wedged:
      payload["wedged_for_s"] = self.fusion_client.wedged_for_s
    if isinstance(t_exc, FusionMCPFastFailTimeoutError) or getattr(
        t_exc, "fast_failed", False
    ):
      payload["fast_failed"] = True
      payload["stop_retrying_ask_user"] = True
    return payload

  def autodesk_execute_fusion_mcp(
      self,
      *,
      action: str = "execute_python",
      python_code: str = "",
      feature_type: str = "",
      feature_params_json: str = "",
      query_type: str = "apiDocumentation",
      search_query: str = "",
      product_code: str = "",
      release_code: str = "",
      read_only: bool = False,
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Executes operations on Fusion local MCP or Autodesk Product Help MCP."""
    act = action.strip().lower() or "execute_python"
    explicit_timeout_s = _normalize_optional_timeout(timeout_s)
    if explicit_timeout_s is not None:
      eff_timeout_s: float = explicit_timeout_s
    elif act in (
        "list_tools",
        "licensing",
        "projects",
        "active_command",
        "open_documents",
        "recent_documents",
        "electronics_read",
    ):
      eff_timeout_s = 15.0
    else:
      eff_timeout_s = 120.0

    if act in ("query_help_mcp", "list_help_products"):
      return self._query_autodesk_help_mcp(
          search_query=search_query,
          product_code=product_code,
          release_code=release_code,
          list_products=(act == "list_help_products"),
          timeout_s=explicit_timeout_s,
      )

    if act == "list_tools":
      try:
        tools = self.fusion_client.list_tools(
            force_refresh=True, timeout_s=eff_timeout_s
        )
        return {
            "status": "ok",
            "fusion_mcp_url": f"{self.fusion_client.base_url}/mcp",
            "tools": sorted(tools),
            "tool_schemas": tools,
        }
      except TimeoutError as t_exc:
        return self._fusion_mcp_timeout_response(t_exc)
      except Exception as exc:  # pylint: disable=broad-exception-caught
        return {
            "status": "fusion_mcp_unreachable",
            "fusion_mcp_url": f"{self.fusion_client.base_url}/mcp",
            "error": str(exc),
        }

    try:
      if act in ("inspect", "get_design_info"):
        script = (
            "import adsk.core, adsk.fusion, json\napp ="
            " adsk.core.Application.get()\ndoc = app.activeDocument\ndesign ="
            " adsk.fusion.Design.cast(app.activeProduct)\nroot ="
            " design.rootComponent if design else None\nprint(json.dumps({\n "
            " 'document_name': doc.name if doc else '',\n  'root_component':"
            " root.name if root else '',\n  'default_units':"
            " design.unitsManager.defaultLengthUnits if design else 'mm',\n "
            " 'bodies_count': root.bRepBodies.count if root else 0,\n "
            " 'occurrences_count': root.allOccurrences.count if root else 0,\n"
            "  'sketches_count': root.sketches.count if root else 0,\n"
            "  'user_parameters_count': design.userParameters.count if design"
            " else 0,\n}))\n"
        )
        return self.fusion_client.execute_python(
            script, read_only=True, timeout_s=eff_timeout_s
        )

      if act == "create_feature":
        ft = feature_type.strip().lower() or "box"
        extra: dict[str, Any] = {}
        if feature_params_json.strip():
          with contextlib.suppress(ValueError):
            parsed = json.loads(feature_params_json)
            if isinstance(parsed, Mapping):
              extra.update(parsed)
        extra["featureType"] = ft
        payload_s = json.dumps(extra)
        script = (
            "import adsk.core, adsk.fusion, json\n"
            f"params = json.loads({payload_s!r})\n"
            "app = adsk.core.Application.get()\n"
            "res = app.executeTextCommand('MCP.Create ' + json.dumps(params))\n"
            "print(res)\n"
        )
        return self.fusion_client.execute_python(
            script, read_only=False, timeout_s=eff_timeout_s
        )

      if act in ("undo", "redo"):
        return self.fusion_client.undo_or_redo(act, timeout_s=eff_timeout_s)

      if act in (
          "licensing",
          "projects",
          "active_command",
          "open_documents",
          "recent_documents",
      ):
        read_args: dict[str, Any] = {}
        if act == "licensing":
          read_args = {"queryType": "licensing"}
        elif act == "projects":
          read_args = {"queryType": "projects"}
        elif act == "active_command":
          read_args = {"queryType": "activeCommand"}
        elif act == "open_documents":
          read_args = {"queryType": "document", "operation": "open"}
        elif act == "recent_documents":
          read_args = {"queryType": "document", "operation": "recent"}
        res = self.fusion_client.call_tool(
            "fusion_mcp_read", read_args, timeout_s=eff_timeout_s
        )
        modal_err = _extract_fusion_modal_dialog_error(res)
        if modal_err:
          return _build_fusion_modal_dialog_busy_payload(
              modal_err,
              fusion_mcp_tool="fusion_mcp_read",
              raw_result=res,
              extra={"action": act},
          )
        parsed_read: Any = None
        for blk in res.get("content") or ():
          if isinstance(blk, Mapping) and str(blk.get("text") or "").startswith(
              ("{", "[")
          ):
            with contextlib.suppress(ValueError):
              parsed_read = json.loads(str(blk["text"]))
              break
        return {
            "status": "error" if res.get("isError") else "ok",
            "action": act,
            "parsed": parsed_read,
            "result": res,
        }

      if act == "electronics_read":
        extra_e: dict[str, Any] = {}
        if feature_params_json.strip():
          with contextlib.suppress(ValueError):
            parsed_e = json.loads(feature_params_json)
            if isinstance(parsed_e, Mapping):
              extra_e.update(parsed_e)
        e_args: dict[str, Any] = {
            "entity_type": feature_type.strip() or "electronics.Part",
        }
        if extra_e:
          e_args["object"] = extra_e
        res = self.fusion_client.call_tool(
            "fusion_mcp_electronics_read", e_args, timeout_s=eff_timeout_s
        )
        modal_err = _extract_fusion_modal_dialog_error(res)
        if modal_err:
          return _build_fusion_modal_dialog_busy_payload(
              modal_err,
              fusion_mcp_tool="fusion_mcp_electronics_read",
              raw_result=res,
              extra={"action": act},
          )
        return {
            "status": "error" if res.get("isError") else "ok",
            "action": act,
            "result": res,
        }

      if act == "query_api_docs":
        if (
            product_code.strip()
            and product_code.strip().lower() not in _FUSION_PRODUCT_CODES
        ):
          return self._query_autodesk_help_mcp(
              search_query=search_query,
              product_code=product_code,
              release_code=release_code,
              timeout_s=explicit_timeout_s,
          )
        local_doc_timeout_s = (
            min(eff_timeout_s, _LOCAL_FUSION_DOCS_TIMEOUT_S)
            if eff_timeout_s is not None
            else _LOCAL_FUSION_DOCS_TIMEOUT_S
        )
        try:
          discovered = {}
          try:
            discovered = self.fusion_client.list_tools(
                timeout_s=local_doc_timeout_s
            )
          except TimeoutError:
            raise
          except Exception:  # pylint: disable=broad-exception-caught
            discovered = {}
          if "get_fusion_api_documentation" in discovered:
            res = self.fusion_client.call_tool(
                "get_fusion_api_documentation",
                {"query": search_query or "UserParameters"},
                timeout_s=local_doc_timeout_s,
            )
            modal_err = _extract_fusion_modal_dialog_error(res)
            if modal_err:
              raise RuntimeError(modal_err)
            return {"status": "ok", "query_type": query_type, "result": res}
          res = self.fusion_client.call_tool(
              "fusion_mcp_read",
              {
                  "queryType": query_type or "apiDocumentation",
                  "searchPattern": search_query or ".*",
              },
              timeout_s=local_doc_timeout_s,
          )
          modal_err = _extract_fusion_modal_dialog_error(res)
          if modal_err:
            raise RuntimeError(modal_err)
          return {"status": "ok", "query_type": query_type, "result": res}
        except Exception:  # pylint: disable=broad-exception-caught
          # Fall back automatically to Autodesk's public Product Help MCP.
          return self._query_autodesk_help_mcp(
              search_query=search_query or "Fusion API",
              product_code=product_code or "fusion",
              release_code=release_code,
              timeout_s=explicit_timeout_s,
          )

      if python_code.strip():
        preflight_err = preflight_autodesk_python(
            python_code, target="fusion_mcp"
        )
        if preflight_err is not None:
          return preflight_err

      return self.fusion_client.execute_python(
          python_code or "print('ok')",
          read_only=read_only,
          timeout_s=eff_timeout_s,
      )
    except TimeoutError as t_exc:
      return self._fusion_mcp_timeout_response(t_exc)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      return {
          "status": "fusion_mcp_unreachable",
          "fusion_mcp_url": f"{self.fusion_client.base_url}/mcp",
          "error": str(exc),
          "remediation": (
              "Ensure Autodesk Fusion is running locally (Windows or macOS) "
              "with Preferences > General > API > Fusion MCP Server enabled "
              "(default :27182), or run `autodesk_entitlement_audit` to set "
              "<MCPServerEnabled Value='1'/> in NMachineSpecificOptions.xml."
          ),
      }

  def autodesk_execute_inventor_com(
      self,
      *,
      python_code: str = "",
      parameters_json: str = "",
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Executes Python against Autodesk Inventor COM (`Inventor.Application`)."""
    if python_code.strip():
      preflight_err = preflight_autodesk_python(
          python_code,
          target="inventor",
          protect_user_session=self.protect_user_session,
      )
      if preflight_err is not None:
        return preflight_err

    parsed_params: dict[str, Any] = {}
    if parameters_json.strip():
      with contextlib.suppress(ValueError):
        parsed = json.loads(parameters_json)
        if isinstance(parsed, Mapping):
          for k, v in parsed.items():
            key_s = str(k).strip()
            if not key_s:
              continue
            parsed_params[key_s] = v
            try:
              self.parameters[key_s] = float(v)
            except (ValueError, TypeError):
              self.parameters[key_s] = str(v)

    probe = self._probe_environment()
    eff_timeout = _normalize_optional_timeout(timeout_s) or 120.0
    if probe["windows_worker"]:
      try:
        self.active_app_flavor = "autodesk_inventor"
        rpc_res = _http_post_worker_rpc(
            int(probe["windows_worker"]["port"]),
            {
                "action": "execute_inventor",
                "python_code": python_code,
                "parameters": parsed_params,
                "protect_user_session": self.protect_user_session,
                "timeout_s": eff_timeout,
            },
            timeout_s=eff_timeout + 10.0,
        )
        if rpc_res.get("active_document_path"):
          self.active_document_path = str(rpc_res["active_document_path"])
        return rpc_res
      except Exception as exc:  # pylint: disable=broad-exception-caught
        return _autodesk_unavailable_error(
            operation="autodesk_execute_inventor_com",
            detail=f"Inventor worker RPC failed: {exc}",
            extra={"executed_code_length": len(python_code)},
        )

    com_err_detail = "requires Windows host with Autodesk Inventor COM"
    if os.name == "nt":
      try:
        with daemon_http_core.com_sta_context():
          inv_app: Any = None
          doc: Any = None
          comp_def: Any = None
          params_coll: Any = None
          user_params: Any = None
          tg: Any = None
          uom: Any = None
          exposed_app: Any = None
          ver_obj: Any = None
          exec_ns: dict[str, Any] = {}
          try:
            win32com_client = importlib.import_module("win32com.client")
            try:
              inv_app = win32com_client.GetActiveObject("Inventor.Application")
            except Exception:  # pylint: disable=broad-exception-caught
              inv_app = win32com_client.Dispatch("Inventor.Application")
            doc = getattr(inv_app, "ActiveDocument", None)
            comp_def = (
                getattr(doc, "ComponentDefinition", None) if doc else None
            )
            params_coll = (
                getattr(comp_def, "Parameters", None) if comp_def else None
            )
            user_params = (
                getattr(params_coll, "UserParameters", None)
                if params_coll
                else None
            )
            tg = getattr(inv_app, "TransientGeometry", None)
            uom = getattr(doc, "UnitsOfMeasure", None) if doc else None
            for pname, pval in parsed_params.items():
              if params_coll is not None:
                with contextlib.suppress(Exception):
                  params_coll.Item(pname).Expression = str(pval)
            buf = io.StringIO()
            exposed_app = (
                _ProtectedComProxy(inv_app, _BLOCKED_COM_ATTRS)
                if self.protect_user_session
                else inv_app
            )
            exposed_os = (
                _ProtectedComProxy(os, _BLOCKED_OS_ATTRS)
                if self.protect_user_session
                else os
            )
            exec_ns = {
                "__name__": "__gemcad_inventor__",
                "inv_app": exposed_app,
                "app": exposed_app,
                "doc": doc,
                "comp_def": comp_def,
                "tg": tg,
                "uom": uom,
                "params": params_coll,
                "user_params": user_params,
                "parameters": dict(parsed_params),
                "work_dir": str(self.work_dir),
                "json": json,
                "math": math,
                "os": exposed_os,
                "pathlib": pathlib,
                "result": None,
            }
            if python_code.strip():
              compiled = compile(python_code, "<inventor_com>", "exec")
              with contextlib.redirect_stdout(buf):
                exec(compiled, exec_ns)  # pylint: disable=exec-used
            ver_obj = getattr(inv_app, "SoftwareVersion", None)
            inv_ver = str(
                getattr(ver_obj, "DisplayVersion", None) or ver_obj or ""
            )
            stdout_text = buf.getvalue().strip()
            parsed_out: Any = None
            if stdout_text.startswith(("{", "[")):
              with contextlib.suppress(ValueError):
                parsed_out = json.loads(stdout_text)
            return {
                "status": "ok",
                "execution_mode": "native_inventor_com",
                "inventor_version": inv_ver,
                "parameters": dict(self.parameters),
                "stdout": stdout_text,
                "parsed": parsed_out,
                "result": daemon_http_core.sanitize_for_json(
                    exec_ns.get("result"),
                    name_attrs=(
                        "FullFileName",
                        "FullName",
                        "DisplayName",
                        "Name",
                    ),
                ),
            }
          finally:
            exec_ns.clear()
            del (
                inv_app,
                doc,
                comp_def,
                params_coll,
                user_params,
                tg,
                uom,
                exposed_app,
                ver_obj,
            )
      except Exception as com_exc:  # pylint: disable=broad-exception-caught
        if _is_missing_pywin32_error(com_exc):
          return _autodesk_missing_pywin32_response(
              operation="autodesk_execute_inventor_com",
              detail=f"Inventor COM execution failed: {com_exc}",
              extra={"executed_code_length": len(python_code)},
          )
        com_err_detail = f"Inventor COM execution failed: {com_exc}"

    return _autodesk_unavailable_error(
        operation="autodesk_execute_inventor_com",
        detail=com_err_detail,
        extra={"executed_code_length": len(python_code)},
    )

  def autodesk_execute_autocad_script(
      self,
      *,
      script_commands: str = "",
      input_dwg_path: str = "",
      dxf_output_path: str = "",
      layers_json: str = "",
      execution_mode: str = "auto",
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Executes AutoCAD `.scr`/LISP via `accoreconsole.exe` or live COM."""
    del layers_json
    eff_timeout_s = _normalize_optional_timeout(timeout_s) or 120.0
    eff_exec_mode = execution_mode.strip().lower() or "auto"
    if eff_exec_mode == "com":
      acad_guard = preflight_autocad_com_commands(
          script_commands, protect_user_session=self.protect_user_session
      )
      if acad_guard is not None:
        return acad_guard
    probe = self._probe_environment()

    if probe["windows_worker"]:
      try:
        self.active_app_flavor = "autodesk_autocad"
        remote_dxf_name = ""
        rpc_script = script_commands
        raw_dxf_out = dxf_output_path.strip()
        if raw_dxf_out:
          raw_leaf = pathlib.PurePosixPath(raw_dxf_out.replace("\\", "/")).name
          remote_dxf_name = _sanitize_filename_token(
              raw_leaf, "AutoCAD_Drawing.dxf"
          )
          if not remote_dxf_name.lower().endswith(".dxf"):
            remote_dxf_name += ".dxf"
          expanded_dxf_out = str(pathlib.Path(raw_dxf_out).expanduser())
          for tok in (raw_dxf_out, expanded_dxf_out):
            if tok and tok in rpc_script:
              rpc_script = rpc_script.replace(tok, "{DXF_OUTPUT_PATH}")
        local_dxf = (
            pathlib.Path(raw_dxf_out).expanduser()
            if raw_dxf_out
            else self.work_dir / "AutoCAD_Drawing.dxf"
        )
        if eff_exec_mode != "com":
          with contextlib.suppress(OSError):
            if local_dxf.is_file():
              local_dxf.unlink()
        rpc_res = _http_post_worker_rpc(
            int(probe["windows_worker"]["port"]),
            {
                "action": "execute_autocad",
                "script_commands": rpc_script,
                "input_dwg_path": input_dwg_path,
                "dxf_output_path": remote_dxf_name,
                "execution_mode": eff_exec_mode,
                "protect_user_session": self.protect_user_session,
                "timeout_s": eff_timeout_s,
            },
            timeout_s=eff_timeout_s + 10.0,
        )
        dxf_b64 = str(rpc_res.pop("dxf_b64", "") or "")
        if rpc_res.get("status") == "ok":
          dxf_size = int(rpc_res.get("dxf_size_bytes") or 0)
          remote_dxf_path = str(rpc_res.get("dxf_path") or "")
          if dxf_b64:
            local_dxf.parent.mkdir(parents=True, exist_ok=True)
            local_dxf.write_bytes(base64.b64decode(dxf_b64))
            rpc_res["local_dxf_path"] = str(local_dxf)
          elif dxf_size > 0:
            if remote_dxf_path and os.path.isfile(remote_dxf_path):
              local_dxf.parent.mkdir(parents=True, exist_ok=True)
              if pathlib.Path(remote_dxf_path).resolve() != local_dxf.resolve():
                shutil.copy2(remote_dxf_path, local_dxf)
              rpc_res["local_dxf_path"] = str(local_dxf)
            else:
              return {
                  "status": "error",
                  "ok": False,
                  "error_code": "artifact_exceeds_inline_rpc_limit",
                  "error": (
                      f"Generated AutoCAD DXF ({dxf_size} bytes) exceeded the "
                      f"{_MAX_INLINE_RPC_BYTES // (1024 * 1024)} MiB inline "
                      "RPC transfer limit and could not be copied locally."
                  ),
                  "remote_dxf_path": remote_dxf_path,
                  "dxf_size_bytes": dxf_size,
                  "max_inline_bytes": _MAX_INLINE_RPC_BYTES,
              }
        return rpc_res
      except Exception as exc:  # pylint: disable=broad-exception-caught
        return _autodesk_unavailable_error(
            operation="autodesk_execute_autocad_script",
            detail=f"AutoCAD worker RPC failed: {exc}",
        )

    local_bins = probe.get("local_windows_binaries") or {}
    accore_exe = str(local_bins.get("accoreconsole_exe") or "").strip()
    target_dxf = (
        pathlib.Path(dxf_output_path).expanduser()
        if dxf_output_path.strip()
        else self.work_dir / "AutoCAD_Drawing.dxf"
    )
    if eff_exec_mode == "com" and os.name == "nt":
      try:
        with daemon_http_core.com_sta_context():
          acad_app: Any = None
          doc: Any = None
          try:
            win32com_client = importlib.import_module("win32com.client")
            acad_app = win32com_client.GetActiveObject("AutoCAD.Application")
            doc = acad_app.ActiveDocument
            layers = [
                str(doc.Layers.Item(i).Name)
                for i in range(min(int(doc.Layers.Count), 200))
            ]
            if script_commands.strip():
              expanded_com = _expand_dxf_output_placeholder(
                  script_commands, target_dxf
              )
              doc.SendCommand(expanded_com.rstrip("\r\n") + "\n")
            return {
                "status": "ok",
                "execution_mode": "native_autocad_com",
                "document_name": str(getattr(doc, "Name", "") or ""),
                "document_path": str(getattr(doc, "FullName", "") or ""),
                "layers": layers,
            }
          finally:
            del doc, acad_app
      except Exception as com_exc:  # pylint: disable=broad-exception-caught
        if _is_missing_pywin32_error(com_exc):
          return _autodesk_missing_pywin32_response(
              operation="autodesk_execute_autocad_script",
              detail=f"AutoCAD COM failed: {com_exc}",
          )
        return _autodesk_unavailable_error(
            operation="autodesk_execute_autocad_script",
            detail=f"AutoCAD COM failed: {com_exc}",
        )

    if not accore_exe or not os.path.isfile(accore_exe):
      if local_bins.get("acadlt_exe"):
        return {
            "status": "error",
            "ok": False,
            "error_code": "autocad_lt_no_batch_console",
            "error": (
                "Only AutoCAD LT was detected on this host. AutoCAD LT does "
                "not ship with `accoreconsole.exe` or COM automation."
            ),
            "remediation": (
                "Use full AutoCAD / Mechanical / Electrical / Civil 3D for "
                "`accoreconsole.exe` or COM automation, run AutoLISP inside "
                "AutoCAD LT 2024+, or generate DXF via open-source `ezdxf`."
            ),
        }
      extra_err: dict[str, Any] = {}
      if not _is_external_mode():
        extra_err["adskflex_server"] = CLH_ADSKFLEX_TRIAD
      return _autodesk_unavailable_error(
          operation="autodesk_execute_autocad_script",
          detail="accoreconsole.exe not found on this host",
          extra=extra_err,
      )

    target_dxf.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
      if target_dxf.is_file():
        target_dxf.unlink()
    scr_path = target_dxf.with_suffix(".scr")
    scr_body = _expand_dxf_output_placeholder(
        script_commands.strip() or "QUIT\n", target_dxf
    )
    scr_path.write_text(scr_body + "\n", encoding="utf-8")
    cmd = [accore_exe]
    cleaned_in = input_dwg_path.strip()
    if cleaned_in:
      if not os.path.isfile(cleaned_in):
        return {
            "status": "error",
            "ok": False,
            "error_code": "input_dwg_not_found",
            "error": f"Input DWG not found: {cleaned_in}",
        }
      cmd.extend(["/i", cleaned_in])
    cmd.extend(["/s", str(scr_path)])
    rc, stdout_txt, stderr_txt, guard_err = (
        _run_local_accoreconsole_with_spin_guard(
            cmd,
            cwd=str(target_dxf.parent),
            timeout_s=eff_timeout_s,
            target_dxf=target_dxf,
            scr_path=scr_path,
        )
    )
    if guard_err is not None:
      return guard_err
    if rc != 0:
      return {
          "status": "error",
          "ok": False,
          "error_code": "autocad_script_failed",
          "exit_code": rc,
          "error": (
              stderr_txt.strip()
              or stdout_txt.strip()[-1200:]
              or f"accoreconsole.exe exited with code {rc}."
          ),
          "scr_path": str(scr_path),
      }
    res_payload: dict[str, Any] = {
        "status": "ok",
        "execution_mode": "native_accoreconsole",
        "accoreconsole_exe": accore_exe,
        "input_dwg_path": cleaned_in,
        "dxf_path": str(target_dxf) if target_dxf.is_file() else "",
        "scr_path": str(scr_path),
        "stdout_tail": stdout_txt[-1200:],
    }
    if not _is_external_mode():
      res_payload["adskflex_server"] = CLH_ADSKFLEX_TRIAD
    return res_payload

  def autodesk_optimize_parameters(
      self,
      *,
      parameter_updates_json: str = "{}",
  ) -> dict[str, Any]:
    """Updates user/model parameters in native Fusion or Inventor.

    Preserves exact parameter name casing (with case-insensitive lookup
    fallback inside Fusion/Inventor) and respects caller units or existing
    parameter units (mm, in, deg, or unitless).

    Args:
      parameter_updates_json: JSON object mapping parameter names to numeric
        values or unit/formula expressions.

    Returns:
      Structured result dictionary with before/after parameters and native
      update status.
    """
    before = dict(self.parameters)
    applied: dict[str, Any] = {}
    raw_expressions: dict[str, str] = {}
    failed_updates: dict[str, str] = {}
    if parameter_updates_json.strip():
      try:
        updates = json.loads(parameter_updates_json)
      except ValueError as exc:
        return {
            "status": "error",
            "ok": False,
            "error": f"Invalid JSON in parameter_updates_json: {exc}",
            "parameters_before": before,
            "parameters_after": before,
        }
      if not isinstance(updates, Mapping):
        return {
            "status": "error",
            "ok": False,
            "error": (
                "parameter_updates_json must decode to a JSON object mapping"
                f" parameter names to values; got {type(updates).__name__}."
            ),
            "parameters_before": before,
            "parameters_after": before,
        }
      for k, v in updates.items():
        k_clean = str(k).strip()
        if not k_clean:
          continue
        if isinstance(v, bool):
          failed_updates[k_clean] = f"Boolean value not supported: {v!r}."
          continue
        if isinstance(v, (int, float)):
          val_f = float(v)
          self.parameters[k_clean] = val_f
          applied[k_clean] = val_f
          raw_expressions[k_clean] = str(v)
          continue
        val_str = str(v).strip()
        if re.fullmatch(r"[-+]?\d+(?:\.\d+)?", val_str):
          val_f = float(val_str)
          self.parameters[k_clean] = val_f
          applied[k_clean] = val_f
          raw_expressions[k_clean] = val_str
        elif val_str.startswith("=") and len(val_str) > 1:
          expr_body = val_str[1:].strip()
          self.parameters[k_clean] = expr_body
          applied[k_clean] = expr_body
          raw_expressions[k_clean] = expr_body
        elif re.search(r"[-+]?\d+(?:\.\d+)?", val_str):
          # Unit-qualified value like "45 deg", "2 in", "12.5 mm", or formula.
          self.parameters[k_clean] = val_str
          applied[k_clean] = val_str
          raw_expressions[k_clean] = val_str
        else:
          failed_updates[k_clean] = f"No numeric value found in update {v!r}."

    if failed_updates:
      self.parameters = before
      return {
          "status": "error",
          "ok": False,
          "error": f"Failed parameter updates: {failed_updates}",
          "failed_updates": failed_updates,
          "parameters_before": before,
          "parameters_after": dict(self.parameters),
      }

    fusion_ready = self._is_fusion_fast_online()
    probe: dict[str, Any] = {}
    if not fusion_ready:
      probe = self._probe_environment()
      fusion_ready = bool(
          probe.get("fusion_mcp_online")
          and not self._prefer_inventor_over_fusion(probe)
      )
    if fusion_ready:
      upd_json = json.dumps(raw_expressions)
      script = (
          "import adsk.core, adsk.fusion, json, re\nupdates ="
          f" json.loads({upd_json!r})\napp ="
          " adsk.core.Application.get()\ndesign ="
          " adsk.fusion.Design.cast(app.activeProduct)\nif design is None:\n "
          " raise RuntimeError('No active Fusion design.')\nby_lower ="
          " {}\nfor p in design.allParameters:\n "
          " by_lower[str(p.name).lower()] = p\nupdated = {}\nmissing ="
          " []\nfor name, expr in updates.items():\n  p ="
          " design.allParameters.itemByName(name) or"
          " by_lower.get(name.lower())\n  if p is None:\n   "
          " missing.append(name)\n    continue\n  expr_s = str(expr).strip()\n"
          "  if re.fullmatch(r'[-+]?\\d+(?:\\.\\d+)?', expr_s):\n    unit_s ="
          " str(getattr(p, 'unit', '') or '').strip()\n    if unit_s and"
          " unit_s.lower() not in ('', 'ul', 'unitless'):\n      expr_s ="
          " f'{expr_s} {unit_s}'\n  p.expression = expr_s\n "
          " updated[str(p.name)] ="
          " str(p.expression)\ntl_errors = []\ntry:\n  tl ="
          " design.timeline\n  for i in range(int(tl.count)):\n    item ="
          " tl.item(i)\n    hs = getattr(item, 'healthState', 0)\n    if hs"
          " and int(hs) != 0:\n      tl_errors.append({'index': i, 'name':"
          " str(getattr(item, 'name', '') or f'Item_{i}'), 'health_state':"
          " int(hs), 'error_message': str(getattr(item,"
          " 'errorOrWarningMessage', '') or '')})\nexcept Exception:\n "
          " pass\nprint(json.dumps({'updated': updated, 'missing': missing,"
          " 'timeline_errors': tl_errors}))\n"
      )
      res = self.autodesk_execute_fusion_mcp(
          action="execute_python", python_code=script
      )
      if res.get("status") == "ok":
        parsed_u = (
            res.get("parsed") if isinstance(res.get("parsed"), Mapping) else {}
        )
        updated_cad = (
            dict(parsed_u["updated"])
            if isinstance(parsed_u.get("updated"), Mapping)
            else {}
        )
        missing_cad = (
            list(parsed_u["missing"])
            if isinstance(parsed_u.get("missing"), list)
            else []
        )
        tl_errors = (
            list(parsed_u["timeline_errors"])
            if isinstance(parsed_u.get("timeline_errors"), list)
            else []
        )
        if missing_cad and raw_expressions and not updated_cad:
          self.parameters = before
          return {
              "status": "error",
              "ok": False,
              "error_code": "missing_parameters",
              "error": (
                  "None of the requested parameters exist in the active Fusion"
                  f" design: {missing_cad}"
              ),
              "missing_parameters": missing_cad,
              "parameters_before": before,
              "parameters_after": before,
          }
        if missing_cad:
          _rollback_missing_parameters(self.parameters, before, missing_cad)
        return {
            "status": "ok",
            "execution_mode": "autodesk_fusion_mcp",
            "fusion_mcp_tool": res.get("fusion_mcp_tool", "fusion_mcp_execute"),
            "applied": applied,
            "updated_in_cad": updated_cad,
            "missing_parameters": missing_cad,
            "timeline_errors": tl_errors,
            "timeline_error_count": len(tl_errors),
            "failed_updates": failed_updates,
            "parameters_before": before,
            "parameters_after": dict(self.parameters),
        }
      self.parameters = before
      return res

    if probe.get("windows_worker"):
      try:
        rpc_res = _http_post_worker_rpc(
            int(probe["windows_worker"]["port"]),
            {"action": "optimize_parameters", "updates": raw_expressions},
            timeout_s=60.0,
        )
        if rpc_res.get("status") == "ok":
          updated_cad = (
              dict(rpc_res["updated"])
              if isinstance(rpc_res.get("updated"), Mapping)
              else {}
          )
          missing_cad = (
              list(rpc_res["missing"])
              if isinstance(rpc_res.get("missing"), list)
              else []
          )
          if missing_cad and raw_expressions and not updated_cad:
            self.parameters = before
            return {
                "status": "error",
                "ok": False,
                "error_code": "missing_parameters",
                "error": (
                    "None of the requested parameters exist in the active"
                    f" Inventor document: {missing_cad}"
                ),
                "missing_parameters": missing_cad,
                "parameters_before": before,
                "parameters_after": before,
            }
          if missing_cad:
            _rollback_missing_parameters(self.parameters, before, missing_cad)
          if isinstance(rpc_res.get("parameters_after"), Mapping):
            self.parameters.update(rpc_res["parameters_after"])
          out_inv: dict[str, Any] = {
              "status": "ok",
              "execution_mode": "native_inventor_com",
              "applied": applied,
              "updated_in_cad": updated_cad,
              "missing_parameters": missing_cad,
              "failed_updates": failed_updates,
              "parameters_before": before,
              "parameters_after": dict(self.parameters),
              "result": rpc_res,
          }
          if rpc_res.get("update_error"):
            out_inv["update_error"] = str(rpc_res["update_error"])
          return out_inv
        self.parameters = before
        return rpc_res
      except Exception as exc:  # pylint: disable=broad-exception-caught
        self.parameters = before
        return _autodesk_unavailable_error(
            operation="autodesk_optimize_parameters",
            detail=f"Inventor worker RPC failed: {exc}",
            extra={
                "requested_updates": applied,
                "parameters_before": before,
                "parameters_after": before,
            },
        )

    self.parameters = before
    return _autodesk_unavailable_error(
        operation="autodesk_optimize_parameters",
        detail="no live Autodesk Fusion MCP or Inventor COM session reachable",
        extra={
            "requested_updates": applied,
            "parameters_before": before,
            "parameters_after": before,
        },
    )

  def autodesk_inspect_brep_and_dfm(
      self,
      *,
      file_path: str = "",
      density_g_cm3: float = 2.70,
  ) -> dict[str, Any]:
    """Inspects live Autodesk Fusion or Inventor B-Rep metrology & parameters."""
    fusion_ready = self._is_fusion_fast_online()
    probe: dict[str, Any] = {}
    if not fusion_ready:
      probe = self._probe_environment()
      fusion_ready = bool(
          probe.get("fusion_mcp_online")
          and not self._prefer_inventor_over_fusion(probe)
      )
    if fusion_ready:
      res = self.autodesk_execute_fusion_mcp(
          action="execute_python",
          python_code=_FUSION_INSPECT_SCRIPT,
          read_only=True,
      )
      if res.get("status") == "ok":
        parsed = (
            res.get("parsed") if isinstance(res.get("parsed"), Mapping) else {}
        )
        vol_mm3 = float(parsed.get("volume_mm3") or 0.0)
        area_mm2 = float(
            parsed.get("surface_area_mm2") or parsed.get("area_mm2") or 0.0
        )
        mass_g = float(parsed.get("mass_g") or 0.0)
        if mass_g <= 0.0 and vol_mm3 > 0.0:
          mass_g = round((vol_mm3 / 1000.0) * float(density_g_cm3), 3)
        params_map = (
            dict(parsed["parameters"])
            if isinstance(parsed.get("parameters"), Mapping)
            else {}
        )
        if params_map:
          self.parameters.update(params_map)
        tl_errors = parsed.get("timeline_errors") or []
        solid_cnt = int(parsed.get("solid_count") or 0)
        geometry_metrics = {
            "solid_count": solid_cnt,
            "volume_mm3": round(vol_mm3, 3),
            "surface_area_mm2": round(area_mm2, 3),
            "face_count": int(parsed.get("face_count") or 0),
            "edge_count": int(parsed.get("edge_count") or 0),
            "bounding_box_mm": parsed.get("bounding_box_mm") or {},
            "center_of_mass_mm": parsed.get("center_of_mass_mm"),
        }
        payload = {
            "status": "ok",
            "execution_mode": "autodesk_fusion_mcp",
            "fusion_mcp_tool": res.get("fusion_mcp_tool", "fusion_mcp_execute"),
            "document_name": str(parsed.get("document_name") or ""),
            "doc_type": str(parsed.get("doc_type") or "part"),
            "inspected_file": file_path or self.active_document_path,
            "density_g_cm3": density_g_cm3,
            "mass_g": round(mass_g, 3),
            "geometry_metrics": geometry_metrics,
            "bodies": parsed.get("bodies") or [],
            "components": parsed.get("components") or [],
            "parameters": params_map,
            "parameter_details": parsed.get("parameter_details") or {},
            "timeline_errors": tl_errors,
            "dfm_audit": {
                "solid_body_count": solid_cnt,
                "timeline_error_count": len(tl_errors),
                "valid_solid": solid_cnt > 0 and not tl_errors,
            },
        }
        self.last_metrics = geometry_metrics
        return payload
      return res

    if probe.get("windows_worker"):
      try:
        rpc_res = _http_post_worker_rpc(
            int(probe["windows_worker"]["port"]),
            {"action": "inspect_brep", "density_g_cm3": density_g_cm3},
            timeout_s=60.0,
        )
        if rpc_res.get("status") == "ok":
          if isinstance(rpc_res.get("geometry_metrics"), Mapping):
            self.last_metrics = dict(rpc_res["geometry_metrics"])
          if isinstance(rpc_res.get("parameters"), Mapping):
            self.parameters.update(rpc_res["parameters"])
        return rpc_res
      except Exception as exc:  # pylint: disable=broad-exception-caught
        return _autodesk_unavailable_error(
            operation="autodesk_inspect_brep_and_dfm",
            detail=f"Inventor worker RPC failed: {exc}",
            extra={"inspected_file": file_path or self.active_document_path},
        )

    return _autodesk_unavailable_error(
        operation="autodesk_inspect_brep_and_dfm",
        detail=(
            "cannot inspect"
            f" {file_path or self.active_document_path or 'active model'}"
            " without a live Autodesk Fusion or Inventor session"
        ),
        extra={"inspected_file": file_path or self.active_document_path},
    )

  def autodesk_control_viewport_and_render(
      self,
      *,
      direction: str = "iso_top_right",
      width: int = 1280,
      height: int = 720,
      output_dir: str = "",
      transparent_background: bool = False,
      views: str = "",
  ) -> dict[str, Any]:
    """Captures one or more live viewport PNGs from Autodesk Fusion/Inventor."""
    if views.strip():
      view_list = [v.strip() for v in views.split(",") if v.strip()]
      if len(view_list) > 1:
        captured_views: list[dict[str, Any]] = []
        failed_views: list[dict[str, Any]] = []
        for v_dir in view_list[:12]:
          one = self.autodesk_control_viewport_and_render(
              direction=v_dir,
              width=width,
              height=height,
              output_dir=output_dir,
              transparent_background=transparent_background,
          )
          if one.get("status") == "ok":
            captured_views.append(one)
          elif one.get("status") == "session_busy":
            return one
          else:
            failed_views.append({"direction": v_dir, "error": one.get("error")})
        if captured_views:
          return {
              "status": "ok",
              "source": captured_views[0].get("source", "autodesk_fusion_mcp"),
              "views": captured_views,
              "failed_views": failed_views,
              "file_path": captured_views[0].get("file_path", ""),
              "bytes": sum(int(v.get("bytes") or 0) for v in captured_views),
          }
        if failed_views:
          return {
              "status": "error",
              "ok": False,
              "error": str(
                  failed_views[0].get("error") or "All view captures failed."
              ),
              "failed_views": failed_views,
          }
        return {
            "status": "error",
            "ok": False,
            "error": "No views captured.",
        }
      if view_list:
        direction = view_list[0]

    dir_aliases = {
        "iso": "iso-top-right",
        "isometric": "iso-top-right",
        "home": "iso-top-right",
        "iso_top_right": "iso-top-right",
        "iso_top_left": "iso-top-left",
        "iso_bottom_right": "iso-bottom-right",
        "iso_bottom_left": "iso-bottom-left",
    }
    raw_dir = direction.strip().lower() or "iso_top_right"
    fusion_dir = dir_aliases.get(raw_dir, raw_dir.replace("_", "-"))
    safe_direction = _sanitize_filename_token(raw_dir, "iso_top_right")
    out_folder = (
        pathlib.Path(output_dir).expanduser()
        if output_dir.strip()
        else self.work_dir / "renders"
    )
    png_path = _ensure_within_dir(
        out_folder / f"autodesk_view_{safe_direction}.png", out_folder
    )
    eff_w = max(64, min(4096, int(width)))
    eff_h = max(64, min(4096, int(height)))

    fusion_ready = self._is_fusion_fast_online()
    probe: dict[str, Any] = {}
    if not fusion_ready:
      probe = self._probe_environment()
      fusion_ready = bool(
          probe.get("fusion_mcp_online")
          and not self._prefer_inventor_over_fusion(probe)
      )
    capture_err = "Autodesk Fusion MCP (:27182) and Inventor worker are offline"
    if fusion_ready:
      discovered: dict[str, dict[str, Any]] = {}
      with contextlib.suppress(Exception):
        discovered = self.fusion_client.list_tools(timeout_s=3.0)
      if not discovered or "fusion_mcp_read" in discovered:
        try:
          res = self.fusion_client.call_tool(
              "fusion_mcp_read",
              {
                  "queryType": "screenshot",
                  "width": eff_w,
                  "height": eff_h,
                  "direction": fusion_dir,
                  "transparentBackground": bool(transparent_background),
              },
          )
          modal_err = _extract_fusion_modal_dialog_error(res)
          if modal_err:
            return _build_fusion_modal_dialog_busy_payload(
                modal_err,
                fusion_mcp_tool="fusion_mcp_read",
                raw_result=res,
                extra={"direction": direction},
            )
          for block in res.get("content") or ():
            if isinstance(block, Mapping):
              b64 = str(block.get("data") or "")
              if not b64 and str(block.get("text") or "").startswith("{"):
                obj = json.loads(str(block["text"]))
                b64 = str(
                    obj.get("base64Data")
                    or obj.get("data")
                    or obj.get("image")
                    or ""
                )
              if b64:
                out_folder.mkdir(parents=True, exist_ok=True)
                png_path.write_bytes(base64.b64decode(b64))
                return {
                    "status": "ok",
                    "source": "autodesk_fusion_mcp",
                    "direction": fusion_dir,
                    "file_path": str(png_path),
                    "bytes": png_path.stat().st_size,
                }
          capture_err = (
              "Autodesk Fusion MCP screenshot response contained no PNG data"
          )
        except Exception as exc:  # pylint: disable=broad-exception-caught
          capture_err = f"Autodesk Fusion MCP screenshot failed: {exc}"

      # Fallback via Fusion Python API `activeViewport.saveAsImageFile`.
      with contextlib.suppress(Exception):
        script = (
            "import adsk.core, base64, json, os, tempfile\napp ="
            " adsk.core.Application.get()\nvp ="
            " app.activeViewport\nvp.fit()\ntmp_p ="
            " os.path.join(tempfile.gettempdir(), 'gemcad_fusion_vp.png')\nok"
            f" = bool(vp.saveAsImageFile(tmp_p, {eff_w}, {eff_h}))\nb64 ="
            " ''\nif ok and os.path.isfile(tmp_p):\n  with open(tmp_p, 'rb')"
            " as f:\n    b64 ="
            " base64.b64encode(f.read()).decode('ascii')\nprint(json.dumps({'ok':"
            " ok, 'png_b64': b64}))\n"
        )
        py_res = self.fusion_client.execute_python(script, read_only=True)
        if (
            isinstance(py_res, Mapping)
            and py_res.get("status") == "session_busy"
        ):
          busy_out = dict(py_res)
          busy_out.setdefault("direction", direction)
          return busy_out
        parsed = py_res.get("parsed") if isinstance(py_res, Mapping) else None
        if isinstance(parsed, Mapping) and parsed.get("png_b64"):
          out_folder.mkdir(parents=True, exist_ok=True)
          png_path.write_bytes(base64.b64decode(str(parsed["png_b64"])))
          return {
              "status": "ok",
              "source": "autodesk_fusion_viewport_api",
              "file_path": str(png_path),
              "bytes": png_path.stat().st_size,
          }

    if probe.get("windows_worker"):
      try:
        rpc_res = _http_post_worker_rpc(
            int(probe["windows_worker"]["port"]),
            {
                "action": "render_viewport",
                "direction": direction,
                "width": eff_w,
                "height": eff_h,
            },
            timeout_s=45.0,
        )
        b64 = str(rpc_res.pop("png_b64", "") or "")
        if rpc_res.get("status") == "ok" and b64:
          out_folder.mkdir(parents=True, exist_ok=True)
          png_path.write_bytes(base64.b64decode(b64))
          return {
              "status": "ok",
              "source": "native_inventor_com",
              "file_path": str(png_path),
              "bytes": png_path.stat().st_size,
          }
        if rpc_res.get("error_code") == "needs_pywin32":
          out = dict(rpc_res)
          out.setdefault("operation", "autodesk_control_viewport_and_render")
          out.setdefault("direction", direction)
          return out
        capture_err = str(rpc_res.get("error") or capture_err)
      except Exception as exc:  # pylint: disable=broad-exception-caught
        capture_err = f"Inventor viewport render failed: {exc}"

    return _autodesk_unavailable_error(
        operation="autodesk_control_viewport_and_render",
        error_code="autodesk_viewport_unavailable",
        detail=capture_err,
        extra={"direction": direction},
    )

  def autodesk_export_release_package(
      self,
      *,
      output_dir: str = "",
      part_number: str = "G-ADSK-001",
      revision: str = "A",
      include_stl: bool = False,
  ) -> dict[str, Any]:
    """Exports a native STEP (+ optional STL) release package from Fusion/Inventor."""
    safe_pn = _sanitize_filename_token(part_number, "G-ADSK-001")
    raw_rev = _sanitize_filename_token(revision, "A")
    safe_rev = re.sub(r"^(?i:rev)[_-]?", "", raw_rev) or raw_rev
    if output_dir.strip():
      rel_dir = pathlib.Path(output_dir).expanduser()
    else:
      rel_dir = _ensure_within_dir(
          self.work_dir / f"release_{safe_pn}_{safe_rev}", self.work_dir
      )
    step_p = _ensure_within_dir(
        rel_dir / f"{safe_pn}_Rev{safe_rev}.step", rel_dir
    )
    stl_p = _ensure_within_dir(
        rel_dir / f"{safe_pn}_Rev{safe_rev}.stl", rel_dir
    )
    plm_target = (
        "neutral_step_release"
        if _is_external_mode()
        else "Agile PLM (docs.local)"
    )

    fusion_ready = self._is_fusion_fast_online()
    probe: dict[str, Any] = {}
    if not fusion_ready:
      probe = self._probe_environment()
      fusion_ready = bool(
          probe.get("fusion_mcp_online")
          and not self._prefer_inventor_over_fusion(probe)
      )
    if fusion_ready:
      rel_dir.mkdir(parents=True, exist_ok=True)
      # Fusion 2707+ Python `_NsSanitizedWriter` can truncate single-line
      # stdout payloads well below 1 MiB. Keep inline base64 <= 48 KB raw and
      # fetch larger STEP/STL exports via the Windows worker `fetch_temp_export`
      # RPC (compressed, SHA-256 verified) with read-only slice fallback.
      inline_cap = 48_000
      script = (
          "import adsk.core, adsk.fusion, base64, json, os, tempfile\napp ="
          " adsk.core.Application.get()\ndesign ="
          " adsk.fusion.Design.cast(app.activeProduct)\nif design is None:\n "
          " raise RuntimeError('No active Fusion design to export.')\nem ="
          f" design.exportManager\npreferred_step = {str(step_p)!r}\nexport_dir"
          " = os.path.join(tempfile.gettempdir(),"
          " 'gemcad_fusion_exports')\nos.makedirs(export_dir,"
          " exist_ok=True)\ntarget_step = preferred_step if"
          " os.path.isdir(os.path.dirname(preferred_step)) else"
          " os.path.join(export_dir, os.path.basename(preferred_step))\nopts ="
          " em.createSTEPExportOptions(target_step, design.rootComponent)\nok"
          " = bool(em.execute(opts))\nstep_size = os.path.getsize(target_step)"
          " if os.path.isfile(target_step) else 0\nexists = step_size >"
          f" 0\ninline_cap = {inline_cap}\nstep_b64 = ''\nif exists and"
          " step_size <= inline_cap:\n  with open(target_step, 'rb') as f:\n  "
          "  step_b64 = base64.b64encode(f.read()).decode('ascii')\nstl_b64 ="
          f" ''\nstl_size = 0\ntarget_stl = ''\nif {bool(include_stl)!r}:\n "
          " target_stl = os.path.splitext(target_step)[0] + '.stl'\n  s_opts ="
          " em.createSTLExportOptions(design.rootComponent, target_stl)\n  if"
          " em.execute(s_opts) and os.path.isfile(target_stl):\n    stl_size ="
          " os.path.getsize(target_stl)\n    if 0 < stl_size <= inline_cap and"
          " (step_size + stl_size) <= inline_cap:\n      with open(target_stl,"
          " 'rb') as f:\n        stl_b64 ="
          " base64.b64encode(f.read()).decode('ascii')\nprint(json.dumps({'exported':"
          " ok and exists, 'remote_step_path': target_step, 'step_size_bytes':"
          " step_size, 'step_b64': step_b64, 'remote_stl_path': target_stl,"
          " 'stl_size_bytes': stl_size, 'stl_b64': stl_b64}))\n"
      )
      res = self.autodesk_execute_fusion_mcp(
          action="execute_python", python_code=script
      )
      if res.get("status") == "session_busy":
        busy_out = dict(res)
        busy_out.setdefault("part_number", safe_pn)
        busy_out.setdefault("revision", safe_rev)
        return busy_out
      parsed = (
          res.get("parsed") if isinstance(res.get("parsed"), Mapping) else {}
      )
      transfer_mode = ""
      stl_fresh = False
      if res.get("status") == "ok":
        exported_ok = bool(parsed.get("exported"))
        remote_step = str(parsed.get("remote_step_path") or "")
        remote_stl = str(parsed.get("remote_stl_path") or "")
        step_size_reported = int(parsed.get("step_size_bytes") or 0)
        stl_size_reported = int(parsed.get("stl_size_bytes") or 0)
        step_chunk_failed = False
        stl_chunk_failed = False
        step_written_in_place = (
            exported_ok
            and bool(remote_step)
            and os.path.isfile(remote_step)
            and pathlib.Path(remote_step).resolve() == step_p.resolve()
        )
        transfer_mode = "local_in_place" if step_written_in_place else ""
        if exported_ok and not step_written_in_place:
          if parsed.get("step_b64"):
            step_p.write_bytes(base64.b64decode(str(parsed["step_b64"])))
            transfer_mode = "inline_base64"
          elif remote_step and os.path.isfile(remote_step):
            shutil.copy2(remote_step, step_p)
            transfer_mode = "local_copy"
          elif remote_step and step_size_reported > 0:
            fetched = False
            if step_size_reported <= _FUSION_CHUNKED_EXPORT_MAX_BYTES:
              fetched = self._fetch_remote_fusion_export_via_worker(
                  step_p.name, step_p
              )
              if fetched:
                transfer_mode = "worker_compressed"
            if not fetched:
              fetched = self._fetch_remote_fusion_file_chunked(
                  remote_step,
                  step_size_reported,
                  step_p,
                  max_bytes=_FUSION_CHUNKED_EXPORT_MAX_BYTES,
              )
              if fetched:
                transfer_mode = "chunked_python"
            step_chunk_failed = not fetched
        stl_written_in_place = (
            exported_ok
            and stl_size_reported > 0
            and bool(remote_stl)
            and os.path.isfile(remote_stl)
            and pathlib.Path(remote_stl).resolve() == stl_p.resolve()
        )
        stl_fresh = stl_written_in_place
        if include_stl and exported_ok and not stl_written_in_place:
          if parsed.get("stl_b64"):
            stl_p.write_bytes(base64.b64decode(str(parsed["stl_b64"])))
            stl_fresh = True
          elif (
              remote_stl
              and stl_size_reported > 0
              and os.path.isfile(remote_stl)
          ):
            shutil.copy2(remote_stl, stl_p)
            stl_fresh = True
          elif remote_stl and stl_size_reported > 0:
            fetched_stl = False
            if stl_size_reported <= _FUSION_CHUNKED_EXPORT_MAX_BYTES:
              fetched_stl = self._fetch_remote_fusion_export_via_worker(
                  stl_p.name, stl_p
              )
            if not fetched_stl:
              fetched_stl = self._fetch_remote_fusion_file_chunked(
                  remote_stl,
                  stl_size_reported,
                  stl_p,
                  max_bytes=_FUSION_CHUNKED_EXPORT_MAX_BYTES,
              )
            stl_fresh = fetched_stl
            stl_chunk_failed = not fetched_stl
        max_mib = _FUSION_CHUNKED_EXPORT_MAX_BYTES // (1024 * 1024)
        if step_chunk_failed or (
            not transfer_mode
            and (
                step_size_reported > _FUSION_CHUNKED_EXPORT_MAX_BYTES
                or exported_ok
            )
        ):
          exceeds_cap = step_size_reported > _FUSION_CHUNKED_EXPORT_MAX_BYTES
          if exceeds_cap:
            err_code = "artifact_exceeds_chunked_export_limit"
            err_msg = (
                f"Fusion STEP export ({step_size_reported} bytes) exceeded the"
                f" {max_mib} MiB transfer limit; retrieve it directly from the"
                " remote host."
            )
          else:
            err_code = "chunked_export_transfer_failed"
            err_msg = (
                f"Transfer of Fusion STEP export ({remote_step},"
                f" {step_size_reported} bytes) failed; retrieve it directly"
                " from the remote host."
            )
          return {
              "status": "error",
              "ok": False,
              "error_code": err_code,
              "error": err_msg,
              "remote_step_path": remote_step,
              "step_size_bytes": step_size_reported,
              "max_chunked_bytes": _FUSION_CHUNKED_EXPORT_MAX_BYTES,
              "part_number": safe_pn,
              "revision": safe_rev,
          }
        if include_stl and stl_chunk_failed:
          stl_exceeds = stl_size_reported > _FUSION_CHUNKED_EXPORT_MAX_BYTES
          if stl_exceeds:
            stl_code = "artifact_exceeds_chunked_export_limit"
            stl_msg = (
                f"Fusion STL export ({stl_size_reported} bytes) exceeded the"
                f" {max_mib} MiB transfer limit; retrieve it directly from the"
                " remote host."
            )
          else:
            stl_code = "chunked_export_transfer_failed"
            stl_msg = (
                f"Transfer of Fusion STL export ({remote_stl},"
                f" {stl_size_reported} bytes) failed (limit: {max_mib} MiB)."
            )
          return {
              "status": "error",
              "ok": False,
              "error_code": stl_code,
              "error": stl_msg,
              "remote_stl_path": remote_stl,
              "stl_size_bytes": stl_size_reported,
              "step_path": str(step_p) if step_p.is_file() else "",
              "max_chunked_bytes": _FUSION_CHUNKED_EXPORT_MAX_BYTES,
              "part_number": safe_pn,
              "revision": safe_rev,
          }
      if (
          res.get("status") == "ok"
          and bool(transfer_mode)
          and step_p.is_file()
          and step_p.stat().st_size > 0
      ):
        raw = step_p.read_bytes()
        step_sha = hashlib.sha256(raw).hexdigest()
        artifacts = [{
            "name": step_p.name,
            "path": str(step_p),
            "size_bytes": len(raw),
            "sha256": step_sha,
        }]
        if (
            include_stl
            and stl_fresh
            and stl_p.is_file()
            and stl_p.stat().st_size > 0
        ):
          raw_stl = stl_p.read_bytes()
          artifacts.append({
              "name": stl_p.name,
              "path": str(stl_p),
              "size_bytes": len(raw_stl),
              "sha256": hashlib.sha256(raw_stl).hexdigest(),
          })
        manifest = {
            "status": "ok",
            "execution_mode": "autodesk_fusion_mcp",
            "part_number": safe_pn,
            "revision": safe_rev,
            "plm_target": plm_target,
            "step_path": str(step_p),
            "step_size_bytes": len(raw),
            "sha256": step_sha,
            "transfer_mode": transfer_mode,
            "parameters": dict(self.parameters),
            "artifacts": artifacts,
        }
        manifest_p = rel_dir / "release_manifest.json"
        manifest_p.write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )
        manifest["manifest_path"] = str(manifest_p)
        return manifest
      return _autodesk_unavailable_error(
          operation="autodesk_export_release_package",
          error_code="autodesk_export_failed",
          detail=(
              str(res.get("error") or "")
              or "Fusion native STEP export did not produce a non-empty STEP file"
          ),
          extra={"part_number": safe_pn, "revision": safe_rev},
      )

    if probe.get("windows_worker"):
      try:
        rpc_res = _http_post_worker_rpc(
            int(probe["windows_worker"]["port"]),
            {
                "action": "export_release",
                "part_number": safe_pn,
                "revision": safe_rev,
                "include_stl": include_stl,
            },
            timeout_s=90.0,
        )
        step_b64 = str(rpc_res.pop("step_b64", "") or "")
        stl_b64 = str(rpc_res.pop("stl_b64", "") or "")
        if rpc_res.get("status") != "ok":
          if rpc_res.get("error_code") == "needs_pywin32":
            out = dict(rpc_res)
            out.setdefault("operation", "autodesk_export_release_package")
            out.setdefault("part_number", safe_pn)
            out.setdefault("revision", safe_rev)
            return out
          return _autodesk_unavailable_error(
              operation="autodesk_export_release_package",
              error_code="autodesk_export_failed",
              detail=str(
                  rpc_res.get("error") or "Inventor release export failed"
              ),
              extra={"part_number": safe_pn, "revision": safe_rev},
          )
        remote_step = str(rpc_res.get("step_path") or "")
        remote_stl = str(rpc_res.get("stl_path") or "")
        raw: bytes | None = None
        if step_b64:
          rel_dir.mkdir(parents=True, exist_ok=True)
          raw = base64.b64decode(step_b64)
          step_p.write_bytes(raw)
        elif remote_step and os.path.isfile(remote_step):
          rel_dir.mkdir(parents=True, exist_ok=True)
          if pathlib.Path(remote_step).resolve() != step_p.resolve():
            shutil.copy2(remote_step, step_p)
          raw = step_p.read_bytes()
        else:
          step_size_reported = int(rpc_res.get("step_size_bytes") or 0)
          return {
              "status": "error",
              "ok": False,
              "error_code": "artifact_exceeds_inline_rpc_limit",
              "error": (
                  f"Inventor STEP export ({step_size_reported} bytes) exceeded "
                  f"the {_MAX_INLINE_RPC_BYTES // (1024 * 1024)} MiB inline "
                  "RPC transfer limit; retrieve it directly from the Windows "
                  "worker host."
              ),
              "remote_step_path": remote_step,
              "step_size_bytes": step_size_reported,
              "max_inline_bytes": _MAX_INLINE_RPC_BYTES,
              "part_number": safe_pn,
              "revision": safe_rev,
          }
        artifacts = [{
            "name": step_p.name,
            "path": str(step_p),
            "size_bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
        }]
        if include_stl:
          raw_stl: bytes | None = None
          if stl_b64:
            raw_stl = base64.b64decode(stl_b64)
            stl_p.write_bytes(raw_stl)
          elif remote_stl and os.path.isfile(remote_stl):
            if pathlib.Path(remote_stl).resolve() != stl_p.resolve():
              shutil.copy2(remote_stl, stl_p)
            raw_stl = stl_p.read_bytes()
          if raw_stl is not None:
            artifacts.append({
                "name": stl_p.name,
                "path": str(stl_p),
                "size_bytes": len(raw_stl),
                "sha256": hashlib.sha256(raw_stl).hexdigest(),
            })
        manifest = {
            "status": "ok",
            "execution_mode": "native_inventor_com",
            "part_number": safe_pn,
            "revision": safe_rev,
            "plm_target": plm_target,
            "step_path": str(step_p),
            "step_size_bytes": len(raw),
            "sha256": artifacts[0]["sha256"],
            "parameters": dict(self.parameters),
            "artifacts": artifacts,
        }
        manifest_p = rel_dir / "release_manifest.json"
        manifest_p.write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )
        manifest["manifest_path"] = str(manifest_p)
        return manifest
      except Exception as exc:  # pylint: disable=broad-exception-caught
        return _autodesk_unavailable_error(
            operation="autodesk_export_release_package",
            error_code="autodesk_export_failed",
            detail=f"Inventor release export failed: {exc}",
            extra={"part_number": safe_pn, "revision": safe_rev},
        )

    return _autodesk_unavailable_error(
        operation="autodesk_export_release_package",
        error_code="autodesk_export_failed",
        detail=(
            "no live Autodesk Fusion MCP or Inventor COM session reachable for"
            " native STEP export"
        ),
        extra={"part_number": part_number, "revision": revision},
    )

  def as_gemcad_tool_list(self) -> tuple[Callable[..., Any], ...]:
    """Returns the 12 Autodesk MCP tool methods for GemCAD registration."""
    return (
        self.autodesk_session_info,
        self.autodesk_entitlement_audit,
        self.autodesk_list_windows_sessions_and_projects,
        self.autodesk_attach_or_open_project,
        self.autodesk_new_or_open_document,
        self.autodesk_execute_fusion_mcp,
        self.autodesk_execute_inventor_com,
        self.autodesk_execute_autocad_script,
        self.autodesk_optimize_parameters,
        self.autodesk_inspect_brep_and_dfm,
        self.autodesk_control_viewport_and_render,
        self.autodesk_export_release_package,
    )

  def _ensure_lease(self) -> int:
    """Returns the active worker port when leased, or the first configured port."""
    if self.leased_port > 0:
      return self.leased_port
    if self.worker_ports:
      self.leased_slot = 0
      self.leased_port = int(self.worker_ports[0])
    return self.leased_port

  def close(self) -> None:
    """Releases any held session resources."""
    self.fusion_client.reset_session()
    self.leased_slot = -1
    self.leased_port = 0


def build_autodesk_customization_spec(
    session: AutodeskStatefulSession,
) -> Any:
  """Builds the 12-tool Antigravity `CustomizationSpec` for `AutodeskStatefulSession`."""
  tools_list: tuple[Callable[..., Any], ...] = (
      session.autodesk_session_info,
      session.autodesk_entitlement_audit,
      session.autodesk_list_windows_sessions_and_projects,
      session.autodesk_attach_or_open_project,
      session.autodesk_new_or_open_document,
      session.autodesk_execute_fusion_mcp,
      session.autodesk_execute_inventor_com,
      session.autodesk_execute_autocad_script,
      session.autodesk_optimize_parameters,
      session.autodesk_inspect_brep_and_dfm,
      session.autodesk_control_viewport_and_render,
      session.autodesk_export_release_package,
  )
  spec_cls = (
      getattr(types, "CustomizationSpec", None)
      if types is not None
      else _FallbackCustomizationSpec
  )
  if spec_cls is None:
    spec_cls = _FallbackCustomizationSpec
  return spec_cls(
      provider_name="autodesk_tools",
      tools=tools_list,
      strict_argument_validation=False,
      function_call_timeout_seconds=_resolve_function_call_timeout_seconds(),
  )
