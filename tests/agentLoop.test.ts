import { describe, test, expect } from 'bun:test'
import { z } from 'zod'
import type { ModelClient, ModelRequest, ModelStreamEvent, ChatMessage } from '../src/runtime/proxy/types.ts'
import { runAgentTurn, type AgentLoopEvent } from '../src/runtime/loop/AgentStateMachine.ts'
import type { Tool } from '../src/runtime/tools/Tool.ts'

/** 按脚本依次产出的 mock 模型客户端 */
function scriptedClient(scripts: ModelStreamEvent[][]): ModelClient {
  let turn = 0
  return {
    async *stream(_req: ModelRequest): AsyncGenerator<ModelStreamEvent> {
      const evs = scripts[turn++] ?? []
      for (const e of evs) yield e
    },
  }
}

function textReply(text: string): ModelStreamEvent[] {
  return [
    { type: 'message_start', id: 'm' },
    { type: 'content_start', blockIndex: 0, blockType: 'text' },
    { type: 'text_delta', blockIndex: 0, delta: text },
    { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 10, outputTokens: 5 } },
  ]
}

function toolCallReply(id: string, name: string, input: Record<string, unknown>): ModelStreamEvent[] {
  return [
    { type: 'message_start', id: 'm' },
    { type: 'tool_use_start', blockIndex: 0, id, name },
    { type: 'tool_use_complete', blockIndex: 0, id, name, input },
    { type: 'message_complete', stopReason: 'tool_use', usage: { inputTokens: 10, outputTokens: 5 } },
  ]
}

describe('runAgentTurn', () => {
  test('无工具调用：一轮结束进入 done', async () => {
    const messages: ChatMessage[] = [{ role: 'user', content: [{ type: 'text', text: 'hi' }] }]
    const events: AgentLoopEvent[] = []
    await runAgentTurn({
      modelClient: scriptedClient([textReply('hello')]),
      allTools: [],
      toolSpec: {},
      isSubAgent: false,
      cwd: '/tmp',
      agentId: 'a',
      systemPrompt: 'sys',
      model: 'm',
      maxTokens: 100,
      getMessages: () => messages,
      appendMessages: m => messages.push(...m),
      estimateTokens: () => 100,
      requestPermission: async () => ({ allowed: true }),
      emit: e => events.push(e),
      signal: new AbortController().signal,
    })
    expect(events.some(e => e.type === 'status' && e.status === 'done')).toBe(true)
    expect(messages.length).toBe(2) // user + assistant
  })

  test('工具调用 → 执行 → 再调模型 → 结束', async () => {
    const readTool: Tool<any> = {
      name: 'Read',
      description: '',
      category: 'read',
      isReadOnly: true,
      inputSchema: z.object({}),
      async execute() {
        return 'file content'
      },
    }
    let executed = false
    readTool.execute = async () => {
      executed = true
      return { content: 'file content', isError: false }
    }

    const messages: ChatMessage[] = [{ role: 'user', content: [{ type: 'text', text: 'read a file' }] }]
    const events: AgentLoopEvent[] = []
    await runAgentTurn({
      modelClient: scriptedClient([
        toolCallReply('t1', 'Read', {}),
        textReply('done reading'),
      ]),
      allTools: [
        readTool,
        {
          name: 'Agent',
          description: '',
          category: 'write',
          isReadOnly: false,
          inputSchema: z.object({}),
          async execute() {
            return 'no'
          },
        },
      ],
      toolSpec: {},
      isSubAgent: false,
      cwd: '/tmp',
      agentId: 'a',
      systemPrompt: 'sys',
      model: 'm',
      maxTokens: 100,
      getMessages: () => messages,
      appendMessages: m => messages.push(...m),
      estimateTokens: () => 100,
      requestPermission: async () => ({ allowed: true }),
      emit: e => events.push(e),
      signal: new AbortController().signal,
    })
    expect(executed).toBe(true)
    expect(events.some(e => e.type === 'tool_result' && !e.isError)).toBe(true)
    expect(events.some(e => e.type === 'status' && e.status === 'done')).toBe(true)
  })

  test('写工具被权限拒绝时不执行，结果标记 error', async () => {
    let writeExecuted = false
    const writeTool: Tool<any> = {
      name: 'Write',
      description: '',
      category: 'write',
      isReadOnly: false,
      inputSchema: z.object({}),
      async execute() {
        writeExecuted = true
        return { content: 'written', isError: false }
      },
    }
    const messages: ChatMessage[] = [{ role: 'user', content: [{ type: 'text', text: 'write' }] }]
    const events: AgentLoopEvent[] = []
    await runAgentTurn({
      modelClient: scriptedClient([
        toolCallReply('t1', 'Write', {}),
        textReply('stopped'),
      ]),
      allTools: [writeTool],
      toolSpec: {},
      isSubAgent: false,
      cwd: '/tmp',
      agentId: 'a',
      systemPrompt: 'sys',
      model: 'm',
      maxTokens: 100,
      getMessages: () => messages,
      appendMessages: m => messages.push(...m),
      estimateTokens: () => 100,
      requestPermission: async () => ({ allowed: false, denyMessage: '用户拒绝' }),
      emit: e => events.push(e),
      signal: new AbortController().signal,
    })
    expect(writeExecuted).toBe(false)
    expect(events.some(e => e.type === 'status' && e.status === 'awaiting_permission')).toBe(true)
    expect(events.some(e => e.type === 'tool_result' && e.isError)).toBe(true)
  })
})
