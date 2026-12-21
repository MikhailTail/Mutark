import { describe, test, expect, afterAll } from 'bun:test'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { assertSafeId } from '../src/runtime/plugins/registry.ts'
import { assertPublicHttpUrl, truncateOutput } from '../src/runtime/tools/builtin.ts'
import { startServer } from '../src/runtime/server/index.ts'

describe('插件标识校验 assertSafeId', () => {
  test('合法标识通过', () => {
    expect(assertSafeId('my-plugin_1.0')).toBe('my-plugin_1.0')
  })

  test('路径穿越与非法字符被拒绝', () => {
    for (const bad of ['..', '.', '../etc', 'a/b', 'a\\b', 'a b', '', 'x'.repeat(65), '插件']) {
      expect(() => assertSafeId(bad)).toThrow()
    }
  })
})

describe('WebFetch SSRF 防护 assertPublicHttpUrl', () => {
  test('非 http(s) 协议被拒绝', async () => {
    await expect(assertPublicHttpUrl('file:///etc/passwd')).rejects.toThrow()
    await expect(assertPublicHttpUrl('ftp://example.com/a')).rejects.toThrow()
  })

  test('回环与私网地址被拒绝', async () => {
    for (const u of [
      'http://127.0.0.1/',
      'http://localhost/admin',
      'http://169.254.169.254/latest/meta-data',
      'http://10.0.0.1/',
      'http://192.168.1.1/',
      'http://[::1]/',
    ]) {
      await expect(assertPublicHttpUrl(u)).rejects.toThrow()
    }
  })

  test('公网地址通过', async () => {
    const u = await assertPublicHttpUrl('https://example.com/docs')
    expect(u.hostname).toBe('example.com')
  })
})

describe('输出截断 truncateOutput', () => {
  test('超限输出被截断并保留头尾', () => {
    const out = truncateOutput('a'.repeat(40_000) + 'TAIL', 30_000)
    expect(out.length).toBeLessThan(40_000)
    expect(out).toContain('已省略')
    expect(out.endsWith('TAIL')).toBe(true)
  })

  test('未超限原样返回', () => {
    expect(truncateOutput('short', 30_000)).toBe('short')
  })
})

describe('runtime API 鉴权', () => {
  const token = 'test-token-abc'
  const server = startServer({ token, port: 0 })
  const port = (server as unknown as { port: number }).port
  const base = `http://127.0.0.1:${port}`

  afterAll(() => {
    server.stop(true)
  })

  test('/health 免鉴权', async () => {
    const res = await fetch(`${base}/health`)
    expect(res.status).toBe(200)
  })

  test('无 token 访问 API 返回 401', async () => {
    const res = await fetch(`${base}/api/sessions`)
    expect(res.status).toBe(401)
  })

  test('Bearer token 通过', async () => {
    const res = await fetch(`${base}/api/sessions`, { headers: { authorization: `Bearer ${token}` } })
    expect(res.status).toBe(200)
  })

  test('错误 token 返回 401', async () => {
    const res = await fetch(`${base}/api/sessions`, { headers: { authorization: 'Bearer wrong-token' } })
    expect(res.status).toBe(401)
  })

  test('WebSocket 无 token 升级被拒绝', async () => {
    const res = await fetch(`${base}/ws/some-session`, { headers: { upgrade: 'websocket' } })
    expect(res.status).toBe(401)
  })
})

describe('fs raw 大小上限', () => {
  const token = 'fs-token'
  const server = startServer({ token, port: 0 })
  const port = (server as unknown as { port: number }).port
  const base = `http://127.0.0.1:${port}`
  const dir = mkdtempSync(join(tmpdir(), 'mutark-fsraw-'))
  const auth = { authorization: `Bearer ${token}` }

  afterAll(() => {
    server.stop(true)
    rmSync(dir, { recursive: true, force: true })
  })

  test('超限文件返回 413', async () => {
    const created = await fetch(`${base}/api/sessions`, {
      method: 'POST',
      headers: { ...auth, 'content-type': 'application/json' },
      body: JSON.stringify({
        cwd: dir,
        provider: { providerId: 'test', apiFormat: 'anthropic', apiKey: 'sk-test', defaultModel: 'test-model' },
      }),
    })
    expect(created.status).toBe(200)
    const { sessionId } = (await created.json()) as { sessionId: string }
    const big = join(dir, 'big.bin')
    await Bun.write(big, new Uint8Array(5 * 1024 * 1024 + 1))
    const url = `${base}/api/fs/raw?sessionId=${encodeURIComponent(sessionId)}&path=${encodeURIComponent(big)}`
    const res = await fetch(url, { headers: auth })
    expect(res.status).toBe(413)
  })
})
