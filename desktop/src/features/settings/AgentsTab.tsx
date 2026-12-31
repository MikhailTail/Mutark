/**
 * AgentsTab —— 设置页「Agents」栏（照搬 cc-haha 的内置 agent 列表）
 *
 * 只读列表：6 个内置 agent 默认全部生效；唯一可写项是「模型」（默认继承会话模型）。
 * 统计卡：Agent 总数 / 生效中 / 来源类型；分组：内置。
 */

import { useEffect, useMemo, useState } from 'react'
import { RichSelect, type RichOption } from '../chat/RichSelect'
import { useAgentStore } from '../../stores/agentStore'
import { IconChip } from '../../components/icons'
import type { SavedProvider } from '../../hooks/useMutarkSettings'
import { appAlert } from '../../lib/appDialog'

export function AgentsTab({
  baseUrl,
  modelOptions,
  providers,
}: {
  baseUrl: string
  modelOptions: string[]
  providers: SavedProvider[]
}) {
  const agents = useAgentStore(s => s.agents)
  const loading = useAgentStore(s => s.loading)
  const error = useAgentStore(s => s.error)
  const load = useAgentStore(s => s.load)
  const refresh = useAgentStore(s => s.refresh)
  const setModel = useAgentStore(s => s.setModel)
  const [busy, setBusy] = useState<string | null>(null)

  useEffect(() => {
    void load(baseUrl)
  }, [baseUrl, load])

  // 模型下拉：继承 + 所有供应商模型（去重）
  const modelChoices = useMemo(() => {
    const set = new Set<string>()
    for (const m of modelOptions) if (m?.trim()) set.add(m.trim())
    for (const p of providers) if (p.defaultModel?.trim()) set.add(p.defaultModel.trim())
    return [...set]
  }, [modelOptions, providers])

  const optionsFor = (current: string | null): RichOption[] => {
    const opts: RichOption[] = [
      { value: '', label: '继承会话模型', description: '跟随当前会话的模型', icon: <IconChip size={14} /> },
    ]
    const seen = new Set<string>([''])
    for (const m of modelChoices) {
      if (seen.has(m)) continue
      seen.add(m)
      opts.push({ value: m, label: m })
    }
    // 当前覆盖值若不在候选里也补一项（例如供应商已删除）
    if (current && !seen.has(current)) opts.push({ value: current, label: current })
    return opts
  }

  const doSetModel = async (agentType: string, model: string | null) => {
    setBusy(agentType)
    try {
      await setModel(agentType, model)
    } catch (e) {
      appAlert((e as Error).message)
    } finally {
      setBusy(null)
    }
  }

  const sourceTypes = new Set(agents.map(a => a.source)).size

  return (
    <section className="settings-section skill-section">
      <div className="skill-header">
        <div>
          <h3>Agents</h3>
          <p className="provider-desc">
            浏览内置 Agent（默认全部生效）。子 Agent 默认继承会话模型，可为每个 Agent 单独指定模型。
          </p>
        </div>
        <button className="settings-btn" onClick={() => void refresh()} disabled={loading}>
          {loading ? '…' : '↻ 刷新'}
        </button>
      </div>

      {/* 统计卡 */}
      <div className="skill-stats">
        <div className="skill-stat">
          <div className="skill-stat-label">Agent 总数</div>
          <div className="skill-stat-value">{agents.length}</div>
        </div>
        <div className="skill-stat">
          <div className="skill-stat-label">生效中</div>
          <div className="skill-stat-value">{agents.length}</div>
        </div>
        <div className="skill-stat">
          <div className="skill-stat-label">来源类型</div>
          <div className="skill-stat-value">{sourceTypes}</div>
        </div>
      </div>

      {error && <div className="settings-probe err">✗ {error}</div>}
      {!loading && agents.length === 0 && <div className="settings-empty">未发现内置 Agent</div>}

      {agents.length > 0 && (
        <div className="skill-group">
          <div className="skill-group-head">
            <span className="skill-group-title">
              <span className="skill-group-icon">📦</span>
              内置 <span className="skill-group-count">{agents.length}</span>
            </span>
          </div>
          <div className="skill-list">
            {agents.map(a => (
              <div key={a.agentType} className="skill-row">
                <span className="skill-dot on" title="已生效" />
                <div className="skill-row-main">
                  <div className="skill-row-head">
                    <span className="skill-name agent-name">{a.agentType}</span>
                    <span className="plugin-badge ok">已生效</span>
                    {a.background && <span className="skill-source-tag">后台</span>}
                  </div>
                  <div className="skill-desc">{a.whenToUse}</div>
                  <div className="skill-sub">
                    <span>{a.toolCount} 个工具</span>
                    <span> · built-in</span>
                  </div>
                </div>
                <div className="agent-model" title={`cc-haha 默认建议：${a.builtinDefaultModel}`}>
                  <RichSelect
                    direction="down"
                    value={a.modelOverride ?? ''}
                    options={optionsFor(a.modelOverride)}
                    onChange={v => void doSetModel(a.agentType, v || null)}
                    triggerLabel={a.model}
                    triggerIcon={<IconChip size={14} />}
                    disabled={busy === a.agentType}
                    title="子 agent 使用的模型（默认继承会话模型）"
                  />
                </div>
              </div>
            ))}
          </div>
        </div>
      )}
    </section>
  )
}
