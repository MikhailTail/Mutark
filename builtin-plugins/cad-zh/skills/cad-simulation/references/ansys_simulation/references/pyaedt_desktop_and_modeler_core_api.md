# Ansys PyAEDT Desktop, Modeler, Materials, and Mesh Core API

Curated quick reference for high-frequency **PyAEDT** session lifecycle
(`Desktop`, `Design`, `VariableManager`), 3D/2D CAD geometry (`Modeler3D`,
`Object3d`, `PolylineSegment`), materials (`Materials`, `Material`,
`Stackup3D`), and mesh operations (`Mesh`). For the complete `20,600+`-entry
Ansys API catalog across all 7 layers and 14 solvers, run `python3
scripts/query_ansys_api.py --search "<pattern>" [--layer pyaedt] [--solver
common]`.

## 1. Desktop, Design Lifecycle, and Variables (`Desktop`, `Design`, `VariableManager`)

<!-- mdformat off(compact single-line API rows) -->
| Calling Language / Class | Method Signature | Purpose |
| :--- | :--- | :--- |
| Python (`ansys.aedt.core.desktop`) | `class Desktop(version: str / None = None, non_graphical: bool / None = False, new_desktop: bool / None = True, close_on_exit: bool / None = None, student_version: bool / None = False, machine: str / None = None, port: int / None = 0, aedt_process_id: int / None = None)` | Provides the Ansys Electronics Desktop (AEDT) interface. |
| Python (`ansys.aedt.core.desktop.Desktop`) | `Desktop.release_desktop(close_projects: bool \| None = True, close_on_exit: bool \| None = True) -> bool` | Release AEDT. |
| Python (`ansys.aedt.core.desktop.Desktop`) | `Desktop.close_desktop() -> bool` | Close all projects and shut down AEDT. |
| Python (`ansys.aedt.core.desktop.Desktop`) | `property Desktop.project_list` | Get a list of projects. |
| Python (`ansys.aedt.core.desktop.Desktop`) | `Desktop.active_project(name: str \| None = None) -> object \| None` | Get the active project. |
| Python (`ansys.aedt.core.desktop.Desktop`) | `Desktop.active_design(project_object: object \| None = None, name: str \| None = None, design_type: str \| None = None) -> object \| None` | Get the active design. |
| Python (`ansys.aedt.core.desktop.Desktop`) | `Desktop.load_project(project_file: str, design_name: str \| None = None) -> bool \| object` | Open an AEDT project based on a project and optional design. |
| Python (`ansys.aedt.core.desktop.Desktop`) | `Desktop.save_project(project_name: str \| None = None, project_path: str \| Path \| None = None) -> bool` | Save the project. |
| Python (`ansys.aedt.core.desktop.Desktop`) | `Desktop.project_path(project_name: str \| None = None) -> str \| None` | Get the path to the project. |
| Python (`ansys.aedt.core.desktop.Desktop`) | `Desktop.design_list(project: str \| None = None) -> list[str]` | Get a list of the designs. |
| Python (`ansys.aedt.core.desktop.Desktop`) | `Desktop.design_type(project_name: str \| None = None, design_name: str \| None = None) -> str` | Get the type of design. |
| Python (`ansys.aedt.core.desktop.Desktop`) | `Desktop.clear_messages() -> bool` | Clear all AEDT messages. |
| Python (`ansys.aedt.core.desktop.Desktop`) | `Desktop.enable_autosave() -> None` | Enable the autosave option. |
| Python (`ansys.aedt.core.desktop.Desktop`) | `Desktop.disable_autosave() -> None` | Disable the autosave option. |
| Python (`ansys.aedt.core.desktop.Desktop`) | `Desktop.analyze_all(project: str \| None = None, design: str \| None = None) -> bool` | Analyze all setups in a project. |
| Python (`ansys.aedt.core.desktop.Desktop`) | `Desktop.stop_simulations(clean_stop: bool = True) -> str` | Check if there are simulation running and stops them. |
| Python (`ansys.aedt.core.desktop.Desktop`) | `property Desktop.are_there_simulations_running` | Check if there are simulation running. |
| Python (`ansys.aedt.core.desktop.Desktop`) | `property Desktop.aedt_process_id: int` | Retrieve AEDT process id. |
| Python (`ansys.aedt.core.desktop.Desktop`) | `property Desktop.port` | Port number. |
| Python (`ansys.aedt.core.desktop.Desktop`) | `property Desktop.aedt_version_id: str \| None` | Retrieve AEDT version id. |
| Python (`ansys.aedt.core.desktop.Desktop`) | `property Desktop.odesktop` | AEDT instance containing all projects and designs. |
| Python (`ansys.aedt.core.application.design.Design`) | `Design.insert_design(name: str = None, solution_type: str = None) -> str` | Add a design of a specified type. |
| Python (`ansys.aedt.core.application.design.Design`) | `Design.set_active_design(name: str) -> bool` | Change the active design to another design. |
| Python (`ansys.aedt.core.application.design.Design`) | `Design.duplicate_design(name: str, save_after_duplicate: bool = True) -> bool` | Copy a design to a new name. |
| Python (`ansys.aedt.core.application.design.Design`) | `Design.delete_design(name: str = None, fallback_design: str = None) -> bool` | Delete a design from the current project. |
| Python (`ansys.aedt.core.application.design.Design`) | `Design.rename_design(name: str, save: bool = True) -> bool` | Rename the active design. |
| Python (`ansys.aedt.core.application.design.Design`) | `Design.save_project(file_name: str / Path = None, overwrite: bool = True, refresh_ids: bool = False) -> bool` | Save the project and add a message. |
| Python (`ansys.aedt.core.application.design.Design`) | `Design.close_project(name: str = None, save: bool = True) -> bool` | Close an AEDT project. |
| Python (`ansys.aedt.core.application.design.Design`) | `Design.archive_project(project_path: str / Path = None, include_external_files: bool = True, include_results_file: bool = True, additional_files: list = None, notes: str = '') -> bool` | Archive the AEDT project and add a message. |
| Python (`ansys.aedt.core.application.design.Design`) | `Design.load_project(file_name: str, design: str / None = None, close_active: bool = False, set_active: bool = False) -> bool` | Open an AEDT project based on a project and optional design. |
| Python (`ansys.aedt.core.application.design.Design`) | `Design.validate_simple(log_file: str / Path = None) -> int` | Validate a design. |
| Python (`ansys.aedt.core.application.design.Design`) | `Design.evaluate_expression(expression: str) -> float / str / None` | Evaluate a valid string expression and return the numerical value in SI units. |
| Python (`ansys.aedt.core.application.design.Design`) | `Design.get_evaluated_value(name: str, units: str = None) -> float` | Retrieve the evaluated value of a design property or project variable in SI units if no unit is provided. |
| Python (`ansys.aedt.core.application.design.Design`) | `Design.create_dataset(name: str, x: list, y: list, z: list = None, v: list = None, is_project_dataset: bool = True, x_unit: str = '', y_unit: str = '', z_unit: str = '', v_unit: str = '', sort: bool = True) -> DataSet / bool` | Create a dataset. |
| Python (`ansys.aedt.core.application.design.Design`) | `Design.create_dataset1d_design(name: str, x: list, y: list, x_unit: str = '', y_unit: str = '', sort: bool = True) -> DataSet` | Create a design dataset. |
| Python (`ansys.aedt.core.application.design.Design`) | `Design.import_dataset1d(input_file: str / Path, name: str = None, is_project_dataset: bool = True, sort: bool = True) -> DataSet` | Import a 1D dataset. |
| Python (`ansys.aedt.core.application.design.Design`) | `Design.export_variables_to_csv(output_file: str / Path, export_project_variables: bool = True, export_design_properties: bool = True) -> bool` | Export design properties, project variables, or both to a CSV file. |
| Python (`ansys.aedt.core.application.design.Design`) | `Design.export_profile(setup: str, variation: str = '', output_file: str = None) -> str` | Export a solution profile to a PROF file. |
| Python (`ansys.aedt.core.application.design.Design`) | `Design.get_oo_object(aedt_object: object, object_name: str) -> object` | Return the Object Oriented AEDT Object. |
| Python (`ansys.aedt.core.application.design.Design`) | `Design.get_oo_properties(aedt_object: object, object_name: str) -> list[str]` | Return the Object-Oriented AEDT Object Properties. |
| Python (`ansys.aedt.core.application.design.Design`) | `Design.get_oo_property_value(aedt_object: object, object_name: str, prop_name: str) -> str / float / bool` | Return the Object-Oriented AEDT Object Properties. |
| Python (`ansys.aedt.core.application.design.Design`) | `Design.set_oo_property_value(aedt_object: object, object_name: str, prop_name: str, value: str) -> bool` | Change the property value of the object-oriented AEDT object. |
| Python (`ansys.aedt.core.application.design.Design`) | `Design.change_material_override(material_override: bool = True) -> bool` | Enable or disable the material override in the project. |
| Python (`ansys.aedt.core.application.design.Design`) | `Design.change_automatically_use_causal_materials(lossy_dielectric: bool = True) -> bool` | Enable or disable the automatic use of causal materials for lossy dielectrics. |
| Python (`ansys.aedt.core.application.design.Design`) | `Design.clean_proj_folder(directory: str / Path = None, name: str = None) -> bool` | Delete a project folder. |
| Python (`ansys.aedt.core.application.design.Design`) | `property Design.odesign` | Design. |
| Python (`ansys.aedt.core.application.design.Design`) | `property Design.oproject` | Project property. |
| Python (`ansys.aedt.core.application.design.Design`) | `property Design.boundaries` | Design boundaries and excitations. |
| Python (`ansys.aedt.core.application.design.Design`) | `property Design.ports` | Design excitations. |
| Python (`ansys.aedt.core.application.variables`) | `class VariableManager(app)` | Manages design properties and project variables. |
| Python (`ansys.aedt.core.application.variables.VariableManager`) | `VariableManager.set_variable(name: str, expression: str = None, read_only: bool = False, hidden: bool = False, description: str = None, sweep: bool = True, overwrite: bool = True, is_post_processing: bool = False, circuit_parameter: bool = True) -> bool` | Set the value of a design property or project variable. |
| Python (`ansys.aedt.core.application.variables.VariableManager`) | `VariableManager.delete_variable(name: str) -> bool` | Delete a variable. |
| Python (`ansys.aedt.core.application.variables.VariableManager`) | `VariableManager.delete_unused_variables() -> bool` | Delete unused design and project variables. |
| Python (`ansys.aedt.core.application.variables.VariableManager`) | `VariableManager.get_expression(name: str) -> str` | Retrieve the variable value of a project or design variable as a string. |
| Python (`ansys.aedt.core.application.variables.VariableManager`) | `VariableManager.decompose(variable: str) -> tuple[float, str]` | Decompose a variable string to a floating with its unit. |
| Python (`ansys.aedt.core.application.variables.VariableManager`) | `property VariableManager.variables` | Variables. |
| Python (`ansys.aedt.core.application.variables.VariableManager`) | `property VariableManager.design_variables` | Design variables. |
| Python (`ansys.aedt.core.application.variables.VariableManager`) | `property VariableManager.project_variables` | Project variables. |
| Python (`ansys.aedt.core.application.variables.VariableManager`) | `property VariableManager.independent_variable_names` | List of independent variables. |
| Python (`ansys.aedt.core.application.variables.VariableManager`) | `property VariableManager.dependent_variable_names` | List of dependent variables. |
<!-- mdformat on -->

## 2. 3D CAD Modeler and Object Primitives (`Modeler3D`, `Object3d`, `PolylineSegment`)

<!-- mdformat off(compact single-line API rows) -->
| Calling Language / Class | Method Signature | Purpose |
| :--- | :--- | :--- |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.create_box(origin: list, sizes: list, name: str = None, material: str = None, **kwargs) -> 'Object3d'` | Create a box. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.create_cylinder(orientation: str / int / Plane, origin: list, radius: float / str, height: float / str, num_sides: int = 0, name: str = None, material: str = None, **kwargs) -> 'Object3d'` | Create a cylinder. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.create_sphere(origin: list, radius: float / int / str, name: str = None, material: str = None, **kwargs) -> 'Object3d'` | Create a sphere. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.create_rectangle(orientation: 'str / int / Plane', origin: list / object, sizes: list, name: str = None, material: str = None, is_covered: bool = True, **kwargs) -> 'Object3d'` | Create a rectangle. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.create_circle(orientation: 'str / int / Plane', origin: list, radius: float / int / str, num_sides: int = 0, is_covered: bool = True, name: str = None, material: str = None, non_model: bool = False, **kwargs) -> 'Object3d'` | Create a circle. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.create_polyline(points: list, segment_type: PolylineSegment / list = None, cover_surface: bool = False, close_surface: bool = False, name: str / None = None, material: str / None = None, xsection_type: str = None, xsection_orient: str = None, xsection_width: int = 1, xsection_topwidth: int = 1, xsection_height: int = 1, xsection_num_seg: int = 0, xsection_bend_type: str = None, non_model: bool = False) -> Polyline` | Draw a polyline object in the 3D modeler. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.create_bondwire(start: list, end: list, h1: float = 0.2, h2: int = 0, alpha: int = 80, beta: int = 5, bond_type: int = 0, diameter: float = 0.025, facets: int = 6, name: str = None, material: str = None, orientation: str = 'Z', **kwargs) -> 'Object3d'` | Create a bondwire. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.create_coaxial(origin: list, axis: int, inner_radius: float = 1, outer_radius: float = 2, diel_radius: float = 1.8, length: float = 10, mat_inner: str = 'copper', mat_outer: str = 'copper', mat_diel: str = 'teflon_based') -> tuple['Object3d', 'Object3d', 'Object3d']` | Create a coaxial. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.create_waveguide(origin: list, wg_direction_axis: int, wgmodel: str = 'WG0', wg_length: float = 100, wg_thickness: float = None, wg_material: str = 'aluminum', parametrize_w: bool = False, parametrize_h: bool = False, create_sheets_on_openings: bool = False, name: str = None) -> tuple['Object3d', 'Object3d']` | Create a standard waveguide and optionally parametrize W and H. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.create_spiral(internal_radius: int = 10, spacing: int = 1, faces: int = 8, turns: int = 10, width: int = 2, thickness: int = 1, elevation: int = 0, material: str = 'copper', name: str = None, **kwargs) -> 'Polyline / bool'` | Create a spiral inductor from a polyline. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.create_air_region(x_pos: int = 0, y_pos: int = 0, z_pos: int = 0, x_neg: int = 0, y_neg: int = 0, z_neg: int = 0, is_percentage: bool = True) -> Object3d` | Create an air region. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.create_airbox(offset: int = 0, offset_type: str = 'Absolute', name: str = 'AirBox_Auto') -> int` | Create an airbox that is as big as the bounding extension of the project. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.create_region(pad_value: float / str / list[float / str / int] = 300, pad_type: str = 'Percentage Offset', name: str = 'Region', **kwarg) -> Object3d` | Create an air region. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.create_subregion(padding_values: float / str / list, padding_types: str / list, assignment: list[str], name: str / None = None) -> Object3d` | Create a subregion. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.create_coordinate_system(origin: list / None = None, reference_cs: str = 'Global', name: str / None = None, mode: str = 'axis', view: str = 'iso', x_pointing: list / None = None, y_pointing: list / None = None, psi: int = 0, theta: int = 0, phi: int = 0, u: list / None = None) -> 'CoordinateSystem'` | Create a coordinate system. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.create_face_coordinate_system(face: 'int / FacePrimitive', origin: 'int / FacePrimitive / EdgePrimitive / VertexPrimitive', axis_position: 'int / FacePrimitive / EdgePrimitive / VertexPrimitive', axis: str = 'X', name: str / None = None, offset: list / None = None, rotation: int = 0, always_move_to_end: bool = True) -> 'FaceCoordinateSystem'` | Create a face coordinate system. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.create_object_from_face(assignment: list / int / FacePrimitive, non_model: bool = False) -> Object3d / list` | Create an object from one or multiple face. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.create_object_from_edge(assignment: list / int / FacePrimitive, non_model: bool = False) -> Object3d / list` | Create an object from one or multiple edges. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.create_sheet_to_ground(assignment: str, ground_name: str = None, orientation: int = 0, sheet_dim: int = 1) -> int` | Create a sheet between an object and a ground plane. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.create_3dcomponent(input_file: str, name: str = None, variables_to_include: list = None, assignment: list = None, boundaries: list = None, excitations: list = None, coordinate_systems: list = None, reference_coordinate_system: str = 'Global', is_encrypted: bool = False, allow_edit: bool = False, security_message: str = '', password: str = None, edit_password: str = None, password_type: str = 'UserSuppliedPassword', hide_contents: bool = False, replace_names: bool = False, component_outline: str = 'BoundingBox', export_auxiliary: bool = False, monitor_objects: list = None, datasets: list = None, native_components: list = None, create_folder: bool = True) -> bool` | Create a 3D component file. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.unite(assignment: list, purge: bool = False, keep_originals: bool = False) -> str / bool` | Unite objects from a list. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.subtract(blank_list: str / int / list / Object3d, tool_list: str / int / list / Object3d, keep_originals: bool = True) -> bool` | Subtract objects. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.intersect(assignment: list, keep_originals: bool = False) -> str / None` | Intersect objects from a list. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.split(assignment: str / int / list / Object3d, plane: str = None, sides: str = 'Both', tool: str / int / FacePrimitive / EdgePrimitive / VertexPrimitive = None, split_crossing_objs: bool = False, delete_invalid_objs: bool = True) -> list[str] / bool` | Split a list of objects. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.thicken_sheet(assignment: str / int / list / Object3d, thickness: float / str, both_sides: bool = False) -> Object3d` | Thicken the sheet of the selection. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.sweep_along_vector(assignment: str / int / list / Object3d, sweep_vector: list, draft_angle: int = 0, draft_type: str = 'Round') -> Object3d / list[Object3d]` | Sweep the selection along a vector. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.sweep_along_path(assignment: str / int / list / Object3d, sweep_object: str / int, draft_angle: int = 0, draft_type: str = 'Round', is_check_face_intersection: bool = False, twist_angle: int = 0) -> bool` | Sweep the selection along a path. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.sweep_around_axis(assignment: str / int / list / Object3d, axis: 'Axis', sweep_angle: int = 360, draft_angle: int = 0, number_of_segments: int = 0) -> bool` | Sweep the selection around the axis. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.cover_lines(assignment: str / int) -> bool` | Cover closed lines and transform them to a sheet. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.connect(assignment: list) -> list[Object3d] / bool` | Connect objects from a list. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.move(assignment: list / str, vector: list) -> bool` | Move objects from a list. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.rotate(assignment: str / int / list / Object3d, axis, angle: float = 90.0, units: str = 'deg') -> bool` | Rotate the selection. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.mirror(assignment: str / int / list / Object3d, origin: list, vector: list, duplicate: bool = False, is_3d_comp: bool = False, duplicate_assignment: bool = True) -> list` | Mirror a selection. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.scale(assignment: list, x: float = 2.0, y: float = 2.0, z: float = 2.0) -> bool` | Scale a list of objects. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.duplicate_along_line(assignment: str / int / list / Object3d, vector: list, clones: int = 2, attach: bool = False, is_3d_comp: bool = False, duplicate_assignment: bool = True) -> tuple` | Duplicate a selection along a line. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.duplicate_around_axis(assignment: 'str / int / list / Object3d', axis: 'str / Axis', angle: int = 90, clones: int = 2, create_new_objects: bool = True, is_3d_comp: bool = False, duplicate_assignment: bool = True) -> tuple` | Duplicate a selection around an axis. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.section(assignment: str / int / list / Object3d, plane: str, create_new: bool = True, section_cross_object: bool = False) -> bool` | Section the selection. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.imprint(blank_list: str / int / list / Object3d, tool_list: str / int / list / Object3d, keep_originals: bool = True) -> bool` | Imprint an object list on another object list. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.clone(assignment: list) -> tuple[bool, list]` | Clone objects from a list of object IDs. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.delete(assignment: list = None) -> bool` | Delete objects or groups. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.purge_history(assignment: list, non_model: bool = False) -> bool` | Purge history objects from object names. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.import_3d_cad(input_file: str / Path, healing: bool = False, refresh_all_ids: bool = True, import_materials: bool = False, create_lightweight_part: bool = False, group_by_assembly: bool = False, create_group: bool = True, separate_disjoints_lumped_object: bool = False, import_free_surfaces: bool = False, point_coincidence_tolerance: float = 1e-06, reduce_stl: bool = False, reduce_percentage: int = 0, reduce_error: int = 0, merge_planar_faces: bool = True, merge_angle: float = 0.02, input_file_unit: str = 'Auto') -> bool` | Import a CAD model. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.export_3d_model(file_name: str = '', file_path: str = '', file_format: str = '.step', assignment_to_export: list / None = None, assignment_to_remove: list / None = None, major_version: int = -1, minor_version: int = -1) -> bool` | Export the 3D model. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.insert_3d_component(input_file: str / Path, geometry_parameters: dict = None, material_parameters: str = '', design_parameters: str = '', coordinate_system: str = 'Global', name: str = None, password = None, auxiliary_parameters: bool = False) -> UserDefinedComponent / bool` | Insert a new 3D component. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.fit_all() -> None` | Fit all. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.does_object_exists(assignment: int / str / Object3d) -> bool` | Check to see if an object exists. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.get_object_from_name(assignment: str) -> Object3d / None` | Return the object from an object name. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.get_object_faces(assignment: int / str) -> list` | Retrieve the face IDs of a given object ID or object name. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.get_object_edges(assignment: int / str) -> list` | Retrieve the edge IDs of a given object ID or object name. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.get_faceid_from_position(position: list, assignment: str = None, units: str = None) -> int` | Retrieve a face ID from a position. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.get_face_area(assignment: int) -> float` | Retrieve the area of a given face ID. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.get_face_center(assignment: int) -> list` | Retrieve the center position for a given planar face ID. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.get_edge_midpoint(assignment: int / str) -> list` | Retrieve the midpoint coordinates of a given edge ID or edge name. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.get_bodynames_from_position(position: list, units: str = None, include_non_model: bool = True) -> list` | Retrieve the names of the objects that are in contact with a given point. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `Modeler3D.get_model_bounding_box() -> list` | Retrieve the model bounding box. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `property Modeler3D.model_units` | Model units as a string. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `property Modeler3D.object_names` | List of the names of all objects. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `property Modeler3D.solid_names` | List of the names of all solid objects. |
| Python (`ansys.aedt.core.modeler.modeler_3d.Modeler3D`) | `property Modeler3D.sheet_names` | List of the names of all sheet objects. |
| Python (`ansys.aedt.core.modeler.cad.object_3d`) | `class PolylineSegment(segment_type, num_seg: int = 0, num_points: int = 0, arc_angle: int = 0, arc_center = None, arc_plane = None)` | Creates and manipulates a segment of a polyline. |
| Python (`ansys.aedt.core.modeler.cad.object_3d.Object3d`) | `Object3d.clone() -> Object3d` | Clone the object and return the new 3D object. |
| Python (`ansys.aedt.core.modeler.cad.object_3d.Object3d`) | `Object3d.delete() -> None` | Delete the object. |
| Python (`ansys.aedt.core.modeler.cad.object_3d.Object3d`) | `Object3d.unite(assignment: list[str] / list[Object3d]) -> Object3d` | Unite a list of objects with this object. |
| Python (`ansys.aedt.core.modeler.cad.object_3d.Object3d`) | `Object3d.subtract(tool_list: str / Object3d / list[str / Object3d], keep_originals: bool = True) -> Object3d / bool` | Subtract one or more parts from the object. |
| Python (`ansys.aedt.core.modeler.cad.object_3d.Object3d`) | `Object3d.intersect(assignment: list[str] / list[Object3d], keep_originals: bool = False) -> Object3d` | Intersect the active object with a given list. |
| Python (`ansys.aedt.core.modeler.cad.object_3d.Object3d`) | `Object3d.split(plane: str, sides: str = 'Both') -> list[str]` | Split the active object. |
| Python (`ansys.aedt.core.modeler.cad.object_3d.Object3d`) | `Object3d.move(vector: list[float] / object) -> Object3d / bool` | Move objects from a list. |
| Python (`ansys.aedt.core.modeler.cad.object_3d.Object3d`) | `Object3d.rotate(axis: int, angle: float = 90.0, units: str = 'deg') -> Object3d / bool` | Rotate the selection. |
| Python (`ansys.aedt.core.modeler.cad.object_3d.Object3d`) | `Object3d.mirror(origin: list[float] / object, vector: list[float] / object, duplicate: bool = False) -> Object3d / bool` | Mirror a selection. |
| Python (`ansys.aedt.core.modeler.cad.object_3d.Object3d`) | `Object3d.sweep_along_vector(sweep_vector: list[float] / object, draft_angle: int = 0, draft_type: str = 'Round') -> Object3d / bool` | Sweep the selection along a vector. |
| Python (`ansys.aedt.core.modeler.cad.object_3d.Object3d`) | `Object3d.fillet(vertices: list = None, edges: list = None, radius: float = 0.1, setback: float = 0.0) -> bool` | Add a fillet to the selected edges in 3D/vertices in 2D. |
| Python (`ansys.aedt.core.modeler.cad.object_3d.Object3d`) | `Object3d.chamfer(vertices: list = None, edges: list = None, left_distance: int = 1, right_distance: int = None, angle: int = 45, chamfer_type: int = 0) -> bool` | Add a chamfer to the selected edges in 3D/vertices in 2D. |
| Python (`ansys.aedt.core.modeler.cad.object_3d.Object3d`) | `property Object3d.faces` | Information for each face in the given part. |
| Python (`ansys.aedt.core.modeler.cad.object_3d.Object3d`) | `property Object3d.edges` | Information for each edge in the given part. |
| Python (`ansys.aedt.core.modeler.cad.object_3d.Object3d`) | `property Object3d.vertices` | Information for each vertex in the given part. |
| Python (`ansys.aedt.core.modeler.cad.object_3d.Object3d`) | `property Object3d.volume` | Object volume. |
| Python (`ansys.aedt.core.modeler.cad.object_3d.Object3d`) | `property Object3d.bounding_box` | Bounding box of a part. |
| Python (`ansys.aedt.core.modeler.cad.object_3d.Object3d`) | `property Object3d.material_name` | Material name of the object. |
| Python (`ansys.aedt.core.modeler.cad.object_3d.Object3d`) | `property Object3d.solve_inside` | Part solve inside flag. |
| Python (`ansys.aedt.core.modeler.cad.object_3d.Object3d`) | `property Object3d.top_face_z` | Top face in the Z direction of the object. |
| Python (`ansys.aedt.core.modeler.cad.object_3d.Object3d`) | `property Object3d.bottom_face_z` | Bottom face in the Z direction of the object. |
<!-- mdformat on -->

## 3. Materials, Stackup3D, and Mesh Operations (`Materials`, `Material`, `Stackup3D`, `Mesh`)

<!-- mdformat off(compact single-line API rows) -->
| Calling Language / Class | Method Signature | Purpose |
| :--- | :--- | :--- |
| Python (`ansys.aedt.core.modules.material_lib`) | `class Materials(app)` | Contains the AEDT materials database and all methods for creating and editing materials. |
| Python (`ansys.aedt.core.modules.material_lib.Materials`) | `Materials.add_material(name: str, properties: dict = None) -> Material \| bool` | Add a material with default values. |
| Python (`ansys.aedt.core.modules.material_lib.Materials`) | `Materials.add_surface_material(name: str, emissivity: float = None) -> SurfaceMaterial \| bool` | Add a surface material. |
| Python (`ansys.aedt.core.modules.material_lib.Materials`) | `Materials.exists_material(material: str) -> Material \| bool` | Check if a material exists in AEDT or PyAEDT Definitions. |
| Python (`ansys.aedt.core.modules.material_lib.Materials`) | `Materials.duplicate_material(material: str, name: str = None, properties: list[str] = None) -> Material \| bool` | Duplicate a material. |
| Python (`ansys.aedt.core.modules.material_lib.Materials`) | `Materials.remove_material(material: str, library: str = 'Project') -> bool` | Remove a material. |
| Python (`ansys.aedt.core.modules.material_lib.Materials`) | `Materials.import_materials_from_file(input_file: str \| None = None) -> list[Material] \| bool` | Import and create materials from a JSON or AMAT file. |
| Python (`ansys.aedt.core.modules.material_lib.Materials`) | `Materials.export_materials_to_file(output_file: str) -> bool` | Export all materials to a JSON or TOML file. |
| Python (`ansys.aedt.core.modules.material_lib.Materials`) | `property Materials.material_keys` | Material dictionary available in current project. |
| Python (`ansys.aedt.core.modules.material_lib.Materials`) | `property Materials.conductors` | Conductors in the material database. |
| Python (`ansys.aedt.core.modules.material_lib.Materials`) | `property Materials.dielectrics` | Dielectrics in the material database. |
| Python (`ansys.aedt.core.modules.material.Material`) | `Material.set_djordjevic_sarkar_model(dk: int = 4, df: float = 0.02, frequency: float = 1000000000.0, sigma_dc: float = 1e-12, freq_hi: float = 159154940000.0) -> bool` | Set Djordjevic-Sarkar model. |
| Python (`ansys.aedt.core.modules.material.Material`) | `Material.set_coreloss_at_frequency(points_at_frequency: dict, kdc: int = 0, cut_depth: str = '1mm', thickness: str = '0.5mm', conductivity: int = 0, coefficient_setup: str = 'w_per_cubic_meter', core_loss_model_type: str = 'Electrical Steel') -> bool` | Set electrical steel or power ferrite core loss model at one single frequency or at multiple frequencies. |
| Python (`ansys.aedt.core.modules.material.Material`) | `Material.set_power_ferrite_coreloss(cm: int = 0, x: int = 0, y: int = 0, kdc: int = 0, cut_depth: float = 0.0001) -> bool` | Set Power Ferrite Type Core Loss. |
| Python (`ansys.aedt.core.modules.material.Material`) | `Material.is_conductor(threshold: float = 100000) -> bool` | Check if the material is a conductor. |
| Python (`ansys.aedt.core.modules.material.Material`) | `Material.is_dielectric(threshold: float = 100000) -> bool` | Check if the material is dielectric. |
| Python (`ansys.aedt.core.modules.material.Material`) | `Material.update() -> bool` | Update the material in AEDT. |
| Python (`ansys.aedt.core.modules.material.Material`) | `property Material.permittivity` | Permittivity. |
| Python (`ansys.aedt.core.modules.material.Material`) | `property Material.permeability` | Permeability. |
| Python (`ansys.aedt.core.modules.material.Material`) | `property Material.conductivity` | Conductivity. |
| Python (`ansys.aedt.core.modules.material.Material`) | `property Material.dielectric_loss_tangent` | Dielectric loss tangent. |
| Python (`ansys.aedt.core.modules.material.Material`) | `property Material.magnetic_loss_tangent` | Magnetic loss tangent. |
| Python (`ansys.aedt.core.modules.material.Material`) | `property Material.thermal_conductivity` | Thermal conductivity. |
| Python (`ansys.aedt.core.modules.material.Material`) | `property Material.mass_density` | Mass density. |
| Python (`ansys.aedt.core.modules.material.Material`) | `property Material.specific_heat` | Specific heat. |
| Python (`ansys.aedt.core.modeler.advanced_cad.stackup_3d`) | `class Stackup3D(application, frequency = None)` | Main Stackup3D Class. |
| Python (`ansys.aedt.core.modeler.advanced_cad.stackup_3d.Stackup3D`) | `Stackup3D.add_layer(name: str, layer_type: str = 'S', material_name: str = 'copper', thickness: float = 0.035, fill_material: str \| None = 'FR4_epoxy', frequency = None) -> Layer3D` | Add a new layer to the stackup. |
| Python (`ansys.aedt.core.modeler.advanced_cad.stackup_3d.Stackup3D`) | `Stackup3D.add_signal_layer(name: str, material: str = 'copper', thickness: float = 0.035, fill_material: str = 'FR4_epoxy', frequency: float = None) -> Layer3D` | Add a new ground layer to the stackup. |
| Python (`ansys.aedt.core.modeler.advanced_cad.stackup_3d.Stackup3D`) | `Stackup3D.add_dielectric_layer(name: str, material: str = 'FR4_epoxy', thickness: float = 0.035, frequency: float = None) -> Layer3D` | Add a new dielectric layer to the stackup. |
| Python (`ansys.aedt.core.modeler.advanced_cad.stackup_3d.Stackup3D`) | `Stackup3D.add_ground_layer(name: str, material: str \| None = 'copper', thickness: float = 0.035, fill_material: str = 'air', frequency: float = None) -> Layer3D` | Add a new ground layer to the stackup. |
| Python (`ansys.aedt.core.modeler.advanced_cad.stackup_3d.Stackup3D`) | `Stackup3D.add_padstack(name: str, material: str \| None = 'copper') -> Padstack` | Add a new padstack definition. |
| Python (`ansys.aedt.core.modules.mesh.Mesh`) | `Mesh.assign_length_mesh(assignment: list / str, inside_selection: bool = True, maximum_length: int = 1, maximum_elements: int = 1000, name: str = None) -> MeshOperation` | Assign a length for the model resolution. |
| Python (`ansys.aedt.core.modules.mesh.Mesh`) | `Mesh.assign_skin_depth(assignment: list / str, skin_depth: str = '0.2mm', maximum_elements: int = None, triangulation_max_length: str = '0.1mm', layers_number: str = '2', name: str / None = None) -> MeshOperation` | Assign a skin depth for the mesh refinement. |
| Python (`ansys.aedt.core.modules.mesh.Mesh`) | `Mesh.assign_surface_mesh(assignment: list, level: int, name: str = None) -> MeshOperation` | Assign a surface mesh level to one or more objects. |
| Python (`ansys.aedt.core.modules.mesh.Mesh`) | `Mesh.assign_surface_mesh_manual(assignment: list, surface_deviation: float / str = None, normal_dev: float / str = None, aspect_ratio: int = None, name: str = None) -> MeshOperation` | Assign a surface mesh to a list of faces. |
| Python (`ansys.aedt.core.modules.mesh.Mesh`) | `Mesh.assign_model_resolution(assignment: list, defeature_length: float = None, name: str = None) -> MeshOperation` | Assign the model resolution. |
| Python (`ansys.aedt.core.modules.mesh.Mesh`) | `Mesh.assign_curvilinear_elements(assignment: list, enable: bool = True, name: str = None) -> MeshOperation` | Assign curvilinear elements. |
| Python (`ansys.aedt.core.modules.mesh.Mesh`) | `Mesh.assign_curvature_extraction(assignment: list, disabled_for_faceted: bool = True, name: str = None) -> MeshOperation` | Assign curvature extraction. |
| Python (`ansys.aedt.core.modules.mesh.Mesh`) | `Mesh.assign_initial_mesh_from_slider(level: int = 5, method: str = 'Auto', dynamic_surface: bool = True, flex_mesh: bool = False, curvilinear: bool = False, fallback: bool = True, phi: bool = True, auto_model_resolution: bool = True, model_resolution_length: str = '0.0001mm') -> bool` | Assign a surface mesh level to an object. |
| Python (`ansys.aedt.core.modules.mesh.Mesh`) | `Mesh.assign_initial_mesh(method: str = 'Auto', surface_deviation: float / str = None, normal_deviation: float / str = None, aspect_ratio: float / str = None, flex_mesh: bool = False, curvilinear: bool = False, fallback: bool = True, phi: bool = True, auto_model_resolution: bool = True, model_resolution_length: str = '0.0001mm') -> bool` | Assign a surface mesh level to an object. |
| Python (`ansys.aedt.core.modules.mesh.Mesh`) | `Mesh.delete_mesh_operations(mesh_type: str = None) -> bool` | Remove mesh operations from a design. |
| Python (`ansys.aedt.core.modules.mesh.Mesh`) | `Mesh.generate_mesh(name: str) -> bool` | Generate the mesh for a design. |
| Python (`ansys.aedt.core.modules.mesh.Mesh`) | `property Mesh.meshoperations` | Return the available mesh operations. |
<!-- mdformat on -->
