# `desktop/src/` — React 前端（桌面端 + 移动端 H5）

[← 返回项目根目录 README](../../README.md)

基于 React 19 + TypeScript + Zustand + Vite 构建，同一套构建产物同时服务于 Electron 桌面端与手机/平板浏览器 H5 值守端。

## 顶层目录

| 目录 / 文件 | 说明 |
|---|---|
| [`App.tsx`](./App.tsx) / [`main.tsx`](./main.tsx) | 桌面端主界面与浏览器/Electron 双模式启动入口 |
| [`api/`](./api/) | HTTP 客户端、可续传 WebSocket 客户端（含 `ws-ticket`）与事件分发器 |
| [`stores/`](./stores/) | Zustand 状态库（会话、团队、计划、Swarm、技能、定时任务、IM、终端） |
| [`hooks/`](./hooks/) | 主题同步（浅色/深色/跟随系统）与供应商/设置管理 Hook |
| [`lib/`](./lib/) | 移动端运行时引导、终端主题配置、客户端诊断采集与自愈 |
| [`components/`](./components/) | 通用基础组件、矢量图标、品牌图标、分栏容器与图片灯箱 |
| [`types/`](./types/) / [`utils/`](./utils/) | 共享前端类型与剪贴板等工具函数 |
| [`features/`](./features/) | 按业务域划分的功能模块（见下表） |

## `features/` 功能模块

| 模块 | 说明 |
|---|---|
| [`features/chat/`](./features/chat/) | 对话流、富输入（`/` 与 `@` 补全）、内嵌子代理卡片/抽屉、轮次撤销回退、Minimap |
| [`features/mobile/`](./features/mobile/) | 手机单栈/平板分栏值守壳层、局域网/公网配对门控、拇指区审批 Dock、新建任务 |
| [`features/scheduled/`](./features/scheduled/) | 定时任务列表、创建编辑与执行日志 |
| [`features/settings/`](./features/settings/) | 模型、安全与权限、终端与 CLI、手机连接、IM、MCP、插件、记忆、语音、诊断等设置页 |
| [`features/sidebar/`](./features/sidebar/) | 项目与会话侧栏、分组筛选与拖拽排序 |
| [`features/swarm/`](./features/swarm/) | Swarm 概览、留言板、成员页、蜂巢关系图（Hive / Mentions）、回放与 GIF 导出 |
| [`features/teams/`](./features/teams/) | 团队任务看板、通信流与计划审批卡片 |
| [`features/terminal/`](./features/terminal/) | 基于 `xterm.js` 的宿主机交互终端停靠区（底部 / 右侧切换） |
| [`features/voiceInput/`](./features/voiceInput/) | 麦克风录音与语音转写输入组件 |
| [`features/workspace/`](./features/workspace/) | 文件树、多格式内置预览（代码/图片/PDF/Markdown/HTML）、浏览器预览与轨迹视图 |
