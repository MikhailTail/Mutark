import { describe, test, expect, beforeEach, afterEach } from 'bun:test'
import { mkdtempSync, rmSync, mkdirSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { SessionManager } from '../src/runtime/server/SessionManager.ts'
import type { ModelClient, ModelRequest, ModelStreamEvent } from '../src/runtime/proxy/types.ts'

let baseDir: string
let cwd: string
let manager: SessionManager
let sid: string
let oldFlag: string | undefined
let oldInterval: string | undefined

function makeClient() {
  let calls = 0
  const client: ModelClient = {
    async *stream(req: ModelRequest): AsyncGenerator<ModelStreamEvent> {
      if (req.system.includes('@monitor')) calls++
      yield { type: 'message_start', id: 'm' }
      yield { type: 'content_start', blockIndex: 0, blockType: 'text' }
      yield { type: 'text_delta', blockIndex: 0, delta: 'ok' }
      yield { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } }
    },
  }
  return { client, calls: () => calls }
}

async function waitFor(fn: () => Promise<boolean>, timeoutMs = 2000): Promise<void> {
  const start = Date.now()
  while (Date.now() - start < timeoutMs) {
    if (await fn()) return
    await Bun.sleep(10)
  }
  throw new Error('waitFor 超时')
}

beforeEach(async () => {
  baseDir = mkdtempSync(join(tmpdir(), 'mutark-mon-'))
  cwd = join(baseDir, 'proj')
  mkdirSync(cwd, { recursive: true })
  oldFlag = process.env.MUTARK_SWARM
  oldInterval = process.env.MUTARK_SWARM_MONITOR_MS
  process.env.MUTARK_SWARM = '1'
  process.env.MUTARK_SWARM_MONITOR_MS = '25'
})

afterEach(async () => {
  await manager?.shutdown().catch(() => {})
  if (oldFlag === undefined) delete process.env.MUTARK_SWARM
  else process.env.MUTARK_SWARM = oldFlag
  if (oldInterval === undefined) delete process.env.MUTARK_SWARM_MONITOR_MS
  else process.env.MUTARK_SWARM_MONITOR_MS = oldInterval
  rmSync(baseDir, { recursive: true, force: true })
})

describe('monitor 停滞检测（假时钟间隔）', () => {
  test('静默 swarm 会被 monitor tick；[done] 后休眠', async () => {
    const routed = makeClient()
    manager = new SessionManager(baseDir)
    sid = await manager.createSession({
      cwd,
      provider: { providerId: 'test', apiFormat: 'anthropic', apiKey: 'x', defaultModel: 'test' },
      model: 'test',
      modelClientFactory: () => routed.client,
    })
    const swarm = manager.getSwarm(sid)!
    await swarm.startSwarm({ title: 'monitor test' })
    await swarm.add(
      { name: 'monitor', brief: 'watch for stalls', role: 'monitor' },
      { name: 'coordinator', role: 'coordinator' },
    )
    // add 会触发 monitor 首回合；随后 timer tick
    // stream 入口就会计数，等本轮状态也写回后再检查停表行为。
    await waitFor(async () => routed.calls() >= 2 &&
      (await swarm.snapshotFull()).members.find(m => m.name === 'monitor')?.state === 'waiting')

    // 协调者发 [done]（不带 @）→ 停止 timer
    await swarm.post('coordinator', '[done] all work complete')
    await Bun.sleep(60)
    const afterDone = routed.calls()
    expect(afterDone).toBeGreaterThanOrEqual(2)
    await Bun.sleep(120)
    expect(routed.calls()).toBe(afterDone)
  })
})
