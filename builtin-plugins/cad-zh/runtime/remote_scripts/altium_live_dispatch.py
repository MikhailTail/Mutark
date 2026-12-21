"""Windows Altium live-dispatcher atomic IPC command helper."""

from __future__ import annotations

import base64
import glob
import importlib
import json
import os
import re
import shutil
import stat
import tempfile
import time
from typing import Any

_ALLOWED_ALTIUM_BACKUP_EXTS = frozenset(
    {".prjpcb", ".pcbdoc", ".schdoc", ".libpkg"}
)
_SAFE_REQ_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

if "_mkdir_private" not in globals():
  _pkg = globals().get("__package__")
  _win32_acl: Any = (
      importlib.import_module(".win32_private_acl_preamble", _pkg)
      if _pkg
      else importlib.import_module("win32_private_acl_preamble")
  )
  _is_unc_or_device_path = _win32_acl.is_unc_or_device_path
  _is_reparse_or_symlink = _win32_acl.is_reparse_or_symlink
  _atomic_write_bytes = _win32_acl.atomic_write_bytes
  _mkdir_private = _win32_acl.mkdir_private


def _is_valid_altium_backup_source(raw_path: Any) -> bool:
  """Returns True only for local, non-symlink Altium project/board files."""
  if not isinstance(raw_path, str):
    return False
  path = raw_path.strip()
  if not path:
    return False
  # Reject UNC / mixed-slash network / extended device paths before lstat.
  if _is_unc_or_device_path(path):
    return False
  _, ext = os.path.splitext(path)
  if ext.lower() not in _ALLOWED_ALTIUM_BACKUP_EXTS:
    return False
  try:
    st = os.lstat(path)
  except OSError:
    return False
  if _is_reparse_or_symlink(st) or not stat.S_ISREG(st.st_mode):
    return False
  real = os.path.realpath(path)
  if _is_unc_or_device_path(real):
    return False
  return True


def _validate_req_id(raw_id: Any) -> str:
  req_id = str(raw_id or "").strip()
  if not _SAFE_REQ_ID_RE.fullmatch(req_id):
    raise ValueError(f"Invalid req_id for Altium IPC: {raw_id!r}")
  return req_id


def main(cfg: dict[str, Any]) -> None:
  """Sends an atomic `.ini` request to Altium Dispatcher and awaits JSON."""
  ipc_dir = str(cfg["ipc_dir"])
  req_id = _validate_req_id(cfg["req_id"])
  act = str(cfg["act"])
  do_backup = bool(cfg["do_backup"])
  backup_root = str(cfg["backup_root"])
  allow_backup_fallback = bool(cfg["allow_backup_fallback"])
  wait_s = float(cfg["wait_s"])
  ini_b64 = str(cfg["ini_b64"])

  _mkdir_private(ipc_dir)
  hb_path = os.path.join(ipc_dir, "heartbeat.json")

  def _read_hb() -> tuple[dict[str, Any], float | None]:
    try:
      hst = os.lstat(hb_path)
    except OSError:
      return {}, None
    if _is_reparse_or_symlink(hst) or not stat.S_ISREG(hst.st_mode):
      return {}, None
    age = round(max(0.0, time.time() - hst.st_mtime), 2)
    try:
      with open(hb_path, "r", encoding="utf-8", errors="replace") as hf:
        obj = json.loads(hf.read())
    except Exception:  # pylint: disable=broad-exception-caught
      obj = {}
    return obj, age

  hb, hb_age_s = _read_hb()
  existing_reqs = sorted(
      os.path.basename(p)
      for p in glob.glob(os.path.join(ipc_dir, "request.*.ini"))
      if os.path.basename(p) != f"request.{req_id}.ini"
  )
  if hb_age_s is None or hb_age_s > 60.0:
    print(
        json.dumps({
            "status": "dispatcher_timeout",
            "backup_dir": "",
            "heartbeat_age_s": hb_age_s,
            "heartbeat": hb,
            "fast_failed": True,
        })
    )
    return
  if act != "stop_dispatcher" and existing_reqs and hb_age_s <= 15.0:
    print(
        json.dumps({
            "status": "dispatcher_busy",
            "heartbeat_age_s": hb_age_s,
            "in_flight_requests": existing_reqs,
            "heartbeat": hb,
        })
    )
    return

  backup_dir = ""
  if do_backup:
    src_files = [
        p
        for p in (hb.get("focused_project", ""), hb.get("active_board", ""))
        if _is_valid_altium_backup_source(p)
    ]
    if src_files:
      backup_dir = os.path.join(backup_root, f"backup_{req_id}")
      try:
        _mkdir_private(backup_root)
        _mkdir_private(backup_dir)
      except OSError:
        if not allow_backup_fallback:
          raise
        la = os.environ.get("LOCALAPPDATA", "").strip()
        up = os.environ.get("USERPROFILE", "").strip()
        if la:
          fb_base = os.path.join(la, "GemCAD", "altium_backups")
        elif up:
          fb_base = os.path.join(
              up, "AppData", "Local", "GemCAD", "altium_backups"
          )
        else:
          fb_base = os.path.join(
              tempfile.gettempdir(), "GemCAD", "altium_backups"
          )
        _mkdir_private(fb_base)
        backup_dir = os.path.join(fb_base, f"backup_{req_id}")
        _mkdir_private(backup_dir)
      for sf in src_files:
        shutil.copy2(sf, os.path.join(backup_dir, os.path.basename(sf)))

  fin_req = os.path.join(ipc_dir, f"request.{req_id}.ini")
  resp_path = os.path.join(ipc_dir, f"response.{req_id}.json")
  _atomic_write_bytes(fin_req, base64.b64decode(ini_b64))

  deadline = time.monotonic() + wait_s
  resp_obj = None
  while time.monotonic() < deadline:
    try:
      rst = os.lstat(resp_path)
    except OSError:
      rst = None
    if (
        rst is not None
        and not _is_reparse_or_symlink(rst)
        and stat.S_ISREG(rst.st_mode)
    ):
      try:
        with open(resp_path, "r", encoding="utf-8", errors="replace") as jf:
          resp_obj = json.loads(jf.read())
        try:
          os.remove(resp_path)
        except OSError:
          pass
        break
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    time.sleep(0.1)

  if resp_obj is None:
    if act == "stop_dispatcher":
      try:
        _atomic_write_bytes(os.path.join(ipc_dir, "stop.flag"), b"stop\n")
      except OSError:
        pass
    try:
      if os.path.isfile(fin_req):
        os.remove(fin_req)
    except OSError:
      pass
    hb_end, hb_end_age = _read_hb()
    if hb_end_age is not None and hb_end_age <= 15.0:
      print(
          json.dumps({
              "status": "dispatcher_busy",
              "backup_dir": backup_dir,
              "heartbeat_age_s": hb_end_age,
              "in_flight_requests": existing_reqs,
              "heartbeat": hb_end,
          })
      )
    else:
      print(
          json.dumps({
              "status": "dispatcher_timeout",
              "backup_dir": backup_dir,
              "heartbeat_age_s": hb_end_age,
              "heartbeat": hb_end,
          })
      )
  else:
    print(
        json.dumps(
            {"status": "ok", "backup_dir": backup_dir, "response": resp_obj}
        )
    )
