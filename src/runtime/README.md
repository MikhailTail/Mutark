# `src/runtime/` — 独立 Agent Runtime 进程

[← 返回项目根目录 README](../../README.md)

开发态由 Bun 直接运行 TypeScript 源码，打包态通过 `bun run build:runtime` 编译为单文件可执行程序 `mutark-runtime.exe`，与 Electron 渲染进程完全解耦。

## 目录结构

| 模块 | 说明 |
|---|---|
| [`agents/`](./agents/) | 内置 Agent 定义、提示词与模型覆盖注册表 |
| [`browser/`](./browser/) | Browser Use 浏览器自动化控制与安全域名门控 |
| [`computer/`](./computer/) | Computer Use 桌面操控与敏感应用拦截 |
| [`context/`](./context/) | 上下文窗口估算与自动摘要压缩 |
| [`diagnostics/`](./diagnostics/) | 系统诊断与 `mutark doctor` 探测服务 |
| [`im/`](./im/) | IM 平台接入适配器、配对门控、子进程守护与 Meta Muse MCP Server |
| [`loop/`](./loop/) | Agent Loop 状态机（`AgentStateMachine`）、`SessionRunner` 与排队输入 |
| [`mcp/`](./mcp/) | MCP 客户端运行时与 MCP Apps 资源/工具调用桥接 |
| [`memory/`](./memory/) | 跨会话持久记忆存储与检索 |
| [`orchestrator/`](./orchestrator/) | 多 Agent 编排（子代理派发、mailbox、共享任务板、Git worktree 隔离） |
| [`permissions/`](./permissions/) | 权限模式、细粒度持久化规则库、敏感路径硬保护与 PowerShell/Bash 安全分析 |
| [`persist/`](./persist/) | JSONL 事件日志、SQLite 索引、轮次文件快照与 AES-256-GCM 凭据持久化 |
| [`plugins/`](./plugins/) | 插件市场目录、清单解析与本地/内置插件加载 |
| [`proxy/`](./proxy/) | Anthropic / OpenAI 兼容模型客户端、预设与上下文窗口探测 |
| [`scheduled/`](./scheduled/) | 定时任务持久化与调度执行器 |
| [`server/`](./server/) | 主服务网关、局域网/公网受限手机网关、可续传 WS 流与全部 REST API |
| [`shared/`](./shared/) | 统一事件协议（`events.ts`）与子进程环境变量清洗（`childEnv.ts`） |
| [`skills/`](./skills/) | 技能扫描、解析、斜杠命令与 `@` 引用展开 |
| [`swarm/`](./swarm/) | Swarm 留言板、像素蜜蜂成员角色状态、关系图数据与工作区协作 |
| [`tools/`](./tools/) | 内置工具集（Read/Write/Edit/Glob/Grep/Bash/WebSearch/WebFetch/Todo/AskUser 等） |
| [`voice/`](./voice/) | 本地语音识别引擎管理与音频转写服务 |
