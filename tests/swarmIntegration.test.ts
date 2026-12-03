import { describe, test, expect, beforeEach, afterEach } from 'bun:test'
import { mkdtempSync, rmSync, mkdirSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { SessionManager } from '../src/runtime/server/SessionManager.ts'
import type { ModelClient, ModelRequest, ModelStreamEvent } from '../src/runtime/proxy/types.ts'
import type { MutarkEvent } from '../src/runtime/shared/events.ts'

let baseDir: string
let cwd: string
let managers: SessionManager[] = []
let oldFlag: string | undefined

beforeEach(() => {
  baseDir = mkdtempSync(join(tmpdir(), 'mutark-swarm-'))
  cwd = join(baseDir, 'proj')
  mkdirSync(cwd, { recursive: true })
  managers = []
  oldFlag = process.env.MUTARK_SWARM
  process.env.MUTARK_SWARM = '1'
})
afterEach(async () => {
  for (const m of managers) {
    try {
      await m.shutdown()
    } catch {
      /* ignore */
    }
  }
  if (oldFlag === undefined) delete process.env.MUTARK_SWARM
  else process.env.MUTARK_SWARM = oldFlag
  try {
    rmSync(baseDir, { recursive: true, force: true })
  } catch {
    /* ignore */
  }
})

const text = (t: string): ModelStreamEvent[] => [
  { type: 'message_start', id: 'm' },
  { type: 'content_start', blockIndex: 0, blockType: 'text' },
  { type: 'text_delta', blockIndex: 0, delta: t },
  { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } },
]

const toolUse = (name: string, input: Record<string, unknown>, id = 't1'): ModelStreamEvent[] => [
  { type: 'message_start', id: 'm' },
  { type: 'tool_use_start', blockIndex: 0, id, name },
  { type: 'tool_use_complete', blockIndex: 0, id, name, input },
  { type: 'message_complete', stopReason: 'tool_use', usage: { inputTokens: 1, outputTokens: 1 } },
]

/** 协调者/worker 按 system prompt 路由的脚本化模型 */
function routedClient(workerScripts: Array<ModelStreamEvent[]>) {
  const state = { coordinator: 0, worker: 0 }
  const client: ModelClient = {
    async *stream(req: ModelRequest): AsyncGenerator<ModelStreamEvent> {
      if (req.system.includes('@parser')) {
        const idx = state.worker++
        const evs = workerScripts[idx] ?? text('worker idle')
        for (const e of evs) yield e
        return
      }
      const idx = state.coordinator++
      if (idx === 0) {
        for (const e of toolUse('swarm', { action: 'add', name: 'parser', brief: 'You own the parser.' })) yield e
      } else {
        for (const e of text('done')) yield e
      }
    },
  }
  return { client, state }
}

async function waitFor(fn: () => boolean, timeoutMs = 4000, interval = 20): Promise<void> {
  const start = Date.now()
  while (Date.now() - start < timeoutMs) {
    if (fn()) return
    await Bun.sleep(interval)
  }
  throw new Error('waitFor 超时')
}

async function createSwarmSession(workerScripts: Array<ModelStreamEvent[]>) {
  const routed = routedClient(workerScripts)
  const manager = new SessionManager(baseDir)
  managers.push(manager)
  const events: MutarkEvent[] = []
  const id = await manager.createSession({
    cwd,
    provider: { providerId: 'test', apiFormat: 'anthropic', apiKey: 'x', defaultModel: 'test' },
    model: 'test',
    modelClientFactory: () => routed.client,
  })
  manager.subscribe(id, e => events.push(e))
  await manager.getSwarm(id)!.startSwarm({ title: 'parser rewrite' })
  return { manager, id, events, routed }
}

describe('Swarm 端到端（scripted model）', () => {
  test('add → worker 发帖 → 协调者被唤醒；事件与状态正确', async () => {
    const { manager, id, events, routed } = await createSwarmSession([
      toolUse('post_message', { text: '@coordinator [done] parser fixed' }),
      text('worker done'),
    ])
    await manager.submitUserMessage(id, '把 parser 修好')
    const swarm = manager.getSwarm(id)!
    await waitFor(() => {
      const parser = swarm.snapshot().members.find(m => m.name === 'parser')
      return (
        swarm.headSeq >= 2 &&
        parser?.state === 'waiting' &&
        routed.state.worker >= 2 &&
        routed.state.coordinator >= 2
      )
    })

    const snap = swarm.snapshot()
    expect(snap.mode).toBe('swarm')
    expect(snap.title).toBe('parser rewrite')
    const parser = snap.members.find(m => m.name === 'parser')!
    expect(parser.role).toBe('worker')
    expect(parser.state).toBe('waiting')
    expect(parser.addedBy).toBe('coordinator')
    expect(routed.state.worker).toBeGreaterThanOrEqual(2)
    expect(routed.state.coordinator).toBeGreaterThanOrEqual(2)

    await waitFor(() => events.filter(e => e.type === 'board_post').length >= 2)
    const boardEvents = events.filter(e => e.type === 'board_post') as Array<MutarkEvent & { payload: { seq: number; agent: string; text: string } }>
    expect(boardEvents.length).toBeGreaterThanOrEqual(2)
    expect(boardEvents[0]!.payload.text).toContain('@parser')
    expect(boardEvents.some(e => e.payload.agent === 'parser' && e.payload.text.includes('[done]'))).toBe(true)
    expect(events.some(e => e.type === 'swarm_member')).toBe(true)

    // 模型热切换（等待态允许；下一回合生效）
    const switched = await manager.swarmMemberAction(id, 'model', 'parser', 'worker-model-2')
    expect(switched.ok).toBe(true)
    expect(swarm.snapshot().members.find(m => m.name === 'parser')?.model).toBe('worker-model-2')
  })

  test('swarm_wait park → 被 @ 唤醒复活（同一会话）', async () => {
    const { manager, id, routed } = await createSwarmSession([
      toolUse('swarm_wait', { since: 1 }),
      toolUse('post_message', { text: '@coordinator [done] after wake' }),
      text('idle again'),
    ])
    await manager.submitUserMessage(id, 'go')
    const swarm = manager.getSwarm(id)!
    await waitFor(() => {
      const parser = swarm.snapshot().members.find(m => m.name === 'parser')
      return routed.state.worker >= 1 && parser?.state === 'waiting' && swarm.headSeq === 1
    })
    // 板上仅 brief（worker park，未发帖）
    expect(swarm.headSeq).toBe(1)

    await swarm.post('coordinator', '@parser 继续')
    await waitFor(() => {
      const parser = swarm.snapshot().members.find(m => m.name === 'parser')
      return routed.state.worker >= 2 && parser?.state === 'waiting' && swarm.headSeq >= 3
    })
    expect(swarm.snapshot().members.find(m => m.name === 'parser')?.state).toBe('waiting')
  })

  test('quota 错误 → 成员 quotaBlocked + systemAttention', async () => {
    const client: ModelClient = {
      async *stream(req: ModelRequest): AsyncGenerator<ModelStreamEvent> {
        if (req.system.includes('@parser')) throw new Error('429 insufficient_quota: quota exhausted')
        for (const e of text('ok')) yield e
      },
    }
    const manager = new SessionManager(baseDir)
    managers.push(manager)
    const id = await manager.createSession({
      cwd,
      provider: { providerId: 'test', apiFormat: 'anthropic', apiKey: 'x', defaultModel: 'test' },
      model: 'test',
      modelClientFactory: () => client,
    })
    await manager.getSwarm(id)!.startSwarm({ title: 'quota' })
    const swarm = manager.getSwarm(id)!
    await swarm.add({ name: 'parser', brief: 'x' }, { name: 'coordinator', role: 'coordinator' })
    await waitFor(() => {
      const p = swarm.snapshot().members.find(m => m.name === 'parser')
      return p?.quotaBlocked === true
    })
    const snap = await swarm.snapshotFull()
    expect(snap.members.find(m => m.name === 'parser')?.quotaBlocked).toBe(true)
    expect(snap.systemAttention.some(a => a.kind === 'quota')).toBe(true)
  })

  test('20 成员并发首回合（压力冒烟）', async () => {
    const manager = new SessionManager(baseDir)
    managers.push(manager)
    const id = await manager.createSession({
      cwd,
      provider: { providerId: 'test', apiFormat: 'anthropic', apiKey: 'x', defaultModel: 'test' },
      model: 'test',
      modelClientFactory: () => ({
        async *stream(): AsyncGenerator<ModelStreamEvent> {
          for (const e of text('idle')) yield e
        },
      } satisfies ModelClient),
    })
    await manager.getSwarm(id)!.startSwarm({ title: 'stress' })
    const swarm = manager.getSwarm(id)!
    const coordinator = { name: 'coordinator', role: 'coordinator' as const }
    for (let i = 1; i <= 20; i++) {
      await swarm.add({ name: `w${i}`, brief: `piece ${i}` }, coordinator)
    }
    await waitFor(() => {
      const snap = swarm.snapshot()
      return snap.members.length === 20 && snap.members.every(m => m.state === 'waiting')
    }, 15000)
    expect(swarm.snapshot().members).toHaveLength(20)
  })

  test('工具池互斥：进入 swarm 隐藏 legacy 编排工具，退出后恢复', async () => {
    const { manager, id } = await createSwarmSession([text('idle')])
    const runner = manager.getRunner(id)!
    const swarmNames = runner.getToolsAndPrompt().tools.map(t => t.name)
    expect(swarmNames).toContain('swarm')
    expect(swarmNames).toContain('post_message')
    expect(swarmNames).not.toContain('Agent')
    expect(swarmNames).not.toContain('SubmitTeamPlan')

    await manager.exitSwarm(id)
    const legacyNames = runner.getToolsAndPrompt().tools.map(t => t.name)
    expect(legacyNames).toContain('Agent')
    expect(legacyNames).toContain('SubmitTeamPlan')
    expect(legacyNames).not.toContain('swarm')

    // 内部方法仍可重新激活（测试用；UI/后端已无启动入口）
    await manager.getSwarm(id)!.startSwarm({ title: 'again' })
    expect(runner.getToolsAndPrompt().tools.map(t => t.name)).toContain('swarm')
  })

  test('kill 永久、helper 作用域：只能管理自己 add 的 helper', async () => {
    const { manager, id } = await createSwarmSession([text('idle')])
    const swarm = manager.getSwarm(id)!
    const coordinator = { name: 'coordinator', role: 'coordinator' as const }
    await swarm.add({ name: 'parser', brief: 'own parser' }, coordinator)
    await swarm.add({ name: 'helper', brief: 'help parser' }, { name: 'parser', role: 'worker' })
    expect(swarm.snapshot().members.find(m => m.name === 'helper')?.addedBy).toBe('parser')

    const denied = await swarm.kill('helper', { name: 'stranger', role: 'worker' })
    expect(denied.ok).toBe(false)
    const ok = await swarm.kill('helper', { name: 'parser', role: 'worker' })
    expect(ok.ok).toBe(true)
    expect(swarm.snapshot().members.find(m => m.name === 'helper')?.state).toBe('killed')

    // killed 名字不可复用
    await expect(swarm.add({ name: 'helper', brief: 'again' }, coordinator)).rejects.toThrow('已存在')
    // coordinator 可 kill 任何成员
    const killed = await swarm.kill('parser', coordinator)
    expect(killed.ok).toBe(true)
    expect(swarm.snapshot().members.find(m => m.name === 'parser')?.state).toBe('killed')
  })

  test('重启后成员为 stopped，@ 帖可复活（brief+历史重建）', async () => {
    const first = await createSwarmSession([text('worker idle')])
    await first.manager.submitUserMessage(first.id, 'go')
    const swarm1 = first.manager.getSwarm(first.id)!
    await waitFor(() => routedReady(swarm1))
    const headBefore = swarm1.headSeq
    expect(headBefore).toBeGreaterThanOrEqual(1)

    // 模拟重启：关闭后在同一 baseDir 重建会话
    await first.manager.shutdown()
    const routed2 = routedClient([toolUse('post_message', { text: '@coordinator [done] revived' }), text('idle')])
    const manager2 = new SessionManager(baseDir)
    managers.push(manager2)
    const id2 = await manager2.createSession({
      sessionId: first.id,
      cwd,
      provider: { providerId: 'test', apiFormat: 'anthropic', apiKey: 'x', defaultModel: 'test' },
      model: 'test',
      modelClientFactory: () => routed2.client,
    })
    expect(id2).toBe(first.id)
    const swarm2 = manager2.getSwarm(id2)!
    const parser = swarm2.snapshot().members.find(m => m.name === 'parser')
    expect(parser?.state).toBe('stopped')
    expect(swarm2.headSeq).toBe(headBefore)

    await swarm2.post('coordinator', '@parser resume')
    await waitFor(() => {
      const p = swarm2.snapshot().members.find(m => m.name === 'parser')
      return routed2.state.worker >= 1 && p?.state === 'waiting' && swarm2.headSeq >= headBefore + 2
    })
  })
})

function routedReady(swarm: { snapshot: () => { members: Array<{ name: string; state: string }> } }): boolean {
  return swarm.snapshot().members.some(m => m.name === 'parser' && m.state === 'waiting')
}
