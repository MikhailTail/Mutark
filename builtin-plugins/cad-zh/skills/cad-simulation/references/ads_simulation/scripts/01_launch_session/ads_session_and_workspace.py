"""Keysight ADS 2027 Headless Session Bootstrap, Import Order & Workspace Archiving.

Verified against Keysight ADS 2027 (hpeesofsim / MomEngine_64 2027.00.303)
(ledger keys `ADS_TRAN_VTPULSE_VTSINE_AELE_FS_ARCHIVE`,
`ADS_WRITE_SNP_MULTI_PORT_AND_REF_Z`,
`MOM_DE_LAYOUT_SUBSTRATE_AND_BATCH_SOLVE`):
- `os.environ["HPEESOF_DIR"]` MUST be set before importing `keysight.ads.de`.
- In headless Python automation without an active GUI event loop, stubbing
  `PySide6.QtWidgets.QWidget` and importing `keysight.ads.dds` BEFORE
  `keysight.ads.dataset` and `keysight.ads.de` prevents DLL / Qt initialization
  conflicts.
- `keysight.edatoolbox.ads.ADS().archive_workspace(wrk_dir, out_7zads)` packages
  an entire workspace (including schematics, layouts, and `.ds` simulation
  datasets) into a single `.7zads` archive;
  `de.unarchive_file(out_7zads, dest_dir)` restores it with byte-identical `.ds`
  datasets.
"""

from __future__ import annotations

import os
import shutil
import sys
import types
from typing import Any, Dict, Optional


def bootstrap_ads_environment(
    hpeesof_dir: Optional[str] = None,
) -> Dict[str, Any]:
  """Configure `HPEESOF_DIR` and import ADS 2027 Python modules in safe headless order.

  Args:
      hpeesof_dir: Path to Keysight ADS installation directory. If omitted,
        reads `os.environ["HPEESOF_DIR"]`.

  Returns:
      Dictionary containing imported modules (`dds`, `ads_ds`, `de`, `db_uu`,
      `eda_ads`, `eda_ds`) and resolved `hpeesof_dir`.
  """
  resolved_dir = hpeesof_dir or os.environ.get("HPEESOF_DIR", "")
  if not resolved_dir:
    raise ValueError("HPEESOF_DIR must be provided or set in the environment.")
  os.environ["HPEESOF_DIR"] = resolved_dir

  # Stub PySide6.QtWidgets.QWidget if not already loaded to allow headless import
  if "PySide6" not in sys.modules:
    pyside6 = types.ModuleType("PySide6")
    qtwidgets = types.ModuleType("PySide6.QtWidgets")

    class _QWidgetStub:
      pass

    qtwidgets.QWidget = _QWidgetStub
    pyside6.QtWidgets = qtwidgets
    sys.modules["PySide6"] = pyside6
    sys.modules["PySide6.QtWidgets"] = qtwidgets

  # Mandatory import order: keysight.ads.dds first, then dataset, then de
  import keysight.ads.dds as dds
  import keysight.ads.dataset as ads_ds
  from keysight.ads import de
  from keysight.ads.de import db_uu
  from keysight.edatoolbox import ads as eda_ads
  from keysight.edatoolbox import dataset as eda_ds

  return {
      "hpeesof_dir": resolved_dir,
      "dds": dds,
      "ads_ds": ads_ds,
      "de": de,
      "db_uu": db_uu,
      "eda_ads": eda_ads,
      "eda_ds": eda_ds,
  }


def create_and_archive_workspace(
    parent_dir: str,
    workspace_name: str,
    library_name: str,
    extra_dataset_paths: Optional[list[str]] = None,
    archive_path: Optional[str] = None,
    hpeesof_dir: Optional[str] = None,
) -> Dict[str, Any]:
  """Create a Keysight ADS workspace + library, optionally copy `.ds` files, and archive to `.7zads`.

  Args:
      parent_dir: Directory where `<workspace_name>` will be created.
      workspace_name: Workspace folder name (e.g., `"proj_wrk"`).
      library_name: Library name inside the workspace (e.g., `"proj_lib"`).
      extra_dataset_paths: Optional list of `.ds` dataset files to copy into
        `<workspace_dir>/data/` before archiving.
      archive_path: Optional output `.7zads` file path. Defaults to
        `<parent_dir>/<workspace_name>.7zads`.
      hpeesof_dir: Optional path to Keysight ADS installation root.

  Returns:
      Summary dictionary with workspace path, archive path, and byte size.
  """
  mods = bootstrap_ads_environment(hpeesof_dir)
  de = mods["de"]

  wrk_dir = os.path.join(parent_dir, workspace_name)
  if de.workspace_is_open():
    de.close_workspace()
  if os.path.exists(wrk_dir):
    shutil.rmtree(wrk_dir)

  de.create_workspace(wrk_dir)
  ws = de.open_workspace(wrk_dir)
  lib_dir = os.path.join(wrk_dir, library_name)
  de.create_new_library(library_name, lib_dir)
  ws.add_library(library_name, lib_dir, de.LibraryMode.SHARED)

  if extra_dataset_paths:
    data_dir = os.path.join(wrk_dir, "data")
    os.makedirs(data_dir, exist_ok=True)
    for ds_path in extra_dataset_paths:
      if os.path.exists(ds_path):
        shutil.copy2(ds_path, os.path.join(data_dir, os.path.basename(ds_path)))

  de.close_workspace()

  out_7zads = archive_path or os.path.join(
      parent_dir, f"{workspace_name}.7zads"
  )
  if os.path.exists(out_7zads):
    os.remove(out_7zads)
  eda_ads = mods["eda_ads"]
  eda_ads.ADS(hpeesof_dir=mods["hpeesof_dir"]).archive_workspace(
      wrk_dir, out_7zads
  )

  return {
      "workspace_dir": wrk_dir,
      "archive_7zads": out_7zads,
      "archive_size_bytes": os.path.getsize(out_7zads),
  }
