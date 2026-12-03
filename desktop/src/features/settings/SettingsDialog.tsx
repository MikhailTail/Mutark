/**
 * 设置页 —— 模型/供应商配置（参考 cc-haha 把 provider 配置放进设置）
 *
 * 全屏覆盖层，包含：供应商预设、Runtime 地址、工作目录、API Key、Base URL、
 * 模型（含获取列表）、测试连通、连接按钮。
 */

import { useEffect, useState } from 'react'
import type { ProviderInput, ProviderPreset } from '../../api/client'
import { RichSelect } from '../chat/RichSelect'
import type { SavedProvider } from '../../hooks/useMutarkSettings'
import {
  IconShield,
  IconBolt,
  IconPlay,
  IconBan,
  IconPick,
  IconChip,
  IconChat,
  IconTag,
  IconMinimize,
  IconPower,
} from '../../components/icons'

export interface SettingsDialogProps {
  open: boolean
  onClose: () => void
  /** 明暗主题选择：light / dark / system */
  theme: 'light' | 'dark' | 'system'
  setTheme: (t: 'light' | 'dark' | 'system') => void
  connected: boolean
  baseUrl: string
  setBaseUrl: (v: string) => void
  cwd: string
  setCwd: (v: string) => void
  permissionMode: string
  setPermissionMode: (v: string) => void
  provider: ProviderInput
  setProvider: (p: ProviderInput) => void
  /** 多 provider 列表 */
  providers: SavedProvider[]
  defaultProviderId: string | null
  setDefaultProvider: (id: string) => void
  addProvider: (p: Omit<SavedProvider, 'id'>) => string
  updateProvider: (id: string, patch: Partial<Omit<SavedProvider, 'id'>>) => void
  deleteProvider: (id: string) => void
  reorderProviders: (fromId: string, toId: string) => void
  testProviderById: (id: string) => Promise<{ ok: boolean; text: string }>
  baseURL: string
  setProviderBaseURL: (v: string) => void
  presets: ProviderPreset[]
  presetId: string
  selectPreset: (id: string) => void
  modelOptions: string[]
  busy: 'models' | 'test' | null
  probeMsg: { ok: boolean; text: string } | null
  doFetchModels: () => void
  doTestConnection: () => void
  connect: () => void
  disconnect: () => void
  /** 自定义上下文窗口（null = 自动） */
  contextWindow: number | null
  setContextWindow: (n: number | null) => void
  /** 当前模型的上限（0 = 未知，不做上限校验） */
  modelLimit: number
}

export function SettingsDialog(props: SettingsDialogProps) {
  // 设置分区（左侧可拖动 tab 条）
  const ALL_TABS = [
    { key: 'provider', label: '模型与供应商', icon: <IconChip size={15} /> },
    { key: 'session', label: '会话', icon: <IconChat size={15} /> },
  ]
  type TabKey = (typeof ALL_TABS)[number]['key']
  const [activeTab, setActiveTab] = useState<TabKey>('provider')
  const [tabOrder, setTabOrder] = useState<TabKey[]>(() => {
    try {
      const raw = localStorage.getItem('mutark.settings.tabs')
      const saved = raw ? (JSON.parse(raw) as TabKey[]) : null
      if (saved && saved.length === ALL_TABS.length && ALL_TABS.every(t => saved.includes(t.key))) return saved
    } catch {
      /* ignore */
    }
    return ALL_TABS.map(t => t.key)
  })
  const [dragKey, setDragKey] = useState<TabKey | null>(null)
  const reorder = (from: TabKey, to: TabKey) => {
    if (from === to) return
    setTabOrder(prev => {
      const next = prev.slice()
      const f = next.indexOf(from)
      const t = next.indexOf(to)
      if (f < 0 || t < 0) return prev
      next.splice(f, 1)
      next.splice(t, 0, from)
      try {
        localStorage.setItem('mutark.settings.tabs', JSON.stringify(next))
      } catch {
        /* ignore */
      }
      return next
    })
  }
  const tabMeta = (k: TabKey) => ALL_TABS.find(t => t.key === k)!

  // 模型卡片：编辑展开项、拖拽手柄项、各卡片测试结果
  const [editId, setEditId] = useState<string | null>(null)
  const [dragProvId, setDragProvId] = useState<string | null>(null)
  const [testState, setTestState] = useState<Record<string, { ok: boolean; text: string } | 'loading'>>({})

  if (!props.open) return null
  const p = props.provider

  return (
    <div className="settings-page">
      <aside className="settings-nav">
        <div className="settings-nav-title">设置</div>
        {tabOrder.map(k => {
          const m = tabMeta(k)
          return (
            <button
              key={k}
              className={`settings-nav-item ${activeTab === k ? 'active' : ''} ${dragKey === k ? 'dragging' : ''}`}
              onClick={() => setActiveTab(k)}
              draggable
              onDragStart={e => {
                setDragKey(k)
                e.dataTransfer.effectAllowed = 'move'
              }}
              onDragOver={e => {
                if (dragKey && dragKey !== k) e.preventDefault()
              }}
              onDrop={e => {
                e.preventDefault()
                if (dragKey) reorder(dragKey, k)
                setDragKey(null)
              }}
              onDragEnd={() => setDragKey(null)}
            >
              <span className="settings-nav-icon">{m.icon}</span>
              {m.label}
            </button>
          )
        })}
      </aside>

      <div className="settings-main">
        <div className="settings-head">
          <h2>{tabMeta(activeTab).label}</h2>
          <button className="settings-close" onClick={props.onClose} aria-label="关闭">
            ✕
          </button>
        </div>

        <div className="settings-body">
          {activeTab === 'provider' && (
          <section className="settings-section provider-section">
            <div className="provider-header">
              <div>
                <h3>模型配置</h3>
                <p className="provider-desc">配置模型、API 接口与访问凭证。</p>
              </div>
              <button
                className="settings-btn primary"
                onClick={() => {
                  const id = props.addProvider({
                    name: '新供应商',
                    providerId: 'anthropic',
                    apiFormat: 'anthropic',
                    apiKey: '',
                    baseURL: '',
                    defaultModel: '',
                  })
                  props.setDefaultProvider(id)
                }}
              >
                ＋ 添加模型
              </button>
            </div>

            {/* 供应商卡片列表 */}
            <div className="provider-list">
              {props.providers.length === 0 && <div className="settings-empty">还没有配置任何供应商</div>}
              {props.providers.map(prov => {
                const isDefault = props.defaultProviderId === prov.id
                const isEditing = editId === prov.id
                const t = testState[prov.id]
                return (
                  <div
                    key={prov.id}
                    className={`provider-card ${isEditing ? 'editing' : ''} ${isDefault ? 'is-default' : ''} ${dragProvId === prov.id ? 'dragging' : ''}`}
                    onDragOver={e => {
                      if (dragProvId && dragProvId !== prov.id) e.preventDefault()
                    }}
                    onDrop={e => {
                      e.preventDefault()
                      if (dragProvId && dragProvId !== prov.id) props.reorderProviders(dragProvId, prov.id)
                      setDragProvId(null)
                    }}
                  >
                    {/* 六点拖拽手柄（默认淡显，悬停更明显） */}
                    <span
                      className="provider-drag"
                      title="拖动排序"
                      draggable
                      onDragStart={e => {
                        setDragProvId(prov.id)
                        e.dataTransfer.effectAllowed = 'move'
                        e.dataTransfer.setData('text/plain', prov.id)
                      }}
                      onDragEnd={() => setDragProvId(null)}
                    >
                      ⠿
                    </span>
                    <div className="provider-card-main" onClick={() => props.setDefaultProvider(prov.id)}>
                      <span className={`provider-dot ${isDefault ? 'on' : ''}`} />
                      <span className="provider-name">{prov.name || prov.providerId}</span>
                      <span className="provider-tag">{prov.apiFormat === 'openai-compat' ? 'OpenAI Chat' : 'Anthropic'}</span>
                      {isDefault && <span className="provider-default-badge">默认</span>}
                      <div className="provider-meta">
                        <span>{prov.baseURL || '（官方默认地址）'}</span>
                        <span className="provider-dot-sep">·</span>
                        <span>{prov.defaultModel || '未设置模型'}</span>
                      </div>
                      {t && (
                        <div className={`provider-test ${t === 'loading' ? 'loading' : t.ok ? 'ok' : 'err'}`}>
                          {t === 'loading' ? '测试中…' : (t.ok ? '✓ ' : '✗ ') + t.text}
                        </div>
                      )}
                    </div>
                    <div className="provider-card-actions">
                      <button
                        className="provider-act"
                        onClick={async e => {
                          e.stopPropagation()
                          setTestState(s => ({ ...s, [prov.id]: 'loading' }))
                          const res = await props.testProviderById(prov.id)
                          setTestState(s => ({ ...s, [prov.id]: res }))
                        }}
                        title="测试连通性"
                      >
                        测试
                      </button>
                      <button
                        className="provider-act"
                        onClick={e => {
                          e.stopPropagation()
                          setEditId(isEditing ? null : prov.id)
                        }}
                        title="编辑"
                      >
                        {isEditing ? '收起' : '编辑'}
                      </button>
                      {!isDefault && (
                        <button className="provider-act" onClick={() => props.setDefaultProvider(prov.id)} title="设为默认">
                          设为默认
                        </button>
                      )}
                      <button className="provider-act danger" onClick={() => props.deleteProvider(prov.id)} title="删除">
                        删除
                      </button>
                    </div>
                  </div>
                )
              })}
            </div>

            {/* 编辑：仅点击某卡「编辑」后展示（默认不显示） */}
            {editId &&
              (() => {
                const ed = props.providers.find(x => x.id === editId)
                if (!ed) return null
                return (
                  <div className="provider-editor">
                    <h4>编辑：{ed.name || ed.providerId}</h4>

                    <div className="settings-field">
                      <span>名称</span>
                      <input
                        value={ed.name}
                        onChange={e => props.updateProvider(ed.id, { name: e.target.value })}
                        placeholder="供应商名称"
                      />
                    </div>

                    <div className="settings-field">
                      <span>供应商预设</span>
                      <RichSelect
                        fullWidth
                        direction="down"
                        value={ed.providerId}
                        triggerLabel={
                          props.presets.find(x => x.id === ed.providerId)?.name ??
                          (ed.providerId === 'anthropic' ? 'Claude 官方' : ed.providerId)
                        }
                        options={(props.presets.length === 0 ? [{ id: 'anthropic', name: 'Claude 官方' }] : props.presets).map(
                          x => ({ value: x.id, label: x.name, icon: <IconTag /> }),
                        )}
                        onChange={v => {
                          const preset = props.presets.find(x => x.id === v)
                          props.updateProvider(ed.id, {
                            providerId: v,
                            ...(preset ? { apiFormat: preset.apiFormat, baseURL: preset.baseURL } : {}),
                          })
                        }}
                      />
                    </div>

                    <label className="settings-field">
                      <span>API Key</span>
                      <input
                        type="password"
                        value={ed.apiKey}
                        onChange={e => props.updateProvider(ed.id, { apiKey: e.target.value })}
                        placeholder="sk-..."
                      />
                    </label>

                    <label className="settings-field">
                      <span>Base URL（可选，中转/自建端点）</span>
                      <input
                        value={ed.baseURL ?? ''}
                        onChange={e => props.updateProvider(ed.id, { baseURL: e.target.value })}
                        placeholder="https://api.example.com/v1"
                      />
                    </label>

                    <label className="settings-field">
                      <span>模型</span>
                      <div className="model-combo">
                        <input
                          value={ed.defaultModel}
                          onChange={e => props.updateProvider(ed.id, { defaultModel: e.target.value })}
                          placeholder="如 deepseek-chat"
                        />
                        <button
                          className="settings-icon-btn"
                          title="测试连通性"
                          onClick={async () => {
                            setTestState(s => ({ ...s, [ed.id]: 'loading' }))
                            const res = await props.testProviderById(ed.id)
                            setTestState(s => ({ ...s, [ed.id]: res }))
                          }}
                        >
                          ⚡ 测试
                        </button>
                      </div>
                    </label>

                    {testState[ed.id] && testState[ed.id] !== 'loading' && (
                      <div className={`settings-probe ${(testState[ed.id] as any).ok ? 'ok' : 'err'}`}>
                        {(testState[ed.id] as any).ok ? '✓' : '✗'} {(testState[ed.id] as any).text}
                      </div>
                    )}
                  </div>
                )
              })()}
          </section>
          )}

          {activeTab === 'session' && (
          <section className="settings-section">
            <div className="settings-field">
              <span>执行权限策略</span>
              <RichSelect
                fullWidth
                direction="down"
                value={props.permissionMode}
                onChange={v => props.setPermissionMode(v)}
                triggerLabel={
                  ({
                    default: '询问权限',
                    acceptEdits: '自动接受编辑',
                    plan: '计划模式',
                    dontAsk: '拒绝未批准',
                    bypassPermissions: '跳过权限',
                  } as Record<string, string>)[props.permissionMode] ?? props.permissionMode
                }
                options={[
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
                ]}
              />
            </div>
            {!window.mutarkHost && (
              <label className="settings-field">
                <span>Runtime 地址</span>
                <input value={props.baseUrl} onChange={e => props.setBaseUrl(e.target.value)} />
              </label>
            )}
            {window.mutarkHost?.getCloseAction && <CloseActionField />}
          </section>
          )}
        </div>
      </div>
    </div>
  )
}

/** 「关闭窗口时」行为设置（仅 Electron 下显示；持久化在主进程） */
function CloseActionField() {
  const [action, setAction] = useState<'tray' | 'quit'>('tray')
  useEffect(() => {
    let alive = true
    void window.mutarkHost?.getCloseAction?.().then(a => {
      if (alive) setAction(a)
    })
    return () => {
      alive = false
    }
  }, [])
  const change = (v: 'tray' | 'quit') => {
    setAction(v)
    void window.mutarkHost?.setCloseAction?.(v)
  }
  return (
    <div className="settings-field">
      <span>关闭窗口时</span>
      <RichSelect
        fullWidth
        direction="down"
        value={action}
        onChange={v => change(v as 'tray' | 'quit')}
        triggerLabel={action === 'tray' ? '最小化到系统托盘' : '直接退出应用'}
        options={[
          { value: 'tray', icon: <IconMinimize />, label: '最小化到系统托盘', description: '右键托盘图标可退出' },
          { value: 'quit', icon: <IconPower />, label: '直接退出应用' },
        ]}
      />
    </div>
  )
}
