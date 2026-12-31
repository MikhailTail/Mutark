/**
 * 应用内统一弹窗与提示（替代原生 window.alert / window.confirm / window.prompt）
 *
 * 在 Windows Electron 中，调用原生 window.alert() / window.confirm() 会弹出 Win32 模态框并导致
 * Chromium RenderWidgetHostView 永久丢失键盘焦点（点击输入框无法打字，必须 Alt+Tab 切窗才能恢复）。
 * 统一改用应用内受控弹窗与非阻塞 Toast，从根源消除失焦问题。
 */

export interface AppConfirmOptions {
  title?: string
  confirmText?: string
  cancelText?: string
  danger?: boolean
}

export interface AppPromptOptions {
  title?: string
  placeholder?: string
  confirmText?: string
  cancelText?: string
}

export interface AppAlertOptions {
  tone?: 'error' | 'info'
  durationMs?: number
}

export type DialogRequest =
  | {
      id: number
      kind: 'confirm'
      message: string
      title: string
      confirmText: string
      cancelText: string
      danger: boolean
      resolve: (ok: boolean) => void
    }
  | {
      id: number
      kind: 'prompt'
      message: string
      title: string
      defaultValue: string
      placeholder: string
      confirmText: string
      cancelText: string
      resolve: (value: string | null) => void
    }

export interface ToastItem {
  id: number
  message: string
  tone: 'error' | 'info'
}

type Listener = () => void

let seq = 1
const dialogQueue: DialogRequest[] = []
let toasts: ToastItem[] = []
const listeners = new Set<Listener>()

function notify(): void {
  for (const fn of listeners) fn()
}

export function subscribeAppDialogs(fn: Listener): () => void {
  listeners.add(fn)
  return () => listeners.delete(fn)
}

export function getActiveDialog(): DialogRequest | null {
  return dialogQueue[0] ?? null
}

export function getActiveToasts(): ToastItem[] {
  return toasts
}

export function dismissToast(id: number): void {
  const next = toasts.filter(t => t.id !== id)
  if (next.length !== toasts.length) {
    toasts = next
    notify()
  }
}

export function settleActiveDialog(result: boolean | string | null): void {
  const current = dialogQueue.shift()
  if (!current) return
  notify()
  if (current.kind === 'confirm') {
    current.resolve(Boolean(result))
  } else {
    current.resolve(typeof result === 'string' ? result : null)
  }
}

/** 非阻塞提示条（替代 window.alert，绝不抢走 Win32 键盘焦点） */
export function appAlert(message: string, opts: AppAlertOptions = {}): void {
  const text = String(message || '').trim()
  if (!text) return
  const id = seq++
  const tone = opts.tone ?? 'error'
  const durationMs = opts.durationMs ?? (tone === 'error' ? 4500 : 3000)
  toasts = [...toasts.slice(-3), { id, message: text, tone }]
  notify()
  if (typeof window !== 'undefined') {
    window.setTimeout(() => dismissToast(id), durationMs)
  }
}

/** 应用内确认弹窗（替代 window.confirm，不触发 Win32 MessageBox 焦点丢失） */
export function appConfirm(message: string, opts: AppConfirmOptions = {}): Promise<boolean> {
  return new Promise<boolean>(resolve => {
    dialogQueue.push({
      id: seq++,
      kind: 'confirm',
      message,
      title: opts.title ?? '请确认',
      confirmText: opts.confirmText ?? '确定',
      cancelText: opts.cancelText ?? '取消',
      danger: opts.danger ?? /删除|移除|永久|不可恢复|退出/.test(message),
      resolve,
    })
    notify()
  })
}

/** 应用内输入弹窗（替代 window.prompt，Electron 本身亦不支持原生 prompt） */
export function appPrompt(
  message: string,
  defaultValue = '',
  opts: AppPromptOptions = {},
): Promise<string | null> {
  return new Promise<string | null>(resolve => {
    dialogQueue.push({
      id: seq++,
      kind: 'prompt',
      message,
      title: opts.title ?? '请输入',
      defaultValue,
      placeholder: opts.placeholder ?? '',
      confirmText: opts.confirmText ?? '确定',
      cancelText: opts.cancelText ?? '取消',
      resolve,
    })
    notify()
  })
}
