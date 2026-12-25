/**
 * Low (L1–L6) 回归测试与补充覆盖：
 *   - L1: permissionMode 白名单校验、畸形 URL 编码防 500、computerApi test-screenshot 开关校验
 *   - L2: UserInputQueue retired 上界裁剪、空闲直消、损坏队列文件不阻断 SessionRunner 恢复
 *   - L3: FilePreview resolveDocLink 跨平台 POSIX 分隔符、SessionRunner 自定义 baseDir 上传目录
 *   - L4: 内置 Agent 提示词清理旧 Claude Code 路径/命令残留
 *   - L5: shouldSkipContextProbe 在测试环境拦截公网探测并放行本机回环 mock 服务
 *   - L6: connectors.ts 全生命周期（prepare / configure / authenticate OAuth 护栏 / remove）
 */

import { describe, test, expect } from 'bun:test'
import { mkdtempSync, mkdirSync, writeFileSync, existsSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { isPermissionMode } from '../src/runtime/permissions/mode.js'
import { handleComputerUseHttp } from '../src/runtime/server/computerApi.js'
import { saveComputerUseConfig } from '../src/runtime/computer/config.js'
import { startServer } from '../src/runtime/server/index.js'
import { UserInputQueue } from '../src/runtime/loop/UserInputQueue.js'
import { SessionRunner } from '../src/runtime/loop/SessionRunner.js'
import { EventLog } from '../src/runtime/persist/jsonl.js'
import { shouldSkipContextProbe } from '../src/runtime/server/SessionManager.js'
import { getBuiltinAgent } from '../src/runtime/agents/builtin.js'
import { resolveDocLink } from '../desktop/src/features/workspace/htmlPreviewSecurity'
import {
  listConnectors,
  prepareConnector,
  configureConnector,
  authenticateConnector,
  removeConnector,
} from '../src/runtime/plugins/connectors.js'
import type { ModelClient } from '../src/runtime/proxy/types.js'

describe('L1: 输入校验与 test-screenshot 开关护栏', () => {
  test('isPermissionMode 严格按白名单校验', () => {
    expect(isPermissionMode('default')).toBe(true)
    expect(isPermissionMode('plan')).toBe(true)
    expect(isPermissionMode('acceptEdits')).toBe(true)
    expect(isPermissionMode('bypassPermissions')).toBe(true)
    expect(isPermissionMode('dontAsk')).toBe(true)
    expect(isPermissionMode('root')).toBe(false)
    expect(isPermissionMode('')).toBe(false)
    expect(isPermissionMode(null)).toBe(false)
  })

  test('REST 端点拦截非法 permissionMode 与畸形 % 路径编码（不抛 500 URIError）', async () => {
    const srv = startServer({ token: 'tok-l1', allowedOrigins: ['http://127.0.0.1:5173'] })
    try {
      const base = `http://127.0.0.1:${srv.port}`
      const badMode = await fetch(`${base}/api/sessions`, {
        method: 'POST',
        headers: { 'content-type': 'application/json', authorization: 'Bearer tok-l1' },
        body: JSON.stringify({
          cwd: process.cwd(),
          provider: { providerId: 'custom', apiFormat: 'anthropic', apiKey: 'k', defaultModel: 'm' },
          permissionMode: 'godMode',
        }),
      })
      expect(badMode.status).toBe(400)

      // 畸形 %E0%A4%A 编码在 fork / swarm / scheduled 上均返回 400 而非 500
      const badFork = await fetch(`${base}/api/sessions/%E0%A4%A/fork`, {
        method: 'POST',
        headers: { authorization: 'Bearer tok-l1' },
      })
      expect(badFork.status).toBe(400)

      const badSched = await fetch(`${base}/api/scheduled-tasks`, {
        method: 'POST',
        headers: { 'content-type': 'application/json', authorization: 'Bearer tok-l1' },
        body: JSON.stringify({ name: 't', prompt: 'p', cron: '* * * * *', cwd: '.', permissionMode: 'invalid' }),
      })
      expect(badSched.status).toBe(400)
    } finally {
      srv.stop(true)
    }
  })

  test('computerApi test-screenshot 在未启用或禁截屏时返回 403', async () => {
    const origHome = process.env.USERPROFILE
    const origUnixHome = process.env.HOME
    const tempHome = mkdtempSync(join(tmpdir(), 'mutark-l1-comp-'))
    try {
      saveComputerUseConfig({ enabled: false, allowScreenshot: false }, tempHome)
      process.env.USERPROFILE = tempHome
      process.env.HOME = tempHome
      const url = new URL('http://127.0.0.1/api/computer-use/test-screenshot')
      const res1 = await handleComputerUseHttp(new Request(url, { method: 'POST' }), url, {})
      expect(res1?.status).toBe(403)

      saveComputerUseConfig({ enabled: true, allowScreenshot: false }, tempHome)
      const res2 = await handleComputerUseHttp(new Request(url, { method: 'POST' }), url, {})
      expect(res2?.status).toBe(403)
    } finally {
      if (origHome !== undefined) process.env.USERPROFILE = origHome
      if (origUnixHome !== undefined) process.env.HOME = origUnixHome
      rmSync(tempHome, { recursive: true, force: true })
    }
  })
})

describe('L2: UserInputQueue retired 上界裁剪、空闲直消与损坏容错', () => {
  test('retired 超过上限自动 FIFO 淘汰不无界增长', () => {
    const q = new UserInputQueue()
    for (let i = 0; i < 1200; i++) {
      expect(q.consumeDirect({ id: `m-${i}`, text: `hello ${i}` })).toBe(true)
    }
    expect(q.retiredCount).toBeLessThanOrEqual(1000)
    // 最近消费的 ID 依然防重
    expect(q.consumeDirect({ id: 'm-1199', text: 'dup' })).toBe(false)
  })

  test('pending-inputs.json 损坏时保留原文件且不阻断 SessionRunner 构造与恢复', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'mutark-l2-'))
    try {
      const sessDir = join(dir, 'sessions', 's-corrupt')
      mkdirSync(sessDir, { recursive: true })
      const queueFile = join(sessDir, 'pending-inputs.json')
      writeFileSync(queueFile, '{broken-queue-json', 'utf8')
      const log = new EventLog(sessDir, 's-corrupt')
      await log.init()
      const fakeClient: ModelClient = {
        async *stream() {
          yield { type: 'text_delta', blockIndex: 0, delta: 'ok' }
          yield { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } }
        },
      }
      const runner = new SessionRunner({
        sessionId: 's-corrupt',
        baseDir: dir,
        cwd: dir,
        modelClient: fakeClient,
        tools: [],
        toolSpec: {},
        systemPrompt: '',
        model: 'm',
        maxTokens: 100,
        contextWindow: 10000,
        eventLog: log,
        onEvent: () => {},
      })
      await runner.restore()
      // 损坏原文件仍被保留未覆盖
      expect(existsSync(queueFile)).toBe(true)
      await runner.sendUserMessage('hello after corrupt queue')
      await runner.shutdown()
    } finally {
      rmSync(dir, { recursive: true, force: true })
    }
  })
})

describe('L3 & L4 & L5: 跨平台链接、提示词对齐与离线探测隔离', () => {
  test('L3: resolveDocLink 统一使用 POSIX / 分隔符（跨平台兼容）', () => {
    expect(resolveDocLink('./guide.md#sec', 'docs\\api\\index.md')).toBe('docs/api/guide.md')
    expect(resolveDocLink('../README.md?v=1', 'docs/api/index.md')).toBe('docs/README.md')
    expect(resolveDocLink('https://example.com', 'docs/index.md')).toBeNull()
    expect(resolveDocLink('#anchor', 'docs/index.md')).toBeNull()
  })

  test('L4: 内置 Agent 提示词不再含 ~/.claude/settings.json 或 /feedback 残留', () => {
    const statusline = getBuiltinAgent('statusline-setup')!
    expect(statusline.systemPrompt).not.toContain('~/.claude/settings.json')
    expect(statusline.systemPrompt).toContain('~/.mutark/settings.json')
    const guide = getBuiltinAgent('claude-code-guide')!
    expect(guide.systemPrompt).not.toContain('/feedback')
  })

  test('L5: 测试环境跳过公网上下文探测，放行本机回环 mock 服务', () => {
    expect(shouldSkipContextProbe(undefined, {}, ['bun', 'test'])).toBe(true)
    expect(shouldSkipContextProbe('https://api.anthropic.com', {}, ['bun', 'test'])).toBe(true)
    expect(shouldSkipContextProbe('http://127.0.0.1:43210/v1', {}, ['bun', 'test'])).toBe(false)
    expect(shouldSkipContextProbe('http://localhost:43210/v1', {}, ['bun', 'test'])).toBe(false)
    expect(shouldSkipContextProbe(undefined, { NODE_ENV: 'production' }, ['bun', 'run', 'index.ts'])).toBe(false)
  })
})

describe('L6: connectors.ts 连接器完整生命周期回归测试', () => {
  test('prepare → configure → list → remove 与纯 OAuth 连接器护栏', () => {
    const home = mkdtempSync(join(tmpdir(), 'mutark-l6-conn-'))
    try {
      const catalog = listConnectors({ homeDir: home })
      expect(catalog.length).toBeGreaterThan(0)

      // 找一个支持 API Key 的 MCP 连接器测试完整配置与清理
      const apiKeyConn = catalog.find(c => c.transport === 'mcp' && c.supportsApiKey && c.endpoint)
      expect(apiKeyConn).toBeDefined()
      if (apiKeyConn) {
        const prep = prepareConnector(apiKeyConn.id, { homeDir: home })
        expect(prep.pluginName).toBe(apiKeyConn.id)
        const cfg = configureConnector(apiKeyConn.id, { homeDir: home, apiKey: 'test-key-123' })
        expect(cfg.runtimeState).toBe('enabled')
        const afterCfg = listConnectors({ homeDir: home }).find(c => c.id === apiKeyConn.id)!
        expect(afterCfg.installed).toBe(true)
        expect(afterCfg.mcpConfigured).toBe(true)
        removeConnector(apiKeyConn.id, { homeDir: home })
        const afterRm = listConnectors({ homeDir: home }).find(c => c.id === apiKeyConn.id)!
        expect(afterRm.installed).toBe(false)
        expect(afterRm.mcpConfigured).toBe(false)
      }

      // 找一个纯 OAuth（无 apiKey 备选）的 MCP 连接器验证不再静默空壳启用
      const oauthOnly = catalog.find(c => c.transport === 'mcp' && c.supportsOAuth && !c.supportsApiKey)
      if (oauthOnly) {
        prepareConnector(oauthOnly.id, { homeDir: home })
        expect(() => authenticateConnector(oauthOnly.id, { homeDir: home })).toThrow(/OAuth/)
        removeConnector(oauthOnly.id, { homeDir: home })
      }
    } finally {
      rmSync(home, { recursive: true, force: true })
    }
  })
})
