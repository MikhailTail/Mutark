/**
 * 会话状态 —— Zustand（多会话版）
 *
 * 按 sessionId 分桶保存每个会话的 items / runStatus / pendingPermission，
 * 并记录当前激活的 sessionId（顶部 tab 切换）。
 */

import { create } from 'zustand'

export interface ChatItem {
  id: string
  kind: 'user' | 'assistant_text' | 'tool_call' | 'system' | 'notice' | 'context_compacted'
  text?: string
  toolName?: string
  toolUseId?: string
  input?: Record<string, unknown>
  result?: { content: string; isError: boolean; cancelled?: boolean }
  /** 压缩分隔条：被压缩掉的字符数 */
  savedChars?: number
  /** 用户消息附带的文件名（仅用于气泡里展示"📎 附件"，模型内容另行注入） */
  attachments?: string[]
}

export interface PermissionPrompt {
  requestId: string
  toolName: string
  displayName: string
  input: Record<string, unknown>
  /** 发起请求的 agent（子 agent 冒泡审批时用于标明是谁） */
  agentId?: string
}

export interface AskPrompt {
  requestId: string
  questions: Array<{ question: string; header?: string; options?: Array<{ label: string; description?: string }>; multiSelect?: boolean }>
}

export interface PlanPrompt {
  requestId: string
  plan: string
}

export interface SessionBucket {
  items: ChatItem[]
  runStatus: string
  pendingPermission: PermissionPrompt | null
  pendingQuestion: AskPrompt | null
  pendingPlan: PlanPrompt | null
  /** 本轮开始时间（用于"思考中 45 秒"计时） */
  turnStartedAt: number | null
  /** 最近一次模型请求的输出 token */
  lastOutputTokens: number
  /** 上下文已用 token（最近一次真实输入） */
  contextUsed: number
  /** 上下文窗口上限（token） */
  contextWindow: number
  /** 窗口来源 */
  contextSource: string
  /** 自动压缩阈值 */
  contextThreshold: number
  /** 压缩进行中 */
  contextCompacting: boolean
  /** 正在流式输出的临时文本（content_delta 累积；收到 assistant_message 后清空定稿） */
  streamingText: string
  /** 正在流式输出的思考字数（thinking 增量；只用于占位提示，不展示原文） */
  streamingThinking: number
  /** 模型通过 TodoWrite 创建的会话待办清单（活动面板展示） */
  todos: TodoItem[]
}

export interface TodoItem {
  id: string
  content: string
  status: 'pending' | 'in_progress' | 'completed'
  priority: 'high' | 'medium' | 'low'
}

export interface SessionTab {
  sessionId: string
  title: string
  /** 该会话实际使用的模型（与全局默认可能不同，顶部下拉以此为准） */
  model?: string
}

interface SessionState {
  baseUrl: string
  activeId: string | null
  buckets: Record<string, SessionBucket>
  tabs: SessionTab[]

  setBaseUrl: (u: string) => void
  /** 新建一个会话桶（tab）并激活 */
  openSession: (sessionId: string, title?: string, model?: string) => void
  /** 记录会话实际使用的模型（切换模型时同步下拉显示） */
  setTabModel: (sessionId: string, model: string) => void
  /** 关闭会话桶 */
  closeSession: (sessionId: string) => void
  setActive: (sessionId: string) => void
  renameTab: (sessionId: string, title: string) => void
  /** 拖拽交换 tab 顺序：把 fromId 移动到 toId 的位置 */
  reorderTabs: (fromId: string, toId: string) => void

  // 针对"当前激活会话"的操作
  setStatus: (sessionId: string, s: string) => void
  setLastTokens: (sessionId: string, n: number) => void
  setContextUsage: (
    sessionId: string,
    u: { usedTokens: number; windowTokens: number; thresholdTokens: number; source: string },
  ) => void
  setCompacting: (sessionId: string, on: boolean) => void
  /** 插入一条"上下文已自动压缩"分隔条 */
  addCompactionDivider: (sessionId: string, savedChars: number) => void
  /** 插入一条系统提示（如模型请求失败的详细原因） */
  addSystem: (sessionId: string, text: string) => void
  /** 插入一条中性提示（如达到最大轮数的安全停止） */
  addNotice: (sessionId: string, text: string) => void
  addUser: (sessionId: string, text: string, attachments?: string[]) => void
  addAssistantText: (sessionId: string, text: string) => void
  /** 批量追加流式增量（rAF 节流合并后的 text/thinking 增量） */
  appendStreamingBatch: (sessionId: string, textDelta: string, thinkingChars: number) => void
  /** 追加正文流式增量（content_delta, blockType=text）；收到 assistant_message 后清空 */
  appendStreaming: (sessionId: string, delta: string) => void
  /** 累加思考字数（thinking 增量，仅用于占位提示） */
  appendThinking: (sessionId: string, delta: string) => void
  /** 清空流式临时文本与思考占位（assistant_message 定稿 / 轮次结束时调用） */
  clearStreaming: (sessionId: string) => void
  addToolCall: (sessionId: string, toolUseId: string, name: string, input: unknown) => void
  addToolResult: (sessionId: string, toolUseId: string, content: string, isError: boolean) => void
  setPermission: (sessionId: string, p: PermissionPrompt | null) => void
  setQuestion: (sessionId: string, q: AskPrompt | null) => void
  setTodos: (sessionId: string, todos: TodoItem[]) => void
  setPlan: (sessionId: string, p: PlanPrompt | null) => void
  /** 中止时把仍在运行（无结果）的工具标记为已取消 */
  cancelRunningTools: (sessionId: string) => void
}

let itemSeq = 0
const nextId = () => `item-${++itemSeq}`

const EMPTY_BUCKET: SessionBucket = Object.freeze({
  items: [],
  runStatus: 'idle',
  pendingPermission: null,
  pendingQuestion: null,
  pendingPlan: null,
  turnStartedAt: null,
  lastOutputTokens: 0,
  contextUsed: 0,
  contextWindow: 0,
  contextSource: '',
  contextThreshold: 0,
  contextCompacting: false,
  streamingText: '',
  streamingThinking: 0,
  todos: [],
})

const emptyBucket = (): SessionBucket => ({
  ...EMPTY_BUCKET,
  items: [],
})

/** 运行中的状态 */
const RUNNING = ['building_context', 'model_streaming', 'dispatching_tools', 'compacting', 'awaiting_permission']

export const useSessionStore = create<SessionState>((set, get) => {
  const updateBucket = (id: string, fn: (b: SessionBucket) => SessionBucket) => {
    const b = get().buckets[id] ?? emptyBucket()
    set(st => ({ buckets: { ...st.buckets, [id]: fn(b) } }))
  }

  return {
    baseUrl: '',
    activeId: null,
    buckets: {},
    tabs: [],

    setBaseUrl: u => set({ baseUrl: u }),

    openSession: (sessionId, title, model) =>
      set(st => {
        const exists = st.buckets[sessionId]
        const tabs = exists
          ? st.tabs.map(t => (t.sessionId === sessionId && model ? { ...t, model: t.model ?? model } : t))
          : [...st.tabs, { sessionId, title: title ?? `对话 ${st.tabs.length + 1}`, ...(model ? { model } : {}) }]
        return {
          buckets: exists ? st.buckets : { ...st.buckets, [sessionId]: emptyBucket() },
          tabs,
          activeId: sessionId,
        }
      }),

    setTabModel: (sessionId, model) =>
      set(st => ({
        tabs: st.tabs.map(t => (t.sessionId === sessionId ? { ...t, model } : t)),
      })),

    closeSession: sessionId =>
      set(st => {
        const tabs = st.tabs.filter(t => t.sessionId !== sessionId)
        const buckets = { ...st.buckets }
        delete buckets[sessionId]
        let activeId = st.activeId
        if (activeId === sessionId) activeId = tabs.length ? tabs[tabs.length - 1]!.sessionId : null
        return { tabs, buckets, activeId }
      }),

    setActive: sessionId => set({ activeId: sessionId }),

    renameTab: (sessionId, title) =>
      set(st => ({ tabs: st.tabs.map(t => (t.sessionId === sessionId ? { ...t, title } : t)) })),

    reorderTabs: (fromId, toId) =>
      set(st => {
        if (fromId === toId) return st
        const from = st.tabs.findIndex(t => t.sessionId === fromId)
        const to = st.tabs.findIndex(t => t.sessionId === toId)
        if (from < 0 || to < 0) return st
        const next = st.tabs.slice()
        const [moved] = next.splice(from, 1)
        next.splice(to, 0, moved!)
        return { tabs: next }
      }),

    setStatus: (id, s) =>
      updateBucket(id, b => {
        const wasRunning = RUNNING.includes(b.runStatus)
        const nowRunning = RUNNING.includes(s)
        return {
          ...b,
          runStatus: s,
          // 从空闲进入运行：记开始时间；结束：清计时
          turnStartedAt: nowRunning ? (wasRunning ? b.turnStartedAt ?? Date.now() : Date.now()) : b.turnStartedAt,
          lastOutputTokens: nowRunning ? b.lastOutputTokens : b.lastOutputTokens,
        }
      }),

    setLastTokens: (id, n) => updateBucket(id, b => ({ ...b, lastOutputTokens: n })),

    setContextUsage: (id, u) =>
      updateBucket(id, b => ({
        ...b,
        contextUsed: u.usedTokens,
        contextWindow: u.windowTokens,
        contextThreshold: u.thresholdTokens,
        contextSource: u.source,
      })),

    setCompacting: (id, on) => updateBucket(id, b => ({ ...b, contextCompacting: on })),

    addCompactionDivider: (id, savedChars) =>
      updateBucket(id, b => ({
        ...b,
        items: [...b.items, { id: nextId(), kind: 'context_compacted', savedChars }],
      })),

    addSystem: (id, text) =>
      updateBucket(id, b => ({
        ...b,
        items: [...b.items, { id: nextId(), kind: 'system', text }],
      })),

    addNotice: (id, text) =>
      updateBucket(id, b => ({
        ...b,
        items: [...b.items, { id: nextId(), kind: 'notice', text }],
      })),

    addUser: (id, text, attachments) =>
      updateBucket(id, b => ({
        ...b,
        items: [...b.items, { id: nextId(), kind: 'user', text, ...(attachments && attachments.length ? { attachments } : {}) }],
      })),

    addAssistantText: (id, text) =>
      updateBucket(id, b => ({
        ...b,
        items: [...b.items, { id: nextId(), kind: 'assistant_text', text }],
      })),

    appendStreamingBatch: (id, textDelta, thinkingChars) =>
      updateBucket(id, b =>
        textDelta || thinkingChars
          ? {
              ...b,
              streamingText: textDelta ? b.streamingText + textDelta : b.streamingText,
              streamingThinking: thinkingChars ? b.streamingThinking + thinkingChars : b.streamingThinking,
            }
          : b,
      ),

    appendStreaming: (id, delta) => updateBucket(id, b => ({ ...b, streamingText: b.streamingText + delta })),

    appendThinking: (id, delta) => updateBucket(id, b => ({ ...b, streamingThinking: b.streamingThinking + delta.length })),

    clearStreaming: id =>
      updateBucket(id, b => (b.streamingText || b.streamingThinking ? { ...b, streamingText: '', streamingThinking: 0 } : b)),

    addToolCall: (id, toolUseId, name, input) =>
      updateBucket(id, b => ({
        ...b,
        items: [
          ...b.items,
          { id: nextId(), kind: 'tool_call', toolName: name, toolUseId, input: (input ?? {}) as Record<string, unknown> },
        ],
      })),

    addToolResult: (id, toolUseId, content, isError) =>
      updateBucket(id, b => ({
        ...b,
        items: b.items.map(it =>
          it.kind === 'tool_call' && it.toolUseId === toolUseId ? { ...it, result: { content, isError } } : it,
        ),
      })),

    setPermission: (id, p) => updateBucket(id, b => ({ ...b, pendingPermission: p })),
    setQuestion: (id, q) => updateBucket(id, b => ({ ...b, pendingQuestion: q })),
    setTodos: (id, todos) => updateBucket(id, b => ({ ...b, todos })),
    setPlan: (id, p) => updateBucket(id, b => ({ ...b, pendingPlan: p })),
    cancelRunningTools: id =>
      updateBucket(id, b => ({
        ...b,
        items: b.items.map(it =>
          it.kind === 'tool_call' && !it.result
            ? { ...it, result: { content: '已中止', isError: true, cancelled: true } }
            : it,
        ),
      })),
  }
})

/** 取当前激活会话的桶（仅订阅 activeId 对应桶，避免后台会话更新触发重渲染） */
export function useActiveBucket(): SessionBucket {
  return useSessionStore(s => (s.activeId ? s.buckets[s.activeId] : undefined) ?? EMPTY_BUCKET)
}
