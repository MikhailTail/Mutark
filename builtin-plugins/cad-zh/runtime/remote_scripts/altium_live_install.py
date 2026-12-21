"""Windows Altium live-dispatcher installer script."""

from __future__ import annotations

import base64
import importlib
import json
import os
from typing import Any

if "_mkdir_private" not in globals():
  _pkg = globals().get("__package__")
  _win32_acl: Any = (
      importlib.import_module(".win32_private_acl_preamble", _pkg)
      if _pkg
      else importlib.import_module("win32_private_acl_preamble")
  )
  _atomic_write_bytes = _win32_acl.atomic_write_bytes
  _mkdir_private = _win32_acl.mkdir_private


def main(cfg: dict[str, Any]) -> None:
  """Stages `gemcad_altium_dispatcher.{pas,PrjScr}` into the Windows IPC dir."""
  ipc_dir = str(cfg["ipc_dir"])
  _mkdir_private(ipc_dir)
  pas_p = os.path.join(ipc_dir, "gemcad_altium_dispatcher.pas")
  prj_p = os.path.join(ipc_dir, "gemcad_altium_dispatcher.PrjScr")
  _atomic_write_bytes(pas_p, base64.b64decode(cfg["pas_b64"]))
  _atomic_write_bytes(prj_p, base64.b64decode(cfg["prj_b64"]))
  print(json.dumps({"status": "ok", "pas_path": pas_p, "prjscr_path": prj_p}))
