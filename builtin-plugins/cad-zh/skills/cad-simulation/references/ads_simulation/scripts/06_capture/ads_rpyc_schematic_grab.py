# Verified: Keysight ADS 2027 GUI session (RPyC port from ~/hpeesof/de/sessions/*.json), client =
# ADS console python.exe over SSH, mismatched-load reflection benchmark, 2026-10-19. Under
# pythonw.exe the _mcp_worker import fails twice (SetStdHandle "int too long to convert", then
# os.fdopen(_protocol_fd) "The handle is invalid").
"""Attach to the running ADS GUI session (RPyC) from a console Python and grab the schematic.

Usage: <HPEESOF_DIR>/tools/python/python.exe ads_rpyc_schematic_grab.py
<out.png>
Env: HPEESOF_DIR, ADS_WORKSPACE (<stem>_wrk folder), ADS_LIB (default
review_lib),
     ADS_CELL (schematic cell name).
The client side needs no desktop: the schematic window is opened and grabbed
with
qwidget.grab() inside the ADS GUI process in the interactive desktop session,
which works while the desktop is locked. Start ads.exe via an interactive
scheduled task (`schtasks /IT` without `/RL HIGHEST`) using
`scripts/01_launch_session/ads_windows_gui_launcher.py` (`cwd` = user profile);
the session json appears in about 20 s. Stale `sessions/*.json` files left by
closed or crashed ADS instances are filtered out via a live TCP probe on
`127.0.0.1:<rpyc_port>` before connecting.
"""

import glob
import json
import os
import pathlib
import socket
import sys

hp = pathlib.Path(os.environ["HPEESOF_DIR"])
os.environ["HPEESOF_DIR"] = str(hp)
os.add_dll_directory(str(hp / "bin"))
os.environ["PATH"] = str(hp / "bin") + os.pathsep + os.environ.get("PATH", "")
WRK = pathlib.Path(
    os.environ["ADS_WORKSPACE"]
)  # <local_sim_root>/<study folder>/ads_simulation/<stem>_wrk
LIB = os.environ.get("ADS_LIB", "review_lib")
CELL = os.environ["ADS_CELL"]


def _is_tcp_open(port: int, timeout_s: float = 0.75) -> bool:
  try:
    with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout_s):
      return True
  except OSError:
    return False


ports = []
for sf in sorted(
    glob.glob(os.path.expanduser(r"~\hpeesof\de\sessions\*.json"))
):
  try:
    with open(sf, encoding="utf-8") as fh:
      d = json.load(fh)
  except (OSError, ValueError):
    continue
  p = d.get("rpyc_port") or d.get("port")
  if p and _is_tcp_open(int(p)):
    ports.append(int(p))
print("live_ports", ports)
if not ports:
  raise RuntimeError(
      "No live ADS GUI RPyC session listening in ~/hpeesof/de/sessions/*.json;"
      " launch ADS first with"
      " scripts/01_launch_session/ads_windows_gui_launcher.py."
  )
from keysight.ads._de.remoting._mcp_worker import _Session  # pylint: disable=g-import-not-at-top

code = r"""
import pathlib
import keysight.ads.de as de
import keysight.ads.de.db_uu as db
import keysight.ads.de.app as app
wrk = pathlib.Path(r"%s")
try:
    if de.workspace_is_open():
        de.close_workspace()
except Exception:
    pass
ws = de.open_workspace(str(wrk))
dsn = db.open_design((r"%s", r"%s", "schematic"), db.DesignMode.READ_ONLY)
de.ael.de_show_context_in_new_window(dsn)
wins = app.find_windows_by_type(app.WindowType.SCHEMATIC_WINDOW)
sw = wins[-1]
sw.qwidget.resize(1500, 950)
de.ael.de_view_all()
sw.qwidget.grab().save(r"%s")
""" % (str(WRK), LIB, CELL, sys.argv[1])
s = _Session()
s.connect(port=ports[-1])
s._rpyc_conn.execute(code)  # pylint: disable=protected-access
s.disconnect()
print("png", pathlib.Path(sys.argv[1]).stat().st_size)
