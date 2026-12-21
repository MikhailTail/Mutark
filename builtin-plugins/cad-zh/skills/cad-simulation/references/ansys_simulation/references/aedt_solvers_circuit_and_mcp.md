# Ansys AEDT Solvers, Circuit (Nexxim) & MCP Session Management (`aedt_solvers_circuit_and_mcp.md`)

This reference covers deep automation details for **Ansys Circuit (Nexxim)**
schematic design and simulation, solver setup types across AEDT, and
**`ansys-simulation` MCP** session management.

--------------------------------------------------------------------------------

## 1. PyAEDT `Circuit` (Nexxim) Automation Guide

### 1.1 Initialization

```python
import os
from ansys.aedt.core import Circuit

cir = Circuit(
    project="rf_filter_transient.aedt",
    design="Nexxim_Simulation",
    version=os.environ.get("AEDT_VERSION"),
    non_graphical=True,
    new_desktop=True,
    remove_lock=True,
)
```

### 1.2 Schematic Components & Wiring

-   **Resistor / Capacitor / Inductor**:

    ```python
    res = cir.modeler.schematic.create_resistor(value="50", location=[0.0, 0.0])
    cap = cir.modeler.schematic.create_capacitor(value="10pF", location=[0.0254, 0.0])
    ind = cir.modeler.schematic.create_inductor(value="1nH", location=[0.0508, 0.0])
    ```
-   **Ground Symbol**:

    > [!IMPORTANT] Use `create_gnd(location=[...])`. Calling `create_ground`
    > raises `AttributeError: 'NexximComponents' object has no attribute
    > 'create_ground'`.

    ```python
    gnd = cir.modeler.schematic.create_gnd(location=[0.0, -0.0254])
    ```
-   **Interface / Microwave Ports**:

    ```python
    p1 = cir.modeler.schematic.create_interface_port("Port1", location=[-0.0254, 0.0])
    p2 = cir.modeler.schematic.create_interface_port("Port2", location=[0.0762, 0.0])
    ```
-   **Wiring**: Connect component pins using `create_wire`:

    ```python
    # Connect Port1 to Resistor left terminal
    pin_left = [p for p in res.pins if p.location[0] < res.location[0]][0]
    cir.modeler.schematic.create_wire(points=[p1.pins[0].location, pin_left.location])
    ```

### 1.3 Setup Types & Analysis Configuration

In PyAEDT, pass the setup type name as a string directly to `create_setup`:

```python
# Linear Network Analysis (S-parameters / frequency sweep)
setup_lna = cir.create_setup(name="LNASetup", setup_type="NexximLNA")
setup_lna.props["Start"] = "100MHz"
setup_lna.props["Stop"] = "10GHz"
setup_lna.props["LinearStep"] = "100MHz"
setup_lna.update()

# Transient Analysis
setup_tran = cir.create_setup(name="TranSetup", setup_type="NexximTransient")
setup_tran.props["StopTime"] = "10ns"
setup_tran.props["TimeStep"] = "10ps"
setup_tran.update()
```

Available setup type strings in PyAEDT:

-   `NexximLNA`: Linear Network Analysis (S/Y/Z parameters, group delay)
-   `NexximTransient`: Non-linear time-domain transient solve
-   `NexximDC`: Operating point DC bias solve
-   `NexximQuickEye`: Fast statistical eye diagram
-   `NexximVerifEye`: State-space eye diagram
-   `NexximAMI`: IBIS-AMI channel simulation
-   `NexximHarmonicBalance1T` / `NexximHarmonicBalanceNT`: Single/multi-tone
    harmonic balance
-   `NexximOscillatorRSF`: Autonomous oscillator phase noise

### 1.4 Exporting Results

-   **Touchstone Export**:

    ```python
    cir.export_touchstone(setup_name="LNASetup", output_file="results.s2p")
    ```
-   **Solution Data (Post-Processor)**:

    ```python
    sol = cir.post.get_solution_data(
        expressions=["dB(S(Port1,Port1))", "dB(S(Port2,Port1))"],
        setup_sweep_name="LNASetup : LinearFrequency",
    )
    ```

### 1.5 Linux MainWin Trap for Circuit Solves

-   **Observation**: `cir.modeler` builds the full schematic, and AEDT generates
    the correct SPICE/Nexxim `.cir` netlist in
    `.aedtresults/<design>/temp/*.cir`. However, executing `cir.analyze()` on
    Debian Linux invokes `nexxim.exe`, which fails with a segmentation fault
    inside MainWin runtime libraries.
-   **Workflow**: Generate and save the project on Linux, then solve on Windows:

    ```bash
    ansysedt.exe -ng -batchsolve -machinelist list=localhost:1:4 <work_dir>/project.aedt
    ```

### 1.6 Verified Nexxim LNA Flow

Verified on Windows from an interactive `pythonw.exe` session with the installed
AEDT / PyAEDT release (mismatched-load reflection benchmark; template
`scripts/04_solve/circuit_terminated_lines_lna.py`):

-   **Ideal line**: `create_component(name=..., component_library="Ideal
    Distributed", component_name="TRLTD_NX", location=[x, y])`, then
    `set_property("Z0", "<variable>")` and `set_property("TD", "<variable>")` so
    the line follows design variables (`cir["z0_line"] = "50ohm"`).
-   **Wiring**: sort a component's pins by x
    (`sorted(comp.pins, key=lambda p: p.location[0])`) to get the left and right
    pins; connect the load to ground with
    `pin.connect_to_component(gnd.pins[0], use_wire=True)`.
-   **Sweep**: `setup = cir.create_setup("LNA_Setup")` then
    `setup.props["SweepDefinition"]["Data"] = "LIN 0.01GHz 10GHz 0.01GHz"` and
    `setup.update()`. `analyze_setup("LNA_Setup")` solved 3 ports x 1000 points
    in 11 s.
-   **Report export**: `post.create_report(expressions=["mag(S(Port25,Port25))",
    ...], setup_sweep_name=SETUP, domain="Sweep", plot_name=...)` and
    `post.export_report_to_csv(out_dir, plot_name)`. Header columns read
    `Freq [GHz]` and `mag(S(Port25,Port25)) []`; the 1 GHz row is `1`.
-   **Touchstone**: `export_touchstone(setup=SETUP, output_file="x.s3p")` writes
    MA format with `R 50`.
-   **Archive**:
    `archive_project(project_path="x.aedtz", include_results_file=True)` after
    `save_project()`.
-   **Report picture**: in a graphical session,
    `odesign.GetModule("ReportSetup").ExportImageToFile(report, png, w, h)`
    renders the native report
    (`scripts/06_capture/aedt_circuit_open_and_capture.py`).
-   **Traps**: with `new_desktop=True`, PyAEDT can still log "Returning found
    Desktop session with PID ..." and attach to an AEDT already running on the
    desktop, so check the PID before closing anything. Right after
    `Desktop(...)` and project open, the largest visible AEDT window can be a
    237x39 strip; re-enumerate after the project is open, filter by the title
    prefix `Ansys Electronics Desktop`, or attach later with
    `Circuit(..., new_desktop=False, aedt_process_id=PID)`
    (`scripts/06_capture/aedt_attach_schematic_printwindow.py`). The generated
    Nexxim `.cir` netlist was not found under `<project>.aedtresults/**` after
    `analyze_setup` in the installed AEDT release (location UNVERIFIED).

--------------------------------------------------------------------------------

## 2. Live MCP (`ansys-simulation`) Session Management

The **`ansys-simulation`** Model Context Protocol (MCP) server exposes 26 tools
over stdio transport (`FastMCP` with zero-dependency `stdlib_mcp.py` fallback)
to route tasks, query the Ansys API catalog, inspect `.aedb` databases
headlessly, and drive active AEDT sessions across all solvers through an
isolated PyAEDT/PyEDB worker.

### 2.1 Generalized Registration & Self-Service Setup

```json
{
  "mcpServers": {
    "ansys-simulation": {
      "command": "python3",
      "args": [
        "-B",
        "-u",
        "/path/to/skills/ansys_simulation/scripts/mcp/launch_ansys_simulation_mcp.py"
      ]
    }
  }
}
```

Use `setup_ansys_mcp.py` for environment inspection, dependency installation,
and user MCP config registration (`--disable-legacy` automatically migrates any
legacy single-solver AEDT MCP entries to `_disabledMcpServers`):

```bash
python3 scripts/mcp/setup_ansys_mcp.py --check
python3 scripts/mcp/setup_ansys_mcp.py --install [--with-pyaedt] [--venv <path>]
python3 scripts/mcp/setup_ansys_mcp.py --install --register-mcp
```

### 2.2 Linux Compatibility Environment Overrides

On unsupported Linux distributions (e.g., Debian / modern `glibc`),
`ansys-simulation` supports opt-in Linux shared-library shims via
`ANSYS_SIM_LINUX_COMPAT=1` or `launch_aedt(linux_compat=True)`. When configuring
explicit `mcp_config.json` Linux environment variables for `ansys-simulation`:

```json
{
  "mcpServers": {
    "ansys-simulation": {
      "command": "python3",
      "args": [
        "-B",
        "-u",
        "/path/to/skills/ansys_simulation/scripts/mcp/launch_ansys_simulation_mcp.py"
      ],
      "env": {
        "ANSYSEM_ROOT261": "/path/to/AnsysEM",
        "AEDT_INSTALL_DIR": "/path/to/AnsysEM",
        "ANS_IGNOREOS": "1",
        "ANS_NODEPCHECK": "1",
        "LD_PRELOAD": "/usr/lib/x86_64-linux-gnu/libX11.so.6",
        "ANSYSLMD_LICENSE_FILE": "<port>@license-server-host"
      }
    }
  }
}
```

### 2.3 Core Tools & Safe Disconnection (`release_connection`)

-   `recommend_control_path` / `search_ansys_api`: Offline task routing and
    `20,400+`-entry API signature lookup (`requires_live_session=False`).
-   `describe_environment` / `inspect_edb`: Read-only OS/AEDT discovery and
    headless `.aedb` database summary without launching AEDT GUI.
-   `list_aedt_sessions` / `launch_aedt` / `check_aedt_connection`: Discover
    running AEDT PIDs and gRPC ports, spawn a new session, or verify one
    explicit `pid` or `host` + `port` target.
-   `get_project_info`, `open_project`, `create_design` (`create_hfss_design`
    alias), `import_edb`, `save_project`, `close_projects`, `archive_project`:
    Project and multi-solver design lifecycle.
-   `list_setups`, `create_setup`, `add_sweep`, `start_analysis`,
    `get_analysis_status`, `export_touchstone`, `export_report_data`,
    `export_image`, `execute_pyaedt` (`dry_run=True` first): Solver execution,
    exports, and AST-guarded PyAEDT execution.

> [!CAUTION] Never terminate the MCP server process abruptly or call
> `desktop.release_desktop(close_on_exit=True)` when connected to an engineer's
> interactive session. Calling **`release_connection`** releases the PyAEDT
> COM/gRPC broker handle cleanly (`close_projects=False, close_on_exit=False`)
> without closing user projects or killing the desktop process.

--------------------------------------------------------------------------------

## 3. Verified HFSS 3D, 3D Layout, Q2D, Q3D & Eigenmode API Reference

All signatures and gotchas below were verified end-to-end on the installed AEDT
release (detected at runtime) with PyAEDT and PyEDB (L2 API verification
2026-10-21; templates in `scripts/02_geometry/..05_export/`).

### 3.1 Critical AEDT Gotchas (Items 1–11)

1.  **`Solve Ports Only` (`PortsOnly`) not serialized in AEDT**: In the
    installed AEDT + PyAEDT release, `create_setup(..., PortsOnly=True)`,
    `oanalysis.InsertSetup("HfssDriven", [..., "PortsOnly:=", True])`, and
    `setup.props["PortsOnly"] = True` write `0` occurrences of `PortsOnly` to
    `.aedt` (`setup.props["Solve Ports Only"] = True` raises `KeyError`), and a
    full 5-pass adaptive solve runs. To extract port `Zo(f)` and `Gamma(f)`
    quickly, use a 1-pass or standard adaptive setup (`MaximumPasses=1` or `6`)
    +   `Discrete` sweep and read `Gamma(Q1:1)` and `Zo(Q1:1)` via
        `post.create_report` or
        `export_touchstone(gamma_impedance_comments=True)`.
2.  **`assign_radiation_boundary_to_objects` internal boundary trap**: If an air
    box has an inner dielectric box subtracted
    (`subtract(keep_originals=True)`), assigning radiation to the air object
    includes the internal cavity faces touching the dielectric, causing the
    solve to fail at solve time with `"An internal radiation boundary has been
    detected which HFSS does not support"`. Either pass only the outer faces to
    `assign_radiation_boundary_to_faces([outer_face_ids], name="Rad")` or use
    `modeler.create_air_region(x_pos=d, ..., is_percentage=False)` before
    `assign_radiation_boundary_to_objects("Region", name="RAD")`.
3.  **`FE-BI` with incident `plane_wave` requires `Total` field formulation**:
    In an empty `FE-BI` region excited by `plane_wave`, the default
    `edit_sources` display setting is `Scattered` field, so `Mag_E` evaluates to
    `0.0 V/m` (no error is raised). Call `edit_sources` with
    `field_type="Total"` (or `"Incident"`), which reports `Mag_E = 0.98212 V/m`
    ($\approx 1\text{ V/m}$):

    ```python
    hfss.plane_wave(
        vector_format="Cartesian",
        polarization=[0, 0, 1],
        propagation_vector=[0, 1, 0],
        name="IncPW",
    )
    hfss.edit_sources(
        assignment={"IncPW": ("1V_per_meter", "0deg")},
        field_type="Total",
    )
    ```

    When the `-Z` face has an infinite ground plane
    (`hfss.assign_perfect_e([zmin_face_id], is_infinite_ground=True,
    name="INF_GND")`), assign `FE-BI` only to the remaining 5 outer faces
    (`hfss.assign_febi(other_5_outer_face_ids, name="FEBI5")`) so the boundaries
    do not overlap on `-Z`.
4.  **PML boundary creation (`create_pml_boundaries` vs `create_open_region`)**:
    Calling `hfss.create_pml_boundaries()` on an explicit airbox at clearance
    $d$ over an infinite ground ($z=0$) creates 17 3-mm-thick PML box objects on
    the 5 non-ground faces, 5 `PML_radiation*` boundaries, and 36 `PMLGroup`
    entries in `.aedt`, solving cleanly (`S11 = -11.201 dB` at 10 GHz vs
    `-11.531 dB` FE-BI). Alternatively,
    `hfss.create_open_region(frequency="10GHz", boundary="PML")` creates
    `RadiatingSurface` + 26 `PML_RadiatingSurface_*` objects + 6
    `PML_radiation*` boundaries with automatic frequency-based padding.
5.  **Multi-frequency adaptive ordering & `ExtrapToDC` sweep settings**:

    -   Pass `setup.enable_adaptive_setup_multifrequency([10, 5, 2], 0.02)` with
        the **highest frequency first** (`10 GHz`), or call
        `setup.enable_adaptive_setup_single(freq="10GHz", max_passes=8,
        max_delta_s=0.02)` before adding multifrequency entries; passing
        ascending `[2, 5, 10]` performs initial lambda refinement at ~5 GHz (51
        initial lambda-refine tets vs 173 at 10 GHz single-frequency).
    -   In `create_linear_count_sweep(setup="S", unit="GHz", start_frequency=0,
        stop_frequency=10, num_of_freq_points=201, name="IS0",
        sweep_type="Interpolating")`, `sw.props["ExtrapToDC"] = True` and
        `sw.props["MinSolvedFreq"] = "0.01GHz"` (followed by `sw.update()`)
        persist in `.aedt` **only when `start_frequency=0`
        (`RangeStart='0GHz'`)**; on a sweep starting above 0 Hz they are
        silently dropped.
6.  **Touchstone RI format & path-leak scrubbing
    (`scripts/05_export/hfss_post_exports.py`)**: `hfss.export_touchstone` has
    no format argument (hard-codes `ComplexFormat 0` MA and 15 digits:
    `# GHz S MA R 50.000000`). For `RI` (Real/Imag) format:

    -   Always normalize output paths with `os.path.normpath(path)` on Windows
        (mixing forward slashes and backslashes causes `ExportProfile` and
        `ExportNetworkData` to raise `GrpcApiError`), build the nominal
        variation string, and call `osolution.ExportNetworkData`:

        ```python
        path = os.path.normpath(path)
        nominal = " ".join(
            f"{k}='{v}'"
            for k, v in app.available_variations.nominal_variation(
                dependent_params=False
            ).items()
        )
        app.osolution.ExportNetworkData(
            nominal,
            [f"{setup}:{sweep}"],
            3,
            path,
            ["All"],
            renorm,
            z,
            "S",
            -1,
            fmt,  # 0 = MA, 1 = RI, 2 = dB
            15,
            False,
            gamma,
            False,
        )
        ```

    -   AEDT writes `! File: <abs_project_path>` in Touchstone comment headers;
        strip comment lines containing absolute paths or hostnames before
        staging or sharing `.sNp` files.
7.  **Wave Port `renormalize=False` & Terminal reference list**:

    -   In `hfss.wave_port(...)`, `renormalize=True` (default) makes the
        `re(Zo(<port>:1))` report and Touchstone `! Port Impedance` comment show
        the renormalizing impedance (`50.0 Ohm`). Set `renormalize=False` to
        report the true modal characteristic impedance (`68.949 Ohm` vs
        `50.0 Ohm`).
    -   In `Terminal` solution type, pass `reference=[gnd_obj]` to
        `hfss.wave_port` so AEDT creates the terminal (`<name>_T1`); without
        `reference`, PyAEDT creates a terminal-less port (`<name>:1`).
8.  **`Hfss3dLayout` safe EDB import, port properties & nested setup keys
    (`scripts/03_setup/hfss3dlayout_import_setup_sweeps.py`)**:

    -   `Hfss3dLayout.import_edb(aedb_path)` calls
        `oimport_export.ImportEDB("<aedb>/edb.def")` (which opens a new project
        in Desktop named after the `.aedb` stem) and then re-runs
        `self.__init__(project=project_name, design=design_name)` **without**
        `port=desk.port`, which detaches/corrupts `grpc_plugin` if another AEDT
        session is running or collides if the initial loader project shares the
        `.aedb` stem. Instead, open a loader `Hfss3dLayout` with a distinct
        stem, call
        `h0.oimport_export.ImportEDB(os.path.join(aedb_path, "edb.def"))`, and
        bind `h = Hfss3dLayout(project=edb_stem,
        version=os.environ.get("AEDT_VERSION"), non_graphical=True,
        new_desktop=False, port=desk.port)`.
    -   `Hfss3dLayout.excitation_objects` does not exist in newer PyAEDT builds
        (raises `AttributeError`); use `h.port_list` and inspect port properties
        (`Impedance='50'`, `HFSS Type='Gap'`, `Reference='GND:GND:rect__0'`,
        `Orientation='Vertical'`) via
        `h.oeditor.GetProperties("EM Design", f"Excitations:{p}")` and
        `h.oeditor.GetPropertyValue("EM Design", f"Excitations:{p}", prop)`.
    -   3D Layout adaptive setup keys are nested (flat HFSS 3D keys return
        `None`): configure `afd =
        s.props["AdaptiveSettings"]["SingleFrequencyDataList"]["AdaptiveFrequencyData"]`
        (`afd["AdaptiveFrequency"] = "10GHz"`, `afd["MaxDelta"] = "0.02"`,
        `afd["MaxPasses"] = 8`) and
        `s.props["AdaptiveSettings"]["MinPasses"] = 2`,
        `MinConvergedPasses = 2`, `MaxRefinePerPass = 30`, then `s.update()`.
9.  **Q2D conductor assignment, `SolveOnBoundary` roughness, diff pairs,
    Optimetrics, 2D edge mesh & exports
    (`scripts/03_setup/q2d_coupled_roughness_ds_param.py`)**:

    -   `assign_single_signal_line` and `assign_reference_ground` do not exist
        on `Q2d`; pass `[Object3d]` (not string names) to
        `q2d.assign_single_conductor(assignment=[sig_obj], name="SigA",
        conductor_type="SignalLine"|"ReferenceGround",
        solve_option="SolveInside"|"SolveOnBoundary")`.
    -   **Edge roughness requires `solve_option="SolveOnBoundary"`**:
        `solve_option="SolveInside"` (default) solves bulk interior current and
        completely ignores edge `Finite Conductivity` roughness
        ($R_{\text{rough}}/R_{\text{smooth}} = 1.000000$). Set
        `solve_option="SolveOnBoundary"` when using
        `q2d.assign_huray_finitecond_to_edges(assignment=sig.edges,
        radius="0.5um", ratio="$hu_sr", units="um", name="HurayEdges")` or
        `q2d.oboundary.AssignFiniteCond(["NAME:GroisseEdges", "Edges:=", [e.id
        for e in sig.edges], "UseCoating:=", False, "Roughness:=", "1um"])`.
    -   **Differential pairs**: `odesign.GetModule("Solutions").SetDiffPairs`
        raises `GrpcApiError` in 2D Extractor. Instead call
        `q2d.insert_reduced_matrix(operation_name="DiffPair",
        assignment=["SigA", "SigB"], reduced_matrix="DiffMatrix1")` (catching
        the harmless
        `AttributeError: 'Q2d' object has no attribute 'reduced_matrices'` on
        some PyAEDT builds) and query
        `q2d.post.oreportsetup.GetAllQuantities("Matrix", "Sweep", "Setup1 :
        Sweep1", ["Context:=", "DiffMatrix1"])` to discover the auto-generated
        net prefix `Net_<6chars>:df` (`Z0(Net_<id>:df,Net_<id>:df)`).
    -   **2D edge length mesh**:
        `q2d.mesh.assign_length_mesh(assignment=sig.edges,
        inside_selection=True, ...)` returns `None` (`Error in Assignment`)
        because PyAEDT labels integer IDs as `"Faces:="`. Call
        `q2d.omeshmodule.AssignLengthOp(["NAME:EdgeMesh", "RefineInside:=",
        False, "Enabled:=", True, "Edges:=", [e.id for e in sig.edges],
        "RestrictElem:=", False, "NumMaxElem:=", "1000", "RestrictLength:=",
        True, "MaxLength:=", "0.005mm"])` (or pass object names
        `assignment=["Sig"]` to `assign_length_mesh`).
    -   **Optimetrics parametric sweeps**: Do **not** call
        `pset.add_calculation(calculation="R(Sig,Sig)", ...)` (raises
        `GrpcApiError`). Instead set
        `pset.props["ProdOptiSetupDataV2"]["SaveFields"] = True; pset.update();
        pset.analyze()`, then export all variations via
        `q2d.post.create_report(..., variations={"$hu_sr": ["All"], "Freq":
        ["All"]})` + `export_report_to_csv`.
    -   **Matrix & multi-length Touchstone export**: Pass
        `freq=1000000000, freq_unit=None` (Hz) and `problem_type="CG, RL"` to
        `q2d.export_matrix_data`. Omit `analyze=False` on
        `q2d.export_results(...)` (`TypeError` in PyAEDT $\ge 1.5$) and pass a
        separate `export_folder` per length so `<project>_1.s{2*N}p` is not
        overwritten; 4-port `.s4p` port order is
        `[Port1=Near_SigA, Port2=Near_SigB, Port3=Far_SigA, Port4=Far_SigB]`.
        `q2d.export_convergence` writes `<stem>CG<ext>` and `<stem>CGRL<ext>`
        (where `<ext>` follows the `output_file` extension, e.g. `.conv` or
        `.txt`).
10. **Circuit `DEC` sweep & variable-valued passives
    (`scripts/05_export/q2d_matrix_and_circuit_dec_sweep.py`)**:

    -   Logarithmic sweep syntax:
        `setup.props["SweepDefinition"]["Data"] = "DEC 0.1MHz 1000MHz 2000"`
        (`2000` points/decade across 4 decades = `8001` frequency rows).
    -   Assign design variables `c["Lvar"] = "0.5nH"`, `c["Cvar"] = "100nF"` and
        pass `value="Lvar"`, `value="Cvar"` to `create_inductor` /
        `create_capacitor`.
11. **Q3D DC-Only setup & `Matrix` report read-back
    (`scripts/04_solve/q3d_dc_rl_setup_solve_export.py`)**:

    -   `q3d.create_setup(name="DC_Only", capacitance_enabled=False,
        ac_rl_enabled=False, dc_enabled=True)` fuzzy-matches all three
        `*_enabled` kwargs to `'Enabled'`, leaving `"Cap"` and `"AC"` active in
        `setup.props`. Explicitly call `setup.props.pop("Cap", None);
        setup.props.pop("AC", None); setup.update()`.
    -   In Q3D, `available_report_types` is `['Matrix']` (not `'DCR Matrix'`),
        and `design_setups["DC_Only"].default_intrinsics` still contains
        `'Freq'`, which causes `get_solution_data` to return `False` on a
        DC-only setup unless `'Freq'` is popped first:
        `q3d.design_setups["DC_Only"].default_intrinsics.pop("Freq", None)`
        before `q3d.post.get_solution_data(expressions=["DCR(Net:Src,Net:Src)",
        "DCL(Net:Src,Net:Src)"], setup_sweep_name="DC_Only : LastAdaptive",
        report_category="Matrix", context="Original")`.

### 3.2 Additional Verified HFSS Capabilities

-   **Geometry Primitives (`scripts/02_geometry/hfss_geometry_primitives.py`)**:
    `create_box`, `create_cylinder(..., num_sides=0|24)`,
    `create_rectangle(orientation="XY"|"YZ"|"XZ")` (`XZ` sizes are `[dz, dx]`),
    `unite([a, b])`,
    `subtract(blank_list=[target], tool_list=[cutter], keep_originals=True)`,
    `create_polyline` (`PolylineSegment("Line")` +
    `PolylineSegment("AngularArc", ...)` with
    `cover_surface=True, close_surface=True`) + `thicken_sheet` /
    `sweep_along_vector`, `create_air_region(..., is_percentage=False)`,
    `modeler.get_object_faces(name)`, and `validate_full_design()`.
-   **Materials & Roughness
    (`scripts/03_setup/q2d_coupled_roughness_ds_param.py`,
    `scripts/03_setup/hfss_ports_boundaries_setup.py`)**:
    `materials.add_material` with `permittivity`, `dielectric_loss_tangent`, and
    `conductivity`, plus
    `mat.set_djordjevic_sarkar_model(dk=4.0, df=0.02, frequency=1e9)` (or
    dialog-identical `odefinition_manager.EditMaterial` with
    `MatLowLossFreqDepData`). Surface roughness and two-sided sheets via
    `assign_finite_conductivity`:
    -   Huray roughness: `assign_finite_conductivity([face_id],
        material="copper", use_huray=True, radius="0.5um", ratio="2.9",
        name="HURAY")`
    -   Two-sided thin sheet: `assign_finite_conductivity(["SHEET"],
        material="copper", use_thickness=True, thickness="0.018mm",
        is_two_side=True, name="TS")`
    -   Groiss roughness: `assign_finite_conductivity(["OBJ"],
        material="copper", use_huray=False, roughness="1um", name="GROISS")`
        (always pass a unit string `"1um"`, as float `1.0` writes
        `Roughness="1mm"` in `.aedt`).
-   **Lumped RLC & Mesh Refinement
    (`scripts/03_setup/hfss_ports_boundaries_setup.py`)**:
    `assign_lumped_rlc_to_sheet(assignment="RLC", start_point=[0, 2.9, 0.2],
    end_point=[0, 3.1, 0.2], rlc_type="Serial", resistance=25, inductance=1e-9,
    name="RLC1")`, `mesh.assign_skin_depth([face_ids], skin_depth="2um",
    maximum_elements=1000, tri_max_length="0.05mm", layers_number="2",
    name="SKIN")`, and face-ID `AssignLengthOp` via
    `app.omeshmodule.AssignLengthOp(["NAME:LFACE", "RefineInside:=", False,
    "Enabled:=", True, "Faces:=", [fid], "RestrictElem:=", True, "NumMaxElem:=",
    "10000", "RestrictLength:=", True, "MaxLength:=", "0.1mm"])`.
-   **Eigenmode Setup (`scripts/03_setup/hfss_ports_boundaries_setup.py`) &
    Post-Processing (`scripts/05_export/hfss_post_exports.py`)**: Eigenmode
    setup (`MinimumFrequency="2GHz"`, `NumModes=3`, `MaxDeltaFreq=0.5`,
    `ConvergeOnRealFreq=True`) exports natural resonant frequencies via
    `report_category="Eigenmode Parameters"`, `expressions=["re(Mode(1))"]`,
    `primary_sweep_variable=<design_variable>` (the `Q(Mode(1))` column is
    absent for a lossless PEC cavity); select stored-energy mode for field plots
    via `app.edit_sources({"1": "0Joules", "2": "1Joules", "3": "0Joules"},
    eigenmode_stored_energy=True)`. Native step TDR exports via
    `post.create_report(expressions=["TDRZt(P1_T1)"], setup_sweep_name="S :
    TDRSW", domain="Time", primary_sweep_variable="Time",
    report_category="Terminal Solution Data", plot_name="TDR")` and
    `post.oreportsetup.ChangeProperty(["NAME:AllTabs", ["NAME:TimeWindowing",
    ["NAME:PropServers", "TDR:TimeWindowing"], ["NAME:ChangedProps",
    ["NAME:Step/Impulse Rise Time", "Value:=", "40ps"], ["NAME:Step Time",
    "Value:=", "3.333333ps"], ["NAME:Maximum Time", "Value:=", "400ps"]]]])`.
    Far-field directivity and antenna parameters export after
    `app.insert_infinite_sphere(name="FF", ...)` via
    `report_category="Far Fields"` (`expressions=["DirTotal"]`,
    `variations={"Freq": ["10GHz"], "Phi": ["0deg"], "Theta": ["All"]}`,
    `primary_sweep_variable="Theta"`, `context="FF"`) and
    `report_category="Antenna Parameters"` (`context="FF"`, where `"FF"` is the
    infinite-sphere name).
-   **Single-Design & Multi-Design Batch Solve
    (`scripts/04_solve/aedt_batchsolve_designs.py`)**: Run `ansysedt.exe -ng
    -LogFile <log> -batchsolve <DesignName>:Nominal -machinelist
    list=localhost:1:4 <project.aedt>` to solve one specific design in a
    multi-design `.aedt` file, or omit `<DesignName>:Nominal` to solve all
    designs sequentially (`<DesignName>:Nominal:<SetupName>` is UNVERIFIED: not
    run in the L2 campaign).

### 3.3 Additional Verified PyAEDT & Native API Methods

Language / Module                       | Method                                                                                                                                                                                              | Purpose
:-------------------------------------- | :-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :------
Python (`atexit` + `PyAEDT`)            | `import atexit; atexit._clear()` after `Hfss`/`Q2d`/`Q3d`/`Circuit(..., new_desktop=False, aedt_process_id=pid, close_on_exit=False)`                                                               | Keep an attached interactive AEDT GUI open when the helper Python process exits
Python (`PyAEDT Circuit.modeler`)       | `cir.modeler.schematic.create_touchstone_component(model_name)` + `cir.modeler.schematic.create_interface_port(name="Port1", location=pin.location, angle=0\|180)`                                  | Place `.sNp` subcircuits with explicit `Port1..PortN` port names instead of `AddPinIPorts` internal pin labels
Python (`AEDT Native ReportSetup`)      | `odesign.GetModule("ReportSetup").AddCartesianXMarker(plot_name, marker_name, x_base_float)` / `AddCartesianYMarker(plot_name, marker_name, y_float)`                                               | Add named X/Y markers on 2D Cartesian reports directly (bypasses PyAEDT `add_cartesian_*_marker` returning `""` when `name` is passed)
Python (`AEDT Native oDesign` on `Q2d`) | `q2d.odesign.ExportNetworkData(variation_str, "<Setup>:<Sweep>", out_path, matrix_name, z0_ohm, freq_hz_list, "MagPhase"\|"RealImag"\|"dBPhase", "<length>", 0)`                                    | Export multi-frequency Touchstone `.sNp` scaled to a target line length from a solved 2D sweep (even when `q2d.setups[0].sweeps` is empty)
Python (`AEDT Native BoundarySetup`)    | `q2d.oboundary.AssignSingleReferenceGround(["NAME:<name>", "Objects:=", obj_names, "SolveOption:=", "SolveInside"\|"SolveOnBoundary", "Thickness:=", "-1000mm"])`                                   | Create or restore a 2D reference-ground conductor boundary from object names
Python (`AEDT Native BoundarySetup`)    | `q2d.oboundary.EditFiniteCond(bound_name, ["NAME:" + bound_name, "Edges:=", edge_ids, "UseCoating:=", False, "Roughness:=", "<rq>", "Radius:=", "<r>", "Ratio:=", "<sr>", "ModelType:=", "Huray"])` | Update Huray surface-roughness parameters in place on an existing 2D edge `FiniteCond` boundary
Python (`PyAEDT Object3d`)              | `obj.material_appearance = False; obj.color = (r, g, b); obj.transparency = alpha`                                                                                                                  | Override `UseMaterialAppearance` and refresh viewport RGB color/transparency after changing `obj.material_name`
Python (`PyAEDT SweepMatrix`)           | `sweep.add_subrange(range_type, start, stop=None, count=None, unit="GHz", save_single_fields=False, clear=False)`                                                                                   | Configure Q2D/Q3D frequency subranges (`"LinearStep"` or `"LinearCount"` when `clear=True`, `"SinglePoints"` when `clear=False`)
Python (`PyAEDT Q2d`)                   | `q2d.assign_single_conductor(assignment=[obj], name=..., conductor_type="SignalLine"\|"ReferenceGround", solve_option="SolveInside"\|"SolveOnBoundary", units=q2d.modeler.model_units)`             | Assign 2D signal or reference-ground conductors matching active model units
Python (`PyAEDT Q2d`)                   | `q2d._create_boundary(name, {"Edges": edge_ids, "UseCoating": False, "Roughness": "<rq_with_unit>"}, "Finite Conductivity")`                                                                        | Assign Hammerstad-Jensen RMS surface roughness on 2D conductor boundary edges
Python (`Win32 ctypes.windll.user32`)   | Separate 64-bit `pythonw.exe` helper calling `user32.ShowWindow(hwnd, 9)` (`IsIconic`) and `user32.SendMessageTimeoutW(hwnd, 0x000D, ...)` via `WINFUNCTYPE(c_bool, c_size_t, c_size_t)`            | Pump the graphical AEDT MFC UI event loop during `analyze_setup()` when the Windows desktop is locked or minimized (instantiate designs directly instead of `duplicate_design`)

--------------------------------------------------------------------------------

## 4. Upstream Open-Source PyAEDT Repository (`ansys/pyaedt`)

-   **Upstream Repository**: `https://github.com/ansys/pyaedt` (Python, `MIT`,
    405 stars, pushed 2026-10, usage tag: `REFERENCE`).
-   **Version Pinning & Signature Drift Rule**: Upstream `main` evolves rapidly
    across minor releases (for example, `q2d.export_results(analyze=False)`
    raises `TypeError`, `Hfss3dLayout.excitation_objects` was removed in newer
    builds, and `Q2d.reduced_matrices` raises `AttributeError` in earlier
    builds). Always inspect the active environment's installed version at
    runtime (`import ansys.aedt.core; print(ansys.aedt.core.__version__)`) in
    the active AEDT Python environment and prefer the verified signatures in
    Section 3 above over unverified upstream examples.

### 3.4 Full 26-Tool `ansys-simulation` Registry

<!-- mdformat off(keep compact 26-tool table rows) -->

| Layer | Tool Name | Live AEDT? | Annotation |
| :--- | :--- | :--- | :--- |
| **Knowledge & Env** | `search_ansys_api` | No | `readOnly` |
| **Knowledge & Env** | `get_ansys_api_detail` | No | `readOnly` |
| **Knowledge & Env** | `recommend_control_path` | No | `readOnly` |
| **Knowledge & Env** | `describe_environment` | No | `readOnly` |
| **Headless EDB** | `inspect_edb` | No (PyEDB worker) | `readOnly` |
| **Session & Broker** | `list_aedt_sessions` | No (OS scan) | `readOnly` |
| **Session & Broker** | `launch_aedt` | Spawns session | `launch` |
| **Session & Broker** | `check_aedt_connection` | Yes (`pid`/`port`) | `readOnly` |
| **Session & Broker** | `release_connection` | Yes (`pid`/`port`) | `safeIdempotent` |
| **Project & Design** | `get_project_info` | Yes (`pid`/`port`) | `readOnly` |
| **Project & Design** | `open_project` | Yes (`pid`/`port`) | `safeMutate` |
| **Project & Design** | `create_design` | Yes (all solvers) | `safeMutate` |
| **Project & Design** | `create_hfss_design` | Yes (HFSS alias) | `safeMutate` |
| **Project & Design** | `import_edb` | Yes (`Hfss3dLayout`) | `safeMutate` |
| **Project & Design** | `save_project` | Yes (`pid`/`port`) | `safeIdempotent` |
| **Project & Design** | `close_projects` | Yes (named list) | `safeIdempotent` |
| **Project & Design** | `archive_project` | Yes (`.aedtz`) | `safeIdempotent` |
| **Setup & Solve** | `list_setups` | Yes (`pid`/`port`) | `readOnly` |
| **Setup & Solve** | `create_setup` | Yes (`pid`/`port`) | `safeMutate` |
| **Setup & Solve** | `add_sweep` | Yes (`pid`/`port`) | `safeMutate` |
| **Setup & Solve** | `start_analysis` | Yes (`pid`/`port`) | `safeMutate` |
| **Setup & Solve** | `get_analysis_status` | Yes (`pid`/`port`) | `readOnly` |
| **Export & Capture** | `export_touchstone` | Yes (`.sNp`) | `safeIdempotent` |
| **Export & Capture** | `export_report_data` | Yes (CSV/data) | `safeIdempotent` |
| **Export & Capture** | `export_image` | Yes (PNG/JPG) | `safeIdempotent` |
| **Guarded Long-Tail** | `execute_pyaedt` | `dry_run=True`: No; `False`: Yes | `guardedExec` |

<!-- mdformat on -->
