/**
 * 统一 IM 对话运行时引擎（ImChatRuntime）
 *
 * 所有 7 大平台均通过实现轻量的 `ChatPort` + `ResponseStream` 接入本引擎，从而统一拥有：
 *   - 入站幂等去重 + 每 chatId 串行队列 + Default-Closed 配对门禁（鉴权通过后才下载附件）；
 *   - 5 态对话状态机（idle / thinking / streaming / tool_executing / permission_pending）；
 *   - 流式增量节流 + 思考链摘要 + 工具执行进展 + Markdown 内链本地图片安全回传；
 *   - 工具权限 + AskUserQuestion + PlanApproval 三类阻塞交互与桌面/手机端双向同步；
 *   - 中英文双命令（/help /status /projects /new /sessions /resume /model /mode /stop /cancel）。
 */

import { basename } from 'node:path'
import type {
  AskUserRequestPayload,
  PermissionRequestPayload,
  UserAttachment,
} from '../../shared/events.js'
import { isPermissionMode } from '../../permissions/mode.js'
import type { ImPlatform } from '../types.js'
import { ImageBlockWatcher, loadSafeOutboundImage, type LoadedOutboundImage } from './attachments.js'
import { ChatQueue } from './chatQueue.js'
import { MessageDedup } from './dedup.js'
import {
  formatAskUserRequestText,
  formatImHelp,
  formatImStatus,
  formatPermissionRequestText,
  formatPlanApprovalRequestText,
  formatToolSummary,
} from './format.js'
import type { WorkerHealthReporter } from './healthReporter.js'
import { ImHttpClient } from './httpClient.js'
import { MessageBuffer } from './messageBuffer.js'
import { PairingGate } from './pairing.js'
import {
  formatPermissionDecisionStatus,
  parseAskUserTextReply,
  parsePermissionTextReply,
  parsePlanApprovalTextReply,
  type ParsedPermissionDecision,
} from './permission.js'
import { ImSelectionState } from './selection.js'
import { ImSessionStore } from './sessionStore.js'
import { ImWsBridge, type IncomingWsMessage } from './wsBridge.js'

export interface ResponseStream {
  append(delta: string): Promise<void>
  appendThinking?(delta: string): Promise<void>
  appendToolStatus?(line: string): Promise<void>
  finish(): Promise<void>
  abort?(reason?: string): Promise<void>
}

export interface ChatPort {
  readonly platform: ImPlatform
  readonly logPrefix: string
  /** 流式节流毫秒数（默认 500ms） */
  readonly streamThrottleMs?: number
  sendNotice(chatId: string, text: string): Promise<void>
  createResponse(chatId: string): ResponseStream
  /** 可选：发送带交互按钮的权限卡片（飞书 / 钉钉 / Telegram / Slack） */
  sendPermissionPrompt?(chatId: string, req: PermissionRequestPayload): Promise<void>
  /** 可选：发送出站本地图片 */
  sendImage?(chatId: string, image: LoadedOutboundImage): Promise<void>
  /** 可选：收到用户消息后的输入中提示 */
  setTyping?(chatId: string, active: boolean): Promise<void>
}

export type InboundMessage = {
  dedupKey: string
  chatId: string
  senderId: string | number
  senderName: string
  text: string
  /** 延迟附件加载：严格在配对鉴权通过后才调用，防止未授权流量打满磁盘 */
  loadAttachments?: () => Promise<Array<{ buffer: Buffer; name: string; mimeType: string }>>
}

type ChatState = {
  phase: 'idle' | 'thinking' | 'streaming' | 'tool_executing' | 'permission_pending'
  model?: string
  permissionMode?: string
  workDir?: string
  response: ResponseStream | null
  buffer: MessageBuffer | null
  imageWatcher: ImageBlockWatcher
  pendingPermissions: Map<string, PermissionRequestPayload>
  pendingQuestions: Map<string, AskUserRequestPayload>
  pendingPlans: Map<string, { requestId: string; plan: string }>
  /** 已经向该聊天窗推送过的请求 ID（避免 WS 重连 snapshot 重复刷屏） */
  deliveredPromptIds: Set<string>
  hasStreamedAnyText: boolean
}

export class ImChatRuntime {
  private readonly queue = new ChatQueue()
  private readonly dedup = new MessageDedup()
  private readonly selection = new ImSelectionState()
  private readonly chats = new Map<string, ChatState>()
  private readonly sessionStore: ImSessionStore
  private readonly pairing: PairingGate
  readonly httpClient: ImHttpClient
  readonly bridge: ImWsBridge

  constructor(
    private readonly port: ChatPort,
    private readonly opts: {
      serverBaseUrl: string
      authToken?: string
      defaultWorkDir: string
      allowedProjectRoots: string[]
      health?: WorkerHealthReporter
      baseDir?: string
    },
  ) {
    this.sessionStore = new ImSessionStore(port.platform, opts.baseDir)
    this.pairing = new PairingGate(port.platform, opts.serverBaseUrl, opts.authToken)
    this.httpClient = new ImHttpClient(opts.serverBaseUrl, opts.authToken, opts.allowedProjectRoots)
    this.bridge = new ImWsBridge(opts.serverBaseUrl, opts.authToken)
  }

  stop(): void {
    this.bridge.closeAll()
    for (const chat of this.chats.values()) {
      chat.buffer?.clear()
    }
    this.chats.clear()
  }

  /** 处理来自各平台的消息事件 */
  handleInbound(msg: InboundMessage): Promise<void> {
    if (!this.dedup.tryAcquire(msg.dedupKey)) {
      return Promise.resolve()
    }
    return this.queue.enqueue(msg.chatId, async () => {
      try {
        await this.processInbound(msg)
        this.dedup.commit(msg.dedupKey)
      } catch (err) {
        this.dedup.release(msg.dedupKey)
        console.error(
          `${this.port.logPrefix} processInbound error:`,
          err instanceof Error ? err.message : err,
        )
        await this.safeNotice(
          msg.chatId,
          `⚠️ 处理消息失败：${err instanceof Error ? err.message : String(err)}`,
        )
      }
    })
  }

  /** 处理卡片按钮回调（如飞书 / 钉钉 / Telegram 按钮点击） */
  handlePermissionCallback(
    chatId: string,
    senderId: string | number,
    decision: ParsedPermissionDecision,
  ): Promise<void> {
    return this.queue.enqueue(chatId, async () => {
      if (!(await this.pairing.isAllowed(senderId))) {
        await this.safeNotice(chatId, '⛔ 当前账号尚未与 Mutark 配对，无法执行审批操作。')
        return
      }
      await this.applyPermissionDecision(chatId, decision)
    })
  }

  private getChat(chatId: string): ChatState {
    let state = this.chats.get(chatId)
    if (!state) {
      state = {
        phase: 'idle',
        response: null,
        buffer: null,
        imageWatcher: new ImageBlockWatcher(),
        pendingPermissions: new Map(),
        pendingQuestions: new Map(),
        pendingPlans: new Map(),
        deliveredPromptIds: new Set(),
        hasStreamedAnyText: false,
      }
      this.chats.set(chatId, state)
    }
    return state
  }

  private async safeNotice(chatId: string, text: string): Promise<void> {
    try {
      await this.port.sendNotice(chatId, text)
      this.opts.health?.markOutbound()
    } catch (err) {
      console.warn(
        `${this.port.logPrefix} sendNotice failed:`,
        err instanceof Error ? err.message : err,
      )
    }
  }

  private async syncWorkspacePolicy(): Promise<string> {
    const policy = await this.pairing.getPolicy()
    const roots = new Set<string>()
    for (const r of this.opts.allowedProjectRoots) if (r) roots.add(r)
    for (const r of policy.allowedProjectRoots) if (r) roots.add(r)
    for (const r of policy.platformAllowedProjectRoots) if (r) roots.add(r)
    const defaultDir =
      policy.platformDefaultWorkDir || policy.defaultProjectDir || this.opts.defaultWorkDir
    if (defaultDir) roots.add(defaultDir)
    this.httpClient.updateAllowedRoots([...roots])
    return defaultDir
  }

  private isBusy(chatId: string): boolean {
    const chat = this.getChat(chatId)
    return (
      chat.phase !== 'idle' ||
      chat.pendingPermissions.size > 0 ||
      chat.pendingQuestions.size > 0 ||
      chat.pendingPlans.size > 0
    )
  }

  private async processInbound(msg: InboundMessage): Promise<void> {
    this.opts.health?.markInbound()
    const trimmed = msg.text.trim()

    // 1. 配对指令优先放行（未授权用户唯一允许调用的命令）
    const pairCode = this.pairing.parsePairCommand(trimmed)
    if (pairCode) {
      const result = await this.pairing.tryPair(msg.senderId, msg.senderName, pairCode)
      await this.safeNotice(msg.chatId, result.message)
      return
    }

    // 2. Default-Closed 访问门禁（鉴权失败绝不下载附件、绝不创建会话）
    if (!(await this.pairing.isAllowed(msg.senderId))) {
      // 兼容直接发送 6 位裸配对码（与 cc-haha 体验一致）
      const bareCode = this.pairing.parseBarePairingCode(trimmed)
      if (bareCode) {
        const result = await this.pairing.tryPair(msg.senderId, msg.senderName, bareCode)
        await this.safeNotice(msg.chatId, result.message)
        return
      }
      await this.safeNotice(
        msg.chatId,
        '🔒 当前账号尚未与 Mutark 配对。\n请在桌面端打开「设置 → IM 接入」生成 6 位配对码，然后在这里直接发送该 6 位配对码（或 /pair 配对码）即可完成绑定。',
      )
      return
    }

    const defaultWorkDir = await this.syncWorkspacePolicy()

    // 3. 优先检查是否存在待回答的权限审批 / 提问 / 计划审批
    const chat = this.getChat(msg.chatId)
    if (trimmed && chat.pendingPermissions.size > 0) {
      const decision = parsePermissionTextReply(trimmed, [...chat.pendingPermissions.keys()])
      if (decision) {
        await this.applyPermissionDecision(msg.chatId, decision)
        return
      }
    }
    if (trimmed && chat.pendingQuestions.size > 0 && !trimmed.startsWith('/')) {
      const [requestId, req] = chat.pendingQuestions.entries().next().value!
      const parsed = parseAskUserTextReply(trimmed, req)
      const sent = this.bridge.sendAskUserResponse(msg.chatId, {
        requestId,
        answers: parsed.answers,
        cancelled: parsed.cancelled,
      })
      if (sent) {
        chat.pendingQuestions.delete(requestId)
        this.updateBridgeActivity(msg.chatId)
        await this.safeNotice(msg.chatId, parsed.cancelled ? '已跳过该提问。' : '✅ 已提交你的回答，继续执行中...')
      } else {
        await this.safeNotice(msg.chatId, '⚠️ 会话连接已断开，请稍后重试。')
      }
      return
    }
    if (trimmed && chat.pendingPlans.size > 0 && !trimmed.startsWith('/')) {
      const [requestId] = chat.pendingPlans.entries().next().value!
      const parsed = parsePlanApprovalTextReply(trimmed)
      const sent = this.bridge.sendPlanApprovalResponse(msg.chatId, {
        requestId,
        approved: parsed.approved,
        feedback: parsed.feedback,
      })
      if (sent) {
        chat.pendingPlans.delete(requestId)
        this.updateBridgeActivity(msg.chatId)
        await this.safeNotice(
          msg.chatId,
          parsed.approved ? '✅ 已批准实施计划，Mutark 开始执行...' : '📝 已驳回计划并附带你的反馈，正在修订...',
        )
      } else {
        await this.safeNotice(msg.chatId, '⚠️ 会话连接已断开，请稍后重试。')
      }
      return
    }

    // 4. 处理分页项目/会话选择菜单的翻页与序号
    if (trimmed && this.selection.hasPending(msg.chatId)) {
      const consumed = this.selection.tryConsume(msg.chatId, trimmed)
      if (consumed) {
        if (consumed.type === 'page' || consumed.type === 'cancelled') {
          await this.safeNotice(msg.chatId, consumed.message)
          return
        }
        if (this.isBusy(msg.chatId)) {
          await this.safeNotice(msg.chatId, '⏳ 当前会话正在执行或有待审批项，请先完成或发送 /stop 中断后再切换。')
          return
        }
        if (consumed.type === 'project') {
          await this.switchToNewSession(msg.chatId, consumed.project.realPath || consumed.project.projectPath)
          return
        }
        if (consumed.type === 'session') {
          await this.switchToExistingSession(msg.chatId, consumed.session.id, consumed.session.cwd, consumed.session.title)
          return
        }
      }
    }

    // 5. 路由内置中英文控制指令
    if (await this.tryHandleCommand(msg.chatId, trimmed, defaultWorkDir)) {
      return
    }

    // 6. 常规对话：加载附件（此时已通过鉴权）并确保绑定有效会话
    let attachments: UserAttachment[] | undefined
    if (msg.loadAttachments) {
      const rawFiles = await msg.loadAttachments()
      if (rawFiles.length > 0) {
        attachments = []
        for (const f of rawFiles) {
          try {
            const uploaded = await this.httpClient.uploadAttachment(f.buffer, f.name, f.mimeType)
            attachments.push(uploaded)
          } catch (err) {
            await this.safeNotice(
              msg.chatId,
              `⚠️ 附件「${f.name}」上传失败：${err instanceof Error ? err.message : String(err)}`,
            )
          }
        }
      }
    }

    if (!trimmed && (!attachments || attachments.length === 0)) {
      return
    }

    const ready = await this.ensureBoundSession(msg.chatId, defaultWorkDir)
    if (!ready) return

    chat.phase = 'thinking'
    chat.hasStreamedAnyText = false
    chat.imageWatcher.reset()
    this.updateBridgeActivity(msg.chatId)
    void this.port.setTyping?.(msg.chatId, true).catch(() => {})

    const sent = this.bridge.sendUserMessage(
      msg.chatId,
      trimmed || '请查看我发送的附件。',
      attachments && attachments.length > 0 ? attachments : undefined,
    )
    if (!sent) {
      chat.phase = 'idle'
      this.updateBridgeActivity(msg.chatId)
      await this.safeNotice(msg.chatId, '⚠️ 会话通道暂不可用，请稍后重试。')
    }
  }

  private async tryHandleCommand(
    chatId: string,
    trimmed: string,
    defaultWorkDir: string,
  ): Promise<boolean> {
    if (!trimmed) return false
    const lower = trimmed.toLowerCase()

    if (['/help', 'help', '帮助', '/start'].includes(lower)) {
      await this.safeNotice(chatId, formatImHelp())
      return true
    }

    if (['/cancel', '取消选择'].includes(lower)) {
      this.selection.clear(chatId)
      await this.safeNotice(chatId, '已清除当前选择菜单。')
      return true
    }

    if (['/stop', '停止', '中断'].includes(lower)) {
      const sent = this.bridge.sendInterrupt(chatId)
      await this.closeActiveResponse(chatId, '任务已中断')
      await this.safeNotice(chatId, sent ? '⏹ 已发送中断信号。' : '当前没有正在运行的会话。')
      return true
    }

    if (['/status', '状态'].includes(lower)) {
      const stored = this.sessionStore.get(chatId)
      const chat = this.getChat(chatId)
      if (!stored) {
        await this.safeNotice(chatId, formatImStatus(null))
      } else {
        await this.safeNotice(
          chatId,
          formatImStatus({
            sessionId: stored.sessionId,
            workDir: stored.workDir,
            projectName: basename(stored.workDir) || stored.workDir,
            state: chat.phase,
            model: chat.model,
            permissionMode: chat.permissionMode,
            pendingCount:
              chat.pendingPermissions.size + chat.pendingQuestions.size + chat.pendingPlans.size,
          }),
        )
      }
      return true
    }

    if (['/projects', '项目列表', '项目'].includes(lower)) {
      const projects = await this.httpClient.listRecentProjects()
      await this.safeNotice(chatId, this.selection.openProjects(chatId, projects))
      return true
    }

    if (['/sessions', '/resume', '会话列表', '继续会话'].includes(lower)) {
      const sessions = await this.httpClient.listSessions()
      await this.safeNotice(chatId, this.selection.openSessions(chatId, sessions))
      return true
    }

    const newMatch = trimmed.match(/^(?:\/new|新会话)(?:\s+([\s\S]+))?$/i)
    if (newMatch) {
      if (this.isBusy(chatId)) {
        await this.safeNotice(chatId, '⏳ 当前会话正在运行或有待审批项，请先完成或发送 /stop 中断后再新建会话。')
        return true
      }
      const query = (newMatch[1] ?? '').trim()
      if (!query) {
        const stored = this.sessionStore.get(chatId)
        await this.switchToNewSession(chatId, stored?.workDir || defaultWorkDir)
        return true
      }
      const matched = await this.httpClient.matchProject(query)
      if (matched.project) {
        await this.switchToNewSession(chatId, matched.project.realPath || matched.project.projectPath)
        return true
      }
      if (matched.ambiguous?.length) {
        await this.safeNotice(chatId, this.selection.openProjects(chatId, matched.ambiguous))
        return true
      }
      await this.safeNotice(chatId, `未找到匹配的允许项目「${query}」，可发送 /projects 查看可用列表。`)
      return true
    }

    const modelMatch = trimmed.match(/^\/model(?:\s+(.+))?$/i)
    if (modelMatch) {
      const query = (modelMatch[1] ?? '').trim()
      const catalog = await this.httpClient.getProviders()
      if (!query) {
        const lines = ['🧠 可用模型列表：', '']
        for (const p of catalog.providers) {
          const isDef = p.id === catalog.defaultProviderId ? '（默认）' : ''
          const models = p.models?.length ? p.models.join(', ') : p.model
          lines.push(`• ${p.name}${isDef}：${models}`)
        }
        lines.push('', '发送 `/model 模型名` 可热切换当前会话模型。')
        await this.safeNotice(chatId, lines.join('\n'))
        return true
      }
      const ready = await this.ensureBoundSession(chatId, defaultWorkDir)
      if (!ready) return true
      let matchedCardId: string | undefined
      let matchedModel = query
      for (const p of catalog.providers) {
        const candidates = [p.model, ...(p.models ?? [])].filter(Boolean)
        const hit = candidates.find(m => m.toLowerCase() === query.toLowerCase())
          ?? candidates.find(m => m.toLowerCase().includes(query.toLowerCase()))
        if (hit) {
          matchedCardId = p.id
          matchedModel = hit
          break
        }
      }
      const sent = this.bridge.sendSetModel(chatId, matchedModel, matchedCardId)
      if (sent) {
        this.getChat(chatId).model = matchedModel
        await this.safeNotice(chatId, `✅ 已切换当前会话模型为：${matchedModel}`)
      } else {
        await this.safeNotice(chatId, '⚠️ 切换模型失败，当前会话未连接。')
      }
      return true
    }

    const modeMatch = trimmed.match(/^\/mode(?:\s+(\S+))?$/i)
    if (modeMatch) {
      const modeArg = (modeMatch[1] ?? '').trim()
      if (!modeArg) {
        const cur = this.getChat(chatId).permissionMode ?? 'default'
        await this.safeNotice(
          chatId,
          `当前权限模式：${cur}\n可选模式：default（每次审批）、auto-edit（自动修改文件，命令仍审批）、plan（只读计划模式）。\n用法：/mode plan`,
        )
        return true
      }
      if (!isPermissionMode(modeArg)) {
        await this.safeNotice(chatId, `无效的权限模式「${modeArg}」，支持：default / auto-edit / plan / bypass`)
        return true
      }
      const ready = await this.ensureBoundSession(chatId, defaultWorkDir)
      if (!ready) return true
      this.bridge.sendSetPermissionMode(chatId, modeArg)
      this.getChat(chatId).permissionMode = modeArg
      await this.safeNotice(chatId, `✅ 已将权限模式切换为：${modeArg}`)
      return true
    }

    return false
  }

  private async ensureBoundSession(chatId: string, defaultWorkDir: string): Promise<boolean> {
    const stored = this.sessionStore.get(chatId)
    if (stored) {
      if (this.bridge.getSessionId(chatId) === stored.sessionId && this.bridge.isConnected(chatId)) {
        return true
      }
      // 尝试恢复已有会话并建立 WS
      const restored = await this.httpClient.restoreSession(stored.sessionId).catch(() => false)
      if (restored) {
        try {
          await this.bridge.connect(
            chatId,
            stored.sessionId,
            m => this.handleServerMessage(chatId, m),
            { startFromLatest: true },
          )
          this.getChat(chatId).workDir = stored.workDir
          return true
        } catch {
          await this.safeNotice(chatId, '⚠️ 正在重连 Mutark 会话，请稍后再试。')
          return false
        }
      }
      // 历史会话不存在（已删除），清除旧绑定并自动建新会话
      this.sessionStore.delete(chatId)
    }
    return this.switchToNewSession(chatId, defaultWorkDir, true)
  }

  private async switchToNewSession(
    chatId: string,
    workDir: string,
    silent = false,
  ): Promise<boolean> {
    this.selection.clear(chatId)
    await this.closeActiveResponse(chatId)
    this.resetTransientState(chatId)
    const sessionId = await this.httpClient.createSession(workDir)
    await this.bridge.connect(
      chatId,
      sessionId,
      m => this.handleServerMessage(chatId, m),
      { startFromLatest: false },
    )
    this.sessionStore.set(chatId, sessionId, workDir)
    this.getChat(chatId).workDir = workDir
    if (!silent) {
      await this.safeNotice(
        chatId,
        `🆕 已在项目「${basename(workDir) || workDir}」创建新会话\n目录：${workDir}`,
      )
    }
    return true
  }

  private async switchToExistingSession(
    chatId: string,
    sessionId: string,
    workDir: string,
    title?: string,
  ): Promise<void> {
    this.selection.clear(chatId)
    await this.closeActiveResponse(chatId)
    this.resetTransientState(chatId)
    const ok = await this.httpClient.restoreSession(sessionId)
    if (!ok) {
      await this.safeNotice(chatId, '⚠️ 恢复会话失败，该会话可能已被删除。')
      return
    }
    await this.bridge.connect(
      chatId,
      sessionId,
      m => this.handleServerMessage(chatId, m),
      { startFromLatest: true },
    )
    this.sessionStore.set(chatId, sessionId, workDir)
    this.getChat(chatId).workDir = workDir
    await this.safeNotice(
      chatId,
      `🔄 已切换到会话「${title || sessionId}」\n项目：${basename(workDir) || workDir}`,
    )
  }

  private async applyPermissionDecision(
    chatId: string,
    decision: ParsedPermissionDecision,
  ): Promise<void> {
    const chat = this.getChat(chatId)
    if (!chat.pendingPermissions.has(decision.requestId)) {
      await this.safeNotice(chatId, '该权限请求已处理或已超时。')
      return
    }
    const sent = this.bridge.sendPermissionResponse(chatId, {
      requestId: decision.requestId,
      allowed: decision.allowed,
      alwaysAllow: decision.alwaysAllow,
      denyMessage: decision.denyMessage,
    })
    if (sent) {
      chat.pendingPermissions.delete(decision.requestId)
      if (chat.pendingPermissions.size === 0 && chat.phase === 'permission_pending') {
        chat.phase = 'tool_executing'
      }
      this.updateBridgeActivity(chatId)
      await this.safeNotice(chatId, formatPermissionDecisionStatus(decision))
    } else {
      await this.safeNotice(chatId, '⚠️ 权限响应发送失败，请检查会话状态。')
    }
  }

  private async handleServerMessage(chatId: string, msg: IncomingWsMessage): Promise<void> {
    const chat = this.getChat(chatId)

    if (msg.kind === 'error') {
      await this.closeActiveResponse(chatId, msg.message)
      chat.phase = 'idle'
      this.updateBridgeActivity(chatId)
      await this.safeNotice(chatId, `⚠️ ${msg.message}`)
      return
    }

    if (msg.kind === 'control') {
      if (msg.type === 'permission_snapshot') {
        for (const req of msg.requests) {
          await this.deliverPermissionPrompt(chatId, req)
        }
      } else if (msg.type === 'ask_user_snapshot') {
        for (const q of msg.questions) {
          await this.deliverAskUserPrompt(chatId, q)
        }
      } else if (msg.type === 'plan_approval_snapshot') {
        for (const p of msg.plans) {
          await this.deliverPlanApprovalPrompt(chatId, p)
        }
      }
      return
    }

    const event = msg.event
    switch (event.type) {
      case 'content_delta': {
        chat.phase = 'streaming'
        this.ensureActiveResponse(chatId)
        if (event.payload.blockType === 'thinking') {
          if (chat.response?.appendThinking) {
            await chat.response.appendThinking(event.payload.delta)
          }
        } else if (event.payload.delta) {
          chat.hasStreamedAnyText = true
          chat.buffer!.append(event.payload.delta)
          const imgs = chat.imageWatcher.push(event.payload.delta)
          for (const img of imgs) {
            void this.dispatchOutboundImage(chatId, img.source)
          }
        }
        break
      }

      case 'tool_use_complete': {
        chat.phase = 'tool_executing'
        this.ensureActiveResponse(chatId)
        if (chat.response?.appendToolStatus) {
          await chat.response.appendToolStatus(
            formatToolSummary(event.payload.name, event.payload.input),
          )
        }
        break
      }

      case 'permission_request': {
        await this.deliverPermissionPrompt(chatId, event.payload)
        break
      }

      case 'permission_resolved': {
        const hadPending = chat.pendingPermissions.delete(event.payload.requestId)
        if (hadPending) {
          if (chat.pendingPermissions.size === 0 && chat.phase === 'permission_pending') {
            chat.phase = 'tool_executing'
          }
          this.updateBridgeActivity(chatId)
          await this.safeNotice(
            chatId,
            event.payload.allowed
              ? 'ℹ️ 该权限请求已在其他端批准，继续执行中。'
              : 'ℹ️ 该权限请求已在其他端拒绝。',
          )
        }
        break
      }

      case 'ask_user_request': {
        await this.deliverAskUserPrompt(chatId, event.payload)
        break
      }

      case 'ask_user_resolved': {
        if (chat.pendingQuestions.delete(event.payload.requestId)) {
          this.updateBridgeActivity(chatId)
          await this.safeNotice(chatId, 'ℹ️ 该提问已在其他端完成回答。')
        }
        break
      }

      case 'plan_approval_request': {
        await this.deliverPlanApprovalPrompt(chatId, event.payload)
        break
      }

      case 'plan_approval_resolved': {
        if (chat.pendingPlans.delete(event.payload.requestId)) {
          this.updateBridgeActivity(chatId)
          await this.safeNotice(
            chatId,
            event.payload.approved ? 'ℹ️ 实施计划已在其他端批准。' : 'ℹ️ 实施计划已在其他端驳回。',
          )
        }
        break
      }

      case 'model_changed': {
        chat.model = event.payload.model
        break
      }

      case 'permission_mode_changed': {
        chat.permissionMode = event.payload.mode
        break
      }

      case 'assistant_message': {
        // 兜底：若某些非流式供应商未触发 content_delta，直接从完整 assistant_message 提取正文
        if (!chat.hasStreamedAnyText && Array.isArray(event.payload?.message?.content)) {
          const fallbackText = event.payload.message.content
            .map((b: any) => (b && b.type === 'text' && typeof b.text === 'string' ? b.text : ''))
            .join('')
            .trim()
          if (fallbackText) {
            chat.hasStreamedAnyText = true
            this.ensureActiveResponse(chatId)
            chat.buffer!.append(fallbackText)
          }
        }
        break
      }

      case 'notice': {
        if (event.payload.text) {
          await this.safeNotice(chatId, event.payload.text)
        }
        break
      }

      case 'status': {
        const st = event.payload.status
        if (st === 'done' || st === 'interrupted' || st === 'failed' || st === 'idle') {
          await this.finishActiveResponse(chatId)
          chat.phase = 'idle'
          this.updateBridgeActivity(chatId)
          void this.port.setTyping?.(chatId, false).catch(() => {})
          if (st === 'failed' && event.payload.detail) {
            await this.safeNotice(chatId, `❌ 执行失败：${event.payload.detail}`)
          }
        } else if (st === 'building_context' || st === 'compacting') {
          chat.phase = 'thinking'
          this.updateBridgeActivity(chatId)
        } else if (st === 'awaiting_permission') {
          chat.phase = 'permission_pending'
          this.updateBridgeActivity(chatId)
        }
        break
      }
    }
  }

  private async deliverPermissionPrompt(
    chatId: string,
    req: PermissionRequestPayload,
  ): Promise<void> {
    const chat = this.getChat(chatId)
    chat.pendingPermissions.set(req.requestId, req)
    chat.phase = 'permission_pending'
    this.updateBridgeActivity(chatId)
    if (chat.deliveredPromptIds.has(req.requestId)) return
    chat.deliveredPromptIds.add(req.requestId)
    // 先把正在流式的文字收尾，避免审批卡被流式气泡遮挡
    await this.finishActiveResponse(chatId)
    if (this.port.sendPermissionPrompt) {
      await this.port.sendPermissionPrompt(chatId, req)
      this.opts.health?.markOutbound()
    } else {
      await this.safeNotice(chatId, formatPermissionRequestText(req, true))
    }
  }

  private async deliverAskUserPrompt(chatId: string, req: AskUserRequestPayload): Promise<void> {
    const chat = this.getChat(chatId)
    chat.pendingQuestions.set(req.requestId, req)
    chat.phase = 'permission_pending'
    this.updateBridgeActivity(chatId)
    if (chat.deliveredPromptIds.has(req.requestId)) return
    chat.deliveredPromptIds.add(req.requestId)
    await this.finishActiveResponse(chatId)
    await this.safeNotice(chatId, formatAskUserRequestText(req))
  }

  private async deliverPlanApprovalPrompt(
    chatId: string,
    req: { requestId: string; plan: string },
  ): Promise<void> {
    const chat = this.getChat(chatId)
    chat.pendingPlans.set(req.requestId, req)
    chat.phase = 'permission_pending'
    this.updateBridgeActivity(chatId)
    if (chat.deliveredPromptIds.has(req.requestId)) return
    chat.deliveredPromptIds.add(req.requestId)
    await this.finishActiveResponse(chatId)
    await this.safeNotice(chatId, formatPlanApprovalRequestText(req.plan))
  }

  private ensureActiveResponse(chatId: string): void {
    const chat = this.getChat(chatId)
    if (chat.response && chat.buffer) return
    const response = this.port.createResponse(chatId)
    chat.response = response
    chat.buffer = new MessageBuffer(
      async delta => {
        await response.append(delta)
        this.opts.health?.markOutbound()
      },
      this.port.streamThrottleMs ?? 500,
    )
  }

  private async finishActiveResponse(chatId: string): Promise<void> {
    const chat = this.getChat(chatId)
    const buffer = chat.buffer
    const response = chat.response
    chat.buffer = null
    chat.response = null
    if (buffer) await buffer.flush()
    if (response) {
      try {
        await response.finish()
        this.opts.health?.markOutbound()
      } catch (err) {
        console.warn(`${this.port.logPrefix} response.finish failed:`, err instanceof Error ? err.message : err)
      }
    }
  }

  private async closeActiveResponse(chatId: string, reason?: string): Promise<void> {
    const chat = this.getChat(chatId)
    const buffer = chat.buffer
    const response = chat.response
    chat.buffer = null
    chat.response = null
    buffer?.clear()
    if (response) {
      try {
        if (response.abort) await response.abort(reason)
        else await response.finish()
      } catch {
        /* ignore */
      }
    }
  }

  private resetTransientState(chatId: string): void {
    const chat = this.getChat(chatId)
    chat.phase = 'idle'
    chat.pendingPermissions.clear()
    chat.pendingQuestions.clear()
    chat.pendingPlans.clear()
    chat.deliveredPromptIds.clear()
    chat.imageWatcher.reset()
    chat.hasStreamedAnyText = false
    this.updateBridgeActivity(chatId)
  }

  private updateBridgeActivity(chatId: string): void {
    const chat = this.getChat(chatId)
    const pendingCount =
      chat.pendingPermissions.size + chat.pendingQuestions.size + chat.pendingPlans.size
    this.bridge.markActivity(chatId, chat.phase !== 'idle', pendingCount)
  }

  private async dispatchOutboundImage(chatId: string, source: string): Promise<void> {
    if (!this.port.sendImage) return
    const workDir = this.getChat(chatId).workDir || this.sessionStore.get(chatId)?.workDir
    if (!workDir) return
    const loaded = loadSafeOutboundImage(source, workDir)
    if (!loaded) return
    try {
      await this.port.sendImage(chatId, loaded)
      this.opts.health?.markOutbound()
    } catch (err) {
      console.warn(`${this.port.logPrefix} sendImage failed:`, err instanceof Error ? err.message : err)
    }
  }
}
