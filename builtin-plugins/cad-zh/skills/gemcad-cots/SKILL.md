---
name: gemcad-cots
description: >-
  Sources COTS 3D STEP/STL models, KiCad footprints, mating specs, and
  datasheets from built-in maker_cots (servos, motors, bearings, sensors),
  ISO/DIN/JEDEC fasteners, local KiCad/FreeCAD libraries, official distributor
  APIs/links, and local STEP/PDF ingest. Don't use for custom CAD modeling.
metadata:
  publisher: google
---

# GemCAD COTS Catalog, Parametric Hardware & Local Ingest (`gemcad-cots`)


Use **`cots_search_and_fetch_part`** for Commercial Off-The-Shelf (COTS)
mechanical, robotics, mechatronic, optomechanical, and electronic components —
returning verified ISO-10303-21 `.STEP` B-Rep solids, `.STL` meshes, IPC-7351
`.kicad_mod` PCB footprints, 4-view inspection `.PNG` sheets, and engineering
datasheets (`.PDF`, `.JSON`, `.MD`) with exact mating hole, heat-set boss,
bearing fit, and PCB courtyard callouts.

## 1. The 4-Pillar Kosher COTS Architecture (Zero Scraping)

GemCAD strictly prohibits scraping distributor websites, bundling third-party
distributor SKU tables, or bypassing logins/CAPTCHAs. All COTS sourcing follows
four compliant pillars:

1.  **Pillar 1 — Local Parametric & Local Open Libraries (Zero Network
    Required)**:
    -   **`maker_cots` (Built-In Robotics & Maker Library)**: Datasheet-verified
        specs, mounting holes, clearances, and Build123d parametric builders
        for:
        -   **Servos**: `sg90`, `mg996r`
        -   **Motors & Drive**: `n20_gearmotor`, `gt2_20t_pulley`,
            `cubemars_ak60_6`
        -   **Bearings**: `bearing_608`, `bearing_625zz`, `bearing_6806_2rs`
        -   **Fasteners & FDM Rules**: `iso_shcs_m2..m8`,
            `heat_set_insert_m2..m5`, `fdm_clearance_rules` (teardrop holes,
            cantilever snap-fit strain/force, chamfered bosses, XY/Z clearance
            offsets across 10 FDM polymers)
        -   **Electronics & Robotics Modules**: `raspberrypi_pi_5`,
            `realsense_d435i`, `xiao_esp32s3_sense`, `buck_5v5a`, `xt60e_m`,
            `potentiometer_wh148`, `oled_1_3_i2c`
    -   **`iso_standards` (`bd_warehouse` + `build123d`)**: Standards-exact ISO
        4762/7380/10642/4017/4032/7089 fasteners, ISO 15 rolling bearings, DIN
        471/472 retaining rings, ISO 3601 / AS568 O-rings, ISO 53 involute
        gears, NEMA 17/23 steppers, metric T-slot/V-slot extrusions, Thorlabs
        Ø12.7 mm posts, and JEDEC / IPC-7351 IC packages (`SOIC`, `TSSOP`,
        `MSOP`, `QFN`, `DFN`, `LQFP`, `BGA`, `SOT-23`, `SOT-223`,
        `0201`–`2512`).
    -   **`local_libraries` & Open Git Repos**: Searches locally installed KiCad
        (`KICAD*_3DMODEL_DIR`, `/usr/share/kicad/3dmodels`), FreeCAD parts
        libraries, and `GEMCAD_LOCAL_COTS_DIRS` first, followed by public
        open-source Git repos (`kicad_3d`, `adafruit`, `sparkfun`,
        `freecad_library`).
2.  **Pillar 2 — User-Configured Official APIs**:
    -   When configured via `gemcad_service_connectors` + the inline
        `gemcad_manage_secrets` OS-keychain vault card (never pasting API keys
        into chat) or user environment credentials, queries official distributor
        APIs only:
        -   **DigiKey API v4**: `DIGIKEY_CLIENT_ID` + `DIGIKEY_CLIENT_SECRET`
        -   **Mouser Search API**: `MOUSER_API_KEY`
        -   **Nexar / Octopart GraphQL API**: `NEXAR_CLIENT_ID` +
            `NEXAR_CLIENT_SECRET`
3.  **Pillar 3 — Official Web URL Guidance**:
    -   Returns direct browser search URLs (`digikey.com`, `mouser.com`,
        `octopart.com`, `mcmaster.com`, `us.misumi-ec.com`, `thorlabs.com`,
        `lcsc.com`) so the engineer can inspect stock/pricing or download vendor
        CAD/PDFs manually without scraping or CAPTCHA bypass.
4.  **Pillar 4 — Explicit Local STEP / Datasheet Ingest
    (`action="ingest_local"`)**:
    -   Pass user-downloaded vendor `.step`/`.stp`/`.stl` and `.pdf` files via:
        `cots_search_and_fetch_part(action="ingest_local",
        local_step_path="/path/part.step", local_datasheet_path="/path/ds.pdf",
        part_number="MPN")`.
    -   Validates headers, copies into the session workspace, runs OpenCASCADE
        B-Rep metrology + STL tessellation + 4-view PNG preview, and registers
        the part for downstream assembly, FEA, and rendering.

## 2. Batch Multi-Part Fetching (`batch_parts=[...]`)

Whenever an assembly or PCB needs 2+ COTS parts, pass **`batch_parts=[...]`** in
a **single** `cots_search_and_fetch_part` call (avoiding 10–40 sequential
turns):

```json
{
  "batch_parts": [
    {"query": "Raspberry Pi 5", "catalog": "maker_cots"},
    {"query": "RealSense D435i", "catalog": "maker_cots"},
    {"query": "M3x10 socket head cap screw", "catalog": "iso_standards"},
    {"query": "608-2RS deep groove ball bearing", "catalog": "iso_standards"},
    {"query": "STM32G431 QFN-48", "catalog": "iso_standards"}
  ],
  "render_preview": true
}
```

-   Pass `export_formats="datasheet,footprint"` or `require_3d_geometry=False`
    for spec/mating-only calls that return `status="ok"` without requiring
    `build123d`. Use `length_mm` or `parameters_json` for custom linear
    extrusions, shafts, posts, standoffs, or fastener lengths.
-   If a proprietary module returns `status="not_found"`, never substitute an
    unrelated generic cylinder — download the official vendor STEP/PDF via
    Pillar 3 and ingest it with Pillar 4 (`action="ingest_local"`), or model
    directly from verified datasheet dimensions.

## 3. Standards Reference: Metric Mating Holes, Inserts & Bearings

Always verify against `mating_and_integration_specs` returned by the tool.

### 3.1 ISO 4762 Metric Socket Head Cap Screws (`iso_shcs_m2..m8`)

Thread Size     | Close Clearance Ø | Normal Clearance Ø (ISO 273) | Counterbore Ø × Depth | Tap Drill Ø
:-------------- | :---------------- | :--------------------------- | :-------------------- | :----------
**M2 × 0.4**    | `2.2 mm`          | `2.4 mm`                     | `4.4 × 2.4 mm`        | `1.6 mm`
**M2.5 × 0.45** | `2.7 mm`          | `2.9 mm`                     | `5.4 × 2.9 mm`        | `2.05 mm`
**M3 × 0.5**    | `3.2 mm`          | `3.4 mm`                     | `6.5 × 3.5 mm`        | `2.5 mm`
**M4 × 0.7**    | `4.3 mm`          | `4.5 mm`                     | `8.0 × 4.5 mm`        | `3.3 mm`
**M5 × 0.8**    | `5.3 mm`          | `5.5 mm`                     | `10.0 × 5.5 mm`       | `4.2 mm`
**M6 × 1.0**    | `6.4 mm`          | `6.6 mm`                     | `11.0 × 6.5 mm`       | `5.0 mm`
**M8 × 1.25**   | `8.4 mm`          | `9.0 mm`                     | `14.5 × 8.6 mm`       | `6.8 mm`

### 3.2 Tapered Brass Heat-Set Inserts for Thermoplastics (`heat_set_insert_m2..m5`)

Thread Size     | Insert Length | Recommended FDM Hole Ø | Min Boss OD | Min Hole Depth
:-------------- | :------------ | :--------------------- | :---------- | :-------------
**M2 × 0.4**    | `3.8 mm`      | `3.2 mm`               | `6.4 mm`    | `4.8 mm`
**M2.5 × 0.45** | `4.0 mm`      | `3.6 mm`               | `7.2 mm`    | `5.0 mm`
**M3 × 0.5**    | `5.7 mm`      | `4.0 mm`               | `8.0 mm`    | `6.7 mm`
**M4 × 0.7**    | `8.1 mm`      | `5.6 mm`               | `10.4 mm`   | `9.5 mm`
**M5 × 0.8**    | `9.5 mm`      | `6.4 mm`               | `12.0 mm`   | `11.0 mm`

### 3.3 ISO 15 Deep-Groove Ball Bearings

Designation         | Bore $d$  | OD $D$    | Width $B$ | Housing Shoulder Max Ø | Shaft Shoulder Min Ø
:------------------ | :-------- | :-------- | :-------- | :--------------------- | :-------------------
**625ZZ / 625-2RS** | `5.0 mm`  | `16.0 mm` | `5.0 mm`  | `13.6 mm`              | `7.4 mm`
**608ZZ / 608-2RS** | `8.0 mm`  | `22.0 mm` | `7.0 mm`  | `19.6 mm`              | `10.0 mm`
**6806-2RS**        | `30.0 mm` | `42.0 mm` | `7.0 mm`  | `40.0 mm`              | `32.0 mm`

### 3.4 Direct `bd_warehouse` Mating Cutters in Build123d

```python
from build123d import *
from bd_warehouse.fastener import SocketHeadCapScrew, CounterBoreHole

screw = SocketHeadCapScrew(size="M3-0.5", length=10.0, fastener_type="iso4762")
with BuildPart() as housing:
  Box(60.0, 40.0, 10.0)
  with Locations(housing.faces().sort_by(Axis.Z)[-1]):
    with GridLocations(46.0, 26.0, 2, 2):
      CounterBoreHole(fastener=screw, fit="Normal")
part = housing.part
```

## 4. End-to-End Integration Workflows

1.  **Maker / Robotics Enclosure & Structural FEA**: Batch-fetch `maker_cots`
    and `iso_standards` parts (`raspberrypi_pi_5`, `realsense_d435i`, `sg90`,
    `xt60e_m`, ISO bearings/gears/snap rings) -> apply `fdm_clearance_rules`
    (teardrop horizontal holes, snap-fit strain check, chamfered insert bosses)
    -> build housing in `cadquery_or_build123d_execute` or Pro CAD around exact
    `mating_and_integration_specs` -> verify zero collisions
    (`assembly_interference_audit`), section cuts (`section_plane="quarter"`),
    optional MuJoCo contact audit (`maker_cots.mujoco_audit`), and FoS (run
    commercial FEA first via `sw_run_cosmos_fea`,
    `ansys_mechanical_or_fluent_run`, `abaqus_or_floefd_run`, or
    `creo_run_simulate_fea` when available, or `calculix_gmsh_run_fea` when
    zero-license FEA is requested).
2.  **ECAD -> MCAD**: Source JEDEC packages / local KiCad 3D models or ingest
    vendor STEP/PDFs (`action="ingest_local"`) -> route PCB in
    `kicad_pcb_and_drc` -> export populated 3D `.STEP` -> verify enclosure fit
    and thermal FEA.
3.  **Studio Visualization**: Pass exported `.STEP`/`.STL` paths straight into
    `blender_studio_render` (native `.step` auto-tessellation with realistic PBR
    materials such as `anodized_metal`, `brushed_metal`, `brass`, `black_oxide`,
    `pcb_green`, `satin_plastic`) or `gemcad_viewer_open` for interactive 3D
    inspection.
