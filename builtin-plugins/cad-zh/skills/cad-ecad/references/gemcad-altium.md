---
name: gemcad-altium
description: >-
  PCB schematic/layout project inspection, safe working-copy DelphiScript /
  OutJob exports (STEP, Gerber, IPC-2581, BOM CSV, PDF schematics), and strict
  real headless LTspice (-b) analog circuit simulation in Altium Designer and
  LTspice via GemCAD. Use for Altium Designer or LTspice tasks: .PrjPcb,
  .SchDoc, .PcbDoc, .OutJob, .PrjScr, DelphiScript, Altium BOM, .asc, LTspice
  batch simulation, .meas parsing, .raw waveform analysis. Don't use if Cadence
  Allegro or KiCad/Ngspice is explicitly requested.
metadata:
  publisher: google
---

# Altium Designer + LTspice ECAD & Analog SPICE Co-Pilot


The `altium` adapter (gated behind the `altium_designer` feature flag, enabled
by default) provides 6 MCP tools for local `.PrjPcb` / `.DbLib` / BOM inspection
(with optional headless Linux Altium-to-KiCad conversion), safe working-copy
Altium Designer (`X2.EXE`) DelphiScript / `.OutJob` exports over the Windows
bridge, a lean persistent `Dispatcher.pas` live bridge, and strict real headless
LTspice (`-b`) analog SPICE simulation.

--------------------------------------------------------------------------------

## 1. Non-Destructive Working-Copy, Managed-PLM & Strict Real Solver Rules

-   **Zero Terminal Poking**: Never run `tasklist`, `Get-Process`, `dir`, or
    ad-hoc shell commands to hunt for `X2.EXE` or `LTspice.exe`. Always call
    `altium_session_info` and `altium_entitlement_audit` first.
-   **Managed PLM / Altium 365 / `.DbLib` Safety**:
    -   Always check `altium_entitlement_audit(project_path=...)` or
        `altium_inspect_project_and_bom(project_path=...)` to inspect
        `managed_environment` (Altium 365 / Vault, ENOVIA / 3DEXPERIENCE PLM,
        `.DbLib`/`.SVNDbLib` schemas with redacted credentials, SVN/Git, and
        read-only/lock markers).
    -   Reuse discovered `.DbLib`/`.SVNDbLib` tables and MPN/footprint mappings
        read-only rather than inventing unmanaged footprints.
    -   `altium_live_command` blocks mutating verbs (`move_component`,
        `rotate_component`, `set_component_parameter`, `save_document`) on
        managed projects by default (`allow_managed_edit=False`) and takes an
        automatic pre-edit backup snapshot (`backup_before_edit=True`) before
        mutating local boards.
-   **Working-Copy Sandbox for Batch Exports (`mode="working_copy"`)**:
    -   `altium_run_script_and_export` clones the project into
        `C:\cad_pool\gemcad_sandboxes\altium_export_*` before launching
        `X2.EXE -RScriptingSystem:RunScript(...)` so the engineer's original
        project directory is never mutated in place.
    -   Use `mode="dry_run"` when you want to generate and inspect the exact
        DelphiScript (`.pas`), `.PrjScr`, and `X2.EXE` CLI argument locally
        before running on Windows.
-   **Headless Linux Read Path (`headless_convert_to_kicad=True`)**:
    -   When inspecting an Altium project on Linux without a Windows Altium
        seat, pass `headless_convert_to_kicad=True` to
        `altium_inspect_project_and_bom` to convert
        `.PrjPcb`/`.SchDoc`/`.PcbDoc` into KiCad + 3D STEP artifacts (via
        `kicad-cli pcb import --format altium` or a prebuilt converter) for
        `gemcad_viewer_open` and `gemcad_query_model_db(adapter="altium")`.
-   **Windows Bridge Reconnect (`needs_ssh_reconnect`)**:
    -   If `altium_session_info`, `altium_run_script_and_export`,
        `altium_live_command`, or Windows `ltspice_run_simulation` returns
        `status="needs_ssh_reconnect"`, surface the exact reconnect instructions
        from `gemcad_setup(adapter="altium")` and never silently switch to
        another ECAD/SPICE suite unless the user explicitly requests
-   **Strict Real Solver Passthrough (`STRICT_REAL_SOLVE = True`)**:
    -   `ltspice_run_simulation` ONLY executes a real LTspice binary
        (`LTspice.exe`, `XVIIx64.exe`, native Linux wrapper, or Wine) in `-b`
        batch mode and parses genuine `.log` and `.raw` outputs. If no LTspice
        binary is available locally or via the Windows bridge, it returns
        `status="solver_unavailable"` rather than synthesizing numbers.

--------------------------------------------------------------------------------

## 2. Feature Flag Controls

The `altium_designer` feature flag defaults to `True`. You can also explicitly
toggle it via:

-   Environment variable: `GEMCAD_FEATURES=altium` (or `altium_designer` /
    `ltspice` / `all_multicad`)
-   Persistent config: `gemcad_mcp_server --set_features=altium_designer`

--------------------------------------------------------------------------------

## 3. All 6 `altium_*` / `ltspice_*` MCP Tools

1.  **`altium_session_info(probe_remote=True)`**:
    -   Probes local and paired Windows installations for Altium Designer
        (`X2.EXE`), LTspice (`LTspice.exe` / `XVIIx64.exe` / Wine / native
        Linux), active desktop sessions, live `Dispatcher.pas` / `eda-agent` IPC
        status, and headless Linux converter availability.
2.  **`altium_entitlement_audit(project_path="", probe_remote=True)`**:
    -   Audits Altium license configuration (`ALTIUM_LICENSE_SERVER`,
        `AD_LICENSE_SERVER`, `.alf` standalone licenses), project read-only /
        lock / VCS / managed-PLM guards, and LTspice binary availability.
3.  **`altium_inspect_project_and_bom(project_path,
    include_existing_exports=True, max_bom_rows=200,
    headless_convert_to_kicad=False, allow_blaze_converter=False)`**:
    -   Parses Altium `.PrjPcb` INI-format project files locally, inspects
        read-only `.DbLib`/`.SVNDbLib` schemas (with credential redaction) and
        managed PLM/Altium 365 metadata, scans existing BOM/netlist/STEP/Gerber/
        IPC-2581/PDF exports, and optionally runs headless Altium-to-KiCad
        conversion for zero-license Linux inspection.
4.  **`altium_run_script_and_export(project_path, export_formats=("step",
    "bom_csv"), outjob_path="", delphiscript_code="",
    delphiscript_entry="RunGemCadExport", output_dir="", mode="working_copy",
    timeout_s=300.0)`**:
    -   Generates or accepts Altium DelphiScript (`.pas`) + `.PrjScr` wrapper
        and executes on a safe Windows working copy to export ISO-10303 `.STEP`,
        Gerbers, IPC-2581, BOM CSV, and/or PDF schematics with SHA-256 digests.
5.  **`altium_live_command(action, params=None, project_path="", ipc_dir="",
    mode="live", backup_before_edit=True, allow_managed_edit=False,
    timeout_s=30.0)`**:
    -   Drives the persistent DelphiScript dispatcher
        (`gemcad_altium_dispatcher.pas`) inside an active Altium window via
        atomic `KEY=VALUE` `.ini` -> `.json` file IPC (`install_dispatcher`,
        `status`, `ping`, `get_session_state`, `list_documents`,
        `list_components`, `list_nets`, `list_rules`, `get_board_info`,
        `cross_probe_select`, `run_drc`, `export_step`, `export_bom`,
        `export_ipc2581`, and guarded `move_component` / `rotate_component` /
        `set_component_parameter` / `save_document`).
6.  **`ltspice_run_simulation(netlist_or_schematic="", input_path="",
    analysis_label="sim", execution_target="auto", timeout_s=120.0,
    ascii_raw=True)`**:
    -   Runs headless LTspice (`-b` / `-b -ascii`) locally or via the Windows
        bridge, parses `.log` `.meas` directives (scalar and complex dB/phase,
        plus failed measurement detection and warnings/errors), and summarizes
        `.raw` waveforms (both ASCII `Values:` and Binary `Binary:` formats,
        including UTF-16LE headers).

--------------------------------------------------------------------------------

## 4. Verified Gotchas (Altium Designer AD26 DelphiScript)

-   **PCB Primitive Iteration Handle Type (`IPCB_Primitive` vs
    `IPCB_ObjectHandle`)**:
    -   **Trap**: Declaring a spatial/board iterator loop variable as
        `IPCB_ObjectHandle` causes AD26 DelphiScript compilation/runtime type
        errors when iterating pads, tracks, vias, or 3D bodies.
    -   **Verified Fix**: Declare iterator variables as `IPCB_Primitive`
        (verified on Altium Designer AD26 `26.11.1` `X2.EXE`).
-   **Closing Opened Projects (`Client.CloseDocument` vs
    `WS.DM_CloseProject`)**:
    -   **Trap**: Calling `WS.DM_CloseProject(...)` fails in AD26 DelphiScript
        because `DM_CloseProject` is not exposed on `IWorkspace`.
    -   **Verified Fix**: Close the opened `.PrjPcb` cleanly via
        `Client.CloseDocument(Client.GetDocumentByPath(PrjPath))` (verified on
        Altium Designer AD26 `26.11.1` `X2.EXE`).
