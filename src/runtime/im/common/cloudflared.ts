/**
 * 轻量级 Cloudflare Tunnel 管理器（供 IM Runtime Worker 侧按需复用随包 cloudflared）
 *
 * 特性：
 *   - 自动定位随包 cloudflared（兼容 Electron 打包态 MUTARK_RESOURCES_PATH、独立 runtime.exe 同级目录与开发态 dist-runtime）；
 *   - 内置轻量本地 HTTP CONNECT 代理穿透桥（region1/2.v2.argotunnel.com:7844 + api.trycloudflare.com:443），
 *     确保在 Windows 系统代理 / Clash / v2ray 等环境下 Quick Tunnel 与 Named Tunnel 稳定连通；
 *   - 隔离环境变量与临时 HOME，退出时同步清理 Windows 子进程树。
 */

import { spawn, spawnSync, type ChildProcess } from 'node:child_process'
import { randomBytes } from 'node:crypto'
import { access, mkdtemp, rm, writeFile } from 'node:fs/promises'
import { constants, existsSync } from 'node:fs'
import http from 'node:http'
import net from 'node:net'
import os from 'node:os'
import path from 'node:path'
import tls from 'node:tls'
import type { Duplex } from 'node:stream'

const LOOPBACK = '127.0.0.1'
const EDGE_HOSTS = ['region1.v2.argotunnel.com', 'region2.v2.argotunnel.com'] as const
const QUICK_SERVICE_HOST = 'api.trycloudflare.com'
const QUICK_URL_RE = /https:\/\/(?!api\.)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.trycloudflare\.com(?![a-z0-9.-])/i
const PROXY_ENV_RE = /^(?:https?_proxy|all_proxy|no_proxy)$/i
const CF_ENV_RE = /^(?:TUNNEL_|CLOUDFLARED_|NO_AUTOUPDATE$)/i
const SERVER_REFUSAL_RE = /\bRegister tunnel error from server side\b/

export type MuseTunnelPhase = 'starting' | 'registering' | 'ready'

export interface MuseCloudflareTunnelOptions {
  mode: 'quick' | 'named'
  localPort: number
  token?: string
  proxyUrl?: string | null
  timeoutMs?: number
  onPhase?: (phase: MuseTunnelPhase) => void
  onExit?: (code: number | null, signal: NodeJS.Signals | null) => void
}

export interface MuseCloudflareTunnelHandle {
  url: string | null
  stop(): Promise<void>
}

export function resolveRuntimeCloudflared(opts: {
  resourcesPath?: string
  platform?: NodeJS.Platform
  arch?: string
} = {}): string {
  const override = process.env.MUTARK_CLOUDFLARED_PATH?.trim()
  if (override && existsSync(override)) return override

  const platform = opts.platform ?? process.platform
  const arch = opts.arch ?? process.arch
  const triple =
    platform === 'win32'
      ? arch === 'arm64'
        ? 'aarch64-pc-windows-msvc'
        : 'x86_64-pc-windows-msvc'
      : platform === 'darwin'
        ? arch === 'arm64'
          ? 'aarch64-apple-darwin'
          : 'x86_64-apple-darwin'
        : arch === 'arm64'
          ? 'aarch64-unknown-linux-gnu'
          : 'x86_64-unknown-linux-gnu'
  const suffix = platform === 'win32' ? '.exe' : ''
  const tripleName = `cloudflared-${triple}${suffix}`
  const plainName = `cloudflared${suffix}`

  const resDir = opts.resourcesPath ?? process.env.MUTARK_RESOURCES_PATH?.trim()
  const execDir = path.dirname(process.execPath)
  const candidates: string[] = []
  if (resDir) {
    candidates.push(
      path.join(resDir, 'cloudflared', tripleName),
      path.join(resDir, 'cloudflared', plainName),
      path.join(resDir, tripleName),
    )
  }
  candidates.push(
    path.join(execDir, 'cloudflared', tripleName),
    path.join(execDir, 'cloudflared', plainName),
    path.join(process.cwd(), 'dist-runtime', 'cloudflared', tripleName),
    path.join(process.cwd(), 'dist-runtime', 'cloudflared', plainName),
    path.join(os.homedir(), '.mutark', 'bin', tripleName),
  )

  for (const c of candidates) {
    if (existsSync(c)) return c
  }
  return candidates[0]!
}

interface ParsedHttpProxy {
  protocol: 'http:' | 'https:'
  host: string
  port: number
  authHeader?: string
}

function parseHttpProxy(proxyUrl: string): ParsedHttpProxy | null {
  try {
    const u = new URL(proxyUrl)
    if (u.protocol !== 'http:' && u.protocol !== 'https:') return null
    const port = u.port ? Number(u.port) : u.protocol === 'https:' ? 443 : 80
    if (!Number.isInteger(port) || port < 1 || port > 65535) return null
    const authHeader =
      u.username || u.password
        ? `Basic ${Buffer.from(`${decodeURIComponent(u.username)}:${decodeURIComponent(u.password)}`).toString('base64')}`
        : undefined
    return { protocol: u.protocol, host: u.hostname, port, authHeader }
  } catch {
    return null
  }
}

function connectViaHttpProxy(
  proxy: ParsedHttpProxy,
  targetHost: string,
  targetPort: number,
  timeoutMs = 10_000,
): Promise<Duplex> {
  return new Promise((resolve, reject) => {
    const sock: Duplex =
      proxy.protocol === 'https:'
        ? tls.connect({ host: proxy.host, port: proxy.port, servername: proxy.host })
        : net.connect({ host: proxy.host, port: proxy.port })

    let settled = false
    let buf = Buffer.alloc(0)
    const timer = setTimeout(() => {
      if (settled) return
      settled = true
      sock.destroy()
      reject(new Error('Proxy CONNECT timeout'))
    }, timeoutMs)

    const cleanup = () => {
      clearTimeout(timer)
      sock.off('data', onData)
      sock.off('error', onError)
      sock.off('close', onClose)
    }

    const fail = (err: Error) => {
      if (settled) return
      settled = true
      cleanup()
      sock.destroy()
      reject(err)
    }

    const onError = (err: Error) => fail(err)
    const onClose = () => fail(new Error('Proxy closed before CONNECT completed'))

    const onData = (chunk: Buffer) => {
      buf = Buffer.concat([buf, chunk])
      if (buf.length > 32 * 1024) {
        fail(new Error('Proxy response headers too large'))
        return
      }
      const sep = buf.indexOf('\r\n\r\n')
      if (sep < 0) return
      const headerText = buf.subarray(0, sep).toString('latin1')
      const statusLine = headerText.split('\r\n')[0] ?? ''
      if (!/^HTTP\/1\.[01]\s+200\b/i.test(statusLine)) {
        fail(new Error(`Proxy CONNECT rejected: ${statusLine}`))
        return
      }
      settled = true
      cleanup()
      const remainder = buf.subarray(sep + 4)
      if (remainder.length > 0) sock.unshift(remainder)
      resolve(sock)
    }

    sock.on('error', onError)
    sock.on('close', onClose)
    sock.on('data', onData)

    const writeConnect = () => {
      const lines = [
        `CONNECT ${targetHost}:${targetPort} HTTP/1.1`,
        `Host: ${targetHost}:${targetPort}`,
        'Proxy-Connection: Keep-Alive',
        ...(proxy.authHeader ? [`Proxy-Authorization: ${proxy.authHeader}`] : []),
        '',
        '',
      ]
      sock.write(lines.join('\r\n'))
    }

    if (proxy.protocol === 'https:') {
      sock.once('secureConnect', writeConnect)
    } else {
      sock.once('connect', writeConnect)
    }
  })
}

async function listenLoopback(server: net.Server | http.Server): Promise<string> {
  await new Promise<void>((resolve, reject) => {
    server.once('error', reject)
    server.listen(0, LOOPBACK, () => {
      server.off('error', reject)
      resolve()
    })
  })
  const addr = server.address()
  if (!addr || typeof addr === 'string') throw new Error('Failed to bind loopback proxy relay')
  return `${LOOPBACK}:${addr.port}`
}

async function startProxyRelay(proxy: ParsedHttpProxy): Promise<{
  edgeAddresses: string[]
  quickServiceUrl: string
  stop: () => Promise<void>
}> {
  const servers: Array<net.Server | http.Server> = []
  const sockets = new Set<Duplex>()
  const quickPath = `/${randomBytes(16).toString('hex')}`

  const track = <T extends Duplex>(s: T): T => {
    sockets.add(s)
    s.once('close', () => sockets.delete(s))
    s.on('error', () => {})
    return s
  }

  const stop = async () => {
    for (const s of sockets) s.destroy()
    await Promise.all(
      servers.map(
        srv =>
          new Promise<void>(resolve => {
            try {
              srv.close(() => resolve())
            } catch {
              resolve()
            }
          }),
      ),
    )
  }

  try {
    const edgeAddresses: string[] = []
    for (let i = 0; i < 4; i++) {
      const host = EDGE_HOSTS[i % EDGE_HOSTS.length]!
      const srv = net.createServer({ pauseOnConnect: true }, client => {
        track(client)
        void connectViaHttpProxy(proxy, host, 7844)
          .then(upstream => {
            track(upstream)
            if (client.destroyed) {
              upstream.destroy()
              return
            }
            client.once('error', () => upstream.destroy())
            client.once('close', () => upstream.destroy())
            upstream.once('error', () => client.destroy())
            upstream.once('close', () => {
              if (!upstream.readableEnded) client.destroy()
            })
            upstream.pipe(client)
            client.pipe(upstream)
            client.resume()
          })
          .catch(() => client.destroy())
      })
      servers.push(srv)
      edgeAddresses.push(await listenLoopback(srv))
    }

    const quickSrv = http.createServer((req, res) => {
      if (req.method !== 'POST' || req.url !== `${quickPath}/tunnel`) {
        res.writeHead(404)
        res.end()
        return
      }
      const chunks: Buffer[] = []
      let total = 0
      req.on('data', (c: Buffer) => {
        total += c.length
        if (total <= 8192) chunks.push(c)
      })
      req.on('end', () => {
        const body = Buffer.concat(chunks)
        void (async () => {
          try {
            const raw = await connectViaHttpProxy(proxy, QUICK_SERVICE_HOST, 443)
            const tlsSock = track(
              tls.connect({
                socket: raw,
                servername: QUICK_SERVICE_HOST,
                rejectUnauthorized: true,
              }),
            )
            const agent = new http.Agent({ keepAlive: false })
            ;(agent as unknown as { createConnection: () => Duplex }).createConnection = () => tlsSock
            const up = http.request(
              {
                agent,
                hostname: QUICK_SERVICE_HOST,
                port: 443,
                path: '/tunnel',
                method: 'POST',
                headers: {
                  Host: QUICK_SERVICE_HOST,
                  'Content-Type': 'application/json',
                  'Content-Length': String(body.length),
                  Accept: 'application/json',
                  'User-Agent': req.headers['user-agent'] || 'cloudflared',
                },
              },
              upRes => {
                const respChunks: Buffer[] = []
                upRes.on('data', (d: Buffer) => respChunks.push(d))
                upRes.on('end', () => {
                  const out = Buffer.concat(respChunks)
                  res.writeHead(upRes.statusCode ?? 502, {
                    'Content-Type': upRes.headers['content-type'] || 'application/json',
                    'Content-Length': String(out.length),
                  })
                  res.end(out)
                  agent.destroy()
                })
              },
            )
            up.on('error', () => {
              if (!res.headersSent) res.writeHead(502)
              res.end()
              agent.destroy()
            })
            up.end(body)
          } catch {
            if (!res.headersSent) res.writeHead(502)
            res.end()
          }
        })()
      })
    })
    servers.push(quickSrv)
    const quickAddr = await listenLoopback(quickSrv)

    return {
      edgeAddresses,
      quickServiceUrl: `http://${quickAddr}${quickPath}`,
      stop,
    }
  } catch (err) {
    await stop()
    throw err
  }
}

function killTree(child: ChildProcess): void {
  if (!child.pid) return
  if (process.platform === 'win32') {
    try {
      spawnSync('taskkill', ['/PID', String(child.pid), '/T', '/F'], {
        stdio: 'ignore',
        timeout: 3_000,
        windowsHide: true,
      })
      return
    } catch {
      /* fallback */
    }
  }
  try {
    child.kill('SIGTERM')
  } catch {
    /* ignore */
  }
}

export async function startMuseCloudflareTunnel(
  opts: MuseCloudflareTunnelOptions,
): Promise<MuseCloudflareTunnelHandle> {
  const binary = resolveRuntimeCloudflared()
  try {
    await access(binary, process.platform === 'win32' ? constants.F_OK : constants.X_OK)
  } catch {
    throw new Error(`未找到随包 cloudflared 组件（${binary}），请检查安装包或切换到自定义反代模式`)
  }

  const workDir = await mkdtemp(path.join(os.tmpdir(), 'mutark-muse-cf-'))
  const configPath = path.join(workDir, 'config.yml')
  await writeFile(configPath, '{}\n', { mode: 0o600 })

  const parsedProxy = opts.proxyUrl ? parseHttpProxy(opts.proxyUrl) : null
  const relay = parsedProxy ? await startProxyRelay(parsedProxy) : null

  const env: NodeJS.ProcessEnv = {}
  for (const [k, v] of Object.entries(process.env)) {
    if (!PROXY_ENV_RE.test(k) && !CF_ENV_RE.test(k)) env[k] = v
  }
  env.HOME = workDir
  env.USERPROFILE = workDir
  env.NO_AUTOUPDATE = 'true'
  if (opts.mode === 'named' && opts.token?.trim()) {
    env.TUNNEL_TOKEN = opts.token.trim()
  }

  const args = [
    '--no-autoupdate',
    '--config',
    configPath,
    'tunnel',
    '--metrics',
    '127.0.0.1:0',
    '--protocol',
    'http2',
  ]
  if (relay) {
    args.push('--no-prechecks')
    for (const addr of relay.edgeAddresses) args.push('--edge', addr)
  }
  if (opts.mode === 'quick') {
    if (relay) args.push('--quick-service', relay.quickServiceUrl)
    args.push('--url', `http://127.0.0.1:${opts.localPort}`)
  } else {
    args.push('run')
  }

  opts.onPhase?.('starting')
  const child = spawn(binary, args, {
    cwd: workDir,
    env,
    windowsHide: true,
    stdio: ['ignore', 'pipe', 'pipe'],
  })

  let stopped = false
  let settled = false
  let quickUrl: string | null = null
  let registered = false
  let refusals = 0
  let logTail = ''

  const stop = async () => {
    if (stopped) return
    stopped = true
    killTree(child)
    if (relay) await relay.stop().catch(() => {})
    await rm(workDir, { recursive: true, force: true }).catch(() => {})
  }

  try {
    const resolvedUrl = await new Promise<string | null>((resolve, reject) => {
      const timer = setTimeout(() => {
        if (settled) return
        settled = true
        reject(
          new Error(
            opts.mode === 'quick'
              ? 'Cloudflare Quick Tunnel 启动超时（请检查网络或代理设置）'
              : 'Cloudflare Named Tunnel 注册超时（请检查 Tunnel Token 与网络）',
          ),
        )
      }, opts.timeoutMs ?? 35_000)

      const done = (val: string | null) => {
        if (settled) return
        settled = true
        clearTimeout(timer)
        resolve(val)
      }

      const fail = (err: Error) => {
        if (settled) return
        settled = true
        clearTimeout(timer)
        reject(err)
      }

      const inspectChunk = (chunk: Buffer) => {
        const text = chunk.toString('utf8')
        logTail = (logTail + text).slice(-4096)
        for (const rawLine of text.split(/\r?\n/)) {
          const line = rawLine.trim()
          if (!line) continue

          if (opts.mode === 'quick' && !quickUrl) {
            const m = line.match(QUICK_URL_RE)
            if (m) {
              quickUrl = m[0].toLowerCase()
              opts.onPhase?.('registering')
            }
          }

          if (/\bRegistered tunnel connection\b/i.test(line)) {
            registered = true
            opts.onPhase?.('ready')
          }

          if (opts.mode === 'named' && SERVER_REFUSAL_RE.test(line)) {
            refusals += 1
            if (refusals >= 2) {
              fail(new Error('Cloudflare Tunnel Token 无效或已被服务端拒绝'))
              return
            }
          }

          if (opts.mode === 'quick' && quickUrl && registered) {
            done(quickUrl)
            return
          }
          if (opts.mode === 'named' && registered) {
            done(null)
            return
          }
        }
      }

      child.stdout?.on('data', inspectChunk)
      child.stderr?.on('data', inspectChunk)
      child.on('error', err => fail(new Error(`启动 cloudflared 失败: ${err.message}`)))
      child.on('exit', (code, signal) => {
        if (!settled) {
          const tailLine =
            logTail
              .split(/\r?\n/)
              .map(s => s.trim())
              .filter(Boolean)
              .slice(-1)[0] ?? ''
          fail(new Error(`cloudflared 异常退出 (code=${code ?? 'null'}): ${tailLine.slice(0, 180)}`))
        } else if (!stopped) {
          opts.onExit?.(code, signal)
        }
      })
    })

    return { url: resolvedUrl, stop }
  } catch (err) {
    await stop()
    throw err
  }
}
