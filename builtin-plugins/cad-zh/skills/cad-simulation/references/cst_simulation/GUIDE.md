---
name: cst-simulation
description: Automates CST Studio Suite (3D MWS, Design Studio, PCB Layout, IdEM) via cst.interface, cst.results, cst.eda, VBA, and MCP. Use when building 3D CST models, CST PCBs, or parsing .cst results. Don't use for Ansys AEDT (use ansys-simulation), Sigrity (use sigrity-simulation), Keysight ADS (use ads-simulation), or Allegro (use cadence-allegro).
metadata:
  icon: 🧲
  logo: assets/logo.png
  publisher: google
---

> **Bundled CAD Plugin Note:** Standalone EM MCP server scripts (`scripts/mcp/*`, `scripts/setup_*_mcp.py`, `scripts/solver_progress.py`, `scripts/build_control_paths.py`) are omitted from this consolidated archive because the `cad` plugin runs a single unified MCP server. Use the bundled `cad` MCP tools, `scripts/query_*_api.py` (backed by shared `em_tool_router/scripts/search_core.py`), and `scripts/0*` workflow templates.

# CST Studio Suite Automation & `cst-simulation` MCP

Automate CST Studio Suite across **3D EM** (Time Domain FIT, Frequency Domain
FEM, Eigenmode, Integral Equation MoM/MLFMM, Asymptotic SBR), **Design Studio**
schematic/EM-circuit co-simulation, **PCB Studio** (`cst.eda.pcb_api`), and
**IdEM** S-parameter macromodel fitting/passivity/SPICE export through the
**`cst-simulation` stdio MCP server** (30 tools: 16 core + 14 typed), bundled
Python (`cst.interface`, `cst.results`, `cst.eda`), and parametric VBA history
lists.

> [!IMPORTANT] **Multi-Tool Routing & Tool-Control Layer Scope**: When comparing
> CST against Ansys HFSS/Q3D/SIwave, Cadence Sigrity/Clarity, Keysight ADS, or
> Cadence Allegro—or running post-export Touchstone passivity/impedance
> checks—consult `em-tool-router` first. This skill is a general **tool-control
> layer**; application-specific design templates belong in a domain skill that
> calls `cst-simulation`.

--------------------------------------------------------------------------------

## Hard Guardrails (3 Mandatory Rules)

1.  **Look Up APIs First — Never Invent VBA Methods, `cst.*` Signatures, or IdEM
    Flags**:
    -   Use two-stage lookup: (a) `search_cst_api(query, limit=8)` (or CLI
        `python3 "<cst_skill_dir>/scripts/query_cst_api.py" "<keyword>" [--layer
        <layer>] [--solver <solver>] [--verified <status>]` over the
        `12,700+`-entry Schema 1.4
        `cst_api_catalog.json.gz`); (b) pick
        `id` and call `get_cst_api_detail(ids)` for untruncated signatures,
        sibling `family_members`, and `reference_files` (check refs if
        `truncated=true`; stop after one broadened regex on
        `no_confident_match=true`); plus `recommend_control_path`
        ([cst_control_paths.json](references/cst_control_paths.json)) before
        generating VBA, Python, or CLI code.
    -   Supported `--layer` filters (12): `vba_3d`, `vba_des`, `vba_pcb`,
        `python_interface`, `python_results`, `python_eda`, `idem_cli`,
        `sax_basic`, `cli`, `fest3d`, `spark3d`, `opera`. Supported `--solver`
        filters (9): `time_domain`, `frequency_domain`, `eigenmode`,
        `integral_equation`, `asymptotic`, `circuit`, `pcb`, `idem`, `common`.
        Supported `--verified` filters: `live-verified`, `doc-only`,
        `"NOT verified"`.
    -   Never invent non-existent VBA methods (e.g. `Plot.ResetView` does not
        exist; use `Plot.RestoreView`), versioned COM ProgIDs
        (`CSTStudio.Application.<digits>`; use unversioned
        `CSTStudio.Application`), or IdEM `-h` help flags (`-h` fails with exit
        code `-1`; use `-help`).
2.  **Headless-by-Default Batch Invariants & Strict `attach=true` Read-Only
    Contract**:
    -   **Python (`cst.interface`)**: Launch isolated headless sessions via
        `de = cst.interface.DesignEnvironment.new()` followed immediately by
        `de.set_quiet_mode(True)` — **never pass `options=["--hide"]` to
        `DesignEnvironment.new()` or `DesignEnvironment(...)`**, because
        `--hide` suppresses TCP IPC endpoint registration and hangs Python
        indefinitely (`script_guard` emits `PY_DE_HIDE_IPC_HANG_WARNING` and
        strips `--hide`).
    -   **Direct CLI (`CST DESIGN ENVIRONMENT_AMD64.exe`)**: Reserve `--hide`
        strictly for CLI batch invocations: `"<install_root>\AMD64\CST DESIGN
        ENVIRONMENT_AMD64.exe" --hide -m "<macro.bas>"` (where `Sub Main` in
        `<macro.bas>` **must end with `Quit`** so the process exits cleanly) and
        `--hide -m -r "<project.cst>"` (batch solver run).
    -   **Live User Session (`attach=true`)**: Connecting to an active user CST
        GUI (`DesignEnvironment.connect(pid)` / `attach=True`) is **strictly
        read-only**: `save`, `save_as`, `close`, `quit`, `add_to_history`,
        `execute_vba_code`, `StoreParameter`, and solver launches are blocked
        (`ATTACH_READ_ONLY_VIOLATION` / `ATTACHED_SESSION_PROTECTED`), and the
        `.cst` file's pre/post **SHA-256** digest is verified unchanged.
3.  **History-List Persistence, Static `script_guard`, & Modal/Admin Safety**:
    -   Commit all persistent 3D geometry, material, port, mesh, boundary, and
        solver changes via `proj.model3d.add_to_history(caption, vba_code)`
        (`ModelHistory.json` / `Model.mod`) with balanced `With ... End With`
        blocks (never `execute_vba_code`, which bypasses the history list and
        vanishes on parametric `Rebuild`).
    -   Preview mutating MCP calls with `dry_run=True` first;
        `script_guard.py` enforces a `64 KB`
        (`65,536`-byte) script cap and blocks `Shell`/`WScript.Shell`,
        `CreateObject`/`GetObject`, `Kill`/`RmDir`, registry access,
        out-of-workdir writes, and license environment tampering.
    -   Dismiss **only** the startup `'CST License Expiring'` Qt dialog via
        `PostMessageW(hwnd, WM_CLOSE, 0, 0)` without clicking buttons or
        touching `'Don't tell me again'`, and never launch the 3
        `admin_detect_only` Start Menu utilities (`ADMIN_DETECT_ONLY`).

--------------------------------------------------------------------------------

## Quick Start: CST Studio Task & API Matrix

<!-- mdformat off(keep compact GFM table rows) -->

| Stage & Workflow | Preferred `cst-simulation` MCP Tool(s) | Core Python / VBA / CLI Entry Point | Script Fallback & Reference Guide |
| :--- | :--- | :--- | :--- |
| **00 API discovery & route selection** | `recommend_control_path`, `search_cst_api`, `get_cst_api_detail` | `query_cst_api.py "<kw>" --layer vba_3d --verified live-verified` | [query_cst_api.py](scripts/query_cst_api.py), [cst_control_paths.json](references/cst_control_paths.json) |
| **01 Environment, license & setup** | `describe_environment`, `check_license`, `list_apps` | `setup_cst_mcp.py --check`, `License Manager\lmutil.exe lmstat` | `setup_cst_mcp.py`, [cst_apps.json](references/cst_apps.json) |
| **01 Headless session & read-only attach** | `open_project`, `project_info`, `launch_app` | `DesignEnvironment.new()` + `set_quiet_mode(True)`; `DesignEnvironment.connect(pid)` | [cst_session_manager.py](scripts/01_launch_session/cst_session_manager.py), `cst_python_interface_results_and_eda_api_catalog.md` |
| **01 Offline `.cst` archive inspection** | `archive_inspect`, `parse_result(kind="cst_archive")` | Custom `DE\x03\x04` 34-byte header + `zlib.decompress(raw, -15)` | [cst_readonly_inspector.py](scripts/01_launch_session/cst_readonly_inspector.py), [cst_archive_and_results_api.md](references/cst_archive_and_results_api.md) |
| **02 3D parametric CAD, materials & booleans** | `add_history_vba`, `set_parameters` | `model3d.add_to_history`, `StoreDoubleParameter`, `Brick`, `Boolean`, `Pick` | [cst_geometry_builder.py](scripts/02_geometry/cst_geometry_builder.py), [vba_geometry_and_setup_api.md](references/vba_geometry_and_setup_api.md) |
| **02 2D PCB stackup, traces, vias & CW voids** | `build_pcb_layout` | `cst.eda.pcb_api.PCB`, `geo_items(all=True)`, `g2d.SegmentString()` | [cst_pcb_layout_builder.py](scripts/02_geometry/cst_pcb_layout_builder.py), [cst_eda_pcb_api.md](references/cst_eda_pcb_api.md) |
| **03 Local PBA mesh groups, ports & monitors** | `add_history_vba`, `run_app_script` | `Mesh`, `ItemMeshSettings`, `WaveguidePort`, `DiscreteFacePort`, `Monitor` | [cst_setup_configurator.py](scripts/03_setup/cst_setup_configurator.py), `cst_vba_3d_and_design_studio_objects_catalog.md` |
| **04 3D EM & Design Studio solvers** | `run_solver`, `list_jobs`, `get_job_status`, `get_job_result` | `Solver.Start`, `FDSolver.Start`, `EigenmodeSolver.Start`, `SimulationTask.Update` | [cst_solver_runner.py](scripts/04_solve/cst_solver_runner.py), `cst_vba_solvers_postprocessing_and_ds_catalog.md` |
| **05 Touchstone `.sNp` & `cst.results` curves** | `export_touchstone`, `read_results`, `parse_result` | `TOUCHSTONE.Write`, `cst.results.ProjectFile`, `get_result_item` | [cst_result_exporter.py](scripts/05_export/cst_result_exporter.py), [cst_archive_and_results_api.md](references/cst_archive_and_results_api.md) |
| **05 IdEM macromodel fit, passivity & `.cir`** | `idem_fit`, `idem_passivity`, `idem_export_cir`, `idem_check_accuracy` | `AMD64\idemmp_{fitting,passivity,export,checkaccuracy}.exe` (`-DC 0`, `.mod.h5`) | `cst_asymptotic_radar_units_and_idem_cli_catalog.md` |
| **06 3D viewport & GUI window PNG capture** | `capture_view`, `capture_app_window` | `Plot.RestoreView` + `Plot.ZoomToStructure` + `Plot.ExportImage`; Win32 `PrintWindow` | [cst_view_capturer.py](scripts/06_capture/cst_view_capturer.py), [cst_project_archiver.py](scripts/07_archive/cst_project_archiver.py) |

<!-- mdformat on -->

--------------------------------------------------------------------------------

## MCP First (`cst-simulation`), Script Fallback

### 1. Self-Service Setup (`setup_cst_mcp.py`) & Plugin Registration

Plugin-level discovery in `mcp_config.json` starts `cst-simulation` from
`${PLUGIN_ROOT}/skills/cst_simulation/scripts/mcp/launch_cst_simulation_mcp.py`,
passed in `args` to Python directly or through the plugin's launcher
(`${PLUGIN_ROOT}` expands in `args` / `env` / `cwd`, **never** in `command`). On
Day 0, `launch_cst_simulation_mcp.py`
prefers `FastMCP` when `mcp` is installed and automatically falls back to
zero-dependency `stdlib_mcp.py` (`< 0.3 s` cold
start, pure JSON-RPC 2.0 `stdout`, diagnostics on `stderr`,
`PYTHONDONTWRITEBYTECODE=1`).

```bash
python3 "<cst_skill_dir>/scripts/setup_cst_mcp.py" --check [--json]
python3 "<cst_skill_dir>/scripts/setup_cst_mcp.py" --install [--dry-run]
python3 "<cst_skill_dir>/scripts/setup_cst_mcp.py" --register-mcp --config <path> --dry-run
python3 "<cst_skill_dir>/scripts/setup_cst_mcp.py" --register-mcp [--config <path>] [--force]
```


-   **`setup_cst_mcp.py` Flag Contract & `.bak.<timestamp>` Atomic Backup**:
    Never omit `--config <path>`, `--install [--dry-run]`, or `.bak.<timestamp>`
    backup when listing `setup_cst_mcp.py` commands/flags: `--check [--json]`
    (probes Python 3.10+, `FastMCP`/`stdlib_mcp.py`, 14-app & `12,700+` API
    catalogs, stdio smoke), `--install [--dry-run]`, and `--register-mcp` with
    `--config <path>` (target MCP config file), `--dry-run` (non-mutating
    preview), and `--force`. `--register-mcp` **backs up existing configs to
    `<config>.bak.<timestamp>` before atomic replacement (`os.replace`)**.


-   **Ephemeral Launcher Guard (`EPHEMERAL_LAUNCHER_PATH`, exit code `2`)**:
    `--register-mcp` refuses launcher paths inside temporary directories
    (`temp_directory`), agent `brain/` or `scratch/` folders (`brain_scratch`),
    or test sandboxes (`test_sandbox`) unless `--force` is passed.


-   **Windows-Only Execution & Host Routing
    (`hosts.py`)**:
    -   **Native Windows**: `LocalWindowsHost` executes directly
        (`target="local"` / `"windows"` / `"auto"`).
    -   **Linux target rejection & offline/dry-run support**: `target="linux"`
        is rejected with `UNSUPPORTED_OS_TARGET` (CST Studio Suite is
        Windows-only); read-only discovery (`search_cst_api`,
        `recommend_control_path`, `list_apps`), offline `.cst`/Touchstone/IdEM
        inspection (`archive_inspect`, `parse_result`, `project_info`), and
        `dry_run=True` previews remain available on Linux without a local CST
        installation.


### 2. 30-Tool Registry (`16` Core + `14` Typed; `vendor_mcp_servers = []`)

CST Studio Suite ships **zero bundled vendor MCP servers**
(`vendor_mcp_servers: []`); all 30 tools are served directly by `cst-simulation`
(`server.py` +
`typed_tools.py`):

<!-- mdformat off(keep compact GFM table rows) -->

| Group | Count | Tools & Safety Hints | When to Choose This Layer |
| :--- | :---: | :--- | :--- |
| **`discovery` (core)** | 3 | `search_cst_api`, `get_cst_api_detail`, `recommend_control_path` (`readOnly`) | Always run **first** to pick the verified API layer, route, pitfalls, and exact method/flag syntax |
| **`environment` (core)** | 2 | `describe_environment`, `check_license` (`readOnly`) | Verify host transport, dynamic CST install root, bundled Opera Python, and `lmstat`-verified seats |
| **`jobs` (core)** | 5 | `list_jobs`, `get_job_status`, `get_job_result` (`readOnly`); `fetch_job_files` (`safeExecute`); `cancel_job` (`destructive`) | Poll tokenized async solver/batch jobs, inspect logs, pull job outputs, or cancel owned PIDs |
| **`parsers` (core)** | 1 | `parse_result` (`readOnly`: `touchstone`, `cst_archive`, `spice_subckt`, `idem_log`) | Deterministically parse `.sNp`, offline `DE\x03\x04` `.cst` headers, `.cir` subcircuits, or IdEM logs |
| **`generic_apps` (core)** | 5 | `list_apps`, `capture_app_window` (`readOnly`); `launch_app`, `run_app_script` (`safeExecute`); `close_app` (`destructive`) | Use for custom multi-block VBA/Python/Design Studio scripts, companion apps (`Opera`, `IdEM Studio`, `Job Control Center`, `CST License Manager`), or GUI window screenshots |
| **`typed_solvers` (typed)** | 14 | Read-only (3): `project_info`, `read_results`, `archive_inspect`. Safe-execute (11): `open_project`, `add_history_vba`, `set_parameters`, `run_solver` (`time_domain`, `frequency_domain`, `eigenmode`, `integral_equation`, `asymptotic`), `export_touchstone`, `build_pcb_layout`, `capture_view`, `idem_fit`, `idem_passivity`, `idem_export_cir`, `idem_check_accuracy` | **Prefer first** for standard 3D EM setup/solve, parametric sweeps, Touchstone export, `cst.results` queries, offline `.cst` inspection, 2D PCB builds, 3D viewport PNGs, and IdEM macromodeling |

<!-- mdformat on -->

### 3. 14 Start Menu Applications ([cst_apps.json](references/cst_apps.json))

`list_apps` indexes all **14 CST Studio Suite Start Menu applications** (`11`
operable = `8` batch-capable + `3` GUI-only, plus `3` `admin_detect_only` L1
utilities) and `8` headless companion binaries (`Opera\code\bin\python.exe`,
`AMD64\idemmp_{dc,fitting,passivity,export,causality,checkaccuracy}.exe`,
`License Manager\lmutil.exe`), while permanently excluding
`Uninstall CST Studio Suite` (`EXCLUDED_DESTRUCTIVE_APP`; full 14-row per-app
table in Section 6 of
[cst_archive_and_results_api.md](references/cst_archive_and_results_api.md)):

<!-- mdformat off(keep compact GFM table rows) -->

| Group | Registered Slugs, Binaries & Modes | Operational Contract |
| :--- | :--- | :--- |
| **Core Design & IdEM (3, `batch_capable=true`)** | `01_cst_studio_suite` (**CST Studio Suite**, `AMD64\CST DESIGN ENVIRONMENT_AMD64.exe`), `02_idem` (**IdEM**, `-idem` / `AMD64\idemmp_*.exe`), `03_idem_studio` (**IdEM Studio**, `-idemstudio`) | `gui` + `headless`; `01` spawns `DBStorageServer_AMD64.exe` (Python uses `set_quiet_mode(True)`, never `--hide`); `02` CLI exits `0` or `1` (`-help`, never `-h`) |
| **Specialized Solvers (5: 3 batch + 2 GUI-only)** | Batch (`batch_capable=true`): `05_fest3d` (**FEST3D**, `-fest3d`), `06_opera` (**Opera**, `-opera` / `operafea_manager.exe`), `07_spark3d` (**SPARK3D**, `-spark3d`). GUI-only (`batch_capable=false`): `04_antenna_magus` (**Antenna Magus**, `-antennamagus`), `08_wasp_net` (**WASP-NET**, `-waspnet`) | `06_opera` opens `main_window`; `04`/`05`/`07` hit `license_modal` without dedicated feature seats; `08_wasp_net` hits `'Unsupport license type'` on FlexNet-only hosts (requires DSLS) |
| **Queue, License & Help (3: 2 batch + 1 GUI-only)** | `09_job_control_center` (**Job Control Center**, `JobControl_AMD64.exe`, `gui` only), `10_cst_license_manager` (**CST License Manager**, `lmutil.exe`, `gui`+`headless`), `11_cst_online_help` (**CST Online Help**, `.htm`, `browser_launcher`+`headless`) | `10` GUI requires `__COMPAT_LAYER=RunAsInvoker` + `cwd=<install_root>\License Manager`; prefer `search_cst_api` over `11` |
| **Admin Detect-Only (3, `admin_detect_only=true`)** | `12_cst_update_manager` (**CST Update Manager**, `AutoUpdateGUI_AMD64.exe`), `13_dc_main_controller_admin` (**DC Main Controller Administration**, `CSTDCMainControl_AMD64.exe`), `14_dc_solver_server_admin` (**DC Solver Server Administration**, `CSTDCSolverControl_AMD64.exe`) | **L1 metadata only (`ADMIN_DETECT_ONLY`)** — never launched so installation patches and UAC services are never altered |

<!-- mdformat on -->

### 4. Live-Verified Batch Forms, `attach=true` Read-Only Contract, Jobs & Modals

-   **Headless Python vs CLI Batch Forms
    (`session.py`)**:
    -   **Python (`cst.interface`)**: Run with
        `<install_root>\Opera\code\bin\python.exe`
        (`PYTHONPATH=<install_root>\AMD64\python_cst_libraries`), call
        `de = cst.interface.DesignEnvironment.new()`, then
        `de.set_quiet_mode(True)`. **Never pass `--hide` to Python
        `DesignEnvironment`**.
    -   **Standalone CLI Macro**: `"<install_root>\AMD64\CST DESIGN
        ENVIRONMENT_AMD64.exe" --hide -m "<workdir>\job.bas"` — `Sub Main()` in
        `job.bas` **must end with `Quit`** or the hidden
        `CST DESIGN ENVIRONMENT_AMD64.exe` process stays alive forever.
    -   **CLI Project Batch Solve**: `"<install_root>\AMD64\CST DESIGN
        ENVIRONMENT_AMD64.exe" --hide -m -r "<workdir>\project.cst"`.
-   **`attach=true` Read-Only Guarantee**:
    -   When `attach=True` connects to an existing user PID
        (`DesignEnvironment.connect(pid)`), `session.py`
        and `script_guard.py` reject any mutation
        (`save`, `save_as`, `close`, `quit`, `add_to_history`,
        `execute_vba_code`, `StoreParameter`, `start_solver`, or
        `close_app(..., attach=True)`) with `ATTACH_READ_ONLY_VIOLATION` /
        `ATTACHED_SESSION_PROTECTED`, and compute pre/post `.cst` SHA-256
        digests (`sha_before == sha_after`) to prove zero project mutation.
-   **Tokenized Async Jobs & Process Ownership
    (`jobs.py`)**:
    -   Every launched job receives an isolated `<work_root>\<job_id>` directory
        stamped with `.cst_mcp_token`. By default jobs queue
        (`QUEUED -> RUNNING -> SUCCEEDED | FAILED | CANCELLED`) behind active
        foreign solver processes (`Solver_*`, `idemmp_*`, `operafea_solver`, or
        batch/CPU-active `CST DESIGN ENVIRONMENT_AMD64.exe` runs—never idle user
        GUI sessions) unless `allow_concurrent=True`.
    -   `cancel_job` and `close_app` verify `.cst_mcp_token` ownership and
        terminate only the tracked numeric PID plus its child tree
        (`DBStorageServer_AMD64.exe`, `operafea_manager.exe`,
        `AntennaMagusProfessional.exe`), **never** killing untracked user PIDs
        or running `taskkill /IM`.
-   **Truthful `check_license` & Startup `'CST License Expiring'` Modal**:
    -   `check_license` sets `verified_seats=True` **only** when
        `License Manager\lmutil.exe lmstat` succeeds (`rc == 0` with parsed
        `Users of <feature>` lines), probes semicolon-separated license servers
        individually so a dead primary server (~15 s timeout) never masks a live
        secondary/local server, and scrubs all `<port>@<host>`, FQDN, and IPv4
        strings.
    -   At GUI startup CST may pop a Qt `'CST License Expiring'` modal
        containing a `'Don't tell me again'` checkbox; dismiss **only** that
        dialog via `PostMessageW(hwnd, WM_CLOSE, 0, 0)` and **never** click
        inside the dialog or toggle the checkbox.

### 5. Static `script_guard` Policy (`<= 64 KB`), `dry_run=True` & `doc-only` Warnings

Look up exact API signatures via `search_cst_api` or `scripts/query_cst_api.py`
first, and preview mutating calls (`run_app_script`, `add_history_vba`,
`run_solver`, `build_pcb_layout`, `idem_*`) with `dry_run=True` before live
execution. `script_guard.py` enforces a **`64 KB`
(`65,536`-byte) script size cap** across `python`, `vba`/`bas`/`mcs`/`saxbasic`,
`spice`/`cir`, and `cli` (full details in Section 6.4 of
[cst_archive_and_results_api.md](references/cst_archive_and_results_api.md)):

-   **CST VBA & History Rules**: Balanced `With ... End With`
    (`VBA_UNBALANCED_WITH`); persistent 3D model edits must use `add_to_history`
    (`AddToHistory`) — `execute_vba_code`/`ExecuteVBACode` and standalone
    `Sub Main` geometry saves without `AddToHistory` (`PY_BYPASS_ADD_TO_HISTORY`
    / `VBA_BYPASS_ADD_TO_HISTORY`) plus
    `ClearHistory`/`DeleteHistory`/`HistoryList.Clear`
    (`VBA_HISTORY_DESTRUCTION`) are blocked; versioned COM ProgIDs
    `CSTStudio.Application.<digits>` (instead of `CSTStudio.Application`) are
    blocked (`VERSIONED_COM_PROGID`).
-   **Sandbox & License Blocklist**: VBA blocks
    `Shell`/`ShellExecute`/`WScript.Shell`, `CreateObject`/`GetObject`, Win32
    `Declare Function`/`Declare Sub`, `SendKeys`,
    `Kill`/`RmDir`/`FileSystemObject`/`Name ... As`, registry access
    (`RegWrite`, `SaveSetting`, ``HKLM\`, ``HKCU\`), `Environ()`, and
    `SaveAs`/`Open` outside the job workdir. Python & CLI block `subprocess`,
    `os.system`/`popen`/`spawn`/`exec`/`kill`, `ctypes`/`cffi`,
    `socket`/`http`/`urllib`/`requests`, `win32com`/`winreg`,
    `eval`/`exec`/`compile`/`__import__`, dunders, `os.environ`/`sys.modules`
    mutation, `'..'` traversal or writes/deletes outside the job workdir, shell
    metacharacters, `taskkill`/`Stop-Process`, and
    `CSTD_LICENSE_FILE`/`CST_LICENSE_FILE`/`LM_LICENSE_FILE`/`lmdown`/`lmremove`.
-   **`doc-only` Warnings**: Emits `"documented syntax, not yet live-verified"`
    on CLI `run_solver` `frequency_domain` (`-f`), `eigenmode` (`-e` /
    `EigenmodeSolver`), `integral_equation` (`-i` / `IESolver`), and
    `asymptotic` (`-a` / `AsymptoticSolver`), `EDAImport` (ODB++ / IPC-2581 VBA
    PCB import), plus feature-gated `FEST3D` and `SPARK3D` (versus live-verified
    Time Domain `--hide -m -r` / `Solver`, `FDSolver` VBA setup,
    `SimulationTask`, `cst.eda.pcb_api`, and `idemmp_*.exe`).

### 6. IdEM Headless Macromodeling Rules (`idem_*` & `AMD64\idemmp_*.exe`)

The 4 typed IdEM tools (`idem_fit`, `idem_passivity`, `idem_export_cir`,
`idem_check_accuracy`) wrap CST's headless `<install_root>\AMD64\idemmp_*.exe`
suite (`idemmp_dc.exe`, `idemmp_causality.exe`, `idemmp_fitting.exe`,
`idemmp_passivity.exe`, `idemmp_export.exe`, `idemmp_checkaccuracy.exe`):

1.  **Exit Code `0` or `1` + Non-Empty Output Verification**: Every
    `idemmp_*.exe` binary returns **exit code `1` on normal completion** and on
    `-help` (`-h` fails with `-1`). Always require `returncode in (0, 1)`
    **paired with a non-empty output file** (`.mod.h5`, `.cir`, `.sNp`, or
    accuracy report).
2.  **Mandatory `.mod.h5` Double Extension, `-DC 0` Default &
    `-orderMin/-orderStep/-orderMax` Triad**:
    `idemmp_fitting.exe -its <touchstone> -o <out.mod.h5>` (passing `-orderMin`
    / `-orderStep` / `-orderMax` together as a triad),
    `idemmp_passivity.exe -ih5 <in.mod.h5> -o <out.mod.h5>`, and
    `idemmp_export.exe` require HDF5 macromodel filenames ending in
    **`.mod.h5`** (plain `.h5` or `.mod` fails). Pass **`-DC 0`** to
    `idemmp_fitting.exe` and `idemmp_passivity.exe` unless physical 0 Hz
    S-parameter data is verified in the Touchstone file (or extrapolated via
    `idemmp_dc.exe`).
3.  **SPICE `.cir` Export (`-type 3`) & Horizontal-Whitespace `.ends`
    Sanitization**: `idemmp_export.exe -ih5 passive.mod.h5 -o model.cir -type 3`
    writes SPICE subcircuits (`-type 2` writes Touchstone;
    `idemmp_checkaccuracy.exe -its <ref.sNp> -ih5m <in.mod.h5> -r <report.txt>`
    checks accuracy), emitting a bare `.ends` trailer without the subcircuit
    name. Post-sanitize bare `.ends` lines to `.ends <subckt_name>` using
    horizontal whitespace **`[ \t]*` / `[ \t]+`** (`re.sub(r"^([ \t]*\.ends)(?:[
    \t]+(\S+))?[ \t]*$", rf"\1 {subckt_name}", text, flags=re.IGNORECASE |
    re.MULTILINE)`), **never `\s+`** (which consumes trailing newlines and
    corrupts adjacent statements).

## Core Python, VBA History, Archive & PCB Reference Patterns

### 1. Dynamic Bundled Python Environment & Parametric History List

Discover `<CST_ROOT>` dynamically via `CST_INSTALL_DIR`, `CST_STUDIO_DIR`, or
natural-sorted `C:\Program Files (x86)\CST Studio Suite*` /
`C:\Program Files\CST Studio Suite*`. Configure native DLL `PATH` and
`PYTHONPATH` **before** importing `cst.interface` (full parametric `Units` +
`Brick` example in Section 6 of
[cst_archive_and_results_api.md](references/cst_archive_and_results_api.md)):

```python
import os, sys
cst_root = os.environ["CST_INSTALL_DIR"]  # discovered dynamically; never hardcode release years
os.environ["PATH"] = (
    rf"{cst_root}\AMD64;{cst_root}\Opera\code\bin;"
    rf"{cst_root}\Opera\code\bin\Library\bin;{cst_root}\License Manager;" + os.environ.get("PATH", "")
)
sys.path.insert(0, rf"{cst_root}\AMD64\python_cst_libraries")
import cst.interface

de = cst.interface.DesignEnvironment.new()  # NEVER pass '--hide' (hangs TCP IPC!)
de.set_quiet_mode(True)
proj = de.new_mws()
proj.model3d.add_to_history("define params and brick", 'StoreDoubleParameter "trace_w", "0.28"\n...')
proj.save(r"C:\Temp\cst_job\microstrip.cst", include_results=False)
proj.close(); de.close()
```

-   **Parametric Database Picks**: Call `Pick.NextPickToDatabase "1"` before
    `Pick.PickFaceFromId` / `Pick.PickEdgeFromId` and reference `"xp(1)"`,
    `"yp(1)"`, `"zp(1)"` so topological edits survive `Rebuild`. Use
    `StoreParameter` / `StoreDoubleParameter` / `MakeSureParameterExists` and
    `RestoreDoubleParameter`.

### 2. Packed `.cst` Archive Binary Format (`DE\x03\x04`) & License-Free `cst.results`

Packed `.cst` files replace PKZIP signatures (`PK\x03\x04` / `PK\x01\x02`) with
custom **34-byte local headers (`DE\x03\x04`)** and **50-byte central directory
headers (`DE\x01\x02`)** followed by a standard `PK\x05\x06` EOCD record, so
Python's `zipfile.ZipFile` fails on packed `.cst` archives:

-   **34-byte local header (`<4sHHHIIIIIHH`)**: `magic = b"DE\x03\x04"`, `ver`,
    `flags`, `method` (`8` = raw DEFLATE, `0` = stored), `mtime`, **`extra_u32`
    (4-byte field after `mtime` absent in standard 30-byte PKZIP)**, `crc32`,
    `comp_size`, `uncomp_size`, `fname_len`, `extra_len`. Decompress payload
    bytes with `zlib.decompress(raw_comp, -15)`.
-   **Embedded streams**: `Model/3D/Model.mod` stores the full plain-text VBA
    history list; `Model/3D/Model.dib` stores a raw Windows DIB (`40`-byte
    `BITMAPINFOHEADER` without the 14-byte `'BM'` file header — prepend
    `struct.pack("<2sIHHI", b"BM", 14 + len(dib), 0, 0, 14 + header_size)` to
    write a valid `.bmp`).
-   **License-free `cst.results.ProjectFile`**: Read 0D/1D curves across
    parametric `run_id` sweeps without checking out a solver seat
    (`get_schematic()` reads Design Studio task curves):

```python
import cst.results

pf = cst.results.ProjectFile(r"C:\Temp\cst_job\microstrip.cst", allow_interactive=False)
res3d = pf.get_3d()
for run_id in res3d.get_run_ids("1D Results\\S-Parameters\\S1,1"):
  item = res3d.get_result_item("1D Results\\S-Parameters\\S1,1", run_id)
  freqs_ghz = item.get_xdata()
  s11_complex = item.get_ydata()
```

### 3. Local PBA Hex Mesh Groups, Face Ports, Lumped Elements & Field Monitors

Pass persistent mesh, port, RLC, and monitor blocks via
`proj.model3d.add_to_history(caption, vba_code)`. Wrap local mesh group
refinements (`With MeshSettings` -> `With .ItemMeshSettings ("group$<name>")`)
inside `MeshSettings.AdjustItemMeshSettingsStart` / `AdjustItemMeshSettingsEnd`
and assign solids with `"solid$component:shape"` (details in Sections 8–10 of
[vba_geometry_and_setup_api.md](references/vba_geometry_and_setup_api.md)):

```vb
With Mesh
  .MeshType "PBA"
  .SetCreator "High Frequency"
End With
With MeshSettings
  .SetMeshType "Hex"
  .StepsPerWaveNear "20"
  .StepsPerWaveFar "10"
End With

MeshSettings.AdjustItemMeshSettingsStart
Group.Add "meshgroup1", "mesh"
With MeshSettings
  With .ItemMeshSettings ("group$meshgroup1")
    .SetMeshType "Hex"
    .Set "dStepNear", "0.05", "0.05", "0.02"
    .Set "UseSameStepNearXYZ", 0
    .Set "VolumeRefinementStep", "0.05", "0.05", "0.02"
    .Set "VolumeRefinementType", "ABS_VALUE"
    .Set "Weight", 100
  End With
End With
Group.AddItem "solid$component1:trace_line", "meshgroup1"
MeshSettings.AdjustItemMeshSettingsEnd

Pick.PickEdgeFromId "component1:trace_line", "1", "1"
Pick.PickEdgeFromId "component1:gnd", "1", "1"
With DiscreteFacePort
  .Reset
  .PortNumber "1"
  .Type "SParameter"
  .Label "Port1"
  .Impedance "50.0"
  .SetP1 "True", "0.0", "0.0", "0.2"
  .SetP2 "True", "0.0", "0.0", "0.0"
  .CenterEdge "True"
  .Monitor "True"
  .Create
End With

Pick.PickEdgeFromId "component1:pad_a", "2", "2"
Pick.PickEdgeFromId "component1:pad_b", "4", "4"
With LumpedFaceElement
  .Reset
  .SetName "L_series1"
  .Folder "Folder1"
  .SetType "Inductor"
  .SetR "0.0"
  .SetL "1.5"
  .SetC "0.0"
  .SetP1 "True", "0.0", "5.0", "0.2"
  .SetP2 "True", "0.0", "5.0", "0.0"
  .Create
End With

With Monitor
  .Reset
  .Name "e-field (f=10)"
  .Dimension "Volume"
  .Domain "Frequency"
  .FieldType "Efield"
  .MonitorValue "10.0"
  .Create
End With
With Monitor
  .Reset
  .Name "h-field (f=10)"
  .Dimension "Volume"
  .Domain "Frequency"
  .FieldType "Hfield"
  .MonitorValue "10.0"
  .Create
End With
```

-   **2D Cutplanes & `Mix 3D Fields` Post-Processing**: Enable
    `Plot3DPlotsOn2DPlane "True"` for 2D cutplanes. Preloaded
    `2D and 3D Field Results / - Mix 3D fields` templates
    (`Post-Processing: Result Templates > Template Based Post-Processing`, e.g.
    `VecProd(e-field, h-field)`) are stored in `Model/3D/Model.rpp` &
    `Model.gdc` rather than a `With ...` history object—evaluate configured
    templates via `EvaluateResultTemplates` (`.rtp` `Define` scripts call
    `StoreTemplateSetting`), or mix 3D fields in post-processing VBA via
    `Result3D` (`.Load`, `.VectorProd`, `.Save`, `.AddToTree`; Section 10.3 of
    [vba_geometry_and_setup_api.md](references/vba_geometry_and_setup_api.md)).

### 4. 2D PCB Layout (`cst.eda.pcb_api`), Clockwise Void Winding (`res=5` Fix) & `Plot` Capture

-   **Enumerate full PCB geometry**: Always call `pcb.geo_items(all=True)` (or
    `pcb.geo_items(padstacks=True, traces=True, shapes=True)`) so copper shapes,
    traces, and padstacks are all loaded.
-   **Zero-argument `SegmentString` constructor**: Build 2D contours via
    `ss = g2d.SegmentString()` with `ss.append_line(p1, p2)` — passing a point
    list directly to `g2d.SegmentString([...])` raises `TypeError`.
-   **Clockwise void/cutout winding (`pcbimport` `res=5` fix)**: CST PCB Studio
    requires **outer copper contours counter-clockwise (`signed_area > 0`)** and
    **inner antipad/cutout voids clockwise (`signed_area < 0`)**. If a negative
    hole curve in `g2d.Shape(shell, holes)` has `signed_area > 0`, reverse its
    segment sequence and flip each arc direction flag (`1 - flag`) via
    `reverse_segs` before `pcb_api.import_pcb`, or `pcbimport_AMD64`
    (`layoutdb::create_etch`) fails with `Internal error (res=5)`.
-   **Deterministic 3D Viewport Image Export**: `Plot.ResetView` **does not
    exist** in CST VBA! Always restore a named camera (`"iso"`, `"top"`,
    `"front"`, `"left"`), hide the bounding box, zoom to structure, and export:

```vb
With Plot
  .RestoreView "iso"
  .DrawBox "False"
  .ZoomToStructure
  .ExportImage "C:\Temp\cst_job\iso_view.png", 1600, 1200
End With
```

## Bundled References & Scripts Index

### Reference Guides (`references/`)

<!-- mdformat off(keep compact GFM table rows) -->

| Reference File | Lines | Scope & Contents |
| :--- | :---: | :--- |
| [index.md](references/index.md) | 60 | Primary routing table across all 12 topic-focused CST Studio Suite reference guides |
| [cst_apps.json](references/cst_apps.json) + `cst_apps.schema.json` | 565 / 207 | Machine-readable 14-app Start Menu registry, 8 companion CLIs, `admin_detect_only` metadata, and JSON Schema |
| [cst_control_paths.json](references/cst_control_paths.json) + `cst_control_paths.schema.json` | 356 / 101 | 8 ranked workflow routes (`3d_time_domain_simulation` through `live_session_read_only_and_archive_inspection`) and JSON Schema |
| [vba_geometry_and_setup_api.md](references/vba_geometry_and_setup_api.md) | 783 | Hand-authored VBA 3D geometry, `Pick`, PBA local `ItemMeshSettings`, ports, lumped elements, monitors, and solvers |
| [cst_eda_pcb_api.md](references/cst_eda_pcb_api.md) | 361 | Hand-authored `cst.eda.pcb_api` stackup, padstack, trace, CW void winding (`res=5` guard), `import_pcb`, and `add_RLC_Touchstone` |
| [cst_archive_and_results_api.md](references/cst_archive_and_results_api.md) | 454 | Packed `DE\x03\x04` 34-byte `.cst` binary layout, `Model.dib` BMP reconstruction, `cst.results.ProjectFile`, 14-app table, and script index |

<!-- mdformat on -->

### Automation & MCP Scripts (`scripts/`)

<!-- mdformat off(keep compact GFM table rows) -->

| Stage | Bundled Scripts | Role |
| :--- | :--- | :--- |
| **`00_api_catalog` & Setup** | [query_cst_api.py](scripts/query_cst_api.py), `cst_api_catalog.json.gz`, `setup_cst_mcp.py` | `< 0.2 s` searcher over `12,700+` Schema 1.4 CST APIs (12 layers, 9 solvers) and `--check`/`--install`/`--register-mcp` CLI |
| **`mcp/` Server & Guards** | `launch_cst_simulation_mcp.py`, `stdlib_mcp.py`, `server.py`, `typed_tools.py`, `solvers_and_models.py`, `hosts.py`, `jobs.py`, `session.py`, `script_guard.py`, `app_registry.py`, `knowledge.py`, `parsers.py`, `typed_parsers.py` | Dual-transport 30-tool `cst-simulation` MCP server, Windows host router, `WM_CLOSE` handler, `.cst_mcp_token` jobs, read-only SHA-256 session guard, `64 KB` `script_guard`, 14-app registry, and parsers |
| **`01_launch`..`07_archive`** | [cst_session_manager.py](scripts/01_launch_session/cst_session_manager.py), [cst_readonly_inspector.py](scripts/01_launch_session/cst_readonly_inspector.py), [cst_geometry_builder.py](scripts/02_geometry/cst_geometry_builder.py), [cst_pcb_layout_builder.py](scripts/02_geometry/cst_pcb_layout_builder.py), [cst_setup_configurator.py](scripts/03_setup/cst_setup_configurator.py), [cst_solver_runner.py](scripts/04_solve/cst_solver_runner.py), [cst_result_exporter.py](scripts/05_export/cst_result_exporter.py), [cst_view_capturer.py](scripts/06_capture/cst_view_capturer.py), [cst_project_archiver.py](scripts/07_archive/cst_project_archiver.py) | Standalone `DesignEnvironment` session, `DE\x03\x04` inspector, 3D VBA & `cst.eda.pcb_api` builders, PBA mesh/port/monitor setup, solver runner, Touchstone exporter, `Plot.RestoreView` capturer, and archiver |

<!-- mdformat on -->
