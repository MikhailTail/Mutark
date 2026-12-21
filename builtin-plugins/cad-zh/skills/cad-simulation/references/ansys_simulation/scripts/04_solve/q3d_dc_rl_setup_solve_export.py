# Verified: Ansys Electronics Desktop 2026 R1 (Q3D Extractor), PyAEDT 1.5.0 / 1.7.0,
# non-graphical desktop on Windows, L2 API verification 2026-10-21.
"""Parametric Q3D Extractor DC-RL setup, terminal assignment, solve, DCR Matrix readback, and archive.

Usage:
  python q3d_dc_rl_setup_solve_export.py <cfg.json>
cfg:
  {
    "out_dir": "<dir>",
    "stem": "q3d_dc_demo",
    "version": "2026.1",
    "length_mm": 10.0,
    "width_mm": 1.0,
    "thickness_mm": 0.035,
    "conductivity_s_per_m": 5.8e7
  }

Verified API traps & working forms (AEDT 2026 R1 Q3D, PyAEDT 1.5.0 / 1.7.0):
  1. Net & terminal assignment (busbar and DC plane-with-vias cases):
     - `q3d.assign_net(assignment=[bar], net_name="Net")` assigns the conductor
     net.
     - `q3d.source(assignment=src_face, direction=0, name="Src",
     net_name="Net")` and
       `q3d.sink(assignment=snk_face, direction=0, name="Snk", net_name="Net")`
       assign DC/AC terminals on end faces.
  2. DC-Only setup creation (DC resistance and inductance benchmark cases):
     - `q3d.create_setup(name="DC_Only", capacitance_enabled=False,
     ac_rl_enabled=False, dc_enabled=True)` fuzzy-matches
       all three `*_enabled` kwargs to the top-level `'Enabled'` key, leaving
       `"Cap"` and `"AC"` solver blocks active!
     - Explicitly remove `"Cap"` and `"AC"` via `setup.props.pop("Cap", None);
     setup.props.pop("AC", None); setup.update()`.
  3. DC Matrix report & `get_solution_data` (DC resistance and inductance
  read-back):
     - In Q3D 2026.1, `available_report_types` is `['Matrix']` (NOT `'DCR
     Matrix'`).
     - For a DC-only setup (no `"AC"` block),
     `design_setups["DC_Only"].default_intrinsics` still includes `"Freq"`,
       which causes `get_solution_data` to fail unless you first call
       `q3d.design_setups["DC_Only"].default_intrinsics.pop("Freq", None)`
       before calling
       `q3d.post.get_solution_data(expressions=["DCR(Net:Src,Net:Src)",
       "DCL(Net:Src,Net:Src)"],
       setup_sweep_name="DC_Only : LastAdaptive", report_category="Matrix",
       context="Original")`.
  4. Native matrix & convergence export (DC RL matrix, convergence, and `.aedtz`
  archive):
     - `q3d.export_matrix_data(file_name=..., problem_type="DC RL",
     setup="DC_Only", sweep="LastAdaptive")`
       and `q3d.export_convergence(setup="DC_Only", output_file=...)` export the
       matrix and convergence table.
     - `q3d.archive_project(project_path=..., include_external_files=True,
     include_results_file=True)` writes a
       self-contained `.aedtz` archive.
"""

import json
import os
import sys

from ansys.aedt.core import Q3d


def _real_values(sol_data, expr):
  if hasattr(sol_data, "data_real"):
    return list(sol_data.data_real(expr))
  _, vals = sol_data.get_expression_data(expr, formula="real")
  return list(vals)


def run_q3d_dc(cfg):
  out_dir = os.path.normpath(cfg["out_dir"])
  os.makedirs(out_dir, exist_ok=True)
  stem = cfg.get("stem", "q3d_dc_demo")
  version = cfg.get("version", "2026.1")
  length_mm = float(cfg.get("length_mm", 10.0))
  width_mm = float(cfg.get("width_mm", 1.0))
  thickness_mm = float(cfg.get("thickness_mm", 0.035))
  sigma = float(cfg.get("conductivity_s_per_m", 5.8e7))

  proj_path = os.path.join(out_dir, f"{stem}.aedt")
  for p in (proj_path, proj_path + ".lock"):
    if os.path.exists(p):
      os.remove(p)

  q3d = Q3d(
      project=proj_path,
      design="Q3D_DC",
      version=version,
      non_graphical=True,
      new_desktop=True,
  )
  try:
    q3d.modeler.model_units = "mm"
    mat_cu = q3d.materials.add_material("cu_cond")
    mat_cu.conductivity = sigma

    bar = q3d.modeler.create_box(
        origin=[0.0, 0.0, 0.0],
        sizes=[length_mm, width_mm, thickness_mm],
        name="BusBar",
        material="cu_cond",
    )
    q3d.assign_net(assignment=[bar], net_name="Net")

    src_face = None
    snk_face = None
    for f in bar.faces:
      if abs(f.center[0] - 0.0) < 1e-4:
        src_face = f
      elif abs(f.center[0] - length_mm) < 1e-4:
        snk_face = f

    q3d.source(assignment=src_face, direction=0, name="Src", net_name="Net")
    q3d.sink(assignment=snk_face, direction=0, name="Snk", net_name="Net")

    setup = q3d.create_setup(name="DC_Only")
    setup.props["Enabled"] = True
    setup.props["SaveFields"] = False
    setup.props.pop("Cap", None)
    setup.props.pop("AC", None)
    setup.props["DC"]["Cond"]["MaxPass"] = 10
    setup.props["DC"]["Cond"]["MinPass"] = 2
    setup.props["DC"]["Cond"]["MinConvPass"] = 2
    setup.props["DC"]["Cond"]["PerError"] = 0.5
    setup.props["DC"]["Cond"]["PerRefine"] = 30
    setup.update()

    q3d.analyze_setup("DC_Only")

    q3d.design_setups["DC_Only"].default_intrinsics.pop("Freq", None)
    sd = q3d.post.get_solution_data(
        expressions=["DCR(Net:Src,Net:Src)", "DCL(Net:Src,Net:Src)"],
        setup_sweep_name="DC_Only : LastAdaptive",
        report_category="Matrix",
        context="Original",
    )
    dcr_vals = _real_values(sd, "DCR(Net:Src,Net:Src)")
    dcr_unit = sd.units_data.get("DCR(Net:Src,Net:Src)", "")

    q3d.post.create_report(
        expressions=["DCL(Net:Src,Net:Src)", "DCR(Net:Src,Net:Src)"],
        setup_sweep_name="DC_Only : LastAdaptive",
        domain="Sweep",
        report_category="Matrix",
        context="Original",
        plot_name="Q3D_DC_Matrix_Report",
    )
    csv_file = q3d.post.export_report_to_csv(
        project_dir=out_dir, plot_name="Q3D_DC_Matrix_Report"
    )

    mat_file = os.path.join(out_dir, f"{stem}_dcr_matrix.txt")
    q3d.export_matrix_data(
        file_name=mat_file,
        problem_type="DC RL",
        setup="DC_Only",
        sweep="LastAdaptive",
    )
    conv_file = q3d.export_convergence(
        setup="DC_Only",
        variations="",
        output_file=os.path.join(out_dir, f"{stem}.conv"),
    )
    q3d.save_project()
    arch_file = os.path.join(out_dir, f"{stem}.aedtz")
    q3d.archive_project(
        project_path=arch_file,
        include_external_files=True,
        include_results_file=True,
    )
    return {
        "dcr_val": float(dcr_vals[0]) if dcr_vals else None,
        "dcr_unit": dcr_unit,
        "csv_file": str(csv_file),
        "matrix_file": mat_file,
        "conv_file": str(conv_file),
        "archive_file": arch_file,
    }
  finally:
    q3d.release_desktop(close_projects=True, close_desktop=True)


def main():
  with open(sys.argv[1], "r", encoding="utf-8") as f:
    cfg = json.load(f)
  res = run_q3d_dc(cfg)
  print(json.dumps(res, indent=2, default=str))


if __name__ == "__main__":
  main()
