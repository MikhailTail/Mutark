# Ansys Q3D & Q2D Extractor API Reference (`q3d_and_q2d_extractor_api.md`)

API methods, solver configurations, and post-processing rules for Ansys Q3D
Extractor (quasi-static 3D DC/AC RLCG) and Ansys 2D Extractor (Q2D cross-section
impedance and RLCG) via PyAEDT (`ansys.aedt.core.Q3d`, `ansys.aedt.core.Q2d`).

--------------------------------------------------------------------------------

## 1. Settings to State in Every Study Plan

-   AEDT version and whether the scripting session is gRPC or the older .NET
    backend; PyAEDT/PyEDB behaviour differs between them.
-   **Parametric geometry variables**: every structural dimension (`w_trace`,
    `s_pair`, `t_cu`, `h_sub`, `l_trace`, `r_out`, `r_in`, `r_pad`) as an AEDT
    design variable (`app["w_trace"] = "0.35mm"`), passed as expressions
    (`["-w_trace/2", "h_sub"]`, `["w_trace", "t_cu"]`) to modeler calls; never
    literal numbers (rule: em-tool-router `references/tool_code_library.md`
    Section 4).
-   Port type and reference (wave vs lumped vs circuit port; reference net).
-   Adaptive frequency, maximum delta-S, minimum converged passes.
-   Sweep type (interpolating vs discrete), range, and the DC extrapolation
    setting for time-domain use. Ranges used in the benchmarks: 2D
    transmission-line impedance (Q2D) `0.01 GHz - 10 GHz` (captures the low-
    frequency internal-inductance rise of $Z_0$ below 100 MHz and the 1-10 GHz
    asymptote), with every reported point annotated by frequency (`@ 1 GHz`);
    passive channel S-parameters (HFSS / 3D Layout) `DC - 20 GHz` (high-speed
    serial channels `DC - 40 GHz`).
-   Dielectric model (wideband causal for broadband) and roughness model.

## 2. General Traps

-   A script can report success while doing nothing (for example a call that
    silently skips objects it cannot find). Re-read the model after each
    automated edit and assert the expected count changed.
-   Mixing PyAEDT/PyEDB sessions across processes: state lives in the server
    process; a second client may see a different, stale database.
-   A missing license makes session launch wait and retry for a long time. Probe
    the license server first (em-tool-router `scripts/em_tool_preflight.py` and
    `scripts/01_launch_session/license_preflight.sh`).
-   Interpolating sweeps can miss narrow resonances; spot-check with discrete
    points near suspected resonances.

--------------------------------------------------------------------------------

## 3. Q3D DC Resistance Traps

### 3.1 DC Matrix Entries Are Named `<Net>:<Source>` (candidate)

-   **Symptom**: after a successful DC-RL solve, `get_solution_data` returns "No
    Data Available" for `DCR(SRC,SRC)` and `DCR(SIG,SIG)`;
    `available_report_quantities(..., quantities_category="DCR")` is empty;
    `export_matrix_data(problem_type="DC RL")` writes an empty "DC Resistance
    Matrix" section. `analyze_setup` returned True, so the run looks unsolved.
-   **Root cause**: entries are named `<Net>:<Source>`, for example
    `DCR(SIG:SRC,SIG:SRC)`, in quantities category `DCR Matrix` (not `DCR`). A
    guessed name matches nothing and the API only logs a warning.
-   **Rule**: discover the names:
    `post.available_quantities_categories(context="Original",
    solution="<Setup> : LastAdaptive")` (returns `DCL Matrix`, `DCR Matrix`,
    ...), then
    `available_report_quantities(..., quantities_category="DCR Matrix")`; read
    with `get_solution_data(expressions=[name], setup_sweep_name="<Setup> :
    LastAdaptive", context="Original")`. The report type for `create_report` /
    `get_solution_data(report_category=...)` is `Matrix` (see
    `scripts/04_solve/q3d_dc_rl_setup_solve_export.py`). Treat an empty quantity
    list or matrix as a hard failure, and call `save_project()` right after the
    solve (a killed script leaves only `.aedt.auto`, with no setup and no
    solution).
-   **Evidence**: Ansys Q3D (installed release), straight trace DCR benchmark
    (probe returned `DCR Matrix ['DCR(SIG:SRC,SIG:SRC)']`; two guessed-name
    attempts each wasted a full solve).

### 3.2 Headless Linux Engine Hangs After the Solve (candidate)

-   **Symptom**: on a headless Linux workstation every Q3D solve "finishes" with
    no usable result. `analyze_setup()` returns True after 3-4 minutes but the
    DC R matrix is empty. The batch log shows
    `[warning] ... Com Engine non-responsive since hh:mm ... Retrying.....`,
    then about 2 minutes later `[error] ... Engine terminated unexpectedly, or
    machine reported error or was inaccessible.` Meshing and the DC solve took
    7-20 s; `Q3DCOMENGINE` then sits at about 0 % CPU until the desktop kills
    it.
-   **Root cause**: the Linux engine deadlocks before handing the solution back
    (exact cause not isolated; not the solve path, core count, `LD_PRELOAD`, or
    licensing). The same project solved normally on a Windows workstation the
    same day. Compare em-tool-router
    `references/linux_windows_parity_and_troubleshooting.md` Section 2.1.
-   **Rule**: never trust `analyze_setup()`; verify that a result exists after
    every solve. On Linux, use `-batchsolve` and check
    `<project>.aedt.batchinfo/*.log` for `Com Engine non-responsive` /
    `Engine terminated unexpectedly` (a definite diagnosis in about 3 minutes).
    Build on Linux, batch-solve on Windows
    (`ansysedt.exe -ng -batchsolve -machinelist list=localhost:1:4 <proj>.aedt`,
    or `scripts/04_solve/aedt_batchsolve_designs.py`), copy back `<proj>.aedt`
    and `<proj>.aedtresults/`; post-processing works on Linux. Kill hung runs by
    PID: a `pkill -f <pattern>` issued from a shell whose command line contains
    the pattern kills that shell too.
-   **Evidence**: Ansys Q3D (installed release), straight trace DCR benchmark (5
    Linux attempts ended empty or with "Engine terminated unexpectedly"; the
    Windows batch solve of the identical project completed).

### 3.3 Draw Cylinders as True Surfaces (candidate)

-   **Symptom**: a thin plated barrel (ro 0.100 mm, ri 0.080 mm) reads high
    because a faceted cylinder under-estimates the annulus area, and adaptive
    refinement does not remove the error.
-   **Root cause**: an inscribed N-gon has area (N/2) r^2 sin(2 pi / N), so the
    annulus loses the same fraction: 16 facets -2.6 % area (R +2.6 %), 72 facets
    R +0.13 %, 180 facets R +0.02 %. The error comes from the initial surface
    approximation, not the volume mesh.
-   **Rule**: `create_cylinder(..., num_sides=0)` plus a manual surface
    approximation
    `app.mesh.assign_surface_mesh_manual([body], normal_dev="2deg")`. Validate
    with a barrel-only design (terminals on the annulus end faces) that must
    match rho h / (pi (ro^2 - ri^2)) within about 0.1 %, and compare the
    read-back solid volume with pi (ro^2 - ri^2) h.
-   **Evidence**: Ansys Q3D (installed release), via barrel DCR benchmark
    (barrel-only 1.22018 mOhm vs formula 1.21948 mOhm, +0.058 %; volume
    0.0090478 mm^3 gives ri = 0.080000 mm; 3 passes, 105,040 tetrahedra).

### 3.4 Terminal Planes Set the Effective Length (candidate)

An ideal Q3D source or sink is an equipotential face, and R is measured between
those faces; copper beyond a terminal face carries no current. A layout DC
solver (PowerDC) puts pins on lumped via nodes at the layer mid-planes, so build
one design per terminal definition from the same spec, in one project
(`scripts/02_geometry/q3d_via_barrel.py` variants, driven by
`scripts/04_solve/q3d_multi_variant_dc_driver.py`):

Design        | Terminal faces                             | Span   | Role                                   | R vs rho*h/A (via barrel DCR)
:------------ | :----------------------------------------- | :----- | :------------------------------------- | :----------------------------
`barrel_only` | Barrel annulus end faces (no pads)         | h      | Solver check; must match the formula   | +0.06 %
`midplane`    | Whole faces at the copper-layer mid-planes | h + t  | Main comparison with layout tools      | +3.19 % (effective h + 0.73t)
`pad_surface` | Outer pad surfaces                         | h + 2t | Current entering through layer surface | +4.79 %

-   Select terminal faces by axial position (max and min face-centre z) and
    assert the expected z; never by face index or direction.
-   A layout solver with lumped vias charges the barrel over h + t, so expect it
    at R(h + t); a 3D solver with mid-plane terminals lands between R(h) and
    R(h + t), because the pad copper between the barrel end and the mid-plane is
    wider than the barrel.
-   State the terminal plane and length convention in every via comparison and
    set tolerances wider than t/h unless the convention is pinned down (4.4 %
    for h = 0.8 mm; 35 % for 35 um copper on a 0.1 mm core).
-   **Evidence**: Ansys Q3D DC RL (installed release), via barrel DCR benchmark
    (barrel_only 1.22018, midplane 1.25840, pad_surface 1.27783 mOhm; PowerDC RM
    on the same geometry 1.272833 mOhm; 3 designs batch-solved in 516 s on 4
    cores).

### 3.5 Explicit Conductor Material and Mesh Studies

-   Define the conductor explicitly (`scripts/03_setup/aedt_explicit_metal.py`;
    sigma from the spec, mu_r = 1), never library copper (em-tool-router
    `references/sim_setup_common_spec.md` Section 2.1).
-   For a mesh study make one design per mesh level (for example 50 um, 12.5 um,
    adaptive 0.1 %) with length-based seeding,
    `app.mesh.assign_length_mesh([body.name], maximum_length=<mm>,
    maximum_elements=None, name="LenMesh")`, and report element counts. On a
    straight bar every level gives the same answer; do the real mesh study on a
    current-crowding case. Verified in the straight trace DCR benchmark on the
    installed AEDT release.

--------------------------------------------------------------------------------

## 4. Q2D Impedance Traps

### 4.1 Report Categories and Export Names (candidate)

-   **Symptom**: a PyAEDT post-processing script produced no Z0 and no matrix
    file and raised no error: `export_matrix_data` returned False and no
    quantity matched "Z0".
-   **Root cause / rule**:
    -   Z0 is in report category **`Characteristic Impedance`** as
        `Z0(Signal,Signal)` (`Z0(Pair:df,Pair:df)` in a differential-pair
        context); eps_eff is `EpsEffModal(Mode1)` in category `EpsEff`. Discover
        names with `post.available_quantities_categories(...)`, then
        `available_report_quantities(...)` per category.
    -   Export Z0 through a report: `post.create_report([...])`, then
        `post.export_report_to_csv(dir, plot_name)`.
    -   `export_matrix_data` needs `problem_type="CG"` or `"RL"` (or the
        combined `"CG, RL"`); the Q3D names `"C"` and `"AC RL"` return False.
        Pass the frequency in Hz with `freq_unit=None` (verified form:
        `aedt_solvers_circuit_and_mcp.md` Section 3.1, item 9, and
        `scripts/05_export/q2d_matrix_and_circuit_dec_sweep.py`) and check the
        `Frequency:` line of the exported file.
    -   `export_convergence` writes `<name>CG.prop` and `<name>CGRL.prop`, not
        the file name passed in.
    -   Treat a False return or an empty category as a failure.
-   **Evidence**: Ansys Q2D (installed release), microstrip Z0 benchmark (first
    pass `matrix_C=False`, `matrix_AC RL=False`, no Z0 found; second pass
    `matrix_CG=True`, `matrix_RL=True`, Z0 CSV written).

### 4.2 Cross-Section Pictures (candidate)

-   `export_model_picture(orientation="top")` shows a 2D (XY) design edge-on;
    use `orientation="front"`.
-   Pass `selections=[...]` to fit the view to the model; `modeler.fit_all()`
    includes the padded region.
-   The coordinate axis triad (the `Z` marker at the origin) can cover the
    conductor; export with `show_axis=False`. One cross-section picture is
    enough; exporting both a far view and a close-up only duplicates it.
-   **Evidence**: Ansys Q2D (installed release), microstrip Z0 benchmark.

--------------------------------------------------------------------------------

## 5. GUI Review and Native Pictures (candidate)

-   **Symptom**: `export_model_picture` failed in a non-graphical session on an
    older PyAEDT build, or the user wants the solved project open in the AEDT
    GUI with tool-native structure pictures.
-   **Rule**: open the project graphically with
    `non_graphical=False, new_desktop=True, close_on_exit=False` (after removing
    any stale `.aedt.lock`), per design call `set_active_design`,
    `modeler.fit_all()`, `post.export_model_picture(full_name,
    show_region=False, orientation="isometric", width=1600, height=900)`, then
    call `release_desktop(close_projects=False, close_desktop=False)` so AEDT
    stays open.


--------------------------------------------------------------------------------

## 6. End-to-End Q3D & Q2D API Workflows

Calling Language / Module        | Method / Workflow Entry Point                                                                                                                                                                 | Purpose
:------------------------------- | :-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :------
**Python / PyAEDT (`Q3d`)**      | `Q3d(project=..., version=os.environ.get("AEDT_VERSION"), non_graphical=True)` -> `assign_net(box, "SIG", "Signal")` -> `source` / `sink`                                                     | Builds a 3D conductor model with explicit material conductivity (`scripts/03_setup/aedt_explicit_metal.py`) and assigns Signal net, Source face, and Sink face (`scripts/02_geometry/q3d_straight_trace.py`).
**Python / PyAEDT (`Q3d`)**      | `create_cylinder(..., num_sides=0)` + `mesh.assign_surface_mesh_manual([body], normal_dev="2deg")`                                                                                            | Constructs true-surface cylindrical via barrels (`midplane`, `pad_surface`, `barrel_only`) and solves DC-RL across terminal-plane variants (`scripts/02_geometry/q3d_via_barrel.py`, `scripts/04_solve/q3d_multi_variant_dc_driver.py`).
**Python / PyAEDT (`Q3d.post`)** | `post.available_report_quantities(context="Original", solution="<Setup> : LastAdaptive", quantities_category="DCR Matrix")` -> `post.get_solution_data(...)` -> `export_matrix_data("DC RL")` | Discovers and extracts `<Net>:<Source>` DC resistance matrix entries and convergence properties (`<name>DC.prop`).
**Python / PyAEDT (`Q2d`)**      | `q2d.assign_single_conductor(assignment=[sig], conductor_type="SignalLine", solve_option="SolveInside"\|"SolveOnBoundary")` + `create_region([300]*4)`                                        | Configures 2D single-ended microstrip cross-sections (`scripts/02_geometry/q2d_microstrip.py`) and exports `Z0(Signal,Signal)` (`Characteristic Impedance`), `EpsEffModal(Mode1)` (`EpsEff`), and `CG` / `RL` matrices.
**Python / PyAEDT (`Q2d`)**      | `q2d.insert_reduced_matrix(operation_name="DiffPair", assignment=["P", "N"], rm_name="DiffPair1")`                                                                                            | Configures 2D differential stripline cross-sections (`scripts/02_geometry/q2d_stripline_diff.py`) and exports differential/odd/even impedance (`Z0_DiffPair1.csv`, `Z0_Original.csv`) and `CG` / `RL` matrices.
