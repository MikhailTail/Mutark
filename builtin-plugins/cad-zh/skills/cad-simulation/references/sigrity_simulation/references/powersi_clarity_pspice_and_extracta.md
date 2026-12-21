# Cadence PowerSI, Clarity 3D, PSpice & Extracta (`powersi_clarity_pspice_and_extracta.md`)

This reference covers automation commands, scripting syntax, and troubleshooting
for **Cadence PowerSI**, **Clarity 3D**, **PSpice**, and **Allegro ECAD
extraction** tools.

--------------------------------------------------------------------------------

## 1. PowerSI 2D TraceCheck Impedance Extraction

PowerSI 2D TraceCheck extracts cross-sectional per-unit-length characteristic
impedance ($Z_0$, $Z_{\text{diff}}$), propagation delay, and coupled $L, C, R$
matrices directly from routed layout geometries.

### 1.1 Command-Line Execution

Run headless TraceCheck using `SigritySuiteCon.exe` with `-PSPowerSI_II`:

```bash
SigritySuiteCon.exe --powersi -noui -b -PSPowerSI_II -tcl run_powersi.tcl
```

### 1.2 Net Hierarchy & TCL Automation Trap

> [!WARNING] **Net Hierarchy Gotcha**: In `.spd` files, signal nets are active
> by default. Calling `sigrity::move net SignalNets <net>` throws a TCL error
> because `{SignalNets}` is not a valid container name. Only ground reference
> nets must be grouped into `{GroundNets}`.

**Verified Batch TCL Script**:

```tcl
# Open layout SPD file
sigrity::openFile "diff_stripline.spd"

# Set TraceCheck workflow
update workflow -workflowkey TraceCheck

# Assign reference ground nets
sigrity::move net {GroundNets} {GND} {!}

# Group differential pair
sigrity::add diffPair {DIFF_P} {DIFF_N} {!}

# Save and run simulation
sigrity::saveFile "diff_stripline.spd"
sigrity::runSim
sigrity::exit
```

### 1.3 Output Structure & Result Extraction

Simulation results are written into the `<stem>_Trace/` directory:

-   `DiffImpSum`: Differential impedance ($Z_{\text{diff}}$) and propagation
    delay ($t_{pd}$).
-   `ImpSum`: Single-ended characteristic impedance ($Z_0$), DC resistance
    ($R$), loop inductance ($L$), and capacitance ($C$).
-   `CplSum`: Near-end and far-end cross-talk coupling coefficients.
-   `TraceCKResult_*.xml`: Machine-readable XML containing the full 2x2 coupled
    capacitance and inductance matrices.

### 1.4 Verified PowerSI `.spd` Syntax & Batch Recipes

Verified end-to-end on Windows Sigrity PowerSI (`PowerSI.exe -noui -b -tcl`,
templates `scripts/02_geometry/powersi_spd_probe_cases.spd.txt` and
`scripts/04_solve/powersi_extract_and_tracecheck_batch.tcl`):

-   **`Trace` Block Syntax in `.spd`**: Every `Trace` block (e.g. `Trace1::SIG`)
    **must** have explicit `Node` definitions at its endpoint coordinates
    (`Node1::SIG`, `Node2::SIG` on the trace layer) **and** a `PointList` block
    with `LeftEndNode` and `RightEndNode`. Using `StartingNode` / `EndingNode`
    without `PointList` produces a zero-width disconnected trace.
-   **Native PEC in `.spd` Stackups**: `Conductivity = 0` is PowerSI's native
    PEC flag (`Conductivity = 1e12` is also accepted). Under `TraceCheck` on a
    20 mm microstrip ($w = 0.18\text{ mm}, h = 0.10\text{ mm}, t = 0.035\text{
    mm}, \varepsilon_r = 4.2$), `Conductivity = 0` (PEC) yields DC trace
    resistance $R = 0.002\text{ m}\Omega$ vs copper (`Conductivity = 5.8e7`)
    $R = 32.841\text{ m}\Omega$, while $L = 6.438\text{ nH}$ and $C =
    1.996\text{ pF}$ remain unchanged.
-   **Multi-Node `.Port` & Low Reference Impedance (`0.1 Ohm`)**: List multiple
    `PositiveNode = U1::1` / `PositiveNode = U1::2` lines terminated by
    `/PositiveNode` and multiple `NegativeNode` lines terminated by
    `/NegativeNode`, with `Imped_R = 0.10000`. The exported Touchstone `.s1p`
    file (`-ResultFileHasTouchstone {1}`) carries the `# Hz S RI R 0.1` header
    and $0.1\,\Omega$ referenced S-parameters.
-   **Combined Log + Linear Sweeps**: Multiple `Sweep1 = 0 f1 f2 ... 2` (log)
    and `Sweep2 = 1 f3 f4 ... 1` (linear) lines in `.SimulationParameters` are
    merged, deduplicated, and sorted into a single Touchstone frequency table.
-   **Embedded RLC Passives (`.PartialCkt` + `.Connect`)**: Define a SPICE
    subcircuit in `.PartialCkt <NAME> ... .EndPartialCkt` and attach its
    terminals to package/board nodes via `.Connect X1 <NAME>`
    (`1 $Package.NodeCP::PWR`, `4 $Package.NodeCG::GND`, `.EndC`).
-   **No Batch 2D Spatial Current Export in `EXTRACTION`**: In PowerSI,
    S-parameter extraction (`workflowkey EXTRACTION`) only computes port network
    parameters (`.sNp`, `.bnp`, `.ckt`); spatial plane voltage/current
    distribution requires switching to the separate Spatial workflow
    (`workflowkey SPATIAL`) and has no batch ASCII grid export equivalent to
    PowerDC `-autoExportDist2Txt`.

--------------------------------------------------------------------------------

## 2. PowerSI Broadband PDN & Clarity 3D FEM

### 2.1 PowerSI Broadband PDN Impedance Sweeps

When extracting power distribution network (PDN) impedance profiles from DC up
to gigahertz frequencies:

-   **Frequency Distribution**: Always use **Logarithmic frequency sweeps** with
    50 to 100 points per decade (spanning DC / 0 Hz to 1–3 GHz) to capture
    low-frequency VRM behavior, mid-frequency decoupling resonances, and
    high-frequency plane cavity modes without excessive point counts.
-   **Port Impedance**: Set PDN port reference impedance to low values
    ($0.1\,\Omega$) rather than standard $50\,\Omega$ to minimize numerical
    reflection rounding.

### 2.2 Clarity 3D Workbench Automation (verified)

Cadence Clarity 3D solves full-wave 3D FEM structures (connectors, BGA breakout
fields, coax and via transitions). Clarity 3D Workbench runs on the Windows
execution host; launch it from an interactive Session 1 task with
`scripts/01_launch_session/run_tool_session1.py`.


-   **Batch command**:
    `<SIGRITY_ROOT>/tools/bin/Clarity3DWorkbench.exe -tcl <file.tcl> -b NOGRAPH`.
    It prints "legacy command line syntax" and still works; a replay log
    `<file.tcl>.runlog` is written next to the script. Drop `-b NOGRAPH` to open
    the GUI for owner review. There is no `clarity3d` executable and no
    `-b -tcl` form.
-   **Tcl reference**: the full command reference ships with the install under
    `doc/Clarity3DWorkbenchTcl` (HTML pages and a PDF). Check every new
    `sigrity::` call against it.
-   **Verified build calls** (`scripts/02_geometry/clarity3d_coax_build.tcl`):
    `create material -name -conductivity | -permittivity -lossTangent`; `create
    cylinder -axis {2} -height "<h> mm" -position {0 mm; 0 mm; 0 mm} -radius
    "<r> mm" -geometryName <name>`;
    `bool subtract -targetBodies -toolBodies -cloneToolBeforeSubtract {1}`;
    `update object -objects {{@ObjectMark <body> Part -1}} -property {Material}
    -value <mat>`; `add net -name -type {3}` (signal) or `{2}` (ground) plus
    `update net -net -addedGeometries`; `create bbox` with zero offsets; `create
    wavePort -faces [list [list @NoneBodyMark 1 <body> "x mm; y mm; z mm"]]
    -name -type {0}` (terminal port); `update simulationSolverOption
    -wave3DSettingmetalType -wave3DSettingmaxmeshTolerance
    -wave3DSettingminimumConvergedIterations -wave3DSettingmaxMeshIteration
    -wave3DSettingWaveportOnly {0}`; `update simulationFrequencySettingOption
    -wave3DSettingsolutionfreq <f_adapt> -freqBand {{linear <f1> <f2> <step>}}`;
    `saveAs file` / `save file`.
-   **WaveportOnly**: `-wave3DSettingWaveportOnly` defaults to 1 (port-only
    solve); set 0 for a full 3D solve.
-   **Solve order** (`scripts/04_solve/clarity3d_solve.tcl`): `open file` →
    `update DynamicClarity3dResource -smt {0} -local -cn {localhost} -cpus <N>`
    → `begin simulation` → `end simulation` (blocks until done) → `save file`.
    Without the resource call, `begin simulation` silently aborts with "Clarity
    3D setup configuration file `<proj>.config` could not be found". Reference
    point: 485k unknowns, 3 adaptive passes, 4 min 47 s on 8 CPUs.
-   **Native outputs** next to the project: `<proj>_FIT.S2P` (Touchstone 2.0,
    RI, R 50, `[Two-Port Data Order] 12_21`, AFS-fitted; its header carries the
    host name, so scrub it before sharing), `<proj>_port_impedance.cur`
    (wave-port Zc vs frequency), `<proj>_port_propagation.cur`,
    `<proj>_table_summary.log` (delta S per adaptive pass), and
    `<proj>_clarity_sim/` (mesh and per-frequency S2P).
-   **Viewing**: `BnpViewer.exe <file.S2P>` plots S-parameters but rejects
    `.cur` files ("The loaded curve file type isn't supported"). When the
    desktop is locked, mouse and screen-grab tools fail; PrintWindow capture
    (`scripts/06_capture/capture_windows_printwindow.py`) still works.
-   **Archive**: Clarity 3D Workbench has **no project-archive command** (none
    in the Tcl reference or the user guide). A plain zip of the project
    (`.3dem`, `.config`, results, and the `<proj>_clarity_sim/` simulation
    folder) named `<project>_clarity3d.zip` is used as the Clarity project
    archive (router `scripts/07_archive/zip_tool_folder.py`).
-   **UNVERIFIED**:
    `query ports -selectedBox {{-5 mm; -5 mm; -1 mm} {5 mm; 5 mm; 11 mm}}`
    returned "Incorrect data type entered."; the right box syntax is unknown.
-   Set the adaptive frequency to the maximum frequency of interest
    ($f_{\max}$).
-   Direct MUMPS matrix solver with iterative refinement.

### 2.3 Clarity 3D Workbench Deep-Dive Findings (L2 Verification)

Verified end-to-end on Clarity 3D Workbench across parametric box, coax,
stripline, and cavity models (templates
`scripts/02_geometry/clarity3d_box_lumped_probe.tcl`,
`scripts/02_geometry/clarity3d_portonly_ds_stripline.tcl`,
`scripts/03_setup/clarity3d_advanced_setup_batch.tcl`,
`scripts/04_solve/clarity3d_solve_list.tcl`, and
`scripts/05_export/clarity3d_readback.py`):

1.  **Exterior Boundary Condition Enum & Per-Side Trap**:
    -   In `<proj>.control`, `BOUNDARY_TYPE` enums are `0 = PEC`, `1 = PMC`,
        `2 = ABC` (default), `3 = PML`.
    -   `sigrity::update simulationSolverOption
        -wave3DSettingexteriorBoundaryTyped{xm..zp}` only accepts integers, is
        echoed into `Project.xml`, and is **ignored by the solver**
        (`BOUNDARY_TYPE_SIDE` stays `-1 -1 -1 -1 -1 -1` in `<proj>.control`).
    -   To set exterior PMC or ABC walls that the solver honors, either assign
        specific modelled body faces via
        `sigrity::assign ExteriorBoundary -faces [list ...] -Type {PMC|ABC}` or
        set the global boundary via
        `sigrity::update exteriorBoundary -BoundaryCondition {1}` (`1 = PMC`,
        `2 = ABC`, writing `BOUNDARY_TYPE` in `<proj>.control` and
        `ExteriorBoundaryCondition` in `Project.xml`).
2.  **`WaveportOnly` (`-PortOnly {true}`) Crash vs Short-Line Full Solve**:
    -   Setting `sigrity::update wavePort -PortOnly {true}` or
        `-wave3DSettingWaveportOnly {1}` on standalone 3D Workbench geometries
        writes `WAVEPORT_AMR 2` and `FAST_WAVEPORT_SOLVE_ONLY 0` in
        `<proj>.control`, which crashes the solver
        (`Asset failed! File: Mesh3D.cpp, Line: 21229`,
        `E1699: Load w3d mesh data error`).
    -   **Workaround**: Leave `-PortOnly {false}` /
        `-wave3DSettingWaveportOnly {0}` (`WAVEPORT_AMR 1`) on a short (e.g.
        $2\text{ mm}$) transmission line section. Clarity solves the 2D
        wave-port eigenvalue problem at every frequency and writes
        `<proj>_port_propagation.cur` (`kz_real_imag` = $\beta\text{ [rad/m]},
        \alpha\text{ [Np/m]}$) and `<proj>_port_impedance.cur`
        (`Zc_real_imag [Ohm]`) alongside `<proj>_FIT.S2P` and `<proj>.S2P`.
3.  **Modal Waveport, Waveport Accuracy & Djordjevic-Sarkar Dielectric**:
    -   Modal waveport (`-type {1}`) with radial integration line: `sigrity::add
        WavePort -faces [list $f] -name {P1} -type {1} -PortImpedance {50}
        -StartPoint {0.5 0 0} -EndPoint {2.0 0 0}`.
    -   Waveport adaptive accuracy: `sigrity::update wavePort -Accuracy {0.001}
        -MaxIteration {12} -PortOnly {false}` (or `sigrity::update
        simulationSolverOption -wave3DSettingTargetRelativeErrorForWaveport
        {0.001} -wave3DSettingmaxMeshIterationForWaveport {12}`), writing
        `MESH_WAVEPORT_ERROR_EPS 1.000000e-03` (`1e-3`) and
        `MAX_NUM_WAVEPORT_ITERATION 12` in `<proj>.control` (and
        `TargetRelativeErrorForWaveport="0.001"`,
        `MaxMeshIterationForWaveport="12"` in `Project.xml`).
    -   Djordjevic-Sarkar causal dielectric: `sigrity::add material -name
        {DielM} -type {Dielectric} -permittivity {3.6} -lossTangent {0.02}`,
        `sigrity::update material -name {DielM} -BaseFreq {1e9} -LowFreqCorner
        {1e4} -HighFreqCorner {1e12}`, and
        `sigrity::update materialDispersiveType -material {DielM} -type {2}`
        (Djordjevic-Sarkar).
4.  **Per-Net PEC Override (`-enablePec`)**: Under global `METAL_TYPE 2` (skin
    impedance), override an individual net to PEC via
    `sigrity::update net -net {SIG1} -enablePec {true}` (or `-metalType {0}`).
5.  **Lumped RLC Sheet Boundary (`RlcBoundaryCondition`)**: Create a 2D sheet
    between conductors, query its face via `sigrity::query faces -selectedBox
    ... -objects {{@ObjectMark RlcSh Part -1}}`, and call `sigrity::assign
    RlcBoundaryCondition -faces [list $rf] -Resistance {50} -Inductance {1e-9}
    -Capacitance {1e-12} -IsSerial {true} -Point1 {x1 y1 z1} -Point2 {x2 y2 z2}`
    (values in SI units: $\Omega, \text{H}, \text{F}$; `-IsSerial {true}` =
    series R-L-C, `-IsSerial {false}` = parallel R-L-C, parallel RLC not solved
    in L2).
6.  **Surface Roughness via `.cmx` Material Library**: Define nested
    `<SurfaceRoughness><Huray
    name="..."><Model>...</Model></Huray><ModHammerstad
    name="..."><Model>...</Model></ModHammerstad></SurfaceRoughness>` blocks in
    a `.cmx` XML file, import via
    `sigrity::open library -materialFile "<path>.cmx"`, and assign to conductor
    materials via `sigrity::update materialUpperSurfaceRoughness -material
    {Cu_top} -surfaceRoughness {Huray_test}` and `sigrity::update
    materialLowerSurfaceRoughness -material {Cu_bot} -surfaceRoughness
    {MH_test}`:

    ```xml
    <?xml version='1.0' encoding='utf-8'?>
    <Cadence_Material_Lib Version="1.05" >
      <DataDescriptions>
        <Material><Column name="Default Thickness" unit="um" /></Material>
        <Metal>
          <Column name="Temperature" unit="C" />
          <Column name="Conductivity" unit="S/m" />
        </Metal>
        <Dielectric>
          <Column name="Temperature" unit="C" />
          <Column name="Frequency" unit="MHz" />
          <Column name="Relative Permittivity" />
          <Column name="LossTangent" />
        </Dielectric>
        <SurfaceRoughness>
          <Huray>
            <Column name="Surface Ratio" />
            <Column name="Snowball Radius" unit="um" />
          </Huray>
          <ModHammerstad>
            <Column name="Roughness Factor" />
            <Column name="RMS value" unit="um" />
          </ModHammerstad>
        </SurfaceRoughness>
      </DataDescriptions>
      <SurfaceRoughness>
        <Huray name="Huray_test" >
          <Model>1.5 0.4</Model>
        </Huray>
        <ModHammerstad name="MH_test" >
          <Model>2.0 0.5</Model>
        </ModHammerstad>
      </SurfaceRoughness>
      <Material name="Cu_rough" ConductivityRatio="1"
          UpperSurfaceRoughness="Huray_test" LowerSurfaceRoughness="MH_test"
          SideSurfaceRoughness="Huray_test" >
        <Metal><Model>25 5.80046e+07</Model></Metal>
      </Material>
    </Cadence_Material_Lib>
    ```

7.  **Far-Field Radiation & ASCII Pattern Export**: Enable far-field before
    solving via `sigrity::update simulationFunctionRatio -enableFarField {true}`
    and `sigrity::add farFieldFrequency -frequency {10}` (writes
    `FAR_FIELD_FREQ_DISPLAY 1 1e+10` in `<proj>.control`, `<proj>.bnf`, and
    `<proj>.R3D`), then export ASCII tables via `sigrity::postprocess
    farFieldFile3D -bnfFile "<proj>.bnf" -frequencies {1e+10} -thetaDivision
    {10} -phiDivision {10} -farFieldFile "<proj>_farfield3D.dat"` (7 columns:
    `Theta`, `Phi`, `Re(E_theta)`, `Im(E_theta)`, `Re(E_phi)`, `Im(E_phi)`,
    `|E_total|`) and `sigrity::postprocess farFieldFile -bnfFile "<proj>.bnf"
    -frequencies {1e+10} -cutAngle {0} -division {10} -planeType {0}
    -farFieldFile "<proj>_farfield2D.dat"`.

8.  **Log Sweeps, Multi-Band Sweeps, Mesh Options & Discrete vs `_FIT.S<N>P`**:

    -   Logarithmic sweep: `sigrity::add frequency -start {5} -end {15} -number
        {20} -distribution {1}` writes 20 log-spaced points total across 5–15
        GHz (`SWEEP_TYPE 2` Mixed list in `<proj>.control`).
    -   Signal-net mesh refinement (`sigrity::update simulationMeshOption
        -signalNetMaxEdgeLength {0.5} -isSignalNetMaxEdgeLength {1}
        -meshAlgorithm {0}`): `Project.xml` echo only; the batch step failed
        (`Incorrect data type entered.`); re-verify before use (until then use
        the Clarity default mesh and the delta-S gate).
    -   **Deep-isolation dynamic range**: `<proj>_FIT.S<N>P` is an AFS rational
        interpolation (`AFS_CONVERGENCE 1.000000e-02`, `RS_EPS 5.000000e-02`),
        whose fitting error floor is around $-80\text{ to }-100\text{ dB}$,
        whereas the un-interpolated discrete solved FEM points in `<proj>.S<N>P`
        and `<proj>_clarity_sim/<proj>_AFS_SampTmp_Sorted.S<N>P` are written in
        16-digit double precision down to the linear-solver floor (below the
        $\sim -80\text{ to }-100\text{ dB}$ AFS fit floor).

9.  **Eigenmode (`simulationMode`) & Unsupported Batch Tcl Features**:

    -   `sigrity::switch simulationMode -mode {1..5}` accepts 1-based integers
        `1..5` (writing `SimulationMode="0..4"` in `Project.xml`: `1 -> 0` 3D EM
        Extraction, `2 -> 1` Spatial/Resonance, etc.), whereas `-mode {0}` fails
        with `The enum value is out of range.` and string enum names
        (`EM_SIMULATION_MODE_EIGEN_MODE`, `EigenMode`, `Resonance`) fail with
        `Incorrect data type entered.`. Because eigenmode solver parameters
        (mode count, minimum frequency, Q extraction) are undocumented
        (`<need inputs>` in `clarity3d_ug`), mark dedicated Clarity Eigen Mode
        table rows N/A per stop rule and extract cavity eigenfrequencies from
        driven $|Z_{11}(f)|$ peaks with PMC walls
        (`update exteriorBoundary -BoundaryCondition {1}` or
        `assign ExteriorBoundary -Type {PMC}`).
    -   Clarity has **no batch Tcl command** for exporting 3D surface current
        density (`Jsurf`), setting layered skin-depth mesh counts on
        `metalType 1`, or assigning finite metal thickness to 2D sheet objects
        (model finite-thickness conductors as 3D `box` solids).

### 2.4 Clarity 3D Layout (`.brd` / `.spd`) 7-Stage Automation & Pre-Setup Parity (verified)

When extracting PCB or package S-parameters directly from routed Allegro `.brd`
or Sigrity `.spd` databases using **Clarity 3D Layout** (`Clarity3DLayout.exe`
under `<SIGRITY_ROOT>/tools/bin`, workflow key `3DFEMExtraction`):

1.  **Headless CLI, License Flag & `.brd -> .spd` Translation**:

    -   **Never pass `-PSPowerSI_II` to `Clarity3DLayout.exe`**: passing
        `-PSPowerSI_II` fails immediately with `rc=-2 (No license available.)`,
        whereas `<SIGRITY_ROOT>/tools/bin/Clarity3DLayout.exe -noui -b -tcl
        <script.tcl>` checks out the Clarity 3D Layout feature cleanly.
    -   **Allegro `extracta.exe` on `PATH`**: Opening a raw `.brd` via
        `sigrity::open document {<board.brd>} {!}` invokes Allegro
        `extracta.exe` under the hood; prepend `<CDS_SPB_ROOT>/tools/bin` to
        `PATH` before launching `Clarity3DLayout.exe`.
    -   Select workflow first: `sigrity::update workflow -product {Clarity 3D
        Layout} -workflowkey {3DFEMExtraction} {!}`.

2.  **Stage 1 (`op1_stackup`): Stackup & `.cmx` Material Library**:

    -   `sigrity::update layer thickness {<meters>} {Signal$<layer>} {!}`
        expects **meters** (`{0.035mm}` sets `35 mm`!).
    -   In `.cmx` XML libraries imported via
        `sigrity::open library -materialFile {<path.cmx>} {!}`,
        `<Dielectric><Model>` must use **3 columns**
        (`Freq_MHz Er LossTangent`); a 4-column table shifts columns and sets
        `Er=1000`.
    -   Export/import stackup CSV via `sigrity::export stackup {<out.csv>} {!}`
        and `sigrity::import stackup {<in.csv>} {!}`.
    -   **Roughness Surface Parity with PyEDB**: When PyEDB sets Huray roughness
        on top/bottom copper surfaces (`side = groisse 0um`), set
        `Roughness Side = None` in `stackup.csv` so Huray roughness applies only
        to `Upper` and `Lower` surfaces.

3.  **Stage 2 (`op2_nets`): Net Classification & Power Net Pruning**:

    -   Move ground reference nets via
        `sigrity::move net {GroundNets} {GND} {!}`; keep target signal nets
        enabled (`sigrity::set netdisable -net {...} -disable {0} {!}`) and
        disable all other nets
        (`sigrity::set netdisable -net {...} -disable {1} {!}`). Never
        auto-retain all board power nets unless explicitly requested for PDN
        extraction.

4.  **Stage 3 (`op3_passives`): Coupled Passives & Off-Channel Disabling**:

    -   Define and assign SPICE subcircuit models via:

        ```tcl
        sigrity::add cktDef {<model_name>} {ckt_def_type_subckt} {!}
        sigrity::update cktdef {<model_name>} -SubcktType {model_file_hspice} -FileName {<file.ckt>} {!}
        sigrity::ElementAssign {<model_name>} -Element {<refdes>} {!}
        sigrity::update ckt {<refdes>} -manual {enable} {!}
        ```

    -   **Argument Order Trap**: `<refdes>` **must precede** `-manual` in
        `sigrity::update ckt {<refdes>} -manual {enable|disable} {!}`.

    -   Disable all off-channel components inside the cutout region
        (`catch {sigrity::update ckt {<ref>} -manual {disable} {!}}`). In
        `.spd`, `.Connect` bitmask `Usage = 0b1000` (`512`) means enabled,
        whereas `0b111000` (`29184`) means disabled.

5.  **Stage 4 (`op4_cutout`): Cutout Polygon, `polygonSimplify` Trap &
    `PolygonVertex` Preservation**:

    -   `sigrity::cut addCuttingPolygon -Auto {<margin_m>} {!}` builds a tight
        **net-conforming** outline (~40% of rectangular bounding-box area), NOT
        a rectangular bounding box.
    -   For a rectangular **Bounding Box** or **Convex Hull** matching PyEDB
        (`extent_type="Bounding"`), pass a **flat** meter coordinate list:

        ```tcl
        sigrity::cut clear {!}
        sigrity::cut addCuttingPolygon -Points {x1 y1 x2 y2 x3 y3 x4 y4} {!}
        sigrity::cut cut -Net {<kept_nets>} -CuttingPolygon -SimpleCut {0} \
            -CutObjects {Via Trace Shape} -DeleteEmptyLayer {0} \
            -KeepFloatingShapes {0} -UseMultiThread -RemoveViaAndPads {0} {!}
        sigrity::delete net -disabled {!}
        ```

        Passing nested braces `{{x1 y1} {x2 y2}}` returns `rc=0` but creates no
        polygon! `-RemoveViaAndPads {0}` retains boundary stitching vias
        (matching PyEDB `include_partial_instances=True`), and
        `sigrity::delete net -disabled {!}` is mandatory because
        `sigrity::cut cut` leaves disabled nets inside the cutout box unless
        explicitly deleted.
    -   **CRITICAL TRAP — Never run
        `sigrity::process polygonSimplify -net {GND}` after cutout**: Even a
        `100 um` (`0.0001 m`) simplify threshold causes vertex
        self-intersections at narrow (`~177 um`) copper necks, causing Sigrity's
        boolean engine to amputate entire copper lobes (`-238` vertices on an
        inner ground layer) and strip `PolygonVertex` attributes from ~40%
        (`271/682`) of clipped GND guard-trace endpoints—turning grounded guard
        traces (`96 um` edge-to-edge from high-speed traces) into open-circuited
        resonant stubs (`-1.63 dB` dip at `1.30 GHz`).
    -   **CRITICAL TRAP — Always run `sigrity::process shape {!}` immediately
        before `sigrity::save`**: Subsequent stages such as
        `sigrity::delete layer` (`op7`) invalidate shape-to-node links on disk;
        saving without a final `sigrity::process shape {!}` right before
        `sigrity::save` drops ~37% of `PolygonVertex` connections (`679 -> 427`)
        when `solve.tcl` reopens the `.spd`.

6.  **Stage 5 (`op5_ports`): Coaxial Solder-Ball Ports & Port Ordering**:

    -   Create 3D FEM coaxial ports on component pins via:

        ```tcl
        sigrity::add 3DFEMPort -circuit {<refdes>} -PortType {coaxial} \
            -AddSolderBallBump {1} -GeneratePortsForEnabledNets {1} \
            -AntipadSize {1.5} -SolderBallConductivity {7e+06} \
            -SolderBallDiameter {<d_m>} -SolderBallHeight {<h_m>} \
            -PowerNetsOption {0} -RefLayerThickness {0.000002} {!}
        ```

        **Omit `-LumpPortHeight`** (expects integer percentage `20..80`, not
        meters).
    -   Rename ports (`sigrity::update port -name $old -newName $new {!}`),
        reorder with lowercase `portorder` (`sigrity::Rearrange portorder
        -PortName {<p1> <p2> ...} -Index {1 2 ...} {!}`), and export
        verification CSV
        (`sigrity::export Ports -FileName {<ports_final.csv>} {!}`).

7.  **Stage 6 (`op6_options`) & Stage 7 (`op7_layer_prune`)**:

    -   Configure adaptive Wave3D options and causal Djordjevic-Sarkar
        dispersion (`-DispersiveType {2}`) via:

        ```tcl
        sigrity::update option \
            -Wave3DSettingsolutionfreq {<f_adapt_hz>} \
            -Wave3DSettingmaxMeshIteration {<max_passes>} \
            -Wave3DSettingminimumAdaptiveIterations {<min_passes>} \
            -Wave3DSettingminimumConvergedIterations {<min_conv>} \
            -Wave3DSettingmaxmeshTolerance {<delta_s>} \
            -Wave3DSettingmaxmeshRefinementPercentage {<refine_pct>} \
            -Wave3DSettingorderType {0} \
            -Wave3DSettingLowFreqSolution {1} \
            -Wave3DFreqBand {{{<f_start_hz> <f_stop_hz> linear <f_step_hz>}}} \
            -Wave3DRefleshFList {1} -EnforceCausality {1} -DispersiveType {2} {!}
        ```

    -   Prune both unused signal layers (`sigrity::delete layer {Signal$<lyr>}

        {!}`) and unused adjacent dielectric layers (`sigrity::delete layer
        {Medium$<diel>} {!}`), then run `sigrity::process shape
        {!}`before`sigrity::save {<cut.spd>} {!}`.

8.  **Solve Execution, `<stem>_table_summary.log` & `<stem>_FIT.S<N>P`
    Normalization**:

    -   In `solve.tcl`, open `<cut.spd>`, call `sigrity::update
        DynamicClarity3dResource -smt {0} -local -cn {localhost} -cpus {<N>}
        {!}`, `sigrity::begin simulation {!}`, and
        `sigrity::save {<cut.spd>} {!}`.
    -   Clarity 3D Layout writes 14-column adaptive pass rows in
        `<stem>_table_summary.log` (`Iter | Ph.1 | Ph.2 | Ph.3 | # of Elem | %
        Refine | # of Unknowns | Mesh Post | Delta S | Peak Mem(Ph.1) | Peak
        Mem(Ph.2&3 Est) | Mesh Ref. | Peak Mem(Mesh Ref.) | Tot. Time`) and
        writes `0 error(s) 0 warning(s) found in SPD file.` to
        `<stem>_Clarity3DLayout.err` on clean runs (ignore when starting with
        `0 error(s)`).
    -   Native `<stem>_FIT.S<N>P` uses `! <PortName>::<NetName>` or
        `! Port k = <refdes>_SBUMP-<pin> <net>` comments (no brackets) and
        embeds `!Computer Host Name: <HOST>`; normalize headers to
        `! Port[k] = <PortName>`, verify/renumber port order against
        `ports_final.csv`, and strip host-name lines.

9.  **Additional Verified Sigrity Tcl / CLI & Allegro `extracta` Reference
    Table**:

Calling Language / Tool       | Method / Command                                                                                                                                                                                                                     | Purpose
:---------------------------- | :----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :------
`Sigrity Tcl`                 | `sigrity::spdif_option CreateModelByPartNumber {1} {!}`<br>`sigrity::spdif_option TranslateAntipadsAsVoids {1} {!}`<br>`sigrity::spdif_option ConvertStaticShape {1} {!}`<br>`sigrity::spdif_option RemoveNonFunctionalPads {0} {!}` | Configure `.brd -> .spd` translation options before `sigrity::open document` so component models key on `COMP_PART_NUMBER` and preserve antipad voids and non-functional pads.
`Sigrity Tcl`                 | `sigrity::open ammLibrary {<library.amm>} {!}`<br>`sigrity::assign -all {!}`                                                                                                                                                         | Open an `.amm` model library and batch-assign component models by part number, embedding SPICE `.SUBCKT` definitions directly into the `.spd` file.
`Sigrity Tcl`                 | `sigrity::split circuit -circuit {<refdes>} {!}`                                                                                                                                                                                     | Split a multi-layer component into per-layer `<refdes>_Layer_<layer>` sub-circuits before creating 3D FEM ports.
`Sigrity Tcl`                 | `sigrity::add 3DFEMPort ... -UsePadSizeAsDiameter {<r_upper>, <r_lower>} {!}`<br>`sigrity::delete diffPair {<pair_name>} {!}`                                                                                                        | Size coaxial 3D FEM port solder balls relative to pad dimensions; delete existing differential-pair definitions in `.spd`.
`Clarity 3D Layout CLI / Tcl` | `Clarity3DLayout.exe -noui -b -tcl <script.tcl> -wait:1`<br>`Clarity3DLayout.exe -PSClarity_3DSolverG -tcl <script.tcl>`<br>`sigrity::exit -nosave {!}`                                                                              | Queue batch execution when license seats are busy (`-wait:1`); run GUI-mode Tcl with explicit `Clarity_3DSolverG` suite selection and close the GUI window cleanly on completion.
`Allegro CLI (extracta)`      | `extracta <board.brd> <cmd.txt> <out.txt>`<br>(`COMPONENT` view: `REFDES!`, `COMP_DEVICE_TYPE!`, `COMP_PART_NUMBER!`, `COMP_VALUE!`, `BOM_IGNORE!`)                                                                                  | Export component attributes from `.brd`; output uses `A!` for attribute headers, `J!` for board summary records, and `S!` for component data rows.

--------------------------------------------------------------------------------

## 3. PSpice Circuit Netlist Automation

Run headless circuit solves with Cadence PSpice. The verified batch form (on the
Windows execution host) is:

```bash
<CDSROOT>/tools/bin/psp_cmd.exe circuit.cir   # writes circuit.out (+ .csd with .PROBE/CSDF)
```

-   Success marker: `JOB CONCLUDED` in the `.out`. The banner shows `PSpice`
    with the full license and `PSpice Lite` with `CDN_PSPICE_DEMOLIC=1`;
    `scripts/04_solve/pspice_bridge_s11_batch.py` tries the full license first
    and falls back to the demo license.
-   **Precision & Multi-Table `.PRINT AC`**: `.OPTIONS NUMDGT=8` raises `.PRINT`
    output from 4 to 8–9 significant digits (|Γ| 0.3333 → 0.33333333). With
    `NUMDGT=8`, each `.PRINT AC` table holds at most **3 output columns**: a
    single `.PRINT AC` statement with $n$ output variables automatically splits
    into $\lceil n/3 \rceil$ sequential `AC ANALYSIS` tables in the `.out` file
    (template `scripts/04_solve/pspice_four_print_batch.py`).
-   **Alphanumeric Node Names MUST Be Bracketed**: In `.FOUR` and `.PRINT`
    statements, alphanumeric node names must be wrapped in square brackets:
    `V([CAL])`, `VM([NB1])`, `VP([NB1])`. Unbracketed `V(CAL)` fails with
    `ERROR(ORPSIM-15090): FOUR device CAL is undefined` and `VM(B1)` fails with
    `ERROR(ORPSIM-16306): Must be a two terminal device` because PSpice parses
    unbracketed letters as device names. Numeric node names (`V(125)`) work
    without brackets.
-   **`.FOUR` Harmonic Tables & `VP()` Convention**:
    `.FOUR <f0> <nharm> V([node])` prints `<nharm>` harmonic rows
    (`HARMONIC NO`, `FOURIER COMPONENT`, `NORMALIZED COMPONENT`, `PHASE (DEG)`,
    `NORMALIZED PHASE (DEG)`) plus `DC COMPONENT` and
    `TOTAL HARMONIC DISTORTION` with 9 significant digits under `NUMDGT=8`.
    `VP([node])` is output in degrees wrapped to $(-180^\circ, +180^\circ]$.
-   **S11 without S-parameter analysis**: a directional bridge (V_SRC AC 2 V →
    series $Z_0$ → line → load, plus V_REF AC 1 V and a VCVS E = V(port) −
    V(ref)) makes the VCVS output equal Γ directly.
-   **Parsing**: anchor the regex on the frequency and the column magnitude
    pattern so each `.PRINT` table matches once, for example
    `1\.0000000E\+09\s+([0-9.]+E-01)\s+[0-9.]+E-01\s+[0-9.]+E-01\s`.
-   **Probe GUI (`pspice.exe <file.csd>`)**: With a clean SPB-only `PATH`,
    `pspice.exe <file.csd>` opens the Probe waveform window (`Afx:...`).
    Standard Win32 `GetMenu(hwnd)` returns `0` because PSpice uses an
    owner-drawn MFC command bar (`AfxControlBar140u` titled `MenuBar`). Send
    `VK_INSERT` (`0x2D`) to open the `Add Traces` dialog (`#32770`), set the
    `Trace Expression` edit box (control ID `301`, the bottom-most `Edit` child)
    via `WM_SETTEXT` + `EN_CHANGE`, click `OK` (control ID `1`) via `BM_CLICK`
    (`0x00F5`), and capture the rendered plot with `PrintWindow(hwnd, hdc, 2)`
    (`scripts/06_capture/pspice_probe_add_traces_capture.py`).
    `pspice.exe <file.cir>` or `<file.out>` from a Session 1 task exits without
    a window, and a batch-netlist run has no native schematic picture. Its
    per-tool setup slide may show the solved netlist text with "no tool setup
    image available"; this is accepted.
-   `pspice -b circuit.cir -o output.out` is the generic form; it was not used
    in the verified runs.

Key Netlist Syntax:

```spice
* Differential Receiver Termination
R1 DP VBIAS 50
R2 DN VBIAS 50
VBIAS VBIAS 0 DC 0.8
.AC DEC 50 100MEG 10G
.TRAN 10P 5N
.PROBE
.END
```

--------------------------------------------------------------------------------

## 4. Allegro ECAD Utilities: `extracta` & `techfile`

### 4.1 Headless Geometry Extraction (`extracta`)

Dump physical coordinates, pin locations, and net topologies directly from
Allegro `.brd` databases:

```bash
extracta board.brd view_spec.txt geometry_dump.txt
```

Example `view_spec.txt`:

```
GEOMETRY
NET_NAME!
PIN_NUMBER!
X!
Y!
LAYER!
END
```

### 4.2 Constraint Techfile Import/Export (`techfile`)

Synchronize design rule constraints across layouts:

-   Export constraints:

    ```bash
    techfile -e board_constraints.dcf board.brd
    ```
-   Import constraints:

    ```bash
    techfile -c board_constraints.dcf -o updated_board.brd board.brd
    ```

--------------------------------------------------------------------------------

## 5. Open-Source Spreadsheet-to-Sigrity TCL Automation Reference (`rivosinc/opensipi`)

-   **Upstream Repository**: `https://github.com/rivosinc/opensipi` (Python,
    `Apache-2.0`, 18 stars, pushed 2026-10, usage tag: `REFERENCE`).
-   **Architectural Pattern**: `opensipi` takes tabular CSV/spreadsheet inputs
    (defining power/ground nets, port pin groups, S-parameter extraction ranges,
    and stackup overrides) and auto-generates headless Cadence Sigrity PowerSI
    and Clarity 3D `.tcl` batch scripts, executes the solver, and collates
    Touchstone `.sNp` outputs into summary reports.
-   **Tabular CSV-to-Tcl Pattern**:
    -   `opensipi` demonstrates separating declarative CSV/spreadsheet
        simulation definitions from generated `sigrity::` TCL batch scripts.
    -   Pair declarative CSV/JSON simulation configs with the verified TCL
        templates in `scripts/02_geometry..05_export/` (which handle Clarity
        `DynamicClarity3dResource`, `BOUNDARY_TYPE`, and PowerDC RM `pdcResist`
        requirements documented in Sections 1–2 above).
