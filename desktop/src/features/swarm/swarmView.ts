/**
 * Swarm Overview 纯函数（可单测）
 */
import type { SwarmAttention, SwarmViewFile, SwarmPlanFile } from '../../stores/swarmStore'

const RANK: Record<string, number> = {
  decision: 0,
  failure: 1,
  review: 2,
  stuck: 3,
  quota: 4,
  error: 4,
  fyi: 5,
}

export function attentionRank(kind: string): number {
  return RANK[kind] ?? 99
}

/** 稳定排序：decision > failure > review > stuck > quota/error > fyi */
export function sortAttention<T extends { kind: string }>(items: T[]): T[] {
  return items
    .map((item, idx) => ({ item, idx, rank: attentionRank(item.kind) }))
    .sort((a, b) => a.rank - b.rank || a.idx - b.idx)
    .map(x => x.item)
}

export function attentionBadge(kind: string): string {
  switch (kind) {
    case 'decision':
      return '待决策'
    case 'failure':
      return '失败'
    case 'review':
      return '待审'
    case 'stuck':
      return '卡住'
    case 'quota':
      return '额度'
    case 'error':
      return '错误'
    default:
      return '提示'
  }
}

export function workstreamStateLabel(state: string): string {
  const map: Record<string, string> = {
    queued: '排队',
    active: '进行中',
    blocked: '阻塞',
    review: '评审',
    done: '完成',
    failed: '失败',
  }
  return map[state] ?? state
}

export function goalOf(view: SwarmViewFile | null, plan: SwarmPlanFile | null): { title: string; line: string } {
  if (view?.goal) return view.goal
  if (plan?.goal) return plan.goal
  return { title: view?.headline || 'Swarm', line: '' }
}

export function headlineOf(view: SwarmViewFile | null, plan: SwarmPlanFile | null): string {
  if (view?.headline) return view.headline
  if (view?.running_summary) return view.running_summary
  if (plan?.goal?.line) return plan.goal.line
  return '等待叙述者生成概览'
}

/** 按 threads 分组；没有 threads 时按 workstream 原顺序一个组 */
export function groupWorkstreams(view: SwarmViewFile | null): Array<{
  id: string
  title: string
  goal?: string
  now?: string
  workstreamIds: string[]
  attentionIds: string[]
}> {
  const wss = view?.workstreams ?? []
  const threads = view?.threads
  if (!threads || threads.length === 0) {
    return [{ id: 'all', title: '工作', workstreamIds: wss.map(w => w.id), attentionIds: [] }]
  }
  return threads.map(t => ({
    id: t.id,
    title: t.title,
    goal: t.goal,
    now: t.now,
    workstreamIds: t.workstreams,
    attentionIds: t.attention,
  }))
}

export function formatReelCaption(caption: string, max = 60): string {
  return caption.length > max ? caption.slice(0, max) + '…' : caption
}

/** 可点击引用短文本 */
export function refLabel(ref: { seq?: number; member?: string }): string {
  if (ref.seq !== undefined) return `#${ref.seq}`
  if (ref.member) return `@${ref.member}`
  return '?'
}

/** Overview 的 attention 同时合并 systemAttention（去重） */
export function mergeAttention(
  viewItems: SwarmAttention[],
  systemItems: SwarmAttention[],
): SwarmAttention[] {
  return sortAttention([...systemItems, ...viewItems])
}
