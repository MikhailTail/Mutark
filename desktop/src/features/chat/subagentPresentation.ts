/**
 * 子代理实时状态与遥测摘要格式化工具
 *
 * 供聊天区 SubagentGroup、输入框上方 TodoBar、右侧 ActivityDialog 与 SubagentDrawer 复用，
 * 保证所有界面对阶段、状态与实时步骤的文案与语义完全一致。
 */

import type { ChatItem } from '../../stores/sessionStore'
import type { AgentChatItem, AgentLiveState } from '../../stores/teamStore'
import { agentChatItems } from '../../stores/teamStore'
import { splitPath, toolTarget, toolVerb } from './toolPresentation'

export type SubagentDisplayState = 'preparing' | 'running' | 'completed' | 'failed' | 'killed' | 'unknown'

export const SUBAGENT_STATE_LABELS: Record<SubagentDisplayState, string> = {
  preparing: '准备中',
  running: '进行中',
  completed: '已完成',
  failed: '失败',
  killed: '已停止',
  unknown: '未完成',
}

/** 根据终态与实时 phase 产出精确中文阶段标签 */
export function formatAgentPhase(state: SubagentDisplayState, live?: AgentLiveState): string {
  if (state === 'preparing') return '准备中'
  if (state !== 'running') return SUBAGENT_STATE_LABELS[state]
  if (live?.streamingText) return '生成中'
  if (live?.streamingThinking && live.streamingThinking > 0) return '思考中'
  switch (live?.phase) {
    case 'building_context':
      return '构建上下文'
    case 'model_streaming':
      return '思考中'
    case 'dispatching_tools':
      return '执行工具'
    case 'awaiting_permission':
      return '等待审批'
    case 'compacting':
      return '整理上下文'
    default:
      return '进行中'
  }
}

/** 将单个子工具调用格式化为紧凑单行步骤文案 */
export function formatToolStep(call: ChatItem, state: SubagentDisplayState): {
  verb: string
  target: string
  statusText: string
  tone: 'running' | 'done' | 'error' | 'idle'
} {
  const name = call.toolName ?? '工具'
  const input = call.input ?? {}
  let target = toolTarget(name, input)
  if (['Read', 'Edit', 'Write', 'MultiEdit'].includes(name) && target) {
    target = splitPath(target).file || target
  }
  if ((name === 'Bash' || name === 'PowerShell') && typeof input.description === 'string' && input.description.trim()) {
    target = input.description.trim()
  }
  if (call.result) {
    return {
      verb: toolVerb(name),
      target,
      statusText: call.result.isError ? '失败' : '完成',
      tone: call.result.isError ? 'error' : 'done',
    }
  }
  if (state === 'running' || state === 'preparing') {
    return { verb: toolVerb(name), target, statusText: '进行中', tone: 'running' }
  }
  return { verb: toolVerb(name), target, statusText: '未完成', tone: 'idle' }
}

function lastNonEmptyLine(text: string): string {
  const lines = text.split(/\r?\n/)
  for (let i = lines.length - 1; i >= 0; i--) {
    const line = lines[i]!.trim()
    if (line) return line
  }
  return ''
}

function singleLineSnippet(text: string, maxLen = 110): string {
  const clean = text.replace(/\s+/g, ' ').trim()
  if (clean.length <= maxLen) return clean
  return `…${clean.slice(-(maxLen - 1))}`
}

export interface AgentLiveSummary {
  text: string
  kind: 'tool' | 'preview' | 'thinking' | 'stream' | 'detail' | 'idle'
}

/**
 * 为子代理生成一行实时遥测摘要（供行内卡片、TodoBar 胶囊、ActivityDialog 展示）：
 * 优先级：正在执行的工具输出预览 > 正在执行的工具名+目标 > 流式正文末尾 > 思考字数 > 失败原因 > 最近完成文本/步骤
 */
export function summarizeAgentLive(
  messages: AgentChatItem[],
  live: AgentLiveState | undefined,
  state: SubagentDisplayState,
  detail?: string,
): AgentLiveSummary {
  if (state === 'preparing') {
    return { text: '正在初始化子代理工作环境…', kind: 'idle' }
  }
  const chat = agentChatItems(messages, live)
  const calls = chat.filter(m => m.kind === 'tool_call')

  if (state === 'running') {
    const activeCall =
      (live?.activeToolUseId ? calls.find(c => c.toolUseId === live.activeToolUseId && !c.result) : undefined) ??
      [...calls].reverse().find(c => !c.result)
    if (activeCall) {
      const step = formatToolStep(activeCall, state)
      const head = [step.verb, step.target].filter(Boolean).join(' ')
      const previewLine = activeCall.preview ? lastNonEmptyLine(activeCall.preview) : ''
      if (previewLine) {
        return { text: `${head} · ${previewLine}`, kind: 'preview' }
      }
      return { text: head || '正在执行工具…', kind: 'tool' }
    }
    if (live?.streamingText) {
      return { text: singleLineSnippet(live.streamingText), kind: 'stream' }
    }
    if (live?.streamingThinking && live.streamingThinking > 0) {
      return { text: `思考中 · ${live.streamingThinking} 字`, kind: 'thinking' }
    }
    if (live?.phase === 'awaiting_permission') {
      return { text: '等待主对话批准工具权限…', kind: 'detail' }
    }
    if (calls.length > 0) {
      const last = formatToolStep(calls[calls.length - 1]!, state)
      return { text: [last.verb, last.target, last.statusText].filter(Boolean).join(' · '), kind: 'tool' }
    }
    return { text: '正在分析任务…', kind: 'idle' }
  }

  if ((state === 'failed' || state === 'killed') && detail) {
    return { text: detail, kind: 'detail' }
  }

  for (let i = messages.length - 1; i >= 0; i--) {
    const m = messages[i]!
    if (m.kind === 'assistant_text' && m.text?.trim()) {
      return { text: singleLineSnippet(m.text, 96), kind: 'detail' }
    }
  }
  if (calls.length > 0) {
    const last = formatToolStep(calls[calls.length - 1]!, state)
    return { text: [last.verb, last.target, last.statusText].filter(Boolean).join(' · '), kind: 'tool' }
  }
  return { text: SUBAGENT_STATE_LABELS[state], kind: 'idle' }
}

/** 将 AgentNode.status 归一化为显示态 */
export function normalizeAgentStatus(status?: string): SubagentDisplayState {
  switch (status) {
    case 'running':
      return 'running'
    case 'pending':
      return 'preparing'
    case 'completed':
    case 'idle':
      return 'completed'
    case 'failed':
      return 'failed'
    case 'killed':
      return 'killed'
    default:
      return 'unknown'
  }
}
