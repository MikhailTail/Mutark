"""SolidWorks native + transitive child parts + STEP/STL release export script."""

# pylint: disable=broad-exception-caught

from __future__ import annotations

import os
import shutil
from typing import Any


def _clear_readonly_and_remove(path: str) -> None:
  """Clears any read-only attribute on `path` before removing it."""
  if os.path.exists(path):
    try:
      os.chmod(path, 0o666)
    except OSError:
      pass
    os.remove(path)


def _copy_writable(src: str, dst: str) -> None:
  """Copies `src` to `dst` without propagating Windows read-only attributes."""
  if os.path.exists(dst):
    try:
      os.chmod(dst, 0o666)
    except OSError:
      pass
  shutil.copyfile(src, dst)


def main(cfg: dict[str, Any], host_globals: dict[str, Any]) -> None:
  """Exports native SolidWorks, transitive assembly refs, STEP AP214, and STL."""
  sw_app = host_globals["sw_app"]
  val = host_globals["val"]
  sw_export_step = host_globals["sw_export_step"]
  sw_export_stl = host_globals["sw_export_stl"]

  target_doc = str(cfg["target_doc"] or "")
  output_stem = str(cfg["output_stem"] or "")
  win_export_dir = str(cfg["windows_export_dir"] or "").strip()
  rem_base = str(cfg["rem_base"] or "")
  include_step = bool(cfg["include_step"])
  include_stl = bool(cfg["include_stl"])

  sw_activate_doc = host_globals.get("sw_activate_doc")
  if target_doc and callable(sw_activate_doc):
    act_e = sw_activate_doc(target_doc, open_if_needed=True, sw_app=sw_app)
    if isinstance(act_e, dict) and not act_e.get("activated", False):
      raise RuntimeError(
          f"Could not activate target_doc {target_doc!r}: {act_e}"
      )

  doc = sw_app.ActiveDoc
  if doc is None:
    raise RuntimeError("No active SolidWorks document to export.")

  t_raw = str(val(doc, "GetTitle") or "part")
  t_stem = os.path.splitext(os.path.basename(t_raw))[0]
  stem_req = output_stem.strip()
  stem = stem_req if stem_req else t_stem
  stem = (
      "".join(c if (c.isalnum() or c in "-_") else "_" for c in stem).strip("_")
      or "gemcad_release"
  )

  dt_num = int(val(doc, "GetType") or 1)
  native_ext = ".SLDASM" if dt_num == 2 else ".SLDPRT"

  rel_dir = (
      win_export_dir
      if win_export_dir
      else os.path.join(rem_base, "release_" + stem)
  )
  os.makedirs(rel_dir, exist_ok=True)

  native_path = os.path.join(rel_dir, stem + native_ext)
  step_path = os.path.join(rel_dir, stem + ".STEP")
  stl_path = os.path.join(rel_dir, stem + ".STL")

  try:
    doc.ForceRebuild3(False)
  except Exception:
    pass
  native_save_warning = ""
  cur_p = str(val(doc, "GetPathName") or "").strip()
  same_as_src = bool(
      cur_p
      and os.path.normcase(os.path.abspath(cur_p))
      == os.path.normcase(os.path.abspath(native_path))
  )
  stale_unremoved = False
  if os.path.exists(native_path) and not same_as_src:
    try:
      _clear_readonly_and_remove(native_path)
    except OSError as rm_exc:
      stale_unremoved = os.path.exists(native_path)
      native_save_warning = f"Could not remove stale native file: {rm_exc}"
  saveas_ok = False
  if not stale_unremoved:
    try:
      save_ret = doc.SaveAs3(native_path, 0, 3)
      save_failed = (isinstance(save_ret, bool) and not save_ret) or (
          isinstance(save_ret, int)
          and not isinstance(save_ret, bool)
          and save_ret != 0
      )
      if save_failed:
        ret_msg = f"SaveAs3 copy failed (status={save_ret!r})"
        native_save_warning = (
            f"{native_save_warning}; {ret_msg}"
            if native_save_warning
            else ret_msg
        )
      elif os.path.exists(native_path):
        saveas_ok = True
    except Exception as save_exc:
      exc_msg = f"SaveAs3 copy skipped: {save_exc}"
      native_save_warning = (
          f"{native_save_warning}; {exc_msg}"
          if native_save_warning
          else exc_msg
      )
  native_exported = saveas_ok
  if not saveas_ok and not stale_unremoved:
    if cur_p and os.path.exists(cur_p):
      if same_as_src:
        native_exported = True
      else:
        try:
          _copy_writable(cur_p, native_path)
          native_exported = os.path.exists(native_path)
        except OSError as copy_exc:
          copy_msg = f"Native file copy skipped: {copy_exc}"
          native_save_warning = (
              f"{native_save_warning}; {copy_msg}"
              if native_save_warning
              else copy_msg
          )
    elif not native_save_warning:
      native_save_warning = (
          "Native copy skipped (in-memory/read-only document; non-copy"
          " save_doc avoided to preserve open session)"
      )

  remote_referenced_paths: list[str] = []
  if dt_num == 2:
    cur_src_p = str(val(doc, "GetPathName") or native_path).strip()
    seen_r = {os.path.normcase(os.path.abspath(native_path))}
    if cur_src_p and os.path.isfile(cur_src_p):
      seen_r.add(os.path.normcase(os.path.abspath(cur_src_p)))
    rq = (
        [cur_src_p]
        if (cur_src_p and os.path.isfile(cur_src_p))
        else [native_path]
    )
    while rq:
      pf = rq.pop(0)
      try:
        rd = sw_app.GetDocumentDependencies2(pf, False, False, False)
        ra = list(rd) if rd else []
      except Exception:
        ra = []
      for ri in range(0, len(ra) - 1, 2):
        rp = str(ra[ri + 1] or "").strip()
        if rp and not os.path.isfile(rp):
          sib = os.path.join(os.path.dirname(pf), os.path.basename(rp))
          if os.path.isfile(sib):
            rp = sib
        if rp and os.path.isfile(rp):
          rnk = os.path.normcase(os.path.abspath(rp))
          if rnk not in seen_r:
            seen_r.add(rnk)
            dst_ref = os.path.join(rel_dir, os.path.basename(rp))
            ref_copied = True
            if os.path.normcase(os.path.abspath(rp)) != os.path.normcase(
                os.path.abspath(dst_ref)
            ):
              try:
                _copy_writable(rp, dst_ref)
              except OSError as ref_exc:
                ref_copied = False
                ref_msg = (
                    f"Referenced part copy skipped ({os.path.basename(rp)}):"
                    f" {ref_exc}"
                )
                native_save_warning = (
                    f"{native_save_warning}; {ref_msg}"
                    if native_save_warning
                    else ref_msg
                )
            if ref_copied:
              remote_referenced_paths.append(dst_ref)
            if rp.lower().endswith(".sldasm"):
              rq.append(os.path.abspath(rp))
    try:
      for cp_e in doc.GetComponents(False) or []:
        cpp = str(val(cp_e, "GetPathName") or "").strip()
        if cpp and os.path.isfile(cpp):
          cnk = os.path.normcase(os.path.abspath(cpp))
          if cnk not in seen_r:
            seen_r.add(cnk)
            dst_ref = os.path.join(rel_dir, os.path.basename(cpp))
            comp_copied = True
            if os.path.normcase(os.path.abspath(cpp)) != os.path.normcase(
                os.path.abspath(dst_ref)
            ):
              try:
                _copy_writable(cpp, dst_ref)
              except OSError as comp_exc:
                comp_copied = False
                comp_msg = (
                    f"Component copy skipped ({os.path.basename(cpp)}):"
                    f" {comp_exc}"
                )
                native_save_warning = (
                    f"{native_save_warning}; {comp_msg}"
                    if native_save_warning
                    else comp_msg
                )
            if comp_copied:
              remote_referenced_paths.append(dst_ref)
    except Exception:
      pass

  step_saved = False
  if include_step:
    try:
      sw_app.SetUserPreferenceIntegerValue(17, 214)
    except Exception:
      pass
    step_res = sw_export_step(step_path, doc=doc, sw_app=sw_app)
    step_saved = bool(step_res.get("saved") and os.path.exists(step_path))

  stl_saved = False
  if include_stl:
    stl_res = sw_export_stl(stl_path, doc=doc, sw_app=sw_app)
    stl_saved = bool(stl_res.get("saved") and os.path.exists(stl_path))

  mass_info = host_globals["sw_inspect_mass_and_inertia"](doc)
  bbox_info = host_globals["sw_get_exact_bounding_box"](doc)
  ft_audit = host_globals["sw_rebuild_and_audit_feature_tree"](doc)
  host_globals["result"] = {
      "stem": stem,
      "doc_type": "assembly" if dt_num == 2 else "part",
      "windows_release_dir": rel_dir,
      "remote_native_path": (
          native_path
          if (native_exported and os.path.exists(native_path))
          else ""
      ),
      "remote_referenced_paths": remote_referenced_paths,
      "remote_step_path": step_path if step_saved else "",
      "remote_stl_path": stl_path if stl_saved else "",
      "step_size_bytes": os.path.getsize(step_path) if step_saved else 0,
      "stl_size_bytes": os.path.getsize(stl_path) if stl_saved else 0,
      "mass_and_inertia": mass_info,
      "bounding_box": bbox_info,
      "feature_tree_audit": ft_audit,
  }
  if native_save_warning:
    host_globals["result"]["native_save_warning"] = native_save_warning
