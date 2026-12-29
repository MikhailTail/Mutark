/**
 * 手机 & 平板浏览器专属「值守」壳层（MobileShell） —— 深度对齐 cc-haha MobileShell + 移动端工作流
 *
 * 布局模式：
 *   - phone（< 768px）：单栈导航（首页 → 会话 / Swarm / 设置），接入 browser history popstate 支持系统返回手势；
 *   - tablet（>= 768px 且主指针为触控）：左侧 340px 实时任务列表 + 右侧当前会话/设置。
 *
 * 核心体验：
 *   - 首页按「等你决定（琥珀）/ 进行中（蓝脉冲+实时耗时）/ 按项目分组与最近」组织，3s 实时轮询活性；
 *   - 会话使用可续传 WebSocket（resumable=true）+ 回到前台立即 probeOrResume + 3s/10s 防抖连接提示；
 *   - 有待审批工具/AI 提问/执行计划时，底部 `MobileApprovalDock` 原地顶替输入框；
 *   - 顶部一键打开只读工作区文件预览与下载、Swarm 实时协作视图、模型与权限快捷切换 Sheet；
 *   - 零 API Key 落地：新建任务与切模型均仅传 `providerCardId`，由电脑端服务端解析真实密钥。
 */

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import {
  createSession,
  fetchFile,
  listSessions,
  restoreSession,
  uploadAttachmentFile,
  type FileContent,
  type SessionRow,
} from '../../api/client'
import {
  fetchPublicProvidersApi,
  fetchSessionsActivityApi,
  remoteAccessApi,
  type PublicProviderCard,
  type SessionActivityItem,
} from '../../api/mobileConnect'
import { SessionSocket, type WsConnectionState } from '../../api/websocket'
import { createWsHandler, type WsHandler } from '../../api/wsDispatcher'
import { useTheme, type EffectiveTheme, type ThemeChoice } from '../../hooks/useTheme'
import { useActiveBucket, useSessionStore } from '../../stores/sessionStore'
import { useSwarmStore } from '../../stores/swarmStore'
import { useTeamStore } from '../../stores/teamStore'
import { groupChatItems } from '../chat/activityGroupModel'
import { ActivityGroup } from '../chat/ActivityGroup'
import { CompactionDivider } from '../chat/CompactionDivider'
import { MarkdownContent } from '../chat/MarkdownContent'
import { QueuedMessageList } from '../chat/QueuedMessageList'
import { RunningIndicator } from '../chat/RunningIndicator'
import { SubagentGroup } from '../chat/SubagentGroup'
import { TurnChangeSummary } from '../chat/TurnChangeSummary'
import { SwarmPage } from '../swarm/SwarmPage'
import { FilesPanel } from '../workspace/FilesPanel'
import { ImageLightbox, openImageLightbox } from '../../components/ImageLightbox'
import {
  IconArrowUp,
  IconChevronLeft,
  IconFolder,
  IconGlobe,
  IconMic,
  IconMoon,
  IconSearch,
  IconShield,
  IconSmartphone,
  IconSun,
  IconSwarm,
  IconTablet,
  IconWifi,
} from '../../components/icons'
import { useComposerDictation } from '../voiceInput/useComposerDictation'
import { useConnectionNotice } from './connectionNotice'
import { MobileApprovalDock } from './MobileApprovalDock'
import { MobileNewTaskSheet } from './MobileNewTaskSheet'
import { MobileSettingsView } from './MobileSettingsView'
import {
  resolveMobileDeviceKind,
  type MobileDeviceKind,
  type MobileShellLayout,
} from './useMobileShellLayout'

type MobileRoute =
  | { kind: 'home' }
  | { kind: 'session'; sessionId: string }
  | { kind: 'swarm'; sessionId: string }
  | { kind: 'settings' }

type HomeFilter = 'all' | 'waiting' | 'running' | 'recent'

export interface MobileShellProps {
  layout: Exclude<MobileShellLayout, 'desktop'>
  mode: 'remote-public' | 'lan-h5' | 'local-dev'
  baseUrl: string
  token: string
}

function projectName(cwd: string): string {
  const norm = cwd.replace(/\\/g, '/').replace(/\/+$/, '')
  return norm.split('/').filter(Boolean).pop() || cwd || '默认目录'
}

function relativeTime(ts?: number): string {
  if (!ts) return ''
  const diff = Math.max(0, Date.now() - ts)
  const m = Math.floor(diff / 60_000)
  if (m < 1) return '刚刚'
  if (m < 60) return `${m} 分钟前`
  const h = Math.floor(m / 60)
  if (h < 24) return `${h} 小时前`
  const d = new Date(ts)
  return `${d.getMonth() + 1}/${d.getDate()}`
}

function formatElapsed(since: number | null, now: number): string {
  if (!since) return ''
  const secs = Math.max(0, Math.floor((now - since) / 1000))
  const m = Math.floor(secs / 60)
  const s = secs % 60
  return m > 0 ? `${m}分${String(s).padStart(2, '0')}秒` : `${s}秒`
}

const WAITING_LABEL: Record<string, string> = {
  permission: '等你审批工具',
  question: '等你回答提问',
  plan: '等你审批计划',
}

const PERMISSION_LABELS: Record<string, string> = {
  default: '询问权限',
  acceptEdits: '自动接受编辑',
  plan: '计划模式',
  dontAsk: '拒绝未批准',
  bypassPermissions: '跳过权限',
}

export function MobileShell({ layout, mode, baseUrl, token }: MobileShellProps) {
  const { theme, resolvedTheme, setTheme } = useTheme()
  const deviceKind = useMemo<MobileDeviceKind>(() => resolveMobileDeviceKind({ layout }), [layout])
  const followLabel = deviceKind === 'tablet' ? '跟随平板' : '跟随手机'
  const [themeMenuOpen, setThemeMenuOpen] = useState(false)
  const themeMenuRef = useRef<HTMLDivElement | null>(null)
  const [route, setRoute] = useState<MobileRoute>({ kind: 'home' })
  const [sessions, setSessions] = useState<SessionRow[]>([])
  const [activityMap, setActivityMap] = useState<Record<string, SessionActivityItem>>({})
  const [providers, setProviders] = useState<PublicProviderCard[]>([])
  const [defaultProviderId, setDefaultProviderId] = useState<string | null>(null)
  const [searchOpen, setSearchOpen] = useState(false)
  const [searchQuery, setSearchQuery] = useState('')
  const [filter, setFilter] = useState<HomeFilter>('all')
  const [newTaskOpen, setNewTaskOpen] = useState(false)
  const [newTaskDir, setNewTaskDir] = useState<string | undefined>(undefined)
  const [nowTick, setNowTick] = useState(Date.now())
  const [wsState, setWsState] = useState<WsConnectionState>('offline')
  const [wsFailures, setWsFailures] = useState(0)
  const [foregroundTick, setForegroundTick] = useState(0)

  const socketsRef = useRef<Map<string, SessionSocket>>(new Map())
  const handlersRef = useRef<Map<string, WsHandler>>(new Map())
  const lastProbeAtRef = useRef(0)

  /** 手机端按 LRU 保持最多 2 条活跃 WS，防止反复切会话泄漏连接并触达服务端 8 连接上限 */
  const pruneMobileSockets = useCallback((keepSessionId: string) => {
    const socks = socketsRef.current
    const handlers = handlersRef.current
    const MAX_MOBILE_SOCKETS = 2
    if (socks.size <= MAX_MOBILE_SOCKETS) return
    for (const sid of [...socks.keys()]) {
      if (socks.size <= MAX_MOBILE_SOCKETS) break
      if (sid === keepSessionId) continue
      const stale = socks.get(sid)
      socks.delete(sid)
      stale?.close()
      const h = handlers.get(sid)
      handlers.delete(sid)
      h?.dispose()
    }
  }, [])

  const activeSessionId = route.kind === 'session' || route.kind === 'swarm' ? route.sessionId : null

  // 点击外部自动收起顶部主题选择浮层
  useEffect(() => {
    if (!themeMenuOpen) return
    const onPointerDown = (e: PointerEvent) => {
      if (themeMenuRef.current && !themeMenuRef.current.contains(e.target as Node)) {
        setThemeMenuOpen(false)
      }
    }
    document.addEventListener('pointerdown', onPointerDown)
    return () => document.removeEventListener('pointerdown', onPointerDown)
  }, [themeMenuOpen])

  // 接入浏览器返回手势（phone 模式：进入子页 pushState，系统侧滑/物理返回 popstate 回到上一层）
  const pushRoute = useCallback(
    (next: MobileRoute) => {
      setRoute(prev => {
        if (layout === 'phone' && prev.kind !== next.kind) {
          try {
            window.history.pushState({ mutarkMobileRoute: next }, '')
          } catch {
            /* ignore */
          }
        }
        return next
      })
    },
    [layout],
  )

  const goBack = useCallback(() => {
    setRoute(prev => {
      if (prev.kind === 'swarm') return { kind: 'session', sessionId: prev.sessionId }
      return { kind: 'home' }
    })
  }, [])

  useEffect(() => {
    if (layout !== 'phone') return
    const onPop = (e: PopStateEvent) => {
      const saved = (e.state as { mutarkMobileRoute?: MobileRoute } | null)?.mutarkMobileRoute
      if (saved && typeof saved.kind === 'string') setRoute(saved)
      else setRoute({ kind: 'home' })
    }
    window.addEventListener('popstate', onPop)
    return () => window.removeEventListener('popstate', onPop)
  }, [layout])

  // 拉取脱敏供应商目录
  useEffect(() => {
    useSessionStore.getState().setBaseUrl(baseUrl)
    void fetchPublicProvidersApi(baseUrl)
      .then(cat => {
        setProviders(cat.providers)
        setDefaultProviderId(cat.defaultId)
      })
      .catch(() => {})
  }, [baseUrl])

  // 轮询会话列表与实时活性（前台每 3s 刷新，后台暂停省电）
  const refreshHome = useCallback(async () => {
    try {
      const [list, act] = await Promise.all([listSessions(baseUrl), fetchSessionsActivityApi(baseUrl)])
      setSessions(list)
      const map: Record<string, SessionActivityItem> = {}
      for (const item of act.items) map[item.sessionId] = item
      setActivityMap(map)
    } catch {
      /* 下次轮询恢复 */
    }
  }, [baseUrl])

  useEffect(() => {
    void refreshHome()
    const poll = setInterval(() => {
      if (document.visibilityState === 'visible') void refreshHome()
    }, 3000)
    const clock = setInterval(() => setNowTick(Date.now()), 1000)
    return () => {
      clearInterval(poll)
      clearInterval(clock)
    }
  }, [refreshHome])

  // 手机切回前台 / 网络恢复时防抖探活当前会话 WS（600ms 内合并重复触发，避免 iOS 同时派发 visibilitychange + online 互相打断）
  useEffect(() => {
    const onVisible = () => {
      if (document.visibilityState !== 'visible') return
      const now = Date.now()
      if (now - lastProbeAtRef.current < 600) return
      lastProbeAtRef.current = now
      setForegroundTick(n => n + 1)
      void refreshHome()
      if (activeSessionId) {
        socketsRef.current.get(activeSessionId)?.probeOrResume()
      }
    }
    document.addEventListener('visibilitychange', onVisible)
    window.addEventListener('online', onVisible)
    return () => {
      document.removeEventListener('visibilitychange', onVisible)
      window.removeEventListener('online', onVisible)
    }
  }, [activeSessionId, refreshHome])

  // 卸载时关闭全部 WS
  useEffect(() => {
    const socks = socketsRef.current
    const handlers = handlersRef.current
    return () => {
      for (const s of socks.values()) s.close()
      socks.clear()
      for (const h of handlers.values()) h.dispose()
      handlers.clear()
    }
  }, [])

  // 打开会话并建立可续传 WS
  const openSession = useCallback(
    async (sessionId: string) => {
      const row = sessions.find(s => s.id === sessionId)
      await restoreSession(baseUrl, sessionId).catch(() => false)
      useSessionStore.getState().openSession(sessionId, row?.title || '新对话', row?.model)
      useSessionStore.getState().setActive(sessionId)

      let sock = socketsRef.current.get(sessionId)
      if (!sock) {
        const handler = createWsHandler(sessionId)
        handlersRef.current.set(sessionId, handler)
        sock = new SessionSocket(baseUrl, sessionId, handler, token, {
          resumable: true,
          resolveWsTicket:
            mode === 'remote-public' ? () => remoteAccessApi.wsTicket(sessionId).then(r => r.ticket) : undefined,
          onConnectionChange: (st, failCount) => {
            if (useSessionStore.getState().activeId === sessionId) {
              setWsState(st)
              setWsFailures(failCount)
            }
          },
        })
        socketsRef.current.set(sessionId, sock)
        pruneMobileSockets(sessionId)
        sock.connect()
      } else {
        // 刷新 LRU 顺序并同步真实连接状态，不盲目覆盖为 ready
        socketsRef.current.delete(sessionId)
        socketsRef.current.set(sessionId, sock)
        setWsState(sock.getState())
        setWsFailures(sock.getFailures())
        sock.probeOrResume()
      }
      pushRoute({ kind: 'session', sessionId })
    },
    [baseUrl, token, sessions, pushRoute, pruneMobileSockets],
  )

  const handleCreateTask = useCallback(
    async (opts: {
      cwd: string
      providerCardId?: string
      model?: string
      permissionMode: string
      initialPrompt: string
    }) => {
      const sessionId = await createSession(baseUrl, {
        cwd: opts.cwd,
        providerCardId: opts.providerCardId,
        model: opts.model,
        permissionMode: opts.permissionMode,
      })
      await refreshHome()
      useSessionStore.getState().openSession(sessionId, opts.initialPrompt.slice(0, 32) || '新任务', opts.model, opts.providerCardId)
      useSessionStore.getState().setActive(sessionId)
      const handler = createWsHandler(sessionId)
      handlersRef.current.set(sessionId, handler)
      const sock = new SessionSocket(baseUrl, sessionId, handler, token, {
        resumable: true,
        resolveWsTicket:
          mode === 'remote-public' ? () => remoteAccessApi.wsTicket(sessionId).then(r => r.ticket) : undefined,
        onConnectionChange: (st, failCount) => {
          if (useSessionStore.getState().activeId === sessionId) {
            setWsState(st)
            setWsFailures(failCount)
          }
        },
      })
      socketsRef.current.set(sessionId, sock)
      pruneMobileSockets(sessionId)
      sock.connect()
      if (opts.initialPrompt) {
        sock.send({ type: 'user_message', text: opts.initialPrompt })
      }
      pushRoute({ kind: 'session', sessionId })
    },
    [baseUrl, token, refreshHome, pushRoute, pruneMobileSockets],
  )

  // 首页任务分组与计数
  const { waitingList, runningList, recentList, projectGroups, counts } = useMemo(() => {
    const q = searchQuery.trim().toLowerCase()
    const filtered = sessions
      .filter(s => !q || (s.title || '').toLowerCase().includes(q) || (s.cwd || '').toLowerCase().includes(q))
      .sort((a, b) => (b.updatedAt ?? 0) - (a.updatedAt ?? 0))

    const waiting: SessionRow[] = []
    const running: SessionRow[] = []
    const recent: SessionRow[] = []
    for (const s of filtered) {
      const act = activityMap[s.id]
      if (act?.status === 'waiting') waiting.push(s)
      else if (act?.status === 'running') running.push(s)
      else recent.push(s)
    }

    const visibleForGroups =
      filter === 'waiting'
        ? waiting
        : filter === 'running'
          ? running
          : filter === 'recent'
            ? recent
            : filtered

    const byProject = new Map<string, SessionRow[]>()
    for (const s of visibleForGroups) {
      const k = s.cwd || '.'
      const arr = byProject.get(k) ?? []
      arr.push(s)
      byProject.set(k, arr)
    }

    return {
      waitingList: waiting,
      runningList: running,
      recentList: recent,
      projectGroups: [...byProject.entries()].map(([cwd, rows]) => ({ cwd, name: projectName(cwd), rows })),
      counts: { all: filtered.length, waiting: waiting.length, running: running.length, recent: recent.length },
    }
  }, [sessions, activityMap, searchQuery, filter])

  const defaultProvider = providers.find(p => p.id === defaultProviderId) ?? providers[0]
  const activeRow = activeSessionId ? sessions.find(s => s.id === activeSessionId) ?? null : null
  const activeSock = activeSessionId ? socketsRef.current.get(activeSessionId) ?? null : null

  const renderHomePane = () => (
    <div className="m-home">
      <header className="m-home-top">
        <div className="m-home-brand">
          <img className="m-brand-mark" src="./icon-256.png" alt="Mutark" />
          <div>
            <h1>Mutark</h1>
            <div className="m-home-conn-sub">
              <span className="m-dot ok" />
              <span>
                {mode === 'remote-public' ? 'Cloudflare 外出连接' : '同一 Wi-Fi 直连'}
                {defaultProvider?.defaultModel ? ` · ${defaultProvider.defaultModel}` : ''}
              </span>
            </div>
          </div>
        </div>
        <div className="m-home-actions">
          <div className="m-theme-menu-wrap" ref={themeMenuRef}>
            <button
              type="button"
              className={`m-icon-btn ${themeMenuOpen ? 'active' : ''}`}
              aria-label="切换主题"
              aria-expanded={themeMenuOpen}
              onClick={() => setThemeMenuOpen(v => !v)}
            >
              {theme === 'system' ? (
                deviceKind === 'tablet' ? <IconTablet size={17} /> : <IconSmartphone size={17} />
              ) : theme === 'dark' ? (
                <IconMoon size={17} />
              ) : (
                <IconSun size={17} />
              )}
            </button>
            {themeMenuOpen && (
              <div className="m-theme-popover" role="menu" aria-label="外观主题">
                {(
                  [
                    [
                      'system',
                      deviceKind === 'tablet' ? <IconTablet size={15} /> : <IconSmartphone size={15} />,
                      followLabel,
                      resolvedTheme === 'dark' ? '当前深色' : '当前浅色',
                    ],
                    ['light', <IconSun size={15} />, '浅色模式', '明亮清爽'],
                    ['dark', <IconMoon size={15} />, '深色模式', '夜间护眼'],
                  ] as const
                ).map(([val, icon, label, sub]) => (
                  <button
                    key={val}
                    type="button"
                    role="menuitemradio"
                    aria-checked={theme === val}
                    className={`m-theme-popover-item ${theme === val ? 'active' : ''}`}
                    onClick={() => {
                      setTheme(val)
                      setThemeMenuOpen(false)
                    }}
                  >
                    <span className="m-theme-popover-ico">{icon}</span>
                    <span className="m-theme-popover-text">
                      <strong>{label}</strong>
                      <small>{sub}</small>
                    </span>
                    {theme === val && <span className="m-theme-popover-check">✓</span>}
                  </button>
                ))}
              </div>
            )}
          </div>
          <button
            type="button"
            className="m-icon-btn"
            aria-label="搜索会话"
            onClick={() => setSearchOpen(v => !v)}
          >
            <IconSearch size={18} />
          </button>
          <button
            type="button"
            className="m-icon-btn"
            aria-label="设置"
            onClick={() => pushRoute({ kind: 'settings' })}
          >
            ⚙
          </button>
        </div>
      </header>

      {searchOpen && (
        <div className="m-search-bar">
          <input
            autoFocus
            value={searchQuery}
            placeholder="搜索任务标题或项目目录…"
            onChange={e => setSearchQuery(e.target.value)}
          />
          {searchQuery && (
            <button type="button" className="m-text-btn" onClick={() => setSearchQuery('')}>
              清空
            </button>
          )}
        </div>
      )}

      {/* 状态筛选胶囊 */}
      <div className="m-filter-pills" role="tablist">
        {(
          [
            ['all', `全部 ${counts.all}`],
            ['waiting', `等你决定 ${counts.waiting}`],
            ['running', `进行中 ${counts.running}`],
            ['recent', `最近 ${counts.recent}`],
          ] as Array<[HomeFilter, string]>
        ).map(([key, label]) => (
          <button
            key={key}
            type="button"
            role="tab"
            aria-selected={filter === key}
            className={`m-pill-btn ${filter === key ? 'active' : ''} ${key === 'waiting' && counts.waiting > 0 ? 'warn' : ''}`}
            onClick={() => setFilter(key)}
          >
            {label}
          </button>
        ))}
      </div>

      <div className="m-home-scroll">
        {/* 等你决定：高优先级置顶 */}
        {(filter === 'all' || filter === 'waiting') && waitingList.length > 0 && (
          <section className="m-home-section">
            <div className="m-section-head warn">
              <span className="m-dot warn" />
              <span>等你决定（{waitingList.length}）</span>
            </div>
            <div className="m-sess-card-list">
              {waitingList.map(s => {
                const act = activityMap[s.id]
                return (
                  <button
                    key={s.id}
                    type="button"
                    className={`m-sess-card waiting ${activeSessionId === s.id ? 'selected' : ''}`}
                    onClick={() => void openSession(s.id)}
                  >
                    <div className="m-sess-card-top">
                      <strong>{s.title || '新对话'}</strong>
                      <span className="m-tag warn">
                        {WAITING_LABEL[act?.waitingKind ?? 'permission'] ?? '等待处理'}
                        {act && act.pendingCount > 1 ? ` ×${act.pendingCount}` : ''}
                      </span>
                    </div>
                    <div className="m-sess-card-meta">
                      <span>{projectName(s.cwd)}</span>
                      <span>·</span>
                      <span>{relativeTime(s.updatedAt)}</span>
                    </div>
                  </button>
                )
              })}
            </div>
          </section>
        )}

        {/* 进行中 */}
        {(filter === 'all' || filter === 'running') && runningList.length > 0 && (
          <section className="m-home-section">
            <div className="m-section-head info">
              <span className="m-dot info pulse" />
              <span>进行中（{runningList.length}）</span>
            </div>
            <div className="m-sess-card-list">
              {runningList.map(s => {
                const act = activityMap[s.id]
                const elapsed = formatElapsed(act?.runningSince ?? null, nowTick)
                return (
                  <button
                    key={s.id}
                    type="button"
                    className={`m-sess-card running ${activeSessionId === s.id ? 'selected' : ''}`}
                    onClick={() => void openSession(s.id)}
                  >
                    <div className="m-sess-card-top">
                      <strong>{s.title || '新对话'}</strong>
                      <span className="m-tag info">
                        {act?.swarmActive
                          ? 'Swarm 协作中'
                          : act && act.activeSubagents > 0
                            ? `${act.activeSubagents} 个子代理`
                            : '执行中'}
                        {elapsed ? ` · ${elapsed}` : ''}
                      </span>
                    </div>
                    <div className="m-sess-card-meta">
                      <span>{projectName(s.cwd)}</span>
                      {s.model && (
                        <>
                          <span>·</span>
                          <span>{s.model}</span>
                        </>
                      )}
                    </div>
                  </button>
                )
              })}
            </div>
          </section>
        )}

        {/* 按项目分组列表 */}
        {projectGroups.length === 0 ? (
          <div className="m-empty-state">
            <p>{searchQuery ? `未找到匹配「${searchQuery}」的任务` : '电脑上还没有会话，点右下角「新任务」开始。'}</p>
          </div>
        ) : (
          projectGroups.map(group => (
            <section key={group.cwd} className="m-home-section">
              <div className="m-project-head">
                <div className="m-project-title">
                  <IconFolder size={14} />
                  <span>{group.name}</span>
                  <small>{group.rows.length}</small>
                </div>
                <button
                  type="button"
                  className="m-text-btn"
                  onClick={() => {
                    setNewTaskDir(group.cwd)
                    setNewTaskOpen(true)
                  }}
                >
                  ＋ 新建
                </button>
              </div>
              <div className="m-sess-list">
                {group.rows.map(s => {
                  const act = activityMap[s.id]
                  return (
                    <button
                      key={s.id}
                      type="button"
                      className={`m-sess-row ${activeSessionId === s.id ? 'selected' : ''}`}
                      onClick={() => void openSession(s.id)}
                    >
                      <span
                        className={`m-dot ${
                          act?.status === 'waiting' ? 'warn' : act?.status === 'running' ? 'info pulse' : 'idle'
                        }`}
                      />
                      <div className="m-sess-row-body">
                        <div className="m-sess-row-title">{s.title || '新对话'}</div>
                        <div className="m-sess-row-sub">
                          <span>{relativeTime(s.updatedAt)}</span>
                          {act?.swarmActive && <span className="m-tag info">Swarm</span>}
                          {s.model && <span className="m-mono-dim">{s.model}</span>}
                        </div>
                      </div>
                    </button>
                  )
                })}
              </div>
            </section>
          ))
        )}
      </div>

      {/* 底部悬浮「新建任务」按钮 */}
      <button
        type="button"
        className="m-fab"
        onClick={() => {
          setNewTaskDir(undefined)
          setNewTaskOpen(true)
        }}
      >
        ＋ 新任务
      </button>
    </div>
  )

  const renderDetailPane = () => {
    if (route.kind === 'settings') {
      return (
        <div className="m-detail-page">
          <header className="m-topbar">
            {layout === 'phone' && (
              <button type="button" className="m-back-btn" onClick={goBack} aria-label="返回首页">
                <IconChevronLeft size={20} />
              </button>
            )}
            <div className="m-topbar-title">
              <h2>设置</h2>
            </div>
          </header>
          <MobileSettingsView
            baseUrl={baseUrl}
            mode={mode}
            deviceKind={deviceKind}
            theme={theme}
            resolvedTheme={resolvedTheme}
            setTheme={setTheme}
          />
        </div>
      )
    }

    if (route.kind === 'swarm' && activeSock) {
      return (
        <div className="m-detail-page">
          <SwarmPage
            sessionId={route.sessionId}
            baseUrl={baseUrl}
            modelChoices={providers.flatMap(p => (p.models?.length ? p.models : p.defaultModel ? [p.defaultModel] : []))}
            onBack={() => setRoute({ kind: 'session', sessionId: route.sessionId })}
            send={msg => activeSock.send(msg)}
          />
        </div>
      )
    }

    if (route.kind === 'session' && activeSessionId) {
      return (
        <MobileChatView
          layout={layout}
          mode={mode}
          baseUrl={baseUrl}
          sessionId={activeSessionId}
          sessionRow={activeRow}
          activity={activityMap[activeSessionId]}
          socket={activeSock}
          wsState={wsState}
          wsFailures={wsFailures}
          foregroundTick={foregroundTick}
          providers={providers}
          deviceKind={deviceKind}
          theme={theme}
          resolvedTheme={resolvedTheme}
          setTheme={setTheme}
          onBack={layout === 'phone' ? goBack : undefined}
          onOpenSwarm={() => pushRoute({ kind: 'swarm', sessionId: activeSessionId })}
        />
      )
    }

    return (
      <div className="m-tablet-placeholder">
        <img className="m-brand-mark lg" src="./icon-256.png" alt="Mutark" />
        <h3>选择左侧任务，或点击「新任务」开始</h3>
        <p>电脑端执行任务，手机随时值守查看进度与审批。</p>
      </div>
    )
  }

  return (
    <div className={`m-shell ${layout}`} data-layout={layout}>
      {layout === 'tablet' ? (
        <>
          <aside className="m-tablet-sidebar">{renderHomePane()}</aside>
          <main className="m-tablet-main">{renderDetailPane()}</main>
        </>
      ) : route.kind === 'home' ? (
        renderHomePane()
      ) : (
        renderDetailPane()
      )}

      <MobileNewTaskSheet
        open={newTaskOpen}
        baseUrl={baseUrl}
        initialWorkDir={newTaskDir}
        providers={providers}
        defaultProviderId={defaultProviderId}
        defaultPermissionMode="default"
        onClose={() => setNewTaskOpen(false)}
        onCreate={handleCreateTask}
      />
      <ImageLightbox />
    </div>
  )
}

// ===========================================================================
// 手机端会话主视图（流式消息 + 拇指区审批 Dock + 可续传防抖 + 文件只读预览/下载）
// ===========================================================================

function MobileChatView({
  mode,
  baseUrl,
  sessionId,
  sessionRow,
  activity,
  socket,
  wsState,
  wsFailures,
  foregroundTick,
  providers,
  deviceKind,
  theme,
  resolvedTheme,
  setTheme,
  onBack,
  onOpenSwarm,
}: {
  layout: Exclude<MobileShellLayout, 'desktop'>
  mode: 'remote-public' | 'lan-h5' | 'local-dev'
  baseUrl: string
  sessionId: string
  sessionRow: SessionRow | null
  activity?: SessionActivityItem
  socket: SessionSocket | null
  wsState: WsConnectionState
  wsFailures: number
  foregroundTick: number
  providers: PublicProviderCard[]
  deviceKind: MobileDeviceKind
  theme: ThemeChoice
  resolvedTheme: EffectiveTheme
  setTheme: (t: ThemeChoice) => void
  onBack?: () => void
  onOpenSwarm: () => void
}) {
  const bucket = useActiveBucket()
  const swarmBucket = useSwarmStore(s => s.buckets[sessionId])
  const notice = useConnectionNotice(wsState, wsFailures, foregroundTick)
  const [input, setInput] = useState('')
  const [attachments, setAttachments] = useState<Array<{ name: string; mimeType: string; dataUrl?: string; file?: File; size?: number }>>([])
  const [filesOpen, setFilesOpen] = useState(false)
  const [previewFile, setPreviewFile] = useState<FileContent | null>(null)
  const [previewErr, setPreviewErr] = useState<string | null>(null)
  const [controlsOpen, setControlsOpen] = useState(false)
  const [currentModel, setCurrentModel] = useState(sessionRow?.model || '')
  const [currentPermMode, setCurrentPermMode] = useState(sessionRow?.permissionMode || 'default')
  const [sending, setSending] = useState(false)
  const [voiceTip, setVoiceTip] = useState<string | null>(null)
  const [showScrollLatest, setShowScrollLatest] = useState(false)
  const scrollRef = useRef<HTMLDivElement | null>(null)
  const fileInputRef = useRef<HTMLInputElement | null>(null)
  const composerRef = useRef<HTMLTextAreaElement | null>(null)

  const updateScrollLatest = useCallback(() => {
    const el = scrollRef.current
    if (!el) return setShowScrollLatest(false)
    const distFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight
    setShowScrollLatest(distFromBottom > 56)
  }, [])

  const scrollToLatest = useCallback(() => {
    const el = scrollRef.current
    if (!el) return
    el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' })
  }, [])

  const dictation = useComposerDictation({
    baseUrl,
    textareaRef: composerRef,
    value: input,
    onChange: setInput,
  })

  // 输入框随内容自动增高（单行锁死 40px 与左右按钮齐平，避免占位文字换行溢出到底部）
  useLayoutEffect(() => {
    const el = composerRef.current
    if (!el) return
    if (!input) {
      el.style.height = '40px'
      el.style.overflowY = 'hidden'
      return
    }
    el.style.height = '40px'
    const next = Math.min(120, Math.max(40, el.scrollHeight))
    el.style.height = `${next}px`
    el.style.overflowY = el.scrollHeight > 120 ? 'auto' : 'hidden'
  }, [input])

  useEffect(() => {
    setCurrentModel(sessionRow?.model || '')
    setCurrentPermMode(sessionRow?.permissionMode || 'default')
  }, [sessionId, sessionRow?.model, sessionRow?.permissionMode])

  const segments = useMemo(() => groupChatItems(bucket.items), [bucket.items])
  const isRunning = ['building_context', 'model_streaming', 'dispatching_tools', 'compacting', 'awaiting_permission'].includes(
    bucket.runStatus,
  )
  const hasDecision =
    bucket.pendingPermissions.length > 0 || bucket.pendingQuestions.length > 0 || bucket.pendingPlan !== null
  const showSwarmEntry = Boolean(activity?.swarmActive || (swarmBucket && swarmBucket.mode !== 'none'))

  // 新消息到来时若本就在底部则自动跟随滚动，否则即时更新「回到最新」悬浮按钮状态
  useEffect(() => {
    const el = scrollRef.current
    if (!el) return
    const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 180
    if (nearBottom) {
      el.scrollTop = el.scrollHeight
      setShowScrollLatest(false)
    } else {
      updateScrollLatest()
    }
  }, [bucket.items.length, bucket.streamingText, updateScrollLatest])

  // 切换会话、审批区高度或手机软键盘改变视口时同步校验「回到最新」按钮显隐
  useEffect(() => {
    const raf = requestAnimationFrame(updateScrollLatest)
    const el = scrollRef.current
    if (!el || typeof ResizeObserver === 'undefined') return () => cancelAnimationFrame(raf)
    const ro = new ResizeObserver(() => updateScrollLatest())
    ro.observe(el)
    return () => {
      cancelAnimationFrame(raf)
      ro.disconnect()
    }
  }, [sessionId, hasDecision, isRunning, updateScrollLatest])

  const handleSend = async () => {
    const text = input.trim()
    if ((!text && attachments.length === 0) || !socket || sending) return
    setSending(true)
    try {
      const prepared: Array<{ name: string; mimeType?: string; dataUrl?: string; path?: string; size?: number }> = []
      for (const att of attachments) {
        if (att.dataUrl) {
          prepared.push({ name: att.name, mimeType: att.mimeType, dataUrl: att.dataUrl, size: att.size })
        } else if (att.file) {
          const uploaded = await uploadAttachmentFile(baseUrl, sessionId, att.file)
          prepared.push({ name: uploaded.name, mimeType: uploaded.mimeType, path: uploaded.path, size: uploaded.size })
        }
      }
      socket.send({
        type: 'user_message',
        text: text || '请查看附件',
        ...(prepared.length > 0 ? { attachments: prepared } : {}),
      })
      setInput('')
      setAttachments([])
    } catch (err) {
      useSessionStore.getState().addSystem(sessionId, `发送失败：${(err as Error).message}`)
    } finally {
      setSending(false)
    }
  }

  const handleFilePick = (fileList: FileList | null) => {
    if (!fileList) return
    for (const file of Array.from(fileList).slice(0, 6)) {
      if (file.type.startsWith('image/') && file.size <= 10 * 1024 * 1024) {
        const reader = new FileReader()
        reader.onload = () => {
          setAttachments(prev => [
            ...prev,
            { name: file.name, mimeType: file.type, dataUrl: String(reader.result), size: file.size },
          ])
        }
        reader.readAsDataURL(file)
      } else {
        setAttachments(prev => [...prev, { name: file.name, mimeType: file.type || 'application/octet-stream', file, size: file.size }])
      }
    }
  }

  const openWorkspaceFile = async (relPath: string) => {
    setPreviewErr(null)
    setPreviewFile(null)
    try {
      const content = await fetchFile(baseUrl, sessionId, relPath)
      setPreviewFile(content)
    } catch (e) {
      setPreviewErr((e as Error).message)
    }
  }

  const downloadPreviewFile = () => {
    if (!previewFile) return
    const blob = previewFile.text !== null
      ? new Blob([previewFile.text], { type: 'text/plain;charset=utf-8' })
      : null
    const href = blob ? URL.createObjectURL(blob) : previewFile.dataUrl
    if (!href) return
    const a = document.createElement('a')
    a.href = href
    a.download = previewFile.name
    document.body.appendChild(a)
    a.click()
    a.remove()
    if (blob) setTimeout(() => URL.revokeObjectURL(href), 5000)
  }

  const subtitleText = (() => {
    if (notice.label) {
      if (wsState === 'pairing_required') return '授权已失效，请重新配对'
      if (wsState === 'resuming') return '正在恢复连接…'
      if (wsState === 'reconnecting') return '连接中断，正在重连…'
      return '正在连接…'
    }
    if (hasDecision) return '等待你的决定'
    if (isRunning) return '电脑正在执行…'
    return [sessionRow ? projectName(sessionRow.cwd) : '', currentModel].filter(Boolean).join(' · ')
  })()

  return (
    <div className="m-chat-page">
      <header className="m-topbar">
        {onBack && (
          <button type="button" className="m-back-btn" onClick={onBack} aria-label="返回列表">
            <IconChevronLeft size={20} />
          </button>
        )}
        <div className="m-topbar-title">
          <h2>{sessionRow?.title || '会话'}</h2>
          <div className={`m-topbar-sub ${hasDecision ? 'warn' : isRunning ? 'info' : ''}`}>
            {subtitleText}
          </div>
        </div>
        <div className="m-topbar-actions">
          {showSwarmEntry && (
            <button type="button" className="m-icon-btn" onClick={onOpenSwarm} title="Swarm 协作">
              <IconSwarm size={17} />
            </button>
          )}
          <button
            type="button"
            className="m-icon-btn"
            onClick={() => {
              setPreviewFile(null)
              setPreviewErr(null)
              setFilesOpen(true)
            }}
            title="工作区文件"
          >
            <IconFolder size={17} />
          </button>
          <button type="button" className="m-icon-btn" onClick={() => setControlsOpen(true)} title="模型与权限">
            <IconShield size={17} />
          </button>
        </div>
      </header>

      {/* 防抖连接提示横幅（正常短暂切后台不闪烁；连续失败 >= 3 次时给出临时域名可能已变更的明确引导） */}
      {notice.banner && (
        <div className={`m-conn-banner ${wsState === 'pairing_required' ? 'err' : 'warn'}`} role="status">
          <span>
            {wsState === 'pairing_required'
              ? '这台手机的访问授权已失效或被撤销，请重新扫码配对。'
              : mode === 'remote-public' && wsFailures >= 3
                ? '连接多次失败：若电脑端重启了「快速连接」，临时域名会变更，请在电脑重新扫码（或切换固定域名）。'
                : '与电脑的连接暂时断开，正在自动重连…'}
          </span>
          {wsState === 'pairing_required' ? (
            <button type="button" className="m-btn primary sm" onClick={() => window.location.reload()}>
              重新配对
            </button>
          ) : (
            <button type="button" className="m-btn secondary sm" onClick={() => socket?.forceReconnect()}>
              立即重试
            </button>
          )}
        </div>
      )}

      {/* 消息流 + 悬浮「↓ 回到最新」按钮（对齐桌面端设计） */}
      <div className="m-chat-scroll-shell">
      <div className="m-chat-scroll" ref={scrollRef} onScroll={updateScrollLatest}>
        {segments.length === 0 && !bucket.streamingText && (
          <div className="m-empty-state">
            <p>发送消息开始与电脑上的 Mutark 协作，电脑上正在运行的进度也会实时同步到这里。</p>
          </div>
        )}

        {segments.map((seg, idx) => {
          const isLast = idx === segments.length - 1
          if ('items' in seg) {
            if (seg.kind === 'agents') {
              return (
                <SubagentGroup
                  key={seg.id}
                  items={seg.items}
                  live={isLast && isRunning}
                  onStopAgent={agentId => socket?.send({ type: 'stop_agent', agentId })}
                />
              )
            }
            return <ActivityGroup key={seg.id} items={seg.items} live={isLast && isRunning} />
          }
          const it = seg
          if (it.kind === 'context_compacted') {
            return <CompactionDivider key={it.id} item={it} />
          }
          if (it.kind === 'user') {
            return (
              <div key={it.id} className="m-msg user">
                {it.attachments && it.attachments.length > 0 && (
                  <div className="m-msg-atts">
                    {it.attachments.map((att, i) =>
                      att.dataUrl ? (
                        <img
                          key={i}
                          src={att.dataUrl}
                          alt={att.name}
                          onClick={() => openImageLightbox(att.dataUrl!, att.name)}
                        />
                      ) : (
                        <span key={i} className="m-att-chip">{att.name}</span>
                      ),
                    )}
                  </div>
                )}
                <div className="m-msg-bubble">{it.text}</div>
              </div>
            )
          }
          if (it.kind === 'assistant_text') {
            return (
              <div key={it.id} className="m-msg assistant">
                <MarkdownContent content={it.text ?? ''} />
              </div>
            )
          }
          if (it.kind === 'system' || it.kind === 'notice') {
            return (
              <div key={it.id} className={`m-msg-notice ${it.kind}`}>
                {it.text}
              </div>
            )
          }
          return null
        })}

        {bucket.streamingText && (
          <div className="m-msg assistant streaming">
            <MarkdownContent content={bucket.streamingText} streaming />
          </div>
        )}

        <RunningIndicator bucket={bucket} />

        {bucket.items.length > 0 && !isRunning && <TurnChangeSummary items={bucket.items} />}
      </div>
      {showScrollLatest && (
        <button
          type="button"
          className="m-scroll-latest-btn"
          onClick={scrollToLatest}
          title="回到最新消息"
          aria-label="回到最新"
        >
          <svg
            width="14"
            height="14"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="2.1"
            strokeLinecap="round"
            strokeLinejoin="round"
            aria-hidden="true"
          >
            <path d="M12 5v14M6 13l6 6 6-6" />
          </svg>
          <span>回到最新</span>
        </button>
      )}
      </div>

      {/* 排队消息列表 */}
      {bucket.queue.items.length > 0 && (
        <div className="m-queue-wrap">
          <QueuedMessageList
            items={bucket.queue.items}
            paused={bucket.queue.paused}
            onAction={(action, id, text) => socket?.send({ type: 'queue_action', action, id, text })}
          />
        </div>
      )}

      {/* 底部区域：有待决定项时由 MobileApprovalDock 原地顶替输入框 */}
      <div className="m-chat-footer">
        {hasDecision ? (
          <MobileApprovalDock
            permissions={bucket.pendingPermissions}
            questions={bucket.pendingQuestions}
            plan={bucket.pendingPlan}
            onPermissionDecision={(requestId, allowed, opts) => {
              const scope = opts?.rememberScope ?? (opts?.allowSession ? 'session' : undefined)
              socket?.send({
                type: 'permission_response',
                payload: {
                  requestId,
                  allowed,
                  ...(scope ? { rememberScope: scope, alwaysAllow: scope === 'session' } : {}),
                  ...(opts?.rememberRule ? { rememberRule: opts.rememberRule } : {}),
                  ...(opts?.denyMessage ? { denyMessage: opts.denyMessage } : {}),
                },
              })
              useSessionStore.getState().resolvePermission(sessionId, requestId)
            }}
            onAskSubmit={(requestId, answers, imgs) => {
              socket?.send({
                type: 'ask_user_response',
                payload: { requestId, answers, ...(imgs?.length ? { attachments: imgs } : {}) },
              })
              useSessionStore.getState().resolveQuestion(sessionId, requestId)
            }}
            onAskCancel={requestId => {
              socket?.send({ type: 'ask_user_response', payload: { requestId, answers: [], cancelled: true } })
              useSessionStore.getState().resolveQuestion(sessionId, requestId)
            }}
            onPlanApprove={requestId => {
              socket?.send({ type: 'plan_approval_response', payload: { requestId, approved: true } })
              useSessionStore.getState().setPlan(sessionId, null)
            }}
            onPlanReject={(requestId, feedback) => {
              socket?.send({ type: 'plan_approval_response', payload: { requestId, approved: false, feedback } })
              useSessionStore.getState().setPlan(sessionId, null)
            }}
          />
        ) : (
          <div className="m-composer">
            {voiceTip && <div className="m-voice-tip">{voiceTip}</div>}
            {attachments.length > 0 && (
              <div className="m-att-bar">
                {attachments.map((att, i) => (
                  <span key={i} className="m-att-chip">
                    {att.name}
                    <button
                      type="button"
                      onClick={() => setAttachments(prev => prev.filter((_, idx) => idx !== i))}
                      aria-label="移除附件"
                    >
                      ×
                    </button>
                  </span>
                ))}
              </div>
            )}
            <div className="m-composer-row">
              <input
                ref={fileInputRef}
                type="file"
                multiple
                hidden
                onChange={e => {
                  handleFilePick(e.target.files)
                  e.target.value = ''
                }}
              />
              <button
                type="button"
                className="m-icon-btn"
                onClick={() => fileInputRef.current?.click()}
                aria-label="附加图片或文件"
              >
                ＋
              </button>
              <textarea
                ref={composerRef}
                rows={1}
                placeholder={isRunning ? '追加消息…' : '给 Mutark 发消息…'}
                value={input}
                onChange={e => setInput(e.target.value)}
                onKeyDown={e => {
                  if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
                    e.preventDefault()
                    void handleSend()
                  }
                }}
              />
              <button
                type="button"
                className={`m-icon-btn ${dictation.phase === 'recording' ? 'recording' : ''}`}
                aria-label="语音输入"
                onClick={() => {
                  if (!window.isSecureContext && mode === 'lan-h5') {
                    setVoiceTip('浏览器语音输入需要 HTTPS，局域网 HTTP 暂不支持，可使用 Cloudflare 外出连接或手机键盘自带听写。')
                    setTimeout(() => setVoiceTip(null), 4000)
                    return
                  }
                  dictation.toggle()
                }}
              >
                <IconMic size={16} />
              </button>
              {isRunning && !input.trim() && attachments.length === 0 ? (
                <button
                  type="button"
                  className="m-send-btn stop"
                  onClick={() => socket?.send({ type: 'interrupt' })}
                  aria-label="停止当前任务"
                >
                  ■
                </button>
              ) : (
                <button
                  type="button"
                  className="m-send-btn"
                  disabled={(!input.trim() && attachments.length === 0) || sending}
                  onClick={() => void handleSend()}
                  aria-label="发送"
                >
                  <IconArrowUp size={17} />
                </button>
              )}
            </div>
          </div>
        )}
      </div>

      {/* 模型与权限快捷切换 Sheet */}
      {controlsOpen && (
        <div className="m-sheet-backdrop" onClick={() => setControlsOpen(false)}>
          <div className="m-sheet" onClick={e => e.stopPropagation()}>
            <div className="m-sheet-handle" />
            <div className="m-sheet-head">
              <h3>当前会话控制</h3>
              <button type="button" className="m-sheet-close" onClick={() => setControlsOpen(false)}>
                完成
              </button>
            </div>
            <div className="m-sheet-body">
              <div className="m-field">
                <span>连接通路</span>
                <div className="m-conn-pill">
                  {mode === 'remote-public' ? <IconGlobe size={14} /> : <IconWifi size={14} />}
                  <span>{mode === 'remote-public' ? '经 Cloudflare 外出连接' : '同一 Wi-Fi 局域网直连'}</span>
                </div>
              </div>

              <div className="m-field">
                <span>
                  外观主题（当前：{resolvedTheme === 'dark' ? '深色' : '浅色'}）
                </span>
                <div className="m-theme-row inline">
                  <button
                    type="button"
                    className={`m-theme-opt ${theme === 'system' ? 'active' : ''}`}
                    onClick={() => setTheme('system')}
                  >
                    {deviceKind === 'tablet' ? <IconTablet size={14} /> : <IconSmartphone size={14} />}
                    <span>{deviceKind === 'tablet' ? '跟随平板' : '跟随手机'}</span>
                  </button>
                  <button
                    type="button"
                    className={`m-theme-opt ${theme === 'light' ? 'active' : ''}`}
                    onClick={() => setTheme('light')}
                  >
                    <IconSun size={14} />
                    <span>浅色</span>
                  </button>
                  <button
                    type="button"
                    className={`m-theme-opt ${theme === 'dark' ? 'active' : ''}`}
                    onClick={() => setTheme('dark')}
                  >
                    <IconMoon size={14} />
                    <span>深色</span>
                  </button>
                </div>
              </div>

              <label className="m-field">
                <span>执行权限模式</span>
                <select
                  value={currentPermMode}
                  onChange={e => {
                    const next = e.target.value
                    setCurrentPermMode(next)
                    socket?.send({ type: 'set_permission_mode', mode: next })
                  }}
                >
                  {Object.entries(PERMISSION_LABELS).map(([k, v]) => (
                    <option key={k} value={k}>{v}</option>
                  ))}
                </select>
              </label>

              {providers.length > 0 && (
                <div className="m-field">
                  <span>切换模型（热切换）</span>
                  <div className="m-model-list">
                    {providers.map(card => {
                      const models = [...new Set([card.defaultModel, ...(card.models ?? [])].filter(Boolean))]
                      return (
                        <div key={card.id} className="m-model-group">
                          <div className="m-model-group-name">{card.name || card.providerId}</div>
                          <div className="m-model-chips">
                            {models.map(m => (
                              <button
                                key={`${card.id}:${m}`}
                                type="button"
                                className={`m-chip ${currentModel === m ? 'active' : ''}`}
                                onClick={() => {
                                  setCurrentModel(m)
                                  socket?.send({ type: 'set_model', model: m, providerCardId: card.id })
                                  setControlsOpen(false)
                                }}
                              >
                                {m}
                              </button>
                            ))}
                          </div>
                        </div>
                      )
                    })}
                  </div>
                </div>
              )}
            </div>
          </div>
        </div>
      )}

      {/* 工作区文件只读预览与下载 Sheet */}
      {filesOpen && (
        <div className="m-sheet-backdrop" onClick={() => setFilesOpen(false)}>
          <div className="m-sheet tall" onClick={e => e.stopPropagation()}>
            <div className="m-sheet-handle" />
            <div className="m-sheet-head">
              <h3>{previewFile ? previewFile.name : '工作区文件（只读）'}</h3>
              <div className="m-btn-row">
                {previewFile && (
                  <>
                    <button type="button" className="m-text-btn" onClick={downloadPreviewFile}>
                      下载
                    </button>
                    <button type="button" className="m-text-btn" onClick={() => setPreviewFile(null)}>
                      返回列表
                    </button>
                  </>
                )}
                <button type="button" className="m-sheet-close" onClick={() => setFilesOpen(false)}>
                  关闭
                </button>
              </div>
            </div>
            <div className="m-sheet-body">
              {previewErr && <div className="m-gate-status err"><p>{previewErr}</p></div>}
              {previewFile ? (
                previewFile.dataUrl && previewFile.dataUrl.startsWith('data:image/') ? (
                  <img src={previewFile.dataUrl} alt={previewFile.name} className="m-preview-img" />
                ) : previewFile.text !== null ? (
                  <pre className="m-code-block">{previewFile.text}</pre>
                ) : (
                  <div className="m-empty-state">
                    <p>二进制文件暂不支持在线预览，请点击上方「下载」保存到手机查看。</p>
                  </div>
                )
              ) : (
                <FilesPanel baseUrl={baseUrl} sessionId={sessionId} onOpenFile={p => void openWorkspaceFile(p)} />
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
