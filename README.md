# Mutark

自研的桌面端 AI Agent 应用，面向开发者 / 代码任务场景，核心卖点是**多 Agent 协作可视化**。

> ⚠️ **开发中，尚未正式发布。** API、数据格式与界面可能随版本变化，暂不保证稳定性；请勿用于生产环境。欢迎通过 Issue 反馈。

[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](./LICENSE)
[![Tech](https://img.shields.io/badge/stack-Electron%20%2B%20Bun%20%2B%20React%20%2B%20TS-brightgreen)]()

## 特性

- **完全自研的 Agent Runtime**：agent loop、工具调用、流式输出、上下文压缩、多 Agent 编排均自主实现，不依赖 Claude Code CLI，也不使用 LangGraph 等重框架。
- **多 Agent / Swarm 协作**：子 Agent 生成（spawn / fork）、worktree 隔离、共享任务板、留言板 `@` 唤醒；团队关系以蜂巢图呈现，支持**回放 · 倍速 · 导出 GIF**。
- **多模型**：内部统一以 Anthropic Messages 形状作为 IR；内置 Anthropic 原生客户端与 OpenAI 兼容端点，多供应商卡片式配置、可设默认、逐个测试。
- **对话 / 轨迹双视图**：流式对话界面与可搜索的轨迹（Trajectory）视图随时切换。
- **主题**：浅色（暖色柔化）/ 深色 / 跟随系统。
- **文件**：对话内可上传图片 / PDF / 文本代码；侧栏文件树 + 内置预览（代码 / 图片 / PDF / Markdown / HTML）。
- **持久化**：会话事件（jsonl 真相源 + SQLite 索引）、tab 顺序、供应商配置、权限模式等跨重启保留。

## 技术栈

Electron + Bun + React + TypeScript。renderer 与 agent 逻辑分离：agent 跑在独立 runtime 进程（开发态用 Bun 跑 TS 源码，打包态运行独立的 `mutark-runtime.exe`）。

## 目录结构

```
src/runtime/                # Agent runtime（独立进程）
├─ loop/                    # agent loop 状态机 + SessionRunner
├─ tools/                   # 工具协议 / 编排 / 池过滤 / 内置工具
├─ context/                 # 上下文压缩
├─ proxy/                   # 模型客户端（内部 IR = Anthropic Messages）
├─ persist/                 # EventLog(jsonl) + IndexDb(SQLite)
├─ orchestrator/            # 多 Agent 编排（mailbox / taskboard / worktree）
├─ swarm/                   # Swarm 留言板、成员、角色、workspace
├─ server/                  # Bun.serve + WS 网关 + 会话管理
└─ shared/events.ts         # 统一事件协议（seq 包络）

electron/                   # Electron Host（main + preload）
desktop/src/                # React UI
├─ api/                     # WS 客户端（心跳 / 重连 / 离线队列）
├─ stores/                  # Zustand：session / team / plan / swarm
├─ components/              # 通用组件与矢量图标
└─ features/
   ├─ chat/                 # 对话流、富输入、RichSelect、TodoBar、Minimap…
   ├─ settings/             # 设置页（多 provider 卡片配置）
   ├─ sidebar/              # 项目 / 会话侧栏
   ├─ swarm/               # 蜂巢关系图 + 回放 + GIF 导出
   ├─ teams/                # 任务看板 / 通信流 / 计划卡片
   └─ workspace/            # 文件树 / 预览 / 轨迹
tests/                      # 单元 + 端到端（mock 模型，不消耗额度）
```

## 安装与运行

要求：Node.js ≥ 20 / Bun（推荐），Windows（当前主要目标平台）。

```bash
# 安装依赖
bun install
cd desktop && bun install && cd ..

# 类型检查 + 测试
bun run typecheck
bun test

# 构建并启动桌面应用（dev 模式：runtime 直接跑 TS 源码）
bun run start
```

> 修改前端后请 `cd desktop && bun run build`，重启应用才会加载新构建。

## 配置模型供应商

首次启动进入 **设置 → 模型与供应商**：

1. 点「＋ 添加模型」，选择供应商预设或自填 Base URL / API Key / 模型；
2. 点卡片上的「测试」验证连通，「编辑」展开详细表单；
3. 设为默认后，新建对话即使用该供应商。

上下文窗口使用模型 API 返回的最大值，无需手动配置。

> 会话元数据与活动 provider 的 API Key 以 AES-256-GCM 加密落盘（密钥在 `~/.mutark/secret.key`，权限 0600）。桌面端设置里的 provider 配置保存在本机 `localStorage`，不会上传到任何第三方服务。

## 独立运行 runtime（调试）

```bash
MUTARK_PORT=39999 bun run src/runtime/server/index.ts
# GET  /health
# POST /api/sessions   { cwd, provider: { providerId, apiFormat, apiKey, defaultModel } }
# WS   /ws/:sessionId?lastSeq=N
# 设置 MUTARK_TOKEN 后，除 /health 外所有端点需带
# Authorization: Bearer <token>（或 mutark_token cookie / ?token= 查询参数）
```

## 开发状态

- [x] 单 agent loop、内置工具、流式、权限审批、SQLite + jsonl 持久化、Anthropic / OpenAI 兼容客户端
- [x] 多 Agent 生成、worktree 隔离、mailbox、共享任务板、TeamPlan 审批闸门
- [x] Swarm：留言板 / `@` 唤醒 / verifier·monitor·narrator / 蜂巢关系图（回放 · 倍速 · GIF）
- [x] 对话 / 轨迹视图、文件上传、主题、多 provider 设置、侧栏与 tab 拖拽排序
- [ ] **待办**：OS 级强沙箱、token 成本统计面板、更多平台打包

## 已知简化

1. **Bash 沙箱为提示性拦截**：仅检测「命令位置 cd 越界」，`cat ../x`、`git -C ..` 等仍可越界；强隔离需 OS 级沙箱（容器 / AppContainer）。Read/Write 工具有严格路径校验。
2. **TeamPlan 自动派发**：支持提交计划 → 审批 → 驱动模型，但"批准后自动 spawn"仍由 leader 按计划自行派发。

## 许可

[MIT](./LICENSE) © 2026 MikhailTail
