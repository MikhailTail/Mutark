# Linux vs Windows Parity & Troubleshooting Guide (`linux_windows_parity_and_troubleshooting.md`)

This reference documents the 6-Category Tool Classification Matrix, verified
execution behaviors, platform boundaries, and operational workarounds across
Linux and Windows execution environments for commercial EM and circuit
simulation suites.

--------------------------------------------------------------------------------

## 0. 6-Category Tool Classification Matrix

<!-- mdformat off(table) -->

| Category | Tool Type & Dimensionality | Engineering Domains | Controlled Solvers | Specialist Skills & MCP Servers |
| :--- | :--- | :--- | :--- | :--- |
| **Category 1** | **3D Full-Wave EM Solvers** *(3D FEM / FIT-TD)* | Antennas, RF/mmWave filters, waveguides, cavities, 3D via/connector transitions, EMI/RFI | Ansys HFSS 3D (`Hfss`), CST Studio Suite 3D (`MWS`), Cadence Clarity 3D Layout/Workbench | `ansys-simulation`, `cst-simulation`, `sigrity-simulation` |
| **Category 2** | **3D Quasi-Static RLCG & Magnetics** *(3D BEM / FEM)* | Package/leadframe/via $R, L, C, G$ parasitics, busbars, inductors, transformers, motors | Ansys Q3D Extractor (`Q3d`), Ansys Maxwell 2D / 3D (`Maxwell2d`, `Maxwell3d`) | `ansys-simulation` |
| **Category 3** | **2.5D Planar & Hybrid Layout EM** *(2.5D MoM / Hybrid FEM)* | Multi-layer PCB & IC package S-parameter extraction, broadband PDN $Z(f)$, plane resonances | Ansys HFSS 3D Layout & PyEDB (`Hfss3dLayout`, `Edb`), Cadence PowerSI 2.5D, Keysight ADS Momentum / FEM | `ansys-simulation`, `sigrity-simulation`, `ads-simulation` |
| **Category 4** | **2D Cross-Section Field Solvers** *(2D FEM / Analytical)* | Differential & single-ended microstrip/stripline/CPW $Z_0, Z_{\text{diff}}, \varepsilon_{\text{eff}}$ and $R, L, G, C(f)$ | Ansys 2D Extractor (`Q2d`), Cadence PowerSI 2D (`TraceCheck`), Keysight ADS 2D (`SSUB` + `MLIN`/`SCLIN`, LineCalc) | `ansys-simulation`, `sigrity-simulation`, `ads-simulation` |
| **Category 5** | **DC Resistance, IR-Drop, PowerTree & Thermal** | PDN pin-to-pin resistance (`RM`), static IR-drop, power tree (`PowerTree`), electro-thermal $\Delta T$ | Cadence PowerDC (`RM`, IR-Drop, Thermal), PowerTree (`AMMWorkflow`, `sdaReliability`), Ansys SIwave-DC & Icepak | `sigrity-simulation`, `ansys-simulation` |
| **Category 6** | **Circuit, High-Speed Channel & ECAD DB** | S-parameter cascading, transient/HB circuits, IBIS-AMI eye simulation, `.brd`/`.spd`/`.aedb` DB editing | Keysight ADS (`hpeesofsim`, ChannelSim), Ansys Circuit (`Nexxim`), Cadence PSpice / Broadband SPICE, Allegro (`extracta`, SKILL) | `ads-simulation`, `ansys-simulation`, `sigrity-simulation`, `cadence-allegro` |

<!-- mdformat on -->

--------------------------------------------------------------------------------

## 1. Platform Parity Matrix

Simulation Suite & Task                | Linux Native Status                                                 | Windows Remote Status                                             | Recommended Host / Action
:------------------------------------- | :------------------------------------------------------------------ | :---------------------------------------------------------------- | :------------------------
**Cadence PowerDC (Batch RM)**         | **100% Verified**: Headless batch solve via `SigritySuiteCon.exe`   | **100% Verified**: PowerShell batch command                       | Linux or Windows
**Cadence PowerDC (GUI Capture)**      | **100% Verified**: `SigritySuite.exe` under `Xvfb` + `import`       | **100% Verified**: Remote desktop / scheduled task window capture | Linux (`Xvfb :199`)
**Cadence PowerTree (CLI / Py)**       | **100% Verified**: `PowerTree.exe -b -PSPowerDC -NoUI -py`          | **100% Verified**: Standalone PowerShell CLI                      | Linux or Windows
**Cadence PowerTree (Allegro Canvas)** | **100% Verified**: `sdaReliability::buildPowerTopology` (TCL/SKILL) | **100% Verified**: Allegro command window / journal               | Linux or Windows
**Cadence PowerSI (TraceCheck 2D)**    | **100% Verified**: `SigritySuiteCon.exe --powersi -tcl`             | **100% Verified**: PowerShell batch command                       | Linux or Windows
**Keysight ADS (Circuit Netlist)**     | **100% Verified**: Bundled Python + `ads.CircuitSimulator()`        | **100% Verified**: `hpeesofsim` netlist solve                     | Linux or Windows
**Keysight ADS (Dataset Engine)**      | **100% Verified**: `dataset.Dataset.to_dataframe("SP1.SP")`         | **100% Verified**: Bundled Python DataFrame extraction            | Linux or Windows
**Ansys PyEDB (Synthetic Board)**      | **100% Verified**: Local `EDB_RPC_Server` (gRPC UDS)                | **100% Verified**: PyEDB gRPC / .NET                              | Linux or Windows
**Ansys PyAEDT Modeler (3D/2D)**       | **100% Verified**: Geometry, variables, boundaries, setups          | **100% Verified**: Full PyAEDT model build                        | Linux or Windows
**Ansys `export_model_picture()`**     | **100% Verified**: Direct non-graphical PNG export                  | **100% Verified**: Graphical / remote session export              | Linux or Windows
**Ansys COM Solvers (Q3D/Q2D)**        | **Partial**: Meshing passes; field solves hit MainWin/glibc traps   | **100% Verified**: Full quasi-static / DC/AC matrix extraction    | **Windows Remote** (`-batchsolve`)
**Ansys Circuit (Nexxim Solve)**       | **Partial**: Modeler & `.cir` export pass; `nexxim.exe` segfaults   | **100% Verified**: Full Nexxim LNA / Transient / Eye solve        | **Windows Remote** (`-batchsolve`)

--------------------------------------------------------------------------------

## 2. Linux Environment Traps & Proven Fixes

### 2.1 Ansys Legacy COM Solvers & MainWin Runtime Failure

-   **Symptom**:
    -   `nexxim.exe` terminates with exit code 139 (Segmentation fault).
    -   `EXTRACTOR2DCOMENGINE.exe` (Q2D) or `Q3DCOMENGINE.exe` (Q3D) meshing
        completes, but the field matrix solve terminates unexpectedly or
        deadlocks at 0% CPU.
-   **Root Cause**:
    -   Legacy Ansys field and circuit solver binaries (`nexxim.exe`,
        `Q3DCOMENGINE.exe`, `EXTRACTOR2DCOMENGINE.exe`) are wrapped with
        **MainWin (`mainwin561/Linux64/mw`)**.
    -   On Debian-based distributions and modern Linux kernels (with
        `glibc 2.38+`), `$ANSYSEM_ROOT261/rpm` checks
        `grep -qi ubuntu /etc/os-release || exec rpm "$@"`, failing with
        `rpm: not found`, and memory structures crash inside MainWin
        compatibility libraries.
-   **Architecture Fix**:

    -   `ansysedt` (gRPC UDS), `EDB_RPC_Server`, `pyaedt` modeler (`Hfss`,
        `Q3d`, `Q2d`, `Circuit`, `Maxwell3d`), netlist generation, and
        `post.export_model_picture()` run **100% natively on Linux**.
    -   For full field/matrix solves (Q3D/Q2D RLCG extraction, Nexxim
        LNA/transient solves), dispatch the `.aedt` project to the remote
        Windows execution host:

    ```bash
    ssh <execution_host> "ansysedt.exe -ng -batchsolve -machinelist list=localhost:1:4 <work_dir>/project.aedt"
    ```

    -   Copy back the solved `.aedt` and `.aedtresults` to Linux; opening and
        post-processing the solution data in PyAEDT on Linux works 100%
        reliably.

### 2.2 Cadence `LD_LIBRARY_PATH` & `libm.so.6` Conflict

-   **Symptom**:
    -   Sourcing Sigrity environment causes standard Linux utilities (`awk`,
        `grep`, `sed`, `sort`) to fail with: `awk:
        /lib/x86_64-linux-gnu/libc.so.6: version 'GLIBC_2.38' not found
        (required by <sigrity_root>/libm.so.6)`
-   **Root Cause**:
    -   `$SIGRITY_ROOT/tools/lib/64bit/Ubuntu/libm.so.6` is an older shared
        object bundled by the vendor. When placed early in `LD_LIBRARY_PATH`,
        host binaries link to it and mismatch with host `libc.so.6`.
-   **Production Solution**:

    -   Maintain a dedicated compatibility directory `~/.local/lib/eda_compat`
        containing symlinks for required legacy libraries (`libffi.so.6`,
        `libpcre.so.1`).
    -   Prepend `~/.local/lib/eda_compat:/usr/lib/x86_64-linux-gnu` **before**
        the Sigrity library paths:

    ```bash
    export LD_LIBRARY_PATH="$HOME/.local/lib/eda_compat:/usr/lib/x86_64-linux-gnu:$SIGRITY_ROOT/tools/Qt/v5/64bit/lib:$SIGRITY_ROOT/tools/lib/64bit:$SIGRITY_ROOT/tools/lib/rpath/64bit:$SIGRITY_ROOT/tools/bin:$SIGRITY_ROOT/share/oa/lib/lnx86/opt:$SIGRITY_ROOT/openmpi/lib:$SIGRITY_ROOT/tools/TPtools/tbb/lib64:$SIGRITY_ROOT/tools/TPtools/cuda-12.3/lib64"
    ```

### 2.3 Cadence Suite Flags & Modal Dialog Stalls

-   **Symptom**:
    -   Headless batch runs of `SigritySuite.exe` or `SigritySuiteCon.exe` stop
        responding indefinitely with 0% CPU.
-   **Root Cause**:
    -   Without explicit license suite selection flags, Sigrity launches a modal
        GUI pop-up: "Choose License Suites". In headless mode, the process waits
        forever for user input.
-   **Production Solution**:
    -   Always pass the product suite flag on every invocation:
    -   PowerDC: `-PSPowerDC`
    -   PowerSI: `-PSPowerSI_II`

### 2.4 Headless GUI Layout Capture via `Xvfb`

-   **Symptom**:
    -   Graphical EDA tools (`SigritySuite.exe`, `PowerTree.exe`) fail to start
        on headless Linux machines with `Cannot open display`.
-   **Production Solution**:

    -   Spawn an X Virtual Framebuffer display:

    ```bash
    Xvfb :199 -screen 0 1920x1080x24 &
    export DISPLAY=:199
    ```

    -   Launch the tool and capture the root window using ImageMagick:

    ```bash
    import -window root /tmp/layout_capture.png
    ```

    -   Terminate the tool and `Xvfb` process when capture is complete.

--------------------------------------------------------------------------------

## 3. Windows Execution Host Run Rules


### 3.1 Host, Folders, and File Hygiene

-   Read the execution host and folders from the user's site configuration or
    from command-line arguments. Never choose a host yourself or write one into
    shared files; if a value is missing, ask the user.


-   Store each run on the execution host under
    `<local_sim_root>/<study>/<vendor_tool>/` (for example `cadence_powerdc/`,
    `ansys_q3d/`, `ansys_q2d/`, `cadence_powersi/`, `ads_simulation/`).

-   Push the script and inputs over the multiplexed SSH connection, run with
    output redirected to a log in that folder, and fetch `tool_exports/` and
    archives back into the local run folder, verifying file counts and sizes.

-   When the study is closed, close the tool GUIs on the execution host, keep
    only the results (`tool_exports/`, report files) and the tool project files
    (`.spd`, `.aedt` + `.aedtresults`, `.aedtz`), and delete scratch runs,
    `.aedt.batchinfo`, `<project>.pyaedt`, and reviewed logs.

### 3.2 Polling Cadence and Progress Signals

-   **Never block on a long solve.** Start the solver as a detached job, then
    check its status periodically.
-   **Poll on the expected run time, not one long timer.** Estimate the solve
    time from the model size or a previous run of the same structure. For a
    simple model (about a minute) check first at about **60 s**; after that poll
    at about one fifth of the expected time (for example every 2 min for a 10
    min solve).
-   **Read the tool's own progress signal on each poll:**
    -   Ansys AEDT: the batch log (`<project>.aedt.batchinfo/*.log`) for
        `Normal completion` or engine errors (`Com Engine non-responsive`,
        `Engine terminated unexpectedly`).
    -   Cadence PowerDC: `SimulationResult.xml` / `CSVFolder/Resis.csv`
        (Resistance Measurement) or `CSVFolder/Sink.csv` (IR drop), plus the
        per-run log next to the `.spd`.
    -   Stop polling as soon as the run finishes or fails.

### 3.3 Owner GUI Review via an Interactive Scheduled Task

A remote shell (SSH, WinRM) runs in a non-interactive Windows session, so any
GUI it starts is invisible. Use one scheduled task that runs in the owner's
logged-on session, with a windowless Python launcher as the action (never a
`.cmd` or `.bat`, which flashes a console):

```bat
schtasks /Create /F /TN <task_name> /SC ONCE /ST 00:00 /IT /RU <owner_account> ^
  /TR "\"<pythonw.exe>\" \"<path>\open_gui_review.py\" \"<path>\config.json\""
schtasks /Run /TN <task_name>
rem wait for <status_dir>\open_status.json to show "t1", then:
schtasks /Delete /F /TN <task_name>
```

`/IT` runs the task only when the user is logged on (interactive). Fill every
`<placeholder>` from the user's site config.

-   Script: `scripts/06_capture/open_gui_review.py` with a config like
    `scripts/06_capture/open_gui_review.example.json`. Verified in the via
    barrel DCR benchmark (the installed AEDT Q3D and PowerDC releases opened
    from one task; 6 native 1600x900 AEDT pictures in about 60 s; no console
    window).
-   Close the batch-solve session first; the script removes a stale
    `<project>.aedt.lock`.
-   AEDT: `non_graphical=False, new_desktop=True, close_on_exit=False`, then
    `release_desktop(close_projects=False, close_desktop=False)`, so AEDT stays
    open after the script ends.
-   PowerDC: `PowerDC.exe -PSPowerDC -tcl open.tcl` with
    `sigrity::open document {<spd>} {!}`, launched with `CREATE_NO_WINDOW`. For
    PowerDC pictures use `sigrity-simulation`
    `scripts/06_capture/powerdc_layout_and_dialog_capture.py`.
-   Check `open_status.json` for `aedt_error` / `powerdc_error` and the picture
    results, then delete the scheduled task.
-   Downscale any picture over about 2000 px on the long side before an agent
    reads it.

--------------------------------------------------------------------------------

## 4. License and File-Transfer Traps

Each trap keeps one evidence line. `candidate` = seen in one study, not yet
confirmed by a second.

### 4.1 A Reachable Port Is Not a Free Seat

-   Verify every license server in the list with `lmutil lmstat` before the
    first solve. A reachable port alone is not enough: when all seats are
    checked out the solver fails anyway. For FlexLM, check free seats with
    `lmutil lmstat -c <license variable value> -f <feature>` (or MCP
    `describe_eda_hosts(probe=True)` / `check_license`) and run only when "in
    use" is below "issued": `scripts/01_launch_session/license_preflight.sh`
    (exit 0 = a server is up and a seat is free; `--from-log` reads the solver
    per-run log instead). Queue cases one at a time with
    `scripts/01_launch_session/seat_queue.sh`.


-   Report only that a license variable is set and whether its server answers;
    never print, log, or record its value.

### 4.2 One Refused Server in a Multi-Server List Is Not the Failure (candidate)

-   **Symptom**: one of three servers in `port@a:port@b:port@c` refuses TCP
    connections; `lmstat` prints
    `Cannot connect to license server system (-15,570:115)` for it.
-   **Rule**: FlexLM tries the servers in list order, so checkout still works
    from the others. Probe every server; pass = at least one server up AND a
    free seat. Do not reorder or edit the site license variable to "fix" one
    down server.
-   **Evidence**: Ansys Q3D and Cadence PowerDC (installed releases), straight
    trace DCR benchmark (one of three servers refused on both the 5280 and 1055
    lists; Q3D checked out `elec_solve_q3d` normally).

### 4.3 Every Server Times Out: Check the Tunnels First (candidate)

-   **Symptom**: the preflight reports `license servers reachable: 0 of 3` for
    both the Cadence and Ansys lists ("Network is unreachable" or timeouts),
    although the servers answered the day before.
-   **Root cause**: on that host the license servers are reached through
    user-session tunnels with a fixed lifetime that drop after idling.
-   **Rule**: check the tunnel or session status first, before touching solver
    settings or license variables. Do not re-open tunnels without the user's
    approval; run on the designated execution host if its licenses are
    reachable. On that host the bundled `lmutil lmstat` may fail to resolve the
    server's internal host name (`HOST_NOT_FOUND`) even though checkout works;
    use the solver's per-run log ("Fetch License" followed by "File ... is
    loaded") as the seat check (`license_preflight.sh --from-log`).
-   **Evidence**: Cadence PowerDC (installed release), straight trace DCR
    benchmark (Linux tunnels terminated; Windows host tunnels connected,
    `lmstat` returned `HOST_NOT_FOUND`, PowerDC fetched a seat in about 12 s).

### 4.4 A Listed Tool Is Unavailable: Record N/A, Never Fake a Number (candidate)

-   **Rule**: before planning a solver, probe it: install path, license feature
    expiry, and whether it has a batch or API path (a short GUI launch probe
    from a user-session task with windowless Python, capture the window, then
    close it). When a listed tool's license is expired or no scripted or
    interactive path is usable, record **N/A** with the detected release,
    license expiry date, and probe evidence, and state what would close the gap
    (for example license renewal). Never estimate, nudge, or copy a value for it
    (for example a closed-form value) into that tool's column.
-   **Evidence**: Polar Si9000e (installed release), microstrip Z0 benchmark
    (temporary license expired 30-sep-2026 before the run; no batch command or
    COM ProgID; the launch probe showed only a 1x1 window). Tool notes:
    [polar_si9000.md](polar_si9000.md).

### 4.5 Windows Zip Archives Use Backslash Paths (candidate)

-   **Symptom**: a solved project zipped with Windows PowerShell 5.1
    `Compress-Archive` and unzipped on Linux with `unzip` gives file names with
    backslashes (`sim.aedtresults\design.results\x.sd`) and directories with no
    permissions; the project opens without results.
-   **Rule**: extract with Python `zipfile`, replacing `\\ ` with `/` in each
    entry name, into a fresh directory; or create the archive with `tar -czf`
    (`tar.exe` ships with Windows 10+). If a tree is already broken, run
    `chmod -R u+rwX <dir>` before deleting it. To create forward-slash zips use
    `scripts/07_archive/zip_tool_folder.py`.
-   **Evidence**: Ansys Q3D project (installed release), straight trace DCR
    benchmark (`unzip` warned "appears to use backslashes as path separators"; a
    Python extraction with separator replacement produced 83 entries and the
    project post-processed normally).

--------------------------------------------------------------------------------

## 5. Tool Inventory Detection (Read-Only)

Detect what is installed before planning a run. Never assume a solver, version,
or license is present, and never copy another person's paths or license strings.

### 5.1 Linux

```bash
# Executables on PATH (names vary by version; absence here is not proof).
for exe in ansysedt siwave ads hpeesofsim cst_design_environment; do
  command -v "$exe" && echo "found: $exe"
done

# Vendor environment variables (Ansys sets ANSYSEM_ROOT<ver>, ADS uses HPEESOF_DIR).
env | sort | awk -F= '/^(ANSYSEM_ROOT|AWP_ROOT|HPEESOF_DIR|CDS_|SIGRITY|CST_)/{print $1"="$2}'

# Common install roots (read-only listing).
ls -d /opt/*ansys* /opt/AnsysEM* /usr/ansys_inc /opt/cadence* /opt/keysight* /opt/CST* 2>/dev/null

# License variables: report whether they are set, not their values.
for v in ANSYSLMD_LICENSE_FILE CDS_LIC_FILE LM_LICENSE_FILE AGILEESOFD_LICENSE_FILE; do
  [ -n "${!v}" ] && echo "$v is set"
done
```

### 5.2 Windows (PowerShell)

```powershell
$ProgressPreference = 'SilentlyContinue'
$keys = 'HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*',
        'HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*'
Get-ItemProperty $keys -ErrorAction SilentlyContinue |
  Where-Object { $_.DisplayName -match 'Ansys|Cadence|Sigrity|Keysight|Advanced Design System|CST|Polar' } |
  Select-Object DisplayName, DisplayVersion, InstallLocation | Sort-Object DisplayName

Get-ChildItem Env: | Where-Object { $_.Name -match '^(ANSYSEM_ROOT|AWP_ROOT|HPEESOF_DIR|CDS_|SIGRITY)' } |
  Select-Object Name, Value

# Cmdlets only, so this also works under ConstrainedLanguage mode over SSH.
$machineEnv = Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Environment'
$userEnv = Get-ItemProperty 'HKCU:\Environment'
foreach ($v in 'ANSYSLMD_LICENSE_FILE','CDS_LIC_FILE','LM_LICENSE_FILE','AGILEESOFD_LICENSE_FILE') {
  if ($machineEnv.$v -or $userEnv.$v) { "$v is set" }
}
```

A registry change to the user environment is visible only to processes started
after the change; an SSH session opened earlier keeps the old values.

### 5.3 Interpreting the Results

-   **Version matters.** Scripting APIs change between releases; record the
    exact version and load the matching vendor skill notes.
-   **Installed is not licensed.** See Section 4.1.
-   **Platform.** Note which tools exist only on Windows on this site; those
    runs need a Windows execution host (Section 3).
