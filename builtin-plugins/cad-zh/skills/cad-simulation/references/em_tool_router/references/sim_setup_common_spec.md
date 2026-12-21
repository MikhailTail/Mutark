# Simulation Setup Common Spec (`sim_setup_common_spec.md`)

Tool-neutral setup definitions for a cross-tool study. Every tool enters exactly
these values, so a difference between tools comes from the solver, not from the
setup. Geometry itself comes from the cross-tool geometry spec
(`scripts/02_geometry/cross_tool_geometry_spec/`). The example columns are the
straight trace DCR benchmark (Sections 1, 2, 4, 5) and the via barrel DCR
benchmark (Section 3).

## 1. Stackup

Field                 | Define                                                     | Example (straight trace DCR)
:-------------------- | :--------------------------------------------------------- | :---------------------------
Layer order and names | Top to bottom                                              | One signal layer, one dielectric below
Conductor thickness   | Finished thickness per layer                               | 35 um
Dielectric thickness  | Per layer, after lamination                                | 100 um (layout tools only; no effect at DC)
Dielectric Dk / Df    | Value and the frequency it applies at; wideband model name | 4.0 / 0 at 1 GHz (placeholder, no DC effect)
Solder mask           | Thickness and Dk, or none                                  | None
Source                | Fabrication drawing or stackup file revision               | Synthetic benchmark

How each tool received it: Ansys Q3D, implicit in the box height (no layer stack
needed for one conductor); Cadence `.spd`, layer lines written by
`sigrity-simulation` `scripts/02_geometry/powerdc_*_spd.py` (details in that
skill's `references/powerdc_powersi_and_clarity_api.md`).

## 2. Materials

Define every material explicitly in every tool; never rely on a tool's library
"copper".

Field                | Define                                                    | Example (straight trace DCR)
:------------------- | :-------------------------------------------------------- | :---------------------------
Conductor name       | Same name in every tool                                   | `Cu_sim`
Conductivity         | S/m at a stated temperature                               | 5.80046e7 S/m (rho 1.724e-8 ohm*m) at 20 C
Temperature handling | Fixed temperature or coefficient; thermal coupling on/off | Fixed 20 C; no temperature coefficient; coupling off
Permeability         | Relative                                                  | 1
Dielectrics          | Dk, Df, frequency, wideband model                         | Placeholder FR-4 (no DC effect)
Roughness            | Model and parameters                                      | None (DC)

### 2.1 Trap: Library Copper Differs Between Tools (candidate)

-   **Symptom**: the same copper trace gives DC resistances up to 11 % apart in
    different tools with unchanged geometry.
-   **Root cause**: each tool or material library ships a different default
    "copper": 5.8e7 S/m (rho = 1.724e-8 ohm*m, IACS annealed Cu at 20 C) in
    field solvers, but 5.208e7 S/m in a layout tool's material `.cmx` that comes
    through into PCB-derived simulation databases. Some tools store conductivity
    as a temperature table or apply a TCR when the simulation temperature
    differs from the table temperature.
-   **Rule**: for any DC resistance validation, define a dedicated metal with an
    explicit conductivity (for example `Cu_sim = 5.80046e7 S/m`) in every tool,
    and state rho, the temperature (20 C), and the copper thickness in the
    report. For a temperature table, give a single row at the reference
    temperature and set the solver temperature to that value, or verify that no
    TCR is applied (check R against rho*L/(W*t)). Turn thermal or
    electro-thermal coupling off for resistance validation.
-   **Evidence**: Ansys Q3D and Cadence PowerDC (installed releases), straight
    trace DCR benchmark (a layout-derived database carried `.MetalModel COPPER`
    -> `2.0e+01 5.208330e+07`; the benchmark used 5.80046e7 S/m at 20 C in every
    tool).

## 3. Padstack and Via

Added after a missing inner radius silently turned a plated barrel into a solid
cylinder (-64 %) in the via barrel DCR benchmark.

Field                    | Define                                                          | Example (via barrel DCR)
:----------------------- | :-------------------------------------------------------------- | :-----------------------
Barrel outer radius      | Drill diameter / 2                                              | 0.100 mm
Plating thickness        | Wall thickness; inner radius = outer - plating                  | 0.020 mm (inner radius 0.080 mm)
Barrel model             | Plated tube or solid (filled) cylinder                          | Plated tube
Barrel length convention | Dielectric thickness h, or layer mid-plane to mid-plane (h + t) | Tool uses h + t (PowerDC); state it
Pads                     | Shape and size per layer                                        | Round, 0.40 mm diameter, TOP and BOTTOM
Anti-pads                | Clearance per plane layer                                       | None (no planes)
Terminal location        | Pin on the via node, or current entering through layer copper   | Pins on the via nodes (barrel-only check)

-   Write sizes as radii or diameters exactly as the tool expects, and record
    which.
-   A via-only case (pins on the via nodes) checks the barrel model only; the
    mesh and pads are not in the current path. Test spreading and anti-pads in a
    separate case.

## 4. Excitation and Ports

Field             | Define                                                          | Example (straight trace DCR)
:---------------- | :-------------------------------------------------------------- | :---------------------------
Terminal location | Plane or pins, in spec coordinates                              | x = 0 (source), x = length (sink)
Terminal model    | Full face, pin group, pad, lumped port, wave port, circuit port | Full end face (3D); pad inner edge (layout)
Reference         | Return net or plane for each terminal                           | Net SIG only (3D DC); GND strip (layout DC)
Drive             | Voltage, current, or port impedance                             | Layout DC: PowerDC Resistance Measurement (no drive); the run itself used a 1 V source / 1 A sink (IR-drop method)
Port impedance    | For S-parameters: per port, single-ended or mixed-mode          | n/a (DC)
Port order        | Numbering and pairing for multi-port data                       | n/a
De-embed plane    | Where results are referenced                                    | Terminal planes

## 5. Simulation Environment

Field              | Define                                           | Example (straight trace DCR)
:----------------- | :----------------------------------------------- | :---------------------------
Analysis           | DC, AC sweep, transient, 2D                      | DC
Solver             | Tool, solver type, runtime-detected release      | Q3D DC-RL (Ansys AEDT); PowerDC (IR-drop method in this run; equivalence with the RM workflow confirmed on the via barrel)
Mesh / convergence | Target and refinement study (on a crowding case) | Q3D: 50 um, 12.5 um, adaptive 0.1 %; PowerDC max edge 2e-4, 5e-5, 2e-5 m
Sweep              | Start, stop, points, type                        | n/a (DC)
Temperature        | Solver temperature                               | 20 C
Boundaries         | Open, PEC, PMC, radiation                        | Defaults (DC conduction only)
Host and cores     | Linux or Windows; core count                     | Q3D solved on a Windows workstation, 4 cores
Outputs            | Files the post-processing step reads             | Q3D DCR Matrix; PowerDC `CSVFolder/Sink.csv` (IR drop). New DCR runs read the RM `SimulationResult.xml` (`CSVFolder/Resis.csv` as cross-check)

## 6. Tool Implementations

Item                 | Ansys (`ansys-simulation`)                                     | Cadence (`sigrity-simulation`)
:------------------- | :------------------------------------------------------------- | :-----------------------------
Materials            | `scripts/03_setup/aedt_explicit_metal.py`                      | one-row `.MetalModel` in `scripts/02_geometry/powerdc_*_spd.py`; `-GlobalTemperature {20}`
Padstack and via     | `scripts/02_geometry/q3d_via_barrel.py` (true-surface annuli)  | `scripts/02_geometry/powerdc_via_barrel_spd.py` (two-radius `.PadStackDef`)
Excitation and ports | `scripts/04_solve/q3d_dc_rl_setup_solve_export.py` (end faces) | `scripts/04_solve/powerdc_rm_accuracy_irdrop_batch.tcl` (RM CSV)
Environment          | `scripts/04_solve/q3d_multi_variant_dc_driver.py` (DC RL only) | same TCL (`-GlobalTemperature`, `-MaxEdgeLength`)
