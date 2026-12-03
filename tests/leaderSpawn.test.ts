import { describe, test, expect, beforeEach, afterEach } from 'bun:test'
import { mkdtempSync, rmSync, mkdirSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { SessionManager } from '../src/runtime/server/SessionManager.ts'
import type { ModelClient, ModelRequest, ModelStreamEvent } from '../src/runtime/proxy/types.ts'
import type { MutarkEvent } from '../src/runtime/shared/events.ts'

let dir: string
let managers: SessionManager[] = []

beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), 'mutark-leader-'))
  managers = []
})
afterEach(() => {
  for (const m of managers) m.close()
  try {
    rmSync(dir, { recursive: true, force: true })
  } catch {
    /* ignore */
  }
})

/** 按"模型调用序号"脚本化返回；每个 sub-agent 也是独立 stream 调用 */
function scriptedClient(scripts: ModelStreamEvent[][]): ModelClient {
  let turn = 0
  return {
    async *stream(_req: ModelRequest): AsyncGenerator<ModelStreamEvent> {
      const evs = scripts[turn++] ?? []
      for (const e of evs) yield e
    },
  }
}

const textReply = (t: string): ModelStreamEvent[] => [
  { type: 'message_start', id: 'm' },
  { type: 'content_start', blockIndex: 0, blockType: 'text' },
  { type: 'text_delta', blockIndex: 0, delta: t },
  { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } },
]

const agentCall = (name: string): ModelStreamEvent[] => [
  { type: 'message_start', id: 'm' },
  { type: 'tool_use_start', blockIndex: 0, id: 't1', name: 'Agent' },
  {
    type: 'tool_use_complete',
    blockIndex: 0,
    id: 't1',
    name: 'Agent',
    input: { description: 'research', prompt: 'look around', name, readOnly: true, subagent_type: 'Explore' },
  },
  { type: 'message_complete', stopReason: 'tool_use', usage: { inputTokens: 1, outputTokens: 1 } },
]

describe('leader 通过 Agent 工具 spawn sub-agent', () => {
  test('完整链路：leader 调 Agent → 子 agent 跑 → 事件广播 agent_spawned/agent_status', async () => {
    const cwd = join(dir, 'proj')
    mkdirSync(cwd, { recursive: true })
    writeFileSync(join(cwd, 'a.txt'), 'x')

    const events: MutarkEvent[] = []
    const manager = new SessionManager(dir)
    managers.push(manager)

    const sessionId = await manager.createSession({
      cwd,
      provider: { providerId: 'mock', apiFormat: 'anthropic', apiKey: 'x', defaultModel: 'm' },
      // 调用顺序：1) leader 调 Agent  2) sub-agent 返回文本  3) leader 汇总返回
      modelClientFactory: () =>
        scriptedClient([agentCall('researcher'), textReply('找到了一些线索'), textReply('总结完成')]),
      model: 'm',
    })

    manager.subscribe(sessionId, e => events.push(e))
    await manager.getRunner(sessionId)!.sendUserMessage('让 researcher 调查一下')

    const types = events.map(e => e.type)
    expect(types).toContain('agent_spawned')
    expect(types).toContain('agent_status')

    const spawned = events.find(e => e.type === 'agent_spawned')!
    expect((spawned.payload as any).name).toBe('researcher')
    expect((spawned.payload as any).parentAgentId).toBe('main')

    const statuses = events
      .filter(e => e.type === 'agent_status')
      .map(e => (e.payload as any).status)
    expect(statuses).toContain('completed')
  })
})
