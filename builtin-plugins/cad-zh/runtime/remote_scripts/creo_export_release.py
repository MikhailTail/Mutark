"""Windows Creo release package export script (native + ISO-10303 STEP)."""

# pylint: disable=g-import-not-at-top,import-outside-toplevel,broad-exception-caught

from __future__ import annotations

import base64
import glob
import os
import pathlib
from typing import Any


def main(host_globals: dict[str, Any]) -> None:
  """Saves active Creo model, exports STEP, and encodes release artifacts."""
  import win32com.client

  active_model = host_globals.get("active_model")
  creo_session = host_globals["creo_session"]
  work_dir = str(host_globals["work_dir"])

  if active_model is None:
    raise RuntimeError("No active Creo model in session.")
  native_saved = True
  save_warning = ""
  try:
    active_model.Save()
  except Exception as save_exc:
    native_saved = False
    save_warning = (
        f"active_model.Save() skipped (read-only/PDM model): {save_exc}"
    )

  mp = None
  mass_property_warning = ""
  try:
    mp = active_model.GetMassProperty(None)
  except Exception as mp_exc:
    mass_property_warning = (
        f"GetMassProperty unavailable for active model: {mp_exc}"
    )

  gf = getattr(active_model, "GetFileName", None)
  fname = str(gf() if callable(gf) else getattr(active_model, "FileName", ""))
  stem = os.path.splitext(fname)[0]

  prev_dir = ""
  try:
    prev_dir = str(creo_session.GetCurrentDirectory())
  except Exception:
    prev_dir = ""

  def _creo_rev_sort_key(path_str: str) -> tuple[int, str]:
    base = os.path.basename(path_str)
    parts = base.rsplit(".", 1)
    if len(parts) == 2 and parts[1].isdigit():
      return (int(parts[1]), base.lower())
    return (-1, base.lower())

  def _is_native_creo_revision(path_str: str) -> bool:
    base_low = os.path.basename(path_str).lower()
    fname_low = fname.lower()
    if base_low == fname_low:
      return True
    prefix = fname_low + "."
    return base_low.startswith(prefix) and base_low[len(prefix) :].isdigit()

  cand_files: list[str] = []
  for search_d in (prev_dir, work_dir):
    if search_d and os.path.isdir(search_d):
      hits = sorted(
          (
              p
              for p in glob.glob(os.path.join(search_d, fname + "*"))
              if _is_native_creo_revision(p)
          ),
          key=_creo_rev_sort_key,
      )
      if hits:
        cand_files = hits
        break
  native_path = cand_files[-1] if cand_files else os.path.join(work_dir, fname)
  native_b64 = ""
  if os.path.isfile(native_path) and os.path.getsize(native_path) < 25_000_000:
    native_b64 = base64.b64encode(
        pathlib.Path(native_path).read_bytes()
    ).decode("ascii")

  def _disp_pfc(suffix: str) -> Any:
    fn = host_globals.get("dispatch_pfcls")
    if callable(fn):
      return fn(suffix)
    try:
      return win32com.client.Dispatch("pfcls.pfc" + suffix)
    except Exception:
      return win32com.client.Dispatch("pfcls.CCpfc" + suffix)

  step_cls = _disp_pfc("STEP3DExportInstructions")
  flags_cls = _disp_pfc("GeometryFlags")
  gflags = flags_cls.Create()
  gflags.AsSolids = True
  sinstr = step_cls.Create(1, gflags)
  stp_name = stem + ".stp"
  stp_path = os.path.join(work_dir, stp_name)
  if os.path.isfile(stp_path):
    try:
      os.remove(stp_path)
    except OSError:
      pass
  try:
    creo_session.ChangeDirectory(work_dir)
    try:
      active_model.Export(stp_name, sinstr)
    except Exception:
      active_model.Export(stp_path, sinstr)
  finally:
    if prev_dir and os.path.isdir(prev_dir):
      try:
        creo_session.ChangeDirectory(prev_dir)
      except Exception:
        pass

  step_b64 = ""
  step_ok = False
  if os.path.isfile(stp_path) and os.path.getsize(stp_path) > 0:
    raw_stp_bytes = pathlib.Path(stp_path).read_bytes()
    if b"ISO-10303-21" in raw_stp_bytes[:512]:
      step_ok = True
      if len(raw_stp_bytes) < 25_000_000:
        step_b64 = base64.b64encode(raw_stp_bytes).decode("ascii")

  res: dict[str, Any] = {
      "model_file_name": fname,
      "native_saved": native_saved,
      "remote_native_path": native_path if os.path.isfile(native_path) else "",
      "remote_step_path": stp_path if step_ok else "",
      "step_exported": step_ok,
      "mass": float(mp.Mass) if mp is not None else None,
      "volume": float(mp.Volume) if mp is not None else None,
      "surface_area": float(mp.SurfaceArea) if mp is not None else None,
      "native_bytes_b64": native_b64,
      "step_bytes_b64": step_b64,
  }
  if save_warning:
    res["save_warning"] = save_warning
  if mass_property_warning:
    res["mass_property_warning"] = mass_property_warning
  host_globals["result"] = res
