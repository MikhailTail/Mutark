"""Pure-stdlib shared session, inspection, and waveform helpers for CAD viewers.

Centralizes session state primitives, picked-point handling, waveform summary
aggregation, single-flight extraction deduplication, and scene inspection logic
shared between `cad_viewer/server.py` and `gemcad/viewer_bridge.py`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, MutableMapping, MutableSequence, Sequence
import dataclasses
import json
import math
import pathlib
import threading
import time
from typing import Any, Protocol, TypedDict


class PickedPointRecord(TypedDict):
  """Fixed-schema record for a 3D point picked in the viewport."""

  id: str
  point_mm: list[float]
  normal: list[float]
  body_id: str
  part_name: str
  label: str


class SessionStateProtocol(Protocol):
  """Structural protocol for mutable conversation session objects."""

  conversation_id: str
  scene_id: str
  active_tab: str
  manifest: dict[str, Any]
  updated_at: float
  open_scenes: list[dict[str, Any]]
  picked_points_by_scene: dict[str, list[Any]]
  pick_seq: int


@dataclasses.dataclass
class BaseConversationSession:
  """Shared per-conversation viewport session state.

  Attributes:
    conversation_id: Conversation identifier.
    scene_id: Currently loaded `.gcv` scene identifier.
    active_tab: Currently selected viewer tab (`3d`, `pcb_2d`, `schematic`,
      `drawing_2d`, `sim`, `waveforms`).
    manifest: Latest scene manifest dictionary.
    updated_at: Unix timestamp of the last session mutation.
    open_scenes: Ordered list of open document tab descriptors.
    picked_points_by_scene: Per-`scene_id` chronological lists of 3D mesh points
      picked in this session.
    pick_seq: Monotonic counter for auto-generated pick IDs.
  """

  conversation_id: str
  scene_id: str = ""
  active_tab: str = "3d"
  manifest: dict[str, Any] = dataclasses.field(default_factory=dict)
  updated_at: float = dataclasses.field(default_factory=time.time)
  open_scenes: list[dict[str, Any]] = dataclasses.field(default_factory=list)
  picked_points_by_scene: dict[str, list[PickedPointRecord]] = (
      dataclasses.field(default_factory=dict)
  )
  pick_seq: int = 0


def normalize_conversation_id(conversation_id: str) -> str:
  """Normalizes an optional conversation ID, defaulting empty values."""
  return (conversation_id or "default").strip() or "default"


def parse_bool_arg(val: Any, *, default: bool = True) -> bool:
  """Parses a boolean request or tool argument cleanly."""
  if val is None:
    return default
  if isinstance(val, str):
    low = val.strip().lower()
    if not low:
      return default
    return low not in ("0", "false", "no", "off")
  return bool(val)


def coerce_vec3(raw: Any) -> list[float] | None:
  """Coerces a 3-element numeric sequence to `[x, y, z]`, or returns `None`.

  Args:
    raw: Candidate 3-element numeric sequence.

  Returns:
    Three-element list of finite floats, or `None` if `raw` is not a valid
    3-element finite numeric sequence.
  """
  if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
    return None
  if len(raw) != 3:
    return None
  coords: list[float] = []
  for item in raw:
    if isinstance(item, bool) or not isinstance(item, (int, float)):
      return None
    val = float(item)
    if not math.isfinite(val):
      return None
    coords.append(val)
  return coords


def normalize_vec3(
    raw: object,
    *,
    field_name: str,
    default: tuple[float, float, float] | None = None,
) -> list[float]:
  """Validates and converts a 3-element coordinate/vector into finite floats.

  Args:
    raw: Candidate 3-element numeric sequence, or `None` when omitted.
    field_name: Payload field name used in validation error messages.
    default: Optional `(x, y, z)` fallback used when `raw` is `None`. When
      `default` is `None` and `raw` is `None`, raises `ValueError`.

  Returns:
    Three-element list of finite `float` values.

  Raises:
    ValueError: If `raw` is `None` with no `default`, is not a 3-element
      non-string sequence, or contains `bool`, non-numeric, or non-finite
      entries.
  """
  if raw is None:
    if default is not None:
      return [float(default[0]), float(default[1]), float(default[2])]
    raise ValueError(f"Missing required 3D vector field '{field_name}'")
  if (
      not isinstance(raw, Sequence)
      or isinstance(raw, (str, bytes))
      or len(raw) != 3
  ):
    raise ValueError(
        f"Field '{field_name}' must be a 3-element numeric sequence"
    )
  out: list[float] = []
  for item in raw:
    if isinstance(item, bool) or not isinstance(item, (int, float)):
      raise ValueError(f"Field '{field_name}' entries must be numeric")
    fval = float(item)
    if not math.isfinite(fval):
      raise ValueError(f"Field '{field_name}' entries must be finite")
    out.append(fval)
  return out


def summarize_waveform_sim_stats(
    scene_id: str,
    waveform_path: pathlib.Path,
    manifest: Mapping[str, Any],
) -> dict[str, Any]:
  """Summarizes a `waveforms.json` or `spice_bundle.json` file for `sim_stats`."""
  raw = json.loads(waveform_path.read_text(encoding="utf-8"))
  payload = raw if isinstance(raw, Mapping) else {}
  raw_plots = payload.get("plots")
  if isinstance(raw_plots, list):
    plots = [p for p in raw_plots if isinstance(p, Mapping)]
  elif isinstance(payload.get("traces"), list) or isinstance(
      payload.get("signals"), list
  ):
    plots = [payload]
  else:
    plots = []

  source_info = manifest.get("source")
  source_tool = (
      str(source_info.get("tool") or "")
      if isinstance(source_info, Mapping)
      else ""
  )
  solver = str(payload.get("solver") or source_tool or "spice")

  steps_summary: list[dict[str, Any]] = []
  plots_summary: list[dict[str, Any]] = []
  for idx, plot in enumerate(plots):
    raw_traces = plot.get("traces") or plot.get("signals") or ()
    x_values = plot.get("x_values")
    x_count = len(x_values) if isinstance(x_values, list) else 0
    fields: dict[str, dict[str, Any]] = {}
    trace_names: list[str] = []
    max_trace_pts = 0
    for trace_idx, trace in enumerate(raw_traces):
      if not isinstance(trace, Mapping):
        continue
      t_name = str(trace.get("name") or f"trace_{trace_idx + 1}")
      trace_names.append(t_name)
      raw_vals = trace.get("values")
      vals: list[float] = []
      if isinstance(raw_vals, list):
        for item in raw_vals:
          if isinstance(item, (int, float)) and not isinstance(item, bool):
            fval = float(item)
            if math.isfinite(fval):
              vals.append(fval)
      max_trace_pts = max(max_trace_pts, len(vals))
      fields[t_name] = {
          "min": min(vals) if vals else None,
          "max": max(vals) if vals else None,
          "unit": str(trace.get("unit") or ""),
          "point_count": len(vals),
      }
    point_count = x_count or max_trace_pts
    plot_name = str(plot.get("plot_name") or "")
    title = str(plot.get("title") or "")
    label = plot_name or title or f"Plot {idx + 1}"
    x_name = str(plot.get("x_name") or "")
    x_unit = str(plot.get("x_unit") or "")
    steps_summary.append({
        "step_index": idx,
        "label": label,
        "x_name": x_name,
        "x_unit": x_unit,
        "point_count": point_count,
        "fields": fields,
    })
    plots_summary.append({
        "plot_index": idx,
        "title": title,
        "plot_name": plot_name,
        "x_name": x_name,
        "x_unit": x_unit,
        "point_count": point_count,
        "trace_names": trace_names,
    })

  return {
      "status": "ok",
      "scene_id": scene_id,
      "sim_type": "waveforms",
      "solver": solver,
      "steps": steps_summary,
      "plots": plots_summary,
  }


def record_open_scene(
    open_scenes: MutableSequence[dict[str, Any]],
    scene_id: str,
    manifest: Mapping[str, Any],
    active_tab: str,
    *,
    include_runtime_fields: bool = False,
) -> None:
  """Adds or updates an open document tab entry in `open_scenes`."""
  source_meta = manifest.get("source")
  tool = (
      str(source_meta.get("tool") or "")
      if isinstance(source_meta, Mapping)
      else ""
  )
  entry: dict[str, Any] = {
      "scene_id": scene_id,
      "title": str(manifest.get("title") or scene_id),
      "default_tab": active_tab,
      "tool": tool,
  }
  if include_runtime_fields:
    entry["active_tab"] = active_tab
    entry["updated_at"] = time.time()
  for idx, existing in enumerate(open_scenes):
    if existing.get("scene_id") == scene_id:
      open_scenes[idx] = entry
      return
  open_scenes.append(entry)


def close_open_scene_locked(
    sess: SessionStateProtocol,
    scene_id: str,
    *,
    tab_key: str = "default_tab",
) -> str:
  """Removes `scene_id` from `sess.open_scenes` under caller's lock.

  Args:
    sess: Active conversation session being mutated under lock.
    scene_id: Scene identifier to close.
    tab_key: Key read from the fallback tab entry (`default_tab` or
      `active_tab`).

  Returns:
    The replacement `scene_id` whose manifest should be hydrated outside the
    lock, or `""` if no fallback scene needs loading.
  """
  next_scene_id = ""
  sess.open_scenes = [
      s for s in sess.open_scenes if s.get("scene_id") != scene_id
  ]
  sess.picked_points_by_scene.pop(scene_id, None)
  if sess.scene_id == scene_id:
    sess.manifest = {}
    if sess.open_scenes:
      nxt = sess.open_scenes[-1]
      next_scene_id = str(nxt.get("scene_id") or "")
      sess.scene_id = next_scene_id
      sess.active_tab = str(nxt.get(tab_key) or "3d")
    else:
      sess.scene_id = ""
  sess.updated_at = time.time()
  return next_scene_id


def load_manifest_for_scene(
    scene_id: str,
    *,
    read_bundle_file: Callable[[str, str], pathlib.Path | None],
    transform: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
  """Loads `manifest.json` for `scene_id` via `read_bundle_file` if present.

  Args:
    scene_id: Scene identifier to load.
    read_bundle_file: Callable returning the bundle file path or `None`.
    transform: Optional post-processing function applied to the parsed manifest
      dict. Passing `None` returns the parsed dict directly.

  Returns:
    Parsed manifest dict, or `{}` if missing or unreadable.
  """
  if not scene_id:
    return {}
  manifest_path = read_bundle_file(scene_id, "manifest.json")
  if manifest_path is None:
    return {}
  try:
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if isinstance(data, Mapping):
      parsed = dict(data)
      return transform(parsed) if transform is not None else parsed
    return {}
  except (OSError, ValueError):
    return {}


def build_loaded_scene_reply(
    *,
    conversation_id: str,
    scene_id: str,
    manifest: Mapping[str, Any],
    active_tab: str,
    mode: str = "",
    sessions: Sequence[Mapping[str, Any]] | None = None,
    fallback_title_to_scene_id: bool = False,
) -> dict[str, Any]:
  """Builds the standard reply dictionary after committing a loaded scene.

  Args:
    conversation_id: Normalized conversation ID.
    scene_id: Loaded `.gcv` scene ID.
    manifest: Scene manifest dictionary.
    active_tab: Resolved active viewer tab.
    mode: Optional mode string (e.g. `unified_mcp_app`) included when non-empty.
    sessions: Optional open-tab snapshot list included when not `None`.
    fallback_title_to_scene_id: When True, falls back to `scene_id` if manifest
      title is empty.

  Returns:
    Standard scene-loaded reply dictionary.
  """
  handoff = manifest.get("native_handoff")
  degraded_reasons = (
      list(handoff.get("degraded_reasons") or ())
      if isinstance(handoff, Mapping)
      else []
  )
  title = (
      str(manifest.get("title") or scene_id)
      if fallback_title_to_scene_id
      else manifest.get("title", "")
  )
  reply: dict[str, Any] = {
      "status": "ok",
      "conversation_id": conversation_id,
      "scene_id": scene_id,
      "active_tab": active_tab,
      "title": title,
      "tabs": (
          list(manifest.get("tabs") or ())
          if fallback_title_to_scene_id
          else manifest.get("tabs", [])
      ),
      "node_count": len(manifest.get("nodes") or ()),
  }
  if mode:
    reply["mode"] = mode
  if sessions is not None:
    reply["sessions"] = list(sessions)
  if degraded_reasons:
    reply["degraded_reasons"] = degraded_reasons
  return reply


def resolve_demo_id(
    stripped: str, demo_catalog: Sequence[Mapping[str, Any]]
) -> str | None:
  """Resolves a `demo:<id>` or bare demo catalog ID, or returns `None`.

  Args:
    stripped: Trimmed `path_or_demo` string.
    demo_catalog: Sequence of demo catalog descriptors containing `"id"`.

  Returns:
    Matched demo identifier string, or `None` if `stripped` is a file path.
  """
  if stripped.startswith("demo:"):
    return stripped.removeprefix("demo:").strip()
  demo_ids = {d["id"] for d in demo_catalog}
  if stripped in demo_ids:
    return stripped
  return None


def run_single_flight_ingest(
    inflight_loads: MutableMapping[str, tuple[threading.Event, dict[str, Any]]],
    lock: threading.Lock,
    *,
    inflight_key: str,
    extract_fn: Callable[[], dict[str, Any]],
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    wait_timeout_s: float | None = None,
    heartbeat_interval_s: float = 1.5,
    timeout_label: str = "",
) -> dict[str, Any]:
  """Deduplicates concurrent extractions sharing the same `inflight_key`.

  Args:
    inflight_loads: Shared map of `inflight_key -> (event, result_holder)`.
    lock: Lock guarding `inflight_loads`.
    inflight_key: Deduplication key for the requested extraction.
    extract_fn: Leader callable performing the extraction.
    on_progress: Optional progress/heartbeat callback for waiting followers.
      Passing `None` disables follower heartbeats.
    wait_timeout_s: Optional total follower wait timeout in seconds. Passing
      `None` waits indefinitely while emitting periodic heartbeats.
    heartbeat_interval_s: Interval between follower heartbeat waits when
      `wait_timeout_s` is `None`.
    timeout_label: Label included in `TimeoutError` if `wait_timeout_s` elapses.

  Returns:
    Extraction result dictionary returned by `extract_fn`.

  Raises:
    TimeoutError: If `wait_timeout_s` elapses before the leader finishes.
    Exception: Re-raises any exception raised by `extract_fn`.
  """
  is_leader = False
  with lock:
    existing = inflight_loads.get(inflight_key)
    if existing is None:
      done_ev = threading.Event()
      holder: dict[str, Any] = {}
      inflight_loads[inflight_key] = (done_ev, holder)
      is_leader = True
    else:
      done_ev, holder = existing

  if is_leader:
    try:
      result = extract_fn()
      holder["result"] = result
      return result
    except Exception as err:  # pylint: disable=broad-exception-caught
      holder["error"] = err
      raise
    finally:
      done_ev.set()
      with lock:
        inflight_loads.pop(inflight_key, None)

  if wait_timeout_s is None:
    while not done_ev.wait(timeout=heartbeat_interval_s):
      if on_progress is not None:
        on_progress({"phase": "waiting_inflight", "done": 0, "total": 0})
  else:
    done_ev.wait(timeout=wait_timeout_s)
  if "error" in holder:
    raise holder["error"]
  if "result" not in holder:
    raise TimeoutError(
        f"Timed out waiting for in-flight load of {timeout_label!r}."
    )
  return holder["result"]


def append_picked_point_locked(
    sess: SessionStateProtocol,
    *,
    point_mm: list[float],
    normal: list[float],
    body_id: str,
    part_name: str,
    raw_label: str,
    explicit_id: str,
    strip_label: bool = False,
    max_picks: int = 200,
) -> tuple[PickedPointRecord, list[dict[str, Any]]]:
  """Appends a validated 3D pick to `sess` under the caller's lock."""
  resolved_part_name = part_name
  if not resolved_part_name and body_id:
    for node in sess.manifest.get("nodes") or ():
      if (
          isinstance(node, Mapping)
          and str(node.get("node_id") or "") == body_id
      ):
        resolved_part_name = str(node.get("name") or "")
        break
  label = str(raw_label or resolved_part_name or body_id or "")
  if strip_label:
    label = label.strip()
  sess.pick_seq += 1
  pick_id = explicit_id or f"pick_{sess.pick_seq}"
  record: PickedPointRecord = {
      "id": pick_id,
      "point_mm": point_mm,
      "normal": normal,
      "body_id": body_id,
      "part_name": resolved_part_name,
      "label": label,
  }
  scene_picks = sess.picked_points_by_scene.setdefault(sess.scene_id, [])
  scene_picks.append(record)
  if len(scene_picks) > max_picks:
    del scene_picks[:-max_picks]
  sess.updated_at = time.time()
  return record, [dict(p) for p in scene_picks]


def slice_sim_volume(
    scene_id: str,
    plane_normal: tuple[float, float, float],
    plane_offset: float,
    *,
    read_bundle_file: Callable[[str, str], pathlib.Path | None],
    slice_tet_mesh_plane: Callable[..., dict[str, Any]],
    raise_if_missing: bool = False,
) -> dict[str, Any]:
  """Performs interior tetrahedral plane slicing on `sim_bundle.json`.

  Args:
    scene_id: Content-addressed scene bundle identifier.
    plane_normal: Section plane unit normal `(nx, ny, nz)`.
    plane_offset: Signed plane offset in millimeters along `plane_normal`.
    read_bundle_file: Callable resolving `(scene_id, filename)` to a path.
    slice_tet_mesh_plane: Slicing implementation accepting `(nodes_xyz, tets,
      scalars, plane_normal, plane_offset)`.
    raise_if_missing: When True, raises `FileNotFoundError` if `sim_bundle.json`
      is absent; otherwise returns an empty slice dictionary.

  Returns:
    Dictionary containing sliced `vertices`, `scalars`, and `triangle_count`.

  Raises:
    FileNotFoundError: If `raise_if_missing` is True and `sim_bundle.json` is
      absent.
  """
  sim_path = read_bundle_file(scene_id, "sim_bundle.json")
  if sim_path is None:
    if raise_if_missing:
      raise FileNotFoundError(f"No simulation bundle for scene '{scene_id}'")
    return {"vertices": [], "scalars": [], "triangle_count": 0}
  sim = json.loads(sim_path.read_text(encoding="utf-8"))
  vol = sim.get("volume_tets")
  if not isinstance(vol, Mapping):
    return {"vertices": [], "scalars": [], "triangle_count": 0}
  nodes_xyz = [
      (float(p[0]), float(p[1]), float(p[2]))
      for p in vol.get("nodes_xyz") or ()
      if isinstance(p, Sequence) and len(p) >= 3
  ]
  tets = [
      (int(t[0]), int(t[1]), int(t[2]), int(t[3]))
      for t in vol.get("tets") or ()
      if isinstance(t, Sequence) and len(t) >= 4
  ]
  scalars = [float(v) for v in vol.get("scalars") or ()]
  return slice_tet_mesh_plane(
      nodes_xyz, tets, scalars, plane_normal, plane_offset
  )


def inspect_scene(
    *,
    conversation_id: str,
    scene_id: str,
    manifest: Mapping[str, Any],
    active_tab: str,
    picked_points: Sequence[Mapping[str, Any]],
    last_picked: Mapping[str, Any] | None,
    query: str,
    options: Mapping[str, Any] | None,
    read_bundle_file: Callable[[str, str], pathlib.Path | None],
    slice_sim_volume_fn: Callable[
        [str, tuple[float, float, float], float], dict[str, Any]
    ],
    get_available_demos: Callable[[], list[str]],
    attach_picks_to_all: bool = False,
    include_picked_points: bool = True,
) -> dict[str, Any]:
  """Builds compact scene inspection payloads across all query modes.

  Args:
    conversation_id: Session conversation identifier.
    scene_id: Active scene identifier, or `""` when no scene is loaded.
    manifest: Active scene manifest mapping.
    active_tab: Active viewer tab name.
    picked_points: Normalized or raw picked points for `scene_id`.
    last_picked: Last picked point dict, or `None` when none exist.
    query: Inspection mode (`summary`, `mates`, `sim_stats`, `ecad_summary`,
      `section`, `measure`, `picked_points`, or `picks`).
    options: Optional mode-specific query parameters. Passing `None` uses empty
      defaults.
    read_bundle_file: Callable resolving `(scene_id, filename)` to a path.
    slice_sim_volume_fn: Callable slicing tetrahedral volume meshes.
    get_available_demos: Lazy callable returning available demo IDs.
    attach_picks_to_all: When True, attaches (or omits when
      `include_picked_points=False`) `picked_points`/`last_picked_point` on all
      non-`picked_points` responses. When False, includes them only on `empty`
      and `summary` responses.
    include_picked_points: Controls whether `picked_points`/`last_picked_point`
      are attached when `attach_picks_to_all` is True.

  Returns:
    Dictionary containing the query inspection result.
  """
  opts = dict(options or {})
  picks_list = [dict(p) for p in picked_points]
  last_pick_copy = dict(last_picked) if last_picked is not None else None

  def _finalize(payload: dict[str, Any]) -> dict[str, Any]:
    if not attach_picks_to_all:
      return payload
    if include_picked_points:
      payload["picked_points"] = picks_list
      payload["last_picked_point"] = last_pick_copy
    else:
      payload.pop("picked_points", None)
      payload.pop("last_picked_point", None)
    return payload

  if query in ("picked_points", "picks"):
    return {
        "status": "ok",
        "conversation_id": conversation_id,
        "scene_id": scene_id,
        "picked_points": picks_list,
        "last_picked_point": last_pick_copy,
        "count": len(picks_list),
    }

  if not scene_id:
    empty_payload: dict[str, Any] = {
        "status": "empty",
        "conversation_id": conversation_id,
        "available_demos": get_available_demos(),
    }
    if not attach_picks_to_all:
      empty_payload["picked_points"] = picks_list
      empty_payload["last_picked_point"] = last_pick_copy
    return _finalize(empty_payload)

  if query == "mates":
    kin_path = read_bundle_file(scene_id, "kinematics.json")
    kin = (
        json.loads(kin_path.read_text(encoding="utf-8"))
        if kin_path is not None
        else {}
    )
    return _finalize({
        "status": "ok",
        "scene_id": scene_id,
        "diagnostics": kin.get("diagnostics", {}),
        "mates": kin.get("mates", []),
    })

  if query == "sim_stats":
    sim_path = read_bundle_file(scene_id, "sim_bundle.json")
    if sim_path is None:
      wave_path = read_bundle_file(
          scene_id, "waveforms.json"
      ) or read_bundle_file(scene_id, "spice_bundle.json")
      if wave_path is not None:
        return _finalize(
            summarize_waveform_sim_stats(scene_id, wave_path, manifest)
        )
    sim = (
        json.loads(sim_path.read_text(encoding="utf-8"))
        if sim_path is not None
        else {}
    )
    steps_summary = [
        {
            "step_index": s.get("step_index"),
            "label": s.get("label"),
            "fields": {
                fk: {
                    "min": fv.get("min"),
                    "max": fv.get("max"),
                    "unit": fv.get("unit"),
                }
                for fk, fv in (s.get("fields") or {}).items()
            },
        }
        for s in sim.get("steps") or []
    ]
    return _finalize({
        "status": "ok",
        "scene_id": scene_id,
        "sim_type": sim.get("sim_type", ""),
        "solver": sim.get("solver", ""),
        "steps": steps_summary,
    })

  if query == "ecad_summary":
    ecad_path = read_bundle_file(scene_id, "ecad.json")
    ecad = (
        json.loads(ecad_path.read_text(encoding="utf-8"))
        if ecad_path is not None
        else {}
    )
    return _finalize({
        "status": "ok",
        "scene_id": scene_id,
        "has_ecad": bool(ecad),
        "layer_count": len(ecad.get("layers") or ()),
        "component_count": len(ecad.get("components") or ()),
        "trace_count": len(ecad.get("traces") or ()),
        "via_count": len(ecad.get("vias") or ()),
        "net_count": len(ecad.get("nets") or ()),
    })

  if query == "section":
    normal_raw = coerce_vec3(opts.get("normal")) or [0.0, 1.0, 0.0]
    normal = (normal_raw[0], normal_raw[1], normal_raw[2])
    offset = float(opts.get("offset", 0.0))
    sim_path = read_bundle_file(scene_id, "sim_bundle.json")
    if sim_path is not None:
      return _finalize({
          "status": "ok",
          "scene_id": scene_id,
          "section": slice_sim_volume_fn(scene_id, normal, offset),
      })
    return _finalize({
        "status": "ok",
        "scene_id": scene_id,
        "section": {"normal": list(normal), "offset": offset},
        "bbox_min_mm": manifest.get("bbox_min_mm"),
        "bbox_max_mm": manifest.get("bbox_max_mm"),
    })

  if query == "measure":
    nodes = manifest.get("nodes") or ()
    part_a = str(opts.get("node_a") or "")
    part_b = str(opts.get("node_b") or "")
    nodes_by_id = {
        str(n.get("node_id") or ""): n for n in nodes if isinstance(n, Mapping)
    }
    if part_a in nodes_by_id and part_b in nodes_by_id:
      na, nb = nodes_by_id[part_a], nodes_by_id[part_b]
      ca = [
          0.5 * (float(na["bbox_min_mm"][i]) + float(na["bbox_max_mm"][i]))
          for i in range(3)
      ]
      cb = [
          0.5 * (float(nb["bbox_min_mm"][i]) + float(nb["bbox_max_mm"][i]))
          for i in range(3)
      ]
      dx, dy, dz = cb[0] - ca[0], cb[1] - ca[1], cb[2] - ca[2]
      dist = math.sqrt(dx * dx + dy * dy + dz * dz)
      return _finalize({
          "status": "ok",
          "scene_id": scene_id,
          "node_a": part_a,
          "node_b": part_b,
          "center_distance_mm": round(dist, 4),
          "delta_xyz_mm": [round(dx, 4), round(dy, 4), round(dz, 4)],
      })
    return _finalize({
        "status": "ok",
        "scene_id": scene_id,
        "bbox_min_mm": manifest.get("bbox_min_mm"),
        "bbox_max_mm": manifest.get("bbox_max_mm"),
        "node_ids": list(nodes_by_id.keys()),
    })

  summary_payload: dict[str, Any] = {
      "status": "ok",
      "conversation_id": conversation_id,
      "scene_id": scene_id,
      "title": manifest.get("title", ""),
      "active_tab": active_tab,
      "tabs": manifest.get("tabs", []),
      "source": manifest.get("source", {}),
      "node_count": len(manifest.get("nodes") or ()),
      "pmi_count": len(manifest.get("pmi_annotations") or ()),
      "native_handoff": manifest.get("native_handoff", {}),
  }
  if not attach_picks_to_all:
    summary_payload["picked_points"] = picks_list
    summary_payload["last_picked_point"] = last_pick_copy
  return _finalize(summary_payload)
