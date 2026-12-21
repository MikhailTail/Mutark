# Ansys PyEDB Database, Stackup, Materials, and Modeler Core API

Curated quick reference for **PyEDB** (`pyedb.Edb` gRPC and `ansys.edb.core`)
covering database lifecycle, ROI cutout, declarative `Configuration`, layout
validation, stackup/materials, and 2D layout primitives/geometry (`Modeler`,
`Layout`, `PolygonData`, `PointData`). For padstacks, components, nets,
ports/excitations, and SIwave/HFSS setups see
[pyedb_ports_components_and_setups_core_api.md](pyedb_ports_components_and_setups_core_api.md);
for `.NET` `Ansys.Ansoft.Edb` traps see
[pyedb_and_dotnet_edb_api.md](pyedb_and_dotnet_edb_api.md); and for the full
`6,200+`-entry PyEDB catalog run
`python3 scripts/query_ansys_api.py --search "<pattern>" --layer pyedb`.

## 1. Edb Session, Cutout, Configuration, and Validation (`Edb`, `Configuration`, `LayoutValidation`, `Database`, `Cell`, `Value`)

<!-- mdformat off(compact single-line API rows) -->
| Calling Language / Class | Method Signature | Purpose |
| :--- | :--- | :--- |
| Python (`pyedb.grpc.edb`) | `class Edb(edbpath: str / PathLib = None, cellname: str = None, isreadonly: bool = False, version: str = None, isaedtowned: bool = False, oproject = None, use_ppe: bool = False, control_file: str = None, map_file: str = None, technology_file: str = None, layer_filter: str = None, restart_rpc_server = False, remove_existing_aedt: bool = False, port: int = 0, ip_address: str = 'localhost')` | Main class for interacting with Ansys Electronics Desktop Database (EDB). |
| Python (`pyedb.grpc.edb.Edb`) | `Edb.save()` | Save any changes into a file. |
| Python (`pyedb.grpc.edb.Edb`) | `Edb.save_edb() -> bool` | Save current EDB database. |
| Python (`pyedb.grpc.edb.Edb`) | `Edb.save_edb_as(fname) -> bool` | Save EDB database to new location. |
| Python (`pyedb.grpc.edb.Edb`) | `Edb.close(terminate_rpc_session = None)` | Close the database. |
| Python (`pyedb.grpc.edb.Edb`) | `Edb.close_edb() -> bool` | Close EDB and clean up resources. |
| Python (`pyedb.grpc.edb.Edb`) | `Edb.cutout(signal_nets = None, reference_nets = None, extent_type = 'ConvexHull', expansion_size = 0.002, use_round_corner = False, output_aedb_path = None, open_cutout_at_end = True, use_pyaedt_cutout = True, number_of_threads = 1, use_pyaedt_extent_computing = True, extent_defeature = 0, remove_single_pin_components = False, custom_extent = None, custom_extent_units = 'mm', include_partial_instances = False, keep_voids = True, check_terminals = False, include_pingroups = False, expansion_factor = 0, maximum_iterations = 10, preserve_components_with_model = False, simple_pad_check = True, keep_lines_as_path = False, include_voids_in_extents = False, compute_extent_only: bool = False) -> list` | Create a cutout using an approach entirely based on PyAEDT. |
| Python (`pyedb.grpc.edb.Edb`) | `Edb.add_design_variable(variable_name, variable_value, description: str = '') -> bool` | Add design variable. |
| Python (`pyedb.grpc.edb.Edb`) | `Edb.add_project_variable(variable_name, variable_value, description = None) -> bool` | Add project variable. |
| Python (`pyedb.grpc.edb.Edb`) | `Edb.change_design_variable_value(variable_name, variable_value)` | Update variable value. |
| Python (`pyedb.grpc.edb.Edb`) | `Edb.get_variable(variable_name) -> Value / bool` | Get variable value. |
| Python (`pyedb.grpc.edb.Edb`) | `Edb.create_hfss_setup(name = None, start_frequency = '0GHz', stop_frequency = '20GHz', step_frequency = '10MHz') -> HfssSimulationSetup` | Create an HFSS simulation setup from a template. |
| Python (`pyedb.grpc.edb.Edb`) | `Edb.create_siwave_syz_setup(name = None, **kwargs) -> SiwaveSimulationSetup` | Create SIwave SYZ analysis setup. |
| Python (`pyedb.grpc.edb.Edb`) | `Edb.create_siwave_dc_setup(name = None, **kwargs) -> SIWaveDCIRSimulationSetup` | Create SIwave DC analysis setup. |
| Python (`pyedb.grpc.edb.Edb`) | `Edb.solve_siwave() -> str` | Solve with SIwave. |
| Python (`pyedb.grpc.edb.Edb`) | `Edb.export_hfss(path_to_output, net_list = None, num_cores = None, aedt_file_name = None, hidden = False) -> str` | Export to HFSS project. |
| Python (`pyedb.grpc.edb.Edb`) | `Edb.export_q3d(path_to_output, net_list = None, num_cores = None, aedt_file_name = None, hidden = False) -> str` | Export to Q3D project. |
| Python (`pyedb.grpc.edb.Edb`) | `Edb.export_to_ipc2581(edbpath = '', anstranslator_full_path = '', ipc_path = None) -> str` | Export design to IPC2581 format. |
| Python (`pyedb.grpc.edb.Edb`) | `Edb.export_siwave_dc_results(siwave_project, solution_name, output_folder = None, html_report = True, vias = True, voltage_probes = True, current_sources = True, voltage_sources = True, power_tree = True, loop_res = True) -> list[str]` | Export SIwave DC results. |
| Python (`pyedb.grpc.edb.Edb`) | `Edb.import_layout_file(input_file, working_dir = '', anstranslator_full_path = '', use_ppe = False, control_file = None, map_file = None, tech_file = None, layer_filter = None) -> bool` | Import a board file and generate an edb.def file in the working directory. |
| Python (`pyedb.grpc.edb.Edb`) | `Edb.import_gds_file(input_gds, anstranslator_full_path = '', use_ppe = False, control_file = None, tech_file = None, map_file = None, layer_filter = None) -> bool` | Import GDS file. |
| Python (`pyedb.grpc.edb.Edb`) | `Edb.get_bounding_box() -> tuple[tuple[float, float], tuple[float, float]]` | Get layout bounding box. |
| Python (`pyedb.grpc.edb.Edb`) | `Edb.get_statistics(compute_area = False) -> 'LayoutStatistics'` | Get layout statistics. |
| Python (`pyedb.grpc.edb.Edb`) | `property Edb.stackup` | Stackup management interface. |
| Python (`pyedb.grpc.edb.Edb`) | `property Edb.modeler` | Geometry modeling interface. |
| Python (`pyedb.grpc.edb.Edb`) | `property Edb.padstacks` | Padstack management interface. |
| Python (`pyedb.grpc.edb.Edb`) | `property Edb.components` | Component management interface. |
| Python (`pyedb.grpc.edb.Edb`) | `property Edb.nets` | Net management interface. |
| Python (`pyedb.grpc.edb.Edb`) | `property Edb.source_excitation` | Source excitation management. |
| Python (`pyedb.grpc.edb.Edb`) | `property Edb.siwave` | SIwave simulation interface. |
| Python (`pyedb.grpc.edb.Edb`) | `property Edb.hfss` | HFSS simulation interface. |
| Python (`pyedb.grpc.edb.Edb`) | `property Edb.configuration` | Project configuration manager. |
| Python (`pyedb.grpc.edb.Edb`) | `property Edb.layout_validation` | Layout validation utilities. |
| Python (`pyedb.grpc.edb.Edb`) | `property Edb.materials` | Material database interface. |
| Python (`pyedb.grpc.edb.Edb`) | `property Edb.active_layout` | Active layout access. |
| Python (`pyedb.grpc.edb.Edb`) | `property Edb.active_cell` | Active cell in the database. |
| Python (`pyedb.configuration.configuration.Configuration`) | `Configuration.load(config_file, append = True, apply_file = False, output_file = None, open_at_the_end = True)` | Import configuration settings from a configure file. |
| Python (`pyedb.configuration.configuration.Configuration`) | `Configuration.run(config = None, **kwargs)` | Apply configuration settings to the current design. |
| Python (`pyedb.configuration.configuration.Configuration`) | `Configuration.export(file_path, stackup = True, package_definitions = False, setups = True, sources = True, ports = True, nets = True, pin_groups = True, operations = True, components = True, boundaries = True, s_parameters = True, padstacks = True, general = True, variables = True, terminals = False, spice_models = True)` | Export the configuration data from layout to a file. |
| Python (`pyedb.configuration.configuration.Configuration`) | `Configuration.apply_stackup()` | Apply stackup layer definitions to the current design. |
| Python (`pyedb.configuration.configuration.Configuration`) | `Configuration.apply_materials()` | Apply material settings to the current design |
| Python (`pyedb.configuration.configuration.Configuration`) | `Configuration.apply_padstacks()` | Apply padstack definitions and instance overrides to the current design. |
| Python (`pyedb.configuration.configuration.Configuration`) | `Configuration.apply_terminals()` | Create terminal excitations (padstack, pin-group, point, edge, bundle) in the design. |
| Python (`pyedb.configuration.configuration.Configuration`) | `Configuration.apply_setups()` | Apply simulation setups (HFSS, SIwave AC/DC) to the current design. |
| Python (`pyedb.configuration.configuration.Configuration`) | `Configuration.apply_operations()` | Apply operations to the current design. |
| Python (`pyedb.grpc.database.layout_validation.LayoutValidation`) | `LayoutValidation.dc_shorts(net_list: str \| List[str] \| None = None, fix: bool = False) -> List[List[str]]` | Find DC shorts on layout. |
| Python (`pyedb.grpc.database.layout_validation.LayoutValidation`) | `LayoutValidation.disjoint_nets(net_list: str \| List[str] \| None = None, keep_only_main_net: bool = False, clean_disjoints_less_than: float = 0.0, order_by_area: bool = False, keep_disjoint_pins: bool = False) -> List[str]` | Find and fix disjoint nets from a given netlist. |
| Python (`pyedb.grpc.database.layout_validation.LayoutValidation`) | `LayoutValidation.fix_self_intersections(net_list: str \| List[str] \| None = None) -> bool` | Find and fix self intersections from a given netlist. |
| Python (`pyedb.grpc.database.layout_validation.LayoutValidation`) | `LayoutValidation.illegal_net_names(fix: bool = False) -> None` | Find and fix illegal net names. |
| Python (`pyedb.grpc.database.layout_validation.LayoutValidation`) | `LayoutValidation.illegal_rlc_values(fix: bool = False) -> List[str]` | Find and fix RLC illegal values. |
| Python (`pyedb.grpc.database.layout_validation.LayoutValidation`) | `LayoutValidation.delete_empty_pin_groups() -> None` | Find and delete pin groups that have no pins. |
| Python (`pyedb.grpc.database.layout_validation.LayoutValidation`) | `LayoutValidation.run_siwave_validation_check(validation_mode: str = 'SYZ', num_cpus: int = 8, fix_self_intersections: bool = True, fix_disjoint_nets: bool = True, check_for_shorted_nets: bool = True, fix_overlapping_vias: bool = True, check_for_bondwire_errors: bool = True, fix_misalignments: bool = True, fix_floating_planes: bool = True, check_for_unreferenced_traces: bool = True, ignore_non_functional_pads: bool = True, correct_all_fixable_issues: bool = True, strict_disjoint_net_check: bool = True, save: bool = True, delete_temp_folder: bool = True, keep_log_files: bool = True) -> bool` | Run Siwave geometry validation/healing workflow through siwave_ng and siwavevalchk . |
| Python (`ansys.edb.core.database.Database`) | `classmethod Database.open(db_path, read_only)` | Open a database in a given location. |
| Python (`ansys.edb.core.database.Database`) | `classmethod Database.create(db_path)` | Create a database in a given location. |
| Python (`ansys.edb.core.database.Database`) | `Database.save()` | Save any changes to the database. |
| Python (`ansys.edb.core.database.Database`) | `Database.close()` | Close the database. |
| Python (`ansys.edb.core.database.Database`) | `property Database.top_circuit_cells` | list of Cell: Top circuit cells in the database. |
| Python (`ansys.edb.core.layout.cell.Cell`) | `Cell.cutout(included_nets, clipped_nets, clipping_polygon, clean_clipping = True, in_place = False)` | Cut out an existing cell into a new cell. |
| Python (`ansys.edb.core.layout.cell.Cell`) | `classmethod Cell.create(db, cell_type, cell_name)` | Create a cell. |
| Python (`ansys.edb.core.layout.cell.Cell`) | `classmethod Cell.find(database, cell_type, name = None, cell_id = None)` | Find a cell in a database by either name or ID. |
| Python (`ansys.edb.core.layout.cell.Cell`) | `property Cell.layout` | Layout: Layout of the cell. |
| Python (`ansys.edb.core.utility.value`) | `class Value(val: ValueLike, _owner: Union[Database, Layout, Cell, ComponentDef] = None)` | Represents a number or an expression. |
<!-- mdformat on -->

## 2. Stackup, Layers, and Materials (`Stackup`, `StackupLayer`, `Materials`)

<!-- mdformat off(compact single-line API rows) -->
| Calling Language / Class | Method Signature | Purpose |
| :--- | :--- | :--- |
| Python (`pyedb.grpc.database.stackup.Stackup`) | `Stackup.add_layer(layer_name: str, base_layer: Optional[str] = None, method: str = 'add_on_top', layer_type: str = 'signal', material: str = 'copper', filling_material: str = 'FR4_epoxy', thickness: Union[str, float / int] = '35um', etch_factor: Optional[float / int] = None, is_negative: bool = False, enable_roughness: bool = False, elevation: Optional[float / int] = None, lower_layer: Optional[str] = None, upper_layer: Optional[str] = None) -> bool` | Insert a layer into stackup. |
| Python (`pyedb.grpc.database.stackup.Stackup`) | `Stackup.add_outline_layer(name: str = 'Outline') -> bool` | Add an outline layer named "Outline" if it is not present. |
| Python (`pyedb.grpc.database.stackup.Stackup`) | `Stackup.remove_layer(name: str) -> bool` | Remove a layer from stackup. |
| Python (`pyedb.grpc.database.stackup.Stackup`) | `Stackup.load(file_path: Union[str, Dict], rename: bool = False) -> bool` | Import stackup from a file. |
| Python (`pyedb.grpc.database.stackup.Stackup`) | `Stackup.export(fpath: str, file_format: str = 'xml', include_material_with_layer: bool = False) -> bool` | Export stackup definition to a file. |
| Python (`pyedb.grpc.database.stackup.Stackup`) | `Stackup.adjust_solder_dielectrics() -> bool` | Adjust the stack-up by adding or modifying dielectric layers that contain solder balls. |
| Python (`pyedb.grpc.database.stackup.Stackup`) | `Stackup.place_in_layout_3d_placement(edb: 'Edb', angle: float = 0.0, offset_x: float = 0.0, offset_y: float = 0.0, flipped_stackup: bool = True, place_on_top: bool = True, solder_height: float = 0) -> bool` | Place current cell into another cell using 3D placement method. |
| Python (`pyedb.grpc.database.stackup.Stackup`) | `Stackup.get_layout_thickness() -> float` | Return the layout thickness. |
| Python (`pyedb.grpc.database.stackup.Stackup`) | `property Stackup.layers` | Retrieve the dictionary of stackup layers (signal and dielectric). |
| Python (`pyedb.grpc.database.stackup.Stackup`) | `property Stackup.signal_layers` | Retrieve the dictionary of signal layers. |
| Python (`pyedb.grpc.database.stackup.Stackup`) | `property Stackup.dielectric_layers` | Retrieve the dictionary of dielectric layers. |
| Python (`pyedb.grpc.database.layers.stackup_layer.StackupLayer`) | `StackupLayer.assign_roughness_model(model_type = 'huray', huray_radius = '0.5um', huray_surface_ratio = '2.9', groisse_roughness = '1um', apply_on_surface = 'all') -> bool` | Assign roughness model on this layer. |
| Python (`pyedb.grpc.database.layers.stackup_layer.StackupLayer`) | `StackupLayer.update(**kwargs)` | No description in the vendor documentation. |
| Python (`pyedb.grpc.database.layers.stackup_layer.StackupLayer`) | `property StackupLayer.name` | Layer name. |
| Python (`pyedb.grpc.database.layers.stackup_layer.StackupLayer`) | `property StackupLayer.type` | Layer type. |
| Python (`pyedb.grpc.database.layers.stackup_layer.StackupLayer`) | `property StackupLayer.thickness` | Layer thickness. |
| Python (`pyedb.grpc.database.layers.stackup_layer.StackupLayer`) | `property StackupLayer.material` | Material. |
| Python (`pyedb.grpc.database.layers.stackup_layer.StackupLayer`) | `property StackupLayer.fill_material` | The layer's fill material. |
| Python (`pyedb.grpc.database.layers.stackup_layer.StackupLayer`) | `property StackupLayer.lower_elevation` | Lower elevation. |
| Python (`pyedb.grpc.database.layers.stackup_layer.StackupLayer`) | `property StackupLayer.upper_elevation` | Upper elevation. |
| Python (`pyedb.grpc.database.layers.stackup_layer.StackupLayer`) | `property StackupLayer.roughness_enabled` | Roughness model enabled status. |
| Python (`pyedb.grpc.database.layers.stackup_layer.StackupLayer`) | `property StackupLayer.etch_factor` | Layer etching factor. |
| Python (`pyedb.grpc.database.definition.materials.Materials`) | `Materials.add_material(name: str, **kwargs) -> Material` | Add a new material. |
| Python (`pyedb.grpc.database.definition.materials.Materials`) | `Materials.add_conductor_material(name, conductivity, **kwargs) -> Material` | Add a new conductor material. |
| Python (`pyedb.grpc.database.definition.materials.Materials`) | `Materials.add_dielectric_material(name, permittivity, dielectric_loss_tangent, **kwargs) -> Material` | Add a new dielectric material in library. |
| Python (`pyedb.grpc.database.definition.materials.Materials`) | `Materials.add_djordjevicsarkar_dielectric(name, permittivity_at_frequency, loss_tangent_at_frequency, dielectric_model_frequency, dc_conductivity = None, dc_permittivity = None, **kwargs) -> Material` | Add a dielectric using the Djordjevic-Sarkar model. |
| Python (`pyedb.grpc.database.definition.materials.Materials`) | `Materials.add_debye_material(name, permittivity_low, permittivity_high, loss_tangent_low, loss_tangent_high, lower_freqency, higher_frequency, **kwargs) -> Material` | Add a dielectric with the Debye model. |
| Python (`pyedb.grpc.database.definition.materials.Materials`) | `Materials.add_multipole_debye_material(name, frequencies, permittivities, loss_tangents, **kwargs) -> Material` | Add a dielectric with the Multipole Debye model. |
| Python (`pyedb.grpc.database.definition.materials.Materials`) | `Materials.duplicate(material_name, new_material_name) -> Material` | Duplicate a material from the database. |
| Python (`pyedb.grpc.database.definition.materials.Materials`) | `Materials.delete(material_name) -> bool` | Remove a material from the database. |
| Python (`pyedb.grpc.database.definition.materials.Materials`) | `Materials.read_materials(amat_file) -> dict[str, Material]` | Read materials from an AMAT file. |
| Python (`pyedb.grpc.database.definition.materials.Materials`) | `Materials.load_material(material: dict)` | Load material. |
<!-- mdformat on -->

## 3. Modeler, Layout Primitives, and Geometry (`Modeler`, `Layout`, `PolygonData`, `PointData`)

<!-- mdformat off(compact single-line API rows) -->
| Calling Language / Class | Method Signature | Purpose |
| :--- | :--- | :--- |
| Python (`pyedb.grpc.database.modeler.Modeler`) | `Modeler.create_trace(path_list: Iterable[float] \| ansys.edb.core.geometry.polygon_data.PolygonData, layer_name: str, width: float = 1, net_name: str = '', start_cap_style: str = 'Round', end_cap_style: str = 'Round', corner_style: str = 'Round') -> pyedb.grpc.database.primitive.primitive.Primitive \| None` | Create trace path. |
| Python (`pyedb.grpc.database.modeler.Modeler`) | `Modeler.create_polygon(points: List[List[float]] \| ansys.edb.core.geometry.polygon_data.PolygonData, layer_name: str, voids: List[Any] \| None = [], net_name: str = '') -> pyedb.grpc.database.primitive.primitive.Primitive \| None \| bool` | Create polygon primitive. |
| Python (`pyedb.grpc.database.modeler.Modeler`) | `Modeler.create_rectangle(layer_name: str, net_name: str = '', lower_left_point: str = '', upper_right_point: str = '', center_point: str = '', width: str \| float = '', height: str \| float = '', representation_type: str = 'lower_left_upper_right', corner_radius: str = '0mm', rotation: str = '0deg') -> pyedb.grpc.database.primitive.primitive.Primitive \| None` | Create rectangle primitive. |
| Python (`pyedb.grpc.database.modeler.Modeler`) | `Modeler.create_circle(layer_name: str, x: float \| str, y: float \| str, radius: float \| str, net_name: str = '') -> pyedb.grpc.database.primitive.primitive.Primitive \| None` | Create circle primitive. |
| Python (`pyedb.grpc.database.modeler.Modeler`) | `Modeler.create_bondwire(definition_name: str, placement_layer: str, width: float \| str, material: str, start_layer_name: str, start_x: float \| str, start_y: float \| str, end_layer_name: str, end_x: float \| str, end_y: float \| str, net: str, start_cell_instance_name: str \| None = None, end_cell_instance_name: str \| None = None, bondwire_type: str = 'jedec4') -> pyedb.grpc.database.primitive.bondwire.Bondwire` | Create bondwire. |
| Python (`pyedb.grpc.database.modeler.Modeler`) | `Modeler.create_pin_group(name: str, pins_by_id: List[int] \| None = None, pins_by_aedt_name: List[str] \| None = None, pins_by_name: List[str] \| None = None) -> bool` | Create pin group. |
| Python (`pyedb.grpc.database.modeler.Modeler`) | `Modeler.unite_polygons_on_layer(layer_name: str \| List[str] \| None = None, delete_padstack_gemometries: bool = False, net_names_list: List[str] \| None = None) -> bool` | Unite polygons on layer. |
| Python (`pyedb.grpc.database.modeler.Modeler`) | `Modeler.defeature_polygon(poly: pyedb.grpc.database.primitive.polygon.Polygon, tolerance: float = 0.001) -> bool` | Defeature polygon. |
| Python (`pyedb.grpc.database.modeler.Modeler`) | `Modeler.parametrize_trace_width(nets_name: str \| List[str], layers_name: str \| List[str] \| None = None, parameter_name: str = 'trace_width', variable_value: float \| str \| None = None) -> bool` | Parametrize trace width. |
| Python (`pyedb.grpc.database.modeler.Modeler`) | `Modeler.delete_primitives(net_names: str \| List[str]) -> bool` | Delete primitives by net name(s). |
| Python (`pyedb.grpc.database.modeler.Modeler`) | `Modeler.get_polygons_by_layer(layer_name: str, net_list: List[str] \| None = None) -> List[pyedb.grpc.database.primitive.primitive.Primitive]` | Retrieve polygons by layer. |
| Python (`pyedb.grpc.database.modeler.Modeler`) | `Modeler.get_primitive_by_layer_and_point(point: List[float] \| None = None, layer: str \| List[str] \| None = None, nets: str \| List[str] \| None = None) -> List[pyedb.grpc.database.primitive.primitive.Primitive]` | Get primitive at specified point on layer. |
| Python (`pyedb.grpc.database.modeler.Modeler`) | `Modeler.get_polygon_bounding_box(polygon: pyedb.grpc.database.primitive.primitive.Primitive) -> List[float]` | Get bounding box of polygon. |
| Python (`pyedb.grpc.database.modeler.Modeler`) | `property Modeler.primitives` | Primitives. |
| Python (`pyedb.grpc.database.modeler.Modeler`) | `property Modeler.primitives_by_layer` | Primitives organized by layer names. |
| Python (`pyedb.grpc.database.modeler.Modeler`) | `property Modeler.primitives_by_net: dict[str, List[pyedb.grpc.database.primitive.primitive.Primitive]]` | Primitives with net names as keys. |
| Python (`pyedb.grpc.database.modeler.Modeler`) | `property Modeler.paths: List[pyedb.grpc.database.primitive.path.Path \| pyedb.grpc.database.primitive.primitive.Primitive]` | All path primitives. |
| Python (`pyedb.grpc.database.modeler.Modeler`) | `property Modeler.polygons: List[pyedb.grpc.database.primitive.polygon.Polygon \| pyedb.grpc.database.primitive.primitive.Primitive]` | All polygon primitives. |
| Python (`pyedb.grpc.database.layout.layout.Layout`) | `Layout.find_padstack_instances(aedt_name: str \| List[str] = None, component_name: str \| List[str] = None, component_pin_name: str \| List[str] = None, net_name: str \| List[str] = None, instance_id: int \| List[int] = None) -> List` | Finds padstack instances matching the specified criteria. |
| Python (`pyedb.grpc.database.layout.layout.Layout`) | `Layout.convert_primitives_to_vias(primitives: list[pyedb.grpc.database.primitive.primitive.Primitive], is_pins: bool = False)` | Convert a list of primitives into vias or pins. |
| Python (`ansys.edb.core.layout.layout.Layout`) | `Layout.expanded_extent(nets: List[Net], extent: ExtentType, expansion_factor: float, expansion_unitless: bool, use_round_corner: bool, num_increments: int) -> PolygonData` | Get the expanded extent of the geometry on the specified nets. |
| Python (`ansys.edb.core.layout.layout.Layout`) | `property Layout.primitives` | list of Primitive: List of all primitives in the layout. |
| Python (`pyedb.grpc.database.layout.layout.Layout`) | `property Layout.padstack_instances: list[pyedb.grpc.database.primitive.padstack_instance.PadstackInstance]` | Get all padstack instances in a list. |
| Python (`pyedb.grpc.database.layout.layout.Layout`) | `property Layout.terminals: list[pyedb.grpc.database.terminal.pingroup_terminal.PinGroupTerminal \| pyedb.grpc.database.terminal.padstack_instance_terminal.PadstackInstanceTerminal \| pyedb.grpc.database.terminal.edge_terminal.EdgeTerminal \| pyedb.grpc.database.terminal.bundle_terminal.BundleTerminal \| pyedb.grpc.database.terminal.point_terminal.PointTerminal]` | Get terminals belonging to active layout. |
| Python (`ansys.edb.core.geometry.polygon_data.PolygonData`) | `classmethod PolygonData.unite(polygons)` | Compute the union of a list of polygons. |
| Python (`ansys.edb.core.geometry.polygon_data.PolygonData`) | `classmethod PolygonData.subtract(polygons1, polygons2)` | Subtract a set of polygons from another set of polygons. |
| Python (`ansys.edb.core.geometry.polygon_data.PolygonData`) | `classmethod PolygonData.intersect(polygons1, polygons2)` | Compute the intersection of one or more lists of polygons. |
| Python (`ansys.edb.core.geometry.polygon_data.PolygonData`) | `classmethod PolygonData.xor(polygons1, polygons2)` | Compute an exclusive OR between a set of polygons and another set of polygons. |
| Python (`ansys.edb.core.geometry.polygon_data.PolygonData`) | `PolygonData.expand(offset, round_corner, max_corner_ext, tol = 1e-09)` | Expand the polygon by an offset. |
| Python (`ansys.edb.core.geometry.polygon_data.PolygonData`) | `PolygonData.area()` | Compute the area of the polygon. |
| Python (`ansys.edb.core.geometry.polygon_data.PolygonData`) | `PolygonData.bbox()` | Compute the bounding box. |
| Python (`ansys.edb.core.geometry.polygon_data.PolygonData`) | `classmethod PolygonData.bbox_of_polygons(polygons)` | Compute the bounding box of a list of polygons. |
| Python (`ansys.edb.core.geometry.polygon_data.PolygonData`) | `PolygonData.is_inside(point)` | Determine whether the point is inside the polygon. |
| Python (`ansys.edb.core.geometry.polygon_data.PolygonData`) | `PolygonData.without_arcs(max_chord_error = 0, max_arc_angle = 0.5235987755982988, max_points = 8)` | Get polygon data with all arcs removed. |
| Python (`ansys.edb.core.geometry.point_data`) | `class PointData(*data: Iterable[ValueLike])` | Represents arbitrary (x, y) coordinates that exist on a 2D space. |
| Python (`ansys.edb.core.geometry.point_data.PointData`) | `PointData.distance(start, end = None)` | Compute the shortest distance from the point to a line segment when an end point is given. Otherwise, compute the distance between this point and another point. |
<!-- mdformat on -->
