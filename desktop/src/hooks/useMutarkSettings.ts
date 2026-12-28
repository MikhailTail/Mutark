/**
 * useMutarkSettings —— 供应商配置、上下文窗口、权限策略持久化与模型探测
 *
 * 从 App.tsx 抽离，降低主视图组件复杂度。
 */

import { useEffect, useMemo, useRef, useState } from 'react'
import {
  fetchModels,
  fetchPresets,
  testProvider,
  type ProviderInput,
  type ProviderPreset,
} from '../api/client'
import { fetchPublicProvidersApi, syncProvidersCatalogApi } from '../api/mobileConnect'

const SETTINGS_KEY = 'mutark.settings.v1'
const PROVIDERS_KEY = 'mutark.providers.v1'

export interface SavedSettings {
  provider?: ProviderInput
  baseURL?: string
  cwd?: string
  presetId?: string
  permissionMode?: string
  contextWindow?: number | null
}

/** 已保存的供应商配置（多 provider 卡片列表中的一项） */
export interface SavedProvider {
  id: string
  /** 显示名 */
  name: string
  providerId: string
  apiFormat: 'anthropic' | 'openai-compat'
  apiKey: string
  baseURL?: string
  defaultModel: string
  /** 已知模型清单（设置页「获取模型」成功后持久化，输入栏按供应商分组展示） */
  models?: string[]
  contextWindow?: number
}

interface ProvidersStore {
  providers: SavedProvider[]
  defaultId: string | null
}

// 已移除硬编码已知表：上下文窗口一律自动探测（/models 的 context_length），探测不到用预设/兜底。

export function loadProvidersStore(fallback?: ProviderInput): ProvidersStore {
  try {
    const raw = localStorage.getItem(PROVIDERS_KEY)
    if (raw) {
      const parsed = JSON.parse(raw) as ProvidersStore
      if (Array.isArray(parsed.providers)) return { providers: parsed.providers, defaultId: parsed.defaultId ?? null }
    }
  } catch {
    /* ignore */
  }
  // 迁移：把旧的单 provider 变成列表里第一项
  if (fallback && (fallback.apiKey || fallback.defaultModel)) {
    const p: SavedProvider = {
      id: 'default',
      name: fallback.providerId || '默认供应商',
      providerId: fallback.providerId,
      apiFormat: fallback.apiFormat,
      apiKey: fallback.apiKey,
      baseURL: fallback.baseURL,
      defaultModel: fallback.defaultModel,
      contextWindow: fallback.contextWindow,
    }
    return { providers: [p], defaultId: p.id }
  }
  return { providers: [], defaultId: null }
}

export function loadSavedSettings(): SavedSettings {
  try {
    const raw = localStorage.getItem(SETTINGS_KEY)
    return raw ? (JSON.parse(raw) as SavedSettings) : {}
  } catch {
    return {}
  }
}

export function useMutarkSettings(baseUrl: string) {
  const [initial] = useState(() => loadSavedSettings())
  const [providersStore, setProvidersStore] = useState<ProvidersStore>(() =>
    loadProvidersStore(initial.provider),
  )
  // 会话使用的 provider：优先取多 provider 列表里的默认项（含其 apiKey/模型），
  // 否则回退旧 settings 的 provider，最后兜底空配置。
  const [provider, setProvider] = useState<ProviderInput>(() => {
    const store = loadProvidersStore(initial.provider)
    const def = store.providers.find(p => p.id === store.defaultId) ?? store.providers[0]
    if (def) {
      return {
        providerId: def.providerId,
        apiFormat: def.apiFormat,
        apiKey: def.apiKey,
        baseURL: def.baseURL,
        defaultModel: def.defaultModel,
        ...(def.contextWindow ? { contextWindow: def.contextWindow } : {}),
      }
    }
    return (
      initial.provider ?? {
        providerId: 'anthropic',
        apiFormat: 'anthropic',
        apiKey: '',
        defaultModel: 'claude-sonnet-4-20250514',
      }
    )
  })
  const [baseURL, setProviderBaseURL] = useState(initial.baseURL ?? '')
  const [cwd, setCwd] = useState(initial.cwd ?? '.')
  const [permissionMode, setPermissionMode] = useState(initial.permissionMode ?? 'default')
  const [contextWindow, setContextWindow] = useState<number | null>(initial.contextWindow ?? null)
  const [modelContextWindows, setModelContextWindows] = useState<Record<string, number>>({})
  const [presets, setPresets] = useState<ProviderPreset[]>([])
  const [presetId, setPresetId] = useState(initial.presetId ?? 'anthropic')
  const [modelOptions, setModelOptions] = useState<string[]>([])
  const [busy, setBusy] = useState<'models' | 'test' | null>(null)
  const [probeMsg, setProbeMsg] = useState<{ ok: boolean; text: string } | null>(null)
  // Electron 环境使用主进程 safeStorage 加密保存 apiKey，绝不明文落盘在 localStorage
  const hasHostVault =
    typeof window !== 'undefined' &&
    typeof window.mutarkHost?.loadProviderSecrets === 'function' &&
    typeof window.mutarkHost?.saveProviderSecrets === 'function'
  const [vaultReady, setVaultReady] = useState(!hasHostVault)
  const [vaultEnabled, setVaultEnabled] = useState(false)

  useEffect(() => {
    if (!hasHostVault) return
    let cancelled = false
    void window.mutarkHost!.loadProviderSecrets!()
      .then(vault => {
        if (cancelled) return
        if (vault === null) {
          // 系统钥匙串不可用，退回本地存储
          setVaultEnabled(false)
          setVaultReady(true)
          return
        }
        setVaultEnabled(true)
        setProvidersStore(prev => {
          let changed = false
          const nextProviders = prev.providers.map(p => {
            if (!p.apiKey && vault[p.id]) {
              changed = true
              return { ...p, apiKey: vault[p.id]! }
            }
            return p
          })
          return changed ? { ...prev, providers: nextProviders } : prev
        })
        setProvider(prev => {
          if (prev.apiKey) return prev
          const defId = providersStore.defaultId ?? providersStore.providers[0]?.id
          const restored = (defId && vault[defId]) || vault.__active__
          return restored ? { ...prev, apiKey: restored } : prev
        })
        setVaultReady(true)
      })
      .catch(() => {
        if (!cancelled) {
          setVaultEnabled(false)
          setVaultReady(true)
        }
      })
    return () => {
      cancelled = true
    }
    // 仅挂载时加载一次系统加密存储
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // 自动探测当前默认模型的上下文窗口（填充真实值，失败则保留已知表/兜底）
  const autoProbed = useRef<Set<string>>(new Set())
  useEffect(() => {
    if (!baseUrl) return
    const model = provider.defaultModel
    if (!model || !provider.apiKey) return
    if (modelContextWindows[model]) return
    const sig = `${provider.apiFormat}|${baseURL || ''}|${model}`
    if (autoProbed.current.has(sig)) return
    autoProbed.current.add(sig)
    void fetchModels(baseUrl, {
      apiFormat: provider.apiFormat,
      baseURL: baseURL.trim() || undefined,
      apiKey: provider.apiKey,
      model,
    })
      .then(r => {
        if (r.ok && r.contextWindows && r.contextWindows[model]) {
          setModelContextWindows(prev => ({ ...prev, ...r.contextWindows }))
        }
      })
      .catch(() => {})
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [baseUrl, provider.defaultModel, provider.apiFormat, provider.apiKey])

  // 持久化 provider 列表（Electron safeStorage 可用时剥离 localStorage 中的明文 apiKey）
  useEffect(() => {
    if (!vaultReady) return
    try {
      const sanitized: ProvidersStore = vaultEnabled
        ? { ...providersStore, providers: providersStore.providers.map(p => ({ ...p, apiKey: '' })) }
        : providersStore
      localStorage.setItem(PROVIDERS_KEY, JSON.stringify(sanitized))
    } catch {
      /* ignore */
    }
    if (vaultEnabled && window.mutarkHost?.saveProviderSecrets) {
      const secrets: Record<string, string> = {}
      for (const p of providersStore.providers) {
        if (p.apiKey) secrets[p.id] = p.apiKey
      }
      if (provider.apiKey) secrets.__active__ = provider.apiKey
      void window.mutarkHost.saveProviderSecrets(secrets)
    }
    // 桌面端自动把供应商目录同步给本机 runtime（API Key 服务端加密保存，供手机端免密钥选模型与新建任务）
    if (baseUrl && window.mutarkHost) {
      void syncProvidersCatalogApi(baseUrl, {
        providers: providersStore.providers.map(p => ({ ...p, preserveApiKey: !p.apiKey })),
        defaultId: providersStore.defaultId,
      })
    }
  }, [baseUrl, providersStore, provider.apiKey, vaultReady, vaultEnabled])

  // 手机浏览器 / H5 模式：从服务端拉取脱敏后的供应商列表（不含 apiKey），支持新建任务与热切换模型
  useEffect(() => {
    if (!baseUrl || window.mutarkHost) return
    let cancelled = false
    void fetchPublicProvidersApi(baseUrl)
      .then(cat => {
        if (cancelled || !cat?.providers?.length) return
        const mapped: SavedProvider[] = cat.providers.map(p => ({
          id: p.id,
          name: p.name,
          providerId: p.providerId,
          apiFormat: p.apiFormat,
          apiKey: '',
          baseURL: p.baseURL,
          defaultModel: p.defaultModel,
          models: p.models,
          contextWindow: p.contextWindow,
        }))
        const def = mapped.find(p => p.id === cat.defaultId) ?? mapped[0]!
        setProvidersStore({ providers: mapped, defaultId: def.id })
        setProvider({
          providerId: def.providerId,
          apiFormat: def.apiFormat,
          apiKey: '',
          baseURL: def.baseURL,
          defaultModel: def.defaultModel,
          ...(def.contextWindow ? { contextWindow: def.contextWindow } : {}),
        })
        setProviderBaseURL(def.baseURL ?? '')
      })
      .catch(() => {})
    return () => {
      cancelled = true
    }
  }, [baseUrl])

  // 供应商卡片缺模型清单时，后台静默拉取一次（让输入栏「供应商 → 模型」分组自动完整）。
  // 每个卡片每次运行只尝试一次；失败不提示（可在设置页手动点「获取模型」重试）。
  const autoFetchedProviders = useRef<Set<string>>(new Set())
  useEffect(() => {
    if (!baseUrl) return
    for (const p of providersStore.providers) {
      if (p.models?.length || !p.apiKey) continue
      if (autoFetchedProviders.current.has(p.id)) continue
      autoFetchedProviders.current.add(p.id)
      void fetchModels(baseUrl, {
        apiFormat: p.apiFormat,
        baseURL: p.baseURL?.trim() || undefined,
        apiKey: p.apiKey,
        model: p.defaultModel || undefined,
      })
        .then(r => {
          if (!r.ok || r.models.length === 0) return
          setProvidersStore(s => ({
            ...s,
            providers: s.providers.map(x => (x.id === p.id ? { ...x, models: r.models } : x)),
          }))
        })
        .catch(() => {
          /* 静默失败 */
        })
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [baseUrl, providersStore.providers])

  // 编辑默认供应商（provider/baseURL 变更）时，同步回列表里该条目，保证持久化
  const syncedFromDefault = useRef<string | null>(null)
  useEffect(() => {
    const id = providersStore.defaultId
    if (!id) return
    // 若刚通过 setDefaultProvider 切换到该项，provider 即为该项快照，跳过回写
    if (syncedFromDefault.current !== id) {
      syncedFromDefault.current = id
      return
    }
    setProvidersStore(s => {
      const idx = s.providers.findIndex(x => x.id === id)
      if (idx < 0) return s
      const cur = s.providers[idx]!
      const next: SavedProvider = {
        ...cur,
        providerId: provider.providerId,
        apiFormat: provider.apiFormat,
        apiKey: provider.apiKey,
        baseURL: baseURL || undefined,
        defaultModel: provider.defaultModel,
        contextWindow: provider.contextWindow,
      }
      if (
        cur.providerId === next.providerId &&
        cur.apiFormat === next.apiFormat &&
        cur.apiKey === next.apiKey &&
        cur.baseURL === next.baseURL &&
        cur.defaultModel === next.defaultModel &&
        cur.contextWindow === next.contextWindow
      ) {
        return s
      }
      const providers = s.providers.slice()
      providers[idx] = next
      return { ...s, providers }
    })
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [provider, baseURL])

  // 同步镜像最新 providersStore，确保同一次点击内 addProvider + setDefaultProvider 不读到陈旧闭包
  const providersStoreRef = useRef<ProvidersStore>(providersStore)
  providersStoreRef.current = providersStore

  /** 某供应商 → 会话用的 ProviderInput */
  const toProviderInput = (p: SavedProvider): ProviderInput => ({
    providerId: p.providerId,
    apiFormat: p.apiFormat,
    apiKey: p.apiKey,
    baseURL: p.baseURL,
    defaultModel: p.defaultModel,
    ...(p.contextWindow ? { contextWindow: p.contextWindow } : {}),
  })

  /** 把某个供应商设为默认（新会话使用），并同步编辑态 */
  const setDefaultProvider = (id: string) => {
    const p = providersStoreRef.current.providers.find(x => x.id === id)
    if (!p) return
    const nextStore: ProvidersStore = { ...providersStoreRef.current, defaultId: id }
    providersStoreRef.current = nextStore
    syncedFromDefault.current = id
    setProvidersStore(nextStore)
    setProvider(toProviderInput(p))
    setProviderBaseURL(p.baseURL ?? '')
    setPresetId(p.providerId)
    setModelOptions(prev => (p.defaultModel && !prev.includes(p.defaultModel) ? [p.defaultModel, ...prev] : prev))
  }

  const addProvider = (p: Omit<SavedProvider, 'id'>) => {
    const id = `prov-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`
    const item: SavedProvider = { ...p, id }
    const cur = providersStoreRef.current
    const nextStore: ProvidersStore = {
      providers: [...cur.providers, item],
      defaultId: cur.defaultId ?? id,
    }
    providersStoreRef.current = nextStore
    setProvidersStore(nextStore)
    if (!cur.defaultId) {
      syncedFromDefault.current = id
      setProvider(toProviderInput(item))
      setProviderBaseURL(item.baseURL ?? '')
      setPresetId(item.providerId)
    }
    return id
  }

  const updateProvider = (id: string, patch: Partial<Omit<SavedProvider, 'id'>>) => {
    const cur = providersStoreRef.current
    const existing = cur.providers.find(x => x.id === id)
    if (!existing) return
    const merged: SavedProvider = { ...existing, ...patch }
    const nextStore: ProvidersStore = {
      ...cur,
      providers: cur.providers.map(x => (x.id === id ? merged : x)),
    }
    providersStoreRef.current = nextStore
    setProvidersStore(nextStore)
    // 若更新的是默认供应商，同步到会话编辑态
    if (cur.defaultId === id) {
      syncedFromDefault.current = id
      setProvider(toProviderInput(merged))
      if (patch.baseURL !== undefined) setProviderBaseURL(patch.baseURL)
    }
  }

  const deleteProvider = (id: string) => {
    const cur = providersStoreRef.current
    const providers = cur.providers.filter(x => x.id !== id)
    const wasDefault = cur.defaultId === id
    const defaultId = wasDefault ? (providers[0]?.id ?? null) : cur.defaultId
    const nextStore: ProvidersStore = { providers, defaultId }
    providersStoreRef.current = nextStore
    setProvidersStore(nextStore)
    if (wasDefault) {
      const fallback = providers[0]
      if (fallback) {
        syncedFromDefault.current = fallback.id
        setProvider(toProviderInput(fallback))
        setProviderBaseURL(fallback.baseURL ?? '')
        setPresetId(fallback.providerId)
      } else {
        syncedFromDefault.current = null
        setProvider({ providerId: 'anthropic', apiFormat: 'anthropic', apiKey: '', defaultModel: '' })
        setProviderBaseURL('')
        setPresetId('anthropic')
      }
    }
  }

  /** 拖拽排序：把 fromId 移到 toId 的位置 */
  const reorderProviders = (fromId: string, toId: string) => {
    if (fromId === toId) return
    setProvidersStore(s => {
      const from = s.providers.findIndex(x => x.id === fromId)
      const to = s.providers.findIndex(x => x.id === toId)
      if (from < 0 || to < 0) return s
      const providers = s.providers.slice()
      const [moved] = providers.splice(from, 1)
      providers.splice(to, 0, moved!)
      return { ...s, providers }
    })
  }

  useEffect(() => {
    if (!vaultReady) return
    try {
      const safeProvider: ProviderInput = vaultEnabled ? { ...provider, apiKey: '' } : provider
      localStorage.setItem(
        SETTINGS_KEY,
        JSON.stringify({ provider: safeProvider, baseURL, cwd, presetId, permissionMode, contextWindow } satisfies SavedSettings),
      )
    } catch {
      /* 隐私模式等场景忽略 */
    }
  }, [provider, baseURL, cwd, presetId, permissionMode, contextWindow, vaultReady, vaultEnabled])

  useEffect(() => {
    if (!baseUrl) return
    void fetchPresets(baseUrl)
      .then(setPresets)
      .catch(() => {
        /* runtime 未起时忽略 */
      })
  }, [baseUrl])

  const modelLimit = useMemo(() => {
    const byApi = modelContextWindows[provider.defaultModel]
    if (byApi) return byApi // 探测到的真实值优先
    const preset = presets.find(p => p.id === presetId)
    const fromPreset = preset?.modelContextWindows?.[provider.defaultModel] ?? preset?.contextWindow
    return fromPreset ?? 0 // 未探测到则 0（UI 显示“正在获取/未知”，随后自动探测填充）
  }, [modelContextWindows, provider.defaultModel, presets, presetId])

  const selectPreset = (id: string) => {
    setPresetId(id)
    const p = presets.find(x => x.id === id)
    if (!p) return
    setProviderBaseURL(p.baseURL)
    setProvider(prev => ({ ...prev, providerId: p.id, apiFormat: p.apiFormat }))
    setModelOptions(p.suggestedModels)
    setProbeMsg(null)
  }

  const probeBody = () => ({
    apiFormat: provider.apiFormat,
    baseURL: baseURL.trim() || undefined,
    apiKey: provider.apiKey,
    model: provider.defaultModel,
  })

  const doFetchModels = async () => {
    if (!baseUrl) return
    setBusy('models')
    setProbeMsg(null)
    try {
      const r = await fetchModels(baseUrl, probeBody())
      if (r.ok && r.models.length) {
        setModelOptions(r.models)
        if (r.contextWindows) setModelContextWindows(prev => ({ ...prev, ...r.contextWindows }))
        const withWin = r.contextWindows ? Object.keys(r.contextWindows).length : 0
        setProbeMsg({
          ok: true,
          text: `获取到 ${r.models.length} 个模型${withWin ? `（${withWin} 个含窗口信息）` : ''}`,
        })
      } else {
        const preset = presets.find(p => p.id === presetId)
        if (preset && preset.suggestedModels.length) {
          setModelOptions(preset.suggestedModels)
          setProbeMsg({
            ok: false,
            text: `该端点不支持模型列表，已用预设候选（${preset.suggestedModels.length} 个）`,
          })
        } else {
          setProbeMsg({ ok: false, text: r.error || '未获取到模型' })
        }
      }
    } catch (e) {
      setProbeMsg({ ok: false, text: (e as Error).message })
    } finally {
      setBusy(null)
    }
  }

  const doTestConnection = async () => {
    if (!baseUrl) return
    setBusy('test')
    setProbeMsg(null)
    try {
      const r = await testProvider(baseUrl, probeBody())
      setProbeMsg(
        r.ok
          ? { ok: true, text: `连通正常 · ${r.latencyMs}ms` }
          : { ok: false, text: r.error || '连通失败' },
      )
    } catch (e) {
      setProbeMsg({ ok: false, text: (e as Error).message })
    } finally {
      setBusy(null)
    }
  }

  /** 测试指定卡片（不改变当前编辑态），返回结果供卡片内展示 */
  const testProviderById = async (id: string): Promise<{ ok: boolean; text: string }> => {
    const prov = providersStore.providers.find(x => x.id === id)
    if (!baseUrl || !prov) return { ok: false, text: '无法测试' }
    try {
      const r = await testProvider(baseUrl, {
        apiFormat: prov.apiFormat,
        baseURL: prov.baseURL?.trim() || undefined,
        apiKey: prov.apiKey,
        model: prov.defaultModel,
      })
      return r.ok ? { ok: true, text: `连通 · ${r.latencyMs}ms` } : { ok: false, text: r.error || '连通失败' }
    } catch (e) {
      return { ok: false, text: (e as Error).message }
    }
  }

  return {
    initialSaved: initial,
    provider,
    setProvider,
    // 多 provider 列表
    providers: providersStore.providers,
    defaultProviderId: providersStore.defaultId,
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
  }
}
