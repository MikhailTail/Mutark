/**
 * TurnMinimap —— 对话轮次导航，参考 cc-haha TrajectoryMinimap 的竖排刻度形态
 *
 * 在消息区右侧渲染一列小刻度，每个刻度代表一个"轮次"（用户消息 → 下一条用户消息之间）。
 * 悬停显示该轮摘要（用户提问首行），点击平滑滚动到该轮起点。
 *
 * 每个轮次起点元素带 data-turn-index 属性（由消息渲染处写入），minimap 据此定位。
 */

import { memo, useEffect, useMemo, useState } from 'react'
import type { ChatItem } from '../../stores/sessionStore'

export interface TurnInfo {
  index: number
  label: string
  itemId: string
}

/** 按 user 消息切分轮次 */
export function computeTurns(items: ChatItem[]): TurnInfo[] {
  const turns: TurnInfo[] = []
  let idx = 0
  for (const it of items) {
    if (it.kind === 'user') {
      idx++
      const label = (it.text ?? '').trim().split('\n')[0].slice(0, 60)
      turns.push({ index: idx, label, itemId: it.id })
    }
  }
  return turns
}

export const TurnMinimap = memo(function TurnMinimap({ items }: { items: ChatItem[] }) {
  const turns = useMemo(() => computeTurns(items), [items])
  const [hover, setHover] = useState<{ turn: TurnInfo; top: number } | null>(null)
  const [active, setActive] = useState<number>(-1)

  // 滚动定位：点击刻度滚动到对应轮次元素
  const scrollTo = (turn: TurnInfo) => {
    const el = document.querySelector(`[data-turn-id="${turn.itemId}"]`)
    if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' })
    setActive(turn.index)
  }

  // 滚动时按 rAF 节流计算最近轮次，避免高频触发 DOM 同步回流
  useEffect(() => {
    const container = document.querySelector('.messages')
    if (!container) return
    let rafId: number | null = null
    const measure = () => {
      rafId = null
      const cRect = container.getBoundingClientRect()
      let best = -1
      for (const t of turns) {
        const el = document.querySelector(`[data-turn-id="${t.itemId}"]`)
        if (!el) continue
        const r = el.getBoundingClientRect()
        if (r.top - cRect.top <= 40) best = t.index
      }
      setActive(prev => (prev === best ? prev : best))
    }
    const onScroll = () => {
      if (rafId !== null) return
      rafId = requestAnimationFrame(measure)
    }
    container.addEventListener('scroll', onScroll, { passive: true })
    return () => {
      container.removeEventListener('scroll', onScroll)
      if (rafId !== null) cancelAnimationFrame(rafId)
    }
  }, [turns])

  if (turns.length <= 1) return null

  const total = turns.length
  // 悬停联动：高亮对话区对应的那一轮消息元素
  const highlightTurn = (itemId: string | null) => {
    document.querySelectorAll('.turn-hover-target').forEach(el => el.classList.remove('turn-hover-target'))
    if (itemId) document.querySelector(`[data-turn-id="${itemId}"]`)?.classList.add('turn-hover-target')
  }

  return (
    <div className="turn-minimap">
      <div className="turn-minimap-rail">
        {turns.map(t => (
          <button
            key={t.itemId}
            className={`turn-tick ${active === t.index ? 'active' : ''} ${hover?.turn.index === t.index ? 'hover' : ''}`}
            title={`第 ${t.index} / ${total} 轮：${t.label}`}
            onClick={() => scrollTo(t)}
            onMouseEnter={e => {
              const r = (e.currentTarget as HTMLElement).getBoundingClientRect()
              const rail = (e.currentTarget.parentElement as HTMLElement).getBoundingClientRect()
              setHover({ turn: t, top: r.top - rail.top })
              highlightTurn(t.itemId)
            }}
            onMouseLeave={() => {
              setHover(null)
              highlightTurn(null)
            }}
          />
        ))}
      </div>
      {hover && (
        <div className="turn-tooltip" style={{ top: hover.top }}>
          <strong>
            第 {hover.turn.index} / {total} 轮
          </strong>
          <span>{hover.turn.label || '（空）'}</span>
        </div>
      )}
    </div>
  )
})
