/**
 * 局域网 H5 访问配置与网卡诊断服务 —— 参考 cc-haha src/server/services/h5AccessService.ts
 *
 * 特性：
 *   - 令牌持久化于 `~/.mutark/h5-access.json`（0o600 原子写），重启桌面或开关 LAN 均保留原令牌，
 *     仅在显式调用 `regenerateToken` 时轮换并吊销旧令牌；
 *   - 物理网卡优先打分算法（Wi-Fi / Ethernet 优先，过滤 WSL / Docker / Hyper-V / VPN 虚拟网卡）；
 *   - 自动检测保存的局域网 IP 是否失效（切 Wi-Fi 漂移诊断）并提供推荐 IP。
 */

import { createHash, randomBytes, timingSafeEqual } from 'node:crypto'
import { existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs'
import os from 'node:os'
import path from 'node:path'

export interface H5AccessSettings {
  enabled: boolean
  token: string | null
  tokenPreview: string | null
  allowedOrigins: string[]
  publicBaseUrl: string | null
  fixedPort: number | null
  disconnectGraceSeconds: number | null
}

export type H5HostStaleness = 'ok' | 'unreachable' | 'proxy' | 'unset'

export interface H5AccessDiagnostics {
  storedHostStaleness: H5HostStaleness
  storedPublicBaseUrl: string | null
  effectivePublicBaseUrl: string | null
  suggestedHost: string | null
  localInterfaceHosts: string[]
  activePort: number | null
  lanListening: boolean
}

export interface LanPairedDevice {
  id: string
  name: string
  createdAt: number
  expiresAt: number
  tokenHash: string
  os?: string
  lastIp?: string
}

export interface LanPublicDevice {
  id: string
  name: string
  createdAt: number
  expiresAt: number
  os: string | null
  ip: string | null
}

export interface LanPendingPairView {
  id: string
  name: string
  createdAt: number
  os: string | null
  ip: string | null
}

interface LanPendingPair {
  id: string
  name: string
  createdAt: number
  expiresAt: number
  claimHash: string
  status: 'pending' | 'approved' | 'rejected'
  os: string | null
  ip: string | null
}

export type LanAuthResult =
  | { kind: 'device'; device: { id: string; name: string; expiresAt: number } }
  | { kind: 'master' }

export class LanPairingError extends Error {
  constructor(public readonly status: number, message: string) {
    super(message)
    this.name = 'LanPairingError'
  }
}

interface StoredH5AccessSettings extends H5AccessSettings {
  tokenHash: string | null
  devices: LanPairedDevice[]
}

export const DEFAULT_DISCONNECT_GRACE_MS = 30_000
export const LAN_PAIR_TTL_MS = 5 * 60_000
export const LAN_DEVICE_TTL_MS = 30 * 24 * 60 * 60_000
const MAX_LAN_DEVICES = 32
const MAX_LAN_PENDING = 8
const MIN_FIXED_PORT = 1024
const MAX_FIXED_PORT = 65535
const MIN_DISCONNECT_GRACE_SECONDS = 5
const MAX_DISCONNECT_GRACE_SECONDS = 86_400
const TOKEN_HASH_RE = /^[a-f0-9]{64}$/
const TOKEN_RE = /^[\x21-\x7e]{16,512}$/

/** Chromium / Firefox 禁止 Fetch/WS 访问的不安全端口子集 */
const UNSAFE_BROWSER_PORTS = new Set([
  1719, 1720, 1723, 2049, 3659, 4045, 4190, 5060, 5061, 6000, 6566, 6665, 6666, 6667, 6668, 6669, 6697, 10080,
])

export function isBrowserSafePort(port: number): boolean {
  return Number.isInteger(port) && port >= MIN_FIXED_PORT && port <= MAX_FIXED_PORT && !UNSAFE_BROWSER_PORTS.has(port)
}

const DEFAULT_STORED: StoredH5AccessSettings = {
  enabled: false,
  token: null,
  tokenHash: null,
  tokenPreview: null,
  allowedOrigins: [],
  publicBaseUrl: null,
  fixedPort: null,
  disconnectGraceSeconds: null,
  devices: [],
}

export function getH5AccessConfigPath(homeDir = os.homedir()): string {
  return path.join(homeDir, '.mutark', 'h5-access.json')
}

function hashToken(token: string): string {
  return createHash('sha256').update(token).digest('hex')
}

function safeEqualHex(a: string, b: string): boolean {
  const ab = Buffer.from(a, 'utf8')
  const bb = Buffer.from(b, 'utf8')
  if (ab.length !== bb.length) {
    timingSafeEqual(bb, bb)
    return false
  }
  return timingSafeEqual(ab, bb)
}

function createToken(): string {
  return `mh5_${randomBytes(32).toString('base64url')}`
}

function createDeviceToken(): string {
  return `mh5d_${randomBytes(32).toString('base64url')}`
}

function randomSecret(): string {
  return randomBytes(32).toString('base64url')
}

function createTokenPreview(token: string): string {
  return `${token.slice(0, 8)}...${token.slice(-4)}`
}

export function isPrivateIPv4(address: string): boolean {
  const parts = address.split('.')
  if (parts.length !== 4 || !parts.every(p => /^\d+$/.test(p))) return false
  const [a = -1, b = -1] = parts.map(Number)
  return a === 10 || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168) || (a === 169 && b === 254)
}

function is172Private(address: string): boolean {
  const parts = address.split('.')
  if (parts.length !== 4 || !parts.every(p => /^\d+$/.test(p))) return false
  const [a = -1, b = -1] = parts.map(Number)
  return a === 172 && b >= 16 && b <= 31
}

const PHYSICAL_INTERFACE_RE = /\b(wi-?fi|wlan|wireless|ethernet|lan|en\d+|eth\d+)\b/i
const VIRTUAL_INTERFACE_RE =
  /\b(wsl|docker|hyper-?v|veth|vethernet|virtual|virtualbox|vmware|podman|container|bridge|br-|tailscale|zerotier|utun|vpn)\b/i

function scoreLanCandidate(interfaceName: string, address: string): number {
  let score = 0
  if (PHYSICAL_INTERFACE_RE.test(interfaceName)) score += 100
  if (VIRTUAL_INTERFACE_RE.test(interfaceName)) score -= 200
  if (address.startsWith('192.168.')) score += 30
  else if (address.startsWith('10.')) score += 20
  else if (is172Private(address)) score += 10
  else if (address.startsWith('169.254.')) score -= 100
  return score
}

export function collectLocalIPv4Hosts(
  ifaces: NodeJS.Dict<os.NetworkInterfaceInfo[]> = os.networkInterfaces(),
): string[] {
  const hosts: string[] = []
  for (const entries of Object.values(ifaces)) {
    for (const entry of entries ?? []) {
      if (entry.family === 'IPv4' && !entry.internal && !hosts.includes(entry.address)) {
        hosts.push(entry.address)
      }
    }
  }
  return hosts
}

export function findPrivateLanAddress(
  ifaces: NodeJS.Dict<os.NetworkInterfaceInfo[]> = os.networkInterfaces(),
): string | null {
  const candidates: Array<{ address: string; score: number; index: number }> = []
  let index = 0
  for (const [name, entries] of Object.entries(ifaces)) {
    for (const entry of entries ?? []) {
      if (entry.family !== 'IPv4' || entry.internal || !isPrivateIPv4(entry.address)) continue
      candidates.push({ address: entry.address, score: scoreLanCandidate(name, entry.address), index })
      index++
    }
  }
  candidates.sort((a, b) => b.score - a.score || a.index - b.index)
  return candidates[0]?.address ?? null
}

export function classifyH5PublicBaseUrl(value: string): 'plain-lan' | 'proxy' | 'invalid' {
  let url: URL
  try {
    url = new URL(value)
  } catch {
    return 'invalid'
  }
  if (!['http:', 'https:'].includes(url.protocol)) return 'invalid'
  if (url.username || url.password) return 'invalid'
  const cleanPath = url.pathname.replace(/\/+$/, '')
  if (url.protocol === 'http:' && cleanPath === '' && isPrivateIPv4(url.hostname)) return 'plain-lan'
  return 'proxy'
}

function normalizeOriginInput(origin: string): string {
  if (origin.includes('*')) throw new Error('允许的来源不能包含通配符 *')
  let parsed: URL
  try {
    parsed = new URL(origin)
  } catch {
    throw new Error(`无效来源地址: ${origin}`)
  }
  if (!['http:', 'https:'].includes(parsed.protocol) || parsed.username || parsed.password) {
    throw new Error(`无效来源协议或包含凭据: ${origin}`)
  }
  return parsed.origin
}

function normalizePublicBaseUrl(input: unknown): string | null {
  if (input === null || input === undefined || input === '') return null
  if (typeof input !== 'string') throw new Error('publicBaseUrl 必须是字符串或 null')
  let parsed: URL
  try {
    parsed = new URL(input.trim())
  } catch {
    throw new Error(`无效的访问地址: ${input}`)
  }
  if (!['http:', 'https:'].includes(parsed.protocol) || parsed.username || parsed.password) {
    throw new Error(`无效的访问地址协议或凭据: ${input}`)
  }
  const cleanPath = parsed.pathname.replace(/\/+$/, '')
  return `${parsed.origin}${cleanPath === '/' ? '' : cleanPath}`
}

function isLocalPublicBaseUrl(value: string): boolean {
  try {
    const h = new URL(value).hostname.replace(/^\[|\]$/g, '').toLowerCase()
    return h === 'localhost' || h === '127.0.0.1' || h === '::1' || h === '0.0.0.0' || h === '::'
  } catch {
    return false
  }
}

function normalizeStored(raw: unknown): StoredH5AccessSettings {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return { ...DEFAULT_STORED }
  const v = raw as Record<string, unknown>
  const allowedOrigins = Array.isArray(v.allowedOrigins)
    ? [...new Set(v.allowedOrigins.flatMap(o => {
        if (typeof o !== 'string') return []
        try { return [normalizeOriginInput(o)] } catch { return [] }
      }))]
    : []
  let publicBaseUrl: string | null = null
  if (typeof v.publicBaseUrl === 'string') {
    try { publicBaseUrl = normalizePublicBaseUrl(v.publicBaseUrl) } catch { publicBaseUrl = null }
  }
  const token = typeof v.token === 'string' && TOKEN_RE.test(v.token) ? v.token : null
  const storedHash = typeof v.tokenHash === 'string' && TOKEN_HASH_RE.test(v.tokenHash) ? v.tokenHash : null
  const tokenHash = token ? hashToken(token) : storedHash
  const tokenPreview = token
    ? createTokenPreview(token)
    : tokenHash && typeof v.tokenPreview === 'string'
      ? v.tokenPreview
      : null
  const fixedPort = typeof v.fixedPort === 'number' && isBrowserSafePort(v.fixedPort) ? v.fixedPort : null
  const disconnectGraceSeconds =
    typeof v.disconnectGraceSeconds === 'number' &&
    Number.isInteger(v.disconnectGraceSeconds) &&
    v.disconnectGraceSeconds >= MIN_DISCONNECT_GRACE_SECONDS &&
    v.disconnectGraceSeconds <= MAX_DISCONNECT_GRACE_SECONDS
      ? v.disconnectGraceSeconds
      : null
  const devices: LanPairedDevice[] = Array.isArray(v.devices)
    ? v.devices.flatMap((item): LanPairedDevice[] => {
        if (!item || typeof item !== 'object') return []
        const d = item as LanPairedDevice
        if (
          typeof d.id !== 'string' ||
          d.id.length === 0 ||
          typeof d.name !== 'string' ||
          d.name.length === 0 ||
          !Number.isFinite(d.createdAt) ||
          !Number.isFinite(d.expiresAt) ||
          !TOKEN_HASH_RE.test(d.tokenHash)
        ) {
          return []
        }
        return [
          {
            id: d.id,
            name: d.name,
            createdAt: d.createdAt,
            expiresAt: d.expiresAt,
            tokenHash: d.tokenHash,
            ...(typeof d.os === 'string' && d.os ? { os: d.os } : {}),
            ...(typeof d.lastIp === 'string' && d.lastIp ? { lastIp: d.lastIp } : {}),
          },
        ]
      })
    : []
  return {
    enabled: v.enabled === true && tokenHash !== null,
    token,
    tokenHash,
    tokenPreview,
    allowedOrigins,
    publicBaseUrl,
    fixedPort,
    disconnectGraceSeconds,
    devices,
  }
}

export class H5AccessService {
  private readonly filePath: string
  private readonly getNetworkInterfaces: () => NodeJS.Dict<os.NetworkInterfaceInfo[]>
  private readonly now: () => number
  private pairing: { hash: string; expiresAt: number } | null = null
  private pending = new Map<string, LanPendingPair>()

  constructor(options: {
    homeDir?: string
    networkInterfaces?: () => NodeJS.Dict<os.NetworkInterfaceInfo[]>
    now?: () => number
  } = {}) {
    this.filePath = getH5AccessConfigPath(options.homeDir)
    this.getNetworkInterfaces = options.networkInterfaces ?? os.networkInterfaces
    this.now = options.now ?? Date.now
  }

  private readStored(): StoredH5AccessSettings {
    if (!existsSync(this.filePath)) return { ...DEFAULT_STORED }
    try {
      return normalizeStored(JSON.parse(readFileSync(this.filePath, 'utf-8')))
    } catch {
      return { ...DEFAULT_STORED }
    }
  }

  private writeStored(next: StoredH5AccessSettings): void {
    mkdirSync(path.dirname(this.filePath), { recursive: true })
    const tmp = `${this.filePath}.${randomBytes(8).toString('hex')}.tmp`
    try {
      writeFileSync(tmp, JSON.stringify(next, null, 2) + '\n', { encoding: 'utf-8', mode: 0o600 })
      renameSync(tmp, this.filePath)
    } finally {
      try { rmSync(tmp, { force: true }) } catch { /* ignore */ }
    }
  }

  private resolveEffectiveUrl(stored: StoredH5AccessSettings, activePort: number | null): string | null {
    const ifaces = this.getNetworkInterfaces()
    const localHosts = collectLocalIPv4Hosts(ifaces)
    const bestLan = findPrivateLanAddress(ifaces)
    const autoUrl = bestLan && activePort ? `http://${bestLan}:${activePort}` : null
    if (!stored.enabled) return stored.publicBaseUrl ?? autoUrl
    if (!stored.publicBaseUrl || isLocalPublicBaseUrl(stored.publicBaseUrl)) return autoUrl
    const kind = classifyH5PublicBaseUrl(stored.publicBaseUrl)
    if (kind === 'plain-lan') {
      try {
        const u = new URL(stored.publicBaseUrl)
        if (!localHosts.includes(u.hostname)) return autoUrl ?? stored.publicBaseUrl
        if (activePort) return `http://${u.hostname}:${activePort}`
      } catch {
        return autoUrl
      }
    }
    return stored.publicBaseUrl
  }

  getSettings(activePort: number | null = null): H5AccessSettings {
    const stored = this.readStored()
    return {
      enabled: stored.enabled,
      token: stored.token,
      tokenPreview: stored.tokenPreview,
      allowedOrigins: stored.allowedOrigins,
      fixedPort: stored.fixedPort,
      disconnectGraceSeconds: stored.disconnectGraceSeconds,
      publicBaseUrl: this.resolveEffectiveUrl(stored, activePort),
    }
  }

  getDiagnostics(activePort: number | null, lanListening: boolean): H5AccessDiagnostics {
    const stored = this.readStored()
    const ifaces = this.getNetworkInterfaces()
    const localInterfaceHosts = collectLocalIPv4Hosts(ifaces)
    const suggestedHost = findPrivateLanAddress(ifaces)
    let storedHostStaleness: H5HostStaleness = 'unset'
    if (stored.publicBaseUrl) {
      const kind = classifyH5PublicBaseUrl(stored.publicBaseUrl)
      if (kind === 'plain-lan') {
        try {
          const u = new URL(stored.publicBaseUrl)
          storedHostStaleness = localInterfaceHosts.includes(u.hostname) ? 'ok' : 'unreachable'
        } catch {
          storedHostStaleness = 'unreachable'
        }
      } else if (kind === 'proxy') {
        storedHostStaleness = 'proxy'
      } else {
        storedHostStaleness = 'unreachable'
      }
    }
    return {
      storedHostStaleness,
      storedPublicBaseUrl: stored.publicBaseUrl,
      effectivePublicBaseUrl: this.resolveEffectiveUrl(stored, activePort),
      suggestedHost,
      localInterfaceHosts,
      activePort,
      lanListening,
    }
  }

  enable(activePort: number | null = null): { settings: H5AccessSettings; token: string } {
    const cur = this.readStored()
    const token = cur.token || createToken()
    const next: StoredH5AccessSettings = {
      ...cur,
      enabled: true,
      token,
      tokenHash: hashToken(token),
      tokenPreview: createTokenPreview(token),
    }
    this.writeStored(next)
    return { settings: this.getSettings(activePort), token }
  }

  disable(activePort: number | null = null): H5AccessSettings {
    const cur = this.readStored()
    this.pairing = null
    this.pending.clear()
    const next: StoredH5AccessSettings = { ...cur, enabled: false }
    this.writeStored(next)
    return this.getSettings(activePort)
  }

  regenerateToken(activePort: number | null = null): { settings: H5AccessSettings; token: string } {
    const cur = this.readStored()
    const token = createToken()
    const next: StoredH5AccessSettings = {
      ...cur,
      enabled: true,
      token,
      tokenHash: hashToken(token),
      tokenPreview: createTokenPreview(token),
    }
    this.writeStored(next)
    return { settings: this.getSettings(activePort), token }
  }

  updateSettings(
    input: {
      allowedOrigins?: string[]
      publicBaseUrl?: string | null
      fixedPort?: number | null
      disconnectGraceSeconds?: number | null
    },
    activePort: number | null = null,
  ): H5AccessSettings {
    const cur = this.readStored()
    let nextPublicBaseUrl = cur.publicBaseUrl
    if (input.publicBaseUrl !== undefined) {
      nextPublicBaseUrl = normalizePublicBaseUrl(input.publicBaseUrl)
      if (nextPublicBaseUrl !== null) {
        const kind = classifyH5PublicBaseUrl(nextPublicBaseUrl)
        if (kind === 'invalid') throw new Error(`无效的访问地址: ${nextPublicBaseUrl}`)
        if (kind === 'plain-lan') {
          const host = new URL(nextPublicBaseUrl).hostname
          const localHosts = collectLocalIPv4Hosts(this.getNetworkInterfaces())
          if (localHosts.length > 0 && !localHosts.includes(host)) {
            throw new Error(`局域网 IP ${host} 不属于本机当前网卡（可用：${localHosts.join(', ')}）`)
          }
        }
      }
    }

    let nextFixedPort = cur.fixedPort
    if (input.fixedPort !== undefined) {
      if (input.fixedPort === null) {
        nextFixedPort = null
      } else if (typeof input.fixedPort === 'number' && isBrowserSafePort(input.fixedPort)) {
        nextFixedPort = input.fixedPort
      } else {
        throw new Error(`固定端口必须是 ${MIN_FIXED_PORT}–${MAX_FIXED_PORT} 之间的浏览器安全端口`)
      }
    }

    let nextGrace = cur.disconnectGraceSeconds
    if (input.disconnectGraceSeconds !== undefined) {
      if (input.disconnectGraceSeconds === null) {
        nextGrace = null
      } else if (
        typeof input.disconnectGraceSeconds === 'number' &&
        Number.isInteger(input.disconnectGraceSeconds) &&
        input.disconnectGraceSeconds >= MIN_DISCONNECT_GRACE_SECONDS &&
        input.disconnectGraceSeconds <= MAX_DISCONNECT_GRACE_SECONDS
      ) {
        nextGrace = input.disconnectGraceSeconds
      } else {
        throw new Error(`断连保活时间必须在 ${MIN_DISCONNECT_GRACE_SECONDS}–${MAX_DISCONNECT_GRACE_SECONDS} 秒之间`)
      }
    }

    let nextAllowedOrigins = cur.allowedOrigins
    if (input.allowedOrigins !== undefined) {
      if (!Array.isArray(input.allowedOrigins)) throw new Error('allowedOrigins 必须是字符串数组')
      nextAllowedOrigins = [...new Set(input.allowedOrigins.map(o => normalizeOriginInput(String(o))))]
    }

    const next: StoredH5AccessSettings = {
      ...cur,
      publicBaseUrl: nextPublicBaseUrl,
      fixedPort: nextFixedPort,
      disconnectGraceSeconds: nextGrace,
      allowedOrigins: nextAllowedOrigins,
    }
    this.writeStored(next)
    return this.getSettings(activePort)
  }

  getDisconnectGraceMs(): number {
    const cur = this.readStored()
    return cur.disconnectGraceSeconds !== null ? cur.disconnectGraceSeconds * 1000 : DEFAULT_DISCONNECT_GRACE_MS
  }

  private prunePendingAndDevices(): StoredH5AccessSettings {
    const now = this.now()
    if (this.pairing && this.pairing.expiresAt <= now) this.pairing = null
    for (const [id, p] of this.pending) {
      if (p.expiresAt <= now) this.pending.delete(id)
    }
    const cur = this.readStored()
    const alive = cur.devices.filter(d => d.expiresAt > now)
    if (alive.length !== cur.devices.length) {
      const updated = { ...cur, devices: alive }
      this.writeStored(updated)
      return updated
    }
    return cur
  }

  /** 签发 5 分钟一次性局域网配对码（用于二维码，防止扫码无约束直连） */
  issuePairingCode(): { secret: string; expiresAt: number } {
    const cur = this.prunePendingAndDevices()
    if (!cur.enabled) throw new LanPairingError(409, '请先开启局域网手机连接')
    const secret = randomSecret()
    const expiresAt = this.now() + LAN_PAIR_TTL_MS
    this.pairing = { hash: hashToken(secret), expiresAt }
    return { secret, expiresAt }
  }

  /** 手机扫码后提交设备名申请配对（消费一次性配对码，等待电脑人工批准） */
  requestPair(
    secret: string,
    rawName: string,
    meta: { ip?: string | null; os?: string | null } = {},
  ): { id: string; claimSecret: string } {
    const cur = this.prunePendingAndDevices()
    if (!cur.enabled) throw new LanPairingError(503, '电脑端已关闭局域网连接')
    if (
      !this.pairing ||
      this.pairing.expiresAt <= this.now() ||
      typeof secret !== 'string' ||
      !secret ||
      !safeEqualHex(hashToken(secret), this.pairing.hash)
    ) {
      throw new LanPairingError(401, '配对二维码已过期或已被使用，请在电脑端重新生成')
    }
    if (cur.devices.length >= MAX_LAN_DEVICES || this.pending.size >= MAX_LAN_PENDING) {
      throw new LanPairingError(429, '已配对设备或待审批请求数量已达上限')
    }
    const expiresAt = this.pairing.expiresAt
    this.pairing = null // 一次性消费
    const id = randomSecret()
    const claimSecret = randomSecret()
    const cleanName =
      (typeof rawName === 'string' ? rawName.replace(/[\u0000-\u001f\u007f]/g, '').trim().slice(0, 80) : '') ||
      '局域网手机浏览器'
    this.pending.set(id, {
      id,
      name: cleanName,
      createdAt: this.now(),
      expiresAt,
      claimHash: hashToken(claimSecret),
      status: 'pending',
      os: meta.os ?? null,
      ip: meta.ip ?? null,
    })
    return { id, claimSecret }
  }

  /** 电脑端批准或拒绝待配对请求 */
  decidePair(id: string, decision: 'approved' | 'rejected'): boolean {
    this.prunePendingAndDevices()
    const p = this.pending.get(id)
    if (!p || p.status !== 'pending') return false
    p.status = decision
    return true
  }

  /** 手机轮询审批结果；获批后签发设备专属 mh5d_ 令牌并落盘 */
  claimPair(
    id: string,
    claimSecret: string,
    meta: { ip?: string | null; os?: string | null } = {},
  ):
    | { status: 'pending' | 'rejected' }
    | { status: 'approved'; token: string; deviceId: string; deviceName: string; expiresAt: number } {
    const cur = this.prunePendingAndDevices()
    const p = typeof id === 'string' ? this.pending.get(id) : undefined
    if (!p || typeof claimSecret !== 'string' || !safeEqualHex(hashToken(claimSecret), p.claimHash)) {
      throw new LanPairingError(401, '配对请求已过期或无效')
    }
    if (p.status !== 'approved') return { status: p.status }

    const token = createDeviceToken()
    const now = this.now()
    const resolvedOs = p.os ?? meta.os ?? null
    const resolvedIp = meta.ip ?? p.ip ?? null
    const device: LanPairedDevice = {
      id: p.id,
      name: p.name,
      createdAt: now,
      expiresAt: now + LAN_DEVICE_TTL_MS,
      tokenHash: hashToken(token),
      ...(resolvedOs ? { os: resolvedOs } : {}),
      ...(resolvedIp ? { lastIp: resolvedIp } : {}),
    }
    this.writeStored({ ...cur, devices: [...cur.devices, device] })
    this.pending.delete(p.id)
    return {
      status: 'approved',
      token,
      deviceId: device.id,
      deviceName: device.name,
      expiresAt: device.expiresAt,
    }
  }

  listPending(): LanPendingPairView[] {
    this.prunePendingAndDevices()
    return [...this.pending.values()]
      .filter(p => p.status === 'pending')
      .map(({ id, name, createdAt, os, ip }) => ({ id, name, createdAt, os, ip }))
  }

  listDevices(): LanPublicDevice[] {
    const cur = this.prunePendingAndDevices()
    return cur.devices.map(({ id, name, createdAt, expiresAt, os, lastIp }) => ({
      id,
      name,
      createdAt,
      expiresAt,
      os: os ?? null,
      ip: lastIp ?? null,
    }))
  }

  revokeDevice(id: string): boolean {
    const cur = this.prunePendingAndDevices()
    const next = cur.devices.filter(d => d.id !== id)
    if (next.length === cur.devices.length) return false
    this.writeStored({ ...cur, devices: next })
    return true
  }

  authenticateToken(token: string | null | undefined): LanAuthResult | null {
    if (!token) return null
    const cur = this.readStored()
    if (!cur.enabled) return null
    const hashed = hashToken(token)
    const now = this.now()
    for (const dev of cur.devices) {
      if (dev.expiresAt > now && safeEqualHex(hashed, dev.tokenHash)) {
        return { kind: 'device', device: { id: dev.id, name: dev.name, expiresAt: dev.expiresAt } }
      }
    }
    if (cur.tokenHash && safeEqualHex(hashed, cur.tokenHash)) {
      return { kind: 'master' }
    }
    return null
  }

  validateToken(token: string | null | undefined): boolean {
    return this.authenticateToken(token) !== null
  }

  getAllowedOrigins(): string[] {
    return this.readStored().allowedOrigins
  }
}
