"""SolidWorks idle-lease autosave and document close script."""

# pylint: disable=broad-exception-caught

from __future__ import annotations

import os
from typing import Any


def main(cfg: dict[str, Any], host_globals: dict[str, Any]) -> None:
  """Autosaves the active worker document copy and closes worker docs."""
  rem_dir = str(cfg["rem_dir"] or "")
  sw_app = host_globals.get("sw_app")
  doc = sw_app.ActiveDoc if sw_app is not None else None
  saved = ""
  if doc is not None:
    try:
      dt_fn = getattr(doc, "GetType", None)
      dt = int(dt_fn() if callable(dt_fn) else (dt_fn or 1))
      ext = ".SLDASM" if dt == 2 else ".SLDPRT"
      os.makedirs(rem_dir, exist_ok=True)
      target = os.path.join(rem_dir, "autosave" + ext)
      doc.SaveAs3(target, 0, 3)
      if os.path.exists(target):
        saved = target
    except Exception:
      saved = ""
  try:
    if sw_app is not None:
      sw_app.CloseAllDocuments(True)
  except Exception:
    pass
  host_globals["result"] = {"autosaved_path": saved, "closed": True}
