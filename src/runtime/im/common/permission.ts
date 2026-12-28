/**
 * IM 双向审批与交互回复解析器
 *
 * 支持三类 Mutark 阻塞交互：
 *   1. 工具权限审批（1 允许 / 2 本会话永久允许 / 3 拒绝，及卡片按钮回调 permit:<id>:yes|always|no）
 *   2. AskUserQuestion 结构化提问（支持选项序号、多选逗号、自定义文本与取消）
 *   3. PlanApproval 实施计划审批（同意 / 拒绝或反馈修改意见）
 */

import type { AskUserRequestPayload } from '../../shared/events.js'

export type ParsedPermissionDecision = {
  requestId: string
  allowed: boolean
  alwaysAllow?: boolean
  denyMessage?: string
}

export function formatPermissionDecisionStatus(decision: ParsedPermissionDecision): string {
  if (!decision.allowed) return '❌ 已拒绝该工具调用'
  if (decision.alwaysAllow) return '✅ 已批准（本会话后续同类工具自动放行）'
  return '✅ 已允许本次工具调用'
}

/** 解析卡片按钮回调载荷：`permit:<requestId>:yes|always|no` */
export function parsePermitCallbackData(data: string): ParsedPermissionDecision | null {
  const m = data.trim().match(/^permit:([^:]+):(yes|always|no)$/i)
  if (!m) return null
  const [, requestId, action] = m
  const lower = action!.toLowerCase()
  if (lower === 'yes') return { requestId: requestId!, allowed: true }
  if (lower === 'always') return { requestId: requestId!, allowed: true, alwaysAllow: true }
  return { requestId: requestId!, allowed: false, denyMessage: '用户在 IM 端拒绝了该工具调用' }
}

/** 解析用户文字快捷回复（当会话存在待确认权限时） */
export function parsePermissionTextReply(
  text: string,
  pendingIds: string[],
): ParsedPermissionDecision | null {
  if (pendingIds.length === 0) return null
  const trimmed = text.trim()
  const lower = trimmed.toLowerCase()

  // 显式指定 ID：/allow <id> | /always <id> | /deny <id> [理由]
  const explicit = trimmed.match(/^\/?(allow|always|deny)\s+(\S+)(?:\s+([\s\S]+))?$/i)
  if (explicit) {
    const cmd = explicit[1]!.toLowerCase()
    const targetId = pendingIds.find(id => id === explicit[2] || id.startsWith(explicit[2]!))
    if (targetId) {
      if (cmd === 'allow') return { requestId: targetId, allowed: true }
      if (cmd === 'always') return { requestId: targetId, allowed: true, alwaysAllow: true }
      return {
        requestId: targetId,
        allowed: false,
        denyMessage: explicit[3]?.trim() || '用户在 IM 端拒绝了该工具调用',
      }
    }
  }

  // 仅当队列中存在待审批项时，默认作用于最早一条（FIFO）
  const firstId = pendingIds[0]!
  if (['1', 'y', 'yes', 'ok', 'allow', '允许', '同意', '批准'].includes(lower)) {
    return { requestId: firstId, allowed: true }
  }
  if (['2', 'always', '永久允许', '总是允许', '始终允许'].includes(lower)) {
    return { requestId: firstId, allowed: true, alwaysAllow: true }
  }
  if (['3', 'n', 'no', 'deny', 'reject', '拒绝', '不同意', '驳回'].includes(lower)) {
    return { requestId: firstId, allowed: false, denyMessage: '用户在 IM 端拒绝了该工具调用' }
  }
  return null
}

/** 将 IM 文本回复映射为 AskUserQuestion 回答 */
export function parseAskUserTextReply(
  text: string,
  request: AskUserRequestPayload,
): { answers: Array<{ question: string; answer: string }>; cancelled?: boolean } {
  const trimmed = text.trim()
  if (/^(cancel|取消|跳过)$/i.test(trimmed)) {
    return { answers: [], cancelled: true }
  }

  // 单问题场景：支持选项序号（支持逗号分隔多选）或直接文本
  if (request.questions.length === 1) {
    const q = request.questions[0]!
    return {
      answers: [{ question: q.question, answer: resolveOptionAnswer(trimmed, q.options) }],
    }
  }

  // 多问题场景：支持按行对应每个问题，不足时整段作为综合回答
  const lines = trimmed
    .split(/\r?\n/)
    .map(l => l.trim())
    .filter(Boolean)

  return {
    answers: request.questions.map((q, idx) => {
      const raw = lines[idx] ?? trimmed
      return { question: q.question, answer: resolveOptionAnswer(raw, q.options) }
    }),
  }
}

function resolveOptionAnswer(
  raw: string,
  options?: Array<{ label: string; description?: string }>,
): string {
  if (!options?.length) return raw
  const parts = raw
    .split(/[,，、\s]+/)
    .map(s => s.trim())
    .filter(Boolean)
  if (parts.length > 0 && parts.every(p => /^\d+$/.test(p))) {
    const labels: string[] = []
    for (const p of parts) {
      const idx = Number(p) - 1
      if (idx >= 0 && idx < options.length) {
        labels.push(options[idx]!.label)
      }
    }
    if (labels.length > 0) return labels.join(', ')
  }
  return raw
}

/** 解析实施计划审批回复 */
export function parsePlanApprovalTextReply(
  text: string,
): { approved: boolean; feedback?: string } {
  const trimmed = text.trim()
  const lower = trimmed.toLowerCase()
  if (['1', 'y', 'yes', 'ok', 'approve', 'approved', '同意', '批准', '通过', '确认执行'].includes(lower)) {
    return { approved: true }
  }
  if (['3', 'n', 'no', 'reject', 'deny', '拒绝', '驳回'].includes(lower)) {
    return { approved: false, feedback: '用户在 IM 端驳回了计划' }
  }
  return { approved: false, feedback: trimmed }
}
