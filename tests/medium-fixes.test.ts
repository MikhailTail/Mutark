/**
 * Medium (M1–M16) 回归测试覆盖
 */

import { describe, test, expect } from 'bun:test'
import { mkdtempSync, mkdirSync, writeFileSync, existsSync, readdirSync, rmSync, symlinkSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { z } from 'zod'
import { isCompiledRuntimeFailClosed, startServer } from '../src/runtime/server/index.js'
import { assertSafeWindowsShellArgs, parseJsonOrSse } from '../src/runtime/mcp/manager.js'
import { OpenAiCompatModelClient } from '../src/runtime/proxy/openaiClient.js'
import { sanitizeMessagesForAnthropic, thinkingConfig } from '../src/runtime/proxy/anthropicClient.js'
import { runAgentTurn } from '../src/runtime/loop/AgentStateMachine.js'
import { planStages } from '../src/runtime/tools/orchestrator.js'
import { AskUserQuestionTool } from '../src/runtime/tools/askUser.js'
import { ExitPlanModeTool } from '../src/runtime/tools/planMode.js'
import type { Tool } from '../src/runtime/tools/Tool.js'
import { SessionRunner } from '../src/runtime/loop/SessionRunner.js'
import { EventLog } from '../src/runtime/persist/jsonl.js'
import { readJsonSafeSync, writeJsonAtomicSync } from '../src/runtime/persist/atomic.js'
import { IndexDb } from '../src/runtime/persist/sqlite.js'
import { expandSkillBody, stripSkillFrontmatter } from '../src/runtime/tools/skill.js'
import { loadPluginSkillSettings, setPluginSkillEnabled, installFromDir } from '../src/runtime/plugins/registry.js'
import { addMemory, searchMemories } from '../src/runtime/memory/store.js'
import { inspectWavDuration } from '../src/runtime/voice/service.js'
import { safeResolve, readTree } from '../src/runtime/server/fsApi.js'
import { ReadTool, TodoWriteTool } from '../src/runtime/tools/builtin.js'
import { SessionManager } from '../src/runtime/server/SessionManager.js'
import { SwarmManager } from '../src/runtime/swarm/SwarmManager.js'
import { AgentOrchestrator } from '../src/runtime/orchestrator/AgentOrchestrator.js'
import { authJson, listSessions } from '../desktop/src/api/client'
import type { ModelClient, ModelStreamEvent } from '../src/runtime/proxy/types.js'

describe('M1: Runtime fail-closed 与安全启动', () => {
  test('打包态/强制鉴权模式缺 MUTARK_TOKEN 时 fail-closed', () => {
    expect(isCompiledRuntimeFailClosed('', { MUTARK_COMPILED_RUNTIME: '1' })).toBe(true)
    expect(isCompiledRuntimeFailClosed('secret', { MUTARK_COMPILED_RUNTIME: '1' })).toBe(false)
    expect(isCompiledRuntimeFailClosed('', { MUTARK_COMPILED_RUNTIME: '1', MUTARK_ALLOW_INSECURE_DEV: '1' })).toBe(false)
    expect(() => startServer({ requireAuth: true })).toThrow(/MUTARK_TOKEN/)
  })
})

describe('M2: MCP shell 参数校验与 SSE ID 匹配', () => {
  test('assertSafeWindowsShellArgs 拦截 cmd 元字符', () => {
    expect(() => assertSafeWindowsShellArgs('npx', ['-y', 'pkg&calc'])).toThrow(/元字符/)
    expect(() => assertSafeWindowsShellArgs('npx', ['-y', 'pkg|whoami'])).toThrow(/元字符/)
    expect(() => assertSafeWindowsShellArgs('npx', ['-y', '@scope/pkg'])).not.toThrow()
  })

  test('parseJsonOrSse 按 expectedId 匹配对应 JSON-RPC 响应，跳过通知与其他 ID', () => {
    const sse = [
      'event: message',
      'data: {"jsonrpc":"2.0","method":"notifications/progress","params":{"p":1}}',
      'data: {"jsonrpc":"2.0","id":2,"result":{"ok":true}}',
      'data: {"jsonrpc":"2.0","id":99,"result":{"wrong":true}}',
    ].join('\n')
    const matched = parseJsonOrSse(sse, 2)
    expect(matched).toEqual({ jsonrpc: '2.0', id: 2, result: { ok: true } })
    expect(parseJsonOrSse(sse, 7)).toBeNull()
  })
})

describe('M3: OpenAI SSE 异常、省略 index 工具调用、前缀工具名与非法 JSON', () => {
  test('SSE 内嵌 error 抛错而非空白回复；无 index 工具调用合并且重复前缀名不丢字；非对象 JSON 标 __parseError', async () => {
    const origFetch = globalThis.fetch
    try {
      // 1) HTTP 200 内嵌 error 必须抛错
      globalThis.fetch = (async () =>
        new Response('data: {"error":{"message":"upstream quota exceeded"}}\n\n', { status: 200 })) as unknown as typeof fetch
      const client = new OpenAiCompatModelClient({ apiKey: 'k', baseURL: 'http://127.0.0.1:9999/v1' })
      const runErr = async () => {
        for await (const _ of client.stream({ model: 'm', system: '', messages: [], tools: [], maxTokens: 100 })) {
          /* consume */
        }
      }
      await expect(runErr()).rejects.toThrow(/upstream quota exceeded/)

      // 2) 省略 tc.index + 前缀碰撞工具名（get_get）+ 数组 JSON
      const ssePayload = [
        'data: {"choices":[{"delta":{"tool_calls":[{"id":"c1","function":{"name":"get_","arguments":"["}}]}}]}',
        'data: {"choices":[{"delta":{"tool_calls":[{"function":{"name":"get","arguments":"1,2]"}}]}}]}',
        'data: [DONE]',
      ].join('\n')
      globalThis.fetch = (async () => new Response(ssePayload, { status: 200 })) as unknown as typeof fetch
      const events: ModelStreamEvent[] = []
      for await (const ev of client.stream({ model: 'm', system: '', messages: [], tools: [], maxTokens: 100 })) {
        events.push(ev)
      }
      const complete = events.filter(
        (e): e is Extract<ModelStreamEvent, { type: 'tool_use_complete' }> => e.type === 'tool_use_complete',
      )
      expect(complete.length).toBe(1)
      expect(complete[0]!.name).toBe('get_get')
      expect(complete[0]!.input.__parseError).toBe(true)
    } finally {
      globalThis.fetch = origFetch
    }
  })
})

describe('M4: Anthropic thinking 清洗、模型正则与签名累加/redacted_thinking', () => {
  test('sanitizeMessagesForAnthropic 剥离无签名 thinking 保留带签名与 redacted_thinking', () => {
    const cleaned = sanitizeMessagesForAnthropic([
      {
        role: 'assistant',
        content: [
          { type: 'thinking', thinking: 'openai reasoning without sig' },
          { type: 'thinking', thinking: 'anthropic signed', signature: 'sig-abc' },
          { type: 'redacted_thinking', data: 'opaque' },
          { type: 'text', text: 'hello' },
        ],
      },
    ])
    const blocks = cleaned[0]!.content as Array<{ type: string }>
    expect(blocks.map(b => b.type)).toEqual(['thinking', 'redacted_thinking', 'text'])
  })

  test('thinkingConfig 拒绝 Claude 3/3.5 旧模型，放行 3.7+/4.x', () => {
    expect(thinkingConfig('claude-3-5-sonnet-20241022', 2, 16000)).toBeUndefined()
    expect(thinkingConfig('claude-3-opus-20240229', 2, 16000)).toBeUndefined()
    expect(thinkingConfig('claude-3-haiku-20240307', 2, 16000)).toBeUndefined()
    expect(thinkingConfig('claude-3-7-sonnet-20250219', 2, 16000)?.type).toBe('enabled')
    expect(thinkingConfig('claude-sonnet-4-20250514', 2, 16000)?.type).toBe('enabled')
  })

  test('AgentStateMachine 累加多段 signature_delta 并保留 redacted_thinking', async () => {
    const fakeClient: ModelClient = {
      async *stream() {
        yield { type: 'content_start', blockIndex: 0, blockType: 'thinking' }
        yield { type: 'thinking_delta', blockIndex: 0, delta: 'hmm' }
        yield { type: 'signature_delta', blockIndex: 0, signature: 'part1-' }
        yield { type: 'signature_delta', blockIndex: 0, signature: 'part2' }
        yield { type: 'redacted_thinking', blockIndex: 1, data: 'enc-blob' }
        yield { type: 'text_delta', blockIndex: 2, delta: 'done' }
        yield { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 10, outputTokens: 5 } }
      },
    }
    const appended: Array<{ role: string; content: unknown[] }> = []
    await runAgentTurn({
      modelClient: fakeClient,
      allTools: [],
      toolSpec: {},
      isSubAgent: false,
      cwd: process.cwd(),
      agentId: 'main',
      systemPrompt: '',
      model: 'claude-sonnet-4',
      maxTokens: 4096,
      getMessages: () => [{ role: 'user', content: [{ type: 'text', text: 'hi' }] }],
      appendMessages: m => appended.push(...(m as unknown as Array<{ role: string; content: unknown[] }>)),
      estimateTokens: () => 0,
      requestPermission: async () => ({ allowed: true }),
      emit: () => {},
      signal: new AbortController().signal,
    })
    const blocks = appended[0]!.content as Array<{ type: string; signature?: string; data?: string }>
    expect(blocks[0]).toMatchObject({ type: 'thinking', signature: 'part1-part2' })
    expect(blocks[1]).toMatchObject({ type: 'redacted_thinking', data: 'enc-blob' })
  })
})

describe('M5: planStages 串行化 isConcurrencySafe=false / isTerminal / AskUser / ExitPlan', () => {
  test('栅栏、终局与非并发安全只读工具必须独占 serial 阶段', () => {
    const readSafe: Tool = {
      name: 'Read',
      description: '',
      category: 'read',
      isReadOnly: true,
      inputSchema: z.object({}),
      execute: async () => 'ok',
    }
    const readUnsafe: Tool = {
      name: 'UnsafeRead',
      description: '',
      category: 'read',
      isReadOnly: true,
      isConcurrencySafe: false,
      inputSchema: z.object({}),
      execute: async () => 'ok',
    }
    const termRead: Tool = {
      name: 'WaitTool',
      description: '',
      category: 'read',
      isReadOnly: true,
      isTerminal: true,
      inputSchema: z.object({}),
      execute: async () => 'ok',
    }
    const map = new Map<string, Tool>([
      ['Read', readSafe],
      ['UnsafeRead', readUnsafe],
      ['WaitTool', termRead],
      ['AskUserQuestion', AskUserQuestionTool as Tool],
      ['ExitPlanMode', ExitPlanModeTool as Tool],
    ])
    const stages = planStages(
      [
        { toolUseId: '1', name: 'Read', input: {} },
        { toolUseId: '2', name: 'UnsafeRead', input: {} },
        { toolUseId: '3', name: 'AskUserQuestion', input: {} },
        { toolUseId: '4', name: 'ExitPlanMode', input: {} },
        { toolUseId: '5', name: 'WaitTool', input: {} },
        { toolUseId: '6', name: 'Read', input: {} },
      ],
      map,
      true,
    )
    expect(stages.map(s => s.kind)).toEqual(['read_batch', 'serial', 'serial', 'serial', 'serial', 'read_batch'])
  })
})

describe('M6: SessionRunner interrupt 补发 resolved 且 closed 后不再挂起', () => {
  test('interrupt 发射 ask_user_resolved；shutdown 后 requestPermission/requestAskUser 立刻返回拒绝', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'mutark-m6-'))
    try {
      const log = new EventLog(dir, 's-m6')
      await log.init()
      const emitted: string[] = []
      const fakeClient: ModelClient = {
        async *stream() {
          yield { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } }
        },
      }
      const runner = new SessionRunner({
        sessionId: 's-m6',
        cwd: dir,
        modelClient: fakeClient,
        tools: [],
        toolSpec: {},
        systemPrompt: '',
        model: 'm',
        maxTokens: 100,
        contextWindow: 10000,
        eventLog: log,
        onEvent: ev => emitted.push(ev.type),
      })

      const askP = runner.requestAskUser({ questions: [{ question: 'continue?' }] })
      runner.interrupt()
      const askRes = await askP
      expect(askRes.cancelled).toBe(true)
      await runner.shutdown()
      expect(emitted).toContain('ask_user_resolved')

      const latePerm = await runner.requestPermission({ toolName: 'Bash', displayName: 'Bash', input: {} })
      expect(latePerm.allowed).toBe(false)
      const lateAsk = await runner.requestAskUser({ questions: [{ question: 'late?' }] })
      expect(lateAsk.cancelled).toBe(true)
    } finally {
      rmSync(dir, { recursive: true, force: true })
    }
  })
})

describe('M7 & M8: AgentOrchestrator sendMessage 唤醒、Swarm wait 过滤与子 Agent Fork 历史重建', () => {
  test('AgentOrchestrator.sendMessage 解析成员名并自动唤醒空闲子 Agent', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'mutark-m7-'))
    let turns = 0
    const fakeClient: ModelClient = {
      async *stream() {
        turns++
        yield { type: 'text_delta', blockIndex: 0, delta: `turn-${turns}` }
        yield { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 10, outputTokens: 5 } }
      },
    }
    const orch = new AgentOrchestrator({
      sessionId: 's-m7',
      cwd: dir,
      modelClient: fakeClient,
      tools: [],
      systemPrompt: '',
      model: 'm',
      maxTokens: 100,
      emitAgentSpawned: () => {},
      emitAgentStatus: () => {},
      emitAgentMessage: () => {},
      emitMailbox: () => {},
      requestPermission: async () => ({ allowed: true }),
      signal: new AbortController().signal,
    })
    try {
      await orch.spawnSubAgent({ name: 'alice', agentType: 'Explore', prompt: 'hello', readOnly: true })
      expect(turns).toBe(1)
      // 按名字 'alice' 发送消息，应解析为 alice 的 agentId 并触发自动唤醒跑第 2 轮
      orch.sendMessage({ from: 'main', to: 'alice', summary: 'follow up', body: 'please check again' })
      await new Promise(r => setTimeout(r, 80))
      expect(turns).toBe(2)
    } finally {
      await orch.dispose()
      rmSync(dir, { recursive: true, force: true })
    }
  })

  test('SwarmManager.wait(mentionsOnly=true) 过滤已有无关帖，不会误唤醒空转', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'mutark-m8-sw-'))
    try {
      const log = new EventLog(dir, 's-sw')
      await log.init()
      const fakeClient: ModelClient = {
        async *stream() {
          yield { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } }
        },
      }
      const runner = new SessionRunner({
        sessionId: 's-sw',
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
      const swarm = await SwarmManager.load({
        sessionId: 's-sw',
        sessionDir: dir,
        cwd: dir,
        modelClient: fakeClient,
        coordinatorBaseTools: [],
        memberBaseTools: [],
        baseSystemPrompt: 'base',
        model: 'm',
        maxTokens: 100,
        contextWindow: 10000,
        runner,
        requestPermission: async () => ({ allowed: true }),
        signal: new AbortController().signal,
        emit: () => {},
      })
      try {
        await swarm.post('coordinator', 'hello unrelated chatter without mention')
        // mentionsOnly=true 应忽略无 @coordinator 的帖并返回 terminal: wait
        const res = await swarm.wait('coordinator', { since: 0, mentionsOnly: true })
        expect(res.posts.length).toBe(0)
        expect(res.terminal?.kind).toBe('wait')
      } finally {
        await swarm.dispose()
        await runner.shutdown()
      }
    } finally {
      rmSync(dir, { recursive: true, force: true })
    }
  })

  test('SessionManager.forkSession(agentId) 重建 tool_use 块并读取 tool_result.text', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'mutark-m8-fork-'))
    const mgr = new SessionManager(dir)
    try {
      const fakeClient: ModelClient = {
        async *stream() {
          yield { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } }
        },
      }
      const sid = await mgr.createSession({
        cwd: dir,
        provider: { providerId: 'custom', apiFormat: 'anthropic', apiKey: 'k', defaultModel: 'm' },
        modelClientFactory: () => fakeClient,
      })
      const log = new EventLog(join(dir, 'sessions', sid), sid)
      await log.init()
      await log.append('agent_message', { agentId: 'worker-1', kind: 'user', text: 'inspect file' })
      await log.append('agent_message', {
        agentId: 'worker-1',
        kind: 'tool_call',
        toolUseId: 'tu-1',
        toolName: 'Read',
        input: { path: 'a.txt' },
      })
      await log.append('agent_message', {
        agentId: 'worker-1',
        kind: 'tool_result',
        toolUseId: 'tu-1',
        text: 'file contents ok',
        isError: false,
      })

      const forked = await mgr.forkSession(sid, { agentId: 'worker-1' })
      const events = await mgr.replaySince(forked.sessionId, 0)
      const assistantWithTool = events.find(
        e =>
          e.type === 'assistant_message' &&
          Array.isArray((e.payload as { message?: { content?: Array<{ type: string }> } }).message?.content) &&
          (e.payload as { message: { content: Array<{ type: string }> } }).message.content.some(b => b.type === 'tool_use'),
      )
      const toolResult = events.find(e => e.type === 'tool_result')
      expect(assistantWithTool).toBeDefined()
      expect((toolResult?.payload as { content?: string })?.content).toBe('file contents ok')
    } finally {
      await mgr.shutdown()
      rmSync(dir, { recursive: true, force: true })
    }
  })
})

describe('M9: 原子写、损坏备份与 SQLite 级联删除', () => {
  test('readJsonSafeSync 对损坏 JSON 留存 .corrupt 备份；IndexDb.deleteSession 级联清理子表', () => {
    const dir = mkdtempSync(join(tmpdir(), 'mutark-m9-'))
    try {
      const f = join(dir, 'cfg.json')
      writeFileSync(f, '{broken json', 'utf8')
      const res = readJsonSafeSync(f)
      expect(res.ok).toBe(false)
      expect(readdirSync(dir).some(n => n.startsWith('cfg.json.corrupt.'))).toBe(true)

      writeJsonAtomicSync(f, { ok: true })
      const okRes = readJsonSafeSync<{ ok: boolean }>(f)
      expect(okRes.ok && okRes.data.ok).toBe(true)

      const db = new IndexDb(join(dir, 'index.sqlite'))
      try {
        const now = Date.now()
        db.upsertSession({ id: 's1', cwd: dir, title: 'T', createdAt: now, updatedAt: now, lastSeq: 1 })
        db.upsertTask({ taskId: 't1', sessionId: 's1', subject: 'sub', description: null, status: 'pending', ownerId: null, blockedBy: '[]', updatedAt: now })
        db.upsertAgent({ agentId: 'a1', sessionId: 's1', name: 'a', role: null, parentAgentId: null, teamName: null, worktree: null, planId: null, status: 'running', color: null, agentType: 'Explore', updatedAt: now })
        db.upsertPlan('p1', 's1', 'team', 1, 'review_pending', '{}')
        db.deleteSession('s1')
        expect(db.getSession('s1')).toBeNull()
        expect(db.listTasks('s1')).toEqual([])
        expect(db.listAgents('s1')).toEqual([])
        expect(db.listPlans('s1')).toEqual([])
      } finally {
        db.close()
      }
    } finally {
      rmSync(dir, { recursive: true, force: true })
    }
  })
})

describe('M10: 技能 BOM/单次展开、集中插件技能开关、坏包保护与记忆隔离', () => {
  test('expandSkillBody 剥离 BOM 且不受 $& / $1 二次替换篡改', () => {
    const raw = '\uFEFF---\nname: demo\n---\nRun with $ARGUMENTS and first=$1'
    const body = stripSkillFrontmatter(raw)
    const out = expandSkillBody(body, '$1 $$ $&')
    expect(out).toBe('Run with $1 $$ $& and first=$1')
  })

  test('setPluginSkillEnabled 写入用户目录而不污染插件目录；installFromDir 损坏源包不删旧版', () => {
    const home = mkdtempSync(join(tmpdir(), 'mutark-m10-'))
    try {
      const readonlyPluginDir = join(home, 'ro-plugin')
      mkdirSync(readonlyPluginDir, { recursive: true })
      setPluginSkillEnabled(readonlyPluginDir, 'sk-a', false, home)
      expect(existsSync(join(readonlyPluginDir, '.mutark-plugin-skills.json'))).toBe(false)
      expect(loadPluginSkillSettings(readonlyPluginDir, home).disabled).toEqual(['sk-a'])

      const goodSrc = join(home, 'good-src')
      mkdirSync(join(goodSrc, '.claude-plugin'), { recursive: true })
      writeFileSync(join(goodSrc, '.claude-plugin', 'plugin.json'), JSON.stringify({ name: 'p1', version: '1.0.0' }))
      installFromDir(goodSrc, 'p1', { homeDir: home })

      const badSrc = join(home, 'bad-src')
      mkdirSync(badSrc, { recursive: true })
      expect(() => installFromDir(badSrc, 'p1', { homeDir: home })).toThrow(/清单无效/)
      // 旧版插件必须完好无损
      expect(existsSync(join(home, '.mutark', 'plugins', 'installed', 'p1', '.claude-plugin', 'plugin.json'))).toBe(true)

      // 记忆隔离：不同项目记忆不互泄
      addMemory({ content: 'secret of proj A', scope: 'project', cwd: join(home, 'proj-a') }, home)
      addMemory({ content: 'global pref', scope: 'global' }, home)
      const projBList = searchMemories('', join(home, 'proj-b'), home)
      expect(projBList.some(m => m.content.includes('proj A'))).toBe(false)
      expect(projBList.some(m => m.content.includes('global pref'))).toBe(true)
    } finally {
      rmSync(home, { recursive: true, force: true })
    }
  })
})

describe('M11 & M12: WAV chunk 解析/时长上限与 fsApi / Read 边界', () => {
  function buildWav(pcmBytes: number, extraListChunk = false): Uint8Array {
    const listBytes = extraListChunk ? 12 : 0 // 'LIST'(4) + size=4(4) + 'INFO'(4)
    const total = 12 + 24 + listBytes + 8 + pcmBytes
    const buf = new Uint8Array(total)
    const v = new DataView(buf.buffer)
    buf.set(Buffer.from('RIFF'), 0)
    v.setUint32(4, total - 8, true)
    buf.set(Buffer.from('WAVE'), 8)
    buf.set(Buffer.from('fmt '), 12)
    v.setUint32(16, 16, true)
    v.setUint16(20, 1, true) // PCM
    v.setUint16(22, 1, true) // mono
    v.setUint32(24, 16000, true) // 16kHz
    v.setUint32(28, 32000, true)
    v.setUint16(32, 2, true)
    v.setUint16(34, 16, true)
    let off = 36
    if (extraListChunk) {
      buf.set(Buffer.from('LIST'), off)
      v.setUint32(off + 4, 4, true)
      buf.set(Buffer.from('INFO'), off + 8)
      off += 12
    }
    buf.set(Buffer.from('data'), off)
    v.setUint32(off + 4, pcmBytes, true)
    return buf
  }

  test('inspectWavDuration 正确跳过 LIST 块并拒绝 > 120s 音频', () => {
    const oneSec = buildWav(32000, true)
    expect(inspectWavDuration(oneSec)).toBeCloseTo(1.0, 2)
    // 125s * 32000 B/s = 4,000,000 bytes (< 4.5MB 体积上限但超 120s 时长上限)
    const tooLong = buildWav(125 * 32000, false)
    expect(() => inspectWavDuration(tooLong)).toThrow(/超过 120s/)
  })

  test('fsApi 允许 ..config 文件名、拦截 ../escape 并限制 depth 上限', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'mutark-m12-'))
    try {
      writeFileSync(join(dir, '..config'), 'ok')
      const resolved = await safeResolve(dir, '..config')
      expect(resolved.endsWith('..config')).toBe(true)
      await expect(safeResolve(dir, '../escape')).rejects.toThrow(/越界/)

      // 构造 10 层嵌套目录，readTree(depth=99) 应被钳制为最大 8 层
      let cur = dir
      for (let i = 1; i <= 10; i++) {
        cur = join(cur, `d${i}`)
        mkdirSync(cur)
      }
      const tree = await readTree(dir, '.', 99)
      let depth = 0
      let node = tree.find(n => n.name === 'd1')
      while (node) {
        depth++
        node = node.children?.find(c => c.type === 'dir')
      }
      expect(depth).toBe(8)

      // ReadTool 拒绝超过 10MB 的文件
      const big = join(dir, 'big.bin')
      writeFileSync(big, Buffer.alloc(10 * 1024 * 1024 + 16))
      const readRes = await ReadTool.execute({ path: 'big.bin' }, {
        cwd: dir,
        agentId: 'main',
        signal: new AbortController().signal,
      })
      expect(typeof readRes === 'object' && readRes.isError).toBe(true)
    } finally {
      rmSync(dir, { recursive: true, force: true })
    }
  })

  test('TodoWriteTool 拒绝工作区内指向外部的符号链接 .mutark-todos.json', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'mutark-m12-todo-'))
    const outside = mkdtempSync(join(tmpdir(), 'mutark-m12-out-'))
    try {
      const target = join(outside, 'victim.json')
      writeFileSync(target, 'untouched')
      let linked = false
      try {
        symlinkSync(target, join(dir, '.mutark-todos.json'))
        linked = true
      } catch {
        /* 无符号链接权限的环境跳过断言 */
      }
      if (linked) {
        await expect(
          TodoWriteTool.execute(
            { todos: [{ id: '1', content: 'x', status: 'pending', priority: 'low' }] },
            { cwd: dir, agentId: 'main', signal: new AbortController().signal },
          ),
        ).rejects.toThrow(/越界/)
      }
    } finally {
      rmSync(dir, { recursive: true, force: true })
      rmSync(outside, { recursive: true, force: true })
    }
  })
})

describe('M16: 前端 REST 客户端 authJson 错误与数组形状防御', () => {
  test('401/500 错误对象不会作为数组写入 state', async () => {
    const origFetch = globalThis.fetch
    try {
      globalThis.fetch = (async () =>
        new Response(JSON.stringify({ error: 'unauthorized' }), { status: 401 })) as unknown as typeof fetch
      await expect(authJson('http://127.0.0.1:1/api/sessions')).rejects.toThrow(/unauthorized/)
      await expect(listSessions('http://127.0.0.1:1')).rejects.toThrow(/unauthorized/)

      // 即使返回 200 非数组 JSON，listSessions 也安全降级为空数组
      globalThis.fetch = (async () =>
        new Response(JSON.stringify({ unexpected: true }), { status: 200 })) as unknown as typeof fetch
      expect(await listSessions('http://127.0.0.1:1')).toEqual([])
    } finally {
      globalThis.fetch = origFetch
    }
  })
})
