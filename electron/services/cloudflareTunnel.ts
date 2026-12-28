/**
 * Cloudflare 隧道子进程监管器 —— 移植自 cc-haha desktop/electron/services/cloudflareTunnel.ts
 *
 * 职责：
 *   - 定位随包分发的 `cloudflared` 可执行文件（兼容开发态与打包态 extraResources）；
 *   - 隔离环境变量（清空外部代理与 TUNNEL_* 避免串味），经 `cloudflareProxy` 穿透本地/系统代理；
 *   - 支持 Quick Tunnel（提取 trycloudflare.com URL + 确认边缘注册）与 Named Tunnel（监控推送路由）；
 *   - 2 次边缘拒登立判 `token` 错误；退出清理临时配置目录与代理桥。
 */

import { spawn, spawnSync, type ChildProcess } from 'node:child_process'
import { access, mkdtemp, rm, writeFile } from 'node:fs/promises'
import { constants, existsSync } from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { startCloudflareProxyTransport } from './cloudflareProxy'

export type CloudflareTunnelPhase = 'starting' | 'registering' | 'ready'
export type CloudflareTunnelErrorCode = 'runtime' | 'network' | 'configuration' | 'proxy' | 'token' | 'route'

export class CloudflareTunnelError extends Error {
  constructor(
    public readonly code: CloudflareTunnelErrorCode,
    message: string,
    public readonly retryStop?: () => Promise<void>,
    cause?: unknown,
  ) {
    super(message, cause === undefined ? undefined : { cause })
    this.name = 'CloudflareTunnelError'
  }
}

export interface CloudflareTunnelOptions {
  mode: 'quick' | 'named'
  localPort: number
  token?: string
  proxyUrl?: string
  signal?: AbortSignal
  onPhase?: (phase: CloudflareTunnelPhase) => void
}

export interface CloudflareTunnelExit {
  code: number | null
  signal: NodeJS.Signals | null
}

export interface CloudflareTunnelRoute {
  hostname?: string
  service?: string
}

export interface CloudflareTunnelRouteWait {
  timeoutMs?: number
  signal?: AbortSignal
}

export interface CloudflareTunnel {
  url: string | null
  publishedRoutes(
    seen: CloudflareTunnelRoute[] | null,
    wait?: CloudflareTunnelRouteWait,
  ): Promise<CloudflareTunnelRoute[] | null>
  stop(): Promise<void>
  onExit(callback: (exit: CloudflareTunnelExit) => void): () => void
}

export interface CloudflareTunnelDependencies {
  binaryPath?: string
  resourcesPath?: string
  appPath?: string
  spawn?: typeof spawn
  env?: NodeJS.ProcessEnv
  timeoutMs?: number
  stopTimeoutMs?: number
  temporaryDirectory?: string
  startProxyTransport?: typeof startCloudflareProxyTransport
}

const PROXY_ENV_RE = /^(?:https?_proxy|all_proxy|no_proxy)$/i
const CLOUDFLARE_ENV_RE = /^(?:TUNNEL_|CLOUDFLARED_|NO_AUTOUPDATE$)/i
const QUICK_URL_RE = /https:\/\/(?!api\.)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.trycloudflare\.com(?![a-z0-9.-])/i
const LOG_WINDOW_BYTES = 16 * 1024
const MAX_LOG_LINE_BYTES = 256 * 1024
const SERVER_REFUSAL_RE = /\bRegister tunnel error from server side\b/
const TOKEN_REFUSALS = 2
const PUSHED_CONFIG_RE = /\bUpdated to new configuration\b.*?\bconfig=("(?:[^"\\]|\\.)*")/
const DEFAULT_START_TIMEOUT_MS = 30_000
const DEFAULT_STOP_TIMEOUT_MS = 2_000

export function resolveHostTriple(platform: NodeJS.Platform = process.platform, arch: string = process.arch): string {
  if (platform === 'win32') return arch === 'arm64' ? 'aarch64-pc-windows-msvc' : 'x86_64-pc-windows-msvc'
  if (platform === 'darwin') return arch === 'arm64' ? 'aarch64-apple-darwin' : 'x86_64-apple-darwin'
  return arch === 'arm64' ? 'aarch64-unknown-linux-gnu' : 'x86_64-unknown-linux-gnu'
}

export function resolveBundledCloudflared(opts: {
  resourcesPath?: string
  appPath?: string
  platform?: NodeJS.Platform
  arch?: string
} = {}): string {
  const platform = opts.platform ?? process.platform
  const arch = opts.arch ?? process.arch
  const triple = resolveHostTriple(platform, arch)
  const suffix = platform === 'win32' ? '.exe' : ''
  const tripleName = `cloudflared-${triple}${suffix}`
  const plainName = `cloudflared${suffix}`

  const candidates: string[] = []
  if (opts.resourcesPath) {
    candidates.push(
      path.join(opts.resourcesPath, 'cloudflared', tripleName),
      path.join(opts.resourcesPath, 'cloudflared', plainName),
      path.join(opts.resourcesPath, tripleName),
    )
  }
  const base = (opts.appPath ?? process.cwd()).replace(/\.asar$/, '.asar.unpacked')
  candidates.push(
    path.join(base, 'dist-runtime', 'cloudflared', tripleName),
    path.join(base, 'dist-runtime', 'cloudflared', plainName),
    path.join(os.homedir(), '.mutark', 'bin', tripleName),
  )

  for (const c of candidates) {
    if (existsSync(c)) return c
  }
  return candidates[0]!
}

export function cloudflareProcessEnvironment(
  source: NodeJS.ProcessEnv,
  directory: string,
  token?: string,
): NodeJS.ProcessEnv {
  const environment: NodeJS.ProcessEnv = {}
  for (const [key, value] of Object.entries(source)) {
    if (!PROXY_ENV_RE.test(key) && !CLOUDFLARE_ENV_RE.test(key)) environment[key] = value
  }
  environment.HOME = directory
  environment.USERPROFILE = directory
  environment.XDG_CONFIG_HOME = directory
  environment.NO_AUTOUPDATE = 'true'
  if (token) environment.TUNNEL_TOKEN = token
  return environment
}

function aborted(): Error {
  const error = new Error('Cloudflare connection cancelled')
  error.name = 'AbortError'
  return error
}

function validateOptions(options: CloudflareTunnelOptions) {
  if (
    (options.mode !== 'quick' && options.mode !== 'named') ||
    !Number.isInteger(options.localPort) ||
    options.localPort < 1024 ||
    options.localPort > 65535
  ) {
    throw new CloudflareTunnelError('configuration', 'Invalid Cloudflare connection configuration')
  }
  if (
    options.mode === 'named' &&
    (typeof options.token !== 'string' || !/^[A-Za-z0-9_+/=-]{20,8192}$/.test(options.token))
  ) {
    throw new CloudflareTunnelError('token', 'A Cloudflare Tunnel Token is required')
  }
}

function isLoopbackAddress(value: string): boolean {
  try {
    const parsed = new URL(`http://${value}`)
    return (
      ['127.0.0.1', '[::1]'].includes(parsed.hostname) &&
      !!parsed.port &&
      parsed.pathname === '/' &&
      !parsed.search &&
      !parsed.hash &&
      !parsed.username &&
      !parsed.password
    )
  } catch {
    return false
  }
}

function isLoopbackService(value: string): boolean {
  try {
    const parsed = new URL(value)
    return (
      parsed.protocol === 'http:' &&
      ['127.0.0.1', '[::1]'].includes(parsed.hostname) &&
      !!parsed.port &&
      !parsed.search &&
      !parsed.hash &&
      !parsed.username &&
      !parsed.password
    )
  } catch {
    return false
  }
}

export function readPublishedRoutes(line: string): CloudflareTunnelRoute[] | null {
  const quoted = line.match(PUSHED_CONFIG_RE)?.[1]
  if (!quoted) return null
  try {
    const configuration: unknown = JSON.parse(JSON.parse(quoted) as string)
    const ingress =
      configuration && typeof configuration === 'object' ? (configuration as { ingress?: unknown }).ingress : undefined
    if (!Array.isArray(ingress)) return null
    return ingress
      .filter((rule): rule is Record<string, unknown> => !!rule && typeof rule === 'object')
      .map(rule => ({
        ...(typeof rule.hostname === 'string' && rule.hostname ? { hostname: rule.hostname } : {}),
        ...(typeof rule.service === 'string' ? { service: rule.service } : {}),
      }))
  } catch {
    return null
  }
}

function reachesGateway(route: CloudflareTunnelRoute, localPort: number): boolean {
  try {
    const service = new URL(route.service ?? '')
    return service.protocol === 'http:' && ['127.0.0.1', 'localhost'].includes(service.hostname) && Number(service.port) === localPort
  } catch {
    return false
  }
}

function hostnameOrigin(hostname: string): string | null {
  try {
    const url = new URL(`https://${hostname}`)
    return url.hostname === hostname.toLowerCase() && !url.port ? url.origin : null
  } catch {
    return null
  }
}

export function publishedGatewayOrigin(
  routes: CloudflareTunnelRoute[],
  localPort: number,
  preferred?: string,
): string | null {
  const gatewayRoutes = routes.filter(route => reachesGateway(route, localPort))
  if (preferred) {
    const host = new URL(preferred).hostname
    if (
      gatewayRoutes.some(route => {
        const pattern = route.hostname?.toLowerCase()
        return !pattern || pattern === host || (pattern.startsWith('*.') && host.endsWith(pattern.slice(1)))
      })
    ) {
      return preferred
    }
  }
  for (const route of gatewayRoutes) {
    const origin = route.hostname && !route.hostname.includes('*') ? hostnameOrigin(route.hostname) : null
    if (origin) return origin
  }
  return null
}

function forceKillChild(child: ChildProcess): void {
  if (process.platform === 'win32' && child.pid) {
    try {
      spawnSync('taskkill', ['/pid', String(child.pid), '/T', '/F'], {
        stdio: 'ignore',
        timeout: 2000,
        windowsHide: true,
      })
      return
    } catch {
      /* fallback */
    }
  }
  try { child.kill('SIGKILL') } catch { /* ignore */ }
}

export async function startCloudflareTunnel(
  options: CloudflareTunnelOptions,
  dependencies: CloudflareTunnelDependencies = {},
): Promise<CloudflareTunnel> {
  validateOptions(options)
  if (options.signal?.aborted) throw aborted()

  const binary =
    dependencies.binaryPath ??
    resolveBundledCloudflared({ resourcesPath: dependencies.resourcesPath, appPath: dependencies.appPath })
  try {
    await access(binary, process.platform === 'win32' ? constants.F_OK : constants.X_OK)
  } catch (error) {
    throw new CloudflareTunnelError('runtime', '内置 Cloudflare 连接组件不可用', undefined, error)
  }
  if (options.signal?.aborted) throw aborted()

  const directory = await mkdtemp(path.join(dependencies.temporaryDirectory ?? os.tmpdir(), 'mutark-cloudflared-'))
  let transport: Awaited<ReturnType<typeof startCloudflareProxyTransport>> | undefined
  let child: ChildProcess | undefined
  let cleanupPromise: Promise<void> | undefined
  let transportStopPromise: Promise<void> | undefined
  let stopPromise: Promise<void> | undefined
  let exited = false
  let stopping = false
  let exitInfo: CloudflareTunnelExit | undefined
  let startupSettled = false
  let startupTimer: ReturnType<typeof setTimeout> | undefined

  let resolveStartup!: (url: string | null) => void
  let rejectStartup!: (error: Error) => void
  let resolveExit!: () => void
  const exitCallbacks = new Set<(exit: CloudflareTunnelExit) => void>()
  const exit = new Promise<void>(resolve => { resolveExit = resolve })
  const startup = new Promise<string | null>((resolve, reject) => {
    resolveStartup = resolve
    rejectStartup = reject
  })
  void startup.catch(() => {})

  const reject = (error: Error) => {
    if (startupSettled) return
    startupSettled = true
    clearTimeout(startupTimer)
    rejectStartup(error)
  }

  const stopTransport = () => {
    transportStopPromise ??= transport?.stop() ?? Promise.resolve()
    return transportStopPromise
  }

  const cleanup = () => {
    cleanupPromise ??= (async () => {
      clearTimeout(startupTimer)
      options.signal?.removeEventListener('abort', onAbort)
      try { await stopTransport() } finally { await rm(directory, { recursive: true, force: true }) }
    })()
    return cleanupPromise
  }

  const waitForExit = async (milliseconds: number): Promise<boolean> => {
    if (exited) return true
    let timer: ReturnType<typeof setTimeout> | undefined
    try {
      await Promise.race([exit, new Promise<void>(resolve => { timer = setTimeout(resolve, milliseconds) })])
      return exited
    } finally {
      clearTimeout(timer)
    }
  }

  const stop = () => {
    if (stopPromise) return stopPromise
    const operation = (async () => {
      stopping = true
      reject(aborted())
      if (child && !exited) {
        try { child.kill('SIGTERM') } catch { /* escalate below */ }
        if (!(await waitForExit(dependencies.stopTimeoutMs ?? DEFAULT_STOP_TIMEOUT_MS))) {
          forceKillChild(child)
          if (!(await waitForExit(dependencies.stopTimeoutMs ?? DEFAULT_STOP_TIMEOUT_MS))) {
            await stopTransport().catch(() => {})
            throw new CloudflareTunnelError('runtime', '无法确认 Cloudflare 连接进程已退出', stop)
          }
        }
      }
      await cleanup()
    })()
    stopPromise = operation
    void operation.catch(() => { if (stopPromise === operation) stopPromise = undefined })
    return operation
  }

  const onAbort = () => {
    reject(aborted())
    void stop().catch(() => {})
  }

  const notifyPhase = (value: CloudflareTunnelPhase) => {
    try { options.onPhase?.(value) } catch { /* ignore */ }
  }

  try {
    const configPath = path.join(directory, 'config.yml')
    await writeFile(configPath, '{}\n', { mode: 0o600 })
    if (options.proxyUrl) {
      try {
        transport = await (dependencies.startProxyTransport ?? startCloudflareProxyTransport)(options.proxyUrl, {
          signal: options.signal,
        })
        if (
          !transport.edgeAddresses.length ||
          transport.edgeAddresses.some(addr => !isLoopbackAddress(addr)) ||
          !isLoopbackService(transport.quickServiceUrl)
        ) {
          throw new Error('Invalid private proxy transport')
        }
      } catch (error) {
        throw options.signal?.aborted
          ? aborted()
          : new CloudflareTunnelError('proxy', '无法经当前网络代理连接 Cloudflare', undefined, error)
      }
    }
    if (options.signal?.aborted) throw aborted()

    const args = ['--no-autoupdate', '--config', configPath, 'tunnel', '--metrics', '127.0.0.1:0', '--protocol', 'http2']
    if (transport) {
      args.push('--no-prechecks')
      for (const addr of transport.edgeAddresses) args.push('--edge', addr)
    }
    if (options.mode === 'quick') {
      if (transport) args.push('--quick-service', transport.quickServiceUrl)
      args.push('--url', `http://127.0.0.1:${options.localPort}`)
    } else {
      args.push('run')
    }

    notifyPhase('starting')
    if (options.signal?.aborted) throw aborted()
    try {
      child = (dependencies.spawn ?? spawn)(binary, args, {
        cwd: directory,
        env: cloudflareProcessEnvironment(
          dependencies.env ?? process.env,
          directory,
          options.mode === 'named' ? options.token : undefined,
        ),
        windowsHide: true,
        stdio: ['ignore', 'pipe', 'pipe'],
      })
    } catch (error) {
      throw new CloudflareTunnelError('runtime', '启动 Cloudflare 连接组件失败', undefined, error)
    }

    let logWindow = ''
    let quickUrl: string | undefined
    let registered = false
    let startupErrorCode: CloudflareTunnelErrorCode | undefined
    let refusals = 0
    let partialLine = ''
    let routes: CloudflareTunnelRoute[] | null = null
    const routeWaiters = new Set<() => void>()
    const releaseRouteWaiters = () => {
      for (const release of [...routeWaiters]) release()
    }

    const onLines = (data: Buffer | string) => {
      const lines = (partialLine + String(data)).split('\n')
      partialLine = lines.pop()!
      if (partialLine.length > MAX_LOG_LINE_BYTES) partialLine = ''
      for (const line of lines) {
        if (!registered && SERVER_REFUSAL_RE.test(line)) refusals++
        const pushed = readPublishedRoutes(line)
        if (pushed) {
          routes = pushed
          releaseRouteWaiters()
        }
      }
    }

    const onData = (data: Buffer | string) => {
      if (stopping) return
      if (options.mode === 'named') onLines(data)
      if (startupSettled) return
      logWindow = (logWindow + String(data)).slice(-LOG_WINDOW_BYTES)
      quickUrl ??= logWindow.match(QUICK_URL_RE)?.[0]
      registered ||= /\bRegistered tunnel connection\b/.test(logWindow)
      if (/provided.*token.*not valid|invalid tunnel token|failed to parse tunnel token/i.test(logWindow)) {
        startupErrorCode = 'token'
      }
      if (/incorrect usage|flag provided but not defined|unknown flag|unknown command/i.test(logWindow)) {
        startupErrorCode = 'runtime'
      }
      if (!registered && refusals >= TOKEN_REFUSALS) {
        reject(new CloudflareTunnelError('token', 'Cloudflare 拒绝了这个 Tunnel Token'))
        return
      }
      if (registered && (options.mode === 'named' || quickUrl)) {
        startupSettled = true
        clearTimeout(startupTimer)
        notifyPhase('ready')
        resolveStartup(options.mode === 'quick' ? quickUrl! : null)
      }
    }

    const onExit = (code: number | null, signal: NodeJS.Signals | null = null) => {
      if (exited) return
      exited = true
      exitInfo = { code, signal }
      resolveExit()
      releaseRouteWaiters()
      reject(
        new CloudflareTunnelError(
          startupErrorCode ?? (options.proxyUrl ? 'proxy' : 'network'),
          'Cloudflare 连接在就绪前意外断开',
        ),
      )
      if (!stopping) {
        for (const cb of exitCallbacks) {
          try { cb(exitInfo) } catch { /* ignore */ }
        }
      }
      void cleanup().catch(() => {})
    }

    child.once('exit', onExit)
    child.once('error', error => {
      reject(new CloudflareTunnelError('runtime', '启动 Cloudflare 连接组件失败', undefined, error))
      if (!child?.pid) onExit(null)
      else void stop().catch(() => {})
    })
    child.stdout?.on('data', onData)
    child.stderr?.on('data', onData)
    options.signal?.addEventListener('abort', onAbort, { once: true })
    startupTimer = setTimeout(
      () => reject(new CloudflareTunnelError(options.proxyUrl ? 'proxy' : 'network', '连接 Cloudflare 超时')),
      dependencies.timeoutMs ?? DEFAULT_START_TIMEOUT_MS,
    )
    notifyPhase('registering')
    if (options.signal?.aborted) onAbort()

    const url = await startup
    if (exited || options.signal?.aborted) {
      throw options.signal?.aborted ? aborted() : new CloudflareTunnelError('network', 'Cloudflare 连接意外断开')
    }

    return {
      url,
      async publishedRoutes(seen, wait = {}) {
        if (
          routes === seen &&
          !exited &&
          !wait.signal?.aborted &&
          (wait.timeoutMs === undefined || wait.timeoutMs > 0)
        ) {
          let timer: ReturnType<typeof setTimeout> | undefined
          await new Promise<void>(resolve => {
            const release = () => {
              clearTimeout(timer)
              routeWaiters.delete(release)
              wait.signal?.removeEventListener('abort', release)
              resolve()
            }
            routeWaiters.add(release)
            wait.signal?.addEventListener('abort', release, { once: true })
            if (wait.timeoutMs !== undefined) timer = setTimeout(release, wait.timeoutMs)
          })
        }
        return routes
      },
      stop,
      onExit(callback) {
        exitCallbacks.add(callback)
        if (exitInfo && !stopping) {
          queueMicrotask(() => {
            if (exitCallbacks.has(callback)) {
              try { callback(exitInfo!) } catch { /* ignore */ }
            }
          })
        }
        return () => { exitCallbacks.delete(callback) }
      },
    }
  } catch (error) {
    await stop()
    if (error instanceof CloudflareTunnelError || (error instanceof Error && error.name === 'AbortError')) throw error
    throw new CloudflareTunnelError('runtime', '启动 Cloudflare 连接组件失败', undefined, error)
  }
}
