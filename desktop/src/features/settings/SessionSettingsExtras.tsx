/**
 * 设置 → 会话 扩展项：网络代理 / AI 请求超时 / WebSearch 搜索引擎与 API Key
 */

import { useEffect, useState } from 'react'
import {
  fetchRuntimeSettings,
  saveRuntimeSettingsApi,
  type RuntimeProxyMode,
  type RuntimeSettingsSnapshot,
  type RuntimeWebSearchMode,
} from '../../api/client'
import { RichSelect } from '../chat/RichSelect'

const PROXY_LABELS: Record<RuntimeProxyMode, string> = {
  direct: '直连（不使用代理）',
  system: '跟随系统代理',
  manual: '手动代理',
}

const SEARCH_LABELS: Record<RuntimeWebSearchMode, string> = {
  auto: '自动（优先模型自带搜索 → 已配 Key → 免费搜索）',
  anthropic: '优先模型自带搜索（Claude / GLM / Kimi / OpenAI / DeepSeek）',
  tavily: 'Tavily API',
  brave: 'Brave Search API',
  deepseek: 'DeepSeek Search API',
  duckduckgo: '仅 DuckDuckGo（免费无需 Key）',
  disabled: '禁用 WebSearch',
}

export function SessionSettingsExtras({ baseUrl }: { baseUrl: string }) {
  const [snap, setSnap] = useState<RuntimeSettingsSnapshot | null>(null)
  const [proxyMode, setProxyMode] = useState<RuntimeProxyMode>('system')
  const [proxyUrl, setProxyUrl] = useState('')
  const [requestTimeoutSec, setRequestTimeoutSec] = useState('120')
  const [searchMode, setSearchMode] = useState<RuntimeWebSearchMode>('auto')
  const [tavilyKey, setTavilyKey] = useState('')
  const [braveKey, setBraveKey] = useState('')
  const [deepseekKey, setDeepseekKey] = useState('')
  const [saving, setSaving] = useState(false)
  const [notice, setNotice] = useState<{ ok: boolean; text: string } | null>(null)

  useEffect(() => {
    if (!baseUrl) return
    let alive = true
    fetchRuntimeSettings(baseUrl)
      .then(data => {
        if (!alive) return
        setSnap(data)
        setProxyMode(data.proxyMode)
        setProxyUrl(data.proxyUrl)
        setRequestTimeoutSec(String(data.requestTimeoutSec))
        setSearchMode(data.webSearch.mode)
      })
      .catch(err => {
        if (alive) setNotice({ ok: false, text: err instanceof Error ? err.message : '读取失败' })
      })
    return () => {
      alive = false
    }
  }, [baseUrl])

  const save = async () => {
    if (!baseUrl) return
    setSaving(true)
    setNotice(null)
    try {
      const parsedTimeout = Number(requestTimeoutSec)
      const webSearchPatch: {
        mode: RuntimeWebSearchMode
        tavilyApiKey?: string
        braveApiKey?: string
        deepseekApiKey?: string
      } = { mode: searchMode }
      if (tavilyKey.trim()) webSearchPatch.tavilyApiKey = tavilyKey.trim()
      if (braveKey.trim()) webSearchPatch.braveApiKey = braveKey.trim()
      if (deepseekKey.trim()) webSearchPatch.deepseekApiKey = deepseekKey.trim()

      const updated = await saveRuntimeSettingsApi(baseUrl, {
        proxyMode,
        proxyUrl: proxyUrl.trim(),
        requestTimeoutSec: Number.isFinite(parsedTimeout) ? parsedTimeout : 120,
        webSearch: webSearchPatch,
      })
      setSnap(updated)
      setRequestTimeoutSec(String(updated.requestTimeoutSec))
      setTavilyKey('')
      setBraveKey('')
      setDeepseekKey('')
      setNotice({ ok: true, text: '已保存并立即生效' })
    } catch (err) {
      setNotice({ ok: false, text: err instanceof Error ? err.message : '保存失败' })
    } finally {
      setSaving(false)
    }
  }

  return (
    <>
      <div className="settings-field">
        <span>网络代理</span>
        <RichSelect
          fullWidth
          direction="down"
          value={proxyMode}
          onChange={v => setProxyMode(v as RuntimeProxyMode)}
          triggerLabel={PROXY_LABELS[proxyMode]}
          options={[
            { value: 'system', label: '跟随系统代理', description: '自动读取 Windows 系统代理及 HTTP_PROXY / HTTPS_PROXY' },
            { value: 'direct', label: '直连（不使用代理）', description: '清空代理环境变量，直连目标服务' },
            { value: 'manual', label: '手动代理', description: '自定义代理地址，如 http://127.0.0.1:7890' },
          ]}
        />
        {proxyMode === 'system' && (
          <small className="provider-desc">
            {snap?.detectedSystemProxy
              ? `已自动探测到系统代理：${snap.detectedSystemProxy}`
              : '当前未探测到系统代理（将直连网络；若使用 Clash/v2rayN 请开启系统代理或改用手动代理）'}
          </small>
        )}
      </div>

      {proxyMode === 'manual' && (
        <label className="settings-field">
          <span>代理地址</span>
          <input
            className="settings-input"
            value={proxyUrl}
            onChange={e => setProxyUrl(e.target.value)}
            placeholder="http://127.0.0.1:7890 或 socks5://127.0.0.1:1080"
          />
        </label>
      )}

      <label className="settings-field">
        <span>AI 请求超时（秒）</span>
        <input
          className="settings-input"
          type="number"
          min={15}
          max={600}
          value={requestTimeoutSec}
          onChange={e => setRequestTimeoutSec(e.target.value)}
          placeholder="120"
        />
        <small className="provider-desc">范围 15–600 秒，默认 120 秒。作用于模型流式请求。</small>
      </label>

      <div className="settings-field">
        <span>WebSearch 搜索引擎</span>
        <RichSelect
          fullWidth
          direction="down"
          value={searchMode}
          onChange={v => setSearchMode(v as RuntimeWebSearchMode)}
          triggerLabel={SEARCH_LABELS[searchMode]}
          options={[
            { value: 'auto', label: '自动（推荐）', description: '优先调用当前模型自带搜索（Claude / GLM / Kimi / DeepSeek / OpenAI / Qwen / Gemini），不支持时降级到已配 Key 或 DuckDuckGo / Bing' },
            { value: 'anthropic', label: '优先模型自带搜索', description: '优先使用当前会话模型的原生联网搜索，失败时附原因并自动降级' },
            { value: 'tavily', label: 'Tavily API', description: '使用下方 Tavily API Key' },
            { value: 'brave', label: 'Brave Search API', description: '使用下方 Brave Search API Key' },
            { value: 'deepseek', label: 'DeepSeek Search API', description: '使用下方 DeepSeek API Key（留空时自动复用当前 DeepSeek 供应商 Key）' },
            { value: 'duckduckgo', label: '仅 DuckDuckGo', description: '免费使用 DuckDuckGo HTML 搜索，无需 API Key' },
            { value: 'disabled', label: '禁用 WebSearch', description: '禁用网络搜索工具' },
          ]}
        />
      </div>

      <label className="settings-field">
        <span>Tavily API Key {snap?.webSearch.hasTavilyApiKey ? '（已配置）' : ''}</span>
        <input
          className="settings-input"
          type="password"
          value={tavilyKey}
          onChange={e => setTavilyKey(e.target.value)}
          placeholder={snap?.webSearch.hasTavilyApiKey ? '留空保持不变，输入新值可覆盖' : 'tvly-...'}
        />
      </label>

      <label className="settings-field">
        <span>Brave Search API Key {snap?.webSearch.hasBraveApiKey ? '（已配置）' : ''}</span>
        <input
          className="settings-input"
          type="password"
          value={braveKey}
          onChange={e => setBraveKey(e.target.value)}
          placeholder={snap?.webSearch.hasBraveApiKey ? '留空保持不变，输入新值可覆盖' : 'BSA...'}
        />
      </label>

      <label className="settings-field">
        <span>DeepSeek Search API Key {snap?.webSearch.hasDeepSeekApiKey ? '（已配置）' : ''}</span>
        <input
          className="settings-input"
          type="password"
          value={deepseekKey}
          onChange={e => setDeepseekKey(e.target.value)}
          placeholder={snap?.webSearch.hasDeepSeekApiKey ? '留空保持不变，输入新值可覆盖' : 'sk-...'}
        />
      </label>

      {notice && (
        <div
          className="settings-note"
          style={{ color: notice.ok ? 'var(--success, #16a34a)' : 'var(--danger, #dc2626)', marginTop: 6 }}
        >
          {notice.text}
        </div>
      )}

      <div style={{ display: 'flex', gap: 8, marginTop: 10 }}>
        <button type="button" className="settings-btn primary" onClick={() => void save()} disabled={saving || !baseUrl}>
          {saving ? '保存中…' : '保存并生效'}
        </button>
      </div>
    </>
  )
}
