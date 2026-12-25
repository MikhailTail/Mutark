import { describe, test, expect, beforeEach, afterEach } from 'bun:test'
import { mkdtempSync, rmSync, mkdirSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { SessionManager } from '../src/runtime/server/SessionManager.ts'
import type { AgentActivityPayload, MutarkEvent } from '../src/runtime/shared/events.ts'
import type { ModelClient, ModelStreamEvent } from '../src/runtime/proxy/types.ts'
import { useSwarmStore } from '../desktop/src/stores/swarmStore'
import { useTeamStore } from '../desktop/src/stores/teamStore'
import { createWsHandler } from '../desktop/src/api/wsDispatcher'

let dir: string

beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), 'mutark-swarm-align-'))
  mkdirSync(join(dir, 'proj'), { recursive: true })
})

afterEach(() => {
  useSwarmStore.getState().resetAll()
  useTeamStore.getState().resetAll()
  rmSync(dir, { recursive: true, force: true })
})

function makeClient(text = '收到并已完成'): ModelClient {
  return {
    async *stream(): AsyncGenerator<ModelStreamEvent> {
      yield { type: 'message_start', id: 'm1' }
      yield { type: 'content_start', blockIndex: 0, blockType: 'thinking' }
      yield { type: 'thinking_delta', blockIndex: 0, delta: '思考分工方案' }
      yield { type: 'content_start', blockIndex: 1, blockType: 'text' }
      yield { type: 'text_delta', blockIndex: 1, delta: text }
      yield { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 8, outputTokens: 8 } }
    },
  }
}

describe('Swarm 对齐 Antigravity（后端协议 + 实时流 + 状态机）', () => {
  test('SessionManager.startSwarm 与 exitSwarm 广播 swarm_mode 并切换协调者工具池', async () => {
    const manager = new SessionManager(dir)
    const events: MutarkEvent[] = []
    try {
      const sid = await manager.createSession({
        cwd: join(dir, 'proj'),
        provider: { providerId: 'test', apiFormat: 'anthropic', apiKey: 'k', defaultModel: 'model-a' },
        model: 'model-a',
        modelClientFactory: () => makeClient('协调者已启动'),
      })
      const unsub = manager.subscribe(sid, ev => events.push(ev))
      try {
        const started = await manager.startSwarm(sid, { title: '重构支付', goal: '拆分支付服务' })
        expect(started.ok).toBe(true)
        expect(started.title).toBe('重构支付')
        expect(manager.getSwarm(sid)?.active).toBe(true)
        expect(events.some(e => e.type === 'swarm_mode' && e.payload.mode === 'swarm')).toBe(true)

        await manager.exitSwarm(sid)
        expect(manager.getSwarm(sid)?.active).toBe(false)
        expect(events.some(e => e.type === 'swarm_mode' && e.payload.mode === 'none')).toBe(true)
      } finally {
        unsub()
      }
    } finally {
      await manager.shutdown()
    }
  })

  test('SwarmManager 支持组名/all 批量切换模型、实时流式活动、成员对话拉取与运行时合成 Overview', async () => {
    const manager = new SessionManager(dir)
    const activities: AgentActivityPayload[] = []
    try {
      const sid = await manager.createSession({
        cwd: join(dir, 'proj'),
        provider: { providerId: 'test', apiFormat: 'anthropic', apiKey: 'k', defaultModel: 'model-a' },
        model: 'model-a',
        modelClientFactory: () => makeClient('任务完成'),
      })
      const unsub = manager.subscribe(sid, ev => {
        if (ev.type === 'agent_activity') activities.push(ev.payload)
      })
      const swarm = manager.getSwarm(sid)!
      await manager.startSwarm(sid, { title: '并发改造' })
      await swarm.writePlan(
        {
          goal: { title: '并发改造', line: '拆分两个模块并验证' },
          tasks: { worker: '实现核心模块', helper: '补充回归测试' },
        },
        { name: 'coordinator', role: 'coordinator' },
      )

      const added = await swarm.add(
        { name: 'worker', brief: '实现核心模块', n: 2 },
        { name: 'coordinator', role: 'coordinator' },
      )
      expect(added.names).toEqual(['worker-1', 'worker-2'])
      await swarm.add({ name: 'helper', brief: '补充回归测试' }, { name: 'coordinator', role: 'coordinator' })

      // 等后台成员跑完首回合落盘
      for (let i = 0; i < 40; i++) {
        const busy = swarm.members().some(m => m.name !== 'coordinator' && m.state === 'working')
        if (!busy) break
        await new Promise(r => setTimeout(r, 50))
      }

      // 实时流式活动应包含 thinking_delta / text_delta / phase 且 scope === 'swarm'
      expect(activities.some(a => a.scope === 'swarm' && a.kind === 'thinking_delta')).toBe(true)
      expect(activities.some(a => a.scope === 'swarm' && a.kind === 'text_delta')).toBe(true)

      // 成员历史对话可通过 getMemberTranscript 读取
      const transcript = await swarm.getMemberTranscript('worker-1')
      expect(transcript.some(m => m.kind === 'assistant_text' && m.text?.includes('任务完成'))).toBe(true)

      // 无 narrator view.json 时，snapshotFull 自动基于 plan + roster + board 合成 Overview
      const snap = await swarm.snapshotFull()
      expect(snap.viewSource).toBe('runtime')
      expect(snap.view?.goal?.title).toBe('并发改造')
      expect((snap.view?.workstreams?.length ?? 0) >= 2).toBe(true)

      // 组名切换模型：worker → 仅切换 worker-1 / worker-2，不影响 helper
      const grpRes = await swarm.setModel('worker', 'model-b', { name: 'coordinator', role: 'coordinator' })
      expect(grpRes.ok).toBe(true)
      expect(grpRes.switched?.sort()).toEqual(['worker-1', 'worker-2'])
      expect(swarm.memberRecord('worker-1')?.model).toBe('model-b')
      expect(swarm.memberRecord('worker-2')?.model).toBe('model-b')
      expect(swarm.memberRecord('helper')?.model).toBe('model-a')

      // 全量切换模型：all → 切换所有活跃成员
      const allRes = await swarm.setModel('all', 'model-c', { name: 'coordinator', role: 'coordinator' })
      expect(allRes.ok).toBe(true)
      expect(allRes.switched?.sort()).toEqual(['helper', 'worker-1', 'worker-2'])
      expect(swarm.memberRecord('helper')?.model).toBe('model-c')

      unsub()
    } finally {
      await manager.shutdown()
    }
  })

  test('wsDispatcher 隔离路由 swarm_mode 与 scope=swarm 的 agent_activity 到 swarmStore', () => {
    const sid = 'ws-swarm-align'
    const handler = createWsHandler(sid)
    try {
      handler({
        kind: 'event',
        event: { seq: 1, ts: Date.now(), type: 'swarm_mode', payload: { mode: 'swarm', title: '支付重构' } },
      })
      expect(useSwarmStore.getState().buckets[sid]?.mode).toBe('swarm')
      expect(useSwarmStore.getState().buckets[sid]?.title).toBe('支付重构')

      handler({
        kind: 'event',
        event: {
          seq: 0,
          ts: Date.now(),
          type: 'agent_activity',
          payload: { agentId: 'swarm:fe', kind: 'text_delta', delta: '正在编写组件', scope: 'swarm' },
        },
      })
      expect(useSwarmStore.getState().buckets[sid]?.liveByMember['fe']?.streamingText).toBe('正在编写组件')
      // 不能污染 Subagent 的 teamStore
      expect(useTeamStore.getState().buckets[sid]?.liveByAgent['swarm:fe']).toBeUndefined()

      // 成员进入 waiting 后自动清理瞬态 liveByMember
      handler({
        kind: 'event',
        event: {
          seq: 2,
          ts: Date.now(),
          type: 'swarm_member',
          payload: { name: 'fe', role: 'worker', model: 'm', state: 'waiting' },
        },
      })
      expect(useSwarmStore.getState().buckets[sid]?.liveByMember['fe']).toBeUndefined()

      handler({
        kind: 'event',
        event: { seq: 3, ts: Date.now(), type: 'swarm_mode', payload: { mode: 'none' } },
      })
      expect(useSwarmStore.getState().buckets[sid]?.mode).toBe('none')
    } finally {
      handler.dispose()
    }
  })
})
