"""Automatic Cadence Sigrity and PSpice A/D license suite selector, Suite Manager seat inspector, and environment sanitizer.

Status: verified on the Windows execution host (Cadence Sigrity PowerSI /
PowerDC, Cadence Sigrity Suite Manager, and Cadence SPB PSpice A/D).
De-identified for filing: the install roots now come from arguments or the
SIGRITY_ROOT / CDS_SPB_ROOT environment variables (set per site)
instead of fixed local install paths.

Capabilities:
  1. Environment sanitization (`build_clean_spb_env`,
  `build_clean_sigrity_env`):
     Ensures `CDSROOT`, `CDS_INST_DIR`, and `PATH` point to a single Cadence
     installation root so `pspice.exe` / `allegro.exe` never trigger the modal
     error: "The selected tool cannot be launched from this installation because
     one of the Cadence tools available in this installation is already running
     from a different installation."
  2. Sigrity command-line suite flag (`-PSPowerSI_II`, `-PSPowerDC`) and
     GUI modal auto-selector (`handle_sigrity_choose_license_suites`):
     Detects the Qt5 modal dialog `Choose License Suites`, checks ONLY the
     licensed `PowerSI II` row `(l + 0.045*w, t + 0.515*h)` (never `Choose all`,
     which also selects 0-seat legacy suites and triggers `No license
     available.`),
     checks `Save the chosen suites and do not prompt again` `(l + 0.275*w, b -
     0.095*h)`,
     and clicks `Close` `(r - 0.090*w, b - 0.095*h)`.
  3. Sigrity Suite Manager `Who is using` inspector
  (`inspect_sigrity_suite_manager_users`):
     When `No license available.` occurs, dismisses the dialog, opens or focuses
     `Cadence Sigrity Suite Manager` (`SigritySuiteManager.exe`), selects
     `LayoutWorkbench` (`PowerSI_II`) / `PowerDC`, clicks `[Who is using]`,
     and captures the `User List` window (`User | Node | # License`) so the
     agent can see who holds the seats and skip Cadence if 0 seats are free.
  4. PSpice A/D suite chooser (`auto_select_pspice_suite`):
     Detects `PSpice AD Product Choices` (`#32770`), checks `Use as
     default`,
     iterates through available suites in the `ListBox` (preferring
     `Allegro PSpice(R) System Designer`, `OrCAD PSpice Designer Plus`,
     `OrCAD PSpice Designer`), clicks `OK`, and automatically handles
     `Suite Licensing Error` (`Yes` to retry next suite) until checkout
     succeeds.
  5. Proactive DPI-aware foreground window screenshot verification
  (`grab_window_png`):
     Uses `SetProcessDpiAwareness(2)` and `VK_MENU` foreground unlock to bring
     the target window to the front and capture a downscaled (`<= 1600 px`) PNG
     so the agent always inspects GUI state itself via `read_file`.
"""

import ctypes
from ctypes import wintypes
import json
import os
import pathlib
import subprocess
import sys
import time
import traceback

LB_GETCOUNT = 0x018B
LB_GETTEXT = 0x0189
LB_GETTEXTLEN = 0x018A
LB_SETCURSEL = 0x0186
LBN_SELCHANGE = 1
BM_GETCHECK = 0x00F0
BM_CLICK = 0x00F5
BST_CHECKED = 1
CREATE_NO_WINDOW = 0x08000000
WM_CLOSE = 0x0010


def ensure_dpi_aware() -> None:
  """Set Per-Monitor DPI awareness so GetWindowRect, SetCursorPos, and ImageGrab share 1:1 coordinates."""
  if sys.platform != "win32":
    return
  try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
  except Exception:  # pylint: disable=broad-except
    try:
      ctypes.windll.user32.SetProcessDPIAware()
    except Exception:  # pylint: disable=broad-except
      pass


def force_foreground(hwnd: int) -> None:
  """Bypass Windows Foreground Lock using Alt key event + SetWindowPos TOPMOST."""
  if sys.platform != "win32":
    return
  user32 = ctypes.windll.user32
  try:
    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    user32.keybd_event(0x12, 0, 0, 0)  # VK_MENU down
    user32.SetForegroundWindow(hwnd)
    user32.BringWindowToTop(hwnd)
    user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040)
    user32.keybd_event(0x12, 0, 2, 0)  # VK_MENU up
    time.sleep(0.3)
  except Exception:  # pylint: disable=broad-except
    pass


def unset_topmost(hwnd: int) -> None:
  """Restore normal Z-order after capturing a window."""
  if sys.platform != "win32":
    return
  try:
    ctypes.windll.user32.SetWindowPos(hwnd, -2, 0, 0, 0, 0, 0x0001 | 0x0002)
  except Exception:  # pylint: disable=broad-except
    pass


def build_clean_spb_env(
    spb_root: str | None = None,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
  """Return a sanitized environment dict for launching SPB tools (PSpice, Allegro).

  Removes conflicting Cadence roots (e.g. SPB_22.1 or Sigrity) from PATH and
  sets CDSROOT / CDS_INST_DIR to spb_root so cdsMsgServer / cdsNameServer never
  reject the launch with a cross-installation conflict dialog. Raises
  ValueError when neither spb_root nor CDS_SPB_ROOT is given.
  """
  spb_root = spb_root or os.environ.get("CDS_SPB_ROOT", "")
  if not spb_root:
    raise ValueError("pass spb_root or set CDS_SPB_ROOT")
  env = dict(base_env if base_env is not None else os.environ)
  env["CDSROOT"] = spb_root
  env["CDS_INST_DIR"] = spb_root
  old_path = env.get("PATH", "")
  spb_norm = spb_root.lower().replace("/", "\\")
  clean_parts = []
  for p in old_path.split(";"):
    if not p:
      continue
    pl = p.lower().replace("/", "\\")
    if ("cadence" in pl or "sigrity" in pl) and spb_norm not in pl:
      continue
    clean_parts.append(p)
  prepend = [
      rf"{spb_root}\tools\bin",
      rf"{spb_root}\tools\pspice",
      rf"{spb_root}\tools\capture",
      rf"{spb_root}\tools\fet\bin",
      rf"{spb_root}\tools\pcb\bin",
      rf"{spb_root}\OpenAccess\bin\win32\opt",
  ]
  env["PATH"] = ";".join(prepend + clean_parts)
  return env


def build_clean_sigrity_env(
    sigrity_root: str | None = None,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
  """Return a sanitized environment dict for launching Sigrity tools (PowerSI, PowerDC).

  Raises ValueError when neither sigrity_root nor SIGRITY_ROOT is given.
  """
  sigrity_root = sigrity_root or os.environ.get("SIGRITY_ROOT", "")
  if not sigrity_root:
    raise ValueError("pass sigrity_root or set SIGRITY_ROOT")
  env = dict(base_env if base_env is not None else os.environ)
  env["SIGRITY_EDA_DIR"] = sigrity_root
  old_path = env.get("PATH", "")
  prepend = [
      rf"{sigrity_root}\tools\bin",
      rf"{sigrity_root}\tools\fet\bin",
      rf"{sigrity_root}\tools\pcb\bin",
  ]
  env["PATH"] = ";".join(prepend + [p for p in old_path.split(";") if p])
  return env


def _send_message_w():
  fn = ctypes.windll.user32.SendMessageW
  fn.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
  fn.restype = wintypes.LPARAM
  return fn


def click_screen(x: int, y: int, delay: float = 0.25) -> None:
  """Click physical screen coordinates (x, y) in the interactive Windows session."""
  ensure_dpi_aware()
  user32 = ctypes.windll.user32
  user32.SetCursorPos(int(x), int(y))
  time.sleep(0.08)
  user32.mouse_event(0x0002, 0, 0, 0, 0)
  time.sleep(0.06)
  user32.mouse_event(0x0004, 0, 0, 0, 0)
  time.sleep(delay)


def enum_children(hwnd: int) -> list[dict]:
  """Enumerate child controls of a window."""
  import win32gui  # pylint: disable=g-import-not-at-top

  ch_list = []

  def cb(ch, _):
    try:
      ch_list.append({
          "hwnd": ch,
          "class": win32gui.GetClassName(ch),
          "text": win32gui.GetWindowText(ch),
          "rect": list(win32gui.GetWindowRect(ch)),
          "id": win32gui.GetDlgCtrlID(ch),
          "visible": bool(win32gui.IsWindowVisible(ch)),
          "enabled": bool(win32gui.IsWindowEnabled(ch)),
      })
    except Exception:  # pylint: disable=broad-except
      pass
    return True

  try:
    win32gui.EnumChildWindows(hwnd, cb, None)
  except Exception:  # pylint: disable=broad-except
    pass
  return ch_list


def find_all_visible_windows() -> list[dict]:
  """List visible top-level windows with size > 40x40 using DPI-aware coordinates."""
  ensure_dpi_aware()
  import win32gui  # pylint: disable=g-import-not-at-top
  import win32process  # pylint: disable=g-import-not-at-top

  wins = []

  def cb(hwnd, _):
    if win32gui.IsWindowVisible(hwnd):
      title = win32gui.GetWindowText(hwnd)
      cls = win32gui.GetClassName(hwnd)
      _, pid = win32process.GetWindowThreadProcessId(hwnd)
      rect = list(win32gui.GetWindowRect(hwnd))
      w = rect[2] - rect[0]
      h = rect[3] - rect[1]
      if w > 40 and h > 40:
        wins.append({
            "hwnd": hwnd,
            "pid": pid,
            "title": title,
            "class": cls,
            "rect": rect,
            "w": w,
            "h": h,
            "children": enum_children(hwnd),
        })
    return True

  win32gui.EnumWindows(cb, None)
  return wins


def grab_window_png(
    hwnd: int, out_path: pathlib.Path, max_dim: int = 1600
) -> tuple[int, int]:
  """Bring window to foreground, capture screenshot, and downscale to <= max_dim px."""
  ensure_dpi_aware()
  from PIL import ImageGrab  # pylint: disable=g-import-not-at-top
  import win32gui  # pylint: disable=g-import-not-at-top

  force_foreground(hwnd)
  l, t, r, b = win32gui.GetWindowRect(hwnd)
  img = ImageGrab.grab(bbox=(l, t, r, b), all_screens=True).convert("RGB")
  unset_topmost(hwnd)
  if max(img.size) > max_dim:
    scale = max_dim / float(max(img.size))
    img = img.resize(
        (int(round(img.width * scale)), int(round(img.height * scale))),
        resample=3,
    )
  out_path.parent.mkdir(parents=True, exist_ok=True)
  img.save(out_path, format="PNG")
  return img.size


def handle_sigrity_choose_license_suites(
    win_info: dict,
    log_list: list[str],
    out_dir: pathlib.Path | None = None,
) -> bool:
  """Select ONLY 'PowerSI II' (row 1), check Save, and click Close on 'Choose License Suites'.

  Never click 'Choose all' because that also checks 'PowerSI (legacy)' and
  'XtractIM (legacy)' which have 0 seats on the license server and trigger
  'No license available.'.
  """
  ensure_dpi_aware()
  import win32gui  # pylint: disable=g-import-not-at-top

  hwnd = win_info["hwnd"]
  force_foreground(hwnd)
  l, t, r, b = win32gui.GetWindowRect(hwnd)
  w, h = r - l, b - t
  if out_dir is not None:
    grab_window_png(hwnd, out_dir / "sigrity_choose_before.png")
    force_foreground(hwnd)
  # 1. Check row 1 ('PowerSI II') at (l + 0.045*w, t + 0.515*h)
  click_screen(l + int(0.045 * w), t + int(0.515 * h), delay=0.3)
  # 2. Check 'Save the chosen suites and do not prompt again' at (l + 0.275*w, b - 0.095*h)
  click_screen(l + int(0.275 * w), b - int(0.095 * h), delay=0.3)
  if out_dir is not None:
    grab_window_png(hwnd, out_dir / "sigrity_choose_checked.png")
    force_foreground(hwnd)
  # 3. Click 'Close' at bottom-right (r - 0.090*w, b - 0.095*h)
  click_screen(r - int(0.090 * w), b - int(0.095 * h), delay=0.5)
  unset_topmost(hwnd)
  log_list.append(
      f"Selected PowerSI II on Sigrity Choose License Suites (hwnd={hwnd},"
      f" rect=({l},{t},{r},{b}))"
  )
  return True


def inspect_sigrity_suite_manager_users(
    out_dir: pathlib.Path,
    log_list: list[str],
    sigrity_root: str | None = None,
) -> dict:
  """Check Cadence Sigrity Suite Manager 'Who is using' and capture User List screenshots."""
  ensure_dpi_aware()
  import win32gui  # pylint: disable=g-import-not-at-top

  info = {"opened": False, "screenshots": []}
  sm_wins = [
      w
      for w in find_all_visible_windows()
      if "Cadence Sigrity Suite Manager" in w["title"]
  ]
  if not sm_wins:
    sigrity_root = sigrity_root or os.environ.get("SIGRITY_ROOT", "")
    sm_exe = os.path.join(
        sigrity_root, "tools", "bin", "SigritySuiteManager.exe"
    )
    if not sigrity_root:
      info["skipped"] = (
          "Suite Manager not launched: pass sigrity_root or set SIGRITY_ROOT"
      )
    if sigrity_root and os.path.exists(sm_exe):
      subprocess.Popen([sm_exe], creationflags=CREATE_NO_WINDOW)
      time.sleep(10.0)
      sm_wins = [
          w
          for w in find_all_visible_windows()
          if "Cadence Sigrity Suite Manager" in w["title"]
      ]
  if not sm_wins:
    return info

  hwnd = sm_wins[0]["hwnd"]
  info["opened"] = True
  force_foreground(hwnd)
  l, t, r, b = win32gui.GetWindowRect(hwnd)
  w_px, h_px = r - l, b - t

  x_left = l + int(0.065 * w_px)
  y_lwb = t + int(0.642 * h_px)  # LayoutWorkbench (PowerSI_II)
  y_pdc = t + int(0.700 * h_px)  # PowerDC
  x_suite_row1 = l + int(0.38 * w_px)
  y_suite_row1 = t + int(0.095 * h_px)
  x_who = l + int(0.525 * w_px)
  y_who = t + int(0.962 * h_px)

  for label, y_prod in (("powersi_ii", y_lwb), ("powerdc", y_pdc)):
    for w in find_all_visible_windows():
      if w["title"] == "User List":
        ctypes.windll.user32.PostMessageW(w["hwnd"], WM_CLOSE, 0, 0)
        time.sleep(0.3)
    force_foreground(hwnd)
    click_screen(x_left, y_prod, delay=0.7)
    click_screen(x_suite_row1, y_suite_row1, delay=0.5)
    click_screen(x_who, y_who, delay=2.2)
    shot_path = out_dir / f"suite_mgr_{label}_user_list.png"
    grab_window_png(hwnd, shot_path)
    info["screenshots"].append(shot_path.name)
    log_list.append(
        f"Captured Sigrity Suite Manager User List -> {shot_path.name}"
    )
    for w in find_all_visible_windows():
      if w["title"] == "User List":
        ctypes.windll.user32.PostMessageW(w["hwnd"], WM_CLOSE, 0, 0)
        time.sleep(0.3)

  unset_topmost(hwnd)
  return info


def dismiss_cadence_modals(
    log_list: list[str], out_dir: pathlib.Path | None = None
) -> dict:
  """Dismiss blocking modal dialogs ('PSpice A/D', 'Suite Licensing Error', or Sigrity 'No license available.')."""
  send_msg = _send_message_w()
  status = {"no_license_popup": False}
  for w in find_all_visible_windows():
    if w["class"] == "#32770" and w["title"] in (
        "PSpice A/D",
        "Suite Licensing Error",
    ):
      if out_dir is not None:
        grab_window_png(w["hwnd"], out_dir / f"modal_{w['hwnd']}.png")
      for ch in w["children"]:
        if ch["class"] == "Button" and ch["text"] in ("OK", "Yes"):
          send_msg(ch["hwnd"], BM_CLICK, 0, 0)
          log_list.append(
              f"Clicked {ch['text']!r} on modal dialog {w['title']!r}"
              f" (hwnd={w['hwnd']})"
          )
          time.sleep(0.45)
          break
    elif (
        w["title"] in ("Layout Workbench", "PowerSI", "PowerDC")
        and 250 <= w["w"] <= 520
        and 120 <= w["h"] <= 280
    ):
      if out_dir is not None:
        grab_window_png(w["hwnd"], out_dir / f"sigrity_modal_{w['hwnd']}.png")
      force_foreground(w["hwnd"])
      l, t, r, b = w["rect"]
      click_screen((l + r) // 2, b - int(0.22 * (b - t)), delay=0.4)
      unset_topmost(w["hwnd"])
      status["no_license_popup"] = True
      log_list.append(
          f"Dismissed Sigrity modal popup {w['title']!r} (hwnd={w['hwnd']}) and"
          " flagging license check"
      )
  return status


def auto_select_pspice_suite(
    log_list: list[str], out_dir: pathlib.Path | None = None
) -> dict:
  """Auto-select a licensed suite in 'PSpice AD Product Choices' and check 'Use as default'."""
  import win32con  # pylint: disable=g-import-not-at-top

  send_msg = _send_message_w()
  result = {"tested": [], "selected": None, "status": "no_dialog"}

  for legacy_mode in (False, True):
    wins = [
        w for w in find_all_visible_windows() if "Product Choices" in w["title"]
    ]
    if not wins:
      break
    dlg = wins[0]
    lb_ch = next((c for c in dlg["children"] if c["class"] == "ListBox"), None)
    ok_ch = next(
        (
            c
            for c in dlg["children"]
            if c["class"] == "Button" and c["text"] == "OK"
        ),
        None,
    )
    leg_ch = next(
        (
            c
            for c in dlg["children"]
            if c["class"] == "Button" and "Legacy" in c["text"]
        ),
        None,
    )
    if not lb_ch or not ok_ch:
      break
    if legacy_mode and leg_ch:
      send_msg(leg_ch["hwnd"], BM_CLICK, 0, 0)
      time.sleep(0.45)

    count = int(send_msg(lb_ch["hwnd"], LB_GETCOUNT, 0, 0))
    items = []
    for i in range(max(0, count)):
      length = int(send_msg(lb_ch["hwnd"], LB_GETTEXTLEN, i, 0))
      buf = ctypes.create_unicode_buffer(max(length + 2, 256))
      send_msg(lb_ch["hwnd"], LB_GETTEXT, i, ctypes.addressof(buf))
      items.append(buf.value)

    order = sorted(
        range(len(items)),
        key=lambda i: (
            0
            if "Allegro PSpice" in items[i]
            else (1 if "System" in items[i] else i + 2)
        ),
    )
    for idx in order:
      suite_name = items[idx]
      wins = [
          w
          for w in find_all_visible_windows()
          if "Product Choices" in w["title"]
      ]
      if not wins:
        break
      dlg = wins[0]
      dlg_hwnd = dlg["hwnd"]
      lb_ch = next(
          (c for c in dlg["children"] if c["class"] == "ListBox"), None
      )
      ok_ch = next(
          (
              c
              for c in dlg["children"]
              if c["class"] == "Button" and c["text"] == "OK"
          ),
          None,
      )
      def_ch = next(
          (
              c
              for c in dlg["children"]
              if c["class"] == "Button" and "Use as default" in c["text"]
          ),
          None,
      )
      if (
          def_ch
          and int(send_msg(def_ch["hwnd"], BM_GETCHECK, 0, 0)) != BST_CHECKED
      ):
        send_msg(def_ch["hwnd"], BM_CLICK, 0, 0)
        time.sleep(0.1)

      send_msg(lb_ch["hwnd"], LB_SETCURSEL, idx, 0)
      wparam = (LBN_SELCHANGE << 16) | (lb_ch["id"] & 0xFFFF)
      send_msg(dlg_hwnd, win32con.WM_COMMAND, wparam, lb_ch["hwnd"])
      time.sleep(0.15)
      if out_dir is not None:
        grab_window_png(dlg_hwnd, out_dir / f"pspice_choice_{idx}.png")
      send_msg(ok_ch["hwnd"], BM_CLICK, 0, 0)
      log_list.append(f"Selected PSpice suite idx={idx} {suite_name!r} -> OK")

      err_popped = False
      for _ in range(16):
        time.sleep(0.25)
        if any(
            "Suite Licensing Error" in w["title"]
            for w in find_all_visible_windows()
        ):
          err_popped = True
          break
      result["tested"].append({
          "legacy": legacy_mode,
          "index": idx,
          "suite": suite_name,
          "error": err_popped,
      })
      if err_popped:
        dismiss_cadence_modals(log_list, out_dir=out_dir)
        time.sleep(0.35)
      else:
        if not any(
            "Product Choices" in w["title"] for w in find_all_visible_windows()
        ):
          result["selected"] = suite_name
          result["status"] = "checked_out"
          return result
  return result


def resolve_all_cadence_license_dialogs(
    out_dir: pathlib.Path,
) -> dict:
  """Scan active desktop windows, auto-select Sigrity/PSpice licenses, inspect Suite Manager if needed, and save screenshots."""
  ensure_dpi_aware()
  out_dir.mkdir(parents=True, exist_ok=True)
  log_list: list[str] = []
  summary: dict = {
      "sigrity_handled": False,
      "no_license_popup": False,
      "suite_manager": None,
      "pspice": None,
      "screenshots": [],
  }
  try:
    modal_stat = dismiss_cadence_modals(log_list, out_dir=out_dir)
    summary["no_license_popup"] = modal_stat.get("no_license_popup", False)
    for w in find_all_visible_windows():
      if "Choose License Suites" in w["title"]:
        handle_sigrity_choose_license_suites(w, log_list, out_dir=out_dir)
        summary["sigrity_handled"] = True
    summary["pspice"] = auto_select_pspice_suite(log_list, out_dir=out_dir)
    modal_stat2 = dismiss_cadence_modals(log_list, out_dir=out_dir)
    if modal_stat2.get("no_license_popup"):
      summary["no_license_popup"] = True
    if summary["no_license_popup"]:
      summary["suite_manager"] = inspect_sigrity_suite_manager_users(
          out_dir, log_list
      )
    time.sleep(1.0)
    for w in find_all_visible_windows():
      if any(
          k in w["title"]
          for k in (
              "PSpice",
              "Layout Workbench",
              "PowerSI",
              "PowerDC",
              "License",
              "Product Choices",
              "Cadence Sigrity Suite Manager",
          )
      ):
        img_p = out_dir / f"win_{w['pid']}_{w['hwnd']}.png"
        sz = grab_window_png(w["hwnd"], img_p)
        summary["screenshots"].append({
            "hwnd": w["hwnd"],
            "pid": w["pid"],
            "title": w["title"],
            "class": w["class"],
            "file": img_p.name,
            "size": list(sz),
        })
  except Exception:  # pylint: disable=broad-except
    log_list.append(f"ERROR: {traceback.format_exc()}")
  (out_dir / "license_selector.log").write_text(
      "\n".join(log_list) + "\n", encoding="utf-8"
  )
  (out_dir / "license_selector_summary.json").write_text(
      json.dumps(summary, indent=2), encoding="utf-8"
  )
  return summary


if __name__ == "__main__":
  target_dir = (
      pathlib.Path(sys.argv[1])
      if len(sys.argv) > 1
      else pathlib.Path(os.environ.get("TEMP", ".")) / "cadence_lic_auto"
  )
  resolve_all_cadence_license_dialogs(target_dir)
