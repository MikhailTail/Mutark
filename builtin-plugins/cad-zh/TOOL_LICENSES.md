# GemCAD Open-Source, Bundled Assets & External Tool License Disclosure

This document discloses the licensing terms for the GemCAD plugin, its bundled
assets, optional user-provisioned Python packages, and separate user-installed
CLI and commercial CAD/ECAD/CAE applications.

## 1. Plugin Distribution

-   **CAD & Simulation Plugin Runtime, Skills & Helpers** (`cad`, `maker_cots`,
    `dcdc_sizer`, `touchstone_analyzer`, `cad_checks`, MCP server, skills):
    Distributed by Google under the Google Antigravity Terms of Service via the
    official Antigravity Marketplace.

## 2. Bundled Third-Party Assets

-   **Three.js r161** (bundled locally inside the interactive 3D viewport):
    **MIT License** (`MIT`). Zero external CDN requests are made at runtime.

## 3. Optional User-Managed Python Virtual Environment (`${GEMCAD_DATA_DIR}/venv` or `~/.cache/gemcad/venv`)

When the user opts into open-source Python CAD/ECAD/CAE provisioning via
`gemcad_setup(adapter="opensource", install_missing_packages=True)`, packages
are installed **strictly outside `${PLUGIN_ROOT}`** into the user's data/cache
directory (`${GEMCAD_DATA_DIR}/venv` or `~/.cache/gemcad/venv`).

Only **permissive open-source PyPI packages** are installed into this Python
environment (zero GPL/AGPL Python libraries are installed or imported
in-process):

Package                                       | License                                     | Purpose
--------------------------------------------- | ------------------------------------------- | -------
`build123d`                                   | Apache-2.0                                  | Parametric B-Rep 3D CAD modeling
`cadquery-ocp` (OpenCASCADE Python bindings)  | Apache-2.0 / LGPL-2.1 (with OCCT exception) | B-Rep solid geometry kernel
`cadquery`                                    | Apache-2.0                                  | Parametric B-Rep CAD scripting
`bd_warehouse`                                | Apache-2.0                                  | Standard ISO/DIN parametric fasteners, bearings, gears
`ezdxf`                                       | MIT                                         | 2D DXF drafting, inspection, and export
`trimesh`                                     | MIT                                         | Mesh analysis, STL/OBJ/GLB conversion
`manifold3d`                                  | Apache-2.0                                  | Watertight manifold boolean mesh operations
`coacd`                                       | MIT                                         | Convex decomposition for physics meshes
`mujoco`                                      | Apache-2.0                                  | Opt-in robotics physics and contact audit
`pyvista`                                     | MIT                                         | Optional 3D scientific/mesh visualization
`numpy`                                       | BSD-3-Clause                                | Numerical array computing
`scipy`                                       | BSD-3-Clause                                | Scientific computing and signal processing
`matplotlib`                                  | PSF / Matplotlib License                    | 2D plotting and multiview inspection renders
`shapely`                                     | BSD-3-Clause                                | 2D planar computational geometry
`pillow`                                      | MIT-CMU                                     | Raster image processing
`rtree`                                       | MIT                                         | Spatial R-tree indexing
`networkx`                                    | BSD-3-Clause                                | Graph and connectivity analysis
`pypdf`                                       | BSD-3-Clause                                | PDF inspection and metadata reading
`pypdfium2`                                   | Apache-2.0 / BSD-3-Clause                   | PDF page rendering
`kiutils`                                     | MIT                                         | KiCad S-expression file parsing
`skidl`                                       | MIT                                         | Programmatic schematic netlist generation
`kinparse`                                    | MIT                                         | KiCad netlist parser
`pyaedt` / `pyedb` *(optional, user-managed)* | MIT                                         | Ansys Electronics Desktop & EDB layout automation

> Note: GPL Python bindings (`gmsh` Python package, `EasyFEA`, `PySpice`, `bpy`,
> `blender_mcp`) and AGPL packages (`PyMuPDF`/`fitz`) are **intentionally
> excluded** from GemCAD installers, probes, and runtime imports.

## 4. Separate User-Installed Open-Source CLI Subprocesses

The following open-source engineering tools are **not bundled** with GemCAD. If
installed independently by the user on their system, GemCAD invokes them
strictly as **isolated OS child processes** over standard file formats (`.step`,
`.geo`, `.msh`, `.inp`, `.cir`, `.kicad_pcb`, `.scad`, `.py`):

Tool                                | Upstream License        | Subprocess Interface
----------------------------------- | ----------------------- | --------------------
**FreeCAD** (`freecadcmd`)          | LGPL-2.0-or-later       | Headless CLI subprocess
**KiCad** (`kicad-cli`)             | GPL-3.0-or-later        | Headless CLI subprocess
**OpenSCAD** (`openscad`)           | GPL-2.0-or-later        | Headless CLI subprocess
**Gmsh** (`gmsh`)                   | GPL-2.0-or-later        | Isolated CLI subprocess (`gmsh -3 ...`, file-based `.geo`/`.msh`/`.inp` exchange — never `import gmsh`)
**CalculiX** (`ccx`)                | GPL-2.0-or-later        | Headless CLI subprocess (`.inp` / `.frd` / `.dat`)
**Ngspice** (`ngspice`)             | Modified BSD (3-Clause) | Batch CLI subprocess (`.cir` / `.raw`)
**Blender** (`blender`)             | GPL-2.0-or-later        | Headless background CLI subprocess (rendering, stateful `.blend`, export)
**Blender Lab MCP** (`blender-mcp`) | GPL-3.0-or-later        | Optional BYO stdio MCP subprocess (never auto-installed or imported)

## 5. User-Licensed Commercial CAD / ECAD / CAE Software

GemCAD can bridge to commercial desktop and cloud suites independently licensed
and installed by the user (e.g., SOLIDWORKS, Siemens NX, PTC Creo, PTC Onshape,
Autodesk Fusion/Inventor/AutoCAD, Dassault CATIA, Cadence Allegro/OrCAD/Sigrity,
Altium Designer, Ansys AEDT/Mechanical/Fluent, Keysight ADS, CST Studio Suite).
All commercial software remains subject to the user's own vendor licenses and
entitlements; GemCAD ships no proprietary vendor binaries, vendor-extracted
documentation or API catalogs, license keys, or third-party distributor SKU
databases. Skills resolve API details dynamically from live runtime
introspection, documentation already installed with the user's licensed tools,
or official online portals.

## 6. COTS Sourcing & Third-Party API Compliance

GemCAD's COTS workflow enforces strict Terms-of-Service compliance:

1.  **Local Parametric Libraries**: Built-in `maker_cots` + ISO/DIN/JEDEC
    parametric generators + user's local installed KiCad/FreeCAD libraries.
2.  **Official User-Configured APIs**: Official distributor APIs (DigiKey,
    Mouser, Nexar/Octopart) called only when the user supplies their own
    official API keys.
3.  **Official Web Guidance**: Direct browser links to manufacturer/distributor
    pages with zero unauthorized scraping and zero CAPTCHA or login bypass.
4.  **Local Ingest**: Explicit ingestion of user-supplied `.step`/`.stp`/`.stl`
    models and `.pdf` datasheets.
