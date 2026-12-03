/**
 * PlanCard —— 团队组建计划卡片（审阅/批准）
 *
 * 对应 cc-haha 的 TeamPlanRecord 审批流：plan 先进入 review_pending，
 * 用户在卡片里审阅成员/模型分配，批准后 state → approved 并可启动。
 *
 * 展示 plan 的成员、任务、revision；批准/驳回按钮通过 WS（plan_approve / plan_reject）
 * 发给服务端，服务端 resolve 挂起的 SubmitTeamPlan（真实闸门：模型会等到用户决定后才继续）。
 */

import { useState } from 'react'
import { useActivePlans } from '../../stores/planStore'

const STATE_LABEL: Record<string, string> = {
  draft: '草稿',
  review_pending: '待审阅',
  approved: '已批准',
  launching: '启动中',
  running: '运行中',
  launch_failed: '启动失败',
  cancelled: '已取消',
  interrupted: '已中断',
}

export function PlanCard({
  onApprove,
  onReject,
}: {
  onApprove?: (planId: string) => void
  onReject?: (planId: string, feedback?: string) => void
} = {}) {
  const plans = useActivePlans()
  const list = Object.values(plans)
  // 每个计划的驳回理由草稿
  const [feedback, setFeedback] = useState<Record<string, string>>({})

  if (list.length === 0) return null

  return (
    <div className="plan-cards">
      {list.map(p => (
        <div key={p.planId} className={`plan-card plan-${p.state}`}>
          <div className="plan-head">
            <span className="plan-name">{p.teamName}</span>
            <span className={`plan-badge badge-${p.state}`}>{STATE_LABEL[p.state] ?? p.state}</span>
            <span className="plan-rev">rev {p.revision}</span>
          </div>
          {p.members.length > 0 && (
            <div className="plan-members">
              {p.members.map(m => (
                <span key={m.id} className="plan-member">
                  {m.name}
                  <small>·{m.agentType}</small>
                </span>
              ))}
            </div>
          )}
          {p.tasks && p.tasks.length > 0 && (
            <div className="plan-tasks">
              {p.tasks.map(t => (
                <div key={t.id} className="plan-task">
                  <span className="plan-task-id">#{t.id}</span>
                  <span className="plan-task-subject">{t.subject}</span>
                  {t.assignee && <span className="plan-task-assignee">→ {t.assignee}</span>}
                </div>
              ))}
            </div>
          )}
          {p.state === 'review_pending' && (
            <>
              <input
                className="plan-feedback-input"
                placeholder="驳回理由（可选，会告知模型）"
                value={feedback[p.planId] ?? ''}
                onChange={e => setFeedback(f => ({ ...f, [p.planId]: e.target.value }))}
              />
              <div className="plan-actions">
                <button className="approve" onClick={() => onApprove?.(p.planId)}>
                  批准
                </button>
                <button
                  className="deny"
                  onClick={() => {
                    onReject?.(p.planId, feedback[p.planId]?.trim() || undefined)
                    setFeedback(f => ({ ...f, [p.planId]: '' }))
                  }}
                >
                  驳回
                </button>
              </div>
            </>
          )}
        </div>
      ))}
    </div>
  )
}
