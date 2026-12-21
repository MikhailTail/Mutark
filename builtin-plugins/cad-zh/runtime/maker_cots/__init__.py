"""Parametric maker/robotics COTS library and opt-in MuJoCo audit."""

from __future__ import annotations

from maker_cots.catalog import build_maker_part
from maker_cots.catalog import get_maker_part_spec
from maker_cots.catalog import list_maker_parts
from maker_cots.catalog import search_maker_parts
from maker_cots.geometry import compute_part_envelope
from maker_cots.geometry import generate_build123d_script
from maker_cots.mujoco_audit import audit_mjcf_or_urdf
from maker_cots.specs import compute_chamfered_boss
from maker_cots.specs import compute_snap_fit_cantilever
from maker_cots.specs import compute_teardrop_hole
from maker_cots.specs import FDM_CLEARANCE_OFFSETS
from maker_cots.specs import FDM_MATERIALS
from maker_cots.specs import HEAT_SET_INSERT_SPECS
from maker_cots.specs import ISO_SHCS_SPECS
from maker_cots.specs import MAKER_PARTS
from maker_cots.specs import MakerPartSpec

__all__ = [
    "FDM_CLEARANCE_OFFSETS",
    "FDM_MATERIALS",
    "HEAT_SET_INSERT_SPECS",
    "ISO_SHCS_SPECS",
    "MAKER_PARTS",
    "MakerPartSpec",
    "audit_mjcf_or_urdf",
    "build_maker_part",
    "compute_chamfered_boss",
    "compute_part_envelope",
    "compute_snap_fit_cantilever",
    "compute_teardrop_hole",
    "generate_build123d_script",
    "get_maker_part_spec",
    "list_maker_parts",
    "search_maker_parts",
]
