---
name: gemcad-opensource
description: >-
  Open-source CAD, 3D printing, PCB, FEA, SPICE, physics, and 3D rendering
  (Build123d, CadQuery, FreeCAD, OpenSCAD, KiCad, CalculiX/Gmsh, Ngspice,
  MuJoCo, Blender Cycles/EEVEE/bpy/blender-mcp, maker_cots; .FCStd, .scad,
  .kicad_pcb, .cir, .inp, .blend, .fbx, .usd). Use when open-source tools are
  requested or no Pro suite is available; don't silently replace Pro CAD/ECAD.
metadata:
  publisher: google
---

# GemCAD Open-Source CAD, ECAD & CAE/FEA Guide (`adapter="opensource"`)


GemCAD's `opensource` adapter enables zero-license 3D parametric B-Rep CAD, CSG
modeling, 3D FEA, PCB layout/DRC, SPICE simulation, opt-in MuJoCo physics
checks, and Blender Cycles rendering on Linux, macOS, and Windows workstations.

## 1. Core Principles, License Hygiene & ABI Isolation

1.  **Strict Real-Kernel Rule (`STRICT_REAL_SOLVE = True`)**:
    -   Every geometry, metrology, FEA, DRC, and SPICE call executes the genuine
        native kernel (`FreeCAD`/`OpenCASCADE`, `Build123d`/`CadQuery`/`OCP`,
        `openscad`, `gmsh` CLI + `ccx`, `kicad-cli`/`pcbnew`, `ngspice`).
    -   Never fabricate volume, stress, modal, DRC, or SPICE numbers. Call
        `os_cad_capabilities_audit()` first; open-source packages and CLI apps
        are **optional user-managed tools (never hard dependencies)** — ask the
        user before running `gemcad_setup(adapter="opensource",
        install_missing_packages=True, skip_apt=True)` (which installs only
        permissive Python CAD packages into `${GEMCAD_DATA_DIR}/venv` on Linux,
        macOS, and Windows), and present separate copyleft CLI apps (`FreeCAD`,
        `OpenSCAD`, `KiCad`, `Gmsh`, `CalculiX`, `Blender`) only as optional
        user-installed suggestions.
2.  **User Venv Location, Permissive Python Stack & OCCT/NumPy Isolation**:
    -   Auto-provisioned packages install strictly into
        `${GEMCAD_DATA_DIR}/venv` (or `~/.cache/gemcad/venv`) — **never inside
        `${PLUGIN_ROOT}`** — using permissive PyPI packages only (`build123d`,
        `cadquery-ocp==7.9.3.1.1`, `cadquery`, `bd_warehouse`, `ezdxf`,
        `trimesh`, `numpy`, `scipy`, `shapely`, `rtree`, `manifold3d`, `coacd`,
        `mujoco`, `pyvista`, `kiutils`, `skidl`).
    -   **Process-Isolated GPL/LGPL CLI Binaries**: `freecadcmd`, `kicad-cli`,
        `openscad`, **`gmsh` (`gmsh -3 ...` CLI subprocess — never in-process
        Python bindings)**, `ccx`, `ngspice`, and `blender` run strictly as
        separate user-installed OS subprocesses (see `TOOL_LICENSES.md`) with
        headless env (`VTK_DEFAULT_OPENGL_WINDOW=vtkEGLRenderWindow`,
        `QT_QPA_PLATFORM=offscreen`, `MUJOCO_GL=osmesa`,
        `PYOPENGL_PLATFORM=osmesa`, `LIBGL_ALWAYS_SOFTWARE=1`,
        `OPENBLAS_NUM_THREADS=1`).
    -   Keep `cadquery-ocp` pinned to **`7.9.3.1.1` (`<7.9.4`)** inside the
        isolated venv away from system `freecad-python3` (`numpy==1.26.4` +
        system OCCT) to prevent OCCT/NumPy ABI conflicts.
    -   **Custom Venv / Conda**: Set `GEMCAD_OPENSOURCE_PYTHON` (exact path to
        `python`/`python.exe`) or `GEMCAD_OS_VENV` (venv root) in your shell or
        MCP server `env`.
3.  **Pro-First Guard**: Always check `gemcad_status()` on vendor-neutral
    prompts; never silently substitute `Build123d`, `ezdxf`, or `KiCad` when the
    engineer asked for or has an active Pro commercial tool (`SOLIDWORKS`, `NX`,
    `Creo`, `Allegro`, `Inventor`/`Fusion`/`AutoCAD`).


## 2. Core Open-Source Tools & Modeling Patterns

### 2.1 `os_cad_capabilities_audit()`

Audits installed binaries and permissive Python modules (`build123d`,
`cadquery`, `OCP`, `bd_warehouse`, `freecadcmd`, `openscad`, `gmsh` CLI, `ccx`,
`mujoco`, `coacd`, `kicad-cli`, `kiutils`, `skidl`, `ngspice`, `blender`,
`trimesh`, `manifold3d`, `ezdxf`, `pyvista`).

### 2.2 `freecad_execute_python(...)` & `openscad_build_and_render(...)`

-   **FreeCAD**: Runs headless FreeCAD (`Part`, `PartDesign`, `Sketcher`),
    exports `.FCStd`/`.STEP`/`.STL`, extracts OpenCASCADE metrology, and renders
    a 4-view PNG. Build additive solids first (`fuse`), cut bores/slots next
    (`cut(...).removeSplitter()`), and apply `makeFillet`/`makeChamfer` last so
    edge indices stay stable.
-   **OpenSCAD**: Compiles `.scad` CSG models to `.stl` + `.off` with 4-view
    renders and signed-volume/manifold checks. Set `$fn = 64;` or higher on
    cylinders.

### 2.3 `cadquery_or_build123d_execute(...)`

Executes parametric `build123d` or `cadquery` scripts against `OCP` OpenCASCADE
with `BRepCheck_Analyzer` + `ShapeFix_Shape` healing, `.STEP`/`.STL`/`.SVG`/PNG
export, `joint_constraint_summary`, watertightness check
(`boundary_half_edges == 0`), optional `export_per_solid_stls=True`
(`per_solid_stls` manifest for multi-material Blender renders),
`save_script=True` / `persist_script_path`, and
`section_plane="quarter"|"xz"|"yz"|"xy"` + `section_offset_mm`.

```python
from build123d import *
with BuildPart() as bp:
  Box(60.0, 40.0, 10.0)
  with Locations(bp.faces().sort_by(Axis.Z)[-1]):
    Cylinder(radius=10.0, height=12.0)
  with Locations((0, 0, 0)):
    Hole(radius=4.0)
part = bp.part
```

*(CadQuery `engine="cadquery"`: assign a `cq.Workplane` / `cq.Assembly` to
`result`.)*

-   **Build123d Rules & Zero-Retry Diagnostics**:
    1.  `BuildPart` (3D solids & ops), `BuildSketch` (2D closed shapes +
        `make_face()`), `BuildLine` (1D curves only — never `Circle`/
        `Rectangle`). Builders/shapes are `PascalCase`; operations (`extrude`,
        `fillet`, `chamfer`, `revolve`, `loft`, `sweep`, `make_face`) are
        `lowercase`.
    2.  `engine="build123d"` pre-imports `bd`, `Shape`, `Compound`, `Solid`,
        `Shell`, `Face`, `Wire`, `Edge`, `Vertex`, `ShapeList`, `Axis`, `Plane`,
        `Location`, `Pos`, `Rot`, `Vector`, `Mode`, `Align`, `GeomType`,
        `SortBy`, `Select`, and `OCP`. Returning a `ShapeList`/`list`/`tuple`
        filters null `TopoDS_Shape` items and wraps into `Compound(...)`;
        empty/null outputs fail fast with `empty_or_null_shape`.
    3.  On `IndexError` or fillet/chamfer failure, inspect
        `geometry_diagnostics` / `selector_diagnostics` (`min_edge_length_mm`,
        topology counts, bbox) with zero silent retries; keep fillet/chamfer
        radii `< 0.5 * min_edge_length_mm` and verify closed coplanar
        `BuildLine` wires to avoid `StdFail_NotDone`.
    4.  **No Silent Fallbacks & `Mode.PRIVATE` Cutters**: Never catch
        `revolve`/`sweep`/`loft`/`fillet` errors to substitute primitive boxes.
        Inside `with BuildPart():`, build temporary cutters with
        `mode=Mode.PRIVATE` (or outside the block) so they do not fuse via
        default `Mode.ADD`.
-   **High-Value Context Flags & Workflows**:
    -   `inspect_context_path`: Pass a `.pdf` drawing (220-DPI overlapping
        half/quadrant crops + text tokens), `.step`/`.stp`
        (`planar_faces_top25`, `cylindrical_surfaces_top25`, `bounding_box_mm`),
        or `.stl` (plus `orthogonal_silhouettes` and cross-sections) instead of
        ad-hoc dumps.
    -   `reference_stl_path`: Bidirectional `cKDTree` mesh comparison
        (`chamfer_distance_mm`, `f_score_1mm`, `surface_f1_05mm`,
        `volume_ratio`, and localized 3D residual coordinates).
    -   **2D Drawings, `.STEP`/`.STL` Edits & Shelled Enclosures**: Execute a
        concise (`60–150` lines) parametric baseline first and confirm
        Third-Angle bends/reliefs on renders. When modifying an existing
        `.step`/`.stl`, measure via `inspect_context_path` /
        `gemcad_query_model_db` and import + boolean/face-edit unchanged
        geometry rather than redrawing from scratch, deriving mating axes from
        post-transform faces/`Joint`s (not pre-rotation `Z`). On shelled
        enclosures, verify pocket/vent wall clearances via
        `gemcad_check_step(checks=["dfm"], process=...)` and inspect a
        `section_plane` cut through pockets/vents via `read_file`.

### 2.4 `calculix_gmsh_run_fea(...)`

Prefer commercial FEA/CFD solvers (`sw_run_cosmos_fea`,
`ansys_mechanical_or_fluent_run`, `abaqus_or_floefd_run`,
`comsol_or_matlab_batch_run`) whenever licensed; use `calculix_gmsh_run_fea` for
zero-license open-source FEA.

-   Invokes **Gmsh** strictly as an isolated OS CLI subprocess
    (`gmsh -3 -order 2 -format inp`), preferring 10-node quadratic `C3D10`
    tetrahedra (with `.geo` OCC face sewing and `BooleanFragments` for
    multi-solid assemblies, plus optional permissive `OCP`-only STEP sewing
    fallback), strips 1D/2D surface elements, and solves `*STATIC` (including
    coupled CTE `delta_t_celsius`), `*FREQUENCY`, `*BUCKLE`, or `*HEAT TRANSFER`
    (`study_type="thermal"`, e.g. `heat_power_w=5.0`, `sink_temp_c=25.0`,
    `thermal_conductivity_w_mk=205.0`).
-   **Raw `.inp` Deck Passthrough (Multi-Material, Contact & Bolt Preload)**:
    Pass `custom_inp_path` (or a `.inp` path in `step_file_path`) or
    `custom_inp_content` to execute a user-authored CalculiX deck directly with
    `ccx` (no `gmsh` required), preserving relative `*INCLUDE` files and
    returning parsed `.frd`/`.dat` results, `.sta` convergence diagnostics,
    `fea_trust`, and 3D contour renders for multi-material, `*CONTACT PAIR`,
    `*TIE`, and `*PRE-TENSION SECTION` bolted-assembly studies.

Quantity       | `.STEP` / `ccx` Unit | Conversion Formula
:------------- | :------------------- | :-----------------
Length / Force | `mm` / `N`           | Native `.STEP` / `total_force_n`
Stress / $E$   | `MPa` (`N/mm^2`)     | `youngs_modulus_mpa` (`68900.0` Al 6061)
Density $\rho$ | `tonne/mm^3`         | `density_kg_m3 * 1e-12` (`2.7e-9` Al 6061)
Thermal Power  | `mW` (`N*mm/s`)      | `heat_power_w * 1000.0` (`sink_temp_c` °C)

-   **First-Principles Physics Sanity Check, `fea_trust` & STEP DFM**: Always
    verify `fea_trust` (equilibrium, convergence, BC singularities) and hand
    bounds against the project's domain FoS target (never assume a default FoS).
    On `gemcad_check_step(checks=["dfm"], ...)`, pass the actual manufacturing
    `process` (`'cnc'`, `'sheet_metal'`, `'injection_molding'`, `'die_casting'`,
    `'fdm'`, or omit for measurement-only `'general'`), override
    `assumptions_json` (`describe_assumptions=True`), triage via
    `failure_context`/`failure_class`/`evidence`, and pass
    `compare_with=<baseline.step>` to `gemcad_viewer_open` for 3-way B-Rep
    overlays.
-   **ECAD -> MCAD / Thermal `.step` Bridge**: Export a populated 3D PCB via
    `kicad_pcb_and_drc(..., export_step=True)` and pass `<stem>_pcb.step`
    directly to Build123d/FreeCAD/Pro CAD or
    `calculix_gmsh_run_fea(study_type="thermal", heat_power_w=5.0,
    sink_temp_c=25.0)`.

### 2.5 `kicad_pcb_and_drc(...)` & `ngspice_run_simulation(...)`

-   **KiCad PCB & DRC**: Drives `kicad-cli`, `kiutils`, `skidl`, and `pcbnew`
    for PCB creation, JSON DRC (`violation_count == 0`,
    `unconnected_count == 0`), Gerber/drill packs, raytraced 3D renders, and 3D
    `.STEP` export (KiCad 10+ natively imports Allegro `.brd` boards).
    -   **Clean Octilinear Routing**: Route tracks with `route_octilinear_clean`
        and `simplify_collinear_and_chamfer_45` (never emit staircase traces).
    -   **Preserve Power-Rail Ampacity**: Never clamp `POWER_HIGH`/`POWER_RAIL`
        trace widths or via sizes down to signal minimums.
-   **Analog SPICE & Power Conversion (`gemcad-spice-power`)**:
    -   Cross-reference the **`gemcad-spice-power`** skill for Buck, Boost,
        4-Switch Buck-Boost, and LDO sizing (`dcdc_sizer` /
        `gemcad_power_and_spice_calc`), resistor divider tolerance, I2C pull-up
        rise time, RC/LC rail filters, schematic-screenshot transcription, and
        closed-loop `ngspice_run_simulation` (`ngspice -b`) verification.

### 2.6 `blender_studio_render(...)` & `blender_mcp_execute(...)`

For full headless studio, stateful `.blend` editing, export, GPU/EEVEE, and BYO
official Blender Lab MCP workflows (including Blender 5.0+ verified gotchas),
read **`references/gemcad-blender.md`** (also returned as `gemcad-blender` in
`recommended_skill_paths`).

-   **Headless (`blender_studio_render`):** Renders Cycles/EEVEE hero, exploded,
    cutaway, multi-angle (`views_json`, `draft=True`), and `.gif`/`.mp4`
    turntables from `.step`/`.stl`/`.obj`/`.glb` (auto-tessellating `.step` with
    XCAF RGB colors). Supports `blend_file`, `save_blend_path` (with
    `pack_all()` for handoff), `render=False` (fast edit/inspect/export with
    per-object `scene_summary`), `export_path`
    (`.glb`/`.gltf`/`.stl`/`.obj`/`.fbx`/`.usd` for `gemcad_viewer_open`),
    `engine`, and `device` (`"cpu"`/`"auto"`/`"gpu"`). In custom scripts, call
    `setup_studio_softbox_rig(..., target_center=(0.0, 0.0, 0.025))` and rely on
    `configure_cycles_studio`.
-   **BYO Live GUI (`blender_mcp_execute`):** Lazily proxies a user-installed
    official Blender Lab `blender-mcp` server (Blender 5.1+, never
    auto-installed). If a standalone Blender plugin is already connected, prefer
    it directly for live-GUI edits and use `blender_studio_render` for headless
    STEP → `.blend` prep.

### 2.7 `cots_search_and_fetch_part(...)` & Built-In `maker_cots`

Uses GemCAD's 4-pillar ToS-compliant COTS engine (see **`gemcad-cots`** skill):

1.  Built-in **`maker_cots`** robotics/maker library (`sg90`, `mg996r`,
    `n20_gearmotor`, `gt2_20t_pulley`, `cubemars_ak60_6`,
    `bearing_608`/`625zz`/`6806_2rs`, `iso_shcs_m2..m8`,
    `heat_set_insert_m2..m5`, `fdm_clearance_rules` teardrop/snap-fit/boss math,
    `raspberrypi_pi_5`, `realsense_d435i`, `xiao_esp32s3_sense`, `buck_5v5a`,
    `xt60e_m`, `potentiometer_wh148`, `oled_1_3_i2c`), ISO/DIN/JEDEC parametric
    B-Rep, and local installed KiCad/FreeCAD libraries + open Git CAD repos.
2.  User-configured official DigiKey/Mouser/Nexar APIs.
3.  Official distributor web search URLs (zero scraping / zero CAPTCHA bypass).
4.  Explicit local STEP/STL & PDF ingest (`action="ingest_local"`).
5.  Always batch 2+ parts in one `batch_parts=[...]` call. When `build123d` is
    not installed yet, spec/mating metadata returns with
    `geometry_skipped_reason="build123d_not_installed"` (pass
    `require_3d_geometry=False` for spec-only `status="ok"`).

## 3. Assemblies, `bd_warehouse`, Containment & Opt-In MuJoCo

-   **Real Standards Primitives (`bd_warehouse`)**: Never fake bearings, gears,
    or fasteners with flat cylinders. Instantiate `bd_warehouse.bearing`
    (`SingleRowDeepGrooveBallBearing`, `PressFitHole`), `bd_warehouse.gear`
    (`SpurGear`, `HelicalGear`, `BevelGear`, `InvoluteToothProfile`),
    `bd_warehouse.retaining_ring` (`InternalSnapRing` DIN 472,
    `ExternalSnapRing` DIN 471, `RetainingRingGroove`), `bd_warehouse.fastener`
    (`SocketHeadCapScrew`, `HexNut`, `HeatSetNut`, `ClearanceHole`, `TapHole`,
    `CounterBoreHole`), and `bd_warehouse.o_rings` (`ORing` ISO 3601). For
    custom wave-generator or crossed-roller bearings, revolve true toroidal or
    90° V-groove raceways with axial retaining shoulders.
-   **Joints, Interference, Connectivity & Containment**:
    -   Connect sub-parts via `build123d` `Joint`s (`RigidJoint`,
        `RevoluteJoint`, `CylindricalJoint`, `LinearJoint`, `BallJoint`) or
        `cq.Assembly` mates (`joint_constraint_summary`).
    -   Verify `assembly_interference_audit["interference_free"] == True` and
        `mechanically_connected == True` (`floating_solids == []`). Fix
        `disconnected_components` and `near_miss_gaps` (2–100 µm) by modeling
        true seating faces/shoulders — never shrink mating parts by microns or
        inject fake synthetic risers (for rigid-flex PCBs and multi-board
        stacks, derive mating planes directly from B-Rep `bounding_box` bounds).
    -   Pass `enclosure_solid_indices` on enclosed assemblies to confirm
        `spatial_audit_passed == True`.
    -   Declare intentional interference fits (e.g. `H7/p6`) at true size via
        `declared_interferences_json='[{"solids": [3, 7], "max_penetration_mm":
        0.03, "note": "H7/p6 stator press-fit"}]'` (default bound `0.05 mm`,
        hard cap `0.2 mm`; deeper overlaps still fail).
    -   Inspect `section_plane="quarter"` (`section_cut_png`) and cutaway
        renders via `read_file`.
-   **Opt-In MuJoCo Contact Audit & Physics Check**:
    -   Use `maker_cots.mujoco_audit.audit_mjcf_or_urdf(xml_path_or_str)` (pure
        opt-in — zero `plan.json` locks) to verify MJCF/URDF mass & inertia
        triangle-inequality sanity, joint limit ranges, resting contact
        penetration depth, and optional live MuJoCo gravity/actuation stability.
    -   Pass `run_physics_check=True` (`physics_fixed_solid_indices="0"` or
        `"largest"`) to `cadquery_or_build123d_execute` on multi-body mechanisms
        to verify `physics_check["all_bodies_retained"] == True` (complements,
        never replaces, CAD joints and `mechanically_connected == True`).

## 4. Verification & Visual Sign-Off

-   **`gemcad_check_step`**: Audit exported `.step` files for B-Rep validity,
    overlaps, connectivity, opt-in DFM (`process`, `nozzle_width_mm`,
    `declared_support_zones`), `insertion_checks_json`, and `fasteners_json`
    (optional head clearance/flushness, thread engagement, blind bottoming,
    `hole_class`).
-   **Task-Specific Assertions & Visuals**: Assert mechanism-specific invariants
    (multi-pose sweeps, bore margins, seals) directly on real B-Rep solids in
    the Build123d script (or `maker_cots.mujoco_audit`). Inspect multi-view +
    `section_plane="quarter"` renders via `read_file`, `gemcad_viewer_open`, or
    `blender_studio_render`.

## 5. BYO SolidCraft Bridge (`solidcraft_execute`)

Bring-your-own only (GemCAD never auto-downloads binaries; detects
`solidcraft-cli`, `GEMCAD_SOLIDCRAFT_CLI`, `.solidcraft` files, or
`127.0.0.1:27878`). Workflow: `action="status"` -> `find_commands` -> atomic
`batch` (auto-rollback) -> `inspect_design`/`measure`/`screenshot` -> `export`
(`step`/`stl`/`3mf`/`urdf`) -> inspect in `gemcad_viewer_open` or hand off to
CalculiX FEA and Blender. Complex tangent-chain fillets, variable blends, and
some assembly mirror/joint edge cases can fail — keep batches small and fall
back to Build123d/CadQuery or Pro CAD when needed.

## API Lookup

Before guessing Build123d or CadQuery signatures (or after an API error), call
`cad_api_lookup(suite="build123d", query="<symbol or error>")` (or
`suite="cadquery"`) for version-verified hints.
