/**
 * Mutark IM 接入统一类型定义
 *
 * 支持 7 大免公网 IP 长连接 / 长轮询平台：
 *   feishu | dingtalk | wecom | wechat | telegram | slack | qq
 * （预留 whatsapp 类型以支持后续 Wave 2 扩展）
 */

export const IM_PLATFORMS = [
  'feishu',
  'dingtalk',
  'wecom',
  'wechat',
  'telegram',
  'slack',
  'qq',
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
  }
}

export function isPlatformEnabled(config: ImAdapterFileConfig, platform: ImPlatform): boolean {
  if (!isPlatformConfigured(config, platform)) return false
  const section = config[platform]
  return section?.enabled !== false
}
