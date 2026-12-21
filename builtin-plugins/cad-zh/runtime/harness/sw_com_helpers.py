#!/usr/bin/env python3
"""Reusable 100% Live SolidWorks 2024 SP5.0 COM Builder Code Blocks for Domains D, E, F, G.

Loads the standalone SolidWorks COM helper modules from `sw_com_runtime/` and
re-exports them under the original string constant names (`COMMON_SW_PREAMBLE`,
`COSMOS_NATIVE_STATIC_HELPER`, `COSMOS_3D_THERMAL_AND_CFD_SOLVER`,
`ASM_COMPONENT_AND_GEAR_HELPER`, `DFM_AND_DIMXPERT_COM_HELPER`).
"""

from __future__ import annotations

import inspect
import os
import pathlib


def _load_sw_com_runtime_fragment(filename: str) -> str:
  """Loads a standalone SolidWorks COM runtime fragment from `sw_com_runtime/`."""
  src_file = globals().get("__file__")
  if not src_file:
    frame = inspect.currentframe()
    if frame is not None and frame.f_code is not None:
      src_file = frame.f_code.co_filename
  candidates: list[pathlib.Path] = []
  if src_file:
    raw_dir = pathlib.Path(str(src_file)).parent
    candidates.append(raw_dir / "sw_com_runtime" / filename)
    candidates.append(raw_dir / "harness" / "sw_com_runtime" / filename)
    candidates.append(raw_dir.parent / "harness" / "sw_com_runtime" / filename)
    try:
      res_dir = pathlib.Path(str(src_file)).resolve().parent
      candidates.append(res_dir / "sw_com_runtime" / filename)
      candidates.append(res_dir / "harness" / "sw_com_runtime" / filename)
      candidates.append(
          res_dir.parent / "harness" / "sw_com_runtime" / filename
      )
    except OSError:
      pass
  test_srcdir = os.environ.get("TEST_SRCDIR", "").strip()
  if test_srcdir:
    candidates.append(
        pathlib.Path(test_srcdir)
        / "google3"
        / "prototypes"
        / "projects"
        / "physical_engineering"
        / "harness"
        / "sw_com_runtime"
        / filename
    )
  for cand in candidates:
    try:
      if cand.is_file():
        return cand.read_text(encoding="utf-8")
    except OSError:
      continue
  searched = ", ".join(str(c) for c in candidates)
  raise FileNotFoundError(
      f"Could not locate SolidWorks COM runtime fragment {filename!r};"
      f" searched: {searched}"
  )


COMMON_SW_PREAMBLE = _load_sw_com_runtime_fragment("common_sw_preamble.py")
COSMOS_NATIVE_STATIC_HELPER = _load_sw_com_runtime_fragment(
    "cosmos_native_static_helper.py"
)
COSMOS_3D_THERMAL_AND_CFD_SOLVER = _load_sw_com_runtime_fragment(
    "cosmos_3d_thermal_and_cfd_solver.py"
)
ASM_COMPONENT_AND_GEAR_HELPER = _load_sw_com_runtime_fragment(
    "asm_component_and_gear_helper.py"
)
DFM_AND_DIMXPERT_COM_HELPER = _load_sw_com_runtime_fragment(
    "dfm_and_dimxpert_com_helper.py"
)
