"""SolidWorks project directory entry-file probe script."""

from __future__ import annotations

import os
from typing import Any


def main(cfg: dict[str, Any], host_globals: dict[str, Any]) -> None:
  """Resolves the entry `.SLDASM`/`.SLDPRT` inside a Windows project directory."""
  p_in = str(cfg["win_path"] or "")
  req_doc_t = str(cfg["req_title"] or "").strip()
  sw_app = host_globals["sw_app"]
  sw_inspect_project_assembly_tree = host_globals[
      "sw_inspect_project_assembly_tree"
  ]

  if os.path.isdir(p_in):
    pt = sw_inspect_project_assembly_tree(p_in, sw_app=sw_app)
    chosen_fp = ""
    if req_doc_t:
      req_low = req_doc_t.lower()
      req_stem = os.path.splitext(os.path.basename(req_low))[0]
      all_fps = (
          (pt.get("root_assemblies") or [])
          + (pt.get("sub_assemblies") or [])
          + (pt.get("standalone_parts") or [])
          + (pt.get("referenced_parts") or [])
          + (pt.get("drawings") or [])
      )
      for fp_cand in all_fps:
        bn_low = os.path.basename(fp_cand).lower()
        if bn_low == req_low or os.path.splitext(bn_low)[0] == req_stem:
          chosen_fp = fp_cand
          break
    if not chosen_fp and pt.get("recommended_entry_file"):
      chosen_fp = str(pt["recommended_entry_file"])
    if not chosen_fp:
      all_only = (pt.get("standalone_parts") or []) + (
          pt.get("referenced_parts") or []
      )
      if len(all_only) == 1 and not (pt.get("root_assemblies") or []):
        chosen_fp = str(all_only[0])
    host_globals["result"] = {
        "is_dir": True,
        "chosen_file_path": chosen_fp,
        "project_assembly_tree": pt,
    }
  else:
    host_globals["result"] = {
        "is_dir": False,
        "chosen_file_path": p_in,
        "project_assembly_tree": None,
    }
