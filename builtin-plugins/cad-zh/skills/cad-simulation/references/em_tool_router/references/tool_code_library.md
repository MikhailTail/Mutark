# Tool-Code Library: Where Reusable Tool-Calling Code Goes

Every agent that writes tool-calling code which works on a real solve must
contribute it back, so the next agent starts from verified code instead of
improvising. This page is the filing rule.

## 1. Lifecycle categories

Category            | Directory (inside the vendor skill) | Examples
:------------------ | :---------------------------------- | :-------
`01_launch_session` | `scripts/01_launch_session/`        | start or attach a tool session, gRPC/COM attach, license-suite selection, batch launcher
`02_geometry`       | `scripts/02_geometry/`              | parametric structures from the cross-tool geometry spec (`scripts/02_geometry/cross_tool_geometry_spec/<structure>.json`), stackups, padstacks, circuits/netlists
`03_setup`          | `scripts/03_setup/`                 | ports, terminals, boundaries, materials, mesh, convergence, sweeps, design variables
`04_solve`          | `scripts/04_solve/`                 | batch solve, polling loop with first check at about 60 s, completion markers
`05_export`         | `scripts/05_export/`                | native result exports (matrix CSV, report CSV, Touchstone, XML) and their parsers
`06_capture`        | `scripts/06_capture/`               | native GUI screenshots, model pictures, plot styling before capture
`07_archive`        | `scripts/07_archive/`               | tool Archive function (`.aedtz`, `.spd`, ADS workspace zip, PSpice project zip)

The vendor skill is the one that owns the tool: `ansys-simulation`,
`sigrity-simulation`, or `ads-simulation`. Cross-vendor helpers (for example a
shared polling loop, the Touchstone $Z_0$ extractor
`scripts/05_export/touchstone_z0_abcd.py`, or the tool-folder zipper
`scripts/07_archive/zip_tool_folder.py`) go in `em-tool-router/scripts/`.

### 1.1 Accepted substitutes

-   **`07_archive`, Keysight ADS**: use the native Archive Workspace through its
    scripted backend `keysight.edatoolbox.ads.ADS().archive_workspace(...)`
    (`<SIM-ID>_ads.7zads`), after placing the dataset, a `write_snp` Touchstone,
    and result dumps in the workspace `data/` folder (`ads-simulation`
    `scripts/07_archive/`). A hand-made zip is not an acceptable ADS archive.
-   **`07_archive`, Cadence Clarity 3D Workbench**: the installed release has no
    project-archive command. A plain zip of the project (`.3dem`, `.config`,
    results, and the simulation folder) named `<study>_clarity3d.zip` is
    accepted as the native Clarity archive until a real archive command exists.
-   **`06_capture`, batch-netlist circuit runs without a schematic** (for
    example PSpice batch AC): the per-tool setup slide may show the solved
    netlist text with "no tool setup image available".

## 2. Filing checklist

1.  **Verified on a real solve.** Name the solver version in the file header and
    in the Scripts table. Unverified code gets an `UNVERIFIED` header line and
    stays out of the recommended path.
2.  **General tool-control primitive (not an application demo).** Scripts in
    `em-tool-control` must be reusable tool-control operations (session control,
    canonical cross-tool geometry specs, generic setup/solve/export/capture
    skeletons). Application-specific design templates (for example, a fixed
    heatsink, antenna, or board-specific workflow) belong in a domain skill that
    calls this package, not inside the vendor tool-control skills.
3.  **De-identified.** No host names, user names, drive letters, absolute paths,
    license servers, board or project names. Read hosts and paths from the
    user's site configuration or command-line arguments.
4.  **Parametric.** Geometry and setup values come from arguments or a spec
    file; never hardcode a study's literal dimensions, and register every
    structural dimension as a named tool variable (Section 4).
5.  **Self-contained.** One file, standard library plus the vendor API; no
    imports from personal folders. Use only commercial or published tools in
    shared code, never personal, unpublished tools. Multi-module applications
    belong in a tools package, not in a skill.
6.  **Indexed.** Add a row to the vendor skill's Scripts table: file, category,
    tool and version, verified-by (study name), one-line purpose.
7.  **Same change as the study.** File the code in the same change that carries
    the study's records and knowledge write-back.


## 3. Windows execution

Scripts targeting Windows run either natively on the local Windows workstation
or as a detached batch job (or an interactive scheduled task for GUI work); the
script itself must not assume a remote shell session can see the GUI desktop.


## 4. Parametric Geometry Variables (Mandatory)

Register every structural dimension as a named Design or Project Variable in the
tool before drawing or netlisting, and pass variable names or expressions to
geometry and netlist calls. Never pass literal numbers for trace width, spacing,
copper thickness, dielectric height, length, drill radius, plating thickness, or
pad diameter. Otherwise the solved project has no named variables: a reviewer
opening it in the GUI cannot read or sweep the structural parameters, and
derived positions must be recomputed in Python instead of by the solver.

Standard variable names across tools:

Group              | Names
:----------------- | :----
Trace / line       | `w_trace`, `s_pair`, `t_cu`, `l_trace`, `w_plane`, `t_plane`, `w_diel`
Dielectric stackup | `h_sub` (or `h_below`, `h_above`, `b_sub = h_below + t_cu + h_above`), `er_sub`, `tand_sub`, `sigma_cu`
Via / padstack     | `d_drill` (`r_out = d_drill/2`), `t_plate` (`r_in = r_out - t_plate`), `d_pad` (`r_pad = d_pad/2`), `a_pad`

How each tool registers them:

Tool family     | Registration
:-------------- | :-----------
Ansys AEDT      | `app["w_trace"] = f"{p['trace_width']}mm"` on the PyAEDT app, then variable expressions in modeler calls (`create_rectangle(["-w_trace/2", "h_sub"], ["w_trace", "t_cu"], ...)`, `create_box`, `create_cylinder`)
Keysight ADS    | top-level netlist / `VAR` equations (`w_trace=0.09 mm`, `b_sub=h_below + t_cu + h_above`) and variable names on components (`SSUB B=b_sub T=t_cu`, `SCLIN W=w_trace S=s_pair L=l_trace`)
Cadence Sigrity | a `design_variables` dictionary built from the spec, a companion `<out>.vars.tcl` with `set <var> ...`, the variable table in the `.spd` header comment, and `"design_variables"` in `<out>.as_drawn.json`

Every drawing script writes `"design_variables"` into its `.as_drawn.json` next
to the read-back dimensions, so
`scripts/02_geometry/cross_tool_geometry_spec/geometry_check.py` and reviewers
can check both. Evidence: adopted after the straight trace, via barrel,
microstrip, and stripline differential benchmarks; all four structures' drawing
scripts (Ansys, Cadence, ADS) register their spec parameters this way.

## 5. Filing Traps and Lessons

There is no separate record database. A trap or lesson learned on a real run is
written into the reference of the skill that owns the tool, in the same change
as the study's code:

-   Vendor-specific: the vendor skill's reference guide (for example
    `ansys-simulation` `references/q3d_and_q2d_extractor_api.md`,
    `sigrity-simulation` `references/powerdc_powersi_and_clarity_api.md`).
-   License, host, transfer, or cross-vendor: this skill's
    [linux_windows_parity_and_troubleshooting.md](linux_windows_parity_and_troubleshooting.md).
-   Each entry: symptom, root cause, rule, and **one** evidence line naming the
    tool, version, and a descriptive study name (for example "straight trace DCR
    benchmark"). Mark it `candidate` until an owner verifies it (seen in at
    least two studies with evidence, then owner approval).
-   De-identify exactly as for code (Section 2, item 3): no host names, user
    names, drive letters, home paths, license servers, board or project names.

