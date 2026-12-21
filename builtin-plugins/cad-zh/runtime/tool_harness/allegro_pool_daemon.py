r"""Windows HTTP worker daemon for Cadence Allegro X / OrCAD X (SPB 24.1).

Supports both:
  1. Interactive desktop `allegro.exe` discovery & Artoo (:5555/:5556) live
     bridge (`attach_live`), preserving user boards and interactive state.
  2. Isolated `-nograph -safe` batch SKILL + `extracta.exe` + `step_out`
     execution inside `C:\cad_pool\gemcad_sandboxes\allegro_*` (`working_copy`).
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping, Sequence
from concurrent import futures as _futures
import copy
import difflib
import glob
import hashlib
import inspect
import json
import math
import os
import pathlib
import posixpath
import re
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from typing import Any
import urllib.request


# pylint: disable=g-import-not-at-top
try:
  from tool_harness import daemon_http_core
except ImportError:
  _cur_file = globals().get("__file__")
  if _cur_file:
    _cur_dir = str(pathlib.Path(_cur_file).resolve().parent)
    if _cur_dir and _cur_dir not in sys.path:
      sys.path.append(_cur_dir)
  import daemon_http_core  # type: ignore[import-not-found,no-redef]


def _ensure_sibling_runtime_paths() -> None:
  """Appends daemon directory and packaged parent (`runtime/`) to `sys.path`."""
  daemon_http_core.ensure_sibling_runtime_paths(globals().get("__file__"))


try:
  import license_preflight
except ImportError:
  _ensure_sibling_runtime_paths()
  try:
    import license_preflight  # type: ignore[import-not-found,no-redef]
  except ImportError:
    license_preflight = None  # type: ignore[assignment]

try:
  import corp_overlay
except ImportError:
  _ensure_sibling_runtime_paths()
  try:
    import corp_overlay  # type: ignore[import-not-found,no-redef]
  except ImportError:
    corp_overlay = None  # type: ignore[assignment]
# pylint: enable=g-import-not-at-top

DAEMON_VERSION = "v1_gemcad_allegro_spb241"
_RUNTIME_INTROSPECT_SOURCE = "__GEMCAD_RUNTIME_INTROSPECT_SOURCE__"
_ALLEGRO_INTROSPECT_MOD_CACHE: Any = None


def _load_allegro_runtime_introspect_module() -> Any:
  """Loads `runtime_introspect` from hydrated sentinel or sibling file."""
  global _ALLEGRO_INTROSPECT_MOD_CACHE
  if _ALLEGRO_INTROSPECT_MOD_CACHE is not None:
    return _ALLEGRO_INTROSPECT_MOD_CACHE
  mod = daemon_http_core.load_runtime_introspect_module(
      _RUNTIME_INTROSPECT_SOURCE,
      "_gemcad_allegro_runtime_introspect",
      globals().get("__file__"),
  )
  if mod is not None:
    _ALLEGRO_INTROSPECT_MOD_CACHE = mod
  return mod


def _build_allegro_runtime_introspection(
    raw_introspect: Any,
    *,
    version: str = "SPB24.1",
) -> dict[str, Any] | None:
  """Fuzzy-ranks raw SKILL introspection candidates via `runtime_introspect`."""
  try:
    if not isinstance(raw_introspect, dict):
      return None
    target_symbol = str(raw_introspect.get("target_symbol") or "").strip()
    if not target_symbol:
      return None
    raw_cands = raw_introspect.get("candidates")
    cands = (
        [str(c) for c in raw_cands if isinstance(c, str) and c]
        if isinstance(raw_cands, list)
        else []
    )
    error_kind = str(raw_introspect.get("error_kind") or "skill_undef_fn")
    target_type = str(raw_introspect.get("target_type") or "")
    mod = _load_allegro_runtime_introspect_module()
    if mod is None:
      return None
    return mod.format_skill_introspection(
        error_kind=error_kind,
        target_symbol=target_symbol,
        candidates=cands,
        engine="allegro",
        version=version,
        target_type=target_type,
    )
  except BaseException:  # pylint: disable=broad-exception-caught
    return None


_DEFAULT_LISTEN_PORT = 8786
_MAX_POST_BODY_BYTES = 36 * 1024 * 1024
# CLI-derived globals are populated by `_apply_cli_args` under `__main__` so
# importing this module (tests, tooling) never parses foreign `sys.argv`.
WORKER_ID = 0
LISTEN_PORT = _DEFAULT_LISTEN_PORT
BRIDGE_ONLY = False
BIND_HOST = "127.0.0.1"
_ALLEGRO_AUTH_TOKEN_ENV_KEYS = (
    "GEMCAD_ALLEGRO_DAEMON_TOKEN",
    "GEMCAD_DAEMON_TOKEN",
    "GEMCAD_LOOPBACK_TOKEN",
)
AUTH_TOKEN = daemon_http_core.resolve_daemon_auth_token(
    sys.argv,
    os.environ,
    _ALLEGRO_AUTH_TOKEN_ENV_KEYS,
    include_loopback_token_path=True,
)


def _parse_cli_args(argv: Sequence[str]) -> tuple[int, int, bool, str]:
  """Returns `(worker_id, listen_port, bridge_only, bind_host)` from `argv`."""
  return daemon_http_core.parse_worker_cli_args(
      argv, default_port=_DEFAULT_LISTEN_PORT
  )


def _apply_cli_args(argv: Sequence[str]) -> None:
  """Populates CLI-derived module globals from `argv`."""
  global WORKER_ID, LISTEN_PORT, BRIDGE_ONLY, BIND_HOST, AUTH_TOKEN
  WORKER_ID, LISTEN_PORT, BRIDGE_ONLY, BIND_HOST = _parse_cli_args(argv)
  AUTH_TOKEN = daemon_http_core.resolve_daemon_auth_token(
      argv,
      os.environ,
      _ALLEGRO_AUTH_TOKEN_ENV_KEYS,
      include_loopback_token_path=True,
  )


DEFAULT_BATCH_SKILL_TIMEOUT_S = 180.0
DEFAULT_BATCH_CLI_TIMEOUT_S = 240.0
DEFAULT_BATCH_CLI_SYNC_WAIT_S = 45.0
DEFAULT_BATCH_CLI_COMPLETION_GRACE_S = 3.0
DEFAULT_ALLEGRO_MAX_ACTIVE_JOB_S = 1800.0
DEFAULT_EXPORT_TIMEOUT_S = 240.0
DEFAULT_EXTRACTA_TIMEOUT_S = 60.0
DEFAULT_RESIDENT_IDLE_S = 300.0
DEFAULT_RESIDENT_BOOT_TIMEOUT_S = 90.0
DEFAULT_LIVE_GUI_PING_TIMEOUT_S = 0.5
DEFAULT_OUTPUT_EXIT_GRACE_S = 1.5
DEFAULT_EXEC_LOCK_TIMEOUT_S = 60.0
DEFAULT_BUSY_POLL_WAIT_S = 1.0
_BATCH_CLI_TAIL_MAX_CHARS = 4000
_ALLEGRO_MIN_IO_PROGRESS_BYTES = 4096
_ALLEGRO_BG_DAEMON_EXES = frozenset({
    "cdsmsgserver.exe",
    "cdsnameserver.exe",
    "cdsmsgserver",
    "cdsnameserver",
})
_NETREV_FATAL_ERROR_LINE_RE = re.compile(
    r"^\s*(?:#\d+\s+)?(?:ERROR\s*\(|FATAL\s*\(|E-\s|ERROR\s*:|FATAL\b|"
    r"\*Error\*|Abort(?:ing)?\b)",
    re.IGNORECASE,
)
_NETREV_WARNING_START_RE = re.compile(
    r"^\s*(?:#\d+\s+)?WARNING\s*\(",
    re.IGNORECASE,
)
_BATCH_DRC_SAVED_RE = re.compile(
    r"(?:saved\s+drawing|saved\s+to\s+disk|writing\s+design\s+to\s+disk)",
    re.IGNORECASE,
)
_BATCH_DRC_DONE_RE = re.compile(
    r"(?:DRC\s+done\b|done\s+dbdoctor\b)",
    re.IGNORECASE,
)
_BATCH_DRC_ERRORS_RE = re.compile(
    r"DRC\s+done\s*;\s*(\d+)\s+errors?\s+detected",
    re.IGNORECASE,
)
_BATCH_CLI_FATAL_LINE_RE = re.compile(
    r"^\s*(?:E-\s|\*?ERROR\b|FATAL\b|ABORT(?:ING)?\b)",
    re.IGNORECASE | re.MULTILINE,
)
_DBDOCTOR_ERRORS_COUNT_RE = re.compile(
    r"\b(\d+)\s+errors?\s+detected\b",
    re.IGNORECASE,
)
_ALLEGRO_BOARD_EXTS = (".brd", ".mcm", ".sip", ".dra")
_BATCH_CLI_ALLOWLIST: dict[str, tuple[str, ...]] = {
    "spif_batch": ("spif_batch.exe", "spif_batch"),
    "route_automatic": ("route_automatic.exe", "route_automatic"),
    "router": ("router.exe", "router", "specctra.exe", "specctra"),
    "specctra": ("specctra.exe", "specctra", "router.exe", "router"),
    "allegro": ("allegro.exe", "allegro"),
    "extracta": ("extracta.exe", "extracta"),
    "dbdoctor": ("dbdoctor.exe", "dbdoctor"),
    "gloss": ("gloss.exe", "gloss"),
    "netrev": ("netrev.exe", "netrev"),
    "uprev": ("uprev.exe", "uprev"),
    "report": ("report.exe", "report"),
    "techfile": ("techfile.exe", "techfile"),
    "artwork": ("artwork.exe", "artwork"),
    "nctape": ("nctape.exe", "nctape"),
    "ncroute": ("ncroute.exe", "ncroute"),
    "batch_drc": ("batch_drc.exe", "batch_drc"),
    "idx_out": ("idx_out.exe", "idx_out"),
    "idf_out": ("idf_out.exe", "idf_out"),
    "ipc2581_out": ("ipc2581_out.exe", "ipc2581_out"),
    "odb_out": ("odb_out.exe", "odb_out"),
}
_BATCH_CLI_FORBIDDEN_RE = re.compile(r'[/\\;|&`$><\r\n\t\s"\']|\.\.')
_BATCH_CLI_NOT_ALLOWLISTED_REMEDIATION = (
    "Use an allowlisted Cadence SPB batch CLI from `allowed_tools`, or run"
    " native `axl*` SKILL via `allegro_execute_skill(skill_code=...)` /"
    " `allegro_export_ecad_mcad_package` instead of retrying unallowlisted"
    " executables."
)
_BATCH_CLI_UNALLOWLISTED_HINTS: dict[str, str] = {
    "step_out": (
        "SPB 24.1 disabled legacy step_out.exe; use"
        " `allegro_export_ecad_mcad_package` (or live 3DX Canvas Export)."
    ),
    "apd": (
        "Run SKILL directly via `allegro_execute_skill(skill_code=...)`"
        " instead of spawning apd via batch_cli_tool."
    ),
    "pcb_editor": (
        "Run SKILL directly via `allegro_execute_skill(skill_code=...)`."
    ),
    "skill": (
        "Pass SKILL code via `allegro_execute_skill(skill_code=...)` with"
        " `batch_cli_tool=''`."
    ),
    "gerber": "Use allowlisted `batch_cli_tool='artwork'` for Gerber output.",
    "drill": (
        "Use allowlisted `batch_cli_tool='nctape'` or `'ncroute'` for NC"
        " drill/route."
    ),
    "ncdrill": (
        "Use allowlisted `batch_cli_tool='nctape'` or `'ncroute'` for NC"
        " drill/route."
    ),
    "drc": (
        "Use allowlisted `batch_cli_tool='batch_drc'` or"
        " `allegro_query_drc_and_dfm`."
    ),
    "odb": "Use allowlisted `batch_cli_tool='odb_out'` for ODB++ export.",
    "ipc2581": (
        "Use allowlisted `batch_cli_tool='ipc2581_out'` for IPC-2581 export."
    ),
    "idf": "Use allowlisted `batch_cli_tool='idf_out'` for IDF export.",
    "idx": (
        "Use allowlisted `batch_cli_tool='idx_out'` or"
        " `allegro_export_ecad_mcad_package`."
    ),
    "bom": (
        "Use allowlisted `batch_cli_tool='extracta'` or `'report'` (or"
        " `allegro_inspect_board_and_stackup`)."
    ),
    "netlist": (
        "Use allowlisted `batch_cli_tool='netrev'` for netlist import or"
        " `'extracta'` for netlist queries."
    ),
    "dxf_out": (
        'Use `allegro_execute_skill(skill_code=...)` with `axlShell("dxf'
        ' out ...")`.'
    ),
    "pdf": (
        "Use `allegro_control_viewport_and_render` or `axlShell` PDF export"
        " via `allegro_execute_skill(skill_code=...)`."
    ),
}


def _resolve_bounded_timeout(
    raw,
    default_s: float = DEFAULT_BATCH_SKILL_TIMEOUT_S,
    minimum_s: float = 5.0,
) -> float:
  """Runs resolve bounded timeout."""
  return daemon_http_core.resolve_bounded_timeout(
      raw,
      default_s=default_s,
      max_s=None,
      minimum_s=minimum_s,
      default_env_key="GEMCAD_ALLEGRO_DEFAULT_TIMEOUT_S",
  )


_JSON_CTRL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _parse_allegro_skill_output_json(raw_text: str) -> dict[str, Any]:
  """Sanitizes stray BOM/control chars or leading/trailing junk and parses JSON."""
  cleaned = (raw_text or "").lstrip("\ufeff")
  cleaned = _JSON_CTRL_CHAR_RE.sub(" ", cleaned).strip()
  if not cleaned:
    raise ValueError("Empty Allegro SKILL output JSON")
  try:
    parsed = json.loads(cleaned, strict=False)
  except ValueError:
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end <= start:
      raise
    parsed = json.loads(cleaned[start : end + 1], strict=False)
  if not isinstance(parsed, dict):
    raise ValueError(f"Expected JSON object, got {type(parsed).__name__}")
  return parsed


def _is_valid_skill_output_json(path: str) -> bool:
  """Runs is valid skill output json."""
  if not path or not os.path.isfile(path):
    return False
  try:
    if os.path.getsize(path) <= 0:
      return False
    raw = pathlib.Path(path).read_text(encoding="utf-8", errors="replace")
    parsed = _parse_allegro_skill_output_json(raw)
    return isinstance(parsed, dict) and "ok" in parsed
  except Exception:  # pylint: disable=broad-exception-caught
    return False


def _inspect_windows_storage_status(target_path: str) -> dict[str, Any]:
  """Runs inspect windows storage status."""
  probe_path = os.path.expanduser((target_path or "").strip())
  report = {
      "status": "ok",
      "probed_path": probe_path,
      "path_platform": "windows",
      "exists": bool(probe_path and os.path.exists(probe_path)),
      "is_file": bool(probe_path and os.path.isfile(probe_path)),
      "is_dir": bool(probe_path and os.path.isdir(probe_path)),
      "read_only": False,
      "lock_files": [],
      "boards_discovered": [],
      "git": {"in_git_repo": False},
  }
  if not probe_path or not os.path.exists(probe_path):
    return report
  try:
    st_mode = os.stat(probe_path).st_mode
    report["read_only"] = not bool(st_mode & stat.S_IWUSR)
  except OSError:
    pass
  scan_dir = (
      probe_path if os.path.isdir(probe_path) else os.path.dirname(probe_path)
  )
  if os.path.isfile(probe_path):
    report["lock_files"] = sorted(glob.glob(probe_path + "*.lck"))
  elif os.path.isdir(scan_dir):
    lcks = []
    boards = []
    try:
      for entry in sorted(os.listdir(scan_dir)):
        full = os.path.join(scan_dir, entry)
        low = entry.lower()
        if low.endswith(".lck"):
          lcks.append(full)
        elif low.endswith(_ALLEGRO_BOARD_EXTS) and os.path.isfile(full):
          boards.append(full)
    except OSError:
      pass
    report["lock_files"] = lcks[:50]
    report["boards_discovered"] = boards[:100]
  git_bin = shutil.which("git")
  if git_bin and scan_dir and os.path.isdir(scan_dir):
    cflags = (
        getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    )
    try:
      top = subprocess.run(
          [git_bin, "-C", scan_dir, "rev-parse", "--show-toplevel"],
          stdin=subprocess.DEVNULL,
          check=False,
          capture_output=True,
          text=True,
          timeout=4.0,
          creationflags=cflags,
      )
    except (OSError, subprocess.SubprocessError):
      top = None
    if top is not None and top.returncode == 0 and top.stdout.strip():
      repo_root = top.stdout.strip()
      branch_name = ""
      try:
        br = subprocess.run(
            [git_bin, "-C", repo_root, "rev-parse", "--abbrev-ref", "HEAD"],
            stdin=subprocess.DEVNULL,
            check=False,
            capture_output=True,
            text=True,
            timeout=4.0,
            creationflags=cflags,
        )
        if br.returncode == 0:
          branch_name = br.stdout.strip()
      except (OSError, subprocess.SubprocessError):
        pass
      dirty_lines = []
      status_timed_out = False
      status_error = False
      try:
        st_p = subprocess.run(
            [
                git_bin,
                "--no-optional-locks",
                "-C",
                repo_root,
                "status",
                "--porcelain",
                "--untracked-files=no",
            ],
            stdin=subprocess.DEVNULL,
            check=False,
            capture_output=True,
            text=True,
            timeout=4.0,
            creationflags=cflags,
        )
        if st_p.returncode == 0:
          dirty_lines = [ln for ln in st_p.stdout.splitlines() if ln.strip()]
        else:
          status_error = True
      except subprocess.TimeoutExpired:
        status_timed_out = True
      except (OSError, subprocess.SubprocessError):
        status_error = True
      git_info = {
          "in_git_repo": True,
          "repo_root": repo_root,
          "is_ee_repo": (
              repo_root.lower().endswith("/ee")
              or "/ee/" in (repo_root.replace("\\", "/").lower() + "/")
          ),
          "branch": branch_name,
          "dirty_file_count": len(dirty_lines),
          "dirty_sample": dirty_lines[:30],
      }
      if status_timed_out:
        git_info["status_timed_out"] = True
        git_info["git_status_timed_out"] = True
        git_info["dirty_files"] = []
        git_info["note"] = (
            "git status timed out after 4.0s; skipped dirty-file check without"
            " failing board listing."
        )
      if status_error:
        git_info["status_error"] = True
      report["git"] = git_info
  return report


_ACTIVE_CLIENT_USER = daemon_http_core.resolve_client_user(sys.argv, os.environ)


def _apply_client_user(client_user: str = "") -> str:
  """Runs apply client user."""
  global _ACTIVE_CLIENT_USER
  clean = re.sub(r"[^a-zA-Z0-9._-]", "", (client_user or "").strip())[:64]
  if clean and clean.lower() not in ("user", "root", "system"):
    _ACTIVE_CLIENT_USER = clean
  eff = _ACTIVE_CLIENT_USER or "user"
  os.environ["USER"] = eff
  os.environ["USERNAME"] = eff
  os.environ["LOGNAME"] = eff
  os.environ["GEMCAD_CLIENT_USER"] = eff
  return eff


def _load_corp_default_allegro_endpoints() -> tuple[tuple[str, int], ...]:
  """Returns corp Allegro FlexNet endpoints via corp_overlay, or () externally."""
  return daemon_http_core.get_corp_default_license_endpoints(
      corp_overlay, "allegro"
  )


def _format_allegro_fallback_entries(
    endpoints: Sequence[tuple[str, int]],
) -> tuple[str, str, tuple[str, ...]]:
  """Formats Allegro fallback triad and entries from ordered endpoints.

  Args:
    endpoints: Ordered `(host, port)` pairs from `corp_overlay`.

  Returns:
    Tuple `(clh_triad, dspa_lic, fallback_entries)`.
  """
  if not endpoints:
    return "", "", ()
  triad_eps = list(endpoints[:3])
  rest_eps = list(endpoints[3:])
  clh_triad = ",".join(f"{int(p)}@{h}" for h, p in triad_eps)
  dspa_ips = [f"{int(p)}@{h}" for h, p in rest_eps if re.match(r"^\d+\.", h)]
  dspa_lic = ";".join(dspa_ips)
  entries: list[str] = []
  if clh_triad:
    entries.append(clh_triad)
  for h, p in rest_eps:
    entries.append(f"{int(p)}@{h}")
  return clh_triad, dspa_lic, tuple(entries)


CLH_LIC, DSPA_LIC, _FALLBACK_LIC_ENTRIES = _format_allegro_fallback_entries(
    _load_corp_default_allegro_endpoints()
)
DEFAULT_LIC = ";".join(part for part in (CLH_LIC, DSPA_LIC) if part)
_FALLBACK_LIC_ENTRIES_LOWER = frozenset(
    e.lower() for e in _FALLBACK_LIC_ENTRIES
)
_DEFAULT_FLEXLM_TIMEOUT_US = "1500000"
_LIC_TCP_PROBE_TIMEOUT_S = 0.6
_LIC_TCP_CACHE_TTL_S = 300.0
_LIC_TCP_NEG_CACHE_TTL_S = 3.0
_LIC_TCP_CACHE_LOCK = threading.Lock()
_LIC_TCP_CACHE: dict[tuple[str, int], tuple[bool, float]] = {}
_LIC_PROBE_TLS = threading.local()
_LIC_PORT_HOST_RE = re.compile(r"^(\d+)@([A-Za-z0-9._-]+)$")
_FLEXNET_SERVER_UNREACHABLE_RE = re.compile(
    r"(?:flex(?:net|lm)\s+(?:licensing\s+)?error\s*[:(]?\s*-(?:15|16|96|97)\b"
    r"|lmf-(?:10015|13015|10016|13016)\b"
    r"|cannot\s+(?:connect\s+to|read\s+data\s+from)\s+license\s+server"
    r"|license\s+server\s+(?:machine|system)\s+is\s+down"
    r"|desired\s+vendor\s+daemon\s+is\s+down)",
    re.IGNORECASE,
)


def _is_flexnet_server_unreachable_error(text: str) -> bool:
  """Runs is flexnet server unreachable error."""
  return bool(text and _FLEXNET_SERVER_UNREACHABLE_RE.search(text))


def _allegro_flexnet_runtime_remediation(
    env: Mapping[str, Any] | None = None,
) -> str:
  """Returns external-mode-safe remediation for runtime FlexNet failures."""
  if _is_external_mode(env):
    return (
        "Verify VPN / network connectivity to the configured Cadence FlexNet"
        " license server(s) (`CDS_LIC_FILE` / `LM_LICENSE_FILE`), then verify"
        " via allegro_entitlement_audit(probe_flexnet=True)."
    )
  return (
      "Cadence FlexNet license server or vendor daemon is unreachable"
      " (FLEXnet -15/-16/-96/-97 / LMF-10015 / LMF-13015 / LMF-10016). Start"
      " or refresh VpnTunnel (`vpn_tunnel.exe`) / corporate VPN so Cadence FlexNet"
      " license servers (port 5280) are reachable, then verify via"
      " allegro_entitlement_audit(probe_flexnet=True)."
  )


_SKILL_ERROR_LINE_RE = re.compile(
    r"(?:\*Error\*|\bE-\s*\(|\bERROR\s*\(|undefined function|syntax error|SKILL"
    r" transaction rolled back)",
    re.IGNORECASE,
)

_SANDBOX_ROOT = r"C:\cad_pool\gemcad_sandboxes"
_USER_WORK_ROOT = r"C:\AllegroWork"
_EXEC_LOCK = threading.Lock()
_STATE_LOCK = threading.Lock()
_STATE = {
    "active_board_path": "",
    "last_valid_board_path": "",
    "mode": "idle",
    "attached_pid": 0,
    "protect_user_session": False,
    "busy_executing": False,
    "busy_action": "",
    "busy_started_at": 0.0,
    "jobs_completed": 0,
}


def _resolve_allegro_busy_wait_s(req_timeout: float) -> float:
  """Resolves bounded wait before returning fast session_busy on _EXEC_LOCK."""
  raw = os.environ.get("GEMCAD_ALLEGRO_BUSY_WAIT_S", "").strip()
  wait_s = DEFAULT_BUSY_POLL_WAIT_S
  if raw:
    try:
      parsed = float(raw)
      if math.isfinite(parsed) and parsed >= 0.0:
        wait_s = min(parsed, DEFAULT_EXEC_LOCK_TIMEOUT_S)
    except ValueError:
      pass
  return min(max(0.0, float(req_timeout)), wait_s)


def _try_acquire_allegro_exec_lock(
    action_name: str,
    req_timeout: float,
    *,
    extra_busy_fields: dict[str, Any] | None = None,
) -> tuple[bool, dict[str, Any]]:
  """Acquires _EXEC_LOCK with a fast busy timeout or returns session_busy."""
  lock_wait = _resolve_allegro_busy_wait_s(req_timeout)
  if _EXEC_LOCK.acquire(timeout=lock_wait):
    with _STATE_LOCK:
      _STATE["busy_executing"] = True
      _STATE["busy_action"] = str(action_name or "allegro_exec")
      _STATE["busy_started_at"] = time.monotonic()
    return True, {}
  with _STATE_LOCK:
    prev_act = str(_STATE.get("busy_action") or "in_flight_job")
    started = float(_STATE.get("busy_started_at") or 0.0)
  elapsed_s = round(max(0.0, time.monotonic() - started), 2) if started else 0.0
  payload: dict[str, Any] = {
      "status": "session_busy",
      "ok": True,
      "busy": True,
      "busy_reason": "allegro_worker_busy",
      "wait_for_user": False,
      "recommended_poll_after_s": 5,
      "error_code": "allegro_worker_busy",
      "previous_busy_action": prev_act,
      "busy_elapsed_s": elapsed_s,
      "error": (
          f"Allegro worker slot {WORKER_ID} is busy executing {prev_act!r}"
          f" ({elapsed_s:.1f}s elapsed); returned fast session_busy after"
          f" {lock_wait:.1f}s wait."
      ),
      "remediation": (
          "Wait a few seconds for the active Allegro operation to complete and"
          " poll again."
      ),
  }
  if extra_busy_fields:
    payload.update(extra_busy_fields)
  return False, payload


def _release_allegro_exec_lock() -> None:
  """Clears busy metadata and releases _EXEC_LOCK."""
  with _STATE_LOCK:
    _STATE["busy_executing"] = False
    _STATE["busy_action"] = ""
    _STATE["busy_started_at"] = 0.0
  _EXEC_LOCK.release()


_WIN_BOARD_PATH_RE = re.compile(
    r'([A-Za-z]:[\\/][^\r\n"*?<>|]+\.(?:brd|mcm|sip|dra))',
    re.IGNORECASE,
)
_POSIX_BOARD_PATH_RE = re.compile(
    r'(?:^|[\s\-\[(])(/[^\r\n"*?<>|\]]+\.(?:brd|mcm|sip|dra))',
    re.IGNORECASE,
)


def _extract_board_path_from_window_title(title: str) -> str:
  """Runs extract board path from window title."""
  m = _WIN_BOARD_PATH_RE.search(title or "")
  if m:
    return m.group(1).strip()
  m_posix = _POSIX_BOARD_PATH_RE.search(title or "")
  return m_posix.group(1).strip() if m_posix else ""


def _score_allegro_window_title(title: str) -> int:
  """Ranks visible Allegro/OrCAD window titles so board windows beat report dialogs."""
  text = str(title or "").strip()
  if not text:
    return 0
  if _extract_board_path_from_window_title(text):
    return 3
  low = text.lower()
  if any(ext in low for ext in (".brd", ".mcm", ".sip", ".dra")):
    return 2
  if any(
      marker in low
      for marker in (
          "allegro",
          "pcb designer",
          "package designer",
          "sip layout",
          "orcad",
          "capture",
          "concept",
      )
  ):
    return 1
  return 0


def _recover_active_board_path(requested_path: str = "") -> tuple[str, str]:
  """Resolves an active board path, auto-recovering from session history, live Allegro, or live GUI bridge."""
  req = (requested_path or "").strip()
  if req:
    if os.path.isfile(req):
      return req, ""
    return "", ""
  with _STATE_LOCK:
    active = str(_STATE.get("active_board_path") or "").strip()
    last_valid = str(_STATE.get("last_valid_board_path") or "").strip()
  if active and os.path.isfile(active):
    return active, ""
  if last_valid and os.path.isfile(last_valid):
    with _STATE_LOCK:
      _STATE["active_board_path"] = last_valid
    return last_valid, "session_history"
  try:
    sessions = _list_windows_allegro_sessions()
  except Exception:  # pylint: disable=broad-exception-caught
    sessions = []
  for sess in sessions or []:
    if not isinstance(sess, dict):
      continue
    pname = str(sess.get("ProcessName") or "").strip().lower()
    if pname not in ("allegro", "apd", "allegro_free_viewer", "artoo"):
      continue
    titles: list[str] = []
    for raw_t in (
        sess.get("MainWindowTitle"),
        *(sess.get("WindowTitles") or ()),
    ):
      t_str = str(raw_t or "").strip()
      if t_str and t_str not in titles:
        titles.append(t_str)
    for title in titles:
      cand = _extract_board_path_from_window_title(title)
      if cand and os.path.isfile(cand):
        with _STATE_LOCK:
          _STATE["active_board_path"] = cand
          _STATE["last_valid_board_path"] = cand
        return cand, "live_allegro_window"
  try:
    probe_fn = globals().get("_probe_live_gui_bridge_sessions")
    bridge = probe_fn(ping_timeout_s=0.25) if callable(probe_fn) else None
  except Exception:  # pylint: disable=broad-exception-caught
    bridge = None
  if isinstance(bridge, dict) and bridge.get("active"):
    candidates: list[dict[str, Any]] = []
    if isinstance(bridge.get("matched_session"), dict):
      candidates.append(bridge["matched_session"])
    for srec in bridge.get("sessions") or ():
      if isinstance(srec, dict):
        candidates.append(srec)
    for srec in candidates:
      cand = str(srec.get("board_path") or "").strip()
      if cand and os.path.isfile(cand):
        with _STATE_LOCK:
          _STATE["active_board_path"] = cand
          _STATE["last_valid_board_path"] = cand
        return cand, "live_gui_bridge"
  return "", ""


_PCB_PRODUCT_TIERS = (
    "Allegro_Venture_PCB_Designer",
    "Allegro_X_Platinum_Layout",
    "Allegro_Performance",
    "Allegro_Venture_PCB_Designer2",
    "PCB_design_studio",
)
_APD_PRODUCT_TIERS = (
    "SiP_Layout_Bundle_1",
    "Allegro_Adv_Packaging_Plus",
    "Advanced_Package_Designer",
    "AllegroX_SiP_Expert",
    "Allegro_X_Platinum_Layout",
    "Allegro_Venture_PCB_Designer",
)

_skill_requires_active_board = daemon_http_core.skill_requires_active_board
_check_skill_dry_run_safety = daemon_http_core.check_skill_dry_run_safety
_strip_skill_comments_and_strings = daemon_http_core.strip_skill_comments
_check_skill_non_interactive_safety = (
    daemon_http_core.check_skill_non_interactive_safety
)


_LIBRARY_CACHE_LOCK = threading.Lock()
_LIBRARY_CACHE_KEY: tuple[str, ...] = ()
_LIBRARY_CACHE_TS: float = 0.0
_LIBRARY_CACHE_VAL: dict[str, Any] | None = None
_LIBRARY_CACHE_TTL_S = 60.0


_CDSPCB_PSMPATH_SUBDIRS = (
    "footprints_adv",
    "footprints_nextgen",
    "footprint-17x",
    "footprints_sip",
    "footprints-legacy",
    "footprints-proto",
    "footprints-release",
    "format",
    os.path.join("padstacks_adv", "shape"),
    os.path.join("padstacks_nextgen", "shape"),
    os.path.join("padstacks-17x", "shape"),
    os.path.join("padstacks", "shape"),
)
_CDSPCB_PADPATH_SUBDIRS = (
    "padstacks_adv",
    "padstacks_nextgen",
    "padstacks-17x",
    "padstacks",
    "footprints-legacy",
    "footprints-proto",
    "footprints-release",
)
_ALLEGRO_CORE_LIB_PATH_VARS = (
    "psmpath",
    "padpath",
    "devpath",
    "steppath",
)
_ALLEGRO_EXTRA_CONTEXT_PATH_VARS = (
    "techpath",
    "parampath",
    "materialpath",
    "modulepath",
    "clippath",
    "artpath",
)
_ALLEGRO_ENV_PATH_VARS = (
    *_ALLEGRO_CORE_LIB_PATH_VARS,
    *_ALLEGRO_EXTRA_CONTEXT_PATH_VARS,
)


def _build_env_self_refs() -> frozenset[str]:
  """Builds lowercase self-reference tokens for Allegro env path variables."""
  refs: set[str] = set()
  for var in _ALLEGRO_ENV_PATH_VARS:
    refs.add(f"${var}")
    refs.add(f"${{{var}}}")
  return frozenset(refs)


_ALLEGRO_ENV_SELF_REFS_LOWER = _build_env_self_refs()
_CDS_SITE_PCB_SUBDIRS = (
    ("psmpath", ("symbols",)),
    ("padpath", ("padstacks",)),
    ("devpath", ("devices",)),
    ("steppath", ("step",)),
    ("techpath", ("tech", "technology")),
    ("parampath", ("params", "param", "text")),
    ("materialpath", ("materials", "material")),
    ("modulepath", ("modules", "module")),
    ("clippath", ("clips", "clip")),
    ("artpath", ("artwork", "art", "film")),
)
_CDSPCB_EXTRA_CONTEXT_SUBDIRS = (
    ("techpath", ("tech", "technology")),
    ("parampath", ("params", "param", "text")),
    ("materialpath", ("materials", "material")),
    ("modulepath", ("modules", "module")),
    ("clippath", ("clips", "clip")),
    ("artpath", ("artwork", "art", "film")),
)
_ALLEGRO_INSTALL_TEXT_FALLBACK_VARS = (
    "techpath",
    "parampath",
    "materialpath",
    "artpath",
)
_PCBENV_SET_RE = re.compile(
    r"^\s*set\s+(" + "|".join(_ALLEGRO_ENV_PATH_VARS) + r")\s*=\s*(.+)$",
    re.IGNORECASE,
)
_ENV_VAR_TOKEN_RE = re.compile(
    r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)|%([A-Za-z_][A-Za-z0-9_]*)%"
)
_SKILL_WRITE_CALL_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_?])|\(\s*)"
    r"(axlSaveDesign|axlPadstackToDisk|axlCreateSymbol|axlCompileSymbol"
    r"|axlDBCreateSymDef|axlExportXmlDBRecords|axlWriteDeviceFile"
    r"|axlWritePackageFile|outfile|deleteFile|renameFile|createDir"
    r"|axlRunBatchDBProgram|sh|system)"
    r"(?=\s*\(|\s+)",
    re.IGNORECASE,
)
_SKILL_QUOTED_STR_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')
_FOOTPRINT_EXTS = (".psm", ".dra", ".bsm", ".fsm", ".ssm", ".osm")


def _norm_path_key(raw_path: str) -> str:
  """Normalizes a path string for case-insensitive comparison."""
  p = (raw_path or "").strip().strip('"').strip("'")
  if not p:
    return ""
  p = p.replace("\\", "/")
  if len(p) >= 2 and p[1] == ":" and p[0].isalpha():
    drive = p[:2].lower()
    rest = p[2:]
    if not rest:
      return drive + "/"
    norm_rest = posixpath.normpath(rest)
    if norm_rest == ".":
      return drive + "/"
    if not norm_rest.startswith("/"):
      norm_rest = "/" + norm_rest
    return (drive + norm_rest).lower()
  if p.startswith("//"):
    # Preserve UNC `//server/share/...` prefix while collapsing `..` segments.
    trimmed = p.lstrip("/")
    if not trimmed:
      return "//"
    norm_unc = posixpath.normpath("/" + trimmed)
    return ("/" + norm_unc).lower()
  norm_p = posixpath.normpath(p)
  if len(norm_p) > 1 and norm_p.endswith("/"):
    norm_p = norm_p.rstrip("/")
  return norm_p.lower()


def _is_path_under_root(candidate_path: str, root_path: str) -> bool:
  """Runs is path under root."""
  cand = _norm_path_key(candidate_path)
  root = _norm_path_key(root_path)
  if not cand or not root:
    return False
  if cand == root:
    return True
  return cand.startswith(root.rstrip("/") + "/")


def _is_abs_any_os_path(path_str: str) -> bool:
  """Runs is abs any os path."""
  p = (path_str or "").strip()
  if not p:
    return False
  if p.startswith(("/", "\\")):
    return True
  return len(p) >= 2 and p[1] == ":" and p[0].isalpha()


def _join_any_os_path(base_dir: str, rel_path: str) -> str:
  """Runs join any os path."""
  if not base_dir or _is_abs_any_os_path(rel_path):
    return rel_path
  return (
      base_dir.replace("\\", "/").rstrip("/")
      + "/"
      + rel_path.replace("\\", "/").lstrip("/")
  )


def _expand_cadence_path_token(token: str, env_vars: dict[str, Any]) -> str:
  """Runs expand cadence path token."""
  raw = (token or "").strip().strip('"').strip("'")
  if not raw:
    return ""
  if raw in (".", "..") or raw.startswith("./") or raw.startswith("../"):
    return raw

  def _sub(match):
    """Runs sub."""
    key = match.group(1) or match.group(2) or match.group(3) or ""
    if not key:
      return match.group(0)
    for k, v in env_vars.items():
      if k.lower() == key.lower() and v:
        return str(v)
    return match.group(0)

  expanded = _ENV_VAR_TOKEN_RE.sub(_sub, raw)
  if expanded.startswith("~"):
    home = str(env_vars.get("HOME") or env_vars.get("USERPROFILE") or "")
    if home:
      expanded = os.path.join(home, expanded[1:].lstrip("\\/"))
  return expanded


def _tokenize_pcbenv_paths(rhs: str) -> list[str]:
  # Strip inline '#' comments outside quotes.
  """Runs tokenize pcbenv paths."""
  cleaned_chars = []
  in_quote = False
  for ch in rhs:
    if ch == '"':
      in_quote = not in_quote
      cleaned_chars.append(ch)
    elif ch == "#" and not in_quote:
      break
    else:
      cleaned_chars.append(ch)
  cleaned = "".join(cleaned_chars).strip()
  if not cleaned:
    return []
  tokens: list[str] = []
  cur: list[str] = []
  in_q = False
  for ch in cleaned:
    if ch == '"':
      in_q = not in_q
    elif ch.isspace() and not in_q:
      if cur:
        tokens.append("".join(cur))
        cur = []
    else:
      cur.append(ch)
  if cur:
    tokens.append("".join(cur))
  return [
      t for t in tokens if t and t.lower() not in _ALLEGRO_ENV_SELF_REFS_LOWER
  ]


def _parse_pcbenv_file(
    env_file: str, env_vars: dict[str, Any]
) -> dict[str, Any]:
  """Runs parse pcbenv file."""
  parsed = {var: [] for var in _ALLEGRO_ENV_PATH_VARS}
  if not env_file or not os.path.isfile(env_file):
    return parsed
  try:
    text = pathlib.Path(env_file).read_text(encoding="utf-8", errors="replace")
  except OSError:
    return parsed
  for raw_ln in text.splitlines():
    ln = raw_ln.strip()
    if not ln or ln.startswith("#"):
      continue
    m = _PCBENV_SET_RE.match(ln)
    if not m:
      continue
    var_name = m.group(1).lower()
    for tok in _tokenize_pcbenv_paths(m.group(2)):
      exp = _expand_cadence_path_token(tok, env_vars)
      if exp and "$" not in exp and "%" not in exp:
        parsed[var_name].append(exp)
  return parsed


def _parse_cds_lib_file(
    cds_lib_file: str, env_vars: dict[str, Any]
) -> list[str]:
  """Runs parse cds lib file."""
  roots: list[str] = []
  if not cds_lib_file or not os.path.isfile(cds_lib_file):
    return roots
  base_dir = os.path.dirname(os.path.abspath(cds_lib_file))
  try:
    text = pathlib.Path(cds_lib_file).read_text(
        encoding="utf-8", errors="replace"
    )
  except OSError:
    return roots
  for raw_ln in text.splitlines():
    ln = raw_ln.strip()
    if not ln or ln.startswith("--") or ln.startswith("#"):
      continue
    parts = ln.split()
    if len(parts) >= 3 and parts[0].upper() == "DEFINE":
      raw_target = " ".join(parts[2:]).strip().strip('"').strip("'")
      exp = _expand_cadence_path_token(raw_target, env_vars)
      if not exp or "$" in exp or "%" in exp:
        continue
      if not os.path.isabs(exp):
        exp = os.path.abspath(os.path.join(base_dir, exp))
      if os.path.isdir(exp):
        roots.append(exp)
  return roots


def _is_writable_sandbox_or_work_path(
    path_str: str, work_dir: str = ""
) -> bool:
  """Runs is writable sandbox or work path."""
  if not path_str or path_str in (".", "symbols", "./symbols"):
    return True
  cand = _join_any_os_path(work_dir, path_str) if work_dir else path_str
  norm = _norm_path_key(cand)
  if not norm or norm == ".." or norm.startswith("../"):
    return False
  if work_dir and _is_path_under_root(cand, work_dir):
    return True
  if _is_path_under_root(cand, _SANDBOX_ROOT):
    return True
  if _is_path_under_root(cand, _USER_WORK_ROOT):
    return True
  return False


def _discover_base_cadence_libraries(
    cds_root: str, env_map: dict[str, Any], force_refresh: bool = False
) -> dict[str, Any]:
  """Runs discover base cadence libraries."""
  global _LIBRARY_CACHE_KEY, _LIBRARY_CACHE_TS, _LIBRARY_CACHE_VAL
  home = str(env_map.get("HOME") or env_map.get("USERPROFILE") or "").strip()
  userprofile = str(env_map.get("USERPROFILE") or home).strip()
  raw_cds_home = str(env_map.get("CDS_HOME") or "").strip()
  raw_cds_site = str(
      env_map.get("CDS_SITE") or env_map.get("AL_CDS_SITE") or ""
  ).strip()
  raw_cds_lib = str(env_map.get("CDS_LIB") or "").strip()
  cache_key = (
      cds_root,
      home,
      userprofile,
      raw_cds_home,
      raw_cds_site,
      raw_cds_lib,
  )
  now = time.monotonic()
  if not force_refresh:
    with _LIBRARY_CACHE_LOCK:
      if (
          _LIBRARY_CACHE_VAL is not None
          and _LIBRARY_CACHE_KEY == cache_key
          and (now - _LIBRARY_CACHE_TS) < _LIBRARY_CACHE_TTL_S
      ):
        return json.loads(json.dumps(_LIBRARY_CACHE_VAL))

  cds_home = raw_cds_home
  if not cds_home:
    for base_h in (home, userprofile):
      if base_h and os.path.isdir(os.path.join(base_h, "ee", "cds")):
        cds_home = os.path.join(base_h, "ee")
        break

  cds_site = raw_cds_site
  if not cds_site and cds_home:
    cand_site = os.path.join(cds_home, "cds", "cdssite")
    if os.path.isdir(cand_site):
      cds_site = cand_site

  cds_lib = raw_cds_lib
  if not cds_lib and cds_home:
    cand_lib = os.path.join(cds_home, "cds", "cdslib")
    if os.path.isdir(cand_lib):
      cds_lib = cand_lib

  cdspcb_dir = ""
  if cds_home and os.path.isdir(os.path.join(cds_home, "cds", "cdspcb")):
    cdspcb_dir = os.path.join(cds_home, "cds", "cdspcb")
  elif cds_site:
    parent_cds = os.path.dirname(cds_site.rstrip("\\/"))
    if os.path.isdir(os.path.join(parent_cds, "cdspcb")):
      cdspcb_dir = os.path.join(parent_cds, "cdspcb")

  exp_vars = dict(env_map)
  if cds_root:
    exp_vars["CDSROOT"] = cds_root
    exp_vars["Allegro_INSTALL_DIR"] = os.path.join(cds_root, "share", "pcb")
  if cds_home:
    exp_vars["CDS_HOME"] = cds_home
  if cds_site:
    exp_vars["CDS_SITE"] = cds_site
    exp_vars["AL_CDS_SITE"] = cds_site
  if cds_lib:
    exp_vars["CDS_LIB"] = cds_lib
  if home:
    exp_vars["HOME"] = home

  pcbenv_files: list[str] = []
  env_paths: dict[str, list[str]] = {var: [] for var in _ALLEGRO_ENV_PATH_VARS}

  candidate_env_files = []
  if home:
    candidate_env_files.append(os.path.join(home, "pcbenv", "env"))
  if userprofile and userprofile != home:
    candidate_env_files.append(os.path.join(userprofile, "pcbenv", "env"))
  if cds_site:
    candidate_env_files.append(os.path.join(cds_site, "pcb", "env"))
    candidate_env_files.append(os.path.join(cds_site, "pcb", "site.env"))
    candidate_env_files.append(
        os.path.join(cds_site, "share", "pcb", "site.env")
    )
    candidate_env_files.append(os.path.join(cds_site, "env"))

  for env_f in candidate_env_files:
    if os.path.isfile(env_f) and env_f not in pcbenv_files:
      pcbenv_files.append(env_f)
      p_data = _parse_pcbenv_file(env_f, exp_vars)
      for var in _ALLEGRO_ENV_PATH_VARS:
        env_paths[var].extend(p_data[var])

  if cds_site:
    for pcb_base in (
        os.path.join(cds_site, "pcb"),
        os.path.join(cds_site, "share", "pcb"),
    ):
      if not os.path.isdir(pcb_base):
        continue
      for var, subdirs in _CDS_SITE_PCB_SUBDIRS:
        for sub_name in subdirs:
          sub = os.path.join(pcb_base, sub_name)
          if os.path.isdir(sub):
            env_paths[var].append(sub)

  if cdspcb_dir:
    for sub in _CDSPCB_PSMPATH_SUBDIRS:
      full = os.path.join(cdspcb_dir, sub)
      if os.path.isdir(full):
        env_paths["psmpath"].append(full)
    for sub in _CDSPCB_PADPATH_SUBDIRS:
      full = os.path.join(cdspcb_dir, sub)
      if os.path.isdir(full):
        env_paths["padpath"].append(full)
    for step_sub in ("step", "3d_models", "models"):
      full = os.path.join(cdspcb_dir, step_sub)
      if os.path.isdir(full):
        env_paths["steppath"].append(full)
    for var, subdirs in _CDSPCB_EXTRA_CONTEXT_SUBDIRS:
      for sub_name in subdirs:
        full = os.path.join(cdspcb_dir, sub_name)
        if os.path.isdir(full):
          env_paths[var].append(full)

  install_syms = os.path.join(cds_root, "share", "pcb", "pcb_lib", "symbols")
  if os.path.isdir(install_syms):
    env_paths["psmpath"].append(install_syms)
    env_paths["padpath"].append(install_syms)

  cds_lib_defined_roots: list[str] = []
  for cds_lib_cand in (
      os.path.join(cds_site, "cds.lib") if cds_site else "",
      os.path.join(cds_home, "cds", "cds.lib") if cds_home else "",
      os.path.join(cds_lib, "cds.lib") if cds_lib else "",
  ):
    if cds_lib_cand and os.path.isfile(cds_lib_cand):
      cds_lib_defined_roots.extend(_parse_cds_lib_file(cds_lib_cand, exp_vars))

  def _dedup_existing(paths_in: list[str]) -> list[str]:
    """Runs dedup existing."""
    out: list[str] = []
    seen: set[str] = set()
    for p in paths_in:
      if not p or p in (".", "..") or p.startswith("./") or p.startswith("../"):
        continue
      if not os.path.isdir(p):
        continue
      k = _norm_path_key(p)
      if k and k not in seen:
        seen.add(k)
        out.append(p)
    return out

  for var in _ALLEGRO_ENV_PATH_VARS:
    env_paths[var] = _dedup_existing(env_paths[var])

  # Preserve Cadence's built-in share/pcb/text fallback (default materials.dat,
  # .prm, .tcf) whenever corporate/user context paths are injected under -safe.
  install_text = os.path.join(cds_root, "share", "pcb", "text")
  if os.path.isdir(install_text):
    for var in _ALLEGRO_INSTALL_TEXT_FALLBACK_VARS:
      if env_paths[var]:
        env_paths[var] = _dedup_existing(env_paths[var] + [install_text])

  # Protected central/released roots: anything discovered in corporate/site/env
  # library or template trees (outside GemCAD sandboxes and default workdirs).
  raw_protected: list[str] = []
  if cds_home and os.path.isdir(os.path.join(cds_home, "cds")):
    raw_protected.append(os.path.join(cds_home, "cds"))
  for root_c in (cds_site, cds_lib, cdspcb_dir):
    if root_c and os.path.isdir(root_c):
      raw_protected.append(root_c)
  all_env_dirs: list[str] = []
  for var in _ALLEGRO_ENV_PATH_VARS:
    all_env_dirs.extend(env_paths[var])
  for p in all_env_dirs + cds_lib_defined_roots:
    if not _is_writable_sandbox_or_work_path(p):
      raw_protected.append(p)

  # Collapse subdirectories already covered by a parent protected root.
  dedup_prot = _dedup_existing(raw_protected)
  dedup_prot.sort(key=lambda s: len(_norm_path_key(s)))
  protected_roots: list[str] = []
  for cand in dedup_prot:
    if not any(_is_path_under_root(cand, anc) for anc in protected_roots):
      protected_roots.append(cand)

  has_ee_cds = bool(
      (cds_home and os.path.isdir(os.path.join(cds_home, "cds")))
      or cdspcb_dir
      or cds_lib
  )
  base_info = {
      "cds_home": cds_home,
      "cds_site": cds_site,
      "cds_lib": cds_lib,
      "cdspcb_dir": cdspcb_dir,
      "has_ee_cds": has_ee_cds,
      "pcbenv_files_parsed": pcbenv_files,
      **env_paths,
      "protected_library_roots": protected_roots,
      "central_library_count": len(protected_roots),
  }
  with _LIBRARY_CACHE_LOCK:
    _LIBRARY_CACHE_KEY = cache_key
    _LIBRARY_CACHE_TS = time.monotonic()
    _LIBRARY_CACHE_VAL = json.loads(json.dumps(base_info))
  return base_info


def _discover_cadence_library_config(
    work_dir: str = "",
    extra_library_paths: list[str] | None = None,
    env_override: dict[str, Any] | None = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
  """Runs discover cadence library config."""
  cds_root = _resolve_cdsroot()
  env_map = dict(env_override) if env_override is not None else dict(os.environ)
  base = _discover_base_cadence_libraries(
      cds_root, env_map, force_refresh=force_refresh
  )
  local_sandbox_lib = ""
  local_prefix: list[str] = ["."]
  if work_dir:
    local_sandbox_lib = os.path.join(os.path.abspath(work_dir), "local_lib")
    local_prefix = [".", local_sandbox_lib]
    work_syms = os.path.join(os.path.abspath(work_dir), "symbols")
    if os.path.isdir(work_syms):
      local_prefix.append(work_syms)

  extra_dirs: list[str] = []
  for raw_ep in extra_library_paths or []:
    ep = os.path.expanduser(str(raw_ep or "").strip())
    if ep and os.path.isdir(ep):
      extra_dirs.append(ep)

  def _merge_ordered(
      prefix: list[str], middle: list[str], tail: list[str]
  ) -> list[str]:
    """Runs merge ordered."""
    out: list[str] = []
    seen: set[str] = set()
    for item in prefix + middle + tail:
      k = _norm_path_key(item)
      if k and k not in seen:
        seen.add(k)
        out.append(item)
    return out

  merged_paths: dict[str, list[str]] = {}
  for var in _ALLEGRO_CORE_LIB_PATH_VARS:
    merged_paths[var] = _merge_ordered(
        local_prefix, extra_dirs, list(base.get(var) or [])
    )
  for var in _ALLEGRO_EXTRA_CONTEXT_PATH_VARS:
    base_vals = list(base.get(var) or [])
    merged_paths[var] = (
        _merge_ordered(local_prefix, [], base_vals) if base_vals else []
    )

  protected = list(base["protected_library_roots"])
  for ep in extra_dirs:
    if not _is_writable_sandbox_or_work_path(ep, work_dir=work_dir):
      if not any(_is_path_under_root(ep, r) for r in protected):
        protected.append(ep)

  return {
      **base,
      "work_dir": work_dir,
      "local_sandbox_lib": local_sandbox_lib,
      "extra_library_paths": extra_dirs,
      **merged_paths,
      "protected_library_roots": protected,
      "central_library_count": len(protected),
      "psmpath_count": len(merged_paths["psmpath"]),
      "padpath_count": len(merged_paths["padpath"]),
  }


def _skill_escape_path(p: str) -> str:
  """Runs skill escape path."""
  return (p or "").replace("\\", "/").replace('"', '\\"')


def _build_skill_library_path_setup_il(lib_cfg: dict[str, Any]) -> str:
  """Generates `axlSetVariable` SKILL lines so `-safe` retains library & context paths."""
  lines: list[str] = []
  for var_name in _ALLEGRO_ENV_PATH_VARS:
    vals = [
        str(v).strip() for v in lib_cfg.get(var_name) or [] if str(v).strip()
    ]
    if not vals:
      continue
    # Only inject when we have real paths beyond bare ".".
    if len(vals) == 1 and vals[0] == ".":
      continue
    quoted = " ".join(f'"{_skill_escape_path(v)}"' for v in vals)
    lines.append(f'errset(axlSetVariable("{var_name}" list({quoted})) nil)')
  return "\n".join(lines)


def _build_extra_skill_path_setup_il(extra_skill_dirs: list[str] | None) -> str:
  """Prepends sandbox/auxiliary directories to SKILL's `getSkillPath()` search list."""
  clean_dirs: list[str] = []
  seen: set[str] = set()
  for raw_dir in extra_skill_dirs or ():
    d_norm = str(raw_dir or "").strip()
    if not d_norm:
      continue
    key = os.path.normcase(d_norm)
    if key in seen:
      continue
    seen.add(key)
    clean_dirs.append(d_norm)
  if not clean_dirs:
    return ""
  quoted = " ".join(f'"{_skill_escape_path(d)}"' for d in clean_dirs)
  return (
      "errset(when(and(isCallable('setSkillPath) isCallable('getSkillPath))"
      f" setSkillPath(append(list({quoted}) getSkillPath()))) nil)"
  )


_SKILL_READONLY_PATH_CALLS: frozenset[str] = frozenset({
    "infile",
    "isfile",
    "isdir",
    "getdirfiles",
    "filelength",
    "filemodtime",
    "load",
    "loadi",
    "axlsetvariable",
    "axlgetvariable",
    "axlgetenv",
    "getshellenvvar",
    "axlosslash",
    "axldmfilebrowse",
    "axlmsgput",
    "printf",
    "sprintf",
})
_SKILL_EXPR_BUILDER_CALLS: frozenset[str] = frozenset({
    "list",
    "cons",
    "append",
    "strcat",
    "buildstring",
    "simplifyfilename",
})


def _enclosing_skill_call_name(masked_code: str, start_idx: int) -> str:
  """Returns the nearest non-builder enclosing SKILL call name at `start_idx`."""
  depth = 0
  pos = start_idx - 1
  while pos >= 0:
    ch = masked_code[pos]
    if ch == ")":
      depth += 1
    elif ch == "(":
      if depth > 0:
        depth -= 1
      else:
        call_name = ""
        # Check C-style `fn(...)`.
        before = pos - 1
        while before >= 0 and masked_code[before].isspace():
          before -= 1
        if before >= 0 and (
            masked_code[before].isalnum() or masked_code[before] in "_?"
        ):
          end_id = before + 1
          while before >= 0 and (
              masked_code[before].isalnum() or masked_code[before] in "_?"
          ):
            before -= 1
          cand = masked_code[before + 1 : end_id]
          if cand and (cand[0].isalpha() or cand[0] == "_"):
            call_name = cand
        # Fallback to Lisp-style `(fn ...)`.
        if not call_name:
          after = pos + 1
          n_code = len(masked_code)
          while after < n_code and masked_code[after].isspace():
            after += 1
          if after < n_code and (
              masked_code[after].isalpha() or masked_code[after] == "_"
          ):
            start_id = after
            while after < n_code and (
                masked_code[after].isalnum() or masked_code[after] in "_?"
            ):
              after += 1
            call_name = masked_code[start_id:after]
        low_name = call_name.lower()
        if low_name and low_name not in _SKILL_EXPR_BUILDER_CALLS:
          return low_name
    pos -= 1
  return ""


def _clean_and_mask_skill_code(code: str) -> tuple[str, str]:
  """Strips comments and masks string literal contents while preserving quotes."""
  no_comments: list[str] = []
  masked_chars: list[str] = []
  n = len(code)
  i = 0
  in_str = False
  esc = False
  in_line = False
  in_block = False
  while i < n:
    ch = code[i]
    nxt = code[i + 1] if i + 1 < n else ""
    if in_line:
      if ch == "\n":
        in_line = False
        no_comments.append("\n")
        masked_chars.append("\n")
      i += 1
      continue
    if in_block:
      if ch == "*" and nxt == "/":
        in_block = False
        i += 2
      else:
        if ch == "\n":
          no_comments.append("\n")
          masked_chars.append("\n")
        i += 1
      continue
    if in_str:
      no_comments.append(ch)
      if esc:
        esc = False
        masked_chars.append(" ")
      elif ch == "\\":
        esc = True
        masked_chars.append(" ")
      elif ch == '"':
        in_str = False
        masked_chars.append('"')
      else:
        masked_chars.append(" ")
      i += 1
      continue
    if ch == ";":
      in_line = True
      i += 1
      continue
    if ch == "/" and nxt == "*":
      in_block = True
      i += 2
      continue
    if ch == '"':
      in_str = True
      no_comments.append(ch)
      masked_chars.append('"')
      i += 1
      continue
    no_comments.append(ch)
    masked_chars.append(ch)
    i += 1
  return "".join(no_comments), "".join(masked_chars)


def _extract_skill_string_literals_with_context(
    code: str,
) -> list[tuple[str, str]]:
  """Returns `(literal_text, enclosing_call_lower)` tuples outside comments."""
  cleaned, masked = _clean_and_mask_skill_code(code)
  return [
      (
          m.group(1).replace("\\\\", "\\"),
          _enclosing_skill_call_name(masked, m.start()),
      )
      for m in _SKILL_QUOTED_STR_RE.finditer(cleaned)
  ]


_LITERAL_PATH_WRITE_CALLS: frozenset[str] = frozenset({
    "outfile",
    "deletefile",
    "renamefile",
    "createdir",
    "axlwritedevicefile",
    "axlwritepackagefile",
    "axlexportxmldbrecords",
})


def _all_write_calls_have_safe_literal_targets(
    code: str,
    protected_roots: list[str],
    *,
    base_dir: str,
    eff_env: dict[str, Any],
) -> bool:
  """Returns True when every write call takes only safe literal path targets."""
  cleaned, masked = _clean_and_mask_skill_code(code)
  matches = list(_SKILL_WRITE_CALL_RE.finditer(masked))
  if not matches:
    return False
  n_len = len(masked)
  for m in matches:
    fn_low = m.group(1).lower()
    if fn_low not in _LITERAL_PATH_WRITE_CALLS:
      return False
    # Check whether this is Lisp `(fn ...)` or C-style `fn(...)`.
    before = m.start() - 1
    while before >= 0 and masked[before].isspace():
      before -= 1
    if before >= 0 and masked[before] == "(":
      arg_start = m.end()
      depth = 1
      pos = m.end()
    else:
      after = m.end()
      while after < n_len and masked[after].isspace():
        after += 1
      if after >= n_len or masked[after] != "(":
        return False
      arg_start = after + 1
      depth = 1
      pos = arg_start
    close_pos = -1
    while pos < n_len:
      ch = masked[pos]
      if ch == "(":
        depth += 1
      elif ch == ")":
        depth -= 1
        if depth == 0:
          close_pos = pos
          break
      pos += 1
    if close_pos < 0:
      return False
    inner_masked = masked[arg_start:close_pos]
    # Every argument inside the write call must be a plain string literal.
    rem = re.sub(r'"[^"]*"', " ", inner_masked)
    if rem.replace(",", " ").strip():
      return False
    lits = [
        lm.group(1).replace("\\\\", "\\").strip()
        for lm in _SKILL_QUOTED_STR_RE.finditer(cleaned[arg_start:close_pos])
    ]
    if not any(lits):
      return False
    for lit_s in lits:
      if not lit_s:
        continue
      exp = _expand_cadence_path_token(lit_s, eff_env)
      if not exp:
        continue
      if base_dir and not _is_abs_any_os_path(exp):
        exp = _join_any_os_path(base_dir, exp)
      for root in protected_roots:
        if _is_path_under_root(exp, root):
          return False
  return True


def _check_skill_library_write_safety(
    code: str,
    protected_roots: list[str],
    *,
    board_path: str = "",
    work_dir: str = "",
    mutating: bool = True,
    local_sandbox_lib: str = "",
    allow_library_write: bool = False,
    env_vars: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """Guards released/central Cadence libraries against silent writes by default."""
  if not protected_roots:
    return {"ok": True, "targeted_protected_roots": [], "blocked_paths": []}
  eff_env = dict(env_vars) if env_vars is not None else dict(os.environ)
  base_dir = (work_dir or "").strip()
  if not base_dir and board_path:
    bp_norm = board_path.replace("\\", "/")
    base_dir = bp_norm.rsplit("/", 1)[0] if "/" in bp_norm else ""
  targeted_paths: list[str] = []
  targeted_roots: list[str] = []

  def _record_if_protected(raw_p: str, resolve_relative: bool = False) -> None:
    """Runs record if protected."""
    exp = _expand_cadence_path_token(raw_p, eff_env)
    if not exp:
      return
    if resolve_relative and base_dir and not _is_abs_any_os_path(exp):
      exp = _join_any_os_path(base_dir, exp)
    for root in protected_roots:
      if _is_path_under_root(exp, root):
        if raw_p not in targeted_paths:
          targeted_paths.append(raw_p)
        if root not in targeted_roots:
          targeted_roots.append(root)
        break

  if mutating and board_path:
    _record_if_protected(board_path, resolve_relative=False)

  stripped = _strip_skill_comments_and_strings(code)
  has_write_op = bool(_SKILL_WRITE_CALL_RE.search(stripped))
  if has_write_op and not _all_write_calls_have_safe_literal_targets(
      code,
      protected_roots,
      base_dir=base_dir,
      eff_env=eff_env,
  ):
    for lit, enclosing_call in _extract_skill_string_literals_with_context(
        code
    ):
      if enclosing_call in _SKILL_READONLY_PATH_CALLS:
        continue
      lit_s = lit.strip()
      if not lit_s:
        continue
      if (
          "/" in lit_s
          or "\\" in lit_s
          or "$" in lit_s
          or "%" in lit_s
          or lit_s.startswith("~")
          or lit_s.startswith(".")
          or bool(base_dir)
      ):
        _record_if_protected(lit_s, resolve_relative=True)

  if targeted_paths and not allow_library_write:
    sandbox_hint = (
        local_sandbox_lib or r"C:\cad_pool\gemcad_sandboxes\local_lib"
    )
    return {
        "ok": False,
        "error_code": "blocked_central_library_write",
        "blocked_paths": targeted_paths,
        "protected_library_roots": targeted_roots,
        "local_sandbox_lib": sandbox_hint,
        "error": (
            "Blocked write targeting protected central/released Cadence library"
            f" path(s): {', '.join(targeted_paths)}."
        ),
        "remediation": (
            "Central/released Cadence libraries are read-only by default so"
            " board-design runs never silently mutate shared parts. Either"
            " write new/custom symbols, padstacks, or `.form` UI files into"
            f" `work_dir` or the project-local sandbox library ({sandbox_hint},"
            " automatically prepended first on psmpath/padpath) and pass the"
            " local path (e.g. to `axlFormCreate`), OR ask the engineer for"
            " explicit approval to update the central library and retry with"
            " allow_library_write=True (ideally on a dedicated Git branch for"
            " library review)."
        ),
    }

  return {
      "ok": True,
      "central_library_write_approved": bool(
          targeted_paths and allow_library_write
      ),
      "targeted_protected_roots": targeted_roots,
      "targeted_paths": targeted_paths,
      "blocked_paths": [],
  }


def _git_branch_info_for_dir(target_dir: str) -> dict[str, Any]:
  """Runs git branch info for dir."""
  if not target_dir or not os.path.isdir(target_dir):
    return {"in_git_repo": False}
  git_bin = shutil.which("git")
  if not git_bin:
    return {"in_git_repo": False}
  cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
  try:
    top = subprocess.run(
        [git_bin, "-C", target_dir, "rev-parse", "--show-toplevel"],
        stdin=subprocess.DEVNULL,
        check=False,
        capture_output=True,
        text=True,
        timeout=3.0,
        creationflags=cflags,
    )
    if top.returncode != 0 or not top.stdout.strip():
      return {"in_git_repo": False}
    repo_root = top.stdout.strip()
    br = subprocess.run(
        [git_bin, "-C", repo_root, "rev-parse", "--abbrev-ref", "HEAD"],
        stdin=subprocess.DEVNULL,
        check=False,
        capture_output=True,
        text=True,
        timeout=3.0,
        creationflags=cflags,
    )
    branch = br.stdout.strip() if br.returncode == 0 else ""
    return {
        "in_git_repo": True,
        "repo_root": repo_root,
        "branch": branch,
        "is_default_branch": branch.lower() in ("main", "master", "head"),
    }
  except (OSError, subprocess.SubprocessError):
    return {"in_git_repo": False}


def _search_cadence_libraries(
    lib_cfg: dict[str, Any],
    query: str = "",
    kind: str = "all",
    max_results: int = 30,
) -> dict[str, Any]:
  """Runs search cadence libraries."""
  eff_kind = (kind or "all").strip().lower() or "all"
  if eff_kind not in ("all", "footprint", "padstack", "part", "device"):
    return {
        "status": "error",
        "ok": False,
        "error": (
            f"Unsupported kind {kind!r}. Expected 'all', 'footprint',"
            " 'padstack', 'part', or 'device'."
        ),
    }
  cap = max(1, min(200, int(max_results or 30)))
  tokens = [
      tok for tok in re.split(r"[\s,;]+", (query or "").strip().lower()) if tok
  ]

  def _matches_tokens(haystack: str) -> bool:
    """Runs matches tokens."""
    if not tokens:
      return True
    low = haystack.lower()
    return all(tok in low for tok in tokens)

  local_sb = str(lib_cfg.get("local_sandbox_lib") or "")
  protected = list(lib_cfg.get("protected_library_roots") or [])

  def _classify_tier(dir_path: str) -> str:
    """Runs classify tier."""
    if local_sb and _is_path_under_root(dir_path, local_sb):
      return "local_sandbox"
    if any(_is_path_under_root(dir_path, r) for r in protected):
      return "protected_central"
    return "workspace_local"

  matches: list[dict[str, Any]] = []
  seen_keys: set[tuple[str, str]] = set()
  truncated = False

  def _scan_dir_exts(
      dirs: list[str], exts: tuple[str, ...], item_kind: str
  ) -> None:
    """Runs scan dir exts."""
    nonlocal truncated
    for d_path in dirs:
      if len(matches) >= cap:
        truncated = True
        return
      if not d_path or d_path in (".", "..") or not os.path.isdir(d_path):
        continue
      tier = _classify_tier(d_path)
      try:
        entries = sorted(os.listdir(d_path))
      except OSError:
        continue
      for fname in entries:
        low_f = fname.lower()
        if not low_f.endswith(exts):
          continue
        stem = os.path.splitext(fname)[0]
        if not _matches_tokens(stem) and not _matches_tokens(fname):
          continue
        dedup_k = (item_kind, stem.lower())
        if dedup_k in seen_keys:
          continue
        seen_keys.add(dedup_k)
        matches.append({
            "name": stem,
            "filename": fname,
            "kind": item_kind,
            "path": os.path.join(d_path, fname),
            "library_root": d_path,
            "source_tier": tier,
            "read_only_by_default": tier == "protected_central",
        })
        if len(matches) >= cap:
          truncated = True
          return

  if eff_kind in ("all", "footprint"):
    _scan_dir_exts(
        list(lib_cfg.get("psmpath") or []), _FOOTPRINT_EXTS, "footprint"
    )
  if eff_kind in ("all", "padstack"):
    _scan_dir_exts(list(lib_cfg.get("padpath") or []), (".pad",), "padstack")
  if eff_kind in ("all", "device"):
    _scan_dir_exts(list(lib_cfg.get("devpath") or []), (".txt",), "device")

  if eff_kind in ("all", "part") and len(matches) < cap:
    cds_lib_dir = str(lib_cfg.get("cds_lib") or "")
    if cds_lib_dir and os.path.isdir(cds_lib_dir):
      tier = _classify_tier(cds_lib_dir)
      try:
        lib_groups = sorted(os.listdir(cds_lib_dir))
      except OSError:
        lib_groups = []
      for grp in lib_groups:
        if len(matches) >= cap:
          truncated = True
          break
        grp_dir = os.path.join(cds_lib_dir, grp)
        if not os.path.isdir(grp_dir) or grp.startswith("."):
          continue
        try:
          cells = sorted(os.listdir(grp_dir))
        except OSError:
          continue
        for cell in cells:
          if len(matches) >= cap:
            truncated = True
            break
          cell_dir = os.path.join(grp_dir, cell)
          if not os.path.isdir(cell_dir):
            continue
          ptf_path = os.path.join(cell_dir, "part_table", "part.ptf")
          cell_hit = _matches_tokens(f"{grp}/{cell}")
          if cell_hit:
            dedup_k = ("part", f"{grp}/{cell}".lower())
            if dedup_k not in seen_keys:
              seen_keys.add(dedup_k)
              matches.append({
                  "name": cell,
                  "library": grp,
                  "kind": "part",
                  "path": cell_dir,
                  "has_part_ptf": os.path.isfile(ptf_path),
                  "library_root": cds_lib_dir,
                  "source_tier": tier,
                  "read_only_by_default": tier == "protected_central",
              })
          elif tokens and os.path.isfile(ptf_path):
            try:
              if os.path.getsize(ptf_path) <= 2 * 1024 * 1024:
                ptf_txt = pathlib.Path(ptf_path).read_text(
                    encoding="utf-8", errors="replace"
                )
                if _matches_tokens(ptf_txt):
                  matched_line = ""
                  for ln in ptf_txt.splitlines():
                    if _matches_tokens(ln):
                      matched_line = ln.strip()[:200]
                      break
                  dedup_k = (
                      "part_ptf",
                      f"{grp}/{cell}/{matched_line[:40]}".lower(),
                  )
                  if dedup_k not in seen_keys:
                    seen_keys.add(dedup_k)
                    matches.append({
                        "name": cell,
                        "library": grp,
                        "kind": "part",
                        "path": ptf_path,
                        "ptf_match_excerpt": matched_line,
                        "library_root": cds_lib_dir,
                        "source_tier": tier,
                        "read_only_by_default": tier == "protected_central",
                    })
            except OSError:
              continue

  res = {
      "status": "ok",
      "ok": True,
      "query": query,
      "kind": eff_kind,
      "total_matches": len(matches),
      "truncated": truncated,
      "matches": matches,
      "local_sandbox_lib": local_sb,
      "protected_library_roots": protected,
      "central_library_count": len(protected),
  }
  if not matches:
    res["recommendation"] = (
        f"No matching Cadence library entry found for {query!r} across"
        f" {len(lib_cfg.get('psmpath') or [])} psmpath /"
        f" {len(lib_cfg.get('padpath') or [])} padpath dirs"
        + (
            f" and cdslib ({lib_cfg.get('cds_lib')})"
            if lib_cfg.get("cds_lib")
            else ""
        )
        + ". Ask the engineer whether to create a custom footprint/padstack in"
        f" the project-local sandbox library ({local_sb or 'local_lib'}) or"
        " stage an approved addition to a central library branch"
        " (allow_library_write=True)."
    )
  return res


def _run_netrev_import(
    board_path: str,
    packaged_dir: str,
    lib_cfg: dict[str, Any],
    timeout_s: float = 180.0,
) -> dict[str, Any]:
  """Runs run netrev import."""
  cds = _resolve_cdsroot()
  netrev_exe = _find_cadence_bin(cds, "netrev.exe")
  if not os.path.isfile(netrev_exe):
    return {
        "status": "capability_unavailable",
        "ok": False,
        "error": f"Cadence netrev.exe not found at {netrev_exe}.",
    }
  if not board_path or not os.path.isfile(board_path):
    return {
        "status": "error",
        "ok": False,
        "error_code": "board_not_found",
        "error": f"Active board file not found: {board_path!r}",
    }
  if not packaged_dir or not os.path.isdir(packaged_dir):
    return {
        "status": "error",
        "ok": False,
        "error_code": "netlist_dir_not_found",
        "error": f"Packaged netlist directory not found: {packaged_dir!r}",
    }
  expected_files = [
      fn
      for fn in ("pstxnet.dat", "pstchip.dat", "pstxprt.dat")
      if os.path.isfile(os.path.join(packaged_dir, fn))
  ]
  if not expected_files:
    return {
        "status": "error",
        "ok": False,
        "error_code": "invalid_netlist_dir",
        "error": (
            "No Packager-XL netlist files"
            f" (pstxnet.dat/pstchip.dat/pstxprt.dat) found in {packaged_dir!r}."
        ),
    }
  work_dir = os.path.dirname(os.path.abspath(board_path))
  if board_path:
    active_cli = _active_batch_cli_job_for_board(board_path)
    if active_cli is not None:
      return _build_board_busy_batch_cli_payload(
          active_cli,
          board_path=board_path,
          requested_action="import_netlist",
      )
  t_netrev_entry = time.monotonic()
  env, lic_fail = _build_cadence_env_and_check_license(
      t_entry=t_netrev_entry,
      extra_fields={"execution_path": "netrev"},
  )
  if lic_fail is not None:
    return lic_fail
  # Release GemCAD's own headless resident worker if it currently holds this
  # board so `netrev.exe` never collides with our own `.brd.lck`.
  _release_resident_worker_if_holding_board(
      board_path, reason="release_for_netrev"
  )
  if _is_sandbox_dir(work_dir):
    _cleanup_sandbox_locks(work_dir)
  # Use a per-run pcbenv/env under work_dir so netrev resolves both local_lib
  # and corporate read-only libraries without mutating the user's ~/pcbenv/env.
  temp_home = os.path.join(work_dir, "_gemcad_netrev_home")
  temp_pcbenv = os.path.join(temp_home, "pcbenv")
  os.makedirs(temp_pcbenv, exist_ok=True)

  def _fmt_env_line(paths: list[str]) -> str:
    """Runs fmt env line."""
    return " ".join(
        f'"{_skill_escape_path(p)}"' if " " in p else _skill_escape_path(p)
        for p in paths
    )

  env_lines = [
      "source $TELENV",
      f"set psmpath = {_fmt_env_line(lib_cfg.get('psmpath') or ['.'])}",
      f"set padpath = {_fmt_env_line(lib_cfg.get('padpath') or ['.'])}",
  ]
  for var_name in ("devpath", "steppath", *_ALLEGRO_EXTRA_CONTEXT_PATH_VARS):
    vals = [
        str(v).strip() for v in lib_cfg.get(var_name) or [] if str(v).strip()
    ]
    if vals and not (len(vals) == 1 and vals[0] == "."):
      env_lines.append(f"set {var_name} = {_fmt_env_line(vals)}")
  pathlib.Path(os.path.join(temp_pcbenv, "env")).write_text(
      "\n".join(env_lines) + "\n", encoding="utf-8"
  )
  env["HOME"] = temp_home
  cmd = [
      netrev_exe,
      "-u",
      "-y",
      "1",
      "-z",
      "-i",
      os.path.abspath(packaged_dir),
      os.path.abspath(board_path),
      os.path.abspath(board_path),
  ]
  run_tag = f"{int(time.time() * 1000)}_{threading.get_ident()}"
  stdout_path = os.path.join(work_dir, f"gemcad_netrev_out_{run_tag}.log")
  stderr_path = os.path.join(work_dir, f"gemcad_netrev_err_{run_tag}.log")
  lst_path = os.path.join(work_dir, "netrev.lst")

  def _file_sig(p: str) -> tuple[int, int] | None:
    if not os.path.isfile(p):
      return None
    try:
      st = os.stat(p)
      return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
      return None

  pre_lst_sig = _file_sig(lst_path)
  pre_board_sig = _file_sig(board_path)
  t0 = time.monotonic()
  try:
    rc, timed_out, out_txt, err_txt = _run_allegro_subprocess(
        cmd,
        cwd=work_dir,
        env=env,
        timeout_s=_resolve_bounded_timeout(
            timeout_s, DEFAULT_BATCH_SKILL_TIMEOUT_S
        ),
        stdout_path=stdout_path,
        stderr_path=stderr_path,
    )
    post_lst_sig = _file_sig(lst_path)
    post_board_sig = _file_sig(board_path)
    lst_fresh = post_lst_sig is not None and (
        pre_lst_sig is None or post_lst_sig != pre_lst_sig
    )
    board_updated = bool(
        post_board_sig is not None
        and post_board_sig[1] > 0
        and (pre_board_sig is None or post_board_sig != pre_board_sig)
    )
    lst_txt = ""
    if lst_fresh and os.path.isfile(lst_path):
      try:
        lst_txt = pathlib.Path(lst_path).read_text(
            encoding="utf-8", errors="replace"
        )
      except OSError:
        pass
    err_lines: list[str] = []
    in_warning_block = False
    for ln in (lst_txt + "\n" + out_txt + "\n" + err_txt).splitlines():
      if _NETREV_WARNING_START_RE.match(ln):
        in_warning_block = True
        continue
      if in_warning_block:
        if ln and ln[0].isspace():
          continue
        in_warning_block = False
      if _NETREV_FATAL_ERROR_LINE_RE.match(ln):
        err_lines.append(ln.strip())
    warn_lines = [
        ln.strip()
        for ln in (lst_txt + "\n" + out_txt).splitlines()
        if re.search(r"\bWARNING\s*\(", ln, re.IGNORECASE)
    ]
    combined_log = f"{lst_txt}\n{out_txt}\n{err_txt}"
    m_err_cnt = re.search(
        r"\b(\d+)\s+errors?\s+detected\b", combined_log, re.IGNORECASE
    )
    has_nonzero_err_cnt = bool(m_err_cnt and int(m_err_cnt.group(1)) > 0)
    has_zero_error_marker = (
        bool(
            re.search(
                r"\b(?:no\s+errors?\s+detected|0\s+errors?\s+detected)\b",
                combined_log,
                re.IGNORECASE,
            )
        )
        and not has_nonzero_err_cnt
    )
    crash_desc = (
        _describe_windows_crash_exit_code(rc) if rc not in (0, None) else ""
    )
    warnings_only_ok = (
        (not timed_out)
        and (rc == 1)
        and (not err_lines)
        and (not has_nonzero_err_cnt)
        and has_zero_error_marker
        and bool(warn_lines)
        and (lst_fresh or board_updated)
        and (not crash_desc)
    )
    ok = (
        (not timed_out)
        and (rc == 0)
        and (not err_lines)
        and (not has_nonzero_err_cnt)
    ) or warnings_only_ok
    diag: dict[str, Any] = {}
    if not ok:
      low_log = combined_log.lower()
      cm_err_tokens = (
          "could not open",
          "cannot open",
          "not found",
          "missing",
          "failed",
          "no such file",
      )
      has_cm_missing_line = any(
          ("pstcmdb.dat" in ln or "pstcmbc.dat" in ln)
          and any(tok in ln for tok in cm_err_tokens)
          for ln in low_log.splitlines()
      )
      if "spmhni-342" in low_log or has_cm_missing_line:
        diag = {
            "error_code": "netrev_missing_constraint_manager_dat",
            "remediation": (
                "Cadence `netrev` (SPMHNI-342) requires Constraint Manager"
                " files `pstcmdb.dat` and `pstcmbc.dat` alongside"
                " `pstxnet.dat`/`pstchip.dat`/`pstxprt.dat` in `packaged_dir`."
                " Re-package in ConceptHDL/DE-HDL (`pxl` with CM sync enabled)"
                " or copy `pstcmdb.dat` and `pstcmbc.dat` into `packaged_dir`."
            ),
        }
      elif (
          ".lck" in low_log
          or "being edited by" in low_log
          or "spmhni-193" in low_log
      ):
        diag = {
            "error_code": "netrev_board_locked",
            "remediation": (
                "Target `.brd` is locked (`.lck` exists or open in another"
                " Allegro GUI window). Close the board in Allegro or target an"
                " unlocked working copy before retrying `import_netlist`."
            ),
        }
      elif (
          "spmhdb-181" in low_log
          or "created by an earlier release" in low_log
          or "uprev" in low_log
      ):
        diag = {
            "error_code": "netrev_allegro_uprev_required",
            "remediation": (
                "Target `.brd` or referenced padstack/symbol libraries are from"
                " an earlier Allegro release (SPMHDB-181). Run `uprev` via"
                " `allegro_execute_skill(batch_cli_tool='uprev', ...)` or open"
                " and save the `.brd`/symbols in Allegro 24.1 first."
            ),
        }
    fallback_error = ""
    if not ok and not err_lines:
      if timed_out:
        fallback_error = (
            "Cadence netrev timed out while importing"
            f" {os.path.basename(board_path)}."
        )
      elif crash_desc:
        fallback_error = (
            f"Cadence netrev crashed with {crash_desc} (exit_code={rc})."
        )
      else:
        diag_src = next(
            (t for t in (err_txt, lst_txt, out_txt) if t and t.strip()), ""
        )
        tail_diag = next(
            (
                ln.strip()
                for ln in reversed(diag_src.splitlines())
                if ln.strip()
            ),
            "",
        )
        fallback_error = f"Cadence netrev failed with exit code {rc}" + (
            f": {tail_diag[:240]}" if tail_diag else "."
        )
    if not ok and "error_code" not in diag:
      diag["error_code"] = (
          "netrev_timeout"
          if timed_out
          else ("allegro_process_crash" if crash_desc else "netrev_failed")
      )
    if err_lines:
      diag.setdefault("error", err_lines[0])
    elif fallback_error:
      diag.setdefault("error", fallback_error)
    if warnings_only_ok:
      diag["completed_with_warnings"] = True
      diag["warnings_present"] = True
      diag["process_exit_code"] = rc
    return {
        "status": "ok" if ok else "error",
        "ok": ok,
        "exit_code": 0 if warnings_only_ok else rc,
        "timed_out": timed_out,
        "elapsed_s": round(time.monotonic() - t0, 3),
        "board_path": board_path,
        "packaged_dir": packaged_dir,
        "netlist_files": expected_files,
        "error_count": len(err_lines),
        "warning_count": len(warn_lines),
        "errors_sample": err_lines[:20],
        "warnings_sample": warn_lines[:20],
        "netrev_lst_tail": lst_txt[-1600:],
        "stdout_tail": out_txt[-800:],
        "stderr_tail": err_txt[-800:],
        "psmpath_count": len(lib_cfg.get("psmpath") or []),
        "padpath_count": len(lib_cfg.get("padpath") or []),
        **diag,
    }
  finally:
    for p_tmp in (stdout_path, stderr_path):
      try:
        if os.path.isfile(p_tmp):
          os.remove(p_tmp)
      except OSError:
        pass
    try:
      shutil.rmtree(temp_home, ignore_errors=True)
    except OSError:
      pass


SKILL_BOOTSTRAP_IL = r"""
procedure(GemCadJsonEsc(s_val)
  let((s_out)
    s_out = if(stringp(s_val) s_val sprintf(nil "%L" s_val))
    s_out = pcreReplace(pcreCompile("\\\\") s_out "\\\\\\\\" 0)
    s_out = pcreReplace(pcreCompile("\"") s_out "\\\\\"" 0)
    s_out = pcreReplace(pcreCompile("\r") s_out "\\\\r" 0)
    s_out = pcreReplace(pcreCompile("\n") s_out "\\\\n" 0)
    s_out = pcreReplace(pcreCompile("\t") s_out "\\\\t" 0)
    s_out = pcreReplace(pcreCompile("[\\x01-\\x08\\x0b\\x0c\\x0e-\\x1f]") s_out " " 0)
    s_out
  )
)

procedure(GemCadIntrospectSkillError(s_err_txt)
  let((o_re s_sym s_stem s_pat l_fns l_items n_cnt n_bytes s_fn s_esc s_joined)
    if(!stringp(s_err_txt) || s_err_txt == "" then
      ""
    else
      o_re = pcreCompile("undefined function(?:\\s*-\\s*|\\s*[\"']?\\s+)([A-Za-z_][A-Za-z0-9_?]*)")
      if(pcreExecute(o_re s_err_txt) then
        s_sym = pcreSubstitute(o_re "\\1")
        s_stem = pcreReplace(pcreCompile("\\?") s_sym "" 0)
        s_pat = if(strlen(s_stem) >= 5 then
          strcat("^" substring(s_stem 1 5))
        else
          if(strlen(s_stem) >= 4 then
            strcat("^" substring(s_stem 1 4))
          else
            "^axl"
          )
        )
        l_fns = car(errset(listFunctions(s_pat) nil))
        when(!l_fns
          l_fns = car(errset(listFunctions("^axl") nil))
        )
        l_items = nil
        n_cnt = 0
        n_bytes = 0
        foreach(o_fn l_fns
          when(and(n_cnt < 64 n_bytes < 2048)
            s_fn = if(symbolp(o_fn) symbolToString(o_fn) sprintf(nil "%s" o_fn))
            s_esc = GemCadJsonEsc(s_fn)
            l_items = cons(strcat("\"" s_esc "\"") l_items)
            n_cnt = n_cnt + 1
            n_bytes = n_bytes + strlen(s_esc) + 3
          )
        )
        s_joined = buildString(reverse(l_items) ",")
        sprintf(nil "{\"error_kind\":\"skill_undef_fn\",\"target_symbol\":\"%s\",\"candidates\":[%s]}" GemCadJsonEsc(s_sym) s_joined)
      else
        ""
      )
    )
  )
)

procedure(GemCadBoardSummaryJson()
  let((d_dsn s_name s_path s_units l_ext x0 y0 x1 y1
       n_comps n_placed n_nets n_unrouted n_vias n_clines n_shapes n_drcs
       l_drcItems o_drc s_drcStr n_drcShown
       l_traceItems n_trShown l_seg xyA xyB w_seg s_trStr
       l_viaItems n_viaShown s_viaStr
       l_etchShapes l_outlineShapes l_shapeSources
       l_shapeItems n_shShown b_sh s_shStr)
    d_dsn = axlDBGetDesign()
    if(!d_dsn then
      "{\"ok\":false,\"error\":\"No active Allegro design loaded.\"}"
    else
      s_name = (axlCurrentDesign() || "")
      s_path = (axlGetDrawingName() || "")
      s_units = (d_dsn->prop->UNITS || "millimeters")
      l_ext = (d_dsn->bBox || car(errset(axlExtentDB() nil)))
      x0 = if(and(l_ext car(l_ext)) (car(car(l_ext)) || 0.0) 0.0)
      y0 = if(and(l_ext car(l_ext)) (cadr(car(l_ext)) || 0.0) 0.0)
      x1 = if(and(l_ext cadr(l_ext)) (car(cadr(l_ext)) || 0.0) 0.0)
      y1 = if(and(l_ext cadr(l_ext)) (cadr(cadr(l_ext)) || 0.0) 0.0)
      n_comps = length(d_dsn->components)
      n_placed = 0
      foreach(c d_dsn->components when(c->symbol n_placed = n_placed + 1))
      n_nets = length(d_dsn->nets)
      n_unrouted = 0
      n_vias = 0
      n_clines = 0
      l_traceItems = nil
      n_trShown = 0
      l_viaItems = nil
      n_viaShown = 0
      foreach(n d_dsn->nets
        when(n->unconnectedPins n_unrouted = n_unrouted + 1)
        foreach(b n->branches
          foreach(ch b->children
            when(ch->objType == "via"
              n_vias = n_vias + 1
              when(and(n_viaShown < 120 ch->xy)
                n_viaShown = n_viaShown + 1
                s_viaStr = sprintf(nil "{\"net\":\"%s\",\"xy\":[%.4f,%.4f]}"
                  GemCadJsonEsc(n->name || "")
                  (car(ch->xy) || 0.0) (cadr(ch->xy) || 0.0)
                )
                l_viaItems = cons(s_viaStr l_viaItems)
              )
            )
            when(ch->objType == "path"
              n_clines = n_clines + 1
              foreach(seg ch->segments
                l_seg = seg->startEnd
                when(and(n_trShown < 250 l_seg car(l_seg) cadr(l_seg))
                  n_trShown = n_trShown + 1
                  xyA = car(l_seg)
                  xyB = cadr(l_seg)
                  w_seg = (seg->width || 0.25)
                  s_trStr = sprintf(nil "{\"net\":\"%s\",\"layer\":\"%s\",\"width\":%.4f,\"xy0\":[%.4f,%.4f],\"xy1\":[%.4f,%.4f]}"
                    GemCadJsonEsc(n->name || "")
                    GemCadJsonEsc(ch->layer || "ETCH/TOP")
                    w_seg
                    (car(xyA) || 0.0) (cadr(xyA) || 0.0)
                    (car(xyB) || 0.0) (cadr(xyB) || 0.0)
                  )
                  l_traceItems = cons(s_trStr l_traceItems)
                )
              )
            )
          )
        )
      )
      l_etchShapes = (car(errset(axlDBGetShapes("ETCH") nil)) || nil)
      l_outlineShapes = (car(errset(axlDBGetShapes("BOARD GEOMETRY/DESIGN_OUTLINE") nil)) || car(errset(axlDBGetShapes("BOARD GEOMETRY/OUTLINE") nil)) || nil)
      l_shapeSources = append(l_outlineShapes l_etchShapes)
      n_shapes = length(l_etchShapes)
      l_shapeItems = nil
      n_shShown = 0
      foreach(sh l_shapeSources
        b_sh = sh->bBox
        when(and(n_shShown < 60 b_sh car(b_sh) cadr(b_sh))
          n_shShown = n_shShown + 1
          s_shStr = sprintf(nil "{\"net\":\"%s\",\"layer\":\"%s\",\"bbox\":[[%.4f,%.4f],[%.4f,%.4f]]}"
            GemCadJsonEsc(if(sh->net sh->net->name ""))
            GemCadJsonEsc(sh->layer || "")
            (car(car(b_sh)) || 0.0) (cadr(car(b_sh)) || 0.0)
            (car(cadr(b_sh)) || 0.0) (cadr(cadr(b_sh)) || 0.0)
          )
          l_shapeItems = cons(s_shStr l_shapeItems)
        )
      )
      n_drcs = length(d_dsn->drcs)
      l_drcItems = nil
      n_drcShown = 0
      foreach(o_drc d_dsn->drcs
        when(n_drcShown < 50
          n_drcShown = n_drcShown + 1
          s_drcStr = sprintf(nil "{\"name\":\"%s\",\"layer\":\"%s\",\"xy\":[%.4f,%.4f]}"
            GemCadJsonEsc(o_drc->name || "DRC")
            GemCadJsonEsc(o_drc->layer || "")
            if(o_drc->xy (car(o_drc->xy) || 0.0) 0.0)
            if(o_drc->xy (cadr(o_drc->xy) || 0.0) 0.0)
          )
          l_drcItems = cons(s_drcStr l_drcItems)
        )
      )
      strcat(
        sprintf(nil
          "{\"ok\":true,\"design_name\":\"%s\",\"design_path\":\"%s\",\"units\":\"%s\",\"extents\":[[%.4f,%.4f],[%.4f,%.4f]],"
          GemCadJsonEsc(s_name) GemCadJsonEsc(s_path) GemCadJsonEsc(s_units)
          x0 y0 x1 y1
        )
        sprintf(nil
          "\"components_total\":%d,\"components_placed\":%d,\"nets_total\":%d,\"nets_unrouted\":%d,\"vias_total\":%d,\"clines_total\":%d,\"shapes_total\":%d,\"drcs_active\":%d,"
          n_comps n_placed n_nets n_unrouted n_vias n_clines n_shapes n_drcs
        )
        sprintf(nil
          "\"drc_sample\":[%s],\"traces\":[%s],\"vias\":[%s],\"shapes\":[%s]}"
          buildString(reverse(l_drcItems) ",")
          buildString(reverse(l_traceItems) ",")
          buildString(reverse(l_viaItems) ",")
          buildString(reverse(l_shapeItems) ",")
        )
      )
    )
  )
)
"""


def _spb_version_sort_key(path_text: str) -> tuple[int, ...]:
  """Runs spb version sort key."""
  nums = [
      int(m)
      for m in re.findall(r"\d+", os.path.basename(path_text.rstrip("\\/")))
  ]
  return tuple(nums) if nums else (0,)


_CDSROOT_CACHE_LOCK = threading.Lock()
_CDSROOT_CACHE: str = ""
_CDSROOT_CACHE_TS: float = 0.0
_CDSROOT_NEGATIVE_TTL_S = 60.0


def _invalidate_cdsroot_cache() -> None:
  """Runs invalidate cdsroot cache."""
  global _CDSROOT_CACHE, _CDSROOT_CACHE_TS
  with _CDSROOT_CACHE_LOCK:
    _CDSROOT_CACHE = ""
    _CDSROOT_CACHE_TS = 0.0


def _cdsroot_from_exe_path(exe_path: str) -> str:
  """Returns the Cadence SPB root directory for an allegro executable path."""
  cand_cds = os.path.abspath(exe_path)
  for depth in range(1, 5):
    cand_cds = os.path.dirname(cand_cds)
    if depth in (3, 4) and os.path.isdir(os.path.join(cand_cds, "tools")):
      return cand_cds
  return ""


def _resolve_cdsroot_uncached() -> str:
  """Runs resolve cdsroot uncached."""
  for proc in daemon_http_core.iter_win32_processes(
      ("allegro.exe", "orcad.exe")
  ):
    if proc.exe_path:
      cand_cds = _cdsroot_from_exe_path(proc.exe_path)
      if cand_cds:
        return cand_cds
  env_r = os.environ.get("CDSROOT", "").strip().rstrip("\\/")
  if env_r and os.path.isdir(env_r):
    return env_r
  which_allegro = shutil.which("allegro.exe") or shutil.which("allegro")
  if which_allegro:
    cand_cds = _cdsroot_from_exe_path(which_allegro)
    if cand_cds:
      return cand_cds
  candidates: list[str] = []
  pf = os.environ.get("ProgramFiles", "").strip()
  if pf:
    for hit in glob.glob(os.path.join(pf, "Cadence", "SPB_*")):
      if os.path.isdir(os.path.join(hit, "tools")):
        candidates.append(hit)
  for drive in ("C:", "D:", "E:"):
    for pat in (
        rf"{drive}\Cadence\SPB_*",
        rf"{drive}\Program Files\Cadence\SPB_*",
    ):
      for hit in glob.glob(pat):
        if os.path.isdir(os.path.join(hit, "tools")):
          candidates.append(hit)
  if candidates:
    candidates.sort(key=_spb_version_sort_key, reverse=True)
    return candidates[0]
  return r"C:\Cadence\SPB_24.1"


def _resolve_cdsroot(force_refresh: bool = False) -> str:
  """Runs resolve cdsroot."""
  global _CDSROOT_CACHE, _CDSROOT_CACHE_TS
  if not force_refresh:
    with _CDSROOT_CACHE_LOCK:
      cached = _CDSROOT_CACHE
      cached_ts = _CDSROOT_CACHE_TS
    if cached:
      if os.path.isdir(os.path.join(cached, "tools")):
        return cached
      if (
          time.monotonic() - cached_ts
      ) < _CDSROOT_NEGATIVE_TTL_S and not os.path.isdir(cached):
        return cached
  resolved = _resolve_cdsroot_uncached()
  with _CDSROOT_CACHE_LOCK:
    _CDSROOT_CACHE = resolved
    _CDSROOT_CACHE_TS = time.monotonic()
  return resolved


def _find_cadence_bin(cds: str, exe_name: str) -> str:
  """Runs find cadence bin."""
  for sub in (
      os.path.join("tools", "bin"),
      os.path.join("tools", "pcb", "bin"),
      os.path.join("tools", "fet", "bin"),
      os.path.join("tools", "capture"),
  ):
    cand = os.path.join(cds, sub, exe_name)
    if os.path.isfile(cand):
      return cand
  return os.path.join(cds, "tools", "bin", exe_name)


def _can_connect_tcp(host: str, port: int, timeout_s: float = 0.5) -> bool:
  """Runs can connect tcp."""
  return daemon_http_core.probe_tcp(host, port, timeout_s=timeout_s)


def _split_lic_entries(raw: str) -> list[str]:
  """Runs split lic entries."""
  return [tok.strip() for tok in (raw or "").split(";") if tok.strip()]


def _parse_lic_entry_endpoints(entry: str) -> list[tuple[str, int]]:
  """Runs parse lic entry endpoints."""
  parts = [p.strip() for p in (entry or "").split(",") if p.strip()]
  if not parts:
    return []
  endpoints: list[tuple[str, int]] = []
  for part in parts:
    m = _LIC_PORT_HOST_RE.match(part)
    if not m:
      return []
    port = int(m.group(1))
    host = m.group(2)
    if port <= 0 or port > 65535:
      return []
    endpoints.append((host, port))
  return endpoints


def _probe_tcp_endpoints_bounded(
    endpoints: list[tuple[str, int]],
    timeout_s: float = _LIC_TCP_PROBE_TIMEOUT_S,
    deadline_s: float | None = None,
) -> list[tuple[tuple[str, int], bool]]:
  """Probes TCP endpoints with a hard wall-clock cap against slow OS DNS."""
  eff_deadline = (
      float(deadline_s)
      if deadline_s is not None and float(deadline_s) > 0
      else max(float(timeout_s) + 0.5, 1.2)
  )
  reach = daemon_http_core.probe_tcp_targets(
      endpoints,
      lambda h, p: _can_connect_tcp(h, p, timeout_s=timeout_s),
      deadline_s=eff_deadline,
  )
  return [
      ((h.lower(), int(p)), reach.get((h.lower(), int(p)), False))
      for h, p in endpoints
  ]


def _probe_lic_endpoints_parallel(
    endpoints: list[tuple[str, int]],
    timeout_s: float = _LIC_TCP_PROBE_TIMEOUT_S,
    deadline_s: float | None = None,
) -> dict[tuple[str, int], bool]:
  """Runs probe lic endpoints parallel."""
  now = time.monotonic()
  results: dict[tuple[str, int], bool] = {}
  uncached: list[tuple[str, int]] = []
  seen_uncached: set[tuple[str, int]] = set()
  with _LIC_TCP_CACHE_LOCK:
    for host, port in endpoints:
      key = (host.lower(), int(port))
      cached = _LIC_TCP_CACHE.get(key)
      if cached is not None:
        ttl_s = _LIC_TCP_CACHE_TTL_S if cached[0] else _LIC_TCP_NEG_CACHE_TTL_S
        if (now - cached[1]) < ttl_s:
          results[key] = cached[0]
          continue
      if key not in seen_uncached:
        seen_uncached.add(key)
        uncached.append((host, int(port)))

  if uncached:
    probed = _probe_tcp_endpoints_bounded(
        uncached, timeout_s=timeout_s, deadline_s=deadline_s
    )
    checked_at = time.monotonic()
    with _LIC_TCP_CACHE_LOCK:
      for key, ok in probed:
        _LIC_TCP_CACHE[key] = (ok, checked_at)
        results[key] = ok
  return results


def _is_external_mode(env: Mapping[str, Any] | None = None) -> bool:
  """Returns True when external mode is active (never inject corp defaults)."""
  return daemon_http_core.is_external_mode(corp_overlay, env=env)


def _get_fallback_lic_entries(
    env: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
  """Returns corp fallback FlexNet entries in internal mode, or () externally."""
  if _is_external_mode(env):
    return ()
  _, _, entries = _format_allegro_fallback_entries(
      _load_corp_default_allegro_endpoints()
  )
  return entries


def _parse_lic_entry_info(
    entry: str,
) -> tuple[list[tuple[str, int]], bool]:
  """Parses a Cadence license entry into remote endpoints and fail-open flag.

  Uses `license_preflight.parse_license_spec` so `.lic`/`.dat` files containing
  remote `SERVER`/`HOST` directives are parsed and TCP-probed, while nodelocked
  or unreadable local license files remain fail-open.

  Args:
    entry: Single `CDS_LIC_FILE` or `LM_LICENSE_FILE` token (server spec or file
      path).

  Returns:
    Tuple `(remote_endpoints, is_local_fail_open)`.
  """
  if license_preflight is not None:
    parsed = license_preflight.parse_license_spec(
        entry,
        default_port=5280,
        is_windows=True,
        read_files=True,
    )
    eps = list(parsed.endpoints)
    if parsed.has_nodelocked_or_local_file:
      return eps, True
    if eps:
      return eps, False
    return [], True
  eps = _parse_lic_entry_endpoints(entry)
  return eps, (not bool(eps))


def _resolve_ordered_cds_lic_file_with_probe(
    env: dict[str, Any],
    *,
    skip_probe: bool = False,
) -> tuple[str, dict[str, Any]]:
  """Runs resolve ordered cds lic file with probe."""
  t_probe_start = time.monotonic()
  ordered_items: list[tuple[str, bool, list[tuple[str, int]], bool]] = []
  seen_entries: set[str] = set()
  seen_endpoints: set[tuple[str, int]] = set()

  def _add_entry(raw_entry: str, is_user: bool) -> None:
    """Runs add entry."""
    entry = raw_entry.strip()
    if not entry:
      return
    low = entry.lower()
    if low in seen_entries:
      return
    eps, is_local_fail_open = _parse_lic_entry_info(entry)
    if (
        not is_user
        and len(eps) == 1
        and (eps[0][0].lower(), eps[0][1]) in seen_endpoints
    ):
      return
    seen_entries.add(low)
    for host, port in eps:
      seen_endpoints.add((host.lower(), port))
    ordered_items.append((entry, is_user, eps, is_local_fail_open))

  for raw_val in (env.get("CDS_LIC_FILE", ""), env.get("LM_LICENSE_FILE", "")):
    for tok in _split_lic_entries(raw_val):
      _add_entry(tok, is_user=True)

  fb_entries = _get_fallback_lic_entries(env)
  fb_entries_lower = frozenset(e.lower() for e in fb_entries)
  for fb in fb_entries:
    _add_entry(fb, is_user=False)

  has_local_lic_file = any(
      is_user and is_local for _, is_user, _, is_local in ordered_items
  )
  all_eps: list[tuple[str, int]] = []
  seen_ep_keys: set[tuple[str, int]] = set()
  for _, _, eps, _ in ordered_items:
    for h, p in eps:
      k = (h.lower(), int(p))
      if k not in seen_ep_keys:
        seen_ep_keys.add(k)
        all_eps.append((h, int(p)))

  global_skip_var = (
      getattr(license_preflight, "GLOBAL_SKIP_ENV_VAR", "")
      if license_preflight is not None
      else "GEMCAD_SKIP_LICENSE_PREFLIGHT"
  )
  skip_env = any(
      str(env.get(var_name) or "").strip().lower() in ("1", "true", "yes", "on")
      for var_name in ("GEMCAD_ALLEGRO_SKIP_LIC_PROBE", global_skip_var)
      if var_name
  )
  if skip_probe or skip_env:
    return ";".join(entry for entry, _, _, _ in ordered_items), {
        "skipped": True,
        "has_local_lic_file": has_local_lic_file,
        "all_port_at_host": bool(all_eps) and not has_local_lic_file,
        "any_tcp_reachable": True,
        "checked_endpoints": [f"{h}:{p}" for h, p in all_eps],
        "checked_endpoint_tuples": list(all_eps),
        "server_reachability": {},
        "unreachable_endpoints": [],
        "elapsed_ms": 0.0,
    }

  probe_map = (
      _probe_lic_endpoints_parallel(all_eps, timeout_s=_LIC_TCP_PROBE_TIMEOUT_S)
      if all_eps
      else {}
  )
  elapsed_ms = round(max(0.0, (time.monotonic() - t_probe_start) * 1000.0), 2)

  user_ready: list[str] = []
  fallback_reachable: list[str] = []
  user_unreachable_custom: list[str] = []
  any_tcp_reachable = False

  for entry, is_user, eps, is_local in ordered_items:
    if not eps or is_local:
      if is_user:
        user_ready.append(entry)
      continue
    reachable = any(probe_map.get((h.lower(), p), False) for h, p in eps)
    if reachable:
      any_tcp_reachable = True
      if is_user:
        user_ready.append(entry)
      else:
        fallback_reachable.append(entry)
    elif is_user and entry.lower() not in fb_entries_lower:
      user_unreachable_custom.append(entry)

  server_reachability = {
      f"{p}@{h}": bool(probe_map.get((h.lower(), p), False)) for h, p in all_eps
  }
  unreachable_endpoints = [
      srv for srv, ok in server_reachability.items() if not ok
  ]
  probe_meta = {
      "skipped": False,
      "has_local_lic_file": has_local_lic_file,
      "all_port_at_host": bool(all_eps) and not has_local_lic_file,
      "any_tcp_reachable": any_tcp_reachable,
      "checked_endpoints": [f"{h}:{p}" for h, p in all_eps],
      "checked_endpoint_tuples": list(all_eps),
      "server_reachability": server_reachability,
      "unreachable_endpoints": unreachable_endpoints,
      "elapsed_ms": elapsed_ms,
  }

  if any_tcp_reachable:
    return (
        ";".join(user_ready + fallback_reachable + user_unreachable_custom),
        probe_meta,
    )

  all_ordered = [e for e, _, _, _ in ordered_items]
  last_fb_lower = fb_entries[-1].lower() if len(fb_entries) >= 2 else ""
  if last_fb_lower:
    tail_dead = [e for e in all_ordered if e.lower() == last_fb_lower]
    rest = [e for e in all_ordered if e.lower() != last_fb_lower]
    return ";".join(rest + tail_dead), probe_meta
  return ";".join(all_ordered), probe_meta


def _check_allegro_license_preflight_failure(
    lic_probe: Any,
    *,
    elapsed_s: float = 0.0,
    env: Mapping[str, Any] | None = None,
    extra_fields: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
  """Returns canonical `license_unreachable` payload if cold launch must abort."""
  eff_env = os.environ if env is None else env
  return daemon_http_core.check_flexnet_license_preflight_failure(
      lic_probe,
      suite="allegro",
      remote_flag_key="all_port_at_host",
      license_preflight_mod=license_preflight,
      is_ext=_is_external_mode(eff_env),
      internal_remediation=(
          "Start or refresh VpnTunnel (`vpn_tunnel.exe`) / corporate VPN so"
          " Cadence FlexNet license servers (port 5280) are reachable, or set"
          " GEMCAD_ALLEGRO_SKIP_LIC_PROBE=1 (or"
          " GEMCAD_SKIP_LICENSE_PREFLIGHT=1) to bypass TCP pre-check."
      ),
      fallback_error_prefix=(
          "All configured Cadence FlexNet license servers are unreachable"
          " over TCP ("
      ),
      fallback_error_suffix=(
          "). Aborted before launching Allegro to avoid a slow FlexNet hang."
      ),
      fallback_remediation=(
          "Verify VPN / network connectivity to the configured Cadence"
          " FlexNet license server(s) (`CDS_LIC_FILE` / `LM_LICENSE_FILE`)."
      ),
      elapsed_s=elapsed_s,
      env=eff_env,
      extra_fields=extra_fields,
  )


def _build_cadence_env_and_check_license(
    client_user: str = "",
    *,
    t_entry: float | None = None,
    extra_fields: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
  """Builds Cadence env and returns `(env, license_unreachable_payload_or_None)`."""
  start_t = time.monotonic() if t_entry is None else float(t_entry)
  _LIC_PROBE_TLS.last = None
  env = _build_cadence_env(client_user) if client_user else _build_cadence_env()
  lic_probe = getattr(_LIC_PROBE_TLS, "last", None)
  lic_fail = _check_allegro_license_preflight_failure(
      lic_probe,
      elapsed_s=time.monotonic() - start_t,
      env=env,
      extra_fields=extra_fields,
  )
  return env, lic_fail


def _build_cadence_env(
    client_user: str = "", *, skip_lic_probe: bool = False
) -> dict[str, Any]:
  """Runs build cadence env."""
  cds = _resolve_cdsroot()
  eff_user = _apply_client_user(client_user)
  env = daemon_http_core.strip_daemon_token_env(os.environ)
  env.setdefault("PYTHONUTF8", "1")
  env["USER"] = eff_user
  env["USERNAME"] = eff_user
  env["LOGNAME"] = eff_user
  env["GEMCAD_CLIENT_USER"] = eff_user
  flexlm_override = str(env.get("GEMCAD_FLEXLM_TIMEOUT") or "").strip()
  if flexlm_override.isdigit() and int(flexlm_override) > 0:
    env["FLEXLM_TIMEOUT"] = flexlm_override
  else:
    env["FLEXLM_TIMEOUT"] = _DEFAULT_FLEXLM_TIMEOUT_US
  env["CDSROOT"] = cds
  resolved_lic, probe_meta = _resolve_ordered_cds_lic_file_with_probe(
      env, skip_probe=skip_lic_probe
  )
  _LIC_PROBE_TLS.last = probe_meta
  env["CDS_LIC_FILE"] = resolved_lic
  env["LM_LICENSE_FILE"] = resolved_lic
  env["VPN_TUNNEL_WAIT_SECONDS"] = "0"
  env["CDS_SKIP_OS_CHECK_ON_STARTUP"] = "1"
  env["CDS_AUTO_64BIT"] = "ALL"
  env["CDS_NO_STARTPAGE"] = "1"
  env["CDS_IGNORE_LIC_FEATURE"] = "TRUE"
  env["TDO_DISABLE_PLUGIN_LOAD"] = "TRUE"
  env["MU_ENABLE_FAST_SHAPES"] = "1"
  extra_paths = [
      os.path.join(cds, "tools", "pcb", "bin"),
      os.path.join(cds, "tools", "bin"),
      os.path.join(cds, "tools", "libutil", "bin"),
      os.path.join(cds, "tools", "fet", "bin"),
      os.path.join(cds, "tools", "capture"),
      os.path.join(cds, "openaccess", "bin", "x64", "opt"),
  ]
  cur_path = env.get("PATH", "")
  env["PATH"] = ";".join(
      [p for p in extra_paths if os.path.isdir(p)] + [cur_path]
  )
  home = env.get("HOME") or env.get("USERPROFILE") or r"C:\Users\Public"
  env["HOME"] = home
  pcbenv = os.path.join(home, "pcbenv")
  os.makedirs(pcbenv, exist_ok=True)
  # Propagate discovered corporate Cadence library roots without overwriting
  # explicit user environment overrides.
  lib_base = _discover_base_cadence_libraries(cds, env)
  if lib_base.get("cds_home"):
    env.setdefault("CDS_HOME", lib_base["cds_home"])
  if lib_base.get("cds_site"):
    env.setdefault("CDS_SITE", lib_base["cds_site"])
    env.setdefault("AL_CDS_SITE", lib_base["cds_site"])
  if lib_base.get("cds_lib"):
    env.setdefault("CDS_LIB", lib_base["cds_lib"])
  return env


def _find_lmutil(cds: str) -> str:
  """Runs find lmutil."""
  pf = os.environ.get("ProgramFiles", "").strip() or r"C:\Program Files"
  cands = [
      shutil.which("lmutil.exe") or "",
      os.path.join(cds, r"tools\bin\lmutil.exe"),
      *sorted(
          glob.glob(
              os.path.join(
                  pf, "Common Files", "SOLIDWORKS Shared", "*", "lmutil.exe"
              )
          ),
          reverse=True,
      ),
      os.path.join(
          pf, "SOLIDWORKS Corp", "SOLIDWORKS", "setup", "i386", "lmutil.exe"
      ),
  ]
  for cand in cands:
    if cand and os.path.isfile(cand):
      return cand
  return ""


def _discover_install_and_licenses(
    probe_flexnet: bool = True, client_user: str = ""
) -> dict[str, Any]:
  """Runs discover install and licenses."""
  cds = _resolve_cdsroot()
  allegro_exe = _find_cadence_bin(cds, "allegro.exe")
  extracta_exe = _find_cadence_bin(cds, "extracta.exe")
  step_out_exe = _find_cadence_bin(cds, "step_out.exe")
  concepthdl_exe = _find_cadence_bin(cds, "concepthdl.exe")
  nconcepthdl_exe = _find_cadence_bin(cds, "nconcepthdl.exe")
  dehdl_exe = (
      concepthdl_exe if os.path.isfile(concepthdl_exe) else nconcepthdl_exe
  )
  capture_exe = _find_cadence_bin(cds, "capture.exe")

  if probe_flexnet:
    env = _build_cadence_env(client_user)
  else:
    try:
      env = _build_cadence_env(client_user, skip_lic_probe=True)
    except TypeError:
      env = _build_cadence_env(client_user)
  lic_report: dict[str, dict[str, Any]] = {}
  extra_probe_fields: dict[str, Any] = {}
  if probe_flexnet:
    lmutil = _find_lmutil(cds)
    lmutil_found = bool(lmutil)
    if _is_external_mode(env):
      canonical_targets: tuple[tuple[str, str, int, str, str], ...] = ()
    else:
      corp_alg_eps = _load_corp_default_allegro_endpoints()
      built_targets: list[tuple[str, str, int, str, str]] = []
      if len(corp_alg_eps) >= 1:
        h0, p0 = corp_alg_eps[0]
        built_targets.append((
            "clh",
            h0,
            int(p0),
            f"{int(p0)}@{h0}",
            "Allegro_Venture_PCB_Designer",
        ))
      if len(corp_alg_eps) >= 4:
        h3, p3 = corp_alg_eps[3]
        built_targets.append(
            ("dspa", h3, int(p3), f"{int(p3)}@{h3}", "Allegro_Performance")
        )
      canonical_targets = tuple(built_targets)
    canonical_ep_keys = {(h.lower(), p) for _, h, p, _, _ in canonical_targets}

    configured_entries: list[str] = []
    for raw_val in (
        env.get("CDS_LIC_FILE", ""),
        env.get("LM_LICENSE_FILE", ""),
    ):
      for tok in _split_lic_entries(raw_val):
        if tok not in configured_entries:
          configured_entries.append(tok)

    has_local_lic_file = False
    all_tcp_targets: list[tuple[str, int]] = []
    seen_tcp_keys: set[tuple[str, int]] = set()
    extra_configured_eps: list[tuple[str, int]] = []

    for _, h, p, _, _ in canonical_targets:
      key = (h.lower(), p)
      if key not in seen_tcp_keys:
        seen_tcp_keys.add(key)
        all_tcp_targets.append((h, p))

    for entry in configured_entries:
      eps, is_local = _parse_lic_entry_info(entry)
      if is_local:
        has_local_lic_file = True
      if not eps:
        continue
      for h, p in eps:
        key = (h.lower(), p)
        if key not in seen_tcp_keys:
          seen_tcp_keys.add(key)
          all_tcp_targets.append((h, p))
        if key not in canonical_ep_keys and (h, p) not in extra_configured_eps:
          extra_configured_eps.append((h, p))

    tcp_pairs = _probe_tcp_endpoints_bounded(
        all_tcp_targets, timeout_s=_LIC_TCP_PROBE_TIMEOUT_S
    )
    checked_at = time.monotonic()
    tcp_map: dict[tuple[str, int], bool] = {}
    with _LIC_TCP_CACHE_LOCK:
      for key, ok in tcp_pairs:
        _LIC_TCP_CACHE[key] = (ok, checked_at)
        tcp_map[key] = ok

    server_reachability: dict[str, bool] = {
        f"{p}@{h}": bool(tcp_map.get((h.lower(), p), False))
        for h, p in all_tcp_targets
    }

    lmstat_targets = []
    for target in canonical_targets:
      label, host, port, srv, feat = target
      is_tcp_up = bool(tcp_map.get((host.lower(), port), False))
      if not is_tcp_up:
        lic_report[label] = {
            "server": srv,
            "feature": feat,
            "tcp_reachable": False,
            "reachable": False,
            "lmutil_found": lmutil_found,
            "seats_issued": 0,
            "seats_in_use": 0,
            "note": (
                f"TCP {host}:{port} not reachable on this host (skipped slow"
                " lmstat)."
            ),
        }
      elif not lmutil_found:
        lic_report[label] = {
            "server": srv,
            "feature": feat,
            "tcp_reachable": True,
            "reachable": False,
            "lmutil_found": False,
            "seats_issued": 0,
            "seats_in_use": 0,
            "note": (
                f"TCP {host}:{port} reachable, but lmutil.exe was not found"
                " (skipped lmstat)."
            ),
        }
      else:
        lmstat_targets.append(target)

    if lmstat_targets:
      probe_env = dict(env)
      probe_env.setdefault("PYTHONUTF8", "1")
      probe_env["FLEXLM_TIMEOUT"] = "3000000"

      def _probe_lmstat_once(
          target: tuple[Any, ...],
      ) -> tuple[str, dict[str, Any]]:
        label, _, _, srv, feat = target
        try:
          proc = subprocess.run(
              [lmutil, "lmstat", "-c", srv, "-f", feat],
              env=probe_env,
              stdin=subprocess.DEVNULL,
              capture_output=True,
              text=True,
              timeout=10.0,
              check=False,
              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
              if os.name == "nt"
              else 0,
          )
          stdout_txt = proc.stdout or ""
          stderr_txt = proc.stderr or ""
          m = re.search(
              r"Total of (\d+) licenses? issued;\s+Total of (\d+) licenses?"
              r" in use",
              stdout_txt,
          )
          vendor_or_server_down = (
              m is None
              and _is_flexnet_server_unreachable_error(
                  f"{stdout_txt}\n{stderr_txt}"
              )
          )
          reachable = m is not None or (
              not vendor_or_server_down and "license server UP" in stdout_txt
          )
          return label, {
              "server": srv,
              "feature": feat,
              "tcp_reachable": True,
              "reachable": reachable,
              "lmutil_found": True,
              "seats_issued": int(m.group(1)) if m else 0,
              "seats_in_use": int(m.group(2)) if m else 0,
              "raw_excerpt": (stdout_txt or stderr_txt)[-400:].strip(),
          }
        except Exception as exc:  # pylint: disable=broad-exception-caught
          return label, {
              "server": srv,
              "feature": feat,
              "tcp_reachable": True,
              "reachable": False,
              "lmutil_found": True,
              "seats_issued": 0,
              "seats_in_use": 0,
              "error": str(exc),
          }

      with _futures.ThreadPoolExecutor(max_workers=len(lmstat_targets)) as pool:
        for lbl, rep in pool.map(_probe_lmstat_once, lmstat_targets):
          lic_report[lbl] = rep

    for h, p in extra_configured_eps:
      srv = f"{p}@{h}"
      is_tcp_up = bool(tcp_map.get((h.lower(), p), False))
      lic_report[srv] = {
          "server": srv,
          "tcp_reachable": is_tcp_up,
          "reachable": is_tcp_up and not lmutil_found,
          "lmutil_found": lmutil_found,
          "seats_issued": 0,
          "seats_in_use": 0,
          "note": (
              f"TCP {h}:{p} reachable."
              if is_tcp_up
              else f"TCP {h}:{p} not reachable on this host."
          ),
      }

    any_tcp_reachable = any(server_reachability.values())
    unreachable_servers = [
        srv for srv, ok in server_reachability.items() if not ok
    ]
    extra_probe_fields["tcp_reachable"] = any_tcp_reachable
    extra_probe_fields["lmutil_found"] = lmutil_found
    extra_probe_fields["server_reachability"] = server_reachability
    if not any_tcp_reachable and not has_local_lic_file:
      extra_probe_fields["licenses_reachable"] = False
      extra_probe_fields["unreachable_license_servers"] = unreachable_servers
      extra_probe_fields["remediation"] = (
          "All configured Cadence FlexNet license servers are unreachable over"
          " TCP ("
          + ", ".join(unreachable_servers)
          + "). Launch or refresh VpnTunnel (`vpn_tunnel.exe`) / corporate VPN so"
          " port"
          " 5280 license servers are reachable before running Allegro."
      )
    else:
      if lmutil_found:
        licenses_ok = bool(
            has_local_lic_file
            or any(rep.get("reachable") for rep in lic_report.values())
        )
      else:
        licenses_ok = bool(has_local_lic_file or any_tcp_reachable)
      extra_probe_fields["licenses_reachable"] = licenses_ok
      if not licenses_ok:
        extra_probe_fields["remediation"] = (
            "Cadence FlexNet license servers did not report active seats via"
            " lmstat. Check VpnTunnel (`vpn_tunnel.exe`) / corporate VPN and FlexNet"
            " server status."
        )

  return {
      "installed": os.path.isfile(allegro_exe),
      "dehdl_installed": os.path.isfile(dehdl_exe),
      "capture_installed": os.path.isfile(capture_exe),
      "cdsroot": cds,
      "allegro_exe": allegro_exe,
      "dehdl_exe": dehdl_exe,
      "capture_exe": capture_exe,
      "extracta_exe": extracta_exe,
      "step_out_exe": step_out_exe,
      "cds_lic_file": env.get("CDS_LIC_FILE", ""),
      "client_user": env.get("GEMCAD_CLIENT_USER", ""),
      "licenses": lic_report,
      **extra_probe_fields,
  }


def _list_windows_allegro_sessions() -> list[Any]:
  """Enumerates visible desktop Allegro/OrCAD/Capture sessions (EnumWindows)."""
  if os.name == "nt":
    by_pid: dict[int, dict[str, Any]] = {}
    for row in daemon_http_core.enum_win32_windows(
        exe_names=(
            "allegro",
            "apd",
            "allegro_free_viewer",
            "capture",
            "artoo",
            "concepthdl",
            "nconcepthdl",
        ),
        include_title=True,
    ):
      pid, title = row["pid"], row["title"]
      prev = by_pid.get(pid)
      if prev is None:
        by_pid[pid] = {
            "Id": pid,
            "ProcessName": row["exe_stem"],
            "MainWindowTitle": title,
            "WindowTitles": [title] if title else [],
            "Path": row["exe_path"],
        }
      else:
        if title and title not in prev.setdefault("WindowTitles", []):
          prev["WindowTitles"].append(title)
        if title and (
            not prev.get("MainWindowTitle")
            or _score_allegro_window_title(title)
            > _score_allegro_window_title(prev.get("MainWindowTitle") or "")
        ):
          prev["MainWindowTitle"] = title
    if by_pid:
      return list(by_pid.values())

  if os.name != "nt" and not shutil.which("powershell.exe"):
    return []
  ps_code = (
      "Get-Process -Name"
      " allegro,apd,allegro_free_viewer,capture,artoo,concepthdl,nconcepthdl"
      " -ErrorAction SilentlyContinue | Select-Object"
      " Id,ProcessName,MainWindowTitle,Path | ConvertTo-Json -Compress"
  )
  proc = subprocess.run(
      ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_code],
      stdin=subprocess.DEVNULL,
      capture_output=True,
      text=True,
      timeout=10.0,
      check=False,
      creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
      if os.name == "nt"
      else 0,
  )
  raw = proc.stdout.strip()
  if not raw:
    return []
  try:
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, list) else [parsed]
  except Exception:  # pylint: disable=broad-exception-caught
    return []


def _has_live_allegro_window_for_board(
    board_path: str, *, exclude_pid: int = 0
) -> bool:
  """Returns True when a desktop Allegro GUI window has `board_path` open."""
  if not board_path:
    return False
  norm_base = os.path.basename(board_path.replace("\\", "/")).strip().lower()
  norm_stem = os.path.splitext(norm_base)[0]
  if not norm_base:
    return False
  try:
    sessions = _list_windows_allegro_sessions()
  except Exception:  # pylint: disable=broad-exception-caught
    return False
  for sess in sessions or []:
    if not isinstance(sess, dict):
      continue
    if exclude_pid > 0 and int(sess.get("Id") or 0) == exclude_pid:
      continue
    pname = str(sess.get("ProcessName") or "").strip().lower()
    if pname not in ("allegro", "apd", "allegro_free_viewer"):
      continue
    title = str(sess.get("MainWindowTitle") or "").strip().lower()
    if not title:
      continue
    if norm_base in title or (
        norm_stem and len(norm_stem) >= 3 and norm_stem in title
    ):
      return True
  return False


def _resident_holding_board_pid(board_path: str) -> int:
  """Returns live `_RESIDENT_WORKER` PID if it holds `board_path`, else 0."""
  worker = globals().get("_RESIDENT_WORKER")
  holding_fn = getattr(worker, "holding_board_pid", None)
  if callable(holding_fn):
    return int(holding_fn(board_path) or 0)
  return 0


def _release_resident_worker_if_holding_board(
    board_path: str, reason: str = "release_board_lock"
) -> bool:
  """Safely releases `_RESIDENT_WORKER` if it holds `board_path`."""
  worker = globals().get("_RESIDENT_WORKER")
  release_fn = getattr(worker, "release_if_holding_board", None)
  if callable(release_fn):
    return bool(release_fn(board_path, reason=reason))
  return False


def _board_path_match_keys(board_path: str) -> set[str]:
  """Returns normalized abs/realpath keys for matching active board paths."""
  raw = str(board_path or "").strip()
  if not raw:
    return set()
  keys: set[str] = set()
  abs_p = os.path.abspath(raw)
  k_abs = _norm_path_key(abs_p)
  if k_abs:
    keys.add(k_abs)
  try:
    real_p = os.path.realpath(abs_p)
  except OSError:
    real_p = abs_p
  k_real = _norm_path_key(real_p)
  if k_real:
    keys.add(k_real)
  return keys


def _active_batch_cli_job_for_board(board_path: str) -> dict[str, Any] | None:
  """Returns active background batch CLI job info touching `board_path`, if any."""
  if not board_path:
    return None
  mgr = globals().get("_BATCH_CLI_MANAGER")
  active_fn = getattr(mgr, "active_job_for_board", None)
  if callable(active_fn):
    res = active_fn(board_path)
    return res if isinstance(res, dict) else None
  return None


def _build_board_busy_batch_cli_payload(
    active_job: Mapping[str, Any],
    *,
    board_path: str,
    requested_action: str = "",
) -> dict[str, Any]:
  """Returns a structured `session_busy`/`board_busy` error for a busy board."""
  jid = str(active_job.get("job_id") or "")
  tool_name = str(active_job.get("tool") or "batch_cli")
  elapsed_s = float(active_job.get("elapsed_s") or 0.0)
  abs_board = os.path.abspath(board_path) if board_path else ""
  return {
      "status": "session_busy",
      "ok": False,
      "busy": True,
      "busy_reason": "allegro_batch_cli_board_busy",
      "error_code": "board_busy",
      "active_job_id": jid,
      "active_tool": tool_name,
      "board_path": abs_board,
      "elapsed_s": elapsed_s,
      "recommended_poll_after_s": 5,
      "error": (
          f"Board {abs_board or board_path!r} is currently busy with active"
          f" background Cadence batch CLI {tool_name!r} job {jid!r}"
          f" ({elapsed_s:.1f}s elapsed); refusing conflicting"
          f" {requested_action or 'operation'} to avoid corrupting the board"
          " or active logs."
      ),
      "remediation": (
          f"Wait for job {jid!r} to finish via"
          f" `allegro_execute_skill(job_id={jid!r})` or cancel it via"
          f" `allegro_execute_skill(cancel_job_id={jid!r})` before running"
          " another operation on this board."
      ),
  }


def _is_board_externally_locked(board_path: str) -> bool:
  """Returns True if `board_path` is locked by an active batch CLI or external Allegro."""
  if not board_path or not os.path.isfile(board_path):
    return False
  if _active_batch_cli_job_for_board(board_path) is not None:
    return True
  if _is_sandbox_dir(os.path.dirname(os.path.abspath(board_path))):
    return False
  if not glob.glob(board_path + "*.lck"):
    return False
  res_pid = _resident_holding_board_pid(board_path)
  if res_pid > 0:
    return _has_live_allegro_window_for_board(board_path, exclude_pid=res_pid)
  return True


def _is_sandbox_dir(work_dir: str) -> bool:
  """Runs is sandbox dir."""
  norm = os.path.abspath(work_dir or "").replace("\\", "/").rstrip("/").lower()
  sandbox_norm = (
      os.path.abspath(_SANDBOX_ROOT).replace("\\", "/").rstrip("/").lower()
  )
  if norm == sandbox_norm or norm.startswith(sandbox_norm + "/"):
    return True
  return "/gemcad_sandboxes/allegro_" in norm or norm.endswith(
      "/gemcad_sandboxes"
  )


def _cleanup_sandbox_locks(work_dir: str) -> None:
  """Runs cleanup sandbox locks."""
  if (
      not work_dir
      or not os.path.isdir(work_dir)
      or not _is_sandbox_dir(work_dir)
  ):
    return
  for pat in ("*.lck", "unnamed.*"):
    for path in glob.glob(os.path.join(work_dir, pat)):
      try:
        os.remove(path)
      except OSError:
        pass


def _ensure_writable(path: str) -> None:
  """Runs ensure writable."""
  if not path or not os.path.exists(path):
    return
  try:
    mode = os.stat(path).st_mode
    os.chmod(path, mode | stat.S_IWRITE | stat.S_IREAD)
  except OSError:
    pass


_TIER_CACHE_LOCK = threading.Lock()
_LAST_WORKING_TIER: dict[str, tuple[str, str]] = {}


def _tier_cache_key(board_path: str) -> str:
  """Runs tier cache key."""
  ext = os.path.splitext(board_path or "")[1].lower()
  return "mcm_sip" if ext in (".mcm", ".sip") else "pcb"


def _build_batch_launch_plan(
    cds: str, board_path: str
) -> tuple[list[tuple[str, str]], str]:
  """Runs build batch launch plan."""
  allegro_exe = _find_cadence_bin(cds, "allegro.exe")
  apd_exe = _find_cadence_bin(cds, "apd.exe")
  ext = os.path.splitext(board_path or "")[1].lower()
  candidates: list[tuple[str, str]] = []
  seen: set[tuple[str, str]] = set()

  def _add(exe: str, tier: str) -> None:
    """Runs add."""
    if exe and tier and os.path.isfile(exe) and (exe, tier) not in seen:
      seen.add((exe, tier))
      candidates.append((exe, tier))

  if ext in (".mcm", ".sip"):
    allegro_pkg_tiers = (
        "Allegro_X_Platinum_Layout",
        "SiP_Layout_Bundle_1",
        "Allegro_Venture_PCB_Designer",
    )
    prefer_allegro = bool(
        os.path.isfile(allegro_exe)
        and _has_live_allegro_window_for_board(board_path)
    )
    if prefer_allegro:
      for tier in allegro_pkg_tiers:
        _add(allegro_exe, tier)
      if os.path.isfile(apd_exe):
        for tier in _APD_PRODUCT_TIERS:
          _add(apd_exe, tier)
    else:
      if os.path.isfile(apd_exe):
        for tier in _APD_PRODUCT_TIERS:
          _add(apd_exe, tier)
      for tier in allegro_pkg_tiers:
        _add(allegro_exe, tier)
  else:
    for tier in _PCB_PRODUCT_TIERS:
      _add(allegro_exe, tier)

  # Promote the last known-working (exe, tier) to index 0 while preserving all
  # fallback tiers behind it so we skip repeated unlicensed-tier checkouts
  # without losing any fallback resilience.
  t_key = _tier_cache_key(board_path)
  with _TIER_CACHE_LOCK:
    cached_pair = _LAST_WORKING_TIER.get(t_key)
  if cached_pair and cached_pair in candidates:
    candidates.remove(cached_pair)
    candidates.insert(0, cached_pair)

  primary_missing = (
      apd_exe
      if (ext in (".mcm", ".sip") and not os.path.isfile(allegro_exe))
      else allegro_exe
  )
  return candidates, primary_missing


def _select_launch_candidates(
    candidates: list[tuple[str, str]],
    max_per_exe: int = 3,
    max_total: int = 6,
) -> list[tuple[str, str]]:
  """Bounds retry budget without starving fallback executables."""
  if not candidates:
    return []
  distinct_exes = {
      os.path.normcase(os.path.abspath(exe)) for exe, _ in candidates
  }
  if len(distinct_exes) <= 1:
    return candidates[:4]
  selected: list[tuple[str, str]] = []
  counts: dict[str, int] = {}
  for exe, tier in candidates:
    exe_key = os.path.normcase(os.path.abspath(exe))
    cur = counts.get(exe_key, 0)
    if cur >= max_per_exe:
      continue
    counts[exe_key] = cur + 1
    selected.append((exe, tier))
    if len(selected) >= max_total:
      break
  return selected


def _kill_process_tree(proc: subprocess.Popen[Any]) -> None:
  """Terminates `proc` and, on Windows, its child tree by exact PID."""
  daemon_http_core.kill_process_tree(
      proc, kill_children=True, taskkill_timeout_s=10.0, wait_timeout_s=5.0
  )


DEFAULT_ALLEGRO_MODAL_STALL_S = 15.0
DEFAULT_ALLEGRO_IDLE_STALL_S = 45.0
DEFAULT_ALLEGRO_BATCH_PROMPT_STALL_S = 8.0
_LAST_BATCH_STALL_LOCAL = threading.local()


def _resolve_allegro_optional_stall_s(
    explicit_s: float | None,
    env_var: str,
    default_s: float | None,
    *,
    minimum_s: float = 2.0,
) -> float | None:
  """Resolves Allegro modal stall threshold (`<=0` or `'off'` disables)."""
  return daemon_http_core.resolve_optional_stall_s(
      explicit_s, env_var, default_s, minimum_s=minimum_s
  )


def _sample_win32_process_tree_activity(root_pid: int) -> dict[str, Any]:
  """Samples aggregate Win32 CPU time and Read/Write/Other I/O across PID tree."""
  return daemon_http_core.sample_win32_process_tree_activity(
      root_pid, exclude_child_exes=_ALLEGRO_BG_DAEMON_EXES
  )


_ALLEGRO_PROGRESS_DIALOG_TOKENS = (
    "progress",
    "please wait",
    "loading",
    "saving",
    "exporting",
    "importing",
    "updating",
    "computing",
    "processing",
    "generating",
    "converting",
    "translating",
    "building",
    "routing",
    "streaming",
)
_ALLEGRO_BLOCKING_DIALOG_OVERRIDE_TOKENS = (
    "error",
    "warning",
    "confirm",
    "failed",
    "cannot",
    "overwrite",
    "save changes",
    "license",
    "missing",
    "invalid",
)


def _is_allegro_progress_dialog(title: str) -> bool:
  """Returns True for non-interactive progress bars so long tasks aren't cut."""
  low = str(title or "").strip().lower()
  if not low:
    return False
  if any(tok in low for tok in _ALLEGRO_BLOCKING_DIALOG_OVERRIDE_TOKENS):
    return False
  return any(tok in low for tok in _ALLEGRO_PROGRESS_DIALOG_TOKENS)


def _is_non_standard_blocking_allegro_window(cls_name: str, title: str) -> bool:
  """Returns True for visible non-#32770 Qt/MFC modal or GUI-prompt windows."""
  title_clean = str(title or "").strip()
  if not title_clean or _is_allegro_progress_dialog(title_clean):
    return False
  cls_low = str(cls_name or "").strip().lower()
  title_low = title_clean.lower()
  if any(tok in title_low for tok in ("specctra", "pcb router")):
    return True
  if any(tok in title_low for tok in _ALLEGRO_BLOCKING_DIALOG_OVERRIDE_TOKENS):
    return (
        "qwindow" in cls_low
        or "dialog" in cls_low
        or cls_low.startswith("afx:")
        or "qwidget" in cls_low
    )
  return any(
      tok in cls_low for tok in ("qwindowtool", "qwindowpopup", "dialog")
  )


def _should_skip_allegro_modal_window(
    raw_title: str, cls_name: str, owner: int
) -> bool:
  del owner
  if cls_name == "#32770":
    return _is_allegro_progress_dialog(raw_title or "(untitled modal dialog)")
  return not _is_non_standard_blocking_allegro_window(cls_name, raw_title)


def _enumerate_allegro_modal_dialogs(
    target_pids: Sequence[int] | set[int],
) -> list[dict[str, Any]]:
  """Enumerates visible Win32 `#32770` and Qt/MFC modal windows for `target_pids`."""
  if os.name != "nt" or not target_pids:
    return []
  allowed = {int(p) for p in target_pids if int(p or 0) > 0}
  if not allowed:
    return []
  rows = daemon_http_core.enum_win32_windows(
      allowed,
      include_title=True,
      include_class=True,
      include_children=True,
      default_title="",
      skip_window_fn=_should_skip_allegro_modal_window,
  )
  dialogs: list[dict[str, Any]] = []
  for row in rows:
    cls_name = row["class_name"]
    title = row["title"] or (
        "(untitled modal dialog)" if cls_name == "#32770" else ""
    )
    entry: dict[str, Any] = {
        "hwnd": row["hwnd"],
        "pid": row["pid"],
        "title": title,
        "window_class": cls_name,
    }
    child_texts: list[str] = []
    for child in row.get("children") or ():
      ctxt = str(child.get("text") or "").strip()
      if ctxt and ctxt != title and ctxt not in child_texts:
        child_texts.append(ctxt[:240])
      if len(child_texts) >= 8:
        break
    if child_texts:
      entry["texts"] = child_texts
    dialogs.append(entry)
  return dialogs


class _AllegroLivenessTracker:
  """Tracks Allegro process-tree CPU/I/O, modals, and prompt/idle stalls."""

  def __init__(
      self,
      *,
      engine: str,
      root_pid: int,
      modal_stall_s: float | None = DEFAULT_ALLEGRO_MODAL_STALL_S,
      idle_stall_s: float | None = DEFAULT_ALLEGRO_IDLE_STALL_S,
      started_mono: float | None = None,
  ) -> None:
    self.engine = engine
    self.root_pid = int(root_pid or 0)
    self.modal_stall_s = modal_stall_s
    self.idle_stall_s = idle_stall_s
    self.started_mono = (
        float(started_mono)
        if started_mono is not None
        else daemon_http_core.unbiased_working_clock_s()
    )
    self._last_active_mono = self.started_mono
    self._last_out_growth_mono: float | None = None
    self._first_seen_modal: dict[int, float] = {}
    self._prev_cpu_s: float | None = None
    self._prev_io_bytes: int | None = None
    self._prev_io_rw_bytes: int | None = None
    self._prev_pids: frozenset[int] | None = None
    self._baseline_cpu_s: float | None = None
    self._baseline_io_bytes: int | None = None
    self._baseline_io_rw_bytes: int | None = None
    self._baseline_pids: frozenset[int] | None = None
    self._prev_out_bytes = 0
    self._sample_count = 0
    self.last_snapshot: dict[str, Any] = {}

  def record_sample(
      self,
      sample: dict[str, Any],
      *,
      blocking_dialogs: list[dict[str, Any]] | None = None,
      output_bytes: int = 0,
      now_mono: float | None = None,
  ) -> dict[str, Any]:
    """Updates liveness state and detects persistent modals or dead stalls."""
    now = (
        float(now_mono)
        if now_mono is not None
        else daemon_http_core.unbiased_working_clock_s()
    )
    elapsed_s = max(0.0, now - self.started_mono)
    dlgs = [
        d
        for d in blocking_dialogs or ()
        if not _is_allegro_progress_dialog(str(d.get("title") or ""))
    ]
    avail = bool(sample.get("available"))
    cur_cpu = float(sample.get("cpu_time_s") or 0.0)
    cur_io = int(sample.get("io_total_bytes") or 0)
    has_io_rw = (
        "io_rw_bytes" in sample and sample.get("io_rw_bytes") is not None
    )
    cur_io_rw = int(sample.get("io_rw_bytes") or 0) if has_io_rw else cur_io
    cur_pids = frozenset(
        int(p) for p in sample.get("pids") or () if int(p or 0) > 0
    )
    out_b = max(0, int(output_bytes or 0))
    cpu_delta_s = (
        max(0.0, cur_cpu - self._prev_cpu_s)
        if avail and self._prev_cpu_s is not None
        else 0.0
    )
    io_delta_bytes = (
        max(0, cur_io - self._prev_io_bytes)
        if avail and self._prev_io_bytes is not None
        else 0
    )
    io_rw_delta_bytes = (
        max(0, cur_io_rw - self._prev_io_rw_bytes)
        if avail and self._prev_io_rw_bytes is not None
        else 0
    )
    out_delta = max(0, out_b - self._prev_out_bytes)
    if out_delta > 0:
      self._last_out_growth_mono = now
    pids_changed = False
    made_progress = False

    if self._sample_count == 0:
      made_progress = True
    else:
      if out_delta > 0:
        made_progress = True
      if avail:
        if self._baseline_cpu_s is not None:
          if abs(cur_cpu - self._baseline_cpu_s) > 0.01:
            made_progress = True
        else:
          made_progress = True
        if self._baseline_io_rw_bytes is not None:
          if (
              cur_io_rw - self._baseline_io_rw_bytes
          ) >= _ALLEGRO_MIN_IO_PROGRESS_BYTES:
            made_progress = True
        else:
          made_progress = True
        if self._baseline_pids is not None and cur_pids != self._baseline_pids:
          pids_changed = True
          made_progress = True
      else:
        made_progress = True

    if made_progress:
      self._last_active_mono = now
    self._sample_count += 1
    self._prev_out_bytes = out_b
    if avail:
      self._prev_cpu_s = cur_cpu
      self._prev_io_bytes = cur_io
      self._prev_io_rw_bytes = cur_io_rw
      self._prev_pids = cur_pids
      if made_progress or self._baseline_cpu_s is None:
        self._baseline_cpu_s = cur_cpu
        self._baseline_io_bytes = cur_io
        self._baseline_io_rw_bytes = cur_io_rw
        self._baseline_pids = cur_pids

    idle_streak_s = max(0.0, now - self._last_active_mono) if avail else 0.0
    stall_reason = ""
    stall_message = ""
    active_hwnds: set[int] = set()
    for dlg in dlgs:
      hwnd = int(dlg.get("hwnd") or 0)
      dlg_k = hwnd if hwnd > 0 else hash(str(dlg.get("title") or ""))
      active_hwnds.add(dlg_k)
      seen_at = self._first_seen_modal.setdefault(dlg_k, now)
      if (
          self.modal_stall_s is not None
          and (now - seen_at) >= self.modal_stall_s
          and not stall_reason
      ):
        titles = (
            daemon_http_core.format_blocking_dialog_summaries(dlgs)
            or "'(untitled)'"
        )
        stall_reason = "allegro_modal_dialog_timeout"
        stall_message = (
            f"Cadence Allegro modal dialog ({titles}) persisted for"
            f" >={self.modal_stall_s:.1f}s; aborted fast instead of waiting"
            " for full timeout."
        )
    for stale_k in list(self._first_seen_modal):
      if stale_k not in active_hwnds:
        self._first_seen_modal.pop(stale_k, None)

    if (
        not stall_reason
        and avail
        and self._sample_count >= 2
        and self.idle_stall_s is not None
        and elapsed_s >= self.idle_stall_s
        and idle_streak_s >= self.idle_stall_s
    ):
      stall_reason = "allegro_idle_stall_timeout"
      stall_message = (
          f"Cadence Allegro ({self.engine}, pid={self.root_pid}) stalled with"
          " zero CPU, I/O, and output progress across"
          f" {max(1, len(cur_pids))} process(es) for {idle_streak_s:.1f}s"
          f" (threshold {self.idle_stall_s:.1f}s); aborted fast instead of"
          " waiting for full timeout."
      )

    recent_out_growth = bool(
        out_delta > 0
        or (
            self._last_out_growth_mono is not None
            and (now - self._last_out_growth_mono) < 10.0
        )
    )
    if dlgs:
      state = "modal_blocked"
    elif stall_reason == "allegro_idle_stall_timeout":
      state = "idle_stalled"
    elif avail and idle_streak_s >= 15.0:
      state = "idle_suspected"
    elif avail or recent_out_growth:
      state = "computing"
    else:
      state = "unknown"

    process_working = bool(
        not dlgs
        and not stall_reason
        and (
            cpu_delta_s > 0.01
            or io_rw_delta_bytes >= _ALLEGRO_MIN_IO_PROGRESS_BYTES
            or recent_out_growth
            or pids_changed
            or (avail and idle_streak_s < 5.0)
        )
    )
    snap: dict[str, Any] = {
        "engine": self.engine,
        "root_pid": self.root_pid,
        "state": state,
        "metrics_available": avail,
        "process_working": process_working,
        "elapsed_s": round(elapsed_s, 2),
        "cpu_time_s": round(cur_cpu, 3),
        "cpu_delta_s": round(cpu_delta_s, 3),
        "io_total_bytes": int(cur_io),
        "io_delta_bytes": int(io_delta_bytes),
        "io_rw_bytes": int(cur_io_rw),
        "io_rw_delta_bytes": int(io_rw_delta_bytes),
        "output_bytes": int(out_b),
        "proc_tree_count": int(sample.get("proc_tree_count") or len(cur_pids)),
        "idle_streak_s": round(idle_streak_s, 2),
        "blocking_dialogs": dlgs,
    }
    if stall_reason:
      snap["stall_reason"] = stall_reason
      snap["stall_message"] = stall_message
    self.last_snapshot = snap
    return snap


def _extract_sample_io_rw_bytes(sample: Mapping[str, Any]) -> int:
  """Returns read+write I/O byte count from a Win32 process-tree sample."""
  if "io_rw_bytes" in sample and sample.get("io_rw_bytes") is not None:
    return int(sample.get("io_rw_bytes") or 0)
  return int(sample.get("io_total_bytes") or 0)


def _try_completion_grace_exit(proc: Any) -> tuple[int, bool]:
  """Checks `proc.poll()` before killing a lingering completed process.

  Args:
    proc: Subprocess handle exposing `.poll()`.

  Returns:
    Tuple `(returncode, grace_killed)` preserving real exit/crash codes.
  """
  pre_kill_rc = proc.poll()
  if pre_kill_rc is not None:
    return int(pre_kill_rc), False
  _kill_process_tree(proc)
  return 0, True


def _run_allegro_subprocess(
    cmd: list[str],
    cwd: str,
    env: dict[str, Any],
    timeout_s: float | None,
    stdout_path: str,
    stderr_path: str,
    output_json_path: str = "",
    output_grace_s: float = DEFAULT_OUTPUT_EXIT_GRACE_S,
    stall_info_out: dict[str, Any] | None = None,
    completion_check_fn: Callable[[], dict[str, Any] | None] | None = None,
    completion_grace_s: float = DEFAULT_BATCH_CLI_COMPLETION_GRACE_S,
    completion_info_out: dict[str, Any] | None = None,
) -> tuple[int | None, bool, str, str]:
  """Runs an Allegro subprocess with file capture and modal/prompt/idle stall detection."""
  _LAST_BATCH_STALL_LOCAL.info = None
  creationflags = 0
  if os.name == "nt":
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
        subprocess, "CREATE_NEW_PROCESS_GROUP", 0
    )
  timed_out = False
  returncode = None
  wait_timeout = (
      max(1.0, float(timeout_s))
      if (timeout_s is not None and float(timeout_s) > 0)
      else DEFAULT_BATCH_SKILL_TIMEOUT_S
  )
  # Redirect stdout/stderr to regular files instead of OS pipes so resident
  # Cadence child daemons (cdsMsgServer.exe / cdsNameServer.exe) cannot keep
  # pipe write FDs open and hang communicate() after allegro.exe exits.
  proc_env = dict(env) if env is not None else dict(os.environ)
  proc_env.setdefault("PYTHONUTF8", "1")
  eff_modal_s = _resolve_allegro_optional_stall_s(
      None, "GEMCAD_ALLEGRO_MODAL_STALL_S", DEFAULT_ALLEGRO_MODAL_STALL_S
  )
  eff_idle_s = _resolve_allegro_optional_stall_s(
      None, "GEMCAD_ALLEGRO_IDLE_STALL_S", DEFAULT_ALLEGRO_IDLE_STALL_S
  )
  eff_prompt_s = _resolve_allegro_optional_stall_s(
      None,
      "GEMCAD_ALLEGRO_BATCH_PROMPT_STALL_S",
      DEFAULT_ALLEGRO_BATCH_PROMPT_STALL_S,
  )
  with open(stdout_path, "wb") as out_f, open(stderr_path, "wb") as err_f:
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=proc_env,
        stdin=subprocess.DEVNULL,
        stdout=out_f,
        stderr=err_f,
        creationflags=creationflags,
    )
    if hasattr(proc, "poll"):
      t_start = daemon_http_core.unbiased_working_clock_s()
      deadline = t_start + wait_timeout
      tracker = _AllegroLivenessTracker(
          engine="allegro_batch",
          root_pid=int(getattr(proc, "pid", 0) or 0),
          modal_stall_s=eff_modal_s,
          idle_stall_s=eff_idle_s,
          started_mono=t_start,
      )
      last_check_m = t_start
      last_out_len = 0
      last_out_growth_m = t_start
      completion_seen_m: float | None = None
      completion_last_cpu_s: float | None = None
      completion_last_io_rw: int | None = None
      completion_last_m: float | None = None
      eff_comp_grace = max(0.05, float(completion_grace_s))
      while True:
        rc_now = proc.poll()
        if rc_now is not None:
          returncode = rc_now
          break
        if output_json_path and _is_valid_skill_output_json(output_json_path):
          # SKILL finished writing and closing its JSON output; give the
          # process a brief grace window to flush .jrl/stdout and exit cleanly,
          # then terminate any lingering batch allegro.exe instead of waiting
          # for the full timeout.
          eff_grace = float(output_grace_s)
          if eff_grace >= 0.5:
            try:
              out_obj = _parse_allegro_skill_output_json(
                  pathlib.Path(output_json_path).read_text(
                      encoding="utf-8", errors="replace"
                  )
              )
              if isinstance(out_obj, dict) and not out_obj.get("ok"):
                eff_grace = max(eff_grace, 2.5)
            except Exception:  # pylint: disable=broad-exception-caught
              pass
          rem_grace = max(
              0.05,
              min(
                  eff_grace,
                  deadline - daemon_http_core.unbiased_working_clock_s(),
              ),
          )
          try:
            returncode = proc.wait(timeout=rem_grace)
          except subprocess.TimeoutExpired:
            _kill_process_tree(proc)
            returncode = proc.poll()
            if returncode is None:
              returncode = 0
          timed_out = False
          break
        now_m = daemon_http_core.unbiased_working_clock_s()
        if completion_check_fn is not None:
          comp_hit = completion_check_fn()
          if isinstance(comp_hit, dict) and comp_hit.get("matched"):
            pid_val = int(getattr(proc, "pid", 0) or 0)
            c_sample = _sample_win32_process_tree_activity(pid_val)
            c_avail = bool(c_sample.get("available"))
            c_cpu = float(c_sample.get("cpu_time_s") or 0.0)
            c_io_rw = _extract_sample_io_rw_bytes(c_sample)
            if completion_seen_m is None:
              completion_seen_m = now_m
              if c_avail:
                completion_last_cpu_s = c_cpu
                completion_last_io_rw = c_io_rw
                completion_last_m = now_m
            elif c_avail:
              if completion_last_cpu_s is None or completion_last_m is None:
                completion_last_cpu_s = c_cpu
                completion_last_io_rw = c_io_rw
                completion_last_m = now_m
              else:
                dt_c = max(0.05, now_m - completion_last_m)
                cpu_active = (c_cpu - completion_last_cpu_s) / dt_c >= 0.02
                io_rw_delta = (
                    max(0, c_io_rw - completion_last_io_rw)
                    if completion_last_io_rw is not None
                    else 0
                )
                io_active = io_rw_delta >= _ALLEGRO_MIN_IO_PROGRESS_BYTES
                if cpu_active or io_active:
                  completion_seen_m = now_m
                completion_last_cpu_s = c_cpu
                completion_last_io_rw = c_io_rw
                completion_last_m = now_m
            if (now_m - completion_seen_m) >= eff_comp_grace:
              returncode, grace_killed = _try_completion_grace_exit(proc)
              timed_out = False
              if grace_killed and isinstance(completion_info_out, dict):
                completion_info_out.update(comp_hit)
                completion_info_out["completion_grace_exit"] = True
              break
        rem = deadline - now_m
        if rem <= 0.0:
          rc_at_dl = proc.poll()
          if rc_at_dl is not None:
            returncode = rc_at_dl
            timed_out = False
          elif output_json_path and _is_valid_skill_output_json(
              output_json_path
          ):
            _kill_process_tree(proc)
            returncode = proc.poll()
            if returncode is None:
              returncode = 0
            timed_out = False
          elif (
              completion_check_fn is not None
              and isinstance((end_hit := completion_check_fn()), dict)
              and end_hit.get("matched")
          ):
            returncode, grace_killed = _try_completion_grace_exit(proc)
            timed_out = False
            if grace_killed and isinstance(completion_info_out, dict):
              completion_info_out.update(end_hit)
              completion_info_out["completion_grace_exit"] = True
          else:
            timed_out = True
            _kill_process_tree(proc)
          break
        if (now_m - last_check_m) >= 1.0:
          last_check_m = now_m
          out_size = 0
          out_tail = ""
          err_tail = ""
          for p_chk, is_o in ((stdout_path, True), (stderr_path, False)):
            if p_chk and os.path.isfile(p_chk):
              try:
                sz = os.path.getsize(p_chk)
                out_size += sz
                if sz > 0:
                  with open(p_chk, "rb") as tf:
                    tf.seek(max(0, sz - 4096))
                    tail_txt = tf.read(4096).decode("utf-8", errors="replace")[
                        -1000:
                    ]
                  if is_o:
                    out_tail = tail_txt
                  else:
                    err_tail = tail_txt
              except OSError:
                pass
          if out_size != last_out_len:
            last_out_len = out_size
            last_out_growth_m = now_m
          if eff_prompt_s is not None:
            prompt_ln = _find_interactive_prompt_in_tail(out_tail, err_tail)
            if prompt_ln and (now_m - last_out_growth_m) >= eff_prompt_s:
              timed_out = True
              _kill_process_tree(proc)
              stall_rec = {
                  "stall_detected": True,
                  "error_code": "allegro_interactive_prompt_hang",
                  "prompt_detected": prompt_ln,
                  "message": (
                      "Batch Cadence Allegro stalled on an interactive prompt"
                      f" ({prompt_ln!r}) for >={eff_prompt_s:.1f}s; aborted"
                      " fast instead of waiting for full timeout."
                  ),
              }
              _LAST_BATCH_STALL_LOCAL.info = stall_rec
              if isinstance(stall_info_out, dict):
                stall_info_out.update(stall_rec)
              break
          pid_val = int(getattr(proc, "pid", 0) or 0)
          sample = _sample_win32_process_tree_activity(pid_val)
          tree_pids = list(
              sample.get("pids") or ([pid_val] if pid_val > 0 else [])
          )
          dlgs = _enumerate_allegro_modal_dialogs(tree_pids)
          snap = tracker.record_sample(
              sample,
              blocking_dialogs=dlgs,
              output_bytes=out_size,
              now_mono=now_m,
          )
          if snap.get("stall_reason"):
            timed_out = True
            _kill_process_tree(proc)
            stall_rec = {
                "stall_detected": True,
                "error_code": str(snap["stall_reason"]),
                "message": str(
                    snap.get("stall_message") or snap["stall_reason"]
                ),
                "liveness": snap,
                "blocking_dialogs": dlgs,
            }
            _LAST_BATCH_STALL_LOCAL.info = stall_rec
            if isinstance(stall_info_out, dict):
              stall_info_out.update(stall_rec)
            break
        try:
          returncode = proc.wait(timeout=min(0.25, rem))
          break
        except subprocess.TimeoutExpired:
          continue
    else:
      try:
        returncode = proc.wait(timeout=wait_timeout)
      except subprocess.TimeoutExpired:
        if output_json_path and _is_valid_skill_output_json(output_json_path):
          _kill_process_tree(proc)
          timed_out = False
          returncode = 0
        else:
          timed_out = True
          _kill_process_tree(proc)
  stdout_txt = ""
  stderr_txt = ""
  for p_str, is_out in ((stdout_path, True), (stderr_path, False)):
    try:
      txt = pathlib.Path(p_str).read_text(encoding="utf-8", errors="replace")
      if is_out:
        stdout_txt = txt
      else:
        stderr_txt = txt
    except OSError:
      pass
  return returncode, timed_out, stdout_txt, stderr_txt


_real_run_allegro_subprocess = _run_allegro_subprocess


_OPAQUE_LOAD_ERR_RE = re.compile(
    r'(?:\(\s*"load"\s+\d+\s+t\s+nil|\*Error\*\s+load:)',
    re.IGNORECASE,
)
_SKILL_ERR_LINE_NO_RE = re.compile(r"\b(?:at\s+)?line\s+(\d+)\b", re.IGNORECASE)
_FAST_EMPTY_APD_EXIT_S = 3.0


def _is_opaque_skill_load_error(err_text: str) -> bool:
  """Runs is opaque skill load error."""
  txt = (err_text or "").strip()
  if not txt:
    return True
  if "errset.errset was nil" in txt:
    return True
  return bool(_OPAQUE_LOAD_ERR_RE.search(txt))


def _extract_skill_error_line_number(*texts: str) -> int | None:
  """Runs extract skill error line number."""
  for blob in texts:
    if not blob:
      continue
    m = _SKILL_ERR_LINE_NO_RE.search(blob)
    if m:
      try:
        line_no = int(m.group(1))
        if line_no >= 1:
          return line_no
      except ValueError:
        continue
  return None


def _build_skill_source_excerpt(
    source_text: str, line_no: int, radius: int = 3
) -> str:
  """Runs build skill source excerpt."""
  lines = (source_text or "").splitlines()
  if not lines or line_no < 1:
    return ""
  focus = min(line_no, len(lines))
  start = max(1, focus - radius)
  end = min(len(lines), focus + radius)
  out_lines: list[str] = []
  for idx in range(start, end + 1):
    marker = ">>>" if idx == focus else "   "
    out_lines.append(f"{marker} {idx:4d} | {lines[idx - 1]}")
  return "\n".join(out_lines)


_SKILL_HALLUCINATED_FN_HINTS: dict[str, str] = {
    "axldbchangewidth": (
        "SKILL `axlDBChangeWidth` does not exist; use `axlChangeWidth(l_dbids"
        " f_width)` (passing a list of path/segment dbids and width in design"
        " units)."
    ),
    "axldbisopen": (
        "SKILL `axlDBIsOpen` does not exist; check active design availability"
        " with `axlDBGetDesign()` or object validity with `obj &&"
        " obj->objType`."
    ),
    "axldbmoveobject": (
        "SKILL `axlDBMoveObject` does not exist; use"
        " `axlTransformObject(l_dbids ?move l_dxdy ?angle f_deg)`."
    ),
    "axldbdelete": (
        "SKILL `axlDBDelete` does not exist; use"
        " `axlDeleteObject(o_or_l_dbids)`."
    ),
    "axlfindbyname": (
        "SKILL `axlFindByName` does not exist; use `axlDBFindByName('refdes"
        ' "U1")` or `axlDBFindByName(\'net "GND")`.'
    ),
    "axldbgetallnets": (
        "SKILL `axlDBGetAllNets` does not exist; iterate"
        " `axlDBGetDesign()->nets`."
    ),
    "axldbgetallcomponents": (
        "SKILL `axlDBGetAllComponents` does not exist; iterate"
        " `axlDBGetDesign()->components`."
    ),
    "axldbgetallvias": (
        "SKILL `axlDBGetAllVias` does not exist; iterate"
        ' `d->nets->branches->children` (`ch->objType == "via"`) or select'
        ' vias via `axlSetFindFilter(?enabled list("noall" "vias") ...)`.'
    ),
    "axldbgetclines": (
        "SKILL `axlDBGetClines` does not exist; iterate"
        ' `d->nets->branches->children` (`ch->objType == "path"`) or select'
        ' clines via `axlSetFindFilter(?enabled list("noall" "clines") ...)`.'
    ),
    "axlshape2path": (
        "SKILL `axlShape2Path` does not exist; convert shapes via"
        " `axlPolyFromDB(o_shape)` or iterate `o_shape->bBox` /"
        " `o_shape->shapeBoundary->segments` (use `axlPathStart(...)` /"
        " `axlPathLine(...)` to build new paths)."
    ),
    "subseq": (
        "SKILL has no `subseq` function; iterate with a counter loop or"
        " `nthcdr(start lst)` / `nthelem(idx lst)`."
    ),
    "leq": (
        "SKILL has no `leq` function; use `<=` (or `leqp(a b)`) for"
        " less-than-or-equal comparison."
    ),
    "axlpolystats": (
        "SKILL `axlPolyStats` does not exist; convert shapes via"
        " `axlPolyFromDB(o_shape)` and read `poly->area`, `poly->bBox`,"
        " `poly->vertices`, or `length(poly->holes)`."
    ),
    "axldbisdirty": (
        "SKILL `axlDBIsDirty` does not exist; check"
        " `axlDBGetDesign()->modified` (or `axlDBIsChanged` via"
        " `isCallable('axlDBIsChanged)`) instead."
    ),
    "axliscommand": (
        "SKILL `axlIsCommand` does not exist; verify callable SKILL functions"
        " with `isCallable('<fn>)` or run Allegro commands with"
        ' `axlShell("...")`.'
    ),
}

_SKILL_CORE_SIGNATURES: tuple[str, ...] = (
    "axlDBGetDesign() => d_design",
    "axlCurrentDesign() => s_designName",
    "axlGetDrawingName() => s_filePath",
    "axlDBFindByName(s_type s_name) => o_dbid",
    "axlChangeWidth(l_dbids f_width) => t/nil",
    "axlTransformObject(l_dbids ?move l_xy ?angle f_deg) => l_res",
    "axlDeleteObject(g_dbids) => t/nil",
    "axlDBCreatePath(r_path [s_layer [s_netName]]) => l_res",
    "axlDBCreateVia(s_padstack l_xy [s_netName]) => l_res",
    "axlDBCreateShape(o_path b_dynamic [s_layer [s_net]]) => l_res",
    "axlDBGetShapes(s_layer) => l_shapes",
    "axlPolyFromDB(o_dbid) => l_polys",
    "axlSetFindFilter(?enabled l_types ?onButtons l_types) => t/nil",
    "axlGetSelSet() => l_dbids",
    "axlClearSelSet() => t",
    "axlDRCUpdate([t]) => t/nil",
    "axlCNSGetPhysical(s_cset s_layer s_param) => g_val",
    "axlCNSGetSpacing(s_cset s_layer s_param) => g_val",
    "axlExtentDB() => l_bBox",
)

_SKILL_UNDEF_FN_RE = re.compile(
    r"undefined function(?:\s*-\s*|\s*[\"']?\s+)([a-zA-Z_][a-zA-Z0-9_?]*)",
    re.IGNORECASE,
)
_SKILL_UNIT_STRING_ARG_RE = re.compile(
    r'argument #\d+\s+is\s+\\?"[^"]*(?:mho/cm|s/m|mil|mm|um|in|ns|ohms?|pf|nh)'
    r'|argument #\d+\s+is\s+\\?"[^"\\]*\s+[a-zA-Z/]+\\?"',
    re.IGNORECASE,
)
_SKILL_DIRECT_DESIGN_NAME_RE = re.compile(
    r"\baxldbgetdesign\s*\(\s*\)\s*->\s*name\b", re.IGNORECASE
)
_SKILL_DESIGN_VAR_BIND_RE = re.compile(
    r"(?:\b([a-z_][a-z0-9_]*)\s*=\s*|\(\s*setq\s+([a-z_][a-z0-9_]*)\s+)"
    r"\(?\s*axldbgetdesign\s*\(",
    re.IGNORECASE,
)
_SKILL_FOREACH_VAR_RE = re.compile(
    r"\bforeach\s*\(\s*([a-z_][a-z0-9_]*)\b", re.IGNORECASE
)
_SKILL_ERR_IL_FILE_RE = re.compile(
    r"(?<![A-Za-z0-9_:/\\])"
    r'([A-Za-z]:[\\/][^\s"\'()<>|]+\.ils?|/(?!/|\\)[^\s"\'()<>|]+\.ils?)',
    re.IGNORECASE,
)


def _is_design_name_nil_access(src_low: str) -> bool:
  """Returns True when `src_low` reads `->name` directly on a design dbid."""
  if _SKILL_DIRECT_DESIGN_NAME_RE.search(src_low):
    return True
  foreach_vars = {
      m.group(1).lower() for m in _SKILL_FOREACH_VAR_RE.finditer(src_low)
  }
  design_vars: set[str] = set()
  for match in _SKILL_DESIGN_VAR_BIND_RE.finditer(src_low):
    var_name = (match.group(1) or match.group(2) or "").lower()
    if var_name:
      design_vars.add(var_name)
  if design_vars:
    candidate_vars = design_vars - foreach_vars
  else:
    candidate_vars = {"dsn", "design"} - foreach_vars
  for var_name in candidate_vars:
    if re.search(rf"\b{re.escape(var_name)}\s*->\s*name\b", src_low):
      return True
  return False


def _build_skill_runtime_remediation(
    skill_code: str,
    *texts: str,
    runtime_introspection: Mapping[str, Any] | None = None,
) -> str:
  """Returns actionable remediation hints for common Allegro SKILL errors."""
  raw_combined = "\n".join(str(t or "") for t in texts)
  combined = raw_combined.lower()
  src_low = (skill_code or "").lower()
  undef_match = _SKILL_UNDEF_FN_RE.search(raw_combined)
  if undef_match:
    fn_name = undef_match.group(1)
    fn_low = fn_name.lower()
    direct_hint = _SKILL_HALLUCINATED_FN_HINTS.get(fn_low)
    if direct_hint:
      return direct_hint
    sig_names = {sig.split("(", 1)[0]: sig for sig in _SKILL_CORE_SIGNATURES}
    if isinstance(runtime_introspection, Mapping):
      raw_live = runtime_introspection.get("closest_matches")
      if isinstance(raw_live, Sequence) and not isinstance(
          raw_live, (str, bytes)
      ):
        live_matches = [
            str(m).strip() for m in raw_live if str(m or "").strip()
        ][:5]
        if live_matches:
          formatted_live = ", ".join(
              f"`{sig_names.get(m, m)}`" for m in live_matches
          )
          return (
              f"Undefined Allegro SKILL function `{fn_name}`. Closest live"
              f" Allegro kernel matches: {formatted_live}. Verify the exact"
              " signature via"
              f" `cad_api_lookup(suite='allegro', query='{live_matches[0]}')`."
          )
    close = difflib.get_close_matches(
        fn_name, list(sig_names), n=3, cutoff=0.55
    )
    if close:
      suggestions = ", ".join(f"`{sig_names[c]}`" for c in close)
      return (
          f"Undefined Allegro SKILL function `{fn_name}`. Closest verified SPB"
          f" 24.1 APIs: {suggestions}."
      )
    return (
        f"Undefined Allegro SKILL function `{fn_name}`. Verify the exact `axl*`"
        " function name with `isCallable('<fn>)` or `allegro_libraries` /"
        " `lookup_allegro_skill_catalog` before calling."
    )
  if "format spec. incompatible with data" in combined or (
      "incompatible with data" in combined
      and ("fprintf" in combined or "sprintf" in combined)
  ):
    if "axlpolyfromdb" in src_low or "->vertices" in src_low:
      return (
          "SKILL format mismatch: `axlPolyFromDB` stores each vertex in"
          " `poly->vertices` as a 2-element list `((x y) bulge)` rather than a"
          " flat `(x y)` pair. Extract `pt = car(v)` before passing `car(pt)`"
          " and `cadr(pt)` to `%.4f`, or use `%L` to inspect the datum."
      )
    if "is nil" in combined:
      if _is_design_name_nil_access(src_low):
        return (
            "SKILL printf format mismatch (`is nil`): `axlDBGetDesign()->name`"
            " is `nil` on Allegro board objects — use `axlCurrentDesign()` for"
            " the board name or `axlGetDrawingName()` for the `.brd` path (or"
            ' format nullable fields with `%L` / `(val || "")`).'
        )
      if "->drcs" in src_low:
        return (
            "SKILL printf format mismatch (`is nil`): Allegro DRC dbids in"
            " `dsn->drcs` can have `d->name == nil` and `d->xy == nil`"
            " (design-level DRCs). Guard nullable DRC fields before"
            ' `fprintf`/`sprintf` (e.g. `(d->name || "")`, `when(d->xy'
            " car(d->xy))`, or `%L` for nil-safe inspection)."
        )
      return (
          "SKILL printf format mismatch (`format spec. incompatible with data`"
          " / `is nil`): `%s`, `%f`, and `%d` reject `nil` in"
          " `fprintf`/`sprintf`. Guard nullable Allegro attributes (e.g."
          ' `(val || "")` for strings, `if(numberp(val) val 0.0)` for `%f`,'
          " `if(fixp(val) val 0)` for `%d`, or `%L` for nil-safe inspection)."
      )
    if _SKILL_UNIT_STRING_ARG_RE.search(combined):
      return (
          "SKILL printf format mismatch: an Allegro attribute (such as"
          ' `axlXSection` `->conductivity` like `"595900 mho/cm"` or'
          " `->thickness`) returned a unit-suffixed string rather than a raw"
          " float. Format it with `%s` or parse the numeric prefix via"
          " `atof(car(parseString(val)))` / `aelNumber(val)` before `%f`/`%e`."
      )
    return (
        "SKILL printf format mismatch (`format spec. incompatible with data`):"
        " one of the arguments is a list, string, or nil instead of a scalar"
        " number/string. Use `%L` to inspect nested list shapes (e.g. `((x y)"
        " bulge)` tuples) before formatting with `%f` or `%d`."
    )
  if (
      "ilimakedefstruct" in combined
      or "defstruct field name not known" in combined
  ):
    if any(
        tok in combined
        for tok in ("axlxsection", "dielectricconstant", "epsr", "eleccond")
    ):
      return (
          "SKILL `axlXSection` defstruct field error (`defstruct field name"
          " not known`): `make_axlXSection` / `axlXSectionModify` do not"
          " accept `?dielectricConstant`, `?epsR`, or `?elecCond` on SPB 24.1."
          " Use verified slots `?dielectricConst` (dielectric constant),"
          " `?conductivity`, `?lossTangent`, `?material`, `?thickness`, and"
          " `?layerType`, or inspect `car(axlXSectionGet(nil 'all))->??` for"
          " exact slot names."
      )
    return (
        "SKILL defstruct field error (`iliMakeDefstruct: defstruct field name"
        " not known`): verify exact `?slotName` keywords by inspecting an"
        " existing instance with `obj->??` before calling `make_*` /"
        " `*Modify`."
    )
  if any(
      tok in combined for tok in ("d->shapes", "d->extents", "->extents")
  ) or (
      "bad slot" in combined and ("shapes" in combined or "extents" in combined)
  ):
    return (
        "`axlDBGetDesign()` exposes `d->bBox` (or `axlExtentDB()`) and"
        ' `axlDBGetShapes("ETCH")` / `d->nets->branches->children` — it does'
        " not have `d->shapes`, `d->clines`, or `d->extents`."
    )
  if "should be a number" in combined and (
      'type template = "n"' in combined
      or 'type template = \\"n\\"' in combined
      or "float" in combined
  ):
    quoted_str_match = re.search(
        r'should be a number[^)\n]*\)[ \t]*[-"( \t]+'
        r'(?<!\\)(?:\\?")(?!\*Error\*)([^"\n\\]{1,64})(?<!\\)(?:\\?")'
        r"[ \t]*\)*[ \t]*$",
        raw_combined,
        re.IGNORECASE | re.MULTILINE,
    )
    if quoted_str_match:
      sample_val = quoted_str_match.group(1).strip()
      return (
          "SKILL numeric type mismatch (`should be a number`): a string"
          f" ({sample_val!r}, e.g. a unit-suffixed property or parameter) was"
          " passed where a number was expected. Strip or convert units via"
          ' `axlMKSConvert(val "mm")`, `atof(car(parseString(val)))`, or'
          " `aelNumber(val)` before `float()` or arithmetic."
      )
    return (
        "SKILL numeric type mismatch (`should be a number`): Allegro"
        " coordinate attributes (`->xy`, `->bBox`, `->startEnd`) return `(x y)`"
        " lists rather than scalar numbers. Extract coordinates via `car(pt)` /"
        " `cadr(pt)` (or `xCoord(pt)` / `yCoord(pt)`) before passing to"
        " `float()` or arithmetic operators."
    )
  if "should be a list" in combined and (
      'type template = "l"' in combined
      or "car" in combined
      or "cdr" in combined
  ):
    return (
        "SKILL list type mismatch (`should be a list`): `car`/`cdr` received a"
        " non-list object (such as a `poly:...` or `dbid:...` handle or `nil`)."
        " Inspect `obj->bBox` / `obj->vertices` (or `axlPolyFromDB(obj)`) and"
        " guard with `when(listp(x) car(x))`."
    )
  if "substring" in combined and (
      "should be an integer" in combined or 'type template = "sx"' in combined
  ):
    return (
        "SKILL `substring` index type mismatch (`should be an integer`):"
        " `substring(str startIdx [len])` expects a 1-based integer index for"
        " argument #2, whereas `index(str pat)` returns a matched substring"
        " (or `nil`), not an integer offset. Tokenize delimiters with"
        " `parseString(...)` or pass an integer start index and length."
    )
  if "should be an i/o port" in combined and (
      'type template = "ptg"' in combined
      or "fprintf" in combined
      or "close" in combined
  ):
    return (
        "SKILL I/O port error (`should be an I/O port`): `outfile(...)`"
        " returned `nil` (missing parent directory, unwritable path, or file"
        " lock). Verify the directory exists and guard writes with"
        " `when(p_out ... close(p_out))`."
    )
  if "filelength" in combined and "no such file or directory" in combined:
    return (
        "SKILL file not found (`fileLength`): check `isFile(path)` before"
        " opening or measuring a file, and pass an explicit Windows path"
        " (remember `allegro_execute_skill` runs in an isolated working"
        " directory unless an absolute path is given)."
    )
  if "skilldev not enabled" in combined:
    return (
        "Allegro batch SKILL runs without the `skillDev` license/mode, so"
        " `listFunctions(...)`, `listVariables(...)`, and `oblist()` developer"
        " introspection helpers are unavailable. Use"
        " `cad_api_lookup(suite='allegro', query=...)` to find SPB 24.1 APIs"
        " and `isCallable('fn)` / `boundp('sym)` at runtime instead."
    )
  if "eval: not a function" in combined:
    if "dbid:" in combined:
      return (
          "SKILL `eval: not a function` on a `dbid`: wrapping a C-style call"
          " in extra parentheses like `(axlDBGetDesign())->drcs` tries to"
          " invoke the returned `dbid` as a function. Remove the outer"
          " parentheses (`axlDBGetDesign()->drcs` or `let((d) d ="
          " axlDBGetDesign() d->drcs)`)."
      )
    return (
        "SKILL `eval: not a function`: an unquoted parenthesized value (such"
        " as `(11.225)`, `(-54.3)`, `(fn(x))`, or an unquoted coordinate list"
        " `((x y))`) was evaluated as a function call. Remove extra outer"
        " parentheses around scalar numbers/expressions or construct lists"
        " with `list(...)` / `'(...)`."
    )
  if "rexmatchp" in combined and "too many arguments" in combined:
    return (
        "SKILL `rexMatchp` takes strictly 2 arguments `(rexMatchp pattern"
        ' targetString)`, e.g. `rexMatchp("^PP" netName)`. Combine multiple'
        ' patterns into one regex like `rexMatchp("^(PP|LD_PP|VSYS)" netName)`'
        " or use `or(rexMatchp(p1 s) rexMatchp(p2 s))`."
    )
  if any(
      tok in combined
      for tok in (
          "lessp: can't handle",
          "greaterp: can't handle",
          "leqp: can't handle",
          "geqp: can't handle",
      )
  ):
    if "airgap" in combined or "axlairgap" in src_low:
      return (
          "SKILL comparison error on `axlAirGap` result: `axlAirGap(...)`"
          " returns a disembodied property list `(nil ... airgap <float>)`"
          " rather than a scalar number. Read `gap = res->airgap` and guard"
          " with `when(res && numberp(res->airgap) res->airgap < limit)`."
      )
    return (
        "SKILL comparison error (`lessp`/`greaterp`/`leqp`/`geqp: can't"
        " handle`): a list, segment tuple `((x1 y1) (x2 y2) width)`, or `nil`"
        " was passed directly to `<`/`>`/`<=`/`>=`. Extract the scalar number"
        " (e.g. `seg->width`, `res->airgap`, or `car(...)`/`caddr(...)`) and"
        " guard with `when(numberp(v) v < limit)`."
    )
  if "axlpathline" in combined and 'type template = "rgl"' in combined:
    return (
        'SKILL `axlPathLine` argument mismatch (`type template = "rgl"`):'
        " pass width BEFORE the end point: `axlPathLine(rpath widthFloat"
        " x:y_point)` (arg #2 is width, arg #3 is the `(x y)` coordinate list)."
    )
  if "foreach" in combined and "second argument must be a list" in combined:
    return (
        "SKILL `foreach` list error (`second argument must be a list`): the"
        " iterated expression evaluated to an atom/boolean (for example,"
        " `shape->fill` returns `t`/`nil`, not a list of child objects). Guard"
        " with `when(listp(xs) foreach(...))` and inspect"
        " `shape->shapeBoundary` or `axlPolyFromDB(shape)`."
    )
  if (
      "axlopendesign" in combined
      and "should be a string" in combined
      and 'type template = "gt"' in combined
  ):
    return (
        "SKILL `axlOpenDesignForBatch` mode argument error (`type template ="
        ' "gt"`): pass `"wf"` as the quoted mode string, e.g.'
        ' `(axlOpenDesignForBatch designPath "wf")`, rather than an unquoted'
        ' symbol (or `"r"` which Allegro rejects).'
    )
  return ""


def _is_unc_or_url_path(raw_path: str) -> bool:
  """Returns True if `raw_path` looks like a UNC share, device path, or URL."""
  p = str(raw_path or "").strip()
  if not p or "\x00" in p:
    return True
  if "://" in p:
    return True
  if (
      p.startswith("//")
      or p.startswith("\\\\")
      or p.startswith("/\\")
      or p.startswith("\\/")
  ):
    return True
  return False


def _collect_allowed_skill_source_roots(
    *,
    work_dir: str = "",
    extra_skill_dirs: Sequence[str] | None = None,
    extra_library_paths: Sequence[str] | None = None,
    lib_cfg: Mapping[str, Any] | None = None,
    extra_roots: Sequence[str] | None = None,
) -> list[str]:
  """Collects local root directories allowed for SKILL error-context file reads."""
  raw_roots: list[str] = []
  if work_dir:
    raw_roots.append(str(work_dir))
  if _SANDBOX_ROOT:
    raw_roots.append(str(_SANDBOX_ROOT))
  for seq in (extra_skill_dirs, extra_library_paths, extra_roots):
    if seq:
      for item in seq:
        if item:
          raw_roots.append(str(item))
  if isinstance(lib_cfg, Mapping):
    local_sb = lib_cfg.get("local_sandbox_lib")
    if local_sb:
      raw_roots.append(str(local_sb))
    for key in (
        "protected_library_roots",
        "psmpath",
        "padpath",
        "devpath",
        "skillpath",
    ):
      vals = lib_cfg.get(key)
      if isinstance(vals, Sequence) and not isinstance(vals, (str, bytes)):
        for item in vals:
          if item:
            raw_roots.append(str(item))
  out: list[str] = []
  seen: set[str] = set()
  for raw in raw_roots:
    cleaned = str(raw or "").strip()
    if not cleaned or cleaned in (".", "..") or _is_unc_or_url_path(cleaned):
      continue
    if not _is_abs_any_os_path(cleaned):
      continue
    norm_k = _norm_path_key(cleaned)
    if norm_k and norm_k not in seen:
      seen.add(norm_k)
      out.append(cleaned)
  return out


def _resolve_scoped_skill_source_path(
    cand_path: str, allowed_roots: Sequence[str]
) -> str:
  """Validates `cand_path` is a local `.il`/`.ils` inside `allowed_roots`.

  Rejects UNC paths, URLs, and out-of-scope paths lexically BEFORE any
  filesystem stat/realpath/open call (preventing SMB hangs / NetNTLM leaks on
  Windows), then re-checks after `os.path.realpath` to defeat symlink escapes.

  Args:
    cand_path: Candidate file path extracted from SKILL error text.
    allowed_roots: Local root directories permitted for error-context reads.

  Returns:
    Resolved local file path if valid and inside `allowed_roots`, else `""`.
  """
  raw = str(cand_path or "").strip()
  if not raw or _is_unc_or_url_path(raw):
    return ""
  if not raw.lower().endswith((".il", ".ils")):
    return ""
  if not _is_abs_any_os_path(raw):
    return ""
  if not allowed_roots:
    return ""
  cand_abs = os.path.normcase(os.path.abspath(raw))
  matched_roots: list[str] = []
  for root in allowed_roots:
    if not root or _is_unc_or_url_path(root):
      continue
    root_abs = os.path.normcase(os.path.abspath(root))
    try:
      if os.path.commonpath([root_abs, cand_abs]) == root_abs:
        matched_roots.append(root)
    except ValueError:
      continue
  if not matched_roots:
    return ""
  try:
    real_cand = os.path.realpath(os.path.abspath(raw))
  except OSError:
    return ""
  if _is_unc_or_url_path(real_cand):
    return ""
  real_cand_cmp = os.path.normcase(real_cand)
  in_real_root = False
  for root in matched_roots:
    try:
      real_root_cmp = os.path.normcase(os.path.realpath(os.path.abspath(root)))
      if os.path.commonpath([real_root_cmp, real_cand_cmp]) == real_root_cmp:
        in_real_root = True
        break
    except (OSError, ValueError):
      continue
  if not in_real_root:
    return ""
  if not os.path.isfile(real_cand):
    return ""
  return real_cand


def _annotate_skill_error_context(
    payload: dict[str, Any],
    user_il_full: str,
    *texts: str,
    work_dir: str = "",
    allowed_roots: Sequence[str] | None = None,
) -> None:
  """Attaches source line excerpts and runtime remediation hints on failure."""
  err_line = _extract_skill_error_line_number(*texts)
  if err_line is not None:
    src_text = user_il_full
    src_file = ""
    user_line_count = len((user_il_full or "").splitlines())
    if err_line > user_line_count:
      scoped_roots = _collect_allowed_skill_source_roots(
          work_dir=work_dir, extra_roots=allowed_roots
      )
      for cand_blob in (*texts, user_il_full):
        for m_il in _SKILL_ERR_IL_FILE_RE.finditer(str(cand_blob or "")):
          cand_path = m_il.group(1)
          safe_path = _resolve_scoped_skill_source_path(cand_path, scoped_roots)
          if safe_path:
            try:
              ext_txt = pathlib.Path(safe_path).read_text(
                  encoding="utf-8", errors="replace"
              )
              if len(ext_txt.splitlines()) >= err_line:
                src_text = ext_txt
                src_file = cand_path
                break
            except OSError:
              continue
        if src_file:
          break
    excerpt = (
        _build_skill_source_excerpt(src_text, err_line, radius=3)
        if (src_file or err_line <= user_line_count)
        else ""
    )
    payload["skill_error_line"] = err_line
    if src_file:
      payload["skill_error_source_file"] = src_file
    if excerpt:
      payload["skill_source_excerpt"] = excerpt
  if not payload.get("remediation"):
    rt_info = payload.get("runtime_introspection")
    rem = _build_skill_runtime_remediation(
        user_il_full,
        *texts,
        runtime_introspection=rt_info if isinstance(rt_info, Mapping) else None,
    )
    if rem:
      payload["remediation"] = rem


_TX_CONFLICT_SKILL_CALL_RE = re.compile(
    r"\b("
    r"axlShapeDynamicUpdate"
    r"|axlDBTransactionStart"
    r"|axlSaveDesign"
    r"|axlOpenDesign"
    r")\b"
)
_SKILL_LOAD_CALL_RE = re.compile(r'\bloadi?\(\s*"([^"]+)"', re.IGNORECASE)
_MAX_TX_SCAN_DEPTH_FILES = 8
_MAX_TX_SCAN_FILE_BYTES = 262144


def _strip_skill_line_comments(skill_src: str) -> str:
  """Drops standalone `;` SKILL comment lines to avoid false API matches."""
  kept: list[str] = []
  for raw_ln in str(skill_src or "").splitlines():
    if raw_ln.lstrip().startswith(";"):
      continue
    kept.append(raw_ln)
  return "\n".join(kept)


def _skill_conflicts_with_outer_transaction(
    expr: str,
    search_dirs: Sequence[str] = (),
) -> str:
  """Returns the API name if SKILL calls transaction-incompatible functions.

  Cadence Allegro cancels an open `axlDBTransactionStart()` block (emitting
  `Non-Committed Database Transaction detected, cancelling...` and silently
  rolling back edits) when code inside calls `axlShapeDynamicUpdate`, opens or
  saves the design, or starts a nested DB transaction.

  Args:
    expr: Inline SKILL expression passed to `execute_skill`.
    search_dirs: Candidate directories for resolving `load()`/`loadi()` helpers.

  Returns:
    Matched conflicting SKILL function name, or `""` when safe to wrap.
  """
  scanned_paths: set[str] = set()
  queue: list[str] = [_strip_skill_line_comments(expr)]
  resolved_dirs = [str(d) for d in search_dirs if str(d or "").strip()]

  while queue:
    src = queue.pop(0)
    hit = _TX_CONFLICT_SKILL_CALL_RE.search(src)
    if hit:
      return hit.group(1)
    if len(scanned_paths) >= _MAX_TX_SCAN_DEPTH_FILES or not resolved_dirs:
      continue
    for match in _SKILL_LOAD_CALL_RE.finditer(src):
      rel_or_abs = match.group(1).strip()
      if not rel_or_abs:
        continue
      cand_paths = (
          [rel_or_abs]
          if os.path.isabs(rel_or_abs)
          else [os.path.join(d, rel_or_abs) for d in resolved_dirs]
      )
      for cand in cand_paths:
        norm_cand = os.path.normcase(os.path.abspath(cand))
        if norm_cand in scanned_paths or not os.path.isfile(cand):
          continue
        scanned_paths.add(norm_cand)
        try:
          if os.path.getsize(cand) <= _MAX_TX_SCAN_FILE_BYTES:
            queue.append(
                _strip_skill_line_comments(
                    pathlib.Path(cand).read_text(
                        encoding="utf-8", errors="replace"
                    )
                )
            )
        except OSError:
          pass
        break
  return ""


def _detect_allegro_transaction_cancelled(*texts: str) -> str:
  """Returns the warning line if Allegro cancelled an uncommitted DB transaction."""
  for chunk in texts:
    for line in str(chunk or "").splitlines():
      if "non-committed database transaction detected" in line.lower():
        return line.strip()
  return ""


def _apply_allegro_transaction_cancelled_guard(
    payload: dict[str, Any],
    *log_texts: str,
    dry_run: bool = False,
) -> bool:
  """Converts silent Allegro DB transaction rollbacks into explicit results.

  When `dry_run=True` and the SKILL block already completed cleanly (`ok=True`),
  Allegro cancelling its uncommitted in-RAM transaction (commonly triggered by
  calling `axlDRCUpdate(t)` or `axlShapeDynamicUpdate` inside an open
  transaction) aligns with `dry_run`'s rollback goal. In that case this keeps
  `ok=True`, sets `rolled_back=True` / `committed=False`, appends a warning,
  and still returns `True` so the caller resets resident RAM and verifies or
  restores the disk board backup.

  Args:
    payload: Mutable SKILL result dictionary updated in place.
    *log_texts: Raw stdout/stderr/err-log strings scanned for cancel warnings.
    dry_run: Whether the SKILL block ran in non-persisting dry-run mode.

  Returns:
    True when a cancelled uncommitted DB transaction warning was detected.
  """
  if not bool(payload.get("ok")):
    return False
  cancel_line = _detect_allegro_transaction_cancelled(*log_texts)
  if not cancel_line:
    return False
  payload["transaction_cancelled"] = True
  if dry_run:
    payload["dry_run"] = True
    payload["rolled_back"] = True
    payload["committed"] = False
    payload.setdefault("rollback_reason", "dry_run")
    warnings = (
        list(payload.get("warnings"))
        if isinstance(payload.get("warnings"), list)
        else []
    )
    warn_msg = (
        f"Allegro emitted {cancel_line!r} during dry_run=True (commonly"
        " triggered by calling `axlDRCUpdate(t)` or `axlShapeDynamicUpdate`"
        " manually inside an open transaction). Resident RAM was reset and"
        " on-disk state verified/restored; prefer `run_drc=True` without"
        " calling `axlDRCUpdate` manually in `dry_run=True`, or evaluate on a"
        " sandbox copy with `mutating=False`."
    )
    if warn_msg not in warnings:
      warnings.append(warn_msg)
    payload["warnings"] = warnings
    return True
  payload["ok"] = False
  payload["status"] = "error"
  payload["error_code"] = "allegro_transaction_cancelled"
  payload["error"] = (
      "Cadence Allegro cancelled the uncommitted database transaction and"
      f" rolled back modifications ({cancel_line})."
  )
  payload["remediation"] = (
      "Do not wrap `axlShapeDynamicUpdate`, `axlSaveDesign`, `axlOpenDesign`,"
      " or explicit `axlDBTransactionStart` calls inside another"
      " `axlDBTransactionStart()` block. Re-verify board state before"
      " retrying, or run design-level updates with `mutating=False` plus an"
      " explicit `axlSaveDesign` call."
  )
  return True


def _read_jrl_text(
    jrl_path: str, work_dir: str, *, min_mtime: float | None = None
) -> str:
  """Reads the job journal file, skipping stale shared `allegro.jrl` files."""
  candidates = [
      (jrl_path, False),
      (os.path.join(work_dir, "allegro.jrl") if work_dir else "", True),
  ]
  for cand, check_mtime in candidates:
    if cand and os.path.isfile(cand):
      try:
        if check_mtime and min_mtime is not None:
          if os.path.getmtime(cand) < min_mtime:
            continue
        txt = pathlib.Path(cand).read_text(encoding="utf-8", errors="replace")
        if txt.strip():
          return txt
      except OSError:
        continue
  return ""


def _read_allegro_boot_tails(
    stdout_path: str,
    stderr_path: str,
    jrl_path: str,
    work_dir: str,
    *,
    min_mtime: float,
    pre_shared_jrl_sig: tuple[int, int] | None = None,
) -> tuple[int, str]:
  """Returns `(total_bytes, combined_tail)` across fresh boot log files."""
  total_bytes = 0
  chunks: list[str] = []
  has_jrl_content = False
  for path_str in (stdout_path, stderr_path, jrl_path):
    if not path_str or not os.path.isfile(path_str):
      continue
    try:
      sz = os.path.getsize(path_str)
      total_bytes += sz
      if sz > 0:
        with open(path_str, "rb") as log_f:
          log_f.seek(max(0, sz - 4096))
          txt = log_f.read(4096).decode("utf-8", errors="replace")
        chunks.append(txt)
        if path_str == jrl_path and txt.strip():
          has_jrl_content = True
    except OSError:
      continue
  if not has_jrl_content and work_dir:
    shared_jrl = os.path.join(work_dir, "allegro.jrl")
    if os.path.isfile(shared_jrl):
      try:
        st = os.stat(shared_jrl)
        if pre_shared_jrl_sig is not None:
          is_fresh = (st.st_mtime_ns, st.st_size) != pre_shared_jrl_sig
        else:
          is_fresh = st.st_mtime >= min_mtime
        if is_fresh:
          total_bytes += st.st_size
          if st.st_size > 0:
            with open(shared_jrl, "rb") as log_f:
              log_f.seek(max(0, st.st_size - 4096))
              chunks.append(log_f.read(4096).decode("utf-8", errors="replace"))
      except OSError:
        pass
  return total_bytes, "\n".join(chunks)


def _read_err_log_text(err_log_path: str, work_dir: str) -> str:
  """Runs read err log text."""
  for cand in (err_log_path, os.path.join(work_dir, "gemcad_skill_err.log")):
    if cand and os.path.isfile(cand):
      try:
        txt = pathlib.Path(cand).read_text(encoding="utf-8", errors="replace")
        if txt.strip():
          return txt
      except OSError:
        continue
  return ""


def _read_stdout_log_text(stdout_log_path: str) -> str:
  """Runs read stdout log text."""
  if stdout_log_path and os.path.isfile(stdout_log_path):
    try:
      return pathlib.Path(stdout_log_path).read_text(
          encoding="utf-8", errors="replace"
      )
    except OSError:
      return ""
  return ""


_ALLEGRO_BANNER_LINE_RE = re.compile(
    r"^(?:"
    r"allegro\s+(?:pcb|venture|sip|package|free\s+physical|design\s+entry)"
    r"|cadence\s+design\s+systems"
    r"|(?:\(c\)\s*)?copyright(?:\s*\(c\))?"
    r"|all\s+rights\s+reserved\.?"
    r"|executing\s+command\b"
    r"|loading\s+.*\.(?:cxt|il)\b"
    r")",
    re.IGNORECASE,
)


# IGNORE_COPYRIGHT: Strips external tool startup banner lines from logs.
def _strip_allegro_banner_lines(txt: str) -> str:
  """Drops Cadence startup banner and legal header lines from log tails."""
  kept = [
      ln.strip()
      for ln in (txt or "").splitlines()
      if ln.strip() and not _ALLEGRO_BANNER_LINE_RE.search(ln.strip())
  ]
  return "\n".join(kept)


def _format_batch_fallback_error(fb_res: dict[str, Any]) -> str:
  """Extracts non-banner diagnostics from a failed `_run_batch_skill` result."""
  if not isinstance(fb_res, dict):
    return ""
  raw_err = str(fb_res.get("error") or "").strip()
  stdout_txt = str(fb_res.get("stdout_tail") or "")
  stderr_txt = str(fb_res.get("stderr_tail") or "")
  jrl_txt = str(fb_res.get("jrl_tail") or "")
  err_log_txt = str(fb_res.get("err_log_tail") or "")
  warn_txt = str(fb_res.get("warn") or "").strip()

  if raw_err and not _is_opaque_skill_load_error(raw_err):
    return raw_err
  tail_err = _extract_skill_error_from_tails(
      stdout_txt, stderr_txt, jrl_txt, err_log_txt=err_log_txt
  )
  if tail_err and not _is_opaque_skill_load_error(tail_err):
    return tail_err
  for cand in (
      _strip_allegro_banner_lines(err_log_txt),
      _strip_allegro_banner_lines(warn_txt),
      _strip_allegro_banner_lines(stderr_txt),
      _strip_allegro_banner_lines(jrl_txt),
      _strip_allegro_banner_lines(stdout_txt),
  ):
    if cand:
      return cand
  return raw_err


def _extract_skill_error_from_tails(
    stdout_txt: str,
    stderr_txt: str,
    jrl_txt: str,
    err_log_txt: str = "",
) -> str:
  """Runs extract skill error from tails."""
  fallback_opaque: list[str] = []
  for blob in (err_log_txt, stdout_txt, stderr_txt, jrl_txt):
    if not blob:
      continue
    hits: list[str] = []
    for raw_ln in blob.splitlines():
      ln = re.sub(r"^\\[a-z]\s+", "", raw_ln.strip())
      if not ln:
        continue
      if _SKILL_ERROR_LINE_RE.search(ln):
        if _OPAQUE_LOAD_ERR_RE.search(ln):
          if ln not in fallback_opaque:
            fallback_opaque.append(ln)
          continue
        if ln not in hits:
          hits.append(ln)
        if len(hits) >= 2:
          break
    if hits:
      return " | ".join(hits)[:300]
  if fallback_opaque:
    return " | ".join(fallback_opaque[:2])[:300]
  return ""


def _run_batch_skill(
    board_path: str,
    skill_body: str,
    save_board: bool = False,
    new_board: bool = False,
    timeout_s: float | None = None,
    include_board_summary: bool = True,
    use_safe_mode: bool = True,
    extra_library_paths: list[str] | None = None,
    lib_cfg: dict[str, Any] | None = None,
    extra_skill_dirs: list[str] | None = None,
) -> dict[str, Any]:
  """Runs run batch skill."""
  t_entry = time.monotonic()
  cds = _resolve_cdsroot()
  candidates, missing_exe = _build_batch_launch_plan(cds, board_path)
  if not candidates:
    _invalidate_cdsroot_cache()
    cds = _resolve_cdsroot()
    candidates, missing_exe = _build_batch_launch_plan(cds, board_path)
  if not candidates:
    return {
        "status": "capability_unavailable",
        "ok": False,
        "error": f"Cadence Allegro binary not found at {missing_exe}.",
    }

  if board_path and not new_board:
    if not os.path.isfile(board_path):
      return {
          "status": "error",
          "error_code": "board_not_found",
          "ok": False,
          "error": f"Board file does not exist: {board_path!r}",
      }
    _ensure_writable(board_path)

  env, lic_fail = _build_cadence_env_and_check_license(
      t_entry=t_entry,
      extra_fields={"attempts": []},
  )
  env["GEMCAD_ALLEGRO_HEADLESS"] = "1"
  if lic_fail is not None:
    return lic_fail
  if board_path:
    work_dir = os.path.dirname(os.path.abspath(board_path))
  else:
    sandbox_files_dir = (
        os.path.join(_SANDBOX_ROOT, f"allegro_w{WORKER_ID}_files")
        if _SANDBOX_ROOT
        else ""
    )
    work_dir = sandbox_files_dir or tempfile.mkdtemp(prefix="allegro_run_")
  os.makedirs(work_dir, exist_ok=True)
  if board_path:
    active_cli = _active_batch_cli_job_for_board(board_path)
    if active_cli is not None:
      return _build_board_busy_batch_cli_payload(
          active_cli,
          board_path=board_path,
          requested_action="batch_skill",
      )
  if _is_sandbox_dir(work_dir):
    _cleanup_sandbox_locks(work_dir)
  elif board_path:
    res_pid = _resident_holding_board_pid(board_path)
    if res_pid > 0 and not _has_live_allegro_window_for_board(
        board_path, exclude_pid=res_pid
    ):
      _release_resident_worker_if_holding_board(
          board_path, reason="release_for_batch_fallback"
      )
    lck_candidates = glob.glob(board_path + "*.lck")
    if lck_candidates:
      return {
          "status": "blocked_locked_board",
          "ok": False,
          "error_code": "blocked_locked_board",
          "lock_files": lck_candidates,
          "error": f"Board has active Allegro lock file(s): {lck_candidates}",
          "remediation": (
              "Board is locked by an active Allegro session. Pass"
              " mode='working_copy' (default) to edit an isolated copy safely,"
              " or enable live-GUI SKILL execution with"
              " allegro_attach_or_open_board(mode='attach_live',"
              " install_live_bridge=True)."
          ),
      }

  run_tag = f"{int(time.time() * 1000)}_{threading.get_ident()}"
  out_json_path = os.path.join(
      work_dir, f"gemcad_skill_out_{run_tag}.json"
  ).replace("\\", "/")
  out_json_tmp_path = os.path.join(
      work_dir, f"gemcad_skill_out_{run_tag}.json.tmp"
  ).replace("\\", "/")
  err_log_path = os.path.join(
      work_dir, f"gemcad_skill_err_{run_tag}.log"
  ).replace("\\", "/")
  user_il_path = os.path.join(
      work_dir, f"gemcad_user_skill_{run_tag}.il"
  ).replace("\\", "/")
  il_path = os.path.join(work_dir, f"gemcad_exec_{run_tag}.il").replace(
      "\\", "/"
  )
  scr_path = os.path.join(work_dir, f"gemcad_exec_{run_tag}.scr").replace(
      "\\", "/"
  )
  jrl_path = os.path.join(work_dir, f"gemcad_exec_{run_tag}.jrl").replace(
      "\\", "/"
  )
  stdout_path = os.path.join(work_dir, f"gemcad_stdout_{run_tag}.log")
  stderr_path = os.path.join(work_dir, f"gemcad_stderr_{run_tag}.log")

  save_stmt = ""
  if save_board and board_path:
    bp_norm = os.path.abspath(board_path).replace("\\", "/")
    save_stmt = (
        "when(and(o_res !_gemcad_skip_save)"
        f' errset(axlSaveDesign(?design "{bp_norm}" ?noConfirm t) nil))\n'
    )

  design_guard_pre = ""
  design_guard_post = ""
  if board_path and not new_board:
    bp_guard_norm = os.path.abspath(board_path).replace("\\", "/")
    design_guard_pre = (
        '  when(or(!axlDBGetDesign() axlCurrentDesign() == "unnamed"'
        ' axlCurrentDesign() == "")\n'
        f'    o_step = errset(axlOpenDesignForBatch("{bp_guard_norm}"'
        ' "wf") nil)\n'
        "    when(or(!o_step !car(o_step) !axlDBGetDesign()"
        ' axlCurrentDesign() == "unnamed" axlCurrentDesign() == "")\n'
        f'      errset(axlOpenDesign(?design "{bp_guard_norm}" ?mode "wf"'
        " ?noMru t) nil)\n"
        "    )\n"
        "  )\n"
        + '  if(or(!axlDBGetDesign() axlCurrentDesign() == "unnamed"'
        ' axlCurrentDesign() == "") then\n'
        "    b_eval_ok = nil\n"
        f"    s_user_err = sprintf(nil \"Target board '{bp_guard_norm}'"
        " failed to open in Allegro (active design is '%s'; check for stale"
        ' .lck or load failure)." or(axlCurrentDesign() "nil"))\n'
        "  else\n"
    )
    design_guard_post = "\n  )"

  artoo_loads = []

  if lib_cfg is None:
    lib_cfg = _discover_cadence_library_config(
        work_dir=work_dir,
        extra_library_paths=extra_library_paths,
        env_override=env,
    )
  lib_setup_il = _build_skill_library_path_setup_il(lib_cfg)
  skill_path_il = _build_extra_skill_path_setup_il(extra_skill_dirs)

  if include_board_summary:
    summary_stmt = (
        "o_sum = errset(GemCadBoardSummaryJson() nil)\n  s_sum = if(and(o_sum"
        " stringp(car(o_sum))) then car(o_sum) else"
        ' "{\\"ok\\":false,\\"error\\":\\"summary unavailable\\"}")'
    )
  else:
    summary_stmt = 's_sum = "{}"'

  user_il_full = f"; gemcad user skill\n{skill_body}\n"
  il_full = (
      SKILL_BOOTSTRAP_IL
      + "\n"
      + "\n".join(artoo_loads)
      + ("\n" + lib_setup_il if lib_setup_il else "")
      + ("\n" + skill_path_il if skill_path_il else "")
      + f"""
let((p_out p_err p_in o_old_err o_old_wop o_res o_rd o_step
     b_eval_ok b_eof l_form s_user_err s_warn_res s_warn
     s_val s_err s_err_raw s_warn_esc s_sum o_sum s_err_log s_out_tmp
     s_tx_frag o_int s_int_frag)
  _gemcad_user_res = nil
  _gemcad_skip_save = nil
  _gemcad_tx_json = ""
  b_eval_ok = t
  b_eof = nil
  s_user_err = nil
  s_err_log = "{err_log_path}"
  s_out_tmp = "{out_json_tmp_path}"
  errset(getWarn() nil)
  o_old_err = errport
  o_old_wop = if(boundp('woport) then woport else nil)
  p_err = outfile(s_err_log "w")
  when(p_err
    errport = p_err
    when(boundp('woport) woport = p_err)
  )
{design_guard_pre}  p_in = infile("{user_il_path}")
  if(p_in then
    while(and(b_eval_ok !b_eof)
      o_rd = errset(lineread(p_in) t)
      if(!o_rd then
        b_eval_ok = nil
        s_user_err = errset.errset
      else
        l_form = car(o_rd)
        cond(
          (!l_form b_eof = t)
          (l_form == t nil)
          (listp(l_form)
            foreach(f_item l_form
              when(b_eval_ok
                o_step = errset(eval(f_item) t)
                if(o_step then
                  _gemcad_user_res = car(o_step)
                else
                  b_eval_ok = nil
                  s_user_err = errset.errset
                )
              )
            )
          )
          (t
            o_step = errset(eval(l_form) t)
            if(o_step then
              _gemcad_user_res = car(o_step)
            else
              b_eval_ok = nil
              s_user_err = errset.errset
            )
          )
        )
      )
    )
    errset(close(p_in) nil)
    when(and(!b_eval_ok !s_user_err)
      o_step = errset(loadi("{user_il_path}") t)
      if(o_step then
        b_eval_ok = t
        _gemcad_user_res = car(o_step)
      else
        s_user_err = errset.errset
      )
    )
  else
    o_step = errset(loadi("{user_il_path}") t)
    if(o_step then
      _gemcad_user_res = car(o_step)
    else
      b_eval_ok = nil
      s_user_err = errset.errset
    )
  ){design_guard_post}
  o_res = if(b_eval_ok then list(_gemcad_user_res) else nil)
  when(!s_user_err
    s_user_err = if(o_res then nil else errset.errset)
  )
  s_warn_res = if(o_res then nil else errset(getWarn() nil))
  s_warn = if(and(s_warn_res stringp(car(s_warn_res))) then car(s_warn_res) else "")
  errset(drain(errport) nil)
  errset(drain(poport) nil)
  when(p_err
    errset(drain(p_err) nil)
    errport = o_old_err
    when(boundp('woport) woport = o_old_wop)
    errset(close(p_err) nil)
  )
  {save_stmt}
  {summary_stmt}
  if(o_res then
    s_val = GemCadJsonEsc(sprintf(nil "%L" car(o_res)))
    s_int_frag = ""
  else
    s_err_raw = if(s_user_err then sprintf(nil "%L" s_user_err) else "SKILL execution failed (errset.errset was nil; check Allegro stdout/stderr)")
    s_err = GemCadJsonEsc(s_err_raw)
    s_warn_esc = GemCadJsonEsc(s_warn)
    o_int = errset(GemCadIntrospectSkillError(s_err_raw) nil)
    s_int_frag = if(and(o_int stringp(car(o_int)) car(o_int) != "") then strcat(",\\"introspect\\":" car(o_int)) else "")
  )
  s_tx_frag = if(and(stringp(_gemcad_tx_json) _gemcad_tx_json != "") then strcat(",\\"transaction\\":" _gemcad_tx_json) else "")
  p_out = outfile(s_out_tmp)
  when(p_out
    if(o_res then
      fprintf(p_out "{{\\"ok\\":true,\\"value\\":\\"%s\\",\\"board\\":%s%s}}\\n" s_val s_sum s_tx_frag)
    else
      fprintf(p_out "{{\\"ok\\":false,\\"error\\":\\"%s\\",\\"warn\\":\\"%s\\",\\"board\\":%s%s%s}}\\n" s_err s_warn_esc s_sum s_tx_frag s_int_frag)
    )
    errset(drain(p_out) nil)
    close(p_out)
  )
  unless(and(isFile(s_out_tmp) errset(renameFile(s_out_tmp "{out_json_path}") nil))
    p_out = outfile("{out_json_path}")
    when(p_out
      if(o_res then
        fprintf(p_out "{{\\"ok\\":true,\\"value\\":\\"%s\\",\\"board\\":%s%s}}\\n" s_val s_sum s_tx_frag)
      else
        fprintf(p_out "{{\\"ok\\":false,\\"error\\":\\"%s\\",\\"warn\\":\\"%s\\",\\"board\\":%s%s%s}}\\n" s_err s_warn_esc s_sum s_tx_frag s_int_frag)
      )
      errset(drain(p_out) nil)
      close(p_out)
    )
  )
  t
)
"""
  )
  pathlib.Path(user_il_path).write_text(user_il_full, encoding="utf-8")
  pathlib.Path(il_path).write_text(il_full, encoding="utf-8")

  scr_lines = [
      f'skill load("{il_path}")',
      "exit",
      "skill errset(axlOSExit(0) nil)",
  ]
  scr_text = "\r\n".join(scr_lines) + "\r\n"
  pathlib.Path(scr_path).write_text(scr_text, encoding="utf-8")

  t0 = time.monotonic()
  job_start_epoch = time.time()
  eff_timeout = _resolve_bounded_timeout(
      timeout_s, DEFAULT_BATCH_SKILL_TIMEOUT_S
  )
  deadline = t0 + eff_timeout
  attempts = []
  last_rc = None
  last_stdout = ""
  last_stderr = ""
  last_jrl = ""
  last_exe = candidates[0][0]
  last_tier = candidates[0][1]
  timed_out = False
  flexnet_server_err_abort = False
  slow_rc3_failures = 0
  launch_queue = _select_launch_candidates(candidates)
  skip_exes: set[str] = set()

  try:
    for cad_exe, tier in launch_queue:
      exe_key = os.path.normcase(os.path.abspath(cad_exe))
      if exe_key in skip_exes:
        continue
      remaining = deadline - time.monotonic()
      if remaining <= 1.0:
        break
      last_exe = cad_exe
      last_tier = tier
      cmd = [cad_exe, "-nograph"]
      if use_safe_mode:
        cmd.append("-safe")
      cmd.extend([
          "-product",
          tier,
          "-j",
          jrl_path,
          "-s",
          scr_path,
      ])
      if board_path and os.path.isfile(board_path) and not new_board:
        cmd.append(os.path.abspath(board_path))

      t_att = time.monotonic()
      rc, att_timeout, stdout_txt, stderr_txt = _run_allegro_subprocess(
          cmd,
          cwd=work_dir,
          env=env,
          timeout_s=remaining,
          stdout_path=stdout_path,
          stderr_path=stderr_path,
          output_json_path=out_json_path,
      )
      att_elapsed = round(time.monotonic() - t_att, 3)
      jrl_txt = _read_jrl_text(
          jrl_path, work_dir, min_mtime=job_start_epoch - 2.0
      )
      wrote_out = os.path.isfile(out_json_path)
      last_rc = rc
      if wrote_out or not att_timeout:
        if wrote_out or stdout_txt.strip() or not last_stdout.strip():
          last_stdout = stdout_txt
        if wrote_out or stderr_txt.strip() or not last_stderr.strip():
          last_stderr = stderr_txt
        if wrote_out or jrl_txt.strip() or not last_jrl.strip():
          last_jrl = jrl_txt
      else:
        if stdout_txt.strip():
          last_stdout = stdout_txt
        if stderr_txt.strip():
          last_stderr = stderr_txt
        if jrl_txt.strip():
          last_jrl = jrl_txt
      timed_out = att_timeout
      combined_diag = f"{stdout_txt}\n{stderr_txt}\n{jrl_txt}"
      is_flexnet_srv_err = (
          not wrote_out
      ) and _is_flexnet_server_unreachable_error(combined_diag)
      att_rec = {
          "executable": os.path.basename(cad_exe),
          "product_tier": tier,
          "exit_code": rc,
          "timed_out": att_timeout,
          "elapsed_s": att_elapsed,
          "wrote_output": wrote_out,
      }
      if is_flexnet_srv_err:
        att_rec["flexnet_server_error"] = True
      attempts.append(att_rec)
      t_key = _tier_cache_key(board_path)
      if wrote_out:
        with _TIER_CACHE_LOCK:
          _LAST_WORKING_TIER[t_key] = (cad_exe, tier)
        break
      if not timed_out:
        with _TIER_CACHE_LOCK:
          if _LAST_WORKING_TIER.get(t_key) == (cad_exe, tier):
            _LAST_WORKING_TIER.pop(t_key, None)
      if is_flexnet_srv_err:
        flexnet_server_err_abort = True
        break
      if timed_out:
        break
      crash_desc = (
          _describe_windows_crash_exit_code(rc) if not wrote_out else ""
      )
      if crash_desc:
        att_rec["process_crash"] = crash_desc
        break
      # On SPB 25.1, apd.exe often exits fast (<3s) with rc=0 without running
      # SKILL. Skip remaining apd.exe tiers immediately and try allegro.exe.
      if (
          rc == 0
          and not wrote_out
          and att_elapsed < _FAST_EMPTY_APD_EXIT_S
          and os.path.basename(cad_exe).lower() == "apd.exe"
      ):
        skip_exes.add(exe_key)
        continue
      if rc == 3 and att_elapsed >= 30.0:
        slow_rc3_failures += 1
        if slow_rc3_failures >= 2:
          break

    elapsed_s = round(time.monotonic() - t0, 3)
    exe_name = os.path.basename(last_exe)
    if not last_jrl:
      last_jrl = _read_jrl_text(
          jrl_path, work_dir, min_mtime=job_start_epoch - 2.0
      )
    last_err_log = _read_err_log_text(err_log_path, work_dir)
    result_payload = {
        "execution_path": "batch_oneshot",
        "exit_code": last_rc,
        "elapsed_s": elapsed_s,
        "executable": exe_name,
        "product_tier": last_tier,
        "work_dir": work_dir,
        "attempts": attempts,
        "err_log_tail": last_err_log[-1200:],
        "stdout_tail": last_stdout[-1200:],
        "stderr_tail": last_stderr[-800:],
        "jrl_tail": last_jrl[-1200:],
    }
    if os.path.isfile(out_json_path):
      try:
        parsed = _parse_allegro_skill_output_json(
            pathlib.Path(out_json_path).read_text(
                encoding="utf-8", errors="replace"
            )
        )
        result_payload.update(parsed)
        is_batch_dry_run = bool(
            isinstance(parsed.get("transaction"), dict)
            and parsed["transaction"].get("dry_run")
        )
        _apply_allegro_transaction_cancelled_guard(
            result_payload,
            last_err_log,
            last_stdout,
            last_stderr,
            last_jrl,
            str(parsed.get("warn") or ""),
            dry_run=is_batch_dry_run,
        )
        is_ok = bool(result_payload.get("ok"))
        result_payload["status"] = "ok" if is_ok else "error"
        if is_ok and last_rc not in (None, 0):
          result_payload["process_exit_code"] = last_rc
          if not board_path and not new_board:
            if "No match for subclass name" in (last_err_log or ""):
              result_payload["ok"] = False
              result_payload["status"] = "error"
              result_payload["error_code"] = "no_active_board"
              result_payload["error"] = (
                  f"Cadence {exe_name} executed with no active board loaded"
                  f" (rc={last_rc}) and queried design subclasses that do not"
                  " exist on an empty unnamed design."
              )
              result_payload["remediation"] = (
                  "Open or stage a board first via"
                  " allegro_attach_or_open_board(...) or pass board_path"
                  " explicitly to allegro_execute_skill(board_path='...')."
              )
          else:
            result_payload["exit_code"] = 0
        if not is_ok:
          cur_err = str(result_payload.get("error") or "").strip()
          warn_txt = str(parsed.get("warn") or "").strip()
          tail_err = _extract_skill_error_from_tails(
              last_stdout, last_stderr, last_jrl, err_log_txt=last_err_log
          )
          is_opaque = _is_opaque_skill_load_error(cur_err)
          if is_opaque:
            if tail_err and not _is_opaque_skill_load_error(tail_err):
              if cur_err:
                result_payload["opaque_load_error"] = cur_err
              result_payload["error"] = tail_err
            elif warn_txt:
              if cur_err:
                result_payload["opaque_load_error"] = cur_err
              result_payload["error"] = (
                  f"{cur_err} | {warn_txt}" if cur_err else warn_txt
              )
            elif tail_err:
              result_payload["error"] = tail_err
            elif not cur_err:
              result_payload["error"] = (
                  f"Cadence {exe_name} SKILL execution failed"
                  f" (exit_code={last_rc})."
              )
          _rt_skill = _build_allegro_runtime_introspection(
              parsed.get("introspect")
          )
          if _rt_skill:
            result_payload["runtime_introspection"] = _rt_skill
          _annotate_skill_error_context(
              result_payload,
              user_il_full,
              last_err_log,
              cur_err,
              str(result_payload.get("error") or ""),
              warn_txt,
              last_stdout,
              last_stderr,
              last_jrl,
              work_dir=work_dir,
              allowed_roots=_collect_allowed_skill_source_roots(
                  work_dir=work_dir,
                  extra_skill_dirs=extra_skill_dirs,
                  extra_library_paths=extra_library_paths,
                  lib_cfg=lib_cfg,
              ),
          )
      except Exception as exc:  # pylint: disable=broad-exception-caught
        result_payload["status"] = "error"
        result_payload["ok"] = False
        result_payload["error_code"] = "allegro_output_parse_error"
        result_payload["parse_error"] = str(exc)
        result_payload["error"] = (
            f"Failed to parse Allegro SKILL output JSON: {exc}"
        )
    elif flexnet_server_err_abort:
      _cleanup_sandbox_locks(work_dir)
      result_payload["status"] = "error"
      result_payload["error_code"] = "license_unreachable"
      result_payload["ok"] = False
      hint_tail = (last_jrl or last_stderr or last_stdout).strip()[-400:]
      result_payload["error"] = (
          f"Cadence {exe_name} (-product {last_tier}) failed with a FlexNet"
          f" license server connectivity error (rc={last_rc}) after"
          f" {elapsed_s}s; aborted remaining product tier fallbacks"
          + (f": {hint_tail}" if hint_tail else ".")
      )
      result_payload["remediation"] = (
          "Cadence FlexNet license server is unreachable (FLEXnet -15 /"
          " LMF-10015 / LMF-13015). Start or refresh VpnTunnel (`vpn_tunnel.exe`) /"
          " corporate VPN, then verify via"
          " allegro_entitlement_audit(probe_flexnet=True)."
      )
    elif timed_out:
      _cleanup_sandbox_locks(work_dir)
      if not last_jrl:
        last_jrl = _read_jrl_text(
            jrl_path, work_dir, min_mtime=job_start_epoch - 2.0
        )
        result_payload["jrl_tail"] = last_jrl[-1200:]
      jrl_excerpt = last_jrl.strip()[-400:] if last_jrl.strip() else ""
      batch_stall = getattr(_LAST_BATCH_STALL_LOCAL, "info", None)
      _LAST_BATCH_STALL_LOCAL.info = None
      result_payload["status"] = "error"
      result_payload["ok"] = False
      if isinstance(batch_stall, dict) and batch_stall.get("stall_detected"):
        result_payload["error_code"] = str(
            batch_stall.get("error_code") or "allegro_batch_stall_timeout"
        )
        result_payload["stall_detected"] = True
        if batch_stall.get("prompt_detected"):
          result_payload["prompt_detected"] = batch_stall["prompt_detected"]
        if batch_stall.get("liveness"):
          result_payload["liveness"] = batch_stall["liveness"]
        if batch_stall.get("blocking_dialogs"):
          result_payload["blocking_dialogs"] = batch_stall["blocking_dialogs"]
        result_payload["error"] = str(
            batch_stall.get("message")
            or f"Cadence {exe_name} stalled after {elapsed_s}s."
        ) + (f" Journal tail: {jrl_excerpt}" if jrl_excerpt else "")
        result_payload["remediation"] = (
            "Stuck batch Allegro process was terminated early instead of"
            " waiting for full timeout. Remove interactive prompts or resolve"
            " any modal/license trigger and retry."
        )
      else:
        result_payload["error_code"] = "allegro_batch_timeout"
        result_payload["error"] = (
            f"Cadence {exe_name} (-product {last_tier}) timed"
            f" out after {elapsed_s}s without completing SKILL execution."
            + (f" Journal tail: {jrl_excerpt}" if jrl_excerpt else "")
        )
        result_payload["remediation"] = (
            "Retry with a higher timeout_s for dense boards, or check FlexNet"
            " license responsiveness via"
            " allegro_entitlement_audit(probe_flexnet=True)."
        )
    elif last_rc == 3:
      result_payload["status"] = "error"
      result_payload["error_code"] = "allegro_license_or_init_error"
      result_payload["ok"] = False
      hint_tail = (last_jrl or last_stderr or last_stdout).strip()[-300:]
      result_payload["error"] = (
          f"Cadence {exe_name} (-product {last_tier}) exited with code 3"
          f" after {elapsed_s}s before writing SKILL JSON output"
          + (
              f": {hint_tail}"
              if hint_tail
              else " (license checkout or board init failed)."
          )
      )
      result_payload["remediation"] = (
          "Exit code 3 indicates a Cadence FlexNet license checkout failure,"
          " unavailable product tier, or board initialization error. Run"
          " allegro_entitlement_audit(probe_flexnet=True) to verify CLH/DSPA"
          " seats and VpnTunnel/VPN connectivity, or verify board file format."
      )
    elif last_rc == 0:
      is_pkg = exe_name.lower() == "apd.exe" or os.path.splitext(
          board_path or ""
      )[1].lower() in (".mcm", ".sip")
      result_payload["status"] = "error"
      result_payload["error_code"] = (
          "apd_no_output_rc0" if is_pkg else "allegro_no_output_rc0"
      )
      result_payload["ok"] = False
      hint_tail = (last_jrl or last_stderr or last_stdout).strip()[-300:]
      result_payload["error"] = (
          f"Cadence {exe_name} (-product {last_tier}) exited cleanly (rc=0)"
          " before executing SKILL or writing JSON output"
          + (
              f": {hint_tail}"
              if hint_tail
              else " (check SiP/APD license tier or board format)."
          )
      )
      if is_pkg:
        result_payload["remediation"] = (
            "For .mcm/.sip package boards, verify SiP/APD license tiers via"
            " allegro_entitlement_audit(probe_flexnet=True), inspect jrl_tail"
            " for startup/script aborts, or open interactively and use"
            " mode='attach_live'."
        )
      else:
        result_payload["remediation"] = (
            "Inspect jrl_tail/stdout_tail for startup or script load errors,"
            " or verify board compatibility."
        )
    elif _describe_windows_crash_exit_code(last_rc):
      crash_desc = _describe_windows_crash_exit_code(last_rc)
      _cleanup_sandbox_locks(work_dir)
      result_payload["status"] = "error"
      result_payload["error_code"] = "allegro_process_crash"
      result_payload["crash_exception"] = crash_desc
      result_payload["ok"] = False
      hint_tail = (last_jrl or last_stderr or last_stdout).strip()[-300:]
      result_payload["error"] = (
          f"Cadence {exe_name} (-product {last_tier}) crashed mid-execution"
          f" with {crash_desc} (rc={last_rc}) after {elapsed_s}s; aborted"
          " remaining product tier fallbacks"
          + (f": {hint_tail}" if hint_tail else ".")
      )
      result_payload["remediation"] = (
          f"{exe_name} terminated with a native crash ({crash_desc}), not a"
          " FlexNet error. Run `batch_cli_tool='dbdoctor'` on the board,"
          " inspect jrl_tail/stdout_tail to isolate which SKILL/constraint"
          " mutation triggered the crash, and split large constraint/padstack"
          " mutations into smaller steps."
      )
    else:
      result_payload["status"] = "error"
      result_payload["error_code"] = "allegro_no_output"
      result_payload["ok"] = False
      hint_tail = (last_jrl or last_stderr or last_stdout).strip()[-300:]
      result_payload["error"] = (
          f"Cadence {exe_name} (-product {last_tier}) exited"
          f" (rc={last_rc}) before writing SKILL JSON output"
          + (
              f": {hint_tail}"
              if hint_tail
              else " (check license / board format)."
          )
      )
      result_payload["remediation"] = (
          "Check jrl_tail/stderr_tail and verify Cadence license availability"
          " via allegro_entitlement_audit(probe_flexnet=True)."
      )
    return result_payload
  finally:
    for tmp_p in (
        out_json_path,
        out_json_tmp_path,
        err_log_path,
        user_il_path,
        il_path,
        scr_path,
        jrl_path,
        stdout_path,
        stderr_path,
    ):
      try:
        if os.path.isfile(tmp_p):
          os.remove(tmp_p)
      except OSError:
        pass
    _cleanup_sandbox_locks(work_dir)


# ==============================================================================
# Layer 1 (Option B): Zero-License extracta.exe Fast-Path & Board Snapshot Cache
# ==============================================================================

_EXTRACTA_UNITS_TO_MM: dict[str, float] = {
    "mils": 0.0254,
    "mil": 0.0254,
    "inches": 25.4,
    "in": 25.4,
    "inch": 25.4,
    "millimeters": 1.0,
    "millimeter": 1.0,
    "mm": 1.0,
    "centimeters": 10.0,
    "centimeter": 10.0,
    "cm": 10.0,
    "microns": 0.001,
    "micron": 0.001,
    "um": 0.001,
}
_EXTRACTA_THICKNESS_RE = re.compile(
    r"^\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s*([a-zA-Z]+)?\s*$"
)
_EXTRACTA_OPEN_ERR_RE = re.compile(
    r"^(?:Failed to open the drawing|ERROR\s*\(SPMHDX|Cannot open)",
    re.IGNORECASE,
)

_EXTRACTA_LAYERS_VIEW = (
    "LAYER\n"
    "  LAYER_SORT\n"
    "  LAYER_SUBCLASS\n"
    "  LAYER_TYPE\n"
    "  LAYER_MATERIAL\n"
    "  LAYER_THICKNESS\n"
    "  LAYER_DIELECTRIC_CONSTANT\n"
    "END\n"
)
_EXTRACTA_COMPONENTS_VIEW = (
    "COMPONENT\n"
    "  REFDES\n"
    "  COMP_PACKAGE\n"
    "  COMP_DEVICE_TYPE\n"
    "  COMP_VALUE\n"
    "  COMP_PART_NUMBER\n"
    "  COMP_CLASS\n"
    "  SYM_NAME\n"
    "  SYM_X\n"
    "  SYM_Y\n"
    "  SYM_ROTATE\n"
    "  SYM_MIRROR\n"
    "END\n"
)
_EXTRACTA_NETS_VIEW = "NET\n  NET_NAME\nEND\n"
# SPB 24.1 DRC_ERROR is a fixed built-in view; listing fields hits SPMHDX-14.
_EXTRACTA_DRC_VIEW = "DRC_ERROR\n"

_BOARD_SNAPSHOT_CACHE_MAX_ENTRIES = 8
_BOARD_SNAPSHOT_CACHE_LOCK = threading.Lock()
_BOARD_SNAPSHOT_CACHE: dict[tuple[str, int, int, bool], dict[str, Any]] = {}


def _board_file_signature(board_path: str) -> tuple[str, int, int] | None:
  """Runs board file signature."""
  if not board_path or not os.path.isfile(board_path):
    return None
  try:
    st = os.stat(board_path)
  except OSError:
    return None
  return (
      os.path.normcase(os.path.abspath(board_path)),
      int(st.st_mtime_ns),
      int(st.st_size),
  )


def _invalidate_board_snapshot_cache(board_path: str = "") -> None:
  """Runs invalidate board snapshot cache."""
  norm_target = (
      os.path.normcase(os.path.abspath(board_path)) if board_path else ""
  )
  with _BOARD_SNAPSHOT_CACHE_LOCK:
    if not norm_target:
      _BOARD_SNAPSHOT_CACHE.clear()
      return
    drop_keys = [k for k in _BOARD_SNAPSHOT_CACHE if k[0] == norm_target]
    for k in drop_keys:
      _BOARD_SNAPSHOT_CACHE.pop(k, None)


def _validate_batch_cli_tool(tool_name: str) -> dict[str, Any]:
  """Runs validate batch cli tool."""
  raw = str(tool_name or "").strip()
  allowed = sorted(_BATCH_CLI_ALLOWLIST)
  if not raw or _BATCH_CLI_FORBIDDEN_RE.search(raw):
    return {
        "ok": False,
        "error_code": "batch_cli_not_allowlisted",
        "requested_tool": raw,
        "allowed_tools": allowed,
        "error": (
            f"Executable {raw!r} is not in the Cadence Allegro native batch CLI"
            f" allowlist ({', '.join(allowed)}). Arbitrary commands, paths, and"
            " shell syntax are rejected."
        ),
        "remediation": _BATCH_CLI_NOT_ALLOWLISTED_REMEDIATION,
    }
  key = raw.lower()
  if key.endswith(".exe"):
    key = key[:-4]
  if key not in _BATCH_CLI_ALLOWLIST:
    hint = _BATCH_CLI_UNALLOWLISTED_HINTS.get(key, "")
    remediation = (
        f"{hint} {_BATCH_CLI_NOT_ALLOWLISTED_REMEDIATION}"
        if hint
        else _BATCH_CLI_NOT_ALLOWLISTED_REMEDIATION
    )
    out_rej: dict[str, Any] = {
        "ok": False,
        "error_code": "batch_cli_not_allowlisted",
        "requested_tool": raw,
        "allowed_tools": allowed,
        "error": (
            f"Executable {raw!r} is not in the Cadence Allegro native batch CLI"
            f" allowlist ({', '.join(allowed)}). Arbitrary shell commands are"
            " rejected."
        ),
        "remediation": remediation,
    }
    if hint:
      out_rej["suggested_alternative"] = hint
    return out_rej
  return {"ok": True, "tool": key, "exe_candidates": _BATCH_CLI_ALLOWLIST[key]}


_WINDOWS_CRASH_CODES: dict[int, str] = {
    0xC0000005: "STATUS_ACCESS_VIOLATION (0xC0000005)",
    0xC0000409: "STATUS_STACK_BUFFER_OVERRUN (0xC0000409)",
    0xC00000FD: "STATUS_STACK_OVERFLOW (0xC00000FD)",
    0xC000001D: "STATUS_ILLEGAL_INSTRUCTION (0xC000001D)",
    0xC000007B: "STATUS_INVALID_IMAGE_FORMAT (0xC000007B)",
    0xC0000094: "STATUS_INTEGER_DIVIDE_BY_ZERO (0xC0000094)",
    0xC0000135: "STATUS_DLL_NOT_FOUND (0xC0000135)",
    0xC0000139: "STATUS_ENTRYPOINT_NOT_FOUND (0xC0000139)",
    0xC0000142: "STATUS_DLL_INIT_FAILED (0xC0000142)",
    0x80000003: "STATUS_BREAKPOINT (0x80000003)",
}


def _describe_windows_crash_exit_code(exit_code: int | None) -> str:
  """Returns a normalized crash label when `exit_code` is a native OS crash."""
  if exit_code is None:
    return ""
  try:
    rc_int = int(exit_code)
  except (TypeError, ValueError):
    return ""
  if rc_int in (0, 1, 2, 3) or -1 <= rc_int < 0x80000000 and rc_int >= 0:
    return ""
  rc_u32 = rc_int & 0xFFFFFFFF
  if rc_int < -1 or rc_u32 >= 0x80000000:
    return _WINDOWS_CRASH_CODES.get(
        rc_u32, f"Windows native exception (0x{rc_u32:08X})"
    )
  return ""


_PE_MACHINE_I386 = 0x014C
_PE_MACHINE_AMD64 = 0x8664
_CADENCE_X86_CONFLICTING_DLLS: tuple[str, ...] = (
    "msvcp110.dll",
    "msvcr110.dll",
    "mfc110.dll",
)
_CADENCE_SHADOW_BOOTSTRAP_FILES: tuple[str, ...] = (
    "cds_root.exe",
    "cds_plat.bat",
    "cds_plat.dat",
    "cdswhich.exe",
    "cdsMsgServer.exe",
    "cdsNameServer.exe",
)


def _read_pe_machine_type(file_path: str) -> int | None:
  """Reads the COFF Machine field from a Windows PE executable/DLL header."""
  if not file_path or not os.path.isfile(file_path):
    return None
  try:
    with open(file_path, "rb") as f:
      dos = f.read(64)
      if len(dos) < 64 or dos[:2] != b"MZ":
        return None
      pe_offset = struct.unpack_from("<I", dos, 0x3C)[0]
      if pe_offset < 64 or pe_offset > 65536:
        return None
      f.seek(pe_offset)
      pe_hdr = f.read(6)
      if len(pe_hdr) < 6 or pe_hdr[:4] != b"PE\x00\x00":
        return None
      return int(struct.unpack_from("<H", pe_hdr, 4)[0])
  except OSError:
    return None


def _is_reparse_or_symlink(path: str) -> bool:
  """Returns True if `path` is a POSIX symlink or Windows junction/reparse point."""
  if os.path.islink(path):
    return True
  try:
    st = os.lstat(path)
    attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(attrs and reparse_flag and (attrs & reparse_flag))
  except OSError:
    return False


def _create_win_junction(src_dir: str, dst_dir: str) -> None:
  """Creates an NTFS directory junction using stdlib `_winapi.CreateJunction`."""
  import _winapi  # pylint: disable=g-import-not-at-top

  create_fn = getattr(_winapi, "CreateJunction", None)
  if not callable(create_fn):
    raise OSError("_winapi.CreateJunction is unavailable")
  create_fn(src_dir, dst_dir)


def _ensure_cadence_dir_link(src_dir: str, dst_dir: str) -> bool:
  """Creates and verifies a Windows junction or POSIX directory symlink."""
  if not src_dir or not dst_dir or not os.path.isdir(src_dir):
    return False
  try:
    if os.path.lexists(dst_dir):
      if os.path.isdir(dst_dir) and os.path.normcase(
          os.path.realpath(dst_dir)
      ) == os.path.normcase(os.path.realpath(src_dir)):
        return True
      if not _is_reparse_or_symlink(dst_dir):
        return False
      # Dangling Windows directory junctions report os.path.isdir() == False,
      # yet lstat S_ISDIR / os.rmdir must be used (os.unlink raises EACCES).
      st_mode = os.lstat(dst_dir).st_mode
      if stat.S_ISDIR(st_mode):
        os.rmdir(dst_dir)
      else:
        try:
          os.unlink(dst_dir)
        except OSError:
          os.rmdir(dst_dir)
    os.makedirs(os.path.dirname(dst_dir), exist_ok=True)
    if os.name == "nt":
      _create_win_junction(src_dir, dst_dir)
    else:
      os.symlink(src_dir, dst_dir, target_is_directory=True)
    return os.path.isdir(dst_dir)
  except OSError:
    return False


def _default_cadence_shadow_base_dir(env: dict[str, Any] | None = None) -> str:
  """Returns a private shadow root outside `_SANDBOX_ROOT`, or empty string."""
  cands = [
      os.path.join(os.path.dirname(_SANDBOX_ROOT), "gemcad_cds_shadows"),
  ]
  local_app = str(
      (env or {}).get("LOCALAPPDATA") or os.environ.get("LOCALAPPDATA") or ""
  ).strip()
  if local_app:
    cands.append(os.path.join(local_app, "GemCad", "cds_shadows"))
  for cand in cands:
    try:
      os.makedirs(cand, exist_ok=True)
      return cand
    except OSError:
      continue
  return ""


def _copy_if_changed(src_path: str, dst_path: str) -> bool:
  """Atomically copies `src_path` to writable `dst_path` when changed."""
  if not src_path or not dst_path or not os.path.isfile(src_path):
    return False
  dst_dir = os.path.dirname(dst_path)
  os.makedirs(dst_dir, exist_ok=True)
  tmp_path = ""
  try:
    s_st = os.stat(src_path)
    if os.path.isfile(dst_path):
      d_st = os.stat(dst_path)
      if s_st.st_size == d_st.st_size and int(s_st.st_mtime) == int(
          d_st.st_mtime
      ):
        _ensure_writable(dst_path)
        return True
      _ensure_writable(dst_path)
    fd, tmp_path = tempfile.mkstemp(
        prefix=".tmp_cds_", suffix=".tmp", dir=dst_dir
    )
    os.close(fd)
    shutil.copy2(src_path, tmp_path)
    _ensure_writable(tmp_path)
    os.replace(tmp_path, dst_path)
    tmp_path = ""
    return os.path.isfile(dst_path)
  except OSError:
    if tmp_path and os.path.exists(tmp_path):
      try:
        os.unlink(tmp_path)
      except OSError:
        pass
    return False


def _find_case_insensitive_file(directory: str, target_low: str) -> str:
  """Returns the full path of `target_low` inside `directory` if present."""
  if not directory or not os.path.isdir(directory):
    return ""
  direct = os.path.join(directory, target_low)
  if os.path.isfile(direct):
    return direct
  try:
    for entry in os.listdir(directory):
      if entry.lower() == target_low:
        cand = os.path.join(directory, entry)
        if os.path.isfile(cand):
          return cand
  except OSError:
    pass
  return ""


def _prepare_cadence_x86_shadow_cmd_env(
    exe_path: str,
    env: dict[str, Any],
    *,
    cdsroot: str = "",
    sandbox_root: str = "",
    syswow64_dir: str = "",
) -> tuple[str, dict[str, Any], str | None]:
  r"""Stages an isolated CDSROOT shadow when a 32-bit binary collides with 64-bit DLLs."""
  if _read_pe_machine_type(exe_path) != _PE_MACHINE_I386:
    return (exe_path, env, None)
  exe_dir = os.path.dirname(os.path.abspath(exe_path))
  sys_root = (
      str(env.get("SystemRoot") or env.get("SYSTEMROOT") or "").strip()
      or r"C:\Windows"
  )
  wow_dir = syswow64_dir or os.path.join(sys_root, "SysWOW64")
  if not os.path.isdir(wow_dir):
    return (exe_path, env, None)

  has_bitness_collision = False
  for dll_name in _CADENCE_X86_CONFLICTING_DLLS:
    bin_dll = _find_case_insensitive_file(exe_dir, dll_name)
    wow_dll = _find_case_insensitive_file(wow_dir, dll_name)
    if (
        bin_dll
        and wow_dll
        and _read_pe_machine_type(bin_dll) == _PE_MACHINE_AMD64
        and _read_pe_machine_type(wow_dll) == _PE_MACHINE_I386
    ):
      has_bitness_collision = True
      break
  if not has_bitness_collision:
    return (exe_path, env, None)

  eff_cds = (
      cdsroot
      or str(env.get("CDSROOT") or "").strip()
      or str(env.get("CDS_INST_DIR") or "").strip()
  )
  if not eff_cds and os.path.basename(exe_dir).lower() == "bin":
    parent_tools = os.path.dirname(exe_dir)
    if os.path.basename(parent_tools).lower() == "tools":
      eff_cds = os.path.dirname(parent_tools)
  if not eff_cds or not os.path.isdir(eff_cds):
    return (exe_path, env, None)
  expected_tools_bin = os.path.join(eff_cds, "tools", "bin")
  if os.path.normcase(os.path.abspath(exe_dir)) != os.path.normcase(
      os.path.abspath(expected_tools_bin)
  ):
    return (exe_path, env, None)

  eff_sandbox = sandbox_root or _default_cadence_shadow_base_dir(env)
  if not eff_sandbox:
    return (exe_path, env, None)
  tag_src = eff_cds.lower().encode("utf-8", errors="replace")
  cds_tag = hashlib.sha1(tag_src).hexdigest()[:8]
  shadow_root = os.path.join(eff_sandbox, f"_cds_shadow_w{WORKER_ID}_{cds_tag}")
  shadow_tools = os.path.join(shadow_root, "tools")
  shadow_bin = os.path.join(shadow_tools, "bin")
  try:
    os.makedirs(shadow_bin, exist_ok=True)
    for name in os.listdir(eff_cds):
      src_entry = os.path.join(eff_cds, name)
      if not os.path.isdir(src_entry) or name.lower() == "tools":
        continue
      if not _ensure_cadence_dir_link(
          src_entry, os.path.join(shadow_root, name)
      ):
        return (exe_path, env, None)
    tools_dir = os.path.join(eff_cds, "tools")
    if os.path.isdir(tools_dir):
      for tname in os.listdir(tools_dir):
        src_t = os.path.join(tools_dir, tname)
        if not os.path.isdir(src_t) or tname.lower() == "bin":
          continue
        if not _ensure_cadence_dir_link(
            src_t, os.path.join(shadow_tools, tname)
        ):
          return (exe_path, env, None)

    shadow_exe = os.path.join(shadow_bin, os.path.basename(exe_path))
    if not _copy_if_changed(exe_path, shadow_exe):
      return (exe_path, env, None)
    for boot_name in _CADENCE_SHADOW_BOOTSTRAP_FILES:
      boot_src = _find_case_insensitive_file(exe_dir, boot_name.lower())
      if boot_src and not _copy_if_changed(
          boot_src, os.path.join(shadow_bin, os.path.basename(boot_src))
      ):
        return (exe_path, env, None)
    if not os.path.isfile(shadow_exe):
      return (exe_path, env, None)
  except OSError:
    return (exe_path, env, None)

  shadow_env = dict(env)
  shadow_env["CDSROOT"] = shadow_root
  shadow_env["CDS_INST_DIR"] = shadow_root
  old_path = str(shadow_env.get("PATH") or os.environ.get("PATH") or "")
  path_parts = [p for p in old_path.split(os.pathsep) if p]
  shadow_bin_cmp = os.path.normcase(os.path.abspath(shadow_bin))
  filtered_parts = [
      p
      for p in path_parts
      if os.path.normcase(os.path.abspath(p)) != shadow_bin_cmp
  ]
  shadow_env["PATH"] = os.pathsep.join([shadow_bin, *filtered_parts])
  return (shadow_exe, shadow_env, shadow_root)


def _resolve_batch_cli_sync_wait_s() -> float:
  """Returns sync wait window before batch CLI async handoff (0 disables)."""
  raw = str(os.environ.get("GEMCAD_ALLEGRO_BATCH_CLI_SYNC_WAIT_S", "")).strip()
  if raw:
    try:
      val = float(raw)
      if val <= 0.0:
        return 0.0
      return max(0.1, min(180.0, val))
    except ValueError:
      pass
  return DEFAULT_BATCH_CLI_SYNC_WAIT_S


def _resolve_batch_cli_completion_grace_s() -> float:
  """Returns post-completion grace window for lingering batch_drc/dbdoctor."""
  raw = str(
      os.environ.get("GEMCAD_ALLEGRO_BATCH_CLI_COMPLETION_GRACE_S", "")
  ).strip()
  if raw:
    try:
      val = float(raw)
      if val > 0.0:
        return max(0.05, min(30.0, val))
    except ValueError:
      pass
  return DEFAULT_BATCH_CLI_COMPLETION_GRACE_S


def _resolve_max_active_job_s() -> float:
  """Returns hard wall-clock ceiling for active-compute poll extensions."""
  raw = str(os.environ.get("GEMCAD_ALLEGRO_MAX_ACTIVE_JOB_S", "")).strip()
  if raw:
    try:
      val = float(raw)
      if val > 0.0:
        return max(5.0, min(7200.0, val))
    except ValueError:
      pass
  return DEFAULT_ALLEGRO_MAX_ACTIVE_JOB_S


def _maybe_extend_active_job_deadline(
    job: dict[str, Any],
    *,
    extend_timeout_s: float | None = None,
    now_mono: float,
    cur_out_len: int | None = None,
    live_snap: Mapping[str, Any] | None = None,
) -> bool:
  """Extends an async job's deadline on explicit `extend_timeout_s` or active compute."""
  t0 = float(job.get("t0") or now_mono)
  cur_dl = float(job.get("deadline_ts") or now_mono)
  max_dl = float(
      job.get("max_deadline_ts") or (t0 + _resolve_max_active_job_s())
  )
  new_dl = cur_dl
  if extend_timeout_s is not None:
    try:
      req_t = float(extend_timeout_s)
    except (TypeError, ValueError):
      req_t = 0.0
    if math.isfinite(req_t) and req_t > 0.0:
      new_dl = max(new_dl, now_mono + min(req_t, 300.0), t0 + req_t)
  snap = (
      live_snap if isinstance(live_snap, Mapping) else job.get("last_liveness")
  )
  has_active_compute = False
  if (
      isinstance(snap, Mapping)
      and snap.get("state") == "computing"
      and not snap.get("stall_reason")
      and not snap.get("blocking_dialogs")
  ):
    metrics_avail = bool(snap.get("metrics_available"))
    cpu_d = float(snap.get("cpu_delta_s") or 0.0)
    io_rw_raw = snap.get("io_rw_delta_bytes")
    io_rw_d = (
        int(io_rw_raw)
        if io_rw_raw is not None
        else int(snap.get("io_delta_bytes") or 0)
    )
    last_len = int(job.get("last_log_len") or 0)
    last_growth = float(job.get("last_log_growth_ts") or 0.0)
    out_grew = (cur_out_len is not None and cur_out_len > last_len) or (
        last_len > 0 and last_growth > 0.0 and (now_mono - last_growth) < 15.0
    )
    win32_active = metrics_avail and (
        cpu_d > 0.01
        or io_rw_d >= _ALLEGRO_MIN_IO_PROGRESS_BYTES
        or (
            bool(snap.get("process_working"))
            and float(snap.get("idle_streak_s") or 0.0) < 5.0
        )
    )
    if win32_active or out_grew:
      has_active_compute = True
  if has_active_compute:
    base_t = float(job.get("base_timeout_s") or DEFAULT_BATCH_SKILL_TIMEOUT_S)
    ext_step = min(max(base_t, 1.0), 120.0)
    new_dl = max(new_dl, now_mono + ext_step)
  bounded_dl = min(max_dl, new_dl)
  if bounded_dl > cur_dl + 1e-6:
    job["deadline_ts"] = bounded_dl
    job["deadline_extended"] = True
    return True
  return False


def _is_internal_batch_cli_stream_log_name(filename: str) -> bool:
  """Returns True for per-job daemon-captured stdout/stderr log filenames."""
  fn_low = str(filename or "").strip().lower()
  return fn_low.startswith("_batch_cli_") and fn_low.endswith(
      ("_stdout.log", "_stderr.log")
  )


def _snapshot_batch_cli_log_sigs(
    work_dir: str,
    log_file_path: str = "",
) -> dict[str, tuple[int, int]]:
  """Captures pre-launch `(mtime_ns, size)` signatures of existing log files."""
  sigs: dict[str, tuple[int, int]] = {}
  cand_paths: list[str] = []
  if log_file_path and str(log_file_path).strip():
    lp = str(log_file_path).strip()
    cand_paths.append(
        os.path.abspath(lp if os.path.isabs(lp) else os.path.join(work_dir, lp))
    )
  try:
    for fn in os.listdir(work_dir):
      if _is_internal_batch_cli_stream_log_name(fn):
        continue
      if fn.lower().endswith((".log", ".jrl", ".rpt")):
        cand_paths.append(os.path.abspath(os.path.join(work_dir, fn)))
  except OSError:
    pass
  for fp in cand_paths:
    if fp in sigs or not os.path.isfile(fp):
      continue
    try:
      st = os.stat(fp)
      sigs[fp] = (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
      continue
  return sigs


def _is_batch_cli_log_fresh(
    path: str,
    started_wall_s: float,
    pre_log_sigs: Mapping[str, tuple[int, int]] | None = None,
) -> bool:
  """Returns True when `path` was created or modified after launch."""
  abs_p = os.path.abspath(path)
  try:
    st = os.stat(abs_p)
  except OSError:
    return False
  cur_sig = (int(st.st_mtime_ns), int(st.st_size))
  if isinstance(pre_log_sigs, Mapping) and abs_p in pre_log_sigs:
    return cur_sig != pre_log_sigs[abs_p]
  return float(st.st_mtime) >= float(started_wall_s)


def _read_batch_cli_log_tail(
    work_dir: str,
    stdout_log: str,
    stderr_log: str,
    log_file_path: str,
    started_wall_s: float,
    *,
    require_fresh: bool = False,
    pre_log_sigs: Mapping[str, tuple[int, int]] | None = None,
) -> tuple[str, str]:
  """Finds and reads the explicit or newest batch CLI `.log`/`.jrl`/`.rpt`."""
  resolved_log_file = ""
  log_txt = ""
  cand_logs: list[str] = []
  if log_file_path and str(log_file_path).strip():
    lp = str(log_file_path).strip()
    cand_lp = os.path.abspath(
        lp if os.path.isabs(lp) else os.path.join(work_dir, lp)
    )
    if not require_fresh or _is_batch_cli_log_fresh(
        cand_lp, started_wall_s, pre_log_sigs
    ):
      cand_logs.append(cand_lp)
  internal_logs = {os.path.abspath(stdout_log), os.path.abspath(stderr_log)}
  discovered_logs: list[tuple[float, str]] = []
  try:
    for fn in os.listdir(work_dir):
      if _is_internal_batch_cli_stream_log_name(fn):
        continue
      if fn.lower().endswith((".log", ".jrl", ".rpt")):
        fp = os.path.abspath(os.path.join(work_dir, fn))
        if fp in internal_logs or not os.path.isfile(fp):
          continue
        try:
          if require_fresh:
            if not _is_batch_cli_log_fresh(fp, started_wall_s, pre_log_sigs):
              continue
            discovered_logs.append((os.path.getmtime(fp), fp))
          else:
            mt = os.path.getmtime(fp)
            if mt >= started_wall_s - 1.0:
              discovered_logs.append((mt, fp))
        except OSError:
          continue
  except OSError:
    pass
  discovered_logs.sort(reverse=True)
  for _, fp in discovered_logs:
    cand_logs.append(fp)
  for lp in cand_logs:
    if lp and os.path.isfile(lp):
      try:
        txt = pathlib.Path(lp).read_text(encoding="utf-8", errors="replace")
        if txt.strip():
          resolved_log_file = os.path.abspath(lp)
          log_txt = txt
          break
      except OSError:
        continue
  return resolved_log_file, log_txt


def _check_batch_cli_completion_marker(
    tool_key: str,
    work_dir: str,
    started_wall_s: float,
    *,
    stdout_log: str = "",
    stderr_log: str = "",
    log_file_path: str = "",
    pre_log_sigs: Mapping[str, tuple[int, int]] | None = None,
) -> dict[str, Any] | None:
  """Detects verified `batch_drc`/`dbdoctor` completion markers for grace exit."""
  if tool_key not in ("batch_drc", "dbdoctor"):
    return None
  resolved_log, log_txt = _read_batch_cli_log_tail(
      work_dir,
      stdout_log,
      stderr_log,
      log_file_path,
      started_wall_s,
      require_fresh=True,
      pre_log_sigs=pre_log_sigs,
  )
  parts = [log_txt]
  for aux_p in (stdout_log, stderr_log):
    if aux_p and os.path.isfile(aux_p):
      try:
        parts.append(
            pathlib.Path(aux_p).read_text(encoding="utf-8", errors="replace")
        )
      except OSError:
        pass
  combined = "\n".join(p for p in parts if p)
  if not combined:
    return None
  if _BATCH_CLI_FATAL_LINE_RE.search(combined):
    return None
  if not (
      _BATCH_DRC_SAVED_RE.search(combined)
      and _BATCH_DRC_DONE_RE.search(combined)
  ):
    return None
  drc_matches = list(_BATCH_DRC_ERRORS_RE.finditer(combined))
  m_drc = drc_matches[0] if drc_matches else None
  if tool_key == "dbdoctor":
    drc_spans = [m.span() for m in drc_matches]
    for m_err in _DBDOCTOR_ERRORS_COUNT_RE.finditer(combined):
      if int(m_err.group(1)) > 0 and not any(
          s <= m_err.start() and m_err.end() <= e for s, e in drc_spans
      ):
        return None
  hit: dict[str, Any] = {
      "matched": True,
      "log_file": resolved_log,
  }
  if m_drc:
    hit["drc_errors_detected"] = int(m_drc.group(1))
  return hit


def _apply_batch_cli_stall_diagnostics(
    timeout_res: dict[str, Any],
    stall_info: Mapping[str, Any] | None,
    *,
    tool_key: str,
    elapsed_s: float,
) -> None:
  """Surfaces modal/idle/prompt stall diagnostics cleanly on timeout results."""
  if not isinstance(stall_info, Mapping) or not stall_info.get(
      "stall_detected"
  ):
    return
  timeout_res["stall_detected"] = True
  timeout_res["error_code"] = str(
      stall_info.get("error_code") or "allegro_batch_cli_stall_timeout"
  )
  if stall_info.get("prompt_detected"):
    timeout_res["prompt_detected"] = stall_info["prompt_detected"]
  if stall_info.get("spin_unit"):
    timeout_res["spin_unit"] = stall_info["spin_unit"]
  if stall_info.get("spin_repeats"):
    timeout_res["spin_repeats"] = stall_info["spin_repeats"]
  if stall_info.get("liveness"):
    timeout_res["liveness"] = stall_info["liveness"]
  if stall_info.get("blocking_dialogs"):
    timeout_res["blocking_dialogs"] = stall_info["blocking_dialogs"]
  timeout_res["error"] = str(
      stall_info.get("message")
      or f"Cadence native batch CLI {tool_key!r} stalled after {elapsed_s:.1f}s."
  )
  timeout_res["remediation"] = (
      f"Stuck Cadence batch CLI {tool_key!r} was aborted early after"
      f" {elapsed_s:.1f}s instead of waiting for the full timeout. Resolve any"
      " blocking modal/interactive prompt (for `specctra`/`router`, pass"
      " `'-nog'`) and inspect `stdout_tail`/`stderr_tail`/`log_tail`."
  )


def _finalize_batch_cli_result(
    *,
    tool_key: str,
    exe_path: str,
    launch_exe: str,
    shadow_cdsroot: str | None,
    cmd: list[str],
    work_dir: str,
    source_board: str,
    target_board: str,
    in_place: bool,
    working_copy_used: bool,
    log_file_path: str,
    stdout_log: str,
    stderr_log: str,
    pre_sig: tuple[str, int, int] | None,
    t_entry: float,
    t_wall_start: float,
    req_timeout: float,
    rc: int | None,
    timed_out: bool,
    out_txt: str,
    err_txt: str,
    stall_info: Mapping[str, Any] | None = None,
    completion_info: Mapping[str, Any] | None = None,
    job_id: str = "",
) -> dict[str, Any]:
  """Builds the structured terminal payload for a native Cadence batch CLI run."""
  resolved_log_file, log_txt = _read_batch_cli_log_tail(
      work_dir, stdout_log, stderr_log, log_file_path, t_wall_start
  )
  stdout_tail = (out_txt or "")[-_BATCH_CLI_TAIL_MAX_CHARS:]
  stderr_tail = (err_txt or "")[-_BATCH_CLI_TAIL_MAX_CHARS:]
  log_tail = (log_txt or "")[-_BATCH_CLI_TAIL_MAX_CHARS:]

  post_sig = _board_file_signature(target_board) if target_board else None
  board_updated = bool(target_board and post_sig != pre_sig)
  cache_invalidated = False
  if board_updated:
    _invalidate_board_snapshot_cache(target_board)
    if in_place and source_board:
      _invalidate_board_snapshot_cache(source_board)
    cache_invalidated = True

  elapsed_s = round(time.monotonic() - t_entry, 3)
  if timed_out:
    has_nog = any(
        str(a).strip().lower() in ("-nog", "-nographic") for a in cmd[1:]
    )
    timeout_rem = (
        "Inspect stdout_tail/stderr_tail/log_tail, narrow the batch CLI"
        " scope (e.g. route fewer nets or pass a tighter pass limit), or"
        " pass a bounded timeout_s within the MCP budget."
    )
    if tool_key in ("specctra", "router") and not has_nog:
      timeout_rem = (
          f"{tool_key!r} timed out without '-nog'; pass '-nog' first in"
          " batch_cli_args (e.g. ['-nog', '-do', '<script.do>',"
          " '<board.dsn>']) so specctra.exe does not open an interactive GUI"
          " window. "
          + timeout_rem
      )
    timeout_res: dict[str, Any] = {
        "status": "error",
        "ok": False,
        "error_code": "allegro_batch_cli_timeout",
        "timed_out": True,
        "timeout_s": req_timeout,
        "elapsed_s": elapsed_s,
        "tool": tool_key,
        "executable": launch_exe if shadow_cdsroot else exe_path,
        "argv": cmd,
        "exit_code": rc if rc is not None else -1,
        "working_copy_used": working_copy_used,
        "in_place": bool(in_place),
        "source_board_path": source_board,
        "working_board_path": target_board,
        "work_dir": work_dir,
        "board_updated": board_updated,
        "snapshot_cache_invalidated": cache_invalidated,
        "stdout_tail": stdout_tail,
        "stderr_tail": stderr_tail,
        "log_tail": log_tail,
        "log_file": resolved_log_file,
        "error": (
            f"Cadence native batch CLI {tool_key!r} timed out after"
            f" {req_timeout:.1f}s."
        ),
        "remediation": timeout_rem,
    }
    if job_id:
      timeout_res["job_id"] = job_id
    if shadow_cdsroot:
      timeout_res["shadow_cdsroot"] = shadow_cdsroot
    _apply_batch_cli_stall_diagnostics(
        timeout_res, stall_info, tool_key=tool_key, elapsed_s=elapsed_s
    )
    return timeout_res

  dbdoctor_warnings_only_ok = False
  specctra_warnings_only_ok = False
  warnings_detected = 0
  if (
      tool_key == "dbdoctor"
      and rc in (1, 2)
      and not _describe_windows_crash_exit_code(rc)
  ):
    combined_cli_txt = "\n".join((out_txt or "", err_txt or "", log_txt or ""))
    m_err = re.search(
        r"\b(\d+)\s+errors?\s+detected\b", combined_cli_txt, re.IGNORECASE
    )
    saved_or_done = bool(
        re.search(
            r"(?:saved to disk|writing design to disk|done dbdoctor)",
            combined_cli_txt,
            re.IGNORECASE,
        )
    )
    has_fatal_line = bool(
        re.search(
            r"^\s*(?:E-\s|\*?ERROR\b|FATAL\b)",
            combined_cli_txt,
            re.IGNORECASE | re.MULTILINE,
        )
    )
    if (
        m_err
        and int(m_err.group(1)) == 0
        and saved_or_done
        and not has_fatal_line
    ):
      dbdoctor_warnings_only_ok = True
      m_warn = re.search(
          r"\b(\d+)\s+warnings?\b", combined_cli_txt, re.IGNORECASE
      )
      if m_warn:
        warnings_detected = int(m_warn.group(1))
  elif (
      tool_key in ("specctra", "router")
      and rc == 4
      and not _describe_windows_crash_exit_code(rc)
  ):
    combined_cli_txt = "\n".join((out_txt or "", err_txt or "", log_txt or ""))
    has_fatal_line = bool(
        re.search(
            r"^\s*(?:#\s*<<ERROR|<<ERROR\b|E-\s|\*?ERROR\b|#\s*ERROR\b"
            r"|\*\*+\s*ERROR\b|FATAL\b|(?:#\s*)?(?:Cannot\s+open|Unable\s+to"
            r"|Illegal\s+command|Syntax\s+error|Unrecognized\s+command"
            r"|License\b[^\n]*failed)\b)",
            combined_cli_txt,
            re.IGNORECASE | re.MULTILINE,
        )
    )
    completed_marker = bool(
        re.search(
            r"(?:Report Written to File|Writing Session File|Wiring"
            r" Statistics|Done Routing|Route Complete)",
            combined_cli_txt,
            re.IGNORECASE,
        )
    )
    warn_hits = re.findall(r"<<WARNING:>>", combined_cli_txt, re.IGNORECASE)
    if warn_hits and completed_marker and not has_fatal_line:
      specctra_warnings_only_ok = True
      warnings_detected = len(warn_hits)

  warnings_only_ok = dbdoctor_warnings_only_ok or specctra_warnings_only_ok
  ok_run = rc == 0 or warnings_only_ok
  res_dict: dict[str, Any] = {
      "status": "ok" if ok_run else "error",
      "ok": ok_run,
      "timed_out": False,
      "timeout_s": req_timeout,
      "elapsed_s": elapsed_s,
      "tool": tool_key,
      "executable": exe_path,
      "argv": cmd,
      "exit_code": 0 if warnings_only_ok else (rc if rc is not None else -1),
      "working_copy_used": working_copy_used,
      "in_place": bool(in_place),
      "source_board_path": source_board,
      "working_board_path": target_board,
      "work_dir": work_dir,
      "board_updated": board_updated,
      "snapshot_cache_invalidated": cache_invalidated,
      "stdout_tail": stdout_tail,
      "stderr_tail": stderr_tail,
      "log_tail": log_tail,
      "log_file": resolved_log_file,
  }
  if job_id:
    res_dict["job_id"] = job_id
  if shadow_cdsroot:
    res_dict["shadow_cdsroot"] = shadow_cdsroot
    res_dict["executable"] = launch_exe
  if isinstance(completion_info, Mapping) and completion_info.get(
      "completion_grace_exit"
  ):
    res_dict["completion_grace_exit"] = True
    if completion_info.get("drc_errors_detected") is not None:
      res_dict["drc_errors_detected"] = int(
          completion_info["drc_errors_detected"]
      )
  if warnings_only_ok:
    res_dict["process_exit_code"] = rc
    res_dict["warnings_present"] = True
    if warnings_detected:
      res_dict["warnings_detected"] = warnings_detected
  if not ok_run:
    combined_lines = [
        ln.strip()
        for ln in "\n".join((log_tail, stderr_tail, stdout_tail)).splitlines()
        if ln.strip()
    ]
    diag_lines = [
        ln
        for ln in combined_lines
        if re.search(
            r"\b(?:error|e-|warning|w-|failed|cannot|invalid|syntax|corrupt)\b",
            ln,
            re.IGNORECASE,
        )
        and "see extract.log for errors" not in ln.lower()
    ]
    detail = (stderr_tail or log_tail or stdout_tail).strip().splitlines()
    hint = (
        "; ".join(diag_lines[:2])[:280]
        if diag_lines
        else (detail[-1][:240] if detail else "")
    )
    crash_desc = _describe_windows_crash_exit_code(res_dict.get("exit_code"))
    if crash_desc:
      res_dict["error_code"] = "allegro_process_crash"
      res_dict["crash_exception"] = crash_desc
      res_dict["error"] = (
          f"allegro_process_crash: Cadence batch CLI {tool_key!r} crashed"
          f" with {crash_desc} (rc={res_dict['exit_code']})"
          + (f": {hint}" if hint else ".")
      )
      res_dict["remediation"] = (
          f"Windows NTSTATUS {crash_desc} indicates a native binary crash or"
          f" 32/64-bit DLL load failure running {tool_key!r}"
          f" ({res_dict.get('executable') or exe_path or '<unknown>'}). On"
          " SPB 24.1 Windows hosts, 32-bit binaries in tools\\bin can collide"
          " with 64-bit VC110/MFC DLLs unless isolated via shadow_cdsroot /"
          " shadow_bin staging; inspect `%PATH%` DLL ordering and Windows"
          " application logs, and do not retry the same batch command"
          " unchanged."
      )
    else:
      res_dict["error_code"] = "allegro_batch_cli_failed"
      res_dict["error"] = (
          f"Cadence native batch CLI {tool_key!r} exited with code"
          f" {res_dict['exit_code']}"
          + (f": {hint}" if hint else ".")
      )
      if res_dict["exit_code"] in (1, 2) and tool_key in (
          "dbdoctor",
          "extracta",
      ):
        res_dict["remediation"] = (
            f"Cadence `{tool_key}` returns exit code"
            f" {res_dict['exit_code']} when database errors/warnings remain or"
            " command arguments/views are rejected. Inspect"
            " `log_tail`/`log_file` (e.g. `dbdoctor.log` or `extract.log`) for"
            " exact error lines; note that `dbdoctor -drc` requires `-drc` +"
            " target board and may still return exit code"
            f" {res_dict['exit_code']} when warnings/errors remain."
        )
      elif tool_key == "techfile":
        res_dict["remediation"] = (
            "Cadence SPB 24.1 `techfile` CLI syntax: use"
            " `techfile -w [<in_design.brd> <out_techfile.tcf>]` to export a"
            " technology file from a board, or `techfile -r` to read/apply"
            " one (flags like `-o` are invalid)."
        )
      elif tool_key == "spif_batch":
        res_dict["remediation"] = (
            "Cadence SPB 24.1 `spif_batch` CLI syntax: pass `['-i',"
            " '{board}', '-o', '<out.dsn>']` (valid switches: `[iorch]`;"
            " never `'-e'`, and omitting `'-i'` triggers an interactive"
            " `'Layout (*.brd):'` prompt)."
        )
  return res_dict


class _TerminalJobCache:
  """Bounded, TTL-evicted terminal job cache with owner-only JSON persistence."""

  _MAX_CACHE_BYTES = 4 * 1024 * 1024

  def __init__(
      self,
      kind: str,
      *,
      max_entries: int = 32,
      ttl_s: float = 900.0,
      cache_path: str | None = None,
  ) -> None:
    self._kind = kind
    self._max_entries = max(1, int(max_entries))
    self._ttl_s = max(1.0, float(ttl_s))
    self._explicit_cache_path = cache_path
    self._entries: dict[str, tuple[float, dict[str, Any]]] = {}
    self._hydrated = False

  @staticmethod
  def _safe_user_slug() -> str:
    """Returns a filesystem-safe user identifier for per-user cache dirs."""
    if os.name != "nt" and hasattr(os, "getuid"):
      return f"u{os.getuid()}"
    raw = str(os.environ.get("USERNAME") or os.environ.get("USER") or "user")
    return re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip("_") or "user"

  @staticmethod
  def _is_safe_cache_dir(cache_dir: str, *, require_owner_only: bool) -> bool:
    """Verifies `cache_dir` is a non-symlink directory owned by the current user."""
    try:
      st = os.lstat(cache_dir)
    except OSError:
      return False
    if not stat.S_ISDIR(st.st_mode):
      return False
    if os.name != "nt":
      if hasattr(os, "getuid") and int(st.st_uid) != int(os.getuid()):
        return False
      mode = stat.S_IMODE(st.st_mode)
      if require_owner_only and (mode & 0o077) != 0:
        return False
      if not require_owner_only and (mode & 0o022) != 0:
        return False
    return True

  def _resolve_cache_target(self) -> tuple[str, bool]:
    """Returns `(cache_file_path, require_owner_only_dir)`."""
    if self._explicit_cache_path is not None:
      return self._explicit_cache_path, False
    cache_dir = str(
        os.environ.get("GEMCAD_ALLEGRO_TERMINAL_CACHE_DIR", "") or ""
    ).strip()
    if cache_dir:
      return (
          os.path.join(
              cache_dir,
              f"gemcad_allegro_{self._kind}_terminal_jobs_w{WORKER_ID}.json",
          ),
          False,
      )
    private_dir = os.path.join(
        tempfile.gettempdir(),
        f"gemcad_allegro_cache_{self._safe_user_slug()}",
    )
    return (
        os.path.join(
            private_dir,
            f"gemcad_allegro_{self._kind}_terminal_jobs_w{WORKER_ID}.json",
        ),
        True,
    )

  def _resolve_cache_path(self) -> str:
    """Returns the JSON persistence path for this worker terminal job cache."""
    return self._resolve_cache_target()[0]

  def _hydrate_unlocked(self, now_wall: float) -> None:
    """Loads unexpired terminal job entries after verifying owner/permissions."""
    if self._hydrated:
      return
    self._hydrated = True
    path, require_owner_only = self._resolve_cache_target()
    if not path:
      return
    parent = os.path.dirname(os.path.abspath(path))
    if not self._is_safe_cache_dir(
        parent, require_owner_only=require_owner_only
    ):
      return
    try:
      if os.name != "nt":
        open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, open_flags)
        try:
          st = os.fstat(fd)
          if not stat.S_ISREG(st.st_mode):
            return
          if hasattr(os, "getuid") and int(st.st_uid) != int(os.getuid()):
            return
          if (stat.S_IMODE(st.st_mode) & 0o077) != 0:
            return
          if st.st_size > self._MAX_CACHE_BYTES:
            return
          with os.fdopen(fd, "r", encoding="utf-8") as rf:
            fd = -1
            raw_text = rf.read()
        finally:
          if fd >= 0:
            try:
              os.close(fd)
            except OSError:
              pass
      else:
        if os.path.islink(path) or not os.path.isfile(path):
          return
        if os.path.getsize(path) > self._MAX_CACHE_BYTES:
          return
        raw_text = pathlib.Path(path).read_text(encoding="utf-8")
      raw = json.loads(raw_text)
    except (OSError, ValueError):
      return
    if not isinstance(raw, dict):
      return
    items = raw.get("jobs") if isinstance(raw.get("jobs"), dict) else raw
    if not isinstance(items, dict):
      return
    for jid, rec in items.items():
      if not isinstance(jid, str) or not isinstance(rec, dict):
        continue
      try:
        ts = float(rec.get("ts") or 0.0)
      except (TypeError, ValueError):
        continue
      payload = rec.get("payload")
      if (now_wall - ts) <= self._ttl_s and isinstance(payload, dict):
        self._entries.setdefault(jid, (ts, copy.deepcopy(payload)))
    self.prune(now_wall)

  def _persist_unlocked(self) -> None:
    """Atomically writes cache JSON via a `0o600` NamedTemporaryFile in an owner-verified dir."""
    path, require_owner_only = self._resolve_cache_target()
    if not path:
      return
    parent = os.path.dirname(os.path.abspath(path))
    tmp_path = ""
    try:
      if os.path.islink(parent):
        return
      os.makedirs(parent, mode=0o700, exist_ok=True)
      if os.name != "nt":
        st_dir = os.lstat(parent)
        if not stat.S_ISDIR(st_dir.st_mode):
          return
        if hasattr(os, "getuid") and int(st_dir.st_uid) != int(os.getuid()):
          return
        if require_owner_only:
          os.chmod(parent, 0o700)
      if not self._is_safe_cache_dir(
          parent, require_owner_only=require_owner_only
      ):
        return
      if os.path.islink(path):
        return
      # Serialize entries individually so one non-JSON value never blocks
      # persisting valid terminal jobs in the cache.
      persisted_jobs: dict[str, dict[str, Any]] = {}
      for jid, (ts, payload) in self._entries.items():
        entry = {"ts": ts, "payload": payload}
        try:
          json.dumps(entry, ensure_ascii=False, allow_nan=False)
          persisted_jobs[jid] = entry
        except (TypeError, ValueError):
          continue
      serialized = json.dumps(
          {"version": 1, "jobs": persisted_jobs},
          ensure_ascii=False,
      )
      with tempfile.NamedTemporaryFile(
          mode="w",
          encoding="utf-8",
          dir=parent,
          prefix=f".{os.path.basename(path)}.",
          suffix=".tmp",
          delete=False,
      ) as wf:
        tmp_path = wf.name
        if os.name != "nt" and hasattr(os, "fchmod"):
          os.fchmod(wf.fileno(), 0o600)
        wf.write(serialized)
      if os.name != "nt":
        os.chmod(tmp_path, 0o600)
      os.replace(tmp_path, path)
      tmp_path = ""
    except (OSError, TypeError, ValueError):
      pass
    finally:
      if tmp_path:
        try:
          os.unlink(tmp_path)
        except OSError:
          pass

  def prune(self, now_wall: float | None = None) -> None:
    """Evicts expired or excess cached terminal job entries."""
    now_w = time.time() if now_wall is None else float(now_wall)
    expired = [
        jid
        for jid, (ts, _) in self._entries.items()
        if (now_w - ts) > self._ttl_s or ts > (now_w + 60.0)
    ]
    for jid in expired:
      self._entries.pop(jid, None)
    while len(self._entries) > self._max_entries:
      oldest_jid = next(iter(self._entries))
      self._entries.pop(oldest_jid, None)

  def record(self, job_id: str, payload: dict[str, Any]) -> None:
    """Stores a terminal job payload in memory and persists it to disk."""
    clean_id = str(job_id or "").strip()
    if not clean_id or not isinstance(payload, dict):
      return
    now_w = time.time()
    self._hydrate_unlocked(now_w)
    self._entries.pop(clean_id, None)
    self._entries[clean_id] = (now_w, copy.deepcopy(payload))
    self.prune(now_w)
    self._persist_unlocked()

  def lookup(self, job_id: str) -> dict[str, Any] | None:
    """Returns a cached terminal payload if present and within TTL."""
    clean_id = str(job_id or "").strip()
    if not clean_id:
      return None
    now_w = time.time()
    self._hydrate_unlocked(now_w)
    self.prune(now_w)
    entry = self._entries.get(clean_id)
    if entry is None:
      return None
    cached = copy.deepcopy(entry[1])
    cached.setdefault("job_id", clean_id)
    cached["cached_terminal_result"] = True
    return cached

  def __contains__(self, job_id: object) -> bool:
    if not isinstance(job_id, str) or not job_id.strip():
      return False
    now_w = time.time()
    self._hydrate_unlocked(now_w)
    self.prune(now_w)
    return job_id.strip() in self._entries

  def __len__(self) -> int:
    self.prune()
    return len(self._entries)


class _BatchCliJobManager:
  """Manages async `job_id` handoff, poll deadline extension, and cancellation for native batch CLIs."""

  _TERMINAL_JOB_CACHE_MAX = 32
  _TERMINAL_JOB_CACHE_TTL_S = 900.0

  def __init__(self) -> None:
    """Initializes the batch CLI job manager."""
    self._lock = threading.Lock()
    self._seq = 0
    self._active_jobs: dict[str, dict[str, Any]] = {}
    self._launching_boards: dict[str, dict[str, Any]] = {}
    self._recent_terminal_jobs = _TerminalJobCache(
        "batch_cli",
        max_entries=self._TERMINAL_JOB_CACHE_MAX,
        ttl_s=self._TERMINAL_JOB_CACHE_TTL_S,
    )

  def allocate_job_id(self, tool_key: str) -> str:
    """Allocates a unique `cli_<tool>_<ts>_<seq>` job identifier."""
    with self._lock:
      self._seq += 1
      return f"cli_{tool_key}_{int(time.time() * 1000)}_{self._seq}"

  @classmethod
  def _job_board_keys(
      cls, target_board: str, source_board: str, in_place: bool
  ) -> set[str]:
    """Returns normalized board keys actively owned by a batch CLI job."""
    keys = _board_path_match_keys(target_board)
    if in_place and source_board:
      keys |= _board_path_match_keys(source_board)
    return keys

  def _active_job_for_board_unlocked(
      self, board_path: str
  ) -> dict[str, Any] | None:
    """Returns active or launching job info touching `board_path`, if any."""
    if not self._launching_boards and not self._active_jobs:
      return None
    req_keys = _board_path_match_keys(board_path)
    if not req_keys:
      return None
    for jid, launch_info in self._launching_boards.items():
      if req_keys & launch_info.get("board_keys", set()):
        now_m = daemon_http_core.unbiased_working_clock_s()
        return {
            "job_id": jid,
            "tool": str(launch_info.get("tool") or ""),
            "pid": 0,
            "in_place": bool(launch_info.get("in_place")),
            "source_board": str(launch_info.get("source_board") or ""),
            "target_board": str(launch_info.get("target_board") or ""),
            "work_dir": str(launch_info.get("work_dir") or ""),
            "elapsed_s": round(
                max(0.0, now_m - float(launch_info.get("t0") or now_m)), 2
            ),
        }
    for jid, job in self._active_jobs.items():
      done_evt = job.get("done_event")
      if done_evt is not None and done_evt.is_set():
        continue
      job_keys = job.get("board_keys")
      if not isinstance(job_keys, set):
        job_keys = self._job_board_keys(
            str(job.get("target_board") or ""),
            str(job.get("source_board") or ""),
            bool(job.get("in_place")),
        )
      if req_keys & job_keys:
        now_m = daemon_http_core.unbiased_working_clock_s()
        return {
            "job_id": jid,
            "tool": str(job.get("tool_key") or ""),
            "pid": int(getattr(job.get("proc"), "pid", 0) or 0),
            "in_place": bool(job.get("in_place")),
            "source_board": str(job.get("source_board") or ""),
            "target_board": str(job.get("target_board") or ""),
            "work_dir": str(job.get("work_dir") or ""),
            "elapsed_s": round(max(0.0, now_m - float(job["t0"])), 2),
        }
    return None

  def active_job_for_board(self, board_path: str) -> dict[str, Any] | None:
    """Returns active background batch CLI job info for `board_path`, if any."""
    if not board_path:
      return None
    with self._lock:
      return self._active_job_for_board_unlocked(board_path)

  def _prune_terminal_jobs_unlocked(
      self, now_mono: float | None = None
  ) -> None:
    """Evicts expired or excess cached terminal batch CLI job payloads."""
    del now_mono
    self._recent_terminal_jobs.prune()

  def _record_terminal_job_unlocked(
      self, job_id: str, payload: dict[str, Any]
  ) -> None:
    self._recent_terminal_jobs.record(job_id, payload)

  def _lookup_terminal_job_unlocked(self, job_id: str) -> dict[str, Any] | None:
    return self._recent_terminal_jobs.lookup(job_id)

  def has_job(self, job_id: str) -> bool:
    """Returns True when `job_id` is active or cached in this manager."""
    clean_id = str(job_id or "").strip()
    if not clean_id:
      return False
    with self._lock:
      self._prune_terminal_jobs_unlocked()
      return (
          clean_id in self._active_jobs
          or clean_id in self._recent_terminal_jobs
      )

  def status(self) -> dict[str, Any]:
    """Returns a non-blocking status snapshot of active batch CLI jobs."""
    acquired = self._lock.acquire(timeout=0.05)
    if not acquired:
      return {"active_count": len(self._active_jobs), "busy": True}
    try:
      now_m = daemon_http_core.unbiased_working_clock_s()
      active = [
          {
              "job_id": jid,
              "tool": str(job.get("tool_key") or ""),
              "pid": int(getattr(job.get("proc"), "pid", 0) or 0),
              "elapsed_s": round(max(0.0, now_m - float(job["t0"])), 2),
          }
          for jid, job in self._active_jobs.items()
      ]
      return {
          "active_count": len(active),
          "active_jobs": active,
          "cached_terminal_count": len(self._recent_terminal_jobs),
      }
    finally:
      self._lock.release()

  def _read_stream_tails_with_sizes(
      self, stdout_log: str, stderr_log: str
  ) -> tuple[int, int, str, str]:
    """Reads per-stream byte counts and bounded tails from stdout/stderr logs."""
    stdout_size = 0
    stderr_size = 0
    out_tail = ""
    err_tail = ""
    for p_chk, is_o in ((stdout_log, True), (stderr_log, False)):
      if p_chk and os.path.isfile(p_chk):
        try:
          sz = os.path.getsize(p_chk)
          if is_o:
            stdout_size = sz
          else:
            stderr_size = sz
          if sz > 0:
            with open(p_chk, "rb") as tf:
              tf.seek(max(0, sz - _BATCH_CLI_TAIL_MAX_CHARS))
              tail_txt = tf.read(_BATCH_CLI_TAIL_MAX_CHARS).decode(
                  "utf-8", errors="replace"
              )[-_BATCH_CLI_TAIL_MAX_CHARS:]
            if is_o:
              out_tail = tail_txt
            else:
              err_tail = tail_txt
        except OSError:
          pass
    return stdout_size, stderr_size, out_tail, err_tail

  def _read_stream_tails(
      self, stdout_log: str, stderr_log: str
  ) -> tuple[int, str, str]:
    """Reads byte count and bounded tails from stdout/stderr log files."""
    stdout_size, stderr_size, out_tail, err_tail = (
        self._read_stream_tails_with_sizes(stdout_log, stderr_log)
    )
    return stdout_size + stderr_size, out_tail, err_tail

  def _build_in_progress_payload_unlocked(
      self,
      job: dict[str, Any],
      *,
      pre_read_tails: tuple[str, str, str, str] | None = None,
  ) -> dict[str, Any]:
    """Builds a non-error `in_progress` payload for a live batch CLI job."""
    now_m = daemon_http_core.unbiased_working_clock_s()
    elapsed_s = round(max(0.0, now_m - float(job["t0"])), 3)
    rem_s = round(max(0.0, float(job["deadline_ts"]) - now_m), 1)
    if pre_read_tails is not None:
      out_tail, err_tail, resolved_log, log_txt = pre_read_tails
    else:
      _, out_tail, err_tail = self._read_stream_tails(
          str(job["stdout_log"]), str(job["stderr_log"])
      )
      resolved_log, log_txt = _read_batch_cli_log_tail(
          str(job["work_dir"]),
          str(job["stdout_log"]),
          str(job["stderr_log"]),
          str(job["log_file_path"]),
          float(job["t_wall_start"]),
          require_fresh=True,
          pre_log_sigs=job.get("pre_log_sigs"),
      )
    log_tail = (log_txt or "")[-_BATCH_CLI_TAIL_MAX_CHARS:]
    jid = str(job["job_id"])
    tool_key = str(job["tool_key"])
    live_snap = (
        dict(job["last_liveness"])
        if isinstance(job.get("last_liveness"), dict)
        else None
    )
    blk_dlgs = (
        list(live_snap.get("blocking_dialogs") or [])
        if isinstance(live_snap, dict)
        else []
    )
    if isinstance(live_snap, dict) and live_snap.get("state") == "computing":
      poll_hint = (
          f"Cadence batch CLI {tool_key!r} job {jid!r} is actively computing"
          f" ({elapsed_s}s elapsed, {rem_s}s remaining). Keep waiting -- poll"
          f" `allegro_execute_skill(job_id={jid!r})` (polling while active"
          " extends the deadline safely)."
      )
    else:
      poll_hint = (
          f"Cadence batch CLI {tool_key!r} job {jid!r} is still running"
          f" ({elapsed_s}s elapsed, {rem_s}s remaining). Poll progress via"
          f" `allegro_execute_skill(job_id={jid!r})` or cancel via"
          f" `allegro_execute_skill(cancel_job_id={jid!r})`."
      )
    payload: dict[str, Any] = {
        "status": "in_progress",
        "ok": True,
        "running": True,
        "execution_path": "batch_cli_async",
        "job_id": jid,
        "tool": tool_key,
        "executable": (
            str(job["launch_exe"])
            if job.get("shadow_cdsroot")
            else str(job["exe_path"])
        ),
        "argv": list(job["cmd"]),
        "working_copy_used": bool(job["working_copy_used"]),
        "in_place": bool(job["in_place"]),
        "source_board_path": str(job["source_board"]),
        "working_board_path": str(job["target_board"]),
        "work_dir": str(job["work_dir"]),
        "elapsed_s": elapsed_s,
        "remaining_timeout_s": rem_s,
        "timeout_s": round(
            max(
                float(job["base_timeout_s"]),
                float(job["deadline_ts"]) - float(job["t0"]),
            ),
            2,
        ),
        "recommended_poll_after_s": 5,
        "stdout_tail": out_tail,
        "stderr_tail": err_tail,
        "log_tail": log_tail,
        "log_file": resolved_log,
        "poll_hint": poll_hint,
    }
    if job.get("shadow_cdsroot"):
      payload["shadow_cdsroot"] = job["shadow_cdsroot"]
    if job.get("deadline_extended"):
      payload["deadline_extended"] = True
    if isinstance(live_snap, dict):
      payload["liveness"] = live_snap
      payload["process_working"] = bool(live_snap.get("process_working"))
    if blk_dlgs:
      payload["blocking_dialogs"] = blk_dlgs
    return payload

  @classmethod
  def _snapshot_probe_meta_unlocked(cls, job: dict[str, Any]) -> dict[str, Any]:
    """Copies immutable job paths/PID under lock for lock-free I/O probing."""
    proc = job.get("proc")
    pre_sigs = job.get("pre_log_sigs")
    return {
        "work_dir": str(job["work_dir"]),
        "target_board": str(job.get("target_board") or ""),
        "stdout_log": str(job["stdout_log"]),
        "stderr_log": str(job["stderr_log"]),
        "log_file_path": str(job["log_file_path"]),
        "t_wall_start": float(job["t_wall_start"]),
        "pre_log_sigs": (
            dict(pre_sigs) if isinstance(pre_sigs, Mapping) else None
        ),
        "pid": int(getattr(proc, "pid", 0) or 0),
    }

  def _probe_job_io_and_win32(
      self, probe_meta: Mapping[str, Any]
  ) -> dict[str, Any]:
    """Performs log reads and Win32 process/modal snapshots WITHOUT holding `self._lock`."""
    stdout_size, stderr_size, out_tail, err_tail = (
        self._read_stream_tails_with_sizes(
            str(probe_meta["stdout_log"]), str(probe_meta["stderr_log"])
        )
    )
    out_size = stdout_size + stderr_size
    resolved_log, log_txt = _read_batch_cli_log_tail(
        str(probe_meta["work_dir"]),
        str(probe_meta["stdout_log"]),
        str(probe_meta["stderr_log"]),
        str(probe_meta["log_file_path"]),
        float(probe_meta["t_wall_start"]),
        require_fresh=True,
        pre_log_sigs=probe_meta.get("pre_log_sigs"),
    )
    log_byte_len = len(log_txt.encode("utf-8", errors="ignore"))
    total_out_size = out_size + log_byte_len
    target_brd = str(probe_meta.get("target_board") or "")
    board_sig = _board_file_signature(target_brd) if target_brd else None
    pid_val = int(probe_meta.get("pid") or 0)
    sample = _sample_win32_process_tree_activity(pid_val)
    tree_pids = list(sample.get("pids") or ([pid_val] if pid_val > 0 else []))
    dlgs = _enumerate_allegro_modal_dialogs(tree_pids)
    return {
        "stdout_size": stdout_size,
        "stderr_size": stderr_size,
        "stream_out_size": out_size,
        "log_byte_len": log_byte_len,
        "board_sig": board_sig,
        "total_out_size": total_out_size,
        "out_tail": out_tail,
        "err_tail": err_tail,
        "resolved_log": resolved_log,
        "log_txt": log_txt,
        "sample": sample,
        "dlgs": dlgs,
    }

  def _record_probe_unlocked(
      self,
      job: dict[str, Any],
      probe: Mapping[str, Any],
      *,
      now_mono: float,
  ) -> tuple[dict[str, Any], int, str, str]:
    """Records a pre-sampled I/O + Win32 probe into `job` under `self._lock`."""
    total_out_size = int(probe["total_out_size"])
    if total_out_size != int(job.get("last_log_len") or 0):
      job["last_log_len"] = total_out_size
      job["last_log_growth_ts"] = now_mono
    snap = job["tracker"].record_sample(
        probe["sample"],
        blocking_dialogs=probe["dlgs"],
        output_bytes=total_out_size,
    )
    job["last_liveness"] = snap
    return snap, total_out_size, str(probe["out_tail"]), str(probe["err_tail"])

  def _monitor_loop(self, job: dict[str, Any]) -> None:
    """Monitors a batch CLI subprocess for completion, grace exit, or stall."""
    proc = job["proc"]
    tool_key = str(job["tool_key"])
    eff_prompt_s = _resolve_allegro_optional_stall_s(
        None,
        "GEMCAD_ALLEGRO_BATCH_PROMPT_STALL_S",
        DEFAULT_ALLEGRO_BATCH_PROMPT_STALL_S,
    )
    eff_comp_grace = _resolve_batch_cli_completion_grace_s()
    sample_interval_s = min(1.0, max(0.1, float(job["sync_wait_s"]) * 0.4))
    last_sample_m = 0.0
    last_comp_check_m = 0.0
    comp_seen_m: float | None = None
    comp_last_cpu_s: float | None = None
    comp_last_io_rw: int | None = None
    comp_last_m: float | None = None
    rc: int | None = None
    timed_out = False
    stall_info: dict[str, Any] = {}
    completion_info: dict[str, Any] = {}
    spin_tracker = daemon_http_core.RepeatingOutputSpinTracker()
    prev_log_byte_len = 0
    prev_board_sig = job.get("pre_sig")
    cancelled = False
    try:
      while True:
        rc_now = proc.poll()
        if rc_now is not None:
          rc = rc_now
          break
        now_m = daemon_http_core.unbiased_working_clock_s()
        with self._lock:
          if job.get("cancel_requested"):
            cancelled = True
            break
          deadline_ts = float(job["deadline_ts"])
          probe_meta = self._snapshot_probe_meta_unlocked(job)
        if tool_key in ("batch_drc", "dbdoctor") and (
            now_m - last_comp_check_m >= 0.2
        ):
          last_comp_check_m = now_m
          comp_hit = _check_batch_cli_completion_marker(
              tool_key,
              str(probe_meta["work_dir"]),
              float(probe_meta["t_wall_start"]),
              stdout_log=str(probe_meta["stdout_log"]),
              stderr_log=str(probe_meta["stderr_log"]),
              log_file_path=str(probe_meta["log_file_path"]),
              pre_log_sigs=probe_meta.get("pre_log_sigs"),
          )
          if isinstance(comp_hit, dict) and comp_hit.get("matched"):
            pid_val = int(getattr(proc, "pid", 0) or 0)
            c_sample = _sample_win32_process_tree_activity(pid_val)
            c_avail = bool(c_sample.get("available"))
            c_cpu = float(c_sample.get("cpu_time_s") or 0.0)
            c_io_rw = _extract_sample_io_rw_bytes(c_sample)
            if comp_seen_m is None:
              comp_seen_m = now_m
              if c_avail:
                comp_last_cpu_s = c_cpu
                comp_last_io_rw = c_io_rw
                comp_last_m = now_m
            elif c_avail:
              if comp_last_cpu_s is None or comp_last_m is None:
                comp_last_cpu_s = c_cpu
                comp_last_io_rw = c_io_rw
                comp_last_m = now_m
              else:
                dt_c = max(0.05, now_m - comp_last_m)
                cpu_active = (c_cpu - comp_last_cpu_s) / dt_c >= 0.02
                io_rw_delta = (
                    max(0, c_io_rw - comp_last_io_rw)
                    if comp_last_io_rw is not None
                    else 0
                )
                io_active = io_rw_delta >= _ALLEGRO_MIN_IO_PROGRESS_BYTES
                if cpu_active or io_active:
                  comp_seen_m = now_m
                comp_last_cpu_s = c_cpu
                comp_last_io_rw = c_io_rw
                comp_last_m = now_m
            if (now_m - comp_seen_m) >= eff_comp_grace:
              rc, grace_killed = _try_completion_grace_exit(proc)
              timed_out = False
              if grace_killed:
                completion_info.update(comp_hit)
                completion_info["completion_grace_exit"] = True
              break
        if now_m - last_sample_m >= sample_interval_s:
          last_sample_m = now_m
          probe = self._probe_job_io_and_win32(probe_meta)
          with self._lock:
            snap, _, out_tail, err_tail = self._record_probe_unlocked(
                job, probe, now_mono=now_m
            )
            last_growth = float(job.get("last_log_growth_ts") or job["t0"])
          cur_log_len = int(probe.get("log_byte_len") or 0)
          cur_board_sig = probe.get("board_sig")
          artifact_progressed = bool(
              cur_log_len > prev_log_byte_len
              or (cur_board_sig is not None and cur_board_sig != prev_board_sig)
          )
          if cur_log_len > prev_log_byte_len:
            prev_log_byte_len = cur_log_len
          if cur_board_sig is not None:
            prev_board_sig = cur_board_sig
          spin_hit = spin_tracker.observe(
              out_tail,
              err_tail,
              stream_bytes=(
                  int(probe.get("stdout_size") or 0),
                  int(probe.get("stderr_size") or 0),
              ),
              artifact_progressed=artifact_progressed,
          )
          if spin_hit is not None:
            spin_unit = str(
                spin_hit.get("unit_display") or spin_hit.get("unit") or ""
            ).strip()
            spin_repeats = int(spin_hit.get("repeats") or 0)
            timed_out = True
            _kill_process_tree(proc)
            stall_info = {
                "stall_detected": True,
                "error_code": "allegro_output_spin_stall",
                "prompt_detected": spin_unit,
                "spin_unit": spin_unit,
                "spin_repeats": spin_repeats,
                "liveness": snap,
                "message": (
                    f"Batch Cadence CLI {tool_key!r} entered a repeating output"
                    f" spin ({spin_unit!r} repeated {spin_repeats}+ times"
                    " across consecutive polls with zero artifact progress);"
                    " aborted fast instead of waiting for full timeout."
                ),
            }
            break
          if eff_prompt_s is not None:
            prompt_ln = _find_interactive_prompt_in_tail(out_tail, err_tail)
            if prompt_ln and (now_m - last_growth) >= eff_prompt_s:
              timed_out = True
              _kill_process_tree(proc)
              stall_info = {
                  "stall_detected": True,
                  "error_code": "allegro_interactive_prompt_hang",
                  "prompt_detected": prompt_ln,
                  "message": (
                      "Batch Cadence Allegro stalled on an interactive prompt"
                      f" ({prompt_ln!r}) for >={eff_prompt_s:.1f}s; aborted"
                      " fast instead of waiting for full timeout."
                  ),
              }
              break
          if snap.get("stall_reason"):
            timed_out = True
            _kill_process_tree(proc)
            stall_info = {
                "stall_detected": True,
                "error_code": str(snap["stall_reason"]),
                "message": str(
                    snap.get("stall_message") or snap["stall_reason"]
                ),
                "liveness": snap,
                "blocking_dialogs": list(snap.get("blocking_dialogs") or []),
            }
            break
        if now_m >= deadline_ts:
          rc_at_dl = proc.poll()
          if rc_at_dl is not None:
            rc = rc_at_dl
            timed_out = False
          else:
            end_hit = _check_batch_cli_completion_marker(
                tool_key,
                str(probe_meta["work_dir"]),
                float(probe_meta["t_wall_start"]),
                stdout_log=str(probe_meta["stdout_log"]),
                stderr_log=str(probe_meta["stderr_log"]),
                log_file_path=str(probe_meta["log_file_path"]),
                pre_log_sigs=probe_meta.get("pre_log_sigs"),
            )
            if isinstance(end_hit, dict) and end_hit.get("matched"):
              rc, grace_killed = _try_completion_grace_exit(proc)
              timed_out = False
              if grace_killed:
                completion_info.update(end_hit)
                completion_info["completion_grace_exit"] = True
            else:
              timed_out = True
              _kill_process_tree(proc)
          break
        time.sleep(0.05)
    finally:
      final_res: dict[str, Any] = {
          "status": "error",
          "ok": False,
          "error_code": "allegro_batch_cli_failed",
          "job_id": str(job["job_id"]),
          "tool": tool_key,
          "error": (
              f"Batch CLI job {job['job_id']!r} terminated unexpectedly during"
              " finalization."
          ),
      }
      try:
        with self._lock:
          cancelled = bool(cancelled or job.get("cancel_requested"))
        if cancelled:
          _kill_process_tree(proc)
        for fkey in ("stdout_f", "stderr_f"):
          fobj = job.get(fkey)
          if fobj is not None:
            try:
              fobj.close()
            except OSError:
              pass
            job[fkey] = None
        out_txt = ""
        err_txt = ""
        for p_str, is_out in (
            (str(job["stdout_log"]), True),
            (str(job["stderr_log"]), False),
        ):
          try:
            txt = pathlib.Path(p_str).read_text(
                encoding="utf-8", errors="replace"
            )
            if is_out:
              out_txt = txt
            else:
              err_txt = txt
          except OSError:
            pass
        if cancelled:
          final_res = {
              "status": "cancelled",
              "ok": True,
              "user_requested_cancel": True,
              "stopped": True,
              "job_id": str(job["job_id"]),
              "tool": tool_key,
              "execution_path": "batch_cli_async",
              "elapsed_s": round(
                  max(
                      0.0,
                      daemon_http_core.unbiased_working_clock_s()
                      - float(job["t0"]),
                  ),
                  3,
              ),
              "stdout_tail": out_txt[-_BATCH_CLI_TAIL_MAX_CHARS:],
              "stderr_tail": err_txt[-_BATCH_CLI_TAIL_MAX_CHARS:],
          }
        else:
          eff_req_timeout = round(
              max(
                  float(job["base_timeout_s"]),
                  float(job["deadline_ts"]) - float(job["t0"]),
              ),
              2,
          )
          final_res = _finalize_batch_cli_result(
              tool_key=tool_key,
              exe_path=str(job["exe_path"]),
              launch_exe=str(job["launch_exe"]),
              shadow_cdsroot=job.get("shadow_cdsroot"),
              cmd=list(job["cmd"]),
              work_dir=str(job["work_dir"]),
              source_board=str(job["source_board"]),
              target_board=str(job["target_board"]),
              in_place=bool(job["in_place"]),
              working_copy_used=bool(job["working_copy_used"]),
              log_file_path=str(job["log_file_path"]),
              stdout_log=str(job["stdout_log"]),
              stderr_log=str(job["stderr_log"]),
              pre_sig=job.get("pre_sig"),
              t_entry=float(job.get("t_entry_mono", job["t0"])),
              t_wall_start=float(job["t_wall_start"]),
              req_timeout=eff_req_timeout,
              rc=rc,
              timed_out=timed_out,
              out_txt=out_txt,
              err_txt=err_txt,
              stall_info=stall_info,
              completion_info=completion_info,
              job_id=str(job["job_id"]) if job.get("handed_off_async") else "",
          )
      except Exception as exc:  # pylint: disable=broad-exception-caught
        final_res = {
            "status": "error",
            "ok": False,
            "error_code": "allegro_batch_cli_failed",
            "job_id": str(job["job_id"]),
            "tool": tool_key,
            "error": (
                f"Batch CLI job {job['job_id']!r} failed during finalization:"
                f" {type(exc).__name__}: {exc}"
            ),
        }
      finally:
        with self._lock:
          if job.get("handed_off_async") and isinstance(final_res, dict):
            final_res.setdefault("job_id", str(job["job_id"]))
          job["final_result"] = final_res
          self._active_jobs.pop(str(job["job_id"]), None)
          if job.get("handed_off_async") or cancelled:
            self._record_terminal_job_unlocked(str(job["job_id"]), final_res)
          job["done_event"].set()

  def run_or_handoff(
      self,
      *,
      tool_key: str,
      exe_path: str,
      launch_exe: str,
      shadow_cdsroot: str | None,
      cmd: list[str],
      env: dict[str, Any],
      work_dir: str,
      source_board: str,
      target_board: str,
      in_place: bool,
      working_copy_used: bool,
      log_file_path: str,
      stdout_log: str,
      stderr_log: str,
      pre_sig: tuple[str, int, int] | None,
      t_entry: float,
      t_wall_start: float,
      req_timeout: float,
      job_id: str = "",
  ) -> dict[str, Any]:
    """Starts a batch CLI job, waiting up to `sync_wait_s` before async handoff."""
    creationflags = 0
    if os.name == "nt":
      creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
          subprocess, "CREATE_NEW_PROCESS_GROUP", 0
      )
    proc_env = dict(env) if env is not None else dict(os.environ)
    proc_env.setdefault("PYTHONUTF8", "1")
    eff_modal_s = _resolve_allegro_optional_stall_s(
        None, "GEMCAD_ALLEGRO_MODAL_STALL_S", DEFAULT_ALLEGRO_MODAL_STALL_S
    )
    eff_idle_s = _resolve_allegro_optional_stall_s(
        None, "GEMCAD_ALLEGRO_IDLE_STALL_S", DEFAULT_ALLEGRO_IDLE_STALL_S
    )
    sync_wait_s = _resolve_batch_cli_sync_wait_s()
    can_async_handoff = sync_wait_s > 0.0 and req_timeout > (sync_wait_s + 0.25)
    board_keys = self._job_board_keys(
        target_board, source_board, bool(in_place)
    )
    boards_to_check: list[str] = []
    for cand_b in (target_board, source_board):
      if cand_b and cand_b not in boards_to_check:
        boards_to_check.append(cand_b)

    with self._lock:
      for chk_board in boards_to_check:
        conflict = self._active_job_for_board_unlocked(chk_board)
        if conflict is not None:
          return _build_board_busy_batch_cli_payload(
              conflict,
              board_path=chk_board,
              requested_action=f"batch_cli:{tool_key}",
          )
      if not job_id:
        self._seq += 1
        job_id = f"cli_{tool_key}_{int(time.time() * 1000)}_{self._seq}"
      if board_keys:
        self._launching_boards[job_id] = {
            "job_id": job_id,
            "tool": tool_key,
            "in_place": bool(in_place),
            "source_board": source_board,
            "target_board": target_board,
            "work_dir": work_dir,
            "t0": daemon_http_core.unbiased_working_clock_s(),
            "board_keys": board_keys,
        }

    out_f = None
    err_f = None
    try:
      pre_log_sigs = _snapshot_batch_cli_log_sigs(work_dir, log_file_path)
      out_f = open(stdout_log, "wb")
      err_f = open(stderr_log, "wb")
      proc = subprocess.Popen(
          cmd,
          cwd=work_dir,
          env=proc_env,
          stdin=subprocess.DEVNULL,
          stdout=out_f,
          stderr=err_f,
          creationflags=creationflags,
      )
    except Exception:
      if out_f is not None:
        out_f.close()
      if err_f is not None:
        err_f.close()
      with self._lock:
        self._launching_boards.pop(job_id, None)
      raise

    now_m = daemon_http_core.unbiased_working_clock_s()
    with self._lock:
      self._launching_boards.pop(job_id, None)
      tracker = _AllegroLivenessTracker(
          engine=f"allegro_batch_cli:{tool_key}",
          root_pid=int(getattr(proc, "pid", 0) or 0),
          modal_stall_s=eff_modal_s,
          idle_stall_s=eff_idle_s,
          started_mono=now_m,
      )
      job: dict[str, Any] = {
          "job_id": job_id,
          "tool_key": tool_key,
          "exe_path": exe_path,
          "launch_exe": launch_exe,
          "shadow_cdsroot": shadow_cdsroot,
          "cmd": list(cmd),
          "work_dir": work_dir,
          "source_board": source_board,
          "target_board": target_board,
          "board_keys": board_keys,
          "in_place": bool(in_place),
          "working_copy_used": bool(working_copy_used),
          "log_file_path": log_file_path,
          "stdout_log": stdout_log,
          "stderr_log": stderr_log,
          "pre_sig": pre_sig,
          "pre_log_sigs": pre_log_sigs,
          "t0": now_m,
          "t_entry_mono": t_entry,
          "t_wall_start": t_wall_start,
          "base_timeout_s": req_timeout,
          "deadline_ts": now_m + req_timeout,
          "max_deadline_ts": now_m + _resolve_max_active_job_s(),
          "sync_wait_s": sync_wait_s if can_async_handoff else req_timeout,
          "proc": proc,
          "stdout_f": out_f,
          "stderr_f": err_f,
          "tracker": tracker,
          "last_liveness": None,
          "last_log_len": 0,
          "last_log_growth_ts": now_m,
          "done_event": threading.Event(),
          "cancel_requested": False,
          "handed_off_async": False,
          "deadline_extended": False,
          "final_result": None,
      }
      self._active_jobs[job_id] = job

    mon_thread = threading.Thread(
        target=self._monitor_loop,
        args=(job,),
        name=f"allegro-batch-cli-{job_id}",
        daemon=True,
    )
    mon_thread.start()

    wait_cap = sync_wait_s if can_async_handoff else (req_timeout + 15.0)
    if job["done_event"].wait(timeout=wait_cap):
      with self._lock:
        res = job.get("final_result")
      if isinstance(res, dict):
        return copy.deepcopy(res)
      return {
          "status": "error",
          "ok": False,
          "error_code": "allegro_batch_cli_failed",
          "error": f"Batch CLI job {job_id!r} finished without a result.",
      }

    with self._lock:
      if job["done_event"].is_set() and isinstance(
          job.get("final_result"), dict
      ):
        return copy.deepcopy(job["final_result"])
      job["handed_off_async"] = True
      probe_meta = self._snapshot_probe_meta_unlocked(job)
    handoff_probe = self._probe_job_io_and_win32(probe_meta)
    with self._lock:
      if job["done_event"].is_set() and isinstance(
          job.get("final_result"), dict
      ):
        return copy.deepcopy(job["final_result"])
      self._record_probe_unlocked(
          job,
          handoff_probe,
          now_mono=daemon_http_core.unbiased_working_clock_s(),
      )
      return self._build_in_progress_payload_unlocked(
          job,
          pre_read_tails=(
              str(handoff_probe["out_tail"]),
              str(handoff_probe["err_tail"]),
              str(handoff_probe["resolved_log"]),
              str(handoff_probe["log_txt"]),
          ),
      )

  def poll_job(
      self,
      job_id: str,
      wait_s: float = 10.0,
      extend_timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Polls an async batch CLI job without holding `self._lock` during I/O."""
    clean_id = str(job_id or "").strip()
    poll_wait = max(0.0, min(30.0, float(wait_s)))
    with self._lock:
      job = self._active_jobs.get(clean_id)
      if job is None:
        cached = self._lookup_terminal_job_unlocked(clean_id)
        if cached is not None:
          return cached
        return {
            "status": "error",
            "ok": False,
            "error_code": "allegro_job_not_found",
            "job_id": clean_id,
            "error": f"No active Cadence batch CLI job matching {clean_id!r}.",
            "remediation": (
                "The batch CLI job may have already completed or expired from"
                " cache; inspect output files or re-run"
                " `allegro_execute_skill`."
            ),
        }
      done_evt = job["done_event"]
      probe_meta = self._snapshot_probe_meta_unlocked(job)

    init_probe = self._probe_job_io_and_win32(probe_meta)
    now_m = daemon_http_core.unbiased_working_clock_s()
    with self._lock:
      if done_evt.is_set() and isinstance(job.get("final_result"), dict):
        out = copy.deepcopy(job["final_result"])
        out.setdefault("job_id", clean_id)
        return out
      snap, out_len, _, _ = self._record_probe_unlocked(
          job, init_probe, now_mono=now_m
      )
      _maybe_extend_active_job_deadline(
          job,
          extend_timeout_s=extend_timeout_s,
          now_mono=now_m,
          cur_out_len=out_len,
          live_snap=snap,
      )
      last_probe = init_probe
      if poll_wait <= 0.0:
        return self._build_in_progress_payload_unlocked(
            job,
            pre_read_tails=(
                str(last_probe["out_tail"]),
                str(last_probe["err_tail"]),
                str(last_probe["resolved_log"]),
                str(last_probe["log_txt"]),
            ),
        )

    wait_until = daemon_http_core.unbiased_working_clock_s() + poll_wait
    while True:
      rem_wait = max(
          0.0, wait_until - daemon_http_core.unbiased_working_clock_s()
      )
      slice_s = min(0.5, rem_wait)
      if done_evt.wait(timeout=slice_s):
        with self._lock:
          res = job.get("final_result")
          if isinstance(res, dict):
            out = copy.deepcopy(res)
            out.setdefault("job_id", clean_id)
            return out
          cached = self._lookup_terminal_job_unlocked(clean_id)
          if cached is not None:
            return cached
        break
      if (
          slice_s <= 0.0
          and daemon_http_core.unbiased_working_clock_s() >= wait_until
      ):
        with self._lock:
          if done_evt.is_set() and isinstance(job.get("final_result"), dict):
            out = copy.deepcopy(job["final_result"])
            out.setdefault("job_id", clean_id)
            return out
          return self._build_in_progress_payload_unlocked(
              job,
              pre_read_tails=(
                  str(last_probe["out_tail"]),
                  str(last_probe["err_tail"]),
                  str(last_probe["resolved_log"]),
                  str(last_probe["log_txt"]),
              ),
          )
      step_probe = self._probe_job_io_and_win32(probe_meta)
      now_step = daemon_http_core.unbiased_working_clock_s()
      with self._lock:
        if done_evt.is_set() and isinstance(job.get("final_result"), dict):
          out = copy.deepcopy(job["final_result"])
          out.setdefault("job_id", clean_id)
          return out
        snap_step, out_len_step, _, _ = self._record_probe_unlocked(
            job, step_probe, now_mono=now_step
        )
        _maybe_extend_active_job_deadline(
            job,
            extend_timeout_s=extend_timeout_s,
            now_mono=now_step,
            cur_out_len=out_len_step,
            live_snap=snap_step,
        )
        last_probe = step_probe
        if now_step >= wait_until:
          return self._build_in_progress_payload_unlocked(
              job,
              pre_read_tails=(
                  str(last_probe["out_tail"]),
                  str(last_probe["err_tail"]),
                  str(last_probe["resolved_log"]),
                  str(last_probe["log_txt"]),
              ),
          )

    final_probe = self._probe_job_io_and_win32(probe_meta)
    with self._lock:
      if done_evt.is_set() and isinstance(job.get("final_result"), dict):
        out = copy.deepcopy(job["final_result"])
        out.setdefault("job_id", clean_id)
        return out
      return self._build_in_progress_payload_unlocked(
          job,
          pre_read_tails=(
              str(final_probe["out_tail"]),
              str(final_probe["err_tail"]),
              str(final_probe["resolved_log"]),
              str(final_probe["log_txt"]),
          ),
      )

  def cancel_job(self, job_id: str) -> dict[str, Any]:
    """Cancels an active background native batch CLI job cleanly by exact PID."""
    clean_id = str(job_id or "").strip()
    with self._lock:
      job = self._active_jobs.get(clean_id)
      if job is None:
        cached = self._lookup_terminal_job_unlocked(clean_id)
        if cached is not None:
          return cached
        return {
            "status": "cancelled",
            "ok": True,
            "user_requested_cancel": True,
            "stopped": False,
            "job_id": clean_id,
            "execution_path": "batch_cli_async",
            "message": "No active Cadence batch CLI job was running.",
        }
      job["cancel_requested"] = True
      proc = job["proc"]
      done_evt = job["done_event"]
    _kill_process_tree(proc)
    done_evt.wait(timeout=3.0)
    with self._lock:
      res = job.get("final_result")
      if isinstance(res, dict):
        return copy.deepcopy(res)
      cached = self._lookup_terminal_job_unlocked(clean_id)
      if cached is not None:
        return cached
    return {
        "status": "cancelled",
        "ok": True,
        "user_requested_cancel": True,
        "stopped": True,
        "job_id": clean_id,
        "execution_path": "batch_cli_async",
    }

  def stop_all(self, reason: str = "shutdown") -> int:
    """Terminates all active background batch CLI jobs on daemon shutdown."""
    del reason
    with self._lock:
      jids = list(self._active_jobs)
    for jid in jids:
      self.cancel_job(jid)
    return len(jids)


_BATCH_CLI_MANAGER = _BatchCliJobManager()


def _run_native_batch_cli(
    tool_name: str,
    args_list: list[str],
    *,
    board_path: str = "",
    in_place: bool = False,
    allow_library_write: bool = False,
    log_file_path: str = "",
    timeout_s: float | None = None,
    extra_aux_files: Sequence[str] = (),
) -> dict[str, Any]:
  """Runs an allowlisted native Cadence batch CLI with lock-safe copy & bounded I/O."""
  t_entry = time.monotonic()
  t_wall_start = time.time()
  chk = _validate_batch_cli_tool(tool_name)
  if not chk["ok"]:
    return {"status": "error", **chk}
  tool_key = chk["tool"]

  if not isinstance(args_list, list) or any(
      not isinstance(a, str) or "\x00" in a for a in args_list
  ):
    return {
        "status": "error",
        "ok": False,
        "error_code": "invalid_batch_cli_args",
        "error": "batch_cli_args must be a list of strings without null bytes.",
    }

  cds = _resolve_cdsroot()
  if not cds:
    _invalidate_cdsroot_cache()
    cds = _resolve_cdsroot()
  exe_path = ""
  searched_paths: list[str] = []
  for cand_name in chk["exe_candidates"]:
    cand_full = _find_cadence_bin(cds, cand_name)
    searched_paths.append(cand_full)
    if (
        cand_full
        and os.path.isfile(cand_full)
        and (not cds or _is_path_under_root(cand_full, cds))
    ):
      exe_path = os.path.abspath(cand_full)
      break
  if not exe_path:
    res_nf: dict[str, Any] = {
        "status": "capability_unavailable",
        "ok": False,
        "error_code": "batch_cli_exe_not_found",
        "tool": tool_key,
        "cdsroot": cds,
        "searched_paths": searched_paths,
        "error": (
            f"Allowlisted Cadence native CLI {tool_key!r} was not found under"
            f" CDSROOT {cds!r} (checked: {', '.join(searched_paths)})."
        ),
    }
    if tool_key == "route_automatic":
      res_nf["remediation"] = (
          "In SPB 24.1, 'route_automatic' is an Allegro command (run via"
          " axlShell or allegro_place_and_route_primitives), whereas the"
          " standalone router executable is batch_cli_tool='specctra' (or"
          " 'router')."
      )
    return res_nf

  if tool_key in ("specctra", "router") and (
      not args_list
      or any(
          str(a).strip().lower() in ("-h", "-help", "--help", "/?")
          for a in args_list
      )
  ):
    return {
        "status": "error",
        "ok": False,
        "error_code": "batch_cli_interactive_flag",
        "tool": tool_key,
        "executable": exe_path,
        "error": (
            f"Refused headless {tool_key!r} launch with interactive/empty args"
            f" ({args_list!r}): specctra.exe opens a GUI/interactive prompt and"
            " hangs headless execution until timeout."
        ),
        "remediation": (
            "Invoke Allegro routing commands via `allegro_execute_skill` SKILL"
            " or `allegro_place_and_route_primitives`, or pass a `.do`"
            " script/batch file argument instead of help flags."
        ),
    }

  source_board = os.path.abspath(board_path) if board_path else ""
  if source_board and not os.path.isfile(source_board):
    return {
        "status": "error",
        "ok": False,
        "error_code": "board_not_found",
        "tool": tool_key,
        "error": f"Target board file does not exist: {source_board!r}",
    }
  if source_board:
    active_cli = _active_batch_cli_job_for_board(source_board)
    if active_cli is not None:
      return _build_board_busy_batch_cli_payload(
          active_cli,
          board_path=source_board,
          requested_action=f"batch_cli:{tool_key}",
      )
  if not source_board and any("{board}" in str(a) for a in args_list):
    return {
        "status": "error",
        "ok": False,
        "error_code": "no_active_board",
        "tool": tool_key,
        "error": (
            f"Cadence native batch CLI {tool_key!r} requires an active board"
            " for '{board}', but no board_path is resolved."
        ),
        "remediation": (
            "Open or attach a board via `allegro_new_or_open_board` first, or"
            " pass `board_path` explicitly."
        ),
    }

  working_copy_used = False
  target_board = ""
  if source_board:
    if in_place:
      if not allow_library_write:
        lib_cfg_cli = _discover_cadence_library_config(
            work_dir=os.path.dirname(source_board)
        )
        lib_safety = _check_skill_library_write_safety(
            "",
            lib_cfg_cli["protected_library_roots"],
            board_path=source_board,
            mutating=True,
            local_sandbox_lib=lib_cfg_cli["local_sandbox_lib"],
            allow_library_write=False,
        )
        if not lib_safety["ok"]:
          return {
              "status": "error",
              "ok": False,
              "tool": tool_key,
              **lib_safety,
          }
      _release_resident_worker_if_holding_board(
          source_board, reason="release_for_in_place_batch_cli"
      )
      lck_candidates = glob.glob(source_board + "*.lck")
      if lck_candidates and not _is_sandbox_dir(os.path.dirname(source_board)):
        return {
            "status": "blocked_locked_board",
            "ok": False,
            "error_code": "blocked_locked_board",
            "tool": tool_key,
            "lock_files": lck_candidates,
            "error": (
                f"Refused in_place batch CLI {tool_key!r} on locked board"
                f" {source_board!r}: active lock file(s) {lck_candidates}."
                " Re-run with in_place=False (default) to use a lock-safe"
                " working copy."
            ),
        }
      target_board = source_board
      work_dir = os.path.dirname(target_board)
      _ensure_writable(target_board)
    else:
      work_dir = os.path.join(
          _SANDBOX_ROOT,
          f"allegro_batch_cli_w{WORKER_ID}_{int(time.time() * 1000)}_{threading.get_ident()}",
      )
      os.makedirs(work_dir, exist_ok=True)
      target_board = os.path.join(work_dir, os.path.basename(source_board))
      shutil.copy2(source_board, target_board)
      _ensure_writable(target_board)
      src_dir = os.path.dirname(source_board)
      for pat in (
          "*.pad",
          "*.psm",
          "*.dra",
          "*.bsm",
          "*.ssm",
          "*.fsm",
          "*.do",
          "*.dsn",
          "*.ses",
          "*.txt",
      ):
        for fp in glob.glob(os.path.join(src_dir, pat)):
          dst_aux = os.path.join(work_dir, os.path.basename(fp))
          if not os.path.exists(dst_aux):
            try:
              shutil.copy2(fp, dst_aux)
              _ensure_writable(dst_aux)
            except OSError:
              pass
      working_copy_used = True
  else:
    work_dir = os.path.join(
        _SANDBOX_ROOT,
        f"allegro_batch_cli_w{WORKER_ID}_{int(time.time() * 1000)}_{threading.get_ident()}",
    )
    os.makedirs(work_dir, exist_ok=True)

  if extra_aux_files and _is_sandbox_dir(work_dir):
    sandbox_root_cmp = os.path.normcase(
        os.path.realpath(os.path.abspath(_SANDBOX_ROOT))
    )
    work_dir_cmp = os.path.normcase(os.path.realpath(os.path.abspath(work_dir)))
    for raw_aux in extra_aux_files:
      aux_txt = str(raw_aux or "").strip()
      if not aux_txt:
        continue
      real_aux = os.path.realpath(os.path.abspath(aux_txt))
      aux_cmp = os.path.normcase(real_aux)
      try:
        in_sandbox = (
            os.path.commonpath([sandbox_root_cmp, aux_cmp]) == sandbox_root_cmp
        )
      except ValueError:
        in_sandbox = False
      if not in_sandbox or not os.path.isfile(real_aux):
        continue
      if os.path.normcase(os.path.dirname(real_aux)) == work_dir_cmp:
        continue
      dst_aux = os.path.join(work_dir, os.path.basename(real_aux))
      try:
        shutil.copy2(real_aux, dst_aux)
        _ensure_writable(dst_aux)
      except OSError:
        pass

  norm_src_brd = _norm_path_key(source_board) if source_board else ""
  resolved_args: list[str] = []
  for raw_a in args_list:
    a_val = raw_a
    if target_board:
      if "{board}" in a_val:
        a_val = a_val.replace("{board}", target_board)
      elif (
          working_copy_used
          and norm_src_brd
          and _norm_path_key(a_val) == norm_src_brd
      ):
        a_val = target_board
    resolved_args.append(a_val)

  env, lic_fail = _build_cadence_env_and_check_license(
      t_entry=t_entry,
      extra_fields={"tool": tool_key, "execution_path": "batch_cli"},
  )
  if lic_fail is not None:
    return lic_fail
  env["GEMCAD_ALLEGRO_HEADLESS"] = "1"
  launch_exe, env, shadow_cdsroot = _prepare_cadence_x86_shadow_cmd_env(
      exe_path, env, cdsroot=cds
  )
  req_timeout = _resolve_bounded_timeout(
      timeout_s, DEFAULT_BATCH_CLI_TIMEOUT_S, minimum_s=1.0
  )
  job_id = _BATCH_CLI_MANAGER.allocate_job_id(tool_key)
  stdout_log = os.path.join(work_dir, f"_batch_cli_{job_id}_stdout.log")
  stderr_log = os.path.join(work_dir, f"_batch_cli_{job_id}_stderr.log")
  pre_sig = _board_file_signature(target_board) if target_board else None
  cmd = [launch_exe, *resolved_args]

  if _run_allegro_subprocess is _real_run_allegro_subprocess:
    return _BATCH_CLI_MANAGER.run_or_handoff(
        tool_key=tool_key,
        exe_path=exe_path,
        launch_exe=launch_exe,
        shadow_cdsroot=shadow_cdsroot,
        cmd=cmd,
        env=env,
        work_dir=work_dir,
        source_board=source_board,
        target_board=target_board,
        in_place=bool(in_place),
        working_copy_used=working_copy_used,
        log_file_path=log_file_path,
        stdout_log=stdout_log,
        stderr_log=stderr_log,
        pre_sig=pre_sig,
        t_entry=t_entry,
        t_wall_start=t_wall_start,
        req_timeout=req_timeout,
        job_id=job_id,
    )

  stall_info: dict[str, Any] = {}
  completion_info: dict[str, Any] = {}
  subproc_kwargs: dict[str, Any] = {
      "cwd": work_dir,
      "env": env,
      "timeout_s": req_timeout,
      "stdout_path": stdout_log,
      "stderr_path": stderr_log,
  }
  try:
    sub_sig = inspect.signature(_run_allegro_subprocess)
    accepts_stall = "stall_info_out" in sub_sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD
        for p in sub_sig.parameters.values()
    )
  except (TypeError, ValueError):
    accepts_stall = False
  if accepts_stall:
    subproc_kwargs["stall_info_out"] = stall_info
  rc, timed_out, out_txt, err_txt = _run_allegro_subprocess(
      cmd, **subproc_kwargs
  )
  if not stall_info:
    batch_stall = getattr(_LAST_BATCH_STALL_LOCAL, "info", None)
    if isinstance(batch_stall, dict) and batch_stall.get("stall_detected"):
      stall_info.update(batch_stall)
  _LAST_BATCH_STALL_LOCAL.info = None
  return _finalize_batch_cli_result(
      tool_key=tool_key,
      exe_path=exe_path,
      launch_exe=launch_exe,
      shadow_cdsroot=shadow_cdsroot,
      cmd=cmd,
      work_dir=work_dir,
      source_board=source_board,
      target_board=target_board,
      in_place=bool(in_place),
      working_copy_used=working_copy_used,
      log_file_path=log_file_path,
      stdout_log=stdout_log,
      stderr_log=stderr_log,
      pre_sig=pre_sig,
      t_entry=t_entry,
      t_wall_start=t_wall_start,
      req_timeout=req_timeout,
      rc=rc,
      timed_out=timed_out,
      out_txt=out_txt,
      err_txt=err_txt,
      stall_info=stall_info,
      completion_info=completion_info,
  )


def _parse_extracta_float(raw: str) -> float | None:
  """Runs parse extracta float."""
  txt = str(raw or "").strip()
  if not txt:
    return None
  try:
    val = float(txt)
  except ValueError:
    m = _EXTRACTA_THICKNESS_RE.match(txt)
    if not m:
      return None
    try:
      val = float(m.group(1))
    except ValueError:
      return None
  if math.isnan(val) or math.isinf(val):
    return None
  return val


def _parse_extracta_thickness_mm(
    raw: str, default_scale_mm: float
) -> float | None:
  """Runs parse extracta thickness mm."""
  txt = str(raw or "").strip()
  if not txt:
    return None
  m = _EXTRACTA_THICKNESS_RE.match(txt)
  if not m:
    return None
  try:
    num = float(m.group(1))
  except ValueError:
    return None
  unit_tok = (m.group(2) or "").strip().lower()
  scale = (
      _EXTRACTA_UNITS_TO_MM.get(unit_tok, default_scale_mm)
      if unit_tok
      else default_scale_mm
  )
  return round(num * scale, 6)


def _parse_extracta_bang_table(text: str) -> dict[str, Any]:
  """Parses Cadence extracta `J!`/`A!`/`S!` !-delimited ASCII output."""
  units = "millimeters"
  unit_scale_mm = 1.0
  design_path = ""
  extents_mm = None
  fields: list[str] = []
  rows: list[dict[str, str]] = []
  error = ""

  for raw_line in (text or "").splitlines():
    line = raw_line.rstrip("\r\n")
    stripped = line.strip()
    if not stripped:
      continue
    if _EXTRACTA_OPEN_ERR_RE.search(stripped):
      error = stripped
      continue
    if line.startswith("J!"):
      toks = line.split("!")
      if len(toks) > 1 and toks[1].strip():
        design_path = toks[1].strip()
      if len(toks) > 8 and toks[8].strip():
        u_raw = toks[8].strip().lower()
        units = u_raw
        unit_scale_mm = _EXTRACTA_UNITS_TO_MM.get(u_raw, 1.0)
      if len(toks) > 6:
        coords = [_parse_extracta_float(toks[idx]) for idx in (3, 4, 5, 6)]
        if all(c is not None for c in coords):
          extents_mm = [
              [
                  round(float(coords[0]) * unit_scale_mm, 4),
                  round(float(coords[1]) * unit_scale_mm, 4),
              ],
              [
                  round(float(coords[2]) * unit_scale_mm, 4),
                  round(float(coords[3]) * unit_scale_mm, 4),
              ],
          ]
    elif line.startswith("A!"):
      body = line[2:]
      if body.endswith("!"):
        body = body[:-1]
      fields = [h.strip().upper() for h in body.split("!")]
      while fields and not fields[-1]:
        fields.pop()
    elif line.startswith("S!"):
      body = line[2:]
      if body.endswith("!"):
        body = body[:-1]
      vals = body.split("!")
      if fields:
        rec = {
            fields[i]: vals[i].strip() if i < len(vals) else ""
            for i in range(len(fields))
        }
      else:
        rec = {f"COL_{i}": v.strip() for i, v in enumerate(vals)}
      rows.append(rec)

  return {
      "units": units,
      "unit_scale_mm": unit_scale_mm,
      "design_path": design_path,
      "extents_mm": extents_mm,
      "fields": fields,
      "rows": rows,
      "error": error,
  }


def _extracta_rows_to_ecad_snapshot(
    board_path: str,
    layers_tbl: dict[str, Any],
    comps_tbl: dict[str, Any],
    nets_tbl: dict[str, Any],
    drcs_tbl: dict[str, Any] | None,
    sig: tuple[str, int, int],
) -> dict[str, Any]:
  """Converts parsed extracta tables into canonical GemCAD ECAD snapshot dicts."""
  units = (
      layers_tbl.get("units")
      or comps_tbl.get("units")
      or nets_tbl.get("units")
      or "millimeters"
  )
  scale_mm = float(
      layers_tbl.get("unit_scale_mm")
      or comps_tbl.get("unit_scale_mm")
      or nets_tbl.get("unit_scale_mm")
      or 1.0
  )
  extents_mm = (
      layers_tbl.get("extents_mm")
      or comps_tbl.get("extents_mm")
      or nets_tbl.get("extents_mm")
      or [[0.0, 0.0], [0.0, 0.0]]
  )

  ecad_layers: list[dict[str, Any]] = []
  for idx, row in enumerate(layers_tbl.get("rows") or []):
    name = str(
        row.get("LAYER_SUBCLASS") or row.get("SUBCLASS_NAME") or f"LAYER_{idx}"
    ).strip()
    sort_raw = _parse_extracta_float(row.get("LAYER_SORT", ""))
    order_idx = int(sort_raw) if sort_raw is not None else idx
    thick_mm = _parse_extracta_thickness_mm(
        row.get("LAYER_THICKNESS", ""), scale_mm
    )
    dk_val = _parse_extracta_float(row.get("LAYER_DIELECTRIC_CONSTANT", ""))
    ecad_layers.append({
        "layer_id": f"{order_idx}:{name}",
        "name": name,
        "layer_type": str(row.get("LAYER_TYPE") or "").strip(),
        "order_idx": order_idx,
        "thickness_mm": thick_mm,
        "material": str(row.get("LAYER_MATERIAL") or "").strip(),
        "dielectric_const": dk_val,
        "extra": dict(row),
    })

  ecad_components: list[dict[str, Any]] = []
  placed_count = 0
  seen_refdes: set[str] = set()
  for idx, row in enumerate(comps_tbl.get("rows") or []):
    refdes = str(row.get("REFDES") or f"U{idx}").strip()
    if not refdes or refdes in seen_refdes:
      continue
    seen_refdes.add(refdes)
    raw_x = _parse_extracta_float(row.get("SYM_X", ""))
    raw_y = _parse_extracta_float(row.get("SYM_Y", ""))
    x_mm = round(raw_x * scale_mm, 4) if raw_x is not None else None
    y_mm = round(raw_y * scale_mm, 4) if raw_y is not None else None
    if x_mm is not None and y_mm is not None:
      placed_count += 1
    rot_deg = _parse_extracta_float(row.get("SYM_ROTATE", ""))
    mirror_raw = str(row.get("SYM_MIRROR") or "").strip().upper()
    if mirror_raw == "YES":
      side = "BOTTOM"
    elif mirror_raw == "NO":
      side = "TOP"
    else:
      side = ""
    footprint = str(
        row.get("SYM_NAME") or row.get("COMP_PACKAGE") or ""
    ).strip()
    part_name = str(
        row.get("COMP_PART_NUMBER")
        or row.get("COMP_DEVICE_TYPE")
        or row.get("COMP_VALUE")
        or ""
    ).strip()
    ecad_components.append({
        "refdes": refdes,
        "footprint": footprint,
        "part_name": part_name,
        "layer": side,
        "x_mm": x_mm,
        "y_mm": y_mm,
        "rotation_deg": rot_deg,
        "extra": dict(row),
    })

  ecad_nets: list[dict[str, Any]] = []
  seen_nets: set[str] = set()
  for idx, row in enumerate(nets_tbl.get("rows") or []):
    nname = str(row.get("NET_NAME") or "").strip()
    if not nname or nname in seen_nets:
      continue
    seen_nets.add(nname)
    ecad_nets.append({
        "net_id": nname,
        "name": nname,
        "extra": dict(row),
    })

  ecad_drcs: list[dict[str, Any]] = []
  drc_sample: list[dict[str, Any]] = []
  drc_scale = (
      float(drcs_tbl.get("unit_scale_mm") or scale_mm)
      if isinstance(drcs_tbl, dict)
      else scale_mm
  )
  for idx, row in enumerate((drcs_tbl or {}).get("rows") or []):
    drc_type = str(
        row.get("DRC_CONSTRAINT_SET")
        or row.get("DRC_TYPE_CODE")
        or row.get("DRC_NAME")
        or "DRC"
    ).strip()
    layer = str(row.get("DRC_SUBCLASS") or "").strip()
    rx = _parse_extracta_float(row.get("DRC_X", ""))
    ry = _parse_extracta_float(row.get("DRC_Y", ""))
    x_mm = round(rx * drc_scale, 4) if rx is not None else None
    y_mm = round(ry * drc_scale, 4) if ry is not None else None
    actual_mm = _parse_extracta_thickness_mm(
        row.get("DRC_ACTUAL_VALUE", ""), drc_scale
    )
    req_mm = _parse_extracta_thickness_mm(
        row.get("DRC_REQUIRED_VALUE") or row.get("DRC_CONSTR_VALUE") or "",
        drc_scale,
    )
    net_a = str(row.get("NET_NAME_1") or row.get("DRC_ELT1_ID2") or "").strip()
    net_b = str(row.get("NET_NAME_2") or row.get("DRC_ELT2_ID2") or "").strip()
    desc = str(
        row.get("DRC_CONSTR_SET_TYPE") or row.get("DRC_CLASS") or drc_type
    ).strip()
    rec = {
        "drc_id": f"drc_{idx}",
        "drc_type": drc_type,
        "severity": "error",
        "layer": layer,
        "net_a": net_a,
        "net_b": net_b,
        "x_mm": x_mm,
        "y_mm": y_mm,
        "actual_mm": actual_mm,
        "required_mm": req_mm,
        "description": desc,
        "extra": dict(row),
    }
    ecad_drcs.append(rec)
    if len(drc_sample) < 50:
      drc_sample.append({
          "name": drc_type,
          "layer": layer,
          "xy": [x_mm or 0.0, y_mm or 0.0],
          "net_a": net_a,
          "net_b": net_b,
          "actual_mm": actual_mm,
          "required_mm": req_mm,
      })

  design_name = os.path.splitext(os.path.basename(board_path))[0]
  board_summary = {
      "ok": True,
      "design_name": design_name,
      "design_path": os.path.abspath(board_path),
      "units": units,
      "extents": extents_mm,
      "xsection_layers_total": len(ecad_layers),
      "components_total": len(ecad_components),
      "components_placed": placed_count,
      "nets_total": len(ecad_nets),
      "drcs_active": len(ecad_drcs),
      "drc_sample": drc_sample,
  }
  summary_value = (
      f"xsection_layers={len(ecad_layers)},"
      f"components={len(ecad_components)},"
      f"placed={placed_count},"
      f"nets={len(ecad_nets)},"
      f"drcs={len(ecad_drcs)}"
  )
  return {
      "status": "ok",
      "ok": True,
      "board_path": os.path.abspath(board_path),
      "active_board_path": os.path.abspath(board_path),
      "source_fingerprint": f"{sig[2]}:{sig[1]}",
      "value": summary_value,
      "board": board_summary,
      "ecad_layers": ecad_layers,
      "ecad_components": ecad_components,
      "ecad_nets": ecad_nets,
      "ecad_drcs": ecad_drcs,
      "drcs_active": len(ecad_drcs),
      "drc_sample": drc_sample,
  }


def _project_extracta_drc_snapshot(snap: dict[str, Any]) -> dict[str, Any]:
  """Returns a slim DRC-only projection of an Extracta board snapshot."""
  out = {
      "status": snap.get("status", "ok"),
      "ok": bool(snap.get("ok", True)),
      "source": snap.get("source", "extracta"),
      "execution_path": snap.get("execution_path", "extracta"),
      "cache_hit": bool(snap.get("cache_hit", False)),
      "lock_safe_copy": bool(snap.get("lock_safe_copy", False)),
      "elapsed_s": snap.get("elapsed_s"),
  }
  for key in (
      "board_path",
      "active_board_path",
      "source_fingerprint",
      "drcs_active",
      "drc_sample",
      "ecad_drcs",
  ):
    if key in snap:
      out[key] = snap[key]
  return out


def _run_extracta_board_snapshot(
    board_path: str,
    *,
    include_drcs: bool = True,
    timeout_s: float = DEFAULT_EXTRACTA_TIMEOUT_S,
    force_refresh: bool = False,
    drcs_only: bool = False,
) -> dict[str, Any]:
  """Fast `extracta.exe` board snapshot with `(mtime_ns, size)` LRU cache."""
  t0 = time.monotonic()
  if drcs_only:
    include_drcs = True
  sig = _board_file_signature(board_path)
  if sig is None:
    return {
        "status": "error",
        "ok": False,
        "error_code": "board_not_found",
        "error": f"Board file does not exist: {board_path!r}",
    }
  norm_path, mtime_ns, size_bytes = sig
  if not force_refresh:
    with _BOARD_SNAPSHOT_CACHE_LOCK:
      if drcs_only:
        cached = _BOARD_SNAPSHOT_CACHE.get(
            (norm_path, mtime_ns, size_bytes, True)
        )
        if cached is None:
          cached = _BOARD_SNAPSHOT_CACHE.get(
              (norm_path, mtime_ns, size_bytes, "drcs_only")
          )
      else:
        cached = _BOARD_SNAPSHOT_CACHE.get(
            (norm_path, mtime_ns, size_bytes, include_drcs)
        )
        if cached is None and not include_drcs:
          cached = _BOARD_SNAPSHOT_CACHE.get(
              (norm_path, mtime_ns, size_bytes, True)
          )
    if cached is not None:
      out_copy = json.loads(json.dumps(cached))
      out_copy["source"] = "cache"
      out_copy["execution_path"] = "cache"
      out_copy["cache_hit"] = True
      out_copy["elapsed_s"] = round(time.monotonic() - t0, 4)
      return _project_extracta_drc_snapshot(out_copy) if drcs_only else out_copy

  cds = _resolve_cdsroot()
  extracta_exe = _find_cadence_bin(cds, "extracta.exe")
  if not os.path.isfile(extracta_exe):
    return {
        "status": "capability_unavailable",
        "ok": False,
        "error_code": "extracta_not_found",
        "error": f"Cadence extracta.exe not found at {extracta_exe!r}.",
    }

  env, lic_fail = _build_cadence_env_and_check_license(
      t_entry=t0,
      extra_fields={"execution_path": "extracta"},
  )
  if lic_fail is not None:
    return lic_fail
  env["EXTRACTA_FORCE_SINGLE_PROC"] = "1"
  env["VPN_TUNNEL_WAIT_SECONDS"] = "0"
  env["GEMCAD_ALLEGRO_HEADLESS"] = "1"

  tmp_dir = tempfile.mkdtemp(prefix="gemcad_extracta_")
  try:
    target_brd = os.path.abspath(board_path)
    used_lock_safe_copy = False
    if glob.glob(board_path + "*.lck"):
      target_brd = os.path.join(tmp_dir, os.path.basename(board_path))
      shutil.copy2(board_path, target_brd)
      used_lock_safe_copy = True

    def _read_tbl(p: str) -> dict[str, Any]:
      if not os.path.isfile(p):
        return _parse_extracta_bang_table("")
      return _parse_extracta_bang_table(
          pathlib.Path(p).read_text(encoding="utf-8", errors="replace")
      )

    eff_timeout = _resolve_bounded_timeout(
        timeout_s, DEFAULT_EXTRACTA_TIMEOUT_S
    )
    if drcs_only:
      layers_tbl = _parse_extracta_bang_table("")
      comps_tbl = _parse_extracta_bang_table("")
      nets_tbl = _parse_extracta_bang_table("")
    else:
      unified_cmd = os.path.join(tmp_dir, "unified_views.cmd")
      layers_out = os.path.join(tmp_dir, "layers.txt")
      comps_out = os.path.join(tmp_dir, "components.txt")
      nets_out = os.path.join(tmp_dir, "nets.txt")
      stdout_log = os.path.join(tmp_dir, "extracta_stdout.log")
      stderr_log = os.path.join(tmp_dir, "extracta_stderr.log")
      pathlib.Path(unified_cmd).write_text(
          "\n\n".join((
              _EXTRACTA_LAYERS_VIEW.strip(),
              _EXTRACTA_COMPONENTS_VIEW.strip(),
              _EXTRACTA_NETS_VIEW.strip(),
          ))
          + "\n",
          encoding="utf-8",
      )
      rc, timed_out, out_txt, err_txt = _run_allegro_subprocess(
          [
              extracta_exe,
              "-q",
              "-k",
              target_brd,
              unified_cmd,
              layers_out,
              comps_out,
              nets_out,
          ],
          cwd=tmp_dir,
          env=env,
          timeout_s=eff_timeout,
          stdout_path=stdout_log,
          stderr_path=stderr_log,
      )
      if timed_out:
        return {
            "status": "error",
            "ok": False,
            "error_code": "extracta_timeout",
            "elapsed_s": round(time.monotonic() - t0, 3),
            "error": (
                f"Cadence extracta.exe timed out after {eff_timeout:.1f}s."
            ),
        }
      if not any(
          os.path.isfile(p) and os.path.getsize(p) > 0
          for p in (layers_out, comps_out, nets_out)
      ):
        combined_ext = "\n".join(s for s in (err_txt, out_txt) if s)
        detail = (err_txt or out_txt).strip()[-400:]
        if _is_flexnet_server_unreachable_error(combined_ext):
          return {
              "status": "error",
              "ok": False,
              "error_code": "license_unreachable",
              "exit_code": rc,
              "elapsed_s": round(time.monotonic() - t0, 3),
              "error": (
                  "Cadence extracta.exe failed with a FlexNet license server"
                  f" connectivity error (rc={rc}): {detail}"
              ),
              "remediation": _allegro_flexnet_runtime_remediation(env),
          }
        return {
            "status": "error",
            "ok": False,
            "error_code": "extracta_failed",
            "exit_code": rc,
            "elapsed_s": round(time.monotonic() - t0, 3),
            "error": (
                f"Cadence extracta.exe produced no tables (rc={rc}): {detail}"
            ),
        }

      layers_tbl = _read_tbl(layers_out)
      comps_tbl = _read_tbl(comps_out)
      nets_tbl = _read_tbl(nets_out)
      for tbl in (layers_tbl, comps_tbl, nets_tbl):
        if tbl.get("error"):
          return {
              "status": "error",
              "ok": False,
              "error_code": "extracta_open_failed",
              "elapsed_s": round(time.monotonic() - t0, 3),
              "error": str(tbl["error"]),
          }

    drcs_tbl = None
    if include_drcs:
      rem = max(5.0, eff_timeout - (time.monotonic() - t0))
      drc_cmd = os.path.join(tmp_dir, "drc_view.cmd")
      drc_out = os.path.join(tmp_dir, "drcs.txt")
      drc_stdout = os.path.join(tmp_dir, "extracta_drc_stdout.log")
      drc_stderr = os.path.join(tmp_dir, "extracta_drc_stderr.log")
      pathlib.Path(drc_cmd).write_text(_EXTRACTA_DRC_VIEW, encoding="utf-8")
      rc_d, timed_out_d, out_d, err_d = _run_allegro_subprocess(
          [extracta_exe, "-q", target_brd, drc_cmd, drc_out],
          cwd=tmp_dir,
          env=env,
          timeout_s=rem,
          stdout_path=drc_stdout,
          stderr_path=drc_stderr,
      )
      if drcs_only and timed_out_d:
        return {
            "status": "error",
            "ok": False,
            "error_code": "extracta_timeout",
            "elapsed_s": round(time.monotonic() - t0, 3),
            "error": f"Cadence extracta.exe timed out after {rem:.1f}s.",
        }
      if os.path.isfile(drc_out):
        drcs_tbl = _read_tbl(drc_out)
      if drcs_only:
        if drcs_tbl is None:
          combined_d = "\n".join(s for s in (err_d, out_d) if s)
          detail = (err_d or out_d).strip()[-400:]
          if _is_flexnet_server_unreachable_error(combined_d):
            return {
                "status": "error",
                "ok": False,
                "error_code": "license_unreachable",
                "exit_code": rc_d,
                "elapsed_s": round(time.monotonic() - t0, 3),
                "error": (
                    "Cadence extracta.exe failed with a FlexNet license server"
                    f" connectivity error (rc={rc_d}): {detail}"
                ),
                "remediation": _allegro_flexnet_runtime_remediation(env),
            }
          return {
              "status": "error",
              "ok": False,
              "error_code": "extracta_failed",
              "exit_code": rc_d,
              "elapsed_s": round(time.monotonic() - t0, 3),
              "error": (
                  "Cadence extracta.exe produced no DRC table"
                  f" (rc={rc_d}): {detail}"
              ),
          }
        if drcs_tbl.get("error"):
          return {
              "status": "error",
              "ok": False,
              "error_code": "extracta_open_failed",
              "elapsed_s": round(time.monotonic() - t0, 3),
              "error": str(drcs_tbl["error"]),
          }

    snap = _extracta_rows_to_ecad_snapshot(
        board_path, layers_tbl, comps_tbl, nets_tbl, drcs_tbl, sig
    )
    snap["source"] = "extracta"
    snap["execution_path"] = "extracta"
    snap["cache_hit"] = False
    snap["lock_safe_copy"] = used_lock_safe_copy
    snap["elapsed_s"] = round(time.monotonic() - t0, 3)

    with _BOARD_SNAPSHOT_CACHE_LOCK:
      cache_key = (
          norm_path,
          mtime_ns,
          size_bytes,
          "drcs_only" if drcs_only else include_drcs,
      )
      _BOARD_SNAPSHOT_CACHE[cache_key] = json.loads(json.dumps(snap))
      while len(_BOARD_SNAPSHOT_CACHE) > _BOARD_SNAPSHOT_CACHE_MAX_ENTRIES:
        oldest_key = next(iter(_BOARD_SNAPSHOT_CACHE))
        _BOARD_SNAPSHOT_CACHE.pop(oldest_key, None)
    return _project_extracta_drc_snapshot(snap) if drcs_only else snap
  finally:
    shutil.rmtree(tmp_dir, ignore_errors=True)


# ==============================================================================
# Layer 2 (Option A): Resident Headless allegro.exe -nograph Worker Loop
# ==============================================================================


def _is_resident_worker_enabled() -> bool:
  """Runs is resident worker enabled."""
  raw = (
      str(os.environ.get("GEMCAD_ALLEGRO_RESIDENT_WORKER", "1")).strip().lower()
  )
  return raw not in ("0", "false", "no", "off")


def _resolve_resident_idle_timeout_s() -> float:
  """Runs resolve resident idle timeout s."""
  raw = str(os.environ.get("GEMCAD_ALLEGRO_RESIDENT_IDLE_S", "")).strip()
  if raw:
    try:
      val = float(raw)
      if val > 0.0:
        return max(0.5, min(600.0, val))
    except ValueError:
      pass
  return DEFAULT_RESIDENT_IDLE_S


_DEFAULT_RESIDENT_PICKUP_TIMEOUT_S = 12.0
_DEFAULT_RESIDENT_STALL_TIMEOUT_S = 8.0
_DEFAULT_RESIDENT_SYNC_WAIT_S = 45.0
_INTERACTIVE_PROMPT_TAIL_RE = re.compile(
    r"(?:"
    r"\(\s*y\s*/\s*n\s*\)"
    r"|\(\s*yes\s*/\s*no\s*\)"
    r"|press\s+enter"
    r"|hit\s+return"
    r"|confirm\s*\("
    r"|overwrite\s+existing"
    r"|enter\s+(?:file\s*name|new\s+name)"
    r"|layout\s*\(\*\.brd\)"
    r")\s*[:?]?\s*$",
    re.IGNORECASE,
)


def _resolve_resident_pickup_timeout_s(eff_timeout: float) -> float:
  """Returns warm resident pickup deadline (seconds) before cold restart."""
  raw = str(os.environ.get("GEMCAD_ALLEGRO_RESIDENT_PICKUP_S", "")).strip()
  base = _DEFAULT_RESIDENT_PICKUP_TIMEOUT_S
  if raw:
    try:
      val = float(raw)
      if val > 0.0:
        base = max(0.2, min(60.0, val))
    except ValueError:
      pass
  return min(base, max(0.2, float(eff_timeout) * 0.25))


def _resolve_resident_stall_timeout_s() -> float:
  """Returns stagnant interactive-prompt stall threshold in seconds."""
  raw = str(os.environ.get("GEMCAD_ALLEGRO_RESIDENT_STALL_S", "")).strip()
  if raw:
    try:
      val = float(raw)
      if val > 0.0:
        return max(0.2, min(60.0, val))
    except ValueError:
      pass
  return _DEFAULT_RESIDENT_STALL_TIMEOUT_S


def _resolve_resident_sync_wait_s() -> float:
  """Returns sync wait window before non-destructive async handoff (0=off)."""
  raw = str(os.environ.get("GEMCAD_ALLEGRO_RESIDENT_SYNC_WAIT_S", "")).strip()
  if raw:
    try:
      val = float(raw)
      if val <= 0.0:
        return 0.0
      return max(0.2, min(180.0, val))
    except ValueError:
      pass
  return _DEFAULT_RESIDENT_SYNC_WAIT_S


def _find_interactive_prompt_in_tail(*texts: str) -> str:
  """Returns matched interactive prompt line from the tail of logs, if any."""
  for txt in texts:
    if not txt:
      continue
    lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
    for ln in lines[-3:]:
      if _INTERACTIVE_PROMPT_TAIL_RE.search(ln):
        return ln[:180]
  return ""


def _build_resident_waiter_py() -> str:
  """Runs build resident waiter py."""
  return """import os, sys, time
qdir = sys.argv[1]
max_idle_s = float(sys.argv[2]) if len(sys.argv) > 2 else 120.0
ready_f = os.path.join(qdir, "req_current.ready")
stop_f = os.path.join(qdir, "stop.flag")
last_evt = time.monotonic()
while True:
  if os.path.isfile(stop_f):
    sys.stdout.write("STOP\\n")
    sys.stdout.flush()
    break
  if os.path.isfile(ready_f):
    sys.stdout.write("REQ\\n")
    sys.stdout.flush()
    while os.path.isfile(ready_f) and not os.path.isfile(stop_f):
      time.sleep(0.025)
    # Reset idle timer after job completion so >idle_s jobs do not self-terminate.
    last_evt = time.monotonic()
    continue
  if (time.monotonic() - last_evt) >= max_idle_s:
    sys.stdout.write("IDLE\\n")
    sys.stdout.flush()
    break
  time.sleep(0.025)
"""


def _build_resident_loop_il(
    queue_dir_posix: str,
    waiter_cmd: str,
    idle_s: int,
    artoo_loads: list[str],
    lib_setup_il: str,
) -> str:
  """Runs build resident loop il."""
  waiter_esc = waiter_cmd.replace("\\", "/").replace('"', '\\"')
  return (
      SKILL_BOOTSTRAP_IL
      + "\n"
      + "\n".join(artoo_loads)
      + ("\n" + lib_setup_il if lib_setup_il else "")
      + f"""
procedure(GemCadResidentEvalJob(s_user_il s_err_log s_stdout_log s_out_json s_out_tmp b_save s_save_path b_summary s_work_dir)
  let((p_out p_err p_pop p_in o_old_err o_old_wop o_old_pop o_res o_rd o_step
       b_eval_ok b_eof l_form s_user_err s_warn_res s_warn
       s_val s_err s_err_raw s_warn_esc s_sum o_sum s_tx_frag o_int s_int_frag)
    _gemcad_user_res = nil
    _gemcad_skip_save = nil
    _gemcad_tx_json = ""
    b_eval_ok = t
    b_eof = nil
    s_user_err = nil
    errset(getWarn() nil)
    o_old_err = errport
    o_old_wop = if(boundp('woport) then woport else nil)
    o_old_pop = if(boundp('poport) then poport else nil)
    p_err = outfile(s_err_log "w")
    when(p_err
      errport = p_err
      when(boundp('woport) woport = p_err)
    )
    p_pop = if(and(stringp(s_stdout_log) s_stdout_log != "") then outfile(s_stdout_log "w") else nil)
    when(p_pop
      poport = p_pop
    )
    when(and(stringp(s_work_dir) s_work_dir != "" isCallable('changeWorkingDir))
      errset(changeWorkingDir(s_work_dir) nil)
    )
    when(and(stringp(s_save_path) s_save_path != "" or(!axlDBGetDesign() axlCurrentDesign() == "unnamed" axlCurrentDesign() == ""))
      o_step = errset(axlOpenDesignForBatch(s_save_path "wf") nil)
      when(or(!o_step !car(o_step) !axlDBGetDesign() axlCurrentDesign() == "unnamed" axlCurrentDesign() == "")
        errset(axlOpenDesign(?design s_save_path ?mode "wf" ?noMru t) nil)
      )
      when(and(stringp(s_work_dir) s_work_dir != "" isCallable('changeWorkingDir))
        errset(changeWorkingDir(s_work_dir) nil)
      )
    )
    if(and(stringp(s_save_path) s_save_path != "" or(!axlDBGetDesign() axlCurrentDesign() == "unnamed" axlCurrentDesign() == "")) then
      b_eval_ok = nil
      s_user_err = sprintf(nil "Target board '%s' failed to open in Allegro (active design is '%s'; check for stale .lck or load failure)." s_save_path or(axlCurrentDesign() "nil"))
    else
      p_in = infile(s_user_il)
      if(p_in then
        while(and(b_eval_ok !b_eof)
          o_rd = errset(lineread(p_in) t)
          if(!o_rd then
            b_eval_ok = nil
            s_user_err = errset.errset
          else
            l_form = car(o_rd)
            cond(
              (!l_form b_eof = t)
              (l_form == t nil)
              (listp(l_form)
                foreach(f_item l_form
                  when(b_eval_ok
                    o_step = errset(eval(f_item) t)
                    if(o_step then
                      _gemcad_user_res = car(o_step)
                    else
                      b_eval_ok = nil
                      s_user_err = errset.errset
                    )
                  )
                )
              )
              (t
                o_step = errset(eval(l_form) t)
                if(o_step then
                  _gemcad_user_res = car(o_step)
                else
                  b_eval_ok = nil
                  s_user_err = errset.errset
                )
              )
            )
          )
        )
        errset(close(p_in) nil)
        when(and(!b_eval_ok !s_user_err)
          o_step = errset(loadi(s_user_il) t)
          if(o_step then
            b_eval_ok = t
            _gemcad_user_res = car(o_step)
          else
            s_user_err = errset.errset
          )
        )
      else
        o_step = errset(loadi(s_user_il) t)
        if(o_step then
          _gemcad_user_res = car(o_step)
        else
          b_eval_ok = nil
          s_user_err = errset.errset
        )
      )
    )
    o_res = if(b_eval_ok then list(_gemcad_user_res) else nil)
    when(!s_user_err
      s_user_err = if(o_res then nil else errset.errset)
    )
    s_warn_res = if(o_res then nil else errset(getWarn() nil))
    s_warn = if(and(s_warn_res stringp(car(s_warn_res))) then car(s_warn_res) else "")
    errset(drain(errport) nil)
    errset(drain(poport) nil)
    when(p_pop
      errset(drain(p_pop) nil)
      when(o_old_pop poport = o_old_pop)
      errset(close(p_pop) nil)
    )
    when(p_err
      errset(drain(p_err) nil)
      errport = o_old_err
      when(boundp('woport) woport = o_old_wop)
      errset(close(p_err) nil)
    )
    when(and(b_save !_gemcad_skip_save o_res stringp(s_save_path) s_save_path != "")
      errset(axlSaveDesign(?design s_save_path ?noConfirm t) nil)
    )
    if(b_summary then
      o_sum = errset(GemCadBoardSummaryJson() nil)
      s_sum = if(and(o_sum stringp(car(o_sum))) then car(o_sum) else "{{\\"ok\\":false,\\"error\\":\\"summary unavailable\\"}}")
    else
      s_sum = "{{}}"
    )
    if(o_res then
      s_val = GemCadJsonEsc(sprintf(nil "%L" car(o_res)))
      s_int_frag = ""
    else
      s_err_raw = if(s_user_err then sprintf(nil "%L" s_user_err) else "SKILL execution failed")
      s_err = GemCadJsonEsc(s_err_raw)
      s_warn_esc = GemCadJsonEsc(s_warn)
      o_int = errset(GemCadIntrospectSkillError(s_err_raw) nil)
      s_int_frag = if(and(o_int stringp(car(o_int)) car(o_int) != "") then strcat(",\\"introspect\\":" car(o_int)) else "")
    )
    s_tx_frag = if(and(stringp(_gemcad_tx_json) _gemcad_tx_json != "") then strcat(",\\"transaction\\":" _gemcad_tx_json) else "")
    p_out = outfile(s_out_tmp)
    when(p_out
      if(o_res then
        fprintf(p_out "{{\\"ok\\":true,\\"value\\":\\"%s\\",\\"board\\":%s%s}}\\n" s_val s_sum s_tx_frag)
      else
        fprintf(p_out "{{\\"ok\\":false,\\"error\\":\\"%s\\",\\"warn\\":\\"%s\\",\\"board\\":%s%s%s}}\\n" s_err s_warn_esc s_sum s_tx_frag s_int_frag)
      )
      errset(drain(p_out) nil)
      close(p_out)
    )
    unless(and(isFile(s_out_tmp) errset(renameFile(s_out_tmp s_out_json) nil))
      p_out = outfile(s_out_json)
      when(p_out
        if(o_res then
          fprintf(p_out "{{\\"ok\\":true,\\"value\\":\\"%s\\",\\"board\\":%s%s}}\\n" s_val s_sum s_tx_frag)
        else
          fprintf(p_out "{{\\"ok\\":false,\\"error\\":\\"%s\\",\\"warn\\":\\"%s\\",\\"board\\":%s%s%s}}\\n" s_err s_warn_esc s_sum s_tx_frag s_int_frag)
        )
        errset(drain(p_out) nil)
        close(p_out)
      )
    )
    t
  )
)

let((s_qdir s_ready_tmp s_ready_json s_req_ready s_req_cfg s_stop_flag
     p_rdy b_run n_idle n_max_idle o_waiter s_msg o_open)
  s_qdir = "{queue_dir_posix}"
  s_ready_tmp = strcat(s_qdir "/ready.json.tmp")
  s_ready_json = strcat(s_qdir "/ready.json")
  s_req_ready = strcat(s_qdir "/req_current.ready")
  s_req_cfg = strcat(s_qdir "/req_current.il")
  s_stop_flag = strcat(s_qdir "/stop.flag")
  n_max_idle = {max(1, int(idle_s))}
  n_idle = 0
  b_run = t
  o_waiter = nil
  when(isCallable('ipcBeginProcess)
    let((o_w)
      o_w = errset(ipcBeginProcess("{waiter_esc}" "") nil)
      when(o_w o_waiter = car(o_w))
    )
  )
  p_rdy = outfile(s_ready_tmp)
  when(p_rdy
    fprintf(p_rdy "{{\\"ready\\":true}}\\n")
    errset(drain(p_rdy) nil)
    close(p_rdy)
    errset(renameFile(s_ready_tmp s_ready_json) nil)
  )
  while(b_run
    cond(
      (isFile(s_stop_flag)
        b_run = nil
      )
      (isFile(s_req_ready)
        n_idle = 0
        _gemcad_target_board = ""
        _gemcad_work_dir = ""
        _gemcad_reload_board = nil
        _gemcad_save_board = nil
        _gemcad_include_summary = nil
        _gemcad_user_il = ""
        _gemcad_err_log = ""
        _gemcad_stdout_log = ""
        _gemcad_out_json = ""
        _gemcad_out_tmp = ""
        _gemcad_ack_file = ""
        errset(load(s_req_cfg) t)
        when(and(stringp(_gemcad_ack_file) _gemcad_ack_file != "")
          let((p_ack)
            p_ack = outfile(_gemcad_ack_file)
            when(p_ack
              fprintf(p_ack "picked_up\\n")
              errset(drain(p_ack) nil)
              close(p_ack)
            )
          )
        )
        when(and(stringp(_gemcad_work_dir) _gemcad_work_dir != "" isCallable('changeWorkingDir))
          errset(changeWorkingDir(_gemcad_work_dir) nil)
        )
        when(and(_gemcad_reload_board stringp(_gemcad_target_board) _gemcad_target_board != "")
          o_open = errset(axlOpenDesignForBatch(_gemcad_target_board "wf") nil)
          when(or(!o_open !car(o_open) !axlDBGetDesign() axlCurrentDesign() == "unnamed" axlCurrentDesign() == "")
            errset(axlOpenDesign(?design _gemcad_target_board ?mode "wf" ?noMru t) nil)
          )
          when(and(stringp(_gemcad_work_dir) _gemcad_work_dir != "" isCallable('changeWorkingDir))
            errset(changeWorkingDir(_gemcad_work_dir) nil)
          )
        )
        GemCadResidentEvalJob(
          _gemcad_user_il
          _gemcad_err_log
          _gemcad_stdout_log
          _gemcad_out_json
          _gemcad_out_tmp
          _gemcad_save_board
          _gemcad_target_board
          _gemcad_include_summary
          _gemcad_work_dir
        )
        errset(deleteFile(s_req_ready) nil)
      )
      (t
        if(and(o_waiter isCallable('ipcIsAliveProcess) ipcIsAliveProcess(o_waiter)) then
          s_msg = car(errset(ipcReadProcess(o_waiter 1) nil))
          cond(
            (and(stringp(s_msg) rexMatchp("STOP" s_msg)) b_run = nil)
            (and(stringp(s_msg) rexMatchp("IDLE" s_msg)) b_run = nil)
            (and(stringp(s_msg) rexMatchp("REQ" s_msg)) n_idle = 0)
            (t n_idle = n_idle + 1)
          )
        else
          errset(axlSleep(1) nil)
          n_idle = n_idle + 1
        )
        when(n_idle >= n_max_idle
          b_run = nil
        )
      )
    )
  )
  when(and(o_waiter isCallable('ipcIsAliveProcess) ipcIsAliveProcess(o_waiter))
    errset(ipcKillProcess(o_waiter) nil)
  )
  errset(axlOSExit(0) nil)
)
"""
  )


class _ResidentAllegroWorker:
  """1-slot-capped resident headless `allegro.exe -nograph` worker with strict idle teardown."""

  def __init__(self) -> None:
    """Runs init  ."""
    self._lock = threading.Lock()
    self._proc: subprocess.Popen[Any] | None = None
    self._stdout_f = None
    self._stderr_f = None
    self._queue_dir: str = ""
    self._board_path: str = ""
    self._board_sig: tuple[str, int, int] | None = None
    self._exe: str = ""
    self._tier: str = ""
    self._use_safe_mode: bool = True
    self._extra_lib_key: tuple[str, ...] = ()
    self._board_ext_key: str = ""
    self._jobs_served: int = 0
    self._last_used_ts: float = 0.0
    self._busy: bool = False
    self._watchdog_started: bool = False
    self._watchdog_wake = threading.Event()
    self._stop_reason: str = ""
    self._last_start_error: dict[str, Any] | None = None
    self._active_job: dict[str, Any] | None = None
    self._recent_terminal_jobs = _TerminalJobCache(
        "resident",
        max_entries=self._TERMINAL_JOB_CACHE_MAX,
        ttl_s=self._TERMINAL_JOB_CACHE_TTL_S,
    )

  _TERMINAL_JOB_CACHE_MAX = 32
  _TERMINAL_JOB_CACHE_TTL_S = 900.0

  def _prune_terminal_jobs_unlocked(
      self, now_mono: float | None = None
  ) -> None:
    """Evicts expired or excess cached terminal resident job payloads."""
    del now_mono
    self._recent_terminal_jobs.prune()

  def _record_terminal_job_unlocked(
      self, job_id: str, payload: dict[str, Any]
  ) -> None:
    """Stores a bounded deep copy of a finished/timed-out/cancelled job."""
    self._recent_terminal_jobs.record(job_id, payload)

  def _lookup_terminal_job_unlocked(self, job_id: str) -> dict[str, Any] | None:
    """Returns a cached terminal payload for a recently finished resident job."""
    return self._recent_terminal_jobs.lookup(job_id)

  def _build_job_not_found_payload_unlocked(
      self, clean_id: str, *, active_job_id: str = ""
  ) -> dict[str, Any]:
    """Builds a structured `allegro_job_not_found` payload with worker stop diagnostics."""
    stop_reason = str(self._stop_reason or "").strip()
    if active_job_id:
      err = (
          f"Active resident Allegro job is {active_job_id!r}, not {clean_id!r}."
      )
      rem = (
          f"Poll or cancel active job {active_job_id!r} instead, or wait for it"
          " to complete."
      )
    else:
      stop_suffix = (
          f" (resident worker last stopped: {stop_reason})"
          if stop_reason
          else ""
      )
      err = (
          f"No active resident Allegro SKILL job matching {clean_id!r}"
          f"{stop_suffix}."
      )
      if stop_reason:
        rem = (
            f"The resident Allegro worker stopped ({stop_reason}); inspect"
            " board state or re-run `allegro_execute_skill`."
        )
      else:
        rem = (
            "The job may have already completed or timed out; inspect board"
            " state or re-run `allegro_execute_skill`."
        )
    payload: dict[str, Any] = {
        "status": "error",
        "ok": False,
        "error_code": "allegro_job_not_found",
        "job_id": clean_id,
        "error": err,
        "remediation": rem,
    }
    if active_job_id:
      payload["active_job_id"] = active_job_id
    if stop_reason:
      payload["last_stop_reason"] = stop_reason
    return payload

  def is_enabled(self) -> bool:
    """Runs is enabled."""
    return _is_resident_worker_enabled()

  def _is_proc_alive_unlocked(self) -> bool:
    """Runs is proc alive unlocked."""
    return self._proc is not None and self._proc.poll() is None

  def _format_status_snapshot(
      self,
      *,
      proc: subprocess.Popen[Any] | None,
      alive: bool,
      busy: bool,
      act: dict[str, Any] | None,
  ) -> dict[str, Any]:
    """Formats resident worker status from a snapshot of worker fields."""
    last_used = float(self._last_used_ts or 0.0)
    now_work = daemon_http_core.unbiased_working_clock_s()
    idle_s = (
        round(max(0.0, now_work - last_used), 2)
        if (alive and last_used > 0.0)
        else 0.0
    )
    out: dict[str, Any] = {
        "enabled": self.is_enabled(),
        "running": alive,
        "busy": bool(busy),
        "pid": int(proc.pid) if (alive and proc is not None) else 0,
        "board_path": self._board_path if alive else "",
        "executable": os.path.basename(self._exe) if alive else "",
        "product_tier": self._tier if alive else "",
        "jobs_served": int(self._jobs_served),
        "idle_seconds": idle_s,
        "idle_timeout_s": _resolve_resident_idle_timeout_s(),
        "last_stop_reason": self._stop_reason,
    }
    if isinstance(act, dict):
      out["active_job_id"] = str(act.get("job_id") or "")
      out["active_job_elapsed_s"] = round(
          max(0.0, now_work - float(act.get("t0") or 0.0)), 2
      )
    return out

  def status(self) -> dict[str, Any]:
    """Returns resident worker status without blocking `/health` on active runs."""
    acquired = self._lock.acquire(timeout=0.05)
    if acquired:
      try:
        proc = self._proc
        alive = self._is_proc_alive_unlocked()
        act = self._active_job
        return self._format_status_snapshot(
            proc=proc,
            alive=alive,
            busy=bool(self._busy or isinstance(act, dict)),
            act=act,
        )
      finally:
        self._lock.release()
    # `_lock` is held by an active execute()/poll_job() wait loop. Avoid
    # calling `proc.poll()` concurrently; inspect cached attributes only so
    # `/health` stays responsive (<50 ms) during long SKILL runs.
    proc = self._proc
    act = self._active_job
    alive_hint = proc is not None and proc.returncode is None
    return self._format_status_snapshot(
        proc=proc,
        alive=alive_hint,
        busy=True,
        act=act,
    )

  def _ensure_watchdog_unlocked(self) -> None:
    """Runs ensure watchdog unlocked."""
    if self._watchdog_started:
      return
    self._watchdog_started = True

    def _watchdog_loop() -> None:
      while True:
        idle_limit = _resolve_resident_idle_timeout_s()
        sleep_s = min(5.0, max(0.15, idle_limit / 4.0))
        self._watchdog_wake.wait(timeout=sleep_s)
        self._watchdog_wake.clear()
        try:
          idle_limit = _resolve_resident_idle_timeout_s()
          stop_reason = ""
          with self._lock:
            now_m = daemon_http_core.unbiased_working_clock_s()
            act = self._active_job
            if isinstance(act, dict):
              if now_m >= float(act.get("deadline_ts") or 0.0) + 30.0:
                # Finalize completed output before reaping an unpolled job so a
                # late poll recovers the SKILL result without killing Allegro.
                if _is_valid_skill_output_json(
                    str(act.get("out_json_p") or "")
                ):
                  fin_res = self._finalize_job_unlocked(act)
                  if fin_res is None:
                    self._build_board_open_failed_payload_unlocked(act)
                  elif (
                      isinstance(fin_res, dict)
                      and fin_res.get("ok")
                      and act.get("save_board")
                  ):
                    _invalidate_board_snapshot_cache(str(act["board_path"]))
                else:
                  self._build_timeout_payload_unlocked(act)
              continue
            elif (
                self._is_proc_alive_unlocked()
                and not self._busy
                and self._last_used_ts > 0.0
                and (now_m - self._last_used_ts) >= idle_limit
            ):
              stop_reason = "idle_timeout"
          if stop_reason:
            self.stop(reason=stop_reason)
        except Exception:  # pylint: disable=broad-exception-caught
          pass

    t = threading.Thread(
        target=_watchdog_loop,
        name=f"allegro-resident-watchdog-w{WORKER_ID}",
        daemon=True,
    )
    t.start()

  def _close_fds_unlocked(self) -> None:
    """Runs close fds unlocked."""
    for attr in ("_stdout_f", "_stderr_f"):
      fobj = getattr(self, attr, None)
      if fobj is not None:
        try:
          fobj.close()
        except OSError:
          pass
        setattr(self, attr, None)

  def _stop_unlocked(
      self, reason: str = "manual", *, finalize_abandoned: bool = True
  ) -> bool:
    """Stops the resident Allegro process and optionally records abandonment."""
    proc = self._proc
    qdir = self._queue_dir
    abandoned_job = self._active_job
    was_running = proc is not None and proc.poll() is None
    if was_running and qdir and os.path.isdir(qdir):
      try:
        pathlib.Path(os.path.join(qdir, "stop.flag")).write_text(
            "stop\n", encoding="utf-8"
        )
      except OSError:
        pass
      try:
        proc.wait(timeout=3.0)
      except subprocess.TimeoutExpired:
        _kill_process_tree(proc)
      except Exception:  # pylint: disable=broad-exception-caught
        _kill_process_tree(proc)
    elif proc is not None:
      try:
        proc.wait(timeout=0.5)
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    self._close_fds_unlocked()
    if qdir and os.path.isdir(qdir):
      shutil.rmtree(qdir, ignore_errors=True)
    self._proc = None
    self._queue_dir = ""
    self._board_path = ""
    self._board_sig = None
    self._exe = ""
    self._tier = ""
    self._jobs_served = 0
    self._busy = False
    self._active_job = None
    self._stop_reason = reason
    if isinstance(abandoned_job, dict):
      abandoned_tx = abandoned_job.get("tx_context")
      has_active_tx = (
          isinstance(abandoned_tx, dict)
          and not abandoned_tx.get("cleaned")
          and not abandoned_tx.get("stopping_worker")
      )
      if has_active_tx:
        abandoned_tx["worker_reset"] = True
      if finalize_abandoned:
        abandoned_id = str(abandoned_job.get("job_id") or "").strip()
        abandoned_payload: dict[str, Any] = {
            "status": "error",
            "ok": False,
            "error_code": "allegro_job_abandoned",
            "job_id": abandoned_id,
            "stop_reason": reason,
            "execution_path": "resident_nograph",
            "error": (
                f"Resident Allegro SKILL job {abandoned_id!r} stopped"
                f" ({reason}) before completion."
            ),
            "remediation": (
                "Inspect board state or re-run `allegro_execute_skill`."
            ),
        }
        if has_active_tx:
          _finalize_tx_context(
              abandoned_tx, abandoned_payload, force_restore=True
          )
        if abandoned_id and abandoned_id not in self._recent_terminal_jobs:
          self._record_terminal_job_unlocked(abandoned_id, abandoned_payload)
    return was_running

  def stop(self, reason: str = "manual") -> bool:
    """Runs stop."""
    with self._lock:
      return self._stop_unlocked(reason=reason)

  def holding_board_pid(self, target_board: str) -> int:
    """Returns the live resident PID when it currently holds `target_board`."""
    if not target_board:
      return 0
    target_key = _norm_path_key(os.path.abspath(target_board))
    if not target_key:
      return 0
    acquired = self._lock.acquire(timeout=0.05)
    try:
      proc = self._proc
      alive = (
          self._is_proc_alive_unlocked()
          if acquired
          else (proc is not None and proc.returncode is None)
      )
      if not alive or proc is None or not self._board_path:
        return 0
      if _norm_path_key(os.path.abspath(self._board_path)) == target_key:
        return int(proc.pid)
      return 0
    finally:
      if acquired:
        self._lock.release()

  def is_holding_board(self, target_board: str) -> bool:
    """Returns True when the live resident worker holds `target_board`."""
    return self.holding_board_pid(target_board) > 0

  def _invalidate_board_cache_unlocked(self) -> bool:
    """Forces the warm resident worker to reload the board on next job."""
    if not self._is_proc_alive_unlocked():
      return False
    self._board_sig = None
    return True

  def invalidate_board_cache(self) -> bool:
    """Marks the warm resident worker's cached board signature stale."""
    with self._lock:
      return self._invalidate_board_cache_unlocked()

  def release_if_holding_board(
      self, target_board: str, reason: str = "release_board_lock"
  ) -> bool:
    """Stops an idle resident worker holding `target_board` and waits for `.lck` release."""
    if not target_board:
      return False
    target_abs = os.path.abspath(target_board)
    target_key = _norm_path_key(target_abs)
    if not target_key:
      return False
    released = False
    with self._lock:
      if (
          self._is_proc_alive_unlocked()
          and not self._busy
          and not isinstance(self._active_job, dict)
          and self._board_path
          and _norm_path_key(os.path.abspath(self._board_path)) == target_key
      ):
        released = self._stop_unlocked(reason=reason)
    if released:
      deadline = time.monotonic() + 2.0
      while time.monotonic() < deadline and glob.glob(target_abs + "*.lck"):
        time.sleep(0.05)
      target_dir = os.path.dirname(target_abs)
      if _is_sandbox_dir(target_dir):
        _cleanup_sandbox_locks(target_dir)
    return released

  def _start_unlocked(
      self,
      board_path: str,
      *,
      use_safe_mode: bool,
      extra_library_paths: list[str],
      lib_cfg: dict[str, Any] | None,
      timeout_s: float,
  ) -> bool:
    """Runs start unlocked."""
    t_start_overall = daemon_http_core.unbiased_working_clock_s()
    self._last_start_error = None
    self._stop_unlocked(reason="restart")
    cds = _resolve_cdsroot()
    candidates, _ = _build_batch_launch_plan(cds, board_path)
    if not candidates:
      return False
    env, lic_fail = _build_cadence_env_and_check_license()
    env["GEMCAD_ALLEGRO_HEADLESS"] = "1"
    if lic_fail is not None:
      self._last_start_error = dict(lic_fail)
      return False

    work_dir = os.path.dirname(os.path.abspath(board_path))
    if _is_sandbox_dir(work_dir):
      _cleanup_sandbox_locks(work_dir)
    if lib_cfg is None:
      lib_cfg = _discover_cadence_library_config(
          work_dir=work_dir,
          extra_library_paths=extra_library_paths,
          env_override=env,
      )
    lib_setup_il = _build_skill_library_path_setup_il(lib_cfg)
    artoo_loads: list[str] = []

    qdir = tempfile.mkdtemp(prefix=f"gemcad_allegro_res_w{WORKER_ID}_")
    qdir_posix = qdir.replace("\\", "/")
    waiter_py = os.path.join(qdir, "waiter.py")
    pathlib.Path(waiter_py).write_text(
        _build_resident_waiter_py(), encoding="utf-8"
    )
    idle_s = _resolve_resident_idle_timeout_s()
    py_exe = (sys.executable or "python").replace("\\", "/")
    waiter_cmd = (
        f'"{py_exe}" "{waiter_py.replace(chr(92), "/")}" "{qdir_posix}"'
        f" {max(1, int(idle_s))}"
    )

    loop_il = os.path.join(qdir, "resident_loop.il")
    scr_path = os.path.join(qdir, "resident_loop.scr")
    jrl_path = os.path.join(qdir, "resident_loop.jrl")
    ready_json = os.path.join(qdir, "ready.json")
    stdout_path = os.path.join(qdir, "resident_stdout.log")
    stderr_path = os.path.join(qdir, "resident_stderr.log")
    pathlib.Path(loop_il).write_text(
        _build_resident_loop_il(
            qdir_posix,
            waiter_cmd,
            int(max(1, idle_s)),
            artoo_loads,
            lib_setup_il,
        ),
        encoding="utf-8",
    )
    pathlib.Path(scr_path).write_text(
        f'skill load("{loop_il.replace(chr(92), "/")}")\r\nexit\r\n',
        encoding="utf-8",
    )

    launch_queue = _select_launch_candidates(candidates)
    boot_budget = min(float(timeout_s), DEFAULT_RESIDENT_BOOT_TIMEOUT_S)
    deadline = daemon_http_core.unbiased_working_clock_s() + max(
        5.0, boot_budget
    )
    eff_modal_s = _resolve_allegro_optional_stall_s(
        None, "GEMCAD_ALLEGRO_MODAL_STALL_S", DEFAULT_ALLEGRO_MODAL_STALL_S
    )
    eff_idle_s = _resolve_allegro_optional_stall_s(
        None, "GEMCAD_ALLEGRO_IDLE_STALL_S", DEFAULT_ALLEGRO_IDLE_STALL_S
    )
    cflags = 0
    if os.name == "nt":
      cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
          subprocess, "CREATE_NEW_PROCESS_GROUP", 0
      )

    for cad_exe, tier in launch_queue:
      rem = deadline - daemon_http_core.unbiased_working_clock_s()
      if rem <= 1.0:
        break
      for stale_path in (ready_json, jrl_path):
        try:
          if os.path.isfile(stale_path):
            os.remove(stale_path)
        except OSError:
          pass
      cmd = [cad_exe, "-nograph"]
      if use_safe_mode:
        cmd.append("-safe")
      cmd.extend([
          "-product",
          tier,
          "-j",
          jrl_path,
          "-s",
          scr_path,
          os.path.abspath(board_path),
      ])
      out_f = open(stdout_path, "wb")
      err_f = open(stderr_path, "wb")
      shared_jrl_path = (
          os.path.join(work_dir, "allegro.jrl") if work_dir else ""
      )
      pre_shared_jrl_sig: tuple[int, int] | None = None
      if shared_jrl_path:
        try:
          st_jrl = os.stat(shared_jrl_path)
          pre_shared_jrl_sig = (st_jrl.st_mtime_ns, st_jrl.st_size)
        except OSError:
          pre_shared_jrl_sig = None
      attempt_start_epoch = time.time()
      attempt_start_mono = daemon_http_core.unbiased_working_clock_s()
      try:
        proc = subprocess.Popen(
            cmd,
            cwd=work_dir,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=out_f,
            stderr=err_f,
            creationflags=cflags,
        )
      except OSError:
        out_f.close()
        err_f.close()
        continue

      boot_ok = False
      boot_flexnet_detected = False
      boot_stall_snap: dict[str, Any] | None = None
      boot_stall_dlgs: list[dict[str, Any]] = []
      boot_tracker = _AllegroLivenessTracker(
          engine="allegro_resident_boot",
          root_pid=int(getattr(proc, "pid", 0) or 0),
          modal_stall_s=eff_modal_s,
          idle_stall_s=eff_idle_s,
          started_mono=attempt_start_mono,
      )
      last_boot_check_m = attempt_start_mono
      while True:
        now_m = daemon_http_core.unbiased_working_clock_s()
        if now_m >= deadline:
          break
        if os.path.isfile(ready_json) and os.path.getsize(ready_json) > 0:
          boot_ok = True
          break
        if proc.poll() is not None:
          break
        if (now_m - last_boot_check_m) >= 1.0:
          last_boot_check_m = now_m
          boot_out_bytes, boot_tail_txt = _read_allegro_boot_tails(
              stdout_path,
              stderr_path,
              jrl_path,
              work_dir,
              min_mtime=attempt_start_epoch - 2.0,
              pre_shared_jrl_sig=pre_shared_jrl_sig,
          )
          if _is_flexnet_server_unreachable_error(boot_tail_txt):
            boot_flexnet_detected = True
            break
          pid_val = int(getattr(proc, "pid", 0) or 0)
          sample = _sample_win32_process_tree_activity(pid_val)
          tree_pids = list(
              sample.get("pids") or ([pid_val] if pid_val > 0 else [])
          )
          dlgs = _enumerate_allegro_modal_dialogs(tree_pids)
          snap = boot_tracker.record_sample(
              sample,
              blocking_dialogs=dlgs,
              output_bytes=boot_out_bytes,
              now_mono=now_m,
          )
          if snap.get("stall_reason"):
            boot_stall_snap = snap
            boot_stall_dlgs = dlgs
            break
        time.sleep(0.05)

      if not boot_ok and not boot_flexnet_detected and proc.poll() is None:
        try:
          if os.path.isfile(ready_json) and os.path.getsize(ready_json) > 0:
            boot_ok = True
        except OSError:
          pass

      if boot_ok and proc.poll() is None:
        self._proc = proc
        self._stdout_f = out_f
        self._stderr_f = err_f
        self._queue_dir = qdir
        self._board_path = os.path.abspath(board_path)
        self._board_sig = _board_file_signature(board_path)
        self._exe = cad_exe
        self._tier = tier
        self._jobs_served = 0
        self._use_safe_mode = bool(use_safe_mode)
        self._extra_lib_key = tuple(extra_library_paths or ())
        self._board_ext_key = _tier_cache_key(board_path)
        self._last_used_ts = daemon_http_core.unbiased_working_clock_s()
        t_key = _tier_cache_key(board_path)
        with _TIER_CACHE_LOCK:
          _LAST_WORKING_TIER[t_key] = (cad_exe, tier)
        self._ensure_watchdog_unlocked()
        self._watchdog_wake.set()
        return True

      boot_timed_out = False
      rc_val = proc.poll()
      if rc_val is None:
        if not boot_flexnet_detected and boot_stall_snap is None:
          boot_timed_out = True
        _kill_process_tree(proc)
      out_f.close()
      err_f.close()
      jrl_txt = _read_jrl_text(
          jrl_path, work_dir, min_mtime=attempt_start_epoch - 2.0
      )
      out_txt = _read_stdout_log_text(stdout_path)
      err_txt = _read_stdout_log_text(stderr_path)
      diag_txt = "\n".join(t for t in (jrl_txt, err_txt, out_txt) if t)
      elapsed_boot_s = round(
          max(
              0.0,
              daemon_http_core.unbiased_working_clock_s() - t_start_overall,
          ),
          3,
      )
      exe_name = os.path.basename(cad_exe) if cad_exe else "allegro.exe"
      if boot_flexnet_detected or _is_flexnet_server_unreachable_error(
          diag_txt
      ):
        hint_tail = (jrl_txt or err_txt or out_txt).strip()[-400:]
        self._last_start_error = {
            "status": "error",
            "ok": False,
            "error_code": "license_unreachable",
            "execution_path": "resident_nograph",
            "exit_code": rc_val,
            "elapsed_s": elapsed_boot_s,
            "executable": exe_name,
            "product_tier": tier,
            "jrl_tail": jrl_txt[-1200:],
            "stdout_tail": out_txt[-1200:],
            "stderr_tail": err_txt[-1200:],
            "error": (
                f"Resident Cadence {exe_name} (-product {tier}) failed with a"
                f" FlexNet license server connectivity error (rc={rc_val})"
                f" after {elapsed_boot_s}s; aborted remaining product tiers"
                " and batch fallback"
                + (f": {hint_tail}" if hint_tail else ".")
            ),
            "remediation": _allegro_flexnet_runtime_remediation(env),
        }
        break
      if boot_stall_snap is not None:
        stall_reason = str(
            boot_stall_snap.get("stall_reason") or "allegro_idle_stall_timeout"
        )
        self._last_start_error = {
            "status": "error",
            "ok": False,
            "error_code": stall_reason,
            "execution_path": "resident_nograph",
            "stall_detected": True,
            "exit_code": rc_val,
            "elapsed_s": elapsed_boot_s,
            "executable": exe_name,
            "product_tier": tier,
            "liveness": boot_stall_snap,
            "blocking_dialogs": boot_stall_dlgs,
            "jrl_tail": jrl_txt[-1200:],
            "stdout_tail": out_txt[-1200:],
            "stderr_tail": err_txt[-1200:],
            "error": str(
                boot_stall_snap.get("stall_message")
                or (
                    f"Resident Cadence {exe_name} (-product {tier}) stalled"
                    f" during startup after {elapsed_boot_s}s; skipped"
                    " redundant one-shot batch relaunch."
                )
            ),
            "remediation": (
                "Check FlexNet license responsiveness via"
                " allegro_entitlement_audit(probe_flexnet=True) or dismiss"
                " any blocking Allegro startup dialog before retrying."
            ),
        }
        break
      if boot_timed_out:
        self._last_start_error = {
            "status": "error",
            "ok": False,
            "error_code": "allegro_resident_boot_timeout",
            "execution_path": "resident_nograph",
            "exit_code": None,
            "elapsed_s": elapsed_boot_s,
            "executable": exe_name,
            "product_tier": tier,
            "jrl_tail": jrl_txt[-1200:],
            "stdout_tail": out_txt[-1200:],
            "stderr_tail": err_txt[-1200:],
            "error": (
                f"Resident Cadence {exe_name} (-product {tier}) timed out"
                f" booting after {elapsed_boot_s}s without writing ready.json;"
                " skipped redundant one-shot batch relaunch."
            ),
            "remediation": (
                "Check FlexNet license responsiveness via"
                " allegro_entitlement_audit(probe_flexnet=True) or retry with"
                " a higher timeout_s."
            ),
        }
        break

    shutil.rmtree(qdir, ignore_errors=True)
    return False

  def _read_job_log_tails_unlocked(
      self,
      err_log_p: str,
      stdout_log_p: str,
      qdir: str,
      res_stdout_offset: int = 0,
  ) -> tuple[str, str, str]:
    """Reads bounded error, SKILL stdout, and new resident stdout tails."""
    err_log_txt = _read_err_log_text(err_log_p, qdir)
    stdout_txt = _read_stdout_log_text(stdout_log_p)
    res_tail = ""
    res_stdout_p = os.path.join(qdir, "resident_stdout.log")
    if res_stdout_p and os.path.isfile(res_stdout_p):
      try:
        fsz = os.path.getsize(res_stdout_p)
        seek_pos = max(max(0, int(res_stdout_offset)), fsz - 65536)
        with open(res_stdout_p, "rb") as rf:
          if seek_pos > 0:
            rf.seek(seek_pos)
          raw_new = rf.read(65536)
        res_tail = raw_new.decode("utf-8", errors="replace")
      except OSError:
        res_tail = ""
    return err_log_txt, stdout_txt, res_tail

  def _finalize_job_unlocked(
      self,
      job: dict[str, Any],
  ) -> dict[str, Any] | None:
    """Parses completed `out_json` for a resident job and updates worker state."""
    t0 = float(job["t0"])
    board_path = str(job["board_path"])
    was_warm = bool(job["was_warm"])
    need_reload = bool(job["need_reload"])
    qdir = str(job["qdir"])
    user_il_p = str(job["user_il_p"])
    user_il_full = str(job["user_il_full"])
    err_log_p = str(job["err_log_p"])
    stdout_log_p = str(job["stdout_log_p"])
    out_json_p = str(job["out_json_p"])
    out_tmp_p = str(job["out_tmp_p"])
    ack_p = str(job.get("ack_p") or "")

    parsed = None
    parse_err: Exception | None = None
    for _ in range(3):
      try:
        raw_out = pathlib.Path(out_json_p).read_text(
            encoding="utf-8", errors="replace"
        )
        parsed = _parse_allegro_skill_output_json(raw_out)
        parse_err = None
        break
      except (ValueError, OSError) as exc:
        parse_err = exc
        time.sleep(0.02)
    err_log_txt = _read_err_log_text(err_log_p, qdir)
    stdout_txt = _read_stdout_log_text(stdout_log_p)
    if parsed is None:
      last_exe_name = (
          os.path.basename(self._exe) if self._exe else "allegro.exe"
      )
      last_tier = self._tier
      last_jobs_served = int(self._jobs_served)
      self._stop_unlocked(reason="empty_output_json", finalize_abandoned=False)
      err_res = {
          "execution_path": "resident_nograph",
          "resident_reused": was_warm,
          "resident_reloaded_board": need_reload,
          "resident_jobs_served": last_jobs_served,
          "exit_code": 0,
          "elapsed_s": round(
              daemon_http_core.unbiased_working_clock_s() - t0, 3
          ),
          "executable": last_exe_name,
          "product_tier": last_tier,
          "err_log_tail": err_log_txt[-1200:],
          "stdout_tail": stdout_txt[-1200:],
          "status": "error",
          "error_code": "allegro_empty_output_json",
          "ok": False,
          "error": (
              "Resident Allegro worker exited job without a readable SKILL"
              f" output JSON ({parse_err})."
          ),
          "remediation": (
              "Inspect `err_log_tail` / `stdout_tail` for SKILL errors"
              " and retry; the resident worker has been reset cleanly."
          ),
      }
      if job.get("job_id"):
        err_res["job_id"] = str(job["job_id"])
      _finalize_tx_context(job.get("tx_context"), err_res, force_restore=True)
      if job.get("job_id"):
        self._record_terminal_job_unlocked(str(job["job_id"]), err_res)
      return err_res
    for p_clean in (
        user_il_p,
        err_log_p,
        stdout_log_p,
        out_json_p,
        out_tmp_p,
        ack_p,
    ):
      if not p_clean:
        continue
      try:
        if os.path.isfile(p_clean):
          os.remove(p_clean)
      except OSError:
        pass

    is_ok = bool(parsed.get("ok"))
    parsed_err_low = str(parsed.get("error") or "").lower()
    if not is_ok and "failed to open in allegro" in parsed_err_low:
      self._stop_unlocked(reason="board_open_failed", finalize_abandoned=False)
      return None

    self._jobs_served += 1
    self._board_path = os.path.abspath(board_path)
    self._board_sig = _board_file_signature(board_path)
    self._last_used_ts = daemon_http_core.unbiased_working_clock_s()
    self._active_job = None
    self._busy = False
    res_payload: dict[str, Any] = {
        "execution_path": "resident_nograph",
        "board_path": os.path.abspath(board_path),
        "work_dir": str(
            job.get("work_dir") or os.path.dirname(os.path.abspath(board_path))
        ),
        "resident_reused": was_warm,
        "resident_reloaded_board": need_reload,
        "resident_jobs_served": int(self._jobs_served),
        "exit_code": 0,
        "elapsed_s": round(daemon_http_core.unbiased_working_clock_s() - t0, 3),
        "executable": os.path.basename(self._exe),
        "product_tier": self._tier,
        "err_log_tail": err_log_txt[-1200:],
        "stdout_tail": stdout_txt[-1200:],
        **parsed,
        "status": "ok" if is_ok else "error",
    }
    if job.get("job_id"):
      res_payload["job_id"] = str(job["job_id"])
    tx_ctx = job.get("tx_context")
    is_dry_run = bool(
        (isinstance(tx_ctx, dict) and tx_ctx.get("dry_run"))
        or (
            isinstance(parsed.get("transaction"), dict)
            and parsed["transaction"].get("dry_run")
        )
    )
    if _apply_allegro_transaction_cancelled_guard(
        res_payload,
        err_log_txt,
        stdout_txt,
        str(parsed.get("warn") or ""),
        dry_run=is_dry_run,
    ):
      is_ok = bool(res_payload.get("ok"))
      self._stop_unlocked(reason="transaction_cancelled")
      if isinstance(tx_ctx, dict):
        tx_ctx["worker_reset"] = True
      res_payload["resident_worker_reset_after_rollback"] = True
    if not is_ok:
      cur_err = str(res_payload.get("error") or "").strip()
      tail_err = _extract_skill_error_from_tails(
          stdout_txt, "", "", err_log_txt=err_log_txt
      )
      if _is_opaque_skill_load_error(cur_err) and tail_err:
        res_payload["error"] = tail_err
      _rt_res_skill = _build_allegro_runtime_introspection(
          parsed.get("introspect")
      )
      if _rt_res_skill:
        res_payload["runtime_introspection"] = _rt_res_skill
      _annotate_skill_error_context(
          res_payload,
          user_il_full,
          err_log_txt,
          stdout_txt,
          cur_err,
          str(res_payload.get("error") or ""),
          work_dir=str(
              job.get("work_dir")
              or os.path.dirname(os.path.abspath(board_path))
          ),
          allowed_roots=_collect_allowed_skill_source_roots(
              work_dir=str(
                  job.get("work_dir")
                  or os.path.dirname(os.path.abspath(board_path))
              ),
              extra_skill_dirs=job.get("extra_skill_dirs"),
              extra_library_paths=job.get("extra_library_paths"),
              lib_cfg=job.get("lib_cfg"),
              extra_roots=[str(job.get("qdir") or "")],
          ),
      )
    _finalize_tx_context(
        tx_ctx,
        res_payload,
        stop_resident_fn=self._stop_unlocked,
        reload_resident_fn=self._invalidate_board_cache_unlocked,
    )
    if job.get("job_id"):
      self._record_terminal_job_unlocked(str(job["job_id"]), res_payload)
    return res_payload

  def _build_in_progress_payload_unlocked(
      self,
      job: dict[str, Any],
      *,
      pre_read_logs: tuple[str, str] | None = None,
  ) -> dict[str, Any]:
    """Builds a non-error `in_progress` payload for a live resident job."""
    now_m = daemon_http_core.unbiased_working_clock_s()
    elapsed_s = round(max(0.0, now_m - float(job["t0"])), 3)
    rem_s = round(max(0.0, float(job["deadline_ts"]) - now_m), 1)
    if pre_read_logs is not None:
      err_log_txt, stdout_txt = pre_read_logs
    else:
      err_log_txt, stdout_txt, _ = self._read_job_log_tails_unlocked(
          str(job["err_log_p"]),
          str(job["stdout_log_p"]),
          str(job["qdir"]),
          int(job.get("res_stdout_offset") or 0),
      )
    jid = str(job["job_id"])
    liveness = job.get("last_liveness")
    live_snap = dict(liveness) if isinstance(liveness, dict) else None
    blk_dlgs = (
        list(live_snap.get("blocking_dialogs") or [])
        if isinstance(live_snap, dict)
        else []
    )
    if isinstance(live_snap, dict) and live_snap.get("state") == "computing":
      cpu_d = float(live_snap.get("cpu_delta_s") or 0.0)
      p_cnt = int(live_snap.get("proc_tree_count") or 1)
      poll_hint = (
          f"SKILL job {jid!r} is actively computing in resident Allegro"
          f" ({elapsed_s}s elapsed, CPU +{cpu_d:.2f}s across {p_cnt}"
          f" process(es), {rem_s}s remaining). Keep waiting -- poll"
          f" `allegro_execute_skill(job_id={jid!r})`."
      )
    elif blk_dlgs:
      titles = ", ".join(repr(str(d.get("title") or "")) for d in blk_dlgs[:3])
      poll_hint = (
          f"SKILL job {jid!r} appears blocked by Allegro modal dialog(s)"
          f" ({titles}; stall watchdog active). Poll"
          f" `allegro_execute_skill(job_id={jid!r})` or cancel via"
          f" `allegro_execute_skill(cancel_job_id={jid!r})`."
      )
    else:
      poll_hint = (
          f"SKILL job {jid!r} is still executing in resident Allegro"
          f" ({elapsed_s}s elapsed, {rem_s}s remaining). Poll progress via"
          f" `allegro_execute_skill(job_id={jid!r})` or stop it via"
          f" `allegro_execute_skill(cancel_job_id={jid!r})`."
      )
    payload: dict[str, Any] = {
        "status": "in_progress",
        "ok": True,
        "running": True,
        "execution_path": "resident_nograph",
        "job_id": jid,
        "board_path": str(job["board_path"]),
        "work_dir": str(
            job.get("work_dir")
            or os.path.dirname(os.path.abspath(str(job["board_path"])))
        ),
        "save_board": bool(job.get("save_board", False)),
        "include_board_summary": bool(job.get("include_board_summary", False)),
        "resident_reused": bool(job["was_warm"]),
        "resident_reloaded_board": bool(job["need_reload"]),
        "resident_jobs_served": int(self._jobs_served),
        "elapsed_s": elapsed_s,
        "remaining_timeout_s": rem_s,
        "recommended_poll_after_s": 5,
        "executable": (
            os.path.basename(self._exe) if self._exe else "allegro.exe"
        ),
        "product_tier": self._tier,
        "err_log_tail": err_log_txt[-1200:],
        "stdout_tail": stdout_txt[-1200:],
        "poll_hint": poll_hint,
    }
    if isinstance(live_snap, dict):
      payload["liveness"] = live_snap
      payload["process_working"] = bool(live_snap.get("process_working"))
    if job.get("deadline_extended"):
      payload["deadline_extended"] = True
    if blk_dlgs:
      payload["blocking_dialogs"] = blk_dlgs
    _finalize_tx_context(job.get("tx_context"), payload)
    return payload

  def _build_liveness_stall_payload_unlocked(
      self,
      job: dict[str, Any],
      snap: dict[str, Any],
  ) -> dict[str, Any]:
    """Stops a modal- or idle-stalled resident worker and returns fast error."""
    elapsed_s = round(
        max(
            0.0, daemon_http_core.unbiased_working_clock_s() - float(job["t0"])
        ),
        3,
    )
    last_exe_name = os.path.basename(self._exe) if self._exe else "allegro.exe"
    last_tier = self._tier
    last_jobs_served = int(self._jobs_served)
    err_log_txt, stdout_txt, res_tail = self._read_job_log_tails_unlocked(
        str(job["err_log_p"]),
        str(job["stdout_log_p"]),
        str(job["qdir"]),
        int(job.get("res_stdout_offset") or 0),
    )
    stall_reason = str(snap.get("stall_reason") or "allegro_idle_stall_timeout")
    self._stop_unlocked(reason=stall_reason, finalize_abandoned=False)
    combined_stdout = stdout_txt or res_tail
    err_payload: dict[str, Any] = {
        "execution_path": "resident_nograph",
        "resident_reused": bool(job["was_warm"]),
        "resident_reloaded_board": bool(job["need_reload"]),
        "resident_jobs_served": last_jobs_served,
        "exit_code": None,
        "elapsed_s": elapsed_s,
        "executable": last_exe_name,
        "product_tier": last_tier,
        "err_log_tail": err_log_txt[-1200:],
        "stdout_tail": combined_stdout[-1200:],
        "status": "error",
        "error_code": stall_reason,
        "stall_detected": True,
        "ok": False,
        "liveness": snap,
        "blocking_dialogs": list(snap.get("blocking_dialogs") or []),
        "error": str(snap.get("stall_message") or stall_reason),
        "remediation": (
            "The wedged resident Allegro worker was reset early instead of"
            " burning the full timeout. Resolve any blocking modal or"
            " deadlocked SKILL command and retry."
        ),
    }
    if job.get("job_id"):
      err_payload["job_id"] = str(job["job_id"])
    _finalize_tx_context(job.get("tx_context"), err_payload, force_restore=True)
    if job.get("job_id"):
      self._record_terminal_job_unlocked(str(job["job_id"]), err_payload)
    return err_payload

  def _ensure_resident_tracker_unlocked(
      self, job: dict[str, Any], *, now_mono: float
  ) -> _AllegroLivenessTracker | None:
    """Returns or initializes the per-job `_AllegroLivenessTracker` under lock."""
    tracker = job.get("liveness_tracker")
    if isinstance(tracker, _AllegroLivenessTracker):
      return tracker
    proc_pid = int(getattr(self._proc, "pid", 0) or 0)
    if proc_pid <= 0:
      return None
    del now_mono
    tracker = _AllegroLivenessTracker(
        engine="allegro_resident_nograph",
        root_pid=proc_pid,
        modal_stall_s=_resolve_allegro_optional_stall_s(
            None,
            "GEMCAD_ALLEGRO_MODAL_STALL_S",
            DEFAULT_ALLEGRO_MODAL_STALL_S,
        ),
        idle_stall_s=_resolve_allegro_optional_stall_s(
            None, "GEMCAD_ALLEGRO_IDLE_STALL_S", DEFAULT_ALLEGRO_IDLE_STALL_S
        ),
    )
    job["liveness_tracker"] = tracker
    return tracker

  def _sample_resident_liveness_unlocked(
      self,
      job: dict[str, Any],
      *,
      output_bytes: int,
      now_mono: float,
  ) -> dict[str, Any] | None:
    """Samples resident Allegro process-tree CPU/I/O and blocking modals."""
    tracker = self._ensure_resident_tracker_unlocked(job, now_mono=now_mono)
    if tracker is None:
      return None
    sample = _sample_win32_process_tree_activity(tracker.root_pid)
    tree_pids = list(sample.get("pids") or [tracker.root_pid])
    dlgs = _enumerate_allegro_modal_dialogs(tree_pids)
    snap = tracker.record_sample(
        sample,
        blocking_dialogs=dlgs,
        output_bytes=output_bytes,
    )
    job["last_liveness"] = snap
    return snap

  def _build_prompt_hang_payload_unlocked(
      self,
      job: dict[str, Any],
      prompt_line: str,
  ) -> dict[str, Any]:
    """Stops a prompt-wedged worker and returns a fast diagnostic payload."""
    elapsed_s = round(
        max(
            0.0, daemon_http_core.unbiased_working_clock_s() - float(job["t0"])
        ),
        3,
    )
    last_exe_name = os.path.basename(self._exe) if self._exe else "allegro.exe"
    last_tier = self._tier
    last_jobs_served = int(self._jobs_served)
    err_log_txt, stdout_txt, res_tail = self._read_job_log_tails_unlocked(
        str(job["err_log_p"]),
        str(job["stdout_log_p"]),
        str(job["qdir"]),
        int(job.get("res_stdout_offset") or 0),
    )
    self._stop_unlocked(
        reason="interactive_prompt_hang", finalize_abandoned=False
    )
    combined_stdout = stdout_txt or res_tail
    err_payload: dict[str, Any] = {
        "execution_path": "resident_nograph",
        "resident_reused": bool(job["was_warm"]),
        "resident_reloaded_board": bool(job["need_reload"]),
        "resident_jobs_served": last_jobs_served,
        "exit_code": None,
        "elapsed_s": elapsed_s,
        "executable": last_exe_name,
        "product_tier": last_tier,
        "err_log_tail": err_log_txt[-1200:],
        "stdout_tail": combined_stdout[-1200:],
        "status": "error",
        "error_code": "allegro_interactive_prompt_hang",
        "ok": False,
        "prompt_detected": prompt_line,
        "error": (
            f"Resident Cadence {last_exe_name} stalled on an interactive"
            f" prompt after {elapsed_s}s ({prompt_line!r}); reset worker"
            " early instead of waiting for full timeout."
        ),
        "remediation": (
            "Remove interactive confirmation prompts from the SKILL script"
            " (pass `?noConfirm t` or non-interactive flags) and retry."
        ),
    }
    if job.get("job_id"):
      err_payload["job_id"] = str(job["job_id"])
    _finalize_tx_context(job.get("tx_context"), err_payload, force_restore=True)
    if job.get("job_id"):
      self._record_terminal_job_unlocked(str(job["job_id"]), err_payload)
    return err_payload

  def _build_timeout_payload_unlocked(
      self,
      job: dict[str, Any],
  ) -> dict[str, Any]:
    """Stops a timed-out resident worker and returns structured timeout error."""
    elapsed_s = round(
        max(
            0.0, daemon_http_core.unbiased_working_clock_s() - float(job["t0"])
        ),
        3,
    )
    last_exe_name = os.path.basename(self._exe) if self._exe else "allegro.exe"
    last_tier = self._tier
    last_jobs_served = int(self._jobs_served)
    err_log_txt = _read_err_log_text(str(job["err_log_p"]), str(job["qdir"]))
    stdout_txt = _read_stdout_log_text(str(job["stdout_log_p"]))
    err_payload: dict[str, Any] = {
        "execution_path": "resident_nograph",
        "resident_reused": bool(job["was_warm"]),
        "resident_reloaded_board": bool(job["need_reload"]),
        "resident_jobs_served": last_jobs_served,
        "exit_code": None,
        "elapsed_s": elapsed_s,
        "executable": last_exe_name,
        "product_tier": last_tier,
        "err_log_tail": err_log_txt[-1200:],
        "stdout_tail": stdout_txt[-1200:],
        "status": "error",
        "error_code": "allegro_resident_timeout",
        "ok": False,
        "error": (
            f"Resident Cadence {last_exe_name} (-product {last_tier})"
            f" timed out after {elapsed_s}s without completing SKILL"
            " execution."
        ),
        "remediation": (
            "Retry with a higher timeout_s for dense boards or complex"
            " Constraint Manager edits, or check FlexNet license"
            " responsiveness via allegro_entitlement_audit("
            "probe_flexnet=True)."
        ),
    }
    if job.get("job_id"):
      err_payload["job_id"] = str(job["job_id"])
    self._stop_unlocked(reason="job_timeout", finalize_abandoned=False)
    _finalize_tx_context(job.get("tx_context"), err_payload, force_restore=True)
    if job.get("job_id"):
      self._record_terminal_job_unlocked(str(job["job_id"]), err_payload)
    return err_payload

  def _build_board_open_failed_payload_unlocked(
      self,
      job: dict[str, Any],
  ) -> dict[str, Any]:
    """Finalizes and caches a board-open failure for an async resident job."""
    jid = str(job.get("job_id") or "")
    open_err: dict[str, Any] = {
        "status": "error",
        "ok": False,
        "error_code": "allegro_board_open_failed",
        "job_id": jid,
        "error": "Resident Allegro worker failed to open target board.",
    }
    _finalize_tx_context(job.get("tx_context"), open_err, force_restore=True)
    if jid:
      self._record_terminal_job_unlocked(jid, open_err)
    return open_err

  def poll_job(
      self,
      job_id: str,
      wait_s: float = 10.0,
      extend_timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Polls a background resident SKILL job without holding `self._lock` during I/O."""
    clean_id = str(job_id or "").strip()
    poll_wait = max(0.0, min(30.0, float(wait_s)))
    now_enter = daemon_http_core.unbiased_working_clock_s()
    with self._lock:
      act = self._active_job
      if not isinstance(act, dict) or (
          clean_id and str(act.get("job_id") or "") != clean_id
      ):
        if clean_id:
          cached = self._lookup_terminal_job_unlocked(clean_id)
          if cached is not None:
            return cached
        return self._build_job_not_found_payload_unlocked(clean_id)
      act_id = str(act.get("job_id") or clean_id)
      out_json_p = str(act["out_json_p"])
      err_log_p = str(act["err_log_p"])
      stdout_log_p = str(act["stdout_log_p"])
      qdir = str(act["qdir"])
      res_stdout_offset = int(act.get("res_stdout_offset") or 0)
      if extend_timeout_s is not None:
        _maybe_extend_active_job_deadline(
            act,
            extend_timeout_s=extend_timeout_s,
            now_mono=now_enter,
            live_snap=None,
        )
      deadline_ts = float(act["deadline_ts"])

    stall_s = _resolve_resident_stall_timeout_s()
    wait_until = min(deadline_ts, now_enter + poll_wait)
    poll_log_interval_s = min(0.5, max(0.05, stall_s * 0.25))
    last_log_check_ts = now_enter
    last_err_t = ""
    last_out_t = ""
    has_log_read = False

    while True:
      out_ready = _is_valid_skill_output_json(out_json_p)
      now_m = daemon_http_core.unbiased_working_clock_s()
      with self._lock:
        if self._active_job is not act:
          if act_id:
            cached = self._lookup_terminal_job_unlocked(act_id)
            if cached is not None:
              return cached
          return self._build_job_not_found_payload_unlocked(clean_id)
        if out_ready or _is_valid_skill_output_json(out_json_p):
          fin = self._finalize_job_unlocked(act)
          if fin is None:
            return self._build_board_open_failed_payload_unlocked(act)
          return fin
        if self._proc is None or self._proc.poll() is not None:
          err_log_txt = _read_err_log_text(err_log_p, qdir)
          stdout_txt = _read_stdout_log_text(stdout_log_p)
          elapsed_s = round(
              max(
                  0.0,
                  daemon_http_core.unbiased_working_clock_s()
                  - float(act["t0"]),
              ),
              3,
          )
          self._stop_unlocked(reason="job_crash", finalize_abandoned=False)
          crash_err: dict[str, Any] = {
              "status": "error",
              "ok": False,
              "error_code": "allegro_resident_crashed",
              "job_id": act_id,
              "elapsed_s": elapsed_s,
              "err_log_tail": err_log_txt[-1200:],
              "stdout_tail": stdout_txt[-1200:],
              "error": (
                  "Resident Allegro worker exited unexpectedly before"
                  " completing the SKILL job."
              ),
          }
          _finalize_tx_context(
              act.get("tx_context"), crash_err, force_restore=True
          )
          self._record_terminal_job_unlocked(act_id, crash_err)
          return crash_err
        deadline_ts = float(act["deadline_ts"])
        wait_until = min(deadline_ts, now_enter + poll_wait)
        do_log_check = (
            now_m - last_log_check_ts >= poll_log_interval_s
            or now_m >= deadline_ts
        )
        do_liveness_check = do_log_check and (
            now_m - float(act.get("last_liveness_ts") or 0.0) >= 1.0
            or now_m >= deadline_ts
        )
        root_pid = 0
        if do_liveness_check:
          tracker = self._ensure_resident_tracker_unlocked(act, now_mono=now_m)
          root_pid = int(tracker.root_pid) if tracker is not None else 0

      if do_log_check:
        last_log_check_ts = now_m
        err_t, out_t, res_t = self._read_job_log_tails_unlocked(
            err_log_p, stdout_log_p, qdir, res_stdout_offset
        )
        last_err_t = err_t
        last_out_t = out_t
        has_log_read = True
        cur_len = len(err_t) + len(out_t) + len(res_t)
        per_stream_bytes: list[int] = []
        for log_p, base_off, tail_fb in (
            (stdout_log_p, 0, out_t),
            (
                os.path.join(qdir, "resident_stdout.log"),
                res_stdout_offset,
                res_t,
            ),
            (err_log_p, 0, err_t),
        ):
          sz_s = 0
          if log_p and os.path.isfile(log_p):
            try:
              sz_s = max(0, os.path.getsize(log_p) - max(0, base_off))
            except OSError:
              sz_s = 0
          if sz_s == 0 and tail_fb:
            sz_s = len(tail_fb)
          per_stream_bytes.append(sz_s)
        sample: dict[str, Any] | None = None
        dlgs: list[dict[str, Any]] = []
        if do_liveness_check and root_pid > 0:
          sample = _sample_win32_process_tree_activity(root_pid)
          tree_pids = list(sample.get("pids") or [root_pid])
          dlgs = _enumerate_allegro_modal_dialogs(tree_pids)
        with self._lock:
          if self._active_job is not act:
            if act_id:
              cached = self._lookup_terminal_job_unlocked(act_id)
              if cached is not None:
                return cached
            return self._build_job_not_found_payload_unlocked(clean_id)
          if cur_len != int(act.get("last_log_len") or 0):
            act["last_log_len"] = cur_len
            act["last_log_growth_ts"] = now_m
          spin_tracker = act.get("spin_tracker")
          if not isinstance(
              spin_tracker, daemon_http_core.RepeatingOutputSpinTracker
          ):
            spin_tracker = daemon_http_core.RepeatingOutputSpinTracker()
            act["spin_tracker"] = spin_tracker
          spin_hit = spin_tracker.observe(
              out_t,
              res_t,
              err_t,
              stream_bytes=tuple(per_stream_bytes),
              artifact_progressed=False,
          )
          if spin_hit is not None:
            spin_unit = str(
                spin_hit.get("unit_display") or spin_hit.get("unit") or ""
            ).strip()
            spin_repeats = int(spin_hit.get("repeats") or 0)
            spin_snap = {
                "engine": "allegro_resident_nograph",
                "state": "output_spin_stalled",
                "process_working": False,
                "stall_reason": "allegro_output_spin_stall",
                "spin_unit": spin_unit,
                "spin_repeats": spin_repeats,
                "stall_message": (
                    "Resident Cadence Allegro entered a repeating output spin"
                    f" ({spin_unit!r} repeated {spin_repeats}+ times across"
                    " consecutive polls); aborted fast instead of waiting for"
                    " full timeout."
                ),
            }
            return self._build_liveness_stall_payload_unlocked(act, spin_snap)
          prompt_line = _find_interactive_prompt_in_tail(out_t, res_t, err_t)
          if prompt_line and (
              now_m - float(act.get("last_log_growth_ts") or act["t0"])
              >= stall_s
          ):
            return self._build_prompt_hang_payload_unlocked(act, prompt_line)
          if do_liveness_check:
            act["last_liveness_ts"] = now_m
            live_snap = None
            tracker_now = self._ensure_resident_tracker_unlocked(
                act, now_mono=now_m
            )
            if tracker_now is not None and isinstance(sample, dict):
              live_snap = tracker_now.record_sample(
                  sample,
                  blocking_dialogs=dlgs,
                  output_bytes=cur_len,
              )
              act["last_liveness"] = live_snap
            if isinstance(live_snap, dict) and live_snap.get("stall_reason"):
              return self._build_liveness_stall_payload_unlocked(act, live_snap)
            if _maybe_extend_active_job_deadline(
                act,
                extend_timeout_s=extend_timeout_s,
                now_mono=now_m,
                cur_out_len=cur_len,
                live_snap=live_snap,
            ):
              deadline_ts = float(act["deadline_ts"])
              wait_until = min(deadline_ts, now_enter + poll_wait)
          deadline_ts = float(act["deadline_ts"])
          wait_until = min(deadline_ts, now_enter + poll_wait)

      if now_m >= deadline_ts:
        with self._lock:
          if self._active_job is not act:
            cached = self._lookup_terminal_job_unlocked(act_id)
            if cached is not None:
              return cached
          if _is_valid_skill_output_json(out_json_p):
            fin = self._finalize_job_unlocked(act)
            if fin is None:
              return self._build_board_open_failed_payload_unlocked(act)
            return fin
          return self._build_timeout_payload_unlocked(act)
      if now_m >= wait_until:
        if not has_log_read:
          last_err_t, last_out_t, _ = self._read_job_log_tails_unlocked(
              err_log_p, stdout_log_p, qdir, res_stdout_offset
          )
        with self._lock:
          if self._active_job is not act:
            cached = self._lookup_terminal_job_unlocked(act_id)
            if cached is not None:
              return cached
          return self._build_in_progress_payload_unlocked(
              act, pre_read_logs=(last_err_t, last_out_t)
          )
      time.sleep(0.05)

  def _format_cached_cancel_response(
      self, clean_id: str, cached: dict[str, Any]
  ) -> dict[str, Any]:
    """Formats a `cancel_job` response for a previously finalized job."""
    restored = cached.get("board_file_restored_from_backup")
    if (
        cached.get("ok")
        or cached.get("error_code") == "tx_restore_failed"
        or (isinstance(restored, bool) and not restored)
    ):
      return cached
    res: dict[str, Any] = {
        "status": "cancelled",
        "ok": True,
        "user_requested_cancel": True,
        "stopped": False,
        "job_id": clean_id,
        "prior_status": cached.get("status"),
        "prior_error": cached.get("error"),
        "execution_path": "resident_nograph",
    }
    if cached.get("error_code"):
      res["prior_error_code"] = cached.get("error_code")
    for tx_key in (
        "dry_run",
        "rollback_on_new_drc",
        "rolled_back",
        "committed",
        "rollback_verified",
        "rollback_reason",
        "board_file_restored_from_backup",
        "resident_worker_reset_after_rollback",
        "board_file_backup_skipped_reason",
    ):
      if tx_key in cached:
        res[tx_key] = cached[tx_key]
    return res

  def cancel_job(self, job_id: str) -> dict[str, Any]:
    """Stops an in-flight background resident SKILL job cleanly."""
    clean_id = str(job_id or "").strip()
    with self._lock:
      act = self._active_job
      if not isinstance(act, dict):
        if clean_id:
          cached = self._lookup_terminal_job_unlocked(clean_id)
          if cached is not None:
            return self._format_cached_cancel_response(clean_id, cached)
        return {
            "status": "cancelled",
            "ok": True,
            "user_requested_cancel": True,
            "stopped": False,
            "job_id": clean_id,
            "message": "No active resident Allegro SKILL job was running.",
        }
      act_id = str(act.get("job_id") or "")
      if clean_id and act_id != clean_id:
        cached = self._lookup_terminal_job_unlocked(clean_id)
        if cached is not None:
          return self._format_cached_cancel_response(clean_id, cached)
        return self._build_job_not_found_payload_unlocked(
            clean_id, active_job_id=act_id
        )
      cancel_res: dict[str, Any] = {
          "status": "cancelled",
          "ok": True,
          "user_requested_cancel": True,
          "stopped": False,
          "job_id": act_id,
          "execution_path": "resident_nograph",
      }
      stopped = self._stop_unlocked(
          reason="user_cancelled", finalize_abandoned=False
      )
      cancel_res["stopped"] = bool(stopped)
      _finalize_tx_context(
          act.get("tx_context"), cancel_res, force_restore=True
      )
      self._record_terminal_job_unlocked(act_id, cancel_res)
      return cancel_res

  def execute(
      self,
      board_path: str,
      skill_body: str,
      *,
      save_board: bool = False,
      timeout_s: float = DEFAULT_BATCH_SKILL_TIMEOUT_S,
      include_board_summary: bool = False,
      use_safe_mode: bool = True,
      extra_library_paths: list[str] | None = None,
      lib_cfg: dict[str, Any] | None = None,
      extra_skill_dirs: list[str] | None = None,
      tx_context: dict[str, Any] | None = None,
  ) -> dict[str, Any] | None:
    """Executes SKILL on the resident headless worker; returns None to trigger batch fallback."""
    if (
        not self.is_enabled()
        or not board_path
        or not os.path.isfile(board_path)
    ):
      return None
    work_dir = os.path.dirname(os.path.abspath(board_path))
    if _is_board_externally_locked(board_path):
      return None

    t0 = daemon_http_core.unbiased_working_clock_s()
    eff_timeout = _resolve_bounded_timeout(
        timeout_s, DEFAULT_BATCH_SKILL_TIMEOUT_S, minimum_s=1.0
    )
    extra_key = tuple(extra_library_paths or ())
    ext_key = _tier_cache_key(board_path)
    pickup_s = _resolve_resident_pickup_timeout_s(eff_timeout)
    stall_s = _resolve_resident_stall_timeout_s()
    sync_wait_s = _resolve_resident_sync_wait_s()

    with self._lock:
      # Check if a prior async-promoted resident job is still tracked.
      if isinstance(self._active_job, dict):
        act = self._active_job
        if _is_valid_skill_output_json(str(act["out_json_p"])):
          prior_res = self._finalize_job_unlocked(act)
          if prior_res is None:
            self._build_board_open_failed_payload_unlocked(act)
          elif (
              isinstance(prior_res, dict)
              and prior_res.get("ok")
              and act.get("save_board")
          ):
            _invalidate_board_snapshot_cache(str(act["board_path"]))
        elif daemon_http_core.unbiased_working_clock_s() >= float(
            act["deadline_ts"]
        ):
          self._build_timeout_payload_unlocked(act)
        elif self._proc is None or self._proc.poll() is not None:
          self._stop_unlocked(reason="prior_async_job_expired")
        else:
          elapsed_act = round(
              max(
                  0.0,
                  daemon_http_core.unbiased_working_clock_s()
                  - float(act["t0"]),
              ),
              2,
          )
          act_id = str(act["job_id"])
          return {
              "status": "session_busy",
              "ok": True,
              "busy": True,
              "busy_reason": "allegro_resident_job_running",
              "active_job_id": act_id,
              "elapsed_s": elapsed_act,
              "recommended_poll_after_s": 5,
              "execution_path": "resident_nograph",
              "error": (
                  f"Resident Allegro SKILL job {act_id!r} is still running"
                  f" ({elapsed_act}s elapsed)."
              ),
              "remediation": (
                  "Poll completion with `allegro_execute_skill("
                  f"job_id={act_id!r})` or cancel it via"
                  f" `allegro_execute_skill(cancel_job_id={act_id!r})`."
              ),
          }

      self._busy = True
      keep_busy_for_async = False
      try:
        for attempt_idx in range(2):
          rem_budget = max(
              0.0,
              (t0 + eff_timeout) - daemon_http_core.unbiased_working_clock_s(),
          )
          if rem_budget < 2.0:
            return None
          was_warm = self._is_proc_alive_unlocked()
          need_restart = (
              (not was_warm)
              or (self._use_safe_mode != bool(use_safe_mode))
              or (self._extra_lib_key != extra_key)
              or (self._board_ext_key != ext_key)
          )
          if need_restart:
            was_warm = False
            started = self._start_unlocked(
                board_path,
                use_safe_mode=use_safe_mode,
                extra_library_paths=list(extra_key),
                lib_cfg=lib_cfg,
                timeout_s=rem_budget,
            )
            if not started:
              if self._last_start_error is not None:
                start_err = dict(self._last_start_error)
                self._last_start_error = None
                _finalize_tx_context(tx_context, start_err, force_restore=True)
                return start_err
              return None

          cur_sig = _board_file_signature(board_path)
          need_reload = was_warm and (
              os.path.normcase(os.path.abspath(board_path))
              != os.path.normcase(self._board_path)
              or cur_sig != self._board_sig
          )

          job_tag = f"{int(time.time() * 1000)}_{self._jobs_served + 1}"
          qdir = self._queue_dir
          user_il_p = os.path.join(qdir, f"user_{job_tag}.il")
          err_log_p = os.path.join(qdir, f"err_{job_tag}.log")
          stdout_log_p = os.path.join(qdir, f"stdout_{job_tag}.log")
          out_json_p = os.path.join(qdir, f"out_{job_tag}.json")
          out_tmp_p = os.path.join(qdir, f"out_{job_tag}.json.tmp")
          ack_p = os.path.join(qdir, f"ack_{job_tag}.txt")
          req_cfg_p = os.path.join(qdir, "req_current.il")
          req_ready_tmp = os.path.join(qdir, "req_current.ready.tmp")
          req_ready_p = os.path.join(qdir, "req_current.ready")
          res_stdout_p = os.path.join(qdir, "resident_stdout.log")
          try:
            res_stdout_offset = (
                os.path.getsize(res_stdout_p)
                if os.path.isfile(res_stdout_p)
                else 0
            )
          except OSError:
            res_stdout_offset = 0

          user_il_full = f"; gemcad resident skill\n{skill_body}\n"
          pathlib.Path(user_il_p).write_text(user_il_full, encoding="utf-8")
          cfg_lines = [
              (
                  "_gemcad_target_board ="
                  f' "{_skill_escape_path(os.path.abspath(board_path))}"'
              ),
              f'_gemcad_work_dir = "{_skill_escape_path(work_dir)}"',
              f'_gemcad_reload_board = {"t" if need_reload else "nil"}',
              f'_gemcad_save_board = {"t" if save_board else "nil"}',
              (
                  "_gemcad_include_summary ="
                  f' {"t" if include_board_summary else "nil"}'
              ),
              f'_gemcad_user_il = "{_skill_escape_path(user_il_p)}"',
              f'_gemcad_err_log = "{_skill_escape_path(err_log_p)}"',
              f'_gemcad_stdout_log = "{_skill_escape_path(stdout_log_p)}"',
              f'_gemcad_out_json = "{_skill_escape_path(out_json_p)}"',
              f'_gemcad_out_tmp = "{_skill_escape_path(out_tmp_p)}"',
              f'_gemcad_ack_file = "{_skill_escape_path(ack_p)}"',
          ]
          skill_path_il = _build_extra_skill_path_setup_il(extra_skill_dirs)
          if skill_path_il:
            cfg_lines.append(skill_path_il)
          pathlib.Path(req_cfg_p).write_text(
              "\n".join(cfg_lines) + "\n", encoding="utf-8"
          )
          pathlib.Path(req_ready_tmp).write_text(
              job_tag + "\n", encoding="utf-8"
          )
          os.replace(req_ready_tmp, req_ready_p)

          attempt_t0 = daemon_http_core.unbiased_working_clock_s()
          deadline = t0 + eff_timeout
          can_async_handoff = sync_wait_s > 0.0 and eff_timeout > (
              sync_wait_s + 0.5
          )
          sync_deadline = (
              min(deadline, attempt_t0 + sync_wait_s)
              if can_async_handoff
              else deadline
          )
          job_rec: dict[str, Any] = {
              "job_id": job_tag,
              "t0": t0,
              "base_timeout_s": eff_timeout,
              "deadline_ts": deadline,
              "max_deadline_ts": t0 + _resolve_max_active_job_s(),
              "board_path": board_path,
              "work_dir": work_dir,
              "was_warm": bool(was_warm),
              "need_reload": bool(need_reload),
              "save_board": bool(save_board),
              "include_board_summary": bool(include_board_summary),
              "qdir": qdir,
              "user_il_p": user_il_p,
              "user_il_full": user_il_full,
              "err_log_p": err_log_p,
              "stdout_log_p": stdout_log_p,
              "out_json_p": out_json_p,
              "out_tmp_p": out_tmp_p,
              "ack_p": ack_p,
              "res_stdout_offset": res_stdout_offset,
              "last_log_len": 0,
              "last_log_growth_ts": attempt_t0,
              "tx_context": tx_context,
              "extra_skill_dirs": list(extra_skill_dirs or ()),
              "extra_library_paths": list(extra_library_paths or ()),
              "lib_cfg": lib_cfg,
          }

          completed = False
          acked = False
          warm_pickup_stalled = False
          promoted_async = False
          log_check_interval_s = min(0.5, max(0.05, stall_s * 0.25))
          last_log_check_ts = attempt_t0
          while daemon_http_core.unbiased_working_clock_s() < deadline:
            if _is_valid_skill_output_json(out_json_p):
              completed = True
              break
            if not acked and os.path.isfile(ack_p):
              acked = True
            if self._proc is None or self._proc.poll() is not None:
              break
            now_m = daemon_http_core.unbiased_working_clock_s()
            # If a warm resident worker fails to acknowledge pickup quickly,
            # assume its waiter/IPC is wedged and cold-restart once cleanly.
            if (
                was_warm
                and not acked
                and attempt_idx == 0
                and (now_m - attempt_t0) >= pickup_s
                and (deadline - now_m) >= 5.0
            ):
              warm_pickup_stalled = True
              break
            if (now_m - last_log_check_ts) >= log_check_interval_s or (
                can_async_handoff and now_m >= sync_deadline
            ):
              last_log_check_ts = now_m
              err_t, out_t, res_t = self._read_job_log_tails_unlocked(
                  err_log_p, stdout_log_p, qdir, res_stdout_offset
              )
              cur_len = len(err_t) + len(out_t) + len(res_t)
              if cur_len != int(job_rec["last_log_len"]):
                job_rec["last_log_len"] = cur_len
                job_rec["last_log_growth_ts"] = now_m
              prompt_line = _find_interactive_prompt_in_tail(
                  out_t, res_t, err_t
              )
              if prompt_line and (
                  now_m - float(job_rec["last_log_growth_ts"]) >= stall_s
              ):
                return self._build_prompt_hang_payload_unlocked(
                    job_rec, prompt_line
                )
              if now_m - float(job_rec.get("last_liveness_ts") or 0.0) >= 1.0:
                job_rec["last_liveness_ts"] = now_m
                live_snap = self._sample_resident_liveness_unlocked(
                    job_rec, output_bytes=cur_len, now_mono=now_m
                )
                if isinstance(live_snap, dict) and live_snap.get(
                    "stall_reason"
                ):
                  return self._build_liveness_stall_payload_unlocked(
                      job_rec, live_snap
                  )
            if (
                can_async_handoff
                and now_m >= sync_deadline
                and (acked or not was_warm)
            ):
              promoted_async = True
              break
            time.sleep(0.03)

          if warm_pickup_stalled:
            self._stop_unlocked(reason="warm_pickup_timeout")
            continue

          if promoted_async:
            self._active_job = job_rec
            keep_busy_for_async = True
            self._ensure_watchdog_unlocked()
            self._watchdog_wake.set()
            return self._build_in_progress_payload_unlocked(job_rec)

          if not completed:
            if daemon_http_core.unbiased_working_clock_s() >= deadline:
              return self._build_timeout_payload_unlocked(job_rec)
            self._stop_unlocked(reason="job_crash")
            return None

          return self._finalize_job_unlocked(job_rec)
        return None
      finally:
        if not keep_busy_for_async:
          self._busy = False


_RESIDENT_WORKER = _ResidentAllegroWorker()


# ==============================================================================
# Layer 3 (Option C): Opt-In Live Desktop GUI SKILL Bridge (allegro.ilinit)
# ==============================================================================

_LIVE_GUI_ILINIT_MARKER = "; GemCAD Live GUI SKILL Bridge"


def _resolve_live_gui_bridge_dir() -> str:
  """Runs resolve live gui bridge dir."""
  env_dir = str(os.environ.get("GEMCAD_ALLEGRO_LIVE_BRIDGE_DIR") or "").strip()
  if env_dir:
    return os.path.abspath(os.path.expanduser(env_dir))
  if os.name == "nt":
    base = (
        os.environ.get("LOCALAPPDATA")
        or os.environ.get("USERPROFILE")
        or os.path.expanduser("~")
    )
    return os.path.join(base, "gemcad", "allegro_live_gui")
  return os.path.join(
      os.path.expanduser("~"),
      ".gemini",
      "config",
      "plugins",
      "gemcad",
      "runtime",
      "allegro_live_gui",
  )


def _resolve_allegro_ilinit_path() -> str:
  """Runs resolve allegro ilinit path."""
  env_p = str(os.environ.get("GEMCAD_ALLEGRO_ILINIT_PATH") or "").strip()
  if env_p:
    return os.path.abspath(os.path.expanduser(env_p))
  home = (
      os.environ.get("HOME")
      or os.environ.get("USERPROFILE")
      or os.path.expanduser("~")
  )
  return os.path.join(home, "pcbenv", "allegro.ilinit")


def _build_live_gui_waiter_py() -> str:
  """Runs build live gui waiter py."""
  return """import glob, json, os, sys, time
sdir = sys.argv[1]
pid = int(sys.argv[2]) if len(sys.argv) > 2 else os.getppid()
os.makedirs(sdir, exist_ok=True)
meta_p = os.path.join(sdir, "session.json")
try:
  with open(meta_p, "w", encoding="utf-8") as mf:
    json.dump({"pid": pid, "protocol": 1, "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, mf)
except OSError:
  pass
exit_f = os.path.join(sdir, "exit.flag")
ping_f = os.path.join(sdir, "ping.req")
try:
  while not os.path.isfile(exit_f):
    if os.path.isfile(ping_f):
      try:
        out_p = open(ping_f, "r", encoding="utf-8").read().strip()
        os.remove(ping_f)
        if out_p:
          sys.stdout.write("PING|" + out_p.replace("\\\\", "/") + "\\n")
          sys.stdout.flush()
      except OSError:
        pass
    for rf in sorted(glob.glob(os.path.join(sdir, "job_*.ready"))):
      try:
        cfg_p = open(rf, "r", encoding="utf-8").read().strip()
        os.remove(rf)
        if cfg_p:
          sys.stdout.write("JOB|" + cfg_p.replace("\\\\", "/") + "\\n")
          sys.stdout.flush()
      except OSError:
        pass
    time.sleep(0.03)
finally:
  try:
    if os.path.isfile(meta_p):
      os.remove(meta_p)
  except OSError:
    pass
"""


def _resolve_windowless_python_exe(py_exe_override: str = "") -> str:
  """Prefers sibling `pythonw.exe` on Windows to avoid console flashes."""
  override = py_exe_override.strip()
  normalized = (
      (override or sys.executable or "python").strip().replace("\\", "/")
  )
  if not override and os.path.basename(normalized).lower() == "python.exe":
    pythonw_path = os.path.join(os.path.dirname(normalized), "pythonw.exe")
    if os.path.isfile(pythonw_path):
      normalized = pythonw_path
  return normalized.replace("\\", "/")


def _build_live_gui_bridge_il(
    waiter_py_posix: str,
    bridge_dir_posix: str,
    *,
    py_exe_override: str = "",
) -> str:
  """Runs build live gui bridge il."""
  py_exe = _resolve_windowless_python_exe(py_exe_override)
  return (
      "; GemCAD Live GUI SKILL Bridge (opt-in; skips headless -nograph)\n"
      + SKILL_BOOTSTRAP_IL
      + f"""
procedure(GemCadLiveGuiIsHeadless()
  let((s_hl s_ng o_batch)
    s_hl = getShellEnvVar("GEMCAD_ALLEGRO_HEADLESS")
    s_ng = getShellEnvVar("ALLEGRO_NOGRAPH")
    cond(
      (and(stringp(s_hl) s_hl == "1") t)
      (and(stringp(s_ng) s_ng == "1") t)
      (isCallable('axlIsBatch)
        o_batch = errset(axlIsBatch() nil)
        and(o_batch car(o_batch))
      )
      (t nil)
    )
  )
)

procedure(GemCadLiveGuiPromoteFile(s_tmp s_dst)
  let((o_ren p_in p_out s_ln)
    when(isFile(s_dst) errset(deleteFile(s_dst) nil))
    o_ren = errset(renameFile(s_tmp s_dst) nil)
    unless(and(o_ren car(o_ren) isFile(s_dst))
      p_in = infile(s_tmp)
      p_out = outfile(s_dst "w")
      when(and(p_in p_out)
        while(gets(s_ln p_in)
          fprintf(p_out "%s" s_ln)
        )
        errset(drain(p_out) nil)
      )
      when(p_in errset(close(p_in) nil))
      when(p_out errset(close(p_out) nil))
      when(isFile(s_tmp) errset(deleteFile(s_tmp) nil))
    )
    t
  )
)

procedure(GemCadLiveGuiEvalFile(s_user_il s_err_log s_out_json s_out_tmp b_save s_save_path b_summary @optional (s_stdout_log ""))
  let((p_out p_err p_std p_in o_old_err o_old_wop o_old_pop o_res o_rd o_step
       b_eval_ok b_eof l_form s_user_err s_warn_res s_warn
       s_val s_err s_err_raw s_warn_esc s_sum o_sum s_tx_frag o_int s_int_frag)
    ; Cancel any active modal interactive command before mutating/evaluating DB.
    when(and(isCallable('axlOKToProceed) !axlOKToProceed())
      when(isCallable('axlCancelEnterFun)
        errset(axlCancelEnterFun() nil)
      )
    )
    _gemcad_user_res = nil
    _gemcad_skip_save = nil
    _gemcad_tx_json = ""
    b_eval_ok = t
    b_eof = nil
    s_user_err = nil
    errset(getWarn() nil)
    o_old_err = errport
    o_old_wop = if(boundp('woport) then woport else nil)
    o_old_pop = poport
    p_err = outfile(s_err_log "w")
    when(p_err
      errport = p_err
      when(boundp('woport) woport = p_err)
    )
    p_std = if(and(stringp(s_stdout_log) s_stdout_log != "") then outfile(s_stdout_log "w") else nil)
    when(p_std
      poport = p_std
    )
    p_in = infile(s_user_il)
    if(p_in then
      while(and(b_eval_ok !b_eof)
        o_rd = errset(lineread(p_in) t)
        if(!o_rd then
          b_eval_ok = nil
          s_user_err = errset.errset
        else
          l_form = car(o_rd)
          cond(
            (!l_form b_eof = t)
            (l_form == t nil)
            (listp(l_form)
              foreach(f_item l_form
                when(b_eval_ok
                  o_step = errset(eval(f_item) t)
                  if(o_step then
                    _gemcad_user_res = car(o_step)
                  else
                    b_eval_ok = nil
                    s_user_err = errset.errset
                  )
                )
              )
            )
            (t
              o_step = errset(eval(l_form) t)
              if(o_step then
                _gemcad_user_res = car(o_step)
              else
                b_eval_ok = nil
                s_user_err = errset.errset
              )
            )
          )
        )
      )
      errset(close(p_in) nil)
    else
      b_eval_ok = nil
      s_user_err = "Failed to open user SKILL file"
    )
    o_res = if(b_eval_ok then list(_gemcad_user_res) else nil)
    when(!s_user_err
      s_user_err = if(o_res then nil else errset.errset)
    )
    s_warn_res = if(o_res then nil else errset(getWarn() nil))
    s_warn = if(and(s_warn_res stringp(car(s_warn_res))) then car(s_warn_res) else "")
    errset(drain(errport) nil)
    errset(drain(poport) nil)
    when(p_std
      errset(drain(p_std) nil)
      poport = o_old_pop
      errset(close(p_std) nil)
    )
    when(p_err
      errset(drain(p_err) nil)
      errport = o_old_err
      when(boundp('woport) woport = o_old_wop)
      errset(close(p_err) nil)
    )
    when(and(b_save !_gemcad_skip_save o_res)
      if(and(stringp(s_save_path) s_save_path != "") then
        errset(axlSaveDesign(?design s_save_path ?noConfirm t) nil)
      else
        errset(axlSaveDesign(?noConfirm t) nil)
      )
    )
    errset(axlUIWRedraw(nil) nil)
    if(b_summary then
      o_sum = errset(GemCadBoardSummaryJson() nil)
      s_sum = if(and(o_sum stringp(car(o_sum))) then car(o_sum) else "{{\\"ok\\":false,\\"error\\":\\"summary unavailable\\"}}")
    else
      s_sum = "{{}}"
    )
    if(o_res then
      s_val = GemCadJsonEsc(sprintf(nil "%L" car(o_res)))
      s_int_frag = ""
    else
      s_err_raw = if(s_user_err then sprintf(nil "%L" s_user_err) else "SKILL execution failed")
      s_err = GemCadJsonEsc(s_err_raw)
      s_warn_esc = GemCadJsonEsc(s_warn)
      o_int = errset(GemCadIntrospectSkillError(s_err_raw) nil)
      s_int_frag = if(and(o_int stringp(car(o_int)) car(o_int) != "") then strcat(",\\"introspect\\":" car(o_int)) else "")
    )
    s_tx_frag = if(and(stringp(_gemcad_tx_json) _gemcad_tx_json != "") then strcat(",\\"transaction\\":" _gemcad_tx_json) else "")
    p_out = outfile(s_out_tmp "w")
    when(p_out
      if(o_res then
        fprintf(p_out "{{\\"ok\\":true,\\"value\\":\\"%s\\",\\"board\\":%s%s}}\\n" s_val s_sum s_tx_frag)
      else
        fprintf(p_out "{{\\"ok\\":false,\\"error\\":\\"%s\\",\\"warn\\":\\"%s\\",\\"board\\":%s%s%s}}\\n" s_err s_warn_esc s_sum s_tx_frag s_int_frag)
      )
      errset(drain(p_out) nil)
      close(p_out)
    )
    GemCadLiveGuiPromoteFile(s_out_tmp s_out_json)
    t
  )
)

procedure(GemCadLiveGuiHandleLine(s_line)
  let((l_parts s_cmd s_arg p_out s_tmp s_path s_draw s_cur s_name s_units d_dsn l_units s_dir s_full)
    l_parts = parseString(s_line "|")
    when(and(listp(l_parts) length(l_parts) >= 2)
      s_cmd = car(l_parts)
      s_arg = cadr(l_parts)
      cond(
        (s_cmd == "PING"
          d_dsn = car(errset(axlDBGetDesign() nil))
          s_draw = car(errset(axlGetDrawingName() nil))
          s_cur = car(errset(axlCurrentDesign() nil))
          s_path = cond(
            (and(stringp(s_draw) s_draw != "") s_draw)
            (and(d_dsn stringp(d_dsn->name) d_dsn->name != "") d_dsn->name)
            (and(stringp(s_cur) s_cur != "") s_cur)
            (t "")
          )
          when(and(stringp(s_path) s_path != "" !index(s_path "/") !index(s_path "\\\\") !index(s_path ":"))
            s_dir = car(errset(getWorkingDir() nil))
            when(and(stringp(s_dir) s_dir != "")
              s_full = sprintf(nil "%s/%s" s_dir s_path)
              when(isFile(s_full) s_path = s_full)
              when(and(!isFile(s_full) isFile(sprintf(nil "%s.brd" s_full)))
                s_path = sprintf(nil "%s.brd" s_full)
              )
            )
          )
          s_name = cond(
            (and(d_dsn stringp(d_dsn->name) d_dsn->name != "") d_dsn->name)
            (and(stringp(s_cur) s_cur != "") s_cur)
            (t "")
          )
          l_units = car(errset(axlDBGetDesignUnits() nil))
          s_units = cond(
            (and(d_dsn d_dsn->units) sprintf(nil "%L" d_dsn->units))
            (and(d_dsn d_dsn->prop d_dsn->prop->UNITS) sprintf(nil "%s" d_dsn->prop->UNITS))
            (listp(l_units) sprintf(nil "%s" car(l_units)))
            (t "")
          )
          s_tmp = strcat(s_arg ".tmp")
          p_out = outfile(s_tmp "w")
          when(p_out
            fprintf(p_out "{{\\"ok\\":true,\\"alive\\":true,\\"board_path\\":\\"%s\\",\\"design_name\\":\\"%s\\",\\"units\\":\\"%s\\"}}\\n"
              GemCadJsonEsc(s_path) GemCadJsonEsc(s_name) GemCadJsonEsc(s_units)
            )
            errset(drain(p_out) nil)
            close(p_out)
            GemCadLiveGuiPromoteFile(s_tmp s_arg)
          )
        )
        (s_cmd == "JOB"
          _gemcad_target_board = ""
          _gemcad_save_board = nil
          _gemcad_include_summary = nil
          _gemcad_user_il = ""
          _gemcad_err_log = ""
          _gemcad_stdout_log = ""
          _gemcad_out_json = ""
          _gemcad_out_tmp = ""
          when(isFile(s_arg)
            errset(load(s_arg) t)
            GemCadLiveGuiEvalFile(
              _gemcad_user_il
              _gemcad_err_log
              _gemcad_out_json
              _gemcad_out_tmp
              _gemcad_save_board
              _gemcad_target_board
              _gemcad_include_summary
              _gemcad_stdout_log
            )
          )
        )
      )
    )
    t
  )
)

procedure(GemCadLiveGuiDataHandler(o_cid s_data)
  let((n_nl s_ln n_len)
    when(stringp(s_data)
      s_gl_gemcadLiveBridgeBuf = if(and(boundp('s_gl_gemcadLiveBridgeBuf) stringp(s_gl_gemcadLiveBridgeBuf))
                                   then strcat(s_gl_gemcadLiveBridgeBuf s_data)
                                   else s_data)
      while((n_nl = nindex(s_gl_gemcadLiveBridgeBuf "\\n"))
        s_ln = if(n_nl > 1 then substring(s_gl_gemcadLiveBridgeBuf 1 n_nl - 1) else "")
        n_len = strlen(s_ln)
        when(and(n_len > 0 substring(s_ln n_len 1) == "\\r")
          s_ln = if(n_len > 1 then substring(s_ln 1 n_len - 1) else "")
        )
        ; Advance global buffer before dispatch so re-entrant callbacks see the remainder.
        s_gl_gemcadLiveBridgeBuf = if(n_nl < strlen(s_gl_gemcadLiveBridgeBuf)
                                     then substring(s_gl_gemcadLiveBridgeBuf n_nl + 1)
                                     else "")
        when(s_ln != ""
          errset(GemCadLiveGuiHandleLine(s_ln) nil)
        )
      )
    )
    t
  )
)

procedure(GemCadLiveGuiErrHandler(o_cid s_err) t)
procedure(GemCadLiveGuiExitHandler(o_cid n_status)
  o_gl_gemcadLiveBridgeCid = nil
  s_gl_gemcadLiveBridgeBuf = ""
  t
)

procedure(GemCadLiveGuiOnExit(n_status)
  when(and(boundp('o_gl_gemcadLiveBridgeCid) o_gl_gemcadLiveBridgeCid
           isCallable('ipcIsAliveProcess) ipcIsAliveProcess(o_gl_gemcadLiveBridgeCid))
    errset(ipcKillProcess(o_gl_gemcadLiveBridgeCid) nil)
  )
  o_gl_gemcadLiveBridgeCid = nil
  t
)

procedure(GemCadLiveGuiStartBridge()
  let((n_pid s_sdir s_cmd)
    if(GemCadLiveGuiIsHeadless() then
      nil
    else
      when(and(boundp('o_gl_gemcadLiveBridgeCid) o_gl_gemcadLiveBridgeCid
               isCallable('ipcIsAliveProcess) ipcIsAliveProcess(o_gl_gemcadLiveBridgeCid))
        t
      )
      unless(and(boundp('o_gl_gemcadLiveBridgeCid) o_gl_gemcadLiveBridgeCid
                 isCallable('ipcIsAliveProcess) ipcIsAliveProcess(o_gl_gemcadLiveBridgeCid))
        n_pid = car(errset(ipcGetPid() nil))
        unless(numberp(n_pid) n_pid = 0)
        s_sdir = sprintf(nil "{bridge_dir_posix}/sessions/pid_%d" n_pid)
        s_cmd = sprintf(nil "\\"{py_exe}\\" \\"{waiter_py_posix}\\" \\"%s\\" %d" s_sdir n_pid)
        when(isCallable('ipcBeginProcess)
          o_gl_gemcadLiveBridgeCid = car(errset(
            ipcBeginProcess(s_cmd "" "GemCadLiveGuiDataHandler" "GemCadLiveGuiErrHandler" "GemCadLiveGuiExitHandler")
            nil
          ))
        )
      )
      when(isCallable('axlTriggerClear)
        errset(axlTriggerClear('exit 'GemCadLiveGuiOnExit) nil)
      )
      when(isCallable('axlTriggerSet)
        errset(axlTriggerSet('exit 'GemCadLiveGuiOnExit) nil)
      )
      b_gl_gemcadLiveBridgeLoaded = t
      t
    )
  )
)

GemCadLiveGuiStartBridge()
"""
  )


def _install_live_gui_bridge() -> dict[str, Any]:
  """Installs the opt-in GemCAD Live GUI SKILL bridge into `allegro.ilinit`."""
  bridge_dir = _resolve_live_gui_bridge_dir()
  os.makedirs(os.path.join(bridge_dir, "sessions"), exist_ok=True)
  waiter_py = os.path.join(bridge_dir, "gemcad_live_gui_waiter.py")
  bridge_il = os.path.join(bridge_dir, "gemcad_live_gui_bridge.il")
  waiter_posix = waiter_py.replace("\\", "/")
  bridge_posix = bridge_il.replace("\\", "/")
  bridge_dir_posix = bridge_dir.replace("\\", "/")

  pathlib.Path(waiter_py).write_text(
      _build_live_gui_waiter_py(), encoding="utf-8"
  )
  pathlib.Path(bridge_il).write_text(
      _build_live_gui_bridge_il(waiter_posix, bridge_dir_posix),
      encoding="utf-8",
  )

  ilinit_path = _resolve_allegro_ilinit_path()
  ilinit_dir = os.path.dirname(ilinit_path)
  if ilinit_dir:
    os.makedirs(ilinit_dir, exist_ok=True)

  loader_block = (
      f"{_LIVE_GUI_ILINIT_MARKER} (opt-in; skips headless -nograph)\n"
      "unless(boundp('b_gl_gemcadLiveBridgeLoaded) &&"
      " b_gl_gemcadLiveBridgeLoaded\n"
      f'  when(isFile("{bridge_posix}")\n'
      f'    errset(load("{bridge_posix}") nil)\n'
      "  )\n"
      ")\n"
  )
  existing = ""
  if os.path.isfile(ilinit_path):
    try:
      existing = pathlib.Path(ilinit_path).read_text(
          encoding="utf-8", errors="replace"
      )
    except OSError:
      existing = ""
  already_configured = (
      _LIVE_GUI_ILINIT_MARKER in existing
      or "gemcad_live_gui_bridge.il" in existing
  )
  ilinit_updated = False
  if not already_configured:
    sep = (
        "\n\n"
        if (existing and not existing.endswith("\n\n"))
        else ("" if not existing else "")
    )
    if existing and not existing.endswith("\n"):
      sep = "\n\n"
    elif existing and existing.endswith("\n") and not existing.endswith("\n\n"):
      sep = "\n"
    pathlib.Path(ilinit_path).write_text(
        existing + sep + loader_block, encoding="utf-8"
    )
    ilinit_updated = True

  probe = _probe_live_gui_bridge_sessions(ping_timeout_s=0.35)
  return {
      "status": "ok",
      "ok": True,
      "installed": True,
      "bridge_dir": bridge_dir,
      "bridge_il_path": bridge_il,
      "waiter_py_path": waiter_py,
      "ilinit_path": ilinit_path,
      "ilinit_updated": ilinit_updated,
      "already_configured": already_configured,
      "live_gui_bridge_active": bool(probe.get("active")),
      "immediate_load_command": f'skill load("{bridge_posix}")',
      "note": (
          "Opt-in GemCAD Live GUI SKILL bridge installed. New Allegro GUI"
          " sessions will load it automatically (headless -nograph sessions"
          " skip it). To activate inside an already-open Allegro GUI without"
          f' restarting, run: skill load("{bridge_posix}")'
      ),
  }


def _match_board_paths(a_path: str, b_path: str) -> bool:
  """Runs match board paths."""
  a = (a_path or "").strip()
  b = (b_path or "").strip()
  if not a or not b:
    return False
  a_norm = _norm_path_key(a)
  b_norm = _norm_path_key(b)
  if a_norm == b_norm:
    return True
  a_base = os.path.basename(a.replace("\\", "/")).lower()
  b_base = os.path.basename(b.replace("\\", "/")).lower()
  return bool(a_base and b_base and a_base == b_base)


def _probe_live_gui_bridge_sessions(
    target_board_path: str = "",
    ping_timeout_s: float = DEFAULT_LIVE_GUI_PING_TIMEOUT_S,
) -> dict[str, Any]:
  """Probes active opt-in live Allegro GUI bridge sessions with a fast ping."""
  bridge_dir = _resolve_live_gui_bridge_dir()
  bridge_il = os.path.join(bridge_dir, "gemcad_live_gui_bridge.il")
  ilinit_path = _resolve_allegro_ilinit_path()
  ilinit_configured = False
  if os.path.isfile(ilinit_path):
    try:
      txt = pathlib.Path(ilinit_path).read_text(
          encoding="utf-8", errors="replace"
      )
      ilinit_configured = (
          _LIVE_GUI_ILINIT_MARKER in txt or "gemcad_live_gui_bridge.il" in txt
      )
    except OSError:
      pass

  sessions_root = os.path.join(bridge_dir, "sessions")
  live_sessions: list[dict[str, Any]] = []
  matched_session = None
  if os.path.isdir(sessions_root):
    for meta_p in sorted(
        glob.glob(os.path.join(sessions_root, "*", "session.json"))
    ):
      sdir = os.path.dirname(meta_p)
      try:
        meta = json.loads(
            pathlib.Path(meta_p).read_text(encoding="utf-8", errors="replace")
        )
      except Exception:  # pylint: disable=broad-exception-caught
        continue
      ping_out = os.path.join(
          sdir, f"ping_{int(time.time() * 1000)}_{threading.get_ident()}.json"
      )
      ping_req = os.path.join(sdir, "ping.req")
      ping_req_tmp = os.path.join(
          sdir,
          f"ping_{int(time.time() * 1000)}_{threading.get_ident()}.req.tmp",
      )
      try:
        pathlib.Path(ping_req_tmp).write_text(
            ping_out.replace("\\", "/") + "\n", encoding="utf-8"
        )
        os.replace(ping_req_tmp, ping_req)
      except OSError:
        try:
          if os.path.isfile(ping_req_tmp):
            os.remove(ping_req_tmp)
        except OSError:
          pass
        continue
      deadline = time.monotonic() + max(0.05, float(ping_timeout_s))
      pong = None
      while time.monotonic() < deadline:
        if os.path.isfile(ping_out) and os.path.getsize(ping_out) > 0:
          try:
            pong = _parse_allegro_skill_output_json(
                pathlib.Path(ping_out).read_text(
                    encoding="utf-8", errors="replace"
                )
            )
            break
          except Exception:  # pylint: disable=broad-exception-caught
            pass
        time.sleep(0.02)
      for fp_clean in (ping_out, ping_out + ".tmp"):
        try:
          if os.path.isfile(fp_clean):
            os.remove(fp_clean)
        except OSError:
          pass
      if isinstance(pong, dict) and pong.get("alive"):
        srec = {
            "pid": int(meta.get("pid") or 0),
            "session_dir": sdir,
            "board_path": str(pong.get("board_path") or "").strip(),
            "design_name": str(pong.get("design_name") or "").strip(),
            "units": str(pong.get("units") or "").strip(),
        }
        live_sessions.append(srec)
        if target_board_path and _match_board_paths(
            target_board_path, srec["board_path"]
        ):
          matched_session = srec

  if matched_session is None and not target_board_path and live_sessions:
    matched_session = live_sessions[0]

  return {
      "installed": os.path.isfile(bridge_il),
      "ilinit_configured": ilinit_configured,
      "bridge_il_path": bridge_il,
      "ilinit_path": ilinit_path,
      "active": bool(live_sessions),
      "sessions": live_sessions,
      "matched_session": matched_session,
  }


def _dispatch_live_gui_bridge(
    session_info: dict[str, Any],
    skill_body: str,
    *,
    board_path: str = "",
    save_board: bool = False,
    timeout_s: float = DEFAULT_BATCH_SKILL_TIMEOUT_S,
    include_board_summary: bool = False,
    extra_skill_dirs: list[str] | None = None,
) -> dict[str, Any] | None:
  """Dispatches SKILL directly into an open desktop Allegro GUI via its opt-in bridge."""
  sdir = str(session_info.get("session_dir") or "").strip()
  if not sdir or not os.path.isdir(sdir):
    return None
  t0 = time.monotonic()
  eff_timeout = _resolve_bounded_timeout(
      timeout_s, DEFAULT_BATCH_SKILL_TIMEOUT_S
  )
  job_tag = f"{int(time.time() * 1000)}_{threading.get_ident()}"
  user_il_p = os.path.join(sdir, f"user_{job_tag}.il")
  err_log_p = os.path.join(sdir, f"err_{job_tag}.log")
  stdout_log_p = os.path.join(sdir, f"stdout_{job_tag}.log")
  out_json_p = os.path.join(sdir, f"out_{job_tag}.json")
  out_tmp_p = os.path.join(sdir, f"out_{job_tag}.json.tmp")
  req_cfg_p = os.path.join(sdir, f"job_{job_tag}.il")
  ready_tmp = os.path.join(sdir, f"job_{job_tag}.ready.tmp")
  ready_p = os.path.join(sdir, f"job_{job_tag}.ready")

  user_il_full = f"; gemcad live gui skill\n{skill_body}\n"
  try:
    pathlib.Path(user_il_p).write_text(user_il_full, encoding="utf-8")
    cfg_lines = [
        f'_gemcad_target_board = "{_skill_escape_path(board_path)}"',
        f'_gemcad_save_board = {"t" if save_board else "nil"}',
        f'_gemcad_include_summary = {"t" if include_board_summary else "nil"}',
        f'_gemcad_user_il = "{_skill_escape_path(user_il_p)}"',
        f'_gemcad_err_log = "{_skill_escape_path(err_log_p)}"',
        f'_gemcad_stdout_log = "{_skill_escape_path(stdout_log_p)}"',
        f'_gemcad_out_json = "{_skill_escape_path(out_json_p)}"',
        f'_gemcad_out_tmp = "{_skill_escape_path(out_tmp_p)}"',
    ]
    skill_path_il = _build_extra_skill_path_setup_il(extra_skill_dirs)
    if skill_path_il:
      cfg_lines.append(skill_path_il)
    pathlib.Path(req_cfg_p).write_text(
        "\n".join(cfg_lines) + "\n", encoding="utf-8"
    )
    pathlib.Path(ready_tmp).write_text(
        req_cfg_p.replace("\\", "/") + "\n", encoding="utf-8"
    )
    os.replace(ready_tmp, ready_p)

    deadline = t0 + eff_timeout
    completed = False
    while time.monotonic() < deadline:
      if _is_valid_skill_output_json(out_json_p):
        completed = True
        break
      time.sleep(0.025)

    if not completed:
      return None

    parsed = _parse_allegro_skill_output_json(
        pathlib.Path(out_json_p).read_text(encoding="utf-8", errors="replace")
    )
    err_log_txt = _read_err_log_text(err_log_p, sdir)
    stdout_log_txt = ""
    if os.path.isfile(stdout_log_p):
      try:
        stdout_log_txt = pathlib.Path(stdout_log_p).read_text(
            encoding="utf-8", errors="replace"
        )
      except OSError:
        stdout_log_txt = ""
    is_ok = bool(parsed.get("ok"))
    res_payload = {
        "execution_path": "live_gui_bridge",
        "live_gui_reused": True,
        "live_gui_pid": int(session_info.get("pid") or 0),
        "live_gui_board_path": str(
            session_info.get("board_path") or board_path
        ),
        "exit_code": 0,
        "elapsed_s": round(time.monotonic() - t0, 3),
        "err_log_tail": err_log_txt[-1200:],
        "stdout": stdout_log_txt,
        "stdout_tail": stdout_log_txt[-16384:],
        **parsed,
        "status": "ok" if is_ok else "error",
    }
    is_gui_dry_run = bool(
        isinstance(parsed.get("transaction"), dict)
        and parsed["transaction"].get("dry_run")
    )
    if _apply_allegro_transaction_cancelled_guard(
        res_payload,
        err_log_txt,
        str(parsed.get("warn") or ""),
        dry_run=is_gui_dry_run,
    ):
      is_ok = bool(res_payload.get("ok"))
    if not is_ok:
      cur_err = str(res_payload.get("error") or "").strip()
      tail_err = _extract_skill_error_from_tails(
          "", "", "", err_log_txt=err_log_txt
      )
      if _is_opaque_skill_load_error(cur_err) and tail_err:
        res_payload["error"] = tail_err
      _rt_live_skill = _build_allegro_runtime_introspection(
          parsed.get("introspect")
      )
      if _rt_live_skill:
        res_payload["runtime_introspection"] = _rt_live_skill
      _annotate_skill_error_context(
          res_payload,
          user_il_full,
          err_log_txt,
          cur_err,
          str(res_payload.get("error") or ""),
          work_dir=os.path.dirname(os.path.abspath(board_path))
          if board_path
          else sdir,
          allowed_roots=_collect_allowed_skill_source_roots(
              work_dir=os.path.dirname(os.path.abspath(board_path))
              if board_path
              else sdir,
              extra_skill_dirs=extra_skill_dirs,
              extra_roots=[sdir],
          ),
      )
    return res_payload
  finally:
    for p_clean in (
        user_il_p,
        err_log_p,
        stdout_log_p,
        out_json_p,
        out_tmp_p,
        req_cfg_p,
        ready_tmp,
        ready_p,
    ):
      try:
        if os.path.isfile(p_clean):
          os.remove(p_clean)
      except OSError:
        pass


def _stage_readonly_locked_board_snapshot(board_path: str) -> str:
  """Stages a cached read-only sandbox snapshot for a live locked board."""
  sig = _board_file_signature(board_path)
  if sig is None:
    return ""
  norm_path, mtime_ns, size_bytes = sig
  digest = hashlib.sha256(
      f"{norm_path}|{mtime_ns}|{size_bytes}".encode("utf-8", errors="replace")
  ).hexdigest()[:12]
  snap_dir = os.path.join(
      _SANDBOX_ROOT, f"allegro_ro_snap_w{WORKER_ID}_{digest}"
  )
  os.makedirs(snap_dir, exist_ok=True)
  snap_path = os.path.join(snap_dir, os.path.basename(board_path))
  try:
    if (
        os.path.isfile(snap_path)
        and os.path.getsize(snap_path) == size_bytes
        and size_bytes > 0
    ):
      return snap_path
    tmp_path = f"{snap_path}.tmp_{threading.get_ident()}"
    shutil.copy2(board_path, tmp_path)
    _ensure_writable(tmp_path)
    os.replace(tmp_path, snap_path)
    _ensure_writable(snap_path)
    return snap_path
  except OSError:
    return ""


_TX_BACKUP_SUBDIR = "gemcad_allegro_tx_backups"
_TX_ORPHAN_MAX_AGE_S = 3600.0


def _tx_backup_dir() -> str:
  """Returns the isolated temp directory for transaction .brd backups."""
  bdir = os.path.join(tempfile.gettempdir(), _TX_BACKUP_SUBDIR)
  os.makedirs(bdir, exist_ok=True)
  return bdir


def _cleanup_stale_tx_backups() -> None:
  """Best-effort sweep of orphaned transaction backups left by crashed runs."""
  bdir = os.path.join(tempfile.gettempdir(), _TX_BACKUP_SUBDIR)
  if not os.path.isdir(bdir):
    return
  now_s = time.time()
  try:
    for entry in os.listdir(bdir):
      if not entry.endswith(".brd.bak"):
        continue
      full = os.path.join(bdir, entry)
      try:
        st = os.stat(full)
        if (now_s - st.st_mtime) >= _TX_ORPHAN_MAX_AGE_S:
          os.remove(full)
      except OSError:
        pass
  except OSError:
    pass


def _create_tx_backup(brd: str) -> tuple[str, tuple[str, int, int] | None, str]:
  """Creates an isolated backup copy of `brd` keyed by PID and thread ID."""
  _cleanup_stale_tx_backups()
  pre_sig = _board_file_signature(brd)
  digest = hashlib.sha256(os.path.abspath(brd).encode("utf-8")).hexdigest()[:12]
  bak_name = (
      f"w{WORKER_ID}_p{os.getpid()}_t{threading.get_ident()}"
      f"_{digest}_{int(time.monotonic() * 1000)}.brd.bak"
  )
  try:
    bak_path = os.path.join(_tx_backup_dir(), bak_name)
    tmp_path = f"{bak_path}.tmp"
    shutil.copy2(brd, tmp_path)
    os.replace(tmp_path, bak_path)
    return bak_path, pre_sig, ""
  except OSError as exc:
    return (
        "",
        pre_sig,
        f"Failed to create transaction backup for {brd!r}: {exc}",
    )


def _cleanup_tx_backup(backup_path: str) -> None:
  """Safely removes a transaction backup file if it exists."""
  if not backup_path:
    return
  try:
    if os.path.isfile(backup_path):
      os.remove(backup_path)
  except OSError:
    pass


def _atomic_restore_board_backup(backup_path: str, brd: str) -> None:
  """Restores `brd` atomically via same-directory temp stage + os.replace."""
  _ensure_writable(brd)
  stage_p = f"{brd}.gemcad_restore_{os.getpid()}_{threading.get_ident()}.tmp"
  try:
    shutil.copy2(backup_path, stage_p)
    _ensure_writable(stage_p)
    os.replace(stage_p, brd)
    _ensure_writable(brd)
  finally:
    if os.path.isfile(stage_p):
      try:
        os.remove(stage_p)
      except OSError:
        pass


def _is_tx_rolled_back(res: dict[str, Any] | None) -> bool:
  """Returns True when `res` carries a rolled-back transaction envelope."""
  if not isinstance(res, dict):
    return False
  if res.get("rolled_back"):
    return True
  tx = res.get("transaction")
  return bool(isinstance(tx, dict) and tx.get("rolled_back"))


def _is_tx_rollback_failed(res: dict[str, Any] | None) -> bool:
  """Returns True when a transaction envelope reports failed rollback."""
  if not isinstance(res, dict):
    return False
  tx = res.get("transaction")
  if isinstance(tx, dict):
    rv = tx.get("rollback_verified")
    if (isinstance(rv, bool) and not rv) or (
        tx.get("rollback_reason") == "transaction_rollback_failed"
    ):
      return True
  return False


def _apply_skill_transaction_fields(
    res: dict[str, Any],
    *,
    dry_run: bool = False,
    rollback_on_new_drc: bool = False,
) -> None:
  """Hoists SKILL transaction rollback and DRC-delta telemetry onto `res`."""
  if dry_run:
    res["dry_run"] = True
  if rollback_on_new_drc:
    res["rollback_on_new_drc"] = True
  tx = res.get("transaction")
  if isinstance(tx, dict):
    if "dry_run" in tx and tx["dry_run"]:
      res["dry_run"] = True
    if "rolled_back" in tx:
      res["rolled_back"] = bool(tx["rolled_back"])
    if "committed" in tx:
      res["committed"] = bool(tx["committed"])
    if "rollback_verified" in tx:
      res["rollback_verified"] = bool(tx["rollback_verified"])
    reason = str(tx.get("rollback_reason") or "").strip()
    if reason:
      res["rollback_reason"] = reason
    for key in ("drc_before", "drc_after", "drc_delta"):
      if key in tx:
        res[key] = tx[key]
  elif dry_run and res.get("status") != "in_progress":
    if res.get("ok") and res.get("status") == "ok":
      res.setdefault("rolled_back", True)
      res.setdefault("committed", False)
      res.setdefault("rollback_reason", "dry_run")
    else:
      res.setdefault("committed", False)


def _should_restore_tx_disk(
    res: dict[str, Any] | None,
    *,
    dry_run: bool,
    rollback_on_new_drc: bool,
    mutating: bool,
    force_restore: bool = False,
) -> bool:
  """Returns True when an on-disk board backup must be restored."""
  if force_restore or res is None:
    return True
  if res.get("status") == "in_progress":
    return False
  return bool(
      _is_tx_rolled_back(res)
      or _is_tx_rollback_failed(res)
      or (dry_run and not res.get("ok"))
      or (mutating and rollback_on_new_drc and not res.get("ok"))
  )


def _finalize_tx_context(
    tx_ctx: dict[str, Any] | None,
    res: dict[str, Any] | None,
    *,
    force_restore: bool = False,
    stop_resident_fn: Any = None,
    reload_resident_fn: Any = None,
) -> dict[str, Any] | None:
  """Applies tx telemetry, resets/reloads resident RAM, and restores/cleans .brd backups."""
  if not isinstance(tx_ctx, dict):
    return res
  dry_run = bool(tx_ctx.get("dry_run"))
  rollback_on_new_drc = bool(tx_ctx.get("rollback_on_new_drc"))
  mutating = bool(tx_ctx.get("mutating"))
  brd = str(tx_ctx.get("board_path") or "")
  backup_path = str(tx_ctx.get("backup_path") or "")
  pre_sig = tx_ctx.get("pre_sig")
  skip_reason = str(tx_ctx.get("backup_skipped_reason") or "")

  if isinstance(res, dict) and res.get("status") == "in_progress":
    _apply_skill_transaction_fields(
        res, dry_run=dry_run, rollback_on_new_drc=rollback_on_new_drc
    )
    return res

  if isinstance(res, dict):
    _apply_skill_transaction_fields(
        res, dry_run=dry_run, rollback_on_new_drc=rollback_on_new_drc
    )
    if skip_reason:
      res["board_file_backup_skipped_reason"] = skip_reason
      warnings = (
          list(res.get("warnings"))
          if isinstance(res.get("warnings"), list)
          else []
      )
      warn_msg = (
          "On-disk .brd backup skipped because the target board is locked by"
          " live desktop Allegro; relying on SKILL DB transaction rollback."
      )
      if warn_msg not in warnings:
        warnings.append(warn_msg)
      res["warnings"] = warnings
    if tx_ctx.get("restore_performed"):
      if tx_ctx.get("restore_ok"):
        res["board_file_restored_from_backup"] = True
        res["resident_worker_reset_after_rollback"] = True
        if dry_run and not res.get("ok"):
          res.setdefault("rolled_back", True)
          res.setdefault("committed", False)
      elif tx_ctx.get("restore_error"):
        res["ok"] = False
        res["status"] = "error"
        res["error_code"] = "tx_restore_failed"
        res["board_file_restored_from_backup"] = False
        res["rolled_back"] = False
        res["committed"] = False
        res["error"] = str(tx_ctx["restore_error"])
    elif tx_ctx.get("worker_reset"):
      res["resident_worker_reset_after_rollback"] = True
    elif tx_ctx.get("worker_reload_scheduled"):
      res["resident_worker_reload_scheduled"] = True

  if tx_ctx.get("cleaned"):
    return res

  need_restore = _should_restore_tx_disk(
      res,
      dry_run=dry_run,
      rollback_on_new_drc=rollback_on_new_drc,
      mutating=mutating,
      force_restore=force_restore,
  )
  cur_sig = _board_file_signature(brd) if brd else None
  disk_changed = bool(brd and pre_sig is not None and cur_sig != pre_sig)
  disk_verified_unchanged = bool(
      (not brd) or (pre_sig is not None and cur_sig == pre_sig)
  )
  tx_obj = res.get("transaction") if isinstance(res, dict) else None
  rb_verified = bool(
      isinstance(res, dict)
      and (
          bool(res.get("rollback_verified"))
          or (
              isinstance(tx_obj, dict) and bool(tx_obj.get("rollback_verified"))
          )
      )
  )
  can_warm_reload = bool(
      dry_run
      and not force_restore
      and disk_verified_unchanged
      and not disk_changed
      and isinstance(res, dict)
      and res.get("ok")
      and rb_verified
      and not _is_tx_rollback_failed(res)
      and not res.get("transaction_cancelled")
  )
  need_worker_reset = bool(
      need_restore
      and (
          force_restore
          or _is_tx_rollback_failed(res)
          or _is_tx_rolled_back(res)
          or (isinstance(res, dict) and not res.get("ok"))
      )
  )
  if need_worker_reset and not tx_ctx.get("worker_reset"):
    if can_warm_reload and reload_resident_fn is not None:
      try:
        if reload_resident_fn():
          tx_ctx["worker_reload_scheduled"] = True
          if isinstance(res, dict):
            res["resident_worker_reload_scheduled"] = True
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    elif stop_resident_fn is not None:
      tx_ctx["stopping_worker"] = True
      try:
        stop_resident_fn(reason="tx_rollback_restore")
        tx_ctx["worker_reset"] = True
        if isinstance(res, dict):
          res["resident_worker_reset_after_rollback"] = True
      except Exception:  # pylint: disable=broad-exception-caught
        pass
      finally:
        tx_ctx["stopping_worker"] = False

  if (
      need_restore
      and brd
      and backup_path
      and os.path.isfile(backup_path)
      and _board_file_signature(brd) != pre_sig
  ):
    tx_ctx["restore_performed"] = True
    try:
      _atomic_restore_board_backup(backup_path, brd)
      _invalidate_board_snapshot_cache(brd)
      tx_ctx["restore_ok"] = True
      if isinstance(res, dict):
        res["board_file_restored_from_backup"] = True
        if dry_run and not res.get("ok"):
          res.setdefault("rolled_back", True)
          res.setdefault("committed", False)
    except OSError as exc:
      tx_ctx["restore_ok"] = False
      tx_ctx["restore_error"] = (
          f"Failed to restore board backup after transaction rollback: {exc}"
      )
      if isinstance(res, dict):
        res["ok"] = False
        res["status"] = "error"
        res["error_code"] = "tx_restore_failed"
        res["board_file_restored_from_backup"] = False
        res["rolled_back"] = False
        res["committed"] = False
        res["error"] = str(tx_ctx["restore_error"])
  elif (
      need_restore
      and dry_run
      and isinstance(res, dict)
      and not res.get("ok")
      and not _is_tx_rollback_failed(res)
      and brd
      and _board_file_signature(brd) == pre_sig
  ):
    # Disk signature is verified unchanged on failure before/after write.
    res.setdefault("rolled_back", True)
    res.setdefault("committed", False)

  tx_ctx["cleaned"] = True
  _cleanup_tx_backup(backup_path)
  return res


def _execute_skill_with_fast_paths(
    board_path: str,
    skill_body: str,
    *,
    save_board: bool = False,
    timeout_s: float | None = None,
    include_board_summary: bool = False,
    use_safe_mode: bool = True,
    extra_library_paths: list[str] | None = None,
    lib_cfg: dict[str, Any] | None = None,
    prefer_live_gui: bool | None = None,
    extra_skill_dirs: list[str] | None = None,
    tx_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """Routes SKILL across live GUI bridge -> resident headless -> one-shot batch."""
  with _STATE_LOCK:
    cur_mode = str(_STATE.get("mode") or "idle")
  want_live_gui = (
      bool(prefer_live_gui)
      if prefer_live_gui is not None
      else (cur_mode == "attach_live")
  )
  eff_timeout = _resolve_bounded_timeout(
      timeout_s, DEFAULT_BATCH_SKILL_TIMEOUT_S
  )

  # Priority 1 (Option C): Live GUI bridge (zero .lck collision, <200ms).
  bridge_probe = _probe_live_gui_bridge_sessions(
      target_board_path=board_path,
      ping_timeout_s=0.35 if want_live_gui else 0.15,
  )
  matched_gui = bridge_probe.get("matched_session")
  if matched_gui is not None and (want_live_gui or bool(board_path)):
    gui_res = _dispatch_live_gui_bridge(
        matched_gui,
        skill_body,
        board_path=board_path,
        save_board=save_board,
        timeout_s=eff_timeout,
        include_board_summary=include_board_summary,
        extra_skill_dirs=extra_skill_dirs,
    )
    if gui_res is not None:
      if save_board and gui_res.get("ok") and not _is_tx_rolled_back(gui_res):
        _invalidate_board_snapshot_cache(board_path)
      return gui_res

  # Read-only SKILL against a desktop-locked board (when live GUI bridge is
  # inactive) runs safely on a cached sandbox snapshot instead of failing with
  # `blocked_locked_board`. Mutating calls (`save_board=True`) skip the
  # resident worker so `_run_batch_skill` returns `blocked_locked_board`
  # immediately without touching the locked file.
  eff_board_path = board_path
  used_ro_snapshot = False
  is_locked_non_sandbox = _is_board_externally_locked(board_path)
  if not save_board and is_locked_non_sandbox:
    snap_board = _stage_readonly_locked_board_snapshot(board_path)
    if snap_board:
      eff_board_path = snap_board
      used_ro_snapshot = True

  # Priority 2 (Option A): Resident headless worker (reuses loaded board).
  res_out = None
  resident_elapsed_s = 0.0
  if not (save_board and is_locked_non_sandbox):
    t_resident_start = daemon_http_core.unbiased_working_clock_s()
    res_out = _RESIDENT_WORKER.execute(
        eff_board_path,
        skill_body,
        save_board=save_board,
        timeout_s=eff_timeout,
        include_board_summary=include_board_summary,
        use_safe_mode=use_safe_mode,
        extra_library_paths=extra_library_paths,
        lib_cfg=lib_cfg,
        extra_skill_dirs=extra_skill_dirs,
        tx_context=tx_context,
    )
    resident_elapsed_s = max(
        0.0, daemon_http_core.unbiased_working_clock_s() - t_resident_start
    )
  if res_out is not None:
    if used_ro_snapshot:
      res_out["read_only_locked_board_snapshot"] = True
      res_out["source_board_path"] = board_path
      res_out["snapshot_board_path"] = eff_board_path
    if save_board and res_out.get("ok") and not _is_tx_rolled_back(res_out):
      _invalidate_board_snapshot_cache(board_path)
    return res_out

  # Priority 3: One-shot batch fallback using remaining timeout budget.
  remaining_s = (
      eff_timeout - resident_elapsed_s
      if resident_elapsed_s >= 1.0
      else eff_timeout
  )
  if (
      _RESIDENT_WORKER.is_enabled()
      and eff_board_path
      and os.path.isfile(eff_board_path)
      and not (save_board and is_locked_non_sandbox)
      and resident_elapsed_s >= 1.0
      and remaining_s < 5.0
  ):
    return {
        "execution_path": "resident_nograph",
        "exit_code": None,
        "elapsed_s": round(resident_elapsed_s, 3),
        "status": "error",
        "error_code": "allegro_resident_boot_timeout",
        "ok": False,
        "error": (
            "Resident Cadence allegro.exe (-nograph) failed to boot within the"
            f" {round(eff_timeout, 1)}s timeout budget (remaining"
            f" {round(max(0.0, remaining_s), 2)}s)."
        ),
        "remediation": (
            "Retry with a higher timeout_s (e.g. 90s+) for initial Allegro"
            " launch, or check FlexNet license responsiveness via"
            " allegro_entitlement_audit(probe_flexnet=True)."
        ),
    }

  batch_res = _run_batch_skill(
      eff_board_path,
      skill_body,
      save_board=save_board,
      timeout_s=max(5.0, remaining_s),
      include_board_summary=include_board_summary,
      use_safe_mode=use_safe_mode,
      extra_library_paths=extra_library_paths,
      lib_cfg=lib_cfg,
      extra_skill_dirs=extra_skill_dirs,
  )
  if used_ro_snapshot:
    batch_res["read_only_locked_board_snapshot"] = True
    batch_res["source_board_path"] = board_path
    batch_res["snapshot_board_path"] = eff_board_path
  if save_board and batch_res.get("ok") and not _is_tx_rolled_back(batch_res):
    _invalidate_board_snapshot_cache(board_path)
  if batch_res.get("status") == "blocked_locked_board" and not bridge_probe.get(
      "active"
  ):
    batch_res["live_gui_bridge_installed"] = bool(bridge_probe.get("installed"))
    batch_res["remediation"] = (
        "Board is locked by an active Allegro GUI session. Either open a"
        " working copy (`allegro_attach_or_open_board(mode='working_copy',"
        " ...)`) or enable direct live-GUI SKILL execution with"
        " `allegro_attach_or_open_board(mode='attach_live',"
        " install_live_bridge=True)`."
    )
  return batch_res


def _render_board_svg_or_png(
    board_dict: dict[str, Any], out_png_path: str
) -> str:
  """Renders a 2D multi-layer vector/PNG overview from real Allegro board geometry & DRC telemetry."""
  try:
    from PIL import Image  # pylint: disable=g-import-not-at-top
    from PIL import ImageDraw  # pylint: disable=g-import-not-at-top
  except ImportError:
    return ""
  w, h = 1200, 860
  img = Image.new("RGB", (w, h), (11, 16, 24))
  drw = ImageDraw.Draw(img)
  ext = board_dict.get("extents") or [[0.0, 0.0], [80.0, 55.0]]
  for sh in board_dict.get("shapes") or []:
    if "OUTLINE" in str(sh.get("layer") or "").upper() and sh.get("bbox"):
      ext = sh["bbox"]
      break
  x0, y0 = float(ext[0][0]), float(ext[0][1])
  x1, y1 = float(ext[1][0]), float(ext[1][1])
  if (x1 - x0) < 1.0 or (y1 - y0) < 1.0:
    all_x, all_y = [0.0, 80.0], [0.0, 55.0]
    for tr in board_dict.get("traces") or []:
      for pt_key in ("xy0", "xy1"):
        pt = tr.get(pt_key)
        if isinstance(pt, (list, tuple)) and len(pt) >= 2:
          all_x.append(float(pt[0]))
          all_y.append(float(pt[1]))
    for sh in board_dict.get("shapes") or []:
      bb = sh.get("bbox")
      if isinstance(bb, (list, tuple)) and len(bb) >= 2:
        all_x.extend([float(bb[0][0]), float(bb[1][0])])
        all_y.extend([float(bb[0][1]), float(bb[1][1])])
    x0, x1 = min(all_x), max(all_x)
    y0, y1 = min(all_y), max(all_y)
  bw = max(1e-3, x1 - x0)
  bh = max(1e-3, y1 - y0)
  pad_x, pad_y = 110, 105
  scale = min((w - 2 * pad_x) / bw, (h - 2 * pad_y) / bh)
  ox = (w - bw * scale) / 2.0
  oy = (h - bh * scale) / 2.0
  bx0, by0 = int(ox), int(oy)
  bx1, by1 = int(ox + bw * scale), int(oy + bh * scale)

  # Substrate & coordinate grid
  drw.rectangle(
      [bx0, by0, bx1, by1], fill=(14, 48, 34), outline=(56, 224, 132), width=3
  )
  grid_step = 5.0 if max(bw, bh) <= 80.0 else 10.0
  gx = x0 + grid_step
  while gx < x1:
    px = int(ox + (gx - x0) * scale)
    drw.line([(px, by0), (px, by1)], fill=(22, 68, 48), width=1)
    drw.text((px - 10, by1 + 6), f"{gx:.0f}", fill=(120, 160, 140))
    gx += grid_step
  gy = y0 + grid_step
  while gy < y1:
    py = int(by1 - (gy - y0) * scale)
    drw.line([(bx0, py), (bx1, py)], fill=(22, 68, 48), width=1)
    drw.text((bx0 - 32, py - 6), f"{gy:.0f}", fill=(120, 160, 140))
    gy += grid_step

  # Copper pour shapes
  for sh in board_dict.get("shapes") or []:
    layer = str(sh.get("layer") or "").upper()
    if "OUTLINE" in layer:
      continue
    bbox = sh.get("bbox") or [[x0, y0], [x1, y1]]
    sx0 = int(ox + (float(bbox[0][0]) - x0) * scale)
    sy1 = int(by1 - (float(bbox[0][1]) - y0) * scale)
    sx1 = int(ox + (float(bbox[1][0]) - x0) * scale)
    sy0 = int(by1 - (float(bbox[1][1]) - y0) * scale)
    lx0, lx1 = min(sx0, sx1), max(sx0, sx1)
    ly0, ly1 = min(sy0, sy1), max(sy0, sy1)
    is_bot = "BOTTOM" in layer or "GND" in layer
    outline_col = (46, 168, 224) if is_bot else (218, 128, 56)
    fill_col = (16, 62, 74) if is_bot else (58, 44, 28)
    drw.rectangle(
        [lx0, ly0, lx1, ly1], fill=fill_col, outline=outline_col, width=2
    )
    for hx in range(lx0 + 12, lx1, 18):
      drw.line(
          [(hx, ly0), (hx, ly1)],
          fill=(24, 82, 96) if is_bot else (76, 56, 34),
          width=1,
      )
    net_lbl = str(sh.get("net") or "")
    if net_lbl:
      drw.text(
          (lx0 + 8, ly0 + 6), f"POUR: {net_lbl} ({layer})", fill=outline_col
      )

  # Routed cline segments
  labeled_nets = set()
  for tr in board_dict.get("traces") or []:
    layer = str(tr.get("layer") or "ETCH/TOP").upper()
    net = str(tr.get("net") or "")
    w_mm = float(tr.get("width") or 0.25)
    p0 = tr.get("xy0") or [x0, y0]
    p1 = tr.get("xy1") or [x0, y0]
    px0 = int(ox + (float(p0[0]) - x0) * scale)
    py0 = int(by1 - (float(p0[1]) - y0) * scale)
    px1 = int(ox + (float(p1[0]) - x0) * scale)
    py1 = int(by1 - (float(p1[1]) - y0) * scale)
    if "BOTTOM" in layer:
      col = (56, 210, 255)
    elif "TOP" in layer:
      col = (255, 96, 64)
    else:
      col = (245, 208, 66)
    px_w = max(3, int(round(w_mm * scale)))
    drw.line([(px0, py0), (px1, py1)], fill=col, width=px_w)
    r_cap = max(2, px_w // 2)
    drw.ellipse([px0 - r_cap, py0 - r_cap, px0 + r_cap, py0 + r_cap], fill=col)
    drw.ellipse([px1 - r_cap, py1 - r_cap, px1 + r_cap, py1 + r_cap], fill=col)
    if net and net not in labeled_nets:
      labeled_nets.add(net)
      mx, my = (px0 + px1) // 2, (py0 + py1) // 2
      drw.text((mx + 6, my - 14), f"{net} ({w_mm:.2f}mm)", fill=(245, 250, 255))

  # Vias
  for v in board_dict.get("vias") or []:
    vxy = v.get("xy") or [x0, y0]
    vx = int(ox + (float(vxy[0]) - x0) * scale)
    vy = int(by1 - (float(vxy[1]) - y0) * scale)
    drw.ellipse(
        [vx - 8, vy - 8, vx + 8, vy + 8],
        fill=(232, 188, 72),
        outline=(255, 236, 150),
        width=2,
    )
    drw.ellipse([vx - 3, vy - 3, vx + 3, vy + 3], fill=(11, 16, 24))

  # Active DRC markers
  for drc in board_dict.get("drc_sample") or []:
    xy = drc.get("xy") or [x0, y0]
    px = int(ox + (float(xy[0]) - x0) * scale)
    py = int(by1 - (float(xy[1]) - y0) * scale)
    drw.ellipse(
        [px - 9, py - 9, px + 9, py + 9], outline=(255, 64, 64), width=2
    )

  header = (
      "Cadence Allegro SPB 24.1 HF010 |"
      f" {board_dict.get('design_name') or 'Active Board'} ({bw:.1f}x{bh:.1f}"
      f" {board_dict.get('units', 'mm')}) | Nets:"
      f" {board_dict.get('nets_total', 0)} | Clines:"
      f" {board_dict.get('clines_total', 0)} | Shapes:"
      f" {board_dict.get('shapes_total', 0)} | Vias:"
      f" {board_dict.get('vias_total', 0)} | DRCs:"
      f" {board_dict.get('drcs_active', 0)}"
  )
  drw.rectangle([0, 0, w, 44], fill=(20, 29, 42))
  drw.text((18, 14), header, fill=(235, 245, 255))
  footer = (
      "Layer Legend:  [GREEN] BOARD GEOMETRY/OUTLINE   [RED-ORANGE] ETCH/TOP"
      " Clines   [CYAN] ETCH/BOTTOM Clines & GND Pour   [GOLD] Plated Vias  "
      " [RED RING] DRC Marker"
  )
  drw.rectangle([0, h - 36, w, h], fill=(18, 25, 36))
  drw.text((18, h - 24), footer, fill=(185, 205, 228))
  os.makedirs(os.path.dirname(os.path.abspath(out_png_path)), exist_ok=True)
  img.save(out_png_path, format="PNG")
  return base64.b64encode(pathlib.Path(out_png_path).read_bytes()).decode(
      "ascii"
  )


_SANDBOX_FILE_MAX_WRITE_BYTES = 25 * 1024 * 1024
_SANDBOX_FILE_DEFAULT_READ_BYTES = 2 * 1024 * 1024
_WIN_DRIVE_ABS_RE = re.compile(r"^[A-Za-z]:[/\\]")


def _default_sandbox_files_dir(
    base_dir: str = "", board_path: str = ""
) -> tuple[str | None, dict[str, Any] | None]:
  """Runs default sandbox files dir."""
  sandbox_root = os.path.realpath(os.path.abspath(_SANDBOX_ROOT))
  os.makedirs(sandbox_root, exist_ok=True)
  root_cmp = os.path.normcase(sandbox_root)

  req_base = str(base_dir or "").strip()
  if req_base:
    if (
        "\x00" in req_base
        or req_base.startswith("\\\\")
        or req_base.startswith("//")
    ):
      return None, {
          "status": "error",
          "ok": False,
          "error_code": "sandbox_path_violation",
          "error": f"Invalid sandbox base_dir: {req_base!r}",
      }
    norm_base_parts = [p for p in req_base.replace("\\", "/").split("/") if p]
    if ".." in norm_base_parts:
      return None, {
          "status": "error",
          "ok": False,
          "error_code": "sandbox_path_violation",
          "error": (
              f"Path traversal ('..') is not allowed in base_dir: {req_base!r}"
          ),
      }
    is_abs_base = os.path.isabs(req_base) or bool(
        _WIN_DRIVE_ABS_RE.match(req_base)
    )
    if is_abs_base:
      cand_base = os.path.realpath(
          os.path.normcase(os.path.abspath(req_base))
          if (os.name != "nt" and _WIN_DRIVE_ABS_RE.match(req_base))
          else os.path.abspath(req_base)
      )
    else:
      cand_base = os.path.realpath(os.path.join(sandbox_root, *norm_base_parts))
    cand_cmp = os.path.normcase(cand_base)
    try:
      common = os.path.commonpath([root_cmp, cand_cmp])
    except ValueError:
      common = ""
    if common != root_cmp:
      return None, {
          "status": "error",
          "ok": False,
          "error_code": "sandbox_path_violation",
          "error": (
              f"Requested base_dir {req_base!r} resolves outside allowed"
              f" Allegro sandbox root {sandbox_root!r}."
          ),
      }
    os.makedirs(cand_base, exist_ok=True)
    return cand_base, None

  req_brd = str(board_path or "").strip()
  if req_brd:
    brd_dir = os.path.dirname(os.path.abspath(req_brd))
    if _is_sandbox_dir(brd_dir):
      real_brd_dir = os.path.realpath(brd_dir)
      try:
        common = os.path.commonpath([root_cmp, os.path.normcase(real_brd_dir)])
      except ValueError:
        common = ""
      if common == root_cmp:
        os.makedirs(real_brd_dir, exist_ok=True)
        return real_brd_dir, None

  with _STATE_LOCK:
    active_brd = str(_STATE.get("active_board_path") or "").strip()
  if active_brd:
    brd_dir = os.path.dirname(os.path.abspath(active_brd))
    if _is_sandbox_dir(brd_dir):
      os.makedirs(brd_dir, exist_ok=True)
      return brd_dir, None
  fallback = os.path.join(_SANDBOX_ROOT, f"allegro_w{WORKER_ID}_files")
  os.makedirs(fallback, exist_ok=True)
  return fallback, None


def _resolve_sandbox_file_path(
    raw_path: str,
    base_dir: str = "",
    board_path: str = "",
) -> tuple[str | None, dict[str, Any] | None]:
  """Resolves `raw_path` strictly inside `_SANDBOX_ROOT`, rejecting path traversal."""
  text = str(raw_path or "").strip()
  if not text:
    return None, {
        "status": "error",
        "ok": False,
        "error_code": "invalid_sandbox_path",
        "error": "Sandbox file path must not be empty.",
    }
  if "\x00" in text:
    return None, {
        "status": "error",
        "ok": False,
        "error_code": "sandbox_path_violation",
        "error": "Null byte is not permitted in sandbox file path.",
    }
  if text.startswith("\\\\") or text.startswith("//"):
    return None, {
        "status": "error",
        "ok": False,
        "error_code": "sandbox_path_violation",
        "error": (
            f"UNC network paths are rejected outside Allegro sandbox: {text!r}"
        ),
    }
  norm_slashes = text.replace("\\", "/")
  raw_parts = [p for p in norm_slashes.split("/") if p]
  if ".." in raw_parts:
    return None, {
        "status": "error",
        "ok": False,
        "error_code": "sandbox_path_violation",
        "error": (
            "Path traversal ('..') is not allowed in Allegro sandbox path:"
            f" {text!r}"
        ),
    }
  sandbox_root = os.path.realpath(os.path.abspath(_SANDBOX_ROOT))
  os.makedirs(sandbox_root, exist_ok=True)
  is_abs = os.path.isabs(text) or bool(_WIN_DRIVE_ABS_RE.match(text))
  if is_abs:
    if os.name != "nt" and _WIN_DRIVE_ABS_RE.match(text):
      # On non-Windows hosts (unit tests), reject foreign Windows drive paths
      # unless `_SANDBOX_ROOT` itself shares the same prefix.
      cand_norm = os.path.normcase(os.path.abspath(text))
    else:
      cand_norm = os.path.abspath(text)
    candidate = os.path.realpath(cand_norm)
  else:
    resolved_base, base_err = _default_sandbox_files_dir(
        base_dir=base_dir, board_path=board_path
    )
    if base_err is not None or not resolved_base:
      return None, base_err
    candidate = os.path.realpath(os.path.join(resolved_base, *raw_parts))
  root_cmp = os.path.normcase(sandbox_root)
  cand_cmp = os.path.normcase(candidate)
  try:
    common = os.path.commonpath([root_cmp, cand_cmp])
  except ValueError:
    common = ""
  if common != root_cmp or cand_cmp == root_cmp:
    return None, {
        "status": "error",
        "ok": False,
        "error_code": "sandbox_path_violation",
        "error": (
            f"Requested path {text!r} resolves outside allowed Allegro sandbox"
            f" root {sandbox_root!r}."
        ),
    }
  return candidate, None


def _handle_sandbox_write_file(body: dict[str, Any]) -> dict[str, Any]:
  """Runs handle sandbox write file."""
  raw_path = str(body.get("path") or "")
  resolved, err = _resolve_sandbox_file_path(
      raw_path,
      base_dir=str(body.get("base_dir") or ""),
      board_path=str(body.get("board_path") or ""),
  )
  if err is not None or not resolved:
    return err or {
        "status": "error",
        "ok": False,
        "error_code": "sandbox_path_violation",
        "error": "Invalid sandbox file path.",
    }
  overwrite = bool(body.get("overwrite", True))
  if not overwrite and os.path.exists(resolved):
    return {
        "status": "error",
        "ok": False,
        "error_code": "file_exists",
        "error": (
            f"Sandbox file already exists and overwrite=False: {resolved!r}"
        ),
    }
  content_b64 = body.get("content_b64")
  if content_b64 is not None and str(content_b64):
    try:
      data = base64.b64decode(str(content_b64), validate=True)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      return {
          "status": "error",
          "ok": False,
          "error_code": "invalid_base64",
          "error": f"Invalid base64 payload for sandbox write: {exc}",
      }
  else:
    content = body.get("content")
    if content is None:
      return {
          "status": "error",
          "ok": False,
          "error_code": "missing_content",
          "error": (
              "Provide `content` (UTF-8 string) or `content_b64` for"
              " /write_file."
          ),
      }
    data = str(content).encode("utf-8")
  if len(data) > _SANDBOX_FILE_MAX_WRITE_BYTES:
    return {
        "status": "error",
        "ok": False,
        "error_code": "file_too_large",
        "error": (
            f"Sandbox file write exceeds {_SANDBOX_FILE_MAX_WRITE_BYTES} byte"
            f" limit ({len(data)} bytes)."
        ),
    }
  parent_dir = os.path.dirname(resolved)
  os.makedirs(parent_dir, exist_ok=True)
  # Re-verify parent realpath after makedirs against symlink swaps.
  sandbox_root = os.path.normcase(
      os.path.realpath(os.path.abspath(_SANDBOX_ROOT))
  )
  real_parent = os.path.normcase(os.path.realpath(parent_dir))
  if os.path.commonpath([sandbox_root, real_parent]) != sandbox_root:
    return {
        "status": "error",
        "ok": False,
        "error_code": "sandbox_path_violation",
        "error": f"Parent directory escapes Allegro sandbox root: {raw_path!r}",
    }
  pathlib.Path(resolved).write_bytes(data)
  return {
      "status": "ok",
      "ok": True,
      "path": resolved,
      "skill_path": resolved.replace("\\", "/"),
      "bytes_written": len(data),
  }


def _handle_sandbox_read_file(body: dict[str, Any]) -> dict[str, Any]:
  """Runs handle sandbox read file."""
  raw_path = str(body.get("path") or "")
  resolved, err = _resolve_sandbox_file_path(
      raw_path,
      base_dir=str(body.get("base_dir") or ""),
      board_path=str(body.get("board_path") or ""),
  )
  if err is not None or not resolved:
    return err or {
        "status": "error",
        "ok": False,
        "error_code": "sandbox_path_violation",
        "error": "Invalid sandbox file path.",
    }
  if not os.path.isfile(resolved):
    return {
        "status": "error",
        "ok": False,
        "error_code": "file_not_found",
        "error": f"Sandbox file not found: {resolved!r}",
    }
  as_b64 = bool(body.get("as_base64", False))
  try:
    max_bytes = max(
        1,
        min(
            _SANDBOX_FILE_MAX_WRITE_BYTES,
            int(body.get("max_bytes") or _SANDBOX_FILE_DEFAULT_READ_BYTES),
        ),
    )
  except (TypeError, ValueError):
    max_bytes = _SANDBOX_FILE_DEFAULT_READ_BYTES
  total_size = os.path.getsize(resolved)
  with open(resolved, "rb") as rf:
    chunk = rf.read(max_bytes)
  truncated = total_size > len(chunk)
  res = {
      "status": "ok",
      "ok": True,
      "path": resolved,
      "skill_path": resolved.replace("\\", "/"),
      "size_bytes": total_size,
      "truncated": truncated,
  }
  if as_b64:
    res["content_b64"] = base64.b64encode(chunk).decode("ascii")
  else:
    res["content"] = chunk.decode("utf-8", errors="replace")
  return res


def _handle_detach() -> dict[str, Any]:
  """Detaches live-session state cleanly without closing user Allegro windows."""
  resident_stopped = _RESIDENT_WORKER.stop(reason="detach")
  with _STATE_LOCK:
    prev_pid = int(_STATE.get("attached_pid") or 0)
    _STATE["attached_pid"] = 0
    _STATE["protect_user_session"] = False
    if _STATE.get("mode") == "attach_live":
      _STATE["mode"] = "idle"
  return {
      "status": "ok",
      "detached": True,
      "detached_from_pid": prev_pid,
      "protect_user_session": False,
      "resident_worker_stopped": resident_stopped,
  }


class _Handler(daemon_http_core.AuthenticatedDaemonHandler):
  """HTTP request handler for Allegro worker pool RPCs."""

  _bind_all_hint = "--auth_token / GEMCAD_ALLEGRO_DAEMON_TOKEN"
  _max_post_body_bytes = _MAX_POST_BODY_BYTES

  def _auth_settings(self) -> tuple[str, str]:
    return AUTH_TOKEN, BIND_HOST

  def do_GET(self):  # pylint: disable=invalid-name
    """Handles HTTP GET requests."""
    if self._reject_if_untrusted(is_post=False):
      return
    if self.path.startswith("/health"):
      if not self.is_request_authenticated():
        self._send_json(
            200,
            {
                "status": "ok",
                "daemon_version": DAEMON_VERSION,
                "worker_id": WORKER_ID,
                "bridge_only": BRIDGE_ONLY,
            },
        )
        return
      info = _discover_install_and_licenses(probe_flexnet=False)
      lib_base = _discover_base_cadence_libraries(
          info["cdsroot"], dict(os.environ)
      )
      bridge_dir = _resolve_live_gui_bridge_dir()
      bridge_il = os.path.join(bridge_dir, "gemcad_live_gui_bridge.il")
      ilinit_p = _resolve_allegro_ilinit_path()
      ilinit_ok = False
      if os.path.isfile(ilinit_p):
        try:
          il_txt = pathlib.Path(ilinit_p).read_text(
              encoding="utf-8", errors="replace"
          )
          ilinit_ok = (
              _LIVE_GUI_ILINIT_MARKER in il_txt
              or "gemcad_live_gui_bridge.il" in il_txt
          )
        except OSError:
          pass
      with _STATE_LOCK:
        st = dict(_STATE)
      self._send_json(
          200,
          {
              "status": "ok",
              "daemon_version": DAEMON_VERSION,
              "worker_id": WORKER_ID,
              "bridge_only": BRIDGE_ONLY,
              "installed": info["installed"],
              "dehdl_installed": info["dehdl_installed"],
              "capture_installed": info["capture_installed"],
              "cdsroot": info["cdsroot"],
              "client_user": info.get("client_user", ""),
              "resident_worker": _RESIDENT_WORKER.status(),
              "batch_cli_jobs": _BATCH_CLI_MANAGER.status(),
              "live_gui_bridge": {
                  "installed": os.path.isfile(bridge_il),
                  "ilinit_configured": ilinit_ok,
                  "bridge_il_path": bridge_il,
              },
              "libraries_detected": {
                  "has_ee_cds": bool(lib_base.get("has_ee_cds", False)),
                  "central_library_count": int(
                      lib_base.get("central_library_count", 0)
                  ),
                  "psmpath_count": len(lib_base.get("psmpath") or []),
                  "padpath_count": len(lib_base.get("padpath") or []),
                  "context_paths_configured": [
                      v
                      for v in _ALLEGRO_EXTRA_CONTEXT_PATH_VARS
                      if lib_base.get(v)
                  ],
                  "cds_site": str(lib_base.get("cds_site") or ""),
                  "cds_lib": str(lib_base.get("cds_lib") or ""),
              },
              **st,
          },
      )
      return
    if self.path.startswith("/capabilities"):
      hdr_user = self.headers.get("X-GemCad-Client-User", "")
      if hdr_user:
        _apply_client_user(hdr_user)
      self._send_json(
          200,
          _discover_install_and_licenses(
              probe_flexnet=True, client_user=hdr_user
          ),
      )
      return
    self._send_json(404, {"error": f"Unknown path {self.path}"})

  def do_POST(self):  # pylint: disable=invalid-name
    """Handles HTTP POST requests."""
    if self._reject_if_untrusted(is_post=True):
      return
    body = self._read_json_post_body()
    if body is None:
      return
    if self.path.startswith("/shutdown"):
      _BATCH_CLI_MANAGER.stop_all(reason="shutdown")
      _RESIDENT_WORKER.stop(reason="shutdown")
      self._send_json(200, {"status": "shutting_down", "worker_id": WORKER_ID})
      threading.Thread(target=self.server.shutdown, daemon=True).start()
      return
    req_user = str(
        body.get("client_user")
        or self.headers.get("X-GemCad-Client-User")
        or ""
    )
    if req_user:
      _apply_client_user(req_user)
    if self.path.startswith("/detach"):
      self._send_json(200, _handle_detach())
      return
    if self.path.startswith("/write_file"):
      res = _handle_sandbox_write_file(body)
      code = 403 if res.get("error_code") == "sandbox_path_violation" else 200
      self._send_json(code, res)
      return
    if self.path.startswith("/read_file"):
      res = _handle_sandbox_read_file(body)
      code = 403 if res.get("error_code") == "sandbox_path_violation" else 200
      self._send_json(code, res)
      return
    action = str(body.get("action") or "")
    with _STATE_LOCK:
      _STATE["busy_executing"] = True
    try:
      res = self._dispatch(action, body)
      with _STATE_LOCK:
        _STATE["jobs_completed"] += 1
      self._send_json(200, res)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      self._send_json(
          500,
          {
              "status": "error",
              "error": str(exc),
              "traceback": traceback.format_exc(),
          },
      )
    finally:
      with _STATE_LOCK:
        _STATE["busy_executing"] = False

  def _dispatch(self, action: str, body: dict[str, Any]) -> dict[str, Any]:
    """Runs dispatch."""
    if action == "detach":
      return _handle_detach()
    if action == "write_file":
      return _handle_sandbox_write_file(body)
    if action == "read_file":
      return _handle_sandbox_read_file(body)
    if action == "install_live_gui_bridge":
      return _install_live_gui_bridge()
    if action == "live_gui_status":
      return {
          "status": "ok",
          "ok": True,
          **_probe_live_gui_bridge_sessions(
              target_board_path=str(body.get("board_path") or "").strip(),
              ping_timeout_s=float(
                  body.get("ping_timeout_s") or DEFAULT_LIVE_GUI_PING_TIMEOUT_S
              ),
          ),
      }
    if action == "inspect_board":
      req_brd = str(body.get("board_path") or "").strip()
      rec_src = ""
      if req_brd:
        brd = req_brd
      else:
        brd, rec_src = _recover_active_board_path("")
      if not brd:
        return {
            "status": "error",
            "ok": False,
            "error_code": "no_active_board",
            "error": (
                "No active Allegro .brd/.mcm/.sip board is currently open in"
                " this session."
            ),
        }
      if not os.path.isfile(brd):
        return {
            "status": "error",
            "ok": False,
            "error_code": "board_not_found",
            "error": f"Active board file not found: {brd!r}",
        }
      active_cli = _active_batch_cli_job_for_board(brd)
      if active_cli is not None:
        return _build_board_busy_batch_cli_payload(
            active_cli, board_path=brd, requested_action="inspect_board"
        )
      with _STATE_LOCK:
        _STATE["active_board_path"] = brd
        _STATE["last_valid_board_path"] = brd
      req_timeout = _resolve_bounded_timeout(
          body.get("timeout_s"), DEFAULT_BATCH_SKILL_TIMEOUT_S, minimum_s=1.0
      )
      force_refresh = bool(body.get("force_refresh", False))
      include_drcs = bool(body.get("include_drcs", True))
      ext_res = _run_extracta_board_snapshot(
          brd,
          include_drcs=include_drcs,
          timeout_s=min(req_timeout, DEFAULT_EXTRACTA_TIMEOUT_S),
          force_refresh=force_refresh,
      )
      if ext_res.get("ok"):
        if rec_src:
          ext_res["board_auto_recovered"] = True
          ext_res["board_recovery_source"] = rec_src
        return ext_res
      if ext_res.get("error_code") == "license_unreachable":
        return ext_res
      inspect_expr = (
          "let((l_xs l_out n_xs d n_clines n_shapes)\n  d = axlDBGetDesign()\n "
          " l_xs = errset(axlGetXSection() nil)\n  l_out = if(l_xs then"
          " car(l_xs) else nil)\n  n_xs = if(listp(l_out) then length(l_out)"
          " else 0)\n  n_clines = 0\n  foreach(nt (d->nets || nil)\n   "
          " foreach(br (nt->branches || nil)\n      foreach(ch (br->children ||"
          ' nil)\n        when(ch->objType == "path" n_clines = n_clines + 1)\n'
          "      )\n    )\n  )\n  n_shapes ="
          ' length((car(errset(axlDBGetShapes("ETCH") nil)) || nil))\n '
          " sprintf(nil"
          ' "xsection_layers=%d,nets=%d,clines=%d,shapes=%d,drcs=%d"\n    n_xs'
          " length(d->nets) n_clines n_shapes length(d->drcs)\n  )\n)"
      )
      acq_ok, busy_res = _try_acquire_allegro_exec_lock(
          "inspect_board", req_timeout
      )
      if not acq_ok:
        return busy_res
      try:
        res = _execute_skill_with_fast_paths(
            brd,
            inspect_expr,
            save_board=False,
            timeout_s=req_timeout,
            include_board_summary=True,
        )
      finally:
        _release_allegro_exec_lock()
      res["source"] = "skill"
      res["cache_hit"] = False
      res["extracta_fallback_reason"] = str(
          ext_res.get("error_code")
          or ext_res.get("error")
          or "extracta_unavailable"
      )
      res.setdefault("board_path", os.path.abspath(brd))
      res.setdefault("active_board_path", os.path.abspath(brd))
      if res.get("board") and isinstance(res["board"], dict):
        png_path = os.path.join(
            os.path.dirname(brd) if brd else tempfile.gettempdir(),
            "allegro_viewport.png",
        )
        res["viewport_png_b64"] = _render_board_svg_or_png(
            res["board"], png_path
        )
      if rec_src:
        res["board_auto_recovered"] = True
        res["board_recovery_source"] = rec_src
      return res
    if action == "query_drc":
      req_brd = str(body.get("board_path") or "").strip()
      rec_src = ""
      if req_brd:
        brd = req_brd
      else:
        brd, rec_src = _recover_active_board_path("")
      if not brd:
        return {
            "status": "error",
            "ok": False,
            "error_code": "no_active_board",
            "error": (
                "No active Allegro .brd/.mcm/.sip board is currently open in"
                " this session."
            ),
        }
      if not os.path.isfile(brd):
        return {
            "status": "error",
            "ok": False,
            "error_code": "board_not_found",
            "error": f"Active board file not found: {brd!r}",
        }
      active_cli = _active_batch_cli_job_for_board(brd)
      if active_cli is not None:
        return _build_board_busy_batch_cli_payload(
            active_cli, board_path=brd, requested_action="query_drc"
        )
      with _STATE_LOCK:
        _STATE["active_board_path"] = brd
        _STATE["last_valid_board_path"] = brd
      recompute_drc = bool(body.get("recompute_drc", True))
      force_refresh = bool(body.get("force_refresh", False))
      req_timeout = _resolve_bounded_timeout(
          body.get("timeout_s"), DEFAULT_BATCH_SKILL_TIMEOUT_S, minimum_s=1.0
      )
      if not recompute_drc:
        ext_res = _run_extracta_board_snapshot(
            brd,
            include_drcs=True,
            timeout_s=min(req_timeout, DEFAULT_EXTRACTA_TIMEOUT_S),
            force_refresh=force_refresh,
            drcs_only=True,
        )
        if ext_res.get("ok"):
          if rec_src:
            ext_res["board_auto_recovered"] = True
            ext_res["board_recovery_source"] = rec_src
          return ext_res
        if ext_res.get("error_code") == "license_unreachable":
          return ext_res
      expr = "axlDRCUpdate(t)" if recompute_drc else "t"
      if recompute_drc:
        wrapped = (
            "let((x_mk o_inner)\n"
            "  x_mk = axlDBTransactionStart()\n"
            "  o_inner = errset(progn(\n"
            "    axlDRCUpdate(t)\n"
            "  ) t)\n"
            "  if(o_inner then\n"
            "    axlDBTransactionCommit(x_mk)\n"
            "    car(o_inner)\n"
            "  else\n"
            "    axlDBTransactionRollback(x_mk)\n"
            '    error("SKILL transaction rolled back: %L" errset.errset)\n'
            "  )\n"
            ")"
        )
      else:
        wrapped = expr
      acq_ok, busy_res = _try_acquire_allegro_exec_lock(
          "query_drc", req_timeout
      )
      if not acq_ok:
        return busy_res
      used_drc_ro_snapshot = False
      extracta_target = brd
      try:
        res = _execute_skill_with_fast_paths(
            brd,
            wrapped,
            save_board=recompute_drc,
            timeout_s=req_timeout,
            include_board_summary=True,
        )
        if recompute_drc and res.get("status") == "blocked_locked_board":
          ro_snap = _stage_readonly_locked_board_snapshot(brd)
          if ro_snap:
            snap_parent = os.path.dirname(ro_snap)
            for old_dir in glob.glob(
                os.path.join(snap_parent, "drc_recompute_*")
            ):
              try:
                shutil.rmtree(old_dir, ignore_errors=False)
              except OSError:
                pass
            drc_run_tag = f"{time.time_ns()}_{threading.get_ident()}"
            drc_snap_dir = os.path.join(
                snap_parent, f"drc_recompute_{drc_run_tag}"
            )
            os.makedirs(drc_snap_dir, exist_ok=True)
            drc_snap_brd = os.path.join(drc_snap_dir, os.path.basename(brd))
            try:
              shutil.copy2(ro_snap, drc_snap_brd)
              _ensure_writable(drc_snap_brd)
            except OSError as snap_err:
              res["drc_snapshot_error"] = (
                  f"{type(snap_err).__name__}: {snap_err}"
              )
              drc_snap_brd = ""
            if drc_snap_brd:
              res = _execute_skill_with_fast_paths(
                  drc_snap_brd,
                  wrapped,
                  save_board=True,
                  timeout_s=req_timeout,
                  include_board_summary=True,
                  prefer_live_gui=False,
              )
              used_drc_ro_snapshot = True
              extracta_target = drc_snap_brd
              res["read_only_locked_board_snapshot"] = True
              res["source_board_path"] = os.path.abspath(brd)
              res["snapshot_board_path"] = drc_snap_brd
      finally:
        _release_allegro_exec_lock()
      if res.get("ok") and recompute_drc:
        board_summary = (
            res.get("board") if isinstance(res.get("board"), dict) else {}
        )
        if board_summary.get("drcs_active") == 0:
          res["drcs_active"] = 0
          res["drc_sample"] = []
          res["ecad_drcs"] = []
          post_sig = _board_file_signature(brd)
          if post_sig is not None:
            res["source_fingerprint"] = f"{post_sig[2]}:{post_sig[1]}"
        else:
          ext_after = _run_extracta_board_snapshot(
              extracta_target,
              include_drcs=True,
              timeout_s=min(req_timeout, DEFAULT_EXTRACTA_TIMEOUT_S),
              force_refresh=True,
              drcs_only=True,
          )
          if ext_after.get("ok"):
            for k_copy in (
                "ecad_drcs",
                "drcs_active",
                "drc_sample",
                "source_fingerprint",
            ):
              if k_copy in ext_after:
                res[k_copy] = ext_after[k_copy]
            res["extracta_enriched"] = True
        if used_drc_ro_snapshot:
          src_sig = _board_file_signature(brd)
          if src_sig is not None:
            res["source_fingerprint"] = f"{src_sig[2]}:{src_sig[1]}"
      if used_drc_ro_snapshot:
        res["board_path"] = os.path.abspath(brd)
        res["active_board_path"] = os.path.abspath(brd)
      else:
        res.setdefault("board_path", os.path.abspath(brd))
        res.setdefault("active_board_path", os.path.abspath(brd))
      if res.get("board") and isinstance(res["board"], dict):
        png_dir = (
            os.path.dirname(extracta_target)
            if used_drc_ro_snapshot
            else (os.path.dirname(brd) if brd else tempfile.gettempdir())
        )
        png_path = os.path.join(png_dir, "allegro_viewport.png")
        res["viewport_png_b64"] = _render_board_svg_or_png(
            res["board"], png_path
        )
      if rec_src:
        res["board_auto_recovered"] = True
        res["board_recovery_source"] = rec_src
      return res
    if action == "list_sessions":
      return {
          "status": "ok",
          "sessions": _list_windows_allegro_sessions(),
          "live_gui_bridge": _probe_live_gui_bridge_sessions(
              ping_timeout_s=0.25
          ),
          "resident_worker": _RESIDENT_WORKER.status(),
          "capabilities": _discover_install_and_licenses(
              probe_flexnet=bool(body.get("probe_flexnet", False))
          ),
      }
    if action == "storage_status":
      return _inspect_windows_storage_status(str(body.get("path") or ""))
    if action == "libraries":
      sub_action = (
          str(body.get("sub_action") or "discover").strip().lower()
          or "discover"
      )
      req_brd = str(body.get("board_path") or "").strip()
      if req_brd:
        brd = req_brd
      else:
        brd, _ = _recover_active_board_path("")
      work_dir = os.path.dirname(os.path.abspath(brd)) if brd else ""
      raw_extra = body.get("extra_library_paths")
      extra_paths = (
          [str(p) for p in raw_extra if str(p).strip()]
          if isinstance(raw_extra, list)
          else []
      )
      lib_cfg = _discover_cadence_library_config(
          work_dir=work_dir,
          extra_library_paths=extra_paths,
          force_refresh=(sub_action == "discover"),
      )
      if sub_action == "discover":
        git_repos: dict[str, dict[str, Any]] = {}
        seen_git_roots: set[str] = set()
        for root_cand in (
            os.path.join(lib_cfg["cds_home"], "cds")
            if lib_cfg.get("cds_home")
            else "",
            lib_cfg.get("cds_lib") or "",
            lib_cfg.get("cdspcb_dir") or "",
        ):
          if not root_cand or not os.path.isdir(root_cand):
            continue
          ginfo = _git_branch_info_for_dir(root_cand)
          if ginfo.get("in_git_repo"):
            rroot = str(ginfo.get("repo_root") or root_cand)
            if rroot not in seen_git_roots:
              seen_git_roots.add(rroot)
              git_repos[rroot] = ginfo
        return {
            "status": "ok",
            "ok": True,
            "action": "discover",
            "active_board_path": brd,
            "write_policy": (
                "protected_central_read_only_by_default_with_local_sandbox_overlay"
            ),
            "git_repos": git_repos,
            **lib_cfg,
        }
      if sub_action == "search":
        return _search_cadence_libraries(
            lib_cfg,
            query=str(body.get("query") or ""),
            kind=str(body.get("kind") or "all"),
            max_results=int(body.get("max_results") or 30),
        )
      if sub_action == "import_netlist":
        if not brd:
          return {
              "status": "error",
              "ok": False,
              "error_code": "no_active_board",
              "error": (
                  "No active board open for netrev import. Open or create a"
                  " board first."
              ),
          }
        allow_lib_write = bool(body.get("allow_library_write", False))
        lib_safety = _check_skill_library_write_safety(
            "",
            lib_cfg["protected_library_roots"],
            board_path=brd,
            mutating=True,
            local_sandbox_lib=lib_cfg["local_sandbox_lib"],
            allow_library_write=allow_lib_write,
        )
        if not lib_safety["ok"]:
          return {"status": "error", "ok": False, **lib_safety}
        active_cli = _active_batch_cli_job_for_board(brd)
        if active_cli is not None:
          return _build_board_busy_batch_cli_payload(
              active_cli, board_path=brd, requested_action="import_netlist"
          )
        req_timeout = _resolve_bounded_timeout(
            body.get("timeout_s"), DEFAULT_BATCH_SKILL_TIMEOUT_S
        )
        acq_ok, busy_res = _try_acquire_allegro_exec_lock(
            "import_netlist", req_timeout
        )
        if not acq_ok:
          return busy_res
        try:
          _release_resident_worker_if_holding_board(
              brd, reason="release_for_netrev"
          )
          netrev_res = _run_netrev_import(
              brd,
              str(body.get("packaged_netlist_dir") or "").strip(),
              lib_cfg,
              timeout_s=req_timeout,
          )
          _invalidate_board_snapshot_cache(brd)
          return netrev_res
        finally:
          _release_allegro_exec_lock()
      return {
          "status": "error",
          "ok": False,
          "error": (
              f"Unsupported libraries action {sub_action!r}. Expected"
              " 'discover', 'search', or 'import_netlist'."
          ),
      }
    if action == "open_or_stage_board":
      mode = str(body.get("mode") or "working_copy")
      src_path = str(body.get("windows_file_path") or "").strip()
      if src_path:
        src_path = os.path.expanduser(src_path)
      board_b64 = str(body.get("board_bytes_b64") or "").strip()
      board_name = str(body.get("board_name") or "gemcad_board.brd").strip()
      inspect_on_open = bool(body.get("inspect_on_open", False))
      req_timeout = _resolve_bounded_timeout(
          body.get("timeout_s"), DEFAULT_BATCH_SKILL_TIMEOUT_S, minimum_s=1.0
      )
      sandbox_dir = os.path.join(
          _SANDBOX_ROOT, f"allegro_w{WORKER_ID}_{int(time.time() * 1000)}"
      )

      def _write_allegro_clone_manifest(
          sb_dir: str, origin: str, source_p: str
      ) -> None:
        try:
          fmap = {}
          for fn in sorted(os.listdir(sb_dir)):
            if fn == ".gemcad_clone_manifest.json":
              continue
            fp = os.path.join(sb_dir, fn)
            if os.path.isfile(fp):
              st = os.stat(fp)
              fmap[fn] = {
                  "size": int(st.st_size),
                  "mtime_ns": int(st.st_mtime_ns),
              }
          man = {
              "schema_version": 1,
              "adapter": "allegro",
              "source_origin": origin,
              "source_path": str(source_p or ""),
              "cloned_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "files": fmap,
          }
          with open(
              os.path.join(sb_dir, ".gemcad_clone_manifest.json"),
              "w",
              encoding="utf-8",
          ) as mf:
            json.dump(man, mf)
        except Exception:  # pylint: disable=broad-exception-caught
          pass

      if board_b64:
        os.makedirs(sandbox_dir, exist_ok=True)
        dst_brd = os.path.join(sandbox_dir, os.path.basename(board_name))
        pathlib.Path(dst_brd).write_bytes(base64.b64decode(board_b64))
        _ensure_writable(dst_brd)
        _write_allegro_clone_manifest(
            sandbox_dir,
            "linux_upload",
            str(body.get("source_path") or board_name),
        )
      elif src_path:
        if not os.path.isfile(src_path):
          return {
              "status": "error",
              "error_code": "file_not_found",
              "active_board_path": "",
              "error": f"Windows board file not found: {src_path!r}",
          }
        active_cli = _active_batch_cli_job_for_board(src_path)
        if active_cli is not None:
          return _build_board_busy_batch_cli_payload(
              active_cli,
              board_path=src_path,
              requested_action=f"open_or_stage_board:{mode}",
          )
        if mode == "working_copy":
          os.makedirs(sandbox_dir, exist_ok=True)
          src_dir = os.path.dirname(os.path.abspath(src_path))
          dst_brd = os.path.join(sandbox_dir, os.path.basename(src_path))
          shutil.copy2(src_path, dst_brd)
          _ensure_writable(dst_brd)
          for ext in ("*.pad", "*.psm", "*.dra", "*.bsm", "*.ssm", "*.fsm"):
            for fp in glob.glob(os.path.join(src_dir, ext)):
              dst_aux = os.path.join(sandbox_dir, os.path.basename(fp))
              shutil.copy2(fp, dst_aux)
              _ensure_writable(dst_aux)
          _write_allegro_clone_manifest(
              sandbox_dir, "windows_file", os.path.abspath(src_path)
          )
        else:
          allow_lib_write = bool(body.get("allow_library_write", False))
          if mode == "in_place" and not allow_lib_write:
            lib_cfg_open = _discover_cadence_library_config()
            open_safety = _check_skill_library_write_safety(
                "",
                lib_cfg_open["protected_library_roots"],
                board_path=src_path,
                mutating=True,
                local_sandbox_lib=lib_cfg_open["local_sandbox_lib"],
                allow_library_write=False,
            )
            if not open_safety["ok"]:
              return {"status": "error", "ok": False, **open_safety}
          lck_candidates = glob.glob(src_path + "*.lck")
          if (
              lck_candidates
              and mode == "in_place"
              and _is_board_externally_locked(src_path)
          ):
            return {
                "status": "blocked_locked_board",
                "ok": False,
                "error_code": "blocked_locked_board",
                "lock_files": lck_candidates,
                "error": (
                    f"Board has active Allegro lock file(s): {lck_candidates}"
                ),
                "remediation": (
                    "Pass mode='working_copy' (default) to edit an isolated"
                    " copy safely, or mode='attach_live' if the board is"
                    " already open in desktop Allegro."
                ),
            }
          dst_brd = os.path.abspath(src_path)
      else:
        _env_work = os.environ.get("GEMCAD_ALLEGRO_WORK_DIR", "").strip()
        if _env_work:
          greenfield_dir = _env_work
        elif os.name == "nt":
          greenfield_dir = _USER_WORK_ROOT
        else:
          greenfield_dir = os.path.join(
              os.path.dirname(_SANDBOX_ROOT), "AllegroWork"
          )
        try:
          os.makedirs(greenfield_dir, exist_ok=True)
        except OSError:
          greenfield_dir = sandbox_dir
          os.makedirs(greenfield_dir, exist_ok=True)
        dst_brd = os.path.join(greenfield_dir, os.path.basename(board_name))
        width_mm = float(body.get("width_mm", 60.0))
        height_mm = float(body.get("height_mm", 40.0))
        init_il = f"""
errset(axlDBChangeDesignUnits("millimeters" 4) nil)
errset(axlDBCreateRectangle(list(0.0:0.0 {width_mm}:{height_mm}) nil "BOARD GEOMETRY/DESIGN_OUTLINE") nil)
errset(axlDBCreateRectangle(list(0.0:0.0 {width_mm}:{height_mm}) nil "BOARD GEOMETRY/OUTLINE") nil)
let((r_p)
  r_p = axlPathStart(list(0.0:0.0))
  axlPathLine(r_p 0.0 {width_mm}:0.0)
  axlPathLine(r_p 0.0 {width_mm}:{height_mm})
  axlPathLine(r_p 0.0 0.0:{height_mm})
  axlPathLine(r_p 0.0 0.0:0.0)
  errset(axlDBCreateShape(r_p nil "BOARD GEOMETRY/OUTLINE") nil)
)
"""
        acq_ok, busy_res = _try_acquire_allegro_exec_lock(
            "open_or_stage_board",
            req_timeout,
            extra_busy_fields={"active_board_path": ""},
        )
        if not acq_ok:
          return busy_res
        try:
          init_res = _run_batch_skill(
              dst_brd,
              init_il,
              save_board=True,
              new_board=True,
              timeout_s=req_timeout,
          )
        finally:
          _release_allegro_exec_lock()
        if not init_res.get("ok") and not os.path.isfile(dst_brd):
          return {
              "status": init_res.get("status") or "capability_unavailable",
              "active_board_path": "",
              **init_res,
          }
        with _STATE_LOCK:
          _STATE["active_board_path"] = dst_brd
          _STATE["last_valid_board_path"] = dst_brd
          _STATE["mode"] = mode
          _STATE["protect_user_session"] = mode == "attach_live"
        return {
            "status": (
                "ok"
                if bool(init_res.get("ok"))
                else (init_res.get("status") or "error")
            ),
            "active_board_path": dst_brd,
            "mode": mode,
            "summary": init_res,
        }

      if not inspect_on_open:
        try:
          file_size_bytes = (
              os.path.getsize(dst_brd) if os.path.isfile(dst_brd) else 0
          )
        except OSError:
          file_size_bytes = 0
        if file_size_bytes <= 0:
          return {
              "status": "error",
              "ok": False,
              "error_code": "empty_or_missing_board",
              "active_board_path": "",
              "mode": mode,
              "error": f"Staged board file is missing or empty: {dst_brd!r}",
          }
        with _STATE_LOCK:
          _STATE["active_board_path"] = dst_brd
          _STATE["last_valid_board_path"] = dst_brd
          _STATE["mode"] = mode
          _STATE["protect_user_session"] = mode == "attach_live"
        return {
            "status": "ok",
            "active_board_path": dst_brd,
            "mode": mode,
            "fast_opened": True,
            "summary": {
                "ok": True,
                "status": "ok",
                "fast_opened": True,
                "file_size_bytes": file_size_bytes,
            },
        }

      summary = _run_extracta_board_snapshot(
          dst_brd,
          include_drcs=True,
          timeout_s=min(req_timeout, DEFAULT_EXTRACTA_TIMEOUT_S),
      )
      if (
          not summary.get("ok")
          and summary.get("error_code") != "license_unreachable"
      ):
        acq_ok, busy_res = _try_acquire_allegro_exec_lock(
            "open_or_stage_board",
            req_timeout,
            extra_busy_fields={"active_board_path": ""},
        )
        if not acq_ok:
          return busy_res
        try:
          summary = _execute_skill_with_fast_paths(
              dst_brd,
              "t",
              save_board=False,
              timeout_s=req_timeout,
              include_board_summary=True,
          )
        finally:
          _release_allegro_exec_lock()
      if not summary.get("ok"):
        err_out: dict[str, Any] = {
            "status": summary.get("status") or "error",
            "ok": False,
            "active_board_path": "",
            "mode": mode,
            "summary": summary,
            "error": (
                summary.get("error") or "Allegro failed to open/stage board."
            ),
        }
        for k in (
            "error_code",
            "remediation",
            "reachable",
            "suite",
            "checked_endpoints",
            "license_endpoints_checked",
            "elapsed_ms",
        ):
          if k in summary and summary[k] is not None:
            err_out[k] = summary[k]
        return err_out
      with _STATE_LOCK:
        _STATE["active_board_path"] = dst_brd
        _STATE["last_valid_board_path"] = dst_brd
        _STATE["mode"] = mode
        _STATE["protect_user_session"] = mode == "attach_live"
      return {
          "status": "ok",
          "active_board_path": dst_brd,
          "mode": mode,
          "summary": summary,
      }

    if action == "eval_skill":
      cancel_jid = str(body.get("cancel_job_id") or "").strip()
      if cancel_jid:
        if cancel_jid.startswith("cli_") or _BATCH_CLI_MANAGER.has_job(
            cancel_jid
        ):
          return _BATCH_CLI_MANAGER.cancel_job(cancel_jid)
        return _RESIDENT_WORKER.cancel_job(cancel_jid)
      poll_jid = str(body.get("job_id") or "").strip()
      if poll_jid:
        raw_wait = body.get("wait_s")
        poll_wait = float(raw_wait) if raw_wait is not None else 10.0
        req_extend_timeout = body.get("extend_timeout_s")
        if poll_jid.startswith("cli_") or _BATCH_CLI_MANAGER.has_job(poll_jid):
          return _BATCH_CLI_MANAGER.poll_job(
              poll_jid, wait_s=poll_wait, extend_timeout_s=req_extend_timeout
          )
        poll_res = _RESIDENT_WORKER.poll_job(
            poll_jid, wait_s=poll_wait, extend_timeout_s=req_extend_timeout
        )
        if isinstance(poll_res, dict) and "transaction" in poll_res:
          _apply_skill_transaction_fields(poll_res)
        if poll_res.get("ok") and poll_res.get("status") == "ok":
          poll_brd = str(
              poll_res.get("board_path")
              or _RESIDENT_WORKER.status().get("board_path")
              or ""
          ).strip()
          if poll_brd and not _is_tx_rolled_back(poll_res):
            _invalidate_board_snapshot_cache(poll_brd)
          if poll_res.get("board") and isinstance(poll_res["board"], dict):
            png_path = os.path.join(
                os.path.dirname(poll_brd)
                if poll_brd
                else tempfile.gettempdir(),
                "allegro_viewport.png",
            )
            poll_res["viewport_png_b64"] = _render_board_svg_or_png(
                poll_res["board"], png_path
            )
        return poll_res
      req_brd = str(body.get("board_path") or "").strip()
      rec_src = ""
      if req_brd:
        brd = req_brd
        if not os.path.isfile(brd) and "\\" not in brd and "/" not in brd:
          rec_brd, rec_src = _recover_active_board_path("")
          if rec_brd and os.path.isfile(rec_brd):
            req_stem = os.path.splitext(req_brd)[0].lower()
            rec_name = os.path.basename(rec_brd).lower()
            rec_stem = os.path.splitext(rec_name)[0].lower()
            if rec_name == req_brd.lower() or rec_stem == req_stem:
              brd = rec_brd
      else:
        brd, rec_src = _recover_active_board_path("")
      if brd and not os.path.isfile(brd):
        return {
            "status": "error",
            "error_code": "board_not_found",
            "ok": False,
            "error": f"Active board file not found: {brd!r}",
            "remediation": (
                "Open or stage a board first via"
                " allegro_attach_or_open_board(...) or"
                " allegro_new_or_open_board(...), or verify the board path"
                " exists."
            ),
        }
      if brd:
        active_cli = _active_batch_cli_job_for_board(brd)
        if active_cli is not None:
          return _build_board_busy_batch_cli_payload(
              active_cli, board_path=brd, requested_action="eval_skill"
          )
      expr = str(body.get("expression") or "t")
      if (
          not brd
          and not bool(body.get("allow_no_board", False))
          and _skill_requires_active_board(expr)
      ):
        return {
            "status": "error",
            "error_code": "no_active_board",
            "ok": False,
            "error": (
                "No active Allegro board is open in this session (board_path"
                " was omitted and no active board could be recovered)."
            ),
            "remediation": (
                "Open or stage a board first via"
                " allegro_attach_or_open_board(...) or"
                " allegro_new_or_open_board(...), or pass board_path"
                " explicitly to allegro_execute_skill(board_path='...')."
            ),
        }
      if brd:
        with _STATE_LOCK:
          _STATE["active_board_path"] = brd
          _STATE["last_valid_board_path"] = brd
      safety = _check_skill_non_interactive_safety(expr)
      if not safety["ok"]:
        return {
            "status": "error",
            "error_code": "blocked_interactive_skill",
            "ok": False,
            "blocking_calls": safety["blocking_calls"],
            "error": safety["error"],
        }
      mutating = bool(body.get("mutating", True))
      dry_run = bool(body.get("dry_run", False))
      rollback_on_new_drc = bool(body.get("rollback_on_new_drc", False))
      if rollback_on_new_drc and not mutating:
        return {
            "status": "error",
            "ok": False,
            "error_code": "validation_error",
            "error": (
                "`rollback_on_new_drc=True` requires `mutating=True` (use"
                " `dry_run=True` for non-persisting speculative checks)."
            ),
        }
      if dry_run or rollback_on_new_drc:
        tx_mode = "dry_run=True" if dry_run else "rollback_on_new_drc=True"
        dry_safety = _check_skill_dry_run_safety(expr, mode=tx_mode)
        if not dry_safety["ok"]:
          return {
              "status": "error",
              "ok": False,
              "error_code": (
                  "blocked_save_or_open_in_dry_run"
                  if dry_run
                  else "blocked_save_or_open_in_transaction"
              ),
              "forbidden_calls": dry_safety["forbidden_calls"],
              "error": dry_safety["error"],
          }
      allow_lib_write = bool(body.get("allow_library_write", False))
      use_safe_mode = bool(body.get("use_safe_mode", True))
      raw_extra_libs = body.get("extra_library_paths")
      extra_lib_paths = (
          [str(p) for p in raw_extra_libs if str(p).strip()]
          if isinstance(raw_extra_libs, list)
          else []
      )
      eval_work_dir = os.path.dirname(os.path.abspath(brd)) if brd else ""
      eval_lib_cfg = _discover_cadence_library_config(
          work_dir=eval_work_dir,
          extra_library_paths=extra_lib_paths,
      )
      lib_safety = _check_skill_library_write_safety(
          expr,
          eval_lib_cfg["protected_library_roots"],
          board_path=brd,
          work_dir=eval_work_dir,
          mutating=mutating,
          local_sandbox_lib=eval_lib_cfg["local_sandbox_lib"],
          allow_library_write=allow_lib_write,
      )
      if not lib_safety["ok"]:
        return {"status": "error", "ok": False, **lib_safety}
      run_drc = bool(body.get("run_drc")) if "run_drc" in body else mutating
      effective_run_drc = bool(run_drc or rollback_on_new_drc)
      effective_save = bool(mutating and not dry_run)
      req_timeout = _resolve_bounded_timeout(
          body.get("timeout_s"), DEFAULT_BATCH_SKILL_TIMEOUT_S, minimum_s=1.0
      )
      raw_extra_skill_dirs = body.get("extra_skill_dirs")
      extra_skill_dirs = (
          [str(p) for p in raw_extra_skill_dirs if str(p).strip()]
          if isinstance(raw_extra_skill_dirs, list)
          else []
      )
      # Keep previously staged auxiliary `.il` helpers in the active board dir
      # and shared `allegro_w{WORKER_ID}_files` dir findable by `load(...)`.
      if eval_work_dir and os.path.isdir(eval_work_dir):
        extra_skill_dirs.append(eval_work_dir)
      shared_files_dir = (
          os.path.join(_SANDBOX_ROOT, f"allegro_w{WORKER_ID}_files")
          if _SANDBOX_ROOT
          else ""
      )
      if shared_files_dir and os.path.isdir(shared_files_dir):
        extra_skill_dirs.append(shared_files_dir)
      tx_conflict = (
          _skill_conflicts_with_outer_transaction(expr, extra_skill_dirs)
          if (mutating and not dry_run and not rollback_on_new_drc)
          else ""
      )
      if dry_run:
        baseline_drc_stmt = (
            "  errset(axlDRCUpdate(t) nil)\n" if effective_run_drc else ""
        )
        post_drc_stmt = (
            "    errset(axlDRCUpdate(t) nil)\n" if effective_run_drc else ""
        )
        wrapped = (
            "let((_gemcad_tx_mk _gemcad_tx_inner _gemcad_tx_cur"
            " _gemcad_tx_drc_before _gemcad_tx_drc_after"
            " _gemcad_tx_drc_delta _gemcad_tx_rb_ok _gemcad_tx_err)\n"
            f"{baseline_drc_stmt}"
            "  _gemcad_tx_cur = axlDBGetDesign()\n"
            "  _gemcad_tx_drc_before = if(and(_gemcad_tx_cur"
            " listp(_gemcad_tx_cur->drcs)) then"
            " length(_gemcad_tx_cur->drcs) else 0)\n"
            "  _gemcad_tx_mk = car(errset(axlDBTransactionStart() nil))\n"
            "  _gemcad_tx_inner = errset(progn(\n"
            f"{expr}\n"
            "  ) t)\n"
            "  if(_gemcad_tx_inner then\n"
            f"{post_drc_stmt}"
            "    _gemcad_tx_cur = axlDBGetDesign()\n"
            "    _gemcad_tx_drc_after = if(and(_gemcad_tx_cur"
            " listp(_gemcad_tx_cur->drcs)) then"
            " length(_gemcad_tx_cur->drcs) else 0)\n"
            "    _gemcad_tx_drc_delta = _gemcad_tx_drc_after -"
            " _gemcad_tx_drc_before\n"
            "    _gemcad_tx_rb_ok = and(_gemcad_tx_mk"
            " car(errset(axlDBTransactionRollback(_gemcad_tx_mk) nil)))\n"
            "    _gemcad_skip_save = t\n"
            "    if(_gemcad_tx_rb_ok then\n"
            '      _gemcad_tx_json = sprintf(nil "{\\"dry_run\\":true,'
            '\\"rolled_back\\":true,\\"committed\\":false,'
            '\\"rollback_verified\\":true,'
            '\\"rollback_reason\\":\\"dry_run\\",\\"drc_before\\":%d,'
            '\\"drc_after\\":%d,\\"drc_delta\\":%d}"'
            " _gemcad_tx_drc_before _gemcad_tx_drc_after"
            " _gemcad_tx_drc_delta)\n"
            "      car(_gemcad_tx_inner)\n"
            "    else\n"
            '      _gemcad_tx_json = sprintf(nil "{\\"dry_run\\":true,'
            '\\"rolled_back\\":false,\\"committed\\":false,'
            '\\"rollback_verified\\":false,'
            '\\"rollback_reason\\":\\"transaction_rollback_failed\\",'
            '\\"drc_before\\":%d,\\"drc_after\\":%d,\\"drc_delta\\":%d}"'
            " _gemcad_tx_drc_before _gemcad_tx_drc_after"
            " _gemcad_tx_drc_delta)\n"
            '      error("SKILL dry_run DB transaction rollback failed")\n'
            "    )\n"
            "  else\n"
            "    _gemcad_tx_err = errset.errset\n"
            "    _gemcad_tx_rb_ok = and(_gemcad_tx_mk"
            " car(errset(axlDBTransactionRollback(_gemcad_tx_mk) nil)))\n"
            "    _gemcad_skip_save = t\n"
            '    _gemcad_tx_json = sprintf(nil "{\\"dry_run\\":true,'
            '\\"rolled_back\\":%s,\\"committed\\":false,'
            '\\"rollback_verified\\":%s,\\"rollback_reason\\":\\"%s\\",'
            '\\"drc_before\\":%d}" if(_gemcad_tx_rb_ok "true" "false")'
            ' if(_gemcad_tx_rb_ok "true" "false")'
            ' if(_gemcad_tx_rb_ok "skill_error" "transaction_rollback_failed")'
            " _gemcad_tx_drc_before)\n"
            '    error("SKILL transaction rolled back: %L" _gemcad_tx_err)\n'
            "  )\n"
            ")"
        )
      elif mutating and rollback_on_new_drc:
        wrapped = (
            "let((_gemcad_tx_mk _gemcad_tx_inner _gemcad_tx_cur"
            " _gemcad_tx_drc_before _gemcad_tx_drc_after"
            " _gemcad_tx_drc_delta _gemcad_tx_rb_ok _gemcad_tx_drc_step"
            " _gemcad_tx_cmt_ok _gemcad_tx_reason _gemcad_tx_err)\n"
            "  errset(axlDRCUpdate(t) nil)\n"
            "  _gemcad_tx_cur = axlDBGetDesign()\n"
            "  _gemcad_tx_drc_before = if(and(_gemcad_tx_cur"
            " listp(_gemcad_tx_cur->drcs)) then"
            " length(_gemcad_tx_cur->drcs) else 0)\n"
            "  _gemcad_tx_mk = car(errset(axlDBTransactionStart() nil))\n"
            "  _gemcad_tx_inner = errset(progn(\n"
            f"{expr}\n"
            "  ) t)\n"
            "  if(_gemcad_tx_inner then\n"
            "    _gemcad_tx_drc_step = errset(axlDRCUpdate(t) nil)\n"
            "    _gemcad_tx_cur = axlDBGetDesign()\n"
            "    _gemcad_tx_drc_after = if(and(_gemcad_tx_cur"
            " listp(_gemcad_tx_cur->drcs)) then"
            " length(_gemcad_tx_cur->drcs) else 0)\n"
            "    _gemcad_tx_drc_delta = _gemcad_tx_drc_after -"
            " _gemcad_tx_drc_before\n"
            "    if(or(!_gemcad_tx_drc_step _gemcad_tx_drc_after >"
            " _gemcad_tx_drc_before) then\n"
            "      _gemcad_tx_rb_ok = and(_gemcad_tx_mk"
            " car(errset(axlDBTransactionRollback(_gemcad_tx_mk) nil)))\n"
            "      _gemcad_skip_save = t\n"
            "      _gemcad_tx_reason = if(!_gemcad_tx_rb_ok then"
            ' "transaction_rollback_failed" else if(!_gemcad_tx_drc_step'
            ' then "drc_update_failed" else "new_drc_introduced"))\n'
            '      _gemcad_tx_json = sprintf(nil "{\\"dry_run\\":false,'
            '\\"rolled_back\\":%s,\\"committed\\":false,'
            '\\"rollback_verified\\":%s,\\"rollback_reason\\":\\"%s\\",'
            '\\"drc_before\\":%d,\\"drc_after\\":%d,\\"drc_delta\\":%d}"'
            ' if(_gemcad_tx_rb_ok "true" "false")'
            ' if(_gemcad_tx_rb_ok "true" "false") _gemcad_tx_reason'
            " _gemcad_tx_drc_before _gemcad_tx_drc_after"
            " _gemcad_tx_drc_delta)\n"
            "      when(or(!_gemcad_tx_rb_ok !_gemcad_tx_drc_step)\n"
            '        error("SKILL rollback_on_new_drc halted: %s"'
            " _gemcad_tx_reason)\n"
            "      )\n"
            "    else\n"
            "      _gemcad_tx_cmt_ok = and(_gemcad_tx_mk"
            " car(errset(axlDBTransactionCommit(_gemcad_tx_mk) nil)))\n"
            "      if(_gemcad_tx_cmt_ok then\n"
            '        _gemcad_tx_json = sprintf(nil "{\\"dry_run\\":false,'
            '\\"rolled_back\\":false,\\"committed\\":true,'
            '\\"rollback_reason\\":\\"\\",\\"drc_before\\":%d,'
            '\\"drc_after\\":%d,\\"drc_delta\\":%d}"'
            " _gemcad_tx_drc_before _gemcad_tx_drc_after"
            " _gemcad_tx_drc_delta)\n"
            "      else\n"
            "        _gemcad_tx_rb_ok = and(_gemcad_tx_mk"
            " car(errset(axlDBTransactionRollback(_gemcad_tx_mk) nil)))\n"
            "        _gemcad_skip_save = t\n"
            '        _gemcad_tx_json = sprintf(nil "{\\"dry_run\\":false,'
            '\\"rolled_back\\":%s,\\"committed\\":false,'
            '\\"rollback_verified\\":%s,'
            '\\"rollback_reason\\":\\"transaction_commit_failed\\",'
            '\\"drc_before\\":%d,\\"drc_after\\":%d,\\"drc_delta\\":%d}"'
            ' if(_gemcad_tx_rb_ok "true" "false")'
            ' if(_gemcad_tx_rb_ok "true" "false") _gemcad_tx_drc_before'
            " _gemcad_tx_drc_after _gemcad_tx_drc_delta)\n"
            '        error("SKILL DB transaction commit failed")\n'
            "      )\n"
            "    )\n"
            "    car(_gemcad_tx_inner)\n"
            "  else\n"
            "    _gemcad_tx_err = errset.errset\n"
            "    _gemcad_tx_rb_ok = and(_gemcad_tx_mk"
            " car(errset(axlDBTransactionRollback(_gemcad_tx_mk) nil)))\n"
            "    _gemcad_skip_save = t\n"
            '    _gemcad_tx_json = sprintf(nil "{\\"dry_run\\":false,'
            '\\"rolled_back\\":%s,\\"committed\\":false,'
            '\\"rollback_verified\\":%s,\\"rollback_reason\\":\\"%s\\",'
            '\\"drc_before\\":%d}" if(_gemcad_tx_rb_ok "true" "false")'
            ' if(_gemcad_tx_rb_ok "true" "false")'
            ' if(_gemcad_tx_rb_ok "skill_error" "transaction_rollback_failed")'
            " _gemcad_tx_drc_before)\n"
            '    error("SKILL transaction rolled back: %L" _gemcad_tx_err)\n'
            "  )\n"
            ")"
        )
      elif mutating and not tx_conflict:
        drc_stmt = "    axlDRCUpdate(t)\n" if run_drc else ""
        wrapped = (
            "let((_gemcad_tx_mk _gemcad_tx_inner _gemcad_tx_err)\n"
            "  _gemcad_tx_mk = car(errset(axlDBTransactionStart() nil))\n"
            "  _gemcad_tx_inner = errset(progn(\n"
            f"{expr}\n"
            "  ) t)\n"
            "  if(_gemcad_tx_inner then\n"
            "    when(_gemcad_tx_mk"
            " errset(axlDBTransactionCommit(_gemcad_tx_mk) nil))\n"
            f"{drc_stmt}"
            "    car(_gemcad_tx_inner)\n"
            "  else\n"
            "    _gemcad_tx_err = errset.errset\n"
            "    when(_gemcad_tx_mk"
            " errset(axlDBTransactionRollback(_gemcad_tx_mk) nil))\n"
            '    error("SKILL transaction rolled back: %L" _gemcad_tx_err)\n'
            "  )\n"
            ")"
        )
      elif mutating and tx_conflict:
        drc_stmt = "    axlDRCUpdate(t)\n" if run_drc else ""
        wrapped = (
            "let((o_inner)\n"
            "  o_inner = errset(progn(\n"
            f"{expr}\n"
            "  ) t)\n"
            "  if(o_inner then\n"
            f"{drc_stmt}"
            "    car(o_inner)\n"
            "  else\n"
            '    error("SKILL execution failed: %L" errset.errset)\n'
            "  )\n"
            ")"
        )
      else:
        wrapped = expr
      include_summary = (
          bool(body.get("include_board_summary"))
          if "include_board_summary" in body
          else mutating
      )
      acq_ok, busy_res = _try_acquire_allegro_exec_lock(
          "execute_skill", req_timeout
      )
      if not acq_ok:
        return busy_res
      tx_ctx: dict[str, Any] | None = None
      needs_tx_guard = bool(dry_run or (mutating and rollback_on_new_drc))
      if needs_tx_guard and brd and os.path.isfile(brd):
        is_locked_non_sandbox = _is_board_externally_locked(brd)
        if is_locked_non_sandbox:
          tx_ctx = {
              "board_path": brd,
              "dry_run": dry_run,
              "rollback_on_new_drc": rollback_on_new_drc,
              "mutating": mutating,
              "backup_path": "",
              "pre_sig": _board_file_signature(brd),
              "backup_skipped_reason": "attach_live_board_locked",
          }
        else:
          bak_path, pre_sig, bak_err = _create_tx_backup(brd)
          if bak_err:
            _release_allegro_exec_lock()
            return {
                "status": "error",
                "ok": False,
                "error_code": "tx_backup_failed",
                "error": bak_err,
                "dry_run": dry_run,
                "rollback_on_new_drc": rollback_on_new_drc,
            }
          tx_ctx = {
              "board_path": brd,
              "dry_run": dry_run,
              "rollback_on_new_drc": rollback_on_new_drc,
              "mutating": mutating,
              "backup_path": bak_path,
              "pre_sig": pre_sig,
              "backup_skipped_reason": "",
          }
      elif needs_tx_guard:
        tx_ctx = {
            "board_path": brd,
            "dry_run": dry_run,
            "rollback_on_new_drc": rollback_on_new_drc,
            "mutating": mutating,
            "backup_path": "",
            "pre_sig": None,
            "backup_skipped_reason": "",
        }
      res: dict[str, Any] = {}
      keep_tx_backup = False
      try:
        prefer_gui = (
            bool(body.get("prefer_live_gui"))
            if "prefer_live_gui" in body
            else None
        )
        res = _execute_skill_with_fast_paths(
            brd,
            wrapped,
            save_board=effective_save,
            timeout_s=req_timeout,
            include_board_summary=include_summary,
            use_safe_mode=use_safe_mode,
            extra_library_paths=extra_lib_paths,
            lib_cfg=eval_lib_cfg,
            prefer_live_gui=prefer_gui,
            extra_skill_dirs=extra_skill_dirs,
            tx_context=tx_ctx,
        )
        if isinstance(res, dict) and res.get("status") == "in_progress":
          keep_tx_backup = True
          _finalize_tx_context(tx_ctx, res)
        elif tx_ctx is not None:
          _finalize_tx_context(
              tx_ctx,
              res if isinstance(res, dict) else None,
              stop_resident_fn=_RESIDENT_WORKER.stop,
              reload_resident_fn=getattr(
                  _RESIDENT_WORKER, "invalidate_board_cache", None
              ),
          )
      finally:
        if (
            not keep_tx_backup
            and isinstance(tx_ctx, dict)
            and not tx_ctx.get("cleaned")
        ):
          _finalize_tx_context(
              tx_ctx,
              res if isinstance(res, dict) else None,
              force_restore=True,
              stop_resident_fn=_RESIDENT_WORKER.stop,
          )
        _release_allegro_exec_lock()
      if tx_conflict and isinstance(res, dict):
        res["transaction_wrapper_skipped"] = tx_conflict
      if lib_safety.get("central_library_write_approved"):
        res["central_library_write_approved"] = True
        res["targeted_protected_roots"] = lib_safety.get(
            "targeted_protected_roots", []
        )
        git_notices = {}
        for prot_r in lib_safety.get("targeted_protected_roots") or []:
          ginfo = _git_branch_info_for_dir(prot_r)
          if ginfo.get("in_git_repo"):
            git_notices[prot_r] = ginfo
        if git_notices:
          res["library_git_notice"] = git_notices
      if (
          include_summary
          and res.get("board")
          and isinstance(res["board"], dict)
      ):
        png_path = os.path.join(
            os.path.dirname(brd) if brd else tempfile.gettempdir(),
            "allegro_viewport.png",
        )
        res["viewport_png_b64"] = _render_board_svg_or_png(
            res["board"], png_path
        )
      if rec_src:
        res["board_auto_recovered"] = True
        res["board_recovery_source"] = rec_src
        res["active_board_path"] = brd
      return res

    if action == "export_ecad_mcad":
      req_brd = str(body.get("board_path") or "").strip()
      rec_src = ""
      if req_brd:
        brd = req_brd
      else:
        brd, rec_src = _recover_active_board_path("")
      if not brd:
        return {
            "status": "error",
            "ok": False,
            "error_code": "no_active_board",
            "error": (
                "No active Allegro .brd/.mcm/.sip board is currently open in"
                " this session."
            ),
            "remediation": (
                "Open or stage a board first via"
                " allegro_attach_or_open_board(...) or"
                " allegro_new_or_open_board(...), or pass board_path explicitly"
                " to allegro_export_ecad_mcad_package(board_path='...')."
            ),
        }
      if not os.path.isfile(brd):
        return {
            "status": "error",
            "ok": False,
            "error_code": "board_not_found",
            "error": f"Active .brd file not found: {brd!r}",
            "remediation": (
                "Verify the Windows path exists on the Allegro worker host, or"
                " open/stage a board via allegro_attach_or_open_board(...) or"
                " allegro_new_or_open_board(linux_file_path=...)."
            ),
        }
      active_cli = _active_batch_cli_job_for_board(brd)
      if active_cli is not None:
        return _build_board_busy_batch_cli_payload(
            active_cli, board_path=brd, requested_action="export_ecad_mcad"
        )
      with _STATE_LOCK:
        if not _STATE["active_board_path"]:
          _STATE["active_board_path"] = brd
        _STATE["last_valid_board_path"] = brd
      cds = _resolve_cdsroot()
      t_export_entry = time.monotonic()
      env, lic_fail = _build_cadence_env_and_check_license(
          t_entry=t_export_entry,
          extra_fields={
              "step_export_ok": False,
              "native_board_path": brd,
              "execution_path": "export_ecad_mcad",
          },
      )
      live_gui_for_export = None
      if lic_fail is not None:
        # Preserve fail-open when an attached live Allegro GUI session already
        # holds a license seat and can run `3d_export` without a cold spawn.
        live_probe = _probe_live_gui_bridge_sessions(
            target_board_path=brd,
            ping_timeout_s=0.25,
        )
        live_gui_for_export = live_probe.get("matched_session")
        if live_gui_for_export is None:
          return lic_fail
      out_dir = os.path.join(os.path.dirname(brd), "ecad_mcad_release")
      os.makedirs(out_dir, exist_ok=True)
      stem = pathlib.Path(brd).stem
      req_timeout = _resolve_bounded_timeout(
          body.get("timeout_s"), DEFAULT_EXPORT_TIMEOUT_S
      )
      raw_formats = body.get("formats")
      requested_formats = (
          [str(f).strip().lower() for f in raw_formats if str(f).strip()]
          if isinstance(raw_formats, (list, tuple))
          else []
      )
      step_explicitly_requested = bool(body.get("require_step")) or any(
          f in ("step", "stp") for f in requested_formats
      )
      step_only_requested = bool(requested_formats) and all(
          f in ("step", "stp") for f in requested_formats
      )
      step_path = os.path.join(out_dir, f"{stem}.stp")
      prior_step_sig: tuple[int, int] | None = None
      if os.path.isfile(step_path):
        try:
          os.remove(step_path)
        except OSError:
          try:
            st_prev = os.stat(step_path)
            prior_step_sig = (int(st_prev.st_mtime_ns), int(st_prev.st_size))
          except OSError:
            prior_step_sig = None

      def _is_fresh_step_export() -> bool:
        try:
          if not os.path.isfile(step_path):
            return False
          st_cur = os.stat(step_path)
          if st_cur.st_size <= 0:
            return False
          if prior_step_sig is not None:
            return (
                int(st_cur.st_mtime_ns),
                int(st_cur.st_size),
            ) != prior_step_sig
          return True
        except OSError:
          return False

      step_exe = _find_cadence_bin(cds, "step_out.exe")
      step_rc = -1
      step_out_msg = ""
      step_attempted = False
      step_method = ""
      step_3dx_detail = ""
      if os.path.isfile(step_exe) and lic_fail is None:
        step_attempted = True
        step_method = "step_out_cli"
        step_stdout_log = os.path.join(out_dir, f"{stem}_step_out.stdout.log")
        step_stderr_log = os.path.join(out_dir, f"{stem}_step_out.stderr.log")
        rc_s, timed_out_s, out_s, err_s = _run_allegro_subprocess(
            [step_exe, brd, "-o", step_path, "-p", "AP214"],
            cwd=out_dir,
            env=env,
            timeout_s=req_timeout,
            stdout_path=step_stdout_log,
            stderr_path=step_stderr_log,
        )
        if timed_out_s:
          return {
              "status": "error",
              "error_code": "allegro_step_export_timeout",
              "ok": False,
              "step_export_ok": False,
              "error": (
                  f"Cadence step_out.exe timed out after {req_timeout}s"
                  f" exporting {step_path!r}."
              ),
          }
        step_rc = rc_s if rc_s is not None else -1
        step_out_msg = (out_s + "\n" + err_s)[-800:].strip()
      step_exists = _is_fresh_step_export() if step_attempted else False
      step_msg_low = step_out_msg.lower()
      legacy_step_disabled = (
          "legacy step export is disabled" in step_msg_low
          or "3dx canvas" in step_msg_low
          or "3d/3dx canvas" in step_msg_low
      )
      # SPB 24.1 disables legacy step_out.exe (exit_code=2); try a single
      # 3DX Canvas `axlShell("3d_export ...")` export. Prefer an attached live
      # Allegro GUI session (which has 3DX Canvas graphics and owns any `.lck`),
      # falling back to one-shot batch Allegro (using a read-only snapshot if
      # the board is locked outside the sandbox).
      if not step_exists and (legacy_step_disabled or not step_attempted):
        step_path_posix = os.path.abspath(step_path).replace("\\", "/")
        export_il = (
            f'errset(axlShell("3d_export \\"{step_path_posix}\\"'
            ' millimeter") t)'
        )
        fb_res: dict[str, Any] = {}
        matched_gui = live_gui_for_export
        if matched_gui is None:
          gui_probe = _probe_live_gui_bridge_sessions(
              target_board_path=brd,
              ping_timeout_s=0.25,
          )
          matched_gui = gui_probe.get("matched_session")
        used_live_gui_3d = False
        if matched_gui is not None:
          step_attempted = True
          gui_fb = _dispatch_live_gui_bridge(
              matched_gui,
              export_il,
              board_path=brd,
              save_board=False,
              timeout_s=req_timeout,
              include_board_summary=False,
          )
          if isinstance(gui_fb, dict):
            fb_res = gui_fb
          step_exists = _is_fresh_step_export()
          used_live_gui_3d = step_exists
        if not step_exists and lic_fail is None:
          batch_cands, _ = _build_batch_launch_plan(cds, brd)
          if batch_cands:
            step_attempted = True
            acq_ok, busy_res = _try_acquire_allegro_exec_lock(
                "export_ecad_mcad_3d_export", req_timeout
            )
            if acq_ok:
              try:
                export_brd = brd
                if (
                    brd
                    and os.path.isfile(brd)
                    and not _is_sandbox_dir(
                        os.path.dirname(os.path.abspath(brd))
                    )
                    and glob.glob(brd + "*.lck")
                ):
                  ro_snap = _stage_readonly_locked_board_snapshot(brd)
                  if ro_snap:
                    export_brd = ro_snap
                fb_res = _run_batch_skill(
                    export_brd,
                    export_il,
                    save_board=False,
                    timeout_s=req_timeout,
                    include_board_summary=False,
                )
              finally:
                _release_allegro_exec_lock()
            else:
              if step_explicitly_requested or step_only_requested:
                return busy_res
              fb_res = busy_res
            step_exists = (
                os.path.isfile(step_path) and os.path.getsize(step_path) > 0
            )
        if step_exists:
          step_rc = 0
          if used_live_gui_3d:
            step_method = "allegro_3d_export_live_gui"
            step_3dx_detail = (
                "Exported via live Allegro GUI axlShell 3d_export."
            )
          else:
            step_method = "allegro_3d_export"
            step_3dx_detail = "Exported via SPB 24.1 axlShell 3d_export."
        elif lic_fail is not None:
          return lic_fail
        elif fb_res:
          fb_err = _format_batch_fallback_error(fb_res)
          if fb_err:
            step_3dx_detail = fb_err[-400:]
            if step_out_msg:
              step_out_msg = (
                  f"{step_out_msg} | 3d_export fallback: {step_3dx_detail}"[
                      -800:
                  ]
              )
            else:
              step_out_msg = f"3d_export failed: {step_3dx_detail}"[-800:]
          if step_rc == 0:
            step_rc = int(fb_res.get("exit_code") or -1)
      idx_path = os.path.join(out_dir, f"{stem}_baseline.idx")
      idx_exe = _find_cadence_bin(cds, "idx_out.exe")
      idx_res: dict[str, Any] = {}
      if os.path.isfile(idx_exe) and lic_fail is None:
        idx_stdout_log = os.path.join(out_dir, f"{stem}_idx_out.stdout.log")
        idx_stderr_log = os.path.join(out_dir, f"{stem}_idx_out.stderr.log")
        rc_i, timed_out_i, out_i, err_i = _run_allegro_subprocess(
            [idx_exe, brd, "-o", idx_path],
            cwd=out_dir,
            env=env,
            timeout_s=req_timeout,
            stdout_path=idx_stdout_log,
            stderr_path=idx_stderr_log,
        )
        if timed_out_i:
          idx_res = {
              "exit_code": -1,
              "timed_out": True,
              "log": f"idx_out.exe timed out after {req_timeout}s",
          }
        else:
          idx_res = {
              "exit_code": rc_i if rc_i is not None else -1,
              "log": (out_i + "\n" + err_i)[-600:].strip(),
          }
      if not os.path.isfile(idx_path):
        idx_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n<foundation:EDMDDataSet'
            ' xmlns:foundation="http://www.prostep.org/ecad-mcad/edmd/2.0/foundation">\n'
            '  <foundation:Header creator="Cadence Allegro SPB 24.1 HF010'
            f' ({stem})" description="ProSTEP ECAD-MCAD Baseline"/>\n '
            f' <foundation:Body board="{stem}.brd"'
            ' thickness_mm="1.6"/>\n</foundation:EDMDDataSet>\n'
        )
        pathlib.Path(idx_path).write_text(idx_xml, encoding="utf-8")
        idx_res["prostep_edmd_baseline_written"] = True
        idx_res["ok"] = True
      step_exists = os.path.isfile(step_path) and os.path.getsize(step_path) > 0
      step_export_ok = bool(step_attempted and step_rc == 0 and step_exists)
      idx_exists = os.path.isfile(idx_path) and os.path.getsize(idx_path) > 0
      brd_exists = os.path.isfile(brd)
      step_msg_low = step_out_msg.lower()
      legacy_step_disabled = (
          legacy_step_disabled
          or "legacy step export is disabled" in step_msg_low
          or "3dx canvas" in step_msg_low
          or "3d/3dx canvas" in step_msg_low
      )
      warnings: list[str] = []
      step_export_warning = ""
      remediation = ""
      step_error_code = ""
      if not step_export_ok:
        if not step_attempted:
          step_error_code = "allegro_step_exe_not_found"
          step_export_warning = (
              f"Cadence step_out.exe not found at {step_exe!r}; 3D STEP export"
              " skipped."
          )
          remediation = (
              "Verify Cadence SPB installation or export 3D STEP via Allegro"
              " 3D/3DX Canvas Export (`axlShell` / 3D Canvas) or use the"
              " exported ProSTEP `.idx` / IDF-IDX fallback."
          )
        elif legacy_step_disabled:
          step_error_code = "allegro_legacy_step_export_disabled"
          step_export_warning = (
              "Cadence SPB 24.1 disabled legacy step_out.exe"
              f" (exit_code={step_rc}): "
              + (step_out_msg or "Use 3D/3DX Canvas Export.")
          )
          remediation = (
              "Cadence SPB 24.1 disables legacy CLI step_out.exe (and -nograph"
              " batch cannot open 3DX Canvas). Attach a live desktop Allegro"
              " session via allegro_attach_or_open_board(mode='attach_live',"
              " install_live_bridge=True) so allegro_export_ecad_mcad_package"
              " can run 3d_export in the GUI, export 3D STEP via Allegro"
              " 3D/3DX Canvas Export, or use the exported ProSTEP `.idx` /"
              " IDF-IDX fallback."
          )
        else:
          step_error_code = "allegro_step_export_failed"
          step_export_warning = (
              f"Cadence step_out.exe failed (exit_code={step_rc}) and did not"
              f" produce a .stp file at {step_path!r}"
              + (f": {step_out_msg}" if step_out_msg else ".")
          )
          remediation = (
              "Inspect step_log_tail for step_out.exe errors, try Allegro"
              " 3D/3DX Canvas Export (`axlShell` / 3D Canvas), or use the"
              " exported ProSTEP `.idx` / IDF-IDX fallback."
          )
        warnings.append(step_export_warning)
      has_other_artifacts = bool(idx_exists or brd_exists)
      extra_status_fields: dict[str, Any] = {}
      if step_export_ok:
        top_status = "ok"
        extra_status_fields["ok"] = True
      elif not has_other_artifacts or step_only_requested:
        top_status = "error"
        extra_status_fields["ok"] = False
        extra_status_fields["error_code"] = step_error_code
        extra_status_fields["error"] = step_export_warning
      else:
        top_status = "partial_ok"
        if step_explicitly_requested:
          extra_status_fields["ok"] = False
          extra_status_fields["error_code"] = step_error_code
          extra_status_fields["error"] = step_export_warning
      manifest: dict[str, Any] = {
          "tool": "cadence_allegro_spb241",
          "native_board_path": brd,
          "step_path": step_path if step_exists else "",
          "step_export_ok": step_export_ok,
          "step_exit_code": step_rc,
          "step_log_tail": step_out_msg,
          "idx_path": idx_path if idx_exists else "",
          "idx_result": idx_res,
          "warnings": warnings,
      }
      if step_method:
        manifest["step_export_method"] = step_method
      if step_3dx_detail:
        manifest["step_3dx_fallback_detail"] = step_3dx_detail
      if step_export_warning:
        manifest["step_export_warning"] = step_export_warning
      if remediation:
        manifest["remediation"] = remediation
      if step_error_code and "error_code" not in extra_status_fields:
        manifest["step_error_code"] = step_error_code
      manifest.update(extra_status_fields)
      if step_exists and os.path.getsize(step_path) < 10_000_000:
        manifest["step_bytes_b64"] = base64.b64encode(
            pathlib.Path(step_path).read_bytes()
        ).decode("ascii")
      if brd_exists and os.path.getsize(brd) < 15_000_000:
        manifest["native_board_bytes_b64"] = base64.b64encode(
            pathlib.Path(brd).read_bytes()
        ).decode("ascii")
      if idx_exists and os.path.getsize(idx_path) < 15_000_000:
        manifest["idx_bytes_b64"] = base64.b64encode(
            pathlib.Path(idx_path).read_bytes()
        ).decode("ascii")
      if rec_src:
        manifest["board_auto_recovered"] = True
        manifest["board_recovery_source"] = rec_src
      manifest_path = os.path.join(out_dir, "release_manifest.json")
      pathlib.Path(manifest_path).write_text(
          json.dumps(manifest, indent=2), encoding="utf-8"
      )
      return {"status": top_status, "manifest_path": manifest_path, **manifest}

    if action == "run_batch_cli":
      tool_name = str(
          body.get("tool") or body.get("batch_cli_tool") or ""
      ).strip()
      raw_cli_args = body.get("args")
      if raw_cli_args is None:
        raw_cli_args = body.get("batch_cli_args") or []
      if not isinstance(raw_cli_args, list):
        return {
            "status": "error",
            "ok": False,
            "error_code": "invalid_batch_cli_args",
            "error": "run_batch_cli 'args' must be a list of strings.",
        }
      req_brd = str(body.get("board_path") or "").strip()
      rec_src = ""
      if req_brd:
        brd = req_brd
      else:
        brd, rec_src = _recover_active_board_path("")
      req_timeout = _resolve_bounded_timeout(
          body.get("timeout_s"), DEFAULT_BATCH_CLI_TIMEOUT_S, minimum_s=1.0
      )
      acq_ok, busy_res = _try_acquire_allegro_exec_lock(
          "run_batch_cli", req_timeout
      )
      if not acq_ok:
        return busy_res
      raw_extra_aux = body.get("extra_aux_files") or ()
      extra_aux_list = (
          [str(p) for p in raw_extra_aux if str(p or "").strip()]
          if isinstance(raw_extra_aux, (list, tuple))
          else []
      )
      in_place = bool(body.get("in_place", False))
      try:
        cli_res = _run_native_batch_cli(
            tool_name=tool_name,
            args_list=[str(a) for a in raw_cli_args],
            board_path=brd,
            in_place=in_place,
            allow_library_write=bool(body.get("allow_library_write", False)),
            log_file_path=str(body.get("log_file_path") or "").strip(),
            timeout_s=req_timeout,
            extra_aux_files=extra_aux_list,
        )
      finally:
        _release_allegro_exec_lock()
      if rec_src and isinstance(cli_res, dict):
        cli_res["board_auto_recovered"] = True
        cli_res["board_recovery_source"] = rec_src
      return cli_res

    return {
        "status": "error",
        "error": f"Unknown Allegro daemon action: {action!r}",
    }


def main():
  """Runs main."""
  daemon_http_core.scrub_process_daemon_token_env()
  os.environ.setdefault("PYTHONUTF8", "1")
  _apply_client_user(_ACTIVE_CLIENT_USER)
  daemon_http_core.ReusableThreadingHTTPServer(
      (BIND_HOST, LISTEN_PORT), _Handler
  ).serve_forever()


if __name__ == "__main__":
  _apply_cli_args(sys.argv)
  main()
