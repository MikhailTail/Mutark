#!/usr/bin/env python3
"""CST Studio Suite 3D Geometry Builder Library (02_geometry).

Provides reusable Python wrappers that emit persistent VBA history blocks via
`prj.model3d.add_to_history(caption, vba_code)` for all CST 3D geometry,
component, WCS, Pick, boolean, curve, extrusion, transform, align, and SAT
operations.
"""

from typing import Any, Sequence


class CstGeometryBuilder:
  """High-level wrapper around `prj.model3d` for persistent 3D modeling."""

  def __init__(self, prj: Any) -> None:
    self.prj = prj
    self.m3d = prj.model3d

  def add_history(self, caption: str, vba_lines: str | Sequence[str]) -> None:
    code = vba_lines if isinstance(vba_lines, str) else "\n".join(vba_lines)
    self.m3d.add_to_history(caption, code)

  def set_parameter(self, name: str, expr: str | float | int) -> None:
    """Stores a global parametric variable (`StoreParameter`)."""
    self.m3d.StoreParameter(str(name), str(expr))

  # --- Components ---
  def new_component(self, name: str) -> None:
    self.add_history(f"new component: {name}", f'Component.New "{name}"')

  def delete_component(self, name: str) -> None:
    self.add_history(f"delete component: {name}", f'Component.Delete "{name}"')

  def rename_component(self, old_name: str, new_name: str) -> None:
    self.add_history(
        f"rename component: {old_name} to {new_name}",
        f'Component.Rename "{old_name}", "{new_name}"',
    )

  # --- Working Coordinate System (WCS) & Topology Picks ---
  def activate_wcs(self, mode: str = "local") -> None:
    """Activates 'local' or 'global' WCS (`WCS.ActivateWCS`)."""
    self.add_history(f"activate wcs: {mode}", f'WCS.ActivateWCS "{mode}"')

  def set_wcs(
      self,
      origin: tuple[str, str, str],
      normal: tuple[str, str, str] = ("0", "0", "1"),
      u_vector: tuple[str, str, str] = ("1", "0", "0"),
  ) -> None:
    self.add_history(
        "set wcs properties",
        [
            "With WCS",
            f'     .SetNormal "{normal[0]}", "{normal[1]}", "{normal[2]}"',
            f'     .SetOrigin "{origin[0]}", "{origin[1]}", "{origin[2]}"',
            (
                f'     .SetUVector "{u_vector[0]}", "{u_vector[1]}",'
                f' "{u_vector[2]}"'
            ),
            "End With",
        ],
    )

  def move_wcs(self, dx: str, dy: str, dz: str, mode: str = "local") -> None:
    self.add_history(
        "move wcs", f'WCS.MoveWCS "{mode}", "{dx}", "{dy}", "{dz}"'
    )

  def align_wcs_with_face(self, shape_path: str, face_id: int | str) -> None:
    self.add_history(
        f"align wcs with face {face_id} of {shape_path}",
        [
            f'Pick.PickFaceFromId "{shape_path}", "{face_id}"',
            'WCS.AlignWCSWithSelected "Face"',
        ],
    )

  def align_wcs_with_point(
      self, shape_path: str, point_id: int | str, midpoint: bool = False
  ) -> None:
    pick_cmd = (
        f'Pick.PickMidpointFromId "{shape_path}", "{point_id}"'
        if midpoint
        else f'Pick.PickEndpointFromId "{shape_path}", "{point_id}"'
    )
    self.add_history(
        f"align wcs with point {point_id} of {shape_path}",
        [pick_cmd, 'WCS.AlignWCSWithSelected "Point"'],
    )

  def pick_to_database(
      self,
      slot: int | str,
      shape_path: str,
      entity_id: int | str,
      kind: str = "endpoint",
  ) -> None:
    """Stores a picked point into database slot N (`xp(N)`, `yp(N)`, `zp(N)`)."""
    if kind == "midpoint":
      pick_line = f'Pick.PickMidpointFromId "{shape_path}", "{entity_id}"'
    elif kind == "face_point":
      pick_line = (
          f'Pick.PickPointFromIdOn "{shape_path}", "Face", "{entity_id}"'
      )
    else:
      pick_line = f'Pick.PickEndpointFromId "{shape_path}", "{entity_id}"'
    self.add_history(
        f"pick {kind} to database {slot}",
        [f'Pick.NextPickToDatabase "{slot}"', pick_line],
    )

  def clear_all_picks(self) -> None:
    self.add_history("clear picks", "Pick.ClearAllPicks")

  # --- 3D Primitives, Curves, Extrusions & SAT ---
  def create_brick(
      self,
      name: str,
      component: str,
      material: str,
      xrange: tuple[str, str],
      yrange: tuple[str, str],
      zrange: tuple[str, str],
  ) -> None:
    self.add_history(
        f"define brick: {component}:{name}",
        [
            "With Brick",
            "     .Reset",
            f'     .Name "{name}"',
            f'     .Component "{component}"',
            f'     .Material "{material}"',
            f'     .Xrange "{xrange[0]}", "{xrange[1]}"',
            f'     .Yrange "{yrange[0]}", "{yrange[1]}"',
            f'     .Zrange "{zrange[0]}", "{zrange[1]}"',
            "     .Create",
            "End With",
        ],
    )

  def create_extrude_pointlist(
      self,
      name: str,
      component: str,
      material: str,
      zrange: tuple[str, str],
      points: Sequence[tuple[str, str]],
  ) -> None:
    """Creates an extruded solid from a 2D polygon point list (`With Extrude`)."""
    lines = [
        "With Extrude",
        "     .Reset",
        f'     .Name "{name}"',
        f'     .Component "{component}"',
        f'     .Material "{material}"',
        '     .Mode "pointlist"',
        f'     .Zrange "{zrange[0]}", "{zrange[1]}"',
    ]
    for i, (px, py) in enumerate(points):
      verb = ".Point" if i == 0 else ".LineTo"
      lines.append(f'     {verb} "{px}", "{py}"')
    lines.extend(["     .Create", "End With"])
    self.add_history(f"define extrude: {component}:{name}", lines)

  def create_extrude_picked_face(
      self,
      name: str,
      component: str,
      material: str,
      shape_path: str,
      face_id: int | str,
      height: str,
      delete_base: bool = False,
  ) -> None:
    self.add_history(
        f"define extrude from pick: {component}:{name}",
        [
            f'Pick.PickFaceFromId "{shape_path}", "{face_id}"',
            "With Extrude",
            "     .Reset",
            f'     .Name "{name}"',
            f'     .Component "{component}"',
            f'     .Material "{material}"',
            '     .Mode "Picks"',
            f'     .Height "{height}"',
            '     .Twist "0.0"',
            '     .Taper "0.0"',
            '     .UsePickedFace "True"',
            f'     .DeleteBaseFaceSolid "{str(delete_base)}"',
            '     .ClearPickedFace "True"',
            "     .Create",
            "End With",
        ],
    )

  def create_polygon_and_cover(
      self,
      curve_group: str,
      curve_name: str,
      points: Sequence[tuple[str, str]],
      cover_name: str | None = None,
      component: str = "Component1",
      material: str = "PEC",
  ) -> None:
    """Creates a closed 2D polygon curve and optionally covers it into a sheet (`CoverCurve`)."""
    lines = [
        "With Polygon",
        "     .Reset",
        f'     .Name "{curve_name}"',
        f'     .Curve "{curve_group}"',
    ]
    for i, (px, py) in enumerate(points):
      verb = ".Point" if i == 0 else ".LineTo"
      lines.append(f'     {verb} "{px}", "{py}"')
    lines.extend(["     .Create", "End With"])
    if cover_name:
      lines.extend([
          "With CoverCurve",
          "     .Reset",
          f'     .Name "{cover_name}"',
          f'     .Component "{component}"',
          f'     .Material "{material}"',
          f'     .Curve "{curve_group}:{curve_name}"',
          '     .DeleteCurve "True"',
          "     .Create",
          "End With",
      ])
    self.add_history(f"define polygon curve: {curve_group}:{curve_name}", lines)

  def create_rectangle_curve(
      self,
      curve_group: str,
      rect_name: str,
      xrange: tuple[str, str],
      yrange: tuple[str, str],
  ) -> None:
    self.add_history(
        f"define rectangle curve: {curve_group}:{rect_name}",
        [
            "With Rectangle",
            "     .Reset",
            f'     .Name "{rect_name}"',
            f'     .Curve "{curve_group}"',
            f'     .Xrange "{xrange[0]}", "{xrange[1]}"',
            f'     .Yrange "{yrange[0]}", "{yrange[1]}"',
            "     .Create",
            "End With",
        ],
    )

  def import_sat_or_cby(
      self,
      file_name: str,
      scale_factor: str = "0.001",
      import_to_active_wcs: bool = True,
  ) -> None:
    self.add_history(
        f"import SAT/CBY: {file_name}",
        [
            "With SAT",
            "     .Reset",
            f'     .FileName "{file_name}"',
            f'     .SubProjectScaleFactor "{scale_factor}"',
            (
                "     .ImportToActiveCoordinateSystem"
                f' "{str(import_to_active_wcs)}"'
            ),
            '     .ScaleToUnit "True"',
            '     .Curves "False"',
            "     .Read",
            "End With",
        ],
    )

  # --- Booleans, Slicing, Splitting, Transforms & Alignment ---
  def boolean_add(self, target_shape: str, tool_shape: str) -> None:
    self.add_history(
        f"boolean add shapes: {target_shape}, {tool_shape}",
        f'Solid.Add "{target_shape}", "{tool_shape}"',
    )

  def boolean_subtract(self, target_shape: str, tool_shape: str) -> None:
    self.add_history(
        f"boolean subtract shapes: {target_shape}, {tool_shape}",
        f'Solid.Subtract "{target_shape}", "{tool_shape}"',
    )

  def slice_shape(self, shape_path: str, component: str) -> None:
    self.add_history(
        f"slice shape: {shape_path}",
        f'Solid.SliceShape "{shape_path}", "{component}"',
    )

  def slice_component(self, component: str) -> None:
    self.add_history(
        f"slice component: {component}",
        f'Solid.SliceComponent "{component}"',
    )

  def split_shape(self, shape_path: str, component: str) -> None:
    self.add_history(
        f"split shape: {shape_path}",
        f'Solid.SplitShape "{shape_path}", "{component}"',
    )

  def change_material(self, shape_path: str, material: str) -> None:
    self.add_history(
        f"change material: {shape_path} to {material}",
        f'Solid.ChangeMaterial "{shape_path}", "{material}"',
    )

  def change_component(self, shape_path: str, new_component: str) -> None:
    self.add_history(
        f"change component: {shape_path} to {new_component}",
        f'Solid.ChangeComponent "{shape_path}", "{new_component}"',
    )

  def delete_solid(self, shape_path: str) -> None:
    self.add_history(
        f"delete shape: {shape_path}", f'Solid.Delete "{shape_path}"'
    )

  def translate_shape(
      self,
      shape_path: str,
      vector: tuple[str, str, str],
      copy: bool = False,
      repetitions: int = 1,
  ) -> None:
    self.add_history(
        f"transform translate: {shape_path}",
        [
            "With Transform",
            "     .Reset",
            f'     .Name "{shape_path}"',
            f'     .Vector "{vector[0]}", "{vector[1]}", "{vector[2]}"',
            '     .UsePickedPoints "False"',
            '     .InvertPickedPoints "False"',
            f'     .MultipleObjects "{str(copy)}"',
            '     .GroupObjects "False"',
            f'     .Repetitions "{repetitions}"',
            '     .MultipleSelection "False"',
            '     .Transform "Shape", "Translate"',
            "End With",
        ],
    )
