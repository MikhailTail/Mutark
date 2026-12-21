"""Pure-Python DC-DC / LDO power sizer, analog calculators & ngspice generator.

Standalone physics engine with zero corporate or proprietary dependencies.
Generates batch-ready `ngspice` `.cir` decks and parses `.meas` stdout / `.raw`
headers for closed-loop analog & power-stage verification.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
import inspect
import math
import os
import re
import types
from typing import Any

# I2C specification 30%->70% rise-time constant: ln(0.7 / 0.3) = 0.84729786
I2C_RISE_TIME_FACTOR = math.log(0.7 / 0.3)

I2C_SPEED_LIMITS_NS: dict[str, dict[str, float]] = {
    "standard_100khz": {
        "freq_khz": 100.0,
        "t_rise_max_ns": 1000.0,
        "c_bus_max_pf": 400.0,
    },
    "fast_400khz": {
        "freq_khz": 400.0,
        "t_rise_max_ns": 300.0,
        "c_bus_max_pf": 400.0,
    },
    "fast_plus_1mhz": {
        "freq_khz": 1000.0,
        "t_rise_max_ns": 120.0,
        "c_bus_max_pf": 550.0,
    },
}


def _check_timer_window(
    duty: float,
    f_sw_hz: float,
    t_on_min_ns: float | None,
    t_off_min_ns: float | None,
    v_in: float,
    efficiency: float,
    topology: str,
) -> dict[str, Any]:
  """Audits switching IC minimum on-time and off-time windows."""
  period_ns = 1e9 / f_sw_hz
  t_on_ns = duty * period_ns
  t_off_ns = (1.0 - duty) * period_ns
  issues: list[str] = []

  d_min = (t_on_min_ns / period_ns) if t_on_min_ns else 0.0
  d_max = (1.0 - (t_off_min_ns / period_ns)) if t_off_min_ns else 1.0

  if t_on_min_ns is not None and t_on_ns < t_on_min_ns:
    issues.append(
        f"t_on ({t_on_ns:.1f} ns) < t_on_min ({t_on_min_ns:.1f} ns); pulse"
        " skipping or regulation loss likely. Lower f_sw or choose lower"
        " t_on_min IC."
    )
  if t_off_min_ns is not None and t_off_ns < t_off_min_ns:
    issues.append(
        f"t_off ({t_off_ns:.1f} ns) < t_off_min ({t_off_min_ns:.1f} ns);"
        " dropout or sub-harmonic oscillation likely."
    )

  vout_min_timer: float | None = None
  vout_max_timer: float | None = None
  if topology == "buck":
    vout_min_timer = round(d_min * v_in * efficiency, 4)
    vout_max_timer = round(d_max * v_in * efficiency, 4)
  elif topology == "boost":
    vout_min_timer = round(v_in * efficiency / max(1.0 - d_min, 1e-4), 4)
    vout_max_timer = round(v_in * efficiency / max(1.0 - d_max, 1e-4), 4)

  return {
      "period_ns": round(period_ns, 2),
      "t_on_ns": round(t_on_ns, 2),
      "t_off_ns": round(t_off_ns, 2),
      "t_on_min_ns": t_on_min_ns,
      "t_off_min_ns": t_off_min_ns,
      "vout_min_timer_v": vout_min_timer,
      "vout_max_timer_v": vout_max_timer,
      "passes_timer_window": not issues,
      "issues": issues,
  }


def size_buck_converter(
    *,
    v_in_nom: float,
    v_out: float,
    i_out_max: float,
    f_sw_khz: float = 500.0,
    v_in_min: float | None = None,
    v_in_max: float | None = None,
    efficiency: float = 0.90,
    ripple_ratio: float = 0.30,
    v_ripple_max_mv: float = 30.0,
    load_step_a: float | None = None,
    v_transient_max_mv: float = 100.0,
    inductance_uh: float | None = None,
    inductor_isat_a: float | None = None,
    inductor_idc_a: float | None = None,
    c_out_uf: float | None = None,
    c_out_esr_mohm: float = 10.0,
    t_on_min_ns: float | None = None,
    t_off_min_ns: float | None = None,
) -> dict[str, Any]:
  """Sizes and audits a synchronous/asynchronous step-down Buck converter.

  Args:
    v_in_nom: Nominal input voltage in volts.
    v_out: Target regulated output voltage in volts.
    i_out_max: Maximum continuous output load current in amperes.
    f_sw_khz: Switching frequency in kHz.
    v_in_min: Minimum input voltage in volts; when `None`, defaults to
      `v_in_nom`.
    v_in_max: Maximum input voltage in volts; when `None`, defaults to
      `v_in_nom`.
    efficiency: Estimated power conversion efficiency in `(0.5, 0.99]`.
    ripple_ratio: Target peak-to-peak inductor ripple current fraction of
      `i_out_max` used when sizing `inductance_uh`.
    v_ripple_max_mv: Maximum allowed steady-state output ripple in millivolts.
    load_step_a: Transient load-step amplitude in amperes; when `None`, defaults
      to `0.5 * i_out_max`.
    v_transient_max_mv: Maximum allowed output droop/overshoot during
      `load_step_a` in millivolts.
    inductance_uh: Candidate inductor value in microhenries to audit; when
      `None`, computes the minimum inductance from `ripple_ratio`.
    inductor_isat_a: Candidate inductor saturation current rating in amperes;
      when `None`, skips saturation margin audit and only reports recommended
      minimum `Isat`.
    inductor_idc_a: Candidate inductor RMS/thermal current rating in amperes;
      when `None`, skips thermal current audit and only reports recommended
      minimum `Idc`.
    c_out_uf: Candidate effective output capacitance in microfarads to audit;
      when `None`, uses the sized minimum capacitance.
    c_out_esr_mohm: Effective series resistance of the output capacitor bank in
      milliohms.
    t_on_min_ns: Controller minimum on-time in nanoseconds; when `None`, skips
      the minimum on-time timer window check.
    t_off_min_ns: Controller minimum off-time in nanoseconds; when `None`, skips
      the minimum off-time timer window check.

  Returns:
    Dictionary summarizing duty cycle, sized/audited inductor and capacitor
    values, RMS/peak currents, timer window compliance, and pass/warn issues.
  """
  v_min = v_in_min if v_in_min is not None else v_in_nom
  v_max = v_in_max if v_in_max is not None else v_in_nom
  if v_min <= v_out or v_out <= 0 or i_out_max <= 0 or f_sw_khz <= 0:
    raise ValueError(
        f"Buck requires v_in_min ({v_min}V) > v_out ({v_out}V) > 0, "
        "i_out_max > 0, and f_sw_khz > 0."
    )
  eta = max(0.5, min(0.99, float(efficiency)))
  f_sw_hz = f_sw_khz * 1e3
  d_nom = v_out / (v_in_nom * eta)
  d_min = v_out / (v_max * eta)
  d_max = min(0.999, v_out / (v_min * eta))

  # Worst-case inductor ripple occurs at V_in_max (minimum duty cycle).
  if inductance_uh is not None and inductance_uh > 0:
    l_h = inductance_uh * 1e-6
    l_rec_uh = round(
        (v_out * (1.0 - d_min))
        / (f_sw_hz * max(1e-6, ripple_ratio * i_out_max))
        * 1e6,
        3,
    )
  else:
    l_h = (v_out * (1.0 - d_min)) / (
        f_sw_hz * max(1e-6, ripple_ratio * i_out_max)
    )
    l_rec_uh = round(l_h * 1e6, 3)

  i_ripple_max = (v_out * (1.0 - d_min)) / (f_sw_hz * l_h)
  i_peak = i_out_max + 0.5 * i_ripple_max
  i_rms = math.sqrt(i_out_max**2 + (i_ripple_max**2) / 12.0)

  esr_ohm = c_out_esr_mohm * 1e-3
  dv_esr_v = i_ripple_max * esr_ohm
  v_rip_target_v = max(1e-4, v_ripple_max_mv * 1e-3)
  dv_cap_budget_v = max(0.25 * v_rip_target_v, v_rip_target_v - dv_esr_v)
  c_out_ripple_f = i_ripple_max / (8.0 * f_sw_hz * dv_cap_budget_v)

  di_step = load_step_a if load_step_a is not None else 0.5 * i_out_max
  dv_tr_target_v = max(1e-3, v_transient_max_mv * 1e-3)
  # Energy-balance transient sizing: C_out >= L * dI^2 / (2 * V_out * dV).
  c_out_transient_f = (l_h * (di_step**2)) / (2.0 * v_out * dv_tr_target_v)
  c_out_min_uf = round(max(c_out_ripple_f, c_out_transient_f) * 1e6, 3)

  c_out_eff_f = (
      (c_out_uf * 1e-6)
      if (c_out_uf and c_out_uf > 0)
      else max(c_out_ripple_f, c_out_transient_f)
  )
  dv_out_cap_mv = (i_ripple_max / (8.0 * f_sw_hz * c_out_eff_f)) * 1e3
  dv_out_esr_mv = dv_esr_v * 1e3
  dv_out_total_mv = dv_out_cap_mv + dv_out_esr_mv
  dv_transient_est_mv = (
      (l_h * (di_step**2)) / (2.0 * v_out * c_out_eff_f)
  ) * 1e3

  # Worst-case Cin RMS current occurs at D closest to 0.5 across [d_min, d_max]
  d_worst_cin = (
      0.5
      if (d_min <= 0.5 <= d_max)
      else (d_min if abs(d_min - 0.5) < abs(d_max - 0.5) else d_max)
  )
  i_cin_rms = i_out_max * math.sqrt(max(0.0, d_worst_cin * (1.0 - d_worst_cin)))
  c_in_min_uf = round(
      (i_out_max * d_worst_cin * (1.0 - d_worst_cin))
      / (f_sw_hz * max(0.02, 0.02 * v_min))
      * 1e6,
      3,
  )

  timer_min = _check_timer_window(
      d_min, f_sw_hz, t_on_min_ns, t_off_min_ns, v_max, eta, "buck"
  )
  timer_max = _check_timer_window(
      d_max, f_sw_hz, t_on_min_ns, t_off_min_ns, v_min, eta, "buck"
  )

  findings: list[str] = list(timer_min["issues"])
  for iss in timer_max["issues"]:
    if iss not in findings:
      findings.append(iss)
  if inductor_isat_a is not None and inductor_isat_a < i_peak * 1.2:
    findings.append(
        f"Inductor I_sat ({inductor_isat_a:.2f} A) lacks 20% margin above"
        f" I_peak ({i_peak:.2f} A; require >= {i_peak * 1.2:.2f} A)."
    )
  if inductor_idc_a is not None and inductor_idc_a < i_rms * 1.1:
    findings.append(
        f"Inductor I_dc ({inductor_idc_a:.2f} A) lacks 10% thermal margin above"
        f" I_rms ({i_rms:.2f} A)."
    )
  if dv_out_total_mv > v_ripple_max_mv * 1.05:
    findings.append(
        f"Output ripple ({dv_out_total_mv:.2f} mVpp) exceeds target"
        f" ({v_ripple_max_mv:.2f} mVpp); increase C_out or lower ESR."
    )

  return {
      "ok": True,
      "topology": "buck",
      "passed": not findings,
      "duty_cycle": {
          "d_min": round(d_min, 4),
          "d_nom": round(d_nom, 4),
          "d_max": round(d_max, 4),
      },
      "timer_window_at_vin_max": timer_min,
      "timer_window_at_vin_min": timer_max,
      "inductor": {
          "used_uh": round(l_h * 1e6, 3),
          "recommended_uh": l_rec_uh,
          "i_ripple_pp_a": round(i_ripple_max, 4),
          "i_peak_a": round(i_peak, 4),
          "i_rms_a": round(i_rms, 4),
          "min_isat_recommended_a": round(i_peak * 1.25, 3),
          "min_idc_recommended_a": round(i_rms * 1.15, 3),
          "isat_margin_ratio": (
              round(inductor_isat_a / i_peak, 3) if inductor_isat_a else None
          ),
      },
      "output_capacitor": {
          "used_uf": round(c_out_eff_f * 1e6, 3),
          "min_recommended_uf": c_out_min_uf,
          "ripple_cap_mvpp": round(dv_out_cap_mv, 3),
          "ripple_esr_mvpp": round(dv_out_esr_mv, 3),
          "ripple_total_mvpp": round(dv_out_total_mv, 3),
          "load_step_a": round(di_step, 3),
          "transient_droop_est_mv": round(dv_transient_est_mv, 3),
      },
      "input_capacitor": {
          "i_cin_rms_a": round(i_cin_rms, 4),
          "min_recommended_uf": c_in_min_uf,
      },
      "findings": findings,
  }


def size_boost_converter(
    *,
    v_in_nom: float,
    v_out: float,
    i_out_max: float,
    f_sw_khz: float = 500.0,
    v_in_min: float | None = None,
    v_in_max: float | None = None,
    efficiency: float = 0.88,
    ripple_ratio: float = 0.30,
    v_ripple_max_mv: float = 50.0,
    inductance_uh: float | None = None,
    inductor_isat_a: float | None = None,
    inductor_idc_a: float | None = None,
    c_out_uf: float | None = None,
    c_out_esr_mohm: float = 15.0,
    t_on_min_ns: float | None = None,
    t_off_min_ns: float | None = None,
) -> dict[str, Any]:
  """Sizes and audits a step-up Boost converter including RHPZ loop limit."""
  v_min = v_in_min if v_in_min is not None else v_in_nom
  v_max = v_in_max if v_in_max is not None else v_in_nom
  if v_out <= v_max or v_min <= 0 or i_out_max <= 0 or f_sw_khz <= 0:
    raise ValueError(
        f"Boost requires v_out ({v_out}V) > v_in_max ({v_max}V) > 0, "
        "i_out_max > 0, and f_sw_khz > 0."
    )
  eta = max(0.5, min(0.99, float(efficiency)))
  f_sw_hz = f_sw_khz * 1e3
  d_nom = 1.0 - (v_in_nom * eta) / v_out
  d_max = 1.0 - (v_min * eta) / v_out
  d_min = max(0.01, 1.0 - (v_max * eta) / v_out)

  i_l_avg_max = i_out_max / max(1e-4, eta * (1.0 - d_max))
  if inductance_uh is not None and inductance_uh > 0:
    l_h = inductance_uh * 1e-6
    l_rec_uh = round(
        (v_min * d_max)
        / (f_sw_hz * max(1e-6, ripple_ratio * i_l_avg_max))
        * 1e6,
        3,
    )
  else:
    l_h = (v_min * d_max) / (f_sw_hz * max(1e-6, ripple_ratio * i_l_avg_max))
    l_rec_uh = round(l_h * 1e6, 3)

  i_ripple = (v_min * d_max) / (f_sw_hz * l_h)
  i_peak = i_l_avg_max + 0.5 * i_ripple
  i_rms = math.sqrt(i_l_avg_max**2 + (i_ripple**2) / 12.0)

  # Worst-case Right-Half-Plane Zero occurs at V_in_min (max duty) and full load
  r_load = v_out / i_out_max
  f_rhpz_hz = (r_load * ((1.0 - d_max) ** 2)) / (2.0 * math.pi * l_h)
  f_crossover_max_hz = f_rhpz_hz / 5.0

  esr_ohm = c_out_esr_mohm * 1e-3
  v_rip_target_v = max(1e-4, v_ripple_max_mv * 1e-3)
  c_out_min_f = (i_out_max * d_max) / (
      f_sw_hz * max(0.25 * v_rip_target_v, v_rip_target_v)
  )
  c_out_eff_f = (
      (c_out_uf * 1e-6) if (c_out_uf and c_out_uf > 0) else c_out_min_f
  )
  dv_out_cap_mv = (i_out_max * d_max) / (f_sw_hz * c_out_eff_f) * 1e3
  dv_out_esr_mv = i_peak * esr_ohm * 1e3
  dv_out_total_mv = dv_out_cap_mv + dv_out_esr_mv
  i_cin_rms = i_ripple / math.sqrt(12.0)

  timer_min = _check_timer_window(
      d_min, f_sw_hz, t_on_min_ns, t_off_min_ns, v_max, eta, "boost"
  )
  timer_max = _check_timer_window(
      d_max, f_sw_hz, t_on_min_ns, t_off_min_ns, v_min, eta, "boost"
  )

  findings: list[str] = list(timer_min["issues"])
  for iss in timer_max["issues"]:
    if iss not in findings:
      findings.append(iss)
  if inductor_isat_a is not None and inductor_isat_a < i_peak * 1.2:
    findings.append(
        f"Inductor I_sat ({inductor_isat_a:.2f} A) lacks 20% margin above"
        f" I_peak ({i_peak:.2f} A)."
    )
  if inductor_idc_a is not None and inductor_idc_a < i_rms * 1.1:
    findings.append(
        f"Inductor I_dc ({inductor_idc_a:.2f} A) lacks 10% margin above"
        f" I_rms ({i_rms:.2f} A)."
    )
  if f_rhpz_hz < 5.0 * (f_sw_hz / 50.0):
    findings.append(
        f"Low RHPZ frequency ({f_rhpz_hz/1e3:.2f} kHz); keep loop crossover <="
        f" {f_crossover_max_hz/1e3:.2f} kHz or reduce L."
    )

  return {
      "ok": True,
      "topology": "boost",
      "passed": not findings,
      "duty_cycle": {
          "d_min": round(d_min, 4),
          "d_nom": round(d_nom, 4),
          "d_max": round(d_max, 4),
      },
      "timer_window_at_vin_max": timer_min,
      "timer_window_at_vin_min": timer_max,
      "rhpz": {
          "f_rhpz_khz": round(f_rhpz_hz / 1e3, 3),
          "max_recommended_crossover_khz": round(f_crossover_max_hz / 1e3, 3),
      },
      "inductor": {
          "used_uh": round(l_h * 1e6, 3),
          "recommended_uh": l_rec_uh,
          "i_l_avg_max_a": round(i_l_avg_max, 4),
          "i_ripple_pp_a": round(i_ripple, 4),
          "i_peak_a": round(i_peak, 4),
          "i_rms_a": round(i_rms, 4),
          "min_isat_recommended_a": round(i_peak * 1.25, 3),
          "min_idc_recommended_a": round(i_rms * 1.15, 3),
      },
      "output_capacitor": {
          "used_uf": round(c_out_eff_f * 1e6, 3),
          "min_recommended_uf": round(c_out_min_f * 1e6, 3),
          "ripple_cap_mvpp": round(dv_out_cap_mv, 3),
          "ripple_esr_mvpp": round(dv_out_esr_mv, 3),
          "ripple_total_mvpp": round(dv_out_total_mv, 3),
      },
      "input_capacitor": {
          "i_cin_rms_a": round(i_cin_rms, 4),
      },
      "findings": findings,
  }


def size_buck_boost_4switch(
    *,
    v_in_min: float,
    v_in_max: float,
    v_out: float,
    i_out_max: float,
    f_sw_khz: float = 400.0,
    efficiency: float = 0.90,
    ripple_ratio: float = 0.30,
    v_ripple_max_mv: float = 50.0,
    inductance_uh: float | None = None,
    inductor_isat_a: float | None = None,
    inductor_idc_a: float | None = None,
    c_out_uf: float | None = None,
    c_out_esr_mohm: float = 10.0,
    t_on_min_ns: float | None = None,
    t_off_min_ns: float | None = None,
) -> dict[str, Any]:
  """Sizes a 4-Switch Non-Inverting Buck-Boost across boost & buck corners."""
  if v_in_min <= 0 or v_in_max < v_in_min or v_out <= 0 or i_out_max <= 0:
    raise ValueError("Invalid voltage/current bounds for 4-switch buck-boost.")
  eta = max(0.5, min(0.99, float(efficiency)))
  f_sw_hz = f_sw_khz * 1e3

  # Boost corner at V_in_min (if V_in_min < V_out)
  d_boost = (
      max(0.0, 1.0 - (v_in_min * eta) / v_out) if v_in_min < v_out else 0.0
  )
  i_l_boost_avg = (
      i_out_max / max(1e-4, eta * (1.0 - d_boost)) if d_boost > 0 else i_out_max
  )
  l_boost_h = (
      (v_in_min * d_boost) / (f_sw_hz * max(1e-6, ripple_ratio * i_l_boost_avg))
      if d_boost > 0
      else 0.0
  )

  # Buck corner at V_in_max (if V_in_max > V_out)
  d_buck = min(0.99, v_out / (v_in_max * eta)) if v_in_max > v_out else 0.99
  l_buck_h = (
      (v_out * (1.0 - d_buck)) / (f_sw_hz * max(1e-6, ripple_ratio * i_out_max))
      if v_in_max > v_out
      else 0.0
  )

  l_rec_h = max(l_boost_h, l_buck_h, 1e-6)
  l_h = (
      (inductance_uh * 1e-6)
      if (inductance_uh and inductance_uh > 0)
      else l_rec_h
  )

  i_rip_boost = (v_in_min * d_boost) / (f_sw_hz * l_h) if d_boost > 0 else 0.0
  i_rip_buck = (
      (v_out * (1.0 - d_buck)) / (f_sw_hz * l_h) if v_in_max > v_out else 0.0
  )
  i_peak = max(i_l_boost_avg + 0.5 * i_rip_boost, i_out_max + 0.5 * i_rip_buck)
  i_rms = max(
      math.sqrt(i_l_boost_avg**2 + (i_rip_boost**2) / 12.0),
      math.sqrt(i_out_max**2 + (i_rip_buck**2) / 12.0),
  )

  r_load = v_out / i_out_max
  f_rhpz_hz = (
      (r_load * ((1.0 - d_boost) ** 2)) / (2.0 * math.pi * l_h)
      if d_boost > 0
      else None
  )

  v_rip_v = max(1e-4, v_ripple_max_mv * 1e-3)
  c_out_boost_f = (
      (i_out_max * d_boost) / (f_sw_hz * v_rip_v) if d_boost > 0 else 0.0
  )
  c_out_buck_f = (
      i_rip_buck / (8.0 * f_sw_hz * v_rip_v) if i_rip_buck > 0 else 0.0
  )
  c_out_min_f = max(c_out_boost_f, c_out_buck_f, 1e-6)
  c_out_eff_f = (
      (c_out_uf * 1e-6) if (c_out_uf and c_out_uf > 0) else c_out_min_f
  )
  dv_cap_mv = max(
      (i_out_max * d_boost) / (f_sw_hz * c_out_eff_f) * 1e3,
      i_rip_buck / (8.0 * f_sw_hz * c_out_eff_f) * 1e3,
  )
  dv_esr_mv = (
      max(i_peak if d_boost > 0 else 0.0, i_rip_buck)
      * (c_out_esr_mohm * 1e-3)
      * 1e3
  )
  i_cin_rms = max(
      i_out_max * math.sqrt(max(0.0, d_buck * (1.0 - d_buck))),
      i_rip_boost / math.sqrt(12.0),
  )

  findings: list[str] = []
  if d_buck > 0 and t_on_min_ns is not None:
    t_on_buck_ns = d_buck * (1e9 / f_sw_hz)
    if t_on_buck_ns < t_on_min_ns:
      findings.append(
          f"Buck-corner t_on ({t_on_buck_ns:.1f} ns) < t_on_min"
          f" ({t_on_min_ns:.1f} ns)."
      )
  if d_boost > 0 and t_off_min_ns is not None:
    t_off_boost_ns = (1.0 - d_boost) * (1e9 / f_sw_hz)
    if t_off_boost_ns < t_off_min_ns:
      findings.append(
          f"Boost-corner t_off ({t_off_boost_ns:.1f} ns) < t_off_min"
          f" ({t_off_min_ns:.1f} ns)."
      )
  if inductor_isat_a is not None and inductor_isat_a < i_peak * 1.2:
    findings.append(
        f"Inductor I_sat ({inductor_isat_a:.2f} A) lacks 20% margin above"
        f" worst-case boost I_peak ({i_peak:.2f} A)."
    )
  if inductor_idc_a is not None and inductor_idc_a < i_rms * 1.1:
    findings.append(
        f"Inductor I_dc ({inductor_idc_a:.2f} A) lacks 10% margin above"
        f" I_rms ({i_rms:.2f} A)."
    )

  return {
      "ok": True,
      "topology": "buck_boost_4switch",
      "passed": not findings,
      "operating_corners": {
          "boost_duty_at_vin_min": round(d_boost, 4),
          "buck_duty_at_vin_max": round(d_buck, 4),
      },
      "rhpz": {
          "f_rhpz_khz": round(f_rhpz_hz / 1e3, 3) if f_rhpz_hz else None,
          "max_recommended_crossover_khz": (
              round(f_rhpz_hz / 5e3, 3) if f_rhpz_hz else None
          ),
      },
      "inductor": {
          "used_uh": round(l_h * 1e6, 3),
          "recommended_uh": round(l_rec_h * 1e6, 3),
          "i_peak_a": round(i_peak, 4),
          "i_rms_a": round(i_rms, 4),
          "min_isat_recommended_a": round(i_peak * 1.25, 3),
          "min_idc_recommended_a": round(i_rms * 1.15, 3),
      },
      "output_capacitor": {
          "used_uf": round(c_out_eff_f * 1e6, 3),
          "min_recommended_uf": round(c_out_min_f * 1e6, 3),
          "ripple_cap_mvpp": round(dv_cap_mv, 3),
          "ripple_esr_mvpp": round(dv_esr_mv, 3),
          "ripple_total_mvpp": round(dv_cap_mv + dv_esr_mv, 3),
      },
      "input_capacitor": {
          "i_cin_rms_a": round(i_cin_rms, 4),
      },
      "findings": findings,
  }


def size_ldo_regulator(
    *,
    v_in_nom: float,
    v_out: float,
    i_out_max: float,
    v_in_min: float | None = None,
    v_in_max: float | None = None,
    v_dropout_v: float = 0.25,
    i_q_ma: float = 0.1,
    r_theta_ja_c_per_w: float = 65.0,
    t_ambient_c: float = 40.0,
    t_j_max_c: float = 125.0,
    v_bias_v: float | None = None,
    v_bias_headroom_min_v: float = 1.5,
    c_out_uf: float = 4.7,
    c_out_min_uf: float = 1.0,
    c_out_esr_ohm: float = 0.02,
    esr_min_ohm: float = 0.0,
    esr_max_ohm: float = 0.5,
    vin_ripple_mvpp: float = 50.0,
    max_vout_ripple_mvpp: float = 5.0,
    psrr_db_1khz: float = 65.0,
    psrr_db_100khz: float = 45.0,
    psrr_db_1mhz: float = 25.0,
) -> dict[str, Any]:
  """Audits linear LDO dropout, NMOS bias, thermal Tj, Cout/ESR & 3-band PSRR."""
  v_min = v_in_min if v_in_min is not None else v_in_nom
  v_max = v_in_max if v_in_max is not None else v_in_nom
  if v_out <= 0 or i_out_max <= 0:
    raise ValueError("LDO requires v_out > 0 and i_out_max > 0.")

  headroom_v = v_min - v_out
  dropout_margin_v = headroom_v - v_dropout_v
  p_diss_w = max(0.0, (v_max - v_out) * i_out_max) + v_max * (i_q_ma * 1e-3)
  t_j_c = t_ambient_c + p_diss_w * r_theta_ja_c_per_w
  thermal_margin_c = t_j_max_c - t_j_c

  psrr_bands: dict[str, dict[str, Any]] = {}
  findings: list[str] = []
  for label, psrr_db in (
      ("1kHz", psrr_db_1khz),
      ("100kHz", psrr_db_100khz),
      ("1MHz", psrr_db_1mhz),
  ):
    atten = 10.0 ** (psrr_db / 20.0)
    vout_rip_mv = vin_ripple_mvpp / atten
    band_ok = vout_rip_mv <= max_vout_ripple_mvpp
    psrr_bands[label] = {
        "psrr_db": round(psrr_db, 2),
        "vin_ripple_mvpp": round(vin_ripple_mvpp, 3),
        "vout_ripple_mvpp": round(vout_rip_mv, 4),
        "passes": band_ok,
    }
    if not band_ok:
      findings.append(
          f"3-Band PSRR {label}: output ripple {vout_rip_mv:.3f} mVpp exceeds"
          f" limit {max_vout_ripple_mvpp:.3f} mVpp (PSRR={psrr_db:.1f} dB)."
      )

  if dropout_margin_v < 0.0:
    findings.append(
        f"Dropout failure: V_in_min - V_out ({headroom_v:.3f} V) <"
        f" V_dropout ({v_dropout_v:.3f} V)."
    )
  if v_bias_v is not None and (v_bias_v - v_out) < v_bias_headroom_min_v:
    findings.append(
        f"NMOS LDO V_bias headroom ({v_bias_v - v_out:.3f} V) <"
        f" required {v_bias_headroom_min_v:.3f} V."
    )
  if thermal_margin_c < 0.0:
    findings.append(
        f"Thermal violation: T_J ({t_j_c:.1f} C) exceeds T_J_max"
        f" ({t_j_max_c:.1f} C) at P_diss={p_diss_w:.3f} W."
    )
  if c_out_uf < c_out_min_uf:
    findings.append(
        f"Output capacitance ({c_out_uf} uF) below LDO stability minimum"
        f" ({c_out_min_uf} uF)."
    )
  if not (esr_min_ohm <= c_out_esr_ohm <= esr_max_ohm):
    findings.append(
        f"C_out ESR ({c_out_esr_ohm} ohm) outside LDO stability tunnel"
        f" [{esr_min_ohm}, {esr_max_ohm}] ohm."
    )

  return {
      "ok": True,
      "topology": "ldo",
      "passed": not findings,
      "dropout": {
          "headroom_v": round(headroom_v, 4),
          "v_dropout_v": round(v_dropout_v, 4),
          "margin_v": round(dropout_margin_v, 4),
          "passes": dropout_margin_v >= 0.0,
      },
      "thermal": {
          "p_diss_w": round(p_diss_w, 4),
          "t_ambient_c": round(t_ambient_c, 2),
          "r_theta_ja_c_per_w": round(r_theta_ja_c_per_w, 2),
          "t_j_c": round(t_j_c, 2),
          "t_j_max_c": round(t_j_max_c, 2),
          "thermal_margin_c": round(thermal_margin_c, 2),
          "passes": thermal_margin_c >= 0.0,
      },
      "stability": {
          "c_out_uf": c_out_uf,
          "c_out_min_uf": c_out_min_uf,
          "c_out_esr_ohm": c_out_esr_ohm,
          "esr_window_ohm": [esr_min_ohm, esr_max_ohm],
      },
      "psrr_3band": psrr_bands,
      "findings": findings,
  }


def calc_resistor_divider(
    *,
    v_in: float,
    r_top_ohm: float,
    r_bot_ohm: float,
    tol_pct: float = 1.0,
    i_load_ua: float = 0.0,
) -> dict[str, Any]:
  """Calculates resistor divider nominal & worst-case tolerance output bounds."""
  if r_top_ohm <= 0 or r_bot_ohm <= 0:
    raise ValueError("r_top_ohm and r_bot_ohm must be positive.")
  t = abs(tol_pct) / 100.0
  r_th = (r_top_ohm * r_bot_ohm) / (r_top_ohm + r_bot_ohm)
  v_load_drop = (i_load_ua * 1e-6) * r_th
  v_nom = v_in * (r_bot_ohm / (r_top_ohm + r_bot_ohm)) - v_load_drop

  r_top_max, r_top_min = r_top_ohm * (1.0 + t), r_top_ohm * (1.0 - t)
  r_bot_max, r_bot_min = r_bot_ohm * (1.0 + t), r_bot_ohm * (1.0 - t)
  v_min = v_in * (r_bot_min / (r_top_max + r_bot_min)) - v_load_drop
  v_max = v_in * (r_bot_max / (r_top_min + r_bot_max)) - v_load_drop
  i_q_ua = (v_in / (r_top_ohm + r_bot_ohm)) * 1e6

  return {
      "ok": True,
      "v_out_nom_v": round(v_nom, 6),
      "v_out_min_v": round(v_min, 6),
      "v_out_max_v": round(v_max, 6),
      "worst_case_error_pct": round(
          max(abs(v_max - v_nom), abs(v_nom - v_min))
          / max(abs(v_nom), 1e-9)
          * 100.0,
          4,
      ),
      "thevenin_r_ohm": round(r_th, 3),
      "quiescent_current_ua": round(i_q_ua, 3),
      "load_drop_mv": round(v_load_drop * 1e3, 4),
  }


def calc_i2c_pullup(
    *,
    r_pullup_ohm: float,
    c_bus_pf: float,
    v_dd: float = 3.3,
    speed_mode: str = "fast_400khz",
    v_ol_max_v: float = 0.4,
    i_ol_min_ma: float = 3.0,
) -> dict[str, Any]:
  """Checks I2C open-drain pull-up rise time (`t_r = 0.8473 * Rp * Cbus`) & Vol."""
  if r_pullup_ohm <= 0 or c_bus_pf <= 0 or v_dd <= v_ol_max_v:
    raise ValueError("Invalid I2C pull-up parameters.")
  mode_key = speed_mode.strip().lower()
  if mode_key not in I2C_SPEED_LIMITS_NS:
    raise ValueError(
        f"Unknown speed_mode {speed_mode!r}; expected one of"
        f" {sorted(I2C_SPEED_LIMITS_NS)}."
    )
  spec = I2C_SPEED_LIMITS_NS[mode_key]
  t_rise_ns = I2C_RISE_TIME_FACTOR * r_pullup_ohm * (c_bus_pf * 1e-12) * 1e9
  r_p_min_ohm = (v_dd - v_ol_max_v) / max(1e-6, i_ol_min_ma * 1e-3)
  r_p_max_ohm = (spec["t_rise_max_ns"] * 1e-9) / (
      I2C_RISE_TIME_FACTOR * (c_bus_pf * 1e-12)
  )

  findings: list[str] = []
  if t_rise_ns > spec["t_rise_max_ns"]:
    findings.append(
        f"Rise time {t_rise_ns:.1f} ns exceeds {mode_key} limit"
        f" {spec['t_rise_max_ns']:.1f} ns; lower R_p <= {r_p_max_ohm:.0f} ohm."
    )
  if r_pullup_ohm < r_p_min_ohm:
    findings.append(
        f"R_p ({r_pullup_ohm:.0f} ohm) below Vol sink minimum"
        f" ({r_p_min_ohm:.0f} ohm); sink current exceeds {i_ol_min_ma} mA."
    )
  if c_bus_pf > spec["c_bus_max_pf"]:
    findings.append(
        f"Bus capacitance ({c_bus_pf:.1f} pF) exceeds {mode_key} spec limit"
        f" ({spec['c_bus_max_pf']:.1f} pF)."
    )

  return {
      "ok": True,
      "speed_mode": mode_key,
      "passed": not findings,
      "t_rise_ns": round(t_rise_ns, 3),
      "t_rise_limit_ns": spec["t_rise_max_ns"],
      "r_pullup_min_ohm": round(r_p_min_ohm, 2),
      "r_pullup_max_ohm": round(r_p_max_ohm, 2),
      "sink_current_ma": round(((v_dd - v_ol_max_v) / r_pullup_ohm) * 1e3, 3),
      "findings": findings,
  }


def calc_rail_filter(
    *,
    r_ohm: float,
    c_uf: float,
    l_uh: float = 0.0,
    esr_ohm: float = 0.0,
    r_load_ohm: float = 10.0,
    i_load_a: float = 0.1,
) -> dict[str, Any]:
  """Analyzes RC or LC/ferrite-bead power rail filter corner, Q-factor & peaking."""
  if c_uf <= 0 or r_load_ohm <= 0:
    raise ValueError("c_uf and r_load_ohm must be positive.")
  c_f = c_uf * 1e-6
  dc_droop_mv = (r_ohm * i_load_a) * 1e3

  if l_uh > 0.0:
    l_h = l_uh * 1e-6
    f_0_hz = 1.0 / (2.0 * math.pi * math.sqrt(l_h * c_f))
    z_0 = math.sqrt(l_h / c_f)
    r_series = max(1e-6, r_ohm + esr_ohm)
    # Combined series + parallel load damping ratio
    zeta = 0.5 * (r_series / z_0 + z_0 / r_load_ohm)
    q_factor = 1.0 / max(2.0 * zeta, 1e-9)
    if zeta < 1.0 / math.sqrt(2.0):
      mag_peak = 1.0 / (2.0 * zeta * math.sqrt(max(1e-12, 1.0 - zeta**2)))
      peaking_db = 20.0 * math.log10(max(1.0, mag_peak))
    else:
      peaking_db = 0.0
    if peaking_db > 2.0:
      warning = (
          f"Underdamped LC/ferrite resonance (Q={q_factor:.2f}, peaking="
          f"{peaking_db:.2f} dB). Add parallel RC snubber (C_d=4*C, R_d~Z0="
          f"{z_0:.2f} ohm)."
      )
    else:
      warning = ""
    return {
        "ok": True,
        "filter_type": "lc_or_ferrite",
        "f_cutoff_hz": round(f_0_hz, 3),
        "characteristic_z0_ohm": round(z_0, 4),
        "damping_ratio_zeta": round(zeta, 4),
        "q_factor": round(q_factor, 4),
        "peaking_db": round(peaking_db, 3),
        "dc_droop_mv": round(dc_droop_mv, 3),
        "underdamped_warning": warning,
    }

  if r_ohm <= 0:
    raise ValueError("RC filter requires r_ohm > 0 when l_uh == 0.")
  r_eff = (r_ohm * r_load_ohm) / (r_ohm + r_load_ohm)
  f_c_hz = 1.0 / (2.0 * math.pi * r_eff * c_f)
  return {
      "ok": True,
      "filter_type": "rc",
      "f_cutoff_hz": round(f_c_hz, 3),
      "q_factor": 0.5,
      "peaking_db": 0.0,
      "dc_droop_mv": round(dc_droop_mv, 3),
      "underdamped_warning": "",
  }


def _param_float(params: Mapping[str, Any], key: str, default: float) -> float:
  """Returns `float(params[key])`, falling back to `default` if absent/None."""
  val = params.get(key)
  return float(default if val is None else val)


def generate_ngspice_netlist(
    circuit_type: str,
    params: Mapping[str, Any],
) -> str:
  """Generates a batch-ready `ngspice -b` `.cir` netlist for real simulation."""
  ct = circuit_type.strip().lower()
  if ct == "resistor_divider":
    vin = _param_float(params, "v_in", 3.3)
    r_top = _param_float(params, "r_top_ohm", 10000.0)
    r_bot = _param_float(params, "r_bot_ohm", 10000.0)
    return (
        "* GemCAD Resistor Divider DC Operating Point\n"
        f"Vin in 0 DC {vin:.6g}\n"
        f"Rtop in out {r_top:.6g}\n"
        f"Rbot out 0 {r_bot:.6g}\n"
        ".op\n"
        ".control\n"
        "op\n"
        "print v(out)\n"
        ".endc\n"
        ".end\n"
    )

  if ct == "i2c_pullup":
    vdd = _param_float(params, "v_dd", 3.3)
    rp = _param_float(params, "r_pullup_ohm", 2200.0)
    cbus_pf = _param_float(params, "c_bus_pf", 100.0)
    t_end_ns = max(500.0, 6.0 * rp * cbus_pf * 1e-3)
    v30 = 0.3 * vdd
    v70 = 0.7 * vdd
    return (
        "* GemCAD I2C Open-Drain Pull-Up Rise Time Verification\nVdd vdd 0 DC"
        f" {vdd:.6g}\nRp vdd sda {rp:.6g}\nCbus sda 0 {cbus_pf:.6g}p\nVctrl"
        " ctrl 0 PULSE(5 0 20n 2n 2n 10u 20u)\nSdrv sda 0 ctrl 0 SWMOD\n.model"
        f" SWMOD SW(Ron=10 Roff=10Meg Vt=2.5)\n.tran 1n {t_end_ns:.1f}n\n.meas"
        f" tran t_rise_s TRIG v(sda) VAL={v30:.4f} RISE=1 TARG v(sda)"
        f" VAL={v70:.4f} RISE=1\n.end\n"
    )

  if ct == "rail_filter":
    r_val = max(1e-3, _param_float(params, "r_ohm", 0.1))
    l_uh = _param_float(params, "l_uh", 0.0)
    c_uf = _param_float(params, "c_uf", 10.0)
    esr = max(1e-4, _param_float(params, "esr_ohm", 0.01))
    r_load = _param_float(params, "r_load_ohm", 10.0)
    l_line = (
        f"Lfilt n1 out {l_uh:.6g}u\n" if l_uh > 0 else "Vshort n1 out DC 0\n"
    )
    return (
        "* GemCAD Power Rail Filter AC Sweep\n"
        "Vin in 0 DC 0 AC 1\n"
        f"Rser in n1 {r_val:.6g}\n"
        + l_line
        + f"Resr out cap_n {esr:.6g}\n"
        f"Cfilt cap_n 0 {c_uf:.6g}u\n"
        f"Rload out 0 {r_load:.6g}\n"
        ".ac dec 40 10 100Meg\n"
        ".meas ac peak_db MAX vdb(out)\n"
        ".meas ac f_3db WHEN vdb(out)=-3 FALL=1\n"
        ".end\n"
    )

  if ct == "ldo_psrr":
    v_in = _param_float(params, "v_in_nom", 5.0)
    v_out = _param_float(params, "v_out", 3.3)
    r_load = v_out / max(1e-4, _param_float(params, "i_out_max", 0.2))
    c_out = _param_float(params, "c_out_uf", 4.7)
    esr = max(1e-4, _param_float(params, "c_out_esr_ohm", 0.02))
    p1k = _param_float(params, "psrr_db_1khz", 65.0)
    p100k = _param_float(params, "psrr_db_100khz", 45.0)
    # First-order behavioral PSRR transfer model matching 1kHz & 100kHz poles
    g_dc = 10.0 ** (-p1k / 20.0)
    f_zero = 1000.0 * max(1.5, 10.0 ** ((p1k - p100k) / 20.0))
    c_psrr = 1.0 / (2.0 * math.pi * 1000.0 * f_zero)
    return (
        "* GemCAD LDO 3-Band AC PSRR Verification (1kHz / 100kHz / 1MHz)\n"
        f"Vin in 0 DC {v_in:.4f} AC 1\n"
        f"Epass out_int 0 VALUE = '{{ {v_out:.4f} + {g_dc:.6e}*v(in) }}'\n"
        "Rpsrr in psrr_n 1k\n"
        f"Cpsrr in psrr_n {c_psrr:.6e}\n"
        "Rpsrr_g psrr_n 0 1k\n"
        "Rser out_int out 0.05\n"
        f"Resr out c_node {esr:.6g}\n"
        f"Cout c_node 0 {c_out:.6g}u\n"
        f"Rload out 0 {r_load:.4f}\n"
        ".ac dec 30 100 10Meg\n"
        ".meas ac psrr_1khz FIND vdb(out) AT=1k\n"
        ".meas ac psrr_100khz FIND vdb(out) AT=100k\n"
        ".meas ac psrr_1mhz FIND vdb(out) AT=1Meg\n"
        ".end\n"
    )

  if ct in ("buck", "boost"):
    v_in = _param_float(params, "v_in_nom", 12.0 if ct == "buck" else 3.3)
    v_out = _param_float(params, "v_out", 3.3 if ct == "buck" else 5.0)
    i_out = _param_float(params, "i_out_max", 1.0)
    f_sw_khz = _param_float(params, "f_sw_khz", 500.0)
    l_uh = _param_float(params, "inductance_uh", 4.7)
    c_uf = _param_float(params, "c_out_uf", 22.0)
    esr = _param_float(params, "c_out_esr_mohm", 10.0) * 1e-3
    r_load = v_out / max(1e-4, i_out)
    t_per_us = 1000.0 / f_sw_khz
    duty = (
        min(0.95, max(0.05, v_out / max(v_in, 1e-3)))
        if ct == "buck"
        else min(0.90, max(0.05, 1.0 - v_in / max(v_out, 1e-3)))
    )
    t_on_us = duty * t_per_us
    t_stop_us = max(200.0, 120.0 * t_per_us)
    t_meas_start = t_stop_us * 0.75
    if ct == "buck":
      return (
          "* GemCAD Synchronous Buck Converter Transient Verification\nVin in"
          f" 0 DC {v_in:.4f}\nVpwm sw 0 PULSE(0 {v_in:.4f} 0 10n 10n"
          f" {t_on_us:.4f}u {t_per_us:.4f}u)\nL1 sw lx {l_uh:.4f}u\nRdcr lx out"
          f" 0.03\nResr out c_n {max(1e-4, esr):.6g}\nCout c_n 0 {c_uf:.4f}u"
          f" IC={v_out:.4f}\nRload out 0 {r_load:.4f}\n.tran"
          f" {t_per_us/20.0:.4f}u {t_stop_us:.2f}u UIC\n.meas tran vout_avg AVG"
          f" v(out) FROM={t_meas_start:.2f}u TO={t_stop_us:.2f}u\n.meas tran"
          f" vout_pp PP v(out) FROM={t_meas_start:.2f}u"
          f" TO={t_stop_us:.2f}u\n.meas tran il_peak MAX i(L1)"
          f" FROM={t_meas_start:.2f}u TO={t_stop_us:.2f}u\n.end\n"
      )
    return (
        "* GemCAD Boost Converter Switched Transient Verification\nVin in 0 DC"
        f" {v_in:.4f}\nL1 in sw {l_uh:.4f}u\nVgate gate 0 PULSE(0 5 0 10n 10n"
        f" {t_on_us:.4f}u {t_per_us:.4f}u)\nSsw sw 0 gate 0 SWMOD\n.model SWMOD"
        " SW(Ron=0.05 Roff=1Meg Vt=2.5)\nDout sw out DMOD\n.model DMOD"
        f" D(Vfwd=0.3 Ron=0.05)\nResr out c_n {max(1e-4, esr):.6g}\nCout c_n 0"
        f" {c_uf:.4f}u IC={v_out:.4f}\nRload out 0 {r_load:.4f}\n.tran"
        f" {t_per_us/20.0:.4f}u {t_stop_us:.2f}u UIC\n.meas tran vout_avg AVG"
        f" v(out) FROM={t_meas_start:.2f}u TO={t_stop_us:.2f}u\n.meas tran"
        f" vout_pp PP v(out) FROM={t_meas_start:.2f}u"
        f" TO={t_stop_us:.2f}u\n.end\n"
    )

  raise ValueError(
      f"Unsupported circuit_type {circuit_type!r}; expected one of 'buck',"
      " 'boost', 'ldo_psrr', 'resistor_divider', 'i2c_pullup', 'rail_filter'."
  )


_MEAS_LINE_RE = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([+-]?(?:\d+\.?\d*|\.\d+)(?:[eEdD][+-]?\d+)?)"
)


def parse_ngspice_output(
    stdout_text: str = "",
    raw_path: str = "",
) -> dict[str, Any]:
  """Parses `ngspice` `.meas` stdout metrics and optional `.raw` header metadata."""
  measurements: dict[str, float] = {}
  warnings: list[str] = []
  for line in (stdout_text or "").splitlines():
    low = line.lower()
    if "failed" in low and "meas" in low:
      warnings.append(line.strip())
      continue
    m = _MEAS_LINE_RE.match(line)
    if m:
      key = m.group(1).strip()
      val = float(m.group(2).replace("d", "e").replace("D", "E"))
      measurements[key] = val

  raw_meta: dict[str, Any] = {}
  if raw_path and os.path.isfile(raw_path):
    raw_bytes = open(raw_path, "rb").read(65536)
    header_txt = raw_bytes.decode("latin-1", errors="ignore")
    variables: list[str] = []
    in_vars = False
    for ln in header_txt.splitlines():
      s = ln.strip()
      if s.startswith("Plotname:"):
        raw_meta["plotname"] = s.split(":", 1)[1].strip()
      elif s.startswith("No. Variables:"):
        raw_meta["num_variables"] = int(s.split(":", 1)[1].strip())
      elif s.startswith("No. Points:"):
        raw_meta["num_points"] = int(s.split(":", 1)[1].strip())
      elif s.startswith("Variables:"):
        in_vars = True
      elif s.startswith(("Values:", "Binary:")):
        raw_meta["data_encoding"] = s.rstrip(":").lower()
        break
      elif in_vars and s:
        parts = s.split()
        if len(parts) >= 2:
          variables.append(parts[1])
    raw_meta["variables"] = variables

  return {
      "ok": True,
      "measurements": measurements,
      "measurement_count": len(measurements),
      "raw_metadata": raw_meta,
      "warnings": warnings,
  }


DCDC_SIZER_TOOL_SCHEMA: dict[str, Any] = {
    "name": "gemcad_power_and_spice_calc",
    "description": (
        "Physics-accurate Buck/Boost/4-Switch Buck-Boost/LDO power converter"
        " sizer, analog subcircuit calculator (divider tolerance, I2C pull-up"
        " rise time, RC/LC rail filter), and automatic ngspice .cir netlist"
        " generator & output parser."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "size_regulator",
                    "resistor_divider",
                    "i2c_pullup",
                    "rail_filter",
                    "generate_netlist",
                    "parse_ngspice_output",
                ],
                "description": "Operation to perform.",
            },
            "topology": {
                "type": "string",
                "enum": [
                    "buck",
                    "boost",
                    "buck_boost",
                    "4switch_buck_boost",
                    "ldo",
                ],
                "description": (
                    "Regulator topology for action='size_regulator'."
                ),
            },
            "circuit_type": {
                "type": "string",
                "description": (
                    "Circuit type for action='generate_netlist': 'buck',"
                    " 'boost', 'ldo_psrr', 'resistor_divider', 'i2c_pullup',"
                    " or 'rail_filter'."
                ),
            },
            "params": {
                "type": "object",
                "description": (
                    "Parameters for the selected action. Required keys"
                    " (optional keys in parens): "
                    "buck: v_in_nom, v_out, i_out_max (f_sw_khz, v_in_min,"
                    " v_in_max, efficiency, ripple_ratio, v_ripple_max_mv,"
                    " load_step_a, v_transient_max_mv, inductance_uh,"
                    " inductor_isat_a, inductor_idc_a, c_out_uf,"
                    " c_out_esr_mohm, t_on_min_ns, t_off_min_ns); "
                    "boost: v_in_nom, v_out, i_out_max (f_sw_khz, v_in_min,"
                    " v_in_max, efficiency, ripple_ratio, v_ripple_max_mv,"
                    " inductance_uh, inductor_isat_a, inductor_idc_a,"
                    " c_out_uf, c_out_esr_mohm, t_on_min_ns, t_off_min_ns); "
                    "4switch_buck_boost: v_in_min, v_in_max, v_out, i_out_max"
                    " (f_sw_khz, efficiency, ripple_ratio, v_ripple_max_mv,"
                    " inductance_uh, inductor_isat_a, inductor_idc_a,"
                    " c_out_uf, c_out_esr_mohm, t_on_min_ns, t_off_min_ns); "
                    "ldo: v_in_nom, v_out, i_out_max (v_in_min, v_in_max,"
                    " v_dropout_v, i_q_ma, r_theta_ja_c_per_w, t_ambient_c,"
                    " t_j_max_c, v_bias_v, v_bias_headroom_min_v, c_out_uf,"
                    " c_out_min_uf, c_out_esr_ohm, esr_min_ohm, esr_max_ohm,"
                    " vin_ripple_mvpp, max_vout_ripple_mvpp, psrr_db_1khz,"
                    " psrr_db_100khz, psrr_db_1mhz); "
                    "resistor_divider: v_in, r_top_ohm, r_bot_ohm (tol_pct,"
                    " i_load_ua); "
                    "i2c_pullup: r_pullup_ohm, c_bus_pf (v_dd, speed_mode,"
                    " v_ol_max_v, i_ol_min_ma); "
                    "rail_filter: r_ohm, c_uf (l_uh, esr_ohm, r_load_ohm,"
                    " i_load_a)."
                ),
                "properties": {
                    "v_in_nom": {
                        "type": "number",
                        "description": "Nominal input voltage (V).",
                    },
                    "v_in_min": {
                        "type": "number",
                        "description": "Minimum input voltage (V).",
                    },
                    "v_in_max": {
                        "type": "number",
                        "description": "Maximum input voltage (V).",
                    },
                    "v_out": {
                        "type": "number",
                        "description": "Target regulated output voltage (V).",
                    },
                    "i_out_max": {
                        "type": "number",
                        "description": "Maximum output load current (A).",
                    },
                    "f_sw_khz": {
                        "type": "number",
                        "description": "Switching frequency (kHz).",
                    },
                    "efficiency": {
                        "type": "number",
                        "description": (
                            "Power conversion efficiency (0.5..0.99)."
                        ),
                    },
                    "ripple_ratio": {
                        "type": "number",
                        "description": (
                            "Target peak-to-peak inductor ripple fraction."
                        ),
                    },
                    "v_ripple_max_mv": {
                        "type": "number",
                        "description": "Max steady-state output ripple (mVpp).",
                    },
                    "load_step_a": {
                        "type": "number",
                        "description": "Transient load-step amplitude (A).",
                    },
                    "v_transient_max_mv": {
                        "type": "number",
                        "description": "Max transient droop/overshoot (mV).",
                    },
                    "inductance_uh": {
                        "type": "number",
                        "description": "Candidate inductor value (uH).",
                    },
                    "inductor_isat_a": {
                        "type": "number",
                        "description": (
                            "Inductor saturation current rating (A)."
                        ),
                    },
                    "inductor_idc_a": {
                        "type": "number",
                        "description": (
                            "Inductor RMS/thermal current rating (A)."
                        ),
                    },
                    "c_out_uf": {
                        "type": "number",
                        "description": "Output capacitance (uF).",
                    },
                    "c_out_esr_mohm": {
                        "type": "number",
                        "description": "Output capacitor ESR for DC-DC (mOhm).",
                    },
                    "t_on_min_ns": {
                        "type": "number",
                        "description": "Controller minimum on-time (ns).",
                    },
                    "t_off_min_ns": {
                        "type": "number",
                        "description": "Controller minimum off-time (ns).",
                    },
                    "v_dropout_v": {
                        "type": "number",
                        "description": "LDO dropout voltage (V).",
                    },
                    "i_q_ma": {
                        "type": "number",
                        "description": "LDO quiescent current (mA).",
                    },
                    "r_theta_ja_c_per_w": {
                        "type": "number",
                        "description": (
                            "LDO junction-to-ambient thermal resistance (C/W)."
                        ),
                    },
                    "t_ambient_c": {
                        "type": "number",
                        "description": "Ambient temperature (C).",
                    },
                    "t_j_max_c": {
                        "type": "number",
                        "description": "Max junction temperature (C).",
                    },
                    "v_bias_v": {
                        "type": "number",
                        "description": (
                            "NMOS LDO external bias rail voltage (V)."
                        ),
                    },
                    "v_bias_headroom_min_v": {
                        "type": "number",
                        "description": (
                            "Min V_bias - V_out headroom for NMOS LDO (V)."
                        ),
                    },
                    "c_out_min_uf": {
                        "type": "number",
                        "description": (
                            "LDO minimum stability capacitance (uF)."
                        ),
                    },
                    "c_out_esr_ohm": {
                        "type": "number",
                        "description": "LDO output capacitor ESR (Ohm).",
                    },
                    "esr_min_ohm": {
                        "type": "number",
                        "description": "LDO stability ESR lower bound (Ohm).",
                    },
                    "esr_max_ohm": {
                        "type": "number",
                        "description": "LDO stability ESR upper bound (Ohm).",
                    },
                    "vin_ripple_mvpp": {
                        "type": "number",
                        "description": "LDO input supply ripple (mVpp).",
                    },
                    "max_vout_ripple_mvpp": {
                        "type": "number",
                        "description": "LDO max allowed output ripple (mVpp).",
                    },
                    "psrr_db_1khz": {
                        "type": "number",
                        "description": "LDO PSRR at 1 kHz (dB).",
                    },
                    "psrr_db_100khz": {
                        "type": "number",
                        "description": "LDO PSRR at 100 kHz (dB).",
                    },
                    "psrr_db_1mhz": {
                        "type": "number",
                        "description": "LDO PSRR at 1 MHz (dB).",
                    },
                    "v_in": {
                        "type": "number",
                        "description": "Resistor divider input voltage (V).",
                    },
                    "r_top_ohm": {
                        "type": "number",
                        "description": "Upper divider resistor (Ohm).",
                    },
                    "r_bot_ohm": {
                        "type": "number",
                        "description": "Lower divider resistor (Ohm).",
                    },
                    "tol_pct": {
                        "type": "number",
                        "description": "Resistor tolerance (%).",
                    },
                    "i_load_ua": {
                        "type": "number",
                        "description": "Divider tap load current (uA).",
                    },
                    "r_pullup_ohm": {
                        "type": "number",
                        "description": "I2C pull-up resistance (Ohm).",
                    },
                    "c_bus_pf": {
                        "type": "number",
                        "description": "I2C bus capacitance (pF).",
                    },
                    "v_dd": {
                        "type": "number",
                        "description": "I2C pull-up supply voltage (V).",
                    },
                    "speed_mode": {
                        "type": "string",
                        "enum": [
                            "standard_100khz",
                            "fast_400khz",
                            "fast_plus_1mhz",
                        ],
                        "description": "I2C speed mode.",
                    },
                    "v_ol_max_v": {
                        "type": "number",
                        "description": "I2C max low-level output voltage (V).",
                    },
                    "i_ol_min_ma": {
                        "type": "number",
                        "description": "I2C minimum sink current (mA).",
                    },
                    "r_ohm": {
                        "type": "number",
                        "description": (
                            "Rail filter series/DCR resistance (Ohm)."
                        ),
                    },
                    "c_uf": {
                        "type": "number",
                        "description": "Rail filter shunt capacitance (uF).",
                    },
                    "l_uh": {
                        "type": "number",
                        "description": "Rail filter inductance (uH; 0 for RC).",
                    },
                    "esr_ohm": {
                        "type": "number",
                        "description": "Rail filter capacitor ESR (Ohm).",
                    },
                    "r_load_ohm": {
                        "type": "number",
                        "description": "Rail filter load resistance (Ohm).",
                    },
                    "i_load_a": {
                        "type": "number",
                        "description": "Rail filter DC load current (A).",
                    },
                },
            },
            "stdout_text": {
                "type": "string",
                "description": (
                    "ngspice stdout text for action='parse_ngspice_output'."
                ),
            },
            "raw_path": {
                "type": "string",
                "description": (
                    "Optional ngspice .raw path for"
                    " action='parse_ngspice_output'."
                ),
            },
        },
        "required": ["action"],
    },
}


_REGULATOR_ALIAS_MAP: tuple[tuple[str, str], ...] = (
    ("vin_v", "v_in_nom"),
    ("vin_nom_v", "v_in_nom"),
    ("vin", "v_in_nom"),
    ("vin_min_v", "v_in_min"),
    ("vin_min", "v_in_min"),
    ("vin_max_v", "v_in_max"),
    ("vin_max", "v_in_max"),
    ("vout_v", "v_out"),
    ("vout", "v_out"),
    ("iout_a", "i_out_max"),
    ("iout", "i_out_max"),
    ("iout_max_a", "i_out_max"),
    ("iout_max", "i_out_max"),
    ("fsw_khz", "f_sw_khz"),
    ("fsw", "f_sw_khz"),
)

_ALL_REGULATOR_PARAM_KEYS: frozenset[str] = frozenset().union(*(
    inspect.signature(fn).parameters.keys()
    for fn in (
        size_buck_converter,
        size_boost_converter,
        size_buck_boost_4switch,
        size_ldo_regulator,
    )
))

_SUBCIRCUIT_ALIAS_MAPS: Mapping[str, tuple[tuple[str, str], ...]] = (
    types.MappingProxyType({
        "resistor_divider": (
            ("vin_v", "v_in"),
            ("v_in_v", "v_in"),
            ("v_in_nom", "v_in"),
            ("vin", "v_in"),
            ("r_top", "r_top_ohm"),
            ("r1_ohm", "r_top_ohm"),
            ("r_bot", "r_bot_ohm"),
            ("r2_ohm", "r_bot_ohm"),
            ("tolerance_pct", "tol_pct"),
        ),
        "i2c_pullup": (
            ("vdd_v", "v_dd"),
            ("v_dd_v", "v_dd"),
            ("vdd", "v_dd"),
            ("vin_v", "v_dd"),
            ("v_in", "v_dd"),
            ("rp_ohm", "r_pullup_ohm"),
            ("r_p_ohm", "r_pullup_ohm"),
            ("r_pullup", "r_pullup_ohm"),
            ("cbus_pf", "c_bus_pf"),
            ("c_bus", "c_bus_pf"),
            ("vol_max_v", "v_ol_max_v"),
            ("iol_min_ma", "i_ol_min_ma"),
        ),
        "rail_filter": (
            ("r_ser_ohm", "r_ohm"),
            ("r_filter_ohm", "r_ohm"),
            ("c_filt_uf", "c_uf"),
            ("c_out_uf", "c_uf"),
            ("l_filt_uh", "l_uh"),
            ("l_ferrite_uh", "l_uh"),
            ("esr", "esr_ohm"),
            ("r_load", "r_load_ohm"),
        ),
    })
)


def _apply_alias_map(
    params: Mapping[str, Any], alias_map: tuple[tuple[str, str], ...]
) -> dict[str, Any]:
  out = dict(params)
  for alias, canonical in alias_map:
    if alias in out:
      val = out.pop(alias)
      out.setdefault(canonical, val)
  return out


def _normalize_regulator_aliases(params: dict[str, Any]) -> dict[str, Any]:
  """Normalizes common SI/engineering parameter aliases for regulator sizing."""
  out = _apply_alias_map(params, _REGULATOR_ALIAS_MAP)
  if "fsw_hz" in out:
    fsw_hz_val = out.pop("fsw_hz")
    if "f_sw_khz" not in out and fsw_hz_val is not None:
      out["f_sw_khz"] = float(fsw_hz_val) / 1000.0
  return out


def _normalize_action_params(
    action: str, params: dict[str, Any], circuit_type: str = ""
) -> dict[str, Any]:
  """Normalizes engineering parameter aliases across all power/SPICE actions."""
  key = circuit_type.strip().lower() if action == "generate_netlist" else action
  if key in (
      "size_regulator",
      "buck",
      "boost",
      "ldo_psrr",
      "ldo",
      "buck_boost",
      "4switch_buck_boost",
      "buck_boost_4switch",
  ):
    return _normalize_regulator_aliases(params)
  alias_map = _SUBCIRCUIT_ALIAS_MAPS.get(key)
  if alias_map is not None:
    return _apply_alias_map(params, alias_map)
  return dict(params)


def _call_with_signature_check(
    target_fn: Callable[..., dict[str, Any]],
    params: Mapping[str, Any],
    *,
    allow_ignore_keys: Collection[str] = (),
) -> dict[str, Any]:
  """Binds `params` against `target_fn` so signature errors report `accepted_params`."""
  sig = inspect.signature(target_fn)
  accepted = set(sig.parameters.keys())
  ignored = sorted(
      k for k in params if k not in accepted and k in allow_ignore_keys
  )
  filtered_params = (
      {k: v for k, v in params.items() if k not in ignored}
      if ignored
      else dict(params)
  )
  try:
    sig.bind(**filtered_params)
  except TypeError as exc:
    return {
        "status": "error",
        "ok": False,
        "error_code": "invalid_tool_arguments",
        "error": str(exc),
        "accepted_params": list(sig.parameters.keys()),
    }
  res = target_fn(**filtered_params)
  if ignored and isinstance(res, dict):
    res["ignored_params"] = ignored
    warnings_list = res.get("warnings")
    if not isinstance(warnings_list, list):
      warnings_list = []
      res["warnings"] = warnings_list
    warnings_list.append(
        "Ignored cross-topology parameter(s) not used by"
        f" {target_fn.__name__}: {', '.join(ignored)}."
    )
  return res


def handle_gemcad_power_and_spice_calc(
    args: Mapping[str, Any],
) -> dict[str, Any]:
  """Phase-2 MCP dispatcher for `gemcad_power_and_spice_calc`."""
  action = str(args.get("action") or "").strip().lower()
  params_raw = args.get("params")
  if params_raw is not None:
    if not isinstance(params_raw, Mapping):
      return {
          "status": "error",
          "ok": False,
          "error_code": "invalid_tool_arguments",
          "error": "'params' must be an object.",
      }
    params: dict[str, Any] = dict(params_raw)
  else:
    # Allow flat top-level arguments when caller omits nested `params`.
    params = {
        k: v
        for k, v in args.items()
        if k not in (
            "action",
            "params",
            "topology",
            "circuit_type",
            "circuit",
            "stdout_text",
            "raw_path",
        )
    }

  try:
    if action == "size_regulator":
      params = _normalize_action_params(action, params)
      topo = (
          str(args.get("topology") or params.pop("topology", "buck"))
          .strip()
          .lower()
      )
      if topo == "buck":
        target_fn = size_buck_converter
      elif topo == "boost":
        target_fn = size_boost_converter
      elif topo in ("buck_boost", "4switch_buck_boost", "buck_boost_4switch"):
        target_fn = size_buck_boost_4switch
      elif topo == "ldo":
        target_fn = size_ldo_regulator
      else:
        return {
            "status": "error",
            "ok": False,
            "error_code": "invalid_tool_arguments",
            "error": f"Unsupported regulator topology: {topo!r}",
        }
      res = _call_with_signature_check(
          target_fn,
          params,
          allow_ignore_keys=_ALL_REGULATOR_PARAM_KEYS,
      )
      if not res.get("ok"):
        return res
      net_type = (
          "ldo_psrr"
          if topo == "ldo"
          else ("boost" if topo == "boost" else "buck")
      )
      res["ngspice_netlist"] = generate_ngspice_netlist(net_type, params)
      return res

    if action == "resistor_divider":
      params = _normalize_action_params(action, params)
      res = _call_with_signature_check(calc_resistor_divider, params)
      if not res.get("ok"):
        return res
      res["ngspice_netlist"] = generate_ngspice_netlist(
          "resistor_divider", params
      )
      return res

    if action == "i2c_pullup":
      params = _normalize_action_params(action, params)
      res = _call_with_signature_check(calc_i2c_pullup, params)
      if not res.get("ok"):
        return res
      res["ngspice_netlist"] = generate_ngspice_netlist("i2c_pullup", params)
      return res

    if action == "rail_filter":
      params = _normalize_action_params(action, params)
      res = _call_with_signature_check(calc_rail_filter, params)
      if not res.get("ok"):
        return res
      res["ngspice_netlist"] = generate_ngspice_netlist("rail_filter", params)
      return res

    if action == "generate_netlist":
      ct = str(
          args.get("circuit_type")
          or args.get("circuit")
          or params.get("circuit_type")
          or params.get("circuit")
          or ""
      ).strip()
      norm_params = _normalize_action_params(action, params, circuit_type=ct)
      return {
          "ok": True,
          "circuit_type": ct,
          "ngspice_netlist": generate_ngspice_netlist(ct, norm_params),
      }

    if action == "parse_ngspice_output":
      return parse_ngspice_output(
          stdout_text=str(
              args.get("stdout_text") or params.get("stdout_text") or ""
          ),
          raw_path=str(args.get("raw_path") or params.get("raw_path") or ""),
      )

    return {
        "status": "error",
        "ok": False,
        "error_code": "invalid_tool_arguments",
        "error": f"Unknown action: {action!r}",
    }
  except (TypeError, ValueError) as exc:
    return {
        "status": "error",
        "ok": False,
        "error_code": "invalid_tool_arguments",
        "error": str(exc),
    }


def register_mcp_tools(
    extra_tools: list[dict[str, Any]],
    extra_handlers: dict[str, Any],
    *,
    flags_map: Mapping[str, Any] | None = None,
    hub: Any = None,
) -> None:
  """Registers `gemcad_power_and_spice_calc` on `gemcad_mcp_server`."""
  del flags_map, hub
  extra_tools.append(dict(DCDC_SIZER_TOOL_SCHEMA))
  extra_handlers["gemcad_power_and_spice_calc"] = (
      lambda _conv_id, args: handle_gemcad_power_and_spice_calc(args)
  )
