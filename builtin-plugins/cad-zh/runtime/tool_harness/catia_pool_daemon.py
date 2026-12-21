"""Windows STA COM worker daemon for Dassault CATIA V5 & 3DEXPERIENCE 2026x.

Runs a dedicated Single-Threaded Apartment (STA) COM thread behind a local
HTTP server (`127.0.0.1:9850..9853`) for non-destructive live attach,
working-copy isolation, COM automation, B-Rep/tree inspection, and export.
"""

from __future__ import annotations

import base64
import glob
import hashlib
import math
import os
import pathlib
import re
import shutil
import struct
import sys
import tempfile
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

DAEMON_VERSION = "v1_gemcad_catia_placeholder"
os.environ["PYTHONUTF8"] = "1"
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

DEFAULT_EXEC_TIMEOUT_S = 60.0
MAX_EXEC_TIMEOUT_CEILING_S = 240.0
MIN_EXEC_TIMEOUT_S = 5.0
DEFAULT_CATIA_MODAL_STALL_TIMEOUT_S = 15.0
DEFAULT_CATIA_PRE_EXISTING_MODAL_STALL_S = 6.0
MAX_POST_BODY_BYTES = 16 * 1024 * 1024


def _resolve_catia_optional_stall_s(
    explicit_s: float | None,
    env_var: str,
    default_s: float | None,
    *,
    minimum_s: float = 2.0,
) -> float | None:
  """Resolves CATIA modal stall timeout (`<=0` or `'off'` disables)."""
  return daemon_http_core.resolve_optional_stall_s(
      explicit_s, env_var, default_s, minimum_s=minimum_s
  )


WORKER_ID, LISTEN_PORT, BRIDGE_ONLY, BIND_HOST = (
    daemon_http_core.parse_worker_cli_args(sys.argv, default_port=9850)
)

CATIA_PROCESS_NAMES = ("cnext.exe", "3dexperience.exe", "catia.exe")
CATIA_EXTENSIONS = (
    ".catpart",
    ".catproduct",
    ".catdrawing",
    ".catprocess",
    ".3dxml",
    ".cgr",
)
_DESTRUCTIVE_LIVE_TOKENS = (
    ".quit(",
    "taskkill",
    "stop-process",
    "os.kill",
    "plmpropagateservice",
    ".propagate(",
)

_ALLOWED_TEMP_EXPORT_EXTS = frozenset({
    ".step",
    ".stp",
    ".stl",
    ".3dxml",
    ".png",
    ".bmp",
    ".jpg",
    ".jpeg",
    ".catpart",
    ".catproduct",
})
_MAX_TEMP_EXPORT_FETCH_BYTES = 32 * 1024 * 1024


def _catia_temp_export_root() -> pathlib.Path:
  """Returns the dedicated temp export directory for CATIA wire transfers."""
  root = (
      pathlib.Path(tempfile.gettempdir()) / "gemcad_catia_exports"
  ).resolve()
  root.mkdir(parents=True, exist_ok=True)
  return root


def _ensure_within_dir(
    candidate: pathlib.Path, root: pathlib.Path
) -> pathlib.Path:
  """Resolves `candidate` and verifies it remains strictly inside `root`."""
  try:
    return daemon_http_core.ensure_within_dir(candidate, root)
  except ValueError as exc:
    raise ValueError(
        f"Path {candidate.resolve()} escapes allowed directory {root.resolve()}"
    ) from exc


ACTIVE_CLIENT_USER = daemon_http_core.resolve_client_user(sys.argv, os.environ)
_CATIA_AUTH_TOKEN_ENV_KEYS = (
    "GEMCAD_CATIA_DAEMON_TOKEN",
    "GEMCAD_DAEMON_TOKEN",
    "GEMCAD_LOOPBACK_TOKEN",
)
AUTH_TOKEN = daemon_http_core.resolve_daemon_auth_token(
    sys.argv,
    os.environ,
    _CATIA_AUTH_TOKEN_ENV_KEYS,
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


def _sanitize_for_json_on_sta(value, depth: int = 0):
  """Converts COM proxies and Python values to JSON-safe data on the STA thread."""
  return daemon_http_core.sanitize_for_json(
      value, name_attrs=("FullName", "Name"), depth=depth
  )


def _list_running_catia_processes() -> list[dict[str, Any]]:
  """Enumerates running CATIA V5 (`CNEXT.exe`) and 3DEXPERIENCE processes."""
  found: list[dict[str, Any]] = []
  for proc in daemon_http_core.iter_win32_processes(CATIA_PROCESS_NAMES):
    exe_low = proc.exe_name.lower()
    is_3dx_proc = (
        "3dexperience" in exe_low
        or "3dexperience" in proc.exe_path.lower()
        or (
            bool(proc.exe_path)
            and os.path.isfile(
                os.path.join(os.path.dirname(proc.exe_path), "3DEXPERIENCE.exe")
            )
        )
    )
    flavor = "3dexperience" if is_3dx_proc else "catia_v5"
    found.append({
        "pid": proc.pid,
        "exe": proc.exe_name,
        "path": proc.exe_path,
        "flavor": flavor,
    })
  return found


_CATIA_PROGRESS_DIALOG_TOKENS = (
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
_CATIA_BLOCKING_DIALOG_OVERRIDE_TOKENS = (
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


def _is_catia_progress_dialog(title: str) -> bool:
  """Returns True for non-interactive progress bars so long tasks aren't cut."""
  low = str(title or "").strip().lower()
  if not low:
    return False
  if any(tok in low for tok in _CATIA_BLOCKING_DIALOG_OVERRIDE_TOKENS):
    return False
  return any(tok in low for tok in _CATIA_PROGRESS_DIALOG_TOKENS)


_NON_BLOCKING_CATIA_WINDOW_TITLES = frozenset({
    "popupfatherwindow",
})
_NON_BLOCKING_CATIA_WINDOW_CLASSES = frozenset({
    "ime",
    "msctfime ui",
    "tooltips_class32",
    "sysdragimage",
    "n/a [ l_catdlgmfclonghelp ]",
})


def _is_non_blocking_catia_window_class(cls_name: Any) -> bool:
  """Returns True when a Win32 class belongs to non-blocking CATIA chrome."""
  cls_low = str(cls_name or "").strip().lower()
  return (
      cls_low in _NON_BLOCKING_CATIA_WINDOW_CLASSES
      or "l_catdlgmfclonghelp" in cls_low
  )


def _is_blocking_catia_dialog_window(
    cls_name: str,
    title: str,
    *,
    has_owner: bool,
    owner_enabled: bool | None = None,
) -> bool:
  """Returns True only for genuinely blocking CATIA/3DEXPERIENCE modal dialogs.

  3DEXPERIENCE R2026x/R2027x (`B428`/`B429_Cloud`) permanently hosts visible
  modeless MFC windows such as `PopupFatherWindow` (`AfxWnd140u`) and toast
  popups (`l_CATDlgMfcLongHelp`) whose owner remains enabled. Keep standard
  `#32770` dialogs (e.g. `"Platforms"` login, Save As, Licensing errors) and
  any owned window that actually disables its owner (`IsWindowEnabled == 0`).

  Args:
    cls_name: Win32 window class name.
    title: Win32 window title text.
    has_owner: Whether the window has a non-null Win32 owner (`GW_OWNER`).
    owner_enabled: Result of `IsWindowEnabled(owner)` when known, or None.

  Returns:
    True when the window is a blocking modal dialog.
  """
  cls_low = str(cls_name or "").strip().lower()
  title_low = str(title or "").strip().lower()
  if _is_non_blocking_catia_window_class(cls_low):
    return False
  if title_low in _NON_BLOCKING_CATIA_WINDOW_TITLES:
    return False
  if cls_low == "#32770":
    return True
  if has_owner and title_low:
    return owner_enabled is not None and not owner_enabled
  return False


def _enumerate_blocking_catia_dialogs(
    target_pids: Any = None,
) -> list[dict[str, Any]]:
  """Enumerates visible Win32 modal/dialog windows (via EnumWindows)."""
  pids = {int(p) for p in target_pids or () if int(p) > 0}
  if not pids:
    pids = {int(p["pid"]) for p in _list_running_catia_processes()}
  if not pids:
    return []
  rows = daemon_http_core.enum_win32_windows(
      pids,
      include_title=True,
      include_class=True,
      include_owner=True,
      include_owner_enabled=True,
      include_children=True,
      skip_window_fn=lambda title, cls, owner: (
          _is_non_blocking_catia_window_class(cls)
          or str(title or "").strip().lower()
          in _NON_BLOCKING_CATIA_WINDOW_TITLES
          or (
              str(cls or "").strip().lower() != "#32770"
              and not (owner and str(title or "").strip())
          )
      ),
  )
  dialogs: list[dict[str, Any]] = []
  for row in rows:
    cls_name = str(row.get("class_name") or "")
    title = str(row.get("title") or "")
    owner = int(row.get("owner_hwnd") or 0)
    if _is_blocking_catia_dialog_window(
        cls_name,
        title,
        has_owner=bool(owner),
        owner_enabled=row.get("owner_enabled"),
    ):
      entry: dict[str, Any] = {
          "hwnd": int(row["hwnd"]),
          "pid": int(row["pid"]),
          "class_name": cls_name,
          "title": title,
          "is_owned_dialog": bool(owner),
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


def _probe_catia_win32_window_responsive(
    target_pids: Any = None, timeout_ms: int = 250
) -> bool | None:
  """Probes whether a CATIA/3DEXPERIENCE main window pumps WM_NULL."""
  if os.name != "nt":
    return None
  pids = {int(p) for p in target_pids or () if int(p) > 0}
  if not pids:
    pids = {int(p["pid"]) for p in _list_running_catia_processes()}
  main_hwnds = [
      row["hwnd"]
      for row in daemon_http_core.enum_win32_windows(
          pids, skip_owned=True, exclude_classes=("#32770",)
      )
  ]
  return daemon_http_core.probe_win32_windows_responsive(
      main_hwnds, timeout_ms=timeout_ms
  )


def _discover_catia_installations() -> dict[str, Any]:
  """Discovers CATIA V5 (`CNEXT.exe`) and 3DEXPERIENCE (`3DEXPERIENCE.exe`)."""
  v5_exes = []
  x3d_exes = []
  for env_k in ("CATIA_ROOT", "CATInstallPath", "DS_3DEXPERIENCE_ROOT"):
    ev = os.environ.get(env_k, "").strip()
    if not ev:
      continue
    for rel in (
        r"win_b64\code\bin\CNEXT.exe",
        r"code\bin\CNEXT.exe",
        r"CNEXT.exe",
    ):
      cand = os.path.join(ev, rel)
      if os.path.isfile(cand) and cand not in v5_exes:
        v5_exes.append(cand)
    for rel in (
        r"win_b64\code\bin\3DEXPERIENCE.exe",
        r"code\bin\3DEXPERIENCE.exe",
        r"3DEXPERIENCE.exe",
    ):
      cand = os.path.join(ev, rel)
      if os.path.isfile(cand) and cand not in x3d_exes:
        x3d_exes.append(cand)

  for drive in ("C:", "D:", "E:"):
    for pat in (
        (
            rf"{drive}\Program Files\Dassault"
            r" Systemes\B*\win_b64\code\bin\CNEXT.exe"
        ),
        (
            rf"{drive}\Program Files\Dassault"
            r" Systemes\*CATIA*\win_b64\code\bin\CNEXT.exe"
        ),
    ):
      for hit in sorted(glob.glob(pat), reverse=True):
        if os.path.isfile(hit) and hit not in v5_exes:
          v5_exes.append(hit)
    for pat in (
        (
            rf"{drive}\Program Files\Dassault"
            r" Systemes\B*\win_b64\code\bin\3DEXPERIENCE.exe"
        ),
        (
            rf"{drive}\Program Files\Dassault"
            r" Systemes\R20*\win_b64\code\bin\3DEXPERIENCE.exe"
        ),
        (
            rf"{drive}\Program Files\Dassault"
            r" Systemes\*3DEXPERIENCE*\win_b64\code\bin\3DEXPERIENCE.exe"
        ),
    ):
      for hit in sorted(glob.glob(pat), reverse=True):
        if os.path.isfile(hit) and hit not in x3d_exes:
          x3d_exes.append(hit)

  # 3DEXPERIENCE (e.g. R2026x B428) ships a co-located internal `CNEXT.exe`
  # next to `3DEXPERIENCE.exe` in `win_b64\code\bin\`. Exclude those from
  # `v5_exes` so pure 3DEXPERIENCE machines do not falsely report CATIA V5.
  def _norm_bin_dir(exe_p: str) -> str:
    return os.path.dirname(exe_p.replace("\\", "/")).rstrip("/").lower()

  x3d_bin_dirs = {_norm_bin_dir(p) for p in x3d_exes}
  v5_exes = [
      p
      for p in v5_exes
      if _norm_bin_dir(p) not in x3d_bin_dirs
      and not os.path.isfile(
          os.path.join(os.path.dirname(p), "3DEXPERIENCE.exe")
      )
  ]

  com_progids = {}
  if os.name == "nt":
    try:
      import winreg  # pylint: disable=g-import-not-at-top

      for progid in (
          "CATIA.Application",
          "CATIA.Application.1",
          "INFITF.Application",
      ):
        found_key = False
        for hive, prefix in (
            (winreg.HKEY_CLASSES_ROOT, ""),
            (winreg.HKEY_LOCAL_MACHINE, "SOFTWARE\\Classes\\"),
        ):
          for flag in (0, winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
              with winreg.OpenKey(
                  hive,
                  prefix + progid + r"\CLSID",
                  0,
                  winreg.KEY_READ | flag,
              ):
                found_key = True
                break
            except OSError:
              pass
          if found_key:
            break
        com_progids[progid] = found_key
    except Exception:  # pylint: disable=broad-exception-caught
      pass

  return {
      "catia_v5_exes": v5_exes,
      "catia_3dx_exes": x3d_exes,
      "catia_v5_installed": bool(v5_exes),
      "catia_3dx_installed": bool(x3d_exes),
      "installed": bool(v5_exes or x3d_exes),
      "com_progids": com_progids,
      "com_registered": any(com_progids.values()),
  }


_DEFAULT_DSLS_CONFIG_PATH = (
    r"C:\ProgramData\DassaultSystemes\Licenses\DSLicSrv.txt"
)


class _LicenseUnreachableError(RuntimeError):
  """Raised when configured CATIA license servers are unreachable via TCP."""

  def __init__(self, payload: dict[str, Any]) -> None:
    self.payload = dict(payload)
    super().__init__(str(payload.get("error") or "license_unreachable"))


def _discover_catia_license_entries(
    *,
    env: dict[str, str] | None = None,
    dsls_default_path: str | None = None,
    is_windows: bool | None = None,
) -> tuple[list[dict[str, Any]], list[str], bool]:
  """Discovers CATIA DSLS, RLM, and FlexLM endpoints via `license_preflight`.

  Unconfigured 3DEXPERIENCE cloud/named-user environments yield empty entries
  (`allow_default_endpoints_when_unconfigured=False`) so cold launches fail
  open cleanly.

  Args:
    env: Optional environment mapping (defaults to `os.environ`).
    dsls_default_path: Default path to `DSLicSrv.txt` (defaults to
      `_DEFAULT_DSLS_CONFIG_PATH` resolved at call time).
    is_windows: Override Windows separator handling (`None` auto-detects).

  Returns:
    Tuple `(entries, dsls_config_files, has_nodelocked_or_local_file)`.
  """
  eff_env = os.environ if env is None else env
  eff_dsls_default = (
      _DEFAULT_DSLS_CONFIG_PATH
      if dsls_default_path is None
      else dsls_default_path
  )
  dsls_config_files: list[str] = []
  for env_k in ("DSLS_CONFIG", "DS_LICENSE_FILE"):
    ev = str(eff_env.get(env_k) or "").strip()
    if ev and os.path.isfile(ev) and ev not in dsls_config_files:
      dsls_config_files.append(ev)
  if (
      eff_dsls_default
      and os.path.isfile(eff_dsls_default)
      and eff_dsls_default not in dsls_config_files
  ):
    dsls_config_files.append(eff_dsls_default)

  if license_preflight is None:
    return [], dsls_config_files, False

  groups = (
      (
          "DSLS",
          ("DSLS_CONFIG", "DS_LICENSE_FILE"),
          (eff_dsls_default,) if eff_dsls_default else (),
          license_preflight.DEFAULT_DSLS_PORT,
          True,
      ),
      (
          "RLM",
          ("RLM_LICENSE",),
          (),
          license_preflight.DEFAULT_RLM_PORT,
          False,
      ),
      (
          "FlexLM",
          ("LM_LICENSE_FILE",),
          (),
          license_preflight.DEFAULT_FLEXLM_PORT,
          False,
      ),
  )

  entries: list[dict[str, Any]] = []
  seen: set[tuple[str, int]] = set()
  has_nodelocked = False
  for kind, env_vars, file_cands, dport, dsls_fmt in groups:
    disc = license_preflight.discover_license_endpoints(
        suite="catia",
        env_vars=env_vars,
        file_candidates=file_cands,
        default_port=dport,
        default_endpoints=(),
        allow_default_endpoints_when_unconfigured=False,
        dsls_format=dsls_fmt,
        env=eff_env,
        is_windows=is_windows,
    )
    if disc.has_nodelocked_or_local_file:
      has_nodelocked = True
    src_label = ", ".join(disc.sources) if disc.sources else kind
    for host, port in disc.endpoints:
      key = (host.lower(), int(port))
      if key in seen:
        continue
      seen.add(key)
      entries.append({
          "kind": kind,
          "host": host,
          "port": int(port),
          "source": src_label,
      })
  return entries, dsls_config_files, has_nodelocked


def _check_catia_license_preflight(
    *,
    has_live_session: bool = False,
    env: dict[str, str] | None = None,
    dsls_default_path: str | None = None,
    is_windows: bool | None = None,
    force_refresh: bool = False,
    allow_in_tests: bool = False,
    probe_fn: Any = None,
) -> dict[str, Any]:
  """Runs bounded <1.5s parallel TCP license preflight for cold CATIA launch."""
  if license_preflight is None:
    return {
        "status": "skipped",
        "ok": True,
        "reachable": True,
        "suite": "catia",
        "skipped_reason": "preflight_helper_unavailable",
        "checked_endpoints": [],
        "elapsed_ms": 0.0,
        "cache_hit": False,
    }
  entries, _, has_nodelocked = _discover_catia_license_entries(
      env=env,
      dsls_default_path=dsls_default_path,
      is_windows=is_windows,
  )
  endpoints = [(str(e["host"]), int(e["port"])) for e in entries]
  return license_preflight.check_license_endpoints_reachable(
      endpoints,
      suite="catia",
      timeout_s=license_preflight.DEFAULT_PREFLIGHT_TIMEOUT_S,
      force_refresh=force_refresh,
      allow_in_tests=allow_in_tests,
      has_live_session=has_live_session,
      has_nodelocked_or_local_file=has_nodelocked,
      env=env,
      probe_fn=probe_fn,
  )


def _probe_catia_licenses(
    *,
    env: dict[str, str] | None = None,
    dsls_default_path: str | None = None,
    is_windows: bool | None = None,
    force_refresh: bool = False,
    allow_in_tests: bool = False,
    probe_fn: Any = None,
) -> dict[str, Any]:
  """Probes DSLS (`DSLicSrv.txt`), RLM, and FlexLM reachability in parallel."""
  entries, dsls_files, has_nodelocked = _discover_catia_license_entries(
      env=env,
      dsls_default_path=dsls_default_path,
      is_windows=is_windows,
  )
  if license_preflight is None:
    return {
        "dsls_config_files": dsls_files,
        "servers": [],
        "any_license_reachable": False,
        "has_nodelocked_or_local_file": False,
        "preflight": {
            "status": "skipped",
            "ok": True,
            "reachable": True,
            "suite": "catia",
            "skipped_reason": "preflight_helper_unavailable",
            "checked_endpoints": [],
            "elapsed_ms": 0.0,
            "cache_hit": False,
        },
    }
  endpoints = [(str(e["host"]), int(e["port"])) for e in entries]
  preflight = license_preflight.check_license_endpoints_reachable(
      endpoints,
      suite="catia",
      timeout_s=license_preflight.DEFAULT_PREFLIGHT_TIMEOUT_S,
      force_refresh=force_refresh,
      allow_in_tests=allow_in_tests,
      has_live_session=False,
      has_nodelocked_or_local_file=has_nodelocked,
      env=env,
      probe_fn=probe_fn,
  )
  probe_map = preflight.get("probe_results") or {}
  servers: list[dict[str, Any]] = []
  for entry in entries:
    host = str(entry["host"])
    port = int(entry["port"])
    ep_str = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    tcp_reachable: bool | None = (
        bool(probe_map[ep_str]) if ep_str in probe_map else None
    )
    servers.append({
        "kind": entry["kind"],
        "host": host,
        "port": port,
        "source": entry["source"],
        "tcp_reachable": tcp_reachable,
    })
  any_reachable: bool | None
  if preflight.get("status") == "skipped" and servers:
    any_reachable = None
  else:
    any_reachable = any(bool(s["tcp_reachable"]) for s in servers)
  return {
      "dsls_config_files": dsls_files,
      "servers": servers,
      "any_license_reachable": any_reachable,
      "has_nodelocked_or_local_file": has_nodelocked,
      "preflight": preflight,
  }


_MAX_INSPECT_COMPONENTS = 500
_MAX_INSPECT_BODIES = 500
_MAX_INSPECT_FEATURES = 200
_MAX_INSPECT_PARAMETERS = 200

_CATIA_MEASURABLE_VOLUME_TYPE = 11
_CAT_CAPTURE_FORMAT_TIFF = 2
_CAT_CAPTURE_FORMAT_BMP = 4
_CAT_CAPTURE_FORMAT_JPEG = 5


def _safe_com_getattr(obj: Any, attr: str, default: Any = None) -> Any:
  """Reads a COM attribute without letting pywintypes.com_error escape."""
  if obj is None:
    return default
  try:
    return getattr(obj, attr, default)
  except Exception:  # pylint: disable=broad-exception-caught
    return default


def _safe_com_str(obj: Any, attr: str, default: str = "") -> str:
  """Reads a string COM attribute safely."""
  val = _safe_com_getattr(obj, attr, None)
  if val is None:
    return default
  try:
    text = str(val).strip()
  except Exception:  # pylint: disable=broad-exception-caught
    return default
  return text or default


def _safe_com_count(collection: Any) -> int | None:
  """Reads a COM collection Count as a non-negative int, or None."""
  raw_count = _safe_com_getattr(collection, "Count", None)
  if raw_count is None:
    return None
  try:
    return max(0, int(raw_count))
  except Exception:  # pylint: disable=broad-exception-caught
    return None


def _resolve_active_doc_or_editor(app: Any) -> tuple[Any, Any, bool]:
  """Resolves CATIA V5 ActiveDocument or 3DEXPERIENCE ActiveEditor.ActiveObject.

  Args:
    app: Live CATIA V5 or 3DEXPERIENCE `Application` COM object.

  Returns:
    `(active_doc_or_object, active_editor, is_3dexperience_editor)` where
    `is_3dexperience_editor` is True when resolved via `ActiveEditor`.
  """
  if app is None:
    return None, None, False
  try:
    doc = app.ActiveDocument
    if doc is not None:
      return doc, None, False
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  editor = _safe_com_getattr(app, "ActiveEditor")
  if editor is not None:
    act_obj = _safe_com_getattr(editor, "ActiveObject")
    return act_obj, editor, True
  return None, None, False


def _detect_runtime_flavor(
    app: Any, running_processes: list[dict[str, Any]] | None = None
) -> str:
  """Detects whether the active CATIA COM runtime is V5 or 3DEXPERIENCE V6."""
  if app is not None:
    if _safe_com_getattr(app, "ActiveEditor") is not None:
      return "3dexperience"
    if _safe_com_getattr(app, "Editors") is not None:
      return "3dexperience"
    if _safe_com_getattr(app, "Documents") is not None:
      return "catia_v5"
  for proc in running_processes or ():
    flv = str(proc.get("flavor") or "").strip().lower()
    if flv in ("3dexperience", "catia_v5"):
      return flv
  return ""


def _resolve_3dx_part_from_occurrence(obj: Any) -> Any:
  """Resolves an embedded 3DShape `Part` from a 3DEXPERIENCE VPM occurrence."""
  if obj is None:
    return None
  part = _safe_com_getattr(obj, "Part")
  if part is not None:
    return part
  if _safe_com_getattr(obj, "Bodies") is not None:
    return obj
  ref = _safe_com_getattr(obj, "InstanceOccurrenceOf")
  if ref is None:
    ref = _safe_com_getattr(obj, "Reference")
  if ref is None:
    ref = obj
  reps = _safe_com_getattr(ref, "RepInstances")
  rep_count = _safe_com_count(reps) or 0
  for idx in range(1, min(rep_count, 32) + 1):
    try:
      rep_inst = reps.Item(idx)
    except Exception:  # pylint: disable=broad-exception-caught
      continue
    rep_ref = _safe_com_getattr(rep_inst, "ReferenceInstanceOf")
    if rep_ref is None:
      rep_ref = _safe_com_getattr(rep_inst, "Reference")
    cand_part = _safe_com_getattr(rep_ref, "Part") or _safe_com_getattr(
        rep_inst, "Part"
    )
    if cand_part is not None:
      return cand_part
  return None


def _read_com_finite_float(
    obj: Any, method_name: str, prop_name: str = ""
) -> float | None:
  """Reads a finite float from a 3DX COM zero-arg method or V5 property."""
  if obj is None:
    return None
  raw = None
  if method_name:
    fn = _safe_com_getattr(obj, method_name)
    if callable(fn):
      try:
        raw = fn()
      except Exception:  # pylint: disable=broad-exception-caught
        raw = None
  if raw is None and prop_name:
    cand = _safe_com_getattr(obj, prop_name)
    if cand is not None and not callable(cand):
      raw = cand
  if raw is None or isinstance(raw, bool):
    return None
  try:
    val = float(raw)
  except (TypeError, ValueError):
    return None
  return val if math.isfinite(val) else None


def _read_com_vec3(
    obj: Any, method_name: str, *, scale: float = 1.0
) -> list[float] | None:
  """Reads a 3D coordinate vector from a 3-arg COM out-parameter method."""
  fn = _safe_com_getattr(obj, method_name)
  if not callable(fn):
    return None
  try:
    raw = fn(0.0, 0.0, 0.0)
  except Exception:  # pylint: disable=broad-exception-caught
    return None
  if not isinstance(raw, (tuple, list)) or len(raw) != 3:
    return None
  coords: list[float] = []
  for item in raw:
    if isinstance(item, bool):
      return None
    try:
      val = float(item) * scale
    except (TypeError, ValueError):
      return None
    if not math.isfinite(val):
      return None
    coords.append(round(val, 4))
  return coords


def _extract_body_mass_properties(
    main_body: Any, doc: Any, editor: Any
) -> dict[str, Any]:
  """Extracts volume (mm^3), area (mm^2), mass (g), and COG (mm) from CATIA.

  Supports both 3DEXPERIENCE R2026x/R2027x (`InertiaService.GetInertiaElement`
  zero-arg methods and 2-arg `MeasurableService.GetMeasurable(body, 11)`) and
  CATIA V5 (`SPAWorkbench.GetMeasurable(body)` properties).

  Args:
    main_body: Active part `MainBody` COM object.
    doc: Active CATIA document or 3DEXPERIENCE `ActiveObject`.
    editor: Active 3DEXPERIENCE `Editor` COM object, or None on V5.

  Returns:
    Dictionary containing any extracted `volume_mm3`, `area_mm2`, `mass_g`,
    and `cog_mm` fields.
  """
  if main_body is None:
    return {}
  mass_props: dict[str, Any] = {}

  # 1. 3DEXPERIENCE `InertiaService`: exposes GetVolume (m^3), GetArea (m^2),
  #    GetMass (kg), and GetCOGPosition (m) as zero/3-arg methods (and V5
  #    property fallbacks).
  if editor is not None:
    get_svc = _safe_com_getattr(editor, "GetService")
    if callable(get_svc):
      try:
        inertia_svc = get_svc("InertiaService")
        get_ie = _safe_com_getattr(inertia_svc, "GetInertiaElement")
        if callable(get_ie):
          ie = get_ie(main_body)
          vol_m3 = _read_com_finite_float(ie, "GetVolume", "Volume")
          area_m2 = _read_com_finite_float(ie, "GetArea", "Area")
          mass_kg = _read_com_finite_float(ie, "GetMass", "Mass")
          cog_mm = _read_com_vec3(ie, "GetCOGPosition", scale=1000.0)
          if vol_m3 is not None and vol_m3 > 0.0:
            mass_props["volume_mm3"] = round(vol_m3 * 1e9, 4)
          if area_m2 is not None and area_m2 > 0.0:
            mass_props["area_mm2"] = round(area_m2 * 1e6, 4)
          if mass_kg is not None and mass_kg > 0.0:
            mass_props["mass_g"] = round(mass_kg * 1000.0, 4)
          if cog_mm is not None and mass_props:
            mass_props["cog_mm"] = cog_mm
      except Exception:  # pylint: disable=broad-exception-caught
        pass

  # 2. CATIA V5 `SPAWorkbench` (1-arg GetMeasurable + properties) or
  #    3DEXPERIENCE `MeasurableService` (2-arg GetMeasurable(body, 11) +
  #    GetVolume/GetArea/GetCOfG where GetCOfG returns mm directly).
  if (
      "volume_mm3" not in mass_props
      or "area_mm2" not in mass_props
      or "cog_mm" not in mass_props
  ):
    spa = None
    is_3dx_measurable_svc = False
    get_wb = _safe_com_getattr(doc, "GetWorkbench")
    if callable(get_wb):
      try:
        spa = get_wb("SPAWorkbench")
      except Exception:  # pylint: disable=broad-exception-caught
        spa = None
    if spa is None and editor is not None:
      get_svc = _safe_com_getattr(editor, "GetService")
      if callable(get_svc):
        for svc_name in ("SPAWorkbench", "MeasurableService"):
          try:
            spa = get_svc(svc_name)
            if spa is not None:
              is_3dx_measurable_svc = svc_name == "MeasurableService"
              break
          except Exception:  # pylint: disable=broad-exception-caught
            spa = None
    meas = None
    if spa is not None:
      get_m = _safe_com_getattr(spa, "GetMeasurable")
      if callable(get_m):
        if is_3dx_measurable_svc:
          try:
            meas = get_m(main_body, _CATIA_MEASURABLE_VOLUME_TYPE)
          except Exception:  # pylint: disable=broad-exception-caught
            meas = None
        if meas is None:
          try:
            meas = get_m(main_body)
          except Exception:  # pylint: disable=broad-exception-caught
            try:
              meas = get_m(main_body, _CATIA_MEASURABLE_VOLUME_TYPE)
            except Exception:  # pylint: disable=broad-exception-caught
              meas = None
      else:
        get_mc = _safe_com_getattr(spa, "GetMeasurableInContext")
        if callable(get_mc):
          try:
            meas = get_mc(main_body, doc)
          except Exception:  # pylint: disable=broad-exception-caught
            meas = None
    if meas is not None:
      vol_m3 = _read_com_finite_float(meas, "GetVolume", "Volume")
      area_m2 = _read_com_finite_float(meas, "GetArea", "Area")
      if (
          "volume_mm3" not in mass_props
          and vol_m3 is not None
          and vol_m3 >= 0.0
      ):
        mass_props["volume_mm3"] = round(vol_m3 * 1e9, 4)
      if (
          "area_mm2" not in mass_props
          and area_m2 is not None
          and area_m2 >= 0.0
      ):
        mass_props["area_mm2"] = round(area_m2 * 1e6, 4)
      if "cog_mm" not in mass_props and any(
          mass_props.get(k, 0.0) > 0.0
          for k in ("volume_mm3", "area_mm2", "mass_g")
      ):
        # 3DEXPERIENCE `MeasurableVolume.GetCOfG` returns millimeters directly.
        cog_mm = _read_com_vec3(meas, "GetCOfG", scale=1.0)
        if cog_mm is not None:
          mass_props["cog_mm"] = cog_mm
  return mass_props


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
  """Encodes a single PNG chunk with length, tag, payload, and CRC-32."""
  return (
      struct.pack(">I", len(payload))
      + tag
      + payload
      + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
  )


def _bmp_bytes_to_png_bytes(bmp_bytes: bytes) -> bytes:
  """Converts uncompressed 24-bpp or 32-bpp Windows BMP bytes to PNG bytes."""
  if len(bmp_bytes) < 54 or bmp_bytes[:2] != b"BM":
    raise ValueError("Input is not a valid Windows BMP image.")
  pixel_offset = struct.unpack_from("<I", bmp_bytes, 10)[0]
  width, raw_height = struct.unpack_from("<ii", bmp_bytes, 18)
  bpp = struct.unpack_from("<H", bmp_bytes, 28)[0]
  compression = struct.unpack_from("<I", bmp_bytes, 30)[0]
  if width <= 0 or raw_height == 0 or compression != 0 or bpp not in (24, 32):
    raise ValueError(
        f"Unsupported BMP layout (w={width}, h={raw_height}, bpp={bpp},"
        f" comp={compression})."
    )
  top_down = raw_height < 0
  height = abs(raw_height)
  bytes_per_px = bpp // 8
  row_stride = ((width * bytes_per_px + 3) // 4) * 4
  if pixel_offset + height * row_stride > len(bmp_bytes):
    raise ValueError("BMP pixel payload is truncated.")
  scanlines = bytearray()
  for y in range(height):
    src_y = y if top_down else (height - 1 - y)
    off = pixel_offset + src_y * row_stride
    raw_row = bmp_bytes[off : off + width * bytes_per_px]
    rgb = bytearray(width * 3)
    if bpp == 24:
      rgb[0::3] = raw_row[2::3]
      rgb[1::3] = raw_row[1::3]
      rgb[2::3] = raw_row[0::3]
    else:
      rgb[0::3] = raw_row[2::4]
      rgb[1::3] = raw_row[1::4]
      rgb[2::3] = raw_row[0::4]
    scanlines.append(0)
    scanlines.extend(rgb)

  ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
  idat = zlib.compress(bytes(scanlines), 6)
  return (
      b"\x89PNG\r\n\x1a\n"
      + _png_chunk(b"IHDR", ihdr)
      + _png_chunk(b"IDAT", idat)
      + _png_chunk(b"IEND", b"")
  )


def _capture_viewer_image(
    active_viewer: Any, capture_fn: Any, eff_cap_path: str
) -> None:
  """Captures the CATIA viewer to `eff_cap_path` using the true image format.

  CATIA `CatCaptureFormat` has no native PNG enum (`0=CGM`, `1=EMF`, `2=TIFF`,
  `3=TIFFGreyScale`, `4=BMP`, `5=JPEG`). For `.png` targets, captures BMP (`4`)
  into a sibling temp file and converts it to a real PNG without mutating the
  user's active camera viewpoint.

  Args:
    active_viewer: Live CATIA `ActiveViewer` COM object.
    capture_fn: Bound `CaptureToFile` callable on `active_viewer`.
    eff_cap_path: Destination image path.
  """
  update_fn = _safe_com_getattr(active_viewer, "Update")
  if callable(update_fn):
    try:
      update_fn()
    except Exception:  # pylint: disable=broad-exception-caught
      pass
  dest_p = pathlib.Path(eff_cap_path)
  dest_p.parent.mkdir(parents=True, exist_ok=True)
  suffix = dest_p.suffix.lower()
  if suffix in (".jpg", ".jpeg"):
    capture_fn(_CAT_CAPTURE_FORMAT_JPEG, eff_cap_path)
    return
  if suffix == ".bmp":
    capture_fn(_CAT_CAPTURE_FORMAT_BMP, eff_cap_path)
    return
  if suffix in (".tif", ".tiff"):
    capture_fn(_CAT_CAPTURE_FORMAT_TIFF, eff_cap_path)
    return
  if suffix == ".png":
    tmp_bmp = dest_p.with_name(f".{dest_p.stem}_{int(time.time() * 1000)}.bmp")
    try:
      capture_fn(_CAT_CAPTURE_FORMAT_BMP, str(tmp_bmp))
      if not tmp_bmp.is_file():
        raise RuntimeError(
            f"CATIA CaptureToFile did not produce temporary BMP at {tmp_bmp}."
        )
      bmp_bytes = tmp_bmp.read_bytes()
      png_bytes = _bmp_bytes_to_png_bytes(bmp_bytes)
      dest_p.write_bytes(png_bytes)
      return
    finally:
      if tmp_bmp.is_file():
        try:
          tmp_bmp.unlink()
        except OSError:
          pass
  capture_fn(_CAT_CAPTURE_FORMAT_BMP, eff_cap_path)


class _PyWin32MissingError(RuntimeError):
  """Raised when `win32com.client` (`pywin32`) is missing on Windows."""

  def __init__(self) -> None:
    self.payload: dict[str, Any] = {
        "status": "needs_setup",
        "ok": False,
        "needs_setup": True,
        "error_code": "needs_pywin32",
        "next_action": (
            'gemcad_setup(adapter="catia", auto_install_py_deps=True)'
        ),
        "error": (
            "`pywin32` (`win32com.client`) is required for CATIA V5 /"
            " 3DEXPERIENCE COM automation on Windows."
        ),
        "remediation": (
            'Run `gemcad_setup(adapter="catia", auto_install_py_deps=True)` to'
            " install `pywin32` and `Pillow` automatically, or install them"
            " into the Windows Python environment (`python -m pip install"
            " pywin32 Pillow`) and restart the GemCAD worker."
        ),
    }
    super().__init__(self.payload["error"])


class _CatiaWorkerState:
  """Holds STA COM references and non-destructive live-session protection."""

  def __init__(self) -> None:
    self.catia_app = None
    self.mode = "idle"
    self.runtime_flavor = ""
    self.protect_user_session = False
    self.user_owned_pids: set[int] = set()
    self.active_document_path = ""
    self.active_document_name = ""
    self.working_copy_dir = ""
    self.jobs_completed = 0
    self.busy_executing = False
    self.last_error = ""

  def _get_live_or_dispatch(
      self, *, allow_launch: bool = False
  ) -> tuple[Any, str]:
    """Attaches to an active CATIA COM instance or optionally dispatches one."""
    try:
      import win32com.client  # pylint: disable=g-import-not-at-top
    except (ImportError, OSError) as exc:
      exc_low = str(exc).lower()
      if any(
          tok in exc_low
          for tok in (
              "application control policy",
              "_win32sysloader",
              "blocked this file",
              "0x800711c7",
          )
      ):
        raise RuntimeError(
            "windows_wdac_blocked: Windows Application Control (WDAC / endpoint_policy"
            f" LOCKDOWN) blocked loading pywin32 native DLLs: {exc}. Check"
            " `endpoint_ctl status` and request Minimal Protection (`MONITOR`)"
            " via docs.local"
        ) from exc
      if isinstance(exc, ModuleNotFoundError):
        raise _PyWin32MissingError() from exc
      raise

    try:
      app = win32com.client.GetActiveObject("CATIA.Application")
      return app, "attached_live"
    except Exception as active_exc:  # pylint: disable=broad-exception-caught
      if not allow_launch:
        raise RuntimeError(
            f"No active CATIA.Application COM server found: {active_exc}"
        ) from active_exc
      preflight = _check_catia_license_preflight(has_live_session=False)
      if not preflight.get("ok", True):
        raise _LicenseUnreachableError(preflight) from active_exc
      app = win32com.client.Dispatch("CATIA.Application")
      return app, "launched_com"

  def connect(
      self,
      *,
      mode: str = "attach_live",
      project_path: str = "",
      allow_launch: bool = False,
  ) -> dict[str, Any]:
    """Attaches, detaches, or opens a CATIA project in working-copy or live mode."""
    eff_mode = (mode or "attach_live").strip().lower()
    if eff_mode == "detach":
      self.catia_app = None
      self.mode = "idle"
      self.protect_user_session = False
      self.active_document_path = ""
      self.active_document_name = ""
      return {
          "status": "ok",
          "mode": "detached",
          "user_processes_untouched": True,
      }

    running = _list_running_catia_processes()
    self.user_owned_pids = {int(p["pid"]) for p in running}
    install = _discover_catia_installations()
    if not install["com_registered"] and not running:
      return {
          "status": "catia_com_not_registered",
          "ok": False,
          "error": (
              "CATIA.Application COM ProgID is not registered and no CNEXT.exe"
              " or 3DEXPERIENCE.exe process is running."
          ),
          "remediation": (
              "Register CATIA COM as Administrator via `CNEXT.exe /regserver`"
              " (or `3DEXPERIENCE.exe /regserver`), or start CATIA first."
          ),
          "install": install,
      }

    target_open_path = (project_path or "").strip()
    is_pure_3dx_env = (
        bool(install.get("catia_3dx_installed"))
        and not bool(install.get("catia_v5_installed"))
    ) or (
        bool(running)
        and all(p.get("flavor") == "3dexperience" for p in running)
        and not bool(install.get("catia_v5_installed"))
    )
    if (
        eff_mode in ("working_copy", "in_place")
        and target_open_path
        and is_pure_3dx_env
    ):
      return {
          "status": "error",
          "ok": False,
          "error_code": "catia_3dx_local_open_unsupported",
          "runtime_flavor": "3dexperience",
          "running_processes": running,
          "install": install,
          "error": (
              "Local file open (`Documents.Open`) is not supported on CATIA"
              " 3DEXPERIENCE V6/ENOVIA installations (no CATIA V5 detected)."
              " Open the object inside 3DEXPERIENCE or via `PLMOpenService`,"
              " then attach with `mode='attach_live'`."
          ),
      }

    if running:
      pre_dialogs = _enumerate_blocking_catia_dialogs(self.user_owned_pids)
      if pre_dialogs:
        return {
            "status": "session_busy",
            "ok": True,
            "busy": True,
            "attached": False,
            "busy_reason": "modal_dialog_open",
            "wait_for_user": True,
            "recommended_poll_after_s": None,
            "pre_connect_aborted": True,
            "error_code": "catia_worker_busy_modal_blocked",
            "blocking_dialogs": pre_dialogs,
            "running_processes": running,
            "user_processes_untouched": True,
            "stop_retrying_ask_user": True,
            "error": (
                f"CATIA {eff_mode} aborted before COM bind because a blocking"
                " CATIA / 3DEXPERIENCE modal dialog is open."
            ),
            "remediation": (
                "Ask the engineer to dismiss the open CATIA / 3DEXPERIENCE"
                f" dialog before retrying {eff_mode}."
            ),
        }
      ui_resp = _probe_catia_win32_window_responsive(self.user_owned_pids)
      if isinstance(ui_resp, bool) and not ui_resp:
        return {
            "status": "session_busy",
            "ok": True,
            "busy": True,
            "attached": False,
            "busy_reason": "ui_thread_busy",
            "wait_for_user": False,
            "recommended_poll_after_s": 10,
            "pre_connect_aborted": True,
            "ui_responsive": False,
            "error_code": "catia_worker_busy_modal_blocked",
            "blocking_dialogs": [],
            "running_processes": running,
            "user_processes_untouched": True,
            "error": (
                "CATIA / 3DEXPERIENCE UI thread did not respond to a 250ms"
                " Win32 WM_NULL ping; skipped COM bind while CATIA completes"
                " its current operation."
            ),
            "remediation": (
                "Wait a few seconds for the active CATIA operation to finish"
                " and poll again."
            ),
        }

    try:
      app, bind_kind = self._get_live_or_dispatch(
          allow_launch=allow_launch and eff_mode != "attach_live"
      )
    except (_LicenseUnreachableError, _PyWin32MissingError) as setup_exc:
      payload = dict(setup_exc.payload)
      payload.setdefault("running_processes", running)
      return payload
    except Exception as exc:  # pylint: disable=broad-exception-caught
      return {
          "status": "error",
          "ok": False,
          "error": str(exc),
          "running_processes": running,
      }

    self.catia_app = app
    self.mode = eff_mode
    self.runtime_flavor = _detect_runtime_flavor(app, running)
    self.protect_user_session = eff_mode == "attach_live" or bool(
        self.user_owned_pids
    )

    copied_files = []
    if target_open_path and os.path.exists(target_open_path):
      is_readonly = not os.access(target_open_path, os.W_OK)
      low_p = target_open_path.lower().replace("\\", "/")
      if is_readonly or "/enovia/" in low_p or "/3dexperience/" in low_p:
        if eff_mode == "in_place":
          return {
              "status": "blocked_read_only",
              "ok": False,
              "error": (
                  "Refusing in_place edit on read-only or PLM-managed CATIA"
                  f" file: {target_open_path}. Use mode='working_copy'."
              ),
          }
        eff_mode = "working_copy"
        self.mode = eff_mode
      if eff_mode == "working_copy":
        sandbox_root = tempfile.mkdtemp(prefix="gemcad_catia_wc_")
        self.working_copy_dir = sandbox_root
        src_p = pathlib.Path(target_open_path)
        if src_p.is_file():
          dst_p = pathlib.Path(sandbox_root) / src_p.name
          shutil.copy2(src_p, dst_p)
          os.chmod(dst_p, 0o644)
          copied_files.append(str(dst_p))
          if src_p.suffix.lower() == ".catproduct":
            for sib in src_p.parent.iterdir():
              if (
                  sib.is_file()
                  and sib != src_p
                  and sib.suffix.lower() in CATIA_EXTENSIONS
              ):
                sib_dst = pathlib.Path(sandbox_root) / sib.name
                shutil.copy2(sib, sib_dst)
                os.chmod(sib_dst, 0o644)
                copied_files.append(str(sib_dst))
          target_open_path = str(dst_p)
      docs_col = _safe_com_getattr(app, "Documents")
      open_fn = _safe_com_getattr(docs_col, "Open")
      if not callable(open_fn):
        return {
            "status": "error",
            "ok": False,
            "error_code": (
                "catia_3dx_local_open_unsupported"
                if self.runtime_flavor == "3dexperience"
                else "catia_documents_open_unavailable"
            ),
            "runtime_flavor": self.runtime_flavor,
            "copied_files": copied_files,
            "error": (
                "Active CATIA runtime does not expose V5 `Documents.Open`"
                " (expected on 3DEXPERIENCE V6/ENOVIA; open objects via"
                " `PLMOpenService` or attach to the open ActiveEditor with"
                " `mode='attach_live'`)."
            ),
        }
      prev_alerts = None
      try:
        prev_alerts = getattr(app, "DisplayFileAlerts", None)
        app.DisplayFileAlerts = False
      except Exception:  # pylint: disable=broad-exception-caught
        prev_alerts = None
      try:
        doc = open_fn(target_open_path)
      finally:
        if prev_alerts is not None:
          try:
            app.DisplayFileAlerts = prev_alerts
          except Exception:  # pylint: disable=broad-exception-caught
            pass
      self.active_document_name = str(getattr(doc, "Name", ""))
      self.active_document_path = str(
          getattr(doc, "FullName", target_open_path)
      )
    else:
      doc, editor, is_3dx = _resolve_active_doc_or_editor(app)
      if is_3dx and not self.runtime_flavor:
        self.runtime_flavor = "3dexperience"
      self.active_document_name = _safe_com_str(doc, "Name") or _safe_com_str(
          editor, "Name"
      )
      self.active_document_path = _safe_com_str(doc, "FullName")

    return {
        "status": "ok",
        "mode": self.mode,
        "runtime_flavor": self.runtime_flavor,
        "bind_kind": bind_kind,
        "protect_user_session": self.protect_user_session,
        "active_document_name": self.active_document_name,
        "active_document_path": self.active_document_path,
        "copied_files": copied_files,
        "running_processes": running,
    }


class _CatiaStaExecutor(daemon_http_core.ComStaExecutor):
  """Serializes all COM work onto one Windows STA thread with modal detection."""

  def __init__(self) -> None:
    super().__init__(
        _CatiaWorkerState(),
        thread_name="catia-sta-com",
        pass_state_to_fn=True,
        poll_queue_stop=True,
        error_code_prefix="catia",
        suite_label="CATIA",
        stop_retrying_ask_user=True,
    )

  def _enumerate_blocking_dialogs(self) -> list[dict[str, Any]]:
    return _enumerate_blocking_catia_dialogs(self.state.user_owned_pids)

  def _is_progress_dialog(self, title: str) -> bool:
    return _is_catia_progress_dialog(title)

  def _resolve_stall_timeouts(
      self,
      modal_stall_timeout_s: float | None,
      pre_existing_modal_stall_s: float | None,
  ) -> tuple[float | None, float | None]:
    return (
        _resolve_catia_optional_stall_s(
            modal_stall_timeout_s,
            "GEMCAD_CATIA_MODAL_STALL_TIMEOUT_S",
            DEFAULT_CATIA_MODAL_STALL_TIMEOUT_S,
            minimum_s=2.0,
        ),
        _resolve_catia_optional_stall_s(
            pre_existing_modal_stall_s,
            "GEMCAD_CATIA_PRE_EXISTING_MODAL_STALL_S",
            DEFAULT_CATIA_PRE_EXISTING_MODAL_STALL_S,
            minimum_s=2.0,
        ),
    )

  def build_busy_payload(self, action_name: str = "rpc") -> dict[str, Any]:
    """Builds a structured non-error session_busy payload when STA is busy."""
    payload = super().build_busy_payload(action_name=action_name)
    payload["error_code"] = "catia_worker_busy_modal_blocked"
    payload["error"] = (
        f"CATIA COM call ({action_name}) blocked: previous COM call"
        f" ({payload['previous_busy_action']}) is still executing after"
        f" {payload['sta_busy_seconds']:.1f}s (user CATIA process was NOT"
        " killed)."
    )
    payload["remediation"] = (
        "Stop issuing overlapping CATIA COM retries while the previous"
        " COM call is still busy; inspect `blocking_dialogs` or ask"
        " the engineer to clear any open CATIA / 3DEXPERIENCE dialog."
    )
    if action_name == "attach_or_open":
      payload["attached"] = False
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
          f"Pre-existing CATIA modal dialog ({titles}) blocked COM STA"
          f" for >={stall_limit_s:.1f}s during `{action_name}`;"
          " preserved user dialog without dismissing."
      )
      payload["remediation"] = (
          "Dismiss or resolve the pre-existing dialog in CATIA /"
          " 3DEXPERIENCE and retry."
      )
    else:
      payload["error"] = (
          f"CATIA modal dialog ({titles}) persisted for"
          f" >={stall_limit_s:.1f}s during `{action_name}`; aborted wait"
          " fast without killing user CATIA process."
      )
      payload["remediation"] = (
          "Dismiss or resolve the open dialog in CATIA / 3DEXPERIENCE"
          " and retry; user session was preserved untouched."
      )
    return payload

  def _build_timeout_payload(
      self, *, action_name: str, eff_timeout: float
  ) -> dict[str, Any]:
    del action_name
    return {
        "status": "timeout",
        "ok": False,
        "error": (
            f"CATIA COM call timed out after {eff_timeout:.1f}s (user CATIA"
            " process was NOT killed)."
        ),
        "sta_busy": self.is_busy(),
        "sta_busy_seconds": self.busy_seconds(),
        "blocking_dialogs": self._enumerate_blocking_dialogs(),
        "user_processes_untouched": True,
    }

  def stop(self) -> None:
    self.state.catia_app = None
    super().stop()


_STA = _CatiaStaExecutor()


def _dispatch_rpc(body: dict[str, Any]) -> dict[str, Any]:
  """Routes an incoming `/rpc` JSON payload to the matching CATIA handler."""
  action = str(body.get("action") or "").strip().lower()
  timeout_s = _resolve_bounded_timeout(body.get("timeout_s"))

  if action == "session_info":
    running = _list_running_catia_processes()
    install = _discover_catia_installations()
    return {
        "status": "ok",
        "daemon_version": DAEMON_VERSION,
        "worker_id": WORKER_ID,
        "port": LISTEN_PORT,
        "client_user": ACTIVE_CLIENT_USER,
        "mode": _STA.state.mode,
        "runtime_flavor": (
            _STA.state.runtime_flavor or _detect_runtime_flavor(None, running)
        ),
        "protect_user_session": _STA.state.protect_user_session,
        "active_document_name": _STA.state.active_document_name,
        "active_document_path": _STA.state.active_document_path,
        "running_processes": running,
        "install": install,
    }

  if action == "entitlement_audit":
    return {
        "status": "ok",
        "daemon_version": DAEMON_VERSION,
        "install": _discover_catia_installations(),
        "licenses": _probe_catia_licenses(),
        "running_processes": _list_running_catia_processes(),
    }

  if action == "list_sessions_and_projects":
    project_dir = str(body.get("project_dir") or "").strip()
    files = []
    if project_dir and os.path.isdir(project_dir):
      try:
        for idx, entry in enumerate(sorted(os.listdir(project_dir))):
          if idx >= 150:
            break
          full_p = os.path.join(project_dir, entry)
          if (
              os.path.isfile(full_p)
              and pathlib.Path(entry).suffix.lower() in CATIA_EXTENSIONS
          ):
            files.append({
                "name": entry,
                "path": full_p,
                "size_bytes": os.path.getsize(full_p),
            })
      except OSError:
        pass
    running_ls = _list_running_catia_processes()
    pids_ls = {int(p["pid"]) for p in running_ls if int(p.get("pid") or 0) > 0}
    dialogs_ls = _enumerate_blocking_catia_dialogs(pids_ls or None)
    ui_resp_ls = (
        _probe_catia_win32_window_responsive(pids_ls) if pids_ls else None
    )
    sta_busy_ls = _STA.is_busy()
    ui_unresp_ls = isinstance(ui_resp_ls, bool) and not ui_resp_ls
    live_catia_busy = bool(sta_busy_ls or dialogs_ls or ui_unresp_ls)
    return {
        "status": "ok",
        "daemon_version": DAEMON_VERSION,
        "install": _discover_catia_installations(),
        "running_processes": running_ls,
        "blocking_dialogs": dialogs_ls,
        "sta_busy": sta_busy_ls,
        "sta_busy_seconds": _STA.busy_seconds(),
        "ui_responsive": ui_resp_ls,
        "live_catia_busy": live_catia_busy,
        "live_catia_ready_for_attach": bool(running_ls and not live_catia_busy),
        "project_files": files,
        "active_document_name": _STA.state.active_document_name,
        "active_document_path": _STA.state.active_document_path,
    }

  if action == "attach_or_open":
    if _STA.is_busy():
      return _STA.build_busy_payload(action_name="attach_or_open")
    return _STA.call(
        lambda st: st.connect(
            mode=str(body.get("mode") or "attach_live"),
            project_path=str(body.get("project_path") or ""),
            allow_launch=bool(body.get("allow_launch", False)),
        ),
        timeout_s=timeout_s,
        action_name="attach_or_open",
    )

  if action == "execute_automation":
    code_str = str(body.get("code") or "")
    language = str(body.get("language") or "python").strip().lower()
    restore_state = bool(body.get("restore_state", True))

    def _run_auto(st: _CatiaWorkerState) -> dict[str, Any]:
      if st.catia_app is None:
        conn_res = st.connect(mode="attach_live", allow_launch=False)
        if conn_res.get("status") != "ok":
          return conn_res
      if st.protect_user_session:
        low_c = code_str.lower()
        for tok in _DESTRUCTIVE_LIVE_TOKENS:
          if tok in low_c:
            return {
                "status": "blocked_user_session_guard",
                "ok": False,
                "error": (
                    f"Blocked destructive token {tok!r} while attached to"
                    " user-owned CATIA session."
                ),
            }
      app = st.catia_app
      prev_alerts = None
      try:
        prev_alerts = getattr(app, "DisplayFileAlerts", None)
        app.DisplayFileAlerts = False
      except Exception:  # pylint: disable=broad-exception-caught
        prev_alerts = None
      prev_doc, prev_editor, _ = _resolve_active_doc_or_editor(app)
      try:
        if language == "catscript":
          tmp_dir = tempfile.mkdtemp(prefix="gemcad_catscript_")
          scr_name = "gemcad_run.CATScript"
          with open(
              os.path.join(tmp_dir, scr_name), "w", encoding="utf-8"
          ) as wf:
            wf.write(code_str)
          ret = app.SystemService.ExecuteScript(
              tmp_dir, 1, scr_name, "CATMain", ()
          )
          return {
              "status": "ok",
              "language": "catscript",
              "result": _sanitize_for_json_on_sta(ret),
          }
        ns = {
            "catia": app,
            "active_doc": prev_doc,
            "active_editor": prev_editor,
            "runtime_flavor": st.runtime_flavor or _detect_runtime_flavor(app),
            "export_dir": str(_catia_temp_export_root()),
            "result": {},
        }
        exec(compile(code_str, "<catia_exec>", "exec"), ns, ns)  # pylint: disable=exec-used
        return {
            "status": "ok",
            "language": "python",
            "runtime_flavor": ns["runtime_flavor"],
            "result": _sanitize_for_json_on_sta(ns.get("result")),
        }
      finally:
        if restore_state:
          if prev_alerts is not None:
            try:
              app.DisplayFileAlerts = prev_alerts
            except Exception:  # pylint: disable=broad-exception-caught
              pass
          if prev_doc is not None and callable(
              getattr(prev_doc, "Activate", None)
          ):
            try:
              prev_doc.Activate()
            except Exception:  # pylint: disable=broad-exception-caught
              pass

    return _STA.call(
        _run_auto, timeout_s=timeout_s, action_name="execute_automation"
    )

  if action == "inspect_and_export":
    export_format = str(body.get("export_format") or "").strip().lower()
    export_path = str(body.get("export_path") or "").strip()
    stage_in_temp_export = bool(body.get("stage_in_temp_export", False))
    capture_image_path = str(body.get("capture_image_path") or "").strip()
    capture_temp_image = bool(body.get("capture_temp_image", False))

    def _run_inspect(st: _CatiaWorkerState) -> dict[str, Any]:
      if st.catia_app is None:
        conn_res = st.connect(mode="attach_live", allow_launch=False)
        if conn_res.get("status") != "ok":
          return conn_res
      app = st.catia_app
      prev_alerts = None
      try:
        prev_alerts = getattr(app, "DisplayFileAlerts", None)
        app.DisplayFileAlerts = False
      except Exception:  # pylint: disable=broad-exception-caught
        prev_alerts = None
      try:
        doc, editor, is_3dx = _resolve_active_doc_or_editor(app)
        runtime_flavor = (
            "3dexperience"
            if is_3dx
            else (st.runtime_flavor or _detect_runtime_flavor(app))
        )
        if doc is None:
          return {
              "status": "error",
              "ok": False,
              "error_code": "catia_no_active_document",
              "error": (
                  "No active CATIA V5 document or 3DEXPERIENCE editor object"
                  " is open."
              ),
              "is_3dexperience": is_3dx,
              "runtime_flavor": runtime_flavor,
              "editor_name": _safe_com_str(editor, "Name"),
          }
        doc_name = _safe_com_str(doc, "Name") or _safe_com_str(editor, "Name")
        doc_path = _safe_com_str(doc, "FullName")
        components = []
        components_total_count = 0
        components_truncated = False
        bodies = []
        features = []
        parameters = []
        mass_props = {}
        bbox_mm = None
        warnings: list[str] = []

        is_product = doc_name.lower().endswith(".catproduct")
        part = None
        if not is_product:
          part = _resolve_3dx_part_from_occurrence(doc)

        child_collection = None
        if is_product:
          root_prod = _safe_com_getattr(doc, "Product")
          for cand in (
              _safe_com_getattr(root_prod, "Products"),
              _safe_com_getattr(doc, "Occurrences"),
              _safe_com_getattr(doc, "Instances"),
              _safe_com_getattr(doc, "Products"),
          ):
            if cand is not None and _safe_com_count(cand) is not None:
              child_collection = cand
              break
        elif part is None:
          for cand in (
              _safe_com_getattr(doc, "Occurrences"),
              _safe_com_getattr(doc, "Instances"),
              _safe_com_getattr(_safe_com_getattr(doc, "Product"), "Products"),
              _safe_com_getattr(doc, "Products"),
          ):
            if cand is not None and _safe_com_count(cand) is not None:
              child_collection = cand
              is_product = True
              break

        if is_product:
          doc_type = "assembly"
          total_children = _safe_com_count(child_collection)
          if total_children is not None:
            components_total_count = total_children
            components_truncated = total_children > _MAX_INSPECT_COMPONENTS
            for idx in range(
                1, min(total_children, _MAX_INSPECT_COMPONENTS) + 1
            ):
              try:
                child = child_collection.Item(idx)
              except Exception:  # pylint: disable=broad-exception-caught
                continue
              ref = _safe_com_getattr(child, "InstanceOccurrenceOf")
              if ref is None:
                ref = _safe_com_getattr(child, "Reference")
              native_id = (
                  _safe_com_str(child, "PartNumber")
                  or _safe_com_str(ref, "V_Name")
                  or _safe_com_str(ref, "Name")
              )
              components.append({
                  "comp_id": f"prod_{idx}",
                  "name": _safe_com_str(child, "Name", f"Product_{idx}"),
                  "native_id": native_id,
                  "part_path": "",
              })
        elif part is not None:
          doc_type = "part"
          bodies_col = _safe_com_getattr(part, "Bodies")
          bodies_count = _safe_com_count(bodies_col) or 0
          for idx in range(1, min(bodies_count, _MAX_INSPECT_BODIES) + 1):
            try:
              b = bodies_col.Item(idx)
            except Exception:  # pylint: disable=broad-exception-caught
              continue
            bodies.append({
                "body_id": f"body_{idx}",
                "name": _safe_com_str(b, "Name", f"Body_{idx}"),
                "is_solid": True,
            })
          params_col = _safe_com_getattr(part, "Parameters")
          params_count = _safe_com_count(params_col) or 0
          for idx in range(1, min(params_count, _MAX_INSPECT_PARAMETERS) + 1):
            try:
              prm = params_col.Item(idx)
              val_fn = _safe_com_getattr(prm, "ValueAsString")
              val_text = str(val_fn()) if callable(val_fn) else ""
            except Exception:  # pylint: disable=broad-exception-caught
              continue
            parameters.append({
                "name": _safe_com_str(prm, "Name", f"Param_{idx}"),
                "value_text": val_text,
            })
          main_body = _safe_com_getattr(part, "MainBody")
          shapes_col = _safe_com_getattr(main_body, "Shapes")
          shapes_count = _safe_com_count(shapes_col) or 0
          for idx in range(1, min(shapes_count, _MAX_INSPECT_FEATURES) + 1):
            try:
              shape_obj = shapes_col.Item(idx)
            except Exception:  # pylint: disable=broad-exception-caught
              continue
            feat_name = _safe_com_str(shape_obj, "Name", f"Feature_{idx}")
            features.append({
                "feat_id": f"feat_{idx}",
                "order_idx": idx - 1,
                "name": feat_name,
                "feat_type": feat_name.split(".", 1)[0],
            })
          try:
            mass_props = _extract_body_mass_properties(main_body, doc, editor)
          except Exception:  # pylint: disable=broad-exception-caught
            pass
        else:
          doc_type = "object"
          warnings.append(
              "Active CATIA/3DEXPERIENCE object did not expose V5 Part or"
              " Product/Occurrences collections; inspect custom PLM/3DX"
              " properties with catia_execute_automation using active_editor"
              " and active_doc."
          )

        exported = ""
        temp_export_filename = ""
        exported_sha256 = ""
        exported_size_bytes = 0
        if export_format and (export_path or stage_in_temp_export):
          fmt_map = {
              "step": "stp",
              "stp": "stp",
              "stl": "stl",
              "3dxml": "3dxml",
          }
          eff_export_path = export_path
          if not eff_export_path:
            catia_fmt = fmt_map.get(export_format, "")
            if (
                not catia_fmt
                or f".{catia_fmt}" not in _ALLOWED_TEMP_EXPORT_EXTS
            ):
              return {
                  "status": "error",
                  "ok": False,
                  "error_code": "disallowed_export_extension",
                  "error": (
                      f"Unsupported temp export format {export_format!r};"
                      f" expected one of {sorted(fmt_map)}."
                  ),
                  "doc_name": doc_name,
                  "doc_path": doc_path,
                  "is_3dexperience": is_3dx,
                  "runtime_flavor": runtime_flavor,
              }
            safe_stem = (
                re.sub(
                    r"[^A-Za-z0-9._-]+",
                    "_",
                    pathlib.Path(doc_name or "catia_export").stem,
                ).strip("_")
                or "catia_export"
            )
            temp_export_filename = (
                f"{safe_stem}_{int(time.time() * 1000)}.{catia_fmt}"
            )
            export_root = _catia_temp_export_root()
            try:
              target_exp = _ensure_within_dir(
                  export_root / temp_export_filename, export_root
              )
            except ValueError as exc:
              return {
                  "status": "error",
                  "ok": False,
                  "error_code": "invalid_export_filename",
                  "error": str(exc),
              }
            eff_export_path = str(target_exp)
          else:
            catia_fmt = fmt_map.get(export_format, export_format)
          export_fn = _safe_com_getattr(doc, "ExportData")
          if not callable(export_fn):
            return {
                "status": "error",
                "ok": False,
                "error_code": (
                    "catia_export_unsupported_3dx"
                    if is_3dx
                    else "catia_export_unsupported"
                ),
                "error": (
                    f"Active object {doc_name or '(unnamed)'!r} does not expose"
                    " COM ExportData (common on 3DEXPERIENCE ActiveEditor"
                    " objects; export via the 3DEXPERIENCE Export UI or a"
                    " 3DEXPERIENCE export service via"
                    " catia_execute_automation)."
                ),
                "doc_name": doc_name,
                "doc_path": doc_path,
                "is_3dexperience": is_3dx,
                "runtime_flavor": runtime_flavor,
            }
          if os.path.isfile(eff_export_path):
            try:
              os.remove(eff_export_path)
            except OSError:
              pass
          export_fn(eff_export_path, catia_fmt)
          exported = eff_export_path
          if os.path.isfile(eff_export_path):
            raw_exp = pathlib.Path(eff_export_path).read_bytes()
            exported_size_bytes = len(raw_exp)
            exported_sha256 = hashlib.sha256(raw_exp).hexdigest()

        captured = ""
        temp_capture_filename = ""
        if capture_image_path or capture_temp_image:
          eff_cap_path = capture_image_path
          if not eff_cap_path:
            temp_capture_filename = f"catia_view_{int(time.time() * 1000)}.png"
            eff_cap_path = str(
                _catia_temp_export_root() / temp_capture_filename
            )
          active_win = _safe_com_getattr(app, "ActiveWindow")
          active_viewer = _safe_com_getattr(active_win, "ActiveViewer")
          capture_fn = _safe_com_getattr(active_viewer, "CaptureToFile")
          if not callable(capture_fn):
            return {
                "status": "error",
                "ok": False,
                "error_code": "catia_capture_unavailable",
                "error": (
                    "Active CATIA window/viewer does not expose CaptureToFile."
                ),
                "doc_name": doc_name,
                "is_3dexperience": is_3dx,
                "runtime_flavor": runtime_flavor,
            }
          _capture_viewer_image(active_viewer, capture_fn, eff_cap_path)
          captured = eff_cap_path

        res: dict[str, Any] = {
            "status": "ok",
            "doc_name": doc_name,
            "doc_path": doc_path,
            "doc_type": doc_type,
            "is_3dexperience": is_3dx,
            "runtime_flavor": runtime_flavor,
            "units": "mm",
            "components": components,
            "bodies": bodies,
            "features": features,
            "parameters": parameters,
            "mass_properties": mass_props,
            "bounding_box_mm": bbox_mm,
            "exported_path": exported,
            "captured_image_path": captured,
        }
        if temp_export_filename:
          res["temp_export_filename"] = temp_export_filename
        if exported_sha256:
          res["exported_sha256"] = exported_sha256
          res["exported_size_bytes"] = exported_size_bytes
        if temp_capture_filename:
          res["temp_capture_filename"] = temp_capture_filename
        if components_truncated:
          res["components_total_count"] = components_total_count
          res["components_truncated"] = True
        if warnings:
          res["warnings"] = warnings
        return res
      finally:
        if prev_alerts is not None:
          try:
            app.DisplayFileAlerts = prev_alerts
          except Exception:  # pylint: disable=broad-exception-caught
            pass

    return _STA.call(
        _run_inspect, timeout_s=timeout_s, action_name="inspect_and_export"
    )

  if action == "fetch_temp_export":
    raw_name = str(body.get("filename") or "").strip()
    compress = bool(body.get("compress", True))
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
    if pathlib.Path(safe_leaf).suffix.lower() not in _ALLOWED_TEMP_EXPORT_EXTS:
      return {
          "status": "error",
          "ok": False,
          "error_code": "disallowed_export_extension",
          "error": f"Extension not allowed for temp export fetch: {safe_leaf}",
      }
    export_root = _catia_temp_export_root()
    try:
      target_p = _ensure_within_dir(export_root / safe_leaf, export_root)
    except ValueError as exc:
      return {
          "status": "error",
          "ok": False,
          "error_code": "invalid_export_filename",
          "error": str(exc),
      }
    if not target_p.is_file():
      return {
          "status": "error",
          "ok": False,
          "error_code": "export_file_not_found",
          "error": f"Temp export file not found: {safe_leaf}",
      }
    f_size = target_p.stat().st_size
    if f_size <= 0 or f_size > _MAX_TEMP_EXPORT_FETCH_BYTES:
      return {
          "status": "error",
          "ok": False,
          "error_code": "artifact_exceeds_chunked_export_limit",
          "error": (
              f"Temp export file size ({f_size} bytes) outside"
              f" 1..{_MAX_TEMP_EXPORT_FETCH_BYTES} byte limit."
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
      "error": f"Unknown CATIA action: {action!r}",
  }


class _Handler(daemon_http_core.SingleRpcDaemonHandler):
  """HTTP JSON RPC and health handler for the CATIA worker daemon."""

  _bind_all_hint = "--auth_token / GEMCAD_CATIA_DAEMON_TOKEN"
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
                "busy_executing": _STA.state.busy_executing,
            },
        )
        return
      running = _list_running_catia_processes()
      install = _discover_catia_installations()
      self._send_json(
          200,
          {
              "status": "ok",
              "daemon_version": DAEMON_VERSION,
              "worker_id": WORKER_ID,
              "port": LISTEN_PORT,
              "python_executable": sys.executable,
              "bridge_only": BRIDGE_ONLY,
              "busy_executing": _STA.state.busy_executing,
              "sta_busy": _STA.is_busy(),
              "sta_busy_seconds": _STA.busy_seconds(),
              "jobs_completed": _STA.state.jobs_completed,
              "mode": _STA.state.mode,
              "protect_user_session": _STA.state.protect_user_session,
              "installed": install["installed"],
              "catia_v5_installed": install["catia_v5_installed"],
              "catia_3dx_installed": install["catia_3dx_installed"],
              "com_registered": install["com_registered"],
              "catia_pid": int(running[0]["pid"]) if running else 0,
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
