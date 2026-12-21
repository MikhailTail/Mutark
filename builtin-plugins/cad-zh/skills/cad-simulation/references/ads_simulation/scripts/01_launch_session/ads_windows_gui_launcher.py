"""Keysight ADS 2027 Windows Interactive GUI Launcher, Preflight & Session Discovery.

Verified against Keysight ADS 2027 (`ads.exe` / `hpeesofde.exe` / `agsl.dll`)
on Windows interactive desktop sessions:
- Preflights `Path.home()` and `cwd` with `os.scandir()` + `stat()` to catch
  unreadable `Protected` (`mode=0o700`, `Owner=BUILTIN\\Administrators`)
  subdirectories such as `.pytest_cache` before
  `EEsof_License_Tools\\bin\\agsl.dll`
  aborts startup with `std::filesystem::filesystem_error`
  (`directory_entry::refresh: Access is denied`, `0xE06D7363` -> `0xC0000409`).
- Probes `~/hpeesof/de/sessions/*.json` over TCP `127.0.0.1:<rpyc_port>` to
  return live running ADS GUI sessions (`reuse_existing=True`) and prune stale
  session JSON/key files left behind by crashed or terminated `hpeesofde.exe`
  processes.
- Launches `<HPEESOF_DIR>/bin/ads.exe` with `cwd=str(Path.home())`, polls
  visible windows, auto-dismisses the modal Qt6 `Keysight License Warning`
  window (`class = "Qt6*QWindowIcon"`, zero Win32 `Button` child controls) via
  `PostMessageW(hwnd, WM_CLOSE, 0, 0)`, waits for both the main
  `Advanced Design System` window and a live RPyC port, and optionally saves a
  downscaled (`<= 1500 px`) `PrintWindow` verification PNG.

Run this script inside the logged-on user's desktop session via a scheduled
task (`schtasks /Create ... /IT /RU <DOMAIN>\\<USER>` WITHOUT `/RL HIGHEST`,
matching Medium-integrity desktop shortcuts so saved workspace files keep normal
user ACLs).
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import glob
import json
import os
import pathlib
import socket
import subprocess
import sys
import time
from typing import Any

CREATE_NO_WINDOW = 0x08000000
WM_CLOSE = 0x0010
BM_CLICK = 0x00F5
PW_RENDERFULLCONTENT = 0x00000002


def preflight_agsl_scan_dirs(
    *scan_dirs: pathlib.Path,
) -> list[dict[str, str]]:
  """Scan directories read by `agsl.dll` at ADS startup for Access-Denied traps.

  `EEsof_License_Tools\\bin\\agsl.dll` iterates both `cwd` and `%USERPROFILE%`
  using `std::filesystem::directory_iterator` without `skip_permission_denied`.
  Any entry whose metadata refresh or directory read raises `PermissionError`
  (for example `%USERPROFILE%\\.pytest_cache` created with `mode=0o700` from an
  elevated SSH session) causes `hpeesofde.exe` to abort before opening any GUI
  window.

  Args:
    *scan_dirs: Directories to inspect (defaults to `Path.home()` and `cwd`).

  Returns:
    List of offending entry dicts (`{"dir": ..., "entry": ..., "error": ...}`).
  """
  targets = list(scan_dirs) or [pathlib.Path.home(), pathlib.Path.cwd()]
  seen: set[str] = set()
  violations: list[dict[str, str]] = []
  for raw_dir in targets:
    norm = os.path.normcase(os.path.abspath(str(raw_dir)))
    if norm in seen:
      continue
    seen.add(norm)
    try:
      with os.scandir(raw_dir) as it:
        for entry in it:
          try:
            st = entry.stat(follow_symlinks=False)
            if entry.is_dir(follow_symlinks=False) and entry.name.startswith(
                ".pytest_cache"
            ):
              os.listdir(entry.path)
            _ = st.st_mode
          except PermissionError as exc:
            violations.append({
                "dir": str(raw_dir),
                "entry": entry.path,
                "error": repr(exc),
            })
    except PermissionError as exc:
      violations.append({
          "dir": str(raw_dir),
          "entry": str(raw_dir),
          "error": repr(exc),
      })
  return violations


def _is_tcp_port_open(port: int, timeout_s: float = 0.75) -> bool:
  """Return True if 127.0.0.1:<port> accepts a TCP connection."""
  try:
    with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout_s):
      return True
  except OSError:
    return False


def _running_hpeesofde_pids() -> set[int]:
  """Return active `hpeesofde.exe` PIDs on Windows (empty set on non-Windows)."""
  if sys.platform != "win32":
    return set()
  res = subprocess.run(
      ["tasklist", "/FI", "IMAGENAME eq hpeesofde.exe", "/FO", "CSV", "/NH"],
      capture_output=True,
      text=True,
      check=False,
      creationflags=CREATE_NO_WINDOW,
  )
  pids: set[int] = set()
  for line in res.stdout.splitlines():
    if "hpeesofde.exe" in line.lower():
      parts = [part.strip('"') for part in line.split('","')]
      if len(parts) >= 2 and parts[1].isdigit():
        pids.add(int(parts[1]))
  return pids


def discover_live_ads_sessions(
    sessions_dir: pathlib.Path | None = None,
    prune_stale: bool = True,
) -> dict[str, Any]:
  """Inspect `~/hpeesof/de/sessions/*.json`, verify live RPyC TCP ports, and optionally prune dead files.

  Args:
    sessions_dir: Optional override for `~/hpeesof/de/sessions`.
    prune_stale: Remove `.json` (and matching `keys/*.key`) when TCP port is
      closed and the recorded PID is not running.

  Returns:
    Dict with `"live"` session list and `"pruned"` file paths.
  """
  sess_root = sessions_dir or (
      pathlib.Path.home() / "hpeesof" / "de" / "sessions"
  )
  live_pids = _running_hpeesofde_pids()
  live: list[dict[str, Any]] = []
  pruned: list[str] = []

  for sf_str in sorted(glob.glob(str(sess_root / "*.json"))):
    sf = pathlib.Path(sf_str)
    try:
      data = json.loads(sf.read_text(encoding="utf-8"))
    except (OSError, ValueError):
      continue
    port = data.get("rpyc_port") or data.get("port")
    pid = data.get("pid")
    port_ok = bool(port) and _is_tcp_port_open(int(port))
    pid_ok = (
        (int(pid) in live_pids)
        if (sys.platform == "win32" and pid)
        else port_ok
    )
    if port_ok:
      live.append({
          "file": str(sf),
          "pid": int(pid) if pid else None,
          "rpyc_port": int(port),
          "data": data,
      })
    elif prune_stale and not pid_ok:
      try:
        sf.unlink()
        pruned.append(str(sf))
      except OSError:
        pass
      key_file = sess_root / "keys" / f"{sf.stem}.key"
      if key_file.is_file():
        try:
          key_file.unlink()
          pruned.append(str(key_file))
        except OSError:
          pass
  return {"live": live, "pruned": pruned}


def _list_visible_ads_windows() -> list[dict[str, Any]]:
  """Enumerate visible ADS / Keysight top-level windows on Windows."""
  if sys.platform != "win32":
    return []
  user32 = ctypes.windll.user32
  wndenumproc = ctypes.WINFUNCTYPE(
      ctypes.c_bool, wintypes.HWND, wintypes.LPARAM
  )
  live_pids = _running_hpeesofde_pids()
  wins: list[dict[str, Any]] = []

  def _get_text(hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
      return ""
    buf = ctypes.create_unicode_buffer(length + 2)
    user32.GetWindowTextW(hwnd, buf, length + 2)
    return buf.value

  def _get_class(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value

  def _enum_children(hwnd: int) -> list[dict[str, Any]]:
    children: list[dict[str, Any]] = []

    def _child_cb(ch: int, _: int) -> bool:
      children.append({
          "hwnd": int(ch),
          "class": _get_class(ch),
          "text": _get_text(ch),
          "id": int(user32.GetDlgCtrlID(ch)),
      })
      return True

    user32.EnumChildWindows(hwnd, wndenumproc(_child_cb), 0)
    return children

  def _win_cb(hwnd: int, _: int) -> bool:
    if not user32.IsWindowVisible(hwnd):
      return True
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    title = _get_text(hwnd)
    cls = _get_class(hwnd)
    t_low = title.lower()
    if (
        pid.value in live_pids
        or "keysight" in t_low
        or "advanced design system" in t_low
        or "ads 2027" in t_low
    ):
      rect = wintypes.RECT()
      user32.GetWindowRect(hwnd, ctypes.byref(rect))
      wins.append({
          "hwnd": int(hwnd),
          "pid": int(pid.value),
          "class": cls,
          "title": title,
          "rect": [rect.left, rect.top, rect.right, rect.bottom],
          "children": _enum_children(hwnd)[:20],
      })
    return True

  user32.EnumWindows(wndenumproc(_win_cb), 0)
  return wins


def dismiss_ads_startup_modals(
    wins: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
  """Dismiss modal startup warnings such as the Qt6 `Keysight License Warning`.

  In ADS 2027, `Keysight License Warning` renders as a top-level Qt6 window
  (`Qt6*QWindowIcon`) with zero Win32 `Button` child controls, so `BM_CLICK`
  alone cannot close it. Posting `WM_CLOSE` cleanly dismisses the warning and
  allows `hpeesofde.exe` to proceed to the main window and `ADS_STARTUP_FILE`.

  Args:
    wins: Optional pre-fetched window list from `_list_visible_ads_windows()`.

  Returns:
    List of dismissed modal window descriptors.
  """
  if sys.platform != "win32":
    return []
  user32 = ctypes.windll.user32
  dismissed: list[dict[str, Any]] = []
  for win in wins if wins is not None else _list_visible_ads_windows():
    t_low = win["title"].lower()
    is_main = "advanced design system" in t_low or "(main)" in t_low
    if is_main:
      continue
    if "warning" in t_low or "license" in t_low or win["class"] == "#32770":
      clicked_child = False
      for ch in win["children"]:
        if ch["class"] == "Button" and (
            ch["id"] in (1, 2) or "ok" in ch["text"].lower()
        ):
          user32.PostMessageW(ch["hwnd"], BM_CLICK, 0, 0)
          clicked_child = True
          break
      if not clicked_child:
        user32.PostMessageW(win["hwnd"], WM_CLOSE, 0, 0)
      dismissed.append({
          "hwnd": win["hwnd"],
          "pid": win["pid"],
          "class": win["class"],
          "title": win["title"],
          "method": "BM_CLICK" if clicked_child else "WM_CLOSE",
      })
  return dismissed


def capture_window_png(
    hwnd: int, out_path: pathlib.Path, max_dim: int = 1500
) -> list[int]:
  """Capture a Win32 window via `PrintWindow` (`PW_RENDERFULLCONTENT`) and downscale to <= max_dim."""
  if sys.platform != "win32":
    raise RuntimeError("capture_window_png requires Windows (win32).")
  from PIL import Image  # pylint: disable=g-import-not-at-top

  user32 = ctypes.windll.user32
  gdi32 = ctypes.windll.gdi32

  rect = wintypes.RECT()
  user32.GetWindowRect(hwnd, ctypes.byref(rect))
  w = max(1, rect.right - rect.left)
  h = max(1, rect.bottom - rect.top)

  hwnd_dc = user32.GetWindowDC(hwnd)
  mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
  bmp = gdi32.CreateCompatibleBitmap(hwnd_dc, w, h)
  old = gdi32.SelectObject(mem_dc, bmp)
  user32.PrintWindow(hwnd, mem_dc, PW_RENDERFULLCONTENT)

  class _BitmapInfoHeader(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]

  bmi = _BitmapInfoHeader()
  bmi.biSize = ctypes.sizeof(_BitmapInfoHeader)
  bmi.biWidth = w
  bmi.biHeight = -h
  bmi.biPlanes = 1
  bmi.biBitCount = 32
  bmi.biCompression = 0
  buf = ctypes.create_string_buffer(w * h * 4)
  gdi32.GetDIBits(mem_dc, bmp, 0, h, buf, ctypes.byref(bmi), 0)

  gdi32.SelectObject(mem_dc, old)
  gdi32.DeleteObject(bmp)
  gdi32.DeleteDC(mem_dc)
  user32.ReleaseDC(hwnd, hwnd_dc)

  img = Image.frombuffer("RGBA", (w, h), buf, "raw", "BGRA", 0, 1).convert(
      "RGB"
  )
  bbox = img.getbbox()
  if bbox:
    img = img.crop(bbox)
  mw, mh = img.size
  if max(mw, mh) > max_dim:
    scale = float(max_dim) / float(max(mw, mh))
    img = img.resize((int(mw * scale), int(mh * scale)), Image.LANCZOS)
  out_path.parent.mkdir(parents=True, exist_ok=True)
  img.save(out_path, format="PNG")
  return list(img.size)


def ensure_ads_gui_session(
    hpeesof_dir: str | None = None,
    timeout_s: float = 45.0,
    screenshot_path: str | None = None,
    reuse_existing: bool = True,
    prune_stale: bool = True,
) -> dict[str, Any]:
  """Preflight `%USERPROFILE%`, reuse or launch ADS 2027 GUI on Windows, and return live RPyC session metadata.

  Args:
    hpeesof_dir: Path to Keysight ADS installation directory (or `HPEESOF_DIR`).
    timeout_s: Seconds to wait for the main window and live RPyC session JSON.
    screenshot_path: Optional output `.png` path for visual verification.
    reuse_existing: Attach/return immediately if a live RPyC session already
      exists instead of spawning a second `hpeesofde.exe`.
    prune_stale: Delete dead `~/hpeesof/de/sessions/*.json` files first.

  Returns:
    Status dictionary containing `ok`, `reused`, `sessions`, `pruned_files`,
    `warnings_dismissed`, and `main_window`.
  """
  home_dir = pathlib.Path.home()
  violations = preflight_agsl_scan_dirs(home_dir, pathlib.Path.cwd())
  if violations:
    details = "; ".join(f"{v['entry']} ({v['error']})" for v in violations)
    raise PermissionError(
        "ADS startup preflight failed: unreadable directory entries in "
        f"%USERPROFILE%/cwd would crash agsl.dll ({details}). Remove the "
        "Protected Administrators-only folder (e.g. .pytest_cache) and set "
        "PYTEST_ADDOPTS=-p no:cacheprovider before launching ADS."
    )

  discovery = discover_live_ads_sessions(prune_stale=prune_stale)
  status: dict[str, Any] = {
      "ok": False,
      "reused": False,
      "pruned_files": discovery["pruned"],
      "warnings_dismissed": [],
      "sessions": discovery["live"],
  }

  if reuse_existing and discovery["live"]:
    status["ok"] = True
    status["reused"] = True
    wins = _list_visible_ads_windows()
    main_wins = [
        w
        for w in wins
        if (
            "advanced design system" in w["title"].lower()
            or "ads 2027" in w["title"].lower()
        )
        and (w["rect"][2] - w["rect"][0]) > 300
    ]
    if main_wins:
      status["main_window"] = main_wins[-1]
      if screenshot_path:
        status["screenshot_size"] = capture_window_png(
            main_wins[-1]["hwnd"], pathlib.Path(screenshot_path)
        )
    return status

  resolved_dir = hpeesof_dir or os.environ.get("HPEESOF_DIR", "")
  if not resolved_dir:
    raise ValueError("Pass hpeesof_dir or set HPEESOF_DIR in the environment.")
  ads_exe = pathlib.Path(resolved_dir) / "bin" / "ads.exe"
  if not ads_exe.is_file():
    raise FileNotFoundError(f"ADS launcher not found: {ads_exe}")

  t0 = time.time()
  subprocess.Popen(
      [str(ads_exe)],
      cwd=str(home_dir),
      creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0,
  )

  main_win: dict[str, Any] | None = None
  while time.time() - t0 < timeout_s:
    time.sleep(1.5)
    wins = _list_visible_ads_windows()
    dismissed = dismiss_ads_startup_modals(wins)
    if dismissed:
      status["warnings_dismissed"].extend(dismissed)
    for win in wins:
      t_low = win["title"].lower()
      if "advanced design system" in t_low or "ads 2027" in t_low:
        if (win["rect"][2] - win["rect"][0]) > 300:
          main_win = win

    cur_sessions = discover_live_ads_sessions(prune_stale=False)["live"]
    if main_win and cur_sessions:
      time.sleep(1.5)
      for w2 in _list_visible_ads_windows():
        if w2["hwnd"] == main_win["hwnd"]:
          main_win = w2
      status["ok"] = True
      status["elapsed_s"] = round(time.time() - t0, 2)
      status["main_window"] = main_win
      status["sessions"] = cur_sessions
      if screenshot_path:
        status["screenshot_size"] = capture_window_png(
            main_win["hwnd"], pathlib.Path(screenshot_path)
        )
      return status

  status["elapsed_s"] = round(time.time() - t0, 2)
  status["final_windows"] = _list_visible_ads_windows()
  return status


def main() -> int:
  parser = argparse.ArgumentParser(
      description=(
          "Preflight %USERPROFILE%, prune dead ADS sessions, and launch or "
          "reuse Keysight ADS 2027 GUI on Windows."
      )
  )
  parser.add_argument(
      "--hpeesof-dir",
      default=None,
      help="Keysight ADS root directory (defaults to HPEESOF_DIR).",
  )
  parser.add_argument(
      "--timeout",
      type=float,
      default=45.0,
      help="Startup timeout in seconds (default: 45).",
  )
  parser.add_argument(
      "--screenshot",
      default=None,
      help="Optional path to save a downscaled verification PNG.",
  )
  parser.add_argument(
      "--status-json",
      default=None,
      help="Optional path to write the JSON status report.",
  )
  parser.add_argument(
      "--check-only",
      action="store_true",
      help="Only run agsl.dll directory preflight and live session discovery.",
  )
  parser.add_argument(
      "--force-new",
      action="store_true",
      help="Launch a new ADS instance even if a live RPyC session exists.",
  )
  args = parser.parse_args()

  if args.check_only:
    violations = preflight_agsl_scan_dirs(
        pathlib.Path.home(), pathlib.Path.cwd()
    )
    sessions = discover_live_ads_sessions(prune_stale=True)
    result = {
        "ok": not violations,
        "preflight_violations": violations,
        "live_sessions": sessions["live"],
        "pruned_files": sessions["pruned"],
    }
  else:
    result = ensure_ads_gui_session(
        hpeesof_dir=args.hpeesof_dir,
        timeout_s=args.timeout,
        screenshot_path=args.screenshot,
        reuse_existing=not args.force_new,
        prune_stale=True,
    )

  payload = json.dumps(result, indent=2)
  if args.status_json:
    out_file = pathlib.Path(args.status_json)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(payload + "\n", encoding="utf-8")
  print(payload)
  return 0 if result.get("ok") else 1


if __name__ == "__main__":
  sys.exit(main())
