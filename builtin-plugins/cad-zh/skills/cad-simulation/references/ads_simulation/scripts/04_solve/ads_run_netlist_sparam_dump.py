# Verified: Keysight ADS 2027 hpeesofsim (bundled Python, keysight.edatoolbox), Windows execution
# host, mismatched-load reflection benchmark, 2026-10-18 (3-port S-parameter, 1000 points, 25 s).
"""Run an ADS netlist with hpeesofsim and dump the S-parameter dataset block to CSV.

Run with the ADS bundled Python (install root from HPEESOF_DIR):
  <HPEESOF_DIR>/tools/python/python.exe ads_run_netlist_sparam_dump.py <out_dir>
  [stem]

The example NETLIST is N terminated ideal lines (TLIN + load R, one Term per
line).
Netlist variables may be expressions: e_line=360*f0_line*td_line evaluates
correctly.
Edit NETLIST and LOADS for another circuit.

Writes ONLY into <out_dir>:
  <stem>.ds                  hpeesofsim native dataset (deterministic: a rerun
  is byte-identical)
  <stem>_netlist.ckt         netlist text passed to run_netlist
  <stem>_SP1_dataset.csv     SP1.SP block read with ADS's own dataset reader;
  column names
                             have no commas (S11_re/_im/_mag/_dB, ...,
                             max_offdiag_mag) and
                             values keep full repr precision
For a GUI review workspace and Data Display, use
../02_geometry/ads_review_workspace_and_dds.py.
"""

import csv
import math
import os
import sys

HPEESOF_DIR = os.environ["HPEESOF_DIR"]
os.environ["HPEESOF_DIR"] = HPEESOF_DIR

from keysight.edatoolbox import ads, dataset  # pylint: disable=g-import-not-at-top

OUT = sys.argv[1]
STEM = sys.argv[2] if len(sys.argv) > 2 else "mismatched_reflection"
os.makedirs(OUT, exist_ok=True)

LOADS = (
    ("25", "r_load_25", 1),
    ("75", "r_load_75", 2),
    ("100", "r_load_100", 3),
)
PORTS = tuple(n for *_, n in LOADS)

NETLIST = """Options ResourceUsage=yes UseNutmegFormat=no EnableOptim=no TopDesignName="ads_top"
z0_line=50 Ohm
td_line=100 ps
f0_line=1 GHz
e_line=360*f0_line*td_line
z0_port=50 Ohm
r_load_25=25 Ohm
r_load_75=75 Ohm
r_load_100=100 Ohm
Port:Term1 p25 0 Num=1 Z=z0_port Noise=no
TLIN:TL25 p25 l25 Z=z0_line E=e_line F=f0_line
R:R25 l25 0 R=r_load_25
Port:Term2 p75 0 Num=2 Z=z0_port Noise=no
TLIN:TL75 p75 l75 Z=z0_line E=e_line F=f0_line
R:R75 l75 0 R=r_load_75
Port:Term3 p100 0 Num=3 Z=z0_port Noise=no
TLIN:TL100 p100 l100 Z=z0_line E=e_line F=f0_line
R:R100 l100 0 R=r_load_100
SweepPlan:SP1_plan Start=0.01 GHz Stop=10 GHz Step=0.01 GHz
S_Param:SP1 CalcS=yes CalcY=no CalcZ=no SweepVar="freq" SweepPlan="SP1_plan" OutputPlan="SP1_Output"
OutputPlan:SP1_Output Type="Output" UseNodeNestLevel=yes NodeNestLevel=2 UseEquationNestLevel=yes EquationNestLevel=2
"""


def main():
  with open(os.path.join(OUT, STEM + "_netlist.ckt"), "w") as f:
    f.write(NETLIST)
  sim = ads.CircuitSimulator()
  sim.output_dataset = STEM
  sim.run_netlist(NETLIST, output_dir=OUT)
  ds_path = os.path.join(OUT, STEM + ".ds")
  df = dataset.Dataset(ds_path).to_dataframe("SP1.SP")

  # Dataset dump: full-precision repr of the complex S-parameters, plus mag/dB
  # of the three reflections and the largest off-diagonal magnitude.
  hdr = ["freq_Hz"]
  for z, _, n in LOADS:
    hdr += [f"S{n}{n}_re", f"S{n}{n}_im", f"S{n}{n}_mag", f"S{n}{n}_dB"]
  hdr.append("max_offdiag_mag")
  rows = []
  for idx, row in df.iterrows():
    freq = float(idx[0]) if isinstance(idx, (list, tuple)) else float(idx)
    rec = [repr(freq)]
    for z, _, n in LOADS:
      s = complex(row[f"S[{n},{n}]"])
      rec += [
          repr(s.real),
          repr(s.imag),
          repr(abs(s)),
          repr(20.0 * math.log10(abs(s))),
      ]
    off = max(
        abs(complex(row[f"S[{i},{j}]"])) for i in PORTS for j in PORTS if i != j
    )
    rec.append(repr(off))
    rows.append(rec)
  with open(os.path.join(OUT, STEM + "_SP1_dataset.csv"), "w", newline="") as f:
    w = csv.writer(f, lineterminator="\n")
    w.writerow(hdr)
    w.writerows(rows)
  print("ADS rows", len(rows))
  print("DONE")


if __name__ == "__main__":
  main()
