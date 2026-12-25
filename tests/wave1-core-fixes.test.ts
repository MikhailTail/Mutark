import { describe, expect, test } from 'bun:test'
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { z } from 'zod'
import { buildSendKeysPowerShell } from '../src/runtime/computer/desktop.ts'
import { EventLog } from '../src/runtime/persist/jsonl.ts'
import { SessionRunner } from '../src/runtime/loop/SessionRunner.ts'
import { runAgentTurn } from '../src/runtime/loop/AgentStateMachine.ts'
import { _convertMessage } from '../src/runtime/proxy/openaiClient.ts'
import { parseContextWindowFromError } from '../src/runtime/proxy/probe.ts'
import { compactHistory, estimateTokens } from '../src/runtime/context/compact.ts'
import type { ChatMessage, ModelClient, ModelRequest, ModelStreamEvent } from '../src/runtime/proxy/types.ts'
import type { Tool } from '../src/runtime/tools/Tool.ts'

describe('H10: ComputerUse WIN32_PREAMBLE C# 编译与 64 位 INPUT 结构体尺寸', () => {
  test('WIN32_PREAMBLE 在真实 Windows PowerShell 5.1 下成功编译且 INPUT 尺寸正确', async () => {
    if (process.platform !== 'win32') return
    const ps = buildSendKeysPowerShell('a')
    // 剥离末尾实际 SendWait 调用，只验证 Add-Type 编译与 Marshal.SizeOf(INPUT)
    const compileCheck =
      "$ProgressPreference = 'SilentlyContinue'\n" +
      ps.replace(/\[System\.Windows\.Forms\.SendKeys\]::SendWait\([\s\S]*\)$/, '') +
      '\nWrite-Output ("SIZE=" + [System.Runtime.InteropServices.Marshal]::SizeOf([type][MutarkDesktop+INPUT]) + ",PTR=" + [IntPtr]::Size)'
    const encoded = Buffer.from(compileCheck, 'utf16le').toString('base64')
    const proc = Bun.spawn(
      ['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-EncodedCommand', encoded],
      { stdout: 'pipe', stderr: 'pipe' },
    )
    const [out, err] = await Promise.all([new Response(proc.stdout).text(), new Response(proc.stderr).text()])
    const code = await proc.exited
    expect(err.trim()).toBe('')
    expect(code).toBe(0)
    // 64 位 Windows 必须为 40 字节（32 位为 28 字节）
    expect(out.trim()).toMatch(/SIZE=(40,PTR=8|28,PTR=4)/)
  })
})

describe('H12: EventLog 单行容错与 SessionRunner emitChain 抗毒化', () => {
  test('EventLog.readAll 跳过末尾截断/损坏行，保留有效历史事件', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'mutark-jsonl-'))
    try {
      const log = new EventLog(dir, 's1')
      await log.init()
      await log.append('status', { status: 'idle' })
      await log.append('user_message', { text: 'hello' })
      // 模拟崩溃导致的末尾半行 JSON
      writeFileSync(
        log.path,
        (await Bun.file(log.path).text()) + '{"v":1,"sessionId":"s1","seq":3,"type":"user_message","payload":',
        'utf-8',
      )
      const reloaded = new EventLog(dir, 's1')
      await reloaded.init()
      const events = await reloaded.readAll()
      expect(events).toHaveLength(2)
      expect(reloaded.currentSeq).toBe(2)
    } finally {
      rmSync(dir, { recursive: true, force: true })
    }
  })

  test('SessionRunner 在 onEvent / append 抛错后不毒化 emitChain 也不死锁 busy', async () => {
    let failNext = true
    const seen: string[] = []
    const badLog = {
      append: async (type: string, payload: unknown) => {
        if (failNext) {
          failNext = false
          throw new Error('disk full transient')
        }
        return { v: 1, sessionId: 's', seq: 1, ts: Date.now(), type, payload }
      },
      currentSeq: 0,
    } as never
    const client: ModelClient = {
      async *stream(): AsyncGenerator<ModelStreamEvent> {
        yield { type: 'message_start', id: 'm' }
        yield { type: 'content_start', blockIndex: 0, blockType: 'text' }
        yield { type: 'text_delta', blockIndex: 0, delta: 'ok' }
        yield { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 10, outputTokens: 2 } }
      },
    }
    const runner = new SessionRunner({
      sessionId: 's',
      cwd: process.cwd(),
      modelClient: client,
      tools: [],
      toolSpec: {},
      systemPrompt: '',
      model: 'm',
      maxTokens: 10,
      eventLog: badLog,
      onEvent: e => {
        seen.push(e.type)
      },
      contextWindow: 10_000,
    })
    await runner.sendUserMessage('first')
    expect(runner.busy).toBe(false)
    await runner.sendUserMessage('second')
    expect(runner.busy).toBe(false)
    expect(seen).toContain('assistant_message')
  })
})

describe('H13: OpenAI 混合消息顺序与 AgentStateMachine 参数前置校验', () => {
  test('_convertMessage 在同一条混合消息中始终先输出 role:tool 再输出 role:user', () => {
    const mixed: ChatMessage = {
      role: 'user',
      content: [
        { type: 'tool_result', tool_use_id: 'call_1', content: 'interrupted', is_error: true },
        { type: 'text', text: '继续执行' },
      ],
    }
    const out = _convertMessage(mixed)
    expect(out).toHaveLength(2)
    expect(out[0]!.role).toBe('tool')
    expect(out[1]!.role).toBe('user')
  })

  test('模型产出 __parseError 或缺字段参数时，不调用会崩溃的 displayName 也不弹权限确认', async () => {
    let askCalled = false
    const bashLike: Tool<{ command: string }> = {
      name: 'Bash',
      description: 'run',
      category: 'shell',
      isReadOnly: false,
      inputSchema: z.object({ command: z.string() }),
      // 若不先校验 schema，缺失 command 时这里会直接抛 TypeError
      displayName: i => `Bash: ${i.command.slice(0, 80)}`,
      execute: async () => ({ content: 'ran', isError: false }),
    }
    let turn = 0
    const client: ModelClient = {
      async *stream(_req: ModelRequest): AsyncGenerator<ModelStreamEvent> {
        turn++
        if (turn === 1) {
          yield { type: 'message_start', id: 'm1' }
          yield { type: 'tool_use_start', blockIndex: 0, id: 't1', name: 'Bash' }
          yield { type: 'tool_use_complete', blockIndex: 0, id: 't1', name: 'Bash', input: { __parseError: true, __raw: '{"command":' } }
          yield { type: 'message_complete', stopReason: 'tool_use', usage: { inputTokens: 1, outputTokens: 1 } }
        } else {
          yield { type: 'message_start', id: 'm2' }
          yield { type: 'content_start', blockIndex: 0, blockType: 'text' }
          yield { type: 'text_delta', blockIndex: 0, delta: 'done' }
          yield { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } }
        }
      },
    }
    const msgs: ChatMessage[] = [{ role: 'user', content: [{ type: 'text', text: 'hi' }] }]
    const outcome = await runAgentTurn({
      modelClient: client,
      allTools: [bashLike],
      toolSpec: {},
      isSubAgent: false,
      cwd: process.cwd(),
      agentId: 'main',
      systemPrompt: '',
      model: 'm',
      maxTokens: 10,
      getMessages: () => msgs,
      appendMessages: m => msgs.push(...m),
      estimateTokens: () => 10,
      permissionMode: 'default',
      requestPermission: async () => {
        askCalled = true
        return { allowed: true }
      },
      emit: () => {},
      signal: new AbortController().signal,
    })
    expect(outcome.kind).toBe('done')
    expect(askCalled).toBe(false)
  })
})

describe('H14: 上下文窗口错误解析与压缩 L1/PDF 估算', () => {
  test('parseContextWindowFromError 不再将 max_tokens 输出上限误判为上下文窗口', () => {
    expect(parseContextWindowFromError('max_tokens exceeds the maximum of 8192 tokens')).toBeUndefined()
    expect(parseContextWindowFromError('max_output_tokens must be at most 16384 tokens')).toBeUndefined()
    expect(parseContextWindowFromError("This model's maximum context length is 128000 tokens.")).toBe(128000)
    expect(parseContextWindowFromError('prompt is too long: input exceeds the maximum of 200000 tokens')).toBe(200000)
  })

  test('compactHistory 单轮即执行 L1 截断超大 tool_result，estimateTokens 计入 PDF document 块', async () => {
    const bigToolMsg: ChatMessage[] = [
      { role: 'user', content: [{ type: 'text', text: 'run' }] },
      { role: 'assistant', content: [{ type: 'tool_use', id: 't1', name: 'Read', input: { path: 'a' } }] },
      { role: 'user', content: [{ type: 'tool_result', tool_use_id: 't1', content: 'X'.repeat(25_000) }] },
    ]
    const res = await compactHistory(bigToolMsg, async () => 'summary')
    expect(res.changed).toBe(true)
    expect(res.savedChars).toBeGreaterThan(15_000)

    const pdfTokens = estimateTokens([
      {
        role: 'user',
        content: [{ type: 'document', source: { type: 'base64', media_type: 'application/pdf', data: 'A'.repeat(100_000) } }],
      },
    ])
    expect(pdfTokens).toBeGreaterThan(1000)
  })
})
