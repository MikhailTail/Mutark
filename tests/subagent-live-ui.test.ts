import { afterEach, describe, expect, test } from 'bun:test'
import { z } from 'zod'
import { AgentOrchestrator } from '../src/runtime/orchestrator/AgentOrchestrator.ts'
import type { AgentActivityPayload } from '../src/runtime/shared/events.ts'
import type { Tool } from '../src/runtime/tools/Tool.ts'
import { useSessionStore } from '../desktop/src/stores/sessionStore'
import { agentChatItems, useTeamStore } from '../desktop/src/stores/teamStore'
import { createWsHandler } from '../desktop/src/api/wsDispatcher'
import {
  formatAgentPhase,
  formatToolStep,
  normalizeAgentStatus,
  summarizeAgentLive,
} from '../desktop/src/features/chat/subagentPresentation'

const SESSION_A = 'subagent-live-a'
const SESSION_B = 'subagent-live-b'

afterEach(() => {
  const team = useTeamStore.getState()
  const chat = useSessionStore.getState()
  for (const s of [SESSION_A, SESSION_B]) {
    team.removeSession(s)
    chat.closeSession(s)
  }
})

describe('子代理实时活动流与 UI 展示', () => {
  test('AgentOrchestrator 实时派发 phase / thinking_delta / text_delta / tool_started / tool_preview', async () => {
    const activities: AgentActivityPayload[] = []
    let step = 0
    const mockTool: Tool<{ pattern?: string }> = {
      name: 'Grep',
      description: 'mock grep',
      inputSchema: z.object({ pattern: z.string().optional() }),
      category: 'read',
      isReadOnly: true,
      async execute(_input, ctx) {
        ctx.previewOutput?.('line 1\ncompiling src/App.tsx...')
        return { content: 'ok', isError: false }
      },
    }

    const orch = new AgentOrchestrator({
      cwd: process.cwd(),
      sessionId: SESSION_A,
      signal: new AbortController().signal,
      model: 'mock',
      systemPrompt: '',
      maxTokens: 100,
      tools: [mockTool as Tool],
      modelClient: {
        async *stream() {
          step += 1
          if (step === 1) {
            yield { type: 'message_start', id: 'm1' }
            yield { type: 'content_start', blockIndex: 0, blockType: 'thinking' }
            yield { type: 'thinking_delta', blockIndex: 0, delta: '先检查构建状态' }
            yield { type: 'content_start', blockIndex: 1, blockType: 'tool_use', id: 'tu-1', name: 'Grep' }
            yield { type: 'tool_input_delta', blockIndex: 1, partialJson: '{"pattern":"App"}' }
            yield { type: 'tool_use_complete', blockIndex: 1, id: 'tu-1', name: 'Grep', input: { pattern: 'App' } }
            yield { type: 'message_complete', stopReason: 'tool_use', usage: { inputTokens: 10, outputTokens: 10 } }
          } else {
            yield { type: 'message_start', id: 'm2' }
            yield { type: 'content_start', blockIndex: 0, blockType: 'text' }
            yield { type: 'text_delta', blockIndex: 0, delta: '已完成验证' }
            yield { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 10, outputTokens: 5 } }
          }
        },
      },
      emitAgentSpawned() {},
      emitAgentStatus() {},
      emitAgentMessage() {},
      emitAgentActivity: p => activities.push(p),
      emitMailbox() {},
      requestPermission: async () => ({ allowed: true }),
    })

    try {
      const out = await orch.spawnSubAgent({
        name: 'builder',
        prompt: '运行检查',
        agentType: 'general-purpose',
        readOnly: true,
        parentToolUseId: 'call-parent-1',
      })
      expect(out).toContain('已完成验证')
      const kinds = new Set(activities.map(a => a.kind))
      expect(kinds.has('phase')).toBe(true)
      expect(kinds.has('thinking_delta')).toBe(true)
      expect(kinds.has('text_delta')).toBe(true)
      expect(kinds.has('tool_started')).toBe(true)
      expect(kinds.has('tool_preview')).toBe(true)
      const previewEvt = activities.find(a => a.kind === 'tool_preview')
      expect(previewEvt?.toolUseId).toBe('tu-1')
      expect(previewEvt?.preview).toContain('compiling src/App.tsx...')
    } finally {
      await orch.dispose()
    }
  })

  test('teamStore.applyAgentActivity 注入实时耗时与命令预览，并在结果或终态后清理', () => {
    const team = useTeamStore.getState()
    team.upsertAgent(SESSION_A, { agentId: 'fe-1', name: 'frontend', status: 'running', agentType: 'general-purpose' })
    team.applyAgentActivity(SESSION_A, { agentId: 'fe-1', kind: 'thinking_delta', delta: '规划组件结构' })
    expect(useTeamStore.getState().buckets[SESSION_A]!.liveByAgent['fe-1']?.streamingThinking).toBe(6)

    team.applyAgentActivity(SESSION_A, { agentId: 'fe-1', kind: 'text_delta', delta: '准备修改 TodoBar' })
    expect(useTeamStore.getState().buckets[SESSION_A]!.liveByAgent['fe-1']?.streamingText).toBe('准备修改 TodoBar')

    // 工具调用定稿后清理瞬态流式文本
    team.addAgentMessage(SESSION_A, 'fe-1', {
      kind: 'tool_call',
      toolUseId: 't1',
      toolName: 'Bash',
      input: { command: 'bun run build', description: '构建前端' },
    })
    expect(useTeamStore.getState().buckets[SESSION_A]!.liveByAgent['fe-1']?.streamingText).toBe('')

    // 工具开始与实时预览
    team.applyAgentActivity(SESSION_A, { agentId: 'fe-1', kind: 'tool_started', toolUseId: 't1', startedAt: 123456 })
    team.applyAgentActivity(SESSION_A, {
      agentId: 'fe-1',
      kind: 'tool_preview',
      toolUseId: 't1',
      preview: 'vite v6 building...\n✓ built in 1.2s',
    })

    const bucket1 = useTeamStore.getState().buckets[SESSION_A]!
    const merged = agentChatItems(bucket1.agentMessages['fe-1']!, bucket1.liveByAgent['fe-1'])
    expect(merged[0]?.startedAt).toBe(123456)
    expect(merged[0]?.preview).toContain('✓ built in 1.2s')

    // 工具结果到达后清除 preview
    team.addAgentMessage(SESSION_A, 'fe-1', { kind: 'tool_result', toolUseId: 't1', text: 'done' })
    const bucket2 = useTeamStore.getState().buckets[SESSION_A]!
    expect(bucket2.liveByAgent['fe-1']?.toolPreviews['t1']).toBeUndefined()
    const mergedAfter = agentChatItems(bucket2.agentMessages['fe-1']!, bucket2.liveByAgent['fe-1'])
    expect(mergedAfter[0]?.preview).toBeUndefined()
    expect(mergedAfter[0]?.result?.content).toBe('done')

    // 终态后移除该子代理的 liveByAgent 缓存
    team.setAgentStatus(SESSION_A, 'fe-1', 'completed')
    expect(useTeamStore.getState().buckets[SESSION_A]!.liveByAgent['fe-1']).toBeUndefined()
  })

  test('wsDispatcher 按 sessionId 隔离路由 agent_activity 事件', () => {
    const handlerA = createWsHandler(SESSION_A)
    const handlerB = createWsHandler(SESSION_B)
    try {
      handlerA({
        kind: 'event',
        event: {
          seq: 0,
          ts: Date.now(),
          type: 'agent_activity',
          payload: { agentId: 'worker-1', kind: 'text_delta', delta: '来自会话 A' },
        },
      })
      handlerB({
        kind: 'event',
        event: {
          seq: 0,
          ts: Date.now(),
          type: 'agent_activity',
          payload: { agentId: 'worker-1', kind: 'phase', phase: 'awaiting_permission' },
        },
      })
      expect(useTeamStore.getState().buckets[SESSION_A]?.liveByAgent['worker-1']?.streamingText).toBe('来自会话 A')
      expect(useTeamStore.getState().buckets[SESSION_B]?.liveByAgent['worker-1']?.phase).toBe('awaiting_permission')
      expect(useTeamStore.getState().buckets[SESSION_B]?.liveByAgent['worker-1']?.streamingText).toBe('')
    } finally {
      handlerA.dispose()
      handlerB.dispose()
    }
  })

  test('subagentPresentation 阶段与实时遥测摘要优先级准确', () => {
    expect(normalizeAgentStatus('pending')).toBe('preparing')
    expect(normalizeAgentStatus('running')).toBe('running')
    expect(normalizeAgentStatus('completed')).toBe('completed')

    expect(formatAgentPhase('preparing')).toBe('准备中')
    expect(
      formatAgentPhase('running', {
        phase: 'dispatching_tools',
        streamingText: '',
        streamingThinking: 0,
        toolStartedAt: {},
        toolPreviews: {},
        updatedAt: 1,
      }),
    ).toBe('执行工具')
    expect(
      formatAgentPhase('running', {
        phase: 'model_streaming',
        streamingText: '正在输出报告',
        streamingThinking: 100,
        toolStartedAt: {},
        toolPreviews: {},
        updatedAt: 1,
      }),
    ).toBe('生成中')

    const toolMessages = [
      { kind: 'tool_call' as const, toolUseId: 'c1', toolName: 'Edit', input: { file_path: 'desktop/src/App.tsx' } },
    ]
    const liveWithPreview = {
      phase: 'dispatching_tools',
      streamingText: '',
      streamingThinking: 0,
      activeToolUseId: 'c1',
      toolStartedAt: { c1: 100 },
      toolPreviews: { c1: 'applying patch\nupdated 12 lines' },
      updatedAt: 200,
    }
    const summaryPreview = summarizeAgentLive(toolMessages, liveWithPreview, 'running')
    expect(summaryPreview.kind).toBe('preview')
    expect(summaryPreview.text).toContain('App.tsx')
    expect(summaryPreview.text).toContain('updated 12 lines')

    const stepInfo = formatToolStep(
      { id: 'x', kind: 'tool_call', toolName: 'Read', input: { file_path: 'src/index.ts' } },
      'running',
    )
    expect(stepInfo.target).toBe('index.ts')
    expect(stepInfo.tone).toBe('running')
  })
})
