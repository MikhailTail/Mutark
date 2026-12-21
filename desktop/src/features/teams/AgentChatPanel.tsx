/**
 * 子 Agent 对话视图 —— 点击画布节点后展示该 agent 的完整对话
 *
 * 与主对话保持一致：复用 ToolCallRow（工具行 + diff）与 MarkdownContent（Markdown 渲染）。
 * 把 agent_message 序列（含独立 tool_result）折叠成 ChatItem 序列（tool_result 合并进 tool_call）。
 */

import { useMemo, useState } from 'react'
import { agentChatItems, useTeamAgent, useTeamAgentMessages, type AgentRun } from '../../stores/teamStore'
import { ToolCallRow } from '../chat/ToolCallRow'
import { MarkdownContent } from '../chat/MarkdownContent'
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
  /** 从聊天卡片打开时，仅展示本次派发的消息，不提供成员控制。 */
  run?: AgentRun
  onSend?: (text: string) => void
  onClose?: () => void
  onStop?: (agentId: string) => void
}) {
  const history = useTeamAgentMessages(agentId)
  const current = useTeamAgent(agentId)
  const items = run?.messages ?? history
  const agent = run?.agent ?? current
  const chatItems = useMemo(() => agentChatItems(items), [items])
  const [draft, setDraft] = useState('')
  const running = agent?.status === 'running'
  const activeSessionId = useSessionStore(s => s.activeId)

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
        <span className="agent-dot" style={{ background: agent?.color ?? '#888' }} />
        <span className="agent-chat-name">{agent?.name ?? agentId}</span>
        <span className="agent-chat-status">{agent?.status ?? 'unknown'}</span>
        {agent?.worktree && <span className="agent-chat-wt" title={agent.worktree}>worktree</span>}
        {!run && onStop && agent?.status === 'running' && (
          <button
            className="agent-chat-stop"
            title="停止此成员（标记完成，释放下游任务）"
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
            title="从此子 Agent 对话派生独立新会话（Fork）"
            aria-label="Fork 子 Agent 对话"
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              gap: 4,
              padding: '2px 8px',
              border: '1px solid var(--border)',
              borderRadius: 'var(--r-sm)',
              background: 'transparent',
              color: 'var(--dim)',
              fontSize: 'var(--fs-xs)',
              cursor: 'pointer',
            }}
          >
            <IconFork size={12} />
            <span>Fork</span>
          </button>
        )}
        {onClose && (
          <button type="button" className="agent-chat-close" onClick={onClose} aria-label="关闭" title="关闭">
            ✕
          </button>
        )}
      </div>
      <div className="agent-chat-messages">
        {chatItems.length === 0 && <div className="empty">该 agent 尚无对话</div>}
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
              placeholder={running ? '该 agent 运行中…' : `给 ${agent?.name ?? agentId} 发消息…（Enter 发送，Shift+Enter 换行）`}
              disabled={running}
              rows={2}
            />
            <button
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
