/**
 * Cloudflare 本地代理穿透桥 —— 移植自 cc-haha desktop/electron/services/cloudflareProxy.ts
 *
 * cloudflared 会直接建立 TCP 连接到边缘节点，其 Quick Tunnel 申请接口也无视 HTTP(S)_PROXY。
 * 本模块在本地回环地址起 4 个 TCP CONNECT 代理（转发至 region1/2.v2.argotunnel.com:7844）
 * 与 1 个本地 HTTP quick-service 代理（经同一代理转发至 api.trycloudflare.com:443），
 * 通过 `--edge` 与 `--quick-service` 喂给 cloudflared，确保 Windows 系统代理/手动代理下隧道稳健连通。
 */

import { randomBytes } from 'node:crypto'
import http from 'node:http'
import net from 'node:net'
import tls from 'node:tls'
import type { Duplex } from 'node:stream'

const LOOPBACK_HOST = '127.0.0.1'
const EDGE_HOSTS = ['region1.v2.argotunnel.com', 'region2.v2.argotunnel.com'] as const
const QUICK_SERVICE_HOST = 'api.trycloudflare.com'
const CONNECT_TIMEOUT_MS = 10_000
const QUICK_REQUEST_TIMEOUT_MS = 15_000
const MAX_QUICK_REQUEST_BYTES = 4096
const MAX_QUICK_RESPONSE_BYTES = 1024 * 1024
const MAX_CONNECT_HEADER_BYTES = 32 * 1024

export interface CloudflareProxyTransport {
  edgeAddresses: string[]
  quickServiceUrl: string
  stop(): Promise<void>
}

export interface CloudflareProxyOptions {
  signal?: AbortSignal
  connectTimeoutMs?: number
  requestTimeoutMs?: number
  ca?: tls.ConnectionOptions['ca']
}

export async function startCloudflareProxyTransport(
  proxyUrl: string,
  options: CloudflareProxyOptions = {},
): Promise<CloudflareProxyTransport> {
  const proxy = parseProxyUrl(proxyUrl)
  const controller = new AbortController()
  const servers: Array<net.Server | http.Server> = []
  const sockets = new Set<Duplex>()
  const quickPath = `/${randomBytes(24).toString('hex')}`
  let stopping: Promise<void> | null = null
  let starting = true

  const track = <T extends Duplex>(socket: T): T => {
    sockets.add(socket)
    socket.once('close', () => sockets.delete(socket))
    socket.on('error', () => {})
    return socket
  }

  const stop = (): Promise<void> => {
    if (stopping) return stopping
    controller.abort()
    options.signal?.removeEventListener('abort', onAbort)
    for (const socket of sockets) socket.destroy()
    stopping = Promise.all(servers.map(closeServer)).then(() => {})
    return stopping
  }

  const onAbort = () => {
    controller.abort()
    if (!starting) void stop()
  }
  options.signal?.addEventListener('abort', onAbort, { once: true })

  const connect = (host: string, port: number, signal: AbortSignal) =>
    connectProxy(proxy, host, port, signal, options.connectTimeoutMs ?? CONNECT_TIMEOUT_MS, track, options.ca)

  try {
    throwIfAborted(options.signal)
    const edgeAddresses: string[] = []
    for (let index = 0; index < 4; index++) {
      const edgeHost = EDGE_HOSTS[index % EDGE_HOSTS.length]!
      const server = net.createServer({ pauseOnConnect: true }, client => {
        track(client)
        const attempt = new AbortController()
        const cancel = () => attempt.abort()
        const signal = AbortSignal.any([controller.signal, attempt.signal])
        client.once('close', cancel)
        void connect(edgeHost, 7844, signal)
          .then(upstream => {
            if (signal.aborted || client.destroyed) {
              upstream.destroy()
              client.destroy()
              return
            }
            client.setKeepAlive(true, 15_000)
            client.setNoDelay(true)
            if (upstream instanceof net.Socket) {
              upstream.setKeepAlive(true, 15_000)
              upstream.setNoDelay(true)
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
      servers.push(server)
      edgeAddresses.push(await listen(server))
      throwIfAborted(controller.signal)
    }

    const quickServer = http.createServer((request, response) => {
      void handleQuickRequest(request, response)
    })
    quickServer.headersTimeout = 5000
    quickServer.requestTimeout = 5000
    quickServer.on('connection', track)
    quickServer.on('clientError', (_error, socket) => socket.destroy())
    servers.push(quickServer)
    const quickAddress = await listen(quickServer)
    throwIfAborted(controller.signal)

    async function handleQuickRequest(request: http.IncomingMessage, response: http.ServerResponse) {
      if (
        request.method !== 'POST' ||
        request.url !== `${quickPath}/tunnel` ||
        request.headers.host !== quickAddress ||
        request.headers.origin
      ) {
        response.writeHead(404, { Connection: 'close' })
        response.end()
        return
      }
      const attempt = new AbortController()
      const cancel = () => attempt.abort()
      const timeout = setTimeout(cancel, options.requestTimeoutMs ?? QUICK_REQUEST_TIMEOUT_MS)
      const signal = AbortSignal.any([controller.signal, attempt.signal])
      request.once('aborted', cancel)
      response.once('close', () => {
        if (!response.writableFinished) cancel()
      })
      let secureSocket: tls.TLSSocket | undefined
      let agent: http.Agent | undefined
      try {
        const body = await readLimitedBody(request, MAX_QUICK_REQUEST_BYTES, signal)
        const socket = await connect(QUICK_SERVICE_HOST, 443, signal)
        throwIfAborted(signal)
        const tlsSock = track(
          tls.connect({
            socket,
            host: LOOPBACK_HOST,
            port: 1,
            servername: QUICK_SERVICE_HOST,
            rejectUnauthorized: true,
            ...(options.ca ? { ca: options.ca } : {}),
          }),
        )
        secureSocket = tlsSock
        agent = new ConnectedHttpAgent(tlsSock)
        const result = await requestQuickService(agent, body, request.headers['user-agent'], signal)
        if (response.destroyed) return
        response.writeHead(result.status, {
          'Content-Type': 'application/json',
          'Cache-Control': 'no-store',
          Connection: 'close',
        })
        response.end(result.body)
      } catch {
        if (!response.destroyed) {
          response.writeHead(signal.aborted ? 504 : 502, {
            'Content-Type': 'application/json',
            'Cache-Control': 'no-store',
            Connection: 'close',
          })
          response.end(JSON.stringify({ success: false, errors: [{ message: 'Cloudflare proxy connection failed' }] }))
        }
      } finally {
        clearTimeout(timeout)
        request.off('aborted', cancel)
        agent?.destroy()
        secureSocket?.destroy()
      }
    }

    starting = false
    return { edgeAddresses, quickServiceUrl: `http://${quickAddress}${quickPath}`, stop }
  } catch (error) {
    starting = false
    await stop()
    throw error
  }
}

function parseProxyUrl(value: string): URL {
  try {
    const url = new URL(value)
    if (!['http:', 'https:'].includes(url.protocol) || !url.hostname || url.hash || url.search) throw new Error()
    decodeURIComponent(url.username)
    decodeURIComponent(url.password)
    return url
  } catch {
    throw new Error('Cloudflare requires a valid HTTP or HTTPS proxy')
  }
}

function connectProxy(
  proxy: URL,
  targetHost: string,
  targetPort: number,
  signal: AbortSignal,
  timeoutMs: number,
  track: <T extends Duplex>(socket: T) => T,
  ca: tls.ConnectionOptions['ca'],
): Promise<net.Socket> {
  return new Promise((resolve, reject) => {
    if (signal.aborted) {
      reject(new Error('Cloudflare proxy connection cancelled'))
      return
    }
    const authority = `${targetHost}:${targetPort}`
    const headers = [`CONNECT ${authority} HTTP/1.1`, `Host: ${authority}`, 'Proxy-Connection: keep-alive']
    if (proxy.username || proxy.password) {
      const credentials = `${decodeURIComponent(proxy.username)}:${decodeURIComponent(proxy.password)}`
      headers.push(`Proxy-Authorization: Basic ${Buffer.from(credentials).toString('base64')}`)
    }
    const host = proxy.hostname.replace(/^\[|\]$/g, '')
    const port = Number(proxy.port || (proxy.protocol === 'https:' ? 443 : 80))
    const secure = proxy.protocol === 'https:'
    let settled = false
    const socket = track(
      secure
        ? tls.connect({ host, port, servername: net.isIP(host) ? undefined : host, ...(ca ? { ca } : {}) })
        : net.connect({ host, port }),
    )
    let buffered = Buffer.alloc(0)
    const cleanup = () => {
      clearTimeout(timeout)
      signal.removeEventListener('abort', cancel)
      socket.off('data', onData)
      socket.off('error', socketError)
      socket.off('end', socketClosed)
      socket.off('close', socketClosed)
    }
    const fail = (error?: unknown) => {
      if (settled) return
      settled = true
      cleanup()
      socket.destroy()
      reject(new Error('Cloudflare proxy connection failed', error === undefined ? undefined : { cause: error }))
    }
    const socketError = (err: Error) => fail(err)
    const socketClosed = () => fail()
    const cancel = () => fail()
    const timeout = setTimeout(() => fail(), timeoutMs)
    const onData = (chunk: Buffer) => {
      buffered = Buffer.concat([buffered, chunk])
      const marker = buffered.indexOf('\r\n\r\n')
      if (marker < 0) {
        if (buffered.length > MAX_CONNECT_HEADER_BYTES) fail()
        return
      }
      if (marker + 4 > MAX_CONNECT_HEADER_BYTES) {
        fail()
        return
      }
      const statusLine = buffered.toString('latin1', 0, marker).split('\r\n', 1)[0] ?? ''
      const status = Number(statusLine.match(/^HTTP\/1\.[01][ \t]+(\d{3})(?:[ \t]|$)/)?.[1])
      if (!Number.isFinite(status) || status < 200 || status >= 300 || signal.aborted) {
        fail()
        return
      }
      cleanup()
      settled = true
      socket.pause()
      const rest = buffered.subarray(marker + 4)
      if (rest.length) socket.unshift(rest)
      resolve(socket)
    }
    signal.addEventListener('abort', cancel, { once: true })
    socket.on('data', onData)
    socket.once('error', socketError)
    socket.once('end', socketClosed)
    socket.once('close', socketClosed)
    socket.once(secure ? 'secureConnect' : 'connect', () => {
      if (!signal.aborted && !socket.destroyed) socket.write(`${headers.join('\r\n')}\r\n\r\n`)
    })
  })
}

class ConnectedHttpAgent extends http.Agent {
  constructor(private readonly socket: tls.TLSSocket) {
    super({ keepAlive: false })
  }
  override createConnection(): tls.TLSSocket {
    return this.socket
  }
}

function requestQuickService(
  agent: http.Agent,
  body: Buffer,
  userAgent: string | undefined,
  signal: AbortSignal,
): Promise<{ status: number; body: Buffer }> {
  return new Promise((resolve, reject) => {
    const request = http.request(
      {
        hostname: LOOPBACK_HOST,
        port: 1,
        path: '/tunnel',
        method: 'POST',
        headers: {
          Host: QUICK_SERVICE_HOST,
          'Content-Type': 'application/json',
          'Content-Length': String(body.length),
          ...(userAgent ? { 'User-Agent': userAgent } : {}),
        },
        agent,
        signal,
      },
      response => {
        void readLimitedBody(response, MAX_QUICK_RESPONSE_BYTES, signal).then(
          result => resolve({ status: response.statusCode ?? 502, body: result }),
          reject,
        )
      },
    )
    request.once('error', reject)
    request.end(body)
  })
}

async function readLimitedBody(stream: http.IncomingMessage, limit: number, signal: AbortSignal): Promise<Buffer> {
  const cancel = () => stream.destroy(new Error('Cloudflare proxy request cancelled'))
  signal.addEventListener('abort', cancel, { once: true })
  try {
    throwIfAborted(signal)
    let length = 0
    const chunks: Buffer[] = []
    for await (const chunk of stream) {
      const data = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk)
      length += data.length
      if (length > limit) throw new Error('Cloudflare proxy request exceeded maximum size')
      chunks.push(data)
    }
    return Buffer.concat(chunks, length)
  } finally {
    signal.removeEventListener('abort', cancel)
  }
}

function listen(server: net.Server): Promise<string> {
  return new Promise((resolve, reject) => {
    server.once('error', reject)
    server.listen(0, LOOPBACK_HOST, () => {
      server.off('error', reject)
      const address = server.address()
      if (!address || typeof address === 'string') reject(new Error('Cloudflare proxy listener failed'))
      else resolve(`${LOOPBACK_HOST}:${address.port}`)
    })
  })
}

function closeServer(server: net.Server): Promise<void> {
  if (!server.listening) return Promise.resolve()
  if (server instanceof http.Server) server.closeAllConnections()
  return new Promise(resolve => server.close(() => resolve()))
}

function throwIfAborted(signal?: AbortSignal): void {
  if (signal?.aborted) throw new Error('Cloudflare proxy connection cancelled')
}
