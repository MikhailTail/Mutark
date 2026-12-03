/**
 * ToolCallRow —— 工具调用行，参照 cc-haha src/components/chat/ToolCallBlock.tsx
 *
 * 结构：左侧状态节点 → 动词 + 目标 → 右侧 +N −N / 耗时 → 展开 chevron
 * 展开后：Edit/Write 显示 DiffViewer；Grep/Glob 显示 file:line 列表；
 *         Read/Bash 等显示纯文本输出。
 */

import { useState, type ReactNode } from 'react'
import type { ChatItem } from '../../stores/sessionStore'
import {
  toolVerb,
  hasToolVerb,
  toolTarget,
  diffCountsFor,
  extractOldNew,
  parseSearchResult,
  countReadLines,
} from './toolPresentation'
import { DiffViewer } from './DiffViewer'

const STATUS_ICON: Record<string, string> = {
  running: '◐',
  ok: '✓',
  error: '✕',
  cancelled: '✕',
}

export function ToolCallRow({ item }: { item: ChatItem }) {
  const [expanded, setExpanded] = useState(false)
  const name = item.toolName ?? ''
  const input = item.input ?? {}
  const result = item.result

  const status: 'running' | 'ok' | 'error' | 'cancelled' = !result
    ? 'running'
    : result.cancelled
      ? 'cancelled'
      : result.isError
        ? 'error'
        : 'ok'

  const verb = toolVerb(name)
  const target = toolTarget(name, input)
  const showVerb = hasToolVerb(name)
  const diff = diffCountsFor(name, input)

  // 是否可展开
  const expandable =
    name === 'Edit' || name === 'MultiEdit' || name === 'Write'
      ? true
      : Boolean(result && result.content.trim())

  // 右侧摘要
  let summary: ReactNode = null
  if (diff) {
    summary = (
      <span className="tool-stat">
        <span className="diff-add">+{diff.additions}</span>
        <span className="diff-del">−{diff.deletions}</span>
      </span>
    )
  } else if (name === 'Read' && result && !result.isError) {
    summary = <span className="tool-meta">{countReadLines(result.content)} 行</span>
  }

  return (
    <div className={`tool-row tool-${status}`} data-status={status}>
      <button
        type="button"
        className="tool-head"
        title={`${name}${target ? ' · ' + target : ''}`}
        onClick={() => expandable && setExpanded(v => !v)}
        disabled={!expandable}
      >
        <span className={`tool-node tool-node-${status}`}>{STATUS_ICON[status]}</span>
        <span className="tool-label">
          {showVerb ? (
            <>
              <span className="tool-verb">{verb}</span>
              {target && <span className="tool-target">{target}</span>}
            </>
          ) : (
            <span className="tool-name">{name}</span>
          )}
          {!showVerb && target && <span className="tool-target">{target}</span>}
        </span>
        <span className="tool-spacer" />
        {summary}
        {expandable && <span className={`tool-chevron ${expanded ? 'open' : ''}`}>›</span>}
      </button>

      {expanded && (
        <div className="tool-details">
          {name === 'Edit' || name === 'MultiEdit' ? (
            <DiffViewer
              filePath={String(input.path ?? input.file_path ?? '')}
              oldString={extractOldNew(input).oldString}
              newString={extractOldNew(input).newString}
            />
          ) : name === 'Write' ? (
            <DiffViewer
              filePath={String(input.path ?? input.file_path ?? '')}
              oldString=""
              newString={String(input.content ?? '')}
            />
          ) : name === 'Grep' || name === 'Glob' ? (
            <SearchResultView content={result?.content ?? ''} />
          ) : name === 'Bash' || name === 'PowerShell' ? (
            <pre className="tool-output terminal">{result?.content ?? ''}</pre>
          ) : (
            <pre className={`tool-output ${result?.isError ? 'err' : ''}`}>{result?.content ?? ''}</pre>
          )}
        </div>
      )}
    </div>
  )
}

function SearchResultView({ content }: { content: string }) {
  const rows = parseSearchResult(content)
  if (!rows) return <pre className="tool-output">{content}</pre>
  if (rows.length === 0) return <div className="tool-empty">无匹配</div>
  return (
    <div className="search-rows">
      {rows.map((r, i) => (
        <div key={i} className="search-row">
          <span className="search-file">{r.file}</span>
          {r.line != null && <span className="search-line">:{r.line}</span>}
          {r.code != null && r.code !== '' && <span className="search-code">{r.code}</span>}
        </div>
      ))}
    </div>
  )
}
