/** REST 客户端 —— 创建/列出会话 */

/**
 * runtime 鉴权 token（Electron 启动时生成，经 preload 下发）。
 * 空字符串表示未鉴权（浏览器开发模式直接连 runtime）。
 */
let runtimeToken = ''
let runtimeBaseUrl = ''

export function setRuntimeToken(token: string): void {
  runtimeToken = token
}

export function getRuntimeToken(): string {
  return runtimeToken
}

export function setRuntimeBaseUrl(url: string): void {
  runtimeBaseUrl = url.replace(/\/+$/, '')
}

export function getRuntimeBaseUrl(): string {
  if (runtimeBaseUrl) return runtimeBaseUrl
  const envUrl = (typeof window !== 'undefined' ? (window as unknown as { __MUTARK_RUNTIME_URL__?: string }).__MUTARK_RUNTIME_URL__ : '') || ''
  return envUrl ? envUrl.replace(/\/+$/, '') : 'http://127.0.0.1:39999'
}

/** 给 <img src>/<iframe src> 这类无法带请求头的 URL 追加 token 查询参数 */
export function withToken(url: string): string {
  if (!runtimeToken) return url
  return url + (url.includes('?') ? '&' : '?') + `token=${encodeURIComponent(runtimeToken)}`
}

/** 带鉴权头的 fetch 包装（远程模式自动携带 same-origin HttpOnly Cookie；token 非空时附加 Bearer） */
export function authFetch(input: string, init: RequestInit = {}): Promise<Response> {
  const headers = new Headers(init.headers)
  if (runtimeToken && !headers.has('authorization')) headers.set('authorization', `Bearer ${runtimeToken}`)
  return fetch(input, { credentials: 'same-origin', ...init, headers })
}

/** 统一 JSON REST 封装：严格校验 res.ok，避免 401/500 错误对象被误当业务数组写入 React state */
export async function authJson<T>(input: string, init: RequestInit = {}, fallbackErr = '请求失败'): Promise<T> {
  const res = await authFetch(input, init)
  const text = await res.text().catch(() => '')
  let data: unknown = null
  if (text) {
    try {
      data = JSON.parse(text)
    } catch {
      data = null
    }
  }
  if (!res.ok) {
    const obj = data && typeof data === 'object' ? (data as { message?: string; error?: string }) : null
    const msg = obj?.message || obj?.error || text.trim() || `${fallbackErr} (${res.status})`
    throw new Error(msg)
  }
  return data as T
}

export interface ProviderInput {
  providerId: string
  apiFormat: 'anthropic' | 'openai-compat'
  apiKey: string
  baseURL?: string
  defaultModel: string
  /** 自定义上下文窗口上限（token）；缺省按模型自动解析 */
  contextWindow?: number
}

export interface SessionRow {
  id: string
  cwd: string
  title: string
  lastSeq: number
  createdAt?: number
  updatedAt?: number
  model?: string
  permissionMode?: string
  messageCount?: number
}

/** 恢复历史会话（后端按 sqlite 里保存的配置重建 runner） */
export async function restoreSession(baseUrl: string, sessionId: string): Promise<boolean> {
  const res = await authFetch(`${baseUrl}/api/sessions/${encodeURIComponent(sessionId)}/restore`, { method: 'POST' })
  if (!res.ok) return false
  const data = (await res.json().catch(() => null)) as { ok?: boolean } | null
  return !!data?.ok
}

/** 更新会话元信息（标题/消息数） */
export async function updateSessionMeta(
  baseUrl: string,
  sessionId: string,
  meta: { title?: string; messageCount?: number },
): Promise<void> {
  await authFetch(`${baseUrl}/api/sessions/${encodeURIComponent(sessionId)}`, {
    method: 'PATCH',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(meta),
  }).catch(() => {})
}

/** 删除会话 */
export async function deleteSession(baseUrl: string, sessionId: string): Promise<void> {
  await authFetch(`${baseUrl}/api/sessions/${encodeURIComponent(sessionId)}`, { method: 'DELETE' }).catch(() => {})
}

/** 导出会话为 Markdown 文本 */
export async function exportSessionMarkdown(baseUrl: string, sessionId: string): Promise<string> {
  const data = await authJson<{ markdown?: string }>(
    `${baseUrl}/api/sessions/${encodeURIComponent(sessionId)}/export`,
    {},
    '导出会话失败',
  )
  return typeof data?.markdown === 'string' ? data.markdown : ''
}

export async function createSession(
  baseUrl: string,
  body: {
    cwd: string
    provider?: ProviderInput
    providerCardId?: string
    systemPrompt?: string
    model?: string
    permissionMode?: string
  },
): Promise<string> {
  const data = await authJson<{ sessionId?: string }>(
    `${baseUrl}/api/sessions`,
    {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(body),
    },
    '创建会话失败',
  )
  if (!data?.sessionId) throw new Error('创建会话失败：响应缺少 sessionId')
  return data.sessionId
}

export async function listSessions(baseUrl: string): Promise<SessionRow[]> {
  const data = await authJson<unknown>(`${baseUrl}/api/sessions`, {}, '获取会话列表失败')
  return Array.isArray(data) ? (data as SessionRow[]) : []
}

// ---------------------------------------------------------------------------
// MCP Apps REST（对话内嵌交互式 UI，如 CAD 3D 视口）
// ---------------------------------------------------------------------------

export interface McpAppResourceContent {
  uri: string
  mimeType?: string
  text?: string
  blob?: string
  _meta?: Record<string, unknown>
}

export async function mcpReadAppResource(
  baseUrl: string,
  params: { serverName: string; uri: string },
): Promise<{ contents: McpAppResourceContent[] }> {
  const res = await authFetch(`${baseUrl}/api/mcp/apps/read-resource`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(params),
  })
  if (!res.ok) {
    const errBody = await res.json().catch(() => null) as { error?: string } | null
    throw new Error(errBody?.error || `读取 MCP 资源失败 (${res.status})`)
  }
  return (await res.json()) as { contents: McpAppResourceContent[] }
}

export async function mcpCallAppTool(
  baseUrl: string,
  params: { serverName: string; name: string; arguments?: Record<string, unknown>; sessionId?: string },
): Promise<Record<string, unknown>> {
  const res = await authFetch(`${baseUrl}/api/mcp/apps/call-tool`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(params),
  })
  if (!res.ok) {
    const errBody = await res.json().catch(() => null) as { error?: string } | null
    throw new Error(errBody?.error || `调用 MCP 工具失败 (${res.status})`)
  }
  return (await res.json()) as Record<string, unknown>
}

export async function mcpGetAppToolMeta(
  baseUrl: string,
  params: { serverName: string; toolName: string },
): Promise<{ serverName: string; toolName: string; meta: { resourceUri?: string; visibility?: string[]; title?: string } | null }> {
  const qs = new URLSearchParams({ serverName: params.serverName, toolName: params.toolName })
  const res = await authFetch(`${baseUrl}/api/mcp/apps/tool-meta?${qs.toString()}`)
  if (!res.ok) {
    const errBody = await res.json().catch(() => null) as { error?: string } | null
    throw new Error(errBody?.error || `获取 MCP 工具元信息失败 (${res.status})`)
  }
  return (await res.json()) as { serverName: string; toolName: string; meta: { resourceUri?: string; visibility?: string[]; title?: string } | null }
}

// ---------------------------------------------------------------------------
// Mutark 存储路径 REST（skills / plugins / mcp.json 存放位置）
// ---------------------------------------------------------------------------

export interface StoragePathsSnapshot {
  skillsDir: string
  pluginsDir: string
  mcpConfigPath: string
  includeExternalSkills: boolean
  configFile: string
  defaults: {
    skillsDir: string
    pluginsDir: string
    mcpConfigPath: string
    includeExternalSkills: false
  }
}

export async function fetchStoragePaths(baseUrl: string): Promise<StoragePathsSnapshot> {
  const res = await authFetch(`${baseUrl}/api/storage/paths`)
  if (!res.ok) throw new Error(`读取存储路径失败 (${res.status})`)
  return (await res.json()) as StoragePathsSnapshot
}

export async function saveStoragePathsApi(
  baseUrl: string,
  patch: Partial<Pick<StoragePathsSnapshot, 'skillsDir' | 'pluginsDir' | 'mcpConfigPath' | 'includeExternalSkills'>>,
): Promise<StoragePathsSnapshot> {
  const res = await authFetch(`${baseUrl}/api/storage/paths`, {
    method: 'PUT',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(patch),
  })
  if (!res.ok) {
    const errBody = await res.json().catch(() => null) as { error?: string } | null
    throw new Error(errBody?.error || `保存存储路径失败 (${res.status})`)
  }
  return (await res.json()) as StoragePathsSnapshot
}

// ---------------------------------------------------------------------------
// 运行时全局设置 REST（代理 / AI 请求超时 / WebSearch）
// ---------------------------------------------------------------------------

export type RuntimeProxyMode = 'direct' | 'system' | 'manual'
export type RuntimeWebSearchMode =
  | 'auto'
  | 'anthropic'
  | 'tavily'
  | 'brave'
  | 'deepseek'
  | 'duckduckgo'
  | 'disabled'

export interface RuntimeSettingsSnapshot {
  proxyMode: RuntimeProxyMode
  proxyUrl: string
  detectedSystemProxy?: string
  requestTimeoutSec: number
  webSearch: {
    mode: RuntimeWebSearchMode
    hasTavilyApiKey: boolean
    hasBraveApiKey: boolean
    hasDeepSeekApiKey: boolean
  }
}

export async function fetchRuntimeSettings(baseUrl: string): Promise<RuntimeSettingsSnapshot> {
  const res = await authFetch(`${baseUrl}/api/settings/runtime`)
  if (!res.ok) throw new Error(`读取运行时设置失败 (${res.status})`)
  return (await res.json()) as RuntimeSettingsSnapshot
}

export async function saveRuntimeSettingsApi(
  baseUrl: string,
  patch: {
    proxyMode?: RuntimeProxyMode
    proxyUrl?: string
    requestTimeoutSec?: number
    webSearch?: {
      mode?: RuntimeWebSearchMode
      tavilyApiKey?: string | null
      braveApiKey?: string | null
      deepseekApiKey?: string | null
    }
  },
): Promise<RuntimeSettingsSnapshot> {
  const res = await authFetch(`${baseUrl}/api/settings/runtime`, {
    method: 'PUT',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(patch),
  })
  if (!res.ok) {
    const errBody = await res.json().catch(() => null) as { error?: string } | null
    throw new Error(errBody?.error || `保存运行时设置失败 (${res.status})`)
  }
  return (await res.json()) as RuntimeSettingsSnapshot
}

// ---------------------------------------------------------------------------
// Swarm REST（快照 + 增量）
// ---------------------------------------------------------------------------

export async function fetchSwarmSnapshot(
  baseUrl: string,
  sessionId: string,
  opts: { since?: number; limit?: number; omitRaw?: boolean } = {},
): Promise<import('../stores/swarmStore').SwarmSnapshot> {
  const qs = new URLSearchParams()
  if (opts.since !== undefined) qs.set('since', String(opts.since))
  if (opts.limit !== undefined) qs.set('limit', String(opts.limit))
  if (opts.omitRaw) qs.set('omitRaw', '1')
  const res = await authFetch(`${baseUrl}/api/swarm/${encodeURIComponent(sessionId)}?${qs}`)
  if (!res.ok) throw new Error(`swarm snapshot 失败: ${res.status}`)
  return (await res.json()) as import('../stores/swarmStore').SwarmSnapshot
}

export async function fetchSwarmMessages(
  baseUrl: string,
  sessionId: string,
  opts: { since?: number; before?: number; limit?: number; channel?: string; q?: string; member?: string } = {},
): Promise<{ headSeq: number; total: number; hasMore: boolean; nextBefore?: number; messages: import('../stores/swarmStore').SwarmBoardPost[] }> {
  const qs = new URLSearchParams()
  for (const [k, v] of Object.entries(opts)) {
    if (v !== undefined && v !== '') qs.set(k, String(v))
  }
  const res = await authFetch(`${baseUrl}/api/swarm/${encodeURIComponent(sessionId)}/messages?${qs}`)
  if (!res.ok) throw new Error(`swarm messages 失败: ${res.status}`)
  return (await res.json()) as never
}

export async function fetchSwarmRaw(baseUrl: string, sessionId: string, file: string): Promise<string> {
  const res = await authFetch(`${baseUrl}/api/swarm/${encodeURIComponent(sessionId)}/raw?file=${encodeURIComponent(file)}`)
  if (!res.ok) throw new Error(`raw 读取失败: ${res.status}`)
  return res.text()
}

export async function fetchSwarmMemberTranscript(
  baseUrl: string,
  sessionId: string,
  memberName: string,
): Promise<{ name: string; messages: import('../stores/teamStore').AgentChatItem[] }> {
  const res = await authFetch(
    `${baseUrl}/api/swarm/${encodeURIComponent(sessionId)}/member/${encodeURIComponent(memberName)}`,
  )
  if (!res.ok) throw new Error(`读取成员会话失败: ${res.status}`)
  return (await res.json()) as { name: string; messages: import('../stores/teamStore').AgentChatItem[] }
}

export function swarmFrameUrl(baseUrl: string, sessionId: string, path: string): string {
  return withToken(`${baseUrl}/api/swarm/${encodeURIComponent(sessionId)}/frame?path=${encodeURIComponent(path)}`)
}

export function swarmViewHtmlUrl(baseUrl: string, sessionId: string): string {
  return withToken(`${baseUrl}/api/swarm/${encodeURIComponent(sessionId)}/view.html`)
}

/** 使用 Authorization 头拉取 narrator view.html（避免在 URL 查询参数中传递令牌） */
export async function fetchSwarmViewHtml(
  baseUrl: string,
  sessionId: string,
  signal?: AbortSignal,
): Promise<string | null> {
  const res = await authFetch(`${baseUrl}/api/swarm/${encodeURIComponent(sessionId)}/view.html`, { signal })
  if (!res.ok) return null
  return res.text()
}

// ---------------------------------------------------------------------------
// Provider 探测
// ---------------------------------------------------------------------------

export interface ProviderPreset {
  id: string
  name: string
  baseURL: string
  apiFormat: 'anthropic' | 'openai-compat'
  suggestedModels: string[]
  needsApiKey: boolean
  websiteUrl?: string
  /** 预设建议的上下文窗口，及按模型的覆盖 */
  contextWindow?: number
  modelContextWindows?: Record<string, number>
}

export interface ProbeBody {
  apiFormat: 'anthropic' | 'openai-compat'
  baseURL?: string
  apiKey: string
  model?: string
}

export async function fetchPresets(baseUrl: string): Promise<ProviderPreset[]> {
  const data = await authJson<unknown>(`${baseUrl}/api/providers/presets`, {}, '获取供应商预设失败')
  return Array.isArray(data) ? (data as ProviderPreset[]) : []
}

export async function fetchModels(
  baseUrl: string,
  body: ProbeBody,
): Promise<{ ok: boolean; models: string[]; error?: string; contextWindows?: Record<string, number> }> {
  const res = await authFetch(`${baseUrl}/api/providers/models`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
  })
  const data = (await res.json().catch(() => null)) as { ok?: boolean; models?: unknown; error?: string; contextWindows?: Record<string, number> } | null
  if (!res.ok || !data) {
    return { ok: false, models: [], error: data?.error || `获取模型失败 (${res.status})` }
  }
  return {
    ok: !!data.ok,
    models: Array.isArray(data.models) ? (data.models as string[]) : [],
    ...(data.error ? { error: data.error } : {}),
    ...(data.contextWindows ? { contextWindows: data.contextWindows } : {}),
  }
}

export async function testProvider(
  baseUrl: string,
  body: ProbeBody,
): Promise<{ ok: boolean; latencyMs?: number; error?: string; sample?: string }> {
  const res = await authFetch(`${baseUrl}/api/providers/test`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
  })
  const data = (await res.json().catch(() => null)) as { ok?: boolean; latencyMs?: number; error?: string; sample?: string } | null
  if (!res.ok || !data) {
    return { ok: false, error: data?.error || `连通性测试失败 (${res.status})` }
  }
  return {
    ok: !!data.ok,
    latencyMs: data.latencyMs,
    error: data.error,
    sample: data.sample,
  }
}

// ---------------------------------------------------------------------------
// 文件系统 / 轨迹
// ---------------------------------------------------------------------------

export interface TreeNode {
  name: string
  path: string
  type: 'file' | 'dir'
  children?: TreeNode[]
}

export interface FileContent {
  path: string
  name: string
  ext: string
  size: number
  text: string | null
  dataUrl: string | null
  isBinary: boolean
}

export async function fetchTree(baseUrl: string, sessionId: string, path = '.', depth = 2, signal?: AbortSignal): Promise<TreeNode[]> {
  const data = await authJson<{ tree?: unknown; error?: string }>(
    `${baseUrl}/api/fs/tree?sessionId=${encodeURIComponent(sessionId)}&path=${encodeURIComponent(path)}&depth=${depth}`,
    { signal },
    '读取文件树失败',
  )
  if (data?.error) throw new Error(data.error)
  return Array.isArray(data?.tree) ? (data.tree as TreeNode[]) : []
}

export async function fetchFile(baseUrl: string, sessionId: string, path: string, signal?: AbortSignal): Promise<FileContent> {
  const data = await authJson<FileContent & { error?: string }>(
    `${baseUrl}/api/fs/file?sessionId=${encodeURIComponent(sessionId)}&path=${encodeURIComponent(path)}`,
    { signal },
    '读取文件内容失败',
  )
  if (data?.error) throw new Error(data.error)
  return data as FileContent
}

/** 签发单会话只读 /api/fs/raw 短时预览子令牌（供 HTML 预览加载相对资源，绝不暴露主 runtimeToken） */
export async function createPreviewToken(baseUrl: string, sessionId: string, signal?: AbortSignal): Promise<string> {
  const res = await authFetch(`${baseUrl}/api/fs/preview-token`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ sessionId }),
    signal,
  })
  if (!res.ok) return ''
  const data = (await res.json().catch(() => null)) as { token?: string } | null
  return typeof data?.token === 'string' ? data.token : ''
}

export interface TrajectoryRow {
  id: string
  kind: 'user' | 'assistant' | 'tool' | 'model_request' | 'status'
  turn: number
  ts: number
  summary: string
  toolName?: string
  toolUseId?: string
  isError?: boolean
  durationMs?: number
  model?: string
  usage?: { inputTokens: number; outputTokens: number; cacheReadTokens?: number; cacheWriteTokens?: number }
  detail?: unknown
}

export interface TrajectoryData {
  rows: TrajectoryRow[]
  totals: {
    turns: number
    assistantMessages: number
    toolCalls: number
    modelRequests: number
    inputTokens: number
    outputTokens: number
    durationMs: number
  }
}

export async function fetchTrajectory(baseUrl: string, sessionId: string): Promise<TrajectoryData> {
  const res = await authFetch(`${baseUrl}/api/trajectory?sessionId=${encodeURIComponent(sessionId)}`)
  const data = await res.json()
  if (data.error) throw new Error(data.error)
  return data as TrajectoryData
}

// ---------------------------------------------------------------------------
// 技能（Skill）
// ---------------------------------------------------------------------------

export interface SkillItem {
  name: string
  description: string
  whenToUse?: string
  version?: string
  source: string
  pluginName?: string
  userInvocable: boolean
  disableModelInvocation: boolean
  enabled: boolean
  estTokens: number
  shadowedBy?: string
  dir?: string
}

export interface WorkspaceFileHit {
  path: string
  name: string
  type: 'file' | 'dir'
}

export async function searchWorkspaceFiles(
  baseUrl: string,
  opts: { sessionId?: string | null; cwd?: string; q: string; limit?: number },
): Promise<WorkspaceFileHit[]> {
  const qs = new URLSearchParams()
  if (opts.sessionId) qs.set('sessionId', opts.sessionId)
  if (opts.cwd) qs.set('cwd', opts.cwd)
  qs.set('q', opts.q)
  if (opts.limit) qs.set('limit', String(opts.limit))
  const res = await authFetch(`${baseUrl}/api/fs/search?${qs}`)
  if (!res.ok) return []
  const data = (await res.json()) as { files?: WorkspaceFileHit[] }
  return data.files ?? []
}

export async function fetchSkills(baseUrl: string, cwd: string): Promise<SkillItem[]> {
  const res = await authFetch(`${baseUrl}/api/skills?cwd=${encodeURIComponent(cwd)}`)
  const data = await res.json()
  if (data.error) throw new Error(data.error)
  return data.skills as SkillItem[]
}

export async function fetchSkillDetail(
  baseUrl: string,
  cwd: string,
  name: string,
): Promise<{ name: string; source: string; enabled: boolean; version?: string; body: string }> {
  const res = await authFetch(`${baseUrl}/api/skills/preview?cwd=${encodeURIComponent(cwd)}&name=${encodeURIComponent(name)}`)
  const data = await res.json()
  if (data.error) throw new Error(data.error)
  return data
}

export async function setSkillEnabled(baseUrl: string, cwd: string, name: string, enabled: boolean): Promise<void> {
  const res = await authFetch(`${baseUrl}/api/skills?cwd=${encodeURIComponent(cwd)}`, {
    method: 'PATCH',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ name, enabled }),
  })
  const data = await res.json()
  if (data.error) throw new Error(data.error)
}

export async function deleteSkill(baseUrl: string, cwd: string, name: string): Promise<{ deletedDir: string }> {
  const res = await authFetch(
    `${baseUrl}/api/skills?cwd=${encodeURIComponent(cwd)}&name=${encodeURIComponent(name)}`,
    { method: 'DELETE' },
  )
  const data = await res.json()
  if (data.error) throw new Error(data.error)
  return { deletedDir: String(data.deletedDir ?? '') }
}


// ---------------------------------------------------------------------------
// 插件（Plugin）/ 连接器（Connector）
// ---------------------------------------------------------------------------

export interface PluginSkillRef {
  /** 全名（pluginName:skillDir） */
  name: string
  dir: string
}

export interface PluginItem {
  name: string
  displayName?: string
  version: string
  description: string
  enabled: boolean
  builtin?: boolean
  marketplace?: string
  connectorId?: string
  skills: PluginSkillRef[]
  rules?: string[]
  mcpServers?: string[]
  skillTokens: number
}

export type ConnectorRuntimeState = 'available' | 'needs_config' | 'needs_auth' | 'enabled' | 'disabled'

export interface ConnectorItem {
  id: string
  name: string
  icon: string
  description: string
  category: string
  region: 'china' | 'global'
  collection: 'services' | 'tools'
  transport: 'cli' | 'mcp' | 'skills'
  example: string
  requirements: string
  source?: string
  endpoint?: string
  credentialUrl?: string
  credentialHint?: string
  apiKeyPlaceholder?: string
  version?: string
  packageName?: string
  supported: boolean
  installed: boolean
  enabled?: boolean
  installedPlugin?: string
  runtimeState: ConnectorRuntimeState
  hasApiKey: boolean
  supportsApiKey: boolean
  supportsOAuth: boolean
  mcpConfigured: boolean
}

export async function fetchPlugins(baseUrl: string): Promise<PluginItem[]> {
  const res = await authFetch(`${baseUrl}/api/plugins`)
  const data = await res.json()
  if (data.error) throw new Error(data.error)
  return data.plugins as PluginItem[]
}

export async function postPluginAction(
  baseUrl: string,
  action: 'enable' | 'disable' | 'uninstall' | 'reload',
  name?: string,
): Promise<void> {
  const res = await authFetch(`${baseUrl}/api/plugins/${action}`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(name ? { name } : {}),
  })
  const data = await res.json()
  if (data.error) throw new Error(data.error)
}


export async function fetchConnectors(baseUrl: string): Promise<ConnectorItem[]> {
  const res = await authFetch(`${baseUrl}/api/connectors`)
  const data = await res.json()
  if (data.error) throw new Error(data.error)
  return data.connectors as ConnectorItem[]
}

export async function postConnectorAction(
  baseUrl: string,
  id: string,
  action: 'prepare' | 'configure' | 'authenticate' | 'remove',
  body: { apiKey?: string } = {},
): Promise<void> {
  const res = await authFetch(`${baseUrl}/api/connectors/${encodeURIComponent(id)}/${action}`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
  })
  const data = await res.json()
  if (data.error) throw new Error(data.error)
}


// ---------------------------------------------------------------------------
// 内置 Agents
// ---------------------------------------------------------------------------

export interface AgentItem {
  agentType: string
  whenToUse: string
  source: string
  color?: string
  background?: boolean
  readOnly: boolean
  /** 展示用：override ?? 'inherit' */
  model: string
  modelOverride: string | null
  /** cc-haha 默认建议（仅展示） */
  builtinDefaultModel: string
  disallowedTools: string[]
  toolCount: number
}

export async function fetchAgents(baseUrl: string): Promise<AgentItem[]> {
  const res = await authFetch(`${baseUrl}/api/agents`)
  const data = await res.json()
  if (data.error) throw new Error(data.error)
  return data.agents as AgentItem[]
}

export async function setAgentModel(baseUrl: string, agentType: string, model: string | null): Promise<void> {
  const res = await authFetch(`${baseUrl}/api/agents`, {
    method: 'PATCH',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ agentType, model }),
  })
  const data = await res.json()
  if (data.error) throw new Error(data.error)
}


// ---------------------------------------------------------------------------
// 内置操作电脑（Computer Use）
// ---------------------------------------------------------------------------

export interface ComputerUseConfig {
  enabled: boolean
  requireApproval: boolean
  allowScreenshot: boolean
  allowMouse: boolean
  allowKeyboard: boolean
  allowClipboard: boolean
  blockedTitlePatterns: string[]
  maxScreenshotWidth: number
}

export interface ComputerUseStateResponse {
  config: ComputerUseConfig
  platform: string
  supported: boolean
}

export interface ComputerUseScreenshotTestResponse {
  ok: boolean
  width?: number
  height?: number
  screenWidth?: number
  screenHeight?: number
  dataUrl?: string
  error?: string
}

export async function fetchComputerUse(baseUrl: string): Promise<ComputerUseStateResponse> {
  const res = await authFetch(`${baseUrl}/api/computer-use`)
  const data = await res.json()
  if (data.error) throw new Error(data.error)
  return data as ComputerUseStateResponse
}

export async function updateComputerUse(
  baseUrl: string,
  patch: Partial<ComputerUseConfig>,
): Promise<ComputerUseConfig> {
  const res = await authFetch(`${baseUrl}/api/computer-use`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(patch),
  })
  const data = await res.json()
  if (data.error) throw new Error(data.error)
  return data.config as ComputerUseConfig
}

export async function testComputerUseScreenshot(baseUrl: string): Promise<ComputerUseScreenshotTestResponse> {
  const res = await authFetch(`${baseUrl}/api/computer-use/test-screenshot`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({}),
  })
  return (await res.json()) as ComputerUseScreenshotTestResponse
}

// ---------------------------------------------------------------------------
// 内置浏览器操控（Browser Use）
// ---------------------------------------------------------------------------

export interface BrowserUseConfig {
  enabled: boolean
  requireApproval: boolean
  headless: boolean
  executablePath: string
  debugPort: number
  allowedDomains: string[]
  blockedDomains: string[]
  viewportWidth: number
  viewportHeight: number
}

export interface BrowserUseStateResponse {
  config: BrowserUseConfig
  detectedBrowser: string | null
  running: boolean
  tabCount: number
}

export interface BrowserUseTestLaunchResponse {
  ok: boolean
  tabCount?: number
  dataUrl?: string
  error?: string
}

export async function fetchBrowserUse(baseUrl: string): Promise<BrowserUseStateResponse> {
  const res = await authFetch(`${baseUrl}/api/browser-use`)
  const data = await res.json()
  if (data.error) throw new Error(data.error)
  return data as BrowserUseStateResponse
}

export async function updateBrowserUse(
  baseUrl: string,
  patch: Partial<BrowserUseConfig>,
): Promise<BrowserUseStateResponse> {
  const res = await authFetch(`${baseUrl}/api/browser-use`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(patch),
  })
  const data = await res.json()
  if (data.error) throw new Error(data.error)
  return data as BrowserUseStateResponse
}

export async function testBrowserUseLaunch(baseUrl: string): Promise<BrowserUseTestLaunchResponse> {
  const res = await authFetch(`${baseUrl}/api/browser-use/test-launch`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({}),
  })
  return (await res.json()) as BrowserUseTestLaunchResponse
}

export async function closeBrowserUseInstance(baseUrl: string): Promise<{ ok: boolean; closed: boolean }> {
  const res = await authFetch(`${baseUrl}/api/browser-use/close`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({}),
  })
  return (await res.json()) as { ok: boolean; closed: boolean }
}

// ---------------------------------------------------------------------------
// MCP 服务器管理
// ---------------------------------------------------------------------------

export type McpTransport = 'stdio' | 'http'

export interface McpServerConfig {
  id: string
  name: string
  transport: McpTransport
  enabled: boolean
  command?: string
  args?: string[]
  env?: Record<string, string>
  url?: string
  headers?: Record<string, string>
  description?: string
  fromPlugin?: boolean
  pluginName?: string
  status?: 'idle' | 'connecting' | 'connected' | 'error'
  toolCount?: number
  lastError?: string
}

export interface McpToolSummary {
  name: string
  description?: string
}

export interface McpProbeResult {
  ok: boolean
  serverName?: string
  serverVersion?: string
  tools: McpToolSummary[]
  error?: string
}

export async function fetchMcpServers(baseUrl: string): Promise<McpServerConfig[]> {
  const res = await authFetch(`${baseUrl}/api/mcp/servers`)
  const data = await res.json()
  if (data.error) throw new Error(data.error)
  return data.servers as McpServerConfig[]
}

export async function upsertMcpServerApi(
  baseUrl: string,
  server: Partial<McpServerConfig>,
): Promise<McpServerConfig[]> {
  const res = await authFetch(`${baseUrl}/api/mcp/servers`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(server),
  })
  const data = await res.json()
  if (data.error) throw new Error(data.error)
  return data.servers as McpServerConfig[]
}

export async function patchMcpServerApi(
  baseUrl: string,
  id: string,
  patch: Partial<McpServerConfig>,
): Promise<McpServerConfig[]> {
  const res = await authFetch(`${baseUrl}/api/mcp/servers/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(patch),
  })
  const data = await res.json()
  if (data.error) throw new Error(data.error)
  return data.servers as McpServerConfig[]
}

export async function deleteMcpServerApi(baseUrl: string, id: string): Promise<McpServerConfig[]> {
  const res = await authFetch(`${baseUrl}/api/mcp/servers/${encodeURIComponent(id)}`, {
    method: 'DELETE',
  })
  const data = await res.json()
  if (data.error) throw new Error(data.error)
  return data.servers as McpServerConfig[]
}

export async function testMcpServerApi(baseUrl: string, id: string): Promise<McpProbeResult> {
  const res = await authFetch(`${baseUrl}/api/mcp/servers/${encodeURIComponent(id)}/test`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({}),
  })
  return (await res.json()) as McpProbeResult
}

// ---------------------------------------------------------------------------
// 持久化记忆管理（Memory） & Fork 对话
// ---------------------------------------------------------------------------

export type MemoryScope = 'global' | 'project'

export interface MemoryItem {
  id: string
  content: string
  scope: MemoryScope
  cwd?: string
  tags: string[]
  enabled: boolean
  createdAt: number
  updatedAt: number
}

export interface MemorySettings {
  autoSave: boolean
}

export async function fetchMemories(baseUrl: string): Promise<{ items: MemoryItem[]; settings: MemorySettings }> {
  const res = await authFetch(`${baseUrl}/api/memories`)
  const data = await res.json()
  if (data.error) throw new Error(data.error)
  return {
    items: data.items as MemoryItem[],
    settings: (data.settings as MemorySettings) ?? { autoSave: true },
  }
}

export async function updateMemorySettingsApi(
  baseUrl: string,
  patch: Partial<MemorySettings>,
): Promise<MemorySettings> {
  const res = await authFetch(`${baseUrl}/api/memories/settings`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(patch),
  })
  const data = await res.json()
  if (data.error) throw new Error(data.error)
  return data.settings as MemorySettings
}

export async function addMemoryApi(
  baseUrl: string,
  payload: { content: string; scope: MemoryScope; cwd?: string; tags?: string[] },
): Promise<MemoryItem[]> {
  const res = await authFetch(`${baseUrl}/api/memories`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(payload),
  })
  const data = await res.json()
  if (data.error) throw new Error(data.error)
  return data.items as MemoryItem[]
}

export async function patchMemoryApi(
  baseUrl: string,
  id: string,
  patch: Partial<Pick<MemoryItem, 'content' | 'scope' | 'cwd' | 'tags' | 'enabled'>>,
): Promise<MemoryItem[]> {
  const res = await authFetch(`${baseUrl}/api/memories/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(patch),
  })
  const data = await res.json()
  if (data.error) throw new Error(data.error)
  return data.items as MemoryItem[]
}

export async function deleteMemoryApi(baseUrl: string, id: string): Promise<MemoryItem[]> {
  const res = await authFetch(`${baseUrl}/api/memories/${encodeURIComponent(id)}`, {
    method: 'DELETE',
  })
  const data = await res.json()
  if (data.error) throw new Error(data.error)
  return data.items as MemoryItem[]
}

export interface RevertFilePreview {
  path: string
  action: 'restore' | 'delete'
  canRestore: boolean
}

export interface RevertPreviewResult {
  userIndex: number
  targetText: string
  removedTurns: number
  files: RevertFilePreview[]
  hasBashAfter: boolean
}

export interface RevertExecuteResult {
  sessionId: string
  userIndex: number
  restoredText: string
  keptEventsCount: number
  filesResult: {
    restored: string[]
    deleted: string[]
    errors: Array<{ path: string; error: string }>
  }
}

export async function previewRevertSessionApi(
  baseUrl: string,
  sessionId: string,
  userIndex: number,
): Promise<RevertPreviewResult> {
  const res = await authFetch(
    `${baseUrl}/api/sessions/${encodeURIComponent(sessionId)}/revert-preview?userIndex=${encodeURIComponent(String(userIndex))}`,
  )
  const data = await res.json().catch(() => null)
  if (!res.ok || !data?.ok) {
    throw new Error(data?.error || `获取撤销预览失败 (HTTP ${res.status})`)
  }
  return {
    userIndex: data.userIndex as number,
    targetText: String(data.targetText ?? ''),
    removedTurns: Number(data.removedTurns ?? 0),
    files: Array.isArray(data.files) ? (data.files as RevertFilePreview[]) : [],
    hasBashAfter: Boolean(data.hasBashAfter),
  }
}

export async function revertSessionApi(
  baseUrl: string,
  sessionId: string,
  userIndex: number,
  restoreFiles: boolean,
): Promise<RevertExecuteResult> {
  const res = await authFetch(`${baseUrl}/api/sessions/${encodeURIComponent(sessionId)}/revert`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ userIndex, restoreFiles }),
  })
  const data = await res.json().catch(() => null)
  if (!res.ok || !data?.ok) {
    throw new Error(data?.error || `撤销回退失败 (HTTP ${res.status})`)
  }
  return {
    sessionId: data.sessionId as string,
    userIndex: data.userIndex as number,
    restoredText: String(data.restoredText ?? ''),
    keptEventsCount: Number(data.keptEventsCount ?? 0),
    filesResult: data.filesResult ?? { restored: [], deleted: [], errors: [] },
  }
}

export async function forkSessionApi(
  baseUrl: string,
  sourceSessionId: string,
  opts: {
    title?: string
    cwd?: string
    agentId?: string
    upToTurn?: { kind: 'user' | 'assistant'; userIndex: number }
  } = {},
): Promise<{ sessionId: string; title: string; cwd: string }> {
  const res = await authFetch(`${baseUrl}/api/sessions/${encodeURIComponent(sourceSessionId)}/fork`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(opts),
  })
  const data = await res.json()
  if (!data.ok) throw new Error(data.error || 'Fork 会话失败')
  return { sessionId: data.sessionId as string, title: data.title as string, cwd: data.cwd as string }
}

/** 流式上传附件到 runtime（~/.mutark/uploads/<sessionId>/），避免大文件 base64 撑爆内存与 WebSocket */
export async function uploadAttachmentFile(
  baseUrl: string,
  sessionId: string,
  file: File,
): Promise<{ path: string; name: string; size: number; mimeType: string }> {
  const q = new URLSearchParams({
    sessionId,
    name: file.name,
    mimeType: file.type || 'application/octet-stream',
  })
  const res = await authFetch(`${baseUrl}/api/uploads?${q.toString()}`, {
    method: 'POST',
    headers: { 'content-type': file.type || 'application/octet-stream' },
    body: file,
  })
  const data = await res.json()
  if (!data.ok || !data.path) throw new Error(data.error || '附件上传失败')
  return {
    path: data.path as string,
    name: (data.name as string) || file.name,
    size: Number(data.size ?? file.size),
    mimeType: (data.mimeType as string) || file.type || 'application/octet-stream',
  }
}

// ---------------------------------------------------------------------------
// 定时任务（Scheduled Tasks）
// ---------------------------------------------------------------------------

export interface ScheduledTaskItem {
  id: string
  name: string
  prompt: string
  cron: string
  cwd: string
  permissionMode: string
  model?: string
  hasProvider: boolean
  providerId?: string
  enabled: boolean
  createdAt: number
  updatedAt: number
  lastRunAt?: number
  lastStatus?: 'running' | 'success' | 'failed'
  lastError?: string
  lastSessionId?: string
  nextRunAt?: number | null
}

export interface ScheduledTaskLogItem {
  id: string
  taskId: string
  taskName: string
  trigger: 'schedule' | 'manual'
  startedAt: number
  finishedAt?: number
  durationMs?: number
  status: 'running' | 'success' | 'failed'
  sessionId?: string
  error?: string
}

export async function fetchScheduledTasks(
  baseUrl: string,
): Promise<{ tasks: ScheduledTaskItem[]; logs: ScheduledTaskLogItem[] }> {
  const data = await authJson<{ tasks?: unknown; logs?: unknown; error?: string }>(
    `${baseUrl}/api/scheduled-tasks`,
    {},
    '读取定时任务失败',
  )
  if (data?.error) throw new Error(data.error)
  return {
    tasks: Array.isArray(data?.tasks) ? (data.tasks as ScheduledTaskItem[]) : [],
    logs: Array.isArray(data?.logs) ? (data.logs as ScheduledTaskLogItem[]) : [],
  }
}

export async function createScheduledTask(
  baseUrl: string,
  payload: {
    name: string
    prompt: string
    cron: string
    cwd: string
    permissionMode?: string
    model?: string
    provider?: ProviderInput
    enabled?: boolean
  },
): Promise<ScheduledTaskItem> {
  const res = await authFetch(`${baseUrl}/api/scheduled-tasks`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(payload),
  })
  const data = await res.json()
  if (!data.ok || data.error) throw new Error(data.error || '创建定时任务失败')
  return data.task as ScheduledTaskItem
}

export async function updateScheduledTask(
  baseUrl: string,
  id: string,
  patch: Partial<{
    name: string
    prompt: string
    cron: string
    cwd: string
    permissionMode: string
    model: string
    provider: ProviderInput
    enabled: boolean
  }>,
): Promise<ScheduledTaskItem> {
  const res = await authFetch(`${baseUrl}/api/scheduled-tasks/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(patch),
  })
  const data = await res.json()
  if (!data.ok || data.error) throw new Error(data.error || '更新定时任务失败')
  return data.task as ScheduledTaskItem
}

export async function deleteScheduledTask(baseUrl: string, id: string): Promise<void> {
  const res = await authFetch(`${baseUrl}/api/scheduled-tasks/${encodeURIComponent(id)}`, {
    method: 'DELETE',
  })
  const data = await res.json()
  if (!data.ok || data.error) throw new Error(data.error || '删除定时任务失败')
}

export async function runScheduledTaskNow(
  baseUrl: string,
  id: string,
  provider?: ProviderInput,
): Promise<{ ok: boolean; log?: ScheduledTaskLogItem; error?: string }> {
  const res = await authFetch(`${baseUrl}/api/scheduled-tasks/${encodeURIComponent(id)}/run`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(provider ? { provider } : {}),
  })
  const data = await res.json()
  return {
    ok: !!data.ok,
    log: data.log as ScheduledTaskLogItem | undefined,
    error: data.error as string | undefined,
  }
}

// ---------------------------------------------------------------------------
// 提示词优化（Prompt Optimizer）
// ---------------------------------------------------------------------------

export type PromptOptimizeMode = 'balanced' | 'concise' | 'detailed'

export async function optimizePrompt(
  baseUrl: string,
  payload: {
    requestId?: string
    sessionId?: string | null
    prompt: string
    workDir?: string
    model?: string
    provider?: ProviderInput
  },
  signal?: AbortSignal,
): Promise<{ optimizedPrompt: string; durationMs: number; model: string }> {
  const path = payload.sessionId
    ? `/api/sessions/${encodeURIComponent(payload.sessionId)}/optimize-prompt`
    : '/api/prompt-optimize'
  const res = await authFetch(`${baseUrl}${path}`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({
      requestId: payload.requestId,
      prompt: payload.prompt,
      ...(payload.workDir ? { workDir: payload.workDir } : {}),
      ...(payload.model ? { model: payload.model } : {}),
      ...(payload.provider ? { provider: payload.provider } : {}),
    }),
    signal,
  })
  const data = await res.json()
  if (!res.ok || data.error || !(data.optimizedPrompt || data.optimized)) {
    const err = new Error(data.message || data.error || '提示词优化失败') as Error & { code?: string }
    err.code = data.error
    throw err
  }
  return {
    optimizedPrompt: String(data.optimizedPrompt ?? data.optimized),
    durationMs: Number(data.durationMs ?? 0),
    model: String(data.model ?? ''),
  }
}

export async function cancelOptimizePrompt(
  baseUrl: string,
  requestId: string,
  sessionId?: string | null,
): Promise<void> {
  const path = sessionId
    ? `/api/sessions/${encodeURIComponent(sessionId)}/optimize-prompt/${encodeURIComponent(requestId)}`
    : `/api/prompt-optimize/${encodeURIComponent(requestId)}`
  await authFetch(`${baseUrl}${path}`, { method: 'DELETE' }).catch(() => {})
}

// ---------------------------------------------------------------------------
// 安全与细粒度权限规则（~/.mutark/permission-rules.json，仅本机桌面端可读写）
// ---------------------------------------------------------------------------

export interface PermissionRulesConfig {
  version: 1
  autoAllowSafeReadOnlyBash: boolean
  protectSensitivePaths: boolean
  allow: string[]
  deny: string[]
  ask: string[]
  sensitivePathAllowlist: string[]
  extraStrippedEnvKeys: string[]
  envPassthroughAllowlist: string[]
}

export interface PermissionRulesSnapshot {
  config: PermissionRulesConfig
  path: string
  builtinProtected: {
    hardDeny: string[]
    protectedDefaults: string[]
  }
  alwaysStrippedEnvKeys: string[]
  defaultStrippedEnvKeys: string[]
}

export async function fetchPermissionRulesApi(baseUrl: string): Promise<PermissionRulesSnapshot> {
  return authJson<PermissionRulesSnapshot>(`${baseUrl}/api/permissions/rules`, {}, '读取安全与权限规则失败')
}

export async function savePermissionRulesApi(
  baseUrl: string,
  patch: Partial<PermissionRulesConfig>,
): Promise<PermissionRulesSnapshot> {
  return authJson<PermissionRulesSnapshot>(
    `${baseUrl}/api/permissions/rules`,
    {
      method: 'PUT',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(patch),
    },
    '保存安全与权限规则失败',
  )
}

export async function addPermissionRuleApi(
  baseUrl: string,
  bucket: 'allow' | 'deny' | 'ask',
  rule: string,
): Promise<PermissionRulesSnapshot> {
  return authJson<PermissionRulesSnapshot>(
    `${baseUrl}/api/permissions/rules/add`,
    {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ bucket, rule }),
    },
    '添加权限规则失败',
  )
}

export async function removePermissionRuleApi(
  baseUrl: string,
  bucket: 'allow' | 'deny' | 'ask',
  rule: string,
): Promise<PermissionRulesSnapshot> {
  return authJson<PermissionRulesSnapshot>(
    `${baseUrl}/api/permissions/rules/remove`,
    {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ bucket, rule }),
    },
    '移除权限规则失败',
  )
}
