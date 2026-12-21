# CST EDA PCB Layout API (`cst.eda.pcb_api`) & 2D Geometry (`cst.eda.geometry2d`) Reference

--------------------------------------------------------------------------------

## 1. Overview & Architecture (`cst.eda.pcb_api` & `cst.eda.geometry2d`)

CST Studio Suite provides a native Python C++ extension (`cst.eda.pcb_api` and
`cst.eda.geometry2d`, located in `AMD64\python_cst_libraries\cst\eda`) that
constructs a complete multi-layer **CST Layout Database (`.ldb`)** from scratch
and extrudes it into a 3D Microwave Studio (`MWS`) model via
`pcb_api.import_pcb` (`pcbimport_AMD64.exe`).

Compared to emitting tens of thousands of individual 3D VBA `Brick`/`Extrude`
history steps, building a `.ldb` via `cst.eda.pcb_api` and importing it via
`pcb_api.import_pcb(pcb, prj)` is orders of magnitude faster and preserves full
ECAD net, component, pin, padstack, trace, and copper-pour/void hierarchy.

```python
import cst.eda.geometry2d as g2d
from cst.eda import pcb_api
import cst.interface
```

--------------------------------------------------------------------------------

## 2. Creating the PCB Database, Stackup, Materials & Outline

### 2.1 Instantiating or Opening a `.ldb` Database

-   **Create a blank in-memory PCB database**:

    ```python
    pcb = pcb_api.PCB(pcb_api.LengthUnit.millimeter)
    ```
-   **Reopen an existing `.ldb` file on disk for read-only audit**:

    ```python
    pcb = pcb_api.PCB.open(r"C:\Temp\MyBoard.ldb")
    ```

### 2.2 Defining Dielectric Materials & Multi-Layer Stackup

Create custom dielectric materials before assigning them to `DIELECTRIC` or
`SOLDERMASK` stackup layers:

```python
mat_diel = pcb.create_material("FR4_Core")
mat_diel.permittivity = 4.2
mat_diel.loss_tangent = 0.015

mat_mask = pcb.create_material("SolderMask_Mat")
mat_mask.permittivity = 3.5
mat_mask.loss_tangent = 0.02

# Stackup layers must be created in top-to-bottom physical order:
lyr_sm_top = pcb.create_layer("SOLDERMASK_TOP", pcb_api.LayerType.SOLDERMASK)
lyr_sm_top.thickness = 0.015
lyr_sm_top.material = mat_mask

lyr_top = pcb.create_layer("TOP", pcb_api.LayerType.SIGNAL)
lyr_top.thickness = 0.018

lyr_d1 = pcb.create_layer("DIEL_1", pcb_api.LayerType.DIELECTRIC)
lyr_d1.thickness = 0.060
lyr_d1.material = mat_diel

lyr_bot = pcb.create_layer("BOTTOM", pcb_api.LayerType.SIGNAL)
lyr_bot.thickness = 0.018
```

### 2.3 Defining Nets (`create_net` & `NetType`)

```python
net_map = {}
for net_name in ["GND", "VDD_CORE", "PCIE_TX_P", "PCIE_TX_N"]:
  n = pcb.create_net(net_name)
  if "GND" in net_name:
    n.type = pcb_api.NetType.GROUND
  elif "VDD" in net_name or "PWR" in net_name:
    n.type = pcb_api.NetType.POWER
  else:
    n.type = pcb_api.NetType.SIGNAL
  net_map[net_name] = n
```

### 2.4 Board Outline & Internal Cutouts (`pcb.set_outline`)

The board outline is a `g2d.Shape(shell_curve, hole_curves)` passed to
`pcb.set_outline(outline_shape)`:

```python
outline_shape = g2d.Shape(outer_shell_curve, cutout_hole_curves)
pcb.set_outline(outline_shape)
```

--------------------------------------------------------------------------------

## 3. 2D Geometry Primitives (`cst.eda.geometry2d`)

### 3.1 Building Open Trace Paths & Closed Loops (`g2d.SegmentString`)

`g2d.SegmentString((x0, y0))` represents a connected chain of line segments and
circular arcs:

-   `seg_str.append_line((x1, y1))`: Appends a straight segment from the current
    endpoint to `(x1, y1)`.
-   `seg_str.append_arc((x1, y1), (cx, cy), ccw_bool)`: Appends a circular arc
    ending at `(x1, y1)` with center `(cx, cy)` and orientation `ccw_bool`
    (`True` for counter-clockwise, `False` for clockwise in standard Cartesian
    $(x, y)$ coordinates).
-   `seg_str.make_closed()`: Forces the final vertex to snap to the starting
    vertex `(x0, y0)`.
-   `seg_str.heal()`: Cleans up near-zero degenerate segments and tangent
    discontinuities.
-   `seg_str.approximate_polyline(angle_step_rad)`: Converts an arc-containing
    `SegmentString` into a pure polyline curve when `heal()` rejects an almost
    full-circle (`~360 deg`) arc or micro-arc.

### 3.2 Full Circles (`g2d.Circle` & `g2d.Shape.create_circle`)

Whenever a closed contour or void consists of a single full circle ($ |
\Delta\theta | \ge 2\pi - 10^{-3}$), construct a `g2d.Circle((cx, cy), r)`.
directly instead of an `append_arc` loop whose start and end points coincide:

```python
circle_curve = g2d.Circle((cx, cy), radius_mm)
# Or for a standalone circular shape (e.g. padstack drill/pad geometry):
pad_shape = g2d.Shape.create_circle((0.0, 0.0), radius_mm)
```

--------------------------------------------------------------------------------

## 4. CRITICAL TRAP: Copper Pour Negative Voids & Clockwise Winding (`res=5`)

### 4.1 Symptom & Root Cause (`pcbimport_AMD64` `Internal error` `res=5`)

When importing a `.ldb` into 3D MWS via `pcb_api.import_pcb(pcb, prj)`,
`pcbimport_AMD64.exe` executes `layoutdb::create_etch` on every signal layer. If
any negative hole (`void`) inside `g2d.Shape(shell, holes)` has
**counter-clockwise (`CCW`, positive signed area)** winding instead of
**clockwise (`CW`, negative signed area)** winding, `layoutdb::create_etch`
crashes with:

```text
Error in layoutdb::create_etch: Internal error (res=5) on layer <LAYER_NAME>
```

Even a single positive-area (`CCW`) void out of `11,000+` voids on a dense
smartphone MLB causes the entire `import_pcb` call to fail or drop the copper
pour.

### 4.2 Exact Mathematical Fix (`signed_area` & `reverse_segs`)

In standard Cartesian coordinates $(x, y_{\text{cart}}) = (x, -y_{\text{svg}})$,
compute the shoelace signed area of each void segment list (`segs`, where each
element is `["M", x, y]`, `["L", x, y]`, or
`["A", cx, cy, r, start_ang, end_ang, flag]`).

If `signed_area(segs) > 0`, reverse the segment sequence AND invert every arc's
sweep direction flag (`1 - flag`) before constructing the `g2d.SegmentString`:

```python
import math


def signed_area(segs: list) -> float:
  """Computes shoelace signed area in Cartesian (x, -y) coordinates."""
  pts = []
  for s in segs:
    kind = s[0]
    if kind in ("M", "L"):
      pts.append((float(s[1]), -float(s[2])))
    elif kind == "A":
      cx, cy, r, a1, a2 = (
          float(s[1]),
          float(s[2]),
          float(s[3]),
          float(s[4]),
          float(s[5]),
      )
      for k in range(1, 9):
        ang = a1 + (a2 - a1) * (k / 8.0)
        pts.append((cx + r * math.cos(ang), -(cy - r * math.sin(ang))))
  if len(pts) < 3:
    return 0.0
  area = 0.0
  for i in range(len(pts)):
    x1, y1 = pts[i]
    x2, y2 = pts[(i + 1) % len(pts)]
    area += x1 * y2 - x2 * y1
  return 0.5 * area


def reverse_segs(segs: list) -> list:
  """Reverses a segment sequence ['M', ...] and flips arc sweep flag (1 - flag)."""
  if not segs or segs[0][0] != "M":
    return segs
  pts = [(float(segs[0][1]), float(segs[0][2]))]
  prims = []
  for s in segs[1:]:
    kind = s[0]
    if kind == "L":
      pts.append((float(s[1]), float(s[2])))
      prims.append(("L",))
    elif kind == "A":
      cx, cy, r, a1, a2, flag = (
          float(s[1]),
          float(s[2]),
          float(s[3]),
          float(s[4]),
          float(s[5]),
          int(s[6]),
      )
      pts.append((cx + r * math.cos(a2), cy - r * math.sin(a2)))
      prims.append(("A", cx, cy, r, a1, a2, flag))
  out = [["M", pts[-1][0], pts[-1][1]]]
  for i in range(len(prims) - 1, -1, -1):
    p = prims[i]
    tx, ty = pts[i]
    if p[0] == "L":
      out.append(["L", tx, ty])
    else:
      _, cx, cy, r, a1, a2, flag = p
      out.append(["A", cx, cy, r, a2, a1, 1 - flag])
  return out
```

Enforcing `signed_area < 0` on all void loops eliminates `Internal error`
(`res=5`) while preserving `100%` of negative voids across multi-layer PCB
databases.

--------------------------------------------------------------------------------

## 5. Traces, Copper Pours, Padstacks, Vias, Components & `import_pcb`

### 5.1 Traces (`lyr.create_trace`) & Copper Pours (`lyr.create_shape`)

```python
# Open centerline trace with width (mm) and net:
tr = lyr_top.create_trace(trace_curve, width_mm, net_obj)

# Closed copper pour with negative voids:
pour_shape = g2d.Shape(outer_shell_curve, cw_void_curves)
sh = lyr_top.create_shape(pour_shape, net_obj)
```

### 5.2 Padstacks (`pcb.create_padstack`) & Vias (`PSDef.create_padstack`)

Cache circular pad geometries by radius (`round(r, 4)`) to avoid redundant C++
allocations when creating `100,000+` vias:

```python
circle_cache = {}


def get_circle_shape(r_mm: float):
  key = round(r_mm, 4)
  if key not in circle_cache:
    circle_cache[key] = g2d.Shape.create_circle((0.0, 0.0), key)
  return circle_cache[key]


ps_def = pcb.create_padstack(f"VIA_{start_layer}_{stop_layer}_{ r_mm:.3f}")
ps_def.set_drill_geometry(get_circle_shape(r_mm * 0.6))
for lyr in span_signal_layers:
  ps_def.set_pad_geometry(
      get_circle_shape(r_mm), pcb_api.PadType.REGULAR, lyr
  )

# Instantiate physical via at (x, y) spanning top_layer .. bottom_layer:
via_inst = ps_def.create_padstack((x_mm, y_mm), net_obj)
via_inst.set_layer_span(top_signal_lyr, bot_signal_lyr)
```

### 5.3 Components & Pins (`pcb.create_component`)

```python
comp = pcb.create_component(
    refdes,
    package_name,
    pin_names_list,
    pin_xy_coords_list,
    top_or_bottom_signal_lyr,
)
for pin_obj, net_obj in zip(comp.pins, pin_nets_list):
  if net_obj is not None:
    pin_obj.net = net_obj
```

### 5.4 Saving `.ldb` and Importing into 3D MWS (`pcb_api.import_pcb`)

```python
pcb.save_as(r"C:\Temp\MyBoard.ldb")

de = cst.interface.DesignEnvironment.connect_to_any_or_new()
de.set_quiet_mode(True)
prj = de.new_mws()
pcb_api.import_pcb(pcb, prj, ldb_name="MyBoard")
prj.save(r"C:\Temp\MyBoard_Layout.cst", include_results=False)
```

--------------------------------------------------------------------------------

## 6. Auditing a Reopened `.ldb` (`geo_items` Default Trap)

### 6.1 CRITICAL TRAP: `geo_items()` Defaults to `all=False`

When you reopen a saved `.ldb` file via `pcb = pcb_api.PCB.open(ldb_path)`:

-   Calling `pcb.geo_items()` or `lyr.geo_items()` with **no arguments** returns
    an empty list `[]` because all filter flags (`all`, `padstacks`, `traces`,
    `shapes`) default to `False`!
-   Always pass explicit keyword arguments:
    -   `pcb.geo_items(padstacks=True)`: Returns all physical via/padstack
        instances across the board. Each item exposes `.top_layer.name`,
        `.bottom_layer.name`, `.position`, and `.net`.
    -   `lyr.geo_items(traces=True)`: Returns all `Trace` objects on `lyr`. Each
        trace exposes `.width` and `.get_geometry().length` (centerline length
        in mm).
    -   `lyr.geo_items(shapes=True)`: Returns all copper `Shape2D` objects on
        `lyr`. Each shape exposes `.get_geometry().holes` (list of negative void
        curves; count via `len(s.get_geometry().holes)`).

```python
pcb_chk = pcb_api.PCB.open(r"C:\Temp\MyBoard.ldb")
vias = pcb_chk.geo_items(padstacks=True)
span_counts = {}
for v in vias:
  span = f"{v.top_layer.name}:{v.bottom_layer.name}"
  span_counts[span] = span_counts.get(span, 0) + 1

for lyr in pcb_chk.layers:
  if lyr.type == pcb_api.LayerType.SIGNAL:
    traces = lyr.geo_items(traces=True)
    shapes = lyr.geo_items(shapes=True)
    total_len = sum(t.get_geometry().length for t in traces)
    total_voids = sum(len(s.get_geometry().holes) for s in shapes)
```

--------------------------------------------------------------------------------

## 7. Multi-View 3D Camera Orientation & Viewport Bitmap Export

In CST Studio Suite, `Plot.ResetView` is **not** a valid VBA method on the
`Plot` object (`ResetView is not a valid method name`). To programmatically
switch camera views (`"Top"`, `"Bottom"`, `"Nearest Iso"`, `"Front"`, `"Left"`)
and capture the rendered 3D viewport (`Model/3D/Model.dib`):

```vb
With Plot
    .DrawBox "False"
    .DrawWorkplane "False"
    .RestoreView "Top"
    .ZoomToStructure
    .Update
End With
```

Execute the block via `prj.model3d.add_to_history("set view", vba_code)`, call
`prj.save()`, and convert `<project_folder>/Model/3D/Model.dib` to a standard
`.bmp`/`.png` via `extract_project_viewport_bmp`.
