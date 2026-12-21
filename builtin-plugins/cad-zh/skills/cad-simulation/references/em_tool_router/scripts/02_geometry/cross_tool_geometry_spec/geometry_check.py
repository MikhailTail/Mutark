"""Check that the same structure was drawn identically in every tool.

Status: verified in the straight trace DCR benchmark (Cadence as-drawn record
PASS), the via barrel DCR benchmark (keys: ro, ri, length), the microstrip Z0
benchmark (keys: trace_width_mm, trace_thickness_mm, h_dielectric_mm, er),
and the stripline differential Zdiff benchmark (keys: trace_spacing_mm,
b_dielectric_mm).

Each tool's drawing script writes an "as-drawn" JSON next to its model, for
example:
  straight trace: {"tool": "ansys", "struct": "straight_trace",
              "conductor_bbox_between_terminals": [[x0, y0, z0], [x1, y1, z1]],
              "conductor_top_area_between_terminals_mm2": 1.0,
              "terminal_x": [0.0, 10.0]}
  via barrel: {"tool": "cadence", "struct": "via_barrel",
              "barrel_ro_mm": 0.1, "barrel_ri_mm": 0.08,
              "barrel_length_mm": 0.8}
The checker compares every geometry key present in the spec's "expected"
block (keys starting with "analytic_" are results, not geometry, and are
skipped). Pass means every number matches within ABS_TOL.

Usage:
  python geometry_check.py SPEC.json AS_DRAWN_1.json [AS_DRAWN_2.json ...]
Exit 0 when all match, 1 otherwise.
"""

import json
import sys

ABS_TOL = 1e-9  # mm

GEOMETRY_KEYS = (
    "conductor_bbox_between_terminals",
    "conductor_top_area_between_terminals_mm2",
    "barrel_ro_mm",
    "barrel_ri_mm",
    "barrel_length_mm",
    "trace_width_mm",
    "trace_thickness_mm",
    "h_dielectric_mm",
    "er",
    "trace_spacing_mm",
    "b_dielectric_mm",
)


def _flat(v):
  if isinstance(v, (list, tuple)):
    return [x for item in v for x in _flat(item)]
  return [float(v)]


def compare(name, expected, actual):
  e, a = _flat(expected), _flat(actual)
  if len(e) != len(a):
    return [f"{name}: shape differs ({len(e)} vs {len(a)} numbers)"]
  return [
      f"{name}[{i}]: expected {x}, got {y}"
      for i, (x, y) in enumerate(zip(e, a))
      if abs(x - y) > ABS_TOL
  ]


def main(spec_path, drawn_paths):
  spec = json.load(open(spec_path))
  exp = spec["expected"]
  keys = [k for k in GEOMETRY_KEYS if k in exp]
  terms = spec.get("terminals", {})
  term_x = None
  if "x" in terms.get("source", {}) and "x" in terms.get("sink", {}):
    term_x = [terms["source"]["x"], terms["sink"]["x"]]
  failures = []
  for path in drawn_paths:
    d = json.load(open(path))
    if d.get("struct") != spec["name"]:
      failures.append(f"{path}: struct {d.get('struct')} != {spec['name']}")
      continue
    tag = d.get("tool", path)
    for key in keys:
      if key not in d:
        failures.append(f"{tag}: missing key {key}")
        continue
      failures += [f"{tag}: {m}" for m in compare(key, exp[key], d[key])]
    if term_x is not None:
      if "terminal_x" not in d:
        failures.append(f"{tag}: missing key terminal_x")
      else:
        failures += [
            f"{tag}: {m}"
            for m in compare("terminal_x", term_x, d["terminal_x"])
        ]
  for f in failures:
    print("MISMATCH", f)
  print(
      "PASS: all tools match the spec"
      if not failures
      else f"FAIL: {len(failures)} mismatch(es)"
  )
  return 0 if not failures else 1


if __name__ == "__main__":
  sys.exit(main(sys.argv[1], sys.argv[2:]))
