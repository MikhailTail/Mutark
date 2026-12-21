---
name: gemcad-plm
description: >-
  Read-only, vault-safe enterprise PLM queries: part/CAD document search,
  multi-level BOM, where-used, AML/AVL sourcing, ECO status, and neutral
  STEP/PDF/PVZ downloads. Don't use for vault writes or local CAD edits.
metadata:
  publisher: google
---

# Enterprise PLM Read/Search Skill (`gemcad-plm`)


Use the 6 read-only Enterprise PLM MCP tools (enabled via the `plm_enterprise`
feature flag) to query **PTC Windchill**, **Oracle Agile / Arena PLM**, and
**Siemens Teamcenter Active Workspace** safely from Linux, macOS, or Windows
without mutating managed vaults.

## 1. Supported Enterprise PLM Endpoints & Transports

-   **PTC Windchill (OData WRS REST)**:
    -   Queries `/Windchill/servlet/odata/v7/ProdMgmt/Parts` and
        `CADDocumentMgmt/CADDocuments`, `WhereUsed`, multi-level BOM expansions,
        and neutral `.STEP`/`.PDF`/`.PVZ`/`.DXF` representation downloads.
    -   Pass `part_numbers=[...]` (up to 50 part numbers/OIDs) to
        `windchill_search_parts_and_docs` to batch lookups in one call.
-   **Oracle Agile / Arena PLM (REST API)**:
    -   Read-only `GET` queries against configured Agile or Arena REST
        `/api/v1/items` endpoints using non-SSO API tokens (`GEMCAD_ARENA_TOKEN`
        or OS keychain via `gemcad-integrations`).
-   **Siemens Teamcenter Active Workspace (Read-Only SOA)**:
    -   Explicit read-only SOA allowlist (`Query-2014-11-Finder`,
        `Core-2006-03-DataManagement/getProperties`,
        `Cad-2007-01-StructureManagement/expandPSOneLevel`) plus local
        `FCC_Cache` MCAD/STEP handoffs.


## 2. Safety & Vault Guardrails (Read-Only by Construction)

-   **Strict Read-Only Policy**: PLM tools never check out, check in, revise,
    delete, or modify vault objects. Mutating Teamcenter SOA operations
    (`deleteObjects`, `setProperties`, `checkOut`) are blocked.
-   **Safe Local Downloads Only**: `windchill_download_cad_and_drawings` writes
    neutral `.STEP`, `.PDF`, `.PVZ`, or `.DXF` files into a local cache or
    working directory (`~/.cache/gemcad/plm_downloads/` by default) and refuses
    to write into Windchill `.wf` caches, Teamcenter `FCC_Cache`, or `C:\SWPDM`.
-   **Secure Credential Handling**: Open the local inline OS-keychain vault card
    via `gemcad_manage_secrets` (see `gemcad-integrations`) or use environment
    variables (`GEMCAD_WINDCHILL_TOKEN`, `GEMCAD_ARENA_TOKEN`,
    `GEMCAD_TEAMCENTER_TOKEN`) or a `chmod 600` local config
    (`~/.gemini/config/gemcad_plm.json`). Never ask users to paste tokens into
    chat or copy browser SSO cookies across machines.

## 3. First-Turn Entitlement Check & Verified Gotchas

Always call `plm_status_and_entitlements()` first to inspect configured
endpoints, auth readiness, and local Windchill `.wf` / Teamcenter `FCC_Cache`
directories.

-   **Read-Only Vault Guard Gotcha**:
    -   *Symptom*: Downloads targeting a managed vault directory fail with a
        safety refusal.
    -   *Rule*: Always download neutral `.STEP`/`.PDF`/`.PVZ` outputs to a local
        working directory outside `.wf`, `FCC_Cache`, and `C:\SWPDM`.

## 4. Tool Reference & Handoff to CAD / FEA

Tool                                  | Target System | Primary Use
:------------------------------------ | :------------ | :----------
`plm_status_and_entitlements`         | All           | Check endpoints, auth readiness, and local `.wf`/`FCC_Cache` caches
`windchill_search_parts_and_docs`     | PTC Windchill | Search single or batched (`part_numbers=[...]`) WTParts/WTDocuments + `CADDocumentMgmt/CADDocuments`
`windchill_get_bom_and_where_used`    | PTC Windchill | Expand multi-level BOM (`$expand=Uses(...)`) and fetch `WhereUsed` parent assemblies
`windchill_download_cad_and_drawings` | PTC Windchill | Download neutral `.STEP`/`.PDF`/`.PVZ`/`.DXF` or thumbnails to a safe local folder

Teamcenter | Read-only SOA item/BOM search + local `FCC_Cache` MCAD handoff

After downloading neutral `.STEP` or `.DXF` geometry via
`windchill_download_cad_and_drawings`, pass the returned `local_path` directly
to CAD/FEA tools (`sw_*`, `nx_*`, `creo_*`, `onshape_*`,
`cadquery_or_build123d_execute`, `calculix_gmsh_run_fea`, or
`gemcad_viewer_open`) for clearance checks, thermal/stress FEA, or ECAD-MCAD
review.
