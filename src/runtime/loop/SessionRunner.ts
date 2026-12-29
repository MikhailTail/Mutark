/**
 * SessionRunner —— 单个会话的运行时编排
 *
 * 职责：
 *   - 持有会话的消息历史（真相在内存，落盘到 jsonl）
 *   - 调 runAgentTurn 跑回合
 *   - 把 loop 事件转成 MutarkEvent（带 seq）并广播给订阅者
 *   - 管理权限请求：生成 requestId、等待 UI 响应（可超时自动拒绝）
 *   - 落盘事件到 EventLog、更新 SQLite 索引
 *
 * 与 Server 解耦：SessionRunner 通过回调（emitEvent / subscribe）对外，
 * Server 负责把事件推给 WS 客户端。
 */

import { randomUUID } from 'node:crypto'
import { existsSync, mkdirSync, readFileSync, realpathSync, statSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, extname, isAbsolute, join, relative, sep } from 'node:path'
import { UserInputQueue, type QueuedUserInput } from './UserInputQueue.js'
import type { QueueSnapshot, UserMessagePayload } from '../shared/events.js'
import type { ChatMessage, ContentBlock, ModelClient } from '../proxy/types.js'
import type { Tool } from '../tools/Tool.js'
import type { AgentToolSpec } from '../tools/pool.js'
import { runAgentTurn, sanitizeToolPairs, type AgentLoopEvent, type AgentTurnOutcome } from './AgentStateMachine.js'
import { estimateTokens, compactHistory } from '../context/compact.js'
import { EventLog } from '../persist/jsonl.js'
import { addPersistentPermissionRule, findMatchingRule, parsePermissionRule } from '../permissions/rulesStore.js'
import type {
  MutarkEvent,
  PermissionRequestPayload,
  PermissionResponsePayload,
  AskUserRequestPayload,
  UserAttachment,
} from '../shared/events.js'

/** AskUserQuestion 图片回答（已从 data URL 解出 base64） */
export interface AskImage {
  name?: string
  mediaType: string
  data: string
}

type TurnInput = {
  id?: string
  text: string
  attachments?: UserAttachment[]
  skill?: { name: string }
  displayText?: string
  injected?: 'swarm'
  boardSeq?: number
  marker?: string
}

/** 解析 data URL 前缀，返回 mimeType 与 base64 载荷；非 base64 data URL 返回 null */
function parseDataUrl(dataUrl: string): { mimeType: string; data: string } | null {
  const m = /^data:([^;,]+);base64,([A-Za-z0-9+/=\s]+)$/i.exec(dataUrl)
  if (!m) return null
  const data = (m[2] ?? '').replace(/\s+/g, '')
  if (!data) return null
  return { mimeType: (m[1] ?? '').toLowerCase(), data }
}

/**
 * 把用户文本 + 附件组装成内部 content blocks（Anthropic 形状）：
 *   - 文本 / 代码文件（data:text/* 或 text/ 前缀）：解码后以「文件标题 + 内容」并入文本块；
 *   - 图片（image/*）：image block；
 *   - PDF（application/pdf）：document block。
 * 附件上限 8 个，单文件 base64 超 20MB 跳过（避免撑爆请求体）。
 */
const TEXT_EXT_RE = /\.(txt|md|markdown|json|jsonc|ya?ml|toml|ini|conf|cfg|xml|csv|tsv|html?|css|scss|less|js|mjs|cjs|jsx|ts|tsx|py|go|rs|java|kt|c|h|cc|cpp|hpp|cs|rb|php|sh|bash|zsh|ps1|bat|cmd|sql|log|svg|env|gitignore|editorconfig)$/i
const MAX_INLINE_TEXT_CHARS = 120_000
const MAX_ATTACHMENT_DATA_URL_BYTES = 20 * 1024 * 1024

/** 校验客户端传入的 att.path 经 realpath 解析后严格位于受控 uploadDir 内且为普通文件，防任意文件读 */
function resolveSafeUploadedAttachment(attPath: string, uploadDir?: string): { realPath: string; size: number } | null {
  if (!uploadDir || !attPath || attPath.includes('\0')) return null
  try {
    if (!existsSync(uploadDir) || !existsSync(attPath)) return null
    const rootReal = realpathSync(uploadDir)
    const fileReal = realpathSync(attPath)
    const rel = relative(rootReal, fileReal)
    if (!rel || rel === '..' || rel.startsWith('..' + sep) || rel.startsWith('../') || rel.startsWith('..\\') || isAbsolute(rel)) {
      return null
    }
    const st = statSync(fileReal)
    if (!st.isFile()) return null
    return { realPath: fileReal, size: st.size }
  } catch {
    return null
  }
}

function isLikelyBinary(buf: Buffer): boolean {
  const sample = buf.subarray(0, Math.min(buf.length, 4096))
  if (sample.includes(0)) return true
  let suspicious = 0
  for (let i = 0; i < sample.length; i++) {
    const b = sample[i]!
    if (b < 32 && b !== 9 && b !== 10 && b !== 13) suspicious++
  }
  return sample.length > 0 && suspicious / sample.length > 0.05
}

function fmtByteSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`
}

function saveAttachmentFile(dir: string, name: string, buf: Buffer): string {
  mkdirSync(dir, { recursive: true })
  const safe = name.replace(/[<>:"/\\|?*\x00-\x1f]/g, '_').slice(0, 120) || 'attachment'
  const fullPath = join(dir, `${Date.now()}-${safe}`)
  writeFileSync(fullPath, buf)
  return fullPath
}

export function buildUserContentBlocks(
  text: string,
  attachments?: UserAttachment[],
  uploadDir?: string,
): ContentBlock[] {
  const textParts: string[] = []
  if (text) textParts.push(text)
  const mediaBlocks: ContentBlock[] = []
  if (attachments) {
    for (const att of attachments.slice(0, 8)) {
      if (!att) continue
      const name = att.name ?? '未命名'
      const ext = extname(name).replace(/^\./, '').toUpperCase() || 'FILE'

      // 已通过 /api/uploads 流式落盘的大文件/非图片附件（强校验必须落在当前会话 uploadDir 内，且不信客户端 att.size）
      if (typeof att.path === 'string' && att.path.length > 0) {
        const verified = resolveSafeUploadedAttachment(att.path, uploadDir)
        if (!verified) {
          textParts.push(`【已忽略非法或不可访问的附件路径：${name}】`)
          continue
        }
        const mt = (att.mimeType || '').toLowerCase()
        const fileSize = verified.size
        const extLooksText = TEXT_EXT_RE.test(name)
        const mimeLooksText = mt.startsWith('text/') || /json|xml|javascript|typescript|yaml|csv|markdown|x-sh|svg/.test(mt)
        if ((extLooksText || mimeLooksText) && fileSize > 0 && fileSize <= 2 * 1024 * 1024) {
          try {
            const buf = readFileSync(verified.realPath)
            if (!isLikelyBinary(buf)) {
              const raw = buf.toString('utf-8')
              const body =
                raw.length > MAX_INLINE_TEXT_CHARS
                  ? `${raw.slice(0, MAX_INLINE_TEXT_CHARS)}\n…（内容过长，已截断前 ${MAX_INLINE_TEXT_CHARS.toLocaleString()} 字符）`
                  : raw
              textParts.push(`【文件：${name}】\n${body}`)
              continue
            }
          } catch {
            /* 读取失败回退为路径引用 */
          }
        }
        textParts.push([
          `【已附加文件：${name}（${ext}${fileSize > 0 ? ` · ${fmtByteSize(fileSize)}` : ''}）】`,
          `已保存到：${verified.realPath}`,
          '此文件为二进制或大文件，未直接展开原始内容以避免乱码或内存溢出；如需查看或处理请使用相应工具读取。',
        ].join('\n'))
        continue
      }

      if (typeof att.dataUrl !== 'string') continue
      const parsed = parseDataUrl(att.dataUrl)
      if (!parsed) continue
      const decodedBytes = Math.floor((parsed.data.length * 3) / 4)
      if (decodedBytes > MAX_ATTACHMENT_DATA_URL_BYTES) {
        textParts.push(`【已跳过过大附件：${name}（超过 20 MB 上限）】`)
        continue
      }
      const mt = (att.mimeType || parsed.mimeType || '').toLowerCase()

      if (mt.startsWith('image/')) {
        mediaBlocks.push({ type: 'image', source: { type: 'base64', media_type: mt, data: parsed.data } })
        continue
      }
      if (mt === 'application/pdf' || /\.pdf$/i.test(name)) {
        mediaBlocks.push({ type: 'document', source: { type: 'base64', media_type: 'application/pdf', data: parsed.data }, title: name })
        if (uploadDir) {
          try {
            const buf = Buffer.from(parsed.data, 'base64')
            const saved = saveAttachmentFile(uploadDir, name, buf)
            textParts.push(`【已附加文档：${name}（PDF · ${fmtByteSize(buf.length)}）】\n已保存到：${saved}`)
          } catch {
            /* 保存失败不影响 PDF 媒体块发送 */
          }
        }
        continue
      }

      let buf: Buffer
      try {
        buf = Buffer.from(parsed.data, 'base64')
      } catch {
        continue
      }

      const mimeLooksText = mt.startsWith('text/') || /json|xml|javascript|typescript|yaml|csv|markdown|x-sh|svg/.test(mt)
      const extLooksText = TEXT_EXT_RE.test(name)
      const canInlineText = (mimeLooksText || extLooksText) && !isLikelyBinary(buf)

      if (canInlineText) {
        const raw = buf.toString('utf-8')
        const body =
          raw.length > MAX_INLINE_TEXT_CHARS
            ? `${raw.slice(0, MAX_INLINE_TEXT_CHARS)}\n…（内容过长，已截断前 ${MAX_INLINE_TEXT_CHARS.toLocaleString()} 字符）`
            : raw
        textParts.push(`【文件：${name}】\n${body}`)
      } else {
        let savedPath = ''
        if (uploadDir) {
          try {
            savedPath = saveAttachmentFile(uploadDir, name, buf)
          } catch {
            /* ignore */
          }
        }
        const lines = [
          `【已附加文件：${name}（${ext} · ${fmtByteSize(buf.length)}）】`,
          ...(savedPath ? [`已保存到：${savedPath}`] : []),
          '此文件为二进制或非文本格式，未直接展开原始内容以避免乱码；如需查看或处理请使用相应工具读取。',
        ]
        textParts.push(lines.join('\n'))
      }
    }
  }
  const blocks: ContentBlock[] = []
  const joined = textParts.join('\n\n')
  if (joined) blocks.push({ type: 'text', text: joined })
  blocks.push(...mediaBlocks)
  // 兜底：至少一个块，避免空内容导致协议错误
  if (blocks.length === 0) blocks.push({ type: 'text', text: text || '（空消息）' })
  return blocks
}

export interface SessionRunnerOptions {
  sessionId: string
  /** 可选数据根目录（缺省自动从 eventLog.path 推导或回退 ~/.mutark） */
  baseDir?: string
  cwd: string
  modelClient: ModelClient
  tools: Tool<any>[]
  toolSpec: AgentToolSpec
  systemPrompt: string
  model: string
  maxTokens: number
  /** 执行权限模式 */
  permissionMode?: import('../permissions/mode.js').PermissionMode
  /** 额外允许访问的根目录（放宽工具默认只限 cwd）；缺省仅 cwd */
  allowedRoots?: string[]
  eventLog: EventLog
  /** 事件广播（Server 注入，推给 WS） */
  onEvent: (event: MutarkEvent) => void
  /**
   * 瞬态广播（只推 WS、不写事件日志）——用于 content_delta 这类高频流式增量，
   * 避免把成千上万条增量写进 jsonl。重连回放只会看到最终的 assistant_message。
   */
  onTransient?: (type: MutarkEvent['type'], payload: unknown) => void
  /** 压缩用的摘要函数 */
  summarize?: (msgs: ChatMessage[]) => Promise<string>
  /** 模型上下文窗口（token），用于用量显示与压缩阈值 */
  contextWindow: number
  /** 窗口来源（用于 UI 展示） */
  contextSource?: 'api' | 'known' | 'default' | 'measured'
  /** 权限请求自动拒绝超时（ms），默认 5 分钟 */
  permissionTimeoutMs?: number
  /** 外部中断信号（与编排器子 agent 共享）：中断主回合时一并中断子 agent */
  externalSignal?: AbortSignal
  /**
   * 权限模式被运行时自行切换时的回调（如计划批准后退出 plan）。
   * 由 SessionManager 注入：负责落盘、同步 orchestrator/swarm，并广播给前端。
   * 用户主动切换走 setPermissionMode，不触发此回调，避免回环。
   */
  onPermissionModeChanged?: (mode: import('../permissions/mode.js').PermissionMode) => void
  /** 读取当前会话实时供应商配置与模型（供 WebSearch/WebFetch 调用模型自带搜索） */
  getSessionProvider?: () => { provider: import('../proxy/provider.js').ProviderConfig; model: string } | undefined
  /** 文件写入前检查点回调（传入当前 0-based 非 swarm 用户轮次序号与绝对路径） */
  onBeforeFileWrite?: (turnIndex: number, absPath: string) => Promise<void> | void
}

export class SessionRunner {
  private messages: ChatMessage[] = []
  private abortController: AbortController | null = null
  private running = false
  /** 本会话累计非 swarm 用户消息条数（用于定位当前活跃轮次检查点序号） */
  private userTurnCount = 0
  /** 本回合开始时间戳（ms），供手机端展示运行耗时 */
  private turnStartedAt: number | null = null
  /** 本回合是否已发过 interrupted 状态（避免 interrupt() 与状态机重复落盘） */
  private interruptedEmittedThisTurn = false
  /** 串行化的事件发射链，保证 seq 顺序与落盘完成 */
  private emitChain: Promise<void> = Promise.resolve()
  /** 本会话内经用户选择「允许同类」自动放行的细粒度规则（如 "Bash(bun test:*)"） */
  private sessionAllowRules = new Set<string>()
  private pendingPermissions = new Map<
    string,
    {
      resolve: (r: { allowed: boolean; updatedInput?: Record<string, unknown>; denyMessage?: string }) => void
      timer: ReturnType<typeof setTimeout>
      /** 自动拒绝截止时间（ms 时间戳） */
      deadline: number
      /** 原始请求载荷（重连快照用） */
      request: PermissionRequestPayload
    }
  >()
  /** 挂起的用户提问（AskUserQuestion） */
  private pendingQuestions = new Map<
    string,
    {
      resolve: (r: {
        answers: Array<{ question: string; answer: string }>
        cancelled?: boolean
        images?: AskImage[]
      }) => void
      timer: ReturnType<typeof setTimeout>
      /** 原始问题载荷（重连快照用） */
      request: AskUserRequestPayload
    }
  >()
  /** 挂起的计划审批（ExitPlanMode） */
  private pendingPlans = new Map<
    string,
    {
      resolve: (r: { approved: boolean; feedback?: string }) => void
      timer: ReturnType<typeof setTimeout>
      plan: string
    }
  >()

  private readonly users: UserInputQueue
  private readonly steering = new Set<string>()
  /** Swarm 的内部输入与用户待发消息分开，停止成员时只清空内部输入。 */
  private inputQueue: TurnInput[] = []
  private pumping = false
  private closed = false
  private currentTurn: Promise<void> | null = null
  /** 回合结束钩子（SwarmManager 用来把 coordinator 置为 waiting） */
  private turnEndHooks = new Set<(outcome: AgentTurnOutcome) => void>()

  /** 当前权限模式（可变，运行时切换即时生效） */
  private permissionMode: import('../permissions/mode.js').PermissionMode
  /** 进入 plan 之前的模式；批准计划后恢复它（对齐 cc-haha 的 prePlanMode） */
  private prePlanMode: import('../permissions/mode.js').PermissionMode | null = null
  /** 当前模型（可变，运行时热切换） */
  private model: string
  /** 上下文窗口（可变，运行时调整） */
  private contextWindow: number
  /** 最近一次模型请求的真实输入 token（作为用量基准，比字符粗估准） */
  private lastInputTokens = 0
  /** 发出最近一次请求时的字符粗估快照（用于计算后续增量） */
  private lastEstimateAtRequest = 0

  constructor(private opts: SessionRunnerOptions) {
    const queuePath = typeof opts.eventLog.path === 'string' ? join(dirname(opts.eventLog.path), 'pending-inputs.json') : undefined
    let queue: UserInputQueue
    try {
      queue = new UserInputQueue(queuePath)
    } catch (err) {
      // 损坏队列文件时保留原文件并降级为内存队列，绝不阻断历史会话打开与恢复
      console.warn('[mutark] 待发输入队列文件损坏，已保留原文件并降级为空队列:', (err as Error).message)
      queue = new UserInputQueue()
    }
    this.users = queue
    if (this.users.size) this.users.paused = true
    this.permissionMode = opts.permissionMode ?? 'default'
    this.model = opts.model
    this.contextWindow = opts.contextWindow
  }

  /** 运行时调整上下文窗口上限（下一轮压缩阈值与用量显示即更新） */
  setContextLimit(contextWindow: number, source?: 'api' | 'known' | 'default' | 'measured'): void {
    if (contextWindow > 0) {
      this.contextWindow = contextWindow
      this.opts.contextWindow = contextWindow
      if (source) this.opts.contextSource = source
      this.emitContextUsage()
    }
  }

  /** 恢复会话后刷新一次窗口用量，避免 UI 重连时显示历史事件里的旧窗口（如 200k） */
  async refreshContextUsage(): Promise<void> {
    this.emitContextUsage()
    await this.emitChain
  }

  /** 当前窗口 / 阈值 / 用量快照 */
  private contextSnapshot(): { usedTokens: number; windowTokens: number; thresholdTokens: number } {
    const full = this.estimateUsedTokens()
    const used =
      this.lastInputTokens <= 0
        ? full
        : Math.max(full, this.lastInputTokens + Math.max(0, full - this.lastEstimateAtRequest))
    return {
      usedTokens: used,
      windowTokens: this.contextWindow,
      thresholdTokens: Math.round(this.contextWindow * 0.8),
    }
  }

  /** 估算当前上下文 token：字符粗估 与 上次真实输入+增量 取大 */
  private estimateUsedTokens(): number {
    return estimateTokens(this.messages)
  }

  /** 推送上下文用量事件 */
  private emitContextUsage(): void {
    const s = this.contextSnapshot()
    this.enqueueEmit('context_usage', { ...s, source: this.opts.contextSource ?? 'default' })
  }

  /** 运行时切换权限模式 */
  setPermissionMode(mode: import('../permissions/mode.js').PermissionMode): void {
    if (mode === 'plan' && this.permissionMode !== 'plan') {
      // 记录进入计划模式前的模式，批准后恢复
      this.prePlanMode = this.permissionMode
    } else if (mode !== 'plan') {
      this.prePlanMode = null
    }
    this.permissionMode = mode
  }

  /** 运行时热切换模型（下一轮请求即使用新模型） */
  setModel(model: string): void {
    this.model = model
  }

  /** 热切换底层模型客户端（切换供应商时用；下一次模型请求即生效） */
  setModelClient(client: ModelClient): void {
    this.opts.modelClient = client
  }

  /** 热更新系统提示（切换模型/供应商或刷新记忆技能时同步最新模型身份） */
  setSystemPrompt(systemPrompt: string): void {
    this.opts.systemPrompt = systemPrompt
  }

  /** 当前推理强度挡位（0..4 / null=不启用） */
  private reasoning: number | null = null
  /** 运行时设置推理强度（0..4；null 关闭） */
  setReasoning(level: number | null): void {
    this.reasoning = level == null ? null : Math.min(4, Math.max(0, Math.round(level)))
  }

  /**
   * 载入历史消息（从 jsonl 回放）
   *
   * 关键：凡是用户可见、影响后续推理的内容都必须回放——
   *   user_message（用户说的话）、assistant_message、tool_result（工具结果，喂回模型）。
   * 事件顺序本就是对话顺序，按序重建即可。
   */
  async restore(): Promise<void> {
    const events = await this.opts.eventLog.readAll()
    // 连续出现的 tool_result 合并为一条 user 消息（与 runAgentTurn 喂回形状一致）
    let pendingToolResults: ContentBlock[] = []
    const flushToolResults = () => {
      if (pendingToolResults.length > 0) {
        this.messages.push({ role: 'user', content: pendingToolResults })
        pendingToolResults = []
      }
    }

    for (const e of events) {
      if (e.type === 'user_message') {
        flushToolResults()
        const p = e.payload as { text?: string; attachments?: UserAttachment[]; injected?: string }
        if (p.injected !== 'swarm') this.userTurnCount += 1
        if (typeof p.text === 'string') {
          this.messages.push({ role: 'user', content: buildUserContentBlocks(p.text, p.attachments, this.getUploadDir()) })
        }
      } else if (e.type === 'assistant_message') {
        flushToolResults()
        const p = e.payload as { message?: ChatMessage }
        if (p.message) this.messages.push(p.message)
      } else if (e.type === 'tool_result') {
        const p = e.payload as { toolUseId: string; content: string; isError: boolean }
        if (p.toolUseId) {
          pendingToolResults.push({ type: 'tool_result', tool_use_id: p.toolUseId, content: p.content, is_error: p.isError })
        }
      }
    }
    flushToolResults()

    // 全量修复悬空 tool_use（中断/崩溃可能在任意位置留下），否则下一轮请求会 400。
    this.messages = sanitizeToolPairs(this.messages)
  }

  /** 当前是否有回合在跑 */
  get busy(): boolean {
    return this.running
  }

  /** 读取当前会话的权限模式 */
  getPermissionMode(): import('../permissions/mode.js').PermissionMode {
    return this.permissionMode
  }

  /** 注册回合结束钩子（Swarm 协调者状态同步） */
  onTurnEnd(fn: (outcome: AgentTurnOutcome) => void): () => void {
    this.turnEndHooks.add(fn)
    return () => this.turnEndHooks.delete(fn)
  }

  async sendUserMessage(text: string, attachments?: UserAttachment[], skill?: { name: string }, displayText?: string, id: string = randomUUID()): Promise<void> {
    if (this.closed) throw new Error('会话已关闭')
    // 空闲且无排队/暂停时直消，免去每次对话两次同步 fsync
    if (!this.running && !this.pumping && !this.users.paused && this.users.size === 0) {
      const direct: QueuedUserInput = { id, text, attachments, skill, displayText }
      if (!this.users.consumeDirect(direct)) return
      this.pumping = true
      try {
        await this.runTurnTracked(direct)
      } finally {
        this.pumping = false
      }
      if (!this.closed && (this.users.size > 0 || this.inputQueue.length > 0)) {
        await this.pumpQueue()
      }
      return
    }
    if (!this.users.add({ id, text, attachments, skill, displayText })) {
      this.publishQueue()
      return
    }
    if (this.running || this.pumping || this.users.paused) this.publishQueue()
    await this.pumpQueue()
  }

  queueSnapshot(): QueueSnapshot {
    return {
      paused: this.users.paused,
      items: this.users.preview().map(item => ({ ...item, steering: this.steering.has(item.id) })),
    }
  }

  private publishQueue(): void {
    this.opts.onTransient?.('queue_snapshot', this.queueSnapshot())
  }

  queueAction(action: 'edit' | 'delete' | 'steer' | 'resume', id: string, text?: string, displayText?: string): boolean {
    if (this.closed) return false
    switch (action) {
      case 'resume':
        this.users.paused = false
        break
      case 'delete':
        if (!this.users.remove(id)) return false
        this.steering.delete(id)
        if (!this.users.size) this.users.paused = false
        break
      case 'edit':
        if (typeof text !== 'string' || !this.users.update(id, text, displayText)) return false
        break
      case 'steer':
        if (this.users.paused || !this.users.preview().some(item => item.id === id)) return false
        this.steering.add(id)
        break
      default: return false
    }
    this.publishQueue()
    if (!this.running) void this.pumpQueue()
    return true
  }

  private takeSteering(): QueuedUserInput | undefined {
    const id = this.steering.values().next().value
    if (!id || this.users.paused) return
    const item = this.users.takeById(id)
    this.steering.delete(id)
    return item
  }

  /** 会话关闭：拒绝新输入、中断当前回合并等待其收敛（最多 5s） */
  async shutdown(): Promise<void> {
    if (this.closed) return
    this.closed = true
    this.inputQueue.length = 0
    this.interrupt()
    const current = this.currentTurn
    if (current) {
      await Promise.race([current.catch(() => {}), new Promise<void>(r => setTimeout(r, 5000))])
    }
    await this.emitChain.catch(() => {})
  }

  /** 消息当前历史快照（fork:"coordinator" 用；深拷贝，避免外部改动） */
  getMessagesSnapshot(): ChatMessage[] {
    return structuredClone(this.messages)
  }

  /** 切换协调者工具与系统提示（进入/退出 swarm 模式） */
  setToolsAndPrompt(tools: Tool<any>[], systemPrompt: string): void {
    this.opts.tools = tools
    this.opts.systemPrompt = systemPrompt
  }

  /** 当前工具与提示（退出 swarm 时恢复用） */
  getToolsAndPrompt(): { tools: Tool<any>[]; systemPrompt: string } {
    return { tools: this.opts.tools, systemPrompt: this.opts.systemPrompt }
  }

  /**
   * 入队一条输入（swarm 模式）：
   *   - 空闲：立即开始；busy：排队，不丢（板唤醒与用户消息共用同一队列）
   * 返回是否已开始执行。
   */
  enqueueInput(
    text: string,
    meta?: { attachments?: UserAttachment[]; skill?: { name: string }; displayText?: string; injected?: 'swarm'; boardSeq?: number; marker?: string },
  ): 'started' | 'queued' | 'rejected' {
    if (this.closed) return 'rejected'
    this.inputQueue.push({ text, ...meta })
    if (this.running) return 'queued'
    void this.pumpQueue()
    return 'started'
  }

  /** 清空尚未开始的排队输入（swarm_stop / 中断时使用） */
  clearInputQueue(): number {
    const n = this.inputQueue.length
    this.inputQueue.length = 0
    return n
  }

  private async pumpQueue(): Promise<void> {
    if (this.pumping) return
    this.pumping = true
    try {
      while (!this.closed && !this.running) {
        const user = this.takeSteering() ?? this.users.take()
        const next = user ?? this.inputQueue.shift()
        if (!next) break
        if (user) this.publishQueue()
        await this.runTurnTracked(next)
      }
    } finally {
      this.pumping = false
    }
  }

  private runTurnTracked(input: TurnInput): Promise<void> {
    const turn = this.runTurn(input).finally(() => {
      this.currentTurn = null
    })
    this.currentTurn = turn
    return turn
  }

  private getUploadDir(): string {
    const safeSid = this.opts.sessionId.replace(/[^a-zA-Z0-9_-]/g, '_').slice(0, 64) || 'common'
    const resolvedBase =
      this.opts.baseDir ||
      (typeof this.opts.eventLog.path === 'string'
        ? dirname(dirname(dirname(this.opts.eventLog.path)))
        : join(homedir(), '.mutark'))
    return join(resolvedBase, 'uploads', safeSid)
  }

  /** 追加并展示用户输入；预输入队列与 Swarm 内部消息都走这一入口。 */
  private appendInput(input: TurnInput): void {
    const { text } = input
    if (input.injected !== 'swarm') this.userTurnCount += 1
    const uploadDir = this.getUploadDir()
    this.messages.push({ role: 'user', content: buildUserContentBlocks(text, input.attachments, uploadDir) })
    const payload: UserMessagePayload = {
      ...(input.id ? { queueId: input.id } : {}),
      text: input.displayText ?? text,
      ...(input.attachments?.length ? { attachments: input.attachments } : {}),
      ...(input.skill ? { skill: input.skill } : {}),
      ...(input.injected ? { injected: input.injected } : {}),
      ...(input.boardSeq !== undefined ? { boardSeq: input.boardSeq } : {}),
      ...(input.marker ? { marker: input.marker } : {}),
    }
    this.enqueueEmit('user_message', payload)
    this.emitContextUsage()
  }

  /** 跑一个回合（统一入口：用户消息 / 板注入） */
  private async runTurn(input: TurnInput): Promise<void> {
    const { text } = input
    this.running = true
    this.turnStartedAt = Date.now()
    this.interruptedEmittedThisTurn = false
    this.abortController = new AbortController()
    // 与外部信号联动：外部中断时一并中断本回合（finally 中移除，避免长会话累积监听）
    const onExternalAbort = () => this.abortController?.abort()
    if (this.opts.externalSignal) {
      if (this.opts.externalSignal.aborted) this.abortController.abort()
      else this.opts.externalSignal.addEventListener('abort', onExternalAbort, { once: true })
    }

    let turnOutcome: AgentTurnOutcome = { kind: 'done' }
    try {
      this.appendInput(input)
      turnOutcome = await runAgentTurn({
        beforeModelRequest: () => {
          while (this.steering.size && !this.users.paused) {
            const next = this.takeSteering()
            if (!next) break
            this.appendInput(next)
            this.publishQueue()
          }
        },
        modelClient: this.opts.modelClient,
        getModelClient: () => this.opts.modelClient,
        allTools: this.opts.tools,
        toolSpec: this.opts.toolSpec,
        isSubAgent: false,
        cwd: this.opts.cwd,
        allowedRoots: this.opts.allowedRoots,
        agentId: 'main',
        systemPrompt: this.opts.systemPrompt,
        getSystemPrompt: () => this.opts.systemPrompt,
        model: this.model,
        getModel: () => this.model,
        maxTokens: this.opts.maxTokens,
        reasoning: this.reasoning ?? undefined,
        getReasoning: () => this.reasoning ?? undefined,
        getMessages: () => this.messages,
        appendMessages: m => {
          this.messages.push(...m)
          for (const msg of m) {
            if (msg.role === 'assistant') {
              this.enqueueEmit('assistant_message', { message: msg })
            }
          }
        },
        compactThreshold: Math.round(this.contextWindow * 0.8),
        // 以真实输入 token 为基准，叠加随后新增消息的字符粗估（避免把已有历史重复计入）
        estimateTokens: () => {
          const full = this.estimateUsedTokens()
          if (this.lastInputTokens <= 0) return full
          return Math.max(full, this.lastInputTokens + Math.max(0, full - this.lastEstimateAtRequest))
        },
        compact: this.opts.summarize
          ? async () => {
              // 摘要消息自身也占用上下文：旧的摘要（若有）并入本轮待摘要内容，避免摘要套摘要
              const before = this.estimateUsedTokens()
              const res = await compactHistory(this.messages, this.opts.summarize!)
              if (!res.changed) return null
              const after = estimateTokens(res.messages)
              // 若压缩后反而没变小（摘要过长），放弃这次压缩
              if (after >= before) return null
              this.messages = res.messages
              this.lastInputTokens = 0
              this.lastEstimateAtRequest = 0
              const summaryChars = res.messages[0]?.content.reduce((n, b) => n + (b.type === 'text' ? b.text.length : 0), 0) ?? 0
              this.emitContextUsage()
              return { savedChars: res.savedChars, summaryChars }
            }
          : undefined,
        requestPermission: req => this.requestPermission(req),
        askUser: req => this.requestAskUser(req),
        requestPlanApproval: plan => this.requestPlanApproval(plan),
        emitTodo: todos => this.enqueueEmit('todo_updated', { todos }),
        getSessionProvider: this.opts.getSessionProvider,
        onBeforeFileWrite: this.opts.onBeforeFileWrite
          ? absPath => this.opts.onBeforeFileWrite!(Math.max(0, this.userTurnCount - 1), absPath)
          : undefined,
        permissionMode: this.permissionMode,
        getPermissionMode: () => this.permissionMode,
        getSessionAllowRules: () => this.sessionAllowRules,
        emit: e => this.handleLoopEvent(e),
        signal: this.abortController.signal,
      })
    } catch (err) {
      const detail = (err as Error).message || String(err)
      turnOutcome = { kind: 'failed', detail }
      console.error('[mutark] 回合执行异常:', err)
      this.enqueueEmit('status', { status: 'failed', detail })
    } finally {
      this.opts.externalSignal?.removeEventListener('abort', onExternalAbort)
      // 先复位运行态，再等待排队的事件落盘，避免 emitChain 异常导致会话永久卡死在 busy
      this.running = false
      this.turnStartedAt = null
      this.interruptedEmittedThisTurn = false
      this.abortController = null
      await this.emitChain.catch(() => {})
      for (const fn of this.turnEndHooks) {
        try {
          fn(turnOutcome)
        } catch (err) {
          console.error('[mutark] turnEnd hook 异常:', err)
        }
      }
    }
  }

  /** 中断当前回合 */
  interrupt(): void {
    this.abortController?.abort()
    if (this.users.size) {
      this.steering.clear()
      this.users.paused = true
      this.publishQueue()
    }
    // 释放所有挂起的权限请求（否则 loop 卡在 await 里无法感知中断）
    for (const [id, pending] of this.pendingPermissions) {
      clearTimeout(pending.timer)
      pending.resolve({ allowed: false, denyMessage: '用户中止了任务' })
      this.pendingPermissions.delete(id)
      this.enqueueEmit('permission_resolved', { requestId: id, allowed: false })
    }
    // 释放挂起的用户提问（补发 ask_user_resolved 避免前端残留僵尸弹窗）
    for (const [id, pending] of this.pendingQuestions) {
      clearTimeout(pending.timer)
      pending.resolve({ answers: [], cancelled: true })
      this.pendingQuestions.delete(id)
      this.enqueueEmit('ask_user_resolved', { requestId: id })
    }
    // 释放挂起的计划审批（补发 plan_approval_resolved 避免前端残留僵尸弹窗）
    for (const [id, pending] of this.pendingPlans) {
      clearTimeout(pending.timer)
      pending.resolve({ approved: false, feedback: '用户中止' })
      this.pendingPlans.delete(id)
      this.enqueueEmit('plan_approval_resolved', { requestId: id, approved: false })
    }
    // 兜底：若 loop 未能及时上报 interrupted，立即补发一次让 UI 复位（并用标志去重）
    if (!this.interruptedEmittedThisTurn) {
      if (this.running) this.interruptedEmittedThisTurn = true
      this.enqueueEmit('status', { status: 'interrupted' })
    }
  }

  /** UI 回传权限响应 */
  resolvePermission(resp: PermissionResponsePayload): void {
    // 非本 runner 当前等待的请求（如重放出的历史请求、或已超时被清理）：
    // 照常落一条 resolved，避免重放再次出现。
    const pending = this.pendingPermissions.get(resp.requestId)
    if (!pending) {
      this.enqueueEmit('permission_resolved', { requestId: resp.requestId, allowed: resp.allowed })
      return
    }
    clearTimeout(pending.timer)
    this.pendingPermissions.delete(resp.requestId)
    if (resp.allowed && pending.request.toolName) {
      const isHighRisk = pending.request.riskLevel === 'high' || Boolean(pending.request.riskReason)
      const scope = resp.rememberScope ?? (resp.alwaysAllow ? 'session' : undefined)
      if (scope && !isHighRisk) {
        let candidateRule: string | null = null
        if (typeof resp.rememberRule === 'string' && resp.rememberRule.trim()) {
          const parsed = parsePermissionRule(resp.rememberRule.trim())
          // 防止把宽泛的裸 "Bash" 写入持久规则或会话放行
          if (parsed && !(parsed.toolName.toLowerCase() === 'bash' && !parsed.pattern)) {
            candidateRule = parsed.raw
          }
        } else if (pending.request.suggestedRule) {
          candidateRule = pending.request.suggestedRule
        } else if (pending.request.toolName !== 'Bash') {
          candidateRule = pending.request.toolName
        }
        if (candidateRule) {
          this.sessionAllowRules.add(candidateRule)
          if (scope === 'persistent') {
            try {
              addPersistentPermissionRule('allow', candidateRule)
            } catch {
              /* 规则落盘失败不影响当次批准 */
            }
          }
        }
      }
    }
    pending.resolve({
      allowed: resp.allowed,
      updatedInput: resp.updatedInput,
      denyMessage: resp.denyMessage,
    })
    this.enqueueEmit('permission_resolved', {
      requestId: resp.requestId,
      allowed: resp.allowed,
    })
  }

  /** 当前未决的权限请求（用于重连快照） */
  getPendingPermissionRequests(): PermissionRequestPayload[] {
    return [...this.pendingPermissions.entries()].map(([requestId, p]) => ({
      ...p.request,
      requestId,
      autoDenyDeadline: p.deadline,
    }))
  }

  /**
   * 取消某个 agent 的未决权限请求（kill/停止成员时调用）。
   * 返回取消数量；每个取消都会落一条 permission_resolved，避免回放留下僵尸弹窗。
   */
  cancelPermissionsForAgent(agentId: string): number {
    let count = 0
    for (const [id, pending] of [...this.pendingPermissions.entries()]) {
      if ((pending.request.agentId ?? 'main') !== agentId) continue
      clearTimeout(pending.timer)
      this.pendingPermissions.delete(id)
      pending.resolve({ allowed: false, denyMessage: '成员已被停止' })
      this.enqueueEmit('permission_resolved', { requestId: id, allowed: false })
      count++
    }
    return count
  }

  /** 请求用户批准一次工具调用（主会话与子 agent 共用同一套审批/事件/超时逻辑） */
  requestPermission(req: {
    toolUseId?: string
    toolName: string
    displayName: string
    input: Record<string, unknown>
    agentId?: string
    riskLevel?: 'normal' | 'high'
    riskReason?: string
    suggestedRule?: string
  }): Promise<{ allowed: boolean; updatedInput?: Record<string, unknown>; denyMessage?: string }> {
    if (this.closed) {
      return Promise.resolve({ allowed: false, denyMessage: '会话已关闭' })
    }
    const isHighRisk = req.riskLevel === 'high' || Boolean(req.riskReason)
    // 高危或带风险原因的调用绝不走本会话自动放行，彻底消除 risky 穿透漏洞
    if (!isHighRisk && this.sessionAllowRules.size > 0) {
      const rawCommand = req.toolName === 'Bash' && typeof req.input?.command === 'string' ? req.input.command : undefined
      const rawFilePath = typeof req.input?.path === 'string' ? req.input.path : undefined
      if (
        findMatchingRule(this.sessionAllowRules, {
          toolName: req.toolName,
          command: rawCommand,
          filePath: rawFilePath,
          cwd: this.opts.cwd,
        })
      ) {
        return Promise.resolve({ allowed: true })
      }
    }
    const requestId = randomUUID()
    const timeout = this.opts.permissionTimeoutMs ?? 5 * 60_000
    const deadline = Date.now() + timeout
    const payload: PermissionRequestPayload = {
      requestId,
      toolUseId: req.toolUseId ?? '',
      toolName: req.toolName,
      displayName: req.displayName,
      input: req.input,
      // 标明发起者（子 agent 冒泡审批时用户能看到是哪个成员）
      agentId: req.agentId,
      autoDenyDeadline: deadline,
      ...(req.riskLevel ? { riskLevel: req.riskLevel } : {}),
      ...(req.riskReason ? { riskReason: req.riskReason } : {}),
      ...(req.suggestedRule ? { suggestedRule: req.suggestedRule } : {}),
    }

    return new Promise(resolve => {
      const timer = setTimeout(() => {
        this.pendingPermissions.delete(requestId)
        resolve({ allowed: false, denyMessage: '权限请求超时，已自动拒绝' })
        // 超时也要落一条 resolved，避免重放里留下永远未决的请求
        this.enqueueEmit('permission_resolved', { requestId, allowed: false })
      }, timeout)

      this.pendingPermissions.set(requestId, { resolve, timer, deadline, request: payload })

      this.enqueueEmit('permission_request', payload)
    })
  }

  /** 向用户提问并挂起等待回答（AskUserQuestion） */
  requestAskUser(req: {
    questions: Array<{ question: string; header?: string; options?: Array<{ label: string; description?: string }>; multiSelect?: boolean }>
  }): Promise<{ answers: Array<{ question: string; answer: string }>; cancelled?: boolean; images?: AskImage[] }> {
    if (this.closed) {
      return Promise.resolve({ answers: [], cancelled: true })
    }
    const requestId = randomUUID()
    const timeout = 10 * 60_000
    return new Promise(resolve => {
      const timer = setTimeout(() => {
        this.pendingQuestions.delete(requestId)
        resolve({ answers: [], cancelled: true })
        this.enqueueEmit('ask_user_resolved', { requestId })
      }, timeout)
      const payload: AskUserRequestPayload = { requestId, questions: req.questions }
      this.pendingQuestions.set(requestId, { resolve, timer, request: payload })
      this.enqueueEmit('ask_user_request', payload)
    })
  }

  /** 子 agent / 成员发起提问：冒泡到同一用户（与主会话共用挂起/超时/快照逻辑） */
  requestAskUserFromAgent(req: {
    questions: Array<{ question: string; header?: string; options?: Array<{ label: string; description?: string }>; multiSelect?: boolean }>
  }): ReturnType<SessionRunner['requestAskUser']> {
    return this.requestAskUser(req)
  }

  /** 当前未决的用户提问（用于重连快照，避免卡片在重连后丢失） */
  getPendingQuestions(): AskUserRequestPayload[] {
    return [...this.pendingQuestions.values()].map(p => p.request)
  }

  /** UI 回传用户对提问的回答（可附图片） */
  resolveAskUser(resp: {
    requestId: string
    answers: Array<{ question: string; answer: string }>
    cancelled?: boolean
    attachments?: Array<{ name?: string; mimeType?: string; dataUrl: string }>
  }): void {
    const pending = this.pendingQuestions.get(resp.requestId)
    if (!pending) return
    clearTimeout(pending.timer)
    this.pendingQuestions.delete(resp.requestId)
    pending.resolve({
      answers: resp.answers,
      cancelled: resp.cancelled,
      images: resp.cancelled ? undefined : this.parseAskImages(resp.attachments),
    })
    this.enqueueEmit('ask_user_resolved', { requestId: resp.requestId })
  }

  /** data URL → base64 图片；限制 4 张、单张 base64 ≤10MB、仅 image/* */
  private parseAskImages(
    attachments?: Array<{ name?: string; mimeType?: string; dataUrl: string }>,
  ): AskImage[] {
    if (!attachments || attachments.length === 0) return []
    const out: AskImage[] = []
    for (const att of attachments.slice(0, 4)) {
      if (!att || typeof att.dataUrl !== 'string') continue
      const m = /^data:(image\/[a-z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)$/i.exec(att.dataUrl)
      if (!m) continue
      const mediaType = (att.mimeType || m[1] || '').toLowerCase()
      if (!mediaType.startsWith('image/')) continue
      const data = (m[2] ?? '').replace(/\s+/g, '')
      if (!data || data.length > 10 * 1024 * 1024) continue
      out.push({ name: att.name, mediaType, data })
    }
    return out
  }

  /** 提交计划待审批（ExitPlanMode）：挂起等待用户批复 */
  private requestPlanApproval(plan: string): Promise<{ approved: boolean; feedback?: string }> {
    if (this.closed) {
      return Promise.resolve({ approved: false, feedback: '会话已关闭' })
    }
    const requestId = randomUUID()
    const timeout = 30 * 60_000
    return new Promise(resolve => {
      const timer = setTimeout(() => {
        this.pendingPlans.delete(requestId)
        resolve({ approved: false, feedback: '计划审批超时' })
        this.enqueueEmit('plan_approval_resolved', { requestId, approved: false })
      }, timeout)
      this.pendingPlans.set(requestId, { resolve, timer, plan })
      this.enqueueEmit('plan_approval_request', { requestId, plan })
    })
  }

  /** 当前挂起的计划审批列表（供重连快照与手机端值守首页查询） */
  getPendingPlanApprovals(): Array<{ requestId: string; plan: string }> {
    return [...this.pendingPlans.entries()].map(([requestId, entry]) => ({ requestId, plan: entry.plan }))
  }

  /** 当前是否处于运行中及本回合开始时间 */
  isTurnRunning(): boolean {
    return this.running
  }

  getTurnStartedAt(): number | null {
    return this.running ? this.turnStartedAt : null
  }

  /** UI 回传计划审批结果 */
  resolvePlanApproval(resp: { requestId: string; approved: boolean; feedback?: string }): void {
    const pending = this.pendingPlans.get(resp.requestId)
    if (!pending) return
    clearTimeout(pending.timer)
    this.pendingPlans.delete(resp.requestId)
    // 批准后切出 plan，恢复进入计划模式之前的模式（对齐 cc-haha 的 prePlanMode；
    // 此前硬编码 acceptEdits，会让 UI 显示的模式与实际执行模式不一致）
    if (resp.approved && this.permissionMode === 'plan') {
      const restore = this.prePlanMode ?? 'default'
      this.prePlanMode = null
      this.permissionMode = restore
      this.opts.onPermissionModeChanged?.(restore)
    }
    pending.resolve({ approved: resp.approved, feedback: resp.feedback })
    this.enqueueEmit('plan_approval_resolved', { requestId: resp.requestId, approved: resp.approved })
  }

  private handleLoopEvent(e: AgentLoopEvent): void {
    switch (e.type) {
      case 'status':
        if (e.status === 'interrupted') {
          if (this.interruptedEmittedThisTurn) break
          this.interruptedEmittedThisTurn = true
        }
        this.enqueueEmit('status', { status: e.status, detail: e.detail })
        break
      case 'tool_started':
        this.enqueueEmit('tool_started', { toolUseId: e.toolUseId, startedAt: e.startedAt, updatedInput: e.updatedInput })
        break
      case 'tool_preview':
        this.opts.onTransient?.('tool_preview', { toolUseId: e.toolUseId, snapshot: e.snapshot })
        break
      case 'tool_result': {
        const { type: _type, name: _name, ...payload } = e
        this.enqueueEmit('tool_result', payload)
        break
      }
      case 'assistant_message':
        // 已在 appendMessages 中处理（落盘 + 广播；前端据此把流式临时项定稿）
        break
      case 'content_start':
      case 'content_delta':
        // 流式增量：只瞬态广播给 UI，不落盘（以最终 assistant_message 为准）
        // blockType 必须始终带上——前端靠它区分 text/thinking
        this.opts.onTransient?.(e.type, {
          blockIndex: e.blockIndex,
          blockType: e.blockType,
          ...(e.type === 'content_delta' ? { delta: e.delta } : {}),
        })
        break
      case 'model_request': {
        const totalInput =
          (e.usage?.inputTokens ?? 0) +
          (e.usage?.cacheReadTokens ?? 0) +
          (e.usage?.cacheWriteTokens ?? 0)
        if (totalInput > 0) {
          // 以真实总输入 token（含 Anthropic prompt caching 的 cacheRead/cacheWrite）作为上下文用量基准
          this.lastInputTokens = totalInput
          this.lastEstimateAtRequest = this.estimateUsedTokens()
        }
        this.enqueueEmit('model_request', {
          model: e.model,
          durationMs: e.durationMs,
          status: e.status,
          usage: e.usage,
          error: e.error,
        })
        if (totalInput > 0) this.emitContextUsage()
        break
      }
      case 'context_compacted':
        this.enqueueEmit('context_compacted', {
          savedChars: e.savedChars,
          summaryChars: e.summaryChars,
          durationMs: e.durationMs,
        })
        break
    }
  }

  /** 立即手动压缩当前会话上下文（供 /compact 内置命令调用） */
  async compactNow(): Promise<{ ok: boolean; reason?: string; savedChars?: number; summaryChars?: number }> {
    if (this.running) return { ok: false, reason: '当前正在生成中，请等待本回合结束后再压缩上下文' }
    if (!this.opts.summarize) return { ok: false, reason: '当前会话未配置摘要器' }
    if (this.messages.length < 4) return { ok: false, reason: '对话历史较短，无需压缩' }
    this.enqueueEmit('status', { status: 'compacting' })
    try {
      const before = this.estimateUsedTokens()
      const res = await compactHistory(this.messages, this.opts.summarize)
      if (!res.changed) return { ok: false, reason: '当前历史不足以进一步压缩' }
      const after = estimateTokens(res.messages)
      if (after >= before) return { ok: false, reason: '摘要未缩小上下文体积，已保留原历史' }
      this.messages = res.messages
      this.lastInputTokens = 0
      this.lastEstimateAtRequest = 0
      const summaryChars =
        res.messages[0]?.content.reduce((n, b) => n + (b.type === 'text' ? b.text.length : 0), 0) ?? 0
      this.enqueueEmit('context_compacted', { savedChars: res.savedChars, summaryChars })
      this.emitContextUsage()
      return { ok: true, savedChars: res.savedChars, summaryChars }
    } catch (err) {
      return { ok: false, reason: (err as Error).message }
    } finally {
      this.enqueueEmit('status', { status: 'done' })
      await this.emitChain.catch(() => {})
    }
  }

  /** 把一次事件发射追加到串行链，保证 seq 顺序与落盘完成；内部隔离异常防止毒化整条链 */
  private enqueueEmit(type: MutarkEvent['type'], payload: unknown): void {
    this.emitChain = this.emitChain
      .then(async () => {
        try {
          const event = await this.opts.eventLog.append(type, payload)
          try {
            this.opts.onEvent(event)
          } catch (err) {
            console.error('[mutark] onEvent 回调异常:', err)
          }
        } catch (err) {
          console.error('[mutark] 事件落盘失败:', err)
        }
      })
      .catch(() => {})
  }
}
