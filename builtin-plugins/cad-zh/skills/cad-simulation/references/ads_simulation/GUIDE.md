---
name: ads-simulation
description: Automates Keysight ADS circuit (hpeesofsim), Momentum 2.5D EM (MomEngine), Python/AEL, and ads-mcp. Use when running Keysight ADS netlists, Momentum solves, or parsing .ds/.afs datasets. Don't use for Ansys (use ansys-simulation), Cadence (use sigrity-simulation), CST Studio (use cst-simulation), or license audits (use em-tool-router).
metadata:
  icon: 📡
  logo: assets/logo.png
  publisher: google
---

> **Bundled CAD Plugin Note:** Standalone EM MCP server scripts (`scripts/mcp/*`, `scripts/setup_*_mcp.py`, `scripts/solver_progress.py`, `scripts/build_control_paths.py`) are omitted from this consolidated archive because the `cad` plugin runs a single unified MCP server. Use the bundled `cad` MCP tools, `scripts/query_*_api.py` (backed by shared `em_tool_router/scripts/search_core.py`), and `scripts/0*` workflow templates.

# Keysight ADS Automation Guide (`ads-simulation`)

Automates **Keysight Advanced Design System (ADS)** across **MCP
(`ads-simulation`)**, **Circuit (`hpeesofsim`)**, **Momentum 2.5D EM
(`adsMomWrapper` / `MomEngine`)**, **LineCalc**, **SPICE Model Generator
(`spice_model_generate`)**, **Channel Simulator (IBIS-AMI)**, **SIPro / PIPro /
RFPro (`keysight-xxpro-mcp`)**, **3D Interconnect (`keysight-tcd-mcp`)**, and
native **Python / AEL APIs** (`keysight.edatoolbox`, `keysight.ads.de`,
`de.db_uu`, `de.ael`, `keysight.ads.dataset`, `keysight.ads.dds`,
`keysight.ads.hsd`, `keysight.ads.emtools`, `keysight.ads.ann`).

> [!NOTE] **Vendor Boundary**: Polar Speedstack/Si9000 is a separate vendor tool
> and is **not** bundled in this package. For CST Studio Suite, use
> **`cst-simulation`**.

-   **Routing & API Catalog Index**: Call `recommend_control_path` ->
    `search_ads_api` -> `get_ads_api_detail` when `ads-simulation` MCP is
    loaded, or run `python3 scripts/query_ads_api.py`
    (`scripts/ads_api_catalog.json.gz`, or
    `python3 ../em_tool_router/scripts/query_eda_api.py --vendor ads` /
    `search_eda_api(vendor="ads")`) across `19,200+` Schema 1.4 entries spanning
    13 `--layer` codes (`ads_python_de`, `ads_dataset`, `ads_dds`, `ads_hsd`,
    `ads_emtools`, `ael`, `netlist`, `momentum`, `linecalc`, `xxpro`, `tcd`,
    `vendor_mcp`, `cli`), 5 `--solver` codes (`circuit`, `momentum`, `fem`,
    `channel_sim`, `common`), and `--verified` (`live-verified`, `doc-only`,
    `NOT verified`). See Section 7 for all Markdown guides and JSON registries.

--------------------------------------------------------------------------------

## Hard Guardrails (3 Mandatory Rules)

1.  **Guardrail 1 (Route First & Never Guess ADS Signatures)**: Call
    `recommend_control_path` + `search_ads_api` (or `python3
    scripts/query_ads_api.py --search "<keywords>" [--layer <layer>] [--solver
    <solver>] [--verified <status>] [--json]`) before authoring any `.ckt`
    netlist, `keysight.ads.*` Python script, AEL call, Momentum `proj.*` input
    deck, or `xxpro_*` MCP workflow. Every Python method, `de_*`/`db_*`/`dds_*`
    AEL function, netlist card, CLI flag, or MCP tool call MUST come verbatim
    from the **Quick Start: Keysight ADS Task & API Matrix** below or two-stage
    catalog lookup: (a) `search_ads_api(query, limit=8)` -> (b) pick `id` and
    call `get_ads_api_detail(ids)` for untruncated signatures, `card_members`,
    `family_members`, and `reference_files` (check refs if `truncated=true`). On
    zero matches or `no_confident_match=true`, run **one** broadened regex query
    and stop — never invent signatures or parameter defaults. Treat `doc-only`
    entries (such as `--objMode=RF|MW`, `-T`/`-DB`/`-FF`/`-CD`,
    `SLIN`/`CPW`/`CPWG`/`MCLIN`, and `HB`/`Env`/`LSSP`/`PNoise`/`Optim`) as
    documented syntax carrying a mandatory
    `"documented syntax, not yet live-verified"` warning.
2.  **Guardrail 2 (Live-Verified Batch Forms, Wrapper Scripts & Environment
    Invariants)**:
    -   **`hpeesofsim` Circuit Batch**: Invoke
        `<HPEESOF_DIR>/bin/hpeesofsim <netlist.ckt>` **without `-r`** so the
        structured binary `.ds` dataset is written (passing `-r` switches to raw
        pipe output and suppresses `.ds` file creation). Always pair MINT v5
        **`SweepPlan:<plan> Start=... Stop=... Step=...`** with
        **`S_Param:<sp> CalcS=yes SweepVar="freq" SweepPlan="<plan>"`**.
    -   **Momentum 2.5D EM Batch (`adsMomWrapper.bat` Only on Windows)**: Invoke
        Momentum headlessly through
        **`<HPEESOF_DIR>\bin\adsMomWrapper.bat -O -M proj proj`** (mesh) and
        **`<HPEESOF_DIR>\bin\adsMomWrapper.bat -O -3D --dsName=<name>
        --dsDir=<dir> proj proj`** (full-wave 3D current solve;
        `bin/adsMomWrapper.sh` on Linux), which configures the Tiburon/FEM DLL
        search path and runs `MomEngine.exe -O -3D proj proj` to emit
        `proj.afs`, `proj.cti`, `proj.stm`, `proj.sta`, and `<name>.ds`. **NEVER
        invoke bare `MomEngine.exe` directly on Windows** — missing runtime DLL
        paths cause immediate loader failure (`0xC0000135`).
    -   **Bundled Python (`HPEESOF_DIR` & `PYTEST_ADDOPTS`)**: Always set
        `os.environ["HPEESOF_DIR"]` to the dynamically discovered ADS install
        root (`C:\Program Files\Keysight\ADS*` or `$HPEESOF_DIR`) and
        `PYTEST_ADDOPTS="-p no:cacheprovider"` **before** importing
        `keysight.ads.de` or `keysight.ads.ael` in
        `<HPEESOF_DIR>/tools/python/python[.exe]` (preventing
        `%USERPROFILE%\.pytest_cache` `0o700` DACLs that crash `agsl.dll` on
        startup). In headless scripts without a Qt event loop, stub
        `PySide6.QtWidgets.QWidget` and import `keysight.ads.dds` ->
        `keysight.ads.dataset` -> `keysight.ads.de`.
    -   **Windows License Modal (`WM_CLOSE` Only) & `aglmutil`**: Dismiss the
        Qt6 **`Keysight License Warning`** dialog (`Qt6*QWindowIcon`, zero Win32
        `Button` children) **strictly** via `PostMessageW(hwnd, WM_CLOSE, 0, 0)`
        on that modal's `HWND` — **never** click client coordinates and
        **never** tick any checkbox. For FlexLM CLI help, pass `aglmutil.exe -h`
        (**never** `-v`, which hangs waiting for `Enter` on `stdin`).
3.  **Guardrail 3 (Coupled-Line Pin Order, Touchstone Hygiene & CSV Quoting)**:
    -   **4-Port Coupled Lines (`SCLIN`, `MCLIN`, `PC_Line` `ML2CTL_C N=2`)**:
        The 4 terminal nodes are ordered **counter-clockwise**: `n1` = Line 1
        Left, `n2` = Line 2 Left, `n3` = Line 2 Right, `n4` = Line 1 Right
        (`n1 <-> n4` is Line 1 THRU; `n2 <-> n3` is Line 2 THRU; mixed-mode
        left-end reflection $S_{dd11} = \frac{1}{2}(S_{11} - S_{13} - S_{31} +
        S_{33})$ when Port 1=`n1`, Port 2=`n4`, Port 3=`n2`, Port 4=`n3`).
        `PC_Line` takes exactly **`2*N` nodes with NO trailing `0` ground
        reference node**.
    -   **Touchstone Cascading & TDR Step**: Audit `.sNp` files
        (`touchstone_audit`) for passivity ($\sigma_{\max}(S(f)) \le 1$),
        reciprocity, **DC (`0 Hz`) inclusion**, and upper bandwidth **$\ge
        3\times\text{–}5\times f_{\text{Nyquist}}$**; enable
        **`Enforce Passivity`** and **`Enforce Causality`** on `SnP` components,
        and set Transient **`Max Time Step` $\le t_r / 20$** for TDR
        discontinuities.
    -   **Dataset S-Parameter CSV Headers**: Quote column names containing
        commas (`"S[1,1]"`, `"S[2,1]"`) or rename to `S11_re`/`S11_im` when
        exporting Pandas DataFrames to CSV so comma-delimited parsers do not
        split headers.

--------------------------------------------------------------------------------

## Quick Start: Keysight ADS Task & API Matrix

<!-- mdformat off(keep single-line Quick Start matrix rows) -->

| Task / Scenario | Solver & Layer | Primary Verified MCP / API / CLI | Reference / Script |
| :--- | :--- | :--- | :--- |
| **01. Search ADS API Catalog (`19,200+` Entries)** | 13 layers / 5 solvers (`--layer`, `--solver`, `--verified`) | MCP `recommend_control_path`, `search_ads_api`, `get_ads_api_detail`, `ads_search_docs`; CLI `python3 scripts/query_ads_api.py --search "<query>" [--layer <l>] [--solver <s>] [--verified <v>] [--json]` | [index.md](references/index.md), [ads_control_paths.json](references/ads_control_paths.json) |
| **02. Environment, License Preflight & MCP Setup** | `common` / `cli`, `mcp` | MCP `describe_environment`, `check_license` (`<redacted-license-endpoint>`, port `27001`), `list_apps`; CLI `python3 scripts/setup_ads_mcp.py --check --json`, `aglmutil.exe -h` (never `-v`) | `setup_ads_mcp.py`, [ads_apps.json](references/ads_apps.json) |
| **03. Headless Workspace & Interactive Windows GUI** | `de` / `python`, `gui` | MCP `ads_workspace_summary`, `ads_execute_python`, `launch_app`, `capture_app_window`; Python `HPEESOF_DIR` + `dds` -> `dataset` -> `de` import order, `WM_CLOSE` on `Keysight License Warning` | [ads_session_and_workspace.py](scripts/01_launch_session/ads_session_and_workspace.py), [ads_windows_gui_launcher.py](scripts/01_launch_session/ads_windows_gui_launcher.py) |
| **04. Circuit Netlist Simulation (`SP`, `AC`, `DC`, `Tran`)** | `circuit` / `netlist`, `cli` | MCP `run_circuit_netlist(netlist_path=..., dry_run=True|False)`; CLI `bin\hpeesofsim.exe <ckt>` (omit `-r`), `SweepPlan` + `S_Param`, or `CircuitSimulator().run_netlist()` | [ads_run_netlist_sparam_dump.py](scripts/04_solve/ads_run_netlist_sparam_dump.py), `hpeesofsim_and_momengine_batch_catalog.md` |
| **05. Coupled Stripline & Transmission-Line Synthesis** | `linecalc`, `circuit` / `netlist` | MCP `linecalc_compute(mode="analyze"|"synthesize", line_type="MLIN", ...)`; Netlist `SSUB` + `SCLIN` (CCW `n1 n2 n3 n4`), `MSUB` + `MLIN`, `MLSUBSTRATEN` Huray roughness | [ads_stripline_diff_sclin.py](scripts/02_geometry/ads_stripline_diff_sclin.py), [ads_substrates_and_ltd_stackup.py](scripts/03_setup/ads_substrates_and_ltd_stackup.py) |
| **06. Momentum 2.5D Planar EM Batch (`proj.*`)** | `momentum` / `cli`, `mom_proj` | MCP `run_momentum_batch(project_dir=..., mode="mesh"|"solve_3d")`; CLI `bin\adsMomWrapper.bat -O -M proj proj` & `-O -3D --dsName=proj --dsDir=. proj proj` (wrapping `MomEngine.exe -O -3D proj proj`) | [ads_circuit_and_momentum_solvers.py](scripts/04_solve/ads_circuit_and_momentum_solvers.py), [ads_ports_and_calibration.py](scripts/03_setup/ads_ports_and_calibration.py) |
| **07. Parse `.ds` / `.afs` Datasets & Audit `.sNp`** | `dataset`, `dds` / `python` | MCP `parse_dataset`, `touchstone_audit`, `parse_result`; Python `dataset.Dataset(ds_path).to_dataframe("SP1.SP")`, `CubicSpline` `.afs` -> `.sNp` export | [ads_dataset_and_citifile_postproc.py](scripts/05_export/ads_dataset_and_citifile_postproc.py), [ads_netlist_dataset_and_channel_sim.md](references/ads_netlist_dataset_and_channel_sim.md) |
| **08. Broadband SPICE Macromodel from Touchstone** | `circuit` / `netlist` | MCP `spice_model_generate(touchstone_path=..., output_subckt=...)` (`SPICE Model Generator` `smg.exe` is `GUI_ONLY_APP` in batch; use `spice_model_generate` headlessly) | `typed_tools.py`, [ads_apps.json](references/ads_apps.json) |
| **09. SIPro / PIPro / RFPro & Vendor MCP Workflows** | `xxpro`, `tcd`, `de` / `mcp` | MCP `xxpro_inspect_project`, `xxpro_configure_analysis`, `xxpro_run_analysis`, or `vendor_mcp_list_tools` + `vendor_mcp_call` (`ads-mcp`, `keysight-xxpro-mcp`, `keysight-tcd-mcp`) | `ads_and_xxpro_mcp_tools_catalog.md`, `vendor_proxy.py` |
| **10. OA Workspace Subset Migration & `.7zads` Archive** | `de`, `db_uu` / `python` | Python `db_uu.open_design(("lib", "cell", "schematic"), db_uu.DesignMode.APPEND)`, rebind quoted `File`/`IbisFile`/`IbisFileBack`/`EyeMask`, `ADS().archive_workspace()` | [ads_migrate_workspace_subset.py](scripts/07_archive/ads_migrate_workspace_subset.py), [ads_archive_workspace_with_results.py](scripts/07_archive/ads_archive_workspace_with_results.py) |

<!-- mdformat on -->

--------------------------------------------------------------------------------

## 1. Execution Environment, Python APIs & Windows Session Hygiene

ADS ships a bundled Python interpreter (`tools\python\python.exe` on Windows,
`tools/python/bin/python3` on Linux). Discover the install root dynamically
(`C:\Program Files\Keysight\ADS*` or `$HPEESOF_DIR`) rather than hardcoding
release folders:

```bash
export HPEESOF_DIR="/path/to/ADS_install"
export PATH="$HPEESOF_DIR/bin:$PATH"
export ADS_LICENSE_FILE="27001@license-server-host"
export PYTEST_ADDOPTS="-p no:cacheprovider"

"$HPEESOF_DIR/tools/python/bin/python3" script.py
```

-   **Core Python Modules**: `keysight.edatoolbox.{ads,dataset}`
    (`CircuitSimulator().run_netlist()`, `ADS().archive_workspace()`,
    `Dataset(path).to_dataframe("SP1.SP" | "Tran1.TRAN" | "aele_0.Tran1")`) and
    `keysight.ads.{de,dds,hsd,emtools,ann}` (`de.unarchive_file()`,
    `db_uu.DesignMode.APPEND`, `de.ael`, `write_snp()`,
    `print_pages_by_name()`).
-   **Windows GUI Launch, RPyC Attach & `agsl.dll` Crash Guard**
    ([ads_windows_gui_launcher.py](scripts/01_launch_session/ads_windows_gui_launcher.py)):
    -   **Prune Dead RPyC JSONs**: Inspect `~/hpeesof/de/sessions/*.json` and
        verify `127.0.0.1:<rpyc_port>` accepts TCP before attaching via
        `keysight.ads._de.remoting._mcp_worker._Session` from console
        `python.exe` (**never** `pythonw.exe`).
    -   **Medium-Integrity Launch & Modal Dismissal**: Launch
        `<HPEESOF_DIR>\bin\ads.exe` (`bin\hpeesofde.exe`) via an interactive
        desktop task (`schtasks /IT /RU <DOMAIN>\<USER>`, **no** `/RL HIGHEST`,
        `cwd = str(Path.home())`), and close **`Keysight License Warning`**
        (`Qt6*QWindowIcon`) strictly via `PostMessageW(hwnd, WM_CLOSE, 0, 0)`.
    -   **`agsl.dll` `directory_iterator` Crash (`0xE06D7363` ->
        `0xC0000409`)**: `EEsof_License_Tools\bin\agsl.dll` scans `cwd` and
        `%USERPROFILE%` without `skip_permission_denied`; an
        `Administrators`-only `0o700` `%USERPROFILE%\.pytest_cache` aborts ADS
        on relaunch. Preflight with `ads_windows_gui_launcher.py --check-only`
        and set `PYTEST_ADDOPTS=-p no:cacheprovider`.

--------------------------------------------------------------------------------

## 2. Circuit Netlist Simulation, Coupled Lines & Dataset Parsing

Execute S-parameter, AC, DC, or transient netlists via MCP
`run_circuit_netlist`, CLI `<HPEESOF_DIR>/bin/hpeesofsim <netlist.ckt>` (without
`-r`), or `keysight.edatoolbox.ads.CircuitSimulator` (full runnable 4-port
`SSUB` + `SCLIN` netlist and mixed-mode $Z_{\text{diff}}$ extraction in Section
6.5 of
[ads_netlist_dataset_and_channel_sim.md](references/ads_netlist_dataset_and_channel_sim.md)):

-   **Counter-Clockwise Coupled-Line Node Order**: `SCLIN`, `MCLIN`, and
    `PC_Line` (`ML2CTL_C N=2`) order 4 nodes CCW: `n1` = Line 1 Left, `n2` =
    Line 2 Left, `n3` = Line 2 Right, `n4` = Line 1 Right (`n1<->n4` and
    `n2<->n3` are THRU; `PC_Line` takes `2*N` nodes with **no** trailing `0`
    ground node).

## - **MINT v5 `SweepPlan` + `Dataset.to_dataframe`**: Pair `SweepPlan:SP1_stim Start=0.1 GHz Stop=10 GHz Step=0.1 GHz` with `S_Param:SP1 CalcS=yes SweepVar="freq" SweepPlan="SP1_stim"`, run `CircuitSimulator().run_netlist(netlist, output_dir=...)`, read `dataset.Dataset(ds_path).to_dataframe("SP1.SP")`, and compute $S_{dd11} = 0.5(S_{11} - S_{13} - S_{31} + S_{33})$ (`zdiff_ohm = 100 * (1 + sdd11) / (1 - sdd11)`).

## 3. Momentum 2.5D EM Batch Workflow (`adsMomWrapper` / `MomEngine`)

Run planar 2.5D Method-of-Moments EM extractions headlessly via MCP
`run_momentum_batch` or
[ads_circuit_and_momentum_solvers.py](scripts/04_solve/ads_circuit_and_momentum_solvers.py)
(details in Section 5 of
[ads_netlist_dataset_and_channel_sim.md](references/ads_netlist_dataset_and_channel_sim.md)):

1.  **Stage the 10 `proj.*` Files**
    (`proj.{cfg,opt,prt,pin,ltd,sub,sti,geo,msk,map}`):
    -   `proj.ltd` & `proj.sub`: Stackup with
        `MASK <id> THICKNESS=3.5e-05 EXPAND=1|2` (thick 3D metal) or sheet
        metal, `MATERIAL PEC CONDUCTIVITY=infinite` / `PERFECT_CONDUCTOR`,
        constant `LOSSTANGENT` or causal Svensson/Djordjevic
        `LORENTZIAN=1000000000 1000 1000000000000`, and `OPERATION=DRILL` inside
        `LAYER` blocks for vias.
    -   `proj.geo` & `proj.msk`: Polygon/octagon trace, plane, bend, and via
        geometry by mask ID.
    -   `proj.pin` & `proj.prt`: XML pin coordinates (in **meters**) and port
        definitions (`<type>1</type>` calibrated TML edge ports,
        `<type>2</type>` + `<calibration_group>0</calibration_group>` internal
        ports referenced to covered `BOUNDARY` ground, or
        `<plus_pin>k</plus_pin><minus_pin>k+N</minus_pin>` two-plane PDN ports
        with open `AIR` bottom).
    -   `proj.opt` & `proj.sti`: Solver options (`SOLVER_TYPE 0; MESH_REDUCTION
        1; CELLS_PER_WAVELENGTH 20; EDGEMESH_ENABLE 1; MESH_SEED 0; THREE_D_CUR
        1;`) and adaptive AFS sweep (`START 0.05 STOP 20.0 STEP 4.0, AFS S_50
        MAXSAMPLES 50 SAMPLING ALL NORMAL;`).
2.  **Execute Mesh & 3D Batch Solve**:
    -   Windows / cross-platform wrapper (**required on Windows** so Tiburon DLL
        paths resolve): `bin\adsMomWrapper.bat -O -M proj proj` (mesh) followed
        by `bin\adsMomWrapper.bat -O -3D --dsName=proj --dsDir=. proj proj`
        (invokes `MomEngine.exe -O -3D proj proj` and generates `proj.afs`,
        `proj.cti`, `proj.stm` mesh statistics, `proj.sta` matrix size
        statistics, and `proj.ds`).
3.  **Export Touchstone `.sNp`**: Parse `proj.afs` via `parse_dataset` or
    [ads_dataset_and_citifile_postproc.py](scripts/05_export/ads_dataset_and_citifile_postproc.py),
    interpolate onto the target frequency grid with `CubicSpline`, and audit
    passivity ($\sigma_{\max} \le 1$) with `touchstone_audit`.

--------------------------------------------------------------------------------

## 4. High-Speed Channel Simulation, OA Subset Migration & Native `ads-mcp`

-   **Channel Sim & TDR**: Audit `.sNp` passivity ($\sigma_{\max} \le 1$) and DC
    (`0 Hz`) to $3\times\text{–}5\times f_{\text{Nyquist}}$ bandwidth, enable
    `Enforce Passivity` + `Enforce Causality` on `SnP` blocks, and cap Transient
    `Max Time Step` $\le t_r / 20$. Use **Statistical Mode** (LTI convolution)
    for linear links down to $10^{-15}$ BER; switch to **Bit-by-Bit Mode** for
    non-linear DFE feedback, dynamic CDR loops, or adaptive tap convergence.
-   **Workspace Subset Migration & `db_uu` File-Parameter Re-binding**
    ([ads_migrate_workspace_subset.py](scripts/07_archive/ads_migrate_workspace_subset.py)):
    -   Open schematics read-only with `db_uu.open_design("lib:cell:schematic")`
        and for in-place edits with `db_uu.open_design(("lib", "cell",
        "schematic"), db_uu.DesignMode.APPEND)` (`de.db.AccessMode` does not
        exist), ending with `design.save_design()`.
    -   Preserve outer double quotes (`p.value = f'"{local_path}"'`) across file
        parameters: `ads_datacmps:SnP` -> `File`; `ads_behavioral:IBIS_O` ->
        both `IbisFile` and `IbisFileBack`; `ads_sources:Tx_Cphy` ->
        `IbisFileName`; `ads_simulation:EyeDiff_Probe` & `CphyEye_Probe` ->
        **`EyeMask`** (**Trap**: never `EyeMaskFileName`); `BatchSimController`
        -> `SweepArgument`; `SPOutput` -> `FileName` (written under `data/`).
-   **Direct Native Vendor `ads-mcp` Configuration (Live GUI Session Only)**:
    Our primary **`ads-simulation`** server (Section 5) proxies `ads-mcp`,
    `keysight-xxpro-mcp`, and `keysight-tcd-mcp` automatically alongside
    headless batch solvers. When configuring Keysight's standalone
    `$HPEESOF_DIR/bin/ads-mcp` directly against an open ADS GUI session
    (`list_sessions`, `connect_session`, `workspace_summary`, `execute_python` /
    script execution, `search_docs`, `get_docs`), pass `HPEESOF_DIR` and
    `ADS_LICENSE_FILE` (`27001@<license-server>`):

```json
{
  "mcpServers": {
    "ads-mcp": {
      "command": "/path/to/ADS_install/bin/ads-mcp",
      "env": {
        "HPEESOF_DIR": "/path/to/ADS_install",
        "ADS_LICENSE_FILE": "27001@license-server-host"
      }
    }
  }
}
```

--------------------------------------------------------------------------------

## 5. MCP First (`ads-simulation`), Script Fallback

Use **`ads-simulation`** MCP when loaded; otherwise fall back to
`scripts/query_ads_api.py`, `scripts/setup_ads_mcp.py`, and the verified
Python/netlist scripts in Section 6.

-   **(a) Self-Service Setup, Ephemeral Path Refusal & Day-0 Stdlib Fallback**:
    Plugin installs register `ads-simulation` via the plugin root
    `mcp_config.json` (`"args"` expands `${PLUGIN_ROOT}` to
    `skills/ads_simulation/scripts/mcp/launch_ads_simulation_mcp.py`;
    `${PLUGIN_ROOT}` expands only in `args`/`env`/`cwd`, never `command`). The
    launcher uses `FastMCP` when `mcp` is installed and falls back on Day 0 to
    zero-dependency `stdlib_mcp.py` (`PYTHONDONTWRITEBYTECODE=1`, pure JSON-RPC
    2.0 `stdout`, `< 0.3 s` cold start). `setup_ads_mcp.py --register-mcp`
    refuses ephemeral `/tmp`, `/var/tmp`, `pytest-of-*`, or `Temp` launcher
    paths (`EPHEMERAL_LAUNCHER_PATH`) unless `--force` is passed, writes
    collision-free UTC `.bak` backups before atomic `os.replace`, and verifies
    `initialize` + `tools/list` (`30` tools). Discovery, catalog, parser, and
    `dry_run=True` tools work immediately even when ADS is not installed or no
    execution host is configured.

    ```bash
    python3 scripts/setup_ads_mcp.py --check [--json] [--install]
    python3 scripts/setup_ads_mcp.py --register-mcp [--config <path>] --dry-run
    python3 scripts/setup_ads_mcp.py --register-mcp [--config <path>]
    ```


-   **(b) Typed vs Generic vs Vendor-Proxy Selection (30-Tool Registry)**:
    Always start with `recommend_control_path` -> `search_ads_api` ->
    `get_ads_api_detail` (CLI fallback: `scripts/query_ads_api.py` and
    `references/ads_control_paths.json`).

    1.  **Prefer the 12 Typed Tools** (`run_circuit_netlist`,
        `run_momentum_batch`, `parse_dataset`, `touchstone_audit`,
        `linecalc_compute`, `spice_model_generate`, `ads_search_docs`,
        `ads_workspace_summary`, `ads_execute_python`, `xxpro_inspect_project`,
        `xxpro_configure_analysis`, `xxpro_run_analysis`). They enforce MINT v5
        `SweepPlan` syntax, `hpeesofsim` without `-r`, `adsMomWrapper.bat`,
        `HPEESOF_DIR`, `script_guard`, `doc-only` warnings, and `dry_run=True`
        previews.
    2.  **Drop to the 5 Generic 9-App Tools** (`list_apps`, `launch_app`,
        `run_app_script`, `capture_app_window`, `close_app`) only for custom
        `python`/`ael`/`netlist`/`cli` scripts or interactive Session 1 GUI
        launch & `PrintWindow` capture.
    3.  **Use the 2 Vendor-Proxy Tools** (`vendor_mcp_list_tools`,
        `vendor_mcp_call`) for long-tail calls on Keysight's 3 bundled stdio MCP
        servers: **`ads-mcp`** (`8`: `list_sessions`, `start_local_session`,
        `connect_session`, `disconnect_session`, `workspace_summary`,
        `execute_python`, `search_docs`, `get_docs`), **`keysight-xxpro-mcp`**
        (`36`: `4` bootstrap + `32` `xxpro_*` tools such as
        `xxpro_set_net_type`, `xxpro_add_ports_to_analysis`,
        `xxpro_set_via_backdrill`, `xxpro_parametrize_net`, `xxpro_get_skew`),
        and **`keysight-tcd-mcp`** (`6`: `list_sessions`, `connect_session`,
        `list_skills`, `get_skill`, `query_api_docs`, `execute_python`).

<!-- mdformat off(keep compact 30-tool table rows) -->

| Group | Tools | Annotation | When to Use |
| :--- | :--- | :--- | :--- |
| **Discovery & Env (5)** | `search_ads_api`, `get_ads_api_detail`, `recommend_control_path`, `describe_environment`, `check_license` | `readOnly` | Route task -> tool/layer, search & hydrate `19,200+` Schema 1.4 APIs (`13` layers, `5` solvers, `--verified`), inspect `ADS*` roots, check FlexLM seats |
| **Typed Solvers & Models (6)** | `parse_dataset`, `touchstone_audit` (`readOnly`); `run_circuit_netlist`, `run_momentum_batch`, `linecalc_compute`, `spice_model_generate` (`safeExecute`) | Mixed | Primary headless workflows (`dry_run=True` preview -> `dry_run=False` run) for `hpeesofsim`, `adsMomWrapper`, `.ds`/`.afs`, `.sNp`, LineCalc, and SPICE fitting |
| **Typed Vendor Wrappers (6)** | `ads_search_docs`, `xxpro_inspect_project` (`readOnly`); `ads_workspace_summary`, `ads_execute_python`, `xxpro_configure_analysis`, `xxpro_run_analysis` (`safeExecute`) | Mixed | Guarded ADS DE (`ads-mcp`) and SIPro/PIPro/RFPro (`keysight-xxpro-mcp`: `PASI`, `PAAC`, `PADC`, `PDNA`, `FEM`, `MOM`) workflows |
| **Generic 9-App (5)** | `list_apps`, `capture_app_window` (`readOnly`); `launch_app`, `run_app_script` (`safeExecute`); `close_app` (`destructive`) | Mixed | Custom `python`/`ael`/`netlist`/`cli` scripts across the 8 batch-capable apps + GUI launch/capture across desktop apps |
| **Vendor MCP Proxy (2)** | `vendor_mcp_list_tools` (`readOnly`); `vendor_mcp_call` (`safeExecute`) | Mixed | Long-tail tools on `ads-mcp` (`8`), `keysight-xxpro-mcp` (`36`), and `keysight-tcd-mcp` (`6`) with `script_guard` on `execute_python` |
| **Jobs & Parsers (6)** | `list_jobs`, `get_job_status`, `get_job_result`, `parse_result` (`readOnly`); `fetch_job_files` (`safeExecute`); `cancel_job` (`destructive`) | Mixed | Poll async `job_id` state, retrieve job files, parse `touchstone` / `dataset` / `citifile` / `netlist` / `batch_log` |

<!-- mdformat on -->

-   **(c) 9-App Registry, GUI-Only `SPICE Model Generator` & Excluded
    Uninstaller (`ads_apps.json`)**: `8` of `9` registered apps support headless
    batch (`Advanced Design System`, `ADS Manuals` via
    `html5helplauncher.exe --help`, `ADS License Manager` via `aglmutil.exe -h`,
    `Linecalc` via `hpeesofsim.exe`, `hpeesofsim`, `MomEngine` via
    `adsMomWrapper.bat`, `ADS Data Display`, and `ADS Bundled Python`).
    **`SPICE Model Generator`** (`bin\smg.exe` -> `bin\hpeesofsmgui.exe`) is the
    **only GUI-only Start Menu app** (`batch_capable=False`, returns
    `GUI_ONLY_APP` in batch mode): use **`spice_model_generate`** for headless
    passive broadband `.ckt` synthesis or
    `launch_app(app="SPICE Model Generator", mode="gui")` for interactive
    desktop use. **`Uninstall Advanced Design System`** is permanently excluded
    (`EXCLUDED_DESTRUCTIVE_APP`).
-   **(d) Async Job Flow, Collision Queue & Token-Owned PIDs**: Jobs run in
    isolated per-job workdirs stamped with `.ads_mcp_token`. Solver preflight
    queues behind active external `hpeesofde` / `hpeesofsim` / `MomEngine` /
    `ads` solver processes (`QUEUED` -> `RUNNING` -> `SUCCEEDED` / `FAILED` /
    `CANCELLED`) unless `allow_concurrent=True`. Poll status and outputs via
    `list_jobs`, `get_job_status(job_id)`, and `get_job_result(job_id)`, pull
    job artifacts via `fetch_job_files(job_id)`, and parse outputs with
    `parse_result` or `parse_dataset` / `touchstone_audit` (`.sNp`, `.ds`,
    `.afs`/`.cti`, `.ckt`, CSV, XML). `cancel_job` and `close_app` terminate
    **only** tracked numeric PIDs (`> 0`) verified against `.ads_mcp_token`
    (never killing untracked PIDs or image names) and prune stale
    `~/hpeesof/de/sessions/*.json` RPyC session files when closing ADS.


-   **(e) `script_guard` Rules (`64 KB` Cap, `dry_run=True` & Multi-Language
    Blocklists)**: Always preview mutating calls with `dry_run=True` first
    (`run_app_script`, `launch_app`, `vendor_mcp_call`, `run_circuit_netlist`,
    `run_momentum_batch`, `linecalc_compute`, `spice_model_generate`,
    `ads_execute_python`, `xxpro_configure_analysis`, `xxpro_run_analysis`).
    `script_guard.py` enforces `<= 64 KB` (`65,536` B) and blocks:

    -   **Python** (including `ads_execute_python` and `vendor_mcp_call`
        `execute_python`): `subprocess`,
        `os.system`/`popen`/`spawn*`/`exec*`/`kill`/`remove`/`unlink`/`rmdir`,
        `shutil.rmtree`/`move`, `ctypes`, `socket`, `winreg`,
        `urllib`/`http`/`requests`,
        `eval`/`exec`/`compile`/`__import__`/`importlib`, dunder attribute
        escapes (`__subclasses__`, `__globals__`, `__builtins__`), and writes
        outside the job workdir.
    -   **AEL**: `system(...)`, `execute(...)`, `shell(...)`, `popen(...)`,
        `delete_file`/`remove_file`/`rename_file`, and out-of-workdir writes.
    -   **Netlist (`hpeesofsim`)**: `#include` or file references with `..`,
        absolute system paths (`C:\Windows\...`, `/etc/...`), UNC shares
        (`\\server\share`), shell escapes, and control characters.
    -   **CLI, Process & Env**: shell metacharacters (`&`, `|`, `;`, `` ` ``,
        `$()`, `>`), `cmd.exe`/`powershell`/`pwsh`/`wscript`/`mshta`/`rundll32`,
        `taskkill`/`Stop-Process`/`tskill`/`wmic`, `reg`/`HKLM`/`HKCU`/`setx`,
        and `ADS_LICENSE_FILE`/`HPEESOF_DIR`/`LM_LICENSE_FILE` overrides.

-   **(f) Host Selection, License Redaction & `doc-only` Warnings**: `target`
    selects local execution (`LocalWindowsHost` on native Windows,
    `LocalLinuxHost` on Linux). **Even when ADS is not installed locally or no
    execution host is configured**, discovery, catalog, parser, and
    `dry_run=True` tools remain usable (`HOST_NOT_CONFIGURED` /
    `HOST_UNAVAILABLE` applies only to live execution).


    `check_license` reports seat counts only when read-only `lmutil lmstat`
    succeeds and scrubs `<port>@<host>` endpoints to
    `<redacted-license-endpoint>`; Qt6 `"Keysight License Warning"` modals are
    dismissed strictly via `PostMessageW(WM_CLOSE)` without clicking buttons or
    `"Do not show this message again"` checkboxes. Typed and generic templates
    emit `"documented syntax, not yet live-verified"` in `warnings` whenever
    `doc-only` syntax is selected: `adsMomWrapper` `--objMode=RF|MW` or
    `-T`/`-DB`/`-FF`/`-CD`, transmission lines `SLIN:`/`CPW:`/`CPWG:`/`MCLIN:`,
    or nonlinear/optimization cards `HB:`/`Env:`/`LSSP:`/`PNoise:`/`Optim:`.

--------------------------------------------------------------------------------

## 6. Scripts

Verified tool-calling code by lifecycle stage
(`em_tool_router/references/tool_code_library.md`; full 16-row script breakdown
in Section 7 of
[ads_netlist_dataset_and_channel_sim.md](references/ads_netlist_dataset_and_channel_sim.md)).

<!-- mdformat off(keep compact grouped script index) -->

| Stage | Bundled Scripts | Primary Scope |
| :--- | :--- | :--- |
| **`00_api_catalog`** | [query_ads_api.py](scripts/query_ads_api.py), `ads_api_catalog.json.gz` | `< 0.25 s` CLI over `19,200+` Schema 1.4 ADS APIs across `13` layers and `5` solvers (`--layer`, `--solver`, `--verified`, `--search`, `--stats`, `--json`) |
| **`01_launch_session` & MCP** | `setup_ads_mcp.py`, `launch_ads_simulation_mcp.py`, `server.py`, `stdlib_mcp.py`, `app_registry.py`, `hosts.py`, `jobs.py`, `script_guard.py`, `knowledge.py`, `parsers.py`, `vendor_proxy.py`, `typed_tools.py`, `typed_parsers.py`, [ads_session_and_workspace.py](scripts/01_launch_session/ads_session_and_workspace.py), [ads_windows_gui_launcher.py](scripts/01_launch_session/ads_windows_gui_launcher.py) | 30-tool `ads-simulation` MCP server, ephemeral-path refusal, 3-server vendor proxy, `dds`->`dataset`->`de` bootstrap, and `agsl.dll`/`WM_CLOSE` GUI launcher |
| **`02_geometry`** | [ads_stripline_diff_sclin.py](scripts/02_geometry/ads_stripline_diff_sclin.py), [ads_layout_and_proja_geometry.py](scripts/02_geometry/ads_layout_and_proja_geometry.py), [ads_review_workspace_and_dds.py](scripts/02_geometry/ads_review_workspace_and_dds.py) | `SSUB`+`SCLIN` 4-port stripline (`as_drawn.json`), `db_uu` layout + `MCORN`/`MBEND*` + `proj.geo`, and schematic + Data Display PDF (`print_pages_by_name`) |
| **`03_setup` & `04_solve`** | [ads_substrates_and_ltd_stackup.py](scripts/03_setup/ads_substrates_and_ltd_stackup.py), [ads_ports_and_calibration.py](scripts/03_setup/ads_ports_and_calibration.py), [ads_circuit_and_momentum_solvers.py](scripts/04_solve/ads_circuit_and_momentum_solvers.py), [ads_run_netlist_sparam_dump.py](scripts/04_solve/ads_run_netlist_sparam_dump.py) | `MSUB`/`SSUB`/`MLSUBSTRATEN` Huray + `proj.ltd`, `Port`/`SnP`/`PC_Line` + `proj.pin`/`.prt`, `Tran`/`MomEngine` batch solvers, and comma-safe CSV dumps |
| **`05_export`..`07_archive`** | [ads_dataset_and_citifile_postproc.py](scripts/05_export/ads_dataset_and_citifile_postproc.py), [ads_rpyc_schematic_grab.py](scripts/06_capture/ads_rpyc_schematic_grab.py), [ads_archive_workspace_with_results.py](scripts/07_archive/ads_archive_workspace_with_results.py), [ads_migrate_workspace_subset.py](scripts/07_archive/ads_migrate_workspace_subset.py) | `proj.afs` `CubicSpline` `.sNp` + SVD passivity audit, RPyC `qwidget.grab()`, `.7zads` round-trip archiving, and `db_uu.DesignMode.APPEND` subset migration |

<!-- mdformat on -->

--------------------------------------------------------------------------------

## 7. References

<!-- mdformat off(keep compact table rows) -->

| File | When to Read | Lines |
| :--- | :--- | ---: |
| [index.md](references/index.md) | Master index of all Keysight ADS reference guides across the 13 ADS catalog layers and 5 solvers | 33 |
| [ads_netlist_dataset_and_channel_sim.md](references/ads_netlist_dataset_and_channel_sim.md) | Netlist templates, `SCLIN`/`MCLIN`/`PC_Line` CCW pin-order rules, `MLSUBSTRATEN` Huray roughness, Momentum `proj.*` batch recipes, `.ds`/`.afs` parsing, OA subset migration, and 16-row script reference | 601 |
| [ads_apps.json](references/ads_apps.json) + `ads_apps.schema.json` | 9-app Start Menu & companion solver registry (`8` batch-capable + `1` GUI-only `SPICE Model Generator`; `Uninstall Advanced Design System` excluded), batch forms, and license suites (`550` + `81` lines) | 631 |
| [ads_control_paths.json](references/ads_control_paths.json) + `ads_control_paths.schema.json` | Routing table mapping ADS tasks to ranked `ads-simulation` MCP tools, verified scripts, platform rules (`WM_CLOSE`, `adsMomWrapper.bat`, `hpeesofsim` without `-r`), and solver traps (`585` + `72` lines) | 657 |

<!-- mdformat on -->

--------------------------------------------------------------------------------

## 8. Continuous Skill Evolution (Post-Task Trigger)

This skill is a **general tool-control layer**: only reusable, solver-verified
control methods, AEL/Python/netlist commands, traps, and generic workflow
primitives belong here. Application-specific design templates belong in a domain
skill that calls `ads-simulation`.

