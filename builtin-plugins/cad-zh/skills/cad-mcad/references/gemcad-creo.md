---
name: gemcad-creo
description: >-
  Mechanical design, CAD, robotics, FEA, and PDM in PTC Creo Parametric 10.0,
  Creo Simulate, and Windchill on Windows via GemCAD. Use for mechanical/product
  design, datacenter/robotics, thermal, or structural tasks (explicitly or
  implicitly in Creo): robot, actuator, motor, gearbox, mechanism, housing,
  chassis, rackmount, sled, tray, heatsink, coldplate, sheet metal, injection
  mold, draft, ribs, bosses, GD&T, clearance, interference, family table, FEA,
  stress, modal, thermal, drop, BOM, drawing, STEP, PLM, live session,
  Pro/ENGINEER, Pro/E, Mechanica, pfcls, .prt, .asm, .drw, .prt.1, .asm.1. Don't
  use if open-source Linux CAD explicitly requested.
metadata:
  publisher: google
---

# PTC Creo Parametric 10.0 + Creo Simulate Co-Pilot


The `creo` adapter connects directly to **PTC Creo Parametric 10.0**
(`parametric.exe` / `xtop.exe`) and **Creo Simulate** (`msengine.exe`) via PTC's
native STA COM API (`pfcls.CCpfcAsyncConnection` / `pfclscom.exe`) on your local
or paired Windows workstation (`127.0.0.1:18796..18799`).


--------------------------------------------------------------------------------

## 1. Zero-Poking, Numeric Versioning & Windchill Safety Rules

-   **Zero Terminal Poking**: Never run `tasklist`, `Get-Process`, `dir`, or
    `reg query` to hunt for `xtop.exe`, `parametric.exe`, or `pfcls`. Always
    call `creo_list_windows_sessions_and_projects`,
    `creo_windchill_and_storage_status`, `creo_entitlement_audit`, or
    `gemcad_status(adapter="creo")`.
-   **PTC Creo Numeric Versioning (`.prt.1`, `.prt.2`, ..., `.prt.<N>`)**:
    -   Every `Save()` writes a new numeric suffix (`bracket.prt.1` -> `.2`).
    -   Resolve the highest `<N>` via
        `creo_list_windows_sessions_and_projects(scan_directory=...)` or
        `creo_windchill_and_storage_status(windows_path=...)`, and pass
        canonical names (`bracket.prt`) to `dispatch_pfcls("ModelDescriptor")`
        so Creo loads the latest numeric revision.
-   **PTC Windchill & Read-Only Cache Guard**:
    -   Files inside Windchill local workspaces (`.wf` cache / `PTC_WF_ROOT`) or
        Checked-In files in `C:\CreoWork` carry `FILE_ATTRIBUTE_READONLY`.
    -   **NEVER** strip `FILE_ATTRIBUTE_READONLY` or edit `.wf` cache files in
        place! Default to
        `creo_attach_or_open_project(mode="working_copy", ...)` to stage a clean
        copy in `C:\cad_pool\gemcad_sandboxes\creo_*`.
-   **Live Desktop Session Safety (`attach_live`)**:
    -   In `attach_live`, `protect_user_session` is `True`: `.End()`,
        `EraseNotDisplayed()`, and process termination are strictly blocked.
    -   When a visible desktop `xtop.exe` is running, the worker prefers live
        attachment instead of spawning a hidden headless `xtop.exe`.
        `creo_list_windows_sessions_and_projects` surfaces visible and headless
        (`is_headless=True`) PIDs, `sta_busy`, `sta_busy_seconds`, and
        `blocking_dialogs`.
-   **Non-Blocking Headless & Background Execution**:
    -   For long regenerations or large assembly STEP exports, use
        `mode="headless"` and/or `background=True` so interactive desktop GUI
        work is not blocked; poll completion and inspect `trail_tail`.
-   **Windows Bridge Reconnect (`needs_ssh_reconnect`)**:
    -   Surface reconnect instructions from `gemcad_setup(adapter="creo")` and
        never silently fall back to open-source

--------------------------------------------------------------------------------

## 2. VB API COM Registration & License Diagnostics

-   Run `creo_entitlement_audit(probe_flexnet=True)` to verify:
    1.  `installed == True` (`parametric.exe` found)
    2.  `pfcls_com_registered == True` (if `False`, run `"C:\Program
        Files\PTC\Creo 10.0.0.0\Parametric\bin\vb_api_register.bat"` or
        `pfclscom.exe ./regserver` with a leading dot as Administrator to
        register `pfclscom.exe` and configure `PRO_COMM_MSG_EXE` / `nmsd.exe`)
    3.  `license_status.reachable == True` on your configured
        `PTC_D_LICENSE_FILE` FlexNet server.


--------------------------------------------------------------------------------

## 3. All 16 `creo_*` MCP Tools (+ 3 Hub Tools)

-   **Hub Control (3)**: `gemcad_status(adapter="creo")`,
    `gemcad_setup(adapter="creo")`, `gemcad_session(adapter="creo",
    action="info"|"release"|"switch_backend"|"ensure_tunnel"|"reload_tools")`.
-   **Sessions, Numeric Versions, Windchill & PLM Release (4)**:
    -   `creo_list_windows_sessions_and_projects`: Lists `xtop.exe` /
        `parametric.exe` / `msengine.exe` and deduplicates `.prt.<N>` /
        `.asm.<N>` / `.drw.<N>` to highest `<N>`.
    -   `creo_attach_or_open_project`: `attach_live`, `working_copy`, `in_place`
        (guarded against `.wf` & `FILE_ATTRIBUTE_READONLY`), or `detach`.
    -   `creo_windchill_and_storage_status`: Audits `FILE_ATTRIBUTE_READONLY`,
        `C:\CreoWork`, Windchill `.wf` cache, `#UGC:` headers, and versions.
    -   `creo_export_release_package`: Saves native Creo model (`#UGC:`
        verified) + ISO-10303 `.STEP` + `release_manifest.json` for Windchill
        and PLM releases.
-   **Stateful VB API COM Modeling, Metrology & Creo Simulate FEA (12)**:
    -   `creo_session_info`, `creo_entitlement_audit`,
        `creo_new_or_open_document` (supports `activate_only=True`),
        `creo_execute_cad_python` (injects `async_conn`, `creo_session`,
        `active_model`, `work_dir`, `dispatch_pfcls`),
        `creo_set_and_verify_material`, `creo_inspect_brep_and_dfm`
        (`GetMassProperty`, `EvalOutline`, `ListFeaturesByType`),
        `creo_optimize_parameters` (`IpfcParameter` + `Regenerate(None)`),
        `creo_run_simulate_fea` (native `msengine.exe` `static`/`modal`/
        `buckling`/`thermal`, `STRICT_REAL_SOLVE = True`),
        `creo_control_viewport`, `creo_render_inspection_pack` (4-view PNGs),
        `creo_drawing_and_bom`, `creo_save_and_extract_dossier`.

--------------------------------------------------------------------------------

## 4. Essential PTC Creo VB API & CAE Rules

1.  **Thin Native `pfcls` COM & `msengine.exe` Passthrough Only**: Never write
    custom Python FEM solvers or synthetic mass/stress numbers. If Creo or
    `msengine.exe` is unavailable, surface the exact `capability_unavailable`
    payload.
2.  **Regenerate & Verify `#UGC:` Containers**: Call
    `active_model.Regenerate(None)` after parametric updates, inspect renders
    via `creo_render_inspection_pack()` + `read_file`, and verify `#UGC:`
    headers via `creo_export_release_package()`.
3.  **Coupled Constraints, Class-A Preservation & FEA Sanity Checks**: Propagate
    dimensional and tolerance changes across all coupled mating, symmetric, and
    shared-tooling parts; preserve frozen reference datums and Class-A cosmetic
    surfaces unless explicitly authorized; and sanity-check Creo Simulate
    structural and thermal results against first-principles physical bounds and
    monotonicity before reporting.

--------------------------------------------------------------------------------

## 5. Creo 10 Zero-Hang, Modal Watchdog & `pfcls` COM Guardrails

1.  **Bounded Timeouts & Automatic Modal-Stall Recovery**:
    -   `creo_execute_cad_python` enforces a bounded default `60s` timeout
        (`timeout_s`, capped at `3540s`) and a `15s` modal stall watchdog
        (`modal_stall_timeout_s`, `auto_cancel_stuck_dialogs=True`).
    -   On blocking dialogs, the worker safely dismisses non-destructive modals
        via Cancel/Quit/Abort/Close (never Save/Delete/Yes/Overwrite) and
        returns `blocking_dialogs` and `trail_tail`. Before retrying on
        `in_progress`, `creo_worker_busy_modal_blocked`, or
        `creo_modal_dialog_timeout`, inspect `blocking_dialogs`,
        `sta_busy_seconds`, and `trail_tail` to distinguish active regeneration
        (where `trail_tail` continues advancing — keep polling rather than
        retrying) from a true modal-dialog stall.
2.  **Safe `RunMacro` & Dashboard Hygiene**:
    -   Pass a short `timeout_s` (`15`–`30s`) for `RunMacro(...)` or interactive
        dashboards; clear `creo_session.CurrentSelectionBuffer.Clear()` before
        selection macros; pair every dashboard macro with `Done`/`Quit` cancel
        fallbacks.
3.  **Creo 10 `pfcls` COM ProgIDs, Enums & Modeling Patterns**:
    -   Instantiate Creo COM classes via `dispatch_pfcls("<ClassName>")` (Creo
        10 registers `pfcls.pfc*` and `pfcls.Mpfc*`, e.g.,
        `dispatch_pfcls("ModelDescriptor")`, `dispatch_pfcls("MpfcSelect")`).
    -   Prefer late-bound `dispatch_pfcls(...)` /
        `win32com.client.dynamic.Dispatch` over `gencache.EnsureDispatch` to
        avoid stale `gen_py` `0x80010105` crashes; verify model items are
        non-`None` before `CreateModelItemSelection`.
    -   Verified `EpfcModelItemType` integers: `0` = `ITEM_FEATURE`, `10` =
        `ITEM_DIMENSION`, `36` = `ITEM_BODY`.
    -   Avoid `StartJLinkApplication` against live desktop sessions unless
        configured. For flush split-face regions, prefer `ProCmdBodySplit` /
        surface-split over zero-thickness overlaps.
4.  **Clean Creo Modeling Conventions**:
    -   **Editable, Human-Maintainable Feature Trees**: Register key structural
        dimensions as named Creo parameters and strong driving dimensions (over
        weak dimensions), anchor sketches to `FRONT`/`TOP`/`RIGHT` or stable
        existing faces/axes rather than redundant offset datum planes, and keep
        sheet-metal wall, bend, and relief dimensioning cleanly constrained so
        engineers can edit the tree natively without regeneration flips.

### 5b. Preloaded Creo 10 COM Helpers & Verified VB API Cheat Sheet

Preloaded in every `creo_execute_cad_python` script (with `<1 ms` AST preflight
linting):

-   **`creo_iter(seq)`**: Safely converts COM sequences via
    `[seq.Item(i) for i in range(seq.Count)]`. **Never** slice a COM sequence
    (`seq[:10]`) or call `.Get(i)`.
-   **`creo_open_or_import(path, model_type=None)`**: Strips numeric `.N`
    suffixes before `CreateFromFileName` + `RetrieveModel`, and routes
    `.stp`/`.step`/`.igs`/`.iges`/`.x_t`/`.x_b` to `ImportNewModel` (never pass
    `.step` or `.prt.1` to `CreateFromFileName`).
-   **`creo_get_or_create_assembly(name)`**: Reuses an existing in-session
    assembly or creates one via `CreateAssembly(name)` without `XToolkitFound`.
-   **`creo_list_features(model=None)`**: Returns `creo_iter(mdl.ListItems(0))`
    (never pass `None` or `-1` to `ListFeaturesByType`).

#### Verified Creo 10 `pfcls` COM Gotchas

-   **Non-Creatable Value & Sequence Classes**: `IntSeq`, `UVParams`, `Point2D`,
    `Point3D`, `Vector3D`, and `Matrix3D` return ready instances from
    `dispatch_pfcls('<Class>')` (no `.Create()`; populate via `.Set`/`.Append`).
    Construct `ComponentPath`/`Selection`/`SelectionPair` via
    `dispatch_pfcls('MpfcAssembly')` / `dispatch_pfcls('MpfcSelect')`, or read
    `interference.Sel1`/`.Sel2` from `assembly.EvalGlobalInterference(False)`.
-   **Property Getters, Methods & Arity**:
    -   Call `model.GetMassProperty(None)` (0 args raises
        `DISP_E_BADPARAMCOUNT`).
    -   `Transform3D.Create(mat)` takes a 4x4 `Matrix3D`; read `.Matrix` (not
        `.GetMatrix()`).
    -   Use `item.GetName()` (not `.Name`),
        `creo_session.GetModelFromDescr(feat.ModelDescr)` (not
        `feat.GetModel()`), `constraint.Type` (not `.ConstraintType`), and
        `mat.Item(r, c)` / `mat.Set(r, c, v)` (not `mat.Get(...)`).
    -   Materials & Windchill COM: `IpfcMaterial.SetPropertyValue(prop_int,
        dispatch_pfcls("pfcMaterialProperty").Create(val, units))` requires
        valid units and integer enum (e.g. `26` density `kg/mm^3`, `24` Young's
        modulus `MPa`; avoid `SetProperty` / index `0`); load via
        `mdl.RetrieveMaterial(name)`; `IpfcCheckinOptions.Comments` is not
        writable — pass `CheckinOptions.Create()`.
    -   `model.SetPrincipalUnits(unit_sys, convert_dims)` takes an
        `IpfcUnitSystem` + bool (2–3 args, never 4).
    -   `EpfcModelItemType` has no `ITEM_DATUM_PLANE` — use `1` (`ITEM_SURFACE`)
        or `0` (`ITEM_FEATURE`).
    -   `creo_session.ChangeDirectory(...)` accepts local Windows paths only,
        never `wtws://` / `wtpub://` URLs (`XToolkitInvalidName`).
-   **Assembly Constraints**: Build `ComponentPath` via
    `dispatch_pfcls('MpfcAssembly').CreateComponentPath(root_asm, id_seq)`
    (never raw `win32com.client.Dispatch('pfcls.CCpfc...')` /
    `'pfcls.CMpfc...'`) for assembly `Selection` references, and populate
    `dispatch_pfcls('ComponentConstraints')` via `.Append(...)` rather than
    assigning raw Python lists (`INVALID VARIANT TYPE`). When importing STEP
    with `IntfStep.Create(...)`, call `creo_session.ChangeDirectory(step_dir)`
    first and pass a <=32-character basename (`IntfData.Name` limit is 32).
-   **Live Attach Recovery (`creo_nmsd_session_not_found` /
    `PRO_COMM_MSG_EXE`)**: GemCAD auto-persists
    `HKCU\Environment\PRO_COMM_MSG_EXE` at daemon startup without Admin. If
    manual PowerShell 5.1 remediation is ever needed, always use `;` (never
    `&&`) and `setx` (never `[Environment]::SetEnvironmentVariable`, which
    Constrained Language Mode blocks). Do **not** loop `attach_live` when
    `creo_nmsd_session_not_found` occurs — either restart desktop Creo once or
    proceed immediately with `mode="working_copy"` / `mode="headless"`.
-   **UI STA Freeze & Deadlock Prevention**:
    -   **Never** loop Windchill server RPCs (`IsServerObjectModified`,
        `IsObjectModified`, `IsObjectCheckedOut`) over
        `CurrentServer.ListFiles(...)` — query status via
        `creo_windchill_and_storage_status` or `windchill_search_parts_and_docs`
        instead.
    -   **Never** combine `RunMacro(...)` and `CurrentSelectionBuffer` inside a
        loop, and always confirm or cancel open Creo ODUI dashboards (`Pattern`,
        `Component Placement`, `Confirm Def Placement`) before COM edits.
    -   Use `mdl.FileName` on `IpfcModel` (not `.GetFileName()`),
        `descr.GetFileName()` / `descr.GetFullName()` on `IpfcModelDescriptor`
        (`feat.ModelDescr`, not `.FileName`), `win.GetId()` on `IpfcWindow`,
        `win.Repaint()` (not `.Refit()`), `win.ExportRasterImage(path, instr)`
        (not `.ExportCurrentRasterImage()`, with `DotsPerInch` enum `0..3`),
        `dispatch_pfcls('CheckinOptions').Create()` before setting
        `AutoresolveOption`, and
        `JPEGImageExportInstructions`/`TIFFImageExportInstructions`/
        `BitmapImageExportInstructions` with `ImageDepth` in `{0, 1}`
        (`PNGImageExportInstructions` is unregistered in Creo 10).
    -   If desktop Creo hangs and requires a hard reset, **never** run
        `taskkill` autonomously; ask the engineer to save any recoverable work
        and manually run `taskkill /IM xtop.exe /F; taskkill /IM pfclscom.exe
        /F; taskkill /IM nmsd.exe /F` in PowerShell to clear orphaned COM/NMSD
        processes before relaunching Creo.

#### Cross-Suite Revision Diffs, STEP Checks & FEA Trust

-   Pin pre-edit baselines with `gemcad_query_model_db(action="pin_baseline")`
    and run `gemcad_query_model_db(action="diff", declared_scope=[...])` after
    regeneration.
-   Keep `creo_inspect_brep_and_dfm` primary; on exported `.step` releases,
    optionally run `gemcad_check_step` with the true `process` (`'cnc'`,
    `'sheet_metal'`, `'injection_molding'`, `'die_casting'`, or `'general'`
    measurement-only — never assume FDM) and use
    `gemcad_viewer_open(path_or_demo=rev_b_step, compare_with=rev_a_step)` for
    3-way B-Rep overlays.
-   Inspect `fea_trust` on `creo_run_simulate_fea` results for equilibrium, mesh
    convergence, and BC singularity warnings against the project's required FoS.

## API Lookup

Before guessing `pfcls` interfaces, enums, or method signatures (or after a COM
error), call `cad_api_lookup(suite="creo", query="<symbol or error>")` for
version-verified hints.
