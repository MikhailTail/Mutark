# Verified: Keysight ADS 2027 (bundled python.exe, keysight.edatoolbox + keysight.ads.dds + keysight.ads.de),
# console run over SSH on the Windows execution host (mismatched-load reflection benchmark, 2026-10-19).
"""Make an ADS Workspace archive (.7zads) that carries the S-parameter results.

Usage: python ads_archive_workspace_with_results.py <workspace_dir>
<dataset_name> <nports> <out.7zads> [extra files...]

1. Moves <workspace>/<dataset>.ds into <workspace>/data/ (standard ADS dataset
folder) if needed.
2. Writes a Touchstone file natively from the dataset with the ADS measurement
function
   write_snp() evaluated in a throw-away Data Display (keysight.ads.dds):
   data/<dataset>.s<n>p.
3. Copies extra result files (e.g. a dataset CSV dump) into data/.
4. Archives with keysight.edatoolbox.ads.ADS().archive_workspace(ws_dir, out) -
the scripted backend
   for Archive Workspace (it runs <HPEESOF_DIR>/bin/7z a <out> <ws_dir>).
5. Verifies: lists the archive with 7z and unarchives it with
keysight.ads.de.unarchive_file (the
   DE's own unarchiver) into a temp folder; checks that the dataset and
   Touchstone round-trip byte-equal.
Env: HPEESOF_DIR. The workspace must not be open in an ADS GUI while files are
moved.
"""

import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import types

hp = pathlib.Path(os.environ["HPEESOF_DIR"])
os.add_dll_directory(str(hp / "bin"))
os.environ["PATH"] = str(hp / "bin") + os.pathsep + os.environ.get("PATH", "")
os.chdir(os.path.expanduser("~"))

wrk = pathlib.Path(sys.argv[1])
dsname = sys.argv[2]
nports = int(sys.argv[3])
out = pathlib.Path(sys.argv[4])
extras = [pathlib.Path(p) for p in sys.argv[5:]]
st = {}
sha = lambda p: hashlib.sha256(pathlib.Path(p).read_bytes()).hexdigest()

data = wrk / "data"
data.mkdir(exist_ok=True)
if (wrk / f"{dsname}.ds").exists():
  shutil.move(str(wrk / f"{dsname}.ds"), str(data / f"{dsname}.ds"))
st["dataset"] = str(data / f"{dsname}.ds")
for e in extras:
  shutil.copy2(e, data / e.name)

# Native Touchstone via write_snp() in a throw-away Data Display.
sys.modules.setdefault("PySide6", types.SimpleNamespace())
sys.modules.setdefault(
    "PySide6.QtWidgets", types.SimpleNamespace(QWidget=object)
)
import keysight.ads.dds as dds  # pylint: disable=g-import-not-at-top

snp = data / f"{dsname}.s{nports}p"
if snp.exists():
  snp.unlink()
tmpd = data  # the DDS must sit next to the dataset for it to resolve
f = dds.new_dds_file(dsname, str(tmpd))
f.add_external_dataset_path(str(data))
snp_fwd = str(snp).replace("\\", "/")
eq = f.pages[0].add_equation(
    f'ts_ok = write_snp("{snp_fwd}", S, "ADS 2027 hpeesofsim dataset {dsname}",'
    ' "GHz", "RI", 50)',
    (200, 120),
)
try:
  eq.calculate()
except Exception as e:  # pylint: disable=broad-except
  st["calc_err"] = repr(e)
f.recalculate_equations()
st["eq_status"] = str(eq.status)
st["eq_errors"] = str(eq.errors)
st["eq_value"] = repr(eq.variable) if snp.exists() else "n/a"
f.save("write_snp_tmp.dds", str(tmpd))
f.close()
(data / "write_snp_tmp.dds").unlink(missing_ok=True)
st["touchstone"] = snp.stat().st_size if snp.exists() else 0

# Archive Workspace (scripted backend).
from keysight.edatoolbox import ads  # pylint: disable=g-import-not-at-top

if out.exists():
  out.unlink()
st["archive_ok"] = ads.ADS().archive_workspace(str(wrk), str(out))
st["archive_size"] = out.stat().st_size if out.exists() else 0
lst = subprocess.run(
    [str(hp / "bin" / "7z.exe"), "l", str(out)], capture_output=True, text=True
).stdout
st["listing"] = [
    l[53:] for l in lst.splitlines() if l[:4].isdigit() and "...." in l[20:26]
]

# Round trip with the DE's own unarchiver.
from keysight.ads import de  # pylint: disable=g-import-not-at-top

tmpu = pathlib.Path(tempfile.mkdtemp())
de.unarchive_file(str(out), str(tmpu))
back = list(tmpu.rglob(f"{dsname}.ds"))
backs = list(tmpu.rglob(snp.name))
st["roundtrip_ds_equal"] = bool(back) and sha(back[0]) == sha(
    data / f"{dsname}.ds"
)
st["roundtrip_snp_equal"] = (
    bool(backs) and snp.exists() and sha(backs[0]) == sha(snp)
)
st["roundtrip_top"] = sorted(p.name for p in tmpu.iterdir())
shutil.rmtree(tmpu, ignore_errors=True)
print(json.dumps(st, indent=1))
