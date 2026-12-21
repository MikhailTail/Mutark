"""Build and post-process a multi-design Q3D DC project from one drawing module.

Status: verified in the via barrel DCR benchmark (q3d_via_barrel.py, three
terminal-plane variants, AEDT 2026 R1, PyAEDT 1.5). This is the reusable part
of that run script; the drawing module, project path, work folder, archive
name, and AEDT version became arguments after the run.

Usage (on Windows or a local AEDT workstation):
  python q3d_multi_variant_dc_driver.py build WORK_DIR PROJECT.aedt \
      --struct 02_geometry/q3d_via_barrel.py \
      --variants midplane:D1_midplane pad_surface:D2_pad_surface \
                 barrel_only:D3_barrel_only
  ansysedt.exe -ng -batchsolve -machinelist list=localhost:1:4 PROJECT.aedt
      (check the batch log for "Normal completion" for every design)
  python q3d_multi_variant_dc_driver.py post WORK_DIR PROJECT.aedt \
      --struct ... --variants ... --archive <study>_q3d.aedtz

The struct module must provide load_spec(), draw(app, material, variant,
spec=...) -> (body, z_src, z_snk, readback), assign_axial_terminals(app, body,
z_src, z_snk) and as_drawn(readback, body, z_src, z_snk, variant, spec=...).

Settings that mattered in the via barrel DCR benchmark:
  * true-surface cylinders (num_sides=0) plus a manual surface approximation
    with normal deviation 2 deg; faceting otherwise biases thin-annulus R high
    and adaptive passes do not remove it;
  * user-defined conductor from the spec (sigma, mu_r = 1), never library copper;
  * DC RL only (capacitance and AC RL off), adaptive to 0.1 %, min 3 passes,
    min 2 converged, refine 30 %;
  * results in category "DCR Matrix"; export_convergence writes <name>DC.prop,
    not the file name passed in;
  * report numbers come from the export_matrix_data CSV written per design
    (<design>_dcr_matrix.csv); the solution-data value printed here is a quick
    look only.
"""

import argparse
import importlib.util
import json
import pathlib
import re
import time
import traceback

from ansys.aedt.core import Q3d

REF = pathlib.Path(__file__).resolve().parents[1]
NORMAL_DEV = "2deg"
DC = dict(MaxPass=20, MinPass=3, MinConvPass=2, PerError=0.1, PerRefine=30)


def _load(path):
  p = pathlib.Path(path)
  p = p if p.is_absolute() else REF / p
  spec = importlib.util.spec_from_file_location(p.stem, p)
  mod = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(mod)
  return mod


def _open(proj, design, version):
  return Q3d(
      project=str(proj),
      design=design,
      version=version,
      non_graphical=True,
      new_desktop=True,
      close_on_exit=True,
      remove_lock=True,
  )


def build(a, s, designs, work, proj):
  """Draws one design per variant, assigns mesh and DC setup, saves."""
  spec = s.load_spec()
  mat, sigma = spec["material"]["conductor"], spec["material"]["sigma_S_per_m"]
  proj.parent.mkdir(parents=True, exist_ok=True)
  for p in proj.parent.glob(proj.stem + ".aedt*"):
    if p.is_file():
      p.unlink()
  app = _open(proj, designs[0][1], a.version)
  try:
    for i, (variant, dname) in enumerate(designs):
      if i:
        app.insert_design(dname)
      app.modeler.model_units = "mm"
      if not app.materials.exists_material(mat):
        m = app.materials.add_material(mat)
        m.conductivity = sigma
        m.permeability = 1.0
      body, zs, zk, rb = s.draw(app, mat, variant, spec=spec)
      s.assign_axial_terminals(app, body, zs, zk)
      app.mesh.assign_surface_mesh_manual(
          [body.name], normal_dev=NORMAL_DEV, name="SurfApprox"
      )
      st = app.create_setup("DCSetup")
      st.capacitance_enabled = False
      st.ac_rl_enabled = False
      st.dc_enabled = True
      st.props["DC"]["Cond"].update(DC)
      st.update()
      rec = s.as_drawn(rb, body, zs, zk, variant, spec=spec)
      rec["design"] = dname
      (work / f"as_drawn_{variant}.json").write_text(json.dumps(rec, indent=2))
      print("built", dname, rec, flush=True)
    app.save_project()
  finally:
    app.release_desktop(close_projects=True, close_desktop=True)


def profile_info(proj, design):
  """Mesh size, adaptive passes, and elapsed time from the solve profile."""
  info = {}
  res = proj.parent / f"{proj.stem}.aedtresults" / f"{design}.results"
  for prof in res.glob("*.profile"):
    txt = prof.read_text(errors="ignore")
    tets = [int(x) for x in re.findall(r"Total tetrahedra\\', (\d+)", txt)]
    tets = tets or [int(x) for x in re.findall(r"Tetrahedra\\', (\d+)", txt)]
    passes = re.findall(r"Name='Pass (\d+)'", txt)
    el = re.findall(r"Elapsed Time', '([0-9:]+)'", txt)
    if tets:
      info["tetrahedra_all"] = tets
      info["tetrahedra_last"] = tets[-1]
    if passes:
      info["adaptive_passes"] = int(passes[-1])
    if el:
      info["profile_elapsed"] = el[-1]
  return info


def post(a, designs, work, proj):
  """Reads R, convergence, and mesh stats per design; archives the project."""
  res = {"designs": {}, "dc_setup": DC, "surface_normal_dev": NORMAL_DEV}
  app = _open(proj, designs[0][1], a.version)
  try:
    res["aedt_version"] = str(getattr(app, "aedt_version_id", ""))
    for variant, dname in designs:
      d = {"variant": variant}
      try:
        app.set_active_design(dname)
        sol = "DCSetup : LastAdaptive"
        q = app.post.available_report_quantities(
            context="Original", solution=sol, quantities_category="DCR Matrix"
        )
        if not q:
          raise RuntimeError(f"no DCR Matrix quantities for {dname}: unsolved?")
        d["quantities"] = q
        sd = app.post.get_solution_data(
            expressions=q[:1], setup_sweep_name=sol, context="Original"
        )
        _, yv = sd.get_expression_data(q[0], formula="real")
        d["R_ohm_screen"] = float(yv[0])  # quick look only; never report this
        # Native export for downstream reporting (keep CSV schema unchanged).
        mx = work / f"{dname}_dcr_matrix.csv"
        app.export_matrix_data(
            str(mx),
            problem_type="DC RL",
            setup="DCSetup",
            sweep="LastAdaptive",
            r_unit="ohm",
        )
        d["dcr_matrix_export"] = str(mx)
        app.export_convergence(
            "DCSetup", output_file=str(work / f"{dname}_convergence.prop")
        )
        # AEDT writes <name>DC.prop rather than the name passed in.
        props = sorted(work.glob(f"{dname}_convergence*.prop"))
        if props:
          d["convergence_text"] = props[-1].read_text(errors="ignore")[-3000:]
      except Exception:  # pylint: disable=broad-except
        d["error"] = traceback.format_exc()
      d.update(profile_info(proj, dname))
      res["designs"][dname] = d
      print(dname, {k: v for k, v in d.items() if k != "convergence_text"})
    app.set_active_design(designs[0][1])
    if a.archive:
      res["archive_ok"] = bool(
          app.archive_project(
              project_path=str(work / a.archive),
              include_external_files=True,
              include_results_file=True,
          )
      )
  finally:
    (work / "q3d_results.json").write_text(
        json.dumps(res, indent=2, default=str)
    )
    app.release_desktop(close_projects=True, close_desktop=True)


def main():
  ap = argparse.ArgumentParser()
  ap.add_argument("step", choices=("build", "post"))
  ap.add_argument("work_dir")
  ap.add_argument("project")
  ap.add_argument(
      "--struct",
      required=True,
      help="drawing module path (absolute or relative to scripts/)",
  )
  ap.add_argument(
      "--variants", nargs="+", required=True, help="variant:design_name ..."
  )
  ap.add_argument("--archive", default=None, help="<study>_q3d.aedtz")
  ap.add_argument("--version", default="2026.1")
  a = ap.parse_args()
  work, proj = pathlib.Path(a.work_dir), pathlib.Path(a.project)
  work.mkdir(parents=True, exist_ok=True)
  designs = [tuple(v.split(":", 1)) for v in a.variants]
  t0 = time.time()
  if a.step == "build":
    build(a, _load(a.struct), designs, work, proj)
  else:
    post(a, designs, work, proj)
  print(f"{a.step} done in {time.time() - t0:.0f}s", flush=True)


if __name__ == "__main__":
  main()
