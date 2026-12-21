# Polar Si9000 Planning Notes (`polar_si9000.md`)

Polar Si9000e (and similar 2D impedance field solvers) is a third-party Windows
desktop application. It is **not** bundled in this package: there is no vendor
skill and no filed tool-calling code. These notes cover planning and the one
recorded license probe; the general notes below are not from a recorded run.

## 1. When to Use

-   Quick controlled-impedance checks for single-ended and differential
    microstrip, stripline, and coplanar structures.
-   A second 2D reference when correlating a 2D field solver from another
    vendor, or when checking a closed-form estimate.
-   Communicating impedance targets with a PCB fabricator, which often uses the
    same structure library.

## 2. Settings to State in Every Plan

-   Structure name from the library (coated vs uncoated microstrip, embedded,
    edge-coupled stripline, coplanar with or without ground).
-   Every dimension: trace width at top and bottom (etch trapezoid), copper
    thickness, dielectric heights, solder mask thickness and Dk.
-   Dielectric constant and the frequency it applies to.
-   Whether the result is lossless Z0 or includes frequency-dependent loss.

## 3. Known Traps (General)

-   **Wrong structure choice** (for example uncoated microstrip for a trace
    under solder mask) shifts Z0 by a few ohms, often more than the tolerance.
-   **Etch factor.** Using the drawn width for both top and bottom of the
    trapezoid overestimates width and underestimates Z0.
-   **Dk at the wrong frequency.** Laminate Dk varies with frequency; use the
    value at the frequency of interest.
-   Windows desktop application on most sites: plan remote or manual runs when
    the agent is on Linux, and capture the input and output values as text in
    the run folder.

## 4. License and Batch Capability (candidate)

Probe the license expiry and batch capability before planning a Polar run, and
record **N/A** when it is unavailable (rule:
[linux_windows_parity_and_troubleshooting.md](linux_windows_parity_and_troubleshooting.md)
Section 4.4).

-   **Evidence**: Si9000e (`Si9000FieldSolver.exe`, installed release),
    microstrip Z0 benchmark: the only license file was temporary (features
    `SI9000e` and `SI9000e_UI` ended 30-sep-2026, before the run); the tool
    exposed no batch command or COM ProgID (only file-association registry
    classes); a launch probe showed a single 1x1 window titled "Polar PCB
    Transmission Line Field Solver".
