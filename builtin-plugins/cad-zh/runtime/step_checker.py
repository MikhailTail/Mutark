"""Opt-in fast B-Rep and assembly checker (`gemcad_check_step`) for STEP files.

Runs bounded OpenCASCADE checks on any local ISO-10303 `.step`/`.stp` file
(exported from NX, Creo, SOLIDWORKS, Onshape, Autodesk, CATIA, Allegro, KiCad,
Build123d, or vendor drops):
  1. ISO-10303 header & non-empty solid/shell geometry gate (catches stub STEP).
  2. Per-solid B-Rep validity (`BRepCheck_Analyzer`) + open-shell detection.
  3. Exact multi-solid interference/overlap audit
  (`_audit_assembly_interference`
     from `opensource_cad_tools`, AABB-first + mesh-prefiltered).
  4. Contact-graph floating / disconnected component check.
  5. Optional enclosure containment (`enclosure_solid_indices`) and expected
     part-name completeness (`expected_parts`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import contextlib
import dataclasses
import hashlib
import inspect
import json
import logging
import math
import os
import pathlib
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import types
from typing import Any
import uuid

import model_db
import opensource_cad_adapter
import script_loader
from cad_checks import checker_contract
from cad_checks import dfm as cad_dfm
from cad_checks import fasteners as cad_fasteners
from cad_checks import occt_cache
from cad_checks import occt_env
from cad_checks import process_profiles
from cad_checks import visual_diff as cad_visual_diff

DEFAULT_STEP_CHECK_TIMEOUT_S = 25.0
MIN_STEP_CHECK_TIMEOUT_S = 2.0
MAX_STEP_SYNC_WAIT_S = 45.0
MAX_STEP_CHECK_TIMEOUT_S = 180.0
MAX_BACKGROUND_STEP_CHECK_S = 300.0
_MAX_ACTIVE_STEP_JOBS = 32
_COMPLETED_STEP_RESULTS_MAX = 64
_COMPLETED_STEP_RESULTS_TTL_S = 1800.0
_STEP_JOB_DISK_TTL_S = 86400.0
_STEP_JOB_DISK_MAX_FILES = 128
_STEP_JOB_DISK_MAX_BYTES = 64 * 1024 * 1024
_STEP_FINISHED_REAP_GRACE_S = 300.0
_orig_subprocess_run = subprocess.run
LARGE_STEP_CHECK_SIZE_THRESHOLD_BYTES = 5 * 1024 * 1024
_SLEEP_WAKE_GAP_THRESHOLD_S = 15.0


def _unbiased_working_clock_s() -> float:
  """Returns awake-only monotonic seconds (excluding Windows sleep/hibernate)."""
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
class _StepCheckJob:
  """Tracks a background OpenCASCADE STEP check worker across polls."""

  job_id: str
  dedup_key: str
  file_path: str
  tmp_dir: str
  out_json_path: str
  stdout_log_path: str
  stderr_log_path: str
  proc: subprocess.Popen[Any]
  started_at: float
  deadline_ts: float
  eff_timeout_s: float
  step_size_bytes: int
  py_exe: str = ""
  driver_path: str = ""
  env: dict[str, str] = dataclasses.field(default_factory=dict)
  call_kwargs: dict[str, Any] = dataclasses.field(default_factory=dict)
  done_event: threading.Event = dataclasses.field(
      default_factory=threading.Event
  )
  final_result: dict[str, Any] | None = None
  killed_by_reaper: bool = False


def _build_occt_venv_missing_payload(
    resolved: str,
    *,
    reason: str = "",
    baseline_step_path: str = "",
) -> dict[str, Any]:
  """Builds a consistent `occt_venv_missing` setup payload."""
  base_step = str(baseline_step_path or "").strip()
  scope_desc = (
      "geometric/B-Rep checks or baseline parity comparisons"
      if base_step
      else "geometric/B-Rep checks"
  )
  if reason == "missing_ocp":
    msg = (
        "OpenCASCADE (`OCP`/`build123d`) module not found; zero"
        f" {scope_desc} were executed on {resolved!r}."
    )
  else:
    msg = (
        "OpenCASCADE (OCP/build123d) Python venv not found; zero"
        f" {scope_desc} were executed on {resolved!r}."
    )
  fallback_guidance = (
      "Before claiming geometric parity, either bootstrap OCCT via"
      " `gemcad_setup(adapter='opensource', install_missing_packages=True,"
      " skip_apt=True)` and re-run `gemcad_check_step`, or verify mass,"
      " volume, bounding box, and face/body counts via"
      " `gemcad_query_model_db(action='diff')` or native CAD APIs (otherwise"
      " explicitly report parity as unverified)."
  )
  payload: dict[str, Any] = {
      "status": "needs_setup",
      "ok": False,
      "passed": False,
      "needs_setup": True,
      "verification_ran": False,
      "checks_run": [],
      "error_code": "occt_venv_missing",
      "file_path": resolved,
      "error": msg,
      "next_action": (
          "gemcad_setup(adapter='opensource',"
          " install_missing_packages=True, skip_apt=True)"
      ),
      "remediation": (
          "Zero geometric/B-Rep checks ran. Install or repair the local"
          " OpenCASCADE venv with one zero-sudo call:"
          " `gemcad_setup(adapter='opensource',"
          " install_missing_packages=True, skip_apt=True)`. Fallback:"
          " verify mass, volume, bounding box, and face/body counts via"
          " `gemcad_query_model_db(action='diff')` or native CAD APIs before"
          " claiming geometric parity."
      ),
      "fallback_verification": fallback_guidance,
  }
  if base_step:
    payload["baseline_step_path"] = base_step
    payload["parity_verified"] = False
    payload["do_not_claim_parity"] = True
    payload["warning"] = (
        "ZERO geometric/B-Rep parity checks ran against"
        f" {base_step!r} because the local OpenCASCADE venv is missing."
        " Do NOT claim geometric parity until OCCT is installed and"
        " `gemcad_check_step(baseline_step_path=...)` passes, or until"
        " mass, volume, bounding box, and face/body counts are verified via"
        " `gemcad_query_model_db(action='diff')` or native CAD APIs."
    )
  return payload


def _parse_step_driver_json(
    out_json_path: str,
) -> tuple[dict[str, Any] | None, str]:
  """Reads and validates a JSON object from `out_json_path`."""
  try:
    parsed = json.loads(pathlib.Path(out_json_path).read_text(encoding="utf-8"))
  except (OSError, ValueError) as exc:
    return None, f"Failed to parse OpenCASCADE STEP check JSON output: {exc}"
  if isinstance(parsed, dict):
    return parsed, ""
  return None, "OpenCASCADE STEP check driver returned non-object JSON."


def _build_step_check_failed_payload(
    *,
    resolved: str,
    error: str,
    elapsed_start: float,
    remediation: str = (
        "Verify the STEP file is valid ISO-10303 AP214/AP242 geometry."
    ),
    exit_code: int | None = None,
    baseline_step_path: str = "",
) -> dict[str, Any]:
  """Builds a consistent `step_check_failed` error payload."""
  payload: dict[str, Any] = {
      "status": "error",
      "ok": False,
      "passed": False,
      "verification_ran": False,
      "error_code": "step_check_failed",
      "file_path": resolved,
      "elapsed_s": round(_unbiased_working_clock_s() - elapsed_start, 3),
      "error": error,
      "remediation": remediation,
  }
  if exit_code is not None:
    payload["exit_code"] = exit_code
  base_step = str(baseline_step_path or "").strip()
  if base_step:
    payload["baseline_step_path"] = base_step
    payload["parity_verified"] = False
    payload["do_not_claim_parity"] = True
  return payload


def _resolve_step_driver_result_with_ocp_fallback(
    *,
    resolved: str,
    py_exe: str,
    driver_path: str,
    out_json_path: str,
    env: Mapping[str, str],
    rc: int,
    err_tail: str,
    timeout_s: float,
    elapsed_start: float,
    baseline_step_path: str = "",
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str]:
  """Reads driver JSON or retries with a verified `OCP` runtime on import miss."""
  if rc == 0 and os.path.isfile(out_json_path):
    parsed, parse_err = _parse_step_driver_json(out_json_path)
    if parsed is not None:
      return parsed, None, py_exe
    err_tail = parse_err
  if occt_env.is_missing_ocp_error(err_tail):
    fallback_py = occt_env.find_working_occt_python(failed_python=py_exe)
    if not fallback_py:
      return (
          None,
          _build_occt_venv_missing_payload(
              resolved,
              reason="missing_ocp",
              baseline_step_path=baseline_step_path,
          ),
          py_exe,
      )
    try:
      retry_env = dict(env)
      retry_env.setdefault("PYTHONSAFEPATH", "1")
      retry_proc = subprocess.run(
          [fallback_py, driver_path],
          env=retry_env,
          stdin=subprocess.DEVNULL,
          capture_output=True,
          text=True,
          encoding="utf-8",
          errors="replace",
          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
          check=False,
          timeout=max(2.0, float(timeout_s)),
      )
    except subprocess.TimeoutExpired:
      return None, None, fallback_py
    rc = retry_proc.returncode
    py_exe = fallback_py
    if rc == 0 and os.path.isfile(out_json_path):
      parsed, parse_err = _parse_step_driver_json(out_json_path)
      if parsed is not None:
        return parsed, None, py_exe
      err_tail = parse_err
    else:
      retry_tail = (retry_proc.stderr or retry_proc.stdout or "").strip()[
          -1200:
      ]
      if retry_tail:
        err_tail = retry_tail
  return (
      None,
      _build_step_check_failed_payload(
          resolved=resolved,
          error=err_tail or f"OpenCASCADE STEP check failed (rc={rc}).",
          elapsed_start=elapsed_start,
          exit_code=rc,
          baseline_step_path=baseline_step_path,
      ),
      py_exe,
  )


_STEP_JOBS_LOCK = threading.Lock()
_ACTIVE_STEP_JOBS: dict[str, _StepCheckJob] = {}
_FINALIZING_STEP_JOBS: dict[str, _StepCheckJob] = {}
_STEP_JOBS_BY_DEDUP: dict[str, str] = {}
_COMPLETED_STEP_RESULTS: dict[str, tuple[float, dict[str, Any]]] = {}


def _step_check_jobs_dir() -> pathlib.Path:
  """Returns the owner-only directory for persisted background STEP job records."""
  override = str(os.environ.get("GEMCAD_STEP_CHECK_JOBS_DIR") or "").strip()
  if override:
    raw_path = os.path.expanduser(override)
  else:
    raw_path = os.path.join(
        os.path.expanduser("~"), ".cache", "gemcad", "step_check_jobs"
    )
  return pathlib.Path(os.path.abspath(raw_path))


def _safe_step_job_stem(job_id: str) -> str:
  """Sanitizes a STEP check job_id into a safe filename stem."""
  return re.sub(r"[^A-Za-z0-9_-]+", "_", str(job_id or "").strip())[:96]


def _is_owner_only_dir(path_obj: pathlib.Path) -> bool:
  """Returns True when `path_obj` is a non-symlink owner-only directory."""
  try:
    st = os.lstat(path_obj)
  except OSError:
    return False
  if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
    return False
  if os.name != "nt":
    if hasattr(os, "getuid") and int(st.st_uid) != int(os.getuid()):
      return False
    if (st.st_mode & 0o077) != 0:
      return False
  return True


def _ensure_owner_only_jobs_dir(jobs_dir: pathlib.Path) -> bool:
  """Creates/verifies `jobs_dir` as a non-symlink owner-only directory."""
  try:
    st = os.lstat(jobs_dir)
  except FileNotFoundError:
    try:
      jobs_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError:
      return False
    try:
      st = os.lstat(jobs_dir)
    except OSError:
      return False
  except OSError:
    return False
  if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
    return False
  if os.name != "nt":
    if hasattr(os, "getuid") and int(st.st_uid) != int(os.getuid()):
      return False
    if (st.st_mode & 0o077) != 0:
      try:
        os.chmod(jobs_dir, 0o700)
      except OSError:
        return False
  return _is_owner_only_dir(jobs_dir)


def _evict_step_job_disk_files(
    jobs_dir: pathlib.Path, *, keep_target: pathlib.Path, keep_stem: str
) -> None:
  """Enforces TTL, file-count, and byte-size caps on `jobs_dir`."""
  cutoff = time.time() - _STEP_JOB_DISK_TTL_S
  survivors: list[tuple[int, float, int, pathlib.Path]] = []
  for old_p in jobs_dir.glob("*.json"):
    try:
      st = os.lstat(old_p)
    except OSError:
      continue
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
      continue
    if old_p != keep_target and st.st_mtime < cutoff:
      with contextlib.suppress(OSError):
        old_p.unlink()
      continue
    same_job_rank = 1 if old_p.name.startswith(f"{keep_stem}.") else 0
    survivors.append((same_job_rank, st.st_mtime, st.st_size, old_p))
  total_files = len(survivors)
  total_bytes = sum(sz for _, _, sz, _ in survivors)
  if (
      total_files <= _STEP_JOB_DISK_MAX_FILES
      and total_bytes <= _STEP_JOB_DISK_MAX_BYTES
  ):
    return
  survivors.sort(key=lambda item: (item[0], item[1]))
  for _, _, sz, old_p in survivors:
    if (
        total_files <= _STEP_JOB_DISK_MAX_FILES
        and total_bytes <= _STEP_JOB_DISK_MAX_BYTES
    ):
      break
    if old_p == keep_target:
      continue
    with contextlib.suppress(OSError):
      old_p.unlink()
      total_files -= 1
      total_bytes -= sz


def _persist_step_job_json(
    job_id: str, suffix: str, data: Mapping[str, Any]
) -> str:
  """Atomically persists a STEP job manifest, raw snapshot, or result JSON."""
  stem = _safe_step_job_stem(job_id)
  if not stem:
    return ""
  jobs_dir = _step_check_jobs_dir()
  if not _ensure_owner_only_jobs_dir(jobs_dir):
    return ""
  target = jobs_dir / f"{stem}{suffix}"
  if target.is_symlink():
    return ""
  tmp_f = jobs_dir / f".{stem}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
  open_flags = (
      os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
  )
  fd = -1
  try:
    fd = os.open(tmp_f, open_flags, 0o600)
    if os.name != "nt":
      st_fd = os.fstat(fd)
      if (st_fd.st_mode & 0o077) != 0:
        os.chmod(tmp_f, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
      fd = -1
      json.dump(dict(data), fh, default=str)
    os.replace(tmp_f, target)
  except OSError:
    if fd >= 0:
      with contextlib.suppress(OSError):
        os.close(fd)
    with contextlib.suppress(OSError):
      tmp_f.unlink()
    return ""
  _evict_step_job_disk_files(jobs_dir, keep_target=target, keep_stem=stem)
  return str(target)


def _read_regular_json_dict(path_obj: pathlib.Path) -> dict[str, Any] | None:
  """Reads an owner-only regular (non-symlink) JSON object file cleanly."""
  open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
  try:
    fd = os.open(path_obj, open_flags)
  except OSError:
    return None
  try:
    st_fd = os.fstat(fd)
    if not stat.S_ISREG(st_fd.st_mode):
      os.close(fd)
      return None
    if os.name != "nt" and (
        (hasattr(os, "getuid") and int(st_fd.st_uid) != int(os.getuid()))
        or (st_fd.st_mode & 0o077) != 0
    ):
      os.close(fd)
      return None
    fh = os.fdopen(fd, "r", encoding="utf-8")
  except OSError:
    with contextlib.suppress(OSError):
      os.close(fd)
    return None
  try:
    with fh:
      parsed = json.load(fh)
      return parsed if isinstance(parsed, dict) else None
  except (OSError, ValueError):
    return None


def _load_step_job_disk(
    job_id: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
  """Loads persisted `(manifest, result_payload, raw_payload)` for `job_id`."""
  stem = _safe_step_job_stem(job_id)
  if not stem:
    return None, None, None
  jobs_dir = _step_check_jobs_dir()
  if not _is_owner_only_dir(jobs_dir):
    return None, None, None
  return (
      _read_regular_json_dict(jobs_dir / f"{stem}.json"),
      _read_regular_json_dict(jobs_dir / f"{stem}.result.json"),
      _read_regular_json_dict(jobs_dir / f"{stem}.raw.json"),
  )


def _is_step_pid_alive(pid: int) -> bool:
  """Best-effort check whether an OS worker PID is still running."""
  if pid <= 0:
    return False
  if os.name == "nt":
    try:
      import ctypes  # pylint: disable=g-import-not-at-top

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
        return False
      finally:
        windll.kernel32.CloseHandle(handle)
    except Exception:  # pylint: disable=broad-exception-caught
      return False
  try:
    os.kill(pid, 0)
  except (ProcessLookupError, PermissionError, OSError):
    return False
  return True


def _is_complete_step_raw_audit(parsed: Any) -> bool:
  """Returns True when `parsed` is a complete driver audit dict (not a checkpoint)."""
  return (
      isinstance(parsed, Mapping)
      and "interference" in parsed
      and "solid_count" in parsed
  )


def _snapshot_finished_step_job_to_disk(job: _StepCheckJob) -> None:
  """Saves finished driver raw JSON to disk before cleaning up `tmp_dir`."""
  raw_out = _read_partial_checkpoint(job.out_json_path)
  if raw_out is None or not _is_complete_step_raw_audit(raw_out):
    return
  _persist_step_job_json(job.job_id, ".raw.json", raw_out)


def _store_completed_step_result(
    job_id: str, payload: Mapping[str, Any]
) -> None:
  """Records a finished background STEP result in memory and on disk."""
  clean_id = _safe_step_job_stem(job_id)
  if not clean_id or not isinstance(payload, Mapping):
    return
  if str(payload.get("status") or "").strip().lower() == "in_progress":
    return
  saved = dict(payload)
  now_m = _unbiased_working_clock_s()
  with _STEP_JOBS_LOCK:
    cutoff = now_m - _COMPLETED_STEP_RESULTS_TTL_S
    for stale_id in [
        k for k, (ts, _) in _COMPLETED_STEP_RESULTS.items() if ts < cutoff
    ]:
      _COMPLETED_STEP_RESULTS.pop(stale_id, None)
    _COMPLETED_STEP_RESULTS[clean_id] = (now_m, saved)
    while len(_COMPLETED_STEP_RESULTS) > _COMPLETED_STEP_RESULTS_MAX:
      oldest_id = min(
          _COMPLETED_STEP_RESULTS,
          key=lambda k: _COMPLETED_STEP_RESULTS[k][0],
      )
      _COMPLETED_STEP_RESULTS.pop(oldest_id, None)
  _persist_step_job_json(clean_id, ".result.json", saved)


def _lookup_completed_step_memory_unlocked(
    clean_id: str, now_m: float
) -> dict[str, Any] | None:
  """Looks up a completed STEP job result in `_COMPLETED_STEP_RESULTS`."""
  hit = _COMPLETED_STEP_RESULTS.get(clean_id)
  if hit is None:
    return None
  ts, payload = hit
  if (now_m - ts) <= _COMPLETED_STEP_RESULTS_TTL_S:
    return dict(payload)
  _COMPLETED_STEP_RESULTS.pop(clean_id, None)
  return None


def _lookup_completed_step_result(
    job_id: str, now_m: float
) -> dict[str, Any] | None:
  """Looks up a completed STEP job result from memory cache or disk."""
  clean_id = _safe_step_job_stem(job_id)
  if not clean_id:
    return None
  with _STEP_JOBS_LOCK:
    mem_hit = _lookup_completed_step_memory_unlocked(clean_id, now_m)
  if mem_hit is not None:
    return mem_hit
  _, disk_res, _ = _load_step_job_disk(clean_id)
  if disk_res is not None:
    recovered = dict(disk_res)
    recovered.setdefault("job_id", clean_id)
    recovered["recovered_from_disk"] = True
    return recovered
  return None


def _filter_step_replay_kwargs(
    raw_kwargs: Mapping[str, Any],
    target_file_path: str,
    *,
    timeout_s: float | None = None,
) -> dict[str, Any]:
  """Filters persisted `call_kwargs` to current `check_step_file` parameters."""
  valid_params = set(inspect.signature(check_step_file).parameters) - {
      "file_path",
      "job_id",
      "background_on_timeout",
      "_recovered_raw_audit",
  }
  filtered = {k: v for k, v in raw_kwargs.items() if k in valid_params}
  filtered["file_path"] = target_file_path
  if timeout_s is not None:
    filtered["timeout_s"] = timeout_s
  return filtered


def _finalize_claimed_step_job(
    claimed_job: _StepCheckJob | None,
    final_payload: Mapping[str, Any] | None = None,
) -> None:
  """Publishes terminal state and unblocks concurrent pollers for `claimed_job`."""
  if claimed_job is None:
    return
  if isinstance(final_payload, Mapping):
    stored = dict(final_payload)
    stored.setdefault("job_id", claimed_job.job_id)
    _store_completed_step_result(claimed_job.job_id, stored)
    claimed_job.final_result = stored
  with _STEP_JOBS_LOCK:
    if _FINALIZING_STEP_JOBS.get(claimed_job.job_id) is claimed_job:
      _FINALIZING_STEP_JOBS.pop(claimed_job.job_id, None)
  claimed_job.done_event.set()


def _wait_for_finalizing_step_job(
    fin_job: _StepCheckJob, *, wait_s: float = 15.0
) -> dict[str, Any] | None:
  """Waits for a concurrent poller finalizing `fin_job` to finish."""
  if fin_job.done_event.wait(timeout=max(0.5, float(wait_s))):
    if isinstance(fin_job.final_result, Mapping):
      res = dict(fin_job.final_result)
      res.setdefault("job_id", fin_job.job_id)
      return res
    return _lookup_completed_step_result(
        fin_job.job_id, _unbiased_working_clock_s()
    )
  return _build_step_in_progress_payload(
      job_id=fin_job.job_id,
      resolved=fin_job.file_path,
      step_size_bytes=fin_job.step_size_bytes,
      eff_timeout_s=fin_job.eff_timeout_s,
      elapsed_s=max(0.0, _unbiased_working_clock_s() - fin_job.started_at),
      partial_summary=None,
  )


def _safe_manifest_int(val: Any, default: int = 0) -> int:
  """Parses a numeric manifest integer cleanly, returning `default` on bad data."""
  if val is None or isinstance(val, bool):
    return default
  try:
    return int(val)
  except (TypeError, ValueError, OverflowError):
    return default


def _safe_manifest_float(val: Any, default: float = 0.0) -> float:
  """Parses a finite manifest float cleanly, returning `default` on bad data."""
  if val is None or isinstance(val, bool):
    return default
  try:
    parsed = float(val)
  except (TypeError, ValueError, OverflowError):
    return default
  return parsed if math.isfinite(parsed) else default


def _recover_step_job_from_disk(
    clean_job_id: str,
    *,
    timeout_s: float | None = None,
) -> dict[str, Any] | None:
  """Recovers a completed, replayable, running, or interrupted disk job."""
  disk_manifest, disk_res, disk_raw = _load_step_job_disk(clean_job_id)
  if disk_res is not None:
    recovered_res = dict(disk_res)
    recovered_res.setdefault("job_id", clean_job_id)
    recovered_res["recovered_from_disk"] = True
    return recovered_res
  if disk_manifest is None:
    return None
  tmp_dir_p = str(disk_manifest.get("tmp_dir") or "")
  out_json_p = str(disk_manifest.get("out_json_path") or "")
  stdout_log_p = str(disk_manifest.get("stdout_log_path") or "")
  stderr_log_p = str(disk_manifest.get("stderr_log_path") or "")
  manifest_file_path = str(disk_manifest.get("file_path") or "").strip()
  manifest_kwargs = disk_manifest.get("call_kwargs")
  cand_raw = (
      disk_raw
      if _is_complete_step_raw_audit(disk_raw)
      else _read_partial_checkpoint(out_json_p)
  )
  if (
      bool(manifest_file_path)
      and _is_complete_step_raw_audit(cand_raw)
      and isinstance(manifest_kwargs, Mapping)
  ):
    replay_kwargs = _filter_step_replay_kwargs(
        manifest_kwargs, manifest_file_path, timeout_s=timeout_s
    )
    try:
      res = check_step_file(
          **replay_kwargs,
          job_id=clean_job_id,
          _recovered_raw_audit=cand_raw,
      )
    finally:
      _cleanup_step_job_dir(tmp_dir_p)
    if isinstance(res, dict):
      res["recovered_from_disk"] = True
      _store_completed_step_result(clean_job_id, res)
    return res
  if not manifest_file_path:
    return None
  pid = _safe_manifest_int(disk_manifest.get("pid"), 0)
  started_wall = _safe_manifest_float(
      disk_manifest.get("started_wall"), time.time()
  )
  deadline_wall = _safe_manifest_float(disk_manifest.get("deadline_wall"), 0.0)
  eff_to = _safe_manifest_float(
      disk_manifest.get("eff_timeout_s"), DEFAULT_STEP_CHECK_TIMEOUT_S
  )
  sz_bytes = _safe_manifest_int(disk_manifest.get("step_size_bytes"), 0)
  partial_summary = _read_partial_checkpoint(out_json_p)
  if pid > 0 and _is_step_pid_alive(pid) and time.time() < deadline_wall:
    return _build_step_in_progress_payload(
        job_id=clean_job_id,
        resolved=manifest_file_path,
        step_size_bytes=sz_bytes,
        eff_timeout_s=eff_to,
        elapsed_s=max(0.0, time.time() - started_wall),
        partial_summary=partial_summary,
    )
  err_tail = _read_step_job_error_tail(stdout_log_p, stderr_log_p)
  _cleanup_step_job_dir(tmp_dir_p)
  if partial_summary:
    interrupted_payload = _build_step_timeout_payload(
        resolved=manifest_file_path,
        step_size_bytes=sz_bytes,
        eff_timeout_s=eff_to,
        elapsed_s=max(0.0, time.time() - started_wall),
        partial_summary=partial_summary,
        baseline_step_path=(
            str(manifest_kwargs.get("baseline_step_path") or "")
            if isinstance(manifest_kwargs, Mapping)
            else ""
        ),
    )
    interrupted_payload.setdefault("job_id", clean_job_id)
  else:
    interrupted_payload = {
        "status": "error",
        "ok": False,
        "passed": False,
        "error_code": "step_check_interrupted",
        "job_id": clean_job_id,
        "file_path": manifest_file_path,
        "error": (
            err_tail
            or (
                f"Background STEP check job {clean_job_id!r} stopped"
                " before completing."
            )
        ),
        "remediation": (
            "Re-run `gemcad_check_step(file_path=...)` to start a fresh"
            " STEP check."
        ),
    }
  _store_completed_step_result(clean_job_id, interrupted_payload)
  return interrupted_payload


def _cleanup_step_job_dir(tmp_dir: str) -> None:
  if tmp_dir and os.path.isdir(tmp_dir):
    shutil.rmtree(tmp_dir, ignore_errors=True)


def _read_step_job_error_tail(
    stdout_log_path: str, stderr_log_path: str
) -> str:
  """Reads up to the last 1200 chars of stderr (or stdout) from a step job."""
  for log_path in (stderr_log_path, stdout_log_path):
    if not log_path or not os.path.isfile(log_path):
      continue
    try:
      text = pathlib.Path(log_path).read_text(
          encoding="utf-8", errors="replace"
      )
      if text.strip():
        return text.strip()[-1200:]
    except OSError:
      continue
  return ""


def _read_partial_checkpoint(out_json_path: str) -> dict[str, Any] | None:
  """Reads a partial or final checkpoint JSON file if valid."""
  if not out_json_path or not os.path.isfile(out_json_path):
    return None
  try:
    parsed = json.loads(pathlib.Path(out_json_path).read_text(encoding="utf-8"))
  except (OSError, json.JSONDecodeError, ValueError):
    return None
  return parsed if isinstance(parsed, dict) and parsed else None


def _cleanup_removed_step_jobs(jobs: Sequence[_StepCheckJob]) -> None:
  """Terminates, snapshots, and removes temp dirs outside `_STEP_JOBS_LOCK`."""
  for job in jobs:
    term_payload: dict[str, Any] | None = None
    try:
      if job.proc.poll() is None:
        with contextlib.suppress(OSError):
          job.proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
          job.proc.wait(timeout=2.0)
        err_tail = _read_step_job_error_tail(
            job.stdout_log_path, job.stderr_log_path
        )
        term_payload = {
            "status": "error",
            "ok": False,
            "passed": False,
            "error_code": "step_check_interrupted",
            "job_id": job.job_id,
            "file_path": job.file_path,
            "error": (
                err_tail
                or (
                    f"Background STEP check job {job.job_id!r} was"
                    " interrupted or evicted before completing."
                )
            ),
            "remediation": (
                "Re-run `gemcad_check_step(file_path=...)` to start a fresh"
                " STEP check."
            ),
        }
      else:
        _snapshot_finished_step_job_to_disk(job)
        if getattr(
            job, "killed_by_reaper", False
        ) and job.proc.returncode not in (
            0,
            None,
        ):
          term_payload = _build_step_timeout_payload(
              resolved=job.file_path,
              step_size_bytes=job.step_size_bytes,
              eff_timeout_s=round(job.deadline_ts - job.started_at, 1),
              elapsed_s=max(0.0, _unbiased_working_clock_s() - job.started_at),
              partial_summary=_read_partial_checkpoint(job.out_json_path),
              baseline_step_path=str(
                  job.call_kwargs.get("baseline_step_path") or ""
              ),
          )
          term_payload.setdefault("job_id", job.job_id)
      _cleanup_step_job_dir(job.tmp_dir)
    finally:
      _finalize_claimed_step_job(job, term_payload)


def _evict_step_jobs_if_full_unlocked() -> list[_StepCheckJob]:
  """Pops oldest finished or running jobs to stay below cap under lock."""
  evicted: list[_StepCheckJob] = []
  while len(_ACTIVE_STEP_JOBS) >= _MAX_ACTIVE_STEP_JOBS:
    finished = sorted(
        (j for j in _ACTIVE_STEP_JOBS.values() if j.proc.poll() is not None),
        key=lambda j: j.started_at,
    )
    victim = (
        finished[0]
        if finished
        else min(_ACTIVE_STEP_JOBS.values(), key=lambda j: j.started_at)
    )
    _ACTIVE_STEP_JOBS.pop(victim.job_id, None)
    if _STEP_JOBS_BY_DEDUP.get(victim.dedup_key) == victim.job_id:
      _STEP_JOBS_BY_DEDUP.pop(victim.dedup_key, None)
    _FINALIZING_STEP_JOBS[victim.job_id] = victim
    evicted.append(victim)
  return evicted


def _reap_expired_step_jobs_unlocked(now_m: float) -> list[_StepCheckJob]:
  """Pops background STEP jobs past their hard deadline under lock."""
  expired_ids: list[str] = []
  for jid, job in list(_ACTIVE_STEP_JOBS.items()):
    grace = _STEP_FINISHED_REAP_GRACE_S if job.proc.poll() is not None else 30.0
    if now_m >= job.deadline_ts + grace:
      expired_ids.append(jid)
  reaped: list[_StepCheckJob] = []
  for jid in expired_ids:
    job = _ACTIVE_STEP_JOBS.pop(jid, None)
    if job is None:
      continue
    if _STEP_JOBS_BY_DEDUP.get(job.dedup_key) == jid:
      _STEP_JOBS_BY_DEDUP.pop(job.dedup_key, None)
    _FINALIZING_STEP_JOBS[job.job_id] = job
    reaped.append(job)
  return reaped


def _schedule_step_job_reaper(job_id: str, hard_wait_s: float) -> None:
  """Ensures an abandoned background OCCT worker is bounded and cleaned up."""

  def _reaper() -> None:
    try:
      with _STEP_JOBS_LOCK:
        job = _ACTIVE_STEP_JOBS.get(job_id)
      if job is None:
        return
      start_work = _unbiased_working_clock_s()
      prev_wall = time.time()
      prev_work = start_work
      hard_deadline = min(job.deadline_ts, start_work + max(0.1, hard_wait_s))
      poll_fn = getattr(job.proc, "poll", None)
      while True:
        if callable(poll_fn) and poll_fn() is not None:
          return
        cur_work = _unbiased_working_clock_s()
        rem = hard_deadline - cur_work
        if rem <= 0.0:
          try:
            job.killed_by_reaper = True
            job.proc.kill()
          except OSError:
            job.killed_by_reaper = False
          return
        try:
          job.proc.wait(timeout=min(1.0, rem))
          return
        except subprocess.TimeoutExpired:
          pass
        after_work = _unbiased_working_clock_s()
        after_wall = time.time()
        gap_s = (after_wall - prev_wall) - max(0.0, after_work - prev_work)
        prev_wall, prev_work = after_wall, after_work
        if gap_s >= _SLEEP_WAKE_GAP_THRESHOLD_S:
          logging.info(
              "Sleep/wake detected during background STEP check %s (~%.1fs"
              " asleep); preserving awake budget.",
              job_id,
              gap_s,
          )
    except Exception:  # pylint: disable=broad-exception-caught
      pass

  t = threading.Thread(
      target=_reaper, name=f"gemcad-step-reaper-{job_id}", daemon=True
  )
  t.start()


def _build_step_dedup_key(
    resolved: str,
    step_size_bytes: int,
    *,
    check_solid_validity: bool,
    checks_key: tuple[str, ...],
    process: str,
    material: str,
    tol_mm3: float,
    baseline_step_path: str,
    insertion_checks_key: str = "",
) -> str:
  """Builds a stable fingerprint for attaching retries to a live STEP job."""
  try:
    mtime_ns = int(os.stat(resolved).st_mtime_ns)
  except OSError:
    mtime_ns = 0
  payload = json.dumps(
      [
          resolved,
          step_size_bytes,
          mtime_ns,
          bool(check_solid_validity),
          list(checks_key),
          process,
          material,
          round(float(tol_mm3), 6),
          baseline_step_path,
          insertion_checks_key,
      ],
      sort_keys=True,
  )
  return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


_MAX_REPORTED_SOLIDS = 200
_MAX_INLINE_SOLIDS = 15
_MAX_DFM_SOLIDS = 40
_DEFAULT_INSERTION_STEPS = 16
_MIN_INSERTION_STEPS = 2
_MAX_INSERTION_STEPS = 64
_DEFAULT_INSERTION_OVERLAP_TOL_MM3 = 0.01
_INSERTION_AXIS_MAP = types.MappingProxyType({
    "+x": (1.0, 0.0, 0.0),
    "x": (1.0, 0.0, 0.0),
    "-x": (-1.0, 0.0, 0.0),
    "+y": (0.0, 1.0, 0.0),
    "y": (0.0, 1.0, 0.0),
    "-y": (0.0, -1.0, 0.0),
    "+z": (0.0, 0.0, 1.0),
    "z": (0.0, 0.0, 1.0),
    "-z": (0.0, 0.0, -1.0),
})
_STEP_BREP_CACHE_SUBDIR = os.path.join("gemcad", "step_check_brep")
_NON_THRESHOLD_OVERRIDE_KEYS = frozenset({
    "step_brep.timeout_s",
    "dfm.process",
})
_SUPPORTED_ASSUMPTION_KEYS = frozenset({
    "contact_tolerance_mm3",
    "min_wall_mm",
    "max_wall_mm",
    "max_overhang_deg",
    "max_overhang_fraction",
    "min_wedge_angle_deg",
    "sheet_metal_max_gauge_spread",
    "wall_samples",
    "min_wall_ray_coverage",
    "min_significant_volume_mm3",
    "mating_gap_mm",
    "driver_dia_mm",
    "driver_length_mm",
    "source_flange_clearance_mm",
    "target_entry_clearance_mm",
    "origin_reach_mm",
    "origin_tol_mm",
    "min_head_radial_clearance_mm",
    "min_engagement_factor",
    "min_bottoming_margin_mm",
    "nozzle_width_mm",
    "declared_support_zones",
    "insertion_overlap_tol_mm3",
})

CHECK_STEP_TOOL_SCHEMA: dict[str, Any] = {
    "name": "gemcad_check_step",
    "description": (
        "Fast read-only OpenCASCADE checker for any local ISO-10303"
        " .step/.stp file. Runs by default: non-empty geometry, per-solid"
        " B-Rep validity, zero-clearance multi-solid overlap/interference"
        " detection, and mechanical connectivity (floating parts). Opt-in"
        " params: `checks=['dfm']` (wall thickness, overhangs, sharp slivers,"
        " sheet-metal gauge), `fasteners_json` (alignment, mating gap, driver"
        " access), `insertion_checks_json` (linear assembly/extraction sweeps),"
        " `enclosure_solid_indices`, `expected_parts`, and `baseline_step_path`"
        " (3D B-Rep volume diff). Not verifiable from STEP alone: virtual"
        " keep-out volumes not exported to .step, non-overlapping tight"
        " clearance margins (only zero-clearance overlaps are flagged), and"
        " native commercial CAD DFM or FEA/CFD/motion signoff. Bounded timeout"
        " (default 25s); fails loudly on missing or placeholder STEP files."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "file_path": {
                "type": "string",
                "description": "Local path to the .step or .stp file to check.",
            },
            "expected_parts": {
                "anyOf": [
                    {"type": "array", "items": {"type": "string"}},
                    {"type": "string"},
                ],
                "description": (
                    "Optional list (or comma-separated string) of expected"
                    " part/solid names to check for omitted parts."
                ),
            },
            "enclosure_solid_indices": {
                "anyOf": [
                    {"type": "array", "items": {"type": "integer"}},
                    {"type": "string"},
                ],
                "description": (
                    "Optional 0-based solid indices forming the outer enclosure"
                    " to check for protruding internal solids."
                ),
            },
            "declared_interferences_json": {
                "type": "string",
                "description": (
                    "Optional JSON array of intentional overlaps (e.g. press/"
                    'thread fits): [{"solids": [0, 1],'
                    ' "max_penetration_mm": 0.2, "note": "press fit"}].'
                ),
                "default": "",
            },
            "contact_tolerance_mm3": {
                "type": "number",
                "description": (
                    "Optional overlap volume tolerance in mm^3 treated as"
                    " nominal contact (default 0.0)."
                ),
                "default": 0.0,
            },
            "check_solid_validity": {
                "type": "boolean",
                "description": (
                    "Run OpenCASCADE BRepCheck_Analyzer on each solid"
                    " (default true)."
                ),
                "default": True,
            },
            "checks": {
                "anyOf": [
                    {"type": "array", "items": {"type": "string"}},
                    {"type": "string"},
                ],
                "description": (
                    "Optional extra checks to run: 'dfm' (wall_thickness +"
                    " overhangs + sharp_slivers), or individual tokens"
                    " ('wall_thickness', 'overhangs', 'sharp_slivers',"
                    " 'sheet_metal_gauge'). Omit for fast B-Rep/overlap only."
                ),
            },
            "process": {
                "type": "string",
                "description": (
                    "Optional manufacturing process for DFM checks ('general'"
                    " for measurement-only without arbitrary cutoffs, 'cnc',"
                    " 'sheet_metal', 'injection_molding', 'die_casting',"
                    " 'casting', 'extrusion', 'pultruded_cf', 'fdm', 'sla',"
                    " 'sls', 'mjf'). Defaults to 'general' (never silently"
                    " assumes FDM 3D printing)."
                ),
                "default": "general",
            },
            "material": {
                "type": "string",
                "description": (
                    "Optional material hint for DFM checks (e.g. '6061"
                    " aluminum' vs 'Delrin' for CNC min-wall bounds)."
                ),
                "default": "",
            },
            "min_wall_mm": {
                "type": "number",
                "description": (
                    "Optional explicit minimum wall thickness limit in mm"
                    " overriding process heuristics."
                ),
            },
            "max_wall_mm": {
                "type": "number",
                "description": (
                    "Optional explicit maximum wall thickness limit in mm"
                    " overriding process heuristics."
                ),
            },
            "max_overhang_deg": {
                "type": "number",
                "description": (
                    "Optional explicit maximum self-supporting overhang angle"
                    " from vertical in degrees (for bed-printed parts)."
                ),
            },
            "print_up": {
                "anyOf": [
                    {"type": "array", "items": {"type": "number"}},
                    {"type": "string"},
                ],
                "description": (
                    "Optional build-up normal [x, y, z] for bed-printed"
                    " overhang checks (default [0, 0, 1])."
                ),
            },
            "baseline_step_path": {
                "type": "string",
                "description": (
                    "Optional Rev A .step/.stp file path to run an exact 3D"
                    " B-Rep boolean visual diff against `file_path` (Rev B)."
                ),
                "default": "",
            },
            "fasteners_json": {
                "type": "string",
                "description": (
                    "Optional JSON array of fastener specs to audit clamp-stack"
                    " mating gap, screwdriver clearance, and optional stack-up"
                    " checks (`head_dia_mm`, `head_height_mm`,"
                    " `head_origin_mm` on the under-head seating face when"
                    " `clamped_stack_mm` is non-zero since `origin_mm` is the"
                    " mating plane, `adjacent_parts`, `counterbore_depth_mm`,"
                    " `under_sliding_surface`, `shank_length_mm`,"
                    " `clamped_stack_mm`, `blind_hole_depth_mm`, `hole_class`):"
                    ' [{"name": "M3_1", "source_part": "lid", "target_part":'
                    ' "base", "origin_mm": [10, 10, 5], "axis": [0, 0, -1],'
                    ' "nominal_dia_mm": 3.0, "driver_dia_mm": 8.0,'
                    ' "driver_length_mm": 60.0}].'
                ),
                "default": "",
            },
            "insertion_checks_json": {
                "type": "string",
                "description": (
                    "Optional JSON array of linear insertion/extraction path"
                    " checks to catch trapped undercuts along an assembly"
                    " axis (axis points outward from assembled state to free"
                    ' space): [{"solid": 1, "axis": "+z", "against": [0],'
                    ' "steps": 16}]. `solid` and `against` accept 0-based'
                    " indices or solid-name substrings."
                ),
                "default": "",
            },
            "assumptions_json": {
                "type": "string",
                "description": (
                    "Optional JSON object overriding checker math assumptions"
                    " (e.g. `min_wall_mm`, `max_wall_mm`, `nozzle_width_mm`,"
                    " `max_overhang_deg`, `max_overhang_fraction`,"
                    " `declared_support_zones`, `min_wedge_angle_deg`,"
                    " `sheet_metal_max_gauge_spread`, `wall_samples`,"
                    " `mating_gap_mm`, `driver_dia_mm`, `driver_length_mm`,"
                    " `source_flange_clearance_mm`,"
                    " `target_entry_clearance_mm`,"
                    " `min_head_radial_clearance_mm`, `min_engagement_factor`,"
                    " `min_bottoming_margin_mm`, `contact_tolerance_mm3`,"
                    " `min_significant_volume_mm3`)."
                ),
                "default": "",
            },
            "describe_assumptions": {
                "type": "boolean",
                "description": (
                    "When True, returns the full self-describing assumptions"
                    " catalog (defaults, intended use, override knobs, and"
                    " failure-triage tiers across all checkers). Can be called"
                    " without `file_path`."
                ),
                "default": False,
            },
            "timeout_s": {
                "type": "number",
                "description": (
                    "Bounded wall-clock timeout in seconds (default 25.0,"
                    " auto-scales up to 180s for large STEPs >= 5 MiB when"
                    " omitted, clamped to 2..180s)."
                ),
                "default": DEFAULT_STEP_CHECK_TIMEOUT_S,
            },
            "sync_wait_s": {
                "type": "number",
                "description": (
                    "Optional synchronous wait window in seconds before"
                    " handing off a longer STEP check to non-error"
                    " `in_progress` + `job_id` polling (clamped to"
                    " 1..45s; defaults to `min(timeout_s, 45s)`)."
                ),
            },
            "job_id": {
                "type": "string",
                "description": (
                    "Optional resumable background `job_id` returned by an"
                    " `in_progress` STEP check to poll for completion."
                ),
                "default": "",
            },
        },
        "required": [],
    },
}


def _looks_like_windows_path(raw_path: str) -> bool:
  txt = str(raw_path or "").strip()
  return len(txt) >= 2 and (
      (txt[0].isalpha() and txt[1] == ":") or txt.startswith("\\\\")
  )


def _clamp_timeout_s(raw_timeout: Any) -> float:
  if raw_timeout is None or isinstance(raw_timeout, bool):
    return DEFAULT_STEP_CHECK_TIMEOUT_S
  try:
    val = float(raw_timeout)
  except (TypeError, ValueError):
    return DEFAULT_STEP_CHECK_TIMEOUT_S
  if not math.isfinite(val):
    return DEFAULT_STEP_CHECK_TIMEOUT_S
  return max(MIN_STEP_CHECK_TIMEOUT_S, min(MAX_STEP_CHECK_TIMEOUT_S, val))


def _resolve_step_check_timeout_s(
    raw_timeout: Any,
    *,
    file_size_bytes: int | None = None,
) -> float:
  """Resolves `gemcad_check_step` timeout with file-size auto-scaling."""
  if raw_timeout is not None and not isinstance(raw_timeout, bool):
    try:
      val = float(raw_timeout)
      if math.isfinite(val):
        return max(MIN_STEP_CHECK_TIMEOUT_S, min(MAX_STEP_CHECK_TIMEOUT_S, val))
    except (TypeError, ValueError):
      pass
  if (
      file_size_bytes is not None
      and int(file_size_bytes) >= LARGE_STEP_CHECK_SIZE_THRESHOLD_BYTES
  ):
    size_mb = float(file_size_bytes) / (1024.0 * 1024.0)
    scaled = round(DEFAULT_STEP_CHECK_TIMEOUT_S + ((size_mb - 3.0) * 4.0), 1)
    return min(
        MAX_STEP_CHECK_TIMEOUT_S,
        max(DEFAULT_STEP_CHECK_TIMEOUT_S, scaled),
    )
  return DEFAULT_STEP_CHECK_TIMEOUT_S


def _load_opensource_tools_module() -> Any:
  """Loads `opensource_cad_tools` to reuse its canonical OCCT audit logic."""
  mod, _ = opensource_cad_adapter.load_opensource_cad_tools_module()
  return mod


def _build_scope_coverage(
    *,
    solid_count: int,
    check_solid_validity: bool,
    validity_checked_count: int,
    validity_partial: bool,
    interference_partial: bool,
    interference_error: str,
    has_dfm: bool,
    has_fasteners: bool,
    has_insertion_checks: bool,
    has_enclosure: bool,
    enclosure_checked: bool,
    has_expected_parts: bool,
    has_visual_diff_requested: bool,
    visual_diff_ok: bool,
) -> tuple[list[str], list[str]]:
  """Returns `(checks_not_run, limitations)` from actual runtime outcomes."""
  is_multi_solid = solid_count > 1
  checks_not_run: list[str] = []
  if not check_solid_validity:
    checks_not_run.append("valid_solids (check_solid_validity=False)")
  elif solid_count > 0 and validity_checked_count == 0:
    checks_not_run.append(
        "valid_solids (skipped — time budget exceeded before checking solids)"
    )
  elif validity_partial:
    checks_not_run.append(
        "valid_solids (partial — time budget reached before checking all"
        " solids)"
    )
  if is_multi_solid:
    if interference_error:
      checks_not_run.extend([
          "overlaps (failed — see interference.audit_error)",
          "floating_parts (failed — see interference.audit_error)",
      ])
    elif interference_partial:
      checks_not_run.extend([
          "overlaps (partial — audit time budget reached)",
          "floating_parts (partial — audit time budget reached)",
      ])
  if not has_dfm:
    checks_not_run.append("dfm (checks=['dfm'])")
  if is_multi_solid and not has_fasteners:
    checks_not_run.append("fasteners (fasteners_json)")
  if is_multi_solid and not has_insertion_checks:
    checks_not_run.append("insertion_path (insertion_checks_json)")
  if is_multi_solid:
    if not has_enclosure:
      checks_not_run.append("enclosure (enclosure_solid_indices)")
    elif not enclosure_checked:
      checks_not_run.append("enclosure (skipped — indices not checked)")
  if not has_expected_parts:
    checks_not_run.append("expected_parts")
  if not has_visual_diff_requested:
    checks_not_run.append("visual_diff (baseline_step_path)")
  elif not visual_diff_ok:
    checks_not_run.append("visual_diff (failed — see visual_diff.error)")

  limitations = [
      "non_step_keepouts: verify virtual keep-outs in CAD/Python",
  ]
  if is_multi_solid:
    limitations.append(
        "pairwise_clearance_margins: overlaps only; measure tight gaps"
    )
  return checks_not_run, limitations


def _build_findings(
    audit: Mapping[str, Any],
    *,
    part_completion: Mapping[str, Any] | None = None,
    contact_tolerance_mm3: float = 0.0,
) -> tuple[list[dict[str, Any]], bool]:
  """Summarizes deterministic findings with triage context and `passed` bit."""
  findings: list[dict[str, Any]] = []
  solid_count = int(audit.get("solid_count") or 0)
  shell_count = int(audit.get("shell_count") or 0)
  open_shell_count = int(audit.get("open_shell_count") or 0)
  invalid_solids = list(audit.get("invalid_solid_indices") or [])
  inverted_solids = list(audit.get("inverted_solid_indices") or [])

  if solid_count == 0 and shell_count == 0:
    findings.append(
        checker_contract.contextualize_finding(
            {
                "severity": "error",
                "check": "non_empty_geometry",
                "message": "STEP file contains 0 solids and 0 shells.",
            },
            failure_class=checker_contract.FAILURE_BLATANT,
            measured=0.0,
            threshold=1.0,
            direction="invariant",
            unit="count",
            assumption_source=checker_contract.SOURCE_INVARIANT,
            interpretation_hint=(
                "Empty or stub STEP export; re-export with solid bodies"
                " included from the source CAD tool."
            ),
        )
    )
  elif solid_count == 0:
    findings.append(
        checker_contract.contextualize_finding(
            {
                "severity": "warning",
                "check": "solid_geometry",
                "message": (
                    f"STEP file contains 0 solids ({shell_count} shell(s),"
                    f" {open_shell_count} open)."
                ),
            },
            failure_class=checker_contract.FAILURE_CONTEXTUAL,
            measured=0.0,
            threshold=1.0,
            direction="contextual",
            unit="count",
            assumption_source=checker_contract.SOURCE_DEFAULT,
            interpretation_hint=(
                "Surface-only STEP file: expected for Class-A/mold reference"
                " sheets, but a modeling defect if a solid mechanical part was"
                " intended (stitch/knit shells into a solid)."
            ),
        )
    )

  if invalid_solids:
    findings.append(
        checker_contract.contextualize_finding(
            {
                "severity": "error",
                "check": "valid_solids",
                "message": (
                    f"{len(invalid_solids)} solid(s) failed BRepCheck_Analyzer:"
                    f" indices {invalid_solids[:20]}."
                ),
                "solid_indices": invalid_solids[:50],
            },
            failure_class=checker_contract.FAILURE_BLATANT,
            measured=float(len(invalid_solids)),
            threshold=0.0,
            direction="invariant",
            unit="count",
            assumption_source=checker_contract.SOURCE_INVARIANT,
            interpretation_hint=(
                "Corrupt B-Rep topology (self-intersection, unclosed wire, or"
                " degenerate face); repair the failing solid before downstream"
                " CAM/FEA."
            ),
        )
    )

  if inverted_solids:
    findings.append(
        checker_contract.contextualize_finding(
            {
                "severity": "error",
                "check": "inverted_solids",
                "message": (
                    f"{len(inverted_solids)} solid(s) have negative signed"
                    " volume (inverted face normals): indices"
                    f" {inverted_solids[:20]}."
                ),
                "solid_indices": inverted_solids[:50],
            },
            failure_class=checker_contract.FAILURE_BLATANT,
            measured=float(len(inverted_solids)),
            threshold=0.0,
            direction="invariant",
            unit="count",
            assumption_source=checker_contract.SOURCE_INVARIANT,
            interpretation_hint=(
                "Negative signed B-Rep volume means face normals point inward;"
                " reverse/re-orient the solid shell before DFM, CAM, or FEA."
            ),
        )
    )

  if open_shell_count > 0:
    findings.append(
        checker_contract.contextualize_finding(
            {
                "severity": "warning",
                "check": "closed_shells",
                "message": (
                    f"Detected {open_shell_count} open (non-watertight)"
                    " shell(s)."
                ),
            },
            failure_class=checker_contract.FAILURE_CONTEXTUAL,
            measured=float(open_shell_count),
            threshold=0.0,
            direction="contextual",
            unit="count",
            assumption_source=checker_contract.SOURCE_DEFAULT,
            interpretation_hint=(
                "Expected for intentional surface/parting sheets; defect if"
                " the part must be a watertight solid for FEA or 3D printing."
            ),
        )
    )

  inter = audit.get("interference")
  inter_map = inter if isinstance(inter, Mapping) else {}
  colliding_cnt = int(inter_map.get("colliding_pair_count") or 0)
  if colliding_cnt > 0:
    max_ov = float(inter_map.get("max_interference_volume_mm3") or 0.0)
    tol_src = (
        checker_contract.SOURCE_EXPLICIT
        if contact_tolerance_mm3 > 0.0
        else checker_contract.SOURCE_DEFAULT
    )
    if max_ov >= 10.0 or (
        contact_tolerance_mm3 > 0.0 and max_ov >= contact_tolerance_mm3 * 5.0
    ):
      ov_cls = checker_contract.FAILURE_BLATANT
      ov_hint = (
          f"Substantial solid overlap ({max_ov:.3f} mm^3) indicates real"
          " part-to-part collision; inspect colliding pairs unless this is a"
          " large intentional press-fit/thread declared via"
          " `declared_interferences_json`."
      )
    elif max_ov <= max(contact_tolerance_mm3 * 1.5, 0.05):
      ov_cls = checker_contract.FAILURE_BORDERLINE
      ov_hint = (
          f"Tiny overlap ({max_ov:.4f} mm^3) may be a tangent fillet seam,"
          " STEP tolerance sliver, or light press-fit; verify visually or raise"
          " `contact_tolerance_mm3` / declare in `declared_interferences_json`."
      )
    else:
      ov_cls = checker_contract.FAILURE_HEURISTIC
      ov_hint = (
          f"Moderate solid overlap ({max_ov:.3f} mm^3); verify mating"
          " clearances or declare intentional thread/press-fit pairs in"
          " `declared_interferences_json`."
      )
    ov_ratio = (
        round(max_ov / contact_tolerance_mm3, 4)
        if contact_tolerance_mm3 > 1e-12
        else None
    )
    findings.append(
        checker_contract.contextualize_finding(
            {
                "severity": "error",
                "check": "overlaps",
                "message": (
                    f"Detected {colliding_cnt} colliding solid pair(s) (max"
                    f" overlap {max_ov} mm^3)."
                ),
                "colliding_pairs": list(inter_map.get("colliding_pairs") or [])[
                    :20
                ],
            },
            failure_class=ov_cls,
            measured=round(max_ov, 4),
            threshold=contact_tolerance_mm3,
            direction="max",
            unit="mm3",
            margin_ratio=ov_ratio,
            assumption_key="contact_tolerance_mm3",
            assumption_source=tol_src,
            interpretation_hint=ov_hint,
        )
    )

  unmet_decl = list(inter_map.get("declared_interference_unmet") or [])
  if unmet_decl:
    findings.append(
        checker_contract.contextualize_finding(
            {
                "severity": "error",
                "check": "declared_interference_unmet",
                "message": (
                    f"{len(unmet_decl)} declared press-fit / interference"
                    " pair(s) did not exhibit expected overlap."
                ),
                "unmet_pairs": unmet_decl[:20],
            },
            failure_class=checker_contract.FAILURE_HEURISTIC,
            measured=float(len(unmet_decl)),
            threshold=0.0,
            direction="max",
            unit="count",
            assumption_source=checker_contract.SOURCE_EXPLICIT,
            interpretation_hint=(
                "A pair explicitly declared as an interference/press-fit had"
                " zero overlap (air gap or clearance); verify mating diameter"
                " or remove the declaration."
            ),
        )
    )

  disconnected = list(inter_map.get("disconnected_components") or [])
  if solid_count > 1 and not bool(
      inter_map.get("mechanically_connected", True)
  ):
    comp_cnt = int(inter_map.get("connected_component_count") or 0)
    findings.append(
        checker_contract.contextualize_finding(
            {
                "severity": "error",
                "check": "floating_parts",
                "message": (
                    "Assembly is not mechanically connected:"
                    f" {comp_cnt} disconnected component(s)."
                ),
                "disconnected_components": disconnected[:20],
            },
            failure_class=checker_contract.FAILURE_CONTEXTUAL,
            measured=float(comp_cnt),
            threshold=1.0,
            direction="contextual",
            unit="count",
            assumption_key="mechanically_connected",
            assumption_source=checker_contract.SOURCE_DEFAULT,
            interpretation_hint=(
                "Defect on a bolted/mated single mechanism (floating part),"
                " but expected on exploded views, air-gapped rotors/magnets,"
                " or multi-part fabrication kits."
            ),
        )
    )

  protruding = list(inter_map.get("protruding_solids") or [])
  if bool(inter_map.get("enclosure_containment_checked")) and protruding:
    findings.append(
        checker_contract.contextualize_finding(
            {
                "severity": "error",
                "check": "enclosure_containment",
                "message": (
                    f"{len(protruding)} solid(s) protrude outside the specified"
                    " enclosure."
                ),
                "protruding_solids": protruding[:20],
            },
            failure_class=checker_contract.FAILURE_HEURISTIC,
            measured=float(len(protruding)),
            threshold=0.0,
            direction="max",
            unit="count",
            assumption_source=checker_contract.SOURCE_EXPLICIT,
            interpretation_hint=(
                "Internal components extend outside the declared enclosure"
                " bounding solid; verify whether connectors/shafts are"
                " intentionally protruding."
            ),
        )
    )

  if part_completion is not None and (
      str(part_completion.get("completion_status") or "") != "complete"
  ):
    missing = list(part_completion.get("missing_parts") or [])
    findings.append(
        checker_contract.contextualize_finding(
            {
                "severity": "error",
                "check": "expected_parts",
                "message": (
                    f"Missing {len(missing)} expected part(s): {missing[:20]}."
                ),
                "missing_parts": missing,
            },
            failure_class=checker_contract.FAILURE_BLATANT,
            measured=float(len(missing)),
            threshold=0.0,
            direction="invariant",
            unit="count",
            assumption_source=checker_contract.SOURCE_EXPLICIT,
            interpretation_hint=(
                "Declared required part names were absent from the STEP"
                " export; verify solid naming or missing sub-assembly export."
            ),
        )
    )

  if bool(inter_map.get("partial_audit")) or bool(
      audit.get("validity_partial")
  ):
    raw_inter_warn = str(inter_map.get("warning") or "").strip()
    if raw_inter_warn and ". Exported STEP" in raw_inter_warn:
      raw_inter_warn = raw_inter_warn.split(". Exported STEP", 1)[0].strip()
      if raw_inter_warn and not raw_inter_warn.endswith("."):
        raw_inter_warn += "."
    if raw_inter_warn and bool(audit.get("validity_partial")):
      if "validat" not in raw_inter_warn.lower():
        raw_inter_warn += (
            " Solid B-Rep validity checking was also truncated on time budget."
        )
    elif not raw_inter_warn:
      raw_inter_warn = (
          "Check reached its time budget before auditing every solid/pair."
      )
    findings.append(
        checker_contract.contextualize_finding(
            {
                "severity": "warning",
                "check": "time_budget",
                "message": raw_inter_warn,
            },
            failure_class=checker_contract.FAILURE_CONTEXTUAL,
            direction="contextual",
            assumption_key="timeout_s",
            assumption_source=checker_contract.SOURCE_DEFAULT,
            interpretation_hint=(
                "Audit truncated on time budget rather than finding bad"
                " geometry; re-run with higher `timeout_s` (up to 180s), pass"
                " `check_solid_validity=False` to devote the full budget to"
                " geometry/interference checks, or use `gemcad_query_model_db`"
                " for read-only solid/bbox queries."
            ),
        )
    )

  if inter_map.get("audit_error"):
    findings.append(
        checker_contract.contextualize_finding(
            {
                "severity": "error",
                "check": "interference_audit",
                "message": str(inter_map["audit_error"]),
            },
            failure_class=checker_contract.FAILURE_BLATANT,
            direction="invariant",
            assumption_source=checker_contract.SOURCE_INVARIANT,
            interpretation_hint=(
                "OpenCASCADE interference audit raised an error; inspect the"
                " STEP geometry for corrupt B-Rep faces."
            ),
        )
    )

  has_error = any(f.get("severity") == "error" for f in findings)
  passed = (
      not has_error
      and solid_count > 0
      and not bool(inter_map.get("partial_audit"))
      and not bool(audit.get("validity_partial"))
  )
  return findings, passed


_DEFAULT_STEP_CHECK_ALIASES: frozenset[str] = frozenset({
    "brep",
    "b-rep",
    "validity",
    "overlap",
    "interference",
    "default",
})


def _parse_dfm_checks(
    raw_checks: Sequence[str] | str | None,
) -> tuple[str, ...]:
  """Parses optional DFM check tokens; returns `()` when omitted."""
  if raw_checks is None:
    return ()
  if isinstance(raw_checks, str):
    tokens = [
        tok.strip().lower() for tok in raw_checks.split(",") if tok.strip()
    ]
  elif isinstance(raw_checks, Sequence):
    tokens = [
        str(tok).strip().lower() for tok in raw_checks if str(tok).strip()
    ]
  else:
    raise ValueError(
        "`checks` must be a list of strings or comma-separated str."
    )
  if not tokens:
    return ()
  resolved: list[str] = []
  allowed = (
      cad_dfm.SUPPORTED_DFM_CHECKS
      | {"dfm", "all"}
      | _DEFAULT_STEP_CHECK_ALIASES
  )
  for tok in tokens:
    if tok not in allowed:
      raise ValueError(
          f"Unknown check {tok!r}; expected one of: {sorted(allowed)}."
      )
    if tok in _DEFAULT_STEP_CHECK_ALIASES:
      continue
    if tok in ("dfm", "all"):
      for item in ("wall_thickness", "overhangs", "sharp_slivers"):
        if item not in resolved:
          resolved.append(item)
    elif tok not in resolved:
      resolved.append(tok)
  return tuple(resolved)


def _parse_print_up(
    raw_print_up: Sequence[float] | str | None,
) -> tuple[float, float, float]:
  """Parses optional build-up vector `[x, y, z]` or axis shorthand (`'+z'`)."""
  if raw_print_up is None or (
      isinstance(raw_print_up, str) and not raw_print_up.strip()
  ):
    return (0.0, 0.0, 1.0)
  if isinstance(raw_print_up, str):
    tok = raw_print_up.strip().lower()
    if tok in _INSERTION_AXIS_MAP:
      return _INSERTION_AXIS_MAP[tok]
    parts = [p.strip() for p in tok.split(",") if p.strip()]
  elif isinstance(raw_print_up, Sequence):
    parts = list(raw_print_up)
  else:
    raise ValueError(
        "`print_up` must be an axis shorthand ('+x'/'-x'/'+y'/'-y'/'+z'/'-z'),"
        " 3-number list, or 'x,y,z' string."
    )
  if len(parts) != 3:
    raise ValueError(
        "`print_up` must be an axis shorthand or 3 components, got"
        f" {raw_print_up!r}."
    )
  vals = tuple(float(v) for v in parts)
  if not all(math.isfinite(v) for v in vals):
    raise ValueError(f"`print_up` must be finite, got {raw_print_up!r}.")
  norm = math.sqrt(vals[0] ** 2 + vals[1] ** 2 + vals[2] ** 2)
  if norm <= 1e-12:
    raise ValueError("`print_up` must be a non-zero vector.")
  return (vals[0] / norm, vals[1] / norm, vals[2] / norm)


def _parse_insertion_axis(raw_axis: Any) -> tuple[float, float, float]:
  """Parses an insertion/extraction axis shorthand ('+z') or 3-vector."""
  if isinstance(raw_axis, str):
    tok = raw_axis.strip().lower()
    if tok in _INSERTION_AXIS_MAP:
      return _INSERTION_AXIS_MAP[tok]
    parts = [p.strip() for p in tok.split(",") if p.strip()]
    if len(parts) == 3:
      try:
        vals = tuple(float(v) for v in parts)
      except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(
            f"Invalid insertion `axis` {raw_axis!r}: {exc}"
        ) from exc
    else:
      raise ValueError(
          f"Invalid insertion `axis` {raw_axis!r}; expected '+x'/'-x'/'+y'/"
          "'-y'/'+z'/'-z' or [dx, dy, dz]."
      )
  elif isinstance(raw_axis, Sequence) and not isinstance(
      raw_axis, (bytes, bytearray)
  ):
    if len(raw_axis) != 3:
      raise ValueError(
          f"Insertion `axis` vector must have 3 elements, got {raw_axis!r}."
      )
    if any(isinstance(v, bool) for v in raw_axis):
      raise ValueError(
          f"Insertion `axis` components must be numeric, got {raw_axis!r}."
      )
    try:
      vals = tuple(float(v) for v in raw_axis)
    except (TypeError, ValueError, OverflowError) as exc:
      raise ValueError(f"Invalid insertion `axis` {raw_axis!r}: {exc}") from exc
  else:
    raise ValueError(
        f"Invalid insertion `axis` {raw_axis!r}; expected '+z' or [dx, dy, dz]."
    )
  if not all(math.isfinite(v) for v in vals):
    raise ValueError(f"Insertion `axis` must be finite, got {raw_axis!r}.")
  norm = math.sqrt(vals[0] ** 2 + vals[1] ** 2 + vals[2] ** 2)
  if norm <= 1e-12:
    raise ValueError("Insertion `axis` must be a non-zero vector.")
  return (vals[0] / norm, vals[1] / norm, vals[2] / norm)


def _parse_insertion_checks_json(
    raw_insertion: Any,
) -> list[dict[str, Any]]:
  """Parses optional `insertion_checks_json` specs for swept path checks."""
  if raw_insertion is None:
    return []
  if isinstance(raw_insertion, str):
    txt = raw_insertion.strip()
    if not txt:
      return []
    try:
      loaded = json.loads(txt)
    except ValueError as exc:
      raise ValueError(f"Invalid `insertion_checks_json`: {exc}") from exc
  elif isinstance(raw_insertion, Mapping):
    loaded = [dict(raw_insertion)]
  elif isinstance(raw_insertion, Sequence) and not isinstance(
      raw_insertion, (bytes, bytearray)
  ):
    loaded = list(raw_insertion)
  else:
    raise ValueError(
        "`insertion_checks_json` must be a JSON array of insertion check specs."
    )
  if isinstance(loaded, Mapping):
    loaded = [loaded]
  if not isinstance(loaded, list):
    raise ValueError(
        "`insertion_checks_json` must decode to a JSON array or object."
    )
  specs: list[dict[str, Any]] = []
  for idx, item in enumerate(loaded):
    if not isinstance(item, Mapping):
      raise ValueError(f"insertion_checks[{idx}] must be a JSON object.")
    solid_ref = item.get("solid")
    if solid_ref is None:
      solid_ref = item.get("solid_index")
    if solid_ref is None:
      solid_ref = item.get("part")
    if solid_ref is None or isinstance(solid_ref, bool):
      raise ValueError(
          f"insertion_checks[{idx}] requires `solid` (0-based int index or"
          " name substring)."
      )
    if isinstance(solid_ref, int):
      if solid_ref < 0:
        raise ValueError(f"insertion_checks[{idx}].solid must be >= 0.")
      norm_solid: int | str = solid_ref
    elif isinstance(solid_ref, str) and solid_ref.strip():
      norm_solid = solid_ref.strip()
    else:
      raise ValueError(
          f"insertion_checks[{idx}].solid must be a non-negative int or"
          " non-empty string."
      )
    raw_axis = item.get("axis")
    if raw_axis is None:
      raw_axis = item.get("direction")
    if raw_axis is None:
      raw_axis = item.get("insertion_axis")
    if raw_axis is None:
      raise ValueError(
          f"insertion_checks[{idx}] requires `axis` (e.g. '+z' or [0, 0, 1])."
      )
    axis_vec = _parse_insertion_axis(raw_axis)
    raw_against = item.get("against")
    if raw_against is None:
      raw_against = item.get("against_solids")
    if raw_against is None:
      raw_against = item.get("obstacles")
    against_list: list[int | str] = []
    if raw_against is not None:
      if isinstance(raw_against, (int, str)) and not isinstance(
          raw_against, bool
      ):
        raw_against = [raw_against]
      if not isinstance(raw_against, Sequence) or isinstance(
          raw_against, (bytes, bytearray)
      ):
        raise ValueError(
            f"insertion_checks[{idx}].against must be a list of solid indices"
            " or names."
        )
      for ob in raw_against:
        if isinstance(ob, bool) or not isinstance(ob, (int, str)):
          raise ValueError(
              f"insertion_checks[{idx}].against entries must be int or str."
          )
        if isinstance(ob, int):
          if ob < 0:
            raise ValueError(
                f"insertion_checks[{idx}].against index must be >= 0."
            )
          against_list.append(ob)
        elif ob.strip():
          against_list.append(ob.strip())
    raw_travel = item.get("max_travel_mm")
    max_travel_mm: float | None = None
    if raw_travel is not None:
      if isinstance(raw_travel, bool) or not isinstance(
          raw_travel, (int, float, str)
      ):
        raise ValueError(
            f"insertion_checks[{idx}].max_travel_mm must be a positive number."
        )
      try:
        max_travel_mm = float(raw_travel)
      except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(
            f"insertion_checks[{idx}].max_travel_mm must be a positive number."
        ) from exc
      if not math.isfinite(max_travel_mm) or max_travel_mm <= 0.0:
        raise ValueError(f"insertion_checks[{idx}].max_travel_mm must be > 0.")
    raw_steps = item.get("steps", _DEFAULT_INSERTION_STEPS)
    if (
        raw_steps is None
        or isinstance(raw_steps, bool)
        or not isinstance(raw_steps, (int, float, str))
    ):
      raise ValueError(f"insertion_checks[{idx}].steps must be an integer.")
    if isinstance(raw_steps, float) and not math.isfinite(raw_steps):
      raise ValueError(f"insertion_checks[{idx}].steps must be finite.")
    try:
      steps = int(raw_steps)
    except (TypeError, ValueError, OverflowError) as exc:
      raise ValueError(
          f"insertion_checks[{idx}].steps must be an integer."
      ) from exc
    if steps < _MIN_INSERTION_STEPS or steps > _MAX_INSERTION_STEPS:
      raise ValueError(
          f"insertion_checks[{idx}].steps must be in"
          f" [{_MIN_INSERTION_STEPS}, {_MAX_INSERTION_STEPS}], got {steps}."
      )
    specs.append({
        "solid": norm_solid,
        "axis": [round(c, 6) for c in axis_vec],
        "axis_label": str(raw_axis),
        "against": against_list,
        "max_travel_mm": max_travel_mm,
        "steps": steps,
    })
  return specs


def _build_occt_step_check_script(
    *,
    step_path: str,
    cache_dir: str,
    audit_src: str,
    declared: Sequence[Mapping[str, Any]],
    contact_tolerance_mm3: float,
    enclosure_solid_indices: Sequence[int] | None,
    check_solid_validity: bool,
    extract_meshes: bool,
    extract_sheet_metal_bends: bool = False,
    priority_part_names: Sequence[str] = (),
    insertion_checks: Sequence[Mapping[str, Any]] = (),
    insertion_overlap_tol_mm3: float = _DEFAULT_INSERTION_OVERLAP_TOL_MM3,
    timeout_s: float,
    output_json_path: str,
) -> str:
  """Builds the self-contained OpenCASCADE Python driver for `check_step_file`."""
  enc_list = (
      list(enclosure_solid_indices)
      if enclosure_solid_indices is not None
      else None
  )
  declared_list = [dict(item) for item in declared]
  priority_names_low = sorted(
      {str(n).strip().lower() for n in priority_part_names if str(n).strip()}
  )
  insertion_list = [dict(item) for item in insertion_checks]
  insertion_tol = max(0.0, float(insertion_overlap_tol_mm3))
  # Reserve bounded headroom inside subprocess for I/O and host checks.
  if extract_meshes:
    inner_budget_s = round(max(1.0, float(timeout_s) * 0.62), 3)
  else:
    headroom_s = min(12.0, max(2.0, float(timeout_s) * 0.20))
    inner_budget_s = round(max(1.0, float(timeout_s) - headroom_s), 3)
  return script_loader.render_python_script(
      "occt_step_check_driver.py",
      config={
          "step_path": step_path,
          "cache_dir": cache_dir,
          "output_json_path": output_json_path,
          "check_solid_validity": bool(check_solid_validity),
          "inner_budget_s": inner_budget_s,
          "max_reported_solids": _MAX_REPORTED_SOLIDS,
          "max_dfm_solids": _MAX_DFM_SOLIDS,
          "extract_meshes": bool(extract_meshes),
          "extract_sheet_metal_bends": bool(extract_sheet_metal_bends),
          "declared": declared_list,
          "contact_tolerance_mm3": float(contact_tolerance_mm3),
          "enclosure_solid_indices": enc_list,
          "priority_part_names_low": priority_names_low,
          "insertion_checks": insertion_list,
          "insertion_overlap_tol_mm3": insertion_tol,
      },
      subdir="cad_checks",
      anchor_file=__file__,
      preamble_sources=(
          audit_src,
          occt_cache.OCCT_CACHE_AND_BBOX_HELPERS_SRC,
      ),
  )


def _compact_interference_payload(
    inter: Mapping[str, Any],
) -> dict[str, Any]:
  """Trims empty lists and zero-count noise from inline interference output."""
  compact: dict[str, Any] = {}
  for key, val in inter.items():
    if isinstance(val, list) and not val:
      continue
    if val is None and key in ("enclosure_bbox_mm",):
      continue
    compact[key] = val
  return compact


def _compact_solids_payload(
    solids: Sequence[Mapping[str, Any]],
    *,
    invalid_indices: Sequence[int],
    inter: Mapping[str, Any],
    limit: int = _MAX_INLINE_SOLIDS,
) -> tuple[list[dict[str, Any]], int]:
  """Caps inline solids list while prioritizing invalid or colliding solids."""
  if len(solids) <= limit:
    return ([dict(s) for s in solids], 0)
  priority_idx: set[int] = {int(i) for i in invalid_indices}
  for pair in inter.get("colliding_pairs") or ():
    if isinstance(pair, Mapping):
      for k in ("solid_a_index", "solid_b_index", "a", "b"):
        if pair.get(k) is not None:
          priority_idx.add(int(pair[k]))
  for prot in inter.get("protruding_solids") or ():
    if isinstance(prot, Mapping) and prot.get("solid_index") is not None:
      priority_idx.add(int(prot["solid_index"]))
  selected: list[dict[str, Any]] = []
  selected_indices: set[int] = set()
  for entry in solids:
    idx = int(entry.get("index", -1))
    if idx in priority_idx and len(selected) < limit:
      selected.append(dict(entry))
      selected_indices.add(idx)
  for entry in solids:
    if len(selected) >= limit:
      break
    idx = int(entry.get("index", -1))
    if idx not in selected_indices:
      selected.append(dict(entry))
      selected_indices.add(idx)
  selected.sort(key=lambda s: int(s.get("index", 0)))
  return (selected, max(0, len(solids) - len(selected)))


def _compact_assumptions_payload(
    active_assumptions: Mapping[str, Any],
    findings: Sequence[Mapping[str, Any]],
    *,
    include_prose: bool = False,
) -> dict[str, Any]:
  """Compacts untouched default assumptions so responses stay inline."""
  if include_prose:
    return {
        sec: dict(entries) if isinstance(entries, Mapping) else entries
        for sec, entries in active_assumptions.items()
    }
  referenced_keys: set[str] = set()
  for item in findings:
    if not isinstance(item, Mapping):
      continue
    ev = item.get("evidence")
    if isinstance(ev, Mapping) and ev.get("assumption_key"):
      referenced_keys.add(str(ev["assumption_key"]))
  compact: dict[str, Any] = {}
  for sec, entries in active_assumptions.items():
    if not isinstance(entries, Mapping):
      compact[sec] = entries
      continue
    sec_out: dict[str, Any] = {}
    for a_key, spec in entries.items():
      if not isinstance(spec, Mapping):
        sec_out[a_key] = spec
        continue
      full_key = f"{sec}.{a_key}"
      keep_full = (
          a_key in referenced_keys
          or full_key in referenced_keys
          or (
              spec.get("source") == checker_contract.SOURCE_EXPLICIT
              and full_key not in _NON_THRESHOLD_OVERRIDE_KEYS
          )
      )
      if keep_full:
        sec_out[a_key] = dict(spec)
      else:
        entry: dict[str, Any] = {
            "value": spec.get("value"),
            "default": spec.get("default"),
            "source": spec.get("source"),
        }
        if spec.get("unit"):
          entry["unit"] = spec.get("unit")
        sec_out[a_key] = entry
    compact[sec] = sec_out
  return compact


def _parse_fasteners_json(raw_json: str) -> list[dict[str, Any]]:
  """Parses optional `fasteners_json` array into validated dicts."""
  txt = str(raw_json or "").strip()
  if not txt:
    return []
  try:
    parsed = json.loads(txt)
  except ValueError as exc:
    raise ValueError(f"Invalid `fasteners_json`: {exc}") from exc
  if not isinstance(parsed, list) or not all(
      isinstance(item, Mapping) for item in parsed
  ):
    raise ValueError("`fasteners_json` must be a JSON array of objects.")
  return [dict(item) for item in parsed]


def _parse_optional_positive_float(raw: Any, name: str) -> float | None:
  """Parses an optional finite positive float override, or returns None."""
  if raw is None or (isinstance(raw, str) and not raw.strip()):
    return None
  if isinstance(raw, bool):
    raise ValueError(f"`{name}` must be a positive number, got {raw!r}.")
  try:
    val = float(raw)
  except (TypeError, ValueError) as exc:
    raise ValueError(
        f"`{name}` must be a positive number, got {raw!r}."
    ) from exc
  if not math.isfinite(val) or val <= 0.0:
    raise ValueError(f"`{name}` must be finite and > 0, got {raw!r}.")
  return val


def _parse_optional_non_negative_float(raw: Any, name: str) -> float | None:
  """Parses an optional finite non-negative float override, or returns None."""
  if raw is None or (isinstance(raw, str) and not raw.strip()):
    return None
  if isinstance(raw, bool):
    raise ValueError(f"`{name}` must be a non-negative number, got {raw!r}.")
  try:
    val = float(raw)
  except (TypeError, ValueError) as exc:
    raise ValueError(
        f"`{name}` must be a non-negative number, got {raw!r}."
    ) from exc
  if not math.isfinite(val) or val < 0.0:
    raise ValueError(f"`{name}` must be finite and >= 0, got {raw!r}.")
  return val


def _parse_declared_support_zones(
    raw_zones: Any,
) -> list[dict[str, list[float]]]:
  """Parses optional `declared_support_zones` AABB dicts."""
  if raw_zones is None:
    return []
  if not isinstance(raw_zones, Sequence) or isinstance(
      raw_zones, (str, bytes, bytearray)
  ):
    raise ValueError(
        "`declared_support_zones` must be a list of {'bbox_mm': [6 numbers]}."
    )
  zones: list[dict[str, list[float]]] = []
  for idx, zone in enumerate(raw_zones):
    if not isinstance(zone, Mapping):
      raise ValueError(
          f"`declared_support_zones[{idx}]` must be an object with `bbox_mm`."
      )
    raw_bb = zone.get("bbox_mm")
    if (
        not isinstance(raw_bb, Sequence)
        or isinstance(raw_bb, (str, bytes, bytearray))
        or len(raw_bb) != 6
        or any(isinstance(v, bool) for v in raw_bb)
    ):
      raise ValueError(
          f"`declared_support_zones[{idx}].bbox_mm` must have 6 numeric values."
      )
    try:
      vals = [float(v) for v in raw_bb]
    except (TypeError, ValueError) as exc:
      raise ValueError(
          f"`declared_support_zones[{idx}].bbox_mm` must be numeric."
      ) from exc
    if not all(math.isfinite(v) for v in vals):
      raise ValueError(
          f"`declared_support_zones[{idx}].bbox_mm` values must be finite."
      )
    zones.append({"bbox_mm": vals})
  return zones


def _parse_assumptions_json(raw_json: str) -> dict[str, Any]:
  """Parses optional `assumptions_json` object into a validated dict."""
  txt = str(raw_json or "").strip()
  if not txt:
    return {}
  try:
    parsed = json.loads(txt)
  except ValueError as exc:
    raise ValueError(f"Invalid `assumptions_json`: {exc}") from exc
  if not isinstance(parsed, Mapping):
    raise ValueError("`assumptions_json` must be a JSON object.")
  return dict(parsed)


def _attach_partial_checkpoint_fields(
    target_res: dict[str, Any],
    partial_summary: Mapping[str, Any] | None,
) -> None:
  """Attaches compact partial OpenCASCADE checkpoint metrics onto a response."""
  if not isinstance(partial_summary, Mapping) or not partial_summary:
    return
  target_res["partial_audit"] = True
  target_res["partial_summary"] = dict(partial_summary)
  for ck_key in (
      "checkpoint_phase",
      "cache_hit",
      "solid_count",
      "solids_processed",
      "shell_count",
      "open_shell_count",
      "valid_solid_count",
      "invalid_solid_count",
      "invalid_solid_indices",
      "inverted_solid_indices",
      "validity_checked_count",
      "validity_partial",
      "total_volume_mm3",
      "bbox_mm",
      "dimensions_mm",
      "colliding_pair_count",
  ):
    if ck_key in partial_summary and partial_summary[ck_key] is not None:
      target_res[ck_key] = partial_summary[ck_key]
  raw_solids = partial_summary.get("solids")
  if isinstance(raw_solids, list) and raw_solids:
    compacted, omitted = _compact_solids_payload(
        raw_solids,
        invalid_indices=list(
            partial_summary.get("invalid_solid_indices") or ()
        ),
        inter={},
    )
    target_res["solids"] = compacted
    if omitted > 0:
      target_res["solids_omitted_count"] = omitted


def _build_step_timeout_payload(
    *,
    resolved: str,
    step_size_bytes: int,
    eff_timeout_s: float,
    elapsed_s: float,
    partial_summary: Mapping[str, Any] | None,
    baseline_step_path: str = "",
) -> dict[str, Any]:
  """Builds the structured timeout error response for `gemcad_check_step`."""
  timeout_res: dict[str, Any] = {
      "status": "error",
      "ok": False,
      "passed": False,
      "verification_ran": False,
      "error_code": "step_check_timeout",
      "file_path": resolved,
      "file_size_bytes": step_size_bytes,
      "timeout_s": eff_timeout_s,
      "elapsed_s": round(elapsed_s, 3),
      "error": (
          f"`gemcad_check_step` timed out after {eff_timeout_s:.1f}s on"
          f" {resolved!r}."
      ),
      "remediation": (
          "Retry with a higher `timeout_s` (up to 180s), set"
          " `check_solid_validity=False` on very large assemblies, or"
          " inspect component counts first via"
          " `gemcad_query_model_db(file_path=..., detail_level='summary')`."
      ),
  }
  base_step = str(baseline_step_path or "").strip()
  if base_step:
    timeout_res["baseline_step_path"] = base_step
    timeout_res["parity_verified"] = False
    timeout_res["do_not_claim_parity"] = True
  _attach_partial_checkpoint_fields(timeout_res, partial_summary)
  return timeout_res


def _build_step_in_progress_payload(
    *,
    job_id: str,
    resolved: str,
    step_size_bytes: int,
    eff_timeout_s: float,
    elapsed_s: float,
    partial_summary: Mapping[str, Any] | None,
    sync_wait_s: float | None = None,
) -> dict[str, Any]:
  """Builds a non-error resumable `in_progress` payload for a live STEP job."""
  in_prog: dict[str, Any] = {
      "status": "in_progress",
      "ok": True,
      "running": True,
      "job_id": job_id,
      "file_path": resolved,
      "file_size_bytes": step_size_bytes,
      "timeout_s": eff_timeout_s,
      "elapsed_s": round(elapsed_s, 3),
      "recommended_poll_after_s": 5,
      "poll_hint": (
          f"Call `gemcad_check_step(job_id={job_id!r})` in ~5s to collect the"
          " completed B-Rep check without restarting OpenCASCADE parsing."
      ),
  }
  if sync_wait_s is not None:
    in_prog["sync_wait_s"] = round(float(sync_wait_s), 1)
  _attach_partial_checkpoint_fields(in_prog, partial_summary)
  return in_prog


def check_step_file(
    file_path: str,
    *,
    expected_parts: Sequence[str] | str | None = None,
    enclosure_solid_indices: Sequence[int] | str | None = None,
    declared_interferences_json: str = "",
    contact_tolerance_mm3: Any = 0.0,
    check_solid_validity: bool = True,
    checks: Sequence[str] | str | None = None,
    process: str = "general",
    material: str = "",
    min_wall_mm: float | None = None,
    max_wall_mm: float | None = None,
    max_overhang_deg: float | None = None,
    print_up: Sequence[float] | str | None = None,
    baseline_step_path: str = "",
    fasteners_json: str = "",
    insertion_checks_json: str = "",
    assumptions_json: str = "",
    describe_assumptions: bool = False,
    timeout_s: float | None = None,
    sync_wait_s: float | None = None,
    job_id: str = "",
    background_on_timeout: bool = True,
    _recovered_raw_audit: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Runs bounded OpenCASCADE validity, overlap, and assembly checks on a STEP file."""
  t_start = _unbiased_working_clock_s()
  active_job_id = ""
  clean_job_id = str(job_id or "").strip()
  raw_path = str(file_path or "").strip()

  if clean_job_id and not raw_path and _recovered_raw_audit is None:
    with _STEP_JOBS_LOCK:
      reaped_jobs = _reap_expired_step_jobs_unlocked(t_start)
      tracked_job = _ACTIVE_STEP_JOBS.get(clean_job_id)
      fin_job = (
          None
          if tracked_job is not None
          else _FINALIZING_STEP_JOBS.get(clean_job_id)
      )
    _cleanup_removed_step_jobs(reaped_jobs)
    if tracked_job is not None and bool(tracked_job.file_path):
      replay_kwargs = _filter_step_replay_kwargs(
          tracked_job.call_kwargs,
          tracked_job.file_path,
          timeout_s=timeout_s,
      )
      return check_step_file(
          **replay_kwargs,
          job_id=clean_job_id,
          background_on_timeout=background_on_timeout,
      )
    if fin_job is not None:
      wait_s = min(_clamp_timeout_s(timeout_s), 15.0)
      waited_res = _wait_for_finalizing_step_job(fin_job, wait_s=wait_s)
      if waited_res is not None:
        return waited_res
    completed_hit = _lookup_completed_step_result(clean_job_id, t_start)
    if completed_hit is not None:
      return completed_hit
    disk_recovered = _recover_step_job_from_disk(
        clean_job_id, timeout_s=timeout_s
    )
    if disk_recovered is not None:
      return disk_recovered
    return {
        "status": "error",
        "ok": False,
        "passed": False,
        "verification_ran": False,
        "error_code": "step_check_job_not_found",
        "job_id": clean_job_id,
        "error": (
            f"Background STEP check job {clean_job_id!r} was not found or"
            " has expired."
        ),
        "remediation": (
            "Re-run `gemcad_check_step(file_path=...)` to start a fresh"
            " STEP check."
        ),
    }
  if describe_assumptions and not raw_path:
    return {
        "status": "ok",
        "ok": True,
        "assumptions_catalog": checker_contract.describe_checker_assumptions(
            "all"
        ),
    }
  if not raw_path:
    return {
        "status": "error",
        "ok": False,
        "passed": False,
        "error_code": "invalid_arguments",
        "error": "`file_path` is required and must point to a .step/.stp file.",
    }

  resolved = os.path.abspath(os.path.expanduser(raw_path))
  if not os.path.isfile(resolved):
    if os.name != "nt" and _looks_like_windows_path(raw_path):
      remediation = (
          f"{raw_path!r} is a Windows path, whereas `gemcad_check_step`"
          " inspects STEP files on the local filesystem. Export or copy the"
          " STEP file to Linux first (e.g. via `nx_export_step_and_stl`,"
          " `sw_export_release_package`, or `creo_export_release_package`)."
      )
    else:
      remediation = (
          f"Verify that {raw_path!r} exists on disk and pass an absolute path."
      )
    return {
        "status": "error",
        "ok": False,
        "passed": False,
        "error_code": "file_not_found",
        "file_path": raw_path,
        "error": f"STEP file not found: {raw_path!r}",
        "remediation": remediation,
    }

  try:
    with open(resolved, "rb") as step_f:
      head = step_f.read(1024)
  except OSError as exc:
    return {
        "status": "error",
        "ok": False,
        "passed": False,
        "error_code": "file_unreadable",
        "file_path": resolved,
        "error": f"Failed to read STEP file {resolved!r}: {exc}",
    }
  if b"ISO-10303-21" not in head:
    return {
        "status": "error",
        "ok": False,
        "passed": False,
        "error_code": "invalid_step_file",
        "file_path": resolved,
        "error": (
            f"File {resolved!r} does not contain an ISO-10303-21 STEP header."
        ),
        "remediation": "Export a valid ISO-10303 AP214/AP242 .step/.stp file.",
    }

  os_mod = _load_opensource_tools_module()
  try:
    parsed_enc = os_mod._parse_enclosure_solid_indices(  # pylint: disable=protected-access
        enclosure_solid_indices
    )
    parsed_exp = os_mod._parse_expected_parts(expected_parts)  # pylint: disable=protected-access
    parsed_decl = os_mod.parse_declared_interferences(
        str(declared_interferences_json or "")
    )
    parsed_dfm_checks = _parse_dfm_checks(checks)
    raw_check_tokens = (
        [t.strip().lower() for t in checks.split(",") if t.strip()]
        if isinstance(checks, str)
        else [str(t).strip().lower() for t in checks or () if str(t).strip()]
    )
    explicit_sliver_request = "sharp_slivers" in raw_check_tokens
    parsed_print_up = _parse_print_up(print_up)
    parsed_fasteners = _parse_fasteners_json(fasteners_json)
    parsed_insertion_checks = _parse_insertion_checks_json(
        insertion_checks_json
    )
    parsed_assumptions = _parse_assumptions_json(assumptions_json)
    raw_min_wall = (
        min_wall_mm
        if min_wall_mm is not None
        else parsed_assumptions.get("min_wall_mm")
    )
    raw_max_wall = (
        max_wall_mm
        if max_wall_mm is not None
        else parsed_assumptions.get("max_wall_mm")
    )
    raw_max_overhang = (
        max_overhang_deg
        if max_overhang_deg is not None
        else parsed_assumptions.get("max_overhang_deg")
    )
    eff_min_wall_mm = _parse_optional_positive_float(
        raw_min_wall, "min_wall_mm"
    )
    eff_max_wall_mm = _parse_optional_positive_float(
        raw_max_wall, "max_wall_mm"
    )
    eff_max_overhang_deg = _parse_optional_positive_float(
        raw_max_overhang, "max_overhang_deg"
    )
    if eff_max_overhang_deg is not None and eff_max_overhang_deg >= 90.0:
      raise ValueError(
          "`max_overhang_deg` must be in (0, 90), got"
          f" {eff_max_overhang_deg!r}."
      )
    eff_max_overhang_frac = _parse_optional_positive_float(
        parsed_assumptions.get("max_overhang_fraction"),
        "max_overhang_fraction",
    )
    if eff_max_overhang_frac is not None and eff_max_overhang_frac > 1.0:
      raise ValueError(
          "`max_overhang_fraction` must be in (0, 1], got"
          f" {eff_max_overhang_frac!r}."
      )
    eff_min_wedge_deg = _parse_optional_positive_float(
        parsed_assumptions.get("min_wedge_angle_deg"), "min_wedge_angle_deg"
    )
    eff_sheet_spread = _parse_optional_positive_float(
        parsed_assumptions.get("sheet_metal_max_gauge_spread"),
        "sheet_metal_max_gauge_spread",
    )
    eff_wall_samples: int | None = None
    if parsed_assumptions.get("wall_samples") is not None:
      raw_ws = parsed_assumptions["wall_samples"]
      if isinstance(raw_ws, bool) or not isinstance(raw_ws, (int, float, str)):
        raise ValueError("`wall_samples` must be an integer >= 10.")
      try:
        if isinstance(raw_ws, float) and not math.isfinite(raw_ws):
          raise ValueError("`wall_samples` must be finite.")
        ws_int = int(raw_ws)
      except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("`wall_samples` must be an integer >= 10.") from exc
      if ws_int < 10:
        raise ValueError("`wall_samples` must be an integer >= 10.")
      eff_wall_samples = min(5000, ws_int)
    eff_min_wall_cov = _parse_optional_positive_float(
        parsed_assumptions.get("min_wall_ray_coverage"),
        "min_wall_ray_coverage",
    )
    if eff_min_wall_cov is not None and eff_min_wall_cov > 1.0:
      raise ValueError(
          "`min_wall_ray_coverage` must be in (0, 1], got"
          f" {eff_min_wall_cov!r}."
      )
    eff_min_sig_vol = _parse_optional_positive_float(
        parsed_assumptions.get("min_significant_volume_mm3"),
        "min_significant_volume_mm3",
    )
    eff_nozzle_width_mm = _parse_optional_positive_float(
        parsed_assumptions.get("nozzle_width_mm"), "nozzle_width_mm"
    )
    eff_declared_support_zones = _parse_declared_support_zones(
        parsed_assumptions.get("declared_support_zones")
    )
    _parse_optional_non_negative_float(
        parsed_assumptions.get("min_head_radial_clearance_mm"),
        "min_head_radial_clearance_mm",
    )
    _parse_optional_positive_float(
        parsed_assumptions.get("min_engagement_factor"),
        "min_engagement_factor",
    )
    _parse_optional_non_negative_float(
        parsed_assumptions.get("min_bottoming_margin_mm"),
        "min_bottoming_margin_mm",
    )
    raw_ins_tol = parsed_assumptions.get("insertion_overlap_tol_mm3")
    eff_insertion_tol_explicit = _parse_optional_positive_float(
        raw_ins_tol, "insertion_overlap_tol_mm3"
    )
    ignored_assumption_keys = sorted(
        k for k in parsed_assumptions if k not in _SUPPORTED_ASSUMPTION_KEYS
    )
    resolved_profile: process_profiles.ProcessProfile | None = None
    if parsed_dfm_checks:
      resolved_profile = process_profiles.resolve_process_profile(
          process,
          material=material,
          min_wall_mm=eff_min_wall_mm,
          max_wall_mm=eff_max_wall_mm,
      )
  except ValueError as exc:
    return {
        "status": "error",
        "ok": False,
        "passed": False,
        "error_code": "invalid_arguments",
        "file_path": resolved,
        "error": str(exc),
    }

  try:
    raw_asm_tol = parsed_assumptions.get("contact_tolerance_mm3")
    if isinstance(contact_tolerance_mm3, bool) or isinstance(raw_asm_tol, bool):
      raise ValueError("contact_tolerance_mm3 must be a number >= 0, not bool.")
    if contact_tolerance_mm3 in (None, 0, 0.0) and raw_asm_tol is not None:
      raw_tol = raw_asm_tol
    else:
      raw_tol = contact_tolerance_mm3
    tol_mm3 = float(raw_tol or 0.0)
    if tol_mm3 < 0.0 or not math.isfinite(tol_mm3):
      raise ValueError("contact_tolerance_mm3 must be >= 0.")
  except (TypeError, ValueError) as exc:
    return {
        "status": "error",
        "ok": False,
        "passed": False,
        "error_code": "invalid_arguments",
        "file_path": resolved,
        "error": f"Invalid contact_tolerance_mm3: {exc}",
    }

  py_exe = model_db._resolve_occt_python()  # pylint: disable=protected-access
  if not py_exe:
    return _build_occt_venv_missing_payload(
        resolved, baseline_step_path=baseline_step_path
    )

  step_size_bytes = os.path.getsize(resolved)
  eff_timeout_s = _resolve_step_check_timeout_s(
      timeout_s, file_size_bytes=step_size_bytes
  )
  overall_deadline = t_start + eff_timeout_s
  cache_dir = occt_cache.default_brep_cache_dir()
  audit_src = str(os_mod.ASSEMBLY_CONTACT_AUDIT_SRC)
  priority_part_names: list[str] = []
  for f_spec in parsed_fasteners:
    for pk in ("source_part", "target_part"):
      val = str(f_spec.get(pk) or "").strip()
      if val:
        priority_part_names.append(val)
    raw_adj = f_spec.get("adjacent_parts")
    if isinstance(raw_adj, str) and raw_adj.strip():
      priority_part_names.append(raw_adj.strip())
    elif isinstance(raw_adj, (list, tuple)):
      for adj_item in raw_adj:
        adj_name = str(adj_item or "").strip()
        if adj_name:
          priority_part_names.append(adj_name)

  env = dict(os.environ)
  env["PYTHONSAFEPATH"] = "1"
  env["PYTHONUTF8"] = "1"
  eff_insertion_overlap_tol = (
      eff_insertion_tol_explicit
      if eff_insertion_tol_explicit is not None
      else max(tol_mm3, _DEFAULT_INSERTION_OVERLAP_TOL_MM3)
  )
  insertion_checks_key = (
      json.dumps(parsed_insertion_checks, sort_keys=True)
      if parsed_insertion_checks
      else ""
  )
  dedup_key = _build_step_dedup_key(
      resolved,
      step_size_bytes,
      check_solid_validity=bool(check_solid_validity),
      checks_key=tuple(parsed_dfm_checks),
      process=process,
      material=material,
      tol_mm3=tol_mm3,
      baseline_step_path=baseline_step_path,
      insertion_checks_key=insertion_checks_key,
  )
  use_background_popen = (
      bool(background_on_timeout) and subprocess.run is _orig_subprocess_run
  )
  raw_audit: dict[str, Any] | None = None
  active_claimed_job: _StepCheckJob | None = None

  if _recovered_raw_audit is not None:
    raw_audit = dict(_recovered_raw_audit)
    active_job_id = clean_job_id
  elif use_background_popen:
    existing_job: _StepCheckJob | None = None
    finalizing_job: _StepCheckJob | None = None
    completed_hit: dict[str, Any] | None = None
    with _STEP_JOBS_LOCK:
      reaped_jobs = _reap_expired_step_jobs_unlocked(
          _unbiased_working_clock_s()
      )
      if clean_job_id:
        existing_job = _ACTIVE_STEP_JOBS.get(clean_job_id)
        if existing_job is None:
          finalizing_job = _FINALIZING_STEP_JOBS.get(clean_job_id)
          if finalizing_job is None:
            clean_id = _safe_step_job_stem(clean_job_id)
            if clean_id:
              completed_hit = _lookup_completed_step_memory_unlocked(
                  clean_id, t_start
              )
      if (
          not clean_job_id
          and existing_job is None
          and finalizing_job is None
          and completed_hit is None
      ):
        dedup_jid = _STEP_JOBS_BY_DEDUP.get(dedup_key)
        if dedup_jid:
          existing_job = _ACTIVE_STEP_JOBS.get(dedup_jid)
          if existing_job is None:
            finalizing_job = _FINALIZING_STEP_JOBS.get(dedup_jid)
    _cleanup_removed_step_jobs(reaped_jobs)
    if completed_hit is not None:
      return completed_hit
    if finalizing_job is not None:
      waited_res = _wait_for_finalizing_step_job(
          finalizing_job, wait_s=min(eff_timeout_s, 15.0)
      )
      if waited_res is not None:
        return waited_res
    if existing_job is None and clean_job_id:
      disk_hit = _lookup_completed_step_result(clean_job_id, t_start)
      if disk_hit is not None:
        return disk_hit
      disk_recovered = _recover_step_job_from_disk(
          clean_job_id, timeout_s=timeout_s
      )
      if disk_recovered is not None:
        return disk_recovered

    if existing_job is not None:
      if existing_job.proc.poll() is None:
        poll_start = _unbiased_working_clock_s()
        poll_deadline = poll_start + min(eff_timeout_s, 15.0)
        prev_wall = time.time()
        prev_work = poll_start
        while existing_job.proc.poll() is None:
          cur_work = _unbiased_working_clock_s()
          rem_hard = existing_job.deadline_ts - cur_work
          rem_poll = poll_deadline - cur_work
          if rem_hard <= 0.0 or rem_poll <= 0.0:
            break
          try:
            existing_job.proc.wait(timeout=min(1.0, rem_hard, rem_poll))
            break
          except subprocess.TimeoutExpired:
            pass
          after_work = _unbiased_working_clock_s()
          after_wall = time.time()
          gap_s = (after_wall - prev_wall) - max(0.0, after_work - prev_work)
          prev_wall, prev_work = after_wall, after_work
          if gap_s >= _SLEEP_WAKE_GAP_THRESHOLD_S:
            logging.info(
                "Sleep/wake detected while polling STEP check job %s (~%.1fs"
                " asleep); preserving awake budget.",
                existing_job.job_id,
                gap_s,
            )
      rc = existing_job.proc.poll()
      if rc is None:
        if _unbiased_working_clock_s() >= existing_job.deadline_ts:
          fin_to: _StepCheckJob | None = None
          with _STEP_JOBS_LOCK:
            claimed_to = _ACTIVE_STEP_JOBS.pop(existing_job.job_id, None)
            if claimed_to is not None:
              if (
                  _STEP_JOBS_BY_DEDUP.get(existing_job.dedup_key)
                  == existing_job.job_id
              ):
                _STEP_JOBS_BY_DEDUP.pop(existing_job.dedup_key, None)
              _FINALIZING_STEP_JOBS[claimed_to.job_id] = claimed_to
            else:
              fin_to = _FINALIZING_STEP_JOBS.get(existing_job.job_id)
          if claimed_to is None:
            if fin_to is not None:
              waited_res = _wait_for_finalizing_step_job(
                  fin_to, wait_s=min(eff_timeout_s, 15.0)
              )
              if waited_res is not None:
                return waited_res
            completed_hit = _lookup_completed_step_result(
                existing_job.job_id, t_start
            )
            if completed_hit is not None:
              return completed_hit
            disk_recovered = _recover_step_job_from_disk(
                existing_job.job_id, timeout_s=timeout_s
            )
            if disk_recovered is not None:
              return disk_recovered
            return check_step_file(
                "",
                job_id=existing_job.job_id,
                background_on_timeout=False,
            )
          to_payload: dict[str, Any] | None = None
          try:
            try:
              claimed_to.proc.kill()
            except OSError:
              pass
            partial_summary = _read_partial_checkpoint(claimed_to.out_json_path)
            _cleanup_step_job_dir(claimed_to.tmp_dir)
            to_payload = _build_step_timeout_payload(
                resolved=resolved,
                step_size_bytes=step_size_bytes,
                eff_timeout_s=round(
                    claimed_to.deadline_ts - claimed_to.started_at, 1
                ),
                elapsed_s=_unbiased_working_clock_s() - claimed_to.started_at,
                partial_summary=partial_summary,
                baseline_step_path=baseline_step_path,
            )
            to_payload.setdefault("job_id", claimed_to.job_id)
            return to_payload
          finally:
            _finalize_claimed_step_job(claimed_to, to_payload)
        partial_summary = _read_partial_checkpoint(existing_job.out_json_path)
        return _build_step_in_progress_payload(
            job_id=existing_job.job_id,
            resolved=resolved,
            step_size_bytes=step_size_bytes,
            eff_timeout_s=eff_timeout_s,
            elapsed_s=_unbiased_working_clock_s() - existing_job.started_at,
            partial_summary=partial_summary,
        )

      fin_done: _StepCheckJob | None = None
      with _STEP_JOBS_LOCK:
        claimed = _ACTIVE_STEP_JOBS.pop(existing_job.job_id, None)
        if claimed is not None:
          if (
              _STEP_JOBS_BY_DEDUP.get(existing_job.dedup_key)
              == existing_job.job_id
          ):
            _STEP_JOBS_BY_DEDUP.pop(existing_job.dedup_key, None)
          _FINALIZING_STEP_JOBS[claimed.job_id] = claimed
        else:
          fin_done = _FINALIZING_STEP_JOBS.get(existing_job.job_id)
      if claimed is None:
        if fin_done is not None:
          waited_res = _wait_for_finalizing_step_job(
              fin_done, wait_s=min(eff_timeout_s, 15.0)
          )
          if waited_res is not None:
            return waited_res
        completed_hit = _lookup_completed_step_result(
            existing_job.job_id, t_start
        )
        if completed_hit is not None:
          return completed_hit
        disk_recovered = _recover_step_job_from_disk(
            existing_job.job_id, timeout_s=timeout_s
        )
        if disk_recovered is not None:
          return disk_recovered
        return check_step_file(
            "",
            job_id=existing_job.job_id,
            background_on_timeout=False,
        )
      active_claimed_job = claimed
      active_job_id = claimed.job_id
      try:
        err_tail = _read_step_job_error_tail(
            claimed.stdout_log_path, claimed.stderr_log_path
        )
        if rc != 0 and (
            claimed.killed_by_reaper
            or (
                rc == -9
                and not err_tail
                and _unbiased_working_clock_s() >= claimed.deadline_ts
            )
        ):
          partial_summary = _read_partial_checkpoint(claimed.out_json_path)
          to_payload = _build_step_timeout_payload(
              resolved=resolved,
              step_size_bytes=step_size_bytes,
              eff_timeout_s=round(claimed.deadline_ts - claimed.started_at, 1),
              elapsed_s=_unbiased_working_clock_s() - claimed.started_at,
              partial_summary=partial_summary,
              baseline_step_path=baseline_step_path,
          )
          to_payload.setdefault("job_id", active_job_id)
          _finalize_claimed_step_job(claimed, to_payload)
          return to_payload
        raw_audit, err_payload, used_py = (
            _resolve_step_driver_result_with_ocp_fallback(
                resolved=resolved,
                py_exe=claimed.py_exe or py_exe,
                driver_path=(
                    claimed.driver_path
                    or os.path.join(claimed.tmp_dir, "step_check_driver.py")
                ),
                out_json_path=claimed.out_json_path,
                env=claimed.env or env,
                rc=rc,
                err_tail=err_tail,
                timeout_s=eff_timeout_s,
                elapsed_start=claimed.started_at,
                baseline_step_path=baseline_step_path,
            )
        )
        py_exe = used_py
        if err_payload is not None:
          if rc == -9 and not err_tail:
            err_payload["error"] = (
                "OpenCASCADE STEP check process was killed (SIGKILL, rc=-9)"
                " before completion, typically due to out-of-memory on a"
                " large assembly."
            )
            err_payload["remediation"] = (
                "Pass `check_solid_validity=False` to skip expensive per-solid"
                " BRepCheck_Analyzer sweeps, or inspect counts first via"
                " `gemcad_query_model_db(file_path=...,"
                " detail_level='summary')`."
            )
          err_payload.setdefault("job_id", active_job_id)
          _finalize_claimed_step_job(claimed, err_payload)
          return err_payload
        if raw_audit is None:
          partial_summary = _read_partial_checkpoint(claimed.out_json_path)
          to_payload = _build_step_timeout_payload(
              resolved=resolved,
              step_size_bytes=step_size_bytes,
              eff_timeout_s=eff_timeout_s,
              elapsed_s=_unbiased_working_clock_s() - claimed.started_at,
              partial_summary=partial_summary,
              baseline_step_path=baseline_step_path,
          )
          to_payload.setdefault("job_id", active_job_id)
          _finalize_claimed_step_job(claimed, to_payload)
          return to_payload
      except BaseException:
        _finalize_claimed_step_job(claimed, None)
        raise
      finally:
        _cleanup_step_job_dir(claimed.tmp_dir)
    else:
      bg_budget_s = max(
          eff_timeout_s,
          min(MAX_BACKGROUND_STEP_CHECK_S, eff_timeout_s * 3.0),
      )
      tmp_dir = tempfile.mkdtemp(prefix="gemcad_step_check_")
      driver_path = os.path.join(tmp_dir, "step_check_driver.py")
      out_json_path = os.path.join(tmp_dir, "step_check_result.json")
      stdout_log_path = os.path.join(tmp_dir, "step_check_stdout.log")
      stderr_log_path = os.path.join(tmp_dir, "step_check_stderr.log")
      driver_src = _build_occt_step_check_script(
          step_path=resolved,
          cache_dir=cache_dir,
          audit_src=audit_src,
          declared=parsed_decl,
          contact_tolerance_mm3=tol_mm3,
          enclosure_solid_indices=parsed_enc,
          check_solid_validity=bool(check_solid_validity),
          extract_meshes=bool(parsed_dfm_checks or parsed_fasteners),
          extract_sheet_metal_bends=(
              bool(parsed_dfm_checks)
              and resolved_profile is not None
              and resolved_profile.check_uniform_gauge
          ),
          priority_part_names=priority_part_names,
          insertion_checks=parsed_insertion_checks,
          insertion_overlap_tol_mm3=eff_insertion_overlap_tol,
          timeout_s=bg_budget_s,
          output_json_path=out_json_path,
      )
      pathlib.Path(driver_path).write_text(driver_src, encoding="utf-8")
      try:
        with (
            open(stdout_log_path, "wb") as out_f,
            open(stderr_log_path, "wb") as err_f,
        ):
          bg_proc = subprocess.Popen(
              [py_exe, driver_path],
              env=env,
              stdin=subprocess.DEVNULL,
              stdout=out_f,
              stderr=err_f,
              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
          )
      except OSError as exc:
        _cleanup_step_job_dir(tmp_dir)
        return _build_step_check_failed_payload(
            resolved=resolved,
            error=f"Failed to launch OpenCASCADE STEP check: {exc}",
            elapsed_start=t_start,
            remediation=(
                "Verify the local OpenCASCADE Python environment is healthy."
            ),
            baseline_step_path=baseline_step_path,
        )

      initial_sync_wait_s = min(eff_timeout_s, MAX_STEP_SYNC_WAIT_S)
      if sync_wait_s is not None and not isinstance(sync_wait_s, bool):
        try:
          parsed_sw = float(sync_wait_s)
          if math.isfinite(parsed_sw):
            initial_sync_wait_s = min(
                initial_sync_wait_s,
                max(1.0, min(MAX_STEP_SYNC_WAIT_S, parsed_sw)),
            )
        except (TypeError, ValueError):
          pass
      try:
        bg_proc.wait(timeout=initial_sync_wait_s)
      except subprocess.TimeoutExpired:
        new_job_id = f"step-{os.urandom(6).hex()}"
        job_rec = _StepCheckJob(
            job_id=new_job_id,
            dedup_key=dedup_key,
            file_path=resolved,
            tmp_dir=tmp_dir,
            out_json_path=out_json_path,
            stdout_log_path=stdout_log_path,
            stderr_log_path=stderr_log_path,
            proc=bg_proc,
            started_at=t_start,
            deadline_ts=t_start + bg_budget_s,
            eff_timeout_s=eff_timeout_s,
            step_size_bytes=step_size_bytes,
            py_exe=py_exe,
            driver_path=driver_path,
            env=dict(env),
            call_kwargs={
                "file_path": resolved,
                "expected_parts": expected_parts,
                "enclosure_solid_indices": enclosure_solid_indices,
                "declared_interferences_json": declared_interferences_json,
                "contact_tolerance_mm3": contact_tolerance_mm3,
                "check_solid_validity": check_solid_validity,
                "checks": checks,
                "process": process,
                "material": material,
                "min_wall_mm": min_wall_mm,
                "max_wall_mm": max_wall_mm,
                "max_overhang_deg": max_overhang_deg,
                "print_up": print_up,
                "baseline_step_path": baseline_step_path,
                "fasteners_json": fasteners_json,
                "insertion_checks_json": insertion_checks_json,
                "assumptions_json": assumptions_json,
                "describe_assumptions": describe_assumptions,
                "timeout_s": timeout_s,
            },
        )
        with _STEP_JOBS_LOCK:
          removed_jobs = _reap_expired_step_jobs_unlocked(
              _unbiased_working_clock_s()
          )
          removed_jobs.extend(_evict_step_jobs_if_full_unlocked())
          _ACTIVE_STEP_JOBS[new_job_id] = job_rec
          _STEP_JOBS_BY_DEDUP[dedup_key] = new_job_id
        _cleanup_removed_step_jobs(removed_jobs)
        _persist_step_job_json(
            new_job_id,
            ".json",
            {
                "job_id": new_job_id,
                "file_path": resolved,
                "tmp_dir": tmp_dir,
                "out_json_path": out_json_path,
                "stdout_log_path": stdout_log_path,
                "stderr_log_path": stderr_log_path,
                "pid": int(getattr(bg_proc, "pid", 0) or 0),
                "started_wall": time.time(),
                "deadline_wall": time.time() + bg_budget_s,
                "eff_timeout_s": eff_timeout_s,
                "step_size_bytes": step_size_bytes,
                "call_kwargs": job_rec.call_kwargs,
            },
        )
        _schedule_step_job_reaper(new_job_id, bg_budget_s)
        partial_summary = _read_partial_checkpoint(out_json_path)
        return _build_step_in_progress_payload(
            job_id=new_job_id,
            resolved=resolved,
            step_size_bytes=step_size_bytes,
            eff_timeout_s=eff_timeout_s,
            elapsed_s=_unbiased_working_clock_s() - t_start,
            partial_summary=partial_summary,
            sync_wait_s=initial_sync_wait_s,
        )

      try:
        err_tail = _read_step_job_error_tail(stdout_log_path, stderr_log_path)
        raw_audit, err_payload, used_py = (
            _resolve_step_driver_result_with_ocp_fallback(
                resolved=resolved,
                py_exe=py_exe,
                driver_path=driver_path,
                out_json_path=out_json_path,
                env=env,
                rc=bg_proc.returncode,
                err_tail=err_tail,
                timeout_s=eff_timeout_s,
                elapsed_start=t_start,
                baseline_step_path=baseline_step_path,
            )
        )
        py_exe = used_py
        if err_payload is not None:
          return err_payload
        if raw_audit is None:
          partial_summary = _read_partial_checkpoint(out_json_path)
          return _build_step_timeout_payload(
              resolved=resolved,
              step_size_bytes=step_size_bytes,
              eff_timeout_s=eff_timeout_s,
              elapsed_s=_unbiased_working_clock_s() - t_start,
              partial_summary=partial_summary,
              baseline_step_path=baseline_step_path,
          )
      finally:
        _cleanup_step_job_dir(tmp_dir)
  else:
    with tempfile.TemporaryDirectory(prefix="gemcad_step_check_") as tmp_dir:
      driver_path = os.path.join(tmp_dir, "step_check_driver.py")
      out_json_path = os.path.join(tmp_dir, "step_check_result.json")
      driver_src = _build_occt_step_check_script(
          step_path=resolved,
          cache_dir=cache_dir,
          audit_src=audit_src,
          declared=parsed_decl,
          contact_tolerance_mm3=tol_mm3,
          enclosure_solid_indices=parsed_enc,
          check_solid_validity=bool(check_solid_validity),
          extract_meshes=bool(parsed_dfm_checks or parsed_fasteners),
          extract_sheet_metal_bends=(
              bool(parsed_dfm_checks)
              and resolved_profile is not None
              and resolved_profile.check_uniform_gauge
          ),
          priority_part_names=priority_part_names,
          insertion_checks=parsed_insertion_checks,
          insertion_overlap_tol_mm3=eff_insertion_overlap_tol,
          timeout_s=eff_timeout_s,
          output_json_path=out_json_path,
      )
      pathlib.Path(driver_path).write_text(driver_src, encoding="utf-8")

      try:
        proc, py_exe, missing_ocp_no_fb = (
            occt_env.run_occt_script_with_ocp_fallback(
                py_exe,
                lambda py_bin: [py_bin, driver_path],
                run_fn=subprocess.run,
                output_file_path=out_json_path,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                check=False,
                timeout=eff_timeout_s,
            )
        )
      except subprocess.TimeoutExpired:
        partial_summary = _read_partial_checkpoint(out_json_path)
        return _build_step_timeout_payload(
            resolved=resolved,
            step_size_bytes=step_size_bytes,
            eff_timeout_s=eff_timeout_s,
            elapsed_s=_unbiased_working_clock_s() - t_start,
            partial_summary=partial_summary,
            baseline_step_path=baseline_step_path,
        )

      if proc.returncode != 0 or not os.path.isfile(out_json_path):
        if missing_ocp_no_fb:
          return _build_occt_venv_missing_payload(
              resolved,
              reason="missing_ocp",
              baseline_step_path=baseline_step_path,
          )
        err_tail = (proc.stderr or proc.stdout or "").strip()[-1200:]
        return _build_step_check_failed_payload(
            resolved=resolved,
            error=(
                err_tail
                or f"OpenCASCADE STEP check failed (rc={proc.returncode})."
            ),
            elapsed_start=t_start,
            exit_code=proc.returncode,
            baseline_step_path=baseline_step_path,
        )

      parsed_sync, parse_err = _parse_step_driver_json(out_json_path)
      if parsed_sync is None:
        return _build_step_check_failed_payload(
            resolved=resolved,
            error=parse_err,
            elapsed_start=t_start,
            exit_code=proc.returncode,
            baseline_step_path=baseline_step_path,
        )
      raw_audit = parsed_sync

  assert raw_audit is not None
  final_post_payload: dict[str, Any] | None = None
  try:

    if (
        int(raw_audit.get("solid_count") or 0) == 0
        and int(raw_audit.get("shell_count") or 0) == 0
    ):
      empty_payload = {
          "status": "error",
          "ok": False,
          "passed": False,
          "error_code": "empty_step_geometry",
          "file_path": resolved,
          "elapsed_s": round(_unbiased_working_clock_s() - t_start, 3),
          "error": (
              f"STEP file {resolved!r} loaded 0 solids and 0 shells (empty or"
              " placeholder STEP)."
          ),
          "remediation": (
              "Re-export the model with solid/surface bodies included from the"
              " source CAD tool."
          ),
          "solid_count": 0,
          "shell_count": 0,
      }
      if active_job_id:
        empty_payload["job_id"] = active_job_id
        _store_completed_step_result(active_job_id, empty_payload)
      final_post_payload = empty_payload
      return empty_payload

    part_completion: dict[str, Any] | None = None
    if parsed_exp:
      part_completion = os_mod._evaluate_part_completion(  # pylint: disable=protected-access
          parsed_exp,
          named_labels=raw_audit.get("solid_names") or (),
          step_path=resolved,
      )

    solid_count = int(raw_audit.get("solid_count") or 0)
    validity_checked_count = int(raw_audit.get("validity_checked_count") or 0)
    validity_partial = bool(raw_audit.get("validity_partial"))
    raw_inter = raw_audit.get("interference") or {}
    inter_audit_error = str(raw_inter.get("audit_error") or "").strip()
    enclosure_checked = bool(raw_inter.get("enclosure_containment_checked"))
    checks_run = ["non_empty_geometry"]
    if check_solid_validity and (
        solid_count == 0 or validity_checked_count > 0
    ):
      checks_run.append("valid_solids")
    if solid_count <= 1 or not inter_audit_error:
      checks_run.extend(["overlaps", "floating_parts"])
    if parsed_enc and enclosure_checked:
      checks_run.append("enclosure_containment")
    if parsed_exp:
      checks_run.append("expected_parts")

    findings, passed = _build_findings(
        raw_audit,
        part_completion=part_completion,
        contact_tolerance_mm3=tol_mm3,
    )

    dfm_summary: dict[str, Any] | None = None
    if parsed_dfm_checks:
      checks_run.append("dfm")
      for chk_name in parsed_dfm_checks:
        checks_run.append(f"dfm:{chk_name}")
      solid_meshes = list(raw_audit.get("solid_meshes") or [])
      part_reports: list[dict[str, Any]] = []
      dfm_host_partial = False
      for mesh_entry in solid_meshes:
        rem_dfm_s = overall_deadline - _unbiased_working_clock_s()
        if rem_dfm_s <= 0.0:
          dfm_host_partial = True
          break
        if not isinstance(mesh_entry, Mapping):
          continue
        verts = mesh_entry.get("vertices") or ()
        tris = mesh_entry.get("triangles") or ()
        pname = str(
            mesh_entry.get("name") or f"solid_{mesh_entry.get('index', 0)}"
        )
        if not verts or not tris:
          findings.append(
              checker_contract.contextualize_finding(
                  {
                      "severity": "warning",
                      "check": "dfm_mesh_missing",
                      "part": pname,
                      "message": (
                          f"{pname}: tessellation produced 0 triangles for DFM."
                      ),
                  },
                  failure_class=checker_contract.FAILURE_CONTEXTUAL,
                  direction="contextual",
                  assumption_source=checker_contract.SOURCE_DEFAULT,
                  interpretation_hint=(
                      "Solid produced no triangles during tessellation; verify"
                      " B-Rep validity or inspect directly in native CAD."
                  ),
              )
          )
          continue
        dfm_kwargs: dict[str, Any] = {
            "process": process,
            "material": material,
            "min_wall_mm": eff_min_wall_mm,
            "max_wall_mm": eff_max_wall_mm,
            "max_overhang_deg": eff_max_overhang_deg,
            "min_wedge_angle_deg": eff_min_wedge_deg,
            "print_up": parsed_print_up,
            "checks": parsed_dfm_checks,
            "part_name": pname,
            "deadline_monotonic": time.monotonic() + max(0.0, rem_dfm_s),
            "explicit_sliver_request": explicit_sliver_request,
        }
        if eff_max_overhang_frac is not None:
          dfm_kwargs["max_overhang_fraction"] = eff_max_overhang_frac
        if eff_sheet_spread is not None:
          dfm_kwargs["sheet_metal_max_gauge_spread"] = eff_sheet_spread
        if eff_wall_samples is not None:
          dfm_kwargs["sample_count"] = eff_wall_samples
        elif len(solid_meshes) > 25:
          dfm_kwargs["sample_count"] = 100
        elif len(solid_meshes) > 10:
          dfm_kwargs["sample_count"] = 160
        if eff_min_wall_cov is not None:
          dfm_kwargs["min_wall_ray_coverage"] = eff_min_wall_cov
        if eff_nozzle_width_mm is not None:
          dfm_kwargs["nozzle_width_mm"] = eff_nozzle_width_mm
        if eff_declared_support_zones:
          dfm_kwargs["declared_support_zones"] = eff_declared_support_zones
        part_rep = cad_dfm.evaluate_mesh_dfm(verts, tris, **dfm_kwargs)
        bend_info = mesh_entry.get("sheet_metal_bends")
        if (
            isinstance(bend_info, Mapping)
            and resolved_profile is not None
            and resolved_profile.check_uniform_gauge
        ):
          sm_info = part_rep.get("sheet_metal_gauge")
          gauge_t = (
              float(sm_info["median_thickness_mm"])
              if isinstance(sm_info, Mapping)
              and sm_info.get("median_thickness_mm") is not None
              else resolved_profile.min_wall_mm
          )
          min_bend_req = round(max(0.1, 0.8 * gauge_t), 3)
          sharp_cnt = int(bend_info.get("sharp_bend_count") or 0)
          min_r = bend_info.get("min_inner_bend_radius_mm")
          bend_findings: list[dict[str, Any]] = []
          if sharp_cnt > 0:
            bend_findings.append(
                checker_contract.contextualize_finding(
                    {
                        "severity": "error",
                        "check": "dfm_sheet_metal_bend_radius",
                        "part": pname,
                        "message": (
                            f"{pname}: detected {sharp_cnt} sharp 0 mm interior"
                            " bend edge(s) (requires inner bend radius >="
                            f" {min_bend_req:.2f} mm = 0.8t for {gauge_t:.2f}"
                            " mm gauge)."
                        ),
                    },
                    failure_class=checker_contract.FAILURE_BLATANT,
                    measured=0.0,
                    threshold=min_bend_req,
                    direction="min",
                    unit="mm",
                    assumption_source=checker_contract.SOURCE_PROCESS_PROFILE,
                    interpretation_hint=(
                        "Brake-formed sheet metal cannot form a 0 mm sharp"
                        " interior bend without cracking; add an inner bend"
                        f" fillet >= {min_bend_req:.2f} mm."
                    ),
                )
            )
          if min_r is not None and float(min_r) < min_bend_req - 1e-3:
            f_cls, m_ratio = checker_contract.classify_threshold_breach(
                float(min_r),
                min_bend_req,
                direction="min",
                borderline_pct=0.20,
                blatant_factor=2.5,
            )
            bend_findings.append(
                checker_contract.contextualize_finding(
                    {
                        "severity": "error",
                        "check": "dfm_sheet_metal_bend_radius",
                        "part": pname,
                        "message": (
                            f"{pname}: inner bend radius {float(min_r):.2f} mm"
                            f" is below 0.8t minimum {min_bend_req:.2f} mm"
                            f" (gauge {gauge_t:.2f} mm)."
                        ),
                    },
                    failure_class=f_cls,
                    measured=round(float(min_r), 3),
                    threshold=min_bend_req,
                    direction="min",
                    unit="mm",
                    margin_ratio=m_ratio,
                    assumption_source=checker_contract.SOURCE_PROCESS_PROFILE,
                    interpretation_hint=(
                        "Tight inner bend radius (< 0.8t) risks outer-fiber"
                        " cracking in brake forming; increase bend radius to"
                        " >= 0.8t-1.0t."
                    ),
                )
            )
          if bend_findings:
            part_rep = dict(part_rep)
            part_rep["passed"] = False
            part_rep["findings"] = (
                list(part_rep.get("findings") or []) + bend_findings
            )
        if part_rep.get("partial"):
          dfm_host_partial = True
        part_reports.append(part_rep)
        for dfm_finding in part_rep.get("findings") or ():
          findings.append(dict(dfm_finding))
      is_dfm_partial = bool(raw_audit.get("meshes_partial")) or dfm_host_partial
      if is_dfm_partial and not any(
          f.get("check") == "dfm_time_budget" for f in findings
      ):
        findings.append(
            checker_contract.contextualize_finding(
                {
                    "severity": "warning",
                    "check": "dfm_time_budget",
                    "message": (
                        "DFM audit reached the time or solid-count budget"
                        " before auditing every solid."
                    ),
                },
                failure_class=checker_contract.FAILURE_CONTEXTUAL,
                direction="contextual",
                assumption_key="timeout_s",
                assumption_source=(
                    checker_contract.SOURCE_EXPLICIT
                    if eff_timeout_s != DEFAULT_STEP_CHECK_TIMEOUT_S
                    else checker_contract.SOURCE_DEFAULT
                ),
                interpretation_hint=(
                    "DFM coverage stopped early on the time or solid-count"
                    " budget rather than finding bad geometry; increase"
                    " `timeout_s` or lower `assumptions_json['wall_samples']`."
                ),
            )
        )
      dfm_passed = (
          bool(part_reports)
          and all(bool(p.get("passed")) for p in part_reports)
          and not is_dfm_partial
      )
      if not part_reports:
        findings.append(
            checker_contract.contextualize_finding(
                {
                    "severity": "warning",
                    "check": "dfm_no_meshes",
                    "message": (
                        "No tessellated solid meshes were available for DFM."
                    ),
                },
                failure_class=checker_contract.FAILURE_CONTEXTUAL,
                direction="contextual",
                assumption_key="timeout_s",
                assumption_source=(
                    checker_contract.SOURCE_EXPLICIT
                    if eff_timeout_s != DEFAULT_STEP_CHECK_TIMEOUT_S
                    else checker_contract.SOURCE_DEFAULT
                ),
                interpretation_hint=(
                    "No solid meshes were tessellated before DFM ran; verify"
                    " the STEP contains closed solid bodies and increase"
                    " `timeout_s` if tessellation timed out."
                ),
            )
        )
      if any(f.get("severity") == "error" for f in findings):
        passed = False
      elif not dfm_passed:
        passed = False
      eff_summary_min_wall = eff_min_wall_mm
      if (
          eff_summary_min_wall is None
          and eff_nozzle_width_mm is not None
          and process_profiles.normalize_process_name(process) == "fdm"
      ):
        eff_summary_min_wall = round(3.0 * eff_nozzle_width_mm, 4)
      prof = process_profiles.resolve_process_profile(
          process,
          material=material,
          min_wall_mm=eff_summary_min_wall,
          max_wall_mm=eff_max_wall_mm,
      )
      if part_reports:
        dfm_limit_source = part_reports[0].get("limit_source")
      elif eff_min_wall_mm is not None or eff_max_wall_mm is not None:
        dfm_limit_source = "explicit_override"
      elif prof.is_measurement_only:
        dfm_limit_source = "measurement_only"
      else:
        dfm_limit_source = "process_profile_heuristic"
      dfm_summary = {
          "passed": dfm_passed,
          "process": prof.process,
          "material": material,
          "limit_source": dfm_limit_source,
          "min_wall_limit_mm": prof.min_wall_mm,
          "max_wall_limit_mm": prof.max_wall_mm,
          "checks": list(parsed_dfm_checks),
          "parts_audited": len(part_reports),
          "partial": is_dfm_partial,
          "parts": part_reports,
      }

    inter = raw_audit.get("interference") or {}
    compact_solids, omitted_solids_cnt = _compact_solids_payload(
        list(raw_audit.get("solids") or []),
        invalid_indices=list(raw_audit.get("invalid_solid_indices") or []),
        inter=inter,
    )
    result: dict[str, Any] = {
        "status": "ok",
        "ok": True,
        "passed": passed,
        "file_path": resolved,
        "file_size_bytes": os.path.getsize(resolved),
        "cache_hit": bool(raw_audit.get("cache_hit")),
        "checks_run": checks_run,
        "findings": findings,
        "solid_count": int(raw_audit.get("solid_count") or 0),
        "shell_count": int(raw_audit.get("shell_count") or 0),
        "open_shell_count": int(raw_audit.get("open_shell_count") or 0),
        "valid_solid_count": int(raw_audit.get("valid_solid_count") or 0),
        "invalid_solid_count": int(raw_audit.get("invalid_solid_count") or 0),
        "invalid_solid_indices": list(
            raw_audit.get("invalid_solid_indices") or []
        ),
        "validity_checked_count": int(
            raw_audit.get("validity_checked_count") or 0
        ),
        "validity_partial": bool(raw_audit.get("validity_partial")),
        "total_volume_mm3": raw_audit.get("total_volume_mm3", 0.0),
        "bbox_mm": raw_audit.get("bbox_mm"),
        "dimensions_mm": raw_audit.get("dimensions_mm"),
        "interference_free": bool(inter.get("interference_free", False)),
        "colliding_pair_count": int(inter.get("colliding_pair_count") or 0),
        "max_interference_volume_mm3": inter.get(
            "max_interference_volume_mm3", 0.0
        ),
        "mechanically_connected": bool(
            inter.get("mechanically_connected", False)
        ),
        "connected_component_count": int(
            inter.get("connected_component_count") or 0
        ),
        "partial_audit": bool(inter.get("partial_audit", False)),
        "interference": _compact_interference_payload(inter),
        "solids": compact_solids,
        "elapsed_s": round(_unbiased_working_clock_s() - t_start, 3),
        "timeout_s": eff_timeout_s,
    }
    if omitted_solids_cnt > 0:
      result["solids_omitted_count"] = omitted_solids_cnt
    if part_completion is not None:
      result["expected_parts_complete"] = (
          str(part_completion.get("completion_status") or "") == "complete"
      )
      result["part_completion"] = part_completion
    active_assumptions: dict[str, Any] = {
        "step_brep": {
            "contact_tolerance_mm3": checker_contract.assumption(
                name="contact_tolerance_mm3",
                value=tol_mm3,
                default=0.0,
                unit="mm3",
                source=(
                    checker_contract.SOURCE_EXPLICIT
                    if tol_mm3 > 0.0
                    else checker_contract.SOURCE_DEFAULT
                ),
                intended_use=(
                    "Zero-overlap mechanical assemblies where touching faces"
                    " share zero volume."
                ),
                how_to_override=(
                    "gemcad_check_step(..., contact_tolerance_mm3=...) or"
                    " assumptions_json['contact_tolerance_mm3']"
                ),
                when_to_change=(
                    "Raise to 0.01-0.5 mm^3 for coarse STEP/fillet seams, or"
                    " declare press-fits/threads via"
                    " `declared_interferences_json`."
                ),
            ),
            "mechanically_connected": checker_contract.assumption(
                name="mechanically_connected",
                value=True,
                default=True,
                unit="bool",
                source=checker_contract.SOURCE_DEFAULT,
                intended_use=(
                    "Single cohesive assembled mechanism where every solid"
                    " contacts at least one neighbor."
                ),
                how_to_override=(
                    "Interpret contextual warning against design intent"
                    " (multi-part kits, exploded views, or air-gapped sensors"
                    " legitimately have >1 connected component)."
                ),
                when_to_change=(
                    "Ignore when intentionally exporting separate parts,"
                    " gaskets, or non-contacting sub-assemblies."
                ),
            ),
            "timeout_s": checker_contract.assumption(
                name="timeout_s",
                value=eff_timeout_s,
                default=DEFAULT_STEP_CHECK_TIMEOUT_S,
                unit="s",
                source=(
                    checker_contract.SOURCE_EXPLICIT
                    if eff_timeout_s != DEFAULT_STEP_CHECK_TIMEOUT_S
                    else checker_contract.SOURCE_DEFAULT
                ),
                intended_use=(
                    "Bounded wall-clock execution budget for B-Rep, DFM, and"
                    " fastener checks."
                ),
                how_to_override="gemcad_check_step(..., timeout_s=...)",
                when_to_change=(
                    "Increase up to 180s for dense multi-solid assemblies when"
                    " partial coverage warnings appear."
                ),
            ),
        },
    }
    if dfm_summary is not None:
      if dfm_summary.get("parts"):
        dfm_assumptions = dict(dfm_summary["parts"][0].get("assumptions", {}))
        if (
            eff_wall_samples is None
            and len(raw_audit.get("solid_meshes") or ()) > 10
            and isinstance(dfm_assumptions.get("wall_samples"), dict)
        ):
          ws_entry = dict(dfm_assumptions["wall_samples"])
          ws_entry["source"] = checker_contract.SOURCE_DERIVED
          dfm_assumptions["wall_samples"] = ws_entry
        active_assumptions["dfm"] = dfm_assumptions
        # Strip repeated per-solid assumption prose and empty failure_context
        # once hoisted to top-level to keep payloads well under inline limits.
        for p_rep in dfm_summary["parts"]:
          if isinstance(p_rep, dict):
            p_rep.pop("assumptions", None)
            if not p_rep.get("findings"):
              p_rep.pop("failure_context", None)
              p_rep.pop("assumptions_note", None)
      result["dfm"] = dfm_summary

    if parsed_fasteners:
      checks_run.append("fasteners")
      rem_fastener_s = max(0.0, overall_deadline - _unbiased_working_clock_s())
      fastener_rep = cad_fasteners.audit_fasteners_on_meshes(
          parsed_fasteners,
          raw_audit.get("solid_meshes") or (),
          deadline_monotonic=time.monotonic() + rem_fastener_s,
          defaults_override=parsed_assumptions,
      )
      meshes_partial = bool(raw_audit.get("meshes_partial")) or bool(
          fastener_rep.get("partial")
      )
      fastener_rep["partial"] = meshes_partial
      for f_item in fastener_rep.get("findings") or ():
        merged_f = dict(f_item)
        merged_f["severity"] = str(f_item.get("severity") or "error")
        merged_f["check"] = "fasteners"
        merged_f["code"] = str(f_item.get("code") or "FASTENER")
        merged_f["message"] = str(f_item.get("message") or "")
        findings.append(merged_f)
      if bool(raw_audit.get("meshes_partial")):
        partial_msg = (
            "Tessellation reached the time or solid-count budget before"
            " auditing every solid; fastener driver-clearance coverage is"
            " incomplete."
        )
        partial_f = checker_contract.contextualize_finding(
            {
                "severity": "warning",
                "check": "fasteners",
                "code": "FASTENER-PARTIAL-MESHES",
                "message": partial_msg,
            },
            failure_class=checker_contract.FAILURE_CONTEXTUAL,
            direction="contextual",
            assumption_key="timeout_s",
            assumption_source=checker_contract.SOURCE_DEFAULT,
            interpretation_hint=(
                "Increase `timeout_s` so all neighboring solids finish"
                " tessellating for complete driver-access coverage."
            ),
        )
        findings.append(partial_f)
        fastener_rep.setdefault("findings", []).append(dict(partial_f))
        fastener_rep["passed"] = False
        fastener_rep["failure_context"] = (
            checker_contract.summarize_failure_context(fastener_rep["findings"])
        )
      if not fastener_rep.get("passed"):
        result["passed"] = False
      active_assumptions["fasteners"] = fastener_rep.pop("assumptions", {})
      result["fasteners"] = fastener_rep

    if parsed_insertion_checks:
      checks_run.append("insertion_path")
      raw_ins_results = list(raw_audit.get("insertion_path_results") or [])
      ins_any_blocked = False
      ins_any_partial = False
      ins_any_error = False
      for ins_item in raw_ins_results:
        if not isinstance(ins_item, Mapping):
          continue
        if not bool(ins_item.get("resolved", True)) or ins_item.get("error"):
          ins_any_error = True
          findings.append(
              checker_contract.contextualize_finding(
                  {
                      "severity": "warning",
                      "check": "insertion_path",
                      "code": "INSERTION-SOLID-UNRESOLVED",
                      "message": (
                          "Insertion path check for"
                          f" {ins_item.get('solid_ref')!r} could not run:"
                          f" {ins_item.get('error') or 'unknown'}."
                      ),
                  },
                  failure_class=checker_contract.FAILURE_CONTEXTUAL,
                  direction="contextual",
                  assumption_source=checker_contract.SOURCE_EXPLICIT,
                  interpretation_hint=(
                      "Verify the solid index or name substring in"
                      " `insertion_checks_json` matches `solids`."
                  ),
              )
          )
          continue
        if bool(ins_item.get("partial")):
          ins_any_partial = True
        if bool(ins_item.get("blocked")):
          ins_any_blocked = True
          s_name = str(ins_item.get("solid_name") or ins_item.get("solid_ref"))
          ax_lbl = str(ins_item.get("axis_label") or ins_item.get("axis"))
          first_mm = ins_item.get("first_blocked_travel_mm")
          max_ov = float(ins_item.get("max_overlap_volume_mm3") or 0.0)
          hits = list(ins_item.get("blocking_hits") or [])
          obs_names = sorted(
              {str(h.get("obstacle_name") or "") for h in hits if h}
          )
          findings.append(
              checker_contract.contextualize_finding(
                  {
                      "severity": "error",
                      "check": "insertion_path",
                      "code": "INSERTION-PATH-BLOCKED",
                      "solid_index": ins_item.get("solid_index"),
                      "solid_name": s_name,
                      "axis": ins_item.get("axis"),
                      "blocked_at_travel_mm": first_mm,
                      "blocking_obstacles": obs_names,
                      "max_overlap_volume_mm3": max_ov,
                      "message": (
                          f"Part {s_name!r} is blocked along"
                          f" insertion/extraction axis {ax_lbl!r} at travel"
                          f" {first_mm} mm by {obs_names or ['obstacle']}"
                          f" (overlap {max_ov:.4f} mm^3 >"
                          f" {eff_insertion_overlap_tol:.4f} mm^3)."
                      ),
                  },
                  failure_class=checker_contract.FAILURE_BLATANT,
                  measured=max_ov,
                  threshold=eff_insertion_overlap_tol,
                  direction="max",
                  unit="mm3",
                  assumption_key="insertion_overlap_tol_mm3",
                  assumption_source=(
                      checker_contract.SOURCE_EXPLICIT
                      if eff_insertion_tol_explicit is not None
                      else checker_contract.SOURCE_DEFAULT
                  ),
                  interpretation_hint=(
                      "Part cannot be linearly assembled or removed along this"
                      " axis (trapped undercut or narrower opening); redesign"
                      " the mating opening or lugs, or verify whether"
                      " multi-axis tilt/snap assembly is intended."
                  ),
              )
          )
      if ins_any_partial:
        findings.append(
            checker_contract.contextualize_finding(
                {
                    "severity": "warning",
                    "check": "insertion_path",
                    "code": "INSERTION-PATH-PARTIAL",
                    "message": (
                        "Insertion-path sweep stopped early on the time budget."
                    ),
                },
                failure_class=checker_contract.FAILURE_CONTEXTUAL,
                direction="contextual",
                assumption_key="timeout_s",
                assumption_source=(
                    checker_contract.SOURCE_EXPLICIT
                    if eff_timeout_s != DEFAULT_STEP_CHECK_TIMEOUT_S
                    else checker_contract.SOURCE_DEFAULT
                ),
                interpretation_hint=(
                    "Increase `timeout_s` or lower `steps` in"
                    " `insertion_checks_json` for full-travel coverage."
                ),
            )
        )
      ins_passed = (
          bool(raw_ins_results)
          and not ins_any_blocked
          and not ins_any_partial
          and not ins_any_error
      )
      if not ins_passed:
        result["passed"] = False
      active_assumptions["insertion_path"] = {
          "insertion_overlap_tol_mm3": checker_contract.assumption(
              name="insertion_overlap_tol_mm3",
              value=eff_insertion_overlap_tol,
              default=_DEFAULT_INSERTION_OVERLAP_TOL_MM3,
              unit="mm3",
              source=(
                  checker_contract.SOURCE_EXPLICIT
                  if eff_insertion_tol_explicit is not None
                  else checker_contract.SOURCE_DEFAULT
              ),
              intended_use=(
                  "Linear rigid-body insertion/extraction path where nominal"
                  " sliding wall contact has near-zero overlap volume."
              ),
              how_to_override="assumptions_json['insertion_overlap_tol_mm3']",
              when_to_change=(
                  "Raise slightly for intentional snap-fit deflections; lower"
                  " toward 0 for tight precision fits."
              ),
          ),
      }
      result["insertion_path"] = {
          "passed": ins_passed,
          "checks_count": len(raw_ins_results),
          "blocked_count": sum(
              1
              for item in raw_ins_results
              if isinstance(item, Mapping) and bool(item.get("blocked"))
          ),
          "partial": ins_any_partial,
          "results": raw_ins_results,
      }

    base_step = str(baseline_step_path or "").strip()
    visual_diff_ok = False
    if base_step:
      remaining_s = max(5.0, overall_deadline - _unbiased_working_clock_s())
      vdiff_kwargs: dict[str, Any] = {
          "timeout_s": remaining_s,
          "occt_python": py_exe,
          "include_meshes": False,
      }
      if eff_min_sig_vol is not None:
        vdiff_kwargs["min_significant_volume_mm3"] = eff_min_sig_vol
      vdiff = cad_visual_diff.run_step_visual_diff(
          base_step,
          resolved,
          **vdiff_kwargs,
      )
      if vdiff.get("ok"):
        visual_diff_ok = True
        checks_run.append("visual_diff")
        vdiff_has_diff = bool(vdiff["has_diff"])
        result["visual_diff"] = {
            "status": "ok",
            "diff_verified": True,
            "parity_verified": not vdiff_has_diff,
            "before_path": vdiff["before_path"],
            "after_path": vdiff["after_path"],
            "has_diff": vdiff_has_diff,
            "added_volume_mm3": vdiff["added_volume_mm3"],
            "removed_volume_mm3": vdiff["removed_volume_mm3"],
            "unchanged_volume_mm3": vdiff["unchanged_volume_mm3"],
            "net_volume_delta_mm3": vdiff["net_volume_delta_mm3"],
            "diff_summary": vdiff["diff_summary"],
            "viewer_hint": (
                "Pass `compare_with=<baseline_step_path>` to"
                " `gemcad_viewer_open` to inspect the 3-way green/red/ghost"
                " B-Rep overlay in 3D."
            ),
        }
        result["parity_verified"] = not vdiff_has_diff
        active_assumptions["visual_diff"] = vdiff.get("assumptions", {})
      else:
        findings.append(
            checker_contract.contextualize_finding(
                {
                    "severity": "warning",
                    "check": "visual_diff",
                    "message": str(
                        vdiff.get("error") or "3D B-Rep visual diff failed."
                    ),
                },
                failure_class=checker_contract.FAILURE_CONTEXTUAL,
                direction="contextual",
                assumption_source=checker_contract.SOURCE_DEFAULT,
                interpretation_hint=(
                    "Visual diff did not execute; do NOT claim geometric"
                    " parity until `baseline_step_path` diff passes or"
                    " mass/volume/bbox/face-body counts are verified via"
                    " `gemcad_query_model_db(action='diff')` or native CAD"
                    " APIs."
                ),
            )
        )
        vdiff_err: dict[str, Any] = {
            "status": str(vdiff.get("status") or "error"),
            "diff_verified": False,
            "parity_verified": False,
            "do_not_claim_parity": True,
            "error_code": vdiff.get("error_code", "visual_diff_failed"),
            "error": vdiff.get("error", "3D B-Rep visual diff failed."),
        }
        if vdiff.get("needs_setup"):
          vdiff_err["needs_setup"] = True
        if vdiff.get("next_action"):
          vdiff_err["next_action"] = str(vdiff["next_action"])
        result["visual_diff"] = vdiff_err
        result["parity_verified"] = False
        result["do_not_claim_parity"] = True
    if ignored_assumption_keys:
      result["ignored_assumption_keys"] = ignored_assumption_keys
      findings.append(
          checker_contract.contextualize_finding(
              {
                  "severity": "warning",
                  "check": "assumptions",
                  "code": "ASSUMPTION-KEY-IGNORED",
                  "message": (
                      "Unrecognized key(s) in `assumptions_json` had no effect:"
                      f" {', '.join(ignored_assumption_keys)}."
                  ),
              },
              failure_class=checker_contract.FAILURE_CONTEXTUAL,
              direction="contextual",
              assumption_source=checker_contract.SOURCE_EXPLICIT,
              interpretation_hint=(
                  "Check spelling against"
                  " `gemcad_check_step(describe_assumptions=True)` supported"
                  " `assumptions_json` keys."
              ),
          )
      )
    overridden_assumptions: list[str] = []
    for section_name, section_map in active_assumptions.items():
      if not isinstance(section_map, Mapping):
        continue
      for a_key, a_spec in section_map.items():
        full_key = f"{section_name}.{a_key}"
        if (
            full_key not in _NON_THRESHOLD_OVERRIDE_KEYS
            and isinstance(a_spec, Mapping)
            and a_spec.get("source") == checker_contract.SOURCE_EXPLICIT
        ):
          overridden_assumptions.append(full_key)
    overridden_assumptions.sort()
    checks_not_run, limitations = _build_scope_coverage(
        solid_count=solid_count,
        check_solid_validity=bool(check_solid_validity),
        validity_checked_count=validity_checked_count,
        validity_partial=validity_partial,
        interference_partial=bool(inter.get("partial_audit", False)),
        interference_error=inter_audit_error,
        has_dfm=bool(parsed_dfm_checks),
        has_fasteners=bool(parsed_fasteners),
        has_insertion_checks=bool(parsed_insertion_checks),
        has_enclosure=bool(parsed_enc),
        enclosure_checked=enclosure_checked,
        has_expected_parts=bool(parsed_exp),
        has_visual_diff_requested=bool(base_step),
        visual_diff_ok=visual_diff_ok,
    )
    result["checks_not_run"] = checks_not_run
    result["limitations"] = limitations
    result["overridden_assumptions"] = overridden_assumptions
    result["passed_with_default_assumptions"] = bool(
        result["passed"] and not overridden_assumptions
    )
    result["assumptions"] = _compact_assumptions_payload(
        active_assumptions,
        findings,
        include_prose=describe_assumptions,
    )
    result["failure_context"] = checker_contract.summarize_failure_context(
        findings
    )
    if describe_assumptions:
      result["assumptions_catalog"] = (
          checker_contract.describe_checker_assumptions("all")
      )
    if active_job_id:
      result.setdefault("job_id", active_job_id)
      _store_completed_step_result(active_job_id, result)
    final_post_payload = result
    return result
  finally:
    _finalize_claimed_step_job(active_claimed_job, final_post_payload)


def _coerce_optional_json_str(
    arguments: Mapping[str, Any],
    primary_key: str,
    *alias_keys: str,
) -> str:
  """Extracts a JSON string parameter, serializing dict/list values safely."""
  for key in (primary_key, *alias_keys):
    raw = arguments.get(key)
    if raw is None:
      continue
    if isinstance(raw, (dict, list)):
      return json.dumps(raw)
    txt = str(raw).strip()
    if txt:
      return txt
  return ""


def handle_check_step_tool(
    conversation_id: str,
    arguments: Mapping[str, Any],
) -> dict[str, Any]:
  """MCP handler for `gemcad_check_step`."""
  del conversation_id
  file_path = ""
  for path_key in ("file_path", "step_path", "stp_path", "cad_path", "path"):
    cand = str(arguments.get(path_key) or "").strip()
    if cand:
      file_path = cand
      break
  baseline_step_path = ""
  for base_key in ("baseline_step_path", "baseline_path", "baseline_step"):
    cand = str(arguments.get(base_key) or "").strip()
    if cand:
      baseline_step_path = cand
      break
  return check_step_file(
      file_path=file_path,
      expected_parts=arguments.get("expected_parts"),
      enclosure_solid_indices=arguments.get("enclosure_solid_indices"),
      declared_interferences_json=_coerce_optional_json_str(
          arguments, "declared_interferences_json", "declared_interferences"
      ),
      contact_tolerance_mm3=arguments.get("contact_tolerance_mm3", 0.0),
      check_solid_validity=bool(arguments.get("check_solid_validity", True)),
      checks=arguments.get("checks"),
      process=str(arguments.get("process") or "general"),
      material=str(arguments.get("material") or ""),
      min_wall_mm=arguments.get("min_wall_mm"),
      max_wall_mm=arguments.get("max_wall_mm"),
      max_overhang_deg=arguments.get("max_overhang_deg"),
      print_up=arguments.get("print_up"),
      baseline_step_path=baseline_step_path,
      fasteners_json=_coerce_optional_json_str(
          arguments, "fasteners_json", "fasteners"
      ),
      insertion_checks_json=_coerce_optional_json_str(
          arguments, "insertion_checks_json", "insertion_checks"
      ),
      assumptions_json=_coerce_optional_json_str(
          arguments, "assumptions_json", "assumptions"
      ),
      describe_assumptions=bool(arguments.get("describe_assumptions", False)),
      timeout_s=arguments.get("timeout_s"),
      sync_wait_s=arguments.get("sync_wait_s"),
      job_id=str(arguments.get("job_id") or ""),
  )
