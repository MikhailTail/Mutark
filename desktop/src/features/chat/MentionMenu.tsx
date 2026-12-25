/**
 * MentionMenu —— 输入框 "@" 上下文与技能引用面板（对齐 Antigravity）
 *
 * 在任意位置输入 "@" 即可引用：
 *   1. 技能（独立技能与插件提供技能，清晰区分来源，后端自动注入 SKILL.md）
 *   2. 项目文件（工作区实时模糊搜索，后端安全校验并注入只读代码片段）
 *   3. 子代理 / Swarm 成员（显式指定偏好角色或点名 Swarm 成员）
 */

import { useEffect, useRef } from 'react'
import { FileIcon, IconFolder, IconSkill, IconUsers } from '../../components/icons'
import type { MentionEntry } from './composerCommands'

function mentionIcon(entry: MentionEntry) {
  if (entry.kind === 'skill') return <IconSkill size={14} />
  if (entry.kind === 'agent') return <IconUsers size={14} />
  if (entry.badge === '目录') return <IconFolder size={14} />
  return <FileIcon ext={entry.fileExt ?? ''} size={14} />
}

export function MentionMenu({
  entries,
  activeIndex,
  onPick,
  loadingFiles,
  query,
}: {
  entries: MentionEntry[]
  activeIndex: number
  onPick: (entry: MentionEntry) => void
  loadingFiles?: boolean
  query: string
}) {
  const itemRefs = useRef<Array<HTMLButtonElement | null>>([])

  useEffect(() => {
    const el = itemRefs.current[activeIndex]
    if (el) el.scrollIntoView({ block: 'nearest' })
  }, [activeIndex, entries.length])

  const skills = entries.filter(e => e.kind === 'skill')
  const files = entries.filter(e => e.kind === 'file')
  const agents = entries.filter(e => e.kind === 'agent')

  let flatIdx = -1
  const renderEntry = (entry: MentionEntry) => {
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
        <span className="slash-item-icon">{mentionIcon(entry)}</span>
        <span className="slash-item-main">
          <span className="slash-item-top">
            <span className="slash-item-name">{entry.label}</span>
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
      className="slash-menu mention-menu"
      role="listbox"
      aria-label="@ 上下文引用菜单"
      onMouseDown={e => e.preventDefault()}
    >
      <div className="slash-menu-head">
        <span>@ 引用上下文 · 技能 / 文件 / 子代理</span>
        <span className="slash-menu-kbd">{loadingFiles ? '检索文件中…' : '↑↓ 选择 · Enter 插入'}</span>
      </div>

      {entries.length === 0 ? (
        <div className="slash-menu-empty">
          {loadingFiles ? '正在搜索工作区文件…' : `未找到匹配「@${query}」的技能、文件或成员`}
        </div>
      ) : (
        <div className="slash-menu-list">
          {skills.length > 0 && (
            <>
              <div className="slash-section-label">技能（独立技能 & 插件技能）</div>
              {skills.map(renderEntry)}
            </>
          )}
          {files.length > 0 && (
            <>
              <div className="slash-section-label">项目文件</div>
              {files.map(renderEntry)}
            </>
          )}
          {agents.length > 0 && (
            <>
              <div className="slash-section-label">子代理 / 协作角色</div>
              {agents.map(renderEntry)}
            </>
          )}
        </div>
      )}
    </div>
  )
}
