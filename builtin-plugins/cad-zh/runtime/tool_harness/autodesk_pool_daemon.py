"""Windows STA COM and CLI worker daemon for the Autodesk CAD/BIM suite.

Runs a dedicated Single-Threaded Apartment (STA) COM thread behind a local
HTTP server (`127.0.0.1:8816..8819`) for:
  1. Autodesk Inventor Professional (`Inventor.Application` COM):
  non-destructive
     live attach, working-copy isolation, Python COM script execution, parameter
     sweeps, B-Rep/assembly inspection, viewport rendering, and STEP/STL export.
  2. Autodesk AutoCAD & Verticals (`accoreconsole.exe` headless batch with
     `/i` + `/s`, live `AutoCAD.Application` COM, AutoCAD Mechanical /
     Electrical / Architecture / Civil 3D, AutoCAD LT detection, and DWG
     TrueView).
  3. Autodesk Fusion (`Fusion360.exe`), Revit (`Revit.exe`), and Vault
     process/install discovery plus Fusion local MCP options inspection.
"""

from __future__ import annotations

import ast
import base64
import contextlib
import glob
import hashlib
import io
import json
import math
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import zlib

# pylint: disable=g-import-not-at-top
try:
  from tool_harness import daemon_http_core
except ImportError:
  import daemon_http_core  # type: ignore[import-not-found,no-redef]
try:
  import license_preflight
except ImportError:
  try:
    import license_preflight  # type: ignore[import-not-found,no-redef]
  except ImportError:
    license_preflight = None  # type: ignore[assignment]
# pylint: enable=g-import-not-at-top

DAEMON_VERSION = "v2_gemcad_autodesk_placeholder"
os.environ["PYTHONUTF8"] = "1"
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

DEFAULT_EXEC_TIMEOUT_S = 60.0
MAX_EXEC_TIMEOUT_CEILING_S = 240.0
MIN_EXEC_TIMEOUT_S = 5.0
MAX_POST_BODY_BYTES = daemon_http_core.DEFAULT_MAX_POST_BODY_BYTES
MAX_INLINE_ARTIFACT_BYTES = 12 * 1024 * 1024

WORKER_ID, LISTEN_PORT, BRIDGE_ONLY, BIND_HOST = (
    daemon_http_core.parse_worker_cli_args(sys.argv, default_port=8816)
)

INVENTOR_STEP_TRANSLATOR_CLSID = "{90AF7F40-0C01-11D5-8E83-0010B541CD80}"
INVENTOR_STL_TRANSLATOR_CLSID = "{533E9A98-FC3B-11D4-8E7E-0010B541CD80}"
INVENTOR_PART_DOC_TYPE = 12290
INVENTOR_ASSEMBLY_DOC_TYPE = 12291
INVENTOR_DRAWING_DOC_TYPE = 12292

AUTODESK_PROCESS_NAMES = (
    "inventor.exe",
    "invro.exe",
    "fusion360.exe",
    "fusion.exe",
    "fusionlauncher.exe",
    "acad.exe",
    "acadlt.exe",
    "accoreconsole.exe",
    "revit.exe",
    "dwgviewr.exe",
    "connectivity.vaultpro.exe",
    "navisworks.exe",
    "roamer.exe",
)

AUTODESK_EXTENSIONS = frozenset({
    ".ipt",
    ".iam",
    ".idw",
    ".ipn",
    ".f3d",
    ".f3z",
    ".dwg",
    ".dxf",
    ".rvt",
    ".rfa",
    ".nwd",
    ".nwc",
    ".nwf",
    ".ifc",
    ".step",
    ".stp",
})

_DESTRUCTIVE_LIVE_TOKENS = (
    ".quit(",
    "taskkill",
    "stop-process",
    "os.kill",
)


ACTIVE_CLIENT_USER = daemon_http_core.resolve_client_user(sys.argv, os.environ)
_AUTODESK_AUTH_TOKEN_ENV_KEYS = (
    "GEMCAD_AUTODESK_DAEMON_TOKEN",
    "GEMCAD_DAEMON_TOKEN",
    "GEMCAD_LOOPBACK_TOKEN",
)
AUTH_TOKEN = daemon_http_core.resolve_daemon_auth_token(
    sys.argv,
    os.environ,
    _AUTODESK_AUTH_TOKEN_ENV_KEYS,
    include_loopback_token_path=True,
)


def _resolve_bounded_timeout(
    raw: Any,
    default_s: float = DEFAULT_EXEC_TIMEOUT_S,
    max_s: float = MAX_EXEC_TIMEOUT_CEILING_S,
    minimum_s: float = MIN_EXEC_TIMEOUT_S,
) -> float:
  """Clamps a requested execution timeout into `[minimum_s, max_s]`."""
  return daemon_http_core.resolve_bounded_timeout(
      raw, default_s=default_s, max_s=max_s, minimum_s=minimum_s
  )


def _sanitize_for_json_on_sta(value: Any, depth: int = 0) -> Any:
  """Converts COM proxies and Python values to JSON-safe data on the STA."""
  return daemon_http_core.sanitize_for_json(
      value,
      name_attrs=("FullFileName", "FullName", "DisplayName", "Name"),
      depth=depth,
  )


def _probe_tcp(host: str, port: int, timeout_s: float = 0.25) -> bool:
  return daemon_http_core.probe_tcp(host, port, timeout_s=timeout_s)


def _discover_fusion_mcp_port() -> int:
  """Reads custom Fusion MCP port from NMachineSpecificOptions.xml if set."""
  appdata = os.environ.get("APPDATA", "").strip()
  patterns: list[str] = []
  if appdata:
    patterns.extend([
        os.path.join(
            appdata,
            "Autodesk",
            "Neutron Platform",
            "Options",
            "*",
            "NMachineSpecificOptions.xml",
        ),
        os.path.join(
            appdata,
            "Autodesk",
            "Neutron Platform",
            "Options",
            "NMachineSpecificOptions.xml",
        ),
    ])
  for pat in patterns:
    for hit in sorted(glob.glob(pat)):
      try:
        raw = pathlib.Path(hit).read_bytes()
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
          txt = raw.decode("utf-16", errors="ignore")
        else:
          txt = raw.decode("utf-8", errors="ignore")
        match = re.search(r"MCPServerPort[^>]*Value=[\"'](\d+)[\"']", txt)
        if match:
          return int(match.group(1))
      except OSError:
        continue
  return 27182


def _list_running_autodesk_processes() -> list[dict[str, Any]]:
  """Enumerates running Inventor / AutoCAD / Revit / Navisworks / Fusion."""
  return [
      {
          "pid": proc.pid,
          "exe": proc.exe_name,
          "path": proc.exe_path,
          "flavor": _classify_process_flavor(
              proc.exe_name.lower(), proc.exe_path
          ),
      }
      for proc in daemon_http_core.iter_win32_processes(AUTODESK_PROCESS_NAMES)
  ]


DEFAULT_AUTODESK_MODAL_STALL_TIMEOUT_S = 15.0
DEFAULT_AUTODESK_PRE_EXISTING_MODAL_STALL_S = 6.0
DEFAULT_AUTOCAD_PROMPT_STALL_S = 8.0
DEFAULT_AUTOCAD_IDLE_STALL_S = 45.0
_AUTOCAD_OUTPUT_MAX_BYTES = 1_048_576
_AUTOCAD_INTERACTIVE_PROMPT_RE = re.compile(
    r"(?:^|\n)\s*(?:"
    r"Command:\s*$"
    r"|Specify\s+[^:\n]{1,80}:\s*$"
    r"|Enter\s+[^:\n]{1,80}:\s*$"
    r"|Select\s+objects:\s*$"
    r"|Press\s+ENTER\s+to\s+continue[^\n]*$"
    r"|Really\s+want\s+to\s+discard[^\n]*$"
    r"|Replace\s+it\?\s*\[Yes/No\][^\n]*$"
    r")",
    re.IGNORECASE,
)


def _resolve_autodesk_optional_stall_s(
    explicit_s: float | None,
    env_var: str,
    default_s: float | None,
    *,
    minimum_s: float = 2.0,
) -> float | None:
  """Resolves an optional Autodesk stall timeout (`<=0` or `'off'` disables)."""
  return daemon_http_core.resolve_optional_stall_s(
      explicit_s, env_var, default_s, minimum_s=minimum_s
  )


_PROGRESS_DIALOG_TITLE_TOKENS = (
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
    "meshing",
    "solving",
    "opening",
)
_BLOCKING_DIALOG_OVERRIDE_TOKENS = (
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


def _is_transient_progress_dialog(title: str) -> bool:
  """Returns True for non-interactive progress bars so long tasks aren't cut."""
  low = str(title or "").strip().lower()
  if not low:
    return False
  if any(tok in low for tok in _BLOCKING_DIALOG_OVERRIDE_TOKENS):
    return False
  return any(tok in low for tok in _PROGRESS_DIALOG_TITLE_TOKENS)


def _enumerate_blocking_autodesk_dialogs(
    target_pids: Any = None,
) -> list[dict[str, Any]]:
  """Enumerates visible `#32770` modal dialogs owned by Autodesk processes."""
  if os.name != "nt":
    return []
  pids = {int(p) for p in target_pids or () if int(p or 0) > 0}
  if not pids:
    pids = {int(p["pid"]) for p in _list_running_autodesk_processes()}
  if not pids:
    return []
  rows = daemon_http_core.enum_win32_windows(
      pids,
      include_title=True,
      include_classes=("#32770",),
      include_children=True,
      default_title="(untitled modal dialog)",
      skip_window_fn=lambda title, _cls, _own: _is_transient_progress_dialog(
          title
      ),
  )
  dialogs: list[dict[str, Any]] = []
  for row in rows:
    entry: dict[str, Any] = {
        "hwnd": row["hwnd"],
        "pid": row["pid"],
        "title": row["title"],
    }
    child_texts: list[str] = []
    for child in row.get("children") or ():
      ctxt = str(child.get("text") or "").strip()
      if ctxt and ctxt != row["title"] and ctxt not in child_texts:
        child_texts.append(ctxt[:240])
      if len(child_texts) >= 8:
        break
    if child_texts:
      entry["texts"] = child_texts
    dialogs.append(entry)
  return dialogs


def _sample_win32_process_tree_activity(root_pid: int) -> dict[str, Any]:
  """Samples aggregate Win32 process-tree CPU time and Read/Write/Other I/O."""
  return daemon_http_core.sample_win32_process_tree_activity(root_pid)


_kill_pid_tree = daemon_http_core.kill_pid_tree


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


def _find_autocad_interactive_prompt(stdout_txt: str, stderr_txt: str) -> str:
  """Returns trailing interactive AutoCAD prompt line when waiting for input."""
  for raw in (stdout_txt, stderr_txt):
    if not raw:
      continue
    tail = raw[-800:].rstrip()
    m = _AUTOCAD_INTERACTIVE_PROMPT_RE.search(tail)
    if m:
      return m.group(0).strip()[-180:]
  return ""


def _classify_process_flavor(exe_low: str, exe_path: str) -> str:
  """Maps a Windows process executable name/path to an Autodesk app flavor."""
  low_path = exe_path.lower()
  if exe_low in ("inventor.exe", "invro.exe"):
    return "autodesk_inventor"
  if exe_low in ("fusion360.exe", "fusion.exe", "fusionlauncher.exe"):
    return "autodesk_fusion"
  if exe_low == "acadlt.exe":
    return "autodesk_autocad_lt"
  if exe_low in ("acad.exe", "accoreconsole.exe"):
    if "civil 3d" in low_path or "c3d" in low_path:
      return "autodesk_civil3d"
    return "autodesk_autocad"
  if exe_low == "revit.exe":
    return "autodesk_revit"
  if exe_low in ("roamer.exe", "navisworks.exe"):
    return "autodesk_navisworks"
  if exe_low == "dwgviewr.exe":
    return "autodesk_dwg_trueview"
  if "vault" in exe_low:
    return "autodesk_vault"
  return "autodesk_other"


def _discover_autodesk_installations() -> dict[str, Any]:
  """Discovers installed Autodesk desktop CAD/BIM binaries on Windows."""
  inventor_exes: list[str] = []
  accore_exes: list[str] = []
  acad_exes: list[str] = []
  acadlt_exes: list[str] = []
  civil3d_exes: list[str] = []
  fusion_exes: list[str] = []
  revit_exes: list[str] = []
  navisworks_exes: list[str] = []
  trueview_exes: list[str] = []
  vault_exes: list[str] = []
  revit_mcp_addins: list[str] = []

  if os.name == "nt":
    drives = ("C:", "D:", "E:")
    for drv in drives:
      for hit in sorted(
          glob.glob(
              rf"{drv}\Program Files\Autodesk\Inventor *\Bin\Inventor.exe"
          ),
          reverse=True,
      ):
        if hit not in inventor_exes:
          inventor_exes.append(hit)
      for pat in (
          rf"{drv}\Program Files\Autodesk\AutoCAD *\accoreconsole.exe",
          rf"{drv}\Program Files\Autodesk\AutoCAD *\acad.exe",
      ):
        for hit in sorted(glob.glob(pat), reverse=True):
          low = hit.lower()
          if low.endswith("accoreconsole.exe") and hit not in accore_exes:
            accore_exes.append(hit)
          elif low.endswith("acad.exe"):
            if "civil 3d" in low and hit not in civil3d_exes:
              civil3d_exes.append(hit)
            elif hit not in acad_exes:
              acad_exes.append(hit)
      for hit in sorted(
          glob.glob(rf"{drv}\Program Files\Autodesk\AutoCAD LT *\acadlt.exe"),
          reverse=True,
      ):
        if hit not in acadlt_exes:
          acadlt_exes.append(hit)
      for hit in sorted(
          glob.glob(rf"{drv}\Program Files\Autodesk\Revit *\Revit.exe"),
          reverse=True,
      ):
        if hit not in revit_exes:
          revit_exes.append(hit)
      for pat in (
          rf"{drv}\Program Files\Autodesk\Navisworks Manage *\Roamer.exe",
          rf"{drv}\Program Files\Autodesk\Navisworks Simulate *\Roamer.exe",
          rf"{drv}\Program Files\Autodesk\Navisworks Freedom *\Roamer.exe",
          rf"{drv}\Program Files\Autodesk\Navisworks *\Roamer.exe",
      ):
        for hit in sorted(glob.glob(pat), reverse=True):
          if hit not in navisworks_exes:
            navisworks_exes.append(hit)
      for hit in sorted(
          glob.glob(
              rf"{drv}\Program Files\Autodesk\DWG TrueView *\dwgviewr.exe"
          ),
          reverse=True,
      ):
        if hit not in trueview_exes:
          trueview_exes.append(hit)
      for hit in sorted(
          glob.glob(
              rf"{drv}\Program Files\Autodesk\Vault"
              r" *\Explorer\Connectivity.VaultPro.exe"
          ),
          reverse=True,
      ):
        if hit not in vault_exes:
          vault_exes.append(hit)
      # All-users Fusion (--globalinstall) lives under Program Files.
      for pat in (
          rf"{drv}\Program Files\Autodesk\webdeploy\production\*\Fusion360.exe",
          rf"{drv}\Program Files\Autodesk\webdeploy\production\*\Fusion.exe",
          (
              rf"{drv}\Program"
              r" Files\Autodesk\webdeploy\production\*\FusionLauncher.exe"
          ),
          rf"{drv}\Program Files\Autodesk\Autodesk Fusion*\Fusion*.exe",
      ):
        for hit in sorted(glob.glob(pat), reverse=True):
          if hit not in fusion_exes:
            fusion_exes.append(hit)

    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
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
        for hit in sorted(glob.glob(pat), reverse=True):
          if hit not in fusion_exes:
            fusion_exes.append(hit)

    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
      for hit in sorted(
          glob.glob(
              os.path.join(
                  appdata, "Autodesk", "Revit", "Addins", "*", "*MCP*.addin"
              )
          )
      ):
        revit_mcp_addins.append(hit)

  fusion_port = _discover_fusion_mcp_port()
  fusion_listening = _probe_tcp("127.0.0.1", fusion_port, timeout_s=0.2)

  return {
      "inventor_installed": bool(inventor_exes),
      "inventor_exe": inventor_exes[0] if inventor_exes else "",
      "autocad_installed": bool(accore_exes or acad_exes),
      "accoreconsole_exe": accore_exes[0] if accore_exes else "",
      "acad_exe": acad_exes[0] if acad_exes else "",
      "autocad_lt_installed": bool(acadlt_exes),
      "acadlt_exe": acadlt_exes[0] if acadlt_exes else "",
      "civil3d_installed": bool(civil3d_exes),
      "civil3d_exe": civil3d_exes[0] if civil3d_exes else "",
      "fusion_installed": bool(fusion_exes),
      "fusion_exe": fusion_exes[0] if fusion_exes else "",
      "fusion_mcp_port": fusion_port,
      "fusion_mcp_listening_27182": fusion_listening,
      "revit_installed": bool(revit_exes),
      "revit_exe": revit_exes[0] if revit_exes else "",
      "revit_mcp_addins": revit_mcp_addins,
      "navisworks_installed": bool(navisworks_exes),
      "navisworks_exe": navisworks_exes[0] if navisworks_exes else "",
      "dwg_trueview_installed": bool(trueview_exes),
      "dwg_trueview_exe": trueview_exes[0] if trueview_exes else "",
      "vault_installed": bool(vault_exes),
      "vault_exe": vault_exes[0] if vault_exes else "",
  }


_AUTOCAD_DESTRUCTIVE_CMD_RE = re.compile(
    r'(?:^|[\s(\'";])[_.]*(?:quit|exit|closeall)(?=$|[\s)\'";])',
    re.IGNORECASE,
)
_BLOCKED_COM_ATTRS = frozenset({"quit", "closeall"})
_BLOCKED_OS_ATTRS = frozenset(
    {"kill", "system", "popen", "execl", "execv", "spawnl", "spawnv"}
)

_sanitize_filename_token = daemon_http_core.sanitize_filename_token
_ensure_within_dir = daemon_http_core.ensure_within_dir
_ProtectedComProxy = daemon_http_core.ProtectedComProxy


def _check_destructive_tokens(code: str, protect_user_session: bool) -> str:
  """Checks Python code via AST + literals for live-session termination."""
  if not protect_user_session:
    return ""
  src = code or ""
  try:
    tree = ast.parse(src, filename="<inventor_com>")
  except SyntaxError:
    low = src.lower()
    for token in _DESTRUCTIVE_LIVE_TOKENS:
      if token in low:
        return (
            f"Blocked destructive live-session call containing `{token}` while"
            " protect_user_session=True."
        )
    return ""
  for node in ast.walk(tree):
    if isinstance(node, ast.Attribute):
      if node.attr.lower() in _BLOCKED_COM_ATTRS:
        return (
            f"Blocked destructive live-session attribute `.{node.attr}` while"
            " protect_user_session=True."
        )
      if (
          isinstance(node.value, ast.Name)
          and node.value.id == "os"
          and node.attr.lower() in _BLOCKED_OS_ATTRS
      ):
        return (
            f"Blocked process-control call `os.{node.attr}` while"
            " protect_user_session=True."
        )
      if isinstance(node.value, ast.Name) and node.value.id == "subprocess":
        return (
            "Blocked `subprocess` invocation while protect_user_session=True."
        )
    elif isinstance(node, ast.Import):
      for alias in node.names:
        if alias.name == "subprocess" or alias.name.startswith("subprocess."):
          return "Blocked `import subprocess` while protect_user_session=True."
    elif isinstance(node, ast.ImportFrom):
      if (node.module or "").split(".")[0] == "subprocess":
        return (
            "Blocked `from subprocess import ...` while"
            " protect_user_session=True."
        )
      if (node.module or "") == "os":
        for alias in node.names:
          if alias.name.lower() in _BLOCKED_OS_ATTRS:
            return (
                f"Blocked `from os import {alias.name}` while"
                " protect_user_session=True."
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
            "Blocked dynamic destructive lookup `getattr(..., "
            f"{node.args[1].value!r})` while protect_user_session=True."
        )
    elif isinstance(node, ast.Constant) and isinstance(node.value, str):
      low_val = node.value.lower()
      if "taskkill" in low_val or "stop-process" in low_val:
        return (
            "Blocked process-termination command string while"
            " protect_user_session=True."
        )
  return ""


def _check_destructive_autocad_commands(
    script_commands: str, protect_user_session: bool
) -> str:
  """Blocks session-terminating AutoCAD commands in live COM mode."""
  if not protect_user_session or not (script_commands or "").strip():
    return ""
  match = _AUTOCAD_DESTRUCTIVE_CMD_RE.search(script_commands)
  if match:
    tok = match.group(0).strip()
    return (
        f"Blocked live AutoCAD COM command `{tok}` while"
        " protect_user_session=True."
    )
  return ""


def _read_artifact_b64(path: pathlib.Path) -> tuple[str, int, str]:
  """Reads up to `MAX_INLINE_ARTIFACT_BYTES` and returns (b64, size, sha256)."""
  raw = path.read_bytes()
  size = len(raw)
  digest = hashlib.sha256(raw).hexdigest()
  b64 = (
      base64.b64encode(raw).decode("ascii")
      if size <= MAX_INLINE_ARTIFACT_BYTES
      else ""
  )
  return b64, size, digest


class _DaemonState:
  """Mutable runtime state tracked by the Autodesk STA worker."""

  def __init__(self) -> None:
    self.busy_executing: bool = False
    self.jobs_completed: int = 0
    self.mode: str = "idle"
    self.protect_user_session: bool = True
    self.active_document_path: str = ""
    self.active_document_name: str = ""
    self.active_app_flavor: str = ""
    self.work_dir: pathlib.Path = (
        pathlib.Path(tempfile.gettempdir())
        / f"gemcad_autodesk_worker_{WORKER_ID}_{ACTIVE_CLIENT_USER}"
    )
    self.work_dir.mkdir(parents=True, exist_ok=True)


class _AutodeskStaExecutor(daemon_http_core.ComStaExecutor):
  """Dedicated COM Single-Threaded Apartment (STA) worker thread."""

  def __init__(self) -> None:
    super().__init__(
        _DaemonState(),
        thread_name="autodesk-com-sta",
        pass_state_to_fn=False,
        sanitize_result_fn=_sanitize_for_json_on_sta,
        error_code_prefix="autodesk",
        suite_label="Autodesk",
    )

  def _normalize_call_timeout(self, timeout_s: float) -> float:
    return _resolve_bounded_timeout(timeout_s)

  def _enumerate_blocking_dialogs(self) -> list[dict[str, Any]]:
    return _enumerate_blocking_autodesk_dialogs()

  def _is_progress_dialog(self, title: str) -> bool:
    return _is_transient_progress_dialog(title)

  def _resolve_stall_timeouts(
      self,
      modal_stall_timeout_s: float | None,
      pre_existing_modal_stall_s: float | None,
  ) -> tuple[float | None, float | None]:
    return (
        _resolve_autodesk_optional_stall_s(
            modal_stall_timeout_s,
            "GEMCAD_AUTODESK_MODAL_STALL_TIMEOUT_S",
            DEFAULT_AUTODESK_MODAL_STALL_TIMEOUT_S,
            minimum_s=2.0,
        ),
        _resolve_autodesk_optional_stall_s(
            pre_existing_modal_stall_s,
            "GEMCAD_AUTODESK_PRE_EXISTING_MODAL_STALL_S",
            DEFAULT_AUTODESK_PRE_EXISTING_MODAL_STALL_S,
            minimum_s=2.0,
        ),
    )

  def build_busy_payload(self, action_name: str = "rpc") -> dict[str, Any]:
    payload = super().build_busy_payload(action_name=action_name)
    payload["error"] = (
        f"Autodesk STA COM action `{action_name}` skipped: previous COM call"
        f" is still executing after {payload['sta_busy_seconds']:.1f}s"
        " (user Autodesk process was NOT killed)."
    )
    payload["remediation"] = (
        "Wait for the previous Autodesk COM action to complete or"
        " dismiss any open dialog in Inventor/AutoCAD before retrying."
    )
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
    payload = super()._build_modal_timeout_payload(
        action_name=action_name,
        pre_existing=pre_existing,
        stall_limit_s=stall_limit_s,
        elapsed_s=elapsed_s,
        dialogs=dialogs,
    )
    titles = (
        daemon_http_core.format_blocking_dialog_summaries(dialogs)
        or "'(untitled)'"
    )
    if pre_existing:
      payload["error"] = (
          f"Pre-existing Autodesk modal dialog ({titles}) blocked COM STA"
          f" for >={stall_limit_s:.1f}s during `{action_name}`;"
          " preserved user dialog without dismissing."
      )
      payload["remediation"] = (
          "Dismiss or resolve the pre-existing dialog in Autodesk"
          " Inventor/AutoCAD and retry."
      )
    else:
      payload["error"] = (
          f"Autodesk modal dialog ({titles}) persisted for"
          f" >={stall_limit_s:.1f}s during `{action_name}`; aborted wait"
          " fast without killing user Autodesk process."
      )
      payload["remediation"] = (
          "Dismiss or resolve the blocking dialog in Autodesk"
          " Inventor/AutoCAD and retry."
      )
    return payload


_STA = _AutodeskStaExecutor()


_AUTODESK_LICENSE_REGISTRY_VALUES: tuple[tuple[str, str, str], ...] = (
    (
        "HKLM",
        r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
        "ADSKFLEX_LICENSE_FILE",
    ),
    ("HKCU", r"Environment", "ADSKFLEX_LICENSE_FILE"),
    ("HKLM", r"SOFTWARE\FLEXlm License Manager", "ADSKFLEX_LICENSE_FILE"),
    ("HKCU", r"Software\FLEXlm License Manager", "ADSKFLEX_LICENSE_FILE"),
    (
        "HKLM",
        r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
        "LM_LICENSE_FILE",
    ),
    ("HKCU", r"Environment", "LM_LICENSE_FILE"),
    ("HKLM", r"SOFTWARE\FLEXlm License Manager", "LM_LICENSE_FILE"),
    ("HKCU", r"Software\FLEXlm License Manager", "LM_LICENSE_FILE"),
)

if license_preflight is not None:
  _AUTODESK_LICENSE_SPEC = license_preflight.LicensePreflightSpec(
      suite="autodesk",
      env_vars=("ADSKFLEX_LICENSE_FILE", "LM_LICENSE_FILE"),
      registry_values=_AUTODESK_LICENSE_REGISTRY_VALUES,
      default_port=27005,
      default_endpoints=(),
      allow_default_endpoints_when_unconfigured=False,
      timeout_s=license_preflight.DEFAULT_PREFLIGHT_TIMEOUT_S,
  )
else:
  _AUTODESK_LICENSE_SPEC = None


class _LicenseUnreachableError(RuntimeError):
  """Raised when configured Autodesk license servers are unreachable via TCP."""

  def __init__(self, payload: dict[str, Any]) -> None:
    self.payload = dict(payload)
    super().__init__(str(payload.get("error") or "license_unreachable"))


class _PyWin32MissingError(RuntimeError):
  """Raised when `win32com.client` (`pywin32`) is missing on Windows."""

  def __init__(self, product_label: str) -> None:
    self.payload: dict[str, Any] = {
        "status": "needs_setup",
        "ok": False,
        "needs_setup": True,
        "error_code": "needs_pywin32",
        "next_action": (
            'gemcad_setup(adapter="autodesk", auto_install_py_deps=True)'
        ),
        "error": (
            f"`pywin32` (`win32com.client`) is required for {product_label} COM"
            " automation on Windows."
        ),
        "remediation": (
            'Run `gemcad_setup(adapter="autodesk", auto_install_py_deps=True)`'
            " to install `pywin32` and `Pillow` automatically, or install them"
            " into the Windows Python environment (`python -m pip install"
            " pywin32 Pillow`) and restart the GemCAD worker."
        ),
    }
    super().__init__(self.payload["error"])


_AUTOCAD_NO_DOC_HRESULTS = frozenset({-2145320900, -2145320852})


def _is_autocad_no_active_document_error(exc: Exception) -> bool:
  """Returns True when `exc` is AutoCAD's no-active-document COM error."""
  if getattr(exc, "hresult", None) in _AUTOCAD_NO_DOC_HRESULTS:
    return True
  args = getattr(exc, "args", ())
  if isinstance(args, tuple) and any(
      arg in _AUTOCAD_NO_DOC_HRESULTS for arg in args
  ):
    return True
  excepinfo = getattr(exc, "excepinfo", None)
  if (
      excepinfo is None
      and isinstance(args, tuple)
      and len(args) >= 3
      and isinstance(args[2], tuple)
  ):
    excepinfo = args[2]
  if (
      isinstance(excepinfo, tuple)
      and len(excepinfo) >= 6
      and excepinfo[5] in _AUTOCAD_NO_DOC_HRESULTS
  ):
    return True
  text = str(exc).lower()
  return (
      "-2145320900" in text
      or "-2145320852" in text
      or "0x8021003c" in text
      or "0x8021006c" in text
      or "failed to get the document object" in text
      or "no document open" in text
      or "no active document" in text
  )


def _import_win32com_client(product_label: str) -> Any:
  """Imports `win32com.client` or raises `_PyWin32MissingError`."""
  try:
    import win32com.client  # type: ignore[import-not-found]  # pylint: disable=g-import-not-at-top
  except ModuleNotFoundError as exc:
    raise _PyWin32MissingError(product_label) from exc
  return win32com.client


def _check_autodesk_license_preflight(
    *,
    env: dict[str, str] | None = None,
    has_live_session: bool = False,
    read_registry_fn: Any = None,
    force_refresh: bool = False,
    allow_in_tests: bool = False,
    probe_fn: Any = None,
) -> dict[str, Any]:
  """Runs fail-open-when-unconfigured <1.5s FlexLM preflight for Autodesk.

  Never injects default corporate servers when `ADSKFLEX_LICENSE_FILE` and
  `LM_LICENSE_FILE` are unset in both environment and Windows Registry so
  Autodesk ID Named-User and Fusion 360 cloud installs fail open in 0ms.

  Args:
    env: Optional environment mapping (defaults to `os.environ`).
    has_live_session: True when a live Autodesk COM session already holds a
      license.
    read_registry_fn: Optional injectable Windows Registry reader hook.
    force_refresh: Bypass TTL cache and run fresh probes.
    allow_in_tests: Allow probing even when `TEST_TMPDIR` is set.
    probe_fn: Optional injectable `(host, port, timeout_s) -> bool` probe.

  Returns:
    Structured `license_preflight` result dictionary (`status`, `ok`,
    `reachable`, and on failure `error_code="license_unreachable"`).
  """
  if license_preflight is None or _AUTODESK_LICENSE_SPEC is None:
    return {
        "status": "skipped",
        "ok": True,
        "reachable": True,
        "suite": "autodesk",
        "skipped_reason": "preflight_helper_unavailable",
        "checked_endpoints": [],
        "elapsed_ms": 0.0,
        "cache_hit": False,
    }
  return license_preflight.check_license_preflight(
      _AUTODESK_LICENSE_SPEC,
      env=env,
      read_registry_fn=read_registry_fn,
      force_refresh=force_refresh,
      allow_in_tests=allow_in_tests,
      has_live_session=has_live_session,
      probe_fn=probe_fn,
  )


def _get_inventor_app(*, allow_launch: bool = True) -> tuple[Any, bool]:
  """Attaches to live `Inventor.Application` COM or optionally launches one."""
  if os.name != "nt":
    raise RuntimeError("Inventor COM requires a Windows host.")
  win32com_client = _import_win32com_client("Autodesk Inventor")

  try:
    app = win32com_client.GetActiveObject("Inventor.Application")
    return app, True
  except Exception as exc:  # pylint: disable=broad-exception-caught
    if not allow_launch:
      raise RuntimeError("No running Autodesk Inventor session found.") from exc
    preflight = _check_autodesk_license_preflight(has_live_session=False)
    if not preflight.get("ok", True):
      raise _LicenseUnreachableError(preflight) from exc
    app = win32com_client.Dispatch("Inventor.Application")
    return app, False


def _get_autocad_app(*, allow_launch: bool = False) -> tuple[Any, bool]:
  """Attaches to a running `AutoCAD.Application` COM session."""
  if os.name != "nt":
    raise RuntimeError("AutoCAD COM requires a Windows host.")
  win32com_client = _import_win32com_client("Autodesk AutoCAD")

  try:
    app = win32com_client.GetActiveObject("AutoCAD.Application")
    return app, True
  except Exception as exc:  # pylint: disable=broad-exception-caught
    if not allow_launch:
      raise RuntimeError("No running AutoCAD COM session found.") from exc
    preflight = _check_autodesk_license_preflight(has_live_session=False)
    if not preflight.get("ok", True):
      raise _LicenseUnreachableError(preflight) from exc
    app = win32com_client.Dispatch("AutoCAD.Application")
    return app, False


def _inventor_extract_parameters(doc: Any) -> dict[str, dict[str, Any]]:
  """Extracts Inventor UserParameters and ModelParameters."""
  params_out: dict[str, dict[str, Any]] = {}
  comp_def = getattr(doc, "ComponentDefinition", None)
  params_coll = getattr(comp_def, "Parameters", None)
  if params_coll is None:
    return params_out
  for group_name in ("UserParameters", "ModelParameters"):
    group = getattr(params_coll, group_name, None)
    if group is None:
      continue
    count = int(getattr(group, "Count", 0) or 0)
    for idx in range(1, min(count, 400) + 1):
      try:
        param = group.Item(idx)
        name = str(getattr(param, "Name", "") or "").strip()
        if not name or name in params_out:
          continue
        expr = str(getattr(param, "Expression", "") or "")
        units = str(getattr(param, "Units", "") or "")
        val = getattr(param, "Value", None)
        params_out[name] = {
            "name": name,
            "expression": expr,
            "units": units,
            "value_internal": (
                float(val) if isinstance(val, (int, float)) else val
            ),
            "kind": group_name,
        }
      except Exception:  # pylint: disable=broad-exception-caught
        continue
  return params_out


def _inventor_inspect_doc(
    doc: Any, *, density_g_cm3: float = 2.70
) -> dict[str, Any]:
  """Extracts canonical B-Rep/assembly metrology & parameters from Inventor."""
  comp_def = getattr(doc, "ComponentDefinition", None)
  if comp_def is None:
    raise RuntimeError("Active Inventor document has no ComponentDefinition.")
  doc_path = str(getattr(doc, "FullFileName", "") or "")
  doc_name = str(getattr(doc, "DisplayName", "") or pathlib.Path(doc_path).name)
  doc_type = int(getattr(doc, "DocumentType", 0) or 0)
  is_assembly = doc_type == INVENTOR_ASSEMBLY_DOC_TYPE

  # Inventor internal length unit is centimeters (cm):
  # Volume cm^3 -> *1000 mm^3, Area cm^2 -> *100 mm^2, Mass kg -> *1000 g.
  volume_mm3 = 0.0
  area_mm2 = 0.0
  mass_g = 0.0
  cog_mm: list[float] | None = None
  face_count = 0
  edge_count = 0
  solid_count = 0
  bbox_mm: dict[str, float] = {}
  components: list[dict[str, Any]] = []

  mass_props = getattr(comp_def, "MassProperties", None)
  if mass_props is not None:
    with contextlib.suppress(Exception):
      volume_mm3 = round(float(mass_props.Volume) * 1000.0, 3)
    with contextlib.suppress(Exception):
      area_mm2 = round(float(mass_props.Area) * 100.0, 3)
    with contextlib.suppress(Exception):
      mass_kg = float(mass_props.Mass)
      mass_g = round(mass_kg * 1000.0, 3) if mass_kg > 0 else 0.0
    with contextlib.suppress(Exception):
      com = mass_props.CenterOfMass
      cog_mm = [
          round(float(com.X) * 10.0, 3),
          round(float(com.Y) * 10.0, 3),
          round(float(com.Z) * 10.0, 3),
      ]
  if mass_g <= 0.0 and volume_mm3 > 0.0:
    mass_g = round((volume_mm3 / 1000.0) * float(density_g_cm3), 3)

  rbox = getattr(comp_def, "RangeBox", None)
  if rbox is not None:
    with contextlib.suppress(Exception):
      min_pt = rbox.MinPoint
      max_pt = rbox.MaxPoint
      min_x, min_y, min_z = (
          round(float(min_pt.X) * 10.0, 3),
          round(float(min_pt.Y) * 10.0, 3),
          round(float(min_pt.Z) * 10.0, 3),
      )
      max_x, max_y, max_z = (
          round(float(max_pt.X) * 10.0, 3),
          round(float(max_pt.Y) * 10.0, 3),
          round(float(max_pt.Z) * 10.0, 3),
      )
      bbox_mm = {
          "min_x": min_x,
          "min_y": min_y,
          "min_z": min_z,
          "max_x": max_x,
          "max_y": max_y,
          "max_z": max_z,
          "dx": round(max_x - min_x, 3),
          "dy": round(max_y - min_y, 3),
          "dz": round(max_z - min_z, 3),
      }

  bodies_summary: list[dict[str, Any]] = []
  bodies = getattr(comp_def, "SurfaceBodies", None)
  if bodies is not None:
    b_count = int(getattr(bodies, "Count", 0) or 0)
    for idx in range(1, b_count + 1):
      with contextlib.suppress(Exception):
        body = bodies.Item(idx)
        is_solid = bool(getattr(body, "IsSolid", True))
        if is_solid:
          solid_count += 1
        faces = getattr(body, "Faces", None)
        edges = getattr(body, "Edges", None)
        b_faces = (
            int(getattr(faces, "Count", 0) or 0) if faces is not None else 0
        )
        b_edges = (
            int(getattr(edges, "Count", 0) or 0) if edges is not None else 0
        )
        face_count += b_faces
        edge_count += b_edges
        if len(bodies_summary) < 100:
          b_entry: dict[str, Any] = {
              "body_id": f"inventor_body_{idx}",
              "name": str(getattr(body, "Name", "") or f"Solid{idx}"),
              "is_solid": is_solid,
              "face_count": b_faces,
              "edge_count": b_edges,
          }
          with contextlib.suppress(Exception):
            vol_fn = getattr(body, "Volume", None)
            if callable(vol_fn):
              b_vol = float(vol_fn(0.01)) * 1000.0
              b_entry["volume_mm3"] = round(b_vol, 3)
          with contextlib.suppress(Exception):
            b_rb = getattr(body, "RangeBox", None)
            if b_rb is not None:
              b_min, b_max = b_rb.MinPoint, b_rb.MaxPoint
              bx0, by0, bz0 = (
                  round(float(b_min.X) * 10.0, 3),
                  round(float(b_min.Y) * 10.0, 3),
                  round(float(b_min.Z) * 10.0, 3),
              )
              bx1, by1, bz1 = (
                  round(float(b_max.X) * 10.0, 3),
                  round(float(b_max.Y) * 10.0, 3),
                  round(float(b_max.Z) * 10.0, 3),
              )
              b_entry["bounding_box_mm"] = {
                  "min_x": bx0,
                  "min_y": by0,
                  "min_z": bz0,
                  "max_x": bx1,
                  "max_y": by1,
                  "max_z": bz1,
                  "dx": round(bx1 - bx0, 3),
                  "dy": round(by1 - by0, 3),
                  "dz": round(bz1 - bz0, 3),
              }
          bodies_summary.append(b_entry)

  if is_assembly:
    occs = getattr(comp_def, "Occurrences", None)
    if occs is not None:
      occ_count = int(getattr(occs, "Count", 0) or 0)
      for idx in range(1, min(occ_count, 200) + 1):
        with contextlib.suppress(Exception):
          occ = occs.Item(idx)
          components.append({
              "name": str(getattr(occ, "Name", "") or f"Occurrence_{idx}"),
              "suppressed": bool(getattr(occ, "Suppressed", False)),
              "visible": bool(getattr(occ, "Visible", True)),
          })

  param_details = _inventor_extract_parameters(doc)
  params_flat: dict[str, Any] = {
      k: v.get("expression") or v.get("value_internal")
      for k, v in param_details.items()
  }

  return {
      "status": "ok",
      "execution_mode": "native_inventor_com",
      "document_path": doc_path,
      "document_name": doc_name,
      "doc_type": "assembly" if is_assembly else "part",
      "mass_g": mass_g,
      "density_g_cm3": density_g_cm3,
      "geometry_metrics": {
          "solid_count": solid_count,
          "volume_mm3": volume_mm3,
          "surface_area_mm2": area_mm2,
          "face_count": face_count,
          "edge_count": edge_count,
          "bounding_box_mm": bbox_mm,
          "center_of_mass_mm": cog_mm,
      },
      "parameters": params_flat,
      "parameter_details": param_details,
      "bodies": bodies_summary,
      "components": components,
      "dfm_audit": {
          "solid_body_count": solid_count,
          "valid_solid": solid_count > 0 or is_assembly,
      },
  }


def _resolve_target_dxf_path(dxf_output_path: str) -> pathlib.Path:
  """Resolves a safe worker-local DXF output path under `_STA.state.work_dir`."""
  raw_name = ""
  if dxf_output_path.strip():
    raw_name = pathlib.PurePosixPath(
        dxf_output_path.strip().replace("\\", "/")
    ).name
  safe_dxf_name = _sanitize_filename_token(raw_name, "AutoCAD_Drawing.dxf")
  if not safe_dxf_name.lower().endswith(".dxf"):
    safe_dxf_name += ".dxf"
  return _ensure_within_dir(
      _STA.state.work_dir / safe_dxf_name, _STA.state.work_dir
  )


_decode_console_output = daemon_http_core.decode_console_output


def _resolve_accore_env() -> dict[str, str]:
  """Builds child environment for `accoreconsole.exe` with FlexLM settings."""
  env = dict(os.environ)
  env.setdefault("FLEXLM_TIMEOUT", "10000000")
  if os.name == "nt" and not env.get("ADSKFLEX_LICENSE_FILE", "").strip():
    with contextlib.suppress(Exception):
      import winreg  # type: ignore[import-not-found]  # pylint: disable=g-import-not-at-top

      for hive, subkey in (
          (
              winreg.HKEY_LOCAL_MACHINE,
              r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
          ),
          (winreg.HKEY_CURRENT_USER, r"Environment"),
          (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\FLEXlm License Manager"),
          (winreg.HKEY_CURRENT_USER, r"Software\FLEXlm License Manager"),
      ):
        try:
          with winreg.OpenKey(hive, subkey) as k:
            val, _ = winreg.QueryValueEx(k, "ADSKFLEX_LICENSE_FILE")
            if isinstance(val, str) and val.strip():
              env["ADSKFLEX_LICENSE_FILE"] = val.strip()
              break
        except OSError:
          continue
  return env


def _expand_dxf_output_placeholder(
    script_commands: str,
    target_dxf: pathlib.Path,
    client_dxf_output_path: str = "",
) -> str:
  """Expands `{DXF_OUTPUT_PATH}` or client-OS DXF paths to `target_dxf`."""
  win_path = str(target_dxf)
  win_path_quoted = (
      f'"{win_path}"' if any(ch.isspace() for ch in win_path) else win_path
  )
  candidates = ["{DXF_OUTPUT_PATH}", "{{GEMCAD_DXF_OUTPUT_PATH}}"]
  raw_client = client_dxf_output_path.strip()
  if raw_client:
    candidates.append(raw_client)
    posix_client = raw_client.replace("\\", "/")
    if posix_client != raw_client:
      candidates.append(posix_client)
  unique_tokens = sorted(
      {tok for tok in candidates if tok and tok in script_commands},
      key=len,
      reverse=True,
  )
  if not unique_tokens:
    return script_commands
  alts = "|".join(re.escape(tok) for tok in unique_tokens)
  pattern = re.compile(rf'"(?:{alts})"|(?:{alts})')
  return pattern.sub(
      lambda m: (
          f'"{win_path}"'
          if m.group(0).startswith('"') and m.group(0).endswith('"')
          else win_path_quoted
      ),
      script_commands,
  )


def _run_accoreconsole(
    *,
    accore_exe: str,
    script_commands: str,
    input_dwg_path: str = "",
    dxf_output_path: str = "",
    client_dxf_output_path: str = "",
    timeout_s: float = 120.0,
) -> dict[str, Any]:
  """Executes an AutoCAD `.scr` script via headless `accoreconsole.exe`."""
  if not accore_exe or not os.path.isfile(accore_exe):
    return {
        "status": "error",
        "ok": False,
        "error_code": "autodesk_kernel_unavailable",
        "error": "accoreconsole.exe not found on Windows host.",
    }
  target_dxf = _resolve_target_dxf_path(dxf_output_path)
  target_dxf.parent.mkdir(parents=True, exist_ok=True)
  # Remove any stale DXF before execution so DXFOUT never hits an overwrite
  # prompt or returns a stale artifact on failure.
  with contextlib.suppress(OSError):
    if target_dxf.is_file():
      target_dxf.unlink()
  scr_path = _ensure_within_dir(
      target_dxf.with_suffix(".scr"), _STA.state.work_dir
  )
  substituted = _expand_dxf_output_placeholder(
      script_commands,
      target_dxf,
      client_dxf_output_path=client_dxf_output_path,
  )
  scr_body = substituted.strip() or "QUIT\n"
  scr_path.write_text(scr_body + "\n", encoding="utf-8")

  cmd = [accore_exe]
  cleaned_in = input_dwg_path.strip()
  if cleaned_in:
    if not os.path.isfile(cleaned_in):
      return {
          "status": "error",
          "ok": False,
          "error_code": "input_dwg_not_found",
          "error": f"Input DWG not found on Windows host: {cleaned_in}",
      }
    cmd.extend(["/i", cleaned_in])
  cmd.extend(["/s", str(scr_path)])

  eff_timeout = _resolve_bounded_timeout(timeout_s, default_s=120.0)
  eff_env = _resolve_accore_env()
  preflight = _check_autodesk_license_preflight(env=eff_env)
  if not preflight.get("ok", True):
    return preflight
  eff_prompt_s = _resolve_autodesk_optional_stall_s(
      None,
      "GEMCAD_AUTOCAD_PROMPT_STALL_S",
      DEFAULT_AUTOCAD_PROMPT_STALL_S,
      minimum_s=2.0,
  )
  eff_idle_s = _resolve_autodesk_optional_stall_s(
      None,
      "GEMCAD_AUTOCAD_IDLE_STALL_S",
      DEFAULT_AUTOCAD_IDLE_STALL_S,
      minimum_s=2.0,
  )
  proc = subprocess.Popen(
      cmd,
      cwd=str(_STA.state.work_dir),
      env=eff_env,
      stdin=subprocess.DEVNULL,
      stdout=subprocess.PIPE,
      stderr=subprocess.PIPE,
  )
  out_chunks: list[bytes] = []
  err_chunks: list[bytes] = []
  out_dropped_box = [0]
  err_dropped_box = [0]
  out_lock = threading.Lock()
  out_bytes_box = [0]
  err_bytes_box = [0]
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

  def _collect_console_streams(join_timeout: float = 2.0) -> tuple[str, str]:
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

  t0_ac = daemon_http_core.unbiased_working_clock_s()
  deadline_ac = t0_ac + eff_timeout
  last_chk_m = t0_ac
  last_out_b = 0
  last_out_growth_m = t0_ac
  last_active_m = t0_ac
  baseline_cpu_s: float | None = None
  baseline_io_b: int | None = None
  baseline_pids: frozenset[int] | None = None
  sample_count = 0
  prev_dxf_sig: tuple[int, int] | None = None
  spin_tracker = daemon_http_core.RepeatingOutputSpinTracker()
  stall_payload: dict[str, Any] | None = None
  timed_out = False

  try:
    while True:
      if proc.poll() is not None:
        break
      now_m = daemon_http_core.unbiased_working_clock_s()
      if now_m >= deadline_ac:
        timed_out = True
        break
      if (now_m - last_chk_m) >= 1.0:
        last_chk_m = now_m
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
        cur_out_b = stream_out_b + stream_err_b
        cur_dxf_sig: tuple[int, int] | None = None
        if target_dxf.is_file():
          with contextlib.suppress(OSError):
            st_dxf = target_dxf.stat()
            cur_out_b += int(st_dxf.st_size)
            cur_dxf_sig = (int(st_dxf.st_size), int(st_dxf.st_mtime_ns))
        dxf_changed = cur_dxf_sig is not None and cur_dxf_sig != prev_dxf_sig
        prev_dxf_sig = cur_dxf_sig
        out_grew = cur_out_b != last_out_b
        if out_grew:
          last_out_b = cur_out_b
          last_out_growth_m = now_m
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
          _kill_pid_tree(int(getattr(proc, "pid", 0) or 0))
          with contextlib.suppress(Exception):
            proc.kill()
          with contextlib.suppress(Exception):
            proc.wait(timeout=2.0)
          so_s, se_s = _collect_console_streams(join_timeout=1.5)
          stall_payload = {
              "status": "error",
              "ok": False,
              "error_code": "autocad_output_spin_stall",
              "stall_detected": True,
              "prompt_detected": spin_unit,
              "spin_unit": spin_unit,
              "spin_repeats": spin_repeats,
              "elapsed_s": round(now_m - t0_ac, 2),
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
        sample = _sample_win32_process_tree_activity(
            int(getattr(proc, "pid", 0) or 0)
        )
        avail = bool(sample.get("available"))
        cur_cpu = float(sample.get("cpu_time_s") or 0.0)
        cur_io = int(sample.get("io_total_bytes") or 0)
        cur_pids = frozenset(
            int(p) for p in sample.get("pids") or () if int(p or 0) > 0
        )
        made_prog = sample_count == 0 or out_grew or not avail
        if avail and sample_count > 0:
          if baseline_cpu_s is None or abs(cur_cpu - baseline_cpu_s) > 0.01:
            made_prog = True
          if baseline_io_b is None or cur_io != baseline_io_b:
            made_prog = True
          if baseline_pids is not None and cur_pids != baseline_pids:
            made_prog = True
        if made_prog:
          last_active_m = now_m
        sample_count += 1
        if avail and (made_prog or baseline_cpu_s is None):
          baseline_cpu_s = cur_cpu
          baseline_io_b = cur_io
          baseline_pids = cur_pids
        idle_s = max(0.0, now_m - last_active_m) if avail else 0.0
        if eff_prompt_s is not None:
          prompt_ln = _find_autocad_interactive_prompt(cur_out_txt, cur_err_txt)
          prompt_idle_s = (
              idle_s if avail else max(0.0, now_m - last_out_growth_m)
          )
          if prompt_ln and prompt_idle_s >= eff_prompt_s:
            _kill_pid_tree(int(getattr(proc, "pid", 0) or 0))
            with contextlib.suppress(Exception):
              proc.kill()
            with contextlib.suppress(Exception):
              proc.wait(timeout=2.0)
            so_s, se_s = _collect_console_streams(join_timeout=1.5)
            stall_payload = {
                "status": "error",
                "ok": False,
                "error_code": "autocad_interactive_prompt_hang",
                "stall_detected": True,
                "prompt_detected": prompt_ln,
                "elapsed_s": round(now_m - t0_ac, 2),
                "scr_path": str(scr_path),
                "stdout_tail": so_s[-1500:],
                "stderr_tail": se_s[-800:],
                "error": (
                    "accoreconsole.exe stalled on interactive AutoCAD prompt"
                    f" ({prompt_ln!r}) for >={eff_prompt_s:.1f}s; aborted fast"
                    " instead of waiting for full timeout."
                ),
                "remediation": (
                    "Ensure the AutoCAD .scr script supplies every expected"
                    " command argument/blank line and terminates cleanly with"
                    " `QUIT` / `Y`."
                ),
            }
            break
        if (
            avail
            and sample_count >= 2
            and eff_idle_s is not None
            and (now_m - t0_ac) >= eff_idle_s
            and idle_s >= eff_idle_s
        ):
          _kill_pid_tree(int(getattr(proc, "pid", 0) or 0))
          with contextlib.suppress(Exception):
            proc.kill()
          with contextlib.suppress(Exception):
            proc.wait(timeout=2.0)
          so_s, se_s = _collect_console_streams(join_timeout=1.5)
          stall_payload = {
              "status": "error",
              "ok": False,
              "error_code": "autocad_idle_stall_timeout",
              "stall_detected": True,
              "elapsed_s": round(now_m - t0_ac, 2),
              "idle_streak_s": round(idle_s, 2),
              "scr_path": str(scr_path),
              "stdout_tail": so_s[-1500:],
              "stderr_tail": se_s[-800:],
              "error": (
                  "accoreconsole.exe stalled with zero CPU, I/O, and output"
                  f" activity for {idle_s:.1f}s (threshold {eff_idle_s:.1f}s);"
                  " aborted fast instead of waiting for full timeout."
              ),
              "remediation": (
                  "Inspect `stdout_tail` for an unanswered AutoCAD command"
                  " prompt or missing newline in the .scr script and retry."
              ),
          }
          break
      time.sleep(
          min(
              0.25,
              max(
                  0.02,
                  deadline_ac - daemon_http_core.unbiased_working_clock_s(),
              ),
          )
      )
  except BaseException:
    if proc.poll() is None:
      _kill_pid_tree(int(getattr(proc, "pid", 0) or 0))
      with contextlib.suppress(Exception):
        proc.kill()
    raise

  if stall_payload is not None:
    return stall_payload
  if timed_out:
    _kill_pid_tree(int(getattr(proc, "pid", 0) or 0))
    with contextlib.suppress(Exception):
      proc.kill()
    with contextlib.suppress(Exception):
      proc.wait(timeout=2.0)
    so_s, se_s = _collect_console_streams(join_timeout=1.5)
    return {
        "status": "error",
        "ok": False,
        "error_code": "timeout",
        "error": (
            f"accoreconsole.exe timed out after {eff_timeout:.1f}s running"
            f" {scr_path}."
        ),
        "scr_path": str(scr_path),
        "stdout_tail": so_s[-1500:],
        "stderr_tail": se_s[-800:],
    }

  stdout_txt, stderr_txt = _collect_console_streams(join_timeout=2.0)
  if proc.returncode != 0:
    return {
        "status": "error",
        "ok": False,
        "error_code": "autocad_script_failed",
        "exit_code": proc.returncode,
        "error": (
            stderr_txt.strip()
            or stdout_txt.strip()[-1500:]
            or f"accoreconsole.exe exited with code {proc.returncode}."
        ),
        "scr_path": str(scr_path),
        "stdout_tail": stdout_txt[-1500:],
        "stderr_tail": stderr_txt[-800:],
    }

  out_payload: dict[str, Any] = {
      "status": "ok",
      "execution_mode": "native_accoreconsole",
      "accoreconsole_exe": accore_exe,
      "input_dwg_path": cleaned_in,
      "dxf_path": str(target_dxf) if target_dxf.is_file() else "",
      "scr_path": str(scr_path),
      "stdout_tail": stdout_txt[-1500:],
  }
  if target_dxf.is_file() and target_dxf.stat().st_size > 0:
    b64, size, digest = _read_artifact_b64(target_dxf)
    out_payload["dxf_size_bytes"] = size
    out_payload["dxf_sha256"] = digest
    if b64:
      out_payload["dxf_b64"] = b64
  return out_payload


def _dispatch_rpc(body: dict[str, Any]) -> dict[str, Any]:
  """Dispatches an Autodesk worker RPC payload."""
  action = str(body.get("action") or "").strip().lower()
  timeout_s = _resolve_bounded_timeout(body.get("timeout_s"))
  installs = _discover_autodesk_installations()

  if action == "list_sessions":
    running = _list_running_autodesk_processes()
    scan_dir = str(body.get("project_dir") or "").strip()
    scan_root = (
        pathlib.Path(scan_dir).expanduser() if scan_dir else _STA.state.work_dir
    )
    files: list[dict[str, Any]] = []
    if scan_root.is_dir():
      with contextlib.suppress(OSError):
        for idx, entry in enumerate(sorted(scan_root.iterdir())):
          if idx >= 150:
            break
          if entry.is_file() and entry.suffix.lower() in AUTODESK_EXTENSIONS:
            files.append({
                "name": entry.name,
                "path": str(entry),
                "extension": entry.suffix.lower(),
                "size_bytes": entry.stat().st_size,
            })
    return {
        "status": "ok",
        "running_processes": running,
        "installations": installs,
        "project_files": files,
        "scanned_directory": str(scan_root),
        "active_document_path": _STA.state.active_document_path,
        "active_document_name": _STA.state.active_document_name,
    }

  if action == "attach_or_open":
    project_path = str(body.get("project_path") or "").strip()
    mode = str(body.get("mode") or "auto").strip().lower()
    force_wc = bool(body.get("force_working_copy", False))
    is_readonly = False
    if project_path:
      low = project_path.lower().replace("\\", "/")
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
        is_readonly = True
      elif os.path.exists(project_path) and not os.access(
          project_path, os.W_OK
      ):
        is_readonly = True
    eff_mode = (
        "working_copy"
        if (force_wc or is_readonly or mode == "working_copy")
        else "attach_live"
    )
    copied: list[str] = []
    resolved_path = project_path
    if (
        project_path
        and os.path.exists(project_path)
        and eff_mode == "working_copy"
    ):
      src = pathlib.Path(project_path)
      wc_dir = _STA.state.work_dir / "working_copy"
      wc_dir.mkdir(parents=True, exist_ok=True)
      if src.is_file():
        dst = wc_dir / src.name
        shutil.copy2(src, dst)
        with contextlib.suppress(OSError):
          os.chmod(dst, 0o644)
        resolved_path = str(dst)
        copied.append(resolved_path)
    _STA.state.mode = eff_mode
    _STA.state.protect_user_session = eff_mode == "attach_live"
    if resolved_path:
      _STA.state.active_document_path = resolved_path
      _STA.state.active_document_name = pathlib.Path(resolved_path).name
    return {
        "status": "ok",
        "mode": eff_mode,
        "vault_or_readonly_detected": is_readonly,
        "active_document_path": _STA.state.active_document_path,
        "copied_files": copied,
    }

  if action == "new_or_open":
    doc_name = str(body.get("document_name") or "Autodesk_Part.ipt").strip()
    app_flavor = (
        str(body.get("app_flavor") or "autodesk_inventor").strip().lower()
    )
    ext = pathlib.Path(doc_name).suffix.lower()

    def _run_new_open() -> dict[str, Any]:
      if app_flavor == "autodesk_inventor":
        try:
          inv_app, attached = _get_inventor_app(allow_launch=True)
        except (_LicenseUnreachableError, _PyWin32MissingError) as setup_exc:
          return dict(setup_exc.payload)
        prev_silent = getattr(inv_app, "SilentOperation", None)
        try:
          with contextlib.suppress(Exception):
            inv_app.SilentOperation = True
          doc_path = (
              pathlib.Path(doc_name).expanduser()
              if os.path.isabs(doc_name)
              else _STA.state.work_dir / doc_name
          )
          if doc_path.is_file():
            doc = inv_app.Documents.Open(str(doc_path), True)
          else:
            if ext == ".iam":
              doc_type = INVENTOR_ASSEMBLY_DOC_TYPE
            elif ext == ".idw":
              doc_type = INVENTOR_DRAWING_DOC_TYPE
            else:
              doc_type = INVENTOR_PART_DOC_TYPE
            doc = inv_app.Documents.Add(doc_type, "", True)
          full_name = str(getattr(doc, "FullFileName", "") or str(doc_path))
          disp_name = str(getattr(doc, "DisplayName", "") or doc_path.name)
          _STA.state.active_document_path = full_name
          _STA.state.active_document_name = disp_name
          _STA.state.active_app_flavor = "autodesk_inventor"
          return {
              "status": "ok",
              "execution_mode": "native_inventor_com",
              "attached_existing": attached,
              "active_document_path": full_name,
              "active_document_name": disp_name,
          }
        finally:
          if prev_silent is not None:
            with contextlib.suppress(Exception):
              inv_app.SilentOperation = prev_silent
      raise RuntimeError(f"Unsupported new_or_open flavor: {app_flavor!r}")

    return _STA.call(
        _run_new_open, timeout_s=timeout_s, action_name="new_or_open"
    )

  if action == "execute_inventor":
    python_code = str(body.get("python_code") or "")
    parameters = body.get("parameters") or {}
    protect = bool(
        body.get("protect_user_session", _STA.state.protect_user_session)
    )
    blocked = _check_destructive_tokens(python_code, protect)
    if blocked:
      return {
          "status": "blocked_user_session_guard",
          "ok": False,
          "error": blocked,
      }

    def _run_inventor_code() -> dict[str, Any]:
      try:
        inv_app, attached = _get_inventor_app(allow_launch=True)
      except (_LicenseUnreachableError, _PyWin32MissingError) as setup_exc:
        return dict(setup_exc.payload)
      prev_silent = getattr(inv_app, "SilentOperation", None)
      buf = io.StringIO()
      try:
        with contextlib.suppress(Exception):
          inv_app.SilentOperation = True
        doc = getattr(inv_app, "ActiveDocument", None)
        comp_def = getattr(doc, "ComponentDefinition", None) if doc else None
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

        # Apply optional upfront parameter updates if requested.
        applied_params: dict[str, Any] = {}
        if isinstance(parameters, dict) and parameters and params_coll:
          for pname, pval in parameters.items():
            target_p = None
            with contextlib.suppress(Exception):
              target_p = params_coll.Item(str(pname))
            if target_p is not None:
              target_p.Expression = str(pval)
              applied_params[str(pname)] = str(pval)

        exposed_app = (
            _ProtectedComProxy(inv_app, _BLOCKED_COM_ATTRS)
            if protect
            else inv_app
        )
        exposed_os = (
            _ProtectedComProxy(os, _BLOCKED_OS_ATTRS) if protect else os
        )
        exec_ns: dict[str, Any] = {
            "__name__": "__gemcad_inventor__",
            "inv_app": exposed_app,
            "app": exposed_app,
            "doc": doc,
            "comp_def": comp_def,
            "tg": tg,
            "uom": uom,
            "params": params_coll,
            "user_params": user_params,
            "parameters": (
                dict(parameters) if isinstance(parameters, dict) else {}
            ),
            "work_dir": str(_STA.state.work_dir),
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

        active_doc = getattr(inv_app, "ActiveDocument", None)
        active_name = (
            str(getattr(active_doc, "DisplayName", "") or "")
            if active_doc is not None
            else ""
        )
        active_path = (
            str(getattr(active_doc, "FullFileName", "") or "")
            if active_doc is not None
            else ""
        )
        if active_name:
          _STA.state.active_document_name = active_name
        if active_path:
          _STA.state.active_document_path = active_path

        ver_obj = getattr(inv_app, "SoftwareVersion", None)
        ver_str = str(getattr(ver_obj, "DisplayVersion", None) or ver_obj or "")
        stdout_text = buf.getvalue().strip()
        parsed_out: Any = None
        if stdout_text.startswith(("{", "[")):
          with contextlib.suppress(ValueError):
            parsed_out = json.loads(stdout_text)
        return {
            "status": "ok",
            "execution_mode": "native_inventor_com",
            "attached_existing": attached,
            "inventor_version": ver_str,
            "active_document_name": active_name,
            "active_document_path": active_path,
            "applied_parameters": applied_params,
            "stdout": stdout_text,
            "parsed": parsed_out,
            "result": _sanitize_for_json_on_sta(exec_ns.get("result")),
        }
      finally:
        if prev_silent is not None:
          with contextlib.suppress(Exception):
            inv_app.SilentOperation = prev_silent

    return _STA.call(
        _run_inventor_code, timeout_s=timeout_s, action_name="execute_inventor"
    )

  if action == "execute_autocad":
    script_commands = str(body.get("script_commands") or "")
    input_dwg_path = str(body.get("input_dwg_path") or "")
    dxf_output_path = str(body.get("dxf_output_path") or "")
    exec_mode = str(body.get("execution_mode") or "auto").strip().lower()
    protect = bool(
        body.get("protect_user_session", _STA.state.protect_user_session)
    )
    accore_exe = installs.get("accoreconsole_exe", "")

    if exec_mode == "com" or (
        exec_mode == "auto"
        and not accore_exe
        and not input_dwg_path.strip()
        and any(
            p.get("flavor") in ("autodesk_autocad", "autodesk_civil3d")
            for p in _list_running_autodesk_processes()
        )
    ):
      blocked_acad = _check_destructive_autocad_commands(
          script_commands, protect
      )
      if blocked_acad:
        return {
            "status": "blocked_user_session_guard",
            "ok": False,
            "error_code": "blocked_user_session_guard",
            "error": blocked_acad,
        }

      def _run_autocad_com() -> dict[str, Any]:
        try:
          acad_app, attached = _get_autocad_app(allow_launch=False)
        except (_LicenseUnreachableError, _PyWin32MissingError) as setup_exc:
          return dict(setup_exc.payload)
        try:
          doc = getattr(acad_app, "ActiveDocument", None)
        except Exception as active_doc_exc:  # pylint: disable=broad-exception-caught
          if not _is_autocad_no_active_document_error(active_doc_exc):
            raise
          return {
              "status": "needs_setup",
              "ok": False,
              "needs_setup": True,
              "error_code": "autocad_no_active_document",
              "error": (
                  "AutoCAD has no active drawing open (it may be on the Start"
                  f" tab): {active_doc_exc}"
              ),
              "remediation": (
                  "Open or create a `.dwg` drawing in AutoCAD (leave the Start"
                  " tab) and retry, or pass `input_dwg_path` for headless"
                  " `accoreconsole.exe` batch execution."
              ),
          }
        if doc is None:
          return {
              "status": "needs_setup",
              "ok": False,
              "needs_setup": True,
              "error_code": "autocad_no_active_document",
              "error": (
                  "AutoCAD has no active drawing open (it may be on the Start"
                  " tab)."
              ),
              "remediation": (
                  "Open or create a `.dwg` drawing in AutoCAD (leave the Start"
                  " tab) and retry, or pass `input_dwg_path` for headless"
                  " `accoreconsole.exe` batch execution."
              ),
          }
        layers: list[str] = []
        with contextlib.suppress(Exception):
          layer_coll = doc.Layers
          for idx in range(min(int(layer_coll.Count), 200)):
            layers.append(str(layer_coll.Item(idx).Name))
        insunits = None
        with contextlib.suppress(Exception):
          insunits = doc.GetVariable("INSUNITS")
        ms_count = 0
        with contextlib.suppress(Exception):
          ms_count = int(doc.ModelSpace.Count)
        sent = False
        if script_commands.strip():
          target_dxf = _resolve_target_dxf_path(dxf_output_path)
          expanded = _expand_dxf_output_placeholder(script_commands, target_dxf)
          cmd_str = expanded.rstrip("\r\n") + "\n"
          doc.SendCommand(cmd_str)
          sent = True
        return {
            "status": "ok",
            "execution_mode": "native_autocad_com",
            "attached_existing": attached,
            "document_name": str(getattr(doc, "Name", "") or ""),
            "document_path": str(getattr(doc, "FullName", "") or ""),
            "insunits": insunits,
            "modelspace_entity_count": ms_count,
            "layers": layers,
            "command_sent": sent,
        }

      return _STA.call(
          _run_autocad_com, timeout_s=timeout_s, action_name="execute_autocad"
      )

    if not accore_exe and installs.get("autocad_lt_installed"):
      return {
          "status": "error",
          "ok": False,
          "error_code": "autocad_lt_no_batch_console",
          "error": (
              "Only AutoCAD LT was detected on this host. AutoCAD LT does not "
              "include `accoreconsole.exe` or COM automation."
          ),
          "remediation": (
              "Use full AutoCAD / AutoCAD Mechanical / Electrical / Civil 3D "
              "for headless batch (`accoreconsole.exe`) or COM automation, "
              "run AutoLISP directly inside AutoCAD LT 2024+, or generate DXF "
              "via open-source `ezdxf`."
          ),
      }
    return _run_accoreconsole(
        accore_exe=accore_exe,
        script_commands=script_commands,
        input_dwg_path=input_dwg_path,
        dxf_output_path=dxf_output_path,
        client_dxf_output_path=str(body.get("client_dxf_output_path") or ""),
        timeout_s=timeout_s,
    )

  if action == "optimize_parameters":
    updates = body.get("updates") or {}
    if not isinstance(updates, dict):
      return {
          "status": "error",
          "ok": False,
          "error": "updates must be a JSON object.",
      }

    def _run_opt_params() -> dict[str, Any]:
      try:
        inv_app, _ = _get_inventor_app(allow_launch=False)
      except (_LicenseUnreachableError, _PyWin32MissingError) as setup_exc:
        return dict(setup_exc.payload)
      doc = getattr(inv_app, "ActiveDocument", None)
      if doc is None:
        raise RuntimeError("No active Inventor document.")
      comp_def = getattr(doc, "ComponentDefinition", None)
      params_coll = getattr(comp_def, "Parameters", None)
      if params_coll is None:
        raise RuntimeError("Active Inventor document has no Parameters.")
      by_lower: dict[str, Any] = {}
      for grp_name in ("UserParameters", "ModelParameters"):
        grp = getattr(params_coll, grp_name, None)
        if grp is None:
          continue
        for idx in range(1, int(getattr(grp, "Count", 0) or 0) + 1):
          with contextlib.suppress(Exception):
            p_obj = grp.Item(idx)
            by_lower[str(p_obj.Name).lower()] = p_obj
      updated: dict[str, str] = {}
      missing: list[str] = []
      for raw_name, raw_expr in updates.items():
        name_s = str(raw_name).strip()
        target = None
        with contextlib.suppress(Exception):
          target = params_coll.Item(name_s)
        if target is None:
          target = by_lower.get(name_s.lower())
        if target is None:
          missing.append(name_s)
          continue
        expr_s = str(raw_expr).strip()
        # Preserve existing units when caller passes a bare numeric value.
        if re.fullmatch(r"[-+]?\d+(?:\.\d+)?", expr_s):
          existing_units = str(getattr(target, "Units", "") or "").strip()
          if existing_units and existing_units.lower() not in (
              "ul",
              "unitless",
          ):
            expr_s = f"{expr_s} {existing_units}"
        target.Expression = expr_s
        updated[str(target.Name)] = str(target.Expression)
      update_error = ""
      try:
        doc.Update2(True)
      except Exception as upd_exc:  # pylint: disable=broad-exception-caught
        update_error = str(upd_exc)
      return {
          "status": "ok",
          "execution_mode": "native_inventor_com",
          "updated": updated,
          "missing": missing,
          "update_error": update_error,
          "parameters_after": {
              k: v.get("expression")
              for k, v in _inventor_extract_parameters(doc).items()
          },
      }

    return _STA.call(
        _run_opt_params, timeout_s=timeout_s, action_name="optimize_parameters"
    )

  if action == "inspect_brep":
    density = float(body.get("density_g_cm3") or 2.70)

    def _run_inspect() -> dict[str, Any]:
      try:
        inv_app, _ = _get_inventor_app(allow_launch=False)
      except (_LicenseUnreachableError, _PyWin32MissingError) as setup_exc:
        return dict(setup_exc.payload)
      doc = getattr(inv_app, "ActiveDocument", None)
      if doc is None:
        raise RuntimeError("No active Inventor document to inspect.")
      return _inventor_inspect_doc(doc, density_g_cm3=density)

    return _STA.call(
        _run_inspect, timeout_s=timeout_s, action_name="inspect_brep"
    )

  if action == "render_viewport":
    direction = _sanitize_filename_token(
        str(body.get("direction") or "iso_top_right").strip().lower(),
        "iso_top_right",
    )
    width = max(64, int(body.get("width") or 1280))
    height = max(64, int(body.get("height") or 720))
    png_path = _ensure_within_dir(
        _STA.state.work_dir / f"inventor_view_{direction}.png",
        _STA.state.work_dir,
    )

    def _run_render() -> dict[str, Any]:
      try:
        inv_app, _ = _get_inventor_app(allow_launch=False)
      except (_LicenseUnreachableError, _PyWin32MissingError) as setup_exc:
        return dict(setup_exc.payload)
      view = getattr(inv_app, "ActiveView", None)
      if view is None:
        raise RuntimeError("Inventor has no ActiveView.")
      cam = view.Camera
      prev_orientation = getattr(cam, "ViewOrientationType", None)
      # Inventor ViewOrientationTypeEnum constants.
      orient_map = {
          "iso_top_right": 10759,
          "iso": 10759,
          "front": 10764,
          "top": 10754,
          "right": 10755,
          "back": 10756,
          "bottom": 10757,
          "left": 10758,
      }
      try:
        if direction in orient_map:
          with contextlib.suppress(Exception):
            cam.ViewOrientationType = orient_map[direction]
            cam.Fit()
            cam.ApplyWithoutTransition()
        view.SaveAsBitmap(str(png_path), width, height)
      finally:
        if prev_orientation is not None and direction in orient_map:
          with contextlib.suppress(Exception):
            cam.ViewOrientationType = prev_orientation
            cam.ApplyWithoutTransition()
      if not png_path.is_file() or png_path.stat().st_size == 0:
        raise RuntimeError("Inventor SaveAsBitmap did not create a PNG file.")
      b64, size, digest = _read_artifact_b64(png_path)
      return {
          "status": "ok",
          "source": "native_inventor_com",
          "file_path": str(png_path),
          "bytes": size,
          "sha256": digest,
          "png_b64": b64,
      }

    return _STA.call(
        _run_render, timeout_s=timeout_s, action_name="render_viewport"
    )

  if action == "export_release":
    part_number = _sanitize_filename_token(
        str(body.get("part_number") or "ADSK-001"), "ADSK-001"
    )
    revision = _sanitize_filename_token(str(body.get("revision") or "A"), "A")
    include_stl = bool(body.get("include_stl", False))
    rel_dir = _ensure_within_dir(
        _STA.state.work_dir / f"release_{part_number}_{revision}",
        _STA.state.work_dir,
    )
    rel_dir.mkdir(parents=True, exist_ok=True)
    step_p = _ensure_within_dir(
        rel_dir / f"{part_number}_Rev{revision}.step", rel_dir
    )
    stl_p = _ensure_within_dir(
        rel_dir / f"{part_number}_Rev{revision}.stl", rel_dir
    )

    def _run_export() -> dict[str, Any]:
      try:
        inv_app, _ = _get_inventor_app(allow_launch=False)
      except (_LicenseUnreachableError, _PyWin32MissingError) as setup_exc:
        return dict(setup_exc.payload)
      doc = getattr(inv_app, "ActiveDocument", None)
      if doc is None:
        raise RuntimeError("No active Inventor document to export.")
      tobj = inv_app.TransientObjects
      step_addin = inv_app.ApplicationAddIns.ItemById(
          INVENTOR_STEP_TRANSLATOR_CLSID
      )
      ctx = tobj.CreateTranslationContext()
      ctx.Type = 13059  # kFileBrowseIOMechanism
      opts = tobj.CreateNameValueMap()
      data_med = tobj.CreateDataMedium()
      data_med.FileName = str(step_p)
      if step_addin.HasSaveCopyAsOptions(doc, ctx, opts):
        try:
          opts.SetValue("ApplicationProtocolType", 3)  # AP214
        except Exception:  # pylint: disable=broad-exception-caught
          with contextlib.suppress(Exception):
            opts.Add("ApplicationProtocolType", 3)
      step_addin.SaveCopyAs(doc, ctx, opts, data_med)
      if not step_p.is_file() or step_p.stat().st_size == 0:
        raise RuntimeError("Inventor STEP TranslatorAddIn produced no file.")
      step_b64, step_size, step_sha = _read_artifact_b64(step_p)
      out: dict[str, Any] = {
          "status": "ok",
          "execution_mode": "native_inventor_com",
          "step_path": str(step_p),
          "step_size_bytes": step_size,
          "step_sha256": step_sha,
          "step_b64": step_b64,
      }
      if include_stl:
        with contextlib.suppress(Exception):
          stl_addin = inv_app.ApplicationAddIns.ItemById(
              INVENTOR_STL_TRANSLATOR_CLSID
          )
          stl_med = tobj.CreateDataMedium()
          stl_med.FileName = str(stl_p)
          stl_opts = tobj.CreateNameValueMap()
          stl_addin.SaveCopyAs(doc, ctx, stl_opts, stl_med)
          if stl_p.is_file() and stl_p.stat().st_size > 0:
            stl_b64, stl_size, stl_sha = _read_artifact_b64(stl_p)
            out["stl_path"] = str(stl_p)
            out["stl_size_bytes"] = stl_size
            out["stl_sha256"] = stl_sha
            out["stl_b64"] = stl_b64
      return out

    return _STA.call(
        _run_export, timeout_s=timeout_s, action_name="export_release"
    )

  if action == "fetch_temp_export":
    raw_name = str(body.get("filename") or "").strip()
    compress = bool(body.get("compress", True))
    allowed_exts = frozenset({".step", ".stp", ".stl", ".dxf", ".f3d", ".png"})
    safe_leaf = pathlib.Path(raw_name.replace("\\", "/")).name
    if (
        not safe_leaf
        or safe_leaf != raw_name
        or "/" in raw_name
        or "\\" in raw_name
        or ".." in raw_name
    ):
      return {
          "status": "error",
          "ok": False,
          "error_code": "invalid_export_filename",
          "error": "filename must be a plain basename without path separators.",
      }
    if pathlib.Path(safe_leaf).suffix.lower() not in allowed_exts:
      return {
          "status": "error",
          "ok": False,
          "error_code": "disallowed_export_extension",
          "error": f"Extension not allowed for temp export fetch: {safe_leaf}",
      }
    export_root = (
        pathlib.Path(tempfile.gettempdir()) / "gemcad_fusion_exports"
    ).resolve()
    target_p = _ensure_within_dir(export_root / safe_leaf, export_root)
    if not target_p.is_file():
      return {
          "status": "error",
          "ok": False,
          "error_code": "export_file_not_found",
          "error": f"Temp export file not found: {safe_leaf}",
      }
    max_fetch_bytes = 32 * 1024 * 1024
    f_size = target_p.stat().st_size
    if f_size <= 0 or f_size > max_fetch_bytes:
      return {
          "status": "error",
          "ok": False,
          "error_code": "artifact_exceeds_chunked_export_limit",
          "error": (
              f"Temp export file size ({f_size} bytes) outside"
              f" 1..{max_fetch_bytes} byte limit."
          ),
          "size_bytes": f_size,
      }
    raw_bytes = target_p.read_bytes()
    digest = hashlib.sha256(raw_bytes).hexdigest()
    payload_bytes = zlib.compress(raw_bytes, 6) if compress else raw_bytes
    return {
        "status": "ok",
        "filename": safe_leaf,
        "size_bytes": len(raw_bytes),
        "compressed": compress,
        "wire_bytes": len(payload_bytes),
        "sha256": digest,
        "data_b64": base64.b64encode(payload_bytes).decode("ascii"),
    }

  return {
      "status": "error",
      "ok": False,
      "error": f"Unknown Autodesk daemon RPC action: {action!r}",
  }


class _Handler(daemon_http_core.SingleRpcDaemonHandler):
  """HTTP JSON RPC and health handler for the Autodesk worker daemon."""

  _bind_all_hint = "--auth_token / GEMCAD_AUTODESK_DAEMON_TOKEN"
  _max_post_body_bytes = MAX_POST_BODY_BYTES

  def _auth_settings(self) -> tuple[str, str]:
    return AUTH_TOKEN, BIND_HOST

  def _on_shutdown(self) -> None:
    _STA.stop()

  def _dispatch_rpc_body(self, body: dict[str, Any]) -> dict[str, Any]:
    return _dispatch_rpc(body)

  def do_GET(self) -> None:  # pylint: disable=invalid-name
    """Handles GET `/health` probes."""
    if self._reject_if_untrusted(is_post=False):
      return
    if self.path.split("?", 1)[0] == "/health":
      if not self.is_request_authenticated():
        self._send_json(
            200,
            {
                "status": "ok",
                "daemon_version": DAEMON_VERSION,
                "worker_id": WORKER_ID,
                "bridge_only": BRIDGE_ONLY,
                "busy": _STA.state.busy_executing,
                "busy_executing": _STA.state.busy_executing,
            },
        )
        return
      running = _list_running_autodesk_processes()
      installs = _discover_autodesk_installations()
      self._send_json(
          200,
          {
              "status": "ok",
              "daemon_version": DAEMON_VERSION,
              "worker_id": WORKER_ID,
              "port": LISTEN_PORT,
              "python_executable": sys.executable,
              "bridge_only": BRIDGE_ONLY,
              "busy": _STA.state.busy_executing,
              "busy_executing": _STA.state.busy_executing,
              "sta_busy": _STA.is_busy(),
              "sta_busy_seconds": _STA.busy_seconds(),
              "jobs_completed": _STA.state.jobs_completed,
              "mode": _STA.state.mode,
              "protect_user_session": _STA.state.protect_user_session,
              "inventor_installed": installs["inventor_installed"],
              "autocad_installed": installs["autocad_installed"],
              "autocad_lt_installed": installs["autocad_lt_installed"],
              "civil3d_installed": installs["civil3d_installed"],
              "fusion_installed": installs["fusion_installed"],
              "revit_installed": installs["revit_installed"],
              "navisworks_installed": installs["navisworks_installed"],
              "dwg_trueview_installed": installs["dwg_trueview_installed"],
              "vault_installed": installs["vault_installed"],
              "fusion_mcp_port": installs["fusion_mcp_port"],
              "fusion_mcp_listening_27182": installs[
                  "fusion_mcp_listening_27182"
              ],
              "running_processes": running,
              "active_document_name": _STA.state.active_document_name,
              "active_document_path": _STA.state.active_document_path,
          },
      )
      return
    self._send_json(404, {"status": "error", "error": "Not found"})


def main() -> None:
  daemon_http_core.scrub_process_daemon_token_env()
  daemon_http_core.ReusableThreadingHTTPServer(
      (BIND_HOST, LISTEN_PORT), _Handler
  ).serve_forever()


if __name__ == "__main__":
  main()
