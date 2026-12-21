"""Win32 Toolhelp32 + EnumWindows process enumeration and tree helpers.

Executed on Windows hosts as a shared preamble (e.g., `altium_adapter.py`,
`cae_bim_id_adapter.py`). Uses pure stdlib `ctypes` with zero external shell
or `tasklist` subprocess overhead.
"""

# pylint: disable=broad-exception-caught

from __future__ import annotations

from collections.abc import Sequence
import ctypes
from ctypes import wintypes
import os
import sys
from typing import Any

__all__ = (
    "find_active_processes",
    "_find_active_processes",
    "sample_win32_process_tree_activity",
    "_sample_win32_process_tree_activity",
    "terminate_win32_process_tree",
)

_WIN32_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WIN32_PROCESS_TERMINATE = 0x0001
_WIN32_PROCESS_SYNCHRONIZE = 0x00100000
_WIN32_TH32CS_SNAPPROCESS = 0x00000002
_WIN32_STILL_ACTIVE = 259

os.environ["PYTHONUTF8"] = "1"
if hasattr(sys.stdout, "reconfigure"):
  sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
  sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def _score_window_title(title: str) -> int:
  """Prefers CAD/ECAD document titles over floating dialogs when choosing MainWindowTitle."""
  text = str(title or "").strip()
  if not text:
    return 0
  low = text.lower()
  if any(
      ext in low
      for ext in (
          ".prjpcb",
          ".pcbdoc",
          ".schdoc",
          ".asc",
          ".ipt",
          ".iam",
          ".idw",
          ".dwg",
          ".f3d",
          ".catpart",
          ".catproduct",
      )
  ):
    return 2
  if any(
      app in low
      for app in ("altium", "ltspice", "inventor", "fusion", "autocad", "catia")
  ):
    return 1
  return 0


def _is_blocking_dialog_window(
    cls_name: str,
    title_str: str,
    owner_hwnd: Any,
    owner_enabled: bool = True,
) -> bool:
  """Returns True for `#32770` dialogs or modal popups disabling their owner."""
  if cls_name == "#32770":
    return True
  return bool(
      owner_hwnd
      and (not owner_enabled)
      and title_str
      and _score_window_title(title_str) == 0
  )


def find_active_processes(
    target_names: Sequence[str] = ("x2", "ltspice", "xviix64", "xviix86"),
) -> list[dict[str, Any]]:
  """Enumerates matching Win32 processes and their visible window titles."""
  out = []
  targets = {n.lower() for n in target_names}
  try:

    class _PROCESSENTRY32W(ctypes.Structure):  # pylint: disable=invalid-name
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
          ("szExeFile", ctypes.c_wchar * 260),
      ]

    win_dll_cls: Any = getattr(ctypes, "WinDLL", None)
    if not callable(win_dll_cls):
      return out
    kernel32: Any = win_dll_cls("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESSENTRY32W),
    ]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESSENTRY32W),
    ]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    snap = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
    invalid = ctypes.c_void_p(-1).value
    if not snap or snap == invalid:
      return out
    try:
      entry = _PROCESSENTRY32W()
      entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)  # pylint: disable=invalid-name
      if kernel32.Process32FirstW(snap, ctypes.byref(entry)):
        while True:
          exe_stem = os.path.splitext(entry.szExeFile)[0]
          if exe_stem.lower() in targets:
            out.append({
                "Id": int(entry.th32ProcessID),
                "ProcessName": exe_stem,
                "MainWindowTitle": "",
                "WindowTitles": [],
            })
          if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
            break
    finally:
      kernel32.CloseHandle(snap)

    if out:
      pid_map = {p["Id"]: p for p in out}
      try:
        win_functype: Any = getattr(ctypes, "WINFUNCTYPE", None)
        if not callable(win_functype):
          return out
        user32: Any = win_dll_cls("user32", use_last_error=True)
        enum_cb_type = win_functype(
            wintypes.BOOL, wintypes.HWND, wintypes.LPARAM
        )
        user32.EnumWindows.argtypes = [enum_cb_type, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.DWORD),
        ]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [
            wintypes.HWND,
            ctypes.c_wchar_p,
            ctypes.c_int,
        ]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetClassNameW.argtypes = [
            wintypes.HWND,
            ctypes.c_wchar_p,
            ctypes.c_int,
        ]
        user32.GetClassNameW.restype = ctypes.c_int
        user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetWindow.restype = wintypes.HWND
        user32.IsWindowEnabled.argtypes = [wintypes.HWND]
        user32.IsWindowEnabled.restype = wintypes.BOOL

        def _enum_cb(hwnd, lparam):
          del lparam
          pid = wintypes.DWORD(0)
          user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
          rec = pid_map.get(int(pid.value))
          if rec is not None and user32.IsWindowVisible(hwnd):
            n = user32.GetWindowTextLengthW(hwnd)
            title_str = ""
            if n > 0:
              buf = ctypes.create_unicode_buffer(n + 1)
              user32.GetWindowTextW(hwnd, buf, n + 1)
              title_str = str(buf.value or "").strip()
            if title_str:
              titles_list = rec.setdefault("WindowTitles", [])
              if title_str not in titles_list:
                titles_list.append(title_str)
              cur_title = rec.get("MainWindowTitle") or ""
              if not cur_title or _score_window_title(
                  title_str
              ) > _score_window_title(cur_title):
                rec["MainWindowTitle"] = title_str
            cls_buf = ctypes.create_unicode_buffer(128)
            cls_len = user32.GetClassNameW(hwnd, cls_buf, 128)
            cls_name = str(cls_buf.value or "").strip() if cls_len > 0 else ""
            owner_hwnd = user32.GetWindow(hwnd, 4)  # GW_OWNER = 4
            owner_enabled = (
                bool(user32.IsWindowEnabled(owner_hwnd)) if owner_hwnd else True
            )
            if _is_blocking_dialog_window(
                cls_name, title_str, owner_hwnd, owner_enabled
            ):
              dlgs = rec.setdefault("BlockingDialogs", [])
              hwnd_int = int(hwnd or 0)
              if not any(d.get("hwnd") == hwnd_int for d in dlgs):
                dlgs.append({
                    "hwnd": hwnd_int,
                    "pid": int(pid.value),
                    "class_name": cls_name,
                    "title": title_str,
                })
          return True

        user32.EnumWindows(enum_cb_type(_enum_cb), 0)
      except Exception:
        pass
  except Exception:
    pass
  return out


_find_active_processes = find_active_processes


def sample_win32_process_tree_activity(pid_num: int) -> dict[str, Any]:
  """Samples aggregate CPU time and Read/Write/Other I/O across a Win32 PID tree."""
  if os.name != "nt" or pid_num <= 0:
    return {"available": False, "proc_tree_count": 0}
  try:
    win_dll_cls: Any = getattr(ctypes, "WinDLL", None)
    if not callable(win_dll_cls):
      return {"available": False, "proc_tree_count": 0}
    k32: Any = win_dll_cls("kernel32", use_last_error=True)

    class _Pe32W(ctypes.Structure):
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

    class _IoCounters(ctypes.Structure):
      _fields_ = [
          ("ReadOperationCount", ctypes.c_uint64),
          ("WriteOperationCount", ctypes.c_uint64),
          ("OtherOperationCount", ctypes.c_uint64),
          ("ReadTransferCount", ctypes.c_uint64),
          ("WriteTransferCount", ctypes.c_uint64),
          ("OtherTransferCount", ctypes.c_uint64),
      ]

    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    k32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.Process32FirstW.restype = wintypes.BOOL
    k32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.Process32NextW.restype = wintypes.BOOL
    k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.GetExitCodeProcess.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD),
    ]
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.GetProcessTimes.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
    ]
    k32.GetProcessTimes.restype = ctypes.c_int
    k32.GetProcessIoCounters.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.GetProcessIoCounters.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_int

    children_by_ppid: dict[int, list[int]] = {}
    snap = k32.CreateToolhelp32Snapshot(_WIN32_TH32CS_SNAPPROCESS, 0)
    invalid_h = ctypes.c_void_p(-1).value
    if snap and snap != invalid_h:
      try:
        pe = _Pe32W()
        pe.dwSize = ctypes.sizeof(_Pe32W)  # pylint: disable=invalid-name
        ok = k32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
          cpid = int(pe.th32ProcessID)
          ppid = int(pe.th32ParentProcessID)
          if cpid > 0:
            children_by_ppid.setdefault(ppid, []).append(cpid)
          ok = k32.Process32NextW(snap, ctypes.byref(pe))
      finally:
        k32.CloseHandle(snap)

    tree_pids: list[int] = [pid_num]
    seen: set[int] = {pid_num}
    idx = 0
    while idx < len(tree_pids):
      cur_p = tree_pids[idx]
      idx += 1
      for ch in children_by_ppid.get(cur_p, ()):
        if ch not in seen:
          seen.add(ch)
          tree_pids.append(ch)

    total_cpu_s = 0.0
    total_io_bytes = 0
    sampled = 0
    for proc_pid in tree_pids:
      handle = k32.OpenProcess(
          _WIN32_PROCESS_QUERY_LIMITED_INFORMATION, 0, proc_pid
      )
      if not handle:
        continue
      try:
        ec = wintypes.DWORD(0)
        if (
            not k32.GetExitCodeProcess(handle, ctypes.byref(ec))
            or int(ec.value) != _WIN32_STILL_ACTIVE
        ):
          continue
        c_ft = ctypes.c_uint64(0)
        e_ft = ctypes.c_uint64(0)
        k_ft = ctypes.c_uint64(0)
        u_ft = ctypes.c_uint64(0)
        got = False
        if k32.GetProcessTimes(
            handle,
            ctypes.byref(c_ft),
            ctypes.byref(e_ft),
            ctypes.byref(k_ft),
            ctypes.byref(u_ft),
        ):
          total_cpu_s += (k_ft.value + u_ft.value) / 10_000_000.0
          got = True
        io_c = _IoCounters()
        if k32.GetProcessIoCounters(handle, ctypes.byref(io_c)):
          total_io_bytes += (
              int(io_c.ReadTransferCount)
              + int(io_c.WriteTransferCount)
              + int(io_c.OtherTransferCount)
          )
          got = True
        if got:
          sampled += 1
      finally:
        k32.CloseHandle(handle)
    return {
        "available": sampled > 0,
        "cpu_time_s": round(total_cpu_s, 4),
        "io_total_bytes": int(total_io_bytes),
        "proc_tree_count": sampled,
    }
  except Exception:
    return {"available": False, "proc_tree_count": 0}


_sample_win32_process_tree_activity = sample_win32_process_tree_activity


def terminate_win32_process_tree(
    pid_num: int,
    *,
    verify_exit: bool = True,
    already_exited_stopped: bool = False,
) -> tuple[bool, bool] | None:
  """Walks and terminates creation-time-verified Windows descendants.

  Args:
    pid_num: Root Windows process ID to terminate along with its verified
      descendants.
    verify_exit: Whether to re-check creation times after termination to confirm
      the root and all descendants exited.
    already_exited_stopped: Value returned for `root_stopped` when `pid_num` is
      already not running before snapshot enumeration.

  Returns:
    `(root_stopped, all_exited)` on completion, or `None` when Win32 Toolhelp32
    APIs are unavailable or fail so callers can apply their own fallback policy.
  """
  if pid_num <= 0 or os.name != "nt":
    return None
  try:
    win_dll_cls: Any = getattr(ctypes, "WinDLL", None)
    if not callable(win_dll_cls):
      return None
    k32: Any = win_dll_cls("kernel32", use_last_error=True)

    class _Pe32W(ctypes.Structure):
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

    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    k32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.Process32FirstW.restype = wintypes.BOOL
    k32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.Process32NextW.restype = wintypes.BOOL
    k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.GetExitCodeProcess.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD),
    ]
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.GetProcessTimes.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
    ]
    k32.GetProcessTimes.restype = ctypes.c_int
    k32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    k32.TerminateProcess.restype = wintypes.BOOL
    k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_int

    def _get_live_creation_ft(target_pid: int) -> int | None:
      handle = k32.OpenProcess(
          _WIN32_PROCESS_QUERY_LIMITED_INFORMATION, 0, target_pid
      )
      if not handle:
        return None
      try:
        ec = wintypes.DWORD(0)
        if (
            not k32.GetExitCodeProcess(handle, ctypes.byref(ec))
            or int(ec.value) != _WIN32_STILL_ACTIVE
        ):
          return None
        c_ft = ctypes.c_uint64(0)
        e_ft = ctypes.c_uint64(0)
        k_ft = ctypes.c_uint64(0)
        u_ft = ctypes.c_uint64(0)
        if not k32.GetProcessTimes(
            handle,
            ctypes.byref(c_ft),
            ctypes.byref(e_ft),
            ctypes.byref(k_ft),
            ctypes.byref(u_ft),
        ):
          return None
        return int(c_ft.value)
      finally:
        k32.CloseHandle(handle)

    root_cft_opt = _get_live_creation_ft(pid_num)
    if root_cft_opt is None:
      return already_exited_stopped, False
    root_cft: int = root_cft_opt if root_cft_opt is not None else 0

    children_by_ppid: dict[int, list[int]] = {}
    snap = k32.CreateToolhelp32Snapshot(_WIN32_TH32CS_SNAPPROCESS, 0)
    invalid_h = ctypes.c_void_p(-1).value
    if not snap or snap == invalid_h:
      return None
    try:
      pe = _Pe32W()
      pe.dwSize = ctypes.sizeof(_Pe32W)  # pylint: disable=invalid-name
      ok = k32.Process32FirstW(snap, ctypes.byref(pe))
      while ok:
        cpid = int(pe.th32ProcessID)
        ppid = int(pe.th32ParentProcessID)
        if cpid > 0:
          children_by_ppid.setdefault(ppid, []).append(cpid)
        ok = k32.Process32NextW(snap, ctypes.byref(pe))
    finally:
      k32.CloseHandle(snap)

    tree_pids: list[int] = [pid_num]
    tree_cfts: dict[int, int] = {pid_num: root_cft}
    idx = 0
    while idx < len(tree_pids):
      cur_p = tree_pids[idx]
      idx += 1
      parent_cft = tree_cfts[cur_p]
      for ch in children_by_ppid.get(cur_p, ()):
        if ch in tree_cfts:
          continue
        ch_cft = _get_live_creation_ft(ch)
        if ch_cft is not None and ch_cft >= parent_cft:
          tree_cfts[ch] = ch_cft
          tree_pids.append(ch)

    for target_pid in reversed(tree_pids):
      handle = k32.OpenProcess(
          _WIN32_PROCESS_TERMINATE | _WIN32_PROCESS_SYNCHRONIZE, 0, target_pid
      )
      if not handle:
        continue
      try:
        if k32.TerminateProcess(handle, 1):
          k32.WaitForSingleObject(handle, 3000)
      finally:
        k32.CloseHandle(handle)

    if not verify_exit:
      return True, True
    root_after = _get_live_creation_ft(pid_num)
    root_stopped = root_after is None or root_after != root_cft
    all_exited = True
    for tid, orig_cft in tree_cfts.items():
      cur_cft = _get_live_creation_ft(tid)
      if cur_cft is not None and cur_cft == orig_cft:
        all_exited = False
        break
    return root_stopped, bool(root_stopped and all_exited)
  except Exception:
    return None
