# Verified: Ansys Electronics Desktop 2026 R1 HFSS 3D (Terminal, Modal, Eigenmode), PyAEDT 1.7.0, Windows,
# L2 API verification 2026-10-21.
"""Post-process a solved HFSS project: Touchstone (MA default / RI native), Gamma+impedance comments, convergence,

profile, mesh statistics, TDR report CSV, polyline/point field reports, Far
Fields + Antenna Parameters CSV, and archive.

usage: python hfss_post_exports.py <cfg.json>
cfg:
  {"project": "<dir>/<name>.aedt", "out_dir": "<export dir>", "version":
  "2026.1",
   "jobs": [{"design": "D1", "setup": "S1", "sweep": "IS", "stem": "D1_IS",
             "renormalize": false, "impedance": 50, "gamma_comments": true,
             "ri": false,
             "report": ["dB(St(P2_T1,P2_T1))"]}],
   "archive": "<dir>/<name>.aedtz"}            # optional

Verified behaviour (AEDT 2026 R1, PyAEDT 1.7.0):
  * ALWAYS normalize output paths with os.path.normpath(out_dir) on Windows:
  mixing forward slashes ("<root>/dir") with
    os.path.join ("<root>/dir\\file") causes ExportProfile and ExportNetworkData
    (export_touchstone) to raise GrpcApiError.
  * export_touchstone(setup, sweep, output_file, renormalization, impedance,
  gamma_impedance_comments) has NO
    format argument: PyAEDT hard-codes ComplexFormat 0 (MA) and DigitsPrecision
    15 -> "# GHz S MA R 50.000000",
    15 significant digits. The header comments contain the ABSOLUTE project path
    ("!  File: ...") -> strip it
    before publishing. gamma_impedance_comments=True adds after every data row:
      "! Gamma <alpha1 Np/m> <beta1 rad/m> <alpha2> <beta2> ..." and "! Port
      Impedance <Re1> <Im1> ...".
  * RI (or dB) Touchstone requires the native call:
      oSolution.ExportNetworkData(nominal_variation, ["setup:sweep"], 3, file,
      ["All"], renorm, z, "S", -1,
                                  complex_format(0 MA, 1 RI, 2 dB), 15, False,
                                  gamma_comments, False)
    with the NOMINAL variation string (verified on DCX: "# GHz S RI R 50.000000"
    with 0 GHz row).
  * export_convergence / export_profile / export_mesh_stats write exactly
  output_file for HFSS (".conv" lists the
    pass table with Target/Current delta S and consecutive passes; ".prof" lists
    lambda refine, adaptive passes
    with their frequency, sweep basis elements and times; ".mstat" lists tets
    per object).
  * Native TDR report:
      rep = app.post.create_report(expressions=["TDRZt(P1_T1)"],
      setup_sweep_name="S : TDRSW", domain="Time",
                                   primary_sweep_variable="Time",
                                   report_category="Terminal Solution Data",
                                   plot_name="TDR")
    Adjust rise time / step / max time / windowing via
    oreportsetup.ChangeProperty on ["NAME:TimeWindowing", ...].
  * Far Fields & Antenna Parameters:
      app.insert_infinite_sphere(name="FF", x_start=-180, x_stop=180, x_step=10,
      y_start=0, y_stop=360, y_step=10)
      app.post.create_report(expressions=["DirTotal"], setup_sweep_name="S :
      LastAdaptive",
                             variations={"Freq": ["10GHz"], "Phi": ["0deg"],
                             "Theta": ["All"]},
                             primary_sweep_variable="Theta",
                             report_category="Far Fields", context="FF",
                             plot_name="DirTotal")
      app.post.create_report(expressions=["PeakDirectivity",
      "RadiationEfficiency", "AcceptedPower", "RadiatedPower"],
                             setup_sweep_name="S : SPR", variations={"Freq":
                             ["All"]}, primary_sweep_variable="Freq",
                             report_category="Antenna Parameters", context="FF",
                             plot_name="AntParams")
  * Polyline / Point Fields & Field File Export:
      app.post.create_report(expressions=["Mag_E"], setup_sweep_name="S : SPF",
                             variations={"Freq": ["5GHz"], "Phase": ["0deg"]},
                             primary_sweep_variable="Distance",
                             report_category="Fields", context="CUT",
                             plot_name="E_line")
      app.post.export_field_file(quantity="Mag_E", solution="S : SPF",
      variations={"Freq": "5GHz", "Phase": "0deg"},
                                 output_file=..., sample_points=[[x, y, z],
                                 ...])
  * archive_project(project_path, include_external_files=True,
  include_results_file=True) after save_project():
    the .aedtz contains $PROJECTDIR/<name>.aedt and $RESULTSDIR/... solution
    files.
"""

import json
import os
import sys

from ansys.aedt.core import Desktop, Hfss

CFG = json.load(open(sys.argv[1]))
OUT = os.path.normpath(CFG["out_dir"])
os.makedirs(OUT, exist_ok=True)
VER = CFG.get("version", "2026.1")


def touchstone_ri(
    app, setup, sweep, path, renorm=False, z=50, gamma=False, fmt=1
):
  path = os.path.normpath(path)
  nominal = " ".join(
      f"{k}='{v}'"
      for k, v in app.available_variations.nominal_variation(
          dependent_params=False
      ).items()
  )
  app.osolution.ExportNetworkData(
      nominal,
      [f"{setup}:{sweep}"],
      3,
      path,
      ["All"],
      renorm,
      z,
      "S",
      -1,
      fmt,
      15,
      False,
      gamma,
      False,
  )
  return path


def create_tdr_report_csv(
    app,
    setup_sweep,
    port_term,
    out_dir,
    rise_ps=40.0,
    step_ps=3.333333,
    max_ps=400.0,
    plot_name="TDR",
):
  out_dir = os.path.normpath(out_dir)
  rep = app.post.create_report(
      expressions=[f"TDRZt({port_term})"],
      setup_sweep_name=setup_sweep,
      domain="Time",
      primary_sweep_variable="Time",
      report_category="Terminal Solution Data",
      plot_name=plot_name,
  )
  app.post.oreportsetup.ChangeProperty([
      "NAME:AllTabs",
      [
          "NAME:TimeWindowing",
          ["NAME:PropServers", f"{plot_name}:TimeWindowing"],
          [
              "NAME:ChangedProps",
              ["NAME:Step/Impulse Rise Time", "Value:=", f"{rise_ps}ps"],
              ["NAME:Step Time", "Value:=", f"{step_ps}ps"],
              ["NAME:Maximum Time", "Value:=", f"{max_ps}ps"],
          ],
      ],
  ])
  return app.post.export_report_to_csv(out_dir, rep.plot_name)


def main():
  summary = {}
  desk = Desktop(
      version=VER, non_graphical=True, new_desktop=True, close_on_exit=True
  )
  try:
    app = None
    for job in CFG["jobs"]:
      app = Hfss(
          project=os.path.normpath(CFG["project"]),
          design=job["design"],
          version=VER,
          non_graphical=True,
          new_desktop=False,
          port=desk.port,
      )
      st = job["stem"]
      res = {"solved": {s.name: s.is_solved for s in app.setups}}
      ts = os.path.join(OUT, f"{st}.s{len(app.excitation_names)}p")
      if job.get("ri"):
        res["touchstone"] = touchstone_ri(
            app,
            job["setup"],
            job["sweep"],
            ts,
            job.get("renormalize", False),
            job.get("impedance", 50),
            job.get("gamma_comments", False),
        )
      else:
        res["touchstone"] = app.export_touchstone(
            setup=job["setup"],
            sweep=job["sweep"],
            output_file=ts,
            renormalization=job.get("renormalize", False),
            impedance=job.get("impedance", 50),
            gamma_impedance_comments=job.get("gamma_comments", False),
        )
      res["conv"] = app.export_convergence(
          job["setup"], output_file=os.path.join(OUT, f"{st}.conv")
      )
      res["prof"] = app.export_profile(
          job["setup"], output_file=os.path.join(OUT, f"{st}.prof")
      )
      res["mstat"] = app.export_mesh_stats(
          job["setup"], output_file=os.path.join(OUT, f"{st}.mstat")
      )
      if job.get("report"):
        rep = app.post.create_report(
            expressions=job["report"],
            setup_sweep_name=f"{job['setup']} : {job['sweep']}",
            primary_sweep_variable="Freq",
            plot_name=f"{st}_report",
        )
        res["csv"] = app.post.export_report_to_csv(OUT, rep.plot_name)
      summary[st] = res
    if CFG.get("archive") and app is not None:
      app.save_project()
      summary["archive"] = app.archive_project(
          project_path=os.path.normpath(CFG["archive"]),
          include_external_files=True,
          include_results_file=True,
      )
  finally:
    desk.release_desktop(close_projects=True, close_on_exit=True)
  print(json.dumps(summary, indent=1, default=str))


if __name__ == "__main__":
  main()
