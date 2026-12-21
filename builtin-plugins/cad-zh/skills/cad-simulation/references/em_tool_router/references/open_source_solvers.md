# Open-Source EM Solvers: Matched-Dimensionality Catalog & Onboarding Rules (`open_source_solvers.md`)


This reference catalogs open-source electromagnetic (EM) field and parasitic
solvers across 3D full-wave, 3D quasi-static, 2.5D planar layout, 2D
cross-section, and 1D wire formulations. It maps each open-source solver to its
matched-dimensionality commercial counterpart in the `em-tool-router` 6-Category
matrix and defines the verification and licensing gates required before any
open-source solver can be executed in a study.

> [!IMPORTANT] **Reference-Only Status (`UNVERIFIED`) & Execution Boundary**: 1.
> **Not an Approved Execution Path**: All open-source solvers listed on this
> page carry status **`UNVERIFIED`** in `em-tool-control`. Never substitute an
> open-source solver for Ansys AEDT, Cadence Sigrity/Clarity, Keysight ADS, or
> CST Studio Suite when commercial licenses are busy; use
> `scripts/01_launch_session/license_preflight.sh` and `seat_queue.sh`
> instead. 2. **No V3 Promotion from Unverified Tools**: Results from
> `UNVERIFIED` open-source solvers never count as `V3` benchmark evidence. 3.
> **License & Source-Code Hygiene**: - `REFERENCE` (Permissive: `MIT`,
> `BSD-3-Clause`, `Apache-2.0`, `MPL-2.0`, actively maintained): Documentation,
> input schemas, and API patterns may be studied. - `LEARN-LOGIC` (Permissive,
> low star count or older maintenance): Study algorithmic structure only if the
> physical formulation is sound; never trust unverified numerical outputs. -
> `LINK-ONLY` (Copyleft `GPL` / `LGPL` or missing/unclear license `NOASSERTION`
> / `None`): External link for conceptual awareness only; never copy copyleft
> code into permissive projects. - `EXCLUDED` (`AGPL-3.0`): Excluded from
> onboarding (`RFingAdam/lineforge`, `RFingAdam/rf-interference-calculator`,
> `kbralten/KiPIDA`).


--------------------------------------------------------------------------------

## 1. Open-Source EM Solver Matrix (Categories 1–4)

<!-- mdformat off(prevent table wrapping) -->

| Solver & Upstream Repository | Category & Numerical Formulation | License & Usage Tag | Commercial Counterpart (Matched Dimensionality) | Candidate Cross-Check Scope & Notes | Status |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Palace**<br>`https://github.com/awslabs/palace`<br>*(C++, 592 stars, pushed 2026-10)* | **Category 1**: 3D Full-Wave & Quasi-Static FEM (`MFEM` + `PETSc`/`SLEPc`; driven frequency-domain, eigenmode, transient, electrostatic, magnetostatic) | `Apache-2.0`<br>`REFERENCE` | **Ansys HFSS 3D** / **Cadence Clarity 3D** (3D FEM) | 3D PEC shield-can cavity eigenmodes ($f_{mnp}$), waveguide/coax modal S-parameters, lumped-port transitions, and adaptive tetrahedral mesh studies (JSON config + Gmsh `.msh`). | `UNVERIFIED` |
| **openEMS** + **gerber2ems** / **pyems**<br>`https://github.com/thliebig/openEMS-Project` *(791 stars, pushed 2026-10)*<br>`https://github.com/antmicro/gerber2ems` *(274 stars, pushed 2026-10)*<br>`https://github.com/matthuszagh/pyems` *(106 stars, pushed 2024-07)* | **Category 1 / 3**: 3D Equivalent-Circuit FDTD (`EC-FDTD`) on Cartesian or cylindrical graded meshes | `openEMS`: `GPL-3.0` / repo `None` (`LINK-ONLY`)<br>`gerber2ems`: `Apache-2.0` (`REFERENCE`)<br>`pyems`: `GPL-3.0` (`LINK-ONLY`) | **CST Studio Suite 3D (`MWS` Time-Domain FIT)** | Broadband time-domain S-parameters of microstrip/via transitions, patch/IFA antennas, and Gerber-imported PCB traces (`gerber2ems` stackup/port JSON layout flow). | `UNVERIFIED` |
| **Meep**<br>`https://github.com/NanoComp/meep`<br>*(C++/Python, 1823 stars, pushed 2026-10)* | **Category 1**: 3D/2D Uniform-Grid Time-Domain FDTD (PML, dispersive Lorentz-Drude materials, near-to-far-field transformation) | `GPL-2.0`<br>`LINK-ONLY` *(upstream repo)* | **CST 3D Time-Domain** / **Ansys HFSS 3D** | Canonical dielectric slab/waveguide propagation, PML reflection floor checks, and elementary dipole/loop radiation in homogeneous or layered media. | `UNVERIFIED` |
| **gprMax**<br>`https://github.com/gprMax/gprMax`<br>*(Python/Cython/CUDA, 894 stars, pushed 2026-10)* | **Category 1**: 3D Yee-Grid Time-Domain FDTD (CFS-PML, multi-pole Debye/Lorentz/Drude dispersive media) | `GPL-3.0`<br>`LINK-ONLY` | **CST 3D Time-Domain** | Time-domain pulse propagation, transient TDR/TDT waveforms in dispersive dielectrics, and shielding-aperture transient field penetration. | `UNVERIFIED` |
| **Bempp-cl**<br>`https://github.com/bempp/bempp-cl`<br>*(Python/OpenCL, 228 stars, pushed 2026-09)* | **Category 1 / 2**: 3D Surface Boundary Element Method (Laplace, Helmholtz, and Maxwell electric/magnetic field integral equations) | `MIT`<br>`REFERENCE` | **Ansys HFSS IE** / **Ansys Q3D BEM** | Open-region metallic scattering and radiation without artificial airbox/PML truncation; multi-conductor electrostatic capacitance cross-checks. | `UNVERIFIED` |
| **scuff-em**<br>`https://github.com/HomerReid/scuff-em`<br>*(C++, 172 stars, pushed 2020-06)* | **Category 1**: 3D RWG Surface-Integral-Equation Method of Moments (SIE / BEM for piecewise homogeneous media) | `GPL-2.0`<br>`LINK-ONLY` | **Ansys HFSS IE** | Multi-port antenna impedance, mutual coupling, and dielectric/metallic scattering using Rao-Wilton-Glisson (RWG) surface triangles. | `UNVERIFIED` |
| **python-necpp (NEC-2)**<br>`https://github.com/tmolteno/python-necpp`<br>*(Python/C++, 82 stars, pushed 2026-08)* | **Category 1 (1D Wire MoM)**: Thin-Wire Method of Moments (EFIE/MFIE over cylindrical wire segments with free-space or Sommerfeld ground) | `GPL-2.0`<br>`LINK-ONLY` | **Ansys HFSS 3D** / **CST 3D** *(wire-antenna subset)* | Wire dipole, monopole over ground, and Yagi/log-periodic array input impedance $Z_{\text{in}}$ and radiation pattern sanity checks ($a \ll \lambda$, segment length $\Delta \approx 0.05\lambda$). | `UNVERIFIED` |
| **femwell**<br>`https://github.com/HelgeGehring/femwell`<br>*(Python/`scikit-fem`, 181 stars, pushed 2026-05)* | **Category 4**: 2D Cross-Section Vector FEM Eigenmode & Electrostatic Transmission-Line Solver | `GPL-3.0`<br>`LINK-ONLY` | **Ansys 2D Extractor (`Q2d`)** / **Cadence PowerSI `TraceCheck`** / **Keysight ADS 2D** | 2D planar microstrip, stripline, and CPW modal effective permittivity $\varepsilon_{\text{eff}}$, characteristic impedance $Z_0$, and per-unit-length $R, L, C, G$. | `UNVERIFIED` |
| **FastHenry2 & FastCap2**<br>`https://github.com/ediloren/FastHenry2` *(86 stars, pushed 2026-09)*<br>`https://github.com/ediloren/FastCap2` *(55 stars, pushed 2015-11)* | **Category 2**: 3D Quasi-Static Filament PEEC Inductance/Resistance (`FastHenry2`) & Multipole-Accelerated BEM Capacitance (`FastCap2`) | `None` *(missing SPDX on fork; legacy MIT-style header)*<br>`LINK-ONLY` | **Ansys Q3D Extractor** (`DC RL` & `CG` matrices) | Package leadframes, bondwires, via barrels, and busbar partial inductance $L_{ij}(\omega)$, skin/proximity AC resistance $R(\omega)$, and Maxwell capacitance matrix $C_{ij}$. | `UNVERIFIED` |
| **PyPEEC**<br>`https://github.com/otvam/pypeec`<br>*(Python/NumPy/SciPy, 57 stars, pushed 2025-12)* | **Category 2**: 3D Quasi-Static Voxel Partial Element Equivalent Circuit (`PEEC`) with FFT-accelerated Green's tensors | `MPL-2.0`<br>`REFERENCE` | **Ansys Q3D Extractor** / **Maxwell 3D Eddy Current** | Voxelized 3D planar inductors, busbars, via arrays, and frequency-dependent current crowding $R(f), L(f)$ from PNG/STL/voxel grids. | `UNVERIFIED` |

<!-- mdformat on -->


--------------------------------------------------------------------------------

## 2. Matched-Dimensionality Cross-Check Rules

When an engineer explicitly requests an exploratory comparison involving an
open-source solver, enforce matched dimensionality and boundary parity
([sim_setup_common_spec.md](sim_setup_common_spec.md)):

1.  **3D FEM vs 3D FDTD (`Palace` / `HFSS` / `Clarity` vs `openEMS` / `CST` /
    `Meep`)**:
    -   Match conductor thickness $t$, dielectric thickness $h$, and exterior
        boundary clearance $d_{\text{air}}$.
    -   On Cartesian FDTD grids (`openEMS`, `Meep`), align conductor edges with
        Yee mesh lines and apply the one-third-two-thirds rule at dielectric
        interfaces (`gerber2ems` pattern) to avoid staircasing capacitance
        drift.
2.  **2D Cross-Section FEM (`femwell` vs `Q2d` / `PowerSI TraceCheck`)**:
    -   Match outer ground/shield bounding box padding ($\ge 10\times w$
        laterally and $\ge 5\times h$ vertically for open microstrip) and unify
        the power-current, power-voltage, or current-voltage $Z_0$ definition
        before comparing numbers.
3.  **3D Quasi-Static PEEC/BEM (`PyPEEC` / `FastHenry2` / `FastCap2` vs
    `Q3d`)**:
    -   Partial inductance $L_{ij}$ depends on the return path closure and port
        terminal plane locations; always compare loop inductance
        $L_{\text{loop}} = L_{11} + L_{22} - 2 L_{12}$ or match exact source and
        sink terminal planes.
4.  **1D Thin-Wire MoM (`python-necpp` vs 3D FEM/FIT)**:
    -   NEC-2 models round wires of radius $a$ with thin-wire kernel assumptions
        ($a \ll \Delta \ll \lambda$). When approximating a flat strip of width
        $w$ and zero thickness, use the classical equivalent radius
        $a_{\text{eq}} \approx 0.25\,w$, and never use 1D thin-wire MoM to judge
        thick PCB trace edge-current crowding.

--------------------------------------------------------------------------------

## 3. Onboarding Gate: Promoting an Open-Source Solver from `UNVERIFIED`

Before any open-source solver listed above can be used as an active execution
path or filed into `scripts/`:

1.  **Step 1 — Software & License Compliance**:
    -   Verify the upstream license against your organization's open-source
        compliance policy before installing or running any solver. Never install
        or run `AGPL-3.0` (`EXCLUDED`) software without explicit approval.
2.  **Step 2 — Canonical L1 Analytical Verification**:
    -   Execute the solver on at least one canonical Level-1 structure with a
        closed-form analytical golden (for example: coaxial line $Z_0$,
        rectangular PEC cavity $f_{110}$, or straight bar DC/AC resistance) and
        verify mesh convergence across at least 3 refinement steps.
3.  **Step 3 — De-Identified Filing per `tool_code_library.md`**:
    -   Contribute the self-contained, parametric, de-identified launcher and
        parser scripts into the appropriate lifecycle directory
        (`scripts/01_launch_session/` through `scripts/07_archive/`) following
        [tool_code_library.md](tool_code_library.md).
    -   Add a row to the owning skill's `Scripts` table recording the exact
        solver version and the benchmark that verified it, and update its status
        in Table 1 above.

