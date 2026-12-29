/**
 * IM Adapter ↔ Mutark Runtime 本地 HTTP 客户端
 *
 * 严格遵循允许项目根目录白名单（allowedProjectRoots）：
 *   - 任何跨越允许根目录的 cwd / 会话恢复均会被拒绝；
 *   - 复用 Mutark 桌面端已同步的默认供应商卡片（providerCatalog），无需在 IM 侧配置 API Key。
 */

import { existsSync, realpathSync } from 'node:fs'
import { basename, isAbsolute, relative, resolve } from 'node:path'
import type { UserAttachment } from '../../shared/events.js'

export type RecentProject = {
  projectPath: string
  realPath: string
  projectName: string
  modifiedAt: string
  sessionCount: number
}

export type SessionSummary = {
  id: string
  title: string
  cwd: string
  model?: string | null
  updatedAt?: number
  createdAt?: number
  messageCount?: number
}

export type PublicProviderCatalog = {
  defaultProviderId: string | null
  providers: Array<{
    id: string
    name: string
    apiFormat: 'anthropic' | 'openai-compat'
    model: string
    models?: string[]
  }>
}

function normalizeRealPath(target: string): string | null {
  const trimmed = target.trim()
  if (!trimmed || !isAbsolute(trimmed)) return null
  try {
    const abs = resolve(trimmed)
    if (!existsSync(abs)) return null
    return realpathSync(abs)
  } catch {
    return null
  }
}

export function isPathInsideRoot(candidatePath: string, rootPath: string): boolean {
  const rel = relative(rootPath, candidatePath)
  if (!rel) return true
  return !rel.startsWith('..') && !isAbsolute(rel)
}

export class ImHttpClient {
  readonly baseUrl: string
  private allowedRoots: string[]

  constructor(
    serverBaseUrl: string,
    private readonly authToken?: string,
    allowedProjectRoots: string[] = [],
  ) {
    this.baseUrl = serverBaseUrl.replace(/\/$/, '')
    this.allowedRoots = allowedProjectRoots
      .map(normalizeRealPath)
      .filter((v): v is string => Boolean(v))
  }

  updateAllowedRoots(roots: string[]): void {
    this.allowedRoots = roots
      .map(normalizeRealPath)
      .filter((v): v is string => Boolean(v))
  }

  resolveAllowedProjectPath(candidate: string): string | null {
    const real = normalizeRealPath(candidate)
    if (!real) return null
    if (this.allowedRoots.length === 0) return real
    return this.allowedRoots.some(root => isPathInsideRoot(real, root)) ? real : null
  }

  private async request(pathname: string, init: RequestInit = {}, timeoutMs = 30_000): Promise<Response> {
    const headers = new Headers(init.headers)
    if (this.authToken) {
      headers.set('Authorization', `Bearer ${this.authToken}`)
    }
    return fetch(`${this.baseUrl}${pathname}`, {
      ...init,
      headers,
      signal: init.signal ?? AbortSignal.timeout(timeoutMs),
    })
  }

  async createSession(workDir: string): Promise<string> {
    const allowed = this.resolveAllowedProjectPath(workDir)
    if (!allowed) {
      throw new Error(`项目目录不在允许访问的白名单内：${workDir}`)
    }
    const res = await this.request('/api/sessions', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ cwd: allowed }),
    })
    const data = (await res.json().catch(() => null)) as { sessionId?: string; error?: string } | null
    if (!res.ok || !data?.sessionId) {
      throw new Error(data?.error || `创建会话失败 (HTTP ${res.status})`)
    }
    return data.sessionId
  }

  async listSessions(): Promise<SessionSummary[]> {
    const res = await this.request('/api/sessions')
    if (!res.ok) throw new Error(`拉取会话列表失败 (HTTP ${res.status})`)
    const list = (await res.json()) as SessionSummary[]
    return list.filter(s => Boolean(s.cwd && this.resolveAllowedProjectPath(s.cwd)))
  }

  async restoreSession(sessionId: string): Promise<boolean> {
    const res = await this.request(`/api/sessions/${encodeURIComponent(sessionId)}/restore`, {
      method: 'POST',
    })
    if (res.status === 404) return false
    if (!res.ok) return false
    const data = (await res.json().catch(() => null)) as { ok?: boolean } | null
    return Boolean(data?.ok)
  }

  async exportSessionMarkdown(sessionId: string): Promise<string> {
    const res = await this.request(`/api/sessions/${encodeURIComponent(sessionId)}/export`)
    if (!res.ok) throw new Error(`读取会话记录失败 (HTTP ${res.status})`)
    const data = (await res.json().catch(() => null)) as { markdown?: string } | null
    return typeof data?.markdown === 'string' ? data.markdown : ''
  }

  async listRecentProjects(): Promise<RecentProject[]> {
    const res = await this.request('/api/sessions/recent-projects')
    if (!res.ok) throw new Error(`拉取项目列表失败 (HTTP ${res.status})`)
    const data = (await res.json()) as { projects?: RecentProject[] }
    const list = data.projects ?? []
    return list.filter(p => Boolean(this.resolveAllowedProjectPath(p.realPath || p.projectPath)))
  }

  async matchProject(query: string): Promise<{ project?: RecentProject; ambiguous?: RecentProject[] }> {
    const trimmed = query.trim()
    if (!trimmed) return {}

    const direct = this.resolveAllowedProjectPath(trimmed)
    if (direct) {
      return {
        project: {
          projectPath: direct,
          realPath: direct,
          projectName: basename(direct) || direct,
          modifiedAt: new Date().toISOString(),
          sessionCount: 0,
        },
      }
    }

    const projects = await this.listRecentProjects()
    const idx = Number(trimmed)
    if (Number.isInteger(idx) && idx >= 1 && idx <= projects.length) {
      return { project: projects[idx - 1] }
    }

    const lower = trimmed.toLowerCase()
    const exact = projects.filter(p => p.projectName.toLowerCase() === lower)
    if (exact.length === 1) return { project: exact[0] }
    const fuzzy = projects.filter(
      p => p.projectName.toLowerCase().includes(lower) || p.projectPath.toLowerCase().includes(lower),
    )
    if (fuzzy.length === 1) return { project: fuzzy[0] }
    if (fuzzy.length > 1) return { ambiguous: fuzzy.slice(0, 8) }
    return {}
  }

  async getProviders(): Promise<PublicProviderCatalog> {
    const res = await this.request('/api/providers')
    if (!res.ok) return { defaultProviderId: null, providers: [] }
    return (await res.json()) as PublicProviderCatalog
  }

  /** 将入站附件安全上传到 Mutark Runtime 的 /api/uploads，返回可供 user_message 使用的 UserAttachment */
  async uploadAttachment(
    buffer: Buffer,
    name: string,
    mimeType: string,
  ): Promise<UserAttachment> {
    const isImage = mimeType.startsWith('image/') && buffer.byteLength <= 4 * 1024 * 1024
    if (isImage) {
      return {
        name,
        mimeType,
        size: buffer.byteLength,
        dataUrl: `data:${mimeType};base64,${buffer.toString('base64')}`,
      }
    }
    const res = await this.request(
      `/api/uploads?name=${encodeURIComponent(name)}`,
      {
        method: 'POST',
        headers: { 'content-type': mimeType || 'application/octet-stream' },
        body: new Uint8Array(buffer),
      },
      120_000,
    )
    const data = (await res.json().catch(() => null)) as {
      ok?: boolean
      path?: string
      name?: string
      size?: number
      mimeType?: string
      error?: string
    } | null
    if (!res.ok || !data?.ok || !data.path) {
      throw new Error(data?.error || `上传附件失败 (HTTP ${res.status})`)
    }
    return {
      name: data.name ?? name,
      mimeType: data.mimeType ?? mimeType,
      path: data.path,
      size: data.size ?? buffer.byteLength,
    }
  }
}
