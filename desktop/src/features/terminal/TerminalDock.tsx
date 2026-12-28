/**
 * 多 Tab 终端容器（底部 Dock 与右侧栏「终端」Tab 共用）
 *
 * 完整还原 cc-haha `WorkspaceTerminalTab` + `WorkspaceTabStrip` 终端体验：
 *   - 顶部 Tab 条实时显示运行状态点、OSC 标题、新建终端（支持选 Shell / 直启 Mutark CLI）
 *   - 右键菜单：清屏 / 重启 / 关闭当前 / 关闭其他 / 关闭右侧 / 关闭全部 / 重新打开已关闭 / 移至右侧栏或底部
 *   - 选中终端输出后可一键「引用到对话」
 *   - `preserveOnUnmount` 保证底部 ↔ 右侧互移、收起面板或切换会话时不断开 PTY
 */

import { useEffect, useRef, useState } from 'react'
import {
  clearTerminalRuntime,
  getTerminalRuntime,
  getTerminalSelectionText,
  subscribeTerminalRuntime,
} from '../../lib/terminalRuntime'
import {
  useTerminalStore,
  type StartupShellKind,
  type TerminalDock as DockKind,
  type TerminalTab,
} from '../../stores/terminalStore'
import { TerminalView } from './TerminalView'

export interface TerminalDockProps {
  sessionKey: string
  /** 仅用于新建 `Mutark CLI (续接本会话)` 选项；可为空 */
  activeSessionId?: string | null
  dock: DockKind
  cwd: string
  visible: boolean
  onMoveToSide?: () => void
  onSendSelectionToChat?: (text: string) => void
  onCollapseBottom?: () => void
}

function terminalTabLabel(tab: TerminalTab): string {
  const rt = getTerminalRuntime(tab.runtimeId, 'idle')
  const oscTitle = rt.title.trim()
  if (oscTitle) return oscTitle
  if (tab.mode === 'cli') return `Mutark CLI ${tab.ordinal}`
  return `终端 ${tab.ordinal}`
}

export function TerminalDock({
  sessionKey,
  activeSessionId,
  dock,
  cwd,
  visible,
  onMoveToSide,
  onSendSelectionToChat,
  onCollapseBottom,
}: TerminalDockProps) {
  const sessionState = useTerminalStore(s => s.bySession[sessionKey])
  const availableShells = useTerminalStore(s => s.availableShells)
  const openTerminal = useTerminalStore(s => s.openTerminal)
  const activateTab = useTerminalStore(s => s.activateTab)
  const closeTab = useTerminalStore(s => s.closeTab)
  const closeTabs = useTerminalStore(s => s.closeTabs)
  const moveTabToDock = useTerminalStore(s => s.moveTabToDock)
  const reopenClosedTab = useTerminalStore(s => s.reopenClosedTab)
  const setTerminalStatus = useTerminalStore(s => s.setTerminalStatus)

  const tabs = (sessionState?.tabs ?? []).filter(t => t.dock === dock)
  const activeTabId =
    dock === 'bottom'
      ? sessionState?.activeBottomTabId ?? null
      : sessionState?.activeSideTabId ?? null
  const activeTab = tabs.find(t => t.id === activeTabId) ?? tabs[0] ?? null
  const canReopen = (sessionState?.closed.length ?? 0) > 0

  const [, setRuntimeTick] = useState(0)
  const [hasSelection, setHasSelection] = useState(false)
  const [searchTrigger, setSearchTrigger] = useState(0)
  const [addMenuPos, setAddMenuPos] = useState<{ x: number; y: number } | null>(null)
  const [ctxMenu, setCtxMenu] = useState<{ tabId: string; x: number; y: number } | null>(null)
  const menuRef = useRef<HTMLDivElement | null>(null)

  // 订阅当前 dock 内所有终端运行时状态，实时刷新状态点与标题
  useEffect(() => {
    const unsubs = tabs.map(tab =>
      subscribeTerminalRuntime(getTerminalRuntime(tab.runtimeId, 'idle'), () => {
        setRuntimeTick(v => v + 1)
      }),
    )
    return () => unsubs.forEach(u => u())
  }, [tabs])

  // 切换 Tab 时同步选区状态
  useEffect(() => {
    setHasSelection(activeTab ? Boolean(getTerminalSelectionText(activeTab.runtimeId)) : false)
  }, [activeTab?.id, activeTab?.runtimeId])

  // 点击外部或 Esc 关闭菜单
  useEffect(() => {
    if (!addMenuPos && !ctxMenu) return
    const onDown = (e: MouseEvent) => {
      if (menuRef.current && menuRef.current.contains(e.target as Node)) return
      setAddMenuPos(null)
      setCtxMenu(null)
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setAddMenuPos(null)
        setCtxMenu(null)
      }
    }
    window.addEventListener('mousedown', onDown)
    window.addEventListener('keydown', onKey)
    return () => {
      window.removeEventListener('mousedown', onDown)
      window.removeEventListener('keydown', onKey)
    }
  }, [addMenuPos, ctxMenu])

  const handleMoveDock = (tabId: string) => {
    const nextDock: DockKind = dock === 'bottom' ? 'side' : 'bottom'
    moveTabToDock(sessionKey, tabId, nextDock)
    if (nextDock === 'side') onMoveToSide?.()
  }

  const spawnProfile = (opts: { profile?: StartupShellKind; mode?: 'shell' | 'cli'; cliArgs?: string[] }) => {
    setAddMenuPos(null)
    openTerminal(sessionKey, { cwd, dock, ...opts })
  }

  const handleSendSelection = () => {
    if (!activeTab || !onSendSelectionToChat) return
    const text = getTerminalSelectionText(activeTab.runtimeId).trim()
    if (!text) return
    onSendSelectionToChat(text)
  }

  const ctxTab = ctxMenu ? tabs.find(t => t.id === ctxMenu.tabId) ?? null : null
  const ctxTabIndex = ctxTab ? tabs.findIndex(t => t.id === ctxTab.id) : -1
  const ctxRuntime = ctxTab ? getTerminalRuntime(ctxTab.runtimeId, 'idle') : null
  const activeRuntime = activeTab ? getTerminalRuntime(activeTab.runtimeId, 'idle') : null

  return (
    <div className="terminal-dock" data-terminal-dock={dock}>
      <div className="terminal-tabstrip">
        <div className="terminal-tablist" role="tablist" aria-label="终端标签页">
          {tabs.map(tab => {
            const rt = getTerminalRuntime(tab.runtimeId, 'idle')
            const isActive = activeTab?.id === tab.id
            const label = terminalTabLabel(tab)
            const tooltip = [rt.shellInfo?.cwd || tab.cwd, rt.shellInfo?.shell].filter(Boolean).join(' · ')
            return (
              <div
                key={tab.id}
                role="tab"
                aria-selected={isActive}
                title={tooltip}
                className={`terminal-tab ${isActive ? 'active' : ''}`}
                onClick={() => activateTab(sessionKey, tab.id)}
                onAuxClick={e => {
                  if (e.button === 1) {
                    e.preventDefault()
                    closeTab(sessionKey, tab.id)
                  }
                }}
                onContextMenu={e => {
                  e.preventDefault()
                  setAddMenuPos(null)
                  setCtxMenu({
                    tabId: tab.id,
                    x: Math.min(e.clientX, window.innerWidth - 210),
                    y: Math.min(e.clientY, window.innerHeight - 260),
                  })
                }}
              >
                <span className={`terminal-tab-dot ${rt.status}`} />
                <span className="terminal-tab-title">{label}</span>
                <button
                  type="button"
                  className="terminal-tab-close"
                  title={`关闭 ${label}`}
                  onClick={e => {
                    e.stopPropagation()
                    closeTab(sessionKey, tab.id)
                  }}
                >
                  ×
                </button>
              </div>
            )
          })}
          <div className="terminal-add-split">
            <button
              type="button"
              className="terminal-icon-btn"
              title="新建默认终端 (Ctrl+Shift+`)"
              onClick={() => openTerminal(sessionKey, { cwd, dock })}
            >
              +
            </button>
            <button
              type="button"
              className="terminal-icon-btn"
              title="选择 Shell 或启动 Mutark CLI"
              style={{ minWidth: 18, padding: '0 3px' }}
              onClick={e => {
                const rect = e.currentTarget.getBoundingClientRect()
                setCtxMenu(null)
                setAddMenuPos({
                  x: Math.min(rect.left, window.innerWidth - 220),
                  y: dock === 'bottom' ? Math.max(8, rect.top - 220) : Math.min(rect.bottom + 4, window.innerHeight - 230),
                })
              }}
            >
              ▾
            </button>
          </div>
        </div>

        <div className="terminal-tab-actions">
          {hasSelection && onSendSelectionToChat && (
            <button
              type="button"
              className="terminal-icon-btn accent"
              title="把终端选中输出引用到对话框"
              onClick={handleSendSelection}
            >
              引用到对话
            </button>
          )}
          <button
            type="button"
            className="terminal-icon-btn"
            title="搜索终端输出 (Ctrl+Shift+F)"
            disabled={!activeTab}
            onClick={() => setSearchTrigger(v => v + 1)}
          >
            搜索
          </button>
          <button
            type="button"
            className="terminal-icon-btn"
            title="清屏"
            disabled={!activeTab}
            onClick={() => activeTab && clearTerminalRuntime(activeTab.runtimeId)}
          >
            清屏
          </button>
          <button
            type="button"
            className="terminal-icon-btn"
            title="重启当前终端"
            disabled={!activeRuntime?.restart || activeRuntime.status === 'starting'}
            onClick={() => activeRuntime?.restart?.()}
          >
            重启
          </button>
          {activeTab && (
            <button
              type="button"
              className="terminal-icon-btn"
              title={dock === 'bottom' ? '移至右侧栏（不断开进程）' : '移至底部栏（不断开进程）'}
              onClick={() => handleMoveDock(activeTab.id)}
            >
              {dock === 'bottom' ? '移至右侧' : '移至底部'}
            </button>
          )}
          {dock === 'bottom' && onCollapseBottom && (
            <button
              type="button"
              className="terminal-icon-btn"
              title="收起终端面板 (Ctrl+`)"
              onClick={onCollapseBottom}
            >
              ✕
            </button>
          )}
        </div>
      </div>

      {tabs.length === 0 ? (
        <div className="terminal-empty-state">
          <strong>暂无终端会话</strong>
          <span>可直接运行宿主机命令，或输入 <code>mutark</code> / <code>mtk</code> 启动命令行代理。</span>
          <div style={{ display: 'flex', gap: 8, marginTop: 6 }}>
            <button
              type="button"
              className="terminal-icon-btn accent"
              style={{ height: 30, padding: '0 12px' }}
              onClick={() => openTerminal(sessionKey, { cwd, dock })}
            >
              + 新建终端
            </button>
            <button
              type="button"
              className="terminal-icon-btn"
              style={{ height: 30, padding: '0 12px', border: '1px solid var(--border)' }}
              onClick={() =>
                openTerminal(sessionKey, {
                  cwd,
                  dock,
                  mode: 'cli',
                  ...(activeSessionId ? { cliArgs: ['--resume', activeSessionId] } : {}),
                })
              }
            >
              启动 Mutark CLI
            </button>
          </div>
        </div>
      ) : activeTab ? (
        <TerminalView
          key={activeTab.runtimeId}
          active={visible}
          cwd={activeTab.cwd}
          runtimeId={activeTab.runtimeId}
          preserveOnUnmount
          autoStart={activeTab.status !== 'exited'}
          profile={activeTab.profile}
          mode={activeTab.mode}
          cliArgs={activeTab.cliArgs}
          searchTrigger={searchTrigger}
          onSelectionChange={setHasSelection}
          onStatusChange={st => {
            if (st === 'idle') return
            setTerminalStatus(
              sessionKey,
              activeTab.runtimeId,
              st === 'exited' || st === 'error' || st === 'unavailable' ? 'exited' : 'live',
            )
          }}
        />
      ) : null}

      {addMenuPos && (
        <div
          ref={menuRef}
          className="terminal-menu"
          role="menu"
          style={{ left: addMenuPos.x, top: addMenuPos.y }}
        >
          <button type="button" className="terminal-menu-item" onClick={() => spawnProfile({})}>
            <span>默认终端</span>
            <span className="terminal-menu-hint">Shell</span>
          </button>
          <button
            type="button"
            className="terminal-menu-item"
            onClick={() => spawnProfile({ mode: 'cli' })}
          >
            <span>Mutark CLI（新会话）</span>
            <span className="terminal-menu-hint">mtk</span>
          </button>
          {activeSessionId && (
            <button
              type="button"
              className="terminal-menu-item"
              onClick={() => spawnProfile({ mode: 'cli', cliArgs: ['--resume', activeSessionId] })}
            >
              <span>Mutark CLI（续接当前会话）</span>
              <span className="terminal-menu-hint">-r</span>
            </button>
          )}
          {availableShells.length > 0 && <div className="terminal-menu-sep" />}
          {availableShells
            .filter(s => s.id !== 'system' && s.id !== 'custom')
            .map(shell => (
              <button
                key={shell.id}
                type="button"
                className="terminal-menu-item"
                disabled={!shell.available}
                onClick={() => spawnProfile({ profile: shell.id })}
              >
                <span>{shell.label}</span>
                {!shell.available && <span className="terminal-menu-hint">未安装</span>}
              </button>
            ))}
        </div>
      )}

      {ctxMenu && ctxTab && (
        <div
          ref={menuRef}
          className="terminal-menu"
          role="menu"
          style={{ left: ctxMenu.x, top: ctxMenu.y }}
        >
          <button
            type="button"
            className="terminal-menu-item"
            disabled={!ctxRuntime?.terminal}
            onClick={() => {
              clearTerminalRuntime(ctxTab.runtimeId)
              setCtxMenu(null)
            }}
          >
            清屏
          </button>
          <button
            type="button"
            className="terminal-menu-item"
            disabled={!ctxRuntime?.restart || ctxRuntime.status === 'starting'}
            onClick={() => {
              ctxRuntime?.restart?.()
              setCtxMenu(null)
            }}
          >
            重启终端
          </button>
          <div className="terminal-menu-sep" />
          <button
            type="button"
            className="terminal-menu-item"
            onClick={() => {
              handleMoveDock(ctxTab.id)
              setCtxMenu(null)
            }}
          >
            {dock === 'bottom' ? '移至右侧栏' : '移至底部栏'}
          </button>
          <div className="terminal-menu-sep" />
          <button
            type="button"
            className="terminal-menu-item"
            onClick={() => {
              closeTab(sessionKey, ctxTab.id)
              setCtxMenu(null)
            }}
          >
            关闭当前
          </button>
          <button
            type="button"
            className="terminal-menu-item"
            disabled={tabs.length <= 1}
            onClick={() => {
              closeTabs(sessionKey, ctxTab.id, 'others')
              setCtxMenu(null)
            }}
          >
            关闭其他
          </button>
          <button
            type="button"
            className="terminal-menu-item"
            disabled={ctxTabIndex < 0 || ctxTabIndex >= tabs.length - 1}
            onClick={() => {
              closeTabs(sessionKey, ctxTab.id, 'right')
              setCtxMenu(null)
            }}
          >
            关闭右侧
          </button>
          <button
            type="button"
            className="terminal-menu-item"
            onClick={() => {
              closeTabs(sessionKey, ctxTab.id, 'all')
              setCtxMenu(null)
            }}
          >
            关闭全部
          </button>
          <div className="terminal-menu-sep" />
          <button
            type="button"
            className="terminal-menu-item"
            disabled={!canReopen}
            onClick={() => {
              reopenClosedTab(sessionKey)
              setCtxMenu(null)
            }}
          >
            重新打开已关闭终端
          </button>
        </div>
      )}
    </div>
  )
}
