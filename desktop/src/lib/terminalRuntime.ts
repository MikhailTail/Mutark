/**
 * 脱离 React 组件生命周期的终端运行时注册表（对标 cc-haha desktop/src/lib/terminalRuntime.ts）
 *
 * 为什么必须脱离 React：
 *   - 隐藏底部终端栏、切换会话、或将终端 Tab 从底部移到右侧栏时，React 会卸载/重挂组件；
 *   - 将 xterm.js 实例与 PTY nativeSessionId 保存在模块级 Map 中，重新挂载时只需把
 *     `terminal.element` 迁移到新的宿主 DOM 并 `fit()`，进程与 4000 行滚屏历史 100% 保留；
 *   - 只有用户显式关闭 Tab 或删除会话时才调用 `destroyTerminalRuntime(id)` 回收 PTY。
 */

import type { Terminal as XTermTerminal, IDisposable } from '@xterm/xterm'
import type { FitAddon as XTermFitAddon } from '@xterm/addon-fit'
import type { SearchAddon as XTermSearchAddon } from '@xterm/addon-search'

export type TerminalStatus = 'idle' | 'starting' | 'running' | 'exited' | 'error' | 'unavailable'

export interface TerminalShellInfo {
  shell: string
  cwd: string
  mode: 'shell' | 'cli'
}

export interface TerminalRuntime {
  id: string
  terminal: XTermTerminal | null
  fit: XTermFitAddon | null
  search: XTermSearchAddon | null
  nativeSessionId: number | null
  unlisteners: Array<() => void>
  dataDisposable: IDisposable | null
  startPromise: Promise<void> | null
  startToken: number
  status: TerminalStatus
  error: string | null
  title: string
  shellInfo: TerminalShellInfo | null
  restart: (() => void) | null
  listeners: Set<() => void>
}

const runtimes = new Map<string, TerminalRuntime>()
let localRuntimeCounter = 0

export function isTerminalHostAvailable(): boolean {
  return typeof window !== 'undefined' && Boolean(window.mutarkHost?.terminal)
}

export function createLocalTerminalRuntimeId(): string {
  localRuntimeCounter += 1
  return `local-terminal-${localRuntimeCounter}`
}

export function getTerminalRuntime(id: string, initialStatus: TerminalStatus = 'idle'): TerminalRuntime {
  const existing = runtimes.get(id)
  if (existing) return existing

  const runtime: TerminalRuntime = {
    id,
    terminal: null,
    fit: null,
    search: null,
    nativeSessionId: null,
    unlisteners: [],
    dataDisposable: null,
    startPromise: null,
    startToken: 0,
    status: initialStatus,
    error: null,
    title: '',
    shellInfo: null,
    restart: null,
    listeners: new Set(),
  }
  runtimes.set(id, runtime)
  return runtime
}

export function peekTerminalRuntime(id: string): TerminalRuntime | undefined {
  return runtimes.get(id)
}

export function updateTerminalRuntime(
  runtime: TerminalRuntime,
  patch: Partial<
    Pick<
      TerminalRuntime,
      'terminal' | 'fit' | 'search' | 'nativeSessionId' | 'status' | 'error' | 'shellInfo' | 'title' | 'restart'
    >
  >,
): void {
  Object.assign(runtime, patch)
  notifyTerminalRuntime(runtime)
}

export function notifyTerminalRuntime(runtime: TerminalRuntime): void {
  runtime.listeners.forEach(fn => fn())
}

export function subscribeTerminalRuntime(runtime: TerminalRuntime, listener: () => void): () => void {
  runtime.listeners.add(listener)
  return () => {
    runtime.listeners.delete(listener)
  }
}

export function isTerminalRuntimeCurrent(runtime: TerminalRuntime): boolean {
  return runtimes.get(runtime.id) === runtime
}

export function attachTerminalRuntime(runtime: TerminalRuntime, host: HTMLElement): void {
  const terminal = runtime.terminal
  if (!terminal) return
  const element = terminal.element
  if (element) {
    if (element.parentElement !== host) {
      host.replaceChildren(element)
    }
  } else {
    host.innerHTML = ''
    terminal.open(host)
  }
  if (host.clientWidth > 0 && host.clientHeight > 0) {
    try {
      runtime.fit?.fit()
    } catch {
      /* ignore fit error on hidden container */
    }
  }
}

export function getTerminalSelectionText(id: string): string {
  const runtime = runtimes.get(id)
  if (!runtime?.terminal || !runtime.terminal.hasSelection()) return ''
  return runtime.terminal.getSelection()
}

export function clearTerminalRuntime(id: string): void {
  const runtime = runtimes.get(id)
  runtime?.terminal?.clear()
  runtime?.terminal?.focus()
}

export function destroyTerminalRuntime(id: string): void {
  const runtime = runtimes.get(id)
  if (!runtime) return
  runtimes.delete(id)

  const sessionId = runtime.nativeSessionId
  runtime.nativeSessionId = null
  runtime.startToken += 1
  runtime.startPromise = null
  if (sessionId && window.mutarkHost?.terminal) {
    void window.mutarkHost.terminal.kill(sessionId).catch(() => {})
  }

  runtime.dataDisposable?.dispose()
  runtime.dataDisposable = null
  runtime.unlisteners.forEach(u => u())
  runtime.unlisteners = []
  runtime.terminal?.dispose()
  runtime.terminal = null
  runtime.fit = null
  runtime.search = null
  runtime.listeners.clear()
}
