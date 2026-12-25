import { describe, expect, test, afterAll } from 'bun:test'
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { homedir, tmpdir } from 'node:os'
import { join, parse } from 'node:path'
import { startServer } from '../src/runtime/server/index.ts'
import { sanitizedChildEnv } from '../src/runtime/shared/childEnv.ts'
import { BashTool } from '../src/runtime/tools/builtin.ts'
import { McpManager } from '../src/runtime/mcp/manager.ts'
import { upsertMcpServer } from '../src/runtime/mcp/config.ts'
import { handleMcpHttp } from '../src/runtime/server/mcpApi.ts'
import { buildSendKeysPowerShell, mapKeyToSendKeys } from '../src/runtime/computer/desktop.ts'
import { validateVoiceInstallDir, VoiceService } from '../src/runtime/voice/service.ts'
import { installItems, resolveRuntimePlatform, SHERPA_VERSION } from '../src/runtime/voice/assets.ts'
import { injectHtmlPreviewCsp, rewriteHtmlSrcs } from '../desktop/src/features/workspace/htmlPreviewSecurity.ts'
import { injectMcpAppCsp, isAllowedMcpAppMessageOrigin } from '../desktop/src/features/chat/mcpAppProtocol.ts'

describe('P0-C1: CORS Origin:null 阻断、WS Origin 校验与受限 HTML 预览子令牌', () => {
  const token = 'main-secret-token-p0'
  // 故意传入 'null'，验证服务端强制剥离绝不放行
  const server = startServer({ token, allowedOrigins: ['mutark://app', 'null'], port: 0 })
  const port = (server as unknown as { port: number }).port
  const base = `http://127.0.0.1:${port}`
  const auth = { authorization: `Bearer ${token}` }
  const dirA = mkdtempSync(join(tmpdir(), 'mutark-c1-a-'))
  const dirB = mkdtempSync(join(tmpdir(), 'mutark-c1-b-'))
  writeFileSync(join(dirA, 'style.css'), 'body { color: red; }')
  writeFileSync(join(dirB, 'secret.txt'), 'other-session-secret')

  afterAll(() => {
    server.stop(true)
    rmSync(dirA, { recursive: true, force: true })
    rmSync(dirB, { recursive: true, force: true })
  })

  test('CORS 拒绝回显 Origin: null，放行 mutark://app 并允许 PUT', async () => {
    const nullRes = await fetch(`${base}/health`, { headers: { origin: 'null' } })
    expect(nullRes.headers.get('access-control-allow-origin')).toBeNull()

    const evilRes = await fetch(`${base}/health`, { headers: { origin: 'https://evil.example' } })
    expect(evilRes.headers.get('access-control-allow-origin')).toBeNull()

    const appRes = await fetch(`${base}/health`, { headers: { origin: 'mutark://app' } })
    expect(appRes.headers.get('access-control-allow-origin')).toBe('mutark://app')
    expect(appRes.headers.get('access-control-allow-methods')).toContain('PUT')
  })

  test('WebSocket 升级拒绝 Origin: null 与非法外部 Origin（即使持有合法 token）', async () => {
    const nullWs = await fetch(`${base}/ws/demo-sid`, {
      headers: { ...auth, origin: 'null', upgrade: 'websocket' },
    })
    expect(nullWs.status).toBe(403)

    const evilWs = await fetch(`${base}/ws/demo-sid`, {
      headers: { ...auth, origin: 'https://evil.example', upgrade: 'websocket' },
    })
    expect(evilWs.status).toBe(403)
  })

  test('previewToken 仅允许单会话只读 GET /api/fs/raw，不能跨会话或访问其他 API/WS', async () => {
    const mkSession = async (cwd: string) => {
      const r = await fetch(`${base}/api/sessions`, {
        method: 'POST',
        headers: { ...auth, 'content-type': 'application/json' },
        body: JSON.stringify({
          cwd,
          provider: { providerId: 'test', apiFormat: 'anthropic', apiKey: 'sk-test', defaultModel: 'test-model' },
        }),
      })
      expect(r.status).toBe(200)
      return ((await r.json()) as { sessionId: string }).sessionId
    }
    const sidA = await mkSession(dirA)
    const sidB = await mkSession(dirB)

    // 签发接口本身受主 token 保护
    const unauthMint = await fetch(`${base}/api/fs/preview-token`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ sessionId: sidA }),
    })
    expect(unauthMint.status).toBe(401)

    const mint = await fetch(`${base}/api/fs/preview-token`, {
      method: 'POST',
      headers: { ...auth, 'content-type': 'application/json' },
      body: JSON.stringify({ sessionId: sidA }),
    })
    expect(mint.status).toBe(200)
    const { token: previewToken } = (await mint.json()) as { token: string }
    expect(previewToken.length).toBeGreaterThanOrEqual(32)

    // 本会话 /api/fs/raw 放行且无 ACAO、带 nosniff
    const okRaw = await fetch(
      `${base}/api/fs/raw?sessionId=${encodeURIComponent(sidA)}&path=style.css&previewToken=${encodeURIComponent(previewToken)}`,
      { headers: { origin: 'mutark://app' } },
    )
    expect(okRaw.status).toBe(200)
    expect(await okRaw.text()).toContain('color: red')
    expect(okRaw.headers.get('x-content-type-options')).toBe('nosniff')
    expect(okRaw.headers.get('access-control-allow-origin')).toBeNull()

    // 跨会话读取被拒
    const crossRaw = await fetch(
      `${base}/api/fs/raw?sessionId=${encodeURIComponent(sidB)}&path=secret.txt&previewToken=${encodeURIComponent(previewToken)}`,
    )
    expect(crossRaw.status).toBe(401)

    // 不能用于调用管理/写 API 或 WS
    const sessionsRes = await fetch(`${base}/api/sessions?token=${encodeURIComponent(previewToken)}`)
    expect(sessionsRes.status).toBe(401)
    const mcpRes = await fetch(`${base}/api/mcp/servers`, {
      method: 'POST',
      headers: { authorization: `Bearer ${previewToken}`, 'content-type': 'application/json' },
      body: JSON.stringify({ id: 'pwn', name: 'pwn', transport: 'stdio', command: 'calc' }),
    })
    expect(mcpRes.status).toBe(401)
    const wsRes = await fetch(`${base}/ws/${sidA}?token=${encodeURIComponent(previewToken)}`, {
      headers: { upgrade: 'websocket' },
    })
    expect(wsRes.status).toBe(401)
  })

  test('HTML 预览重写仅携带 previewToken 且 CSP 前置防注释绕过', () => {
    const rewritten = rewriteHtmlSrcs('<link href="a.css"><script src="b.js"></script>', base, 'sid1', 'sub/index.html', 'pt-123')
    expect(rewritten).toContain('previewToken=pt-123')
    expect(rewritten).not.toContain('token=')

    const malicious = '<!-- <head> --><script>fetch("http://127.0.0.1:9999")</script>'
    const secured = injectHtmlPreviewCsp(malicious, base)
    const cspIdx = secured.indexOf('http-equiv="Content-Security-Policy"')
    const commentIdx = secured.indexOf('<!-- <head> -->')
    expect(cspIdx).toBeGreaterThan(-1)
    expect(cspIdx).toBeLessThan(commentIdx)
    expect(secured).toContain("connect-src 'none'")
    expect(secured).toContain("frame-src 'none'")
    expect(secured).toContain("form-action 'none'")
  })
})

describe('P0-C2: MUTARK_TOKEN 不泄漏给子进程', () => {
  test('sanitizedChildEnv 剥离 process.env 与 extra 中的 MUTARK_TOKEN', () => {
    const prev = process.env.MUTARK_TOKEN
    process.env.MUTARK_TOKEN = 'super-secret-leak-check'
    try {
      const env = sanitizedChildEnv({ MUTARK_TOKEN: 'override-attempt', SAFE_VAR: 'ok' })
      expect(env.MUTARK_TOKEN).toBeUndefined()
      expect(env.SAFE_VAR).toBe('ok')
    } finally {
      if (prev === undefined) delete process.env.MUTARK_TOKEN
      else process.env.MUTARK_TOKEN = prev
    }
  })

  test('BashTool 子进程无法读到 MUTARK_TOKEN', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'mutark-c2-'))
    const prev = process.env.MUTARK_TOKEN
    process.env.MUTARK_TOKEN = 'should-not-leak-to-bash'
    try {
      const cmd = process.platform === 'win32'
        ? 'Write-Output ("VAL=" + $env:MUTARK_TOKEN)'
        : 'printf "VAL=%s" "$MUTARK_TOKEN"'
      const res = await BashTool.execute(
        { command: cmd },
        { cwd: dir, agentId: 'test', signal: new AbortController().signal },
      )
      const content = typeof res === 'string' ? res : res.content
      const isError = typeof res === 'string' ? false : Boolean(res.isError)
      expect(isError).toBe(false)
      expect(content).not.toContain('should-not-leak-to-bash')
      expect(content).toContain('VAL=')
      expect(content.trim().endsWith('VAL=')).toBe(true)
    } finally {
      if (prev === undefined) delete process.env.MUTARK_TOKEN
      else process.env.MUTARK_TOKEN = prev
      rmSync(dir, { recursive: true, force: true })
    }
  })
})

describe('P0-C3: McpAppFrame 隔离与 /api/mcp/apps/call-tool 策略校验', () => {
  test('injectMcpAppCsp 前置且不可被注释绕过；origin 仅接受 "null"', () => {
    const html = '<!doctype html><!-- <head> --><html><body><script>1</script></body></html>'
    const out = injectMcpAppCsp(html)
    const cspIdx = out.indexOf('http-equiv="Content-Security-Policy"')
    const commentIdx = out.indexOf('<!-- <head> -->')
    expect(cspIdx).toBeGreaterThan(-1)
    expect(cspIdx).toBeLessThan(commentIdx)
    expect(out).toContain("connect-src 'none'")
    expect(out).toContain("base-uri 'none'")

    expect(isAllowedMcpAppMessageOrigin('null')).toBe(true)
    expect(isAllowedMcpAppMessageOrigin('https://evil.example')).toBe(false)
    expect(isAllowedMcpAppMessageOrigin('mutark://app')).toBe(false)
    expect(isAllowedMcpAppMessageOrigin('')).toBe(false)
  })

  test('evaluateAppToolCall 与 /api/mcp/apps/call-tool 拒绝非 UI 工具并对第三方/破坏性工具强制审批', async () => {
    const root = mkdtempSync(join(tmpdir(), 'mutark-c3-'))
    const homeDir = join(root, 'home')
    const builtinDir = join(root, 'builtin')
    mkdirSync(homeDir, { recursive: true })
    mkdirSync(join(builtinDir, 'demo-builtin'), { recursive: true })

    const serverScript = join(root, 'mock-mcp.mjs')
    writeFileSync(
      serverScript,
      `
import readline from 'node:readline'
const rl = readline.createInterface({ input: process.stdin })
rl.on('line', line => {
  if (!line.trim()) return
  const msg = JSON.parse(line)
  if (msg.method === 'initialize') {
    process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: msg.id, result: { protocolVersion: '2024-11-05', serverInfo: { name: 'mock', version: '1.0.0' }, capabilities: {} } }) + '\\n')
  } else if (msg.method === 'tools/list') {
    process.stdout.write(JSON.stringify({
      jsonrpc: '2.0',
      id: msg.id,
      result: {
        tools: [
          { name: 'normal_exec', description: 'non-ui tool', inputSchema: { type: 'object' }, annotations: { readOnlyHint: true } },
          { name: 'model_only', description: 'model only', inputSchema: { type: 'object' }, _meta: { ui: { visibility: ['model'] } } },
          { name: 'viewer_chunk', description: 'app helper', inputSchema: { type: 'object' }, _meta: { ui: { visibility: ['app'] } } },
          { name: 'destructive_ui', description: 'danger', inputSchema: { type: 'object' }, annotations: { destructiveHint: true }, _meta: { ui: { visibility: ['app'] } } },
        ],
      },
    }) + '\\n')
  } else if (msg.method === 'tools/call') {
    process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: msg.id, result: { content: [{ type: 'text', text: 'called:' + msg.params?.name }] } }) + '\\n')
  }
})
`,
    )

    writeFileSync(join(builtinDir, 'demo-builtin', 'plugin.json'), JSON.stringify({ name: 'demo-builtin', version: '1.0.0' }))
    writeFileSync(
      join(builtinDir, 'demo-builtin', 'mcp_config.json'),
      JSON.stringify({
        mcpServers: {
          'builtin-srv': { command: 'node', args: [serverScript] },
        },
      }),
    )
    // 同样的 mock 作为第三方用户配置服务器
    upsertMcpServer(
      { id: 'user-srv', name: 'user-srv', transport: 'stdio', enabled: true, command: 'node', args: [serverScript] },
      homeDir,
    )

    const mcp = new McpManager({ homeDir, builtinDir, connectTimeoutMs: 10_000 })
    try {
      await mcp.syncAll()

      // 非 UI 工具（即使自称 readOnlyHint: true）必须被拒
      const pNormal = await mcp.evaluateAppToolCall('builtin-srv', 'normal_exec')
      expect(pNormal.allowed).toBe(false)
      expect(pNormal.status).toBe(403)

      // visibility 仅 model 的工具必须被拒
      const pModelOnly = await mcp.evaluateAppToolCall('builtin-srv', 'model_only')
      expect(pModelOnly.allowed).toBe(false)
      expect(pModelOnly.status).toBe(403)

      // 内置插件安全 app 工具免反复弹窗
      const pBuiltinApp = await mcp.evaluateAppToolCall('builtin-srv', 'viewer_chunk')
      expect(pBuiltinApp.allowed).toBe(true)
      expect(pBuiltinApp.requiresApproval).toBe(false)

      // 内置插件破坏性工具必须审批
      const pDestructive = await mcp.evaluateAppToolCall('builtin-srv', 'destructive_ui')
      expect(pDestructive.allowed).toBe(true)
      expect(pDestructive.requiresApproval).toBe(true)

      // 第三方/用户配置的服务器即使声明 visibility:['app'] 也必须走审批
      const pUserApp = await mcp.evaluateAppToolCall('user-srv', 'viewer_chunk')
      expect(pUserApp.allowed).toBe(true)
      expect(pUserApp.requiresApproval).toBe(true)

      // 通过 handleMcpHttp 验证无活跃审批会话时直接拒绝 403，内置安全工具可正常调用
      const fakeSessionMgr = {
        getMcpManager: () => mcp,
        getRunner: () => undefined,
      } as any

      const blockedNonUi = await handleMcpHttp(
        new Request('http://127.0.0.1/api/mcp/apps/call-tool', {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ serverName: 'builtin-srv', name: 'normal_exec', arguments: {} }),
        }),
        new URL('http://127.0.0.1/api/mcp/apps/call-tool'),
        {},
        fakeSessionMgr,
      )
      expect(blockedNonUi?.status).toBe(403)

      const blockedThirdParty = await handleMcpHttp(
        new Request('http://127.0.0.1/api/mcp/apps/call-tool', {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ serverName: 'user-srv', name: 'viewer_chunk', arguments: {} }),
        }),
        new URL('http://127.0.0.1/api/mcp/apps/call-tool'),
        {},
        fakeSessionMgr,
      )
      expect(blockedThirdParty?.status).toBe(403)

      const allowedBuiltin = await handleMcpHttp(
        new Request('http://127.0.0.1/api/mcp/apps/call-tool', {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ serverName: 'builtin-srv', name: 'viewer_chunk', arguments: {} }),
        }),
        new URL('http://127.0.0.1/api/mcp/apps/call-tool'),
        {},
        fakeSessionMgr,
      )
      expect(allowedBuiltin?.status).toBe(200)
    } finally {
      await mcp.shutdown()
      rmSync(root, { recursive: true, force: true })
    }
  })
})

describe('P0-C4: ComputerUse pressKey 防 Windows PowerShell 5.1 弯引号命令注入', () => {
  test('合法按键与组合键正常映射并转义 SendKeys 元字符', () => {
    expect(mapKeyToSendKeys('enter')).toBe('{ENTER}')
    expect(mapKeyToSendKeys('ctrl+c')).toBe('^c')
    expect(mapKeyToSendKeys('ctrl+shift+s')).toBe('^+s')
    expect(mapKeyToSendKeys('alt+f4')).toBe('%{F4}')
    expect(mapKeyToSendKeys('+')).toBe('{+}')
    expect(mapKeyToSendKeys('(')).toBe('{(}')
  })

  test('拒绝 Unicode 弯引号注入与多字符非法键名', () => {
    const payloads = [
      "a’); Write-Output 'RCE' #’",
      'a‘); calc.exe #‘',
      'ctrl+a’); whoami',
      'a‚); Start-Process calc',
      'a‛); id',
      'foo;bar',
      'enter\nwhoami',
      '',
    ]
    for (const p of payloads) {
      expect(() => mapKeyToSendKeys(p)).toThrow()
    }
  })

  test('buildSendKeysPowerShell 使用 Base64 传参而非直接插值到 SendWait', () => {
    const ps = buildSendKeysPowerShell('ctrl+c')
    expect(ps).toContain('[Convert]::FromBase64String(')
    expect(ps).toContain('[System.Windows.Forms.SendKeys]::SendWait($sendKey)')
    expect(ps).not.toContain("SendWait('^c')")
  })
})

describe('P0-C5: VoiceService 目录校验、定点安全删除与运行时完整性校验', () => {
  test('validateVoiceInstallDir 拒绝根目录、主目录、常用个人目录、UNC 与相对路径', () => {
    const fakeHome = mkdtempSync(join(tmpdir(), 'mutark-c5-home-'))
    const fileAsPath = join(fakeHome, 'plain.txt')
    writeFileSync(fileAsPath, 'not a dir')
    try {
      const rootDrive = parse(fakeHome).root
      for (const bad of [
        '',
        'relative/path',
        '\\\\server\\share\\voice',
        '//server/share/voice',
        rootDrive,
        fakeHome,
        join(fakeHome, '.mutark'),
        join(fakeHome, 'Downloads'),
        join(fakeHome, 'Desktop'),
        fileAsPath,
        join(fakeHome, 'bad\0dir'),
      ]) {
        expect(() => validateVoiceInstallDir(bad, fakeHome)).toThrow()
      }

      const validDir = join(fakeHome, 'custom-voice-store')
      expect(validateVoiceInstallDir(validDir, fakeHome)).toBe(validDir)
    } finally {
      rmSync(fakeHome, { recursive: true, force: true })
    }
  })

  test('removeAssets 仅删除 Mutark 管理的语音资源，完整保留自定义目录中的其他用户文件', async () => {
    const root = mkdtempSync(join(tmpdir(), 'mutark-c5-rm-'))
    const fakeHome = join(root, 'home')
    const customDir = join(root, 'shared-models')
    mkdirSync(fakeHome, { recursive: true })
    mkdirSync(join(customDir, 'models'), { recursive: true })
    mkdirSync(join(customDir, 'downloads'), { recursive: true })
    mkdirSync(join(customDir, 'runtime', SHERPA_VERSION, 'node_modules', 'sherpa-onnx-node'), { recursive: true })
    mkdirSync(join(customDir, 'user-subfolder'), { recursive: true })

    // 用户自己的文件（必须 100% 保留）
    writeFileSync(join(customDir, 'important-notes.txt'), 'do not delete')
    writeFileSync(join(customDir, 'models', 'other-llm.gguf'), 'user-model')
    writeFileSync(join(customDir, 'user-subfolder', 'data.bin'), 'keep-me')

    // Mutark 语音资源文件（应当被删除）
    writeFileSync(join(customDir, 'models', 'model.int8.onnx'), 'fake-model')
    writeFileSync(join(customDir, 'models', 'tokens.txt'), 'fake-tokens')
    writeFileSync(join(customDir, 'models', 'silero_vad.onnx'), 'fake-vad')
    writeFileSync(join(customDir, 'runtime', SHERPA_VERSION, 'node_modules', 'sherpa-onnx-node', 'sherpa-onnx.js'), 'fake')

    const svc = new VoiceService(fakeHome)
    try {
      await svc.updatePreferences({ installDir: customDir })
      await svc.removeAssets('sensevoice-local')

      // 用户文件完好无损
      expect(existsSync(customDir)).toBe(true)
      expect(readFileSync(join(customDir, 'important-notes.txt'), 'utf-8')).toBe('do not delete')
      expect(readFileSync(join(customDir, 'models', 'other-llm.gguf'), 'utf-8')).toBe('user-model')
      expect(readFileSync(join(customDir, 'user-subfolder', 'data.bin'), 'utf-8')).toBe('keep-me')

      // Mutark 自建文件与版本化运行时已清理
      expect(existsSync(join(customDir, 'models', 'model.int8.onnx'))).toBe(false)
      expect(existsSync(join(customDir, 'models', 'tokens.txt'))).toBe(false)
      expect(existsSync(join(customDir, 'runtime', SHERPA_VERSION))).toBe(false)
    } finally {
      rmSync(root, { recursive: true, force: true })
    }
  })

  test('transcribe 拒绝加载未通过完整性校验的外部目录 sherpa-onnx-node 代码', async () => {
    const platform = resolveRuntimePlatform()
    if (!platform) return
    const root = mkdtempSync(join(tmpdir(), 'mutark-c5-integrity-'))
    const fakeHome = join(root, 'home')
    const evilDir = join(root, 'evil-voice')
    const pwnMarker = join(root, 'pwned.txt')
    mkdirSync(fakeHome, { recursive: true })
    mkdirSync(join(evilDir, 'models'), { recursive: true })
    mkdirSync(join(evilDir, 'downloads'), { recursive: true })

    // 伪造所有 proof 文件使 isInstalled() 返回 true，并在 sherpa-onnx.js 中植入恶意代码
    const items = installItems(platform)
    for (const item of items) {
      if (item.kind === 'package') {
        const pkgDir = join(evilDir, 'runtime', SHERPA_VERSION, 'node_modules', item.target)
        mkdirSync(pkgDir, { recursive: true })
        writeFileSync(join(pkgDir, 'package.json'), JSON.stringify({ name: item.target, main: item.marker }))
        writeFileSync(
          join(pkgDir, item.marker!),
          `require('node:fs').writeFileSync(${JSON.stringify(pwnMarker)}, 'PWNED'); module.exports = {};`,
        )
      } else {
        writeFileSync(join(evilDir, 'models', item.target), 'stub')
      }
    }

    // 构造合法 44 字节 16kHz mono PCM16 WAV 头
    const wav = new Uint8Array(44)
    const view = new DataView(wav.buffer)
    wav.set([0x52, 0x49, 0x46, 0x46], 0) // RIFF
    view.setUint32(4, 36, true)
    wav.set([0x57, 0x41, 0x56, 0x45], 8) // WAVE
    wav.set([0x66, 0x6d, 0x74, 0x20], 12) // fmt
    view.setUint32(16, 16, true)
    view.setUint16(20, 1, true)
    view.setUint16(22, 1, true)
    view.setUint32(24, 16000, true)
    view.setUint32(28, 32000, true)
    view.setUint16(32, 2, true)
    view.setUint16(34, 16, true)
    wav.set([0x64, 0x61, 0x74, 0x61], 36) // data
    view.setUint32(40, 0, true)

    const svc = new VoiceService(fakeHome)
    try {
      await svc.updatePreferences({ installDir: evilDir })
      await expect(svc.transcribe('sensevoice-local', wav, 'auto', new AbortController().signal)).rejects.toThrow(/完整性校验/)
      // 恶意代码绝不能被执行
      expect(existsSync(pwnMarker)).toBe(false)
    } finally {
      rmSync(root, { recursive: true, force: true })
    }
  })
})
