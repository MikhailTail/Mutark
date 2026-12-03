import { describe, test, expect } from 'bun:test'
import { z } from 'zod'
import { runAgentTurn, type AgentLoopEvent } from '../src/runtime/loop/AgentStateMachine.ts'
import type { Tool, ToolResult } from '../src/runtime/tools/Tool.ts'
import type { ChatMessage, ModelClient, ModelRequest, ModelStreamEvent } from '../src/runtime/proxy/types.ts'

function scriptedClient(scripts: ModelStreamEvent[][]): { client: ModelClient; calls: () => number } {
  let turn = 0
  return {
    client: {
      async *stream(_req: ModelRequest): AsyncGenerator<ModelStreamEvent> {
        const evs = scripts[turn++] ?? []
        for (const e of evs) yield e
      },
    },
    calls: () => turn,
  }
}

const waitCall = (id = 'w1'): ModelStreamEvent[] => [
  { type: 'message_start', id: 'm' },
  { type: 'tool_use_start', blockIndex: 0, id, name: 'swarm_wait' },
  { type: 'tool_use_complete', blockIndex: 0, id, name: 'swarm_wait', input: { since: 0 } },
  { type: 'message_complete', stopReason: 'tool_use', usage: { inputTokens: 1, outputTokens: 1 } },
]

const textReply = (t: string): ModelStreamEvent[] => [
  { type: 'message_start', id: 'm' },
  { type: 'content_start', blockIndex: 0, blockType: 'text' },
  { type: 'text_delta', blockIndex: 0, delta: t },
  { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } },
]

function terminalTool(kind: 'wait' | 'stop', name = 'swarm_wait'): Tool<Record<string, unknown>> {
  return {
    name,
    description: 'test terminal tool',
    category: 'read',
    isReadOnly: true,
    isFence: true,
    isTerminal: true,
    inputSchema: z.object({ since: z.number().optional() }),
    async execute(): Promise<ToolResult> {
      return { content: 'PARKED', isError: false, terminal: { kind, since: 0 } }
    },
  }
}

function depsFor(
  tools: Tool<any>[],
  client: ModelClient,
  events: AgentLoopEvent[],
  messages: ChatMessage[],
) {
  return {
    modelClient: client,
    allTools: tools,
    toolSpec: {},
    isSubAgent: false,
    cwd: process.cwd(),
    agentId: 'test',
    systemPrompt: 'sys',
    model: 'm',
    maxTokens: 100,
    getMessages: () => messages,
    appendMessages: (m: ChatMessage[]) => messages.push(...m),
    estimateTokens: () => 0,
    requestPermission: async () => ({ allowed: true }),
    emit: (e: AgentLoopEvent) => events.push(e),
    signal: new AbortController().signal,
  }
}

describe('terminal 工具（swarm_wait park 语义）', () => {
  test('wait：追加 tool_result 后立即结束回合，不再请求模型', async () => {
    const { client, calls } = scriptedClient([waitCall(), textReply('不应被执行')])
    const events: AgentLoopEvent[] = []
    const messages: ChatMessage[] = []
    const outcome = await runAgentTurn(depsFor([terminalTool('wait')], client, events, messages))
    expect(outcome.kind).toBe('idle')
    expect(outcome.terminal?.kind).toBe('wait')
    expect(calls()).toBe(1)
    expect(events.filter(e => e.type === 'tool_result')).toHaveLength(1)
    expect(events.some(e => e.type === 'status' && e.status === 'idle')).toBe(true)
    // 协议完整性：tool_result 已追加为 user 消息
    const last = messages[messages.length - 1]
    expect(last?.content[0]?.type).toBe('tool_result')
  })

  test('stop：正常结束（done）', async () => {
    const { client, calls } = scriptedClient([waitCall(), textReply('x')])
    const events: AgentLoopEvent[] = []
    const messages: ChatMessage[] = []
    const outcome = await runAgentTurn(depsFor([terminalTool('stop')], client, events, messages))
    expect(outcome.kind).toBe('done')
    expect(calls()).toBe(1)
    expect(events.some(e => e.type === 'status' && e.status === 'done')).toBe(true)
  })

  test('同一批里的其他工具结果也会回填', async () => {
    const echo: Tool<{}> = {
      name: 'Echo',
      description: 'echo',
      category: 'read',
      isReadOnly: true,
      inputSchema: z.object({}),
      async execute(): Promise<ToolResult> {
        return { content: 'echo-ok', isError: false }
      },
    }
    const batch: ModelStreamEvent[] = [
      { type: 'message_start', id: 'm' },
      { type: 'tool_use_start', blockIndex: 0, id: 'e1', name: 'Echo' },
      { type: 'tool_use_complete', blockIndex: 0, id: 'e1', name: 'Echo', input: {} },
      { type: 'tool_use_start', blockIndex: 1, id: 'w1', name: 'swarm_wait' },
      { type: 'tool_use_complete', blockIndex: 1, id: 'w1', name: 'swarm_wait', input: { since: 0 } },
      { type: 'message_complete', stopReason: 'tool_use', usage: { inputTokens: 1, outputTokens: 1 } },
    ]
    const { client, calls } = scriptedClient([batch, textReply('x')])
    const events: AgentLoopEvent[] = []
    const messages: ChatMessage[] = []
    const outcome = await runAgentTurn(depsFor([echo, terminalTool('wait')], client, events, messages))
    expect(outcome.kind).toBe('idle')
    expect(calls()).toBe(1)
    const results = events.filter(e => e.type === 'tool_result') as Array<{
      type: 'tool_result'
      toolUseId: string
      content: string
    }>
    expect(results.map(r => r.toolUseId).sort()).toEqual(['e1', 'w1'])
    expect(results.find(r => r.toolUseId === 'e1')?.content).toBe('echo-ok')
  })
})
