import type { DocPageData } from '../types'

export const DOC_PAGES: Record<string, DocPageData> = {
  'getting-started': {
    id: 'getting-started',
    topTab: 'start',
    breadcrumb: { zh: '快速入门', en: 'Get Started' },
    title: { zh: '快速入门', en: 'Quickstart' },
    lead: {
      zh: '只需 3 分钟即可在 Windows 桌面端启动 Mutark、配置首个模型供应商并完成第一次本地项目任务。',
      en: 'Launch Mutark on Windows, configure your first model provider, and complete your first local engineering task in under 3 minutes.',
    },
    sections: [
      {
        id: 'first-launch',
        title: { zh: '三步上手流程', en: 'Three Steps to Start' },
        blocks: [
          {
            type: 'steps',
            items: [
              {
                title: { zh: '安装并启动 Mutark Desktop', en: 'Install and launch Mutark Desktop' },
                desc: {
                  zh: '下载最新的 Windows 安装包 `Mutark Setup 0.1.0.exe` 并完成安装（向导支持勾选将 `mutark` / `mtk` CLI 加入当前用户 PATH），或从源码运行 `bun run start`。',
                  en: 'Run `Mutark Setup 0.1.0.exe` (optionally adding `mutark` / `mtk` to user PATH during setup) or run `bun run start` from source.',
                },
              },
              {
                title: { zh: '添加并测试模型供应商', en: 'Add and test a model provider' },
                desc: {
                  zh: '进入「设置 → 模型与供应商」，点击「＋ 添加模型」，选择预设（Claude / DeepSeek / 智谱 GLM / Kimi / Meta Muse / OpenAI 兼容），填入你自己的 API Key 后点击「测试」并设为默认模型。',
                  en: 'Open Settings → Models & Providers, click "+ Add Model", pick a preset (Claude, DeepSeek, Zhipu GLM, Kimi, Meta Muse, or OpenAI-compatible), enter your own API key, test connectivity, and set as default.',
                },
              },
              {
                title: { zh: '选择工作目录并开始协作', en: 'Pick a workspace and start collaborating' },
                desc: {
                  zh: '在欢迎页选择本地项目目录，直接描述目标；输入 `/` 调用技能或 `/swarm` 开启多代理蜂巢，输入 `@` 引用项目文件或技能上下文。',
                  en: 'Select a local repository folder on the Welcome screen. Use `/` for slash commands or `/swarm`, and `@` to cite workspace files or skills.',
                },
              },
            ],
          },
          {
            type: 'callout',
            tone: 'info',
            title: { zh: '关于 API Key 与模型服务', en: 'Bring Your Own API Key' },
            text: {
              zh: '需自备对应模型服务商的 API Key，Mutark 仅作为本地客户端与运行工具，软件本身不提供大模型服务。所有密钥均加密保存在本机，不会上传到任何第三方服务器。',
              en: 'You must bring your own API key from model providers. Mutark is strictly a local client and runtime—it does not host LLM services. Keys stay encrypted locally.',
            },
          },
        ],
      },
      {
        id: 'verify-env',
        title: { zh: '一键验证环境', en: 'Verify Your Environment' },
        blocks: [
          {
            type: 'p',
            text: {
              zh: '打开桌面端内嵌终端（快捷键 `Ctrl+\``）或系统终端，运行诊断探针即可一次性检查 Runtime、Shell、PATH 与模型连通性：',
              en: 'Open the built-in terminal (`Ctrl+\``) or any host shell and run the diagnostic probe to check Runtime, Shell, PATH, and provider connectivity:',
            },
          },
          {
            type: 'code',
            lang: 'bash',
            code: `mutark doctor --probe\nmtk -p "总结当前仓库的入口文件与技术栈"`,
          },
        ],
      },
    ],
  },

  install: {
    id: 'install',
    topTab: 'start',
    breadcrumb: { zh: '快速入门', en: 'Get Started' },
    title: { zh: '安装、开发与打包构建', en: 'Installation, Dev & Packaging' },
    lead: {
      zh: '支持直接安装 Windows NSIS 安装包，或使用 Bun + Node.js 从源码构建桌面应用、独立 Runtime 与随包 cloudflared 安装器。',
      en: 'Install via the Windows NSIS setup executable or build Desktop, standalone Runtime, and bundled cloudflared installer from source.',
    },
    sections: [
      {
        id: 'requirements',
        title: { zh: '环境要求', en: 'Requirements' },
        blocks: [
          {
            type: 'list',
            items: [
              { zh: '**Windows x64**：当前主要目标运行与安装包构建平台。', en: '**Windows x64**: Primary target platform and NSIS installer build target.' },
              { zh: '**Bun（推荐最新版本）**：用于运行开发态 Runtime、单元测试与打包脚本。', en: '**Bun (latest)**: Drives dev Runtime, test runner, and build scripts.' },
              { zh: '**Node.js ≥ 20**：用于 Electron 与 `electron-builder` 打包流程。', en: '**Node.js ≥ 20**: Used by Electron and `electron-builder`.' },
            ],
          },
        ],
      },
      {
        id: 'dev-commands',
        title: { zh: '源码开发与测试命令', en: 'Source Development & Tests' },
        blocks: [
          {
            type: 'code',
            lang: 'bash',
            filename: './mutark',
            code: `# 1. 安装根目录与桌面前端依赖\nbun install\ncd desktop && bun install && cd ..\n\n# 2. 全量 TypeScript 类型检查\nbun run typecheck\n\n# 3. 运行单元与集成测试（Mock 模型，零额度消耗）\nbun test\n\n# 4. 构建并启动桌面应用\nbun run start`,
          },
          {
            type: 'diagram',
            id: 'im-muse',
            title: { zh: 'IM 独立子进程守护与 Meta Muse Remote MCP 架构', en: 'Isolated IM Workers & Meta Muse Remote MCP Architecture' },
            caption: {
              zh: '7 大主流 IM 通过官方长连接免公网 IP 接入；Meta Muse 通过独立回环端口 17464 与随包 cloudflared 提供标准 Streamable HTTP MCP，崩溃彼此隔离。',
              en: '7 mainstream IM channels use official long-lived connections (no public IP). Meta Muse runs an isolated Streamable HTTP MCP worker on 127.0.0.1:17464 via bundled cloudflared.',
            },
            mermaid: `flowchart LR
  IM[QQ/WeChat/WeCom/DingTalk/Feishu/TG/Slack] <-->|Official Stream| Common[ImChatRuntime Worker]
  Muse[Meta Muse Cloud VM] <-->|HTTPS MCP + Bearer/OAuth 2.1| MuseW[IM Worker: muse :17464]
  Common <--> Sup[ImAdapterSupervisor & Session Core]
  MuseW <--> Sup`,
          },
          {
            type: 'callout',
            tone: 'tip',
            title: { zh: '增量调试技巧', en: 'Fast Incremental Rebuilds' },
            text: {
              zh: '仅修改 `desktop/src/` 前端代码后运行 `bun run build:desktop` 即可；仅修改 `electron/` 主进程代码运行 `bun run build:electron`；独立调试 Runtime 服务端可直接运行 `MUTARK_PORT=39999 bun run src/runtime/server/index.ts`。',
              en: 'Run `bun run build:desktop` after frontend edits, `bun run build:electron` after Electron main changes, or `MUTARK_PORT=39999 bun run src/runtime/server/index.ts` for standalone Runtime debugging.',
            },
          },
        ],
      },
      {
        id: 'build-installer',
        title: { zh: '构建 Windows 安装包', en: 'Build Windows NSIS Installer' },
        blocks: [
          {
            type: 'code',
            lang: 'bash',
            code: `bun run dist:win`,
          },
          {
            type: 'p',
            text: {
              zh: '构建流程会自动依次执行：`prepare:cloudflared`（校验并随包准备 `cloudflared`）→ `build:icon` → `prepare:node-pty` + `build:electron` → `build:desktop` → `build:runtime`（编译单文件 `mutark-runtime.exe`）→ `electron-builder --win`，最终在 `release/Mutark Setup 0.1.0.exe` 输出安装包。',
              en: 'This pipeline automatically runs `prepare:cloudflared`, `build:icon`, `prepare:node-pty` + `build:electron`, `build:desktop`, `build:runtime` (compiling `mutark-runtime.exe`), and `electron-builder --win`, outputting `release/Mutark Setup 0.1.0.exe`.',
            },
          },
        ],
      },
    ],
  },

  models: {
    id: 'models',
    topTab: 'start',
    breadcrumb: { zh: '快速入门', en: 'Get Started' },
    title: { zh: '模型供应商与统一 IR 协议', en: 'Model Providers & Unified IR' },
    lead: {
      zh: 'Mutark 内部采用 Anthropic Messages 作为统一中间表示，原生兼容 Anthropic 与 OpenAI 协议，支持对话中无中断热切换模型与推理强度。',
      en: 'Mutark normalizes all model traffic through an Anthropic Messages IR, natively supporting Anthropic and OpenAI-compatible APIs with live mid-chat model hot-switching.',
    },
    sections: [
      {
        id: 'builtin-presets',
        title: { zh: '内置供应商预设', en: 'Built-in Provider Presets' },
        blocks: [
          {
            type: 'table',
            headers: [
              { zh: '预设名称', en: 'Preset' },
              { zh: '协议格式', en: 'API Format' },
              { zh: '典型上下文', en: 'Context Window' },
              { zh: '说明', en: 'Notes' },
            ],
            rows: [
              [{ zh: 'Claude 官方', en: 'Anthropic Claude' }, { code: 'anthropic' }, { code: '200K / 1M' }, { zh: '原生消息协议、原生 WebSearch / WebFetch 与思考模式', en: 'Native IR, WebSearch/WebFetch & Extended Thinking' }],
              [{ zh: 'DeepSeek', en: 'DeepSeek' }, { code: 'openai / anthropic' }, { code: '128K' }, { zh: '支持 Reasoner 推理链与高频编码任务', en: 'Reasoning traces and cost-effective coding' }],
              [{ zh: '智谱 GLM', en: 'Zhipu GLM' }, { code: 'openai / anthropic' }, { code: '128K–200K' }, { zh: '支持官方与 Coding 端点、原生联网检索', en: 'Official & Coding endpoints with web search' }],
              [{ zh: 'Kimi (Moonshot)', en: 'Kimi (Moonshot)' }, { code: 'openai / anthropic' }, { code: '256K' }, { zh: '适合长代码库理解与跨模块重构', en: 'Long-context repository understanding' }],
              [{ zh: 'Meta Muse (1M)', en: 'Meta Muse (1M)' }, { code: 'openai' }, { code: '1M' }, { zh: '1M 超大上下文预设，可与 Meta Muse MCP 联动', en: '1M context preset; pairs with Meta Muse MCP' }],
              [{ zh: 'OpenAI 兼容 / 自定义', en: 'OpenAI-Compat / Custom' }, { code: 'openai / anthropic' }, { zh: '自动探测' , en: 'Auto-detect' }, { zh: '适配自建网关、Ollama、vLLM 与企业代理', en: 'Ollama, vLLM, custom proxies & gateways' }],
            ],
          },
          {
            type: 'callout',
            tone: 'warn',
            title: { zh: '自备 API Key 声明', en: 'Bring Your Own API Key' },
            text: {
              zh: '需自备对应模型服务商的 API Key，Mutark 仅作为本地客户端与运行工具，软件本身不提供大模型服务。',
              en: 'You must supply your own provider API keys. Mutark is strictly a local client and runtime and does not provide hosted model inference.',
            },
          },
        ],
      },
      {
        id: 'encryption-proxy',
        title: { zh: '密钥加密与系统代理适配', en: 'Credential Encryption & Proxy' },
        blocks: [
          {
            type: 'list',
            items: [
              { zh: '**OS 级 safeStorage + AES-256-GCM**：Electron 主进程优先调用操作系统 `safeStorage` 保护主密钥；Runtime 服务端将密钥以 AES-256-GCM 加密写入本机（密钥文件 `~/.mutark/secret.key`，`0600` 权限）。', en: '**OS safeStorage + AES-256-GCM**: Electron uses OS `safeStorage` where available while Runtime encrypts keys locally via AES-256-GCM (`~/.mutark/secret.key`, `0600`).' },
              { zh: '**热切换模型**：在对话输入框底部切换模型卡片或使用 CLI `/model`，新模型在下一轮即时生效，完整保留上下文历史。', en: '**Live Hot-Switch**: Switch models directly from the chat composer or CLI `/model` without restarting the conversation.' },
              { zh: '**原生联网搜索与代理**：优先调用模型供应商原生 WebSearch / WebFetch 能力，并自动适配 Windows 系统代理与设置页手动代理。', en: '**Native WebSearch & Proxy**: Prefers native provider web search/fetch and automatically adapts to Windows system or custom proxies.' },
            ],
          },
        ],
      },
    ],
  },

  features: {
    id: 'features',
    topTab: 'features',
    breadcrumb: { zh: '核心功能', en: 'Features' },
    title: { zh: '桌面端工作台核心特性', en: 'Desktop Workbench Capabilities' },
    lead: {
      zh: '围绕高频工程开发打磨的桌面端交互：轮次快照一键回退、对话/轨迹双视图、文件预览、内置多标签浏览器、Browser Use、定时任务、持久记忆与桌面自动化。',
      en: 'Built for daily software engineering: per-turn Undo to Here checkpoints, Chat/Trajectory dual view, workspace preview, built-in multi-tab browser, Browser Use, scheduled tasks, memory, and automation.',
    },
    sections: [
      {
        id: 'undo-fork',
        title: { zh: '会话分支与撤销到此处（Undo to Here）', en: 'Session Fork & Undo to Here' },
        blocks: [
          {
            type: 'p',
            text: {
              zh: 'Mutark 在每一轮用户发送消息前自动采集工作区变更文件快照。将鼠标悬停在任意历史用户消息气泡上，会浮现回退图标按钮，点击即可将对话上下文与本地文件状态精准回滚到该轮之前。',
              en: 'Mutark captures per-turn workspace file checkpoints before each user turn. Hover any past user bubble to reveal the undo icon and revert both conversation state and modified files cleanly.',
            },
          },
          {
            type: 'list',
            items: [
              { zh: '**会话分支（Fork）**：从历史任意节点派生新分支尝试不同实现方案，不破坏原主线。', en: '**Session Fork**: Branch from any turn to explore an alternate implementation without losing the main thread.' },
              { zh: '**对话 / 轨迹双视图**：顶部一键切换流式阅读对话视图与可按工具类型检索的轨迹（Trajectory）审计视图。', en: '**Chat / Trajectory Toggle**: Switch between conversational flow and a searchable tool-execution trajectory audit.' },
            ],
          },
        ],
      },
      {
        id: 'builtin-browser',
        title: { zh: '工作区内置浏览器与 Browser Use 操控', en: 'Built-in Workspace Browser & Browser Use' },
        blocks: [
          {
            type: 'p',
            text: {
              zh: 'Mutark 右侧工作区面板内置了**「文件 / 预览 / 浏览器 / 终端 / 请求」**五大视图，同时提供面向人工查阅的**内置多标签浏览器**与面向 Agent 自动化的**零依赖 CDP Browser Use** 两套能力：',
              en: 'Mutark’s right-hand workspace dock provides five views (**Files / Preview / Browser / Terminal / Requests**), pairing a human-facing **built-in multi-tab browser** with a zero-dependency native CDP **Browser Use** engine for AI automation:',
            },
          },
          {
            type: 'table',
            headers: [
              { zh: '能力模块', en: 'Module' },
              { zh: '技术实现', en: 'Implementation' },
              { zh: '核心特性与隔离', en: 'Capabilities & Isolation' },
            ],
            rows: [
              [
                { code: '内置浏览器' },
                { zh: 'Electron `<webview>` 独立渲染进程（`BrowserPreview.tsx`）', en: 'Electron `<webview>` process (`BrowserPreview.tsx`)' },
                { zh: '突破 `X-Frame-Options` / CSP 限制正常加载 GitHub 与外部文档站；支持多标签页、地址栏、刷新与独立会话分区 `persist:mutark-browser`，点击对话链接自动直达且切换右侧面板不销毁标签状态。', en: 'Loads real sites (GitHub, docs) past `X-Frame-Options`; multi-tab bar, address bar, `persist:mutark-browser` partition, click-from-chat opening, and preserved state across tab switches.' },
              ],
              [
                { code: 'HTML 安全预览' },
                { zh: '沙箱 `srcDoc` + 严格 CSP（`FilePreview.tsx`、`htmlPreviewSecurity.ts`）', en: 'Sandboxed `srcDoc` + strict CSP (`htmlPreviewSecurity.ts`)' },
                { zh: '支持工作区 `.html` 与 Markdown 预览/源码一键切换；同目录相对 CSS/JS/图片经受限单会话只读 `previewToken` 加载，绝不暴露主 `MUTARK_TOKEN`。', en: 'Preview/source toggle for local `.html` and Markdown; relative assets load via scoped read-only `previewToken`—never exposing the main `MUTARK_TOKEN`.' },
              ],
              [
                { code: 'Browser Use' },
                { zh: '零依赖原生 CDP（`src/runtime/browser/controller.ts`）', en: 'Zero-dependency native CDP (`src/runtime/browser/controller.ts`)' },
                { zh: '自动探测本机 Edge / Chrome / Chromium / Brave，使用独立 `~/.mutark/browser-profile`（支持可见/无头模式），提供导航、读正文、发现元素、点击、输入、JS 求值、多模态截屏等 9 项原子操作；默认关闭且每步需人工审批。', en: 'Auto-detects Edge/Chrome/Chromium/Brave with an isolated `~/.mutark/browser-profile` (headed/headless) and 9 atomic CDP actions including multimodal screenshots; disabled by default with per-action approval.' },
              ],
            ],
          },
          {
            type: 'callout',
            tone: 'info',
            title: { zh: '安全加固详情', en: 'Browser Security Hardening' },
            text: {
              zh: '关于 `<webview>` 权限拦截、HTML 预览 CSP 隔离、重定向 SSRF 复核与可执行文件路径校验等安全细节，请参阅「安全与权限规则 → 内置浏览器与网页安全加固」。',
              en: 'See Security & Permissions → Built-in Browser & Web Security Hardening for full details on `<webview>` locks, HTML preview CSP, redirect SSRF checks, and executable allowlisting.',
            },
          },
        ],
      },
      {
        id: 'builtin-automation',
        title: { zh: '全栈增强模块', en: 'Built-in Power Modules' },
        blocks: [
          {
            type: 'cards',
            columns: 2,
            items: [
              { title: { zh: '工作区多格式预览与内置浏览器', en: 'Workspace Preview & Built-in Browser' }, desc: { zh: '内置文件树、代码高亮、Markdown、CSP 隔离 HTML 预览、PDF/图片查看与右侧多标签 `<webview>` 浏览器。', en: 'Built-in file tree, syntax highlighting, Markdown, CSP-isolated HTML preview, PDF/images, and multi-tab `<webview>` browser.' } },
              { title: { zh: 'Browser Use & Computer Use', en: 'Browser & Computer Use' }, desc: { zh: '原生 CDP 浏览器操控与桌面端自动化，配备域名黑白名单、重定向 SSRF 阻断、窗口黑名单与人工审批门控。', en: 'Native CDP browser control & desktop automation with domain allow/block lists, post-redirect SSRF guards, app blocklists, and approval gates.' } },
              { title: { zh: '定时任务与持久记忆', en: 'Scheduled Tasks & Memory' }, desc: { zh: '通过 Cron 定时触发自主 Agent 任务，跨会话沉淀用户偏好与项目经验。', en: 'Run recurring Agent jobs on Cron schedules and persist cross-session project memory.' } },
              { title: { zh: '本地语音输入与提示词优化', en: 'Local Voice & Prompt Polish' }, desc: { zh: '离线语音模型本地转写输入，并支持一键优化提示词与悬浮撤回。', en: 'On-device speech-to-text transcription and one-click prompt enhancement with revert.' } },
            ],
          },
        ],
      },
    ],
  },

  swarm: {
    id: 'swarm',
    topTab: 'features',
    breadcrumb: { zh: '核心功能', en: 'Features' },
    title: { zh: 'Subagents 与 Swarm 蜂巢多智能体协作', en: 'Subagents & Pixel-Bee Swarm' },
    lead: {
      zh: 'Mutark 明确区分「并行子代理（Subagents）」与「蜂巢协作（Swarm）」两种协作范式，避免概念重叠与误触发。',
      en: 'Mutark cleanly separates lightweight parallel Subagents from explicit multi-role Swarm collaboration—with dedicated UIs and clear trigger semantics.',
    },
    sections: [
      {
        id: 'subagents-vs-swarm',
        title: { zh: '何时用 Subagents，何时用 Swarm？', en: 'Subagents vs. Swarm' },
        blocks: [
          {
            type: 'table',
            headers: [
              { zh: '对比维度', en: 'Dimension' },
              { zh: 'Subagents（并行子代理）', en: 'Subagents' },
              { zh: 'Swarm（蜂巢协作模式）', en: 'Swarm Mode' },
            ],
            rows: [
              [{ zh: '触发方式', en: 'Trigger' }, { zh: '主 Agent 根据任务复杂度自主派发并行子任务', en: 'Delegated autonomously by the main Agent' }, { zh: '通过 `/swarm` 显式开启（绝不误弹 Swarm UI）', en: 'Explicitly invoked via `/swarm` (never auto-pops)' }],
              [{ zh: '协作形态', en: 'Topology' }, { zh: '父子汇报型：主代理拆解、子代理各自完成后回报', en: 'Hub-and-spoke: parent spawns, workers report back' }, { zh: '网状留言板：成员通过 `@` 互相唤醒与交接验证', en: 'Shared message board with peer `@mention` handoffs' }],
              [{ zh: '可视化界面', en: 'UI Surface' }, { zh: '对话流内嵌进度卡片 + 右侧独立抽屉 + 待办联动', en: 'Inline chat cards + detail drawer + Todo sync' }, { zh: '独立 Swarm 面板（Overview / Board / Members / Graph）', en: 'Dedicated Swarm View (Overview / Board / Members / Graph)' }],
              [{ zh: '隔离与闸门', en: 'Isolation' }, { zh: '支持独立 Git `worktree` 与 `TeamPlan` 审批闸门', en: 'Git `worktree` isolation & `TeamPlan` approval gate' }, { zh: '支持独立 `share` / `branch` 工作副本与多角色分工', en: 'Isolated workspaces with Coordinator / Worker / Verifier / Monitor' }],
            ],
          },
        ],
      },
      {
        id: 'swarm-hive',
        title: { zh: 'Swarm 像素蜜蜂与动态关系图', en: 'Pixel-Bee Roles & Live Hive Graph' },
        blocks: [
          {
            type: 'list',
            items: [
              { zh: '**角色体系**：内置 `Coordinator`（金色皇冠蜂）、`Worker`（紫色执行蜂）、`Verifier`（验证蜂）、`Monitor`（监视蜂）与 `Narrator`，状态在 `Working` / `Waiting` / `Retired` 间实时切换。', en: '**Role Roster**: `Coordinator`, `Worker`, `Verifier`, `Monitor`, and `Narrator` bees transitioning live across `Working`, `Waiting`, and `Retired`.' },
              { zh: '**Hive / Mentions 双视图**：六边形蜂巢图动态呈现消息飞行轨迹与等待依赖，支持切换按提及关系排布。', en: '**Hive & Mentions Views**: Animated hexagonal Hive graph showing active messages and wait edges, plus mention-topology view.' },
              { zh: '**时间轴回放与 GIF 导出**：拖动进度条按消息序号逐帧回放整场协作过程，支持倍速控制与一键导出动图分享。', en: '**Timeline Playback & GIF Export**: Scrub every board handoff frame-by-frame with pacing controls and exportable GIF animation.' },
            ],
          },
          {
            type: 'code',
            lang: 'text',
            filename: 'Chat Composer',
            code: `/swarm 拆分为 @backend-core、@frontend-ui 与 @qa-verifier 并行重构权限规则并跑通全量测试`,
          },
        ],
      },
    ],
  },

  'mcp-plugins': {
    id: 'mcp-plugins',
    topTab: 'features',
    breadcrumb: { zh: '核心功能', en: 'Features' },
    title: { zh: 'MCP、MCP Apps、Skills 与插件生态', en: 'MCP, MCP Apps, Skills & Plugins' },
    lead: {
      zh: '通过标准化 MCP 协议、Markdown 技能包与插件包扩展 Mutark 的工具边界，并支持在对话中直接渲染交互式 MCP Apps UI。',
      en: 'Extend Mutark via Model Context Protocol servers, Markdown skills, plugin bundles, and inline interactive MCP Apps.',
    },
    sections: [
      {
        id: 'mcp-runtime',
        title: { zh: 'MCP 服务器与 MCP Apps', en: 'MCP Servers & MCP Apps' },
        blocks: [
          {
            type: 'p',
            text: {
              zh: 'Mutark 内置完整 MCP 客户端运行时，支持 `stdio` 与 Streamable HTTP / SSE 传输；当 MCP 工具声明交互式 UI 资源时，桌面端可直接在对话流或侧边面板安全渲染 **MCP Apps**。',
              en: 'Mutark bundles a full MCP client supporting `stdio` and Streamable HTTP/SSE transports. When an MCP tool declares UI resources, Desktop renders interactive **MCP Apps** inline or in the side pane.',
            },
          },
          {
            type: 'code',
            lang: 'bash',
            code: `mutark mcp list         # 查看当前生效的 MCP 服务器清单\nmutark skills list      # 查看已扫描的自定义技能\nmutark plugins list     # 查看内置与本地安装插件`,
          },
        ],
      },
      {
        id: 'bundled-plugins',
        title: { zh: '随包插件与自定义存储路径', en: 'Bundled Plugins & Storage Paths' },
        blocks: [
          {
            type: 'list',
            items: [
              { zh: '**随包内置插件（`builtin-plugins/`）**：随安装包内置 `cad-zh` 与 `wps-office` 插件包，开箱即用。', en: '**Bundled Plugins (`builtin-plugins/`)**: Ships with `cad-zh` and `wps-office` ready out of the box.' },
              { zh: '**自定义路径配置**：在「设置 → 插件 / MCP / 技能」中可指向任意本地 `mcp.json`、Skills 目录或插件仓库，桌面端与 CLI 自动共享。', en: '**Custom Storage Paths**: Point Skills, Plugins, and `mcp.json` to custom directories in Settings—shared automatically between Desktop and CLI.' },
            ],
          },
        ],
      },
    ],
  },

  'cli-terminal': {
    id: 'cli-terminal',
    topTab: 'cli',
    breadcrumb: { zh: 'CLI 与命令', en: 'CLI & Commands' },
    title: { zh: '内嵌 PTY 终端与 mutark / mtk CLI', en: 'Built-in PTY Terminal & CLI' },
    lead: {
      zh: '桌面端内置基于 node-pty + xterm.js 的真实宿主机终端；命令行工具 `mutark`（短别名 `mtk`）与桌面端共享配置、会话与权限规则。',
      en: 'Run a real host shell inside Desktop via node-pty + xterm.js, or drive the exact same Runtime and sessions from any shell with `mutark` / `mtk`.',
    },
    sections: [
      {
        id: 'embedded-pty',
        title: { zh: '宿主机交互终端与整体架构', en: 'Embedded PTY Terminal & Architecture' },
        blocks: [
          {
            type: 'diagram',
            id: 'terminal-cli',
            title: { zh: '内嵌 PTY 终端与单一二进制 CLI 架构', en: 'Embedded PTY Terminal & Unified Binary CLI Architecture' },
            caption: {
              zh: 'Desktop Server 模式与 CLI（--cli）共用同一个 mutark-runtime.exe 可执行文件，与桌面端直接共享 ~/.mutark/ 会话、加密供应商配置与权限规则。',
              en: 'Desktop Server and CLI (--cli) share one unified mutark-runtime.exe binary and the same ~/.mutark/ sessions, encrypted providers, and permission rules.',
            },
            mermaid: `flowchart LR
  UI[Desktop Renderer: xterm.js Dock + Settings] <-->|IPC| Main[Electron Main: node-pty ConPTY + CliShimService]
  Main -->|~/.mutark/bin| RT[mutark-runtime.exe: Server + --cli]
  RT <--> Disk[~/.mutark/: events.jsonl + sessions.db + provider-catalog + rules]`,
          },
          {
            type: 'list',
            items: [
              { zh: '**双停靠布局**：按 `Ctrl+\`` 或点击顶栏终端按钮默认在对话区底部展开，支持一键「移至右侧栏」并排编码。', en: '**Dual Dock Layout**: Toggle with `Ctrl+\`` to open at the bottom dock, or move to the right sidebar in one click.' },
              { zh: '**多标签与 Shell 切换**：支持多标签管理，并在「设置 → 终端与 CLI」配置 PowerShell 7、Windows PowerShell、CMD、Git Bash 或自定义启动路径。', en: '**Multi-Tab & Shell Selection**: Manage multiple tabs and choose PowerShell 7, Windows PowerShell, CMD, Git Bash, or a custom shell path.' },
              { zh: '**零配置开箱可用**：内嵌终端自动注入 `mutark` / `mtk` 路径；如需在外部 Windows Terminal 使用，可在设置页或安装向导中一键写入当前用户 `PATH`（免管理员权限）。', en: '**Zero-Config PATH**: Built-in terminal injects `mutark`/`mtk` automatically; install to user `PATH` (no admin needed) from Settings or the Windows installer.' },
            ],
          },
        ],
      },
      {
        id: 'cli-usage',
        title: { zh: 'CLI 常用命令速查', en: 'CLI Command Reference' },
        blocks: [
          {
            type: 'code',
            lang: 'bash',
            code: `# 在当前目录启动交互式对话\nmutark\nmtk "分析当前项目的模块依赖"\n\n# 续接当前目录最近会话 / 交互选择历史会话\nmutark -c\nmutark -r\n\n# 非交互单次执行与管道代码审查\nmutark -p "总结最近一次 git 提交"\ngit diff | mtk -p "审查这段变更并指出潜在风险"\nmutark -p --output-format json "列出核心入口文件"\nmutark -p --output-format stream-json "执行构建并汇报结果"\n\n# 环境与配置子命令\nmutark sessions list\nmutark providers\nmutark mcp list\nmutark doctor --probe`,
          },
        ],
      },
    ],
  },

  commands: {
    id: 'commands',
    topTab: 'cli',
    breadcrumb: { zh: 'CLI 与命令', en: 'CLI & Commands' },
    title: { zh: '/ 斜杠命令与 @ 上下文引用', en: 'Slash Commands & @ Mentions' },
    lead: {
      zh: 'Mutark 对齐 Antigravity 交互哲学：`/` 专注于动作、模式与工作流触发，`@` 专注于向对话注入文件、技能与协作角色上下文。',
      en: 'Following Antigravity ergonomics, `/` triggers actions, modes, and workflows while `@` attaches workspace files, skills, and collaborators as structured context.',
    },
    sections: [
      {
        id: 'slash-vs-at',
        title: { zh: '/ 与 @ 职责边界', en: '/ vs. @ Responsibilities' },
        blocks: [
          {
            type: 'table',
            headers: [
              { zh: '前缀', en: 'Prefix' },
              { zh: '用途', en: 'Purpose' },
              { zh: '典型示例', en: 'Examples' },
            ],
            rows: [
              [{ code: '/' }, { zh: '显式切换协作模式、调用斜杠命令或执行快捷流程', en: 'Invoke explicit modes, slash commands, or workflow skills' }, { code: '/swarm  /plan  /model  /undo  /compact' }],
              [{ code: '@' }, { zh: '引用本地工作区文件/目录、注入技能芯片或在 Swarm 中唤醒成员', en: 'Reference workspace files/folders, attach skill chips, or wake Swarm members' }, { code: '@src/runtime/  @skill-name  @verifier' }],
            ],
          },
        ],
      },
      {
        id: 'cli-repl-commands',
        title: { zh: 'CLI REPL 内置斜杠命令', en: 'CLI REPL Slash Commands' },
        blocks: [
          {
            type: 'list',
            items: [
              { zh: '`/model`：查看或热切换当前会话模型，无需重启 REPL。', en: '`/model`: Inspect or hot-switch the active model mid-session.' },
              { zh: '`/mode`：切换权限审批策略（如默认询问 / 仅规划等）。', en: '`/mode`: Switch permission approval mode.' },
              { zh: '`/resume`：列出并恢复本机历史会话（与桌面端互通）。', en: '`/resume`: Browse and resume any local or Desktop session.' },
              { zh: '`/undo`：回滚到上一轮文件快照。', en: '`/undo`: Roll back workspace changes to the previous turn checkpoint.' },
            ],
          },
        ],
      },
    ],
  },

  mobile: {
    id: 'mobile',
    topTab: 'channels',
    breadcrumb: { zh: '网页与 IM 接入', en: 'Web & IM' },
    title: { zh: '手机网页远程连接（无需安装 App）', en: 'Mobile Web Remote Access (No App Install)' },
    lead: {
      zh: 'Mutark 没有独立的手机端原生 App，而是通过浏览器网页直接连接。出门离开电脑时，用手机或平板自带浏览器（Safari / Chrome 等）扫码，走同一 Wi-Fi 局域网或内置 Cloudflare 外出连接即可实时查看进度、审批危险命令、新建任务与只读预览文件。',
      en: 'Mutark does not require a native mobile app—remote access runs directly in your phone or tablet browser (Safari, Chrome, etc.). Scan a QR code over LAN Wi-Fi or bundled Cloudflare Tunnel to monitor tasks, approve tool calls, and browse files.',
    },
    sections: [
      {
        id: 'two-modes',
        title: { zh: '双连接通道：同一 Wi-Fi 与 Cloudflare 外出连接', en: 'LAN Wi-Fi & Cloudflare Remote Tunnel' },
        blocks: [
          {
            type: 'callout',
            tone: 'info',
            title: { zh: '纯浏览器网页访问，无需下载 App', en: 'Pure Web Access — No Native App' },
            text: {
              zh: '手机和平板访问的网页由本地 Mutark Runtime 直接托管（与桌面端共用同一套自适应 React 前端），打开系统浏览器扫码配对即可使用，无需在应用商店下载客户端。',
              en: 'The mobile web UI is served directly by your local Mutark Runtime using the same responsive React build—just scan the QR code in your mobile browser, with no app store download.',
            },
          },
          {
            type: 'cards',
            columns: 2,
            items: [
              {
                title: { zh: '局域网同一 Wi-Fi 直连', en: 'LAN Wi-Fi Direct' },
                desc: { zh: '手机与电脑处于同一局域网时零外网延迟，通过浏览器直连本地受限网页网关。', en: 'Zero-relay browser access over your local Wi-Fi via the restricted local web gateway.' },
                tag: { zh: '低延迟', en: 'Low Latency' },
              },
              {
                title: { zh: 'Cloudflare 外出连接', en: 'Cloudflare Remote Tunnel' },
                desc: { zh: '安装包随包内置 cloudflared，支持零配置 Quick Tunnel 与固定域名 Named Tunnel，并具备防休眠锁与自动探活自愈。', en: 'Bundled cloudflared supports zero-config Quick Tunnel and custom Named Tunnel with wake recovery and health probes.' },
                tag: { zh: '跨网络', en: 'Anywhere' },
              },
            ],
          },
          {
            type: 'diagram',
            id: 'mobile-connect',
            title: { zh: '手机浏览器双通道远程连接与受限网关架构', en: 'Mobile Browser Dual-Channel & Restricted Gateway Architecture' },
            caption: {
              zh: '手机与平板通过系统浏览器扫码接入（免装 App）；公网隧道仅映射独立回环端口 17463 受限网关，永不暴露主服务端口或底层 API Key。',
              en: 'Phones and tablets connect via mobile browsers (no app install). Public tunnels forward strictly to the isolated 17463 restricted gateway—never exposing the main port or API keys.',
            },
            mermaid: `flowchart LR
  Phone[Mobile Browser: LAN QR / Remote /remote] -->|Wi-Fi| LAN[Restricted LAN Web Listener]
  Phone -->|HTTPS/WSS| CF[Cloudflare Edge Tunnel] -->|bundled cloudflared + proxy bridge| GW[Restricted Public GW :17463]
  LAN --> WS[Resumable WS Stream: 3min buffer + cseq]
  GW --> WS --> SM[SessionManager 127.0.0.1]`,
          },
        ],
      },
      {
        id: 'mobile-security-ux',
        title: { zh: '受控配对机制与手机浏览器体验细节', en: 'Pairing Gate & Responsive Browser UX' },
        blocks: [
          {
            type: 'list',
            items: [
              { zh: '**5 分钟一次性扫码 + 桌面人工批准**：局域网与外出连接均需桌面端确认放行；桌面端实时显示已连接设备的名称、IP 地址与操作系统，可随时单设备撤销断流。', en: '**5-Min QR + Desktop Approval**: Both LAN and Tunnel require desktop approval; view connected device name, IP, and OS live and revoke anytime.' },
              { zh: '**零 API Key 落地手机端**：移动端仅接收脱敏模型目录与会话事件，底层敏感设置与权限规则接口严禁移动端写入。', en: '**Zero API Keys on Mobile**: Mobile receives sanitized model lists only and cannot mutate local security rules or keys.' },
              { zh: '**无痕浏览兼容与可续传 WS**：采用 30 秒单次原子消费 `ws-ticket` 与 `SameSite=Lax`，完美兼容 iOS Safari 无痕模式；切后台断线重连后按 `lastSeq` 增量补帧。', en: '**Private Browsing & Resumable WS**: Single-use 30s `ws-ticket` works seamlessly in iOS Private Browsing, with `lastSeq` catch-up after backgrounding.' },
              { zh: '**自适应布局与主题**：手机单栈 / 平板分栏自适应，支持浅色 / 深色 / 跟随手机（或跟随平板）主题同步、悬浮「回到最新」按钮与拇指区审批 Dock。', en: '**Adaptive Shell & Theme Sync**: Phone single-stack / tablet split views, Light/Dark/Follow Device theme, floating Jump-to-Latest pill, and thumb approval Dock.' },
            ],
          },
        ],
      },
    ],
  },

  im: {
    id: 'im',
    topTab: 'channels',
    breadcrumb: { zh: '网页与 IM 接入', en: 'Web & IM' },
    title: { zh: 'IM 平台接入与 Meta Muse MCP', en: 'IM Platforms & Meta Muse MCP' },
    lead: {
      zh: '通过独立子进程守护的 IM 适配器，将 Mutark 接入你日常使用的聊天工具，支持配对审批、流式回复与远程工具授权。',
      en: 'Connect Mutark to your daily messaging tools via isolated child-process adapters with pairing codes, streaming replies, and remote tool approval.',
    },
    sections: [
      {
        id: 'supported-im',
        title: { zh: '已支持的 IM 平台与协议', en: 'Supported Platforms' },
        blocks: [
          {
            type: 'table',
            headers: [
              { zh: '平台', en: 'Platform' },
              { zh: '接入方式', en: 'Transport' },
              { zh: '配对与能力', en: 'Pairing & Capabilities' },
            ],
            rows: [
              [{ zh: 'QQ 机器人', en: 'QQ Bot' }, { code: 'WebSocket' }, { zh: '扫码 / 6 位配对码审批、收发消息与图片附件校验', en: 'QR / 6-digit pairing, messaging & safe image validation' }],
              [{ zh: '微信 / 企业微信', en: 'WeChat / WeCom' }, { code: 'AI Bot SDK' }, { zh: '免公网回调长连接、企业内协作流式回复', en: 'Long-lived connection without public webhook' }],
              [{ zh: '钉钉 / 飞书', en: 'DingTalk / Feishu' }, { code: 'Stream Mode' }, { zh: '卡片流式更新、群聊/单聊指令与审批交互', en: 'Streaming card updates and interactive approvals' }],
              [{ zh: 'Telegram / Slack', en: 'Telegram / Slack' }, { code: 'Bot API / Socket' }, { zh: '跨端轻量派发任务与实时结果回传', en: 'Lightweight task dispatch & streaming feedback' }],
              [{ zh: 'Meta Muse', en: 'Meta Muse' }, { code: 'Remote Streamable HTTP MCP' }, { zh: '支持 Bearer Token 与 OAuth 2.1 PKCE 双向接入', en: 'Supports Bearer Token & OAuth 2.1 PKCE auth' }],
            ],
          },
          {
            type: 'diagram',
            id: 'im-muse',
            title: { zh: 'IM 独立子进程守护与 Meta Muse Remote MCP 架构', en: 'Isolated IM Workers & Meta Muse Remote MCP Architecture' },
            caption: {
              zh: '7 大主流 IM 通过官方长连接免公网 IP 接入；Meta Muse 通过独立回环端口 17464 与随包 cloudflared 提供标准 Streamable HTTP MCP，崩溃彼此隔离。',
              en: '7 mainstream IM channels use official long-lived connections (no public IP). Meta Muse runs an isolated Streamable HTTP MCP worker on 127.0.0.1:17464 via bundled cloudflared.',
            },
            mermaid: `flowchart LR
  IM[QQ/WeChat/WeCom/DingTalk/Feishu/TG/Slack] <-->|Official Stream| Common[ImChatRuntime Worker]
  Muse[Meta Muse Cloud VM] <-->|HTTPS MCP + Bearer/OAuth 2.1| MuseW[IM Worker: muse :17464]
  Common <--> Sup[ImAdapterSupervisor & Session Core]
  MuseW <--> Sup`,
          },
          {
            type: 'callout',
            tone: 'tip',
            title: { zh: '未配对拦截机制', en: 'Unpaired Sender Protection' },
            text: {
              zh: '任何未在桌面端完成配对批准的外部账号向机器人发消息时，Mutark 不会执行任何本地工具，而是自动回复安全引导提示并给出 6 位一次性配对码，需你在桌面端「设置 → IM 接入」手动确认放行。',
              en: 'Unpaired senders can never trigger local tools—Mutark replies with a 6-digit one-time pairing code that you must approve manually in Desktop Settings → IM.',
            },
          },
        ],
      },
    ],
  },

  security: {
    id: 'security',
    topTab: 'security',
    breadcrumb: { zh: '安全与架构', en: 'Security & Arch' },
    title: { zh: '安全模型与细粒度权限规则', en: 'Security Model & Fine-Grained Rules' },
    lead: {
      zh: 'Mutark 在保持本机开发零阻力体验的前提下，提供应用层细粒度权限规则、敏感路径硬保护、Shell 风险解析与子进程环境变量清洗。',
      en: 'Mutark enforces practical local guardrails without breaking host developer tooling: persistent allow/ask/deny rules, hard sensitive-path protection, shell risk analysis, and child env secret stripping.',
    },
    sections: [
      {
        id: 'five-layers',
        title: { zh: '五层本地安全防线', en: 'Five Local Defense Layers' },
        blocks: [
          {
            type: 'list',
            items: [
              { zh: '**1. 持久化权限规则引擎（`~/.mutark/permission-rules.json`）**：支持 `allow` / `ask` / `deny` 三档规则及命令前缀匹配（如 `Bash(bun test:*)`），只读安全命令可免审；该接口仅允许桌面端写入，移动端与 IM 端严格只读。', en: '**1. Persistent Permission Rules (`~/.mutark/permission-rules.json`)**: `allow` / `ask` / `deny` with prefix matching (e.g. `Bash(bun test:*)`). Mutatable only from Desktop.' },
              { zh: '**2. 敏感路径硬保护（`sensitivePaths.ts`）**：硬性拦截对 `~/.mutark/secret.key`、`~/.ssh`、`.git/hooks`、凭据库等敏感路径的读写或外泄操作，无法通过普通允许规则绕过。', en: '**2. Sensitive Path Hard Guard (`sensitivePaths.ts`)**: Blocks reads/writes targeting `~/.mutark/secret.key`, `~/.ssh`, `.git/hooks`, and credential stores.' },
              { zh: '**3. PowerShell / Bash 深度风险解析（`shellAnalyzer.ts`）**：解析复合命令管道、重定向、提权与破坏性指令（`Remove-Item -Recurse`、`iex`、编码指令等），精准触发人工审批。', en: '**3. Shell Risk Analyzer (`shellAnalyzer.ts`)**: Parses compound pipes, redirections, encoded payloads, and destructive PowerShell/Bash commands before execution.' },
              { zh: '**4. 子进程环境变量剥离（`childEnv.ts`）**：默认从 AI 工具执行的子进程中清洗 Mutark Token 及 AI/搜索密钥（`ANTHROPIC_API_KEY`、`OPENAI_API_KEY`、`DEEPSEEK_API_KEY`、`TAVILY_API_KEY` 等），同时保留 `GH_TOKEN` / `AWS_*` 等常用开发变量，并可在设置中自定义白名单。', en: '**4. Child Process Env Stripping (`childEnv.ts`)**: Strips Mutark token and AI/search API keys from tool subprocesses by default while keeping normal dev vars (`GH_TOKEN`, `AWS_*`), configurable in Settings.' },
              { zh: '**5. 凭据加密与桌面端授权门控**：本机 `safeStorage` + AES-256-GCM 加密，手机端/IM 端零密钥落地，且均需 5 分钟扫码 / 6 位配对码人工确认。', en: '**5. Encrypted Storage & Pairing Gates**: Local `safeStorage` + AES-256-GCM, zero keys on mobile/IM, and explicit desktop pairing approval.' },
            ],
          },
        ],
      },
      {
        id: 'browser-security',
        title: { zh: '内置浏览器、HTML 预览与网页安全加固', en: 'Built-in Browser, HTML Preview & Web Hardening' },
        blocks: [
          {
            type: 'p',
            text: {
              zh: '针对桌面端嵌入式浏览器、工作区本地 HTML 预览、Markdown 渲染与 AI 浏览器操控，Mutark 逐项完成了源码级安全审计与漏洞闭环修复：',
              en: 'Mutark enforces defense-in-depth hardening across the embedded workspace browser, local HTML preview, Markdown rendering, and AI CDP browser control—closing all web/Electron attack paths found during full codebase security review:',
            },
          },
          {
            type: 'table',
            headers: [
              { zh: '攻击面 / 模块', en: 'Surface / Module' },
              { zh: '已落地的安全加固机制', en: 'Implemented Hardening Controls' },
            ],
            rows: [
              [
                { code: '内置 <webview>' },
                {
                  zh: '`electron/main.ts` 全局拦截 `will-attach-webview`（仅主窗口可挂载、强制删除 `preload`、关闭 `nodeIntegration`、开启 `contextIsolation` + `sandbox` + `webSecurity`、禁用不安全混合内容）；`will-navigate` 严格限制 `<webview>` 仅跳转 `http:`/`https:`/`about:blank`；`setWindowOpenHandler` 全局拒绝不受控弹窗；`persist:mutark-browser` 分区默认拒绝一切摄像头/麦克风/定位/通知权限。',
                  en: '`electron/main.ts` enforces `will-attach-webview` (main window only, strips `preload`, disables `nodeIntegration`, forces `contextIsolation` + `sandbox` + `webSecurity`), locks `will-navigate` to `http:`/`https:`/`about:blank`, denies `window.open`, and denies all permissions on `persist:mutark-browser`.',
                },
              ],
              [
                { code: 'HTML 预览隔离' },
                {
                  zh: '彻底移除不可信 `srcDoc` 中的主 `MUTARK_TOKEN`，改签单会话只读 `previewToken` 访问 `/api/fs/raw`；`injectHtmlPreviewCsp()` 将严格 `<meta CSP>` 置顶（`connect-src \'none\'`、`frame-src \'none\'`、`object-src \'none\'`、`base-uri \'none\'`、`form-action \'none\'`），防止注释绕过与脚本外泄；打包态前端改用受信任 `mutark://app` 自定义协议，彻底消除 `Origin: null` 跨源风险。',
                  en: 'Never injects `MUTARK_TOKEN` into untrusted `srcDoc`—uses a scoped single-session read-only `previewToken` for `/api/fs/raw`; prepends strict `<meta CSP>` (`connect-src \'none\'`, `frame-src \'none\'`, `form-action \'none\'`); serves packaged UI via `mutark://app` instead of `Origin: null`.',
                },
              ],
              [
                { code: 'Browser Use (CDP)' },
                {
                  zh: '跳转前与跳转后（`getActiveTab` / `verifyFinalUrlOrReset`）双重校验域名黑白名单，拦截 302 / meta / JS 重定向越权并立即重置为 `about:blank`；默认阻断 `localhost`、私网、云元数据及 IPv6 映射地址（`::ffff:7f00:1`）防 SSRF；`validateBrowserExecutablePath()` 拒绝 UNC 与非白名单可执行文件防任意程序执行；子进程经 `sanitizedChildEnv()` 剥离密钥，并加 single-flight 并发锁与 10 秒超时孤儿进程回收。',
                  en: 'Enforces domain allow/block lists both pre-navigation and post-redirect (resetting violations to `about:blank`); blocks loopback, private, cloud metadata, and hex IPv6-mapped (`::ffff:7f00:1`) SSRF by default; restricts `executablePath` to known Chromium binaries (no UNC); strips secrets via `sanitizedChildEnv()` with single-flight launch & orphan cleanup.',
                },
              ],
              [
                { code: 'Markdown & WebFetch' },
                {
                  zh: '`MarkdownContent` 的 DOMPurify 禁用 `<style>` / `style` / `<form>` / `<svg>` / `<iframe>` 等标签属性，防止全局 CSS 注入与权限审批栏点击劫持；`WebFetch` 完整解析 8 段 IPv6 防止十六进制映射 SSRF 绕过，并强制超时与响应体积上限；`mutark:open-dir` / `open-external` 校验调用源、本地真实目录与安全 HTTP/HTTPS 协议。',
                  en: '`MarkdownContent` forbids `<style>`, `style`, `<form>`, `<svg>`, and `<iframe>` in DOMPurify to prevent CSS injection and approval clickjacking; `WebFetch` parses full IPv6 segments with timeout & byte limits; IPC `open-dir` / `open-external` validate sender frame, real local directories, and HTTP/HTTPS schemes.',
                },
              ],
            ],
          },
        ],
      },
      {
        id: 'sandbox-boundary',
        title: { zh: '安全边界声明（不做 OS 级沙箱隔离）', en: 'Security Scope (No OS-Level Sandbox)' },
        blocks: [
          {
            type: 'callout',
            tone: 'warn',
            title: { zh: '明确不提供也不计划内置 OS 级沙箱隔离', en: 'No OS-Level Sandbox Isolation (By Design)' },
            text: {
              zh: 'Mutark 定位为高效率本机工程助手，不会内置 Windows AppContainer 或容器等操作系统级强隔离沙箱，以避免破坏本机工具链、编译器、Git SSH 与桌面软件协作体验。如需运行完全不可信的第三方代码，请自行在外部容器或虚拟机中隔离执行。',
              en: 'Mutark intentionally does not provide or plan OS-level sandbox isolation (such as AppContainer or containers), preserving full compatibility with host compilers, Git, and desktop tooling. Run untrusted code inside an external VM or container.',
            },
          },
        ],
      },
    ],
  },

  architecture: {
    id: 'architecture',
    topTab: 'security',
    breadcrumb: { zh: '安全与架构', en: 'Security & Arch' },
    title: { zh: '技术架构与目录结构', en: 'Architecture & Directory Layout' },
    lead: {
      zh: 'Electron 42 + Bun + React 19 + TypeScript + Zustand + Vite：前后端与宿主进程职责清晰解耦，一套前端同时驱动桌面端与手机浏览器远程网页端。',
      en: 'Electron 42 + Bun + React 19 + TypeScript + Zustand + Vite: clean separation across Electron Host, standalone Agent Runtime, and unified Desktop/Mobile-Web UI.',
    },
    sections: [
      {
        id: 'system-diagram',
        title: { zh: '系统全景架构图', en: 'System Overview Architecture' },
        blocks: [
          {
            type: 'diagram',
            id: 'system-overview',
            title: { zh: 'Mutark 四层全景架构（Desktop · CLI · 手机网页 · IM）', en: 'Mutark Four-Layer Architecture (Desktop · CLI · Mobile Web · IM)' },
            caption: {
              zh: '四种入口统一汇聚到单文件独立 Agent Runtime，各远程与 IM 入口通过独立受限网关及子进程隔离，所有凭据与会话加密落盘在 ~/.mutark/。',
              en: 'All four surfaces converge onto one standalone Agent Runtime with isolated restricted gateways and child workers; credentials and sessions stay encrypted in ~/.mutark/.',
            },
            mermaid: `flowchart TB
  Surfaces[Desktop App | CLI mutark/mtk | Mobile Browser Web | IM & Meta Muse]
  Host[Electron 42 Host: safeStorage · node-pty · bundled cloudflared · CLI Shim]
  Runtime[Standalone mutark-runtime.exe: Main GW · Restricted Web GW :17463 · IM Supervisor :17464 · Agent Loop · Swarm · 5-Layer Security]
  Disk[~/.mutark/: events.jsonl + SQLite · AES-256-GCM secret.key · permission-rules.json · Skills/MCP]
  Surfaces --> Host --> Runtime --> Disk`,
          },
        ],
      },
      {
        id: 'agent-loop',
        title: { zh: 'Agent Loop 完整执行流程图', en: 'Complete Agent Loop Flowchart' },
        blocks: [
          {
            type: 'p',
            text: {
              zh: 'Mutark 自研 Agent Loop 由 `SessionRunner`（排队、事件串行落盘、挂起审批与队列泵）、`AgentStateMachine`（`runAgentTurn` 迭代状态机）与 `orchestrateTools`（只读并发 / 写入栅栏编排器）协同驱动。完整单回合生命周期核对源码实现如下：',
              en: 'Mutark’s self-built Agent Loop is driven by `SessionRunner` (queuing, ordered JSONL event logging, human approval waits, and queue pumping), `AgentStateMachine` (`runAgentTurn` step state machine), and `orchestrateTools` (parallel read batches + serial write/shell barriers):',
            },
          },
          {
            type: 'diagram',
            id: 'agent-loop',
            title: { zh: 'Mutark Agent Loop 完整状态机与工具编排流程', en: 'Mutark Agent Loop State Machine & Tool Orchestration' },
            caption: {
              zh: '状态流转严格对应 src/runtime/loop/（SessionRunner.ts、AgentStateMachine.ts、UserInputQueue.ts）、context/compact.ts、permissions/mode.ts 与 tools/orchestrator.ts：每步动态解析模型配置实现对话热切换，并由 7 级权限门控与写前快照兜底。',
              en: 'Verified directly against src/runtime/loop/ (SessionRunner.ts, AgentStateMachine.ts, UserInputQueue.ts), context/compact.ts, permissions/mode.ts, and tools/orchestrator.ts—supporting mid-turn model hot-switching, 7-level permission gating, and pre-write Undo checkpoints.',
            },
            mermaid: `flowchart TD
  Start[User Input / Swarm Board Wake] --> Queue{Idle & Unpaused?}
  Queue -- Yes --> Direct[consumeDirect fast-path]
  Queue -- No --> PersistQ[UserInputQueue pending-inputs.json]
  Direct --> BuildUser[buildUserContentBlocks + log user_message]
  PersistQ --> BuildUser
  BuildUser --> LoopStart[status: building_context · for step = 0 .. maxSteps]
  LoopStart --> AbortCheck{signal.aborted?}
  AbortCheck -- Yes --> Interrupted[status: interrupted]
  AbortCheck -- No --> Steer[beforeModelRequest: drain steering queue]
  Steer --> CompactCheck{usedTokens > 0.8x Window & 4-step cooldown?}
  CompactCheck -- Yes --> Compact[status: compacting · L1 8K Trunc + L2 Summary]
  CompactCheck -- No --> HotResolve[Resolve getModel/Client/System + sanitizeToolPairs]
  Compact --> HotResolve
  HotResolve --> Stream[status: model_streaming · activeModelClient.stream]
  Stream -- Error --> Failed[status: failed]
  Stream -- OK --> LogAsst[Persist assistant_message + usage]
  LogAsst --> HasTools{toolCalls.length > 0?}
  HasTools -- No --> Done[status: done]
  HasTools -- Yes --> Validate[Schema/Zod + shellAnalyzer + sensitivePaths]
  Validate --> PermGate[decidePermission: HardDeny > deny > risky > ask > RO/allow > mode]
  PermGate -- deny/invalid --> ErrRes[Append error tool_result]
  PermGate -- ask --> WaitPerm[status: awaiting_permission · 5m timeout · Desktop/Mobile/IM]
  WaitPerm -- Denied --> ErrRes
  WaitPerm -- Approved --> Exec[status: dispatching_tools · orchestrateTools]
  PermGate -- allow --> Exec
  Exec --> Stages[read_batch parallel max 8 / serial fence + pre-write checkpoints + childEnv strip]
  Stages --> Feedback[Sort tool_results + append user msg & screenshots]
  ErrRes --> Feedback
  Feedback --> TermCheck{result.terminal e.g. swarm_wait?}
  TermCheck -- Yes --> Parked[status: idle/done · immediate park]
  TermCheck -- No --> LoopStart
  Done --> Finally[SessionRunner.finally: flush emitChain + turnEndHooks + pumpQueue + auto-memory]
  Failed --> Finally
  Interrupted --> Finally
  Parked --> Finally`,
          },
          {
            type: 'table',
            headers: [
              { zh: '机制 / 源码模块', en: 'Mechanism / Module' },
              { zh: '核心实现细节（已核对源码）', en: 'Verified Implementation Details' },
            ],
            rows: [
              [
                { code: 'RunStatus' },
                {
                  zh: '共 9 态：`idle`、`building_context`、`compacting`、`model_streaming`、`awaiting_permission`、`dispatching_tools`、`done`、`failed`、`interrupted`，状态变更均落盘到 `events.jsonl` 并实时推送 WS。',
                  en: '9 states: `idle`, `building_context`, `compacting`, `model_streaming`, `awaiting_permission`, `dispatching_tools`, `done`, `failed`, `interrupted`; all transitions persist to `events.jsonl` and broadcast over WS.',
                },
              ],
              [
                { code: 'UserInputQueue' },
                {
                  zh: '空闲且未暂停时走 `consumeDirect()` 零多余 `fsync`；运行中收到的新消息原子落盘至 `pending-inputs.json`，支持编辑、删除与 `steer`（在下一步 `beforeModelRequest()` 中直接注入当前回合）。',
                  en: 'Uses `consumeDirect()` fast-path when idle; queues mid-run messages atomically in `pending-inputs.json` with edit/delete/`steer` injection before the next model step.',
                },
              ],
              [
                { code: 'compact.ts' },
                {
                  zh: '当真实输入 token 叠加增量超过窗口 `80%` 且距上次成功压缩满 `4` 步时触发：先 L1 头尾截断超过 `8,000` 字符的工具输出，再 L2 摘要早期轮次（严守边界不拆开 `tool_use` / `tool_result` 对）。',
                  en: 'Triggers at `80%` context window with a `4`-step cooldown after success: L1 head/tail truncates tool outputs over `8,000` chars, then L2 summarizes earlier turns without splitting `tool_use`/`tool_result` pairs.',
                },
              ],
              [
                { code: 'mode.ts' },
                {
                  zh: '严格按优先级裁定：`硬拒绝（敏感路径/越界）` > `显式 deny 规则` > `risky 高危 Shell（永不被 allow / bypassPermissions 穿透）` > `显式 ask 规则` > `只读工具 / 安全只读 Bash / allow 规则` > `5 种 PermissionMode 回落`。',
                  en: 'Strict precedence: `HardDeny (sensitive paths)` > `deny rules` > `risky shell (never bypassed)` > `ask rules` > `read-only / safe Bash / allow rules` > `PermissionMode` fallback.',
                },
              ],
              [
                { code: 'orchestrator.ts' },
                {
                  zh: '`planStages()` 保持模型调用顺序，将相邻只读并发安全工具合并为 `read_batch`（默认最大并发 `8`），而 `Write` / `Edit` / `Bash` / `AskUserQuestion` / `ExitPlanMode` / 终局工具作为 `serial` 栅栏独占执行；写盘前自动调用 `FileCheckpointStore` 记录 SHA-256 快照支撑「撤销到此处」。',
                  en: '`planStages()` batches adjacent read-only concurrency-safe tools into `read_batch` (max `8` parallel) while running `Write`/`Edit`/`Bash`/`AskUserQuestion`/`ExitPlanMode` as `serial` fences; pre-write SHA-256 snapshots power Undo to Here.',
                },
              ],
            ],
          },
        ],
      },
      {
        id: 'three-processes',
        title: { zh: '三层进程架构', en: 'Three-Layer Process Architecture' },
        blocks: [
          {
            type: 'table',
            headers: [
              { zh: '层 / 目录', en: 'Layer / Path' },
              { zh: '运行时', en: 'Runtime' },
              { zh: '核心职责', en: 'Core Responsibilities' },
            ],
            rows: [
              [{ code: 'electron/' }, { zh: 'Electron 42 主进程', en: 'Electron 42 Main' }, { zh: '窗口与托盘生命周期、`safeStorage`、`node-pty` 终端守护、`cloudflared` 隧道管理、CLI PATH Shim', en: 'Window/tray lifecycle, `safeStorage`, `node-pty` daemon, `cloudflared` tunnel state machine, CLI PATH shim' }],
              [{ code: 'src/runtime/' }, { zh: 'Bun / mutark-runtime.exe', en: 'Bun / mutark-runtime.exe' }, { zh: '独立 Agent Loop 状态机、工具集、权限引擎、MCP、Swarm、IM 守护、HTTP/WS 网关与 JSONL/SQLite 持久化', en: 'Agent Loop, tools, permissions, MCP, Swarm, IM daemons, HTTP/WS gateways, JSONL + SQLite persistence' }],
              [{ code: 'desktop/src/' }, { zh: 'React 19 + Zustand + Vite', en: 'React 19 + Zustand + Vite' }, { zh: '同一套构建产物同时驱动 Electron 桌面工作台与手机/平板 H5 值守端', en: 'Single build powering both Electron Desktop workbench and Mobile/Tablet H5 remote UI' }],
              [{ code: 'src/cli/ & bin/' }, { zh: 'Bun CLI (`mutark`/`mtk`)', en: 'Bun CLI (`mutark`/`mtk`)' }, { zh: '交互式 REPL、`-p` 管道执行、会话恢复与 `doctor` 诊断', en: 'Interactive REPL, `-p` print/pipe mode, session bridge, and `doctor` diagnostics' }],
            ],
          },
        ],
      },
      {
        id: 'runtime-modules',
        title: { zh: 'Runtime 核心子模块一览', en: 'Key Runtime Subsystems' },
        blocks: [
          {
            type: 'code',
            lang: 'text',
            filename: 'src/runtime/',
            code: `src/runtime/\n├── loop/          # AgentStateMachine、SessionRunner、排队输入\n├── proxy/         # Anthropic/OpenAI 统一 IR、预设与上下文窗口探测\n├── tools/         # Read/Write/Edit/Glob/Grep/Bash/WebSearch/WebFetch/BrowserUse/Todo
├── browser/       # 零依赖原生 CDP 浏览器控制器、域名/SSRF 策略与托管生命周期
├── computer/      # 受控桌面端视觉与键鼠自动化（窗口黑名单与 UTF-8 校验）\n├── permissions/   # rulesStore、sensitivePaths、shellAnalyzer\n├── orchestrator/  # Subagents 派发、mailbox、共享任务板、Git worktree\n├── swarm/         # Swarm 留言板、像素蜜蜂角色状态与蜂巢关系图\n├── server/        # 主网关、局域网/公网受限移动网关、ws-ticket、REST API\n├── im/            # QQ/微信/企微/钉钉/飞书/TG/Slack/Meta Muse MCP\n├── mcp/           # MCP 客户端运行时与 MCP Apps 桥接\n├── persist/       # JSONL 真相源、SQLite 索引、轮次文件快照、AES-256-GCM\n└── diagnostics/   # 系统诊断与 mutark doctor 探测服务`,
          },
        ],
      },
    ],
  },

  troubleshooting: {
    id: 'troubleshooting',
    topTab: 'security',
    breadcrumb: { zh: '安全与架构', en: 'Security & Arch' },
    title: { zh: '诊断中心（Doctor）与常见问题排查', en: 'Diagnostics & Troubleshooting' },
    lead: {
      zh: '桌面端设置内置一键诊断中心，终端提供 `mutark doctor --probe`，可快速排查代理、模型连通性、Shell PATH 与外出隧道异常。',
      en: 'Use the built-in Diagnostics tab in Settings or `mutark doctor --probe` to pinpoint proxy, provider, Shell PATH, or remote tunnel issues in seconds.',
    },
    sections: [
      {
        id: 'doctor-cli',
        title: { zh: '运行全链路诊断探针', en: 'Run Full Diagnostic Probe' },
        blocks: [
          {
            type: 'code',
            lang: 'bash',
            code: `mutark doctor           # 检查 Runtime、配置目录、Shell 与 CLI PATH\nmutark doctor --probe   # 额外发起模型端点真实连通性与延迟探测`,
          },
          {
            type: 'p',
            text: {
              zh: '在桌面端「设置 → 诊断」中还可一键导出脱敏诊断报告（自动剔除 API Key 与 Token），方便在 GitHub Issues 反馈问题。',
              en: 'In Desktop Settings → Diagnostics, you can export a sanitized diagnostic bundle (API keys and tokens automatically redacted) for GitHub Issues.',
            },
          },
        ],
      },
      {
        id: 'faq-items',
        title: { zh: '高频排错速查', en: 'Common Fixes' },
        blocks: [
          {
            type: 'table',
            headers: [
              { zh: '现象', en: 'Symptom' },
              { zh: '排查与处理建议', en: 'Resolution' },
            ],
            rows: [
              [{ zh: '手机外出连接频繁显示重连', en: 'Mobile remote tunnel keeps reconnecting' }, { zh: '升级至最新版（已内置隧道探活、WS 心跳保活与僵尸连接剔除）；确认本机代理未阻断 `cloudflared` QUIC/HTTP2 出站。', en: 'Update to latest (includes tunnel health checks, WS keepalive & zombie eviction) and verify proxy settings allow `cloudflared`.' }],
              [{ zh: '手机浏览器无痕模式连不上', en: 'Mobile private browsing fails to connect' }, { zh: '新版已改用 30 秒单次消费 `ws-ticket` + `SameSite=Lax` + 局域网存储回退，重新扫码配对即可恢复。', en: 'Latest version uses single-use 30s `ws-ticket` + `SameSite=Lax` + storage fallback; re-scan QR to pair.' }],
              [{ zh: '外部终端找不到 `mutark` / `mtk`', en: '`mutark` / `mtk` not found in external shell' }, { zh: '进入桌面端「设置 → 终端与 CLI」点击「安装到系统 PATH」，随后重开终端窗口即可生效。', en: 'Click "Install to System PATH" in Settings → Terminal & CLI, then open a new terminal window.' }],
              [{ zh: 'QQ 等 IM 机器人扫码后收不到消息', en: 'IM bot paired but messages not arriving' }, { zh: '确认机器人通道处于运行态且已在桌面端批准 6 位配对码；查看 IM 状态卡片中的守护进程日志。', en: 'Confirm the IM daemon is running and the 6-digit pairing code was approved in Desktop Settings → IM.' }],
            ],
          },
        ],
      },
    ],
  },

  changelog: {
    id: 'changelog',
    topTab: 'changelog',
    breadcrumb: { zh: '更新日志', en: 'Changelog' },
    title: { zh: '更新日志', en: 'Changelog' },
    lead: {
      zh: '记录 Mutark 近期的核心架构演进、体验打磨与安全增强。完整提交历史请参阅 GitHub 仓库。',
      en: 'Recent milestones across Mutark Desktop, Runtime, CLI, Mobile, IM, and local security. See GitHub for full commit history.',
    },
    sections: [
      {
        id: 'recent-milestones',
        title: { zh: '近期重要更新', en: 'Recent Milestones' },
        blocks: [
          {
            type: 'list',
            items: [
              { zh: '**全仓安全审计与内置浏览器安全加固**：完成内置 `<webview>` 沙箱/协议/权限锁、工作区 HTML 预览 CSP + 只读 `previewToken` 隔离、`mutark://app` 受信任协议、`BrowserUse` 重定向 SSRF 复核与可执行文件白名单、Markdown 防点击劫持及 `WebFetch` IPv6 SSRF 修复。', en: '**Codebase Security Audit & Browser Hardening**: Hardened built-in `<webview>` sandbox/navigation/permissions, workspace HTML preview CSP + scoped `previewToken`, trusted `mutark://app` origin, `BrowserUse` post-redirect SSRF & binary allowlisting, Markdown clickjacking defense, and `WebFetch` IPv6 SSRF checks.' },
              { zh: '**细粒度权限规则与本地安全升级**：新增持久化 `allow`/`ask`/`deny` 规则库、敏感路径硬保护、PowerShell 安全解析、子进程 AI/搜索密钥环境变量清洗，并在设置页上线「安全与权限」独立选项卡。', en: '**Fine-Grained Security & Permissions**: Added persistent `allow`/`ask`/`deny` rules, sensitive path hard guards, PowerShell risk analyzer, child env secret stripping, and Security & Permissions settings tab.' },
              { zh: '**Meta Muse Remote MCP 与 1M 模型预设**：IM 接入新增 Meta Muse Remote Streamable HTTP MCP（支持 Bearer 与 OAuth 2.1 PKCE），模型预设新增 Meta Muse 1M 上下文卡片。', en: '**Meta Muse Remote MCP & 1M Preset**: Added Meta Muse Remote Streamable HTTP MCP channel (Bearer + OAuth 2.1 PKCE) and 1M-context preset.' },
              { zh: '**移动端外出连接与无痕浏览修复**：加固 Cloudflare Tunnel 探活与 WebSocket 心跳保活，新增 30 秒单次 `ws-ticket` 认证以完整支持 iOS 无痕浏览，并上线手机/平板明暗主题跟随与设备名称/IP/OS 展示。', en: '**Mobile Remote Stability & Private Browsing**: Hardened tunnel health probes & WS keepalive, added single-use `ws-ticket` for iOS Private Browsing, plus adaptive theme sync and live device metadata.' },
              { zh: '**内嵌 PTY 终端、CLI（`mutark`/`mtk`）与诊断中心**：上线底部/右侧双停靠 `xterm.js` 终端、`mutark`/`mtk` 命令行工具、一键写入用户 `PATH`、设置页诊断中心与 `mutark doctor --probe`。', en: '**PTY Terminal, CLI (`mutark`/`mtk`) & Diagnostics**: Added dual-dock xterm.js terminal, shared-session CLI with `mtk` alias, one-click user PATH install, Diagnostics tab, and `mutark doctor --probe`.' },
              { zh: '**Swarm 像素蜜蜂蜂巢图与轮次撤销（Undo to Here）**：重构 `/swarm` 动态蜂巢关系图（支持回放、倍速、GIF 导出），明确拆分 `/` 与 `@`，并上线悬停气泡一键撤销到历史文件快照。', en: '**Pixel-Bee Swarm & Undo to Here**: Rebuilt `/swarm` animated Hive graph with playback & GIF export, separated `/` and `@`, and added hover-reveal per-turn Undo to Here.' },
              { zh: '**四语项目 README 与互动彩蛋打磨**：上线默认英文的 EN / ZH / JA / KO 四语 README 切换，并升级欢迎页冬日打雪仗彩蛋（雪球递减与空弹双人堆雪球循环）。', en: '**Multilingual README & Seasonal Polish**: Shipped English-default EN/ZH/JA/KO README switcher and upgraded the winter snowball fight Easter egg with depleting ammo & snowball-making loop.' },
            ],
          },
        ],
      },
    ],
  },
}
