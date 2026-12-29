/**
 * 手机连接（局域网 Wi-Fi H5 + Cloudflare 外出连接 + 可续传 WS + 脱敏供应商目录 + 状态机）测试套件
 */

import { afterEach, describe, expect, test } from 'bun:test'
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import {
  getProviderCatalogPath,
  getPublicProviderCatalog,
  resolveProviderByCardId,
  syncProviderCatalog,
} from '../src/runtime/persist/providerCatalog.js'
import {
  H5AccessService,
  findPrivateLanAddress,
  isBrowserSafePort,
} from '../src/runtime/persist/h5Access.js'
import {
  LanAccessServer,
  isLanBusinessPathAllowed,
} from '../src/runtime/server/lanAccessServer.js'
import {
  PublicAccessServer,
  isPublicBusinessPathAllowed,
} from '../src/runtime/server/publicAccess.js'
import { verifyRemoteAccessGatewayDetailed } from '../src/runtime/server/remoteAccessConnectivity.js'
import {
  createResumableSocketHandler,
  parseResumeRequest,
  STREAM_NOT_RESUMABLE_CLOSE_CODE,
  type ResumableSocketData,
  type SocketLike,
} from '../src/runtime/server/resumableStreams.js'
import { browseDirectory } from '../src/runtime/server/fsApi.js'
import {
  DEFAULT_PUBLIC_ACCESS_PORT,
  PUBLIC_ACCESS_CONSENT_VERSION,
  findCloudflareTunnelToken,
  readCloudflareTunnelToken,
} from '../electron/services/publicAccessConfiguration.js'
import {
  CloudflareTunnelError,
  publishedGatewayOrigin,
  resolveBundledCloudflared,
  type CloudflareTunnel,
} from '../electron/services/cloudflareTunnel.js'
import { PublicAccessManager } from '../electron/services/publicAccess.js'
import {
  resolveMobileDeviceKind,
  resolveMobileShellLayout,
} from '../desktop/src/features/mobile/useMobileShellLayout.js'
import { extractClientMeta } from '../src/runtime/server/deviceClientInfo.js'

const tempDirs: string[] = []
function makeTempDir(prefix = 'mutark-mc-'): string {
  const dir = mkdtempSync(path.join(os.tmpdir(), prefix))
  tempDirs.push(dir)
  return dir
}

afterEach(() => {
  while (tempDirs.length > 0) {
    const dir = tempDirs.pop()!
    try {
      rmSync(dir, { recursive: true, force: true })
    } catch {
      /* ignore */
    }
  }
})

describe('providerCatalog — 服务端加密持久化与手机端脱敏目录', () => {
  test('同步后磁盘加密存储密钥，公开目录 apiKey 为空，服务端可按 cardId 还原真实密钥', () => {
    const home = makeTempDir('mutark-cat-')
    const secretKey = 'sk-super-secret-do-not-leak-98765'
    syncProviderCatalog(
      {
        defaultId: 'card-1',
        providers: [
          {
            id: 'card-1',
            name: 'Anthropic 主账号',
            providerId: 'anthropic',
            apiFormat: 'anthropic',
            apiKey: secretKey,
            defaultModel: 'claude-sonnet-4-6',
            models: ['claude-sonnet-4-6', 'claude-opus-4-6'],
          },
          {
            id: 'card-2',
            name: '无密钥占位',
            providerId: 'openai',
            apiFormat: 'openai-compat',
            apiKey: '',
            baseURL: 'https://api.example.com/v1',
            defaultModel: 'gpt-5',
          },
        ],
      },
      home,
    )

    // 落盘文件不能出现明文 API Key
    const rawDisk = readFileSync(getProviderCatalogPath(home), 'utf-8')
    expect(rawDisk).not.toContain(secretKey)

    // 手机端公开列表脱敏
    const pub = getPublicProviderCatalog(home)
    expect(pub.defaultId).toBe('card-1')
    expect(pub.providers).toHaveLength(2)
    expect(pub.providers[0]!.apiKey).toBe('')
    expect(pub.providers[0]!.hasApiKey).toBe(true)
    expect(pub.providers[1]!.hasApiKey).toBe(false)

    // 服务端按 cardId 还原真实密钥并支持模型覆盖
    const resolved = resolveProviderByCardId('card-1', 'claude-opus-4-6', home)
    expect(resolved).not.toBeNull()
    expect(resolved!.apiKey).toBe(secretKey)
    expect(resolved!.defaultModel).toBe('claude-opus-4-6')

    // 再次同步时若某卡片 apiKey 传空且 preserveApiKey=true，保留已有加密密钥不丢失
    syncProviderCatalog(
      {
        defaultId: 'card-1',
        providers: [
          {
            id: 'card-1',
            name: 'Anthropic 重命名',
            providerId: 'anthropic',
            apiFormat: 'anthropic',
            apiKey: '',
            preserveApiKey: true,
            defaultModel: 'claude-sonnet-4-6',
          },
        ],
      },
      home,
    )
    const afterResync = resolveProviderByCardId('card-1', undefined, home)
    expect(afterResync?.apiKey).toBe(secretKey)
  })
})

describe('h5Access — 局域网令牌持久化、物理网卡打分、IP 漂移诊断与端口白名单', () => {
  test('开关保留原令牌，重新生成立即吊销旧令牌，常量时间校验生效', () => {
    const home = makeTempDir('mutark-h5-')
    const svc = new H5AccessService({ homeDir: home })

    expect(svc.getSettings().enabled).toBe(false)
    const enabled = svc.enable()
    expect(enabled.settings.enabled).toBe(true)
    expect(enabled.token).toMatch(/^mh5_/)
    const firstToken = enabled.token
    expect(svc.validateToken(firstToken)).toBe(true)
    expect(svc.validateToken('mh5_wrong_token')).toBe(false)

    // 关闭后再开启仍保留原令牌（已扫码手机免重新配对）
    svc.disable()
    expect(svc.validateToken(firstToken)).toBe(false)
    const reEnabled = svc.enable()
    expect(reEnabled.token).toBe(firstToken)
    expect(svc.validateToken(firstToken)).toBe(true)

    // 重新生成后旧令牌失效，新令牌生效
    const rotated = svc.regenerateToken()
    expect(rotated.token).not.toBe(firstToken)
    expect(svc.validateToken(firstToken)).toBe(false)
    expect(svc.validateToken(rotated.token)).toBe(true)

    // 重建实例从磁盘加载一致性
    const svc2 = new H5AccessService({ homeDir: home })
    expect(svc2.getSettings().enabled).toBe(true)
    expect(svc2.validateToken(rotated.token)).toBe(true)
  })

  test('物理网卡优先于 WSL/Docker/Hyper-V/VPN 虚拟网卡，且能识别 Wi-Fi IP 漂移', () => {
    let currentIfaces: NodeJS.Dict<os.NetworkInterfaceInfo[]> = {
      'vEthernet (WSL)': [
        { address: '172.25.16.1', netmask: '255.255.240.0', family: 'IPv4', mac: '00:15:5d:00:00:01', internal: false, cidr: '172.25.16.1/20' },
      ],
      'DockerNAT': [
        { address: '192.168.65.1', netmask: '255.255.255.0', family: 'IPv4', mac: '00:15:5d:00:00:02', internal: false, cidr: '192.168.65.1/24' },
      ],
      'Wi-Fi': [
        { address: '192.168.0.55', netmask: '255.255.255.0', family: 'IPv4', mac: 'aa:bb:cc:dd:ee:ff', internal: false, cidr: '192.168.0.55/24' },
      ],
    }
    expect(findPrivateLanAddress(currentIfaces)).toBe('192.168.0.55')

    const home = makeTempDir('mutark-h5-diag-')
    const svc = new H5AccessService({ homeDir: home, networkInterfaces: () => currentIfaces })
    svc.enable()
    svc.updateSettings({ publicBaseUrl: 'http://192.168.0.55:18080' })

    // 模拟切换 Wi-Fi，本机 IP 变为 192.168.1.88
    currentIfaces = {
      ...currentIfaces,
      'Wi-Fi': [
        { address: '192.168.1.88', netmask: '255.255.255.0', family: 'IPv4', mac: 'aa:bb:cc:dd:ee:ff', internal: false, cidr: '192.168.1.88/24' },
      ],
    }
    expect(findPrivateLanAddress(currentIfaces)).toBe('192.168.1.88')

    const diag = svc.getDiagnostics(18080, true)
    expect(diag.storedHostStaleness).toBe('unreachable')
    expect(diag.suggestedHost).toBe('192.168.1.88')
    expect(diag.effectivePublicBaseUrl).toBe('http://192.168.1.88:18080')
  })

  test('浏览器安全端口校验拦截系统保留端口与 Chromium 禁用端口', () => {
    expect(isBrowserSafePort(80)).toBe(false)
    expect(isBrowserSafePort(1023)).toBe(false)
    expect(isBrowserSafePort(6000)).toBe(false)
    expect(isBrowserSafePort(6667)).toBe(false)
    expect(isBrowserSafePort(10080)).toBe(false)
    expect(isBrowserSafePort(65536)).toBe(false)
    expect(isBrowserSafePort(17463)).toBe(true)
    expect(isBrowserSafePort(18080)).toBe(true)
  })
})

describe('LanAccessServer — 局域网白名单、热启停与静态 H5 托管', () => {
  test('路由白名单严格隔离桌面控制面与危险系统能力', () => {
    expect(isLanBusinessPathAllowed(new URL('http://x/api/sessions'), 'GET')).toBe(true)
    expect(isLanBusinessPathAllowed(new URL('http://x/api/sessions/activity'), 'GET')).toBe(true)
    expect(isLanBusinessPathAllowed(new URL('http://x/api/providers'), 'GET')).toBe(true)
    expect(isLanBusinessPathAllowed(new URL('http://x/api/h5-access/verify'), 'POST')).toBe(true)
    expect(isLanBusinessPathAllowed(new URL('http://x/api/fs/browse'), 'GET')).toBe(true)
    expect(isLanBusinessPathAllowed(new URL('http://x/ws/sess_1'), 'GET')).toBe(true)

    expect(isLanBusinessPathAllowed(new URL('http://x/api/h5-access'), 'GET')).toBe(false)
    expect(isLanBusinessPathAllowed(new URL('http://x/api/h5-access/enable'), 'POST')).toBe(false)
    expect(isLanBusinessPathAllowed(new URL('http://x/api/public-access/status'), 'GET')).toBe(false)
    expect(isLanBusinessPathAllowed(new URL('http://x/api/providers/sync'), 'PUT')).toBe(false)
    expect(isLanBusinessPathAllowed(new URL('http://x/api/mcp'), 'GET')).toBe(false)
    expect(isLanBusinessPathAllowed(new URL('http://x/api/plugins'), 'GET')).toBe(false)
    expect(isLanBusinessPathAllowed(new URL('http://x/api/storage'), 'GET')).toBe(false)
    expect(isLanBusinessPathAllowed(new URL('http://x/api/computer-use/status'), 'GET')).toBe(false)
    expect(isLanBusinessPathAllowed(new URL('http://x/api/browser-use/status'), 'GET')).toBe(false)
  })

  test('独立监听热启停、Bearer 鉴权、403 控制面拦截与 H5 静态资源托管', async () => {
    const home = makeTempDir('mutark-lan-home-')
    const distDir = makeTempDir('mutark-lan-dist-')
    mkdirSync(path.join(distDir, 'assets'), { recursive: true })
    writeFileSync(path.join(distDir, 'index.html'), '<!doctype html><html><body>Mutark H5</body></html>')
    writeFileSync(path.join(distDir, 'assets', 'app.js'), 'console.log("ok")')

    const h5 = new H5AccessService({ homeDir: home })
    const { token } = h5.enable()
    const lan = new LanAccessServer({
      h5Access: h5,
      staticDistDir: distDir,
      hostname: '127.0.0.1',
      verifyPreviewToken: () => false,
      handleBusinessRequest: async (_req, url) =>
        new Response(JSON.stringify({ ok: true, path: url.pathname }), {
          headers: { 'content-type': 'application/json' },
        }),
      websocket: { open() {}, message() {}, close() {} },
    })

    const port = lan.start(0)
    try {
      expect(port).toBeGreaterThan(0)
      const base = `http://127.0.0.1:${port}`

      // /health 免鉴权
      const health = await fetch(`${base}/health`)
      expect(health.status).toBe(200)
      expect((await health.json()).ok).toBe(true)

      // 未带 token 访问业务 API 返回 401
      const unauth = await fetch(`${base}/api/sessions`)
      expect(unauth.status).toBe(401)

      // 带正确 token 验证通过
      const verified = await fetch(`${base}/api/h5-access/verify`, {
        method: 'POST',
        headers: { Authorization: `Bearer ${token}` },
      })
      expect(verified.status).toBe(200)

      // 白名单放行 /api/sessions
      const allowed = await fetch(`${base}/api/sessions`, {
        headers: { Authorization: `Bearer ${token}` },
      })
      expect(allowed.status).toBe(200)
      expect((await allowed.json()).path).toBe('/api/sessions')

      // 控制面与危险端点即便带有效 token 也被 403 拒绝
      const blockedMcp = await fetch(`${base}/api/mcp`, {
        headers: { Authorization: `Bearer ${token}` },
      })
      expect(blockedMcp.status).toBe(403)
      const blockedSync = await fetch(`${base}/api/providers/sync`, {
        method: 'PUT',
        headers: { Authorization: `Bearer ${token}`, 'content-type': 'application/json' },
        body: '{}',
      })
      expect(blockedSync.status).toBe(403)

      // 静态 H5 托管（HTML no-store，assets immutable）
      const html = await fetch(`${base}/`)
      expect(html.status).toBe(200)
      expect(html.headers.get('cache-control')).toContain('no-store')
      expect(await html.text()).toContain('Mutark H5')

      const asset = await fetch(`${base}/assets/app.js`)
      expect(asset.status).toBe(200)
      expect(asset.headers.get('cache-control')).toContain('immutable')
    } finally {
      lan.stop()
      expect(lan.listening).toBe(false)
    }
  })

  test('局域网 5 分钟一次性扫码配对审批 -> 签发设备专属 mh5d_ 令牌 -> 实时在线状态 -> 单设备撤销断流', async () => {
    const home = makeTempDir('mutark-lan-pair-')
    const h5 = new H5AccessService({ homeDir: home })
    h5.enable()
    const terminated: string[] = []
    const lan = new LanAccessServer({
      h5Access: h5,
      hostname: '127.0.0.1',
      verifyPreviewToken: () => false,
      terminateDeviceStreams: id => terminated.push(id),
      handleBusinessRequest: async (_req, url) =>
        new Response(JSON.stringify({ ok: true, path: url.pathname }), {
          headers: { 'content-type': 'application/json' },
        }),
      websocket: { open() {}, message() {}, close() {} },
    })

    const port = lan.start(0)
    const base = `http://127.0.0.1:${port}`
    try {
      // 1. 电脑签发一次性局域网配对码
      const { secret } = h5.issuePairingCode()
      expect(secret.length).toBeGreaterThan(20)

      // 2. 手机扫码提交设备名申请配对（带 UA 识别系统与直连 IP）
      const pairRes = await fetch(`${base}/api/h5-access/pair`, {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          'user-agent': 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_3_1 like Mac OS X) AppleWebKit/605.1.15',
        },
        body: JSON.stringify({ secret, name: '我的 iPhone 16' }),
      })
      expect(pairRes.status).toBe(200)
      const { id, claimSecret } = (await pairRes.json()) as { id: string; claimSecret: string }
      const pendingList = h5.listPending()
      expect(pendingList.map(p => p.name)).toEqual(['我的 iPhone 16'])
      expect(pendingList[0]?.os).toBe('iOS 18.3.1')
      expect(pendingList[0]?.ip).toBe('127.0.0.1')

      // 同一配对码二次使用立即 401
      const replay = await fetch(`${base}/api/h5-access/pair`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ secret, name: '陌生手机' }),
      })
      expect(replay.status).toBe(401)

      // 3. 电脑未批准前 claim 保持 pending
      const pendingRes = await fetch(`${base}/api/h5-access/claim`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ id, claimSecret }),
      })
      expect((await pendingRes.json()).status).toBe('pending')

      // 4. 电脑点击「允许配对」后领取设备专属 mh5d_ 令牌
      expect(h5.decidePair(id, 'approved')).toBe(true)
      const claimRes = await fetch(`${base}/api/h5-access/claim`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ id, claimSecret }),
      })
      const claimed = (await claimRes.json()) as { status: string; token: string; deviceId: string; deviceName: string }
      expect(claimed.status).toBe('approved')
      expect(claimed.token.startsWith('mh5d_')).toBe(true)
      expect(claimed.deviceName).toBe('我的 iPhone 16')

      // 5. 持设备令牌访问业务接口，实时在线状态为 true
      const sessRes = await fetch(`${base}/api/h5-access/session`, {
        headers: { Authorization: `Bearer ${claimed.token}` },
      })
      expect((await sessRes.json()).authenticated).toBe(true)
      const apiRes = await fetch(`${base}/api/sessions`, {
        headers: { Authorization: `Bearer ${claimed.token}` },
      })
      expect(apiRes.status).toBe(200)
      const presence = lan.getDevicePresence(claimed.deviceId)
      expect(presence.online).toBe(true)
      expect(presence.lastSeenAt).not.toBeNull()

      // 6. 电脑端撤销单台设备：立即断流且令牌失效
      expect(h5.revokeDevice(claimed.deviceId)).toBe(true)
      lan.disconnectDevice(claimed.deviceId)
      expect(terminated).toContain(claimed.deviceId)
      const afterRevoke = await fetch(`${base}/api/sessions`, {
        headers: { Authorization: `Bearer ${claimed.token}` },
      })
      expect(afterRevoke.status).toBe(401)
      const afterSession = await fetch(`${base}/api/h5-access/session`, {
        headers: { Authorization: `Bearer ${claimed.token}` },
      })
      expect((await afterSession.json()).authenticated).toBe(false)
    } finally {
      lan.stop()
    }
  })
})

describe('createResumableSocketHandler — 断线续传补帧、命令去重与设备撤销终结', () => {
  function makeMockSocket(data: ResumableSocketData) {
    const sent: string[] = []
    let closed: { code?: number; reason?: string } | null = null
    const ws: SocketLike<ResumableSocketData> = {
      data,
      send(payload) {
        const s = typeof payload === 'string' ? payload : payload.toString()
        sent.push(s)
        return s.length
      },
      close(code, reason) {
        closed = { code, reason }
      },
    }
    return { ws, sent, getClosed: () => closed }
  }

  test('桌面端无 ?stream= 原样透传，手机端断线重连精准补发漏帧且 cseq 幂等去重', () => {
    const streamId = 'AbCdEfGhIjKlMnOpQrStUv'
    expect(parseResumeRequest(new URLSearchParams(`stream=${streamId}&ack=0`))).toEqual({
      streamId,
      ack: 0,
    })

    let innerOpens = 0
    let innerCloses = 0
    let virtualWs: SocketLike<ResumableSocketData> | null = null
    const innerMessages: string[] = []

    const wrapped = createResumableSocketHandler<ResumableSocketData>(
      {
        open(ws) {
          innerOpens++
          virtualWs = ws
        },
        message(_ws, msg) {
          innerMessages.push(typeof msg === 'string' ? msg : msg.toString())
        },
        close() {
          innerCloses++
        },
      },
      { epoch: 'epoch-test-1', windowMs: 60_000 },
    )

    // 1. 桌面普通连接原样透传
    const desktop = makeMockSocket({ sessionId: 's1' })
    wrapped.open(desktop.ws)
    expect(innerOpens).toBe(1)
    expect(desktop.sent).toHaveLength(0)
    wrapped.close(desktop.ws, 1000, 'bye')
    expect(innerCloses).toBe(1)

    // 2. 手机可续传连接建立
    const mobile1 = makeMockSocket({
      sessionId: 's1',
      remoteDeviceId: 'dev-1',
      resume: { streamId, ack: 0 },
    })
    wrapped.open(mobile1.ws)
    expect(innerOpens).toBe(2)
    const attached1 = JSON.parse(mobile1.sent[0]!)
    expect(attached1.type).toBe('stream_attached')
    expect(attached1.resumed).toBe(false)
    expect(attached1.epoch).toBe('epoch-test-1')

    // 服务端推送 2 帧；客户端仅确认到第 1 帧后断网
    virtualWs!.send(JSON.stringify({ type: 'content_delta', delta: 'Hello' }))
    virtualWs!.send(JSON.stringify({ type: 'content_delta', delta: ' world' }))
    expect(JSON.parse(mobile1.sent[1]!).seq).toBe(1)
    expect(JSON.parse(mobile1.sent[2]!).seq).toBe(2)

    // 发送带 cseq=1 的命令，服务端回 command_ack
    wrapped.message(mobile1.ws, JSON.stringify({ cseq: 1, type: 'user_message', text: 'ping' }))
    expect(innerMessages).toHaveLength(1)
    expect(JSON.parse(mobile1.sent[3]!).type).toBe('command_ack')
    expect(JSON.parse(mobile1.sent[3]!).cseq).toBe(1)

    // 模拟手机切后台断连（非 terminal），inner 不被关闭
    wrapped.close(mobile1.ws, 1006, 'network lost')
    expect(innerCloses).toBe(1)

    // 离线期间服务端再推第 3 帧
    virtualWs!.send(JSON.stringify({ type: 'content_delta', delta: '!' }))

    // 手机回前台用 ack=1 + 相同 epoch 续传 -> 仅补发 seq 2 与 seq 3，不重新 open
    const mobile2 = makeMockSocket({
      sessionId: 's1',
      remoteDeviceId: 'dev-1',
      resume: { streamId, ack: 1, epoch: 'epoch-test-1' },
    })
    wrapped.open(mobile2.ws)
    expect(innerOpens).toBe(2) // 零重复全量回放
    const attached2 = JSON.parse(mobile2.sent[0]!)
    expect(attached2.resumed).toBe(true)
    expect(attached2.next).toBe(2)
    expect(attached2.last).toBe(3)
    expect(JSON.parse(mobile2.sent[1]!).seq).toBe(2)
    expect(JSON.parse(mobile2.sent[2]!).seq).toBe(3)

    // 重发旧 cseq=1 命令：不重复投递给 inner，仅回 command_ack
    wrapped.message(mobile2.ws, JSON.stringify({ cseq: 1, type: 'user_message', text: 'ping' }))
    expect(innerMessages).toHaveLength(1)
    expect(JSON.parse(mobile2.sent[3]!).type).toBe('command_ack')

    // epoch 不匹配触发 4001 not resumable 或新流重置
    const wrongEpoch = makeMockSocket({
      sessionId: 's1',
      remoteDeviceId: 'dev-1',
      resume: { streamId, ack: 1, epoch: 'wrong-epoch' },
    })
    wrapped.open(wrongEpoch.ws)
    const wrongMsg = JSON.parse(wrongEpoch.sent[0]!)
    expect(wrongMsg.resumed).toBe(false)
    expect(wrongMsg.reason).toBe('epoch')
    expect(wrongEpoch.getClosed()?.code).toBe(STREAM_NOT_RESUMABLE_CLOSE_CODE)

    // 撤销设备：立即终结流并关闭 inner
    wrapped.terminateIdentity('device:dev-1')
    expect(innerCloses).toBe(2)
    expect(mobile2.getClosed()).not.toBeNull()
  })
})

describe('PublicAccessServer — 公网网关配对全流程、Cookie/Native Bearer 与撤销安全边界', () => {
  test('公网白名单阻断桌面敏感端点，允许手机端值守业务路由', () => {
    expect(isPublicBusinessPathAllowed(new URL('https://x/api/sessions'), 'GET')).toBe(true)
    expect(isPublicBusinessPathAllowed(new URL('https://x/api/sessions/activity'), 'GET')).toBe(true)
    expect(isPublicBusinessPathAllowed(new URL('https://x/api/providers'), 'GET')).toBe(true)
    expect(isPublicBusinessPathAllowed(new URL('https://x/api/fs/browse'), 'GET')).toBe(true)
    expect(isPublicBusinessPathAllowed(new URL('https://x/api/swarm/s1'), 'GET')).toBe(true)
    expect(isPublicBusinessPathAllowed(new URL('https://x/ws/s1'), 'GET')).toBe(true)

    expect(isPublicBusinessPathAllowed(new URL('https://x/api/providers/sync'), 'PUT')).toBe(false)
    expect(isPublicBusinessPathAllowed(new URL('https://x/api/h5-access'), 'GET')).toBe(false)
    expect(isPublicBusinessPathAllowed(new URL('https://x/api/mcp'), 'GET')).toBe(false)
    expect(isPublicBusinessPathAllowed(new URL('https://x/api/plugins'), 'GET')).toBe(false)
    expect(isPublicBusinessPathAllowed(new URL('https://x/api/storage'), 'GET')).toBe(false)
    expect(isPublicBusinessPathAllowed(new URL('https://x/api/computer-use/status'), 'GET')).toBe(false)
    expect(isPublicBusinessPathAllowed(new URL('https://x/api/browser-use/status'), 'GET')).toBe(false)
  })

  test('5 分钟一次性配对码 -> 手机申请 -> 桌面审批 -> HttpOnly Cookie & Native Bearer -> 撤销断流', async () => {
    const dir = makeTempDir('mutark-pa-')
    const distDir = makeTempDir('mutark-pa-dist-')
    writeFileSync(path.join(distDir, 'index.html'), '<!doctype html><html><body>Remote H5</body></html>')

    const terminatedDevices: string[] = []

    const pa = new PublicAccessServer({
      storePath: path.join(dir, 'public-access-devices.json'),
      staticDistDir: distDir,
      resolveProxy: async () => ({ proxyUrl: null }),
      verifyGateway: async () => true,
      verifyPreviewToken: () => false,
      terminateDeviceStreams: id => terminatedDevices.push(id),
      handleBusinessRequest: async (_req, url) =>
        new Response(JSON.stringify({ ok: true, path: url.pathname }), {
          headers: { 'content-type': 'application/json' },
        }),
      websocket: { open() {}, message() {}, close() {} },
    })

    const ORIGIN = 'https://mutark-test.trycloudflare.com'
    const enabled = pa.enable(ORIGIN)
    const base = `http://127.0.0.1:${enabled.port}`

    try {
      // 1. /health 返回 gatewayId
      const healthRes = await fetch(`${base}/health`)
      expect(healthRes.status).toBe(200)
      const healthBody = (await healthRes.json()) as { status: string; gatewayId: string }
      expect(healthBody.status).toBe('ok')
      expect(healthBody.gatewayId).toBeTruthy()

      // 2. 跨站 Origin 或 Sec-Fetch-Site 直接 403
      const badOrigin = await fetch(`${base}/api/public-access/session`, {
        headers: { Origin: 'https://evil.example' },
      })
      expect(badOrigin.status).toBe(403)
      const crossSite = await fetch(`${base}/api/public-access/session`, {
        headers: { 'Sec-Fetch-Site': 'cross-site' },
      })
      expect(crossSite.status).toBe(403)

      // 3. 桌面控制面签发 5 分钟一次性配对码
      const pairCodeRes = await pa.control(new Request('http://127.0.0.1/api/public-access/pairing', { method: 'POST', body: '{}' }))
      expect(pairCodeRes.status).toBe(200)
      const { secret } = (await pairCodeRes.json()) as { secret: string }

      // 4. 手机提交配对请求（模拟 Cloudflare 注入 CF-Connecting-IP 与 iPadOS 桌面模式提示）
      const pairRes = await fetch(`${base}/api/public-access/pair`, {
        method: 'POST',
        headers: {
          Origin: ORIGIN,
          'content-type': 'application/json',
          'cf-connecting-ip': '203.0.113.42',
          'user-agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15',
        },
        body: JSON.stringify({ secret, name: 'iPhone 16 Pro', os: 'iPadOS 18.3' }),
      })
      expect(pairRes.status).toBe(200)
      const { id, claimSecret } = (await pairRes.json()) as { id: string; claimSecret: string }

      // 同一配对码二次使用立即 401（一次性）
      const replayPair = await fetch(`${base}/api/public-access/pair`, {
        method: 'POST',
        headers: { Origin: ORIGIN, 'content-type': 'application/json' },
        body: JSON.stringify({ secret, name: 'Attacker' }),
      })
      expect(replayPair.status).toBe(401)

      // 批准前 claim 返回 pending
      const pendingClaim = await fetch(`${base}/api/public-access/claim`, {
        method: 'POST',
        headers: { Origin: ORIGIN, 'content-type': 'application/json' },
        body: JSON.stringify({ id, claimSecret }),
      })
      expect((await pendingClaim.json()).status).toBe('pending')

      // 5. 桌面批准该设备
      const approveRes = await pa.control(
        new Request('http://127.0.0.1/api/public-access/approve', {
          method: 'POST',
          body: JSON.stringify({ id }),
        }),
      )
      expect(approveRes.status).toBe(200)

      // 6. 手机领取 __Host-mutark-remote HttpOnly Cookie
      const claimRes = await fetch(`${base}/api/public-access/claim`, {
        method: 'POST',
        headers: { Origin: ORIGIN, 'content-type': 'application/json' },
        body: JSON.stringify({ id, claimSecret }),
      })
      expect(claimRes.status).toBe(200)
      const setCookie = claimRes.headers.get('set-cookie') ?? ''
      expect(setCookie).toContain('__Host-mutark-remote=')
      expect(setCookie).toContain('HttpOnly')
      expect(setCookie).toContain('Secure')
      expect(setCookie).toContain('SameSite=Lax')
      const cookiePair = setCookie.split(';')[0]!

      // 7. 已配对浏览器访问白名单放行、实时在线状态为 true、携带 IP/OS、访问敏感接口 403
      const okProviders = await fetch(`${base}/api/providers`, {
        headers: {
          Cookie: cookiePair,
          'cf-connecting-ip': '203.0.113.42',
          'user-agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15',
        },
      })
      expect(okProviders.status).toBe(200)
      const liveStatus = pa.status()
      const matchedDev = liveStatus.devices.find(d => d.id === id)
      expect(matchedDev?.online).toBe(true)
      expect(matchedDev?.lastSeenAt).not.toBeNull()
      expect(matchedDev?.ip).toBe('203.0.113.42')
      expect(matchedDev?.os).toBe('iPadOS 18.3')
      const blockedMcp = await fetch(`${base}/api/mcp`, {
        headers: { Cookie: cookiePair },
      })
      expect(blockedMcp.status).toBe(403)
      const blockedSync = await fetch(`${base}/api/providers/sync`, {
        method: 'PUT',
        headers: { Origin: ORIGIN, Cookie: cookiePair, 'content-type': 'application/json' },
        body: '{}',
      })
      expect(blockedSync.status).toBe(403)

      // 8. 预留原生 App native_ Bearer 协议
      const pairCode2 = (await (
        await pa.control(new Request('http://127.0.0.1/api/public-access/pairing', { method: 'POST', body: '{}' }))
      ).json()) as { secret: string }
      const nativePair = (await (
        await fetch(`${base}/api/public-access/pair`, {
          method: 'POST',
          headers: { Origin: ORIGIN, 'content-type': 'application/json' },
          body: JSON.stringify({ secret: pairCode2.secret, name: 'Mutark iOS', clientType: 'native' }),
        })
      ).json()) as { id: string; claimSecret: string }
      await pa.control(
        new Request('http://127.0.0.1/api/public-access/approve', {
          method: 'POST',
          body: JSON.stringify({ id: nativePair.id }),
        }),
      )
      const nativeClaim = (await (
        await fetch(`${base}/api/public-access/claim`, {
          method: 'POST',
          headers: { Origin: ORIGIN, 'content-type': 'application/json' },
          body: JSON.stringify({ id: nativePair.id, claimSecret: nativePair.claimSecret }),
        })
      ).json()) as { status: string; token: string }
      expect(nativeClaim.status).toBe('approved')
      expect(nativeClaim.token.startsWith('native_')).toBe(true)

      const nativeOk = await fetch(`${base}/api/sessions`, {
        headers: { Authorization: `Bearer ${nativeClaim.token}` },
      })
      expect(nativeOk.status).toBe(200)

      // 9. 撤销设备立即断流并令旧 Cookie 失效
      await pa.control(
        new Request('http://127.0.0.1/api/public-access/revoke', {
          method: 'POST',
          body: JSON.stringify({ id }),
        }),
      )
      expect(terminatedDevices).toContain(id)
      const afterRevoke = await fetch(`${base}/api/providers`, {
        headers: { Cookie: cookiePair },
      })
      expect(afterRevoke.status).toBe(401)

      // 10. restart 原因关闭网关不终结剩余设备的离线续传流；普通关闭才终结全部剩余设备流
      const countBeforeRestartDisable = terminatedDevices.length
      pa.disable({ restart: true })
      expect(terminatedDevices.length).toBe(countBeforeRestartDisable)
      pa.enable(ORIGIN)
      pa.disable()
      expect(terminatedDevices).toContain(nativePair.id)
    } finally {
      pa.disable()
    }
  })
})

describe('PublicAccessManager & Cloudflare 工具 — Token 解析、路由匹配、重连与防休眠锁', () => {
  test('findCloudflareTunnelToken 能从完整安装命令提取 Token 和 Tunnel UUID', () => {
    const payload = Buffer.from(
      JSON.stringify({
        a: 'account-1',
        t: '11111111-2222-3333-4444-555555555555',
        s: Buffer.from('tunnel-secret-bytes-123456').toString('base64'),
      }),
    ).toString('base64')
    const cmd = `cloudflared.exe service install ${payload}`
    const extracted = findCloudflareTunnelToken(cmd)
    expect(extracted).toEqual({
      status: 'found',
      token: payload,
      tunnelId: '11111111-2222-3333-4444-555555555555',
    })
    expect(readCloudflareTunnelToken(payload)?.tunnelId).toBe('11111111-2222-3333-4444-555555555555')
    expect(findCloudflareTunnelToken('not a valid token')).toEqual({ status: 'missing' })
  })

  test('publishedGatewayOrigin 精准匹配 Named Tunnel 映射的本地端口', () => {
    expect(
      publishedGatewayOrigin(
        [
          { hostname: 'mutark.example.com', service: `http://127.0.0.1:${DEFAULT_PUBLIC_ACCESS_PORT}` },
          { service: 'http_status:404' },
        ],
        DEFAULT_PUBLIC_ACCESS_PORT,
      ),
    ).toBe('https://mutark.example.com')

    expect(
      publishedGatewayOrigin(
        [{ hostname: 'wrong-port.example.com', service: 'http://127.0.0.1:9999' }],
        DEFAULT_PUBLIC_ACCESS_PORT,
      ),
    ).toBeNull()
  })

  test('PublicAccessManager 状态流转、powerSaveBlocker 防休眠、Runtime 重启保活 reattach 与 stopUnconfirmed 锁', async () => {
    const dir = makeTempDir('mutark-pam-')
    let tunnelStarts = 0
    let stopStuck = false
    let powerBlockActive = 0
    let verifyOk = true
    const backendCalls: string[] = []

    const makeFakeTunnel = (url: string): CloudflareTunnel => {
      const exitListeners = new Set<(exit: { code: number | null; signal: NodeJS.Signals | null }) => void>()
      return {
        url,
        async publishedRoutes() {
          return null
        },
        async stop() {
          if (stopStuck) {
            throw new CloudflareTunnelError('stop' as never, 'process stuck', async () => {
              if (stopStuck) throw new Error('still stuck')
            })
          }
        },
        onExit(cb) {
          exitListeners.add(cb)
          return () => exitListeners.delete(cb)
        },
      }
    }

    const mgr = new PublicAccessManager({
      directory: dir,
      backend: {
        async request<T>(route: string, method: string) {
          backendCalls.push(`${method} ${route}`)
          if (route === '/network') return { proxyUrl: null } as T
          if (route === '/enable') {
            return {
              enabled: true,
              port: DEFAULT_PUBLIC_ACCESS_PORT,
              publicUrl: 'https://demo.trycloudflare.com',
              pending: [],
              devices: [],
            } as T
          }
          if (route === '/origin') return { enabled: true, port: DEFAULT_PUBLIC_ACCESS_PORT, publicUrl: 'https://demo.trycloudflare.com', pending: [], devices: [] } as T
          if (route === '/verify') return { ok: verifyOk } as T
          if (route === '/disable') return { enabled: false, port: null, publicUrl: null, pending: [], devices: [] } as T
          return {} as T
        },
      },
      startTunnel: async () => {
        tunnelStarts++
        return makeFakeTunnel('https://demo.trycloudflare.com')
      },
      powerSaveBlocker: {
        start() {
          powerBlockActive++
          return powerBlockActive
        },
        stop() {
          powerBlockActive = Math.max(0, powerBlockActive - 1)
          return true
        },
      },
      healthCheckIntervalMs: 60 * 60_000,
    })

    // 1. 开启 -> online 且持有防休眠锁
    const s1 = await mgr.start(PUBLIC_ACCESS_CONSENT_VERSION)
    expect(s1.state).toBe('online')
    expect(s1.publicUrl).toBe('https://demo.trycloudflare.com')
    expect(tunnelStarts).toBe(1)
    expect(powerBlockActive).toBe(1)

    // 2. Runtime 崩溃重启期间保持 cloudflared 存活（不重拉隧道），新 runtime 就绪原地 reattach 回 online
    mgr.serverUnavailable()
    expect(mgr.getStatus().state).toBe('reconnecting')
    mgr.serverChanged()
    await new Promise(r => setTimeout(r, 80))
    expect(mgr.getStatus().state).toBe('online')
    expect(tunnelStarts).toBe(1)

    // 3. 停止时若 cloudflared 未确认退出 -> stopUnconfirmed 锁阻止改配置与重开，进程退出后重试停止成功才解锁
    stopStuck = true
    const failedStop = await mgr.stop()
    expect(failedStop.state).toBe('failed')
    expect(failedStop.error).toBe('stop')
    await expect(
      mgr.configure({ mode: 'quick', customUrl: '', localPort: DEFAULT_PUBLIC_ACCESS_PORT + 1 }),
    ).rejects.toThrow()
    await expect(mgr.start(PUBLIC_ACCESS_CONSENT_VERSION)).rejects.toThrow()

    stopStuck = false
    const retryStop = await mgr.stop()
    expect(retryStop.state).toBe('disabled')
    expect(powerBlockActive).toBe(0)

    await mgr.dispose()
    expect(backendCalls.some(c => c.includes('enable'))).toBe(true)
  })
})

describe('移动端布局判定、只读目录浏览与随包 cloudflared 定位', () => {
  test('resolveMobileShellLayout 与 resolveMobileDeviceKind 精准区分手机/平板与客户端 IP/OS', () => {
    expect(resolveMobileShellLayout({ desktopRuntime: true, coarsePointer: true, narrow: true })).toBe('desktop')
    expect(resolveMobileShellLayout({ desktopRuntime: false, coarsePointer: true, narrow: true })).toBe('phone')
    expect(resolveMobileShellLayout({ desktopRuntime: false, coarsePointer: true, narrow: false })).toBe('tablet')
    expect(resolveMobileShellLayout({ desktopRuntime: false, coarsePointer: false, narrow: false })).toBe('desktop')

    // iPhone 横屏（即使布局切到宽屏 tablet）仍识别为手机；iPad 桌面模式 UA 识别为平板
    expect(
      resolveMobileDeviceKind({
        layout: 'tablet',
        userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_3 like Mac OS X) Mobile/15E148',
        maxTouchPoints: 5,
      }),
    ).toBe('phone')
    expect(
      resolveMobileDeviceKind({
        layout: 'phone',
        userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15',
        maxTouchPoints: 5,
      }),
    ).toBe('tablet')

    const cfMeta = extractClientMeta(
      new Request('https://x/api/sessions', {
        headers: {
          'cf-connecting-ip': '198.51.100.8',
          'user-agent': 'Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36',
        },
      }),
      '::ffff:127.0.0.1',
      { trustProxyHeaders: true },
    )
    expect(cfMeta).toEqual({ ip: '198.51.100.8', os: 'Android 15' })

    const lanMeta = extractClientMeta(
      new Request('http://192.168.1.10/api/sessions', {
        headers: { 'user-agent': 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_2 like Mac OS X)' },
      }),
      '::ffff:192.168.1.42',
    )
    expect(lanMeta).toEqual({ ip: '192.168.1.42', os: 'iOS 18.2' })
  })

  test('browseDirectory 只读列出子目录并拦截目录穿越和 UNC 路径', async () => {
    const root = makeTempDir('mutark-browse-')
    mkdirSync(path.join(root, 'proj-a'))
    mkdirSync(path.join(root, '.hidden-dir'))
    writeFileSync(path.join(root, 'file.txt'), 'hi')

    const res = await browseDirectory(root, [root])
    expect(res.entries.map(e => e.name)).toEqual(['proj-a'])

    await expect(browseDirectory('\\\\evil-server\\share', [root])).rejects.toThrow()
    await expect(browseDirectory(path.join(root, 'bad\0path'), [root])).rejects.toThrow()
  })

  test('resolveBundledCloudflared 能找到已预置的 Windows cloudflared 可执行文件', () => {
    const resolved = resolveBundledCloudflared({ appPath: path.resolve(import.meta.dir, '..') })
    expect(resolved).toContain('cloudflared-x86_64-pc-windows-msvc.exe')
  })

  test('styles.css 与 mobile.css 锁定 iOS Safari text-size-adjust 防止宽表文字自动放大', () => {
    const rootDir = path.resolve(import.meta.dir, '..')
    const stylesCss = readFileSync(path.join(rootDir, 'desktop', 'src', 'styles.css'), 'utf-8')
    const mobileCss = readFileSync(path.join(rootDir, 'desktop', 'src', 'mobile.css'), 'utf-8')
    const indexHtml = readFileSync(path.join(rootDir, 'desktop', 'index.html'), 'utf-8')
    const mobileShell = readFileSync(path.join(rootDir, 'desktop', 'src', 'features', 'mobile', 'MobileShell.tsx'), 'utf-8')
    expect(stylesCss).toContain('-webkit-text-size-adjust: 100%')
    expect(mobileCss).toContain('.m-msg.assistant .msg-markdown table')
    expect(mobileCss).toContain('-webkit-text-size-adjust: 100%')
    expect(mobileCss).toContain('.m-scroll-latest-btn')
    expect(mobileCss).toContain('[data-theme="dark"] .m-scroll-latest-btn')
    expect(mobileCss).toContain('.m-composer-row textarea::placeholder')
    expect(mobileCss).toContain('white-space: nowrap')
    expect(mobileCss).toContain('line-height: 22px')
    expect(mobileShell).toContain('m-scroll-latest-btn')
    expect(mobileShell).toContain('跟随手机')
    expect(mobileShell).toContain('给 Mutark 发消息…')
    expect(mobileShell).toContain('remoteAccessApi.wsTicket')
    expect(indexHtml).toContain('prefers-color-scheme: dark')
    expect(indexHtml).toContain('apple-touch-icon')
  })
})

describe('外出连接稳定性回归 — 隧道探测区分、活跃流量免误杀与僵尸连接驱逐', () => {
  test('verifyRemoteAccessGatewayDetailed 区分瞬态超时/502（inconclusive）与明确死链 530/404/网关不匹配', async () => {
    const okRes = await verifyRemoteAccessGatewayDetailed('https://demo.trycloudflare.com', 'gw-123', {
      resolveProxy: async () => ({ proxyUrl: null }),
      fetch: (async () =>
        new Response(JSON.stringify({ status: 'ok', gatewayId: 'gw-123' }), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        })) as unknown as typeof fetch,
    })
    expect(okRes).toEqual({ ok: true, inconclusive: false })

    // 代理抖动 / 外发超时：inconclusive=true，绝不触发销毁 Quick Tunnel
    const timeoutRes = await verifyRemoteAccessGatewayDetailed('https://demo.trycloudflare.com', 'gw-123', {
      resolveProxy: async () => ({ proxyUrl: null }),
      fetch: (async () => {
        throw new Error('The operation timed out')
      }) as unknown as typeof fetch,
    })
    expect(timeoutRes).toEqual({ ok: false, inconclusive: true })

    const transient502 = await verifyRemoteAccessGatewayDetailed('https://demo.trycloudflare.com', 'gw-123', {
      resolveProxy: async () => ({ proxyUrl: null }),
      fetch: (async () => new Response('Bad Gateway', { status: 502 })) as unknown as typeof fetch,
    })
    expect(transient502).toEqual({ ok: false, inconclusive: true })

    // Cloudflare 530 明确代表隧道已死：inconclusive=false
    const dead530 = await verifyRemoteAccessGatewayDetailed('https://demo.trycloudflare.com', 'gw-123', {
      resolveProxy: async () => ({ proxyUrl: null }),
      fetch: (async () => new Response('Origin DNS error', { status: 530 })) as unknown as typeof fetch,
    })
    expect(dead530).toEqual({ ok: false, inconclusive: false })

    // gatewayId 不匹配：明确路由串台，inconclusive=false
    const mismatch = await verifyRemoteAccessGatewayDetailed('https://demo.trycloudflare.com', 'gw-123', {
      resolveProxy: async () => ({ proxyUrl: null }),
      fetch: (async () =>
        new Response(JSON.stringify({ status: 'ok', gatewayId: 'other-gw' }), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        })) as unknown as typeof fetch,
    })
    expect(mismatch).toEqual({ ok: false, inconclusive: false })
  })

  test('PublicAccessServer /verify 在手机有近期流量时走活跃流量短路，且同设备超 8 条连接自动驱逐最旧连接而非拒连', async () => {
    const dir = makeTempDir('mutark-pa-stab-')
    const distDir = makeTempDir('mutark-pa-stab-dist-')
    writeFileSync(path.join(distDir, 'index.html'), '<!doctype html><html><body>OK</body></html>')

    let probeState: { ok: boolean; inconclusive: boolean } = { ok: true, inconclusive: false }
    let probeCalls = 0
    const pa = new PublicAccessServer({
      storePath: path.join(dir, 'public-access-devices.json'),
      staticDistDir: distDir,
      resolveProxy: async () => ({ proxyUrl: null }),
      verifyGateway: async () => probeState.ok,
      verifyGatewayDetailed: async () => {
        probeCalls++
        return probeState
      },
      verifyPreviewToken: () => false,
      handleBusinessRequest: async () => new Response(JSON.stringify({ ok: true }), { headers: { 'content-type': 'application/json' } }),
      websocket: { open() {}, message() {}, close() {} },
    })

    const ORIGIN = 'https://stable-test.trycloudflare.com'
    const enabled = pa.enable(ORIGIN)
    const base = `http://127.0.0.1:${enabled.port}`

    try {
      // 1. 首次启动校验通过（记录 verifiedPublicUrl）
      const v1 = await pa.control(new Request('http://127.0.0.1/api/public-access/verify', { method: 'POST', body: '{}' }))
      expect(await v1.json()).toEqual({ ok: true, inconclusive: false })
      expect(probeCalls).toBe(1)

      // 2. 完成一次手机配对并产生真实请求刷新 lastSeenAt
      const pairCodeRes = await pa.control(new Request('http://127.0.0.1/api/public-access/pairing', { method: 'POST', body: '{}' }))
      const { secret } = (await pairCodeRes.json()) as { secret: string }
      const pairRes = await fetch(`${base}/api/public-access/pair`, {
        method: 'POST',
        headers: { Origin: ORIGIN, 'content-type': 'application/json' },
        body: JSON.stringify({ secret, name: 'Test iPhone', clientType: 'native' }),
      })
      const { id, claimSecret } = (await pairRes.json()) as { id: string; claimSecret: string }
      await pa.control(
        new Request('http://127.0.0.1/api/public-access/approve', {
          method: 'POST',
          body: JSON.stringify({ id }),
        }),
      )
      const claimRes = await fetch(`${base}/api/public-access/claim`, {
        method: 'POST',
        headers: { Origin: ORIGIN, 'content-type': 'application/json' },
        body: JSON.stringify({ id, claimSecret }),
      })
      const { token } = (await claimRes.json()) as { token: string }
      const apiRes = await fetch(`${base}/api/sessions`, {
        headers: { Origin: ORIGIN, Authorization: `Bearer ${token}` },
      })
      expect(apiRes.status).toBe(200)

      // 3. 即使此时本机外发探测超时，带 allowRecentTraffic=true 的定时巡检仍直接放行，不触发外发探测
      probeState = { ok: false, inconclusive: true }
      const v2 = await pa.control(
        new Request('http://127.0.0.1/api/public-access/verify', {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ allowRecentTraffic: true }),
        }),
      )
      expect(await v2.json()).toEqual({ ok: true, activeTraffic: true })
      expect(probeCalls).toBe(1)

      // 4. 同设备连续建立 10 条 WebSocket，第 9/10 条必须成功握手并驱逐最旧连接（而非 1008 锁死手机）
      const sockets: WebSocket[] = []
      const closedCodes: number[] = []
      try {
        for (let i = 0; i < 10; i++) {
          const ws = new WebSocket(`ws://127.0.0.1:${enabled.port}/ws/sess-${i}`, {
            headers: { Origin: ORIGIN, Authorization: `Bearer ${token}` },
          } as unknown as string[])
          await new Promise<void>((resolve, reject) => {
            const t = setTimeout(() => reject(new Error(`ws-${i} open timeout`)), 3000)
            ws.onopen = () => {
              clearTimeout(t)
              resolve()
            }
            ws.onerror = () => {
              clearTimeout(t)
              reject(new Error(`ws-${i} error`))
            }
          })
          ws.onclose = ev => {
            closedCodes.push(ev.code)
          }
          sockets.push(ws)
        }
        await new Promise(r => setTimeout(r, 80))
        // 前 2 条最旧连接被 4000 驱逐，后 8 条（含最新 2 条）保持 OPEN
        expect(closedCodes.filter(c => c === 4000).length).toBeGreaterThanOrEqual(2)
        expect(sockets[8]!.readyState).toBe(WebSocket.OPEN)
        expect(sockets[9]!.readyState).toBe(WebSocket.OPEN)
      } finally {
        for (const ws of sockets) {
          try { ws.close() } catch { /* ignore */ }
        }
      }
    } finally {
      pa.disable()
    }
  })

  test('PublicAccessManager 定时健康检查：inconclusive 绝不销毁 Quick Tunnel，明确死链需连续 2 轮才重建', async () => {
    const dir = makeTempDir('mutark-pam-hc-')
    let tunnelStarts = 0
    let verifyReply: { ok: boolean; inconclusive?: boolean } = { ok: true, inconclusive: false }
    let verifyCount = 0

    const makeFakeTunnel = (url: string): CloudflareTunnel => ({
      url,
      async publishedRoutes() { return null },
      async stop() {},
      onExit() { return () => {} },
    })

    const mgr = new PublicAccessManager({
      directory: dir,
      backend: {
        async request<T>(route: string) {
          if (route === '/network') return { proxyUrl: null } as T
          if (route === '/enable') {
            return { enabled: true, port: DEFAULT_PUBLIC_ACCESS_PORT, publicUrl: `https://t${tunnelStarts}.trycloudflare.com`, pending: [], devices: [] } as T
          }
          if (route === '/origin') {
            return { enabled: true, port: DEFAULT_PUBLIC_ACCESS_PORT, publicUrl: `https://t${tunnelStarts}.trycloudflare.com`, pending: [], devices: [] } as T
          }
          if (route === '/verify') {
            verifyCount++
            // 首次建连（verifyCount === 1）放行；后续巡检返回当前 verifyReply
            if (verifyCount === 1) return { ok: true, inconclusive: false } as T
            return verifyReply as T
          }
          if (route === '/disable') return { enabled: false, port: null, publicUrl: null, pending: [], devices: [] } as T
          return {} as T
        },
      },
      startTunnel: async () => {
        tunnelStarts++
        return makeFakeTunnel(`https://t${tunnelStarts}.trycloudflare.com`)
      },
      powerSaveBlocker: { start: () => 1, stop: () => true },
      healthCheckIntervalMs: 30,
      healthVerifyWaitsMs: [0],
      healthRecheckDelayMs: 30,
    })

    try {
      // 1. 开启进入 online，随后模拟持续 inconclusive（如本机代理超时）
      verifyReply = { ok: false, inconclusive: true }
      const st = await mgr.start(PUBLIC_ACCESS_CONSENT_VERSION)
      expect(st.state).toBe('online')
      expect(tunnelStarts).toBe(1)

      // 等待多轮健康检查：inconclusive 绝不能销毁 Quick Tunnel 或换域名
      await new Promise(r => setTimeout(r, 140))
      expect(mgr.getStatus().state).toBe('online')
      expect(tunnelStarts).toBe(1)
      expect(verifyCount).toBeGreaterThanOrEqual(3)

      // 2. 改为明确失败（如 530），连续 2 轮失败后才真正重建隧道
      verifyReply = { ok: false, inconclusive: false }
      const startRebuildWait = Date.now()
      while (tunnelStarts < 2 && Date.now() - startRebuildWait < 2000) {
        await new Promise(r => setTimeout(r, 25))
      }
      expect(tunnelStarts).toBeGreaterThanOrEqual(2)
    } finally {
      await mgr.dispose()
    }
  })

  test('无痕浏览兼容：POST /api/public-access/ws-ticket 支持无 Cookie WS 升级、单次原子消费、会话绑定与撤销即时作废', async () => {
    const dir = makeTempDir('mutark-pa-wst-')
    const distDir = makeTempDir('mutark-pa-wst-dist-')
    writeFileSync(path.join(distDir, 'index.html'), '<!doctype html><html><body>OK</body></html>')

    const pa = new PublicAccessServer({
      storePath: path.join(dir, 'public-access-devices.json'),
      staticDistDir: distDir,
      resolveProxy: async () => ({ proxyUrl: null }),
      verifyGateway: async () => true,
      verifyPreviewToken: () => false,
      handleBusinessRequest: async () => new Response(JSON.stringify({ ok: true }), { headers: { 'content-type': 'application/json' } }),
      websocket: { open() {}, message() {}, close() {} },
    })

    const ORIGIN = 'https://incognito-test.trycloudflare.com'
    const enabled = pa.enable(ORIGIN)
    const base = `http://127.0.0.1:${enabled.port}`

    try {
      // 1. 浏览器配对并获得 HttpOnly Cookie
      const pairCodeRes = await pa.control(new Request('http://127.0.0.1/api/public-access/pairing', { method: 'POST', body: '{}' }))
      const { secret } = (await pairCodeRes.json()) as { secret: string }
      const pairRes = await fetch(`${base}/api/public-access/pair`, {
        method: 'POST',
        headers: { Origin: ORIGIN, 'content-type': 'application/json' },
        body: JSON.stringify({ secret, name: 'Safari Private' }),
      })
      const { id, claimSecret } = (await pairRes.json()) as { id: string; claimSecret: string }
      await pa.control(new Request('http://127.0.0.1/api/public-access/approve', { method: 'POST', body: JSON.stringify({ id }) }))
      const claimRes = await fetch(`${base}/api/public-access/claim`, {
        method: 'POST',
        headers: { Origin: ORIGIN, 'content-type': 'application/json' },
        body: JSON.stringify({ id, claimSecret }),
      })
      const cookiePair = (claimRes.headers.get('set-cookie') ?? '').split(';')[0]!
      expect(cookiePair).toContain('__Host-mutark-remote=')

      // 未鉴权请求 ws-ticket 必须返回 401
      const unauthTicket = await fetch(`${base}/api/public-access/ws-ticket`, {
        method: 'POST',
        headers: { Origin: ORIGIN, 'content-type': 'application/json' },
        body: JSON.stringify({ sessionId: 'sess-priv' }),
      })
      expect(unauthTicket.status).toBe(401)

      // 2. 通过普通同源 fetch（携带 Cookie）换取 30 秒一次性 WS 票据
      const ticketRes = await fetch(`${base}/api/public-access/ws-ticket`, {
        method: 'POST',
        headers: { Origin: ORIGIN, Cookie: cookiePair, 'content-type': 'application/json' },
        body: JSON.stringify({ sessionId: 'sess-priv' }),
      })
      expect(ticketRes.status).toBe(200)
      const { ticket } = (await ticketRes.json()) as { ticket: string; expiresAt: number }
      expect(ticket.startsWith('wst_')).toBe(true)

      // 3. 模拟无痕浏览 WS 握手丢弃 Cookie：不传 Cookie 头，仅带 wsTicket 成功建立 WS
      const ws = new WebSocket(`ws://127.0.0.1:${enabled.port}/ws/sess-priv?wsTicket=${encodeURIComponent(ticket)}`, {
        headers: { Origin: ORIGIN },
      } as unknown as string[])
      await new Promise<void>((resolve, reject) => {
        const t = setTimeout(() => reject(new Error('ws-ticket open timeout')), 3000)
        ws.onopen = () => {
          clearTimeout(t)
          resolve()
        }
        ws.onerror = () => {
          clearTimeout(t)
          reject(new Error('ws-ticket open error'))
        }
      })
      expect(ws.readyState).toBe(WebSocket.OPEN)
      ws.close()

      // 4. 同一票据不可二次复用（升级请求返回 401）
      const replayRes = await fetch(`${base}/ws/sess-priv?wsTicket=${encodeURIComponent(ticket)}`, {
        headers: { Origin: ORIGIN },
      })
      expect(replayRes.status).toBe(401)

      // 5. 绑定到 sess-a 的票据用于 sess-b 时被拒并销毁
      const ticketRes2 = await fetch(`${base}/api/public-access/ws-ticket`, {
        method: 'POST',
        headers: { Origin: ORIGIN, Cookie: cookiePair, 'content-type': 'application/json' },
        body: JSON.stringify({ sessionId: 'sess-a' }),
      })
      const { ticket: ticket2 } = (await ticketRes2.json()) as { ticket: string }
      const wrongSidRes = await fetch(`${base}/ws/sess-b?wsTicket=${encodeURIComponent(ticket2)}`, {
        headers: { Origin: ORIGIN },
      })
      expect(wrongSidRes.status).toBe(401)

      // 6. 撤销设备立即作废未消费票据
      const ticketRes3 = await fetch(`${base}/api/public-access/ws-ticket`, {
        method: 'POST',
        headers: { Origin: ORIGIN, Cookie: cookiePair, 'content-type': 'application/json' },
        body: JSON.stringify({ sessionId: 'sess-c' }),
      })
      const { ticket: ticket3 } = (await ticketRes3.json()) as { ticket: string }
      await pa.control(new Request('http://127.0.0.1/api/public-access/revoke', { method: 'POST', body: JSON.stringify({ id }) }))
      const afterRevokeRes = await fetch(`${base}/ws/sess-c?wsTicket=${encodeURIComponent(ticket3)}`, {
        headers: { Origin: ORIGIN },
      })
      expect(afterRevokeRes.status).toBe(401)
    } finally {
      pa.disable()
    }
  })
})
