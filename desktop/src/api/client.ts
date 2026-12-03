/** REST 客户端 —— 创建/列出会话 */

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
  const res = await fetch(`${baseUrl}/api/sessions/${encodeURIComponent(sessionId)}/restore`, { method: 'POST' })
  const data = (await res.json()) as { ok: boolean }
  return !!data.ok
}

/** 更新会话元信息（标题/消息数） */
export async function updateSessionMeta(
  baseUrl: string,
  sessionId: string,
  meta: { title?: string; messageCount?: number },
): Promise<void> {
  await fetch(`${baseUrl}/api/sessions/${encodeURIComponent(sessionId)}`, {
    method: 'PATCH',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(meta),
  }).catch(() => {})
}

/** 删除会话 */
export async function deleteSession(baseUrl: string, sessionId: string): Promise<void> {
  await fetch(`${baseUrl}/api/sessions/${encodeURIComponent(sessionId)}`, { method: 'DELETE' }).catch(() => {})
}

/** 导出会话为 Markdown 文本 */
export async function exportSessionMarkdown(baseUrl: string, sessionId: string): Promise<string> {
  const res = await fetch(`${baseUrl}/api/sessions/${encodeURIComponent(sessionId)}/export`)
  const data = (await res.json()) as { markdown: string }
  return data.markdown ?? ''
}

export async function createSession(
  baseUrl: string,
  body: { cwd: string; provider: ProviderInput; systemPrompt?: string; model?: string; permissionMode?: string },
): Promise<string> {
  const res = await fetch(`${baseUrl}/api/sessions`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
  })
  if (!res.ok) throw new Error(await res.text())
  const data = (await res.json()) as { sessionId: string }
  return data.sessionId
}

export async function listSessions(baseUrl: string): Promise<SessionRow[]> {
  const res = await fetch(`${baseUrl}/api/sessions`)
  return (await res.json()) as SessionRow[]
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
  const res = await fetch(`${baseUrl}/api/swarm/${encodeURIComponent(sessionId)}?${qs}`)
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
  const res = await fetch(`${baseUrl}/api/swarm/${encodeURIComponent(sessionId)}/messages?${qs}`)
  if (!res.ok) throw new Error(`swarm messages 失败: ${res.status}`)
  return (await res.json()) as never
}

export async function fetchSwarmRaw(baseUrl: string, sessionId: string, file: string): Promise<string> {
  const res = await fetch(`${baseUrl}/api/swarm/${encodeURIComponent(sessionId)}/raw?file=${encodeURIComponent(file)}`)
  if (!res.ok) throw new Error(`raw 读取失败: ${res.status}`)
  return res.text()
}

export function swarmFrameUrl(baseUrl: string, sessionId: string, path: string): string {
  return `${baseUrl}/api/swarm/${encodeURIComponent(sessionId)}/frame?path=${encodeURIComponent(path)}`
}

export function swarmViewHtmlUrl(baseUrl: string, sessionId: string): string {
  return `${baseUrl}/api/swarm/${encodeURIComponent(sessionId)}/view.html`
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
  const res = await fetch(`${baseUrl}/api/providers/presets`)
  return (await res.json()) as ProviderPreset[]
}

export async function fetchModels(
  baseUrl: string,
  body: ProbeBody,
): Promise<{ ok: boolean; models: string[]; error?: string; contextWindows?: Record<string, number> }> {
  const res = await fetch(`${baseUrl}/api/providers/models`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
  })
  return (await res.json()) as any
}

export async function testProvider(
  baseUrl: string,
  body: ProbeBody,
): Promise<{ ok: boolean; latencyMs?: number; error?: string; sample?: string }> {
  const res = await fetch(`${baseUrl}/api/providers/test`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
  })
  return (await res.json()) as any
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

export async function fetchTree(baseUrl: string, sessionId: string, path = '.', depth = 2): Promise<TreeNode[]> {
  const res = await fetch(`${baseUrl}/api/fs/tree?sessionId=${encodeURIComponent(sessionId)}&path=${encodeURIComponent(path)}&depth=${depth}`)
  const data = await res.json()
  if (data.error) throw new Error(data.error)
  return data.tree as TreeNode[]
}

export async function fetchFile(baseUrl: string, sessionId: string, path: string): Promise<FileContent> {
  const res = await fetch(`${baseUrl}/api/fs/file?sessionId=${encodeURIComponent(sessionId)}&path=${encodeURIComponent(path)}`)
  const data = await res.json()
  if (data.error) throw new Error(data.error)
  return data as FileContent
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
  const res = await fetch(`${baseUrl}/api/trajectory?sessionId=${encodeURIComponent(sessionId)}`)
  const data = await res.json()
  if (data.error) throw new Error(data.error)
  return data as TrajectoryData
}
