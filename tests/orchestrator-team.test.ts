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

describe('AgentOrchestrator：completed 后被消息唤醒 & 同名复用', () => {
  let dir: string
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'mutark-wake-'))
  })
  afterEach(() => {
    try {
      rmSync(dir, { recursive: true, force: true })
    } catch {
      /* ignore */
    }
  })

  /** 记录模型调用次数、每次调用返回固定文本的 client */
  function countingClient() {
    let calls = 0
    const client: ModelClient = {
      async *stream(): AsyncGenerator<ModelStreamEvent> {
        calls++
        yield { type: 'message_start', id: 'm' }
        yield { type: 'content_start', blockIndex: 0, blockType: 'text' }
        yield { type: 'text_delta', blockIndex: 0, delta: 'ok' }
        yield {
          type: 'message_complete',
          stopReason: 'end_turn',
          usage: { inputTokens: 1, outputTokens: 1 },
        }
      },
    }
    return { client, get calls() { return calls } }
  }

  function mkOrch(client: ModelClient, statuses: string[], spawned: string[]) {
    return new AgentOrchestrator({
      sessionId: 's',
      cwd: dir,
      modelClient: client,
      tools: [],
      systemPrompt: 'sys',
      model: 'm',
      maxTokens: 100,
      emitAgentSpawned: p => spawned.push(p.agentId),
      emitAgentStatus: (_id, st) => statuses.push(st),
      emitAgentMessage: () => {},
      emitMailbox: () => {},
      requestPermission: async () => ({ allowed: true }),
      signal: new AbortController().signal,
    })
  }

  const tick = (ms = 60) => new Promise(r => setTimeout(r, ms))

  test('completed 成员收到 peer 消息后自动恢复并运行新回合', async () => {
    const c = countingClient()
    const statuses: string[] = []
    const orch = mkOrch(c.client, statuses, [])
    await orch.spawnSubAgent({ name: 'a', agentType: 'x', prompt: 'first', readOnly: true })
    expect(orch.listAgents()[0]!.status).toBe('completed')
    expect(c.calls).toBe(1)

    const ok = orch.sendFromPeer('b-id', 'a', '请确认你的结论')
    expect(ok).toBe(true)
    await tick(120)
    // 被唤醒：又跑了一轮，状态回到 completed
    expect(c.calls).toBe(2)
    expect(statuses).toContain('running')
    expect(orch.listAgents()[0]!.status).toBe('completed')
    await orch.dispose()
  })

  test('同名再次派发复用已有成员（不新建 agentId）与上下文', async () => {
    const c = countingClient()
    const spawned: string[] = []
    const statuses: string[] = []
    const orch = mkOrch(c.client, statuses, spawned)
    await orch.spawnSubAgent({ name: 'a', agentType: 'x', prompt: 'first', readOnly: true })
    const firstId = spawned[0]!
    await orch.spawnSubAgent({ name: 'a', agentType: 'x', prompt: 'second', readOnly: true })
    expect(spawned.length).toBe(1) // 没有新建
    expect(orch.listAgents().length).toBe(1)
    expect(orch.listAgents()[0]!.agentId).toBe(firstId)
    expect(c.calls).toBe(2) // 复用了同一个成员继续执行
    await orch.dispose()
  })

  test('killed 成员不被消息唤醒；同名重新派发会新建实例', async () => {
    let blocked = false
    const client: ModelClient = {
      async *stream(): AsyncGenerator<ModelStreamEvent> {
        if (!blocked) {
          blocked = true
          await new Promise<void>(r => setTimeout(r, 120))
        }
        yield { type: 'message_start', id: 'm' }
        yield { type: 'content_start', blockIndex: 0, blockType: 'text' }
        yield { type: 'text_delta', blockIndex: 0, delta: 'ok' }
        yield { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } }
      },
    }
    const statuses: string[] = []
    const spawned: string[] = []
    const orch = mkOrch(client, statuses, spawned)
    const p = orch.spawnSubAgent({ name: 'k', agentType: 'x', prompt: 'first', readOnly: true })
    await new Promise(r => setTimeout(r, 30))
    const kId = orch.listAgents()[0]!.agentId
    orch.stopAgent(kId)
    await p
    expect(orch.listAgents()[0]!.status).toBe('killed')

    // 发消息给 killed 成员：不应被唤醒
    orch.sendFromPeer('b-id', 'k', 'wake?')
    await tick(80)
    expect(orch.listAgents()[0]!.status).toBe('killed')

    // 同名再派：killed 不复用，新建实例
    await orch.spawnSubAgent({ name: 'k', agentType: 'x', prompt: 'second', readOnly: true })
    expect(spawned.length).toBe(2)
    const live = orch.listAgents().find(a => a.status !== 'killed')
    expect(live).toBeTruthy()
    await orch.dispose()
  })

  test('多条并发到达的消息只触发一次唤醒（防抖）', async () => {
    const c = countingClient()
    const orch = mkOrch(c.client, [], [])
    await orch.spawnSubAgent({ name: 'm', agentType: 'x', prompt: 'first', readOnly: true })
    expect(c.calls).toBe(1)
    orch.sendFromPeer('x-id', 'm', 'msg1')
    orch.sendFromPeer('x-id', 'm', 'msg2')
    await tick(120)
    expect(c.calls).toBe(2) // 只多跑了一轮，不是两轮
    await orch.dispose()
  })
})

describe('AgentOrchestrator：运行中收到消息，完成后再补一轮', () => {
  let dir: string
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'mutark-wake-run-'))
  })
  afterEach(() => {
    try {
      rmSync(dir, { recursive: true, force: true })
    } catch {
      /* ignore */
    }
  })

  test('sendFromPeer 命中运行中成员 → 其收尾后自动跑第二轮读取消息', async () => {
    let calls = 0
    let firstGate!: () => void
    const gate = new Promise<void>(r => (firstGate = r))
    const client: ModelClient = {
      async *stream(): AsyncGenerator<ModelStreamEvent> {
        calls++
        if (calls === 1) await gate // 第一轮卡住，等测试注入消息后再放行
        yield { type: 'message_start', id: 'm' }
        yield { type: 'content_start', blockIndex: 0, blockType: 'text' }
        yield { type: 'text_delta', blockIndex: 0, delta: 'ok' }
        yield { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } }
      },
    }
    const spawned: string[] = []
    const orch = new AgentOrchestrator({
      sessionId: 's', cwd: dir, modelClient: client, tools: [], systemPrompt: 'sys', model: 'm',
      maxTokens: 100,
      emitAgentSpawned: p => spawned.push(p.agentId),
      emitAgentStatus: () => {}, emitAgentMessage: () => {}, emitMailbox: () => {},
      requestPermission: async () => ({ allowed: true }), signal: new AbortController().signal,
    })
    const p = orch.spawnSubAgent({ name: 'a', agentType: 'x', prompt: 'first', readOnly: true })
    await new Promise(r => setTimeout(r, 30))
    expect(orch.listAgents()[0]!.status).toBe('running')
    // 运行中收到 peer 消息
    orch.sendFromPeer('b-id', 'a', '补充信息')
    firstGate()
    await p
    // 等收尾的补唤醒起来
    await new Promise(r => setTimeout(r, 150))
    expect(calls).toBe(2) // 自动补了一轮
    expect(orch.listAgents()[0]!.status).toBe('completed')
    await orch.dispose()
  })
})
