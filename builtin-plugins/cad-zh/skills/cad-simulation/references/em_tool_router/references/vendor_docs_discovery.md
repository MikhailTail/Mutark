# Dynamic Vendor Documentation & API Discovery (`vendor_docs_discovery.md`)

> **Optional helper, never a hard requirement:** Neither this script nor any
> online portal URL is a prerequisite for running tools. If the machine is
> offline/air-gapped, a portal URL changes, or software lives in a non-standard
> path, stay in the driver's seat — inspect the filesystem/environment directly,
> pass `--install-dir` or `--search-dir`, run live runtime introspection
> (`help()` / `dir()` / `-h`), or ask the user.

When prebuilt offline vendor API catalogs are not bundled (for example in
external builds that redistribute zero proprietary vendor documentation),
resolve API signatures and CLI flags dynamically from the user's own
installation or official online documentation rather than guessing parameters or
hardcoding paths or release years.

## 1. Run Dynamic Discovery First

Run the zero-dependency discovery helper on the host where the vendor tools are
installed:

```bash
python3 scripts/discover_vendor_docs.py --vendor all
# Search inside the user's own locally discovered documentation tree:
python3 scripts/discover_vendor_docs.py --vendor ads --search "open_workspace"
# Or search any custom local folder directly without layout assumptions:
python3 scripts/discover_vendor_docs.py --search-dir /path/to/local/docs --search "PowerDC"
```

Discovery never assumes a fixed drive letter (`C:`) or release year. It checks,
in order:

1.  Explicit `--install-dir` override (requires a specific `--vendor`, not
    `all`).
2.  Active vendor environment variables (`AEDT_INSTALL_DIR`, `ANSYSEM_ROOT*`,
    `AWP_ROOT*`, `HPEESOF_DIR`, `ADS_INSTALL_DIR`, `SIGRITY_INSTALL_DIR`,
    `SIGRITY_HOME`, `SIGRITY_ROOT`, `CDSROOT`, `CST_INSTALL_DIR`).
3.  Active executables on `PATH` (resolving up to their install root).
4.  Windows Registry `Uninstall` entries (when running on Windows).
5.  Standard OS roots derived dynamically from `%ProgramFiles%`,
    `%ProgramFiles(x86)%`, mounted drive letters, `/opt`, `/usr/local`, and
    `$HOME`.

## 2. Prefer Live Runtime Introspection

When the user's tool or Python environment is installed, live introspection
always matches their exact installed version:

Vendor                                  | Live Introspection / Local Docs Relative to Discovered Root                                                                                                                       | Official Portals
:-------------------------------------- | :-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :---------------
**Ansys AEDT / PyAEDT / PyEDB**         | `python -c "import inspect, ansys.aedt.core; help(...)"`, `help(pyedb.Edb)`, `ansysedt -help`; local `<root>/Help/` (`*Scripting*.pdf`, `Edb/*.chm`)                              | [PyAEDT docs](https://aedt.docs.pyansys.com/), [PyEDB docs](https://edb.docs.pyansys.com/)
**Keysight ADS / RFPro / SIPro**        | Native `ads-mcp` (`search_docs` / `get_docs`), `python -c "import keysight.ads.de as de; help(de)"`, `hpeesofsim -h`; local `<root>/doc/` (`python/`, `ads/`, `fem/*/doc/`)       | [Keysight](https://www.keysight.com/)
**Cadence Sigrity / Clarity / Celsius** | Tcl `info commands sigrity::*`, CLI `-h` (`PowerSI`, `PowerDC`, `Clarity3DLayout`); local `<root>/doc/` and `<root>/share/XcitePI/config/TclCmdHelp.txt`                          | [Cadence Support](https://support.cadence.com/)
**Dassault CST Studio Suite / IdEM**    | CST Python `help(cst.interface)` / `help(cst.results)` / `help(cst.eda)`, `idemmp_*.exe -help` (never `-h`); local `<root>/Online Help/` and `<root>/AMD64/python_cst_libraries/` | [Dassault Systemes](https://www.3ds.com/)
