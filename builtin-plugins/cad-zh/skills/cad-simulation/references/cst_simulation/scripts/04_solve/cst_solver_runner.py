#!/usr/bin/env python3
"""CST Studio Suite Solver Runner & Perturbation Verifier (04_solve).

Triggers 3D parametric rebuilds (`Rebuild`, `full_history_rebuild`), verifies
parametric geometry updates, and launches/monitors Time-Domain or
Frequency-Domain
solvers (`run_solver`, `start_solver`, `is_solver_running`, `abort_solver`).
"""

import time
from typing import Any


def rebuild_and_verify_parameter(
    prj: Any,
    param_name: str,
    test_value: float | str,
    restore_value: float | str,
) -> dict[str, Any]:
  """Verifies that changing a global parameter and calling Rebuild() updates the model."""
  m3d = prj.model3d
  orig = float(m3d.RestoreDoubleParameter(param_name))
  m3d.StoreParameter(param_name, str(test_value))
  m3d.Rebuild()
  perturbed = float(m3d.RestoreDoubleParameter(param_name))
  m3d.StoreParameter(param_name, str(restore_value))
  m3d.Rebuild()
  restored = float(m3d.RestoreDoubleParameter(param_name))
  return {
      "param_name": param_name,
      "orig": orig,
      "perturbed": perturbed,
      "restored": restored,
      "passed": (
          perturbed == float(test_value) and restored == float(restore_value)
      ),
  }


def run_cst_solver_blocking(prj: Any) -> dict[str, Any]:
  """Runs the active 3D solver synchronously and returns run telemetry."""
  t0 = time.time()
  m3d = prj.model3d
  solver_name = m3d.get_active_solver_name()
  ok = m3d.run_solver()
  elapsed = round(time.time() - t0, 2)
  return {
      "solver_name": solver_name,
      "succeeded": bool(ok),
      "elapsed_seconds": elapsed,
      "messages": prj.get_messages(),
  }


def run_cst_solver_async(
    prj: Any, poll_interval_s: float = 5.0, timeout_s: float = 7200.0
) -> dict[str, Any]:
  """Starts the solver asynchronously (`start_solver`) and polls until completion or timeout."""
  t0 = time.time()
  m3d = prj.model3d
  m3d.start_solver()
  while m3d.is_solver_running():
    if time.time() - t0 > timeout_s:
      m3d.abort_solver()
      return {
          "succeeded": False,
          "aborted_on_timeout": True,
          "elapsed_seconds": round(time.time() - t0, 2),
      }
    time.sleep(poll_interval_s)
  return {
      "succeeded": True,
      "aborted_on_timeout": False,
      "elapsed_seconds": round(time.time() - t0, 2),
      "run_info": m3d.get_solver_run_info(),
  }
