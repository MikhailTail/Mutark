/**
 * SlashMenu —— 输入框 "/" 斜杠命令面板（对齐 Antigravity）
 *
 * 严格区分两大分区：
 *   1. 内置命令（/swarm /plan /compact /clear /agents）— 会话模式与动作控制
 *   2. 工作流技能（userInvocable 技能）— 明确标注独立「项目/用户技能」与「插件 · <name>」来源
 */

import { useEffect, useRef } from 'react'
import { IconBolt, IconChat, IconPlay, IconSkill, IconSwarm, IconUsers } from '../../components/icons'
import type { SlashEntry } from './composerCommands'

function commandIcon(entry: SlashEntry) {
  if (entry.category === 'workflow') return <IconSkill size={14} />
  switch (entry.name) {
    case 'swarm':
      return <IconSwarm size={14} />
    case 'plan':
      return <IconPlay size={14} />
    case 'compact':
      return <IconBolt size={14} />
    case 'agents':
      return <IconUsers size={14} />
    default:
      return <IconChat size={14} />
  }
}

export function SlashMenu({
  entries,
  activeIndex,
  onPick,
  loading,
  error,
  query,
}: {
  entries: SlashEntry[]
  activeIndex: number
  onPick: (entry: SlashEntry) => void
  loading?: boolean
  error?: string | null
  query?: string
}) {
  const itemRefs = useRef<Array<HTMLButtonElement | null>>([])

  useEffect(() => {
    const el = itemRefs.current[activeIndex]
    if (el) el.scrollIntoView({ block: 'nearest' })
  }, [activeIndex, entries.length])

  const builtins = entries.filter(e => e.category === 'builtin')
  const workflows = entries.filter(e => e.category === 'workflow')

  let flatIdx = -1
  const renderEntry = (entry: SlashEntry) => {
    flatIdx += 1
    const idx = flatIdx
    return (
      <button
        key={entry.id}
        ref={el => {
          itemRefs.current[idx] = el
        }}
        type="button"
        role="option"
        aria-selected={idx === activeIndex}
        className={`slash-item ${idx === activeIndex ? 'active' : ''}`}
        onMouseDown={e => {
          e.preventDefault()
          onPick(entry)
        }}
      >
        <span className="slash-item-icon">{commandIcon(entry)}</span>
        <span className="slash-item-main">
          <span className="slash-item-top">
            <span className="slash-item-name">/{entry.name}</span>
            {entry.hint && <span className="slash-item-hint">{entry.hint.replace(`/${entry.name}`, '').trim()}</span>}
            {entry.badge && (
              <span className={`slash-item-badge tone-${entry.badgeTone ?? 'neutral'}`}>{entry.badge}</span>
            )}
          </span>
          <span className="slash-item-desc">{entry.description}</span>
        </span>
      </button>
    )
  }

  return (
    <div
      className="slash-menu"
      role="listbox"
      aria-label="斜杠命令菜单"
      onMouseDown={e => e.preventDefault()}
    >
      <div className="slash-menu-head">
        <span>/ 斜杠命令 · 模式与工作流</span>
        <span className="slash-menu-kbd">↑↓ 选择 · Enter 确认 · 输入 @ 引用文件或技能</span>
      </div>

      {error && <div className="slash-menu-empty">{error}</div>}
      {!error && entries.length === 0 && (
        <div className="slash-menu-empty">
          {loading ? '正在加载工作流技能…' : `未找到匹配「/${query ?? ''}」的命令或工作流`}
        </div>
      )}

      {entries.length > 0 && (
        <div className="slash-menu-list">
          {builtins.length > 0 && (
            <>
              <div className="slash-section-label">内置命令</div>
              {builtins.map(renderEntry)}
            </>
          )}
          {workflows.length > 0 && (
            <>
              <div className="slash-section-label">工作流技能（也可用 @ 随时引用）</div>
              {workflows.map(renderEntry)}
            </>
          )}
        </div>
      )}
    </div>
  )
}
