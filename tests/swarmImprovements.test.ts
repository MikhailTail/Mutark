import { describe, test, expect, beforeEach, afterEach } from 'bun:test'
import { mkdtempSync, rmSync, mkdirSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { SessionManager } from '../src/runtime/server/SessionManager.ts'
import { SwarmManager } from '../src/runtime/swarm/SwarmManager.ts'
import { SessionRunner } from '../src/runtime/loop/SessionRunner.ts'
import { EventLog } from '../src/runtime/persist/jsonl.ts'
import type { ModelClient, ModelRequest, ModelStreamEvent } from '../src/runtime/proxy/types.ts'
import { createSwarmMemberTools } from '../src/runtime/swarm/swarmTools.ts'

let baseDir: string
let cwd: string
let managers: SessionManager[] = []
let oldFlag: string | undefined

beforeEach(() => {
  baseDir = mkdtempSync(join(tmpdir(), 'mutark-imp-'))
  cwd = join(baseDir, 'proj')
  mkdirSync(cwd, { recursive: true })
  managers = []
  oldFlag = process.env.MUTARK_SWARM
  process.env.MUTARK_SWARM = '1'
})

afterEach(async () => {
  for (const m of managers) {
    await m.shutdown().catch(() => {})
  }
  if (oldFlag === undefined) delete process.env.MUTARK_SWARM
  else process.env.MUTARK_SWARM = oldFlag
  rmSync(baseDir, { recursive: true, force: true })
})

async function waitFor(fn: () => boolean, timeoutMs = 4000): Promise<void> {
  const start = Date.now()
  while (Date.now() - start < timeoutMs) {
    if (fn()) return
    await Bun.sleep(15)
  }
  throw new Error('waitFor 超时')
}

const okText = (t: string): ModelStreamEvent[] => [
  { type: 'message_start', id: 'm' },
  { type: 'content_start', blockIndex: 0, blockType: 'text' },
  { type: 'text_delta', blockIndex: 0, delta: t },
  { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } },
]

describe('Swarm 改进项验证', () => {
  test('quota_blocked 自动发帖通知 @coordinator；tasks 上限 16；title 联动；narrator 跳过 worktree；verifier 无 swarm 工具', async () => {
    const client: ModelClient = {
      async *stream(req: ModelRequest): AsyncGenerator<ModelStreamEvent> {
        if (req.system.includes('@qworker')) {
          throw new Error('429 insufficient_quota')
        }
        for (const e of okText('ok')) yield e
      },
    }
    const manager = new SessionManager(baseDir)
    managers.push(manager)
    const sid = await manager.createSession({
      cwd,
      provider: { providerId: 'anthropic', apiFormat: 'anthropic', apiKey: 'x', defaultModel: 'claude-sonnet-5-5' },
      model: 'claude-sonnet-5-5',
      modelClientFactory: () => client,
    })
    const swarm = manager.getSwarm(sid)!
    await swarm.startSwarm({ title: 'init' })

    // AddInput.title 联动 + narrator 跳过 git workspace 创建（即使 cwd 不是 git 仓库且传了 share）
    await swarm.add(
      { name: 'narrator', brief: 'view', role: 'narrator', workspace: 'share', title: 'updated title' },
      { name: 'coordinator', role: 'coordinator' },
    )
    expect(swarm.title).toBe('updated title')

    // verifier 不再注入 swarm 工具
    const verifierTools = createSwarmMemberTools(swarm, 'v1', 'verifier').map(t => t.name)
    expect(verifierTools).not.toContain('swarm')

    // tasks 超过 16 被拒绝
    await expect(
      swarm.add(
        {
          name: 'shard',
          brief: 'work',
          tasks: Array.from({ length: 17 }, (_, i) => `slice-${i}`),
        },
        { name: 'coordinator', role: 'coordinator' },
      ),
    ).rejects.toThrow('16')

    // quota 触发时自动发 [quota_blocked] 帖 @coordinator
    await swarm.add({ name: 'qworker', brief: 'do work' }, { name: 'coordinator', role: 'coordinator' })
    await waitFor(() => {
      const m = swarm.snapshot().members.find(x => x.name === 'qworker')
      return m?.quotaBlocked === true && m.state === 'waiting'
    })
    const msgs = swarm.readSwarmMessages({ limit: 20 }).messages
    expect(msgs.some(m => m.agent === 'qworker' && m.text.includes('[quota_blocked]') && m.text.includes('claude-sonnet-5-5'))).toBe(true)

    // models 默认只返回预设模型
    const defaultModels = await swarm.listModels(false)
    expect(defaultModels).toContain('claude-sonnet-5-5')
    expect(defaultModels.length).toBeGreaterThan(0)
  })

  test('会话重启后 fork:<member> 懒加载持久化消息历史', async () => {
    let seenHistory = false
    const client: ModelClient = {
      async *stream(req: ModelRequest): AsyncGenerator<ModelStreamEvent> {
        if (req.system.includes('@forked')) {
          seenHistory = req.messages.some(m =>
            m.content.some(b => b.type === 'text' && b.text.includes('alpha-secret-marker')),
          )
        }
        for (const e of okText('alpha-secret-marker')) yield e
      },
    }
    const m1 = new SessionManager(baseDir)
    managers.push(m1)
    const sid = await m1.createSession({
      cwd,
      provider: { providerId: 'test', apiFormat: 'anthropic', apiKey: 'x', defaultModel: 'test' },
      model: 'test',
      modelClientFactory: () => client,
    })
    const s1 = m1.getSwarm(sid)!
    await s1.startSwarm({ title: 'fork reload' })
    await s1.add({ name: 'alpha', brief: 'produce marker' }, { name: 'coordinator', role: 'coordinator' })
    await waitFor(() => s1.snapshot().members.find(x => x.name === 'alpha')?.state === 'waiting' && s1.headSeq >= 2)
    await m1.shutdown()

    // 重启 SwarmManager（alpha 处于 stopped 且不在 runtimes 内存 map 中）
    const ac = new AbortController()
    const eventLog = new EventLog(join(baseDir, 'sessions', sid), sid)
    const runner = new SessionRunner({
      sessionId: sid,
      cwd,
      modelClient: client,
      tools: [],
      toolSpec: {},
      systemPrompt: 'sys',
      model: 'test',
      maxTokens: 1024,
      contextWindow: 128_000,
      eventLog,
      onEvent: () => {},
      externalSignal: ac.signal,
    })
    const s2 = await SwarmManager.load({
      sessionId: sid,
      sessionDir: join(baseDir, 'sessions', sid),
      cwd,
      modelClient: client,
      coordinatorBaseTools: [],
      memberBaseTools: [],
      baseSystemPrompt: 'sys',
      model: 'test',
      maxTokens: 1024,
      contextWindow: 128_000,
      requestPermission: async () => ({ allowed: true }),
      runner,
      signal: ac.signal,
      emit: () => {},
    })
    await s2.add({ name: 'forked', brief: 'continue', fork: 'alpha' }, { name: 'coordinator', role: 'coordinator' })
    await waitFor(() => seenHistory)
    expect(seenHistory).toBe(true)
    await s2.dispose()
  })

  test('worker-to-worker 连续互 @ 达到上限后自动升级 @coordinator', async () => {
    const client: ModelClient = {
      async *stream(): AsyncGenerator<ModelStreamEvent> {
        for (const e of okText('ack')) yield e
      },
    }
    const manager = new SessionManager(baseDir)
    managers.push(manager)
    const sid = await manager.createSession({
      cwd,
      provider: { providerId: 'test', apiFormat: 'anthropic', apiKey: 'x', defaultModel: 'test' },
      model: 'test',
      modelClientFactory: () => client,
    })
    const swarm = manager.getSwarm(sid)!
    await swarm.startSwarm({ title: 'chatter cap' })
    await swarm.add({ name: 'w1', brief: 'b1' }, { name: 'coordinator', role: 'coordinator' })
    await swarm.add({ name: 'w2', brief: 'b2' }, { name: 'coordinator', role: 'coordinator' })
    await waitFor(() => {
      const ms = swarm.snapshot().members
      return ms.every(m => m.state === 'waiting')
    })

    for (let i = 0; i < 6; i++) {
      const from = i % 2 === 0 ? 'w1' : 'w2'
      const to = i % 2 === 0 ? 'w2' : 'w1'
      await swarm.post(from, `@${to} ping ${i}`)
    }
    const msgs = swarm.readSwarmMessages({ limit: 30 }).messages
    expect(msgs.some(m => m.text.includes('[escalate]') && m.text.includes('@coordinator'))).toBe(true)
  })
})
