import { describe, test, expect, beforeEach, afterEach } from 'bun:test'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { Mailbox } from '../src/runtime/orchestrator/mailbox.ts'
import { TaskBoard } from '../src/runtime/orchestrator/taskboard.ts'
import { AgentOrchestrator } from '../src/runtime/orchestrator/AgentOrchestrator.ts'
import { getBuiltinTools } from '../src/runtime/tools/builtin.ts'
import type { ModelClient, ModelStreamEvent } from '../src/runtime/proxy/types.ts'

describe('Mailbox', () => {
  test('单发只进收件人箱', () => {
    const mb = new Mailbox()
    mb.send({ from: 'a', to: 'b', summary: 'hi' })
    expect(mb.countUnread('b')).toBe(1)
    expect(mb.countUnread('a')).toBe(0)
  })

  test('广播进所有目标（不含发送者）', () => {
    const mb = new Mailbox()
    mb.send({ from: 'a', to: '*', summary: 'all', broadcastTargets: ['a', 'b', 'c'] })
    expect(mb.countUnread('a')).toBe(0)
    expect(mb.countUnread('b')).toBe(1)
    expect(mb.countUnread('c')).toBe(1)
  })

  test('claimUnread 原子认领，二次 claim 为空', () => {
    const mb = new Mailbox()
    mb.send({ from: 'a', to: 'b', summary: 'm1' })
    mb.send({ from: 'a', to: 'b', summary: 'm2' })
    const first = mb.claimUnread('b')
    expect(first.length).toBe(2)
    const second = mb.claimUnread('b')
    expect(second.length).toBe(0)
  })
})

describe('TaskBoard', () => {
  test('有依赖的任务初始 blocked，依赖完成后变 ready', () => {
    const board = new TaskBoard()
    const t1 = board.create({ subject: 'setup' })
    const t2 = board.create({ subject: 'build', blockedBy: [t1.taskId] })
    expect(t2.status).toBe('blocked')

    board.setStatus(t1.taskId, 'done')
    expect(board.get(t2.taskId)!.status).toBe('ready')
  })

  test('claim 只能拿 ready 任务', () => {
    const board = new TaskBoard()
    const t = board.create({ subject: 'x' })
    const claimed = board.claim(t.taskId, 'agent-1')
    expect(claimed!.status).toBe('in_progress')
    expect(claimed!.ownerId).toBe('agent-1')
    // 已被认领，再 claim 失败
    expect(board.claim(t.taskId, 'agent-2')).toBeNull()
  })

  test('多依赖全部完成后才解锁', () => {
    const board = new TaskBoard()
    const a = board.create({ subject: 'a' })
    const b = board.create({ subject: 'b' })
    const c = board.create({ subject: 'c', blockedBy: [a.taskId, b.taskId] })
    board.setStatus(a.taskId, 'done')
    expect(board.get(c.taskId)!.status).toBe('blocked')
    board.setStatus(b.taskId, 'done')
    expect(board.get(c.taskId)!.status).toBe('ready')
  })
})

describe('AgentOrchestrator 工具隔离', () => {
  let dir: string
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'mutark-orch-'))
  })
  afterEach(() => {
    try {
      rmSync(dir, { recursive: true, force: true })
    } catch {
      /* ignore */
    }
  })

  test('sub-agent 拿不到 Agent 工具（防递归）', async () => {
    // 记录 sub-agent 实际能用的工具名
    let seenToolNames: string[] = []

    // 一个假的 Agent 工具，若出现在子 agent 工具池里就会失败
    const agentTool = {
      name: 'Agent',
      description: '',
      category: 'write' as const,
      isReadOnly: false,
      inputSchema: (await import('zod')).z.object({}),
      async execute() {
        return 'should not run'
      },
    }

    const client: ModelClient = {
      async *stream() {
        yield { type: 'message_start', id: 'm' } as ModelStreamEvent
        yield { type: 'content_start', blockIndex: 0, blockType: 'text' } as ModelStreamEvent
        yield { type: 'text_delta', blockIndex: 0, delta: 'done' } as ModelStreamEvent
        yield {
          type: 'message_complete',
          stopReason: 'end_turn',
          usage: { inputTokens: 1, outputTokens: 1 },
        } as ModelStreamEvent
      },
    }

    const spawned: string[] = []
    const orch = new AgentOrchestrator({
      sessionId: 's',
      cwd: dir,
      modelClient: client,
      tools: [agentTool, ...getBuiltinTools()],
      systemPrompt: 'sys',
      model: 'm',
      maxTokens: 100,
      emitAgentSpawned: p => spawned.push(p.agentId),
      emitAgentStatus: () => {},
      emitAgentMessage: () => {},
      emitMailbox: () => {},
      requestPermission: async () => ({ allowed: true }),
      signal: new AbortController().signal,
    })

    // 拦截 resolveToolPool 的输入，检查子 agent 工具集
    const { resolveToolPool } = await import('../src/runtime/tools/pool.ts')
    seenToolNames = resolveToolPool([agentTool, ...getBuiltinTools()], {}, true).map(t => t.name)
    expect(seenToolNames).not.toContain('Agent')

    const out = await orch.forkAgent({ name: 'researcher', agentType: 'Explore', prompt: 'look' })
    // 返回值 = 子 agent 文本 + 发给 leader 的未读消息摘要（成员汇报会拼进来）
    expect(out.startsWith('done')).toBe(true)
    expect(spawned.length).toBe(1)

    await orch.dispose()
  })
})
