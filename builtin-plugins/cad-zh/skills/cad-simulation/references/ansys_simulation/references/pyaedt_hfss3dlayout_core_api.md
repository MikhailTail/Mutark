# Ansys PyAEDT HFSS 3D Layout (`Hfss3dLayout`) Core API

Curated quick reference for **PyAEDT HFSS 3D Layout** (`Hfss3dLayout`,
`Setup3DLayout`, `SweepHFSS3DLayout`, `Modeler3DLayout`, `Primitives3DLayout`,
`Layers`, and `PostProcessor3DLayout`). For the full `20,600+`-entry Ansys API
catalog, run `python3 scripts/query_ansys_api.py --search "<pattern>" --layer
pyaedt --solver hfss3dlayout`.

> [!IMPORTANT] HFSS 3D (`Hfss`) and HFSS 3D Layout (`Hfss3dLayout`) expose
> distinct port APIs. Never call 3D `Hfss.wave_port` or `Hfss.lumped_port` on an
> `Hfss3dLayout` design; use `Hfss3dLayout.create_edge_port`,
> `Hfss3dLayout.create_wave_port`, `Hfss3dLayout.create_coax_port`,
> `Hfss3dLayout.create_pin_port`, or `Hfss3dLayout.create_ports_by_nets`
> (verified template: `scripts/03_setup/hfss3dlayout_import_setup_sweeps.py`).

## 1. Application and Layout Import

<!-- mdformat off(compact single-line API rows) -->
| Calling Language / Class | Method Signature | Purpose |
| :--- | :--- | :--- |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `class Hfss3dLayout(project: str \| None = None, design: str \| None = None, solution_type: str \| None = None, setup: str \| None = None, version: str \| None = None, non_graphical: bool \| None = False, new_desktop: bool \| None = False, close_on_exit: bool \| None = False, student_version: bool \| None = False, machine: str \| None = '', port: int \| None = 0, aedt_process_id: int \| None = None, ic_mode: bool \| None = None, remove_lock: bool \| None = False)` | Provides the HFSS 3D Layout application interface. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.import_edb(input_folder: str \| Path) -> bool` | Import EDB. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.import_brd(input_file: str, output_dir: str \| None = None, set_as_active: bool \| None = True, close_active_project: bool \| None = False, control_file: str \| None = None) -> bool` | Import a board file into HFSS 3D Layout and assign the stackup from an XML file if present. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.import_odb(input_file: str, output_dir: str \| None = None, control_file: str \| None = None, set_as_active: bool \| None = True, close_active_project: bool \| None = False) -> bool` | Import an ODB++ file into HFSS 3D Layout and assign the stackup from an XML file if present. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.import_ipc2581(input_file: str, output_dir: str \| None = None, control_file: str \| None = None, set_as_active: bool \| None = True, close_active_project: bool \| None = False) -> bool` | Import an IPC2581 file into HFSS 3D Layout and assign the stackup from an XML file if present. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.import_gds(input_file: str, output_dir: str \| None = None, control_file: str \| None = None, set_as_active: bool \| None = True, close_active_project: bool \| None = False) -> bool` | Import a GDS file into HFSS 3D Layout and assign the stackup from an XML file if present. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.import_dxf(input_file: str, output_dir: str \| None = None, control_file: str \| None = None, set_as_active: bool \| None = True, close_active_project: bool \| None = False) -> bool` | Import a DXF file into HFSS 3D Layout and assign the stackup from an XML file if present. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.import_gerber(input_file: str, output_dir: str \| None = None, control_file: str \| None = None, set_as_active: bool \| None = True, close_active_project: bool \| None = False) -> bool` | Import a Gerber zip file into HFSS 3D Layout and assign the stackup from an XML file if present. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.import_awr(input_file: str, output_dir: str \| None = None, control_file: str \| None = None, set_as_active: bool \| None = True, close_active_project: bool \| None = False) -> bool` | Import an AWR Microwave Office file into HFSS 3D Layout and assign the stackup from an XML file if present. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.change_options(color_by_net: bool \| None = True) -> bool` | Change options for an existing layout. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `property Hfss3dLayout.ic_mode: bool` | IC mode of current design. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `property Hfss3dLayout.modeler: Modeler3DLayout` | Modeler object. Inherited from `FieldAnalysis3DLayout`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `property Hfss3dLayout.post: PostProcessorType` | PostProcessor. Inherited from `FieldAnalysis3DLayout`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.save_project(file_name: str \| Path = None, overwrite: bool = True, refresh_ids: bool = False) -> bool` | Save the project and add a message. Inherited from `Design`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.release_desktop(close_projects: bool = True, close_desktop: bool = True) -> bool` | Release AEDT. Inherited from `Design`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.validate_full_design(name: str \| None = None, output_dir: str \| None = None, ports: str \| None = None) -> tuple[list[str], bool]` | Validate the design based on the expected value and save the information in the log file. |
<!-- mdformat on -->

## 2. Ports, Excitations, and Differential Pairs

<!-- mdformat off(compact single-line API rows) -->
| Calling Language / Class | Method Signature | Purpose |
| :--- | :--- | :--- |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.create_edge_port(assignment: str \| Line3dLayout, edge_number: int, is_circuit_port: bool \| None = False, is_wave_port: bool \| None = False, wave_horizontal_extension: float \| None = 5, wave_vertical_extension: float \| None = 3, wave_launcher: str \| None = '1mm', reference_primitive: str \| None = None, reference_edge_number: str \| int \| None = 0) -> BoundaryObject3dLayout \| bool` | Create an edge port. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.create_wave_port(assignment: str, edge_number: int, wave_horizontal_extension: float \| None = 5, wave_vertical_extension: float \| None = 3, wave_launcher: str \| None = '1mm') -> BoundaryObject3dLayout \| bool` | Create a single-ended wave port. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.create_wave_port_from_two_conductors(assignment: list \| None = None, edge_numbers: list \| None = None) -> BoundaryObject3dLayout \| bool` | Create a wave port. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.create_differential_port(via_signal: str, via_reference: float, name: str, deembed: bool \| None = True) -> BoundaryObject3dLayout \| bool` | Create a differential port. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.create_coax_port(via: str, radial_extent: float = 0.1, layer: str = None, alignment: str \| None = 'lower') -> BoundaryObject3dLayout \| bool` | Create a coax port. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.create_pin_port(name: str, x: float \| None = 0, y: float \| None = 0, rotation: float \| None = 0, top_layer: str \| None = None, bottom_layer: str \| None = None) -> BoundaryObject3dLayout \| bool` | Create a pin port. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.create_ports_by_nets(nets: str \| list) -> list[BoundaryObject3dLayout]` | Create the ports for a list of nets. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.create_ports_on_component_by_nets(component: str, nets: str \| list) -> list[BoundaryObject3dLayout]` | Create the ports on a component for a list of nets. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.create_pec_on_component_by_nets(component: str, nets: str \| list) -> bool` | Create a PEC connection on a component for a list of nets. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.delete_port(name: str, remove_geometry: bool \| None = True) -> bool` | Delete a port. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `property Hfss3dLayout.excitation_names: list` | Get all excitation names. Inherited from `FieldAnalysis3DLayout`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `property Hfss3dLayout.port_list: list` | Port list. Inherited from `FieldAnalysis3DLayout`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `property Hfss3dLayout.ports: list` | Design excitations. Inherited from `Design`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `property Hfss3dLayout.design_excitations: dict[str, BoundaryObject]` | Get all excitation. Inherited from `Analysis`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `property Hfss3dLayout.boundaries: list` | Design boundaries and excitations. Inherited from `Design`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.set_differential_pair(assignment: str, reference: str, common_mode: str \| None = None, differential_mode: str \| None = None, common_reference: float \| None = 25, differential_reference: float \| None = 100, active: bool \| None = True, matched: bool \| None = False) -> bool` | Add a differential pair definition. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.get_differential_pairs() -> list` | Get the list defined differential pairs. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.load_diff_pairs_from_file(input_file: str \| Path) -> bool` | Load differential pairs definition from a file. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.save_diff_pairs_to_file(output_file: str) -> bool` | Save differtential pairs definition to a file. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.edit_source_from_file(source: str, input_file: str, is_time_domain: bool \| None = True, x_scale: float \| None = 1, y_scale: float \| None = 1, impedance: float \| None = 50, data_format: str \| None = 'Power', encoding: str \| None = 'utf-8', include_post_effects: bool \| None = True, incident_voltage: bool \| None = True, window: str \| None = 'hamming') -> bool` | Edit a source from file data. |
<!-- mdformat on -->

## 3. Setups, Sweeps, and Solve

<!-- mdformat off(compact single-line API rows) -->
| Calling Language / Class | Method Signature | Purpose |
| :--- | :--- | :--- |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.create_setup(name: str = 'MySetupAuto', setup_type: str \| None = None, **kwargs) -> Setup3DLayout` | Create a setup. Inherited from `FieldAnalysis3DLayout`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.get_setup(name: str) -> Setup` | Get the setup from the current design. Inherited from `Analysis`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.get_setups() -> list[str]` | Retrieve setups. Inherited from `Analysis`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.delete_setup(name: str) -> bool` | Delete a setup. Inherited from `FieldAnalysis3DLayout`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `property Hfss3dLayout.setups: list[Setup]` | Setups in the project. Inherited from `Analysis`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `property Hfss3dLayout.setup_names: list[str]` | Setup names. Inherited from `Analysis`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.get_sweeps(name: str) -> list[str]` | Retrieve all sweeps for a setup. Inherited from `Analysis`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `property Hfss3dLayout.existing_analysis_sweeps: list[str]` | Existing analysis sweeps. Inherited from `Analysis`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.create_linear_count_sweep(setup: str, unit: str, start_frequency: float, stop_frequency: float, num_of_freq_points: int, name: str \| None = None, save_fields: bool \| None = True, save_rad_fields_only: bool \| None = False, sweep_type: str \| None = 'Interpolating', interpolation_tol_percent: float \| None = 0.5, interpolation_max_solutions: int \| None = 250, use_q3d_for_dc: bool \| None = False) -> SweepHFSS3DLayout \| bool` | Create a sweep with the specified number of points. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.create_linear_step_sweep(setup: str, unit: str, start_frequency: float, stop_frequency: float, step_size: float, name: str \| None = None, save_fields: bool \| None = True, save_rad_fields_only: bool \| None = False, sweep_type: str \| None = 'Interpolating', interpolation_tol_percent: float \| None = 0.5, interpolation_max_solutions: int \| None = 250, use_q3d_for_dc: bool \| None = False) -> SweepHFSS3DLayout \| bool` | Create a sweep with the specified frequency step. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.create_single_point_sweep(setup: str, unit: str, freq: float \| list, name: str \| None = None, save_fields: bool \| None = False, save_rad_fields_only: bool \| None = False) -> SweepHFSS \| bool` | Create a sweep with a single frequency point. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.set_meshing_settings(mesh_method: str = 'Phi', enable_intersections_check: bool \| None = True, use_alternative_fallback: bool \| None = True) -> bool` | Define the settings of the mesh. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.edit_hfss_extents(diel_extent_type: str \| None = None, diel_extent_horizontal_padding: str \| None = None, diel_honor_primitives_on_diel_layers: str \| None = 'keep', air_extent_type: str \| None = None, air_truncate_model_at_ground_layer: str \| None = 'keep', air_vertical_positive_padding: str \| None = None, air_vertical_negative_padding: str \| None = None, airbox_values_as_dim: bool = True, air_horizontal_padding: str \| None = None, diel_extent_polygon: str \| None = None, air_extent_polygon: str \| None = None) -> bool` | Edit HFSS 3D Layout extents. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.show_extent(show: bool \| None = True) -> bool` | Show or hide extent in a HFSS3dLayout design. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.analyze(setup: str = None, cores: int = None, tasks: int = None, gpus: int = None, acf_file: str = None, use_auto_settings: bool = True, solve_in_batch: bool = False, machine: str = 'localhost', run_in_thread: bool = False, revert_to_initial_mesh: bool = False, blocking: bool = True) -> bool` | Solve the active design. Inherited from `Analysis`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.analyze_setup(name: str = None, cores: int = None, tasks: int = None, gpus: int = None, acf_file: str = None, use_auto_settings: bool = True, num_variations_to_distribute: int = None, allowed_distribution_types: list = None, revert_to_initial_mesh: bool = False, blocking: bool = True) -> bool` | Analyze a design setup. Inherited from `Analysis`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.solve_in_batch(file_name: str = None, machine: str = 'localhost', run_in_thread: bool = False, cores: int = 4, tasks: int = 1, setup: str = None, revert_to_initial_mesh: bool = False, blocking: bool = True) -> bool` | Analyze a design setup in batch mode. Inherited from `Analysis`. |
<!-- mdformat on -->

## 4. Touchstone Export and S-Parameter Post-Processing

<!-- mdformat off(compact single-line API rows) -->
| Calling Language / Class | Method Signature | Purpose |
| :--- | :--- | :--- |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.export_touchstone(setup: str \| None = None, sweep: str \| None = None, output_file: str \| None = None, variations: list \| None = None, variations_value: list \| None = None, renormalization: bool = False, impedance: float \| None = None, gamma_impedance_comments: bool = False) -> str \| bool` | Export a Touchstone file. Inherited from `ScatteringMethods`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.export_touchstone_on_completion(export: bool \| None = True, output_dir: str \| None = None) -> bool` | Enable or disable the automatic export of the touchstone file after completing frequency sweep. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.set_export_touchstone(file_format: str \| None = 'TouchStone1.0', enforce_passivity: bool \| None = True, enforce_causality: bool \| None = False, use_common_ground: bool \| None = True, show_gamma_comments: bool \| None = True, renormalize: bool \| None = False, impedance: float \| None = 50.0, fitting_error: float \| None = 0.5, maximum_poles: int \| None = 1000, passivity_type: str \| None = 'PassivityByPerturbation', column_fitting_type: str \| None = 'Matrix', state_space_fitting: str \| None = 'IterativeRational', relative_error_tolerance: bool \| None = True, ensure_accurate_fit: bool \| None = False, touchstone_output: str \| None = 'MA', units: str \| None = 'GHz', precision: int \| None = 11) -> bool` | Set or disable the automatic export of the touchstone file after completing frequency sweep. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.get_touchstone_data(setup: str \| None = None, sweep: str \| None = None, variations: dict \| None = None) -> list` | Return a Touchstone data plot. Inherited from `ScatteringMethods`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.export_results(export_folder: str = None, matrix_name: str = 'Original', matrix_type: str = 'S', touchstone_format: str = 'MagPhase', touchstone_number_precision: int = 15, length: str = '1meter', impedance: float = 50, include_gamma_comment: bool = True, support_non_standard_touchstone_extension: bool = False, variations: list = None) -> list[str]` | Export all available reports to a file, including profile, and convergence and sNp when applicable. Inherited from `Analysis`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.create_scattering(plot: str \| None = 'S Parameter Plot Nominal', sweep_name: str \| None = None, port_names: str \| list \| None = None, port_excited: str \| list \| None = None, variations: dict \| None = None) -> bool` | Create a scattering report. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.get_all_return_loss_list(excitations: list \| None = None, excitation_name_prefix: str = '', math_formula: str = '', nets: list \| None = None) -> list` | Get a list of all return losses for a list of excitations. Inherited from `ScatteringMethods`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.get_all_insertion_loss_list(drivers: list \| None = None, receivers: list \| None = None, drivers_prefix_name: str = '', receivers_prefix_name: str = '', math_formula: str = '', nets: list \| None = None) -> list[str]` | Get a list of all insertion losses from two lists of excitations (driver and receiver). Inherited from `ScatteringMethods`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.get_next_xtalk_list(drivers: list \| None = None, drivers_prefix_name: str = '', math_formula: str = '', nets: list \| None = None) -> list[str]` | Get a list of all the near end XTalks from a list of excitations (driver and receiver). Inherited from `ScatteringMethods`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.get_fext_xtalk_list(drivers: list \| None = None, receivers: list \| None = None, drivers_prefix_name: str = '', receivers_prefix_name: str = '', skip_same_index_couples: bool = True, math_formula: str = '', nets: list \| None = None) -> list[str]` | Get a list of all the far end XTalks from two lists of excitations (driver and receiver). Inherited from `ScatteringMethods`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.create_output_variable(variable: str, expression: str, solution: str \| None = None, context: list \| str \| None = None, is_differential: bool = False) -> bool` | Create or modify an output variable. Inherited from `Analysis`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.export_convergence(setup: str, variations: str = '', output_file: str = None) -> str` | Export a solution convergence to a file. Inherited from `Analysis`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.export_mesh_stats(setup: str, variations: str = '', output_file: str \| None = None) -> str` | Export mesh statistics to a file. Inherited from `FieldAnalysis3DLayout`. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.export_profile(setup: str, variation: str = '', output_file: str = None) -> str` | Export a solution profile to a PROF file. Inherited from `Design`. |
<!-- mdformat on -->

## 5. Other Hfss3dLayout Members

<!-- mdformat off(compact single-line API rows) -->
| Calling Language / Class | Method Signature | Purpose |
| :--- | :--- | :--- |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.delete_imported_data(name: str) -> bool` | Delete imported data. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.dissolve_component(component: str) -> bool` | Dissolve a component and remove it from 3D Layout. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.edit_cosim_options(simulate_missing_solution: bool \| None = True, align_ports: bool \| None = True, renormalize_ports: bool \| None = True, renorm_impedance: int \| None = 50, setup_override_name: str \| None = None, sweep_override_name: str \| None = None, use_interpolating_sweep: bool \| None = False, use_y_matrix: bool \| None = True, interpolation_algorithm: str \| None = 'auto') -> bool` | Edit cosimulation options. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.enable_rigid_flex() -> bool` | Turn on or off the rigid flex of a board with bending if available. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.export_3d_model(output_file: str \| None = None) -> str` | Export the Ecad model to a 3D file. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.get_dcir_element_data_current_source(setup: str) -> DataFrame` | Get dcir element data current source. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.get_dcir_element_data_loop_resistance(setup: str) -> DataFrame` | Get dcir element data loop resistance. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.get_dcir_element_data_via(setup: str) -> DataFrame` | Get dcir element data via. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.get_dcir_solution_data(setup: str, show: str \| None = 'RL', category: str \| None = 'Loop_Resistance') -> SolutionData` | Retrieve dcir solution data. Available element_names are dependent on element_type as below. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.get_model_from_mesh_results(binary: str \| None = True) -> str` | Get the path for the parasolid file in the result folder. |
| Python (`ansys.aedt.core.hfss3dlayout.Hfss3dLayout`) | `Hfss3dLayout.import_table(input_file: str, link: bool \| None = False, header_rows: int \| None = 0, rows_to_read: int \| None = -1, column_separator: str \| None = 'Space', data_type: str \| None = 'real', sweep_columns: int \| None = 0, total_columns: int \| None = -1, real_columns: int \| None = 1) -> bool \| str` | Import a data table as a solution. |
<!-- mdformat on -->

## 6. Setup3DLayout and SweepHFSS3DLayout Objects

<!-- mdformat off(compact single-line API rows) -->
| Calling Language / Class | Method Signature | Purpose |
| :--- | :--- | :--- |
| Python (`ansys.aedt.core.modules.solve_setup.Setup3DLayout`) | `Setup3DLayout.add_sweep(name: str = None, sweep_type: str = 'Interpolating') -> SweepHFSS3DLayout \| bool` | Add a frequency sweep. |
| Python (`ansys.aedt.core.modules.solve_setup.Setup3DLayout`) | `Setup3DLayout.create() -> bool` | Add a new setup based on class settings in AEDT. |
| Python (`ansys.aedt.core.modules.solve_setup.Setup3DLayout`) | `Setup3DLayout.disable() -> bool` | Disable a setup. |
| Python (`ansys.aedt.core.modules.solve_setup.Setup3DLayout`) | `Setup3DLayout.enable() -> bool` | Enable a setup. |
| Python (`ansys.aedt.core.modules.solve_setup.Setup3DLayout`) | `Setup3DLayout.export_to_hfss(output_file: str, keep_net_name: bool = False, unite: bool = True) -> bool` | Export the HFSS 3D Layout design to an HFSS 3D design. |
| Python (`ansys.aedt.core.modules.solve_setup.Setup3DLayout`) | `Setup3DLayout.export_to_json(file_path: str, overwrite: bool = False) -> bool` | Export all setup properties into a json file. |
| Python (`ansys.aedt.core.modules.solve_setup.Setup3DLayout`) | `Setup3DLayout.export_to_q3d(output_file: str, keep_net_name: bool = False, unite: bool = True) -> bool` | Export the HFSS 3D Layout design to a Q3D design. |
| Python (`ansys.aedt.core.modules.solve_setup.Setup3DLayout`) | `Setup3DLayout.get_sweep(name: str = None) -> SweepHFSS3DLayout \| bool` | Return frequency sweep object of a given sweep. |
| Python (`ansys.aedt.core.modules.solve_setup.Setup3DLayout`) | `Setup3DLayout.import_from_json(file_path: str) -> bool` | Import setup properties from a json file. |
| Python (`ansys.aedt.core.modules.solve_setup.Setup3DLayout`) | `property Setup3DLayout.is_solved: bool` | Verify if solutions are available for a given setup. |
| Python (`ansys.aedt.core.modules.solve_setup.Setup3DLayout`) | `property Setup3DLayout.props: SetupProps` | Retrieve props. |
| Python (`ansys.aedt.core.modules.solve_setup.Setup3DLayout`) | `property Setup3DLayout.solver_type: str` | Setup type. |
| Python (`ansys.aedt.core.modules.solve_setup.Setup3DLayout`) | `property Setup3DLayout.sweeps: list['SweepHFSS3DLayout']` | Retrieve sweeps. |
| Python (`ansys.aedt.core.modules.solve_setup.Setup3DLayout`) | `Setup3DLayout.update(properties: dict = None) -> bool` | Update the setup based on the class arguments or a dictionary. |
| Python (`ansys.aedt.core.modules.solve_setup.Setup3DLayout`) | `Setup3DLayout.use_matrix_convergence(entry_selection: int = 0, ignore_phase_when_mag_is_less_than: float = 0.01, all_diagonal_entries: bool = True, max_delta: float = 0.02, max_delta_phase: int = 5, all_offdiagonal_entries: bool = True, off_diagonal_mag: float = 0.02, off_diagonal_phase: int = 5, custom_entries: list = None) -> bool` | Enable Matrix Convergence criteria. |
| Python (`ansys.aedt.core.modules.solve_sweeps.SweepHFSS3DLayout`) | `SweepHFSS3DLayout.add_subrange(range_type: str, start: float, end: float = None, count: float = None, unit: str = 'GHz') -> bool` | Add a subrange to the sweep. |
| Python (`ansys.aedt.core.modules.solve_sweeps.SweepHFSS3DLayout`) | `SweepHFSS3DLayout.change_range(range_type: str, start: float, end: float = None, count: float = None, unit: str = 'GHz') -> bool` | Change the range of the sweep. |
| Python (`ansys.aedt.core.modules.solve_sweeps.SweepHFSS3DLayout`) | `SweepHFSS3DLayout.change_type(sweep_type: str) -> bool` | Change the type of the sweep. |
| Python (`ansys.aedt.core.modules.solve_sweeps.SweepHFSS3DLayout`) | `property SweepHFSS3DLayout.combined_name: str` | Compute the name : sweep_name string. |
| Python (`ansys.aedt.core.modules.solve_sweeps.SweepHFSS3DLayout`) | `SweepHFSS3DLayout.create() -> bool` | Create a sweep. |
| Python (`ansys.aedt.core.modules.solve_sweeps.SweepHFSS3DLayout`) | `property SweepHFSS3DLayout.is_solved: bool` | Verify if solutions are available for the sweep. |
| Python (`ansys.aedt.core.modules.solve_sweeps.SweepHFSS3DLayout`) | `SweepHFSS3DLayout.set_save_fields(save_fields: bool, save_rad_fields: bool = False) -> bool` | Choose whether to save fields. |
| Python (`ansys.aedt.core.modules.solve_sweeps.SweepHFSS3DLayout`) | `SweepHFSS3DLayout.update() -> bool` | Update the sweep. |
<!-- mdformat on -->

## 7. Modeler3DLayout, Primitives3DLayout, Stackup Layers, and PostProcessor3DLayout

<!-- mdformat off(compact single-line API rows) -->
| Calling Language / Class | Method Signature | Purpose |
| :--- | :--- | :--- |
| Python (`ansys.aedt.core.modeler.modeler_pcb`) | `class Modeler3DLayout(app)` | Manages Modeler 3D layouts. |
| Python (`ansys.aedt.core.modeler.modeler_pcb.Modeler3DLayout`) | `Modeler3DLayout.create_line(layer: str, center_line_coordinates: list, lw: int = 1, start_style: int = 0, end_style: int = 0, name: str = None, net: str = None, **kwargs) -> Line3dLayout` | Create a line based on a list of points. |
| Python (`ansys.aedt.core.modeler.modeler_pcb.Modeler3DLayout`) | `Modeler3DLayout.create_polygon(layer: str, point_list: list, units: str = None, name: str = None, net: str = None) -> Polygons3DLayout` | Create a polygon on a specified layer. |
| Python (`ansys.aedt.core.modeler.modeler_pcb.Modeler3DLayout`) | `Modeler3DLayout.create_polygon_void(layer: str, points: list, assignment: str, units: str = None, name: str = None) -> Polygons3DLayout` | Create a polygon void on a specified layer. |
| Python (`ansys.aedt.core.modeler.modeler_pcb.Modeler3DLayout`) | `Modeler3DLayout.create_rectangle(layer: str, origin: list, sizes: list, corner_radius: int = 0, angle: int = 0, name: str = None, net: str = None, **kwargs) -> Rect3dLayout` | Create a rectangle on a layer. |
| Python (`ansys.aedt.core.modeler.modeler_pcb.Modeler3DLayout`) | `Modeler3DLayout.create_circle(layer: str, x: float, y: float, radius: float, name: str = None, net: str = None, **kwargs) -> Circle3dLayout` | Create a circle on a layer. |
| Python (`ansys.aedt.core.modeler.modeler_pcb.Modeler3DLayout`) | `Modeler3DLayout.create_via(padstack: str = 'PlanarEMVia', x: int = 0, y: int = 0, rotation: int = 0, hole_diam: float = None, top_layer: str = None, bot_layer: str = None, name: str = None, net: str = None) -> Pins3DLayout / bool` | Create a via based on an existing padstack. |
| Python (`ansys.aedt.core.modeler.modeler_pcb.Modeler3DLayout`) | `Modeler3DLayout.create_component_on_pins(pins: list, definition_name: str = None, component_type: str = 'Other', ref_des: str = 'U100') -> Components3DLayout` | Create a component based on a pin list. |
| Python (`ansys.aedt.core.modeler.modeler_pcb.Modeler3DLayout`) | `Modeler3DLayout.place_3d_component(component_path: str / Path, number_of_terminals: int = 1, placement_layer: str = None, component_name: str = None, pos_x: float = 0.0, pos_y: float = 0.0, create_ports: bool = True, is_3d_placement: bool = False, pos_z: float = 0.0) -> ComponentsSubCircuit3DLayout` | Place an HFSS 3D component in HFSS 3D Layout. |
| Python (`ansys.aedt.core.modeler.modeler_pcb.Modeler3DLayout`) | `Modeler3DLayout.set_spice_model(assignment: str, input_file: str / Path, model_name: str / None = None, subcircuit_name: str / None = None, pin_map: list / None = None) -> bool` | Assign a Spice model to a component. |
| Python (`ansys.aedt.core.modeler.modeler_pcb.Modeler3DLayout`) | `Modeler3DLayout.objects_by_layer(layer: str, object_filter: str / list = None, include_voids: bool = False) -> list` | Retrieve the list of objects that belongs to a specific layer. |
| Python (`ansys.aedt.core.modeler.modeler_pcb.Modeler3DLayout`) | `Modeler3DLayout.merge_design(merged_design: Hfss3dLayout = None, x: str = '0.0', y: str = '0.0', z: str = '0.0', rotation: str = '0.0') -> ComponentsSubCircuit3DLayout / bool` | Merge a design into another. |
| Python (`ansys.aedt.core.modeler.modeler_pcb.Modeler3DLayout`) | `Modeler3DLayout.change_net_visibility(assignment: str / list = None, visible: bool = False) -> bool` | Change the visibility of one or more nets. |
| Python (`ansys.aedt.core.modeler.modeler_pcb.Modeler3DLayout`) | `Modeler3DLayout.change_property(assignment: str, name: str, value, aedt_tab: str = 'BaseElementTab') -> bool` | Change an oeditor property. |
| Python (`ansys.aedt.core.modeler.modeler_pcb.Modeler3DLayout`) | `Modeler3DLayout.colinear_heal(assignment: str / list, tolerance: float = 0.1) -> bool` | Remove small edges of one or more primitives. |
| Python (`ansys.aedt.core.modeler.modeler_pcb.Modeler3DLayout`) | `Modeler3DLayout.expand(assignment: str / list, size: int = 1, expand_type: str = 'ROUND', replace_original: bool = False) -> str / list` | Expand the object by a specific size. |
| Python (`ansys.aedt.core.modeler.modeler_pcb.Modeler3DLayout`) | `Modeler3DLayout.unite(assignment: str / list) -> bool` | Unite objects from names. |
| Python (`ansys.aedt.core.modeler.modeler_pcb.Modeler3DLayout`) | `Modeler3DLayout.subtract(blank: str / list, tool: str / list) -> bool` | Subtract objects from one or more names. |
| Python (`ansys.aedt.core.modeler.modeler_pcb.Modeler3DLayout`) | `Modeler3DLayout.intersect(assignment: str / list) -> bool` | Intersect objects from names. |
| Python (`ansys.aedt.core.modeler.modeler_pcb.Modeler3DLayout`) | `Modeler3DLayout.fit_all() -> None` | Fit all. |
| Python (`ansys.aedt.core.modeler.modeler_pcb.Modeler3DLayout`) | `property Modeler3DLayout.stackup` | Get the Stackup class and its methods. |
| Python (`ansys.aedt.core.modeler.modeler_pcb.Modeler3DLayout`) | `property Modeler3DLayout.padstacks` | Read all definitions from HFSS 3D Layout. |
| Python (`ansys.aedt.core.modeler.modeler_pcb.Modeler3DLayout`) | `property Modeler3DLayout.components` | Components. |
| Python (`ansys.aedt.core.modeler.modeler_pcb.Modeler3DLayout`) | `property Modeler3DLayout.pins` | Pins. |
| Python (`ansys.aedt.core.modeler.modeler_pcb.Modeler3DLayout`) | `property Modeler3DLayout.vias` | Vias. |
| Python (`ansys.aedt.core.modeler.modeler_pcb.Modeler3DLayout`) | `property Modeler3DLayout.lines` | Lines. |
| Python (`ansys.aedt.core.modeler.modeler_pcb.Modeler3DLayout`) | `property Modeler3DLayout.polygons` | Polygons. |
| Python (`ansys.aedt.core.modeler.pcb.primitives_3d_layout`) | `class Primitives3DLayout(app)` | Manages primitives in HFSS 3D Layout. |
| Python (`ansys.aedt.core.modeler.pcb.primitives_3d_layout.Primitives3DLayout`) | `Primitives3DLayout.create_text(text: str, position: list, layer: str = 'PostProcessing', angle: int = 0, font_size: int = 12) -> str` | Create a text primitive object. |
| Python (`ansys.aedt.core.modules.layer_stackup.Layers`) | `Layers.add_layer(layer: str, layer_type: str = 'signal', thickness: str = '0mm', elevation: str = '0mm', material: str = 'copper', isnegative: bool = False) -> Layer` | Add a layer. |
| Python (`ansys.aedt.core.modules.layer_stackup.Layers`) | `Layers.change_stackup_type(mode: str = 'MultiZone', number_zones: int = 3) -> bool` | Change the stackup type between Multizone, Overlap and Laminate. |
| Python (`ansys.aedt.core.modules.layer_stackup.Layers`) | `Layers.layer_id(name: str) -> int \| None` | Retrieve a layer ID. |
| Python (`ansys.aedt.core.modules.layer_stackup.Layers`) | `property Layers.all_layers` | All stackup layers. |
| Python (`ansys.aedt.core.modules.layer_stackup.Layers`) | `property Layers.all_signal_layers` | All signal layers. |
| Python (`ansys.aedt.core.modules.layer_stackup.Layers`) | `property Layers.all_diel_layers` | All dielectric layers. |
| Python (`ansys.aedt.core.modules.layer_stackup.Layer`) | `Layer.update_stackup_layer() -> bool` | Update the stackup layer. |
| Python (`ansys.aedt.core.modules.layer_stackup.Layer`) | `Layer.remove_stackup_layer() -> bool` | Remove the stackup layer. |
| Python (`ansys.aedt.core.visualization.post.post_3dlayout`) | `class PostProcessor3DLayout(app)` | Manages the main schematic postprocessing functions. |
| Python (`ansys.aedt.core.visualization.post.post_3dlayout.PostProcessor3DLayout`) | `PostProcessor3DLayout.create_report(expressions: str / list = None, setup_sweep_name: str = None, domain: str = 'Sweep', variations: dict = None, primary_sweep_variable: str = None, secondary_sweep_variable: str = None, report_category: str = None, plot_type: str = 'Rectangular Plot', context: str / dict = None, subdesign_id: int = None, polyline_points: int = 1001, plot_name: str = None, matplotlib: bool = False, show: bool = True, hide_legend: bool = False, snapshot_path: str = None, width: int = 800, height: int = 450) -> Standard / AMIEyeDiagram / AMIConturEyeDiagram / EMIReceiver / EyeDiagram / CircuitNetlistReport / Fields / FarField / NearField / Spectral / ReportPlotter / bool` | Create a report in AEDT or in Matplotlib. |
| Python (`ansys.aedt.core.visualization.post.post_3dlayout.PostProcessor3DLayout`) | `PostProcessor3DLayout.get_solution_data(expressions: str / list = None, setup_sweep_name: str / None = None, domain: str / None = None, variations: dict / None = None, primary_sweep_variable: str / None = None, report_category: str / None = None, context: str / dict / None = None, subdesign_id: int / None = None, polyline_points: int = 1001, math_formula: str / None = None) -> SolutionData / bool` | Get a simulation result from a solved setup and cast it in a SolutionData object. |
| Python (`ansys.aedt.core.visualization.post.post_3dlayout.PostProcessor3DLayout`) | `PostProcessor3DLayout.export_report_to_csv(project_dir: str, plot_name: str, uniform: bool = False, start: str = None, end: str = None, step: str = None, use_trace_number_format: bool = False) -> str` | Export the 2D Plot data to a CSV file. |
| Python (`ansys.aedt.core.visualization.post.post_3dlayout.PostProcessor3DLayout`) | `PostProcessor3DLayout.export_model_picture(full_name: str / Path = None, show_axis: bool = True, show_grid: bool = True, show_ruler: bool = True, show_region: str = 'Default', selections: list[str] = None, field_selections: str / list[str] = None, orientation: str = 'isometric', width: int = 0, height: int = 0) -> str` | Export a snapshot of the model to a JPG file. |
| Python (`ansys.aedt.core.visualization.post.post_3dlayout.PostProcessor3DLayout`) | `PostProcessor3DLayout.create_fieldplot_layers(layers: list, quantity: str, setup: str = None, nets: list = None, plot_on_surface: bool = True, intrinsics: dict / str = None, name: str = None) -> FieldPlot` | Create a field plot of stacked layer plot. |
| Python (`ansys.aedt.core.visualization.post.post_3dlayout.PostProcessor3DLayout`) | `PostProcessor3DLayout.create_fieldplot_layers_nets(layers_nets: list, quantity: str, setup: str = None, intrinsics: dict / str = None, plot_on_surface: bool = True, plot_name: str = None) -> FieldPlot` | Create a field plot of stacked layer plot on specified matrix of layers and nets. |
| Python (`ansys.aedt.core.visualization.post.post_3dlayout.PostProcessor3DLayout`) | `PostProcessor3DLayout.compute_power_by_layer(layers: list = None, solution: str = None) -> dict` | Compute the power by layer. |
| Python (`ansys.aedt.core.visualization.post.post_3dlayout.PostProcessor3DLayout`) | `PostProcessor3DLayout.compute_power_by_net(nets: list = None, solution: str = None) -> dict` | Compute the power by nets. |
| Python (`ansys.aedt.core.visualization.post.post_3dlayout.PostProcessor3DLayout`) | `PostProcessor3DLayout.available_report_quantities(report_category: str = None, display_type: str = None, solution: str = None, quantities_category: str = None, context: str / dict = None, is_siwave_dc: bool = False, differential_pairs: bool = False) -> list` | Compute the list of all available report quantities of a given report quantity category. |
<!-- mdformat on -->
