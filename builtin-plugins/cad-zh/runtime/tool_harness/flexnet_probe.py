"""Shared pure-stdlib FlexNet (`lmutil lmstat`) fast license probing helper.

Provides fast TCP reachability pre-checks, bounded parallel `lmstat -f`
probing with `FLEXLM_TIMEOUT`, short-circuiting on the first healthy server,
and a thread-safe TTL cache per `(servers, feature)`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from concurrent import futures
import os
import re
import socket
import subprocess
import threading
import time
from typing import Any

DEFAULT_TCP_TIMEOUT_S = 2.0
DEFAULT_LMSTAT_TIMEOUT_S = 10.0
DEFAULT_FLEXLM_TIMEOUT_US = "3000000"
DEFAULT_CACHE_TTL_S = 60.0
DEFAULT_NEG_CACHE_TTL_S = 3.0

_SEAT_COUNTS_RE = re.compile(
    r"Total of (\d+) licenses? issued;\s+Total of (\d+) licenses? in use"
)
_FLEXNET_SERVER_UNREACHABLE_RE = re.compile(
    r"(?:flex(?:net|lm)\s+(?:licensing\s+)?error\s*[:(]?\s*-(?:15|16|96|97)\b"
    r"|lmf-(?:10015|13015|10016|13016)\b"
    r"|cannot\s+(?:connect\s+to|read\s+data\s+from)\s+license\s+server"
    r"|license\s+server\s+(?:machine|system)\s+is\s+down"
    r"|desired\s+vendor\s+daemon\s+is\s+down)",
    re.IGNORECASE,
)
_PROBE_CACHE_LOCK = threading.Lock()
_PROBE_CACHE: dict[
    tuple[tuple[str, ...], str, bool], tuple[float, dict[str, Any]]
] = {}


def is_flexnet_server_unreachable_error(text: str) -> bool:
  """Returns True when `text` contains a server-level FlexNet outage error.

  Matches FlexNet server and vendor-daemon outage errors (such as
  `FLEXnet ERROR(-15`/`-16`/`-96`/`-97`, `LMF-10015`, `LMF-13015`,
  `LMF-10016`, `LMF-13016`, `Cannot connect to license server`,
  `Cannot read data from license server`, `License server machine is down`,
  and `The desired vendor daemon is down`) where retrying additional product
  tiers against the same unhealthy server will only burn timeout budget.

  Args:
    text: Combined stdout, stderr, or journal text from a CAD tool invocation.

  Returns:
    True if a server-level FlexNet connectivity error is detected, else False.
  """
  return bool(text and _FLEXNET_SERVER_UNREACHABLE_RE.search(text))


def parse_server_spec(server: str) -> tuple[str, int] | None:
  """Parses a FlexNet `port@host` server string into `(host, port)`.

  Args:
    server: License server specification such as
      `'7788@localhost'`.

  Returns:
    A `(host, port)` tuple when valid, or `None` if `server` is not in valid
    `port@host` form with a TCP port in `1..65535`.
  """
  cleaned = (server or "").strip()
  if "@" not in cleaned:
    return None
  port_part, host_part = cleaned.split("@", 1)
  host = host_part.strip()
  if not host:
    return None
  try:
    port = int(port_part.strip())
  except ValueError:
    return None
  if not 1 <= port <= 65535:
    return None
  return host, port


def can_connect_tcp(
    host: str,
    port: int,
    timeout_s: float = DEFAULT_TCP_TIMEOUT_S,
) -> bool:
  """Checks whether a TCP connection to `(host, port)` succeeds promptly.

  Args:
    host: Target hostname or IP address.
    port: Target TCP port number.
    timeout_s: Socket connect timeout in seconds.

  Returns:
    True if the TCP connection succeeds within `timeout_s`, else False.
  """
  try:
    with socket.create_connection((host, int(port)), timeout=timeout_s):
      return True
  except OSError:
    return False


def clear_flexnet_probe_cache() -> None:
  """Clears the in-process FlexNet license probe TTL cache."""
  with _PROBE_CACHE_LOCK:
    _PROBE_CACHE.clear()


def probe_tcp_endpoints(
    servers: Sequence[str],
    *,
    timeout_s: float = DEFAULT_TCP_TIMEOUT_S,
    max_workers: int = 8,
) -> dict[str, bool]:
  """Probes TCP reachability for `port@host` servers in parallel without lmutil.

  Args:
    servers: Sequence of FlexNet `port@host` server specifications.
    timeout_s: Per-endpoint TCP connect timeout in seconds.
    max_workers: Maximum concurrent worker threads.

  Returns:
    Mapping from cleaned `port@host` server string to TCP reachability bool.
  """
  cleaned_specs: list[tuple[str, str, int]] = []
  seen: set[str] = set()
  for raw in servers:
    spec = (raw or "").strip()
    if not spec or spec in seen:
      continue
    parsed = parse_server_spec(spec)
    if parsed is None:
      continue
    seen.add(spec)
    cleaned_specs.append((spec, parsed[0], parsed[1]))

  if not cleaned_specs:
    return {}

  def _check(item: tuple[str, str, int]) -> tuple[str, bool]:
    spec, host, port = item
    return spec, can_connect_tcp(host, port, timeout_s=timeout_s)

  if len(cleaned_specs) == 1:
    spec, ok = _check(cleaned_specs[0])
    return {spec: ok}

  worker_count = max(1, min(int(max_workers), len(cleaned_specs)))
  with futures.ThreadPoolExecutor(max_workers=worker_count) as pool:
    return dict(pool.map(_check, cleaned_specs))


def probe_flexnet_server(
    lmutil: str,
    server: str,
    feature: str,
    *,
    env: Mapping[str, str] | None = None,
    tcp_timeout_s: float = DEFAULT_TCP_TIMEOUT_S,
    lmstat_timeout_s: float = DEFAULT_LMSTAT_TIMEOUT_S,
    flexlm_timeout_us: str = DEFAULT_FLEXLM_TIMEOUT_US,
    up_markers: Sequence[str] = (),
) -> dict[str, Any]:
  """Probes a single FlexNet license server with unconditional TCP pre-check.

  TCP reachability is always checked for `port@host` specs even when `lmutil`
  is absent (`""`). When `lmutil` is provided and TCP succeeds, runs `lmstat`.

  Args:
    lmutil: Path to the `lmutil` / `lmutil.exe` executable, or empty string for
      TCP-only reachability probing.
    server: FlexNet server specification (typically `port@host`).
    feature: FlexNet feature name to query via `lmstat -f`.
    env: Optional base environment mapping; `os.environ` is used when `None`.
    tcp_timeout_s: TCP pre-check timeout in seconds.
    lmstat_timeout_s: Subprocess timeout for `lmutil lmstat` in seconds.
    flexlm_timeout_us: Value for `FLEXLM_TIMEOUT` in microseconds.
    up_markers: Optional extra stdout substrings indicating the daemon is up.

  Returns:
    A dictionary summarizing reachability, seat counts, and raw output excerpt.
  """
  lmutil_clean = (lmutil or "").strip()
  has_lmutil = bool(lmutil_clean)
  parsed = parse_server_spec(server)
  if parsed is not None:
    host, port = parsed
    if not can_connect_tcp(host, port, timeout_s=tcp_timeout_s):
      return {
          "server": server,
          "feature": feature,
          "tcp_reachable": False,
          "reachable": False,
          "lmutil_found": has_lmutil,
          "seats_issued": 0,
          "seats_in_use": 0,
          "note": (
              f"TCP {host}:{port} not reachable within {tcp_timeout_s:.1f}s"
              " (skipped slow lmstat)."
          ),
      }

  if not has_lmutil:
    if parsed is not None:
      note = (
          f"TCP {parsed[0]}:{parsed[1]} reachable, but lmutil was not found"
          " (skipped lmstat)."
      )
    else:
      note = "lmutil was not found (skipped lmstat)."
    return {
        "server": server,
        "feature": feature,
        "tcp_reachable": parsed is not None,
        "reachable": False,
        "lmutil_found": False,
        "seats_issued": 0,
        "seats_in_use": 0,
        "note": note,
    }

  probe_env = dict(os.environ if env is None else env)
  probe_env["FLEXLM_TIMEOUT"] = str(flexlm_timeout_us)
  creationflags = (
      getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
  )
  try:
    proc = subprocess.run(
        [lmutil_clean, "lmstat", "-c", server, "-f", feature],
        env=probe_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=lmstat_timeout_s,
        check=False,
        creationflags=creationflags,
    )
    stdout_txt = proc.stdout or ""
    stderr_txt = proc.stderr or ""
    seat_match = _SEAT_COUNTS_RE.search(stdout_txt)
    vendor_or_server_down = (
        seat_match is None
        and is_flexnet_server_unreachable_error(f"{stdout_txt}\n{stderr_txt}")
    )
    reachable = seat_match is not None or (
        not vendor_or_server_down
        and (
            "license server UP" in stdout_txt
            or any(marker in stdout_txt for marker in up_markers)
        )
    )
    return {
        "server": server,
        "feature": feature,
        "tcp_reachable": True,
        "reachable": reachable,
        "lmutil_found": True,
        "seats_issued": int(seat_match.group(1)) if seat_match else 0,
        "seats_in_use": int(seat_match.group(2)) if seat_match else 0,
        "raw_excerpt": stdout_txt[-500:].strip(),
    }
  except FileNotFoundError as exc:
    return {
        "server": server,
        "feature": feature,
        "tcp_reachable": parsed is not None,
        "reachable": False,
        "lmutil_found": False,
        "seats_issued": 0,
        "seats_in_use": 0,
        "error": str(exc),
    }
  except (
      subprocess.TimeoutExpired,
      subprocess.SubprocessError,
      OSError,
  ) as exc:
    return {
        "server": server,
        "feature": feature,
        "tcp_reachable": True,
        "reachable": False,
        "lmutil_found": True,
        "seats_issued": 0,
        "seats_in_use": 0,
        "error": str(exc),
    }


def probe_flexnet_servers(
    lmutil: str,
    servers: Sequence[str],
    feature: str,
    *,
    env: Mapping[str, str] | None = None,
    tcp_timeout_s: float = DEFAULT_TCP_TIMEOUT_S,
    lmstat_timeout_s: float = DEFAULT_LMSTAT_TIMEOUT_S,
    flexlm_timeout_us: str = DEFAULT_FLEXLM_TIMEOUT_US,
    cache_ttl_s: float = DEFAULT_CACHE_TTL_S,
    force_refresh: bool = False,
    up_markers: Sequence[str] = (),
    max_workers: int = 4,
) -> dict[str, Any]:
  """Probes multiple FlexNet servers in parallel with short-circuit TTL cache.

  TCP reachability probing always runs across all `port@host` servers even when
  `lmutil` is empty/absent.

  Args:
    lmutil: Path to the `lmutil` / `lmutil.exe` executable, or empty string.
    servers: Ordered sequence of FlexNet `port@host` server specifications.
    feature: FlexNet feature name to query via `lmstat -f`.
    env: Optional base environment mapping; `os.environ` is used when `None`.
    tcp_timeout_s: Per-server TCP connect pre-check timeout in seconds.
    lmstat_timeout_s: Subprocess timeout for each `lmstat` call in seconds.
    flexlm_timeout_us: Value for `FLEXLM_TIMEOUT` in microseconds.
    cache_ttl_s: TTL in seconds for cached results per `(servers, feature)`.
    force_refresh: If True, bypasses the TTL cache and refreshes the entry.
    up_markers: Optional extra stdout substrings indicating the daemon is up.
    max_workers: Maximum concurrent worker threads for parallel probing.

  Returns:
    Dictionary describing the best reachable server (or first probed server if
    none are reachable), including `cached`, `lmutil_found`,
    `server_reachability`, and `servers_probed` diagnostics.
  """
  lmutil_clean = (lmutil or "").strip()
  has_lmutil = bool(lmutil_clean)
  server_tuple = tuple(s.strip() for s in servers if s and s.strip())
  if not server_tuple:
    return {
        "server": "",
        "feature": feature,
        "tcp_reachable": False,
        "reachable": False,
        "lmutil_found": has_lmutil,
        "seats_issued": 0,
        "seats_in_use": 0,
        "cached": False,
        "server_reachability": {},
        "note": "No FlexNet license servers configured.",
    }

  cache_key = (server_tuple, feature, has_lmutil)
  if not force_refresh and cache_ttl_s > 0:
    now_mono = time.monotonic()
    with _PROBE_CACHE_LOCK:
      cached = _PROBE_CACHE.get(cache_key)
      if cached is not None:
        hit_ttl_s = (
            cache_ttl_s
            if cached[1].get("reachable")
            else min(cache_ttl_s, DEFAULT_NEG_CACHE_TTL_S)
        )
        if (now_mono - cached[0]) < hit_ttl_s:
          hit = dict(cached[1])
          hit["cached"] = True
          return hit

  results_by_server: dict[str, dict[str, Any]] = {}
  chosen: dict[str, Any] | None = None

  if len(server_tuple) == 1:
    only_server = server_tuple[0]
    only_result = probe_flexnet_server(
        lmutil_clean,
        only_server,
        feature,
        env=env,
        tcp_timeout_s=tcp_timeout_s,
        lmstat_timeout_s=lmstat_timeout_s,
        flexlm_timeout_us=flexlm_timeout_us,
        up_markers=up_markers,
    )
    results_by_server[only_server] = only_result
    chosen = only_result
  else:
    worker_count = max(1, min(int(max_workers), len(server_tuple)))
    pool = futures.ThreadPoolExecutor(max_workers=worker_count)
    try:
      future_to_server = {
          pool.submit(
              probe_flexnet_server,
              lmutil_clean,
              srv,
              feature,
              env=env,
              tcp_timeout_s=tcp_timeout_s,
              lmstat_timeout_s=lmstat_timeout_s,
              flexlm_timeout_us=flexlm_timeout_us,
              up_markers=up_markers,
          ): srv
          for srv in server_tuple
      }
      for fut in futures.as_completed(future_to_server):
        srv = future_to_server[fut]
        try:
          res = fut.result()
        except Exception as exc:  # pylint: disable=broad-exception-caught
          res = {
              "server": srv,
              "feature": feature,
              "tcp_reachable": False,
              "reachable": False,
              "lmutil_found": has_lmutil,
              "seats_issued": 0,
              "seats_in_use": 0,
              "error": str(exc),
          }
        results_by_server[srv] = res
        if res.get("reachable"):
          chosen = res
          break
    finally:
      pool.shutdown(wait=False, cancel_futures=True)

  if chosen is None:
    for srv in server_tuple:
      cand = results_by_server.get(srv)
      if cand is not None and cand.get("tcp_reachable"):
        chosen = cand
        break
  if chosen is None:
    chosen = results_by_server.get(
        server_tuple[0],
        {
            "server": server_tuple[0],
            "feature": feature,
            "tcp_reachable": False,
            "reachable": False,
            "lmutil_found": has_lmutil,
            "seats_issued": 0,
            "seats_in_use": 0,
        },
    )

  payload: dict[str, Any] = dict(chosen)
  payload["cached"] = False
  payload.setdefault("lmutil_found", has_lmutil)
  payload["server_reachability"] = {
      srv: bool(results_by_server[srv].get("tcp_reachable"))
      for srv in server_tuple
      if srv in results_by_server
  }
  payload["servers_probed"] = [
      dict(results_by_server[srv])
      for srv in server_tuple
      if srv in results_by_server
  ]
  if cache_ttl_s > 0:
    with _PROBE_CACHE_LOCK:
      _PROBE_CACHE[cache_key] = (time.monotonic(), dict(payload))
  return payload
