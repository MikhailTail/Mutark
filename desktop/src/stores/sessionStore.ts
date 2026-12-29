/**
 * 会话状态 —— Zustand（多会话版）
 *
 * 按 sessionId 分桶保存每个会话的 items / runStatus / pendingPermission，
 * 并记录当前激活的 sessionId（顶部 tab 切换）。
 */

import { create } from 'zustand'

export interface ChatAttachment {
  name: string
  mimeType?: string
  dataUrl?: string
  path?: string
  size?: number
}

export interface ChatItem {
  id: string
  kind: 'user' | 'assistant_text' | 'tool_call' | 'system' | 'notice' | 'context_compacted'
  text?: string
  toolName?: string
  toolUseId?: string
  input?: Record<string, unknown>
  startedAt?: number
  finishedAt?: number
  durationMs?: number
  /** 消息时间戳（毫秒，来自事件 event.ts） */
  ts?: number
  summaryChars?: number
  preview?: string
  result?: {
    content: string
    isError: boolean
    cancelled?: boolean
    outcome?: string
    images?: Array<{ name?: string; mediaType: string; data: string }>
    mcpMeta?: {
      _meta?: Record<string, unknown>
      structuredContent?: Record<string, unknown>
    }
  }
  /** 压缩分隔条：被压缩掉的字符数 */
  savedChars?: number
  /** 用户消息附带的附件（保留 name / mimeType / dataUrl，用于渲染图片缩略图与文件卡片） */
  attachments?: ChatAttachment[]
}

export interface PermissionPrompt {
  requestId: string
  toolName: string
  displayName: string
  input: Record<string, unknown>
  /** 发起请求的 agent（子 agent 冒泡审批时用于标明是谁） */
  agentId?: string
  /** 风险等级（高危命令不提供记住永久规则） */
  riskLevel?: 'normal' | 'high'
  /** 命中越界或高危检查的具体原因 */
  riskReason?: string
  /** 建议记住的细粒度规则，例如 "Bash(bun test:*)" */
  suggestedRule?: string
}

export interface AskPrompt {
  requestId: string
  questions: Array<{ question: string; header?: string; options?: Array<{ label: string; description?: string }>; multiSelect?: boolean }>
}

export interface PlanPrompt {
  requestId: string
  plan: string
}

export interface QueueView {
  items: Array<{ id: string; text: string; attachments?: Array<{ name?: string }>; steering?: boolean }>
  paused: boolean
}

export interface SessionBucket {
  queue: QueueView
  items: ChatItem[]
  runStatus: string
  pendingPermission: PermissionPrompt | null
  pendingPermissions: PermissionPrompt[]
  pendingQuestion: AskPrompt | null
  pendingQuestions: AskPrompt[]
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
  compactingStartedAt?: number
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
  /** 该会话绑定的供应商卡片 id（多供应商存在同名模型时精准区分） */
  providerCardId?: string
}

interface SessionState {
  baseUrl: string
  activeId: string | null
  buckets: Record<string, SessionBucket>
  tabs: SessionTab[]

  setBaseUrl: (u: string) => void
  /** 新建一个会话桶（tab）并激活 */
  openSession: (sessionId: string, title?: string, model?: string, providerCardId?: string) => void
  /** 记录会话实际使用的模型与供应商卡片（切换模型时同步下拉显示） */
  setTabModel: (sessionId: string, model: string, providerCardId?: string) => void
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
  setQueue: (sessionId: string, queue: QueueView) => void
  setCompacting: (sessionId: string, on: boolean, ts?: number) => void
  addCompactionDivider: (sessionId: string, savedChars: number, summaryChars?: number, durationMs?: number) => void
  /** 插入一条系统提示（如模型请求失败的详细原因） */
  addSystem: (sessionId: string, text: string) => void
  /** 插入一条中性提示（如达到最大轮数的安全停止） */
  addNotice: (sessionId: string, text: string) => void
  addUser: (sessionId: string, text: string, attachments?: ChatAttachment[], queueId?: string, ts?: number) => void
  addAssistantText: (sessionId: string, text: string, ts?: number) => void
  /** 批量追加流式增量（rAF 节流合并后的 text/thinking 增量） */
  appendStreamingBatch: (sessionId: string, textDelta: string, thinkingChars: number) => void
  /** 追加正文流式增量（content_delta, blockType=text）；收到 assistant_message 后清空 */
  appendStreaming: (sessionId: string, delta: string) => void
  /** 累加思考字数（thinking 增量，仅用于占位提示） */
  appendThinking: (sessionId: string, delta: string) => void
  /** 清空流式临时文本与思考占位（assistant_message 定稿 / 轮次结束时调用） */
  clearStreaming: (sessionId: string) => void
  addToolCall: (sessionId: string, toolUseId: string, name: string, input: unknown) => void
  updateTool: (sessionId: string, toolUseId: string, patch: Partial<ChatItem>) => void
  setPermission: (sessionId: string, p: PermissionPrompt | null) => void
  enqueuePermission: (sessionId: string, p: PermissionPrompt) => void
  resolvePermission: (sessionId: string, requestId?: string) => void
  replacePermissions: (sessionId: string, list: PermissionPrompt[]) => void
  setQuestion: (sessionId: string, q: AskPrompt | null) => void
  enqueueQuestion: (sessionId: string, q: AskPrompt) => void
  resolveQuestion: (sessionId: string, requestId?: string) => void
  replaceQuestions: (sessionId: string, list: AskPrompt[]) => void
  setTodos: (sessionId: string, todos: TodoItem[]) => void
  setPlan: (sessionId: string, p: PlanPrompt | null) => void
  resolvePlan: (sessionId: string, requestId?: string) => void
  /** 中止时把仍在运行（无结果）的工具标记为已取消 */
  cancelRunningTools: (sessionId: string) => void
}

let itemSeq = 0
const nextId = () => `item-${++itemSeq}`

const EMPTY_BUCKET: SessionBucket = Object.freeze({
  queue: { items: [], paused: false },
  items: [],
  runStatus: 'idle',
  pendingPermission: null,
  pendingPermissions: [],
  pendingQuestion: null,
  pendingQuestions: [],
  pendingPlan: null,
  turnStartedAt: null,
  lastOutputTokens: 0,
  contextUsed: 0,
  contextWindow: 0,
  contextSource: '',
  contextThreshold: 0,
  contextCompacting: false,
  compactingStartedAt: undefined,
  streamingText: '',
  streamingThinking: 0,
  todos: [],
})

const emptyBucket = (): SessionBucket => ({
  ...EMPTY_BUCKET,
  items: [],
  pendingPermissions: [],
  pendingQuestions: [],
})

/** 运行中的状态 */
const RUNNING = ['building_context', 'model_streaming', 'dispatching_tools', 'compacting', 'awaiting_permission']

export const useSessionStore = create<SessionState>((set, get) => {
  const updateBucket = (id: string, fn: (b: SessionBucket) => SessionBucket) => {
    const b = get().buckets[id]
    // 忽略已关闭会话桶的延迟/rAF 写入，防止复活孤儿 bucket 造成内存泄漏或污染
    if (!b) return
    set(st => {
      const cur = st.buckets[id]
      if (!cur) return st
      return { buckets: { ...st.buckets, [id]: fn(cur) } }
    })
  }

  return {
    baseUrl: '',
    activeId: null,
    buckets: {},
    tabs: [],

    setBaseUrl: u => set({ baseUrl: u }),

    openSession: (sessionId, title, model, providerCardId) =>
      set(st => {
        const exists = st.buckets[sessionId]
        const tabs = exists
          ? st.tabs.map(t =>
              t.sessionId === sessionId
                ? {
                    ...t,
                    ...(model ? { model: t.model ?? model } : {}),
                    ...(providerCardId ? { providerCardId: t.providerCardId ?? providerCardId } : {}),
                  }
                : t,
            )
          : [
              ...st.tabs,
              {
                sessionId,
                title: title ?? `对话 ${st.tabs.length + 1}`,
                ...(model ? { model } : {}),
                ...(providerCardId ? { providerCardId } : {}),
              },
            ]
        return {
          buckets: exists ? st.buckets : { ...st.buckets, [sessionId]: emptyBucket() },
          tabs,
          activeId: sessionId,
        }
      }),

    setTabModel: (sessionId, model, providerCardId) =>
      set(st => ({
        tabs: st.tabs.map(t =>
          t.sessionId === sessionId
            ? { ...t, model, ...(providerCardId !== undefined ? { providerCardId } : {}) }
            : t,
        ),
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

    setCompacting: (id, on, ts) => updateBucket(id, b => ({
      ...b,
      contextCompacting: on,
      compactingStartedAt: on ? b.compactingStartedAt ?? ts ?? Date.now() : undefined,
    })),

    addCompactionDivider: (id, savedChars, summaryChars, durationMs) =>
      updateBucket(id, b => ({
        ...b,
        contextCompacting: false,
        compactingStartedAt: undefined,
        items: [...b.items, { id: nextId(), kind: 'context_compacted', savedChars, summaryChars, durationMs }],
      })),

    setQueue: (id, queue) => updateBucket(id, b => ({ ...b, queue })),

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

    addUser: (id, text, attachments, queueId, ts) =>
      updateBucket(id, b => ({
        ...b,
        queue: queueId && b.queue.items.length
          ? { ...b.queue, items: b.queue.items.filter(item => item.id !== queueId) }
          : b.queue,
        items: [...b.items, { id: nextId(), kind: 'user', text, ts: ts ?? Date.now(), ...(attachments && attachments.length ? { attachments } : {}) }],
      })),

    addAssistantText: (id, text, ts) =>
      updateBucket(id, b => ({
        ...b,
        items: [...b.items, { id: nextId(), kind: 'assistant_text', text, ts: ts ?? Date.now() }],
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

    updateTool: (id, toolUseId, patch) =>
      updateBucket(id, b => {
        for (let i = b.items.length - 1; i >= 0; i--) {
          const item = b.items[i]!
          if (item.kind !== 'tool_call' || item.toolUseId !== toolUseId) continue
          if (item.result && !(item.result.cancelled && patch.result?.cancelled)) return b
          const items = b.items.slice()
          items[i] = { ...item, ...patch }
          return { ...b, items }
        }
        return b
      }),

    setPermission: (id, p) =>
      updateBucket(id, b => {
        if (!p) {
          const rest = b.pendingPermissions.slice(1)
          return { ...b, pendingPermissions: rest, pendingPermission: rest[0] ?? null }
        }
        const filtered = b.pendingPermissions.filter(x => x.requestId !== p.requestId)
        const next = [...filtered, p]
        return { ...b, pendingPermissions: next, pendingPermission: next[0] ?? null }
      }),
    enqueuePermission: (id, p) =>
      updateBucket(id, b => {
        const filtered = b.pendingPermissions.filter(x => x.requestId !== p.requestId)
        const next = [...filtered, p]
        return { ...b, pendingPermissions: next, pendingPermission: next[0] ?? null }
      }),
    resolvePermission: (id, requestId) =>
      updateBucket(id, b => {
        const next = requestId
          ? b.pendingPermissions.filter(x => x.requestId !== requestId)
          : b.pendingPermissions.slice(1)
        return { ...b, pendingPermissions: next, pendingPermission: next[0] ?? null }
      }),
    replacePermissions: (id, list) =>
      updateBucket(id, b => ({ ...b, pendingPermissions: list, pendingPermission: list[0] ?? null })),
    setQuestion: (id, q) =>
      updateBucket(id, b => {
        if (!q) {
          const rest = b.pendingQuestions.slice(1)
          return { ...b, pendingQuestions: rest, pendingQuestion: rest[0] ?? null }
        }
        const filtered = b.pendingQuestions.filter(x => x.requestId !== q.requestId)
        const next = [...filtered, q]
        return { ...b, pendingQuestions: next, pendingQuestion: next[0] ?? null }
      }),
    enqueueQuestion: (id, q) =>
      updateBucket(id, b => {
        const filtered = b.pendingQuestions.filter(x => x.requestId !== q.requestId)
        const next = [...filtered, q]
        return { ...b, pendingQuestions: next, pendingQuestion: next[0] ?? null }
      }),
    resolveQuestion: (id, requestId) =>
      updateBucket(id, b => {
        const next = requestId
          ? b.pendingQuestions.filter(x => x.requestId !== requestId)
          : b.pendingQuestions.slice(1)
        return { ...b, pendingQuestions: next, pendingQuestion: next[0] ?? null }
      }),
    replaceQuestions: (id, list) =>
      updateBucket(id, b => ({ ...b, pendingQuestions: list, pendingQuestion: list[0] ?? null })),
    setTodos: (id, todos) => updateBucket(id, b => ({ ...b, todos })),
    setPlan: (id, p) => updateBucket(id, b => ({ ...b, pendingPlan: p })),
    resolvePlan: (id, requestId) =>
      updateBucket(id, b => {
        if (!b.pendingPlan) return b
        if (requestId && b.pendingPlan.requestId !== requestId) return b
        return { ...b, pendingPlan: null }
      }),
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
