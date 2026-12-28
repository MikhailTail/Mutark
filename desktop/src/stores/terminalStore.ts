/**
 * 终端工作区状态管理（Zustand + localStorage 持久化）
 *
 * 完整对标 cc-haha `workspaceStore.ts` + `persistence.ts` 的终端中间态设计：
 *   - 按会话（sessionKey）维护多终端 Tab，支持 `bottom`（底部栏）与 `side`（右侧栏）双 Dock
 *   - 底部 ↔ 右侧无缝移动终端 Tab，不销毁 `runtimeId`、不中断 PTY
 *   - 重启应用恢复的终端 Tab 强制标记 `status: 'exited'` 且分配全新 `runtimeId`，
 *     绝不静默自启历史进程，也绝不重放历史命令
 *   - 支持关闭范围（当前/其他/右侧/全部）、已关闭 Tab 撤销栈（最多 12 步）
 *   - 维护全局终端配置（startupShell / customShellPath / bashPath / fontFamily / fontSize）
 *     与 CLI PATH 状态缓存
 */

import { create } from 'zustand'
import { destroyTerminalRuntime } from '../lib/terminalRuntime'
import { DEFAULT_TERMINAL_FONT_SIZE, normalizeTerminalFontSize } from '../lib/terminalTheme'

export type TerminalDock = 'bottom' | 'side'
export type StartupShellKind = 'system' | 'pwsh' | 'powershell' | 'cmd' | 'git-bash' | 'custom'
export type TerminalTabStatus = 'live' | 'exited'
export type TerminalCloseScope = 'current' | 'others' | 'right' | 'all'

export interface TerminalTab {
  id: string
  runtimeId: string
  dock: TerminalDock
  cwd: string
  ordinal: number
  status: TerminalTabStatus
  profile?: StartupShellKind
  mode?: 'shell' | 'cli'
  cliArgs?: string[]
  createdAt: number
}

export interface ClosedTerminalEntry {
  tab: TerminalTab
  dockIndex: number
}

export interface SessionTerminalState {
  bottomOpen: boolean
  tabs: TerminalTab[]
  activeBottomTabId: string | null
  activeSideTabId: string | null
  closed: Array<{ tabs: ClosedTerminalEntry[] }>
  nextOrdinal: number
}

export interface TerminalConfigState {
  startupShell: StartupShellKind
  customShellPath: string
  bashPath: string | null
  fontFamily: string
  fontSize: number
}

export interface DetectedShellProfile {
  id: StartupShellKind
  label: string
  path: string | null
  available: boolean
}

export interface CliPathStatus {
  binDir: string
  commands: Array<'mutark' | 'mtk'>
  shimsReady: boolean
  inUserPath: boolean
  inProcessPath: boolean
  targetMode: 'packaged' | 'dev'
  targetPath: string
  platform: string
}

const STORAGE_KEY = 'mutark.terminal.workspace.v1'
const STORAGE_VERSION = 1
const UNDO_LIMIT = 12
const MAX_TABS_PER_SESSION = 24

export const TERMINAL_BOTTOM_DEFAULT_HEIGHT = 320
export const TERMINAL_BOTTOM_MIN_HEIGHT = 180
export const TERMINAL_BOTTOM_MAX_HEIGHT = 720

export const EMPTY_SESSION_TERMINAL: SessionTerminalState = {
  bottomOpen: false,
  tabs: [],
  activeBottomTabId: null,
  activeSideTabId: null,
  closed: [],
  nextOrdinal: 1,
}

const DEFAULT_CONFIG: TerminalConfigState = {
  startupShell: 'system',
  customShellPath: '',
  bashPath: null,
  fontFamily: '',
  fontSize: DEFAULT_TERMINAL_FONT_SIZE,
}

let idCounter = 0
function nextId(prefix: string): string {
  idCounter += 1
  return `${prefix}-${idCounter.toString(36)}-${Date.now().toString(36)}`
}

export function clampBottomHeight(height: number): number {
  if (!Number.isFinite(height)) return TERMINAL_BOTTOM_DEFAULT_HEIGHT
  return Math.min(TERMINAL_BOTTOM_MAX_HEIGHT, Math.max(TERMINAL_BOTTOM_MIN_HEIGHT, Math.round(height)))
}

interface PersistedTab {
  id: string
  dock: TerminalDock
  cwd: string
  ordinal: number
  profile?: StartupShellKind
  mode?: 'shell' | 'cli'
}

interface PersistedSession {
  bottomOpen: boolean
  activeBottomTabId: string | null
  activeSideTabId: string | null
  nextOrdinal: number
  tabs: PersistedTab[]
}

interface PersistedState {
  version: number
  bottomHeight: number
  sessions: Record<string, PersistedSession>
}

function hydrateFromStorage(): {
  bySession: Record<string, SessionTerminalState>
  bottomHeight: number
} {
  if (typeof localStorage === 'undefined') {
    return { bySession: {}, bottomHeight: TERMINAL_BOTTOM_DEFAULT_HEIGHT }
  }
  try {
    const raw = localStorage.getItem(STORAGE_KEY)
    if (!raw) return { bySession: {}, bottomHeight: TERMINAL_BOTTOM_DEFAULT_HEIGHT }
    const parsed = JSON.parse(raw) as Partial<PersistedState>
    if (!parsed || parsed.version !== STORAGE_VERSION || typeof parsed.sessions !== 'object' || !parsed.sessions) {
      return { bySession: {}, bottomHeight: TERMINAL_BOTTOM_DEFAULT_HEIGHT }
    }
    const bySession: Record<string, SessionTerminalState> = {}
    for (const [key, s] of Object.entries(parsed.sessions)) {
      if (!s || !Array.isArray(s.tabs)) continue
      const seen = new Set<string>()
      const tabs: TerminalTab[] = []
      for (const item of s.tabs.slice(0, MAX_TABS_PER_SESSION)) {
        if (!item || typeof item.id !== 'string' || !item.id || seen.has(item.id)) continue
        if (typeof item.cwd !== 'string' || !item.cwd.trim()) continue
        seen.add(item.id)
        tabs.push({
          id: item.id,
          // 分配全新的 runtimeId，绝不指向已失效的旧 PTY
          runtimeId: nextId('mterm'),
          dock: item.dock === 'side' ? 'side' : 'bottom',
          cwd: item.cwd,
          ordinal: typeof item.ordinal === 'number' && Number.isFinite(item.ordinal) && item.ordinal > 0 ? item.ordinal : 1,
          // 重启应用后统一标记已退出，需用户主动点重启，不静默派生历史进程
          status: 'exited',
          ...(item.profile ? { profile: item.profile } : {}),
          ...(item.mode === 'cli' ? { mode: 'cli' } : {}),
          createdAt: 0,
        })
      }
      if (tabs.length === 0) continue
      const bottomTabs = tabs.filter(t => t.dock === 'bottom')
      const sideTabs = tabs.filter(t => t.dock === 'side')
      const maxOrdinal = tabs.reduce((m, t) => Math.max(m, t.ordinal), 0)
      bySession[key] = {
        bottomOpen: bottomTabs.length > 0 && s.bottomOpen === true,
        tabs,
        activeBottomTabId: bottomTabs.some(t => t.id === s.activeBottomTabId)
          ? s.activeBottomTabId
          : bottomTabs[0]?.id ?? null,
        activeSideTabId: sideTabs.some(t => t.id === s.activeSideTabId)
          ? s.activeSideTabId
          : sideTabs[0]?.id ?? null,
        closed: [],
        nextOrdinal: Math.max(Number.isFinite(s.nextOrdinal) ? s.nextOrdinal : 1, maxOrdinal + 1),
      }
    }
    return {
      bySession,
      bottomHeight: clampBottomHeight(typeof parsed.bottomHeight === 'number' ? parsed.bottomHeight : Number.NaN),
    }
  } catch {
    return { bySession: {}, bottomHeight: TERMINAL_BOTTOM_DEFAULT_HEIGHT }
  }
}

function persistToStorage(
  bySession: Record<string, SessionTerminalState | undefined>,
  bottomHeight: number,
): void {
  if (typeof localStorage === 'undefined') return
  try {
    const sessions: Record<string, PersistedSession> = {}
    for (const [key, s] of Object.entries(bySession)) {
      if (!s || s.tabs.length === 0) continue
      sessions[key] = {
        bottomOpen: s.bottomOpen,
        activeBottomTabId: s.activeBottomTabId,
        activeSideTabId: s.activeSideTabId,
        nextOrdinal: s.nextOrdinal,
        tabs: s.tabs.map(t => ({
          id: t.id,
          dock: t.dock,
          cwd: t.cwd,
          ordinal: t.ordinal,
          ...(t.profile ? { profile: t.profile } : {}),
          ...(t.mode === 'cli' ? { mode: 'cli' } : {}),
        })),
      }
    }
    const payload: PersistedState = {
      version: STORAGE_VERSION,
      bottomHeight,
      sessions,
    }
    localStorage.setItem(STORAGE_KEY, JSON.stringify(payload))
  } catch {
    /* ignore quota errors */
  }
}

function sessionOf(
  bySession: Record<string, SessionTerminalState | undefined>,
  key: string,
): SessionTerminalState {
  return bySession[key] ?? EMPTY_SESSION_TERMINAL
}

function nextActiveAfterClose(
  prevDockTabs: TerminalTab[],
  nextDockTabs: TerminalTab[],
  activeId: string | null,
): string | null {
  if (nextDockTabs.length === 0) return null
  if (activeId && nextDockTabs.some(t => t.id === activeId)) return activeId
  const prevIdx = prevDockTabs.findIndex(t => t.id === activeId)
  if (prevIdx < 0) return nextDockTabs[0]?.id ?? null
  const remaining = new Set(nextDockTabs.map(t => t.id))
  for (let i = prevIdx + 1; i < prevDockTabs.length; i += 1) {
    if (remaining.has(prevDockTabs[i]!.id)) return prevDockTabs[i]!.id
  }
  for (let i = prevIdx - 1; i >= 0; i -= 1) {
    if (remaining.has(prevDockTabs[i]!.id)) return prevDockTabs[i]!.id
  }
  return nextDockTabs[0]?.id ?? null
}

interface TerminalStore {
  bySession: Record<string, SessionTerminalState | undefined>
  bottomHeight: number
  config: TerminalConfigState
  configLoaded: boolean
  availableShells: DetectedShellProfile[]
  cliStatus: CliPathStatus | null

  loadConfig: () => Promise<void>
  updateConfig: (patch: Partial<TerminalConfigState>) => Promise<TerminalConfigState>
  refreshCliStatus: () => Promise<CliPathStatus | null>
  installCliToPath: () => Promise<CliPathStatus | null>
  uninstallCliFromPath: () => Promise<CliPathStatus | null>

  setBottomHeight: (height: number) => void
  setBottomOpen: (sessionKey: string, open: boolean) => void
  toggleBottomPanel: (sessionKey: string, cwd: string) => void
  openTerminal: (
    sessionKey: string,
    opts: {
      cwd: string
      dock?: TerminalDock
      profile?: StartupShellKind
      mode?: 'shell' | 'cli'
      cliArgs?: string[]
      reuse?: boolean
    },
  ) => string
  activateTab: (sessionKey: string, tabId: string) => void
  closeTab: (sessionKey: string, tabId: string) => void
  closeTabs: (sessionKey: string, tabId: string, scope: TerminalCloseScope) => void
  moveTabToDock: (sessionKey: string, tabId: string, targetDock: TerminalDock) => void
  reopenClosedTab: (sessionKey: string) => string | null
  setTerminalStatus: (sessionKey: string, runtimeId: string, status: TerminalTabStatus) => void
  clearSession: (sessionKey: string) => void
}

const initial = hydrateFromStorage()

export const useTerminalStore = create<TerminalStore>((set, get) => ({
  bySession: initial.bySession,
  bottomHeight: initial.bottomHeight,
  config: { ...DEFAULT_CONFIG },
  configLoaded: false,
  availableShells: [],
  cliStatus: null,

  loadConfig: async () => {
    const api = window.mutarkHost?.terminal
    if (!api) return
    try {
      const [cfg, shells] = await Promise.all([
        api.getConfig(),
        api.listShells().catch(() => []),
      ])
      set({
        config: {
          startupShell: cfg.startupShell ?? 'system',
          customShellPath: cfg.customShellPath ?? '',
          bashPath: cfg.bashPath ?? null,
          fontFamily: cfg.fontFamily ?? '',
          fontSize: normalizeTerminalFontSize(cfg.fontSize),
        },
        availableShells: shells,
        configLoaded: true,
      })
    } catch {
      /* ignore */
    }
  },

  updateConfig: async (patch) => {
    const api = window.mutarkHost?.terminal
    if (!api) throw new Error('仅桌面端支持终端配置')
    const saved = await api.setConfig(patch)
    const shells = await api.listShells().catch(() => get().availableShells)
    const normalized: TerminalConfigState = {
      startupShell: saved.startupShell ?? 'system',
      customShellPath: saved.customShellPath ?? '',
      bashPath: saved.bashPath ?? null,
      fontFamily: saved.fontFamily ?? '',
      fontSize: normalizeTerminalFontSize(saved.fontSize),
    }
    set({ config: normalized, availableShells: shells, configLoaded: true })
    return normalized
  },

  refreshCliStatus: async () => {
    const cli = window.mutarkHost?.cli
    if (!cli) return null
    try {
      const status = await cli.getStatus()
      set({ cliStatus: status })
      return status
    } catch {
      return null
    }
  },

  installCliToPath: async () => {
    const cli = window.mutarkHost?.cli
    if (!cli) throw new Error('仅桌面端支持安装 CLI')
    const status = await cli.installToPath()
    set({ cliStatus: status })
    return status
  },

  uninstallCliFromPath: async () => {
    const cli = window.mutarkHost?.cli
    if (!cli) throw new Error('仅桌面端支持卸载 CLI')
    const status = await cli.uninstallFromPath()
    set({ cliStatus: status })
    return status
  },

  setBottomHeight: (height) => {
    const clamped = clampBottomHeight(height)
    set(state => {
      persistToStorage(state.bySession, clamped)
      return { bottomHeight: clamped }
    })
  },

  setBottomOpen: (sessionKey, open) => {
    set(state => {
      const cur = sessionOf(state.bySession, sessionKey)
      if (cur.bottomOpen === open) return state
      const bySession = { ...state.bySession, [sessionKey]: { ...cur, bottomOpen: open } }
      persistToStorage(bySession, state.bottomHeight)
      return { bySession }
    })
  },

  toggleBottomPanel: (sessionKey, cwd) => {
    const cur = sessionOf(get().bySession, sessionKey)
    const bottomTabs = cur.tabs.filter(t => t.dock === 'bottom')
    if (cur.bottomOpen) {
      get().setBottomOpen(sessionKey, false)
      return
    }
    if (bottomTabs.length > 0) {
      set(state => {
        const s = sessionOf(state.bySession, sessionKey)
        const bTabs = s.tabs.filter(t => t.dock === 'bottom')
        const activeBottomTabId =
          s.activeBottomTabId && bTabs.some(t => t.id === s.activeBottomTabId)
            ? s.activeBottomTabId
            : bTabs[bTabs.length - 1]?.id ?? null
        const bySession = {
          ...state.bySession,
          [sessionKey]: { ...s, bottomOpen: true, activeBottomTabId },
        }
        persistToStorage(bySession, state.bottomHeight)
        return { bySession }
      })
      return
    }
    get().openTerminal(sessionKey, { cwd, dock: 'bottom' })
  },

  openTerminal: (sessionKey, opts) => {
    const dock: TerminalDock = opts.dock ?? 'bottom'
    let createdId = ''
    set(state => {
      const cur = sessionOf(state.bySession, sessionKey)
      const dockTabs = cur.tabs.filter(t => t.dock === dock)
      if (opts.reuse && dockTabs.length > 0) {
        const activeKey = dock === 'bottom' ? 'activeBottomTabId' : 'activeSideTabId'
        const target = dockTabs.find(t => t.id === cur[activeKey]) ?? dockTabs[0]!
        createdId = target.id
        const next: SessionTerminalState = {
          ...cur,
          [activeKey]: target.id,
          ...(dock === 'bottom' ? { bottomOpen: true } : {}),
        }
        const bySession = { ...state.bySession, [sessionKey]: next }
        persistToStorage(bySession, state.bottomHeight)
        return { bySession }
      }
      if (cur.tabs.length >= MAX_TABS_PER_SESSION) {
        createdId = dockTabs[dockTabs.length - 1]?.id ?? ''
        return state
      }
      const tab: TerminalTab = {
        id: nextId('mt-tab'),
        runtimeId: nextId('mterm'),
        dock,
        cwd: opts.cwd,
        ordinal: cur.nextOrdinal,
        status: 'live',
        ...(opts.profile ? { profile: opts.profile } : {}),
        ...(opts.mode === 'cli' ? { mode: 'cli' } : {}),
        ...(opts.cliArgs && opts.cliArgs.length > 0 ? { cliArgs: opts.cliArgs } : {}),
        createdAt: Date.now(),
      }
      createdId = tab.id
      const next: SessionTerminalState = {
        ...cur,
        tabs: [...cur.tabs, tab],
        nextOrdinal: cur.nextOrdinal + 1,
        ...(dock === 'bottom'
          ? { activeBottomTabId: tab.id, bottomOpen: true }
          : { activeSideTabId: tab.id }),
      }
      const bySession = { ...state.bySession, [sessionKey]: next }
      persistToStorage(bySession, state.bottomHeight)
      return { bySession }
    })
    return createdId
  },

  activateTab: (sessionKey, tabId) => {
    set(state => {
      const cur = sessionOf(state.bySession, sessionKey)
      const tab = cur.tabs.find(t => t.id === tabId)
      if (!tab) return state
      const activeKey = tab.dock === 'bottom' ? 'activeBottomTabId' : 'activeSideTabId'
      if (cur[activeKey] === tabId && (tab.dock !== 'bottom' || cur.bottomOpen)) return state
      const next: SessionTerminalState = {
        ...cur,
        [activeKey]: tabId,
        ...(tab.dock === 'bottom' ? { bottomOpen: true } : {}),
      }
      const bySession = { ...state.bySession, [sessionKey]: next }
      persistToStorage(bySession, state.bottomHeight)
      return { bySession }
    })
  },

  closeTab: (sessionKey, tabId) => get().closeTabs(sessionKey, tabId, 'current'),

  closeTabs: (sessionKey, tabId, scope) => {
    set(state => {
      const cur = sessionOf(state.bySession, sessionKey)
      const target = cur.tabs.find(t => t.id === tabId)
      if (!target) return state
      const dockTabs = cur.tabs.filter(t => t.dock === target.dock)
      const idx = dockTabs.findIndex(t => t.id === tabId)
      const doomed = new Set(
        dockTabs
          .filter((t, i) =>
            scope === 'all' ||
            (scope === 'current' && t.id === tabId) ||
            (scope === 'others' && t.id !== tabId) ||
            (scope === 'right' && i > idx),
          )
          .map(t => t.id),
      )
      if (doomed.size === 0) return state

      const removed = cur.tabs.filter(t => doomed.has(t.id))
      const remaining = cur.tabs.filter(t => !doomed.has(t.id))
      for (const t of removed) destroyTerminalRuntime(t.runtimeId)

      const prevBottom = cur.tabs.filter(t => t.dock === 'bottom')
      const prevSide = cur.tabs.filter(t => t.dock === 'side')
      const nextBottom = remaining.filter(t => t.dock === 'bottom')
      const nextSide = remaining.filter(t => t.dock === 'side')

      const closed = [
        ...cur.closed,
        {
          tabs: removed.map(tab => ({
            tab,
            dockIndex: (tab.dock === 'bottom' ? prevBottom : prevSide).findIndex(x => x.id === tab.id),
          })),
        },
      ].slice(-UNDO_LIMIT)

      const next: SessionTerminalState = {
        ...cur,
        tabs: remaining,
        activeBottomTabId: nextActiveAfterClose(prevBottom, nextBottom, cur.activeBottomTabId),
        activeSideTabId: nextActiveAfterClose(prevSide, nextSide, cur.activeSideTabId),
        bottomOpen: target.dock === 'bottom' && nextBottom.length === 0 ? false : cur.bottomOpen,
        closed,
      }
      const bySession = { ...state.bySession, [sessionKey]: next }
      persistToStorage(bySession, state.bottomHeight)
      return { bySession }
    })
  },

  moveTabToDock: (sessionKey, tabId, targetDock) => {
    set(state => {
      const cur = sessionOf(state.bySession, sessionKey)
      const tab = cur.tabs.find(t => t.id === tabId)
      if (!tab || tab.dock === targetDock) return state
      const prevBottom = cur.tabs.filter(t => t.dock === 'bottom')
      const prevSide = cur.tabs.filter(t => t.dock === 'side')
      const tabs = cur.tabs.map(t => (t.id === tabId ? { ...t, dock: targetDock } : t))
      const nextBottom = tabs.filter(t => t.dock === 'bottom')
      const nextSide = tabs.filter(t => t.dock === 'side')
      const next: SessionTerminalState = {
        ...cur,
        tabs,
        activeBottomTabId:
          targetDock === 'bottom'
            ? tabId
            : nextActiveAfterClose(prevBottom, nextBottom, cur.activeBottomTabId),
        activeSideTabId:
          targetDock === 'side'
            ? tabId
            : nextActiveAfterClose(prevSide, nextSide, cur.activeSideTabId),
        bottomOpen: targetDock === 'bottom' ? true : nextBottom.length === 0 ? false : cur.bottomOpen,
      }
      const bySession = { ...state.bySession, [sessionKey]: next }
      persistToStorage(bySession, state.bottomHeight)
      return { bySession }
    })
  },

  reopenClosedTab: (sessionKey) => {
    let reopenedId: string | null = null
    set(state => {
      const cur = sessionOf(state.bySession, sessionKey)
      if (cur.closed.length === 0) return state
      const lastGroup = cur.closed[cur.closed.length - 1]!
      const nextClosed = cur.closed.slice(0, -1)
      let tabs = [...cur.tabs]
      let activeBottomTabId = cur.activeBottomTabId
      let activeSideTabId = cur.activeSideTabId
      let bottomOpen = cur.bottomOpen
      for (const entry of lastGroup.tabs) {
        const fresh: TerminalTab = {
          ...entry.tab,
          id: nextId('mt-tab'),
          runtimeId: nextId('mterm'),
          status: 'live',
          createdAt: Date.now(),
        }
        tabs = [...tabs, fresh]
        reopenedId = fresh.id
        if (fresh.dock === 'bottom') {
          activeBottomTabId = fresh.id
          bottomOpen = true
        } else {
          activeSideTabId = fresh.id
        }
      }
      const next: SessionTerminalState = {
        ...cur,
        tabs,
        activeBottomTabId,
        activeSideTabId,
        bottomOpen,
        closed: nextClosed,
      }
      const bySession = { ...state.bySession, [sessionKey]: next }
      persistToStorage(bySession, state.bottomHeight)
      return { bySession }
    })
    return reopenedId
  },

  setTerminalStatus: (sessionKey, runtimeId, status) => {
    set(state => {
      const cur = state.bySession[sessionKey]
      if (!cur) return state
      const idx = cur.tabs.findIndex(t => t.runtimeId === runtimeId)
      if (idx < 0 || cur.tabs[idx]!.status === status) return state
      const tabs = cur.tabs.slice()
      tabs[idx] = { ...tabs[idx]!, status }
      return {
        bySession: {
          ...state.bySession,
          [sessionKey]: { ...cur, tabs },
        },
      }
    })
  },

  clearSession: (sessionKey) => {
    set(state => {
      const cur = state.bySession[sessionKey]
      if (!cur) return state
      for (const t of cur.tabs) destroyTerminalRuntime(t.runtimeId)
      const bySession = { ...state.bySession }
      delete bySession[sessionKey]
      persistToStorage(bySession, state.bottomHeight)
      return { bySession }
    })
  },
}))
