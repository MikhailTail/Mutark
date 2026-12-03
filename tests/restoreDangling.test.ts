import { describe, test, expect } from 'bun:test'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { EventLog } from '../src/runtime/persist/jsonl.ts'
import { SessionRunner } from '../src/runtime/loop/SessionRunner.ts'
import type { ModelClient } from '../src/runtime/proxy/types.ts'

describe('restore：悬空 tool_use 收尾', () => {
  test('末尾 assistant 有未回答的 tool_use 时补一条中断的 tool_result', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'mutark-restore-'))
    const log = new EventLog(dir, 's1')
    await log.init()
    await log.append('user_message', { text: '做点事' })
    await log.append('assistant_message', {
      message: { role: 'assistant', content: [{ type: 'tool_use', id: 'tu1', name: 'Bash', input: { command: 'x' } }] },
    })
    // 故意不写 tool_result：模拟计划挂起/崩溃退出

    const runner = new SessionRunner({
      sessionId: 's1', cwd: dir, modelClient: {} as ModelClient, tools: [], toolSpec: {},
      systemPrompt: '', model: 'm', maxTokens: 100, contextWindow: 200_000,
      eventLog: log, onEvent: () => {},
    })
    await runner.restore()
    const msgs = (runner as any).messages as any[]
    const last = msgs[msgs.length - 1]
    // 末尾应是一条 user 的 tool_result（补齐中断），而不是悬空 assistant tool_use
    expect(last.role).toBe('user')
    expect(last.content[0].type).toBe('tool_result')
    expect(last.content[0].tool_use_id).toBe('tu1')
    expect(last.content[0].is_error).toBe(true)

    rmSync(dir, { recursive: true, force: true })
  })
})
