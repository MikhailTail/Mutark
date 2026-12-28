/**
 * 手机连接客户端元信息解析（IP 地址与操作系统识别）
 *
 * - 局域网直连：优先取 socket 真实远端 IP（仅当直连来源为本机回环反代时才读取 X-Forwarded-For）；
 * - Cloudflare 外出连接：优先取 Cloudflare 注入的 CF-Connecting-IP，其次 X-Forwarded-For 首个地址；
 * - 操作系统解析：结合客户端配对上报提示（可精准识别 iPadOS 桌面模式 UA）与 User-Agent / Sec-CH-UA-Platform。
 */

export interface ClientMeta {
  ip: string | null
  os: string | null
}

function cleanIp(raw: string | null | undefined): string | null {
  if (!raw) return null
  let v = raw.trim()
  if (!v) return null
  // 处理 X-Forwarded-For 列表或带引号的 IP
  if (v.includes(',')) v = v.split(',')[0]!.trim()
  v = v.replace(/^\[|\]$/g, '')
  if (v.startsWith('::ffff:')) v = v.slice(7)
  // 去掉末尾端口（仅针对 IPv4:port）
  const ipv4Port = /^(\d{1,3}(?:\.\d{1,3}){3}):\d+$/.exec(v)
  if (ipv4Port) v = ipv4Port[1]!
  if (!v || v.length > 64 || /[\u0000-\u001f\u007f\s]/.test(v)) return null
  return v
}

function isLoopbackIp(ip: string | null): boolean {
  if (!ip) return false
  return ip === '127.0.0.1' || ip === '::1' || ip.startsWith('127.')
}

/** 提取客户端 IP（trustProxyHeaders=true 用于 Cloudflare 网关） */
export function extractClientIp(
  req: Request,
  directIp?: string | null,
  options: { trustProxyHeaders?: boolean } = {},
): string | null {
  const direct = cleanIp(directIp)
  const cfIp = cleanIp(req.headers.get('cf-connecting-ip'))
  const xff = cleanIp(req.headers.get('x-forwarded-for'))
  const xReal = cleanIp(req.headers.get('x-real-ip'))

  if (options.trustProxyHeaders) {
    return cfIp ?? xff ?? xReal ?? direct
  }
  if (direct && !isLoopbackIp(direct)) return direct
  return cfIp ?? xff ?? xReal ?? direct
}

function sanitizeOsHint(hint: unknown): string | null {
  if (typeof hint !== 'string') return null
  const clean = hint.replace(/[\u0000-\u001f\u007f]/g, '').trim().slice(0, 48)
  return clean || null
}

/** 从 User-Agent / Client Hints / 配对提示中解析易读操作系统名称与版本号 */
export function parseClientOs(req: Request, clientHint?: unknown): string | null {
  const ua = req.headers.get('user-agent') ?? ''
  const hint = sanitizeOsHint(clientHint)

  // iPhone iOS
  const iphone = /iPhone.*?OS\s+(\d+)[._](\d+)(?:[._](\d+))?/i.exec(ua)
  if (iphone) {
    const ver = [iphone[1], iphone[2], iphone[3]].filter(Boolean).join('.')
    return `iOS ${ver}`
  }
  if (/iPhone/i.test(ua)) return 'iOS'

  // iPad iPadOS（老 UA 含 iPad）
  const ipad = /iPad.*?OS\s+(\d+)[._](\d+)(?:[._](\d+))?/i.exec(ua)
  if (ipad) {
    const ver = [ipad[1], ipad[2], ipad[3]].filter(Boolean).join('.')
    return `iPadOS ${ver}`
  }
  if (/iPad/i.test(ua)) return 'iPadOS'

  // iPadOS 13+ 桌面模式 Safari 上报 Macintosh，若有前端配对提示则精准还原为 iPadOS
  if (hint && /^iPadOS\b/i.test(hint)) return hint

  // 鸿蒙（HarmonyOS / OpenHarmony）
  const harmony = /(?:HarmonyOS|OpenHarmony)[\s/]?(\d+(?:\.\d+)*)?/i.exec(ua)
  if (harmony) {
    return harmony[1] ? `HarmonyOS ${harmony[1]}` : 'HarmonyOS'
  }

  // Android
  const android = /Android\s+(\d+(?:\.\d+)*)/i.exec(ua)
  if (android) return `Android ${android[1]}`
  if (/Android/i.test(ua)) return 'Android'

  // Windows
  const win = /Windows NT\s+(\d+\.\d+)/i.exec(ua)
  if (win) {
    if (win[1] === '10.0') return 'Windows 10/11'
    return `Windows NT ${win[1]}`
  }
  if (/Windows/i.test(ua)) return 'Windows'

  // macOS
  const mac = /Mac OS X\s+(\d+)[._](\d+)(?:[._](\d+))?/i.exec(ua)
  if (mac) {
    const ver = [mac[1], mac[2], mac[3]].filter(Boolean).join('.')
    return `macOS ${ver}`
  }
  if (/Macintosh|Mac OS/i.test(ua)) return 'macOS'

  if (/CrOS/i.test(ua)) return 'ChromeOS'
  if (/Linux/i.test(ua)) return 'Linux'

  // Sec-CH-UA-Platform 兜底
  const chPlatform = req.headers.get('sec-ch-ua-platform')?.replace(/^"|"$/g, '').trim()
  if (chPlatform) return chPlatform

  return hint
}

export function extractClientMeta(
  req: Request,
  directIp?: string | null,
  options: { trustProxyHeaders?: boolean; osHint?: unknown } = {},
): ClientMeta {
  return {
    ip: extractClientIp(req, directIp, { trustProxyHeaders: options.trustProxyHeaders }),
    os: parseClientOs(req, options.osHint),
  }
}
