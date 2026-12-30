# `electron/` — Electron 主进程与宿主服务

[← 返回项目根目录 README](../README.md)

负责桌面窗口与托盘生命周期、Runtime 子进程守护、操作系统级密钥托管与宿主机原生能力桥接。

## 目录结构

| 文件 / 目录 | 说明 |
|---|---|
| [`main.ts`](./main.ts) | Electron 主进程入口：窗口/托盘、IPC 桥接、`safeStorage`、Runtime 拉起与故障恢复 |
| [`preload.ts`](./preload.ts) | 安全隔离的 `contextBridge` 预加载接口（`window.mutarkHost`） |
| [`origin.ts`](./origin.ts) | `mutark://app` 自定义协议注册与源安全校验 |
| [`services/terminal.ts`](./services/terminal.ts) | 基于 `node-pty` 的多标签宿主机 PTY 终端会话与 Shell 探测服务 |
| [`services/cliShim.ts`](./services/cliShim.ts) | `mutark` / `mtk` 用户级 `PATH` Shim 生成、安装与卸载 |
| [`services/publicAccess.ts`](./services/publicAccess.ts) | Cloudflare 外出连接状态机、防休眠锁、唤醒恢复与定时探活守护 |
| [`services/publicAccessConfiguration.ts`](./services/publicAccessConfiguration.ts) | 外出连接配置持久化与 Cloudflare Tunnel Token 解析校验 |
| [`services/cloudflareTunnel.ts`](./services/cloudflareTunnel.ts) | 随包 `cloudflared` 进程启动、Quick / Named Tunnel 路由解析与安全停止 |
| [`services/cloudflareProxy.ts`](./services/cloudflareProxy.ts) | 本地代理桥接（带 TCP KeepAlive 与 `noDelay`），适配系统/手动代理下隧道穿透 |
