/**
 * WebSocket 事件分发器 —— 将服务端 MutarkEvent 归约到各 store（按 sessionId 隔离）
 *
 * 性能优化：
 *   - 对高频 content_delta（text/thinking）使用 requestAnimationFrame 批量合并，
 *     避免长输出时每收到 1 个 token 就触发一次 Markdown 全量解析与 DOMPurify 净化。
 *   - 在 content_start / assistant_message / 轮次终态到达前强制 flush 缓冲，保证状态一致。
 */

import type { WsIncoming } from './websocket'
import { useSessionStore } from '../stores/sessionStore'
import { useTeamStore } from '../stores/teamStore'
import { usePlanStore } from '../stores/planStore'
import { useSwarmStore } from '../stores/swarmStore'
import { useSkillStore } from '../stores/skillStore'

export type WsHandler = ((msg: WsIncoming) => void) & { dispose: () => void }

export function createWsHandler(sessionId: string): WsHandler {
  let pendingText = ''
  let pendingThinking = 0
  let rafId: number | null = null
  let disposed = false

  const flushDeltas = () => {
    if (rafId !== null && typeof cancelAnimationFrame === 'function') {
      cancelAnimationFrame(rafId)
    }
    rafId = null
    if (disposed) {
      pendingText = ''
      pendingThinking = 0
      return
    }
    if (pendingText || pendingThinking) {
      const text = pendingText
      const thinking = pendingThinking
      pendingText = ''
      pendingThinking = 0
      useSessionStore.getState().appendStreamingBatch(sessionId, text, thinking)
    }
  }

  const scheduleFlush = () => {
    if (disposed || rafId !== null) return
    if (typeof requestAnimationFrame === 'function') {
      rafId = requestAnimationFrame(flushDeltas)
    } else {
      flushDeltas()
    }
  }

  const handle = ((msg: WsIncoming) => {
    if (disposed) return
    if (msg.kind === 'control') {
      // 重连快照：完整保留全部未决权限/提问队列，避免多子 Agent 并发审批互相覆盖
      const ss0 = useSessionStore.getState()
      if (msg.type === 'permission_snapshot' && Array.isArray(msg.requests)) {
        const list = (msg.requests as any[])
          .filter(r => r?.requestId)
          .map(r => ({
            requestId: r.requestId,
            toolName: r.toolName,
            displayName: r.displayName,
            input: r.input ?? {},
            agentId: r.agentId,
            riskLevel: r.riskLevel,
            riskReason: r.riskReason,
            suggestedRule: r.suggestedRule,
          }))
        ss0.replacePermissions(sessionId, list)
      } else if (msg.type === 'ask_user_snapshot' && Array.isArray(msg.questions)) {
        const list = (msg.questions as any[])
          .filter(q => q?.requestId)
          .map(q => ({ requestId: q.requestId, questions: q.questions ?? [] }))
        ss0.replaceQuestions(sessionId, list)
      } else if (msg.type === 'plan_approval_snapshot' && Array.isArray(msg.plans)) {
        const first = msg.plans.find(p => p?.requestId && typeof p.plan === 'string')
        ss0.setPlan(sessionId, first ? { requestId: first.requestId, plan: first.plan } : null)
      }
      return
    }
    if (msg.kind === 'error') {
      // 使用非阻塞会话系统提示替代 window.alert，避免阻塞渲染线程/心跳或造成 Windows 输入框失焦
      const text = msg.message ?? '请求失败'
      console.warn('[mutark]', text)
      useSessionStore.getState().addSystem(sessionId, `操作失败：${text}`)
      return
    }
    if (msg.kind !== 'event' || !msg.event) return
    const { type, payload } = msg.event
    const p = payload as any
    const ss = useSessionStore.getState()
    const ts = useTeamStore.getState()
    const sw = useSwarmStore.getState()

    switch (type) {
      case 'status':
        ss.setStatus(sessionId, p.status)
        ss.setCompacting(sessionId, p.status === 'compacting', msg.event.ts)
        if (p.status === 'interrupted' || p.status === 'failed') {
          ss.cancelRunningTools(sessionId)
        }
        // 把失败原因显示在对话里，避免只看到顶部 failed 却不知道为什么没回复
        if (p.status === 'failed' && typeof p.detail === 'string' && p.detail.trim()) {
          ss.addSystem(sessionId, `请求失败：${p.detail}`)
        } else if (p.status === 'done' && typeof p.detail === 'string' && p.detail.trim()) {
          // 达到 maxTurns 等安全停止：中性提示，不当成错误
          ss.addNotice(sessionId, p.detail)
        }
        if (p.status === 'done' || p.status === 'interrupted' || p.status === 'failed') {
          flushDeltas()
          ss.clearStreaming(sessionId)
          if (typeof window !== 'undefined' && typeof CustomEvent === 'function') {
            window.dispatchEvent(new CustomEvent('mutark:refresh-sessions'))
          }
        }
        break
      case 'model_request':
        if (p.usage?.outputTokens) ss.setLastTokens(sessionId, p.usage.outputTokens)
        break
      case 'context_usage':
        ss.setContextUsage(sessionId, {
          usedTokens: p.usedTokens ?? 0,
          windowTokens: p.windowTokens ?? 0,
          thresholdTokens: p.thresholdTokens ?? 0,
          source: p.source ?? '',
        })
        break
      case 'context_compacted':
        ss.addCompactionDivider(sessionId, p.savedChars ?? 0, p.summaryChars, p.durationMs)
        break
      case 'queue_snapshot':
        ss.setQueue(sessionId, p)
        break
      case 'user_message':
        if (p.injected === 'swarm') break
        if (typeof p.text === 'string') {
          const atts = Array.isArray(p.attachments)
            ? p.attachments.map((a: any) => {
                if (typeof a === 'string') return { name: a }
                const name = typeof a?.name === 'string' && a.name ? a.name : '附件'
                const mimeType = typeof a?.mimeType === 'string' ? a.mimeType : undefined
                const isImg =
                  mimeType?.startsWith('image/') ||
                  (typeof a?.dataUrl === 'string' && a.dataUrl.startsWith('data:image/'))
                // 仅图片保留 dataUrl 用于缩略图预览；非图片文件绝不把超大 base64 塞进前端状态
                return {
                  name,
                  ...(mimeType ? { mimeType } : {}),
                  ...(isImg && typeof a?.dataUrl === 'string' ? { dataUrl: a.dataUrl } : {}),
                  ...(typeof a?.path === 'string' ? { path: a.path } : {}),
                  ...(typeof a?.size === 'number' ? { size: a.size } : {}),
                }
              })
            : undefined
          ss.addUser(sessionId, p.text, atts, p.queueId, msg.event.ts)
        }
        break
      case 'content_start':
        if (p.blockType === 'text') {
          flushDeltas()
          ss.clearStreaming(sessionId)
        }
        break
      case 'content_delta':
        if (typeof p.delta === 'string') {
          if (p.blockType === 'text') {
            pendingText += p.delta
            scheduleFlush()
          } else if (p.blockType === 'thinking') {
            pendingThinking += p.delta.length
            scheduleFlush()
          }
        }
        break
      case 'assistant_message': {
        flushDeltas()
        ss.clearStreaming(sessionId)
        for (const block of p.message?.content ?? []) {
          if (block.type === 'text' && block.text) {
            ss.addAssistantText(sessionId, block.text, msg.event.ts)
          } else if (block.type === 'tool_use') {
            ss.addToolCall(sessionId, block.id, block.name, block.input)
          }
        }
        break
      }
      case 'tool_started':
        ss.updateTool(sessionId, p.toolUseId, { startedAt: p.startedAt, ...(p.updatedInput && { input: p.updatedInput }) })
        break
      case 'tool_preview':
        ss.updateTool(sessionId, p.toolUseId, { preview: p.snapshot })
        break
      case 'tool_result':
        ss.updateTool(sessionId, p.toolUseId, {
          ...(p.startedAt != null && { startedAt: p.startedAt }),
          finishedAt: p.finishedAt, durationMs: p.durationMs, preview: undefined,
          result: {
            content: p.content,
            isError: p.isError,
            outcome: p.outcome,
            cancelled: p.outcome === 'cancelled',
            ...(Array.isArray(p.images) && p.images.length > 0 ? { images: p.images } : {}),
            ...(p.mcpMeta && typeof p.mcpMeta === 'object' ? { mcpMeta: p.mcpMeta } : {}),
          },
        })
        break
      case 'permission_request':
        ss.enqueuePermission(sessionId, {
          requestId: p.requestId,
          toolName: p.toolName,
          displayName: p.displayName,
          input: p.input,
          agentId: p.agentId,
          riskLevel: p.riskLevel,
          riskReason: p.riskReason,
          suggestedRule: p.suggestedRule,
        })
        break
      case 'permission_resolved':
        ss.resolvePermission(sessionId, p.requestId)
        break
      case 'ask_user_request':
        ss.enqueueQuestion(sessionId, { requestId: p.requestId, questions: p.questions })
        break
      case 'ask_user_resolved':
        ss.resolveQuestion(sessionId, p.requestId)
        break
      case 'plan_approval_request':
        ss.setPlan(sessionId, { requestId: p.requestId, plan: p.plan })
        break
      case 'plan_approval_resolved':
        ss.resolvePlan(sessionId, p.requestId)
        break
      case 'permission_mode_changed':
        // 运行时自发的模式切换（如计划批准后退出 plan）同步到 UI 胶囊。
        // 仅当该会话是当前激活会话时更新全局设置，避免后台会话覆盖用户选择。
        if (p.mode && useSessionStore.getState().activeId === sessionId) {
          if (typeof window !== 'undefined' && typeof CustomEvent === 'function') {
            window.dispatchEvent(new CustomEvent('mutark:permission-mode', { detail: p.mode }))
          }
        }
        break
      case 'model_changed':
        if (typeof p?.model === 'string' && p.model) {
          ss.setTabModel(sessionId, p.model)
          if (typeof window !== 'undefined' && typeof Event === 'function') {
            window.dispatchEvent(new Event('mutark:refresh-sessions'))
          }
        }
        break
      case 'agent_spawned':
        ts.upsertAgent(sessionId, { ...p })
        break
      case 'agent_status':
        ts.setAgentStatus(sessionId, p.agentId, p.status, p.detail)
        break
      case 'agent_message': {
        const item = {
          kind: p.kind,
          text: p.text,
          toolName: p.toolName,
          toolUseId: p.toolUseId,
          isError: p.isError,
          input: p.input,
        }
        if (p.scope === 'swarm') sw.addMemberMessage(sessionId, p.agentId, item)
        else ts.addAgentMessage(sessionId, p.agentId, item as never)
        break
      }
      case 'agent_activity': {
        if (p?.agentId && p?.kind) {
          const act = {
            agentId: p.agentId,
            kind: p.kind,
            phase: p.phase,
            delta: p.delta,
            toolUseId: p.toolUseId,
            input: p.input,
            preview: p.preview,
            startedAt: p.startedAt,
          }
          if (p.scope === 'swarm' || String(p.agentId).startsWith('swarm:')) {
            sw.applyMemberActivity(sessionId, act)
          } else {
            ts.applyAgentActivity(sessionId, act)
          }
        }
        break
      }
      case 'swarm_mode': {
        const mode = p?.mode === 'swarm' ? 'swarm' : 'none'
        sw.setMode(sessionId, mode)
        if (mode === 'swarm') {
          if (typeof p.title === 'string' && p.title) sw.setTitle(sessionId, p.title)
          sw.bumpView(sessionId)
        }
        break
      }
      case 'board_post':
        sw.setMode(sessionId, 'swarm')
        sw.applyBoardPost(sessionId, p)
        break
      case 'swarm_member':
        // 仅当存在非 coordinator 成员时才隐式视为 swarm；单独的 coordinator 事件不得误触发 Swarm UI
        if (p.name === 'coordinator') {
          sw.setCoordinator(sessionId, p)
        } else {
          sw.setMode(sessionId, 'swarm')
          sw.upsertMember(sessionId, p)
        }
        break
      case 'swarm_waiting':
        sw.setMode(sessionId, 'swarm')
        sw.upsertMember(sessionId, {
          name: p.member,
          state: p.state ?? 'waiting',
          waitSince: p.since ?? null,
          wakeMode: p.mentionsOnly ? 'mentions' : 'any',
        })
        break
      case 'swarm_title':
        sw.setMode(sessionId, 'swarm')
        sw.setTitle(sessionId, p.title ?? '')
        // 启动 swarm 时没有成员事件，靠这里触发一次全量快照，UI 才会切到 Swarm
        sw.bumpView(sessionId)
        break
      case 'swarm_plan':
        sw.setMode(sessionId, 'swarm')
        sw.applyPlan(sessionId, p.plan ?? null)
        break
      case 'swarm_view':
        sw.bumpView(sessionId)
        break
      case 'swarm_channel':
        // 频道变化：让 SwarmPage 重新拉一次快照
        sw.bumpView(sessionId)
        break
      case 'mailbox_event':
        ts.addComm(sessionId, { ...p, ts: msg.event.ts ?? Date.now() })
        break
      case 'skills_updated':
        void useSkillStore.getState().reload()
        break
      case 'notice':
        if (typeof p.text === 'string') ss.addSystem(sessionId, p.text)
        break
      case 'todo_updated':
        ss.setTodos(sessionId, Array.isArray(p.todos) ? p.todos : [])
        break
      case 'task_updated':
        ts.upsertTask(sessionId, {
          taskId: p.taskId,
          subject: p.subject,
          status: p.status,
          ownerId: p.ownerId,
          blockedBy: p.blockedBy ?? [],
        })
        break
      case 'plan_changed':
        usePlanStore.getState().upsert(sessionId, {
          planId: p.planId,
          teamName: p.teamName,
          revision: p.revision,
          state: p.state,
          members: p.members ?? [],
          tasks: p.tasks ?? [],
        })
        break
    }
  }) as WsHandler

  handle.dispose = () => {
    disposed = true
    pendingText = ''
    pendingThinking = 0
    if (rafId !== null && typeof cancelAnimationFrame === 'function') {
      cancelAnimationFrame(rafId)
    }
    rafId = null
  }

  return handle
}
