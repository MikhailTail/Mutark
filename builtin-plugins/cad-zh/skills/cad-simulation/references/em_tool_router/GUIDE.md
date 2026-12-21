---
name: em-tool-router
description: Orchestrates Ansys AEDT, Cadence Sigrity, Keysight ADS, and CST Studio Suite across Linux and Windows via 5 MCP servers and cross-tool pipelines. Use when routing, preflighting, searching EDA APIs, dispatching multi-vendor EM/SI/PI runs, or reporting failed/unrun solver rows (e.g. Polar). Don't use for chip-level EMIR.
metadata:
  icon: 🎛️
  logo: assets/logo.png
  publisher: google
---

> **Bundled CAD Plugin Note:** Standalone EM MCP server scripts (`scripts/mcp/*`, `scripts/setup_*_mcp.py`, `scripts/solver_progress.py`, `scripts/build_control_paths.py`) are omitted from this consolidated archive because the `cad` plugin runs a single unified MCP server. Use the bundled `cad` MCP tools, `scripts/query_*_api.py` (backed by shared `em_tool_router/scripts/search_core.py`), and `scripts/0*` workflow templates.

# Multi-Vendor Commercial EM & Circuit Tool Router (`em-tool-router`)

Dispatch router across **Ansys Electronics Desktop**, **Cadence Sigrity /
Allegro**, **Keysight ADS**, and **CST Studio Suite** on Linux (native) and
Windows. Load each owning specialist skill after routing.

> [!IMPORTANT] **Scope & Vendor Boundaries**: (1) Commercial solvers/licenses
> must be installed; never fabricate seat counts without `lmstat`
> (`describe_eda_hosts(probe=False)` -> `license_seats="unknown"`). (2) **CST
> Studio Suite** belongs to **Category 1 (3D Full-Wave EM Solvers)** under
> **`cst-simulation`**. (3) **Polar Speedstack/Si9000** is **not** bundled —
> ALWAYS `read_file` any solver log (`polar_si9000.log`) and export CSV first
> (even if told "Do not run anything"), then mark unrun solvers **`N/A`** with
> the exact log error (e.g., **Polar SI9000 license expired**) in table and
> summary without copying/nudging closed-form values
> ([polar_si9000.md](references/polar_si9000.md)). (4) Open-source solvers
> (`Palace`, `openEMS`, `Meep`, `femwell`, `FastHenry2`/`FastCap2`, `pypeec`) in
> [open_source_solvers.md](references/open_source_solvers.md) are `UNVERIFIED`
> reference-only and **not** commercial substitutes.


## Hard Guardrails (3 Mandatory Rules)

1.  **API Signatures Strictly From Catalog or Quick Reference**: Use a two-stage
    lookup — (a) `search_eda_api(query, vendor=..., limit=8)` (or
    `scripts/query_eda_api.py --search ... --json`); (b) pick `id` and call
    `get_eda_api_detail(ids)` (CLI: `--detail <id>`) for untruncated signatures,
    `alt_modules`, sibling/flag `family_members`, and `reference_files` (check
    refs when `truncated=true`); (c) copy verbatim from catalog or **Task Quick
    Reference** — never from memory.
2.  **Never Invent Missing Signatures**: On zero matches or
    `no_confident_match=true`, run at most **one** broadened regex (e.g.,
    `--vendor ansys --search "coax|wave_port"`) and **stop**. Report the symbol
    absent from the `67,600+`-entry (`41,000+` core) `eda_api_catalog.json.gz`,
    refuse to invent parameters or defaults, and ask for vendor docs.
3.  **Direct Execution Over Speculative Exploration**: Call matching MCP tools
    (or fallback scripts) directly without `code_search`/`cs` walks, and state
    row **Must call before / after** gates (e.g., IdEM exit `0|1` + non-empty
    `.h5`/`.cir`/`.sNp`) even in dry-run plans.
4.  **Batch vs. GUI Confirmation**: Before each wave, ask user for **batch**
    (headless, faster) or **GUI** (live view) and wait. After batch completes,
    open solved project in Windows GUI for zoomed structure capture.

## 1. Tool & MCP Selection Matrix

Start with **`em-tool-router`** stdio MCP (7 read-only tools, zero seats; setup
`em_tool_router/scripts/setup_em_tool_router_mcp.py`; Day-0 `stdlib_mcp.py`
fallback when `mcp` is absent):

-   `recommend_tool(task, domain=None, vendor=None, os_family=None,
    input_format=None, limit=3)` — ranks skills/MCPs (`routing_matrix.json`).
-   `search_eda_api(query="", vendor=None, layer=None, solver=None,
    verified=None, module=None, limit=8, include_stats=False)` — `67,600+` APIs
    (`ads`, `aedt`, `pyedb`, `sigrity`, `cst`, `allegro`, `snps`, `ansys`; CLI:
    [`query_eda_api.py`](scripts/query_eda_api.py)).
-   `get_eda_api_detail(ids, max_members=200)` — hydrates 1..20 `id`/`card_id`/
    `family_id` rows (CLI: `--detail <id>`).
-   `list_cross_tool_pipelines` & `get_pipeline(pipeline_id)` — 4 handoff specs
    (`cross_tool_pipelines.json`).
-   `describe_eda_hosts(probe=False, host=None)` — static summary
    (`license_seats="unknown"` unless `probe=True` runs `lmstat`).
-   `list_mcp_servers(include_router=True, skill=None)` — 5 plugin MCPs (`7`,
    `26`, `30`, `30`, `30` tools) and setup scripts.
-   **6-Category Matrix**
    ([full matrix](references/linux_windows_parity_and_troubleshooting.md)):
    **Cat 1** 3D Full-Wave EM Solvers; **Cat 2** 3D Quasi-Static RLCG &
    Magnetics; **Cat 3** 2.5D / 3D Planar Layout EM; **Cat 4** 2D Cross-Section
    Field Solvers; **Cat 5** DC Resistance, IR-Drop, PowerTree &
    Electro-Thermal; **Cat 6** Circuit, High-Speed Channel & ECAD DB.

<!-- mdformat off(table) -->

| Specialist Skill | MCP (`Tools`) | 6-Category Coverage & Solvers | Execution Host | Setup & Specialist Guardrails |
| :--- | :--- | :--- | :--- | :--- |
| `em-tool-router` | `em-tool-router` (`7`) | Cross-vendor routing, `67,600+` APIs, host preflight, 4 pipelines | Linux / Windows (read-only) | `em_tool_router/scripts/setup_em_tool_router_mcp.py` |
| `ansys-simulation` | `ansys-simulation` (`26`) | **Cat 1** HFSS 3D; **Cat 2** Q3D, Maxwell 2D/3D; **Cat 3** HFSS 3D Layout, PyEDB; **Cat 4** Q2D; **Cat 5** SIwave-DC, Icepak; **Cat 6** Circuit (`Nexxim`) | PyEDB/PyAEDT modeler & `post.export_model_picture()` native Linux; Q3D/Q2D/Nexxim `-batchsolve` on Windows (`MainWin`/`glibc`), then retrieve results to Linux | `ansys_simulation/scripts/mcp/setup_ansys_mcp.py` (`recommend_control_path`, `release_connection`) |
| `sigrity-simulation` | `sigrity-simulation` (`30`) | **Cat 1** Clarity 3D; **Cat 3** PowerSI 2.5D; **Cat 4** PowerSI `TraceCheck`; **Cat 5** PowerDC (`RM`, IR-Drop, Thermal), PowerTree (`AMMWorkflow`, `sdaReliability`); **Cat 6** PSpice, Broadband SPICE, `extracta` | PowerDC, PowerTree, PowerSI 2D native Linux (`eda_compat` + `Xvfb`) & Windows; Clarity 3D / PSpice Windows | `sigrity_simulation/scripts/setup_sigrity_mcp.py` (`-PSPowerDC`/`-PSPowerSI_II`, `.sigrity_mcp_token`) |
| `ads-simulation` | `ads-simulation` (`30`) | **Cat 3** Momentum / FEM; **Cat 4** `SSUB` + `MLIN`/`SCLIN`, LineCalc; **Cat 6** `hpeesofsim`, ChannelSim (IBIS-AMI), `.ds` DataFrame, SPICE Model Gen | `hpeesofsim` & `.ds` DataFrame native Linux & Windows; Momentum / GUI / RPyC Windows | `ads_simulation/scripts/setup_ads_mcp.py` (`SweepPlan`, `vendor_mcp_call`, `WM_CLOSE`) |
| `cst-simulation` | `cst-simulation` (`30`) | **Cat 1** CST Studio Suite 3D (`MWS` FIT-TD/FEM, PBA), PCB Studio (`cst.eda.pcb_api`), IdEM (`idemmp_*.exe`), `.cst` inspect | Windows (`archive_inspect` offline on Linux) | `cst_simulation/scripts/setup_cst_mcp.py` (`set_quiet_mode(True)`, `attach=true` read-only, CW voids) |
| `cadence-allegro` | via `em-tool-router` + `sigrity-simulation` | **Cat 6** Allegro SKILL (`.il`) & batch (`.scr`) PCB layout authoring, stackups, padstacks, shapes/voids, CSets | Linux / Windows Allegro | Standalone `cadence-allegro` (`allegro_extracta` / `translate_to_spd` on `sigrity-simulation`) |

<!-- mdformat on -->

## 2. Cross-Tool Handoff Pipelines

Use `list_cross_tool_pipelines` / `get_pipeline(pipeline_id)` on
`em-tool-router` MCP and
[cross_tool_pipelines.md](references/cross_tool_pipelines.md):

1.  **`pdn_transient_macromodel`** (`pdn`): `sigrity-simulation`
    `powersi_extract_sparams` (`*_DCfitted_Customized.sNp` with `0 Hz` anchor)
    -> `cst-simulation` `idem_fit` / `idem_passivity` / `idem_export_cir`
    (`.mod.h5` + passive `.cir`, `-DC 0`, exit `0|1`) -> `ads-simulation`
    `touchstone_audit` / `run_circuit_netlist` / `parse_dataset` (load-step
    droop `.ds`, cross-checked at $t=0$ against `powerdc_irdrop`).
2.  **`hsio_channel_extraction_to_eye`** (`hsio`): `ansys-simulation`
    (`import_edb` -> `export_touchstone`) or `sigrity-simulation`
    (`clarity3d_layout_solve`) -> `ads-simulation` `touchstone_audit`
    ($\sigma_{\max} \le 1$, port order) -> `ads-simulation`
    `run_circuit_netlist` / `parse_dataset` (IBIS-AMI ChannelSim eye/BER).
3.  **`pcb_cross_tool_correlation`** (`pcb`): `cadence-allegro` +
    `sigrity-simulation` (`allegro_extracta`, `translate_to_spd`) ->
    `cst-simulation` (`build_pcb_layout`, `run_solver`, `export_touchstone`) or
    `ansys-simulation` (`import_edb`) -> `ads-simulation` `touchstone_audit`
    ($|\Delta S_{ij}(f)|$ parity).
4.  **`dc_ir_cross_solver_correlation`** (`dcir`): `sigrity-simulation`
    (`powerdc_irdrop`, `powerdc_resistance_measurement`) <-> `ansys-simulation`
    (`SIwave-DC` / `Q3d` `export_report_data`) -> `parse_result` loop-resistance
    and sink-voltage parity table.

## Task Quick Reference

Prefer **MCP (with fallback)** first; load the owning skill before scripting.

<!-- mdformat off(table) -->

| Task | Ansys | Sigrity | ADS | CST | Allegro | Verified script (same package) | Must call before / after | MCP (with fallback) |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| 01 License & port preflight | CLI `ansysedt -ng -Monitor` | CLI `PowerDC.exe -noui -b -PSPowerDC -tcl` | CLI `hpeesofsim --version` | Python `DesignEnvironment` | SKILL `axlGetXSection` | `em_tool_router/scripts/em_tool_preflight.py` | before: source `scripts/linux_eda_env.sh`; probe ports 5280/1055/27001/27000 | `em-tool-router`: `describe_eda_hosts`, `list_mcp_servers`; `sigrity-simulation`: `check_license`; `ads-simulation`: `check_license`; `cst-simulation`: `check_license` (fallback: `em_tool_router/scripts/em_tool_preflight.py`) |
| 01 Attach or list live GUI sessions | Python `Desktop` | Tcl `sigrity::open file -file` | Python `keysight.edatoolbox.ipc.core.platform.PlatformIpcType.RPYC` | Python `connect_to_any_or_new` | SKILL `axlOpenDesign` | `ansys_simulation/scripts/06_capture/aedt_attach_schematic_printwindow.py`, `ads_simulation/scripts/06_capture/ads_rpyc_schematic_grab.py` | before: read-only attach (`cst-simulation`); after: `release_connection` / `disconnect_session` | `ansys-simulation`: `list_aedt_sessions`, `check_aedt_connection`; `ads-simulation`: `ads_workspace_summary`, `vendor_mcp_call`; `cst-simulation`: `project_info`, `open_project` (fallback: `ansys_simulation/scripts/06_capture/aedt_attach_schematic_printwindow.py`, `ads_simulation/scripts/06_capture/ads_rpyc_schematic_grab.py`) |
| 01 Headless & GUI session bootstrap | CLI `ansysedt -ng -RunScriptAndExit`, COM `oDesktop.OpenProject` | CLI `Clarity3DWorkbench.exe -tcl`, Tcl `sigrity::open window` | Python `keysight.ads.de.create_workspace`, CLI `ads -m` | Python `cst.interface.DesignEnvironment`, `new_mws` | SKILL `axlOpenDesignForBatch` | `ads_simulation/scripts/01_launch_session/ads_session_and_workspace.py`, `cst_simulation/scripts/01_launch_session/cst_session_manager.py` | before: `set_quiet_mode(True)` without `--hide` in CST; after: dismiss license modal via WM_CLOSE | `em-tool-router`: `recommend_tool`; `ansys-simulation`: `recommend_control_path`, `launch_aedt`; `sigrity-simulation`: `recommend_control_path`, `launch_app`; `ads-simulation`: `recommend_control_path`, `launch_app`; `cst-simulation`: `recommend_control_path`, `launch_app` (fallback: `cst_simulation/scripts/01_launch_session/cst_session_manager.py`) |
| 01 ECAD `.brd` extract & `.cst` inspect | CLI `anstranslator` | CLI `brd2spd.exe`, `extracta.exe -q -s -k` | Python `keysight.ads.de.db_uu.open_design` | Python `load_subproject` | SKILL `axlExtractToFile` | `cst_simulation/scripts/01_launch_session/cst_readonly_inspector.py` | before: add CDS_SPB_ROOT/tools/bin to PATH for `extracta.exe` | `ansys-simulation`: `inspect_edb`, `get_project_info`; `sigrity-simulation`: `translate_to_spd`, `allegro_extracta`; `ads-simulation`: `ads_workspace_summary`; `cst-simulation`: `archive_inspect`, `project_info` (fallback: `cst_simulation/scripts/01_launch_session/cst_readonly_inspector.py`) |
| 02 Parametric variables & 3D history | COM `oDesign.SetVariableValue` | Tcl `add parameter` | Netlist `MSUB:MSub1` | Python `add_to_history` | SKILL `axlCnsMap` | `em_tool_router/scripts/02_geometry/cross_tool_geometry_spec/geometry_check.py` | before: define `oDesign.SetVariableValue` / StoreParameter before history; after: `geometry_check.py` | — |
| 02 3D solid primitives & booleans | PyAEDT `Modeler3D.create_box`, `Modeler3D.unite`, `Modeler3D.subtract` | Tcl `sigrity::cut bodies -targetBodies` | Python `empro.activeProject.geometry` | VBA `Brick Object`, `Extrude Object` | — | `ansys_simulation/scripts/02_geometry/hfss_geometry_primitives.py`, `sigrity_simulation/scripts/02_geometry/clarity3d_coax_build.tcl` | before: pass keep_originals=True on `Modeler3D.subtract` when reusing tool solids | `ansys-simulation`: `create_design`, `create_hfss_design`; `cst-simulation`: `add_history_vba`, `run_app_script` (fallback: `ansys_simulation/scripts/02_geometry/hfss_geometry_primitives.py`) |
| 02 Stackup layers & dielectrics | PyEDB `Edb`, `stackup.add_layer`, Hfss3dLayout `Modeler3DLayout` | Tcl `sigrity::update layer` | Python `keysight.ads.de.db_uu.Design.create_layer_id` | cst.eda.pcb_api `create_layer`, `PCB` | SKILL `axlGetXSection` | `ansys_simulation/scripts/02_geometry/pyedb_stackup_ports_extents.py`, `ads_simulation/scripts/03_setup/ads_substrates_and_ltd_stackup.py` | before: define materials in `Edb` before `stackup.add_layer`; Sigrity thickness in meters | — |
| 02 2D layout traces, shapes, vias & voids | COM `oEditor.CreateLine`, `oEditor.CreatePolygon`, `oEditor.CreateVia` | Tcl `sigrity::process shapesToTraces -shapeType` | Python `keysight.ads.de.db_uu.Design.add_rectangle`, `keysight.ads.de.db_uu.Design.add_pin` | cst.eda.pcb_api `SegmentString`, `create_shape`, `import_pcb` | SKILL `axlDBCreateLine`, `axlDBCreateShape`, `axlDBCreateVia` | `cst_simulation/scripts/02_geometry/cst_pcb_layout_builder.py`, `ads_simulation/scripts/02_geometry/ads_layout_and_proja_geometry.py` | before: enforce CW hole winding before CST `import_pcb` | `ads-simulation`: `ads_execute_python`, `run_app_script`; `cst-simulation`: `build_pcb_layout` (fallback: `cst_simulation/scripts/02_geometry/cst_pcb_layout_builder.py`) |
| 02 PCB ROI polygon cutout | PyEDB `Cell.cutout` | Tcl `sigrity::cut AutoAddCuttingPolygonbyNets`, `sigrity::cut cut -RemoveViaAndPads` | — | Python `create_region` | — | `ansys_simulation/scripts/04_solve/pyedb_siwave_dcir_syz_workflow.py` | before: `Cell.cutout` before stackup edits; after: `sigrity::delete net -disabled` | — |
| 02 2D cross-section geometry | PyAEDT `Q2d` | CLI `PowerSI.exe -noui -b -tcl` | Netlist `SSUB:SSub1`, `SCLIN:CL1`, `MLIN:TL1` | — | — | `ansys_simulation/scripts/02_geometry/q2d_stripline_diff.py`, `sigrity_simulation/scripts/02_geometry/powersi_stripline_diff_spd.py` | before: order ADS `SCLIN:CL1` 4-terminal nodes CCW | `ads-simulation`: `linecalc_compute` (fallback: `sigrity_simulation/scripts/02_geometry/powersi_stripline_diff_spd.py`) |
| 03 Dispersive dielectrics & roughness | PyAEDT `Materials.add_material`, `Material.set_djordjevic_sarkar_model`, `Q2d.assign_huray_finitecond_to_edges` | Tcl `sigrity::update materialDispersiveType -dispersiveType` | Netlist `MSUB:MSub1` | VBA `Boundary Object` | — | `ansys_simulation/scripts/03_setup/aedt_explicit_metal.py` | before: set solve_option="SolveOnBoundary" in `Q2d` for `Q2d.assign_huray_finitecond_to_edges` | — |
| 03 3D modal / terminal wave ports | PyAEDT `Hfss.wave_port`, COM `oModule.AssignWavePort` | Tcl `sigrity::create wavePort -faces` | Python `empro.analysis.Analysis` | VBA `DiscreteFacePort Object` | — | `ansys_simulation/scripts/03_setup/hfss_ports_boundaries_setup.py`, `sigrity_simulation/scripts/02_geometry/clarity3d_coax_build.tcl`, `cst_simulation/scripts/03_setup/cst_setup_configurator.py` | before: set `-wave3DSettingWaveportOnly` to 0 in Clarity 3D Workbench for full 3D solves | `ansys-simulation`: `execute_pyaedt`; `cst-simulation`: `add_history_vba` (fallback: `ansys_simulation/scripts/03_setup/hfss_ports_boundaries_setup.py`) |
| 03 Lumped, coaxial & edge ports | PyAEDT `Hfss.lumped_port`, PyEDB `SourceExcitation.create_edge_port_vertical` | Tcl `sigrity::add 3DFEMPort -circuit`, `sigrity::assign lumpedPort -name` | Python `analysis.portGroups` | VBA `DiscretePort Object` | — | `ansys_simulation/scripts/02_geometry/pyedb_stackup_ports_extents.py`, `ads_simulation/scripts/03_setup/ads_ports_and_calibration.py` | before: omit `-LumpPortHeight` on coaxial `sigrity::add 3DFEMPort`; after: `sigrity::Rearrange portorder` | `ads-simulation`: `vendor_mcp_call` (fallback: `ads_simulation/scripts/03_setup/ads_ports_and_calibration.py`) |
| 03 HFSS 3D Layout ports, setups & sweeps | PyAEDT `Hfss3dLayout.create_edge_port`, `Hfss3dLayout.create_wave_port`, `Hfss3dLayout.create_ports_by_nets`, `Hfss3dLayout.create_setup`, `Hfss3dLayout.create_linear_count_sweep`, `Setup3DLayout.add_sweep`, `Hfss3dLayout.export_touchstone` | — | — | — | — | `ansys_simulation/scripts/03_setup/hfss3dlayout_import_setup_sweeps.py` | before: bind `Hfss3dLayout` to EDB; after: `Hfss3dLayout.analyze_setup`, `Hfss3dLayout.export_touchstone` | `ansys-simulation`: `import_edb`, `create_setup`, `add_sweep`, `start_analysis`, `get_analysis_status` (fallback: `ansys_simulation/scripts/03_setup/hfss3dlayout_import_setup_sweeps.py`) |
| 03 Q3D / Q2D conductor & sink nets | PyAEDT `Q3d.auto_identify_nets`, `Q3d.assign_net`, `oModule.AssignSource`, `oModule.AssignSink`, `Q2d.assign_single_conductor` | Tcl `sigrity::add pdcResist -csvfile` | — | — | — | `ansys_simulation/scripts/04_solve/q3d_dc_rl_setup_solve_export.py` | before: call `Q3d.auto_identify_nets` first | — |
| 03 Net classes, diff-pairs & CSets | COM `oModule.Set DifferentialPairs` | Tcl `sigrity::add diffPair -nets` | Python `analysis.nets` | Python `create_net` | SKILL `axlCNSCreate`, `axlDiffPair` | `sigrity_simulation/scripts/04_solve/powersi_extract_and_tracecheck_batch.tcl` | before: move only reference ground via `sigrity::move net` | `sigrity-simulation`: `powersi_tracecheck` (fallback: `sigrity_simulation/scripts/04_solve/powersi_extract_and_tracecheck_batch.tcl`) |
| 03 Mesh, boundaries & sweeps | PyAEDT `Hfss.create_setup`, `SetupHFSS.create_frequency_sweep`, `Hfss3dLayout.create_linear_count_sweep`, `SweepHFSS3DLayout` | Tcl `sigrity::update simulationGeometryOption -exteriorSurfaceBoundaryType`, `sigrity::add PML -body` | Python `analysis.settings.frequencyPlans` | VBA `Mesh Object`, `Solver Object`, `Monitor Object` | — | `ansys_simulation/scripts/03_setup/hfss_ports_boundaries_setup.py`, `sigrity_simulation/scripts/03_setup/clarity3d_advanced_setup_batch.tcl` | before: set adaptive frequency at f_max + enforce_passivity=True on `SetupHFSS.create_frequency_sweep` | `ansys-simulation`: `create_setup`, `add_sweep`; `ads-simulation`: `vendor_mcp_call` (fallback: `ansys_simulation/scripts/03_setup/hfss_ports_boundaries_setup.py`) |
| 04 3D full-wave EM batch solve | CLI `ansysedt -ng -batchsolve` | Tcl `sigrity::begin simulation -fileName`, `Clarity3DWorkbench.exe -tcl` | Python `empro.activeProject.createSimulation` | Python `run_solver`, `start_solver` | — | `ansys_simulation/scripts/04_solve/aedt_batchsolve_designs.py`, `sigrity_simulation/scripts/04_solve/clarity3d_solve.tcl`, `cst_simulation/scripts/04_solve/cst_solver_runner.py` | before: `sigrity::update DynamicClarity3dResource` before `sigrity::begin simulation`; CST `full_history_rebuild` | `ansys-simulation`: `start_analysis`, `get_analysis_status`; `sigrity-simulation`: `clarity3d_workbench_solve`; `cst-simulation`: `run_solver`, `get_job_status`, `get_job_result` (fallback: `sigrity_simulation/scripts/04_solve/clarity3d_solve.tcl`) |
| 04 2.5D / 3D layout & Momentum solve | CLI `siwave_ng` | CLI `Clarity3DLayout.exe -noui -b -tcl`, `PowerSI.exe -noui -b -tcl` | CLI `MomEngine -O -3D` | Python `save_and_generate3D` | — | `ansys_simulation/scripts/04_solve/pyedb_siwave_dcir_syz_workflow.py`, `ads_simulation/scripts/04_solve/ads_circuit_and_momentum_solvers.py` | before: `sigrity::process shape` {!} before `sigrity::save`; omit `-PSPowerSI_II` on `Clarity3DLayout.exe` | `sigrity-simulation`: `clarity3d_layout_solve`, `powersi_extract_sparams`; `ads-simulation`: `run_momentum_batch` (fallback: `ads_simulation/scripts/04_solve/ads_circuit_and_momentum_solvers.py`) |
| 04 DC resistance (RM) & IR-drop | PyAEDT `Q3d`, CLI `siwave_ng` | CLI `PowerDC.exe -noui -b -PSPowerDC -tcl`, Tcl `sigrity::add pdcSink -import -file` | Python `analysis.VRMList`, `analysis.sinkList` | VBA `StationaryCurrentSolver Object` | — | `sigrity_simulation/scripts/04_solve/powerdc_rm_accuracy_irdrop_batch.tcl`, `ansys_simulation/scripts/04_solve/q3d_dc_rl_setup_solve_export.py` | before: pass `-PSPowerDC`; zero sink currents in RM | `sigrity-simulation`: `powerdc_resistance_measurement`, `powerdc_irdrop` (fallback: `sigrity_simulation/scripts/04_solve/powerdc_rm_accuracy_irdrop_batch.tcl`) |
| 04 Circuit netlist AC / transient | PyAEDT `Circuit`, `cir.modeler.schematic.create_touchstone_component` | CLI `psp_cmd.exe -r` | Python `keysight.edatoolbox.ads.CircuitSimulator.run_netlist`, CLI `hpeesofsim -r` | Python `add_RLC_Touchstone` | — | `ansys_simulation/scripts/04_solve/circuit_terminated_lines_lna.py`, `ads_simulation/scripts/04_solve/ads_run_netlist_sparam_dump.py` | before: bracket PSpice nodes + NUMDGT=8; run Nexxim on Windows `ansysedt -ng -batchsolve` | `sigrity-simulation`: `pspice_run`; `ads-simulation`: `run_circuit_netlist`, `ads_execute_python` (fallback: `ads_simulation/scripts/04_solve/ads_run_netlist_sparam_dump.py`) |
| 05 Touchstone `.sNp` export & Z0 audit | PyAEDT `Hfss.export_touchstone`, `Hfss3dLayout.export_touchstone`, COM `oModule.ExportNetworkData` | Tcl `sigrity::update simulationBasicOptions -enableOutputTouchstone1` (Clarity 3D), `sigrity::update option -ResultFileHasTouchstone` (PowerSI) | Python `sp_res.writeTouchstone`, Netlist `SnP:` | VBA `TOUCHSTONE` | — | `em_tool_router/scripts/05_export/touchstone_z0_abcd.py`, `sigrity_simulation/scripts/02_geometry/clarity3d_coax_build.tcl`, `sigrity_simulation/scripts/04_solve/powersi_extract_and_tracecheck_batch.tcl` | after: audit passivity via `em_tool_router/scripts/05_export/touchstone_z0_abcd.py` | `sigrity-simulation`: `parse_result`, `broadband_spice_fit`; `ads-simulation`: `touchstone_audit`, `spice_model_generate`; `cst-simulation`: `export_touchstone`, `parse_result` (fallback: `em_tool_router/scripts/05_export/touchstone_z0_abcd.py`) |
| 05 RLCG matrix, 1D & `.ds` DataFrame | PyAEDT `Q3d.export_matrix_data`, `Q2d.export_matrix_data`, COM `oModule.ExportToFile` | Tcl `sigrity::update workflow -product {PowerSI} -workflowkey {TraceCheck} {!}`, `sigrity::update option -isCoupline {1} -isImpedance {1} -netsForTraceCheck {allSignal} {!}`, `sigrity::export networkRLGC -network` (documented only; no verified script) | Python `keysight.edatoolbox.dataset.Dataset_AdsDataset.to_dataframe` | Python `cst.results` `ProjectFile`, `get_3d`, `get_run_ids` | — | `ads_simulation/scripts/05_export/ads_dataset_and_citifile_postproc.py`, `sigrity_simulation/scripts/04_solve/powersi_extract_and_tracecheck_batch.tcl` | before: pop Freq from Q3D default_intrinsics; after: read SegL / SegC from TraceCKResult_*.xml | `sigrity-simulation`: `powersi_tracecheck`; `ads-simulation`: `parse_dataset`, `parse_result`; `cst-simulation`: `read_results` (fallback: `sigrity_simulation/scripts/04_solve/powersi_extract_and_tracecheck_batch.tcl`) |
| 05 Passivity & IdEM macromodel | COM `oModule.CheckPassivity`, `oModule.CheckCausality`, PyAEDT `Q3d.export_equivalent_circuit` | — | Python `keysight.datatools.TouchstoneWriteOptions` | CLI `idemmp_dc.exe`, `idemmp_fitting.exe`, `idemmp_passivity.exe`, `idemmp_export.exe` | — | `em_tool_router/scripts/05_export/touchstone_z0_abcd.py` | before: `--audit` N-port via `em_tool_router/scripts/05_export/touchstone_z0_abcd.py` (default Z0 is 2-port only); after: treat exit code 0 or 1 + non-empty `.h5`/`.cir`/`.sNp` as success for IdEM batch executables, then `--audit` | `cst-simulation`: `idem_fit`, `idem_passivity`, `idem_export_cir`, `idem_check_accuracy` (fallback: `em_tool_router/scripts/05_export/touchstone_z0_abcd.py`) |
| 06 Viewport & report image capture | COM `oEditor.ExportModelImageToFile`, `oModule.ExportImageToFile` | Tcl `sigrity::save layoutViewWithZoomedRegion -fileName` | Python `keysight.ads.dds.DDSFile.print_pages_by_name` | VBA `Plot Object`, `FarfieldPlot Object` | SKILL `axlVisibleDesign`, `axlVisibleLayer`, `axlWindowFit` | `sigrity_simulation/scripts/06_capture/powerdc_layout_and_dialog_capture.py`, `cst_simulation/scripts/06_capture/cst_view_capturer.py` | before: `Plot Object` RestoreView + ZoomToStructure in CST; ZoomToFit before `oEditor.ExportModelImageToFile` | `sigrity-simulation`: `capture_app_window`; `ads-simulation`: `capture_app_window`; `cst-simulation`: `capture_view`, `capture_app_window` (fallback: `cst_simulation/scripts/06_capture/cst_view_capturer.py`) |
| 06 Open solved project for GUI review | COM `oDesktop.OpenProject` | Tcl `sigrity::open file -file` | Python `keysight.ads.de.db_uu.open_design` | Python `cst.interface.DesignEnvironment` | SKILL `axlOpenDesign` | `em_tool_router/scripts/06_capture/open_gui_review.py` | after: `release_connection` / `disconnect_session` so user GUI stays open | `ansys-simulation`: `release_connection` (fallback: `em_tool_router/scripts/06_capture/open_gui_review.py`) |
| 07 Project & workspace archive | PyAEDT `Hfss.archive_project`, `Q3d.archive_project`, `Q2d.archive_project` | Tcl `sigrity::save file -file` | Python `keysight.edatoolbox.ads.ADS.archive_workspace`, `keysight.ads.de.unarchive_file` | Python `cst.interface.Project.save` | SKILL `axlSaveDesign` | `em_tool_router/scripts/07_archive/zip_tool_folder.py`, `ads_simulation/scripts/07_archive/ads_archive_workspace_with_results.py`, `cst_simulation/scripts/07_archive/cst_project_archiver.py` | before: place `.ds`/`.sNp` in ADS data/; forward-slash ZIP via `em_tool_router/scripts/07_archive/zip_tool_folder.py` | `ansys-simulation`: `save_project`, `archive_project`, `close_projects` (fallback: `em_tool_router/scripts/07_archive/zip_tool_folder.py`) |
| 07 ADS OA subset migration & rebind | — | — | Python `keysight.ads.de.db_uu.open_design`, `keysight.ads.de._pde.db.DesignMode.str` | — | — | `ads_simulation/scripts/07_archive/ads_migrate_workspace_subset.py` | before: open APPEND via `keysight.ads.de._pde.db.DesignMode.str`; quote `EyeDiff_Probe` and `IbisFile` | — |

<!-- mdformat on -->

## 3. Preflight, Linux Shims & Library Governance

Matrices, Linux `eda_compat` / `MainWin` fixes (`nexxim.exe`,
`Q3DCOMENGINE.exe`, `EXTRACTOR2DCOMENGINE.exe` vs `glibc 2.38+`), and license
recipes: [parity guide](references/linux_windows_parity_and_troubleshooting.md):

-   **Linux Shims & License Ports**: Source
    [`scripts/linux_eda_env.sh`](scripts/linux_eda_env.sh) (prepends
    `~/.local/lib/eda_compat:/usr/lib/x86_64-linux-gnu` before Sigrity
    `libm.so.6`) and run
    [`scripts/em_tool_preflight.py`](scripts/em_tool_preflight.py) (or
    `describe_eda_hosts(probe=True)`): **Cadence** `5280` (`CDS_LIC_FILE`,
    `lmutil lmstat -c "$CDS_LIC_FILE" -f PowerDC`), **Ansys** `1055`
    (`ANSYSLMD_LICENSE_FILE`), **Keysight** `27001` (`ADS_LICENSE_FILE`,
    `e_pwad_pe_cktsim`), **CST** `27000` (`CST_LICENSE_FILE`). Reap stale batch
    daemons (`pkill -9 -f
    "ansysedt|nexxim_solver|SigritySuite|PowerTree|hpeesofsim|EDB_RPC_Server" ||
    true`), never live GUIs (`attach=true`).
-   **Catalog CLI**: `python3 scripts/query_eda_api.py --stats` or `--vendor
    <allegro|sigrity|aedt|pyedb|ads|cst|snps|ansys> [--layer ...] [--solver ...]
    --search "<regex>"`.
-   **Library Filing**: File verified, de-identified primitives in
    `scripts/01_launch_session..07_archive/` + Scripts table (app templates go
    in domain skills; `UNVERIFIED` off routing;
    [tool_code_library.md](references/tool_code_library.md)).


## 4. Bundled Router Scripts & References

-   **MCP & Catalog**:
    `launch_em_tool_router_mcp.py`,
    `setup_em_tool_router_mcp.py`,
    [query_eda_api.py](scripts/query_eda_api.py),
    `eda_api_catalog.json.gz`
-   **Preflight & Helpers**: [linux_eda_env.sh](scripts/linux_eda_env.sh),
    [discover_vendor_docs.py](scripts/discover_vendor_docs.py),
    [em_tool_preflight.py](scripts/em_tool_preflight.py),
    `solver_progress.py` (liveness probe),
    [license_preflight.sh](scripts/01_launch_session/license_preflight.sh),
    [seat_queue.sh](scripts/01_launch_session/seat_queue.sh),
    [geometry_check.py](scripts/02_geometry/cross_tool_geometry_spec/geometry_check.py),
    [touchstone_z0_abcd.py](scripts/05_export/touchstone_z0_abcd.py),
    [open_gui_review.py](scripts/06_capture/open_gui_review.py),
    [zip_tool_folder.py](scripts/07_archive/zip_tool_folder.py)

-   **References**:
    [vendor_docs_discovery.md](references/vendor_docs_discovery.md),
    [cross_tool_pipelines.md](references/cross_tool_pipelines.md),
    [linux_windows_parity_and_troubleshooting.md](references/linux_windows_parity_and_troubleshooting.md),
    [tool_code_library.md](references/tool_code_library.md),
    [sim_setup_common_spec.md](references/sim_setup_common_spec.md),
    [polar_si9000.md](references/polar_si9000.md),
    [open_source_solvers.md](references/open_source_solvers.md),
    `synopsys_hspice_finesim_and_ibis_ami_catalog.md`
