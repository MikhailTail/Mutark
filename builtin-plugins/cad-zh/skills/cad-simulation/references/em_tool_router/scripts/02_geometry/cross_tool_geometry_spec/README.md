# Cross-Tool Geometry Spec

Goal: the same structure drawn in Ansys, Cadence, and Keysight ADS is
**identical** (same origin, units, terminal planes, and dimensions), so that a
difference between tools is a solver or setup difference, never a drawing
difference.

## How It Works

1.  One neutral spec file per standard structure (`<structure>.json`, schema
    `cross_tool.geometry/v1`): units, coordinate system, parameters, material,
    terminal planes, and expected checks.
2.  Each vendor skill has a drawing script that reads only this spec (default
    folder: this one; override with `CROSS_TOOL_SPEC_DIR`). No dimension is
    typed into a tool script, and every structural dimension is registered in
    the tool as a named Design/Project Variable
    (`references/tool_code_library.md` Section 4).
3.  After drawing, each script writes an as-drawn JSON (bounding box between
    terminals, top area, terminal positions, and `"design_variables"`) read back
    from the tool's model.
4.  [geometry_check.py](geometry_check.py) compares all as-drawn files with the
    spec (tolerance 1e-9 mm); any difference above floating-point noise fails.
    Once it passes, a remaining difference between tools is a terminal-model or
    solver difference; explain it as that (for example layout pads vs 3D end
    faces).

## Conventions (All Structures)

-   Units: mm in the spec. Convert in the tool script, never in the spec.
-   Origin: x = 0 at the source terminal plane; the conductor runs along +x; y
    is centred on the conductor; z = 0 at the conductor bottom (each spec's
    `coordinate_system` field states its own axes, for example the via axis on z
    and the 2D cross-sections in x-y).
-   Terminal planes: full cross-section faces in 3D tools; pad inner edges in
    layout tools (pads extend outside [0, length]).
-   Names: descriptive structure names (`straight_trace`, `via_barrel`,
    `microstrip`, `stripline_diff`). Add new names; never reuse one.

## Standard Structures

Spec                                       | Drawing scripts (vendor skill `scripts/02_geometry/`)                                                                    | Status
:----------------------------------------- | :----------------------------------------------------------------------------------------------------------------------- | :-----
[straight_trace.json](straight_trace.json) | `powerdc_straight_trace_spd.py` (Cadence), `q3d_straight_trace.py` (Ansys)                                               | straight trace DCR benchmark: Cadence and Ansys as-drawn PASS (verified)
[via_barrel.json](via_barrel.json)         | `powerdc_via_barrel_spd.py` (Cadence), `q3d_via_barrel.py` (Ansys)                                                       | via barrel DCR benchmark: both verified
[microstrip.json](microstrip.json)         | `q2d_microstrip.py` (Ansys)                                                                                              | microstrip Z0 benchmark: verified
[stripline_diff.json](stripline_diff.json) | `q2d_stripline_diff.py` (Ansys), `powersi_stripline_diff_spd.py` (Cadence), `ads_stripline_diff_sclin.py` (Keysight ADS) | stripline differential Zdiff benchmark: all three verified

Evidence for the method: Cadence PowerDC, straight trace DCR benchmark (the
Cadence as-drawn record passed the checker: bounding box [0, -0.05, 0] to [10,
0.05, 0.035] mm, area 1.0 mm^2, terminals at x = 0 and 10 mm; the remaining
+1.35 % PowerDC offset was traced to pad-centred pin terminals). Status:
candidate.
