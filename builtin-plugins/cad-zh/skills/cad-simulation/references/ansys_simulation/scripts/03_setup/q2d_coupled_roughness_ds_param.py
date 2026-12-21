# Verified: Ansys Electronics Desktop 2026 R1 (2D Extractor Q2D), PyAEDT 1.5.0 / 1.7.0,
# non-graphical desktop on Windows, L2 API verification 2026-10-21.
"""Parametric Q2D coupled/single microstrip: Djordjevic-Sarkar Dk/Df, Huray/Groisse edge roughness,

2D edge mesh refinement, Optimetrics sweep, and multi-length S-parameter export.

Usage:
  python q2d_coupled_roughness_ds_param.py <cfg.json>
cfg:
  {
    "out_dir": "<dir>",
    "stem": "q2d_adv_demo",
    "version": "2026.1",
    "dk": 4.0,
    "df": 0.02,
    "freq_ghz": 1.0,
    "lengths_mm": [10.0, 20.0, 35.0, 80.0]
  }

Verified API traps & working forms (AEDT 2026 R1 Q2D, PyAEDT 1.5.0 / 1.7.0):
  1. Conductor assignment & edge roughness (coupled/single microstrip and
  stripline roughness cases):
     - `assign_single_signal_line` and `assign_reference_ground` do NOT exist on
     `Q2d` in PyAEDT 1.5.0/1.7.0.
     - Use `q2d.assign_single_conductor(assignment=[obj], name=...,
     conductor_type="SignalLine"|"ReferenceGround",
       solve_option="SolveInside"|"SolveOnBoundary")` where `obj` is the
       `Object3d` returned by `create_rectangle`.
     - CRITICAL: `solve_option` defaults to `"SolveInside"`, which solves bulk
     interior current and completely
       ignores edge `Finite Conductivity` roughness (`ratio = 1.000000`). Set
       `solve_option="SolveOnBoundary"`
       whenever edge roughness (`assign_huray_finitecond_to_edges` or
       `oboundary.AssignFiniteCond`) is used.
  2. Differential pairs (coupled transmission-line cross-section cases):
     - `odesign.GetModule("Solutions").SetDiffPairs(...)` is not supported in 2D
     Extractor (`GrpcApiError`).
     - Use `q2d.insert_reduced_matrix(operation_name="DiffPair",
     assignment=["SigA", "SigB"], reduced_matrix="DiffMatrix1")`
       (catching `AttributeError: 'Q2d' object has no attribute
       'reduced_matrices'` in PyAEDT 1.5.0 after creation).
     - Query `q2d.post.oreportsetup.GetAllQuantities("Matrix", "Sweep", "Setup1
     : Sweep1", ["Context:=", "DiffMatrix1"])`
       to obtain the generated differential/common-mode net name
       (`Net_<6chars>:df` and `Net_<6chars>:cm`).
  3. Djordjevic-Sarkar dielectric model (causal dispersive dielectric cases):
     - `mat.set_djordjevic_sarkar_model(dk=4.0, df=0.02, frequency=1e9)` writes
     analytic frequency-dependent expressions
       into `permittivity` and `conductivity` without `MatLowLossFreqDepData`.
     - For dialog-identical AEDT storage with `MatLowLossFreqDepData`, call
       `q2d.odefinition_manager.EditMaterial(name, mat_args)` and read back with
       `q2d.omaterial_manager.GetData(name)`.
  4. 2D Edge mesh refinement (conductor edge mesh sensitivity cases):
     - `q2d.mesh.assign_length_mesh(assignment=rect.edges,
     inside_selection=True, ...)` returns `None` (`Error in Assignment`)
       because `assign_length_mesh` only handles `int` IDs when
       `inside_selection=False` (where it labels them `"Faces"`).
     - Working form for 2D edges: call
     `q2d.omeshmodule.AssignLengthOp(["NAME:EdgeMesh", "RefineInside:=", False,
       "Enabled:=", True, "Edges:=", [e.id for e in rect.edges],
       "RestrictElem:=", False, "NumMaxElem:=", "1000",
       "RestrictLength:=", True, "MaxLength:=", "0.01mm"])`, or pass
       `assignment=["SigB"]` (object name) to `assign_length_mesh`.
  5. Optimetrics parametric sweep (parametric width and Huray surface-ratio
  sweeps):
     - Do NOT call `pset.add_calculation(calculation="R(Sig,Sig)", ...)` (raises
     `GrpcApiError: Calculation specified does not exist`).
     - Instead set `pset.props["ProdOptiSetupDataV2"]["SaveFields"] = True;
     pset.update(); pset.analyze()`, then export all
       variations with `q2d.post.create_report(..., variations={"$hu_sr":
       ["All"], "Freq": ["All"]})`.
  6. Touchstone `.sNp` export (multi-length transmission-line S-parameter
  export):
     - `q2d.export_results(...)` does NOT accept `analyze=False` in PyAEDT >=
     1.5 (`TypeError`).
     - It returns `[<proj>_1.prof, <proj>_1.conv, <proj>_1.s{2*N}p]`; use
     distinct `export_folder` subdirectories
       when exporting multiple line lengths so `<proj>_1.sNp` is not
       overwritten.
"""

import json
import math
import os
import sys

from ansys.aedt.core import Q2d
import numpy as np


def _real_vals(sol_data, expr):
  if hasattr(sol_data, "data_real"):
    return np.array(sol_data.data_real(expr), dtype=float)
  _, vals = sol_data.get_expression_data(expr, formula="real")
  return np.array(vals, dtype=float)


def apply_dialog_djordjevic_sarkar(
    app, name, dk=4.0, df=0.02, freq_ghz=1.0, sigma_dc=1e-12
):
  app.materials.add_material(name)
  f_hz = freq_ghz * 1e9
  f_hf = 159.15494e9
  eps0 = 8.8541878128e-12
  k_val = (dk * df - sigma_dc / (2.0 * math.pi * f_hz * eps0)) / math.atan(
      f_hf / f_hz
  )
  eps_inf = dk - (k_val / 2.0) * math.log((f_hf**2) / (f_hz**2) + 1.0)
  f_low = f_hf / math.exp(10.0 * df * eps_inf / k_val)
  eps_str = (
      f"{eps_inf:g}+{k_val/2.0:g}*ln(({f_hf**2:g}+Freq*Freq)/"
      f"({f_low**2:g}+Freq*Freq))"
  )
  cond_str = (
      f"{sigma_dc:g}+{2.0*math.pi*eps0*k_val:g}*Freq*"
      f"(atan(Freq/{f_low:g})-atan(Freq/{f_hf:g}))"
  )
  mat_args = [
      f"NAME:{name}",
      "CoordinateSystemType:=",
      "Cartesian",
      "BulkOrSurfaceType:=",
      1,
      ["NAME:PhysicsTypes", "set:=", ["Electromagnetic"]],
      [
          "NAME:AttachedData",
          [
              "NAME:MatLowLossFreqDepData",
              "property_data:=",
              "low_loss_frequency_dependent_data",
              "Frequency:=",
              float(freq_ghz),
              "Permittivity:=",
              float(dk),
              "LossTangent:=",
              float(df),
              "HighFreqCorner:=",
              159.15494,
              "DCPermEnable:=",
              False,
              "DCConductivity:=",
              float(sigma_dc),
              "DCPermittivity:=",
              5,
          ],
      ],
      "permittivity:=",
      eps_str,
      "conductivity:=",
      cond_str,
      "dielectric_loss_tangent:=",
      "0",
      "permeability:=",
      "1",
      "magnetic_loss_tangent:=",
      "0",
  ]
  app.odefinition_manager.EditMaterial(name, mat_args)
  return list(app.omaterial_manager.GetData(name))


def run_q2d_workflow(cfg):
  out_dir = os.path.normpath(cfg["out_dir"])
  os.makedirs(out_dir, exist_ok=True)
  stem = cfg.get("stem", "q2d_adv_demo")
  version = cfg.get("version", "2026.1")
  dk = float(cfg.get("dk", 4.0))
  df = float(cfg.get("df", 0.02))
  freq_ghz = float(cfg.get("freq_ghz", 1.0))
  lengths_mm = [
      float(x) for x in cfg.get("lengths_mm", [10.0, 20.0, 35.0, 80.0])
  ]

  proj_path = os.path.join(out_dir, f"{stem}.aedt")
  for p in (proj_path, proj_path + ".lock"):
    if os.path.exists(p):
      os.remove(p)

  q2d = Q2d(
      project=proj_path,
      design="Q2D_Coupled",
      version=version,
      non_graphical=True,
      new_desktop=True,
  )
  try:
    q2d.modeler.model_units = "mm"
    mat_ds = q2d.materials.add_material("fr4_ds_pyaedt")
    mat_ds.set_djordjevic_sarkar_model(dk=dk, df=df, frequency=freq_ghz * 1e9)
    apply_dialog_djordjevic_sarkar(
        q2d, "fr4_ds_native", dk=dk, df=df, freq_ghz=freq_ghz
    )

    mat_cu = q2d.materials.add_material("cu_sim")
    mat_cu.conductivity = 5.8e7

    q2d["w_trace"] = "0.15mm"
    q2d["s_gap"] = "0.15mm"
    q2d["h_sub"] = "0.1mm"
    q2d["t_cu"] = "0.018mm"

    gnd = q2d.modeler.create_rectangle(
        ["-1.5mm", "-t_cu", 0], ["3.0mm", "t_cu"], name="GND", material="cu_sim"
    )
    q2d.modeler.create_rectangle(
        ["-1.5mm", "0mm", 0],
        ["3.0mm", "h_sub"],
        name="Substrate",
        material="fr4_ds_native",
    )
    sig_a = q2d.modeler.create_rectangle(
        ["-s_gap/2 - w_trace", "h_sub", 0],
        ["w_trace", "t_cu"],
        name="SigA",
        material="cu_sim",
    )
    sig_b = q2d.modeler.create_rectangle(
        ["s_gap/2", "h_sub", 0],
        ["w_trace", "t_cu"],
        name="SigB",
        material="cu_sim",
    )

    q2d.modeler.create_region(
        pad_value=[300, 300, 300, 300], pad_type="Percentage Offset"
    )
    q2d.assign_single_conductor(
        assignment=[sig_a],
        name="SigA",
        conductor_type="SignalLine",
        solve_option="SolveInside",
    )
    q2d.assign_single_conductor(
        assignment=[sig_b],
        name="SigB",
        conductor_type="SignalLine",
        solve_option="SolveInside",
    )
    q2d.assign_single_conductor(
        assignment=[gnd],
        name="GND",
        conductor_type="ReferenceGround",
        solve_option="SolveInside",
    )

    try:
      q2d.insert_reduced_matrix(
          operation_name="DiffPair",
          assignment=["SigA", "SigB"],
          reduced_matrix="DiffMatrix1",
      )
    except AttributeError:
      pass

    q2d.omeshmodule.AssignLengthOp([
        "NAME:TraceEdgeMesh",
        "RefineInside:=",
        False,
        "Enabled:=",
        True,
        "Edges:=",
        [e.id for e in sig_a.edges],
        "RestrictElem:=",
        False,
        "NumMaxElem:=",
        "1000",
        "RestrictLength:=",
        True,
        "MaxLength:=",
        "0.025mm",
    ])

    setup = q2d.create_setup(name="Setup1")
    setup.props["MaxPasses"] = 15
    setup.props["PercentError"] = 0.5
    setup.update()
    sweep = setup.add_sweep(name="Sweep1", sweep_type="Discrete")
    sweep.props["RangeType"] = "LinearStep"
    sweep.props["RangeStart"] = "1GHz"
    sweep.props["RangeEnd"] = "10GHz"
    sweep.props["RangeStep"] = "3GHz"
    sweep.props["Type"] = "Discrete"
    sweep.update()

    q2d.analyze_setup("Setup1")
    mstat_file = q2d.export_mesh_stats(setup="Setup1")

    # Discover auto-named differential net in DiffMatrix1 and export Zdiff CSV
    diff_qs = list(
        q2d.post.oreportsetup.GetAllQuantities(
            "Matrix", "Sweep", "Setup1 : Sweep1", ["Context:=", "DiffMatrix1"]
        )
    )
    zdiff_exprs = [
        q
        for q in diff_qs
        if q.startswith("Z0(") and ":df," in q and q.endswith(":df)")
    ]
    if zdiff_exprs:
      q2d.post.create_report(
          expressions=zdiff_exprs,
          setup_sweep_name="Setup1 : Sweep1",
          domain="Sweep",
          context="DiffMatrix1",
          plot_name="Zdiff_Report",
      )
      q2d.post.export_report_to_csv(
          project_dir=out_dir, plot_name="Zdiff_Report"
      )

    s4p_dir = os.path.join(out_dir, "s4p_export")
    os.makedirs(s4p_dir, exist_ok=True)
    exp4 = q2d.export_results(
        export_folder=s4p_dir,
        matrix_name="Original",
        matrix_type="S",
        touchstone_format="RealImag",
        touchstone_number_precision=15,
        length="25mm",
        impedance=50.0,
    )
    s4p_file = [f for f in exp4 if f.lower().endswith(".s4p")][0]

    pset = q2d.parametrics.add(
        variable="w_trace",
        start_point="0.12mm",
        end_point="0.15mm",
        step=2,
        variation_type="LinearCount",
        solution="Setup1",
        name="ParamSweepW",
    )
    pset.props["ProdOptiSetupDataV2"]["SaveFields"] = True
    pset.update()
    pset.analyze()
    rep = q2d.post.create_report(
        expressions=[
            "Z0(SigA,SigA)",
            "R(SigA,SigA)",
            "L(SigA,SigA)",
            "C(SigA,SigA)",
        ],
        setup_sweep_name="Setup1 : Sweep1",
        domain="Sweep",
        variations={"w_trace": ["All"], "Freq": ["All"]},
        context="Original",
        plot_name="RLGC_Param_Report",
    )
    csv_file = q2d.post.export_report_to_csv(
        project_dir=out_dir, plot_name=rep.plot_name
    )

    # Single-ended design for multi-length export and Huray/Groisse roughness
    q2d_se = Q2d(
        project=q2d.project_name,
        design="Q2D_SingleRough",
        version=version,
        non_graphical=True,
        new_desktop=False,
        port=q2d.desktop_class.port,
    )
    q2d_se.modeler.model_units = "mm"
    gnd_se = q2d_se.modeler.create_rectangle(
        ["-1.0mm", "-0.018mm", 0],
        ["2.0mm", "0.018mm"],
        name="GND",
        material="cu_sim",
    )
    q2d_se.modeler.create_rectangle(
        ["-1.0mm", "0mm", 0],
        ["2.0mm", "0.1mm"],
        name="Sub",
        material="fr4_ds_native",
    )
    sig_se = q2d_se.modeler.create_rectangle(
        ["-0.09mm", "0.1mm", 0],
        ["0.18mm", "0.018mm"],
        name="Sig",
        material="cu_sim",
    )
    q2d_se.modeler.create_region(
        pad_value=[300, 300, 300, 300], pad_type="Percentage Offset"
    )
    # SolveOnBoundary is required so edge Finite Conductivity roughness applies
    q2d_se.assign_single_conductor(
        assignment=[sig_se],
        name="Sig",
        conductor_type="SignalLine",
        solve_option="SolveOnBoundary",
    )
    q2d_se.assign_single_conductor(
        assignment=[gnd_se],
        name="GND",
        conductor_type="ReferenceGround",
        solve_option="SolveOnBoundary",
    )
    st_se = q2d_se.create_setup(name="Setup1")
    sw_se = st_se.add_sweep(name="Sweep1", sweep_type="Discrete")
    sw_se.props["RangeType"] = "LinearStep"
    sw_se.props["RangeStart"] = "1GHz"
    sw_se.props["RangeEnd"] = "10GHz"
    sw_se.props["RangeStep"] = "1GHz"
    sw_se.props["Type"] = "Discrete"
    sw_se.update()
    q2d_se.analyze_setup("Setup1")

    sd_smooth = q2d_se.post.get_solution_data(
        expressions=["R(Sig,Sig)"],
        setup_sweep_name="Setup1 : Sweep1",
        domain="Sweep",
        context="Original",
    )
    r_smooth_10g = float(_real_vals(sd_smooth, "R(Sig,Sig)")[-1])

    s2p_files = []
    for ell in lengths_mm:
      ldir = os.path.join(out_dir, f"len_{int(ell)}mm")
      os.makedirs(ldir, exist_ok=True)
      ef = q2d_se.export_results(
          export_folder=ldir,
          matrix_name="Original",
          matrix_type="S",
          touchstone_format="RealImag",
          touchstone_number_precision=15,
          length=f"{ell}mm",
          impedance=50.0,
      )
      s2p_files.append([f for f in ef if f.lower().endswith(".s2p")][0])

    q2d_se["$hu_sr"] = "2.9"
    huray_b = q2d_se.assign_huray_finitecond_to_edges(
        assignment=sig_se.edges,
        radius="0.5um",
        ratio="$hu_sr",
        units="um",
        name="HurayEdges",
    )
    q2d_se.odesign.InvalidateSolution("Setup1")
    q2d_se.analyze_setup("Setup1")
    sd_huray = q2d_se.post.get_solution_data(
        expressions=["R(Sig,Sig)"],
        setup_sweep_name="Setup1 : Sweep1",
        domain="Sweep",
        context="Original",
    )
    r_huray_10g = float(_real_vals(sd_huray, "R(Sig,Sig)")[-1])

    p_hu = q2d_se.parametrics.add(
        variable="$hu_sr",
        start_point=0,
        end_point=2.9,
        step=2.9,
        variation_type="LinearStep",
        solution="Setup1",
        name="ParamHuSr",
    )
    p_hu.props["ProdOptiSetupDataV2"]["SaveFields"] = True
    p_hu.update()
    p_hu.analyze()
    q2d_se.post.create_report(
        expressions=["R(Sig,Sig)"],
        setup_sweep_name="Setup1 : Sweep1",
        domain="Sweep",
        variations={"$hu_sr": ["All"], "Freq": ["All"]},
        context="Original",
        plot_name="R_vs_HuSr",
    )
    q2d_se.post.export_report_to_csv(project_dir=out_dir, plot_name="R_vs_HuSr")

    huray_b.delete()
    q2d_se.oboundary.AssignFiniteCond([
        "NAME:GroisseEdges",
        "Edges:=",
        [e.id for e in sig_se.edges],
        "UseCoating:=",
        False,
        "Roughness:=",
        "1um",
    ])
    q2d_se.odesign.InvalidateSolution("Setup1")
    q2d_se.analyze_setup("Setup1")
    sd_groisse = q2d_se.post.get_solution_data(
        expressions=["R(Sig,Sig)"],
        setup_sweep_name="Setup1 : Sweep1",
        domain="Sweep",
        context="Original",
    )
    r_groisse_10g = float(_real_vals(sd_groisse, "R(Sig,Sig)")[-1])

    q2d.save_project()
    arch_file = os.path.join(out_dir, f"{stem}.aedtz")
    q2d.archive_project(
        project_path=arch_file,
        include_external_files=True,
        include_results_file=True,
    )

    return {
        "reduced_matrix": "DiffMatrix1",
        "mstat_file": str(mstat_file),
        "s4p_file": s4p_file,
        "s2p_files": s2p_files,
        "param_csv": str(csv_file),
        "r_smooth_10ghz": r_smooth_10g,
        "r_huray_10ghz": r_huray_10g,
        "r_groisse_10ghz": r_groisse_10g,
        "archive_file": arch_file,
    }
  finally:
    q2d.release_desktop(close_projects=True, close_desktop=True)


def main():
  with open(sys.argv[1], "r", encoding="utf-8") as f:
    cfg = json.load(f)
  res = run_q2d_workflow(cfg)
  print(json.dumps(res, indent=2, default=str))


if __name__ == "__main__":
  main()
