/**
 * 诊断与 Doctor REST 客户端（对齐 cc-haha desktop/src/api/diagnostics.ts + doctor.ts）
 */

import { authFetch, authJson, getRuntimeBaseUrl } from './client'

export type DiagnosticSeverity = 'debug' | 'info' | 'warn' | 'error'

export interface DiagnosticEvent {
  id: string
  timestamp: string
  type: string
  severity: DiagnosticSeverity
  summary: string
  sessionId?: string
  details?: unknown
}

export interface DiagnosticEventInput {
  type: string
  severity?: DiagnosticSeverity
  summary: string
  sessionId?: string
  details?: unknown
}

export interface DiagnosticsStatus {
  logDir: string
  diagnosticsPath: string
  runtimeErrorsPath: string
  exportDir: string
  retentionDays: number
  maxBytes: number
  totalBytes: number
  storageLimitExceeded: boolean
  eventCount: number
  physicalLineCount: number
  corruptLineCount: number
  recentErrorCount: number
  lastEventAt: string | null
}

export interface DiagnosticsBundle {
  path: string
  fileName: string
  bytes: number
}

export type LocalIndexMode = 'off' | 'shadow' | 'on'
export type LocalIndexState = 'off' | 'building' | 'ready' | 'degraded'

export interface LocalIndexStatus {
  mode: LocalIndexMode
  state: LocalIndexState
  discovered: number
  indexed: number
  degradedSources: number
  databaseBytes: number
  walBytes: number
  lastUpdatedAt: string | null
  lastErrorCode: string | null
}

export type DoctorItemStatus =
  | 'ok'
  | 'not_configured'
  | 'missing'
  | 'invalid_json'
  | 'invalid_jsonl'
  | 'invalid_schema'
  | 'unreadable'

export interface DoctorReportItem {
  id: string
  label: string
  kind: 'json' | 'jsonl' | 'directory'
  scope: 'user' | 'project'
  path: string
  protected: boolean
  exists: boolean
  status: DoctorItemStatus
  bytes: number
  entryCount?: number
  lineCount?: number
  invalidLineCount?: number
  error?: string
}

export interface DoctorReport {
  generatedAt: string
  items: DoctorReportItem[]
  protectedSkips: Array<{ id: string; path: string; reason: 'protected' }>
  summary: {
    total: number
    protectedCount: number
    neutralCount: number
    missingCount: number
    invalidCount: number
  }
}

function resolveBase(baseUrl?: string): string {
  const b = (baseUrl || getRuntimeBaseUrl()).replace(/\/+$/, '')
  return b
}

export const diagnosticsApi = {
  getStatus: (baseUrl?: string) =>
    authJson<DiagnosticsStatus>(`${resolveBase(baseUrl)}/api/diagnostics/status`, {}, '加载诊断状态失败'),

  getLocalIndexStatus: (baseUrl?: string) =>
    authJson<LocalIndexStatus>(`${resolveBase(baseUrl)}/api/diagnostics/local-index`, {}, '获取本地索引状态失败'),

  rebuildLocalIndex: (baseUrl?: string) =>
    authJson<LocalIndexStatus>(
      `${resolveBase(baseUrl)}/api/diagnostics/local-index/rebuild`,
      { method: 'POST' },
      '重建本地索引失败',
    ),

  getEvents: (limit = 100, baseUrl?: string) =>
    authJson<{ events: DiagnosticEvent[] }>(
      `${resolveBase(baseUrl)}/api/diagnostics/events?limit=${limit}`,
      {},
      '加载诊断事件失败',
    ),

  getIssueReport: (baseUrl?: string) =>
    authJson<{ report: string }>(`${resolveBase(baseUrl)}/api/diagnostics/issue-report`, {}, '生成 Issue 报告失败'),

  recordEvent: async (event: DiagnosticEventInput, baseUrl?: string): Promise<void> => {
    const base = resolveBase(baseUrl)
    if (!base) return
    try {
      await authFetch(`${base}/api/diagnostics/events`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify(event),
        signal: AbortSignal.timeout(5_000),
      })
    } catch {
      /* 诊断上报失败静默忽略，绝不打断主流程 */
    }
  },

  exportBundle: (baseUrl?: string) =>
    authJson<{ bundle: DiagnosticsBundle }>(
      `${resolveBase(baseUrl)}/api/diagnostics/export`,
      { method: 'POST', signal: AbortSignal.timeout(60_000) },
      '导出诊断包失败',
    ),

  openLogDir: (baseUrl?: string) =>
    authJson<{ ok: true }>(
      `${resolveBase(baseUrl)}/api/diagnostics/open-log-dir`,
      { method: 'POST' },
      '打开诊断目录失败',
    ),

  clear: (baseUrl?: string) =>
    authJson<{ ok: true }>(
      `${resolveBase(baseUrl)}/api/diagnostics`,
      { method: 'DELETE' },
      '清理诊断日志失败',
    ),

  runDoctor: (cwd?: string, baseUrl?: string) => {
    const q = cwd ? `?cwd=${encodeURIComponent(cwd)}` : ''
    return authJson<{ report: DoctorReport }>(
      `${resolveBase(baseUrl)}/api/doctor/report${q}`,
      { signal: AbortSignal.timeout(5_000) },
      '运行 Doctor 失败',
    )
  },
}
