# `src/cli/` — Mutark 命令行工具（`mutark` / `mtk`）

[← 返回项目根目录 README](../../README.md)

与桌面端共享供应商配置、历史会话、Skills、Plugins、MCP、代理与安全权限规则，支持交互式终端会话与管道非交互模式。

## 文件说明

| 文件 | 说明 |
|---|---|
| [`index.ts`](./index.ts) | CLI 入口分发（版本、帮助、子命令、`-p` 打印模式、交互 REPL） |
| [`args.ts`](./args.ts) | 参数解析、短别名与帮助文案定义 |
| [`repl.ts`](./repl.ts) | 终端交互式 REPL 与斜杠命令（`/model`、`/mode`、`/resume`、`/undo` 等） |
| [`printMode.ts`](./printMode.ts) | `-p` 非交互单次执行与管道输入（`text` / `json` / `stream-json`） |
| [`subcommands.ts`](./subcommands.ts) | 管理子命令（`sessions`、`providers`、`skills`、`plugins`、`mcp`、`doctor`、`server`） |
| [`sessionBridge.ts`](./sessionBridge.ts) | 与本地 Runtime / 持久化会话层的桥接与恢复 |
| [`providerResolver.ts`](./providerResolver.ts) | 从桌面端加密供应商目录解析默认或指定模型配置 |
| [`ansi.ts`](./ansi.ts) | 终端 ANSI 颜色与输出格式化工具 |
