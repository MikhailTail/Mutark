/**
 * IM Adapter 子进程监督器（ImAdapterSupervisor）
 *
 * 架构亮点（零额外安装包体积）：
 *   - 复用当前运行的 mutark-runtime 可执行文件（或开发态 src/runtime/server/index.ts），
 *     通过 `--im-adapter <platform>` 派生独立隔离的子进程；
 *   - 单平台崩溃仅重启该平台（指数退避 2s..60s，连续 5 次熔断，稳定运行 60s 清零计数）；
 *   - 统一维护 7 大平台的实时健康状态（stopped / starting / online / reconnecting / auth_expired / error），
 *     通过 leaseId 防止旧进程心跳污染新实例；
 *   - 退出时同步清理 Windows 进程树（taskkill /T /F）避免僵尸子进程。
 */

import { spawn, spawnSync, type ChildProcess } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { resolve } from 'node:path'
import { getActiveProxyUrl } from '../persist/runtimeSettings.js'
import { ImConfigStore } from './configStore.js'
import {
  IM_PLATFORMS,
  isPlatformConfigured,
  isPlatformEnabled,
  type AdapterHealthState,
  type AdapterRuntimeMeta,
  type AdapterRuntimeReport,
  type AdapterRuntimeStatus,
  type ImPlatform,
} from './types.js'

const BACKOFF_BASE_MS = 2_000
const BACKOFF_MAX_MS = 60_000
const MAX_CONSECUTIVE_CRASHES = 5
const STABLE_UPTIME_MS = 60_000
const HEARTBEAT_STALE_MS = 60_000

type ManagedWorker = {
  platform: ImPlatform
  child: ChildProcess | null
  leaseId: string | null
  state: AdapterHealthState
  startedAt: number | null
  connectedAt: number | null
  lastHeartbeatAt: number | null
  lastInboundAt: number | null
  lastOutboundAt: number | null
  lastError: string | null
  errorCode: string | null
  consecutiveFailures: number
  accountLabel: string | null
  meta: AdapterRuntimeMeta | null
  restartTimer: ReturnType<typeof setTimeout> | null
  stopping: boolean
}

export interface ImAdapterSupervisorOptions {
  configStore: ImConfigStore
  /** Runtime 本地监听地址（如 http://127.0.0.1:17456） */
  getServerBaseUrl: () => string
  /** 本地鉴权 token（仅注入给受信任的 IM Worker 子进程，绝不落盘） */
  authToken: string
  /** 是否为单文件编译态（mutark-runtime.exe） */
  isCompiledRuntime: boolean
  /** 开发态入口脚本路径 */
  entryScriptPath?: string
}

function terminateChildTree(child: ChildProcess, sync = false): void {
  const pid = child.pid
  if (!pid) return
  if (process.platform === 'win32') {
    try {
      if (sync) {
        spawnSync('taskkill', ['/PID', String(pid), '/T', '/F'], {
          stdio: 'ignore',
          windowsHide: true,
        })
      } else {
        const killer = spawn('taskkill', ['/PID', String(pid), '/T', '/F'], {
          stdio: 'ignore',
          windowsHide: true,
        })
        killer.on('error', () => {
          try { child.kill('SIGKILL') } catch { /* ignore */ }
        })
      }
      return
    } catch {
      /* fallback below */
    }
  }
  try {
    child.kill('SIGTERM')
  } catch {
    /* ignore */
  }
}

export class ImAdapterSupervisor {
  private readonly workers = new Map<ImPlatform, ManagedWorker>()
  private readonly opts: ImAdapterSupervisorOptions
  private closed = false

  constructor(opts: ImAdapterSupervisorOptions) {
    this.opts = opts
    for (const platform of IM_PLATFORMS) {
      this.workers.set(platform, {
        platform,
        child: null,
        leaseId: null,
        state: 'stopped',
        startedAt: null,
        connectedAt: null,
        lastHeartbeatAt: null,
        lastInboundAt: null,
        lastOutboundAt: null,
        lastError: null,
        errorCode: null,
        consecutiveFailures: 0,
        accountLabel: null,
        meta: null,
        restartTimer: null,
        stopping: false,
      })
    }
  }

  /** 启动所有已配置且未禁用的平台 Worker */
  startAllEnabled(): void {
    if (this.closed) return
    const config = this.opts.configStore.readDecryptedSync()
    for (const platform of IM_PLATFORMS) {
      if (isPlatformEnabled(config, platform)) {
        this.spawnPlatform(platform)
      }
    }
  }

  /** 同步配置变更：已启用的重启或启动，未启用/已解绑的停止 */
  syncWithConfig(target?: ImPlatform): void {
    if (this.closed) return
    const config = this.opts.configStore.readDecryptedSync()
    const targets: readonly ImPlatform[] = target ? [target] : IM_PLATFORMS
    for (const platform of targets) {
      const shouldRun = isPlatformEnabled(config, platform)
      const worker = this.workers.get(platform)!
      if (shouldRun) {
        this.stopPlatform(platform)
        worker.consecutiveFailures = 0
        worker.lastError = null
        worker.errorCode = null
        this.spawnPlatform(platform)
      } else {
        this.stopPlatform(platform)
      }
    }
  }

  /** 重启单个或全部已启用平台 */
  restart(target?: ImPlatform): { restarted: ImPlatform[] } {
    if (this.closed) return { restarted: [] }
    const config = this.opts.configStore.readDecryptedSync()
    const targets: readonly ImPlatform[] = target ? [target] : IM_PLATFORMS
    const restarted: ImPlatform[] = []
    for (const platform of targets) {
      this.stopPlatform(platform)
      const worker = this.workers.get(platform)!
      worker.consecutiveFailures = 0
      worker.lastError = null
      worker.errorCode = null
      if (isPlatformEnabled(config, platform)) {
        this.spawnPlatform(platform)
        restarted.push(platform)
      }
    }
    return { restarted }
  }

  /** 接收来自 Worker 的实时健康态与收发时间戳上报 */
  acceptReport(report: AdapterRuntimeReport): boolean {
    const worker = this.workers.get(report.platform)
    if (!worker || !worker.leaseId || worker.leaseId !== report.leaseId) {
      return false
    }
    const now = Date.now()
    worker.state = report.state
    worker.lastHeartbeatAt = now
    if (report.connectedAt !== undefined) worker.connectedAt = report.connectedAt
    if (report.state === 'online' && !worker.connectedAt) worker.connectedAt = now
    if (report.lastInboundAt !== undefined) worker.lastInboundAt = report.lastInboundAt
    if (report.lastOutboundAt !== undefined) worker.lastOutboundAt = report.lastOutboundAt
    if (report.lastError !== undefined) worker.lastError = report.lastError
    if (report.errorCode !== undefined) worker.errorCode = report.errorCode
    if (report.accountLabel !== undefined) worker.accountLabel = report.accountLabel
    if (report.meta !== undefined) worker.meta = report.meta
    if (report.state === 'online') {
      worker.consecutiveFailures = 0
    }
    return true
  }

  /** 获取全部平台当前快照 */
  getStatuses(): AdapterRuntimeStatus[] {
    const config = this.opts.configStore.readDecryptedSync()
    const now = Date.now()
    return IM_PLATFORMS.map(platform => {
      const worker = this.workers.get(platform)!
      const configured = isPlatformConfigured(config, platform)
      const enabled = isPlatformEnabled(config, platform)
      let state = worker.state
      // 若子进程活着但超过 60s 无心跳，标记为 reconnecting 避免假在线
      if (
        state === 'online' &&
        worker.lastHeartbeatAt &&
        now - worker.lastHeartbeatAt > HEARTBEAT_STALE_MS
      ) {
        state = 'reconnecting'
      }
      return {
        platform,
        configured,
        enabled,
        state: enabled ? state : 'stopped',
        pid: worker.child?.pid ?? null,
        startedAt: worker.startedAt,
        connectedAt: worker.connectedAt,
        lastHeartbeatAt: worker.lastHeartbeatAt,
        lastInboundAt: worker.lastInboundAt,
        lastOutboundAt: worker.lastOutboundAt,
        lastError: worker.lastError,
        errorCode: worker.errorCode,
        consecutiveFailures: worker.consecutiveFailures,
        accountLabel: worker.accountLabel,
        ...(worker.meta ? { meta: worker.meta } : {}),
      }
    })
  }

  /** 主进程退出时同步终结所有 Worker */
  shutdown(sync = false): void {
    this.closed = true
    for (const platform of IM_PLATFORMS) {
      this.stopPlatform(platform, sync)
    }
  }

  private stopPlatform(platform: ImPlatform, sync = false): void {
    const worker = this.workers.get(platform)
    if (!worker) return
    if (worker.restartTimer) {
      clearTimeout(worker.restartTimer)
      worker.restartTimer = null
    }
    worker.stopping = true
    worker.leaseId = null
    const child = worker.child
    worker.child = null
    worker.state = 'stopped'
    worker.startedAt = null
    worker.connectedAt = null
    worker.meta = null
    if (child) {
      terminateChildTree(child, sync)
    }
  }

  private spawnPlatform(platform: ImPlatform): void {
    if (this.closed) return
    const worker = this.workers.get(platform)!
    if (worker.child) return

    const serverUrl = this.opts.getServerBaseUrl()
    if (!serverUrl) return

    const leaseId = randomUUID()
    const proxyUrl = getActiveProxyUrl()
    const env: NodeJS.ProcessEnv = {
      ...process.env,
      MUTARK_IM_PLATFORM: platform,
      MUTARK_IM_LEASE_ID: leaseId,
      MUTARK_IM_SERVER_URL: serverUrl,
      MUTARK_IM_BASE_DIR: this.opts.configStore.getBaseDir(),
      ...(this.opts.authToken ? { MUTARK_IM_TOKEN: this.opts.authToken } : {}),
    }
    if (proxyUrl) {
      env.HTTP_PROXY = proxyUrl
      env.HTTPS_PROXY = proxyUrl
      env.ALL_PROXY = proxyUrl
    }

    const args = this.opts.isCompiledRuntime
      ? ['--im-adapter', platform]
      : [
          'run',
          resolve(this.opts.entryScriptPath ?? joinDefaultEntry()),
          '--im-adapter',
          platform,
        ]

    worker.stopping = false
    worker.leaseId = leaseId
    worker.state = 'starting'
    worker.startedAt = Date.now()
    worker.connectedAt = null
    worker.lastHeartbeatAt = Date.now()

    const child = spawn(process.execPath, args, {
      env,
      stdio: ['ignore', 'pipe', 'pipe'],
      windowsHide: true,
    })
    worker.child = child

    let stderrTail = ''
    child.stdout?.on('data', chunk => {
      const line = String(chunk).trim()
      if (line) console.log(`[im:${platform}] ${line}`)
    })
    child.stderr?.on('data', chunk => {
      const text = String(chunk)
      stderrTail = (stderrTail + text).slice(-800)
      const line = text.trim()
      if (line) console.error(`[im:${platform}] ${line}`)
    })

    child.on('error', err => {
      if (worker.child !== child) return
      worker.lastError = err.message
      worker.state = 'error'
    })

    child.on('exit', (code, signal) => {
      if (worker.child !== child) return
      worker.child = null
      worker.leaseId = null

      if (worker.stopping || this.closed) {
        worker.state = 'stopped'
        return
      }

      // 干净退出（exit 0，如未配置或被租约抢占）不再自动拉起
      if (code === 0) {
        worker.state = 'stopped'
        return
      }

      // 认证失效（exit 42）不无脑重试，等待用户重新扫码或修改凭据
      if (code === 42) {
        worker.state = 'auth_expired'
        worker.errorCode = 'AUTH_EXPIRED'
        worker.lastError = worker.lastError || extractLastErrorLine(stderrTail) || '认证已失效，请重新绑定'
        return
      }

      const uptime = worker.startedAt ? Date.now() - worker.startedAt : 0
      if (uptime >= STABLE_UPTIME_MS) {
        worker.consecutiveFailures = 0
      }
      worker.consecutiveFailures += 1
      worker.lastError =
        worker.lastError ||
        extractLastErrorLine(stderrTail) ||
        `进程异常退出 (code=${code ?? 'null'}, signal=${signal ?? 'none'})`

      if (worker.consecutiveFailures >= MAX_CONSECUTIVE_CRASHES) {
        worker.state = 'error'
        worker.errorCode = 'MAX_RETRIES_EXCEEDED'
        console.error(
          `[im:${platform}] 连续崩溃 ${worker.consecutiveFailures} 次，已熔断停止自动重启`,
        )
        return
      }

      worker.state = 'reconnecting'
      const delay = Math.min(
        BACKOFF_BASE_MS * 2 ** (worker.consecutiveFailures - 1),
        BACKOFF_MAX_MS,
      )
      worker.restartTimer = setTimeout(() => {
        worker.restartTimer = null
        if (this.closed || worker.stopping) return
        const cfg = this.opts.configStore.readDecryptedSync()
        if (isPlatformEnabled(cfg, platform)) {
          this.spawnPlatform(platform)
        }
      }, delay)
    })
  }
}

function joinDefaultEntry(): string {
  return resolve(import.meta.dir, '../server/index.ts')
}

function extractLastErrorLine(tail: string): string | null {
  const lines = tail
    .split(/\r?\n/)
    .map(s => s.trim())
    .filter(Boolean)
  return lines.length > 0 ? lines[lines.length - 1]!.slice(0, 240) : null
}
