/**
 * 活动弹窗 —— 点击顶栏"活动"按钮弹出，集中管理当前会话的并行子代理、待办清单、团队计划审阅与团队任务板。
 */

import { useEffect, useMemo, useState } from 'react'
import { TaskBoard } from './TaskBoard'
import { useActiveBucket } from '../../stores/sessionStore'
import { useActiveTeamBucket, useTeamTasks } from '../../stores/teamStore'
import { useActivePlans, type PlanView } from '../../stores/planStore'
import { formatAgentPhase, normalizeAgentStatus, summarizeAgentLive } from '../chat/subagentPresentation'

const STATUS_META: Record<string, { label: string; tone: string; mark: string }> = {
  completed: { label: '已完成', tone: 'done', mark: '✓' },
  in_progress: { label: '进行中', tone: 'doing', mark: '•' },
  pending: { label: '待处理', tone: 'todo', mark: '○' },
}

function PendingPlanCard({
  plan,
  onApprove,
  onReject,
}: {
  plan: PlanView
  onApprove?: (planId: string) => void
  onReject?: (planId: string, feedback?: string) => void
}) {
  const [feedback, setFeedback] = useState('')
  const [showReject, setShowReject] = useState(false)
  return (
    <div className="activity-plan-card">
      <div className="activity-plan-head">
        <strong>计划「{plan.teamName}」</strong>
        <span className="activity-plan-rev">rev {plan.revision}</span>
      </div>
      {plan.members.length > 0 && (
        <div className="activity-plan-members">
          {plan.members.map(m => (
            <span key={m.id} className="activity-plan-chip" title={m.agentType}>
              @{m.name} · {m.agentType}
            </span>
          ))}
        </div>
      )}
      {plan.tasks.length > 0 && (
        <ul className="activity-plan-tasks">
          {plan.tasks.map(t => (
            <li key={t.id}>
              <span>{t.subject}</span>
              {t.assignee && <span className="activity-plan-assignee">@{t.assignee}</span>}
            </li>
          ))}
        </ul>
      )}
      {showReject && (
        <input
          type="text"
          className="activity-plan-input"
          value={feedback}
          onChange={e => setFeedback(e.target.value)}
          placeholder="填写修改建议（可选）…"
          onKeyDown={e => {
            if (e.key === 'Enter') {
              onReject?.(plan.planId, feedback.trim() || undefined)
              setShowReject(false)
              setFeedback('')
            }
          }}
        />
      )}
      <div className="activity-plan-actions">
        {onApprove && (
          <button type="button" className="activity-plan-approve" onClick={() => onApprove(plan.planId)}>
            批准并执行
          </button>
        )}
        {onReject && (
          <button
            type="button"
            className="activity-plan-reject"
            onClick={() => {
              if (!showReject) {
                setShowReject(true)
              } else {
                onReject(plan.planId, feedback.trim() || undefined)
                setShowReject(false)
                setFeedback('')
              }
            }}
          >
            {showReject ? '确认拒绝' : '拒绝'}
          </button>
        )}
      </div>
    </div>
  )
}

function PendingPlansSection({
  onApprovePlan,
  onRejectPlan,
}: {
  onApprovePlan?: (planId: string) => void
  onRejectPlan?: (planId: string, feedback?: string) => void
}) {
  const plans = useActivePlans()
  const pending = useMemo(() => Object.values(plans).filter(p => p.state === 'review_pending'), [plans])
  if (pending.length === 0) return null
  return (
    <div className="activity-section activity-plan-section">
      <div className="todo-head">
        <span className="todo-title">待审阅团队计划</span>
        <span className="todo-count">{pending.length}</span>
      </div>
      <div className="activity-plan-list">
        {pending.map(p => (
          <PendingPlanCard key={p.planId} plan={p} onApprove={onApprovePlan} onReject={onRejectPlan} />
        ))}
      </div>
    </div>
  )
}

function SubagentSection({
  selectedAgentId,
  onInspectAgent,
  onStopAgent,
}: {
  selectedAgentId?: string | null
  onInspectAgent?: (agentId: string) => void
  onStopAgent?: (agentId: string) => void
}) {
  const team = useActiveTeamBucket()
  const subagents = useMemo(
    () => Object.values(team.agents).filter(a => a.agentId !== 'main'),
    [team.agents],
  )
  if (subagents.length === 0) return null

  const running = subagents.filter(a => a.status === 'running' || a.status === 'pending').length
  const done = subagents.filter(a => a.status === 'completed' || a.status === 'idle').length
  const pct = Math.round(((subagents.length - running) / subagents.length) * 100)

  return (
    <div className="activity-section activity-subagent-section">
      <div className="todo-head">
        <span className="todo-title">并行子代理</span>
        <span className="todo-count">{subagents.length}</span>
        <div className="todo-progress-wrap">
          <div className="todo-progress-bar">
            <div
              className={`todo-progress-fill ${running > 0 ? 'is-accent' : ''}`}
              style={{ width: `${pct}%` }}
            />
          </div>
          <span className="todo-progress-text">
            {running > 0 ? `${running} 运行` : `${done}/${subagents.length}`}
          </span>
        </div>
      </div>

      <div className="activity-subagent-list">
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
              className={`activity-subagent-item ${selected ? 'is-selected' : ''}`}
              data-state={st}
            >
              <div className="activity-subagent-top">
                <button
                  type="button"
                  className="activity-subagent-title-btn"
                  onClick={() => onInspectAgent?.(a.agentId)}
                  title={`查看 ${a.name} 实时详情`}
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
                  <span className="activity-subagent-name">{a.name}</span>
                  <span className="activity-subagent-type">{a.agentType}</span>
                </button>
                <span className="activity-subagent-phase" data-state={st}>
                  {phase}
                </span>
              </div>
              <div
                className="activity-subagent-ticker"
                title={summary.text}
                onClick={() => onInspectAgent?.(a.agentId)}
              >
                {summary.text}
              </div>
              <div className="activity-subagent-foot">
                {a.worktree && <span className="activity-subagent-wt" title={a.worktree}>worktree</span>}
                <span className="activity-subagent-spacer" />
                {st === 'running' && onStopAgent && (
                  <button
                    type="button"
                    className="todo-subagent-stop"
                    onClick={() => onStopAgent(a.agentId)}
                  >
                    停止
                  </button>
                )}
                {onInspectAgent && (
                  <button
                    type="button"
                    className="todo-subagent-open"
                    onClick={() => onInspectAgent(a.agentId)}
                  >
                    {selected ? '查看中' : '实时详情 ›'}
                  </button>
                )}
              </div>
            </div>
          )
        })}
      </div>
    </div>
  )
}

function TodoSection({ hasOtherActivity }: { hasOtherActivity: boolean }) {
  const todos = useActiveBucket().todos ?? []
  const done = todos.filter(t => t.status === 'completed').length
  const pct = todos.length ? Math.round((done / todos.length) * 100) : 0

  if (todos.length === 0 && hasOtherActivity) return null

  return (
    <div className="todo-section">
      <div className="todo-head">
        <span className="todo-title">待办</span>
        <span className="todo-count">{todos.length}</span>
        {todos.length > 0 && (
          <div className="todo-progress-wrap">
            <div className="todo-progress-bar">
              <div className="todo-progress-fill" style={{ width: `${pct}%` }} />
            </div>
            <span className="todo-progress-text">
              {done}/{todos.length}
            </span>
          </div>
        )}
      </div>
      {todos.length === 0 ? (
        <div className="empty">暂无待办或并行子代理</div>
      ) : (
        <div className="todo-list">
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
  )
}

export function ActivityDialog({
  open,
  onClose,
  selectedAgentId,
  onInspectAgent,
  onStopAgent,
  onApprovePlan,
  onRejectPlan,
}: {
  open: boolean
  onClose: () => void
  selectedAgentId?: string | null
  onInspectAgent?: (agentId: string) => void
  onStopAgent?: (agentId: string) => void
  onApprovePlan?: (planId: string) => void
  onRejectPlan?: (planId: string, feedback?: string) => void
}) {
  const team = useActiveTeamBucket()
  const plans = useActivePlans()
  const tasks = useTeamTasks()

  // 持久停靠面板：不遮挡/不拦截外部点击（点到别处也不会关闭），
  // 仅通过 ✕ 或再次点顶栏「活动」按钮关闭；Esc 关闭。
  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [open, onClose])

  if (!open) return null

  const hasSubagents = Object.keys(team.agents).some(id => id !== 'main')
  const hasPendingPlans = Object.values(plans).some(p => p.state === 'review_pending')
  const hasTasks = Object.keys(tasks).length > 0

  // 浮动弹层（右上角悬浮）；主内容通过 .main.activity-open 收窄，避免被遮挡
  return (
    <div className="activity-float">
      <div className="activity-card">
        <div className="activity-head">
          <span>活动</span>
          <button type="button" className="activity-close" onClick={onClose} aria-label="关闭">
            ✕
          </button>
        </div>
        <div className="activity-body">
          <PendingPlansSection onApprovePlan={onApprovePlan} onRejectPlan={onRejectPlan} />
          <SubagentSection
            selectedAgentId={selectedAgentId}
            onInspectAgent={onInspectAgent}
            onStopAgent={onStopAgent}
          />
          <TodoSection hasOtherActivity={hasSubagents || hasPendingPlans || hasTasks} />
          <TeamTaskSection />
        </div>
      </div>
    </div>
  )
}

/** 团队任务板分组：仅在有团队任务时显示，避免与待办区重复出现"任务 0 / 暂无任务" */
function TeamTaskSection() {
  const tasks = useTeamTasks()
  if (Object.keys(tasks).length === 0) return null
  return (
    <div className="activity-task-section">
      <div className="activity-section-title">团队任务</div>
      <TaskBoard />
    </div>
  )
}
