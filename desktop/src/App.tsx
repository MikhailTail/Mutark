/**
 * Mutark 桌面 UI 主组件
 *
 * 结构：
 *   顶部：连接状态 + provider 配置
 *   左列：会话聊天（消息、工具调用、结果）+ 输入框 + 权限审批弹窗
 *   右列：多 Agent 可视化（画布 / 通信流 / 任务看板）
 */

import { memo, useEffect, useRef, useState, useCallback, useMemo } from 'react'
import {
  createSession,
  forkSessionApi,
  previewRevertSessionApi,
  revertSessionApi,
  type RevertPreviewResult,
  getRuntimeBaseUrl,
  getRuntimeToken,
  uploadAttachmentFile,
  searchWorkspaceFiles,
  type ProviderInput,
  type WorkspaceFileHit,
  listSessions,
  restoreSession,
  setRuntimeBaseUrl,
  setRuntimeToken,
} from './api/client'
import {
  h5AccessApi,
  publicAccessApi,
  type DesktopPublicAccessConfiguration,
  type DesktopPublicAccessStatus,
} from './api/mobileConnect'
import { useImAdapterStore } from './stores/imAdapterStore'
import { SessionSocket } from './api/websocket'
import { createWsHandler, type WsHandler } from './api/wsDispatcher'
import { useMutarkSettings } from './hooks/useMutarkSettings'
import { useTheme } from './hooks/useTheme'
import { useSessionStore, useActiveBucket } from './stores/sessionStore'
import { useTeamStore, useTeamAgents, useTeamTasks } from './stores/teamStore'
import { usePlanStore, useActivePlans } from './stores/planStore'
import { useSwarmStore, useSwarmBucket } from './stores/swarmStore'
import { SwarmPage } from './features/swarm/SwarmPage'
import { ActivityDialog } from './features/teams/ActivityDialog'
import { AskUserCard } from './features/chat/AskUserCard'
import { PlanApprovalDialog } from './features/chat/PlanApprovalDialog'
import { MCP_APP_ATTACH_EVENT, type McpAppAttachDetail } from './features/chat/mcpAppProtocol'
import { RichSelect, type RichOption } from './features/chat/RichSelect'
import { SlashMenu } from './features/chat/SlashMenu'
import { MentionMenu } from './features/chat/MentionMenu'
import {
  buildMentionEntries,
  buildSlashEntries,
  detectMentionTrigger,
  detectSlashTrigger,
  replaceTriggerSpan,
  type MentionEntry,
  type SlashEntry,
  type TriggerSpan,
} from './features/chat/composerCommands'
import { ComposerPlusMenu } from './features/chat/ComposerPlusMenu'
import { useSkillStore } from './stores/skillStore'
import { useScheduledStore } from './stores/scheduledStore'
import { ScheduledTasksPage } from './features/scheduled/ScheduledTasksPage'
import { useComposerDictation } from './features/voiceInput/useComposerDictation'
import { VoiceInputButton } from './features/voiceInput/VoiceInputButton'
import { VoiceRecordingBar } from './features/voiceInput/VoiceRecordingBar'
import { PromptOptimizeButton } from './features/chat/PromptOptimizeButton'
import { IconShield, IconBolt, IconPlay, IconBan, IconPick, IconSwarm, IconList, IconPanelLeft, IconPanelRight, IconChat, IconTrajectory, IconSun, IconMoon, IconMonitor, IconArrowUp, IconFork, IconCopy, IconClock, IconSmartphone, IconUndo, IconTerminal, FileIcon } from './components/icons'
import { ImageLightbox, openImageLightbox } from './components/ImageLightbox'
import { AppDialogHost } from './components/AppDialogHost'
import { appAlert, appPrompt } from './lib/appDialog'
import { copyText } from './utils/clipboard'
import { ModelIcon } from './components/BrandIcon'
import { SplitPane } from './components/SplitPane'
import { groupChatItems } from './features/chat/activityGroupModel'
import { ActivityGroup } from './features/chat/ActivityGroup'
import { CompactionDivider } from './features/chat/CompactionDivider'
import { SubagentGroup } from './features/chat/SubagentGroup'
import { SubagentDrawer } from './features/chat/SubagentDrawer'
import { QueuedMessageList } from './features/chat/QueuedMessageList'
import { TurnChangeSummary } from './features/chat/TurnChangeSummary'
import { RevertConfirmDialog } from './features/chat/RevertConfirmDialog'
import { RunningIndicator } from './features/chat/RunningIndicator'
import { ContextUsagePopover } from './features/chat/ContextUsageBar'
import { TodoBar } from './features/chat/TodoBar'
import { WelcomeScreen } from './features/chat/WelcomeScreen'
import { ProjectSidebar } from './features/sidebar/ProjectSidebar'
import { MarkdownContent } from './features/chat/MarkdownContent'
import { FilesPanel } from './features/workspace/FilesPanel'
import { BrowserPreview } from './features/workspace/BrowserPreview'
import { PreviewPanel } from './features/workspace/PreviewPanel'
import { TrajectoryView } from './features/workspace/TrajectoryView'
import { RequestTrace } from './features/workspace/RequestTrace'
import { SettingsDialog } from './features/settings/SettingsDialog'
import { TurnMinimap } from './features/chat/TurnMinimap'
import { TerminalDock } from './features/terminal/TerminalDock'
import { installClientDiagnosticsCapture } from './lib/diagnosticsCapture'
import {
  useTerminalStore,
  type CliPathStatus,
  type DetectedShellProfile,
  type TerminalConfigState,
} from './stores/terminalStore'
import './features/terminal/terminal.css'

declare global {
  interface Window {
    mutarkHost?: {
      getRuntimeUrl: () => Promise<string>
      getRuntimeToken?: () => Promise<string>
      getHome?: () => Promise<string>
      pickDir?: () => Promise<string | null>
      openDir?: (dir: string) => Promise<boolean>
      openExternal?: (url: string) => Promise<boolean>
      copyText?: (text: string) => Promise<boolean>
      readText?: () => Promise<string>
      pickShellFile?: (title?: string) => Promise<string | null>
      terminal?: {
        spawn: (input: {
          requestId?: string
          cols?: number
          rows?: number
          cwd?: string
          profile?: string
          mode?: 'shell' | 'cli'
          cliArgs?: string[]
        }) => Promise<{ sessionId: number; shell: string; cwd: string; mode: 'shell' | 'cli' }>
        write: (sessionId: number, data: string) => Promise<void>
        resize: (sessionId: number, cols: number, rows: number) => Promise<void>
        kill: (sessionId: number) => Promise<void>
        getConfig: () => Promise<TerminalConfigState>
        setConfig: (patch: Partial<TerminalConfigState>) => Promise<TerminalConfigState>
        listShells: () => Promise<DetectedShellProfile[]>
        onOutput: (cb: (payload: { requestId?: string; sessionId: number; data: string }) => void) => () => void
        onExit: (cb: (payload: { requestId?: string; sessionId: number; code: number; signal: string | null }) => void) => () => void
      }
      cli?: {
        getStatus: () => Promise<CliPathStatus>
        installToPath: () => Promise<CliPathStatus>
        uninstallFromPath: () => Promise<CliPathStatus>
        refreshShims: () => Promise<CliPathStatus>
      }
      getVersion?: () => Promise<string>
      getCloseAction?: () => Promise<'tray' | 'quit'>
      setCloseAction?: (action: 'tray' | 'quit') => Promise<boolean>
      loadProviderSecrets?: () => Promise<Record<string, string> | null>
      saveProviderSecrets?: (secrets: Record<string, string>) => Promise<boolean>
      publicAccess?: {
        getStatus: () => Promise<DesktopPublicAccessStatus>
        configure: (config: DesktopPublicAccessConfiguration) => Promise<DesktopPublicAccessStatus>
        start: (consentVersion: number) => Promise<DesktopPublicAccessStatus>
        stop: () => Promise<DesktopPublicAccessStatus>
        setAutoStart: (enabled: boolean) => Promise<DesktopPublicAccessStatus>
        setKeepAwake: (enabled: boolean) => Promise<DesktopPublicAccessStatus>
      }
      winMinimize?: () => Promise<void>
      winToggleMaximize?: () => Promise<boolean>
      winClose?: () => Promise<void>
      winIsMaximized?: () => Promise<boolean>
      focusWebContents?: () => Promise<void>
      onMaximizeChange?: (cb: (maximized: boolean) => void) => () => void
      onRuntimeRestarted?: (cb: (baseUrl: string) => void) => () => void
      onRuntimeDown?: (cb: () => void) => () => void
    }
  }
}

export function App() {
  const [baseUrl, setBaseUrl] = useState('')
  /** runtime 鉴权 token（Electron 下发；浏览器开发模式为空） */
  const [runtimeToken, setRuntimeTokenState] = useState('')
  const [connected, setConnected] = useState(false)
  const [input, setInput] = useState('')
  /** "/" 斜杠命令面板：query 为 / 后的过滤词，null 表示关闭 */
  const [slashQuery, setSlashQuery] = useState<string | null>(null)
  const [slashIdx, setSlashIdx] = useState(0)
  /** "@" 上下文引用面板（技能 / 文件 / 子代理或 Swarm 成员） */
  const [mentionSpan, setMentionSpan] = useState<TriggerSpan | null>(null)
  const [mentionIdx, setMentionIdx] = useState(0)
  const [mentionFiles, setMentionFiles] = useState<WorkspaceFileHit[]>([])
  const [mentionLoadingFiles, setMentionLoadingFiles] = useState(false)
  /** 当前引用的技能（选中后以 @技能 chip 嵌入输入框，发送时前置 /技能名） */
  const [activeSkill, setActiveSkill] = useState<string | null>(null)
  /** 待发送附件：图片读取 dataUrl 供缩略图/视觉模型，其余文件保留原始 File 流式上传（防大文件黑屏崩溃） */
  const [files, setFiles] = useState<Array<{ name: string; mimeType: string; dataUrl?: string; file?: File; size?: number }>>([])
  /** 右侧面板（文件/预览/请求）折叠状态 */
  const [rightCollapsed, setRightCollapsed] = useState<boolean>(() => {
    try {
      return localStorage.getItem('mutark.right.collapsed') === '1'
    } catch {
      return false
    }
  })
  useEffect(() => {
    try {
      localStorage.setItem('mutark.right.collapsed', rightCollapsed ? '1' : '0')
    } catch {
      /* ignore */
    }
  }, [rightCollapsed])
  /** 左侧栏宽度（可拖拽调整，持久化） */
  const [sidebarWidth, setSidebarWidth] = useState<number>(() => {
    try {
      const v = Number(localStorage.getItem('mutark.sidebar.width'))
      if (Number.isFinite(v) && v >= 200 && v <= 560) return v
    } catch {
      /* ignore */
    }
    return 240
  })
  useEffect(() => {
    try {
      localStorage.setItem('mutark.sidebar.width', String(sidebarWidth))
    } catch {
      /* ignore */
    }
  }, [sidebarWidth])
  /** 侧边栏折叠状态（持久化到 localStorage） */
  const [sidebarCollapsed, setSidebarCollapsed] = useState<boolean>(() => {
    try {
      return localStorage.getItem('mutark.sidebar.collapsed') === '1'
    } catch {
      return false
    }
  })
  useEffect(() => {
    try {
      localStorage.setItem('mutark.sidebar.collapsed', sidebarCollapsed ? '1' : '0')
    } catch {
      /* ignore */
    }
  }, [sidebarCollapsed])
  /** 应用版本号（侧栏底部展示） */
  const [appVersion, setAppVersion] = useState('')
  useEffect(() => {
    void window.mutarkHost?.getVersion?.().then(setAppVersion).catch(() => {})
  }, [])
  /** 明暗主题（浅色 / 深色 / 跟随系统） */
  const { theme, setTheme } = useTheme()
  const {
    initialSaved: saved,
    provider,
    setProvider,
    providers,
    defaultProviderId,
    setDefaultProvider,
    addProvider,
    updateProvider,
    deleteProvider,
    reorderProviders,
    testProviderById,
    baseURL,
    setProviderBaseURL,
    cwd,
    setCwd,
    permissionMode,
    setPermissionMode,
    contextWindow,
    setContextWindow,
    presets,
    presetId,
    selectPreset,
    modelOptions,
    modelLimit,
    busy,
    probeMsg,
    doFetchModels,
    doTestConnection,
  } = useMutarkSettings(baseUrl)

  /** 设置 tab 是否存在于 tab 条（持久，直到点 ✕） */
  const [settingsOpen, setSettingsOpen] = useState<boolean>(() => {
    try {
      return localStorage.getItem('mutark.settings.open') === '1'
    } catch {
      return false
    }
  })
  /** 当前是否正在显示设置内容（点会话 tab 时切走但保留设置 tab） */
  const [settingsActive, setSettingsActive] = useState<boolean>(() => {
    try {
      return localStorage.getItem('mutark.settings.open') === '1' && localStorage.getItem('mutark.tab.active') === '__settings__'
    } catch {
      return false
    }
  })
  // 持久化"设置 tab 是否开着"，供下次启动恢复（与 tab.order 解耦，避免 order 被清时丢失）
  useEffect(() => {
    try {
      localStorage.setItem('mutark.settings.open', settingsOpen ? '1' : '0')
    } catch {
      /* ignore */
    }
  }, [settingsOpen])
  /** 设置页直达的目标分区（如点击麦克风跳转到语音输入） */
  const [settingsRequestedTab, setSettingsRequestedTab] = useState<string | null>(null)
  /** 打开/切到设置（保留设置 tab 存在，并显示其内容） */
  const openSettings = (tab?: string) => {
    setScheduledActive(false)
    setSelectedAgent(null)
    if (tab) setSettingsRequestedTab(tab)
    setSettingsOpen(true)
    setSettingsActive(true)
  }
  /** 左侧栏上部「定时任务」独立 tab（与设置 tab 语义一致：存在直到点 ✕） */
  const [scheduledOpen, setScheduledOpen] = useState<boolean>(() => {
    try {
      return localStorage.getItem('mutark.scheduled.open') === '1'
    } catch {
      return false
    }
  })
  const [scheduledActive, setScheduledActive] = useState<boolean>(() => {
    try {
      return localStorage.getItem('mutark.scheduled.open') === '1' && localStorage.getItem('mutark.tab.active') === '__scheduled__'
    } catch {
      return false
    }
  })
  useEffect(() => {
    try {
      localStorage.setItem('mutark.scheduled.open', scheduledOpen ? '1' : '0')
    } catch {
      /* ignore */
    }
  }, [scheduledOpen])
  const enabledScheduledCount = useScheduledStore(s => s.tasks.filter(t => t.enabled).length)
  useEffect(() => {
    if (baseUrl) void useScheduledStore.getState().load(baseUrl)
  }, [baseUrl, runtimeToken])
  /** 侧栏「手机连接」实时指示灯（pending 待审批优先，其次 online 在线） */
  const [mobileConnectIndicator, setMobileConnectIndicator] = useState<'online' | 'pending' | null>(null)
  /** 侧栏「IM 接入」实时指示灯（pending 存在异常/过期，online 至少一个平台在线） */
  const [imConnectIndicator, setImConnectIndicator] = useState<'online' | 'pending' | null>(null)
  useEffect(() => {
    if (!baseUrl || !window.mutarkHost) {
      setMobileConnectIndicator(null)
      setImConnectIndicator(null)
      return
    }
    let cancelled = false
    let pollInFlight = false
    // 启动就绪后静默预加载 IM 配置与运行态，打开「IM 接入」直接 0ms 渲染
    void useImAdapterStore.getState().bootstrap(baseUrl)

    const poll = async () => {
      if (pollInFlight) return
      pollInFlight = true
      try {
        const [desktopPa, serverPa, lan, imPlatforms] = await Promise.all([
          window.mutarkHost?.publicAccess?.getStatus?.().catch(() => null) ?? Promise.resolve(null),
          publicAccessApi.get(baseUrl).catch(() => null),
          h5AccessApi.get(baseUrl).catch(() => null),
          useImAdapterStore.getState().refreshStatus(baseUrl),
        ])
        if (cancelled) return
        if ((serverPa?.pending?.length ?? 0) > 0 || (lan?.pending?.length ?? 0) > 0) {
          setMobileConnectIndicator('pending')
        } else if (
          desktopPa?.state === 'online' ||
          (lan?.settings?.enabled && lan?.diagnostics?.lanListening)
        ) {
          setMobileConnectIndicator('online')
        } else {
          setMobileConnectIndicator(null)
        }
        const enabledIm = (imPlatforms ?? []).filter(p => p.configured && p.enabled)
        if (enabledIm.some(p => p.state === 'error' || p.state === 'auth_expired')) {
          setImConnectIndicator('pending')
        } else if (enabledIm.some(p => p.state === 'online')) {
          setImConnectIndicator('online')
        } else {
          setImConnectIndicator(null)
        }
      } catch {
        /* ignore */
      } finally {
        pollInFlight = false
      }
    }
    void poll()
    const timer = window.setInterval(() => void poll(), 4000)
    return () => {
      cancelled = true
      window.clearInterval(timer)
    }
  }, [baseUrl, runtimeToken])
  const openScheduled = () => {
    setSettingsActive(false)
    setSelectedAgent(null)
    setScheduledOpen(true)
    setScheduledActive(true)
  }
  /** 窗口是否最大化（自绘顶栏按钮图标切换） */
  const [isMax, setIsMax] = useState(false)
  const isElectron = typeof window !== 'undefined' && !!window.mutarkHost?.winMinimize
  useEffect(() => {
    if (!isElectron) return
    void window.mutarkHost?.winIsMaximized?.().then(setIsMax)
    const off = window.mutarkHost?.onMaximizeChange?.(setIsMax)
    return () => off?.()
  }, [isElectron])
  /** 选中的子代理（对话区右侧实时监控抽屉） */
  const [selectedAgent, setSelectedAgent] = useState<string | null>(null)
  /** 主内容区视图：对话 / Swarm 独立页 */
  const [view, setView] = useState<'chat' | 'team'>('chat')
  /** 主对话区视图：对话 / 轨迹（持久化，重启后回到上次退出时的视图） */
  const [mainMode, setMainMode] = useState<'chat' | 'trajectory'>(() => {
    try {
      return localStorage.getItem('mutark.mainMode') === 'trajectory' ? 'trajectory' : 'chat'
    } catch {
      return 'chat'
    }
  })
  useEffect(() => {
    try {
      localStorage.setItem('mutark.mainMode', mainMode)
    } catch {
      /* ignore */
    }
  }, [mainMode])
  /** 正在拖拽的对话 tab（用于拖拽排序） */
  const [dragTabId, setDragTabId] = useState<string | null>(null)
  /** 欢迎页发起、待新会话创建后自动发送的首条消息 */
  const pendingFirstMessage = useRef<{ text: string; attachments?: Array<{ name: string; mimeType: string; dataUrl: string }> } | null>(null)
  /** 活动弹窗（任务列表与进度） */
  const [activityOpen, setActivityOpen] = useState<boolean>(() => {
    try {
      return localStorage.getItem('mutark.activity.open') === '1'
    } catch {
      return false
    }
  })
  useEffect(() => {
    try {
      localStorage.setItem('mutark.activity.open', activityOpen ? '1' : '0')
    } catch {
      /* ignore */
    }
  }, [activityOpen])
  // 恢复的持久化状态需保持互斥：活动面板打开时右侧栏必须收起
  useEffect(() => {
    if (activityOpen) setRightCollapsed(true)
    // 仅启动时校正一次
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])
  // 活动面板、子代理抽屉与右侧栏三者互斥：打开其一自动收起其余两者，防止浮层重叠
  const openSubagentDrawer = useCallback((agentId: string) => {
    setSelectedAgent(prev => (prev === agentId ? null : agentId))
    setActivityOpen(false)
    setRightCollapsed(true)
  }, [])
  const toggleActivity = () =>
    setActivityOpen(v => {
      const next = !v
      if (next) {
        setRightCollapsed(true)
        setSelectedAgent(null)
      }
      return next
    })
  const toggleRightPanel = () =>
    setRightCollapsed(v => {
      const next = !v
      if (!next) {
        setActivityOpen(false)
        setSelectedAgent(null)
      }
      return next
    })
  /** 右侧标签页 */
  const [rightTab, setRightTab] = useState<'files' | 'preview' | 'browser' | 'terminal' | 'requests'>('files')
  const [previewPath, setPreviewPath] = useState<string | null>(null)
  /** 内置浏览器当前地址（点击回复里的外链会切到浏览器 tab 并打开它） */
  const [browserUrl, setBrowserUrl] = useState<string>('')
  /** 一旦打开过内置浏览器就保持挂载，避免切换右侧标签时销毁已开网页 */
  const [browserMounted, setBrowserMounted] = useState(false)
  /** 欢迎页临时选择的模型（不反写污染默认供应商卡片；建会话时自动匹配归属供应商） */
  const [welcomeModel, setWelcomeModel] = useState<string | null>(null)
  useEffect(() => {
    setWelcomeModel(null)
  }, [defaultProviderId])
  useEffect(() => {
    if (rightTab === 'browser' || browserUrl) setBrowserMounted(true)
  }, [rightTab, browserUrl])
  // 切离内置浏览器或收起右侧栏时，主动让隐藏的 <webview> 失焦并归还主帧键盘焦点，防 Windows Electron 焦点滞留
  useEffect(() => {
    if (!isElectron || !browserMounted) return
    if (rightTab === 'browser' && !rightCollapsed) return
    const activeEl = document.activeElement
    if (activeEl instanceof HTMLElement && activeEl.tagName === 'WEBVIEW') {
      activeEl.blur()
    }
    void window.mutarkHost?.focusWebContents?.().catch(() => {})
  }, [isElectron, browserMounted, rightTab, rightCollapsed])
  // 防御 Windows Electron 失焦：点击主窗口内任意输入框时，若当前文档失焦或焦点仍停留在 <webview>/<iframe>，
  // 主动把 OS 级 WebContents 焦点归还给主帧并重聚焦目标输入框
  useEffect(() => {
    if (!isElectron) return
    const onPointerDown = (e: PointerEvent) => {
      const target = e.target instanceof Element ? e.target : null
      if (!target || target.closest('[data-terminal-focus-zone="true"]')) return
      const editable = target.closest('textarea, input, [contenteditable=""], [contenteditable="true"]')
      if (!(editable instanceof HTMLElement)) return
      if ((editable as HTMLInputElement | HTMLTextAreaElement).disabled) return
      const activeTag = document.activeElement?.tagName
      const trappedInGuest = activeTag === 'WEBVIEW' || activeTag === 'IFRAME'
      if (!document.hasFocus() || trappedInGuest) {
        if (trappedInGuest && document.activeElement instanceof HTMLElement) {
          document.activeElement.blur()
        }
        void window.mutarkHost?.focusWebContents?.().then(() => {
          if (editable.isConnected) editable.focus()
        }).catch(() => {})
      }
    }
    document.addEventListener('pointerdown', onPointerDown, true)
    return () => document.removeEventListener('pointerdown', onPointerDown, true)
  }, [isElectron])
  const openInBrowser = (url: string) => {
    setBrowserUrl(url)
    setBrowserMounted(true)
    setRightTab('browser')
    setActivityOpen(false)
    setSelectedAgent(null)
    setRightCollapsed(false) // 折叠时点击链接也自动展开右侧栏
  }
  /** 左侧栏：历史会话列表（按项目分组） */
  const [sessions, setSessions] = useState<import('./api/client').SessionRow[]>([])
  /** 每个会话一个 socket */
  const socketsRef = useRef<Map<string, SessionSocket>>(new Map())
  /** 每个会话一个事件分发器（含 dispose，关闭/重连时清理未执行的 rAF 并阻断迟到帧） */
  const handlersRef = useRef<Map<string, WsHandler>>(new Map())

  // 当前激活会话的数据（均已按 activeId 隔离，后台 Tab 变更不触发前台重渲染）
  const session = useActiveBucket()
  const activeId = useSessionStore(s => s.activeId)
  const terminalSessionKey = activeId ?? '__default__'
  const terminalCwd = sessions.find(s => s.id === activeId)?.cwd ?? cwd
  const terminalSessionState = useTerminalStore(s => s.bySession[terminalSessionKey])
  const terminalBottomHeight = useTerminalStore(s => s.bottomHeight)
  const terminalBottomTabs = (terminalSessionState?.tabs ?? []).filter(t => t.dock === 'bottom')
  const terminalSideTabs = (terminalSessionState?.tabs ?? []).filter(t => t.dock === 'side')
  const terminalBottomOpen = Boolean(isElectron && terminalSessionState?.bottomOpen)
  const hasBottomTerminalTabs = isElectron && terminalBottomTabs.length > 0
  const hasSideTerminalTabs = isElectron && terminalSideTabs.length > 0
  const liveTerminalCount = (terminalSessionState?.tabs ?? []).filter(t => t.status === 'live').length
  const [terminalDragging, setTerminalDragging] = useState(false)

  // Electron 启动后加载终端配置与 CLI PATH 状态
  useEffect(() => {
    if (!isElectron) return
    void useTerminalStore.getState().loadConfig()
    void useTerminalStore.getState().refreshCliStatus()
  }, [isElectron])

  // 全局终端快捷键：Ctrl+` 切换底部终端、Ctrl+Shift+` 新建终端、Ctrl+J（非终端聚焦时）切换底部面板
  useEffect(() => {
    if (!isElectron) return
    const onKeyDown = (e: KeyboardEvent) => {
      if (settingsActive || scheduledActive) return
      const key = e.key.length === 1 ? e.key.toLowerCase() : e.key
      const inTerminal = Boolean(document.activeElement?.closest('[data-terminal-focus-zone="true"]'))
      if (e.ctrlKey && !e.metaKey && !e.altKey && (key === '`' || e.code === 'Backquote')) {
        e.preventDefault()
        if (e.shiftKey) {
          useTerminalStore.getState().openTerminal(terminalSessionKey, { cwd: terminalCwd, dock: 'bottom' })
        } else {
          useTerminalStore.getState().toggleBottomPanel(terminalSessionKey, terminalCwd)
        }
        return
      }
      const isMac = /mac/i.test(navigator.platform || navigator.userAgent)
      const primary = isMac ? e.metaKey : e.ctrlKey
      if (!inTerminal && primary && !e.shiftKey && !e.altKey && key === 'j') {
        const tag = document.activeElement?.tagName
        if (tag === 'INPUT' || tag === 'TEXTAREA') return
        e.preventDefault()
        useTerminalStore.getState().toggleBottomPanel(terminalSessionKey, terminalCwd)
      }
    }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [isElectron, settingsActive, scheduledActive, terminalSessionKey, terminalCwd])

  const sendTerminalSelectionToChat = (selectedText: string) => {
    const snippet = `\`\`\`\n${selectedText}\n\`\`\`\n`
    setInput(prev => (prev.trim() ? `${prev.trimEnd()}\n\n${snippet}` : snippet))
    requestAnimationFrame(() => composerInputRef.current?.focus())
  }

  const startTerminalBottomResize = (e: React.PointerEvent<HTMLDivElement>) => {
    e.preventDefault()
    const startY = e.clientY
    const startHeight = useTerminalStore.getState().bottomHeight
    setTerminalDragging(true)
    const onMove = (ev: PointerEvent) => {
      const delta = startY - ev.clientY
      useTerminalStore.getState().setBottomHeight(startHeight + delta)
    }
    const onUp = () => {
      setTerminalDragging(false)
      window.removeEventListener('pointermove', onMove)
      window.removeEventListener('pointerup', onUp)
    }
    window.addEventListener('pointermove', onMove)
    window.addEventListener('pointerup', onUp)
  }
  const tabs = useSessionStore(s => s.tabs)
  /** 设置与定时任务作为伪 tab，参与统一拖拽排序 */
  const SETTINGS_TAB = '__settings__'
  const SCHEDULED_TAB = '__scheduled__'
  /** tab 显示顺序（sessionId / '__settings__' / '__scheduled__'），持久化 */
  const [tabOrder, setTabOrder] = useState<string[]>(() => {
    try {
      const raw = localStorage.getItem('mutark.tab.order')
      return raw ? (JSON.parse(raw) as string[]) : []
    } catch {
      return []
    }
  })
  // 与会话 tabs / 设置 / 定时任务开关对齐：保留仍存在的，移除已关闭的，追加新出现的
  useEffect(() => {
    setTabOrder(prev => {
      const alive = new Set(tabs.map(t => t.sessionId))
      if (settingsOpen) alive.add(SETTINGS_TAB)
      if (scheduledOpen) alive.add(SCHEDULED_TAB)
      const kept = prev.filter(k => alive.has(k))
      const added: string[] = []
      for (const t of tabs) if (!kept.includes(t.sessionId)) added.push(t.sessionId)
      if (settingsOpen && !kept.includes(SETTINGS_TAB) && !added.includes(SETTINGS_TAB)) added.push(SETTINGS_TAB)
      if (scheduledOpen && !kept.includes(SCHEDULED_TAB) && !added.includes(SCHEDULED_TAB)) added.push(SCHEDULED_TAB)
      const next = [...kept, ...added]
      // 无变化则不更新，避免死循环
      if (next.length === prev.length && next.every((v, i) => v === prev[i])) return prev
      try {
        localStorage.setItem('mutark.tab.order', JSON.stringify(next))
      } catch {
        /* ignore */
      }
      return next
    })
  }, [tabs, settingsOpen, scheduledOpen])

  // 记录"退出时是否停在欢迎页"（无任何会话 tab），供下次启动决定是否自动恢复会话。
  // 用 ref 保证首次（tabs 尚未恢复）不被误写为欢迎页。
  // bootSettled：启动的"恢复 or 欢迎页"决策已落定、tabs 已按此重建后才允许写欢迎页状态，
  // 避免启动初期 tabs 暂空时误把手中有会话的退出状态覆盖成"欢迎页"。
  const [bootSettled, setBootSettled] = useState(false)
  useEffect(() => {
    if (!bootSettled) return
    try {
      // 只有"既无会话、也没开设置或定时任务"才算真正停在欢迎页
      const atWelcome = tabs.length === 0 && !settingsOpen && !scheduledOpen
      localStorage.setItem('mutark.resume.welcome', atWelcome ? '1' : '0')
    } catch {
      /* ignore */
    }
    return () => {
      /* noop */
    }
  }, [tabs, bootSettled, settingsOpen, scheduledOpen])

  // 持久化当前激活的 tab（'__settings__' / '__scheduled__' / sessionId），重启后精确回到退出前页面
  useEffect(() => {
    if (!bootSettled) return
    try {
      const key = settingsActive ? SETTINGS_TAB : scheduledActive ? SCHEDULED_TAB : activeId ?? ''
      localStorage.setItem('mutark.tab.active', key)
    } catch {
      /* ignore */
    }
  }, [bootSettled, settingsActive, scheduledActive, activeId])

  // 当仅剩「设置」或「定时任务」tab 且没有任何会话 tab 时，自动激活（避免误落回欢迎页）
  useEffect(() => {
    if (tabs.length === 0 && !settingsActive && !scheduledActive) {
      if (settingsOpen) setSettingsActive(true)
      else if (scheduledOpen) setScheduledActive(true)
    }
  }, [settingsOpen, scheduledOpen, tabs.length, settingsActive, scheduledActive])

  const teamAgents = useTeamAgents()
  const teamTasks = useTeamTasks()
  const planViews = useActivePlans()
  const swarmBucket = useSwarmBucket()
  const isSwarmMode = swarmBucket.mode === 'swarm'
  const swarmMemberCount = Object.keys(swarmBucket.members).length
  const swarmWorkingCount = Object.values(swarmBucket.members).filter(m => m.state === 'working').length
  const pendingPlans = useMemo(
    () => Object.values(planViews).filter(p => p.state === 'review_pending'),
    [planViews],
  )
  const pendingPlan = pendingPlans[0]
  const taskCount = useMemo(() => Object.keys(teamTasks).length, [teamTasks])
  const runningSubAgentCount = useMemo(
    () =>
      Object.values(teamAgents).filter(
        a => a.agentId !== 'main' && (a.status === 'running' || a.status === 'pending'),
      ).length,
    [teamAgents],
  )
  const activeTodoCount = useMemo(
    () => (session.todos ?? []).filter(t => t.status !== 'completed').length,
    [session.todos],
  )
  const activityBadgeCount =
    runningSubAgentCount + pendingPlans.length + taskCount +
    (runningSubAgentCount === 0 && pendingPlans.length === 0 && taskCount === 0 ? activeTodoCount : 0)

  // Swarm 与 Subagent 严格解耦：非 Swarm 会话自动回到对话页
  useEffect(() => {
    if (view === 'team' && !isSwarmMode) setView('chat')
  }, [view, isSwarmMode])

  // 子代理抽屉仅在对话主视图下显示
  const subagentDrawerVisible = Boolean(
    selectedAgent && activeId && view === 'chat' && !settingsActive && !scheduledActive,
  )
  /** 当前 tab 实际使用的模型（历史会话可能与全局默认不同） */
  const activeTab = tabs.find(t => t.sessionId === activeId)
  const activeModel = activeTab?.model || provider.defaultModel

  // 获取 runtime 基址与鉴权 token（Electron 下先就绪 token 再设 baseUrl，避免首屏 REST 401 竞态）
  useEffect(() => {
    if (window.mutarkHost) {
      const tokenP = window.mutarkHost.getRuntimeToken?.().catch(() => '') ?? Promise.resolve('')
      const urlP = window.mutarkHost.getRuntimeUrl()
      void Promise.all([urlP, tokenP]).then(([u, t]) => {
        if (t) {
          setRuntimeToken(t)
          setRuntimeTokenState(t)
        }
        setBaseUrl(u)
      })
      // 首次无保存的工作目录时，用真实的家目录（而非相对路径 '.'）
      if (!saved.cwd && window.mutarkHost.getHome) {
        void window.mutarkHost.getHome().then(h => setCwd(h))
      }
    } else {
      const tok = getRuntimeToken()
      if (tok) setRuntimeTokenState(tok)
      setBaseUrl(getRuntimeBaseUrl())
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  useEffect(() => {
    if (baseUrl) {
      setRuntimeBaseUrl(baseUrl)
      installClientDiagnosticsCapture()
    }
  }, [baseUrl])

  // 接入主进程 runtime 崩溃自动重启/彻底宕机通知，端口变更后自动切换全部活跃连接
  useEffect(() => {
    const unsubRestart = window.mutarkHost?.onRuntimeRestarted?.(newUrl => {
      if (!newUrl) return
      setBaseUrl(newUrl)
      setRuntimeBaseUrl(newUrl)
      useSessionStore.getState().setBaseUrl(newUrl)
      for (const sock of socketsRef.current.values()) {
        sock.updateBaseUrl(newUrl)
      }
      const curId = useSessionStore.getState().activeId
      if (curId) {
        useSessionStore.getState().addNotice(curId, '后台运行时已自动重启并重新连接。')
      }
    })
    const unsubDown = window.mutarkHost?.onRuntimeDown?.(() => {
      const curId = useSessionStore.getState().activeId
      if (curId) {
        useSessionStore.getState().addSystem(curId, '后台运行时多次异常退出已停止自动重启，请重启 Mutark 应用。')
      }
    })
    return () => {
      unsubRestart?.()
      unsubDown?.()
    }
  }, [])

  useEffect(() => {
    const onAttach = (e: Event) => {
      const detail = (e as CustomEvent<McpAppAttachDetail>).detail
      if (!detail?.text) return
      setInput(prev => (prev.trim() ? `${prev.trimEnd()}\n\n${detail.text}` : detail.text))
    }
    window.addEventListener(MCP_APP_ATTACH_EVENT, onAttach)
    return () => window.removeEventListener(MCP_APP_ATTACH_EVENT, onAttach)
  }, [])

  // 加载历史会话列表（左侧栏）；baseUrl 就绪后拉一次，之后按需刷新
  const sessionsLoaded = useRef(false)
  const filePickerRef = useRef<HTMLInputElement | null>(null)
  const composerInputRef = useRef<HTMLTextAreaElement | null>(null)
  const messagesRef = useRef<HTMLDivElement | null>(null)
  const [showScrollLatest, setShowScrollLatest] = useState(false)
  const updateScrollLatest = useCallback(() => {
    const el = messagesRef.current
    if (!el) return setShowScrollLatest(false)
    const distFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight
    setShowScrollLatest(distFromBottom > 48)
  }, [])
  const scrollToLatest = useCallback(() => {
    const el = messagesRef.current
    if (!el) return
    el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' })
  }, [])
  useEffect(() => {
    const raf = requestAnimationFrame(updateScrollLatest)
    return () => cancelAnimationFrame(raf)
  }, [activeId, session.items.length, session.streamingText, updateScrollLatest])
  /** 自动调整输入框高度（随内容拉高至 220px 后出现滚动条） */
  useEffect(() => {
    const el = composerInputRef.current
    if (!el) return
    el.style.height = 'auto'
    const maxH = 220
    const nextH = Math.min(maxH, Math.max(56, el.scrollHeight))
    el.style.height = `${nextH}px`
    el.style.overflowY = el.scrollHeight > maxH ? 'auto' : 'hidden'
  }, [input, activeId])
  const refreshSessions = useCallback(async () => {
    if (!baseUrl) return
    try {
      setSessions(await listSessions(baseUrl))
      sessionsLoaded.current = true
    } catch {
      /* runtime 未起时忽略 */
    }
  }, [baseUrl])
  useEffect(() => {
    void refreshSessions()
  }, [refreshSessions])
  useEffect(() => {
    const h = () => void refreshSessions()
    window.addEventListener('mutark:refresh-sessions', h)
    return () => window.removeEventListener('mutark:refresh-sessions', h)
  }, [refreshSessions])

  /** 为某个 sessionId 建立 WS（从头全量回放一次）并激活其 tab */
  const attachSocket = (sessionId: string, title?: string, model?: string, providerCardId?: string) => {
    useSessionStore.getState().setBaseUrl(baseUrl)
    handlersRef.current.get(sessionId)?.dispose()
    handlersRef.current.delete(sessionId)
    useSessionStore.getState().closeSession(sessionId)
    useSessionStore.getState().openSession(sessionId, title, model, providerCardId)
    const old = socketsRef.current.get(sessionId)
    if (old) old.close()
    useTeamStore.getState().resetSession(sessionId)
    usePlanStore.getState().resetSession(sessionId)
    useSwarmStore.getState().resetSession(sessionId)
    useTeamStore.getState().upsertAgent(sessionId, {
      agentId: 'main',
      name: 'main',
      agentType: 'leader',
      status: 'running',
      color: '#61afef',
    })
    const handler = createWsHandler(sessionId)
    handlersRef.current.set(sessionId, handler)
    const sock = new SessionSocket(baseUrl, sessionId, handler, runtimeToken)
    sock.connect()
    socketsRef.current.set(sessionId, sock)
    // 按该会话记忆的推理强度恢复（新会话则用全局默认）
    sock.send({ type: 'set_reasoning', level: readReasoning(sessionId) })
    setView('chat')
    setSelectedAgent(null)
    setConnected(true)
  }

  /** 新建一个对话（tab）。cwdOverride 用于"新建项目"指定目录 */
  const connect = async (cwdOverride?: string) => {
    if (!baseUrl) return
    // 作为 onClick 直接传入时会拿到 MouseEvent，忽略非字符串
    const workDir = typeof cwdOverride === 'string' ? cwdOverride : cwd
    try {
      // 新建会话的 provider：若欢迎页选了跨供应商模型，匹配其归属供应商卡片，不污染默认供应商卡片；
      // 否则优先用默认供应商卡片，无卡片时回退 provider state。
      const selectedModel = welcomeModel || provider.defaultModel
      const defaultCard = providers.find(p => p.id === defaultProviderId) ?? providers[0]
      const ownerCard =
        welcomeModel
          ? providers.find(p => p.defaultModel === welcomeModel || p.models?.includes(welcomeModel)) ?? defaultCard
          : defaultCard
      const card = ownerCard
      const base: ProviderInput = card
        ? {
            providerId: card.providerId,
            apiFormat: card.apiFormat,
            apiKey: card.apiKey,
            baseURL: card.baseURL,
            defaultModel: welcomeModel || card.defaultModel,
            ...(card.contextWindow ? { contextWindow: card.contextWindow } : {}),
          }
        : { ...provider, defaultModel: selectedModel }
      // 仅当沿用默认供应商卡片时叠加 baseURL 编辑态，避免跨供应商误用默认卡片的 baseURL
      const prov: ProviderInput = {
        ...(!welcomeModel && baseURL.trim() ? { ...base, baseURL: baseURL.trim() } : base),
      }
      const sessionId = await createSession(baseUrl, {
        cwd: workDir,
        provider: prov,
        ...(card && !card.apiKey ? { providerCardId: card.id } : {}),
        permissionMode,
      })
      setWelcomeModel(null)
      attachSocket(sessionId, `对话 ${useSessionStore.getState().tabs.length + 1}`, prov.defaultModel, card?.id)
      // 欢迎页发起的首条消息：连接完成后自动发送
      const first = pendingFirstMessage.current
      if (first) {
        pendingFirstMessage.current = null
        socketsRef.current.get(sessionId)?.send({
          type: 'user_message',
          text: first.text,
          ...(first.attachments && first.attachments.length > 0 ? { attachments: first.attachments } : {}),
        })
      }
      setSettingsOpen(false)
      setSettingsActive(false)
      setScheduledActive(false)
      void refreshSessions()
    } catch (err) {
      appAlert('创建会话失败: ' + (err as Error).message)
    }
  }

  /** 调整上下文窗口：更新状态并即时推送到当前会话（null = 自动） */
  const changeContextWindow = (n: number | null) => {
    setContextWindow(n)
    const sock = activeId ? socketsRef.current.get(activeId) : undefined
    // 传 0 表示恢复自动（清除用户覆盖并重新探测）
    sock?.send({ type: 'set_context_limit', contextWindow: n ?? 0 })
  }

  /** 新建项目：弹出文件夹选择，选中后在该目录新建会话 */
  const newProject = async () => {
    // 仅在「真正缺少配置」时引导去设置；已配置好但当前没有活跃 tab（connected=false）时
    // 不应跳设置，直接选文件夹新建。
    const hasUsableProvider = Boolean(provider.apiKey || (!isElectron && providers.some(p => p.defaultModel)))
    if (!baseUrl || !hasUsableProvider) {
      openSettings()
      return
    }
    let dir: string | null = null
    if (window.mutarkHost?.pickDir) {
      dir = await window.mutarkHost.pickDir()
    } else {
      // 浏览器模式退化为应用内输入路径弹窗
      dir = (await appPrompt('输入项目文件夹路径', cwd, { title: '新建项目', placeholder: '输入本地文件夹绝对路径' })) || null
    }
    if (!dir) return
    if (dir !== cwd) setCwd(dir)
    void connect(dir)
  }

  /** 从左侧栏打开历史会话：恢复后端 runner 并接入（续上一次对话） */
  const openHistorySession = async (sessionId: string, silent = false) => {
    if (!baseUrl) return
    try {
      const ok = await restoreSession(baseUrl, sessionId)
      if (!ok) {
        if (!silent) {
          useSessionStore.getState().addNotice(activeId ?? sessionId, '该会话无法恢复（可能缺少供应商配置）')
          console.error('[Mutark] 该会话无法恢复:', sessionId)
        }
        return
      }
      const row = sessions.find(s => s.id === sessionId)
      attachSocket(sessionId, row?.title || undefined, row?.model || undefined)
      // 只切走内容，保留设置 / 定时任务 tab（点 tab 的 ✕ 才真正关闭）
      setSettingsActive(false)
      setScheduledActive(false)
    } catch (err) {
      if (!silent) appAlert('恢复会话失败: ' + (err as Error).message)
    }
  }

  // 自动连接：应用启动时若上一次有完整配置，自动继续上次的对话（有历史恢复最近会话，
  // 没有才新建）。只尝试一次。
  const autoConnected = useRef(false)
  useEffect(() => {
    if (autoConnected.current) return
    // 诊断日志（排查启动恢复）；确认稳定后可移除
    try {
      console.error('[auto-connect]', JSON.stringify({
        baseUrl: !!baseUrl,
        connected,
        tabs: tabs.length,
        sessions: sessions.length,
        sessionsLoaded: sessionsLoaded.current,
        apiKeySet: !!(provider?.apiKey || providers.find(p => p.apiKey)),
        order: localStorage.getItem('mutark.tab.order'),
        welcome: localStorage.getItem('mutark.resume.welcome'),
      }))
    } catch {
      /* ignore */
    }
    if (!baseUrl) return
    if (connected || tabs.length > 0) return
    if (!sessionsLoaded.current) return // 等历史会话加载完再决定"恢复 or 新建"
    // 是否值得自动恢复：有历史会话即可（不强制 apiKey，后端会话自带供应商配置）。
    // 仅当毫无历史、也无任何供应商配置时，保留欢迎页。
    const hasProviders = providers.length > 0 || !!saved.provider?.apiKey || !!saved.provider?.defaultModel
    if (sessions.length === 0 && !hasProviders) {
      setBootSettled(true) // 全新环境：留在欢迎页
      return
    }
    // 上次退出时明确停在欢迎页（无会话/未开设置或定时任务）→ 重启后继续留在欢迎页
    try {
      if (localStorage.getItem('mutark.resume.welcome') === '1') {
        autoConnected.current = true
        setBootSettled(true)
        return
      }
    } catch {
      /* ignore */
    }
    autoConnected.current = true
    // 优先恢复上次打开的 tab 及其顺序（过滤掉已不存在的会话）
    let savedOrder: string[] = []
    try {
      const raw = localStorage.getItem('mutark.tab.order')
      if (raw) savedOrder = JSON.parse(raw)
    } catch {
      /* ignore */
    }
    const exists = new Set(sessions.map(s => s.id))
    const restoreIds = savedOrder.filter(id => exists.has(id))
    const hadSettings = settingsOpen || savedOrder.includes(SETTINGS_TAB)
    const hadScheduled = scheduledOpen || savedOrder.includes(SCHEDULED_TAB)
    let savedActive = ''
    try {
      savedActive = localStorage.getItem('mutark.tab.active') || ''
    } catch {
      /* ignore */
    }
    if (restoreIds.length > 0 || hadSettings || hadScheduled) {
      void (async () => {
        for (const id of restoreIds) {
          // 顺序逐个恢复（openHistorySession 会按调用顺序建 tab）
          await openHistorySession(id, true)
        }
        if (hadSettings) setSettingsOpen(true)
        if (hadScheduled) setScheduledOpen(true)
        // 按退出前的激活 tab 精确恢复，不再固定跳到最后一个会话
        if (savedActive === SCHEDULED_TAB && hadScheduled) {
          setSettingsActive(false)
          setScheduledActive(true)
        } else if (savedActive === SETTINGS_TAB && hadSettings) {
          setScheduledActive(false)
          setSettingsActive(true)
        } else if (savedActive && restoreIds.includes(savedActive)) {
          setSettingsActive(false)
          setScheduledActive(false)
          useSessionStore.getState().setActive(savedActive)
        } else if (restoreIds.length === 0) {
          if (hadSettings) setSettingsActive(true)
          else if (hadScheduled) setScheduledActive(true)
        }
        setBootSettled(true)
      })()
      return
    }
    // 没有保存的顺序：恢复最近的历史会话；没有历史则新建
    const latest = [...sessions].sort((a, b) => (b.updatedAt ?? 0) - (a.updatedAt ?? 0))[0]
    void (async () => {
      if (latest) await openHistorySession(latest.id, true)
      else await connect()
      setBootSettled(true)
    })()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [baseUrl, sessions])

  /** 关闭某个对话（tab） */
  const closeTab = (sessionId: string) => {
    handlersRef.current.get(sessionId)?.dispose()
    handlersRef.current.delete(sessionId)
    socketsRef.current.get(sessionId)?.close()
    socketsRef.current.delete(sessionId)
    useSessionStore.getState().closeSession(sessionId)
    useTeamStore.getState().removeSession(sessionId)
    usePlanStore.getState().removeSession(sessionId)
    useSwarmStore.getState().removeSession(sessionId)
    if (useSessionStore.getState().tabs.length === 0) {
      setConnected(false)
      setView('chat')
      setSelectedAgent(null)
      if (settingsOpen) setSettingsActive(true)
      else if (scheduledOpen) setScheduledActive(true)
    }
  }

  /** 切换对话：直接激活并复用已有 socket（不重连/不丢流式态），仅在缺失 socket 时重建 */
  const switchTab = (sessionId: string) => {
    setSettingsActive(false)
    setScheduledActive(false)
    if (socketsRef.current.has(sessionId)) {
      useSessionStore.getState().setActive(sessionId)
      setSelectedAgent(null)
      setConnected(true)
      return
    }
    const tab = useSessionStore.getState().tabs.find(t => t.sessionId === sessionId)
    attachSocket(sessionId, tab?.title)
  }

  /** 聚合所有供应商卡片里的模型（用于输入栏模型选择），带所属供应商 id/名称 */
  const availableModels = useMemo(() => {
    const seen = new Set<string>()
    const out: Array<{ model: string; provider: string; providerId: string }> = []
    for (const p of providers) {
      // 优先用「获取模型」拿到的完整清单；没有则至少包含 defaultModel
      const list = [...(p.models ?? []), p.defaultModel]
      for (const raw of list) {
        const m = raw?.trim()
        if (!m) continue
        const key = `${p.id}::${m}`
        if (seen.has(key)) continue
        seen.add(key)
        out.push({ model: m, provider: p.name || p.providerId, providerId: p.id })
      }
    }
    return out
  }, [providers])

  /** 读取某会话的推理强度挡位（0..4 / null）；无则回退全局默认 */
  const readReasoning = (sid: string): number | null => {
    try {
      const raw = localStorage.getItem(`mutark.reasoning.${sid}`)
      if (raw !== null && raw !== '') {
        const n = Number(raw)
        if (Number.isFinite(n)) return n
      }
      const def = localStorage.getItem('mutark.reasoning')
      if (def !== null && def !== '') {
        const n = Number(def)
        if (Number.isFinite(n)) return n
      }
    } catch {
      /* ignore */
    }
    return null
  }
  /** 当前会话的推理强度（随 activeId 变化） */
  // 无 activeId（欢迎页）时显示全局默认
  const readGlobalReasoning = (): number | null => {
    try {
      const def = localStorage.getItem('mutark.reasoning')
      if (def !== null && def !== '') {
        const n = Number(def)
        if (Number.isFinite(n)) return n
      }
    } catch {
      /* ignore */
    }
    return null
  }
  const [reasoning, setReasoning] = useState<number | null>(() =>
    activeId ? readReasoning(activeId) : readGlobalReasoning(),
  )
  // 切会话时重新读取该会话的挡位；欢迎页显示全局默认
  useEffect(() => {
    setReasoning(activeId ? readReasoning(activeId) : readGlobalReasoning())
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeId])
  const changeReasoning = (level: number | null) => {
    setReasoning(level)
    try {
      // 写到当前会话 + 更新全局默认（新会话继承）
      if (activeId) localStorage.setItem(`mutark.reasoning.${activeId}`, level == null ? '' : String(level))
      localStorage.setItem('mutark.reasoning', level == null ? '' : String(level))
    } catch {
      /* ignore */
    }
    const sock = activeId ? socketsRef.current.get(activeId) : undefined
    sock?.send({ type: 'set_reasoning', level })
  }

  const changeModel = (model: string, providerCardId?: string) => {
    const trimmed = model.trim()
    if (!trimmed) return
    const card =
      (providerCardId ? providers.find(p => p.id === providerCardId) : undefined) ??
      providers.find(p => p.id === defaultProviderId && (p.defaultModel === trimmed || p.models?.includes(trimmed))) ??
      providers.find(p => p.defaultModel === trimmed || p.models?.includes(trimmed))
    // 仅当切回默认供应商卡片（或无多卡片配置）时同步全局默认，避免把 B 供应商的模型名误写入 A 供应商卡片
    if (!card || card.id === defaultProviderId) {
      setProvider(prev => ({ ...prev, defaultModel: trimmed }))
    }
    if (activeId) {
      useSessionStore.getState().setTabModel(activeId, trimmed, card?.id)
      setSessions(prev => prev.map(s => (s.id === activeId ? { ...s, model: trimmed } : s)))
      const sock = socketsRef.current.get(activeId)
      const provPayload = card
        ? {
            providerId: card.providerId,
            apiFormat: card.apiFormat,
            baseURL: card.baseURL?.trim() || undefined,
            apiKey: card.apiKey ?? '',
          }
        : provider.providerId
          ? {
              providerId: provider.providerId,
              apiFormat: provider.apiFormat,
              baseURL: (baseURL.trim() || provider.baseURL?.trim()) || undefined,
              apiKey: provider.apiKey ?? '',
            }
          : undefined
      sock?.send({
        type: 'set_model',
        model: trimmed,
        ...(card ? { providerCardId: card.id } : {}),
        ...(provPayload ? { provider: provPayload } : {}),
      })
    }
  }

  /** 在设置页切换默认供应商或编辑当前对话所用供应商时，同步热切换到当前活跃对话 */
  const handleSetDefaultProvider = (id: string) => {
    setDefaultProvider(id)
    const card = providers.find(p => p.id === id)
    if (activeId && card?.defaultModel) {
      useSessionStore.getState().setTabModel(activeId, card.defaultModel, card.id)
      setSessions(prev => prev.map(s => (s.id === activeId ? { ...s, model: card.defaultModel } : s)))
      socketsRef.current.get(activeId)?.send({
        type: 'set_model',
        model: card.defaultModel,
        provider: {
          providerId: card.providerId,
          apiFormat: card.apiFormat,
          baseURL: card.baseURL?.trim() || undefined,
          apiKey: card.apiKey ?? '',
        },
      })
    }
  }

  const handleUpdateProvider = (id: string, patch: Partial<Omit<import('./hooks/useMutarkSettings').SavedProvider, 'id'>>) => {
    updateProvider(id, patch)
    if (!activeId) return
    const existing = providers.find(p => p.id === id)
    if (!existing) return
    const activeUsesCard =
      activeTab?.providerCardId ? activeTab.providerCardId === id : id === defaultProviderId
    if (!activeUsesCard) return
    const merged = { ...existing, ...patch }
    const nextModel = (patch.defaultModel ?? activeTab?.model ?? merged.defaultModel)?.trim()
    if (!nextModel) return
    const changedConn =
      patch.defaultModel !== undefined ||
      patch.apiKey !== undefined ||
      patch.baseURL !== undefined ||
      patch.apiFormat !== undefined ||
      patch.providerId !== undefined
    if (!changedConn) return
    useSessionStore.getState().setTabModel(activeId, nextModel, id)
    setSessions(prev => prev.map(s => (s.id === activeId ? { ...s, model: nextModel } : s)))
    socketsRef.current.get(activeId)?.send({
      type: 'set_model',
      model: nextModel,
      provider: {
        providerId: merged.providerId,
        apiFormat: merged.apiFormat,
        baseURL: merged.baseURL?.trim() || undefined,
        apiKey: merged.apiKey ?? '',
      },
    })
  }

  /** 权限模式选项（对齐 cc-haha 的图标 + 说明 + 风险标注） */
  const permissionOptions: RichOption[] = [
    { value: 'default', icon: <IconShield />, label: '询问权限', description: '写文件 / 执行命令前先确认' },
    { value: 'acceptEdits', icon: <IconBolt />, label: '自动接受编辑', description: '写文件无需询问，命令仍需确认' },
    { value: 'plan', icon: <IconPlay />, label: '计划模式', description: '只读探索，所有改动需审批', badge: '只读', badgeTone: 'warn' },
    { value: 'dontAsk', icon: <IconBan />, label: '拒绝未批准', description: '拒绝所有未预批准的写 / 执行操作' },
    {
      value: 'bypassPermissions',
      icon: <IconPick />,
      label: '跳过权限',
      description: '对 Shell 和文件系统的完整访问',
      danger: true,
      badge: '高风险',
      badgeTone: 'danger',
    },
  ]

  /** 切换权限模式：更新状态并即时推送到当前会话（若已连接） */
  const changePermissionMode = (mode: string) => {
    setPermissionMode(mode)
    const sock = activeId ? socketsRef.current.get(activeId) : undefined
    sock?.send({ type: 'set_permission_mode', mode })
  }

  // 运行时自发的模式切换（计划批准后退出 plan）同步胶囊显示
  useEffect(() => {
    const onMode = (e: Event) => setPermissionMode((e as CustomEvent<string>).detail)
    window.addEventListener('mutark:permission-mode', onMode)
    return () => window.removeEventListener('mutark:permission-mode', onMode)
  }, [setPermissionMode])

  // 撤销到此处（对齐 Antigravity Undo to here）：弹窗预览 + 确认回退
  const [revertModal, setRevertModal] = useState<{
    sessionId: string
    userIndex: number
    fallbackText: string
    loading: boolean
    busy: boolean
    error: string | null
    preview: RevertPreviewResult | null
  } | null>(null)

  const openRevertDialog = useCallback(
    (sessionId: string, userIndex: number, fallbackText: string) => {
      if (!baseUrl) return
      setRevertModal({
        sessionId,
        userIndex,
        fallbackText,
        loading: true,
        busy: false,
        error: null,
        preview: null,
      })
      void previewRevertSessionApi(baseUrl, sessionId, userIndex)
        .then(preview => {
          setRevertModal(prev =>
            prev && prev.sessionId === sessionId && prev.userIndex === userIndex
              ? { ...prev, loading: false, preview, error: null }
              : prev,
          )
        })
        .catch(err => {
          setRevertModal(prev =>
            prev && prev.sessionId === sessionId && prev.userIndex === userIndex
              ? { ...prev, loading: false, error: (err as Error).message }
              : prev,
          )
        })
    },
    [baseUrl],
  )

  const confirmRevert = useCallback(
    async (restoreFiles: boolean) => {
      if (!baseUrl || !revertModal || revertModal.busy) return
      const { sessionId, userIndex } = revertModal
      setRevertModal(prev => (prev ? { ...prev, busy: true, error: null } : null))
      try {
        const res = await revertSessionApi(baseUrl, sessionId, userIndex, restoreFiles)
        const tabMeta = useSessionStore.getState().tabs.find(t => t.sessionId === sessionId)
        attachSocket(sessionId, tabMeta?.title, tabMeta?.model, tabMeta?.providerCardId)
        setRevertModal(null)
        if (res.restoredText) {
          onInputChange(res.restoredText)
          requestAnimationFrame(() => {
            const el = composerInputRef.current
            if (el) {
              el.focus()
              const end = res.restoredText.length
              el.setSelectionRange(end, end)
            }
          })
        }
        const parts: string[] = []
        if (res.filesResult.restored.length > 0) parts.push(`恢复 ${res.filesResult.restored.length} 个文件`)
        if (res.filesResult.deleted.length > 0) parts.push(`删除 ${res.filesResult.deleted.length} 个新建文件`)
        if (res.filesResult.errors.length > 0) parts.push(`${res.filesResult.errors.length} 个文件恢复失败`)
        const suffix = parts.length > 0 ? `（${parts.join('，')}）` : ''
        useSessionStore.getState().addNotice(
          sessionId,
          `已撤销到此处${suffix}，原消息已放回输入框。`,
        )
        void refreshSessions()
      } catch (err) {
        setRevertModal(prev => (prev ? { ...prev, busy: false, error: (err as Error).message } : null))
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [baseUrl, revertModal, refreshSessions],
  )

  // 全局 Fork 事件（支持侧栏会话、按轮次消息、子 Agent 对话派生）—— 加并发互斥锁防重复触发
  const forkInFlightRef = useRef(false)
  const forkSession = useCallback(
    async (
      sourceSessionId: string,
      opts: {
        title?: string
        cwd?: string
        agentId?: string
        upToTurn?: { kind: 'user' | 'assistant'; userIndex: number }
      } = {},
    ) => {
      if (!baseUrl || forkInFlightRef.current) return
      forkInFlightRef.current = true
      try {
        const res = await forkSessionApi(baseUrl, sourceSessionId, opts)
        const ok = await restoreSession(baseUrl, res.sessionId)
        if (ok) {
          attachSocket(res.sessionId, res.title)
          setSettingsActive(false)
          setScheduledActive(false)
          setView('chat')
          setConnected(true)
        } else {
          useSessionStore.getState().addNotice(sourceSessionId, 'Fork 成功但打开失败（缺少可用的模型/供应商配置）')
        }
        void refreshSessions()
      } catch (err) {
        useSessionStore.getState().addNotice(sourceSessionId, 'Fork 会话失败: ' + (err as Error).message)
      } finally {
        forkInFlightRef.current = false
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [baseUrl, refreshSessions],
  )
  useEffect(() => {
    const onFork = (e: Event) => {
      const detail = (
        e as CustomEvent<{
          sessionId: string
          title?: string
          cwd?: string
          agentId?: string
          upToTurn?: { kind: 'user' | 'assistant'; userIndex: number }
        }>
      ).detail
      if (detail?.sessionId) {
        void forkSession(detail.sessionId, {
          title: detail.title,
          cwd: detail.cwd,
          agentId: detail.agentId,
          upToTurn: detail.upToTurn,
        })
      }
    }
    window.addEventListener('mutark:fork-session', onFork)
    return () => window.removeEventListener('mutark:fork-session', onFork)
  }, [forkSession])

  const disconnect = () => {
    for (const h of handlersRef.current.values()) h.dispose()
    handlersRef.current.clear()
    for (const s of socketsRef.current.values()) s.close()
    socketsRef.current.clear()
    setConnected(false)
    // 清空所有 tabs
    for (const t of useSessionStore.getState().tabs) useSessionStore.getState().closeSession(t.sessionId)
    useTeamStore.getState().resetAll()
    usePlanStore.getState().resetAll()
    useSwarmStore.getState().resetAll()
    setView('chat')
    setSelectedAgent(null)
  }

  // 组件卸载时彻底释放全部 WS 连接与 rAF 事件处理器
  useEffect(() => {
    return () => {
      for (const h of handlersRef.current.values()) h.dispose()
      handlersRef.current.clear()
      for (const s of socketsRef.current.values()) s.close()
      socketsRef.current.clear()
    }
  }, [])

  // 运行中状态
  const RUNNING_STATUSES = ['building_context', 'model_streaming', 'dispatching_tools', 'compacting', 'awaiting_permission']
  const isRunning = RUNNING_STATUSES.includes(session.runStatus)
  const chatItems = useMemo(() => groupChatItems(session.items), [session.items])
  const liveGroup = isRunning && !session.streamingText && !session.contextCompacting ? chatItems.at(-1) : undefined
  const activeSock = () => (activeId ? socketsRef.current.get(activeId) : undefined)
  const filesCountRef = useRef(0)
  filesCountRef.current = files.length

  /** 添加待发送附件：异步 FileReader 副作用移出 setFiles updater（兼容 React StrictMode，避免粘贴图片重复添加） */
  const addFiles = useCallback((list: FileList | File[] | null) => {
    if (!list || list.length === 0) return
    const MAX_FILES = 8
    const room = Math.max(0, MAX_FILES - filesCountRef.current)
    if (room <= 0) return
    const accepted = Array.from(list).slice(0, room)
    const direct: Array<{ name: string; mimeType: string; dataUrl?: string; file?: File; size?: number }> = []
    const imgJobs: Array<Promise<{ name: string; mimeType: string; dataUrl: string; size: number } | null>> = []
    for (const f of accepted) {
      const isImg = f.type.startsWith('image/') && f.size <= 15 * 1024 * 1024
      if (isImg) {
        imgJobs.push(
          new Promise(resolve => {
            const reader = new FileReader()
            reader.onload = () =>
              resolve({
                name: f.name,
                mimeType: f.type || 'image/png',
                dataUrl: String(reader.result ?? ''),
                size: f.size,
              })
            reader.onerror = () => resolve(null)
            reader.readAsDataURL(f)
          }),
        )
      } else {
        direct.push({
          name: f.name,
          mimeType: f.type || 'application/octet-stream',
          file: f,
          size: f.size,
        })
      }
    }
    if (direct.length > 0) {
      setFiles(prev => [...prev, ...direct].slice(0, MAX_FILES))
    }
    if (imgJobs.length > 0) {
      void Promise.all(imgJobs).then(loaded => {
        const ok = loaded.filter(
          (x): x is { name: string; mimeType: string; dataUrl: string; size: number } =>
            !!x && x.dataUrl.startsWith('data:'),
        )
        if (ok.length > 0) setFiles(prev => [...prev, ...ok].slice(0, MAX_FILES))
      })
    }
  }, [])

  const send = (overrideText?: string) => {
    const sock = activeSock()
    const explicitText = typeof overrideText === 'string' ? overrideText : undefined
    const skill = explicitText !== undefined ? null : activeSkill
    const raw = (explicitText !== undefined ? explicitText : input).trim()
    const atts = explicitText !== undefined ? [] : files
    if (!activeId || !sock) return
    if (!raw && atts.length === 0 && !skill) return
    if (raw === '/clear' && atts.length === 0 && !skill) {
      setInput('')
      setSlashQuery(null)
      setMentionSpan(null)
      void connect(activeCwd)
      return
    }
    const text = skill ? (raw ? `/${skill} ${raw}` : `/${skill}`) : raw

    const st = useSessionStore.getState()
    const tab = st.tabs.find(t => t.sessionId === activeId)
    if (tab && /^对话 \d+$/.test(tab.title)) {
      const title = (text || atts[0]?.name || '附件').split('\n')[0].slice(0, 30)
      st.renameTab(activeId, title)
    }

    setInput('')
    setFiles([])
    setSlashQuery(null)
    setMentionSpan(null)
    setActiveSkill(null)

    const sid = activeId
    const dispatch = async () => {
      const uploaded: Array<{ name: string; mimeType: string; dataUrl?: string; path?: string; size?: number }> = []
      for (const a of atts) {
        if (a.dataUrl) {
          uploaded.push({ name: a.name, mimeType: a.mimeType, dataUrl: a.dataUrl, ...(a.size != null ? { size: a.size } : {}) })
        } else if (a.file) {
          try {
            const res = await uploadAttachmentFile(baseUrl, sid, a.file)
            uploaded.push({ name: res.name, mimeType: res.mimeType, path: res.path, size: res.size })
          } catch (err) {
            st.addSystem(sid, `附件「${a.name}」上传失败：${(err as Error).message}`)
          }
        }
      }
      if (!text && uploaded.length === 0) return
      sock.send({
        type: 'user_message',
        id: crypto.randomUUID(),
        text,
        ...(uploaded.length > 0 ? { attachments: uploaded } : {}),
      })
    }
    void dispatch()
  }

  /** 输入框语音听写（对齐 cc-haha） */
  const mainDictation = useComposerDictation({
    baseUrl,
    textareaRef: composerInputRef,
    value: input,
    onChange: v => onInputChange(v),
    onSubmit: send,
    disabled: !connected,
  })

  /** 当前生效工作目录：优先取当前会话项目目录，否则回退全局 cwd */
  const activeCwd = useMemo(() => sessions.find(s => s.id === activeId)?.cwd ?? cwd, [sessions, activeId, cwd])

  // 预加载并随项目/会话切换同步技能列表，确保输入框输 / 即刻有结果
  useEffect(() => {
    if (baseUrl) void useSkillStore.getState().load(baseUrl, activeCwd)
  }, [baseUrl, runtimeToken, activeCwd])

  /** 输入变化：分别检测行首 "/"（命令与工作流）与任意位置 "@"（文件/技能/成员引用） */
  const onInputChange = (value: string, caretOverride?: number) => {
    setInput(value)
    const caret = caretOverride ?? composerInputRef.current?.selectionStart ?? value.length
    const slash = detectSlashTrigger(value, caret)
    if (slash) {
      setSlashQuery(slash.query)
      setSlashIdx(0)
      setMentionSpan(null)
      const sk = useSkillStore.getState()
      if (baseUrl) {
        if (!sk.loaded || sk.cwd !== activeCwd || sk.error) void sk.load(baseUrl, activeCwd)
        else if (sk.skills.length === 0 && !sk.loading) void sk.reload()
      }
      return
    }
    setSlashQuery(null)

    const mention = detectMentionTrigger(value, caret)
    if (mention) {
      setMentionSpan(mention)
      setMentionIdx(0)
      const sk = useSkillStore.getState()
      if (baseUrl && (!sk.loaded || sk.cwd !== activeCwd)) void sk.load(baseUrl, activeCwd)
    } else {
      setMentionSpan(null)
    }
  }

  // "@" 面板打开时防抖搜索当前工作区文件
  useEffect(() => {
    if (!mentionSpan || !baseUrl) {
      setMentionLoadingFiles(false)
      return
    }
    let cancelled = false
    setMentionLoadingFiles(true)
    const timer = window.setTimeout(() => {
      void searchWorkspaceFiles(baseUrl, { sessionId: activeId, cwd: activeCwd, q: mentionSpan.query, limit: 14 })
        .then(hits => {
          if (!cancelled) setMentionFiles(hits)
        })
        .catch(() => {
          if (!cancelled) setMentionFiles([])
        })
        .finally(() => {
          if (!cancelled) setMentionLoadingFiles(false)
        })
    }, 80)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [mentionSpan?.query, Boolean(mentionSpan), baseUrl, activeId, activeCwd])

  const skillSkills = useSkillStore(s => s.skills)
  const skillLoading = useSkillStore(s => s.loading)
  const skillError = useSkillStore(s => s.error)
  const slashEntries = useMemo(
    () => (slashQuery === null ? [] : buildSlashEntries(slashQuery, skillSkills, { inActiveChat: true })),
    [slashQuery, skillSkills],
  )
  const swarmMemberList = useMemo(() => Object.values(swarmBucket.members), [swarmBucket.members])
  const mentionEntries = useMemo(
    () =>
      mentionSpan
        ? buildMentionEntries({
            query: mentionSpan.query,
            skills: skillSkills,
            files: mentionFiles,
            swarmMembers: swarmMemberList,
            isSwarmMode,
          })
        : [],
    [mentionSpan, skillSkills, mentionFiles, swarmMemberList, isSwarmMode],
  )

  /** 选中 "/" 菜单项：内置前缀命令回填、动作命令直发、工作流技能嵌入 chip */
  const pickSlashEntry = (entry: SlashEntry) => {
    setSlashQuery(null)
    if (entry.behavior === 'run') {
      if (entry.name === 'clear') {
        setInput('')
        void connect(activeCwd)
      } else {
        send(`/${entry.name}`)
      }
      return
    }
    if (entry.behavior === 'prefix') {
      const prefix = `/${entry.name} `
      setActiveSkill(null)
      setInput(prefix)
      requestAnimationFrame(() => {
        const el = composerInputRef.current
        if (el) {
          el.focus()
          el.setSelectionRange(prefix.length, prefix.length)
        }
      })
      return
    }
    setActiveSkill(entry.name)
    setInput('')
  }

  /** 选中 "@" 引用项：在光标位置插入 @路径 / @技能名 / @角色 */
  const pickMentionEntry = (entry: MentionEntry) => {
    if (!mentionSpan) return
    const { value, caret } = replaceTriggerSpan(input, mentionSpan, entry.insertText)
    setInput(value)
    setMentionSpan(null)
    requestAnimationFrame(() => {
      const el = composerInputRef.current
      if (el) {
        el.focus()
        el.setSelectionRange(caret, caret)
      }
    })
  }

  /** 供 + 菜单选中技能：直接以 @技能名 插入（或置入 chip） */
  const pickSkill = (name: string) => {
    setActiveSkill(name)
    setSlashQuery(null)
    setMentionSpan(null)
  }

  const stop = () => {
    activeSock()?.send({ type: 'interrupt' })
    // 立即把在途工具标记为中止，避免等待后端回报期间一直转圈
    if (activeId) useSessionStore.getState().cancelRunningTools(activeId)
  }

  const respondPermission = (
    allowed: boolean,
    opts?: { rememberScope?: 'session' | 'persistent'; rememberRule?: string },
  ) => {
    const req = session.pendingPermission
    const sock = activeSock()
    if (!req || !activeId || !sock) return
    sock.send({
      type: 'permission_response',
      payload: {
        requestId: req.requestId,
        allowed,
        ...(opts?.rememberScope ? { rememberScope: opts.rememberScope } : {}),
        ...(opts?.rememberRule ? { rememberRule: opts.rememberRule } : {}),
      },
    })
    useSessionStore.getState().resolvePermission(activeId, req.requestId)
  }

  return (
    <div className="app">
      <header className="topbar">
        <img className="brand-logo" src="./icon-64.png" alt="" />
        <span className="brand">Mutark</span>
        <span className={`dot ${connected ? 'on' : 'off'}`} />
        <span className="status-text">{connected ? session.runStatus : '未连接'}</span>
        {/* 主题三合一：默认只显示当前主题图标；悬停顶栏时展开全部三个 */}
        <div className="theme-switch-3" title="主题：浅色 / 深色 / 跟随系统">
          {(
            [
              ['light', <IconSun size={14} />, '浅色'],
              ['dark', <IconMoon size={14} />, '深色'],
              ['system', <IconMonitor size={14} />, '跟随系统'],
            ] as const
          ).map(([val, icon, label]) => (
            <button
              key={val}
              className={`theme-switch-3-btn ${theme === val ? 'active' : ''} ${theme !== val ? 'collapsed-hide' : ''}`}
              onClick={() => setTheme(val)}
              title={label}
              aria-label={label}
            >
              {icon}
            </button>
          ))}
        </div>
        <div className="spacer" />
        {!settingsActive && !scheduledActive && (
        <div className="top-icon-group">
          {isElectron && (
            <button
              className={`top-icon-btn ${terminalBottomOpen || (!rightCollapsed && rightTab === 'terminal') ? 'active' : ''}`}
              onClick={() => useTerminalStore.getState().toggleBottomPanel(terminalSessionKey, terminalCwd)}
              title="内置终端 (Ctrl+`)"
            >
              <IconTerminal size={15} />
              {liveTerminalCount > 0 && (
                <span className="top-icon-badge is-live">{liveTerminalCount}</span>
              )}
            </button>
          )}
          <button
            className={`top-icon-btn ${activityOpen ? 'active' : ''}`}
            onClick={toggleActivity}
            title="活动（并行子代理、待办与任务进度）"
          >
            <IconList />
            {activityBadgeCount > 0 && (
              <span className={`top-icon-badge ${runningSubAgentCount > 0 ? 'is-live' : ''}`}>
                {activityBadgeCount}
              </span>
            )}
          </button>
          <button
            className={`top-icon-btn ${!sidebarCollapsed ? 'active' : ''}`}
            onClick={() => setSidebarCollapsed(v => !v)}
            title={sidebarCollapsed ? '展开左侧栏' : '收起左侧栏'}
          >
            <IconPanelLeft />
          </button>
          <button
            className={`top-icon-btn ${!rightCollapsed ? 'active' : ''}`}
            onClick={toggleRightPanel}
            title={rightCollapsed ? '展开右侧栏' : '收起右侧栏'}
          >
            <IconPanelRight />
          </button>
        </div>
        )}
        {!settingsActive && !scheduledActive && activeId && isSwarmMode && (
        <button
          className={`team-entry-btn ${view === 'team' ? 'active' : ''}`}
          onClick={() => {
            setSelectedAgent(null)
            setView(v => (v === 'team' ? 'chat' : 'team'))
          }}
          title="Swarm 协作板"
        >
          <IconSwarm />
          <span>Swarm</span>
          {swarmMemberCount > 0 && (
            <span className="team-entry-badge" title="Swarm 成员数">
              {swarmWorkingCount > 0 ? `${swarmWorkingCount}/${swarmMemberCount}` : swarmMemberCount}
            </span>
          )}
        </button>
        )}
        {isElectron && (
          <div className="win-controls">
            <button
              className="win-btn"
              onClick={() => void window.mutarkHost?.winMinimize?.()}
              title="最小化"
              aria-label="最小化"
            >
              <svg width="10" height="10" viewBox="0 0 10 10"><rect x="1" y="4.5" width="8" height="1" fill="currentColor" /></svg>
            </button>
            <button
              className="win-btn"
              onClick={async () => setIsMax(!!(await window.mutarkHost?.winToggleMaximize?.()))}
              title={isMax ? '还原' : '最大化'}
              aria-label={isMax ? '还原' : '最大化'}
            >
              {isMax ? (
                <svg width="10" height="10" viewBox="0 0 10 10">
                  <rect x="1.5" y="3" width="5.5" height="5.5" fill="none" stroke="currentColor" strokeWidth="1" />
                  <path d="M3.5 3 V1.5 H8.5 V6.5 H7" fill="none" stroke="currentColor" strokeWidth="1" />
                </svg>
              ) : (
                <svg width="10" height="10" viewBox="0 0 10 10"><rect x="1.5" y="1.5" width="7" height="7" fill="none" stroke="currentColor" strokeWidth="1" /></svg>
              )}
            </button>
            <button
              className="win-btn win-close"
              onClick={() => void window.mutarkHost?.winClose?.()}
              title="关闭"
              aria-label="关闭"
            >
              <svg width="10" height="10" viewBox="0 0 10 10"><path d="M1.5 1.5 L8.5 8.5 M8.5 1.5 L1.5 8.5" stroke="currentColor" strokeWidth="1.1" fill="none" /></svg>
            </button>
          </div>
        )}
      </header>

      {session.pendingPlan && activeId && (
        <PlanApprovalDialog
          plan={session.pendingPlan.plan}
          onApprove={() => {
            activeSock()?.send({
              type: 'plan_approval_response',
              payload: { requestId: session.pendingPlan!.requestId, approved: true },
            })
            useSessionStore.getState().setPlan(activeId, null)
          }}
          onReject={feedback => {
            activeSock()?.send({
              type: 'plan_approval_response',
              payload: { requestId: session.pendingPlan!.requestId, approved: false, feedback },
            })
            useSessionStore.getState().setPlan(activeId, null)
          }}
        />
      )}

      <RevertConfirmDialog
        open={Boolean(revertModal)}
        loading={Boolean(revertModal?.loading)}
        busy={Boolean(revertModal?.busy)}
        error={revertModal?.error ?? null}
        preview={revertModal?.preview ?? null}
        fallbackText={revertModal?.fallbackText ?? ''}
        onCancel={() => {
          if (!revertModal?.busy) setRevertModal(null)
        }}
        onConfirm={restoreFiles => void confirmRevert(restoreFiles)}
      />

      <div className={`main ${sidebarCollapsed ? 'sidebar-collapsed' : ''} ${activityOpen ? 'activity-open' : ''} ${subagentDrawerVisible ? 'subagent-drawer-open' : ''}`}>
        {!sidebarCollapsed && (
        <ProjectSidebar
          onCollapse={() => setSidebarCollapsed(true)}
          onOpenSettings={() => openSettings()}
          scheduledActive={scheduledActive}
          onOpenScheduled={openScheduled}
          enabledScheduledCount={enabledScheduledCount}
          onOpenMobileConnect={isElectron ? () => openSettings('mobile') : undefined}
          mobileConnectIndicator={mobileConnectIndicator}
          onOpenImConnect={isElectron ? () => openSettings('im') : undefined}
          imConnectIndicator={imConnectIndicator}
          version={appVersion}
          width={sidebarWidth}
          onResizeWidth={setSidebarWidth}
          onNewChatInProject={cwd => {
            setScheduledActive(false)
            void connect(cwd)
          }}
          sessions={sessions}
          activeSessionId={activeId}
          baseUrl={baseUrl}
          onOpenSession={id => {
            setScheduledActive(false)
            void openHistorySession(id)
          }}
          onNewProject={newProject}
          onSessionsChanged={() => void refreshSessions()}
          onSessionDeleted={sessionId => {
            socketsRef.current.get(sessionId)?.close()
            socketsRef.current.delete(sessionId)
            useSessionStore.getState().closeSession(sessionId)
            useTeamStore.getState().removeSession(sessionId)
            usePlanStore.getState().removeSession(sessionId)
            useSwarmStore.getState().removeSession(sessionId)
            useTerminalStore.getState().clearSession(sessionId)
            setSessions(prev => prev.filter(s => s.id !== sessionId))
            if (useSessionStore.getState().tabs.length === 0) {
              setConnected(false)
              setView('chat')
              setSelectedAgent(null)
              if (settingsOpen) setSettingsActive(true)
              else if (scheduledOpen) setScheduledActive(true)
            }
          }}
        />
        )}
        {sidebarCollapsed && (
          <div className="sidebar-rail">
            <button className="sidebar-expand" onClick={() => setSidebarCollapsed(false)} title="展开侧边栏">
              ›
            </button>
            <button className="sidebar-rail-btn" onClick={() => { setScheduledActive(false); void connect() }} title="新建对话" disabled={!baseUrl || !(provider.apiKey || (!isElectron && providers.some(p => p.defaultModel)))}>
              ＋
            </button>
            <button
              className={`sidebar-rail-btn ${scheduledActive ? 'active' : ''}`}
              onClick={openScheduled}
              title="定时任务"
            >
              <IconClock size={15} />
            </button>
            {isElectron && (
              <>
                <button
                  className="sidebar-rail-btn"
                  onClick={() => openSettings('mobile')}
                  title="手机连接"
                >
                  <IconSmartphone size={15} />
                </button>
                <button
                  className="sidebar-rail-btn"
                  onClick={() => openSettings('im')}
                  title="IM 接入"
                >
                  <IconChat size={15} />
                </button>
              </>
            )}
            <button className="sidebar-rail-btn" onClick={() => openSettings()} title="设置">
              ⚙
            </button>
          </div>
        )}
        <div className="content-col">
        {!(!activeId && !settingsActive && !scheduledActive) && (tabs.length > 0 || settingsOpen || scheduledOpen) && (
          <div className="chat-tabs">
            {(() => {
              const order = tabOrder.slice()
              if (settingsOpen && !order.includes(SETTINGS_TAB)) order.push(SETTINGS_TAB)
              if (scheduledOpen && !order.includes(SCHEDULED_TAB)) order.push(SCHEDULED_TAB)
              return order
            })().map(key => {
              const isSettings = key === SETTINGS_TAB
              const isScheduled = key === SCHEDULED_TAB
              if (isSettings && !settingsOpen) return null
              if (isScheduled && !scheduledOpen) return null
              const t = isSettings || isScheduled ? null : tabs.find(x => x.sessionId === key)
              if (!isSettings && !isScheduled && !t) return null
              const isActive = isSettings
                ? settingsActive
                : isScheduled
                  ? scheduledActive
                  : !settingsActive && !scheduledActive && activeId === key
              const title = isSettings ? '⚙ 设置' : isScheduled ? '定时任务' : t!.title
              return (
                <div
                  key={key}
                  className={`chat-tab ${isActive ? 'active' : ''} ${dragTabId === key ? 'dragging' : ''}`}
                  onClick={() => {
                    if (isSettings) {
                      setScheduledActive(false)
                      setSettingsActive(true)
                    } else if (isScheduled) {
                      setSettingsActive(false)
                      setScheduledActive(true)
                    } else {
                      setSettingsActive(false)
                      setScheduledActive(false)
                      switchTab(key)
                    }
                  }}
                  title={title}
                  draggable
                  onDragStart={e => {
                    setDragTabId(key)
                    e.dataTransfer.effectAllowed = 'move'
                    e.dataTransfer.setData('text/plain', key)
                  }}
                  onDragOver={e => {
                    if (dragTabId && dragTabId !== key) e.preventDefault()
                  }}
                  onDrop={e => {
                    e.preventDefault()
                    if (dragTabId && dragTabId !== key) {
                      setTabOrder(prev => {
                        const next = prev.slice()
                        const f = next.indexOf(dragTabId)
                        const to = next.indexOf(key)
                        if (f < 0 || to < 0) return prev
                        next.splice(f, 1)
                        next.splice(to, 0, dragTabId)
                        try {
                          localStorage.setItem('mutark.tab.order', JSON.stringify(next))
                        } catch {
                          /* ignore */
                        }
                        return next
                      })
                    }
                    setDragTabId(null)
                  }}
                  onDragEnd={() => setDragTabId(null)}
                >
                  <span className="chat-tab-title" style={isScheduled ? { display: 'inline-flex', alignItems: 'center', gap: 5 } : undefined}>
                    {isScheduled && <IconClock size={12} />}
                    {title}
                  </span>
                  <button
                    className="chat-tab-close"
                    onClick={e => {
                      e.stopPropagation()
                      if (isSettings) {
                        setSettingsOpen(false)
                        setSettingsActive(false)
                      } else if (isScheduled) {
                        setScheduledOpen(false)
                        setScheduledActive(false)
                      } else closeTab(key)
                    }}
                    title="关闭"
                  >
                    ✕
                  </button>
                </div>
              )
            })}
          </div>
        )}
        {settingsActive ? (
          <SettingsDialog
            open
            onClose={() => {
              setSettingsOpen(false)
              setSettingsActive(false)
            }}
            theme={theme}
            setTheme={setTheme}
            connected={connected}
            baseUrl={baseUrl}
            setBaseUrl={setBaseUrl}
            cwd={cwd}
            setCwd={setCwd}
            permissionMode={permissionMode}
            setPermissionMode={changePermissionMode}
            provider={provider}
            setProvider={setProvider}
            providers={providers}
            defaultProviderId={defaultProviderId}
            setDefaultProvider={handleSetDefaultProvider}
            addProvider={addProvider}
            updateProvider={handleUpdateProvider}
            deleteProvider={deleteProvider}
            reorderProviders={reorderProviders}
            testProviderById={testProviderById}
            baseURL={baseURL}
            setProviderBaseURL={setProviderBaseURL}
            presets={presets}
            presetId={presetId}
            selectPreset={selectPreset}
            modelOptions={modelOptions}
            busy={busy}
            probeMsg={probeMsg}
            doFetchModels={doFetchModels}
            doTestConnection={doTestConnection}
            connect={() => {
              void connect()
              setSettingsOpen(false)
              setSettingsActive(false)
            }}
            disconnect={disconnect}
            contextWindow={contextWindow}
            setContextWindow={changeContextWindow}
            modelLimit={modelLimit}
            requestedTab={settingsRequestedTab}
            onRequestedTabHandled={() => setSettingsRequestedTab(null)}
          />
        ) : scheduledActive ? (
          <ScheduledTasksPage
            baseUrl={baseUrl}
            defaultCwd={activeCwd}
            defaultProvider={
              provider.apiKey
                ? {
                    providerId: providers.find(p => p.id === defaultProviderId)?.id ?? 'default',
                    apiFormat: provider.apiFormat,
                    apiKey: provider.apiKey,
                    baseURL: baseURL.trim() || provider.baseURL || undefined,
                    defaultModel: provider.defaultModel,
                  }
                : undefined
            }
            modelOptions={modelOptions}
            onOpenSession={sid => {
              setScheduledActive(false)
              setSettingsActive(false)
              void refreshSessions()
              void openHistorySession(sid)
            }}
          />
        ) : view === 'team' && activeId && isSwarmMode ? (
          <SwarmPage
            key={activeId}
            sessionId={activeId}
            baseUrl={baseUrl}
            modelChoices={availableModels.map(x => x.model)}
            onBack={() => setView('chat')}
            send={msg => activeSock()?.send(msg as never)}
          />
        ) : (
        <SplitPane
          direction="horizontal"
          defaultSize="75%"
          minSize={480}
          storageKey="mutark.main.split.v5"
          secondCollapsed={rightCollapsed}
          first={
            <section className="chat-pane">
          {!activeId ? (
            <WelcomeScreen
              recentSessions={[...sessions].sort((a, b) => (b.updatedAt ?? 0) - (a.updatedAt ?? 0)).slice(0, 4)}
              onOpenSession={id => void openHistorySession(id)}
              onNewChat={(payload) => {
                if (payload.text.trim() || (payload.attachments && payload.attachments.length > 0)) {
                  pendingFirstMessage.current = payload
                }
                const canStart = Boolean(baseUrl && (provider.apiKey || (!isElectron && providers.some(p => p.defaultModel))))
                void (canStart ? connect() : Promise.resolve(openSettings()))
              }}
              modelChoices={availableModels}
              activeModel={welcomeModel ?? provider.defaultModel}
              onChangeModel={model => setWelcomeModel(model)}
              permissionMode={permissionMode}
              onChangePermissionMode={changePermissionMode}
              reasoning={reasoning}
              onChangeReasoning={changeReasoning}
              baseUrl={baseUrl}
              cwd={cwd}
              provider={
                provider.apiKey
                  ? {
                      providerId: providers.find(p => p.id === defaultProviderId)?.id ?? 'default',
                      apiFormat: provider.apiFormat,
                      apiKey: provider.apiKey,
                      baseURL: baseURL.trim() || provider.baseURL || undefined,
                      defaultModel: provider.defaultModel,
                    }
                  : undefined
              }
              onOpenVoiceSettings={() => openSettings('voice')}
            />
          ) : (
          <>
          <div className="chat-mode-toggle">
            <button
              className={`cmt-btn ${mainMode === 'chat' ? 'active' : ''}`}
              onClick={() => setMainMode('chat')}
              title="对话视图"
            >
              <IconChat /> 对话
            </button>
            <button
              className={`cmt-btn ${mainMode === 'trajectory' ? 'active' : ''}`}
              onClick={() => setMainMode('trajectory')}
              title="轨迹视图"
            >
              <IconTrajectory /> 轨迹
            </button>
          </div>
          {isSwarmMode && (
            <div className="swarm-chat-banner">
              <IconSwarm size={15} />
              <span className="swarm-chat-banner-title">
                Swarm「{swarmBucket.title || '协作群'}」进行中
              </span>
              <span className="swarm-chat-banner-meta">
                {swarmWorkingCount > 0 ? `${swarmWorkingCount} 工作中 · ` : ''}
                {swarmMemberCount} 成员 · #{swarmBucket.headSeq}
              </span>
              <button
                type="button"
                className="swarm-chat-banner-open"
                onClick={() => {
                  setSelectedAgent(null)
                  setView('team')
                }}
              >
                打开 Swarm 工作台 →
              </button>
            </div>
          )}
          <div className="chat-body" style={{ display: mainMode === 'chat' ? undefined : 'none' }}>
          <div className="messages-shell">
          <div className="messages" ref={messagesRef} onScroll={updateScrollLatest}>
            <div className="messages-inner">
              {(() => {
                let userIdx = -1
                let turnStartTs: number | undefined
                return chatItems.map(item => {
                  if ('items' in item) {
                    return item.kind === 'agents'
                      ? (
                        <SubagentGroup
                          key={item.id}
                          items={item.items}
                          live={item === liveGroup || item.items.some(i => !i.result)}
                          selectedAgentId={selectedAgent}
                          onInspectAgent={openSubagentDrawer}
                          onStopAgent={agentId => activeSock()?.send({ type: 'stop_agent', agentId })}
                        />
                      )
                      : <ActivityGroup key={item.id} items={item.items} live={item === liveGroup || item.items.some(i => !i.result)} />
                  }
                  if (item.kind === 'context_compacted') {
                    return <CompactionDivider key={item.id} item={item} />
                  }
                  if (item.kind === 'assistant_text') {
                    const currentUserIdx = userIdx
                    const elapsedMs =
                      turnStartTs != null && item.ts != null && item.ts >= turnStartTs
                        ? item.ts - turnStartTs
                        : undefined
                    return (
                      <div key={item.id} className="msg-turn-wrap assistant">
                        <div className="msg msg-assistant_text">
                          <MarkdownContent content={item.text ?? ''} onLinkClick={href => { if (/^https?:\/\//i.test(href)) openInBrowser(href) }} />
                        </div>
                        <MessageMetaBar
                          text={item.text ?? ''}
                          ts={item.ts}
                          elapsedMs={elapsedMs}
                          align="left"
                          onFork={
                            activeId && currentUserIdx >= 0
                              ? () => void forkSession(activeId, { upToTurn: { kind: 'assistant', userIndex: currentUserIdx } })
                              : undefined
                          }
                        />
                      </div>
                    )
                  }
                  if (item.kind === 'user') {
                    userIdx += 1
                    turnStartTs = item.ts
                    const currentUserIdx = userIdx
                    const atts = item.attachments ?? []
                    const imgAtts = atts.filter(a => (a.mimeType?.startsWith('image/') || a.dataUrl?.startsWith('data:image/')) && a.dataUrl)
                    const fileAtts = atts.filter(a => !imgAtts.includes(a))
                    return (
                      <div key={item.id} className="msg-turn-wrap user">
                        {imgAtts.length > 0 && (
                          <div className="msg-img-strip">
                            {imgAtts.map((a, i) => (
                              <button
                                key={`${a.name}-${i}`}
                                type="button"
                                className="msg-img-thumb"
                                title={`点击放大查看：${a.name}`}
                                onClick={() => a.dataUrl && openImageLightbox(a.dataUrl, a.name)}
                              >
                                <img src={a.dataUrl} alt={a.name} />
                              </button>
                            ))}
                          </div>
                        )}
                        {fileAtts.length > 0 && (
                          <div className="msg-file-cards">
                            {fileAtts.map((a, i) => {
                              const fileName = typeof a === 'string' ? a : (a?.name || '附件')
                              const dot = fileName.lastIndexOf('.')
                              const ext = dot >= 0 ? fileName.slice(dot + 1).toUpperCase().slice(0, 6) : 'FILE'
                              return (
                                <div key={`${fileName}-${i}`} className="msg-file-card" title={fileName}>
                                  <span className="msg-file-badge">{ext}</span>
                                  <div className="msg-file-meta">
                                    <span className="msg-file-name">{fileName}</span>
                                    <span className="msg-file-ext">{ext}</span>
                                  </div>
                                </div>
                              )
                            })}
                          </div>
                        )}
                        {item.text ? (
                          <div
                            className={`msg msg-${item.kind}`}
                            data-turn-id={item.id}
                          >
                            <div className="text">{item.text}</div>
                          </div>
                        ) : null}
                        <MessageMetaBar
                          text={item.text ?? ''}
                          ts={item.ts}
                          align="right"
                          onRevert={
                            activeId
                              ? () => openRevertDialog(activeId, currentUserIdx, item.text ?? '')
                              : undefined
                          }
                          onFork={
                            activeId
                              ? () => void forkSession(activeId, { upToTurn: { kind: 'user', userIndex: currentUserIdx } })
                              : undefined
                          }
                        />
                      </div>
                    )
                  }
                  return (
                    <div
                      key={item.id}
                      className={`msg msg-${item.kind}`}
                    >
                      {item.attachments && item.attachments.length > 0 && (
                        <div className="msg-attachments">
                          {item.attachments.map((a, i) => (
                            <span key={`${a.name}-${i}`} className="msg-attachment-chip" title={a.name}>
                              📎 {a.name}
                            </span>
                          ))}
                        </div>
                      )}
                      {item.text ? <div className="text">{item.text}</div> : null}
                    </div>
                  )
                })
              })()}
              {session.contextCompacting && <CompactionDivider key={activeId} startedAt={session.compactingStartedAt} />}
              {/* 思考占位：仅在有思考增量、尚无正文时显示，避免长思考时界面像卡住 */}
              {session.streamingThinking > 0 && !session.streamingText && (
                <div className="msg msg-thinking-streaming">💭 思考中…（{session.streamingThinking} 字）</div>
              )}
              {/* 流式输出中的临时气泡（content_delta 累积，定稿后由 assistant_message 取代） */}
              {session.streamingText && (
                <div className="msg msg-assistant_text streaming">
                  <MarkdownContent content={session.streamingText} streaming onLinkClick={href => { if (/^https?:\/\//i.test(href)) openInBrowser(href) }} />
                  <span className="stream-caret" />
                </div>
              )}
            </div>
          </div>
            <TurnMinimap items={session.items} />
            {showScrollLatest && (
              <button
                type="button"
                className="scroll-latest-btn"
                onClick={scrollToLatest}
                title="回到最新消息"
                aria-label="回到最新"
              >
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                  <path d="M12 5v14M6 13l6 6 6-6" />
                </svg>
                <span>回到最新</span>
              </button>
            )}
          </div>

          <RunningIndicator bucket={session} />
          <TurnChangeSummary
            items={session.items}
            onUndo={
              activeId
                ? () => {
                    const userItems = session.items.filter(it => it.kind === 'user')
                    if (userItems.length === 0) return
                    const last = userItems[userItems.length - 1]!
                    openRevertDialog(activeId, userItems.length - 1, last.text ?? '')
                  }
                : undefined
            }
          />

          {session.pendingPermission && (() => {
            const perm = session.pendingPermission
            const isHighRisk = perm.riskLevel === 'high' || Boolean(perm.riskReason)
            const ruleToRemember = perm.suggestedRule ?? (perm.toolName !== 'Bash' ? perm.toolName : undefined)
            return (
              <div className={`permission-bar ${isHighRisk ? 'high-risk' : ''}`}>
                <div className="perm-header">
                  <span>
                    需要批准
                    {perm.agentId && perm.agentId !== 'main'
                      ? `（成员 ${teamAgents[perm.agentId]?.name ?? perm.agentId}）`
                      : ''}
                    ：{perm.displayName}
                  </span>
                  {isHighRisk && (
                    <span className="perm-risk-badge">
                      ⚠ 高危{perm.riskReason ? `：${perm.riskReason}` : ''}
                    </span>
                  )}
                </div>
                <pre>{JSON.stringify(perm.input, null, 2).slice(0, 400)}</pre>
                <div className="perm-actions">
                  <button className="approve" onClick={() => respondPermission(true)}>
                    批准
                  </button>
                  {!isHighRisk && ruleToRemember && (
                    <>
                      <button
                        className="remember"
                        title={`仅在当前会话自动放行 ${ruleToRemember}`}
                        onClick={() =>
                          respondPermission(true, { rememberScope: 'session', rememberRule: ruleToRemember })
                        }
                      >
                        本会话允许 {ruleToRemember}
                      </button>
                      <button
                        className="remember persistent"
                        title={`写入 ~/.mutark/permission-rules.json 长期生效`}
                        onClick={() =>
                          respondPermission(true, { rememberScope: 'persistent', rememberRule: ruleToRemember })
                        }
                      >
                        永久记住规则
                      </button>
                    </>
                  )}
                  <button className="deny" onClick={() => respondPermission(false)}>
                    拒绝
                  </button>
                </div>
              </div>
            )
          })()}

          {pendingPlan && (
            <div className="plan-pending-bar">
              <span>
                团队计划「{pendingPlan.teamName}」待审阅（{pendingPlan.members.length} 名成员 / {pendingPlan.tasks.length} 个任务）
              </span>
              <button
                className="plan-pending-go"
                onClick={() => {
                  setSelectedAgent(null)
                  setRightCollapsed(true)
                  setActivityOpen(true)
                }}
              >
                审阅计划 →
              </button>
            </div>
          )}

          <TodoBar
            selectedAgentId={selectedAgent}
            onInspectAgent={openSubagentDrawer}
            onStopAgent={agentId => activeSock()?.send({ type: 'stop_agent', agentId })}
          />
          {/* 提问卡片：停靠在输入框上方常驻，避免被滚动/裁剪看不到 */}
          {session.pendingQuestion && activeId && (
            <div className="ask-dock">
              <AskUserCard
                prompt={session.pendingQuestion}
                onSubmit={(answers, attachments) => {
                  activeSock()?.send({
                    type: 'ask_user_response',
                    payload: {
                      requestId: session.pendingQuestion!.requestId,
                      answers,
                      ...(attachments && attachments.length > 0 ? { attachments } : {}),
                    },
                  })
                  useSessionStore.getState().setQuestion(activeId, null)
                }}
                onCancel={() => {
                  activeSock()?.send({
                    type: 'ask_user_response',
                    payload: { requestId: session.pendingQuestion!.requestId, answers: [], cancelled: true },
                  })
                  useSessionStore.getState().setQuestion(activeId, null)
                }}
              />
            </div>
          )}
          <div
            className="composer"
            onDragOver={e => {
              if (Array.from(e.dataTransfer.items).some(i => i.kind === 'file')) e.preventDefault()
            }}
            onDrop={e => {
              if (e.dataTransfer.files.length > 0) {
                e.preventDefault()
                addFiles(e.dataTransfer.files)
              }
            }}
          >
            <QueuedMessageList
              key={activeId}
              items={session.queue.items}
              paused={session.queue.paused}
              onAction={(action, id, text) => activeSock()?.send({ type: 'queue_action', action, id, text })}
            />
            <div className="composer-box">
              {/* 技能 chip：选中的斜杠技能以 @技能 嵌入，便于与普通输入区分 */}
              {activeSkill && (
                <div className="composer-skills">
                  <span className="composer-skill-chip" title={`引用技能 /${activeSkill}`}>
                    <span className="csc-at">@</span>
                    <span className="csc-name">{activeSkill}</span>
                    <button type="button" className="csc-del" title="移除技能" onClick={() => setActiveSkill(null)}>
                      ×
                    </button>
                  </span>
                </div>
              )}
              {/* 附件预览：图片展示圆角缩略图，文件展示统一矢量图标卡片（对齐 cc-haha） */}
              {files.length > 0 && (
                <div className="composer-files">
                  {files.map((f, i) => {
                    const isImg = (f.mimeType.startsWith('image/') || !!f.dataUrl?.startsWith('data:image/')) && !!f.dataUrl
                    if (isImg) {
                      return (
                        <div key={`${f.name}-${i}`} className="composer-img-chip" title={f.name}>
                          <img src={f.dataUrl} alt={f.name} />
                          <button
                            type="button"
                            className="cic-del"
                            title="移除图片"
                            aria-label="移除图片"
                            onClick={() => setFiles(prev => prev.filter((_, idx) => idx !== i))}
                          >
                            ×
                          </button>
                        </div>
                      )
                    }
                    const dot = f.name.lastIndexOf('.')
                    const ext = dot >= 0 ? f.name.slice(dot + 1).toLowerCase() : ''
                    return (
                      <div key={`${f.name}-${i}`} className="composer-file-chip" title={f.name}>
                        <span className="cfc-ico">
                          <FileIcon ext={ext} size={14} />
                        </span>
                        <span className="cfc-name">{f.name}</span>
                        <button
                          type="button"
                          className="cfc-del"
                          title="移除"
                          aria-label="移除"
                          onClick={() => setFiles(prev => prev.filter((_, idx) => idx !== i))}
                        >
                          ×
                        </button>
                      </div>
                    )
                  })}
                </div>
              )}
              <textarea
                ref={composerInputRef}
                className="composer-input"
                value={input}
                onChange={e => onInputChange(e.target.value, e.target.selectionStart ?? e.target.value.length)}
                onPaste={e => {
                  const pasted = Array.from(e.clipboardData.files)
                  if (pasted.length > 0) {
                    e.preventDefault()
                    addFiles(pasted)
                  }
                }}
                onBlur={() => {
                  setSlashQuery(null)
                  setMentionSpan(null)
                }}
                onKeyDown={e => {
                  if (e.nativeEvent.isComposing || e.keyCode === 229) return
                  // "/" 斜杠命令面板优先处理键盘
                  if (slashQuery !== null && slashEntries.length > 0) {
                    if (e.key === 'ArrowDown') {
                      e.preventDefault()
                      setSlashIdx(i => (i + 1) % slashEntries.length)
                      return
                    }
                    if (e.key === 'ArrowUp') {
                      e.preventDefault()
                      setSlashIdx(i => (i - 1 + slashEntries.length) % slashEntries.length)
                      return
                    }
                    if (e.key === 'Enter' || e.key === 'Tab') {
                      e.preventDefault()
                      pickSlashEntry(slashEntries[slashIdx] ?? slashEntries[0]!)
                      return
                    }
                    if (e.key === 'Escape') {
                      e.preventDefault()
                      setSlashQuery(null)
                      return
                    }
                  }
                  // "@" 引用面板优先处理键盘
                  if (mentionSpan !== null && mentionEntries.length > 0) {
                    if (e.key === 'ArrowDown') {
                      e.preventDefault()
                      setMentionIdx(i => (i + 1) % mentionEntries.length)
                      return
                    }
                    if (e.key === 'ArrowUp') {
                      e.preventDefault()
                      setMentionIdx(i => (i - 1 + mentionEntries.length) % mentionEntries.length)
                      return
                    }
                    if (e.key === 'Enter' || e.key === 'Tab') {
                      e.preventDefault()
                      pickMentionEntry(mentionEntries[mentionIdx] ?? mentionEntries[0]!)
                      return
                    }
                    if (e.key === 'Escape') {
                      e.preventDefault()
                      setMentionSpan(null)
                      return
                    }
                  }
                  // Enter 发送；Shift+Enter 换行
                  if (e.key === 'Enter' && !e.shiftKey) {
                    e.preventDefault()
                    if (!e.repeat) send()
                  }
                }}
                placeholder={isRunning || session.queue.paused ? 'Enter 加入队列，Shift+Enter 换行' : '描述你要做的事…（输入 / 执行命令如 /swarm，输入 @ 引用文件或技能）'}
                disabled={!connected && !(activeId && socketsRef.current.has(activeId))}
              />
              {slashQuery !== null && (
                <SlashMenu
                  entries={slashEntries}
                  activeIndex={slashIdx}
                  onPick={pickSlashEntry}
                  loading={skillLoading}
                  error={skillError}
                  query={slashQuery}
                />
              )}
              {mentionSpan !== null && (
                <MentionMenu
                  entries={mentionEntries}
                  activeIndex={mentionIdx}
                  onPick={pickMentionEntry}
                  loadingFiles={mentionLoadingFiles}
                  query={mentionSpan.query}
                />
              )}
              {/* 底部工具栏（cc-haha 排版）：左 + 菜单，右侧权限胶囊 / 上下文圆环 / 模型 / 推理 / 方形发送 */}
              <div className="composer-toolbar" style={mainDictation.phase !== 'idle' ? { display: 'none' } : undefined}>
                <ComposerPlusMenu
                  disabled={!connected}
                  baseUrl={baseUrl}
                  cwd={activeCwd}
                  onAddFiles={() => filePickerRef.current?.click()}
                  onPickSkill={name => {
                    pickSkill(name)
                    requestAnimationFrame(() => composerInputRef.current?.focus())
                  }}
                  onTriggerSlash={() => {
                    onInputChange('/')
                    requestAnimationFrame(() => {
                      const el = composerInputRef.current
                      if (!el) return
                      el.focus()
                      el.setSelectionRange(1, 1)
                    })
                  }}
                />
                <input
                  ref={filePickerRef}
                  type="file"
                  multiple
                  className="composer-file-input"
                  onChange={e => {
                    addFiles(e.target.files)
                    e.target.value = ''
                  }}
                />
                <div className="composer-spacer" />
                {/* 右侧状态与操作区 */}
                <div className="composer-chips">
                  {/* 权限模式胶囊（带语义色圆点） */}
                  <RichSelect
                    value={permissionMode}
                    options={permissionOptions}
                    onChange={changePermissionMode}
                    triggerIcon={
                      <span
                        className={`composer-perm-dot ${
                          permissionMode === 'bypassPermissions'
                            ? 'danger'
                            : permissionMode === 'plan'
                              ? 'warn'
                              : permissionMode === 'acceptEdits'
                                ? 'accent'
                                : permissionMode === 'dontAsk'
                                  ? 'muted'
                                  : 'ok'
                        }`}
                      />
                    }
                    triggerLabel={permissionOptions.find(o => o.value === permissionMode)?.label ?? '权限'}
                    title="执行权限策略"
                  />
                  {/* 上下文用量圆环 + 悬浮明细卡片（cc-haha 风格） */}
                  <ContextUsagePopover bucket={session} model={activeModel || provider.defaultModel} />
                  {/* 模型选择（无边框 ghost 风格，按供应商分组热切换） */}
                  {connected && (activeModel || provider.defaultModel) && (() => {
                    const enc = (pid: string, model: string) => `${pid}::${model}`
                    const current =
                      (activeTab?.providerCardId
                        ? availableModels.find(x => x.providerId === activeTab.providerCardId && x.model === activeModel)
                        : undefined) ?? availableModels.find(x => x.model === activeModel)
                    const opts = availableModels.map(x => ({
                      value: enc(x.providerId, x.model),
                      label: x.model,
                      group: x.provider,
                      icon: <ModelIcon model={x.model} providerName={x.provider} size={15} />,
                    }))
                    if (activeModel && !current) {
                      opts.unshift({
                        value: enc('', activeModel),
                        label: activeModel,
                        group: '当前模型',
                        icon: <ModelIcon model={activeModel} size={15} />,
                      })
                    }
                    return (
                      <RichSelect
                        variant="ghost"
                        value={current ? enc(current.providerId, current.model) : enc('', activeModel)}
                        options={opts}
                        onChange={v => {
                          const idx = v.indexOf('::')
                          const pid = idx >= 0 ? v.slice(0, idx) : ''
                          const model = idx >= 0 ? v.slice(idx + 2) : v
                          changeModel(model, pid || undefined)
                        }}
                        triggerIcon={
                          <ModelIcon
                            model={activeModel}
                            providerName={current?.provider}
                            size={15}
                          />
                        }
                        triggerLabel={activeModel}
                        title="切换模型（按供应商分组，可在同一对话中热切换）"
                      />
                    )
                  })()}
                  {/* 推理强度（竖线分隔，ghost 紧凑显示） */}
                  {connected && (activeModel || provider.defaultModel) && (
                    <>
                      <span className="composer-divider" aria-hidden="true" />
                      <RichSelect
                        variant="ghost"
                        value={reasoning == null ? 'off' : String(reasoning)}
                        options={[
                          { value: 'off', label: '默认' },
                          { value: '0', label: '低' },
                          { value: '1', label: '中' },
                          { value: '2', label: '高' },
                          { value: '3', label: '极高' },
                          { value: '4', label: '最大' },
                        ]}
                        onChange={v => changeReasoning(v === 'off' ? null : Number(v))}
                        triggerLabel={
                          reasoning == null ? '默认' : ['低', '中', '高', '极高', '最大'][reasoning] ?? '默认'
                        }
                        title="推理强度（仅对支持思考/推理的模型生效）"
                      />
                    </>
                  )}
                </div>
                <PromptOptimizeButton
                  baseUrl={baseUrl}
                  sessionId={activeId}
                  workDir={activeCwd}
                  value={input}
                  onChange={v => onInputChange(v)}
                  disabled={!connected}
                  model={activeModel || provider.defaultModel}
                  provider={
                    provider.apiKey
                      ? {
                          providerId: providers.find(p => p.id === defaultProviderId)?.id ?? 'default',
                          apiFormat: provider.apiFormat,
                          apiKey: provider.apiKey,
                          baseURL: baseURL.trim() || provider.baseURL || undefined,
                          defaultModel: activeModel || provider.defaultModel,
                        }
                      : undefined
                  }
                />
                <VoiceInputButton
                  dictation={mainDictation}
                  baseUrl={baseUrl}
                  disabled={!connected}
                  onOpenVoiceSettings={() => openSettings('voice')}
                />
                <button
                  className={`composer-send ${isRunning ? 'stop' : 'send'}`}
                  onClick={isRunning ? stop : () => send()}
                  disabled={!connected || (!isRunning && !input.trim() && files.length === 0 && !activeSkill)}
                  title={isRunning ? '停止当前任务' : '发送'}
                  aria-label={isRunning ? '停止' : '发送'}
                >
                  {isRunning ? <span className="stop-square" /> : <IconArrowUp size={16} />}
                </button>
              </div>
              {mainDictation.phase !== 'idle' && <VoiceRecordingBar dictation={mainDictation} />}
            </div>
          </div>
          </div>
          {mainMode === 'trajectory' && activeId && (
            <TrajectoryView baseUrl={baseUrl} sessionId={activeId} refreshKey={session.items.length} />
          )}
          </>
          )}
          {(hasBottomTerminalTabs || terminalBottomOpen) && (
            <div
              className={`terminal-bottom-dock ${terminalBottomOpen ? '' : 'is-hidden'}`}
              style={{ height: terminalBottomOpen ? terminalBottomHeight : 0 }}
            >
              {terminalBottomOpen && (
                <div
                  className={`terminal-resize-handle ${terminalDragging ? 'is-dragging' : ''}`}
                  title="拖动调整终端高度"
                  onPointerDown={startTerminalBottomResize}
                />
              )}
              <TerminalDock
                sessionKey={terminalSessionKey}
                activeSessionId={activeId}
                dock="bottom"
                cwd={terminalCwd}
                visible={terminalBottomOpen}
                onMoveToSide={() => {
                  setRightCollapsed(false)
                  setRightTab('terminal')
                }}
                onSendSelectionToChat={sendTerminalSelectionToChat}
                onCollapseBottom={() => useTerminalStore.getState().setBottomOpen(terminalSessionKey, false)}
              />
            </div>
          )}
            </section>
          }
          second={
        <section className="team-pane">
          <div className="team-tabs">
            <div className="right-tabs">
              {([
                ['files', '文件'],
                ['preview', '预览'],
                ['browser', '浏览器'],
                ...(isElectron ? ([['terminal', '终端']] as const) : []),
                ['requests', '请求'],
              ] as const).map(([key, label]) => (
                <button
                  key={key}
                  className={`right-tab ${rightTab === key ? 'active' : ''}`}
                  onClick={() => setRightTab(key)}
                >
                  {label}
                </button>
              ))}
            </div>
          </div>
          {rightTab === 'files' && (
            <FilesPanel
              baseUrl={baseUrl}
              sessionId={activeId}
              onOpenFile={p => {
                setPreviewPath(p)
                // 点击文件树打开的是内置预览，不是浏览器
                setRightTab('preview')
              }}
            />
          )}
          {rightTab === 'preview' && (
            <PreviewPanel
              baseUrl={baseUrl}
              sessionId={activeId}
              path={previewPath}
              rootDir={sessions.find(s => s.id === activeId)?.cwd ?? cwd}
              onOpenFile={p => setPreviewPath(p)}
            />
          )}
          {browserMounted && (
            <div style={{ display: rightTab === 'browser' ? 'contents' : 'none' }}>
              <BrowserPreview url={browserUrl} />
            </div>
          )}
          {isElectron && (hasSideTerminalTabs || rightTab === 'terminal') && (
            <div style={{ display: rightTab === 'terminal' ? 'flex' : 'none', flex: 1, minHeight: 0, flexDirection: 'column' }}>
              <TerminalDock
                sessionKey={terminalSessionKey}
                activeSessionId={activeId}
                dock="side"
                cwd={terminalCwd}
                visible={!rightCollapsed && rightTab === 'terminal'}
                onSendSelectionToChat={sendTerminalSelectionToChat}
              />
            </div>
          )}
          {rightTab === 'requests' && (
            activeId ? (
              <RequestTrace baseUrl={baseUrl} sessionId={activeId} refreshKey={session.items.length} />
            ) : (
              <div className="empty">连接后查看请求</div>
            )
          )}
        </section>
          }
        />
        )}
        </div>
      </div>
      <ActivityDialog
        open={activityOpen}
        onClose={() => setActivityOpen(false)}
        selectedAgentId={selectedAgent}
        onInspectAgent={openSubagentDrawer}
        onStopAgent={agentId => activeSock()?.send({ type: 'stop_agent', agentId })}
        onApprovePlan={planId => activeSock()?.send({ type: 'plan_approve', planId })}
        onRejectPlan={(planId, feedback) => activeSock()?.send({ type: 'plan_reject', planId, feedback })}
      />
      {subagentDrawerVisible && (
        <SubagentDrawer
          agentId={selectedAgent}
          onClose={() => setSelectedAgent(null)}
          onSelectAgent={id => setSelectedAgent(id)}
          onSend={(agentId, text) => activeSock()?.send({ type: 'agent_reply', agentId, text })}
          onStop={agentId => activeSock()?.send({ type: 'stop_agent', agentId })}
        />
      )}
      <ImageLightbox />
      <AppDialogHost />
    </div>
  )
}

function formatMsgTime(ts?: number): string {
  if (!ts || !Number.isFinite(ts)) return ''
  const d = new Date(ts)
  const month = d.getMonth() + 1
  const day = d.getDate()
  const hh = String(d.getHours()).padStart(2, '0')
  const mm = String(d.getMinutes()).padStart(2, '0')
  return `${month}月${day}日 ${hh}:${mm}`
}

function formatMsgElapsed(ms?: number): string {
  if (ms == null || !Number.isFinite(ms) || ms < 0) return ''
  const sec = Math.floor(ms / 1000)
  if (sec < 60) return `耗时 ${sec} 秒`
  const min = Math.floor(sec / 60)
  const rem = sec % 60
  return rem > 0 ? `耗时 ${min} 分 ${rem} 秒` : `耗时 ${min} 分`
}

const MessageMetaBar = memo(function MessageMetaBar({
  text,
  ts,
  elapsedMs,
  align,
  onRevert,
  onFork,
}: {
  text: string
  ts?: number
  elapsedMs?: number
  align: 'left' | 'right'
  onRevert?: () => void
  onFork?: () => void
}) {
  const [copied, setCopied] = useState(false)
  const timeLabel = formatMsgTime(ts)
  const elapsedLabel = formatMsgElapsed(elapsedMs)
  const metaParts = [timeLabel, elapsedLabel].filter(Boolean)

  const handleCopy = () => {
    if (!text) return
    void copyText(text).then(ok => {
      if (!ok) return
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1200)
    })
  }

  return (
    <div className={`msg-meta-bar ${align === 'right' ? 'align-right' : ''}`}>
      {onRevert && (
        <button
          type="button"
          className="msg-meta-btn"
          onClick={onRevert}
          title="撤销到此处"
          aria-label="撤销到此处"
        >
          <IconUndo size={13} />
        </button>
      )}
      <button
        type="button"
        className={`msg-meta-btn ${copied ? 'copied' : ''}`}
        onClick={handleCopy}
        title={copied ? '已复制' : '复制'}
        aria-label="复制"
      >
        {copied ? '✓' : <IconCopy size={13} />}
      </button>
      {onFork && (
        <button
          type="button"
          className="msg-meta-btn"
          onClick={onFork}
          title="从此轮次 Fork 派生新对话"
          aria-label="Fork"
        >
          <IconFork size={13} />
        </button>
      )}
      {metaParts.length > 0 && (
        <span className="msg-meta-text">{metaParts.join(' · ')}</span>
      )}
    </div>
  )
})
