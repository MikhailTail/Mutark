/**
 * TurnChangeSummary —— 本轮改动摘要条，参照 cc-haha CurrentTurnChangeCard
 *
 * 40px 行：文件图标 + "N 个文件已更改" + `+X −Y` + 撤销按钮 + 展开 chevron
 * 展开后列出每个被修改的文件（来自本轮 Edit/Write 工具调用）。
 */

import { useMemo, useState } from 'react'
import type { ChatItem } from '../../stores/sessionStore'
import { diffCountsFor } from './toolPresentation'
import { DiffViewer } from './DiffViewer'
import { extractOldNew } from './toolPresentation'
import { IconFileDiff } from '../../components/icons'

interface FileChangeHunk {
  oldString: string
  newString: string
  additions: number
  deletions: number
  isWrite: boolean
}

interface ChangedFile {
  path: string
  additions: number
  deletions: number
  hunks: FileChangeHunk[]
}

/** 从本轮工具调用汇总被改动的文件（保留同一文件的全部编辑 hunk，避免汇总与展开 diff 不一致） */
export function collectChanges(items: ChatItem[]): { files: ChangedFile[]; additions: number; deletions: number } {
  const byPath = new Map<string, ChangedFile>()
  let additions = 0
  let deletions = 0
  for (const it of items) {
    if (it.kind !== 'tool_call') continue
    const name = it.toolName ?? ''
    if (name !== 'Edit' && name !== 'MultiEdit' && name !== 'Write') continue
    if (it.result?.isError) continue
    const input = it.input ?? {}
    const path = String(input.path ?? input.file_path ?? '')
    if (!path) continue
    const counts = diffCountsFor(name, input)
    if (!counts) continue
    const { oldString, newString } = extractOldNew(input)
    const writeContent = typeof input.content === 'string' ? input.content : ''
    const isWrite = name === 'Write'
    const hunk: FileChangeHunk = {
      oldString,
      newString: isWrite ? writeContent : newString,
      additions: counts.additions,
      deletions: counts.deletions,
      isWrite,
    }
    const existing = byPath.get(path)
    if (existing) {
      existing.additions += counts.additions
      existing.deletions += counts.deletions
      existing.hunks.push(hunk)
    } else {
      byPath.set(path, {
        path,
        additions: counts.additions,
        deletions: counts.deletions,
        hunks: [hunk],
      })
    }
    additions += counts.additions
    deletions += counts.deletions
  }
  return { files: [...byPath.values()], additions, deletions }
}

export function TurnChangeSummary({ items, onUndo }: { items: ChatItem[]; onUndo?: () => void }) {
  const [expanded, setExpanded] = useState(false)
  const [openPath, setOpenPath] = useState<string | null>(null)
  const [openHunks, setOpenHunks] = useState<Set<string>>(() => new Set())
  const { files, additions, deletions } = useMemo(() => collectChanges(items), [items])

  const toggleHunk = (key: string) => {
    setOpenHunks(prev => {
      const next = new Set(prev)
      if (next.has(key)) next.delete(key)
      else next.add(key)
      return next
    })
  }

  if (files.length === 0) return null

  return (
    <section className="turn-change-card" aria-label={`${files.length} 个文件已更改`}>
      <div className="tcc-row">
        <button
          type="button"
          className="tcc-head"
          onClick={() => setExpanded(v => !v)}
          aria-expanded={expanded}
        >
          <span className="tcc-icon" aria-hidden="true">
            <IconFileDiff size={15} />
          </span>
          <span className="tcc-title">{files.length} 个文件已更改</span>
          <span className="tcc-stat">
            <span className="diff-add">+{additions}</span>
            <span className="diff-del">−{deletions}</span>
          </span>
        </button>
        {onUndo && (
          <button type="button" className="tcc-undo" onClick={onUndo} title="撤销本轮改动">
            ↺ 撤销当前轮次
          </button>
        )}
        <span className={`tool-chevron ${expanded ? 'open' : ''}`}>›</span>
      </div>

      {expanded && (
        <div className="tcc-files">
          {files.map(f => {
            const isOpen = openPath === f.path
            const slash = Math.max(f.path.lastIndexOf('/'), f.path.lastIndexOf('\\'))
            const dir = slash >= 0 ? f.path.slice(0, slash + 1) : ''
            const file = slash >= 0 ? f.path.slice(slash + 1) : f.path
            return (
              <div key={f.path} className="tcc-file">
                <button
                  type="button"
                  className="tcc-file-row"
                  onClick={() => setOpenPath(isOpen ? null : f.path)}
                >
                  <span className="tcc-file-path">
                    {dir && <span className="diff-dir">{dir}</span>}
                    <span className="diff-filename">{file}</span>
                  </span>
                  <span className="tcc-stat">
                    <span className="diff-add">+{f.additions}</span>
                    <span className="diff-del">−{f.deletions}</span>
                  </span>
                  <span className={`tool-chevron ${isOpen ? 'open' : ''}`}>›</span>
                </button>
                {isOpen && (
                  <div className="tcc-file-diff" style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                    {f.hunks.length === 1 ? (
                      <DiffViewer
                        filePath={f.path}
                        oldString={f.hunks[0]!.oldString}
                        newString={f.hunks[0]!.newString}
                      />
                    ) : (
                      f.hunks.map((hunk, idx) => {
                        const hunkKey = `${f.path}::${idx}`
                        const hunkOpen = openHunks.has(hunkKey)
                        return (
                          <div key={hunkKey} className="tcc-hunk">
                            <button
                              type="button"
                              className="tcc-hunk-row"
                              aria-expanded={hunkOpen}
                              onClick={() => toggleHunk(hunkKey)}
                            >
                              <span className="tcc-hunk-label">
                                第 {idx + 1} / {f.hunks.length} 处改动
                              </span>
                              <span className="tcc-stat">
                                <span className="diff-add">+{hunk.additions}</span>
                                <span className="diff-del">−{hunk.deletions}</span>
                              </span>
                              <span className={`tool-chevron ${hunkOpen ? 'open' : ''}`}>›</span>
                            </button>
                            {hunkOpen && (
                              <DiffViewer
                                filePath={f.path}
                                oldString={hunk.oldString}
                                newString={hunk.newString}
                              />
                            )}
                          </div>
                        )
                      })
                    )}
                  </div>
                )}
              </div>
            )
          })}
        </div>
      )}
    </section>
  )
}
