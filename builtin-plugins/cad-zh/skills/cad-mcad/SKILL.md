---
name: cad-mcad
description: >-
  Commercial desktop and cloud mechanical 3D CAD: parametric parts, assemblies,
  drawings, sheet metal, CAM, FEA, and PDM workflows. Use for native MCAD files,
  live desktop sessions, or cloud CAD documents; don't use when open-source CAD
  is explicitly requested.
metadata:
  publisher: google
---

# Mechanical CAD (`cad-mcad`)

Call `gemcad_status()` first to detect live sessions, paired hosts, and
`recommended_skill_paths`. Before calling mutating suite tools, read only the
single matching suite playbook returned in `recommended_skill_paths` (under
`references/` in this skill directory).
