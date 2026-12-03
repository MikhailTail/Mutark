# Mutark

自研桌面端 AI Agent 应用（开发者/代码任务场景），核心卖点是**多 Agent 协作可视化**。

- **Agent runtime 完全自研**：agent loop、工具调用、流式、上下文压缩、多 Agent 编排均为自主实现，不依赖 Claude Code CLI，不用 LangGraph 等重框架。
- **技术栈**：Electron + Bun + React + TypeScript。
- **多模型**：内部统一 Anthropic Messages 形状作为 IR，Anthropic 客户端已实现；OpenAI 兼容端点预留（见 `src/runtime/proxy/provider.ts`）。

架构与借鉴来源说明详见 `../cc-haha/plans/ticklish-whistling-newell.md`（cc-haha vs WorkBuddy 分析后形成的设计）。

## 目录结构

```
src/runtime/
├─ loop/           # agent loop 状态机 + SessionRunner
│  ├─ AgentStateMachine.ts   # 自研状态机（idle→...→done）
│  └─ SessionRunner.ts       # 会话编排：事件串行化、权限等待、落盘
├─ tools/          # 工具协议 + 编排 + 过滤 + 内置工具
│  ├─ Tool.ts                # Tool 接口
│  ├─ orchestrator.ts        # 只读并行 / 写串行 / shell 独占
│  ├─ pool.ts                # 四层工具池过滤（子 agent 禁 Agent）
│  └─ builtin.ts             # Read/Write/Edit/Glob/Grep/Bash
├─ context/compact.ts        # 轻量三级压缩
├─ proxy/          # 模型客户端（内部 IR = Anthropic Messages）
├─ persist/        # EventLog(jsonl 真相源) + IndexDb(sqlite 索引)
├─ orchestrator/   # 多 Agent 编排
│  ├─ teamPlan.ts            # TeamPlan schema（照搬 cc-haha）
│  ├─ mailbox.ts             # 消息箱（原子认领去重）
│  ├─ taskboard.ts           # 共享任务板（blockedBy 依赖）
│  ├─ worktree.ts            # git worktree 隔离
│  ├─ AgentOrchestrator.ts   # 生成 sub-agent / fork / 发消息
│  └─ orchestratorTools.ts   # Agent/SendMessage/Task* 工具
├─ server/         # Bun.serve + WS 网关 + 会话管理
└─ shared/events.ts # 统一事件协议（seq 包络）

electron/          # Electron Host（main + preload）
desktop/src/       # React UI
├─ api/            # WS 客户端（心跳/重连/离线队列）
├─ stores/         # Zustand：session / team / plan
└─ features/teams/ # 可视化：AgentCanvas / CommFeed / TaskBoard / PlanCard
tests/             # 单元 + 端到端（mock 模型，不消耗额度）
```

## 运行

```bash
# 安装
bun install
cd desktop && bun install && cd ..

# 类型检查 + 测试
bun run typecheck
bun test

# 构建并启动桌面应用
bun run start
```

## Swarm（对齐 Antigravity native swarm）

已有 swarm 状态的会话（例如从历史恢复）会在团队页展示 Swarm UI（**不再提供启动按钮/启动接口**）：

- 协调者通过 `swarm` / `post_message` / `read_board` / `swarm_wait` 与成员协作；
- 成员各自独立会话，休眠（waiting）不消耗额度，被 `@name` / `@all` / `@#channel` 唤醒；
- 共享留言板持久化在 `sessions/<id>/swarm/board.jsonl`，花名册在 `members.json`；
- 角色：verifier（只查不改）、monitor（运行时 3 分钟 tick 检测停滞）、narrator（维护 `view.json` / `view.html` Overview）；
- 团队页：Swarm 会话显示概览 / 留言板 / 成员 / 关系图（蜂巢 + 回放 + GIF）/ 原始；
  经典同步团队显示 Swarm 风格的概览 / 成员 / 蜂巢关系图，legacy 工具（`Agent` + `SubmitTeamPlan`）保持可用。

开关：`MUTARK_SWARM=0` 完全回滚到 legacy；`MUTARK_SWARM_MONITOR_MS` 可调 monitor tick（测试用）。

## 独立运行 runtime（开发调试）

```bash
MUTARK_PORT=39999 bun run src/runtime/server/index.ts
# GET  /health
# POST /api/sessions   { cwd, provider: {providerId, apiFormat, apiKey, defaultModel} }
# WS   /ws/:sessionId?lastSeq=N
```

## 实现进度

- [x] **P0** 单 agent loop、内置工具、流式事件、权限审批、SQLite+jsonl 持久化、Anthropic 客户端
- [x] **P1** 多 Agent 生成（spawn/fork）、worktree 隔离、mailbox、共享任务板
- [x] **P2** 可视化（画布 / 通信流 / 任务看板 / Plan 卡片）
- [x] **P3** OpenAI 兼容客户端、压缩接线到 runner、TeamPlan 审批闸门、多会话、token 级流式
- [x] **P4（Swarm）** 共享留言板/`@`唤醒/`swarm_wait` park/异步 worker/verifier·monitor·narrator/频道/workspace 模式/Swarm UI（Overview·Board·Members·Graph+回放+GIF·Raw）
- [ ] **待办** 真正强沙箱（OS 级）、TeamPlan"批准后自动 spawn"、token 成本统计面板（目前只有 `/api/trajectory` 事件流，无成本面板）

## 已知简化 / TODO

1. **真正强沙箱**：Bash 只做"命令位置 cd 越界"的提示性拦截（`detectCwdEscape`），`cat ../x`、`git -C ..` 仍可越界；真正的强隔离需 OS 级沙箱（容器/AppContainer）。Read/Write 有严格路径校验。
2. **TeamPlan 启动强制流程**：已支持 SubmitTeamPlan（挂起等待审批）→ 批准/驳回 → `plan_changed` 落 sqlite 并驱动模型；但"批准后自动 spawn"仍由 leader 自行按计划派发。

> 已完成：sub-agent 权限冒泡审批、压缩接线（含子 agent）、用户消息事件化回放、token 级流式、OpenAI 兼容客户端、Bash 输出截断、TeamPlan 真实审批闸门、thinking 签名保留。
