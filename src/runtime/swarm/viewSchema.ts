/**
 * Swarm 文件契约 —— plan.json / view.json 的闭枚举校验
 *
 * 对齐 Antigravity swarm_board README 的 view.json 契约：
 *   - 关闭枚举（kind/severity/state/action.type）
 *   - 64KB 上限（超限保留上一版 good parse）
 *   - refs 必须可引用（seq ≤ head 或成员在 roster），不可引用的保留但标记 unverified
 *   - attention 稳定排序 decision > failure > review > stuck > quota/error > fyi
 */

import { z } from 'zod'

const ID_RE = /^[a-z0-9-]{1,40}$/

export const swarmRefSchema = z.union([
  z.object({ seq: z.number().int().positive() }),
  z.object({ member: z.string().min(1) }),
])

export const swarmShortSchema = z.object({
  title: z.string(),
  line: z.string(),
})

export const swarmActionSchema = z.object({
  type: z.enum(['open_conv', 'board_post', 'url', 'file']),
  target: z.union([z.string(), z.number()]),
  label: z.string(),
})

export const swarmAttentionSchema = z.object({
  id: z.string().regex(ID_RE),
  kind: z.enum(['decision', 'failure', 'review', 'stuck', 'quota', 'error', 'fyi']),
  severity: z.enum(['high', 'med', 'low']),
  title: z.string(),
  why: z.string(),
  short: swarmShortSchema.optional(),
  refs: z.array(swarmRefSchema).min(1),
  actions: z.array(swarmActionSchema).optional(),
})

export const swarmWorkstreamSchema = z.object({
  id: z.string().regex(ID_RE),
  title: z.string(),
  owners: z.array(z.string()),
  state: z.enum(['queued', 'active', 'blocked', 'review', 'done', 'failed']),
  note: z.string().optional(),
  short: swarmShortSchema.optional(),
  progress: z.object({ done: z.number().int().nonnegative(), total: z.number().int().positive() }).optional(),
  refs: z.array(swarmRefSchema).min(1),
  actions: z.array(swarmActionSchema).optional(),
})

export const swarmThreadSchema = z.object({
  id: z.string().regex(ID_RE),
  title: z.string(),
  goal: z.string(),
  now: z.string().optional(),
  workstreams: z.array(z.string()).default([]),
  attention: z.array(z.string()).default([]),
})

export const swarmReelSchema = z.object({
  frames: z
    .array(
      z.object({
        path: z.string(),
        seq: z.number().int().positive(),
        caption: z.string(),
      }),
    )
    .min(2)
    .max(24),
})

export const swarmViewSchema = z.object({
  version: z.literal(1),
  as_of_seq: z.number().int().nonnegative(),
  updated_at: z.string(),
  headline: z.string(),
  phase: z.object({ label: z.string(), index: z.number().int(), total: z.number().int() }).optional(),
  goal: z.object({ title: z.string(), line: z.string() }).optional(),
  running_summary: z.string().optional(),
  attention: z.array(swarmAttentionSchema).optional(),
  workstreams: z.array(swarmWorkstreamSchema).optional(),
  milestones: z
    .array(z.object({ id: z.string().regex(ID_RE), text: z.string(), refs: z.array(swarmRefSchema).min(1) }))
    .optional(),
  risks: z
    .array(z.object({ id: z.string().regex(ID_RE), text: z.string(), refs: z.array(swarmRefSchema).min(1) }))
    .optional(),
  feedback_ack: z.object({ through_seq: z.number().int().nonnegative(), text: z.string() }).optional(),
  threads: z.array(swarmThreadSchema).max(6).optional(),
  reel: swarmReelSchema.optional(),
  now: z.record(z.string(), z.string()).optional(),
})

export type SwarmViewFile = z.infer<typeof swarmViewSchema>

export const swarmPlanSchema = z.object({
  version: z.literal(1).optional(),
  goal: z.object({ title: z.string(), line: z.string() }),
  tasks: z.record(z.string(), z.string()).default({}),
  threads: z
    .array(
      z.object({
        id: z.string().min(1),
        title: z.string(),
        goal: z.string(),
        tasks: z.array(z.string()).default([]),
      }),
    )
    .max(6)
    .default([]),
  updatedAt: z.string().optional(),
})

export type SwarmPlanFile = z.infer<typeof swarmPlanSchema>

export const SWARM_VIEW_MAX_BYTES = 64 * 1024
export const SWARM_VIEW_HTML_MAX_BYTES = 48 * 1024

const ATTENTION_RANK: Record<string, number> = {
  decision: 0,
  failure: 1,
  review: 2,
  stuck: 3,
  quota: 4,
  error: 4,
  fyi: 5,
}

export interface SwarmViewWarning {
  item: string
  reason: string
}

export interface SwarmViewValidationContext {
  headSeq: number
  members: string[]
  allowedFileRoots?: string[]
}

export interface SwarmViewValidation {
  ok: boolean
  view?: SwarmViewFile
  error?: string
  warnings: SwarmViewWarning[]
  /** 无法证实的引用（seq > head 或成员不在 roster） */
  unverified: string[]
}

/** attention 稳定排序（同 rank 保持原顺序） */
export function sortAttention<T extends { kind: string }>(items: T[]): T[] {
  return items
    .map((item, idx) => ({ item, idx, rank: ATTENTION_RANK[item.kind] ?? 99 }))
    .sort((a, b) => a.rank - b.rank || a.idx - b.idx)
    .map(x => x.item)
}

/** 校验 view.json 文本：schema、64KB、引用可核验性 */
export function validateSwarmView(
  raw: string,
  ctx: SwarmViewValidationContext,
): SwarmViewValidation {
  const warnings: SwarmViewWarning[] = []
  if (Buffer.byteLength(raw, 'utf-8') > SWARM_VIEW_MAX_BYTES) {
    return { ok: false, error: `view.json 超过 ${SWARM_VIEW_MAX_BYTES} 字节`, warnings, unverified: [] }
  }
  let json: unknown
  try {
    json = JSON.parse(raw)
  } catch (err) {
    return { ok: false, error: `view.json 不是合法 JSON: ${(err as Error).message}`, warnings, unverified: [] }
  }
  const parsed = swarmViewSchema.safeParse(json)
  if (!parsed.success) {
    return { ok: false, error: `view.json 不符合契约: ${parsed.error.issues[0]?.message ?? 'unknown'}`, warnings, unverified: [] }
  }
  const view = parsed.data
  const unverified: string[] = []
  for (const item of view.attention ?? []) {
    for (const ref of item.refs) {
      if ('seq' in ref && ref.seq > ctx.headSeq) unverified.push(`${item.id}:#${ref.seq}`)
      if ('member' in ref && !ctx.members.includes(ref.member)) unverified.push(`${item.id}:@${ref.member}`)
    }
  }
  for (const ws of view.workstreams ?? []) {
    for (const owner of ws.owners) {
      if (!ctx.members.includes(owner) && owner !== 'coordinator') {
        warnings.push({ item: ws.id, reason: `owner ${owner} 不在花名册` })
      }
    }
  }
  const threadIds = new Set((view.threads ?? []).map(t => t.id))
  const wsIds = new Set((view.workstreams ?? []).map(w => w.id))
  const attIds = new Set((view.attention ?? []).map(a => a.id))
  for (const thread of view.threads ?? []) {
    for (const ws of thread.workstreams) {
      if (!wsIds.has(ws)) warnings.push({ item: thread.id, reason: `thread 引用了不存在的 workstream ${ws}` })
    }
    for (const att of thread.attention) {
      if (!attIds.has(att)) warnings.push({ item: thread.id, reason: `thread 引用了不存在的 attention ${att}` })
    }
  }
  void threadIds
  if (view.reel) {
    for (const frame of view.reel.frames) {
      if (!/\.(png|jpe?g|webp)$/i.test(frame.path)) {
        warnings.push({ item: frame.path, reason: 'reel 仅支持 png/jpg/jpeg/webp' })
      }
      if (frame.seq > ctx.headSeq) unverified.push(`reel:#${frame.seq}`)
    }
  }
  if (view.attention) {
    const sorted = sortAttention(view.attention)
    if (sorted.some((x, i) => x.id !== view.attention![i]!.id)) {
      warnings.push({ item: 'attention', reason: 'attention 未按优先级排序（展示时已重排）' })
    }
  }
  return { ok: true, view, warnings, unverified }
}

/** 校验 plan.json 文本 */
export function validateSwarmPlan(raw: string): { ok: boolean; plan?: SwarmPlanFile; error?: string } {
  if (Buffer.byteLength(raw, 'utf-8') > SWARM_VIEW_MAX_BYTES) {
    return { ok: false, error: 'plan.json 过大' }
  }
  let json: unknown
  try {
    json = JSON.parse(raw)
  } catch (err) {
    return { ok: false, error: `plan.json 不是合法 JSON: ${(err as Error).message}` }
  }
  const parsed = swarmPlanSchema.safeParse(json)
  if (!parsed.success) {
    return { ok: false, error: `plan.json 不符合契约: ${parsed.error.issues[0]?.message ?? 'unknown'}` }
  }
  return { ok: true, plan: parsed.data }
}

/** 运行时降级视图（无 narrator 时） */
export function buildRuntimeView(input: {
  headSeq: number
  headline: string
  goal?: { title: string; line: string }
  workstreams?: SwarmViewFile['workstreams']
  attention?: SwarmViewFile['attention']
}): SwarmViewFile {
  return {
    version: 1,
    as_of_seq: input.headSeq,
    updated_at: new Date().toISOString(),
    headline: input.headline,
    goal: input.goal,
    workstreams: input.workstreams,
    attention: input.attention ? sortAttention(input.attention) : undefined,
  }
}
