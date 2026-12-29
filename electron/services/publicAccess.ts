/**
 * 外出连接状态机与守护服务 —— 移植自 cc-haha desktop/electron/services/publicAccess.ts
 *
 * 完整实现以下中间态机制：
 *   - 状态流转：unconfigured / disabled → connecting(preparing → connecting → routing → checking) → online ↔ reconnecting → failed
 *   - 单飞锁（single-flight）防止并发开启/停止踩踏；
 *   - 公网入口多阶验证（0/2/4/8/15s，预算 45s），验证通过才进入 online 并开放配对二维码；
 *   - 外出连接期间自动持有 `powerSaveBlocker.start('prevent-app-suspension')` 阻止闲置休眠；
 *   - OS 休眠唤醒后 2s 稳定等待 + 探活，失效自动重建；
 *   - 在线态每 5 分钟静默探活，避免“进程活着但隧道已过期/半开”；
 *   - Runtime 崩溃重启期间保持 `cloudflared` 存活不换域名，新 runtime 就绪后原地 `reattach`；
 *   - 进程终止未确认时置 `stopUnconfirmed` 锁，禁止误以为已关闭而改动配置或重开。
 */

import { chmodSync, existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs'
import path from 'node:path'
import type { PowerSaveBlocker } from 'electron'
import {
  DEFAULT_PUBLIC_ACCESS_PORT,
  isPublicAccessConfiguration,
  normalizePublicAccessOrigin,
  PUBLIC_ACCESS_CONSENT_VERSION,
  readCloudflareTunnelToken,
  type DesktopPublicAccessConfiguration,
  type DesktopPublicAccessError,
  type DesktopPublicAccessStatus,
} from './publicAccessConfiguration'
import {
  CloudflareTunnelError,
  publishedGatewayOrigin,
  startCloudflareTunnel,
  type CloudflareTunnel,
} from './cloudflareTunnel'

export { PUBLIC_ACCESS_CONSENT_VERSION }

type StoredSettings = Omit<DesktopPublicAccessConfiguration, 'tunnelToken'> & {
  version: number
  tunnelToken: string
  autoStart: boolean
  consentVersion: number
  keepAwake: boolean
}

type BackendControl = {
  request<T>(route: string, method: string, body?: unknown): Promise<T>
}

export interface PublicAccessManagerOptions {
  directory: string
  backend: BackendControl
  resourcesPath?: string
  appPath?: string
  startTunnel?: typeof startCloudflareTunnel
  onState?: (status: DesktopPublicAccessStatus) => void
  powerSaveBlocker?: Pick<PowerSaveBlocker, 'start' | 'stop'>
  healthCheckIntervalMs?: number
  healthVerifyWaitsMs?: readonly number[]
  healthRecheckDelayMs?: number
}

const SETTINGS_VERSION = 1
const CONTROLLED_ERRORS = ['runtime', 'network', 'configuration', 'proxy', 'token', 'route'] as const
const ROUTE_WAIT_MS = 5_000
const VERIFY_WAITS_MS = [0, 2_000, 4_000, 8_000, 15_000]
const VERIFY_BUDGET_MS = 45_000
const WAKE_SETTLE_MS = 2_000
const WAKE_VERIFY_WAITS_MS = [0, 2_000, 4_000]
const WAKE_VERIFY_BUDGET_MS = 15_000
const HEALTH_CHECK_INTERVAL_MS = 5 * 60_000
const HEALTH_RECHECK_AFTER_INCONCLUSIVE_MS = 60_000
const HEALTH_RECHECK_AFTER_FAILURE_MS = 30_000
const HEALTH_VERIFY_WAITS_MS = [0, 5_000, 10_000]
const HEALTH_VERIFY_BUDGET_MS = 45_000
const STABLE_ONLINE_MS = 60_000

type AttachOutcome = 'online' | 'superseded' | 'failed'
type VerifyOutcome = 'ok' | 'failed' | 'inconclusive' | null

function pause(ms: number, signal: AbortSignal): Promise<boolean> {
  return new Promise(resolve => {
    if (signal.aborted) { resolve(false); return }
    const finish = (completed: boolean) => {
      clearTimeout(timer)
      signal.removeEventListener('abort', onAbort)
      resolve(completed)
    }
    const onAbort = () => finish(false)
    const timer = setTimeout(() => finish(true), ms)
    signal.addEventListener('abort', onAbort, { once: true })
  })
}

function defaultSettings(): StoredSettings {
  return {
    version: SETTINGS_VERSION,
    mode: 'quick',
    customUrl: '',
    localPort: DEFAULT_PUBLIC_ACCESS_PORT,
    tunnelToken: '',
    autoStart: false,
    consentVersion: 0,
    keepAwake: true,
  }
}

function loadSettings(raw: unknown): StoredSettings {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return defaultSettings()
  const v = raw as Record<string, unknown>
  if (Object.keys(v).length === 0) return defaultSettings()
  const config = {
    mode: v.mode,
    customUrl: typeof v.customUrl === 'string' ? v.customUrl : '',
    localPort: typeof v.localPort === 'number' ? v.localPort : DEFAULT_PUBLIC_ACCESS_PORT,
    tunnelToken: typeof v.tunnelToken === 'string' ? v.tunnelToken : '',
  }
  if (!isPublicAccessConfiguration(config)) throw new Error('Invalid public access configuration')
  return {
    version: SETTINGS_VERSION,
    mode: config.mode,
    customUrl: config.customUrl ? normalizePublicAccessOrigin(config.customUrl)! : '',
    localPort: config.localPort,
    tunnelToken: config.tunnelToken ?? '',
    autoStart: v.autoStart === true,
    consentVersion: typeof v.consentVersion === 'number' ? v.consentVersion : 0,
    keepAwake: v.keepAwake !== false,
  }
}

export function classifyPublicAccessError(error: unknown): NonNullable<DesktopPublicAccessError> {
  if (error && typeof error === 'object' && 'code' in error && (CONTROLLED_ERRORS as readonly string[]).includes(String(error.code))) {
    return error.code as (typeof CONTROLLED_ERRORS)[number]
  }
  return /configuration|invalid|consent|eaddrinuse|address already in use/i.test(
    String(error instanceof Error ? error.message : error),
  )
    ? 'configuration'
    : 'network'
}

export async function readPublicAccessControlResponse<T>(response: Response): Promise<T> {
  if (response.ok) return (await response.json()) as T
  const value = (await response.json().catch(() => ({}))) as Record<string, unknown>
  const code = ['network', 'configuration', 'runtime', 'proxy'].includes(String(value.code))
    ? (value.code as 'network' | 'configuration' | 'runtime' | 'proxy')
    : 'configuration'
  throw new CloudflareTunnelError(code, 'Remote connection request failed')
}

export class PublicAccessManager {
  private settings: StoredSettings
  private readonly file: string
  private status: Pick<
    DesktopPublicAccessStatus,
    'state' | 'publicUrl' | 'error' | 'phase' | 'autoStart' | 'consentVersion'
  >
  private generation = 0
  private wanted = false
  private disposed = false
  private pending: Promise<DesktopPublicAccessStatus> | null = null
  private pendingResult: Promise<DesktopPublicAccessStatus> | null = null
  private pendingGeneration = 0
  private controller: AbortController | null = null
  private tunnel: CloudflareTunnel | null = null
  private readonly stoppingTunnels = new Set<CloudflareTunnel>()
  private readonly pendingStops = new Set<() => Promise<void>>()
  private unsubscribe: (() => void) | null = null
  private retry: ReturnType<typeof setTimeout> | null = null
  private retryCount = 0
  private rapidExitCount = 0
  private onlineSince: number | null = null
  private stopping = 0
  private stopUnconfirmed = false
  private established: { publicUrl: string; key: string } | null = null
  private attachment = 0
  private attaching: AbortController | null = null
  private wakeTimer: ReturnType<typeof setTimeout> | null = null
  private wakeProbe: AbortController | null = null
  private healthTimer: ReturnType<typeof setTimeout> | null = null
  private healthProbe: AbortController | null = null
  private consecutiveHealthFailures = 0
  private suspended = false
  private suspendedGeneration: number | null = null
  private blockerId: number | null = null

  constructor(private options: PublicAccessManagerOptions) {
    this.file = path.join(options.directory, 'public-access-private.json')
    let invalid = false
    try {
      this.settings = loadSettings(existsSync(this.file) ? JSON.parse(readFileSync(this.file, 'utf-8')) : {})
    } catch {
      this.settings = defaultSettings()
      invalid = true
    }
    this.status = {
      state: invalid || !this.isConfigured() ? 'unconfigured' : 'disabled',
      publicUrl: null,
      error: invalid ? 'configuration' : null,
      phase: null,
      autoStart: this.settings.autoStart,
      consentVersion: this.settings.consentVersion,
    }
  }

  getStatus(): DesktopPublicAccessStatus {
    const { mode, customUrl, localPort, keepAwake } = this.settings
    return {
      ...this.status,
      mode,
      customUrl,
      localPort,
      keepAwake,
      tokenSet: !!this.settings.tunnelToken,
      tunnelId: readCloudflareTunnelToken(this.settings.tunnelToken)?.tunnelId ?? null,
    }
  }

  private isConfigured(): boolean {
    return this.settings.mode === 'quick' || !!this.settings.tunnelToken
  }

  private accessWanted(): boolean {
    const { state } = this.status
    return state === 'connecting' || state === 'reconnecting' || state === 'online'
  }

  private syncKeepAwake(): void {
    const blocker = this.options.powerSaveBlocker
    if (!blocker) return
    const hold = !this.disposed && this.settings.keepAwake && this.accessWanted()
    try {
      if (hold && this.blockerId === null) {
        this.blockerId = blocker.start('prevent-app-suspension')
      } else if (!hold && this.blockerId !== null) {
        const id = this.blockerId
        this.blockerId = null
        blocker.stop(id)
      }
    } catch {
      /* best effort */
    }
  }

  private update(patch: Partial<typeof this.status>): void {
    const before = this.status.state
    const beforePhase = this.status.phase
    Object.assign(this.status, patch)
    this.syncKeepAwake()
    if (this.status.state !== 'online') this.cancelHealthCheck()
    else if (before !== 'online') this.scheduleHealthCheck()
    if (this.status.state !== before || this.status.phase !== beforePhase) {
      this.options.onState?.(this.getStatus())
    }
  }

  private savedSettingsInvalid(): boolean {
    return this.status.state === 'unconfigured' && this.status.error === 'configuration'
  }

  private current(generation: number): boolean {
    return generation === this.generation && !this.disposed
  }

  private persist(): void {
    mkdirSync(this.options.directory, { recursive: true })
    const tmp = `${this.file}.tmp`
    writeFileSync(tmp, JSON.stringify(this.settings, null, 2) + '\n', { mode: 0o600 })
    try { chmodSync(tmp, 0o600) } catch { /* Windows noop */ }
    renameSync(tmp, this.file)
    try { chmodSync(this.file, 0o600) } catch { /* Windows noop */ }
  }

  async configure(configuration: DesktopPublicAccessConfiguration): Promise<DesktopPublicAccessStatus> {
    if (!isPublicAccessConfiguration(configuration)) throw new Error('Invalid public access configuration')
    const customUrl = configuration.customUrl ? normalizePublicAccessOrigin(configuration.customUrl)! : ''
    const tunnelToken = configuration.tunnelToken || this.settings.tunnelToken
    if (
      this.settings.mode === configuration.mode &&
      this.settings.customUrl === customUrl &&
      this.settings.localPort === configuration.localPort &&
      this.settings.tunnelToken === tunnelToken &&
      this.status.error !== 'configuration'
    ) {
      return this.getStatus()
    }
    const stopped = this.stop()
    const generation = this.generation
    await stopped
    if (!this.current(generation)) throw new Error('Public access configuration interrupted')
    if (this.stopUnconfirmed) throw new Error('Remote gateway stop was not confirmed')
    Object.assign(this.settings, { ...configuration, customUrl, tunnelToken, consentVersion: 0 })
    this.persist()
    this.update({ consentVersion: 0, error: null, state: this.isConfigured() ? 'disabled' : 'unconfigured' })
    return this.getStatus()
  }

  setAutoStart(enabled: boolean): DesktopPublicAccessStatus {
    if (this.savedSettingsInvalid()) throw new Error('Invalid public access configuration')
    this.settings.autoStart = enabled
    this.persist()
    this.status.autoStart = enabled
    return this.getStatus()
  }

  setKeepAwake(enabled: boolean): DesktopPublicAccessStatus {
    if (this.savedSettingsInvalid()) throw new Error('Invalid public access configuration')
    if (this.settings.keepAwake !== enabled) {
      this.settings.keepAwake = enabled
      this.persist()
      this.syncKeepAwake()
    }
    return this.getStatus()
  }

  async restore(): Promise<DesktopPublicAccessStatus> {
    if (
      this.settings.autoStart &&
      this.settings.consentVersion === PUBLIC_ACCESS_CONSENT_VERSION &&
      this.isConfigured()
    ) {
      return this.start(PUBLIC_ACCESS_CONSENT_VERSION)
    }
    return this.getStatus()
  }

  start(consentVersion: number): Promise<DesktopPublicAccessStatus> {
    if (this.disposed) return Promise.resolve(this.getStatus())
    if (this.stopping || this.stopUnconfirmed) {
      return Promise.reject(new Error('Remote gateway stop must be confirmed before enabling access'))
    }
    if (consentVersion !== PUBLIC_ACCESS_CONSENT_VERSION || !this.isConfigured() || this.savedSettingsInvalid()) {
      return Promise.reject(new Error('Configuration and current consent required'))
    }
    if (this.pending) {
      if (this.pendingGeneration === this.generation) return this.pendingResult!
      const generation = this.generation
      return this.pending.then(() => (this.current(generation) ? this.start(consentVersion) : this.getStatus()))
    }
    if (this.status.state === 'online' || this.tunnel) return Promise.resolve(this.getStatus())

    this.settings.consentVersion = consentVersion
    this.persist()
    this.status.consentVersion = consentVersion
    this.wanted = true
    this.suspended = false
    if (this.retry) clearTimeout(this.retry)
    this.retry = null

    let routeWaitStarted!: () => void
    const routeWait = new Promise<void>(resolve => { routeWaitStarted = resolve })
    const operation = this.connect(++this.generation, routeWaitStarted)
    return this.track(operation, Promise.race([operation, routeWait.then(() => this.getStatus())]))
  }

  private track(operation: Promise<DesktopPublicAccessStatus>, result = operation) {
    this.pending = operation
    this.pendingResult = result
    this.pendingGeneration = this.generation
    const clear = () => {
      if (this.pending === operation) {
        this.pending = null
        this.pendingResult = null
      }
    }
    void operation.then(clear, clear)
    return result
  }

  private tunnelKey(): string {
    const { mode, customUrl, localPort, tunnelToken } = this.settings
    return JSON.stringify([mode, customUrl, localPort, tunnelToken])
  }

  private async verifyPublicUrl(
    live: () => boolean,
    signal: AbortSignal,
    waits: readonly number[] = VERIFY_WAITS_MS,
    budgetMs = VERIFY_BUDGET_MS,
    allowRecentTraffic = false,
  ): Promise<VerifyOutcome> {
    const deadline = Date.now() + budgetMs
    let sawInconclusive = false
    for (const [index, wait] of waits.entries()) {
      if (index > 0) {
        const remaining = deadline - Date.now()
        if (remaining <= 0) break
        if (!(await pause(Math.min(wait, remaining), signal))) return null
      }
      if (!live()) return null
      const result = await this.options.backend.request<{ ok: boolean; inconclusive?: boolean }>(
        '/verify',
        'POST',
        allowRecentTraffic ? { allowRecentTraffic: true } : undefined,
      )
      if (!live()) return null
      if (result.ok === true) return 'ok'
      if (result.inconclusive === true) sawInconclusive = true
    }
    return sawInconclusive ? 'inconclusive' : 'failed'
  }

  private async waitForRoute(
    tunnel: CloudflareTunnel,
    port: number,
    generation: number,
    signal: AbortSignal,
    onWait: () => void,
  ): Promise<string | null> {
    let routes = await tunnel.publishedRoutes(null, { timeoutMs: ROUTE_WAIT_MS, signal })
    while (this.current(generation)) {
      const origin = routes && publishedGatewayOrigin(routes, port, this.settings.customUrl || undefined)
      if (origin) {
        this.update({ error: null })
        return origin
      }
      this.update({ phase: 'routing', error: routes?.some(r => r.hostname) ? 'route' : null })
      onWait()
      const next = await tunnel.publishedRoutes(routes, { signal })
      if (next === routes && this.current(generation)) {
        throw new CloudflareTunnelError('network', 'Cloudflare disconnected while waiting for a route')
      }
      routes = next
    }
    return null
  }

  private async connect(generation: number, onRouteWait: () => void): Promise<DesktopPublicAccessStatus> {
    const controller = new AbortController()
    this.controller = controller
    this.update({ state: this.retryCount ? 'reconnecting' : 'connecting', error: null, phase: 'preparing', publicUrl: null })

    try {
      const { port } = await this.options.backend.request<{ port: number }>('/enable', 'POST', {
        port: this.settings.localPort,
      })
      if (!this.current(generation)) return this.getStatus()
      if (port !== this.settings.localPort) {
        throw new CloudflareTunnelError('configuration', 'Invalid fixed listener port configuration')
      }

      const { proxyUrl } = await this.options.backend.request<{ proxyUrl: string | null }>('/network', 'GET')
      if (!this.current(generation)) return this.getStatus()

      const tunnel = await (this.options.startTunnel ?? startCloudflareTunnel)(
        {
          mode: this.settings.mode,
          localPort: port,
          token: this.settings.mode === 'named' ? this.settings.tunnelToken : undefined,
          proxyUrl: proxyUrl || undefined,
          signal: controller.signal,
          onPhase: () => {
            if (this.current(generation)) this.update({ phase: 'connecting' })
          },
        },
        { resourcesPath: this.options.resourcesPath, appPath: this.options.appPath },
      )

      if (!this.current(generation)) {
        this.stoppingTunnels.add(tunnel)
        try {
          await tunnel.stop()
          this.stoppingTunnels.delete(tunnel)
        } catch {
          this.stopUnconfirmed = true
          this.update({ state: 'failed', error: 'stop', publicUrl: null, phase: null })
        }
        return this.getStatus()
      }

      this.tunnel = tunnel
      this.unsubscribe = tunnel.onExit(() => {
        if (this.current(generation) && this.wanted) void this.recoverAfterExit()
      })

      const publicUrl =
        tunnel.url ?? (await this.waitForRoute(tunnel, port, generation, controller.signal, onRouteWait))
      if (!publicUrl || !this.current(generation)) return this.getStatus()

      await this.options.backend.request('/origin', 'PUT', { publicUrl })
      if (!this.current(generation)) return this.getStatus()

      this.update({ phase: 'checking' })
      const verified = await this.verifyPublicUrl(() => this.current(generation), controller.signal)
      if (verified === null) return this.getStatus()
      if (verified !== 'ok') {
        throw new CloudflareTunnelError(
          proxyUrl ? 'proxy' : 'network',
          '公网域名未能连通本机受限网关',
        )
      }

      this.established = { publicUrl, key: this.tunnelKey() }
      this.onlineSince = Date.now()
      this.retryCount = 0
      this.consecutiveHealthFailures = 0
      this.update({ publicUrl, state: 'online', phase: null, error: null })
    } catch (error) {
      if (error instanceof CloudflareTunnelError && error.retryStop) {
        this.pendingStops.add(error.retryStop)
        this.stopUnconfirmed = true
        this.update({ state: 'failed', error: 'stop', phase: null, publicUrl: null })
      }
      if (!this.current(generation)) return this.getStatus()

      this.unsubscribe?.()
      this.unsubscribe = null
      const tunnel = this.tunnel
      this.tunnel = null
      this.established = null
      controller.abort()

      let closed = !this.pendingStops.size
      if (tunnel) this.stoppingTunnels.add(tunnel)
      for (const closing of [...this.stoppingTunnels]) {
        try {
          await closing.stop()
          this.stoppingTunnels.delete(closing)
        } catch {
          closed = false
        }
      }
      const category = classifyPublicAccessError(error)
      const retrying = closed && (category === 'network' || category === 'proxy') && this.canRetry()
      try {
        if (retrying) await this.options.backend.request('/disable', 'POST', { reason: 'restart' })
        else await this.options.backend.request('/disable', 'POST')
      } catch {
        closed = false
      }
      if (!this.current(generation)) return this.getStatus()
      if (!closed) {
        this.stopUnconfirmed = true
        this.update({ state: 'failed', error: 'stop', phase: null, publicUrl: null })
      } else {
        this.update({ state: retrying ? 'reconnecting' : 'failed', error: category, phase: null, publicUrl: null })
        if (retrying) this.scheduleRetry()
      }
    }
    return this.getStatus()
  }

  private canRetry(): boolean {
    return this.wanted && !this.disposed && !this.stopUnconfirmed
  }

  private scheduleRetry(): void {
    if (!this.canRetry()) return
    this.update({ state: 'reconnecting' })
    const delay = Math.min(30_000, 1000 * 2 ** this.retryCount++)
    this.retry = setTimeout(() => {
      this.retry = null
      void this.start(PUBLIC_ACCESS_CONSENT_VERSION).catch(() => {})
    }, delay)
    this.retry.unref?.()
  }

  private async recoverAfterExit(): Promise<void> {
    const resume = this.wanted
    const wasStable = this.onlineSince !== null && Date.now() - this.onlineSince >= STABLE_ONLINE_MS
    const backoffCount = wasStable ? 0 : this.rapidExitCount
    this.rapidExitCount = wasStable ? 1 : this.rapidExitCount + 1
    const stopped = this.stop({ restart: resume })
    const generation = this.generation
    this.wanted = resume
    await stopped
    if (this.current(generation) && resume && !this.stopUnconfirmed) {
      this.retryCount = backoffCount
      this.scheduleRetry()
    }
  }

  private cancelWakeRecovery(): void {
    if (this.wakeTimer !== null) clearTimeout(this.wakeTimer)
    this.wakeTimer = null
    this.wakeProbe?.abort()
    this.wakeProbe = null
  }

  private cancelHealthCheck(): void {
    if (this.healthTimer !== null) clearTimeout(this.healthTimer)
    this.healthTimer = null
    this.healthProbe?.abort()
    this.healthProbe = null
  }

  private scheduleHealthCheck(generation = this.generation, overrideDelayMs?: number): void {
    const intervalMs = overrideDelayMs ?? this.options.healthCheckIntervalMs ?? HEALTH_CHECK_INTERVAL_MS
    if (!Number.isFinite(intervalMs) || intervalMs <= 0) return
    if (!this.current(generation) || !this.wanted || this.stopUnconfirmed || this.stopping > 0) return
    if (this.status.state !== 'online' || !this.tunnel || !this.established) return
    if (this.suspended || this.wakeTimer !== null || this.wakeProbe !== null) return
    if (this.healthTimer !== null || this.healthProbe !== null) return
    this.healthTimer = setTimeout(() => {
      this.healthTimer = null
      void this.runHealthCheck(generation)
    }, intervalMs)
    this.healthTimer.unref?.()
  }

  private async runHealthCheck(generation: number): Promise<void> {
    if (!this.current(generation) || !this.wanted || this.stopUnconfirmed || this.stopping > 0) return
    if (this.suspended || this.wakeTimer !== null || this.wakeProbe !== null || this.healthProbe !== null) return
    const tunnel = this.tunnel
    if (this.status.state !== 'online' || !tunnel || !this.established) return
    if (this.attaching !== null || this.pending !== null) {
      this.scheduleHealthCheck(generation)
      return
    }
    const controller = new AbortController()
    this.healthProbe = controller
    const live = () =>
      this.current(generation) &&
      !controller.signal.aborted &&
      this.tunnel === tunnel &&
      this.status.state === 'online' &&
      this.wakeTimer === null &&
      this.wakeProbe === null &&
      this.attaching === null &&
      this.pending === null
    let verified: VerifyOutcome = 'failed'
    try {
      verified = await this.verifyPublicUrl(
        live,
        controller.signal,
        this.options.healthVerifyWaitsMs ?? HEALTH_VERIFY_WAITS_MS,
        HEALTH_VERIFY_BUDGET_MS,
        true,
      )
    } catch {
      if (!live()) return
      verified = 'inconclusive'
    } finally {
      if (this.healthProbe === controller) this.healthProbe = null
    }
    if (!live() || verified === null) return
    if (verified === 'ok') {
      this.consecutiveHealthFailures = 0
      this.scheduleHealthCheck(generation)
      return
    }
    if (verified === 'inconclusive') {
      // 本机外发探测超时/代理抖动绝不销毁正在运行的隧道（尤其 Quick Tunnel 销毁会永久换域名导致手机彻底失联）
      this.scheduleHealthCheck(generation, this.options.healthRecheckDelayMs ?? HEALTH_RECHECK_AFTER_INCONCLUSIVE_MS)
      return
    }
    // 明确收到 530/404/网关不匹配：Quick Tunnel 需连续 2 轮确认才重建，避免偶发边缘误判
    this.consecutiveHealthFailures += 1
    if (this.settings.mode === 'quick' && this.consecutiveHealthFailures < 2) {
      this.scheduleHealthCheck(generation, this.options.healthRecheckDelayMs ?? HEALTH_RECHECK_AFTER_FAILURE_MS)
      return
    }
    this.consecutiveHealthFailures = 0
    await this.rebuildTunnel(generation)
  }

  systemSuspended(): void {
    if (this.disposed) return
    this.suspended = true
    this.cancelWakeRecovery()
    this.cancelHealthCheck()
    if (this.wanted) this.suspendedGeneration = this.generation
  }

  systemResumed(): void {
    if (this.disposed) return
    this.suspended = false
    if (this.stopping > 0) {
      this.suspendedGeneration = null
      return
    }
    if (!this.wanted || this.stopUnconfirmed) return
    this.cancelWakeRecovery()
    this.cancelHealthCheck()
    if (this.retry !== null && this.status.state === 'reconnecting') {
      clearTimeout(this.retry)
      this.retry = null
    }
    const generation = this.generation
    this.wakeTimer = setTimeout(() => {
      this.wakeTimer = null
      void this.runWakeRecovery(generation)
    }, WAKE_SETTLE_MS)
    this.wakeTimer.unref?.()
  }

  private async runWakeRecovery(generation: number): Promise<void> {
    const suspendedInGeneration = this.suspendedGeneration === generation
    if (this.suspendedGeneration === generation) this.suspendedGeneration = null
    if (!this.current(generation) || !this.wanted || this.stopUnconfirmed || this.stopping > 0) return
    if (this.status.state === 'reconnecting' && this.pending === null && this.tunnel === null) {
      if (this.retry !== null) {
        clearTimeout(this.retry)
        this.retry = null
      }
      this.retryCount = 0
      this.rapidExitCount = 0
      void this.start(PUBLIC_ACCESS_CONSENT_VERSION).catch(() => {})
      return
    }
    if (this.pending !== null && this.status.state !== 'online') {
      if (suspendedInGeneration) await this.rebuildTunnel(generation)
      return
    }
    const tunnel = this.tunnel
    if (this.status.state !== 'online' || !tunnel || !this.established) return
    const controller = new AbortController()
    this.wakeProbe = controller
    const live = () =>
      this.current(generation) && !controller.signal.aborted && this.tunnel === tunnel && this.status.state === 'online'
    let verified: VerifyOutcome = 'failed'
    try {
      verified = await this.verifyPublicUrl(live, controller.signal, WAKE_VERIFY_WAITS_MS, WAKE_VERIFY_BUDGET_MS, true)
    } catch {
      if (!live()) return
      verified = 'inconclusive'
    } finally {
      if (this.wakeProbe === controller) this.wakeProbe = null
    }
    if (!live() || verified === null) return
    if (verified === 'ok') {
      this.consecutiveHealthFailures = 0
      this.scheduleHealthCheck(generation)
      return
    }
    if (verified === 'inconclusive' && this.settings.mode === 'quick') {
      // 唤醒初期网络/代理尚未完全恢复，先延迟复查，避免过早销毁 Quick Tunnel 换域名
      this.scheduleHealthCheck(generation, HEALTH_RECHECK_AFTER_FAILURE_MS)
      return
    }
    await this.rebuildTunnel(generation)
  }

  private async rebuildTunnel(generation: number): Promise<void> {
    if (!this.current(generation) || !this.wanted || this.stopUnconfirmed) return
    const resume = this.wanted
    const stopped = this.stop({ restart: resume })
    const nextGeneration = this.generation
    this.wanted = resume
    await stopped
    await this.pending?.catch(() => {})
    if (resume && this.current(nextGeneration) && !this.stopUnconfirmed && !this.suspended) {
      await this.start(PUBLIC_ACCESS_CONSENT_VERSION).catch(() => {})
    }
  }

  async stop(options: { restart?: boolean } = {}): Promise<DesktopPublicAccessStatus> {
    this.wanted = false
    const generation = ++this.generation
    if (!options.restart) {
      this.suspended = false
      this.rapidExitCount = 0
    }
    this.onlineSince = null
    this.suspendedGeneration = null
    this.cancelWakeRecovery()
    this.cancelHealthCheck()
    this.controller?.abort()
    this.controller = null
    this.attaching?.abort()
    this.attaching = null
    this.unsubscribe?.()
    this.unsubscribe = null
    const tunnel = this.tunnel
    this.tunnel = null
    this.established = null
    if (tunnel) this.stoppingTunnels.add(tunnel)
    if (this.retry) clearTimeout(this.retry)
    this.retry = null
    this.retryCount = 0

    this.stopping++
    let closed = true
    try {
      for (const closing of [...this.stoppingTunnels]) {
        try {
          await closing.stop()
          this.stoppingTunnels.delete(closing)
        } catch {
          closed = false
        }
      }
      for (const retryStop of [...this.pendingStops]) {
        try {
          await retryStop()
          this.pendingStops.delete(retryStop)
        } catch {
          closed = false
        }
      }
      try {
        if (options.restart) await this.options.backend.request('/disable', 'POST', { reason: 'restart' })
        else await this.options.backend.request('/disable', 'POST')
      } catch {
        closed = false
      }
      if (generation === this.generation) {
        this.stopUnconfirmed = !closed
        this.update({
          publicUrl: null,
          phase: null,
          error: closed ? null : 'stop',
          state: !closed
            ? 'failed'
            : options.restart
              ? 'reconnecting'
              : this.isConfigured()
                ? 'disabled'
                : 'unconfigured',
        })
      }
    } finally {
      this.stopping--
    }
    return this.getStatus()
  }

  private canKeepTunnel(): boolean {
    return (
      this.wanted &&
      !this.disposed &&
      !this.stopUnconfirmed &&
      this.tunnel !== null &&
      this.established !== null &&
      this.established.key === this.tunnelKey()
    )
  }

  async serverUnavailable(): Promise<void> {
    this.cancelWakeRecovery()
    this.cancelHealthCheck()
    if (this.canKeepTunnel()) {
      this.attachment++
      this.attaching?.abort()
      this.attaching = null
      this.update({ state: 'reconnecting', phase: null, error: null, publicUrl: null })
      return
    }
    const resume = this.wanted
    const stopped = this.stop({ restart: resume })
    const generation = this.generation
    this.wanted = resume
    await stopped
    if (generation === this.generation && resume && !this.stopUnconfirmed) {
      this.update({ state: 'reconnecting' })
    }
  }

  async serverChanged(): Promise<void> {
    this.cancelWakeRecovery()
    this.cancelHealthCheck()
    if (this.canKeepTunnel()) {
      const attempt = this.reattach()
      this.track(attempt.then(() => this.getStatus()))
      if ((await attempt) !== 'failed') return
    }
    const resume = this.wanted
    const stopped = this.stop({ restart: resume })
    const generation = this.generation
    this.wanted = resume
    await stopped
    await this.pending?.catch(() => {})
    if (resume && this.current(generation) && !this.stopUnconfirmed) {
      await this.start(PUBLIC_ACCESS_CONSENT_VERSION).catch(() => {})
    }
  }

  private async reattach(): Promise<AttachOutcome> {
    const generation = this.generation
    const attachment = ++this.attachment
    const tunnel = this.tunnel
    const { publicUrl } = this.established!
    const port = this.settings.localPort
    this.attaching?.abort()
    const controller = new AbortController()
    this.attaching = controller
    const live = () => this.current(generation) && attachment === this.attachment && this.tunnel === tunnel
    this.update({ state: 'reconnecting', phase: 'checking', error: null, publicUrl: null })
    try {
      const enabled = await this.options.backend.request<{ port: number }>('/enable', 'POST', { port })
      if (!live()) return 'superseded'
      if (enabled.port !== port) return 'failed'
      await this.options.backend.request('/origin', 'PUT', { publicUrl })
      if (!live()) return 'superseded'
      const verified = await this.verifyPublicUrl(live, controller.signal)
      if (verified === null) return 'superseded'
      if (verified !== 'ok') return 'failed'
      this.consecutiveHealthFailures = 0
      this.update({ state: 'online', phase: null, error: null, publicUrl })
      return 'online'
    } catch {
      return live() ? 'failed' : 'superseded'
    } finally {
      if (this.attaching === controller) this.attaching = null
    }
  }

  async dispose(): Promise<void> {
    this.disposed = true
    this.syncKeepAwake()
    const pending = this.pending
    await this.stop()
    await pending?.catch(() => {})
  }
}
