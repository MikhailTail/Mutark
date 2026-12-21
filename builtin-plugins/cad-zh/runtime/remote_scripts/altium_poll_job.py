"""Remote Windows Altium process-tree liveness sampler and job canceller.

Pure-stdlib helpers prepended into `altium_adapter.py` status polls and used as
the entrypoint for `altium_run_script_and_export(action='cancel')`.
Never uses `/IM` wildcard kills or terminates pre-existing `X2.EXE` PIDs.
"""

from __future__ import annotations

from collections.abc import Mapping
import importlib
import json
import os
import signal
import subprocess
import time
from typing import Any

__all__ = (
    "sample_altium_process_activity",
    "_sample_altium_process_activity",
    "run_altium_cancel_job",
)


def _resolve_sample_activity() -> Any:
  """Resolves the shared Win32 process-tree activity sampler."""
  fn = globals().get("sample_win32_process_tree_activity")
  if callable(fn):
    return fn
  pkg = globals().get("__package__")
  try:
    win32_proc: Any = (
        importlib.import_module(".win32_process_enum", pkg)
        if pkg
        else importlib.import_module("win32_process_enum")
    )
    return win32_proc.sample_win32_process_tree_activity
  except ImportError:

    def _noop_sample(pid_num: int) -> dict[str, Any]:
      del pid_num
      return {"available": False, "proc_tree_count": 0}

    return _noop_sample


sample_altium_process_activity = _resolve_sample_activity()
_sample_altium_process_activity = sample_altium_process_activity


def run_altium_cancel_job(cfg: Mapping[str, Any]) -> None:
  """Terminates ONLY the job's spawned PID and harvests partial artifacts."""
  sb = str(cfg.get("sandbox_dir") or "")
  out_dst = str(cfg.get("output_dir") or "")
  sentinel_path = str(cfg.get("sentinel_path") or "")
  started_sentinel_path = str(cfg.get("started_sentinel_path") or "")
  started_epoch = float(cfg.get("started_epoch") or 0.0)
  collect_partial = bool(cfg.get("collect_partial_artifacts", True))
  pull_artifacts = bool(cfg.get("pull_artifacts", False))
  max_pull_bytes = int(cfg.get("max_pull_bytes") or 0)

  find_procs = globals().get("_find_active_processes")
  active_before = list(find_procs(("x2",))) if callable(find_procs) else []
  active_x2_pids = {
      int(p["Id"])
      for p in active_before
      if isinstance(p, Mapping)
      and str(p.get("ProcessName") or "").lower() == "x2"
  }
  preexisting_raw = cfg.get("preexisting_x2_pids") or ()
  preexisting_set = {int(p) for p in preexisting_raw}
  spawned_pid = cfg.get("spawned_pid")

  terminated_spawned_pid: int | None = None
  spawned_pid_was_running = False
  preserved_preexisting_pid = False
  taskkill_returncode: int | None = None
  taskkill_timed_out = False
  termination_error = ""
  if spawned_pid is not None:
    spid = int(spawned_pid)
    if spid <= 0:
      pass
    elif spid in preexisting_set:
      preserved_preexisting_pid = True
    elif spid in active_x2_pids:
      spawned_pid_was_running = True
      try:
        if os.name == "nt":
          tk_res = subprocess.run(
              ["taskkill", "/PID", str(spid), "/T", "/F"],
              check=False,
              stdout=subprocess.DEVNULL,
              stderr=subprocess.DEVNULL,
              timeout=5.0,
              creationflags=0x08000000,
          )
          taskkill_returncode = int(tk_res.returncode)
          if tk_res.returncode == 0:
            terminated_spawned_pid = spid
          else:
            termination_error = (
                f"taskkill /PID {spid} /T /F exited with code"
                f" {tk_res.returncode}."
            )
        else:
          os.kill(spid, signal.SIGTERM)
          terminated_spawned_pid = spid
      except subprocess.TimeoutExpired:
        taskkill_timed_out = True
        termination_error = f"taskkill /PID {spid} /T /F timed out after 5.0s."
      except (OSError, subprocess.SubprocessError) as err:
        termination_error = f"Failed to terminate Altium PID {spid}: {err}"
    elif os.name != "nt":
      try:
        os.kill(spid, 0)
        spawned_pid_was_running = True
      except OSError:
        pass
      if spawned_pid_was_running:
        try:
          os.kill(spid, signal.SIGTERM)
          terminated_spawned_pid = spid
        except OSError as err:
          termination_error = f"Failed to terminate Altium PID {spid}: {err}"

  active_after = (
      list(find_procs(("x2",)))
      if callable(find_procs) and terminated_spawned_pid is not None
      else active_before
  )

  sentinel_detected = bool(sentinel_path and os.path.isfile(sentinel_path))
  started_detected = bool(
      started_sentinel_path and os.path.isfile(started_sentinel_path)
  )
  elapsed_s = (
      round(max(0.0, time.time() - started_epoch), 2)
      if started_epoch > 0.0
      else 0.0
  )

  artifacts: list[dict[str, Any]] = []
  artifact_log_tails: dict[str, str] = {}
  pulled_zip_b64 = ""
  pulled_skipped: list[dict[str, Any]] = []
  collector = globals().get("_collect_altium_artifacts")
  if collect_partial and callable(collector):
    artifacts, artifact_log_tails, pulled_zip_b64, pulled_skipped = collector(
        out_dst,
        is_terminal=True,
        sentinel_detected=sentinel_detected,
        pull_artifacts=pull_artifacts,
        max_pull_bytes=max_pull_bytes,
    )

  stdout_txt = ""
  stderr_txt = ""
  for log_path, slot in (
      (os.path.join(sb, "x2_stdout.log"), "o"),
      (os.path.join(sb, "x2_stderr.log"), "e"),
  ):
    try:
      if os.path.isfile(log_path):
        with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
          tail = fh.read()[-1000:]
        if slot == "o":
          stdout_txt = tail
        else:
          stderr_txt = tail
    except OSError:
      pass

  termination_confirmed = (not spawned_pid_was_running) or (
      terminated_spawned_pid is not None
  )
  out_payload: dict[str, Any] = {
      "status": "cancelled" if termination_confirmed else "error",
      "ok": termination_confirmed,
      "cancelled": termination_confirmed,
      "termination_confirmed": termination_confirmed,
      "user_requested_cancel": True,
      "sandbox_dir": sb,
      "output_dir": out_dst,
      "sentinel_path": sentinel_path,
      "sentinel_detected": sentinel_detected,
      "started_detected": started_detected,
      "preexisting_x2_pids": [int(p) for p in preexisting_raw],
      "active_altium_sessions": active_after,
      "spawned_pid": int(spawned_pid) if spawned_pid is not None else None,
      "spawned_pid_was_running": spawned_pid_was_running,
      "preserved_preexisting_pid": preserved_preexisting_pid,
      "artifacts": artifacts,
      "elapsed_s": elapsed_s,
  }
  if terminated_spawned_pid is not None:
    out_payload["terminated_spawned_pid"] = terminated_spawned_pid
  if taskkill_returncode is not None:
    out_payload["taskkill_returncode"] = taskkill_returncode
  if taskkill_timed_out:
    out_payload["taskkill_timed_out"] = True
  if not termination_confirmed:
    out_payload["error"] = (
        termination_error
        or f"Could not confirm termination of Altium PID {spawned_pid}."
    )
  if stdout_txt:
    out_payload["stdout"] = stdout_txt
  if stderr_txt:
    out_payload["stderr"] = stderr_txt
  if artifact_log_tails:
    out_payload["artifact_log_tails"] = artifact_log_tails
  if pulled_zip_b64:
    out_payload["pulled_artifacts_zip_b64"] = pulled_zip_b64
  if pulled_skipped:
    out_payload["pulled_artifacts_skipped"] = pulled_skipped
  print(json.dumps(out_payload))
