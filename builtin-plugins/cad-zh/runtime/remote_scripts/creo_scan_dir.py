"""Windows Creo directory scan helper for `creo_adapter.py`."""

from __future__ import annotations

import os
from typing import Any


def main(cfg: dict[str, Any], host_globals: dict[str, Any]) -> None:
  """Lists files and Windchill `.wf` presence in a Windows Creo directory."""
  target = str(cfg["target_dir"])
  files: list[str] = []
  has_wf = False
  if os.path.isdir(target):
    for name in sorted(os.listdir(target)):
      if name.lower() == ".wf":
        has_wf = True
      full = os.path.join(target, name)
      if os.path.isfile(full):
        files.append(full)
  host_globals["result"] = {
      "directory": target,
      "exists": os.path.isdir(target),
      "has_wf_dir": has_wf,
      "files": files[:300],
  }
