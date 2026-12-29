/**
 * Mutark 事件协议 —— runtime 与 UI 之间的统一契约
 *
 * 设计参考 cc-haha 的 src/server/ws/events.ts：
 * 内容原语（content_ / tool_ / thinking / status / message_complete）+ 编排扩展。
 *
 * 所有消息统一包络 MutarkEvent，带 seq（单调递增，用于重连回放）与 sessionId。
 */

// ---------------------------------------------------------------------------
// 基础包络
// ---------------------------------------------------------------------------

export type SessionId = string
export type AgentId = string
export type RequestId = string
export type Seq = number

export interface EventEnvelope<T = unknown> {
  /** 协议版本，便于未来演进 */
  v: 1
  sessionId: SessionId
  /** 单调递增序号，客户端凭此做增量回放 */
  seq: Seq
  /** 事件产生时间（ms） */
  ts: number
  type: string
  payload: T
}

// ---------------------------------------------------------------------------
// 内容类事件（流式会话）
// ---------------------------------------------------------------------------

export interface ContentStartPayload {
  messageId: string
  role: 'assistant'
  blockIndex: number
  blockType: 'text' | 'thinking' | 'tool_use'
}

export interface ContentDeltaPayload {
  /** messageId 在流式阶段可能没有（瞬态广播不落盘） */
  messageId?: string
  blockIndex: number
  /** 块类型：前端据此区分正文/思维链 */
  blockType: 'text' | 'thinking'
  /** 文本增量（text/thinking 块使用） */
  delta: string
}

export interface ToolUseCompletePayload {
  messageId: string
  blockIndex: number
  toolUseId: string
  name: string
  input: Record<string, unknown>
}

export interface ToolResultPayload {
  startedAt?: number
  finishedAt?: number
  durationMs?: number
  outcome?: 'success' | 'error' | 'denied' | 'invalid' | 'cancelled'
  toolUseId: string
  /** 是否报错 */
  isError: boolean
  content: string
  /** 工具附带的图片/截图（base64，供对话流直接渲染） */
  images?: Array<{ name?: string; mediaType: string; data: string }>
  /** MCP App 元信息（供对话内嵌交互式 UI 渲染） */
  mcpMeta?: {
    _meta?: Record<string, unknown>
    structuredContent?: Record<string, unknown>
  }
}

/** 随用户消息上传的附件（图片用 dataUrl，大文件/二进制文件走 /api/uploads 落盘后用 path） */
export interface UserAttachment {
  name?: string
  mimeType?: string
  dataUrl?: string
  /** 已通过 /api/uploads 流式落盘的本地绝对路径 */
  path?: string
  /** 文件字节大小 */
  size?: number
}

/** 用户消息（作为事件落盘，供历史会话完整回放） */
export interface UserMessagePayload {
  /** 预输入队列项出队时的稳定 ID，用于 UI 移除对应预览 */
  queueId?: string
  text: string
  /** 随消息上传的附件（图片 / PDF 作为对应 content block；文本文件内容并入 text） */
  attachments?: UserAttachment[]
  /**
   * 内部注入来源：'swarm' 表示这条消息不是用户发的，而是板事件唤醒注入的。
   * UI 可折叠展示；模型上下文不受影响。
   */
  injected?: 'swarm'
  /** 注入时的板上界（幂等去重用） */
  boardSeq?: number
  /** 注入标记，例如 "[swarm-injected through #37]" */
  marker?: string
  /** 由 /技能名 触发的用户消息（UI 可标注来源） */
  skill?: { name: string }
}

/** 技能列表/启停变化（瞬态，不落盘）；source='plugins' 表示插件安装/启停引起 */
export interface SkillsUpdatedPayload {
  source: 'settings' | 'scan' | 'plugins'
}

/** 瞬态提示（不落盘） */
export interface NoticePayload {
  text: string
  tone?: 'info' | 'error'
}

export interface ThinkingPayload {
  messageId: string
  delta: string
}

export type RunStatus =
  | 'idle'
  | 'building_context'
  | 'model_streaming'
  | 'dispatching_tools'
  | 'compacting'
  | 'awaiting_permission'
  | 'done'
  | 'failed'
  | 'interrupted'

export interface StatusPayload {
  status: RunStatus
  /** 附加信息，如错误原因 */
  detail?: string
}

export interface MessageCompletePayload {
  messageId: string
  stopReason: string | null
  usage?: TokenUsage
}

/** 完整 assistant 消息（落盘真相 + UI 渲染用） */
export interface AssistantMessagePayload {
  message: {
    role: 'assistant'
    content: unknown[]
  }
}

export interface TokenUsage {
  inputTokens: number
  outputTokens: number
  cacheReadTokens?: number
  cacheWriteTokens?: number
}

/** 上下文用量（供 UI 展示"已使用 / 窗口 / 剩余"） */
export interface ContextUsagePayload {
  usedTokens: number
  windowTokens: number
  /** 自动压缩阈值 */
  thresholdTokens: number
  /** 窗口来源 */
  source: 'api' | 'known' | 'default' | 'measured'
}

/** 一次自动压缩的结果 */
export interface ContextCompactedPayload {
  /** 被压缩掉的字符数 */
  savedChars: number
  /** 生成的摘要字符数 */
  summaryChars: number
  durationMs: number
}

// ---------------------------------------------------------------------------
// 权限类事件
// ---------------------------------------------------------------------------

export interface PermissionRequestPayload {
  requestId: RequestId
  toolUseId: string
  toolName: string
  /** 面向用户的展示名，例如 "Write src/foo.ts" */
  displayName: string
  input: Record<string, unknown>
  agentId?: AgentId
  /** 自动拒绝截止时间（ms 时间戳），超时视为拒绝 */
  autoDenyDeadline?: number
  /** 风险等级（高危命令不允许记住永久规则） */
  riskLevel?: 'normal' | 'high'
  /** 命中越界或高危规则的说明 */
  riskReason?: string
  /** 建议记住的细粒度权限规则，例如 "Bash(bun test:*)" */
  suggestedRule?: string
}

/** 结构化提问（AskUserQuestion） */
export interface AskUserQuestion {
  question: string
  header?: string
  options?: Array<{ label: string; description?: string }>
  multiSelect?: boolean
}

export interface AskUserRequestPayload {
  requestId: RequestId
  questions: AskUserQuestion[]
}

export interface AskUserResponsePayload {
  requestId: RequestId
  answers: Array<{ question: string; answer: string }>
  cancelled?: boolean
  /** 随回答上传的图片（data URL，形如 data:image/png;base64,...） */
  attachments?: Array<{ name?: string; mimeType?: string; dataUrl: string }>
}

export interface PermissionResponsePayload {
  requestId: RequestId
  allowed: boolean
  /** 此次会话内自动放行同类工具/规则（如 IM 端「永久允许 / 回复 2」） */
  alwaysAllow?: boolean
  /** 细粒度记住范围：仅本会话 | 持久化到 ~/.mutark/permission-rules.json */
  rememberScope?: 'session' | 'persistent'
  /** 细粒度规则文本，例如 "Bash(bun test:*)" */
  rememberRule?: string
  /** 用户可能修改后的工具输入 */
  updatedInput?: Record<string, unknown>
  /** 拒绝时给模型的理由 */
  denyMessage?: string
}

export interface PermissionResolvedPayload {
  requestId: RequestId
  allowed: boolean
}

// ---------------------------------------------------------------------------
// 编排类事件（多 Agent）
// ---------------------------------------------------------------------------

export type AgentStatus = 'pending' | 'running' | 'idle' | 'completed' | 'failed' | 'killed'

export interface AgentSpawnedPayload {
  parentToolUseId?: string
  agentId: AgentId
  name: string
  role?: string
  parentAgentId?: AgentId
  teamName?: string
  worktree?: string
  planId?: string
  color?: string
  agentType: string
}

export interface AgentStatusPayload {
  agentId: AgentId
  status: AgentStatus
  detail?: string
  usage?: TokenUsage
}

/** 一次模型请求的记录（轨迹/请求追踪用） */
export interface ModelRequestPayload {
  model: string
  durationMs: number
  status: 'ok' | 'error' | 'interrupted'
  usage?: TokenUsage
  error?: string
}

/** 子 agent 的一条对话消息（供 UI 打开子 agent 对话视图） */
export interface AgentMessagePayload {
  agentId: AgentId
  kind: 'user' | 'assistant_text' | 'tool_call' | 'tool_result'
  text?: string
  toolName?: string
  toolUseId?: string
  isError?: boolean
  /** tool_call 的完整输入（用于渲染 diff/命令等） */
  input?: Record<string, unknown>
  /** 来源：缺省 legacy（同步团队）；'swarm' 为 Swarm 成员 */
  scope?: 'legacy' | 'swarm'
}

/** 子 agent 实时运行态瞬态事件（仅广播不落盘，驱动对话区与侧栏实时进度） */
export interface AgentActivityPayload {
  agentId: AgentId
  kind: 'phase' | 'text_delta' | 'thinking_delta' | 'tool_started' | 'tool_preview'
  phase?: RunStatus
  delta?: string
  toolUseId?: string
  toolName?: string
  input?: Record<string, unknown>
  preview?: string
  startedAt?: number
  /** 来源：缺省 legacy（普通 Subagent）；'swarm' 为 Swarm 成员 */
  scope?: 'legacy' | 'swarm'
}

export interface SwarmModePayload {
  mode: 'swarm' | 'none'
  title?: string
}

export type MailboxMessageType =
  | 'message'
  | 'broadcast'
  | 'shutdown_request'
  | 'shutdown_response'
  | 'plan_approval_request'
  | 'plan_approval_response'
  | 'idle_notification'
  | 'task_assignment'

export interface MailboxEventPayload {
  messageId: string
  from: AgentId
  /** 接收者；广播时为 '*' */
  to: AgentId | '*'
  type: MailboxMessageType
  /** 摘要（用于通信流时间线展示） */
  summary: string
}

export type TaskStatus = 'blocked' | 'ready' | 'in_progress' | 'done' | 'failed'

/** 模型通过 TodoWrite 创建的会话待办清单（活动面板展示） */
export interface TodoItem {
  id: string
  content: string
  status: 'pending' | 'in_progress' | 'completed'
  priority: 'high' | 'medium' | 'low'
}

export interface TodoUpdatedPayload {
  todos: TodoItem[]
}

export interface TaskUpdatedPayload {
  taskId: string
  subject: string
  status: TaskStatus
  ownerId?: AgentId
  blockedBy: string[]
  assignee?: AgentId
}

export interface PlanChangedPayload {
  planId: string
  /** 团队名，对应 TeamPlanRecord.teamName */
  teamName: string
  revision: number
  state:
    | 'draft'
    | 'review_pending'
    | 'launching'
    | 'running'
    | 'launch_failed'
    | 'cancelled'
    | 'interrupted'
    | 'approved'
  /** 计划成员（审阅卡展示用） */
  members?: Array<{ id: string; name: string; agentType: string }>
  /** 计划任务（审阅卡展示用，含指派者） */
  tasks?: Array<{ id: string; subject: string; assignee?: string }>
  /** 驳回反馈 */
  feedback?: string
}

// ---------------------------------------------------------------------------
// Swarm 扩展（对齐 Antigravity native swarm）
// ---------------------------------------------------------------------------

export type SwarmMemberState = 'waiting' | 'working' | 'stopped' | 'killed'
export type SwarmRole = 'worker' | 'verifier' | 'monitor' | 'narrator'

export interface SwarmWorkspaceInfo {
  mode: 'inherit' | 'share' | 'branch'
  path?: string
  branch?: string
  baseSha?: string
}

/** 板消息（板 seq 独立于事件 seq；见 board.jsonl） */
export interface BoardPostPayload {
  seq: number
  agent: string
  text: string
  time: number
  kind?: 'message' | 'brief' | 'done' | 'system'
  /** 频道名；缺省 = main */
  channel?: string
  requestId?: string
  /** 频道/生命周期控制消息（系统写入，不显示为普通帖） */
  control?: {
    op: string
    channel?: string
    topic?: string
    member?: string
    members?: string[]
    prev?: unknown
    next?: unknown
  }
  /** 运行时解析出的提及（成员名，不含 @）；@all 单独标记 */
  mentions?: string[]
  mentionsAll?: boolean
  mentionsChannels?: string[]
}

export interface SwarmMemberPayload {
  name: string
  role: SwarmRole | 'coordinator'
  model: string
  state: SwarmMemberState
  wakeMode: 'mentions' | 'any'
  waitSince: number | null
  lastReadSeq: number
  lastPostSeq: number | null
  lastPostTime?: number | null
  unread: number
  addedBy?: string
  channels: string[]
  workspace?: SwarmWorkspaceInfo
  quotaBlocked?: boolean
  reason?: string
}

export interface SwarmWaitingPayload {
  member: string
  since: number
  mentionsOnly: boolean
  state: 'waiting' | 'stopped'
}

export interface SwarmTitlePayload {
  title: string
}

/** plan.json 内容（完整结构见 swarm/viewSchema.ts） */
export interface SwarmPlanPayload {
  plan: unknown
}

/** narrator view.json 的元信息（正文经 REST 拉取） */
export interface SwarmViewPayload {
  asOfSeq: number
  updatedAt: string
  stale: boolean
  source: 'file' | 'runtime'
  error?: string
}

export interface SwarmChannelPayload {
  op: 'create' | 'archive' | 'subscribe' | 'unsubscribe' | 'list'
  channel?: string
  topic?: string
  members?: string[]
}

export interface SwarmWakePayload {
  member: string
  fromSeq: number
  toSeq: number
  reason: 'mention' | 'all' | 'channel' | 'user' | 'monitor' | 'revive'
  text: string
}

// ---------------------------------------------------------------------------
// 联合类型
// ---------------------------------------------------------------------------

export type MutarkEvent =
  | EventEnvelope<ContentStartPayload> & { type: 'content_start' }
  | EventEnvelope<ContentDeltaPayload> & { type: 'content_delta' }
  | EventEnvelope<ToolUseCompletePayload> & { type: 'tool_use_complete' }
  | EventEnvelope<{ toolUseId: string; startedAt: number; updatedInput?: Record<string, unknown> }> & { type: 'tool_started' }
  | EventEnvelope<{ toolUseId: string; snapshot: string }> & { type: 'tool_preview' }
  | EventEnvelope<QueueSnapshot> & { type: 'queue_snapshot' }
  | EventEnvelope<ToolResultPayload> & { type: 'tool_result' }
  | EventEnvelope<UserMessagePayload> & { type: 'user_message' }
  | EventEnvelope<ThinkingPayload> & { type: 'thinking' }
  | EventEnvelope<StatusPayload> & { type: 'status' }
  | EventEnvelope<MessageCompletePayload> & { type: 'message_complete' }
  | EventEnvelope<AssistantMessagePayload> & { type: 'assistant_message' }
  | EventEnvelope<PermissionRequestPayload> & { type: 'permission_request' }
  | EventEnvelope<AskUserRequestPayload> & { type: 'ask_user_request' }
  | EventEnvelope<{ requestId: RequestId }> & { type: 'ask_user_resolved' }
  | EventEnvelope<{ requestId: RequestId; plan: string }> & { type: 'plan_approval_request' }
  | EventEnvelope<{ requestId: RequestId; approved: boolean }> & { type: 'plan_approval_resolved' }
  | EventEnvelope<{ mode: string }> & { type: 'permission_mode_changed' }
  | EventEnvelope<{ model: string; providerId?: string }> & { type: 'model_changed' }
  | EventEnvelope<PermissionResolvedPayload> & { type: 'permission_resolved' }
  | EventEnvelope<AgentSpawnedPayload> & { type: 'agent_spawned' }
  | EventEnvelope<AgentStatusPayload> & { type: 'agent_status' }
  | EventEnvelope<AgentMessagePayload> & { type: 'agent_message' }
  | EventEnvelope<AgentActivityPayload> & { type: 'agent_activity' }
  | EventEnvelope<ModelRequestPayload> & { type: 'model_request' }
  | EventEnvelope<ContextUsagePayload> & { type: 'context_usage' }
  | EventEnvelope<ContextCompactedPayload> & { type: 'context_compacted' }
  | EventEnvelope<MailboxEventPayload> & { type: 'mailbox_event' }
  | EventEnvelope<TaskUpdatedPayload> & { type: 'task_updated' }
  | EventEnvelope<SkillsUpdatedPayload> & { type: 'skills_updated' }
  | EventEnvelope<NoticePayload> & { type: 'notice' }
  | EventEnvelope<TodoUpdatedPayload> & { type: 'todo_updated' }
  | EventEnvelope<PlanChangedPayload> & { type: 'plan_changed' }
  | EventEnvelope<BoardPostPayload> & { type: 'board_post' }
  | EventEnvelope<SwarmMemberPayload> & { type: 'swarm_member' }
  | EventEnvelope<SwarmWaitingPayload> & { type: 'swarm_waiting' }
  | EventEnvelope<SwarmTitlePayload> & { type: 'swarm_title' }
  | EventEnvelope<SwarmPlanPayload> & { type: 'swarm_plan' }
  | EventEnvelope<SwarmViewPayload> & { type: 'swarm_view' }
  | EventEnvelope<SwarmChannelPayload> & { type: 'swarm_channel' }
  | EventEnvelope<SwarmWakePayload> & { type: 'swarm_wake' }
  | EventEnvelope<SwarmModePayload> & { type: 'swarm_mode' }

export type MutarkEventType = MutarkEvent['type']

// ---------------------------------------------------------------------------
// 客户端 → 服务端 的消息（UI 主动调用）
// ---------------------------------------------------------------------------

export interface QueueSnapshot {
  items: Array<{ id: string; text: string; attachments?: Array<{ name?: string }>; skill?: { name: string }; steering?: boolean }>
  paused: boolean
}

export type ClientMessage =
  | { type: 'queue_action'; action: 'edit' | 'delete' | 'steer' | 'resume'; id: string; text?: string }
  | { type: 'user_message'; id?: string; text: string; attachments?: UserAttachment[]; skill?: { name: string } }
  | { type: 'agent_reply'; agentId: string; text: string }
  | { type: 'set_permission_mode'; mode: string }
  | {
      type: 'set_model'
      model: string
      /** 选中的模型属于另一张供应商卡片时，一并热切换供应商 */
      provider?: { providerId: string; apiFormat: 'anthropic' | 'openai-compat'; baseURL?: string; apiKey: string }
      /** 手机端/远端免密钥热切换：仅传供应商卡片 ID，由服务端本地解析真实 API Key */
      providerCardId?: string
    }
  | { type: 'set_reasoning'; level: number | null }
  | { type: 'set_context_limit'; contextWindow: number }
  | { type: 'ask_user_response'; payload: AskUserResponsePayload }
  | { type: 'plan_approval_response'; payload: { requestId: RequestId; approved: boolean; feedback?: string } }
  | { type: 'permission_response'; payload: PermissionResponsePayload }
  | { type: 'interrupt' }
  | { type: 'stop_agent'; agentId: string }
  | { type: 'stop_task'; taskId: string }
  | { type: 'plan_approve'; planId: string; feedback?: string }
  | { type: 'plan_reject'; planId: string; feedback?: string }
  | { type: 'swarm_start'; goal?: string; title?: string }
  | { type: 'swarm_feedback'; text: string }
  | { type: 'swarm_stop' }
  | { type: 'swarm_exit' }
  | { type: 'swarm_member_action'; action: 'kill' | 'model' | 'land' | 'wake'; name: string; model?: string; force?: boolean; message?: string }
  | { type: 'sync'; lastSeq: Seq }
  | { type: 'ping' }

// ---------------------------------------------------------------------------
// 服务端 → 客户端 的控制消息（非内容事件）
// ---------------------------------------------------------------------------

export type ServerControlMessage =
  | { type: 'pong' }
  | { type: 'sync_state'; lastSeq: Seq; agentSnapshot: AgentSpawnedPayload[] }
  | { type: 'permission_snapshot'; requests: PermissionRequestPayload[] }
  | { type: 'ask_user_snapshot'; questions: AskUserRequestPayload[] }
  | { type: 'replay_done'; lastSeq: Seq }
