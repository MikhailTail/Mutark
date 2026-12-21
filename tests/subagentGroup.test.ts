import { afterEach, describe, expect, test } from 'bun:test'
import { AgentRegistry } from '../src/runtime/agents/registry.ts'
import { AgentOrchestrator } from '../src/runtime/orchestrator/AgentOrchestrator.ts'
import { createOrchestratorTools } from '../src/runtime/orchestrator/orchestratorTools.ts'
import { orchestrateTools } from '../src/runtime/tools/orchestrator.ts'
import type { AgentSpawnedPayload } from '../src/runtime/shared/events.ts'
import { useSessionStore } from '../desktop/src/stores/sessionStore'
import { agentChatItems, agentRunForItem, useTeamStore } from '../desktop/src/stores/teamStore'

const team = useTeamStore.getState()
const chat = useSessionStore.getState()
const bucket = (session: string) => useTeamStore.getState().buckets[session]!
function call(session: string, id: string) {
  chat.openSession(session)
  chat.addToolCall(session, id, 'Agent', { name: 'reader', description: '检查事件', subagent_type: 'Explore' })
  return useSessionStore.getState().buckets[session]!.items.at(-1)!
}

afterEach(() => {
  for (const session of ['agent-a', 'agent-b']) {
    team.removeSession(session)
    chat.closeSession(session)
  }
})

describe('子代理派发及聊天记录', () => {
  test('并行 Agent 工具分别传递调用 ID，同名复用保留成员 ID，普通跟进不派发', async () => {
    const spawned: AgentSpawnedPayload[] = []
    const ctx = { cwd: process.cwd(), agentId: 'main', signal: new AbortController().signal }
    const orch = new AgentOrchestrator({
      ...ctx, sessionId: 'agent-a', model: 'mock', systemPrompt: '', maxTokens: 50, tools: [],
      modelClient: {
        async *stream() {
          yield { type: 'message_start', id: 'm' }
          yield { type: 'content_start', blockIndex: 0, blockType: 'text' }
          yield { type: 'text_delta', blockIndex: 0, delta: '报告' }
          yield { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } }
        },
      },
      emitAgentSpawned: p => spawned.push(p), emitAgentStatus() {}, emitAgentMessage() {}, emitMailbox() {},
      requestPermission: async () => ({ allowed: true }),
    })
    const tools = createOrchestratorTools(orch, new AgentRegistry(ctx.cwd))
    const agent = (toolUseId: string, name: string) => ({
      name: 'Agent', toolUseId, input: { name, description: '检查', prompt: '检查', readOnly: true, subagent_type: 'Explore' },
    })
    try {
      await orchestrateTools([agent('a', 'reader'), agent('b', 'other')], tools, ctx)
      await orchestrateTools([agent('c', 'reader')], tools, ctx)
      await orch.sendToAgent(spawned[0]!.agentId, '跟进')
      expect(spawned.map(p => [p.name, p.parentToolUseId])).toEqual([['reader', 'a'], ['other', 'b'], ['reader', 'c']])
      expect(spawned[0]!.agentId).toBe(spawned[2]!.agentId)
      expect(spawned[0]!.agentId).not.toBe(spawned[1]!.agentId)
      expect(ctx).not.toHaveProperty('toolUseId')
    } finally {
      await orch.dispose()
    }
  })

  test('逆序派发、部分完成和跨会话同名同 ID 不串联', () => {
    const first = call('agent-a', '1')
    const second = call('agent-a', '2')
    const other = call('agent-b', '1')
    team.upsertAgent('agent-a', { agentId: 'y', parentToolUseId: '2', status: 'running' })
    const spawn = { agentId: 'x', name: 'reader', parentToolUseId: '1', status: 'running' }
    team.upsertAgent('agent-a', spawn)
    team.upsertAgent('agent-b', spawn)
    team.addAgentMessage('agent-a', 'x', { kind: 'assistant_text', text: '仅 A' })
    team.setAgentStatus('agent-a', 'x', 'failed', '超出轮数')
    team.upsertAgent('agent-a', spawn)
    team.setAgentStatus('agent-b', 'x', 'killed', '已手动停止')
    expect(agentRunForItem(bucket('agent-a'), first)?.agent.detail).toBe('超出轮数')
    expect(agentRunForItem(bucket('agent-a'), second)?.agent.status).toBe('running')
    expect(agentRunForItem(bucket('agent-b'), other)?.messages).toEqual([])
    expect(agentRunForItem(bucket('agent-b'), other)?.agent.detail).toBe('已手动停止')
    expect(agentRunForItem(bucket('agent-b'), first)).toBeUndefined()
  })

  test('复用成员及父调用 ID 时按原始工具行保存记录，唤醒只更新团队页', () => {
    const first = call('agent-a', 'call_0')
    const spawn = { agentId: 'x', parentToolUseId: 'call_0' }
    team.upsertAgent('agent-a', spawn)
    team.addAgentMessage('agent-a', 'x', { kind: 'assistant_text', text: '第一份报告' })
    team.setAgentStatus('agent-a', 'x', 'completed')
    team.addAgentMessage('agent-a', 'x', { kind: 'user', text: '自动唤醒' })
    team.setAgentStatus('agent-a', 'x', 'running')
    team.setAgentStatus('agent-a', 'x', 'completed')
    const second = call('agent-a', 'call_0')
    team.upsertAgent('agent-a', spawn)
    team.addAgentMessage('agent-a', 'x', { kind: 'assistant_text', text: '第二份报告' })
    team.setAgentStatus('agent-a', 'x', 'failed', '第二次失败')
    const a = bucket('agent-a')
    expect(agentRunForItem(a, first)?.agent.status).toBe('completed')
    expect(agentRunForItem(a, first)?.messages.map(m => m.text)).toEqual(['第一份报告'])
    expect(agentRunForItem(a, second)?.messages.map(m => m.text)).toEqual(['第二份报告'])
    expect(a.agentMessages.x).toHaveLength(3)
    team.resetSession('agent-a')
    expect(agentRunForItem(bucket('agent-a'), first)).toBeUndefined()
  })

  test('旧记录缺少父调用时不按名字猜测', () => {
    const legacy = call('agent-a', 'old')
    team.upsertAgent('agent-a', { agentId: 'x', name: 'reader' })
    team.addAgentMessage('agent-a', 'x', { kind: 'assistant_text', text: '历史' })
    expect(agentRunForItem(bucket('agent-a'), legacy)).toBeUndefined()
  })

  test('子工具结果按 ID 逆序配对，下一轮重复 ID 不覆盖旧结果，孤立结果保留', () => {
    const rows = agentChatItems([
      { kind: 'tool_call', toolUseId: 'a', toolName: 'Read', input: { path: 'events.ts' } },
      { kind: 'tool_call', toolUseId: 'b', toolName: 'Grep' },
      { kind: 'tool_result', toolUseId: 'b', text: 'failed', isError: true },
      { kind: 'tool_result', toolUseId: 'a', text: 'done' },
      { kind: 'tool_call', toolUseId: 'a', toolName: 'Read' },
      { kind: 'tool_result', toolUseId: 'a', text: 'next' },
      { kind: 'tool_result', toolUseId: 'old', text: 'legacy' },
    ])
    expect(rows.map(r => r.result?.content ?? r.text)).toEqual(['done', 'failed', 'next', 'legacy'])
    expect(rows[1]?.result?.isError).toBe(true)
    expect(rows[3]?.kind).toBe('system')
  })
})
