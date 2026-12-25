/**
 * TodoBar —— 输入框上方的常驻待办 & 并行子代理进度条
 *
 * 折叠态：展示待办进度条（TodoWrite）与并行子代理实时状态胶囊；
 * 点击单个子代理胶囊可直接滑出右侧实时抽屉，点击条头展开完整待办与子代理实时进度清单。
 */

import { useMemo, useState } from 'react'
import { useActiveBucket } from '../../stores/sessionStore'
import { useActiveTeamBucket } from '../../stores/teamStore'
import { formatAgentPhase, normalizeAgentStatus, summarizeAgentLive } from './subagentPresentation'

const STATUS_META: Record<string, { tone: string; mark: string }> = {
  completed: { tone: 'done', mark: '✓' },
  in_progress: { tone: 'doing', mark: '•' },
  pending: { tone: 'todo', mark: '○' },
}

export function TodoBar({
  selectedAgentId,
  onInspectAgent,
  onStopAgent,
}: {
  selectedAgentId?: string | null
  onInspectAgent?: (agentId: string) => void
  onStopAgent?: (agentId: string) => void
}) {
  const todos = useActiveBucket().todos ?? []
  const team = useActiveTeamBucket()
  const [open, setOpen] = useState(false)

  const subagents = useMemo(
    () => Object.values(team.agents).filter(a => a.agentId !== 'main'),
    [team.agents],
  )

  if (todos.length === 0 && subagents.length === 0) return null

  const doneTodos = todos.filter(t => t.status === 'completed').length
  const todoPct = todos.length > 0 ? Math.round((doneTodos / todos.length) * 100) : 0
  const activeTodo = todos.find(t => t.status === 'in_progress')

  const runningAgents = subagents.filter(a => a.status === 'running' || a.status === 'pending')
  const doneAgents = subagents.filter(a => a.status === 'completed' || a.status === 'idle')
  const failedAgents = subagents.filter(a => a.status === 'failed' || a.status === 'killed')
  const agentPct = subagents.length > 0 ? Math.round(((doneAgents.length + failedAgents.length) / subagents.length) * 100) : 0
  const highlightAgents = (runningAgents.length > 0 ? runningAgents : subagents).slice(0, todos.length > 0 ? 2 : 3)

  return (
    <div className={`todo-bar ${open ? 'open' : ''} ${runningAgents.length > 0 ? 'has-live-agents' : ''}`}>
      <div className="todo-bar-head-row">
        <button
          type="button"
          className="todo-bar-head"
          onClick={() => setOpen(v => !v)}
          title={open ? '收起进度条' : '展开待办与子代理进度'}
        >
          {todos.length > 0 && (
            <>
              <span className="todo-bar-label">待办</span>
              <div className="todo-bar-track">
                <div className="todo-bar-fill" style={{ width: `${todoPct}%` }} />
              </div>
              <span className="todo-bar-count">
                {doneTodos}/{todos.length}
              </span>
              {subagents.length === 0 && (
                <span className="todo-bar-current" title={activeTodo?.content}>
                  {activeTodo ? activeTodo.content : doneTodos === todos.length ? '全部完成' : ''}
                </span>
              )}
            </>
          )}

          {todos.length > 0 && subagents.length > 0 && <span className="todo-bar-sep" aria-hidden="true" />}

          {subagents.length > 0 && (
            <>
              <span className={`todo-bar-label ${runningAgents.length > 0 ? 'is-live' : ''}`}>
                {runningAgents.length > 0 && <span className="todo-agent-dot is-live" aria-hidden="true" />}
                子代理
              </span>
              {todos.length === 0 && (
                <div className="todo-bar-track">
                  <div
                    className={`todo-bar-fill ${runningAgents.length > 0 ? 'is-accent' : ''}`}
                    style={{ width: `${agentPct}%` }}
                  />
                </div>
              )}
              <span className="todo-bar-count">
                {runningAgents.length > 0
                  ? `${runningAgents.length} 运行 / ${subagents.length}`
                  : `${doneAgents.length}/${subagents.length}`}
              </span>
            </>
          )}

          {todos.length > 0 && subagents.length > 0 && activeTodo && (
            <span className="todo-bar-current" title={activeTodo.content}>
              {activeTodo.content}
            </span>
          )}
        </button>

        {subagents.length > 0 && (
          <div className="todo-bar-agent-pills">
            {highlightAgents.map(a => {
              const st = normalizeAgentStatus(a.status)
              const live = team.liveByAgent[a.agentId]
              const phase = formatAgentPhase(st, live)
              const isRun = st === 'running' || st === 'preparing'
              const selected = selectedAgentId === a.agentId
              return (
                <button
                  key={a.agentId}
                  type="button"
                  className={`todo-agent-pill ${selected ? 'active' : ''}`}
                  data-state={st}
                  title={`查看子代理 ${a.name}（${phase}）`}
                  onClick={() => onInspectAgent?.(a.agentId)}
                >
                  <span
                    className={`todo-agent-dot ${isRun ? 'is-live' : ''}`}
                    style={{
                      background:
                        st === 'completed'
                          ? 'var(--green)'
                          : st === 'failed' || st === 'killed'
                            ? 'var(--red)'
                            : a.color ?? 'var(--accent)',
                    }}
                  />
                  <span className="todo-agent-pill-name">{a.name}</span>
                  <span className="todo-agent-pill-phase">{phase}</span>
                </button>
              )
            })}
            {subagents.length > highlightAgents.length && (
              <button
                type="button"
                className="todo-agent-more"
                onClick={() => setOpen(v => !v)}
                title="查看全部子代理"
              >
                +{subagents.length - highlightAgents.length}
              </button>
            )}
          </div>
        )}

        <button
          type="button"
          className="todo-bar-caret-btn"
          onClick={() => setOpen(v => !v)}
          aria-label={open ? '收起' : '展开'}
          title={open ? '收起' : '展开'}
        >
          <span className="todo-bar-caret">{open ? '▾' : '▸'}</span>
        </button>
      </div>

      {open && (
        <div className="todo-bar-list">
          {subagents.length > 0 && (
            <div className="todo-bar-section">
              <div className="todo-bar-section-head">
                <span>并行子代理</span>
                <span className="todo-bar-section-meta">
                  {runningAgents.length > 0 ? `${runningAgents.length} 进行中 · ` : ''}
                  {doneAgents.length}/{subagents.length} 完成
                </span>
              </div>
              <div className="todo-subagent-rows">
                {subagents.map(a => {
                  const st = normalizeAgentStatus(a.status)
                  const live = team.liveByAgent[a.agentId]
                  const phase = formatAgentPhase(st, live)
                  const summary = summarizeAgentLive(team.agentMessages[a.agentId] ?? [], live, st, a.detail)
                  const isRun = st === 'running' || st === 'preparing'
                  const selected = selectedAgentId === a.agentId
                  return (
                    <div
                      key={a.agentId}
                      className={`todo-subagent-row ${selected ? 'is-selected' : ''}`}
                      data-state={st}
                    >
                      <button
                        type="button"
                        className="todo-subagent-main"
                        onClick={() => onInspectAgent?.(a.agentId)}
                        title={`${a.name} · ${summary.text}`}
                      >
                        <span
                          className={`todo-agent-dot ${isRun ? 'is-live' : ''}`}
                          style={{
                            background:
                              st === 'completed'
                                ? 'var(--green)'
                                : st === 'failed' || st === 'killed'
                                  ? 'var(--red)'
                                  : a.color ?? 'var(--accent)',
                          }}
                        />
                        <span className="todo-subagent-name">{a.name}</span>
                        <span className="todo-subagent-phase" data-state={st}>{phase}</span>
                        <span className="todo-subagent-ticker">{summary.text}</span>
                      </button>
                      <div className="todo-subagent-actions">
                        {st === 'running' && onStopAgent && (
                          <button
                            type="button"
                            className="todo-subagent-stop"
                            onClick={() => onStopAgent(a.agentId)}
                            title="停止该子代理"
                          >
                            停止
                          </button>
                        )}
                        {onInspectAgent && (
                          <button
                            type="button"
                            className="todo-subagent-open"
                            onClick={() => onInspectAgent(a.agentId)}
                            title="在右侧抽屉打开实时详情"
                          >
                            {selected ? '查看中' : '详情 ›'}
                          </button>
                        )}
                      </div>
                    </div>
                  )
                })}
              </div>
            </div>
          )}

          {todos.length > 0 && (
            <div className="todo-bar-section">
              {subagents.length > 0 && (
                <div className="todo-bar-section-head">
                  <span>待办清单</span>
                  <span className="todo-bar-section-meta">
                    {doneTodos}/{todos.length}
                  </span>
                </div>
              )}
              {todos.map(t => {
                const meta = STATUS_META[t.status] ?? STATUS_META.pending!
                return (
                  <div key={t.id} className={`todo-item todo-${meta.tone}`}>
                    <span className="todo-mark">{meta.mark}</span>
                    <span className="todo-content" title={t.content}>
                      {t.content}
                    </span>
                    {t.priority === 'high' && <span className="todo-prio">高</span>}
                  </div>
                )
              })}
            </div>
          )}
        </div>
      )}
    </div>
  )
}
