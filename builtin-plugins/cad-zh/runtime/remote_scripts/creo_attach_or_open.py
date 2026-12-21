"""Windows Creo project attach/open/working-copy staging script."""

# pylint: disable=g-import-not-at-top,import-outside-toplevel,broad-exception-caught,exec-used

from __future__ import annotations

import base64
import json
import os
import pathlib
import shutil
import stat
import time
from typing import Any

_FILE_ATTRIBUTE_READONLY = 0x01


def _write_clone_manifest(
    sb_dir: str, origin: str, src_p: str, files_list: list[str]
) -> None:
  """Writes a `.gemcad_clone_manifest.json` provenance record for cleanup."""
  try:
    fmap: dict[str, dict[str, int]] = {}
    for fp in files_list:
      if os.path.isfile(fp):
        st = os.stat(fp)
        fmap[os.path.relpath(fp, sb_dir).replace("\\", "/")] = {
            "size": int(st.st_size),
            "mtime_ns": int(st.st_mtime_ns),
        }
    man = {
        "schema_version": 1,
        "adapter": "creo",
        "source_origin": origin,
        "source_path": str(src_p or ""),
        "cloned_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "files": fmap,
    }
    with open(
        os.path.join(sb_dir, ".gemcad_clone_manifest.json"),
        "w",
        encoding="utf-8",
    ) as mf:
      json.dump(man, mf)
  except Exception:
    pass


def main(cfg: dict[str, Any], host_globals: dict[str, Any]) -> None:
  """Stages and opens a Creo part/assembly or creates a fresh part."""
  work_dir = str(host_globals["work_dir"])
  creo_session = host_globals.get("creo_session")
  mode = str(cfg["mode"])
  w_path = str(cfg["windows_file_path"])
  lin_src = str(cfg["linux_file_path"])
  b64 = str(cfg["staged_b64"])
  b_name = str(cfg["staged_name"])
  open_snippet = str(cfg.get("open_or_import_snippet") or "")
  stage_only = bool(cfg.get("stage_only", False))

  sandbox_sub = os.path.join(work_dir, f"proj_{int(time.time())}")
  os.makedirs(sandbox_sub, exist_ok=True)

  target_path = ""
  if b64 and b_name:
    clean_b_name = b_name.strip()
    if (
        not clean_b_name
        or "/" in clean_b_name
        or "\\" in clean_b_name
        or ":" in clean_b_name
        or clean_b_name in (".", "..")
    ):
      raise ValueError(f"Invalid Creo staged_name: {b_name!r}")
    real_sb = os.path.realpath(sandbox_sub)
    target_path = os.path.realpath(os.path.join(real_sb, clean_b_name))
    if os.path.commonpath([target_path, real_sb]) != real_sb:
      raise ValueError(f"Creo staged_name escapes sandbox: {b_name!r}")
    pathlib.Path(target_path).write_bytes(base64.b64decode(b64))
    _write_clone_manifest(
        sandbox_sub, "linux_upload", lin_src or clean_b_name, [target_path]
    )
  elif w_path and os.path.isfile(w_path):
    st_w = os.stat(w_path)
    attrs = getattr(st_w, "st_file_attributes", 0)
    is_ro = bool(attrs & _FILE_ATTRIBUTE_READONLY) or not os.access(
        w_path, os.W_OK
    )
    norm_w = w_path.replace("\\", "/").lower()
    in_wf = "/.wf/" in (norm_w + "/")
    if mode == "in_place" and (is_ro or in_wf):
      host_globals["result"] = {
          "status": "blocked_windchill_readonly",
          "read_only": is_ro,
          "in_windchill_wf": in_wf,
          "error": (
              "File is Checked-In / Read-Only on Windows. Use"
              " mode='working_copy' instead."
          ),
      }
      return
    if mode in ("working_copy", "headless"):
      base_raw = os.path.basename(w_path)
      parts = base_raw.rsplit(".", 1)
      clean_name = (
          parts[0] if (len(parts) == 2 and parts[1].isdigit()) else base_raw
      )
      target_path = os.path.join(sandbox_sub, clean_name)
      shutil.copy2(w_path, target_path)
      os.chmod(target_path, stat.S_IWRITE | stat.S_IREAD)
      copied_files = [target_path]
      clean_ext = os.path.splitext(clean_name)[1].lower()
      if clean_ext in (".asm", ".drw"):
        src_dir = os.path.dirname(os.path.abspath(w_path))
        abs_w_path = os.path.abspath(w_path)
        for sib_name in os.listdir(src_dir):
          sib_path = os.path.join(src_dir, sib_name)
          if not os.path.isfile(sib_path):
            continue
          if os.path.abspath(sib_path) == abs_w_path:
            continue
          sib_parts = sib_name.rsplit(".", 1)
          sib_clean = (
              sib_parts[0]
              if (len(sib_parts) == 2 and sib_parts[1].isdigit())
              else sib_name
          )
          if sib_clean.lower() == clean_name.lower():
            continue
          sib_ext = os.path.splitext(sib_clean)[1].lower()
          if sib_ext in (".prt", ".asm", ".drw", ".frm", ".dtl", ".mtl"):
            dst_sib = os.path.join(sandbox_sub, sib_name)
            shutil.copy2(sib_path, dst_sib)
            os.chmod(dst_sib, stat.S_IWRITE | stat.S_IREAD)
            copied_files.append(dst_sib)
      _write_clone_manifest(
          sandbox_sub, "windows_file", os.path.abspath(w_path), copied_files
      )
    else:
      target_path = w_path

  if stage_only:
    host_globals["result"] = {
        "status": "ok",
        "mode": mode,
        "staged_path": target_path,
        "sandbox_dir": sandbox_sub,
    }
    return

  import win32com.client

  def _disp_pfc(suffix: str) -> Any:
    fn = host_globals.get("dispatch_pfcls")
    if callable(fn):
      return fn(suffix)
    try:
      return win32com.client.Dispatch("pfcls.pfc" + suffix)
    except Exception:
      return win32com.client.Dispatch("pfcls.CCpfc" + suffix)

  def _read_mdl_filename(m: Any) -> str:
    gf = getattr(m, "GetFileName", None)
    return str(gf() if callable(gf) else getattr(m, "FileName", ""))

  if target_path and os.path.isfile(target_path):
    if open_snippet:
      open_ns: dict[str, Any] = {
          "os": os,
          "pathlib": pathlib,
          "target_path": target_path,
          "creo_session": creo_session,
          "_disp_pfc": _disp_pfc,
      }
      exec(open_snippet, open_ns)
      mdl = open_ns["mdl"]
    else:
      mod_cls = _disp_pfc("ModelDescriptor")
      creo_session.ChangeDirectory(os.path.dirname(target_path))
      base_open = os.path.basename(target_path)
      parts = base_open.rsplit(".", 1)
      clean_open = (
          parts[0] if (len(parts) == 2 and parts[1].isdigit()) else base_open
      )
      desc = mod_cls.CreateFromFileName(clean_open)
      mdl = creo_session.RetrieveModel(desc)
    win = creo_session.GetModelWindow(mdl)
    if win is None and hasattr(creo_session, "CreateModelWindow"):
      creo_session.CreateModelWindow(mdl)
    mdl.Display()
    host_globals["result"] = {
        "status": "ok",
        "mode": mode,
        "opened_path": target_path,
        "model_file_name": _read_mdl_filename(mdl),
    }
  else:
    mdl = creo_session.CreatePart("gemcad_part")
    win = creo_session.GetModelWindow(mdl)
    if win is None and hasattr(creo_session, "CreateModelWindow"):
      creo_session.CreateModelWindow(mdl)
    mdl.Display()
    host_globals["result"] = {
        "status": "ok",
        "mode": mode,
        "model_file_name": _read_mdl_filename(mdl),
    }
