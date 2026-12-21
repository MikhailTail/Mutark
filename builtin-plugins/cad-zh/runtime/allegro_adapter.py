"""Cadence Allegro X / OrCAD X (SPB 24.1) engineering adapter for GemCAD.

Dynamically wraps `tool_harness/allegro_stateful_tools.py` so interactive
Antigravity sessions (for Electrical Engineers, PCB Designers, and SWEs) and headless
XBox evaluations share the exact same 10 stateful Allegro SKILL / library / CLI
tools plus 3 hardware session, `.lck` lock-file, and `~/ee` Git repository
safety tools (`allegro_list_windows_sessions_and_boards`,
`allegro_attach_or_open_board`, `allegro_git_and_storage_status`) = 13
`allegro_*` MCP tools.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import dataclasses
import glob
import inspect
import json
import logging as std_logging
import os
import pathlib
import re
import shutil
import stat
import subprocess
from typing import Any
import urllib.error
import urllib.request

import adapter_transport
import corp_overlay
import registry
import windows_bootstrap

CLOUDTOP_PORTS: tuple[int, ...] = (18786, 18787, 18788, 18789)
REMOTE_BASE_PORT = 8786
CLOUDTOP_LOCK_DIR = adapter_transport.pool_lock_dir("allegro", "cloudtop")
XBOX_PORTS: tuple[int, ...] = (28786, 28787, 28788, 28789)
XBOX_LOCK_DIR = adapter_transport.pool_lock_dir("allegro", "xbox")
DEFAULT_IDLE_RELEASE_S = 600.0

_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_ALLEGRO_BOARD_EXTS: tuple[str, ...] = (".brd", ".mcm", ".sip", ".dra")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[/\\]")
_WIN_BOARD_PATH_IN_TITLE_RE = re.compile(
    r'([A-Za-z]:[\\/][^\r\n"*?<>|]+\.(?:brd|mcm|sip|dra))',
    re.IGNORECASE,
)
_EMPTY_ACTIVE_BRD_RE = re.compile(
    r"active\s+(?:\.brd|board)\s+file\s+not\s+found:\s*(?:''|\"\"|$)",
    re.IGNORECASE,
)
_UNQUALIFIED_ACTIVE_BRD_RE = re.compile(
    r"active\s+(?:\.brd|board)\s+file\s+not\s+found:\s*['\"]?([^'\"\r\n/\\]+)['\"]?",
    re.IGNORECASE,
)


def _is_qualified_allegro_board_path(path: str) -> bool:
  """Returns True when `path` includes a directory separator (not a bare filename)."""
  text = str(path or "").strip()
  return bool(text and ("\\" in text or "/" in text))


def _extract_board_path_from_title(title: str) -> str:
  """Extracts a Windows `.brd`/`.mcm`/`.sip`/`.dra` path from a window title."""
  match = _WIN_BOARD_PATH_IN_TITLE_RE.search(title or "")
  return match.group(1).strip() if match else ""


def _allegro_session_titles(proc: Mapping[str, Any]) -> list[str]:
  """Returns deduplicated visible window titles reported for an Allegro PID."""
  titles: list[str] = []
  for raw in (
      proc.get("MainWindowTitle"),
      *(proc.get("WindowTitles") or ()),
  ):
    text = str(raw or "").strip()
    if text and text not in titles:
      titles.append(text)
  return titles


_SKILL_ERROR_LINE_RE = re.compile(
    r"(?:\*Error\*|\bE-\s*\(|\bERROR\s*\(|undefined function|syntax error"
    r"|SKILL transaction rolled back)",
    re.IGNORECASE,
)
_JRL_LINE_PREFIX_RE = re.compile(r"^\\[a-z]\s+")
_BOILERPLATE_TAIL_RE = re.compile(
    r"^(?:exit|t|nil|skill\s+.*|\(\d+:\d+:\d+\)\s*exit)$",
    re.IGNORECASE,
)
_ERROR_RESULT_STATUSES = frozenset({
    "error",
    "failed",
    "lint_failed",
    "timeout",
    "unreachable",
})


_OPAQUE_LOAD_ERR_RE = re.compile(
    r'(?:\(\s*"load"\s+\d+\s+t\s+nil|\*Error\*\s+load:)',
    re.IGNORECASE,
)


def _is_opaque_skill_load_error(err_text: str) -> bool:
  """Returns True when `err_text` is blank, nil-errset, or an opaque load wrapper."""
  txt = (err_text or "").strip()
  if not txt or "errset.errset was nil" in txt:
    return True
  return bool(_OPAQUE_LOAD_ERR_RE.search(txt))


def _extract_allegro_error_message(
    result: Mapping[str, Any],
    tool_name: str = "",
) -> str:
  """Extracts a concise non-empty error summary from a failed Allegro result."""
  raw_err = str(result.get("error") or "").strip()
  is_opaque_err = _is_opaque_skill_load_error(raw_err)
  if raw_err and not is_opaque_err:
    return raw_err[:300]

  for key in (
      "step_export_warning",
      "parse_error",
      "warn",
      "message",
      "note",
      "reason",
  ):
    val = str(result.get(key) or "").strip()
    if val and not _is_opaque_skill_load_error(val):
      return val[:300]

  for nested_key in ("lint", "summary", "details"):
    nested = result.get(nested_key)
    if isinstance(nested, Mapping):
      nested_err = str(nested.get("error") or "").strip()
      if nested_err and not _is_opaque_skill_load_error(nested_err):
        return nested_err[:300]

  for tail_key in (
      "err_log_tail",
      "log_tail",
      "stdout_tail",
      "stderr_tail",
      "jrl_tail",
  ):
    blob = str(result.get(tail_key) or "")
    if not blob.strip():
      continue
    hits: list[str] = []
    for raw_ln in blob.splitlines():
      ln = _JRL_LINE_PREFIX_RE.sub("", raw_ln.strip())
      if (
          ln
          and _SKILL_ERROR_LINE_RE.search(ln)
          and not _OPAQUE_LOAD_ERR_RE.search(ln)
      ):
        if ln not in hits:
          hits.append(ln)
        if len(hits) >= 2:
          break
    if hits:
      return " | ".join(hits)[:300]

  for tail_key in (
      "err_log_tail",
      "stderr_tail",
      "log_tail",
      "stdout_tail",
      "jrl_tail",
  ):
    blob = str(result.get(tail_key) or "")
    lines = [
        _JRL_LINE_PREFIX_RE.sub("", ln.strip())
        for ln in blob.splitlines()
        if ln.strip()
    ]
    meaningful = [
        ln for ln in lines if ln and not _BOILERPLATE_TAIL_RE.match(ln)
    ]
    if meaningful:
      return meaningful[-1][:300]

  if raw_err:
    return raw_err[:300]

  label = tool_name.strip() or "allegro"
  err_code = str(result.get("error_code") or "").strip()
  exit_code = result.get("exit_code")
  if err_code:
    return f"{label}: {err_code}"
  if exit_code is not None:
    return f"{label}: Allegro execution failed (exit_code={exit_code})"
  status_val = str(result.get("status") or "error").strip() or "error"
  return f"{label}: status={status_val}"


def _is_windows_path(path: str) -> bool:
  """Returns True for Windows drive-letter (`C:\\...`, `C:/...`) or UNC paths."""
  raw = (path or "").strip()
  if not raw:
    return False
  return bool(_WINDOWS_DRIVE_RE.match(raw) or raw.startswith("\\\\"))


def _http_get_health(port: int, timeout_s: float = 1.5) -> dict[str, Any]:
  """Queries loopback worker `/health` without corporate HTTP proxy routing."""
  return adapter_transport.http_get_health(
      port,
      timeout_s=timeout_s,
      opener=_LOOPBACK_OPENER,
      auth_env_keys=(
          "GEMCAD_ALLEGRO_DAEMON_TOKEN",
          "GEMCAD_DAEMON_TOKEN",
          "GEMCAD_LOOPBACK_TOKEN",
      ),
  )


def _probe_ports_health_parallel(
    ports: Sequence[int], timeout_s: float = 1.2
) -> list[dict[str, Any]]:
  """Queries loopback worker `/health` across all `ports` concurrently."""
  return adapter_transport.probe_ports_health_parallel(
      ports,
      timeout_s=timeout_s,
      health_fn=lambda p, t: _http_get_health(p, timeout_s=t),
  )


def _ensure_ssh_port_forwards(
    cfg: windows_bootstrap.GemCadConfig,
    local_ports: Sequence[int],
    remote_base_port: int = REMOTE_BASE_PORT,
) -> dict[str, Any]:
  """Adds `-O forward` port mappings on an active GemCAD SSH ControlMaster."""
  return adapter_transport.ensure_ssh_port_forwards(
      cfg,
      local_ports,
      remote_base_port,
      timeout_s=2.0,
      fail_fast_on_socket_err=True,
      run_fn=subprocess.run,
  )


def discover_allegro_stateful_tools_path(
    explicit_path: str = "",
) -> pathlib.Path | None:
  """Locates `allegro_stateful_tools.py` across workspace, depot, and runtime."""
  return adapter_transport.discover_stateful_tools_path(
      "allegro_stateful_tools.py",
      env_var="GEMCAD_ALLEGRO_TOOLS_PATH",
      explicit_path=explicit_path,
      caller_file=__file__,
  )


def load_allegro_stateful_tools_module(
    explicit_path: str = "",
    force_reload: bool = False,
) -> tuple[Any, str]:
  """Loads `allegro_stateful_tools` via Google3 runfiles or standalone file."""
  return adapter_transport.load_stateful_tools_module(
      "allegro_stateful_tools",
      discover_fn=discover_allegro_stateful_tools_path,
      logger_name="gemcad.allegro",
      explicit_path=explicit_path,
      force_reload=force_reload,
  )


def _default_scratch_dir(conversation_id: str, backend: str) -> str:
  """Returns owner-only (`0700`) per-conversation Allegro scratch dir outside CitC."""
  return adapter_transport.default_scratch_dir(
      conversation_id, "allegro", backend
  )


def _probe_local_linux_cadence_cli() -> dict[str, Any]:
  """Probes local Linux Cadence Allegro/extracta CLI binaries without subprocesses."""
  if os.name == "nt":
    return {"available": False}
  if not corp_overlay.is_external_mode():
    corp_inv = corp_overlay.load_corp_module("corp_inventory")
    if corp_inv is not None and hasattr(corp_inv, "probe_local_linux_cadence"):
      return dict(corp_inv.probe_local_linux_cadence())

  home = pathlib.Path.home()

  def _first_file(candidates: list[str]) -> str:
    for cand in candidates:
      if not cand:
        continue
      try:
        if os.path.isfile(cand):
          return cand
      except OSError:
        continue
    return ""

  cdsroot = os.environ.get("CDSROOT", "").strip()
  cds_run = _first_file([
      str(home / ".local" / "bin" / "cds_run"),
      shutil.which("cds_run") or "",
  ])
  allegro_bin = _first_file([
      str(home / ".local" / "bin" / "allegro"),
      shutil.which("allegro") or "",
      os.path.join(cdsroot, "tools", "bin", "allegro") if cdsroot else "",
  ])
  extracta_bin = _first_file([
      str(home / ".local" / "bin" / "extracta"),
      shutil.which("extracta") or "",
      os.path.join(cdsroot, "tools", "bin", "extracta") if cdsroot else "",
  ])
  return {
      "available": bool(cds_run or allegro_bin or extracta_bin),
      "cds_run": cds_run,
      "allegro": allegro_bin,
      "extracta": extracta_bin,
      "cdsroot": cdsroot,
  }


def _inspect_local_board_locks_and_git(target_path: str) -> dict[str, Any]:
  """Inspects `.lck` lock files, read-only permissions, and `~/ee` Git status."""
  raw_target = (target_path or "").strip()
  if os.name != "nt" and _is_windows_path(raw_target):
    return {
        "probed_path": raw_target,
        "path_platform": "windows",
        "local_disk_skipped": True,
        "exists": False,
        "is_file": False,
        "is_dir": False,
        "read_only": False,
        "lock_files": [],
        "boards_discovered": [],
        "git": {"in_git_repo": False},
    }
  expanded = os.path.expanduser(raw_target) if raw_target else ""
  ee_default = os.path.expanduser("~/ee")
  probe_path = expanded or (ee_default if os.path.exists(ee_default) else "")

  report: dict[str, Any] = {
      "probed_path": probe_path,
      "path_platform": "windows" if os.name == "nt" else "linux",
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
    lcks: list[str] = []
    boards: list[str] = []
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
    report["lock_files"] = lcks[:25]
    report["boards_discovered"] = boards[:40]
    if len(boards) > 40:
      report["boards_discovered_total"] = len(boards)
      report["boards_truncated"] = True

  git_bin = shutil.which("git")
  if git_bin and scan_dir and os.path.isdir(scan_dir):
    top = None
    try:
      top = subprocess.run(
          [git_bin, "-C", scan_dir, "rev-parse", "--show-toplevel"],
          check=False,
          capture_output=True,
          text=True,
          timeout=4.0,
      )
    except (OSError, subprocess.SubprocessError) as err:
      std_logging.debug("git rev-parse --show-toplevel failed: %s", err)
    if top is not None and top.returncode == 0 and top.stdout.strip():
      repo_root = top.stdout.strip()
      is_ee = repo_root.endswith("/ee") or "/ee/" in f"{repo_root}/"
      branch_name = ""
      try:
        branch = subprocess.run(
            [git_bin, "-C", repo_root, "rev-parse", "--abbrev-ref", "HEAD"],
            check=False,
            capture_output=True,
            text=True,
            timeout=4.0,
        )
        if branch.returncode == 0:
          branch_name = branch.stdout.strip()
      except (OSError, subprocess.SubprocessError) as err:
        std_logging.debug("git rev-parse --abbrev-ref failed: %s", err)
      dirty_lines: list[str] = []
      status_timed_out = False
      status_error = False
      # Skip untracked file scans and optional index locks so large corporate EE
      # repos finish quickly without blocking or crashing board discovery.
      status_cmd = [
          git_bin,
          "--no-optional-locks",
          "-C",
          repo_root,
          "status",
          "--porcelain",
          "--untracked-files=no",
      ]
      try:
        status_p = subprocess.run(
            status_cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=4.0,
        )
        if status_p.returncode == 0:
          dirty_lines = [
              ln for ln in status_p.stdout.splitlines() if ln.strip()
          ]
        else:
          status_error = True
      except subprocess.TimeoutExpired as err:
        std_logging.debug("git status timed out: %s", err)
        status_timed_out = True
      except (OSError, subprocess.SubprocessError) as err:
        std_logging.debug("git status failed: %s", err)
        status_error = True
      git_info: dict[str, Any] = {
          "in_git_repo": True,
          "repo_root": repo_root,
          "is_ee_repo": is_ee,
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


class _GemCadAllegroSessionMixin:
  """Adds hardware/VCS session discovery, live attach, and `.lck` guards."""

  _project_mode: str = "working_copy"
  _attached_pid: int = 0
  _protect_user_session: bool = False
  _source_board_path: str = ""

  def _has_reachable_worker(self, timeout_s: float = 1.2) -> bool:
    """Fast parallel `/health` check to fail fast when the Windows bridge is down."""
    if int(getattr(self, "leased_port", 0) or 0) > 0:
      return True
    ports = getattr(self, "worker_ports", ())
    if not ports:
      return False
    return any(
        h.get("status") == "ok"
        for h in _probe_ports_health_parallel(ports, timeout_s=timeout_s)
    )

  def allegro_list_windows_sessions_and_boards(
      self,
      scan_directory: str = "",
      probe_flexnet: bool = False,
  ) -> dict[str, Any]:
    """Lists live Windows Cadence Allegro sessions and board files.

    Detects `allegro.exe`, `concepthdl.exe`, `nconcepthdl.exe`, and
    `capture.exe` sessions alongside `.brd`/`.mcm`/`.sip` files.

    Args:
      scan_directory: Optional Windows or Linux directory to scan for
        `.brd`/`.mcm`/`.sip` boards and `.lck` lock files.
      probe_flexnet: Whether to run FlexNet `lmstat` against configured license
        server endpoints.

    Returns:
      Dictionary with active Windows sessions, capabilities, and board/lock
      scan findings.
    """
    local_scan = _inspect_local_board_locks_and_git(scan_directory)
    win_host = str(getattr(self, "windows_host", "") or "").strip()
    is_local_win = bool(getattr(self, "is_local_windows", os.name == "nt"))
    remediation = windows_bootstrap.build_bridge_unreachable_remediation(
        "allegro", windows_host=win_host
    )
    worker_sessions: dict[str, Any] = {}
    if not self._has_reachable_worker(timeout_s=1.2):
      worker_sessions = {
          "status": "worker_unreachable",
          "note": (
              "Windows Allegro worker bridge is unreachable on ports "
              f"{list(getattr(self, 'worker_ports', ()))}. {remediation}"
          ),
          "sessions": [],
      }
    else:
      try:
        worker_sessions = self._rpc(  # type: ignore[attr-defined]
            "POST",
            "/rpc",
            {"action": "list_sessions", "probe_flexnet": bool(probe_flexnet)},
            timeout=30.0 if probe_flexnet else 12.0,
        )
      except Exception as exc:  # pylint: disable=broad-exception-caught
        worker_sessions = {
            "status": "worker_unreachable",
            "note": str(exc),
            "sessions": [],
        }

    bridge_reachable = worker_sessions.get("status") == "ok"
    remote_boards: list[dict[str, Any]] = []
    remote_total_count = 0
    if scan_directory and _is_windows_path(scan_directory) and bridge_reachable:
      try:
        dir_res = self._rpc(  # type: ignore[attr-defined]
            "POST",
            "/rpc",
            {"action": "storage_status", "path": scan_directory},
            timeout=6.0,
        )
        if dir_res.get("status") == "ok":
          all_entries = list(dir_res.get("boards_discovered") or []) + list(
              dir_res.get("lock_files") or []
          )
          remote_total_count = len(all_entries)
          for entry_path in all_entries[:40]:
            remote_boards.append({
                "name": os.path.basename(entry_path.replace("\\", "/")),
                "path": entry_path,
            })
        elif "Unknown Allegro daemon action" in str(dir_res.get("error") or ""):
          norm_dir = scan_directory.replace("\\", "/")
          skill_expr = f'getDirFiles("{norm_dir}")'
          fb_res = self._rpc(  # type: ignore[attr-defined]
              "POST",
              "/rpc",
              {
                  "action": "eval_skill",
                  "expression": skill_expr,
                  "mutating": False,
              },
              timeout=20.0,
          )
          raw_val = str(fb_res.get("value") or "")
          matched_entries = [
              tok
              for tok in re.findall(r'"([^"]+)"', raw_val)
              if tok.lower().endswith(_ALLEGRO_BOARD_EXTS)
              or tok.lower().endswith(".lck")
          ]
          remote_total_count = len(matched_entries)
          for tok in matched_entries[:40]:
            remote_boards.append({"name": tok})
      except Exception:  # pylint: disable=broad-exception-caught
        pass

    linux_cadence = _probe_local_linux_cadence_cli()
    resp: dict[str, Any] = {
        "status": "ok" if bridge_reachable else "worker_unreachable",
        "bridge_reachable": bridge_reachable,
        "project_mode": self._project_mode,
        "attached_pid": self._attached_pid,
        "protect_user_session": self._protect_user_session,
        "active_board_path": getattr(self, "_active_board", ""),
        "windows_sessions": worker_sessions.get("sessions", []),
        "capabilities": worker_sessions.get("capabilities", {}),
        "local_or_ee_scan": local_scan,
        "remote_directory_entries": remote_boards,
    }
    if linux_cadence.get("available"):
      resp["local_linux_cadence"] = linux_cadence
    if remote_total_count > len(remote_boards):
      resp["remote_directory_total_count"] = remote_total_count
      resp["remote_directory_truncated"] = True
      if scan_directory:
        resp["scan_directory"] = scan_directory
    if not bridge_reachable:
      resp["ok"] = False
      resp["note"] = worker_sessions.get("note", "")
      resp["error"] = resp["note"] or (
          f"Windows Allegro worker bridge is unreachable. {remediation}"
      )
      resp["remediation"] = remediation
      adapter_transport.annotate_unreachable_session_payload(
          resp,
          adapter_name="allegro",
          windows_host=win_host,
          is_local_windows=is_local_win,
          include_reconnect_when_paired=True,
      )
      if linux_cadence.get("available"):
        cli_parts = [
            f"{k}={linux_cadence[k]}"
            for k in ("cds_run", "allegro", "extracta", "cdsroot")
            if linux_cadence.get(k)
        ]
        linux_note = (
            "Local Linux Cadence SPB CLI detected ("
            + ", ".join(cli_parts)
            + ")."
        )
        resp["note"] = f"{resp.get('note', '')} {linux_note}".strip()
    return resp

  def allegro_attach_or_open_board(
      self,
      mode: str = "working_copy",
      windows_file_path: str = "",
      linux_file_path: str = "",
      width_mm: float = 60.0,
      height_mm: float = 40.0,
      inspect_on_open: bool = False,
      allow_library_write: bool = False,
      install_live_bridge: bool = False,
  ) -> dict[str, Any]:
    """Attaches live to an open Allegro session or opens a safe sandbox working copy while guarding `.lck` locks.

    Args:
      mode: `'working_copy'` (default safe sandbox clone), `'attach_live'`,
        `'in_place'`, or `'detach'`.
      windows_file_path: Optional `.brd`/`.mcm`/`.sip` path on the Windows host.
      linux_file_path: Optional `.brd`/`.mcm`/`.sip` path on Linux/macOS to
        stage onto Windows.
      width_mm: Board X width in `mm` when initializing a new board.
      height_mm: Board Y height in `mm` when initializing a new board.
      inspect_on_open: When False (default), staging an existing board file
        returns immediately without spawning a cold no-op Allegro batch boot.
      allow_library_write: Must be explicitly set True (after user confirmation)
        when using `mode='in_place'` on a file inside a protected
        central/released Cadence library root.
      install_live_bridge: When True, installs the opt-in GemCAD Live GUI SKILL
        bridge into `%HOME%/pcbenv/allegro.ilinit` so `attach_live` can dispatch
        SKILL directly into an open desktop Allegro window (<200ms, zero `.lck`
        collision, zero extra FlexNet seat).

    Returns:
      Dictionary with session attachment status, active board path, and
      optional live-bridge installation details.
    """
    eff_mode = mode.strip().lower() or "working_copy"
    if eff_mode not in ("working_copy", "attach_live", "in_place", "detach"):
      return {
          "status": "error",
          "error": (
              f"Unsupported mode {mode!r}. Expected 'working_copy', "
              "'attach_live', 'in_place', or 'detach'."
          ),
      }

    bridge_install_res: dict[str, Any] | None = None
    if install_live_bridge and eff_mode != "detach":
      try:
        bridge_install_res = self._rpc(  # type: ignore[attr-defined]
            "POST",
            "/rpc",
            {"action": "install_live_gui_bridge"},
            timeout=15.0,
        )
      except Exception as exc:  # pylint: disable=broad-exception-caught
        bridge_install_res = {
            "status": "error",
            "ok": False,
            "error": str(exc),
        }

    if eff_mode == "detach":
      prev_pid = int(self._attached_pid or 0)
      daemon_detached, _ = adapter_transport.best_effort_daemon_detach(
          self._rpc,  # type: ignore[attr-defined]
          {"prev_pid": prev_pid},
          suite_label="Allegro",
      )
      self._attached_pid = 0
      self._protect_user_session = False
      self._project_mode = "working_copy"
      return {
          "status": "ok",
          "mode": "detach",
          "detached_from_pid": prev_pid,
          "daemon_detached": daemon_detached,
      }

    if linux_file_path:
      exp_linux = os.path.expanduser(linux_file_path.strip())
      local_lcks = glob.glob(exp_linux + "*.lck")
      if local_lcks and eff_mode == "in_place":
        return {
            "status": "blocked_locked_board",
            "ok": False,
            "error_code": "blocked_locked_board",
            "error": (
                "Refusing in_place open: active Allegro .lck file(s) present: "
                f"{local_lcks}. Use mode='working_copy' instead."
            ),
            "lock_files": local_lcks,
            "remediation": (
                "Pass mode='working_copy' (default) to edit an isolated copy"
                " safely, or mode='attach_live' if the board is already open in"
                " desktop Allegro."
            ),
        }

    if eff_mode == "attach_live":
      sess_info = self._rpc(  # type: ignore[attr-defined]
          "POST",
          "/rpc",
          {"action": "list_sessions", "probe_flexnet": False},
          timeout=12.0,
      )
      live_procs = [
          p
          for p in sess_info.get("sessions") or []
          if str(p.get("ProcessName", "")).lower()
          in (
              "allegro",
              "apd",
              "allegro_free_viewer",
              "artoo",
              "concepthdl",
              "nconcepthdl",
              "capture",
          )
      ]
      explicit_target_proc = None
      if live_procs and windows_file_path and not linux_file_path:
        target_base = os.path.basename(
            windows_file_path.replace("\\", "/")
        ).lower()
        for proc_item in live_procs:
          if any(
              target_base in t.lower()
              for t in _allegro_session_titles(proc_item)
          ):
            explicit_target_proc = proc_item
            break
      if live_procs and (
          explicit_target_proc is not None
          or (not windows_file_path and not linux_file_path)
      ):
        picked = (
            explicit_target_proc
            if explicit_target_proc is not None
            else live_procs[0]
        )
        picked_titles = _allegro_session_titles(picked)
        win_title = picked_titles[0] if picked_titles else ""
        live_bridge = sess_info.get("live_gui_bridge")
        bridge_active = bool(
            isinstance(live_bridge, Mapping) and live_bridge.get("active")
        )
        bridge_installed = bool(
            isinstance(live_bridge, Mapping) and live_bridge.get("installed")
        )
        bridge_board = ""
        if bridge_active and isinstance(live_bridge, Mapping):
          matched = live_bridge.get("matched_session")
          if isinstance(matched, Mapping):
            bridge_board = str(matched.get("board_path") or "").strip()
        qual_bridge_board = (
            bridge_board
            if _is_qualified_allegro_board_path(bridge_board)
            else ""
        )
        explicit_qual_board = (
            windows_file_path.strip()
            if _is_qualified_allegro_board_path(windows_file_path)
            else ""
        )
        title_brd = ""
        for cand_t in picked_titles:
          title_brd = _extract_board_path_from_title(cand_t)
          if title_brd:
            break
        detected_brd = explicit_qual_board or title_brd or qual_bridge_board
        self._attached_pid = int(picked.get("Id") or 0)
        self._protect_user_session = True
        self._project_mode = "attach_live"
        if detected_brd:
          if (
              not self._source_board_path
              or not _is_qualified_allegro_board_path(self._source_board_path)
          ):
            self._source_board_path = detected_brd
          if not getattr(
              self, "_active_board", ""
          ) or not _is_qualified_allegro_board_path(
              getattr(self, "_active_board", "")
          ):
            self._active_board = detected_brd
        else:
          if getattr(
              self, "_source_board_path", ""
          ) and not _is_qualified_allegro_board_path(
              getattr(self, "_source_board_path", "")
          ):
            self._source_board_path = ""
          if getattr(
              self, "_active_board", ""
          ) and not _is_qualified_allegro_board_path(
              getattr(self, "_active_board", "")
          ):
            self._active_board = ""
        resp_attach: dict[str, Any] = {
            "status": "ok",
            "mode": "attach_live",
            "attached_pid": self._attached_pid,
            "window_title": win_title,
            "protect_user_session": True,
            "live_gui_bridge_active": bridge_active,
            "live_gui_bridge_installed": bridge_installed,
        }
        if detected_brd:
          resp_attach["detected_board_path"] = detected_brd
        else:
          resolve_fn = getattr(self, "_resolve_active_board_path", None)
          if callable(resolve_fn):
            cur_bound = resolve_fn()
          else:
            cur_bound = getattr(self, "_active_board", "") or getattr(
                self, "_source_board_path", ""
            )
          if not cur_bound:
            resp_attach["board_detection_hint"] = (
                "Attached to live Allegro process, but its window title did"
                " not expose a `.brd`/`.mcm`/`.sip` file path (for example, a"
                " report or dialog window may be focused). Pass"
                " `board_path='C:\\\\...\\\\board.brd'` to"
                " `allegro_execute_skill`, or call"
                " `allegro_new_or_open_board(windows_file_path=...)`."
            )
        if bridge_install_res is not None:
          resp_attach["live_gui_bridge_install"] = bridge_install_res
        elif not bridge_active:
          resp_attach["live_gui_bridge_hint"] = (
              "To dispatch SKILL directly into this live Allegro GUI (<200ms,"
              " zero .lck conflict, zero extra license), call"
              " allegro_attach_or_open_board(mode='attach_live',"
              " install_live_bridge=True)."
          )
        return resp_attach

    open_res = self.allegro_new_or_open_board(  # type: ignore[attr-defined]
        windows_file_path=windows_file_path,
        linux_file_path=os.path.expanduser(linux_file_path)
        if linux_file_path
        else "",
        mode=eff_mode,
        width_mm=width_mm,
        height_mm=height_mm,
        inspect_on_open=inspect_on_open,
        allow_library_write=allow_library_write,
    )
    if open_res.get("status") == "ok":
      self._project_mode = eff_mode
      self._protect_user_session = eff_mode == "attach_live"
      self._source_board_path = windows_file_path or linux_file_path
    if bridge_install_res is not None and isinstance(open_res, dict):
      open_res["live_gui_bridge_install"] = bridge_install_res
    return open_res

  def allegro_git_and_storage_status(
      self,
      windows_path: str = "",
  ) -> dict[str, Any]:
    """Checks Cadence Allegro `.lck` lock files, read-only flags, and Git repository status.

    Args:
      windows_path: Path to a `.brd`/`.mcm`/`.sip` file or project folder on
        Windows or Linux.

    Returns:
      Dictionary with lock-file, read-only attribute, and Git storage status.
    """
    is_win_path = _is_windows_path(windows_path)
    report = _inspect_local_board_locks_and_git(windows_path)
    if is_win_path and os.name != "nt":
      if not self._has_reachable_worker(timeout_s=1.2):
        win_host = str(getattr(self, "windows_host", "") or "").strip()
        remediation = windows_bootstrap.build_bridge_unreachable_remediation(
            "allegro", windows_host=win_host
        )
        report["status"] = "worker_unreachable"
        report["ok"] = False
        report["bridge_reachable"] = False
        report["needs_ssh_reconnect"] = True
        report["uplink_disconnected"] = True
        report["windows_reconnect_command"] = "gemcad-connect"
        report["exists"] = None
        report["has_active_lock"] = False
        report["recommended_open_mode"] = "working_copy"
        report["windows_remote_probe"] = {
            "probed": False,
            "note": (
                "Cannot inspect Windows path while the Allegro Windows bridge"
                " is unreachable."
            ),
        }
        report["remediation"] = remediation
        return report
      try:
        rem = self._rpc(  # type: ignore[attr-defined]
            "POST",
            "/rpc",
            {"action": "storage_status", "path": windows_path},
            timeout=8.0,
        )
        if rem.get("status") == "ok":
          for k in (
              "probed_path",
              "path_platform",
              "exists",
              "is_file",
              "is_dir",
              "read_only",
              "lock_files",
              "boards_discovered",
              "git",
          ):
            if k in rem:
              report[k] = rem[k]
          report["windows_remote_probe"] = {
              "probed": True,
              "method": "storage_status",
              "remote_lock_files": list(rem.get("lock_files") or []),
          }
        elif "Unknown Allegro daemon action" in str(rem.get("error") or ""):
          norm_p = windows_path.replace("\\", "/")
          norm_dir = os.path.dirname(norm_p) or norm_p
          skill_probe = (
              f'list(isFile("{norm_p}") isWritable("{norm_p}") '
              f'getDirFiles("{norm_dir}"))'
          )
          fb = self._rpc(  # type: ignore[attr-defined]
              "POST",
              "/rpc",
              {
                  "action": "eval_skill",
                  "expression": skill_probe,
                  "mutating": False,
              },
              timeout=20.0,
          )
          fb_status = str(fb.get("status") or "").strip().lower()
          if fb_status != "ok" or (
              isinstance(fb.get("ok"), bool) and not fb.get("ok")
          ):
            err_msg = str(
                fb.get("error") or "Remote eval_skill storage probe failed."
            ).strip()
            err_low = err_msg.lower()
            is_unreach = (
                fb.get("http_code") == 503
                or fb_status in ("worker_unreachable", "unreachable")
                or "uplink" in err_low
                or "unreachable" in err_low
            )
            report["status"] = "worker_unreachable" if is_unreach else "error"
            report["ok"] = False
            report["exists"] = None
            report["error"] = err_msg
            if is_unreach:
              report["bridge_reachable"] = False
            if fb.get("error_code"):
              report["error_code"] = fb["error_code"]
            if fb.get("http_code") is not None:
              report["http_code"] = fb["http_code"]
            report["has_active_lock"] = False
            report["recommended_open_mode"] = "working_copy"
            report["windows_remote_probe"] = {
                "probed": False,
                "method": "eval_skill_fallback",
                "note": err_msg,
            }
            report["remediation"] = str(
                fb.get("remediation")
                or "Verify Allegro Windows bridge connectivity or run gemcad_setup(adapter='allegro')."
            )
            return report
          raw_val = str(fb.get("value") or "")
          rem_lcks = [
              tok
              for tok in re.findall(r'"([^"]+)"', raw_val)
              if tok.lower().endswith(".lck")
          ]
          report["windows_remote_probe"] = {
              "probed": True,
              "method": "eval_skill_fallback",
              "raw_skill_value": raw_val[:600],
              "remote_lock_files": rem_lcks,
          }
        else:
          rem_status = str(rem.get("status") or "error").strip().lower()
          err_msg = str(
              rem.get("error") or "Remote storage_status failed"
          ).strip()
          err_low = err_msg.lower()
          is_unreach = (
              rem.get("http_code") == 503
              or rem_status in ("worker_unreachable", "unreachable")
              or "uplink" in err_low
              or "unreachable" in err_low
          )
          if is_unreach:
            report["status"] = "worker_unreachable"
          elif rem_status in ("needs_ssh_reconnect", "needs_ssh_auth"):
            report["status"] = rem_status
          else:
            report["status"] = "error"
          report["ok"] = False
          report["exists"] = None
          report["error"] = err_msg
          if is_unreach:
            report["bridge_reachable"] = False
          if rem.get("error_code"):
            report["error_code"] = rem["error_code"]
          if rem.get("http_code") is not None:
            report["http_code"] = rem["http_code"]
          report["has_active_lock"] = False
          report["recommended_open_mode"] = "working_copy"
          report["windows_remote_probe"] = {
              "probed": False,
              "method": "storage_status",
              "note": err_msg,
          }
          if rem.get("remediation"):
            report["remediation"] = str(rem["remediation"])
          elif is_unreach:
            report["remediation"] = (
                "Run gemcad_setup(adapter='allegro') or `gemcad-connect` on"
                " Windows."
            )
          else:
            report["remediation"] = (
                "Inspect Windows path permissions or worker daemon logs."
            )
          return report
      except Exception as exc:  # pylint: disable=broad-exception-caught
        report["status"] = "worker_unreachable"
        report["bridge_reachable"] = False
        report["exists"] = None
        report["has_active_lock"] = False
        report["recommended_open_mode"] = "working_copy"
        report["windows_remote_probe"] = {"probed": False, "note": str(exc)}
        report["remediation"] = (
            "Run gemcad_setup(adapter='allegro') or `gemcad-connect` on"
            " Windows."
        )
        return report

    has_locks = bool(
        report.get("lock_files")
        or (report.get("windows_remote_probe") or {}).get("remote_lock_files")
    )
    report["status"] = "ok"
    report["has_active_lock"] = has_locks
    report["recommended_open_mode"] = (
        "working_copy"
        if (has_locks or report.get("read_only"))
        else "working_copy_or_in_place"
    )
    return report

  def as_gemcad_tool_list(self) -> list[Callable[..., Any]]:
    """Returns all 13 bound `allegro_*` tool callables for MCP introspection."""
    return [
        self.allegro_session_info,  # type: ignore[attr-defined]
        self.allegro_entitlement_audit,  # type: ignore[attr-defined]
        self.allegro_new_or_open_board,  # type: ignore[attr-defined]
        self.allegro_inspect_board_and_stackup,  # type: ignore[attr-defined]
        self.allegro_query_drc_and_dfm,  # type: ignore[attr-defined]
        self.allegro_execute_skill,  # type: ignore[attr-defined]
        self.allegro_place_and_route_primitives,  # type: ignore[attr-defined]
        self.allegro_control_viewport_and_render,  # type: ignore[attr-defined]
        self.allegro_libraries,  # type: ignore[attr-defined]
        self.allegro_export_ecad_mcad_package,  # type: ignore[attr-defined]
        self.allegro_list_windows_sessions_and_boards,
        self.allegro_attach_or_open_board,
        self.allegro_git_and_storage_status,
    ]


@dataclasses.dataclass
class _ManagedAllegroSession(adapter_transport.ManagedPoolSession):
  """Tracks per-conversation Allegro session lease and idle state."""

  auto_bind_checked: bool = False


class AllegroAdapter(adapter_transport.WindowsPoolAdapterBase):
  """GemCAD `EngineeringAdapter` for Cadence Allegro X / OrCAD X (SPB 24.1)."""

  _SUITE_NAME = "allegro"
  _DISPLAY_NAME = "Cadence Allegro X / OrCAD X (SPB 24.1)"
  _BACKEND_ENV_VAR = "GEMCAD_ALLEGRO_BACKEND"
  _CLOUDTOP_PORTS = CLOUDTOP_PORTS
  _REMOTE_BASE_PORT = REMOTE_BASE_PORT
  _XBOX_PORTS = XBOX_PORTS
  _SESSION_CLASS_ATTR = "AllegroStatefulSession"
  _SESSION_MIXIN = _GemCadAllegroSessionMixin
  _DAEMON_PY_ATTR = "ALLEGRO_WINDOWS_WORKER_DAEMON_PY"
  _DAEMON_VERSION_ATTR = "ALLEGRO_DAEMON_VERSION"
  _MANAGED_SESSION_CLS = _ManagedAllegroSession
  _SETUP_DEPLOY_ALLOWS_LOCAL_WINDOWS = False

  def __init__(
      self,
      *,
      allegro_tools_path: str = "",
      config_path: str = "",
      cloudtop_ports: Sequence[int] | None = None,
      xbox_ports: Sequence[int] = XBOX_PORTS,
      default_backend: str = "",
      idle_release_s: float = DEFAULT_IDLE_RELEASE_S,
      scratch_root_override: str = "",
  ) -> None:
    """Initializes the Cadence Allegro X / OrCAD X adapter."""
    super().__init__(
        tools_path=allegro_tools_path,
        config_path=config_path,
        cloudtop_ports=cloudtop_ports,
        xbox_ports=xbox_ports,
        default_backend=default_backend,
        idle_release_s=idle_release_s,
        scratch_root_override=scratch_root_override,
    )

  @property
  def description(self) -> str:
    host_label = self._config.windows_host or "your Windows Cloudtop"
    return (
        "Stateful Cadence Allegro X / OrCAD X (SPB 24.1) PCB design, native "
        "axl* SKILL execution, DRC/DFM audit, .lck/~/ee Git safety, and "
        f"ISO-10303 STEP + ProSTEP IDX export on {host_label} or XBox."
    )

  def _load_tools_module(
      self, explicit_path: str = "", force_reload: bool = False
  ) -> tuple[Any, str]:
    return load_allegro_stateful_tools_module(
        explicit_path, force_reload=force_reload
    )

  def _lock_dir_for_backend(self, backend: str) -> str:
    return XBOX_LOCK_DIR if backend == "xbox" else CLOUDTOP_LOCK_DIR

  def _probe_single_port_health(
      self, port: int, timeout_s: float = 1.5
  ) -> dict[str, Any]:
    return _http_get_health(port, timeout_s=timeout_s)

  def _probe_ports_health(
      self, ports: Sequence[int], timeout_s: float = 1.2
  ) -> list[dict[str, Any]]:
    return _probe_ports_health_parallel(ports, timeout_s=timeout_s)

  def _ensure_port_forwards(
      self,
      cfg: windows_bootstrap.GemCadConfig,
      local_ports: Sequence[int],
  ) -> dict[str, Any]:
    return _ensure_ssh_port_forwards(cfg, local_ports, REMOTE_BASE_PORT)

  def _coerce_arguments(
      self,
      method: Callable[..., Any],
      raw_args: Mapping[str, Any],
  ) -> dict[str, Any]:
    normalized = dict(raw_args)
    sig = inspect.signature(method)
    if (
        "batch_cli_args_json" in normalized
        and "batch_cli_args" in sig.parameters
        and "batch_cli_args" not in normalized
    ):
      val = normalized["batch_cli_args_json"]
      normalized["batch_cli_args"] = (
          json.dumps(val) if isinstance(val, (dict, list)) else val
      )
    return registry.coerce_tool_arguments(
        method,
        normalized,
        parameter_aliases={
            "windows_file_path": ("board_path",),
            "board_path": ("windows_file_path",),
        },
    )

  def call_tool(
      self,
      conversation_id: str,
      tool_name: str,
      arguments: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Executes an `allegro_*` tool for `conversation_id`."""
    ownership_err = self._check_tool_ownership(tool_name)
    if ownership_err is not None:
      return ownership_err

    if tool_name == "allegro_execute_skill":
      eff_backend = self._effective_backend(conversation_id)
      preflight_fn = getattr(self._mod, "preflight_allegro_skill_call", None)
      if callable(preflight_fn):
        raw_cli_args = arguments.get("batch_cli_args")
        if raw_cli_args is None and "batch_cli_args_json" in arguments:
          raw_cli_args = arguments.get("batch_cli_args_json")
        pre_err = preflight_fn(
            skill_code=str(arguments.get("skill_code") or ""),
            batch_cli_tool=str(arguments.get("batch_cli_tool") or ""),
            batch_cli_args=raw_cli_args,
            auxiliary_files_json=arguments.get("auxiliary_files_json", ""),
            read_output_files_json=arguments.get("read_output_files_json", ""),
            extra_library_paths_json=arguments.get(
                "extra_library_paths_json", ""
            ),
            job_id=str(arguments.get("job_id") or ""),
            cancel_job_id=str(arguments.get("cancel_job_id") or ""),
        )
        if pre_err is not None:
          return self._tag_result_metadata(pre_err, eff_backend)
      preflight_res = self._finish_script_preflight(
          conversation_id=conversation_id,
          tool_name=tool_name,
          target_label="Cadence Allegro SKILL",
          arguments=arguments,
      )
      if preflight_res is not None:
        return preflight_res

    managed = self._get_or_create_session(conversation_id)
    needs_cloudtop_preflight = (
        managed.backend == "cloudtop"
        and self._explicit_cloudtop_ports is None
        and tool_name not in (
            "allegro_git_and_storage_status",
            "allegro_list_windows_sessions_and_boards",
        )
    )
    skip_reconnect = tool_name == "allegro_list_windows_sessions_and_boards"

    already_leased = int(getattr(managed.session, "leased_port", 0) or 0) > 0
    if (
        managed.backend == "cloudtop"
        and self._explicit_cloudtop_ports is None
        and tool_name in (
            "allegro_git_and_storage_status",
            "allegro_list_windows_sessions_and_boards",
        )
    ):
      managed.session.worker_ports = self.active_cloudtop_ports
    elif needs_cloudtop_preflight and not already_leased:
      preflight_err = self._ensure_cloudtop_worker_ready(
          managed, skip_reconnect_return=skip_reconnect
      )
      if preflight_err is not None:
        return preflight_err

    managed.last_used_monotonic = adapter_transport.unbiased_working_clock_s()
    managed.idle_auto_released = False

    # Auto-bind to an already-open desktop Allegro/Artoo session at most once
    # per session and only when no active board is open yet.
    auto_bind_windows: list[Any] | None = None
    active_board_now = str(
        getattr(managed.session, "_active_board", "") or ""
    ).strip()
    if (
        managed.backend == "cloudtop"
        and not managed.auto_bind_checked
        and not active_board_now
        and int(getattr(managed.session, "_attached_pid", 0) or 0) == 0
        and not getattr(managed.session, "_protect_user_session", False)
        and tool_name not in (
            "allegro_list_windows_sessions_and_boards",
            "allegro_attach_or_open_board",
            "allegro_new_or_open_board",
            "allegro_git_and_storage_status",
            "allegro_entitlement_audit",
            "allegro_session_info",
        )
    ):
      managed.auto_bind_checked = True
      try:
        probe = managed.session.allegro_list_windows_sessions_and_boards(
            probe_flexnet=False
        )
        wins = probe.get("windows_sessions") or []
        auto_bind_windows = list(wins) if isinstance(wins, list) else []
        if wins:
          managed.session.allegro_attach_or_open_board(mode="attach_live")
      except Exception:  # pylint: disable=broad-exception-caught
        pass

    method, kwargs = self._prepare_tool_invocation(
        managed, tool_name, arguments
    )

    def _is_recoverable_rpc_conn_error(exc: Exception) -> bool:
      if isinstance(exc, TimeoutError):
        return False
      if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 503
      if isinstance(exc, urllib.error.URLError):
        return not isinstance(exc.reason, TimeoutError)
      if isinstance(exc, (ConnectionError, OSError)):
        return True
      exc_low = str(exc).lower()
      return "uplink_client_disconnected" in exc_low or (
          "no reachable" in exc_low and "worker slots" in exc_low
      )

    try:
      result = method(**kwargs)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      if (
          already_leased
          and needs_cloudtop_preflight
          and _is_recoverable_rpc_conn_error(exc)
      ):
        managed.session.close()
        preflight_err = self._ensure_cloudtop_worker_ready(
            managed, skip_reconnect_return=skip_reconnect
        )
        if preflight_err is not None:
          return preflight_err
        try:
          result = method(**kwargs)
        except Exception as retry_exc:  # pylint: disable=broad-exception-caught
          return self._error_result(
              managed.backend,
              str(retry_exc).strip() or type(retry_exc).__name__,
          )
      else:
        return self._error_result(
            managed.backend, str(exc).strip() or type(exc).__name__
        )

    if (
        tool_name in (
            "allegro_attach_or_open_board",
            "allegro_new_or_open_board",
        )
        and isinstance(result, dict)
        and result.get("status") == "ok"
    ):
      managed.auto_bind_checked = True
    if isinstance(result, dict):
      status_low = str(result.get("status") or "").strip().lower()
      is_failed = status_low in _ERROR_RESULT_STATUSES or (
          isinstance(result.get("ok"), bool) and not result.get("ok")
      )
      cur_err_pre = str(result.get("error") or "").strip()
      is_unqualified_brd_err = bool(
          _UNQUALIFIED_ACTIVE_BRD_RE.search(cur_err_pre)
      )
      is_empty_brd_err = (
          is_failed
          and tool_name not in (
              "allegro_list_windows_sessions_and_boards",
              "allegro_attach_or_open_board",
              "allegro_new_or_open_board",
              "allegro_git_and_storage_status",
          )
          and (
              str(result.get("error_code") or "").strip() == "no_active_board"
              or bool(_EMPTY_ACTIVE_BRD_RE.search(cur_err_pre))
              or is_unqualified_brd_err
          )
      )
      if is_empty_brd_err:
        recovered_brd = ""
        recovery_source = ""
        prev_active = str(
            getattr(managed.session, "_active_board", "") or ""
        ).strip()
        prev_source = str(
            getattr(managed.session, "_source_board_path", "") or ""
        ).strip()
        if prev_active and not _is_qualified_allegro_board_path(prev_active):
          managed.session._active_board = ""  # pylint: disable=protected-access
          prev_active = ""
        if prev_source and not _is_qualified_allegro_board_path(prev_source):
          managed.session._source_board_path = ""  # pylint: disable=protected-access
          prev_source = ""
        if prev_active:
          recovered_brd = prev_active
          recovery_source = "session_active_board"
        elif prev_source:
          recovered_brd = prev_source
          recovery_source = "session_source_board"
        else:
          try:
            sess_windows = auto_bind_windows
            if sess_windows is None:
              probe_brd = (
                  managed.session.allegro_list_windows_sessions_and_boards(
                      probe_flexnet=False
                  )
              )
              sess_windows = probe_brd.get("windows_sessions") or []
            for sess_win in sess_windows:
              cand_brd = _extract_board_path_from_title(
                  str(sess_win.get("MainWindowTitle") or "")
              )
              if cand_brd:
                recovered_brd = cand_brd
                recovery_source = "live_allegro_window"
                break
          except Exception:  # pylint: disable=broad-exception-caught
            pass
        explicit_bp = str(kwargs.get("board_path") or "").strip()
        if recovered_brd and (
            not explicit_bp or not _is_qualified_allegro_board_path(explicit_bp)
        ):
          managed.session._active_board = recovered_brd  # pylint: disable=protected-access
          retry_kwargs = dict(kwargs)
          if "board_path" in inspect.signature(method).parameters:
            retry_kwargs["board_path"] = recovered_brd
          elif explicit_bp:
            retry_kwargs.pop("board_path", None)
          try:
            retry_res = method(**retry_kwargs)
            if isinstance(retry_res, dict):
              retry_res["board_auto_recovered"] = True
              retry_res["board_recovery_source"] = recovery_source
              retry_res.setdefault("active_board_path", recovered_brd)
              result = retry_res
          except Exception:  # pylint: disable=broad-exception-caught
            pass
        else:
          if _EMPTY_ACTIVE_BRD_RE.search(cur_err_pre) or is_unqualified_brd_err:
            result["error_code"] = "no_active_board"
          result.setdefault(
              "remediation",
              "No active Allegro board path is resolved. Pass a full Windows"
              " .brd/.mcm/.sip path via"
              " allegro_attach_or_open_board(windows_file_path='C:\\\\...\\\\board.brd',"
              " mode='attach_live') or allegro_new_or_open_board(...) first.",
          )

      status_low = str(result.get("status") or "").strip().lower()
      is_failed = status_low in _ERROR_RESULT_STATUSES or (
          isinstance(result.get("ok"), bool) and not result.get("ok")
      )
      if is_failed:
        cur_err = str(result.get("error") or "").strip()
        if not cur_err or _is_opaque_skill_load_error(cur_err):
          extracted = _extract_allegro_error_message(
              result, tool_name=tool_name
          )
          if extracted and extracted != cur_err:
            if cur_err:
              result.setdefault("opaque_load_error", cur_err)
            result["error"] = extracted
    return self._finalize_tool_result(managed, result)

  def _extra_setup_fields(self) -> dict[str, Any]:
    return {
        "windows_provisioner_script": self._PROVISIONER_SCRIPT,
        "license_servers": {
            "clh": self._mod.CLH_CADENCE_LIC_SERVERS,
            "dspa": self._mod.DSPA_CADENCE_LIC_SERVER,
            "unified_cds_lic_file": self._mod.UNIFIED_CDS_LIC_FILE,
        },
    }

  def _release_session_action(self, conversation_id: str) -> dict[str, Any]:
    managed = self._sessions.get(conversation_id)
    was_leased = bool(
        managed is not None
        and int(getattr(managed.session, "leased_port", 0) or 0) > 0
    )
    if managed is not None:
      # Short-circuit immediately when unleased so release never blocks on
      # remote probes/restarts; only unlock local fds when actually held.
      if was_leased or getattr(managed.session, "_lock_fd", None) is not None:
        try:
          managed.session.close()
        except Exception:  # pylint: disable=broad-exception-caught
          pass
      managed.session._active_board = ""  # pylint: disable=protected-access
      managed.session._attached_pid = 0  # pylint: disable=protected-access
      managed.session._protect_user_session = False  # pylint: disable=protected-access
      self._sessions.pop(conversation_id, None)
    return {
        "status": "ok",
        "action": "release",
        "adapter": self.name,
        "conversation_id": conversation_id,
        "was_leased": was_leased,
    }

  def _extra_pool_slot_fields(
      self, health: Mapping[str, Any]
  ) -> dict[str, Any]:
    return {
        "dehdl_installed": bool(health.get("dehdl_installed", False)),
        "capture_installed": bool(health.get("capture_installed", False)),
        "cdsroot": health.get("cdsroot", ""),
        "libraries_detected": (
            dict(health["libraries_detected"])
            if isinstance(health.get("libraries_detected"), Mapping)
            else {}
        ),
    }

  def _extra_lease_summary_fields(self, session: Any) -> dict[str, Any]:
    return {
        "project_mode": getattr(session, "_project_mode", "working_copy"),
        "attached_pid": getattr(session, "_attached_pid", 0),
        "protect_user_session": getattr(
            session, "_protect_user_session", False
        ),
        "active_board_path": getattr(session, "_active_board", ""),
    }

  def extract_model_snapshot(
      self,
      conversation_id: str,
      *,
      detail_level: str = "auto",
      component_filter: str = "",
      max_faces: int = 2000,
  ) -> dict[str, Any]:
    """Fast `extracta.exe` / cached board extractor for GemCAD's ECAD SQLite DB."""
    del detail_level, component_filter, max_faces
    managed = self._get_or_create_session(conversation_id)
    managed.last_used_monotonic = adapter_transport.unbiased_working_clock_s()
    with adapter_transport.session_in_flight(managed):
      return managed.session.allegro_inspect_board_and_stackup(
          force_refresh=False
      )
