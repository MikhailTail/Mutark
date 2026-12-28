/**
 * 设置 → 诊断（完整对齐 cc-haha DiagnosticsSettings + DoctorPanel + LocalIndexPanel）
 *
 * 包含：
 *   1. 顶部指标概览（日志大小 / 完整事件 / 当前可见 / 24h 警告 / 保留策略 7 天 / 50 MB）+ 损坏行/超限横幅
 *   2. 本地索引面板（状态点、已索引来源、降级来源、数据库/WAL 大小、最后更新、错误代码 + 确认后重建本地索引）
 *   3. Doctor 巡检与安全 UI 状态重置面板（只读巡检受保护配置与会话 JSONL，绝不改动用户数据；安全白名单 UI 重置）
 *   4. 日志目录与导出工具栏（打开目录 / 导出脱敏 .tar.gz 诊断包 / 复制错误摘要 / 复制 Markdown Issue 报告 / 清理日志）
 *   5. 最近事件列表（按严重程度分色、复制事件 ID、折叠详情 JSON、脱敏说明）
 *   6. 完整中间态并发竞态守卫（loadRequestId / localIndexReadId / localIndexMutationGeneration / rebuildInFlight / cwd 切换丢弃过期响应）
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  diagnosticsApi,
  type DiagnosticEvent,
  type DiagnosticSeverity,
  type DiagnosticsStatus,
  type DoctorItemStatus,
  type DoctorReport,
  type LocalIndexState,
  type LocalIndexStatus,
} from '../../api/diagnostics'
import {
  runLocalDoctorRepair,
  SAFE_DOCTOR_STORAGE_KEYS,
  type LocalDoctorRepairResult,
} from '../../lib/doctorRepair'
import { copyText } from '../../utils/clipboard'
import './diagnostics.css'

function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB']
  let idx = 0
  let v = bytes
  while (v >= 1024 && idx < units.length - 1) {
    v /= 1024
    idx += 1
  }
  return `${idx === 0 ? Math.round(v) : v.toFixed(v < 10 ? 1 : 0)} ${units[idx]}`
}

function formatDetails(details: unknown): string {
  if (details === null || details === undefined) return ''
  if (typeof details === 'string') return details
  try {
    return JSON.stringify(details, null, 2)
  } catch {
    return String(details)
  }
}

function formatEventForCopy(ev: DiagnosticEvent): string {
  const header = `[${ev.timestamp}] ${ev.severity.toUpperCase()} ${ev.type}${ev.sessionId ? ` session=${ev.sessionId}` : ''}`
  const details = formatDetails(ev.details)
  return details ? `${header}: ${ev.summary}\nDetails:\n${details}` : `${header}: ${ev.summary}`
}

const INDEX_STATE_LABEL: Record<LocalIndexState, string> = {
  off: '关闭',
  building: '构建中',
  ready: '就绪',
  degraded: '已降级',
}

const INDEX_STATE_DOT: Record<LocalIndexState, string> = {
  off: '',
  building: 'info',
  ready: 'ok',
  degraded: 'warn',
}

const SEVERITY_CLASS: Record<DiagnosticSeverity, string> = {
  error: 'err',
  warn: 'warn',
  info: 'neutral',
  debug: 'neutral',
}

function doctorStatusLabel(status: DoctorItemStatus): string {
  switch (status) {
    case 'not_configured': return '未配置'
    case 'missing': return '缺失'
    case 'invalid_json': return 'JSON 无效'
    case 'invalid_jsonl': return 'JSONL 无效'
    case 'invalid_schema': return 'Schema 无效'
    case 'unreadable': return '无法读取'
    default: return '健康'
  }
}

export function DiagnosticsTab({ baseUrl, cwd }: { baseUrl: string; cwd?: string }) {
  const [status, setStatus] = useState<DiagnosticsStatus | null>(null)
  const [localIndexStatus, setLocalIndexStatus] = useState<LocalIndexStatus | null>(null)
  const [localIndexUnavailable, setLocalIndexUnavailable] = useState(false)
  const [events, setEvents] = useState<DiagnosticEvent[]>([])
  const [isLoading, setIsLoading] = useState(true)
  const [isExporting, setIsExporting] = useState(false)
  const [isCopyingIssue, setIsCopyingIssue] = useState(false)
  const [isClearing, setIsClearing] = useState(false)
  const [isRebuildingIndex, setIsRebuildingIndex] = useState(false)
  const [rebuildSucceeded, setRebuildSucceeded] = useState(false)
  const [lastExportPath, setLastExportPath] = useState<string | null>(null)
  const [feedback, setFeedback] = useState<{ ok: boolean; text: string } | null>(null)
  const [clearConfirmOpen, setClearConfirmOpen] = useState(false)
  const [rebuildConfirmOpen, setRebuildConfirmOpen] = useState(false)

  // 中间态并发守卫（对齐 cc-haha DiagnosticsSettings）
  const mountedRef = useRef(true)
  const loadRequestIdRef = useRef(0)
  const localIndexReadIdRef = useRef(0)
  const localIndexMutationIdRef = useRef(0)
  const localIndexMutationGenRef = useRef(0)
  const activeLoadCountRef = useRef(0)
  const rebuildInFlightRef = useRef(false)

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      loadRequestIdRef.current += 1
      localIndexReadIdRef.current += 1
      localIndexMutationIdRef.current += 1
      localIndexMutationGenRef.current += 1
    }
  }, [])

  const showFeedback = useCallback((ok: boolean, text: string) => {
    if (!mountedRef.current) return
    setFeedback({ ok, text })
  }, [])

  const load = useCallback(async () => {
    const loadRequestId = ++loadRequestIdRef.current
    const localIndexReadId = ++localIndexReadIdRef.current
    const mutationGen = localIndexMutationGenRef.current
    activeLoadCountRef.current += 1
    if (mountedRef.current) {
      setIsLoading(true)
      setRebuildSucceeded(false)
    }

    try {
      const [diagResult, indexResult] = await Promise.allSettled([
        Promise.all([diagnosticsApi.getStatus(baseUrl), diagnosticsApi.getEvents(100, baseUrl)]),
        diagnosticsApi.getLocalIndexStatus(baseUrl),
      ])
      if (!mountedRef.current) return

      if (loadRequestId === loadRequestIdRef.current) {
        if (diagResult.status === 'fulfilled') {
          const [nextStatus, evRes] = diagResult.value
          setStatus(nextStatus)
          setEvents(evRes.events)
        } else {
          showFeedback(false, diagResult.reason instanceof Error ? diagResult.reason.message : '加载诊断信息失败。')
        }
      }

      const canCommitIndexRead =
        localIndexReadId === localIndexReadIdRef.current &&
        mutationGen === localIndexMutationGenRef.current &&
        !rebuildInFlightRef.current
      if (canCommitIndexRead) {
        if (indexResult.status === 'fulfilled') {
          setLocalIndexStatus(indexResult.value)
          setLocalIndexUnavailable(false)
        } else {
          setLocalIndexStatus(null)
          setLocalIndexUnavailable(true)
        }
      }
    } finally {
      activeLoadCountRef.current = Math.max(0, activeLoadCountRef.current - 1)
      if (mountedRef.current) setIsLoading(activeLoadCountRef.current > 0)
    }
  }, [baseUrl, showFeedback])

  useEffect(() => {
    void load()
  }, [load])

  const recentErrorSummary = useMemo(
    () =>
      events
        .filter(e => e.severity === 'error' || e.severity === 'warn')
        .slice(0, 20)
        .map(formatEventForCopy)
        .join('\n'),
    [events],
  )

  const handleOpenDir = async () => {
    try {
      await diagnosticsApi.openLogDir(baseUrl)
    } catch (err) {
      showFeedback(false, err instanceof Error ? err.message : '打开诊断目录失败。')
    }
  }

  const handleExport = async () => {
    setIsExporting(true)
    try {
      const { bundle } = await diagnosticsApi.exportBundle(baseUrl)
      setLastExportPath(bundle.path)
      showFeedback(true, `已导出诊断包 ${bundle.fileName}（${formatBytes(bundle.bytes)}）`)
      await load()
    } catch (err) {
      showFeedback(false, err instanceof Error ? err.message : '导出诊断包失败。')
    } finally {
      setIsExporting(false)
    }
  }

  const handleCopySummary = async () => {
    const text = recentErrorSummary || '最近没有警告或错误。'
    const ok = await copyText(text)
    showFeedback(ok, ok ? '错误摘要已复制到剪贴板。' : '复制错误摘要失败。')
  }

  const handleCopyIssueReport = async () => {
    setIsCopyingIssue(true)
    try {
      const { report } = await diagnosticsApi.getIssueReport(baseUrl)
      const ok = await copyText(report)
      showFeedback(ok, ok ? '脱敏 Issue 报告（Markdown）已复制。' : '复制 Issue 报告失败。')
    } catch (err) {
      showFeedback(false, err instanceof Error ? err.message : '复制 Issue 报告失败。')
    } finally {
      setIsCopyingIssue(false)
    }
  }

  const handleClear = async () => {
    setIsClearing(true)
    try {
      await diagnosticsApi.clear(baseUrl)
      setEvents([])
      setStatus(await diagnosticsApi.getStatus(baseUrl))
      setLastExportPath(null)
      setClearConfirmOpen(false)
      showFeedback(true, '诊断日志和已导出的诊断包已清理。')
    } catch (err) {
      showFeedback(false, err instanceof Error ? err.message : '清理诊断日志失败。')
    } finally {
      setIsClearing(false)
    }
  }

  const handleRebuildIndex = async () => {
    if (rebuildInFlightRef.current) return
    rebuildInFlightRef.current = true
    const mutationId = ++localIndexMutationIdRef.current
    localIndexMutationGenRef.current += 1
    setIsRebuildingIndex(true)
    setRebuildSucceeded(false)
    try {
      const next = await diagnosticsApi.rebuildLocalIndex(baseUrl)
      if (!mountedRef.current || mutationId !== localIndexMutationIdRef.current) return
      setLocalIndexStatus(next)
      setLocalIndexUnavailable(false)
      setRebuildSucceeded(true)
      setRebuildConfirmOpen(false)
      showFeedback(true, '本地索引已重建，源对话历史未被删除。')
    } catch (err) {
      if (!mountedRef.current || mutationId !== localIndexMutationIdRef.current) return
      showFeedback(false, err instanceof Error ? err.message : '重建本地索引失败。')
    } finally {
      rebuildInFlightRef.current = false
      if (mutationId === localIndexMutationIdRef.current) {
        localIndexMutationGenRef.current += 1
      }
      if (mountedRef.current) setIsRebuildingIndex(false)
    }
  }

  return (
    <section className="settings-section diag-page">
      <div className="diag-header">
        <div>
          <h3 style={{ margin: 0, fontSize: 16 }}>诊断</h3>
          <p className="provider-desc" style={{ marginTop: 4 }}>
            记录服务端、CLI 与客户端的启动、异常与卡顿事件，提供本地索引维护与只读 Doctor 巡检，便于复现和定位问题。
          </p>
        </div>
        <button
          type="button"
          className="settings-btn"
          disabled={isLoading || isRebuildingIndex}
          onClick={() => void load()}
        >
          {isLoading ? '加载中…' : '↻ 刷新'}
        </button>
      </div>

      {feedback && (
        <div className={`diag-banner ${feedback.ok ? 'ok' : 'err'}`} role="status">
          <span>{feedback.ok ? '✓' : '✗'}</span>
          <span>{feedback.text}</span>
        </div>
      )}

      {/* 1. 顶部指标概览 */}
      <div className="diag-card">
        <div className="diag-block">
          <dl className="diag-metrics-grid">
            <div className="diag-metric">
              <dt>日志大小</dt>
              <dd>{status ? formatBytes(status.totalBytes) : '-'}</dd>
            </div>
            <div className="diag-metric">
              <dt>完整事件</dt>
              <dd>{status ? `${status.eventCount} 个完整事件` : '-'}</dd>
            </div>
            <div className="diag-metric">
              <dt>当前可见</dt>
              <dd>{`${events.length} 个可见事件`}</dd>
            </div>
            <div className="diag-metric">
              <dt>24h 警告</dt>
              <dd>{status ? String(status.recentErrorCount) : '-'}</dd>
            </div>
            <div className="diag-metric">
              <dt>保留策略</dt>
              <dd>{status ? `${status.retentionDays} 天 / ${formatBytes(status.maxBytes)}` : '-'}</dd>
            </div>
          </dl>
        </div>
      </div>

      {status && status.corruptLineCount > 0 && (
        <div className="diag-banner warn" role="alert">
          <span>⚠</span>
          <span>
            检测到 {status.corruptLineCount} 条损坏诊断记录。当前诊断文件包含 {status.physicalLineCount}{' '}
            个物理行，事件总数和最近记录可能不完整。
          </span>
        </div>
      )}

      {status?.storageLimitExceeded && (
        <div className="diag-banner warn" role="alert">
          <span>⚠</span>
          <span>诊断目录暂时超出保留体积目标，旧分段在下次清理周期或导出后会自动裁剪。</span>
        </div>
      )}

      {/* 2. 本地索引面板 */}
      <div>
        <div className="diag-section-head">
          <div>
            <h4>本地索引</h4>
            <p>可重建的 SQLite 本地派生投影，用于加速会话历史和诊断读取。</p>
          </div>
          <button
            type="button"
            className="settings-btn"
            disabled={localIndexUnavailable || isRebuildingIndex}
            onClick={() => setRebuildConfirmOpen(true)}
          >
            {isRebuildingIndex ? '重建中…' : '重建本地索引'}
          </button>
        </div>
        <div className="diag-card">
          {localIndexStatus ? (
            <div className="diag-block">
              <dl className="diag-metrics-grid">
                <div className="diag-metric">
                  <dt>状态</dt>
                  <dd style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                    <span className={`diag-dot ${INDEX_STATE_DOT[localIndexStatus.state]}`} />
                    <span>{INDEX_STATE_LABEL[localIndexStatus.state]}</span>
                  </dd>
                </div>
                <div className="diag-metric">
                  <dt>已索引来源</dt>
                  <dd>{`${localIndexStatus.indexed} / ${localIndexStatus.discovered}`}</dd>
                </div>
                <div className="diag-metric">
                  <dt>降级来源</dt>
                  <dd>{String(localIndexStatus.degradedSources)}</dd>
                </div>
                <div className="diag-metric">
                  <dt>数据库</dt>
                  <dd>{formatBytes(localIndexStatus.databaseBytes)}</dd>
                </div>
                <div className="diag-metric">
                  <dt>WAL</dt>
                  <dd>{formatBytes(localIndexStatus.walBytes)}</dd>
                </div>
                <div className="diag-metric">
                  <dt>最后更新</dt>
                  <dd>{localIndexStatus.lastUpdatedAt ? new Date(localIndexStatus.lastUpdatedAt).toLocaleString() : '从未'}</dd>
                </div>
                <div className="diag-metric">
                  <dt>错误代码</dt>
                  <dd className={localIndexStatus.lastErrorCode ? 'mono' : ''}>
                    {localIndexStatus.lastErrorCode ?? '无'}
                  </dd>
                </div>
              </dl>
            </div>
          ) : (
            <div className="diag-block" style={{ fontSize: 12, color: 'var(--dim)' }}>
              {localIndexUnavailable ? '暂时无法获取本地索引状态，现有诊断功能仍可使用。' : '加载中…'}
            </div>
          )}

          {localIndexStatus?.state === 'degraded' && (
            <div className="diag-block">
              <div className="diag-banner info">
                <span>ℹ</span>
                <span>本地索引存在未同步或降级来源，点击「重建本地索引」可安全从 JSONL 重新投影。</span>
              </div>
            </div>
          )}

          {rebuildSucceeded && (
            <div className="diag-block">
              <div className="diag-banner ok">
                <span>✓</span>
                <span>本地索引已重建，源对话历史未被删除。</span>
              </div>
            </div>
          )}
        </div>
      </div>

      {/* 3. Doctor 巡检与安全 UI 状态重置 */}
      <DoctorPanel baseUrl={baseUrl} cwd={cwd} onFeedback={showFeedback} />

      {/* 4. 日志目录与操作栏 */}
      <div className="diag-card">
        <div className="diag-block" style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12 }}>
          <div style={{ minWidth: 0 }}>
            <div style={{ fontSize: 13, fontWeight: 500, color: 'var(--text)' }}>日志目录</div>
            <div className="diag-path-line" style={{ marginTop: 2 }}>{status?.logDir ?? '-'}</div>
          </div>
          <button type="button" className="settings-btn" onClick={() => void handleOpenDir()}>
            打开
          </button>
        </div>
        <div className="diag-block">
          <div className="diag-actions-row">
            <button
              type="button"
              className="settings-btn primary"
              disabled={isExporting}
              onClick={() => void handleExport()}
            >
              {isExporting ? '导出中…' : '导出诊断包'}
            </button>
            <button type="button" className="settings-btn" onClick={() => void handleCopySummary()}>
              复制错误摘要
            </button>
            <button
              type="button"
              className="settings-btn"
              disabled={isCopyingIssue}
              onClick={() => void handleCopyIssueReport()}
            >
              {isCopyingIssue ? '生成中…' : '复制 Issue 报告'}
            </button>
            <button
              type="button"
              className="settings-btn danger"
              style={{ marginLeft: 'auto' }}
              disabled={isClearing}
              onClick={() => setClearConfirmOpen(true)}
            >
              {isClearing ? '清理中…' : '清理日志'}
            </button>
          </div>
          {lastExportPath && (
            <div className="diag-path-line" style={{ marginTop: 8 }}>
              最新诊断包：{lastExportPath}
            </div>
          )}
        </div>
      </div>

      {/* 5. 最近事件 */}
      <div>
        <div className="diag-section-head">
          <div>
            <h4>最近事件</h4>
            <p>
              Issue 报告和导出包会尽力脱敏，省略聊天与文件内容、完整环境变量和 API Key；分享前仍请检查是否含有私密元数据。
            </p>
          </div>
        </div>
        <div className="diag-card">
          {events.length === 0 ? (
            <div className="diag-block" style={{ textAlign: 'center', color: 'var(--dim)', fontSize: 12.5, padding: 24 }}>
              {isLoading ? '正在加载诊断事件…' : '暂无诊断事件。'}
            </div>
          ) : (
            events.map(ev => (
              <DiagnosticEventRow key={ev.id} event={ev} onFeedback={showFeedback} />
            ))
          )}
        </div>
      </div>

      {/* 确认弹窗：重建本地索引 */}
      {rebuildConfirmOpen && (
        <ConfirmModal
          title="重建本地索引"
          body="只会重建派生的 SQLite 本地索引（index.sqlite），源对话记录和设置不会受到任何影响。"
          confirmLabel="重建本地索引"
          loading={isRebuildingIndex}
          onClose={() => !isRebuildingIndex && setRebuildConfirmOpen(false)}
          onConfirm={() => void handleRebuildIndex()}
        />
      )}

      {/* 确认弹窗：清理诊断日志 */}
      {clearConfirmOpen && (
        <ConfirmModal
          title="清理日志"
          body="确定清理所有本地诊断日志和已导出的诊断包？此操作不会删除聊天记录或设置。"
          confirmLabel="清理日志"
          danger
          loading={isClearing}
          onClose={() => !isClearing && setClearConfirmOpen(false)}
          onConfirm={() => void handleClear()}
        />
      )}
    </section>
  )
}

function DoctorPanel({
  baseUrl,
  cwd,
  onFeedback,
}: {
  baseUrl: string
  cwd?: string
  onFeedback: (ok: boolean, text: string) => void
}) {
  const requestSeq = useRef(0)
  const cwdRef = useRef(cwd)
  cwdRef.current = cwd
  const [runningReqId, setRunningReqId] = useState<number | null>(null)
  const [resettingReqId, setResettingReqId] = useState<number | null>(null)
  const [resetConfirmOpen, setResetConfirmOpen] = useState(false)
  const [reportState, setReportState] = useState<{ cwd?: string; report: DoctorReport } | null>(null)
  const [resetResult, setResetResult] = useState<LocalDoctorRepairResult | null>(null)

  const report = reportState && reportState.cwd === cwd ? reportState.report : null

  useEffect(() => {
    requestSeq.current += 1
    setRunningReqId(null)
    setResettingReqId(null)
    setReportState(null)
  }, [cwd])

  const isCurrent = (reqId: number, reqCwd?: string) =>
    requestSeq.current === reqId && cwdRef.current === reqCwd

  const handleRunDoctor = async () => {
    const reqId = ++requestSeq.current
    const reqCwd = cwd
    setResettingReqId(null)
    setRunningReqId(reqId)
    try {
      const { report: nextReport } = await diagnosticsApi.runDoctor(reqCwd, baseUrl)
      if (!isCurrent(reqId, reqCwd)) return
      setReportState({ cwd: reqCwd, report: nextReport })
      onFeedback(true, 'Doctor 检查已完成。')
    } catch (err) {
      if (!isCurrent(reqId, reqCwd)) return
      onFeedback(false, err instanceof Error ? err.message : 'Doctor 执行失败。')
    } finally {
      setRunningReqId(cur => (cur === reqId ? null : cur))
    }
  }

  const handleResetSafeUi = async () => {
    let reqId: number | null = null
    const reqCwd = cwd
    try {
      const result = runLocalDoctorRepair()
      setResetResult(result)
      setResetConfirmOpen(false)
      onFeedback(
        result.failedKeys.length === 0,
        result.failedKeys.length === 0
          ? '安全 UI 状态重置已完成。'
          : `安全 UI 状态重置已完成，但有 ${result.failedKeys.length} 个键处理失败。`,
      )
      reqId = ++requestSeq.current
      setRunningReqId(null)
      setResettingReqId(reqId)
      const { report: nextReport } = await diagnosticsApi.runDoctor(reqCwd, baseUrl)
      if (!isCurrent(reqId, reqCwd)) return
      setReportState({ cwd: reqCwd, report: nextReport })
    } catch (err) {
      if (reqId !== null && !isCurrent(reqId, reqCwd)) return
      onFeedback(false, err instanceof Error ? err.message : 'Doctor 执行失败。')
    } finally {
      setResettingReqId(cur => (cur === reqId ? null : cur))
    }
  }

  const unhealthy =
    report?.items.filter(i => i.status !== 'ok' && i.status !== 'not_configured') ?? []
  const healthyCount = report?.items.filter(i => i.status === 'ok').length ?? 0

  return (
    <div className="diag-card">
      <div className="diag-block" style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
        <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap' }}>
          <div style={{ minWidth: 200, flex: 1 }}>
            <div style={{ fontSize: 13.5, fontWeight: 600, color: 'var(--text)' }}>Doctor</div>
            <div style={{ fontSize: 12, color: 'var(--dim)', marginTop: 3 }}>
              检查受保护的用户与项目状态，不会进行修改。
            </div>
            <div style={{ fontSize: 12, color: 'var(--dim)', marginTop: 2 }}>
              聊天历史、模型配置、Skills、MCP、IM 与密钥始终受保护。
            </div>
          </div>
          <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
            <button
              type="button"
              className="settings-btn primary"
              disabled={runningReqId !== null}
              onClick={() => void handleRunDoctor()}
            >
              {runningReqId !== null ? '检查中…' : '运行 Doctor'}
            </button>
            <button
              type="button"
              className="settings-btn"
              disabled={resettingReqId !== null}
              onClick={() => setResetConfirmOpen(true)}
            >
              {resettingReqId !== null ? '重置中…' : '重置安全 UI 状态'}
            </button>
          </div>
        </div>

        <div style={{ fontSize: 11.5, color: 'var(--dim)', lineHeight: 1.55 }}>
          重置只会移除可再生桌面 UI 键：{SAFE_DOCTOR_STORAGE_KEYS.join('、')}。
        </div>
        <div style={{ fontSize: 12, color: 'var(--text-2)' }}>
          范围：{cwd ? `用户与当前项目（${cwd}）` : '仅用户'}
        </div>

        {report && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            <div className="diag-banner info">
              <span>
                健康：{healthyCount} · 未配置：{report.summary.neutralCount} · 缺失：{report.summary.missingCount} · 无效：{report.summary.invalidCount}
              </span>
            </div>
            {unhealthy.length === 0 ? (
              <div style={{ fontSize: 12, color: 'var(--green)' }}>✓ 未发现缺失或无效项。</div>
            ) : (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                {unhealthy.map(item => (
                  <div key={item.id} className="diag-finding">
                    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8, flexWrap: 'wrap' }}>
                      <span className="diag-path-line" style={{ color: 'var(--text)' }}>{item.path}</span>
                      <span className="diag-badge warn">{doctorStatusLabel(item.status)}</span>
                    </div>
                    {item.error && (
                      <div style={{ marginTop: 4, fontSize: 11.5, color: 'var(--dim)', wordBreak: 'break-word' }}>
                        {item.error}
                      </div>
                    )}
                  </div>
                ))}
              </div>
            )}
          </div>
        )}

        {resetResult && (
          <div className="diag-banner info" style={{ flexDirection: 'column', gap: 4 }}>
            <div>已移除的键：{resetResult.removedKeys.length > 0 ? resetResult.removedKeys.join(', ') : '无'}</div>
            <div>失败的键：{resetResult.failedKeys.length > 0 ? resetResult.failedKeys.join(', ') : '无'}</div>
          </div>
        )}
      </div>

      {resetConfirmOpen && (
        <ConfirmModal
          title="重置安全 UI 状态"
          body="仅重置上面列出的可再生桌面 UI 键？受保护的用户与项目数据（模型配置、API Key、会话、Skills、MCP、IM）不会被修改。"
          confirmLabel="重置安全 UI 状态"
          danger
          loading={resettingReqId !== null}
          onClose={() => resettingReqId === null && setResetConfirmOpen(false)}
          onConfirm={() => void handleResetSafeUi()}
        />
      )}
    </div>
  )
}

function DiagnosticEventRow({
  event,
  onFeedback,
}: {
  event: DiagnosticEvent
  onFeedback: (ok: boolean, text: string) => void
}) {
  const detailsText = formatDetails(event.details)
  const sevCls = SEVERITY_CLASS[event.severity] ?? 'neutral'
  return (
    <div className="diag-event-row">
      <span className={`diag-dot ${sevCls === 'neutral' ? '' : sevCls}`} style={{ marginTop: 6 }} />
      <div className="diag-event-body">
        <div className="diag-event-head">
          <span className="diag-event-type">{event.type}</span>
          <span className={`diag-badge ${sevCls}`}>{event.severity}</span>
          <span className="diag-event-time">{new Date(event.timestamp).toLocaleString()}</span>
        </div>
        {event.sessionId && <div className="diag-path-line" style={{ marginTop: 2 }}>{event.sessionId}</div>}
        <div className="diag-event-summary">{event.summary}</div>
        <div>
          <button
            type="button"
            className="diag-event-id-btn"
            onClick={async () => {
              const ok = await copyText(event.id)
              onFeedback(ok, ok ? '事件 ID 已复制。' : '复制事件 ID 失败。')
            }}
          >
            <span>事件 ID:</span>
            <span style={{ fontFamily: 'var(--font-mono)' }}>{event.id}</span>
            <span>⧉</span>
          </button>
        </div>
        {detailsText && (
          <details style={{ marginTop: 4 }}>
            <summary style={{ cursor: 'pointer', fontSize: 12, color: 'var(--dim)', userSelect: 'none' }}>
              详情
            </summary>
            <pre className="diag-event-pre">{detailsText}</pre>
          </details>
        )}
      </div>
    </div>
  )
}

function ConfirmModal({
  title,
  body,
  confirmLabel,
  danger = false,
  loading = false,
  onClose,
  onConfirm,
}: {
  title: string
  body: string
  confirmLabel: string
  danger?: boolean
  loading?: boolean
  onClose: () => void
  onConfirm: () => void
}) {
  return (
    <div className="diag-modal-backdrop" onClick={onClose}>
      <div className="diag-modal" role="dialog" aria-modal="true" onClick={e => e.stopPropagation()}>
        <h4>{title}</h4>
        <p>{body}</p>
        <div className="diag-modal-actions">
          <button type="button" className="settings-btn" disabled={loading} onClick={onClose}>
            取消
          </button>
          <button
            type="button"
            className={`settings-btn ${danger ? 'danger' : 'primary'}`}
            disabled={loading}
            onClick={onConfirm}
          >
            {loading ? '处理中…' : confirmLabel}
          </button>
        </div>
      </div>
    </div>
  )
}
