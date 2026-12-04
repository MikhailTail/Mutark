/**
 * 轨迹泳道布局（直接移植自 cc-haha desktop/src/lib/trajectory/minimap.ts）
 *
 * 设计要点：
 *  - 所有行排布在 0..1 轴上（sequence 模式每行一格；duration 模式按耗时）；
 *  - 分桶（默认最多 600 桶）保证超长会话 DOM 数量恒定；
 *  - 相邻同泳道桶合并成 run，颜色取该行类型的徽章色；
 *  - positions 记录每行区间，供点击命中与视口指示使用。
 */

/** Mutark 的行类型（与 cc-haha 的类型一一对应，命名略作归一） */
export type MinimapRowKind = 'user' | 'assistant' | 'tool' | 'model_request' | 'status'

export type MinimapLane = 0 | 1 | 2

export type MinimapRun = {
  lane: MinimapLane
  kind: MinimapRowKind
  /** 占画布宽度的比例，0..1 */
  x: number
  w: number
  /** 点击该 run 时选中的行 */
  rowId: string
  error: boolean
  match: boolean
  selected: boolean
}

export type MinimapModel = {
  runs: MinimapRun[]
  /** 失败行作为贯穿全高的标记，任何比例下都醒目 */
  errorMarks: Array<{ x: number; rowId: string }>
  /** 每行的起止比例，用于视口指示与点击命中 */
  positions: Map<string, { x: number; w: number; lane: MinimapLane }>
  /** 每个桶的起止比例，用于选中定位框宽度 */
  bucketWidth: number
}

export type MinimapMode = 'sequence' | 'duration'

/** 与 cc-haha viewModel.laneForKind 一致：assistant/status → 模型泳道，tool → 工具泳道，其余 → 输入泳道 */
export function laneForKind(kind: MinimapRowKind): MinimapLane {
  if (kind === 'assistant' || kind === 'status') return 1
  if (kind === 'tool') return 2
  return 0
}

/** 每行的耗时（毫秒）；Mutark 的行只有 durationMs 可选字段 */
type LayoutRow = { kind: MinimapRowKind; durationMs?: number }

function rowDurationMs(row: LayoutRow): number | null {
  return row.durationMs != null ? row.durationMs : null
}

/**
 * 把行排布在 0..1 轴上。sequence 每行一格；
 * duration 按墙钟耗时排（去掉空闲间隙），无耗时的行给一个极细槽位保持可点击。
 */
export function layoutRows(rows: readonly LayoutRow[], mode: MinimapMode): Array<{ x: number; w: number }> {
  if (!rows.length) return []
  let widths: number[]
  if (mode === 'sequence') {
    widths = rows.map(() => 1)
  } else {
    const durations = rows.map(row => rowDurationMs(row) ?? 0)
    const base = durations.reduce((sum, value) => sum + value, 0)
    const minWidth = base > 0 ? base * 0.002 : 1
    widths = durations.map(value => Math.max(value, minWidth))
  }
  const total = widths.reduce((sum, value) => sum + value, 0)
  const layout: Array<{ x: number; w: number }> = []
  let cursor = 0
  for (const width of widths) {
    layout.push({ x: cursor / total, w: width / total })
    cursor += width
  }
  return layout
}

type BucketRow = LayoutRow & { id: string; isError?: boolean }

/**
 * 分桶并合并相邻同泳道桶为 run，使每条泳道最多渲染 `buckets` 个 span。
 * 2 万行与 600 行会话的 DOM 开销一致。
 */
export function buildMinimap(
  rows: readonly BucketRow[],
  mode: MinimapMode,
  options: { buckets?: number; selectedId?: string | null; isMatch?: (row: BucketRow) => boolean } = {},
): MinimapModel {
  const layout = layoutRows(rows, mode)
  const positions = new Map<string, { x: number; w: number; lane: MinimapLane }>()
  const bucketCount = Math.max(1, Math.min(options.buckets ?? 600, rows.length))
  type Cell = { rowId: string; kind: MinimapRowKind; error: boolean; match: boolean; selected: boolean }
  const lanes: Array<Array<Cell | undefined>> = [[], [], []]
  const errorBuckets = new Map<number, string>()
  rows.forEach((row, index) => {
    const slot = layout[index]!
    const lane = laneForKind(row.kind)
    positions.set(row.id, { x: slot.x, w: slot.w, lane })
    const first = Math.min(bucketCount - 1, Math.floor(slot.x * bucketCount))
    const last = Math.min(bucketCount - 1, Math.max(first, Math.ceil((slot.x + slot.w) * bucketCount) - 1))
    const error = Boolean(row.isError)
    const match = options.isMatch?.(row) ?? false
    const selected = row.id === options.selectedId
    if (error && !errorBuckets.has(first)) errorBuckets.set(first, row.id)
    for (let bucket = first; bucket <= last; bucket++) {
      const cell = lanes[lane]![bucket]
      if (!cell) {
        lanes[lane]![bucket] = { rowId: row.id, kind: row.kind, error, match, selected }
      } else {
        cell.error ||= error
        cell.match ||= match
        if (selected) {
          cell.selected = true
          cell.rowId = row.id
          cell.kind = row.kind
        }
      }
    }
  })

  const runs: MinimapRun[] = []
  lanes.forEach((cells, lane) => {
    let start = -1
    let current: Cell | undefined
    const flush = (end: number) => {
      if (start < 0 || !current) return
      runs.push({
        lane: lane as MinimapLane,
        kind: current.kind,
        x: start / bucketCount,
        w: (end - start) / bucketCount,
        rowId: current.rowId,
        error: current.error,
        match: current.match,
        selected: current.selected,
      })
      start = -1
      current = undefined
    }
    for (let bucket = 0; bucket < bucketCount; bucket++) {
      const cell = cells[bucket]
      // 只有同一行的相邻桶才续成一段，保证点击一段一定命中其内部的行
      if (
        cell &&
        current &&
        cell.rowId === current.rowId &&
        cell.kind === current.kind &&
        cell.error === current.error &&
        cell.match === current.match &&
        cell.selected === current.selected
      )
        continue
      flush(bucket)
      if (cell) {
        start = bucket
        current = cell
      }
    }
    flush(bucketCount)
  })
  const errorMarks = [...errorBuckets]
    .sort((a, b) => a[0] - b[0])
    .map(([bucket, rowId]) => ({ x: (bucket + 0.5) / bucketCount, rowId }))
  return { runs, errorMarks, positions, bucketWidth: 1 / bucketCount }
}

/** 给定泳道中距比例 `x` 最近的行（点击落在 run 之间时用） */
export function rowAtFraction(model: MinimapModel, x: number, lane: MinimapLane | null): string | null {
  let best: string | null = null
  let bestDistance = Infinity
  for (const [rowId, slot] of model.positions) {
    if (lane !== null && slot.lane !== lane) continue
    const distance = x < slot.x ? slot.x - x : x > slot.x + slot.w ? x - slot.x - slot.w : 0
    if (distance < bestDistance) {
      best = rowId
      bestDistance = distance
      if (distance === 0) break
    }
  }
  return best
}
