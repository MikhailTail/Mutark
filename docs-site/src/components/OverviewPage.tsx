import { useState } from 'react'
import type { Lang, TocItem } from '../types'
import { CodeBlock } from './CodeBlock'
import { ArchDiagram } from './ArchDiagrams'
import {
  IconArrowRight,
  IconChat,
  IconCpu,
  IconDesktop,
  IconExternal,
  IconLayers,
  IconPhone,
  IconPlug,
  IconShield,
  IconSpotlight,
  IconSwarm,
  IconTerminal,
} from './Icons'
import { GITHUB_REPO } from '../data/nav'

type SurfaceId = 'desktop' | 'cli' | 'mobile' | 'im'
type DesktopSubTab = 'workspace' | 'subagents' | 'swarm' | 'terminal'

interface OverviewPageProps {
  lang: Lang
  onNavigate: (pageId: string, sectionId?: string) => void
}

export function getOverviewToc(lang: Lang): TocItem[] {
  return lang === 'zh'
    ? [
        { id: 'choose-mutark', label: '选择您的 Mutark' },
        { id: 'capabilities', label: 'Agent 核心能力' },
        { id: 'architecture-overview', label: '系统全景架构' },
        { id: 'models', label: '多模型与统一 IR 协议' },
        { id: 'compare', label: '多端能力对比' },
        { id: 'explore', label: '按使用场景探索' },
      ]
    : [
        { id: 'choose-mutark', label: 'Choose your Mutark' },
        { id: 'capabilities', label: 'Core Agent Capabilities' },
        { id: 'architecture-overview', label: 'System Architecture' },
        { id: 'models', label: 'Models & Unified IR' },
        { id: 'compare', label: 'Surface Comparison' },
        { id: 'explore', label: 'Explore by Scenario' },
      ]
}

export function getOverviewMarkdown(lang: Lang): string {
  if (lang === 'en') {
    return `# Choose your Mutark

Run a self-built local AI Agent workbench across **Mutark Desktop**, **Mutark CLI (\`mutark\` / \`mtk\`)**, **Mobile Web Remote (in-browser, no app install)**, and **IM Platforms** (QQ, WeChat, WeCom, DingTalk, Feishu, Telegram, Slack, Meta Muse).

## Core Capabilities
- **Self-Built Agent Runtime**: Standalone Bun/compiled \`mutark-runtime.exe\` process with JSONL event logs, SQLite index, session fork, and per-turn Undo to Here snapshots.
- **Subagents & Pixel-Bee Swarm**: Inline subagent progress cards with Git worktree isolation, plus \`/swarm\` hexagonal Hive graph, board @mentions, playback, and GIF export.
- **Mobile Web Remote & IM**: No native mobile app required—scan a QR code in Safari/Chrome over LAN Wi-Fi or built-in \`cloudflared\` tunnel with desktop manual approval, resumable WebSockets, and zero API keys on phone.
- **Local Security & Fine-Grained Rules**: Persistent \`allow\`/\`ask\`/\`deny\` rules, sensitive path guards, PowerShell/Bash analyzer, and child-process env secret stripping (no OS-level sandbox isolation).

## Model Presets (Bring Your Own API Key)
Built-in presets for Claude, DeepSeek, Zhipu GLM, Kimi (Moonshot), Meta Muse (1M context), and OpenAI-compatible endpoints.
Note: You must provide your own API key from model providers; Mutark is a local client and does not provide LLM hosting.
`
  }
  return `# 选择您的 Mutark

在 **Mutark 桌面应用**、**Mutark CLI（\`mutark\` / \`mtk\`）**、**手机浏览器网页远程连接（无需安装 App）** 与 **IM 平台矩阵**（QQ / 微信 / 企业微信 / 钉钉 / 飞书 / Telegram / Slack / Meta Muse）中运行完全自研的本地 AI Agent 工作台。

## Agent 核心能力
- **完全自研 Agent Runtime**：独立 Bun / \`mutark-runtime.exe\` 进程，零重框架依赖，内置 JSONL + SQLite 持久化、会话分支与按轮次文件快照「撤销到此处」。
- **Subagents 与 Swarm 蜂巢协作**：对话流内嵌子代理进度卡与 Git \`worktree\` 隔离；输入 \`/swarm\` 开启像素蜜蜂蜂巢关系图、共享留言板、时间轴回放与 GIF 导出。
- **手机网页远程值守与 IM 接入**：无需安装手机 App，直接用手机浏览器扫码通过局域网同 Wi-Fi 或随包 \`cloudflared\` 外出连接访问，5 分钟一次性扫码配对 + 桌面人工批准，零 API Key 落地。
- **细粒度权限与本地安全防线**：持久化 \`allow\`/\`ask\`/\`deny\` 规则引擎、敏感路径硬保护、PowerShell/Bash 深度解析与子进程密钥环境变量清洗（明确不做 OS 级沙箱隔离）。

## 模型预设（需自备 API Key）
内置 Claude 官方、DeepSeek、智谱 GLM、Kimi (Moonshot)、Meta Muse（1M 上下文）及 OpenAI 兼容端点，支持对话中无中断热切换。
注：需自备对应模型服务商的 API Key，Mutark 仅作为本地客户端与运行工具，软件本身不提供大模型服务。
`
}

const MODEL_PRESETS = [
  {
    id: 'claude',
    name: { zh: 'Claude 官方', en: 'Anthropic Claude' },
    protocol: 'Anthropic Messages',
    context: '200K / 1M',
    search: { zh: '原生 WebSearch / WebFetch', en: 'Native WebSearch / WebFetch' },
    model: 'claude-sonnet-4-6',
    note: {
      zh: 'Mutark 内部统一采用 Anthropic Messages IR，零协议损耗，完整支持 Extended Thinking、工具流式增量与原生联网搜索。',
      en: 'Zero-loss passthrough on Mutark’s native Anthropic Messages IR with Extended Thinking, streaming tool calls, and native web search.',
    },
    snippet: `mutark providers\nmutark --model claude-sonnet-4-6 -p "检查当前项目的安全权限规则"`,
  },
  {
    id: 'deepseek',
    name: { zh: 'DeepSeek', en: 'DeepSeek' },
    protocol: 'OpenAI Chat / Anthropic',
    context: '128K',
    search: { zh: '自动适配 / 自定义检索', en: 'Auto / Custom Search' },
    model: 'deepseek-reasoner',
    note: {
      zh: '内置官方端点预设，支持思考链推理输出与高性价比代码生成，可在长对话中与 Claude 随时热切换。',
      en: 'Built-in endpoint preset supporting reasoning traces and cost-effective coding; hot-switchable mid-conversation.',
    },
    snippet: `mtk --model deepseek-reasoner -p "对比 src/runtime/permissions 下的规则匹配逻辑"`,
  },
  {
    id: 'glm',
    name: { zh: '智谱 GLM', en: 'Zhipu GLM' },
    protocol: 'OpenAI Chat / Anthropic',
    context: '128K – 200K',
    search: { zh: '原生联网检索', en: 'Native Web Search' },
    model: 'glm-4.7',
    note: {
      zh: '开箱支持智谱 Coding 端点与中文工程场景，上下文窗口自动探测并支持一键连通性测试。',
      en: 'Out-of-the-box Coding endpoint preset with strong Chinese engineering comprehension and one-click connection test.',
    },
    snippet: `mtk --model glm-4.7 "为当前目录生成模块级 README 说明"`,
  },
  {
    id: 'kimi',
    name: { zh: 'Kimi (Moonshot)', en: 'Kimi (Moonshot)' },
    protocol: 'OpenAI Chat / Anthropic',
    context: '256K',
    search: { zh: '原生联网检索', en: 'Native Web Search' },
    model: 'kimi-k2.5',
    note: {
      zh: '适合长代码库阅读与多文件跨模块重构，支持桌面端卡片配置后自动同步给 CLI 使用。',
      en: 'Ideal for long-context repository reading and cross-module refactors; synced automatically from Desktop to CLI.',
    },
    snippet: `git diff | mtk --model kimi-k2.5 -p "审查本次变更并标注高风险边界"`,
  },
  {
    id: 'muse',
    name: { zh: 'Meta Muse (1M)', en: 'Meta Muse (1M)' },
    protocol: 'OpenAI Compatible',
    context: '1M Tokens',
    search: { zh: '配合 Remote MCP 联动', en: 'Paired with Remote MCP' },
    model: 'muse-1m',
    note: {
      zh: '支持 1M 超大上下文窗口预设，并可与 IM 接入中的 Meta Muse Remote Streamable HTTP MCP 通道双向协同。',
      en: '1M-token context preset that pairs seamlessly with Mutark’s Meta Muse Remote Streamable HTTP MCP channel.',
    },
    snippet: `mutark doctor --probe   # 探测已配置供应商与 1M 模型连通性`,
  },
  {
    id: 'custom',
    name: { zh: 'OpenAI 兼容 / 本地', en: 'OpenAI-Compat / Local' },
    protocol: 'OpenAI / Anthropic',
    context: 'Auto Detect',
    search: { zh: '支持代理与内置工具', en: 'Proxy & Built-in Tools' },
    model: 'qwen3-coder / custom',
    note: {
      zh: '支持任意自建网关、Ollama、vLLM、llama.cpp 或企业内网代理端点，自动适配 Windows 系统代理与自定义代理。',
      en: 'Connect Ollama, vLLM, llama.cpp, or custom gateways with automatic Windows system proxy adaptation.',
    },
    snippet: `MUTARK_PORT=39999 bun run src/runtime/server/index.ts`,
  },
]

export function OverviewPage({ lang, onNavigate }: OverviewPageProps) {
  const [surface, setSurface] = useState<SurfaceId>('desktop')
  const [desktopTab, setDesktopTab] = useState<DesktopSubTab>('workspace')
  const [spotlight, setSpotlight] = useState<string>('sidebar')
  const [selectedModel, setSelectedModel] = useState<string>('claude')

  const zh = lang === 'zh'
  const activePreset = MODEL_PRESETS.find((p) => p.id === selectedModel) || MODEL_PRESETS[0]

  const surfaces: Array<{
    id: SurfaceId
    title: string
    sub: string
    icon: React.ReactNode
  }> = [
    {
      id: 'desktop',
      title: zh ? 'Mutark 桌面应用' : 'Mutark Desktop',
      sub: zh ? 'Electron + Bun 本地工作台' : 'Electron + Bun local workbench',
      icon: <IconDesktop size={18} />,
    },
    {
      id: 'cli',
      title: zh ? 'Mutark CLI' : 'Mutark CLI',
      sub: zh ? 'mutark / mtk 终端与管道' : 'mutark / mtk REPL & pipelines',
      icon: <IconTerminal size={18} />,
    },
    {
      id: 'mobile',
      title: zh ? '手机网页远程连接' : 'Mobile Web Remote',
      sub: zh ? '浏览器扫码直连（无需装 App）' : 'Browser QR access (no app needed)',
      icon: <IconPhone size={18} />,
    },
    {
      id: 'im',
      title: zh ? 'IM 平台矩阵' : 'IM Platforms',
      sub: zh ? 'QQ / 飞书 / 企微 / Muse MCP' : 'QQ / Feishu / WeCom / Muse MCP',
      icon: <IconChat size={18} />,
    },
  ]

  const desktopSpotlights = [
    {
      id: 'sidebar',
      title: zh ? '项目侧边栏与轮次回退' : 'Project Sidebar & Undo to Here',
      desc: zh
        ? '管理多个本地工作区、切换并行会话，并支持悬停气泡一键撤销到历史文件快照。'
        : 'Switch repositories, manage parallel sessions, and roll back workspace files per turn via Undo to Here.',
      linkText: zh ? '桌面端工作台' : 'Desktop guide',
      to: 'features',
      icon: <IconLayers size={15} />,
    },
    {
      id: 'stream',
      title: zh ? '富对话流与 / @ 智能补全' : 'Rich Stream, / Slash & @ Mentions',
      desc: zh
        ? '输入 / 触发技能与 Swarm 模式，输入 @ 引用工作区文件与角色，支持对话中热切换模型。'
        : 'Trigger skills or /swarm via slash commands, cite workspace files via @, and hot-switch models mid-chat.',
      linkText: zh ? '命令与 @ 引用' : 'Commands guide',
      to: 'commands',
      icon: <IconCpu size={15} />,
    },
    {
      id: 'swarm-pane',
      title: zh ? 'Subagents 与 Swarm 蜂巢面板' : 'Subagents & Pixel-Bee Swarm',
      desc: zh
        ? '对话内嵌实时子代理卡片与独立抽屉，或在 Swarm 面板查看六边形蜂巢关系图与回放。'
        : 'Track inline subagent drawers in chat or open the hexagonal Swarm Hive graph with timeline playback.',
      linkText: zh ? 'Swarm 协作指南' : 'Swarm guide',
      to: 'swarm',
      icon: <IconSwarm size={15} />,
    },
    {
      id: 'right-pane',
      title: zh ? '预览、内置浏览器与 PTY 终端' : 'Preview, Built-in Browser & PTY',
      desc: zh
        ? '右侧面板集成文件、CSP 隔离预览、多标签内置浏览器、宿主机 PTY 终端与请求追踪，底部亦可随时停靠终端。'
        : 'Right dock combines Files, CSP-isolated Preview, multi-tab Built-in Browser, node-pty Terminal, and Request Trace.',
      linkText: zh ? '内置浏览器与工作台' : 'Browser & Workbench',
      to: 'features',
      icon: <IconTerminal size={15} />,
    },
  ]

  return (
    <div>
      {/* ── Hero: Choose your Mutark ── */}
      <h1 id="choose-mutark" className="docs-h1">
        {zh ? '选择您的 Mutark' : 'Choose your Mutark'}
      </h1>
      <p className="docs-lead">
        {zh ? (
          <>
            在 <strong>Mutark 桌面应用</strong>、
            <a href="#choose-mutark" onClick={(e) => { e.preventDefault(); setSurface('cli') }}>Mutark CLI（mutark / mtk）</a>、
            <a href="#choose-mutark" onClick={(e) => { e.preventDefault(); setSurface('mobile') }}>手机网页远程连接（浏览器访问，无需安装 App）</a> 与{' '}
            <a href="#choose-mutark" onClick={(e) => { e.preventDefault(); setSurface('im') }}>IM 平台机器人</a>
            中运行完全自研的本地 AI Agent 工作台。准备好开始构建了吗？直接前往
            <a href="#getting-started" onClick={(e) => { e.preventDefault(); onNavigate('getting-started') }}>快速入门</a>或
            <a href="#models" onClick={(e) => { e.preventDefault(); onNavigate('models') }}>配置模型供应商</a>，或在下方交互预览各个工作形态。
          </>
        ) : (
          <>
            Run a self-built local AI Agent workbench across <strong>Mutark Desktop</strong>,{' '}
            <a href="#choose-mutark" onClick={(e) => { e.preventDefault(); setSurface('cli') }}>Mutark CLI (mutark / mtk)</a>,{' '}
            <a href="#choose-mutark" onClick={(e) => { e.preventDefault(); setSurface('mobile') }}>Mobile Web Remote (browser-based, no app install)</a>, and{' '}
            <a href="#choose-mutark" onClick={(e) => { e.preventDefault(); setSurface('im') }}>IM Platforms</a>. Ready to build? Jump straight to{' '}
            <a href="#getting-started" onClick={(e) => { e.preventDefault(); onNavigate('getting-started') }}>Quickstart</a> or{' '}
            <a href="#models" onClick={(e) => { e.preventDefault(); onNavigate('models') }}>Model Setup</a>, or explore each surface below.
          </>
        )}
      </p>

      {/* 4-Surface Switcher */}
      <div className="surface-grid" role="tablist" aria-label={zh ? '选择 Mutark 形态' : 'Select Mutark surface'}>
        {surfaces.map((s) => (
          <button
            key={s.id}
            type="button"
            role="tab"
            aria-selected={surface === s.id}
            className={`surface-card${surface === s.id ? ' active' : ''}`}
            onClick={() => setSurface(s.id)}
          >
            <span className="surface-ico">{s.icon}</span>
            <span>
              <span className="surface-title" style={{ display: 'block' }}>{s.title}</span>
              <span className="surface-sub" style={{ display: 'block' }}>{s.sub}</span>
            </span>
          </button>
        ))}
      </div>

      {/* Desktop Sub-tabs */}
      {surface === 'desktop' && (
        <div className="preview-subtabs" role="tablist">
          {(
            [
              ['workspace', zh ? '主工作区概览' : 'Workspace'],
              ['subagents', zh ? 'Subagents 并行进度' : 'Subagents'],
              ['swarm', zh ? 'Swarm 蜂巢看板' : 'Swarm Hive'],
              ['terminal', zh ? '内嵌 PTY 终端' : 'PTY Terminal'],
            ] as const
          ).map(([id, label]) => (
            <button
              key={id}
              type="button"
              role="tab"
              aria-selected={desktopTab === id}
              className={`preview-subtab${desktopTab === id ? ' active' : ''}`}
              onClick={() => {
                setDesktopTab(id)
                if (id === 'swarm' || id === 'subagents') setSpotlight('swarm-pane')
                else if (id === 'terminal') setSpotlight('right-pane')
              }}
            >
              {label}
            </button>
          ))}
        </div>
      )}

      {/* Interactive Stage Frame */}
      <div className="stage-frame">
        <div className="stage-titlebar">
          <div className="stage-dots">
            <span className="stage-dot r" />
            <span className="stage-dot y" />
            <span className="stage-dot g" />
            <span style={{ marginLeft: 8, color: '#cbd1de', fontWeight: 500 }}>
              {surface === 'desktop' && 'Mutark Desktop — ./my-project'}
              {surface === 'cli' && 'Terminal — mutark / mtk'}
              {surface === 'mobile' && (zh ? '手机浏览器网页连接（无需安装 App）+ Cloudflare Tunnel 配对' : 'Mobile Browser Web UI (No App Install) + Cloudflare Tunnel')}
              {surface === 'im' && (zh ? 'Mutark IM 守护网关 — 多平台实时通道' : 'Mutark IM Gateway — Multi-Channel Daemon')}
            </span>
          </div>
          <span className="mock-pill-green">● {zh ? 'Runtime 在线' : 'Runtime Live'}</span>
        </div>

        <div className="stage-body">
          {/* Surface 1: Desktop */}
          {surface === 'desktop' && desktopTab === 'workspace' && (
            <div className="mock-desktop-grid">
              <div className={`mock-pane mock-sidebar${spotlight === 'sidebar' ? ' hl' : ''}`}>
                <div className="mock-pane-head">
                  <div className="mock-label">{zh ? '项目' : 'Projects'}</div>
                  {spotlight === 'sidebar' && <span className="mock-hl-badge">{zh ? '侧边栏' : 'Sidebar'}</span>}
                </div>
                <div className="mock-sidebar-nav">
                  <div className="mock-item">
                    <span className="mock-item-text">🕒 {zh ? '定时任务' : 'Scheduled'}</span>
                    <span className="mock-pill-blue">2</span>
                  </div>
                  <div className="mock-item">
                    <span className="mock-item-text">📱 {zh ? '手机连接' : 'Mobile Connect'}</span>
                    <span className="mock-nav-dot online" />
                  </div>
                  <div className="mock-item">
                    <span className="mock-item-text">💬 {zh ? 'IM 接入' : 'IM Integration'}</span>
                    <span className="mock-nav-dot online" />
                  </div>
                </div>
                <div className="mock-sidebar-divider" />
                <div className="mock-item active">
                  <span className="mock-item-text">📁 Mutark</span>
                  <span className="mock-pill-blue">3</span>
                </div>
                <div className="mock-item">
                  <span className="mock-item-text">• {zh ? '安全权限规则重构' : 'Security rules refactor'}</span>
                </div>
                <div className="mock-item">
                  <span className="mock-item-text">• {zh ? '移动端 ws-ticket 修复' : 'Mobile ws-ticket fix'}</span>
                </div>
                <div className="mock-item">
                  <span className="mock-item-text">• {zh ? 'Swarm 蜂巢图升级' : 'Swarm Hive graph'}</span>
                </div>
                <div className="mock-sidebar-foot">
                  <span>⚙ {zh ? '设置' : 'Settings'}</span>
                  <span className="mock-sidebar-ver">v0.1.0</span>
                </div>
              </div>

              <div className={`mock-pane${spotlight === 'stream' ? ' hl' : ''}`}>
                {spotlight === 'stream' && (
                  <div className="mock-pane-head" style={{ justifyContent: 'flex-end' }}>
                    <span className="mock-hl-badge">{zh ? '对话流与输入' : 'Stream'}</span>
                  </div>
                )}
                <div className="mock-chat-msg mock-chat-user">
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8 }}>
                    <span>{zh ? '/swarm 重构权限规则引擎并补齐 430 项单测' : '/swarm Refactor permission engine and verify 430 tests'}</span>
                    <span className="mock-chip" title="Undo to Here">↩</span>
                  </div>
                </div>
                <div className={`mock-box${spotlight === 'swarm-pane' ? ' hl' : ''}`}>
                  {spotlight === 'swarm-pane' && <span className="mock-hl-badge">Subagents</span>}
                  <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 12, marginBottom: 6 }}>
                    <strong style={{ color: '#f1f5f9' }}>⚡ {zh ? '并行子代理 · 2/2 完成' : 'Parallel Subagents · 2/2 Done'}</strong>
                    <span className="mock-pill-green">{zh ? '已验证' : 'Verified'}</span>
                  </div>
                  <div style={{ fontSize: 11.5, color: '#9aa2b2', lineHeight: 1.5 }}>
                    • <code style={{ color: '#93c5fd' }}>@rules-core</code> — sensitivePaths.ts · shellAnalyzer.ts · childEnv.ts<br />
                    • <code style={{ color: '#a5b4fc' }}>@qa-runner</code> — <code>bun test</code> 430 pass / 0 fail
                  </div>
                </div>
                <div className="mock-composer">
                  <span>{zh ? '输入 / 调用技能或 /swarm，输入 @ 引用文件...' : 'Type / for skills or /swarm, @ to mention files...'}</span>
                  <div className="mock-composer-row">
                    <div style={{ display: 'flex', gap: 5 }}>
                      <span className="mock-chip">@src/runtime/permissions</span>
                      <span className="mock-chip">/plan</span>
                    </div>
                    <div style={{ display: 'flex', gap: 5 }}>
                      <span className="mock-chip">Claude Sonnet · 热切换</span>
                      <span className="mock-pill-blue">⏎</span>
                    </div>
                  </div>
                </div>
              </div>

              <div className={`mock-pane${spotlight === 'right-pane' ? ' hl' : ''}`}>
                <div className="mock-pane-head">
                  <div className="mock-label">{zh ? '右侧工作区' : 'Right Dock'}</div>
                  {spotlight === 'right-pane' && <span className="mock-hl-badge">{zh ? '浏览器 / 终端' : 'Browser / Term'}</span>}
                </div>
                <div className="mock-dock-tabs">
                  <span className="active">{zh ? '文件' : 'Files'}</span>
                  <span>{zh ? '预览' : 'Prev'}</span>
                  <span>{zh ? '浏览器' : 'Web'}</span>
                  <span>{zh ? '终端' : 'Term'}</span>
                  <span>{zh ? '请求' : 'Req'}</span>
                </div>
                <div className="mock-box" style={{ fontSize: 11.5, fontFamily: 'var(--font-mono)' }}>
                  <div style={{ color: '#4ade80' }}>+ sensitivePaths.ts</div>
                  <div style={{ color: '#4ade80' }}>+ shellAnalyzer.ts</div>
                  <div style={{ color: '#93c5fd' }}>M BrowserPreview.tsx</div>
                </div>
                <div className="mock-box" style={{ fontSize: 11, background: '#121620', display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6 }}>
                  <span className="mock-item-text" style={{ color: '#cbd5e1' }}>🌐 {zh ? '内置浏览器 · 独立分区' : 'Built-in Webview'}</span>
                  <span className="mock-pill-green">CSP</span>
                </div>
                <div className="mock-box" style={{ fontSize: 11, fontFamily: 'var(--font-mono)', background: '#0c0f15', marginBottom: 0 }}>
                  <div style={{ color: '#60a5fa' }}>PS .\my-project&gt; bun test</div>
                  <div style={{ color: '#4ade80' }}>430 pass · 0 fail</div>
                  <div style={{ color: '#8b93a5' }}>PTY · PowerShell 7</div>
                </div>
              </div>
            </div>
          )}

          {surface === 'desktop' && desktopTab === 'subagents' && (
            <div style={{ padding: 20 }}>
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))', gap: 12 }}>
                <div className="mock-box hl">
                  <span className="mock-hl-badge">worktree-a</span>
                  <div style={{ fontWeight: 600, fontSize: 13, marginBottom: 4 }}>@backend-permissions</div>
                  <div style={{ fontSize: 12, color: '#9ba2b0', marginBottom: 8 }}>
                    {zh ? '在独立 Git worktree 中实现敏感路径保护与规则持久化' : 'Implements sensitive path guards & rule store in isolated Git worktree'}
                  </div>
                  <span className="mock-pill-green">✓ 4 files · 0 conflicts</span>
                </div>
                <div className="mock-box">
                  <div style={{ fontWeight: 600, fontSize: 13, marginBottom: 4 }}>@ui-settings</div>
                  <div style={{ fontSize: 12, color: '#9ba2b0', marginBottom: 8 }}>
                    {zh ? '构建「安全与权限」设置选项卡与拇指区审批规则记忆按钮' : 'Builds Security & Permissions settings tab and remember-rule approval controls'}
                  </div>
                  <span className="mock-pill-blue">● {zh ? '执行中 · 3/4 任务' : 'Running · 3/4 tasks'}</span>
                </div>
                <div className="mock-box">
                  <div style={{ fontWeight: 600, fontSize: 13, marginBottom: 4 }}>@verifier</div>
                  <div style={{ fontSize: 12, color: '#9ba2b0', marginBottom: 8 }}>
                    {zh ? '等待主流程合并后自动运行 tsc --noEmit 与全量测试套件' : 'Awaits merge to run tsc --noEmit and full unit/integration test suite'}
                  </div>
                  <span className="mock-pill-amber">⏳ {zh ? 'TeamPlan 待闸门' : 'TeamPlan Gate'}</span>
                </div>
              </div>
              <div className="mock-box" style={{ marginTop: 12, display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 8 }}>
                <span style={{ fontSize: 12.5 }}>
                  📋 <strong>{zh ? '共享待办板联动' : 'Synced Todo Board'}</strong> — {zh ? '7/8 已完成 · 点击任意子代理卡片打开实时事件抽屉' : '7/8 done · Click any subagent card to open live event drawer'}
                </span>
                <span className="mock-pill-green">{zh ? '已批准 TeamPlan' : 'TeamPlan Approved'}</span>
              </div>
            </div>
          )}

          {surface === 'desktop' && desktopTab === 'swarm' && (
            <div style={{ padding: 18 }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 10, fontSize: 12 }}>
                <div style={{ display: 'flex', gap: 10, color: '#cbd1de' }}>
                  <span><strong>Overview</strong></span>
                  <span>Board <span className="mock-pill-blue">12</span></span>
                  <span>Members <span className="mock-pill-green">4</span></span>
                  <span style={{ color: '#93c5fd', borderBottom: '2px solid #60a5fa', paddingBottom: 2 }}>Graph · Hive</span>
                </div>
                <span className="mock-chip">▶ 1× · GIF Export</span>
              </div>
              <svg viewBox="0 0 640 215" style={{ width: '100%', height: 'auto', display: 'block', background: '#0c0e13', borderRadius: 10, border: '1px solid rgba(255,255,255,0.07)' }}>
                {/* Hexagons */}
                <polygon points="180,22 252,22 288,82 252,142 180,142 144,82" fill="#151923" stroke="#2c3447" strokeWidth="1.4" />
                <polygon points="388,22 460,22 496,82 460,142 388,142 352,82" fill="#151923" stroke="#2c3447" strokeWidth="1.4" />
                <polygon points="284,78 356,78 392,138 356,198 284,198 248,138" fill="#191e2b" stroke="#5b6cf0" strokeWidth="1.6" />
                <text x="216" y="45" textAnchor="middle" fill="#94a3b8" fontSize="11" fontWeight="600">Working · 2</text>
                <text x="424" y="45" textAnchor="middle" fill="#94a3b8" fontSize="11" fontWeight="600">Waiting · 1</text>
                <text x="320" y="176" textAnchor="middle" fill="#e2e8f0" fontSize="11.5" fontWeight="600">Coordinator</text>
                <text x="320" y="190" textAnchor="middle" fill="#818cf8" fontSize="10">3 of 4 done</text>
                {/* Animated message arc */}
                <path d="M 225 84 Q 320 56 412 84" fill="none" stroke="#60a5fa" strokeWidth="1.8" strokeDasharray="5 4" />
                <circle cx="320" cy="70" r="3.5" fill="#93c5fd" />
                {/* Pixel bee markers */}
                <circle cx="195" cy="88" r="11" fill="#7c3aed" opacity="0.28" />
                <text x="195" y="93" textAnchor="middle" fontSize="14">🐝</text>
                <text x="195" y="112" textAnchor="middle" fill="#cbd5e1" fontSize="10">@worker-api</text>
                <circle cx="242" cy="88" r="11" fill="#2563eb" opacity="0.28" />
                <text x="242" y="93" textAnchor="middle" fontSize="14">🐝</text>
                <text x="242" y="112" textAnchor="middle" fill="#cbd5e1" fontSize="10">@worker-ui</text>
                <circle cx="424" cy="88" r="11" fill="#16a34a" opacity="0.25" />
                <text x="424" y="93" textAnchor="middle" fontSize="14">🐝</text>
                <text x="424" y="112" textAnchor="middle" fill="#cbd5e1" fontSize="10">@verifier</text>
                <circle cx="320" cy="134" r="15" fill="#f59e0b" opacity="0.26" />
                <text x="320" y="140" textAnchor="middle" fontSize="18">👑</text>
              </svg>
              <div className="mock-box" style={{ marginTop: 10, marginBottom: 0, fontSize: 12 }}>
                <strong style={{ color: '#93c5fd' }}>@worker-api</strong> → <span style={{ color: '#a5b4fc' }}>@verifier</span>{' '}
                {zh ? '已完成 /api/permissions/rules 桌面端鉴权校验，请运行全量安全测试并回报 @coordinator。' : 'Completed /api/permissions/rules desktop-only guard. Please run full security tests and report to @coordinator.'}
              </div>
            </div>
          )}

          {surface === 'desktop' && desktopTab === 'terminal' && (
            <div className="mock-term">
              <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 10, borderBottom: '1px solid rgba(255,255,255,0.08)', paddingBottom: 8 }}>
                <div style={{ display: 'flex', gap: 10, fontSize: 11.5 }}>
                  <span style={{ color: '#fff' }}>● PowerShell 7</span>
                  <span className="dim">Git Bash</span>
                  <span className="dim">+ {zh ? '新建标签' : 'New Tab'}</span>
                </div>
                <span className="dim">{zh ? '底部停靠 ⇄ 右侧停靠' : 'Bottom ⇄ Right Dock'}</span>
              </div>
              <div><span className="prompt">PS .\my-project&gt;</span> mutark doctor --probe</div>
              <div className="ok">  ✓ Runtime       http://127.0.0.1:39999 (v0.1.0, uptime 42m)</div>
              <div className="ok">  ✓ Shell / PTY   PowerShell 7.5 + node-pty prebuilds ready</div>
              <div className="ok">  ✓ CLI PATH      ~/.mutark/bin (mutark, mtk)</div>
              <div className="ok">  ✓ Provider      Claude Sonnet 4.6 (200K) · latency 410ms</div>
              <div className="ok">  ✓ Security      14 allow rules · sensitive path guard active</div>
              <div style={{ marginTop: 10 }}><span className="prompt">PS .\my-project&gt;</span> git diff | mtk -p &quot;{zh ? '检查这段 diff 是否存在权限绕过风险' : 'Audit this diff for permission bypass risks'}&quot;</div>
              <div className="accent">  → {zh ? '流式输出中：未发现绕过，已通过 shellAnalyzer 复合命令检查。' : 'Streaming: No bypass found; compound commands validated by shellAnalyzer.'}</div>
            </div>
          )}

          {/* Surface 2: CLI */}
          {surface === 'cli' && (
            <div className="mock-term">
              <div className="dim"># {zh ? '与桌面端共享模型配置、历史会话、Skills、Plugins 与 MCP' : 'Shares providers, sessions, skills, plugins & MCP with Desktop'}</div>
              <div style={{ marginTop: 8 }}><span className="prompt">$</span> mutark -c</div>
              <div className="accent">  Resumed session #a8f3c2 (&quot;{zh ? '安全权限规则重构' : 'Security rules refactor'}&quot;, ./my-project)</div>
              <div style={{ marginTop: 10 }}><span className="prompt">$</span> mtk -p --output-format json &quot;{zh ? '列出 src/runtime 核心模块' : 'List core modules in src/runtime'}&quot;</div>
              <div className="ok">  {`{"sessionId":"a8f3c2","model":"claude-sonnet-4-6","modules":21,"status":"ok"}`}</div>
              <div style={{ marginTop: 10 }}><span className="prompt">$</span> mutark sessions list</div>
              <div>  a8f3c2  2m ago   {zh ? '安全权限规则重构' : 'Security rules refactor'}         ./my-project</div>
              <div>  f19d04  1h ago   {zh ? 'Swarm 蜂巢图与回放导出' : 'Swarm Hive graph & GIF export'}   ./my-project</div>
              <div style={{ marginTop: 10 }}><span className="prompt">$</span> mutark mcp list</div>
              <div className="ok">  ✓ cad-zh          stdio     11 eager · 92 lazy tools</div>
              <div className="ok">  ✓ cloudflare      http      connected</div>
            </div>
          )}

          {/* Surface 3: Mobile */}
          {surface === 'mobile' && (
            <div style={{ padding: 20, display: 'grid', gridTemplateColumns: 'minmax(0, 1.1fr) minmax(0, 1fr)', gap: 16 }}>
              <div className="mock-box" style={{ background: '#161a24', padding: 14 }}>
                <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 10, fontSize: 12 }}>
                  <strong>🌐 {zh ? '手机浏览器网页视图（无需安装 App，支持无痕模式）' : 'Mobile Browser Web View (No App Install, Private Browsing Ready)'}</strong>
                  <span className="mock-pill-green">{zh ? '外出连接 · 在线' : 'Tunnel · Live'}</span>
                </div>
                <div className="mock-chat-msg" style={{ fontSize: 12 }}>
                  <div style={{ color: '#93c5fd', fontWeight: 600, marginBottom: 4 }}>Bash · {zh ? '待你审批' : 'Approval Required'}</div>
                  <code style={{ fontSize: 11.5, color: '#e2e8f0' }}>bun run dist:win</code>
                </div>
                <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', marginTop: 8 }}>
                  <span className="mock-pill-green" style={{ padding: '4px 10px', fontSize: 11.5 }}>✓ {zh ? '仅本次允许' : 'Allow once'}</span>
                  <span className="mock-pill-blue" style={{ padding: '4px 10px', fontSize: 11.5 }}>✓ {zh ? '记住此规则' : 'Remember rule'}</span>
                  <span className="mock-pill-amber" style={{ padding: '4px 10px', fontSize: 11.5 }}>✕ {zh ? '拒绝' : 'Deny'}</span>
                </div>
                <div style={{ marginTop: 10, fontSize: 11.5, color: '#94a3b8' }}>
                  • {zh ? '30 秒单次 ws-ticket 认证 + 断线自动补帧' : 'Single-use 30s ws-ticket + resumable WS replay'}<br />
                  • {zh ? '自适应浅色 / 深色 / 跟随手机（平板）主题' : 'Light / Dark / Follow Phone (Tablet) theme sync'}
                </div>
              </div>
              <div className="mock-box" style={{ background: '#161a24', padding: 14 }}>
                <div style={{ fontWeight: 600, fontSize: 12.5, marginBottom: 8 }}>
                  🖥️ {zh ? '桌面端受控配对与在线设备' : 'Desktop Pairing & Connected Devices'}
                </div>
                <div className="mock-item active" style={{ fontSize: 11.5 }}>
                  <span>iPhone 16 Pro · iOS 19</span>
                  <span className="mock-pill-green">192.168.1.42</span>
                </div>
                <div className="mock-item" style={{ fontSize: 11.5 }}>
                  <span>iPad Air · Safari</span>
                  <span className="mock-pill-blue">Cloudflare Tunnel</span>
                </div>
                <div style={{ marginTop: 10, fontSize: 11.5, color: '#94a3b8', lineHeight: 1.55 }}>
                  • {zh ? '5 分钟一次性扫码 + 桌面人工批准' : '5-min one-time QR + desktop manual approval'}<br />
                  • {zh ? '随包内置 cloudflared（Quick / Named Tunnel）' : 'Bundled cloudflared (Quick / Named Tunnel)'}<br />
                  • {zh ? '零 API Key 落地手机端，可随时单设备断流' : 'Zero API keys on phone; revoke any device anytime'}
                </div>
              </div>
            </div>
          )}

          {/* Surface 4: IM */}
          {surface === 'im' && (
            <div style={{ padding: 20 }}>
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(150px, 1fr))', gap: 10, marginBottom: 14 }}>
                {[
                  ['QQ 机器人', 'WebSocket / 扫码配对'],
                  ['微信 / 企业微信', 'AI Bot 长连接'],
                  ['飞书 / 钉钉', 'Stream 实时流'],
                  ['Telegram / Slack', 'Bot API / Socket'],
                  ['Meta Muse', 'Remote Streamable MCP'],
                ].map(([name, proto]) => (
                  <div key={name} className="mock-box" style={{ marginBottom: 0 }}>
                    <div style={{ fontWeight: 600, fontSize: 12.5 }}>{name}</div>
                    <div style={{ fontSize: 11, color: '#94a3b8', marginTop: 3 }}>{proto}</div>
                    <span className="mock-pill-green" style={{ marginTop: 6, display: 'inline-block' }}>● Ready</span>
                  </div>
                ))}
              </div>
              <div className="mock-box" style={{ marginBottom: 0, fontSize: 12 }}>
                <strong style={{ color: '#93c5fd' }}>{zh ? '统一安全配对门控' : 'Unified Pairing Gate'}</strong> —{' '}
                {zh
                  ? '独立子进程守护各 IM 通道，支持 6 位配对码 / 扫码绑定、流式编辑回复、图片附件边界校验与远程工具审批。'
                  : 'Isolated child daemon per IM channel with 6-digit pairing codes, streaming edits, safe image boundaries, and remote tool approval.'}
              </div>
            </div>
          )}
        </div>
      </div>

      <p className="stage-caption">
        {surface === 'desktop' &&
          (zh
            ? '主工作区：左侧为定时任务/手机连接/IM 接入与项目会话栏，中间为支持 / @ 补全与轮次撤销的对话流，右侧集成文件、安全预览、多标签内置浏览器、宿主机 PTY 终端与请求追踪。'
            : 'Main workbench: Scheduled/Mobile/IM nav and project sidebar on left, rich chat stream with / & @ completion and Undo to Here in center, and Files / Preview / Built-in Browser / PTY Terminal / Requests docked on right.')}
        {surface === 'cli' &&
          (zh
            ? '命令行工具：mutark 与短别名 mtk 直接读取桌面端加密凭据与会话，支持交互 REPL、-p 管道模式与 doctor 环境自检。'
            : 'Command line: mutark and short alias mtk reuse Desktop encrypted providers & sessions for interactive REPL, -p pipes, and doctor diagnostics.')}
        {surface === 'mobile' &&
          (zh
            ? '手机网页远程连接：未提供也不需要安装手机 App，直接用手机或平板浏览器扫码打开同一套自适应网页即可值守，且零 API Key 落地。'
            : 'Mobile Web Remote: no native mobile app needed—just scan the QR code in any phone or tablet browser to open the responsive web UI with zero API keys stored on the device.')}
        {surface === 'im' &&
          (zh
            ? 'IM 平台接入：无需暴露公网 webhook 即可通过长连接接收指令，并原生支持 Meta Muse Remote Streamable HTTP MCP。'
            : 'IM integration: long-lived connections require no public webhook setup, plus native Meta Muse Remote Streamable HTTP MCP support.')}
      </p>

      {/* Spotlight Cards (only on desktop workspace overview, exact Antigravity pattern) */}
      {surface === 'desktop' && (
        <>
          <div className="spotlight-header">
            <IconSpotlight size={15} />
            <strong>{zh ? '查看 UI 区域' : 'Inspect UI regions'}</strong>
            <span>{zh ? '点击下方卡片高亮预览对应功能模块' : 'Select a region to highlight it in the preview'}</span>
          </div>
          <div className="spotlight-grid">
            {desktopSpotlights.map((card) => (
              <div
                key={card.id}
                role="button"
                tabIndex={0}
                className={`spotlight-card${spotlight === card.id ? ' active' : ''}`}
                onClick={() => {
                  setDesktopTab('workspace')
                  setSpotlight(card.id)
                }}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault()
                    setDesktopTab('workspace')
                    setSpotlight(card.id)
                  }
                }}
              >
                <span className="spotlight-ico">{card.icon}</span>
                <div>
                  <div className="spotlight-title">{card.title}</div>
                  <div className="spotlight-desc">{card.desc}</div>
                  <a
                    href={`#${card.to}`}
                    className="spotlight-link"
                    onClick={(e) => {
                      e.preventDefault()
                      e.stopPropagation()
                      onNavigate(card.to)
                    }}
                  >
                    {card.linkText} <IconExternal size={12} />
                  </a>
                </div>
              </div>
            ))}
          </div>
        </>
      )}

      {/* Primary / Secondary Pill CTAs */}
      <div className="cta-row">
        <a
          href="#getting-started"
          className="cta-primary"
          onClick={(e) => {
            e.preventDefault()
            onNavigate(
              surface === 'cli'
                ? 'cli-terminal'
                : surface === 'mobile'
                  ? 'mobile'
                  : surface === 'im'
                    ? 'im'
                    : 'getting-started',
            )
          }}
        >
          {surface === 'desktop' && (zh ? 'Mutark 快速入门' : 'Mutark Quickstart')}
          {surface === 'cli' && (zh ? 'CLI 与终端指南' : 'CLI & Terminal Guide')}
          {surface === 'mobile' && (zh ? '配置手机远程连接' : 'Configure Mobile Connect')}
          {surface === 'im' && (zh ? '接入 IM 机器人' : 'Connect IM Platforms')}
          <IconArrowRight size={14} />
        </a>
        <a
          href="#features"
          className="cta-secondary"
          onClick={(e) => {
            e.preventDefault()
            onNavigate('features')
          }}
        >
          {zh ? '桌面端功能指南' : 'Desktop Features Guide'}
        </a>
      </div>

      {/* ── Section 2: Agent Core Capabilities ── */}
      <section className="docs-section">
        <h2 id="capabilities" className="docs-h2">
          {zh ? 'Agent 核心能力' : 'Core Agent Capabilities'}
        </h2>
        <p className="docs-sublead">
          {zh
            ? '桌面端、CLI、手机网页端与 IM 全部共享同一套完全自研的本地 Agent Runtime、加密凭据库与细粒度权限防线：'
            : 'Desktop, CLI, Mobile Web, and IM all share one self-built local Agent Runtime, encrypted credential store, and fine-grained permission engine:'}
        </p>

        <div className="cap-grid">
          <div className="cap-card">
            <div>
              <div className="cap-card-head">
                <div className="cap-card-title-wrap">
                  <span className="cap-card-ico"><IconCpu size={16} /></span>
                  <span className="cap-card-title">{zh ? '自研独立 Agent Runtime' : 'Self-Built Agent Runtime'}</span>
                </div>
                <span className="cap-badge">{zh ? '零重框架' : 'Zero-Bloat'}</span>
              </div>
              <p className="cap-desc">
                {zh
                  ? '独立实现状态机 Loop、上下文探测压缩、JSONL 真相源 + SQLite 索引、会话分支与按轮次文件快照回退（Undo to Here），打包为单文件 mutark-runtime.exe。'
                  : 'Independent state-machine loop, context auto-compaction, JSONL + SQLite persistence, session fork, and per-turn Undo to Here snapshots compiled into mutark-runtime.exe.'}
              </p>
            </div>
            <button type="button" className="cap-btn" onClick={() => onNavigate('architecture')}>
              {zh ? '架构与目录' : 'Architecture'} <IconArrowRight size={13} />
            </button>
          </div>

          <div className="cap-card">
            <div>
              <div className="cap-card-head">
                <div className="cap-card-title-wrap">
                  <span className="cap-card-ico"><IconSwarm size={16} /></span>
                  <span className="cap-card-title">{zh ? 'Subagents 与 Swarm 蜂巢协作' : 'Subagents & Swarm Hive'}</span>
                </div>
                <span className="cap-badge">{zh ? '并行协作' : 'Multi-Agent'}</span>
              </div>
              <p className="cap-desc">
                {zh
                  ? '常规并行委派用内嵌 Subagents 卡片 + Git worktree 隔离；跨角色协作通过 /swarm 显式开启像素蜜蜂蜂巢关系图、留言板 @ 唤醒、回放与 GIF 导出。'
                  : 'Delegate parallel work via inline Subagents + Git worktree isolation, or launch /swarm for pixel-bee Hive graphs, board @mentions, timeline playback, and GIF export.'}
              </p>
            </div>
            <button type="button" className="cap-btn" onClick={() => onNavigate('swarm')}>
              {zh ? 'Swarm 与子代理指南' : 'Swarm & Subagents'} <IconArrowRight size={13} />
            </button>
          </div>

          <div className="cap-card">
            <div>
              <div className="cap-card-head">
                <div className="cap-card-title-wrap">
                  <span className="cap-card-ico"><IconPhone size={16} /></span>
                  <span className="cap-card-title">{zh ? '手机网页远程值守与 IM 接入' : 'Mobile Web Remote & IM'}</span>
                </div>
                <span className="cap-badge">{zh ? '免装 App' : 'In-Browser'}</span>
              </div>
              <p className="cap-desc">
                {zh
                  ? '无需安装手机 App，直接通过浏览器扫码走局域网或随包 cloudflared 外出连接（支持无痕模式 ws-ticket）；同时接入 QQ、微信、企微、钉钉、飞书、Telegram、Slack 与 Meta Muse。'
                  : 'No native phone app required—open in any mobile browser via QR over LAN or bundled cloudflared (with private-browsing ws-ticket), plus QQ, WeChat, WeCom, DingTalk, Feishu, Telegram, Slack, and Meta Muse.'}
              </p>
            </div>
            <button type="button" className="cap-btn" onClick={() => onNavigate('mobile')}>
              {zh ? '远程与 IM 文档' : 'Mobile & IM docs'} <IconArrowRight size={13} />
            </button>
          </div>

          <div className="cap-card">
            <div>
              <div className="cap-card-head">
                <div className="cap-card-title-wrap">
                  <span className="cap-card-ico"><IconShield size={16} /></span>
                  <span className="cap-card-title">{zh ? '细粒度权限与本地安全防线' : 'Fine-Grained Local Security'}</span>
                </div>
                <span className="cap-badge">{zh ? '边界可控' : 'Guardrails'}</span>
              </div>
              <p className="cap-desc">
                {zh
                  ? '持久化 allow / ask / deny 规则引擎、敏感路径硬保护（~/.mutark/secret.key、~/.ssh 等）、PowerShell 风险解析与子进程密钥清洗。明确不做 OS 级沙箱隔离。'
                  : 'Persistent allow/ask/deny rules, sensitive path guards (~/.mutark/secret.key, ~/.ssh), PowerShell risk analyzer, and child env key stripping. No OS-level sandbox isolation.'}
              </p>
            </div>
            <button type="button" className="cap-btn" onClick={() => onNavigate('security')}>
              {zh ? '安全与权限规则' : 'Security & rules'} <IconArrowRight size={13} />
            </button>
          </div>
        </div>

        {/* Full-width Ecosystem Card */}
        <div className="cap-wide">
          <span className="cap-wide-ico"><IconPlug size={19} /></span>
          <div style={{ flex: 1 }}>
            <div style={{ fontSize: 16, fontWeight: 600, color: 'var(--ink)', marginBottom: 4 }}>
              {zh ? 'MCP Apps、Skills、Plugins 与全栈本地工具链' : 'MCP Apps, Skills, Plugins & Full Local Toolchain'}
            </div>
            <p className="cap-desc" style={{ marginBottom: 12 }}>
              {zh
                ? '清晰区分 / 斜杠命令与 @ 上下文引用，支持对话内嵌 MCP Apps 交互式界面、内置插件（cad-zh、wps-office）、Browser Use、Computer Use、定时任务、持久记忆与本地语音输入。'
                : 'Clean separation between / slash commands and @ context mentions, inline interactive MCP Apps, bundled plugins (cad-zh, wps-office), Browser Use, Computer Use, Scheduled Tasks, Memory, and local Voice Input.'}
            </p>
            <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
              <button type="button" className="cta-primary" style={{ height: 34, padding: '0 15px', fontSize: 13 }} onClick={() => onNavigate('mcp-plugins')}>
                {zh ? '探索 MCP 与插件生态' : 'Explore MCP & Plugins'} <IconArrowRight size={13} />
              </button>
              <a href={GITHUB_REPO} target="_blank" rel="noreferrer" className="cta-secondary" style={{ height: 34, padding: '0 14px', fontSize: 13 }}>
                GitHub <IconExternal size={12} />
              </a>
            </div>
          </div>
        </div>
      </section>

      {/* ── Section 2.5: System Architecture Overview ── */}
      <section className="docs-section">
        <h2 id="architecture-overview" className="docs-h2">
          {zh ? '系统全景架构' : 'System Architecture'}
        </h2>
        <p className="docs-sublead">
          {zh
            ? '桌面应用、CLI、手机浏览器网页与 IM 通道共享同一套独立本地 Agent Runtime 与加密存储，各远程入口按受限网关与独立子进程严格隔离：'
            : 'Desktop, CLI, mobile browsers, and IM bridges converge onto one standalone local Agent Runtime with isolated restricted gateways and child workers:'}
        </p>
        <figure className="docs-diagram-card">
          <div className="docs-diagram-head">
            <span>{zh ? 'Mutark 四层全景架构（Desktop · CLI · 手机网页 · IM）' : 'Mutark Four-Layer Architecture (Desktop · CLI · Mobile Web · IM)'}</span>
            <span className="docs-diagram-badge">Architecture</span>
          </div>
          <div className="docs-diagram-scroll">
            <ArchDiagram id="system-overview" lang={lang} />
          </div>
          <figcaption className="docs-diagram-caption">
            {zh ? (
              <>
                查看各子系统详细图表：
                <a href="#agent-loop" onClick={(e) => { e.preventDefault(); onNavigate('architecture', 'agent-loop') }}>Agent Loop 完整流程</a> ·{' '}
                <a href="#architecture" onClick={(e) => { e.preventDefault(); onNavigate('architecture') }}>目录与模块划分</a> ·{' '}
                <a href="#cli-terminal" onClick={(e) => { e.preventDefault(); onNavigate('cli-terminal') }}>PTY 终端与 CLI</a> ·{' '}
                <a href="#mobile" onClick={(e) => { e.preventDefault(); onNavigate('mobile') }}>手机网页双通道</a> ·{' '}
                <a href="#im" onClick={(e) => { e.preventDefault(); onNavigate('im') }}>IM 与 Meta Muse MCP</a>
              </>
            ) : (
              <>
                Deep-dive subsystem diagrams:{' '}
                <a href="#agent-loop" onClick={(e) => { e.preventDefault(); onNavigate('architecture', 'agent-loop') }}>Agent Loop Flowchart</a> ·{' '}
                <a href="#architecture" onClick={(e) => { e.preventDefault(); onNavigate('architecture') }}>Architecture & Layout</a> ·{' '}
                <a href="#cli-terminal" onClick={(e) => { e.preventDefault(); onNavigate('cli-terminal') }}>PTY Terminal & CLI</a> ·{' '}
                <a href="#mobile" onClick={(e) => { e.preventDefault(); onNavigate('mobile') }}>Mobile Web Remote</a> ·{' '}
                <a href="#im" onClick={(e) => { e.preventDefault(); onNavigate('im') }}>IM & Meta Muse MCP</a>
              </>
            )}
          </figcaption>
        </figure>
      </section>

      {/* ── Section 3: Interactive Model Preset Picker ── */}
      <section className="docs-section">
        <h2 id="models" className="docs-h2">
          {zh ? '多模型支持与统一 IR 协议' : 'Multi-Model Presets & Unified IR'}
        </h2>
        <p className="docs-sublead">
          {zh
            ? 'Mutark 内部以 Anthropic Messages 作为统一中间表示，原生兼容 Anthropic 与 OpenAI 协议，并支持在对话进行中随时无中断热切换模型。点击下方预设查看详情：'
            : 'Mutark uses Anthropic Messages as its unified internal IR, natively supporting both Anthropic and OpenAI protocols with live mid-chat model hot-switching:'}
        </p>

        <div className="model-picker">
          <div className="model-pills" role="tablist" aria-label={zh ? '选择模型预设' : 'Select model preset'}>
            {MODEL_PRESETS.map((p) => (
              <button
                key={p.id}
                type="button"
                role="tab"
                aria-selected={selectedModel === p.id}
                className={`model-pill${selectedModel === p.id ? ' active' : ''}`}
                onClick={() => setSelectedModel(p.id)}
              >
                {zh ? p.name.zh : p.name.en}
              </button>
            ))}
          </div>

          <div className="model-detail-grid">
            <div className="model-stat">
              <div className="model-stat-k">{zh ? '接入协议' : 'Protocol'}</div>
              <div className="model-stat-v">{activePreset.protocol}</div>
            </div>
            <div className="model-stat">
              <div className="model-stat-k">{zh ? '上下文窗口' : 'Context Window'}</div>
              <div className="model-stat-v">{activePreset.context}</div>
            </div>
            <div className="model-stat">
              <div className="model-stat-k">{zh ? '联网搜索能力' : 'Web Search'}</div>
              <div className="model-stat-v" style={{ fontFamily: 'var(--font-sans)' }}>
                {zh ? activePreset.search.zh : activePreset.search.en}
              </div>
            </div>
          </div>

          <p style={{ margin: '0 0 10px', fontSize: 14, color: 'var(--ink-2)' }}>
            {zh ? activePreset.note.zh : activePreset.note.en}
          </p>

          <CodeBlock code={activePreset.snippet} lang="bash" uiLang={lang} />

          <p className="model-byok-note">
            {zh
              ? '注：需自备对应模型服务商的 API Key，Mutark 仅作为本地客户端与运行工具，软件本身不提供大模型服务。所有密钥通过 OS safeStorage 与本地 AES-256-GCM 加密保存。'
              : 'Note: Bring your own API key from model providers. Mutark is a local client and runtime only and does not host LLM services. Keys stay encrypted locally via OS safeStorage + AES-256-GCM.'}
          </p>
        </div>
      </section>

      {/* ── Section 4: Surface Comparison Matrix ── */}
      <section className="docs-section">
        <h2 id="compare" className="docs-h2">
          {zh ? '多端能力对比' : 'Surface Comparison'}
        </h2>
        <p className="docs-sublead">
          {zh
            ? '不同入口面向不同工作节奏，所有历史会话与项目配置由本地 Runtime 实时互通：'
            : 'Choose the right surface for your workflow—all share the same local Runtime, sessions, and encrypted providers:'}
        </p>

        <div className="docs-table-wrap">
          <table className="docs-table cols-5">
            <thead>
              <tr>
                <th>{zh ? '能力维度' : 'Capability'}</th>
                <th>Desktop</th>
                <th>CLI (<code>mutark</code>/<code>mtk</code>)</th>
                <th>{zh ? '手机网页 (Browser)' : 'Mobile Web (Browser)'}</th>
                <th>IM Bots / Muse</th>
              </tr>
            </thead>
            <tbody>
              <tr>
                <td><strong>{zh ? '最佳场景' : 'Best For'}</strong></td>
                <td>{zh ? '主工程开发、可视化协作与全功能设置' : 'Primary dev workbench & visual review'}</td>
                <td>{zh ? '终端工作流、Git 管道、脚本批处理' : 'Terminal workflows, pipes & scripting'}</td>
                <td>{zh ? '外出远程值守、审批工具、随时看进展' : 'Remote monitoring & thumb approvals'}</td>
                <td>{zh ? '聊天工具里随手派活与异步跟进' : 'Quick tasks from team/personal chat'}</td>
              </tr>
              <tr>
                <td><strong>Subagents / Swarm</strong></td>
                <td>{zh ? '完整卡片 + 蜂巢图 + GIF 导出' : 'Full drawers + Hive graph + GIF'}</td>
                <td>{zh ? '流式事件输出与状态跟踪' : 'Streaming event & status output'}</td>
                <td>{zh ? '实时查看进展与审批' : 'Live progress & approvals'}</td>
                <td>{zh ? '任务派发与结果回传' : 'Task dispatch & summaries'}</td>
              </tr>
              <tr>
                <td><strong>{zh ? '权限规则管理' : 'Permission Rules'}</strong></td>
                <td>{zh ? '完整增删改（仅桌面端可写）' : 'Full CRUD (Desktop-only write)'}</td>
                <td>{zh ? '遵循规则 + 终端审批' : 'Enforced + terminal prompt'}</td>
                <td>{zh ? '拇指区单次审批（不可改底层规则）' : 'One-tap approval (read-only rules)'}</td>
                <td>{zh ? '对话交互审批' : 'In-chat approval prompts'}</td>
              </tr>
              <tr>
                <td><strong>{zh ? 'API Key 存储' : 'API Key Storage'}</strong></td>
                <td>{zh ? '本机 safeStorage + AES-256-GCM' : 'Local safeStorage + AES-256-GCM'}</td>
                <td>{zh ? '共享本机加密存储' : 'Shared local encrypted store'}</td>
                <td>{zh ? '零密钥落地（仅脱敏模型列表）' : 'Zero keys on device'}</td>
                <td>{zh ? '零密钥落地（本地守护进程执行）' : 'Zero keys exposed'}</td>
              </tr>
              <tr>
                <td><strong>{zh ? '终端与预览' : 'Terminal & Preview'}</strong></td>
                <td>{zh ? '内置 PTY 终端 + 多格式文件预览' : 'Built-in PTY + multi-format preview'}</td>
                <td>{zh ? '原生宿主机终端' : 'Native host shell'}</td>
                <td>{zh ? '工作区只读预览与下载' : 'Read-only preview & download'}</td>
                <td>{zh ? '文本与安全图片回传' : 'Text & safe image replies'}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      {/* ── Section 5: Explore by Scenario ── */}
      <section className="docs-section">
        <h2 id="explore" className="docs-h2">
          {zh ? '按使用场景探索' : 'Explore by Scenario'}
        </h2>
        <p className="docs-sublead">
          {zh
            ? '从日常单仓库开发到多代理重构与外出远程值守，选择你的目标场景直接上手：'
            : 'Pick your workflow to jump directly into the matching guide:'}
        </p>

        <div className="scenario-grid">
          {[
            {
              title: zh ? '多模块并行开发与 Swarm 蜂巢协作' : 'Parallel Multi-Module Dev & Swarm Hive',
              desc: zh
                ? '区分轻量并行 Subagents 与 /swarm 协作模式，用 Git worktree 隔离写冲突并可视化回放协作轨迹。'
                : 'Know when to use lightweight Subagents vs /swarm, isolate writes in Git worktrees, and replay Hive graphs.',
              to: 'swarm',
              link: zh ? '阅读 Swarm 指南' : 'Swarm guide',
            },
            {
              title: zh ? '离开电脑后的手机浏览器远程值守' : 'Remote Supervision via Mobile Browser',
              desc: zh
                ? '无需安装手机 App，开启局域网或内置 Cloudflare 外出连接后，用手机浏览器扫码配对即可远程审批命令与预览文件。'
                : 'No mobile app needed—enable LAN or bundled Cloudflare Tunnel, scan QR in Safari/Chrome, and supervise tasks safely.',
              to: 'mobile',
              link: zh ? '阅读手机连接指南' : 'Mobile guide',
            },
            {
              title: zh ? '在 QQ / 飞书 / 企业微信 / Meta Muse 中派活' : 'Run Tasks from IM & Meta Muse MCP',
              desc: zh
                ? '通过独立守护子进程接入 8 种主流 IM 与 Meta Muse Remote MCP，配合 6 位配对码安全管控访问。'
                : 'Connect 8 messaging platforms and Meta Muse Remote MCP with 6-digit pairing and streaming replies.',
              to: 'im',
              link: zh ? '阅读 IM 接入指南' : 'IM guide',
            },
            {
              title: zh ? '终端管道审查与 CLI 自动化' : 'Shell Pipe Reviews & CLI Automation',
              desc: zh
                ? '把 git diff 直接喂给 mtk -p 输出 JSON 审查报告，或用 mutark -c 在终端无缝续接桌面端对话。'
                : 'Pipe git diff into mtk -p --output-format json or resume Desktop sessions in terminal via mutark -c.',
              to: 'cli-terminal',
              link: zh ? '阅读 CLI 指南' : 'CLI guide',
            },
            {
              title: zh ? '细粒度权限规则与敏感路径保护' : 'Fine-Grained Rules & Sensitive Path Guard',
              desc: zh
                ? '配置安全命令免审前缀、保护 ~/.ssh 与密钥文件、清洗子进程 AI 密钥，并了解安全边界。'
                : 'Configure allow/ask/deny prefixes, protect ~/.ssh & secret.key, strip child secrets, and review security scope.',
              to: 'security',
              link: zh ? '阅读安全与权限' : 'Security guide',
            },
            {
              title: zh ? '一键环境诊断与连通性排错' : 'Diagnostics Center & Doctor Probes',
              desc: zh
                ? '使用设置页诊断中心或 mutark doctor --probe 快速定位代理、模型超时、Shell PATH 或隧道问题。'
                : 'Use Diagnostics or mutark doctor --probe to inspect proxies, model health, Shell PATH, and tunnels.',
              to: 'troubleshooting',
              link: zh ? '阅读诊断与排错' : 'Diagnostics guide',
            },
          ].map((item) => (
            <button
              key={item.to}
              type="button"
              className="scenario-card"
              onClick={() => onNavigate(item.to)}
            >
              <span className="scenario-title">{item.title}</span>
              <span className="scenario-desc">{item.desc}</span>
              <span className="scenario-foot">
                {item.link} <IconArrowRight size={13} />
              </span>
            </button>
          ))}
        </div>
      </section>
    </div>
  )
}
