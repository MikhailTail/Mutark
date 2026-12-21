---
name: ansys-simulation
description: Automates Ansys HFSS, HFSS 3D Layout, SIwave, Q3D, Q2D, Maxwell, Circuit/Nexxim, Icepak, Mechanical, Twin Builder, and EMIT via PyAEDT, PyEDB, COM, MCP. Use when building 3D/PCB models, editing EDB boards, or extracting S-parameters/RLCG/DCIR. Don't use for Sigrity (use sigrity-simulation), ADS (use ads-simulation), or CST (use cst-simulation).
metadata:
  icon: ⚡
  logo: assets/logo.png
  publisher: google
---

> **Bundled CAD Plugin Note:** Standalone EM MCP server scripts (`scripts/mcp/*`, `scripts/setup_*_mcp.py`, `scripts/solver_progress.py`, `scripts/build_control_paths.py`) are omitted from this consolidated archive because the `cad` plugin runs a single unified MCP server. Use the bundled `cad` MCP tools, `scripts/query_*_api.py` (backed by shared `em_tool_router/scripts/search_core.py`), and `scripts/0*` workflow templates.

# Ansys Electronics Desktop (AEDT) & PyEDB Automation (`ansys-simulation`)

This skill automates **Ansys Electronics Desktop (AEDT)** (targeting the
installed release, detected at runtime) and **PyEDB** across **HFSS 3D**, **HFSS
3D Layout**, **SIwave**, **Q3D Extractor**, **Q2D Extractor**, **Maxwell
3D/2D**, **Circuit (Nexxim)**, **Icepak**, **Mechanical**, **Twin Builder**,
**EMIT**, **`.NET` `Ansys.Ansoft.Edb`**, native **COM**, and **MCP
(`ansys-simulation`)**.

-   **Modern Import Path**: Always use `from ansys.aedt.core import Hfss,
    Hfss3dLayout, Q3d, Q2d, Maxwell3d, Maxwell2d, Circuit, Icepak, Mechanical,
    TwinBuilder, Emit, Desktop` (PyAEDT $\ge 0.21$) and `from pyedb import Edb`
    (PyEDB $\ge 0.76$).
-   **Reference & Routing Index**: Consult Section 7 (`References`) for all
    solver guides and core API catalogs, and `references/control_paths.json`
    (via `recommend_control_path` or `scripts/mcp/knowledge.py`) for structured
    task routing and platform trap rules.

--------------------------------------------------------------------------------

## Hard Guardrails (3 Mandatory Rules)

1.  **Route First, Then Use Verbatim Catalog Signatures**: Call
    `recommend_control_path` (or
    `python3 scripts/mcp/knowledge.py --recommend "<task>"`) first to select the
    ranked automation layer (`mcp_tool`, `script`, `dotnet_edb`, `pyedb`,
    `pyaedt`, `cli`, `siwave_cmd`, `com`) and surface platform or scale traps.
    Every PyAEDT method, PyEDB method, `.NET` `Ansys.Ansoft.Edb` call, native
    COM method (`oDesktop`, `oDesign`, `oEditor`, `oModule`), SIwave `Scr*`
    command, CLI flag, or `ansys-simulation` MCP tool signature MUST come
    verbatim from two-stage catalog lookup — (a)
    `search_ansys_api(query, limit=8)` (CLI:
    `scripts/query_ansys_api.py --search ... --json`, or
    `search_eda_api(vendor="ansys")`), (b) pick `id` and call
    `get_ansys_api_detail(ids)` for untruncated signatures, `card_members`,
    `family_members`, and `reference_files` (check refs if `truncated=true`),
    (c) respect `no_confident_match=true` — or the **Quick Start: Ansys Task &
    API Matrix** below; never write or guess signatures from memory. Never mix
    HFSS 3D `Hfss.wave_port` or `Hfss.lumped_port` into `Hfss3dLayout` designs
    (always use `Hfss3dLayout.create_edge_port`,
    `Hfss3dLayout.create_wave_port`, `Hfss3dLayout.create_coax_port`, or
    `Hfss3dLayout.create_ports_by_nets`).
2.  **Never Invent Missing Signatures**: If `scripts/query_ansys_api.py` returns
    zero matches (or only fuzzy neighbors without the requested symbol), combine
    all broadened fallback keywords into a **single** regex follow-up call
    (e.g., `python3 scripts/query_ansys_api.py --layer pyaedt --solver maxwell
    --search "assign_current|assign_winding|eddy_effects"`) and **stop querying
    immediately** after that call — never chain multiple sequential retries. If
    still not found (or `no_confident_match=true`), explicitly state that the
    method is not in the `20,200+`-entry Ansys catalog and ask the user for
    vendor documentation rather than guessing or fabricating method or parameter
    names.
3.  **Direct Execution Over Speculative Exploration**: When a task matches a row
    in the **Quick Start: Ansys Task & API Matrix**, open the listed verified
    script and invoke the listed API or CLI directly (and if workspace log or
    export files are present, inspect them directly via `read_file`) — do not
    run `code_search`, `cs`, or directory walks to rediscover existing scripts
    or documentation.

--------------------------------------------------------------------------------

## Quick Start: Ansys Task & API Matrix

<!-- mdformat off(keep single-line Quick Start matrix rows) -->

| Task Category | Primary Ansys APIs (Verbatim Catalog Signatures) | `--layer` / `--solver` Filter | Reference File | Verified Script |
| :--- | :--- | :--- | :--- | :--- |
| **01. Session, Launch & Live MCP** | `Desktop`, `launch_aedt`, `check_aedt_connection`, `list_aedt_sessions`, `release_connection`, `oDesktop.OpenProject` | `--layer pyaedt` / `--layer mcp` / `--layer com` | [pyaedt_desktop_and_modeler_core_api.md](references/pyaedt_desktop_and_modeler_core_api.md), `aedt_native_com_batch_and_mcp_api_catalog.md` | [aedt_attach_schematic_printwindow.py](scripts/06_capture/aedt_attach_schematic_printwindow.py) |
| **02. 3D Geometry & Booleans** | `Modeler3D.create_box`, `Modeler3D.create_cylinder`, `Modeler3D.unite`, `Modeler3D.subtract`, `Object3d.sweep_along_path`, `GeometryModeler.create_air_region` | `--layer pyaedt --solver common` | [pyaedt_desktop_and_modeler_core_api.md](references/pyaedt_desktop_and_modeler_core_api.md) | [hfss_geometry_primitives.py](scripts/02_geometry/hfss_geometry_primitives.py) |
| **02. 3D Layout & EDB Import** | `Hfss3dLayout`, `oDesktop.ImportEDB`, `Hfss3dLayout.edit_hfss_extents`, `anstranslator <input.brd_or_mcm_or_tgz> <output.aedb> [-l <log.txt>]` | `--solver hfss3dlayout` / `--layer cli --solver edb` | [pyaedt_hfss3dlayout_core_api.md](references/pyaedt_hfss3dlayout_core_api.md) | [hfss3dlayout_import_setup_sweeps.py](scripts/03_setup/hfss3dlayout_import_setup_sweeps.py) |
| **02. Stackup, Cutout & Config (PyEDB gRPC)** | `Edb`, `Stackup.add_layer`, `Edb.cutout`, `Cell.cutout`, `Configuration.load`, `Material.set_djordjevic_sarkar_model` | `--layer pyedb --solver edb` | [pyedb_core_api.md](references/pyedb_core_api.md), [pyedb_and_dotnet_edb_api.md](references/pyedb_and_dotnet_edb_api.md) | [pyedb_stackup_ports_extents.py](scripts/02_geometry/pyedb_stackup_ports_extents.py) |
| **02. Full-Board Bulk PCB Build (`.NET` EDB)** | `Database.Open`, `Path.Create`, `Polygon.Create`, `Primitive.AddVoid`, `PadstackInstance.Create` (`Edb(..., grpc=False)`, `core = edb._edb`) | `--layer dotnet_edb --solver edb` | [pyedb_and_dotnet_edb_api.md](references/pyedb_and_dotnet_edb_api.md) | [pyedb_stackup_ports_extents.py](scripts/02_geometry/pyedb_stackup_ports_extents.py) |
| **03. Ports & Excitations (Per Solver)** | HFSS 3D: `Hfss.wave_port`, `Hfss.lumped_port`, `oModule.AssignWavePort`; 3D Layout (never `Hfss.wave_port`): `Hfss3dLayout.create_edge_port`, `Hfss3dLayout.create_wave_port`, `Hfss3dLayout.create_coax_port`, `Hfss3dLayout.create_ports_by_nets`; PyEDB: `SourceExcitation.create_edge_port_vertical`, `SourceExcitation.create_port` | `--solver hfss` vs `--solver hfss3dlayout` vs `--layer pyedb` | [pyaedt_hfss_setups_and_post_core_api.md](references/pyaedt_hfss_setups_and_post_core_api.md), [pyaedt_hfss3dlayout_core_api.md](references/pyaedt_hfss3dlayout_core_api.md), [pyedb_ports_components_and_setups_core_api.md](references/pyedb_ports_components_and_setups_core_api.md) | [hfss_ports_boundaries_setup.py](scripts/03_setup/hfss_ports_boundaries_setup.py), [hfss3dlayout_import_setup_sweeps.py](scripts/03_setup/hfss3dlayout_import_setup_sweeps.py) |
| **03. Boundaries, Roughness & Mesh** | `Hfss.assign_radiation_boundary_to_faces`, `Hfss.assign_perfecte_to_sheets`, `Hfss.assign_finite_conductivity`, `Q2d.assign_huray_finitecond_to_edges`, `Mesh.assign_length_mesh`, `Mesh.assign_skin_depth` | `--layer pyaedt --solver hfss` / `--solver common` | [pyaedt_hfss_setups_and_post_core_api.md](references/pyaedt_hfss_setups_and_post_core_api.md), [pyaedt_desktop_and_modeler_core_api.md](references/pyaedt_desktop_and_modeler_core_api.md) | [hfss_ports_boundaries_setup.py](scripts/03_setup/hfss_ports_boundaries_setup.py), [aedt_explicit_metal.py](scripts/03_setup/aedt_explicit_metal.py) |
| **03. Adaptive Setups & Sweeps** | `Hfss.create_setup`, `SetupHFSS.create_frequency_sweep`, `Hfss3dLayout.create_setup`, `Setup3DLayout.add_sweep`, `Hfss3dLayout.create_linear_count_sweep`, `oModule.InsertSetup` | `--layer pyaedt` / `--layer com` | [pyaedt_hfss_setups_and_post_core_api.md](references/pyaedt_hfss_setups_and_post_core_api.md), [pyaedt_hfss3dlayout_core_api.md](references/pyaedt_hfss3dlayout_core_api.md) | [hfss_ports_boundaries_setup.py](scripts/03_setup/hfss_ports_boundaries_setup.py), [hfss3dlayout_import_setup_sweeps.py](scripts/03_setup/hfss3dlayout_import_setup_sweeps.py) |
| **04. Batch Solve CLI** | `ansysedt -BatchSolve <DesignName>:Nominal <project.aedt>`, `ansysedt -Monitor -ng -batchsolve <project.aedt>`, `ansysedt -Ng -RunScriptAndExit`, `siwave_ng <project.siw> <script.scr> [-batchoptions ...]` | `--layer cli` (`--solver common` / `--solver siwave`) | `aedt_native_com_batch_and_mcp_api_catalog.md` | [aedt_batchsolve_designs.py](scripts/04_solve/aedt_batchsolve_designs.py) |
| **04. SIwave DCIR & SYZ Extraction** | `Siwave.add_siwave_dc_analysis`, `Siwave.add_siwave_syz_analysis`, `Edb.export_siwave_dc_results`, `oDoc.ScrRunDcSimulation`, `oDoc.ScrRunSyzParameterSimulation`, `oDoc.ScrExportDcSimReport`, `oDoc.ScrExportToTouchstone` | `--layer pyedb` / `--layer siwave_cmd --solver siwave` | [pyedb_ports_components_and_setups_core_api.md](references/pyedb_ports_components_and_setups_core_api.md), `aedt_native_com_batch_and_mcp_api_catalog.md` | [pyedb_siwave_dcir_syz_workflow.py](scripts/04_solve/pyedb_siwave_dcir_syz_workflow.py) |
| **04. Q3D & Q2D RLCG Matrices** | `Q3d.auto_identify_nets`, `Q3d.assign_net`, `Q3d.export_matrix_data`, `Q3d.export_equivalent_circuit`, `Q2d.assign_single_conductor`, `Q2d.insert_reduced_matrix`, `Q2d.export_matrix_data` | `--layer pyaedt --solver q3d` / `--solver q2d` | [q3d_and_q2d_extractor_api.md](references/q3d_and_q2d_extractor_api.md), [pyaedt_multiphysics_and_circuit_core_api.md](references/pyaedt_multiphysics_and_circuit_core_api.md) | [q3d_dc_rl_setup_solve_export.py](scripts/04_solve/q3d_dc_rl_setup_solve_export.py), [q2d_coupled_roughness_ds_param.py](scripts/03_setup/q2d_coupled_roughness_ds_param.py) |
| **04. Maxwell 3D/2D Magnetics** | `Maxwell3d.assign_current` (direct terminal excitation), `Maxwell3d.assign_coil` + `Maxwell3d.assign_winding` + `Maxwell3d.add_winding_coils` (always show both `Maxwell3d.assign_current` and `Maxwell3d.assign_winding` for coil/winding setups), `Maxwell3d.eddy_effects_on`, `Maxwell3d.assign_matrix`, `Maxwell3d.create_setup`, `Maxwell2d.eddy_effects_on` | `--layer pyaedt --solver maxwell` | [pyaedt_multiphysics_and_circuit_core_api.md](references/pyaedt_multiphysics_and_circuit_core_api.md) | [aedt_batchsolve_designs.py](scripts/04_solve/aedt_batchsolve_designs.py) |
| **04. Icepak Electro-Thermal** | `Icepak.assign_em_losses`, `Icepak.assign_2way_coupling`, `Icepak.assign_grille`, `Icepak.create_fan`, `Icepak.create_setup` | `--layer pyaedt --solver icepak` | [pyaedt_multiphysics_and_circuit_core_api.md](references/pyaedt_multiphysics_and_circuit_core_api.md) | [aedt_batchsolve_designs.py](scripts/04_solve/aedt_batchsolve_designs.py) |
| **04. Circuit (Nexxim) Schematics** | `Circuit.create_setup`, `NexximComponents.create_interface_port`, `NexximComponents.create_resistor`, `CircuitComponents.create_touchstone_component`, `CircuitComponents.create_wire`, `NexximComponents.create_gnd`, `Circuit.push_excitations` | `--layer pyaedt --solver circuit` | [aedt_solvers_circuit_and_mcp.md](references/aedt_solvers_circuit_and_mcp.md), [pyaedt_multiphysics_and_circuit_core_api.md](references/pyaedt_multiphysics_and_circuit_core_api.md) | [circuit_terminated_lines_lna.py](scripts/04_solve/circuit_terminated_lines_lna.py), [q2d_matrix_and_circuit_dec_sweep.py](scripts/05_export/q2d_matrix_and_circuit_dec_sweep.py) |
| **05. Export Touchstone & Reports** | `Hfss.export_touchstone`, `Hfss3dLayout.export_touchstone`, `oModule.ExportNetworkData`, `CommonSetup.create_report`, `CommonSetup.get_solution_data`, `oModule.CheckPassivity` | `--layer pyaedt` / `--layer com` | [pyaedt_hfss_setups_and_post_core_api.md](references/pyaedt_hfss_setups_and_post_core_api.md), `aedt_native_com_batch_and_mcp_api_catalog.md` | [hfss_post_exports.py](scripts/05_export/hfss_post_exports.py) |
| **06. Viewport & Report Capture** | `PostProcessor3D.export_model_picture`, `PostProcessor3DLayout.export_model_picture`, `oEditor.ZoomToFit`, `oEditor.ExportModelImageToFile`, `oModule.ExportImageToFile` | `--layer pyaedt` / `--layer com` | [pyaedt_hfss_setups_and_post_core_api.md](references/pyaedt_hfss_setups_and_post_core_api.md), `aedt_native_com_batch_and_mcp_api_catalog.md` | [aedt_attach_schematic_printwindow.py](scripts/06_capture/aedt_attach_schematic_printwindow.py), [aedt_circuit_open_and_capture.py](scripts/06_capture/aedt_circuit_open_and_capture.py) |
| **07. Project Save & Archive** | `Design.save_project`, `Design.archive_project`, `Circuit.archive_project`, `Hfss3dLayout.archive_project` | `--layer pyaedt --solver common` | [pyaedt_desktop_and_modeler_core_api.md](references/pyaedt_desktop_and_modeler_core_api.md) | [hfss_post_exports.py](scripts/05_export/hfss_post_exports.py), [q3d_dc_rl_setup_solve_export.py](scripts/04_solve/q3d_dc_rl_setup_solve_export.py) |
| **08. Non-EM Lines (Mechanical, Twin Builder, EMIT)** | `Mechanical.assign_fixed_support`, `Mechanical.assign_thermal_map`, `Mechanical.assign_uniform_convection`, `TwinBuilder.create_schematic_from_netlist`, `TwinBuilder.create_setup`, `Emit.import_dataset1d`, `Emit.couplings` | `--solver mechanical` / `--solver twinbuilder` / `--solver emit` | [pyaedt_multiphysics_and_circuit_core_api.md](references/pyaedt_multiphysics_and_circuit_core_api.md), [pyaedt_desktop_and_modeler_core_api.md](references/pyaedt_desktop_and_modeler_core_api.md) | [query_ansys_api.py](scripts/query_ansys_api.py) |

<!-- mdformat on -->

> [!TIP] **Instant 20,200+-Entry Ansys API Search (`scripts/query_ansys_api.py`
> & `search_ansys_api` / `get_ansys_api_detail`)**: Look up any of the `20,200+`
> Schema 1.4 Ansys signatures across all 7 layers (`pyaedt`, `pyedb`,
> `dotnet_edb`, `com`, `siwave_cmd`, `cli`, `mcp`) and 14 solvers (`hfss`,
> `hfss3dlayout`, `q3d`, `q2d`, `maxwell`, `circuit`, `icepak`, `siwave`, `edb`,
> `emit`, `twinbuilder`, `mechanical`, `rmxprt`, `common`) via
> `recommend_control_path` / `search_ansys_api`,
> `search_eda_api(vendor="ansys")`, or stdlib CLI (`< 0.25 s`):
>
> ```bash
> python3 scripts/mcp/knowledge.py --recommend "Q3D DC resistance solve" --os linux --solver q3d --json
> python3 scripts/query_ansys_api.py --layer pyaedt --solver hfss3dlayout --search "create_edge_port|create_wave_port"
> python3 scripts/query_ansys_api.py --layer dotnet_edb --search "Path.Create|Polygon.Create|PadstackInstance.Create" --json
> ```

--------------------------------------------------------------------------------

## 1. Solver Selection & Numerical Defaults

<!-- mdformat off(keep compact solver table) -->

| Solver | Formulation | Primary Use Cases | Numerical Defaults |
| :--- | :--- | :--- | :--- |
| **HFSS 3D** | Full-wave 3D tetrahedral FEM | Connectors, BGA transitions, twin-ax cables, antennas, cavities | $\Delta S = 0.01$ (30% refine), adaptive at $f_{\max}$ |
| **HFSS 3D Layout** | 2.5D/3D hybrid layer-aware FEM | PCB/PKG channels, wideband PDN S-parameters | Cutout first; Direct MUMPS; $\Delta S = 0.02$ (20%) |
| **Q3D Extractor** | Quasi-static 3D MoM / FEM | Package leads, vias, busbar DC/AC $R(f), L(f), C(f), G(f)$ | Length $L < \lambda / 10$ at $f_{\max}$ |
| **Q2D Extractor** | 2D quasi-static cross-section FEM | Microstrip, stripline, CPW per-unit-length RLCG | SignalLine + ReferenceGround, $300\%$ padding |
| **Maxwell 3D/2D** | Low-frequency eddy-current / transient FEM | Inductor core saturation, magnetic shielding, eddy currents | DC to tens of MHz |
| **Circuit (Nexxim)** | SPICE / Harmonic Balance / Fast Eye / AMI | RLC schematics, LNA, TDR/TDT, IBIS-AMI | `.cir` netlist, `NexximLNA`, `NexximTransient` |
| **Live MCP (`ansys-simulation`)** | Dual-mode (`FastMCP` / stdlib) worker bridge | Explicit `pid`/`port` attach, setup/solve/export, `execute_pyaedt` | Safe detach via `release_connection` |

<!-- mdformat on -->

--------------------------------------------------------------------------------

## 2. 3D & 2D Parametric Geometry Construction

### 2.1 Design Variables & Boolean Hygiene

Always define dimensions in the design variable manager rather than hardcoding
numbers:

```python
app["w_trace"] = "0.35mm"
app["t_cu"] = "0.035mm"
app["h_sub"] = "0.20mm"
```

When uniting or subtracting solids:

-   `keep_originals=False` in `modeler.unite(assignment=[obj1, obj2])`.
-   `keep_originals=True` in `modeler.subtract(blank_list=[target],
    tool_list=[cutter], keep_originals=True)`.
-   Verify solid volume against closed-form analytic equations
    (`abs(obj.volume - expected) / expected < 0.001`).

### 2.2 Excitations (Ports) & Boundaries

-   **Wave Port (HFSS 3D)**: External boundary cross-section. For microstrip:
    width $\ge 5 \sim 10 \times W$, height $\ge 4 \sim 5 \times H$, bottom edge
    flush with ground plane.
-   **Lumped Port (HFSS 3D)**: Internal sheet bridged between signal trace and
    reference ground ($L < \lambda / 10$).
-   **2D Conductor Assignment (Q2D)**: Pass `[Object3d]` instances (not string
    names), and use `solve_option="SolveOnBoundary"` whenever edge roughness
    (`assign_huray_finitecond_to_edges` or `oboundary.AssignFiniteCond`) is
    applied (`solve_option="SolveInside"` ignores edge roughness):

    ```python
    q2d.assign_single_conductor(
        assignment=[sig_rect],
        name="Signal",
        conductor_type="SignalLine",
        solve_option="SolveOnBoundary",  # or "SolveInside" for smooth bulk
    )
    q2d.assign_single_conductor(
        assignment=[gnd_rect],
        name="Ground",
        conductor_type="ReferenceGround",
        solve_option="SolveOnBoundary",
    )
    ```

### 2.3 Adaptive Convergence & Frequency Sweep Setup

When setting up HFSS 3D adaptive convergence and frequency sweeps:

-   **Adaptive Frequency**: Set at the maximum frequency of interest $f_{\max}$.
-   **Adaptive Convergence**: Set `Max Delta S = 0.01` (30% mesh refinement per
    pass) for standard models or `0.02` (20% refinement) for large/dense models.
-   **Frequency Sweep**: Use **`Interpolating`** sweep with
    **`enforce_passivity=True`** (passivity enforcement) for fast, causal
    broadband S-parameter extraction.

### 2.4 Non-Graphical Model Picture Export

> [!TIP] In current PyAEDT releases, **`post.export_model_picture()` runs
> natively on Linux in non-graphical mode**:

```python
app.post.export_model_picture(
    full_name="/tmp/model_screenshot.png",
    orientation="isometric",  # or "top", "front"
    show_grid=False,
    show_ruler=True,
)
```

If the export fails on older PyAEDT builds, export from a graphical session
instead (Section 5 of
[q3d_and_q2d_extractor_api.md](references/q3d_and_q2d_extractor_api.md)).


--------------------------------------------------------------------------------

## 3. Circuit (Nexxim) Automation

Instantiate `Circuit(..., version=os.environ.get("AEDT_VERSION"),
non_graphical=True, new_desktop=True, remove_lock=True)`, place components
(`create_resistor`, `create_touchstone_component`, `create_interface_port`),
wire pin coordinates (`create_wire`), and configure `NexximLNA` /
`NexximTransient` setups (`setup.props["Start" | "Stop" | "LinearStep"]`,
`setup.update()`, `cir.save_project()`; full schematic/netlist snippets in
Section 1 of
[aedt_solvers_circuit_and_mcp.md](references/aedt_solvers_circuit_and_mcp.md)).

> [!WARNING] **Linux MainWin Trap**: The Linux `nexxim.exe` solver engine is
> wrapped with MainWin and segfaults under modern Linux environments
> (`glibc 2.38+`). Save the `.aedt` project and run the solve on Windows via
> `ansysedt.exe -ng -batchsolve`.


--------------------------------------------------------------------------------

## 4. PyEDB Synthetic Boards & Pitfall Avoidance

When generating or editing PCB databases with PyEDB:

1.  Always open databases sequentially, protected by an exclusive file lock
    (Trap #1).
2.  Never call `components.set_solder_ball()` on gRPC (silent no-op); use
    `edb.configuration.load(..., apply_file=False)` and
    `edb.configuration.run()` with `solder_ball_properties` (Trap #2).
3.  Check for duplicate `(component, net)` endpoints and duplicate terminal
    names before creating ports: duplicate `(component, net)` endpoints or
    duplicate terminal names cause EDB to return a null `Term` object when
    configuring the terminal, throwing
    `Illegal operation on a null Term object`; verify created terminals via
    before/after set differences on `set(edb.terminals.keys())` (Trap #3).
4.  Run ROI cutout **before** stackup edits on large boards (Trap #7).
5.  Always verify layer materials exist in `edb.materials` before assigning them
    (Trap #5).
6.  **Full-Board Pure-API Construction (`requires_live_session=False`)**:
    High-level `edb.modeler.create_trace()` and `edb.padstacks.place()` stall
    ($O(N^2)$) above 5,000 primitives (and on `100,000+`-primitive synthetic or
    `.brd` $\to$ `.aedb` rebuilds). Open headlessly with `Edb(..., grpc=False)`
    and call `.NET` `Ansys.Ansoft.Edb` via `core = edb._edb` (`Database.Open`,
    `Path.Create`, `Polygon.Create` + `Primitive.AddVoid`,
    `PadstackInstance.Create`, and `PointData(Value(h_m))` arc sagitta with
    explicit closing `p0`). See Section 3 of
    [pyedb_and_dotnet_edb_api.md](references/pyedb_and_dotnet_edb_api.md).
7.  **`Hfss3dLayout` Styling, Parity & Crash Resume**: Style stackup layers via
    `lyr.update_stackup_layer()` + `h3d.oeditor.ExportImage(path, 2400, 1800)`;
    match rectangular cutout extent, roughness surfaces, off-channel RLC
    disabling, and port order when cross-validating against `Clarity3DLayout`
    (Section 4.1 of
    [pyedb_and_dotnet_edb_api.md](references/pyedb_and_dotnet_edb_api.md)); with
    `SaveFields=False`, verify `Deembed(<port>=...)` +
    `Interpolating sweep converged` and clear dead-PID `.aedt.lock`/`.semaphore`
    files before resume.

--------------------------------------------------------------------------------

## 5. MCP First (`ansys-simulation`), Script Fallback

Prefer the **`ansys-simulation`** MCP server (see Section 2 of
[aedt_solvers_circuit_and_mcp.md](references/aedt_solvers_circuit_and_mcp.md)
for legacy config migration and Linux `ANSYSEM_ROOT261` / `AEDT_INSTALL_DIR`,
`ANS_IGNOREOS`, `ANS_NODEPCHECK`, and `LD_PRELOAD` `libX11.so.6` overrides) when
loaded, and fall back seamlessly to the stdlib CLIs and verified scripts when it
is not.

-   **(a) Self-Service Setup & Day-0 Fallback**:
    `launch_ansys_simulation_mcp.py` uses `FastMCP` when `mcp` is installed and
    falls back on Day 0 to the zero-dependency stdlib JSON-RPC 2.0 server
    (`stdlib_mcp.py`) while running `pyaedt`/`pyedb` in an isolated worker
    Python. One-line AI setup prompt: `Run setup_ansys_mcp.py --install
    --register-mcp from the ansys-simulation skill to set up the MCP environment
    and verify tools/list.`

    ```bash
    python3 scripts/mcp/setup_ansys_mcp.py --check
    python3 scripts/mcp/setup_ansys_mcp.py --install [--with-pyaedt] [--venv <path>]
    python3 scripts/mcp/setup_ansys_mcp.py --install --register-mcp  # disables legacy entry; use `py -3` on Windows
    ```

-   **(b) Recommended Workflow**: Call `recommend_control_path(task, os=...,
    has_live_session=..., board_objects=..., solver=...)` -> `search_ansys_api`
    -> `get_ansys_api_detail(ids)` -> typed MCP tool or verified script. On
    `board_objects >= 100000`, routing prioritizes headless `.NET` EDB
    (`Edb(..., grpc=False)`). On `os="linux"` with `Q3d`, `Q2d`, or `Circuit`,
    routing warns about the Linux `MainWin` COM runtime crash trap and
    recommends running on Windows or via headless batch CLI
    `ansysedt -ng -batchsolve`.

-   **(c) 26-Tool Registry (Grouped by Layer)**:

<!-- mdformat off(keep compact 26-tool grouped table) -->

| Layer | Tools | Live AEDT? | Annotations |
| :--- | :--- | :--- | :--- |
| **Knowledge & Env (4)** | `search_ansys_api`, `get_ansys_api_detail`, `recommend_control_path`, `describe_environment` | No | `readOnly` |
| **Headless EDB (1)** | `inspect_edb` | No (PyEDB worker) | `readOnly` |
| **Session & Broker (4)** | `list_aedt_sessions`, `check_aedt_connection` (`readOnly`); `launch_aedt` (`launch`); `release_connection` (`safeIdempotent`) | Scan: No; Attach: `pid`/`port` | Mixed |
| **Project & Design (8)** | `get_project_info` (`readOnly`); `open_project`, `create_design`, `create_hfss_design`, `import_edb` (`safeMutate`); `save_project`, `close_projects`, `archive_project` (`safeIdempotent`) | Yes (`pid`/`port`) | Mixed |
| **Setup & Solve (5)** | `list_setups`, `get_analysis_status` (`readOnly`); `create_setup`, `add_sweep`, `start_analysis` (`safeMutate`) | Yes (`pid`/`port`) | Mixed |
| **Export & Capture (3)** | `export_touchstone` (`.sNp`), `export_report_data` (CSV), `export_image` (PNG/JPG) | Yes (`pid`/`port`) | `safeIdempotent` |
| **Guarded Long-Tail (1)** | `execute_pyaedt` (`dry_run=True` static check -> `dry_run=False` live exec) | `False`: Yes | `guardedExec` |

<!-- mdformat on -->

-   **(d) Safety Rules**: Every live AEDT tool requires an explicit `pid`,
    `port`, or `host` + `port` target (call `list_aedt_sessions` or
    `launch_aedt` first; never attach implicitly). For long-tail PyAEDT APIs not
    covered by typed tools, verify signatures with `search_ansys_api` and run
    `execute_pyaedt(..., dry_run=True)` first (`execute_guard.py` enforces AST
    import/builtin/`QuitApplication`/`close_desktop` blocklists, `20,200+`-entry
    catalog method checks, `Hfss3dLayout` 3D port mix-up blocking, and a `32 KB`
    output cap) before `dry_run=False`. Always finish with `release_connection`
    (`close_projects=False, close_on_exit=False`), which never closes AEDT or
    open user projects.
-   **(e) CLI & Script Fallback (When MCP Is Not Loaded)**: Run `python3
    scripts/mcp/knowledge.py --recommend "<task>" [--os linux] [--board-objects
    N] [--solver <s>] --json` and `python3 scripts/query_ansys_api.py ...`, then
    execute the verified template under `scripts/02_geometry..07_archive/` or
    `ansysedt -ng -batchsolve`.

--------------------------------------------------------------------------------

## 6. Scripts

Verified templates by lifecycle stage
(`em_tool_router/references/tool_code_library.md`); traps in Section 1.6 of
[aedt_solvers_circuit_and_mcp.md](references/aedt_solvers_circuit_and_mcp.md)
and full 25-row script table in Section 6 of
[pyedb_and_dotnet_edb_api.md](references/pyedb_and_dotnet_edb_api.md).

<!-- mdformat off(keep compact grouped script index) -->

| Stage | Bundled Scripts | Primary Scope |
| :--- | :--- | :--- |
| **`00_api_catalog`** | [query_ansys_api.py](scripts/query_ansys_api.py), `ansys_api_catalog.json.gz`, `build_control_paths.py`, `knowledge.py`, `__init__.py` | `< 0.25 s` CLI over `20,200+` Ansys APIs (7 layers, 14 solvers) and `control_paths.json` validator/router |
| **`01_session` (MCP)** | `launch_ansys_simulation_mcp.py`, `server.py`, `stdlib_mcp.py`, `setup_ansys_mcp.py`, `install_detect.py`, `target.py`, `session_discovery.py`, `launcher.py`, `close_watcher.py`, `execute_guard.py`, `edb_inspect.py`, `worker_protocol.py`, `worker_client.py`, `pyaedt_worker.py`, `pyaedt_backend.py` | Dual-mode 26-tool `ansys-simulation` MCP server, `--check`/`--install`/`--register-mcp` CLI, AST guard, `.aedb` inspector, and `pid`/`port` broker |
| **`02_geometry`** | [hfss_geometry_primitives.py](scripts/02_geometry/hfss_geometry_primitives.py), [pyedb_stackup_ports_extents.py](scripts/02_geometry/pyedb_stackup_ports_extents.py), [q3d_straight_trace.py](scripts/02_geometry/q3d_straight_trace.py), [q3d_via_barrel.py](scripts/02_geometry/q3d_via_barrel.py), [q2d_microstrip.py](scripts/02_geometry/q2d_microstrip.py), [q2d_stripline_diff.py](scripts/02_geometry/q2d_stripline_diff.py) | 3D booleans (`keep_originals=True`), EDB stackup/ports/extents, Q3D trace & true-surface via barrel, Q2D microstrip & diff stripline (`as_drawn.json`) |
| **`03_setup`** | [hfss_ports_boundaries_setup.py](scripts/03_setup/hfss_ports_boundaries_setup.py), [hfss3dlayout_import_setup_sweeps.py](scripts/03_setup/hfss3dlayout_import_setup_sweeps.py), [q2d_coupled_roughness_ds_param.py](scripts/03_setup/q2d_coupled_roughness_ds_param.py), [aedt_explicit_metal.py](scripts/03_setup/aedt_explicit_metal.py) | Wave/lumped ports, Huray/Groiss roughness, `ImportEDB` + `AdaptiveSettings`, Djordjevic-Sarkar `SolveOnBoundary`, explicit $\sigma$ metals |
| **`04_solve`** | [aedt_batchsolve_designs.py](scripts/04_solve/aedt_batchsolve_designs.py), [circuit_terminated_lines_lna.py](scripts/04_solve/circuit_terminated_lines_lna.py), [pyedb_siwave_dcir_syz_workflow.py](scripts/04_solve/pyedb_siwave_dcir_syz_workflow.py), [q3d_dc_rl_setup_solve_export.py](scripts/04_solve/q3d_dc_rl_setup_solve_export.py), [q3d_multi_variant_dc_driver.py](scripts/04_solve/q3d_multi_variant_dc_driver.py) | `ansysedt -ng -batchsolve`, Circuit `TRLTD_NX` LNA, PyEDB + `siwave_ng` DCIR/SYZ, Q3D `DCR Matrix` & multi-variant DC-RL drivers |
| **`05_export` & `06_capture`** | [hfss_post_exports.py](scripts/05_export/hfss_post_exports.py), [q2d_matrix_and_circuit_dec_sweep.py](scripts/05_export/q2d_matrix_and_circuit_dec_sweep.py), [aedt_attach_schematic_printwindow.py](scripts/06_capture/aedt_attach_schematic_printwindow.py), [aedt_circuit_open_and_capture.py](scripts/06_capture/aedt_circuit_open_and_capture.py) | `ExportNetworkData` `.sNp`, `TDRZt`, `Far Fields`, `export_matrix_data`, Win32 `PrintWindow`, and `ExportImageToFile` |

<!-- mdformat on -->

--------------------------------------------------------------------------------

## 7. References

<!-- mdformat off(keep compact table rows) -->

| File | When to Read | Lines |
| :--- | :--- | ---: |
| [pyaedt_desktop_and_modeler_core_api.md](references/pyaedt_desktop_and_modeler_core_api.md) | `Desktop`, `Design`, `VariableManager`, `Modeler3D`/`Object3d`/`PolylineSegment`, `Materials`, `Stackup3D`, `Mesh` | 214 |
| [pyaedt_hfss_setups_and_post_core_api.md](references/pyaedt_hfss_setups_and_post_core_api.md) | HFSS 3D ports/boundaries (`Hfss`, `BoundaryObject`), setups/sweeps (`SetupHFSS`, `SweepHFSS`), `PostProcessor3D` | 142 |
| [pyaedt_multiphysics_and_circuit_core_api.md](references/pyaedt_multiphysics_and_circuit_core_api.md) | `Q3d`/`Q2d`/`Matrix`, `Maxwell3d`/`Maxwell2d`, `Icepak` thermal, `Circuit`/`NexximComponents`/`CircuitPins` | 144 |
| [pyaedt_hfss3dlayout_core_api.md](references/pyaedt_hfss3dlayout_core_api.md) | `Hfss3dLayout`, `Setup3DLayout`, `SweepHFSS3DLayout`, `Modeler3DLayout`, `Layers`, `PostProcessor3DLayout` | 211 |
| [pyedb_core_api.md](references/pyedb_core_api.md) | PyEDB lifecycle, ROI `cutout`, `Configuration`, `LayoutValidation`, `Stackup`/`Materials`, `Modeler`/`PolygonData` | 163 |
| [pyedb_ports_components_and_setups_core_api.md](references/pyedb_ports_components_and_setups_core_api.md) | PyEDB `Padstacks`/`PadstackInstance`, `Components`, `Nets`, `SourceExcitation` ports, `Siwave`/`Hfss` setups | 120 |
| [pyedb_and_dotnet_edb_api.md](references/pyedb_and_dotnet_edb_api.md) | Headless EDB construction, `.NET` `Ansys.Ansoft.Edb` bulk creation, 3D Layout parity traps, and 25-row script table | 450 |
| [aedt_solvers_circuit_and_mcp.md](references/aedt_solvers_circuit_and_mcp.md) | Circuit (Nexxim) schematics/netlists, `ansys-simulation` 26-tool registry & session management, and AEDT solver gotchas | 617 |
| [q3d_and_q2d_extractor_api.md](references/q3d_and_q2d_extractor_api.md) | Q3D and Q2D Extractor workflows, DCR Matrix readback, true-surface cylinders, and 2D RLCG exports | 239 |
| [control_paths.json](references/control_paths.json) | Single-source routing table mapping 38 Ansys tasks to ranked MCP, script, API, and CLI paths | 4896 |
| `control_paths.schema.json` | Vendor-extensible JSON Schema for simulation task routing tables, condition rules, traps, and catalog queries | 256 |

<!-- mdformat on -->

