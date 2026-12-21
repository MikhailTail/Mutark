# Verified: Clarity 3D Workbench outputs, L2 API verification
# 2026-10-21.
"""Read back a Clarity 3D Workbench project and its solver files.

  python clarity3d_readback.py <project.3dem>

Prints: SolverOptions / GeometryOptions / FrequencyBand / CreateBoundingBox
offsets / lumped-port impedances from Project.xml (inside the .3dem zip);
BOUNDARY_TYPE, BOUNDARY_TYPE_SIDE, METAL_TYPE, AIR_BOX, MESH_ERROR_EPS from
<proj>.control (written at solve time); the Delta S column of
<proj>_table_summary.log and an independent check |S(k)-S(k-1)| from
<proj>_clarity_sim/<proj>_Iter_<k>.S<N>P at the adaptive frequency (pass 2
matched to 5 digits; later passes printed 0.9 x that value); the solved AFS
sample frequencies.
Enums (from <proj>.control comments): BOUNDARY_TYPE 0 PEC, 1 PMC, 2 ABC
(default), 3 PML; METAL_TYPE 0 PEC, 1 metal inside, 2 skin impedance,
3 auto fitting, 4 DC thickness.
"""

import glob
import os
import re
import sys
import xml.etree.ElementTree as ET
import zipfile

proj = sys.argv[1]
d, stem = (
    os.path.dirname(os.path.abspath(proj)),
    os.path.splitext(os.path.basename(proj))[0],
)
root = ET.fromstring(zipfile.ZipFile(proj).read("Project.xml"))
for e in root.iter():
  if e.tag in ("SolverOptions", "GeometryOptions", "FrequencyBand"):
    print(
        e.tag,
        {
            k: v
            for k, v in e.attrib.items()
            if k in (
                "MetalType",
                "MeshTargetDeltaS",
                "MaxMeshIteration",
                "WaveportOnly",
                "TargetRelativeErrorForWaveport",
                "MaxMeshIterationForWaveport",
                "ExteriorBoundaryCondition",
                "DXPlus",
                "DZPlus",
                "FreqMin",
                "FreqMax",
                "SweepType",
                "StepSize",
                "PointsDecade",
            )
        },
    )
  if e.get("Name") == "CreateBoundingBox":
    print(
        "bbox offsets", {c.tag: c.get("Value") for c in e if "Offset" in c.tag}
    )
print(
    "lumped port impedances", [e.get("Value") for e in root.iter("Impedance")]
)
ctl = os.path.join(d, stem + ".control")
if os.path.exists(ctl):
  with open(ctl, errors="replace", encoding="utf-8") as f:
    for line in f:
      if line.split("\t")[0].strip() in (
          "BOUNDARY_TYPE",
          "BOUNDARY_TYPE_SIDE",
          "METAL_TYPE",
          "AIR_BOX",
          "MESH_ERROR_EPS",
          "SWEEP_TYPE",
          "AFS_CONVERGENCE",
      ):
        print("control:", line.split("//")[0].strip())
ts = os.path.join(d, stem + "_table_summary.log")
if os.path.exists(ts):
  with open(ts, errors="replace", encoding="utf-8") as f:
    txt = f.read()
  ds = re.findall(r"^\|\s+(\d+)\s+\|.*?\|\s+([0-9.]+e[+-]\d+)\s+\|", txt, re.M)
  print("table_summary Delta S per pass:", ds)
  for k in ("Wall time of adaptive mesh", "Wall time of frequency sweep"):
    m = re.search(k + r".*", txt)
    print(m.group(0) if m else k + ": n/a")


def first_row(p):
  with open(p, errors="replace", encoding="utf-8") as f:
    for line in f:
      s = line.split()
      if s and s[0][0] not in "!#":
        v = [float(x) for x in s[1:]]
        return [complex(v[i], v[i + 1]) for i in range(0, len(v), 2)]
  return []


it = sorted(
    glob.glob(os.path.join(d, stem + "_clarity_sim", stem + "_Iter_*.S*P")),
    key=lambda p: int(re.search(r"_Iter_(\d+)", p).group(1)),
)
rows = [first_row(p) for p in it]
for k in range(1, len(rows)):
  print(
      "pass",
      k + 1,
      "max|dS| =",
      "%.5e" % max(abs(a - b) for a, b in zip(rows[k], rows[k - 1])),
  )
samp = glob.glob(
    os.path.join(d, stem + "_clarity_sim", stem + "_AFS_SampTmp_Sorted.S*P")
)
if samp:
  with open(samp[0], encoding="utf-8") as f:
    print(
        "solved AFS samples (Hz):",
        [l.split()[0] for l in f if l.strip() and l.split()[0][0] not in "!#"],
    )
print(
    "FIT files:",
    [
        os.path.basename(p)
        for p in glob.glob(os.path.join(d, stem + "_FIT.S*P"))
    ],
)
