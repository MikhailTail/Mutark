/**
 * 设置 → IM 接入 → Meta Muse (Remote Streamable HTTP MCP) 专属配置面板
 *
 * 完整支持 Meta Muse 官方 Custom Connector 的两种接入方式：
 *   1. 对话创建 Remote Streamable HTTP Connector + Bearer Token 安全凭证框
 *   2. Settings → Connectors → Add Custom Connector（OAuth 2.1 + PKCE + 6 位配对码确认）
 */

import { useEffect, useState } from 'react'
import {
  imAdaptersApi,
  type AdapterHealthState,
  type AdapterRuntimeStatus,
  type ImAdapterConfig,
  type MuseTunnelMode,
} from '../../api/imAdapters'
import { copyText } from '../../utils/clipboard'
import { ProviderIcon } from '../../components/BrandIcon'
import { IconCopy, IconEye, IconEyeOff, IconGlobe, IconRefresh } from '../../components/icons'

const STATE_LABEL: Record<AdapterHealthState, string> = {
  online: '在线',
  starting: '启动中',
  reconnecting: '重连中',
  auth_expired: '认证已过期',
  error: '连接异常',
  stopped: '已停止',
}

const TUNNEL_PHASE_LABEL: Record<string, string> = {
  starting: '正在启动 Cloudflare 隧道...',
  registering: '正在注册边缘节点...',
  ready: '公网 HTTPS 通道就绪',
  local: '仅本机回环监听',
  error: '隧道连接失败',
}

function formatTime(ts: number | null | undefined): string {
  if (!ts) return '—'
  const d = new Date(ts)
  const p = (n: number) => String(n).padStart(2, '0')
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`
}

function buildMuseSetupPrompt(endpointUrl: string): string {
  return [
    'Create a custom connector for my local Mutark remote MCP server:',
    'Name: Mutark',
    `URL: ${endpointUrl}`,
    'Transport: remote streamable HTTP',
    'Authentication: Bearer Token (prompt me in the secure credentials dialog — do not ask me to paste the token in chat).',
  ].join('\n')
}

export interface MuseConfigCardProps {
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
  onMuseSynced: (cfg: ImAdapterConfig, platforms: AdapterRuntimeStatus[], toastMsg: string) => void
  showToast: (msg: string) => void
}

export function MuseConfigCard(props: MuseConfigCardProps) {
  const { baseUrl, config, status, saving, restarting } = props
  const museCfg = config.muse ?? {}
  const configured = Boolean(status?.configured)
  const enabled = museCfg.enabled !== false
  const meta = status?.meta ?? null

  const [tunnelMode, setTunnelMode] = useState<MuseTunnelMode>(museCfg.tunnelMode ?? 'quick')
  const [publicUrl, setPublicUrl] = useState(museCfg.publicUrl ?? '')
  const [tunnelToken, setTunnelToken] = useState(museCfg.tunnelToken ?? '')
  const [localPort, setLocalPort] = useState(String(museCfg.localPort ?? 17464))
  const [syncWaitSec, setSyncWaitSec] = useState(String(museCfg.syncWaitSec ?? 45))
  const [allowRemoteApproval, setAllowRemoteApproval] = useState(museCfg.allowRemoteApproval === true)
  const [showSecrets, setShowSecrets] = useState(false)
  const [busy, setBusy] = useState(false)
  const [localErr, setLocalErr] = useState<string | null>(null)
  const [confirmRotate, setConfirmRotate] = useState(false)

  useEffect(() => {
    setTunnelMode(museCfg.tunnelMode ?? 'quick')
    setPublicUrl(museCfg.publicUrl ?? '')
    setTunnelToken(museCfg.tunnelToken ?? '')
    setLocalPort(String(museCfg.localPort ?? 17464))
    setSyncWaitSec(String(museCfg.syncWaitSec ?? 45))
    setAllowRemoteApproval(museCfg.allowRemoteApproval === true)
  }, [
    museCfg.tunnelMode,
    museCfg.publicUrl,
    museCfg.tunnelToken,
    museCfg.localPort,
    museCfg.syncWaitSec,
    museCfg.allowRemoteApproval,
  ])

  const endpointUrl = meta?.endpointUrl || (publicUrl.trim() ? `${publicUrl.trim().replace(/\/+$/, '')}/mcp` : null)
  const isPublicHttps = Boolean(endpointUrl && endpointUrl.startsWith('https://'))
  const recentCalls = meta?.recentCalls ?? []

  const handleOneClickSetup = async () => {
    setBusy(true)
    setLocalErr(null)
    try {
      if (tunnelMode === 'named' && !tunnelToken.trim()) {
        throw new Error('Named Tunnel 模式需要先填写 Cloudflare Tunnel Token。')
      }
      if (tunnelMode === 'named' && !publicUrl.trim().startsWith('https://')) {
        throw new Error('Named Tunnel 模式需要填写绑定的 https:// 固定域名。')
      }
      const res = await imAdaptersApi.setupMuse(baseUrl, {
        tunnelMode,
        ...(publicUrl.trim() ? { publicUrl: publicUrl.trim() } : {}),
        ...(tunnelToken.trim() ? { tunnelToken: tunnelToken.trim() } : {}),
      })
      props.onMuseSynced(
        res.config,
        res.platforms,
        '已开启 Meta Muse MCP 通道，正在建立公网 HTTPS 隧道...',
      )
    } catch (err) {
      setLocalErr(err instanceof Error ? err.message : '开启 Muse 接入失败')
    } finally {
      setBusy(false)
    }
  }

  const handleCopyToken = async () => {
    setLocalErr(null)
    try {
      const res = await imAdaptersApi.revealMuseToken(baseUrl)
      await copyText(res.accessToken)
      props.showToast('已复制 Muse Access Token（请仅粘贴到 Muse 安全凭证弹窗）')
    } catch (err) {
      setLocalErr(err instanceof Error ? err.message : '读取 Access Token 失败')
    }
  }

  const handleRotateToken = async () => {
    if (!confirmRotate) {
      setConfirmRotate(true)
      return
    }
    setConfirmRotate(false)
    setBusy(true)
    setLocalErr(null)
    try {
      const res = await imAdaptersApi.rotateMuseToken(baseUrl)
      await copyText(res.accessToken)
      props.onMuseSynced(
        res.config,
        res.platforms,
        '已轮换 Access Token 并吊销旧授权，新密钥已复制到剪贴板',
      )
    } catch (err) {
      setLocalErr(err instanceof Error ? err.message : '轮换密钥失败')
    } finally {
      setBusy(false)
    }
  }

  const handleSaveAdvanced = async () => {
    setLocalErr(null)
    const parsedPort = Number(localPort)
    if (!Number.isInteger(parsedPort) || parsedPort < 1024 || parsedPort > 65535) {
      setLocalErr('本地回环端口必须是 1024–65535 之间的整数。')
      return
    }
    const parsedWait = Number(syncWaitSec)
    if (!Number.isFinite(parsedWait) || parsedWait < 5 || parsedWait > 120) {
      setLocalErr('单次同步等待时长必须在 5–120 秒之间。')
      return
    }
    if (tunnelMode === 'named' && !tunnelToken.trim()) {
      setLocalErr('Named Tunnel 模式需要填写 Cloudflare Tunnel Token。')
      return
    }
    await props.onSavePatch(
      {
        muse: {
          tunnelMode,
          localPort: parsedPort,
          syncWaitSec: Math.round(parsedWait),
          allowRemoteApproval,
          publicUrl: publicUrl.trim(),
          ...(tunnelToken.trim() ? { tunnelToken: tunnelToken.trim() } : {}),
        },
      },
      '已保存 Muse MCP 配置并重启通道',
    )
  }

  return (
    <div className="im-card">
      <div className="im-card-head">
        <div style={{ display: 'flex', alignItems: 'flex-start', gap: 10 }}>
          <span className="im-muse-brand-badge">
            <ProviderIcon providerId="meta-muse" size={18} />
          </span>
          <div>
            <h4 className="im-card-title">Meta Muse (Remote MCP)</h4>
            <p className="im-card-sub">
              官方 Remote Streamable HTTP MCP 服务端 · 随包 cloudflared 穿透 · Bearer + OAuth 2.1 PKCE 双鉴权
            </p>
          </div>
        </div>
        {configured && (
          <div className="im-health-actions">
            <button
              type="button"
              className="im-btn sm"
              disabled={saving || busy}
              onClick={() =>
                void props.onSavePatch(
                  { muse: { enabled: !enabled } },
                  enabled ? '已暂停 Meta Muse MCP 通道' : '已恢复 Meta Muse MCP 通道',
                )
              }
            >
              {enabled ? '暂停通道' : '恢复通道'}
            </button>
            <button
              type="button"
              className="im-btn sm"
              disabled={restarting || !enabled || busy}
              onClick={props.onRestart}
            >
              <IconRefresh size={13} />
              <span>重连</span>
            </button>
            <button
              type="button"
              className={`im-btn sm ${props.confirmUnbind ? 'danger' : ''}`}
              disabled={saving || busy}
              onClick={props.onUnbind}
              onBlur={props.onCancelUnbind}
            >
              {props.confirmUnbind ? '确认关闭解绑？' : '解绑'}
            </button>
          </div>
        )}
      </div>

      {localErr && <div className="im-error-banner">{localErr}</div>}

      {/* 实时状态栏 */}
      {configured && status && (
        <>
          <div className="im-health-bar">
            <div className="im-health-left">
              <span className="im-health-badge">
                <span className={`im-status-dot ${status.state}`} />
                <span>{STATE_LABEL[status.state]}</span>
              </span>
              {meta?.tunnelPhase && (
                <span className="im-health-meta">{TUNNEL_PHASE_LABEL[meta.tunnelPhase] ?? meta.tunnelPhase}</span>
              )}
              <span className="im-health-meta">活跃会话：{meta?.activeMcpSessions ?? 0}</span>
              <span className="im-health-meta">OAuth 授权：{meta?.oauthClientCount ?? 0}</span>
              <span className="im-health-meta">最近调用：{formatTime(status.lastInboundAt)}</span>
            </div>
            {status.pid && <span className="im-health-meta">Worker PID {status.pid}</span>}
          </div>
          {status.lastError && (status.state === 'error' || status.state === 'reconnecting') && (
            <div className="im-error-banner">{status.lastError}</div>
          )}
        </>
      )}

      {/* 未配置：一键启用引导 */}
      {!configured ? (
        <div className="im-muse-setup-box">
          <div className="im-desc">
            Meta Muse 运行在云端虚拟机中，官方支持通过 <strong>Remote Streamable HTTP MCP</strong> 接入外部工具。
            开启后，Mutark 会在本机独立端口起 MCP 服务端并通过随包 <code>cloudflared</code> 暴露公网 HTTPS 地址，
            让你在 Meta Muse 聊天中直接调用本机 Mutark 写代码、查项目、管理会话（受上方项目目录白名单严格隔离）。
          </div>

          <div className="im-muse-mode-row">
            {(
              [
                { id: 'quick', title: 'Quick Tunnel（推荐体验）', desc: '免账号免域名，一键生成临时 https://*.trycloudflare.com/mcp' },
                { id: 'named', title: 'Named Tunnel（推荐长期）', desc: '绑定 Cloudflare 固定域名，重启后 Muse 连接地址永不变' },
                { id: 'custom', title: '自建反代 / 仅本机', desc: '不启动 cloudflared，配合 Caddy/Nginx/Tailscale 或本地 MCP 使用' },
              ] as const
            ).map(m => (
              <button
                key={m.id}
                type="button"
                className={`im-muse-mode-card ${tunnelMode === m.id ? 'active' : ''}`}
                onClick={() => setTunnelMode(m.id)}
              >
                <strong>{m.title}</strong>
                <span>{m.desc}</span>
              </button>
            ))}
          </div>

          {tunnelMode !== 'quick' && (
            <div className="im-field-grid">
              <div className="im-field">
                <label>公网 HTTPS Origin{tunnelMode === 'custom' ? '（可选）' : ''}</label>
                <input
                  className="im-input mono"
                  value={publicUrl}
                  onChange={e => setPublicUrl(e.target.value)}
                  placeholder="https://muse-mcp.yourdomain.com"
                />
              </div>
              {tunnelMode === 'named' && (
                <div className="im-field">
                  <label>Cloudflare Tunnel Token</label>
                  <div className="im-secret-wrap">
                    <input
                      className="im-input mono"
                      type={showSecrets ? 'text' : 'password'}
                      value={tunnelToken}
                      onChange={e => setTunnelToken(e.target.value)}
                      placeholder="eyJhIjoi..."
                    />
                    <button
                      type="button"
                      className="im-btn sm"
                      onClick={() => setShowSecrets(v => !v)}
                    >
                      {showSecrets ? <IconEyeOff size={14} /> : <IconEye size={14} />}
                    </button>
                  </div>
                </div>
              )}
            </div>
          )}

          <div className="im-btn-row">
            <button
              type="button"
              className="im-btn primary"
              disabled={busy || saving}
              onClick={() => void handleOneClickSetup()}
            >
              <IconGlobe size={14} />
              <span>{busy ? '正在开启...' : '一键开启 Meta Muse MCP 接入'}</span>
            </button>
          </div>
        </div>
      ) : (
        <>
          {/* 已配置：MCP Endpoint 与两种 Meta Muse 接入方式 */}
          <div className="im-muse-endpoint-card">
            <div className="im-muse-endpoint-row">
              <div style={{ minWidth: 0, flex: 1 }}>
                <div className="im-muse-label">
                  MCP Server URL（Streamable HTTP）
                  {isPublicHttps ? (
                    <span className="im-muse-pill ok">公网 HTTPS</span>
                  ) : (
                    <span className="im-muse-pill warn">等待隧道就绪 / 仅本机</span>
                  )}
                </div>
                <div className="im-muse-url">
                  {endpointUrl || (enabled ? '正在向 Cloudflare 申请公网 HTTPS 地址，请稍候数秒...' : '通道已暂停')}
                </div>
                {meta?.localUrl && (
                  <div className="im-field-hint" style={{ marginTop: 3 }}>
                    本机回环：{meta.localUrl}
                  </div>
                )}
              </div>
              <button
                type="button"
                className="im-btn primary sm"
                disabled={!endpointUrl}
                onClick={() => {
                  if (!endpointUrl) return
                  void copyText(endpointUrl)
                  props.showToast('已复制 MCP Server URL')
                }}
              >
                <IconCopy size={13} />
                <span>复制 URL</span>
              </button>
            </div>

            <div className="im-muse-steps">
              <div className="im-muse-step">
                <div className="im-muse-step-head">
                  <strong>方式 A · 在 Meta Muse 对话中创建 Custom Connector（Bearer Token）</strong>
                </div>
                <p className="im-field-hint">
                  先复制无密钥的引导提示词发给 Muse；待 Muse 弹出安全凭证输入框（Secure Credentials Store）后，再粘贴下方 Access Token。
                  <strong>切勿把密钥直接发送到聊天正文。</strong>
                </p>
                <div className="im-btn-row" style={{ marginTop: 6 }}>
                  <button
                    type="button"
                    className="im-btn sm"
                    disabled={!endpointUrl}
                    onClick={() => {
                      if (!endpointUrl) return
                      void copyText(buildMuseSetupPrompt(endpointUrl))
                      props.showToast('已复制 Muse 配置引导语（不含明文密钥）')
                    }}
                  >
                    <IconCopy size={13} />
                    <span>复制 Muse 引导提示词</span>
                  </button>
                  <button
                    type="button"
                    className="im-btn sm"
                    onClick={() => void handleCopyToken()}
                  >
                    <IconCopy size={13} />
                    <span>复制 Access Token（{museCfg.accessToken || '已加密'}）</span>
                  </button>
                  <button
                    type="button"
                    className={`im-btn sm ${confirmRotate ? 'danger' : ''}`}
                    disabled={busy}
                    onClick={() => void handleRotateToken()}
                    onBlur={() => setConfirmRotate(false)}
                  >
                    <IconRefresh size={13} />
                    <span>{confirmRotate ? '确认轮换并吊销旧授权？' : '轮换密钥'}</span>
                  </button>
                </div>
              </div>

              <div className="im-muse-step">
                <div className="im-muse-step-head">
                  <strong>方式 B · 在 Muse Settings → Connectors → Add Custom Connector（OAuth 2.1）</strong>
                </div>
                <p className="im-field-hint">
                  直接填入上方 <code>https://.../mcp</code> 地址，Muse 会自动发现 OAuth 2.1 + PKCE 端点并打开授权页；
                  在授权页输入本页顶部的 <strong>6 位一次性配对码</strong> 即可完成安全绑定（已授权记录同步展示在「已配对用户」中）。
                </p>
              </div>
            </div>
          </div>

          {/* 实时工具调用审计 */}
          <div className="im-muse-audit">
            <div className="im-muse-audit-head">
              <strong>最近工具调用审计（最多保留 20 条）</strong>
              <span className="im-health-meta">共 {recentCalls.length} 条 · 已开放 10 个分级 MCP 工具</span>
            </div>
            {recentCalls.length === 0 ? (
              <div className="im-field-hint" style={{ padding: '6px 0' }}>
                暂无来自 Meta Muse 的调用记录。在 Muse 中添加连接器后，可先说「使用 Mutark 查看本机状态」测试连通性。
              </div>
            ) : (
              <div className="im-muse-audit-list">
                {recentCalls.map(item => (
                  <div key={item.id} className="im-muse-audit-row">
                    <span className={`im-muse-pill ${item.status === 'ok' ? 'ok' : item.status === 'denied' ? 'warn' : 'err'}`}>
                      {item.status === 'ok' ? '成功' : item.status === 'denied' ? '已拦截' : '失败'}
                    </span>
                    <code className="im-muse-audit-tool">{item.tool}</code>
                    <span className="im-muse-audit-summary" title={item.summary}>
                      {item.summary || '—'}
                    </span>
                    <span className="im-health-meta">{item.durationMs}ms</span>
                    <span className="im-health-meta">{formatTime(item.ts)}</span>
                  </div>
                ))}
              </div>
            )}
          </div>

          {/* 高级与安全配置 */}
          <details className="im-details">
            <summary>高级与安全配置（隧道模式、远程审批开关、端口与超时）</summary>
            <div className="im-details-body">
              <div className="im-muse-mode-row">
                {(
                  [
                    { id: 'quick', title: 'Quick Tunnel', desc: '免域名临时公网 HTTPS' },
                    { id: 'named', title: 'Named Tunnel', desc: 'Cloudflare 固定域名' },
                    { id: 'custom', title: '自建反代 / 本机', desc: '跳过 cloudflared' },
                  ] as const
                ).map(m => (
                  <button
                    key={m.id}
                    type="button"
                    className={`im-muse-mode-card ${tunnelMode === m.id ? 'active' : ''}`}
                    onClick={() => setTunnelMode(m.id)}
                  >
                    <strong>{m.title}</strong>
                    <span>{m.desc}</span>
                  </button>
                ))}
              </div>

              {tunnelMode !== 'quick' && (
                <div className="im-field-grid">
                  <div className="im-field">
                    <label>公网 HTTPS Origin</label>
                    <input
                      className="im-input mono"
                      value={publicUrl}
                      onChange={e => setPublicUrl(e.target.value)}
                      placeholder="https://muse-mcp.yourdomain.com"
                    />
                  </div>
                  {tunnelMode === 'named' && (
                    <div className="im-field">
                      <label>Cloudflare Tunnel Token</label>
                      <div className="im-secret-wrap">
                        <input
                          className="im-input mono"
                          type={showSecrets ? 'text' : 'password'}
                          value={tunnelToken}
                          onChange={e => setTunnelToken(e.target.value)}
                          placeholder="留空或保留 **** 掩码则不覆盖"
                        />
                        <button
                          type="button"
                          className="im-btn sm"
                          onClick={() => setShowSecrets(v => !v)}
                        >
                          {showSecrets ? <IconEyeOff size={14} /> : <IconEye size={14} />}
                        </button>
                      </div>
                    </div>
                  )}
                </div>
              )}

              <div className="im-field-grid">
                <div className="im-field">
                  <label>本地回环监听端口</label>
                  <input
                    className="im-input mono"
                    value={localPort}
                    onChange={e => setLocalPort(e.target.value)}
                    placeholder="17464"
                  />
                  <span className="im-field-hint">独立于主服务与外出连接（17463），默认 17464。</span>
                </div>
                <div className="im-field">
                  <label>单次任务同步等待上限（秒）</label>
                  <input
                    className="im-input mono"
                    value={syncWaitSec}
                    onChange={e => setSyncWaitSec(e.target.value)}
                    placeholder="45"
                  />
                  <span className="im-field-hint">超时自动返回 running + sessionId，供 Muse 轮询进展不丢结果。</span>
                </div>
              </div>

              <div className="im-field">
                <label>高危操作远程审批权限</label>
                <div className="im-btn-row">
                  <button
                    type="button"
                    className={`im-btn sm ${allowRemoteApproval ? 'danger' : 'primary'}`}
                    onClick={() => setAllowRemoteApproval(v => !v)}
                  >
                    {allowRemoteApproval ? '已开启：允许 Muse 远程批准/拒绝本机权限' : '已关闭（推荐）：仅限本机桌面端或手机连接审批'}
                  </button>
                </div>
                <span className="im-field-hint">
                  关闭时，遇到 Shell / 写文件等权限请求，Muse 仅可查看待审批摘要，无法替你远程放行。
                </span>
              </div>

              <div className="im-btn-row">
                <button
                  type="button"
                  className="im-btn primary"
                  disabled={saving || busy}
                  onClick={() => void handleSaveAdvanced()}
                >
                  {saving ? '保存中...' : '保存并立即生效'}
                </button>
              </div>
            </div>
          </details>
        </>
      )}
    </div>
  )
}
