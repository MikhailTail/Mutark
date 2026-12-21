---
name: sigrity-simulation
description: Automates Cadence Sigrity (PowerDC, PowerSI, Clarity 3D, PowerTree, OptimizePI, Celsius, PSpice) and extracta via Tcl/.spd/MCP. Use when running Sigrity DCIR, PDN Z(f), 3D FEM, TraceCheck RLCG, or PSpice. Don't use for drawing Allegro PCBs (use cadence-allegro), Ansys (use ansys-simulation), ADS (use ads-simulation), or CST (use cst-simulation).
metadata:
  icon: 🔶
  logo: assets/logo.png
  publisher: google
---

> **Bundled CAD Plugin Note:** Standalone EM MCP server scripts (`scripts/mcp/*`, `scripts/setup_*_mcp.py`, `scripts/solver_progress.py`, `scripts/build_control_paths.py`) are omitted from this consolidated archive because the `cad` plugin runs a single unified MCP server. Use the bundled `cad` MCP tools, `scripts/query_*_api.py` (backed by shared `em_tool_router/scripts/search_core.py`), and `scripts/0*` workflow templates.

# Cadence Sigrity & Allegro Automation Guide (`sigrity-simulation`)

Automates **Cadence Sigrity** and **Allegro** across **MCP
(`sigrity-simulation`)**, **PowerDC**, **PowerTree**, **PowerSI**, **Clarity 3D
Layout**, **Clarity 3D Workbench**, **Clarity 3D Transient**, **OptimizePI**,
**XtractIM**, **Broadband SPICE**, **Celsius**, **PSpice**, **SPDLinks
translators**, and **Allegro ECAD utilities (`extracta`, `techfile`)**.

-   **Routing & API Catalog Index**: Call `recommend_control_path` ->
    `search_sigrity_api` -> `get_sigrity_api_detail` when `sigrity-simulation`
    MCP is loaded, or run `python3 scripts/query_sigrity_api.py` (or
    `../em_tool_router/scripts/query_eda_api.py --vendor sigrity` /
    `search_eda_api(vendor="sigrity")`) across `14,200+` Schema 1.4 entries
    spanning all valid `--layer` codes (**8 Schema 1.2 core layers**:
    `sigrity_tcl`, `clarity_tcl`, `celsius_tcl`, `spd_format`, `amm_python`,
    `sda_tcl`, `cli`, `pspice_netlist`; plus Schema 1.3 `clarity_python`,
    `commander_json`, `t2b_format`), all valid `--solver` codes (**12 Schema 1.2
    core solvers**: `powerdc`, `powersi`, `clarity3d_layout`,
    `clarity3d_workbench`, `powertree`, `optimize_pi`, `xtractim`,
    `broadband_spice`, `celsius`, `pspice`, `extracta`, `common`; plus Schema
    1.3 `clarity3d_transient`, `xcitepi`, `t2b`, `spdgen`), and `--verified`
    status (`live-verified`, `doc-only`, `NOT verified`). See Section 7 for 11
    guides and 4 JSON schemas/maps.

--------------------------------------------------------------------------------

## Hard Guardrails (3 Mandatory Rules)

1.  **Guardrail 1 (Route First & Never Guess Sigrity Signatures)**: Call
    `recommend_control_path` + `search_sigrity_api` (or run `python3
    scripts/query_sigrity_api.py --search "<keywords>" [--layer <layer>]
    [--solver <solver>] [--verified <status>] [--json] [--stats]`; when
    explaining CLI catalog usage, enumerate the full valid `--layer` and
    `--solver` code lists above without abbreviating, and treat `NOT verified`
    entries such as `sigrity::export networkRLGC` as unsupported in batch mode —
    use PowerSI 2D `TraceCheck` instead) before authoring any `.tcl`, `.spd`,
    `.py`, or `.cir` script. Every `sigrity::` Tcl command, `.spd` block,
    `AMMWorkflow*` call, MCP tool call, or batch CLI flag MUST come verbatim
    from the **Quick Start: Cadence Sigrity Task & API Matrix** below or
    two-stage catalog lookup: (a) `search_sigrity_api(query, limit=8)` -> (b)
    pick `id` and call `get_sigrity_api_detail(ids)` to hydrate untruncated
    signatures, all sibling Tcl flag `family_members`, and `reference_files`
    (check refs if `truncated=true`). On zero matches or
    `no_confident_match=true`, run **one** broadened regex query and stop —
    never invent flags.
2.  **Guardrail 2 (Headless Batch CLI Families & License Suite Invariants)**:
    Classic Sigrity apps use `-noui -b [-PS<suite>] [-wait:1] -tcl|-py` and exit
    Tcl via `sigrity::exit -n`: pass `-noui -b -PSPowerDC -tcl <script.tcl>` to
    `PowerDC.exe`, `-noui -b -PSPowerSI_II -tcl <script.tcl>` to `PowerSI.exe`,
    and `-b -PSPowerDC -NoUI -py <script.py>` to Linux `PowerTree.exe` (on
    Windows standalone `PowerTree.exe` is GUI-only; run PowerTree Tcl inside
    `PowerDC.exe`/`OptimizePI.exe` via `powertree_run` or `AMM.exe -b -py`).
    CLI11 workbenches (`Clarity3DWorkbench.exe`, `FDTDDesigner.exe`,
    `Celsius3D.exe`, `CelsiusCFD.exe`) use `-b -n tcl|py <script>` (legacy
    `Clarity3DWorkbench.exe -tcl <script.tcl> -b NOGRAPH` also works) and exit
    via **`sigrity::close exe`**. **NEVER pass `-PSPowerSI_II` to
    `Clarity3DLayout.exe`** — it exits immediately with
    `rc=-2 (No license available)`; use `-PSClarity_3DSolverG` or omit the suite
    flag (`Clarity3DLayout.exe -noui -b -tcl <script.tcl>`).
3.  **Guardrail 3 (Geometry, Extraction & Result File Invariants)**:
    -   **PowerDC (`ResistanceMeasurement` vs `IRDropAnalysis`)**: Setting
        `sigrity::set pdcSimMode -ResistanceMeasurement {1} {!}` alone does
        **not** switch workflows; explicitly call `sigrity::update workflow
        -product {PowerDC} -workflowkey {ResistanceMeasurement} {!}`, define
        pairs with `sigrity::add pdcResist` (no VRM or sink needed), save with
        `sigrity::save pdcResults`, and read `ResistValue` from
        `SimulationResult.xml` (`CSVFolder/Resis.csv` cross-check; never
        `Sink.csv` or `SinkPin.csv`). Use `-workflowkey {IRDropAnalysis}`
        (`sigrity::add pdcVRM`, `sigrity::add pdcSink`, `sigrity::add pdcROhm`)
        only for active VRM/Sink voltage drop.
    -   **PowerSI Broadband PDN Touchstone Trap**: PowerSI writes 4 `.sNp` files
        (`*_S.sNp`, `*_DC.sNp`, `*_DCfitted.sNp`, `*_DCfitted_Customized.sNp`).
        Always consume **`*_DCfitted_Customized.sNp`** (starts at **`0 Hz`**),
        **NEVER** `*_DCfitted.sNp` or `*_S.sNp` (`1000 Hz` start, missing DC).
        Short Buck inductors via
        `sigrity::update circuit -manual {enable} {<L>} {!}` +
        `sigrity::update circuit -model {short} {<L>} {!}` (never delete `<L>`).
        Keep port creation order `PORT_ROLE_ORDER = ("soc", "pmic", "sense")`.
    -   **Clarity 3D Layout / PowerSI Cutout & Layer Pruning**:
        `-MarginForCutByNet` is in **meters** (`{0.01}` = 10 mm; `{0.005}` = 5
        mm), whereas `.spd` coordinates are in **mm**. **NEVER run
        `sigrity::process polygonSimplify -net {GND}`** after cutout (causes
        narrow-neck vertex self-intersections and amputates ground lobes);
        **ALWAYS run `sigrity::process shape {!}` immediately before
        `sigrity::save`** after `sigrity::delete layer`.
    -   **RLCG Extraction (`TraceCheck` vs `networkRLGC`)**:
        `sigrity::export networkRLGC` is **NOT verified** in PowerSI batch mode
        (writes labels only, no values); always use PowerSI 2D `TraceCheck`
        (`sigrity::update workflow -product {PowerSI} -workflowkey {TraceCheck}
        {!}`, `sigrity::update net selected 1 {<net>} {!}`, `sigrity::update
        option -isCoupline {1} -isImpedance {1} -netsForTraceCheck {allSignal}
        {!}`; never
        `sigrity::switch workflow -product {PowerSI} -key {TraceCheck}`,
        `sigrity::selectNet -All {1} {!}`, or
        `-SimMode {ImpedanceCheck CouplingCheck}`), reading `<stem>_Trace/`
        (`DiffImpSum`, `ImpSum`, `CplSum`, and `<SegL>`/`<SegC>` in
        `TraceCKResult_*.xml`).

--------------------------------------------------------------------------------

## Quick Start: Cadence Sigrity Task & API Matrix

<!-- mdformat off(keep single-line Quick Start matrix rows) -->

| Task / Scenario | Solver & Layer | Primary Verified MCP / API / CLI | Reference / Script |
| :--- | :--- | :--- | :--- |
| **01. Search Sigrity API Catalog (`14,200+` Entries)** | All (`--layer`, `--solver`) | MCP `recommend_control_path`, `search_sigrity_api`, `get_sigrity_api_detail`; CLI `python3 scripts/query_sigrity_api.py --search "<query>" [--layer <l>] [--solver <s>] [--json]` | [query_sigrity_api.py](scripts/query_sigrity_api.py), `sigrity_layout_powerdc_powersi_tcl_catalog.md` |
| **02. License Seat Check & Suite Selection** | `common` / `cli` | MCP `check_license`, `describe_environment`; CLI `lmutil lmstat -c "$CDS_LIC_FILE" -f PowerDC`, `PowerDC.exe -noui -b -PSPowerDC -wait:1 -tcl` | [powerdc_powersi_and_clarity_api.md](references/powerdc_powersi_and_clarity_api.md), [cadence_license_suite_selector.py](scripts/01_launch_session/cadence_license_suite_selector.py) |
| **03. Convert Allegro `.brd` / `.mcm` / `.dsn` to `.spd`** | `extracta` / `cli`, `sigrity_tcl` | MCP `translate_to_spd`; CLI `brd2spd.exe`, `mcm2spd.exe`, `Dsn2SpdCon.exe -b`, `sigrity::import -ImportBrd {<board.brd>} {!}` | `sigrity_batch_cli_and_translators_catalog.md`, [powersi_clarity_pspice_and_extracta.md](references/powersi_clarity_pspice_and_extracta.md) |
| **04. Merge Package (`.mcm`) onto Board (`.brd`)** | `powersi` / `sigrity_tcl` | `sigrity::import PKG -Name {<pkg.spd>} -method {SolderBall} {!}`, `sigrity::import connect` | `sigrity_layout_import_export_and_vrm_tcl_catalog.md`, [powersi_clarity_pspice_and_extracta.md](references/powersi_clarity_pspice_and_extracta.md) |
| **05. PowerDC Resistance Measurement (RM)** | `powerdc` / `sigrity_tcl` | MCP `powerdc_resistance_measurement`; Tcl `sigrity::update workflow -product {PowerDC} -workflowkey {ResistanceMeasurement} {!}`, `sigrity::set pdcSimMode -ResistanceMeasurement {1} {!}`, `sigrity::add pdcResist -csvfile <rm.csv> {!}` -> `ResistValue` in `SimulationResult.xml` / `Resis.csv` | [powerdc_and_powertree_workflows.md](references/powerdc_and_powertree_workflows.md), [powerdc_rm_accuracy_irdrop_batch.tcl](scripts/04_solve/powerdc_rm_accuracy_irdrop_batch.tcl) |
| **06. PowerDC Active VRM/Sink IR-Drop** | `powerdc` / `sigrity_tcl` | MCP `powerdc_irdrop`; CLI `PowerDC.exe -noui -b -PSPowerDC -tcl`, `-workflowkey {IRDropAnalysis}`, `sigrity::add pdcVRM`, `sigrity::add pdcSink`, `sigrity::add pdcROhm` | [powerdc_and_powertree_workflows.md](references/powerdc_and_powertree_workflows.md), [powerdc_irdrop_read_sink_csv.py](scripts/05_export/powerdc_irdrop_read_sink_csv.py) |
| **07. PowerSI Broadband PDN $Z(f)$ (`0 Hz`..`1 GHz`)** | `powersi` / `sigrity_tcl` | MCP `powersi_extract_sparams`; CLI `PowerSI.exe -noui -b -PSPowerSI_II -tcl`, `sigrity::add freq -start {0} -end {1e9} -flag {adaptive}` -> consume `*_DCfitted_Customized.sNp` (`0 Hz` start) | [powersi_clarity_pspice_and_extracta.md](references/powersi_clarity_pspice_and_extracta.md), [powersi_extract_and_tracecheck_batch.tcl](scripts/04_solve/powersi_extract_and_tracecheck_batch.tcl) |
| **08. Short Buck Inductor in `.spd` Without Deleting** | `powersi` / `sigrity_tcl` | `sigrity::update circuit -manual {enable} {<L>} {!}`, `sigrity::update circuit -model {short} {<L>} {!}` | `sigrity_layout_import_export_and_vrm_tcl_catalog.md`, [powersi_clarity_pspice_and_extracta.md](references/powersi_clarity_pspice_and_extracta.md) |
| **09. PowerSI 2D `TraceCheck` Impedance & Coupled $L, C$** | `powersi` / `sigrity_tcl` | MCP `powersi_tracecheck`; Tcl `sigrity::update workflow -product {PowerSI} -workflowkey {TraceCheck} {!}`, `sigrity::move net {GroundNets} {GND} {!}`, `sigrity::add diffPair {<P>} {<N>} {!}`, `sigrity::update net selected 1 {<net>} {!}`, `sigrity::update option -isCoupline {1} -isImpedance {1} -netsForTraceCheck {allSignal} {!}` -> `<stem>_Trace/` | [powersi_clarity_pspice_and_extracta.md](references/powersi_clarity_pspice_and_extracta.md), [powersi_extract_and_tracecheck_batch.tcl](scripts/04_solve/powersi_extract_and_tracecheck_batch.tcl) |
| **10. Clarity 3D Layout 7-Stage Cutout & `3DFEMPort`** | `clarity3d_layout` / `sigrity_tcl` | MCP `clarity3d_layout_solve`; CLI `Clarity3DLayout.exe -noui -b -tcl` (NEVER `-PSPowerSI_II`), `-MarginForCutByNet {0.01}` (meters), `sigrity::add 3DFEMPort -PortType {coaxial}`, `sigrity::process shape {!}` before `sigrity::save` | [powerdc_powersi_and_clarity_api.md](references/powerdc_powersi_and_clarity_api.md), `sigrity_layout_options_and_checks_tcl_catalog.md` |
| **11. Clarity 3D Workbench 3D FEM & Distributed CPUs** | `clarity3d_workbench` / `clarity_tcl` | MCP `clarity3d_workbench_solve`; CLI `Clarity3DWorkbench.exe -b -n tcl <run.tcl>` (or `-tcl <run.tcl> -b NOGRAPH`), `create wavePort`, `sigrity::update simulationBasicOptions -enableOutputTouchstone1 {1}`, `sigrity::update DynamicClarity3dResource -smt {0} -local -cn {localhost} -cpus <N>`, `sigrity::close exe` | `sigrity_clarity3d_and_celsius_tcl_catalog.md`, [clarity3d_coax_build.tcl](scripts/02_geometry/clarity3d_coax_build.tcl), [clarity3d_solve.tcl](scripts/04_solve/clarity3d_solve.tcl) |
| **12. PowerTree Batch Python/Tcl & Allegro Cockpit** | `powertree` / `amm_python`, `sda_tcl` | MCP `powertree_run`; Linux CLI `PowerTree.exe -b -PSPowerDC -NoUI -py <script.py>`, `AMMWorkflow*`, `sdaReliability::buildPowerTopology`, `sdaReliability::extractPTree`, `sdaReliability::extractSigPTree` | [powerdc_and_powertree_workflows.md](references/powerdc_and_powertree_workflows.md), `sigrity_batch_cli_and_translators_catalog.md` |
| **13. OptimizePI, XtractIM & Broadband SPICE** | `optimize_pi`, `xtractim`, `broadband_spice` | MCP `optimizepi_run`, `xtractim_run`, `broadband_spice_fit`; Tcl `sigrity::update workflow -product {OptimizePI} -workflowkey {PostLayoutDecap} {!}`, `BbsCon.exe -b` | `sigrity_layout_powerdc_powersi_tcl_catalog.md` |
| **14. Celsius 2D/3D Electro-Thermal & CFD** | `celsius` / `celsius_tcl` | MCP `celsius_run`; CLI `Celsius3D.exe -b -n tcl`, `Commander.exe -jsonlog`, `sigrity::update workflow -product {PowerDC} -workflowkey {ElectricalThermalCoSim}` | `sigrity_clarity3d_transient_and_celsius_tcl_catalog.md`, `sigrity_clarity3d_ports_mesh_and_sim_tcl_catalog.md` |
| **15. PSpice Batch DC/AC/Transient Sweep** | `pspice` / `pspice_netlist`, `cli` | MCP `pspice_run`; CLI `psp_cmd.exe -r <file.cir>`, `.OPTIONS NUMDGT=8`, `.PRINT DC V([CAL])` (bracket alphanumeric nodes; prefix `25E0`/`25F` as `N_25E0`/`N_25F`) | [powersi_clarity_pspice_and_extracta.md](references/powersi_clarity_pspice_and_extracta.md), [pspice_four_print_batch.py](scripts/04_solve/pspice_four_print_batch.py) |
| **16. Allegro Headless `.brd` & `.spd` Geometry** | `extracta` / `cli`, `spd_format` | MCP `allegro_extracta`; CLI `extracta.exe <board.brd> <view_spec.txt> <geometry_dump.txt>`, `techfile`, `.spd` ASCII generators | `sigrity_spd_format_and_batch_cli_catalog.md`, [powerdc_straight_trace_spd.py](scripts/02_geometry/powerdc_straight_trace_spd.py) |

<!-- mdformat on -->

> [!TIP] **Instant Catalog Search (`< 0.15 s`)**:
>
> ```bash
> python3 scripts/query_sigrity_api.py --layer sigrity_tcl --solver powerdc --search "pdcResist|ResistanceMeasurement"
> python3 scripts/query_sigrity_api.py --stats --json
> ```

--------------------------------------------------------------------------------

## 1. Cadence PowerDC Automation

PowerDC simulates DC power distribution networks across three workflows:

1.  **Resistance Measurement (RM)**: Switch via `sigrity::update workflow
    -product {PowerDC} -workflowkey {ResistanceMeasurement} {!}` +
    `sigrity::set pdcSimMode -ResistanceMeasurement {1} {!}` (`pdcSimMode` alone
    does **not** switch workflows). Define pin-to-pin (`L2L`, `U1.1` to `U2.1`)
    or multi-pin (`U1.1;U1.2`) pairs via
    `sigrity::add pdcResist -csvfile <rm.csv> {!}` (zero VRM/sink currents
    needed), save with `sigrity::save pdcResults`, and read `ResistValue` under
    `RESISTResults/RESISTANCE` in `SimulationResult.xml` (`CSVFolder/Resis.csv`
    cross-check; never `Sink.csv` or `SinkPin.csv`).
2.  **IR-Drop** (active DC voltage drop, not passive DCR): Switch via
    `sigrity::update workflow -product {PowerDC} -workflowkey {IRDropAnalysis}
    {!}` with `sigrity::add pdcVRM`, `sigrity::add pdcSink`, and
    `sigrity::add pdcROhm`; export 2D spatial ASCII grids via
    `sigrity::add pdcConPlaneLayer {<Layer>} {!}`,
    `sigrity::update option -autoExportDist2Txt {1} {!}`, and
    `sigrity::update option AutoExportDistFormat {1} {!}`.
3.  **Electro-Thermal**: Coupled Joule heating and temperature-dependent copper
    conductivity $\rho(T) = \rho_0 [1 + \alpha (T - T_0)]$.

```bash
lmutil lmstat -c "$CDS_LIC_FILE" -f PowerDC
PowerDC.exe -noui -b -PSPowerDC -wait:1 -tcl run_powerdc.tcl
# Linux Xvfb layout capture: Xvfb :199 -screen 0 1920x1080x24 & DISPLAY=:199 SigritySuite.exe --powerdc -PSPowerDC board_rm.spd
```

Hand-written `.spd` files for PowerDC must end with `.EndPowerDC`, and Tcl batch
scripts must finish with `sigrity::exit -n`.

--------------------------------------------------------------------------------

## 2. Cadence PowerTree Automation

PowerTree models hierarchical DC power topologies (VRM -> Inductors -> Sinks).

-   **Headless Execution**: On Linux, run
    `$SIGRITY_ROOT/tools.lnx86/bin/PowerTree.exe -b -PSPowerDC -NoUI -py
    run_powertree.py`. On Windows, standalone `tools\bin\PowerTree.exe` is
    **GUI-only**; execute headless PowerTree Tcl
    (`sigrity::pwt::design new/add/save`, `sigrity::pwt::startComponents add`,
    `sigrity::pwt::tree build`) inside `PowerDC.exe` (`powertree_run`) or AMM
    Python via `AMM.exe -b -py`.
-   **AMM Python Workflows & Reports**: `AMMWorkflow` (`load_workspace`,
    `save_workspace` on `.ammx`), `AMMWorkflowIC`, `AMMWorkflowDiscrete`,
    `AMMWorkFlowVRM`, `AMMWorkFlowConnector`, `AMMWorkFlowPage`,
    `AMMWorkFlowSpice`, and HTML report template
    `PowerTree_Report_Template_Default.htm`.
-   **Allegro Canvas / Cockpit**: Pre-layout uses
    `sdaReliability::buildPowerTopology` + `sdaReliability::extractPTree`;
    post-layout sets `CDS_ENABLE_POSTLAYOUT_POWER_TOPOLOGY=1` and runs
    `sdaReliability::extractSigPTree`.

--------------------------------------------------------------------------------

## 3. Cadence PowerSI, Clarity 3D & PSpice

### 3.1 PowerSI 2D TraceCheck & Broadband PDN Sweeps

-   **2D `TraceCheck`**: Run
    `PowerSI.exe -noui -b -PSPowerSI_II -tcl run_powersi.tcl` (or
    `SigritySuiteCon.exe --powersi -noui -b -PSPowerSI_II -tcl`). Signal nets
    are active by default — **never** call `sigrity::move net SignalNets <net>`.
    Move reference ground via `sigrity::move net {GroundNets} {GND} {!}` +
    `sigrity::add diffPair {D_P} {D_N} {!}`, select nets with
    `sigrity::update net selected 1 {<net>} {!}`, and run
    `sigrity::update workflow -product {PowerSI} -workflowkey {TraceCheck} {!}`
    +   `sigrity::update option -isCoupline {1} -isImpedance {1}
        -netsForTraceCheck {allSignal} {!}` -> outputs `<stem>_Trace/`
        (`DiffImpSum`, `ImpSum`, `CplSum`, and `<SegL>`/`<SegC>` in
        `TraceCKResult_*.xml`; `sigrity::export networkRLGC` is **NOT
        verified**).
-   **Broadband PDN (`0 Hz`..`1–3 GHz`)**: Use logarithmic (`50–100`
    points/decade from `0 Hz` to `1–3 GHz`) or adaptive
    (`sigrity::add freq -start {0} -end {1e9} -flag {adaptive} {!}`) sweeps with
    $0.1\,\Omega$ port impedance and
    `PORT_ROLE_ORDER = ("soc", "pmic", "sense")`. Always consume
    **`*_DCfitted_Customized.sNp`** (`0 Hz` start; never `*_DCfitted.sNp` or
    `*_S.sNp` at `1000 Hz`). Short Buck inductors via
    `sigrity::update circuit -manual {enable} {<L>} {!}` +
    `sigrity::update circuit -model {short} {<L>} {!}`. Merge `.mcm` onto `.brd`
    via `sigrity::import PKG -Name {<pkg.spd>} -method {SolderBall} {!}` +
    `sigrity::import connect`.

### 3.2 Clarity 3D Workbench & Clarity 3D Layout

-   **Clarity 3D Workbench (`Clarity3DWorkbench.exe`)**: Invoke via modern CLI11
    `<SIGRITY_ROOT>/tools/bin/Clarity3DWorkbench.exe -b -n tcl build.tcl` or
    legacy
    `<SIGRITY_ROOT>/tools/bin/Clarity3DWorkbench.exe -tcl build.tcl -b NOGRAPH`,
    and exit Tcl via **`sigrity::close exe`**. Define terminal wave ports
    (`create wavePort`), enable Touchstone output
    (`sigrity::update simulationBasicOptions -enableOutputTouchstone1 {1}`), set
    `-wave3DSettingWaveportOnly {0}` for full 3D FEM, and call `sigrity::update
    DynamicClarity3dResource -smt {0} -local -cn {localhost} -cpus <N>`
    **before** `begin simulation` so `<proj>.config` is written. Archive
    `.3dem` + `.config` + `<proj>_clarity_sim/` as `<study>_clarity3d.zip`.
-   **Clarity 3D Layout (`Clarity3DLayout.exe`)**: Prepend
    `<CDS_SPB_ROOT>/tools/bin` to `PATH` for `extracta.exe` and invoke
    `Clarity3DLayout.exe -noui -b -tcl solve.tcl` (**NEVER** `-PSPowerSI_II`).
    Follow the 7-stage flow (`3DFEMExtraction`): (1) stackup/`.cmx` thickness in
    **meters**; (2) `move net {GroundNets} {GND} {!}` + `set netdisable`; (3)
    `add cktDef` / `ElementAssign`; (4) cutout (`-MarginForCutByNet {0.01}` in
    **meters** or flat meter list in `sigrity::cut addCuttingPolygon`,
    `-RemoveViaAndPads {0}`, `sigrity::delete net -disabled {!}`); (5) coaxial
    ports (`sigrity::add 3DFEMPort -PortType {coaxial}`, omit `-LumpPortHeight`,
    `sigrity::Rearrange portorder`); (6) `-DispersiveType {2}`,
    `-EnforceCausality {1}`; (7) `delete layer` followed immediately by
    **`sigrity::process shape {!}`** before `sigrity::save` (never
    `polygonSimplify -net {GND}`).

### 3.3 PSpice Batch & 4. Allegro ECAD Utilities

-   **PSpice (`psp_cmd.exe -r <file.cir>`)**: Check `JOB CONCLUDED` in `.out`;
    set `.OPTIONS NUMDGT=8` for 8–9 digit `.PRINT`/`.FOUR` tables; bracket
    alphanumeric nodes (`.PRINT DC V([CAL])`, `VM([NB1])`); prefix
    scientific/unit collision net names (`25E0` -> `25.0`, `25F` -> `25e-15`) as
    `N_25E0`, `N_25F`.
-   **Allegro Headless Utilities**: Geometry dump via
    `extracta board.brd view_spec.txt geometry_dump.txt`; constraint `.dcf` sync
    via `techfile -e constraints.dcf board.brd` and
    `techfile -c constraints.dcf -o updated_board.brd board.brd`.

--------------------------------------------------------------------------------

## 5. MCP First (`sigrity-simulation`), Script Fallback

Use **`sigrity-simulation`** MCP when loaded; otherwise fall back to
`scripts/query_sigrity_api.py`, `scripts/setup_sigrity_mcp.py`, and the verified
Tcl/Python scripts.

-   **(a) Self-Service Setup & Day-0 Stdlib Fallback**: Plugin installs register
    `sigrity-simulation` via `mcp_config.json`, which passes
    `${PLUGIN_ROOT}/skills/sigrity_simulation/scripts/mcp/launch_sigrity_simulation_mcp.py`
    in `args` (to Python directly or through the plugin's launcher) because
    `${PLUGIN_ROOT}` expands only in `args`/`env`/`cwd`, not `command`. The
    launcher uses `FastMCP` when `mcp` is installed (optional `--install`) and
    falls back on Day 0 to zero-dependency `stdlib_mcp.py`
    (`PYTHONDONTWRITEBYTECODE=1`, pure JSON-RPC 2.0 `stdout`).

    ```bash
    python3 scripts/setup_sigrity_mcp.py --check [--json] [--install]
    python3 scripts/setup_sigrity_mcp.py --register-mcp [--config <path>] [--dry-run]
    ```


-   **(b) Typed vs Generic Tools (30-Tool Registry)**: Start with
    `recommend_control_path` -> `search_sigrity_api` ->
    `get_sigrity_api_detail`. Prefer the **14 typed workflow tools** for
    standard solver flows (they enforce workflow keys, `-PS<suite>`, `-wait:1`,
    unit scaling, output parsers, and `dry_run=True` preview). Drop to the **5
    generic 26-app tools** (`list_apps`, `launch_app`, `run_app_script`,
    `capture_app_window`, `close_app`) only for custom Tcl/AMM scripts, Session
    1 GUI capture, or apps without a dedicated typed tool.

<!-- mdformat off(keep compact 30-tool table rows) -->

| Group | Tools | Annotation | When to Use |
| :--- | :--- | :--- | :--- |
| **Discovery & Env (5)** | `recommend_control_path`, `search_sigrity_api`, `get_sigrity_api_detail`, `describe_environment`, `check_license` | `readOnly` | Route task -> layer, search & hydrate catalog signatures/flags (`--verified`), inspect install roots, check FlexLM seats |
| **Typed Solvers (14)** | `powerdc_resistance_measurement`, `powerdc_irdrop`, `powersi_extract_sparams`, `powersi_tracecheck`, `clarity3d_workbench_solve`, `clarity3d_layout_solve`, `powertree_run`, `optimizepi_run`, `celsius_run`, `xtractim_run`, `broadband_spice_fit`, `translate_to_spd`, `allegro_extracta`, `pspice_run` | `safeExecute` | Primary solver workflows (`dry_run=True` preview -> `dry_run=False` run) across PI, SI/3D FEM, Thermal, Package, Translators, `extracta`, and PSpice |
| **Generic 26-App (5)** | `list_apps`, `capture_app_window` (`readOnly`); `launch_app`, `run_app_script` (`safeExecute`); `close_app` (`destructive`) | Mixed | Long-tail `tcl`/`python`/`cli`/`json` scripts across all 23 batch apps + Session 1 GUI launch/PrintWindow capture across all 26 Start Menu apps |
| **Jobs & Parsers (6)** | `list_jobs`, `get_job_status`, `get_job_result`, `parse_result` (`readOnly`); `fetch_job_files` (`safeExecute`); `cancel_job` (`destructive`) | Mixed | Poll async `job_id` state, retrieve remote outputs, parse `touchstone` / `pdc_rm_csv` / `pdc_sink_csv` / `spd_sections` / `xml` / `batch_log` |

<!-- mdformat on -->

-   **(c) CLI Families & the 3 GUI-Only Start Menu Apps (`sigrity_apps.json`)**:
    `23` of `26` Start Menu apps support headless batch across `classic_sigrity`
    (`-noui -b [-PS<suite>] [-wait:1] -tcl|-py`, exit `sigrity::exit -n`),
    `cli11_workbench` (`-b -n tcl|py`, exit `sigrity::close exe`), and console
    companions (`AmLibGen -b`, `BbsCon -b`, `*2SpdCon -b`, `SPDLinksCon -b`,
    `XcitePICon -b -PSXcitePI_ExtractionC -tcl`, `Commander -jsonlog`, `T2B -v`,
    `cda -version`). Exactly **3 Windows Start Menu apps are GUI-only**
    (`GUI_ONLY_APP` in batch mode):
    1.  **`PowerTree`** (`tools\bin\PowerTree.exe`): ignores batch flags on
        Windows; run PowerTree Tcl (`sigrity::pwt::*`) inside `PowerDC` or AMM
        Python via `powertree_run`.
    2.  **`Sigrity Suite Manager`** (`tools\bin\SigritySuiteManager.exe`): use
        `check_license` headlessly or `launch_app(mode="gui_session1")`.
    3.  **`Celsius EC Solver Control Center`** (`ControlCentre.exe -show`): use
        `Commander.exe -jsonlog` (`Celsius EC Solver`) or `celsius_run` for
        headless batch solves.
-   **(d) Async Jobs & Owned-PID Safety**: Jobs run in isolated
    `.sigrity_mcp_token` workdirs (`<work_root>\<job_id>`), queueing behind
    active external Sigrity batch processes (`QUEUED` -> `RUNNING` ->
    `COMPLETED`/`FAILED`/`CANCELLED`) unless `allow_concurrent=True`. Poll
    `get_job_status`/`get_job_result`, fetch via `fetch_job_files`, and parse
    via `parse_result`. `cancel_job` and `close_app` kill **only** numeric PIDs
    matching `.sigrity_mcp_token` — never by image name.
-   **(e) `script_guard` (`64 KB` Cap)**: Always run
    `run_app_script(..., dry_run=True)` first. `script_guard.py` (`<= 65,536` B)
    blocks Tcl `exec`/`eval`/`uplevel`/`interp`/`socket`, Python
    `subprocess`/`os.system`/`ctypes`/`socket`/`winreg`/`shutil.rmtree`/`eval`/dunders,
    out-of-workdir or `..` deletes/renames, `taskkill`/`Stop-Process`, registry
    edits, and `CDS_LIC_FILE`/`LM_LICENSE_FILE`/`setx` mutations (full token
    list in Section 3 of
    [powerdc_and_powertree_workflows.md](references/powerdc_and_powertree_workflows.md)).
-   **(f) Host, License Fast-Fail & `doc-only` Warnings**: `target` routes to
    `LocalWindowsHost` on Windows or `LocalLinuxHost` (`target="linux"`;
    `HOST_NOT_CONFIGURED` keeps catalog/dry-run usable). Call `check_license`
    first; Classic suites pass `-wait:1`, surfacing `LICENSE_UNAVAILABLE` /
    `LICENSE_WAIT` / `LICENSE_MODAL` (`LMF-02005`). Typed templates emit
    `"documented syntax, not yet live-verified"` on 15 `doc-only` Tcl branches
    (Section 3 of
    [powerdc_and_powertree_workflows.md](references/powerdc_and_powertree_workflows.md)).


--------------------------------------------------------------------------------

## 6. Scripts

Verified tool-calling code by lifecycle stage
(`em_tool_router/references/tool_code_library.md`; full 28-script breakdown in
Section 3 of
[powerdc_and_powertree_workflows.md](references/powerdc_and_powertree_workflows.md)).

<!-- mdformat off(keep compact grouped script index) -->

| Stage | Bundled Scripts | Primary Scope |
| :--- | :--- | :--- |
| **`00_api_catalog`** | [query_sigrity_api.py](scripts/query_sigrity_api.py), `sigrity_api_catalog.json.gz` | `< 0.15 s` CLI over `14,200+` Schema 1.4 APIs across 11 layers & 16 solvers (`--layer`, `--solver`, `--verified`, `--search`, `--stats`, `--json`) |
| **`01_launch_session` & MCP** | `setup_sigrity_mcp.py`, `launch_sigrity_simulation_mcp.py`, `server.py`, `stdlib_mcp.py`, `app_registry.py`, `hosts.py`, `jobs.py`, `script_guard.py`, `knowledge.py`, `parsers.py`, `typed_tools.py`, `typed_parsers.py`, [run_tool_session1.py](scripts/01_launch_session/run_tool_session1.py), [cadence_license_suite_selector.py](scripts/01_launch_session/cadence_license_suite_selector.py) | 30-tool `sigrity-simulation` MCP server, 26-app CLI builder, 64 KB `script_guard`, Session 1 GUI launcher, and `Choose License Suites` helper |
| **`02_geometry` & `03_setup`** | [clarity3d_box_lumped_probe.tcl](scripts/02_geometry/clarity3d_box_lumped_probe.tcl), [clarity3d_coax_build.tcl](scripts/02_geometry/clarity3d_coax_build.tcl), [clarity3d_portonly_ds_stripline.tcl](scripts/02_geometry/clarity3d_portonly_ds_stripline.tcl), [coax_vars.tcl](scripts/02_geometry/coax_vars.tcl), [powersi_spd_probe_cases.spd.txt](scripts/02_geometry/powersi_spd_probe_cases.spd.txt), [powerdc_straight_trace_spd.py](scripts/02_geometry/powerdc_straight_trace_spd.py), [powerdc_via_barrel_spd.py](scripts/02_geometry/powerdc_via_barrel_spd.py), [powersi_stripline_diff_spd.py](scripts/02_geometry/powersi_stripline_diff_spd.py), [clarity3d_advanced_setup_batch.tcl](scripts/03_setup/clarity3d_advanced_setup_batch.tcl) | Clarity 3D lumped/wavePort/DS-stripline/PMC/roughness Tcl and `.spd` trace, plated-via, diff-stripline, and `TraceCheck` generators |
| **`04_solve`** | [clarity3d_solve.tcl](scripts/04_solve/clarity3d_solve.tcl), [clarity3d_solve_list.tcl](scripts/04_solve/clarity3d_solve_list.tcl), [powerdc_rm_accuracy_irdrop_batch.tcl](scripts/04_solve/powerdc_rm_accuracy_irdrop_batch.tcl), [powerdc_windows_batch.ps1](scripts/04_solve/powerdc_windows_batch.ps1), [powersi_extract_and_tracecheck_batch.tcl](scripts/04_solve/powersi_extract_and_tracecheck_batch.tcl), [pspice_bridge_s11_batch.py](scripts/04_solve/pspice_bridge_s11_batch.py), [pspice_four_print_batch.py](scripts/04_solve/pspice_four_print_batch.py) | Headless Clarity 3D `.3dem`, PowerDC RM & IR-drop, PowerSI S-param & `TraceCheck`, and PSpice (`NUMDGT=8`, `V([CAL])`) batch runners |
| **`05_export` & `06_capture`** | [clarity3d_readback.py](scripts/05_export/clarity3d_readback.py), [powerdc_irdrop_read_sink_csv.py](scripts/05_export/powerdc_irdrop_read_sink_csv.py), [capture_windows_printwindow.py](scripts/06_capture/capture_windows_printwindow.py), [clarity3d_open_gui.tcl](scripts/06_capture/clarity3d_open_gui.tcl), [powerdc_layout_and_dialog_capture.py](scripts/06_capture/powerdc_layout_and_dialog_capture.py), [pspice_probe_add_traces_capture.py](scripts/06_capture/pspice_probe_add_traces_capture.py) | `.3dem` & `SinkPin.csv` parsers, Win32 `PrintWindow` capture, `layoutViewWithZoomedRegion`, and PSpice Probe trace capture |

<!-- mdformat on -->

--------------------------------------------------------------------------------

## 7. References

<!-- mdformat off(keep compact table rows) -->

| File | When to Read | Lines |
| :--- | :--- | ---: |
| [powerdc_and_powertree_workflows.md](references/powerdc_and_powertree_workflows.md) | PowerDC `ResistanceMeasurement` vs `IRDropAnalysis`, PowerTree CLI/Cockpit workflows, `script_guard` & 15 `doc-only` branches, and 28-script reference | 311 |
| [powerdc_powersi_and_clarity_api.md](references/powerdc_powersi_and_clarity_api.md) | License-suite dialog, seat checks, `.spd` blocks, `-GlobalTemperature`, plated-via radii, `TraceCheck` diff-pairs, and Clarity 3D Layout cutout/`process shape` rules | 349 |
| [powersi_clarity_pspice_and_extracta.md](references/powersi_clarity_pspice_and_extracta.md) | PowerSI 2D `TraceCheck` (`SegL`/`SegC`), broadband PDN (`*_DCfitted_Customized.sNp`, Buck short, `SolderBall`), Clarity 3D, PSpice (`NUMDGT=8`, `V([CAL])`), and `extracta` | 650 |
| [sigrity_apps.json](references/sigrity_apps.json) + `sigrity_apps.schema.json` | 26-app Start Menu registry (`23` batch + `3` GUI-only), CLI families (`classic_sigrity`, `cli11_workbench`), license flags, exit commands | 1570 |
| [sigrity_control_paths.json](references/sigrity_control_paths.json) + `sigrity_control_paths.schema.json` | Routing table mapping Sigrity tasks to ranked `sigrity-simulation` MCP tools, scripts, Tcl/CLI templates, and solver traps | 676 |

<!-- mdformat on -->

