/**
 * 全局应用内弹窗与提示条宿主（替代原生 window.alert / window.confirm / window.prompt）
 */

import { useEffect, useRef, useState } from 'react'
import {
  dismissToast,
  getActiveDialog,
  getActiveToasts,
  settleActiveDialog,
  subscribeAppDialogs,
  type DialogRequest,
  type ToastItem,
} from '../lib/appDialog'

export function AppDialogHost() {
  const [dialog, setDialog] = useState<DialogRequest | null>(() => getActiveDialog())
  const [toasts, setToasts] = useState<ToastItem[]>(() => getActiveToasts())
  const [draft, setDraft] = useState('')
  const confirmBtnRef = useRef<HTMLButtonElement | null>(null)
  const promptInputRef = useRef<HTMLInputElement | null>(null)

  useEffect(() => {
    const sync = () => {
      setDialog(getActiveDialog())
      setToasts(getActiveToasts())
    }
    sync()
    return subscribeAppDialogs(sync)
  }, [])

  useEffect(() => {
    if (!dialog) return
    if (dialog.kind === 'prompt') {
      setDraft(dialog.defaultValue)
      requestAnimationFrame(() => {
        promptInputRef.current?.focus()
        promptInputRef.current?.select()
      })
    } else {
      requestAnimationFrame(() => confirmBtnRef.current?.focus())
    }
  }, [dialog])

  useEffect(() => {
    if (!dialog) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault()
        e.stopPropagation()
        settleActiveDialog(dialog.kind === 'confirm' ? false : null)
      }
    }
    window.addEventListener('keydown', onKey, true)
    return () => window.removeEventListener('keydown', onKey, true)
  }, [dialog])

  return (
    <>
      {toasts.length > 0 && (
        <div className="app-toast-stack" role="status" aria-live="polite">
          {toasts.map(t => (
            <div key={t.id} className={`app-toast ${t.tone}`}>
              <span className="app-toast-msg">{t.message}</span>
              <button
                type="button"
                className="app-toast-close"
                aria-label="关闭提示"
                onClick={() => dismissToast(t.id)}
              >
                ×
              </button>
            </div>
          ))}
        </div>
      )}

      {dialog && (
        <div
          className="app-dialog-backdrop"
          role="dialog"
          aria-modal="true"
          aria-label={dialog.title}
          onMouseDown={e => {
            if (e.target === e.currentTarget) {
              settleActiveDialog(dialog.kind === 'confirm' ? false : null)
            }
          }}
        >
          <div className="app-dialog-card">
            <div className="app-dialog-title">{dialog.title}</div>
            <div className="app-dialog-body">{dialog.message}</div>
            {dialog.kind === 'prompt' && (
              <input
                ref={promptInputRef}
                className="app-dialog-input"
                value={draft}
                placeholder={dialog.placeholder}
                onChange={e => setDraft(e.target.value)}
                onKeyDown={e => {
                  if (e.key === 'Enter') {
                    e.preventDefault()
                    settleActiveDialog(draft)
                  }
                }}
              />
            )}
            <div className="app-dialog-actions">
              <button
                type="button"
                className="app-dialog-btn ghost"
                onClick={() => settleActiveDialog(dialog.kind === 'confirm' ? false : null)}
              >
                {dialog.cancelText}
              </button>
              <button
                ref={confirmBtnRef}
                type="button"
                className={`app-dialog-btn ${dialog.kind === 'confirm' && dialog.danger ? 'danger' : 'primary'}`}
                onClick={() => settleActiveDialog(dialog.kind === 'confirm' ? true : draft)}
              >
                {dialog.confirmText}
              </button>
            </div>
          </div>
        </div>
      )}
    </>
  )
}
