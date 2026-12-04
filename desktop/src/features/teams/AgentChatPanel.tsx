/**
 * 子 Agent 对话视图 —— 点击画布节点后展示该 agent 的完整对话
 *
 * 与主对话保持一致：复用 ToolCallRow（工具行 + diff）与 MarkdownContent（Markdown 渲染）。
 * 把 agent_message 序列（含独立 tool_result）折叠成 ChatItem 序列（tool_result 合并进 tool_call）。
 */

import { useMemo, useState } from 'react'
import { useTeamAgent, useTeamAgentMessages, type AgentChatItem } from '../../stores/teamStore'
import type { ChatItem } from '../../stores/sessionStore'
import { ToolCallRow } from '../chat/ToolCallRow'
import { MarkdownContent } from '../chat/MarkdownContent'
import { IconSend } from '../../components/icons'

let seq = 0
const nextId = () => `agent-item-${++seq}`

/** 把扁平的 agent 消息折叠成 ChatItem（tool_result 合并进对应 tool_call） */
function toChatItems(items: AgentChatItem[]): ChatItem[] {
  const out: ChatItem[] = []
  for (const m of items) {
    if (m.kind === 'tool_result') {
      const call = out.find(it => it.kind === 'tool_call' && it.toolUseId === m.toolUseId)
      if (call) call.result = { content: m.text ?? '', isError: !!m.isError }
      // 没有对应 tool_call 的结果，作为独立 system 行展示
      else out.push({ id: nextId(), kind: 'system', text: m.text })
      continue
    }
    out.push({
      id: nextId(),
      kind: m.kind,
      text: m.text,
      toolName: m.toolName,
      toolUseId: m.toolUseId,
      input: m.input,
    })
  }
  // 展开 input 供 diff 用：tool_call 的 input 已带完整字段
  return out
}

export function AgentChatPanel({
  agentId,
  onSend,
  onClose,
  onStop,
}: {
  agentId: string
  onSend?: (text: string) => void
  onClose?: () => void
  onStop?: (agentId: string) => void
}) {
  const items = useTeamAgentMessages(agentId)
  const agent = useTeamAgent(agentId)
  const chatItems = useMemo(() => toChatItems(items), [items])
  const [draft, setDraft] = useState('')
  const running = agent?.status === 'running'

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
        {onStop && agent?.status === 'running' && (
          <button
            className="agent-chat-stop"
            title="停止此成员（标记完成，释放下游任务）"
            onClick={() => onStop(agentId)}
          >
            ■ 停止
          </button>
        )}
        {onClose && (
          <button className="agent-chat-close" onClick={onClose} title="关闭">
            ✕
          </button>
        )}
      </div>
      <div className="agent-chat-messages">
        {chatItems.length === 0 && <div className="empty">该 agent 尚无对话</div>}
        {chatItems.map(it =>
          it.kind === 'tool_call' ? (
            <ToolCallRow key={it.id} item={it} />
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
      {onSend && (
        <div className="agent-chat-composer">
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
          >
            <IconSend size={18} />
          </button>
        </div>
      )}
    </div>
  )
}
