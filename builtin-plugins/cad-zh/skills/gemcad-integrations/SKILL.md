---
name: gemcad-integrations
description: >-
  Configures and queries external CAD, PLM, BOM, distributor, and SCM
  REST/GraphQL connectors (`gemcad_service_connectors`) and manages API
  keys/tokens in the local OS keychain (`gemcad_manage_secrets`). Don't use for
  local desktop CAD sessions or zero-key COTS lookups (use `gemcad-cots`).
metadata:
  publisher: google
---

# GemCAD External Service Integrations (`gemcad-integrations`)

GemCAD's **`gemcad_service_connectors`** and **`gemcad_manage_secrets`** tools
let engineers connect their own cloud CAD, PLM, electronics supply-chain, and
source-control APIs without editing plugin code, pasting secrets into chat, or
storing plaintext credentials on disk.

--------------------------------------------------------------------------------

## 1. Security & Credential Storage (`gemcad_manage_secrets` + `secret_store`)

All connector definitions and credentials follow strict separation:

-   **Zero raw secrets in chat or tool arguments:** Never ask the user to paste
    API keys, passwords, or tokens into chat, and never pass raw secret values
    in MCP tool arguments. `gemcad_service_connectors` rejects `set_secret`,
    `secret_value`, raw secret fields (`token`, `api_key`, `password`,
    `client_secret`), and sensitive `default_headers` (`Authorization`,
    `Cookie`, `Proxy-Authorization`, `X-API-Key`, `PRIVATE-TOKEN`).
-   **Inline Local OS-Keychain Vault Card (`gemcad_manage_secrets`):** Call
    `gemcad_manage_secrets(connector="<name>")` (or pass explicit `keys` and
    `title`) to render a local-only inline MCP App card (`ui://gemcad/vault`)
    right in the conversation. Each connector credential row prominently shows
    its server-resolved `Allowed origin: <scheme>://<host>:<port>`, and when the
    user clicks **Save to Keychain**, **Delete**, or **Clear all stored
    secrets**, the card writes directly to the local OS keychain via an app-only
    nonce-guarded call without secret values ever entering chat history or model
    context.
-   **Origin-bound credentials & namespace isolation:** Every stored connector
    key is bound in `${PLUGIN_DATA}/secret_key_index.json` to the user-approved
    canonical origin (`scheme://host:port`, with Punycode-canonicalized
    hostnames) shown in the vault card. Connectors are strictly scoped to
    `connector.<name>.<slot>` (never accessing native CAD keys such as
    `onshape.*` or another connector's keys), `configure` rejects `secret_ref` /
    `secret_refs` overrides and rejects changing `base_url`, `auth_type`,
    `auth_header`, or `auth_query_param` on an existing connector, and `request`
    / `test_connection` fail closed on unapproved or mismatched origins.
    Pre-existing unbound keys can be bound by re-saving their value once in the
    vault card.
-   **Config persistence (`${PLUGIN_DATA}/connectors.json`):** Stores only
    non-secret metadata (`preset`, `base_url`, `auth_type`, `default_headers`,
    and automatically derived `connector.<name>.<slot>` key names). Never
    written inside `${PLUGIN_ROOT}`, so plugin upgrades never fail or wipe user
    connectors.
-   **Credential resolution priority:**
    1.  **Environment override:** `GEMCAD_SECRET_<NORMALIZED_KEY>` (for example
        `GEMCAD_SECRET_CONNECTOR_DIGIKEY_TOKEN`) takes top priority for CI,
        headless CLI, or ephemeral sessions. Built-in presets approve their
        default origin when `name == preset`; for custom origins or custom
        connector names, approve the origin out-of-band via comma-separated
        `GEMCAD_CONNECTOR_ALLOWED_ORIGINS=<scheme>://<host>[:port]` or HTTPS
        hosts in `${PLUGIN_DATA}/private_network_allowlist.json` with
        `allow_private_network=True` (or save the key in the vault card).
    2.  **Native OS keychain:**
        -   **macOS:** `/usr/bin/security` generic password under service
            `com.google.antigravity.cad`.
        -   **Windows:** In-process Win32 DPAPI (`crypt32.CryptProtectData` /
            `CryptUnprotectData`, `CurrentUser` scope,
            `CRYPTPROTECT_UI_FORBIDDEN`, zero PowerShell) stored as opaque
            `.dpapi` blobs in `${PLUGIN_DATA}/secrets/`.
        -   **Linux:** `secret-tool` (`libsecret`) when a keyring session is
            active, with an authenticated encrypted owner-only (`0600`) fallback
            in `${PLUGIN_DATA}/secrets/`.
-   **Automatic secret redaction:** Every outgoing secret (raw, URL-encoded,
    Base64-encoded) and sensitive HTTP header (`Authorization`, `X-API-Key`,
    `PRIVATE-TOKEN`, `Cookie`) is automatically scrubbed to `[REDACTED]` in tool
    responses, headers, URLs, and error strings.

--------------------------------------------------------------------------------

## 2. SSRF & Private-Network Guardrails

Every URL configured or requested through `gemcad_service_connectors` is
validated before network I/O and on every HTTP redirect:

-   **HTTPS enforced by default:** Only `https://` is permitted by default.
    `file://`, `gopher://`, `ftp://`, and embedded URL credentials
    (`user:pass@host`) are always rejected.
-   **Cloud metadata permanently blocked:** Link-local and cloud metadata hosts
    (`169.254.169.254`, `169.254.170.2`, `metadata.google.internal`,
    `fd00:ec2::254`, `100.100.100.200`, `169.254.0.0/16`, `fe80::/10`) are
    blocked unconditionally, even if private-network access is enabled or listed
    in an allowlist.
-   **On-prem private networks require out-of-band approval:** Loopback
    (`localhost`, `*.localhost`, `127.0.0.0/8`, `::1`), `*.internal`, RFC1918
    (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`), CGNAT (`100.64.0.0/10`),
    and IPv6 ULA (`fc00::/7`) targets are blocked by default (including via DNS
    resolution checks). For on-prem Windchill, Teamcenter, or self-hosted GitLab
    hosts, the user must first approve the hostname or CIDR out-of-band (outside
    MCP) via `${PLUGIN_DATA}/private_network_allowlist.json`
    (`{"allowed_hosts": ["plm.internal", "192.168.1.50"]}`) or
    `GEMCAD_PRIVATE_NETWORK_ALLOWLIST` (comma-separated hosts/wildcards/CIDRs)
    before passing `allow_private_network=True`. Unapproved hosts return
    `status: "needs_out_of_band_approval"` and cannot be self-approved via tool
    flags.
-   **DNS rebinding & cross-origin redirect protection:** Outgoing HTTP/HTTPS
    connections dial the pre-validated resolved IP literal directly while
    preserving the original `Host` header and TLS SNI/certificate hostname
    verification on every hop. Cross-origin redirects fail closed for
    authenticated connectors and strip all sensitive headers for unauthenticated
    connectors.
-   **Strict execution caps:** Response bodies are capped at **2 MiB** (marked
    `truncated: true` if exceeded), timeouts are capped at **30 seconds**, and
    relative `path` arguments cannot override the connector's configured host.

--------------------------------------------------------------------------------

## 3. Built-In Connector Presets (`action="list_presets"`)

Preset ID         | Service                      | Default Base URL                     | Auth Type
:---------------- | :--------------------------- | :----------------------------------- | :--------
`onshape`         | Onshape REST API v10         | `https://cad.onshape.com/api/v10`    | `basic` (`access_key` + `secret_key`)
`autodesk_aps`    | Autodesk Platform Services   | `https://developer.api.autodesk.com` | `bearer`
`arena_plm`       | Arena PLM REST API           | `https://api.arenasolutions.com/v1`  | `api_key_header` (`arena_session_id`)
`windchill`       | PTC Windchill OData/REST     | User-supplied URL                    | `basic` (or `bearer`)
`teamcenter`      | Siemens Teamcenter REST      | User-supplied URL                    | `bearer` (or `basic`)
`digikey`         | DigiKey Product API          | `https://api.digikey.com`            | `bearer`
`mouser`          | Mouser Search API v1         | `https://api.mouser.com/api/v1`      | `api_key_query` (`apiKey`)
`nexar_octopart`  | Nexar / Octopart GraphQL     | `https://api.nexar.com/graphql`      | `bearer` (GraphQL)
`github`          | GitHub REST API              | `https://api.github.com`             | `bearer`
`gitlab`          | GitLab REST API v4           | `https://gitlab.com/api/v4`          | `api_key_header` (`PRIVATE-TOKEN`)
`grab_cad_custom` | GrabCAD / Custom CAD Portal  | User-supplied URL                    | `bearer`
`custom_http`     | Generic REST/GraphQL Service | User-supplied URL                    | Configurable

--------------------------------------------------------------------------------

## 4. Tool Actions (`gemcad_service_connectors` & `gemcad_manage_secrets`)

`gemcad_service_connectors` actions:

1.  **`list_presets`**: Inspect all 12 curated presets, default base URLs, and
    required secret slots.
2.  **`list`**: List configured connectors, their `secret_ref` mappings, and
    whether each credential is populated in the OS keychain or environment.
3.  **`configure`**: Create or update a connector definition. Accepts `name`,
    `preset`, `base_url`, `auth_type`, `auth_header`, `auth_query_param`,
    `username`, `health_path`, `default_headers`, and `allow_private_network`
    (private hosts require out-of-band allowlist approval). Rejects custom
    `secret_ref`/`secret_refs` overrides and rejects changing `base_url` on an
    existing connector. Returns a `next_action` pointing to
    `gemcad_manage_secrets` if credentials are missing or need origin approval.
4.  **`test_connection`**: Run a bounded health probe (`GET <health_path>` or
    GraphQL `{ __typename }`) and return redacted HTTP status and timing.
5.  **`request`**: Execute a REST (`method`, `path`, `query_params`, `headers`,
    `json_body` or `body`) or GraphQL (`graphql_query`, `graphql_variables`)
    call with automatic origin-verified auth injection and redaction.
6.  **`remove`**: Delete a connector definition from `connectors.json` while
    retaining OS-keychain secrets (secret deletion is vault-UI-only and never
    model-callable).

`gemcad_manage_secrets` actions (local OS-keychain vault card):

1.  **`open`** *(default)*: Renders the inline OS-keychain entry card for a
    configured `connector` or explicit `keys` list (`[{key, label, hint}]`).
    Saving, rotating, deleting individual keys, and two-step **Clear all stored
    secrets** are interactive user-only actions inside the card (never
    model-callable).
2.  **`list`**: Returns redacted status (`configured`, `stored`,
    `env_override_var`, `backend`) for all stored/requested keys.

--------------------------------------------------------------------------------

## 5. End-to-End Workflows

### A. Cloud COTS Supply-Chain Query (Mouser or Nexar/Octopart)

1.  Configure non-secret connector metadata:

```json
{"action": "configure", "preset": "nexar_octopart", "name": "nexar"}
```

2.  Open the inline local OS-keychain card so the user enters their token
    directly (never ask them to paste it into chat):

```json
{"action": "open", "connector": "nexar"}
```

3.  Once the user clicks **Save to Keychain** (or exports
    `GEMCAD_SECRET_CONNECTOR_NEXAR_TOKEN` in a headless CLI), verify
    connectivity and query component availability:

```json
{"action": "test_connection", "name": "nexar"}
```

```json
{
  "action": "request",
  "name": "nexar",
  "graphql_query": "query($q: String!) { supSearchMpn(q: $q, limit: 3) { hits } }",
  "graphql_variables": {"q": "STM32G431CBU6"}
}
```

### B. On-Premises Windchill or Teamcenter PLM Setup

First, have the user add the on-prem host out-of-band to
`${PLUGIN_DATA}/private_network_allowlist.json` (for example
`{"allowed_hosts": ["windchill.internal.example"]}`) or export
`GEMCAD_PRIVATE_NETWORK_ALLOWLIST=windchill.internal.example`, then configure:

```json
{
  "action": "configure",
  "preset": "windchill",
  "name": "plant_windchill",
  "base_url": "https://windchill.internal.example/Windchill/servlet/odata",
  "username": "cad_api_user",
  "allow_private_network": true
}
```

Open the inline vault card for `plant_windchill` (`gemcad_manage_secrets`):

```json
{"action": "open", "connector": "plant_windchill"}
```

After the user saves their password in the card, run read-only PLM queries:

```json
{
  "action": "request",
  "name": "plant_windchill",
  "method": "GET",
  "path": "/v6/ProdMgmt/Parts",
  "query_params": {"$top": "10"}
}
```

### C. Multi-Secret Connector (Onshape API Keys)

```json
{"action": "configure", "preset": "onshape", "name": "onshape_prod"}
```

Open the inline vault card with both `access_key` and `secret_key` slots
pre-populated (`gemcad_manage_secrets`):

```json
{"action": "open", "connector": "onshape_prod"}
```

Once saved by the user, test the connection:

```json
{"action": "test_connection", "name": "onshape_prod"}
```

--------------------------------------------------------------------------------

## 6. Operational Best Practices

-   Never ask users to paste secrets into chat, `connectors.json`, or repository
    files; immediately open the inline OS-keychain card via
    `gemcad_manage_secrets` (or tell headless CLI users the exact
    `GEMCAD_SECRET_<KEY>` env var name from `env_var_fallback`).
-   Always call `gemcad_service_connectors(action="test_connection")` right
    after credentials are saved to confirm auth and DNS/TLS reachability before
    running multi-step BOM or PLM queries.
-   When a user asks to clear or revoke stored credentials, open
    `gemcad_manage_secrets(action="open")` so the user can click **Delete** or
    **Clear all stored secrets** directly inside the local vault card (deletion
    is never model-callable).
-   Native Onshape tools (`onshape_*`) use the dedicated `onshape.*` keychain
    namespace, separate from generic `connector.<name>.*` keys.
-   If a user only needs public COTS `.STEP` models, KiCad footprints, or public
    datasheets without API keys, prefer `cots_search_and_fetch_part`
    (`gemcad-cots`) first.
