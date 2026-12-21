"""Windows CAE async job cancellation script (Uplink v2 Python fast path)."""

from __future__ import annotations

import csv
import ctypes
import importlib
import io
import json
import os
import signal
import subprocess
from typing import Any

_FILETIME_EPOCH_DIFF = 11644473600.0
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

if "terminate_win32_process_tree" not in globals():
  _pkg = globals().get("__package__")
  try:
    _win32_proc: Any = (
        importlib.import_module(".win32_process_enum", _pkg)
        if _pkg
        else importlib.import_module("win32_process_enum")
    )
    terminate_win32_process_tree = _win32_proc.terminate_win32_process_tree
  except ImportError:
    pass


def _terminate_win32_process_tree(pid_num: int) -> tuple[bool, bool]:
  """Walks and terminates creation-time-verified Windows descendants."""
  if pid_num <= 0:
    return False, False
  if os.name != "nt":
    try:
      os.kill(pid_num, signal.SIGTERM)
      return True, False
    except OSError:
      return False, False
  term_fn = globals().get("terminate_win32_process_tree")
  if callable(term_fn):
    res = term_fn(pid_num, verify_exit=True, already_exited_stopped=False)
    if res is not None:
      return res
  try:
    os.kill(pid_num, signal.SIGTERM)
    return True, False
  except OSError:
    return False, False


def _pid_matches_job(
    pid_num: int, started_epoch_s: float, run_dir: str
) -> bool:
  """Verifies `pid_num` is alive and matches the recorded job start/cmdline."""
  chk = subprocess.run(
      ["tasklist", "/FI", f"PID eq {pid_num}", "/FO", "CSV", "/NH"],
      capture_output=True,
      text=True,
      check=False,
  )
  if chk.returncode != 0:
    return False
  image_name = ""
  matched_pid = False
  for row in csv.reader(io.StringIO(chk.stdout or "")):
    if len(row) >= 2 and row[1].strip().isdigit():
      if int(row[1].strip()) == pid_num:
        image_name = row[0].strip().lower()
        matched_pid = True
        break
  if not matched_pid:
    return False

  verified_start = False
  if os.name == "nt" and started_epoch_s > 0.0:
    try:
      win_dll_cls = getattr(ctypes, "WinDLL", None)
      if win_dll_cls is not None:
        k32 = win_dll_cls("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [
            ctypes.c_uint32,
            ctypes.c_int,
            ctypes.c_uint32,
        ]
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.GetProcessTimes.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_uint64),
        ]
        k32.GetProcessTimes.restype = ctypes.c_int
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_int
        handle = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, 0, pid_num)
        if handle:
          try:
            c_ft = ctypes.c_uint64(0)
            e_ft = ctypes.c_uint64(0)
            k_ft = ctypes.c_uint64(0)
            u_ft = ctypes.c_uint64(0)
            if k32.GetProcessTimes(
                handle,
                ctypes.byref(c_ft),
                ctypes.byref(e_ft),
                ctypes.byref(k_ft),
                ctypes.byref(u_ft),
            ):
              created_epoch = (c_ft.value / 10_000_000.0) - _FILETIME_EPOCH_DIFF
              verified_start = abs(created_epoch - started_epoch_s) <= 120.0
          finally:
            k32.CloseHandle(handle)
    except Exception:  # pylint: disable=broad-exception-caught
      return False
    if not verified_start:
      return False

  verified_cmdline = False
  if (
      os.name == "nt"
      and image_name in ("cmd.exe", "python.exe", "pythonw.exe")
      and run_dir
  ):
    try:
      ps = subprocess.run(
          [
              "powershell.exe",
              "-NoProfile",
              "-NonInteractive",
              "-Command",
              (
                  "(Get-CimInstance Win32_Process -Filter"
                  f" 'ProcessId={pid_num}' -ErrorAction"
                  " SilentlyContinue).CommandLine"
              ),
          ],
          capture_output=True,
          text=True,
          check=False,
          timeout=8,
      )
    except (OSError, subprocess.SubprocessError):
      return False
    cmdline = (ps.stdout or "").strip().lower()
    if not cmdline or run_dir.lower() not in cmdline:
      return False
    verified_cmdline = True

  # Fail closed unless at least one positive job-identity check succeeded.
  return verified_start or verified_cmdline


def main(cfg: dict[str, Any]) -> None:
  """Cancels a detached Windows CAE job PID tree via `taskkill /T /F /PID`."""
  pid_num = int(cfg.get("pid") or 0)
  run_dir = str(cfg.get("run_dir") or "")
  started_epoch_s = float(cfg.get("started_epoch_s") or 0.0)
  marker = str(cfg.get("marker") or "")
  raw_cleanup = cfg.get("cleanup_paths") or []
  cleanup_paths = (
      [str(p) for p in raw_cleanup if str(p or "").strip()]
      if isinstance(raw_cleanup, (list, tuple))
      else []
  )
  stopped = False
  tree_killed = False
  if pid_num > 0 and _pid_matches_job(pid_num, started_epoch_s, run_dir):
    tk = subprocess.run(
        ["taskkill", "/T", "/F", "/PID", str(pid_num)],
        capture_output=True,
        text=True,
        check=False,
    )
    if tk.returncode == 0:
      stopped = True
      tree_killed = True
    else:
      stopped, tree_killed = _terminate_win32_process_tree(pid_num)
  cleaned_paths: list[str] = []
  for path_to_clean in cleanup_paths:
    if os.path.isfile(path_to_clean):
      try:
        os.unlink(path_to_clean)
        cleaned_paths.append(path_to_clean)
      except OSError:
        pass
  print(
      marker + json.dumps({
          "pid": pid_num,
          "stopped": stopped,
          "process_tree_killed": tree_killed,
          "cleaned_paths": cleaned_paths,
      })
  )
