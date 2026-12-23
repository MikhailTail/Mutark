/**
 * SlashMenu —— 输入框 "/" 斜杠命令面板（悬浮在输入框上方）
 *
 * 候选来自已启用且 userInvocable 的技能。键盘上下/Enter/Tab 选择，Esc 关闭。
 * 选中后回填 "/名称 " 到输入框，不自动发送（由后端解析展开）。
 */

import { useEffect, useRef } from 'react'
import type { SkillItem } from '../../api/client'
import { IconSkill } from '../../components/icons'

export function SlashMenu({
  candidates,
  activeIndex,
  onPick,
  loading,
  error,
  query,
}: {
  candidates: SkillItem[]
  activeIndex: number
  onPick: (item: SkillItem) => void
  loading?: boolean
  error?: string | null
  query?: string
}) {
  const itemRefs = useRef<Array<HTMLButtonElement | null>>([])

  // 键盘上下切换高亮项时，自动将当前项滚动到可视区域内
  useEffect(() => {
    const el = itemRefs.current[activeIndex]
    if (el) {
      el.scrollIntoView({ block: 'nearest' })
    }
  }, [activeIndex, candidates.length])

  return (
    <div className="slash-menu" role="listbox">
      <div className="slash-menu-head">
        {loading
          ? '正在加载技能…'
          : error
            ? '技能加载失败'
            : `技能（↑↓ 选择 · Enter 确认 · Esc 关闭）${candidates.length > 0 ? ` · ${candidates.length}` : ''}`}
      </div>
      {error && <div className="slash-menu-empty">{error}</div>}
      {!error && loading && candidates.length === 0 && (
        <div className="slash-menu-empty">正在扫描可用技能…</div>
      )}
      {!error && !loading && candidates.length === 0 && (
        <div className="slash-menu-empty">
          {query ? `未找到匹配「/${query}」的技能` : '暂无可用技能（可在 设置 → 技能 中查看或启用）'}
        </div>
      )}
      {candidates.length > 0 && (
        <div className="slash-menu-list">
          {candidates.map((s, i) => (
            <button
              key={s.name}
              ref={el => {
                itemRefs.current[i] = el
              }}
              type="button"
              role="option"
              aria-selected={i === activeIndex}
              className={`slash-item ${i === activeIndex ? 'active' : ''}`}
              onMouseDown={e => {
                e.preventDefault()
                onPick(s)
              }}
            >
              <span className="slash-item-icon">
                <IconSkill size={14} />
              </span>
              <span className="slash-item-main">
                <span className="slash-item-name">/{s.name}</span>
                <span className="slash-item-desc">{s.whenToUse || s.description || '（无描述）'}</span>
              </span>
            </button>
          ))}
        </div>
      )}
    </div>
  )
}
