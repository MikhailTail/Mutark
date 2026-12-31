/**
 * ConnectorDetailModal —— 对齐 cc-haha 插件/连接器详情弹窗
 *
 * 支持：
 *   - 概览：描述、示例提示词（一键复制）、前置要求、官方文档/端点信息
 *   - 连接与配置：API Key 填写保存并自动写入 Mutark MCP 配置并热重载
 *   - 技能：内置插件携带的技能列表
 */

import { useEffect, useState } from 'react'
import type { ConnectorItem, PluginItem } from '../../api/client'
import { copyText } from '../../utils/clipboard'
import { appConfirm } from '../../lib/appDialog'

const CATEGORY_LABEL: Record<string, string> = {
  office: '办公协作',
  productivity: '效率工具',
  development: '开发运维',
  data: '数据与库',
  search: '搜索研究',
  design: '设计创意',
  maps: '地图出行',
  legal: '法律合规',
  finance: '金融支付',
}

const TRANSPORT_LABEL: Record<string, string> = {
  mcp: 'MCP',
  cli: 'CLI',
  skills: '技能',
}

function statusMeta(item: ConnectorItem | null, builtinPlugin: PluginItem | null): { label: string; tone: 'ok' | 'warn' | 'pending' } {
  if (builtinPlugin) {
    return builtinPlugin.enabled ? { label: '已启用', tone: 'ok' } : { label: '已禁用', tone: 'pending' }
  }
  if (!item) return { label: '未添加', tone: 'pending' }
  switch (item.runtimeState) {
    case 'enabled': return { label: '已启用', tone: 'ok' }
    case 'needs_config': return { label: '待配置 Key', tone: 'warn' }
    case 'needs_auth': return { label: '待授权', tone: 'warn' }
    case 'disabled': return { label: '已禁用', tone: 'pending' }
    default: return { label: '未添加', tone: 'pending' }
  }
}

export function ConnectorDetailModal({
  connector,
  builtinPlugin,
  open,
  busy,
  onClose,
  onAddConnector,
  onConfigureConnector,
  onRemoveConnector,
  onTogglePlugin,
}: {
  connector: ConnectorItem | null
  builtinPlugin: PluginItem | null
  open: boolean
  busy: boolean
  onClose: () => void
  onAddConnector: (id: string, apiKey?: string) => Promise<void>
  onConfigureConnector: (id: string, apiKey?: string) => Promise<void>
  onRemoveConnector: (id: string) => Promise<void>
  onTogglePlugin: (name: string, enabled: boolean) => Promise<void>
}) {
  const [tab, setTab] = useState<'overview' | 'connection' | 'skills'>('overview')
  const [apiKey, setApiKey] = useState('')
  const [copied, setCopied] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [okMsg, setOkMsg] = useState<string | null>(null)
  const [failedIcon, setFailedIcon] = useState(false)

  useEffect(() => {
    if (!open) return
    setTab(connector && (connector.runtimeState === 'needs_config' || connector.runtimeState === 'needs_auth') ? 'connection' : 'overview')
    setApiKey('')
    setErr(null)
    setOkMsg(null)
    setCopied(false)
    setFailedIcon(false)
  }, [open, connector?.id, builtinPlugin?.name])

  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open, onClose])

  if (!open || (!connector && !builtinPlugin)) return null

  const title = builtinPlugin ? (builtinPlugin.displayName || builtinPlugin.name) : connector!.name
  const desc = builtinPlugin ? builtinPlugin.description : connector!.description
  const iconId = builtinPlugin ? builtinPlugin.name : connector!.icon
  const badge = statusMeta(connector, builtinPlugin)

  const handleCopy = (text: string) => {
    void copyText(text).then(ok => {
      if (!ok) return
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1500)
    })
  }

  const handleSaveKey = async () => {
    if (!connector) return
    setErr(null)
    setOkMsg(null)
    try {
      await onConfigureConnector(connector.id, apiKey.trim())
      setApiKey('')
      setOkMsg('已保存并启用，MCP 连接将自动同步')
    } catch (e) {
      setErr((e as Error).message)
    }
  }

  const handleAdd = async () => {
    if (!connector) return
    setErr(null)
    setOkMsg(null)
    try {
      await onAddConnector(connector.id, apiKey.trim() || undefined)
      if (connector.transport === 'mcp' && connector.supportsApiKey && !apiKey.trim() && !connector.hasApiKey) {
        setTab('connection')
        setOkMsg('已添加，请填写 API Key 后点击「保存并连接」')
      } else {
        setOkMsg('已添加并生效')
      }
    } catch (e) {
      setErr((e as Error).message)
    }
  }

  const handleRemove = async () => {
    if (!connector) return
    if (!(await appConfirm(`确定移除连接器「${connector.name}」吗？其技能与 MCP 配置将一并清理。`, { title: '移除连接器', confirmText: '移除', danger: true }))) return
    setErr(null)
    try {
      await onRemoveConnector(connector.id)
      onClose()
    } catch (e) {
      setErr((e as Error).message)
    }
  }

  return (
    <div
      className="cc-modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-label={title}
      onClick={e => { if (e.target === e.currentTarget) onClose() }}
    >
      <div className="cc-modal">
        <div className="cc-modal-head">
          <div className="cc-modal-identity">
            <span className="cc-card-logo">
              {failedIcon ? (
                <span className="cc-card-logo-fallback">{title.slice(0, 1)}</span>
              ) : (
                <img src={`./connectors/${iconId}.svg`} alt="" draggable={false} onError={() => setFailedIcon(true)} />
              )}
            </span>
            <div className="cc-modal-title-block">
              <div className="cc-modal-title-row">
                <h3>{title}</h3>
                {builtinPlugin && <span className="cc-badge outline">内置</span>}
                {connector && <span className="cc-badge outline">{TRANSPORT_LABEL[connector.transport] ?? connector.transport}</span>}
                {connector && <span className="cc-badge soft">{connector.region === 'china' ? '国内' : '国际'}</span>}
                {connector && <span className="cc-badge soft">{CATEGORY_LABEL[connector.category] ?? connector.category}</span>}
                <span className={`cc-badge status-${badge.tone}`}>{badge.label}</span>
              </div>
              <p className="cc-modal-sub">{desc}</p>
            </div>
          </div>
          <button type="button" className="settings-close" onClick={onClose} aria-label="关闭">✕</button>
        </div>

        <div className="cc-modal-tabs">
          <button type="button" className={tab === 'overview' ? 'active' : ''} onClick={() => setTab('overview')}>
            概览
          </button>
          {connector?.transport === 'mcp' && (
            <button type="button" className={tab === 'connection' ? 'active' : ''} onClick={() => setTab('connection')}>
              连接与配置
            </button>
          )}
          {builtinPlugin && (
            <button type="button" className={tab === 'skills' ? 'active' : ''} onClick={() => setTab('skills')}>
              技能 ({builtinPlugin.skills.length})
            </button>
          )}
        </div>

        <div className="cc-modal-body">
          {err && <div className="settings-probe err">✗ {err}</div>}
          {okMsg && <div className="settings-probe ok">✓ {okMsg}</div>}

          {tab === 'overview' && (
            <div className="cc-detail-stack">
              {connector?.example && (
                <div className="cc-detail-block">
                  <div className="cc-detail-label">
                    <span>示例提示词</span>
                    <button type="button" className="skill-act" onClick={() => handleCopy(connector.example)}>
                      {copied ? '✓ 已复制' : '复制'}
                    </button>
                  </div>
                  <div className="cc-detail-box">{connector.example}</div>
                </div>
              )}

              {connector?.requirements && (
                <div className="cc-detail-block">
                  <div className="cc-detail-label">前置要求与说明</div>
                  <div className="cc-detail-text">{connector.requirements}</div>
                </div>
              )}

              {connector?.endpoint && (
                <div className="cc-detail-block">
                  <div className="cc-detail-label">官方 MCP 端点</div>
                  <code className="cc-detail-code">{connector.endpoint}</code>
                </div>
              )}

              {connector?.source && (
                <div className="cc-detail-block">
                  <div className="cc-detail-label">官方文档</div>
                  <button
                    type="button"
                    className="cc-detail-link"
                    onClick={() => {
                      if (window.mutarkHost?.openExternal) void window.mutarkHost.openExternal(connector.source!)
                      else window.open(connector.source!, '_blank', 'noopener,noreferrer')
                    }}
                  >
                    {connector.source} ↗
                  </button>
                </div>
              )}

              {builtinPlugin && (
                <div className="cc-detail-block">
                  <div className="cc-detail-label">插件构成</div>
                  <div className="cc-detail-text">
                    版本 v{builtinPlugin.version} · {builtinPlugin.skills.length} 个技能
                    {(builtinPlugin.mcpServers?.length ?? 0) > 0 ? ` · ${builtinPlugin.mcpServers!.length} 个 MCP 服务` : ''}
                    {(builtinPlugin.rules?.length ?? 0) > 0 ? ` · ${builtinPlugin.rules!.length} 条规则` : ''}
                    {builtinPlugin.skills.length > 0 ? ` · ≈ ${builtinPlugin.skillTokens} tokens` : ''}
                  </div>
                </div>
              )}
            </div>
          )}

          {tab === 'connection' && connector?.transport === 'mcp' && (
            <div className="cc-detail-stack">
              <div className="cc-detail-block">
                <div className="cc-detail-label">认证方式</div>
                <div className="cc-detail-text">
                  {!connector.supportsApiKey && !connector.supportsOAuth && '官方支持匿名访问，添加后即可直接连接。'}
                  {connector.supportsApiKey && !connector.supportsOAuth && '使用 API Key / Token 接入（自动写入 Mutark MCP 配置）。'}
                  {connector.supportsApiKey && connector.supportsOAuth && '当前桌面版支持填写 API Key / Token 直接接入（无需等待浏览器 OAuth 回调）。'}
                  {!connector.supportsApiKey && connector.supportsOAuth && '该服务官方仅提供浏览器 OAuth 授权；你也可以先添加占位或前往「设置 → MCP」手动接入兼容网关。'}
                </div>
              </div>

              {connector.supportsApiKey && (
                <label className="settings-field">
                  <span>API Key / Token {connector.hasApiKey ? '（已配置）' : ''}</span>
                  <input
                    className="settings-input"
                    type="password"
                    value={apiKey}
                    onChange={e => setApiKey(e.target.value)}
                    placeholder={connector.hasApiKey ? '留空保持不变，输入新值可覆盖' : (connector.apiKeyPlaceholder || '输入 API Key / Token')}
                  />
                  {connector.credentialHint && <small className="provider-desc">{connector.credentialHint}</small>}
                </label>
              )}

              {connector.credentialUrl && (
                <div>
                  <button
                    type="button"
                    className="cc-detail-link"
                    onClick={() => {
                      if (window.mutarkHost?.openExternal) void window.mutarkHost.openExternal(connector.credentialUrl!)
                      else window.open(connector.credentialUrl!, '_blank', 'noopener,noreferrer')
                    }}
                  >
                    前往控制台获取 API Key ↗
                  </button>
                </div>
              )}
            </div>
          )}

          {tab === 'skills' && builtinPlugin && (
            <div className="plugin-skills" style={{ marginTop: 0 }}>
              {builtinPlugin.skills.length === 0 ? (
                <div className="settings-empty">该插件未携带技能。</div>
              ) : (
                builtinPlugin.skills.map(s => (
                  <div key={s.name} className="plugin-skill-line">
                    <code>{s.name}</code>
                    <span className="plugin-skill-hint">可在「技能」页单独启停</span>
                  </div>
                ))
              )}
            </div>
          )}
        </div>

        <div className="cc-modal-foot">
          {builtinPlugin ? (
            <button
              type="button"
              className={`settings-btn ${builtinPlugin.enabled ? '' : 'primary'}`}
              disabled={busy}
              onClick={() => void onTogglePlugin(builtinPlugin.name, !builtinPlugin.enabled)}
            >
              {builtinPlugin.enabled ? '禁用插件' : '启用插件'}
            </button>
          ) : connector && (
            <>
              {connector.installed && (
                <button type="button" className="settings-btn" disabled={busy} onClick={() => void handleRemove()}>
                  移除
                </button>
              )}
              <div style={{ flex: 1 }} />
              {connector.transport === 'mcp' && connector.supportsApiKey && tab === 'connection' ? (
                <button
                  type="button"
                  className="settings-btn primary"
                  disabled={busy || !apiKey.trim()}
                  onClick={() => void handleSaveKey()}
                >
                  {busy ? '保存中…' : '保存并连接'}
                </button>
              ) : !connector.installed ? (
                <button type="button" className="settings-btn primary" disabled={busy} onClick={() => void handleAdd()}>
                  {busy ? '添加中…' : '＋ 添加'}
                </button>
              ) : (
                <button type="button" className="settings-btn primary" onClick={onClose}>
                  完成
                </button>
              )}
            </>
          )}
        </div>
      </div>
    </div>
  )
}
