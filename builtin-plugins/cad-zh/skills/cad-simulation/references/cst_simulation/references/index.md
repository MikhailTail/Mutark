# CST Studio Suite Skill Reference Index

Index of focused reference guides and API catalogs in
`cst_simulation/references/` (every file `< 42,000 B`, `<= 800` lines,
release-neutral):

## Workflow & Architecture Guides

-   `vba_geometry_and_setup_api.md` — 3D Microwave Studio (`MWS`) VBA history
    blocks (`add_to_history`): units, materials, boundary conditions,
    waveguide/discrete ports, hexahedral/tetrahedral meshing, local mesh groups,
    HF Time/Frequency/Eigenmode solver setup, and Touchstone export.
-   `cst_eda_pcb_api.md` — Native Python PCB layout construction
    (`cst.eda.pcb_api` & `cst.eda.geometry2d`): stackups, nets, negative
    copper-pour void CW winding (`res=5` prevention), padstacks/vias,
    `import_pcb`, `geo_items` audit flags, and 3D camera viewport export.
-   `cst_archive_and_results_api.md` — Packed `.cst` archive binary format
    (`DE\x03\x04` headers), internal project directory anatomy (`Model/`,
    `Result/`, `Model/DS/schematic.xml`), headless 0D/1D curve reading
    (`cst.results.ProjectFile`), and Design Studio co-simulation topology.

## Python, CLI & IdEM API Catalogs

-   `cst_python_interface_results_and_eda_api_catalog.md` — Part 1:
    `CST DESIGN ENVIRONMENT.exe` batch CLI flags, `cst.interface`
    (`DesignEnvironment`, `Project`, `Model3D`, `Schematic`, `InterfacePCBS`),
    and `cst.results` (`ProjectFile`, `ResultModule`, `ResultItem`).
-   `cst_eda_geometry2d_api_catalog.md` — Part 2: `cst.eda` (`BoundingBox`,
    `import_pcb`, `update_pcb`) and `cst_eda_interface.geometry2d` (`Arc`,
    `Circle`, `Curve`, `Line`, `R2`, `SegmentString`, `Shape`,
    `Transformation`).
-   `cst_eda_pcb_components_and_layers_catalog.md` — Part 3:
    `cst_eda_interface.pcb_api` (`Bend`, `BondwireGI`, `Component`,
    `CurrentPort`, `DieStack`, `DiscretePort`, `GeoItem`, `HeatSource`, `Layer`,
    `Material`).
-   `cst_eda_nets_pcb_and_padstacks_catalog.md` — Part 4:
    `cst_eda_interface.pcb_api` (`Net`, `NetBasedAreaSelection`,
    `NetSimulationSettings`, `PCB`, `PadstackGI`, `Pin`, `PinExcitation`,
    `Potential`).
-   `cst_eda_simulation_settings_and_shapes_catalog.md` — Part 5:
    `cst_eda_interface.pcb_api` (`ProblemType_3D`, `RLCNode`, `SelectionArea`,
    `ShapeGI`, `SimulationSettings`).
-   `cst_eda_stackup_traces_and_part_library_catalog.md` — Part 6:
    `cst_eda_interface.pcb_api` (`Stackup`, `StackupRegion`, thermal
    simplification enums, `TraceGI`) and
    `cst_eda_interface.part_library.PartLibrary`.
-   `cst_asymptotic_radar_units_and_idem_cli_catalog.md` — Part 7:
    `cst.asymptotic` (`RayTree`, `RaySegment`), `cst.radar` (`ChannelTensor`,
    `MUSICAlgorithm`, coordinate systems), `cst.units` (`Quantity`,
    `ComplexQuantity`, `Unit`), and `CST IdEM` (`idemmp_*.exe`) CLI tools.

## VBA 3D & Design Studio Object Catalogs

-   `cst_vba_3d_and_design_studio_objects_catalog.md` — Part 1: 3D geometry
    primitives, curves, CAD/EDA import objects, coordinate systems, 1D/2D/3D
    plots, monitors, probes, and waveguide/discrete ports (`VBA_3D`).
-   `cst_vba_solvers_postprocessing_and_ds_catalog.md` — Part 2: 3D
    HF/LF/Thermal/CHT/Particle/Mechanical solver objects, result
    post-processing, optimization (`VBA_3D`), and Design Studio schematic/task
    objects (`VBA_DES`).
