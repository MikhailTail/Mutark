import { describe, test, expect, beforeEach, afterEach } from 'bun:test'
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { SessionManager } from '../src/runtime/server/SessionManager.ts'
import type { ModelClient, ModelRequest, ModelStreamEvent } from '../src/runtime/proxy/types.ts'
import type { MutarkEvent } from '../src/runtime/shared/events.ts'

let dir: string
let managers: SessionManager[] = []

beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), 'mutark-e2e-'))
  managers = []
})
afterEach(() => {
  for (const m of managers) m.close()
  try {
    rmSync(dir, { recursive: true, force: true })
  } catch {
    /* Windows 下 sqlite 句柄可能延迟释放，忽略清理失败 */
  }
})

function trackManager(d: string): SessionManager {
  const m = new SessionManager(d)
  managers.push(m)
  return m
}

function scriptedClient(scripts: ModelStreamEvent[][]): ModelClient {
  let turn = 0
  return {
    async *stream(_req: ModelRequest): AsyncGenerator<ModelStreamEvent> {
      const evs = scripts[turn++] ?? []
      for (const e of evs) yield e
    },
  }
}

describe('SessionManager E2E（mock 模型）', () => {
  test('完整回合：读文件 → 事件落盘 → 可回放', async () => {
    // 准备一个工作目录
    const cwd = join(dir, 'proj')
    writeFileSync(join(dir, 'x.txt'), '') // mkdir 会由 writeFile 建
    const { mkdirSync } = await import('node:fs')
    mkdirSync(cwd, { recursive: true })
    writeFileSync(join(cwd, 'hello.txt'), 'hello world\n')

    const events: MutarkEvent[] = []
    const manager = trackManager(dir)

    const sessionId = await manager.createSession({
      cwd,
      provider: { providerId: 'mock', apiFormat: 'anthropic', apiKey: 'x', defaultModel: 'm' },
      modelClientFactory: () =>
        scriptedClient([
          // 第一轮：调用 Read
          [
            { type: 'message_start', id: 'm' },
            { type: 'tool_use_start', blockIndex: 0, id: 't1', name: 'Read' },
            { type: 'tool_use_complete', blockIndex: 0, id: 't1', name: 'Read', input: { path: 'hello.txt' } },
            { type: 'message_complete', stopReason: 'tool_use', usage: { inputTokens: 1, outputTokens: 1 } },
          ],
          // 第二轮：纯文本结束
          [
            { type: 'message_start', id: 'm' },
            { type: 'content_start', blockIndex: 0, blockType: 'text' },
            { type: 'text_delta', blockIndex: 0, delta: '读到 hello world' },
            { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } },
          ],
        ]),
      systemPrompt: 'test',
      model: 'm',
    })

    manager.subscribe(sessionId, e => events.push(e))

    const runner = manager.getRunner(sessionId)!
    await runner.sendUserMessage('读一下 hello.txt')

    // 断言关键事件序列
    const types = events.map(e => e.type)
    expect(types).toContain('status')
    expect(types).toContain('tool_result')
    expect(types).toContain('assistant_message')

    const statuses = events
      .filter(e => e.type === 'status')
      .map(e => (e.payload as any).status)
    expect(statuses).toContain('done')

    // 工具结果包含文件内容
    const toolResult = events.find(e => e.type === 'tool_result')
    expect((toolResult!.payload as any).content).toContain('hello world')

    // 流式增量（content_start/content_delta）只瞬态广播、不落盘；
    // 回放应与"已落盘的持久事件"数量一致。
    const persistent = events.filter(e => e.seq > 0)
    expect(events.find(e => e.type === 'tool_started')?.payload.toolUseId).toBe('t1')
    expect(toolResult?.payload.outcome).toBe('success')
    expect(toolResult?.payload.durationMs).toBeGreaterThanOrEqual(0)
    const replayed = await manager.replaySince(sessionId, 0)
    expect(replayed.length).toBe(persistent.length)
    expect(replayed[0]!.seq).toBe(1)

    // 回归锚点：瞬态 content_delta 必须带 blockType === 'text'（前端靠它决定是否渲染）
    const deltas = events.filter(e => e.type === 'content_delta') as Array<{ payload: any }>
    expect(deltas.length).toBeGreaterThan(0)
    expect(deltas.every(d => d.payload.blockType === 'text')).toBe(true)
    expect(deltas.map(d => d.payload.delta).join('')).toContain('hello world')
  })

  test('重连回放：replaySince 只返回增量', async () => {
    const cwd = join(dir, 'proj2')
    const { mkdirSync } = await import('node:fs')
    mkdirSync(cwd, { recursive: true })

    const manager = trackManager(dir)
    const sessionId = await manager.createSession({
      cwd,
      provider: { providerId: 'mock', apiFormat: 'anthropic', apiKey: 'x', defaultModel: 'm' },
      modelClientFactory: () =>
        scriptedClient([
          [
            { type: 'message_start', id: 'm' },
            { type: 'content_start', blockIndex: 0, blockType: 'text' },
            { type: 'text_delta', blockIndex: 0, delta: 'ok' },
            { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } },
          ],
        ]),
      model: 'm',
    })

    await manager.getRunner(sessionId)!.sendUserMessage('hi')
    const all = await manager.replaySince(sessionId, 0)
    expect(all.length).toBeGreaterThan(3)
    const afterThird = await manager.replaySince(sessionId, 3)
    expect(afterThird.every(e => e.seq > 3)).toBe(true)
    expect(afterThird.length).toBe(all.filter(e => e.seq > 3).length)
  })
})
