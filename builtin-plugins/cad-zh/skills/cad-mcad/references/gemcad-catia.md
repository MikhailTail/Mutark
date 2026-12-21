---
name: gemcad-catia
description: >-
  Mechanical design, surfacing, assembly inspection, COM automation, and STEP
  exchange in Dassault Systemes CATIA V5 and 3DEXPERIENCE on Windows via GemCAD.
  Use for CATIA tasks (explicitly or implicitly in CATIA): CATIA V5,
  3DEXPERIENCE, CNEXT.exe, .CATPart, .CATProduct, .CATDrawing, pycatia,
  CATIA.Application, Class-A surfacing, GSD, Part Design, Assembly Design, BOM,
  STEP export, live CATIA session. Don't use if SOLIDWORKS, Siemens NX, PTC
  Creo, or open-source Linux CAD is explicitly requested.
metadata:
  publisher: google
---

# Dassault Systemes CATIA V5 / 3DEXPERIENCE Co-Pilot


The thin `catia` adapter connects directly to **Dassault Systemes CATIA V5**
(`CNEXT.exe`) and **3DEXPERIENCE** over the local or paired Windows bridge via
native Windows COM Automation (`CATIA.Application` / `win32com` / `pycatia`),
keeping strict real-kernel passthrough (`STRICT_REAL_SOLVE = True`) and
non-destructive live-session safety.

--------------------------------------------------------------------------------

## 1. Zero-Poking, Live-Session & Storage Safety Rules

-   **Zero Terminal Poking**: Never run `tasklist`, `Get-Process`, `dir`, or
    `reg query` in shell commands to hunt for `CNEXT.exe`, CATIA install paths,
    or open tabs. Always call `catia_session_info`, `catia_entitlement_audit`,
    `catia_list_windows_sessions_and_projects`, or
    `gemcad_status(adapter="catia")`.
-   **Non-Destructive Live-Session Safety (`protect_user_session = True`)**:
    -   When attaching to an engineer's active desktop `CNEXT.exe` window
        (`mode="attach_live"`), never call `CATIA.Quit()`, close pre-existing
        user documents, or terminate `CNEXT.exe`.
    -   Restore active document focus, hide/show state, and temporary visibility
        edits in a `try`/`finally` block so the live desktop workspace stays
        clean.
-   **Safe Working-Copy Default for Closed or Vaulted Files**:
    -   Use `mode="working_copy"` for closed `.CATPart`/`.CATProduct` files on
        disk, read-only ENOVIA/3DEXPERIENCE cache copies, or PDM-managed folders
        so original files remain untouched.
-   **Windows Bridge Reconnect (`needs_ssh_reconnect`)**:
    -   If any `catia_*` tool returns `status="needs_ssh_reconnect"`, surface
        the exact reconnect instructions from `gemcad_setup(adapter="catia")`
        and never silently fall back to open-source CAD unless explicitly

--------------------------------------------------------------------------------

## 2. All 6 Thin `catia_*` MCP Tools (+ 3 Hub Tools)

-   **Hub Control (3)**:
    -   `gemcad_status(adapter="catia")`, `gemcad_setup(adapter="catia")`,
        `gemcad_session(adapter="catia",
        action="info"|"release"|"switch_host"|"switch_backend"|"ensure_tunnel")`
-   **Thin CATIA V5 / 3DEXPERIENCE Adapter Tools (6)**:
    1.  **`catia_session_info`**: Reports Windows bridge connectivity, active
        host, `CNEXT.exe` process status, and COM automation readiness.
    2.  **`catia_entitlement_audit`**: Probes `CNEXT.exe` / 3DEXPERIENCE install
        paths, `CATIA.Application` COM registration, `pycatia`/`pywin32`
        availability, and Dassault DSLS / LUM license server reachability.
    3.  **`catia_list_windows_sessions_and_projects`**: Lists open CATIA V5 /
        3DEXPERIENCE sessions and scans specified Windows project folders for
        `.CATPart`, `.CATProduct`, and `.CATDrawing` files.
    4.  **`catia_attach_or_open_project`**: Attaches live to the open desktop
        CATIA document (`mode="attach_live"`) or stages a writable sandbox copy
        (`mode="working_copy"`).
    5.  **`catia_execute_automation`**: Executes bounded Python COM automation
        scripts against `CATIA.Application` (`win32com` / `pycatia`) on the
        Windows host for native Part Design, Generative Shape Design (GSD),
        parameter updates, and product-tree inspection.
    6.  **`catia_inspect_and_export`**: Extracts real mass properties, bounding
        boxes, and assembly tree metadata via CATIA `SPAWorkbench` / `Analyze`,
        and exports ISO-10303 `.STEP` (`.stp`) / `.STL` / viewport captures for
        downstream FEA (licensed Ansys/Abaqus/FloEFD/COMSOL first via
        `gemcad-cae-bim-id`, or `calculix_gmsh_run_fea` when zero-license FEA is
        requested), rendering (`blender_studio_render`), or interactive 3D
        inspection (`gemcad_viewer_open`).

--------------------------------------------------------------------------------

## 3. Modeling, Surfacing & Cross-Tool Handoff Rules

1.  **Strict Real-Kernel Passthrough (`STRICT_REAL_SOLVE = True`)**: Never
    fabricate mass, inertia, volume, or clearance figures. When `CNEXT.exe` or a
    Dassault license is unavailable on the paired host, surface the exact
    `capability_unavailable` payload.
2.  **Coupled Constraints & Class-A Preservation**: Propagate parameter and
    tolerance edits across coupled mating parts and preserve frozen reference
    datums and Class-A GSD surfaces unless explicitly authorized to edit them.
3.  **Neutral `.STEP` Handoff**: Use `catia_inspect_and_export` to hand off
    verified `.STEP` B-Rep assemblies cleanly to `gemcad_viewer_open`,
    `calculix_gmsh_run_fea`, `blender_studio_render`, or cross-suite CAD tools.

--------------------------------------------------------------------------------

## 4. Verification Status, Parametric-by-Default & Gotchas

-   **Verification Status (`verified_live` on 3DEXPERIENCE R2026x `B428` &
    R2027x On Cloud `B429_Cloud`)**: Verified live end-to-end against Dassault
    3DEXPERIENCE R2026x (`B428`) and R2027x On Cloud (`B429_Cloud`) for
    non-destructive live attach, `Quit()`/ENOVIA save guards, parametric Part
    Design (`Pad`/`Pocket`/`Parameters`/`Relations` sweep), `InertiaService` /
    `MeasurableService` analytical mass/volume parity, `CATScript` execution,
    and SQLite `model_db` hydration (CATIA V5 `CNEXT.exe` remains optimistically
    enabled pending a live V5 host). Run a fast single-part check +
    `catia_inspect_and_export` mass/`.STEP` audit before multi-step mutations.
-   **Parametric-by-Default**: Create named `Part.Parameters` (`CreateDimension`
    / `CreateLength` / `CreateAngle`) and link feature dimensions via
    `Part.Relations.CreateFormula` using
    `part.Parameters.GetNameToUseInRelation(param)` rather than hardcoded
    numeric literals so CATIA engineers can sweep values natively in the
    specification tree (`param.ValuateFromString("16mm")` + `part.Update()`).
-   **COM STA & Cleanup Gotcha**:
    -   *Symptom*: Calling `CATIA.Quit()` or leaving hidden objects un-restored
        disrupts an engineer's active desktop `CNEXT.exe` session.
    -   *Root cause*: `CATIA.Application` attaches to the running desktop STA
        singleton.
    -   *Rule*: Wrap visibility, active-document, and temporary selection edits
        in `try` / `finally`, and never call `CATIA.Quit()` on user sessions.
-   **3DEXPERIENCE R2026x (`B428`) & R2027x (`B429_Cloud`) Login Modal,
    Workbench Launch & Local-Open Gotcha**:
    -   *Symptom*: `attach_live` reports `session_busy` (`#32770` `"Platforms"`
        dialog) or `GetActiveObject` fails with `MK_E_UNAVAILABLE (-2147221021)`
        before tenant sign-in; launching bare `-monoapp` without `-workbench` or
        calling `PLMNewService.PLMCreate("3DPart", ...)` under the Mechanical
        Designer role pops `#32770` `"Licensing: Operation not authorized"`; and
        local `.CATPart`/`.CATProduct` `Documents.Open` is unsupported.
    -   *Root cause*: `3DEXPERIENCE.exe` registers `CATIA.Application` via
        `DSYAdmRegSrv.exe` and ships a co-located internal `CNEXT.exe` under
        `B428`/`B429_Cloud\win_b64\code\bin`, but only checks out a workbench
        role license and publishes its ROT COM server when launched with a
        workbench (`CATSTART.exe -run 3DEXPERIENCE.exe` with
        `-workbench PrtCfg`), which reuses the cached cloud session and opens a
        live 3D Part even without clicking through the browser.
    -   *Rule*: Launch 3DEXPERIENCE with the target workbench flag (e.g.
        `-workbench PrtCfg` for Part Design) or have the engineer open their
        target 3DShape/Product first, then attach via `mode="attach_live"` (and
        never call `PLMPropagateService`/`.Propagate()` on user sessions).
    -   *Evidence*: Live Windows 11 CATIA 3DEXPERIENCE R2026x (`B428`) and
        R2027x On Cloud (`B429_Cloud`) runtime probes.
-   **3DEXPERIENCE R2026x/R2027x (`B428`/`B429_Cloud`) Chrome & Toast Window
    Gotcha**:
    -   *Symptom*: Naive Win32 owned-window enumeration flags `3DEXPERIENCE.exe`
        as `session_busy` even when no user modal dialog is open.
    -   *Root cause*: `3DEXPERIENCE.exe` hosts modeless owned MFC windows
        (`PopupFatherWindow` `AfxWnd140u` and R2027x toast notifications
        `N/A [ l_CATDlgMfcLongHelp ]`) whose owner remains enabled.
    -   *Rule*: Filter out `PopupFatherWindow`, `l_CATDlgMfcLongHelp`, and
        IME/tooltip chrome, and only treat non-`#32770` owned windows as
        blocking modals when `IsWindowEnabled(owner) == 0`.
    -   *Evidence*: Live Windows 11 3DEXPERIENCE R2026x (`B428`) and R2027x
        (`B429_Cloud`) smoke passes.
-   **3DEXPERIENCE R2027x (`B429_Cloud`) `InertiaService`, `MeasurableService`,
    Knowledgeware Formula & `CaptureToFile` Gotcha**:
    -   *Symptom*: V5-style `ie.Mass` / `meas.Volume` property reads return
        empty `mass_properties`, 1-arg `MeasurableService.GetMeasurable(body)`
        raises a parameter-count COM error, `CreateFormula` with backticked
        names evaluates silently to `""`, and `CaptureToFile(4, "...png")`
        writes raw BMP bytes (while format `0` writes CGM).
    -   *Root cause*: On 3DEXPERIENCE R2027x (`B429_Cloud`), `Inertia` exposes
        zero-arg methods (`GetVolume()` m^3, `GetArea()` m^2, `GetMass()` kg,
        `GetCOGPosition(0,0,0)` m); `MeasurableService.GetMeasurable(body, 11)`
        requires `iType=11` (`MeasurableVolume`) and `GetCOfG(0,0,0)` returns
        millimeters directly; Knowledgeware formulas expect
        `part.Parameters.GetNameToUseInRelation(param)`; and `CatCaptureFormat`
        has `4=BMP`, `5=JPEG` with no native PNG enum.
    -   *Rule*: Use `catia_inspect_and_export` (which handles both V5 and 3DX
        methods and converts BMP captures to real PNG), pass
        `GetNameToUseInRelation(param)` to `CreateFormula`, and sweep values via
        `param.ValuateFromString("...")` followed by `part.Update()`.
    -   *Evidence*: Live 3DEXPERIENCE R2027x On Cloud (`B429_Cloud`) TypeLib
        introspection and exact analytical mounting-flange sweep verification.
