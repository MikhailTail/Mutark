# Multi-Vendor Cross-Tool Handoff Pipelines (`cross_tool_pipelines.md`)

This reference specifies the four canonical multi-vendor EM, SI, and PI
simulation pipelines indexed in `references/cross_tool_pipelines.json` and
served by the `em-tool-router` MCP tools
`list_cross_tool_pipelines(domain=..., skill=...)` and
`get_pipeline(pipeline_id=...)`.

Each stage hands off deterministic file artifacts across vendor boundaries and
enforces a mandatory numerical validation gate before the downstream solver is
invoked. Solver-specific CLI flags, Tcl/Python/VBA syntax, and modal/session
hygiene live in each owning specialist skill (`sigrity-simulation`,
`cst-simulation`, `ads-simulation`, `ansys-simulation`, and `cadence-allegro`).

--------------------------------------------------------------------------------

## 1. Pipeline Overview & MCP Discovery

Query structured pipeline definitions programmatically before orchestrating a
multi-solver study:

-   `list_cross_tool_pipelines(domain="pdn" | "hsio" | "pcb" | "dcir",
    skill="...")` — lists matching pipeline IDs, involved skills, MCP servers,
    and handoff artifact formats.
-   `get_pipeline(pipeline_id="...")` — returns the ordered stages, MCP tool
    names, input/output file formats, validation gates, correlation checks, and
    vendor-skill rule pointers.

<!-- mdformat off(table) -->

| Pipeline ID | Domain | Ordered Vendor Stages | Handoff Formats | Owning Skills |
| :--- | :--- | :--- | :--- | :--- |
| `pdn_transient_macromodel` | `pdn` | Cadence PowerSI -> CST IdEM -> Keysight ADS Circuit (or Spectre) | `.spd` -> `*_DCfitted_Customized.sNp` -> `.mod.h5` / `.cir` -> `.ds` | `sigrity-simulation` -> `cst-simulation` -> `ads-simulation` |
| `hsio_channel_extraction_to_eye` | `hsio` | Ansys HFSS 3D Layout (or Clarity 3D) -> Touchstone Audit -> Keysight ADS ChannelSim | `.aedb` / `.spd` -> `.s4p` / `.sNp` -> `.ibs` / `.ami` -> `.ds` | `ansys-simulation` / `sigrity-simulation` -> `ads-simulation` |
| `pcb_cross_tool_correlation` | `pcb` | Cadence Allegro `.brd` (`extracta` / `.spd`) -> CST PCB Studio or Ansys HFSS 3D Layout -> Touchstone Delta | `.brd` -> ASCII `.txt` / `.spd` -> `.cst` / `.aedb` -> `.sNp` | `cadence-allegro` + `sigrity-simulation` -> `cst-simulation` / `ansys-simulation` -> `ads-simulation` |
| `dc_ir_cross_solver_correlation` | `dcir` | Cadence PowerDC <-> Ansys SIwave-DC / Q3D Extractor -> Parity Table | `.spd` / `.brd` + `.aedb` / `.aedt` -> `SimulationResult.xml` + `.csv` | `sigrity-simulation` <-> `ansys-simulation` |

<!-- mdformat on -->

--------------------------------------------------------------------------------

## 2. `pdn_transient_macromodel` — PDN Broadband Extraction -> Passive Macromodel -> Transient Droop

**Aliases**: `pdn_macromodel`, `powersi_idem_ads`, `pdn_droop_transient`,
`powersi_to_idem_to_spice`

**When to Use**: Evaluating time-domain PDN voltage droop, VRM + decoupling
capacitor transient step response, or ASIC/chiplet dynamic load-current steps
starting from a physical `.brd` or `.spd` package/PCB layout.

1.  **Step 1 — DC-Anchored PDN S-Parameter Extraction (`sigrity-simulation`)**:
    -   **MCP Tools**: `powersi_extract_sparams`, `parse_result` on
        `sigrity-simulation`.
    -   **Handoff Artifact**: `.spd` / `.brd` -> `*_DCfitted_Customized.sNp`
        (Touchstone file containing an explicit `0 Hz` DC anchor row).
    -   **Validation Gate**: Confirm `*_DCfitted_Customized.sNp` begins at
        `0 Hz`, matches the expected VRM/decap/sink port count, passes
        `scripts/05_export/touchstone_z0_abcd.py --audit`, and exhibits physical
        DC resistance.
    -   **Specialist Skill Pointer**: Follow `sigrity-simulation` PowerSI PDN
        rules (`CalcDCPoint`, logarithmic sweep from DC, and explicit
        `GroundNets` assignment).
2.  **Step 2 — Causal Passive Rational Macromodel Fitting & SPICE Export
    (`cst-simulation`)**:
    -   **MCP Tools & Batch Executables**: `idem_fit`, `idem_passivity`,
        `idem_export_cir`, `idem_check_accuracy` on `cst-simulation` (Windows
        host), wrapping ordered IdEM batch steps: optional `idemmp_dc.exe` ->
        `idemmp_fitting.exe` (fit to `.h5`) -> `idemmp_passivity.exe`
        (check/enforce passivity) -> `idemmp_export.exe` (export `.cir` and/or
        `.sNp`).
    -   **Handoff Artifact**: `*_DCfitted_Customized.sNp` -> `.mod.h5`, passive
        `.sNp`, and SPICE subcircuit `.cir`.
    -   **Validation Gate (Always State in Any IdEM Batch Plan)**: Require
        maximum singular value $\sigma_{\max}(S(f)) \le 1.0$ across frequency,
        bounded RMS fitting error, preserved DC operating point (`-DC 0`), and
        **treat `idemmp_*.exe` exit code `0` or `1` paired with a non-empty
        output file (`.h5`/`.mod.h5`, `.sNp`, `.cir`) as success** (`1` denotes
        non-fatal fitting/passivity warnings; `>= 2` is failure), plus sanitized
        `.subckt ... .ends <name>` closure.
    -   **Specialist Skill Pointer**: Follow `cst-simulation` IdEM companion CLI
        rules.
3.  **Step 3 — Time-Domain Load-Step Transient Simulation (`ads-simulation`)**:
    -   **MCP Tools**: `touchstone_audit`, `run_circuit_netlist`,
        `parse_dataset` on `ads-simulation` (or Spectre `.scs` netlists).
    -   **Handoff Artifact**: Passive `.cir` subcircuit + VRM/decap/current-step
        netlist (`.ckt`) -> `.ds` transient dataset.
    -   **Validation Gate**: Cross-check quiescent rail voltage at $t = 0$
        against `sigrity-simulation` `powerdc_irdrop` under identical static
        current before reporting peak dynamic droop and settling ringdown.
    -   **Specialist Skill Pointer**: Follow `ads-simulation` transient
        time-step sizing ($\Delta t_{\max} \le t_r / 20$) and `.ds` DataFrame
        extraction rules.


--------------------------------------------------------------------------------

## 3. `hsio_channel_extraction_to_eye` — 3D Layout EM -> Touchstone Audit -> IBIS-AMI Eye

**Aliases**: `hsio_channel`, `serdes_eye_pipeline`, `3dem_to_ads_channel`,
`hfss_clarity_to_ads_ami`

**When to Use**: High-speed differential serial links (PCIe, Ethernet/PAM4, USB,
UCIe, DDR) requiring 3D via/BGA/connector EM extraction followed by statistical
or bit-by-bit IBIS-AMI eye height/width and BER sign-off.

1.  **Step 1 — Broadband 3D Layout S-Parameter Extraction (`ansys-simulation` or
    `sigrity-simulation`)**:
    -   **MCP Tools**: `import_edb`, `create_setup`, `add_sweep`,
        `start_analysis`, `export_touchstone` on `ansys-simulation` (for
        `.aedb`), or `clarity3d_layout_solve` on `sigrity-simulation` (for
        `.spd`).
    -   **Handoff Artifact**: `.aedb` / `.spd` -> multi-port `.s4p` / `.sNp`
        covering DC/low-frequency knee through harmonics of Nyquist ($3\times$
        to $5\times f_{\text{Nyquist}}$).
    -   **Validation Gate**: Confirm adaptive mesh convergence and continuous
        frequency coverage without non-physical $S_{dd21}$ ripples.
    -   **Specialist Skill Pointer**: Follow `ansys-simulation` `Hfss3dLayout`
        port/sweep rules or `sigrity-simulation` Clarity 3D port-ordering rules.
2.  **Step 2 — Touchstone Passivity, Reciprocity & Port-Order Audit
    (`ads-simulation`)**:
    -   **MCP Tools**: `touchstone_audit`, `parse_result` on `ads-simulation`
        (CLI fallback: `scripts/05_export/touchstone_z0_abcd.py --audit`).
    -   **Handoff Artifact**: Extracted `.s4p` / `.sNp` -> structured passivity,
        reciprocity, $Z_0$, and port-mapping audit report.
    -   **Validation Gate**: Require $\sigma_{\max}(S) \le 1.0$, monotonic
        frequency grid, and verified thru vs. near-end/far-end port numbering
        (`P1->P2` vs. `P1->P3`) matching mixed-mode $S_{dd21}$ DC thru gain.
    -   **Specialist Skill Pointer**: Follow `ads-simulation` Touchstone rules
        (invoke `cst-simulation` `idem_passivity` if passivity enforcement is
        needed before time-domain convolution).
3.  **Step 3 — Cascaded Channel Simulation with TX/RX IBIS-AMI
    (`ads-simulation`)**:
    -   **MCP Tools**: `run_circuit_netlist`, `parse_dataset` on
        `ads-simulation`.
    -   **Handoff Artifact**: Audited `.sNp` blocks + `.ibs` / `.ami` models +
        ChannelSim `.ckt` netlist -> `.ds` dataset (eye height, eye width,
        jitter, BER contours).
    -   **Validation Gate**: Verify differential thru mapping matches $S_{dd21}$
        insertion loss before reading eye opening metrics.
    -   **Specialist Skill Pointer**: Follow `ads-simulation` ChannelSim quoting
        rules (`IbisFile`, `EyeDiff_Probe`) and `SnP` passivity/causality flags.

--------------------------------------------------------------------------------

## 4. `pcb_cross_tool_correlation` — Allegro `.brd` -> CST PCB Studio / Ansys HFSS Correlation

**Aliases**: `pcb_correlation`, `allegro_to_cst_hfss`,
`brd_extracta_reconstruction`, `layout_cross_solver_correlation`

**When to Use**: Correlating S-parameters or characteristic impedance of a
physical Cadence Allegro `.brd` region of interest across two independent 3D EM
solvers (Cadence Clarity/PowerSI, CST Studio Suite, Ansys HFSS 3D Layout).

1.  **Step 1 — Golden `.brd` Inspection & ASCII / `.spd` Extraction
    (`sigrity-simulation` + `cadence-allegro`)**:
    -   **MCP Tools**: `allegro_extracta`, `translate_to_spd` on
        `sigrity-simulation`.
    -   **Handoff Artifact**: `.brd` -> deterministic ASCII stackup/padstack/
        trace/shape/void tables + translated `.spd`.
    -   **Validation Gate**: Verify dielectric thicknesses (note `.spd` stores
        thicknesses in meters), copper conductivities, antipad radii, and plane
        void coordinates match the source `.brd` (`geometry_check.py` within
        `1e-9 mm` on parametric studies).
    -   **Specialist Skill Pointer**: Follow `cadence-allegro` layer-equivalence
        checks and `sigrity-simulation` `extracta` / `brd2spd` PATH rules.
2.  **Step 2 — Target Solver PCB Reconstruction or EDB Import & 3D Solve
    (`cst-simulation` or `ansys-simulation`)**:
    -   **MCP Tools**: `build_pcb_layout`, `run_solver`, `export_touchstone` on
        `cst-simulation`, or `import_edb`, `create_setup`, `add_sweep`,
        `start_analysis`, `export_touchstone` on `ansys-simulation`.
    -   **Handoff Artifact**: Extracted geometry spec / `.aedb` -> solved `.cst`
        or `.aedb` project + Touchstone `.sNp`.
    -   **Validation Gate**: Confirm zero `layoutdb::create_etch` (`res=5`) void
        import errors, 1:1 net/via/layer parity against Step 1, and matched port
        reference planes.
    -   **Specialist Skill Pointer**: Follow `cst-simulation` clockwise (CW)
        hole winding rules before `import_pcb` and `ansys-simulation` PyEDB
        `Cell.cutout` ordering.
3.  **Step 3 — Cross-Solver Touchstone Audit & Delta Correlation
    (`ads-simulation`)**:
    -   **MCP Tools**: `touchstone_audit`, `parse_result` on `ads-simulation`.
    -   **Handoff Artifact**: Solver `.sNp` exports -> passivity/$Z_0$ audit and
        frequency-by-frequency $|\Delta S_{ij}(f)|$ correlation table.
    -   **Validation Gate**: Confirm identical reference impedance $Z_0$ and
        identical port ordering across all `.sNp` files before computing deltas.

--------------------------------------------------------------------------------

## 5. `dc_ir_cross_solver_correlation` — PowerDC <-> SIwave-DC / Q3D DC Correlation

**Aliases**: `dcir_correlation`, `powerdc_siwave_q3d`,
`dc_resistance_correlation`, `irdrop_cross_check`

**When to Use**: High-current power rail sign-off requiring independent
dual-vendor verification of sub-milliohm VRM-to-sink loop resistance and static
sink voltage drop.

1.  **Step 1 — Primary Board/Package DC IR & Loop Resistance
    (`sigrity-simulation`)**:
    -   **MCP Tools**: `powerdc_irdrop`, `powerdc_resistance_measurement`,
        `parse_result` on `sigrity-simulation`.
    -   **Handoff Artifact**: `.spd` / `.brd` -> `SimulationResult.xml` and CSV
        loop-resistance / sink-voltage tables.
    -   **Validation Gate**: Confirm PowerDC convergence, total VRM current
        equal to active sink sum in IR-drop mode, and zeroed sink currents in
        pure Resistance Measurement (`RM`) mode.
    -   **Specialist Skill Pointer**: Follow `sigrity-simulation` PowerDC
        `-PSPowerDC`, `ResistanceMeasurement` workflow, and `.EndPowerDC` rules.
2.  **Step 2 — Independent Ansys DC Solve (`ansys-simulation`)**:
    -   **MCP Tools**: `inspect_edb`, `import_edb`, `create_setup`,
        `start_analysis`, `export_report_data`, `execute_pyaedt` on
        `ansys-simulation`.
    -   **Handoff Artifact**: Matching `.aedb` (SIwave-DC) or 3D cutout `.aedt`
        (Q3D Extractor) -> exported DC resistance matrix / sink voltage CSV.
    -   **Validation Gate**: Match copper conductivity at the exact operating
        temperature, via barrel plating thickness, and equipotential BGA/VRM pin
        grouping across both solvers.
    -   **Specialist Skill Pointer**: Follow `ansys-simulation` Q3D DC intrinsic
        rules (pop `Freq` from `default_intrinsics` for pure DCR) and run
        Windows `-batchsolve` when Linux COM solvers are unavailable.
3.  **Step 3 — Loop Resistance & Sink Voltage Parity Reconciliation
    (`sigrity-simulation`)**:
    -   **MCP Tools**: `parse_result` on `sigrity-simulation`.
    -   **Handoff Artifact**: `SimulationResult.xml` + Ansys CSV -> rail-by-rail
        $R_{\text{loop}}$ ($\text{m}\Omega$) and $\Delta V$ ($\text{mV}$) parity
        report.
    -   **Validation Gate**: Flag any $> 5\%$ loop-resistance delta and audit
        via plating, pad/solder-ball contact area, or remote sense-line
        connections before sign-off.

