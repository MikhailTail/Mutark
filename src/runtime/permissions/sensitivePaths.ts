/**
 * 敏感路径硬保护模块 —— 对标 cc-haha 的受保护路径与凭据防线
 *
 * 两级防护：
 *   1. hard_deny（绝对硬禁）：Mutark 自身主密钥、加密凭据库、权限规则文件——
 *      任何权限模式（含 bypassPermissions）和任何 allow 规则都绝不放行，防止提示词注入自提权或窃密；
 *   2. protected（高敏凭据默认拦截）：~/.ssh、~/.aws、~/.gnupg、~/.kube、~/.npmrc、浏览器 User Data、
 *      以及工作区内 .git/hooks 与 .git/config 写入——默认在含 bypassPermissions 在内的所有模式下拦截，
 *      仅当用户在桌面端「安全与权限」中显式配置 sensitivePathAllowlist 例外时放行。
 */

import { realpath } from 'node:fs/promises'
import { homedir } from 'node:os'
import { dirname, isAbsolute, resolve } from 'node:path'

export type SensitivePathVerdict =
  | { kind: 'ok' }
  | { kind: 'hard_deny'; category: string; reason: string }
  | { kind: 'protected'; category: string; reason: string }

const IS_WIN = process.platform === 'win32'

export function normalizeComparePath(raw: string): string {
  const expanded = raw.trim().replace(/\\/g, '/').replace(/\/+$/, '')
  return IS_WIN ? expanded.toLowerCase() : expanded
}

function isSameOrInside(targetNorm: string, prefixNorm: string): boolean {
  if (!prefixNorm) return false
  return targetNorm === prefixNorm || targetNorm.startsWith(`${prefixNorm}/`)
}

function expandHomePath(raw: string, homeDir: string): string {
  const trimmed = raw.trim()
  if (trimmed === '~') return homeDir
  if (trimmed.startsWith('~/') || trimmed.startsWith('~\\')) {
    return resolve(homeDir, trimmed.slice(2))
  }
  return resolve(trimmed)
}

interface PathRule {
  path: string
  category: string
  label: string
}

function buildHardDenyRules(homeDir: string, appDataDir?: string): PathRule[] {
  const mutarkDir = resolve(homeDir, '.mutark')
  const rules: PathRule[] = [
    { path: resolve(mutarkDir, 'secret.key'), category: 'mutark-secret', label: 'Mutark 主加密密钥 (~/.mutark/secret.key)' },
    { path: resolve(mutarkDir, 'provider-catalog.json'), category: 'mutark-secret', label: 'Mutark 加密供应商凭据库' },
    { path: resolve(mutarkDir, 'im-config.json'), category: 'mutark-secret', label: 'Mutark 加密 IM 机器人凭据库' },
    { path: resolve(mutarkDir, 'public-access-devices.json'), category: 'mutark-secret', label: 'Mutark 远程设备令牌库' },
    { path: resolve(mutarkDir, 'h5-access.json'), category: 'mutark-secret', label: 'Mutark 局域网访问令牌库' },
    { path: resolve(mutarkDir, 'runtime-settings.json'), category: 'mutark-secret', label: 'Mutark 运行时加密配置' },
    { path: resolve(mutarkDir, 'permission-rules.json'), category: 'mutark-policy', label: 'Mutark 权限规则文件（防自提权篡改）' },
  ]
  const roaming = appDataDir ?? process.env.APPDATA ?? resolve(homeDir, 'AppData', 'Roaming')
  if (roaming) {
    rules.push(
      { path: resolve(roaming, 'mutark', 'public-access-private.json'), category: 'mutark-secret', label: 'Mutark 外出连接隧道私密配置' },
      { path: resolve(roaming, 'mutark', 'provider-secrets.json'), category: 'mutark-secret', label: 'Mutark 桌面加密密钥文件' },
    )
  }
  return rules
}

function buildProtectedRules(homeDir: string, localAppDataDir?: string): PathRule[] {
  const rules: PathRule[] = [
    { path: resolve(homeDir, '.ssh'), category: 'ssh', label: 'SSH 私钥与配置目录 (~/.ssh)' },
    { path: resolve(homeDir, '.aws'), category: 'cloud-cred', label: 'AWS 凭据目录 (~/.aws)' },
    { path: resolve(homeDir, '.gnupg'), category: 'gpg', label: 'GPG 密钥环目录 (~/.gnupg)' },
    { path: resolve(homeDir, '.kube'), category: 'cloud-cred', label: 'Kubernetes 凭据目录 (~/.kube)' },
    { path: resolve(homeDir, '.azure'), category: 'cloud-cred', label: 'Azure CLI 凭据目录 (~/.azure)' },
    { path: resolve(homeDir, '.config', 'gcloud'), category: 'cloud-cred', label: 'Google Cloud 凭据目录' },
    { path: resolve(homeDir, '.docker', 'config.json'), category: 'docker-cred', label: 'Docker 登录凭据 (~/.docker/config.json)' },
    { path: resolve(homeDir, '.npmrc'), category: 'pkg-cred', label: 'npm 凭据文件 (~/.npmrc)' },
    { path: resolve(homeDir, '.pypirc'), category: 'pkg-cred', label: 'PyPI 凭据文件 (~/.pypirc)' },
    { path: resolve(homeDir, '.netrc'), category: 'net-cred', label: 'netrc 凭据文件 (~/.netrc)' },
    { path: resolve(homeDir, '.git-credentials'), category: 'git-cred', label: 'Git 明文凭据文件 (~/.git-credentials)' },
  ]
  const localAppData = localAppDataDir ?? process.env.LOCALAPPDATA ?? resolve(homeDir, 'AppData', 'Local')
  if (localAppData) {
    rules.push(
      { path: resolve(localAppData, 'Google', 'Chrome', 'User Data'), category: 'browser-profile', label: 'Chrome 浏览器用户数据与 Cookie 目录' },
      { path: resolve(localAppData, 'Microsoft', 'Edge', 'User Data'), category: 'browser-profile', label: 'Edge 浏览器用户数据与 Cookie 目录' },
      { path: resolve(localAppData, 'BraveSoftware', 'Brave-Browser', 'User Data'), category: 'browser-profile', label: 'Brave 浏览器用户数据目录' },
    )
  }
  return rules
}

function isProtectedGitInternalPath(targetNorm: string, access: 'read' | 'write'): SensitivePathVerdict | null {
  if (access !== 'write') return null
  if (/(?:^|\/)\.git\/hooks(?:\/|$)/.test(targetNorm)) {
    return {
      kind: 'protected',
      category: 'git-hooks',
      reason: '禁止写入 .git/hooks 目录（防止植入恶意 Git 钩子执行任意代码）',
    }
  }
  if (/(?:^|\/)\.git\/config$/.test(targetNorm)) {
    return {
      kind: 'protected',
      category: 'git-config',
      reason: '禁止写入 .git/config（防止篡改 core.fsmonitor / core.sshCommand 执行任意代码）',
    }
  }
  return null
}

function matchesAllowlist(targetNorm: string, allowlist: string[] | undefined, homeDir: string): boolean {
  if (!allowlist || allowlist.length === 0) return false
  for (const raw of allowlist) {
    const trimmed = raw.trim()
    if (!trimmed) continue
    const expanded = expandHomePath(trimmed, homeDir)
    if (isSameOrInside(targetNorm, normalizeComparePath(expanded))) return true
  }
  return false
}

/** 同步分类给定绝对路径的敏感级别 */
export function classifySensitivePath(
  absPath: string,
  opts: {
    access?: 'read' | 'write'
    allowlist?: string[]
    protectSensitivePaths?: boolean
    homeDir?: string
    appDataDir?: string
    localAppDataDir?: string
  } = {},
): SensitivePathVerdict {
  const homeDir = opts.homeDir ?? homedir()
  const access = opts.access ?? 'read'
  const targetNorm = normalizeComparePath(resolve(absPath))

  // 1. 绝对硬禁：任何模式与 allowlist 均不可放行
  for (const rule of buildHardDenyRules(homeDir, opts.appDataDir)) {
    if (isSameOrInside(targetNorm, normalizeComparePath(rule.path))) {
      return {
        kind: 'hard_deny',
        category: rule.category,
        reason: `安全策略绝对禁止访问 ${rule.label}`,
      }
    }
  }

  if (opts.protectSensitivePaths === false) return { kind: 'ok' }

  // 2. 高敏路径若命中用户显式例外列表则放行
  if (matchesAllowlist(targetNorm, opts.allowlist, homeDir)) {
    return { kind: 'ok' }
  }

  // 3. 工作区内部 .git/hooks 与 .git/config 写入保护
  const gitVerdict = isProtectedGitInternalPath(targetNorm, access)
  if (gitVerdict) return gitVerdict

  // 4. 用户敏感凭据与浏览器目录保护
  for (const rule of buildProtectedRules(homeDir, opts.localAppDataDir)) {
    if (isSameOrInside(targetNorm, normalizeComparePath(rule.path))) {
      return {
        kind: 'protected',
        category: rule.category,
        reason: `安全策略拦截访问高敏路径：${rule.label}（如需访问可在「设置 → 安全与权限」中添加例外）`,
      }
    }
  }

  return { kind: 'ok' }
}

/** 异步真实路径解析（穿透符号链接）：词法路径与真实路径任一命中敏感规则均拦截 */
export async function checkSensitivePathReal(
  absPath: string,
  opts: {
    access?: 'read' | 'write'
    allowlist?: string[]
    protectSensitivePaths?: boolean
    homeDir?: string
    appDataDir?: string
    localAppDataDir?: string
  } = {},
): Promise<SensitivePathVerdict> {
  const lexical = classifySensitivePath(absPath, opts)
  if (lexical.kind !== 'ok') return lexical

  let probe = resolve(absPath)
  const tail: string[] = []
  while (true) {
    try {
      const real = await realpath(probe)
      const resolvedReal = tail.length ? resolve(real, ...tail.reverse()) : real
      return classifySensitivePath(resolvedReal, opts)
    } catch {
      const parent = dirname(probe)
      if (parent === probe) break
      tail.push(probe.slice(parent.length).replace(/^[\\/]+/, ''))
      probe = parent
    }
  }
  return { kind: 'ok' }
}

/**
 * 检查 Shell 命令文本中的单个路径/参数候选是否指向敏感路径（支持 `~`、环境变量展开与直接文件名特征）。
 */
export function classifySensitiveCommandToken(
  rawToken: string,
  cwd: string,
  opts: {
    access?: 'read' | 'write'
    allowlist?: string[]
    protectSensitivePaths?: boolean
    homeDir?: string
    appDataDir?: string
    localAppDataDir?: string
  } = {},
): SensitivePathVerdict {
  const homeDir = opts.homeDir ?? homedir()
  const cleaned = rawToken.trim().replace(/^["']|["']$/g, '')
  if (!cleaned) return { kind: 'ok' }

  // 展开常见的用户家目录占位符（~、$HOME、$env:USERPROFILE、%USERPROFILE%、%APPDATA% 等）
  let candidate = cleaned
  const appData = opts.appDataDir ?? process.env.APPDATA ?? resolve(homeDir, 'AppData', 'Roaming')
  const localAppData = opts.localAppDataDir ?? process.env.LOCALAPPDATA ?? resolve(homeDir, 'AppData', 'Local')

  if (candidate === '~' || /^~[\\/]/.test(candidate)) {
    candidate = resolve(homeDir, candidate.slice(2))
  } else if (/^(?:\$HOME|\$\{HOME\}|\$env:USERPROFILE|\$env:HOME|%USERPROFILE%)(?:[\\/]|$)/i.test(candidate)) {
    candidate = resolve(homeDir, candidate.replace(/^(?:\$HOME|\$\{HOME\}|\$env:USERPROFILE|\$env:HOME|%USERPROFILE%)[\\/]?/i, ''))
  } else if (/^(?:\$env:APPDATA|%APPDATA%)(?:[\\/]|$)/i.test(candidate)) {
    candidate = resolve(appData, candidate.replace(/^(?:\$env:APPDATA|%APPDATA%)[\\/]?/i, ''))
  } else if (/^(?:\$env:LOCALAPPDATA|%LOCALAPPDATA%)(?:[\\/]|$)/i.test(candidate)) {
    candidate = resolve(localAppData, candidate.replace(/^(?:\$env:LOCALAPPDATA|%LOCALAPPDATA%)[\\/]?/i, ''))
  } else if (isAbsolute(candidate) || /^[A-Za-z]:[\\/]/.test(candidate)) {
    candidate = resolve(candidate)
  } else if (candidate.includes('/') || candidate.includes('\\') || candidate.startsWith('.')) {
    candidate = resolve(cwd, candidate)
  } else {
    // 纯文件名（无斜杠）只检查高危 Mutark 内部核心文件名特征
    if (/^(?:secret\.key|permission-rules\.json|provider-catalog\.json)$/i.test(candidate)) {
      const normalizedCwd = normalizeComparePath(resolve(cwd))
      if (isSameOrInside(normalizedCwd, normalizeComparePath(resolve(homeDir, '.mutark')))) {
        return classifySensitivePath(resolve(cwd, candidate), opts)
      }
    }
    return { kind: 'ok' }
  }

  return classifySensitivePath(candidate, opts)
}

/** 供设置页展示内置硬禁路径清单（只读说明） */
export function listBuiltinProtectedSummary(homeDir = homedir()): {
  hardDeny: string[]
  protectedDefaults: string[]
} {
  return {
    hardDeny: [
      '~/.mutark/secret.key（主加密密钥）',
      '~/.mutark/provider-catalog.json（供应商凭据）',
      '~/.mutark/im-config.json（IM 机器人凭据）',
      '~/.mutark/public-access-devices.json（外出设备令牌）',
      '~/.mutark/h5-access.json（局域网令牌）',
      '~/.mutark/permission-rules.json（权限规则文件）',
      'AppData/Roaming/mutark/public-access-private.json',
    ],
    protectedDefaults: [
      '~/.ssh、~/.aws、~/.gnupg、~/.kube、~/.azure',
      '~/.docker/config.json、~/.npmrc、~/.pypirc、~/.netrc、~/.git-credentials',
      'Chrome / Edge / Brave 浏览器 User Data 目录',
      '工作区内 .git/hooks 与 .git/config 写入',
    ],
  }
}
