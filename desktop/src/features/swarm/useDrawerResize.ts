/**
 * 右侧成员对话抽屉宽度拖拽（向左拉 → 抽屉变宽，表格内容更完整）。
 *
 * 手柄放在 `.swarm-members-wrap` 内（members 列表与 drawer 之间），
 * 拖动时按「容器右边界 − 鼠标 X」计算宽度，夹在 [280, 容器宽 − 240]。
 * 宽度持久化到 localStorage，两个团队视图（legacy / swarm）共用。
 */

import { useEffect, useState } from 'react'

const STORAGE_KEY = 'mutark.team.drawerWidth'
/** 抽屉最小宽度：以此宽度为下限，往右拖不能再压缩（避免表格/代码被过度挤压） */
const MIN_DRAWER = 440
const MIN_LIST = 240
const DEFAULT_WIDTH = 440

export function useDrawerResize(defaultWidth = DEFAULT_WIDTH) {
  const [width, setWidth] = useState<number>(() => {
    try {
      const v = Number(localStorage.getItem(STORAGE_KEY))
      // 历史上可能存过更窄的值：抬到当前下限
      if (Number.isFinite(v) && v > 0) return Math.max(v, MIN_DRAWER)
    } catch {
      /* ignore */
    }
    return defaultWidth
  })

  useEffect(() => {
    try {
      localStorage.setItem(STORAGE_KEY, String(Math.round(width)))
    } catch {
      /* ignore */
    }
  }, [width])

  /** 绑定到抽屉左侧的拖拽手柄（其父元素必须是 .swarm-members-wrap） */
  const onResizeStart = (e: React.MouseEvent<HTMLElement>) => {
    e.preventDefault()
    const wrap = e.currentTarget.parentElement
    if (!wrap) return
    const rect = wrap.getBoundingClientRect()
    const move = (ev: MouseEvent) => {
      // 窄窗口兜底：容器放不下 440+240 时，下限退化为「容器宽 − 列表最小宽」
      const effMin = Math.min(MIN_DRAWER, Math.max(MIN_LIST, rect.width - MIN_LIST))
      const next = Math.min(Math.max(rect.right - ev.clientX, effMin), Math.max(effMin, rect.width - MIN_LIST))
      setWidth(next)
    }
    const up = () => {
      window.removeEventListener('mousemove', move)
      window.removeEventListener('mouseup', up)
      document.body.classList.remove('col-resizing')
    }
    document.body.classList.add('col-resizing')
    window.addEventListener('mousemove', move)
    window.addEventListener('mouseup', up)
  }

  return { width, onResizeStart }
}
