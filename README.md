# Mutark

[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](./LICENSE)
[![Stack](https://img.shields.io/badge/stack-Electron%2042%20%2B%20Bun%20%2B%20React%20%2B%20TS-brightgreen)]()
[![Platform](https://img.shields.io/badge/platform-Windows%20x64-0078D6)]()

🌐 **English** · [简体中文](./README.zh-CN.md) · [日本語](./README.ja.md) · [한국어](./README.ko.md)

A self-built desktop AI Agent workbench (**Desktop + CLI + Mobile + IM**) designed for software engineering and automation workflows, centered on **visual multi-agent / Swarm collaboration, mobile remote supervision, and a full-stack local toolchain**.

> ⚠️ **Under active development.** APIs, storage schemas, and UI are still evolving. Feedback and bug reports via Issues are welcome.

---

## Key Features

### 1. Fully Self-Built Agent Runtime
- **Zero Heavy Framework Lock-In**: The agent loop state machine, tool orchestration, streaming output, context-window probing, and automatic compaction are built from scratch. It runs in an isolated runtime process (executed directly from TypeScript via Bun in dev mode, or compiled into a standalone `mutark-runtime.exe` in packaged builds).
- **Versioned Conversations & Safe Rollback**: Supports session branching (Fork), automatic per-turn file checkpoints with one-click hover **Undo to Here**, and instant switching between streaming chat and searchable Trajectory views.
- **Native Web Search & System Proxy Support**: Prefers each provider's native WebSearch / WebFetch endpoints and automatically adapts to Windows system proxies and custom proxies.

### 2. Subagents & Swarm Hive Multi-Agent Collaboration
- **Subagents (Parallel Workers)**: Live inline subagent progress cards, a dedicated inspection drawer, and synchronized todo tracking; supports Git `worktree` isolation, shared task boards, and `TeamPlan` approval gates.
- **Swarm Mode**: Explicitly launched via `/swarm`, featuring pixel-bee member roles (Coordinator / Worker / Verifier / Monitor / Narrator), a shared `@`-mention message board, and an animated **Hive / Mentions graph** with timeline replay, playback speed controls, and GIF export.

### 3. Multi-Model Hot-Switching & Encrypted Credentials
- **Unified IR Architecture**: Uses Anthropic Messages as the internal intermediate representation while natively supporting both Anthropic and OpenAI-compatible protocols.
- **Ready-to-Use Provider Presets**: Built-in multi-card configuration for **Anthropic Claude, DeepSeek, Zhipu GLM, Kimi (Moonshot), Meta Muse (1M context), OpenAI-compatible endpoints, and custom providers**, with seamless mid-conversation hot-switching for models and reasoning effort.  
  <sub>Note: You must provide your own API key from the corresponding model provider. Mutark is a local client and runtime tool only and does not provide LLM services itself.</sub>
- **Local Encrypted Persistence**: Uses OS-level Electron `safeStorage` in the desktop host and AES-256-GCM encryption on disk in the runtime (`~/.mutark/secret.key`, `0600` permissions), backed by JSONL event logs + SQLite indexing.

### 4. MCP, Skills, Plugins & Desktop Automation
- **Clean `/` & `@` Separation**: Separates `/` slash commands from `@` context mentions (workspace files, skills, and collaborators).
- **MCP & Plugin Ecosystem**: Full MCP client runtime with inline **MCP Apps interactive UI**, a built-in plugin catalog plus bundled plugins (`cad-zh`, `wps-office`), and configurable storage paths for Skills, Plugins, and `mcp.json`.
- **Extended Capabilities**: Built-in **Computer Use** (with safety gates), **Browser Use**, persistent **Memory**, **Scheduled Tasks**, local **Voice Input**, and **Prompt Optimization**.

### 5. Mobile Connect (Same Wi-Fi + Cloudflare Remote Access)
- **Dual-Channel Mobile Supervision**: Supports direct **Same Wi-Fi LAN access** and **Cloudflare Remote Access** (with bundled `cloudflared`, supporting zero-config Quick Tunnels and fixed-domain Named Tunnels).
- **Controlled Pairing & Live Presence**: Both channels enforce **5-minute one-time QR pairing + desktop approval**, instant per-device revocation, and real-time display of connected devices (name, IP, OS). **Zero API keys ever touch the phone.**
- **Native-Grade Mobile UX**:
  - Adaptive phone single-stack navigation (with back-gesture support) and tablet split-pane shell, Light / Dark / Follow-Device theme sync, and a floating "Jump to Latest" button;
  - Resumable WebSocket streams with incremental frame replay, 30-second single-use atomic `ws-ticket` authentication (compatible with iOS Safari / mobile Private Browsing), thumb-zone Approval Dock, and read-only workspace file preview/download.

### 6. IM Platform Integration
- Built-in supervised IM adapters supporting **QQ, WeChat, WeCom, DingTalk, Feishu/Lark, Telegram, Slack**, and **Meta Muse (Remote Streamable HTTP MCP with Bearer & OAuth 2.1 PKCE)**.
- Supports QR pairing / 6-digit pairing-code approval, streaming replies, workdir-bounded image attachments, and remote tool approval interactions.

### 7. Built-In PTY Terminal & `mutark` / `mtk` CLI
- **Embedded Host Terminal**: Powered by `node-pty` + `xterm.js` with one-click Bottom / Right dock switching, multi-tab management, and PowerShell 7 / Windows PowerShell / CMD / Git Bash configuration.
- **CLI (`mutark` / short alias `mtk`)**: Shares providers, sessions, skills, plugins, and MCP configs with the desktop app; supports interactive REPL, piped non-interactive `-p` mode (`text` / `json` / `stream-json`), `-c` / `-r` session continuation, and one-click user `PATH` installation (both in Settings and in the Windows NSIS installer).

### 8. Local Security, Fine-Grained Permissions & Diagnostics
- **Fine-Grained Permission Governance**: Persistent `allow` / `ask` / `deny` rule engine (`~/.mutark/permission-rules.json`, desktop-only), automatic approval for provably read-only Bash commands, per-command prefix remembering (e.g. `Bash(bun test:*)`), hard sensitive-path protection (`~/.mutark/secret.key`, `~/.ssh`, `.git/hooks`, etc.), deep PowerShell / Bash risk analysis, and subprocess AI/search API key env stripping.
- **Diagnostics & Doctor**: Built-in Diagnostics tab and `mutark doctor` CLI covering environment, runtime health, model connectivity, proxy, shell/PATH checks, and sanitized diagnostic report export.

---

## Tech Stack & Architecture

**Electron 42 + Bun + React 19 + TypeScript + Zustand + Vite**

- **Electron Main Process (`electron/`)**: Window/tray lifecycle, `safeStorage` secrets, `node-pty` terminal manager, `cloudflared` tunnel state machine & local proxy bridge, and CLI `PATH` shims.
- **Standalone Agent Runtime (`src/runtime/`)**: Serves the local HTTP/WS gateway, restricted LAN/remote mobile gateways, IM supervisor, and encrypted persistence via `Bun.serve`.
- **React UI (`desktop/src/`)**: A single build artifact powering both the Electron desktop UI and the mobile/tablet H5 supervision UI.

### Directory Structure

Click any directory to inspect its detailed module breakdown:

| Directory | Description |
|---|---|
| [`src/runtime/`](./src/runtime/) | Standalone Agent Runtime (agent loop, tools, permissions, MCP, Swarm, IM, gateways & persistence) |
| [`src/cli/`](./src/cli/) | Mutark CLI source (interactive REPL, `-p` print mode, session bridge & management subcommands) |
| [`desktop/src/`](./desktop/src/) | React frontend (shared build for desktop app and mobile/tablet H5 shell) |
| [`electron/`](./electron/) | Electron main process & preload (windows, secrets, PTY terminal, Cloudflare tunnels & CLI shims) |
| [`builtin-plugins/`](./builtin-plugins/) | Bundled plugins (`cad-zh`, `wps-office`) |
| [`bin/`](./bin/) | CLI entry wrappers (`mutark` / `mtk`) |
| [`tests/`](./tests/) | Unit & integration test suite (mock models, zero API token cost) |

---

## Installation & Running

### Prerequisites
- **Bun** (recommended for running the runtime, tests, and builds)
- **Node.js ≥ 20**
- **Windows x64** (primary target and installer build platform)

### Development & Testing

```bash
# 1. Install root and frontend dependencies
bun install
cd desktop && bun install && cd ..

# 2. Typecheck (root + frontend)
bun run typecheck

# 3. Run full test suite
bun test

# 4. Build and launch desktop app (dev mode: runtime executes TS directly)
bun run start
```

> After editing frontend code, run `bun run build:desktop` and restart the app. After editing Electron main-process code, run `bun run build:electron`.

### Building the Windows Installer

```bash
bun run dist:win
```

This prepares bundled `cloudflared`, generates icons, builds Electron/frontend assets, compiles standalone `mutark-runtime.exe`, and produces the NSIS installer at `release/Mutark Setup 0.1.0.exe`.

---

## CLI Quickstart

Install to user `PATH` via **Settings → Terminal & CLI** (or check the `PATH` option in the Windows installer), then use `mutark` or its short alias `mtk` in any terminal:

```bash
# Start an interactive session in the current directory (shared with desktop)
mutark
mtk "Analyze the module dependencies in this repository"

# Resume the latest session in cwd / pick from history
mutark -c
mutark -r

# Non-interactive one-shot execution & piped code review
mutark -p "Summarize the latest git commit"
git diff | mtk -p "Review this diff and highlight potential risks"
mutark -p --output-format json "List core entry files"

# Management subcommands
mutark sessions list          # List shared sessions
mutark providers              # List synced providers & models
mutark mcp list               # List configured MCP servers
mutark doctor --probe         # Run environment & connectivity diagnostics
```

---

## Configuring Model Providers

On first launch, open **Settings → Models & Providers**:

1. Click **"+ Add Model"**, pick a preset (Claude / DeepSeek / Zhipu GLM / Kimi / Meta Muse / OpenAI-compatible) or enter a custom Base URL, API Key, and model;  
   <sub>Note: You must provide your own API key. Mutark does not provide LLM services itself.</sub>
2. Click **"Test"** on the card to verify connectivity and set it as default;
3. Context windows are automatically probed with preset fallbacks.

> All API keys stay encrypted locally on your machine (Electron `safeStorage` + `~/.mutark/secret.key` AES-256-GCM). Mobile and IM endpoints only receive sanitized provider metadata and never receive raw keys.

---

## Running Standalone Runtime (Debug)

```bash
MUTARK_PORT=39999 bun run src/runtime/server/index.ts
# GET  /health
# POST /api/sessions   { cwd, provider: { providerId, apiFormat, apiKey, defaultModel } }
# WS   /ws/:sessionId?lastSeq=N
# When MUTARK_TOKEN is set, all endpoints except /health require
# Authorization: Bearer <token> (or mutark_token cookie / ?token= query param)
```

---

## Development Status

- [x] Self-built Agent Runtime, tool orchestration, permission approvals, context compaction & per-turn rollback (Undo to Here)
- [x] Multi-model hot-switching, native WebSearch / WebFetch, system proxy & local credential encryption
- [x] Live inline Subagents cards/drawer + animated pixel-bee Swarm Hive graph (replay · speed · GIF export)
- [x] MCP runtime, MCP Apps interactive UI, Skills / Plugins & bundled plugins
- [x] Mobile Connect (LAN Wi-Fi + Cloudflare Remote Access, pairing approval, resumable WS, Private Browsing `ws-ticket`, adaptive light/dark themes)
- [x] IM platform integration (QQ / WeChat / WeCom / DingTalk / Feishu / Telegram / Slack / Meta Muse)
- [x] Built-in PTY terminal (Bottom/Right dock) & `mutark` / `mtk` CLI
- [x] Fine-grained persistent permission rules (`allow` / `ask` / `deny`), sensitive path protection, deep PowerShell/Bash analyzer & subprocess env stripping
- [x] Diagnostics & Doctor, scheduled tasks, persistent memory, voice input, Computer Use & Browser Use
- [ ] **Planned**: Token cost analytics panel, macOS / Linux installers

## Known Notes

1. **Security Boundary (No OS-Level Sandbox Isolation)**: Mutark provides local application-layer defenses through sensitive-path hard protection (`~/.mutark/secret.key`, `~/.ssh`, `.git/hooks`, etc.), deep PowerShell/Bash risk analysis, subprocess env stripping, and fine-grained permission rules. It **does not and will not** bundle OS-level sandbox isolation (AppContainer / containers). If you need strict isolation for untrusted code, run it inside an external container or VM.
2. **TeamPlan Dispatch**: Supports plan submission → human approval → execution; fine-grained subtask dispatch is driven autonomously by the coordinator according to the approved plan.

## License

[MIT](./LICENSE) © 2026 MikhailTail
