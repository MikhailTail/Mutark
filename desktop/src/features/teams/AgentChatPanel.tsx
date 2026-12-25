/**
 * 子 Agent 实时对话视图 —— 供侧滑抽屉 SubagentDrawer 与历史弹窗复用
 *
 * 与主对话保持一致：复用 ToolCallRow（工具行 + 实时 preview + diff）与 MarkdownContent。
 * 订阅 teamStore 的 liveByAgent，实时呈现思考字数、流式正文与在途工具耗时/命令输出。
 */

import { useEffect, useMemo, useRef, useState } from 'react'
import {
  agentChatItems,
  useTeamAgent,
  useTeamAgentLive,
  useTeamAgentMessages,
  type AgentRun,
} from '../../stores/teamStore'
import { ToolCallRow } from '../chat/ToolCallRow'
import { MarkdownContent } from '../chat/MarkdownContent'
import { formatAgentPhase, normalizeAgentStatus } from '../chat/subagentPresentation'
import { IconArrowUp, IconFork } from '../../components/icons'
import { useSessionStore } from '../../stores/sessionStore'

export function AgentChatPanel({
  agentId,
  run,
  onSend,
  onClose,
  onStop,
}: {
  agentId: string
  /** 仅查看某次静态历史派发时传入；从实时侧边抽屉打开时省略以订阅实时流与控制按钮。 */
  run?: AgentRun
  onSend?: (text: string) => void
  onClose?: () => void
  onStop?: (agentId: string) => void
}) {
  const history = useTeamAgentMessages(agentId)
  const current = useTeamAgent(agentId)
  const live = useTeamAgentLive(agentId)
  const items = run?.messages ?? history
  const agent = run?.agent ?? current
  const activeLive = !run || agent?.status === 'running' ? live : undefined
  const chatItems = useMemo(() => agentChatItems(items, activeLive), [items, activeLive])
  const [draft, setDraft] = useState('')
  const running = agent?.status === 'running' || agent?.status === 'pending'
  const displayState = normalizeAgentStatus(agent?.status)
  const phaseLabel = formatAgentPhase(displayState, activeLive)
  const activeSessionId = useSessionStore(s => s.activeId)

  // 粘底自动滚动：仅当用户本来就停在底部附近时自动跟随流式输出，不打断向上翻阅
  const scrollRef = useRef<HTMLDivElement | null>(null)
  const stickBottomRef = useRef(true)
  const onScroll = () => {
    const el = scrollRef.current
    if (!el) return
    stickBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 64
  }
  useEffect(() => {
    stickBottomRef.current = true
  }, [agentId])
  useEffect(() => {
    const el = scrollRef.current
    if (!el || !stickBottomRef.current) return
    el.scrollTop = el.scrollHeight
  }, [chatItems.length, activeLive?.streamingText, activeLive?.streamingThinking, activeLive?.updatedAt])

  const handleForkAgent = () => {
    if (!activeSessionId) return
    window.dispatchEvent(
      new CustomEvent('mutark:fork-session', {
        detail: { sessionId: activeSessionId, agentId },
      }),
    )
    onClose?.()
  }

  const submit = () => {
    const t = draft.trim()
    if (!t || running || !onSend) return
    onSend(t)
    setDraft('')
  }

  return (
    <div className="agent-chat">
      <div className="agent-chat-head">
        <span
          className={`agent-dot ${running ? 'is-live' : ''}`}
          style={{ background: agent?.color ?? 'var(--accent)' }}
        />
        <span className="agent-chat-name" title={agent?.name ?? agentId}>
          {agent?.name ?? agentId}
        </span>
        {agent?.agentType && <span className="agent-chat-type">{agent.agentType}</span>}
        <span className="agent-chat-status" data-state={displayState}>
          {phaseLabel}
        </span>
        {agent?.worktree && (
          <span className="agent-chat-wt" title={agent.worktree}>
            worktree
          </span>
        )}
        <div className="agent-chat-head-actions">
          {!run && onStop && running && (
            <button
              type="button"
              className="agent-chat-stop"
              title="停止此子代理（释放下游任务）"
              onClick={() => onStop(agentId)}
            >
              ■ 停止
            </button>
          )}
          {activeSessionId && (
            <button
              type="button"
              className="agent-chat-fork"
              onClick={handleForkAgent}
              title="从此子代理对话派生独立新会话（Fork）"
              aria-label="Fork 子代理对话"
            >
              <IconFork size={12} />
              <span>Fork</span>
            </button>
          )}
          {onClose && (
            <button type="button" className="agent-chat-close" onClick={onClose} aria-label="关闭" title="关闭 (Esc)">
              ✕
            </button>
          )}
        </div>
      </div>

      {agent?.detail && (displayState === 'failed' || displayState === 'killed') && (
        <div className="agent-chat-banner" data-state={displayState}>
          {agent.detail}
        </div>
      )}

      <div className="agent-chat-messages" ref={scrollRef} onScroll={onScroll} tabIndex={0}>
        {chatItems.length === 0 && !activeLive?.streamingText && !activeLive?.streamingThinking && (
          <div className="agent-chat-empty">
            {running ? (
              <span className="agent-chat-live-wait">
                <span className="subagent-pulse-dot" />
                {phaseLabel === '构建上下文' ? '正在构建上下文与工作区…' : '子代理正在运行，等待首条事件…'}
              </span>
            ) : (
              '该子代理尚无对话记录'
            )}
          </div>
        )}

        {chatItems.map(it =>
          it.kind === 'tool_call' ? (
            <ToolCallRow key={it.id} item={it} live={running} />
          ) : it.kind === 'assistant_text' ? (
            <div key={it.id} className="msg msg-assistant_text">
              <MarkdownContent content={it.text ?? ''} />
            </div>
          ) : (
            <div key={it.id} className={`msg msg-${it.kind}`}>
              <div className="text">{it.text}</div>
            </div>
          ),
        )}

        {running && activeLive && activeLive.streamingThinking > 0 && !activeLive.streamingText && (
          <div className="msg msg-thinking-streaming">💭 思考中…（{activeLive.streamingThinking} 字）</div>
        )}

        {running && activeLive?.streamingText && (
          <div className="msg msg-assistant_text streaming">
            <MarkdownContent content={activeLive.streamingText} streaming />
            <span className="stream-caret" />
          </div>
        )}
      </div>

      {!run && onSend && (
        <div className="agent-chat-composer">
          <div className="agent-chat-composer-box">
            <textarea
              value={draft}
              onChange={e => setDraft(e.target.value)}
              onKeyDown={e => {
                if (e.key === 'Enter' && !e.shiftKey) {
                  e.preventDefault()
                  submit()
                }
              }}
              placeholder={
                running
                  ? `${agent?.name ?? '子代理'} 运行中…`
                  : `给 ${agent?.name ?? agentId} 发送后续指令…（Enter 发送，Shift+Enter 换行）`
              }
              disabled={running}
              rows={2}
            />
            <button
              type="button"
              className="composer-send send"
              onClick={submit}
              disabled={running || !draft.trim()}
              title="发送"
              aria-label="发送"
            >
              <IconArrowUp size={16} />
            </button>
          </div>
        </div>
      )}
    </div>
  )
}
