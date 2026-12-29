/**
 * 桌面端「IM 接入」设置页
 *
 * 还原并升级 cc-haha 的 IM 接入真实体验：
 *   - 顶部全平台实时连接概览条 + 一键重启
 *   - 6 位 60 分钟一次性配对码（实时倒计时 + 一键复制 /pair 指令）+ 跨平台已配对用户解绑
 *   - 默认项目目录与允许项目根目录白名单（原生文件夹选择器）
 *   - 7 大平台分段标签：飞书 / 钉钉 / 企业微信 / 微信 / Telegram / Slack / QQ
 *   - 每个已配置平台均具备统一实时健康态面板（在线时长、最近收发、错误详情、启停、一键重连、二次确认解绑）
 *   - 扫码一键建机器人/扫码登录（飞书/钉钉/企业微信/微信/QQ）+ Slack 一键 Manifest + 手动凭据折叠表单
 */

import { useCallback, useEffect, useMemo, useState } from 'react'
import {
  IM_PLATFORMS,
  imAdaptersApi,
  type AdapterHealthState,
  type AdapterRuntimeStatus,
  type ImAdapterConfig,
  type ImPlatform,
  type PairedUser,
} from '../../api/imAdapters'
import { useQrBinding } from '../../hooks/useQrBinding'
import { useImAdapterStore } from '../../stores/imAdapterStore'
import { copyText } from '../../utils/clipboard'
import { IconCopy, IconEye, IconEyeOff, IconFolder, IconGlobe, IconQrCode, IconRefresh } from '../../components/icons'
import { MuseConfigCard } from './MuseConfigCard'
import './imAdapters.css'

const PLATFORM_META: Record<
  ImPlatform,
  {
    name: string
    shortDesc: string
    hasQr: boolean
    qrButtonLabel?: string
    qrHint?: string
  }
> = {
  feishu: {
    name: '飞书 / Lark',
    shortDesc: '官方 WebSocket 长连接 · CardKit 流式卡片 · 按钮交互审批',
    hasQr: true,
    qrButtonLabel: '飞书扫码一键创建机器人',
    qrHint: '使用飞书扫描二维码并确认，将自动创建预填权限与事件订阅的专属机器人，无需手动复制密钥。',
  },
  dingtalk: {
    name: '钉钉',
    shortDesc: 'Stream 长连接 · AI Card 流式卡片 · 零公网配置',
    hasQr: true,
    qrButtonLabel: '钉钉扫码一键创建机器人',
    qrHint: '使用钉钉扫描二维码并确认，将自动完成机器人注册并回填 Client ID / Secret。',
  },
  wecom: {
    name: '企业微信',
    shortDesc: '官方智能机器人 WS 长连接 · streamId 原地流式气泡',
    hasQr: true,
    qrButtonLabel: '企业微信扫码接入机器人',
    qrHint: '使用企业微信管理员扫码，自动创建并授权智能机器人。',
  },
  wechat: {
    name: '微信',
    shortDesc: 'iLink 协议长轮询 · 输入中状态 · 零公网地址',
    hasQr: true,
    qrButtonLabel: '微信扫码登录绑定',
    qrHint: '使用微信扫描二维码确认登录；若登录态过期，可随时点击重新扫码续期。',
  },
  telegram: {
    name: 'Telegram',
    shortDesc: 'Long Polling 长轮询 · 原地流式编辑 · InlineKeyboard 审批按钮',
    hasQr: false,
  },
  slack: {
    name: 'Slack',
    shortDesc: 'Socket Mode 长连接 · 线程内流式更新 · 一键 Manifest 建应用',
    hasQr: false,
  },
  qq: {
    name: 'QQ 机器人',
    shortDesc: 'QQ 开放平台 WS 网关 · 私聊 stream_messages 流式输出',
    hasQr: true,
    qrButtonLabel: 'QQ 扫码创建机器人',
    qrHint: '使用 QQ 扫描二维码创建并授权机器人；二维码到期时会自动刷新。',
  },
  muse: {
    name: 'Muse (MCP)',
    shortDesc: 'Meta Muse 官方 Remote Streamable HTTP MCP · 随包 cloudflared · Bearer + OAuth 2.1',
    hasQr: false,
  },
}

const STATE_LABEL: Record<AdapterHealthState, string> = {
  online: '在线',
  starting: '启动中',
  reconnecting: '重连中',
  auth_expired: '认证已过期',
  error: '连接异常',
  stopped: '已停止',
}

function formatRelTime(ts: number | null): string {
  if (!ts) return '—'
  const d = new Date(ts)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}

function formatCountdown(expiresAt: number | null, now: number): string {
  if (!expiresAt) return ''
  const rem = Math.max(0, Math.floor((expiresAt - now) / 1000))
  const m = Math.floor(rem / 60)
  const s = rem % 60
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`
}

function openExternal(url: string) {
  if (window.mutarkHost?.openExternal) {
    void window.mutarkHost.openExternal(url)
  } else {
    window.open(url, '_blank', 'noopener')
  }
}

export interface ImAdaptersTabProps {
  baseUrl: string
  defaultCwd?: string
}

export function ImAdaptersTab({ baseUrl, defaultCwd }: ImAdaptersTabProps) {
  const config = useImAdapterStore(s => s.config)
  const statuses = useImAdapterStore(s => s.statuses)
  const loaded = useImAdapterStore(s => s.loaded)
  const storeLoading = useImAdapterStore(s => s.loading)
  const storeError = useImAdapterStore(s => s.error)
  const activePlatform = useImAdapterStore(s => s.activePlatform)
  const setActivePlatform = useImAdapterStore(s => s.setActivePlatform)
  const setStoreConfig = useImAdapterStore(s => s.setConfig)
  const setStatuses = useImAdapterStore(s => s.setStatuses)
  const bootstrapStore = useImAdapterStore(s => s.bootstrap)
  const refreshStatusStore = useImAdapterStore(s => s.refreshStatus)

  const [saving, setSaving] = useState(false)
  const [restarting, setRestarting] = useState(false)
  const [localError, setLocalError] = useState<string | null>(null)
  const [toast, setToast] = useState<string | null>(null)
  const [nowTick, setNowTick] = useState(() => Date.now())

  // 工作区边界草稿（初始化直接读缓存，实现 0ms 秒开）
  const [defaultDirDraft, setDefaultDirDraft] = useState(() => config?.defaultProjectDir || defaultCwd || '')
  const [rootsDraft, setRootsDraft] = useState<string[]>(() => config?.allowedProjectRoots ?? [])
  const [newRootInput, setNewRootInput] = useState('')
  const [workspaceDirty, setWorkspaceDirty] = useState(false)

  // 解绑二次确认
  const [confirmUnbindPlatform, setConfirmUnbindPlatform] = useState<ImPlatform | null>(null)
  const [confirmUnbindUserKey, setConfirmUnbindUserKey] = useState<string | null>(null)

  const error = localError ?? storeError
  const setError = setLocalError

  const showToast = useCallback((msg: string) => {
    setToast(msg)
    setTimeout(() => setToast(prev => (prev === msg ? null : prev)), 2400)
  }, [])

  const applyLoadedConfig = useCallback(
    (cfg: ImAdapterConfig) => {
      setStoreConfig(cfg)
      setDefaultDirDraft(cfg.defaultProjectDir || defaultCwd || '')
      setRootsDraft(cfg.allowedProjectRoots ?? [])
      setWorkspaceDirty(false)
    },
    [defaultCwd, setStoreConfig],
  )

  // 当缓存从后端静默更新且用户未手动编辑工作区草稿时同步表单
  useEffect(() => {
    if (!config || workspaceDirty) return
    setDefaultDirDraft(config.defaultProjectDir || defaultCwd || '')
    setRootsDraft(config.allowedProjectRoots ?? [])
  }, [config, defaultCwd, workspaceDirty])

  // 打开页面时后台静默刷新最新配置与状态（已有缓存时零阻塞、不显示 loading）
  useEffect(() => {
    if (!baseUrl) return
    void bootstrapStore(baseUrl)
  }, [baseUrl, bootstrapStore])

  // 每 5 秒刷新实时连接态（走 store in-flight 去重，不与 App.tsx 冲突堆积）
  useEffect(() => {
    if (!baseUrl) return
    const timer = setInterval(() => {
      void refreshStatusStore(baseUrl)
    }, 5_000)
    return () => clearInterval(timer)
  }, [baseUrl, refreshStatusStore])

  // 1 秒刷新配对码倒计时
  useEffect(() => {
    if (!config?.pairing?.code || !config.pairing.expiresAt) return
    const timer = setInterval(() => setNowTick(Date.now()), 1_000)
    return () => clearInterval(timer)
  }, [config?.pairing?.code, config?.pairing?.expiresAt])

  const statusMap = useMemo(() => {
    const map = new Map<ImPlatform, AdapterRuntimeStatus>()
    for (const s of statuses) map.set(s.platform, s)
    return map
  }, [statuses])

  const allPairedUsers = useMemo(() => {
    if (!config) return []
    const rows: Array<{ platform: ImPlatform; user: PairedUser }> = []
    for (const p of IM_PLATFORMS) {
      const users = config[p]?.pairedUsers ?? []
      for (const u of users) rows.push({ platform: p, user: u })
    }
    return rows.sort((a, b) => b.user.pairedAt - a.user.pairedAt)
  }, [config])

  const configuredPlatforms = useMemo(
    () => statuses.filter(s => s.configured),
    [statuses],
  )

  const handleGeneratePairing = async () => {
    setSaving(true)
    try {
      const res = await imAdaptersApi.generatePairingCode(baseUrl)
      applyLoadedConfig(res.config)
      showToast('已生成新的 6 位配对码（60 分钟内有效）')
    } catch (err) {
      setError(err instanceof Error ? err.message : '生成配对码失败')
    } finally {
      setSaving(false)
    }
  }

  const handleRemovePairedUser = async (platform: ImPlatform, userId: string | number) => {
    const key = `${platform}:${userId}`
    if (confirmUnbindUserKey !== key) {
      setConfirmUnbindUserKey(key)
      return
    }
    setConfirmUnbindUserKey(null)
    setSaving(true)
    try {
      const res = await imAdaptersApi.removePairedUser(baseUrl, platform, userId)
      applyLoadedConfig(res.config)
      showToast('已解绑该用户（即时生效）')
    } catch (err) {
      setError(err instanceof Error ? err.message : '解绑用户失败')
    } finally {
      setSaving(false)
    }
  }

  const handleSaveWorkspace = async () => {
    setSaving(true)
    try {
      const updated = await imAdaptersApi.updateConfig(baseUrl, {
        defaultProjectDir: defaultDirDraft.trim(),
        allowedProjectRoots: rootsDraft.map(s => s.trim()).filter(Boolean),
      })
      applyLoadedConfig(updated)
      showToast('已保存项目目录边界并同步到运行中的 IM 机器人')
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存目录边界失败')
    } finally {
      setSaving(false)
    }
  }

  const handlePickDefaultDir = async () => {
    const picked = await window.mutarkHost?.pickDir?.()
    if (picked) {
      setWorkspaceDirty(true)
      setDefaultDirDraft(picked)
      if (!rootsDraft.includes(picked)) {
        setRootsDraft(prev => [...prev, picked])
      }
    }
  }

  const handlePickAllowedRoot = async () => {
    const picked = await window.mutarkHost?.pickDir?.()
    if (picked && !rootsDraft.includes(picked)) {
      setWorkspaceDirty(true)
      setRootsDraft(prev => [...prev, picked])
    }
  }

  const handleAddRootManual = () => {
    const t = newRootInput.trim()
    if (!t) return
    setWorkspaceDirty(true)
    if (!rootsDraft.includes(t)) setRootsDraft(prev => [...prev, t])
    setNewRootInput('')
  }

  const handleRestart = async (target?: ImPlatform) => {
    setRestarting(true)
    try {
      const res = await imAdaptersApi.restartRuntime(baseUrl, target)
      setStatuses(res.platforms)
      showToast(target ? `已重连 ${PLATFORM_META[target].name}` : '已重启全部已启用 IM 平台')
    } catch (err) {
      setError(err instanceof Error ? err.message : '重启失败')
    } finally {
      setRestarting(false)
    }
  }

  const handleSavePlatformPatch = async (patch: Partial<ImAdapterConfig>, okMsg = '配置已保存并自动应用') => {
    setSaving(true)
    try {
      const updated = await imAdaptersApi.updateConfig(baseUrl, patch)
      applyLoadedConfig(updated)
      const rt = await imAdaptersApi.getRuntimeStatus(baseUrl)
      setStatuses(rt.platforms)
      setError(null)
      showToast(okMsg)
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存配置失败')
    } finally {
      setSaving(false)
    }
  }

  const handleUnbindPlatform = async (platform: ImPlatform) => {
    if (confirmUnbindPlatform !== platform) {
      setConfirmUnbindPlatform(platform)
      return
    }
    setConfirmUnbindPlatform(null)
    setSaving(true)
    try {
      const updated = await imAdaptersApi.unbindPlatform(baseUrl, platform)
      applyLoadedConfig(updated)
      const rt = await imAdaptersApi.getRuntimeStatus(baseUrl)
      setStatuses(rt.platforms)
      showToast(`已解绑 ${PLATFORM_META[platform].name}`)
    } catch (err) {
      setError(err instanceof Error ? err.message : '解绑失败')
    } finally {
      setSaving(false)
    }
  }

  if (!loaded && (storeLoading || !error)) {
    return (
      <section className="settings-section im-section">
        <div className="im-card">
          <div className="im-desc">正在加载 IM 接入配置...</div>
        </div>
      </section>
    )
  }

  if (!loaded && error) {
    return (
      <section className="settings-section im-section">
        <div className="im-error-banner">{error}</div>
        <div className="im-btn-row">
          <button
            type="button"
            className="im-btn primary"
            onClick={() => {
              setLocalError(null)
              void bootstrapStore(baseUrl, true)
            }}
          >
            <IconRefresh size={14} />
            <span>重新加载</span>
          </button>
        </div>
      </section>
    )
  }

  const pairing = config?.pairing
  const pairingActive = Boolean(pairing?.code && pairing.expiresAt && pairing.expiresAt > nowTick)
  const activeStatus = statusMap.get(activePlatform)

  return (
    <section className="settings-section im-section">
      <div className="im-header">
        <div>
          <h3>IM 接入</h3>
          <p className="im-desc">
            将本机 Mutark 接入飞书、钉钉、企业微信、微信、Telegram、Slack、QQ 或 Meta Muse (MCP)。IM 机器人均走官方长连接/长轮询，Meta Muse 走官方 Remote Streamable HTTP MCP 与随包 cloudflared 隧道，凭据加密存储于本机，与桌面端共享完整会话与安全白名单。
          </p>
        </div>
        {toast && <div className="im-toast">{toast}</div>}
      </div>

      {error && <div className="im-error-banner">{error}</div>}

      {/* 顶部实时连接概览 */}
      <div className="im-overview-bar">
        <div className="im-overview-pills">
          {configuredPlatforms.length === 0 ? (
            <span className="im-desc">尚未绑定任何 IM 平台，请在下方选择一个平台开始扫码接入。</span>
          ) : (
            configuredPlatforms.map(s => (
              <button
                key={s.platform}
                type="button"
                className="im-pill"
                onClick={() => setActivePlatform(s.platform)}
              >
                <span className={`im-status-dot ${s.state}`} />
                <span>{PLATFORM_META[s.platform].name}</span>
                <span className="im-health-meta">{STATE_LABEL[s.state]}</span>
              </button>
            ))
          )}
        </div>
        {configuredPlatforms.length > 0 && (
          <button
            type="button"
            className="im-btn sm"
            disabled={restarting}
            onClick={() => void handleRestart()}
          >
            <IconRefresh size={13} />
            <span>{restarting ? '重启中...' : '全部重连'}</span>
          </button>
        )}
      </div>

      {/* 1. 访问安全与一次性配对 */}
      <div className="im-card">
        <div className="im-card-head">
          <div>
            <h4 className="im-card-title">访问安全与用户配对</h4>
            <p className="im-card-sub">
              默认拒绝所有陌生消息（且绝不下载未授权附件）。生成一次性配对码后，在任意已绑定的 IM 机器人对话框中发送 <code>/pair 配对码</code> 即可授权自己使用。
            </p>
          </div>
          <button
            type="button"
            className="im-btn primary"
            disabled={saving}
            onClick={() => void handleGeneratePairing()}
          >
            {pairingActive ? '重新生成配对码' : '生成配对码'}
          </button>
        </div>

        {pairingActive && pairing?.code && (
          <div className="im-pair-box">
            <div className="im-pair-code-wrap">
              <span className="im-pair-code">{pairing.code}</span>
              <span className="im-pair-cmd">/pair {pairing.code}</span>
              <span className="im-pair-ttl">
                剩余 {formatCountdown(pairing.expiresAt, nowTick)}（单次有效）
              </span>
            </div>
            <button
              type="button"
              className="im-btn sm"
              onClick={() => {
                void copyText(`/pair ${pairing.code}`)
                showToast('已复制配对指令')
              }}
            >
              <IconCopy size={13} />
              <span>复制指令</span>
            </button>
          </div>
        )}

        {allPairedUsers.length > 0 && (
          <div className="im-user-list">
            {allPairedUsers.map(({ platform, user }) => {
              const key = `${platform}:${user.userId}`
              const confirming = confirmUnbindUserKey === key
              return (
                <div key={key} className="im-user-row">
                  <div className="im-user-meta">
                    <span className="im-platform-tag">{PLATFORM_META[platform].name}</span>
                    <span className="im-user-name">{user.displayName || String(user.userId)}</span>
                    <span className="im-user-id">{String(user.userId)}</span>
                  </div>
                  <button
                    type="button"
                    className={`im-btn sm ${confirming ? 'danger' : ''}`}
                    onClick={() => void handleRemovePairedUser(platform, user.userId)}
                    onBlur={() => setConfirmUnbindUserKey(prev => (prev === key ? null : prev))}
                  >
                    {confirming ? '确认解绑？' : '解绑'}
                  </button>
                </div>
              )
            })}
          </div>
        )}
      </div>

      {/* 2. 默认项目目录与允许根目录边界 */}
      <div className="im-card">
        <div className="im-card-head">
          <div>
            <h4 className="im-card-title">默认项目目录与允许访问边界</h4>
            <p className="im-card-sub">
              IM 端发起 <code>/new</code> 或 <code>/projects</code> 仅能访问下列允许根目录内的项目；默认目录会自动加入白名单。
            </p>
          </div>
          <button
            type="button"
            className="im-btn primary sm"
            disabled={saving}
            onClick={() => void handleSaveWorkspace()}
          >
            保存目录设置
          </button>
        </div>

        <div className="im-field">
          <label>默认项目目录</label>
          <div className="im-path-row">
            <input
              className="im-input mono"
              value={defaultDirDraft}
              onChange={e => {
                setWorkspaceDirty(true)
                setDefaultDirDraft(e.target.value)
              }}
              placeholder="例如 D:\Projects\MyApp"
            />
            {window.mutarkHost?.pickDir && (
              <button type="button" className="im-btn" onClick={() => void handlePickDefaultDir()}>
                <IconFolder size={14} />
                <span>选择目录</span>
              </button>
            )}
          </div>
        </div>

        <div className="im-field">
          <label>允许的项目根目录白名单</label>
          <div className="im-path-row">
            <input
              className="im-input mono"
              value={newRootInput}
              onChange={e => setNewRootInput(e.target.value)}
              onKeyDown={e => {
                if (e.key === 'Enter') handleAddRootManual()
              }}
              placeholder="输入根目录路径后回车，或点击右侧选择文件夹"
            />
            <button type="button" className="im-btn sm" onClick={handleAddRootManual}>
              添加
            </button>
            {window.mutarkHost?.pickDir && (
              <button type="button" className="im-btn sm" onClick={() => void handlePickAllowedRoot()}>
                <IconFolder size={13} />
                <span>浏览</span>
              </button>
            )}
          </div>
          {rootsDraft.length > 0 && (
            <div className="im-roots-list">
              {rootsDraft.map(root => (
                <span key={root} className="im-root-chip" title={root}>
                  <span>{root}</span>
                  <button
                    type="button"
                    className="im-root-remove"
                    aria-label="移除根目录"
                    onClick={() => {
                      setWorkspaceDirty(true)
                      setRootsDraft(prev => prev.filter(r => r !== root))
                    }}
                  >
                    ×
                  </button>
                </span>
              ))}
            </div>
          )}
        </div>
      </div>

      {/* 3. 7 大平台分段切换与配置面板 */}
      <div className="im-platform-tabs" role="tablist" aria-label="IM 平台">
        {IM_PLATFORMS.map(p => {
          const st = statusMap.get(p)
          return (
            <button
              key={p}
              type="button"
              role="tab"
              aria-selected={activePlatform === p}
              className={`im-platform-tab ${activePlatform === p ? 'active' : ''}`}
              onClick={() => {
                setActivePlatform(p)
                setConfirmUnbindPlatform(null)
              }}
            >
              {st?.configured && <span className={`im-status-dot ${st.state}`} />}
              <span>{PLATFORM_META[p].name}</span>
            </button>
          )
        })}
      </div>

      {activePlatform === 'muse' ? (
        <MuseConfigCard
          key="muse"
          baseUrl={baseUrl}
          config={config ?? {}}
          status={activeStatus}
          saving={saving}
          restarting={restarting}
          confirmUnbind={confirmUnbindPlatform === 'muse'}
          onSavePatch={handleSavePlatformPatch}
          onRestart={() => void handleRestart('muse')}
          onUnbind={() => void handleUnbindPlatform('muse')}
          onCancelUnbind={() => setConfirmUnbindPlatform(null)}
          onMuseSynced={(cfg, list, msg) => {
            applyLoadedConfig(cfg)
            setStatuses(list)
            setError(null)
            showToast(msg)
          }}
          showToast={showToast}
        />
      ) : (
        <PlatformConfigCard
          key={activePlatform}
          platform={activePlatform}
          baseUrl={baseUrl}
          config={config ?? {}}
          status={activeStatus}
          saving={saving}
          restarting={restarting}
          confirmUnbind={confirmUnbindPlatform === activePlatform}
          onSavePatch={handleSavePlatformPatch}
          onRestart={() => void handleRestart(activePlatform)}
          onUnbind={() => void handleUnbindPlatform(activePlatform)}
          onCancelUnbind={() => setConfirmUnbindPlatform(null)}
          onQrBound={async cfg => {
            if (cfg) applyLoadedConfig(cfg)
            const rt = await imAdaptersApi.getRuntimeStatus(baseUrl).catch(() => null)
            if (rt) setStatuses(rt.platforms)
            showToast(`${PLATFORM_META[activePlatform].name} 扫码绑定成功，已自动启动连接！`)
          }}
          showToast={showToast}
        />
      )}
    </section>
  )
}

interface PlatformCardProps {
  platform: ImPlatform
  baseUrl: string
  config: ImAdapterConfig
  status?: AdapterRuntimeStatus
  saving: boolean
  restarting: boolean
  confirmUnbind: boolean
  onSavePatch: (patch: Partial<ImAdapterConfig>, okMsg?: string) => Promise<void>
  onRestart: () => void
  onUnbind: () => void
  onCancelUnbind: () => void
  onQrBound: (cfg?: ImAdapterConfig) => Promise<void>
  showToast: (msg: string) => void
}

function PlatformConfigCard(props: PlatformCardProps) {
  const { platform, baseUrl, config, status, saving, restarting } = props
  const meta = PLATFORM_META[platform]
  const [showSecrets, setShowSecrets] = useState(false)

  // 平台表单草稿
  const [feishuDomain, setFeishuDomain] = useState<'feishu' | 'lark'>(config.feishu?.domain ?? 'feishu')
  const [feishuStreaming, setFeishuStreaming] = useState<boolean>(config.feishu?.streamingCard !== false)
  const [f1, setF1] = useState(() => {
    switch (platform) {
      case 'feishu': return config.feishu?.appId ?? ''
      case 'dingtalk': return config.dingtalk?.clientId ?? ''
      case 'wecom': return config.wecom?.botId ?? ''
      case 'telegram': return config.telegram?.botToken ?? ''
      case 'slack': return config.slack?.botToken ?? ''
      case 'qq': return config.qq?.appId ?? ''
      case 'wechat': return config.wechat?.accountId ?? ''
      case 'muse': return ''
    }
  })
  const [f2, setF2] = useState(() => {
    switch (platform) {
      case 'feishu': return config.feishu?.appSecret ?? ''
      case 'dingtalk': return config.dingtalk?.clientSecret ?? ''
      case 'wecom': return config.wecom?.secret ?? ''
      case 'slack': return config.slack?.appToken ?? ''
      case 'qq': return config.qq?.appSecret ?? ''
      default: return ''
    }
  })
  const [allowListText, setAllowListText] = useState(() => {
    const list = config[platform]?.allowedUsers ?? []
    return list.join(', ')
  })

  // Slack Manifest
  const [slackManifest, setSlackManifest] = useState<{ manifest: string; createAppUrl: string } | null>(null)
  useEffect(() => {
    if (platform !== 'slack') return
    void imAdaptersApi
      .getSlackManifest(baseUrl)
      .then(setSlackManifest)
      .catch(() => {})
  }, [baseUrl, platform])

  // 统一扫码状态机
  const qr = useQrBinding({
    start: async () => {
      if (platform === 'feishu') {
        const res = await imAdaptersApi.beginFeishuRegistration(baseUrl, feishuDomain)
        return {
          sessionKey: res.sessionKey,
          qrDataUrl: res.qrDataUrl,
          verificationUrl: res.verificationUri,
          intervalMs: res.intervalSeconds * 1000,
          expiresAt: Date.now() + res.expiresInSeconds * 1000,
          message: res.message,
        }
      }
      if (platform === 'dingtalk') {
        const res = await imAdaptersApi.beginDingtalkRegistration(baseUrl)
        return {
          sessionKey: res.deviceCode,
          qrDataUrl: res.qrDataUrl,
          verificationUrl: res.verificationUriComplete,
          intervalMs: res.intervalSeconds * 1000,
          expiresAt: Date.now() + res.expiresInSeconds * 1000,
          message: res.message,
        }
      }
      if (platform === 'wecom') {
        const res = await imAdaptersApi.startWecomLogin(baseUrl)
        return {
          sessionKey: res.sessionKey,
          qrDataUrl: res.qrDataUrl,
          verificationUrl: res.verificationUrl,
          intervalMs: res.pollIntervalMs,
          expiresAt: res.expiresAt,
          message: res.message,
        }
      }
      if (platform === 'qq') {
        const res = await imAdaptersApi.startQqLogin(baseUrl)
        return {
          sessionKey: res.sessionKey,
          qrDataUrl: res.qrDataUrl,
          verificationUrl: res.verificationUrl,
          intervalMs: res.pollIntervalMs,
          message: res.message,
        }
      }
      const res = await imAdaptersApi.startWechatLogin(baseUrl)
      return {
        sessionKey: res.sessionKey,
        qrDataUrl: res.qrDataUrl,
        verificationUrl: res.qrcodeUrl,
        intervalMs: 2_500,
        expiresAt: Date.now() + 5 * 60_000,
        message: res.message,
      }
    },
    poll: async key => {
      if (platform === 'feishu') {
        const res = await imAdaptersApi.pollFeishuRegistration(baseUrl, key)
        if (res.status === 'success') return { status: 'success', config: res.config }
        if (res.status === 'waiting') {
          return {
            status: 'waiting',
            intervalMs: (res.intervalSeconds ?? 5) * 1000,
            message: res.message,
          }
        }
        return {
          status: res.status === 'expired' ? 'expired' : 'error',
          message: res.message,
        }
      }
      if (platform === 'dingtalk') {
        const res = await imAdaptersApi.pollDingtalkRegistration(baseUrl, key)
        if (res.status === 'SUCCESS') return { status: 'success', config: res.config }
        if (res.status === 'EXPIRED' || res.status === 'TIMEOUT') {
          return { status: 'expired', message: '钉钉二维码已过期，请重新生成。' }
        }
        if (res.status === 'FAILED' || res.status === 'DENIED') {
          return { status: 'error', message: res.failReason || '钉钉授权失败，请重试。' }
        }
        return { status: 'waiting', message: '等待钉钉扫码并确认创建机器人...' }
      }
      if (platform === 'wecom') {
        const res = await imAdaptersApi.pollWecomLogin(baseUrl, key)
        if (res.connected) return { status: 'success', config: res.config }
        if (res.status === 'expired') return { status: 'expired', message: res.message }
        if (res.status === 'failed' || res.status === 'not_started') {
          return { status: 'error', message: res.message }
        }
        return { status: 'waiting', message: res.message }
      }
      if (platform === 'qq') {
        const res = await imAdaptersApi.pollQqLogin(baseUrl, key)
        if (res.connected) return { status: 'success', config: res.config }
        if (res.status === 'expired') return { status: 'expired', message: res.message }
        if (res.status === 'failed' || res.status === 'not_started') {
          return { status: 'error', message: res.message }
        }
        return {
          status: 'waiting',
          message: res.message,
          qrDataUrl: res.qrDataUrl,
          verificationUrl: res.verificationUrl,
        }
      }
      const res = await imAdaptersApi.pollWechatLogin(baseUrl, key)
      if (res.connected) return { status: 'success', config: res.config }
      if (res.status === 'expired') return { status: 'expired', message: res.message }
      if (res.status === 'scaned' || res.status === 'scaned_but_redirect') {
        return { status: 'scanned', message: res.message }
      }
      if (res.status === 'not_started') return { status: 'error', message: res.message }
      return { status: 'waiting', message: res.message }
    },
    cancel: async key => {
      if (platform === 'feishu') await imAdaptersApi.cancelFeishuRegistration(baseUrl, key)
      else if (platform === 'wecom') await imAdaptersApi.cancelWecomLogin(baseUrl, key)
      else if (platform === 'qq') await imAdaptersApi.cancelQqLogin(baseUrl, key)
      else if (platform === 'wechat') await imAdaptersApi.cancelWechatLogin(baseUrl, key)
    },
    onSuccess: cfg => {
      void props.onQrBound(cfg)
    },
  })

  const parseAllowList = (): string[] =>
    allowListText
      .split(/[\n,，\s]+/)
      .map(s => s.trim())
      .filter(Boolean)

  const handleSaveManual = async () => {
    const allowed = parseAllowList()
    if (platform === 'feishu') {
      await props.onSavePatch({
        feishu: {
          appId: f1.trim(),
          appSecret: f2.trim(),
          domain: feishuDomain,
          streamingCard: feishuStreaming,
          allowedUsers: allowed,
          enabled: true,
        },
      })
    } else if (platform === 'dingtalk') {
      await props.onSavePatch({
        dingtalk: {
          clientId: f1.trim(),
          clientSecret: f2.trim(),
          allowedUsers: allowed,
          enabled: true,
        },
      })
    } else if (platform === 'wecom') {
      await props.onSavePatch({
        wecom: {
          botId: f1.trim(),
          secret: f2.trim(),
          allowedUsers: allowed,
          enabled: true,
        },
      })
    } else if (platform === 'telegram') {
      const nums = allowed.map(s => Number(s)).filter(n => Number.isSafeInteger(n) && n > 0)
      await props.onSavePatch({
        telegram: {
          botToken: f1.trim(),
          allowedUsers: nums,
          enabled: true,
        },
      })
    } else if (platform === 'slack') {
      await props.onSavePatch({
        slack: {
          botToken: f1.trim(),
          appToken: f2.trim(),
          allowedUsers: allowed,
          enabled: true,
        },
      })
    } else if (platform === 'qq') {
      await props.onSavePatch({
        qq: {
          appId: f1.trim(),
          appSecret: f2.trim(),
          allowedUsers: allowed,
          enabled: true,
        },
      })
    } else if (platform === 'wechat') {
      await props.onSavePatch({
        wechat: { allowedUsers: allowed },
      })
    }
  }

  const configured = Boolean(status?.configured)
  const enabled = config[platform]?.enabled !== false

  return (
    <div className="im-card">
      <div className="im-card-head">
        <div>
          <h4 className="im-card-title">{meta.name}</h4>
          <p className="im-card-sub">{meta.shortDesc}</p>
        </div>
        {configured && (
          <div className="im-health-actions">
            <button
              type="button"
              className="im-btn sm"
              disabled={saving}
              onClick={() =>
                void props.onSavePatch(
                  { [platform]: { enabled: !enabled } } as Partial<ImAdapterConfig>,
                  enabled ? `已暂停 ${meta.name}` : `已恢复 ${meta.name}`,
                )
              }
            >
              {enabled ? '暂停连接' : '恢复连接'}
            </button>
            <button
              type="button"
              className="im-btn sm"
              disabled={restarting || !enabled}
              onClick={props.onRestart}
            >
              <IconRefresh size={13} />
              <span>重连</span>
            </button>
            <button
              type="button"
              className={`im-btn sm ${props.confirmUnbind ? 'danger' : ''}`}
              disabled={saving}
              onClick={props.onUnbind}
              onBlur={props.onCancelUnbind}
            >
              {props.confirmUnbind ? '确认解绑？' : '解绑'}
            </button>
          </div>
        )}
      </div>

      {/* 统一全平台实时连接健康栏 */}
      {configured && status && (
        <>
          <div className="im-health-bar">
            <div className="im-health-left">
              <span className="im-health-badge">
                <span className={`im-status-dot ${status.state}`} />
                <span>{STATE_LABEL[status.state]}</span>
              </span>
              {status.accountLabel && (
                <span className="im-health-meta">账号：{status.accountLabel}</span>
              )}
              <span className="im-health-meta">最近收到：{formatRelTime(status.lastInboundAt)}</span>
              <span className="im-health-meta">最近回复：{formatRelTime(status.lastOutboundAt)}</span>
            </div>
            {status.pid && <span className="im-health-meta">Worker PID {status.pid}</span>}
          </div>
          {status.lastError && (status.state === 'error' || status.state === 'auth_expired' || status.state === 'reconnecting') && (
            <div className="im-error-banner">{status.lastError}</div>
          )}
        </>
      )}

      {/* 飞书专属选项（域名切换 + CardKit 流式卡片） */}
      {platform === 'feishu' && (
        <div className="im-field-grid">
          <div className="im-field">
            <label>租户版本</label>
            <div className="im-btn-row">
              <button
                type="button"
                className={`im-btn sm ${feishuDomain === 'feishu' ? 'primary' : ''}`}
                onClick={() => {
                  setFeishuDomain('feishu')
                  if (configured) void props.onSavePatch({ feishu: { domain: 'feishu' } })
                }}
              >
                飞书（中国版）
              </button>
              <button
                type="button"
                className={`im-btn sm ${feishuDomain === 'lark' ? 'primary' : ''}`}
                onClick={() => {
                  setFeishuDomain('lark')
                  if (configured) void props.onSavePatch({ feishu: { domain: 'lark' } })
                }}
              >
                Lark（国际版）
              </button>
            </div>
          </div>
          <div className="im-field">
            <label>CardKit 流式卡片</label>
            <div className="im-btn-row">
              <button
                type="button"
                className={`im-btn sm ${feishuStreaming ? 'primary' : ''}`}
                onClick={() => {
                  const next = !feishuStreaming
                  setFeishuStreaming(next)
                  if (configured) void props.onSavePatch({ feishu: { streamingCard: next } })
                }}
              >
                {feishuStreaming ? '已开启（实时流式打字卡片）' : '已关闭（普通文本消息）'}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* 扫码一键绑定主流程（飞书 / 钉钉 / 企业微信 / 微信 / QQ） */}
      {meta.hasQr && (
        <div className="im-qr-panel">
          {qr.qrImage ? (
            <div className="im-qr-frame">
              <img src={qr.qrImage} alt={`${meta.name} 二维码`} />
            </div>
          ) : (
            <div className="im-qr-frame" style={{ color: '#6b707a', flexDirection: 'column', gap: 6 }}>
              <IconQrCode size={42} />
              <span style={{ fontSize: 12 }}>点击按钮生成二维码</span>
            </div>
          )}
          <div className="im-qr-info">
            <div className="im-qr-status">
              {qr.status === 'idle'
                ? configured
                  ? `${meta.name} 已完成绑定，如需更换机器人或续期可重新扫码`
                  : meta.qrHint
                : qr.message}
            </div>
            <div className="im-qr-actions">
              <button
                type="button"
                className="im-btn primary"
                disabled={qr.status === 'starting'}
                onClick={() => void qr.begin()}
              >
                <IconQrCode size={14} />
                <span>
                  {qr.status === 'starting'
                    ? '生成中...'
                    : qr.status === 'waiting' || qr.status === 'scanned'
                      ? '刷新二维码'
                      : configured
                        ? '重新扫码绑定'
                        : meta.qrButtonLabel}
                </span>
              </button>
              {qr.verificationUrl && (platform === 'feishu' || platform === 'dingtalk') && (
                <button
                  type="button"
                  className="im-btn"
                  onClick={() => openExternal(qr.verificationUrl!)}
                >
                  <IconGlobe size={14} />
                  <span>在浏览器中打开</span>
                </button>
              )}
              {(qr.status === 'waiting' || qr.status === 'scanned' || qr.status === 'starting') && (
                <button type="button" className="im-btn" onClick={qr.cancel}>
                  取消
                </button>
              )}
            </div>
          </div>
        </div>
      )}

      {/* Slack Manifest 一键引导 */}
      {platform === 'slack' && slackManifest && (
        <div className="im-card" style={{ background: 'var(--surface)', padding: 12 }}>
          <div className="im-card-head">
            <div>
              <h5 className="im-card-title" style={{ fontSize: 13 }}>
                第一步：通过预填 Manifest 创建 Slack App（免公网 URL）
              </h5>
              <p className="im-card-sub">
                已预填 Socket Mode、私聊事件订阅与最小权限集。创建后在 OAuth &amp; Permissions 获取 <code>xoxb-</code>，在 Basic Information → App-Level Tokens 生成 <code>xapp-</code>（勾选 <code>connections:write</code>）。
              </p>
            </div>
            <div className="im-btn-row">
              <button
                type="button"
                className="im-btn primary sm"
                onClick={() => openExternal(slackManifest.createAppUrl)}
              >
                <IconGlobe size={13} />
                <span>一键创建 Slack App</span>
              </button>
              <button
                type="button"
                className="im-btn sm"
                onClick={() => {
                  void copyText(slackManifest.manifest)
                  props.showToast('已复制 Slack App Manifest JSON')
                }}
              >
                <IconCopy size={13} />
                <span>复制 Manifest</span>
              </button>
            </div>
          </div>
          <details className="im-details">
            <summary>查看完整 Manifest JSON</summary>
            <div className="im-details-body">
              <pre className="im-manifest-pre">{slackManifest.manifest}</pre>
            </div>
          </details>
        </div>
      )}

      {/* 手动凭据 / Token 与白名单表单 */}
      {meta.hasQr ? (
        <details className="im-details">
          <summary>高级选项：手动填写凭据与预置用户白名单</summary>
          <div className="im-details-body">
            {renderManualFields({
              platform,
              f1,
              f2,
              setF1,
              setF2,
              allowListText,
              setAllowListText,
              showSecrets,
              setShowSecrets,
              saving,
              onSave: handleSaveManual,
            })}
          </div>
        </details>
      ) : (
        <div className="im-details-body" style={{ marginTop: 4 }}>
          {renderManualFields({
            platform,
            f1,
            f2,
            setF1,
            setF2,
            allowListText,
            setAllowListText,
            showSecrets,
            setShowSecrets,
            saving,
            onSave: handleSaveManual,
          })}
        </div>
      )}
    </div>
  )
}

function renderManualFields(p: {
  platform: ImPlatform
  f1: string
  f2: string
  setF1: (v: string) => void
  setF2: (v: string) => void
  allowListText: string
  setAllowListText: (v: string) => void
  showSecrets: boolean
  setShowSecrets: (v: boolean) => void
  saving: boolean
  onSave: () => Promise<void>
}) {
  const secretType = p.showSecrets ? 'text' : 'password'
  const fieldDefs: Record<
    ImPlatform,
    { l1?: string; p1?: string; s1?: boolean; l2?: string; p2?: string; s2?: boolean; allowHint: string }
  > = {
    feishu: {
      l1: 'App ID',
      p1: 'cli_xxxxxxxxxxxx',
      l2: 'App Secret',
      p2: '留空或保留 **** 掩码则不覆盖已有密钥',
      s2: true,
      allowHint: '飞书 open_id 列表（逗号或换行分隔，留空则仅使用 /pair 配对）',
    },
    dingtalk: {
      l1: 'Client ID (AppKey)',
      p1: 'dingxxxxxxxxxxxx',
      l2: 'Client Secret (AppSecret)',
      p2: '留空或保留 **** 掩码则不覆盖已有密钥',
      s2: true,
      allowHint: '钉钉 staffId 列表（逗号分隔，可留空走 /pair 配对）',
    },
    wecom: {
      l1: 'Bot ID',
      p1: '企业微信智能机器人 botId',
      l2: 'Secret',
      p2: '留空或保留 **** 掩码则不覆盖已有密钥',
      s2: true,
      allowHint: '企业微信 userid 列表（逗号分隔，可留空走 /pair 配对）',
    },
    wechat: {
      allowHint: '微信 iLink userId 白名单（逗号分隔，一般直接使用上方 /pair 配对即可）',
    },
    telegram: {
      l1: 'Bot Token（来自 @BotFather）',
      p1: '123456789:AAxxxxxxxxxxxxxxxxxxxxxxxx',
      s1: true,
      allowHint: 'Telegram 数字用户 ID 白名单（逗号分隔，可留空直接使用 /pair 配对）',
    },
    slack: {
      l1: 'Bot User OAuth Token (xoxb-)',
      p1: 'xoxb-...',
      s1: true,
      l2: 'App-Level Token (xapp-)',
      p2: 'xapp-...',
      s2: true,
      allowHint: 'Slack Member ID 列表（如 U01234567，逗号分隔，可留空走 /pair 配对）',
    },
    qq: {
      l1: 'App ID',
      p1: 'QQ 开放平台 AppID',
      l2: 'App Secret',
      p2: '留空或保留 **** 掩码则不覆盖已有密钥',
      s2: true,
      allowHint: 'QQ openid 白名单（逗号分隔，可留空走 /pair 配对）',
    },
    muse: {
      allowHint: '',
    },
  }

  const def = fieldDefs[p.platform]

  return (
    <>
      {(def.l1 || def.l2) && (
        <div className="im-field-grid">
          {def.l1 && (
            <div className="im-field">
              <label>{def.l1}</label>
              <div className="im-secret-wrap">
                <input
                  className="im-input mono"
                  type={def.s1 ? secretType : 'text'}
                  value={p.f1}
                  onChange={e => p.setF1(e.target.value)}
                  placeholder={def.p1}
                />
                {def.s1 && (
                  <button
                    type="button"
                    className="im-btn sm"
                    onClick={() => p.setShowSecrets(!p.showSecrets)}
                    title={p.showSecrets ? '隐藏密钥' : '显示密钥'}
                  >
                    {p.showSecrets ? <IconEyeOff size={14} /> : <IconEye size={14} />}
                  </button>
                )}
              </div>
            </div>
          )}
          {def.l2 && (
            <div className="im-field">
              <label>{def.l2}</label>
              <div className="im-secret-wrap">
                <input
                  className="im-input mono"
                  type={def.s2 ? secretType : 'text'}
                  value={p.f2}
                  onChange={e => p.setF2(e.target.value)}
                  placeholder={def.p2}
                />
                {def.s2 && (
                  <button
                    type="button"
                    className="im-btn sm"
                    onClick={() => p.setShowSecrets(!p.showSecrets)}
                    title={p.showSecrets ? '隐藏密钥' : '显示密钥'}
                  >
                    {p.showSecrets ? <IconEyeOff size={14} /> : <IconEye size={14} />}
                  </button>
                )}
              </div>
            </div>
          )}
        </div>
      )}

      <div className="im-field">
        <label>预置允许用户（可选）</label>
        <input
          className="im-input mono"
          value={p.allowListText}
          onChange={e => p.setAllowListText(e.target.value)}
          placeholder={def.allowHint}
        />
        <span className="im-field-hint">{def.allowHint}</span>
      </div>

      <div className="im-btn-row">
        <button
          type="button"
          className="im-btn primary"
          disabled={p.saving}
          onClick={() => void p.onSave()}
        >
          {p.saving ? '保存中...' : '保存并立即生效'}
        </button>
      </div>
    </>
  )
}
