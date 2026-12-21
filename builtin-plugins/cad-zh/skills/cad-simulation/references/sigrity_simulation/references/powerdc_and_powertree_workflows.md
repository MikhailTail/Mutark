# Cadence PowerDC & PowerTree Workflows (`powerdc_and_powertree_workflows.md`)

This reference covers automation commands, scripting interfaces, and execution
guidelines for **Cadence Sigrity PowerDC** and **PowerTree**.

--------------------------------------------------------------------------------

## 1. PowerDC Solver Workflows & Automation

PowerDC supports three distinct DC simulation workflows:

Workflow Key            | Purpose & Operating Conditions                                                      | Key Configuration Elements
:---------------------- | :---------------------------------------------------------------------------------- | :-------------------------
`ResistanceMeasurement` | Pin-to-pin, pad-to-pad, or multi-port DC loop resistance without sink currents      | `update workflow -workflowkey ResistanceMeasurement`, `pdcResist`
`IRDrop`                | Full-load static DC voltage drop, plane current density, and via currents           | VRM definition + discrete Current Sinks, `update workflow -workflowkey IRDrop`
`ElectroThermal`        | Coupled electrical and thermal co-simulation with temperature-dependent $\sigma(T)$ | Heat sinks, ambient airflow, thermal boundary conditions

### 1.1 Headless CLI Execution & License Flags

Always pass `-PSPowerDC` to prevent modal license pop-ups:

```bash
# Verify floating license availability first (Cadence floating pool typically has 2 seats)
lmutil lmstat -c "$CDS_LIC_FILE" -f PowerDC

# Launch headless batch solve (verified in the L2 campaign)
PowerDC.exe -noui -b -PSPowerDC -tcl run_powerdc.tcl

# Legacy form, not re-run in the L2 campaign:
# SigritySuiteCon.exe --powerdc -noui -b -PSPowerDC -tcl run_powerdc.tcl
```

### 1.2 Hand-Written `.spd` Layout Requirements

When assembling `.spd` database files programmatically:

-   Every `.spd` file must end with `.EndPowerDC`. Omitting this marker causes
    PowerDC to abort with: `Incomplete SPD file`.
-   Signal nets are active by default. Ground reference nets must be grouped
    into `{GroundNets}`.

### 1.3 Batch TCL Script Template (Resistance Measurement)

```tcl
# Open layout SPD file
sigrity::openFile "board_rm.spd"

# Select Resistance Measurement workflow
update workflow -workflowkey ResistanceMeasurement

# Clear previous resistance pairs and define terminals
pdcResist clear
pdcResist add -name "R_PMIC_to_SoC" \
    -posnode "U1:VOUT" \
    -negnode "U2:VDD" \
    -refnode "U1:GND"

# Save and run simulation
sigrity::saveFile "board_rm.spd"
sigrity::runSim

# Export results
pdcResist export -file "Resis.csv"
sigrity::exit
```

### 1.4 Headless GUI Layout Screenshot via `Xvfb`

To export layout view screenshots without an attached display:

```bash
# Start Xvfb display
Xvfb :199 -screen 0 1920x1080x24 &
export DISPLAY=:199

# Launch PowerDC with GUI flag under Xvfb
SigritySuite.exe --powerdc -PSPowerDC board_rm.spd &
PID=$!
sleep 10

# Capture root window
import -window root layout_capture.png

# Clean up
kill $PID
```

### 1.5 Verified PowerDC Batch Tcl & Output Reference (L2 Verification)

Verified end-to-end on Windows Sigrity PowerDC via
`PowerDC.exe -noui -b -PSPowerDC -tcl <run.tcl>` (template
`scripts/04_solve/powerdc_rm_accuracy_irdrop_batch.tcl`):

-   **Multi-Pin Terminal Groups in `rm.csv`**:
    `sigrity::add pdcResist -csvfile "<dir>/rm_multi.csv" {!}` supports both
    single-pin (`U1.1`) and semicolon-delimited multi-pin parallel terminal
    groups (`U1.1;U1.2`):

    ```csv
    Item Name,Measure Type,Positive Pin/Net,Negative Pin/Net,Resistance,inductance
    R_SINGLE,L2L,U1.1,U2.1,0,0
    R_MULTI,L2L,U1.1;U1.2,U2.1;U2.2,0,0
    ```

    Solved resistances are written via
    `sigrity::save pdcResults "<out>_SimulationResult.xml" {!}` under
    `RESISTResults/RESISTANCE/ResistValue@Value` (7 significant digits, e.g.
    `R_SINGLE = 1.272833e-03` $\Omega$ and `R_MULTI = 6.364163e-04` $\Omega =
    0.500000 \times R_{\text{SINGLE}}$) and via `-AutoSaveExcelResult {1}` to
    `CSVFolder/Resis.csv` (`Value(Ohm)` with 6 significant digits: `0.00127283`
    and `0.000636416`).
-   **`-MaxEdgeLength` Read-Back**:
    `sigrity::update option -MaxEdgeLength {5e-5} {!}` (together with
    `-GlobalTemperature {20}` and
    `-AutoSaveSimulationResult {1} -AutoSaveExcelResult {1}`) sets the global
    plane mesh limit in meters ($5\times 10^{-5}\text{ m} = 50\,\mu\text{m}$).
    While `<case>_Options.xml` is written alongside the saved `.spd`, read the
    active mesh limit from:

    1.  Saved `.spd` line: `.PowerDC PlotResolution = 1e-05 MeshX = 400 MeshY =
        500 MaxEdgeLength = 5e-05 SimulationType = 3`
    2.  `<stem>_Result_Files_<ts>/LayerMeshesSummary.txt` (`Nodes` / `Elements`
        count per plane layer).
-   **Accuracy Mode (`pdcAccuracyMode`)**: `sigrity::set pdcAccuracyMode {1}

    -MaxEdgeLength {5e-05} -Mesh3DViaSize {0.0001} {!}`writes`.PowerDC
    PlotResolution = 1e-05 MeshX = 400 MeshY = 500 MaxEdgeLength = 5e-05
    AccuracyMode = 1 SimulationType = 3 Enable3DVia = 1`/`+ Mesh3DViaSize =
    0.0001`in the saved`.spd`and refines pad and 3D via meshing (`LayerMeshesSummary.txt`mesh counts on`Signal$TOP`/`Signal$BOTTOM`increase from`9,020`nodes /`16,872`triangles in baseline RM to`9,312`nodes /`17,544`
    triangles in Accuracy Mode).
-   **IR-Drop 2D Spatial ASCII Grid Export (`-autoExportDist2Txt {1}`)**: Select
    `sigrity::update workflow -product {PowerDC} -workflowkey {IRDropAnalysis}
    {!}`, assign power and ground nets (`sigrity::update net selected ...` and
    `sigrity::move net {PowerNets} {SIG} {!}` / `{GroundNets} {GND} {!}`), add
    VRM and sink excitations, register plane layers via
    `sigrity::add pdcConPlaneLayer`, and enable ASCII distribution export:

    ```tcl
    sigrity::add pdcVRM -auto -net {SIG,GND} -ckt {U1} -voltage {1} {!}
    sigrity::add pdcSink -auto -net {SIG,GND} -ckt {U2} -model {Equal Current} \
        -voltage {1} -current {1} -autoAddNodesOnPads {Enable} {!}
    sigrity::add pdcConPlaneLayer {Signal$TOP} {!}
    sigrity::add pdcConPlaneLayer {Signal$BOTTOM} {!}
    sigrity::update option -autoExportDist2Txt {1} {!}
    sigrity::update option AutoExportDistFormat {1} {!}
    sigrity::update option -AutoSaveSimulationResult {1} -AutoSaveExcelResult {1} \
        -AutoSavePlotResult {1} {!}
    sigrity::update option -MaxEdgeLength {5e-5} {!}
    ```

    PowerDC writes 2D spatial ASCII matrices (`400 x 500` grid, header
    `Geometry: (400,500)`, matching `MeshX = 400`, `MeshY = 500`,
    `PlotResolution = 1e-05` in the `.PowerDC` line) into
    `<stem>_Result_Files_<ts>/<stem>_Distribution_Text_Files/`:

    -   `Current_Density_<Layer>.txt` ($\text{A/mm}^2$)
    -   `Voltage_<Layer>.txt` ($\text{V}$)
    -   `Power_Density_<Layer>.txt` ($\text{W/mm}^2$)
    -   `Power_Loss_On_Layer_<Layer>_On_ALL_Nets_On_All_Structures.txt` and
        `Pin_Resistance.txt`
    -   plus `<stem>_Result_Files_<ts>/CSVFolder/GlobalViaCurrentDensity.csv`.

--------------------------------------------------------------------------------

## 2. Cadence PowerTree Workflows & Allegro Integration

PowerTree models hierarchical DC power distribution topologies (VRM ->
Inductors/Fets -> Sinks) from schematics or routed boards.

### 2.1 Headless Python CLI Execution

Run PowerTree batch commands using the bundled Python interface:

```bash
$SIGRITY_ROOT/tools.lnx86/bin/PowerTree.exe -b -PSPowerDC -NoUI -py run_powertree.py
```

### 2.2 Built-in AMM Workflows

PowerTree automation leverages the Advanced Model Manager (`AMM`) Python API:

-   `AMMWorkflowIC`: Defines active SoC / CPU / ASIC power pins and current sink
    envelopes.
-   `AMMWorkflowDiscrete`: Configures passive power components (inductors, sense
    resistors, ferrite beads).
-   `AMMWorkFlowVRM`: Sets up Buck / Boost / LDO regulators and output voltage
    setpoints.
-   `AMMWorkFlowConnector`: Defines board-to-board power headers and pin maps.
-   `AMMWorkFlowPage`: Assembles hierarchical schematic sheets into power trees.
-   `AMMWorkFlowSpice`: Links SPICE subcircuits for non-linear power stages.

### 2.3 HTML Report Generation

Export interactive visual power topology reports using standard templates:

```python
import PowerTree

tree = PowerTree.LoadTree("system_power.ptree")
tree.GenerateReport(
    template="PowerTree_Report_Template_Default.htm",
    output="power_topology_report.html",
)
```

### 2.4 Allegro Canvas / Cockpit Integration (SKILL & TCL)

Inside Allegro PCB Editor or Sigrity Allegro Cockpit:

-   **Pre-Layout Topology Extraction**:

    ```tcl
    sdaReliability::buildPowerTopology
    sdaReliability::extractPTree
    ```
-   **Post-Layout Extracted Topology**:

    ```bash
    # Enable post-layout extraction environment flag
    export CDS_ENABLE_POSTLAYOUT_POWER_TOPOLOGY=1
    ```

    ```tcl
    # In Allegro command shell:
    sdaReliability::extractSigPTree
    ```
-   Generates post-layout electrical connectivity trees mapping actual copper
    geometries back to logical power tree nodes.

--------------------------------------------------------------------------------

## 3. `sigrity-simulation` Guardrails, Doc-Only Tcl Branches & Lifecycle Script Reference

-   **(d) Async Job Flow, Collision Queue & Owned-PID Safety**: Jobs run in
    isolated workdirs (`<work_root>\<job_id>`) stamped with
    `.sigrity_mcp_token`. Preflight checks queue behind external Sigrity batch
    solver processes (`QUEUED` -> `RUNNING` -> `COMPLETED`/`FAILED`/`CANCELLED`)
    unless `allow_concurrent=True`. Poll async status and final payloads via
    `get_job_status(job_id)` and `get_job_result(job_id)` (plus `list_jobs`),
    retrieve remote artifacts via `fetch_job_files(job_id)`, and parse outputs
    via `parse_result` (`touchstone`, `pdc_rm_csv`, `pdc_sink_csv`,
    `spd_sections`, `xml`, `batch_log`). `cancel_job` and `close_app` terminate
    **only** numeric PIDs recorded by this server and matched against
    `.sigrity_mcp_token` — never killing by image name.
-   **(e) `script_guard` Rules (`64 KB` Cap & Q9 Blocklist)**: Always call
    `run_app_script(..., dry_run=True)` first. `script_guard.py` enforces
    `<= 64 KB` (`65,536` B) and blocks: Tcl `exec`/`::exec`/hex-octal
    escapes/`eval`/`uplevel`/`interp`/`rename`/`load`/`open "|..."`/`socket`/
    `http` and `$var` dispatch; Python `subprocess`, `os.system`/`popen`/
    `spawn*`/`exec*`/`kill`, `ctypes`, `socket`, `winreg`, `urllib`/`http`,
    `shutil.rmtree`, `eval`/`exec`/`compile`/`__import__`, and dunder escapes;
    file deletes or renames outside the job workdir or with `..`;
    `taskkill`/`Stop-Process`/`tskill`/`wmic`; `HKLM`/`HKCU`/`reg` edits; and
    `CDS_LIC_FILE` / `LM_LICENSE_FILE` / `setx` mutations.
-   **(f) Host Selection, License Fast-Fail & Doc-Only Tcl Warnings**: `target`
    selects `LocalWindowsHost` on native Windows or `LocalLinuxHost`
    (`target="linux"`; missing config -> `HOST_NOT_CONFIGURED`, keeping
    catalog/dry-run usable). Call `check_license` first; licensed Classic suites
    pass `-wait:1` (`PowerDC`, `PowerSI`, `Clarity 3D Layout`,
    `LayoutWorkbench`, `XtractIM`), batch logs surface `LICENSE_UNAVAILABLE` /
    `LICENSE_WAIT`, and `capture_app_window` flags `Choose License Suites` /
    `No license available` / `LMF-02005` as `LICENSE_MODAL`. Typed templates
    emit `"documented syntax, not yet live-verified"` in `warnings` when
    touching the 15 `doc-only` Tcl branches (`OptimizePI`:
    `update simu -startFreq`, `load powerTree`, `apply powerTree`,
    `pwt::design open`; `XtractIM` `solve=True`: `begin Simul`,
    `update PGAnalysis -i`, `update ReturnNet -Auto`; `Clarity 3D Workbench`
    `solve=True`: `begin/end simulation -fileName`; optional flags:
    `set pdcAccuracyMode`, `process polygonSimplify`, `Rearrange portorder`,
    `update circuit`, `add pdcConPlaneLayer`, `-autoExportDist2Txt`).


Verified tool-calling code, filed by lifecycle category (see
`em_tool_router/references/tool_code_library.md`).

<!-- mdformat off(keep compact table rows) -->

| File | Category | Calling Language / API | Purpose |
| :--- | :--- | :--- | :--- |
| `scripts/query_sigrity_api.py` (`query_sigrity_api.py`) + `scripts/sigrity_api_catalog.json.gz` (`sigrity_api_catalog.json.gz`) | `00_api_catalog` | Python (stdlib) | `< 0.15 s` CLI over `15,300+` Schema 1.3/1.2 APIs across 11 layers & 16 solvers (`--layer`, `--solver`, `--verified`, `--search`, `--stats`, `--json`) |
| `scripts/setup_sigrity_mcp.py` (`setup_sigrity_mcp.py`) + `scripts/mcp/launch_sigrity_simulation_mcp.py` (`launch_sigrity_simulation_mcp.py`) + `scripts/mcp/server.py` (`server.py`) + `scripts/mcp/stdlib_mcp.py` (`stdlib_mcp.py`) | `01_launch_session` | `FastMCP` + Python (stdlib) | `--check`/`--register-mcp`/`--host`/`--dry-run` setup CLI and dual-transport 30-tool `sigrity-simulation` stdio MCP server |
| `scripts/mcp/app_registry.py` (`app_registry.py`) + `scripts/mcp/hosts.py` (`hosts.py`) + `scripts/mcp/jobs.py` (`jobs.py`) + `scripts/mcp/script_guard.py` (`script_guard.py`) + `scripts/mcp/knowledge.py` (`knowledge.py`) + `scripts/mcp/parsers.py` (`parsers.py`) + `scripts/mcp/typed_tools.py` (`typed_tools.py`) + `scripts/mcp/typed_parsers.py` (`typed_parsers.py`) | `00..06` | Python (stdlib) | 26-app CLI builder, host adapters, token-owned jobs, 64 KB `script_guard`, routing, 14 typed workflows, and output parsers |
| `scripts/01_launch_session/run_tool_session1.py` (`run_tool_session1.py`) | `01_launch_session` | Python (`subprocess`) | Session 1 launcher (`pythonw`) for Clarity 3D Workbench and BNP Viewer |
| `scripts/01_launch_session/cadence_license_suite_selector.py` (`cadence_license_suite_selector.py`) | `01_launch_session` | Python (`ctypes.windll.user32`) | Sanitizes `CDSROOT`/`PATH`, auto-selects `Choose License Suites`, queries Suite Manager, and captures DPI-aware window bitmaps |
| `scripts/02_geometry/clarity3d_box_lumped_probe.tcl` (`clarity3d_box_lumped_probe.tcl`) | `02..03` | Sigrity Tcl | Parametric box/sheet booleans, `-enablePec`, `assign lumpedPort`, bounding box, and `-freqBand` |
| `scripts/02_geometry/clarity3d_coax_build.tcl` (`clarity3d_coax_build.tcl`) | `02..03` | Sigrity Tcl | Parametric coaxial geometry, `create wavePort`, solver options, and linear sweep |
| `scripts/02_geometry/clarity3d_portonly_ds_stripline.tcl` (`clarity3d_portonly_ds_stripline.tcl`) | `02..04` | Sigrity Tcl | Modal `add WavePort -type {1}`, Djordjevic-Sarkar dielectric, and `.cur` impedance solve |
| `scripts/02_geometry/coax_vars.tcl` (`coax_vars.tcl`) | `02_geometry` | Sigrity Tcl | Shared parameter definitions sourced by Clarity 3D Workbench build/solve/GUI scripts |
| `scripts/02_geometry/powersi_spd_probe_cases.spd.txt` (`powersi_spd_probe_cases.spd.txt`) | `02..03` | `.spd` ASCII | `.spd` templates for `Trace`, PEC, `0.1 Ohm` `.Port`, `.SimulationParameters`, `.PartialCkt`, and `TraceCheck` |
| `scripts/02_geometry/powerdc_straight_trace_spd.py` (`powerdc_straight_trace_spd.py`) | `02_geometry` | Python (`.spd`) | Single-layer straight trace `.spd`, `.vars.tcl`, and `.as_drawn.json` generator |
| `scripts/02_geometry/powerdc_via_barrel_spd.py` (`powerdc_via_barrel_spd.py`) | `02_geometry` | Python (`.spd`) | Two-layer plated via `.spd` with `.PadStackDef`, `.vars.tcl`, and `.as_drawn.json` |
| `scripts/02_geometry/powersi_stripline_diff_spd.py` (`powersi_stripline_diff_spd.py`) | `02_geometry` | Python (`.spd`) | Coupled differential stripline `.spd`, `.vars.tcl`, and `.as_drawn.json` generator |
| `scripts/03_setup/clarity3d_advanced_setup_batch.tcl` (`clarity3d_advanced_setup_batch.tcl`) | `03..05` | Sigrity Tcl | PMC exterior, `RlcBoundaryCondition`, `.cmx` roughness, `farFieldFile3D`, and log sweep |
| `scripts/04_solve/clarity3d_solve.tcl` (`clarity3d_solve.tcl`) | `04_solve` | Sigrity Tcl | Opens `.3dem`, sets `DynamicClarity3dResource`, runs `begin/end simulation`, and saves |
| `scripts/04_solve/clarity3d_solve_list.tcl` (`clarity3d_solve_list.tcl`) | `04_solve` | Sigrity Tcl | Sequential batch solve of `CLARITY_PROJECTS` with `_FIT.S*P` verification |
| `scripts/04_solve/powerdc_rm_accuracy_irdrop_batch.tcl` (`powerdc_rm_accuracy_irdrop_batch.tcl`) | `03..05` | Sigrity Tcl | Headless PowerDC `ResistanceMeasurement` (`add pdcResist -csvfile`), accuracy mode, and IR-Drop with 2D grid export |
| `scripts/04_solve/powerdc_windows_batch.ps1` (`powerdc_windows_batch.ps1`) | `04_solve` | PowerShell | Headless `PowerDC.exe -noui -b -PSPowerDC -tcl` runner with log/CSV checks |
| `scripts/04_solve/powersi_extract_and_tracecheck_batch.tcl` (`powersi_extract_and_tracecheck_batch.tcl`) | `03..05` | Sigrity Tcl | Headless PowerSI S-parameter `EXTRACTION` (`.sNp`/`.bnp`) and 2D `TraceCheck` |
| `scripts/04_solve/pspice_bridge_s11_batch.py` (`pspice_bridge_s11_batch.py`) | `02..04` | Python + `psp_cmd.exe` | Directional-bridge S11 netlist generator/runner (`NUMDGT=8`, `.AC LIN`, CSDF) |
| `scripts/04_solve/pspice_four_print_batch.py` (`pspice_four_print_batch.py`) | `03..05` | Python + `psp_cmd.exe` | Bracketed nodes (`V([CAL])`), `.FOUR`, and multi-table `.PRINT AC` parser |
| `scripts/05_export/clarity3d_readback.py` (`clarity3d_readback.py`) | `05_export` | Python (`zipfile`, XML) | Parses `.3dem` `Project.xml`, `.control`, `Delta S` logs, and `_AFS_SampTmp_Sorted.S*P` |
| `scripts/05_export/powerdc_irdrop_read_sink_csv.py` (`powerdc_irdrop_read_sink_csv.py`) | `05_export` | Python (`csv`) | Parses `SinkPin.csv` and cross-checks `Sink.csv` for IR-drop runs |
| `scripts/06_capture/capture_windows_printwindow.py` (`capture_windows_printwindow.py`) | `06_capture` | Python (`PrintWindow`) | Captures window bitmaps by title or PID via Win32 `PrintWindow` to PNG |
| `scripts/06_capture/clarity3d_open_gui.tcl` (`clarity3d_open_gui.tcl`) | `06_capture` | Sigrity Tcl | Opens solved `.3dem` in Clarity 3D Workbench GUI |
| `scripts/06_capture/powerdc_layout_and_dialog_capture.py` (`powerdc_layout_and_dialog_capture.py`) | `06_capture` | Python + Sigrity Tcl | Exports `layoutViewWithZoomedRegion` PNGs and captures Stackup/Padstack dialogs |
| `scripts/06_capture/pspice_probe_add_traces_capture.py` (`pspice_probe_add_traces_capture.py`) | `06_capture` | Python (`pspice.exe`) | Opens `.csd` in PSpice Probe, adds traces via Win32 messages, and captures PNG |

<!-- mdformat on -->
