# Keysight ADS Netlist, Dataset & Channel Simulation (`ads_netlist_dataset_and_channel_sim.md`)

This reference covers deep automation details for **Keysight Advanced Design
System (ADS)** across netlist simulation (`hpeesofsim`), Momentum 2.5D EM batch
simulation (`MomEngine`), dataset parsing (`keysight.edatoolbox.dataset`),
high-speed channel simulation, and the native FastMCP server (`ads-mcp`).

> [!NOTE] **Vendor Boundary**: CST Studio Suite (Dassault Systèmes) is a
> separate tool and is **not** bundled in this package.

--------------------------------------------------------------------------------

## 1. Circuit Netlist Simulation (`hpeesofsim`)

Keysight ADS provides the high-performance `hpeesofsim` circuit engine,
scriptable headlessly via Python using `keysight.edatoolbox.ads`.

### 1.1 Python Execution Environment

Always execute scripts using the bundled Python interpreter:

```bash
export HPEESOF_DIR="<ads-install-dir>"
export PATH="$HPEESOF_DIR/bin:$PATH"
export ADS_LICENSE_FILE="<port>@license-server-host"

$HPEESOF_DIR/tools/python/bin/python3 run_simulation.py
```

### 1.2 Programmatic Netlist Construction

```python
from keysight.edatoolbox import ads, dataset

# Define canonical netlist
netlist = """Options ResourceUsage=yes UseNutmegFormat=no EnableOptim=no TopDesignName="DiffStripline"
w_trace=0.09 mm
s_pair=0.18 mm
t_cu=0.017 mm
b_sub=0.300 mm
l_trace=10.0 mm
er_sub=4.3
tand_sub=0.0
sigma_cu=5.8e7

model SSub1 SSUB Er=er_sub B=b_sub T=t_cu Cond=sigma_cu TanD=tand_sub Mur=1 Rough=0 mm
SCLIN:CL1 n1 n2 n3 n4 Subst="SSub1" W=w_trace S=s_pair L=l_trace
Port:Term1 n1 0 Num=1 Z=50 Ohm Noise=yes
Port:Term2 n4 0 Num=2 Z=50 Ohm Noise=yes
Port:Term3 n2 0 Num=3 Z=50 Ohm Noise=yes
Port:Term4 n3 0 Num=4 Z=50 Ohm Noise=yes

SweepPlan:SP1_stim Start=0.1 GHz Stop=10 GHz Step=0.1 GHz
S_Param:SP1 CalcS=yes CalcY=no CalcZ=no SweepVar="freq" SweepPlan="SP1_stim" OutputPlan="SP1_Output"
OutputPlan:SP1_Output Type="Output" UseNodeNestLevel=yes NodeNestLevel=2 UseEquationNestLevel=yes EquationNestLevel=2
"""

sim = ads.CircuitSimulator()
sim.output_dataset = "DiffStripline_out"
sim.run_netlist(netlist, output_dir="/tmp/ads_run")
```

--------------------------------------------------------------------------------

## 2. Dataset Engine (`ads.dataset`) & DataFrame Processing

ADS stores simulation results in high-speed binary `.ds` files.

### 2.1 Reading DataFrames

In ADS, parse `.ds` files into Pandas DataFrames using `to_dataframe()`:

```python
import os
from keysight.edatoolbox import dataset

ds_file = "/tmp/ads_run/DiffStripline_out.ds"
ds = dataset.Dataset(ds_file)

# Extract S-parameter variable block
df = ds.to_dataframe("SP1.SP")

# Frequency index handling (handles scalar or single-element list index)
idx0 = df.index[0]
freq_hz = float(idx0[0]) if isinstance(idx0, (list, tuple)) else float(idx0)

# S-parameter extraction
s11 = complex(df["S[1,1]"].iloc[0])
s21 = complex(df["S[2,1]"].iloc[0])
```

### 2.2 S-Parameter CSV Export Hygiene

When exporting S-parameter tables to CSV, always quote matrix names (e.g.
`"S[1,1]"`) so commas in the indices do not corrupt column parsing:

```python
lines = ['"name",freq_Hz,real,imag']
for a in range(1, 5):
  for b in range(1, 5):
    val = complex(df[f"S[{a},{b}]"].iloc[0])
    lines.append(f'"S[{a},{b}]",{freq_hz!r},{val.real!r},{val.imag!r}')
```

### 2.3 S-Parameter Dataset Dump (`CircuitSimulator` + `to_dataframe`)

Template: `scripts/04_solve/ads_run_netlist_sparam_dump.py`:

-   Run with the ADS bundled Python (`<HPEESOF_DIR>/tools/python/python.exe`)
    and `CircuitSimulator().run_netlist(netlist, output_dir=...)` with
    `output_dataset` set; then `dataset.Dataset(ds).to_dataframe("SP1.SP")`.
-   Write CSV column names without commas (`S11_re`, `S11_im`, `S11_mag`,
    `S11_dB`, ..., `max_offdiag_mag`) and values with `repr()` so no digits are
    lost.
-   Netlist variables may be expressions: `e_line=360*f0_line*td_line` evaluated
    correctly for a `TLIN` electrical length.
-   A `TLIN:` instance takes exactly 2 terminals; a 4-terminal call fails with
    "Incorrect number of terminals ... Needs 2, but 4 used".
-   The `hpeesofsim` dataset is deterministic: rerunning the same circuit and
    sweep wrote a byte-identical `.ds`.

### 2.4 Review Workspace, Data Display & GUI Capture

-   Build a review workspace from the same variables with `keysight.ads.de`
    (`scripts/02_geometry/ads_review_workspace_and_dds.py`): set VAR block
    variables through the repeated parameter
    `Variable Value = [[name, value], ...]`. Render a Data Display with
    `keysight.ads.dds` and `print_pages_by_name(pdf, [page], fit_to_page=True)`.
-   A workspace that an ADS GUI has opened cannot be rebuilt ("Workspace
    directory already exists"), even after `de.close_workspace()`: the GUI
    process and its `hpeesofemx` child keep a handle on the folder. Close the
    GUI or use a new folder name.
-   `hpeesofdds.exe <file.dds>` opens a standalone Data Display window for owner
    review.
-   Start `ads.exe` from an interactive desktop scheduled task
    (`schtasks /IT /RU <DOMAIN>\<USER>` **without** `/RL HIGHEST`, matching
    `Medium`-integrity desktop shortcuts so workspace files keep normal user
    ACLs) with `cwd` = the user profile (`agsl.dll` scans `cwd`), using
    `scripts/01_launch_session/ads_windows_gui_launcher.py`; the session json
    under `~/hpeesof/de/sessions/*.json` appears in about 20 s. Always filter
    existing `~/hpeesof/de/sessions/*.json` files by probing TCP
    `127.0.0.1:<rpyc_port>` (and prune dead `.json` / `.key` files left by
    closed or crashed sessions) before attaching to a running `hpeesofde.exe`
    instance over RPyC (`keysight.ads._de.remoting._mcp_worker._Session`) from
    the ADS console `python.exe` (an SSH session is fine). Note that `ads.exe`
    on Windows is a launcher stub that spawns `hpeesofde.exe` and exits
    immediately (`returncode = 0`), and when a license expiration warning is
    active, `hpeesofde.exe` blocks on a modal **`Keysight License Warning`**
    top-level Qt6 window (`class = "Qt6*QWindowIcon"`, zero Win32 `Button` child
    controls) before executing `ADS_STARTUP_FILE`; dismiss it via
    `PostMessageW(hwnd, WM_CLOSE, 0, 0)`. Grab the schematic with
    `qwidget.grab().save()`, which works while the desktop is locked
    (`scripts/06_capture/ads_rpyc_schematic_grab.py`). Under `pythonw.exe` the
    `_mcp_worker` import fails (`SetStdHandle` "int too long to convert", then
    `os.fdopen(_protocol_fd)` "The handle is invalid").
-   **`agsl.dll` Startup Crash After Closing ADS (`mode=0o700` `.pytest_cache`
    in `%USERPROFILE%`)**: `EEsof_License_Tools\bin\agsl.dll` calls
    `std::filesystem::directory_iterator` without `skip_permission_denied` on
    both `cwd` and `%USERPROFILE%` ONLY during ADS process startup. If an
    elevated SSH session (`Session 0`, `Owner=BUILTIN\Administrators`) runs
    Python 3.13+ `pytest` without `-p no:cacheprovider` while ADS is already
    open, `%USERPROFILE%\.pytest_cache` is created with `mode=0o700`
    (`Protected=True`, `Owner=BUILTIN\Administrators`, zero user ACL). ADS
    continues working until the user closes it, after which every subsequent
    launch aborts silently (`0xE06D7363` $\to$ `0xC0000409`,
    `directory_entry::refresh: Access is denied`) before opening any window.
    Preflight `%USERPROFILE%` and `cwd` with
    `ads_windows_gui_launcher.py --check-only`, remove
    `%USERPROFILE%\.pytest_cache`, and enforce
    `PYTEST_ADDOPTS=-p no:cacheprovider` in `Lib\site-packages\sitecustomize.py`
    (mandatory because Windows `sshd.exe` caches its environment block across
    connections until service restart) alongside `HKCU`/`HKLM` environment
    variables.

### 2.5 Scripted Workspace Archive (.7zads) with Results

Verified on Keysight ADS
(`scripts/07_archive/ads_archive_workspace_with_results.py`):

-   **Archive Workspace has a scripted backend.** The GUI wizard is the AEL
    callback `de_archive_workspace_ui` (UI only; there is no headless AEL
    archive function). The Python backend is
    `keysight.edatoolbox.ads.ADS().archive_workspace(input_workspace_directory,
    output_dir_filename)`, which runs
    `<HPEESOF_DIR>/bin/7z a <out.7zads> <ws_dir>` and produces the same 7z
    layout as the shipped example archives (`<name>_wrk/...`, datasets in
    `data/`).
-   **Put the results inside the workspace first:** move the `.ds` into
    `<workspace>/data/`, write the Touchstone file natively with the measurement
    function `write_snp(...)` evaluated in a Data Display created in the dataset
    folder, and copy any dataset CSV dump into `data/`. Then archive.
-   **Verify:** list the archive with `7z l`, and unarchive it with
    `keysight.ads.de.unarchive_file(archive, dest)` (two positional arguments);
    the dataset and Touchstone must round-trip byte-identical.
-   Unlike the GUI wizard, the backend does not pull in libraries outside the
    workspace; keep the workspace self-contained. Close the ADS GUI on that
    workspace before moving files (it keeps file handles open).
-   Script: `scripts/07_archive/ads_archive_workspace_with_results.py` (indexed
    in the skill's Scripts table).

### 2.6 Workspace Subset Migration & `db_uu` File-Parameter Localization

Verified on Keysight ADS (`scripts/07_archive/ads_migrate_workspace_subset.py`):

-   **Extracting a `<Folder>` Package from `workspace.ads`**:
    -   Parse `<src_workspace>/workspace.ads` XML to collect only the
        `<Cell Name="lib:cell"/>` and `<Data_Display Name="..."/>` entries
        inside the target `<Folder Name="...">` subtree.
    -   Copy top-level ADS configuration files (`cds.lib`, `de_sim.cfg`,
        `hpeesofsim.cfg`, `*.prf`), write a clean `lib.defs`
        (`DEFINE <lib> <lib>` and `ASSIGN <lib> libMode shared`), copy the
        OpenAccess library metadata files (`.oalib`, `cdsinfo.tag`,
        `eesof_lib.cfg`, `schematic.prf`, `tech.db`), and copy only the matched
        cell folders, `.dds` files, `data/<cell>.ds` datasets,
        `data/<cell>_data` logs, and `data/dc_annotation/<lib>_<cell>_schematic`
        directories.
-   **Opening Schematics for Read vs. In-Place Parameter Modification
    (`db_uu`)**:
    -   Read-only inspection:
        `design = db_uu.open_design("lib:cell:schematic")`.
    -   Write/append modification: `design = db_uu.open_design(("lib", "cell",
        "schematic"), db_uu.DesignMode.APPEND)` (note that `de.db.AccessMode`
        does **not** exist in `keysight.ads.de`; always use
        `db_uu.DesignMode.APPEND` or `db_uu.DesignMode.READ_ONLY`).
    -   Check instance activation state via `inst.is_deactivated`,
        `inst.is_shorted`, and `inst.is_deactivated_and_shorted`, and component
        type via `inst.component_name` (lowercase `c`, e.g.
        `"ads_datacmps:SnP"`).
-   **Complete File-Parameter Map & Quoting Convention**:
    -   All file-bearing component parameters in `inst.parameters` store their
        string path wrapped in **outer double quotes**
        (`p.value = f'"{local_path}"'`). After updating parameters, call
        `design.save_design()` and verify with `design.generate_netlist()`.
    -   **Component Parameter Names**:
        -   `ads_datacmps:SnP` $\to$ `File` (`.sNp` Touchstone path)
        -   `ads_behavioral:IBIS_O` $\to$ `IbisFile` **and** `IbisFileBack`
            (both parameters carry the `.ibs` path and must be updated together)
        -   `ads_sources:Tx_Cphy` $\to$ `IbisFileName` (`.ibs` path)
        -   `ads_simulation:EyeDiff_Probe` & `ads_simulation:CphyEye_Probe`
            $\to$ **`EyeMask`** (**Critical Trap**: the parameter name on eye
            probes is `EyeMask`, **not** `EyeMaskFileName`)
        -   `ads_simulation:BatchSimController` $\to$ `SweepArgument` (`.csv`
            sweep table inside `data/`)
        -   `ads_simulation:SPOutput` $\to$ `FileName` (post-processing output
            Touchstone written relative to `data/`; do not treat as a missing
            input file unless also read back by an active `SnP` block)

--------------------------------------------------------------------------------

## 3. High-Speed Channel Simulator & Touchstone SnP Blocks

### 3.1 S-Parameter Cascading & Passivity / Causality Checks

-   **Passivity Criterion**: An $N$-port Touchstone block is passive at
    frequency $f$ if and only if its **maximum singular value satisfies
    $\sigma_{\max}(S(f)) \le 1$** (equivalently, the dissipation matrix $I - S^H
    S$ is positive semi-definite).
-   **ADS `SnP` Component Configuration**:
    -   Always verify that Touchstone data spans **DC (0 Hz) up to 3x–5x the
        Nyquist frequency**.
    -   Enable **`Enforce Passivity`** and **`Enforce Causality`** on the ADS
        `SnP` component.

### 3.2 Transient Convolution & TDR Spatial Resolution

-   Set the Transient solver's **`Max Time Step` $\le t_r / 20$** (e.g., for a
    20 ps step rise time, `Max Time Step` $\le 1\,\text{ps}$) to prevent
    numerical smearing of narrow impedance discontinuities.

### 3.3 Statistical vs. Bit-by-Bit Mode Selection

-   **Statistical Mode**: Assumes the channel and equalizers are linear and
    time-invariant (LTI). Calls only `AMI_Init` to compute the pulse response
    probability density function (PDF). Extrapolates to $10^{-12} \sim 10^{-15}$
    BER in seconds for CTLE and fixed-tap FFE sweeps.
-   **Bit-by-Bit Mode**: Calls `AMI_GetWave` iteratively. **Mandatory whenever
    the channel includes non-linear decision feedback equalizers (DFE), dynamic
    clock-data recovery (CDR) tracking loops, or adaptive tap adaptation.**

--------------------------------------------------------------------------------

## 4. Native ADS FastMCP Server (`ads-mcp`)

Keysight ADS ships a native FastMCP server executable at
`$HPEESOF_DIR/bin/ads-mcp`.

### 4.1 Server Configuration (`mcp_config.json`)

```json
{
  "mcpServers": {
    "ads-mcp": {
      "command": "<HPEESOF_DIR>/bin/ads-mcp",
      "args": [],
      "env": {
        "HPEESOF_DIR": "<HPEESOF_DIR>",
        "ADS_LICENSE_FILE": "<port>@license-server-host"
      }
    }
  }
}
```

### 4.2 Exposed Capabilities

-   `list_sessions`: Enumerates open interactive ADS Design Environment (de)
    sessions.
-   `execute_script`: Injects and executes `keysight.ads.de` Python commands in
    the active workspace.
-   `search_docs`: Semantic search across official Keysight ADS user guides and
    API documentation.

--------------------------------------------------------------------------------

## 5. Verified Keysight ADS Circuit & Momentum 2.5D EM API Reference

Items 5.1-5.2 and 5.3.4 verified on Keysight ADS (`hpeesofsim` /
`MomEngine_64`); see ledger keys `ADS_*` / `MOM_*`. Items marked `UNVERIFIED`
come from staged helpers only.

### 5.1 Headless Python Bootstrap & `keysight.ads.de.db_uu` Layout Gotchas

1.  **Mandatory Headless Import Order**:
    -   `os.environ["HPEESOF_DIR"]` must be set **before** importing
        `keysight.ads.de`.
    -   In headless Python automation without an active GUI event loop, stub
        `PySide6.QtWidgets.QWidget` and import `keysight.ads.dds` **before**
        `keysight.ads.dataset` and `keysight.ads.de` (see
        `scripts/01_launch_session/ads_session_and_workspace.py`).
2.  **`db_uu` Layer, Pin, and BBox Signatures** (`CORRECTED` vs legacy guesses):
    -   `design.create_layer_id("cond")` takes a layer name `str` (not
        `(int, int)`). For numeric `(layer, purpose)`, construct
        `db_uu.LayerId(1, 0)`.
    -   `design.add_pin(term, dot_shape, angle=0.0)` takes a `Term` object
        returned by `term = design.add_term(net, "P1")`, **not** a `Net` object
        returned by `design.find_or_add_net("P1")`.
    -   Bounding box is the property `design.bbox` (not `get_bounding_box()`).

### 5.2 Circuit (`hpeesofsim`) Substrate, Roughness & Component Gotchas

1.  **Dielectric Loss Model Numbering (`MSUB`/`SSUB` vs `MLSUBSTRATEN`)**:
    -   In `MSUB:<Name>` and `SSUB:<Name>`, `DielectricLossModel=1` is
        frequency-independent (constant $\tan\delta$) and
        `DielectricLossModel=2` is Svensson/Djordjevic causal dispersion
        (`FreqForEpsrTanD=1.0 GHz LowFreqForTanD=1.0 kHz` and
        `HighFreqForTanD=1.0 THz` on `MSUB` or `HighFreqForTanD=159.15494 GHz`
        on `SSUB`).
    -   By contrast, in multilayer `model <Name> Substrate N=<N>`
        (`MLSUBSTRATEN`), `LossModel=0` is frequency-independent and
        `LossModel=1` is Svensson/Djordjevic.
2.  **Multilayer `MLSUBSTRATEN` Surface Roughness & the `Huray_Aflat` Unit
    Trap** (`CORRECTED`):
    -   `model <Name> Substrate N=3`
        (`LayerType[1]="ground" LayerType[2]="signal" LayerType[3]="ground"`)
        supports `RoughnessModel=1` (Hammerstad), `2` (Hemispherical), and `3`
        (Huray), with `Rough`, `Rough[1..3]`, `Huray_RatioOfA`, `Huray_r`,
        `Huray_Aflat`, and `Huray_N`
        (`scripts/03_setup/ads_substrates_and_ltd_stackup.py`).
    -   **Critical Unit Trap**: Writing `Huray_Aflat=15.16631 um*um` fails in
        `hpeesofsim` with `Undefined variable 'um'` because the parser treats
        the second `um` after `*` as an identifier. Always pass `Huray_Aflat` in
        SI $\text{m}^2$ (`Huray_Aflat=15.16631e-12`) or include a numeric prefix
        (`Huray_Aflat=15.16631 um * 1 um`).
3.  **`PC_Line` (`ML1CTL_C` / `ML2CTL_C`) Terminal Count & 4-Port Pin Ordering**
    (`CORRECTED`):
    -   Unlike `SnP:MSP1 p1 ... pN 0` (which takes $N+1$ nodes including a
        trailing `0` reference node), common-ground `PC_Line` (`ML1CTL_C` with
        `N=1` and `ML2CTL_C` with `N=2`) takes **exact $2N$ terminal nodes with
        NO trailing `0` reference node** (`PC_Line:TL1 n1 n2 N=1 ...`,
        `PC_Line:CL1 c1 c2 c3 c4 N=2 ...`). Adding a trailing `0` fails with
        `Incorrect number of terminals specified for 'PC_Line'`.
    -   **Counter-Clockwise 4-Port Pin Ordering (`PC_Line N=2`, `MCLIN`,
        `SCLIN`)**: Terminal 1 (`c1`) = Line 1 Left, Terminal 2 (`c2`) = Line 2
        Left, Terminal 3 (`c3`) = Line 2 Right, Terminal 4 (`c4`) = Line 1
        Right. Therefore **Pin 1 $\leftrightarrow$ Pin 4 is Line 1 THRU** and
        **Pin 2 $\leftrightarrow$ Pin 3 is Line 2 THRU**
        (`scripts/03_setup/ads_ports_and_calibration.py`).
4.  **Transient Voltage Sources (`VtPulse`, `VtSine`) & `aele fs()` Blocks**
    (`CORRECTED`):
    -   `VtPulse:` and `VtSine:` are schematic symbol names, **not** valid
        `hpeesofsim` primitives (`Unknown model or subcircuit`). They must
        netlist as `V_Source:V1 plus minus Type="VtPulse" V_Tran=pulse(time,
        Low, High, Delay, Rise, Fall, Width, Period)` and `V_Source:V2 plus
        minus Type="VtSine" V_Tran=damped_sin(time, Offset, Amplitude, Freq,
        Delay, Damping, Phase)`.
    -   In `pulse()`, `Width` is the **100% flat-top duration**, so for a 50%
        FWHM pulse width $\tau_{50}$, pass $\text{Width} = \tau_{50} -
        \frac{1}{2}(t_r + t_f)$.
    -   In-netlist
        `aele <var>=fs(v_node, f_min, f_max, n_freqs, 1, 0, t_start, t_stop);`
        (where the 5th argument is the literal `1` and the 6th is `0` for a
        rectangular window) requires `OutputPlan` with
        `UseSavedEquationNestLevel=yes SavedEquationNestLevel=2`. In the
        resulting `.ds` file, transient time waveforms live in block
        `"Tran1.TRAN"` (uppercase `.TRAN`) and each `aele` statement lives in
        its own block `"aele_<k>.Tran1"` ($k = 0, 1, \dots$).

### 5.3 Momentum 2.5D EM (`MomEngine`) Batch Architecture & Gotchas

1.  **Batch File Set & Execution**
    (`scripts/04_solve/ads_circuit_and_momentum_solvers.py`):
    -   Write `proj.{cfg,opt,prt,pin,ltd,sub,sti,geo,msk,map}` in `<sim_dir>`.
    -   Run `$HPEESOF_DIR/bin/MomEngine.exe -O -3D proj proj`, which generates
        `proj.afs` (adaptive rational fit CITIfile), `proj.cti`, `proj.stm`
        (mesh cell counts), and `proj.sta` (matrix unknown counts).
2.  **Conductor Thickness, Dielectric Dispersion & Vias in `proj.ltd` and
    `proj.opt`**:
    -   **3D Thick Conductor**: In `proj.ltd`, use
        `MASK 1 THICKNESS=3.5e-05 EXPAND=1 ... MATERIAL=Cu` (`EXPAND=1` upward,
        `EXPAND=2` downward); in `proj.opt`, set `THREE_D_CUR 1;` (`SOLVER_TYPE
        0; MESH_REDUCTION 1; CELLS_PER_WAVELENGTH 20; EDGEMESH_ENABLE 1;
        MESH_SEED 0; THREE_D_CUR 1;`). For stripline with total ground spacing
        $B$ and upward intrusion $T$, layer heights $H_1 = (B - T)/2$ below,
        $H_2 = (B + T)/2$ above (the strip intrudes $T$ upward) —
        `UNVERIFIED (not run in the L2 campaign)`.
    -   **Zero-Thickness Sheet Conductor**: In `proj.ltd`, omit `THICKNESS` and
        `EXPAND` on `MASK 1`; in `proj.opt`, set `THREE_D_CUR 0;`.
    -   **PEC vs Copper**: Use `MATERIAL PEC CONDUCTIVITY=infinite` (or
        `PERFECT_CONDUCTOR`) for lossless PEC, or
        `MATERIAL Cu CONDUCTIVITY=5.8e7` for finite conductivity.
    -   **Constant vs Svensson/Djordjevic Dielectric Loss**: Use
        `MATERIAL SubMat PERMITTIVITY=4.3 LOSSTANGENT=0.02` in `proj.ltd` (plain
        complex permittivity $\varepsilon_r(1 - j\tan\delta)$ in `proj.sub`) for
        frequency-independent $\tan\delta$, or `MATERIAL SubMat PERMITTIVITY=4.3
        LOSSTANGENT=0.02 LORENTZIAN=1000000000 1000 1000000000000` in `proj.ltd`
        (with high-frequency permittivity in `proj.sub`) for Svensson/Djordjevic
        causal dispersion.
    -   **Drill Vias**: Declare `MATERIAL ViaMat CONDUCTIVITY=5.8e7 ...` and
        inside the dielectric `LAYER` block add `MASK <via_mask> EXPAND=0
        PRECEDENCE=0 COLOR="ff0000" MATERIAL=ViaMat OPERATION=DRILL`, with
        polygonal/octagonal via coordinates on `MASK <via_mask>` in `proj.geo`.
3.  **Port Calibration (`TML` vs Internal vs Two-Plane PDN Ports)**:
    -   **Calibrated `TML` Port**: Set `<type>1</type>` in `proj.prt` with the
        pin placed at the trace edge in `proj.pin` (`MomEngine` attaches a 1D
        calibration feedline and de-embeds).
    -   **Internal Port Referenced to Covered `BOUNDARY` Ground**: Set
        `<type>2</type>` in `proj.prt` with
        `<impedance><real>0.1</real><imag>0</imag></impedance>` and
        `<calibration_group>0</calibration_group>`.
    -   **Explicit Plus/Minus Two-Plane Internal Port**: Between two finite
        plane polygons (`PWR` on `MASK 1` and `GND` on `MASK 2`), place pin `k`
        on `MASK 1` at $(x, y)$ and pin `k+N` on `MASK 2` at $(x, y)$ in
        `proj.pin`, set `<plus_pin>k</plus_pin><minus_pin>k+N</minus_pin>` in
        `proj.prt`, and use an open `AIR` bottom (verified, `m5_pdn_minus_pin`).
4.  **AFS `SAMPLING ALL` Runtime Trap & Mesh/Matrix Read-Back** (`CORRECTED`):
    -   In `proj.sti` (`START <f1> STOP <f2> STEP <df>, AFS S_50 MAXSAMPLES 50
        SAMPLING ALL NORMAL;`), the keyword `SAMPLING ALL` forces `MomEngine` to
        solve **every discrete `STEP <df>` frequency** before fitting the
        rational model. Setting a fine `STEP 0.05` over
        $0.05\text{--}20\,\text{GHz}$ forces 400 full MoM matrix solves. Use a
        coarse seed `STEP` (e.g., `STEP 4.0` for $0.05\text{--}20\,\text{GHz}$
        or `STEP 0.015` for $0\text{--}0.0901\,\text{GHz}$) in `proj.sti` so
        `MomEngine` converges in $\sim 10\text{--}15\,\text{s}$
        ($170\text{--}912$ AFS points), then interpolate `proj.afs` onto the
        dense target frequency grid with `CubicSpline`
        (`scripts/05_export/ads_dataset_and_citifile_postproc.py`).
    -   Read mesh cell counts from `proj.stm` (`Rectangular cells`,
        `Triangular cells`, `Non-rectangular quadrilateral cells`, `Via cells`)
        and matrix unknowns from `proj.sta` (`Matrix size`,
        `Reduced matrix size`).

--------------------------------------------------------------------------------

## 6. Coupled Stripline (`SSUB` + `SCLIN`) API & Port-Pairing Rules

Calling rules for `SSUB` + `SCLIN` 4-port coupled transmission-line netlists in
Keysight ADS.

### 6.1 Settings to State in Every Study Plan

-   ADS version and whether the flow uses the Python automation API or the
    schematic GUI.
-   **Parametric geometry variables**: declare all geometry and substrate
    dimensions as top-level netlist / `VAR` variables (`w_trace`, `s_pair`,
    `t_cu`, `h_below`, `h_above`, `b_sub = h_below + t_cu + h_above`, `l_trace`,
    `er_sub`, `tand_sub`, `sigma_cu`) and pass the names
    (`W=w_trace S=s_pair L=l_trace`, `B=b_sub T=t_cu`) to `SCLIN` / `MLIN` /
    `SSUB`, never literal numbers on component lines (em-tool-router
    `references/tool_code_library.md` Section 4).
-   Sweep range and frequency annotation: for 2D transmission-line models
    (`MLIN`, `SCLIN`, CILD) sweep `0.01 GHz - 10 GHz` and state the evaluation
    frequency (for example `@ 1 GHz`) on every reported impedance; for passive
    channels sweep `DC - 20 GHz` (`DC - 40 GHz` for high-speed links).
-   Touchstone files used, their port ordering, and the physical checks they
    passed.
-   For Channel Simulator: data rate, bit sequence or statistical mode, AMI
    model versions and their settings, and the eye measurement definition.

### 6.2 General Rules

-   S-parameters that fail passivity or causality produce eye results that look
    plausible but are wrong. Check before simulating (Section 3.1), and if the
    data is enforced or fitted, record the method.
-   A missing DC point or coarse low-frequency data breaks time-domain
    convolution; extend the sweep or add a DC point at the source.
-   Port ordering between the extraction tool and the ADS S-parameter block must
    match; odd/even vs sequential differential ordering is a common mismatch.
-   AMI models are compiled per operating system; a Windows-only model needs a
    Windows run.

### 6.3 4-Port `S[i,j]` CSV Comma Parsing and Port Pairing

-   **Symptom**: a CSV with an unquoted `name` column
    (`S[1,1],1000000000.0,...`) makes `csv.reader` split `S[1,1]` into `"S[1"`
    and `"1]"` (`KeyError: 'S[1,1]'` or shifted columns). Separately, mixing up
    the near-end pair and the through ports of a 4-port coupled line shifts the
    extracted mixed-mode differential impedance $Z_{\text{diff}}$.
-   **Root cause**: ADS dataset S-parameter names carry a literal comma inside
    the brackets. With the port map of
    `scripts/02_geometry/ads_stripline_diff_sclin.py`, the near-end differential
    pair is `(Port 1, Port 3)` and the far-end pair is `(Port 2, Port 4)`:
    `Sdd11 = S11 - S13`, `Sdd21 = S12 - S14`.
-   **Rule**: quote `"S[i,j]"` when writing CSVs (Section 2.2) or use comma-free
    column names (Section 2.3); otherwise parse the rows with a regex such as
    `(S\[\d+,\d+\]),([-+0-9.eE]+),([-+0-9.eE]+),([-+0-9.eE]+)`. Verify the port
    pairing from the exported magnitudes (`|S_through| > 0.9`,
    `|S_NEXT| >> |S_FEXT|` in homogeneous stripline) before computing `Sdd11`
    and `Sdd21`.

### 6.4 Script & API Entry Points (`SSUB` + `SCLIN`)

Calling Language / Module                                  | Method / Workflow Entry Point                                                                                                 | Purpose
:--------------------------------------------------------- | :---------------------------------------------------------------------------------------------------------------------------- | :------
Python (`scripts/02_geometry/ads_stripline_diff_sclin.py`) | `ads.CircuitSimulator().run_netlist(netlist, output_dir=...)` (`model SSub1 SSUB ...`, `SCLIN:CL1 n1 n2 n3 n4 Subst="SSub1"`) | Builds and runs a 4-port coupled stripline netlist using `SSUB` (`Er`, `B`, `T`, `Cond`, `TanD`) and `SCLIN` (`W`, `S`, `L`).
Python (`scripts/02_geometry/ads_stripline_diff_sclin.py`) | `dataset.Dataset(ds_path).to_dataframe("SP1.SP")`                                                                             | Reads 4-port complex S-parameters from the `.ds` dataset, exports `<stem>_ads_sparams.csv`, and computes $Z_{\text{diff}}, Z_{0o}, Z_{0e}$.

### 6.5 Complete Runnable `SSUB` + `SCLIN` Netlist & Mixed-Mode $Z_{\text{diff}}$ Example

Execute S-parameter, AC, DC, or transient netlists via MCP
`run_circuit_netlist`, CLI `<HPEESOF_DIR>/bin/hpeesofsim <netlist.ckt>` (without
`-r`), or `keysight.edatoolbox.ads.CircuitSimulator`:

```python
from keysight.edatoolbox import ads, dataset

# SCLIN, MCLIN, and PC_Line (ML2CTL_C N=2) order 4 nodes counter-clockwise:
# n1=Line1 Left, n2=Line2 Left, n3=Line2 Right, n4=Line1 Right (n1<->n4 and
# n2<->n3 are THRU; PC_Line takes 2*N nodes with NO trailing 0 ground node).
netlist = """Options ResourceUsage=yes UseNutmegFormat=no EnableOptim=no TopDesignName="CoupledLines"
w_trace=0.09 mm
s_pair=0.18 mm
t_cu=0.018 mm
b_sub=0.300 mm
l_trace=10.0 mm
er_sub=4.3

model SSub1 SSUB Er=er_sub B=b_sub T=t_cu Cond=5.8e7 TanD=0.0 Mur=1 Rough=0 mm
SCLIN:CL1 n1 n2 n3 n4 Subst="SSub1" W=w_trace S=s_pair L=l_trace
Port:Term1 n1 0 Num=1 Z=50 Ohm Noise=yes
Port:Term2 n4 0 Num=2 Z=50 Ohm Noise=yes
Port:Term3 n2 0 Num=3 Z=50 Ohm Noise=yes
Port:Term4 n3 0 Num=4 Z=50 Ohm Noise=yes

SweepPlan:SP1_stim Start=0.1 GHz Stop=10 GHz Step=0.1 GHz
S_Param:SP1 CalcS=yes CalcY=no CalcZ=no SweepVar="freq" SweepPlan="SP1_stim"
"""

sim = ads.CircuitSimulator()
sim.output_dataset = "CoupledLines_out"
sim.run_netlist(netlist, output_dir="/tmp/ads_run")

ds = dataset.Dataset("/tmp/ads_run/CoupledLines_out.ds")
df = ds.to_dataframe("SP1.SP")
idx0 = df.index[0]
freq_hz = float(idx0[0]) if isinstance(idx0, (list, tuple)) else float(idx0)
s11, s21 = complex(df["S[1,1]"].iloc[0]), complex(df["S[2,1]"].iloc[0])
s13, s31, s33 = (
    complex(df["S[1,3]"].iloc[0]),
    complex(df["S[3,1]"].iloc[0]),
    complex(df["S[3,3]"].iloc[0]),
)
sdd11 = 0.5 * (s11 - s13 - s31 + s33)
zdiff_ohm = 100.0 * (1.0 + sdd11) / (1.0 - sdd11)
```

--------------------------------------------------------------------------------

## 7. Verified Script & MCP Module Reference

Verified tool-calling code, filed by lifecycle category (see
`em_tool_router/references/tool_code_library.md`).

<!-- mdformat off(keep compact table rows) -->

| File | Category | Calling Language / API | Purpose |
| :--- | :--- | :--- | :--- |
| `scripts/query_ads_api.py` (`query_ads_api.py`) + `scripts/ads_api_catalog.json.gz` (`ads_api_catalog.json.gz`) | `00_api_catalog` | Python (stdlib) | `< 0.25 s` CLI over `19,200+` Schema 1.3 ADS APIs across `13` layers and `5` solvers (`--layer`, `--solver`, `--verified`, `--search`, `--stats`, `--json`) |
| `scripts/setup_ads_mcp.py` (`setup_ads_mcp.py`) + `scripts/mcp/launch_ads_simulation_mcp.py` (`launch_ads_simulation_mcp.py`) + `scripts/mcp/server.py` (`server.py`) + `scripts/mcp/stdlib_mcp.py` (`stdlib_mcp.py`) | `01_launch_session` | `FastMCP` + Python (stdlib) | `--check`/`--register-mcp`/`--host`/`--dry-run` setup CLI (ephemeral path refusal without `--force`) and dual-transport 30-tool `ads-simulation` stdio MCP server |
| `scripts/mcp/app_registry.py` (`app_registry.py`) + `scripts/mcp/hosts.py` (`hosts.py`) + `scripts/mcp/jobs.py` (`jobs.py`) + `scripts/mcp/script_guard.py` (`script_guard.py`) + `scripts/mcp/knowledge.py` (`knowledge.py`) + `scripts/mcp/parsers.py` (`parsers.py`) + `scripts/mcp/vendor_proxy.py` (`vendor_proxy.py`) + `scripts/mcp/typed_tools.py` (`typed_tools.py`) + `scripts/mcp/typed_parsers.py` (`typed_parsers.py`) | `00..06` | Python (stdlib) | 9-app registry, Windows-primary host router (`WM_CLOSE` modal handler), `.ads_mcp_token` job queue, 64 KB `script_guard`, 3-server vendor MCP proxy, 12 typed tools, and `.ds`/`.afs`/`.sNp` parsers |
| `scripts/01_launch_session/ads_session_and_workspace.py` (`ads_session_and_workspace.py`) | `01_launch_session` | Python (`keysight.ads.de`, `keysight.ads.dds`, `keysight.edatoolbox`) | Headless `HPEESOF_DIR` bootstrap, `PySide6.QtWidgets.QWidget` stub + mandatory `dds` -> `dataset` -> `de` import order, workspace creation, and `.7zads` round-trip archiving |
| `scripts/01_launch_session/ads_windows_gui_launcher.py` (`ads_windows_gui_launcher.py`) | `01_launch_session` + `06_capture` | Python (`ads.exe`, `hpeesofde.exe`, `ctypes.windll.user32`) | Preflights `%USERPROFILE%`/`cwd` for `agsl.dll` `0o700` Access-Denied traps, prunes dead `~/hpeesof/de/sessions/*.json`, launches `ads.exe` (`Medium` integrity), dismisses `Keysight License Warning` (`WM_CLOSE`), and captures `PrintWindow` PNGs |
| `scripts/02_geometry/ads_stripline_diff_sclin.py` (`ads_stripline_diff_sclin.py`) | `02_geometry` + `04_solve` + `05_export` | Python (`CircuitSimulator`, `SSUB`, `SCLIN`) | Builds and solves an `SSUB` + `SCLIN` 4-port coupled stripline netlist with CCW node order, dumps `.ds` S-parameters to CSV, and writes `.as_drawn.json` |
| `scripts/02_geometry/ads_layout_and_proja_geometry.py` (`ads_layout_and_proja_geometry.py`) | `02_geometry` | Python (`keysight.ads.de.db_uu`, `hpeesofsim`, `MomEngine`) | Parametric layout cell creation (`create_layer_id(str)`, `add_term` -> `add_pin`, `design.bbox`), microstrip bend cards (`MCORN`, `MBEND2`, `MBEND3`, `MCURVE2`), and Momentum `proj.geo` octagon via / bend helpers |
| `scripts/02_geometry/ads_review_workspace_and_dds.py` (`ads_review_workspace_and_dds.py`) | `02_geometry` + `06_capture` | Python (`keysight.ads.de`, `keysight.ads.dds`) | Builds a schematic (`Term` / `TLIN` / `R` / `GROUND` / `S_Param` / `VAR`) and renders a Data Display page with equations, plots, markers, and PDF export (`print_pages_by_name`) |
| `scripts/03_setup/ads_substrates_and_ltd_stackup.py` (`ads_substrates_and_ltd_stackup.py`) | `03_setup` | Python (`hpeesofsim`, `proj.ltd` / `proj.sub`) | Builders for `MSUB`, `SSUB`, `MLSUBSTRATEN` (`RoughnessModel=1/2/3` Hammerstad/Hemispherical/Huray with SI $\text{m}^2$ `Huray_Aflat`), and Momentum `proj.ltd` (`THICKNESS`/`EXPAND`, `LORENTZIAN`, `CONDUCTIVITY=infinite`, `OPERATION=DRILL`) |
| `scripts/03_setup/ads_ports_and_calibration.py` (`ads_ports_and_calibration.py`) | `03_setup` | Python (`hpeesofsim`, `proj.pin` / `proj.prt`) | Circuit `Port` cards, multi-port `SnP` cards ($N+1$ nodes, `Type="Touchstone" InterpMode="Linear"`), `PC_Line` `2*N` CCW node ordering, and Momentum `proj.pin` + `proj.prt` XML builders (`<type>1</type>` TML, `<type>2</type>` internal, `<plus_pin>`/`<minus_pin>` PDN) |
| `scripts/04_solve/ads_circuit_and_momentum_solvers.py` (`ads_circuit_and_momentum_solvers.py`) | `04_solve` | Python (`hpeesofsim`, `adsMomWrapper` / `MomEngine`) | `V_Source` transient cards (`VtPulse`, `VtSine`), `Tran` + `OutputPlan` + `aele fs(...)` cards, `proj.opt`/`proj.sti` builders, and `MomEngine.exe -O -3D proj proj` batch solver |
| `scripts/04_solve/ads_run_netlist_sparam_dump.py` (`ads_run_netlist_sparam_dump.py`) | `04_solve` + `05_export` | Python (`CircuitSimulator().run_netlist`, `Dataset.to_dataframe`) | Runs `hpeesofsim` netlists with `output_dataset` and dumps `SP1.SP` via `to_dataframe` to comma-safe CSV with full `repr` precision |
| `scripts/05_export/ads_dataset_and_citifile_postproc.py` (`ads_dataset_and_citifile_postproc.py`) | `05_export` | Python (`keysight.edatoolbox.dataset`, `keysight.ads.dds`, `scipy.interpolate`) | Parses Momentum `proj.afs` CITIfiles, exports `CubicSpline` Touchstone `.sNp` with SVD passivity/reciprocity audit, extracts ABCD -> $(\alpha,\beta,\varepsilon_{\text{eff}},Z_c)$, and parses `proj.stm` + `proj.sta` |
| `scripts/06_capture/ads_rpyc_schematic_grab.py` (`ads_rpyc_schematic_grab.py`) | `06_capture` | Python (`_mcp_worker._Session`, `qwidget.grab`) | Filters `~/hpeesof/de/sessions/*.json` for live TCP RPyC ports, attaches from console Python, opens schematic, calls `de_view_all`, and saves `qwidget.grab()` PNG |
| `scripts/07_archive/ads_archive_workspace_with_results.py` (`ads_archive_workspace_with_results.py`) | `07_archive` | Python (`ADS().archive_workspace`, `de.unarchive_file`) | Places `.ds` datasets and `write_snp` Touchstone outputs in `data/`, archives the workspace to `.7zads`, and verifies round-trip extraction |
| `scripts/07_archive/ads_migrate_workspace_subset.py` (`ads_migrate_workspace_subset.py`) | `07_archive` | Python (`keysight.ads.de.db_uu`, `DesignMode.APPEND`) | Extracts a `<Folder>` subset from `workspace.ads`, copies `.sNp`/`.ibs`/`.msk`/`.csv` into `data/`, rebinds quoted file parameters (`EyeMask`, `IbisFile`, `IbisFileBack`), and verifies netlist generation |

<!-- mdformat on -->
