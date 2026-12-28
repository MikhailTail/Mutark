/**
 * 原生模型搜索 & 多引擎回退实现 —— 供 WebSearchTool / WebFetchTool 调用
 *
 * 优先级（auto / anthropic 模式）：
 *   1. 当前会话模型自带搜索：
 *      - Anthropic / Claude：Messages API 原生 server tool `web_search_20250305`
 *      - 智谱 GLM：`/api/paas/v4/web_search`（复用当前智谱 API Key，优先 search_pro 回退 search_std）
 *      - Kimi / Moonshot：`/v1/chat/completions` 原生 `$web_search` builtin_function
 *      - DeepSeek：`/v1/tools/search`（自动复用当前 DeepSeek API Key）
 *      - Qwen / DashScope：Chat Completions `enable_search: true`
 *      - OpenRouter：Chat Completions `plugins: [{ id: 'web' }]`
 *      - Gemini：`generateContent` 原生 `google_search` grounding
 *      - OpenAI / OpenAI-compat：优先 Responses API `web_search_preview`，不支持时回退 Chat Completions `web_search_options`
 *   2. 独立配置的第三方搜索 API（Tavily / Brave / DeepSeek）
 *   3. 免费兜底搜索（DuckDuckGo HTML 解码真实 URL + 反爬检测 → Bing 搜索）
 */

import type { ProviderConfig } from '../proxy/provider.js'
import { resolveChatEndpoint } from '../proxy/urlUtils.js'

export interface SearchHit {
  title: string
  url: string
  snippet: string
}

export interface NativeSearchResult {
  providerLabel: string
  hits: SearchHit[]
  /** 模型原生搜索附带的综合摘要（如有） */
  summary?: string
}

export interface ActiveSessionModel {
  provider: ProviderConfig
  model: string
}

export type NativeSearchKind =
  | 'zhipu'
  | 'kimi'
  | 'deepseek'
  | 'qwen'
  | 'openrouter'
  | 'gemini'
  | 'anthropic'
  | 'openai'

const BROWSER_UA =
  'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'

/** 识别当前会话供应商/模型对应的原生搜索协议类型 */
export function detectNativeSearchKind(provider: ProviderConfig, model: string): NativeSearchKind {
  const pid = (provider.providerId || '').toLowerCase()
  const base = (provider.baseURL || '').toLowerCase()
  const m = (model || provider.defaultModel || '').toLowerCase()

  if (pid === 'zhipu' || base.includes('bigmodel.cn') || /^glm[-_.\d]/.test(m)) return 'zhipu'
  if (pid === 'kimi' || base.includes('moonshot.cn') || base.includes('moonshot.ai') || /^(kimi|moonshot)/.test(m)) {
    return 'kimi'
  }
  if (pid === 'deepseek' || base.includes('deepseek.com') || /^deepseek/.test(m)) return 'deepseek'
  if (base.includes('dashscope.aliyuncs.com') || base.includes('dashscope-intl.aliyuncs.com') || /^qwen/.test(m)) {
    return 'qwen'
  }
  if (base.includes('openrouter.ai')) return 'openrouter'
  if (base.includes('generativelanguage.googleapis.com')) return 'gemini'
  if (provider.apiFormat === 'anthropic') return 'anthropic'
  return 'openai'
}

/** 构造 Anthropic Messages API 端点（兼容省略或附带 /v1 的自定义 baseURL） */
function resolveAnthropicMessagesEndpoint(baseURL?: string): string {
  const base = (baseURL?.trim() || 'https://api.anthropic.com').replace(/\/+$/, '')
  if (/\/v1\/messages$/i.test(base)) return base
  if (/\/v1$/i.test(base)) return `${base}/messages`
  return `${base}/v1/messages`
}

/** 构造 OpenAI Responses API 端点 */
function resolveOpenAiResponsesEndpoint(baseURL?: string): string {
  const base = (baseURL?.trim() || 'https://api.openai.com/v1').replace(/\/+$/, '')
  if (/\/responses$/i.test(base)) return base
  if (/\/chat\/completions$/i.test(base)) return base.replace(/\/chat\/completions$/i, '/responses')
  if (/\/v1$/i.test(base)) return `${base}/responses`
  return `${base}/v1/responses`
}

function dedupeHits(hits: SearchHit[], limit: number): SearchHit[] {
  const seen = new Set<string>()
  const out: SearchHit[] = []
  for (const h of hits) {
    const url = h.url.trim()
    const title = h.title.trim() || url
    if (!url || !/^https?:\/\//i.test(url)) continue
    if (seen.has(url)) continue
    seen.add(url)
    out.push({ title, url, snippet: (h.snippet || '').trim().slice(0, 600) })
    if (out.length >= limit) break
  }
  return out
}

function decodeHtmlEntities(s: string): string {
  return s
    .replace(/&amp;/g, '&')
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&quot;/g, '"')
    .replace(/&apos;/g, "'")
    .replace(/&#39;/g, "'")
    .replace(/&nbsp;/g, ' ')
    .replace(/&#x([0-9a-f]+);/gi, (_, hex) => {
      const code = parseInt(hex, 16)
      return Number.isFinite(code) ? String.fromCodePoint(code) : _
    })
    .replace(/&#(\d+);/g, (_, n) => {
      const code = Number(n)
      return Number.isFinite(code) ? String.fromCodePoint(code) : _
    })
}

/** 解码 DuckDuckGo HTML 结果里的 //duckduckgo.com/l/?uddg=... 跳转链接为真实 URL */
export function decodeDdgUrl(rawUrl: string): string {
  const cleaned = decodeHtmlEntities(rawUrl).trim()
  if (!cleaned) return ''
  try {
    const normalized = cleaned.startsWith('//')
      ? `https:${cleaned}`
      : cleaned.startsWith('/')
        ? `https://duckduckgo.com${cleaned}`
        : cleaned
    const u = new URL(normalized)
    if (u.hostname.endsWith('duckduckgo.com') && u.pathname.startsWith('/l/')) {
      const uddg = u.searchParams.get('uddg')
      if (uddg && /^https?:\/\//i.test(uddg)) return uddg
    }
    return /^https?:\/\//i.test(u.href) ? u.href : ''
  } catch {
    return /^https?:\/\//i.test(cleaned) ? cleaned : ''
  }
}

/** 解码 Bing 搜索跳转链接（如 bing.com/ck/a?...&u=a1aHR0cHM6...）为真实 URL */
export function decodeBingUrl(rawUrl: string): string {
  const cleaned = decodeHtmlEntities(rawUrl).trim()
  if (!cleaned) return ''
  try {
    const u = new URL(cleaned)
    if (u.hostname.endsWith('bing.com') && u.pathname.startsWith('/ck/')) {
      const encoded = u.searchParams.get('u')
      if (encoded && encoded.startsWith('a1')) {
        const b64 = encoded.slice(2).replace(/-/g, '+').replace(/_/g, '/')
        const pad = b64.length % 4 === 0 ? '' : '='.repeat(4 - (b64.length % 4))
        const decoded = Buffer.from(b64 + pad, 'base64').toString('utf-8')
        if (/^https?:\/\//i.test(decoded)) return decoded
      }
    }
    return /^https?:\/\//i.test(u.href) ? u.href : ''
  } catch {
    return ''
  }
}

// ---------------------------------------------------------------------------
// 1. Anthropic 原生 web_search_20250305 & web_fetch_20250910
// ---------------------------------------------------------------------------

async function searchWithAnthropicNative(
  query: string,
  n: number,
  active: ActiveSessionModel,
  signal: AbortSignal,
): Promise<NativeSearchResult> {
  if (!active.provider.apiKey) throw new Error('未配置 Anthropic API Key')
  const endpoint = resolveAnthropicMessagesEndpoint(active.provider.baseURL)
  const resp = await fetch(endpoint, {
    method: 'POST',
    headers: {
      'content-type': 'application/json',
      'x-api-key': active.provider.apiKey,
      'anthropic-version': '2023-06-01',
    },
    body: JSON.stringify({
      model: active.model || active.provider.defaultModel,
      max_tokens: 1024,
      system:
        'You are a web search assistant. Always call the web_search tool for the user query, then summarize the key findings concisely with source citations.',
      tools: [
        {
          type: 'web_search_20250305',
          name: 'web_search',
          max_uses: Math.min(5, Math.max(1, Math.ceil(n / 3))),
        },
      ],
      messages: [{ role: 'user', content: query }],
    }),
    signal: AbortSignal.any([signal, AbortSignal.timeout(40_000)]),
  })
  if (!resp.ok) {
    const errText = await resp.text().catch(() => '')
    throw new Error(`HTTP ${resp.status}${errText ? `: ${errText.slice(0, 180)}` : ''}`)
  }
  const data = (await resp.json()) as {
    content?: Array<Record<string, unknown>>
  }
  const blocks = Array.isArray(data.content) ? data.content : []
  const hits: SearchHit[] = []
  const texts: string[] = []
  let sawSearchTool = false

  for (const b of blocks) {
    const type = String(b.type ?? '')
    if (type === 'server_tool_use' && b.name === 'web_search') {
      sawSearchTool = true
    } else if (type === 'web_search_tool_result') {
      sawSearchTool = true
      const items = Array.isArray(b.content) ? (b.content as Array<Record<string, unknown>>) : []
      for (const item of items) {
        if (item.type === 'web_search_result' && typeof item.url === 'string') {
          hits.push({
            title: typeof item.title === 'string' ? item.title : item.url,
            url: item.url,
            snippet: typeof item.page_age === 'string' ? `(${item.page_age})` : '',
          })
        } else if (item.type === 'web_search_tool_result_error') {
          throw new Error(`Anthropic 搜索错误: ${String(item.error_code ?? 'unknown')}`)
        }
      }
    } else if (type === 'text') {
      if (typeof b.text === 'string' && b.text.trim()) texts.push(b.text.trim())
      const citations = Array.isArray(b.citations) ? (b.citations as Array<Record<string, unknown>>) : []
      for (const c of citations) {
        if (typeof c.url === 'string') {
          sawSearchTool = true
          const existing = hits.find(h => h.url === c.url)
          const cited = typeof c.cited_text === 'string' ? c.cited_text.trim() : ''
          if (existing) {
            if (cited && (!existing.snippet || existing.snippet.startsWith('('))) {
              existing.snippet = cited
            }
          } else {
            hits.push({
              title: typeof c.title === 'string' ? c.title : c.url,
              url: c.url,
              snippet: cited,
            })
          }
        }
      }
    }
  }

  const deduped = dedupeHits(hits, n)
  if (!sawSearchTool && deduped.length === 0) {
    throw new Error('该 Anthropic 端点未执行 web_search_20250305（可能为不支持原生搜索的中转）')
  }
  return {
    providerLabel: `Anthropic 原生搜索 (${active.model || active.provider.defaultModel})`,
    hits: deduped,
    summary: texts.join('\n').trim() || undefined,
  }
}

/** Anthropic 服务端原生 web_fetch_20250910（作为直连被 403/反爬/JS 壳拦截时的原生兜底） */
export async function fetchWithAnthropicNativeWebFetch(
  url: string,
  active: ActiveSessionModel,
  maxChars: number,
  signal: AbortSignal,
): Promise<string | null> {
  if (detectNativeSearchKind(active.provider, active.model) !== 'anthropic') return null
  if (!active.provider.apiKey) return null
  const endpoint = resolveAnthropicMessagesEndpoint(active.provider.baseURL)
  const resp = await fetch(endpoint, {
    method: 'POST',
    headers: {
      'content-type': 'application/json',
      'x-api-key': active.provider.apiKey,
      'anthropic-version': '2023-06-01',
      'anthropic-beta': 'web-fetch-2025-09-10',
    },
    body: JSON.stringify({
      model: active.model || active.provider.defaultModel,
      max_tokens: 1024,
      tools: [
        {
          type: 'web_fetch_20250910',
          name: 'web_fetch',
          max_uses: 1,
          max_content_tokens: Math.min(25_000, Math.max(2000, Math.ceil(maxChars / 3))),
        },
      ],
      messages: [{ role: 'user', content: `Fetch the exact page content of ${url} using web_fetch.` }],
    }),
    signal: AbortSignal.any([signal, AbortSignal.timeout(35_000)]),
  })
  if (!resp.ok) return null
  const data = (await resp.json()) as { content?: Array<Record<string, unknown>> }
  const blocks = Array.isArray(data.content) ? data.content : []
  for (const b of blocks) {
    if (b.type === 'web_fetch_tool_result' && b.content && typeof b.content === 'object') {
      const inner = b.content as Record<string, unknown>
      if (inner.type === 'web_fetch_result' && inner.content && typeof inner.content === 'object') {
        const doc = inner.content as Record<string, unknown>
        const src = doc.source as Record<string, unknown> | undefined
        if (src && typeof src.data === 'string' && src.data.trim()) {
          const title = typeof doc.title === 'string' && doc.title ? `# ${doc.title}\n\n` : ''
          return `${title}${src.data}`.slice(0, maxChars)
        }
      }
    }
  }
  return null
}

// ---------------------------------------------------------------------------
// 2. 智谱 GLM 原生 Web Search (/api/paas/v4/web_search)
// ---------------------------------------------------------------------------

async function searchWithZhipuNative(
  query: string,
  n: number,
  active: ActiveSessionModel,
  signal: AbortSignal,
): Promise<NativeSearchResult> {
  if (!active.provider.apiKey) throw new Error('未配置智谱 API Key')
  let origin = 'https://open.bigmodel.cn'
  if (active.provider.baseURL) {
    try {
      origin = new URL(active.provider.baseURL).origin
    } catch {
      /* keep default */
    }
  }
  const endpoint = `${origin}/api/paas/v4/web_search`
  let lastErr: unknown
  for (const engine of ['search_pro', 'search_std']) {
    try {
      const resp = await fetch(endpoint, {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${active.provider.apiKey}`,
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({
          search_engine: engine,
          search_query: query,
          count: Math.min(20, Math.max(1, n)),
        }),
        signal: AbortSignal.any([signal, AbortSignal.timeout(30_000)]),
      })
      if (!resp.ok) {
        const txt = await resp.text().catch(() => '')
        throw new Error(`HTTP ${resp.status}${txt ? `: ${txt.slice(0, 140)}` : ''}`)
      }
      const data = (await resp.json()) as {
        search_result?: Array<{ title?: string; link?: string; content?: string; media?: string; publish_date?: string }>
      }
      const hits = dedupeHits(
        (data.search_result ?? []).map(r => ({
          title: r.title ?? '',
          url: r.link ?? '',
          snippet: [r.media, r.publish_date, r.content].filter(Boolean).join(' · '),
        })),
        n,
      )
      return { providerLabel: `智谱 GLM 原生搜索 (${engine})`, hits }
    } catch (err) {
      lastErr = err
    }
  }
  throw lastErr instanceof Error ? lastErr : new Error(String(lastErr))
}

// ---------------------------------------------------------------------------
// 3. Kimi / Moonshot 原生 $web_search
// ---------------------------------------------------------------------------

async function searchWithKimiNative(
  query: string,
  n: number,
  active: ActiveSessionModel,
  signal: AbortSignal,
): Promise<NativeSearchResult> {
  if (!active.provider.apiKey) throw new Error('未配置 Kimi API Key')
  let origin = 'https://api.moonshot.cn'
  if (active.provider.baseURL) {
    try {
      origin = new URL(active.provider.baseURL).origin
    } catch {
      /* keep default */
    }
  }
  const endpoint = `${origin}/v1/chat/completions`
  const model = active.model || active.provider.defaultModel || 'kimi-k2-turbo-preview'
  const tools = [{ type: 'builtin_function', function: { name: '$web_search' } }]
  const messages: Array<Record<string, unknown>> = [
    {
      role: 'system',
      content: '请务必使用 $web_search 工具搜索最新网络资料，并用简洁要点与来源链接回答。',
    },
    { role: 'user', content: query },
  ]

  const callChat = async () => {
    const resp = await fetch(endpoint, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${active.provider.apiKey}`,
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({ model, messages, tools, temperature: 0.2 }),
      signal: AbortSignal.any([signal, AbortSignal.timeout(40_000)]),
    })
    if (!resp.ok) {
      const txt = await resp.text().catch(() => '')
      throw new Error(`HTTP ${resp.status}${txt ? `: ${txt.slice(0, 140)}` : ''}`)
    }
    return (await resp.json()) as {
      choices?: Array<{
        finish_reason?: string
        message?: {
          role?: string
          content?: string
          tool_calls?: Array<{ id: string; type?: string; function?: { name?: string; arguments?: string } }>
        }
      }>
    }
  }

  let data = await callChat()
  let usedBuiltin = false
  for (let round = 0; round < 2; round++) {
    const msg = data.choices?.[0]?.message
    const calls = msg?.tool_calls ?? []
    if (calls.length === 0) break
    messages.push(msg as Record<string, unknown>)
    for (const tc of calls) {
      if (tc.function?.name === '$web_search') usedBuiltin = true
      messages.push({
        role: 'tool',
        tool_call_id: tc.id,
        name: tc.function?.name ?? '$web_search',
        content: tc.function?.arguments ?? '{}',
      })
    }
    data = await callChat()
  }

  const content = data.choices?.[0]?.message?.content?.trim() ?? ''
  const hits = extractMarkdownLinks(content, n)
  if (!usedBuiltin && hits.length === 0) throw new Error('Kimi 未触发 $web_search')
  return {
    providerLabel: `Kimi 原生搜索 (${model})`,
    hits,
    summary: content || undefined,
  }
}

// ---------------------------------------------------------------------------
// 4. DeepSeek 原生搜索 (/v1/tools/search)
// ---------------------------------------------------------------------------

export async function searchWithDeepSeekApi(
  query: string,
  apiKey: string,
  n: number,
  signal: AbortSignal,
): Promise<SearchHit[]> {
  if (!query.trim() || Array.from(query).length > 128) {
    throw new Error('DeepSeek 搜索查询词长度需在 1–128 字符之间')
  }
  const resp = await fetch('https://api.deepseek.com/v1/tools/search', {
    method: 'POST',
    headers: { Authorization: `Bearer ${apiKey}`, 'Content-Type': 'application/json' },
    body: JSON.stringify({ query, count: n, need_content: false }),
    signal: AbortSignal.any([signal, AbortSignal.timeout(30_000)]),
  })
  if (!resp.ok) {
    const reason =
      resp.status === 401
        ? 'API Key 无效'
        : resp.status === 402
          ? '余额不足'
          : resp.status === 429
            ? '请求过于频繁'
            : '请求失败'
    throw new Error(`DeepSeek 搜索失败: HTTP ${resp.status} (${reason})`)
  }
  const body = (await resp.json()) as {
    results?: Array<{ title?: string; url?: string; summary?: string; snippet?: string }>
  }
  return dedupeHits(
    (body.results ?? []).map(r => ({
      title: r.title ?? '',
      url: r.url ?? '',
      snippet: r.summary || r.snippet || '',
    })),
    n,
  )
}

// ---------------------------------------------------------------------------
// 5. OpenAI / Qwen / OpenRouter / Gemini 原生搜索
// ---------------------------------------------------------------------------

function extractMarkdownLinks(text: string, limit: number): SearchHit[] {
  const hits: SearchHit[] = []
  const re = /\[([^\]]{1,160})\]\((https?:\/\/[^\s)]+)\)/g
  let m: RegExpExecArray | null
  while ((m = re.exec(text)) !== null) {
    hits.push({ title: m[1]!, url: m[2]!, snippet: '' })
  }
  return dedupeHits(hits, limit)
}

function extractOpenAiAnnotations(annotations: unknown): SearchHit[] {
  if (!Array.isArray(annotations)) return []
  const hits: SearchHit[] = []
  for (const a of annotations as Array<Record<string, unknown>>) {
    const cite = (a.url_citation as Record<string, unknown> | undefined) ?? a
    if (typeof cite.url === 'string') {
      hits.push({
        title: typeof cite.title === 'string' ? cite.title : cite.url,
        url: cite.url,
        snippet: '',
      })
    }
  }
  return hits
}

async function searchWithOpenAiResponses(
  query: string,
  n: number,
  active: ActiveSessionModel,
  signal: AbortSignal,
): Promise<NativeSearchResult> {
  const endpoint = resolveOpenAiResponsesEndpoint(active.provider.baseURL)
  const model = active.model || active.provider.defaultModel
  const resp = await fetch(endpoint, {
    method: 'POST',
    headers: {
      Authorization: `Bearer ${active.provider.apiKey}`,
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({
      model,
      tools: [{ type: 'web_search_preview' }],
      input: `Search the web for: ${query}. Summarize key findings concisely with source URLs.`,
    }),
    signal: AbortSignal.any([signal, AbortSignal.timeout(40_000)]),
  })
  if (!resp.ok) {
    const txt = await resp.text().catch(() => '')
    throw new Error(`Responses API HTTP ${resp.status}${txt ? `: ${txt.slice(0, 140)}` : ''}`)
  }
  const data = (await resp.json()) as {
    output_text?: string
    output?: Array<Record<string, unknown>>
  }
  const hits: SearchHit[] = []
  const texts: string[] = []
  let sawSearch = false
  for (const item of data.output ?? []) {
    if (item.type === 'web_search_call') sawSearch = true
    if (item.type === 'message' && Array.isArray(item.content)) {
      for (const c of item.content as Array<Record<string, unknown>>) {
        if (typeof c.text === 'string' && c.text.trim()) texts.push(c.text.trim())
        const annHits = extractOpenAiAnnotations(c.annotations)
        if (annHits.length > 0) {
          sawSearch = true
          hits.push(...annHits)
        }
      }
    }
  }
  const summary = (texts.join('\n').trim() || data.output_text?.trim() || '').trim()
  const merged = dedupeHits([...hits, ...extractMarkdownLinks(summary, n)], n)
  if (!sawSearch && merged.length === 0) {
    throw new Error('Responses API 未触发 web_search_preview')
  }
  return {
    providerLabel: `OpenAI 原生搜索 (${model})`,
    hits: merged,
    summary: summary || undefined,
  }
}

async function searchWithOpenAiCompatChat(
  query: string,
  n: number,
  active: ActiveSessionModel,
  kind: 'openai' | 'qwen' | 'openrouter',
  signal: AbortSignal,
): Promise<NativeSearchResult> {
  const endpoint = resolveChatEndpoint(active.provider.baseURL, 'openai-compat')
  const model = active.model || active.provider.defaultModel
  const extraBody: Record<string, unknown> =
    kind === 'qwen'
      ? { enable_search: true, search_options: { enable_source: true } }
      : kind === 'openrouter'
        ? { plugins: [{ id: 'web', max_results: n }] }
        : { web_search_options: { search_context_size: 'medium' } }

  const resp = await fetch(endpoint, {
    method: 'POST',
    headers: {
      Authorization: `Bearer ${active.provider.apiKey}`,
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({
      model,
      messages: [
        { role: 'system', content: 'Search the web for the user query and summarize findings with exact source URLs.' },
        { role: 'user', content: query },
      ],
      ...extraBody,
    }),
    signal: AbortSignal.any([signal, AbortSignal.timeout(40_000)]),
  })
  if (!resp.ok) {
    const txt = await resp.text().catch(() => '')
    throw new Error(`HTTP ${resp.status}${txt ? `: ${txt.slice(0, 140)}` : ''}`)
  }
  const data = (await resp.json()) as {
    choices?: Array<{
      message?: {
        content?: string
        annotations?: unknown
      }
    }>
    search_info?: { search_results?: Array<{ title?: string; url?: string; site_name?: string }> }
  }
  const msg = data.choices?.[0]?.message
  const content = msg?.content?.trim() ?? ''
  const hits: SearchHit[] = []
  hits.push(...extractOpenAiAnnotations(msg?.annotations))
  for (const r of data.search_info?.search_results ?? []) {
    if (typeof r.url === 'string') {
      hits.push({ title: r.title || r.url, url: r.url, snippet: r.site_name ?? '' })
    }
  }
  hits.push(...extractMarkdownLinks(content, n))
  const deduped = dedupeHits(hits, n)
  if (kind === 'openai' && deduped.length === 0) {
    throw new Error('该 OpenAI 兼容端点忽略了 web_search_options（未返回联网来源）')
  }
  if (deduped.length === 0 && !content) {
    throw new Error('模型未返回联网搜索结果')
  }
  const label =
    kind === 'qwen'
      ? `通义千问原生搜索 (${model})`
      : kind === 'openrouter'
        ? `OpenRouter 原生搜索 (${model})`
        : `模型原生搜索 (${model})`
  return { providerLabel: label, hits: deduped, summary: content || undefined }
}

async function searchWithGeminiNative(
  query: string,
  n: number,
  active: ActiveSessionModel,
  signal: AbortSignal,
): Promise<NativeSearchResult> {
  if (!active.provider.apiKey) throw new Error('未配置 Gemini API Key')
  const model = (active.model || active.provider.defaultModel || 'gemini-2.5-flash').replace(/^models\//, '')
  const endpoint = `https://generativelanguage.googleapis.com/v1beta/models/${encodeURIComponent(model)}:generateContent`
  const resp = await fetch(endpoint, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'x-goog-api-key': active.provider.apiKey,
    },
    body: JSON.stringify({
      contents: [{ role: 'user', parts: [{ text: query }] }],
      tools: [{ google_search: {} }],
    }),
    signal: AbortSignal.any([signal, AbortSignal.timeout(40_000)]),
  })
  if (!resp.ok) {
    const txt = await resp.text().catch(() => '')
    throw new Error(`Gemini Search HTTP ${resp.status}${txt ? `: ${txt.slice(0, 140)}` : ''}`)
  }
  const data = (await resp.json()) as {
    candidates?: Array<{
      content?: { parts?: Array<{ text?: string }> }
      groundingMetadata?: {
        groundingChunks?: Array<{ web?: { uri?: string; title?: string } }>
      }
    }>
  }
  const cand = data.candidates?.[0]
  const summary = (cand?.content?.parts ?? [])
    .map(p => p.text ?? '')
    .join('\n')
    .trim()
  const chunks = cand?.groundingMetadata?.groundingChunks ?? []
  const hits = dedupeHits(
    chunks.map(c => ({ title: c.web?.title ?? '', url: c.web?.uri ?? '', snippet: '' })),
    n,
  )
  if (hits.length === 0) throw new Error('Gemini 未触发 google_search 联网溯源')
  return { providerLabel: `Gemini 原生 Google 搜索 (${model})`, hits, summary: summary || undefined }
}

/** 统一入口：根据当前对话活跃的模型与供应商自动调用模型自带联网搜索 */
export async function searchWithActiveModel(
  query: string,
  n: number,
  active: ActiveSessionModel,
  signal: AbortSignal,
): Promise<NativeSearchResult> {
  const kind = detectNativeSearchKind(active.provider, active.model)
  switch (kind) {
    case 'anthropic':
      return searchWithAnthropicNative(query, n, active, signal)
    case 'zhipu':
      return searchWithZhipuNative(query, n, active, signal)
    case 'kimi':
      return searchWithKimiNative(query, n, active, signal)
    case 'deepseek': {
      if (!active.provider.apiKey) throw new Error('未配置 DeepSeek API Key')
      const hits = await searchWithDeepSeekApi(query, active.provider.apiKey, n, signal)
      return { providerLabel: 'DeepSeek 原生搜索', hits }
    }
    case 'qwen':
      return searchWithOpenAiCompatChat(query, n, active, 'qwen', signal)
    case 'openrouter':
      return searchWithOpenAiCompatChat(query, n, active, 'openrouter', signal)
    case 'gemini':
      return searchWithGeminiNative(query, n, active, signal)
    case 'openai': {
      try {
        return await searchWithOpenAiResponses(query, n, active, signal)
      } catch (errResponses) {
        try {
          return await searchWithOpenAiCompatChat(query, n, active, 'openai', signal)
        } catch (errChat) {
          throw new Error(
            `${errResponses instanceof Error ? errResponses.message : String(errResponses)}；Chat 回退也失败：${errChat instanceof Error ? errChat.message : String(errChat)}`,
          )
        }
      }
    }
  }
}

// ---------------------------------------------------------------------------
// 6. 免费兜底搜索：修复版 DuckDuckGo HTML 解析 + Bing 回退
// ---------------------------------------------------------------------------

/** 解析 DuckDuckGo HTML（不依赖属性顺序、解码 uddg 真实链接、识别反爬页） */
export function parseDdgHtml(html: string, maxResults: number): SearchHit[] {
  if (/anomaly-modal|challenge-form|bots use DuckDuckGo|cc=botnet/i.test(html)) {
    throw new Error('DuckDuckGo 触发反爬验证（HTTP 202/验证码）')
  }
  const links: Array<{ url: string; title: string }> = []
  const anchorRe = /<a\b([^>]*\bclass="[^"]*\bresult__a\b[^"]*"[^>]*)>([\s\S]*?)<\/a>/gi
  let m: RegExpExecArray | null
  while ((m = anchorRe.exec(html)) !== null) {
    const attrs = m[1] ?? ''
    const hrefMatch = attrs.match(/\bhref="([^"]+)"/i)
    const realUrl = hrefMatch ? decodeDdgUrl(hrefMatch[1]!) : ''
    const title = decodeHtmlEntities((m[2] ?? '').replace(/<[^>]+>/g, '')).replace(/\s+/g, ' ').trim()
    if (realUrl && title) links.push({ url: realUrl, title })
    if (links.length >= maxResults * 2) break
  }

  const snippets: string[] = []
  const snippetRe = /<(?:a|div|span)\b[^>]*\bclass="[^"]*\bresult__snippet\b[^"]*"[^>]*>([\s\S]*?)<\/(?:a|div|span)>/gi
  while ((m = snippetRe.exec(html)) !== null) {
    snippets.push(decodeHtmlEntities((m[1] ?? '').replace(/<[^>]+>/g, '')).replace(/\s+/g, ' ').trim())
  }

  const results: SearchHit[] = []
  for (let i = 0; i < Math.min(links.length, maxResults); i++) {
    const link = links[i]!
    results.push({ title: link.title, url: link.url, snippet: snippets[i] ?? '' })
  }
  return dedupeHits(results, maxResults)
}

export async function searchWithDuckDuckGo(query: string, n: number, signal: AbortSignal): Promise<SearchHit[]> {
  const url = `https://html.duckduckgo.com/html/?q=${encodeURIComponent(query)}`
  const resp = await fetch(url, {
    signal: AbortSignal.any([signal, AbortSignal.timeout(20_000)]),
    headers: {
      'User-Agent': BROWSER_UA,
      Accept: 'text/html,application/xhtml+xml;q=0.9,*/*;q=0.8',
      'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
    },
    redirect: 'follow',
  })
  if (resp.status === 202) throw new Error('DuckDuckGo 返回 HTTP 202 反爬验证')
  if (!resp.ok) throw new Error(`DuckDuckGo 搜索失败: HTTP ${resp.status}`)
  const html = await resp.text()
  return parseDdgHtml(html, n)
}

/** 解析 Bing 搜索结果 HTML（国内直连可用，作免费搜索第二回退） */
export function parseBingHtml(html: string, maxResults: number): SearchHit[] {
  const hits: SearchHit[] = []
  const blockRe = /<li\b[^>]*class="[^"]*\bb_algo\b[^"]*"[^>]*>([\s\S]*?)<\/li>/gi
  let m: RegExpExecArray | null
  while ((m = blockRe.exec(html)) !== null) {
    const block = m[1] ?? ''
    const h2 = block.match(/<h2[^>]*>[\s\S]*?<a\b([^>]*)>([\s\S]*?)<\/a>/i)
    if (!h2) continue
    const hrefMatch = h2[1]!.match(/\bhref="([^"]+)"/i)
    const realUrl = hrefMatch ? decodeBingUrl(hrefMatch[1]!) : ''
    const title = decodeHtmlEntities(h2[2]!.replace(/<[^>]+>/g, '')).replace(/\s+/g, ' ').trim()
    const pMatch = block.match(/<p[^>]*>([\s\S]*?)<\/p>/i)
    const snippet = pMatch ? decodeHtmlEntities(pMatch[1]!.replace(/<[^>]+>/g, '')).replace(/\s+/g, ' ').trim() : ''
    if (realUrl && title) hits.push({ title, url: realUrl, snippet })
    if (hits.length >= maxResults) break
  }
  return dedupeHits(hits, maxResults)
}

export async function searchWithBing(query: string, n: number, signal: AbortSignal): Promise<SearchHit[]> {
  let lastErr: unknown
  let succeededEmpty = false
  for (const host of ['https://cn.bing.com/search', 'https://www.bing.com/search']) {
    try {
      const u = `${host}?q=${encodeURIComponent(query)}&count=${Math.min(20, Math.max(5, n))}`
      const resp = await fetch(u, {
        signal: AbortSignal.any([signal, AbortSignal.timeout(20_000)]),
        headers: {
          'User-Agent': BROWSER_UA,
          Accept: 'text/html,application/xhtml+xml;q=0.9,*/*;q=0.8',
          'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
        },
        redirect: 'follow',
      })
      if (!resp.ok) throw new Error(`Bing 搜索失败: HTTP ${resp.status}`)
      const html = await resp.text()
      const hits = parseBingHtml(html, n)
      if (hits.length > 0) return hits
      succeededEmpty = true
    } catch (err) {
      lastErr = err
    }
  }
  if (succeededEmpty) return []
  throw lastErr instanceof Error ? lastErr : new Error(String(lastErr))
}
