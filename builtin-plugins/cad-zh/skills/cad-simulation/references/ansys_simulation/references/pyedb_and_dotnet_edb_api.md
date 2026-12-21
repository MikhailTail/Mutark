# PyEDB & .NET EDB API Reference (`pyedb_and_dotnet_edb_api.md`)

This reference documents `pyedb` (gRPC and `.NET` `Ansys.Ansoft.Edb`) API
methods, backend differences, and verified fixes for headless PCB and package
database construction, port creation, cutout, and solver setup.

> [!WARNING] **Core Principle 1**: PyEDB frequently logs an informational
> warning and continues execution rather than raising an exception. **A return
> code of `True` or lack of exceptions does not indicate success.**
>
> **Core Principle 2**: **Always verify the active backend.** Windows
> installations often load `.NET` by default, whereas modern Linux environments
> load `gRPC`. The two backends differ in terminal naming, silent no-ops, and
> bug fixes.

--------------------------------------------------------------------------------

## 1. Quick Lookup Table

\#  | Symptom / Silent Trap                                                                                      | Affected Backend | Verified Fix
--- | ---------------------------------------------------------------------------------------------------------- | ---------------- | ------------
1   | `EDB server is not accessible` or cross-process `KeyError`                                                 | gRPC / .NET      | Open only one `.aedb` per process, guarded by an exclusive `.lock` file
2   | `components.set_solder_ball()` returns `True` but height is unchanged                                      | gRPC             | Use `edb.configuration` and set `components[].solder_ball_properties`
3   | `Illegal operation on a null Term object`                                                                  | gRPC / .NET      | Check per-interface `(component, net)` uniqueness before creating ports, or verify via before/after `edb.terminals` set difference
4   | 4 signal nets generate 500+ coax ports                                                                     | gRPC / .NET      | Exclude `GND` from the signal net list; pass reference ground via `reference_pins` / `reference_net`
5   | Layer material silently becomes empty string `""`                                                          | gRPC / .NET      | Union declared materials with `set(edb.materials.materials)` before applying stackup
6   | `StackupLayer.update(**kwargs)` parameters do not take effect                                              | gRPC / .NET      | Misspelled keywords only log without raising; always read back and verify after every `update`
7   | Full-board stackup update takes several minutes                                                            | gRPC / .NET      | **Run cutout first, then update stackup** (reduces padstack count by an order of magnitude)
8   | `Configuration.run()` logs nothing for stackup and omits solver options                                    | gRPC / .NET      | After `run()`, patch `max_refinement_per_pass=20` and related options via `setup.settings.options`
9   | `create_port_between_pin_and_layer` creates only 1 port for multiple pins, and gRPC/.NET names differ      | gRPC vs .NET     | Pass only 1 pin per call and retrieve the new port via before/after difference of `set(edb.terminals)`
10  | `polygon_data.is_inside()` is extremely slow and ignores voids                                             | gRPC             | Fetch local `.points` once and run point-in-polygon tests in Python
11  | Cutout still leaves full board padstacks                                                                   | gRPC / .NET      | Explicitly pass `exclude=[ground_net]` when expanding nets across series passives
12  | Reading `comp.value` raises `IndexError`; `comp.part_number` raises `AttributeError`                       | gRPC / .NET      | Never touch `comp.value` during inventory; read part numbers from `comp.partname` / `comp.part_name`
13  | `edb.modeler.get_polygons_by_layer` triggers `FutureWarning`                                               | 0.76+            | Use `edb.layout.get_polygons_by_layer`
14  | `AttributeError: 'Configuration' object has no attribute 'create_config_builder'`                          | `< 0.76.0`       | Pin `pyedb>=0.76.0`, verify version tuple at runtime, and print `sys.executable`
15  | High-level `edb.modeler.create_trace` / `edb.padstacks.place` stalls ($O(N^2)$) above 5,000 objects        | .NET / gRPC      | Call C# `core.Cell.Primitive.Path.Create`, `Polygon.Create`, and `PadstackInstance.Create` directly (`160k+` objs in `~54s`)
16  | `StackupLayer` or `OutlineLayer` vanishes / GC-crashes after `lc.AddLayerBottom(sl)`                       | .NET             | Call `clear_is_owner(sl)` before `AddLayerBottom`, then `layout.SetLayerCollection(lc)` and re-fetch via `Layer.FindByName`
17  | `StackupLayer(..., LayerType.SolderMaskLayer, ...)` returns `False` from `AddLayerBottom`                  | .NET             | Use `LayerType.DielectricLayer` with `SOLDERMASK` material when adding solder mask to a `Laminate` `LayerCollection`
18  | Closing arc in `PolygonData(pts, True)` silently turns into a straight chord                               | .NET / gRPC      | Explicitly append the start point `p0` after the final arc-height `PointData(Value(h_m))` (`[p0, ..., Pt(Val(h_m)), p0]`)
19  | Cross-solver `Hfss3dLayout` vs `Clarity3DLayout` shows `>0.4 dB` notch / `Z0` mismatch on same `.brd`      | gRPC / .NET      | Match 1-to-1 Pre-Setup: rectangular `Bounding` cutout, `side = groisse 0um` (`Roughness Side = None`), disable off-channel passives, and disable Sigrity `polygonSimplify`
20  | `Hfss3dLayout` adaptive + sweep solve finishes, but `DV*_S4_V*/solutiondatafile.txt` has `Incomplete=true` | HFSS 3D Layout   | Expected when `SaveFields=False`; check both `Deembed(<port>=...)` in `solutiondatafile.txt` and `Interpolating sweep converged` in `DV*_S1_V*/profile.txt`
21  | Reopening crashed `.aedt` / `.aedb` hangs on lock or discards finished adaptive passes                     | HFSS 3D Layout   | Clean dead-PID `.aedt.lock` / `.semaphore`, and promote `<proj>.asol_priv -> <proj>.asol` and `edb.def+ -> edb.def` if newer/larger


--------------------------------------------------------------------------------

## 2. Deep Dive on Critical Traps

### Trap 1: The EDB Server Is Cross-Process Global Mutable State

PyEDB connects every session across every process on the machine to the same
`EDB_RPC_Server`. Releasing the last session in one process shuts down the
entire server, killing open databases in other concurrent processes.

-   **Fix**: Open only one database per process. Guard the target `.aedb` with
    an exclusive file lock (`fcntl.flock` or platform equivalent) and always
    call `edb.close()` inside a `finally` block.

### Trap 2: `components.set_solder_ball()` Is a Silent No-Op on gRPC

On the Linux gRPC backend in the installed AEDT release,
`components.set_solder_ball()` returns `True` but does not modify the geometry.

-   **Fix**: Apply solder ball definitions using `edb.configuration`:

```python
config_data = {
    "components": [
        {
            "name": comp_name,
            "solder_ball_properties": {
                "shape": "cylinder",
                "diameter": "0.25mm",
                "height": "0.15mm",
            },
        }
    ]
}
edb.configuration.load(config_data, apply_file=False)
edb.configuration.run()
```

### Trap 3: `Illegal operation on a null Term object`

When creating component ports or coaxial ports, duplicate `(component, net)`
endpoints, duplicate terminal names, or non-existent terminal references cause
`EDB` to return a null `Term` object when configuring the terminal, throwing
`InvalidArgumentException: Illegal operation on a null Term object`.

-   **Fix**: Check per-interface `(component, net)` endpoint uniqueness before
    creating ports, and track created terminals using before/after set
    differences on `edb.terminals.keys()`:

```python
before_terms = set(edb.terminals.keys())
edb.hfss.create_coaxial_port(pin)
new_terms = set(edb.terminals.keys()) - before_terms
if not new_terms:
  raise RuntimeError(f"Failed to create coaxial port on {pin.name}")
```

### Trap 7: Large-Board Stackup Update Latency

Calling `edb.stackup.add_layer()` or updating dielectric thicknesses on a full
board with 80,000+ padstacks causes EDB to recalculate every padstack instance
across all layers, taking minutes.

-   **Fix**: Always perform the channel or ROI cutout **first**:

```python
edb.cutout(
    signal_list=["TX_P", "TX_N"],
    reference_list=["GND"],
    extent_type="Conforming",
    expansion_size="2mm",
    output_aedb_path=cutout_path,
)
# Open cutout_path and update stackup in < 5 seconds
```

--------------------------------------------------------------------------------

## 3. Full-Board Pure-API `.aedb` Construction (`Ansys.Ansoft.Edb`)

When reconstructing a full multi-layer PCB from raw geometry JSON (traces,
copper shapes, negative voids, components, pins, and blind/buried vias) without
file translators:

### 3.1 Bypass $O(N^2)$ High-Level Wrappers via `Ansys.Ansoft.Edb` (`.NET`)

High-level `edb.modeler.create_trace()`, `edb.modeler.create_polygon()`, and
`edb.padstacks.place()` rebuild `layout.primitives` caches on every call and
stall above ~5,000 objects. Use
`Edb(..., version=os.environ.get("AEDT_VERSION"), grpc=False)` and call
`core = edb._edb` directly:

```python
import os
from pyedb import Edb
from pyedb.dotnet.database.general import convert_py_list_to_net_list
from pyedb.dotnet.database.utilities.layer_utils import clear_is_owner

edb = Edb(
    edbpath=aedb_path,
    cellname="MLB_TOP",
    version=os.environ.get("AEDT_VERSION"),
    grpc=False,
)
core = edb._edb
layout = edb.active_layout
db = edb.active_db
Val = core.Utility.Value
Pt = core.Geometry.PointData
PolyData = core.Geometry.PolygonData
v0 = Val(0.0)
```

### 3.2 `StackupLayer` Ownership (`clear_is_owner`) & `SolderMaskLayer` Trap

1.  Call `clear_is_owner(sl)` on every `core.Cell.StackupLayer` and
    `core.Cell.Layer("Outline", core.Cell.LayerType.OutlineLayer)` before
    `lc.AddLayerBottom(sl)`, then commit with `layout.SetLayerCollection(lc)`.
2.  Map top/bottom solder mask layers as `core.Cell.LayerType.DielectricLayer`
    (with `"SOLDERMASK"` material); passing `LayerType.SolderMaskLayer` causes
    `AddLayerBottom` to return `False` in `LayerCollectionMode.Laminate`.
3.  After `layout.SetLayerCollection(lc)`, re-fetch live layer pointers via
    `core.Cell.Layer.FindByName(layout.GetLayerCollection(), lyr_name)` for
    `PadstackInstance.Create` and `Component.SetPlacementLayer`.

### 3.3 Exact Circular Arcs (`PointData(Value(h_m))`) & Closing-Arc Trap

`PolygonData(convert_py_list_to_net_list(pts), closed)` encodes circular arcs
using a single-argument `PointData(Value(h_m))` inserted between the arc's start
and end vertices, where the signed arc sagitta in meters is:

$$h_m = \text{sign} \cdot R \left(1 - \cos\frac{\Delta\theta}{2}\right) \times 10^{-3}$$

-   **Large-Sweep Split**: If $\Delta\theta > \pi$, split the arc at its
    midpoint into two half-arcs so $|h_m| \le R$.
-   **Closing-Arc Trap (Trap #18)**: When `closed=True` and the last segment of
    a closed loop (e.g., full circles or rounded board/void corners) is an arc
    returning to `p0`, you **must** explicitly append `p0` after the arc-height
    point (`[p0, ..., p_last, Pt(Val(h_m)), p0]`). Omitting the trailing `p0`
    silently turns the closing arc into a straight chord.

### 3.4 Direct Primitive, Void, Component, Pin & Via Creation

```python
# 1. Nets (use core.Cell.Net.Create; create a dedicated "<NO_NET>" for dummy shapes)
net_obj = core.Cell.Net.Create(layout, net_name)

# 2. Traces (Path) & Copper Shapes (Polygon + AddVoid)
tr = core.Cell.Primitive.Path.Create(
    layout, lyr_name, net_obj, Val(w_m),
    core.Cell.Primitive.PathEndCapStyle.Round,
    core.Cell.Primitive.PathEndCapStyle.Round,
    core.Cell.Primitive.PathCornerStyle.RoundCorner,
    trace_poly_data,
)
sh = core.Cell.Primitive.Polygon.Create(layout, lyr_name, net_obj, shape_poly_data)
for void_poly_data in void_list:
  vp = core.Cell.Primitive.Polygon.Create(layout, lyr_name, net_obj, void_poly_data)
  sh.AddVoid(vp)

# 3. Components & Layout Pins
cdef = core.Definition.ComponentDef.Create(db, part_name, None)
comp = core.Cell.Hierarchy.Component.Create(layout, refdes, part_name)
comp.SetPlacementLayer(live_layer_map[mount_layer])
pin_inst = core.Cell.Primitive.PadstackInstance.Create(
    layout, net_obj, pin_name, pin_ps_def, Pt(Val(px_m), Val(py_m)),
    v0, pin_lyr, pin_lyr, None, None,
)
pin_inst.SetIsLayoutPin(True)
comp.AddMember(pin_inst)

# 4. Blind/Buried Vias (deduplicate by (net, (x, y, drill), start_lyr, stop_lyr))
via_inst = core.Cell.Primitive.PadstackInstance.Create(
    layout, net_obj, "", via_ps_def, Pt(Val(vx_m), Val(vy_m)),
    v0, start_lyr_obj, stop_lyr_obj, None, None,
)
```


--------------------------------------------------------------------------------

## 4. Verified PyEDB Stackup, Ports, Extents & Setups

Verified end-to-end with PyEDB and the installed AEDT release (detected at
runtime; L2 API verification 2026-10-21; templates
`scripts/02_geometry/pyedb_stackup_ports_extents.py`,
`scripts/04_solve/pyedb_siwave_dcir_syz_workflow.py`, and
`scripts/03_setup/hfss3dlayout_import_setup_sweeps.py`):

-   **Stackup Layers & Roughness**: Add layers with
    `edb.stackup.add_layer(layer_name=..., base_layer=..., method="add_on_top",
    layer_type="signal"|"dielectric", material=..., thickness=...,
    fillMaterial=...)`. To apply copper surface roughness on a layer, set
    `layer.roughness_enabled = True` first, then call
    `layer.assign_roughness_model`:

    ```python
    top_layer = edb.stackup.layers["TOP"]
    top_layer.roughness_enabled = True
    top_layer.assign_roughness_model(
        model_type="huray",  # or "groisse"
        huray_radius="0.5um",
        huray_surface_ratio="2.9",
        apply_on_surface="all",
    )
    ```

-   **Rectangles, Traces, Polygons & Arcs**:

    -   `edb.modeler.create_rectangle(layer_name="TOP", net_name="VDD",
        lower_left_point=["0mm", "0mm"], upper_right_point=["L_bus", "W_bus"])`
    -   `edb.modeler.create_trace(path_list=[["0mm", "4mm"], ["10mm", "4mm"]],
        layer_name="TOP", width="0.18mm", net_name="SIG1",
        start_cap_style="Flat", end_cap_style="Flat")`
    -   `edb.modeler.create_polygon(points, layer_name="TOP", net_name="ARC")`
    -   For circular arcs, discretize the arc at $1^\circ$ resolution into
        `points` (`182` vertices for a $90^\circ$ annular ring reproduce exact
        sector area to $0.005\%$ without relying on internal arc-height tokens).

-   **Padstacks, Layout Pins & Components**:
    `edb.padstacks.create(padstackname="VIA_PAD", holediam="0.2mm",
    paddiam="0.4mm", antipaddiam="0.6mm", start_layer="TOP", stop_layer="GND")`,
    `v_vrm_p = edb.padstacks.place(["1mm", "1mm"], "VIA_PAD", net_name="VDD",
    via_name="P_VRM_1", from_layer="TOP", to_layer="TOP", is_pin=True)`, and
    `edb.components.create([v_vrm_p, v_vrm_n], component_name="U_VRM",
    placement_layer="TOP")`.

-   **Vertical Gap Edge Ports**: `edb.hfss.create_edge_port_vertical` does not
    exist in PyEDB gRPC; call
    `edb.source_excitation.create_edge_port_vertical(prim_id, point_on_edge,
    port_name="P_SIG_NEAR", impedance=50.0, reference_layer="GND",
    hfss_type="Gap")` (creates an `EdgeTerminal` with `hfss_type="Gap"`,
    accepted by both HFSS 3D Layout and SIwave SYZ).

-   **SIwave Pin Groups, DCIR Setup & Headless `siwave_ng.exe` Workflow
    (`scripts/04_solve/pyedb_siwave_dcir_syz_workflow.py`)**:

    -   `edb.siwave.create_pin_group(comp, pins, group_name=...)` returns
        `(group_name_str, PinGroup)`; pass group names to
        `create_voltage_source_on_pin_group`,
        `create_current_source_on_pin_group`,
        `create_voltage_probe_on_pin_group`, and
        `create_circuit_port_on_pin_group(..., impedance=0.1)`.
    -   In PyEDB gRPC, SIwave DCIR settings live at `dc_setup.settings.dc`
        (`use_dc_custom_settings`, `plot_jv`, `compute_inductance`) and
        `dc_setup.settings.core.dc_advanced` (`perform_adaptive_refinement`,
        `max_num_passes`, `mesh_vias`, `refine_vias`, and integer
        `percent_local_refinement`; legacy `.NET` `dc_setup.dc_settings` and
        `dc_advanced_settings` do not exist).
    -   Run `edb.cutout(signal_list=[...], reference_list=[...],
        extent_type="Bounding", ...)` before closing `Edb`.
    -   Solve headlessly with
        `siwave_ng.exe <edb_path> <run.exec> -formatOutput`. Include
        `ScrSIwaveSyzComputeExactDcPoint 1` before `ExecSyzSim` so the 0 Hz
        point is an exact DC solve, followed by `ExecDcSim` and `SaveSiw`.
    -   Read solved DCIR quantities directly from `siwave_ng.exe`'s native ASCII
        tables in
        `<stem>.siwaveresults/000X/000X.siwaveresults/0000/0000.{ced,comp,dcinfo,el,loopres,pathres,pwrtree,vcd,vias}`
        (avoiding `edb.export_siwave_dc_results`, where `hidden=True` passes
        `-embedding` and exits immediately without running the export script,
        and opening `0000.siw` inside
        ``0000\` fails looking for``0000\0000.siwaveresults\`). Package
        `<stem>.siw` + `<stem>.siwaveresults/` into `<stem>.siwz` using
        `zipfile`.

-   **HFSS Extent Info & SIwave Setups**:

    -   Configure dielectric and airbox extents via setter methods on
        `hx = edb.hfss.hfss_extent_info`:
        `hx.dielectric_extent_type = "bounding_box"`,
        `hx.set_dielectric_extent(0.0, True)`,
        `hx.extent_type = "bounding_box"`,
        `hx.set_air_box_horizontal_extent(3.8e-3, False)`,
        `hx.set_air_box_positive_vertical_extent(3.0e-3, False)`,
        `hx.set_air_box_negative_vertical_extent(1.0e-3, False)`,
        `hx.truncate_air_box_at_ground = False`, `hx.use_open_region = True`,
        `hx.open_region_type = "radiation"`.
    -   Add SIwave setups in EDB via `edb.create_siwave_syz_setup("SYZ_EDB")`
        and `edb.create_siwave_dc_setup("DC_EDB")`.

-   **Importing `.aedb` into `Hfss3dLayout` Safely**: `Hfss3dLayout.import_edb`
    calls `oimport_export.ImportEDB("<aedb>/edb.def")` (which opens a new
    project named after the `.aedb` stem) and then re-runs `self.__init__`
    without `port=desk.port` (which detaches `grpc_plugin` if another AEDT
    session is running or collides if the loader project shares the `.aedb`
    stem). Instead, open a loader `Hfss3dLayout` with a distinct stem, call
    `h0.oimport_export.ImportEDB(os.path.join(aedb_path, "edb.def"))`, and bind
    `h = Hfss3dLayout(project=edb_stem, version=os.environ.get("AEDT_VERSION"),
    non_graphical=True, new_desktop=False, port=desk.port)`.

### 4.1 Cross-Solver 3D Layout Pre-Setup Parity & `Hfss3dLayout` Resume Rules (Traps #19–#21)

1.  **1-to-1 Pre-Setup Parity Checklist (`Hfss3dLayout` / `PyEDB` vs Cadence
    `Clarity3DLayout`)**: When cross-checking `Hfss3dLayout` (`PyEDB`) against
    `Clarity3DLayout` on the same routed `.brd`, enforce these six pre-setup
    invariants so both solvers mesh identical physical structures:

    -   **Cutout Extent & Boundary Vias**: `edb.cutout(signal_list=[...],
        reference_list=["GND"], extent_type="Bounding", expansion_size="3mm",
        include_partial_instances=True)` creates a rectangular bounding box and
        retains boundary stitching vias. The Clarity counterpart must pass the
        same flat rectangular meter coordinates
        (`sigrity::cut addCuttingPolygon -Points {x1 y1 ...} {!}`), set
        `-RemoveViaAndPads {0}`, immediately run
        `sigrity::delete net -disabled {!}`, and keep
        `polygon_simplify_threshold = 0.0` (never run
        `sigrity::process polygonSimplify -net {GND}`).
    -   **Copper Surface Roughness Surfaces**: When PyEDB applies Huray
        roughness on top/bottom copper surfaces (`huray 0.5um, 2.9`) and leaves
        sidewall roughness disabled (`side = groisse 0um`), the Clarity
        `stackup.csv` must set `Roughness Side = None` (otherwise Clarity
        applies Huray roughness on trace sidewalls and adds `~0.08 dB` excess
        loss).
    -   **Dielectric Dispersion**: Enable causal Djordjevic-Sarkar dispersion in
        both tools (`DispersiveType = 2`, `EnforceCausality = 1`).
    -   **Net Pruning & Off-Channel Passives**: Retain only the target signal
        nets, `GND`, and nets bridged by explicitly coupled series passives;
        disable all off-channel RLC passives inside the cutout box.
    -   **Coaxial Solder-Ball Ports & Port Order**: Match cylindrical solder
        ball diameter (`0.25 mm`), height (`0.15 mm`), conductivity (`7e6 S/m`),
        antipad ratio (`1.5`), and deterministic port ordering
        (`[Tx_lane0..N, Rx_lane0..N]`).
    -   **Active Layer Span Pruning**: Prune unused signal and dielectric layers
        outside the active signal + reference span in both databases.

2.  **`Hfss3dLayout` `SaveFields=False` Completion Gate (Trap #20)**:

    -   In `Hfss3dLayout`, `DV*_S4_V*/solutiondatafile.txt` (`AdaptPass=0`)
        always retains `Incomplete=true` when `SaveFields=False`, even after all
        adaptive passes and the interpolating sweep finish.
    -   Verify completion by checking **both**: (a) `Deembed(<port>=...)`
        entries exist in `DV*_S4_V*/solutiondatafile.txt` and (b)
        `Interpolating sweep converged` appears in `DV*_S1_V*/profile.txt`.

3.  **Crash Recovery & Lock/Transaction Promotion (Trap #21)**:

    -   Before reopening an interrupted `.aedt` / `.aedb`: (a) inspect any
        `.aedt.lock` or `.semaphore` file and delete it only if its recorded PID
        is no longer running; (b) if `<proj>.asol_priv` is newer or larger than
        `<proj>.asol` inside `<proj>.aedtresults/`, copy `.asol_priv -> .asol`;
        (c) if `edb.def+` is newer or larger than `edb.def` inside
        `<proj>.aedb/`, copy `edb.def+ -> edb.def`.

--------------------------------------------------------------------------------

## 5. Upstream Open-Source PyEDB Repository (`ansys/pyedb`)

-   **Upstream Repository**: `https://github.com/ansys/pyedb` (Python, `MIT`, 30
    stars, pushed 2026-10, usage tag: `REFERENCE`).
-   **Backend Split (`pyedb.grpc` vs `pyedb.dotnet`)**: Upstream `pyedb`
    maintains two parallel database backends under `src/pyedb/grpc/` and
    `src/pyedb/dotnet/`. Always print `pyedb.__version__` on the installed AEDT
    environment at runtime and confirm whether `Edb(..., grpc=True|False)` is
    active before consulting upstream source or docs, as method names, return
    types, and silent no-ops differ between gRPC and `.NET` (Traps #1, #2, #9,
    and #15–#17).

--------------------------------------------------------------------------------

## 6. Verified Lifecycle Script Reference Table

Verified templates by lifecycle stage
(`em_tool_router/references/tool_code_library.md`); traps in Section 1.6 of
[aedt_solvers_circuit_and_mcp.md](aedt_solvers_circuit_and_mcp.md).

<!-- mdformat off(keep compact table rows) -->

| File | Category | API | Purpose |
| :--- | :--- | :--- | :--- |
| `scripts/query_ansys_api.py` (`query_ansys_api.py`) + `scripts/ansys_api_catalog.json.gz` (`ansys_api_catalog.json.gz`) | `00_api_catalog` | Python (stdlib) | `< 0.25 s` CLI searching `20,491` Ansys APIs across 7 layers and 14 solvers (`--layer`, `--solver`, `--module`, `--search`, `--json`) |
| `scripts/build_control_paths.py` (`build_control_paths.py`) | `00_api_catalog` | Python (stdlib) | Validates/normalizes `references/control_paths.json` vs `control_paths.schema.json`, `SKILL.md`, and catalog (`--check` / `--write`) |
| `scripts/mcp/knowledge.py` (`knowledge.py`) + `scripts/mcp/__init__.py` (`__init__.py`) | `00_api_catalog` | Python (stdlib) | Pure stdlib `search` and `recommend` routing engine over `control_paths.json` and the API catalog |
| `scripts/mcp/launch_ansys_simulation_mcp.py` (`launch_ansys_simulation_mcp.py`) + `scripts/mcp/server.py` (`server.py`) + `scripts/mcp/stdlib_mcp.py` (`stdlib_mcp.py`) + `scripts/mcp/setup_ansys_mcp.py` (`setup_ansys_mcp.py`) | `01_session` | `FastMCP` + stdlib | Dual-mode 26-tool `ansys-simulation` MCP server and `--check`/`--install`/`--register-mcp` setup CLI |
| `scripts/mcp/install_detect.py` (`install_detect.py`) + `scripts/mcp/target.py` (`target.py`) + `scripts/mcp/session_discovery.py` (`session_discovery.py`) + `scripts/mcp/launcher.py` (`launcher.py`) + `scripts/mcp/close_watcher.py` (`close_watcher.py`) + `scripts/mcp/execute_guard.py` (`execute_guard.py`) + `scripts/mcp/edb_inspect.py` (`edb_inspect.py`) + `scripts/mcp/worker_protocol.py` (`worker_protocol.py`) + `scripts/mcp/worker_client.py` (`worker_client.py`) + `scripts/mcp/pyaedt_worker.py` (`pyaedt_worker.py`) + `scripts/mcp/pyaedt_backend.py` (`pyaedt_backend.py`) | `01..07` | PyAEDT + PyEDB | Install/Python lookup, `pid`/`port`/`host` targets, discovery, `-ng` launcher, AST guard, `.aedb` inspector, FD-1 multi-solver broker |
| `scripts/02_geometry/hfss_geometry_primitives.py` (`hfss_geometry_primitives.py`) | `02_geometry` | `Hfss.modeler` | Box/cylinder/rect, `unite`, `subtract(..., keep_originals=True)`, polyline arc + `thicken_sheet`, `create_air_region(is_percentage=False)` |
| `scripts/02_geometry/pyedb_stackup_ports_extents.py` (`pyedb_stackup_ports_extents.py`) | `02..03` | `pyedb.Edb` | Stackup layers, shapes, `source_excitation.create_edge_port_vertical`, `hfss_extent_info`, SIwave SYZ/DC setups |
| `scripts/03_setup/hfss_ports_boundaries_setup.py` (`hfss_ports_boundaries_setup.py`) | `03_setup` | `Hfss` | Wave/lumped ports, PEC/PMC/radiation/FE-BI/PML boundaries, Huray/Groiss roughness, RLC, mesh ops, setups, sweeps |
| `scripts/03_setup/hfss3dlayout_import_setup_sweeps.py` (`hfss3dlayout_import_setup_sweeps.py`) | `03..05` | `Hfss3dLayout` | `ImportEDB("<aedb>/edb.def")` + `port=desk.port`, `edit_hfss_extents`, `AdaptiveSettings`, sweeps, `SiwaveAC3DLayout`, exports |
| `scripts/03_setup/q2d_coupled_roughness_ds_param.py` (`q2d_coupled_roughness_ds_param.py`) | `02..07` | `Q2d` | Coupled/single microstrip, `set_djordjevic_sarkar_model`, `SolveOnBoundary` roughness, `insert_reduced_matrix`, `.sNp`, `archive_project` |
| `scripts/04_solve/aedt_batchsolve_designs.py` (`aedt_batchsolve_designs.py`) | `04_solve` | AEDT CLI | Batch-solve designs via `ansysedt.exe -ng -LogFile <log> -batchsolve <DesignName>:Nominal -machinelist ... <project.aedt>` |
| `scripts/04_solve/circuit_terminated_lines_lna.py` (`circuit_terminated_lines_lna.py`) | `02..07` | `Circuit` | Interface ports -> `TRLTD_NX` lines -> loads -> ground; LNA sweep; CSV, Touchstone, `archive_project(include_results_file=True)` |
| `scripts/04_solve/pyedb_siwave_dcir_syz_workflow.py` (`pyedb_siwave_dcir_syz_workflow.py`) | `02..07` | PyEDB + `siwave_ng` | EDB stackup/roughness, `create_edge_port_vertical`, padstacks, components, pin groups, DCIR, `cutout`, `siwave_ng.exe`, `.siwz` |
| `scripts/04_solve/q3d_dc_rl_setup_solve_export.py` (`q3d_dc_rl_setup_solve_export.py`) | `02..07` | `Q3d` | Net/source/sink assignment, DC-only setup, `report_category="Matrix"` DCR/DCL readback, `export_matrix_data("DC RL")`, `.aedtz` |
| `scripts/05_export/hfss_post_exports.py` (`hfss_post_exports.py`) | `05_export` | `Hfss.post` | Touchstone MA/RI (`ExportNetworkData`), `.conv`/`.prof`, `TDRZt`, `Far Fields`, `export_field_file`, `archive_project` |
| `scripts/05_export/q2d_matrix_and_circuit_dec_sweep.py` (`q2d_matrix_and_circuit_dec_sweep.py`) | `02..05` | `Q2d`, `Circuit` | Q2D microstrip (`assign_single_conductor`, `export_matrix_data` `freq_unit=None`, mesh stats) and Circuit `DEC` sweep |
| `scripts/06_capture/aedt_attach_schematic_printwindow.py` (`aedt_attach_schematic_printwindow.py`) | `06_capture` | PyAEDT + Win32 | Attach via `aedt_process_id=PID`, maximize, `ZoomToFit`, and Win32 `PrintWindow` schematic capture |
| `scripts/06_capture/aedt_circuit_open_and_capture.py` (`aedt_circuit_open_and_capture.py`) | `06_capture` | PyAEDT | Open solved project graphically, format legend, and export report via `ReportSetup.ExportImageToFile` |
| `scripts/02_geometry/q3d_straight_trace.py` (`q3d_straight_trace.py`) | `02_geometry` | `Q3d.modeler` | Parametric rectangular conductor bar from geometry spec with design variables and `as_drawn.json` readback |
| `scripts/02_geometry/q3d_via_barrel.py` (`q3d_via_barrel.py`) | `02..03` | `Q3d.modeler` | True-surface annular barrel and pads (`midplane` / `pad_surface` / `barrel_only`), axial terminals, `as_drawn.json` |
| `scripts/02_geometry/q2d_microstrip.py` (`q2d_microstrip.py`) | `02..03` | `Q2d.modeler` | Surface microstrip cross-section (`SignalLine` / `ReferenceGround`, `SolveInside`) and `as_drawn.json` |
| `scripts/02_geometry/q2d_stripline_diff.py` (`q2d_stripline_diff.py`) | `02..03` | `Q2d.modeler` | Edge-coupled stripline cross-section (`subtract(keep_originals=True)`, `P`/`N` lines, two grounds), `as_drawn.json` |
| `scripts/03_setup/aedt_explicit_metal.py` (`aedt_explicit_metal.py`) | `03_setup` | `Materials` | Defines a non-magnetic conductor material with explicit bulk conductivity $\sigma$ |
| `scripts/04_solve/q3d_multi_variant_dc_driver.py` (`q3d_multi_variant_dc_driver.py`) | `02..07` | `Q3d` | Multi-variant Q3D terminal-plane DC-RL builder; exports `DCR Matrix`, `<name>DC.prop`, profile, and `.aedtz` |

<!-- mdformat on -->
