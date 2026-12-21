#!/usr/bin/env python3
"""Preflight verification for commercial EM and circuit simulation environments.

Checks license server port reachability (FlexLM / AnsysCL), local binary paths,
and lingering background solver processes across Ansys, Cadence, and Keysight.
"""

import os
import socket
import subprocess
import sys


def check_tcp_port(host, port, timeout_sec=2.0):
  """Returns True if the specified TCP host and port accept connections."""
  try:
    with socket.create_connection((host, int(port)), timeout=timeout_sec):
      return True
  except (socket.timeout, ConnectionRefusedError, OSError):
    return False


def probe_license_string(lic_str, default_port):
  """Parses port@host strings and tests TCP reachability."""
  if not lic_str:
    return []
  results = []
  for entry in lic_str.split(":"):
    entry = entry.strip()
    if not entry:
      continue
    if "@" in entry:
      port_str, host = entry.split("@", 1)
      port = int(port_str) if port_str.isdigit() else default_port
    else:
      host = entry
      port = default_port
    reachable = check_tcp_port(host, port)
    results.append((host, port, reachable))
  return results


def check_lingering_processes():
  """Checks for running solver processes that hold license tokens."""
  patterns = [
      "ansysedt",
      "nexxim",
      "Q3DCOMENGINE",
      "EXTRACTOR2DCOMENGINE",
      "EDB_RPC_Server",
      "SigritySuite",
      "PowerTree",
      "hpeesofsim",
  ]
  found = []
  try:
    output = subprocess.check_output(["ps", "-eo", "pid,comm,args"], text=True)
    for line in output.splitlines():
      for pat in patterns:
        if (
            pat.lower() in line.lower()
            and "preflight" not in line
            and "grep" not in line
        ):
          found.append(line.strip())
          break
  except Exception as e:
    print(f"Warning: could not inspect process table: {e}")
  return found


def main():
  print("=== Commercial EDA Simulation Preflight Audit ===")

  # 1. Environment & License Probing
  lic_checks = [
      ("Cadence (CDS_LIC_FILE)", os.environ.get("CDS_LIC_FILE", ""), 5280),
      (
          "Ansys (ANSYSLMD_LICENSE_FILE)",
          os.environ.get("ANSYSLMD_LICENSE_FILE", ""),
          1055,
      ),
      (
          "Keysight ADS (ADS_LICENSE_FILE)",
          os.environ.get("ADS_LICENSE_FILE", ""),
          27001,
      ),
  ]

  all_lic_ok = True
  for label, val, default_port in lic_checks:
    print(f"\n[License] {label}:")
    if not val:
      print("  Status: Not set in environment.")
      all_lic_ok = False
      continue
    probes = probe_license_string(val, default_port)
    for host, port, reachable in probes:
      status_str = "REACHABLE" if reachable else "UNREACHABLE"
      print(f"  - {host}:{port} -> {status_str}")
      if not reachable:
        all_lic_ok = False

  # 2. Binary Paths
  binaries = [
      (
          "Ansys ansysedt",
          os.path.join(os.environ.get("ANSYSEM_ROOT261", ""), "ansysedt"),
      ),
      (
          "Cadence SigritySuite",
          os.path.join(
              os.environ.get("SIGRITY_ROOT", ""), "tools/bin/SigritySuite"
          ),
      ),
      (
          "Cadence PowerTree",
          os.path.join(
              os.environ.get("SIGRITY_ROOT", ""),
              "tools.lnx86/bin/PowerTree.exe",
          ),
      ),
      (
          "Keysight ADS",
          os.path.join(os.environ.get("HPEESOF_DIR", ""), "bin/ads"),
      ),
      (
          "Keysight ADS Python",
          os.path.join(
              os.environ.get("HPEESOF_DIR", ""), "tools/python/bin/python3"
          ),
      ),
  ]

  print("\n[Binaries] Local Installation Paths:")
  for label, path in binaries:
    exists = os.path.isfile(path) or os.path.islink(path)
    print(f"  - {label}: {'FOUND' if exists else 'NOT FOUND'} ({path})")

  # 3. Lingering Processes
  print("\n[Processes] Active Solver Audit:")
  lingering = check_lingering_processes()
  if lingering:
    print(f"  WARNING: {len(lingering)} lingering solver process(es) detected:")
    for proc in lingering[:5]:
      print(f"    * {proc}")
    if len(lingering) > 5:
      print(f"    * ... and {len(lingering) - 5} more.")
  else:
    print("  OK: Zero lingering solver processes detected. Licenses free.")

  print("\n=== Preflight Audit Completed ===")
  return 0 if all_lic_ok else 1


if __name__ == "__main__":
  sys.exit(main())
