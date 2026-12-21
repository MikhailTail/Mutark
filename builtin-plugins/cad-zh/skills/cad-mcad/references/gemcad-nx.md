---
name: gemcad-nx
description: >-
  Mechanical design, CAD, robotics, FEA, and PDM in Siemens NX 2412, NXOpen,
  Teamcenter, and Nastran on Windows via GemCAD. Use for mechanical/product
  design, robotics/actuator, thermal, or structural tasks (explicitly or
  implicitly in NX): robot, actuator, motor, BLDC, gearbox, strain wave,
  mechanism, assembly, unibody, midframe, housing, display stack, camera bar,
  hinge, heatsink, coldplate, TIM, busbar, sheet metal, die cast, CNC, injection
  mold, draft, ribs, bosses, GD&T, clearance, interference, tolerance,
  expression sweep, B-Rep, FEA, Nastran, modal, drop, thermal, BOM, drawing,
  STEP, PLM, live session, .prt, Parasolid, ugraf.exe. Don't use if open-source
  Linux CAD explicitly requested.
metadata:
  publisher: google
---

# Siemens NX 2412 + NXOpen & 3D FEA Co-Pilot


The `nx` adapter connects directly to **Siemens NX 2412 (`2412.5001`)**
(`ugraf.exe` / `run_journal.exe`) via Siemens' native **NXOpen Python API** on
your local or paired Windows workstation (`127.0.0.1:18801..18804`).


--------------------------------------------------------------------------------

## 1. Zero-Poking, Teamcenter Safety & Live Session Rules

-   **Zero Terminal Poking**: Never run `tasklist`, `Get-Process`, `dir`, or
    `reg query` to hunt for `ugraf.exe`, `run_journal.exe`, or
    `SPLM_LICENSE_SERVER`. Call `nx_list_windows_sessions_and_projects`,
    `nx_teamcenter_and_storage_status`, `nx_entitlement_audit`, or
    `gemcad_status(adapter="nx")`.
-   **Teamcenter (`FCC_Cache`) & Read-Only Cache Guard**:
    -   Files inside `FCC_Cache` / `TC_ROOT` / `TC_DATA` or Checked-In files
        with `FILE_ATTRIBUTE_READONLY` are strictly protected
        (`blocked_read_only`). **NEVER** strip `FILE_ATTRIBUTE_READONLY` or edit
        cache files in place.
    -   Audit `-pim=yes`, `@DB/`, `NXcustom_openinnx.nxtcxml`, and read-only
        flags via `nx_teamcenter_and_storage_status`; default to
        `nx_attach_or_open_project(mode="working_copy", ...)` to stage an
        isolated copy in `C:\cad_pool\gemcad_sandboxes\nx_*`.
-   **Live Desktop Session Safety (`attach_live`)**:
    -   In `attach_live`, `protect_user_session=True` blocks `CloseAll` and
        process termination so user parts in memory are never lost.
    -   When `ugraf.exe` is open in `Modeling`, pass
        `nx_session_info(include_live_ui=True)` to inspect `SelectionManager`
        (`selected_objects`), `WorkView`, and `Part Navigator`. Mutating
        `nx_execute_nxopen_python` and `nx_optimize_expressions` default to
        `prefer_live_ugraf=True` with visible `SetUndoMark` entries (`Ctrl+Z` /
        `undo_last=True`) and `suppress_features_json` /
        `unsuppress_features_json`.
-   **Windows Bridge Reconnect (`needs_ssh_reconnect`)**:
    -   Surface reconnect instructions from `gemcad_setup(adapter="nx")` and
        never silently fall back to open-source

--------------------------------------------------------------------------------

## 2. Licensing & Tool Overview (16 `nx_*` + 5 Hub Tools)

-   Run `nx_entitlement_audit(probe_flexnet=True)` to verify `installed == True`
    (`ugraf.exe` and `run_journal.exe`), configured `SPLM_LICENSE_SERVER` /
    `UGS_LICENSE_BUNDLE`, and `license_status.reachable == True`.


-   **Hub & Discovery (5)**: `gemcad_status(adapter="nx")`,
    `gemcad_setup(adapter="nx")`, `gemcad_session(adapter="nx", ...)`,
    `gemcad_discover_capabilities`, `gemcad_multidisciplinary_artifact_index`.
-   **Sessions, Teamcenter & PLM Release (4)**:
    `nx_list_windows_sessions_and_projects`, `nx_attach_or_open_project`,
    `nx_teamcenter_and_storage_status`, `nx_export_release_package` (native
    `.prt` + `.STEP` AP214 + `.STL` + `release_manifest.json`).
-   **Modeling, Metrology & FEA (12)**: `nx_session_info`,
    `nx_entitlement_audit`, `nx_new_or_open_document`,
    `nx_execute_nxopen_python`, `nx_set_and_verify_material`,
    `nx_inspect_brep_and_dfm` (Parasolid metrology), `nx_optimize_expressions`
    (`EditWithUnits` + `DoUpdate` + full metrology/error summary),
    `nx_run_nastran_fea` (native NX Nastran or STEP handoff to Gmsh/CalculiX),
    `nx_control_viewport` (all 8 `View.Canned` views + native PNG capture),
    `nx_render_inspection_pack` (batched multi-view live `ugraf.exe` PNGs —
    prefer over offscreen renders), `nx_drawing_and_bom`,
    `nx_save_and_extract_dossier`.
-   **Large-Assembly Batching**: Batch read-only geometry, BOM, and clearance
    audits into **1–2**
    `nx_execute_nxopen_python(..., save_part=False, headless=True)` scripts
    instead of dozens of round-trips, and parallelize non-CAD research (specs,
    docs) via `invoke_subagent`.

--------------------------------------------------------------------------------

## 3. Preloaded Safe Modeling Helpers (NX 2412)

Every `nx_execute_nxopen_python` script runs with these preloaded globals across
live `ugraf.exe`, warm headless workers, and cold `run_journal.exe`, plus a
`<1ms` AST pre-flight validator blocking guaranteed NX 2412 crashes (pass
`skip_preflight_lint=True` to bypass):

-   `nx_create_plane(work_part, origin_or_datum, normal=None)` — accepts
    `DatumPlane`/`DatumPlaneFeature` or `(origin, normal)` tuples/`Point3d`/
    `Vector3d` and returns a smart `NXOpen.Plane`.
-   `nx_create_cylinder(work_part, origin, direction, diameter, height,
    boolean_type="Create", target_body=None)` & `nx_create_block(work_part,
    origin, dx, dy, dz, boolean_type="Create", target_body=None)` — Parasolid
    primitives with `try/finally builder.Destroy()`.
-   `nx_boolean(work_part, target_body, tool_bodies, op="Unite")` — builds
    `ScCollector`s, commits `CreateBooleanBuilderUsingCollector`, destroys in
    `finally`, and attaches target/tool bboxes on non-intersection errors.
-   `nx_save_part_as(part, target_path, overwrite=True)` — respects Teamcenter /
    read-only guards and removes stale target `.prt` before `SaveAs`.
-   `nx_ask_min_dist(obj1_tag_or_obj, obj2_tag_or_obj)` — resolves `.Tag` and
    calls `uf.ModlGeneral.MinimumDist3(...)`.
-   `nx_enum_val(val)` — returns `val.value` safely (avoids `int(MemberType)`
    `TypeError`).
-   `uf_compat` / `nx_uf` — transparent `UFSession` proxy routing legacy
    `Modl.AskMinimumDist` -> `ModlGeneral.MinimumDist3` and
    `Modl.AskBoundingBox` -> `ModlGeneral.AskBoundingBox`.

## 4. Verified NX 2412 NXOpen Python Cheat Sheet

-   **Explicit Submodule Imports**: `import NXOpen` does not auto-import
    submodules — always include `import NXOpen`, `import NXOpen.Assemblies`, and
    `import NXOpen.UF` at the top of journals.
-   **3D Bounding Box & `UFSession.Modeling`**: Call
    `uf_session.ModlGeneral.AskBoundingBox(tag)` (returns `[min_x..max_z]`,
    **not** `uf_session.Modl.AskBoundingBox`) and
    `uf_session.Modeling.AskPointContainment(pt, body_tag)` (on
    `UFSession.Modeling`, **not** `import NXOpen.UF.Modeling` or
    `uf_session.ModlGeneral`). Use `uf = NXOpen.UF.UFSession.GetUFSession()`,
    `uf.ModlGeneral`, `uf.Modeling`, and `uf.Modl`.
-   **Feature Iteration & Booleans**: Iterate `list(work_part.Features)` (not
    `work_part.BaseFeatures`). For boolean features set
    `bb.Operation = NXOpen.Features.Feature.BooleanType.Unite` (`Subtract` /
    `Intersect`) — **not** `BooleanBuilder.Type`. On feature builders
    (`BlockFeatureBuilder.BooleanOption.Type`, etc.), use
    `NXOpen.GeometricUtilities.BooleanOperation.BooleanType` (`.Create` /
    `.Unite` / `.Subtract`).
-   **`UF.Modl` Splits (Mass, Face, Unite)**: `UF.Modl` has no `AskMassProps3d`,
    `AskFaceData`, or `UniteBodies` in NX 2412 — use
    `workPart.MeasureManager.NewMassProperties(units, 0.99, bodies)` (or
    `uf.Weight.AskProps`), `NXOpen.Face` (`face.SolidFaceType`,
    `face.GetEdges()`, `uf.Evalsf.Initialize2(face.Tag)`), and
    `workPart.Features.CreateBooleanBuilderUsingCollector(NXOpen.Features.BooleanFeature.Null)`.
-   **Collectors, Sketch Features, Tube, Sphere & Draft**:
    -   Wrap selection rules (`BodyDumbRule`) via `col =
        workPart.ScCollectors.CreateCollector(); col.ReplaceRules([rule],
        False)`.
    -   Pass `sketch.Feature` (not `sketch`) where `SketchFeature` is expected.
    -   `TubeBuilder.PathSection` requires an `NXOpen.Section`
        (`wp.Sections.CreateSection(0.0095, 0.01, 0.5)` + `AddToSection`), not a
        raw curve list.
    -   `SphereBuilder`:
        `sb.Type = NXOpen.Features.SphereBuilder.Types.CenterPointAndDiameter`
        (not `SphereBuilderTypes`).
    -   Draft: `NXOpen.GeometricUtilities.SimpleDraft` (not
        `NXOpen.GeometricUtilities.Draft`).
-   **Sketches, Datums & Smart `Plane`**:
    -   Use `NXOpen.SketchViewReorient.FalseValue` (Python keyword collision)
        and `CreateSketchInPlaceBuilder2` for `PlaneReference`.
    -   `SketchInPlaceBuilder.PlaneReference` starts `None` (never assign
        `sb.PlaneReference.Value = ...`) and requires an `NXOpen.Plane` (from
        `nx_create_plane(work_part, ...)` or
        `workPart.Planes.CreatePlane(...)`), never a raw `NXOpen.DatumPlane`
        (passing `DatumPlane` raises
        `TypeError: Expecting NXOpen.Plane type, found NXOpen.DatumPlane`).
        `NXOpen.Sketch` has no `AxisOption` enum — use `NXOpen.AxisOrientation`
        (and `sb.Axis` / `NXOpen.Sketch.PlaneOption`) instead.
    -   Create datums via
        `workPart.Datums.CreateFixedDatumPlane(origin, matrix)` or
        `workPart.Features.CreateDatumPlaneBuilder(NXOpen.Features.DatumPlaneFeature.Null)`.
    -   Convert `DatumPlane` to `NXOpen.Plane` via
        `workPart.Planes.CreatePlane(origin, normal,
        NXOpen.SmartObject.UpdateOption.WithinModeling)`.
-   **Sheet Metal**: `SheetmetalManager` has no `CreateFlangeBuilder` shortcut
    and `SheetMetal` has no `Tab` class — use
    `CreateTabBuilder(NXOpen.Features.Feature.Null)`, inspect
    `[m for m in dir(workPart.Features.SheetmetalManager) if 'Flange' in m]`,
    add edges via `FlangeBendPropertiesBuilder.Edges.Add(edge)`, call
    `.Destroy()` only on the top-level builder (never on
    `FlangeBendPropertiesBuilder`), and note `FlatPatternBuilder` flags like
    `GenerateMoldLines` are read-only.
-   **Builders, `DexManager`, Enums & Live Stability**:
    -   Wrap every `NXOpen.Builder`/`Creator` (especially `FlatPatternBuilder`)
        in `try: ... finally: builder.Destroy()` so failed calls never poison
        live `ugraf.exe` into `Irrecoverable run-time error` (if hit, switch to
        `headless=True` / `prefer_live_ugraf=False` or restart `ugraf.exe`).
    -   Call `the_session.DexManager.CreateStepCreator()` /
        `CreateStep214Creator()` / `CreateDxfdwgCreator()` on the
        `session.DexManager` instance (never class `NXOpen.DexManager`).
    -   Object tags are plain `int`s (`0` for null; no `NXOpen.Tag`); `UF.Eval`
        has no `.Free()`; never cast `MemberType` enums with `int(enum_val)` —
        read `enum_val.value` / `str(enum_val)` or assign directly
        (`DxfdwgCreator` `ObjectTypeSelector` has no `Sheets`).
    -   For interference checks, use
        `part.AnalysisManager.CreateSimpleInterferenceObject()` (not
        `GeometricAnalysisManager`); for `ModlMotion`, assign `tm.DeltaEnum =
        NXOpen.GeometricUtilities.ModlMotion.Delta.ReferenceWcsWorkPart`
        (`.Delta` is the nested enum, `.DeltaEnum` is the instance property);
        and delete temporary bodies via
        `session.UpdateManager.AddObjectsToDeleteList([body])` +
        `DoUpdate(mark)`.
-   **Teamcenter-Managed Multi-File Local `.prt` Assemblies**:
    -   *Symptom*: Opening a local native multi-file `.prt` assembly (top-level
        `.prt` plus child `.prt` files on `C:\...`) inside a Teamcenter-managed
        `ugraf.exe` session (`is_ugmgr=True`) displays only the top assembly or
        leaves child occurrences unavailable (`Prototype part is temporary.` /
        `excluded reference set`).
    -   *Root cause*: Managed-mode NX restricts cross-part assembly component
        resolution for unmanaged local OS paths while single-part `.prt`/`.stp`
        files load self-contained bodies directly.
    -   *Rule*: Export or build local multi-part assemblies as a single
        all-in-one `.prt` (or `.stp`) when targeting Teamcenter-managed NX, or
        open multi-file local assemblies in native non-Teamcenter NX.
    -   *Evidence*: Live external NX 2412 trajectory `c46eefc3`.
-   **Display, Color & Headless Image Capture**:
    -   Set colors on bodies/faces (`Body.Color`, `Face.Color`, NOT `Feature`
        objects — `Cylinder` has no `.Color`), or apply batch display/
        translucency via `dm = session.DisplayManager.NewDisplayModification()`
        with `dm.NewTranslucency = <0..100>` and `dm.Apply([...])`, then
        `obj.RedisplayObject()` / `uf.Disp.Refresh()` (**not**
        `UF.Disp.ColorModel` or `NXOpen.UF.UFDisp`).
    -   Configure datum planes on `dpb.GetPlane()` (no `SetPlane`), section
        curve visibility via `DynamicSectionBuilder.ShowCurves`, orient curves
        via `OrientationOptions.ByVectorDirection`, and set distance tolerance
        via `work_part.Preferences.Modeling.DistanceToleranceData = <float>`
        (not `.DistanceTolerance`).
    -   Call `session.DisplayManager` (e.g.
        `session.DisplayManager.BlankObjects(objs)`, not
        `workPart.DisplayManager`), add bodies to reference sets via
        `rs.AddObjectsToReferenceSet(objs)` (not `rs.AddObjects`), and measure
        clearance via `nx_ask_min_dist(a, b)` (not `uf.Modl.AskMinimumDist`).
    -   `CreateImage` / `ImageExportBuilder` require a live graphics window and
        fail in headless `run_journal.exe` (export `.step`/`.stl` or re-run with
        `prefer_live_ugraf=True`). Pass `NXOpen.UF.Disp.ImageFormat` and
        `NXOpen.UF.Disp.BackgroundColor` enums (never raw integers).
-   **Assemblies, Load Options & Renaming**:
    -   Assign `session.Parts.LoadOptions.ComponentsToLoad =
        NXOpen.LoadOptions.LoadComponents.All` (not `LoadComponents =`).
    -   Rename `.prt` files on disk via `BasePart.SaveAs(new_path)`; rename
        occurrence labels only via `Component.SetName(name)`.
    -   Avoid `not a descendant of the root part` by resolving children from
        `work_part.ComponentAssembly.RootComponent` (`GetChildren()`) or
        switching display/work part via `SetActiveDisplay` / `SetWork`, and read
        `.Leaf` from `session.Parts` or `comp.Prototype.OwningPart.Leaf` (not
        `NXObject`/`Component`).
-   **2D Drafting (`NXOpen.Annotations`)**: Set tolerances on
    `builder.Style.DimensionStyle.UpperToleranceMetric`/`LowerToleranceMetric`
    (or `dim.UpperMetricToleranceValue`/`LowerMetricToleranceValue`), and set
    `TextOrientation` via `dp = dim.GetDimensionPreferences();
    dp.TextOrientation = ...; dim.SetDimensionPreferences(dp)`.

## 5. State-Preserving Live Section Cuts & Revision Diffs

Wrap live `ugraf.exe` visibility and section-cut changes
(`prefer_live_ugraf=True`, `save_part=False`) in `try: ... finally:` so
displayed part, visibility, and view state are always restored:

```python
import NXOpen, NXOpen.UF, NXOpen.Display
session = NXOpen.Session.GetSession()
wp = session.Parts.Work
uf = NXOpen.UF.UFSession.GetUFSession()
blanked, sec_obj = [], None
try:
  for c in wp.ComponentAssembly.RootComponent.GetChildren():
    if not c.IsBlanked and "SUBSYSTEM" not in c.DisplayName.upper():
      c.Blank()
      blanked.append(c)
  sec_b = wp.DynamicSections.CreateSectionBuilder(wp.ModelingViews.WorkView)
  sec_b.SetOrigin(NXOpen.Point3d(0.0, 50.5, 0.0))
  sec_b.SetNormal(NXOpen.Vector3d(0.0, 1.0, 0.0))
  sec_obj = sec_b.Commit()
  sec_b.Destroy()
  wp.ModelingViews.WorkView.Orient(
      NXOpen.View.Canned.Front, NXOpen.View.ScaleAdjustment.Fit
  )
  uf.Disp.Refresh()
  _fmt = getattr(NXOpen.UF.Disp.ImageFormat, "Png", None) or getattr(
      NXOpen.UF.Disp.ImageFormat, "PNG", None
  )
  _bg = getattr(NXOpen.UF.Disp.BackgroundColor, "White", None) or getattr(
      NXOpen.UF.Disp.BackgroundColor, "WHITE", None
  )
  uf.Disp.CreateImage(r"C:\NXWork\subsystem_xz_section", _fmt, _bg)
finally:
  if sec_obj is not None:
    mark = session.SetUndoMark(NXOpen.Session.MarkVisibility.Invisible, "cleanup")
    session.UpdateManager.AddObjectsToDeleteList([sec_obj])
    session.UpdateManager.DoUpdate(mark)
  for c in blanked:
    c.Unblank()
  uf.Disp.Refresh()
```

-   **Coupled-Constraint Propagation & Class-A Preservation**: Propagate
    dimensional and interface edits across coupled mating, symmetric, and
    shared-tooling parts, and preserve frozen reference datums and Class-A
    cosmetic surfaces unless explicitly authorized.
-   **Cross-Suite Revision Diffs, STEP Checks & FEA Trust**: Pin pre-edit state
    with `gemcad_query_model_db(action="pin_baseline")` and check
    `action="diff"` (`declared_scope=[...]`) afterward. Keep
    `nx_inspect_brep_and_dfm` primary (when NX reports
    `TOPOLOGY_ONLY_WALL_NOT_MEASURED`, run
    `gemcad_check_step(checks=["wall_thickness"], process=...)` with the actual
    process — never assume FDM). Use `gemcad_viewer_open(..., compare_with=...)`
    for 3-way B-Rep overlays and inspect `fea_trust` on `nx_run_nastran_fea`
    results against domain FoS targets.

## API Lookup

Before guessing `NXOpen` builders, enums, or signatures (or after an `NXOpen`
error), call `cad_api_lookup(suite="nx", query="<symbol or error>")` for
version-verified hints.
