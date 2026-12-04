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

export function createWsHandler(sessionId: string): (msg: WsIncoming) => void {
  let pendingText = ''
  let pendingThinking = 0
  let rafId: number | null = null

  const flushDeltas = () => {
    if (rafId !== null && typeof cancelAnimationFrame === 'function') {
      cancelAnimationFrame(rafId)
    }
    rafId = null
    if (pendingText || pendingThinking) {
      const text = pendingText
      const thinking = pendingThinking
      pendingText = ''
      pendingThinking = 0
      useSessionStore.getState().appendStreamingBatch(sessionId, text, thinking)
    }
  }

  const scheduleFlush = () => {
    if (rafId !== null) return
    if (typeof requestAnimationFrame === 'function') {
      rafId = requestAnimationFrame(flushDeltas)
    } else {
      flushDeltas()
    }
  }

  return (msg: WsIncoming) => {
    if (msg.kind === 'control') {
      // 重连快照：补回只存在于 runner 内存里的未决权限/提问（否则重连后卡片消失）
      const ss0 = useSessionStore.getState()
      if (msg.type === 'permission_snapshot' && Array.isArray(msg.requests) && msg.requests.length > 0) {
        const r = msg.requests[0] as any
        if (r?.requestId) {
          ss0.setPermission(sessionId, {
            requestId: r.requestId,
            toolName: r.toolName,
            displayName: r.displayName,
            input: r.input ?? {},
            agentId: r.agentId,
          })
        }
      } else if (msg.type === 'ask_user_snapshot' && Array.isArray(msg.questions) && msg.questions.length > 0) {
        const q = msg.questions[0] as any
        if (q?.requestId) ss0.setQuestion(sessionId, { requestId: q.requestId, questions: q.questions ?? [] })
      }
      return
    }
    if (msg.kind === 'error') {
      // 后端拒绝类错误（如 swarm 启动冲突、成员不存在）需要让用户看到
      const text = msg.message ?? '请求失败'
      console.warn('[mutark]', text)
      if (typeof window !== 'undefined') window.alert(text)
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
        ss.setCompacting(sessionId, p.status === 'compacting')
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
          window.dispatchEvent(new CustomEvent('mutark:refresh-sessions'))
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
        ss.addCompactionDivider(sessionId, p.savedChars ?? 0)
        break
      case 'user_message':
        // swarm 板唤醒注入只用于驱动协调者模型，不在主对话里显示（留言只在留言板里看）
        if (p.injected === 'swarm') break
        if (typeof p.text === 'string') {
          const names = Array.isArray(p.attachments)
            ? p.attachments.map((a: any) => (typeof a?.name === 'string' && a.name ? a.name : '附件'))
            : undefined
          ss.addUser(sessionId, p.text, names)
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
            ss.addAssistantText(sessionId, block.text)
          } else if (block.type === 'tool_use') {
            ss.addToolCall(sessionId, block.id, block.name, block.input)
          }
        }
        break
      }
      case 'tool_result':
        ss.addToolResult(sessionId, p.toolUseId, p.content, p.isError)
        break
      case 'permission_request':
        ss.setPermission(sessionId, {
          requestId: p.requestId,
          toolName: p.toolName,
          displayName: p.displayName,
          input: p.input,
          agentId: p.agentId,
        })
        break
      case 'permission_resolved':
        ss.setPermission(sessionId, null)
        break
      case 'ask_user_request':
        ss.setQuestion(sessionId, { requestId: p.requestId, questions: p.questions })
        break
      case 'ask_user_resolved':
        ss.setQuestion(sessionId, null)
        break
      case 'plan_approval_request':
        ss.setPlan(sessionId, { requestId: p.requestId, plan: p.plan })
        break
      case 'plan_approval_resolved':
        ss.setPlan(sessionId, null)
        break
      case 'agent_spawned':
        ts.upsertAgent(sessionId, { ...p })
        break
      case 'agent_status':
        ts.setAgentStatus(sessionId, p.agentId, p.status)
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
      case 'board_post':
        sw.setMode(sessionId, 'swarm')
        sw.applyBoardPost(sessionId, p)
        break
      case 'swarm_member':
        sw.setMode(sessionId, 'swarm')
        if (p.name === 'coordinator') sw.setCoordinator(sessionId, p)
        else sw.upsertMember(sessionId, p)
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
  }
}
