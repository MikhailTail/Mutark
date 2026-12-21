"""Edge-coupled stripline for Keysight ADS (SSUB + SCLIN 4-port S-parameters).

Status: verified in the stripline differential Zdiff benchmark (Keysight ADS
2027 hpeesofsim: Zdiff = 101.34 ohm).
Reads stripline_diff.json from the em-tool-router cross-tool geometry spec
(override the folder with CROSS_TOOL_SPEC_DIR); no dimension is typed here.
Run with the ADS 2027 bundled Python on the Windows execution host:
  "<ADS>/tools/python/python.exe" ads_stripline_diff_sclin.py SPEC.json OUT_DIR
  [STEM]
Writes:
  OUT_DIR/<STEM>.as_drawn.json
  OUT_DIR/<STEM>_ads.ds (native dataset)
  OUT_DIR/<STEM>_ads_netlist.log
  OUT_DIR/<STEM>_ads_sparams.csv
  OUT_DIR/ads_status.json
Port map: P1 = line1 left (pin1), P2 = line2 left (pin4), P3 = line1 right
(pin2), P4 = line2 right (pin3); 50 ohm each.
The sparams.csv name column (S[i,j]) contains a comma and is written unquoted;
parse it with a regex (Section 6 of
references/ads_netlist_dataset_and_channel_sim.md).
"""

import json
import os
import pathlib
import sys
import traceback

SPEC_DIR = pathlib.Path(
    os.environ.get("CROSS_TOOL_SPEC_DIR")
    or pathlib.Path(__file__).resolve().parents[3]
    / "em_tool_router"
    / "scripts"
    / "02_geometry"
    / "cross_tool_geometry_spec"
)
SPEC = SPEC_DIR / "stripline_diff.json"


def design_variables(spec, length_mm=10.0):
  """Returns canonical ADS netlist variables for the edge-coupled stripline."""
  p = spec["params"]
  return {
      "w_trace": f"{p['trace_width']} mm",
      "s_pair": f"{p['trace_spacing']} mm",
      "t_cu": f"{p['trace_thickness']} mm",
      "h_below": f"{p['h_below']} mm",
      "h_above": f"{p['h_above']} mm",
      "b_sub": "h_below + t_cu + h_above",
      "l_trace": f"{length_mm} mm",
      "er_sub": str(p["er"]),
      "tand_sub": str(p["tan_delta"]),
      "sigma_cu": str(spec["material"]["sigma_S_per_m"]),
  }


def run_ads(spec_path, out_dir, stem="stripline_diff"):
  from keysight.edatoolbox import ads, dataset  # pylint: disable=g-import-not-at-top,import-error

  spec = json.loads(pathlib.Path(spec_path).read_text())
  os.makedirs(out_dir, exist_ok=True)
  p = spec["params"]
  length_mm = 10.0
  dvars = design_variables(spec, length_mm)
  asd = {
      "tool": "ads",
      "struct": spec["name"],
      "design_variables": dvars,
      "trace_width_mm": p["trace_width"],
      "trace_spacing_mm": p["trace_spacing"],
      "trace_thickness_mm": p["trace_thickness"],
      "b_dielectric_mm": p["b_dielectric"],
      "er": p["er"],
  }
  pathlib.Path(out_dir, f"{stem}.as_drawn.json").write_text(
      json.dumps(asd, indent=2)
  )
  st = {"length_mm": length_mm, "design_variables": dvars}
  var_block = "\n".join(f"{k}={v}" for k, v in dvars.items())
  net = (
      "Options ResourceUsage=yes UseNutmegFormat=no EnableOptim=no"
      f' TopDesignName="{stem}" DcopOutputNodeVoltages=yes\n'
      f"{var_block}\n"
      "model SSub1 SSUB Er=er_sub B=b_sub T=t_cu Cond=sigma_cu"
      " TanD=tand_sub Mur=1 Rough=0 mm\n"
      'SCLIN:CL1 n1 n2 n3 n4 Subst="SSub1" W=w_trace S=s_pair L=l_trace\n'
      "Port:Term1 n1 0 Num=1 Z=50 Ohm Noise=yes\n"
      "Port:Term2 n4 0 Num=2 Z=50 Ohm Noise=yes\n"
      "Port:Term3 n2 0 Num=3 Z=50 Ohm Noise=yes\n"
      "Port:Term4 n3 0 Num=4 Z=50 Ohm Noise=yes\n"
      "SweepPlan:SP1_stim Start=0.01 GHz Stop=10 GHz Step=0.01 GHz\n"
      "SweepPlan:SP1_1GHz Pt=1 GHz\n"
      'S_Param:SP1 CalcS=yes CalcY=no CalcZ=no SweepVar="freq"'
      ' SweepPlan="SP1_1GHz" OutputPlan="SP1_Output"\n'
      'OutputPlan:SP1_Output Type="Output" UseNodeNestLevel=yes'
      " NodeNestLevel=2 UseEquationNestLevel=yes EquationNestLevel=2\n"
  )
  pathlib.Path(out_dir, f"{stem}_ads_netlist.log").write_text(net)
  try:
    sim = ads.CircuitSimulator()
    sim.output_dataset = f"{stem}_ads"
    r = sim.run_netlist(net, output_dir=out_dir)
    st["run"] = str(r)
    ds_files = [f for f in os.listdir(out_dir) if f.endswith(".ds")]
    st["ds_files"] = ds_files
    ds = dataset.Dataset(os.path.join(out_dir, ds_files[0]))
    df = ds.dataframes["SP1.SP"]
    freq = float(df.index[0])
    rows = ["name,freq_Hz,real,imag"]
    for a in range(1, 5):
      for b in range(1, 5):
        v0 = complex(df[f"S[{a},{b}]"].iloc[0])
        rows.append(f"S[{a},{b}],{freq!r},{v0.real!r},{v0.imag!r}")
    pathlib.Path(out_dir, f"{stem}_ads_sparams.csv").write_text(
        "\n".join(rows) + "\n"
    )
    st["ok"] = True
  except Exception:  # pylint: disable=broad-except
    st["error"] = traceback.format_exc()
  pathlib.Path(out_dir, "ads_status.json").write_text(
      json.dumps(st, indent=2, default=str)
  )
  return st


if __name__ == "__main__":
  spec_arg = sys.argv[1] if len(sys.argv) > 1 else str(SPEC)
  out_arg = sys.argv[2] if len(sys.argv) > 2 else "."
  stem_arg = sys.argv[3] if len(sys.argv) > 3 else "stripline_diff"
  print(json.dumps(run_ads(spec_arg, out_arg, stem_arg), indent=1, default=str))
