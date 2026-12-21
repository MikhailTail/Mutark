# Blender Studio & BYO Blender Lab MCP Playbook (`gemcad-blender`)

This playbook covers first-class Blender workflows via `adapter="opensource"`:
headless CAD-to-Blender studio rendering, stateful `.blend` round-trip editing,
3D format export, and the optional Bring-Your-Own (BYO) official **Blender Lab
MCP** live-GUI proxy.

## 1. License & Execution Model (Strict Subprocess Isolation)

-   **Headless Blender CLI (`blender`, GPL-2.0-or-later):** Runs strictly as an
    isolated user-installed OS subprocess (`blender -b --factory-startup`).
    Never bundled, never auto-installed, and never imported in-process as `bpy`.
    Works on Blender 4.x and 5.x with **no add-on** and **no open GUI**.
-   **Official Blender Lab MCP (`blender-mcp`, GPL-3.0-or-later, Blender
    5.1+):** Strictly BYO via `blender_mcp_execute` (lazy `stdio` JSON-RPC 2.0
    proxy). Never auto-downloads, runs `pip install`, or modifies
    `~/.blender-mcp`.
-   **Do not install PyPI `blender-mcp`:** That is an unrelated community
    package whose socket framing can differ from the official Blender Lab
    add-on. Direct users to https://www.blender.org/lab/mcp-server/ instead.
-   **Standalone Blender plugin precedence:** If a separate standalone Blender
    plugin's MCP tools are already connected in the current session, use those
    tools directly for interactive live-GUI edits (to avoid contending on the
    add-on's loopback port) and use `blender_studio_render` for headless `.step`
    → `.blend` preparation and batch rendering.

## 2. Binary Discovery & Setup

-   **`blender` discovery order:** `GEMCAD_BLENDER_BIN` → `BLENDER_PATH` → macOS
    `/Applications/Blender.app/Contents/MacOS/Blender` and
    `~/Applications/Blender.app/Contents/MacOS/Blender` → portable/local Linux
    builds (`~/.gemini/gemcad_tools/blender*`, `~/.local/opt/blender*`,
    `~/.local/bin/blender`, `/opt/blender*`) → Windows
    `Blender Foundation\Blender*` / `C:\Tools\Blender*` → `PATH`.
-   **`blender-mcp` discovery order:** `GEMCAD_BLENDER_MCP_BIN` →
    `~/.blender-mcp/{bin/blender-mcp,Scripts/blender-mcp.exe}` →
    `~/.local/bin/blender-mcp` → `PATH`. When `blender-mcp` sits inside a venv,
    `BLENDER_PATH` (and Windows `blender.crt` on `PATH`) are derived
    automatically from `pyvenv.cfg` if unset.

## 3. Headless Studio & Stateful `.blend` Editing (`blender_studio_render`)

### 3.1 Turnkey CAD → `.blend` Handoff & Rendering

-   Pass `.step`/`.stp` (auto-tessellated via OpenCASCADE/XCAF preserving
    per-solid RGB colors and `mm → m` scaling), `.stl`, `.obj`, or `.glb` in
    `input_files_json`.
-   Modes: `mode="studio_hero"` (default), `"exploded"` (`explode_distance_mm`),
    `"cutaway"` (`section_plane="quarter"|"xz"|"yz"| "xy"`,
    `section_offset_mm`), or `"custom_script"`.
-   **Always persist a workspace `.blend` when handing off for interactive
    look-dev:** pass `save_blend_path="renders/scene.blend"` (relative paths
    resolve against `working_dir` if set, else scratch; directory paths append
    `<stem>.blend`; external images are packed with `bpy.ops.file.pack_all()`
    before saving). Inspect `warnings` for any save or export errors.
-   **Fast iteration:** Use `draft=True` (`640×480`, `<= 32` adaptive samples)
    and batch all angles in one Blender process via
    `views_json='["iso","top","front","side"]'` (or `az_deg`/`el_deg` dicts).
    Switch to `draft=False` for final hero shots or `output_format="gif"|"mp4"`
    turntables.

### 3.2 Stateful Multi-Turn `.blend` Editing (No Forced Render)

1.  **Create or import once** with `save_blend_path="scene.blend"` (set
    `render=False` to skip Cycles if you only need to stage the scene).
2.  **Iterate turn-by-turn** by passing `blend_file="scene.blend"`,
    `save_blend_path="scene.blend"` (or a versioned path), and `python_code` or
    `script_path`. Existing world lighting, cameras, and objects are preserved
    (do not call `clear_scene()`).
3.  **Inspect geometry without rendering:** `render=False` returns
    `scene_summary` containing `collections`, `cameras`, `total_object_count`,
    and up to 200 per-object entries (`name`, `type`, `parent`, `collections`,
    `location_m`, `dimensions_m`, `bbox_min_m`, `bbox_max_m`, `polygons`,
    `materials`, `visible`).
4.  **Preview interactively in the 3D viewport:** pass
    `export_path="preview.glb"` (also supports `.gltf`, `.stl`, `.obj`, `.fbx`,
    `.usd`, `.usdc`, `.usda`) and call `gemcad_viewer_open` on the exported
    `.glb`.
5.  **Render engine & device:** Pass `engine="CYCLES"` (default), `"EEVEE"`, or
    `"WORKBENCH"`, and `device="cpu"` (default), `"auto"`, or `"gpu"`
    (`"auto"`/`"gpu"` probes `OPTIX`, `CUDA`, `HIP`, `ONEAPI`, and `METAL`,
    resetting to `NONE` and falling back to CPU when no GPU is available).

### 3.3 Pre-Loaded `python_code` Helpers

`configure_cycles_studio(samples=64, res_x=1600, res_y=1200, engine="CYCLES",
device="cpu", preserve_world=False, ...)`,
`import_cad_mesh(filepath, name=..., mat=..., scale=0.001, ...)`,
`make_satin_plastic`, `make_frosted_translucent_pc`, `make_metal`,
`make_ar_cover_glass_mat`, `make_ips_screen_mat` + `create_uv_quad`,
`make_dual_ray_led_mat`, `make_pcb_mat`, `make_li_po_pouch_mat`,
`create_studio_cyclorama(..., floor_z=0.0)`,
`setup_studio_softbox_rig(..., target_center=(0.0, 0.0, 0.025))`, and
`add_studio_camera(..., target=(0.0, 0.0, 0.0))`.

## 4. Live GUI Editing via BYO Official Blender Lab MCP (`blender_mcp_execute`)

-   **Check readiness first:** `blender_mcp_execute(action="status")` (never
    spawns `blender-mcp`; reports `cli_binary`, `blender_binary`, and whether
    the add-on is listening on loopback port `9876`).
-   **Discover tools before calling:** Run `action="list_tools"` and invoke
    discovered tools with `action="call_tool"`, `mcp_tool_name=...`,
    `arguments={...}`. Convenience actions `action="execute_code"` and
    `action="get_scene_info"` dynamically resolve the server's actual tool name.
-   **Live-session safety:** Never call `bpy.ops.wm.read_factory_settings()` in
    a live GUI session — it unloads the Blender Lab MCP add-on
    (`blender_mcp_execute` rejects it). Clear individual objects directly
    instead.
-   **When unavailable:** If `status="capability_unavailable"` or the add-on is
    not listening, tell the user to install/open Blender and enable the official
    Blender Lab MCP add-on (https://www.blender.org/lab/mcp-server/), or offer
    to continue headlessly with `blender_studio_render`.
-   **Teardown:** Call `action="close"` (or `"restart"`) if the user restarts
    Blender or updates the add-on.

## 5. Verified Gotchas (P7)

-   **EEVEE engine identifier changed back in Blender 5.0**
    -   *Symptom:* Setting `scene.render.engine = "BLENDER_EEVEE_NEXT"` raises
        `TypeError` on Blender 5.0+.
    -   *Root cause:* Blender 4.2–4.5 used `BLENDER_EEVEE_NEXT`; Blender 5.0
        renamed it back to `BLENDER_EEVEE`.
    -   *Rule:* Pass `engine="EEVEE"` to `blender_studio_render` (or try
        `BLENDER_EEVEE_NEXT` then `BLENDER_EEVEE` in custom scripts).
    -   *Evidence:* Blender 5.0.1 headless probe (2026-12-16).
-   **`use_persistent_data` lives on `scene.render`, not `scene.cycles`**
    -   *Symptom:* `AttributeError` on `scene.cycles.use_persistent_data`.
    -   *Root cause:* Blender moved persistent data to `scene.render`.
    -   *Rule:* Guard with `hasattr(scene.render, "use_persistent_data")` or use
        `configure_cycles_studio`.
    -   *Evidence:* Blender 4.x/5.x studio driver regression test.
-   **`setup_studio_softbox_rig` takes `target_center`, not `target`**
    -   *Symptom:* `TypeError: unexpected keyword argument 'target'`.
    -   *Root cause:* Helper signature uses `target_center=(x, y, z)`.
    -   *Rule:* Always call
        `setup_studio_softbox_rig(..., target_center=(0.0, 0.0, 0.025))`.
    -   *Evidence:* Plugin invariant suite (`gemcad_plugin_invariants_test`).
-   **Reset Cycles `compute_device_type` when falling back to CPU**
    -   *Symptom:* Probing `CUDA`/`HIP`/`ONEAPI` on CPU-only Linux returns CPU
        devices under `cprefs.devices` and leaves the last GPU backend selected.
    -   *Root cause:* `cprefs.devices` lists CPU alongside GPU backends.
    -   *Rule:* Filter `d.type == backend` strictly and reset
        `cprefs.compute_device_type = "NONE"` before setting
        `scene.cycles.device = "CPU"`.
    -   *Evidence:* Blender 5.0.1 headless probe on CPU-only Linux (2026-12-16).
