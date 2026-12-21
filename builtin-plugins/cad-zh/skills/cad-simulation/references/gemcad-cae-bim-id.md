---
name: gemcad-cae-bim-id
description: >-
  Enterprise CAE Solvers (Ansys Mechanical structural FEA, Ansys Fluent CFD,
  Ansys AEDT PyAEDT, Simcenter FloEFD, SIMULIA Abaqus, COMSOL Multiphysics,
  MATLAB/Simulink, Cadence Sigrity, Keysight ADS, CST Studio), standalone
  Touchstone S-parameter/mixed-mode Sdd21/TDR impedance analysis
  (.s1p/.s2p/.s4p/.s8p), datacenter BIM (Revit .rvt, IFC .ifc, Navisworks .nwd),
  and Industrial Design (Rhino 3D, KeyShot CMF) via GemCAD.
metadata:
  publisher: google
---

# GemCAD Enterprise CAE, EM/SI/PI, BIM & Industrial Design (`gemcad-cae-bim-id`)


Use the `cae_bim_id` adapter MCP tools (enabled via `enterprise_cae_solvers` and
`bim_and_industrial_design` feature flags, or `all_multicad`) for strict
real-solver passthrough (`STRICT_REAL_SOLVE = True`).


## 2. Enterprise Structural, CFD & Multiphysics Solvers

1.  **`cae_solvers_entitlement_audit`**:
    -   Probes local Linux and paired Windows hosts for Ansys Mechanical
        (`MAPDL.exe` / `ansys*.exe`), Workbench (`RunWB2.exe`), Fluent
        (`fluent`), AEDT (`ansysedt`), Simcenter FloEFD (`run-FloEFD.sh` /
        `efdsolver`), SIMULIA Abaqus (`abaqus`), COMSOL (`comsolbatch`), MATLAB
        (`matlab`), and Python bindings (`ansys.mapdl.core`,
        `ansys.fluent.core`, `ansys.aedt.core`, `ifcopenshell`, `rhino3dm`).
2.  **`ansys_mechanical_or_fluent_run`**:
    -   Executes real headless Ansys MAPDL
        (`-b -np <nproc> -i <deck> -o <out>`), Fluent
        (`fluent 3ddp -g -t<nproc> -i <journal>`), or Workbench
        (`RunWB2.exe -B -R <journal.wbjn>` with `solver="workbench"`), locally
        or on a paired Windows host (`run_on="windows"`). Parses real
        convergence, `SEQV` von Mises stress, `USUM` displacement, or CFD
        residuals.
    -   For long runs (`>60s`), pass `async_mode=True` and poll with
        `action="status", job_id="..."` (or `action="cancel"`).
3.  **`abaqus_or_floefd_run`**:
    -   Runs SIMULIA Abaqus
        (`abaqus job=<name> input=<deck.inp> cpus=<N> interactive`) on `.inp`
        decks compatible with GemCAD's Gmsh+CalculiX pipeline (parsing `.sta`
        status), or Simcenter FloEFD batch solves (`efdsolver` / `run-FloEFD.sh`
        on `.xmlconfig`), parsing text logs and `<run>.info.json` while flagging
        OOM kills (`ExitCode 137`).
    -   **Thermal CFD Routing**:
        -   SOLIDWORKS Flow Simulation on `.SLDPRT`/`.SLDASM` ->
            `sw_run_cosmos_fea(study_type="fluid")`.
        -   Standalone Simcenter FloEFD -> export `.xmlconfig` and pass to
            `abaqus_or_floefd_run(solver="floefd", input_path=...)`
            (`extra_args="--continue"` resumes without re-meshing).
        -   Electronics / PCB electro-thermal -> Ansys Icepak via PyAEDT (see
            Section 3).
4.  **`comsol_or_matlab_batch_run`**:
    -   Executes `comsol batch -inputfile <in.mph> -outputfile <out.mph>` and
        `matlab -batch "run('<script.m>')"`. MATLAB scripts may emit
        `GEMCAD_RESULT_JSON:<json>` for structured metric capture.

## 3. Local EM / SI / PI Scripting & Touchstone Post-Processing

For deep multi-vendor EM, SI, and PI workflows, consult the bundled specialist
skills (`em-tool-router`, `ansys-simulation`, `sigrity-simulation`,
`ads-simulation`, and `cst-simulation`) and their standalone local scripts. When
looking up vendor APIs or CLI flags, run `discover_vendor_docs.py` (in
`em-tool-router`) or use live runtime introspection (`help()`, native `ads-mcp`
`search_docs`, Tcl `info commands`, or CLI `-help`) and official online portals
rather than assuming hardcoded install directories or release years. When
automating user-licensed EM/SI/PI tools locally, use headless batch scripts and
neutral handoffs (`.step`, `.edb`/ODB++/IPC-2581, `.spd`, `.s2p`/`.s4p`/`.s8p`):

-   **Ansys PyAEDT (HFSS, SIwave, Q3D, Icepak)**:
    -   Drive headless non-graphical sessions (`non_graphical=True`) using
        `ansys.aedt.core` (`Hfss`, `Hfss3dLayout`, `Q3d`, `Icepak`) and `pyedb`
        for PCB stackup/net/port setup.
    -   **Pre-solve gate**: Always run `app.validate_simple()` (or `solve=False`
        sanity check) before launching long adaptive sweeps; export S-parameters
        to Touchstone `.sNp` via `app.export_touchstone(...)`.
-   **Cadence Sigrity (PowerDC, PowerSI, Clarity 3D)**:
    -   Translate Allegro `.brd` or ODB++/IPC-2581 into `.spd`, run PowerDC
        IR-drop or PowerSI broadband S-parameter extraction via Tcl batch
        scripts, and export Touchstone `.sNp` files for SI/PI review.
-   **Keysight ADS (`hpeesofsim` & Momentum)**:
    -   Run schematic/channel netlists headlessly via `hpeesofsim <netlist.net>`
        or Momentum 2.5D EM (`MomEngine`) and export `.sNp` / `.ds` datasets.
-   **CST Studio Suite (3D MWS & PCB Layout)**:
    -   Automate via `cst.interface` (`DesignEnvironment`) or VBA history macros
        and export `.sNp` Touchstone results after time/frequency-domain solves.
-   **Standalone Touchstone S-Parameter & TDR Analysis
    (`gemcad_analyze_touchstone`)**:
    -   Run `touchstone_analyzer` (`gemcad_analyze_touchstone`) directly on any
        `.s1p`, `.s2p`, `.s4p`, or `.s8p` file from HFSS, SIwave, PowerSI, ADS,
        CST, or VNA measurements:
    -   Single-ended Insertion Loss (`S21`), Return Loss (`S11`), NEXT (`S31`),
        and FEXT (`S41`).
    -   4-port **mixed-mode** (`Sdd11`, `Sdd21`, `Scd21`, `Sdc21`, `Scc11`,
        `Scc21`) supporting both `(1,3)->(2,4)` (`port_ordering="13_24"`) and
        `(1,2)->(3,4)` (`port_ordering="12_34"`) differential pair conventions.
    -   Exact singular-value **passivity** ($\sigma_{\max}(S) \le 1 +
        \text{tol}$) and **reciprocity** ($\max |S_{ij} - S_{ji}| \le
        \text{tol}$) gates.
    -   Gaussian step-response **TDR impedance profile** $Z(t)$ with
        configurable 10–90% rise time (`t_rise_ps`, default `35 ps`), reporting
        `z_min_ohm`, `z_max_ohm`, `z_mean_ohm`, and top reflection peak
        locations.
    -   Open `.s2p` / simulation waveforms interactively via
        `gemcad_viewer_open(path_or_demo="channel.s2p", tab="waveforms")`.

## 4. BIM & Industrial Design (`bim_and_industrial_design`)

1.  **`revit_or_bim360_inspect`**:
    -   Inspects local `.ifc` OpenBIM files via `ifcopenshell` or ISO-16739 STEP
        entity parsing (`IFCPROJECT`, `IFCBUILDING`, `IFCBUILDINGSTOREY`,
        `IFCSPACE`, MEP/structural counts) and validates `.rvt`/`.nwd`/`.nwc`
        containers for MCAD/CFD handoff.
    -   Executes real batch exports (`action="export_journal"` or `"export"`,
        `export_format="ifc"|"dwg"|"dxf"|"nwc"|"nwd"`, `ifc_version="IFC4"`,
        `async_mode=True|False`, with `action="status"|"cancel", job_id=...`) on
        local/paired Windows hosts via desktop Autodesk Revit (`pyrevit`,
        `BatchRvt.exe`, or native Revit journal + auto-compiled C#
        `IExternalApplication`) or Navisworks Manage/Simulate
        (`FileToolsTaskRunner.exe`), plus explicit opt-in `backend="aps"` for
        Autodesk Platform Services Model Derivative cloud translation
        (non-confidential files only; `backend="auto"` never uploads to cloud).
2.  **`rhino_or_keyshot_execute`**:
    -   Inspects `.3dm` OpenNURBS files via `rhino3dm` or runs headless Rhino
        (`/nosplash /runscript`), and executes KeyShot Python CMF render scripts
        (`keyshot -script`) on `.step`/`.bip`/`.3dm` assemblies.

## 5. Strict Real-Solve Guarantee & `fea_trust` Audits

Never fabricate FEA, CFD, EM, or render metrics. Missing solvers return
`status="unavailable"` with `strict_real_solve=True`. Structural solves attach a
solver-agnostic `fea_trust` audit checking clean solver exit, reaction-force
equilibrium (`PRRSOL` / `RF` totals when `applied_force_n` is supplied), mesh
convergence, and BC singularities. Treat `trust_status="untrusted"` as a
numerical blocker, and evaluate `safety_factor` against the project's domain FoS
target.

## 6. Verified Gotchas (Windows 11 BIM & PowerShell 5.1)

-   **Windows OpenSSH `KILL_ON_JOB_CLOSE` terminates async children (Windows 11
    OpenSSH)**: *Symptom*: detached `subprocess.Popen` (`DETACHED_PROCESS`) or
    PowerShell `Start-Process` jobs vanish immediately when the launching SSH
    command exits. *Root cause*: Windows OpenSSH runs exec commands in a Job
    Object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`. *Rule*: include
    `CREATE_BREAKAWAY_FROM_JOB` (`0x01000000`, falling back cleanly on
    `OSError`) in `_spawn_command(async_mode=True)`. *Evidence*: live Windows 11
    SSH verification confirmed `DETACHED_PROCESS` alone died on SSH exit while
    `CREATE_BREAKAWAY_FROM_JOB` survived to completion.
-   **PowerShell 5.1 `Get-Content -Raw` serializes as a 385 KB ETS object
    (Windows PowerShell 5.1)**: *Symptom*: `ConvertTo-Json` turns a
    `Get-Content -Raw` string into
    `{"value": "...", "PSPath": ..., "PSDrive": ...}`. *Root cause*:
    `Get-Content` attaches ETS `NoteProperty` fields to the returned string.
    *Rule*: always cast `[string](Get-Content -LiteralPath ... -Raw)` before
    `ConvertTo-Json`. *Evidence*: live Windows 11 PowerShell 5.1
    ConstrainedLanguage poll check.
-   **Non-Admin `taskkill /T` `Access denied` (Windows 11 CLM)**: *Symptom*:
    `taskkill /T /F /PID` exits `1` (`ERROR: Access denied`) for non-Admin
    sessions. *Rule*: fall back to walking `Win32_Process` child PIDs via
    `Get-CimInstance` and calling `Stop-Process -Id <pid> -Force` in
    `cae_cancel_job.ps1`. *Evidence*: live Windows 11 ConstrainedLanguage
    cancellation test.
-   **Revit `pyrevit` / `BatchRvt` IronPython 2.7 & `.NET` runtime-only hosts**:
    *Rule*: keep Revit Python exporter templates IronPython 2.7 + Py3 compatible
    (`open(..., "rb"/"wb")`, `os.makedirs` without `exist_ok`, `os.rename`),
    never call `doc.Close(False)` on a pre-opened active document, and verify
    `dotnet --list-sdks` matches the required Revit SDK major before selecting
    `dotnet build` for Revit 2025+. *Evidence*: live Windows 11 `csc.exe` +
    `dotnet.exe` probe.
-   **Revit 2027 `.NET 10` TFM, `SpaceBoundaries`, `ApplicationInitialized`, and
    `FailuresProcessing` (Revit 2027.4 on Windows 11)**: *Symptom*: C# add-ins
    fail to compile on `net8.0-windows` (`System.Runtime` 8 vs 10) or
    `IFCExportOptions.SpaceBoundaries` (`CS1061`), `Jrn.RibbonEvent` is skipped
    on the zero-document Home screen, and older `.rvt` upgrades stall on modal
    warning dialogs. *Root cause*: Revit 2027 targets `net10.0`, dropped
    `SpaceBoundaries`, disables Ribbon external tools before a doc opens, and
    routes upgrade warnings through `FailuresProcessing`. *Rule*: read
    `RevitAPI.runtimeconfig.json` for TFM/SDK major, use
    `AddOption("SpaceBoundaryLevel", "1")`, run via `IExternalApplication` +
    `ApplicationInitialized`, and delete warnings in `FailuresProcessing`.
    *Evidence*: live Revit 2027.4 headless Session-0 export of
    `rac_basic_sample_project.rvt` -> 13.85 MB IFC4 (`rc=0`, 81.7s).
