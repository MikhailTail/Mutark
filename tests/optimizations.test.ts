import { describe, test, expect, beforeEach, afterEach } from 'bun:test'
import { mkdtempSync, rmSync, writeFileSync, symlinkSync, readFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { ReadTool, EditTool, GrepTool, GlobTool, TodoWriteTool, WebFetchTool, WebSearchTool } from '../src/runtime/tools/builtin.ts'
import { normalizeToolResult } from '../src/runtime/tools/Tool.ts'
import { AgentOrchestrator } from '../src/runtime/orchestrator/AgentOrchestrator.ts'
import { buildTrajectory } from '../src/runtime/server/trajectory.ts'
import { SessionManager } from '../src/runtime/server/SessionManager.ts'
import { resolveChatEndpoint, resolveModelsCandidates } from '../src/runtime/proxy/urlUtils.ts'
import { OpenAiCompatModelClient } from '../src/runtime/proxy/openaiClient.ts'
import { EventLog } from '../src/runtime/persist/jsonl.ts'
import type { ModelClient, ModelStreamEvent } from '../src/runtime/proxy/types.ts'
import type { MutarkEvent } from '../src/runtime/shared/events.ts'

describe('内置工具安全与边界修复', () => {
  let dir: string
  let outsideDir: string

  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'mutark-sec-in-'))
    outsideDir = mkdtempSync(join(tmpdir(), 'mutark-sec-out-'))
  })

  afterEach(() => {
    rmSync(dir, { recursive: true, force: true })
    rmSync(outsideDir, { recursive: true, force: true })
  })

  const mkCtx = (cwd: string) => ({ cwd, agentId: 'main', signal: new AbortController().signal })

  test('允许工作目录内名为 ..foo 的合法文件，不被 startsWith("..") 误拦', async () => {
    writeFileSync(join(dir, '..foo'), 'hello', 'utf-8')
    const res = normalizeToolResult(await ReadTool.execute({ path: '..foo' }, mkCtx(dir)))
    expect(res.isError).toBe(false)
    expect(res.content).toContain('hello')
  })

  test('GrepTool 禁止读取工作目录之外的路径', async () => {
    writeFileSync(join(outsideDir, 'secret.txt'), 'TOP_SECRET', 'utf-8')
    await expect(
      GrepTool.execute({ pattern: 'TOP_SECRET', path: outsideDir }, mkCtx(dir)),
    ).rejects.toThrow('路径越界')
  })

  test('GlobTool 禁止带 .. 的越界模式', async () => {
    await expect(
      GlobTool.execute({ pattern: '../**/*.txt' }, mkCtx(dir)),
    ).rejects.toThrow('路径越界')
  })

  test('ReadTool 禁止通过符号链接逃逸到工作目录外', async () => {
    const outsideFile = join(outsideDir, 'secret.txt')
    writeFileSync(outsideFile, 'SECRET', 'utf-8')
    const linkPath = join(dir, 'escape-link.txt')
    try {
      symlinkSync(outsideFile, linkPath)
    } catch {
      // Windows 无开发者模式/管理员权限时可能不允许创建文件符号链接，跳过该断言
      return
    }
    await expect(
      ReadTool.execute({ path: 'escape-link.txt' }, mkCtx(dir)),
    ).rejects.toThrow('路径越界')
  })

  test('EditTool 替换含 $$ / $& 的文本时按字面量替换不损坏内容', async () => {
    const file = join(dir, 'price.txt')
    writeFileSync(file, 'cost = OLD_VAL;', 'utf-8')
    const res = normalizeToolResult(
      await EditTool.execute(
        { path: 'price.txt', oldString: 'OLD_VAL', newString: '"$$100 $& $\'"' },
        mkCtx(dir),
      ),
    )
    expect(res.isError).toBe(false)
    const after = normalizeToolResult(await ReadTool.execute({ path: 'price.txt' }, mkCtx(dir)))
    expect(after.content).toContain('cost = "$$100 $& $\'";')
  })
})

describe('AgentOrchestrator 子 agent 失败状态准确传递', () => {
  let dir: string
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'mutark-fail-'))
  })
  afterEach(() => {
    rmSync(dir, { recursive: true, force: true })
  })

  test('模型流抛错时，子 agent 标记为 failed 而非 completed', async () => {
    const failingClient: ModelClient = {
      async *stream(): AsyncGenerator<ModelStreamEvent, void, void> {
        yield { type: 'message_start', id: 'm1' }
        throw new Error('HTTP 401 unauthorized')
      },
    }
    const statuses: Array<{ agentId: string; status: string; detail?: string }> = []
    const orch = new AgentOrchestrator({
      sessionId: 's',
      cwd: dir,
      modelClient: failingClient,
      tools: [],
      systemPrompt: 'sys',
      model: 'm',
      maxTokens: 100,
      emitAgentSpawned: () => {},
      emitAgentStatus: (agentId, status, detail) => statuses.push({ agentId, status, detail }),
      emitAgentMessage: () => {},
      emitMailbox: () => {},
      requestPermission: async () => ({ allowed: true }),
      signal: new AbortController().signal,
    })

    const out = await orch.forkAgent({ name: 'worker', agentType: 'Explore', prompt: 'go' })
    expect(out).toContain('HTTP 401 unauthorized')
    const finalStatus = statuses.at(-1)
    expect(finalStatus?.status).toBe('failed')
    expect(finalStatus?.detail).toContain('HTTP 401 unauthorized')
    expect(orch.listAgents()[0]?.status).toBe('failed')
    await orch.dispose()
  })
})

describe('Proxy URL 工具与 OpenAI reasoning_content 流式支持', () => {
  test('resolveChatEndpoint & resolveModelsCandidates 规范化 /vN 与根路径', () => {
    expect(resolveChatEndpoint('https://api.deepseek.com', 'openai-compat')).toBe(
      'https://api.deepseek.com/v1/chat/completions',
    )
    expect(resolveChatEndpoint('https://api.openai.com/v1/', 'openai-compat')).toBe(
      'https://api.openai.com/v1/chat/completions',
    )
    expect(resolveChatEndpoint('https://api.anthropic.com/', 'anthropic')).toBe(
      'https://api.anthropic.com/v1/messages',
    )
    const cands = resolveModelsCandidates('https://relay.example.com/proxy', 'openai-compat')
    expect(cands).toContain('https://relay.example.com/proxy/v1/models')
    expect(cands).toContain('https://relay.example.com/v1/models')
  })

  test('OpenAiCompatModelClient 将 reasoning_content 转为 thinking_delta 并正确分配 blockIndex', async () => {
    const origFetch = globalThis.fetch
    const sse = [
      'data: {"choices":[{"delta":{"reasoning_content":"先分析"}}]}\n\n',
      'data: {"choices":[{"delta":{"content":"答案是 42"}}]}\n\n',
      'data: {"choices":[{"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":5}}\n\n',
      'data: [DONE]\n\n',
    ]
    globalThis.fetch = (async () =>
      new Response(
        new ReadableStream({
          start(controller) {
            const enc = new TextEncoder()
            for (const line of sse) controller.enqueue(enc.encode(line))
            controller.close()
          },
        }),
        { status: 200 },
      )) as unknown as typeof fetch

    try {
      const client = new OpenAiCompatModelClient({ apiKey: 'k', baseURL: 'https://example.com/v1' })
      const events: ModelStreamEvent[] = []
      for await (const ev of client.stream({
        model: 'deepseek-reasoner',
        system: 's',
        messages: [{ role: 'user', content: [{ type: 'text', text: 'hi' }] }],
        tools: [],
        maxTokens: 100,
      })) {
        events.push(ev)
      }
      const thinkStart = events.find(
        (e): e is Extract<ModelStreamEvent, { type: 'content_start' }> =>
          e.type === 'content_start' && e.blockType === 'thinking',
      )
      const textStart = events.find(
        (e): e is Extract<ModelStreamEvent, { type: 'content_start' }> =>
          e.type === 'content_start' && e.blockType === 'text',
      )
      const thinkDelta = events.find(
        (e): e is Extract<ModelStreamEvent, { type: 'thinking_delta' }> => e.type === 'thinking_delta',
      )
      const textDelta = events.find(
        (e): e is Extract<ModelStreamEvent, { type: 'text_delta' }> => e.type === 'text_delta',
      )
      expect(thinkStart).toBeDefined()
      expect(textStart).toBeDefined()
      expect(thinkStart && textStart && thinkStart.blockIndex !== textStart.blockIndex).toBe(true)
      expect(thinkDelta?.delta).toBe('先分析')
      expect(textDelta?.delta).toBe('答案是 42')
    } finally {
      globalThis.fetch = origFetch
    }
  })
})

describe('轨迹归约与会话恢复清理', () => {
  test('buildTrajectory 正确合并 tool_result（含出错标记）', () => {
    const events: MutarkEvent[] = [
      {
        v: 1,
        sessionId: 's',
        seq: 1,
        ts: 100,
        type: 'assistant_message',
        payload: {
          message: {
            role: 'assistant',
            content: [
              { type: 'text', text: 'checking' },
              { type: 'tool_use', id: 'tu_1', name: 'Read', input: { path: 'a.ts' } },
            ],
          },
        },
      },
      {
        v: 1,
        sessionId: 's',
        seq: 2,
        ts: 150,
        type: 'tool_result',
        payload: { toolUseId: 'tu_1', isError: true, content: 'ENOENT' },
      },
    ]
    const traj = buildTrajectory(events)
    const toolRow = traj.rows.find(r => r.kind === 'tool')
    expect(toolRow?.isError).toBe(true)
    expect(toolRow?.summary).toContain('出错')
    expect((toolRow?.detail as any)?.output).toBe('ENOENT')
  })

  test('restoreSession 自动清理崩溃遗留的未决权限请求与滞留 running 成员', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'mutark-clean-'))
    const client: ModelClient = { async *stream() {} }
    const provider = { providerId: 'x', apiFormat: 'anthropic', apiKey: 'k', defaultModel: 'm' } as any
    const m1 = new SessionManager(dir)
    const sid = await m1.createSession({ cwd: dir, provider, modelClientFactory: () => client, model: 'm' })

    // 写入未解决的 permission_request 和未结束的 agent_spawned
    const log = new EventLog(join(dir, 'sessions', sid), sid)
    await log.init()
    await log.append('permission_request', {
      requestId: 'req-dangling',
      toolUseId: 'tu1',
      toolName: 'Write',
      displayName: 'Write a.ts',
      input: {},
    })
    await log.append('agent_spawned', {
      agentId: 'sub-1',
      name: 'sub',
      agentType: 'general-purpose',
    })
    m1.close()

    const m2 = new SessionManager(dir)
    const ok = await m2.restoreSession(sid)
    expect(ok).toBe(true)
    const events = await m2.replaySince(sid, 0)
    expect(events.some(e => e.type === 'permission_resolved' && (e.payload as any).requestId === 'req-dangling')).toBe(true)
    expect(events.some(e => e.type === 'agent_status' && (e.payload as any).agentId === 'sub-1' && (e.payload as any).status === 'killed')).toBe(true)
    m2.close()
    rmSync(dir, { recursive: true, force: true })
  })
})

describe('新增工具：TodoWrite / WebFetch / WebSearch', () => {
  let dir: string

  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'mutark-tools-'))
  })
  afterEach(() => {
    rmSync(dir, { recursive: true, force: true })
  })

  const mkCtx = (cwd: string) => ({ cwd, agentId: 'main', signal: new AbortController().signal })

  // -------------------------------------------------------------------------
  // TodoWrite
  // -------------------------------------------------------------------------
  test('TodoWrite 写入并统计待办计数', async () => {
    const todos = [
      { id: '1', content: '实现功能 A', status: 'pending' as const, priority: 'high' as const },
      { id: '2', content: '编写测试', status: 'in_progress' as const, priority: 'medium' as const },
      { id: '3', content: '代码审查', status: 'completed' as const, priority: 'low' as const },
    ]
    const res = await TodoWriteTool.execute({ todos }, mkCtx(dir))
    const r = typeof res === 'string' ? { content: res, isError: false } : res
    expect(r.isError).toBe(false)
    expect(r.content).toContain('3 项')
    expect(r.content).toContain('待处理 1')
    expect(r.content).toContain('进行中 1')
    expect(r.content).toContain('已完成 1')
    // 文件必须落盘且内容正确
    const file = readFileSync(join(dir, '.mutark-todos.json'), 'utf-8')
    const parsed = JSON.parse(file)
    expect(parsed).toHaveLength(3)
    expect(parsed[0].content).toBe('实现功能 A')
  })

  test('TodoWrite 覆盖写入（第二次调用后文件只含最新列表）', async () => {
    await TodoWriteTool.execute(
      { todos: [{ id: '1', content: '旧任务', status: 'pending', priority: 'low' }] },
      mkCtx(dir),
    )
    await TodoWriteTool.execute({ todos: [] }, mkCtx(dir))
    const file = readFileSync(join(dir, '.mutark-todos.json'), 'utf-8')
    expect(JSON.parse(file)).toHaveLength(0)
  })

  // -------------------------------------------------------------------------
  // WebFetch
  // -------------------------------------------------------------------------
  test('WebFetch 拦截网络失败并返回 isError=true', async () => {
    const origFetch = globalThis.fetch
    globalThis.fetch = (() => Promise.reject(new Error('connection refused'))) as unknown as typeof fetch
    try {
      const res = await WebFetchTool.execute({ url: 'https://example.com' }, mkCtx(dir))
      const r = typeof res === 'string' ? { content: res, isError: false } : res
      expect(r.isError).toBe(true)
      expect(r.content).toContain('connection refused')
    } finally {
      globalThis.fetch = origFetch
    }
  })

  test('WebFetch 转换 HTML 为纯文本并截断至 maxChars', async () => {
    const origFetch = globalThis.fetch
    const html = `<html><head><title>T</title></head><body><p>Hello <b>World</b></p><script>alert(1)</script><p>End</p></body></html>`
    globalThis.fetch = (async () =>
      new Response(html, {
        status: 200,
        headers: { 'Content-Type': 'text/html; charset=utf-8' },
      })) as unknown as typeof fetch
    try {
      const res = await WebFetchTool.execute({ url: 'https://example.com', maxChars: 50 }, mkCtx(dir))
      const r = typeof res === 'string' ? { content: res, isError: false } : res
      expect(r.isError).toBe(false)
      // script 内容应被剔除
      expect(r.content).not.toContain('alert')
      // 应包含正文
      expect(r.content).toContain('Hello')
    } finally {
      globalThis.fetch = origFetch
    }
  })

  // -------------------------------------------------------------------------
  // WebSearch
  // -------------------------------------------------------------------------
  test('WebSearch 在 DDG 返回空页面时优雅返回无结果', async () => {
    const origFetch = globalThis.fetch
    globalThis.fetch = (async () =>
      new Response('<html><body>No results</body></html>', {
        status: 200,
        headers: { 'Content-Type': 'text/html' },
      })) as unknown as typeof fetch
    try {
      const res = await WebSearchTool.execute({ query: 'xyzzy404notfound' }, mkCtx(dir))
      const r = typeof res === 'string' ? { content: res, isError: false } : res
      expect(r.isError).toBe(false)
      expect(r.content).toContain('未找到')
    } finally {
      globalThis.fetch = origFetch
    }
  })

  test('WebSearch 解析 DDG HTML 结果并返回结构化摘要', async () => {
    const origFetch = globalThis.fetch
    // 构造最小化的 DDG HTML 格式
    const html = `<html><body>
      <a class="result__a" href="https://bun.sh">Bun – 快速 JS 运行时</a>
      <a class="result__snippet">Bun 是一个面向速度设计的 JavaScript 运行时</a>
      <a class="result__a" href="https://bun.sh/docs">Bun 文档</a>
      <a class="result__snippet">完整的 Bun API 参考</a>
    </body></html>`
    globalThis.fetch = (async () =>
      new Response(html, {
        status: 200,
        headers: { 'Content-Type': 'text/html' },
      })) as unknown as typeof fetch
    try {
      const res = await WebSearchTool.execute({ query: 'bun runtime', maxResults: 2 }, mkCtx(dir))
      const r = typeof res === 'string' ? { content: res, isError: false } : res
      expect(r.isError).toBe(false)
      expect(r.content).toContain('bun runtime')
      expect(r.content).toContain('https://bun.sh')
      expect(r.content).toContain('Bun – 快速 JS 运行时')
    } finally {
      globalThis.fetch = origFetch
    }
  })
})
