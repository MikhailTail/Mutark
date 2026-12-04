/**
 * PluginsTab —— 设置页「插件」tab（照搬 cc-haha「技能·连接器」结构）
 *
 * 纵向三段：
 *   1. 页头（标题 + 描述 + ↻ 刷新）
 *   2. 浏览/我的 pill 两态：
 *      - 浏览：内置连接器网格（icon+名称+描述；unsupported 灰卡「暂不支持」；未安装「＋添加」）
 *      - 我的：插件行（版本/来源/技能计数/「无技能」黄标/toggle/卸载二次确认/可展开技能列表）
 *   3. 插件技能启停复用技能页「插件🧩」分组（此处仅提示）
 */

import { useEffect, useState } from 'react'
import { usePluginStore } from '../../stores/pluginStore'

export function PluginsTab({ baseUrl }: { baseUrl: string }) {
  const plugins = usePluginStore(s => s.plugins)
  const connectors = usePluginStore(s => s.connectors)
  const loading = usePluginStore(s => s.loading)
  const error = usePluginStore(s => s.error)
  const load = usePluginStore(s => s.load)
  const refresh = usePluginStore(s => s.refresh)
  const enable = usePluginStore(s => s.enable)
  const disable = usePluginStore(s => s.disable)
  const uninstall = usePluginStore(s => s.uninstall)
  const prepareConnector = usePluginStore(s => s.prepareConnector)
  const removeConnector = usePluginStore(s => s.removeConnector)

  const [mode, setMode] = useState<'browse' | 'mine'>('browse')
  const [busy, setBusy] = useState<string | null>(null)
  const [expanded, setExpanded] = useState<string | null>(null)

  useEffect(() => {
    void load(baseUrl)
  }, [baseUrl, load])

  const run = async (key: string, op: () => Promise<void>) => {
    setBusy(key)
    try {
      await op()
    } catch (e) {
      window.alert((e as Error).message)
    } finally {
      setBusy(null)
    }
  }

  const addConnector = (id: string) =>
    run(`c:${id}`, async () => {
      await prepareConnector(id)
      setMode('mine') // 添加后切到「我的」查看
    })

  const removeConn = (id: string) => {
    if (!window.confirm(`确定卸载连接器「${id}」？其携带的技能将一并移除。`)) return
    void run(`c:${id}`, () => removeConnector(id))
  }

  const doToggle = (name: string, enabled: boolean) =>
    run(`p:${name}`, () => (enabled ? enable(name) : disable(name)))

  const doUninstall = (name: string) => {
    if (!window.confirm(`确定卸载插件「${name}」？其目录与技能将一并删除。`)) return
    void run(`p:${name}`, () => uninstall(name))
  }

  const installedConnectors = connectors.filter(c => c.installed)

  return (
    <section className="settings-section skill-section">
      <div className="skill-header">
        <div>
          <h3>插件</h3>
          <p className="provider-desc">
            插件可携带技能，安装于 ~/.mutark/plugins；技能页「插件🧩」分组管理其技能启停。
          </p>
        </div>
        <button className="settings-btn" onClick={() => void refresh()} disabled={loading}>
          {loading ? '…' : '↻ 刷新'}
        </button>
      </div>

      {/* 浏览 / 我的 两态 */}
      <div className="plugin-mode-pill">
        <button className={mode === 'browse' ? 'active' : ''} onClick={() => setMode('browse')}>
          浏览
        </button>
        <button className={mode === 'mine' ? 'active' : ''} onClick={() => setMode('mine')}>
          我的插件 {plugins.length > 0 && <span className="pm-count">{plugins.length}</span>}
        </button>
      </div>

      {error && <div className="settings-probe err">✗ {error}</div>}

      {mode === 'browse' ? (
        <div className="connector-grid">
          {connectors.map(c => {
            const installedNow = c.installed || installedConnectors.some(x => x.id === c.id)
            const isBusy = busy === `c:${c.id}`
            return (
              <div key={c.id} className={`connector-card ${!c.supported ? 'unsupported' : ''}`}>
                <div className="connector-head">
                  <img className="connector-icon" src={`./connectors/${c.icon}.svg`} alt="" draggable={false} />
                  <span className="connector-name">{c.name}</span>
                </div>
                <div className="connector-desc">{c.description}</div>
                <div className="connector-foot">
                  {!c.supported ? (
                    <span className="plugin-badge warn">暂不支持</span>
                  ) : installedNow ? (
                    <>
                      <span className={`plugin-badge ${c.enabled ? 'ok' : 'pending'}`}>
                        {c.enabled ? '已启用' : '技能待加载'}
                      </span>
                      <button className="settings-btn sm" disabled={isBusy} onClick={() => removeConn(c.id)}>
                        卸载
                      </button>
                    </>
                  ) : (
                    <button className="settings-btn sm primary" disabled={isBusy} onClick={() => void addConnector(c.id)}>
                      ＋ 添加
                    </button>
                  )}
                </div>
              </div>
            )
          })}
        </div>
      ) : (
        <div className="plugin-list">
          {plugins.length === 0 && (
            <div className="settings-empty">还没有插件。去「浏览」页添加连接器，或手动放置到 ~/.mutark/plugins/installed/。</div>
          )}
          {plugins.map(p => {
            const isOpen = expanded === p.name
            const isBusy = busy === `p:${p.name}`
            return (
              <div key={p.name}>
                <div className={`plugin-row ${p.enabled ? '' : 'disabled'}`}>
                  <span className={`skill-dot ${p.enabled ? 'on' : ''}`} title={p.enabled ? '已启用' : '已禁用'} />
                  <div className="plugin-row-main" onClick={() => setExpanded(isOpen ? null : p.name)}>
                    <div className="skill-row-head">
                      <span className="skill-name">{p.name}</span>
                      <span className="skill-version">v{p.version}</span>
                      {p.connectorId && <span className="skill-source-tag">连接器</span>}
                      {p.marketplace && !p.connectorId && <span className="skill-source-tag">{p.marketplace}</span>}
                      {p.enabled && p.skills.length === 0 && <span className="plugin-badge warn">无技能</span>}
                      {!p.enabled && p.skills.length > 0 && <span className="plugin-badge pending">技能待加载</span>}
                    </div>
                    <div className="skill-desc">{p.description || '（无描述）'}</div>
                    <div className="skill-sub">
                      <span>{p.skills.length} 个技能</span>
                      {p.skills.length > 0 && <span> · ≈ {p.skillTokens} tokens</span>}
                      <span> · 技能启停在「技能」页管理</span>
                    </div>
                  </div>
                  <div className="skill-row-actions">
                    <label className="skill-toggle" title={p.enabled ? '禁用' : '启用'}>
                      <input
                        type="checkbox"
                        checked={p.enabled}
                        disabled={isBusy}
                        onChange={e => void doToggle(p.name, e.target.checked)}
                      />
                      <span className="skill-toggle-track"><span className="skill-toggle-thumb" /></span>
                    </label>
                    <button className="settings-btn sm" disabled={isBusy} onClick={() => doUninstall(p.name)}>
                      卸载
                    </button>
                  </div>
                </div>
                {isOpen && (
                  <div className="plugin-skills">
                    {p.skills.length === 0 ? (
                      <div className="settings-empty">该插件未携带技能。</div>
                    ) : (
                      p.skills.map(s => (
                        <div key={s.name} className="plugin-skill-line">
                          <code>{s.name}</code>
                          <span className="plugin-skill-hint">技能页可启停</span>
                        </div>
                      ))
                    )}
                  </div>
                )}
              </div>
            )
          })}
        </div>
      )}
    </section>
  )
}
