/**
 * IM 配对与访问门禁（Default-Closed）
 *
 * - 未授权用户绝不创建会话、绝不下载附件；
 * - 支持 `/pair ABCDEF` 一次性配对码校验，通过主 Runtime 串行消费防双花；
 * - 每发送者 5 分钟内最多 5 次失败尝试防爆破；
 * - 实时从主 Runtime 拉取最新白名单与已配对列表（短缓存 3s），桌面端解绑立即生效！
 */

import type { ImPlatform, PairedUser } from '../types.js'

const RATE_WINDOW_MS = 5 * 60_000
const MAX_FAILS_PER_WINDOW = 5
const AUTH_CACHE_TTL_MS = 3_000

type AuthPolicySnapshot = {
  allowedUsers: Array<string | number>
  pairedUsers: PairedUser[]
  defaultProjectDir: string
  allowedProjectRoots: string[]
  platformDefaultWorkDir: string
  platformAllowedProjectRoots: string[]
}

export class PairingGate {
  private readonly failedAttempts = new Map<string, number[]>()
  private cachedPolicy: { data: AuthPolicySnapshot; fetchedAt: number } | null = null

  constructor(
    private readonly platform: ImPlatform,
    private readonly serverBaseUrl: string,
    private readonly authToken?: string,
  ) {}

  private headers(json = false): Record<string, string> {
    const h: Record<string, string> = {}
    if (json) h['content-type'] = 'application/json'
    if (this.authToken) h.authorization = `Bearer ${this.authToken}`
    return h
  }

  async getPolicy(force = false): Promise<AuthPolicySnapshot> {
    const now = Date.now()
    if (!force && this.cachedPolicy && now - this.cachedPolicy.fetchedAt < AUTH_CACHE_TTL_MS) {
      return this.cachedPolicy.data
    }
    const res = await fetch(
      `${this.serverBaseUrl.replace(/\/$/, '')}/api/adapters/pairing/allowed?platform=${encodeURIComponent(this.platform)}`,
      { headers: this.headers(), signal: AbortSignal.timeout(8_000) },
    )
    if (!res.ok) {
      if (this.cachedPolicy) return this.cachedPolicy.data
      return {
        allowedUsers: [],
        pairedUsers: [],
        defaultProjectDir: '',
        allowedProjectRoots: [],
        platformDefaultWorkDir: '',
        platformAllowedProjectRoots: [],
      }
    }
    const data = (await res.json()) as AuthPolicySnapshot
    this.cachedPolicy = { data, fetchedAt: now }
    return data
  }

  /** 判断发送者是否已授权（pairedUsers ∪ allowedUsers） */
  async isAllowed(senderId: string | number): Promise<boolean> {
    const policy = await this.getPolicy()
    const target = String(senderId)
    if (policy.allowedUsers.some(u => String(u) === target)) return true
    if (policy.pairedUsers.some(u => String(u.userId) === target)) return true
    return false
  }

  /** 解析 `/pair <code>` 命令（支持中英文） */
  parsePairCommand(text: string): string | null {
    const m = text.trim().match(/^(?:\/pair|配对)\s+([A-Za-z0-9]{4,16})$/i)
    return m ? m[1]!.toUpperCase() : null
  }

  /** 解析未配对用户直接发送的 6 位裸配对码（与 cc-haha 一致） */
  parseBarePairingCode(text: string): string | null {
    const t = text.trim()
    return /^[A-Za-z0-9]{6}$/.test(t) ? t.toUpperCase() : null
  }

  /** 执行配对尝试（含 5 次/5 分钟限流保护） */
  async tryPair(
    senderId: string | number,
    displayName: string,
    code: string,
  ): Promise<{ ok: boolean; message: string }> {
    const key = `${this.platform}:${senderId}`
    const now = Date.now()
    const recent = (this.failedAttempts.get(key) ?? []).filter(ts => now - ts < RATE_WINDOW_MS)
    if (recent.length >= MAX_FAILS_PER_WINDOW) {
      return {
        ok: false,
        message: '配对尝试过于频繁，请 5 分钟后再试。',
      }
    }

    const res = await fetch(`${this.serverBaseUrl.replace(/\/$/, '')}/api/adapters/pairing/consume`, {
      method: 'POST',
      headers: this.headers(true),
      body: JSON.stringify({
        platform: this.platform,
        code: code.trim().toUpperCase(),
        userId: senderId,
        displayName: displayName || String(senderId),
      }),
      signal: AbortSignal.timeout(10_000),
    })
    const body = (await res.json().catch(() => null)) as
      | { ok: true }
      | { ok: false; reason?: 'none' | 'expired' | 'mismatch'; error?: string }
      | null

    if (res.ok && body?.ok) {
      this.failedAttempts.delete(key)
      this.cachedPolicy = null
      return {
        ok: true,
        message: '✅ 配对成功！你现在可以直接发送消息与 Mutark 对话，或输入 /help 查看所有指令。',
      }
    }

    recent.push(now)
    this.failedAttempts.set(key, recent)

    if (body && !body.ok && body.reason === 'expired') {
      return { ok: false, message: '配对码已过期，请在 Mutark 桌面端「设置 → IM 接入」重新生成。' }
    }
    if (body && !body.ok && body.reason === 'none') {
      return { ok: false, message: '桌面端尚未生成有效配对码，请在「设置 → IM 接入」点击生成配对码。' }
    }
    return { ok: false, message: '配对码不正确，请核对后重试。' }
  }
}
