"""Generic schema-driven SEP-1865 inline MCP App for OS-keychain secrets.

Provides a service-agnostic inline vault card (`ui://gemcad/vault`) and two
complementary MCP tools so user API keys and tokens are written directly to the
local OS keychain (`secret_store`) without ever entering chat history,
conversation trajectories, or LLM context:

  1. `gemcad_manage_secrets` (model-visible, inline MCP App): accepts only
     non-secret metadata (`connector`, `keys`, `title`, `instructions`, or
     `action="open"|"list"`) and renders the inline vault card returning
     redacted key availability status.
  2. `gemcad_vault_write` (app-only, `_meta.ui.visibility = ["app"]`):
     invoked by the rendered `ui://gemcad/vault` iframe using a per-read
     cryptographic `ui_nonce` embedded in the HTML returned by
     `resources/read`. Relies on MCP host enforcement of
     `_meta.ui.visibility = ["app"]` when `resources/read` is model-callable,
     with `ui_nonce` and server-resolved origin checks as defense-in-depth.
"""

from __future__ import annotations

import collections
from collections.abc import Callable, Mapping, Sequence
import hmac
import json
import os
import pathlib
import secrets
import textwrap
import threading
from typing import Any

import secret_store

VAULT_RESOURCE_URI = "ui://gemcad/vault"
VAULT_MIME_TYPE = "text/html;profile=mcp-app"
MANAGE_SECRETS_TOOL_NAME = "gemcad_manage_secrets"
VAULT_WRITE_TOOL_NAME = "gemcad_vault_write"

_MAX_ACTIVE_UI_NONCES = 32
_MAX_KEYS_PER_REQUEST = 32
_MAX_TITLE_CHARS = 120
_MAX_INSTRUCTIONS_CHARS = 400
_MAX_LABEL_CHARS = 100
_MAX_HINT_CHARS = 240

_FORBIDDEN_RAW_SECRET_ARGS: frozenset[str] = frozenset({
    "secret_value",
    "secret",
    "value",
    "values",
    "entries",
    "token",
    "api_key",
    "access_key",
    "secret_key",
    "client_secret",
    "password",
    "bearer_token",
    "authorization",
})

_BACKEND_LABELS: Mapping[str, str] = {
    "macos_keychain": "macOS Keychain",
    "windows_dpapi": "Windows DPAPI (CurrentUser)",
    "linux_libsecret": "Linux Secret Service (libsecret)",
    "file_0600_encrypted": "Encrypted Local File (0600)",
}

_VAULT_NONCE_LOCK = threading.Lock()
_VAULT_NONCES: collections.deque[str] = collections.deque(
    maxlen=_MAX_ACTIVE_UI_NONCES
)


def issue_ui_nonce() -> str:
  """Issues and records a cryptographic UI session nonce for `resources/read`."""
  nonce = secrets.token_urlsafe(32)
  with _VAULT_NONCE_LOCK:
    _VAULT_NONCES.append(nonce)
  return nonce


def verify_ui_nonce(candidate: Any) -> bool:
  """Verifies `candidate` against active UI session nonces in constant time."""
  if not isinstance(candidate, str) or len(candidate) < 16:
    return False
  with _VAULT_NONCE_LOCK:
    active = tuple(_VAULT_NONCES)
  matched = False
  for expected in active:
    if hmac.compare_digest(candidate, expected):
      matched = True
  return matched


def reset_ui_nonces() -> None:
  """Clears issued UI nonces (primarily for hermetic unit tests)."""
  with _VAULT_NONCE_LOCK:
    _VAULT_NONCES.clear()


def _backend_display_label(backend_name: str) -> str:
  return _BACKEND_LABELS.get(backend_name, backend_name or "Local Keychain")


def _default_label_for_key(norm_key: str) -> str:
  parts = [
      p for p in norm_key.replace("-", " ").replace("_", " ").split(".") if p
  ]
  if not parts:
    return norm_key
  return " / ".join(p.title() for p in parts)


def normalize_key_descriptors(
    raw_keys: Any,
) -> list[dict[str, str]]:
  """Validates and normalizes requested key descriptors (strings or objects).

  Args:
    raw_keys: Optional sequence of key strings or `{key, label, hint}` dicts.

  Returns:
    Deduplicated list of `{key, label, hint}` dicts in input order.

  Raises:
    ValueError: If any key name is invalid or the list exceeds bounds.
  """
  if raw_keys is None:
    return []
  if isinstance(raw_keys, str):
    raw_items: Sequence[Any] = [raw_keys]
  elif isinstance(raw_keys, Sequence) and not isinstance(
      raw_keys, (bytes, bytearray)
  ):
    raw_items = raw_keys
  else:
    raise ValueError(
        "`keys` must be a list of key names or {key, label} objects."
    )
  if len(raw_items) > _MAX_KEYS_PER_REQUEST:
    raise ValueError(f"Too many keys requested (max {_MAX_KEYS_PER_REQUEST}).")

  seen: set[str] = set()
  descriptors: list[dict[str, str]] = []
  for item in raw_items:
    if isinstance(item, str):
      raw_key = item
      raw_label = ""
      raw_hint = ""
    elif isinstance(item, Mapping):
      raw_key = str(item.get("key") or "")
      raw_label = str(item.get("label") or "")
      raw_hint = str(item.get("hint") or "")
    else:
      raise ValueError(
          "Each entry in `keys` must be a string or an object with `key`."
      )
    norm_key = secret_store.normalize_secret_key(raw_key)
    if norm_key in seen:
      continue
    seen.add(norm_key)
    label = raw_label.strip()[:_MAX_LABEL_CHARS] or _default_label_for_key(
        norm_key
    )
    hint = raw_hint.strip()[:_MAX_HINT_CHARS]
    descriptors.append({"key": norm_key, "label": label, "hint": hint})
  return descriptors


def build_secret_vault_next_action(
    *,
    connector: str = "",
    keys: Sequence[str | Mapping[str, str]] = (),
    title: str = "",
    instructions: str = "",
) -> dict[str, Any]:
  """Builds a uniform actionable `next_action` hint for `gemcad_manage_secrets`."""
  arguments: dict[str, Any] = {}
  if connector.strip():
    arguments["connector"] = connector.strip()
  if keys:
    normalized = normalize_key_descriptors(keys)
    arguments["keys"] = [
        {"key": d["key"], "label": d["label"]} if not d["hint"] else d
        for d in normalized
    ]
  if title.strip():
    arguments["title"] = title.strip()[:_MAX_TITLE_CHARS]
  if instructions.strip():
    arguments["instructions"] = instructions.strip()[:_MAX_INSTRUCTIONS_CHARS]
  return {
      "tool": MANAGE_SECRETS_TOOL_NAME,
      "arguments": arguments,
      "note": (
          "Call `gemcad_manage_secrets` to open the local OS-keychain vault"
          " card inline. Never ask the user to paste API keys or tokens into"
          " chat or pass raw secret values in tool arguments."
      ),
  }


def list_mcp_app_resources() -> list[dict[str, Any]]:
  """Returns MCP `resources/list` metadata for the inline secret vault UI."""
  return [{
      "uri": VAULT_RESOURCE_URI,
      "name": "Local OS Keychain Secret Vault",
      "description": (
          "Inline local-only secret vault card for saving, inspecting,"
          " deleting, or clearing API credentials directly in the OS keychain"
          " without sending secret values through chat or model context."
      ),
      "mimeType": VAULT_MIME_TYPE,
      "_meta": {
          "ui": {
              "prefersBorder": True,
              "csp": {
                  "connectDomains": [],
                  "resourceDomains": [],
                  "frameDomains": [],
                  "baseUriDomains": [],
              },
          }
      },
  }]


def _render_vault_html(ui_nonce: str) -> str:
  """Renders the self-contained, strictly offline SEP-1865 vault card HTML."""
  nonce_js = json.dumps(ui_nonce)
  return textwrap.dedent(f"""\
      <!doctype html>
      <html lang="en">
      <head>
      <meta charset="utf-8" />
      <meta name="viewport" content="width=device-width,initial-scale=1" />
      <title>Local OS Keychain Vault</title>
      <style>
      :root {{
        color-scheme: light dark;
        --bg: var(--color-background-primary, #181a1f);
        --surface: var(--color-background-secondary, #22262e);
        --surface-hover: var(--color-background-tertiary, #2a2f3a);
        --fg: var(--color-text-primary, #eceff4);
        --muted: var(--color-text-secondary, #9aa4b2);
        --border: var(--color-border-primary, rgba(148, 163, 184, 0.25));
        --accent: var(--color-accent, #3b82f6);
        --accent-fg: #ffffff;
        --ok-bg: rgba(34, 197, 94, 0.16);
        --ok-fg: #4ade80;
        --warn-bg: rgba(245, 158, 11, 0.16);
        --warn-fg: #fbbf24;
        --danger: #ef4444;
        --danger-bg: rgba(239, 68, 68, 0.14);
        --radius: 10px;
        --font: var(--font-sans, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif);
        --mono: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace);
      }}
      @media (prefers-color-scheme: light) {{
        :root {{
          --bg: var(--color-background-primary, #ffffff);
          --surface: var(--color-background-secondary, #f6f8fa);
          --surface-hover: var(--color-background-tertiary, #eef1f5);
          --fg: var(--color-text-primary, #111827);
          --muted: var(--color-text-secondary, #4b5563);
          --border: var(--color-border-primary, #d1d5db);
          --ok-bg: rgba(22, 163, 74, 0.12);
          --ok-fg: #15803d;
          --warn-bg: rgba(217, 119, 6, 0.12);
          --warn-fg: #b45309;
          --danger: #dc2626;
          --danger-bg: rgba(220, 38, 38, 0.10);
        }}
      }}
      * {{ box-sizing: border-box; }}
      html, body {{
        margin: 0;
        padding: 0;
        background: var(--bg);
        color: var(--fg);
        font-family: var(--font);
        font-size: 13px;
        line-height: 1.45;
      }}
      .card {{
        padding: 14px 16px;
        display: flex;
        flex-direction: column;
        gap: 12px;
      }}
      .header {{
        display: flex;
        align-items: flex-start;
        justify-content: space-between;
        gap: 10px;
        flex-wrap: wrap;
      }}
      .title-wrap {{
        display: flex;
        flex-direction: column;
        gap: 2px;
        min-width: 0;
      }}
      .title {{
        margin: 0;
        font-size: 14px;
        font-weight: 600;
        letter-spacing: -0.01em;
      }}
      .subtitle {{
        margin: 0;
        font-size: 12px;
        color: var(--muted);
      }}
      .pill {{
        display: inline-flex;
        align-items: center;
        gap: 5px;
        font-size: 11px;
        font-weight: 500;
        padding: 3px 8px;
        border-radius: 999px;
        border: 1px solid var(--border);
        background: var(--surface);
        color: var(--muted);
        white-space: nowrap;
      }}
      .instructions {{
        margin: 0;
        padding: 8px 10px;
        border-radius: 8px;
        background: var(--surface);
        border: 1px solid var(--border);
        font-size: 12px;
        color: var(--muted);
      }}
      .rows {{
        display: flex;
        flex-direction: column;
        gap: 10px;
      }}
      .row {{
        padding: 10px 12px;
        border-radius: var(--radius);
        border: 1px solid var(--border);
        background: var(--surface);
        display: flex;
        flex-direction: column;
        gap: 6px;
      }}
      .row-head {{
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 8px;
        flex-wrap: wrap;
      }}
      .row-label {{
        font-weight: 600;
        font-size: 12.5px;
      }}
      .row-meta {{
        font-family: var(--mono);
        font-size: 11px;
        color: var(--muted);
        word-break: break-all;
      }}
      .row-origin {{
        font-family: var(--mono);
        font-size: 11.5px;
        font-weight: 600;
        color: var(--fg);
        background: var(--bg);
        border: 1px solid var(--border);
        border-radius: 6px;
        padding: 4px 8px;
        word-break: break-all;
      }}
      .origin-warn {{
        font-size: 11.5px;
        font-weight: 500;
        color: var(--warn-fg);
        background: var(--warn-bg);
        border: 1px solid var(--warn-fg);
        border-radius: 6px;
        padding: 5px 8px;
        word-break: break-word;
      }}
      .badge {{
        font-size: 11px;
        font-weight: 600;
        padding: 2px 7px;
        border-radius: 999px;
        white-space: nowrap;
      }}
      .badge-ok {{ background: var(--ok-bg); color: var(--ok-fg); }}
      .badge-env {{ background: var(--warn-bg); color: var(--warn-fg); }}
      .badge-missing {{ background: transparent; border: 1px solid var(--border); color: var(--muted); }}
      .input-group {{
        display: flex;
        gap: 6px;
        align-items: center;
      }}
      input[type="password"], input[type="text"] {{
        flex: 1 1 auto;
        min-width: 0;
        height: 32px;
        padding: 0 10px;
        border-radius: 7px;
        border: 1px solid var(--border);
        background: var(--bg);
        color: var(--fg);
        font-family: var(--mono);
        font-size: 12px;
        outline: none;
      }}
      input:focus {{
        border-color: var(--accent);
        box-shadow: 0 0 0 2px rgba(59, 130, 246, 0.22);
      }}
      button {{
        height: 32px;
        padding: 0 11px;
        border-radius: 7px;
        border: 1px solid var(--border);
        background: var(--surface-hover);
        color: var(--fg);
        font-family: var(--font);
        font-size: 12px;
        font-weight: 500;
        cursor: pointer;
        white-space: nowrap;
      }}
      button:hover:not(:disabled) {{ filter: brightness(1.06); }}
      button:disabled {{ opacity: 0.5; cursor: not-allowed; }}
      .btn-primary {{
        background: var(--accent);
        border-color: var(--accent);
        color: var(--accent-fg);
        font-weight: 600;
      }}
      .btn-danger {{
        background: var(--danger-bg);
        border-color: var(--danger);
        color: var(--danger);
      }}
      .btn-ghost {{
        background: transparent;
      }}
      .actions {{
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 8px;
        flex-wrap: wrap;
      }}
      .actions-left, .actions-right {{
        display: flex;
        align-items: center;
        gap: 8px;
        flex-wrap: wrap;
      }}
      .banner {{
        padding: 8px 10px;
        border-radius: 8px;
        font-size: 12px;
        display: none;
      }}
      .banner.show {{ display: block; }}
      .banner.ok {{ background: var(--ok-bg); color: var(--ok-fg); }}
      .banner.err {{ background: var(--danger-bg); color: var(--danger); }}
      .add-box {{
        display: none;
        gap: 6px;
        align-items: center;
      }}
      .add-box.show {{ display: flex; }}
      details {{
        border-top: 1px solid var(--border);
        padding-top: 8px;
      }}
      summary {{
        cursor: pointer;
        font-size: 12px;
        color: var(--muted);
        user-select: none;
      }}
      .stored-list {{
        margin-top: 8px;
        display: flex;
        flex-direction: column;
        gap: 6px;
      }}
      .stored-item {{
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 8px;
        padding: 6px 8px;
        border-radius: 7px;
        background: var(--surface);
        border: 1px solid var(--border);
      }}
      .stored-empty {{
        font-size: 12px;
        color: var(--muted);
        padding: 4px 0;
      }}
      </style>
      </head>
      <body>
      <div class="card" id="vault-root">
        <div class="header">
          <div class="title-wrap">
            <h1 class="title" id="vault-title">Local OS Keychain Vault</h1>
            <p class="subtitle">Saved directly to your local OS keychain &mdash; values never enter chat or model context.</p>
          </div>
          <span class="pill" id="backend-pill">Local Keychain</span>
        </div>
        <p class="instructions" id="vault-instructions" style="display:none"></p>
        <div class="banner" id="status-banner" role="status" aria-live="polite"></div>
        <form id="vault-form" autocomplete="off">
          <div class="rows" id="key-rows"></div>
          <div class="add-box" id="add-key-box" style="margin-top:10px">
            <input type="text" id="new-key-input" placeholder="Custom key name (e.g. vendor.api_key)" autocomplete="off" spellcheck="false" />
            <button type="button" id="confirm-add-key-btn">Add</button>
            <button type="button" class="btn-ghost" id="cancel-add-key-btn">Cancel</button>
          </div>
          <div class="actions" style="margin-top:12px">
            <div class="actions-left">
              <button type="submit" class="btn-primary" id="save-btn">Save to Keychain</button>
              <button type="button" class="btn-ghost" id="add-key-btn">+ Add key</button>
            </div>
            <div class="actions-right">
              <button type="button" class="btn-ghost" id="refresh-btn">Refresh</button>
            </div>
          </div>
        </form>
        <details id="all-keys-details">
          <summary id="all-keys-summary">Manage stored keys (0)</summary>
          <div class="stored-list" id="stored-list"></div>
          <div class="actions" style="margin-top:8px">
            <div class="actions-left">
              <button type="button" class="btn-danger" id="clear-all-btn">Clear all stored secrets</button>
              <button type="button" class="btn-ghost" id="cancel-clear-btn" style="display:none">Cancel</button>
            </div>
          </div>
        </details>
      </div>
      <script>
      (function() {{
        "use strict";
        const VAULT_UI_NONCE = {nonce_js};
        const state = {{
          title: "Local OS Keychain Vault",
          instructions: "",
          connector: "",
          backendLabel: "Local Keychain",
          requestedKeys: [],
          storedKeys: [],
          busy: false,
          confirmClearAll: false,
        }};

        let nextRpcId = 1;
        const pendingRpc = new Map();

        function postMessageToHost(msg) {{
          try {{
            window.parent.postMessage(msg, "*");
          }} catch (_e) {{
            // Standalone preview without a parent frame.
          }}
        }}

        function sendNotification(method, params) {{
          postMessageToHost({{ jsonrpc: "2.0", method: method, params: params || {{}} }});
        }}

        function sendRequest(method, params) {{
          const id = nextRpcId++;
          return new Promise(function(resolve, reject) {{
            pendingRpc.set(id, {{ resolve: resolve, reject: reject }});
            postMessageToHost({{ jsonrpc: "2.0", id: id, method: method, params: params || {{}} }});
          }});
        }}

        function applyHostContext(ctx) {{
          if (!ctx || typeof ctx !== "object") return;
          if (ctx.styles && ctx.styles.variables && typeof ctx.styles.variables === "object") {{
            const rootStyle = document.documentElement.style;
            Object.keys(ctx.styles.variables).forEach(function(k) {{
              const v = ctx.styles.variables[k];
              if (typeof k === "string" && k.startsWith("--") && typeof v === "string") {{
                rootStyle.setProperty(k, v);
              }}
            }});
          }}
        }}

        function reportSize() {{
          const rect = document.documentElement.getBoundingClientRect();
          const h = Math.max(180, Math.ceil(document.body.scrollHeight || rect.height || 260));
          const w = Math.max(320, Math.ceil(rect.width || 480));
          sendNotification("ui/notifications/size-changed", {{ width: w, height: h }});
        }}

        function setBanner(kind, message) {{
          const el = document.getElementById("status-banner");
          el.textContent = message || "";
          el.className = "banner" + (message ? (" show " + kind) : "");
          reportSize();
        }}

        function setBusy(flag) {{
          state.busy = !!flag;
          document.getElementById("save-btn").disabled = state.busy;
          document.getElementById("refresh-btn").disabled = state.busy;
          document.getElementById("clear-all-btn").disabled = state.busy;
        }}

        function parseToolPayload(resultObj) {{
          if (!resultObj || typeof resultObj !== "object") return null;
          if (resultObj.structuredContent && typeof resultObj.structuredContent === "object") {{
            return resultObj.structuredContent;
          }}
          if (Array.isArray(resultObj.content)) {{
            for (let i = 0; i < resultObj.content.length; i++) {{
              const item = resultObj.content[i];
              if (item && item.type === "text" && typeof item.text === "string") {{
                try {{
                  return JSON.parse(item.text);
                }} catch (_err) {{
                  // Ignore non-JSON text item.
                }}
              }}
            }}
          }}
          return resultObj;
        }}

        function applyPayload(data) {{
          if (!data || typeof data !== "object") return;
          if (typeof data.title === "string" && data.title.trim()) {{
            state.title = data.title.trim();
          }}
          if (typeof data.instructions === "string") {{
            state.instructions = data.instructions.trim();
          }}
          if (typeof data.connector === "string") {{
            state.connector = data.connector.trim();
          }}
          if (typeof data.backend_label === "string" && data.backend_label.trim()) {{
            state.backendLabel = data.backend_label.trim();
          }} else if (typeof data.backend === "string" && data.backend.trim()) {{
            state.backendLabel = data.backend.trim();
          }}
          if (Array.isArray(data.requested_keys)) {{
            state.requestedKeys = data.requested_keys.slice();
          }}
          if (Array.isArray(data.stored_keys)) {{
            state.storedKeys = data.stored_keys.slice();
          }}
          render();
        }}

        function currentKeyDescriptors() {{
          return state.requestedKeys.map(function(item) {{
            return {{ key: item.key, label: item.label || item.key, hint: item.hint || "" }};
          }});
        }}

        function render() {{
          document.getElementById("vault-title").textContent = state.title;
          document.getElementById("backend-pill").textContent = state.backendLabel;

          const instrEl = document.getElementById("vault-instructions");
          if (state.instructions) {{
            instrEl.textContent = state.instructions;
            instrEl.style.display = "block";
          }} else {{
            instrEl.textContent = "";
            instrEl.style.display = "none";
          }}

          const rowsEl = document.getElementById("key-rows");
          const existingDrafts = new Map();
          rowsEl.querySelectorAll("input[data-secret-key]").forEach(function(inp) {{
            existingDrafts.set(inp.getAttribute("data-secret-key"), inp.value);
          }});
          rowsEl.textContent = "";

          const rowsToRender = state.requestedKeys.length > 0
            ? state.requestedKeys
            : state.storedKeys;

          if (rowsToRender.length === 0) {{
            const emptyRow = document.createElement("div");
            emptyRow.className = "row";
            const msg = document.createElement("div");
            msg.className = "subtitle";
            msg.textContent = "No credentials requested yet. Click '+ Add key' to store a secret locally in your OS keychain.";
            emptyRow.appendChild(msg);
            rowsEl.appendChild(emptyRow);
          }} else {{
            rowsToRender.forEach(function(item) {{
              const row = document.createElement("div");
              row.className = "row";

              const head = document.createElement("div");
              head.className = "row-head";

              const labelEl = document.createElement("span");
              labelEl.className = "row-label";
              labelEl.textContent = item.label || item.key;
              head.appendChild(labelEl);

              const badge = document.createElement("span");
              if (item.env_override_active) {{
                badge.className = "badge badge-env";
                badge.textContent = item.stored ? "Env Var + Stored" : "Set via Env Var";
              }} else if (item.stored && item.origin_mismatch) {{
                badge.className = "badge badge-env";
                badge.textContent = "Re-bind Warning";
              }} else if (item.stored && item.target_origin && !item.bound_origin) {{
                badge.className = "badge badge-env";
                badge.textContent = "Re-save to bind";
              }} else if (item.stored) {{
                badge.className = "badge badge-ok";
                badge.textContent = "Stored";
              }} else {{
                badge.className = "badge badge-missing";
                badge.textContent = "Not set";
              }}
              head.appendChild(badge);
              row.appendChild(head);

              const meta = document.createElement("div");
              meta.className = "row-meta";
              meta.textContent = item.key + (item.env_override_var ? ("  \u00b7  env: " + item.env_override_var) : "");
              row.appendChild(meta);

              if (item.target_origin || item.bound_origin) {{
                const originEl = document.createElement("div");
                originEl.className = "row-origin";
                originEl.textContent = item.target_origin
                  ? ("Allowed origin: " + item.target_origin)
                  : ("Bound origin: " + item.bound_origin);
                row.appendChild(originEl);
              }}

              if (item.origin_mismatch && item.bound_origin && item.target_origin) {{
                const warnEl = document.createElement("div");
                warnEl.className = "origin-warn";
                warnEl.textContent =
                  "Re-binding warning: currently bound to " + item.bound_origin +
                  ". Saving a new value will re-bind this secret to " + item.target_origin + ".";
                row.appendChild(warnEl);
              }} else if (item.stored && item.target_origin && !item.bound_origin) {{
                const warnEl = document.createElement("div");
                warnEl.className = "origin-warn";
                warnEl.textContent =
                  "Existing stored secret has no bound origin yet. Re-save its value below to bind it to " + item.target_origin + ".";
                row.appendChild(warnEl);
              }}

              if (item.hint) {{
                const hintEl = document.createElement("div");
                hintEl.className = "subtitle";
                hintEl.textContent = item.hint;
                row.appendChild(hintEl);
              }}

              const group = document.createElement("div");
              group.className = "input-group";

              const input = document.createElement("input");
              input.type = "password";
              input.setAttribute("data-secret-key", item.key);
              if (item.target_origin) {{
                input.setAttribute("data-allowed-origin", item.target_origin);
              }}
              input.setAttribute("autocomplete", "off");
              input.setAttribute("spellcheck", "false");
              input.placeholder = item.stored ? "Enter new value to rotate (leave blank to keep)" : "Paste secret value...";
              if (existingDrafts.has(item.key)) {{
                input.value = existingDrafts.get(item.key) || "";
              }}
              group.appendChild(input);

              const toggleBtn = document.createElement("button");
              toggleBtn.type = "button";
              toggleBtn.className = "btn-ghost";
              toggleBtn.textContent = "Show";
              toggleBtn.addEventListener("click", function() {{
                const showing = input.type === "text";
                input.type = showing ? "password" : "text";
                toggleBtn.textContent = showing ? "Show" : "Hide";
              }});
              group.appendChild(toggleBtn);

              if (item.stored) {{
                const delBtn = document.createElement("button");
                delBtn.type = "button";
                delBtn.className = "btn-danger";
                delBtn.textContent = "Delete";
                delBtn.addEventListener("click", function() {{
                  handleDeleteKey(item.key);
                }});
                group.appendChild(delBtn);
              }}

              row.appendChild(group);
              rowsEl.appendChild(row);
            }});
          }}

          const storedOnly = state.storedKeys.filter(function(k) {{ return !!k.stored; }});
          document.getElementById("all-keys-summary").textContent =
            "Manage stored keys (" + storedOnly.length + ")";

          const storedList = document.getElementById("stored-list");
          storedList.textContent = "";
          if (storedOnly.length === 0) {{
            const empty = document.createElement("div");
            empty.className = "stored-empty";
            empty.textContent = "No secrets currently stored in the local keychain.";
            storedList.appendChild(empty);
          }} else {{
            storedOnly.forEach(function(item) {{
              const line = document.createElement("div");
              line.className = "stored-item";
              const nameSpan = document.createElement("span");
              nameSpan.className = "row-meta";
              const originSuffix = item.bound_origin
                ? ("  \u00b7  origin: " + item.bound_origin)
                : "  \u00b7  origin: unbound";
              nameSpan.textContent = item.key + originSuffix;
              line.appendChild(nameSpan);

              const rmBtn = document.createElement("button");
              rmBtn.type = "button";
              rmBtn.className = "btn-danger";
              rmBtn.textContent = "Delete";
              rmBtn.addEventListener("click", function() {{
                handleDeleteKey(item.key);
              }});
              line.appendChild(rmBtn);
              storedList.appendChild(line);
            }});
          }}

          const clearBtn = document.getElementById("clear-all-btn");
          const cancelClearBtn = document.getElementById("cancel-clear-btn");
          if (state.confirmClearAll) {{
            clearBtn.textContent = "Confirm: delete ALL stored secrets";
            cancelClearBtn.style.display = "inline-block";
          }} else {{
            clearBtn.textContent = "Clear all stored secrets";
            cancelClearBtn.style.display = "none";
          }}
          clearBtn.disabled = state.busy || storedOnly.length === 0;
          reportSize();
        }}

        async function callVaultWrite(args) {{
          setBusy(true);
          try {{
            const payload = Object.assign({{
              ui_nonce: VAULT_UI_NONCE,
              keys: currentKeyDescriptors(),
            }}, state.connector ? {{ connector: state.connector }} : {{}}, args);
            const result = await sendRequest("tools/call", {{
              name: "gemcad_vault_write",
              arguments: payload,
            }});
            const parsed = parseToolPayload(result);
            if (!parsed || parsed.ok === false || result.isError) {{
              setBanner("err", (parsed && parsed.error) ? parsed.error : "Vault operation failed.");
              return null;
            }}
            applyPayload(parsed);
            return parsed;
          }} catch (err) {{
            setBanner("err", err && err.message ? err.message : "Failed to reach local MCP server.");
            return null;
          }} finally {{
            setBusy(false);
          }}
        }}

        function notifyModelContextRedacted(summaryText) {{
          try {{
            sendRequest("ui/update-model-context", {{
              content: [{{ type: "text", text: summaryText }}],
            }}).catch(function() {{}});
          }} catch (_e) {{
            // Optional host capability; ignore if unsupported.
          }}
        }}

        async function handleSave(evt) {{
          evt.preventDefault();
          const inputs = Array.from(document.querySelectorAll("input[data-secret-key]"));
          const entries = [];
          inputs.forEach(function(inp) {{
            const val = inp.value;
            if (val && val.length > 0) {{
              const entry = {{ key: inp.getAttribute("data-secret-key"), value: val }};
              const allowedOrigin = inp.getAttribute("data-allowed-origin");
              if (allowedOrigin) {{
                entry.allowed_origin = allowedOrigin;
              }}
              entries.push(entry);
            }}
          }});
          if (entries.length === 0) {{
            setBanner("err", "Enter at least one non-empty secret value before saving.");
            return;
          }}
          const parsed = await callVaultWrite({{ action: "set", entries: entries }});
          if (parsed) {{
            document.querySelectorAll("input[data-secret-key]").forEach(function(inp) {{
              inp.value = "";
            }});
            const saved = Array.isArray(parsed.saved_keys) ? parsed.saved_keys : entries.map(function(e) {{ return e.key; }});
            setBanner(
              "ok",
              "Saved " + saved.length + " secret(s) locally to " + state.backendLabel + ". Tell the agent to continue."
            );
            notifyModelContextRedacted(
              "User saved credentials in local OS keychain for keys: " + saved.join(", ") + " (values redacted). Ready to retry."
            );
          }}
        }}

        async function handleDeleteKey(keyName) {{
          state.confirmClearAll = false;
          const parsed = await callVaultWrite({{ action: "delete", key: keyName }});
          if (parsed) {{
            setBanner("ok", "Deleted '" + keyName + "' from " + state.backendLabel + ".");
          }}
        }}

        async function handleClearAll() {{
          if (!state.confirmClearAll) {{
            state.confirmClearAll = true;
            render();
            return;
          }}
          state.confirmClearAll = false;
          const parsed = await callVaultWrite({{ action: "clear_all" }});
          if (parsed) {{
            const n = Number(parsed.deleted_count || 0);
            setBanner("ok", "Cleared " + n + " stored secret(s) from " + state.backendLabel + ".");
          }}
        }}

        document.getElementById("vault-form").addEventListener("submit", handleSave);
        document.getElementById("refresh-btn").addEventListener("click", function() {{
          state.confirmClearAll = false;
          callVaultWrite({{ action: "status" }});
        }});
        document.getElementById("clear-all-btn").addEventListener("click", handleClearAll);
        document.getElementById("cancel-clear-btn").addEventListener("click", function() {{
          state.confirmClearAll = false;
          render();
        }});
        document.getElementById("add-key-btn").addEventListener("click", function() {{
          const box = document.getElementById("add-key-box");
          box.classList.add("show");
          document.getElementById("new-key-input").focus();
          reportSize();
        }});
        document.getElementById("cancel-add-key-btn").addEventListener("click", function() {{
          document.getElementById("add-key-box").classList.remove("show");
          document.getElementById("new-key-input").value = "";
          reportSize();
        }});
        document.getElementById("confirm-add-key-btn").addEventListener("click", function() {{
          const raw = (document.getElementById("new-key-input").value || "").trim().toLowerCase();
          if (!/^[a-z0-9][a-z0-9_.-]{{0,127}}$/.test(raw) || raw.indexOf("..") !== -1) {{
            setBanner("err", "Key must match [a-z0-9][a-z0-9_.-]{{0,127}} without '..'.");
            return;
          }}
          const exists = state.requestedKeys.some(function(k) {{ return k.key === raw; }});
          if (!exists) {{
            state.requestedKeys.push({{
              key: raw,
              label: raw,
              hint: "",
              stored: false,
              configured: false,
              env_override_active: false,
              env_override_var: "GEMCAD_SECRET_" + raw.replace(/[^a-z0-9]+/gi, "_").replace(/^_|_$/g, "").toUpperCase(),
            }});
          }}
          document.getElementById("add-key-box").classList.remove("show");
          document.getElementById("new-key-input").value = "";
          setBanner("", "");
          render();
          callVaultWrite({{ action: "status" }});
        }});

        window.addEventListener("message", function(event) {{
          if (event.source !== window.parent) return;
          const msg = event.data;
          if (!msg || typeof msg !== "object" || msg.jsonrpc !== "2.0") return;

          if (msg.id !== undefined && !msg.method && pendingRpc.has(msg.id)) {{
            const entry = pendingRpc.get(msg.id);
            pendingRpc.delete(msg.id);
            if (msg.error) {{
              entry.reject(new Error(msg.error.message || "RPC error"));
            }} else {{
              entry.resolve(msg.result);
            }}
            return;
          }}

          if (msg.method === "ping" && msg.id !== undefined) {{
            postMessageToHost({{ jsonrpc: "2.0", id: msg.id, result: {{}} }});
            return;
          }}
          if (msg.method === "ui/resource-teardown" && msg.id !== undefined) {{
            postMessageToHost({{ jsonrpc: "2.0", id: msg.id, result: {{}} }});
            return;
          }}
          if (msg.method === "ui/notifications/host-context-changed") {{
            applyHostContext(msg.params);
            return;
          }}
          if (msg.method === "ui/notifications/tool-result") {{
            const parsed = parseToolPayload(msg.params);
            if (parsed) applyPayload(parsed);
            return;
          }}
        }});

        if (typeof ResizeObserver === "function") {{
          const ro = new ResizeObserver(function() {{ reportSize(); }});
          ro.observe(document.body);
        }}

        render();
        sendRequest("ui/initialize", {{
          protocolVersion: "2026-01-26",
          appInfo: {{ name: "gemcad-secret-vault", version: "1.0.0" }},
          appCapabilities: {{}},
        }}).then(function(res) {{
          if (res && res.hostContext) {{
            applyHostContext(res.hostContext);
          }}
          sendNotification("ui/notifications/initialized", {{}});
          reportSize();
        }}).catch(function() {{
          reportSize();
        }});
      }})();
      </script>
      </body>
      </html>
  """)


def read_mcp_app_resource(uri: str) -> dict[str, Any] | None:
  """Serves `ui://gemcad/vault` HTML with a fresh per-read UI session nonce.

  Args:
    uri: Requested MCP resource URI.

  Returns:
    An MCP `resources/read` result dict containing the rendered inline vault
    HTML and offline CSP metadata, or `None` when `uri` does not match
    `VAULT_RESOURCE_URI`.
  """
  clean_uri = (uri or "").strip()
  if clean_uri != VAULT_RESOURCE_URI:
    return None
  ui_nonce = issue_ui_nonce()
  html = _render_vault_html(ui_nonce)
  return {
      "contents": [{
          "uri": VAULT_RESOURCE_URI,
          "mimeType": VAULT_MIME_TYPE,
          "text": html,
          "_meta": {
              "ui": {
                  "prefersBorder": True,
                  "csp": {
                      "connectDomains": [],
                      "resourceDomains": [],
                      "frameDomains": [],
                      "baseUriDomains": [],
                  },
              }
          },
      }]
  }


def _resolve_server_target_origin(
    key: str,
    desc: Mapping[str, str],
    resolve_key_origin: Callable[[str], str] | None,
) -> str:
  """Resolves a server-side canonical target origin for `key`."""
  raw_origin = str(desc.get("target_origin") or "").strip()
  if not raw_origin and callable(resolve_key_origin):
    try:
      raw_origin = str(resolve_key_origin(key) or "").strip()
    except (ValueError, RuntimeError):
      raw_origin = ""
  if not raw_origin:
    return ""
  try:
    return secret_store.normalize_origin(raw_origin)
  except ValueError:
    return ""


def _build_key_status_entry(
    key: str,
    meta: Mapping[str, Any],
    *,
    label: str,
    target_origin: str,
    hint: str | None = None,
) -> dict[str, Any]:
  """Builds a redacted key status entry with server-resolved origin metadata."""
  stored = bool(meta.get("stored"))
  bound_origin = str(meta.get("allowed_origin") or "")
  entry: dict[str, Any] = {
      "key": key,
      "label": label,
      "configured": bool(meta.get("configured")),
      "stored": stored,
      "env_override_active": bool(meta.get("env_override_active")),
      "env_override_var": str(meta.get("env_override_var") or ""),
      "backend": str(meta.get("backend") or ""),
      "target_origin": target_origin,
      "bound_origin": bound_origin,
      "origin_mismatch": bool(
          stored
          and target_origin
          and bound_origin
          and bound_origin != target_origin
      ),
      "origin_approved": bool(
          stored and target_origin and bound_origin == target_origin
      ),
  }
  if hint is not None:
    entry["hint"] = hint
  return entry


def _build_redacted_status_snapshot(
    store: secret_store.SecretStore,
    requested_descriptors: Sequence[Mapping[str, str]],
    *,
    extra_known_keys: Sequence[str] = (),
    resolve_key_origin: Callable[[str], str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
  """Builds redacted status lists for requested keys and all stored keys."""
  requested_keys = [d["key"] for d in requested_descriptors]
  all_meta = store.list_keys(
      extra_keys=tuple(requested_keys) + tuple(extra_known_keys)
  )
  by_key = {item["key"]: item for item in all_meta}
  default_backend = str(store.backend_info().get("backend") or "")

  requested_out = [
      _build_key_status_entry(
          desc["key"],
          by_key.get(desc["key"])
          or {
              "env_override_var": secret_store.env_var_name(desc["key"]),
              "backend": default_backend,
          },
          label=desc.get("label") or _default_label_for_key(desc["key"]),
          hint=desc.get("hint") or "",
          target_origin=_resolve_server_target_origin(
              desc["key"], desc, resolve_key_origin
          ),
      )
      for desc in requested_descriptors
  ]
  stored_out = [
      _build_key_status_entry(
          item["key"],
          item,
          label=_default_label_for_key(item["key"]),
          target_origin=_resolve_server_target_origin(
              item["key"], {}, resolve_key_origin
          ),
      )
      for item in all_meta
      if item.get("stored") or item.get("env_override_active")
  ]
  return requested_out, stored_out


MANAGE_SECRETS_TOOL_SCHEMA: dict[str, Any] = {
    "name": MANAGE_SECRETS_TOOL_NAME,
    "description": (
        "Opens a local-only inline OS-keychain secret vault card so the user"
        " can enter, rotate, inspect, delete, or clear API keys and tokens"
        " directly in their OS keychain without secrets ever entering chat or"
        " model context. Pass `connector` (to load a configured connector's"
        " credential slots) or `keys` (list of logical key names or"
        " `{key, label, hint}` objects) with a descriptive `title`. Never ask"
        " the user to paste API keys, passwords, or tokens in chat or pass raw"
        " secret values to tools. Returns only non-secret status metadata."
    ),
    "_meta": {
        "ui": {
            "resourceUri": VAULT_RESOURCE_URI,
        }
    },
    "inputSchema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["open", "list"],
                "default": "open",
                "description": (
                    "'open' renders the inline OS-keychain entry card (where"
                    " the user can save, rotate, delete, or clear secrets"
                    " interactively); 'list' returns redacted stored key"
                    " status. Destructive delete/clear actions require direct"
                    " user clicks inside the inline card (never"
                    " model-callable)."
                ),
            },
            "connector": {
                "type": "string",
                "description": (
                    "Optional configured connector name whose `secret_refs`"
                    " should be pre-populated in the vault card."
                ),
            },
            "keys": {
                "type": "array",
                "description": (
                    "Optional list of `{key, label, hint}` credential slots to"
                    " display in the vault card (for example"
                    ' `[{"key": "onshape.access_key", "label": "Onshape'
                    ' Access Key"}]`).'
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "key": {
                            "type": "string",
                            "description": "Logical secret key name.",
                        },
                        "label": {
                            "type": "string",
                            "description": "Human-readable field label.",
                        },
                        "hint": {
                            "type": "string",
                            "description": "Optional non-secret field hint.",
                        },
                    },
                    "required": ["key"],
                },
            },
            "title": {
                "type": "string",
                "description": "Short heading shown at the top of the card.",
            },
            "instructions": {
                "type": "string",
                "description": (
                    "Optional brief non-secret setup note shown in the card"
                    " (e.g. where to generate API keys)."
                ),
            },
        },
        "required": [],
    },
}


VAULT_WRITE_TOOL_SCHEMA: dict[str, Any] = {
    "name": VAULT_WRITE_TOOL_NAME,
    "description": (
        "App-only local vault writer invoked exclusively by the inline"
        " `ui://gemcad/vault` MCP App using a per-read UI session nonce."
    ),
    "_meta": {
        "ui": {
            "visibility": ["app"],
        }
    },
    "inputSchema": {
        "type": "object",
        "properties": {
            "ui_nonce": {
                "type": "string",
                "description": "Session nonce embedded in ui://gemcad/vault.",
            },
            "action": {
                "type": "string",
                "enum": [
                    "set",
                    "delete",
                    "clear_all",
                    "status",
                ],
                "default": "status",
            },
            "connector": {"type": "string"},
            "entries": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "key": {"type": "string"},
                        "value": {"type": "string"},
                        "allowed_origin": {"type": "string"},
                    },
                    "required": ["key", "value"],
                },
            },
            "key": {"type": "string"},
            "value": {"type": "string"},
            "allowed_origin": {"type": "string"},
            "keys": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "key": {"type": "string"},
                        "label": {"type": "string"},
                        "hint": {"type": "string"},
                    },
                    "required": ["key"],
                },
            },
        },
        "required": ["ui_nonce", "action"],
    },
}


def handle_manage_secrets(
    args: Mapping[str, Any],
    *,
    store: secret_store.SecretStore | None = None,
    data_dir: str | pathlib.Path | None = None,
    resolve_connector_keys: (
        Callable[[str], tuple[list[dict[str, str]], str, str]] | None
    ) = None,
    list_extra_known_keys: Callable[[], Sequence[str]] | None = None,
    resolve_key_origin: Callable[[str], str] | None = None,
) -> dict[str, Any]:
  """Handles `gemcad_manage_secrets` (model-visible inline vault card tool)."""
  clean_args = args if isinstance(args, Mapping) else {}
  forbidden = sorted(
      k
      for k in clean_args
      if str(k).strip().lower() in _FORBIDDEN_RAW_SECRET_ARGS
  )
  if forbidden:
    return {
        "ok": False,
        "status": "error",
        "error_code": "raw_secret_tool_arg_disabled",
        "error": (
            f"Raw secret parameter(s) {forbidden} are not accepted by"
            f" `{MANAGE_SECRETS_TOOL_NAME}` so credentials never enter chat or"
            " model context. Call `gemcad_manage_secrets` with only `connector`"
            " or `keys` (key names only) to render the local inline vault card."
        ),
        "next_action": build_secret_vault_next_action(
            connector=str(clean_args.get("connector") or ""),
            title=str(clean_args.get("title") or "Local OS Keychain Vault"),
        ),
    }

  active_store = store or secret_store.SecretStore(data_dir=data_dir)
  action = str(clean_args.get("action") or "open").strip().lower()
  connector_name = str(clean_args.get("connector") or "").strip()
  title = str(clean_args.get("title") or "").strip()[:_MAX_TITLE_CHARS]
  instructions = str(clean_args.get("instructions") or "").strip()[
      :_MAX_INSTRUCTIONS_CHARS
  ]

  descriptors: list[dict[str, str]] = []
  if connector_name and callable(resolve_connector_keys):
    try:
      conn_keys, conn_title, conn_instr = resolve_connector_keys(connector_name)
    except (ValueError, RuntimeError) as err:
      return {
          "ok": False,
          "status": "error",
          "action": action,
          "error": str(err),
      }
    descriptors.extend(conn_keys)
    if conn_title:
      title = conn_title[:_MAX_TITLE_CHARS]
    if conn_instr:
      if instructions and instructions not in conn_instr:
        instructions = f"{conn_instr} {instructions}"[:_MAX_INSTRUCTIONS_CHARS]
      else:
        instructions = conn_instr[:_MAX_INSTRUCTIONS_CHARS]

  if clean_args.get("keys") is not None:
    try:
      explicit_descs = normalize_key_descriptors(clean_args.get("keys"))
    except ValueError as err:
      return {
          "ok": False,
          "status": "error",
          "action": action,
          "error": str(err),
      }
    existing_keys = {d["key"] for d in descriptors}
    for desc in explicit_descs:
      if desc["key"] not in existing_keys:
        descriptors.append(desc)
        existing_keys.add(desc["key"])

  if not title:
    title = (
        f"{connector_name} Credentials"
        if connector_name
        else "Local OS Keychain Vault"
    )

  extra_known = (
      tuple(list_extra_known_keys()) if callable(list_extra_known_keys) else ()
  )
  backend_info = active_store.backend_info()
  backend = str(backend_info.get("backend") or "")
  backend_label = _backend_display_label(backend)

  if action in ("delete", "clear_all"):
    return {
        "ok": False,
        "status": "error",
        "action": action,
        "error_code": "interactive_ui_required",
        "error": (
            f"Destructive vault action {action!r} is disabled on model-callable"
            f" `{MANAGE_SECRETS_TOOL_NAME}` to prevent prompt-injected"
            " credential deletion. Call `gemcad_manage_secrets(action='open')`"
            " so the user can click Delete or Clear all directly inside the"
            " local inline vault card."
        ),
        "next_action": build_secret_vault_next_action(
            connector=connector_name,
            keys=descriptors,
            title=title,
            instructions=instructions,
        ),
    }
  if action not in ("open", "list"):
    return {
        "ok": False,
        "status": "error",
        "action": action,
        "error": (
            f"Unsupported action {action!r}. Supported actions: 'open', 'list'."
        ),
    }

  requested_status, stored_status = _build_redacted_status_snapshot(
      active_store,
      descriptors,
      extra_known_keys=extra_known,
      resolve_key_origin=resolve_key_origin,
  )
  env_fallbacks = [
      item["env_override_var"]
      for item in requested_status
      if item.get("env_override_var")
  ]
  structured = {
      "ok": True,
      "status": "ok",
      "action": action,
      "title": title,
      "instructions": instructions,
      "connector": connector_name,
      "backend": backend,
      "backend_label": backend_label,
      "requested_keys": requested_status,
      "stored_keys": stored_status,
      "env_var_fallback": env_fallbacks,
  }
  result: dict[str, Any] = {
      **structured,
      "vault_resource_uri": VAULT_RESOURCE_URI,
      "agent_guidance": (
          "The inline local OS-keychain vault card is now displayed to the"
          " user. Ask the user to enter, rotate, delete, or clear their"
          " credential(s) in the card above (or set the listed"
          " `env_var_fallback` variables in headless/CLI environments), then"
          " tell you to continue. Never ask the user to paste secret values in"
          " chat. Once saved, retry the target connector or CAD tool directly."
      ),
      "_mcp_structured_content": structured,
  }
  return result


def _clear_local_oauth_token_files(
    active_store: secret_store.SecretStore,
) -> list[str]:
  """Deletes persisted local OAuth token files managed alongside the vault.

  Removes `${PLUGIN_DATA}/onshape_oauth.json` for `active_store`, and when
  operating on the default plugin data directory also removes any legacy
  `~/.config/gemcad/onshape_oauth.json` or non-CitC `GEMCAD_ONSHAPE_OAUTH_PATH`
  file so `clear_all` leaves zero cached OAuth tokens behind.

  Args:
    active_store: Target `SecretStore` instance being cleared.

  Returns:
    Sorted list of unique removed filenames (basenames only, zero paths).
  """
  candidates: list[pathlib.Path] = [
      active_store.data_dir / "onshape_oauth.json"
  ]
  try:
    is_default_store = (
        active_store.data_dir.resolve()
        == secret_store.resolve_data_dir().resolve()
    )
  except (OSError, secret_store.SecretStoreError):
    is_default_store = False
  if is_default_store:
    candidates.append(
        pathlib.Path.home() / ".config" / "gemcad" / "onshape_oauth.json"
    )
    explicit_oauth = os.environ.get("GEMCAD_ONSHAPE_OAUTH_PATH", "").strip()
    if explicit_oauth:
      candidates.append(pathlib.Path(explicit_oauth).expanduser())

  seen: set[pathlib.Path] = set()
  removed_names: set[str] = set()
  for candidate in candidates:
    try:
      resolved = candidate.resolve()
    except OSError:
      continue
    if resolved in seen or str(resolved).startswith("/nonexistent/workspace/"):
      continue
    seen.add(resolved)
    if not resolved.is_file():
      continue
    try:
      resolved.unlink(missing_ok=True)
      removed_names.add(resolved.name)
    except OSError:
      pass
  return sorted(removed_names)


def handle_vault_write(
    args: Mapping[str, Any],
    *,
    store: secret_store.SecretStore | None = None,
    data_dir: str | pathlib.Path | None = None,
    list_extra_known_keys: Callable[[], Sequence[str]] | None = None,
    resolve_key_origin: Callable[[str], str] | None = None,
    resolve_configured_key_origin: Callable[[str], str] | None = None,
) -> dict[str, Any]:
  """Handles `gemcad_vault_write` (app-only, nonce-authenticated)."""
  clean_args = args if isinstance(args, Mapping) else {}
  raw_secrets_to_redact: list[str] = []
  raw_val = clean_args.get("value")
  if isinstance(raw_val, str) and raw_val:
    raw_secrets_to_redact.append(raw_val)
  raw_entries = clean_args.get("entries")
  if isinstance(raw_entries, Sequence) and not isinstance(
      raw_entries, (str, bytes)
  ):
    for item in raw_entries:
      if isinstance(item, Mapping):
        item_val = item.get("value")
        if isinstance(item_val, str) and item_val:
          raw_secrets_to_redact.append(item_val)

  if not verify_ui_nonce(clean_args.get("ui_nonce")):
    return {
        "ok": False,
        "status": "error",
        "error_code": "vault_ui_nonce_required",
        "error": (
            f"`{VAULT_WRITE_TOOL_NAME}` can only be called by the rendered"
            f" inline `{VAULT_RESOURCE_URI}` MCP App card. Call"
            f" `{MANAGE_SECRETS_TOOL_NAME}` to open the local keychain card"
            " for the user, or set `GEMCAD_SECRET_<KEY>` environment"
            " variables in headless/CLI sessions."
        ),
        "next_action": build_secret_vault_next_action(),
    }

  active_store = store or secret_store.SecretStore(data_dir=data_dir)
  action = str(clean_args.get("action") or "status").strip().lower()
  extra_known = (
      tuple(list_extra_known_keys()) if callable(list_extra_known_keys) else ()
  )

  try:
    descriptors = normalize_key_descriptors(clean_args.get("keys"))
  except ValueError as err:
    return {
        "ok": False,
        "status": "error",
        "action": action,
        "error": secret_store.redact_secrets(str(err), raw_secrets_to_redact),
    }

  saved_keys: list[str] = []
  deleted_keys: list[str] = []
  cleared_oauth_files: list[str] = []

  def _validate_write_origin(norm_k: str, raw_origin: Any) -> str | None:
    if raw_origin is None:
      return None
    if not isinstance(raw_origin, str):
      raise ValueError(f"allowed_origin for {norm_k!r} must be a string.")
    cleaned = raw_origin.strip()
    if not cleaned:
      return None
    norm_origin = secret_store.normalize_origin(cleaned)
    if callable(resolve_configured_key_origin):
      configured_origin = str(
          resolve_configured_key_origin(norm_k) or ""
      ).strip()
      if configured_origin and norm_origin != configured_origin:
        raise ValueError(
            f"Origin {norm_origin!r} does not match the configured connector"
            f" origin {configured_origin!r} for key {norm_k!r}."
        )
    return norm_origin

  try:
    match action:
      case "set":
        entries_to_save: list[tuple[str, str, str | None]] = []
        top_origin = clean_args.get("allowed_origin")
        if isinstance(raw_entries, Sequence) and not isinstance(
            raw_entries, (str, bytes)
        ):
          for entry in raw_entries:
            if not isinstance(entry, Mapping):
              raise ValueError("Each entry in `entries` must be an object.")
            k = str(entry.get("key") or "")
            v = entry.get("value")
            if not isinstance(v, str) or not v:
              raise ValueError(f"Secret value for {k!r} must be non-empty.")
            norm_k = secret_store.normalize_secret_key(k)
            entry_origin = _validate_write_origin(
                norm_k,
                entry.get("allowed_origin")
                if "allowed_origin" in entry
                else top_origin,
            )
            entries_to_save.append((norm_k, v, entry_origin))
        elif clean_args.get("key"):
          k = str(clean_args.get("key") or "")
          v = clean_args.get("value")
          if not isinstance(v, str) or not v:
            raise ValueError(f"Secret value for {k!r} must be non-empty.")
          norm_k = secret_store.normalize_secret_key(k)
          entry_origin = _validate_write_origin(norm_k, top_origin)
          entries_to_save.append((norm_k, v, entry_origin))
        if not entries_to_save:
          raise ValueError("No secret entries provided for action='set'.")
        if len(entries_to_save) > _MAX_KEYS_PER_REQUEST:
          raise ValueError(
              "Too many secret entries in one save (max"
              f" {_MAX_KEYS_PER_REQUEST})."
          )
        for norm_k, val, norm_origin in entries_to_save:
          meta = active_store.set_secret(
              norm_k, val, allowed_origin=norm_origin
          )
          saved_keys.append(str(meta["key"]))
      case "delete":
        raw_k = str(clean_args.get("key") or "").strip()
        if not raw_k:
          raise ValueError("Missing required `key` for action='delete'.")
        norm_k = secret_store.normalize_secret_key(raw_k)
        if active_store.delete_secret(norm_k):
          deleted_keys.append(norm_k)
      case "clear_all":
        cleared = active_store.clear_all(extra_keys=extra_known)
        deleted_keys.extend(cleared.get("deleted_keys") or [])
        cleared_oauth_files = _clear_local_oauth_token_files(active_store)
        if cleared_oauth_files and "onshape.oauth_tokens" not in deleted_keys:
          deleted_keys.append("onshape.oauth_tokens")
      case "status":
        pass
      case _:
        raise ValueError(f"Unsupported vault write action {action!r}.")
  except (
      ValueError,
      secret_store.SecretStoreError,
      RuntimeError,
      OSError,
  ) as err:
    return {
        "ok": False,
        "status": "error",
        "action": action,
        "error": secret_store.redact_secrets(str(err), raw_secrets_to_redact),
    }

  backend_info = active_store.backend_info()
  backend = str(backend_info.get("backend") or "")
  requested_status, stored_status = _build_redacted_status_snapshot(
      active_store,
      descriptors,
      extra_known_keys=extra_known,
      resolve_key_origin=resolve_key_origin,
  )
  structured = {
      "ok": True,
      "status": "ok",
      "action": action,
      "connector": str(clean_args.get("connector") or "").strip(),
      "backend": backend,
      "backend_label": _backend_display_label(backend),
      "saved_keys": saved_keys,
      "deleted_keys": deleted_keys,
      "deleted_count": len(deleted_keys),
      "cleared_oauth_files": cleared_oauth_files,
      "requested_keys": requested_status,
      "stored_keys": stored_status,
  }
  return {
      **structured,
      "_mcp_structured_content": structured,
  }
