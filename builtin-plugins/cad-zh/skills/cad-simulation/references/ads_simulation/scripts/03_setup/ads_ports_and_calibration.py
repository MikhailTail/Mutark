"""Keysight ADS 2027 Circuit Port / `SnP` & Momentum `proj.pin` + `proj.prt` Port Builders.

Verified against Keysight ADS 2027 (hpeesofsim / MomEngine_64 2027.00.303)
(ledger keys `ADS_TERM_NON50_AND_36_SEQ_RUNS`,
`ADS_SNP_TOUCHSTONE_NETLIST_BLOCK`,
`ADS_COUPLED_LINE_PIN_ORDER_AND_DC_SWEEP`,
`MOM_TML_PORTS_COUPLED_AND_INTERNAL_GND_REF`):
- Circuit `Port:Term<k> <plus> <minus> Num=<k> Z=<z_ohm> Ohm` supports arbitrary
  reference impedances (e.g., `0.1 Ohm`, `0.05 Ohm`, `18.0 Ohm`, `50 Ohm`) in
  `S_Param`.
- Circuit `SnP:MSP1 p1 p2 ... pN 0 File="<path.sNp>" Type="Touchstone"
  InterpMode="Linear" InterpDom="Cartesian" ExtrapMode="Constant" Temp=25.0`
  embeds an N-port Touchstone file with `N+1` nodes (`N` signal nodes + trailing
  `0` reference node).
- CRITICAL TRAP (`PC_Line` / `ML1CTL_C` / `ML2CTL_C`):
  Unlike `SnP`, common-ground `PC_Line` (`ML1CTL_C` with `N=1` and `ML2CTL_C`
  with `N=2`) takes EXACTLY `2*N` terminal nodes with NO trailing `0` reference
  node (`PC_Line:TL1 n1 n2 N=1 ...`, `PC_Line:CL1 c1 c2 c3 c4 N=2 ...`).
  Furthermore, for `PC_Line N=2`, `MCLIN`, and `SCLIN`, Pin 1 (`c1`) and Pin 2
  (`c2`) are on the left end, while Pin 3 (`c3` = Line 2 right end) and Pin 4
  (`c4` = Line 1 right end) are on the right end (Pin 1 <-> Pin 4 is Line 1
  THRU; Pin 2 <-> Pin 3 is Line 2 THRU).
- Momentum `proj.pin` + `proj.prt` support:
  1. Calibrated TML port: `<type>1</type>` in `proj.prt` with pin at trace edge
     in `proj.pin`.
  2. Internal port referenced to covered `BOUNDARY` ground: `<type>2</type>` in
     `proj.prt` with `<impedance><real>0.1</real><imag>0</imag></impedance>`
     and `<calibration_group>0</calibration_group>`.
  3. Explicit plus/minus 2-plane internal port (between two finite plane
     polygons `PWR` on `MASK 1` and `GND` on `MASK 2` with open `AIR` bottom):
     place pin `k` on `MASK 1` at `(x,y)` and pin `k+N` on `MASK 2` at `(x,y)`
     in `proj.pin`, and set `<plus_pin>k</plus_pin><minus_pin>k+N</minus_pin>`
     in `proj.prt`.
"""

from __future__ import annotations

from typing import Optional, Sequence, Tuple


def build_circuit_port_cards(
    ports: Sequence[Tuple[int, str, str, float]],
) -> str:
  """Build `Port:Term<num> <plus> <minus> Num=<num> Z=<z_ohm> Ohm` lines."""
  return "\n".join(
      f"Port:Term{num} {n_plus} {n_minus} Num={num} Z={z_ohm} Ohm"
      for num, n_plus, n_minus, z_ohm in ports
  )


def build_snp_component_card(
    inst_name: str,
    signal_nodes: Sequence[str],
    touchstone_path: str,
    ref_node: str = "0",
    num_ports: Optional[int] = None,
    interp_mode: str = "linear",
    interp_dom: str = "ri",
    extrap_mode: str = "constant",
    temp_c: float = 25.0,
) -> str:
  """Build a verified multi-port `SnP` component card (`N` signal nodes + trailing reference node)."""
  escaped_path = touchstone_path.replace("\\", "/")
  nodes_str = " ".join(list(signal_nodes) + [ref_node])
  n_ports = len(signal_nodes) if num_ports is None else num_ports
  return (
      f"SnP:{inst_name} {nodes_str} NumPorts={n_ports} "
      f'File="{escaped_path}" Type="touchstone" InterpMode="{interp_mode}" '
      f'InterpDom="{interp_dom}" ExtrapMode="{extrap_mode}" Temp={temp_c}'
  )


def build_momentum_pin_and_prt_xml(
    pins_m: Sequence[Tuple[str, int, float, float]],
    ports: Sequence[Tuple[int, str, str, Optional[str], float, int, int]],
) -> Tuple[str, str]:
  """Generate `proj.pin` and `proj.prt` XML files for `MomEngine` (`MOM_TML_PORTS_COUPLED_AND_INTERNAL_GND_REF`).

  Args:
      pins_m: Sequence of `(pin_id_or_name, mask_num, x_meters, y_meters)`.
      ports: Sequence of `(port_id, port_name, plus_pin, minus_pin_or_None,
        z0_real_ohm, port_type, calibration_group)` where `port_type=1` is a
        calibrated TML port and `port_type=2` (with `calibration_group=0`) is an
        internal port (referenced either to a covered `BOUNDARY` ground or to an
        explicit `<minus_pin>` on a second plane mask).

  Returns:
      `(pin_xml, prt_xml)`
  """
  pin_blocks = []
  for pname, layer_num, x_m, y_m in pins_m:
    pin_blocks.append(f"""  <pin>
    <name>{pname}</name>
    <layout>
      <shape>
        <layer>{layer_num}</layer>
        <purpose>-1</purpose>
        <point>
          <x>{x_m:.8e}</x>
          <y>{y_m:.8e}</y>
        </point>
      </shape>
    </layout>
  </pin>""")
  pin_xml = (
      '<?xml version="1.0" encoding="UTF-8"?>\n<pin_list version="1.0">\n'
      + "\n".join(pin_blocks)
      + "\n</pin_list>\n"
  )

  port_blocks = []
  for (
      pid,
      port_name,
      plus_pin,
      minus_pin,
      z0_ohm,
      port_type,
      cal_group,
  ) in ports:
    minus_line = (
        f"\n      <minus_pin>{minus_pin}</minus_pin>" if minus_pin else ""
    )
    port_blocks.append(f"""    <port id="{pid}">
      <name>{port_name}</name>
      <plus_pin>{plus_pin}</plus_pin>{minus_line}
      <type>{port_type}</type>
      <impedance>
        <real>{z0_ohm}</real>
        <imag>0</imag>
      </impedance>
      <calibration_group>{cal_group}</calibration_group>
    </port>""")

  prt_xml = (
      '<?xml version="1.0" encoding="UTF-8"?>\n<port_setup version="1.1">\n'
      "  <port_list>\n"
      + "\n".join(port_blocks)
      + "\n  </port_list>\n</port_setup>\n"
  )
  return pin_xml, prt_xml
