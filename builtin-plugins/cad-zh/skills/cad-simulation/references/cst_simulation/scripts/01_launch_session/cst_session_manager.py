#!/usr/bin/env python3
"""CST Studio Suite Session Manager (01_launch_session).

Configures the CST Opera Python environment, checks license server reachability,
and launches or connects to a CST DesignEnvironment session.
"""

import argparse
import glob
import json
import os
import socket
import sys
from typing import Any

DEFAULT_WIN_CST_GLOBS = (
    r"C:\Program Files (x86)\CST Studio Suite*",
    r"C:\Program Files\CST Studio Suite*",
)


def discover_win_cst_roots() -> list[str]:
  """Discovers installed CST Studio Suite directories sorted newest-first."""
  roots: list[str] = []
  for pattern in DEFAULT_WIN_CST_GLOBS:
    for match in sorted(glob.glob(pattern), reverse=True):
      if os.path.isdir(match) and match not in roots:
        roots.append(match)
  return roots


def configure_cst_python_env(cst_root: str | None = None) -> str:
  """Prepends CST Opera DLL directories to PATH and python_cst_libraries to sys.path."""
  root = cst_root or os.environ.get("CST_INSTALL_DIR")
  if not root:
    candidates = discover_win_cst_roots()
    if candidates:
      root = candidates[0]
  if not root or not os.path.isdir(root):
    raise FileNotFoundError(
        "CST Studio Suite installation directory not found. Set"
        " CST_INSTALL_DIR."
    )

  lib_bin = os.path.join(root, "Opera", "code", "bin", "Library", "bin")
  py_libs = os.path.join(root, "AMD64", "python_cst_libraries")
  if os.path.isdir(lib_bin):
    os.environ["PATH"] = lib_bin + os.pathsep + os.environ.get("PATH", "")
  if os.path.isdir(py_libs) and py_libs not in sys.path:
    sys.path.insert(0, py_libs)
  return root


def check_license_port(
    host: str, port: int = 27000, timeout: float = 3.0
) -> bool:
  """Verifies TCP reachability of a FlexLM/DSLS license server."""
  try:
    with socket.create_connection((host, port), timeout=timeout):
      return True
  except OSError:
    return False


def launch_or_attach_mws(
    project_path: str | None = None,
    new_project: bool = False,
    headless: bool = True,
    quiet: bool = True,
    cst_root: str | None = None,
) -> tuple[Any, Any]:
  """Launches or attaches to a CST DesignEnvironment and opens/creates an MWS project."""
  configure_cst_python_env(cst_root)
  import cst.interface  # pylint: disable=g-import-not-at-top

  options = ["--hide"] if headless else []
  if new_project or headless:
    de = cst.interface.DesignEnvironment(options=options)
  else:
    de = cst.interface.DesignEnvironment.connect_to_any_or_new()

  if quiet:
    de.set_quiet_mode(True)

  if new_project:
    prj = de.new_mws()
    if project_path:
      prj.save(project_path, include_results=False, allow_overwrite=True)
  elif project_path:
    prj = de.open_project(project_path)
  else:
    prj = de.active_project() if de.has_active_project() else de.new_mws()

  return de, prj


def main() -> None:
  parser = argparse.ArgumentParser(
      description="CST Session Preflight & Launcher"
  )
  parser.add_argument("--cst-root", default=None, help="CST installation root")
  parser.add_argument(
      "--license-server", default=None, help="host:port to probe"
  )
  args = parser.parse_args()

  root = configure_cst_python_env(args.cst_root)
  import cst.interface  # pylint: disable=g-import-not-at-top

  lic_ok = True
  if args.license_server:
    host, _, port_s = args.license_server.partition(":")
    lic_ok = check_license_port(host, int(port_s or 27000))

  info = {
      "cst_root": root,
      "python_executable": sys.executable,
      "license_reachable": lic_ok,
      "cst_interface_available": hasattr(cst.interface, "DesignEnvironment"),
  }
  print(json.dumps(info, indent=2))


if __name__ == "__main__":
  main()
