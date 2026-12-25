/**
 * SubagentDrawer —— 对话区右侧非阻塞实时子代理监控抽屉
 *
 * 点击对话区子代理卡片、TodoBar 胶囊或活动面板中的子代理时滑出，
 * 不阻塞主对话滚屏与输入，实时查看思考/流式正文/工具调用/Diff，支持停止、Fork 与追加指令。
 */

import { useEffect } from 'react'
import { useTeamAgents } from '../../stores/teamStore'
import { AgentChatPanel } from '../teams/AgentChatPanel'

export function SubagentDrawer({
  agentId,
  onClose,
  onSend,
  onStop,
  onSelectAgent,
}: {
  agentId: string | null
  onClose: () => void
  onSend: (agentId: string, text: string) => void
  onStop: (agentId: string) => void
  onSelectAgent?: (agentId: string) => void
}) {
  const agents = useTeamAgents()
  const peers = Object.values(agents).filter(a => a.agentId !== 'main')

  useEffect(() => {
    if (!agentId) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [agentId, onClose])

  if (!agentId) return null

  return (
    <aside className="subagent-drawer-float" aria-label="子代理实时详情">
      <div className="subagent-drawer-card">
        {peers.length > 1 && onSelectAgent && (
          <div className="subagent-drawer-switcher" role="tablist" aria-label="切换并行子代理">
            {peers.map(a => {
              const active = a.agentId === agentId
              const isRun = a.status === 'running' || a.status === 'pending'
              return (
                <button
                  key={a.agentId}
                  type="button"
                  role="tab"
                  aria-selected={active}
                  className={`subagent-switcher-pill ${active ? 'active' : ''}`}
                  onClick={() => onSelectAgent(a.agentId)}
                  title={`${a.name} (${a.agentType})`}
                >
                  <span
                    className={`subagent-switcher-dot ${isRun ? 'is-live' : ''}`}
                    style={{ background: a.status === 'failed' || a.status === 'killed' ? 'var(--red)' : a.status === 'completed' ? 'var(--green)' : a.color ?? 'var(--accent)' }}
                  />
                  <span className="subagent-switcher-name">{a.name}</span>
                </button>
              )
            })}
          </div>
        )}
        <AgentChatPanel
          agentId={agentId}
          onClose={onClose}
          onStop={onStop}
          onSend={text => onSend(agentId, text)}
        />
      </div>
    </aside>
  )
}
