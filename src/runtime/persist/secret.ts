/**
 * 本地密钥加密 —— 用于把 API Key 等敏感字段加密后落盘
 *
 * runtime 是独立 Bun 进程，用不了 Electron safeStorage，因此：
 *   - 在 baseDir（~/.mutark）下生成一个随机 32 字节主密钥 secret.key
 *     （POSIX 设 600；Windows 用 icacls 尽力收紧到仅当前用户）
 *   - 用 AES-256-GCM 加密具体字段，密文格式 "enc:v1:<iv>:<tag>:<data>"（均 base64）
 *   - 解密失败（损坏/换机器）时抛错，绝不把密文或损坏数据当作明文密钥使用；
 *     旧明文（无前缀）仍原样返回以保持兼容。
 *
 * 注意：这是"落盘加密"，防的是数据库/备份被顺手拷走后明文泄漏；
 * 不防本机同用户进程（它能读到 secret.key）。对桌面应用已是显著改进。
 */

import { randomBytes, createCipheriv, createDecipheriv } from 'node:crypto'
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { join, resolve } from 'node:path'
import { execFileSync } from 'node:child_process'

const PREFIX = 'enc:v1:'
/** 按 baseDir 隔离内存密钥缓存，避免多目录/测试场景串用首个目录的密钥 */
const cachedKeys = new Map<string, Buffer>()

function keyPath(baseDir: string): string {
  return join(baseDir, 'secret.key')
}

function cacheKeyOf(baseDir: string): string {
  const abs = resolve(baseDir)
  return process.platform === 'win32' ? abs.toLowerCase() : abs
}

/** 测试用：清空内存主密钥缓存，验证真实重启后从磁盘重载密钥 */
export function clearSecretCacheForTests(): void {
  cachedKeys.clear()
}

function parseKeyFile(raw: string): Buffer {
  const buf = Buffer.from(raw.trim(), 'base64')
  if (buf.length !== 32) {
    throw new Error('secret.key 格式损坏（长度不是 32 字节），拒绝自动覆盖以防破坏历史密文')
  }
  return buf
}

function loadKey(baseDir: string): Buffer {
  const ck = cacheKeyOf(baseDir)
  const hit = cachedKeys.get(ck)
  if (hit) return hit

  const p = keyPath(baseDir)
  try {
    const buf = parseKeyFile(readFileSync(p, 'utf-8'))
    cachedKeys.set(ck, buf)
    return buf
  } catch (err) {
    const code = (err as NodeJS.ErrnoException | null)?.code
    // 仅在文件确实不存在（ENOENT）时新建密钥；EBUSY/EACCES/格式损坏一律抛错，绝不覆盖历史 secret.key
    if (code !== 'ENOENT') throw err
  }

  mkdirSync(baseDir, { recursive: true })
  const key = randomBytes(32)
  try {
    // mode 0o600 仅在 POSIX 生效；flag: 'wx' 防止并发竞态覆盖已有密钥
    writeFileSync(p, key.toString('base64'), { encoding: 'utf-8', mode: 0o600, flag: 'wx' })
  } catch (err) {
    if ((err as NodeJS.ErrnoException | null)?.code === 'EEXIST') {
      const existing = parseKeyFile(readFileSync(p, 'utf-8'))
      cachedKeys.set(ck, existing)
      return existing
    }
    throw err
  }

  // Windows：用 icacls 尽力收紧权限（仅当前用户可读写），USERDOMAIN 为空时直接用 USERNAME
  if (process.platform === 'win32') {
    const username = process.env.USERNAME?.trim()
    const domain = process.env.USERDOMAIN?.trim()
    const principal = domain && username ? `${domain}\\${username}` : username
    if (principal) {
      try {
        execFileSync('icacls', [p, '/inheritance:r', '/grant:r', `${principal}:F`], { stdio: 'ignore' })
      } catch {
        /* 权限收紧失败不致命（例如受限环境） */
      }
    }
  }
  cachedKeys.set(ck, key)
  return key
}

/** 加密字符串；空值原样返回 */
export function encryptSecret(plain: string, baseDir: string): string {
  if (!plain) return plain
  if (plain.startsWith(PREFIX)) return plain // 已加密
  const key = loadKey(baseDir)
  const iv = randomBytes(12)
  const cipher = createCipheriv('aes-256-gcm', key, iv)
  const enc = Buffer.concat([cipher.update(plain, 'utf-8'), cipher.final()])
  const tag = cipher.getAuthTag()
  return `${PREFIX}${iv.toString('base64')}:${tag.toString('base64')}:${enc.toString('base64')}`
}

/** 解密字符串；非密文（旧明文）原样返回。带 enc:v1: 前缀但解密失败时抛错，避免把损坏数据当密钥用 */
export function decryptSecret(value: string, baseDir: string): string {
  if (!value || !value.startsWith(PREFIX)) return value
  const key = loadKey(baseDir)
  const parts = value.slice(PREFIX.length).split(':')
  if (parts.length !== 3 || !parts[0] || !parts[1] || !parts[2]) throw new Error('密钥密文格式损坏')
  const [ivB64, tagB64, dataB64] = parts
  const iv = Buffer.from(ivB64, 'base64')
  const tag = Buffer.from(tagB64, 'base64')
  const data = Buffer.from(dataB64, 'base64')
  if (iv.length !== 12 || tag.length !== 16) {
    throw new Error('密钥密文参数长度非法（需要 12 字节 IV 与 16 字节 GCM Tag）')
  }
  try {
    const decipher = createDecipheriv('aes-256-gcm', key, iv)
    decipher.setAuthTag(tag)
    const dec = Buffer.concat([decipher.update(data), decipher.final()])
    return dec.toString('utf-8')
  } catch {
    throw new Error('密钥解密失败（secret.key 不匹配或密文已损坏）')
  }
}
