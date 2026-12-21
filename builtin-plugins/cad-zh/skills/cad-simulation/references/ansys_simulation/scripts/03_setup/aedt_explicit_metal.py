"""Create a metal with an explicit conductivity in an AEDT design.

Status: verified in the straight trace DCR benchmark (Q3D, AEDT 2026 R1).
Library "copper" differs between tools (about 5.2e7 to 5.8e7 S/m), so
validation runs always define their own metal. For Sigrity .spd files the
equivalent is a one-row ".MetalModel" table at the reference temperature
(sigrity-simulation scripts/02_geometry/powerdc_straight_trace_spd.py).
"""


def add_explicit_metal(app, name, sigma_s_per_m):
  """Adds (once) a non-magnetic metal and returns its name."""
  if not app.materials.exists_material(name):
    mat = app.materials.add_material(name)
    mat.conductivity = sigma_s_per_m
    mat.permeability = 1.0
  return name
