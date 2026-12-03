/**
 * DiffViewer —— 文件改动块，参照 cc-haha src/components/chat/DiffViewer.tsx
 *
 * 视觉：
 *   - 32px 头部：文件图标 + 路径（目录可截断、文件名不截断）+ `+N −N` + 复制按钮
 *   - 头部下方：统一 diff（unified），带旧/新行号 gutter，增行绿底、删行红底
 *
 * 用简单的 LCS 算法生成行级 diff，纯 CSS 渲染（不依赖 react-diff-viewer）。
 */

import { useMemo, useState } from 'react'
import { countDiffLines, splitPath } from './toolPresentation'

interface DiffViewerProps {
  filePath: string
  oldString: string
  newString: string
}

type DiffRow =
  | { kind: 'context'; oldNo: number; newNo: number; text: string }
  | { kind: 'add'; newNo: number; text: string }
  | { kind: 'del'; oldNo: number; text: string }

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

export function DiffViewer({ filePath, oldString, newString }: DiffViewerProps) {
  const { dir, file } = splitPath(filePath)
  const { additions, deletions } = countDiffLines(oldString, newString)
  const rows = useMemo(() => computeDiff(oldString, newString), [oldString, newString])
  const [copied, setCopied] = useState(false)

  const copyPath = () => {
    void navigator.clipboard?.writeText(filePath).then(() => {
      setCopied(true)
      setTimeout(() => setCopied(false), 1200)
    })
  }

  return (
    <div className="diff-block">
      <div className="diff-head">
        <span className="diff-file-icon">▤</span>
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
        {rows.map((r, idx) => (
          <div key={idx} className={`diff-line diff-${r.kind}`}>
            <span className="diff-gutter old">{r.kind === 'add' ? '' : r.oldNo}</span>
            <span className="diff-gutter new">{r.kind === 'del' ? '' : r.newNo}</span>
            <span className="diff-marker">{r.kind === 'add' ? '+' : r.kind === 'del' ? '−' : ' '}</span>
            <span className="diff-code">{r.text || ' '}</span>
          </div>
        ))}
      </div>
    </div>
  )
}
