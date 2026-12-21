---
name: gemcad-autodesk
description: >-
  Mechanical design, 2D/3D CAD, CAM, BIM, robotics, and FEA in Autodesk Fusion
  (Windows & macOS), Autodesk Inventor Professional, AutoCAD & Verticals
  (Mechanical, Electrical, Civil 3D, LT), Revit, Vault, DWG TrueView, and
  Autodesk Product Help MCP via GemCAD. Use for mechanical/product design,
  CNC/3D printing, architectural/layout 2D CAD, BIM, or drawing tasks in
  Autodesk tools: robot, actuator, enclosure, bracket, fixture, sheet metal,
  CAM, parameter sweep, interference, B-Rep, BOM, 2D drawing, floorplan, DXF,
  DWG, STEP, live session, iLogic, accoreconsole, adsk.fusion, adsk.cam, .ipt,
  .iam, .idw, .f3d, .dwg, .rvt, .ifc. Don't use if open-source Linux CAD
  explicitly requested.
metadata:
  publisher: google
---

# Autodesk Suite Skill (`gemcad-autodesk`)


Use the 12 `autodesk_*` MCP tools (plus `revit_or_bim360_inspect` for BIM/IFC)
to drive the core Autodesk CAD/CAM/BIM ecosystem across **Windows and macOS**:

-   **Autodesk Fusion** (`Fusion360.exe` / `Autodesk Fusion.app`, Windows **and
    macOS**) via Fusion's built-in local MCP HTTP server (`127.0.0.1:27182/mcp`)
    for `adsk.core`, `adsk.fusion`, and `adsk.cam`.
-   **Autodesk Inventor Professional** (`Inventor.exe`, Windows) via GemCAD's
    STA COM worker daemon (`autodesk_pool_daemon.py`, `Inventor.Application`).
-   **Autodesk AutoCAD & Verticals** (`accoreconsole.exe`, `acad.exe`,
    Mechanical, Electrical, Architecture, Civil 3D, AutoCAD LT diagnostics, and
    DWG TrueView).
-   **Autodesk Revit & BIM / IFC** (`revit_or_bim360_inspect` for `.ifc`,
    `.rvt`, `.rfa`, `.nwd`, `.nwc`: local inspection plus real batch export via
    Windows Revit [`pyrevit`, `BatchRvt`, or native Revit journal + compiled C#
    `IExternalCommand`], Navisworks Manage/Simulate `FileToolsTaskRunner.exe`,
    or explicit opt-in `backend="aps"` Model Derivative translation).
-   **Autodesk Product Help MCP** (public, zero-auth live docs across 110+
    Autodesk products and APS via `autodesk_execute_fusion_mcp` with
    `action="query_help_mcp"` or `action="list_help_products"`).

## 1. Zero Terminal Poking & Tool Discovery

-   **Never** run `tasklist`, `Get-Process`, `dir`, or `reg query` to hunt for
    `Fusion360.exe`, `Inventor.exe`, `acad.exe`, or `Revit.exe`.
-   Always call `autodesk_list_windows_sessions_and_projects()` or
    `autodesk_entitlement_audit()` first.
-   **macOS Fusion Users:** Fusion's local MCP (`127.0.0.1:27182/mcp`) works
    natively on macOS with zero Windows machine required. Check local Fusion MCP
    first before asking for a Windows host.
-   When the user asks for **Fusion**, **Inventor**, **AutoCAD**, or **Revit**
    (`.f3d` / `.ipt` / `.iam` / `.idw` / `.dwg` / `.rvt`), drive `autodesk_*`
    (or `revit_or_bim360_inspect`) — never silently substitute open-source
    `ezdxf` or Build123d unless the user confirms they have no Autodesk install.

## 2. Licensing, Local MCP Setup & Product Help Docs

-   **Autodesk Fusion Local MCP (`127.0.0.1:27182/mcp`, Win & macOS):**
    -   Enable in Fusion via **Preferences > General > API > Fusion MCP Server
        (runs locally on this device)**, or call
        `autodesk_entitlement_audit(configure_fusion_mcp=True)` to set
        `<MCPServerEnabled Value="1"/>` in `NMachineSpecificOptions.xml`
        (automatically finds per-user
        `Options/<hash>/NMachineSpecificOptions.xml` on Windows and macOS and
        reads custom `<MCPServerPort>` values).
    -   `FusionMCPClient` negotiates tools dynamically via `tools/list`, reuses
        `Mcp-Session-Id`, and handles `NsMCP10` chunked-framing quirks.
-   **Live Official API Docs (110+ Products, Zero Auth):**
    -   Call `autodesk_execute_fusion_mcp(action="query_help_mcp",
        product_code="fusion"|"inventor"|"autocad"|"revit"|"civil3d",
        search_query="...")` (or `action="list_help_products"`) to verify exact
        Autodesk API signatures before writing complex scripts.
    -   Official Autodesk MCP preview hub:
        `https://help.autodesk.com/view/ADSKMCP`.


## 3. Core 12-Tool Workflow

1.  `autodesk_session_info` / `autodesk_entitlement_audit` — Verify Fusion MCP
    (`:27182`), STA worker pool (`18816..18819` / `8816..8819`), installed
    Fusion/Inventor/AutoCAD/Civil 3D/Revit/DWG TrueView binaries, and discovered
    Fusion MCP tools.
2.  `autodesk_list_windows_sessions_and_projects` /
    `autodesk_attach_or_open_project` — Discover running sessions and native
    files. Edit writable open documents in-place (`attach_live`); clone
    read-only Vault files into `working_copy`.
3.  `autodesk_new_or_open_document` / `autodesk_execute_fusion_mcp` /
    `autodesk_execute_inventor_com` / `autodesk_execute_autocad_script`:
    -   **Fusion:** Execute `adsk.core` / `adsk.fusion` / `adsk.cam` scripts
        (non-blocking `messageBox`/`inputBox`/`selectEntity` guards applied),
        `action="inspect"`, `action="undo"|"redo"`, `action="list_tools"`, or
        `action="query_help_mcp"`.
    -   **Inventor:** Execute Python COM scripts inside the Windows STA worker
        (`inv_app`, `doc`, `comp_def`, `tg`, `uom`, `params`, `user_params`
        pre-bound; `.Quit()`/`taskkill` blocked while protecting live sessions).
    -   **AutoCAD & Verticals:** Run headless `accoreconsole.exe` scripts (pass
        `input_dwg_path` for `/i` edits on existing `.dwg` files) or attach to a
        live open drawing via `execution_mode="com"` (`AutoCAD.Application`).
        AutoCAD LT lacks `accoreconsole.exe`/COM and surfaces explicit guidance.
4.  `autodesk_optimize_parameters` / `autodesk_inspect_brep_and_dfm` — Sweep
    Fusion `userParameters` or Inventor `Parameters` preserving exact parameter
    name casing and units (mm, in, deg, unitless), and inspect full multi-body /
    assembly B-Rep metrology (`volume_mm3`, `surface_area_mm2`, `mass_g`,
    `bounding_box_mm`, `components`, `timeline_errors`, `parameters`) directly
    synced to `gemcad_query_model_db`.
5.  `autodesk_control_viewport_and_render` / `autodesk_export_release_package` —
    Capture live Fusion or Inventor shaded viewport PNGs and export native
    ISO-10303 `.STEP` (+ optional `include_stl=True`) with SHA-256
    `release_manifest.json` for `gemcad_check_step`, `gemcad_viewer_open`, or
    downstream commercial FEA/CFD.

## 4. Product-Specific API Gotchas (Avoid Common LLM Traps)

-   **Internal Length Unit is CENTIMETERS (`cm`) in Both Fusion AND Inventor:**
    -   *Symptom:* Parts come out 10x too large or 10x too small when passing
        raw millimeters into `Point3D.create(...)` or `createByReal(...)`.
    -   *Rule (Fusion):* Always pass dimensioned values with
        `adsk.core.ValueInput.createByString("25 mm")` or divide mm by `10.0`
        for `Point3D.create(x_mm / 10.0, y_mm / 10.0, z_mm / 10.0)`.
    -   *Rule (Inventor):* Convert coordinates to cm (`mm / 10.0`) for
        `tg.CreatePoint2d(...)` / `tg.CreatePoint(...)` and pass string
        expressions (`"25 mm"`) to `UserParameters.AddByExpression(...)`.
-   **Parametric-by-Default & Mixed-Case Parameters:**
    -   In Fusion, ensure
        `design.designType = adsk.fusion.DesignTypes.ParametricDesignType` and
        register primary dimensions via `design.userParameters.add(name,
        adsk.core.ValueInput.createByString("10 mm"), "mm", "")`.
    -   `autodesk_optimize_parameters` preserves exact casing and existing units
        (unitless counts stay unitless; angles stay `deg`; lengths keep
        `mm`/`in`).
-   **Fusion `messageBox` / Modal UI Blocking:**
    -   Never call `ui.messageBox`, `ui.inputBox`, or `ui.selectEntity` in
        automated scripts; print JSON summaries instead
        (`autodesk_execute_fusion_mcp` patches them to non-blocking
        automatically).
-   **AutoCAD Headless `accoreconsole.exe` Scripting:**
    -   Start batch `.scr` scripts with `FILEDIA 0` and `CMDDIA 0` (or use
        command-line `-` variants like `-LAYER`, `-EXPORT`, `DXFOUT`), check
        `INSUNITS`, and avoid interactive dialog commands that stall console
        execution.
-   **Revit API & Real BIM Batch Export (`revit_or_bim360_inspect`):**
    -   Internal length unit is **decimal feet**
        (`UnitUtils.ConvertToInternalUnits` with `UnitTypeId`). Wrap model edits
        and `IFCExportOptions` exports in a `Transaction` and use quick filters
        (`OfCategory`, `OfClass`) on `FilteredElementCollector`.
    -   Run real exports with `revit_or_bim360_inspect(file_path=...,
        action="export_journal"|"export",
        export_format="ifc"|"dwg"|"dxf"|"nwc"|"nwd", ifc_version="IFC4",
        backend="auto"|"revit"|"navisworks"|"aps", async_mode=True|False)` and
        poll/cancel via `action="status"|"cancel", job_id=...`. `backend="auto"`
        uses local/paired Windows desktop Revit or Navisworks and never
        auto-uploads files to Autodesk cloud; pass `backend="aps"` explicitly
        only for non-confidential cloud translation.
    -   *Verified Gotcha (Revit 2025 .NET 8):* `DXFExportOptions` does not
        expose `MergedViews` (only `DWGExportOptions` does), and Dynamo
        `CPython3` (Python.NET 2.5 on .NET 8) throws `Constructor on type
        'System.Reflection.Emit.RuntimeTypeBuilder' not found` on
        `uiapp.DialogBoxShowing += ...` — guard or use `PythonNet3` / `pyrevit`
        (IronPython) / compiled C# `IExternalApplication` (Evidence: Autodesk
        Revit 2025 API Product Help MCP).
    -   *Verified Gotcha (Revit 2027 `.NET 10` & headless batch export):* Revit
        2027 targets `net10.0` (verified in `RevitAPI.runtimeconfig.json`,
        requiring `.NET 10+ SDK`), removes `IFCExportOptions.SpaceBoundaries`
        (use `opts.AddOption("SpaceBoundaryLevel", "1")`), skips
        `Jrn.RibbonEvent` external commands on the zero-document Home screen
        (use `IExternalApplication` + `ApplicationInitialized`), and raises
        modal `FailuresProcessing` upgrade warnings when opening older `.rvt`
        files that `DialogBoxShowing` does not intercept (subscribe to
        `ControlledApplication.FailuresProcessing` and call `DeleteWarning`).
        (Evidence: live Revit 2027.4 headless export of
        `rac_basic_sample_project.rvt` -> 13.85 MB IFC4 on Windows 11).
-   **Verification Status (`unverified_experimental`):**
    -   Hermetic mock Fusion MCP / Inventor STA COM / AutoCAD / Help MCP /
        `model_db` integration tests run in CI; live licensed desktop validation
        uses `autodesk_live_smoke.py --products=all` (`:autodesk_live_smoke`).
