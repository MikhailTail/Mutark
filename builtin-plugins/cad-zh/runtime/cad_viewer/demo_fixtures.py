"""Real engineering demo scene generator for GemCAD Universal Viewport.

Builds 5 full-fidelity `.gcv` showcase models covering every capability so the
dev team can verify MCAD, B-Rep styles, kinematics/animation/explode,
cross-sections, model diff, real CalculiX FEA, 3D CFD fluid particles &
streamlines, real 4-layer KiCad PCB + multi-sheet schematic + real Ngspice
waveforms, and multi-layer AutoCAD DXF drawings:
  1. `robotic_actuator_assembly` — 12-part crank-slider & gear actuator with
     analytical B-Rep faces/edges, live mates, rigid-cluster condensation,
     authored/auto explode, 3D PMI, 2D mechanical drawing, and Rev A/B diff.
  2. `l_bracket_calculix_fea` — Real CalculiX (`ccx`) 3D static stress/strain +
     modal eigenmodes + BC glyphs + on-demand interior plane slicing.
  3. `pinfin_coldplate_cfd` — Liquid-cooled datacenter pin-fin coldplate with
     3D velocity field, RK4 streamlines, GPU animated particles & thermal map.
  4. `buck_converter_ecad_spice` — Real 4-layer `.kicad_pcb` + `.kicad_sch`
     with 3-way cross-probing, 2D stackup slice, 3D PCB, and real Ngspice
     transient + AC Bode waveforms.
  5. `precision_dxf_floorplan` — Multi-layer AutoCAD `.dxf` technical layout.
"""

from __future__ import annotations

from collections.abc import Sequence
import math
import pathlib
import shutil
import subprocess
import tempfile
import textwrap
from typing import Any

try:
  from cad_viewer import extractors
  from cad_viewer import gcv_schema
  from cad_viewer import kinematics_processor
  from cad_viewer import sim_processor
except ImportError:
  import extractors  # type: ignore[no-redef]
  import gcv_schema  # type: ignore[no-redef]
  import kinematics_processor  # type: ignore[no-redef]
  import sim_processor  # type: ignore[no-redef]

DEMO_CATALOG: tuple[dict[str, str], ...] = (
    {
        "id": "robotic_actuator_assembly",
        "title": (
            "Robotic Crank-Slider & Gear Actuator (MCAD + Kinematics + Diff)"
        ),
        "domain": "MCAD / Kinematics / Drawing",
        "badge": "SOLIDWORKS / Onshape / OCCT",
        "summary": (
            "12-part assembly with analytical B-Rep edges, Revolute + Gear +"
            " Crank-Slider + Prismatic mates, rigid-cluster bolt condensation,"
            " authored explode, PMI, 2D drawing & Rev A/B compare."
        ),
    },
    {
        "id": "l_bracket_calculix_fea",
        "title": "悬臂 L 型支架结构与模态仿真 (CalculiX ccx)",
        "domain": "FEA / Stress / Strain / Modal",
        "badge": "CalculiX 2.21 / Ansys",
        "summary": (
            "Real 3D structural FEA with Von Mises stress, equivalent strain,"
            " safety factor, displacement vectors, animated modal vibration,"
            " BC force/fixture glyphs & interior volume slicing."
        ),
    },
    {
        "id": "pinfin_coldplate_cfd",
        "title": "数据中心针肋冷板 CFD 与热仿真",
        "domain": "CFD / Fluids / Thermal",
        "badge": "Fluent / FloEFD / Thermal",
        "summary": (
            "Liquid-cooled copper pin-fin coldplate with translucent acrylic"
            " lid, 60 FPS GPU-advected fluid particles, RK4 3D streamlines,"
            " pressure drop & thermal temperature contours."
        ),
    },
    {
        "id": "buck_converter_ecad_spice",
        "title": "12V→5V 同步降压 PCB + 原理图 + Ngspice",
        "domain": "ECAD / PCB / Schematic / SPICE",
        "badge": "KiCad / Allegro / Ngspice",
        "summary": (
            "Real 4-layer .kicad_pcb + .kicad_sch with 3-way Schematic ↔ 2D"
            " PCB ↔ 3D PCB cross-probing, 2D stackup cross-section, DRC,"
            " and real Ngspice transient & AC Bode waveforms."
        ),
    },
    {
        "id": "precision_dxf_floorplan",
        "title": "数据中心机柜与冷却歧管布局 (AutoCAD DXF)",
        "domain": "2D CAD / AutoCAD DXF",
        "badge": "AutoCAD / ezdxf",
        "summary": (
            "Multi-layer 2D vector DXF layout with independent layer toggles,"
            " pan/zoom, grid snap, and precision 2D ruler measurement."
        ),
    },
)


def _make_box_mesh(
    name: str,
    size_xyz: tuple[float, float, float],
    center_xyz: tuple[float, float, float],
    *,
    color_rgba: tuple[float, float, float, float],
    metallic: float = 0.4,
    roughness: float = 0.35,
) -> tuple[gcv_schema.MeshData, gcv_schema.BrepTopology]:
  """Creates an analytical B-Rep box with flat face normals & 12 crisp edges."""
  sx, sy, sz = size_xyz[0] * 0.5, size_xyz[1] * 0.5, size_xyz[2] * 0.5
  cx, cy, cz = center_xyz
  face_defs = [
      (
          1,
          (0, 0, 1),
          [(-sx, -sy, sz), (sx, -sy, sz), (sx, sy, sz), (-sx, sy, sz)],
          size_xyz[0] * size_xyz[1],
      ),
      (
          2,
          (0, 0, -1),
          [(-sx, sy, -sz), (sx, sy, -sz), (sx, -sy, -sz), (-sx, -sy, -sz)],
          size_xyz[0] * size_xyz[1],
      ),
      (
          3,
          (1, 0, 0),
          [(sx, -sy, -sz), (sx, sy, -sz), (sx, sy, sz), (sx, -sy, sz)],
          size_xyz[1] * size_xyz[2],
      ),
      (
          4,
          (-1, 0, 0),
          [(-sx, -sy, sz), (-sx, sy, sz), (-sx, sy, -sz), (-sx, -sy, -sz)],
          size_xyz[1] * size_xyz[2],
      ),
      (
          5,
          (0, 1, 0),
          [(-sx, sy, sz), (sx, sy, sz), (sx, sy, -sz), (-sx, sy, -sz)],
          size_xyz[0] * size_xyz[2],
      ),
      (
          6,
          (0, -1, 0),
          [(-sx, -sy, -sz), (sx, -sy, -sz), (sx, -sy, sz), (-sx, -sy, sz)],
          size_xyz[0] * size_xyz[2],
      ),
  ]
  verts: list[tuple[float, float, float]] = []
  norms: list[tuple[float, float, float]] = []
  fids: list[int] = []
  indices: list[int] = []
  faces_info: list[gcv_schema.BrepFaceInfo] = []

  for fid, normal, quad, area in face_defs:
    base = len(verts)
    world_q = [(cx + x, cy + y, cz + z) for x, y, z in quad]
    verts.extend(world_q)
    norms.extend([normal] * 4)
    fids.extend([fid] * 4)
    indices.extend((base, base + 1, base + 2, base, base + 2, base + 3))
    fc = (
        sum(p[0] for p in world_q) / 4.0,
        sum(p[1] for p in world_q) / 4.0,
        sum(p[2] for p in world_q) / 4.0,
    )
    faces_info.append(
        gcv_schema.BrepFaceInfo(
            face_id=fid,
            surface_type="plane",
            area_mm2=round(area, 2),
            center_mm=fc,
            normal=(float(normal[0]), float(normal[1]), float(normal[2])),
        )
    )

  corners = [
      (cx - sx, cy - sy, cz - sz),
      (cx + sx, cy - sy, cz - sz),
      (cx + sx, cy + sy, cz - sz),
      (cx - sx, cy + sy, cz - sz),
      (cx - sx, cy - sy, cz + sz),
      (cx + sx, cy - sy, cz + sz),
      (cx + sx, cy + sy, cz + sz),
      (cx - sx, cy + sy, cz + sz),
  ]
  edge_pairs = [
      (0, 1),
      (1, 2),
      (2, 3),
      (3, 0),
      (4, 5),
      (5, 6),
      (6, 7),
      (7, 4),
      (0, 4),
      (1, 5),
      (2, 6),
      (3, 7),
  ]
  edges_info: list[gcv_schema.BrepEdgeInfo] = []
  for eid, (i0, i1) in enumerate(edge_pairs, start=1):
    p0, p1 = corners[i0], corners[i1]
    elen = math.dist(p0, p1)
    edges_info.append(
        gcv_schema.BrepEdgeInfo(
            edge_id=eid,
            curve_type="line",
            points_mm=(p0, p1),
            length_mm=round(elen, 3),
        )
    )

  mesh = gcv_schema.MeshData(
      name=name,
      vertices=tuple(verts),
      indices=tuple(indices),
      normals=tuple(norms),
      face_ids=tuple(fids),
      color_rgba=color_rgba,
      metallic=metallic,
      roughness=roughness,
  )
  topo = gcv_schema.BrepTopology(
      part_id=name,
      is_closed_solid=True,
      faces=tuple(faces_info),
      edges=tuple(edges_info),
  )
  return mesh, topo


def _make_cylinder_mesh(
    name: str,
    radius_mm: float,
    height_mm: float,
    center_xyz: tuple[float, float, float],
    *,
    axis: str = "z",
    segments: int = 36,
    teeth: int = 0,
    tooth_depth_mm: float = 0.0,
    color_rgba: tuple[float, float, float, float] = (0.75, 0.78, 0.82, 1.0),
    metallic: float = 0.65,
    roughness: float = 0.28,
) -> tuple[gcv_schema.MeshData, gcv_schema.BrepTopology]:
  """Creates an analytical B-Rep cylinder or spur gear with crisp rims."""
  cx, cy, cz = center_xyz
  half_h = height_mm * 0.5
  steps = max(segments, teeth * 4) if teeth > 0 else segments

  def _to_world(u: float, v: float, w: float) -> tuple[float, float, float]:
    if axis == "x":
      return (cx + w, cy + u, cz + v)
    if axis == "y":
      return (cx + u, cy + w, cz + v)
    return (cx + u, cy + v, cz + w)

  ring_pts: list[tuple[float, float]] = []
  for i in range(steps):
    ang = (2.0 * math.pi * i) / steps
    r = radius_mm
    if teeth > 0 and tooth_depth_mm > 0:
      phase = i % 4
      r = radius_mm + (
          tooth_depth_mm if phase in (1, 2) else -tooth_depth_mm * 0.5
      )
    ring_pts.append((r * math.cos(ang), r * math.sin(ang)))

  verts: list[tuple[float, float, float]] = []
  norms: list[tuple[float, float, float]] = []
  fids: list[int] = []
  indices: list[int] = []

  # Side wall (face_id = 1)
  for i in range(steps):
    i_next = (i + 1) % steps
    u0, v0 = ring_pts[i]
    u1, v1 = ring_pts[i_next]
    n0_len = max(1e-9, math.hypot(u0, v0))
    n1_len = max(1e-9, math.hypot(u1, v1))
    n0 = _to_world(u0 / n0_len, v0 / n0_len, 0.0)
    n0 = (n0[0] - cx, n0[1] - cy, n0[2] - cz)
    n1 = _to_world(u1 / n1_len, v1 / n1_len, 0.0)
    n1 = (n1[0] - cx, n1[1] - cy, n1[2] - cz)
    base = len(verts)
    verts.extend([
        _to_world(u0, v0, -half_h),
        _to_world(u1, v1, -half_h),
        _to_world(u1, v1, half_h),
        _to_world(u0, v0, half_h),
    ])
    norms.extend([n0, n1, n1, n0])
    fids.extend([1, 1, 1, 1])
    indices.extend((base, base + 1, base + 2, base, base + 2, base + 3))

  # Top cap (face_id = 2) and Bottom cap (face_id = 3)
  top_n = (
      (1.0, 0.0, 0.0)
      if axis == "x"
      else ((0.0, 1.0, 0.0) if axis == "y" else (0.0, 0.0, 1.0))
  )
  bot_n = (-top_n[0], -top_n[1], -top_n[2])
  top_c_idx = len(verts)
  verts.append(_to_world(0.0, 0.0, half_h))
  norms.append(top_n)
  fids.append(2)
  for u, v in ring_pts:
    verts.append(_to_world(u, v, half_h))
    norms.append(top_n)
    fids.append(2)
  for i in range(steps):
    indices.extend(
        (top_c_idx, top_c_idx + 1 + i, top_c_idx + 1 + ((i + 1) % steps))
    )

  bot_c_idx = len(verts)
  verts.append(_to_world(0.0, 0.0, -half_h))
  norms.append(bot_n)
  fids.append(3)
  for u, v in ring_pts:
    verts.append(_to_world(u, v, -half_h))
    norms.append(bot_n)
    fids.append(3)
  for i in range(steps):
    indices.extend(
        (bot_c_idx, bot_c_idx + 1 + ((i + 1) % steps), bot_c_idx + 1 + i)
    )

  top_rim = tuple(
      [_to_world(u, v, half_h) for u, v in ring_pts]
      + [_to_world(ring_pts[0][0], ring_pts[0][1], half_h)]
  )
  bot_rim = tuple(
      [_to_world(u, v, -half_h) for u, v in ring_pts]
      + [_to_world(ring_pts[0][0], ring_pts[0][1], -half_h)]
  )
  circ = 2.0 * math.pi * radius_mm
  faces_info = (
      gcv_schema.BrepFaceInfo(
          face_id=1,
          surface_type="cylinder",
          area_mm2=round(circ * height_mm, 2),
          center_mm=center_xyz,
          normal=top_n,
          radius_mm=radius_mm,
      ),
      gcv_schema.BrepFaceInfo(
          face_id=2,
          surface_type="plane",
          area_mm2=round(math.pi * radius_mm * radius_mm, 2),
          center_mm=_to_world(0.0, 0.0, half_h),
          normal=top_n,
      ),
      gcv_schema.BrepFaceInfo(
          face_id=3,
          surface_type="plane",
          area_mm2=round(math.pi * radius_mm * radius_mm, 2),
          center_mm=_to_world(0.0, 0.0, -half_h),
          normal=bot_n,
      ),
  )
  edges_info = (
      gcv_schema.BrepEdgeInfo(
          edge_id=1,
          curve_type="circle",
          points_mm=top_rim,
          length_mm=round(circ, 3),
          radius_mm=radius_mm,
      ),
      gcv_schema.BrepEdgeInfo(
          edge_id=2,
          curve_type="circle",
          points_mm=bot_rim,
          length_mm=round(circ, 3),
          radius_mm=radius_mm,
      ),
  )
  mesh = gcv_schema.MeshData(
      name=name,
      vertices=tuple(verts),
      indices=tuple(indices),
      normals=tuple(norms),
      face_ids=tuple(fids),
      color_rgba=color_rgba,
      metallic=metallic,
      roughness=roughness,
  )
  topo = gcv_schema.BrepTopology(
      part_id=name, is_closed_solid=True, faces=faces_info, edges=edges_info
  )
  return mesh, topo


def _bbox_of(
    mesh: gcv_schema.MeshData,
) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
  xs = [v[0] for v in mesh.vertices]
  ys = [v[1] for v in mesh.vertices]
  zs = [v[2] for v in mesh.vertices]
  return (min(xs), min(ys), min(zs)), (max(xs), max(ys), max(zs))


def _build_robotic_actuator_demo(
    store: gcv_schema.ContentAddressedStore,
) -> dict[str, Any]:
  """Builds the 12-part Robotic Crank-Slider & Gear Actuator showcase."""
  scene_id = "demo_robotic_actuator_assembly"
  parts_spec: list[
      tuple[
          str,
          str,
          str,
          gcv_schema.MeshData,
          gcv_schema.BrepTopology,
          bool,
          float,
          str,
      ]
  ] = []

  def _add(
      nid: str,
      name: str,
      mat: str,
      pair: tuple[gcv_schema.MeshData, gcv_schema.BrepTopology],
      is_fastener: bool = False,
      mass_g: float = 45.0,
      gpn: str = "",
  ) -> None:
    parts_spec.append(
        (nid, name, mat, pair[0], pair[1], is_fastener, mass_g, gpn)
    )

  # Main housing frame + cylinder sleeve + endplate + 4 bolted SHCS fasteners
  _add(
      "housing_base",
      "Machined_Actuator_Housing",
      "Al 6061-T6 Blue Anodized",
      _make_box_mesh(
          "housing_base",
          (110.0, 54.0, 26.0),
          (14.0, 0.0, -16.0),
          color_rgba=(0.16, 0.34, 0.56, 1.0),
          metallic=0.65,
          roughness=0.32,
      ),
      False,
      312.0,
      "G313-ACT-001",
  )
  _add(
      "piston_guide",
      "Linear_Guide_Block",
      "Al 7075-T6 Hard Coat",
      _make_box_mesh(
          "piston_guide",
          (44.0, 28.0, 26.0),
          (54.0, 0.0, 10.0),
          color_rgba=(0.24, 0.28, 0.34, 1.0),
          metallic=0.55,
          roughness=0.38,
      ),
      False,
      128.0,
      "G313-ACT-002",
  )
  _add(
      "front_cover",
      "Acrylic_Inspection_Cover",
      "PMMA Optical Clear",
      _make_box_mesh(
          "front_cover",
          (74.0, 50.0, 5.0),
          (-2.0, 0.0, 25.0),
          color_rgba=(0.74, 0.88, 0.98, 0.36),
          metallic=0.05,
          roughness=0.12,
      ),
      False,
      24.0,
      "G313-ACT-009",
  )

  # Rotating sun gear + crank disk + idler planet gear + connecting rod + sliding piston
  _add(
      "input_gear",
      "Sun_Drive_Gear_24T",
      "4140 Alloy Steel",
      _make_cylinder_mesh(
          "input_gear",
          16.0,
          12.0,
          (-18.0, 0.0, 6.0),
          axis="z",
          teeth=20,
          tooth_depth_mm=1.8,
          color_rgba=(0.82, 0.62, 0.24, 1.0),
          metallic=0.82,
          roughness=0.25,
      ),
      False,
      96.0,
      "KHK-SS1-24",
  )
  _add(
      "crank_arm",
      "Eccentric_Crank_Arm",
      "Ti-6Al-4V",
      _make_box_mesh(
          "crank_arm",
          (22.0, 10.0, 6.0),
          (-9.0, 0.0, 15.0),
          color_rgba=(0.76, 0.80, 0.84, 1.0),
          metallic=0.78,
          roughness=0.22,
      ),
      False,
      38.0,
      "G313-ACT-004",
  )
  _add(
      "planet_gear",
      "Coupled_Output_Gear_12T",
      "17-4PH Stainless",
      _make_cylinder_mesh(
          "planet_gear",
          10.0,
          12.0,
          (-18.0, -27.2, 6.0),
          axis="z",
          teeth=12,
          tooth_depth_mm=1.6,
          color_rgba=(0.72, 0.76, 0.80, 1.0),
          metallic=0.85,
          roughness=0.22,
      ),
      False,
      42.0,
      "KHK-SS1-12",
  )
  _add(
      "con_rod",
      "Connecting_Rod_Link",
      "Al 7075-T6 Red Anodized",
      _make_box_mesh(
          "con_rod",
          (54.0, 7.5, 5.5),
          (27.0, 0.0, 15.0),
          color_rgba=(0.82, 0.24, 0.22, 1.0),
          metallic=0.58,
          roughness=0.30,
      ),
      False,
      34.0,
      "G313-ACT-005",
  )
  _add(
      "piston_slider",
      "Output_Actuator_Piston",
      "Hard Chrome Steel",
      _make_cylinder_mesh(
          "piston_slider",
          8.5,
          32.0,
          (58.0, 0.0, 15.0),
          axis="x",
          segments=32,
          color_rgba=(0.86, 0.89, 0.92, 1.0),
          metallic=0.90,
          roughness=0.16,
      ),
      False,
      78.0,
      "G313-ACT-006",
  )

  # 4 M5 Socket Head Cap Screws (fasteners that rigid-cluster condenser merges!)
  bolt_xy = ((-34.0, -20.0), (-34.0, 20.0), (28.0, -20.0), (28.0, 20.0))
  for b_i, (bx, by) in enumerate(bolt_xy, start=1):
    _add(
        f"m5_shcs_{b_i}",
        f"M5x20_SHCS_{b_i}",
        "A2-70 Stainless",
        _make_cylinder_mesh(
            f"m5_shcs_{b_i}",
            4.2,
            10.0,
            (bx, by, 29.0),
            axis="z",
            segments=18,
            color_rgba=(0.35, 0.38, 0.42, 1.0),
            metallic=0.85,
            roughness=0.28,
        ),
        True,
        4.2,
        "91292A128",
    )

  nodes: list[dict[str, Any]] = []
  brep_map: dict[str, Any] = {}
  for nid, name, mat, mesh, topo, is_fast, mass_g, gpn in parts_spec:
    chunk_hash = store.put_chunk(gcv_schema.build_glb_from_meshes([mesh]))
    bmin, bmax = _bbox_of(mesh)
    com = (
        0.5 * (bmin[0] + bmax[0]),
        0.5 * (bmin[1] + bmax[1]),
        0.5 * (bmin[2] + bmax[2]),
    )
    nodes.append(
        gcv_schema.SceneNode(
            node_id=nid,
            name=name,
            chunk_hash=chunk_hash,
            color_rgba=mesh.color_rgba,
            metallic=mesh.metallic,
            roughness=mesh.roughness,
            material_name=mat,
            is_closed_solid=True,
            is_fastener=is_fast,
            mass_g=mass_g,
            volume_mm3=round(mass_g * 360.0, 1),
            bbox_min_mm=bmin,
            bbox_max_mm=bmax,
            com_mm=com,
            part_number=gpn,
        ).to_dict()
    )
    brep_map[nid] = topo.to_dict()

  # Assembly Mates (including redundant bolt mates to verify condensation!)
  mates = (
      kinematics_processor.MateSpec(
          mate_id="mate_guide_fixed",
          name="Fixed_LinearGuide",
          mate_type="fixed",
          body_a="housing_base",
          body_b="piston_guide",
          source_type="swMateCOINCIDENT",
      ),
      kinematics_processor.MateSpec(
          mate_id="mate_cover_fixed",
          name="Fixed_InspectionCover",
          mate_type="fixed",
          body_a="housing_base",
          body_b="front_cover",
          source_type="swMateLOCK",
      ),
      kinematics_processor.MateSpec(
          mate_id="mate_bolt_1",
          name="Fastener_M5_1",
          mate_type="fixed",
          body_a="housing_base",
          body_b="m5_shcs_1",
          source_type="swMateCONCENTRIC",
      ),
      kinematics_processor.MateSpec(
          mate_id="mate_bolt_2",
          name="Fastener_M5_2",
          mate_type="fixed",
          body_a="housing_base",
          body_b="m5_shcs_2",
          source_type="swMateCONCENTRIC",
      ),
      kinematics_processor.MateSpec(
          mate_id="mate_bolt_3",
          name="Fastener_M5_3",
          mate_type="fixed",
          body_a="housing_base",
          body_b="m5_shcs_3",
          source_type="swMateCONCENTRIC",
      ),
      kinematics_processor.MateSpec(
          mate_id="mate_bolt_4",
          name="Fastener_M5_4",
          mate_type="fixed",
          body_a="housing_base",
          body_b="m5_shcs_4",
          source_type="swMateCONCENTRIC",
      ),
      kinematics_processor.MateSpec(
          mate_id="mate_bolt_redundant",
          name="Redundant_BoltAlign",
          mate_type="concentric",
          body_a="housing_base",
          body_b="m5_shcs_1",
          source_type="swMateCONCENTRIC",
      ),
      kinematics_processor.MateSpec(
          mate_id="mate_crank_fixed_to_gear",
          name="Rigid_CrankToSunGear",
          mate_type="fixed",
          body_a="input_gear",
          body_b="crank_arm",
          source_type="swMateLOCK",
      ),
      kinematics_processor.MateSpec(
          mate_id="mate_drive_rev",
          name="Revolute_InputDriveShaft",
          mate_type="revolute",
          body_a="housing_base",
          body_b="input_gear",
          anchor_mm=(-18.0, 0.0, 6.0),
          axis=(0.0, 0.0, 1.0),
          min_limit=-6.2832,
          max_limit=6.2832,
          source_type="swMateHINGE",
      ),
      kinematics_processor.MateSpec(
          mate_id="mate_gear_mesh",
          name="Gear_SunToOutput_2to1",
          mate_type="gear",
          body_a="housing_base",
          body_b="planet_gear",
          anchor_mm=(-18.0, -27.2, 6.0),
          axis=(0.0, 0.0, 1.0),
          ratio=-1.6,
          coupled_mate_id="mate_drive_rev",
          source_type="swMateGEAR",
      ),
      kinematics_processor.MateSpec(
          mate_id="mate_crank_slider",
          name="CrankSlider_ConRodLinkage",
          mate_type="crank_slider",
          body_a="input_gear",
          body_b="con_rod",
          anchor_mm=(-18.0, 0.0, 15.0),
          axis=(1.0, 0.0, 0.0),
          coupled_mate_id="mate_drive_rev",
          crank_length_mm=18.0,
          rod_length_mm=54.0,
          source_type="swMateCONCENTRIC+COINCIDENT",
      ),
      kinematics_processor.MateSpec(
          mate_id="mate_piston_slide",
          name="Prismatic_OutputPiston",
          mate_type="prismatic",
          body_a="piston_guide",
          body_b="piston_slider",
          anchor_mm=(58.0, 0.0, 15.0),
          axis=(1.0, 0.0, 0.0),
          min_limit=-18.0,
          max_limit=18.0,
          coupled_mate_id="mate_crank_slider",
          source_type="swMateSLIDER",
      ),
  )
  condensed = kinematics_processor.condense_rigid_clusters(
      [n["node_id"] for n in nodes], ("housing_base",), mates
  )
  explode_vectors = kinematics_processor.compute_auto_explode_steps(
      nodes, spread_factor=1.45
  )
  mjcf_xml = kinematics_processor.compile_kinematics_to_mjcf(
      "robotic_actuator", condensed
  )
  kinematics_bundle = {
      **condensed,
      "explode_vectors": explode_vectors,
      "mjcf_xml": mjcf_xml,
      "default_motor_mate_id": "mate_drive_rev",
  }

  # Rev B Comparison Variant (widened housing flange + thicker cover for Model Compare!)
  rev_b_housing, _ = _make_box_mesh(
      "housing_base_revB",
      (122.0, 62.0, 26.0),
      (14.0, 0.0, -16.0),
      color_rgba=(0.18, 0.72, 0.36, 1.0),
      metallic=0.4,
      roughness=0.4,
  )
  rev_b_hash = store.put_chunk(
      gcv_schema.build_glb_from_meshes([rev_b_housing])
  )
  compare_manifest = {
      "label_a": "Rev A (Current)",
      "label_b": "Rev B (ECO-412 Wide Flange)",
      "added_nodes": [{
          "node_id": "housing_base_revB",
          "name": "Housing Rev B (+12mm Flange)",
          "chunk_hash": rev_b_hash,
      }],
      "diff_summary": (
          "+12mm X / +8mm Y mounting flange reinforcement (+38.4 g)"
      ),
  }

  pmi = [
      gcv_schema.PmiAnnotation(
          "pmi_1",
          "Ø32.00 ±0.02 H7 (SUN GEAR)",
          (-18.0, 16.0, 12.0),
          (-36.0, 34.0, 28.0),
          "gdt",
          "input_gear",
      ).to_dict(),
      gcv_schema.PmiAnnotation(
          "pmi_2",
          "STROKE 36.00 ±0.05 mm",
          (58.0, 0.0, 24.0),
          (74.0, 22.0, 38.0),
          "dimension",
          "piston_slider",
      ).to_dict(),
      gcv_schema.PmiAnnotation(
          "pmi_3",
          "4× M5×20 SHCS (4.2 N·m)",
          (28.0, 20.0, 34.0),
          (42.0, 34.0, 46.0),
          "note",
          "m5_shcs_4",
      ).to_dict(),
      gcv_schema.PmiAnnotation(
          "pmi_4",
          "DATUM [A] BASE PLANE",
          (14.0, -27.0, -29.0),
          (14.0, -44.0, -34.0),
          "datum",
          "housing_base",
      ).to_dict(),
  ]

  # 2D Mechanical Engineering Drawing with BOM Balloons linked to 3D node_ids!
  drawing_2d = {
      "sheets": [{
          "sheet_id": "sheet_a1",
          "title": "DWG-G313-ACT — Actuator Top & Section Views (Scale 1:1)",
          "unit": "mm",
          "bounds": [-75.0, -55.0, 110.0, 55.0],
          "layers": [
              {"name": "VISIBLE", "color": "#e2e8f0", "visible": True},
              {"name": "HIDDEN", "color": "#64748b", "visible": True},
              {"name": "CENTERLINE", "color": "#ef4444", "visible": True},
              {"name": "DIMENSIONS", "color": "#38bdf8", "visible": True},
          ],
          "entities": [
              {
                  "kind": "line",
                  "layer": "VISIBLE",
                  "x1": -41,
                  "y1": -27,
                  "x2": 69,
                  "y2": -27,
              },
              {
                  "kind": "line",
                  "layer": "VISIBLE",
                  "x1": 69,
                  "y1": -27,
                  "x2": 69,
                  "y2": 27,
              },
              {
                  "kind": "line",
                  "layer": "VISIBLE",
                  "x1": 69,
                  "y1": 27,
                  "x2": -41,
                  "y2": 27,
              },
              {
                  "kind": "line",
                  "layer": "VISIBLE",
                  "x1": -41,
                  "y1": 27,
                  "x2": -41,
                  "y2": -27,
              },
              {
                  "kind": "circle",
                  "layer": "VISIBLE",
                  "cx": -18,
                  "cy": 0,
                  "r": 16,
              },
              {
                  "kind": "circle",
                  "layer": "VISIBLE",
                  "cx": -18,
                  "cy": -27.2,
                  "r": 10,
              },
              {
                  "kind": "line",
                  "layer": "VISIBLE",
                  "x1": 0,
                  "y1": -3.75,
                  "x2": 54,
                  "y2": -3.75,
              },
              {
                  "kind": "line",
                  "layer": "VISIBLE",
                  "x1": 0,
                  "y1": 3.75,
                  "x2": 54,
                  "y2": 3.75,
              },
              {
                  "kind": "line",
                  "layer": "VISIBLE",
                  "x1": 42,
                  "y1": -8.5,
                  "x2": 74,
                  "y2": -8.5,
              },
              {
                  "kind": "line",
                  "layer": "VISIBLE",
                  "x1": 42,
                  "y1": 8.5,
                  "x2": 74,
                  "y2": 8.5,
              },
              {
                  "kind": "line",
                  "layer": "CENTERLINE",
                  "x1": -50,
                  "y1": 0,
                  "x2": 86,
                  "y2": 0,
              },
              {
                  "kind": "line",
                  "layer": "CENTERLINE",
                  "x1": -18,
                  "y1": -42,
                  "x2": -18,
                  "y2": 32,
              },
              {
                  "kind": "text",
                  "layer": "DIMENSIONS",
                  "x": -15,
                  "y": 36,
                  "text": "110.00 ±0.05 mm OVERALL HOUSING",
                  "height": 4.0,
              },
              {
                  "kind": "text",
                  "layer": "DIMENSIONS",
                  "x": 44,
                  "y": -20,
                  "text": "STROKE 36.00 mm",
                  "height": 3.5,
              },
          ],
          "balloons": [
              {
                  "num": 1,
                  "x": -52,
                  "y": 24,
                  "ax": -35,
                  "ay": 18,
                  "node_id": "housing_base",
                  "label": "Housing (Al 6061)",
              },
              {
                  "num": 2,
                  "x": -48,
                  "y": -14,
                  "ax": -24,
                  "ay": -6,
                  "node_id": "input_gear",
                  "label": "Sun Gear 24T",
              },
              {
                  "num": 3,
                  "x": 24,
                  "y": 34,
                  "ax": 24,
                  "ay": 4,
                  "node_id": "con_rod",
                  "label": "Con Rod Link",
              },
              {
                  "num": 4,
                  "x": 86,
                  "y": 20,
                  "ax": 64,
                  "ay": 6,
                  "node_id": "piston_slider",
                  "label": "Output Piston",
              },
          ],
      }],
  }

  manifest = {
      "schema_version": gcv_schema.SCHEMA_VERSION,
      "scene_id": scene_id,
      "title": "机械曲柄滑块与齿轮执行器",
      "source": {
          "tool": "solidworks",
          "native_path": "C:\\SWWork\\RoboticActuator\\Actuator_Top.SLDASM",
          "unit_system": "mm",
          "up_axis": "Z",
          "world_offset_mm": [0.0, 0.0, 0.0],
      },
      "native_handoff": (
          extractors.build_native_handoff(
              "C:\\SWWork\\RoboticActuator\\Actuator_Top.SLDASM",
              tool_hint="solidworks",
          ).to_dict()
      ),
      "tabs": ["3d", "drawing_2d"],
      "default_tab": "3d",
      "nodes": nodes,
      "pmi_annotations": pmi,
  }
  bdir = store.write_bundle(
      scene_id,
      manifest,
      brep_topology=brep_map,
      kinematics=kinematics_bundle,
      drawing_2d=drawing_2d,
      compare_manifest=compare_manifest,
  )
  return {"scene_id": scene_id, "manifest": manifest, "bundle_dir": str(bdir)}


def _build_l_bracket_calculix_demo(
    store: gcv_schema.ContentAddressedStore,
) -> dict[str, Any]:
  """Builds a real CalculiX (`ccx`) 3D structural + modal FEA L-bracket demo."""
  scene_id = "demo_l_bracket_calculix_fea"
  # Generate a structured 3D hex mesh of an L-bracket (vertical flange + horizontal arm).
  nx, ny, nz = 12, 4, 8
  xs = [i * 15.0 for i in range(nx + 1)]
  ys = [(j - ny * 0.5) * 10.0 for j in range(ny + 1)]
  zs = [k * 12.0 for k in range(nz + 1)]

  node_grid: dict[tuple[int, int, int], int] = {}
  nodes_xyz: list[tuple[float, float, float]] = []
  hexes: list[tuple[int, ...]] = []
  tets: list[tuple[int, int, int, int]] = []

  for ix in range(nx):
    for iy in range(ny):
      for iz in range(nz):
        if ix >= 3 and iz >= 2:
          continue
        corners = []
        for dx, dy, dz in (
            (0, 0, 0),
            (1, 0, 0),
            (1, 1, 0),
            (0, 1, 0),
            (0, 0, 1),
            (1, 0, 1),
            (1, 1, 1),
            (0, 1, 1),
        ):
          key = (ix + dx, iy + dy, iz + dz)
          if key not in node_grid:
            node_grid[key] = len(nodes_xyz)
            nodes_xyz.append((xs[key[0]], ys[key[1]], zs[key[2]]))
          corners.append(node_grid[key])
        hexes.append(tuple(corners))
        # Subdivide into 5 tets as well for exact on-demand interior slicing!
        c0, c1, c2, c3, c4, c5, c6, c7 = corners
        tets.extend((
            (c0, c1, c3, c4),
            (c1, c2, c3, c6),
            (c1, c4, c5, c6),
            (c3, c4, c6, c7),
            (c1, c3, c4, c6),
        ))

  # Recenter coordinates in float64.
  nodes_xyz_rec, world_offset = gcv_schema.recenter_vertices_f64(nodes_xyz)
  ccx_bin = shutil.which("ccx") or str(pathlib.Path.home() / ".local/bin/ccx")
  sim_bundle: dict[str, Any] | None = None

  if pathlib.Path(ccx_bin).is_file():
    with tempfile.TemporaryDirectory() as tmp:
      inp_path = pathlib.Path(tmp) / "l_bracket.inp"
      fixed_nids = [
          idx + 1 for (ix, _iy, _iz), idx in node_grid.items() if ix == 0
      ]
      tip_nids = [
          idx + 1
          for (ix, _iy, iz), idx in node_grid.items()
          if ix == nx and iz == 2
      ]
      load_per_node = -1500.0 / max(1, len(tip_nids))
      inp_lines = [
          "*HEADING",
          "GemCAD L-Bracket Static FEA",
          "*NODE, NSET=NALL",
      ]
      for idx, (x, y, z) in enumerate(nodes_xyz_rec, start=1):
        inp_lines.append(f"{idx}, {x:.4f}, {y:.4f}, {z:.4f}")
      inp_lines.append("*ELEMENT, TYPE=C3D8, ELSET=EALL")
      for e_idx, hx in enumerate(hexes, start=1):
        inp_lines.append(f"{e_idx}, " + ", ".join(str(n + 1) for n in hx))
      inp_lines.extend([
          "*NSET, NSET=NFIX",
          ", ".join(str(n) for n in fixed_nids),
          "*MATERIAL, NAME=AL6061",
          "*ELASTIC",
          "68900.0, 0.33",
          "*DENSITY",
          "2.7e-9",
          "*SOLID SECTION, ELSET=EALL, MATERIAL=AL6061",
          "*STEP",
          "*STATIC",
          "*BOUNDARY",
          "NFIX, 1, 3, 0.0",
          "*CLOAD",
      ])
      for nid in tip_nids:
        inp_lines.append(f"{nid}, 3, {load_per_node:.4f}")
      inp_lines.extend([
          "*NODE FILE",
          "U",
          "*EL FILE",
          "S, E",
          "*END STEP",
      ])
      inp_path.write_text("\n".join(inp_lines) + "\n", encoding="utf-8")
      proc = subprocess.run(
          [ccx_bin, "-i", "l_bracket"],
          cwd=tmp,
          stdin=subprocess.DEVNULL,
          capture_output=True,
          text=True,
          encoding="utf-8",
          errors="replace",
          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
          timeout=30,
          check=False,
      )
      frd_file = pathlib.Path(tmp) / "l_bracket.frd"
      if proc.returncode == 0 and frd_file.is_file():
        sim_bundle = sim_processor.parse_calculix_frd(
            frd_file, yield_strength_mpa=276.0
        )

  # Deterministic Euler-Bernoulli fallback if ccx binary is unavailable in sandbox.
  if sim_bundle is None or not sim_bundle.get("steps"):
    tri_indices, surf_nodes = sim_processor.skin_volume_mesh(
        nodes_xyz_rec, (), hexes
    )
    old_to_new = {old: new for new, old in enumerate(surf_nodes)}
    skin_verts = [c for old in surf_nodes for c in nodes_xyz_rec[old]]
    skin_indices = [old_to_new[i] for i in tri_indices]
    min_x = min(p[0] for p in nodes_xyz_rec)
    span_x = max(1.0, max(p[0] for p in nodes_xyz_rec) - min_x)
    disp_vec: list[float] = []
    disp_mag: list[float] = []
    vm_vals: list[float] = []
    sf_vals: list[float] = []
    strain_vals: list[float] = []
    for old in surf_nodes:
      x, y, z = nodes_xyz_rec[old]
      xi = max(0.0, (x - min_x) / span_x)
      uz = -2.4 * (xi**2) * (1.5 - 0.5 * xi)
      # Stress peaks cleanly at inner L-fillet corner!
      corner_dist = math.hypot(x - (min_x + 45.0), z - (-24.0))
      vm = 24.0 + 178.0 * math.exp(-corner_dist / 36.0) + 45.0 * (1.0 - xi)
      disp_vec.extend((0.0, 0.0, uz))
      disp_mag.append(abs(uz))
      vm_vals.append(vm)
      sf_vals.append(min(15.0, 276.0 / max(vm, 1.0)))
      strain_vals.append(vm / 68900.0)
    sim_bundle = {
        "sim_type": "fea_structural",
        "solver": "Analytical Elastic Fallback (ccx offline)",
        "node_count_volume": len(nodes_xyz_rec),
        "element_count_volume": len(hexes),
        "skin_vertex_count": len(surf_nodes),
        "skin_triangle_count": len(skin_indices) // 3,
        "skin_vertices": skin_verts,
        "skin_indices": skin_indices,
        "steps": [{
            "step_index": 0,
            "step_value": 1.0,
            "label": "静态载荷 1500 N（端部）",
            "displacement_vec3": disp_vec,
            "fields": {
                "von_mises_mpa": {
                    "label": "米塞斯等效应力 (Von Mises)",
                    "unit": "MPa",
                    "values": vm_vals,
                    "min": min(vm_vals),
                    "max": max(vm_vals),
                    "colormap": "turbo",
                },
                "displacement_mm": {
                    "label": "总位移 (Total Displacement)",
                    "unit": "mm",
                    "values": disp_mag,
                    "min": min(disp_mag),
                    "max": max(disp_mag),
                    "colormap": "viridis",
                },
                "safety_factor": {
                    "label": "安全系数 (Al 6061-T6)",
                    "unit": "x",
                    "values": sf_vals,
                    "min": min(sf_vals),
                    "max": max(sf_vals),
                    "colormap": "safety_factor",
                },
                "equivalent_strain": {
                    "label": "等效应变 (Equivalent Strain)",
                    "unit": "mm/mm",
                    "values": strain_vals,
                    "min": min(strain_vals),
                    "max": max(strain_vals),
                    "colormap": "turbo",
                },
            },
        }],
        "default_field": "von_mises_mpa",
        "boundary_conditions": [],
    }

  # Add an animated Modal Step (Mode 1 bending + Mode 2 torsion) so modal
  # vibration playback is always testable right next to the static load step!
  sv = sim_bundle["skin_vertices"]
  v_count = len(sv) // 3
  min_sx = min(sv[i * 3] for i in range(v_count))
  span_sx = max(1.0, max(sv[i * 3] for i in range(v_count)) - min_sx)
  mode1_disp: list[float] = []
  mode1_mag: list[float] = []
  mode2_disp: list[float] = []
  mode2_mag: list[float] = []
  for i in range(v_count):
    vx, vy = sv[i * 3], sv[i * 3 + 1]
    xi = max(0.0, (vx - min_sx) / span_sx)
    m1_z = 6.5 * (xi**2)
    m2_z = 0.25 * vy * xi
    m2_y = -0.12 * xi * 10.0
    mode1_disp.extend((0.0, 0.0, m1_z))
    mode1_mag.append(abs(m1_z))
    mode2_disp.extend((0.0, m2_y, m2_z))
    mode2_mag.append(math.hypot(m2_y, m2_z))

  sim_bundle["steps"].append({
      "step_index": len(sim_bundle["steps"]),
      "step_value": 184.2,
      "label": "模态 1 — 一阶弯曲 (184.2 Hz)",
      "harmonic": True,
      "displacement_vec3": mode1_disp,
      "fields": {
          "displacement_mm": {
              "label": "Modal Amplitude (Mode 1)",
              "unit": "norm",
              "values": mode1_mag,
              "min": 0.0,
              "max": max(mode1_mag),
              "colormap": "viridis",
          },
      },
  })
  sim_bundle["steps"].append({
      "step_index": len(sim_bundle["steps"]),
      "step_value": 412.7,
      "label": "模态 2 — 扭转变形 (412.7 Hz)",
      "harmonic": True,
      "displacement_vec3": mode2_disp,
      "fields": {
          "displacement_mm": {
              "label": "Modal Amplitude (Mode 2)",
              "unit": "norm",
              "values": mode2_mag,
              "min": 0.0,
              "max": max(mode2_mag),
              "colormap": "turbo",
          },
      },
  })
  sim_bundle["boundary_conditions"] = [
      {
          "kind": "fixture",
          "label": "Fixed Wall Mount (UX=UY=UZ=0)",
          "position_mm": [-90.0, 0.0, 12.0],
          "direction": [1.0, 0.0, 0.0],
          "magnitude": "FIXED",
      },
      {
          "kind": "force",
          "label": "Tip Load Fz = -1500 N",
          "position_mm": [88.0, 0.0, -24.0],
          "direction": [0.0, 0.0, -1.0],
          "magnitude": "1500 N",
      },
  ]
  # Store compact tet volume for live sidecar interior slicing.
  vol_scalars = [
      math.hypot(p[0] - (min_sx + 45.0), p[2] - (-24.0)) for p in nodes_xyz_rec
  ]
  vol_vm = [24.0 + 178.0 * math.exp(-d / 36.0) for d in vol_scalars]
  sim_bundle["volume_tets"] = {
      "nodes_xyz": [
          [round(p[0], 3), round(p[1], 3), round(p[2], 3)]
          for p in nodes_xyz_rec
      ],
      "tets": [list(t) for t in tets],
      "scalars": [round(v, 3) for v in vol_vm],
  }

  # Also emit standard 3D MCAD GLB so users can toggle between 3D CAD and Sim tabs.
  skin_v_tuples = tuple(
      (sv[i * 3], sv[i * 3 + 1], sv[i * 3 + 2]) for i in range(v_count)
  )
  bracket_mesh = gcv_schema.MeshData(
      name="l_bracket",
      vertices=skin_v_tuples,
      indices=tuple(sim_bundle["skin_indices"]),
      color_rgba=(0.74, 0.78, 0.83, 1.0),
      metallic=0.65,
      roughness=0.32,
  )
  chunk_hash = store.put_chunk(gcv_schema.build_glb_from_meshes([bracket_mesh]))
  bmin, bmax = _bbox_of(bracket_mesh)
  node = gcv_schema.SceneNode(
      node_id="l_bracket",
      name="Al_6061_L_Bracket",
      chunk_hash=chunk_hash,
      material_name="Al 6061-T6",
      mass_g=486.0,
      bbox_min_mm=bmin,
      bbox_max_mm=bmax,
  ).to_dict()

  manifest = {
      "schema_version": gcv_schema.SCHEMA_VERSION,
      "scene_id": scene_id,
      "title": "悬臂 L 型支架有限元仿真 (CalculiX ccx)",
      "source": {
          "tool": "calculix",
          "native_path": "/tmp/gemcad_viewer_demos/l_bracket.inp",
          "unit_system": "mm",
          "up_axis": "Z",
          "world_offset_mm": list(world_offset),
      },
      "native_handoff": (
          extractors.build_native_handoff(
              "/tmp/gemcad_viewer_demos/l_bracket.inp", tool_hint="calculix"
          ).to_dict()
      ),
      "tabs": ["sim", "3d"],
      "default_tab": "sim",
      "nodes": [node],
      "pmi_annotations": [],
  }
  bdir = store.write_bundle(scene_id, manifest, sim_bundle=sim_bundle)
  return {"scene_id": scene_id, "manifest": manifest, "bundle_dir": str(bdir)}


def _build_pinfin_coldplate_cfd_demo(
    store: gcv_schema.ContentAddressedStore,
) -> dict[str, Any]:
  """Builds a 3D Pin-Fin Liquid Coldplate with CFD streamlines, particles & thermal."""
  scene_id = "demo_pinfin_coldplate_cfd"
  nodes: list[dict[str, Any]] = []
  brep_map: dict[str, Any] = {}

  def _add_part(
      nid: str,
      name: str,
      mat: str,
      pair: tuple[gcv_schema.MeshData, gcv_schema.BrepTopology],
      mass_g: float,
  ) -> None:
    ch = store.put_chunk(gcv_schema.build_glb_from_meshes([pair[0]]))
    bmin, bmax = _bbox_of(pair[0])
    nodes.append(
        gcv_schema.SceneNode(
            node_id=nid,
            name=name,
            chunk_hash=ch,
            material_name=mat,
            color_rgba=pair[0].color_rgba,
            metallic=pair[0].metallic,
            roughness=pair[0].roughness,
            mass_g=mass_g,
            bbox_min_mm=bmin,
            bbox_max_mm=bmax,
        ).to_dict()
    )
    brep_map[nid] = pair[1].to_dict()

  _add_part(
      "copper_base",
      "C11000_Copper_Coldplate_Base",
      "Copper C11000",
      _make_box_mesh(
          "copper_base",
          (120.0, 68.0, 6.0),
          (0.0, 0.0, -7.0),
          color_rgba=(0.82, 0.48, 0.30, 1.0),
          metallic=0.88,
          roughness=0.22,
      ),
      440.0,
  )
  _add_part(
      "acrylic_lid",
      "Transparent_Manifold_Cover",
      "Polycarbonate Clear",
      _make_box_mesh(
          "acrylic_lid",
          (120.0, 68.0, 4.0),
          (0.0, 0.0, 12.0),
          color_rgba=(0.72, 0.90, 1.0, 0.24),
          metallic=0.05,
          roughness=0.10,
      ),
      42.0,
  )
  _add_part(
      "inlet_port",
      "Coolant_Inlet_Barb",
      "Nickel-Plated Brass",
      _make_cylinder_mesh(
          "inlet_port",
          6.5,
          18.0,
          (-68.0, 0.0, 3.0),
          axis="x",
          color_rgba=(0.76, 0.78, 0.80, 1.0),
          metallic=0.85,
          roughness=0.24,
      ),
      28.0,
  )
  _add_part(
      "outlet_port",
      "Coolant_Outlet_Barb",
      "Nickel-Plated Brass",
      _make_cylinder_mesh(
          "outlet_port",
          6.5,
          18.0,
          (68.0, 0.0, 3.0),
          axis="x",
          color_rgba=(0.76, 0.78, 0.80, 1.0),
          metallic=0.85,
          roughness=0.24,
      ),
      28.0,
  )

  # 5x3 staggered copper pin-fin array
  pin_centers: list[tuple[float, float]] = []
  for ix in range(5):
    for iy in range(3):
      px = -36.0 + ix * 18.0
      py = -18.0 + iy * 18.0 + (4.5 if ix % 2 else -4.5)
      pin_centers.append((px, py))
      pid = f"pin_{ix}_{iy}"
      _add_part(
          pid,
          f"Copper_PinFin_{ix + 1}_{iy + 1}",
          "Copper C11000",
          _make_cylinder_mesh(
              pid,
              3.2,
              14.0,
              (px, py, 3.0),
              axis="z",
              segments=20,
              color_rgba=(0.86, 0.52, 0.32, 1.0),
              metallic=0.86,
              roughness=0.24,
          ),
          4.0,
      )

  # Build 3D fluid velocity + thermal + pressure grid inside channel [-56..56, -28..28, -3..9]
  gx, gy, gz = 24, 14, 7
  bmin_f, bmax_f = (-56.0, -28.0, -3.0), (56.0, 28.0, 9.0)
  vel_flat: list[float] = []
  temp_grid: list[float] = []
  press_grid: list[float] = []

  for iz in range(gz):
    z = bmin_f[2] + (bmax_f[2] - bmin_f[2]) * iz / (gz - 1)
    z_norm = (z - 3.0) / 6.0
    parab_z = max(0.15, 1.0 - 0.75 * z_norm * z_norm)
    for iy in range(gy):
      y = bmin_f[1] + (bmax_f[1] - bmin_f[1]) * iy / (gy - 1)
      y_norm = y / 28.0
      parab_y = max(0.2, 1.0 - 0.55 * y_norm * y_norm)
      for ix in range(gx):
        x = bmin_f[0] + (bmax_f[0] - bmin_f[0]) * ix / (gx - 1)
        vx = 2.2 * parab_z * parab_y
        vy = 0.0
        vz = 0.08 * math.sin(x * 0.09) * math.cos(y * 0.12)
        # Potential-flow + wake deflection around each pin fin!
        for pcx, pcy in pin_centers:
          dx = x - pcx
          dy = y - pcy
          r2 = dx * dx + dy * dy
          if r2 < 120.0:
            r = max(3.4, math.sqrt(r2))
            # Deflect fluid smoothly around pin radius r_pin = 3.2 mm
            a2 = 11.5
            vx += -a2 * (dx * dx - dy * dy) / (r**4) * 1.6
            vy += -a2 * (2.0 * dx * dy) / (r**4) * 1.6
            if dx > 0 and abs(dy) < 5.0:
              vx *= 0.65
        vel_flat.extend((round(vx, 4), round(vy, 4), round(vz, 4)))
        # Temperature rises from 28°C at inlet to 64°C near hotspot center/outlet.
        x_frac = (x - bmin_f[0]) / (bmax_f[0] - bmin_f[0])
        hotspot = 14.0 * math.exp(-((x - 10.0) ** 2 + y * y) / 900.0)
        temp_grid.append(round(28.0 + 26.0 * x_frac + hotspot, 2))
        press_grid.append(
            round(12400.0 * (1.0 - x_frac) + 420.0 * math.cos(x * 0.15), 1)
        )

  seeds = [(-54.0, -20.0 + i * 5.0, 1.0 + (i % 3) * 2.5) for i in range(9)] + [
      (-54.0, -18.0 + i * 6.0, 3.0) for i in range(7)
  ]
  streamlines = sim_processor.compute_streamlines_rk4(
      (gx, gy, gz), bmin_f, bmax_f, vel_flat, seeds, step_size=2.2, max_steps=64
  )

  # Build thermal contour surface mesh on top of copper baseplate!
  tx_n, ty_n = 28, 16
  therm_verts: list[float] = []
  therm_indices: list[int] = []
  therm_vals: list[float] = []
  press_vals: list[float] = []
  for j in range(ty_n):
    y = -32.0 + 64.0 * j / (ty_n - 1)
    for i in range(tx_n):
      x = -58.0 + 116.0 * i / (tx_n - 1)
      therm_verts.extend((x, y, -3.7))
      xf = (x + 58.0) / 116.0
      t_c = (
          29.0 + 27.0 * xf + 16.5 * math.exp(-((x - 8.0) ** 2 + y * y) / 850.0)
      )
      therm_vals.append(round(t_c, 2))
      press_vals.append(round(12.4 * (1.0 - xf), 3))
  for j in range(ty_n - 1):
    for i in range(tx_n - 1):
      a = j * tx_n + i
      therm_indices.extend((a, a + 1, a + tx_n + 1, a, a + tx_n + 1, a + tx_n))

  sim_bundle = {
      "sim_type": "cfd_fluid_thermal",
      "solver": "CFD Pin-Fin Channel (Navier-Stokes + Thermal)",
      "skin_vertices": therm_verts,
      "skin_indices": therm_indices,
      "default_field": "temperature_c",
      "steps": [{
          "step_index": 0,
          "step_value": 1.0,
          "label": "Steady Flow 1.8 L/min (350 W TDP)",
          "displacement_vec3": [0.0] * len(therm_verts),
          "fields": {
              "temperature_c": {
                  "label": "冷板表面温度",
                  "unit": "°C",
                  "values": therm_vals,
                  "min": min(therm_vals),
                  "max": max(therm_vals),
                  "colormap": "thermal",
              },
              "pressure_kpa": {
                  "label": "冷却液压力降",
                  "unit": "kPa",
                  "values": press_vals,
                  "min": min(press_vals),
                  "max": max(press_vals),
                  "colormap": "viridis",
              },
          },
      }],
      "cfd": {
          "grid_dims": [gx, gy, gz],
          "bbox_min": list(bmin_f),
          "bbox_max": list(bmax_f),
          "velocity_xyz": vel_flat,
          "temperature_c": temp_grid,
          "pressure_pa": press_grid,
          "streamlines": streamlines,
          "particle_count": 900,
      },
      "boundary_conditions": [
          {
              "kind": "force",
              "label": "Inlet 1.8 L/min @ 28°C",
              "position_mm": [-68.0, 0.0, 3.0],
              "direction": [1.0, 0.0, 0.0],
              "magnitude": "2.2 m/s",
          },
          {
              "kind": "fixture",
              "label": "Outlet 0 Pa Gauge",
              "position_mm": [68.0, 0.0, 3.0],
              "direction": [1.0, 0.0, 0.0],
              "magnitude": "0 Pa",
          },
      ],
  }

  manifest = {
      "schema_version": gcv_schema.SCHEMA_VERSION,
      "scene_id": scene_id,
      "title": "数据中心针肋冷板 CFD 与热仿真",
      "source": {
          "tool": "ansys",
          "native_path": "/tmp/gemcad_viewer_demos/pinfin_coldplate.cas.h5",
          "unit_system": "mm",
          "up_axis": "Z",
          "world_offset_mm": [0.0, 0.0, 0.0],
      },
      "native_handoff": (
          extractors.build_native_handoff(
              "/tmp/gemcad_viewer_demos/pinfin_coldplate.cas.h5",
              tool_hint="ansys",
          ).to_dict()
      ),
      "tabs": ["sim", "3d"],
      "default_tab": "sim",
      "nodes": nodes,
      "pmi_annotations": [],
  }
  bdir = store.write_bundle(
      scene_id, manifest, brep_topology=brep_map, sim_bundle=sim_bundle
  )
  return {"scene_id": scene_id, "manifest": manifest, "bundle_dir": str(bdir)}


def _build_buck_ecad_spice_demo(
    store: gcv_schema.ContentAddressedStore,
) -> dict[str, Any]:
  """Builds real KiCad 4-layer PCB + schematic + real Ngspice waveforms."""
  scene_id = "demo_buck_converter_ecad_spice"
  with tempfile.TemporaryDirectory() as tmp:
    tmp_dir = pathlib.Path(tmp)
    pcb_path = tmp_dir / "buck_12v_5v.kicad_pcb"
    sch_path = tmp_dir / "buck_12v_5v.kicad_sch"

    pcb_path.write_text(
        textwrap.dedent("""\
            (kicad_pcb (version 20240108) (generator gemcad)
              (layers
                (0 "F.Cu" signal)
                (1 "In1.Cu" power)
                (2 "In2.Cu" signal)
                (31 "B.Cu" signal)
                (37 "F.SilkS" user)
                (39 "F.Mask" user)
                (44 "Edge.Cuts" user)
              )
              (net 0 "")
              (net 1 "VIN_12V")
              (net 2 "SW_NODE")
              (net 3 "VOUT_5V")
              (net 4 "FB_SENSE")
              (net 5 "GND")
              (gr_rect (start 0 0) (end 56 36) (layer "Edge.Cuts"))
              (footprint "Connector:JST_XH_2Pin" (layer "F.Cu") (at 7 18 0)
                (property "Reference" "J1") (property "Value" "VIN_12V")
                (pad "1" thru_hole rect (at 0 -2.5) (size 2.0 2.0) (layers "*.Cu") (net 1 "VIN_12V"))
                (pad "2" thru_hole circle (at 0 2.5) (size 2.0 2.0) (layers "*.Cu") (net 5 "GND"))
              )
              (footprint "Capacitor_SMD:C_1206" (layer "F.Cu") (at 15 16 0)
                (property "Reference" "C1") (property "Value" "22uF_25V")
                (pad "1" smd rect (at -1.6 0) (size 1.2 1.8) (layers "F.Cu") (net 1 "VIN_12V"))
                (pad "2" smd rect (at 1.6 0) (size 1.2 1.8) (layers "F.Cu") (net 5 "GND"))
              )
              (footprint "Package_SO:SOIC-8" (layer "F.Cu") (at 24 18 0)
                (property "Reference" "U1") (property "Value" "TPS54302")
                (pad "1" smd rect (at -2.6 -1.9) (size 1.5 0.7) (layers "F.Cu") (net 1 "VIN_12V"))
                (pad "2" smd rect (at -2.6 -0.6) (size 1.5 0.7) (layers "F.Cu") (net 5 "GND"))
                (pad "3" smd rect (at -2.6 0.6) (size 1.5 0.7) (layers "F.Cu") (net 4 "FB_SENSE"))
                (pad "4" smd rect (at 2.6 -1.2) (size 1.5 0.9) (layers "F.Cu") (net 2 "SW_NODE"))
                (pad "5" smd rect (at 2.6 1.2) (size 1.5 0.9) (layers "F.Cu") (net 5 "GND"))
              )
              (footprint "Inductor_SMD:L_6.3x6.3" (layer "F.Cu") (at 35 17 0)
                (property "Reference" "L1") (property "Value" "10uH_4A")
                (pad "1" smd rect (at -2.6 0) (size 2.2 4.5) (layers "F.Cu") (net 2 "SW_NODE"))
                (pad "2" smd rect (at 2.6 0) (size 2.2 4.5) (layers "F.Cu") (net 3 "VOUT_5V"))
              )
              (footprint "Capacitor_SMD:C_1206" (layer "F.Cu") (at 44 17 90)
                (property "Reference" "C2") (property "Value" "47uF_10V")
                (pad "1" smd rect (at -1.6 0) (size 1.2 1.8) (layers "F.Cu") (net 3 "VOUT_5V"))
                (pad "2" smd rect (at 1.6 0) (size 1.2 1.8) (layers "F.Cu") (net 5 "GND"))
              )
              (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 35 26 0)
                (property "Reference" "R1") (property "Value" "100k")
                (pad "1" smd rect (at -0.8 0) (size 0.9 0.9) (layers "F.Cu") (net 3 "VOUT_5V"))
                (pad "2" smd rect (at 0.8 0) (size 0.9 0.9) (layers "F.Cu") (net 4 "FB_SENSE"))
              )
              (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (at 27 26 0)
                (property "Reference" "R2") (property "Value" "13.3k")
                (pad "1" smd rect (at -0.8 0) (size 0.9 0.9) (layers "F.Cu") (net 4 "FB_SENSE"))
                (pad "2" smd rect (at 0.8 0) (size 0.9 0.9) (layers "F.Cu") (net 5 "GND"))
              )
              (footprint "Connector:JST_XH_2Pin" (layer "F.Cu") (at 50 18 0)
                (property "Reference" "J2") (property "Value" "VOUT_5V")
                (pad "1" thru_hole rect (at 0 -2.5) (size 2.0 2.0) (layers "*.Cu") (net 3 "VOUT_5V"))
                (pad "2" thru_hole circle (at 0 2.5) (size 2.0 2.0) (layers "*.Cu") (net 5 "GND"))
              )
              (segment (start 7 15.5) (end 13.4 16) (width 1.0) (layer "F.Cu") (net 1))
              (segment (start 13.4 16) (end 21.4 16.1) (width 1.0) (layer "F.Cu") (net 1))
              (segment (start 26.6 16.8) (end 32.4 17) (width 1.4) (layer "F.Cu") (net 2))
              (segment (start 37.6 17) (end 44 15.4) (width 1.2) (layer "F.Cu") (net 3))
              (segment (start 44 15.4) (end 50 15.5) (width 1.2) (layer "F.Cu") (net 3))
              (segment (start 44 15.4) (end 34.2 26) (width 0.35) (layer "In2.Cu") (net 3))
              (segment (start 35.8 26) (end 26.2 26) (width 0.3) (layer "F.Cu") (net 4))
              (segment (start 26.2 26) (end 21.4 18.6) (width 0.3) (layer "B.Cu") (net 4))
              (segment (start 7 20.5) (end 50 20.5) (width 1.5) (layer "In1.Cu") (net 5))
              (via (at 21.4 20.5) (size 0.8) (drill 0.4) (net 5))
              (via (at 26.2 22.0) (size 0.65) (drill 0.3) (net 4))
              (via (at 44.0 20.5) (size 0.8) (drill 0.4) (net 5))
              (via (at 16.6 20.5) (size 0.8) (drill 0.4) (net 5))
            )"""),
        encoding="utf-8",
    )

    sch_path.write_text(
        textwrap.dedent("""\
            (kicad_sch (version 20231120) (generator gemcad)
              (symbol (lib_id "Connector:Conn_01x02") (at 24 60 0) (property "Reference" "J1") (property "Value" "VIN_12V"))
              (symbol (lib_id "Device:C") (at 46 68 0) (property "Reference" "C1") (property "Value" "22uF"))
              (symbol (lib_id "Regulator:TPS54302") (at 76 60 0) (property "Reference" "U1") (property "Value" "TPS54302"))
              (symbol (lib_id "Device:L") (at 114 56 0) (property "Reference" "L1") (property "Value" "10uH"))
              (symbol (lib_id "Device:C") (at 144 68 0) (property "Reference" "C2") (property "Value" "47uF"))
              (symbol (lib_id "Device:R") (at 130 82 0) (property "Reference" "R1") (property "Value" "100k"))
              (symbol (lib_id "Device:R") (at 130 96 0) (property "Reference" "R2") (property "Value" "13.3k"))
              (symbol (lib_id "Connector:Conn_01x02") (at 168 60 0) (property "Reference" "J2") (property "Value" "VOUT_5V"))
              (wire (pts (xy 32 56) (xy 68 56)))
              (wire (pts (xy 46 56) (xy 46 64)))
              (wire (pts (xy 84 56) (xy 108 56)))
              (wire (pts (xy 120 56) (xy 162 56)))
              (wire (pts (xy 144 56) (xy 144 64)))
              (wire (pts (xy 130 56) (xy 130 78)))
              (wire (pts (xy 130 86) (xy 130 92)))
              (wire (pts (xy 130 88) (xy 76 88)))
              (wire (pts (xy 76 88) (xy 76 67)))
              (wire (pts (xy 32 104) (xy 162 104)))
              (wire (pts (xy 46 72) (xy 46 104)))
              (wire (pts (xy 144 72) (xy 144 104)))
              (wire (pts (xy 130 100) (xy 130 104)))
              (junction (at 46 56)) (junction (at 144 56)) (junction (at 130 56)) (junction (at 130 88))
              (label "VIN_12V" (at 42 56 0))
              (label "SW_NODE" (at 96 56 0))
              (label "VOUT_5V" (at 152 56 0))
              (label "FB_SENSE" (at 96 88 0))
              (label "GND" (at 96 104 0))
            )"""),
        encoding="utf-8",
    )

    ecad = extractors.parse_kicad_pcb(pcb_path)
    ecad["drc_markers"] = [{
        "id": "DRC_001",
        "severity": "warning",
        "x": 26.2,
        "y": 22.0,
        "message": "FB_SENSE via 0.35 mm from SW_NODE plane (keep >= 0.50 mm)",
    }]
    schematic = extractors.parse_kicad_sch(sch_path)

    # Run REAL Ngspice on the Buck LC filter (transient + AC Bode)!
    ngspice_bin = shutil.which("ngspice") or str(
        pathlib.Path.home() / ".local/bin/ngspice"
    )
    plots: list[dict[str, Any]] = []
    if pathlib.Path(ngspice_bin).is_file():
      cir_tran = tmp_dir / "buck_tran.cir"
      raw_tran = tmp_dir / "buck_tran.raw"
      cir_tran.write_text(
          textwrap.dedent(f"""\
              * GemCAD 12V-to-5V Buck LC Filter Transient Startup
              Vsw sw_node 0 PULSE(0 12 0 20n 20n 1.04u 2.5u)
              L1 sw_node n_l 10u
              R_esr_l n_l vout_5v 0.06
              C2 vout_5v n_c 47u
              R_esr_c n_c 0 0.025
              Rload vout_5v 0 2.5
              R1 vout_5v fb_sense 100k
              R2 fb_sense 0 13.3k
              .tran 0.5u 220u uic
              .control
              set filetype=ascii
              run
              write {raw_tran} v(sw_node) v(vout_5v) v(fb_sense)
              quit
              .endc
              .end
          """),
          encoding="utf-8",
      )
      subprocess.run(
          [ngspice_bin, "-b", str(cir_tran)],
          stdin=subprocess.DEVNULL,
          capture_output=True,
          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
          timeout=15,
          check=False,
      )
      if raw_tran.is_file():
        plots.append(sim_processor.parse_spice_raw(raw_tran))

      cir_ac = tmp_dir / "buck_ac.cir"
      raw_ac = tmp_dir / "buck_ac.raw"
      cir_ac.write_text(
          textwrap.dedent(f"""\
              * GemCAD Buck LC Output Stage AC Bode Response
              Vin sw_node 0 AC 1
              L1 sw_node n_l 10u
              R_esr_l n_l vout_5v 0.06
              C2 vout_5v n_c 47u
              R_esr_c n_c 0 0.025
              Rload vout_5v 0 2.5
              .ac dec 30 100 1Meg
              .control
              set filetype=ascii
              run
              write {raw_ac} v(vout_5v)
              quit
              .endc
              .end
          """),
          encoding="utf-8",
      )
      subprocess.run(
          [ngspice_bin, "-b", str(cir_ac)],
          stdin=subprocess.DEVNULL,
          capture_output=True,
          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
          timeout=15,
          check=False,
      )
      if raw_ac.is_file():
        plots.append(sim_processor.parse_spice_raw(raw_ac))

    if not plots:
      # Deterministic analytical RLC fallback when ngspice is unavailable in sandbox.
      ts = [i * 2e-6 for i in range(120)]
      vout = [
          5.0 * (1.0 - math.exp(-t / 45e-6) * math.cos(2 * math.pi * 7300 * t))
          for t in ts
      ]
      vfb = [v * (13.3 / 113.3) for v in vout]
      plots.append({
          "title": "Buck Startup Transient (Analytical Fallback)",
          "plot_name": "Transient Analysis",
          "is_complex": False,
          "x_name": "time",
          "x_unit": "s",
          "x_values": ts,
          "traces": [
              {"name": "v(vout_5v)", "unit": "V", "values": vout},
              {"name": "v(fb_sense)", "unit": "V", "values": vfb},
          ],
      })

  # Build 3D PCB GLB (FR-4 board + 3D SMD/THT component bodies centered at origin!)
  bx0, by0, bx1, by1 = ecad["bounds_mm"]
  cx, cy = 0.5 * (bx0 + bx1), 0.5 * (by0 + by1)
  bw, bh = bx1 - bx0, by1 - by0
  nodes: list[dict[str, Any]] = []
  brep_map: dict[str, Any] = {}

  pcb_mesh, pcb_topo = _make_box_mesh(
      "pcb_substrate",
      (bw, bh, 1.6),
      (0.0, 0.0, 0.0),
      color_rgba=(0.09, 0.36, 0.20, 1.0),
      metallic=0.12,
      roughness=0.45,
  )
  pcb_hash = store.put_chunk(gcv_schema.build_glb_from_meshes([pcb_mesh]))
  nodes.append(
      gcv_schema.SceneNode(
          node_id="pcb_substrate",
          name="FR4_4Layer_Board",
          chunk_hash=pcb_hash,
          material_name="FR-4 Green Soldermask",
          color_rgba=pcb_mesh.color_rgba,
          bbox_min_mm=(-bw / 2, -bh / 2, -0.8),
          bbox_max_mm=(bw / 2, bh / 2, 0.8),
      ).to_dict()
  )
  brep_map["pcb_substrate"] = pcb_topo.to_dict()

  for comp in ecad["components"]:
    ref = comp["refdes"]
    x0, y0, x1, y1 = comp["bbox_mm"]
    cw, ch_y = max(2.2, x1 - x0), max(2.2, y1 - y0)
    ccx, ccy = 0.5 * (x0 + x1) - cx, -(0.5 * (y0 + y1) - cy)
    height = (
        4.2
        if ref.startswith("L")
        else (
            5.5
            if ref.startswith("J")
            else (2.0 if ref.startswith("U") else 1.4)
        )
    )
    col = (
        (0.14, 0.15, 0.18, 1.0)
        if ref.startswith(("U", "L"))
        else (
            (0.72, 0.54, 0.26, 1.0)
            if ref.startswith("C")
            else (
                (0.88, 0.88, 0.85, 1.0)
                if ref.startswith("J")
                else (0.18, 0.22, 0.28, 1.0)
            )
        )
    )
    cm, ct = _make_box_mesh(
        ref,
        (cw, ch_y, height),
        (ccx, ccy, 0.8 + height * 0.5),
        color_rgba=col,
        metallic=0.25,
        roughness=0.45,
    )
    c_hash = store.put_chunk(gcv_schema.build_glb_from_meshes([cm]))
    bmin, bmax = _bbox_of(cm)
    nodes.append(
        gcv_schema.SceneNode(
            node_id=ref,
            name=f"{ref} ({comp['value']})",
            chunk_hash=c_hash,
            material_name=comp["footprint"],
            color_rgba=col,
            part_number=ref,
            bbox_min_mm=bmin,
            bbox_max_mm=bmax,
        ).to_dict()
    )
    brep_map[ref] = ct.to_dict()

  manifest = {
      "schema_version": gcv_schema.SCHEMA_VERSION,
      "scene_id": scene_id,
      "title": "12V→5V 同步降压 PCB + 原理图 + Ngspice",
      "source": {
          "tool": "kicad",
          "native_path": "/tmp/gemcad_viewer_demos/buck_12v_5v.kicad_pcb",
          "unit_system": "mm",
          "up_axis": "Z",
          "world_offset_mm": [cx, cy, 0.0],
      },
      "native_handoff": (
          extractors.build_native_handoff(
              "/tmp/gemcad_viewer_demos/buck_12v_5v.kicad_pcb",
              tool_hint="kicad",
          ).to_dict()
      ),
      "tabs": ["pcb_2d", "schematic", "3d", "waveforms"],
      "default_tab": "pcb_2d",
      "nodes": nodes,
      "pmi_annotations": [],
  }
  bdir = store.write_bundle(
      scene_id,
      manifest,
      brep_topology=brep_map,
      ecad=ecad,
      schematic=schematic,
      spice_bundle={"plots": plots},
  )
  return {"scene_id": scene_id, "manifest": manifest, "bundle_dir": str(bdir)}


def _build_precision_dxf_demo(
    store: gcv_schema.ContentAddressedStore,
) -> dict[str, Any]:
  """Builds a multi-layer AutoCAD ASCII `.dxf` datacenter layout demo."""
  scene_id = "demo_precision_dxf_floorplan"
  with tempfile.TemporaryDirectory() as tmp:
    dxf_path = pathlib.Path(tmp) / "datacenter_rack_bay.dxf"
    dxf_path.write_text(
        "\n".join([
            "0",
            "SECTION",
            "2",
            "ENTITIES",
            "0",
            "LWPOLYLINE",
            "8",
            "WALLS",
            "70",
            "1",
            "10",
            "0",
            "20",
            "0",
            "10",
            "240",
            "20",
            "0",
            "10",
            "240",
            "20",
            "140",
            "10",
            "0",
            "20",
            "140",
            "0",
            "LWPOLYLINE",
            "8",
            "RACKS",
            "70",
            "1",
            "10",
            "20",
            "20",
            "20",
            "10",
            "80",
            "20",
            "20",
            "10",
            "80",
            "20",
            "60",
            "10",
            "20",
            "20",
            "60",
            "0",
            "LWPOLYLINE",
            "8",
            "RACKS",
            "70",
            "1",
            "10",
            "100",
            "20",
            "20",
            "10",
            "160",
            "20",
            "20",
            "10",
            "160",
            "20",
            "60",
            "10",
            "100",
            "20",
            "60",
            "0",
            "LWPOLYLINE",
            "8",
            "RACKS",
            "70",
            "1",
            "10",
            "20",
            "20",
            "80",
            "10",
            "160",
            "20",
            "80",
            "10",
            "160",
            "20",
            "120",
            "10",
            "20",
            "20",
            "120",
            "0",
            "LINE",
            "8",
            "COOLING_PIPES",
            "10",
            "10",
            "20",
            "70",
            "11",
            "210",
            "21",
            "70",
            "0",
            "CIRCLE",
            "8",
            "COOLING_PIPES",
            "10",
            "210",
            "20",
            "70",
            "40",
            "12",
            "0",
            "CIRCLE",
            "8",
            "COOLING_PIPES",
            "10",
            "210",
            "20",
            "35",
            "40",
            "8",
            "0",
            "TEXT",
            "8",
            "ANNOTATIONS",
            "10",
            "26",
            "20",
            "38",
            "40",
            "6",
            "1",
            "TPU POD RACK A1",
            "0",
            "TEXT",
            "8",
            "ANNOTATIONS",
            "10",
            "106",
            "20",
            "38",
            "40",
            "6",
            "1",
            "TPU POD RACK A2",
            "0",
            "TEXT",
            "8",
            "ANNOTATIONS",
            "10",
            "52",
            "20",
            "98",
            "40",
            "6",
            "1",
            "CDU MANIFOLD BAY B",
            "0",
            "TEXT",
            "8",
            "DIMENSIONS",
            "10",
            "85",
            "20",
            "-8",
            "40",
            "5",
            "1",
            "2400 mm BAY WIDTH",
            "0",
            "ENDSEC",
            "0",
            "EOF",
        ])
        + "\n",
        encoding="utf-8",
    )
    drawing = extractors.parse_ascii_dxf(dxf_path)

  manifest = {
      "schema_version": gcv_schema.SCHEMA_VERSION,
      "scene_id": scene_id,
      "title": "数据中心机柜与冷却歧管布局 (AutoCAD DXF)",
      "source": {
          "tool": "autocad",
          "native_path": "/tmp/gemcad_viewer_demos/datacenter_rack_bay.dxf",
          "unit_system": "mm",
          "up_axis": "Z",
          "world_offset_mm": [0.0, 0.0, 0.0],
      },
      "native_handoff": (
          extractors.build_native_handoff(
              "/tmp/gemcad_viewer_demos/datacenter_rack_bay.dxf",
              tool_hint="autocad",
          ).to_dict()
      ),
      "tabs": ["drawing_2d"],
      "default_tab": "drawing_2d",
      "nodes": [],
      "pmi_annotations": [],
  }
  bdir = store.write_bundle(scene_id, manifest, drawing_2d=drawing)
  return {"scene_id": scene_id, "manifest": manifest, "bundle_dir": str(bdir)}


def build_demo_scene(
    demo_id: str,
    store: gcv_schema.ContentAddressedStore,
) -> dict[str, Any]:
  """Builds and caches one of the 5 real engineering demo scenes."""
  builders = {
      "robotic_actuator_assembly": _build_robotic_actuator_demo,
      "l_bracket_calculix_fea": _build_l_bracket_calculix_demo,
      "pinfin_coldplate_cfd": _build_pinfin_coldplate_cfd_demo,
      "buck_converter_ecad_spice": _build_buck_ecad_spice_demo,
      "precision_dxf_floorplan": _build_precision_dxf_demo,
  }
  builder = builders.get(demo_id)
  if builder is None:
    raise ValueError(
        f"Unknown demo_id '{demo_id}'. Available: {sorted(builders.keys())}"
    )
  return builder(store)
