/**
 * DiffViewer —— 文件改动块，参照 cc-haha src/components/chat/DiffViewer.tsx
 *
 * 视觉：
 *   - 32px 头部：文件图标 + 路径（目录可截断、文件名不截断）+ `+N −N` + 复制按钮
 *   - 头部下方：统一 diff（unified），带旧/新行号 gutter，增行绿底、删行红底
 *   - 行数较多时自动折叠未改动的上下文行（保留改动前后 3 行），生成可点击展开的
 *     `@@ -old +new @@` 折叠条；新建长文件（纯新增 > 40 行）默认折叠尾部超出部分。
 *
 * 用简单的 LCS 算法生成行级 diff，纯 CSS 渲染（不依赖 react-diff-viewer）。
 */

import { useMemo, useState } from 'react'
import { countDiffLines, splitPath } from './toolPresentation'
import { copyText } from '../../utils/clipboard'
import { IconFileDiff } from '../../components/icons'

interface DiffViewerProps {
  filePath: string
  oldString: string
  newString: string
}

type DiffRow =
  | { kind: 'context'; oldNo: number; newNo: number; text: string }
  | { kind: 'add'; newNo: number; text: string }
  | { kind: 'del'; oldNo: number; text: string }

type DisplayEntry =
  | { type: 'row'; row: DiffRow; key: string }
  | {
      type: 'fold'
      key: string
      label: string
      hiddenCount: number
      rows: DiffRow[]
    }

/** 改动前后保留的未改动上下文行数 */
const CONTEXT_LINES = 3
/** 至少隐藏多少行才渲染折叠条（避免只折叠 1-2 行显得零碎） */
const MIN_FOLD_LINES = 3
/** 纯新增文件（无旧内容）默认展开的总行数阈值，超过时保留首尾并折叠中间 */
const NEW_FILE_FOLD_THRESHOLD = 18
const NEW_FILE_HEAD_LINES = 8
const NEW_FILE_TAIL_LINES = 5
/** 连续纯新增/纯删除块超过该行数时，保留首尾并折叠中间 */
const LARGE_RUN_FOLD_THRESHOLD = 16
const LARGE_RUN_HEAD_LINES = 6
const LARGE_RUN_TAIL_LINES = 4

function foldLongChangeRuns(entries: DisplayEntry[]): DisplayEntry[] {
  const out: DisplayEntry[] = []
  let i = 0
  while (i < entries.length) {
    const cur = entries[i]!
    if (cur.type !== 'row' || cur.row.kind === 'context') {
      out.push(cur)
      i++
      continue
    }
    const kind = cur.row.kind
    let j = i + 1
    while (j < entries.length) {
      const e = entries[j]!
      if (e.type !== 'row' || e.row.kind !== kind) break
      j++
    }
    const runLen = j - i
    if (runLen > LARGE_RUN_FOLD_THRESHOLD) {
      const runRows = entries.slice(i, j).map(e => (e as Extract<DisplayEntry, { type: 'row' }>).row)
      const head = runRows.slice(0, LARGE_RUN_HEAD_LINES)
      const mid = runRows.slice(LARGE_RUN_HEAD_LINES, runRows.length - LARGE_RUN_TAIL_LINES)
      const tail = runRows.slice(runRows.length - LARGE_RUN_TAIL_LINES)
      head.forEach((row, idx) => out.push({ type: 'row', row, key: `r-${i + idx}` }))
      if (mid.length >= MIN_FOLD_LINES) {
        const firstMid = mid[0]!
        const label = firstMid.kind === 'add'
          ? `@@ +${firstMid.newNo},${mid.length} @@`
          : `@@ -${(firstMid as Extract<DiffRow, { kind: 'del' }>).oldNo},${mid.length} @@`
        out.push({
          type: 'fold',
          key: `fold-run-${kind}-${i}`,
          label,
          hiddenCount: mid.length,
          rows: mid,
        })
      } else {
        mid.forEach((row, idx) => out.push({ type: 'row', row, key: `r-${i + LARGE_RUN_HEAD_LINES + idx}` }))
      }
      tail.forEach((row, idx) => out.push({ type: 'row', row, key: `r-${j - LARGE_RUN_TAIL_LINES + idx}` }))
    } else {
      for (let k = i; k < j; k++) out.push(entries[k]!)
    }
    i = j
  }
  return out
}

/** 行级 LCS diff */
function computeDiff(oldStr: string, newStr: string): DiffRow[] {
  const a = oldStr.length === 0 ? [] : oldStr.split('\n')
  const b = newStr.split('\n')
  const n = a.length
  const m = b.length
  const dp: number[][] = Array.from({ length: n + 1 }, () => new Array(m + 1).fill(0))
  for (let i = n - 1; i >= 0; i--) {
    for (let j = m - 1; j >= 0; j--) {
      dp[i]![j] = a[i] === b[j] ? dp[i + 1]![j + 1]! + 1 : Math.max(dp[i + 1]![j]!, dp[i]![j + 1]!)
    }
  }
  const rows: DiffRow[] = []
  let i = 0
  let j = 0
  while (i < n && j < m) {
    if (a[i] === b[j]) {
      rows.push({ kind: 'context', oldNo: i + 1, newNo: j + 1, text: a[i]! })
      i++
      j++
    } else if (dp[i + 1]![j]! >= dp[i]![j + 1]!) {
      rows.push({ kind: 'del', oldNo: i + 1, text: a[i]! })
      i++
    } else {
      rows.push({ kind: 'add', newNo: j + 1, text: b[j]! })
      j++
    }
  }
  while (i < n) rows.push({ kind: 'del', oldNo: i + 1, text: a[i++]! })
  while (j < m) rows.push({ kind: 'add', newNo: j + 1, text: b[j++]! })
  return rows
}

/** 生成 hunk 折叠条（展开/折叠长上下文） */
function buildEntries(rows: DiffRow[], hasOld: boolean): DisplayEntry[] {
  if (rows.length === 0) return []

  // 新建长文件（全为新增行）：保留首尾，折叠中间
  if (!hasOld && rows.length > NEW_FILE_FOLD_THRESHOLD) {
    const head = rows.slice(0, NEW_FILE_HEAD_LINES)
    const mid = rows.slice(NEW_FILE_HEAD_LINES, rows.length - NEW_FILE_TAIL_LINES)
    const tail = rows.slice(rows.length - NEW_FILE_TAIL_LINES)
    const startNo = mid[0]?.kind === 'add' ? mid[0].newNo : NEW_FILE_HEAD_LINES + 1
    return [
      ...head.map((row, idx): DisplayEntry => ({ type: 'row', row, key: `r-${idx}` })),
      {
        type: 'fold',
        key: 'fold-mid',
        label: `@@ +${startNo},${mid.length} @@`,
        hiddenCount: mid.length,
        rows: mid,
      },
      ...tail.map((row, idx): DisplayEntry => ({ type: 'row', row, key: `r-tail-${idx}` })),
    ]
  }

  // 标记需要保持可见的行（改动行及其前后 CONTEXT_LINES 行）
  const keep = new Array<boolean>(rows.length).fill(false)
  let hasChange = false
  for (let i = 0; i < rows.length; i++) {
    if (rows[i]!.kind !== 'context') {
      hasChange = true
      const from = Math.max(0, i - CONTEXT_LINES)
      const to = Math.min(rows.length - 1, i + CONTEXT_LINES)
      for (let k = from; k <= to; k++) keep[k] = true
    }
  }

  // 全是上下文行（无改动）：超过 12 行时折叠尾部
  if (!hasChange) {
    if (rows.length <= CONTEXT_LINES * 2 + MIN_FOLD_LINES) {
      return rows.map((row, idx): DisplayEntry => ({ type: 'row', row, key: `r-${idx}` }))
    }
    const head = rows.slice(0, CONTEXT_LINES * 2)
    const tail = rows.slice(CONTEXT_LINES * 2)
    const first = tail[0] as Extract<DiffRow, { kind: 'context' }>
    return [
      ...head.map((row, idx): DisplayEntry => ({ type: 'row', row, key: `r-${idx}` })),
      {
        type: 'fold',
        key: 'fold-ctx-0',
        label: `@@ -${first.oldNo},${tail.length} +${first.newNo},${tail.length} @@`,
        hiddenCount: tail.length,
        rows: tail,
      },
    ]
  }

  const out: DisplayEntry[] = []
  let i = 0
  while (i < rows.length) {
    if (keep[i]) {
      out.push({ type: 'row', row: rows[i]!, key: `r-${i}` })
      i++
      continue
    }
    const start = i
    while (i < rows.length && !keep[i]) i++
    const hidden = rows.slice(start, i)
    if (hidden.length < MIN_FOLD_LINES) {
      for (let k = start; k < i; k++) {
        out.push({ type: 'row', row: rows[k]!, key: `r-${k}` })
      }
    } else {
      const first = hidden[0] as Extract<DiffRow, { kind: 'context' }>
      out.push({
        type: 'fold',
        key: `fold-${start}`,
        label: `@@ -${first.oldNo},${hidden.length} +${first.newNo},${hidden.length} @@`,
        hiddenCount: hidden.length,
        rows: hidden,
      })
    }
  }
  return foldLongChangeRuns(out)
}

function FoldIcon() {
  return (
    <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M8 2v4M8 10v4M5.8 4.2L8 2l2.2 2.2M5.8 11.8L8 14l2.2-2.2" />
      <path d="M2.5 8h11" strokeDasharray="1.5 2" />
    </svg>
  )
}

function renderDiffLine(r: DiffRow, key: string) {
  return (
    <div key={key} className={`diff-line diff-${r.kind}`}>
      <span className="diff-gutter old">{r.kind === 'add' ? '' : r.oldNo}</span>
      <span className="diff-gutter new">{r.kind === 'del' ? '' : r.newNo}</span>
      <span className="diff-marker">{r.kind === 'add' ? '+' : r.kind === 'del' ? '−' : ' '}</span>
      <span className="diff-code">{r.text || ' '}</span>
    </div>
  )
}

export function DiffViewer({ filePath, oldString, newString }: DiffViewerProps) {
  const { dir, file } = splitPath(filePath)
  const { additions, deletions } = countDiffLines(oldString, newString)
  const rows = useMemo(() => computeDiff(oldString, newString), [oldString, newString])
  const entries = useMemo(() => buildEntries(rows, oldString.length > 0), [rows, oldString.length])
  const [expandedFolds, setExpandedFolds] = useState<Set<string>>(() => new Set())
  const [copied, setCopied] = useState(false)

  const toggleFold = (key: string) => {
    setExpandedFolds(prev => {
      const next = new Set(prev)
      if (next.has(key)) next.delete(key)
      else next.add(key)
      return next
    })
  }

  const copyPath = () => {
    void copyText(filePath).then(ok => {
      if (!ok) return
      setCopied(true)
      setTimeout(() => setCopied(false), 1200)
    })
  }

  return (
    <div className="diff-block">
      <div className="diff-head">
        <span className="diff-file-icon" aria-hidden="true">
          <IconFileDiff size={14} />
        </span>
        <span className="diff-path" title={filePath}>
          {dir && <span className="diff-dir">{dir}</span>}
          <span className="diff-filename">{file}</span>
        </span>
        <span className="diff-stat">
          <span className="diff-add">+{additions}</span>
          <span className="diff-del">−{deletions}</span>
        </span>
        <button className="diff-copy" onClick={copyPath}>
          {copied ? '✓ 已复制' : '复制路径'}
        </button>
      </div>
      <div className="diff-body">
        {entries.map(entry => {
          if (entry.type === 'row') return renderDiffLine(entry.row, entry.key)
          if (expandedFolds.has(entry.key)) {
            return entry.rows.map((r, i) => renderDiffLine(r, `${entry.key}-${i}`))
          }
          return (
            <button
              key={entry.key}
              type="button"
              className="diff-fold"
              onClick={() => toggleFold(entry.key)}
              title={`点击展开隐藏的 ${entry.hiddenCount} 行`}
            >
              <span className="diff-fold-icon">
                <FoldIcon />
              </span>
              <span className="diff-fold-label">{entry.label}</span>
              <span className="diff-fold-hint">展开 {entry.hiddenCount} 行</span>
            </button>
          )
        })}
      </div>
    </div>
  )
}
