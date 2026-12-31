/**
 * 左侧项目/会话栏 —— 参考 cc-haha 的左侧栏
 *
 * 按项目（工作目录 cwd）分组展示历史会话，点击恢复；每个项目有 ⋯ 菜单：
 * 编辑项目（重命名别名）/ 已归档会话 / 置顶项目 / 在文件资源管理器中打开 / 从侧边栏隐藏。
 * 这些是本地 UI 偏好，存 localStorage。
 */

import { useEffect, useMemo, useRef, useState, type MouseEvent as ReactMouseEvent } from 'react'
import type { SessionRow } from '../../api/client'
import {
  IconArchive,
  IconChat,
  IconChevron,
  IconClock,
  IconCopy,
  IconDownload,
  IconEditPencil,
  IconEyeOff,
  IconFolder,
  IconFolderOpen,
  IconFork,
  IconNewChat,
  IconPin,
  IconSmartphone,
  IconTrash,
  IconUndo,
} from '../../components/icons'
import {
  deleteSession,
  exportSessionMarkdown,
  updateSessionMeta,
} from '../../api/client'
import { copyText } from '../../utils/clipboard'
import { appAlert, appConfirm } from '../../lib/appDialog'

interface Props {
  sessions: SessionRow[]
  activeSessionId: string | null
  baseUrl: string
  onOpenSession: (sessionId: string) => void
  onNewProject: () => void
  onSessionsChanged: () => void
  onSessionDeleted: (sessionId: string) => void
  /** 折叠侧栏（控制权在 App，因为影响主区布局与对话居中） */
  onCollapse: () => void
  /** 打开设置 */
  onOpenSettings: () => void
  /** 定时任务页是否处于激活态 */
  scheduledActive?: boolean
  /** 打开定时任务页 */
  onOpenScheduled?: () => void
  /** 已启用的定时任务数量（用于徽章提示） */
  enabledScheduledCount?: number
  /** 打开「手机连接」设置 */
  onOpenMobileConnect?: () => void
  /** 手机连接实时状态指示（在线/待审批） */
  mobileConnectIndicator?: 'online' | 'pending' | null
  /** 打开「IM 接入」设置 */
  onOpenImConnect?: () => void
  /** IM 接入实时状态指示（在线/异常需关注） */
  imConnectIndicator?: 'online' | 'pending' | null
  /** 应用版本号 */
  version?: string
  /** 侧栏宽度（可拖拽） */
  width: number
  onResizeWidth: (w: number) => void
  /** 在指定项目（cwd）下新建对话 */
  onNewChatInProject: (cwd: string) => void
}

/** 每个项目最多默认显示的会话数，超出折叠 */
const PAGE_SIZE = 6

interface Prefs {
  pinned: string[] // 置顶的项目 cwd
  hidden: string[] // 隐藏的项目 cwd
  aliases: Record<string, string> // cwd → 自定义名
  archived: string[] // 已归档的会话 id
  order: string[] // 用户拖拽自定义的项目顺序（cwd）
}
const PREFS_KEY = 'mutark.sidebar.prefs.v1'
const EMPTY_PREFS: Prefs = { pinned: [], hidden: [], aliases: {}, archived: [], order: [] }

function loadPrefs(): Prefs {
  try {
    const raw = localStorage.getItem(PREFS_KEY)
    return raw ? { ...EMPTY_PREFS, ...JSON.parse(raw) } : EMPTY_PREFS
  } catch {
    return EMPTY_PREFS
  }
}

/** 从 cwd 取项目名（末段） */
function projectName(cwd: string): string {
  const norm = cwd.replace(/\\/g, '/').replace(/\/+$/, '')
  const seg = norm.split('/').filter(Boolean)
  return seg[seg.length - 1] || cwd || '(无目录)'
}

function relativeTime(ts?: number): string {
  if (!ts) return ''
  const diff = Date.now() - ts
  const m = Math.floor(diff / 60000)
  if (m < 1) return '刚刚'
  if (m < 60) return `${m} 分钟前`
  const h = Math.floor(m / 60)
  if (h < 24) return `${h} 小时前`
  const d = new Date(ts)
  return `${d.getMonth() + 1}/${d.getDate()}`
}

export function ProjectSidebar({
  sessions,
  activeSessionId,
  baseUrl,
  onOpenSession,
  onNewProject,
  onSessionsChanged,
  onSessionDeleted,
  onCollapse,
  onOpenSettings,
  scheduledActive,
  onOpenScheduled,
  enabledScheduledCount,
  onOpenMobileConnect,
  mobileConnectIndicator,
  onOpenImConnect,
  imConnectIndicator,
  version,
  width,
  onResizeWidth,
  onNewChatInProject,
}: Props) {
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set())
  /** 侧栏排版：按项目分组 / 按时间分组（对齐 cc-haha） */
  const [viewMode, setViewMode] = useState<'project' | 'time'>(() => {
    try {
      return (localStorage.getItem('mutark.sidebar.view') as 'project' | 'time') || 'project'
    } catch {
      return 'project'
    }
  })
  const switchView = (m: 'project' | 'time') => {
    setViewMode(m)
    try {
      localStorage.setItem('mutark.sidebar.view', m)
    } catch {
      /* ignore */
    }
  }
  const [prefs, setPrefs] = useState<Prefs>(loadPrefs)
  const [menuFor, setMenuFor] = useState<{ cwd: string; archivedCount: number; x: number; y: number } | null>(null) // 当前打开菜单的项目信息与锚点坐标
  /** 正在拖拽的项目 cwd（拖拽排序） */
  const [dragCwd, setDragCwd] = useState<string | null>(null)
  const [renaming, setRenaming] = useState<string | null>(null) // 正在编辑名的 cwd
  const [renameDraft, setRenameDraft] = useState('')
  const [showArchived, setShowArchived] = useState(false)
  // 每个项目展开全部会话的 cwd 集合（超出 PAGE_SIZE 时可切换）
  const [expandedGroups, setExpandedGroups] = useState<Set<string>>(new Set())
  const menuRef = useRef<HTMLDivElement>(null)

  // 会话右键菜单
  const [sessMenu, setSessMenu] = useState<{ id: string; x: number; y: number } | null>(null)
  const sessMenuRef = useRef<HTMLDivElement>(null)
  const [sessRenaming, setSessRenaming] = useState<string | null>(null)
  const [sessRenameDraft, setSessRenameDraft] = useState('')

  // 点空白 / 滚动关闭会话右键菜单
  useEffect(() => {
    if (!sessMenu) return
    const onDown = (e: MouseEvent) => {
      if (sessMenuRef.current && !sessMenuRef.current.contains(e.target as Node)) setSessMenu(null)
    }
    const onScroll = () => setSessMenu(null)
    window.addEventListener('mousedown', onDown)
    window.addEventListener('scroll', onScroll, true)
    return () => {
      window.removeEventListener('mousedown', onDown)
      window.removeEventListener('scroll', onScroll, true)
    }
  }, [sessMenu])

  useEffect(() => {
    try {
      localStorage.setItem(PREFS_KEY, JSON.stringify(prefs))
    } catch {
      /* ignore */
    }
  }, [prefs])

  // 点空白 / 滚动 / Esc 关闭项目更多操作菜单
  useEffect(() => {
    if (!menuFor) return
    const onDown = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) setMenuFor(null)
    }
    const onScroll = () => setMenuFor(null)
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setMenuFor(null)
    }
    window.addEventListener('mousedown', onDown)
    window.addEventListener('scroll', onScroll, true)
    window.addEventListener('keydown', onKey)
    return () => {
      window.removeEventListener('mousedown', onDown)
      window.removeEventListener('scroll', onScroll, true)
      window.removeEventListener('keydown', onKey)
    }
  }, [menuFor])

  // 按 cwd 分组
  const groups = useMemo(() => {
    const map = new Map<string, SessionRow[]>()
    for (const s of sessions) {
      const key = s.cwd || '(无目录)'
      const arr = map.get(key) ?? []
      arr.push(s)
      map.set(key, arr)
    }
    const all = [...map.entries()].map(([cwd, list]) => ({
      cwd,
      name: prefs.aliases[cwd] || projectName(cwd),
      list: list.sort((a, b) => (b.updatedAt ?? 0) - (a.updatedAt ?? 0)),
    }))
    // 过滤隐藏；置顶排前；其余按用户拖拽的自定义顺序，未定义顺序的排后面
    const orderIdx = new Map(prefs.order.map((cwd, i) => [cwd, i]))
    return all
      .filter(g => !prefs.hidden.includes(g.cwd))
      .sort((a, b) => {
        const pa = prefs.pinned.includes(a.cwd) ? 1 : 0
        const pb = prefs.pinned.includes(b.cwd) ? 1 : 0
        if (pa !== pb) return pb - pa
        const oa = orderIdx.get(a.cwd)
        const ob = orderIdx.get(b.cwd)
        if (oa !== undefined || ob !== undefined) {
          return (oa ?? Number.MAX_SAFE_INTEGER) - (ob ?? Number.MAX_SAFE_INTEGER)
        }
        return b.list.length - a.list.length
      })
  }, [sessions, prefs])

  // 按时间分组（cc-haha 风格）：今天 / 昨天 / 过去 7 天 / 过去 30 天 / 更早
  const timeGroups = useMemo(() => {
    const now = new Date()
    const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime()
    const day = 86_400_000
    const buckets: Array<{ key: string; label: string; list: SessionRow[] }> = [
      { key: 'today', label: '今天', list: [] },
      { key: 'yesterday', label: '昨天', list: [] },
      { key: 'week', label: '过去 7 天', list: [] },
      { key: 'month', label: '过去 30 天', list: [] },
      { key: 'older', label: '更早', list: [] },
    ]
    const visible = sessions
      .filter(s => !prefs.archived.includes(s.id))
      .sort((a, b) => (b.updatedAt ?? 0) - (a.updatedAt ?? 0))
    for (const s of visible) {
      const t = s.updatedAt ?? 0
      if (t >= startOfToday) buckets[0]!.list.push(s)
      else if (t >= startOfToday - day) buckets[1]!.list.push(s)
      else if (t >= startOfToday - 7 * day) buckets[2]!.list.push(s)
      else if (t >= startOfToday - 30 * day) buckets[3]!.list.push(s)
      else buckets[4]!.list.push(s)
    }
    return buckets.filter(b => b.list.length > 0)
  }, [sessions, prefs])

  const toggle = (cwd: string) =>
    setCollapsed(prev => {
      const n = new Set(prev)
      n.has(cwd) ? n.delete(cwd) : n.add(cwd)
      return n
    })

  const patch = (fn: (p: Prefs) => Prefs) => setPrefs(prev => fn(prev))

  /** 拖拽项目排序：把 fromCwd 移到 toCwd 的位置，并持久化新的 order */
  const reorderProjects = (fromCwd: string, toCwd: string) => {
    if (fromCwd === toCwd) return
    const base = groups.map(g => g.cwd)
    const from = base.indexOf(fromCwd)
    const to = base.indexOf(toCwd)
    if (from < 0 || to < 0) return
    const next = base.slice()
    const [moved] = next.splice(from, 1)
    next.splice(to, 0, moved!)
    patch(p => ({ ...p, order: next }))
  }
  const isPinned = (cwd: string) => prefs.pinned.includes(cwd)

  const openDir = (cwd: string) => {
    if (window.mutarkHost?.openDir) void window.mutarkHost.openDir(cwd)
    else void copyText(cwd) // 浏览器模式：复制路径到剪贴板
    setMenuFor(null)
  }

  const startRename = (cwd: string) => {
    setRenaming(cwd)
    setRenameDraft(prefs.aliases[cwd] || projectName(cwd))
    setMenuFor(null)
  }
  const commitRename = (cwd: string) => {
    const name = renameDraft.trim()
    patch(p => {
      const aliases = { ...p.aliases }
      if (name) aliases[cwd] = name
      else delete aliases[cwd]
      return { ...p, aliases }
    })
    setRenaming(null)
  }

  const archivedSessions = sessions.filter(s => prefs.archived.includes(s.id))

  // ---- 会话右键菜单操作 ----
  const commitSessionRename = async (sessionId: string) => {
    const title = sessRenameDraft.trim()
    setSessRenaming(null)
    if (!title) return
    await updateSessionMeta(baseUrl, sessionId, { title })
    onSessionsChanged()
  }

  const copyMarkdown = async (sessionId: string) => {
    setSessMenu(null)
    try {
      const md = await exportSessionMarkdown(baseUrl, sessionId)
      if (!(await copyText(md))) throw new Error('剪贴板不可用')
      flash('已复制 Markdown 到剪贴板')
    } catch (err) {
      appAlert('复制失败: ' + (err as Error).message)
    }
  }

  const downloadMarkdown = async (sessionId: string) => {
    setSessMenu(null)
    try {
      const md = await exportSessionMarkdown(baseUrl, sessionId)
      const row = sessions.find(s => s.id === sessionId)
      const name = (row?.title || 'session').replace(/[\\/:*?"<>|]/g, '_').slice(0, 40)
      const blob = new Blob([md], { type: 'text/markdown;charset=utf-8' })
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = url
      a.download = `${name}.md`
      a.click()
      URL.revokeObjectURL(url)
    } catch (err) {
      appAlert('导出失败: ' + (err as Error).message)
    }
  }

  const removeSession = async (sessionId: string) => {
    setSessMenu(null)
    if (!(await appConfirm('删除该会话？此操作不可恢复（会删除本地事件记录）。', { title: '删除会话', confirmText: '删除', danger: true }))) return
    try {
      await deleteSession(baseUrl, sessionId)
      onSessionDeleted(sessionId)
      onSessionsChanged()
    } catch (err) {
      appAlert('删除失败: ' + (err as Error).message)
    }
  }

  /** 临时提示（不引入额外依赖） */
  const flash = (msg: string) => {
    const el = document.createElement('div')
    el.className = 'sidebar-flash'
    el.textContent = msg
    document.body.appendChild(el)
    setTimeout(() => el.remove(), 1600)
  }

  // 拖拽调宽（向左拖过最小阈值时自动折叠侧边栏，对齐 cc-haha）
  const startResize = (e: ReactMouseEvent) => {
    e.preventDefault()
    const startX = e.clientX
    const startW = width
    const COLLAPSE_THRESHOLD = 150
    const cleanup = () => {
      window.removeEventListener('mousemove', onMove)
      window.removeEventListener('mouseup', onUp)
      document.body.classList.remove('resizing-sidebar')
    }
    const onMove = (ev: MouseEvent) => {
      const raw = startW + (ev.clientX - startX)
      if (raw < COLLAPSE_THRESHOLD) {
        cleanup()
        onCollapse()
        return
      }
      const next = Math.min(560, Math.max(200, raw))
      onResizeWidth(next)
    }
    const onUp = () => {
      cleanup()
    }
    document.body.classList.add('resizing-sidebar')
    window.addEventListener('mousemove', onMove)
    window.addEventListener('mouseup', onUp)
  }

  return (
    <aside className="sidebar" style={{ width, flexBasis: width }}>
      <div className="sidebar-resizer" onMouseDown={startResize} title="拖动调整宽度" />
      <div className="sidebar-head">
        <span>项目</span>
        <div className="sidebar-head-actions">
          <div className="sidebar-view-toggle">
            <button
              className={viewMode === 'project' ? 'active' : ''}
              onClick={() => switchView('project')}
              title="按项目分组"
            >
              项目
            </button>
            <button
              className={viewMode === 'time' ? 'active' : ''}
              onClick={() => switchView('time')}
              title="按时间分组"
            >
              时间
            </button>
          </div>
          <button className="sidebar-new" onClick={onNewProject} title="新建项目（选择文件夹）">
            ＋
          </button>
          <button className="sidebar-collapse" onClick={onCollapse} title="折叠侧边栏">
            ‹
          </button>
        </div>
      </div>

      {/* 左侧栏上部固定入口：定时任务 + 手机连接 + IM 接入 */}
      {(onOpenScheduled || onOpenMobileConnect || onOpenImConnect) && (
        <div className="sidebar-nav-section">
          {onOpenScheduled && (
            <button
              type="button"
              className={`sidebar-nav-item ${scheduledActive ? 'active' : ''}`}
              onClick={onOpenScheduled}
              title="定时任务"
            >
              <span className="sidebar-nav-icon">
                <IconClock size={15} />
              </span>
              <span className="sidebar-nav-label">定时任务</span>
              {enabledScheduledCount != null && enabledScheduledCount > 0 && (
                <span className="sidebar-nav-badge">{enabledScheduledCount}</span>
              )}
            </button>
          )}
          {onOpenMobileConnect && (
            <button
              type="button"
              className="sidebar-nav-item"
              onClick={onOpenMobileConnect}
              title="手机连接（同一 Wi-Fi / Cloudflare 外出连接）"
            >
              <span className="sidebar-nav-icon">
                <IconSmartphone size={15} />
              </span>
              <span className="sidebar-nav-label">手机连接</span>
              {mobileConnectIndicator && (
                <span
                  className={`sidebar-nav-dot ${mobileConnectIndicator}`}
                  title={mobileConnectIndicator === 'pending' ? '有手机正在等待配对批准' : '手机连接在线'}
                />
              )}
            </button>
          )}
          {onOpenImConnect && (
            <button
              type="button"
              className="sidebar-nav-item"
              onClick={onOpenImConnect}
              title="IM 接入（飞书 / 钉钉 / 企业微信 / 微信 / Telegram / Slack / QQ）"
            >
              <span className="sidebar-nav-icon">
                <IconChat size={15} />
              </span>
              <span className="sidebar-nav-label">IM 接入</span>
              {imConnectIndicator && (
                <span
                  className={`sidebar-nav-dot ${imConnectIndicator}`}
                  title={imConnectIndicator === 'pending' ? '有 IM 平台连接异常或认证过期' : 'IM 机器人在线'}
                />
              )}
            </button>
          )}
        </div>
      )}

      {viewMode === 'time' ? (
        <div className="sidebar-body">
          {timeGroups.length === 0 && <div className="sidebar-empty">暂无历史会话</div>}
          {timeGroups.map(tg => (
            <div key={tg.key} className="time-group">
              <div className="time-group-head">{tg.label}</div>
              {tg.list.map(s =>
                sessRenaming === s.id ? (
                  <div key={s.id} className="sess-row renaming">
                    <input
                      className="sess-rename-input"
                      autoFocus
                      value={sessRenameDraft}
                      onChange={e => setSessRenameDraft(e.target.value)}
                      onBlur={() => commitSessionRename(s.id)}
                      onKeyDown={e => {
                        if (e.key === 'Enter') commitSessionRename(s.id)
                        if (e.key === 'Escape') setSessRenaming(null)
                      }}
                    />
                  </div>
                ) : (
                  <div key={s.id} className="sess-row">
                    <button
                      className={`sess-item ${activeSessionId === s.id ? 'active' : ''}`}
                      onClick={() => onOpenSession(s.id)}
                      title={s.title || s.id}
                      onContextMenu={e => {
                        e.preventDefault()
                        setSessMenu({ id: s.id, x: e.clientX, y: e.clientY })
                      }}
                    >
                      <span className="sess-proj">{projectName(s.cwd)}</span>
                      <span className="sess-title">{s.title || '新对话'}</span>
                      <span className="sess-time">{relativeTime(s.updatedAt)}</span>
                    </button>
                  </div>
                ),
              )}
            </div>
          ))}
        </div>
      ) : (
      <div className="sidebar-body">
        {groups.length === 0 && <div className="sidebar-empty">暂无历史会话</div>}
        {groups.map(g => {
          const isCollapsed = collapsed.has(g.cwd)
          const visibleSessions = g.list.filter(s => !prefs.archived.includes(s.id))
          const archivedCount = g.list.length - visibleSessions.length
          const expanded = expandedGroups.has(g.cwd)
          const shown = expanded ? visibleSessions : visibleSessions.slice(0, PAGE_SIZE)
          const hiddenCount = visibleSessions.length - shown.length
          return (
            <div key={g.cwd} className={`proj-group ${dragCwd === g.cwd ? 'dragging' : ''}`}>
              <div
                className="proj-head-row"
                draggable={renaming !== g.cwd}
                onDragStart={e => {
                  setDragCwd(g.cwd)
                  e.dataTransfer.effectAllowed = 'move'
                  e.dataTransfer.setData('text/plain', g.cwd)
                }}
                onDragOver={e => {
                  if (dragCwd && dragCwd !== g.cwd) e.preventDefault()
                }}
                onDrop={e => {
                  e.preventDefault()
                  if (dragCwd && dragCwd !== g.cwd) reorderProjects(dragCwd, g.cwd)
                  setDragCwd(null)
                }}
                onDragEnd={() => setDragCwd(null)}
              >
                {renaming === g.cwd ? (
                  <input
                    className="proj-rename-input"
                    autoFocus
                    value={renameDraft}
                    onChange={e => setRenameDraft(e.target.value)}
                    onBlur={() => commitRename(g.cwd)}
                    onKeyDown={e => {
                      if (e.key === 'Enter') commitRename(g.cwd)
                      if (e.key === 'Escape') setRenaming(null)
                    }}
                  />
                ) : (
                  <button className="proj-head" onClick={() => toggle(g.cwd)} title={g.cwd}>
                    <span className="proj-chevron">
                      <IconChevron size={12} open={!isCollapsed} />
                    </span>
                    <span className="proj-icon">
                      <IconFolder size={15} filled />
                    </span>
                    <span className="proj-name">{g.name}</span>
                  </button>
                )}
                <button
                  type="button"
                  className="proj-more"
                  onMouseDown={e => e.stopPropagation()}
                  onClick={e => {
                    e.stopPropagation()
                    if (menuFor?.cwd === g.cwd) {
                      setMenuFor(null)
                      return
                    }
                    const rect = e.currentTarget.getBoundingClientRect()
                    const menuW = 212
                    const menuH = 216
                    const x = Math.max(8, Math.min(rect.right - menuW, window.innerWidth - menuW - 8))
                    const fitsBelow = rect.bottom + 4 + menuH <= window.innerHeight - 8
                    const y = fitsBelow ? rect.bottom + 4 : Math.max(8, rect.top - menuH - 4)
                    setSessMenu(null)
                    setMenuFor({ cwd: g.cwd, archivedCount, x, y })
                  }}
                  title="更多操作"
                >
                  ⋯
                </button>
                <span className="proj-tail">
                  <span className="proj-count">{visibleSessions.length}</span>
                  <button
                    className="proj-new-chat"
                    title="在该项目新建对话"
                    onClick={e => {
                      e.stopPropagation()
                      onNewChatInProject(g.cwd)
                    }}
                  >
                    <IconNewChat />
                  </button>
                </span>
              </div>
              {!isCollapsed &&
                shown.map(s =>
                  sessRenaming === s.id ? (
                    <div key={s.id} className="sess-row renaming">
                      <input
                        className="sess-rename-input"
                        autoFocus
                        value={sessRenameDraft}
                        onChange={e => setSessRenameDraft(e.target.value)}
                        onBlur={() => commitSessionRename(s.id)}
                        onKeyDown={e => {
                          if (e.key === 'Enter') commitSessionRename(s.id)
                          if (e.key === 'Escape') setSessRenaming(null)
                        }}
                      />
                    </div>
                  ) : (
                    <div
                      key={s.id}
                      className="sess-row"
                      onContextMenu={e => {
                        e.preventDefault()
                        setMenuFor(null)
                        setSessMenu({ id: s.id, x: e.clientX, y: e.clientY })
                      }}
                    >
                      <button
                        className={`sess-item ${activeSessionId === s.id ? 'active' : ''}`}
                        onClick={() => onOpenSession(s.id)}
                        title={s.title || s.id}
                      >
                        <span className="sess-title">{s.title || '新对话'}</span>
                        <span className="sess-time">{relativeTime(s.updatedAt)}</span>
                      </button>
                      <button
                        className="sess-archive"
                        title="归档此会话"
                        onClick={e => {
                          e.stopPropagation()
                          patch(p => ({ ...p, archived: [...p.archived, s.id] }))
                        }}
                        aria-label="归档此会话"
                      >
                        <IconArchive size={13} />
                      </button>
                    </div>
                  ),
                )}
              {/* 会话数超出 PAGE_SIZE：展开 / 折叠 */}
              {!isCollapsed && visibleSessions.length > PAGE_SIZE && (
                <button
                  className="sess-expand"
                  onClick={() =>
                    setExpandedGroups(prev => {
                      const n = new Set(prev)
                      n.has(g.cwd) ? n.delete(g.cwd) : n.add(g.cwd)
                      return n
                    })
                  }
                >
                  {expanded ? '折叠显示' : `展开显示（还有 ${hiddenCount} 个）`}
                </button>
              )}
            </div>
          )
        })}

        {/* 已归档会话抽屉 */}
        {showArchived && archivedSessions.length > 0 && (
          <div className="archived-section">
            <div className="archived-head">
              已归档会话
              <button className="archived-close" onClick={() => setShowArchived(false)}>✕</button>
            </div>
            {archivedSessions.map(s => (
              <div key={s.id} className="sess-row archived">
                <button className="sess-item" onClick={() => onOpenSession(s.id)} title={s.title || s.id}>
                  <span className="sess-title">{s.title || '新对话'}</span>
                </button>
                <button
                  className="sess-archive"
                  title="取消归档"
                  aria-label="取消归档"
                  onClick={() => patch(p => ({ ...p, archived: p.archived.filter(id => id !== s.id) }))}
                >
                  <IconUndo size={13} />
                </button>
              </div>
            ))}
          </div>
        )}

        {/* 已隐藏项目恢复入口 */}
        {prefs.hidden.length > 0 && (
          <button
            className="sidebar-restore"
            onClick={() => patch(p => ({ ...p, hidden: [] }))}
            title="恢复所有隐藏的项目"
          >
            恢复隐藏的项目（{prefs.hidden.length}）
          </button>
        )}
      </div>
      )}

      {/* 项目文件夹更多操作下拉菜单（fixed 脱离侧栏 overflow 裁切） */}
      {menuFor && (
        <div
          className="proj-menu"
          ref={menuRef}
          style={{ left: menuFor.x, top: menuFor.y }}
        >
          <button className="proj-menu-item" onClick={() => startRename(menuFor.cwd)}>
            <span className="menu-ico"><IconEditPencil size={14} /></span>
            <span>编辑项目</span>
          </button>
          <button
            className="proj-menu-item"
            onClick={() => {
              setShowArchived(v => !v)
              setMenuFor(null)
            }}
          >
            <span className="menu-ico"><IconArchive size={14} /></span>
            <span>已归档会话{menuFor.archivedCount > 0 ? ` (${menuFor.archivedCount})` : ''}</span>
          </button>
          <button
            className="proj-menu-item"
            onClick={() => {
              const cwd = menuFor.cwd
              patch(p => ({
                ...p,
                pinned: isPinned(cwd) ? p.pinned.filter(c => c !== cwd) : [...p.pinned, cwd],
              }))
              setMenuFor(null)
            }}
          >
            <span className="menu-ico"><IconPin size={14} /></span>
            <span>{isPinned(menuFor.cwd) ? '取消置顶' : '置顶项目'}</span>
          </button>
          <button className="proj-menu-item" onClick={() => openDir(menuFor.cwd)}>
            <span className="menu-ico"><IconFolderOpen size={14} /></span>
            <span>在文件资源管理器中打开</span>
          </button>
          <div className="sess-menu-sep" />
          <button
            className="proj-menu-item danger"
            onClick={() => {
              const cwd = menuFor.cwd
              patch(p => ({ ...p, hidden: [...p.hidden, cwd] }))
              setMenuFor(null)
            }}
          >
            <span className="menu-ico"><IconEyeOff size={14} /></span>
            <span>从侧边栏隐藏</span>
          </button>
        </div>
      )}

      {/* 会话右键上下文菜单（fixed 定位到鼠标处） */}
      {sessMenu && (
        <div
          className="sess-menu"
          ref={sessMenuRef}
          style={{ left: Math.min(sessMenu.x, window.innerWidth - 190), top: Math.min(sessMenu.y, window.innerHeight - 230) }}
        >
          <button
            className="sess-menu-item"
            onClick={() => {
              const row = sessions.find(s => s.id === sessMenu.id)
              setSessRenameDraft(row?.title || '')
              setSessRenaming(sessMenu.id)
              setSessMenu(null)
            }}
          >
            <span className="menu-ico"><IconEditPencil size={14} /></span>
            <span>重命名</span>
          </button>
          <button
            className="sess-menu-item"
            onClick={() => {
              const id = sessMenu.id
              setSessMenu(null)
              window.dispatchEvent(new CustomEvent('mutark:fork-session', { detail: { sessionId: id } }))
            }}
          >
            <span className="menu-ico"><IconFork size={14} /></span>
            <span>Fork 派生对话</span>
          </button>
          <button className="sess-menu-item" onClick={() => copyMarkdown(sessMenu.id)}>
            <span className="menu-ico"><IconCopy size={14} /></span>
            <span>复制 Markdown</span>
          </button>
          <button className="sess-menu-item" onClick={() => downloadMarkdown(sessMenu.id)}>
            <span className="menu-ico"><IconDownload size={14} /></span>
            <span>导出 Markdown</span>
          </button>
          <button
            className="sess-menu-item"
            onClick={() => {
              const id = sessMenu.id
              patch(p =>
                p.archived.includes(id)
                  ? { ...p, archived: p.archived.filter(x => x !== id) }
                  : { ...p, archived: [...p.archived, id] },
              )
              setSessMenu(null)
            }}
          >
            <span className="menu-ico"><IconArchive size={14} /></span>
            <span>{prefs.archived.includes(sessMenu.id) ? '取消归档' : '归档'}</span>
          </button>
          <div className="sess-menu-sep" />
          <button className="sess-menu-item danger" onClick={() => removeSession(sessMenu.id)}>
            <span className="menu-ico"><IconTrash size={14} /></span>
            <span>删除</span>
          </button>
        </div>
      )}

      {/* 底部：设置入口 + 版本号（随侧栏一起） */}
      <div className="sidebar-foot">
        <button className="sidebar-foot-btn" onClick={onOpenSettings} title="设置">
          <span className="sidebar-foot-icon">⚙</span>
          <span>设置</span>
        </button>
        {version && <span className="sidebar-foot-version">v{version}</span>}
      </div>
    </aside>
  )
}
