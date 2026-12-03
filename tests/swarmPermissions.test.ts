import { describe, test, expect } from 'bun:test'
import { SessionRunner } from '../src/runtime/loop/SessionRunner.ts'
import type { ModelClient, ModelRequest, ModelStreamEvent } from '../src/runtime/proxy/types.ts'
import type { MutarkEvent } from '../src/runtime/shared/events.ts'

const dummyClient: ModelClient = {
  async *stream(_req: ModelRequest): AsyncGenerator<ModelStreamEvent> {
    yield { type: 'message_start', id: 'm' }
    yield { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } }
  },
}

function makeRunner() {
  const events: MutarkEvent[] = []
  const eventLog = {
    append: async (type: string, payload: unknown): Promise<MutarkEvent> => {
      const e = {
        v: 1,
        sessionId: 's',
        seq: events.length + 1,
        ts: Date.now(),
        type,
        payload,
      } as MutarkEvent
      events.push(e)
      return e
    },
    currentSeq: 0,
  } as never
  const runner = new SessionRunner({
    sessionId: 's',
    cwd: process.cwd(),
    modelClient: dummyClient,
    tools: [],
    toolSpec: {},
    systemPrompt: '',
    model: 'm',
    maxTokens: 10,
    eventLog,
    onEvent: () => {},
    contextWindow: 1000,
  })
  return { runner, events }
}

describe('权限按 agent 取消（swarm kill 的关键路径）', () => {
  test('cancelPermissionsForAgent 只拒绝目标成员并落 permission_resolved', async () => {
    const { runner, events } = makeRunner()
    const parserPerm = runner.requestPermission({
      toolName: 'Bash',
      displayName: 'Bash ls',
      input: { cmd: 'ls' },
      agentId: 'swarm:parser',
    })
    const verifierPerm = runner.requestPermission({
      toolName: 'Read',
      displayName: 'Read a',
      input: {},
      agentId: 'swarm:verifier',
    })
    expect(runner.getPendingPermissionRequests()).toHaveLength(2)
    const cancelled = runner.cancelPermissionsForAgent('swarm:parser')
    expect(cancelled).toBe(1)
    const res = await parserPerm
    expect(res.allowed).toBe(false)
    expect(runner.getPendingPermissionRequests()).toHaveLength(1)
    await Bun.sleep(20)
    expect(events.some(e => e.type === 'permission_resolved')).toBe(true)
    // 未受影响的成员请求仍在挂起
    runner.cancelPermissionsForAgent('swarm:verifier')
    await verifierPerm
  })

  test('shutdown 会中断并拒绝新输入', async () => {
    const { runner } = makeRunner()
    await runner.shutdown()
    expect(runner.enqueueInput('x')).toBe('rejected')
  })
})
