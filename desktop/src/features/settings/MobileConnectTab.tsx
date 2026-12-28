/**
 * 桌面端「手机连接」设置页 —— 深度对齐 cc-haha H5AccessSettings + PublicAccessSettings
 *
 * 包含两种连接方式：
 *   1. 外出连接（Cloudflare）：快速连接（免账号/免域名）与固定域名（Tunnel Token 自动提取 + 路由等待 + 公网自检），
 *      支持风险隐私确认弹窗、实时状态与中间态阶段显示、7 类精准错误提示、5 分钟一次性二维码、
 *      1 秒轮询实时审批待配对手机、已配对设备列表与立即撤销、随桌面启动恢复与防休眠开关；
 *   2. 同一 Wi-Fi（局域网直连）：热启停开关 + 首次风险确认、高对比白底二维码、一键复制扫码链接、
 *      重新生成令牌、Wi-Fi 切换失效 IP 警告与一键切换建议 IP、高级设置（主机/固定端口热生效/断连保活秒数/令牌显隐）。
 */

import { useCallback, useEffect, useRef, useState } from 'react'
import QRCode from 'qrcode'
import {
  DEFAULT_PUBLIC_ACCESS_PORT,
  PUBLIC_ACCESS_CONSENT_VERSION,
  findCloudflareTunnelToken,
  h5AccessApi,
  isBrowserSafePort,
  publicAccessApi,
  type DesktopPublicAccessError,
  type DesktopPublicAccessStatus,
  type H5AccessDiagnostics,
  type H5AccessSettings,
  type H5AccessSnapshot,
  type PublicAccessDevice,
  type PublicAccessServerStatus,
} from '../../api/mobileConnect'
import { copyText } from '../../utils/clipboard'
import {
  IconCopy,
  IconEye,
  IconEyeOff,
  IconGlobe,
  IconQrCode,
  IconRefresh,
  IconWifi,
} from '../../components/icons'

const CLOUDFLARE_DASHBOARD = 'https://dash.cloudflare.com/?to=/:account/tunnels'
const CLOUDFLARE_GUIDE = 'https://developers.cloudflare.com/tunnel/get-started/'

const PRIVACY_TEXT = [
  '已配对的手机可以查看会话、发送指令、响应工具/提问/计划审批、切换已配置的模型与权限模式，并只读预览工作区文件。所有操作都在这台电脑上执行。',
  '外出连接经由 Cloudflare 发布，HTTPS 保护传输，但不代表端到端加密。二维码内含 5 分钟一次性配对凭据，请仅批准你自己的手机。',
  '手机无法查看或修改电脑上的 API Key、MCP、插件、技能或操作电脑设置。电脑需保持开机、联网且未休眠，你可以随时关闭入口或撤销设备。',
].join('\n\n')

const LAN_CONFIRM_TEXT =
  '开启后，同一局域网内的手机可扫描本页 5 分钟一次性二维码提交配对请求，经你在这台电脑上点击「允许配对」后才能连接与操作会话。\n\n请仅在家庭或可信办公 Wi-Fi 下开启，切勿将一次性配对链接或备用访问令牌分享给他人；离开局域网请改用「外出连接（Cloudflare）」。'

function buildLanPairUrl(baseUrl: string | null, secret: string | null): string | null {
  if (!baseUrl || !secret) return null
  try {
    const url = new URL(baseUrl)
    url.hash = new URLSearchParams({ lanPair: secret }).toString()
    return url.toString()
  } catch {
    return `${baseUrl.replace(/\/+$/, '')}/#lanPair=${encodeURIComponent(secret)}`
  }
}

function extractLanHostDraft(baseUrl: string | null): string {
  if (!baseUrl) return ''
  try {
    const u = new URL(baseUrl)
    if (
      u.protocol === 'http:' &&
      u.port &&
      (u.hostname.startsWith('192.168.') ||
        u.hostname.startsWith('10.') ||
        /^172\.(1[6-9]|2\d|3[0-1])\./.test(u.hostname))
    ) {
      return u.hostname
    }
    return baseUrl
  } catch {
    return baseUrl
  }
}

function buildPublicUrlFromDraft(draft: string, activePort: number | null, currentUrl: string | null): string | null {
  const trimmed = draft.trim()
  if (!trimmed) return null
  if (/^[a-z][a-z0-9+.-]*:\/\//i.test(trimmed)) return trimmed
  const port = activePort ? `:${activePort}` : (() => {
    try {
      const p = currentUrl ? new URL(currentUrl).port : ''
      return p ? `:${p}` : ''
    } catch {
      return ''
    }
  })()
  return `http://${trimmed}${port}`
}

function formatDateTime(ts: number): string {
  try {
    const d = new Date(ts)
    const pad = (n: number) => String(n).padStart(2, '0')
    return `${d.getMonth() + 1}/${d.getDate()} ${pad(d.getHours())}:${pad(d.getMinutes())}`
  } catch {
    return ''
  }
}

function openExternalUrl(url: string) {
  if (window.mutarkHost?.openExternal) {
    void window.mutarkHost.openExternal(url)
  } else {
    window.open(url, '_blank', 'noopener')
  }
}

export interface MobileConnectTabProps {
  baseUrl: string
  onOpenNetworkSettings?: () => void
}

export function MobileConnectTab({ baseUrl, onOpenNetworkSettings }: MobileConnectTabProps) {
  const hasPublicBridge = typeof window !== 'undefined' && !!window.mutarkHost?.publicAccess
  const [method, setMethod] = useState<'remote' | 'lan'>(() => (hasPublicBridge ? 'remote' : 'lan'))
  const [toast, setToast] = useState<string | null>(null)

  const showToast = useCallback((msg: string) => {
    setToast(msg)
    setTimeout(() => setToast(prev => (prev === msg ? null : prev)), 2200)
  }, [])

  return (
    <section className="settings-section mobile-connect-section">
      <div className="mc-header">
        <div>
          <h3>手机连接</h3>
          <p className="mc-desc">
            用手机浏览器扫码即可随时查看任务进度、发送指令、审批工具调用与计划；任务始终在本机电脑上运行，无需安装额外 VPN。
          </p>
        </div>
        {toast && <div className="mc-toast">{toast}</div>}
      </div>

      {/* 顶部连接方式分段切换 */}
      <div className="mc-method-tabs" role="tablist" aria-label="连接方式">
        {hasPublicBridge && (
          <button
            type="button"
            role="tab"
            aria-selected={method === 'remote'}
            className={`mc-method-tab ${method === 'remote' ? 'active' : ''}`}
            onClick={() => setMethod('remote')}
          >
            <IconGlobe size={15} />
            <span>外出连接（Cloudflare）</span>
          </button>
        )}
        <button
          type="button"
          role="tab"
          aria-selected={method === 'lan'}
          className={`mc-method-tab ${method === 'lan' ? 'active' : ''}`}
          onClick={() => setMethod('lan')}
        >
          <IconWifi size={15} />
          <span>同一 Wi-Fi（局域网直连）</span>
        </button>
      </div>
      <p className="mc-method-hint">
        {method === 'remote'
          ? '离开家或办公室后使用蜂窝网络或其他 Wi-Fi 连接电脑；桌面端自动管理 Cloudflare 隧道与独立受限网关。'
          : '手机和电脑连着同一个可信 Wi-Fi 时直接访问，零公网延迟，扫码申请配对并在本页批准后即可连接。'}
      </p>

      {method === 'remote' && hasPublicBridge ? (
        <PublicAccessPanel
          baseUrl={baseUrl}
          onToast={showToast}
          onOpenNetworkSettings={onOpenNetworkSettings}
        />
      ) : (
        <LanAccessPanel baseUrl={baseUrl} onToast={showToast} />
      )}
    </section>
  )
}

// ===========================================================================
// 1. 外出连接（Cloudflare）面板
// ===========================================================================

function PublicAccessPanel({
  baseUrl,
  onToast,
  onOpenNetworkSettings,
}: {
  baseUrl: string
  onToast: (msg: string) => void
  onOpenNetworkSettings?: () => void
}) {
  const bridge = window.mutarkHost?.publicAccess
  const [status, setStatus] = useState<DesktopPublicAccessStatus | null>(null)
  const latestStatus = useRef<DesktopPublicAccessStatus | null>(null)
  const pairingRevision = useRef(0)
  const [server, setServer] = useState<PublicAccessServerStatus | null>(null)
  const [mode, setMode] = useState<'quick' | 'named'>('quick')
  const [tunnelToken, setTunnelToken] = useState('')
  const [localPort, setLocalPort] = useState(String(DEFAULT_PUBLIC_ACCESS_PORT))
  const [serviceCopied, setServiceCopied] = useState(false)
  const initialized = useRef(false)
  const [busy, setBusy] = useState(false)
  const [stopping, setStopping] = useState(false)
  const [errorMsg, setErrorMsg] = useState<string | null>(null)
  const [consentOpen, setConsentOpen] = useState(false)
  const [qrDataUrl, setQrDataUrl] = useState<string | null>(null)
  const [expiresAt, setExpiresAt] = useState<number | null>(null)
  const [countdownSec, setCountdownSec] = useState<number>(0)
  const actionGeneration = useRef(0)
  const refreshSequence = useRef(0)
  const pendingAutoPairing = useRef(false)
  const pairingOrigin = useRef<string | null>(null)

  const updateStatus = useCallback((next: DesktopPublicAccessStatus) => {
    const prev = latestStatus.current
    if (prev?.state === 'online' && (next.state !== 'online' || prev.publicUrl !== next.publicUrl)) {
      pairingRevision.current += 1
    }
    latestStatus.current = next
    setStatus(next)
  }, [])

  useEffect(() => {
    if (!bridge || !baseUrl) return
    let active = true
    const poll = async () => {
      const gen = actionGeneration.current
      const seq = ++refreshSequence.current
      try {
        const [next, details] = await Promise.all([bridge.getStatus(), publicAccessApi.get(baseUrl)])
        if (!active || gen !== actionGeneration.current || seq !== refreshSequence.current) return
        if (!initialized.current && next) {
          initialized.current = true
          setMode(next.mode)
          setLocalPort(String(next.localPort ?? DEFAULT_PUBLIC_ACCESS_PORT))
        }
        if (next) updateStatus(next)
        setServer(details)
      } catch {
        /* 下次轮询恢复 */
      }
    }
    void poll()
    const timer = setInterval(() => void poll(), 1000)
    return () => {
      active = false
      actionGeneration.current += 1
      pendingAutoPairing.current = false
      clearInterval(timer)
    }
  }, [bridge, baseUrl, updateStatus])

  // 二维码 5 分钟倒计时，过期自动清空防止扫描失效码
  useEffect(() => {
    if (!expiresAt) {
      setCountdownSec(0)
      return
    }
    const tick = () => {
      const left = Math.max(0, Math.ceil((expiresAt - Date.now()) / 1000))
      setCountdownSec(left)
      if (left <= 0) {
        setQrDataUrl(null)
        setExpiresAt(null)
      }
    }
    tick()
    const timer = setInterval(tick, 1000)
    return () => clearInterval(timer)
  }, [expiresAt])

  const runAction = useCallback(
    async (action: (generation: number) => Promise<unknown>) => {
      if (!bridge) return
      const gen = ++actionGeneration.current
      setBusy(true)
      setErrorMsg(null)
      try {
        await action(gen)
        if (gen !== actionGeneration.current) return
        const [next, details] = await Promise.all([bridge.getStatus(), publicAccessApi.get(baseUrl)])
        if (gen === actionGeneration.current) {
          if (next) updateStatus(next)
          setServer(details)
        }
      } catch (err) {
        if (gen === actionGeneration.current) {
          setErrorMsg((err as Error).message || '操作失败，请重试。')
          try {
            const next = await bridge.getStatus()
            if (gen === actionGeneration.current && next) updateStatus(next)
          } catch {
            /* ignore */
          }
        }
      } finally {
        if (gen === actionGeneration.current) {
          actionGeneration.current += 1
          setBusy(false)
        }
      }
    },
    [bridge, baseUrl, updateStatus],
  )

  const isCurrentPairing = useCallback(
    (publicUrl: string, generation: number, revision: number) =>
      generation === actionGeneration.current &&
      revision === pairingRevision.current &&
      latestStatus.current?.state === 'online' &&
      latestStatus.current.publicUrl === publicUrl,
    [],
  )

  const showPairing = useCallback(
    async (publicUrl: string, generation: number): Promise<string | undefined> => {
      if (!bridge) return undefined
      const revision = pairingRevision.current
      if (!isCurrentPairing(publicUrl, generation, revision)) return undefined
      pairingOrigin.current = null
      setQrDataUrl(null)
      setExpiresAt(null)
      const pair = await publicAccessApi.pairing(baseUrl)
      if (!isCurrentPairing(publicUrl, generation, revision)) return undefined
      const url = new URL('/remote', publicUrl)
      url.hash = new URLSearchParams({ pair: pair.secret }).toString()
      const image = await QRCode.toDataURL(url.toString(), { margin: 1, width: 196 })
      if (!isCurrentPairing(publicUrl, generation, revision)) return undefined
      const cur = await bridge.getStatus()
      if (!cur || !isCurrentPairing(publicUrl, generation, revision) || cur.state !== 'online' || cur.publicUrl !== publicUrl) {
        return undefined
      }
      pairingOrigin.current = publicUrl
      setQrDataUrl(image)
      setExpiresAt(pair.expiresAt)
      return url.toString()
    },
    [baseUrl, bridge, isCurrentPairing],
  )

  // 就绪后自动生成第一张配对二维码
  useEffect(() => {
    if (status?.state !== 'online' || status.publicUrl !== pairingOrigin.current) {
      if (status?.state !== 'online') {
        setQrDataUrl(null)
        setExpiresAt(null)
      }
    }
    if (busy || !pendingAutoPairing.current || status?.state !== 'online' || !status.publicUrl) return
    pendingAutoPairing.current = false
    void runAction(gen => showPairing(status.publicUrl!, gen))
  }, [busy, status, runAction, showPairing])

  if (!bridge) return null

  const port = Number(localPort)
  const validPort = Number.isInteger(port) && port >= 1024 && port <= 65535
  const tokenDraft = tunnelToken.trim() ? findCloudflareTunnelToken(tunnelToken) : null
  const validToken = tokenDraft ? tokenDraft.status === 'found' : status?.tokenSet === true
  const validConfig = validPort && (mode === 'quick' || validToken)
  const savedSettingsInvalid = status?.state === 'unconfigured' && status.error === 'configuration'
  const configChanged =
    mode !== status?.mode ||
    port !== (status?.localPort ?? DEFAULT_PUBLIC_ACCESS_PORT) ||
    !!tunnelToken.trim() ||
    savedSettingsInvalid

  const online = status?.state === 'online'
  const stopUnconfirmed = status?.error === 'stop'
  const running = online || status?.state === 'connecting' || status?.state === 'reconnecting' || stopUnconfirmed
  const configured = status?.mode === 'quick' || status?.tokenSet === true

  const savedServiceUrl = `http://127.0.0.1:${status?.localPort ?? DEFAULT_PUBLIC_ACCESS_PORT}`
  const draftServiceUrl = `http://127.0.0.1:${localPort}`

  const stateLabels: Record<DesktopPublicAccessStatus['state'], string> = {
    unconfigured: '未配置',
    disabled: '已关闭',
    connecting: '连接中…',
    online: '连接已就绪',
    reconnecting: '重连中…',
    failed: '连接失败',
  }
  const phaseLabels: Record<string, string> = {
    preparing: '准备连接中…',
    connecting: '连接 Cloudflare 边缘中…',
    routing: '等待 Cloudflare 路由…',
    checking: '检查手机访问入口…',
  }
  const errorLabels: Record<Exclude<DesktopPublicAccessError, null>, string> = {
    network: '无法连接 Cloudflare，请检查电脑网络和代理设置。',
    proxy: '代理连接失败。请检查「设置 → 会话」中的网络代理，然后重试。',
    token: 'Cloudflare 拒绝了这个 Tunnel Token。请确认复制的是当前隧道的最新安装命令，重新粘贴后再试。',
    route: `这条隧道还没有指向 ${savedServiceUrl} 的路由。请在 Cloudflare 添加 Published application，将 Service URL 设为 ${savedServiceUrl}。`,
    configuration: '请检查本机端口；固定域名模式还需核对 Tunnel Token 和 Cloudflare Service URL。',
    runtime: '内置 Cloudflare 连接组件不可用，请重新构建或运行 bun run prepare:cloudflared。',
    stop: '无法确认旧隧道已关闭，手机可能仍能访问。请重试关闭；确认关闭前不能修改配置或重新开启。',
  }

  const statusLabel = !status
    ? '读取状态中…'
    : status.phase && (status.state === 'connecting' || status.state === 'reconnecting')
      ? phaseLabels[status.phase] ?? stateLabels[status.state]
      : stateLabels[status.state]

  const statusTone = online
    ? 'ok'
    : status?.state === 'failed'
      ? 'err'
      : status?.state === 'connecting' || status?.state === 'reconnecting'
        ? 'info'
        : 'idle'

  const doStart = () =>
    void runAction(async gen => {
      if (!validConfig) return
      setConsentOpen(false)
      if (configChanged) {
        const saved = await bridge.configure({
          mode,
          customUrl: mode === 'quick' ? '' : status?.customUrl ?? '',
          localPort: port,
          ...(mode === 'named' && tokenDraft?.status === 'found' ? { tunnelToken: tokenDraft.token } : {}),
        })
        if (gen !== actionGeneration.current) return
        setTunnelToken('')
        updateStatus(saved)
      }
      setQrDataUrl(null)
      setExpiresAt(null)
      pendingAutoPairing.current = true
      if (latestStatus.current) {
        updateStatus({ ...latestStatus.current, state: 'connecting', phase: 'preparing', error: null })
      }
      const next = await bridge.start(PUBLIC_ACCESS_CONSENT_VERSION)
      if (gen !== actionGeneration.current) return
      updateStatus(next)
    })

  const doStop = async () => {
    if (stopping) return
    const gen = ++actionGeneration.current
    pendingAutoPairing.current = false
    pairingOrigin.current = null
    setQrDataUrl(null)
    setExpiresAt(null)
    setStopping(true)
    setBusy(true)
    setErrorMsg(null)
    try {
      const next = await bridge.stop()
      if (gen !== actionGeneration.current) return
      updateStatus(next)
      const details = await publicAccessApi.get(baseUrl)
      if (gen === actionGeneration.current) setServer(details)
    } catch (err) {
      if (gen === actionGeneration.current) setErrorMsg((err as Error).message || '关闭连接失败')
    } finally {
      if (gen === actionGeneration.current) {
        actionGeneration.current += 1
        setStopping(false)
        setBusy(false)
      }
    }
  }

  return (
    <div className="mc-stack">
      {/* 模式选择卡片 */}
      <div className="mc-card">
        <div className="mc-row-between">
          <div>
            <div className="mc-card-title">外出连接方式</div>
            <div className="mc-card-sub">
              {mode === 'quick'
                ? '无需账号或域名。开启连接后用手机扫码，再在这台电脑上批准。'
                : '使用你自己创建的 Cloudflare 隧道，桌面重启后仍保持同一个固定域名。'}
            </div>
          </div>
          <div className="mc-seg">
            <button
              type="button"
              className={mode === 'quick' ? 'active' : ''}
              disabled={busy || running || !status}
              onClick={() => setMode('quick')}
            >
              快速连接
            </button>
            <button
              type="button"
              className={mode === 'named' ? 'active' : ''}
              disabled={busy || running || !status}
              onClick={() => setMode('named')}
            >
              固定域名
            </button>
          </div>
        </div>

        {mode === 'quick' && (
          <p className="mc-note">
            快速连接会分配临时的 <code>https://*.trycloudflare.com</code> 地址。每次重新建立隧道后地址会变化，需重新扫码；电脑服务重启时会尽量保留原地址。
          </p>
        )}

        {mode === 'named' && (
          <div className="mc-named-box">
            <div className="mc-guide">
              <div className="mc-guide-title">配置固定域名（4 步）</div>
              <ol>
                <li>登录 Cloudflare，并添加你拥有的域名。</li>
                <li>进入 <strong>Networking → Tunnels</strong> 创建隧道，复制页面上任意一条安装命令（<strong>不要在终端运行</strong>，Mutark 已内置连接程序）。</li>
                <li>把整条命令粘贴到下方 <strong>Tunnel Token</strong>，点击「开启连接」。</li>
                <li>回到 Cloudflare 点击 <strong>Continue</strong>，添加 <strong>Published application</strong>：选择你的域名，<strong>Service URL</strong> 原样填写 <code>{draftServiceUrl}</code>（保持 <code>http://</code>）。保存后这里会自动完成校验。</li>
              </ol>
              <div className="mc-btn-row">
                <button type="button" className="settings-btn" onClick={() => openExternalUrl(CLOUDFLARE_DASHBOARD)}>
                  打开 Cloudflare
                </button>
                <button type="button" className="settings-btn" onClick={() => openExternalUrl(CLOUDFLARE_GUIDE)}>
                  官方配置指南
                </button>
              </div>
            </div>

            <div className="mc-field-row">
              <div className="mc-field-label">
                <span>Tunnel Token</span>
                <small>
                  {status?.tokenSet
                    ? status.tunnelId
                      ? `已保存隧道 ${status.tunnelId} 的 Token（留空沿用，粘贴新命令可替换）`
                      : '已保存 Token（留空沿用）'
                    : '直接粘贴安装命令或 eyJ 开头的 Token，不会执行命令'}
                </small>
              </div>
              <div className="mc-field-ctrl">
                <input
                  type="password"
                  autoComplete="new-password"
                  spellCheck={false}
                  placeholder="粘贴 cloudflared 安装命令或 Token…"
                  value={tunnelToken}
                  disabled={busy || running || !status}
                  onChange={e => setTunnelToken(e.target.value)}
                />
                {tokenDraft?.status === 'found' && (
                  <div className="mc-field-ok">✓ 已识别隧道 {tokenDraft.tunnelId}</div>
                )}
                {tokenDraft?.status === 'missing' && (
                  <div className="mc-field-err">未识别到有效的 Tunnel Token，请复制完整命令或 eyJ 开头字段。</div>
                )}
                {tokenDraft?.status === 'ambiguous' && (
                  <div className="mc-field-err">粘贴内容包含多个不同隧道的 Token，请只复制一条隧道的命令。</div>
                )}
              </div>
            </div>

            <div className="mc-field-row">
              <div className="mc-field-label">
                <span>Cloudflare Service URL</span>
                <small>原样填入 Published application，不要改成 https 或附加路径</small>
              </div>
              <div className="mc-inline-copy">
                <code>{draftServiceUrl}</code>
                <button
                  type="button"
                  className="settings-btn"
                  disabled={!validPort}
                  onClick={() =>
                    void copyText(draftServiceUrl).then(ok => {
                      if (ok) {
                        setServiceCopied(true)
                        onToast('已复制 Service URL')
                      }
                    })
                  }
                >
                  <IconCopy size={13} />
                  {serviceCopied ? '已复制' : '复制'}
                </button>
              </div>
            </div>
          </div>
        )}

        <details className="mc-details">
          <summary>修改本机受限网关端口（默认 {DEFAULT_PUBLIC_ACCESS_PORT}）</summary>
          <div className="mc-details-body">
            <label className="mc-port-field">
              <span>本机网关端口（1024–65535）</span>
              <input
                type="number"
                min={1024}
                max={65535}
                value={localPort}
                disabled={busy || running}
                onChange={e => {
                  setLocalPort(e.target.value)
                  setServiceCopied(false)
                }}
              />
              {!validPort && <span className="mc-field-err">请输入 1024–65535 之间的整数端口</span>}
            </label>
          </div>
        </details>
      </div>

      {/* 状态与配对卡片 */}
      <div className="mc-card">
        <div className="mc-status-bar">
          <div className="mc-status-left">
            <span className={`mc-dot ${statusTone}`} />
            <div>
              <div className="mc-status-title">{statusLabel}</div>
              <div className="mc-card-sub">
                {online
                  ? '公网入口已验证可达。建议关闭手机 Wi-Fi 用蜂窝网络扫码测试。'
                  : status?.phase === 'routing'
                    ? `隧道已连上 Cloudflare，请添加指向 ${savedServiceUrl} 的 Published application 路由。`
                    : '开启后会通过独立受限网关验证可达性，并自动生成一次性配对二维码。'}
              </div>
            </div>
          </div>
          <div className="mc-btn-row">
            <button
              type="button"
              className="settings-btn primary"
              disabled={busy || !status || !validConfig || running}
              onClick={() => {
                if (status?.consentVersion === PUBLIC_ACCESS_CONSENT_VERSION && !configChanged) doStart()
                else setConsentOpen(true)
              }}
            >
              开启连接
            </button>
            <button
              type="button"
              className="settings-btn"
              disabled={stopping || !status || status.state === 'unconfigured' || status.state === 'disabled'}
              onClick={() => void doStop()}
            >
              关闭连接入口
            </button>
          </div>
        </div>

        {(errorMsg || status?.error) && (
          <div className="mc-alert err" role="alert">
            <span>{status?.error ? errorLabels[status.error] : errorMsg}</span>
            {(status?.error === 'proxy' || status?.error === 'network') && onOpenNetworkSettings && (
              <button type="button" className="mc-link-btn" onClick={onOpenNetworkSettings}>
                前往网络代理设置 →
              </button>
            )}
          </div>
        )}

        {/* 在线态：公网地址 + 5 分钟一次性配对二维码 */}
        {online && status.publicUrl && (
          <div className="mc-qr-panel">
            <div className="mc-qr-box">
              {qrDataUrl ? (
                <img src={qrDataUrl} width={196} height={196} alt="扫码配对手机" />
              ) : (
                <div className="mc-qr-empty">
                  <IconQrCode size={36} />
                  <span>点击右侧按钮生成新配对码</span>
                </div>
              )}
            </div>
            <div className="mc-qr-info">
              <div className="mc-url-chip">{status.publicUrl}/remote</div>
              <p className="mc-note">
                {qrDataUrl
                  ? `二维码 5 分钟内有效（剩余 ${Math.floor(countdownSec / 60)}:${String(countdownSec % 60).padStart(2, '0')}），仅可使用一次。手机扫码后请在本页点击「允许配对」。`
                  : '上一次二维码已过期或已使用，点击「生成配对二维码」重新签发。'}
              </p>
              <div className="mc-btn-row">
                <button
                  type="button"
                  className="settings-btn primary"
                  disabled={busy}
                  onClick={() => void runAction(gen => showPairing(status.publicUrl!, gen))}
                >
                  <IconRefresh size={13} />
                  {qrDataUrl ? '刷新配对二维码' : '生成配对二维码'}
                </button>
                <button
                  type="button"
                  className="settings-btn"
                  disabled={busy}
                  onClick={() =>
                    void runAction(async gen => {
                      const pub = status.publicUrl!
                      const rev = pairingRevision.current
                      const link = await showPairing(pub, gen)
                      if (link && isCurrentPairing(pub, gen, rev)) {
                        const ok = await copyText(link)
                        if (ok) onToast('已复制一次性配对链接')
                      }
                    })
                  }
                >
                  <IconCopy size={13} />
                  复制配对链接
                </button>
              </div>
            </div>
          </div>
        )}

        {/* 待批准配对请求（实时轮询展示） */}
        {server && server.pending.length > 0 && (
          <div className="mc-sublist">
            <div className="mc-sublist-title warn">待确认的手机配对请求（{server.pending.length}）</div>
            {server.pending.map(req => (
              <div key={req.id} className="mc-device-row pending">
                <div className="mc-device-info">
                  <strong>{req.name}</strong>
                  <div className="mc-device-meta">
                    <span className="mc-device-tag">系统：{req.os || '未知系统'}</span>
                    <span className="mc-device-tag mono">IP：{req.ip || '未知 IP'}</span>
                  </div>
                  <span>正在手机浏览器等待本机批准</span>
                </div>
                <div className="mc-btn-row">
                  <button
                    type="button"
                    className="settings-btn primary"
                    disabled={busy}
                    onClick={() =>
                      void runAction(async () => {
                        await publicAccessApi.approve(baseUrl, req.id)
                        onToast(`已批准「${req.name}」`)
                      })
                    }
                  >
                    允许配对
                  </button>
                  <button
                    type="button"
                    className="settings-btn"
                    disabled={busy}
                    onClick={() =>
                      void runAction(async () => {
                        await publicAccessApi.reject(baseUrl, req.id)
                        onToast(`已拒绝「${req.name}」`)
                      })
                    }
                  >
                    拒绝
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}

        {/* 已配对与当前连接设备（始终可见，实时显示在线状态） */}
        <ConnectedDevicesSection
          devices={server?.devices ?? []}
          busy={busy}
          emptyText="暂无已配对的外出设备。手机扫码提交配对并在本页批准后，已连接设备及实时在线状态会显示在这里。"
          onRevoke={dev =>
            void runAction(async () => {
              await publicAccessApi.revoke(baseUrl, dev.id)
              onToast(`已撤销「${dev.name}」的访问权限`)
            })
          }
        />

        {/* 选项开关 */}
        <div className="mc-switches">
          <label className="mc-switch-row">
            <div>
              <div className="mc-switch-title">随桌面启动恢复连接</div>
              <div className="mc-card-sub">
                桌面启动时自动恢复已授权的 Cloudflare 连接；快速连接重启会换地址，固定域名沿用原地址。
              </div>
            </div>
            <input
              type="checkbox"
              checked={status?.autoStart ?? false}
              disabled={
                busy ||
                stopUnconfirmed ||
                !configured ||
                configChanged ||
                status?.consentVersion !== PUBLIC_ACCESS_CONSENT_VERSION
              }
              onChange={e => void runAction(() => bridge.setAutoStart(e.target.checked))}
            />
          </label>

          <label className="mc-switch-row">
            <div>
              <div className="mc-switch-title">外出时保持电脑唤醒</div>
              <div className="mc-card-sub">
                外出连接开启或重连期间阻止电脑闲置自动休眠（屏幕仍按系统设置关闭，合盖仍会休眠）。
              </div>
            </div>
            <input
              type="checkbox"
              checked={status?.keepAwake ?? true}
              disabled={busy || savedSettingsInvalid}
              onChange={e => void runAction(() => bridge.setKeepAwake(e.target.checked))}
            />
          </label>
        </div>

        <div className="mc-footer-hints">
          <div className="mc-footer-proxy">
            <span>外出连接自动遵循「设置 → 会话」中保存的网络代理（直连 / Windows 系统代理 / 手动代理）。</span>
            {onOpenNetworkSettings && (
              <button type="button" className="mc-link-btn" onClick={onOpenNetworkSettings}>
                网络代理设置
              </button>
            )}
          </div>
          <details className="mc-details">
            <summary>安全与隐私说明</summary>
            <p className="mc-privacy-pre">{PRIVACY_TEXT}</p>
          </details>
        </div>
      </div>

      {/* 首次开启风险确认弹窗 */}
      {consentOpen && (
        <div className="mc-modal-backdrop" onClick={() => !busy && setConsentOpen(false)}>
          <div className="mc-modal" onClick={e => e.stopPropagation()}>
            <h4>安全与隐私说明</h4>
            <p className="mc-privacy-pre">{PRIVACY_TEXT}</p>
            <div className="mc-modal-actions">
              <button type="button" className="settings-btn" disabled={busy} onClick={() => setConsentOpen(false)}>
                取消
              </button>
              <button type="button" className="settings-btn primary" disabled={busy} onClick={doStart}>
                同意并开启连接入口
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}

// ===========================================================================
// 共享：当前已连接与已配对设备列表（外出连接 & 同一 Wi-Fi 共用）
// ===========================================================================

function ConnectedDevicesSection({
  devices,
  busy,
  emptyText,
  onRevoke,
  manualSession,
  onRegenerateManual,
}: {
  devices: PublicAccessDevice[]
  busy: boolean
  emptyText: string
  onRevoke: (dev: PublicAccessDevice) => void
  manualSession?: {
    online: boolean
    activeConnections: number
    lastSeenAt: number | null
    ip?: string | null
    os?: string | null
  } | null
  onRegenerateManual?: () => void
}) {
  const onlineCount = devices.filter(d => d.online).length + (manualSession?.online ? 1 : 0)
  const totalCount = devices.length + (manualSession?.online ? 1 : 0)

  return (
    <div className="mc-sublist">
      <div className="mc-sublist-head">
        <div className="mc-sublist-title">
          已配对与当前连接设备（{totalCount}）
        </div>
        <span className={`mc-online-badge ${onlineCount > 0 ? 'online' : ''}`}>
          {onlineCount > 0 ? `${onlineCount} 台在线` : '暂无在线'}
        </span>
      </div>

      {totalCount === 0 ? (
        <div className="mc-empty-devices">{emptyText}</div>
      ) : (
        <>
          {devices.map(dev => {
            const isOnline = Boolean(dev.online)
            const activeConns = dev.activeConnections ?? 0
            const activityLabel = isOnline
              ? activeConns > 0
                ? `当前在线（${activeConns} 条实时通道）`
                : '当前在线（页面活跃）'
              : dev.lastSeenAt
                ? `离线 · 最近活跃 ${formatDateTime(dev.lastSeenAt)}`
                : '离线 · 尚未建立连接'
            return (
              <div key={dev.id} className={`mc-device-row ${isOnline ? 'online' : ''}`}>
                <div className="mc-device-info">
                  <div className="mc-device-head">
                    <strong>{dev.name}</strong>
                    <span className={`mc-online-badge ${isOnline ? 'online' : ''}`}>
                      {isOnline ? '在线' : '离线'}
                    </span>
                  </div>
                  <div className="mc-device-meta">
                    <span className="mc-device-tag">系统：{dev.os || '未知系统'}</span>
                    <span className="mc-device-tag mono">IP：{dev.ip || '未知 IP'}</span>
                  </div>
                  <span>
                    {activityLabel} · 配对于 {formatDateTime(dev.createdAt)} · 有效期至 {formatDateTime(dev.expiresAt)}
                  </span>
                </div>
                <button
                  type="button"
                  className="settings-btn danger"
                  disabled={busy}
                  onClick={() => onRevoke(dev)}
                >
                  撤销
                </button>
              </div>
            )
          })}

          {manualSession?.online && (
            <div className="mc-device-row online">
              <div className="mc-device-info">
                <div className="mc-device-head">
                  <strong>手动令牌连接（高级）</strong>
                  <span className="mc-online-badge online">在线</span>
                </div>
                <div className="mc-device-meta">
                  <span className="mc-device-tag">系统：{manualSession.os || '未知系统'}</span>
                  <span className="mc-device-tag mono">IP：{manualSession.ip || '未知 IP'}</span>
                </div>
                <span>
                  通过备用主令牌接入
                  {manualSession.activeConnections > 0 ? `（${manualSession.activeConnections} 条实时通道）` : ''}
                </span>
              </div>
              {onRegenerateManual && (
                <button
                  type="button"
                  className="settings-btn danger"
                  disabled={busy}
                  onClick={onRegenerateManual}
                >
                  重置令牌断开
                </button>
              )}
            </div>
          )}
        </>
      )}
    </div>
  )
}

// ===========================================================================
// 2. 同一 Wi-Fi（局域网直连 H5 —— 5 分钟一次性扫码配对审批 + 实时已连接设备）
// ===========================================================================

function LanAccessPanel({ baseUrl, onToast }: { baseUrl: string; onToast: (msg: string) => void }) {
  const [settings, setSettings] = useState<H5AccessSettings | null>(null)
  const [diagnostics, setDiagnostics] = useState<H5AccessDiagnostics | null>(null)
  const [pending, setPending] = useState<Array<{ id: string; name: string; createdAt: number; ip?: string | null; os?: string | null }>>([])
  const [devices, setDevices] = useState<PublicAccessDevice[]>([])
  const [manualSession, setManualSession] = useState<H5AccessSnapshot['manualSession'] | null>(null)
  const [hostDraft, setHostDraft] = useState('')
  const [fixedPortDraft, setFixedPortDraft] = useState('')
  const [graceDraft, setGraceDraft] = useState('')
  const [tokenVisible, setTokenVisible] = useState(false)
  const [enableConfirmOpen, setEnableConfirmOpen] = useState(false)
  const [qrDataUrl, setQrDataUrl] = useState<string | null>(null)
  const [pairExpiresAt, setPairExpiresAt] = useState<number | null>(null)
  const [countdownSec, setCountdownSec] = useState(0)
  const [busy, setBusy] = useState(false)
  const [errorMsg, setErrorMsg] = useState<string | null>(null)
  const draftsInitRef = useRef(false)
  const autoIssuedUrlRef = useRef<string | null>(null)

  const applySnapshot = useCallback((snap: H5AccessSnapshot, syncDrafts = false) => {
    setSettings(snap.settings)
    setDiagnostics(snap.diagnostics)
    setPending(snap.pending ?? [])
    setDevices(snap.devices ?? [])
    setManualSession(snap.manualSession ?? null)
    if (syncDrafts || !draftsInitRef.current) {
      draftsInitRef.current = true
      setHostDraft(extractLanHostDraft(snap.settings.publicBaseUrl))
      setFixedPortDraft(snap.settings.fixedPort != null ? String(snap.settings.fixedPort) : '')
      setGraceDraft(snap.settings.disconnectGraceSeconds != null ? String(snap.settings.disconnectGraceSeconds) : '')
    }
  }, [])

  // 每秒实时轮询局域网待审批请求与已连接设备在线状态（与外出连接一致）
  useEffect(() => {
    if (!baseUrl) return
    let active = true
    const poll = async (initial = false) => {
      try {
        const snap = await h5AccessApi.get(baseUrl)
        if (active) applySnapshot(snap, initial)
      } catch (err) {
        if (active && initial) setErrorMsg((err as Error).message)
      }
    }
    void poll(true)
    const timer = setInterval(() => void poll(false), 1000)
    return () => {
      active = false
      clearInterval(timer)
    }
  }, [baseUrl, applySnapshot])

  const lanUrl = settings?.publicBaseUrl ?? diagnostics?.effectivePublicBaseUrl ?? null
  const token = settings?.token ?? null

  const issueLanPairingQr = useCallback(
    async (targetUrl: string): Promise<string | null> => {
      const pair = await h5AccessApi.pairing(baseUrl)
      const pairUrl = buildLanPairUrl(targetUrl, pair.secret)
      if (!pairUrl) return null
      const img = await QRCode.toDataURL(pairUrl, { margin: 1, width: 196 })
      setQrDataUrl(img)
      setPairExpiresAt(pair.expiresAt)
      return pairUrl
    },
    [baseUrl],
  )

  // 开启局域网且拿到有效局域网地址时，自动签发首张 5 分钟一次性配对二维码
  useEffect(() => {
    if (!settings?.enabled || !lanUrl) {
      autoIssuedUrlRef.current = null
      setQrDataUrl(null)
      setPairExpiresAt(null)
      return
    }
    if (autoIssuedUrlRef.current === lanUrl) return
    autoIssuedUrlRef.current = lanUrl
    void issueLanPairingQr(lanUrl).catch(() => {
      /* 可通过按钮手动生成 */
    })
  }, [settings?.enabled, lanUrl, issueLanPairingQr])

  // 5 分钟配对二维码倒计时，到期自动清空防止扫描失效码
  useEffect(() => {
    if (!pairExpiresAt) {
      setCountdownSec(0)
      return
    }
    const tick = () => {
      const left = Math.max(0, Math.ceil((pairExpiresAt - Date.now()) / 1000))
      setCountdownSec(left)
      if (left <= 0) {
        setQrDataUrl(null)
        setPairExpiresAt(null)
      }
    }
    tick()
    const timer = setInterval(tick, 1000)
    return () => clearInterval(timer)
  }, [pairExpiresAt])

  const run = async (fn: () => Promise<void>) => {
    setBusy(true)
    setErrorMsg(null)
    try {
      await fn()
    } catch (err) {
      setErrorMsg((err as Error).message || '操作失败')
    } finally {
      setBusy(false)
    }
  }

  const parsedPort: number | null | 'invalid' = (() => {
    const t = fixedPortDraft.trim()
    if (!t) return null
    if (!/^\d{1,5}$/.test(t)) return 'invalid'
    const n = Number(t)
    return isBrowserSafePort(n) ? n : 'invalid'
  })()

  const parsedGrace: number | null | 'invalid' = (() => {
    const t = graceDraft.trim()
    if (!t) return null
    if (!/^\d{1,5}$/.test(t)) return 'invalid'
    const n = Number(t)
    return n >= 5 && n <= 86400 ? n : 'invalid'
  })()

  const nextPublicBaseUrl = buildPublicUrlFromDraft(
    hostDraft,
    diagnostics?.activePort ?? null,
    settings?.publicBaseUrl ?? null,
  )
  const dirty =
    !!settings &&
    (nextPublicBaseUrl !== (settings.publicBaseUrl ?? null) ||
      (parsedPort !== 'invalid' && parsedPort !== settings.fixedPort) ||
      (parsedGrace !== 'invalid' && parsedGrace !== settings.disconnectGraceSeconds))

  const handleEnable = () =>
    void run(async () => {
      const snap = await h5AccessApi.enable(baseUrl)
      autoIssuedUrlRef.current = null
      applySnapshot(snap, true)
      setEnableConfirmOpen(false)
      setTokenVisible(false)
      onToast('局域网连接已开启，请扫码并在本页批准设备')
    })

  const handleDisable = () =>
    void run(async () => {
      const snap = await h5AccessApi.disable(baseUrl)
      autoIssuedUrlRef.current = null
      setQrDataUrl(null)
      setPairExpiresAt(null)
      applySnapshot(snap, true)
      setTokenVisible(false)
      onToast('局域网连接已关闭')
    })

  const handleRegenerate = () =>
    void run(async () => {
      const snap = await h5AccessApi.regenerate(baseUrl)
      applySnapshot(snap, true)
      setTokenVisible(false)
      onToast('已重置备用访问令牌')
    })

  const handleSave = () => {
    if (parsedPort === 'invalid' || parsedGrace === 'invalid') return
    void run(async () => {
      const snap = await h5AccessApi.update(baseUrl, {
        publicBaseUrl: nextPublicBaseUrl,
        fixedPort: parsedPort,
        disconnectGraceSeconds: parsedGrace,
      })
      autoIssuedUrlRef.current = null
      applySnapshot(snap, true)
      onToast('局域网设置已保存')
    })
  }

  const handleSwitchSuggested = () => {
    const host = diagnostics?.suggestedHost
    if (!host) return
    const port = diagnostics?.activePort
    const nextUrl = port ? `http://${host}:${port}` : `http://${host}`
    void run(async () => {
      const snap = await h5AccessApi.update(baseUrl, { publicBaseUrl: nextUrl })
      autoIssuedUrlRef.current = null
      applySnapshot(snap, true)
      onToast(`已切换到 ${host}`)
    })
  }

  return (
    <div className="mc-stack">
      <div className="mc-card">
        <div className="mc-status-bar">
          <div className="mc-status-left">
            <span className={`mc-dot ${settings?.enabled ? 'ok' : 'idle'}`} />
            <div>
              <div className="mc-status-title">
                开启局域网连接
                <span className={`mc-pill ${settings?.enabled ? 'ok' : ''}`}>
                  {settings?.enabled ? '已开启' : '已关闭'}
                </span>
              </div>
              <div className="mc-card-sub">
                手机和电脑在同一可信 Wi-Fi 下扫码申请配对，须在本页批准后才可访问；关闭开关立即释放局域网端口。
              </div>
            </div>
          </div>
          <label className="mc-toggle">
            <input
              type="checkbox"
              checked={settings?.enabled ?? false}
              disabled={busy || !settings}
              onChange={e => {
                if (e.target.checked) setEnableConfirmOpen(true)
                else handleDisable()
              }}
            />
            <span className="mc-toggle-track" />
          </label>
        </div>

        {/* Wi-Fi 切换导致保存的 IP 失效警告 */}
        {diagnostics?.storedHostStaleness === 'unreachable' && diagnostics.storedPublicBaseUrl && (
          <div className="mc-alert warn">
            <div>
              <strong>当前保存的局域网 IP 已不可达</strong>
              <p>
                原地址 <code>{diagnostics.storedPublicBaseUrl}</code> 不属于本机当前网卡（可能切换了 Wi-Fi）。
              </p>
            </div>
            {diagnostics.suggestedHost && (
              <button type="button" className="settings-btn primary" disabled={busy} onClick={handleSwitchSuggested}>
                一键切换到 {diagnostics.suggestedHost}
              </button>
            )}
          </div>
        )}

        {errorMsg && (
          <div className="mc-alert err" role="alert">
            {errorMsg}
          </div>
        )}

        {/* 局域网 5 分钟一次性配对二维码 */}
        {settings?.enabled && (
          <div className="mc-qr-panel">
            <div className="mc-qr-box">
              {qrDataUrl ? (
                <img src={qrDataUrl} width={196} height={196} alt="局域网扫码配对二维码" />
              ) : (
                <div className="mc-qr-empty">
                  <IconQrCode size={36} />
                  <span>{lanUrl ? '点击右侧按钮生成新配对码' : '未检测到可用的局域网 IPv4 网卡'}</span>
                </div>
              )}
            </div>
            <div className="mc-qr-info">
              {lanUrl && <div className="mc-url-chip">{lanUrl}</div>}
              <p className="mc-note">
                {qrDataUrl
                  ? `配对二维码 5 分钟内有效（剩余 ${Math.floor(countdownSec / 60)}:${String(countdownSec % 60).padStart(2, '0')}），仅可使用一次。手机扫码提交设备名后，请在本页点击「允许配对」。`
                  : '上一次配对二维码已过期或已被使用，点击「生成配对二维码」重新签发。'}
              </p>
              <div className="mc-btn-row">
                <button
                  type="button"
                  className="settings-btn primary"
                  disabled={busy || !lanUrl}
                  onClick={() =>
                    lanUrl &&
                    void run(async () => {
                      await issueLanPairingQr(lanUrl)
                      onToast('已生成新的局域网配对二维码')
                    })
                  }
                >
                  <IconRefresh size={13} />
                  {qrDataUrl ? '刷新配对二维码' : '生成配对二维码'}
                </button>
                <button
                  type="button"
                  className="settings-btn"
                  disabled={busy || !lanUrl}
                  onClick={() =>
                    lanUrl &&
                    void run(async () => {
                      const link = await issueLanPairingQr(lanUrl)
                      if (link) {
                        const ok = await copyText(link)
                        if (ok) onToast('已复制一次性局域网配对链接')
                      }
                    })
                  }
                >
                  <IconCopy size={13} />
                  复制配对链接
                </button>
              </div>
            </div>
          </div>
        )}

        {/* 局域网待批准配对请求 */}
        {pending.length > 0 && (
          <div className="mc-sublist">
            <div className="mc-sublist-title warn">待确认的局域网配对请求（{pending.length}）</div>
            {pending.map(req => (
              <div key={req.id} className="mc-device-row pending">
                <div className="mc-device-info">
                  <strong>{req.name}</strong>
                  <div className="mc-device-meta">
                    <span className="mc-device-tag">系统：{req.os || '未知系统'}</span>
                    <span className="mc-device-tag mono">IP：{req.ip || '未知 IP'}</span>
                  </div>
                  <span>正在同一 Wi-Fi 浏览器等待本机批准</span>
                </div>
                <div className="mc-btn-row">
                  <button
                    type="button"
                    className="settings-btn primary"
                    disabled={busy}
                    onClick={() =>
                      void run(async () => {
                        const snap = await h5AccessApi.approve(baseUrl, req.id)
                        applySnapshot(snap)
                        onToast(`已批准「${req.name}」`)
                      })
                    }
                  >
                    允许配对
                  </button>
                  <button
                    type="button"
                    className="settings-btn"
                    disabled={busy}
                    onClick={() =>
                      void run(async () => {
                        const snap = await h5AccessApi.reject(baseUrl, req.id)
                        applySnapshot(snap)
                        onToast(`已拒绝「${req.name}」`)
                      })
                    }
                  >
                    拒绝
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}

        {/* 局域网已配对与当前连接设备（始终可见，实时显示在线状态） */}
        <ConnectedDevicesSection
          devices={devices}
          busy={busy}
          manualSession={manualSession}
          onRegenerateManual={handleRegenerate}
          emptyText="暂无已配对的局域网设备。手机扫码提交配对并在本页批准后，已连接设备及实时在线状态会显示在这里。"
          onRevoke={dev =>
            void run(async () => {
              const snap = await h5AccessApi.revoke(baseUrl, dev.id)
              applySnapshot(snap)
              onToast(`已撤销「${dev.name}」的局域网访问权限`)
            })
          }
        />

        {/* 高级连接设置 */}
        <details className="mc-details">
          <summary>高级连接设置（主机 / 固定端口 / 断连保活 / 备用令牌）</summary>
          <div className="mc-details-body">
            <div className="mc-field-row">
              <div className="mc-field-label">
                <span>访问主机 / IP</span>
                <small>
                  留空自动选择物理 Wi-Fi/以太网 IP
                  {diagnostics?.localInterfaceHosts.length
                    ? `（本机：${diagnostics.localInterfaceHosts.join(', ')}）`
                    : ''}
                </small>
              </div>
              <input
                className="mc-mono-input"
                placeholder={diagnostics?.suggestedHost ?? '例如 192.168.1.20 或 https://反代域名'}
                value={hostDraft}
                onChange={e => setHostDraft(e.target.value)}
              />
            </div>

            <div className="mc-field-row">
              <div className="mc-field-label">
                <span>固定端口（热生效）</span>
                <small>
                  留空由系统分配；当前监听端口：{diagnostics?.activePort ?? '未开启'}
                </small>
              </div>
              <div className="mc-field-ctrl">
                <input
                  className="mc-mono-input sm"
                  inputMode="numeric"
                  placeholder="自动"
                  value={fixedPortDraft}
                  onChange={e => setFixedPortDraft(e.target.value)}
                />
                {parsedPort === 'invalid' && (
                  <div className="mc-field-err">请输入 1024–65535 之间的浏览器安全端口</div>
                )}
              </div>
            </div>

            <div className="mc-field-row">
              <div className="mc-field-label">
                <span>断连保活（秒）</span>
                <small>锁屏/切后台时运行中任务不会中断；空闲后保留时长（5–86400，默认 30）</small>
              </div>
              <div className="mc-field-ctrl">
                <input
                  className="mc-mono-input sm"
                  inputMode="numeric"
                  placeholder="30"
                  value={graceDraft}
                  onChange={e => setGraceDraft(e.target.value)}
                />
                {parsedGrace === 'invalid' && <div className="mc-field-err">请输入 5–86400 之间的整数</div>}
              </div>
            </div>

            {settings?.enabled && (
              <div className="mc-field-row">
                <div className="mc-field-label">
                  <span>备用访问令牌（手动连接）</span>
                  <small className="mc-mono-preview">
                    {tokenVisible && token ? token : settings.tokenPreview || '未生成'}
                  </small>
                </div>
                <div className="mc-btn-row">
                  <button
                    type="button"
                    className="settings-btn"
                    disabled={!token}
                    onClick={() => setTokenVisible(v => !v)}
                  >
                    {tokenVisible ? <IconEyeOff size={13} /> : <IconEye size={13} />}
                    {tokenVisible ? '隐藏' : '显示'}
                  </button>
                  <button
                    type="button"
                    className="settings-btn"
                    disabled={!token}
                    onClick={() =>
                      token &&
                      void copyText(token).then(ok => {
                        if (ok) onToast('已复制备用令牌')
                      })
                    }
                  >
                    <IconCopy size={13} />
                    复制
                  </button>
                  <button type="button" className="settings-btn" disabled={busy} onClick={handleRegenerate}>
                    <IconRefresh size={13} />
                    重置
                  </button>
                </div>
              </div>
            )}

            <div className="mc-save-bar">
              <button
                type="button"
                className="settings-btn primary"
                disabled={!dirty || parsedPort === 'invalid' || parsedGrace === 'invalid' || busy}
                onClick={handleSave}
              >
                保存高级设置
              </button>
            </div>
          </div>
        </details>

        <p className="mc-note mc-safety-foot">
          局域网直连采用 5 分钟一次性扫码 + 电脑端人工审批，语音输入需 HTTPS（外出连接下可用）。随时可撤销单个设备权限。
        </p>
      </div>

      {/* 首次开启局域网风险确认弹窗 */}
      {enableConfirmOpen && (
        <div className="mc-modal-backdrop" onClick={() => !busy && setEnableConfirmOpen(false)}>
          <div className="mc-modal" onClick={e => e.stopPropagation()}>
            <h4>确认开启局域网手机连接？</h4>
            <p className="mc-privacy-pre">{LAN_CONFIRM_TEXT}</p>
            <div className="mc-modal-actions">
              <button type="button" className="settings-btn" disabled={busy} onClick={() => setEnableConfirmOpen(false)}>
                取消
              </button>
              <button type="button" className="settings-btn primary" disabled={busy} onClick={handleEnable}>
                确认开启
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
