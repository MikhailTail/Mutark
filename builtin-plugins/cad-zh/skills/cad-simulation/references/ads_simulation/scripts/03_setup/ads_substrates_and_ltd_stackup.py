"""Keysight ADS 2027 Circuit Substrates (`MSUB`, `SSUB`, `MLSUBSTRATEN`) & Momentum `.ltd` Builder.

Verified against Keysight ADS 2027 (hpeesofsim / MomEngine_64 2027.00.303)
(ledger keys `ADS_MSUB_SSUB_DISPERSION_LOSS`, `ADS_VAR_DK_DF`,
`ADS_MLSUBSTRATEN_PC_LINE_ROUGHNESS_CILD`,
`ADS_COUPLED_LINE_PIN_ORDER_AND_DC_SWEEP`,
`MOM_CONDUCTOR_THICK_SHEET_PEC_AND_TAND_MODELS`,
`MOM_VIAS_FENCES_AND_SIGNAL_ANTIPAD`):
- `MSUB` and `SSUB` support `DielectricLossModel=1` (frequency-independent
  constant `TanD`) or `2` (Svensson/Djordjevic causal dispersion) with
  `FreqForEpsrTanD=1.0 GHz LowFreqForTanD=1.0 kHz` and `HighFreqForTanD=1.0 THz`
  (`MSUB`) or `HighFreqForTanD=159.15494 GHz` (`SSUB`).
- Multilayer `MLSUBSTRATEN` netlists as `model <Name> Substrate N=<N> ...` with
  `LayerType[1]="ground" LayerType[2]="signal" LayerType[3]="ground"`,
  `LossModel=0` (constant) or `1` (Svensson/Djordjevic), and supports
  `RoughnessModel=1` (Hammerstad), `2` (Hemispherical), and `3` (Huray) with
  `Rough`, `Rough[1..3]`, `Huray_RatioOfA`, `Huray_r`, `Huray_Aflat`, and
  `Huray_N`.
- CRITICAL TRAP: In `model <Name> Substrate`, `Huray_Aflat` must be specified in
  SI `m^2` (e.g., `15.16631e-12`) or `15.16631 um * 1 um` (with `1` after `*`).
  Writing `15.16631 um*um` fails in `hpeesofsim` with `Undefined variable 'um'`.
- Momentum `proj.ltd` stackup keywords:
  - Thick 3D conductor: `MASK 1 THICKNESS=3.5e-05 EXPAND=1 ... MATERIAL=Cu`
    (`EXPAND=1` upward, `EXPAND=2` downward) with `THREE_D_CUR 1;` in
    `proj.opt`.
  - Zero-thickness sheet conductor: omit `THICKNESS`/`EXPAND` on `MASK 1` and
    set `THREE_D_CUR 0;` in `proj.opt`.
  - PEC strip & ground: `MATERIAL PEC CONDUCTIVITY=infinite` (or
    `PERFECT_CONDUCTOR`).
  - Constant frequency-independent `TanD`:
    `MATERIAL SubMat PERMITTIVITY=4.3 LOSSTANGENT=0.02`.
  - Svensson/Djordjevic causal dispersion:
    `MATERIAL SubMat PERMITTIVITY=4.3 LOSSTANGENT=0.02 LORENTZIAN=1000000000
    1000 1000000000000`.
  - Drill vias: `MATERIAL ViaMat CONDUCTIVITY=5.8e7 ...` and inside the
    dielectric `LAYER` block add
    `MASK <via_mask> EXPAND=0 PRECEDENCE=0 COLOR="ff0000" MATERIAL=ViaMat
    OPERATION=DRILL`.
"""

from __future__ import annotations

import math
from typing import Optional


def build_msub_card(
    name: str = "Sub_MS",
    h_mm: float = 0.2,
    er: float = 4.3,
    tand: float = 0.02,
    t_mm: float = 0.035,
    cond: float = 5.8e7,
    rough_mm: float = 0.0,
    djordjevic: bool = False,
    freq_for_epsr_tand_ghz: float = 1.0,
    high_freq_for_tand_thz: float = 1.0,
) -> str:
  """Return a verified `hpeesofsim` `MSUB` card (`ADS_MSUB_SSUB_DISPERSION_LOSS`)."""
  diel_model = 2 if djordjevic else 1
  return (
      f"MSUB:{name} H={h_mm} mm Er={er} Mur=1 Cond={cond} Hu=1.0e33 mm"
      f" T={t_mm} mm TanD={tand} Rough={rough_mm} mm"
      f" DielectricLossModel={diel_model}"
      f" FreqForEpsrTanD={freq_for_epsr_tand_ghz} GHz LowFreqForTanD=1.0 kHz"
      f" HighFreqForTanD={high_freq_for_tand_thz} THz"
  )


def build_ssub_card(
    name: str = "Sub_SL",
    b_mm: float = 0.435,
    er: float = 3.6,
    tand: float = 0.02,
    t_mm: float = 0.035,
    cond: float = 5.8e7,
    rough_mm: float = 0.0,
    djordjevic: bool = False,
    freq_for_epsr_tand_ghz: float = 1.0,
    high_freq_for_tand_ghz: float = 159.15494,
) -> str:
  """Return a verified `hpeesofsim` symmetric stripline `SSUB` card (`ADS_MSUB_SSUB_DISPERSION_LOSS`)."""
  diel_model = 2 if djordjevic else 1
  return (
      f"SSUB:{name} B={b_mm} mm Er={er} Mur=1 Cond={cond} T={t_mm} mm"
      f" TanD={tand} Rough={rough_mm} mm DielectricLossModel={diel_model}"
      f" FreqForEpsrTanD={freq_for_epsr_tand_ghz} GHz LowFreqForTanD=1.0 kHz"
      f" HighFreqForTanD={high_freq_for_tand_ghz} GHz"
  )


def build_mlsubstrate3_stripline_card(
    name: str = "Sub_HU",
    h1_mm: float = 0.2,
    h2_mm: float = 0.235,
    t_mm: float = 0.035,
    er: float = 3.6,
    tand: float = 0.0,
    cond: float = 5.8e7,
    djordjevic: bool = False,
    roughness_model: int = 3,
    rough_um: float = 0.0,
    huray_ratio_of_a: float = 1.0,
    huray_r_um: float = 0.5,
    huray_aflat_m2: float = 15.16631e-12,
    huray_n: int = 14,
    extra_roughness_clause: str = "",
) -> str:
  """Return a verified `model <Name> Substrate N=3` card for `PC_Line` (`ADS_MLSUBSTRATEN_PC_LINE_ROUGHNESS_CILD`).

  Note: Always pass `Huray_Aflat` in SI `m^2` (e.g., `15.16631e-12`) or
  `15.16631 um * 1 um`. Supported `roughness_model` values in the ledger are
  `1` (Hammerstad), `2` (Hemispherical), and `3` (Huray).
  """
  if roughness_model not in (1, 2, 3):
    raise ValueError(
        f"RoughnessModel={roughness_model} is not verified in ledger (use 1, 2,"
        " or 3)."
    )
  loss_model = 1 if djordjevic else 0
  rough_part = f"RoughnessModel={roughness_model} Rough={rough_um} um"
  if roughness_model == 3:
    rough_part += (
        f" Huray_RatioOfA={huray_ratio_of_a} Huray_r={huray_r_um} um"
        f" Huray_Aflat={huray_aflat_m2} Huray_N={huray_n}"
    )
  if extra_roughness_clause.strip():
    rough_part += f" {extra_roughness_clause.strip()}"
  return (
      f"model {name} Substrate N=3 Er[1]={er} H[1]={h1_mm} mm TanD[1]={tand}"
      f" T[1]={t_mm} mm Cond[1]={cond} Er[2]={er} H[2]={h2_mm} mm"
      f" TanD[2]={tand} T[2]={t_mm} mm Cond[2]={cond} T[3]={t_mm} mm"
      f' Cond[3]={cond} LayerType[1]="ground" LayerType[2]="signal"'
      f' LayerType[3]="ground" LossModel={loss_model} {rough_part}'
  )


def build_momentum_ltd_snippets(
    er: float = 4.3,
    tand: float = 0.02,
    t_m: float = 3.5e-5,
    cond: Optional[float] = 5.8e7,
    lorentzian_djordjevic: bool = False,
    thick_conductor: bool = True,
    expand_dir: int = 1,
    via_mask: Optional[int] = None,
) -> dict[str, str]:
  """Return verified `proj.ltd` keyword snippets (`MOM_CONDUCTOR_THICK_SHEET_PEC_AND_TAND_MODELS`, `MOM_VIAS_FENCES_AND_SIGNAL_ANTIPAD`)."""
  if lorentzian_djordjevic and tand > 0:
    diel_line = (
        f"MATERIAL SubMat PERMITTIVITY={er} LOSSTANGENT={tand} "
        "LORENTZIAN=1000000000 1000 1000000000000"
    )
  else:
    diel_line = f"MATERIAL SubMat PERMITTIVITY={er} LOSSTANGENT={tand}"

  if cond is None or math.isinf(cond):
    cond_line = "MATERIAL PEC CONDUCTIVITY=infinite"
    mat_name = "PEC"
  else:
    cond_line = f"MATERIAL Cu CONDUCTIVITY={cond}"
    mat_name = "Cu"

  if thick_conductor and t_m > 0:
    mask_line = (
        f"MASK 1 THICKNESS={t_m} EXPAND={expand_dir} PRECEDENCE=0"
        f' COLOR="ee6a50" MATERIAL={mat_name}'
    )
  else:
    mask_line = f'MASK 1 PRECEDENCE=0 COLOR="ee6a50" MATERIAL={mat_name}'

  via_line = ""
  if via_mask is not None:
    via_line = (
        f'MASK {via_mask} EXPAND=0 PRECEDENCE=0 COLOR="ff0000"'
        f" MATERIAL={mat_name} OPERATION=DRILL"
    )

  return {
      "diel_material": diel_line,
      "cond_material": cond_line,
      "signal_mask": mask_line,
      "layer_via_drill": via_line,
  }
