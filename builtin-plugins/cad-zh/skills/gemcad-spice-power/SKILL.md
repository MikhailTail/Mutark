---
name: gemcad-spice-power
description: >-
  Analog SPICE verification (`ngspice_run_simulation`), Buck/Boost/Buck-Boost/LDO
  power-stage sizing (`gemcad_power_and_spice_calc`), schematic-to-SPICE
  transcription, and KiCad electrical review (rails, decoupling, ESD/TVS, I2C,
  ERC/DRC). Don't use for commercial desktop PCB layout.
metadata:
  publisher: google
---

# GemCAD Analog SPICE & Power Converter Design (`gemcad-spice-power`)

Use this skill for analog circuit checks, switching & linear regulator sizing,
KiCad electrical reviews, and batch `ngspice` verification (`ngspice -b`).

> **Strict Real-Solver Rule**: Never fabricate SPICE waveforms, rise times, or
> ripple numbers. Always calculate analytical first-principles bounds via
> `dcdc_sizer` / `gemcad_power_and_spice_calc`, then verify critical circuits
> with real batch `ngspice_run_simulation` (BSD-3-Clause CLI subprocess — zero
> in-process GPL SPICE Python bindings).

## 1. Analytical First-Principles Sizing (`dcdc_sizer`)

Before launching transient SPICE runs, size and audit the stage analytically:

### A. Switching Converters (`buck`, `boost`, `buck_boost`)

-   **Duty Cycle & Timer Windows**:
    -   Buck: $D = V_{out} / (\eta V_{in})$. Check $t_{on} = D / f_{sw} \ge
        t_{on,min}$ at $V_{in,max}$ and $t_{off} = (1 - D) / f_{sw} \ge
        t_{off,min}$ at $V_{in,min}$.
    -   Boost: $D = 1 - (\eta V_{in}) / V_{out}$. Audit both $V_{in,min}$ (peak
        current & RHPZ) and $V_{in,max}$ ($t_{on,min}$).
    -   4-Switch Non-Inverting Buck-Boost: audit both boost corner
        ($V_{in,min}$) and buck corner ($V_{in,max}$).
-   **Right-Half-Plane Zero (RHPZ)** (Boost & Buck-Boost): $$f_{RHPZ} =
    \frac{R_{load}(1 - D)^2}{2\pi L}, \quad f_{c,max} \le \frac{f_{RHPZ}}{5}$$
-   **Inductor Ratings**:
    -   Size $L$ for 25–40% peak-to-peak ripple current $\Delta I_L$.
    -   Require $I_{sat} \ge 1.25 \cdot I_{peak}$ and $I_{dc} \ge 1.15 \cdot
        I_{rms}$ where $I_{rms} = \sqrt{I_{L,avg}^2 + \Delta I_L^2 / 12}$.
-   **Capacitors (`C_out`, `C_in`)**:
    -   Check **effective** MLCC capacitance under DC bias (typically 30–60% of
        nominal for X5R/X7R at rated voltage), ESR ripple ($\Delta I_L \cdot
        R_{esr}$), and load-step transient energy balance ($C_{out} \ge L \Delta
        I^2 / (2 V_{out} \Delta V)$).
    -   Verify $C_{in}$ RMS ripple current rating: $I_{Cin,rms} =
        I_{out}\sqrt{D(1-D)}$ (worst case at $D = 0.5$ for Buck).

### B. Linear LDO Regulators (`ldo`)

-   **Headroom**: Verify $V_{in,min} - V_{out} \ge V_{dropout}$ (and for NMOS
    LDOs, $V_{bias} - V_{out} \ge V_{bias,headroom}$).
-   **Thermal Junction Temperature**: $$P_{diss} = (V_{in,max} - V_{out})
    I_{out,max} + V_{in,max} I_q, \quad T_J = T_A + P_{diss} R_{\theta JA} <
    T_{J,max}$$
-   **Stability & 3-Band PSRR**: Verify $C_{out} \ge C_{out,min}$, ESR within
    the LDO stability tunnel, and output ripple attenuation across **1 kHz**,
    **100 kHz**, and **1 MHz** against the load ripple budget.

### C. Analog Subcircuits

-   **Resistor Dividers**: Audit nominal and worst-case min/max bounds across
    resistor tolerance ($\pm 0.5\%$, $\pm 1\%$) plus load-current droop through
    $R_{th} = R_{top} \parallel R_{bot}$.
-   **I2C Open-Drain Pull-Ups**: $$t_r = \ln\!\left(\frac{0.7}{0.3}\right) R_p
    C_{bus} \approx 0.8473 \, R_p C_{bus}$$ Check against 1000 ns (100 kHz
    Standard), 300 ns (400 kHz Fast), or 120 ns (1 MHz Fast-Mode Plus), and
    verify $R_p \ge (V_{DD} - V_{OL,max}) / I_{OL,min}$.
-   **RC / LC / Ferrite Rail Filters**: Check cutoff $f_0 = 1/(2\pi\sqrt{LC})$,
    damping $\zeta$, and Q-factor peaking; add a parallel RC snubber ($C_d
    \approx 4 C$, $R_d \approx \sqrt{L/C}$) whenever peaking exceeds 2 dB.

## 2. Closed-Loop `ngspice` Verification Workflow

1.  Generate a clean `.cir` deck via
    `gemcad_power_and_spice_calc(action="generate_netlist", ...)` or write a
    self-contained SPICE deck with explicit `.meas` statements (`vout_avg`,
    `vout_pp`, `t_rise_s`, `psrr_1khz`, `psrr_100khz`, `psrr_1mhz`).
2.  Run batch simulation with `ngspice_run_simulation(netlist=..., ...)`.
3.  Parse `.meas` stdout / `.raw` headers via `parse_ngspice_output(...)` and
    open waveforms interactively in
    `gemcad_viewer_open(path_or_demo=..., tab="waveforms")`.
4.  Always tag every numerical assumption (`datasheet`, `schematic`, `assumed`)
    and mark missing vendor values as `TBD` rather than guessing.

## 3. Schematic Screenshot-to-SPICE Transcription Workflow

When an engineer shares a schematic image or PDF snippet:

1.  Read the image directly with `read_file`, transcribing every component
    reference designator, value, tolerance, power rail, and net label into a
    compact netlist table.
2.  Flag illegible values or missing parasitic specs (ESR, DCR, $C_{bus}$) as
    `TBD` and state sensitivity ranges explicitly.
3.  Build a clean `.cir` netlist for the subcircuit of interest, run
    `ngspice_run_simulation`, and report simulated vs. target limits.

## 4. KiCad Electrical Design Review Checklist

When auditing a KiCad schematic/PCB (`kicad_pcb_and_drc`):

1.  **ERC & DRC**: Run `kicad-cli sch erc` and `kicad-cli pcb drc` with zero
    unresolved floating inputs, power-pin conflicts, or clearance violations.
2.  **Power Rails & Decoupling**: Check every IC supply pin has local low-ESR
    decoupling (accounting for MLCC DC-bias derating), correct bulk capacitance,
    and sufficient copper trace width for IR drop and temperature rise.
3.  **ESD / TVS Protection**: Confirm external connectors (USB-C, exposed I/O,
    power input) have TVS diodes with $V_{RWM} > V_{rail,max}$, clamping voltage
    $V_{cl} < V_{abs,max}$ of the protected IC pin, and capacitance within the
    high-speed interface budget.
4.  **Serial Buses & Level Shifting**: Verify I2C pull-up rails match both
    controller and target IO domains (no off-domain back-powering), check 7-bit
    address collisions, and verify rise time against bus speed.
5.  **High-Speed Interfaces**: Check differential pair polarity (`P`/`N`), UART
    `TX`/`RX` crossover, AC-coupling cap symmetry, and PHY `REXT` precision
    resistors.
