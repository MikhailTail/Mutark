"""Windows Creo Windchill / read-only storage audit script."""

from __future__ import annotations

import os
import time
from typing import Any

_FILE_ATTRIBUTE_READONLY = 0x01


def main(cfg: dict[str, Any], host_globals: dict[str, Any]) -> None:
  """Audits read-only attributes, `.wf` cache, and versioned files on Windows."""
  p = str(cfg["target_path"])
  exists = os.path.exists(p)
  is_file = os.path.isfile(p)
  is_dir = os.path.isdir(p)
  ro_attr = False
  size_bytes: int | None = None
  mtime_epoch: float | None = None
  mtime_utc = ""
  age_seconds: float | None = None
  if exists:
    st = os.stat(p)
    attrs = getattr(st, "st_file_attributes", 0)
    ro_attr = bool(attrs & _FILE_ATTRIBUTE_READONLY) or not os.access(
        p, os.W_OK
    )
    size_bytes = int(st.st_size)
    mtime_epoch = round(float(st.st_mtime), 3)
    mtime_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(st.st_mtime))
    age_seconds = round(max(0.0, time.time() - float(st.st_mtime)), 2)

  scan_d = p if is_dir else os.path.dirname(p)
  entries: list[str] = []
  has_wf = (".wf" in p.lower()) or bool(os.environ.get("PTC_WF_ROOT"))
  if scan_d and os.path.isdir(scan_d):
    for fn in sorted(os.listdir(scan_d)):
      if fn.lower() == ".wf":
        has_wf = True
      fp = os.path.join(scan_d, fn)
      if os.path.isfile(fp):
        entries.append(fp)

  creowork_exists = os.path.isdir(r"C:\CreoWork")
  host_globals["result"] = {
      "probed_windows_path": p,
      "exists": exists,
      "is_file": is_file,
      "is_dir": is_dir,
      "size_bytes": size_bytes,
      "mtime_epoch": mtime_epoch,
      "mtime_utc": mtime_utc,
      "age_seconds": age_seconds,
      "file_attribute_readonly": ro_attr,
      "creo_work_dir_exists": creowork_exists,
      "ptc_wf_root_env": os.environ.get("PTC_WF_ROOT", ""),
      "windchill_wf_detected": has_wf,
      "directory_files": entries[:300],
  }
