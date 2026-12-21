---
name: cad-ecad
description: >-
  Commercial desktop PCB layout, schematics, ECAD-MCAD co-design, DRC/DFM,
  fabrication exports (STEP, Gerber, ODB++, IPC-2581, BOM), and desktop analog
  SPICE. Don't use when open-source PCB or SPICE tools are explicitly requested.
metadata:
  publisher: google
---

# PCB & Schematic ECAD (`cad-ecad`)

Call `gemcad_status()` first to detect live sessions, paired hosts, and
`recommended_skill_paths`. Before calling mutating suite tools, read only the
single matching suite playbook returned in `recommended_skill_paths` (under
`references/` in this skill directory).
