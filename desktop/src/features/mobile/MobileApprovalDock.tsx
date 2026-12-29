/**
 * 手机端底部拇指区审批槽（MobileApprovalDock） —— 移植自 cc-haha MobileApprovalDock.tsx
 *
 * 当会话存在待处理的工具权限审批、AI 提问（AskUserQuestion）或计划审批（ExitPlanMode）时，
 * 原地顶替底部输入框：
 *   - 工具审批：拇指区一键 允许 / 拒绝、本会话同类允许、查看详情 BottomSheet、内联「填写原因拒绝」；
 *   - AI 提问：预览首题，点击打开高屏 BottomSheet 完整作答；
 *   - 计划审批：预览计划，点击打开高屏 BottomSheet 阅读完整 Markdown 并批准/提出修改意见；
 *   - 多条挂起时显示序号 `1 / N`，逐条处理。
 */

import { useEffect, useState, type FormEvent } from 'react'
import type { AskPrompt, PermissionPrompt, PlanPrompt } from '../../stores/sessionStore'
import { AskUserCard, type AskImageAttachment } from '../chat/AskUserCard'
import { MarkdownContent } from '../chat/MarkdownContent'
import { IconArrowUp, IconPlay, IconShield } from '../../components/icons'

export interface MobileApprovalDockProps {
  permissions: PermissionPrompt[]
  questions: AskPrompt[]
  plan: PlanPrompt | null
  onPermissionDecision: (
    requestId: string,
    allowed: boolean,
    opts?: {
      allowSession?: boolean
      rememberScope?: 'session' | 'persistent'
      rememberRule?: string
      denyMessage?: string
    },
  ) => void
  onAskSubmit: (
    requestId: string,
    answers: Array<{ question: string; answer: string }>,
    attachments?: AskImageAttachment[],
  ) => void
  onAskCancel: (requestId: string) => void
  onPlanApprove: (requestId: string) => void
  onPlanReject: (requestId: string, feedback: string) => void
}

function summarizeToolInput(toolName: string, input: Record<string, unknown>): string {
  if (typeof input.command === 'string' && input.command.trim()) return input.command.trim()
  if (typeof input.file_path === 'string' && input.file_path.trim()) return input.file_path.trim()
  if (typeof input.path === 'string' && input.path.trim()) return input.path.trim()
  if (typeof input.url === 'string' && input.url.trim()) return input.url.trim()
  const raw = JSON.stringify(input)
  return raw === '{}' ? toolName : raw.slice(0, 140)
}

export function MobileApprovalDock({
  permissions,
  questions,
  plan,
  onPermissionDecision,
  onAskSubmit,
  onAskCancel,
  onPlanApprove,
  onPlanReject,
}: MobileApprovalDockProps) {
  const totalCount = permissions.length + questions.length + (plan ? 1 : 0)
  const currentPerm = permissions[0] ?? null
  const currentAsk = !currentPerm ? questions[0] ?? null : null
  const currentPlan = !currentPerm && !currentAsk ? plan : null
  const currentKey = currentPerm?.requestId ?? currentAsk?.requestId ?? currentPlan?.requestId ?? null

  const [detailOpen, setDetailOpen] = useState(false)
  const [reasonOpen, setReasonOpen] = useState(false)
  const [reason, setReason] = useState('')
  const [planFeedback, setPlanFeedback] = useState('')

  useEffect(() => {
    setDetailOpen(false)
    setReasonOpen(false)
    setReason('')
    setPlanFeedback('')
  }, [currentKey])

  if (!currentKey) return null

  const posLabel = totalCount > 1 ? `1 / ${totalCount}` : null

  const submitDenyReason = (e: FormEvent) => {
    e.preventDefault()
    if (!currentPerm || !reason.trim()) return
    onPermissionDecision(currentPerm.requestId, false, { denyMessage: reason.trim() })
  }

  return (
    <>
      <section className="m-approval-dock" role="region" aria-label="等待你的决定">
        <div className="m-approval-head">
          <span className="m-approval-icon">
            {currentPlan ? <IconPlay size={15} /> : <IconShield size={15} />}
          </span>
          <div className="m-approval-meta">
            <div className="m-approval-title-row">
              <strong>
                {currentPerm
                  ? currentPerm.displayName || currentPerm.toolName
                  : currentAsk
                    ? 'AI 需要你的确认'
                    : '执行计划待审批'}
              </strong>
              {currentPerm?.agentId && <span className="m-tag info">子代理 {currentPerm.agentId}</span>}
              {posLabel && <span className="m-approval-pos">{posLabel}</span>}
            </div>
            <p className="m-approval-summary">
              {currentPerm
                ? summarizeToolInput(currentPerm.toolName, currentPerm.input)
                : currentAsk
                  ? currentAsk.questions[0]?.question || '请展开查看问题并作答'
                  : (currentPlan?.plan ?? '').replace(/[#*`]/g, '').slice(0, 120)}
            </p>
            {currentPerm && (currentPerm.riskLevel === 'high' || currentPerm.riskReason) && (
              <div className="m-approval-risk-badge">
                ⚠ 高危{currentPerm.riskReason ? `：${currentPerm.riskReason}` : ''}
              </div>
            )}
          </div>
        </div>

        {currentPerm ? (
          <>
            <div className="m-approval-actions-grid">
              <button
                type="button"
                className="m-btn secondary lg"
                onClick={() => onPermissionDecision(currentPerm.requestId, false)}
              >
                拒绝
              </button>
              <button
                type="button"
                className="m-btn primary lg"
                onClick={() => onPermissionDecision(currentPerm.requestId, true)}
              >
                允许
              </button>
            </div>
            <div className="m-approval-sub-actions">
              <button type="button" className="m-text-btn" onClick={() => setDetailOpen(true)}>
                查看完整参数
              </button>
              {!(currentPerm.riskLevel === 'high' || currentPerm.riskReason) &&
                (currentPerm.suggestedRule || currentPerm.toolName !== 'Bash') && (
                  <button
                    type="button"
                    className="m-text-btn"
                    onClick={() =>
                      onPermissionDecision(currentPerm.requestId, true, {
                        rememberScope: 'session',
                        rememberRule: currentPerm.suggestedRule ?? currentPerm.toolName,
                      })
                    }
                  >
                    {currentPerm.suggestedRule ? `本会话允许 ${currentPerm.suggestedRule}` : '本会话同类不再询问'}
                  </button>
                )}
            </div>
            {reasonOpen ? (
              <form className="m-approval-reason-form" onSubmit={submitDenyReason}>
                <input
                  value={reason}
                  autoFocus
                  placeholder="说明拒绝原因，告诉 AI 下一步怎么做…"
                  onChange={e => setReason(e.target.value)}
                />
                <button type="submit" className="m-icon-btn danger" disabled={!reason.trim()} aria-label="附带原因拒绝">
                  <IconArrowUp size={16} />
                </button>
              </form>
            ) : (
              <button type="button" className="m-reason-trigger" onClick={() => setReasonOpen(true)}>
                拒绝并说明原因
              </button>
            )}
          </>
        ) : (
          <button type="button" className="m-btn primary lg" onClick={() => setDetailOpen(true)}>
            {currentAsk ? '展开回答问题' : '审阅并批准计划'}
          </button>
        )}
      </section>

      {/* 高屏 BottomSheet：工具详情 / AI 提问 / 计划审阅 */}
      {detailOpen && (
        <div className="m-sheet-backdrop" onClick={() => setDetailOpen(false)}>
          <div className="m-sheet tall" onClick={e => e.stopPropagation()}>
            <div className="m-sheet-handle" />
            <div className="m-sheet-head">
              <h3>
                {currentPerm
                  ? currentPerm.displayName || currentPerm.toolName
                  : currentAsk
                    ? '回答 AI 提问'
                    : '审阅执行计划'}
              </h3>
              <button type="button" className="m-sheet-close" onClick={() => setDetailOpen(false)}>
                关闭
              </button>
            </div>
            <div className="m-sheet-body">
              {currentPerm && (
                <div className="m-perm-detail">
                  <div className="m-perm-kv">
                    <span>工具</span>
                    <code>{currentPerm.toolName}</code>
                  </div>
                  <pre className="m-code-block">{JSON.stringify(currentPerm.input, null, 2)}</pre>
                  <div className="m-approval-actions-grid">
                    <button
                      type="button"
                      className="m-btn secondary lg"
                      onClick={() => {
                        setDetailOpen(false)
                        onPermissionDecision(currentPerm.requestId, false)
                      }}
                    >
                      拒绝
                    </button>
                    <button
                      type="button"
                      className="m-btn primary lg"
                      onClick={() => {
                        setDetailOpen(false)
                        onPermissionDecision(currentPerm.requestId, true)
                      }}
                    >
                      允许执行
                    </button>
                  </div>
                </div>
              )}

              {currentAsk && (
                <AskUserCard
                  prompt={currentAsk}
                  onSubmit={(answers, attachments) => {
                    setDetailOpen(false)
                    onAskSubmit(currentAsk.requestId, answers, attachments)
                  }}
                  onCancel={() => {
                    setDetailOpen(false)
                    onAskCancel(currentAsk.requestId)
                  }}
                />
              )}

              {currentPlan && (
                <div className="m-plan-detail">
                  <div className="m-plan-md">
                    <MarkdownContent content={currentPlan.plan} />
                  </div>
                  <div className="m-plan-actions">
                    <input
                      value={planFeedback}
                      placeholder="如需修改，在此填写反馈后点击「退回修改」…"
                      onChange={e => setPlanFeedback(e.target.value)}
                    />
                    <div className="m-approval-actions-grid">
                      <button
                        type="button"
                        className="m-btn secondary lg"
                        onClick={() => {
                          setDetailOpen(false)
                          onPlanReject(currentPlan.requestId, planFeedback.trim() || '请调整方案')
                        }}
                      >
                        退回修改
                      </button>
                      <button
                        type="button"
                        className="m-btn primary lg"
                        onClick={() => {
                          setDetailOpen(false)
                          onPlanApprove(currentPlan.requestId)
                        }}
                      >
                        批准并执行
                      </button>
                    </div>
                  </div>
                </div>
              )}
            </div>
          </div>
        </div>
      )}
    </>
  )
}
