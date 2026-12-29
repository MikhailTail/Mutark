/**
 * Worker 实时健康心跳上报器（每 15s 向主 Runtime 汇报在线态、收发时间与错误）
 *
 * 若主 Runtime 返回 409 RUNTIME_LEASE_EXPIRED（已被新实例接管），触发 onSuperseded 优雅自退。
 */

import type { AdapterHealthState, AdapterRuntimeMeta, ImPlatform } from '../types.js'

const HEARTBEAT_INTERVAL_MS = 15_000

export class WorkerHealthReporter {
  private state: AdapterHealthState = 'starting'
  private connectedAt: number | undefined
  private lastInboundAt: number | undefined
  private lastOutboundAt: number | undefined
  private lastError: string | null = null
  private errorCode: string | null = null
  private accountLabel: string | null = null
  private meta: AdapterRuntimeMeta | null = null
  private timer: ReturnType<typeof setInterval> | null = null
  private stopped = false

  constructor(
    private readonly opts: {
      platform: ImPlatform
      serverBaseUrl: string
      leaseId: string
      authToken?: string
      onSuperseded?: () => void
    },
  ) {}

  start(): void {
    this.stopped = false
    void this.push()
    this.timer = setInterval(() => {
      void this.push()
    }, HEARTBEAT_INTERVAL_MS)
  }

  stop(): void {
    this.stopped = true
    if (this.timer) {
      clearInterval(this.timer)
      this.timer = null
    }
  }

  setOnline(accountLabel?: string | null): void {
    this.state = 'online'
    this.connectedAt = Date.now()
    this.lastError = null
    this.errorCode = null
    if (accountLabel !== undefined) this.accountLabel = accountLabel
    void this.push()
  }

  setReconnecting(reason?: string): void {
    this.state = 'reconnecting'
    if (reason) this.lastError = reason
    void this.push()
  }

  setAuthExpired(reason: string): void {
    this.state = 'auth_expired'
    this.errorCode = 'AUTH_EXPIRED'
    this.lastError = reason
    void this.push()
  }

  setError(reason: string, errorCode?: string): void {
    this.state = 'error'
    this.lastError = reason
    this.errorCode = errorCode ?? null
    void this.push()
  }

  markInbound(): void {
    this.lastInboundAt = Date.now()
  }

  markOutbound(): void {
    this.lastOutboundAt = Date.now()
  }

  setMeta(meta: AdapterRuntimeMeta | null): void {
    this.meta = meta
    void this.push()
  }

  patchMeta(patch: Partial<AdapterRuntimeMeta>): void {
    this.meta = { ...(this.meta ?? {}), ...patch }
    void this.push()
  }

  async push(): Promise<void> {
    if (this.stopped || !this.opts.leaseId) return
    try {
      const headers: Record<string, string> = { 'content-type': 'application/json' }
      if (this.opts.authToken) headers.authorization = `Bearer ${this.opts.authToken}`
      const res = await fetch(`${this.opts.serverBaseUrl.replace(/\/$/, '')}/api/adapters/runtime/report`, {
        method: 'POST',
        headers,
        body: JSON.stringify({
          platform: this.opts.platform,
          leaseId: this.opts.leaseId,
          state: this.state,
          connectedAt: this.connectedAt,
          lastInboundAt: this.lastInboundAt,
          lastOutboundAt: this.lastOutboundAt,
          lastError: this.lastError,
          errorCode: this.errorCode,
          accountLabel: this.accountLabel,
          ...(this.meta !== null ? { meta: this.meta } : {}),
        }),
        signal: AbortSignal.timeout(8_000),
      })
      if (res.status === 409) {
        this.stop()
        this.opts.onSuperseded?.()
      }
    } catch {
      /* transient network error, retry on next tick */
    }
  }
}
