# Keysight ADS Skill Reference Index

Index of reference catalogs in this directory. Every file stays under 42 KB and
800 lines; use `scripts/query_ads_api.py` to search the full Schema 1.3 catalog
across all 13 ADS layers and 5 solvers.

## Reference Files

-   `ads_python_de_dds_dataset_and_hsd_api_catalog.md`
    — Python API Catalog Part 1: Design Environment core (`keysight.ads.de`) and
    Substrate stackups (`keysight.ads.subst`).
-   `ads_de_db_uu_python_api_catalog.md` —
    Python API Catalog Part 2: User-units schematic and layout database
    (`keysight.ads.de.db_uu`).
-   `ads_dds_and_dataset_python_api_catalog.md`
    — Python API Catalog Part 3: Data Display (`keysight.ads.dds`), `.ds`
    Dataset reader/writer (`keysight.ads.dataset`), and DataTools
    (`keysight.datatools`).
-   `ads_hsd_emtools_and_edatoolbox_api_catalog.md`
    — Python API Catalog Part 4: High-Speed Digital (`keysight.ads.hsd`), AEL
    bridge (`keysight.ads.ael`), EM Tools (`keysight.ads.emtools`), ANN
    (`keysight.ads.ann`), TCD (`keysight.ads.tcd`), and EDA Toolbox
    (`keysight.edatoolbox`, `empro`).
-   [ads_netlist_dataset_and_channel_sim.md](ads_netlist_dataset_and_channel_sim.md)
    — `hpeesofsim` netlist syntax, substrates, `SnP` port ordering, IBIS-AMI
    `ChannelSim`, DDR `BusSim`, Momentum batch flow, and `.ds` dataset
    expressions.
-   `hpeesofsim_and_momengine_batch_catalog.md`
    — `hpeesofsim`, `adsMomWrapper.bat`, `MomEngine`, and `dsdump` CLI flags,
    netlist analysis/element cards, and Momentum project sidecar formats.
-   `ads_and_xxpro_mcp_tools_catalog.md` —
    Vendor MCP tool catalog for `ads-mcp`, `keysight-xxpro-mcp`
    (SIPro/PIPro/RFPro `empro`), and `keysight-tcd-mcp`.
