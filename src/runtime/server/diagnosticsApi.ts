/**
 * 诊断与 Doctor REST API（对齐 cc-haha src/server/api/diagnostics.ts + doctor.ts）
 *
 * 端点：
 *   GET    /api/diagnostics/status               日志目录、保留策略、体积、事件数与损坏行统计
 *   GET    /api/diagnostics/events?limit=100     最近已脱敏的诊断事件
 *   POST   /api/diagnostics/events               上报客户端脱敏诊断事件（窗口异常、卡顿、React 崩溃）
 *   GET    /api/diagnostics/issue-report         分享安全的 Markdown GitHub Issue 报告
 *   POST   /api/diagnostics/export               导出脱敏 .tar.gz 诊断包
 *   POST   /api/diagnostics/open-log-dir         在系统文件管理器打开诊断日志目录
 *   DELETE /api/diagnostics                      清理本地诊断日志与已导出诊断包
 *   GET    /api/diagnostics/local-index          本地 SQLite 派生索引状态
 *   POST   /api/diagnostics/local-index/rebuild  从源 JSONL 重建本地派生索引
 *   GET    /api/doctor/report?cwd=...            只读巡检受保护的用户与项目状态
 *   POST   /api/doctor/repair                    Dry-run 报告（受保护数据不修改）
 */

import type { SessionManager } from './SessionManager.js'
import { DiagnosticsService, type DiagnosticSeverity } from '../diagnostics/service.js'
import { DoctorService } from '../diagnostics/doctor.js'

function isSeverity(v: unknown): v is DiagnosticSeverity {
  return v === 'debug' || v === 'info' || v === 'warn' || v === 'error'
}

function jsonResp(data: unknown, status: number, corsHeaders: Record<string, string>): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      'content-type': 'application/json; charset=utf-8',
      'cache-control': 'no-store',
      ...corsHeaders,
    },
  })
}

async function readJsonBody(req: Request): Promise<Record<string, unknown>> {
  try {
    const parsed = await req.json()
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : {}
  } catch {
    return {}
  }
}

export async function handleDiagnosticsHttp(
  req: Request,
  url: URL,
  corsHeaders: Record<string, string>,
  diagnostics: DiagnosticsService,
  manager: SessionManager,
  isLocalDesktop: boolean,
): Promise<Response | null> {
  const path = url.pathname

  if (!path.startsWith('/api/diagnostics') && !path.startsWith('/api/doctor')) {
    return null
  }

  // 允许客户端上报自身崩溃/卡顿事件；其余敏感诊断/文件/重建端点仅限本机桌面端访问
  const isEventReport = path === '/api/diagnostics/events' && req.method === 'POST'
  if (!isLocalDesktop && !isEventReport) {
    return jsonResp({ error: '仅本机桌面端可访问诊断与 Doctor 功能' }, 403, corsHeaders)
  }

  try {
    if (path === '/api/diagnostics' && req.method === 'DELETE') {
      await diagnostics.clear()
      return jsonResp({ ok: true }, 200, corsHeaders)
    }

    if (path === '/api/diagnostics/status' && req.method === 'GET') {
      return jsonResp(await diagnostics.getStatus(), 200, corsHeaders)
    }

    if (path === '/api/diagnostics/local-index' && req.method === 'GET') {
      return jsonResp(diagnostics.getLocalIndexStatus(manager), 200, corsHeaders)
    }

    if (path === '/api/diagnostics/local-index/rebuild' && req.method === 'POST') {
      return jsonResp(await diagnostics.rebuildLocalIndex(manager), 200, corsHeaders)
    }

    if (path === '/api/diagnostics/events' && req.method === 'GET') {
      const limit = Number.parseInt(url.searchParams.get('limit') || '100', 10)
      const events = await diagnostics.readRecentEvents(Number.isFinite(limit) ? limit : 100)
      return jsonResp({ events }, 200, corsHeaders)
    }

    if (path === '/api/diagnostics/events' && req.method === 'POST') {
      const body = await readJsonBody(req)
      const type =
        typeof body.type === 'string' && body.type.trim()
          ? body.type.trim().slice(0, 128)
          : 'client_diagnostic_event'
      const severity = isSeverity(body.severity) ? body.severity : 'info'
      const summary =
        typeof body.summary === 'string' && body.summary.trim() ? body.summary : type
      const sessionId = typeof body.sessionId === 'string' ? body.sessionId : undefined
      const result = await diagnostics.recordEvent({
        type,
        severity,
        summary,
        sessionId,
        details: body.details,
      })
      if (!result.ok) return jsonResp({ error: result.error }, 500, corsHeaders)
      return jsonResp({ ok: true, eventId: result.event.id }, 200, corsHeaders)
    }

    if (path === '/api/diagnostics/issue-report' && req.method === 'GET') {
      return jsonResp({ report: await diagnostics.buildIssueReport() }, 200, corsHeaders)
    }

    if (path === '/api/diagnostics/export' && req.method === 'POST') {
      return jsonResp({ bundle: await diagnostics.exportBundle(manager) }, 200, corsHeaders)
    }

    if (path === '/api/diagnostics/open-log-dir' && req.method === 'POST') {
      await diagnostics.openLogDir()
      return jsonResp({ ok: true }, 200, corsHeaders)
    }

    if ((path === '/api/doctor' || path === '/api/doctor/report') && req.method === 'GET') {
      const cwd = url.searchParams.get('cwd') || undefined
      const doctor = new DoctorService({ homeDir: diagnostics.getHomeDir(), projectRoot: cwd })
      return jsonResp({ report: await doctor.getReport() }, 200, corsHeaders)
    }

    if (path === '/api/doctor/repair' && req.method === 'POST') {
      const body = await readJsonBody(req)
      const cwd = typeof body.cwd === 'string' ? body.cwd : url.searchParams.get('cwd') || undefined
      const targetIds = Array.isArray(body.targetIds)
        ? body.targetIds.filter((v): v is string => typeof v === 'string' && v.length > 0)
        : undefined
      const doctor = new DoctorService({ homeDir: diagnostics.getHomeDir(), projectRoot: cwd })
      return jsonResp({ result: await doctor.repair(targetIds) }, 200, corsHeaders)
    }

    return jsonResp({ error: `未知的诊断端点：${path}` }, 404, corsHeaders)
  } catch (err) {
    return jsonResp({ error: err instanceof Error ? err.message : String(err) }, 500, corsHeaders)
  }
}
