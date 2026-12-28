/**
 * IM Adapter 加密配置存储（~/.mutark/im-adapters.json）
 *
 * 相比 cc-haha 的明文 adapters.json，Mutark 复用 ~/.mutark/secret.key
 * 对所有敏感凭据（appSecret / botToken / clientSecret / secret / appToken / encryptKey）
 * 做加密落盘；前端读取一律脱敏（**** + 末 4 位），回传掩码自动保留原密钥。
 */

import { existsSync, mkdirSync, readFileSync, chmodSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { randomInt } from 'node:crypto'
import { writeJsonAtomicSync } from '../persist/atomic.js'
import { decryptSecret, encryptSecret } from '../persist/secret.js'
import type {
  ImAdapterFileConfig,
  ImPlatform,
  MaskedImAdapterConfig,
  PairedUser,
  PairingState,
} from './types.js'

const MASK_PREFIX = '****'
const PAIRING_ALPHABET = 'ABCDEFGHJKMNPQRSTUVWXYZ23456789'
const PAIRING_CODE_LENGTH = 6
export const PAIRING_TTL_MS = 60 * 60 * 1000

const SECRET_FIELDS: Record<ImPlatform, readonly string[]> = {
  feishu: ['appSecret', 'encryptKey', 'verificationToken'],
  dingtalk: ['clientSecret'],
  wecom: ['secret'],
  wechat: ['botToken'],
  telegram: ['botToken'],
  slack: ['botToken', 'appToken'],
  qq: ['appSecret'],
}

export function getImConfigPath(baseDir = join(homedir(), '.mutark')): string {
  return join(baseDir, 'im-adapters.json')
}

export function maskSecret(value: string | undefined): string | undefined {
  if (!value) return value
  if (value.startsWith(MASK_PREFIX)) return value
  if (value.length <= 4) return MASK_PREFIX
  return `${MASK_PREFIX}${value.slice(-4)}`
}

export function isMaskedSecret(value: unknown): value is string {
  return typeof value === 'string' && value.startsWith(MASK_PREFIX)
}

export function generatePairingCode(): PairingState {
  let code = ''
  for (let i = 0; i < PAIRING_CODE_LENGTH; i++) {
    code += PAIRING_ALPHABET[randomInt(0, PAIRING_ALPHABET.length)]!
  }
  const now = Date.now()
  return {
    code,
    createdAt: now,
    expiresAt: now + PAIRING_TTL_MS,
  }
}

function decryptStoredSecrets(raw: ImAdapterFileConfig, baseDir: string): ImAdapterFileConfig {
  const out: ImAdapterFileConfig = structuredClone(raw)
  for (const [platform, fields] of Object.entries(SECRET_FIELDS) as Array<[ImPlatform, readonly string[]]>) {
    const section = out[platform] as Record<string, unknown> | undefined
    if (!section) continue
    for (const field of fields) {
      const val = section[field]
      if (typeof val === 'string' && val) {
        section[field] = decryptSecret(val, baseDir)
      }
    }
  }
  return out
}

function encryptSecretsForDisk(plain: ImAdapterFileConfig, baseDir: string): ImAdapterFileConfig {
  const out: ImAdapterFileConfig = structuredClone(plain)
  for (const [platform, fields] of Object.entries(SECRET_FIELDS) as Array<[ImPlatform, readonly string[]]>) {
    const section = out[platform] as Record<string, unknown> | undefined
    if (!section) continue
    for (const field of fields) {
      const val = section[field]
      if (typeof val === 'string' && val) {
        section[field] = encryptSecret(val, baseDir)
      }
    }
  }
  return out
}

export function maskConfigForClient(plain: ImAdapterFileConfig): MaskedImAdapterConfig {
  const out: ImAdapterFileConfig = structuredClone(plain)
  for (const [platform, fields] of Object.entries(SECRET_FIELDS) as Array<[ImPlatform, readonly string[]]>) {
    const section = out[platform] as Record<string, unknown> | undefined
    if (!section) continue
    for (const field of fields) {
      const val = section[field]
      if (typeof val === 'string' && val) {
        section[field] = maskSecret(val)
      }
    }
  }
  return out
}

function readRawFromDisk(filePath: string): ImAdapterFileConfig {
  if (!existsSync(filePath)) return {}
  try {
    const text = readFileSync(filePath, 'utf8')
    const parsed = JSON.parse(text)
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
      return parsed as ImAdapterFileConfig
    }
  } catch {
    /* corrupted or empty -> fall back to empty config */
  }
  return {}
}

function writeEncryptedToDisk(filePath: string, plain: ImAdapterFileConfig, baseDir: string): void {
  mkdirSync(dirname(filePath), { recursive: true })
  const encrypted = encryptSecretsForDisk(plain, baseDir)
  writeJsonAtomicSync(filePath, encrypted)
  try {
    chmodSync(filePath, 0o600)
  } catch {
    /* ignore on Windows */
  }
}

export class ImConfigStore {
  private readonly baseDir: string
  private readonly filePath: string
  private updateQueue: Promise<unknown> = Promise.resolve()

  constructor(baseDir = join(homedir(), '.mutark')) {
    this.baseDir = resolve(baseDir)
    this.filePath = getImConfigPath(this.baseDir)
  }

  getBaseDir(): string {
    return this.baseDir
  }

  /** 同步读取解密后的完整配置（供内部 Worker 与控制面使用） */
  readDecryptedSync(): ImAdapterFileConfig {
    const raw = readRawFromDisk(this.filePath)
    return decryptStoredSecrets(raw, this.baseDir)
  }

  /** 返回前端安全的脱敏配置 */
  async getMaskedConfig(): Promise<MaskedImAdapterConfig> {
    await this.updateQueue
    return maskConfigForClient(this.readDecryptedSync())
  }

  /** 串行队列合并更新配置，自动保留前端回传的脱敏掩码原值 */
  updateConfig(patch: Partial<ImAdapterFileConfig>): Promise<ImAdapterFileConfig> {
    const next = this.updateQueue.then(() => {
      const current = this.readDecryptedSync()
      const merged: ImAdapterFileConfig = { ...current }

      if ('serverUrl' in patch) merged.serverUrl = patch.serverUrl
      if ('defaultProjectDir' in patch) merged.defaultProjectDir = patch.defaultProjectDir
      if ('allowedProjectRoots' in patch) merged.allowedProjectRoots = patch.allowedProjectRoots
      if ('pairing' in patch) {
        merged.pairing = {
          code: patch.pairing?.code ?? null,
          createdAt: patch.pairing?.createdAt ?? null,
          expiresAt: patch.pairing?.expiresAt ?? null,
        }
      }

      for (const platform of Object.keys(SECRET_FIELDS) as ImPlatform[]) {
        if (!(platform in patch)) continue
        const patchSection = patch[platform] as Record<string, unknown> | undefined
        if (!patchSection) continue
        const prevSection = (current[platform] ?? {}) as Record<string, unknown>
        const nextSection: Record<string, unknown> = { ...prevSection }
        const secrets = new Set(SECRET_FIELDS[platform])

        for (const [k, v] of Object.entries(patchSection)) {
          if (v === undefined) {
            delete nextSection[k]
          } else if (secrets.has(k) && isMaskedSecret(v)) {
            // 前端原样传回掩码，保留已有真实密钥
          } else {
            nextSection[k] = v
          }
        }
        ;(merged as Record<string, unknown>)[platform] = nextSection
      }

      writeEncryptedToDisk(this.filePath, merged, this.baseDir)
      return merged
    })
    this.updateQueue = next.catch(() => {})
    return next
  }

  /** 生成新的 6 位 60 分钟一次性配对码 */
  async rotatePairingCode(): Promise<{ pairing: PairingState; config: MaskedImAdapterConfig }> {
    const pairing = generatePairingCode()
    const updated = await this.updateConfig({ pairing })
    return { pairing, config: maskConfigForClient(updated) }
  }

  /** 移除指定平台的某个已配对用户 */
  async removePairedUser(platform: ImPlatform, userId: string | number): Promise<MaskedImAdapterConfig> {
    const current = this.readDecryptedSync()
    const section = current[platform]
    const prev = section?.pairedUsers ?? []
    const next = prev.filter(u => String(u.userId) !== String(userId))
    const updated = await this.updateConfig({
      [platform]: { pairedUsers: next },
    } as Partial<ImAdapterFileConfig>)
    return maskConfigForClient(updated)
  }

  /**
   * 校验并消费一次性配对码（供各平台 Worker 直接调用，串行防并发双花）
   */
  async consumePairingCode(
    platform: ImPlatform,
    code: string,
    user: PairedUser,
  ): Promise<{ ok: true } | { ok: false; reason: 'none' | 'expired' | 'mismatch' }> {
    let outcome: { ok: true } | { ok: false; reason: 'none' | 'expired' | 'mismatch' } = { ok: false, reason: 'none' }
    const run = this.updateQueue.then(() => {
      const current = this.readDecryptedSync()
      const pairing = current.pairing
      if (!pairing?.code) {
        outcome = { ok: false, reason: 'none' }
        return
      }
      if (!pairing.expiresAt || Date.now() > pairing.expiresAt) {
        current.pairing = { code: null, createdAt: null, expiresAt: null }
        writeEncryptedToDisk(this.filePath, current, this.baseDir)
        outcome = { ok: false, reason: 'expired' }
        return
      }
      if (pairing.code.toUpperCase() !== code.trim().toUpperCase()) {
        outcome = { ok: false, reason: 'mismatch' }
        return
      }
      const section = (current[platform] ?? {}) as { pairedUsers?: PairedUser[] }
      const existing = section.pairedUsers ?? []
      const filtered = existing.filter(u => String(u.userId) !== String(user.userId))
      filtered.push({
        userId: user.userId,
        displayName: user.displayName || String(user.userId),
        pairedAt: user.pairedAt || Date.now(),
      })
      ;(current[platform] as Record<string, unknown>) = {
        ...(current[platform] ?? {}),
        pairedUsers: filtered,
      }
      // 单次消费后立即清空配对码
      current.pairing = { code: null, createdAt: null, expiresAt: null }
      writeEncryptedToDisk(this.filePath, current, this.baseDir)
      outcome = { ok: true }
    })
    this.updateQueue = run.catch(() => {})
    await run
    return outcome
  }
}

/** 计算平台实际生效的默认工作目录与允许项目根目录白名单 */
export function resolvePlatformWorkspacePolicy(
  config: ImAdapterFileConfig,
  platform: ImPlatform,
): { defaultWorkDir: string; allowedProjectRoots: string[] } {
  const section = config[platform]
  const defaultWorkDir = (section?.defaultWorkDir || config.defaultProjectDir || '').trim()
  const roots = new Set<string>()
  for (const r of config.allowedProjectRoots ?? []) {
    const t = r.trim()
    if (t) roots.add(resolve(t))
  }
  for (const r of section?.allowedProjectRoots ?? []) {
    const t = r.trim()
    if (t) roots.add(resolve(t))
  }
  // 默认目录本身始终放行，避免用户只配了默认目录却连新建会话都被拦
  if (defaultWorkDir) {
    roots.add(resolve(defaultWorkDir))
  }
  return {
    defaultWorkDir: defaultWorkDir ? resolve(defaultWorkDir) : homedir(),
    allowedProjectRoots: [...roots],
  }
}
