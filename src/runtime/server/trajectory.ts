/**
 * 轨迹归约 —— 从会话事件流(jsonl)构建轨迹行
 *
 * 参考 cc-haha src/lib/trajectory/viewModel：把一次会话的消息/工具调用/结果
 * 拍平成按时间排序的行，每行带 kind、turn、ts、耗时、token、摘要。
 *
 * 行类型：
 *   user            用户消息
 *   assistant       助手回复（文本或工具调用）
 *   tool            工具调用（含结果）
 *   model_request   模型请求记录
 *   status          状态变更（默认折叠/略过，用于计算耗时）
 */

import type { MutarkEvent } from '../shared/events.js'

export type TrajectoryKind = 'user' | 'assistant' | 'tool' | 'model_request' | 'status'

export interface TrajectoryRow {
  id: string
  kind: TrajectoryKind
  turn: number
  ts: number
  /** 摘要文本（单行） */
  summary: string
  /** 工具名（tool 行） */
  toolName?: string
  toolUseId?: string
  /** 是否错误 */
  isError?: boolean
  /** 与下一个事件的时间差（ms），用于估算耗时 */
  durationMs?: number
  /** 模型请求专属 */
  model?: string
  usage?: { inputTokens: number; outputTokens: number; cacheReadTokens?: number; cacheWriteTokens?: number }
  /** 详情载荷（原始输入/输出），供详情面板 */
  detail?: unknown
}

export interface TrajectoryData {
  rows: TrajectoryRow[]
  totals: {
    turns: number
    assistantMessages: number
    toolCalls: number
    modelRequests: number
    inputTokens: number
    outputTokens: number
    durationMs: number
  }
}

/** 从事件数组归约轨迹 */
export function buildTrajectory(events: MutarkEvent[]): TrajectoryData {
  const rows: TrajectoryRow[] = []
  const toolRowById = new Map<string, TrajectoryRow>()
  let turn = 0
  let inputTokens = 0
  let outputTokens = 0

  const startTs = events.find(e => e.type === 'status')?.ts ?? events[0]?.ts ?? 0
  const endTs = events[events.length - 1]?.ts ?? startTs

  for (let i = 0; i < events.length; i++) {
    const e = events[i]!
    const next = events[i + 1]
    const dur = next ? next.ts - e.ts : undefined
    const p = e.payload as any

    switch (e.type) {
      case 'assistant_message': {
        turn++
        const content: any[] = p.message?.content ?? []
        const text = content.filter(b => b.type === 'text').map(b => b.text).join('')
        const toolUses = content.filter(b => b.type === 'tool_use')
        if (text.trim()) {
          rows.push({
            id: `a:${e.seq}`,
            kind: 'assistant',
            turn,
            ts: e.ts,
            summary: firstLine(text),
            durationMs: dur,
            detail: { text },
          })
        }
        for (const tu of toolUses) {
          const toolRow: TrajectoryRow = {
            id: `t:${e.seq}:${tu.id}`,
            kind: 'tool',
            turn,
            ts: e.ts,
            summary: `${tu.name}`,
            toolName: tu.name,
            toolUseId: tu.id,
            durationMs: dur,
            detail: { input: tu.input },
          }
          rows.push(toolRow)
          if (tu.id) toolRowById.set(tu.id, toolRow)
        }
        // user 轮次：assistant 之后若无文本也无工具，也记一行
        break
      }
      case 'tool_result': {
        // O(1) 合并进对应 tool 行，附加结果
        const row = p.toolUseId ? toolRowById.get(p.toolUseId) : undefined
        if (row) {
          row.isError = p.isError
          row.detail = { ...(row.detail as object), output: p.content }
          row.summary = `${row.toolName}${p.isError ? ' (出错)' : ''}`
        }
        break
      }
      case 'model_request': {
        if (p.usage) {
          inputTokens += p.usage.inputTokens ?? 0
          outputTokens += p.usage.outputTokens ?? 0
        }
        rows.push({
          id: `m:${e.seq}`,
          kind: 'model_request',
          turn,
          ts: e.ts,
          summary: `${p.model} · ${p.status}`,
          model: p.model,
          durationMs: p.durationMs,
          usage: p.usage,
          isError: p.status === 'error',
          detail: { model: p.model, status: p.status, usage: p.usage, error: p.error },
        })
        break
      }
      default:
        break
    }
  }

  const totals = {
    turns: turn,
    assistantMessages: rows.filter(r => r.kind === 'assistant').length,
    toolCalls: rows.filter(r => r.kind === 'tool').length,
    modelRequests: rows.filter(r => r.kind === 'model_request').length,
    inputTokens,
    outputTokens,
    durationMs: endTs - startTs,
  }

  return { rows, totals }
}

function firstLine(s: string): string {
  const line = s.trim().split('\n').find(l => l.trim()) ?? ''
  return line.length > 120 ? line.slice(0, 120) + '…' : line
}
