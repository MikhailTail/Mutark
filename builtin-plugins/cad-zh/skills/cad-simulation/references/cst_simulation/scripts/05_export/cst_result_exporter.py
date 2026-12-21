#!/usr/bin/env python3
"""CST Studio Suite Result & Touchstone Exporter (05_export).

Reads 0D/1D S-parameter and post-processing results via
`cst.results.ProjectFile`
(no solver license required) and exports Touchstone `.sNp` files via the
`TOUCHSTONE` VBA object.
"""

from typing import Any


def read_1d_sparameters(cst_path: str) -> dict[str, Any]:
  """Reads all 1D S-parameter curves from an unpacked CST project via cst.results."""
  import cst.results  # pylint: disable=g-import-not-at-top

  pf = cst.results.ProjectFile(cst_path, allow_interactive=True)
  res3d = pf.get_3d()
  all_items = res3d.get_tree_items()
  s_items = [t for t in all_items if t.startswith("1D Results\\S-Parameters\\")]
  curves = {}
  for treepath in s_items:
    item = res3d.get_result_item(treepath)
    xs = list(item.get_xdata())
    ys = item.get_ydata()
    curves[treepath] = {
        "num_points": len(xs),
        "fmin_ghz": xs[0] if xs else None,
        "fmax_ghz": xs[-1] if xs else None,
        "sample_y0": str(ys[0]) if ys else None,
    }
  return {"s_parameter_items": s_items, "curves": curves}


def export_touchstone_via_vba(
    prj: Any, output_prefix: str, impedance_ohm: float = 50.0
) -> None:
  """Exports a Touchstone (.sNp) file from an active 3D MWS project."""
  vba = "\n".join([
      "With TOUCHSTONE",
      "     .Reset",
      f'     .FileName "{output_prefix}"',
      f'     .Impedance "{impedance_ohm}"',
      '     .FrequencyRange "Full"',
      '     .Renormalize "True"',
      '     .UseARResults "False"',
      '     .SetNSamples "1001"',
      "     .Write",
      "End With",
  ])
  prj.model3d.ReportInformationToWindow(
      f"Exporting Touchstone to {output_prefix}"
  )
  prj.schematic.execute_vba_code(vba)
