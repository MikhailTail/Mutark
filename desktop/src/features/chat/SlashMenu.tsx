/**
 * SlashMenu —— 输入框 "/" 斜杠命令面板（悬浮在输入框上方）
 *
 * 候选来自已启用且 userInvocable 的技能。键盘上下/Enter/Tab 选择，Esc 关闭。
 * 选中后回填 "/名称 " 到输入框，不自动发送（由后端解析展开）。
 */

import type { SkillItem } from '../../api/client'
import { IconSkill } from '../../components/icons'

export function SlashMenu({
  candidates,
  activeIndex,
  onPick,
}: {
  candidates: SkillItem[]
  activeIndex: number
  onPick: (item: SkillItem) => void
}) {
  if (candidates.length === 0) return null
  return (
    <div className="slash-menu" role="listbox">
      <div className="slash-menu-head">技能（↑↓ 选择 · Enter 确认 · Esc 关闭）</div>
      <div className="slash-menu-list">
        {candidates.map((s, i) => (
          <button
            key={s.name}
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
    </div>
  )
}
