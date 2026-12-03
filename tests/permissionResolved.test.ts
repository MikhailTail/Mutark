/**
 * 回归测试：拒绝权限后，permission_resolved 必须落盘（jsonl），
 * 否则会话重开会重放出永远未决的 permission_request，再次要求审批。
 */
import { describe, test, expect } from 'bun:test'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import type { ModelClient, ModelRequest, ModelStreamEvent } from '../src/runtime/proxy/types.ts'
import type { Tool } from '../src/runtime/tools/Tool.ts'
import { SessionRunner } from '../src/runtime/loop/SessionRunner.ts'
import { EventLog } from '../src/runtime/persist/jsonl.ts'
import { z } from 'zod'

function toolCallReply(id: string, name: string, input: Record<string, unknown>): ModelStreamEvent[] {
  return [
    { type: 'message_start', id: 'm' },
    { type: 'tool_use_start', blockIndex: 0, id, name },
    { type: 'tool_use_complete', blockIndex: 0, id, name, input },
    { type: 'message_complete', stopReason: 'tool_use', usage: { inputTokens: 10, outputTokens: 5 } },
  ]
}

function textReply(text: string): ModelStreamEvent[] {
  return [
    { type: 'message_start', id: 'm' },
    { type: 'content_start', blockIndex: 0, blockType: 'text' },
    { type: 'text_delta', blockIndex: 0, delta: text },
    { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 10, outputTokens: 5 } },
  ]
}

function makeClient(scripts: ModelStreamEvent[][]): ModelClient {
  let i = 0
  return {
    async *stream(_req: ModelRequest): AsyncGenerator<ModelStreamEvent> {
      for (const e of scripts[i++] ?? textReply('done')) yield e
    },
  }
}

const writeTool: Tool<any> = {
  name: 'Write',
  description: 'write file',
  category: 'write',
  isReadOnly: false,
  inputSchema: z.object({ path: z.string(), content: z.string() }),
  async execute() {
    return { content: 'ok', isError: false }
  },
}

describe('权限拒绝后 resolved 落盘', () => {
  test('拒绝 → jsonl 里 request 与 resolved 成对', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'mutark-perm-'))
    try {
      const eventLog = new EventLog(dir + '/', 's1')
      await eventLog.init()
      const emitted: string[] = []
      const runner = new SessionRunner({
        sessionId: 's1',
        cwd: dir,
        modelClient: makeClient([toolCallReply('t1', 'Write', { path: 'a.txt', content: 'x' })]),
        tools: [writeTool],
        toolSpec: {},
        systemPrompt: 'sys',
        model: 'm',
        maxTokens: 100,
        permissionMode: 'default',
        eventLog,
        onEvent: e => emitted.push(e.type),
        contextWindow: 200_000,
      })
      await runner.restore()

      // 一旦出现 permission_request，就模拟用户拒绝
      let denied = false
      const runPromise = runner.sendUserMessage('写文件')
      // 轮询 pending 请求
      for (let i = 0; i < 200 && !denied; i++) {
        await new Promise(r => setTimeout(r, 10))
        const pending = runner.getPendingPermissionRequests()
        if (pending.length > 0) {
          runner.resolvePermission({ requestId: pending[0]!.requestId, allowed: false })
          denied = true
        }
      }
      await runPromise
      expect(denied).toBe(true)

      const events = await eventLog.readAll()
      const reqs = events.filter(e => e.type === 'permission_request')
      const ress = events.filter(e => e.type === 'permission_resolved')
      expect(reqs.length).toBeGreaterThanOrEqual(1)
      expect(ress.length).toBe(reqs.length) // 成对，无悬空
      expect((ress[0]!.payload as any).allowed).toBe(false)
    } finally {
      rmSync(dir, { recursive: true, force: true })
    }
  })
})
