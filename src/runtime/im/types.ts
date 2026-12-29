/**
 * Mutark IM 接入统一类型定义
 *
 * 支持 8 大渠道：
 *   feishu | dingtalk | wecom | wechat | telegram | slack | qq | muse
 * （前 7 个为免公网 IP 长连接 / 长轮询 IM 机器人，muse 为 Meta Muse 官方 Remote Streamable HTTP MCP 通道）
 */

export const IM_PLATFORMS = [
  'feishu',
  'dingtalk',
  'wecom',
  'wechat',
  'telegram',
  'slack',
  'qq',
  'muse',
] as const

export type ImPlatform = (typeof IM_PLATFORMS)[number]

export type PairedUser = {
  userId: string | number
  displayName: string
  pairedAt: number
}

export type PairingState = {
  code: string | null
  expiresAt: number | null
  createdAt: number | null
}

export type TelegramAdapterConfig = {
  botToken?: string
  allowedUsers?: number[]
  pairedUsers?: PairedUser[]
  defaultWorkDir?: string
  allowedProjectRoots?: string[]
  enabled?: boolean
}

export type FeishuAdapterConfig = {
  appId?: string
  appSecret?: string
  encryptKey?: string
  verificationToken?: string
  domain?: 'feishu' | 'lark'
  streamingCard?: boolean
  allowedUsers?: string[]
  pairedUsers?: PairedUser[]
  defaultWorkDir?: string
  allowedProjectRoots?: string[]
  enabled?: boolean
}

export type DingtalkAdapterConfig = {
  clientId?: string
  clientSecret?: string
  endpoint?: string
  permissionCardTemplateId?: string
  allowedUsers?: string[]
  pairedUsers?: PairedUser[]
  defaultWorkDir?: string
  allowedProjectRoots?: string[]
  enabled?: boolean
}

export type WecomAdapterConfig = {
  botId?: string
  secret?: string
  allowedUsers?: string[]
  pairedUsers?: PairedUser[]
  defaultWorkDir?: string
  allowedProjectRoots?: string[]
  enabled?: boolean
}

export type WechatAdapterConfig = {
  accountId?: string
  botToken?: string
  baseUrl?: string
  userId?: string
  allowedUsers?: string[]
  pairedUsers?: PairedUser[]
  defaultWorkDir?: string
  allowedProjectRoots?: string[]
  enabled?: boolean
}

export type SlackAdapterConfig = {
  botToken?: string
  appToken?: string
  allowedUsers?: string[]
  pairedUsers?: PairedUser[]
  defaultWorkDir?: string
  allowedProjectRoots?: string[]
  enabled?: boolean
}

export type QqAdapterConfig = {
  appId?: string
  appSecret?: string
  allowedUsers?: string[]
  pairedUsers?: PairedUser[]
  defaultWorkDir?: string
  allowedProjectRoots?: string[]
  enabled?: boolean
}

export type MuseTunnelMode = 'quick' | 'named' | 'custom'

export type MuseAdapterConfig = {
  /** Bearer / API Key 鉴权令牌（自动生成高熵密钥，加密落盘） */
  accessToken?: string
  /** 隧道模式：quick = 一键临时公网域名；named = Cloudflare 固定域名；custom = 自建反代或仅本地 */
  tunnelMode?: MuseTunnelMode
  /** 本地回环监听端口（默认 17464，独立于主服务与外出连接 17463） */
  localPort?: number
  /** Cloudflare Named Tunnel Token（仅 tunnelMode='named' 使用，加密落盘） */
  tunnelToken?: string
  /** 自定义公网 HTTPS Origin（named / custom 模式填写，如 https://muse-mcp.example.com） */
  publicUrl?: string
  /** 是否允许 Muse 远程批准/拒绝本机待决权限（默认 false） */
  allowRemoteApproval?: boolean
  /** 单次 mutark_send_message 同步等待时长（秒，默认 45） */
  syncWaitSec?: number
  allowedUsers?: string[]
  pairedUsers?: PairedUser[]
  defaultWorkDir?: string
  allowedProjectRoots?: string[]
  enabled?: boolean
}

export type MuseToolAuditEntry = {
  id: string
  ts: number
  tool: string
  sessionId?: string
  status: 'ok' | 'denied' | 'error'
  durationMs: number
  summary?: string
}

export type AdapterRuntimeMeta = {
  endpointUrl?: string | null
  localUrl?: string | null
  tunnelMode?: MuseTunnelMode
  tunnelPhase?: 'starting' | 'registering' | 'ready' | 'local' | 'error'
  oauthClientCount?: number
  activeMcpSessions?: number
  recentCalls?: MuseToolAuditEntry[]
}

/** 磁盘落盘配置（敏感字段经 encryptSecret 加密存储） */
export type ImAdapterFileConfig = {
  serverUrl?: string
  defaultProjectDir?: string
  allowedProjectRoots?: string[]
  pairing?: PairingState
  feishu?: FeishuAdapterConfig
  dingtalk?: DingtalkAdapterConfig
  wecom?: WecomAdapterConfig
  wechat?: WechatAdapterConfig
  telegram?: TelegramAdapterConfig
  slack?: SlackAdapterConfig
  qq?: QqAdapterConfig
  muse?: MuseAdapterConfig
}

/** 面向前端/API 的脱敏配置结构 */
export type MaskedImAdapterConfig = ImAdapterFileConfig

export type AdapterHealthState =
  | 'stopped'
  | 'starting'
  | 'online'
  | 'reconnecting'
  | 'auth_expired'
  | 'error'

export type AdapterRuntimeStatus = {
  platform: ImPlatform
  configured: boolean
  enabled: boolean
  state: AdapterHealthState
  pid: number | null
  startedAt: number | null
  connectedAt: number | null
  lastHeartbeatAt: number | null
  lastInboundAt: number | null
  lastOutboundAt: number | null
  lastError: string | null
  errorCode: string | null
  consecutiveFailures: number
  accountLabel: string | null
  meta?: AdapterRuntimeMeta | null
}

export type AdapterRuntimeReport = {
  platform: ImPlatform
  leaseId: string
  state: AdapterHealthState
  connectedAt?: number
  lastInboundAt?: number
  lastOutboundAt?: number
  lastError?: string | null
  errorCode?: string | null
  accountLabel?: string | null
  meta?: AdapterRuntimeMeta | null
}

export function isImPlatform(value: unknown): value is ImPlatform {
  return typeof value === 'string' && (IM_PLATFORMS as readonly string[]).includes(value)
}

/** 判断某平台是否已填写有效凭据且未被显式禁用 */
export function isPlatformConfigured(config: ImAdapterFileConfig, platform: ImPlatform): boolean {
  switch (platform) {
    case 'feishu':
      return Boolean(config.feishu?.appId?.trim() && config.feishu?.appSecret?.trim())
    case 'dingtalk':
      return Boolean(config.dingtalk?.clientId?.trim() && config.dingtalk?.clientSecret?.trim())
    case 'wecom':
      return Boolean(config.wecom?.botId?.trim() && config.wecom?.secret?.trim())
    case 'wechat':
      return Boolean(config.wechat?.accountId?.trim() && config.wechat?.botToken?.trim())
    case 'telegram':
      return Boolean(config.telegram?.botToken?.trim())
    case 'slack':
      return Boolean(config.slack?.botToken?.trim() && config.slack?.appToken?.trim())
    case 'qq':
      return Boolean(config.qq?.appId?.trim() && config.qq?.appSecret?.trim())
    case 'muse':
      return Boolean(config.muse?.accessToken?.trim())
  }
}

export function isPlatformEnabled(config: ImAdapterFileConfig, platform: ImPlatform): boolean {
  if (!isPlatformConfigured(config, platform)) return false
  const section = config[platform]
  return section?.enabled !== false
}
