/**
 * PluginsTab —— 1:1 对齐 cc-haha 插件/连接器市场
 *
 * 包含：
 *   - 页头 + 搜索框 + 刷新按钮
 *   - 顶部分段切换：全部 / 内置插件 / 服务连接器 / 工具包 / 我的插件
 *   - 分类筛选 + 区域筛选（全部 / 国内 / 国际）
 *   - 对齐 cc-haha ConnectorRow 的卡片网格（Logo + 名称 + 类型/区域徽标 + 两行描述 + 状态徽标 + 右侧 +/› 按钮）
 *   - ConnectorDetailModal 详情与配置弹窗（API Key 直连 / 示例复制 / 技能列表）
 */

import { useEffect, useMemo, useState } from 'react'
import { usePluginStore } from '../../stores/pluginStore'
import type { ConnectorItem, PluginItem } from '../../api/client'
import { ConnectorDetailModal } from './ConnectorDetailModal'

type ViewFilter = 'all' | 'builtin' | 'services' | 'tools' | 'mine'
type RegionFilter = 'all' | 'china' | 'global'

const CATEGORIES: Array<{ id: string; label: string }> = [
  { id: 'all', label: '全部分类' },
  { id: 'office', label: '办公协作' },
  { id: 'productivity', label: '效率工具' },
  { id: 'development', label: '开发运维' },
  { id: 'data', label: '数据与库' },
  { id: 'search', label: '搜索研究' },
  { id: 'design', label: '设计创意' },
  { id: 'maps', label: '地图出行' },
  { id: 'legal', label: '法律合规' },
  { id: 'finance', label: '金融支付' },
]

const TRANSPORT_LABEL: Record<string, string> = {
  mcp: 'MCP',
  cli: 'CLI',
  skills: '技能',
}

function connectorBadge(c: ConnectorItem): { label: string; tone: 'ok' | 'warn' | 'pending' } | null {
  switch (c.runtimeState) {
    case 'enabled': return { label: '已启用', tone: 'ok' }
    case 'needs_config': return { label: '待配置 Key', tone: 'warn' }
    case 'needs_auth': return { label: '待授权', tone: 'warn' }
    case 'disabled': return { label: '已禁用', tone: 'pending' }
    default: return null
  }
}

function MarketCard({
  iconId,
  name,
  description,
  kind,
  region,
  extraBadges,
  status,
  added,
  onDetails,
  onAction,
}: {
  iconId: string
  name: string
  description: string
  kind?: string
  region?: 'china' | 'global'
  extraBadges?: string[]
  status?: { label: string; tone: 'ok' | 'warn' | 'pending' } | null
  added: boolean
  onDetails: () => void
  onAction: () => void
}) {
  const [failedIcon, setFailedIcon] = useState(false)
  return (
    <article className="cc-card">
      <button type="button" className="cc-card-main" onClick={onDetails} aria-label={name}>
        <span className="cc-card-logo" aria-hidden="true">
          {failedIcon ? (
            <span className="cc-card-logo-fallback">{name.slice(0, 1)}</span>
          ) : (
            <img src={`./connectors/${iconId}.svg`} alt="" draggable={false} onError={() => setFailedIcon(true)} />
          )}
        </span>
        <span className="cc-card-body">
          <span className="cc-card-title-row">
            <span className="cc-card-name">{name}</span>
            {kind && <span className="cc-badge outline">{kind}</span>}
            {region && <span className="cc-badge soft">{region === 'china' ? '国内' : '国际'}</span>}
            {extraBadges?.map(b => (
              <span key={b} className="cc-badge soft">{b}</span>
            ))}
          </span>
          <span className="cc-card-desc">{description}</span>
          {status && <span className={`cc-badge status-${status.tone} cc-card-status`}>{status.label}</span>}
        </span>
      </button>
      <button
        type="button"
        className={`cc-card-action ${added ? 'added' : ''}`}
        title={added ? '查看详情' : '添加'}
        aria-label={added ? `查看 ${name}` : `添加 ${name}`}
        onClick={onAction}
      >
        {added ? '›' : '＋'}
      </button>
    </article>
  )
}

export function PluginsTab({ baseUrl }: { baseUrl: string }) {
  const plugins = usePluginStore(s => s.plugins)
  const connectors = usePluginStore(s => s.connectors)
  const loading = usePluginStore(s => s.loading)
  const error = usePluginStore(s => s.error)
  const load = usePluginStore(s => s.load)
  const refresh = usePluginStore(s => s.refresh)
  const enable = usePluginStore(s => s.enable)
  const disable = usePluginStore(s => s.disable)
  const prepareConnector = usePluginStore(s => s.prepareConnector)
  const configureConnector = usePluginStore(s => s.configureConnector)
  const removeConnector = usePluginStore(s => s.removeConnector)

  const [view, setView] = useState<ViewFilter>('all')
  const [category, setCategory] = useState<string>('all')
  const [region, setRegion] = useState<RegionFilter>('all')
  const [query, setQuery] = useState('')
  const [busy, setBusy] = useState(false)
  const [selectedConnectorId, setSelectedConnectorId] = useState<string | null>(null)
  const [selectedBuiltinName, setSelectedBuiltinName] = useState<string | null>(null)

  useEffect(() => {
    void load(baseUrl)
  }, [baseUrl, load])

  const builtinPlugins = useMemo(() => plugins.filter(p => p.builtin), [plugins])
  const addedCount = useMemo(
    () => builtinPlugins.length + connectors.filter(c => c.installed).length,
    [builtinPlugins, connectors],
  )

  const q = query.trim().toLowerCase()

  const visibleBuiltins = useMemo(() => {
    if (view !== 'all' && view !== 'builtin' && view !== 'mine') return []
    if (category !== 'all' || region !== 'all') return []
    return builtinPlugins.filter(p => {
      if (!q) return true
      return (p.displayName || p.name).toLowerCase().includes(q) || p.description.toLowerCase().includes(q) || p.name.toLowerCase().includes(q)
    })
  }, [builtinPlugins, view, category, region, q])

  const visibleConnectors = useMemo(() => {
    if (view === 'builtin') return []
    return connectors.filter(c => {
      if (view === 'services' && c.collection !== 'services') return false
      if (view === 'tools' && c.collection !== 'tools') return false
      if (view === 'mine' && !c.installed) return false
      if (category !== 'all' && c.category !== category) return false
      if (region !== 'all' && c.region !== region) return false
      if (q) {
        return c.name.toLowerCase().includes(q) || c.description.toLowerCase().includes(q) || c.id.toLowerCase().includes(q)
      }
      return true
    })
  }, [connectors, view, category, region, q])

  const selectedConnector = useMemo(
    () => (selectedConnectorId ? connectors.find(c => c.id === selectedConnectorId) ?? null : null),
    [connectors, selectedConnectorId],
  )
  const selectedBuiltin = useMemo(
    () => (selectedBuiltinName ? plugins.find(p => p.name === selectedBuiltinName) ?? null : null),
    [plugins, selectedBuiltinName],
  )

  const runBusy = async (op: () => Promise<void>) => {
    setBusy(true)
    try {
      await op()
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="settings-section skill-section">
      <div className="skill-header">
        <div>
          <h3>插件与连接器市场</h3>
          <p className="provider-desc">
            已同步 cc-haha 完整 55 项连接器与工具包目录，并内置 CAD / WPS 插件；远程 MCP 可直接填入 API Key 启用。
          </p>
        </div>
        <button className="settings-btn" onClick={() => void refresh()} disabled={loading}>
          {loading ? '…' : '↻ 刷新'}
        </button>
      </div>

      {/* 顶部搜索与分段切换 */}
      <div className="cc-market-toolbar">
        <div className="plugin-mode-pill">
          <button className={view === 'all' ? 'active' : ''} onClick={() => setView('all')}>
            全部 <span className="pm-count">{builtinPlugins.length + connectors.length}</span>
          </button>
          <button className={view === 'builtin' ? 'active' : ''} onClick={() => setView('builtin')}>
            内置插件 <span className="pm-count">{builtinPlugins.length}</span>
          </button>
          <button className={view === 'services' ? 'active' : ''} onClick={() => setView('services')}>
            连接器 <span className="pm-count">{connectors.filter(c => c.collection === 'services').length}</span>
          </button>
          <button className={view === 'tools' ? 'active' : ''} onClick={() => setView('tools')}>
            工具包 <span className="pm-count">{connectors.filter(c => c.collection === 'tools').length}</span>
          </button>
          <button className={view === 'mine' ? 'active' : ''} onClick={() => setView('mine')}>
            已添加 <span className="pm-count">{addedCount}</span>
          </button>
        </div>
        <input
          className="settings-input cc-market-search"
          value={query}
          onChange={e => setQuery(e.target.value)}
          placeholder="搜索插件 / 连接器 / 工具包…"
        />
      </div>

      {/* 分类与区域筛选 */}
      {view !== 'builtin' && (
        <div className="cc-filter-row">
          <div className="cc-filter-chips">
            {CATEGORIES.map(cat => (
              <button
                key={cat.id}
                type="button"
                className={`cc-chip ${category === cat.id ? 'active' : ''}`}
                onClick={() => setCategory(cat.id)}
              >
                {cat.label}
              </button>
            ))}
          </div>
          <div className="cc-region-group">
            {(['all', 'china', 'global'] as RegionFilter[]).map(r => (
              <button
                key={r}
                type="button"
                className={`cc-chip ${region === r ? 'active' : ''}`}
                onClick={() => setRegion(r)}
              >
                {r === 'all' ? '全部区域' : r === 'china' ? '国内' : '国际'}
              </button>
            ))}
          </div>
        </div>
      )}

      {error && <div className="settings-probe err">✗ {error}</div>}

      {visibleBuiltins.length > 0 && (
        <>
          <div className="connector-section-title">内置插件</div>
          <div className="cc-card-grid">
            {visibleBuiltins.map((p: PluginItem) => (
              <MarketCard
                key={p.name}
                iconId={p.name}
                name={p.displayName || p.name}
                description={p.description || '内置插件'}
                kind="内置"
                extraBadges={[
                  `${p.skills.length} 技能`,
                  ...((p.mcpServers?.length ?? 0) > 0 ? [`${p.mcpServers!.length} MCP`] : []),
                ]}
                status={p.enabled ? { label: '已启用', tone: 'ok' } : { label: '已禁用', tone: 'pending' }}
                added
                onDetails={() => {
                  setSelectedConnectorId(null)
                  setSelectedBuiltinName(p.name)
                }}
                onAction={() => {
                  setSelectedConnectorId(null)
                  setSelectedBuiltinName(p.name)
                }}
              />
            ))}
          </div>
        </>
      )}

      {visibleConnectors.length > 0 && (
        <>
          <div className="connector-section-title">
            {view === 'tools' ? '技能工具包' : view === 'mine' ? '已添加连接器' : '连接器与工具包'}（{visibleConnectors.length}）
          </div>
          <div className="cc-card-grid">
            {visibleConnectors.map(c => (
              <MarketCard
                key={c.id}
                iconId={c.icon}
                name={c.name}
                description={c.description}
                kind={TRANSPORT_LABEL[c.transport] ?? c.transport}
                region={c.region}
                status={connectorBadge(c)}
                added={c.installed}
                onDetails={() => {
                  setSelectedBuiltinName(null)
                  setSelectedConnectorId(c.id)
                }}
                onAction={() => {
                  if (c.installed || (c.transport === 'mcp' && c.supportsApiKey && !c.hasApiKey)) {
                    setSelectedBuiltinName(null)
                    setSelectedConnectorId(c.id)
                  } else {
                    void runBusy(() => prepareConnector(c.id))
                  }
                }}
              />
            ))}
          </div>
        </>
      )}

      {!loading && visibleBuiltins.length === 0 && visibleConnectors.length === 0 && (
        <div className="settings-empty">没有匹配的插件或连接器，请调整筛选条件或搜索关键词。</div>
      )}

      <ConnectorDetailModal
        connector={selectedConnector}
        builtinPlugin={selectedBuiltin}
        open={!!(selectedConnector || selectedBuiltin)}
        busy={busy}
        onClose={() => {
          setSelectedConnectorId(null)
          setSelectedBuiltinName(null)
        }}
        onAddConnector={(id, key) => runBusy(() => prepareConnector(id, key))}
        onConfigureConnector={(id, key) => runBusy(() => configureConnector(id, key))}
        onRemoveConnector={id => runBusy(() => removeConnector(id))}
        onTogglePlugin={(name, on) => runBusy(() => (on ? enable(name) : disable(name)))}
      />
    </section>
  )
}
