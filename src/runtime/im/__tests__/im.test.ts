import { describe, expect, test, afterEach } from 'bun:test'
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { ImConfigStore, getImConfigPath } from '../configStore.js'
import { ImAdapterSupervisor } from '../supervisor.js'
import { handleImAdaptersHttp } from '../../server/imAdaptersApi.js'
import {
  convertMarkdownTablesToBullets,
  splitMessage,
  splitMessageByBytes,
  utf8Length,
} from '../common/format.js'
import {
  parseAskUserTextReply,
  parsePermissionTextReply,
  parsePermitCallbackData,
  parsePlanApprovalTextReply,
} from '../common/permission.js'
import { ImageBlockWatcher, loadSafeOutboundImage } from '../common/attachments.js'
import { ImSelectionState } from '../common/selection.js'
import { assertFeishuVerificationUrl, encodeFeishuAddons } from '../qrAuth/feishu.js'
import { buildSlackCreateAppUrl, buildSlackManifestJson } from '../qrAuth/slackManifest.js'
import { MessageDedup } from '../common/dedup.js'
import { extractQqPayload } from '../platforms/qq.js'
import { PairingGate } from '../common/pairing.js'

const tempDirs: string[] = []
function makeTempDir(): string {
  const dir = mkdtempSync(join(tmpdir(), 'mutark-im-test-'))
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

describe('ImConfigStore encryption, masking, and pairing', () => {
  test('encrypts secrets on disk and preserves secrets when masked values are sent back', async () => {
    const dir = makeTempDir()
    const store = new ImConfigStore(dir)

    await store.updateConfig({
      feishu: {
        appId: 'cli_a1b2c3',
        appSecret: 'super-secret-value-9876',
        domain: 'feishu',
        streamingCard: true,
      },
    })

    // 磁盘文件不可出现明文密钥
    const rawOnDisk = readFileSync(getImConfigPath(dir), 'utf8')
    expect(rawOnDisk).not.toContain('super-secret-value-9876')

    // 返回给前端的值必须脱敏
    const masked = await store.getMaskedConfig()
    expect(masked.feishu?.appId).toBe('cli_a1b2c3')
    expect(masked.feishu?.appSecret).toBe('****9876')

    // 前端带回掩码更新其它字段时，真实密钥必须保留
    await store.updateConfig({
      feishu: {
        appSecret: '****9876',
        domain: 'lark',
      },
    })
    const decrypted = store.readDecryptedSync()
    expect(decrypted.feishu?.appSecret).toBe('super-secret-value-9876')
    expect(decrypted.feishu?.domain).toBe('lark')
  })

  test('generates safe 6-char pairing code and enforces single-use consumption', async () => {
    const dir = makeTempDir()
    const store = new ImConfigStore(dir)

    const { pairing } = await store.rotatePairingCode()
    expect(pairing.code).toMatch(/^[ABCDEFGHJKMNPQRSTUVWXYZ23456789]{6}$/)

    // 错码失败
    const wrong = await store.consumePairingCode('feishu', 'ZZZZZZ', {
      userId: 'ou_1',
      displayName: 'Alice',
      pairedAt: Date.now(),
    })
    expect(wrong).toEqual({ ok: false, reason: 'mismatch' })

    // 正确码成功并写入 pairedUsers
    const ok = await store.consumePairingCode('feishu', pairing.code!, {
      userId: 'ou_1',
      displayName: 'Alice',
      pairedAt: Date.now(),
    })
    expect(ok).toEqual({ ok: true })

    // 单次使用后再次使用返回 none
    const reuse = await store.consumePairingCode('feishu', pairing.code!, {
      userId: 'ou_2',
      displayName: 'Bob',
      pairedAt: Date.now(),
    })
    expect(reuse).toEqual({ ok: false, reason: 'none' })

    // 验证已配对用户存在且可解绑
    const cfgAfter = store.readDecryptedSync()
    expect(cfgAfter.feishu?.pairedUsers?.length).toBe(1)
    expect(cfgAfter.feishu?.pairedUsers?.[0]?.userId).toBe('ou_1')

    const afterRemove = await store.removePairedUser('feishu', 'ou_1')
    expect(afterRemove.feishu?.pairedUsers?.length).toBe(0)
  })
})

describe('IM formatters and message splitting', () => {
  test('splitMessage preserves emoji surrogate pairs', () => {
    const emojiStr = '🚀'.repeat(60) // length 120 UTF-16 code units
    const chunks = splitMessage(emojiStr, 71)
    expect(chunks.length).toBeGreaterThan(1)
    for (const c of chunks) {
      // 无孤立高/低代理项
      expect(c).toBe(Buffer.from(c, 'utf8').toString('utf8'))
    }
    expect(chunks.join('')).toBe(emojiStr)
  })

  test('splitMessageByBytes respects strict UTF-8 byte budget', () => {
    const chinese = '你好世界，测试企业微信字节切分。'.repeat(30)
    const chunks = splitMessageByBytes(chinese, 120)
    expect(chunks.length).toBeGreaterThan(3)
    for (const c of chunks) {
      expect(utf8Length(c)).toBeLessThanOrEqual(120)
    }
  })

  test('convertMarkdownTablesToBullets converts GFM tables but preserves fenced code blocks', () => {
    const md = [
      '| 平台 | 状态 |',
      '| --- | --- |',
      '| 飞书 | 在线 |',
      '| 钉钉 | 重连中 |',
      '',
      '```md',
      '| keep | code |',
      '| --- | --- |',
      '| raw | table |',
      '```',
    ].join('\n')
    const out = convertMarkdownTablesToBullets(md)
    expect(out).toContain('• 平台: 飞书 | 状态: 在线')
    expect(out).toContain('• 平台: 钉钉 | 状态: 重连中')
    expect(out).toContain('| keep | code |')
  })
})

describe('Permission, AskUser, and PlanApproval parsers', () => {
  test('parses callback payloads and text shortcuts', () => {
    expect(parsePermitCallbackData('permit:req-1:yes')).toEqual({
      requestId: 'req-1',
      allowed: true,
    })
    expect(parsePermitCallbackData('permit:req-1:always')).toEqual({
      requestId: 'req-1',
      allowed: true,
      alwaysAllow: true,
    })
    expect(parsePermitCallbackData('permit:req-1:no')?.allowed).toBe(false)

    expect(parsePermissionTextReply('1', ['r1', 'r2'])).toEqual({ requestId: 'r1', allowed: true })
    expect(parsePermissionTextReply('永久允许', ['r1'])).toEqual({
      requestId: 'r1',
      allowed: true,
      alwaysAllow: true,
    })
    expect(parsePermissionTextReply('/deny r2 危险命令', ['r1', 'r2'])).toEqual({
      requestId: 'r2',
      allowed: false,
      denyMessage: '危险命令',
    })
  })

  test('parses AskUser options and PlanApproval feedback', () => {
    const ask = parseAskUserTextReply('1, 3', {
      requestId: 'q1',
      questions: [
        {
          question: '选择要接入的平台',
          options: [{ label: '飞书' }, { label: '钉钉' }, { label: 'Telegram' }],
          multiSelect: true,
        },
      ],
    })
    expect(ask.answers).toEqual([{ question: '选择要接入的平台', answer: '飞书, Telegram' }])

    expect(parsePlanApprovalTextReply('同意')).toEqual({ approved: true })
    expect(parsePlanApprovalTextReply('请先补上单元测试')).toEqual({
      approved: false,
      feedback: '请先补上单元测试',
    })
  })
})

describe('Attachments boundary, selection pagination, dedup, and QR security', () => {
  test('ImageBlockWatcher & loadSafeOutboundImage enforce workDir boundary', () => {
    const dir = makeTempDir()
    const outsideDir = makeTempDir()
    const insideImg = join(dir, 'preview.png')
    const outsideImg = join(outsideDir, 'secret.png')
    writeFileSync(insideImg, Buffer.from([0x89, 0x50, 0x4e, 0x47]))
    writeFileSync(outsideImg, Buffer.from([0x89, 0x50, 0x4e, 0x47]))

    const watcher = new ImageBlockWatcher()
    const hits = watcher.push('结果截图：![ok](preview.png) 和 ![remote](https://example.com/a.png)')
    expect(hits.length).toBe(1)
    expect(hits[0]!.source).toBe('preview.png')

    const loaded = loadSafeOutboundImage('preview.png', dir)
    expect(loaded?.mime).toBe('image/png')
    expect(loaded?.buffer.byteLength).toBe(4)

    // 路径穿越必须拒绝
    expect(loadSafeOutboundImage(outsideImg, dir)).toBeNull()
  })

  test('ImSelectionState paginates and consumes choices cleanly', () => {
    const sel = new ImSelectionState()
    const projects = Array.from({ length: 10 }, (_, i) => ({
      projectPath: `/proj/${i + 1}`,
      realPath: `/proj/${i + 1}`,
      projectName: `proj-${i + 1}`,
      modifiedAt: new Date().toISOString(),
      sessionCount: i,
    }))
    const page1 = sel.openProjects('chat1', projects)
    expect(page1).toContain('第 1/2 页')
    const page2 = sel.tryConsume('chat1', '下一页')
    expect(page2?.type).toBe('page')
    if (page2?.type === 'page') expect(page2.message).toContain('第 2/2 页')
    const picked = sel.tryConsume('chat1', '10')
    expect(picked?.type).toBe('project')
    if (picked?.type === 'project') expect(picked.project.projectName).toBe('proj-10')
    expect(sel.hasPending('chat1')).toBe(false)
  })

  test('MessageDedup releases key on failure and commits on success', () => {
    const d = new MessageDedup()
    expect(d.tryAcquire('k1')).toBe(true)
    expect(d.tryAcquire('k1')).toBe(false)
    d.release('k1')
    expect(d.tryAcquire('k1')).toBe(true)
    d.commit('k1')
    expect(d.tryAcquire('k1')).toBe(false)
  })

  test('Feishu URL allowlist blocks phishing hosts & Slack manifest includes Socket Mode', () => {
    expect(() => assertFeishuVerificationUrl('https://evil.example.com/oauth')).toThrow()
    expect(assertFeishuVerificationUrl('https://accounts.feishu.cn/oauth/confirm').hostname).toBe(
      'accounts.feishu.cn',
    )
    expect(encodeFeishuAddons({ preset: false }).length).toBeGreaterThan(5)

    const manifest = JSON.parse(buildSlackManifestJson('Mutark'))
    expect(manifest.settings.socket_mode_enabled).toBe(true)
    expect(buildSlackCreateAppUrl('Mutark')).toContain('manifest_json=')
  })

  test('handleImAdaptersHttp blocks non-local-desktop access with 403', async () => {
    const dir = makeTempDir()
    const store = new ImConfigStore(dir)
    const supervisor = new ImAdapterSupervisor({
      configStore: store,
      getServerBaseUrl: () => 'http://127.0.0.1:17456',
      authToken: '',
      isCompiledRuntime: false,
    })
    const req = new Request('http://127.0.0.1:17456/api/adapters')
    const url = new URL(req.url)

    const lanBlocked = await handleImAdaptersHttp(req, url, {}, store, supervisor, 'lan-h5')
    expect(lanBlocked?.status).toBe(403)
    const remoteBlocked = await handleImAdaptersHttp(req, url, {}, store, supervisor, 'remote-gateway')
    expect(remoteBlocked?.status).toBe(403)

    const desktopOk = await handleImAdaptersHttp(req, url, {}, store, supervisor, 'local-desktop')
    expect(desktopOk?.status).toBe(200)

    const bootReq = new Request('http://127.0.0.1:17456/api/adapters/bootstrap')
    const bootRes = await handleImAdaptersHttp(bootReq, new URL(bootReq.url), {}, store, supervisor, 'local-desktop')
    expect(bootRes?.status).toBe(200)
    const bootJson = (await bootRes!.json()) as { config: unknown; platforms: unknown[] }
    expect(Array.isArray(bootJson.platforms)).toBe(true)
    expect(bootJson.platforms.length).toBe(7)
  })

  test('extractQqPayload handles QQBotInboundMessage (author/senderId, c2c, voice ASR, filters group & bot)', () => {
    const c2c = extractQqPayload({
      kind: 'c2c',
      senderId: 'legacy_uid',
      author: { id: 'openid_123', name: 'Mikhail', isBot: false },
      content: '你好 Mutark',
      messageId: 'msg_001',
      timestamp: '2026-12-28T07:00:00Z',
      attachments: [
        { content_type: 'voice/silk', url: 'https://cdn.qq.com/v1', asr_refer_text: '语音转文字内容' },
        { content_type: 'image/png', url: 'https://cdn.qq.com/img1.png', filename: 'a.png' },
      ],
    })
    expect(c2c).not.toBeNull()
    expect(c2c?.chatId).toBe('openid_123')
    expect(c2c?.userId).toBe('openid_123')
    expect(c2c?.displayName).toBe('Mikhail')
    expect(c2c?.messageId).toBe('msg_001')
    expect(c2c?.dedupKey).toBe('qq:msg_001')
    expect(c2c?.text).toBe('你好 Mutark\n语音转文字内容')
    expect(c2c?.attachments.length).toBe(1)
    expect(c2c?.attachments[0]?.filename).toBe('a.png')

    // 群聊消息和机器人自身消息必须过滤
    expect(
      extractQqPayload({
        kind: 'group',
        senderId: 'u1',
        author: { id: 'u1' },
        content: 'hi',
        messageId: 'm2',
        timestamp: '',
      }),
    ).toBeNull()
    expect(
      extractQqPayload({
        kind: 'c2c',
        senderId: 'bot1',
        author: { id: 'bot1', isBot: true },
        content: 'echo',
        messageId: 'm3',
        timestamp: '',
      }),
    ).toBeNull()
  })

  test('PairingGate accepts both /pair <code> and bare 6-char pairing codes', () => {
    const gate = new PairingGate('qq', 'http://127.0.0.1:17456')
    expect(gate.parsePairCommand('/pair 9y9psr')).toBe('9Y9PSR')
    expect(gate.parsePairCommand('配对 abcd23')).toBe('ABCD23')
    expect(gate.parseBarePairingCode('9y9psr')).toBe('9Y9PSR')
    expect(gate.parseBarePairingCode('你好世界')).toBeNull()
    expect(gate.parseBarePairingCode('hello world')).toBeNull()
  })
})
