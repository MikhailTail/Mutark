/**
 * RichSelect —— cc-haha 风格的自定义下拉（替代原生 select）
 *
 * 触发按钮为一个胶囊；点开后浮出面板，每项含：图标 + 标题 + 副标题 + 选中打勾。
 * 支持高风险项（红色）与徽标（badge），用于「执行权限」这类需要解释的选项。
 * 点击外部 / Esc 关闭。
 */

import { Fragment, useEffect, useRef, useState, type ReactNode } from 'react'
import { createPortal } from 'react-dom'

export interface RichOption {
  value: string
  label: string
  description?: string
  /** 图标：矢量组件（优先）或短字符串 */
  icon?: ReactNode
  /** 高风险：标题与图标染红 */
  danger?: boolean
  /** 右侧徽标文案，如「需开启一次」「高风险」 */
  badge?: string
  /** 徽标的语义色 */
  badgeTone?: 'warn' | 'danger'
  /** 分组标题（相邻且相同的 group 共用一个菜单分组标题，如「供应商 → 模型」） */
  group?: string
}

export function RichSelect({
  value,
  options,
  onChange,
  /** 触发按钮左侧图标（ReactNode） */
  triggerIcon,
  /** 触发按钮显示的文本（缺省用当前项 label） */
  triggerLabel,
  title,
  disabled,
  /** 触发按钮占满父容器宽度（设置页用） */
  fullWidth,
  /** 触发按钮视觉样式：pill（带边框胶囊，默认）或 ghost（无边框，仅悬停底色） */
  variant = 'pill',
  /** 菜单展开方向：up（默认，输入框工具栏）或 down（设置页） */
  direction = 'up',
  placeholder,
}: {
  value: string
  options: RichOption[]
  onChange: (v: string) => void
  triggerIcon?: ReactNode
  triggerLabel?: string
  title?: string
  disabled?: boolean
  fullWidth?: boolean
  variant?: 'pill' | 'ghost'
  direction?: 'up' | 'down'
  placeholder?: string
}) {
  const [open, setOpen] = useState(false)
  const rootRef = useRef<HTMLDivElement | null>(null)
  const menuRef = useRef<HTMLDivElement | null>(null)
  /** 菜单用 portal 挂到 body，按触发按钮位置定位；避免父级 overflow 裁切 */
  const [pos, setPos] = useState<{ left: number; top?: number; bottom?: number; minWidth: number } | null>(null)

  const current = options.find(o => o.value === value)

  // 展开时计算位置（尊重 direction 偏好；空间不足时自动翻转）
  useEffect(() => {
    if (!open || !rootRef.current) return
    const r = rootRef.current.getBoundingClientRect()
    const estHeight = Math.min(300, options.length * 54 + 12)
    const spaceBelow = window.innerHeight - r.bottom - 8
    const spaceAbove = r.top - 8
    const openUp =
      direction === 'down'
        ? spaceBelow < Math.min(180, estHeight) && spaceAbove > spaceBelow
        : spaceAbove >= Math.min(180, estHeight) || spaceAbove > spaceBelow
    setPos({
      left: Math.max(8, Math.min(r.left, window.innerWidth - 280 - 8)),
      ...(openUp
        ? { bottom: window.innerHeight - r.top + 8, top: undefined }
        : { top: r.bottom + 6, bottom: undefined }),
      minWidth: Math.max(260, r.width),
    })
  }, [open, options.length, direction])

  useEffect(() => {
    if (!open) return
    const onDown = (e: MouseEvent) => {
      const t = e.target as Node
      if (rootRef.current?.contains(t) || menuRef.current?.contains(t)) return
      setOpen(false)
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOpen(false)
    }
    document.addEventListener('mousedown', onDown)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onDown)
      document.removeEventListener('keydown', onKey)
    }
  }, [open])

  const pick = (v: string) => {
    onChange(v)
    setOpen(false)
  }

  return (
    <div className={`rich-select ${fullWidth ? 'full' : ''}`} ref={rootRef}>
      <button
        type="button"
        className={`composer-pill rich-trigger ${variant === 'ghost' ? 'ghost' : ''} ${open ? 'active' : ''} ${fullWidth ? 'full' : ''}`}
        title={title}
        disabled={disabled}
        onClick={() => setOpen(v => !v)}
      >
        {triggerIcon && <span className="rich-trigger-icon">{triggerIcon}</span>}
        <span className="rich-trigger-label">{triggerLabel ?? current?.label ?? placeholder ?? value}</span>
        <svg className="composer-pill-caret-svg" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          <path d="M6 9l6 6 6-6" />
        </svg>
      </button>
      {open &&
        pos &&
        createPortal(
          <div
            ref={menuRef}
            className="rich-menu portal"
            role="menu"
            style={{
              position: 'fixed',
              left: pos.left,
              top: pos.top ?? 'auto',
              bottom: pos.bottom ?? 'auto',
              right: 'auto',
              minWidth: pos.minWidth,
            }}
          >
            {options.map((o, i) => (
              <Fragment key={o.value}>
                {o.group && o.group !== options[i - 1]?.group && <div className="rich-menu-group">{o.group}</div>}
                <button
                  type="button"
                  role="menuitemradio"
                  aria-checked={o.value === value}
                  className={`rich-item ${o.value === value ? 'selected' : ''} ${o.danger ? 'danger' : ''}`}
                  onClick={() => pick(o.value)}
                >
                  {o.icon && <span className="rich-item-icon">{o.icon}</span>}
                  <span className="rich-item-main">
                    <span className="rich-item-title">
                      {o.label}
                      {o.badge && <span className={`rich-badge ${o.badgeTone ?? ''}`}>{o.badge}</span>}
                    </span>
                    {o.description && <span className="rich-item-desc">{o.description}</span>}
                  </span>
                  {o.value === value && <span className="rich-item-check">✓</span>}
                </button>
              </Fragment>
            ))}
          </div>,
          document.body,
        )}
    </div>
  )
}
