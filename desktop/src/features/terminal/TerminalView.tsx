/**
 * 通用交互式终端视图（xterm.js + FitAddon + WebLinksAddon + SearchAddon）
 *
 * 完整对标 cc-haha `TerminalSettings.tsx` 终端内核交互：
 *   - 懒加载 @xterm/xterm 与插件（零首屏包负担）
 *   - `preserveOnUnmount` + `attachTerminalRuntime`：隐藏/切页/底部↔右侧移动不重启 PTY
 *   - `requestId` 首帧输出与秒退事件关联，零丢字
 *   - 隐藏 0×0 保护，避免 SIGWINCH 把 TUI 压扁
 *   - 明暗双主题 + 字体族/字号实时热更新，无需重启 Shell
 *   - 跨平台智能复制粘贴（Windows 有选区 Ctrl+C 复制 / 无选区发 SIGINT，Ctrl+V/Shift+Insert 粘贴）
 *   - 内置浮层搜索条（Ctrl+Shift+F）
 */

import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
  type WheelEvent as ReactWheelEvent,
} from 'react'
import {
  attachTerminalRuntime,
  createLocalTerminalRuntimeId,
  destroyTerminalRuntime,
  getTerminalRuntime,
  isTerminalHostAvailable,
  isTerminalRuntimeCurrent,
  subscribeTerminalRuntime,
  updateTerminalRuntime,
  type TerminalRuntime,
  type TerminalStatus,
} from '../../lib/terminalRuntime'
import { readTerminalFontFamily, readTerminalPalette } from '../../lib/terminalTheme'
import { useTerminalStore, type StartupShellKind } from '../../stores/terminalStore'

const STATUS_LABELS: Record<TerminalStatus, string> = {
  idle: '空闲',
  starting: '启动中',
  running: '运行中',
  exited: '已退出',
  error: '错误',
  unavailable: '不可用',
}

function isApplePlatform(): boolean {
  return typeof navigator !== 'undefined' && /Mac|iPhone|iPad|iPod/i.test(navigator.platform)
}

function isWindowsPlatform(): boolean {
  return typeof navigator !== 'undefined' && /Win/i.test(navigator.platform || navigator.userAgent)
}

function isTerminalCopyShortcut(
  event: ReactKeyboardEvent<HTMLDivElement>,
  hasSelection: boolean,
): boolean {
  if (event.altKey || !hasSelection) return false
  const key = event.key.toLowerCase()
  if (isApplePlatform()) return event.metaKey && !event.ctrlKey && key === 'c'
  if (key === 'insert') return event.ctrlKey && !event.shiftKey && !event.metaKey
  if (isWindowsPlatform() && event.ctrlKey && !event.metaKey && !event.shiftKey && key === 'c') return true
  return event.ctrlKey && !event.metaKey && event.shiftKey && key === 'c'
}

function isTerminalPasteShortcut(event: ReactKeyboardEvent<HTMLDivElement>): boolean {
  if (event.altKey) return false
  const key = event.key.toLowerCase()
  if (isApplePlatform()) return event.metaKey && !event.ctrlKey && key === 'v'
  if (key === 'insert') return event.shiftKey && !event.ctrlKey && !event.metaKey
  if (isWindowsPlatform() && event.ctrlKey && !event.metaKey && !event.shiftKey && key === 'v') return true
  return event.ctrlKey && !event.metaKey && event.shiftKey && key === 'v'
}

function isTerminalSearchShortcut(event: ReactKeyboardEvent<HTMLDivElement>): boolean {
  const key = event.key.toLowerCase()
  if (isApplePlatform()) return event.metaKey && !event.ctrlKey && key === 'f'
  return event.ctrlKey && event.shiftKey && !event.altKey && !event.metaKey && key === 'f'
}

function findScrollableAncestor(element: HTMLElement, deltaY: number): HTMLElement | null {
  let parent = element.parentElement
  while (parent) {
    const style = window.getComputedStyle(parent)
    const canScrollY = style.overflowY === 'auto' || style.overflowY === 'scroll'
    if (canScrollY && parent.scrollHeight > parent.clientHeight) {
      const maxScrollTop = parent.scrollHeight - parent.clientHeight
      const canMove = deltaY < 0 ? parent.scrollTop > 0 : parent.scrollTop < maxScrollTop
      if (canMove) return parent
    }
    parent = parent.parentElement
  }
  return null
}

export interface TerminalViewProps {
  active?: boolean
  cwd?: string
  runtimeId?: string
  preserveOnUnmount?: boolean
  autoStart?: boolean
  profile?: StartupShellKind
  mode?: 'shell' | 'cli'
  cliArgs?: string[]
  /** 独立沙盒模式（用于设置 → 终端与 CLI 页面，自带顶部状态与清屏/重启栏） */
  standalone?: boolean
  /** 外部控制打开搜索条的递增计数 */
  searchTrigger?: number
  /** 选区变化回调（用于 Dock 顶部显示「引用选中到对话」） */
  onSelectionChange?: (hasSelection: boolean) => void
  onStatusChange?: (status: TerminalStatus) => void
}

export function TerminalView({
  active = true,
  cwd,
  runtimeId,
  preserveOnUnmount = false,
  autoStart = true,
  profile,
  mode = 'shell',
  cliArgs,
  standalone = false,
  searchTrigger = 0,
  onSelectionChange,
  onStatusChange,
}: TerminalViewProps) {
  const config = useTerminalStore(s => s.config)
  const hostRef = useRef<HTMLDivElement | null>(null)
  const searchInputRef = useRef<HTMLInputElement | null>(null)
  const autoStartRef = useRef(autoStart)
  autoStartRef.current = autoStart
  const lifecycleVersionRef = useRef(0)
  const localIdRef = useRef<string | null>(null)
  if (!localIdRef.current) {
    localIdRef.current = runtimeId ?? createLocalTerminalRuntimeId()
  }
  const effectiveId = runtimeId ?? localIdRef.current
  const runtimeRef = useRef<TerminalRuntime | null>(null)
  if (!runtimeRef.current || runtimeRef.current.id !== effectiveId) {
    runtimeRef.current = getTerminalRuntime(
      effectiveId,
      isTerminalHostAvailable() ? 'idle' : 'unavailable',
    )
  }
  const runtime = runtimeRef.current
  const [, setTick] = useState(0)
  const [searchOpen, setSearchOpen] = useState(false)
  const [searchQuery, setSearchQuery] = useState('')
  const [searchCaseSensitive, setSearchCaseSensitive] = useState(false)
  const [themeRevision, setThemeRevision] = useState(0)

  // 监听 <html data-theme> 变化实时同步终端配色（覆盖浅色 / 深色 / 跟随系统）
  useEffect(() => {
    const el = document.documentElement
    const observer = new MutationObserver(() => setThemeRevision(v => v + 1))
    observer.observe(el, { attributes: true, attributeFilter: ['data-theme'] })
    return () => observer.disconnect()
  }, [])

  useEffect(() => {
    const sync = () => {
      setTick(v => v + 1)
      onStatusChange?.(runtime.status)
    }
    sync()
    return subscribeTerminalRuntime(runtime, sync)
  }, [runtime, onStatusChange])

  useEffect(() => {
    if (searchTrigger > 0 && active) {
      setSearchOpen(true)
      requestAnimationFrame(() => searchInputRef.current?.focus())
    }
  }, [searchTrigger, active])

  const resizeSession = useCallback(() => {
    const host = hostRef.current
    if (!host || host.clientWidth === 0 || host.clientHeight === 0) return
    const { terminal, fit, nativeSessionId } = runtime
    if (!terminal || !fit) return
    try {
      fit.fit()
    } catch {
      return
    }
    if (nativeSessionId && window.mutarkHost?.terminal) {
      void window.mutarkHost.terminal.resize(nativeSessionId, terminal.cols, terminal.rows).catch(() => {})
    }
  }, [runtime])

  const startTerminal = useCallback(() => {
    const api = window.mutarkHost?.terminal
    if (!api) {
      updateTerminalRuntime(runtime, { status: 'unavailable' })
      return Promise.resolve()
    }

    if (runtime.startPromise) {
      const host = hostRef.current
      void runtime.startPromise.then(() => {
        if (!host || !isTerminalRuntimeCurrent(runtime) || !runtime.terminal) return
        attachTerminalRuntime(runtime, host)
        resizeSession()
      })
      return runtime.startPromise
    }

    const host = hostRef.current
    if (!host) return Promise.resolve()

    const requestId = typeof crypto !== 'undefined' && crypto.randomUUID
      ? crypto.randomUUID()
      : `term-${Date.now()}-${Math.random().toString(36).slice(2)}`
    let exitedDuringStart = false
    const startToken = runtime.startToken + 1
    runtime.startToken = startToken
    const isCurrentStart = () => isTerminalRuntimeCurrent(runtime) && runtime.startToken === startToken

    const startPromise = Promise.resolve().then(async () => {
      if (!isCurrentStart()) return
      updateTerminalRuntime(runtime, { error: null, status: 'starting', shellInfo: null, title: '' })

      const prevSession = runtime.nativeSessionId
      if (prevSession) {
        await api.kill(prevSession).catch(() => {})
        if (!isCurrentStart()) return
        runtime.nativeSessionId = null
      }
      runtime.dataDisposable?.dispose()
      runtime.dataDisposable = null
      runtime.unlisteners.forEach(u => u())
      runtime.unlisteners = []
      runtime.terminal?.dispose()
      runtime.terminal = null
      runtime.fit = null
      runtime.search = null
      host.innerHTML = ''

      let XTermMod: typeof import('@xterm/xterm')
      let FitMod: typeof import('@xterm/addon-fit')
      let WebLinksMod: typeof import('@xterm/addon-web-links')
      let SearchMod: typeof import('@xterm/addon-search')
      try {
        ;[XTermMod, FitMod, WebLinksMod, SearchMod] = await Promise.all([
          import('@xterm/xterm'),
          import('@xterm/addon-fit'),
          import('@xterm/addon-web-links'),
          import('@xterm/addon-search'),
        ])
      } catch (err) {
        if (isCurrentStart()) {
          updateTerminalRuntime(runtime, {
            error: err instanceof Error ? err.message : String(err),
            status: 'error',
          })
        }
        return
      }
      if (!isCurrentStart()) return

      let terminal: import('@xterm/xterm').Terminal | null = null
      let outputUnlisten: (() => void) | null = null
      let exitUnlisten: (() => void) | null = null

      try {
        const latestCfg = useTerminalStore.getState().config
        terminal = new XTermMod.Terminal({
          cursorBlink: true,
          convertEol: false,
          fontFamily: readTerminalFontFamily(latestCfg.fontFamily),
          fontSize: latestCfg.fontSize,
          letterSpacing: 0,
          lineHeight: 1.2,
          cursorStyle: 'bar',
          scrollOnEraseInDisplay: false,
          scrollback: 4000,
          theme: readTerminalPalette(),
        })
        const fit = new FitMod.FitAddon()
        const search = new SearchMod.SearchAddon()
        const activeTerminal = terminal

        activeTerminal.loadAddon(fit)
        activeTerminal.loadAddon(search)
        activeTerminal.loadAddon(
          new WebLinksMod.WebLinksAddon((_ev, uri) => {
            if (/^https?:\/\//i.test(uri)) {
              void window.mutarkHost?.openExternal?.(uri).catch(() => {})
            }
          }),
        )
        activeTerminal.onTitleChange(title => {
          if (isCurrentStart()) updateTerminalRuntime(runtime, { title })
        })
        activeTerminal.onSelectionChange(() => {
          onSelectionChange?.(activeTerminal.hasSelection())
        })
        activeTerminal.open(host)
        if (!isCurrentStart()) {
          activeTerminal.dispose()
          return
        }
        const initialPalette = readTerminalPalette()
        if (activeTerminal.element) {
          activeTerminal.element.style.backgroundColor = initialPalette.background
          const vp = activeTerminal.element.querySelector<HTMLElement>('.xterm-viewport')
          if (vp) vp.style.backgroundColor = initialPalette.background
        }
        updateTerminalRuntime(runtime, { terminal: activeTerminal, fit, search })
        if (host.clientWidth > 0 && host.clientHeight > 0) {
          fit.fit()
        }

        outputUnlisten = api.onOutput(payload => {
          if (!isCurrentStart()) return
          if (payload.requestId === requestId || payload.sessionId === runtime.nativeSessionId) {
            activeTerminal.write(payload.data)
          }
        })
        exitUnlisten = api.onExit(payload => {
          if (!isCurrentStart()) return
          if (payload.requestId !== requestId && payload.sessionId !== runtime.nativeSessionId) return
          exitedDuringStart = true
          const sig = payload.signal ? `, ${payload.signal}` : ''
          activeTerminal.writeln(`\r\n[进程已退出：code=${payload.code}${sig}]`)
          updateTerminalRuntime(runtime, { status: 'exited', nativeSessionId: null })
        })
        runtime.unlisteners = [outputUnlisten, exitUnlisten]

        runtime.dataDisposable = activeTerminal.onData(data => {
          const sid = runtime.nativeSessionId
          if (sid) {
            void api.write(sid, data).catch(err => {
              updateTerminalRuntime(runtime, {
                error: err instanceof Error ? err.message : String(err),
                status: 'error',
              })
            })
          }
        })

        const result = await api.spawn({
          requestId,
          cols: activeTerminal.cols || 80,
          rows: activeTerminal.rows || 24,
          ...(cwd ? { cwd } : {}),
          ...(profile ? { profile } : {}),
          ...(mode === 'cli' ? { mode: 'cli', ...(cliArgs ? { cliArgs } : {}) } : {}),
        })

        if (!isCurrentStart()) {
          await api.kill(result.sessionId).catch(() => {})
          outputUnlisten()
          exitUnlisten()
          activeTerminal.dispose()
          return
        }

        updateTerminalRuntime(runtime, {
          nativeSessionId: exitedDuringStart ? null : result.sessionId,
          shellInfo: { shell: result.shell, cwd: result.cwd, mode: result.mode },
          status: exitedDuringStart ? 'exited' : 'running',
        })
        resizeSession()
        // 仅当用户未在对话/设置输入框打字时自动聚焦终端，避免异步 spawn 完成后抢走输入框焦点
        const ae = document.activeElement
        const editingInput =
          ae instanceof HTMLTextAreaElement ||
          ae instanceof HTMLInputElement ||
          (ae instanceof HTMLElement && ae.isContentEditable)
        if (active && !editingInput) activeTerminal.focus()
      } catch (err) {
        outputUnlisten?.()
        exitUnlisten?.()
        terminal?.dispose()
        if (isCurrentStart()) {
          updateTerminalRuntime(runtime, {
            terminal: null,
            fit: null,
            search: null,
            error: err instanceof Error ? err.message : String(err),
            status: 'error',
          })
        }
      }
    })

    runtime.startPromise = startPromise
    void startPromise.finally(() => {
      if (runtime.startPromise === startPromise) runtime.startPromise = null
    })
    return startPromise
  }, [active, cliArgs, cwd, mode, onSelectionChange, profile, resizeSession, runtime])

  useEffect(() => {
    const restart = () => {
      void startTerminal().then(() => {
        const host = hostRef.current
        const ae = document.activeElement
        const editingInput =
          ae instanceof HTMLTextAreaElement ||
          ae instanceof HTMLInputElement ||
          (ae instanceof HTMLElement && ae.isContentEditable)
        if (host && host.clientWidth > 0 && host.clientHeight > 0 && !editingInput) runtime.terminal?.focus()
      })
    }
    updateTerminalRuntime(runtime, { restart })
    return () => {
      if (runtime.restart === restart) updateTerminalRuntime(runtime, { restart: null })
    }
  }, [runtime, startTerminal])

  useEffect(() => {
    lifecycleVersionRef.current += 1
    const version = lifecycleVersionRef.current
    if (!isTerminalHostAvailable()) return

    if (runtime.terminal) {
      if (hostRef.current) attachTerminalRuntime(runtime, hostRef.current)
      resizeSession()
    } else if (runtime.startPromise) {
      void runtime.startPromise.then(() => {
        if (!hostRef.current || !isTerminalRuntimeCurrent(runtime) || !runtime.terminal) return
        attachTerminalRuntime(runtime, hostRef.current)
        resizeSession()
      })
    } else if (autoStartRef.current) {
      void startTerminal()
    }

    const observer = new ResizeObserver(() => resizeSession())
    if (hostRef.current) observer.observe(hostRef.current)

    return () => {
      observer.disconnect()
      if (!preserveOnUnmount) {
        queueMicrotask(() => {
          if (lifecycleVersionRef.current !== version) return
          destroyTerminalRuntime(runtime.id)
        })
      }
    }
  }, [preserveOnUnmount, resizeSession, runtime, startTerminal])

  useEffect(() => {
    if (active) {
      requestAnimationFrame(() => resizeSession())
    }
  }, [active, resizeSession])

  // 主题与字体配置热更新（不重启 PTY）
  useEffect(() => {
    const terminal = runtime.terminal
    if (!terminal) return
    const palette = readTerminalPalette()
    terminal.options.theme = palette
    terminal.options.fontFamily = readTerminalFontFamily(config.fontFamily)
    terminal.options.fontSize = config.fontSize
    if (terminal.element) {
      terminal.element.style.backgroundColor = palette.background
      const vp = terminal.element.querySelector<HTMLElement>('.xterm-viewport')
      if (vp) vp.style.backgroundColor = palette.background
    }
    resizeSession()
  }, [runtime, runtime.terminal, themeRevision, config.fontFamily, config.fontSize, resizeSession])

  useEffect(() => {
    const fonts = document.fonts
    if (!fonts) return
    fonts.addEventListener('loadingdone', resizeSession)
    return () => fonts.removeEventListener('loadingdone', resizeSession)
  }, [resizeSession])

  const handleKeyDownCapture = useCallback(
    (event: ReactKeyboardEvent<HTMLDivElement>) => {
      const terminal = runtime.terminal
      if (!terminal) return

      if (isTerminalSearchShortcut(event)) {
        event.preventDefault()
        event.stopPropagation()
        setSearchOpen(true)
        requestAnimationFrame(() => searchInputRef.current?.focus())
        return
      }

      if (isTerminalCopyShortcut(event, terminal.hasSelection())) {
        event.preventDefault()
        event.stopPropagation()
        const sel = terminal.getSelection()
        if (sel) {
          void window.mutarkHost?.copyText?.(sel).catch(() => {})
          terminal.focus()
        }
        return
      }

      if (isTerminalPasteShortcut(event)) {
        event.preventDefault()
        event.stopPropagation()
        void window.mutarkHost?.readText?.().then(text => {
          if (text) {
            terminal.paste(text)
            terminal.focus()
          }
        }).catch(() => {})
      }
    },
    [runtime],
  )

  const handleWheelCapture = useCallback((event: ReactWheelEvent<HTMLDivElement>) => {
    const host = hostRef.current
    if (!host || host.contains(document.activeElement)) return
    const scroller = findScrollableAncestor(event.currentTarget, event.deltaY)
    if (!scroller) return
    event.preventDefault()
    event.stopPropagation()
    scroller.scrollBy({ top: event.deltaY, left: event.deltaX })
  }, [])

  const runSearch = (direction: 'next' | 'prev') => {
    if (!searchQuery || !runtime.search) return
    const opts = { caseSensitive: searchCaseSensitive, incremental: false }
    if (direction === 'next') runtime.search.findNext(searchQuery, opts)
    else runtime.search.findPrevious(searchQuery, opts)
  }

  const closeSearch = () => {
    setSearchOpen(false)
    runtime.search?.clearDecorations()
    runtime.terminal?.focus()
  }

  const status = runtime.status
  const shellInfo = runtime.shellInfo

  return (
    <div className={`terminal-view ${standalone ? 'is-standalone' : ''}`} data-terminal-host-view="">
      {standalone && (
        <div className="terminal-standalone-header">
          <div className="terminal-standalone-meta">
            <span className={`terminal-tab-dot ${status}`} />
            <span className="terminal-status-pill">{STATUS_LABELS[status]}</span>
            {shellInfo && (
              <>
                <span>·</span>
                <span className="terminal-standalone-cwd" title={shellInfo.cwd}>
                  {shellInfo.cwd}
                </span>
                <span>·</span>
                <span style={{ fontFamily: 'var(--font-mono)', fontSize: 11 }}>{shellInfo.shell}</span>
              </>
            )}
          </div>
          <div className="terminal-tab-actions">
            <button
              type="button"
              className="terminal-icon-btn"
              title="搜索 (Ctrl+Shift+F)"
              disabled={!runtime.terminal}
              onClick={() => {
                setSearchOpen(v => !v)
                requestAnimationFrame(() => searchInputRef.current?.focus())
              }}
            >
              搜索
            </button>
            <button
              type="button"
              className="terminal-icon-btn"
              title="清屏"
              disabled={!runtime.terminal}
              onClick={() => {
                runtime.terminal?.clear()
                runtime.terminal?.focus()
              }}
            >
              清屏
            </button>
            <button
              type="button"
              className="terminal-icon-btn"
              title="重启终端"
              disabled={status === 'starting' || status === 'unavailable'}
              onClick={() => void startTerminal()}
            >
              重启
            </button>
          </div>
        </div>
      )}

      {runtime.error && (
        <div className="terminal-error-banner">
          <span>{runtime.error}</span>
          <button type="button" className="terminal-icon-btn" onClick={() => void startTerminal()}>
            重试
          </button>
        </div>
      )}

      {status === 'exited' && !runtime.error && (
        <div className="terminal-exited-banner" role="status">
          <span>该终端已退出（历史终端不会在重启应用时自动运行）。</span>
          <button
            type="button"
            className="terminal-icon-btn accent"
            onClick={() => void startTerminal()}
          >
            重新启动终端
          </button>
        </div>
      )}

      {status === 'unavailable' ? (
        <div className="terminal-empty-state">
          <strong>需要桌面端运行时</strong>
          <span>交互式终端仅在 Mutark 桌面端内可用（手机 H5 / 浏览器模式暂不支持本地 PTY）。</span>
        </div>
      ) : (
        <div
          className="terminal-host-frame"
          data-terminal-focus-zone="true"
          onKeyDownCapture={handleKeyDownCapture}
          onWheelCapture={handleWheelCapture}
        >
          {searchOpen && (
            <div className="terminal-search-bar">
              <input
                ref={searchInputRef}
                className="terminal-search-input"
                value={searchQuery}
                placeholder="搜索终端输出..."
                onChange={e => {
                  const val = e.target.value
                  setSearchQuery(val)
                  if (val && runtime.search) {
                    runtime.search.findNext(val, { caseSensitive: searchCaseSensitive, incremental: true })
                  } else {
                    runtime.search?.clearDecorations()
                  }
                }}
                onKeyDown={e => {
                  if (e.key === 'Enter') {
                    e.preventDefault()
                    runSearch(e.shiftKey ? 'prev' : 'next')
                  } else if (e.key === 'Escape') {
                    e.preventDefault()
                    closeSearch()
                  }
                }}
              />
              <button
                type="button"
                className={`terminal-icon-btn ${searchCaseSensitive ? 'accent' : ''}`}
                title="区分大小写"
                onClick={() => setSearchCaseSensitive(v => !v)}
              >
                Aa
              </button>
              <button type="button" className="terminal-icon-btn" title="上一个" onClick={() => runSearch('prev')}>
                ↑
              </button>
              <button type="button" className="terminal-icon-btn" title="下一个" onClick={() => runSearch('next')}>
                ↓
              </button>
              <button type="button" className="terminal-icon-btn" title="关闭搜索" onClick={closeSearch}>
                ×
              </button>
            </div>
          )}
          <div ref={hostRef} className="terminal-host-el" />
        </div>
      )}
    </div>
  )
}
