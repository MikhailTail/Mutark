/**
 * 客户端异常与渲染进程事件循环卡顿捕获（对齐 cc-haha desktop/src/lib/diagnosticsCapture.ts）
 *
 * 自动捕获：
 *   1. `window.error` 未捕获脚本异常
 *   2. `window.unhandledrejection` 未处理 Promise 拒绝
 *   3. `ErrorBoundary` React 组件崩溃
 *   4. 渲染线程事件循环卡顿（1000ms 采样，可见标签页下延迟 >= 500ms 才上报，10s 冷却防刷屏）
 */

import type { ErrorInfo } from 'react'
import { diagnosticsApi, type DiagnosticEventInput } from '../api/diagnostics'
import { createDiagnosticRateLimiter } from './diagnosticRateLimit'

let installed = false
const EVENT_LOOP_SAMPLE_MS = 1_000
const EVENT_LOOP_STALL_MS = 500
const EVENT_LOOP_REPORT_COOLDOWN_MS = 10_000

const rateLimit = createDiagnosticRateLimiter(10_000)

function normalizeError(value: unknown): unknown {
  if (value instanceof Error) {
    return { name: value.name, message: value.message, stack: value.stack }
  }
  return value
}

function summarizeUnknown(value: unknown): string {
  if (value instanceof Error) return value.message || value.name
  if (typeof value === 'string') return value
  try {
    return JSON.stringify(value)
  } catch {
    return String(value)
  }
}

function reportClientEvent(input: DiagnosticEventInput): void {
  const decision = rateLimit(`${input.type}:${input.summary.slice(0, 80)}`)
  if (!decision.report) return
  const details =
    decision.suppressedSinceLast > 0 && input.details && typeof input.details === 'object'
      ? { ...(input.details as Record<string, unknown>), suppressedSinceLast: decision.suppressedSinceLast }
      : input.details
  void diagnosticsApi.recordEvent({ ...input, details })
}

export function reportReactError(error: unknown, errorInfo: ErrorInfo): void {
  reportClientEvent({
    type: 'client_react_error_boundary',
    severity: 'error',
    summary: summarizeUnknown(error),
    details: {
      url: typeof window !== 'undefined' ? window.location.href : '',
      error: normalizeError(error),
      componentStack: errorInfo.componentStack,
    },
  })
}

export function startRendererPerformanceMonitor(): () => void {
  let expectedAt = performance.now() + EVENT_LOOP_SAMPLE_MS
  let lastReportedAt = Number.NEGATIVE_INFINITY

  const timer = window.setInterval(() => {
    const sampledAt = performance.now()
    const lagMs = Math.max(0, sampledAt - expectedAt)
    expectedAt = sampledAt + EVENT_LOOP_SAMPLE_MS
    if (document.visibilityState !== 'visible') return
    if (lagMs < EVENT_LOOP_STALL_MS || sampledAt - lastReportedAt < EVENT_LOOP_REPORT_COOLDOWN_MS) return
    lastReportedAt = sampledAt
    const mem = (
      performance as Performance & { memory?: { usedJSHeapSize?: number; totalJSHeapSize?: number } }
    ).memory
    const toMiB = (bytes: number | undefined) =>
      typeof bytes === 'number' ? Math.round((bytes / (1024 * 1024)) * 10) / 10 : null
    void diagnosticsApi.recordEvent({
      type: 'client_event_loop_stall',
      severity: 'warn',
      summary: `Renderer event loop delayed by ${Math.round(lagMs * 10) / 10}ms`,
      details: {
        lagMs: Math.round(lagMs * 10) / 10,
        usedJsHeapMiB: toMiB(mem?.usedJSHeapSize),
        totalJsHeapMiB: toMiB(mem?.totalJSHeapSize),
        hardwareConcurrency: navigator.hardwareConcurrency,
      },
    })
  }, EVENT_LOOP_SAMPLE_MS)

  return () => window.clearInterval(timer)
}

export function installClientDiagnosticsCapture(): void {
  if (installed || typeof window === 'undefined') return
  installed = true

  window.addEventListener('error', event => {
    reportClientEvent({
      type: 'client_window_error',
      severity: 'error',
      summary: event.message || 'Window error',
      details: {
        filename: event.filename,
        lineno: event.lineno,
        colno: event.colno,
        error: normalizeError(event.error),
      },
    })
  })

  window.addEventListener('unhandledrejection', event => {
    reportClientEvent({
      type: 'client_unhandled_rejection',
      severity: 'error',
      summary: summarizeUnknown(event.reason),
      details: {
        reason: normalizeError(event.reason),
      },
    })
  })

  startRendererPerformanceMonitor()
}
