import { describe, test, expect, beforeEach, afterEach } from 'bun:test'
import { mkdtempSync, rmSync, mkdirSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { SessionManager } from '../src/runtime/server/SessionManager.ts'
import { swarmEnabled } from '../src/runtime/swarm/flags.ts'
import type { ModelClient, ModelStreamEvent } from '../src/runtime/proxy/types.ts'

let dir: string
let oldFlag: string | undefined

beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), 'mutark-legacy-'))
  mkdirSync(join(dir, 'proj'), { recursive: true })
  oldFlag = process.env.MUTARK_SWARM
  process.env.MUTARK_SWARM = '0'
})
afterEach(() => {
  if (oldFlag === undefined) delete process.env.MUTARK_SWARM
  else process.env.MUTARK_SWARM = oldFlag
  rmSync(dir, { recursive: true, force: true })
})

const client: ModelClient = {
  async *stream(): AsyncGenerator<ModelStreamEvent> {
    yield { type: 'message_start', id: 'm' }
    yield { type: 'content_start', blockIndex: 0, blockType: 'text' }
    yield { type: 'text_delta', blockIndex: 0, delta: 'ok' }
    yield { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } }
  },
}

describe('legacy 守卫', () => {
  test('flag 关闭时默认不创建 SwarmManager，legacy 工具池不变', async () => {
    expect(swarmEnabled()).toBe(false)
    const manager = new SessionManager(dir)
    try {
      const id = await manager.createSession({
        cwd: join(dir, 'proj'),
        provider: { providerId: 'test', apiFormat: 'anthropic', apiKey: 'x', defaultModel: 'test' },
        model: 'test',
        modelClientFactory: () => client,
      })
      expect(manager.getSwarm(id)).toBeUndefined()
    } finally {
      manager.close()
    }
  })
})
