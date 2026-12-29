# Mutark

自研的桌面端 AI Agent 工作台（**Desktop + CLI + Mobile + IM**），面向开发者与工程自动化场景，核心聚焦**多 Agent / Swarm 可视化协作、手机端远程值守与全栈本地工具链**。

> ⚠️ **活跃开发中。** API、数据格式与界面仍在持续迭代，欢迎通过 Issue 反馈问题与建议。

[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](./LICENSE)
[![Stack](https://img.shields.io/badge/stack-Electron%2042%20%2B%20Bun%20%2B%20React%20%2B%20TS-brightgreen)]()
[![Platform](https://img.shields.io/badge/platform-Windows%20x64-0078D6)]()

---

## 核心特性

### 1. 完全自研的 Agent Runtime
- **零重框架依赖**：Agent Loop 状态机、工具编排、流式输出、上下文窗口探测与自动压缩均独立实现；运行于隔离的 Runtime 进程（开发态由 Bun 直接运行 TypeScript，打包态编译为独立可执行文件 `mutark-runtime.exe`）。
- **版本化对话与安全回退**：支持会话分支（Fork）、按轮次自动记录文件快照并支持悬停一键 **撤销到此处（Undo to Here）**，以及流式对话 / 可搜索轨迹（Trajectory）双视图切换。
- **原生联网搜索与代理适配**：优先调用各模型供应商原生 WebSearch / WebFetch 能力，自动适配 Windows 系统代理与自定义代理。

### 2. Subagents 与 Swarm 蜂巢多智能体协作
- **Subagents（并行子代理）**：对话流内嵌实时子代理状态卡片、独立详情抽屉及待办清单联动；支持 Git `worktree` 隔离、共享任务板与 `TeamPlan` 审批闸门。
- **Swarm（蜂巢协作模式）**：支持通过 `/swarm` 显式启动，内置 Coordinator / Worker / Verifier / Monitor / Narrator 像素蜜蜂角色体系、共享留言板 `@` 唤醒、动态 **Hive / Mentions 蜂巢关系图**，支持时间轴回放、倍速控制与 GIF 导出。

### 3. 多模型热切换与凭据加密
- **统一 IR 架构**：内部以 Anthropic Messages 作为统一中间表示，原生兼容 Anthropic 与 OpenAI 协议。
- **开箱即用预设**：内置 **Claude 官方、DeepSeek、智谱 GLM、Kimi (Moonshot)、Meta Muse（1M 上下文）、OpenAI 兼容端点及自定义** 多卡片配置，支持在对话中无中断热切换模型与推理强度。
- **本地加密持久化**：Electron 主进程优先使用 OS 级 `safeStorage` 保护密钥，服务端以 AES-256-GCM 加密落盘（密钥文件 `~/.mutark/secret.key`，权限 `0600`），会话事件采用 JSONL 真相源 + SQLite 索引持久化。

### 4. MCP、Skills、Plugins 与桌面自动化
- **命令与引用分离**：清晰区分 `/` 斜杠命令与 `@` 上下文引用（工作区文件 / 技能 / 协作角色）。
- **MCP 与插件生态**：完整支持 MCP 运行时及对话内嵌 **MCP Apps 交互式 UI**；内置插件目录与随包插件（`cad-zh`、`wps-office`），支持自定义 Skills / Plugins / `mcp.json` 存储路径。
- **全场景增强能力**：内置 **Computer Use**（桌面操作与权限门控）、**Browser Use**（浏览器自动化）、**持久记忆（Memory）**、**定时任务（Scheduled Tasks）**、**本地语音输入（Voice Input）** 及 **提示词优化**。

### 5. 手机连接（同一 Wi-Fi + Cloudflare 外出连接）
- **双通道远程值守**：支持 **局域网同一 Wi-Fi 直连** 与 **Cloudflare 外出连接**（随包内置 `cloudflared`，支持 Quick Tunnel 零配置与 Named Tunnel 固定域名）。
- **受控配对与实时在线态**：双通道统一采用 **5 分钟一次性扫码配对 + 桌面人工批准**，支持单设备随时撤销断流，并在桌面端实时展示已连接设备的名称、IP 与操作系统；**零 API Key 落地手机端**。
- **移动端原生级体验**：
  - 手机单栈导航（支持返回手势）/ 平板分栏自适应壳层，支持浅色 / 深色 / 跟随手机（平板）主题同步及悬浮「回到最新」按钮；
  - 可续传 WebSocket 断线增量补帧 + 30 秒单次原子消费 `ws-ticket`（兼容 iOS Safari / 手机浏览器无痕模式）、拇指区审批 Dock、工作区只读文件预览与下载。

### 6. 8 平台 IM 机器人接入
- 内置独立子进程守护的 IM 适配器，支持 **QQ、微信、企业微信、钉钉、飞书、Telegram、Slack** 以及 **Meta Muse（Remote Streamable HTTP MCP，支持 Bearer 与 OAuth 2.1 PKCE）**。
- 支持扫码快捷配对 / 6 位配对码审批、流式回复、图片附件安全边界校验及远程工具权限审批交互。

### 7. 内嵌 PTY 终端与 `mutark` / `mtk` CLI
- **宿主机交互终端**：基于 `node-pty` + `xterm.js`，支持对话区底部与右侧栏一键切换停靠、多标签管理及 PowerShell 7 / Windows PowerShell / CMD / Git Bash 启动配置。
- **命令行工具（`mutark` / 短别名 `mtk`）**：与桌面端共享供应商、会话、Skills、Plugins 与 MCP 配置；支持交互式 REPL、`-p` 管道非交互模式（`text` / `json` / `stream-json`）、`-c` / `-r` 续接桌面端会话，并支持在设置页或 Windows 安装向导中一键加入系统 `PATH`。

### 8. 诊断与一键自检（Diagnostics & Doctor）
- 设置页内置诊断中心并对应 `mutark doctor` 命令，覆盖运行环境、Runtime 健康度、模型连通性、系统代理、Shell 与 PATH 检测及脱敏诊断报告导出。

---

## 技术栈与架构

**Electron 42 + Bun + React 19 + TypeScript + Zustand + Vite**

- **Electron 主进程（`electron/`）**：窗口/托盘生命周期、`safeStorage` 密钥托管、`node-pty` 终端守护、`cloudflared` 隧道状态机与本地代理桥接、CLI PATH Shim 管理。
- **独立 Agent Runtime（`src/runtime/`）**：通过 `Bun.serve` 提供本地 HTTP/WS 网关、受限局域网/公网手机网关、IM 守护进程与持久化存储。
- **React UI（`desktop/src/`）**：一套构建产物同时驱动 Electron 桌面端与手机/平板 H5 值守端。

### 目录结构

```text
bin/                        # CLI 入口包装（mutark / mtk）
builtin-plugins/            # 随包内置插件（cad-zh / wps-office）
electron/                   # Electron Host（main / preload / services）
└─ services/                # 终端 PTY / CLI Shim / Cloudflare 隧道与代理 / 外出连接状态机

src/
├─ cli/                     # Mutark CLI（REPL / -p 打印模式 / 会话桥接 / 子命令）
└─ runtime/                 # 独立 Agent Runtime 进程
   ├─ agents/               # 内置 Agent 定义与管理
   ├─ browser/              # Browser Use 浏览器自动化
   ├─ computer/             # Computer Use 桌面操作与门控
   ├─ context/              # 上下文窗口计算与自动压缩
   ├─ diagnostics/          # 系统诊断与 Doctor 探测
   ├─ im/                   # 8 平台 IM 接入（含 Meta Muse MCP Server）
   ├─ loop/                 # Agent Loop 状态机、SessionRunner 与轮次文件快照
   ├─ mcp/                  # MCP 客户端运行时与 MCP Apps 桥接
   ├─ memory/               # 持久记忆存储
   ├─ orchestrator/         # 多 Agent 编排（mailbox / taskboard / worktree）
   ├─ permissions/          # 权限策略与审批流
   ├─ persist/              # JSONL EventLog + SQLite 索引 + 加密凭据/设置持久化
   ├─ plugins/              # 插件市场与本地插件加载
   ├─ proxy/                # 模型客户端（Anthropic / OpenAI 兼容）与预设
   ├─ scheduled/            # 定时任务调度器
   ├─ server/               # 主网关 / 局域网网关 / 公网受限网关 / 可续传 WS 流
   ├─ shared/               # 统一事件协议（seq 包络）
   ├─ skills/               # 技能发现、解析与管理
   ├─ swarm/                # Swarm 留言板、成员角色、关系图与工作区管理
   ├─ tools/                # 内置工具集（含原生 WebSearch / WebFetch）
   └─ voice/                # 本地语音识别服务

desktop/src/                # React 前端（桌面端 + 移动端 H5）
├─ api/                     # HTTP / 可续传 WS 客户端与事件分发
├─ stores/                  # Zustand 状态库（session / team / plan / swarm / im / terminal…）
├─ hooks/                   # 主题同步（浅色/深色/跟随系统）、设置管理
├─ lib/                     # 移动端运行时、诊断采集与自愈
└─ features/
   ├─ chat/                 # 对话流、富输入（/ 与 @）、子代理卡片、回退、Minimap
   ├─ mobile/               # 手机/平板壳层、配对门控、审批 Dock、新建任务
   ├─ scheduled/            # 定时任务面板
   ├─ settings/             # 模型、MCP、插件、IM、手机连接、终端、诊断、记忆等设置页
   ├─ sidebar/              # 项目 / 会话侧栏与拖拽排序
   ├─ swarm/                # 蜂巢关系图（Hive / Mentions）、回放与 GIF 导出
   ├─ teams/                # 团队看板、通信流与计划审批
   ├─ terminal/             # 内嵌 xterm.js 终端停靠区（底部 / 右侧）
   ├─ voiceInput/           # 语音听写组件
   └─ workspace/            # 文件树、内置预览（代码/图片/PDF/MD/HTML）与轨迹视图

tests/                      # 单元与集成测试套件（Mock 模型，零额度消耗）
```

---

## 安装与运行

### 环境要求
- **Bun**（推荐，用于运行 Runtime、测试与打包构建）
- **Node.js ≥ 20**
- **Windows x64**（当前主要目标与安装包构建平台）

### 开发与测试

```bash
# 1. 安装根目录与前端依赖
bun install
cd desktop && bun install && cd ..

# 2. 类型检查（根目录 + 前端）
bun run typecheck

# 3. 运行全量测试
bun test

# 4. 构建并启动桌面应用（dev 模式：Runtime 直接运行 TS 源码）
bun run start
```

> 仅修改前端代码后，运行 `bun run build:desktop` 并重启应用即可生效；修改 Electron 主进程代码后运行 `bun run build:electron`。

### 构建 Windows 安装包

```bash
bun run dist:win
```

该命令会自动执行随包 `cloudflared` 准备、图标生成、Electron/前端编译、`mutark-runtime.exe` 独立编译以及 NSIS 安装包构建，最终产物输出至 `release/Mutark Setup 0.1.0.exe`。

---

## CLI 快速使用

在桌面端 **设置 → 终端与 CLI** 一键安装到系统 `PATH`（或在 Windows 安装向导中勾选加入 `PATH`）后，即可在任意终端使用 `mutark` 或短别名 `mtk`：

```bash
# 在当前目录启动交互式对话（与桌面端共享配置和会话）
mutark
mtk "分析当前仓库的模块依赖关系"

# 续接当前目录最近会话 / 交互选择历史会话
mutark -c
mutark -r

# 非交互单次执行与管道代码审查
mutark -p "总结最近一次 git 提交"
git diff | mtk -p "审查这段变更并指出潜在风险"
mutark -p --output-format json "列出核心入口文件"

# 环境与配置管理子命令
mutark sessions list          # 查看共享会话
mutark providers              # 查看已同步供应商与模型
mutark mcp list               # 查看 MCP 服务配置
mutark doctor --probe         # 诊断环境与模型连通性
```

---

## 配置模型供应商

首次启动进入 **设置 → 模型与供应商**：

1. 点击 **「＋ 添加模型」**，选择预设（Claude / DeepSeek / 智谱 GLM / Kimi / Meta Muse / OpenAI 兼容）或填写自定义 Base URL、API Key 与模型；
2. 点击卡片上的 **「测试」** 验证连通性，并设为默认模型；
3. 上下文窗口支持自动探测与预设回退，无需手动维护。

> 所有 API Key 均仅保存在本机加密存储中（Electron `safeStorage` + `~/.mutark/secret.key` AES-256-GCM），手机端与 IM 端仅接收脱敏模型目录，绝不向任何未授权第三方上传密钥。

---

## 独立运行 Runtime（调试）

```bash
MUTARK_PORT=39999 bun run src/runtime/server/index.ts
# GET  /health
# POST /api/sessions   { cwd, provider: { providerId, apiFormat, apiKey, defaultModel } }
# WS   /ws/:sessionId?lastSeq=N
# 设置 MUTARK_TOKEN 后，除 /health 外所有端点需携带
# Authorization: Bearer <token>（或 mutark_token cookie / ?token= 查询参数）
```

---

## 开发状态

- [x] 自研 Agent Runtime、工具编排、权限审批、上下文压缩、轮次快照回退（Undo to Here）
- [x] 多模型热切换、原生模型 WebSearch / WebFetch、系统代理与本地凭据加密
- [x] Subagents 实时内嵌卡片/抽屉 + Swarm 像素蜜蜂蜂巢图（回放 · 倍速 · GIF 导出）
- [x] MCP 运行时、MCP Apps 交互式 UI、Skills / Plugins 体系与内置插件
- [x] 手机连接（局域网 Wi-Fi + Cloudflare 外出连接、配对审批、可续传 WS、无痕浏览兼容、自适应明暗主题）
- [x] 8 平台 IM 机器人接入（QQ / 微信 / 企业微信 / 钉钉 / 飞书 / Telegram / Slack / Meta Muse）
- [x] 内嵌 PTY 终端（底部/右侧双停靠）与 `mutark` / `mtk` 命令行工具
- [x] 诊断中心（Diagnostics & Doctor）、定时任务、持久记忆、语音输入、Computer Use & Browser Use
- [ ] **规划中**：OS 级强隔离沙箱（AppContainer / 容器）、Token 成本统计面板、macOS / Linux 安装包

## 已知说明

1. **Bash 沙箱边界**：内置 Read / Write / Edit 工具有严格的工作区路径校验；Bash 工具当前为提示性路径拦截，强隔离环境建议配合容器或操作系统级沙箱使用。
2. **TeamPlan 派发**：支持计划提交 → 人工审批 → 驱动执行，复杂子任务拆分与派发由协调代理按已批准计划自主推进。

## 许可

[MIT](./LICENSE) © 2026 MikhailTail
