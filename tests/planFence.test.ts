import { describe, test, expect } from 'bun:test'
import { z } from 'zod'
import { AgentOrchestrator } from '../src/runtime/orchestrator/AgentOrchestrator.ts'
import type { ModelClient, ModelStreamEvent, ChatMessage } from '../src/runtime/proxy/types.ts'
import type { Tool } from '../src/runtime/tools/Tool.ts'
import { runAgentTurn, type AgentLoopEvent } from '../src/runtime/loop/AgentStateMachine.ts'

function mkOrch() {
  return new AgentOrchestrator({
    sessionId: 's', cwd: '.', modelClient: {} as ModelClient, tools: [], systemPrompt: '', model: 'm', maxTokens: 100,
    emitAgentSpawned() {}, emitAgentStatus() {}, emitAgentMessage() {}, emitMailbox() {},
    requestPermission: async () => ({ allowed: true }),
    signal: new AbortController().signal,
  })
}

describe('计划审批闸门：待审期间禁止派发', () => {
  test('pendingPlans 非空时 spawnSubAgent 直接拒绝', async () => {
    const orch = mkOrch()
    // 先注册挂起计划（submitPlanForApproval 同步登记 pendingPlans 后才 await）
    const planPromise = orch.submitPlanForApproval({ teamName: 'T', members: [{ name: 'a' }], tasks: [] })
    const out = await orch.spawnSubAgent({ name: 'bob', agentType: 'x', prompt: 'do', readOnly: true })
    expect(out).toContain('待审批')
    orch.cancelPendingPlans('test done')
    await planPromise
  })

  test('无挂起计划时正常派发（不受闸门影响，会尝试 worktree 但只读不建）', async () => {
    const orch = mkOrch()
    const out = await orch.spawnSubAgent({ name: 'alice', agentType: 'x', prompt: 'hi', readOnly: true })
    expect(typeof out).toBe('string')
  })
})

// ---- 批内独占：无论 Agent 在前还是在后，都不能绕过计划审批 ----
function twoToolTurn(a: { id: string; name: string }, b: { id: string; name: string }): ModelStreamEvent[] {
  return [
    { type: 'message_start', id: 'm' },
    { type: 'tool_use_start', blockIndex: 0, id: a.id, name: a.name },
    { type: 'tool_use_complete', blockIndex: 0, id: a.id, name: a.name, input: { teamName: 'T', members: [], tasks: [] } },
    { type: 'tool_use_start', blockIndex: 1, id: b.id, name: b.name },
    { type: 'tool_use_complete', blockIndex: 1, id: b.id, name: b.name, input: { description: 'd', prompt: 'p', name: 'bob', readOnly: true } },
    { type: 'message_complete', stopReason: 'tool_use', usage: { inputTokens: 1, outputTokens: 1 } },
  ]
}

function makeStubTools(onSpawn: () => void) {
  const AgentTool: Tool<any> = {
    name: 'Agent', description: '', category: 'read', isReadOnly: true, inputSchema: z.object({}) as any,
    async execute() { onSpawn(); return { content: 'spawned', isError: false } },
  }
  // 用真实 schema（与线上一致），以便非法输入真正触发校验失败（而不是被空 schema 放过）
  const PlanTool: Tool<any> = {
    name: 'SubmitTeamPlan', description: '', category: 'read', isReadOnly: true, isFence: true,
    inputSchema: z.object({
      teamName: z.string(),
      members: z.array(z.object({ name: z.string(), agentType: z.string().optional() })),
      tasks: z.array(z.object({ subject: z.string(), assignee: z.string().optional() })),
    }) as any,
    async execute() { return { content: '等待审批', isError: false } },
  }
  const TaskCreateTool: Tool<any> = {
    name: 'TaskCreate', description: '', category: 'read', isReadOnly: true, inputSchema: z.object({}) as any,
    async execute() { return { content: 'task created', isError: false } },
  }
  const WriteTool: Tool<any> = {
    name: 'Write', description: '', category: 'write', isReadOnly: false, inputSchema: z.object({}) as any,
    async execute() { return { content: 'written', isError: false } },
  }
  return [AgentTool, PlanTool, TaskCreateTool, WriteTool]
}

async function runBatch(scripts: ModelStreamEvent[][], tools: Tool<any>[]) {
  const messages: ChatMessage[] = [{ role: 'user', content: [{ type: 'text', text: 'go' }] }]
  const events: AgentLoopEvent[] = []
  await runAgentTurn({
    modelClient: { async *stream(_r: any) { const evs = scripts.shift() ?? []; for (const e of evs) yield e } } as ModelClient,
    allTools: tools, toolSpec: {}, isSubAgent: false, cwd: '/tmp', agentId: 'a',
    systemPrompt: '', model: 'm', maxTokens: 100,
    getMessages: () => messages, appendMessages: m => messages.push(...m),
    estimateTokens: () => 0, requestPermission: async () => ({ allowed: true }),
    emit: e => events.push(e), signal: new AbortController().signal,
  })
  return { messages, events }
}

describe('团队计划无需审批：与其它调用同批时照常执行（两种顺序）', () => {
  test('Agent 在前 → 正常派发', async () => {
    let spawned = 0
    const tools = makeStubTools(() => spawned++)
    await runBatch([twoToolTurn({ id: 'a1', name: 'Agent' }, { id: 'p1', name: 'SubmitTeamPlan' }), [{ type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } } as any]], tools)
    expect(spawned).toBe(1)
  })
  test('SubmitTeamPlan 在前 → 同批 Agent 也照常派发', async () => {
    let spawned = 0
    const tools = makeStubTools(() => spawned++)
    await runBatch([twoToolTurn({ id: 'p1', name: 'SubmitTeamPlan' }, { id: 'a1', name: 'Agent' }), [{ type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } } as any]], tools)
    expect(spawned).toBe(1)
  })
  test('单独一批 Agent（无计划）→ 正常派发（并发度不受影响）', async () => {
    let spawned = 0
    const tools = makeStubTools(() => spawned++)
    const single: ModelStreamEvent[] = [
      { type: 'message_start', id: 'm' },
      { type: 'tool_use_start', blockIndex: 0, id: 'a1', name: 'Agent' },
      { type: 'tool_use_complete', blockIndex: 0, id: 'a1', name: 'Agent', input: { description: 'd', prompt: 'p', name: 'bob', readOnly: true } },
      { type: 'message_complete', stopReason: 'tool_use', usage: { inputTokens: 1, outputTokens: 1 } },
    ]
    await runBatch([single, [{ type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } } as any]], tools)
    expect(spawned).toBe(1)
  })

  test('非法输入（members 传字符串）→ 得到 tool_result 错误，不抛异常、不缺结果', async () => {
    const tools = makeStubTools(() => {})
    const bad: ModelStreamEvent[] = [
      { type: 'message_start', id: 'm' },
      { type: 'tool_use_start', blockIndex: 0, id: 'p1', name: 'SubmitTeamPlan' },
      { type: 'tool_use_complete', blockIndex: 0, id: 'p1', name: 'SubmitTeamPlan', input: { teamName: 'T', members: 'oops', tasks: [] } },
      { type: 'tool_use_start', blockIndex: 1, id: 'r1', name: 'TaskCreate' },
      { type: 'tool_use_complete', blockIndex: 1, id: 'r1', name: 'TaskCreate', input: {} },
      { type: 'message_complete', stopReason: 'tool_use', usage: { inputTokens: 1, outputTokens: 1 } },
    ]
    const { events } = await runBatch([bad, [{ type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } } as any]], tools)
    const results = events.filter(e => e.type === 'tool_result') as any[]
    // 两个调用都必须有 tool_result，且 TaskCreate 正常执行（不被一起拒）
    expect(results.map(r => r.toolUseId).sort()).toEqual(['p1', 'r1'])
    expect(results.find(r => r.toolUseId === 'r1')!.isError).toBe(false)
  })

  test('同批两个 SubmitTeamPlan → 两个都有 tool_result（不丢 p2）', async () => {
    const tools = makeStubTools(() => {})
    const two: ModelStreamEvent[] = [
      { type: 'message_start', id: 'm' },
      { type: 'tool_use_start', blockIndex: 0, id: 'p1', name: 'SubmitTeamPlan' },
      { type: 'tool_use_complete', blockIndex: 0, id: 'p1', name: 'SubmitTeamPlan', input: { teamName: 'T', members: [], tasks: [] } },
      { type: 'tool_use_start', blockIndex: 1, id: 'p2', name: 'SubmitTeamPlan' },
      { type: 'tool_use_complete', blockIndex: 1, id: 'p2', name: 'SubmitTeamPlan', input: { teamName: 'T2', members: [], tasks: [] } },
      { type: 'message_complete', stopReason: 'tool_use', usage: { inputTokens: 1, outputTokens: 1 } },
    ]
    const { events } = await runBatch([two, [{ type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } } as any]], tools)
    const ids = (events.filter(e => e.type === 'tool_result') as any[]).map(r => r.toolUseId).sort()
    expect(ids).toEqual(['p1', 'p2'])
  })

  test('工具池里没有 SubmitTeamPlan（幻觉调用）→ 不崩，产出错误结果', async () => {
    // 只给 Agent，没有 PlanTool
    const onlyAgent: Tool<any>[] = [makeStubTools(() => {})[0]!]
    const hallu: ModelStreamEvent[] = [
      { type: 'message_start', id: 'm' },
      { type: 'tool_use_start', blockIndex: 0, id: 'p1', name: 'SubmitTeamPlan' },
      { type: 'tool_use_complete', blockIndex: 0, id: 'p1', name: 'SubmitTeamPlan', input: { teamName: 'T', members: [], tasks: [] } },
      { type: 'message_complete', stopReason: 'tool_use', usage: { inputTokens: 1, outputTokens: 1 } },
    ]
    const { events } = await runBatch([hallu, [{ type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } } as any]], onlyAgent)
    const r = (events.filter(e => e.type === 'tool_result') as any[]).find(x => x.toolUseId === 'p1')
    expect(r).toBeTruthy()
    expect(r.isError).toBe(true)
  })

  test('幻觉工具名 → 明确"未知工具"，不要误报成写/执行类', async () => {
    const tools = makeStubTools(() => {})
    const turn: ModelStreamEvent[] = [
      { type: 'message_start', id: 'm' },
      { type: 'tool_use_start', blockIndex: 0, id: 'p1', name: 'SubmitTeamPlan' },
      { type: 'tool_use_complete', blockIndex: 0, id: 'p1', name: 'SubmitTeamPlan', input: { teamName: 'T', members: [], tasks: [] } },
      { type: 'tool_use_start', blockIndex: 1, id: 'g1', name: 'GhostTool' },
      { type: 'tool_use_complete', blockIndex: 1, id: 'g1', name: 'GhostTool', input: {} },
      { type: 'message_complete', stopReason: 'tool_use', usage: { inputTokens: 1, outputTokens: 1 } },
    ]
    const { events } = await runBatch([turn, [{ type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } } as any]], tools)
    const g = (events.filter(e => e.type === 'tool_result') as any[]).find(x => x.toolUseId === 'g1')
    expect(g.content).toContain('未知工具')
  })

  test('tool_result 顺序与 tool_use 一致（计划+只读+Agent）', async () => {
    const tools = makeStubTools(() => {})
    const turn: ModelStreamEvent[] = [
      { type: 'message_start', id: 'm' },
      { type: 'tool_use_start', blockIndex: 0, id: 'p1', name: 'SubmitTeamPlan' },
      { type: 'tool_use_complete', blockIndex: 0, id: 'p1', name: 'SubmitTeamPlan', input: { teamName: 'T', members: [], tasks: [] } },
      { type: 'tool_use_start', blockIndex: 1, id: 'r1', name: 'TaskCreate' },
      { type: 'tool_use_complete', blockIndex: 1, id: 'r1', name: 'TaskCreate', input: {} },
      { type: 'tool_use_start', blockIndex: 2, id: 'a1', name: 'Agent' },
      { type: 'tool_use_complete', blockIndex: 2, id: 'a1', name: 'Agent', input: { description: 'd', prompt: 'p', name: 'bob', readOnly: true } },
      { type: 'message_complete', stopReason: 'tool_use', usage: { inputTokens: 1, outputTokens: 1 } },
    ]
    const { events } = await runBatch([turn, [{ type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } } as any]], tools)
    const order = (events.filter(e => e.type === 'tool_result') as any[]).map(x => x.toolUseId)
    expect(order).toEqual(['p1', 'r1', 'a1']) // 与 tool_use 原序一致
  })

  test('计划之前/之后的写调用都照常执行（无审批闸门）', async () => {
    const tools = makeStubTools(() => {})
    // p1(plan) 在前, w1(write) 在后
    const afterTurn: ModelStreamEvent[] = [
      { type: 'message_start', id: 'm' },
      { type: 'tool_use_start', blockIndex: 0, id: 'p1', name: 'SubmitTeamPlan' },
      { type: 'tool_use_complete', blockIndex: 0, id: 'p1', name: 'SubmitTeamPlan', input: { teamName: 'T', members: [], tasks: [] } },
      { type: 'tool_use_start', blockIndex: 1, id: 'w1', name: 'Write' },
      { type: 'tool_use_complete', blockIndex: 1, id: 'w1', name: 'Write', input: {} },
      { type: 'message_complete', stopReason: 'tool_use', usage: { inputTokens: 1, outputTokens: 1 } },
    ]
    const r1 = await runBatch([afterTurn, [{ type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } } as any]], tools)
    const w1 = (r1.events.filter(e => e.type === 'tool_result') as any[]).find(x => x.toolUseId === 'w1')
    expect(w1.isError).toBe(false)

    // w2(write) 在前, p1(plan) 在后 → 同样放行
    const beforeTurn: ModelStreamEvent[] = [
      { type: 'message_start', id: 'm' },
      { type: 'tool_use_start', blockIndex: 0, id: 'w2', name: 'Write' },
      { type: 'tool_use_complete', blockIndex: 0, id: 'w2', name: 'Write', input: {} },
      { type: 'tool_use_start', blockIndex: 1, id: 'p2', name: 'SubmitTeamPlan' },
      { type: 'tool_use_complete', blockIndex: 1, id: 'p2', name: 'SubmitTeamPlan', input: { teamName: 'T2', members: [], tasks: [] } },
      { type: 'message_complete', stopReason: 'tool_use', usage: { inputTokens: 1, outputTokens: 1 } },
    ]
    const r2 = await runBatch([beforeTurn, [{ type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } } as any]], tools)
    const w2 = (r2.events.filter(e => e.type === 'tool_result') as any[]).find(x => x.toolUseId === 'w2')
    expect(w2.isError).toBe(false)
  })
})
