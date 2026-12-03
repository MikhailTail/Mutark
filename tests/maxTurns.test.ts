import { describe, test, expect } from 'bun:test'
import { z } from 'zod'
import { runAgentTurn, resolveMaxSteps, type AgentLoopEvent } from '../src/runtime/loop/AgentStateMachine.ts'
import type { Tool } from '../src/runtime/tools/Tool.ts'
import type { ChatMessage, ModelClient, ModelRequest, ModelStreamEvent } from '../src/runtime/proxy/types.ts'

const toolTurn: ModelStreamEvent[] = [
  { type: 'message_start', id: 'm' },
  { type: 'tool_use_start', blockIndex: 0, id: 't1', name: 'Echo' },
  { type: 'tool_use_complete', blockIndex: 0, id: 't1', name: 'Echo', input: {} },
  { type: 'message_complete', stopReason: 'tool_use', usage: { inputTokens: 1, outputTokens: 1 } },
]

function deps(calls: { n: number }, maxSteps: number) {
  const client: ModelClient = {
    async *stream(_req: ModelRequest): AsyncGenerator<ModelStreamEvent> {
      calls.n++
      for (const e of toolTurn) yield e
    },
  }
  const echo: Tool<{}> = {
    name: 'Echo',
    description: 'echo',
    category: 'read',
    isReadOnly: true,
    inputSchema: z.object({}),
    async execute() {
      return { content: 'ok', isError: false }
    },
  }
  const messages: ChatMessage[] = [{ role: 'user', content: [{ type: 'text', text: 'go' }] }]
  const events: AgentLoopEvent[] = []
  return {
    deps: {
      modelClient: client,
      allTools: [echo],
      toolSpec: {},
      isSubAgent: true,
      cwd: process.cwd(),
      agentId: 'a',
      systemPrompt: '',
      model: 'm',
      maxTokens: 100,
      maxSteps,
      getMessages: () => messages,
      appendMessages: (m: ChatMessage[]) => messages.push(...m),
      estimateTokens: () => 0,
      requestPermission: async () => ({ allowed: true }),
      emit: (e: AgentLoopEvent) => events.push(e),
      signal: new AbortController().signal,
    },
    events,
  }
}

describe('maxTurns（对齐 cc-haha）', () => {
  test('resolveMaxSteps：未设置/0 = 不限制；正数 = 上限', () => {
    expect(resolveMaxSteps(0)).toBe(Number.POSITIVE_INFINITY)
    expect(resolveMaxSteps(-1)).toBe(Number.POSITIVE_INFINITY)
    expect(resolveMaxSteps(12)).toBe(12)
  })

  test('达到上限是安全停止（done + 提示），不是 failed', async () => {
    const calls = { n: 0 }
    const { deps: d, events } = deps(calls, 2)
    const outcome = await runAgentTurn(d)
    expect(outcome.kind).toBe('done')
    expect(outcome.detail).toContain('最大轮数 2')
    expect(calls.n).toBe(2)
    const statuses = events.filter(e => e.type === 'status') as Array<{ status: string; detail?: string }>
    expect(statuses.some(s => s.status === 'failed')).toBe(false)
    expect(statuses.some(s => s.status === 'done' && (s.detail ?? '').includes('最大轮数 2'))).toBe(true)
  })

  test('不限制时按模型行为自然结束（不会因步数报错）', async () => {
    const calls = { n: 0 }
    const client: ModelClient = {
      async *stream(_req: ModelRequest): AsyncGenerator<ModelStreamEvent> {
        calls.n++
        if (calls.n === 1) {
          for (const e of toolTurn) yield e
        } else {
          yield { type: 'message_start', id: 'm' }
          yield { type: 'content_start', blockIndex: 0, blockType: 'text' }
          yield { type: 'text_delta', blockIndex: 0, delta: 'ok' }
          yield { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } }
        }
      },
    }
    const echo: Tool<{}> = {
      name: 'Echo',
      description: 'echo',
      category: 'read',
      isReadOnly: true,
      inputSchema: z.object({}),
      async execute() {
        return { content: 'ok', isError: false }
      },
    }
    const messages: ChatMessage[] = [{ role: 'user', content: [{ type: 'text', text: 'go' }] }]
    const events: AgentLoopEvent[] = []
    const outcome = await runAgentTurn({
      modelClient: client,
      allTools: [echo],
      toolSpec: {},
      isSubAgent: true,
      cwd: process.cwd(),
      agentId: 'a',
      systemPrompt: '',
      model: 'm',
      maxTokens: 100,
      getMessages: () => messages,
      appendMessages: m => messages.push(...m),
      estimateTokens: () => 0,
      requestPermission: async () => ({ allowed: true }),
      emit: e => events.push(e),
      signal: new AbortController().signal,
    })
    expect(outcome.kind).toBe('done')
    expect(calls.n).toBe(2)
  })
})
