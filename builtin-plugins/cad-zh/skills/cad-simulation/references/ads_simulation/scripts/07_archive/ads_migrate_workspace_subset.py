#!/usr/bin/env python3
"""Extract a folder subset from an ADS 2027 workspace into a self-contained workspace.

Copies only the cells, Data Displays (.dds), and datasets (.ds) belonging to a
named <Folder> in workspace.ads, gathers all external S-parameter (.sNp), IBIS
(.ibs), EyeMask (.msk), and BatchSim CSV files referenced by those schematics
into <dst_workspace>/data/, rebinds component file parameters via
keysight.ads.de.db_uu, and verifies netlist generation across all migrated
cells.

Verified on ADS 2027 (keysight.ads.de, keysight.ads.de.db_uu).
"""

import argparse
import os
import shutil
import sys
import types
import xml.etree.ElementTree as ET

FILE_PARAM_NAMES = frozenset({
    "File",
    "IbisFile",
    "IbisFileBack",
    "IbisFileName",
    "EyeMask",
    "EyeMaskFileName",
    "SweepArgument",
    "FileName",
})

IGNORE_VALUES = frozenset({
    "",
    "0",
    "1",
    "yes",
    "no",
    "linear",
    "touchstone",
    "constant",
    "All",
    "waveform.txt",
})


def _bootstrap_headless_ads(hpeesof_dir: str) -> None:
  """Configures HPEESOF_DIR DLL paths and a headless PySide6 stub."""
  os.environ["HPEESOF_DIR"] = hpeesof_dir
  if hasattr(os, "add_dll_directory"):
    bin_dir = os.path.join(hpeesof_dir, "bin")
    if os.path.isdir(bin_dir):
      os.add_dll_directory(bin_dir)
  if "PySide6" not in sys.modules:
    pyside6 = types.ModuleType("PySide6")
    qtwidgets = types.ModuleType("PySide6.QtWidgets")

    class _QWidgetStub:
      pass

    qtwidgets.QWidget = _QWidgetStub
    pyside6.QtWidgets = qtwidgets
    sys.modules["PySide6"] = pyside6
    sys.modules["PySide6.QtWidgets"] = qtwidgets


def _copy_if_needed(src: str, dst: str) -> None:
  """Copies src to dst if dst is missing or differs in size."""
  os.makedirs(os.path.dirname(dst), exist_ok=True)
  if not os.path.exists(dst) or os.path.getsize(src) != os.path.getsize(dst):
    shutil.copy2(src, dst)


def _collect_folder_items(
    folder_elem: ET.Element,
) -> tuple[list[str], list[str]]:
  """Recursively collects Cell and Data_Display names under a Folder XML element."""
  cells = []
  displays = []
  for child in folder_elem:
    if child.tag == "Folder":
      sub_c, sub_d = _collect_folder_items(child)
      cells.extend(sub_c)
      displays.extend(sub_d)
    elif child.tag == "Cell" and child.attrib.get("Name"):
      cells.append(child.attrib["Name"])
    elif child.tag == "Data_Display" and child.attrib.get("Name"):
      displays.append(child.attrib["Name"])
  return cells, displays


def _resolve_external_file(
    raw_path: str, src_ws: str, search_dirs: list[str]
) -> str | None:
  """Resolves a schematic model file path against src_ws and search_dirs."""
  norm_path = raw_path.replace("/", os.sep).replace("\\", os.sep)
  bname = os.path.basename(norm_path)
  candidates = [
      raw_path,
      os.path.join(src_ws, "data", raw_path),
      os.path.join(src_ws, "data", bname),
      os.path.join(src_ws, raw_path),
  ]
  for sdir in search_dirs:
    candidates.append(os.path.join(sdir, raw_path))
    candidates.append(os.path.join(sdir, bname))
  for cand in candidates:
    if os.path.isfile(cand):
      return os.path.abspath(cand)
  for sdir in search_dirs:
    if os.path.isdir(sdir):
      for root, _, files in os.walk(sdir):
        if bname in files:
          return os.path.abspath(os.path.join(root, bname))
  return None


def migrate_workspace_subset(
    src_ws: str,
    dst_ws: str,
    folder_name: str,
    search_dirs: list[str],
    verify_netlist: bool = True,
) -> dict[str, int]:
  """Extracts folder_name from src_ws into dst_ws and localizes all model files."""
  ws_xml_path = os.path.join(src_ws, "workspace.ads")
  tree = ET.parse(ws_xml_path)
  root = tree.getroot()

  target_folder = None
  for elem in root.iter("Folder"):
    if elem.attrib.get("Name") == folder_name:
      target_folder = elem
      break
  if target_folder is None:
    raise ValueError(f"Folder '{folder_name}' not found in {ws_xml_path}")

  cell_specs, dds_names = _collect_folder_items(target_folder)
  libs_cells: dict[str, list[str]] = {}
  for spec in cell_specs:
    lib_name, cell_name = spec.split(":", 1)
    libs_cells.setdefault(lib_name, []).append(cell_name)

  dst_data = os.path.join(dst_ws, "data")
  os.makedirs(dst_ws, exist_ok=True)
  os.makedirs(dst_data, exist_ok=True)

  for cfg in [
      "cds.lib",
      "de_sim.cfg",
      "hpeesofsim.cfg",
      "layout.prf",
      "schematic.prf",
      "ads_datacmps_lay.prf",
      "ads_rflib_lay.prf",
  ]:
    src_cfg = os.path.join(src_ws, cfg)
    if os.path.isfile(src_cfg):
      _copy_if_needed(src_cfg, os.path.join(dst_ws, cfg))

  lib_defs_lines = [
      "INCLUDE $HPEESOF_DIR/oalibs/analog_rf.defs",
      "INCLUDE $HPEESOF_DIR/oalibs/dsp.defs",
  ]
  for lib_name, cells in libs_cells.items():
    lib_defs_lines.append(f"DEFINE {lib_name} {lib_name}")
    lib_defs_lines.append(f"ASSIGN {lib_name} libMode shared")
    lay_prf = f"{lib_name}_lay.prf"
    if os.path.isfile(os.path.join(src_ws, lay_prf)):
      _copy_if_needed(
          os.path.join(src_ws, lay_prf), os.path.join(dst_ws, lay_prf)
      )
    src_lib = os.path.join(src_ws, lib_name)
    dst_lib = os.path.join(dst_ws, lib_name)
    os.makedirs(dst_lib, exist_ok=True)
    for meta in [
        ".oalib",
        "cdsinfo.tag",
        "eesof_lib.cfg",
        "schematic.prf",
        "tech.db",
    ]:
      src_m = os.path.join(src_lib, meta)
      if os.path.isfile(src_m):
        _copy_if_needed(src_m, os.path.join(dst_lib, meta))
    for cell_name in cells:
      src_cell = os.path.join(src_lib, cell_name)
      dst_cell = os.path.join(dst_lib, cell_name)
      if os.path.exists(dst_cell):
        shutil.rmtree(dst_cell)
      shutil.copytree(src_cell, dst_cell)
      src_ds = os.path.join(src_ws, "data", f"{cell_name}.ds")
      if os.path.isfile(src_ds):
        _copy_if_needed(src_ds, os.path.join(dst_data, f"{cell_name}.ds"))
      src_df = os.path.join(src_ws, "data", f"{cell_name}_data")
      dst_df = os.path.join(dst_data, f"{cell_name}_data")
      if os.path.isdir(src_df) and not os.path.exists(dst_df):
        shutil.copytree(src_df, dst_df)
      src_dc = os.path.join(
          src_ws, "data", "dc_annotation", f"{lib_name}_{cell_name}_schematic"
      )
      dst_dc = os.path.join(
          dst_data, "dc_annotation", f"{lib_name}_{cell_name}_schematic"
      )
      if os.path.isdir(src_dc) and not os.path.exists(dst_dc):
        os.makedirs(os.path.dirname(dst_dc), exist_ok=True)
        shutil.copytree(src_dc, dst_dc)

  with open(os.path.join(dst_ws, "lib.defs"), "w", encoding="utf-8") as f:
    f.write("\n".join(lib_defs_lines) + "\n")

  for dds_file in dds_names:
    src_dds = os.path.join(src_ws, dds_file)
    if os.path.isfile(src_dds):
      _copy_if_needed(src_dds, os.path.join(dst_ws, dds_file))

  with open(os.path.join(dst_ws, "dds.cfg"), "w", encoding="utf-8") as f:
    for idx, dds_file in enumerate(dds_names[:10]):
      f.write(f"DDS_FILE_NAME_OPEN_HISTORY_{idx}={dst_ws}\\{dds_file}\n")

  import keysight.ads.dds  # pylint: disable=g-import-not-at-top,unused-import
  import keysight.ads.dataset  # pylint: disable=g-import-not-at-top,unused-import
  from keysight.ads import de  # pylint: disable=g-import-not-at-top
  from keysight.ads.de import db_uu  # pylint: disable=g-import-not-at-top

  # Write initial workspace.ads before opening in keysight.ads.de
  folder_xml = ET.tostring(target_folder, encoding="unicode")
  ws_lines = [
      '<ADSWorkspace Revision="71" Version="100">',
      '    <Workspace Name="">',
      '        <LibraryDefs Name="lib.defs" />',
      '        <ConfigFile Name="dds.cfg" />',
      '        <ConfigFile Name="de_sim.cfg" />',
      '        <ConfigFile Name="hpeesofsim.cfg" />',
      '        <Preferences Name="layout.prf" />',
      '        <Preferences Name="schematic.prf" />',
      '        <Library Name="ads_standard_layers" />',
      '        <Library Name="ads_schematic_layers" />',
      '        <Library Name="empro_standard_layers" />',
      '        <Library Name="ads_builtin" />',
      '        <Library Name="ads_rflib" />',
      '        <Library Name="ads_sources" />',
      '        <Library Name="ads_simulation" />',
      '        <Library Name="ads_tlines" />',
      '        <Library Name="ads_bondwires" />',
      '        <Library Name="ads_datacmps" />',
      '        <Library Name="ads_behavioral" />',
      '        <Library Name="ads_textfonts" />',
      '        <Library Name="ads_common_cmps" />',
      '        <Library Name="ads_designs" />',
      '        <Library Name="ads_pelib" />',
      '        <Library Name="ads_serdes_ref_channel" />',
      '        <Library Name="ads_quantum" />',
      '        <Library Name="Simulation_Sequencing" />',
  ]
  for lib_name in libs_cells:
    ws_lines.append(f'        <Library Name="{lib_name}" />')
  ws_lines.append("        " + folder_xml)
  for _, cells in libs_cells.items():
    for cell_name in cells:
      ws_lines.append(f'        <Dataset Name="{cell_name}.ds" />')
  ws_lines.append("    </Workspace>")
  ws_lines.append("</ADSWorkspace>")
  with open(os.path.join(dst_ws, "workspace.ads"), "w", encoding="utf-8") as f:
    f.write("\n".join(ws_lines) + "\n")

  de.open_workspace(dst_ws)
  copied_files: set[str] = set()
  updated_params = 0

  for spec in cell_specs:
    lib_name, cell_name = spec.split(":", 1)
    design = db_uu.open_design(
        (lib_name, cell_name, "schematic"), db_uu.DesignMode.APPEND
    )
    cell_updated = False
    for inst in design.instances:
      inst_lib = str(getattr(inst, "model_library_name", ""))
      inst_cell = str(getattr(inst, "model_cell_name", ""))
      if inst_lib in libs_cells and inst_cell:
        src_sub = os.path.join(src_ws, inst_lib, inst_cell)
        dst_sub = os.path.join(dst_ws, inst_lib, inst_cell)
        if os.path.isdir(src_sub) and not os.path.exists(dst_sub):
          shutil.copytree(src_sub, dst_sub)
      comp_name = getattr(inst, "component_name", "")
      for param in inst.parameters:
        val_str = str(param.value).strip()
        unquoted = val_str.strip('"').strip("'")
        if unquoted in IGNORE_VALUES:
          continue
        is_file_param = param.name in FILE_PARAM_NAMES or any(
            ext in unquoted.lower()
            for ext in (".s", ".ibs", ".ami", ".dll", ".msk", ".csv")
        )
        if not is_file_param:
          continue
        if param.name == "FileName" and "SPOutput" in comp_name:
          continue
        resolved = _resolve_external_file(unquoted, src_ws, search_dirs)
        if resolved is None:
          raise FileNotFoundError(
              f"Unresolved file reference in {spec}:{inst.name}.{param.name}:"
              f" {unquoted}"
          )
        bname = os.path.basename(resolved)
        local_dst = os.path.join(dst_data, bname)
        _copy_if_needed(resolved, local_dst)
        copied_files.add(bname)
        new_val = f'"{local_dst}"'
        if val_str != new_val:
          param.value = new_val
          updated_params += 1
          cell_updated = True
    if cell_updated:
      design.save_design()

  if verify_netlist:
    for spec in cell_specs:
      design = db_uu.open_design(f"{spec}:schematic")
      nl = design.generate_netlist()
      if not nl.strip():
        raise RuntimeError(f"Empty netlist generated for {spec}")

  de.close_workspace()
  return {
      "cells_migrated": len(cell_specs),
      "external_files_copied": len(copied_files),
      "parameters_updated": updated_params,
  }


def main() -> None:
  """CLI entry point for migrating an ADS workspace folder subset."""
  parser = argparse.ArgumentParser(
      description=(
          "Migrate a folder subset of an ADS 2027 workspace with all"
          " referenced S-parameter, IBIS, EyeMask, and CSV files localized."
      )
  )
  parser.add_argument(
      "--src-workspace", required=True, help="Source ADS workspace path"
  )
  parser.add_argument(
      "--dst-workspace", required=True, help="Target ADS workspace path"
  )
  parser.add_argument(
      "--folder", required=True, help="<Folder Name> in workspace.ads"
  )
  parser.add_argument(
      "--extra-search-dir",
      action="append",
      default=[],
      help="Additional directory to search for referenced model files",
  )
  parser.add_argument(
      "--hpeesof-dir",
      default=os.environ.get(
          "HPEESOF_DIR", r"C:\Program Files\Keysight\ADS2027"
      ),
      help="ADS installation root (HPEESOF_DIR)",
  )
  args = parser.parse_args()
  _bootstrap_headless_ads(args.hpeesof_dir)
  stats = migrate_workspace_subset(
      src_ws=args.src_workspace,
      dst_ws=args.dst_workspace,
      folder_name=args.folder,
      search_dirs=args.extra_search_dir,
      verify_netlist=True,
  )
  print(f"Migration complete: {stats}")


if __name__ == "__main__":
  main()
