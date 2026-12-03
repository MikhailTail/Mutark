/**
 * SplitPane —— 可拖拽调整大小的分隔面板
 *
 * 关键：尺寸按**百分比**记忆（而非像素），这样窗口/全屏尺寸变化时占比保持不变。
 *   - 拖动改变 first 占比
 *   - localStorage 存百分比（如 "60"）
 *   - 窗口尺寸变化时按当前占比重算像素
 */

import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'

interface SplitPaneProps {
  direction?: 'horizontal' | 'vertical'
  /** 初始尺寸（px 或百分比字符串）。horizontal 指左栏宽度，vertical 指上栏高度 */
  defaultSize?: number | string
  minSize?: number
  maxSize?: number
  /** 尺寸按百分比存到 localStorage 的 key */
  storageKey?: string
  first: ReactNode
  second: ReactNode
  /** 折叠 second（右/下）面板：完全收起，first 占满 */
  secondCollapsed?: boolean
}

export function SplitPane({
  direction = 'horizontal',
  defaultSize = '50%',
  minSize = 200,
  maxSize,
  storageKey,
  first,
  second,
  secondCollapsed = false,
}: SplitPaneProps) {
  const containerRef = useRef<HTMLDivElement>(null)
  /** 当前 first 占比（0~1） */
  const [ratio, setRatio] = useState<number | null>(null)
  const [dragging, setDragging] = useState(false)
  const hasDragged = useRef(false)

  // 初始化：优先从 localStorage 读百分比，其次用 defaultSize
  useEffect(() => {
    if (storageKey) {
      const saved = localStorage.getItem(storageKey)
      if (saved) {
        const pct = Number(saved)
        if (Number.isFinite(pct)) {
          setRatio(pct / 100)
          return
        }
      }
    }
    setRatio(typeof defaultSize === 'string' ? parsePercent(defaultSize) : null)
    // px 默认值无法比例化，这里存成 null 让宽度用 px
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const totalPx = () => {
    const el = containerRef.current
    if (!el) return 0
    return direction === 'horizontal' ? el.clientWidth : el.clientHeight
  }

  const onMouseDown = useCallback((e: React.MouseEvent) => {
    e.preventDefault()
    setDragging(true)
  }, [])

  useEffect(() => {
    if (!dragging) return
    const onMove = (e: MouseEvent) => {
      const el = containerRef.current
      if (!el) return
      const rect = el.getBoundingClientRect()
      const total = direction === 'horizontal' ? rect.width : rect.height
      if (total <= 0) return
      const pos = direction === 'horizontal' ? e.clientX - rect.left : e.clientY - rect.top
      const clamped = clampPx(pos, minSize, maxSize ?? total - minSize, total)
      setRatio(clamped / total)
    }
    const onUp = () => setDragging(false)
    window.addEventListener('mousemove', onMove)
    window.addEventListener('mouseup', onUp)
    return () => {
      window.removeEventListener('mousemove', onMove)
      window.removeEventListener('mouseup', onUp)
    }
  }, [dragging, direction, minSize, maxSize])

  // 拖动结束：按百分比持久化（仅用户拖过才写）
  useEffect(() => {
    if (!dragging && hasDragged.current && ratio != null && storageKey) {
      localStorage.setItem(storageKey, String(Math.round(ratio * 1000) / 10))
    }
  }, [dragging, ratio, storageKey])

  useEffect(() => {
    if (dragging) hasDragged.current = true
  }, [dragging])

  // 计算实际像素：ratio 有效时用「占比 × 总宽」，但夹在 min 约束内
  const total = totalPx()
  let firstStyle: { width?: string; height?: string }
  if (ratio != null) {
    let pct = ratio
    if (total > 0) {
      const minPct = minSize / total
      const maxPct = (maxSize ?? total - minSize) / total
      pct = Math.min(Math.max(pct, minPct), Math.max(minPct, Math.min(maxPct, 1)))
    }
    const cssPct = `${(pct * 100).toFixed(3)}%`
    firstStyle = direction === 'horizontal' ? { width: cssPct } : { height: cssPct }
  } else {
    firstStyle = direction === 'horizontal' ? { width: defaultSize as any } : { height: defaultSize as any }
  }

  // 折叠 second：完全收起（无窄栏，first 占满）
  if (secondCollapsed) {
    return (
      <div className={`split split-${direction} split-collapsed`}>
        <div className="split-first" style={{ flex: '1 1 auto', width: 'auto', minWidth: 0 }}>
          {first}
        </div>
      </div>
    )
  }

  return (
    <div ref={containerRef} className={`split split-${direction} ${dragging ? 'dragging' : ''}`}>
      <div className="split-first" style={firstStyle}>
        {first}
      </div>
      <div
        className="split-divider"
        role="separator"
        aria-orientation={direction === 'horizontal' ? 'vertical' : 'horizontal'}
        onMouseDown={onMouseDown}
        onDoubleClick={() => setRatio(null)}
      />
      <div className="split-second">{second}</div>
    </div>
  )
}

function parsePercent(s: string): number {
  const m = s.match(/^([\d.]+)%$/)
  return m ? Number(m[1]) / 100 : 0.6
}

/** 把 px 夹在 [min, max] 且不超过 total */
function clampPx(px: number, min: number, max: number, total: number): number {
  const upper = Math.max(min, Math.min(max, total - min, total))
  return Math.max(min, Math.min(px, upper))
}
