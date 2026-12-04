/**
 * TrajectoryMinimap —— 直接移植自 cc-haha desktop/src/components/trajectory/TrajectoryMinimap.tsx
 *
 * 三条泳道（输入 / 模型 / 工具）横跨整个已加载会话。span 已由 buildMinimap 分桶，
 * 所以无论会话多长 DOM 都有界；span 取所在行类型的颜色，失败行以全高标记，任何比例下都可见。
 */

import { memo, useRef, useState, type MouseEvent } from 'react'
import { rowAtFraction, type MinimapModel, type MinimapLane, type MinimapRowKind } from './minimapModel'

const LANE_HEIGHT = 14

/** run 填充色：与行类型徽章同色系（输入=蓝、模型=紫、工具=灰） */
const KIND_FILL: Record<MinimapRowKind, string> = {
  user: '#2f7cf6',
  assistant: 'var(--text-secondary, #8a94a6)',
  tool: 'var(--text-tertiary, #9aa4b2)',
  model_request: '#7c3aed',
  status: 'var(--text-tertiary, #9aa4b2)',
}

/** run 所在泳道恒定为 lane，颜色由 kind 决定 */
function fillFor(run: { kind: MinimapRowKind; error: boolean }): string {
  return run.error ? 'var(--color-error, #dc2626)' : KIND_FILL[run.kind]
}

type Props = {
  model: MinimapModel
  /** 当前选中行：在泳道上显示一个放大的定位框 */
  selectedId?: string | null
  onSelect: (rowId: string) => void
  /** 悬停行的摘要文本（Mutark 的 TrajectoryRow.summary） */
  summaryById: ReadonlyMap<string, string>
}

type Hover = { left: number; rowId: string }

function hitTest(model: MinimapModel, event: MouseEvent<HTMLDivElement>): string | null {
  const hit = (event.target as HTMLElement).dataset?.rowId
  if (hit) return hit
  const rect = event.currentTarget.getBoundingClientRect()
  if (!rect.width) return null
  const x = Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width))
  const laneIndex = Math.floor((event.clientY - rect.top) / LANE_HEIGHT)
  const lane = laneIndex >= 0 && laneIndex <= 2 ? (laneIndex as MinimapLane) : null
  return rowAtFraction(model, x, lane) ?? rowAtFraction(model, x, null)
}

/** 选中行的定位框：宽度约取一个桶（±4 桶左右），高度覆盖三条泳道，透明圆角 */
function selectionBox(model: MinimapModel, selectedId: string | null | undefined): { x: number; w: number } | null {
  if (!selectedId) return null
  const slot = model.positions.get(selectedId)
  if (!slot) return null
  const half = Math.max(model.bucketWidth * 4, slot.w / 2)
  const cx = slot.x + slot.w / 2
  const x = Math.max(0, cx - half)
  const w = Math.min(1 - x, Math.max(half * 2, slot.w))
  return { x, w }
}

export const TrajectoryMinimap = memo(function TrajectoryMinimap({ model, selectedId, onSelect, summaryById }: Props) {
  const [hover, setHover] = useState<Hover | null>(null)
  const frame = useRef(0)
  const lanes: Array<{ lane: MinimapLane; label: string }> = [
    { lane: 0, label: '输入' },
    { lane: 1, label: '模型' },
    { lane: 2, label: '工具' },
  ]

  const handleMove = (event: MouseEvent<HTMLDivElement>) => {
    const rect = event.currentTarget.getBoundingClientRect()
    const left = event.clientX - rect.left
    const rowId = hitTest(model, event)
    cancelAnimationFrame(frame.current)
    frame.current = requestAnimationFrame(() => setHover(rowId ? { left, rowId } : null))
  }

  return (
    <div className="tj-minimap" data-testid="trajectory-minimap">
      <div className="tj-minimap-labels" aria-hidden>
        {lanes.map(({ lane, label }) => (
          <span key={lane}>{label}</span>
        ))}
      </div>
      <div
        className="tj-plot"
        style={{ height: LANE_HEIGHT * 3 }}
        onClick={event => {
          const rowId = hitTest(model, event)
          if (rowId) onSelect(rowId)
        }}
        onMouseMove={handleMove}
        onMouseLeave={() => {
          cancelAnimationFrame(frame.current)
          setHover(null)
        }}
        role="img"
        aria-label="轨迹泳道"
      >
        {/* 选中定位框：点击某块后放大到该块附近（不是列表视口框） */}
        {(() => {
          const box = selectionBox(model, selectedId)
          if (!box) return null
          return (
            <span
              aria-hidden
              data-testid="trajectory-minimap-selection"
              className="tj-plot-selection"
              style={{ left: `${box.x * 100}%`, width: `max(${box.w * 100}%, 8px)` }}
            />
          )
        })()}
        {model.runs.map(run => (
          <span
            key={`${run.lane}:${run.x}:${run.rowId}`}
            aria-hidden
            data-row-id={run.rowId}
            data-kind={run.kind}
            className={`tj-plot-span ${run.error ? 'err' : ''} ${run.match ? 'match' : ''} ${run.selected ? 'selected' : ''}`}
            style={{
              left: `${run.x * 100}%`,
              width: `max(${run.w * 100}%, 2px)`,
              top: run.lane * LANE_HEIGHT + 3,
              height: LANE_HEIGHT - 6,
              background: fillFor(run),
              pointerEvents: 'none',
            }}
          />
        ))}
        {model.errorMarks.map(mark => (
          <span
            key={`error-${mark.x}`}
            aria-hidden
            data-row-id={mark.rowId}
            data-testid="trajectory-minimap-error"
            className="tj-plot-error"
            style={{ left: `${mark.x * 100}%` }}
          />
        ))}
        {hover && (
          <div
            role="tooltip"
            className="tj-tip"
            style={{ left: hover.left }}
          >
            {summaryById.get(hover.rowId) ?? ''}
          </div>
        )}
      </div>
    </div>
  )
})
