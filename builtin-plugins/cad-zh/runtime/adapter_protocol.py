"""Typed adapter protocol, suite configuration, and static session composition.

Defines `AdapterProtocol` (`typing.Protocol`), the immutable `SuiteConfig`
dataclass grouping `WindowsPoolAdapterBase` configuration, and `KernelClient`,
a static composition wrapper that replaces dynamic runtime mixin/subclass
synthesis (`type(..., (_GemCad*SessionMixin, base_cls), {})`).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import dataclasses
import json
import os
import re
import threading
import time
from typing import Any, Generic, Protocol, TypeVar, runtime_checkable

import registry

DEFAULT_IDLE_RELEASE_S = 600.0
DEFAULT_WINDOWS_PROVISIONER_SCRIPT = "gemcad/provision_multicad_windows.ps1"
_SAFE_CONVERSATION_ID_RE = re.compile(r"[^a-zA-Z0-9_-]+")
SessionT = TypeVar("SessionT")


@runtime_checkable
class AdapterProtocol(Protocol):
  """Structural protocol implemented by each engineering backend in GemCAD."""

  @property
  def name(self) -> str:
    """Short lowercase adapter identifier (e.g. `'catia'`, `'autodesk'`)."""
    ...

  @property
  def display_name(self) -> str:
    """Human-readable adapter title."""
    ...

  @property
  def description(self) -> str:
    """One-line summary of the engineering tool adapter."""
    ...

  def list_tools(self) -> list[dict[str, Any]]:
    """Returns MCP tool schema dicts provided by this adapter."""
    ...

  def owns_tool(self, tool_name: str) -> bool:
    """Returns True if `tool_name` belongs to this adapter."""
    ...

  def call_tool(
      self,
      conversation_id: str,
      tool_name: str,
      arguments: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Executes `tool_name` for `conversation_id` and returns a JSON dict."""
    ...

  def setup(
      self,
      conversation_id: str,
      params: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Runs guided onboarding, preflight checks, and worker provisioning."""
    ...

  def session_control(
      self,
      conversation_id: str,
      action: str,
      params: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Performs session lifecycle ops (`info`, `release`, `reload_tools`)."""
    ...

  def status(
      self,
      conversation_id: str = "default",
      probe_workers: bool = True,
  ) -> dict[str, Any]:
    """Returns live health, worker slot, and source-sync metadata."""
    ...

  def reap_idle_sessions(self) -> list[str]:
    """Releases worker leases that have exceeded their idle timeout."""
    ...

  def close_all(self) -> None:
    """Releases all active sessions held by this adapter."""
    ...


@runtime_checkable
class StatefulSessionProtocol(Protocol):
  """Structural protocol for suite stateful session instances."""

  worker_ports: Sequence[int]
  lock_dir: str
  scratch_dir: str
  leased_port: int
  leased_slot: int

  def as_gemcad_tool_list(self) -> Sequence[Callable[..., Any]]:
    """Returns bound tool callables exposed by this session."""
    ...

  def close(self) -> None:
    """Releases any held locks or worker leases."""
    ...


@dataclasses.dataclass(frozen=True)
class SuiteConfig:
  """Immutable configuration for a `WindowsPoolAdapterBase` suite.

  Replaces the 29 ad-hoc class attributes previously scattered across pool
  adapter subclasses with a single typed configuration object.

  Attributes:
    suite_name: Short lowercase suite identifier (e.g. `'catia'`).
    display_name: Human-readable suite title.
    backend_env_var: Environment variable overriding the default backend.
    cloudtop_ports: Default local loopback ports for Cloudtop worker slots.
    remote_base_port: Starting remote port on Windows for SSH forwarding.
    xbox_ports: Default loopback ports for XBox headless worker slots.
    default_idle_release_s: Default idle lease timeout in seconds.
    health_probe_timeout_s: Timeout in seconds for pool `/health` probes.
    preflight_probe_timeout_s: Timeout in seconds for remote preflight probes.
    preflight_local_probe_timeout_s: Timeout in seconds for local Windows
      preflight probes.
    preflight_post_deploy_timeout_s: Timeout in seconds for post-deploy probes.
    preflight_forward_before_first_probe: Whether to forward SSH ports before
      the initial preflight health probe.
    preflight_record_tunnel_failure_cooldown: Whether tunnel failures arm the
      auto-deploy failure cooldown.
    preflight_return_on_deploy_failure: Whether failed auto-deploy returns a
      structured `worker_unreachable` payload.
    preflight_include_uplink_disconnected: Whether `needs_ssh_reconnect`
      payloads include `uplink_disconnected=True`.
    session_class_attr: Attribute name of the stateful session class on the
      loaded tools module.
    daemon_py_attr: Attribute name of the daemon Python source constant on the
      loaded tools module.
    daemon_version_attr: Attribute name of the daemon version constant on the
      loaded tools module.
    legacy_tool_aliases: Deprecated tool names still recognized by `owns_tool`.
    sync_windows_host_on_session: Whether `_get_or_create_session` syncs
      `windows_host` and `is_local_windows` onto the session.
    rebind_sessions_on_reload: Whether hot-reloading the tools module rebinds
      existing active sessions.
    drop_none_with_non_none_default: Whether argument coercion drops `None`
      values when the parameter has a non-`None` default.
    fill_none_defaults: Whether argument coercion fills `None` defaults.
    pool_probe_uses_busy: Whether `_probe_pool` excludes `busy_executing` slots
      from `available_slots_count`.
    slot_include_installed: Whether `_format_pool_slot` includes `installed`.
    slot_include_bridge_only: Whether `_format_pool_slot` includes
      `bridge_only`.
    slot_include_busy_executing: Whether `_format_pool_slot` includes
      `busy_executing`.
    setup_early_return_on_needs_windows_host: Whether `setup()` returns early
      when `bootstrap_report.status == 'needs_windows_host'`.
    setup_deploy_allows_local_windows: Whether `setup()` allows local Windows
      daemon deployment when `windows_host` is unset.
    provisioner_script: Relative path to the Windows provisioner script.
    use_static_composition: When True, instantiates the session directly and
      wraps it in `KernelClient` instead of dynamically synthesizing a
      `_BoundSession` subclass.
  """

  suite_name: str = ""
  display_name: str = ""
  backend_env_var: str = ""
  cloudtop_ports: tuple[int, ...] = ()
  remote_base_port: int = 0
  xbox_ports: tuple[int, ...] = ()
  default_idle_release_s: float = DEFAULT_IDLE_RELEASE_S
  health_probe_timeout_s: float = 1.2
  preflight_probe_timeout_s: float = 2.5
  preflight_local_probe_timeout_s: float = 2.5
  preflight_post_deploy_timeout_s: float = 2.5
  preflight_forward_before_first_probe: bool = True
  preflight_record_tunnel_failure_cooldown: bool = True
  preflight_return_on_deploy_failure: bool = True
  preflight_include_uplink_disconnected: bool = True
  session_class_attr: str = ""
  daemon_py_attr: str = ""
  daemon_version_attr: str = ""
  legacy_tool_aliases: frozenset[str] = frozenset()
  sync_windows_host_on_session: bool = True
  rebind_sessions_on_reload: bool = True
  drop_none_with_non_none_default: bool = False
  fill_none_defaults: bool = False
  pool_probe_uses_busy: bool = True
  slot_include_installed: bool = True
  slot_include_bridge_only: bool = True
  slot_include_busy_executing: bool = True
  setup_early_return_on_needs_windows_host: bool = True
  setup_deploy_allows_local_windows: bool = True
  provisioner_script: str = DEFAULT_WINDOWS_PROVISIONER_SCRIPT
  use_static_composition: bool = True


class KernelClient:
  """Static typed composition wrapper around a suite's stateful session.

  Replaces dynamic `type(..., (_GemCad*SessionMixin, base_cls), {})` and
  per-call `_BoundSession` subclass generation with explicit delegation.

  Attributes:
    session: Underlying suite stateful session instance.
    backend: Execution backend (`'cloudtop'` or `'xbox'`).
    lock_dir: Slot lock directory bound to this client.
  """

  def __init__(
      self,
      *,
      session: Any,
      backend: str,
      lock_dir: str,
      before_lease: Callable[[Any], None] | None = None,
      legacy_tool_aliases: frozenset[str] = frozenset(),
  ) -> None:
    """Initializes a `KernelClient` wrapping an instantiated session."""
    self.session: Any = session
    self.backend: str = backend
    self.lock_dir: str = lock_dir
    self._before_lease: Callable[[Any], None] | None = before_lease
    self._legacy_tool_aliases: frozenset[str] = frozenset(legacy_tool_aliases)
    self._allowed_tool_names: frozenset[str] = self._collect_tool_names(session)

  @staticmethod
  def _collect_tool_names(session: Any) -> frozenset[str]:
    """Collects exposed tool names from `session.as_gemcad_tool_list()`."""
    names: set[str] = set()
    for method in session.as_gemcad_tool_list():
      name = getattr(method, "__name__", None)
      if not isinstance(name, str) or not name:
        name = getattr(method, "_mock_name", None)
      if isinstance(name, str) and name:
        names.add(name)
    return frozenset(names)

  @classmethod
  def create(
      cls,
      session_cls: Callable[..., Any],
      *,
      backend: str,
      worker_ports: Sequence[int],
      lock_dir: str,
      scratch_dir: str,
      preferred_slot: int | None = None,
      extra_init_kwargs: Mapping[str, Any] | None = None,
      on_post_init: Callable[[Any, str], None] | None = None,
      before_lease: Callable[[Any], None] | None = None,
      legacy_tool_aliases: frozenset[str] = frozenset(),
  ) -> KernelClient:
    """Instantiates `session_cls` directly and wraps it in `KernelClient`.

    Args:
      session_cls: Concrete stateful session class from the suite tools module.
      backend: Target execution backend (`'cloudtop'` or `'xbox'`).
      worker_ports: Ordered worker loopback ports for this backend.
      lock_dir: Slot lock directory path.
      scratch_dir: Per-conversation scratch directory path.
      preferred_slot: Optional preferred 0-based worker slot index.
      extra_init_kwargs: Optional suite-specific keyword arguments forwarded to
        `session_cls`.
      on_post_init: Optional hook invoked with `(session, backend)` after
        instantiation.
      before_lease: Optional callback invoked with `session` before acquiring a
        new worker lease.
      legacy_tool_aliases: Deprecated tool method names still permitted for
        dispatch on `session`.

    Returns:
      A configured `KernelClient` wrapping the instantiated session.
    """
    init_kwargs: dict[str, Any] = {
        "worker_ports": worker_ports,
        "lock_dir": lock_dir,
        "scratch_dir": scratch_dir,
    }
    if preferred_slot is not None:
      init_kwargs["preferred_slot"] = preferred_slot
    if extra_init_kwargs:
      init_kwargs.update(extra_init_kwargs)
    session = session_cls(**init_kwargs)
    if on_post_init is not None:
      on_post_init(session, backend)
    return cls(
        session=session,
        backend=backend,
        lock_dir=lock_dir,
        before_lease=before_lease,
        legacy_tool_aliases=legacy_tool_aliases,
    )

  def prepare_lease(self) -> None:
    """Runs pre-lease hooks and ensures `lock_dir` exists when unleased."""
    leased = int(
        getattr(self.session, "leased_port", 0)
        or getattr(self.session, "_leased_port", 0)
        or 0
    )
    if leased > 0:
      return
    if self._before_lease is not None:
      self._before_lease(self.session)
    if self.lock_dir:
      self.session.lock_dir = self.lock_dir
      os.makedirs(self.lock_dir, exist_ok=True)

  def ensure_lease(self) -> int:
    """Ensures port forwards, lock directory, and worker lease are active."""
    leased = int(
        getattr(self.session, "leased_port", 0)
        or getattr(self.session, "_leased_port", 0)
        or 0
    )
    if leased > 0:
      return leased
    self.prepare_lease()
    raw_ensure = getattr(self.session, "_ensure_lease", None)
    if callable(raw_ensure):
      return int(raw_ensure())
    return 0

  def as_gemcad_tool_list(self) -> Sequence[Callable[..., Any]]:
    """Returns the bound tool callables exposed by the wrapped session."""
    return self.session.as_gemcad_tool_list()

  def call_tool(self, tool_name: str, kwargs: Mapping[str, Any]) -> Any:
    """Dispatches `tool_name` with coerced `kwargs` to the wrapped session."""
    if (
        tool_name not in self._allowed_tool_names
        and tool_name not in self._legacy_tool_aliases
    ):
      self._allowed_tool_names |= self._collect_tool_names(self.session)
    if (
        tool_name not in self._allowed_tool_names
        and tool_name not in self._legacy_tool_aliases
    ):
      raise ValueError(f"Unknown tool: {tool_name!r}")
    method = getattr(self.session, tool_name, None)
    if not callable(method):
      raise ValueError(f"Unknown tool: {tool_name!r}")
    return method(**kwargs)

  def close(self) -> None:
    """Releases any held worker leases or locks on the wrapped session."""
    self.session.close()


@dataclasses.dataclass
class ManagedSession(Generic[SessionT]):
  """Per-conversation stateful session wrapper with idle-reap tracking."""

  conversation_id: str
  session: SessionT
  last_used_monotonic: float = dataclasses.field(default_factory=time.monotonic)
  idle_auto_released: bool = False


class ManagedSessionAdapterBase(Generic[SessionT]):
  """Shared session-registry, schema, and lifecycle base for non-pool adapters."""

  _TOOL_METHOD_NAMES: tuple[str, ...] = ()
  _REAP_SKIP_NONPOSITIVE_TTL: bool = False
  _REAP_REMOVE_SESSION: bool = False
  _SESSION_CONTROL_INCLUDE_ADAPTER: bool = False
  _SESSION_CONTROL_REJECT_UNKNOWN: bool = False
  _UNKNOWN_ACTION_LABEL: str = ""

  _idle_release_s: float
  _sessions_lock: threading.RLock
  _sessions: dict[str, ManagedSession[SessionT]]
  _tool_schemas: list[dict[str, Any]]
  _tool_names: set[str]

  def _init_managed_sessions(self, *, idle_release_s: float) -> None:
    """Initializes session registry state and builds MCP tool schemas."""
    self._idle_release_s = float(idle_release_s)
    self._sessions_lock = threading.RLock()
    self._sessions = {}
    self._tool_schemas = []
    self._tool_names = set()
    self._rebuild_tool_schemas()

  @property
  def name(self) -> str:
    """Short lowercase adapter identifier."""
    raise NotImplementedError

  @staticmethod
  def _conversation_subdir(
      root: str,
      conversation_id: str,
      *,
      max_len: int = 64,
      create: bool = True,
  ) -> str:
    """Returns a sanitized per-conversation subdirectory under `root`."""
    safe_conv = (
        _SAFE_CONVERSATION_ID_RE.sub("_", conversation_id.strip())[:max_len]
        or "default"
    )
    path = os.path.join(root, safe_conv)
    if create:
      return registry.ensure_owner_only_dir(path)
    return path

  def _make_session(self, conversation_id: str) -> SessionT:
    """Creates a fresh stateful session instance for `conversation_id`."""
    raise NotImplementedError

  def _make_probe_session(self) -> SessionT:
    """Creates a temporary session instance for MCP tool schema introspection."""
    return self._make_session("_schema_probe")

  def _iter_probe_tool_callables(
      self, probe: SessionT
  ) -> Sequence[tuple[str | None, Callable[..., Any]]]:
    """Returns `(name_override, callable)` pairs to expose as MCP tools."""
    return [(name, getattr(probe, name)) for name in self._TOOL_METHOD_NAMES]

  def _rebuild_tool_schemas(self) -> None:
    """Introspects a probe session to populate `_tool_schemas` and `_tool_names`."""
    probe = self._make_probe_session()
    try:
      schemas: list[dict[str, Any]] = []
      names: set[str] = set()
      for name_override, fn in self._iter_probe_tool_callables(probe):
        schema = (
            registry.function_to_mcp_schema(fn, name_override=name_override)
            if name_override
            else registry.function_to_mcp_schema(fn)
        )
        schemas.append(schema)
        names.add(schema["name"])
      self._tool_schemas = schemas
      self._tool_names = names
    finally:
      close_fn = getattr(probe, "close", None)
      if callable(close_fn):
        close_fn()

  def _maybe_reload_if_stale(self) -> bool:
    """Optional hook for hot-reloading external tool modules before lookup."""
    return False

  def _monotonic_clock_s(self) -> float:
    """Returns monotonic seconds used for idle session timestamps."""
    return time.monotonic()

  def _get_or_create_session(
      self, conversation_id: str
  ) -> ManagedSession[SessionT]:
    """Returns the active managed session for `conversation_id`, creating one if needed."""
    with self._sessions_lock:
      existing = self._sessions.get(conversation_id)
      if existing is not None and not existing.idle_auto_released:
        return existing
      managed = ManagedSession(
          conversation_id=conversation_id,
          session=self._make_session(conversation_id),
          last_used_monotonic=self._monotonic_clock_s(),
          idle_auto_released=False,
      )
      self._sessions[conversation_id] = managed
      return managed

  def _touch_session(self, conversation_id: str) -> ManagedSession[SessionT]:
    """Gets or creates the session and refreshes its idle timestamp."""
    with self._sessions_lock:
      managed = self._get_or_create_session(conversation_id)
      managed.last_used_monotonic = self._monotonic_clock_s()
      managed.idle_auto_released = False
      return managed

  def list_tools(self) -> list[dict[str, Any]]:
    """Returns deep-copied MCP tool schema dicts provided by this adapter."""
    self._maybe_reload_if_stale()
    return [json.loads(json.dumps(schema)) for schema in self._tool_schemas]

  def owns_tool(self, tool_name: str) -> bool:
    """Returns True if `tool_name` belongs to this adapter."""
    self._maybe_reload_if_stale()
    return tool_name in self._tool_names

  def _release_session(self, conversation_id: str) -> bool:
    """Removes and closes `conversation_id`'s session; returns whether one existed."""
    with self._sessions_lock:
      managed = self._sessions.pop(conversation_id, None)
    if managed is not None:
      close_fn = getattr(managed.session, "close", None)
      if callable(close_fn):
        close_fn()
    return managed is not None

  def _session_control_info(self, conversation_id: str) -> dict[str, Any]:
    return self.status(conversation_id=conversation_id, probe_workers=False)

  def _session_control_ensure_tunnel(
      self, conversation_id: str
  ) -> dict[str, Any]:
    raise NotImplementedError

  def _session_control_release(
      self, conversation_id: str, was_active: bool
  ) -> dict[str, Any]:
    del conversation_id
    out: dict[str, Any] = {
        "status": "ok",
        "action": "release",
        "released": was_active,
    }
    if self._SESSION_CONTROL_INCLUDE_ADAPTER:
      out["adapter"] = self.name
    return out

  def _session_control_reload_tools(self) -> dict[str, Any]:
    self._rebuild_tool_schemas()
    out: dict[str, Any] = {
        "status": "ok",
        "action": "reload_tools",
        "tool_count": len(self._tool_schemas),
    }
    if self._SESSION_CONTROL_INCLUDE_ADAPTER:
      out["adapter"] = self.name
    return out

  def session_control(
      self,
      conversation_id: str,
      action: str,
      params: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Performs session lifecycle ops (`info`, `ensure_tunnel`, `release`, `reload_tools`)."""
    del params
    act = (action or "info").strip().lower()
    if act == "ensure_tunnel":
      return self._session_control_ensure_tunnel(conversation_id)
    if act == "release":
      was_active = self._release_session(conversation_id)
      return self._session_control_release(conversation_id, was_active)
    if act == "reload_tools":
      return self._session_control_reload_tools()
    if act == "info" or not self._SESSION_CONTROL_REJECT_UNKNOWN:
      return self._session_control_info(conversation_id)
    label = self._UNKNOWN_ACTION_LABEL or self.name
    return {
        "status": "error",
        "error": f"Unsupported {label} session action {act!r}.",
    }

  def status(
      self,
      conversation_id: str = "default",
      probe_workers: bool = True,
  ) -> dict[str, Any]:
    """Returns live readiness, configuration, and session metadata."""
    raise NotImplementedError

  def reap_idle_sessions(self) -> list[str]:
    """Releases idle sessions that have exceeded `_idle_release_s`."""
    if self._REAP_SKIP_NONPOSITIVE_TTL and self._idle_release_s <= 0:
      return []
    now = self._monotonic_clock_s()
    to_close: list[tuple[str, ManagedSession[SessionT]]] = []
    with self._sessions_lock:
      for conv_id, managed in list(self._sessions.items()):
        if managed.idle_auto_released:
          continue
        if (now - managed.last_used_monotonic) >= self._idle_release_s:
          managed.idle_auto_released = True
          if (
              self._REAP_REMOVE_SESSION
              and self._sessions.get(conv_id) is managed
          ):
            del self._sessions[conv_id]
          to_close.append((conv_id, managed))
    for _, managed in to_close:
      close_fn = getattr(managed.session, "close", None)
      if callable(close_fn):
        close_fn()
    return [conv_id for conv_id, _ in to_close]

  def close_all(self) -> None:
    """Closes and clears all active sessions."""
    with self._sessions_lock:
      sessions = list(self._sessions.values())
      self._sessions.clear()
    for managed in sessions:
      close_fn = getattr(managed.session, "close", None)
      if callable(close_fn):
        close_fn()
