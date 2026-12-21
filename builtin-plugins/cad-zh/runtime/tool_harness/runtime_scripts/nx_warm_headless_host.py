"""Warm headless Siemens NX `run_journal.exe` loopback HTTP host."""

from __future__ import annotations

import ctypes
import gc
from http import server as http_server
import importlib
import importlib.util
import json
import math
import os
import pathlib
import secrets
import sys
import time
import traceback
from typing import Any

# pylint: disable=g-import-not-at-top
try:
  from tool_harness import daemon_http_core  # type: ignore[import-not-found]
except ImportError:
  try:
    _dhc_mod = importlib.import_module("daemon_http_core")
  except ImportError:
    _cur_file = globals().get("__file__")
    if not _cur_file:
      raise
    _cur_dir = pathlib.Path(_cur_file).resolve().parent
    _dhc_path = next(
        (
            cand
            for cand in (
                _cur_dir / "daemon_http_core.py",
                _cur_dir.parent / "daemon_http_core.py",
            )
            if cand.is_file()
        ),
        _cur_dir.parent / "daemon_http_core.py",
    )
    _dhc_spec = importlib.util.spec_from_file_location(
        "daemon_http_core", str(_dhc_path)
    )
    if _dhc_spec is None or _dhc_spec.loader is None:
      raise
    _dhc_mod = importlib.util.module_from_spec(_dhc_spec)
    sys.modules["daemon_http_core"] = _dhc_mod
    try:
      _dhc_spec.loader.exec_module(_dhc_mod)
    except BaseException:
      sys.modules.pop("daemon_http_core", None)
      raise
  daemon_http_core = _dhc_mod  # type: ignore[assignment,no-redef]
# pylint: enable=g-import-not-at-top

WORKER_SLOT = __WORKER_SLOT__
WRAPPER_PY = __WRAPPER_PY__
META_PATH = __META_PATH__
IDLE_EXIT_S = __IDLE_EXIT_S__
ERR_PATH = __ERR_PATH__
MAX_REQUESTS = int(os.environ.get("GEMCAD_NX_WARM_MAX_REQUESTS") or "64")
MAX_RSS_MB = float(os.environ.get("GEMCAD_NX_WARM_MAX_RSS_MB") or "4096.0")
_DEFAULT_MAX_POST_BODY_BYTES = 36 * 1024 * 1024
_MIN_MAX_POST_BODY_BYTES = 1 * 1024 * 1024
_MAX_MAX_POST_BODY_BYTES = 256 * 1024 * 1024


def _resolve_max_post_body_bytes() -> int:
  """Resolves bounded POST body limit from `GEMCAD_NX_MAX_POST_BODY_BYTES`."""
  raw = os.environ.get("GEMCAD_NX_MAX_POST_BODY_BYTES", "").strip()
  if raw:
    try:
      val = int(raw)
    except ValueError:
      return _DEFAULT_MAX_POST_BODY_BYTES
    if val <= 0:
      return _DEFAULT_MAX_POST_BODY_BYTES
    return max(_MIN_MAX_POST_BODY_BYTES, min(_MAX_MAX_POST_BODY_BYTES, val))
  return _DEFAULT_MAX_POST_BODY_BYTES


def _record_startup_err(msg):
  try:
    os.makedirs(os.path.dirname(os.path.abspath(ERR_PATH)), exist_ok=True)
    with open(ERR_PATH, "w", encoding="utf-8") as ef:
      ef.write(str(msg))
  except Exception:
    pass


def _get_process_rss_mb():
  if os.name == "nt":
    try:

      class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.c_uint32),
            ("PageFaultCount", ctypes.c_uint32),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

      pmc = _PROCESS_MEMORY_COUNTERS()
      pmc.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
      hproc = ctypes.windll.kernel32.GetCurrentProcess()
      ok = False
      try:
        ok = bool(
            ctypes.windll.psapi.GetProcessMemoryInfo(
                hproc, ctypes.byref(pmc), pmc.cb
            )
        )
      except Exception:
        ok = bool(
            ctypes.windll.kernel32.K32GetProcessMemoryInfo(
                hproc, ctypes.byref(pmc), pmc.cb
            )
        )
      if ok and pmc.WorkingSetSize:
        return round(float(pmc.WorkingSetSize) / (1024.0 * 1024.0), 2)
    except Exception:
      return 0.0
    return 0.0
  try:
    with open("/proc/self/statm", "r", encoding="ascii") as sf:
      fields = sf.read().strip().split()
    if len(fields) >= 2:
      rss_pages = int(fields[1])
      page_sz = int(os.sysconf("SC_PAGE_SIZE"))
      return round((rss_pages * page_sz) / (1024.0 * 1024.0), 2)
  except Exception:
    pass
  try:
    import resource

    return round(
        float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) / 1024.0, 2
    )
  except Exception:
    return 0.0


def _evict_unpinned_parts(session, pinned_paths=()):
  evicted = 0
  try:
    parts = getattr(session, "Parts", None)
    if parts is None:
      return 0
    pinned_norm = {
        os.path.normcase(os.path.abspath(str(p).strip()))
        for p in pinned_paths or ()
        if str(p or "").strip()
    }
    loaded_parts = []
    try:
      loaded_parts = list(parts)
    except Exception:
      loaded_parts = []
    close_mod = getattr(
        getattr(NXOpen, "BasePart", None), "CloseModified", None
    )
    close_mod_val = getattr(close_mod, "CloseModified", 1) if close_mod else 1
    close_tree = getattr(
        getattr(NXOpen, "BasePart", None), "CloseWholeTree", None
    )
    close_tree_false = (
        getattr(close_tree, "FalseValue", False) if close_tree else False
    )
    if not pinned_norm and hasattr(parts, "CloseAll"):
      if loaded_parts or getattr(parts, "Work", None) is not None:
        try:
          parts.CloseAll(close_mod_val, None)
          evicted = max(len(loaded_parts), 1)
          return evicted
        except Exception:
          pass
    for pt in loaded_parts:
      try:
        if bool(getattr(pt, "IsDisposed", False)):
          continue
        fp = str(getattr(pt, "FullPath", "") or "").strip()
        if fp and pinned_norm:
          if os.path.normcase(os.path.abspath(fp)) in pinned_norm:
            continue
        if hasattr(pt, "Close"):
          pt.Close(close_tree_false, close_mod_val, None)
          evicted += 1
      except Exception:
        pass
  except Exception:
    pass
  return evicted


try:
  import NXOpen

  spec = importlib.util.spec_from_file_location(
      "gemcad_nx_wrapper_mod", WRAPPER_PY
  )
  wrapper_mod = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(wrapper_mod)
except Exception:
  _record_startup_err(traceback.format_exc())
  raise


def _sanitize_warm_json_val(val, _depth=0):
  if _depth > 64:
    return str(val)
  if val is None or isinstance(val, (bool, int)):
    return val
  if isinstance(val, float):
    return val if math.isfinite(val) else None
  if isinstance(val, str):
    try:
      val.encode("utf-8")
      return val
    except UnicodeEncodeError:
      return val.encode("utf-8", errors="replace").decode("utf-8")
  if isinstance(val, bytes):
    return val.decode("utf-8", errors="replace")
  if isinstance(val, dict):
    return {
        str(k): _sanitize_warm_json_val(v, _depth + 1) for k, v in val.items()
    }
  if isinstance(val, (list, tuple, set)):
    return [_sanitize_warm_json_val(v, _depth + 1) for v in val]
  try:
    return str(val)
  except Exception:
    return "<unserializable>"


class _WarmHTTPServer(http_server.HTTPServer):
  """Single-threaded loopback HTTP server with quiet per-request isolation."""

  def handle_error(self, request: Any, client_address: Any) -> None:
    del request, client_address


def main():
  try:
    session = NXOpen.Session.GetSession()
    token = secrets.token_hex(16)
    state = {
        "last_active": time.monotonic(),
        "requests_handled": 0,
        "running": True,
        "port": 0,
    }

    class _WarmHandler(daemon_http_core.AuthenticatedDaemonHandler):
      """Authenticated loopback HTTP handler for the warm NX host."""

      timeout = 10.0

      def _auth_settings(self) -> tuple[str, str]:
        return (token, "127.0.0.1")

      def _send_json(self, code: int, payload: Any) -> None:
        daemon_http_core.send_json(self, code, _sanitize_warm_json_val(payload))

      def _reject_if_untrusted(self, *, is_post: bool) -> bool:
        err = daemon_http_core.validate_request(
            self.headers,
            self.path,
            auth_token=token,
            is_post=is_post,
            bind_host="127.0.0.1",
            token_exempt_get_paths=("/ping",),
        )
        if err is None:
          return False
        self._send_json(err[0], {"ok": False, "error": err[1]})
        return True

      def _read_json_post_body(self) -> dict[str, Any] | None:
        cl_vals = self.headers.get_all("Content-Length") or []
        if len(cl_vals) == 1:
          raw_cl = str(cl_vals[0]).strip()
          if not (raw_cl and raw_cl.isascii() and raw_cl.isdigit()):
            self._send_json(
                400, {"ok": False, "error": "Invalid Content-Length"}
            )
            return None
        body, err = daemon_http_core.read_json_post_body(
            self, max_body_bytes=_resolve_max_post_body_bytes()
        )
        if err is not None:
          self._send_json(err[0], {"ok": False, "error": err[1]})
          return None
        return body

      def do_GET(self) -> None:  # pylint: disable=invalid-name
        if self._reject_if_untrusted(is_post=False):
          return
        route_path = self.path.split("?", 1)[0]
        if route_path == "/ping":
          self._send_json(
              200,
              {
                  "ok": True,
                  "pid": os.getpid(),
                  "port": state["port"],
                  "idle_s": round(time.monotonic() - state["last_active"], 2),
                  "requests_handled": state["requests_handled"],
                  "rss_mb": _get_process_rss_mb(),
                  "max_requests": MAX_REQUESTS,
                  "max_rss_mb": MAX_RSS_MB,
              },
          )
          return
        if route_path in ("/shutdown", "/exec"):
          self._send_json(405, {"ok": False, "reason": "method_not_allowed"})
          return
        self._send_json(404, {"ok": False, "reason": "not_found"})

      def do_POST(self) -> None:  # pylint: disable=invalid-name
        if self._reject_if_untrusted(is_post=True):
          return
        route_path = self.path.split("?", 1)[0]
        if route_path == "/ping":
          self._send_json(405, {"ok": False, "reason": "method_not_allowed"})
          return
        if route_path not in ("/shutdown", "/exec"):
          self._send_json(404, {"ok": False, "reason": "not_found"})
          return
        cfg = self._read_json_post_body()
        if cfg is None:
          return
        if route_path == "/shutdown":
          self._send_json(200, {"ok": True, "shutting_down": True})
          state["running"] = False
          return
        state["last_active"] = time.monotonic()
        cfg["protect_user_session"] = False
        t0 = time.monotonic()
        try:
          res_payload = wrapper_mod.execute_cfg_dict(cfg, include_ui=False)
        # Keep the warm host alive when arbitrary NXOpen journal code raises.
        except Exception as exc:  # pylint: disable=broad-exception-caught
          self._send_json(
              500, {"ok": False, "reason": "exec_error", "error": str(exc)}
          )
          return
        evicted_parts = 0
        if not bool(cfg.get("keep_parts_loaded", False)):
          pinned = cfg.get("pin_part_paths") or ()
          evicted_parts = _evict_unpinned_parts(session, pinned_paths=pinned)
        gc.collect()
        state["requests_handled"] += 1
        rss_mb = _get_process_rss_mb()
        should_recycle = (
            MAX_REQUESTS > 0 and state["requests_handled"] >= MAX_REQUESTS
        ) or (MAX_RSS_MB > 0 and rss_mb >= MAX_RSS_MB)
        state["last_active"] = time.monotonic()
        self._send_json(
            200,
            {
                "ok": bool(res_payload.get("ok")),
                "kernel_ms": round((time.monotonic() - t0) * 1000.0, 2),
                "evicted_parts": evicted_parts,
                "requests_handled": state["requests_handled"],
                "rss_mb": rss_mb,
                "recycling": should_recycle,
            },
        )
        if should_recycle:
          state["running"] = False

    srv = _WarmHTTPServer(("127.0.0.1", 0), _WarmHandler)
    srv.timeout = 2.0
    port = int(srv.server_address[1])
    state["port"] = port
    os.makedirs(os.path.dirname(os.path.abspath(META_PATH)), exist_ok=True)
    tmp_meta = f"{META_PATH}.tmp"
    with open(tmp_meta, "w", encoding="ascii") as mf:
      json.dump(
          {
              "pid": os.getpid(),
              "port": port,
              "token": token,
              "worker_slot": WORKER_SLOT,
              "wrapper_sha": os.path.basename(WRAPPER_PY),
              "idle_timeout_s": IDLE_EXIT_S,
              "max_requests": MAX_REQUESTS,
              "max_rss_mb": MAX_RSS_MB,
          },
          mf,
      )
    os.replace(tmp_meta, META_PATH)
  except Exception:
    _record_startup_err(traceback.format_exc())
    raise

  try:
    while state["running"]:
      if (time.monotonic() - state["last_active"]) > IDLE_EXIT_S:
        break
      srv.handle_request()
  except Exception:
    _record_startup_err(traceback.format_exc())
    raise
  finally:
    try:
      srv.server_close()
    except Exception:
      pass
    if os.path.isfile(META_PATH):
      try:
        os.remove(META_PATH)
      except OSError:
        pass


if __name__ == "__main__":
  main()
