# `tests/` — 单元与集成测试套件

[← 返回项目根目录 README](../README.md)

所有测试均使用本地 Mock 模型或本地回环服务，不消耗任何外部大模型 API 额度。

## 运行方式

```bash
# 运行全量测试（包含 src/runtime/im/__tests__/）
bun test

# 运行单个测试文件
bun test tests/security-permissions.test.ts
bun test tests/mobile-connect.test.ts
```

## 主要测试覆盖域

- **核心 Runtime 与对话流**：Agent Loop、上下文压缩与窗口探测、工具调用与并发编排、会话恢复/分支/轮次文件快照回退（Undo to Here）。
- **多 Agent 与 Swarm**：子代理派发、worktree 隔离、mailbox、共享任务板、TeamPlan 与 Swarm 留言板协议。
- **安全与权限**：细粒度持久化规则引擎、敏感路径硬保护、PowerShell/Bash 深度分析、子进程环境变量清洗、SSRF 防护。
- **手机连接与前端 WS**：局域网/公网配对审批、可续传 WebSocket 补帧、无痕浏览 `ws-ticket`、隧道健康检查与前端 `SessionSocket` 状态机。
- **扩展生态与工具链**：Skills / Plugins / MCP Apps、终端 PTY 与 CLI、诊断中心（Doctor）、定时任务、记忆、原生 WebSearch/WebFetch 与 IM 适配器。
