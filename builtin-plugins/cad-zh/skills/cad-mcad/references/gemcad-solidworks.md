---
name: gemcad-solidworks
description: >-
  Mechanical design, CAD, robotics, FEA/CFD, and PDM in SolidWorks 2024/2025,
  COSMOSWorks, and SWPDM on Windows via GemCAD. Use for mechanical/product
  design, robotics/actuator, thermal, or structural tasks (explicitly or
  implicitly in SolidWorks): robot, actuator, motor, BLDC, stator, rotor,
  gearbox, strain wave, flexspline, bearing, shaft, mechanism, gimbal,
  enclosure, bracket, heatsink, coldplate, chassis, fixture, sheet metal, CNC,
  3D print, fillet, chamfer, ribs, bosses, interference, clearance, FEA, stress,
  modal, CFD, thermal, BOM, drawing, STEP, PLM, live session, open part/assembly
  on screen, PDM check-out, .SLDPRT, .SLDASM, .SLDDRW, SLDWORKS, FlowSim,
  Windows CAD setup. Don't use if open-source Linux CAD explicitly requested.
metadata:
  publisher: google
---

# SOLIDWORKS 2024/2025, COSMOSWorks & PDM/PLM Co-Pilot


Drive **SOLIDWORKS 2024/2025**, **COSMOSWorks Simulation**, **Flow Simulation**,
and **SOLIDWORKS PDM** directly through native COM interfaces — collaborating
live inside an already-open desktop window (`attach_live`), branching read-only
`C:\SWPDM\<vault>` assemblies via Pack and Go (`working_copy`), solving real
FEA/CFD studies, and exporting verified `.STEP` (`AP214`) release packages.

## 1. Zero-Poking Discovery & Connection Rules

-   **Speak in mechanical engineering terms** (`mm`, `g`, `MPa`, `N`, Factor of
    Safety), not COM/RPC jargon.
-   **STRICT ZERO-POKING RULE**: Never run `tasklist`, `Get-Process`, `dir`,
    `where`, `reg query`, or ad-hoc Python scripts to hunt for `SLDWORKS.exe` or
    open CAD files. Always call `sw_list_windows_sessions_and_projects`,
    `gemcad_status`, `sw_session_info`, or `sw_inspect_brep_and_dfm`.
-   **Local Windows Execution (`os.name == "nt"`, Zero SSH)**: When running
    natively on Windows, the adapter binds directly to Windows COM on localhost
    with zero SSH wrappers. If no open SolidWorks window is found while one is
    visible on screen, verify both the agent host and `SLDWORKS.exe` run in the
    same non-elevated Windows desktop logon session.
-   **Remote Windows Bridge (`needs_ssh_reconnect`)**: Surface the exact
    reconnect instructions from `gemcad_setup()` and never silently fall back to
    open-source CAD when the user asked about a SOLIDWORKS desktop document.


## 2. On-Screen Sessions, Multi-Vault PDM & Assembly Workflows

1.  **On-Screen Window (`attach_live`)**:
    -   For deictic queries (*"make it twice as long"*, *"what's the mass?"*),
        call `sw_list_windows_sessions_and_projects()` first (or
        `sw_session_info()` if already attached). It returns `viewport_png`,
        `on_screen_context` (`bounding_box_mm`, `feature_tree`, `parameters` in
        `mm`/`deg`/`count`), and auto-attaches with `protect_user_session=True`.
    -   Edit open writable files **in place** via `sw_optimize_parameters` or
        `sw_execute_cad_python` (never clone `working_copy` unless
        `force_working_copy=True`). Never kill `SLDWORKS.exe`, call `ExitApp`,
        close pre-existing user tabs, or leave `CommandInProgress=True`. On
        `blocked_com_busy_or_dialog`, ask the user to dismiss the modal dialog;
        if multiple windows hold open docs (`status="needs_selection"`), pass
        `target_sw_pid` or `doc_title` to `sw_attach_or_open_project`.
2.  **SOLIDWORKS PDM Vaults & Read-Only Guard**:
    -   Call `sw_pdm_and_storage_status(windows_path=...)` first (auto-detects
        `C:\SWPDM\<vault>`, Registry vault roots, and `ConisioLib.EdmVault`).
    -   Checked-In PDM files carry `FILE_ATTRIBUTE_READONLY`. **NEVER** strip
        `FILE_ATTRIBUTE_READONLY` or auto-Check-In (`UnlockFile`). Default to
        `sw_attach_or_open_project(mode="working_copy", ...)` (`IPackAndGo` into
        `C:\sw_pool\gemcad_sandboxes\...`); use `mode="in_place"` only on
        Checked-Out files.
    -   **Fast Single-Open Assembly Audit (7.9× faster: `51.05s -> 6.48s`)**:
        Open the top-level `.SLDASM` **once**
        (`swOpenDocOptions_Silent | swOpenDocOptions_ReadOnly`), traverse
        `asm_doc.GetComponents(False)`, and read each resolved child via
        `comp_doc = val(comp, "GetModelDoc2")` (skipping suppressed components
        and deduplicating by `comp.GetPathName()`) instead of calling `OpenDoc6`
        per child `.SLDPRT`.
3.  **Multi-File Folders & Release Packages**:
    -   Pass project folders to `sw_attach_or_open_project(mode="working_copy")`
        (`ISldWorks.GetDocumentDependencies2` selects the single `root_assembly`
        or returns `needs_selection`). Switch open tabs non-destructively via
        `sw_new_or_open_document(activate_doc=...)` or `target_doc="<name>"`.
    -   Export native CAD, transitive references, ISO-10303 `.STEP` (`AP214`),
        `.STL`, and `release_manifest.json` via `sw_export_release_package`.

## 3. Thin COM Passthrough & All 20 MCP Tools

-   **Strict Real Solvers (`STRICT_REAL_SOLVE = True`)**: Every CAD, drawing,
    motion, metrology, and COSMOSWorks/Flow Simulation solve runs through native
    COM (`ISldWorks`, `IModelDoc2`, `IFeatureManager`, `ICosmosWorks`,
    `floworks.tlb`, `sw_com_passthrough`) — zero synthetic Python PDE/CFD
    surrogates.
-   **Hub (3)**: `gemcad_setup`, `gemcad_status`, `gemcad_session`.
-   **Stateful Harness (13)**: `sw_session_info`,
    `sw_addin_and_entitlement_audit` (version, `HKCR\TypeLib`, add-ins, solver
    MSIs `star.exe`/`hstar.exe`/`dstar.exe`/FlowSim, FlexNet `lmstat`,
    `RayIntersections`, DimXpert PMI, Sustainability, and 22-book API catalog),
    `sw_new_or_open_document`, `sw_execute_cad_python` (executes with `sw_app`,
    `sw_full_toolkit`, `sw_com_passthrough`, and `sw_com_helpers_runtime` — all
    preloaded in-memory on the Windows worker; `sw_com_helpers_runtime.py` is
    staged dynamically on the worker, so do **not** `grep` the codebase for
    `sw_com_helpers_runtime.py`), `sw_set_and_verify_material`,
    `sw_inspect_brep_and_dfm`, `sw_run_cosmos_fea` (`static`, `cte` via
    `delta_t_celsius`, `buckling`, `modal`, `thermal`, `nonlinear`, `topology`,
    `fluid` via `floworks.tlb` + `efdsolver.exe` with auto `"CFD_Sealed"` lids,
    `all`, auto-loading `cosworks.dll` and preserving `.CWR` databases +
    `SW_CONV_LOG_<study>`), `sw_assembly_motion_and_kinematics`,
    `sw_drawing_and_bom`, `sw_optimize_parameters`, `sw_control_viewport` (10
    standard views, orbit, zoom, exploded view, section cutaways with
    `section_exclude_components_json`, isolation, CAE contour plots +
    `plot_min_max`), `sw_render_inspection_pack`, `sw_save_and_extract_dossier`.
-   **Sessions & PDM (4)**: `sw_list_windows_sessions_and_projects`,
    `sw_attach_or_open_project`, `sw_pdm_and_storage_status`,
    `sw_export_release_package`.

## 4. Essential SolidWorks CAD/CAE Modeling Rules

1.  **Units & Sketch UV**: Raw SolidWorks COM takes **meters** (`0.001` = 1 mm);
    `_mm` helpers take **millimeters**. Map 3D points into active sketches via
    `u, v, _ = world_xyz_to_active_sketch_uv(doc, x_m, y_m, z_m)`.
2.  **Feature Ordering**: Build additive solids FIRST (`Merge=True`), cut
    mounting holes/bores LAST (`cut_through_both` / `FeatureCut4`
    Through-All-Both) so ribs never bisect cylindrical holes.
3.  **COSMOSWorks FEA & `.CWR` Preservation**:
    -   Face selectors (`restraint_spec_json`, `load_spec_json`,
        `heat_faces_mm`, `conv_faces_mm`, `temp_faces_mm`, `fixed_faces_mm`,
        `load_faces_mm`) accept `[cx, cy, cz]` points or unified B-Rep dicts
        (`{"axis": "Z", "target": "min"}`,
        `{"surface_type": "cylinder", "diameter_mm": ...}`, `"normal_vec"`,
        `x_min_mm`..`z_max_mm`, `"type": "roller"`).
    -   When `UNAVAILABLE_SOLVER_MSI` / `missing_client_solver_msi` occurs,
        **NEVER** write custom Python FEM/FV solvers or
        `CreateImportedResultsPlot` surrogates — surface `msi_remediation` (or
        switch to an available host with the required solver MSI).
    -   **Never call `doc.ForceRebuild3(False)` or `doc.EditRebuild3()` after
        solving COSMOSWorks studies** — rebuilding invalidates solved FEA
        meshes. Finish geometry and materials (`sw_set_and_verify_material`),
        solve FEA, render (`sw_control_viewport` / `sw_render_inspection_pack`),
        then save (`sw_save_and_extract_dossier`).
4.  **Mandatory Batch Rebuild Guard (`sw_batch_rebuild_guard`)**: For any
    `>3`-feature build (multi-body stacks, fin arrays, patterned holes) or
    multi-component assembly mating in `sw_execute_cad_python`, wrap in
    `with sw_batch_rebuild_guard(doc):` (defaults to `rebuild_on_exit=True`;
    pass `rebuild_on_exit=False` whenever solved COSMOSWorks meshes must stay
    valid) to avoid `100s+` FeatureManager and OpenGL redraw lag.
5.  **Coupled Constraints, Class-A & Verification**: Propagate dimensional and
    tolerance edits across coupled mating/symmetric/shared-tooling parts;
    preserve frozen datums and Class-A cosmetic surfaces unless authorized;
    verify COSMOSWorks/Flow Simulation results against first-principles physical
    bounds and monotonicity; inspect rendered PNGs (`sw_inspect_brep_and_dfm` +
    `sw_render_inspection_pack`) with `read_file`; and release worker locks
    (`gemcad_session(action="release")`) when finished.

### Built-In `sw_execute_cad_python` Helper Signatures (Pre-Loaded)

-   `sw_batch_rebuild_guard(sw_app=None, doc=None, *, rebuild_on_exit=True)` —
    suppresses tree/OpenGL redraws during `>3`-feature or assembly builds.
-   `extrude_band_on_plane(doc, plane_name, n_lo_m, n_hi_m, draw_fn,
    merge=True)` — extrude boss along plane normal (`n_lo_m`..`n_hi_m` in
    meters; `draw_fn(sm)` draws the sketch).
-   `cut_band_on_plane(doc, plane_name, n_lo_m, n_hi_m, draw_fn)` &
    `cut_through_both(doc, plane_name, draw_fn)` — bounded or Through-All-Both
    cuts.
-   `draw_filleted_rectangle(sm, x1_mm, y1_mm, x2_mm, y2_mm, r_mm)` &
    `draw_stadium_slot(sm, cx_mm, cy_mm, length_mm, width_mm, horizontal=True)`.
-   `select_plane(doc, plane_name, append=False, mark=0)`,
    `create_offset_plane(doc, base_plane_name, offset_m)`, &
    `world_xyz_to_active_sketch_uv(doc, x_m, y_m, z_m)`.
-   `query_brep_entities(doc, kind="face", surface_type=None, diameter_mm=None,
    normal_vec=None, center_mm=None, bbox_mm=None, tol_mm=1.2, select=False,
    mark=0, component_name="")`.
-   `apply_fillet_edges(doc, edges, radius_m)`,
    `apply_chamfer_edges(doc, edges, width_m, angle_deg=45.0)`, &
    `save_doc(doc, sld_path)`.
-   `place_and_mate_component(asm_doc, part_path, x_m=0.0, y_m=0.0, z_m=0.0,
    rot_z_rad=0.0, rot_y_rad=0.0, apply_mates=True)` &
    `mate_coaxial_or_coplanar_faces(asm_doc, comp_a, comp_b,
    mate_kind="concentric", diameter_mm=None, normal_vec=None,
    distance_mm=0.0)`.
-   `sw_safe_call(obj, attr_name, *args, default=None)` — calls callable COM
    attributes or reads properties directly.
-   `sw_safe_mass_props(doc)` — returns
    `{mass_kg, mass_g, volume_m3, volume_mm3, surface_area_m2, com_m}` safely.
-   `sw_safe_get_box(entity)` — returns `(xmin, ymin, zmin, xmax, ymax, zmax)`
    in meters (or `None`).
-   `sw_inspect_mass_and_inertia(doc)`, `sw_get_material_properties(doc)`, &
    `sw_get_exact_bounding_box(doc)`.

### Verified SOLIDWORKS 2024/2025 COM & Parametric Guardrails

-   **Parametric-by-Default (Global Variables & Equations)**: Register key
    structural dimensions via `EquationMgr` Global Variables (or named sketch
    dimensions inspectable via `sw_optimize_parameters`) so engineers opening
    the `.SLDPRT` can edit dimensions natively rather than hunting magic
    literals.
-   **Prefer `sw_safe_mass_props(doc)` / `sw_inspect_mass_and_inertia(doc)` and
    `sw_safe_get_box(entity)` over raw COM**: Raw
    `CreateMassProperty2().Density` can silently report `1.0` kg/m³ when
    `UseSystemUnits` or recalculation are unset, and raw
    `GetMassProperties`/`GetBox`/`GetCoordinates` can return a scalar `float`
    (`'float' object is not iterable`).
-   **Guard property-vs-method calls with `sw_safe_call()` / `callable()`**:
    Under `win32com` late binding, flags (`EnableFeatureTree`,
    `EnableFeatureTreeWindow`, `EnableGraphicsUpdate`, `AddToDB`,
    `DisplayWhenAdded`, `IsSuppressed`, `Visible`, `UseSystemUnits`) are `bool`
    properties, **not** callable methods. Assign them
    (`fm.EnableFeatureTree = False`) or use `sw_safe_call(obj, "AttrName")` /
    `val(obj, "AttrName")` / `attr() if callable(attr) else attr`.
-   **Watch 1-based COM indexing (`DISP_E_BADINDEX` / `-2147352565`)**:
    `SelectionMgr.GetSelectedObject6(1, -1)` is **1-based** (check
    `GetSelectedObjectCount2(-1)` first), whereas `FeatureByPositionReverse` is
    0-based and `ConfigurationManager` lookups require exact names.
-   **`CreateBodyFromBox3` / `IModeler` SAFEARRAYs (`0x8002000D` /
    `DISP_E_ARRAYISLOCKED`)**: Never pass `VT_BYREF` or untyped lists to
    `IModeler` array methods; pass by-value
    `win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, [float(x) for
    x in vals])`, or prefer `extrude_band_on_plane(..., merge=False)` inside
    `with sw_batch_rebuild_guard(doc):`.
-   **ByRef Tuple Returns & `DISP_E_TYPEMISMATCH` (`-2147352571`)**: COM methods
    with `[out]` params (`OpenDoc6`, `SaveAs3`, `CreateNewStudy3`,
    `GetMaterialPropertyName2`) can return `(retval, out1, ...)`; unwrap with
    `obj = res[0] if isinstance(res, tuple) else res`. Wrap COM object sequences
    as `VARIANT(VT_ARRAY | VT_DISPATCH, list(objs))`, wrap `[out]` ints as
    `VARIANT(VT_BYREF | VT_I4, 0)` and read `.value`, and guard
    `doc = val(sw_app, "ActiveDoc")` against `None` before accessing properties.

## 5. Cross-Suite Revision Diffs, STEP Checks & FEA Trust

-   **Refactor Parity Verification Rule**: Never declare geometric parity on a
    refactored part unless an actual B-Rep or geometric comparison executed and
    passed (`gemcad_check_step(baseline_step_path=...)`,
    `gemcad_viewer_open(compare_with=...)`, or native SOLIDWORKS mass + volume +
    bounding-box + face/body-count comparison via `sw_safe_mass_props` /
    `sw_inspect_brep_and_dfm` plus cross-section renders via
    `sw_control_viewport` / `sw_render_inspection_pack`). If `gemcad_check_step`
    or `gemcad_viewer_open` returns `needs_setup` (`occt_venv_missing`),
    bootstrap OCCT via `gemcad_setup(adapter='opensource',
    install_missing_packages=True, skip_apt=True)` or explicitly report parity
    as unverified.
-   **Multi-Edit Diffs & 3-Way Viewer Overlay**: Pin baselines with
    `gemcad_query_model_db(action="pin_baseline")` and check
    `gemcad_query_model_db(action="diff", declared_scope=[...])` after rebuilds;
    use `gemcad_viewer_open(path_or_demo=rev_b_step, compare_with=rev_a_step)`
    for 3-way green/red/ghost B-Rep deltas.
-   **Complementary STEP Checks & COSMOSWorks `fea_trust`**: Keep
    `sw_inspect_brep_and_dfm` primary. On exported `.step` packages, optionally
    run `gemcad_check_step` with the true `process` (omit for measurement-only
    `'general'` — never assume FDM). Inspect `fea_trust` on `sw_run_cosmos_fea`
    outputs for equilibrium, mesh convergence, and BC singularity warnings
    against the project's required FoS.

## 6. Official SOLIDWORKS 2024/2025 API Documentation

-   Pass `include_api_docs_catalog=True` to `sw_addin_and_entitlement_audit` for
    structured metadata across Dassault Systèmes' 22-book API catalog
    (`https://help.solidworks.com/2025/english/api/sldworksapiprogguide/Overview/SolidWorks_API_Examples_and_Projects_Overview.htm`).


## API Lookup

Before guessing SolidWorks COM interfaces, enums, or signatures (or after a COM
error), call `cad_api_lookup(suite="solidworks", query="<symbol or error>")` for
version-verified hints.
