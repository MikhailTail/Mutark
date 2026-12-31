/**
 * 设置页 —— 模型/供应商配置（参考 cc-haha 把 provider 配置放进设置）
 *
 * 全屏覆盖层，包含：供应商预设、Runtime 地址、工作目录、API Key、Base URL、
 * 模型（含获取列表）、测试连通、连接按钮。
 */

import { useEffect, useRef, useState } from 'react'
import { fetchModels, fetchSkillDetail, type ProviderInput, type ProviderPreset } from '../../api/client'
import { RichSelect } from '../chat/RichSelect'
import type { SavedProvider } from '../../hooks/useMutarkSettings'
import { useSkillStore } from '../../stores/skillStore'
import { appAlert, appConfirm } from '../../lib/appDialog'
import { PluginsTab } from './PluginsTab'
import { AgentsTab } from './AgentsTab'
import { ComputerUseTab } from './ComputerUseTab'
import { BrowserUseTab } from './BrowserUseTab'
import { McpTab } from './McpTab'
import { MemoryTab } from './MemoryTab'
import { StorageTab } from './StorageTab'
import { VoiceInputSettings } from './VoiceInputSettings'
import { SessionSettingsExtras } from './SessionSettingsExtras'
import { MobileConnectTab } from './MobileConnectTab'
import { ImAdaptersTab } from './ImAdaptersTab'
import { TerminalCliTab } from './TerminalCliTab'
import { DiagnosticsTab } from './DiagnosticsTab'
import { SecurityPermissionsTab } from './SecurityPermissionsTab'
import { AboutTab } from './AboutTab'
import { MarkdownContent } from '../chat/MarkdownContent'
import { ProviderIcon } from '../../components/BrandIcon'

const SKILL_SOURCE_LABEL: Record<string, string> = {
  'mutark-user': 'Mutark · 用户',
  'mutark-project': 'Mutark · 项目',
  'claude-user': 'Claude · 用户',
  'agents-user': 'Agents · 用户',
  'claude-project': 'Claude · 项目',
  'agents-project': 'Agents · 项目',
  plugin: '插件',
}
import {
  IconShield,
  IconBolt,
  IconPlay,
  IconBan,
  IconPick,
  IconChip,
  IconChat,
  IconSkill,
  IconTag,
  IconMinimize,
  IconPower,
  IconMonitor,
  IconGlobe,
  IconPlug,
  IconServer,
  IconMic,
  IconUsers,
  IconBookmark,
  IconSmartphone,
  IconTerminal,
  IconHeartPulse,
  IconInfo,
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
  /** 外部请求直达的设置分区（如点击麦克风跳转语音输入） */
  requestedTab?: string | null
  onRequestedTabHandled?: () => void
}

export function SettingsDialog(props: SettingsDialogProps) {
  // 设置分区（左侧可拖动 tab 条）
  const ALL_TABS = [
    { key: 'provider', label: '模型与供应商', icon: <IconChip size={15} /> },
    { key: 'security', label: '安全与权限', icon: <IconShield size={15} /> },
    { key: 'terminal', label: '终端与 CLI', icon: <IconTerminal size={15} /> },
    { key: 'mobile', label: '手机连接', icon: <IconSmartphone size={15} /> },
    { key: 'im', label: 'IM 接入', icon: <IconChat size={15} /> },
    { key: 'skills', label: '技能', icon: <IconSkill size={15} /> },
    { key: 'memory', label: '记忆', icon: <IconBookmark size={15} /> },
    { key: 'plugins', label: '插件', icon: <IconPlug size={15} /> },
    { key: 'mcp', label: 'MCP', icon: <IconServer size={15} /> },
    { key: 'voice', label: '语音输入', icon: <IconMic size={15} /> },
    { key: 'storage', label: '存储路径', icon: <IconBookmark size={15} /> },
    { key: 'browser', label: '浏览器操控', icon: <IconGlobe size={15} /> },
    { key: 'computer', label: '操作电脑', icon: <IconMonitor size={15} /> },
    { key: 'agents', label: 'Agents', icon: <IconUsers size={15} /> },
    { key: 'diagnostics', label: '诊断', icon: <IconHeartPulse size={15} /> },
    { key: 'session', label: '会话', icon: <IconChat size={15} /> },
    { key: 'about', label: '关于', icon: <IconInfo size={15} /> },
  ]
  type TabKey = (typeof ALL_TABS)[number]['key']
  const [activeTab, setActiveTab] = useState<TabKey>('provider')
  useEffect(() => {
    if (props.requestedTab && ALL_TABS.some(t => t.key === props.requestedTab)) {
      setActiveTab(props.requestedTab as TabKey)
      props.onRequestedTabHandled?.()
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [props.requestedTab])
  const [tabOrder, setTabOrder] = useState<TabKey[]>(() => {
    try {
      const raw = localStorage.getItem('mutark.settings.tabs')
      const saved = raw ? (JSON.parse(raw) as TabKey[]) : null
      if (saved) {
        // 过滤掉已不存在的 key，并把新增的 tab 追加到末尾（保留用户已排序顺序）
        const known = new Set(ALL_TABS.map(t => t.key))
        const filtered = saved.filter(k => known.has(k)) as TabKey[]
        for (const t of ALL_TABS) if (!filtered.includes(t.key)) filtered.push(t.key)
        if (filtered.length > 0) return filtered
      }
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
  /** 编辑面板：从当前卡片的 Base URL 拉取的模型列表 + 拉取状态 */
  const [editorModels, setEditorModels] = useState<string[]>([])
  const [editorProbe, setEditorProbe] = useState<{ ok: boolean; text: string } | null>(null)
  const [fetchingModels, setFetchingModels] = useState(false)
  /** 自绘模型下拉（原生 datalist 会按当前输入过滤，只剩一个候选，故弃用） */
  const [modelMenuOpen, setModelMenuOpen] = useState(false)
  const modelWrapRef = useRef<HTMLDivElement | null>(null)
  useEffect(() => {
    // 切换编辑目标时清空上一次的模型列表与提示
    setEditorModels([])
    setEditorProbe(null)
    setModelMenuOpen(false)
  }, [editId])
  useEffect(() => {
    if (!modelMenuOpen) return
    const onDown = (e: MouseEvent) => {
      if (modelWrapRef.current && !modelWrapRef.current.contains(e.target as Node)) setModelMenuOpen(false)
    }
    document.addEventListener('mousedown', onDown)
    return () => document.removeEventListener('mousedown', onDown)
  }, [modelMenuOpen])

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
                      <ProviderIcon
                        providerId={prov.providerId}
                        name={prov.name}
                        baseURL={prov.baseURL}
                        size={18}
                        className="provider-brand-icon"
                      />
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
                        options={(props.presets.length === 0 ? [{ id: 'anthropic', name: 'Claude 官方', baseURL: '' }] : props.presets).map(
                          x => ({
                            value: x.id,
                            label: x.name,
                            icon: <ProviderIcon providerId={x.id} name={x.name} baseURL={x.baseURL} size={16} />,
                          }),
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

                    <div className="settings-field">
                      <span>协议格式</span>
                      <RichSelect
                        fullWidth
                        direction="down"
                        value={ed.apiFormat}
                        triggerLabel={ed.apiFormat === 'openai-compat' ? 'OpenAI Chat 兼容' : 'Anthropic Messages'}
                        options={[
                          { value: 'anthropic', label: 'Anthropic Messages（/v1/messages）' },
                          { value: 'openai-compat', label: 'OpenAI Chat 兼容（/v1/chat/completions）' },
                        ]}
                        onChange={v => props.updateProvider(ed.id, { apiFormat: v as 'anthropic' | 'openai-compat' })}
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

                    <div className="settings-field">
                      <span>模型</span>
                      <div className="model-combo">
                        <div className="model-input-wrap" ref={modelWrapRef}>
                          <input
                            value={ed.defaultModel}
                            onChange={e => props.updateProvider(ed.id, { defaultModel: e.target.value })}
                            onFocus={() => editorModels.length > 0 && setModelMenuOpen(true)}
                            placeholder="如 deepseek-chat"
                          />
                          {editorModels.length > 0 && (
                            <button
                              type="button"
                              className="model-caret"
                              title="选择已获取的模型"
                              onClick={() => setModelMenuOpen(v => !v)}
                            >
                              ▾
                            </button>
                          )}
                          {modelMenuOpen && editorModels.length > 0 && (
                            <div className="model-menu" role="listbox">
                              {editorModels.map(m => (
                                <button
                                  key={m}
                                  type="button"
                                  role="option"
                                  aria-selected={m === ed.defaultModel}
                                  className={`model-menu-item ${m === ed.defaultModel ? 'active' : ''}`}
                                  onMouseDown={e => {
                                    e.preventDefault()
                                    props.updateProvider(ed.id, { defaultModel: m })
                                    setModelMenuOpen(false)
                                  }}
                                >
                                  {m}
                                </button>
                              ))}
                            </div>
                          )}
                        </div>
                        <button
                          className="settings-icon-btn"
                          title="从 Base URL 获取模型列表"
                          disabled={fetchingModels || !props.baseUrl}
                          onClick={async () => {
                            setFetchingModels(true)
                            setEditorProbe(null)
                            try {
                              const r = await fetchModels(props.baseUrl, {
                                apiFormat: ed.apiFormat,
                                baseURL: ed.baseURL?.trim() || undefined,
                                apiKey: ed.apiKey,
                                model: ed.defaultModel || undefined,
                              })
                              if (r.ok && r.models.length > 0) {
                                setEditorModels(r.models)
                                setEditorProbe({ ok: true, text: `获取到 ${r.models.length} 个模型（点击输入框下拉选择）` })
                                // 持久化模型清单（输入栏按供应商分组展示用）；当前模型不在列表里时自动切到第一个
                                props.updateProvider(ed.id, {
                                  models: r.models,
                                  ...(r.models.includes(ed.defaultModel) ? {} : { defaultModel: r.models[0]! }),
                                })
                              } else {
                                const preset = props.presets.find(p => p.id === ed.providerId)
                                if (preset?.suggestedModels?.length) {
                                  setEditorModels(preset.suggestedModels)
                                  setEditorProbe({
                                    ok: false,
                                    text: `该端点不支持模型列表，已用预设候选（${preset.suggestedModels.length} 个）`,
                                  })
                                  props.updateProvider(ed.id, { models: preset.suggestedModels })
                                } else {
                                  setEditorProbe({ ok: false, text: r.error || '未获取到模型' })
                                }
                              }
                            } catch (e) {
                              setEditorProbe({ ok: false, text: (e as Error).message })
                            } finally {
                              setFetchingModels(false)
                            }
                          }}
                        >
                          {fetchingModels ? '获取中…' : '⇣ 获取模型'}
                        </button>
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
                      {editorProbe && (
                        <div className={`settings-probe ${editorProbe.ok ? 'ok' : 'err'}`} style={{ marginTop: 6 }}>
                          {editorProbe.ok ? '✓' : '✗'} {editorProbe.text}
                        </div>
                      )}
                    </div>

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

          {activeTab === 'security' && <SecurityPermissionsTab baseUrl={props.baseUrl} />}

          {activeTab === 'terminal' && <TerminalCliTab cwd={props.cwd} />}

          {activeTab === 'mobile' && (
            <MobileConnectTab baseUrl={props.baseUrl} onOpenNetworkSettings={() => setActiveTab('session')} />
          )}

          {activeTab === 'im' && (
            <ImAdaptersTab baseUrl={props.baseUrl} defaultCwd={props.cwd} />
          )}

          {activeTab === 'skills' && <SkillsTab baseUrl={props.baseUrl} cwd={props.cwd} />}

          {activeTab === 'memory' && <MemoryTab baseUrl={props.baseUrl} cwd={props.cwd} />}

          {activeTab === 'plugins' && <PluginsTab baseUrl={props.baseUrl} />}

          {activeTab === 'mcp' && <McpTab baseUrl={props.baseUrl} />}

          {activeTab === 'voice' && <VoiceInputSettings baseUrl={props.baseUrl} />}

          {activeTab === 'storage' && <StorageTab baseUrl={props.baseUrl} />}

          {activeTab === 'browser' && <BrowserUseTab baseUrl={props.baseUrl} />}

          {activeTab === 'computer' && <ComputerUseTab baseUrl={props.baseUrl} />}

          {activeTab === 'agents' && (
            <AgentsTab baseUrl={props.baseUrl} modelOptions={props.modelOptions} providers={props.providers} />
          )}

          {activeTab === 'diagnostics' && <DiagnosticsTab baseUrl={props.baseUrl} cwd={props.cwd} />}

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
            <SessionSettingsExtras baseUrl={props.baseUrl} />
          </section>
          )}

          {activeTab === 'about' && <AboutTab />}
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

/** 设置 → 技能：列出本机技能，支持查看详情与启用/禁用 */
function SkillsTab({ baseUrl, cwd }: { baseUrl: string; cwd: string }) {
  const skills = useSkillStore(s => s.skills)
  const loading = useSkillStore(s => s.loading)
  const error = useSkillStore(s => s.error)
  const load = useSkillStore(s => s.load)
  const reload = useSkillStore(s => s.reload)
  const toggle = useSkillStore(s => s.toggle)
  const remove = useSkillStore(s => s.remove)
  const [detail, setDetail] = useState<{ name: string; body: string } | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [query, setQuery] = useState('')

  useEffect(() => {
    void load(baseUrl, cwd)
  }, [baseUrl, cwd, load])

  const openDetail = async (name: string) => {
    if (detail?.name === name) {
      setDetail(null)
      return
    }
    try {
      const d = await fetchSkillDetail(baseUrl, cwd, name)
      setDetail({ name, body: d.body })
    } catch (e) {
      appAlert((e as Error).message)
    }
  }

  const doToggle = async (name: string, enabled: boolean) => {
    setBusy(name)
    try {
      await toggle(name, enabled)
    } catch (e) {
      appAlert((e as Error).message)
    } finally {
      setBusy(null)
    }
  }

  const doDelete = async (s: (typeof skills)[number]) => {
    const targetHint = s.dir ? `\n\n将永久删除以下文件夹及其中的所有文件（无法恢复）：\n${s.dir}` : '\n\n将永久删除对应的技能文件夹与文件（无法恢复）。'
    if (!(await appConfirm(`确定删除技能「${s.name}」吗？${targetHint}`, { title: '删除技能', confirmText: '删除', danger: true }))) return
    setBusy(s.name)
    try {
      await remove(s.name)
      if (detail?.name === s.name) setDetail(null)
    } catch (e) {
      appAlert((e as Error).message)
    } finally {
      setBusy(null)
    }
  }

  const sourceLabel = (s: string) => SKILL_SOURCE_LABEL[s] ?? s
  // 作用范围：用户级(全局) / 项目级 / 插件
  const scopeOf = (src: string): 'user' | 'project' | 'plugin' => {
    if (src.includes('project')) return 'project'
    if (src.includes('plugin')) return 'plugin'
    return 'user'
  }

  const q = query.trim().toLowerCase()
  const filtered = q
    ? skills.filter(
        s =>
          s.name.toLowerCase().includes(q) ||
          (s.description || '').toLowerCase().includes(q) ||
          (s.whenToUse || '').toLowerCase().includes(q) ||
          sourceLabel(s.source).toLowerCase().includes(q),
      )
    : skills

  const totalTokens = skills.reduce((n, s) => n + s.estTokens, 0)
  const sourceTypes = new Set(skills.map(s => s.source)).size

  const groups: Array<{ key: 'user' | 'project' | 'plugin'; title: string; icon: string }> = [
    { key: 'user', title: '用户级（全局生效）', icon: '👤' },
    { key: 'project', title: '项目级（项目生效）', icon: '📁' },
    { key: 'plugin', title: '插件', icon: '🧩' },
  ]

  const renderCard = (s: (typeof skills)[number]) => {
    const isOpen = detail?.name === s.name
    return (
      <div key={s.name}>
        <div className={`skill-row ${s.enabled ? '' : 'disabled'}`}>
          <span className={`skill-dot ${s.enabled ? 'on' : ''}`} title={s.enabled ? '已启用' : '已禁用'} />
          <div className="skill-row-main" onClick={() => void openDetail(s.name)}>
            <div className="skill-row-head">
              <span className="skill-name">{s.name}</span>
              {s.version && <span className="skill-version">v{s.version}</span>}
              {s.userInvocable && <code className="skill-slash">/{s.name}</code>}
              <span className="skill-source-tag">{sourceLabel(s.source)}</span>
            </div>
            <div className="skill-desc">{s.whenToUse || s.description || '（无描述）'}</div>
            <div className="skill-sub">
              <span>≈ {s.estTokens} tokens</span>
              {s.shadowedBy && <span> · 同名被 {sourceLabel(s.shadowedBy)} 覆盖</span>}
              {!s.enabled && <span> · 已禁用：不注入模型、不可 / 触发</span>}
            </div>
          </div>
          <div className="skill-row-actions">
            <label className="skill-toggle" title={s.enabled ? '禁用' : '启用'}>
              <input
                type="checkbox"
                checked={s.enabled}
                disabled={busy === s.name}
                onChange={e => void doToggle(s.name, e.target.checked)}
              />
              <span className="skill-toggle-track"><span className="skill-toggle-thumb" /></span>
            </label>
            <button className="skill-act" onClick={() => void openDetail(s.name)}>
              {isOpen ? '收起' : '详情'}
            </button>
            <button
              className="skill-act danger"
              disabled={busy === s.name}
              onClick={() => void doDelete(s)}
              title={s.dir ? `删除文件夹：${s.dir}` : '删除技能文件夹及文件'}
            >
              删除
            </button>
          </div>
        </div>
        {isOpen && detail && (
          <div className="skill-body skill-body-md">
            {detail.body ? <MarkdownContent content={detail.body} /> : '（空）'}
          </div>
        )}
      </div>
    )
  }

  return (
    <section className="settings-section skill-section">
      <div className="skill-header">
        <div>
          <h3>技能</h3>
          <p className="provider-desc">
            技能扩展模型能力。默认扫描 Mutark 独立技能目录（默认 ~/.mutark/skills，可在设置中自定义）、项目 .mutark/skills 与插件自带技能；如需加载 ~/.claude/skills、~/.agents/skills，需在设置中显式开启外部技能扫描。
          </p>
        </div>
        <button className="settings-btn" onClick={() => void reload()} disabled={loading}>
          {loading ? '…' : '↻ 刷新'}
        </button>
      </div>

      {/* 搜索框 */}
      <div className="skill-search">
        <span className="skill-search-icon">🔍</span>
        <input
          value={query}
          onChange={e => setQuery(e.target.value)}
          placeholder="搜索技能名称、描述或来源…"
          spellCheck={false}
        />
      </div>

      {/* 统计卡 */}
      <div className="skill-stats">
        <div className="skill-stat">
          <div className="skill-stat-label">技能总数</div>
          <div className="skill-stat-value">{skills.length}</div>
        </div>
        <div className="skill-stat">
          <div className="skill-stat-label">来源类型</div>
          <div className="skill-stat-value">{sourceTypes}</div>
        </div>
        <div className="skill-stat">
          <div className="skill-stat-label">预估 tokens</div>
          <div className="skill-stat-value">约 {totalTokens}</div>
        </div>
      </div>

      {error && <div className="settings-probe err">✗ {error}</div>}

      {!loading && skills.length === 0 && (
        <div className="settings-empty">
          未发现技能。在 ~/.mutark/skills/&lt;名称&gt;/SKILL.md 放置技能即可。
        </div>
      )}

      {/* 按作用范围分组 */}
      {groups.map(g => {
        const items = filtered.filter(s => scopeOf(s.source) === g.key)
        if (items.length === 0) return null
        const tokens = items.reduce((n, s) => n + s.estTokens, 0)
        return (
          <div key={g.key} className="skill-group">
            <div className="skill-group-head">
              <span className="skill-group-title">
                <span className="skill-group-icon">{g.icon}</span>
                {g.title} <span className="skill-group-count">{items.length}</span>
              </span>
              <span className="skill-group-tokens">约 {tokens}</span>
            </div>
            <div className="skill-list">{items.map(renderCard)}</div>
          </div>
        )
      })}
      {filtered.length === 0 && skills.length > 0 && (
        <div className="settings-empty">没有匹配「{query}」的技能</div>
      )}
    </section>
  )
}
