/**
 * 「撤销到此处」确认弹窗（对齐 Antigravity Undo to here 体验）
 *
 * 展示即将回退的轮次数、将回填到输入框的原消息摘要，以及经 Write/Edit 捕获的可恢复/删除文件清单，
 * 允许用户自由选择「回退对话 + 撤销文件改动」或「仅回退对话，保留文件改动」。
 */

import { useEffect, useState } from 'react'
import { IconUndo } from '../../components/icons'
import type { RevertPreviewResult } from '../../api/client'

export interface RevertConfirmDialogProps {
  open: boolean
  loading: boolean
  busy: boolean
  error: string | null
  preview: RevertPreviewResult | null
  fallbackText: string
  onCancel: () => void
  onConfirm: (restoreFiles: boolean) => void
}

function splitFilePath(fullPath: string): { dir: string; name: string } {
  const idx = Math.max(fullPath.lastIndexOf('/'), fullPath.lastIndexOf('\\'))
  if (idx < 0) return { dir: '', name: fullPath }
  return { dir: fullPath.slice(0, idx + 1), name: fullPath.slice(idx + 1) }
}

export function RevertConfirmDialog({
  open,
  loading,
  busy,
  error,
  preview,
  fallbackText,
  onCancel,
  onConfirm,
}: RevertConfirmDialogProps) {
  const [restoreFiles, setRestoreFiles] = useState(true)

  useEffect(() => {
    if (open) setRestoreFiles(true)
  }, [open, preview?.userIndex])

  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !busy) onCancel()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open, busy, onCancel])

  if (!open) return null

  const textPreview = (preview?.targetText ?? fallbackText).trim()
  const files = preview?.files ?? []
  const canRestoreCount = files.filter(f => f.canRestore).length

  return (
    <div
      className="revert-overlay"
      role="dialog"
      aria-modal="true"
      aria-labelledby="revert-dialog-title"
      onMouseDown={e => {
        if (e.target === e.currentTarget && !busy) onCancel()
      }}
    >
      <div className="revert-dialog">
        <div className="revert-head">
          <div className="revert-title-wrap">
            <span className="revert-title-icon" aria-hidden="true">
              <IconUndo size={16} />
            </span>
            <div>
              <h3 id="revert-dialog-title" className="revert-title">撤销到此处</h3>
              <p className="revert-sub">
                回退对话历史至本条消息发送之前，并将原消息内容放回输入框以便修改重发。
              </p>
            </div>
          </div>
          <button
            type="button"
            className="revert-close"
            disabled={busy}
            onClick={onCancel}
            aria-label="关闭"
          >
            ✕
          </button>
        </div>

        <div className="revert-body">
          {textPreview && (
            <div className="revert-quote" title={textPreview}>
              <div className="revert-quote-label">将回填到输入框的消息</div>
              <div className="revert-quote-text">
                {textPreview.length > 220 ? `${textPreview.slice(0, 220)}…` : textPreview}
              </div>
            </div>
          )}

          {loading ? (
            <div className="revert-loading">正在检查后续轮次的文件改动快照...</div>
          ) : error ? (
            <div className="revert-error">{error}</div>
          ) : preview ? (
            <>
              <div className="revert-summary">
                将清除包含本条在内的 <strong>{preview.removedTurns}</strong> 轮对话记录（此操作不可恢复）。
              </div>

              {files.length > 0 ? (
                <div className="revert-files-box">
                  <label className="revert-check-row">
                    <input
                      type="checkbox"
                      checked={restoreFiles}
                      disabled={busy || canRestoreCount === 0}
                      onChange={e => setRestoreFiles(e.target.checked)}
                    />
                    <span>
                      同时撤销后续轮次的 <strong>{files.length}</strong> 个文件改动
                    </span>
                  </label>

                  <div className={`revert-file-list ${restoreFiles ? '' : 'muted'}`}>
                    {files.map(f => {
                      const { dir, name } = splitFilePath(f.path)
                      return (
                        <div key={f.path} className="revert-file-item" title={f.path}>
                          <span className={`revert-file-badge ${f.action}`}>
                            {f.action === 'delete' ? '删除新建' : '恢复原貌'}
                          </span>
                          <span className="revert-file-path">
                            {dir && <span className="revert-file-dir">{dir}</span>}
                            <span className="revert-file-name">{name}</span>
                          </span>
                          {!f.canRestore && <span className="revert-file-warn">快照缺失</span>}
                        </div>
                      )
                    })}
                  </div>
                </div>
              ) : (
                <div className="revert-note">
                  未检测到后续轮次经 Write/Edit 记录的文件改动快照，将仅回退对话历史。
                </div>
              )}

              {preview.hasBashAfter && (
                <div className="revert-warn-note">
                  提示：本条消息之后执行过 Bash 命令。撤销操作仅能自动还原经 Write/Edit 修改的文件，终端命令产生的外部副作用需自行确认。
                </div>
              )}
            </>
          ) : null}
        </div>

        <div className="revert-foot">
          <button
            type="button"
            className="revert-btn"
            disabled={busy}
            onClick={onCancel}
          >
            取消
          </button>
          <button
            type="button"
            className="revert-btn primary"
            disabled={loading || busy || Boolean(error && !preview)}
            onClick={() => onConfirm(files.length > 0 && restoreFiles)}
          >
            {busy ? '正在撤销...' : files.length > 0 && restoreFiles ? '撤销对话并恢复文件' : '仅撤销对话'}
          </button>
        </div>
      </div>
    </div>
  )
}
