# Cadence PowerDC, PowerSI & Clarity 3D Layout API Reference (`powerdc_powersi_and_clarity_api.md`)

API behavior, `.spd` database formatting rules, and Tcl / CLI invocation
conventions for Cadence Sigrity (`PowerDC`, `PowerSI`, `Clarity 3D Layout`).
Core TCL and CLI forms: `powerdc_and_powertree_workflows.md` and
`powersi_clarity_pspice_and_extracta.md`.

--------------------------------------------------------------------------------

## 1. Settings to State in Every Study Plan

-   Sigrity version; whether the run is headless (TCL batch) or interactive.
-   **Parametric geometry variables**: all structural dimensions (`w_trace`,
    `s_pair`, `t_cu`, `h_sub`, `l_trace`, `r_out`, `r_in`, `r_pad`) in the
    canonical `design_variables` dictionary and the companion `<out>.vars.tcl`
    written from the geometry spec (`scripts/02_geometry/powerdc_*_spd.py`,
    `powersi_stripline_diff_spd.py`); never magic numbers in TCL (em-tool-router
    `references/tool_code_library.md` Section 4).
-   For DC: source and sink definitions (pin groups vs single pins), current
    distribution model (equal current vs equal voltage at sink pins), and
    whether pads are treated as shapes.
-   Conductivity and temperature per layer; finished copper thickness.
-   Mesh controls (maximum edge length) and the refinement check plan.
-   For AC / S-parameter sweeps (PowerSI / Clarity 3D): the sweep band and the
    evaluation frequency on every table row (`0.01 GHz - 10 GHz` for 2D
    transmission-line sweeps; `DC - 20 GHz` or `DC - 40 GHz` for passive channel
    S-parameters).

## 2. General Traps (candidate)

-   **Accuracy-mode switches change the model, not just the mesh** (pads as
    shapes, 3D vias, equipotential pads). For a mesh refinement check change the
    maximum edge length instead, and confirm it in the saved options file.
-   **Pads modeled as copper shapes** can connect geometry that a simplified
    tool treats as open (for example a via-in-pad); check how each compared tool
    treats pads.
-   **Point sources and sinks add spreading resistance**: a single-pin terminal
    on a large plane reads higher than a pin group of the real contact size.
-   **Shape order matters in the layout database**: negative (void) shapes cut
    earlier positive shapes of the same net; a translator that drops voids makes
    planes solid and DC resistance too low.
-   **Padstack sizes in `.spd` text are radii, not diameters.**

--------------------------------------------------------------------------------

## 3. Launch and License Traps

### 3.1 `Choose License Suites` Dialog and Seat Inspection (verified)

-   **Symptom**: launched without a saved suite preference, PowerSI / PowerDC
    shows the Qt5 modal `Choose License Suites` (`PowerSI II`,
    `PowerSI (legacy)`, `XtractIM II`, `XtractIM (legacy)`, `[Choose all]`,
    `[ ] Save the chosen suites and do not prompt again`, `[Close]`).
    `[Choose all]` also requests the 0-seat legacy suites, so Layout Workbench
    fails with `No license available.` even when `PowerSI_II` has free seats. On
    the Windows execution host `lmutil lmstat` may fail to resolve the license
    server (`WinSock: Host not found`), while `Cadence Sigrity Suite Manager`
    (`SigritySuiteManager.exe`) still answers. PSpice A/D shows
    `PSpice AD Product Choices` and, for an unlicensed suite,
    `Suite Licensing Error`; a `PATH` / `CDSROOT` that mixes installations
    triggers the cross-installation conflict modal.
-   **Rule**: use `scripts/01_launch_session/cadence_license_suite_selector.py`
    whenever a Cadence GUI is launched (em-tool-router
    `scripts/06_capture/open_gui_review.py` calls it):
    -   Sanitize the environment first: `build_clean_spb_env()` for PSpice /
        Allegro, `build_clean_sigrity_env()` for PowerSI / PowerDC.
    -   Pass the suite flag: `-PSPowerSI_II` (PowerSI), `-PSPowerDC` (PowerDC).
    -   Never click `Choose all`: check only row 1 (`PowerSI II`), check
        `Save the chosen suites...`, click `Close`
        (`handle_sigrity_choose_license_suites()`).
    -   On `No license available.`: `inspect_sigrity_suite_manager_users()`
        selects `LayoutWorkbench` (`PowerSI_II`; `PowerSI` is greyed out because
        `PowerSI_II` sits under `LayoutWorkbench`) or `PowerDC`, clicks
        `[Who is using]`, and captures the `User List`
        (`User | Node | # License`). If all seats are occupied, defer the
        Cadence run and record `N/A - all Cadence license seats in use` with the
        `User List` evidence.
    -   PSpice: `auto_select_pspice_suite()` checks `Use as default`, selects a
        suite in the list box, clicks `OK`, and on `Suite Licensing Error`
        clicks `Yes` to try the next suite.
    -   Call `SetProcessDpiAwareness(2)` and force the window to the foreground
        (`VK_MENU` + `HWND_TOPMOST` + `SetForegroundWindow`) before each
        capture, downscale to 1600 px or less, and inspect the PNG yourself.
-   **Evidence**: Sigrity PowerSI / PowerDC and SPB PSpice A/D, stripline
    differential Zdiff benchmark and later benchmarks (`LayoutWorkbench`
    `Total License: 16`, `User List` 3 in use and 13 free; the false
    `No license available.` from `Choose all` resolved).

### 3.2 All PowerDC Seats Taken: Exit 254 After About 11 s (candidate)

-   **Symptom**: a headless run (`PowerDC -noui -b -PSPowerDC -tcl run.tcl`)
    exits after about 11 s with code 254 and writes no result folder; the
    console shows only start-up noise (`awk: ... GLIBC_2.38 not found`,
    `uniq: write error: Broken pipe`, from the bundled libm; not an error).
-   **Root cause**: every floating PowerDC seat was checked out. Only the
    per-run log next to the `.spd` (`<case>_<MMDDYY>_<HHMMSS>_<pid>.log`) says
    so (`Fetch License .... / No license available.`); a TCP probe of the
    license port still succeeds.
-   **Rule**: before each run check seats with
    `lmutil lmstat -c "$CDS_LIC_FILE" -f PowerDC` (`lmutil` is under
    `<SIGRITY_ROOT>/tools.lnx86/bin/`) and run only if in use < issued
    (em-tool-router `scripts/01_launch_session/license_preflight.sh`). Queue
    cases one at a time (poll every 3 min with a timeout; em-tool-router
    `seat_queue.sh`). After any run without a result file, read the per-run log
    before changing the TCL. Where `lmstat` cannot resolve the server on the
    execution host, use the per-run log as the seat check (em-tool-router
    `references/linux_windows_parity_and_troubleshooting.md` Section 4.3).
-   **Evidence**: PowerDC, straight trace DCR benchmark
    (`Users of PowerDC: (Total of 2 licenses issued; Total of 2 licenses in use)`;
    the seat stayed busy the whole window).

--------------------------------------------------------------------------------

## 4. `.spd` and TCL Traps

### 4.1 Hand-Written `.spd` Needs Every `.EndX` and a Final `.End` (candidate)

-   **Symptom**: a minimal hand-written `.spd` fails in headless PowerDC with
    `At line NN: .PowerDC SimulationType = 1 / Incomplete SPD file.` right after
    license checkout; no result folder. A seat-polling queue retries the broken
    file every cycle and burns license windows.
-   **Rule**: copy the block structure from a tool-exported `.spd`: every `.X`
    block needs its `.EndX` (`.PowerDC` ... `.EndPowerDC`, like `.PowerSI` /
    `.EndPowerSI`) and the file ends with `.End`. In a license queue, retry only
    on `No license available`, never on parse errors (`Incomplete SPD file`,
    `At line`); parse errors appear only in the per-run log, not on stdout.
-   **Evidence**: PowerDC, straight trace DCR benchmark (two seat windows lost
    before `.EndPowerDC` was added).

### 4.2 The Temperature Option Is `-GlobalTemperature` (candidate)

-   **Symptom**: the script stops after
    `sigrity::update option -Temperature {20}`; the per-run log says
    `The parameter {-Temperature} isn't supported.`; no simulation runs and the
    exit code is still 0.
-   **Rule**: `sigrity::update option -GlobalTemperature {20} {!}`, then confirm
    `<Temperature>20</Temperature>` in `<case>_Options.xml`. Judge success by
    the result file (`CSVFolder/Sink.csv` for IR drop, `SimulationResult.xml` /
    `CSVFolder/Resis.csv` for RM), never by the exit code; read the per-run log
    when it is missing.
-   **Evidence**: PowerDC, straight trace DCR benchmark (with
    `-GlobalTemperature {20}` the run completed in about 17 s with
    `<Temperature>20</Temperature>` and
    `<MaxMeshEdgeLength_m>5e-05</MaxMeshEdgeLength_m>`).

### 4.3 Plated Vias Need Inner and Outer Radii (candidate)

-   **Symptom**: `.PadStackDef VIA 1.000000e-01mm Material = COPPER` solves
    without warnings, but PowerDC treats the barrel as a solid cylinder (0.458
    instead of 1.273 mOhm for a 20 um plated barrel, -64 %).
-   **Rule**: write both radii,
    `.PadStackDef VIA <drill/2>mm <drill/2 - plating>mm` (as
    `scripts/02_geometry/powerdc_via_barrel_spd.py` does), or set the plating
    with `sigrity::update PadStack -name {VIA} -PlatingThickness {2e-05} {!}`;
    the value is in metres (`{0.02}` is read as 20 mm and leaves the padstack
    unchanged). Check the saved `.PadStackDef` line: one radius means a solid
    barrel.
-   **Evidence**: PowerDC, via barrel DCR benchmark (`-PlatingThickness {2e-05}`
    produced `.PadStackDef VIA 1.000000e-01mm 8.000000e-02mm`; IR-drop runs:
    solid 0.4580 mOhm, plated 1.2730 mOhm from Sink.csv; RM workflow plated
    1.272833 mOhm).

### 4.4 Batch Archive Is Not Honoured in the PowerDC Workflow (candidate)

-   **Symptom**: `sigrity::save -ArchiveFile {X.zip} {!}` in batch mode creates
    no zip; the log says `File [-ArchiveFile] is saved.` and an `.spd` named
    literally `-ArchiveFile` appears (same with `-ArchiveFile -Zip {X.zip}`).
-   **Rule**: deliver the `.spd` saved by PowerDC after the solve
    (`sigrity::save {<study>_powerdc.spd} {!}`; it carries the setup and reopens
    ready to simulate) and say in the report that it is not a native archive;
    for a true archive use File > Archive Project in the GUI on the execution
    host. Check the output file type after any "archive" step.
-   **Evidence**: PowerDC, straight trace DCR benchmark (the output was ASCII
    text starting with `Title WorkflowKey = ... LayoutWorkbench`).

### 4.5 Clarity 3D Layout (`.spd`) Cutout, `polygonSimplify` & `PolygonVertex` Traps (verified)

-   **Symptom 1 (`-PSPowerSI_II` license failure)**: Launching
    `Clarity3DLayout.exe -noui -b -PSPowerSI_II -tcl <script.tcl>` exits
    immediately with `rc=-2` (`No license available.`), even when Clarity 3D
    Layout seats are free.
    -   **Rule**: Omit `-PSPowerSI_II` when invoking `Clarity3DLayout.exe`
        (`Clarity3DLayout.exe -noui -b -tcl <script.tcl>`), and prepend
        `<CDS_SPB_ROOT>/tools/bin` to `PATH` so Allegro `extracta.exe` is found
        when translating `.brd -> .spd`.
-   **Symptom 2 (Nested `-Points` produces no cutout polygon)**:
    `sigrity::cut addCuttingPolygon -Points {{x1 y1} {x2 y2} ...} {!}` returns
    `0` without writing a `CuttingPolygon` into the `.spd`. Also,
    `sigrity::cut cut` leaves hundreds of disabled nets inside the cutout box
    unless explicitly deleted.
    -   **Rule**: Pass a **flat** meter coordinate list
        (`sigrity::cut addCuttingPolygon -Points {x1 y1 x2 y2 ...} {!}`,
        verifying `CuttingPolygon01 Method = 3` in the `.spd`), use
        `-RemoveViaAndPads {0}` on `sigrity::cut cut` to retain boundary
        stitching vias, and immediately run `sigrity::delete net -disabled {!}`.
-   **Symptom 3 (Spurious insertion-loss dip on a routed differential pair after
    cutout)**: Running `sigrity::process polygonSimplify -net {GND} {!}` (even
    with `- threshold 0.0001`, `100 um`) causes vertex self-intersections at
    narrow copper necks on inner reference planes, amputating ground plane lobes
    and stripping `PolygonVertex` attributes from clipped GND guard-trace
    endpoints. Additionally, running `sigrity::delete layer` (`op7_layer_prune`)
    after `sigrity::process shape {!}` invalidates `PolygonVertex` links on disk
    when the `.spd` is reopened in `solve.tcl`.
    -   **Rule**: Never run `sigrity::process polygonSimplify` on routed board
        ground planes after cutout (`polygon_simplify_threshold = 0.0`), and
        always execute `sigrity::process shape {!}` immediately before
        `sigrity::save` (after all layer pruning and port operations).

--------------------------------------------------------------------------------

## 5. DC Resistance Uses the Resistance Measurement Workflow (candidate)

-   **Symptom**: a "PowerDC resistance" computed with a 1 V VRM on the source
    component and a 1 A equal-current sink on the load, R taken from the
    sink-pin voltage drop, even with
    `sigrity::set pdcSimMode -ResistanceMeasurement {1}` in the script. The
    project stayed an IR-drop workspace (`.spd` title
    `WorkflowKey = 0x1000000067`, `.PowerDC SimulationType = 1`).
-   **Rule**: for any DCR use the RM workflow and read R from its own result
    (template: section 1 of
    `scripts/04_solve/powerdc_rm_accuracy_irdrop_batch.tcl`):
    -   Switch first: `sigrity::update workflow -product {PowerDC} -workflowkey
        {ResistanceMeasurement} {!}`, then
        `sigrity::set pdcSimMode -ResistanceMeasurement {1} {!}`. The mode
        switch alone creates no resistance-measurement objects.
    -   Define resistances with
        `sigrity::add pdcResist -csvfile {<rm.csv>} {!}`. Columns: name, model
        (L2L / L2M / M2L / M2M), positive pin(s), negative pin(s), then two more
        fields; pins as `RefDes.Pin`, several joined by `;`. Two header rows
        ran: `Resistance Name,Model,Positive Pin,Negative Pin,Short VRM,Other
        Component` (row `R_VIA,L2L,U1.1,U2.1,0,0`, via barrel DCR benchmark) and
        `Item Name,Measure Type,Positive Pin/Net,Negative
        Pin/Net,Resistance,inductance` (the batch template). Documented
        alternatives (no run recorded): `sigrity::add pdcResist -auto -net
        {pwr,gnd} -ckt {RefDes} -model {Lumped to Lumped}` and
        `sigrity::add pdcResist -manual -name {...} -model {...}`.
    -   No VRM or sink within one net; a VRM only for power-to-ground loop
        resistance.
    -   Read `sigrity::save pdcResults {<case>_SimulationResult.xml} {!}`
        `RESISTResults/RESISTANCE[@Name]/ResistValue@Value` (7 significant
        digits, main value) and `CSVFolder/Resis.csv` `Value(Ohm)` (6 digits,
        cross-check).
    -   Check the saved `.spd`: `WorkflowKey = 0x1000000068`,
        `SimulationType = 3`, and a `.Resistance Model = 1 ... Name = "R_VIA"`
        block.
    -   Sigrity doc pointers: Layout Workbench User Guide "update workflow";
        PowerDC User Guide "Import Setup" (`pdcResist -csvfile` and its CSV
        format), "Create by Using Existing Components", "Save Results",
        "Resistance Analysis Setup"; Common Workflows in PowerDC and Celsius,
        "Resistance Measurement Generation in PowerDC and Celsius".
-   **IR-drop method, not for DCR**: the VRM + sink route equals R only when the
    sink current is exactly the assumed value and the sink model, pin
    distribution, and return path add nothing (true for a single lumped via, not
    for planes, multi-pin components, shared ground, or L2M / M2M topologies).
    For IR-drop runs, `CSVFolder/SinkPin.csv` `VoltageDrop(V) / PinCurrent(A)`
    carries more digits than `Sink.csv` `PositivePinAverageVoltage` (6
    significant digits); parse with
    `scripts/05_export/powerdc_irdrop_read_sink_csv.py`.
-   **Evidence**: PowerDC, via barrel DCR benchmark, same `.spd`, 50 um mesh, 20
    C (RM L2L U1.1 -> U2.1 = 1.272833e-03 ohm in XML, `Resis.csv` 0.00127283
    ohm, solve about 20 s; IR-drop SinkPin 0.00127283 ohm, Sink.csv 1.2730e-03
    ohm; RM vs IR-drop +0.0002 %).

--------------------------------------------------------------------------------

## 6. Via, Trace, Material, and Stackup Rules for Layout DC

-   **Via barrel length is h + t**: PowerDC charges the barrel from layer
    mid-plane to mid-plane; use h + t in the hand calculation or state the
    convention.
-   **A via-only case is mesh-insensitive (lesson, candidate)**: with the pins
    on the via nodes the only element between the terminals is the lumped barrel
    resistance, so no current crosses the meshed copper and mesh or pad changes
    do nothing; a mesh study there proves nothing. Test via-to-plane spreading
    and anti-pads with current entering through layer copper (a trace or plane
    on each layer); use the via-only case to check the barrel model (length
    convention, plating). Evidence: PowerDC, via barrel DCR benchmark
    (MaxEdgeLength 50 um / 16,260 triangles and 20 um / 100,186 triangles, pads
    0.40 and 0.25 mm: all 1.2730 mOhm from Sink.csv).
-   **Pad-centred pin terminals read high**: the pin voltage is read at the pad
    centre, adding about pad_length / L plus a small spreading term (+1.35 % in
    the straight trace DCR benchmark with 0.1 mm pads on 10 mm; 0.02 mm pads
    gave +0.67 %; refining to 20 um gave 50.039 mOhm).
-   **Materials**: define the conductor as a one-row `.MetalModel` table at the
    reference temperature (`20 5.80046e7`: C, S/m), set the solver temperature
    to the same value with `-GlobalTemperature`, and do not rely on a layout
    tool's library copper (seen at 5.208e7 S/m in layout-derived databases).
-   **Stackup lines** follow the shape blocks:
    `Signal$TOP Thickness = 35u Material = COPPER ...`,
    `PatchSignal$TOP Shape = Signal$TOPpkgshape Layer = Signal$TOP`, a
    dielectric `Medium$1 Thickness = <h>u Material = FR-4`, then the next signal
    layer; thickness values carry their unit suffix (`u` = um) and come from the
    geometry spec.
-   Status of these rules: verified in the straight trace (one layer) and via
    barrel (two layers) DCR benchmarks with the
    `scripts/02_geometry/powerdc_*_spd.py` generators.

--------------------------------------------------------------------------------

## 7. PowerDC Report Pictures (essential, candidate)

-   **Symptom**: a headless PowerDC run cannot make any picture: there is no
    batch image export, and a matplotlib redraw shows the intended model, not
    the solved one.
-   **Rule**: make the pictures in a GUI session on the execution host with
    `scripts/06_capture/powerdc_layout_and_dialog_capture.py`:
    -   Layout view: a TCL file that opens the `.spd`, runs `sigrity::zoom area
        -left {..mm} -right {..mm} -bottom {..mm} -top {..mm}`, then
        `sigrity::save layoutViewWithZoomedRegion -fileName {<file.png>} {!}`
        (native PNG).
    -   Stackup / Pad Stack: `sigrity::open window stackup` (or `padStack`) and
        capture the dialog with Win32 `PrintWindow` (`PW_RENDERFULLCONTENT`).
    -   Run in the user's interactive, unlocked session (scheduled task "run
        only when user is logged on", `pythonw.exe`); a locked desktop gives
        all-black captures, so check every capture for non-black pixels. Leave
        PowerDC open for the owner review. Downscale images over about 3000 px
        before an agent reads them. If nothing works, write "no tool image
        available"; never redraw. `sigrity::snapshot layer ... -p <file.bmp>`
        wrote no file (UNVERIFIED).
-   **Evidence**: PowerDC, straight trace and via barrel DCR benchmarks (native
    layout PNG 3345 x 1271 px, Stackup dialog 1205 x 527 px, main window 2208 x
    1200 px, all non-black).

--------------------------------------------------------------------------------

## 8. PowerSI TraceCheck Differential Pairs and `TraceCKResult` XML (candidate)

-   **Symptom**: TraceCheck in batch TCL on two coupled traces (`D_P`, `D_N`)
    writes `<stem>_ImpSum_<ts>.csv` and `<stem>_CplSum_<ts>.csv`, but
    `<stem>_DiffImpSum_<ts>.csv` has a header row only.
-   **Root cause**: TraceCheck does not pair nets by name suffix; the
    differential summary needs an explicit
    `sigrity::add diffPair {D_P} {D_N} {!}` before the simulation starts. The 2D
    field solver still writes the coupled 2x2 per-unit-length `<SegL>` (H/m) and
    `<SegC>` (F/m) matrices into `TraceCKResult_<stem>_<ts>_result.xml` under
    each `<Trace><SESeg>`.
-   **Rule**: always add the differential pair
    (`sigrity::add diffPair {D_P} {D_N} {!}`) and enable single-ended and
    differential checks; in addition parse
    `TraceCKResult_<stem>_<ts>_result.xml` (`<SegL>`, `<SegC>`) for full
    floating-point precision: $Z_{0o} = \sqrt{(L_{11} - L_{12})/(C_{11} -
    C_{12})}$, $Z_{diff} = 2 Z_{0o}$, $Z_{0e} = \sqrt{(L_{11} +
    L_{12})/(C_{11} + C_{12})}$.

--------------------------------------------------------------------------------

## 9. Script & Workflow Entry Points

Calling Language / Module                                          | Method / Workflow Entry Point                                                                                                                          | Purpose
:----------------------------------------------------------------- | :----------------------------------------------------------------------------------------------------------------------------------------------------- | :------
Python (`scripts/02_geometry/powersi_stripline_diff_spd.py`)       | `generate(spec_path, out_spd)` + `sigrity::add diffPair {<P>} {<N>} {!}` + `sigrity::update workflow -product {PowerSI} -workflowkey {TraceCheck} {!}` | Generates coupled stripline `.spd` geometry, runs PowerSI 2D `TraceCheck` (`PowerSI.exe -noui -b -tcl`), and extracts `<SegL>` / `<SegC>` from `TraceCKResult_*.xml`
Python (`scripts/02_geometry/powerdc_straight_trace_spd.py`)       | `generate_straight_trace_spd(spec, out_spd)` + `sigrity::update option -GlobalTemperature {<T_C>} {!}`                                                 | Generates a single-layer trace `.spd` with parametric `design_variables` and `.vars.tcl` for PowerDC Resistance Measurement or IR-drop analysis
Python (`scripts/02_geometry/powerdc_via_barrel_spd.py`)           | `generate_via_barrel_spd(spec, out_spd)` (`.PadStackDef VIA <r_out>mm <r_in>mm`) + `sigrity::add pdcResist -csvfile {<rm.csv>} {!}`                    | Generates a two-layer hollow plated via barrel `.spd` and runs the PowerDC `ResistanceMeasurement` (`WorkflowKey = 0x1000000068`) L2L resistance extraction
Python (`scripts/05_export/powerdc_irdrop_read_sink_csv.py`)       | `read_sink_pin_csv(sink_pin_csv, sink_csv)`                                                                                                            | Parses `CSVFolder/SinkPin.csv` (`VoltageDrop(V) / PinCurrent(A)`) and cross-checks against `CSVFolder/Sink.csv`
Python (`scripts/06_capture/powerdc_layout_and_dialog_capture.py`) | `sigrity::zoom area` + `sigrity::save layoutViewWithZoomedRegion -fileName {<png>} {!}` + `sigrity::open window stackup`                               | Exports zoomed `.spd` layout view PNGs and captures Stackup / Pad Stack GUI dialogs via Win32 `PrintWindow`
