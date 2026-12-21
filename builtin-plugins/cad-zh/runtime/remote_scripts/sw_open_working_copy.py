"""SolidWorks isolated working-copy sandbox clone & open script."""

# pylint: disable=broad-exception-caught,g-import-not-at-top,import-outside-toplevel

from __future__ import annotations

import json
import os
import shutil
import stat
import time
from typing import Any


def _make_writable(path: str) -> None:
  try:
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
  except Exception:
    pass


def main(cfg: dict[str, Any], host_globals: dict[str, Any]) -> None:
  """Clones a part, assembly (+ transitive deps), or STEP into a sandbox."""
  import pythoncom
  import win32com.client

  sw_app = host_globals["sw_app"]
  val = host_globals["val"]
  save_doc = host_globals["save_doc"]
  sw_open_doc = host_globals["sw_open_doc"]

  src_path = str(cfg["win_path"])
  sb_dir = str(cfg["sandbox_dir"])
  if not os.path.exists(src_path):
    raise FileNotFoundError(f"Windows CAD file not found: {src_path}")

  os.makedirs(sb_dir, exist_ok=True)
  try:
    sw_app.CloseAllDocuments(True)
  except Exception:
    pass

  src_dir = os.path.dirname(os.path.abspath(src_path))
  src_base = os.path.basename(src_path)
  ext_low = os.path.splitext(src_base)[1].lower()
  cloned_files: list[str] = []

  if ext_low in (".step", ".stp", ".iges", ".igs"):
    dst_neutral = os.path.join(sb_dir, src_base)
    if os.path.normcase(os.path.abspath(src_path)) != os.path.normcase(
        os.path.abspath(dst_neutral)
    ):
      shutil.copy2(src_path, dst_neutral)
      _make_writable(dst_neutral)
    err_v = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
    doc = sw_app.LoadFile4(dst_neutral, "", None, err_v)
    if isinstance(doc, tuple):
      doc = doc[0]
    if doc is None:
      doc = sw_app.ActiveDoc
    if doc is None:
      raise RuntimeError(f"Failed importing neutral CAD file: {dst_neutral}")
    dt_i = int(val(doc, "GetType") or 1)
    native_ext = ".SLDASM" if dt_i == 2 else ".SLDPRT"
    target_open = os.path.join(
        sb_dir, os.path.splitext(src_base)[0] + native_ext
    )
    save_doc(doc, target_open)
    cloned_files.append(target_open)
  elif ext_low == ".sldasm":
    dep_queue = [os.path.abspath(src_path)]
    seen_deps = {os.path.normcase(os.path.abspath(src_path))}
    transitive_sources = [os.path.abspath(src_path)]
    while dep_queue:
      cur_f = dep_queue.pop(0)
      try:
        raw_d = sw_app.GetDocumentDependencies2(cur_f, False, False, False)
        arr_d = list(raw_d) if raw_d else []
      except Exception:
        arr_d = []
      for di in range(0, len(arr_d) - 1, 2):
        dp = str(arr_d[di + 1] or "").strip()
        if not dp:
          continue
        if not os.path.isfile(dp):
          cand_sib = os.path.join(os.path.dirname(cur_f), os.path.basename(dp))
          if os.path.isfile(cand_sib):
            dp = cand_sib
        if os.path.isfile(dp):
          dnk = os.path.normcase(os.path.abspath(dp))
          if dnk not in seen_deps:
            seen_deps.add(dnk)
            transitive_sources.append(os.path.abspath(dp))
            if dp.lower().endswith(".sldasm"):
              dep_queue.append(os.path.abspath(dp))

    err_v = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
    warn_v = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
    src_doc = sw_app.OpenDoc6(src_path, 2, 3, "", err_v, warn_v)
    if isinstance(src_doc, tuple):
      src_doc = src_doc[0]

    if src_doc is not None:
      try:
        ext_obj = val(src_doc, "Extension")
        pag = ext_obj.GetPackAndGo()
        if isinstance(pag, tuple):
          pag = pag[0]
        if pag is not None:
          pag.IncludeDrawings = False
          pag.IncludeSimulationResults = True
          pag.FlattenToSingleFolder = True
          pag.SetSaveToName(True, sb_dir)
          ext_obj.SavePackAndGo(pag)
      except Exception:
        pass
      try:
        deps = src_doc.GetDependencies2(True, True, False)
        if isinstance(deps, (list, tuple)):
          for idx in range(1, len(deps), 2):
            dp = str(deps[idx] or "")
            if dp and os.path.isfile(dp):
              dnk2 = os.path.normcase(os.path.abspath(dp))
              if dnk2 not in seen_deps:
                seen_deps.add(dnk2)
                transitive_sources.append(os.path.abspath(dp))
      except Exception:
        pass

    try:
      sw_app.CloseAllDocuments(True)
    except Exception:
      pass

    for tsrc in transitive_sources:
      tdst_flat = os.path.join(sb_dir, os.path.basename(tsrc))
      if os.path.isfile(tsrc) and not os.path.exists(tdst_flat):
        shutil.copy2(tsrc, tdst_flat)
    for r_dir, d_names, f_names in os.walk(src_dir):
      rel_d = os.path.relpath(r_dir, src_dir)
      if rel_d != "." and (rel_d.count(os.sep) + 1) >= 3:
        d_names[:] = []
        continue
      d_names[:] = [
          d
          for d in d_names
          if not d.startswith(".")
          and d.lower() not in ("__pycache__", "$recycle.bin")
      ]
      for sib in f_names:
        if sib.lower().endswith(
            (".sldprt", ".sldasm", ".slddrw")
        ) and not sib.startswith("~$"):
          sib_full = os.path.join(r_dir, sib)
          sib_flat = os.path.join(sb_dir, sib)
          if os.path.isfile(sib_full) and not os.path.exists(sib_flat):
            shutil.copy2(sib_full, sib_flat)

    for fn in sorted(os.listdir(sb_dir)):
      fp = os.path.join(sb_dir, fn)
      if os.path.isfile(fp):
        _make_writable(fp)
        cloned_files.append(fp)

    try:
      sw_app.SetSearchFolders(0, sb_dir)
    except Exception:
      pass

    target_open = os.path.join(sb_dir, src_base)
    doc = sw_open_doc(target_open, sw_app=sw_app, silent=True)
    if doc is not None:
      try:
        doc.Save3(5, 0, 0)
      except Exception:
        pass
  else:
    target_open = os.path.join(sb_dir, src_base)
    if os.path.normcase(os.path.abspath(src_path)) != os.path.normcase(
        os.path.abspath(target_open)
    ):
      shutil.copy2(src_path, target_open)
    _make_writable(target_open)
    cloned_files.append(target_open)
    doc = sw_open_doc(target_open, sw_app=sw_app, silent=True)

  if doc is None:
    doc = sw_app.ActiveDoc
  if doc is None:
    raise RuntimeError(f"Failed opening working copy: {target_open}")

  try:
    sb_fmap: dict[str, dict[str, int]] = {}
    for sb_r, _, sb_fs in os.walk(sb_dir):
      for sb_fn in sb_fs:
        if sb_fn == ".gemcad_clone_manifest.json":
          continue
        sb_fp = os.path.join(sb_r, sb_fn)
        try:
          sb_st = os.stat(sb_fp)
          sb_fmap[os.path.relpath(sb_fp, sb_dir).replace("\\", "/")] = {
              "size": int(sb_st.st_size),
              "mtime_ns": int(sb_st.st_mtime_ns),
          }
        except OSError:
          pass
    with open(
        os.path.join(sb_dir, ".gemcad_clone_manifest.json"),
        "w",
        encoding="utf-8",
    ) as sb_mf:
      json.dump(
          {
              "schema_version": 1,
              "adapter": "solidworks",
              "source_origin": "windows_file",
              "source_path": os.path.abspath(src_path),
              "cloned_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "files": sb_fmap,
          },
          sb_mf,
      )
  except Exception:
    pass

  dt_val = int(val(doc, "GetType") or 1)
  title_str = str(val(doc, "GetTitle") or os.path.basename(target_open))
  comp_cnt = 0
  if dt_val == 2:
    try:
      comp_cnt = len(list(doc.GetComponents(False) or []))
    except Exception:
      comp_cnt = 0
  mass_info = host_globals["sw_inspect_mass_and_inertia"](doc)
  bbox_info = host_globals["sw_get_exact_bounding_box"](doc)
  inspect_tree_fn = host_globals.get("sw_inspect_project_assembly_tree")
  list_open_fn = host_globals.get("sw_list_open_documents")
  sb_tree = (
      inspect_tree_fn(sb_dir, sw_app=sw_app)
      if callable(inspect_tree_fn)
      else None
  )
  open_docs_now = (
      list_open_fn(sw_app=sw_app) if callable(list_open_fn) else None
  )
  host_globals["result"] = {
      "working_copy_path": target_open,
      "working_copy_dir": sb_dir,
      "cloned_files": cloned_files,
      "cloned_file_count": len(cloned_files),
      "title": title_str,
      "doc_type": "assembly" if dt_val == 2 else "part",
      "component_count": comp_cnt,
      "is_opened_read_only": bool(val(doc, "IsOpenedReadOnly")),
      "mass_and_inertia": mass_info,
      "bounding_box": bbox_info,
      "project_assembly_tree": sb_tree,
      "open_documents": open_docs_now,
  }
