import { afterEach, beforeEach, describe, expect, test } from 'bun:test'
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { gunzipSync } from 'node:zlib'
import { DiagnosticsService } from '../src/runtime/diagnostics/service.js'
import { DoctorService } from '../src/runtime/diagnostics/doctor.js'
import { redactDiagnosticText } from '../src/runtime/diagnostics/redaction.js'
import { buildDiagnosticsIssueReport, projectDiagnosticEventForSharing } from '../src/runtime/diagnostics/share.js'
import { handleDiagnosticsHttp } from '../src/runtime/server/diagnosticsApi.js'
import { SessionManager } from '../src/runtime/server/SessionManager.js'
import { startServer } from '../src/runtime/server/index.js'
import { createDiagnosticRateLimiter } from '../desktop/src/lib/diagnosticRateLimit.js'
import { runLocalDoctorRepair, SAFE_DOCTOR_STORAGE_KEYS } from '../desktop/src/lib/doctorRepair.js'

let tempHome = ''
let tempProject = ''

beforeEach(() => {
  tempHome = mkdtempSync(join(tmpdir(), 'mutark-diag-home-'))
  tempProject = mkdtempSync(join(tmpdir(), 'mutark-diag-proj-'))
})

afterEach(() => {
  if (tempHome && existsSync(tempHome)) rmSync(tempHome, { recursive: true, force: true })
  if (tempProject && existsSync(tempProject)) rmSync(tempProject, { recursive: true, force: true })
})

describe('Diagnostics redaction & share projection', () => {
  test('masks API keys, bearer tokens, cookies, and query secrets', () => {
    const raw =
      'Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abc.def ' +
      'key=sk-ant-api03-secretvalue1234567890 openai=sk-proj-abcdef1234567890123456 ' +
      'url=https://example.com/v1?api_key=supersecret123&ok=1 Cookie: sid=xyz987'
    const redacted = redactDiagnosticText(raw)
    expect(redacted).not.toContain('eyJhbGciOiJIUzI1Ni')
    expect(redacted).not.toContain('sk-ant-api03-secretvalue1234567890')
    expect(redacted).not.toContain('sk-proj-abcdef1234567890123456')
    expect(redacted).not.toContain('supersecret123')
    expect(redacted).not.toContain('sid=xyz987')
    expect(redacted).toContain('[REDACTED]')
  })

  test('projects events for sharing by keeping only safe scalar telemetry and stripping secrets/prompts', () => {
    const projected = projectDiagnosticEventForSharing({
      id: 'ev-1',
      timestamp: '2026-12-28T10:00:00.000Z',
      type: 'client_event_loop_stall',
      severity: 'warn',
      summary: 'Error with sk-ant-api03-secret123456789012345',
      details: {
        prompt: 'my private chat prompt',
        apiKey: 'sk-live-secret',
        lagMs: 612.5,
        status: 500,
      },
    })
    expect(projected.details).toEqual({ lagMs: 612.5, status: 500 })
    expect(JSON.stringify(projected)).not.toContain('my private chat prompt')
    expect(JSON.stringify(projected)).not.toContain('sk-live-secret')
    expect(JSON.stringify(projected)).not.toContain('sk-ant-api03-secret123456789012345')
    expect(projected.omittedFields).toContain('summary')
    expect(projected.omittedFields).toContain('details.prompt')
    expect(projected.omittedFields).toContain('details.apiKey')
  })

  test('builds sanitized Markdown issue report', () => {
    const md = buildDiagnosticsIssueReport({
      generatedAt: '2026-12-28T10:00:00.000Z',
      appInfo: { appVersion: '0.1.0', platform: 'win32', arch: 'x64' },
      providersSummary: {
        activeId: 'p1',
        providers: [
          {
            id: 'p1',
            name: 'Claude',
            apiFormat: 'anthropic',
            apiKey: 'sk-ant-never-leak-this-value',
            baseUrl: { hostname: 'api.anthropic.com' },
            models: { default: 'claude-sonnet-4' },
          },
        ],
      },
      events: [],
      corruptLineCount: 2,
    })
    expect(md).toContain('## 问题描述')
    expect(md).toContain('## 运行环境')
    expect(md).toContain('App: Mutark 0.1.0')
    expect(md).toContain('api.anthropic.com')
    expect(md).not.toContain('sk-ant-never-leak-this-value')
    expect(md).toContain('Corrupt diagnostic lines: 2')
  })
})

describe('DiagnosticsService persistence, export, and local index rebuild', () => {
  test('records redacted events, counts corrupt lines, exports valid tar.gz, and clears', async () => {
    const svc = new DiagnosticsService({ homeDir: tempHome })
    const res = await svc.recordEvent({
      type: 'unit_test_error',
      severity: 'error',
      summary: `Failed at ${join(tempHome, 'secret.txt')} with Bearer topsecret999999`,
      details: { apiKey: 'sk-1234567890abcdef12345678', code: 500 },
    })
    expect(res.ok).toBe(true)

    // 注入一条损坏行，验证物理行数、完整事件数与损坏行统计
    writeFileSync(svc.getDiagnosticsPath(), readFileSync(svc.getDiagnosticsPath(), 'utf-8') + '{broken-json\n', 'utf-8')

    const status = await svc.getStatus()
    expect(status.eventCount).toBe(1)
    expect(status.physicalLineCount).toBe(2)
    expect(status.corruptLineCount).toBe(1)
    expect(status.recentErrorCount).toBe(1)
    expect(status.totalBytes).toBeGreaterThan(0)

    const events = await svc.readRecentEvents(10)
    expect(events).toHaveLength(1)
    expect(events[0]!.summary).not.toContain('topsecret999999')
    expect(events[0]!.summary).not.toContain(tempHome)
    expect(events[0]!.summary).toContain('~')
    expect((events[0]!.details as Record<string, unknown>).apiKey).toBe('[REDACTED]')

    // 写入含私钥的 provider-catalog，确认导出包不会泄漏私钥
    writeFileSync(
      join(tempHome, '.mutark', 'provider-catalog.json'),
      JSON.stringify({
        defaultId: 'prov-1',
        providers: [
          {
            id: 'prov-1',
            name: 'Test',
            providerId: 'openai',
            apiFormat: 'openai-compat',
            baseURL: 'https://api.openai.com/v1',
            apiKey: 'sk-never-export-into-bundle-987654321',
            defaultModel: 'gpt-5',
          },
        ],
      }),
      'utf-8',
    )

    const bundle = await svc.exportBundle()
    expect(existsSync(bundle.path)).toBe(true)
    expect(bundle.fileName.endsWith('.tar.gz')).toBe(true)
    const tarText = gunzipSync(readFileSync(bundle.path)).toString('utf-8')
    expect(tarText).toContain('README.txt')
    expect(tarText).toContain('app-info.json')
    expect(tarText).toContain('diagnostics.jsonl')
    expect(tarText).toContain('providers-summary.json')
    expect(tarText).toContain('local-index-summary.json')
    expect(tarText).not.toContain('sk-never-export-into-bundle-987654321')
    expect(tarText).not.toContain('topsecret999999')

    await svc.clear()
    const afterClear = await svc.getStatus()
    expect(afterClear.eventCount).toBe(0)
    expect(afterClear.corruptLineCount).toBe(0)
    expect(existsSync(bundle.path)).toBe(false)
  })

  test('detects unindexed session JSONL and rebuilds SQLite index without mutating source JSONL', async () => {
    const mutarkDir = join(tempHome, '.mutark')
    const sessDir = join(mutarkDir, 'sessions', 'sess-unindexed')
    mkdirSync(sessDir, { recursive: true })
    const jsonlPath = join(sessDir, 'events.jsonl')
    const jsonlRaw =
      JSON.stringify({ v: 1, sessionId: 'sess-unindexed', seq: 1, ts: 1700000000000, type: 'user_message', payload: { text: '修复诊断模块' } }) +
      '\n' +
      JSON.stringify({ v: 1, sessionId: 'sess-unindexed', seq: 2, ts: 1700000005000, type: 'assistant_message', payload: { text: '已完成' } }) +
      '\n'
    writeFileSync(jsonlPath, jsonlRaw, 'utf-8')

    const mgr = new SessionManager(mutarkDir)
    const svc = new DiagnosticsService({ homeDir: tempHome })
    try {
      const before = svc.getLocalIndexStatus(mgr)
      expect(before.discovered).toBe(1)
      expect(before.indexed).toBe(0)
      expect(before.degradedSources).toBe(1)
      expect(before.state).toBe('degraded')

      const after = await svc.rebuildLocalIndex(mgr)
      expect(after.discovered).toBe(1)
      expect(after.indexed).toBe(1)
      expect(after.degradedSources).toBe(0)
      expect(after.state).toBe('ready')
      expect(after.databaseBytes).toBeGreaterThan(0)

      const row = mgr.getIndexDb().getSession('sess-unindexed')
      expect(row?.title).toBe('修复诊断模块')
      expect(row?.lastSeq).toBe(2)
      expect(row?.messageCount).toBe(2)
      // 源 JSONL 逐字节保持不变
      expect(readFileSync(jsonlPath, 'utf-8')).toBe(jsonlRaw)
    } finally {
      await mgr.shutdown()
    }
  })
})

describe('DoctorService read-only inspection & path sanitization', () => {
  test('classifies healthy, not_configured, invalid_json, invalid_schema, invalid_jsonl and never mutates on repair', async () => {
    const mutarkDir = join(tempHome, '.mutark')
    mkdirSync(join(mutarkDir, 'sessions', 's-bad'), { recursive: true })
    mkdirSync(join(tempProject, '.mutark', 'skills'), { recursive: true })

    writeFileSync(join(mutarkDir, 'runtime-settings.json'), JSON.stringify({ proxyMode: 'system' }), 'utf-8')
    writeFileSync(join(mutarkDir, 'terminal-config.json'), '{not-valid-json', 'utf-8')
    writeFileSync(join(mutarkDir, 'provider-catalog.json'), JSON.stringify({ nope: true }), 'utf-8')
    writeFileSync(
      join(mutarkDir, 'sessions', 's-bad', 'events.jsonl'),
      `${JSON.stringify({ seq: 1 })}\n{broken-line\n`,
      'utf-8',
    )
    writeFileSync(join(tempProject, '.mutark', 'settings.json'), JSON.stringify({ ok: true }), 'utf-8')

    const doctor = new DoctorService({ homeDir: tempHome, projectRoot: tempProject })
    const report = await doctor.getReport()

    const byId = new Map(report.items.map(i => [i.id, i]))
    expect(byId.get('runtime-settings')?.status).toBe('ok')
    expect(byId.get('terminal-config')?.status).toBe('invalid_json')
    expect(byId.get('provider-catalog')?.status).toBe('invalid_schema')
    expect(byId.get('scheduled-tasks')?.status).toBe('not_configured')
    expect(byId.get('project-settings')?.status).toBe('ok')
    expect(byId.get('project-skills')?.status).toBe('ok')

    const sessionItem = report.items.find(i => i.id.startsWith('session-jsonl:'))
    expect(sessionItem?.status).toBe('invalid_jsonl')
    expect(sessionItem?.invalidLineCount).toBe(1)

    // 路径全部脱敏，绝不暴露宿主机真实路径
    for (const item of report.items) {
      expect(item.path).not.toContain(tempHome)
      expect(item.path).not.toContain(tempProject)
      expect(item.protected).toBe(true)
    }

    expect(report.summary.invalidCount).toBe(3)
    expect(report.summary.protectedCount).toBe(report.summary.total)

    // dry-run repair 绝不改写任何文件
    const repair = await doctor.repair()
    expect(repair.dryRun).toBe(true)
    expect(repair.mutated).toBe(false)
    expect(repair.operations).toHaveLength(0)
    expect(readFileSync(join(mutarkDir, 'terminal-config.json'), 'utf-8')).toBe('{not-valid-json')
  })
})

describe('Diagnostics HTTP API & local-desktop security boundary', () => {
  test('blocks non-local access to sensitive endpoints while allowing client event reporting', async () => {
    const svc = new DiagnosticsService({ homeDir: tempHome })
    const mgr = new SessionManager(join(tempHome, '.mutark'))
    try {
      const statusBlocked = await handleDiagnosticsHttp(
        new Request('http://127.0.0.1/api/diagnostics/status'),
        new URL('http://127.0.0.1/api/diagnostics/status'),
        {},
        svc,
        mgr,
        false,
      )
      expect(statusBlocked?.status).toBe(403)

      const doctorBlocked = await handleDiagnosticsHttp(
        new Request('http://127.0.0.1/api/doctor/report'),
        new URL('http://127.0.0.1/api/doctor/report'),
        {},
        svc,
        mgr,
        false,
      )
      expect(doctorBlocked?.status).toBe(403)

      const reportAllowed = await handleDiagnosticsHttp(
        new Request('http://127.0.0.1/api/diagnostics/events', {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ type: 'mobile_client_error', severity: 'warn', summary: 'test lag' }),
        }),
        new URL('http://127.0.0.1/api/diagnostics/events'),
        {},
        svc,
        mgr,
        false,
      )
      expect(reportAllowed?.status).toBe(200)
    } finally {
      await mgr.shutdown()
    }
  })

  test('serves full diagnostics and doctor endpoints over authenticated local server', async () => {
    const token = 'test-diag-token-123'
    const server = startServer({ token, h5HomeDir: tempHome })
    const base = `http://127.0.0.1:${server.port}`
    const headers = { authorization: `Bearer ${token}`, 'content-type': 'application/json' }
    try {
      const postRes = await fetch(`${base}/api/diagnostics/events`, {
        method: 'POST',
        headers,
        body: JSON.stringify({ type: 'e2e_test', severity: 'warn', summary: 'hello diagnostics' }),
      })
      expect(postRes.status).toBe(200)

      const statusRes = await fetch(`${base}/api/diagnostics/status`, { headers })
      expect(statusRes.status).toBe(200)
      const statusJson = (await statusRes.json()) as { eventCount: number }
      expect(statusJson.eventCount).toBeGreaterThanOrEqual(1)

      const issueRes = await fetch(`${base}/api/diagnostics/issue-report`, { headers })
      expect(issueRes.status).toBe(200)
      const issueJson = (await issueRes.json()) as { report: string }
      expect(issueJson.report).toContain('## 运行环境')
      expect(issueJson.report).toContain('e2e_test')

      const doctorRes = await fetch(`${base}/api/doctor/report?cwd=${encodeURIComponent(tempProject)}`, { headers })
      expect(doctorRes.status).toBe(200)
      const doctorJson = (await doctorRes.json()) as { report: { items: unknown[]; summary: { total: number } } }
      expect(doctorJson.report.summary.total).toBeGreaterThan(0)

      const repairRes = await fetch(`${base}/api/doctor/repair`, {
        method: 'POST',
        headers,
        body: JSON.stringify({ cwd: tempProject }),
      })
      expect(repairRes.status).toBe(200)
      const repairJson = (await repairRes.json()) as { result: { dryRun: boolean; mutated: boolean } }
      expect(repairJson.result.dryRun).toBe(true)
      expect(repairJson.result.mutated).toBe(false)

      const clearRes = await fetch(`${base}/api/diagnostics`, { method: 'DELETE', headers })
      expect(clearRes.status).toBe(200)
    } finally {
      server.stop(true)
    }
  })
})

describe('Frontend diagnostics utilities parity', () => {
  test('createDiagnosticRateLimiter enforces cooldown and reports suppressed count', () => {
    let now = 1000
    const limit = createDiagnosticRateLimiter(10_000)
    expect(limit('err:a', now)).toEqual({ report: true, suppressedSinceLast: 0 })
    now += 2_000
    expect(limit('err:a', now)).toEqual({ report: false, suppressedSinceLast: 1 })
    now += 2_000
    expect(limit('err:a', now)).toEqual({ report: false, suppressedSinceLast: 2 })
    now += 7_000
    expect(limit('err:a', now)).toEqual({ report: true, suppressedSinceLast: 2 })
  })

  test('runLocalDoctorRepair only clears safe UI keys and preserves protected provider/token keys', () => {
    const backing = new Map<string, string>([
      [SAFE_DOCTOR_STORAGE_KEYS[0]!, 'dark'],
      ['mutark.providers', '[{"id":"p1","apiKey":"secret"}]'],
      ['mutark.runtime.token', 'keep-me'],
    ])
    const fakeStorage = {
      getItem: (k: string) => backing.get(k) ?? null,
      removeItem: (k: string) => { backing.delete(k) },
    } as unknown as Storage

    const res = runLocalDoctorRepair(fakeStorage)
    expect(res.removedKeys).toEqual([SAFE_DOCTOR_STORAGE_KEYS[0]!])
    expect(backing.has(SAFE_DOCTOR_STORAGE_KEYS[0]!)).toBe(false)
    expect(backing.get('mutark.providers')).toBe('[{"id":"p1","apiKey":"secret"}]')
    expect(backing.get('mutark.runtime.token')).toBe('keep-me')
  })
})
