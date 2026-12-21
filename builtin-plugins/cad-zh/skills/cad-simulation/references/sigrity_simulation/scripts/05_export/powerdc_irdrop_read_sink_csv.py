"""Read sink-pin results of a PowerDC IR-DROP workflow run (VRM + sink).

IR-drop method, not for DCR. For DC resistance use the Resistance Measurement
workflow (scripts/04_solve/powerdc_rm_accuracy_irdrop_batch.tcl, section 1)
and read SimulationResult.xml ResistValue. With a 1 V VRM and a 1 A
sink this script's "R" is a voltage drop divided by the assumed current; it
equalled the RM result on a single lumped via (via barrel DCR benchmark:
1.27283 vs 1.272833 mOhm) but not in general (planes, multi-pin components, L2M
/ M2M).

Status: verified as IR-drop parsing in the straight trace DCR benchmark
(49.923 mOhm from Sink.csv) and the via barrel DCR benchmark (1.27283 mOhm
from SinkPin.csv; Sink.csv 1.2730 mOhm) on the Windows
execution host (Cadence Sigrity PowerDC).

Primary value: CSVFolder/SinkPin.csv, R = VoltageDrop(V) / PinCurrent(A) of
the sink pin on the power net (the tool's own per-pin result, more significant
digits). Cross-check: CSVFolder/Sink.csv, R = (V_source -
PositivePinAverageVoltage(V)) / I_sink; its voltage has only 6 significant
digits (1e-6 V on 1 V is 1e-3 mOhm at 1 A), so expect agreement only to that
resolution. Also check <case>PowerDCOptions.xml for MaxMeshEdgeLength_m and
Temperature before trusting the number. Judge success by the presence of the
CSV files; the solver exit code is not reliable.

Usage: python powerdc_irdrop_read_sink_csv.py CASE_DIR [PIN]
"""

import csv
import pathlib
import sys


def _rows(path):
  with open(path, newline="") as fh:
    rows = [[c.strip() for c in r] for r in csv.reader(fh) if r]
  return rows[0], rows[1:]


def _find(case_dir, name):
  hits = sorted(pathlib.Path(case_dir).rglob(f"CSVFolder/{name}"))
  return hits[0] if hits else None


def sinkpin_ohm(path, pin=None):
  """VoltageDrop / PinCurrent of `pin`, else of the first pin with I > 0."""
  hdr, rows = _rows(path)
  ipin, ivd, ii = (
      hdr.index(k) for k in ("Pin", "VoltageDrop(V)", "PinCurrent(A)")
  )
  for r in rows:
    if len(r) <= max(ipin, ivd, ii):
      continue
    if (pin and r[ipin] == pin) or (not pin and float(r[ii]) > 0):
      return float(r[ivd]) / float(r[ii]), r[ipin]
  raise RuntimeError(f"{path}: no sink pin {pin or 'with PinCurrent > 0'}")


def sink_ohm(path, source_v=1.0, sink_a=1.0):
  hdr, rows = _rows(path)
  v = float(rows[0][hdr.index("PositivePinAverageVoltage(V)")])
  return (source_v - v) / sink_a


def read_power_leg_ohm(case_dir, pin=None, source_v=1.0, sink_a=1.0):
  """Returns {"ohm", "source", "pin", "cross_check_ohm", "cross_check_ok"}."""
  sp, sk = _find(case_dir, "SinkPin.csv"), _find(case_dir, "Sink.csv")
  if not sp and not sk:
    raise RuntimeError(
        f"no SinkPin.csv or Sink.csv under {case_dir}; read the per-run log"
    )
  out = {"cross_check_ohm": None, "cross_check_ok": None, "pin": None}
  if sk:
    out["cross_check_ohm"] = sink_ohm(sk, source_v, sink_a)
  if sp:
    out["ohm"], out["pin"] = sinkpin_ohm(sp, pin)
    out["source"] = str(sp)
    if sk:  # Sink.csv voltage resolution is 1e-6 V
      tol = 1.5e-6 / sink_a
      out["cross_check_ok"] = abs(out["cross_check_ohm"] - out["ohm"]) <= tol
  else:  # older runs without SinkPin.csv
    out["ohm"], out["source"] = out.pop("cross_check_ohm"), str(sk)
    out["cross_check_ohm"] = None
  return out


if __name__ == "__main__":
  res = read_power_leg_ohm(
      sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None
  )
  print(
      f"R_power_leg = {res['ohm'] * 1e3:.5f} mOhm ({res['source']}, pin"
      f" {res['pin']})"
  )
  if res["cross_check_ohm"] is not None:
    print(
        f"Sink.csv cross-check = {res['cross_check_ohm'] * 1e3:.5f} mOhm, "
        f"within resolution: {res['cross_check_ok']}"
    )
  if res["cross_check_ok"] is False:
    sys.exit(3)
