/**
 * PlanApprovalDialog —— 计划审批弹窗（计划模式）
 *
 * 模型在 plan 模式下提交计划，这里展示计划全文，用户可批准（开始执行）
 * 或拒绝并填写反馈（模型据此修订）。
 */

import { useState } from 'react'
import { MarkdownContent } from './MarkdownContent'

export function PlanApprovalDialog({
  plan,
  onApprove,
  onReject,
}: {
  plan: string
  onApprove: () => void
  onReject: (feedback: string) => void
}) {
  const [feedback, setFeedback] = useState('')
  const [showFeedback, setShowFeedback] = useState(false)

  return (
    <div className="ask-overlay">
      <div className="ask-card plan-card-approval">
        <div className="ask-head">
          <span>📋 Mutark 计划 — 待你审批</span>
        </div>
        <div className="ask-body plan-approval-body">
          <MarkdownContent content={plan} />
          {showFeedback && (
            <textarea
              className="plan-feedback"
              placeholder="告诉 Mutark 需要修改哪里…"
              value={feedback}
              onChange={e => setFeedback(e.target.value)}
              rows={3}
            />
          )}
        </div>
        <div className="ask-foot">
          {!showFeedback ? (
            <>
              <button className="ask-btn" onClick={() => setShowFeedback(true)}>
                拒绝并反馈
              </button>
              <button className="ask-btn primary" onClick={onApprove}>
                批准并执行
              </button>
            </>
          ) : (
            <>
              <button className="ask-btn" onClick={() => setShowFeedback(false)}>
                返回
              </button>
              <button className="ask-btn primary" onClick={() => onReject(feedback)}>
                提交反馈
              </button>
            </>
          )}
        </div>
      </div>
    </div>
  )
}
