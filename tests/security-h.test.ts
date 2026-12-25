import { describe, expect, test, afterAll } from 'bun:test'
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import {
  assertPublicHttpUrl,
  detectCwdEscape,
  detectCwdEscapeRisk,
  isBlockedIPv6,
} from '../src/runtime/tools/builtin.ts'
import { clearSecretCacheForTests, decryptSecret, encryptSecret } from '../src/runtime/persist/secret.ts'
import { getRuntimeSettingsPath, loadRuntimeSettings, saveRuntimeSettings } from '../src/runtime/persist/runtimeSettings.ts'
import { loadTasks, saveTasks, type ScheduledTask } from '../src/runtime/scheduled/store.ts'
import {
  getMcpConfigPath,
  loadMcpServers,
  maskMcpServerSecrets,
  MCP_SECRET_MASK,
  upsertMcpServer,
} from '../src/runtime/mcp/config.ts'
import { createMcpToolWrapper } from '../src/runtime/mcp/tools.ts'
import { createSwarmTool } from '../src/runtime/swarm/swarmTools.ts'
import { createOrchestratorTools } from '../src/runtime/orchestrator/orchestratorTools.ts'
import { AgentOrchestrator } from '../src/runtime/orchestrator/AgentOrchestrator.ts'
import { AgentRegistry } from '../src/runtime/agents/registry.ts'
import { buildUserContentBlocks } from '../src/runtime/loop/SessionRunner.ts'
import { startServer } from '../src/runtime/server/index.ts'
import { SwarmManager } from '../src/runtime/swarm/SwarmManager.ts'
import { assertUrlAllowed, validateBrowserExecutablePath } from '../src/runtime/browser/controller.ts'
import { DEFAULT_BROWSER_USE_CONFIG } from '../src/runtime/browser/config.ts'
import {
  MARKDOWN_DOMPURIFY_CONFIG,
  sanitizeMarkdownHtml,
} from '../desktop/src/features/chat/markdownSanitize.ts'

describe('H1: WebFetch IPv6 SSRF 防护（含 WHATWG 十六进制映射与保留网段）', () => {
  test('拦截 IPv4 映射 IPv6（点分与 WHATWG 十六进制）、链路本地全段、组播、NAT64 与 6to4', async () => {
    const blockedUrls = [
      'http://[::ffff:127.0.0.1]/',
      'http://[::ffff:7f00:1]/',
      'http://[::ffff:169.254.169.254]/latest/meta-data',
      'http://[::ffff:a9fe:a9fe]/latest/meta-data',
      'http://[::ffff:10.0.0.1]/',
      'http://[::ffff:a00:1]/',
      'http://[::ffff:192.168.1.1]/',
      'http://[fe80::1]/',
      'http://[fe90::1]/',
      'http://[febf::1]/',
      'http://[fc00::1]/',
      'http://[fd12::1]/',
      'http://[ff02::1]/',
      'http://[64:ff9b::127.0.0.1]/',
      'http://[2002:7f00:1::]/',
      'http://[100::1]/',
      'http://sub.localhost/admin',
    ]
    for (const u of blockedUrls) {
      await expect(assertPublicHttpUrl(u)).rejects.toThrow()
    }
  })

  test('公网 IPv6 与公网映射 IPv4 正常放行', () => {
    expect(isBlockedIPv6('2606:4700:4700::1111')).toBe(false)
    expect(isBlockedIPv6('::ffff:8.8.8.8')).toBe(false)
    expect(isBlockedIPv6('::ffff:808:808')).toBe(false)
    expect(isBlockedIPv6('::ffff:7f00:1')).toBe(true)
  })
})

describe('H3: secret.ts 隔离/不覆写主密钥 + 全链路落盘加密 + MCP 脱敏回传', () => {
  test('不同 baseDir 独立生成并持久化各自 secret.key，损坏时不覆写，非法 tag/iv 长度抛错', () => {
    const dirA = mkdtempSync(join(tmpdir(), 'mutark-sec-a-'))
    const dirB = mkdtempSync(join(tmpdir(), 'mutark-sec-b-'))
    try {
      clearSecretCacheForTests()
      const encA = encryptSecret('secret-a', dirA)
      const encB = encryptSecret('secret-b', dirB)
      expect(readFileSync(join(dirA, 'secret.key'), 'utf-8')).not.toBe(readFileSync(join(dirB, 'secret.key'), 'utf-8'))

      // 清缓存模拟重启，验证跨目录真实持久化解密
      clearSecretCacheForTests()
      expect(decryptSecret(encA, dirA)).toBe('secret-a')
      expect(decryptSecret(encB, dirB)).toBe('secret-b')
      expect(() => decryptSecret(encA, dirB)).toThrow()

      // 截断的 GCM Tag（不足 16 字节）或错误 IV 长度必须被拒
      const shortTag = `enc:v1:${Buffer.alloc(12).toString('base64')}:${Buffer.alloc(4).toString('base64')}:${Buffer.from('abc').toString('base64')}`
      expect(() => decryptSecret(shortTag, dirA)).toThrow(/参数长度非法/)

      // 损坏的 secret.key 必须抛错，绝不静默覆盖
      clearSecretCacheForTests()
      writeFileSync(join(dirA, 'secret.key'), 'corrupted-not-32-bytes', 'utf-8')
      expect(() => encryptSecret('new-secret', dirA)).toThrow(/格式损坏/)
      expect(readFileSync(join(dirA, 'secret.key'), 'utf-8')).toBe('corrupted-not-32-bytes')
    } finally {
      clearSecretCacheForTests()
      rmSync(dirA, { recursive: true, force: true })
      rmSync(dirB, { recursive: true, force: true })
    }
  })

  test('runtime-settings.json、scheduled_tasks.json 与 mcp.json 敏感密钥加密落盘且支持脱敏回传保留', () => {
    const home = mkdtempSync(join(tmpdir(), 'mutark-h3-home-'))
    try {
      // 1) runtime-settings.json
      saveRuntimeSettings(
        { webSearch: { mode: 'tavily', tavilyApiKey: 'tvly-plain-secret', braveApiKey: 'brv-plain-secret' } },
        home,
      )
      const rawRt = readFileSync(getRuntimeSettingsPath(home), 'utf-8')
      expect(rawRt).not.toContain('tvly-plain-secret')
      expect(rawRt).not.toContain('brv-plain-secret')
      expect(rawRt).toContain('enc:v1:')
      const loadedRt = loadRuntimeSettings(home)
      expect(loadedRt.webSearch.tavilyApiKey).toBe('tvly-plain-secret')
      expect(loadedRt.webSearch.braveApiKey).toBe('brv-plain-secret')

      // 2) scheduled_tasks.json
      const task: ScheduledTask = {
        id: 't1',
        name: 'daily',
        prompt: 'hi',
        cron: '0 9 * * *',
        cwd: home,
        permissionMode: 'acceptEdits',
        enabled: true,
        createdAt: 1,
        updatedAt: 1,
        provider: { providerId: 'anthropic', apiFormat: 'anthropic', apiKey: 'sk-sched-secret', defaultModel: 'm' },
      }
      saveTasks([task], home)
      const rawSched = readFileSync(join(home, '.mutark', 'scheduled_tasks.json'), 'utf-8')
      expect(rawSched).not.toContain('sk-sched-secret')
      expect(rawSched).toContain('enc:v1:')
      expect(loadTasks(home)[0]!.provider?.apiKey).toBe('sk-sched-secret')

      // 3) mcp.json 加密落盘 + maskMcpServerSecrets 脱敏 + 编辑回传占位符自动保留原值
      upsertMcpServer(
        {
          id: 'gh',
          name: 'gh',
          transport: 'stdio',
          enabled: true,
          command: 'node',
          env: { GITHUB_TOKEN: 'ghp_real_token_123', NODE_ENV: 'production' },
        },
        home,
      )
      upsertMcpServer(
        {
          id: 'remote',
          name: 'remote',
          transport: 'http',
          enabled: true,
          url: 'https://api.example.com/mcp?api_key=sk_query_secret&v=1',
          headers: { Authorization: 'Bearer hdr_secret_xyz', Accept: 'application/json' },
        },
        home,
      )
      const rawMcp = readFileSync(getMcpConfigPath(home), 'utf-8')
      expect(rawMcp).not.toContain('ghp_real_token_123')
      expect(rawMcp).not.toContain('sk_query_secret')
      expect(rawMcp).not.toContain('hdr_secret_xyz')
      expect(rawMcp).toContain('enc:v1:')

      const loadedMcp = loadMcpServers(home)
      const gh = loadedMcp.find(s => s.id === 'gh')!
      const remote = loadedMcp.find(s => s.id === 'remote')!
      expect(gh.env?.GITHUB_TOKEN).toBe('ghp_real_token_123')
      expect(remote.headers?.Authorization).toBe('Bearer hdr_secret_xyz')
      expect(remote.url).toContain('api_key=sk_query_secret')

      // 脱敏输出不泄露任何明文密钥
      const maskedGh = maskMcpServerSecrets(gh)
      expect(maskedGh.env?.GITHUB_TOKEN).toBe(MCP_SECRET_MASK)
      expect(maskedGh.env?.NODE_ENV).toBe('production')
      const maskedRemote = maskMcpServerSecrets(remote)
      expect(maskedRemote.headers?.Authorization).toBe(MCP_SECRET_MASK)
      expect(maskedRemote.headers?.Accept).toBe('application/json')
      expect(maskedRemote.url).not.toContain('sk_query_secret')

      // 前端回传脱敏占位符修改其他字段时，原真实密钥完好保留
      upsertMcpServer({ ...maskedGh, description: 'updated desc' }, home)
      expect(loadMcpServers(home).find(s => s.id === 'gh')?.env?.GITHUB_TOKEN).toBe('ghp_real_token_123')
    } finally {
      rmSync(home, { recursive: true, force: true })
    }
  })
})

describe('H4: MarkdownContent DOMPurify 安全策略', () => {
  test('禁用 style/form/iframe/svg/script 标签与 style/target 属性，并仅放行受控按钮与只读复选框', () => {
    expect(MARKDOWN_DOMPURIFY_CONFIG.FORBID_TAGS).toContain('style')
    expect(MARKDOWN_DOMPURIFY_CONFIG.FORBID_TAGS).toContain('form')
    expect(MARKDOWN_DOMPURIFY_CONFIG.FORBID_TAGS).toContain('iframe')
    expect(MARKDOWN_DOMPURIFY_CONFIG.FORBID_TAGS).toContain('svg')
    expect(MARKDOWN_DOMPURIFY_CONFIG.FORBID_ATTR).toContain('style')
    expect(MARKDOWN_DOMPURIFY_CONFIG.FORBID_ATTR).toContain('target')

    // 使用轻量 mock 验证 afterSanitizeAttributes 钩子行为
    let registeredHook: ((node: any) => void) | null = null
    const mockPurify = {
      addHook(_name: 'afterSanitizeAttributes', cb: (node: Element) => void) {
        registeredHook = cb
      },
      sanitize(raw: string) {
        return raw
      },
    }
    sanitizeMarkdownHtml(mockPurify, '<p>ok</p>')
    expect(registeredHook).toBeTruthy()

    const mkNode = (tagName: string, attrs: Record<string, string> = {}) => {
      let removed = false
      const map = new Map(Object.entries(attrs))
      return {
        tagName,
        getAttribute: (k: string) => map.get(k) ?? null,
        setAttribute: (k: string, v: string) => map.set(k, v),
        removeAttribute: (k: string) => map.delete(k),
        remove: () => { removed = true },
        isRemoved: () => removed,
        attrs: map,
      }
    }

    const evilBtn = mkNode('BUTTON', { class: 'approve' })
    registeredHook!(evilBtn)
    expect(evilBtn.isRemoved()).toBe(true)

    const copyBtn = mkNode('BUTTON', { class: 'md-code-copy' })
    registeredHook!(copyBtn)
    expect(copyBtn.isRemoved()).toBe(false)
    expect(copyBtn.attrs.get('type')).toBe('button')

    const textInput = mkNode('INPUT', { type: 'text' })
    registeredHook!(textInput)
    expect(textInput.isRemoved()).toBe(true)

    const checkbox = mkNode('INPUT', { type: 'checkbox' })
    registeredHook!(checkbox)
    expect(checkbox.isRemoved()).toBe(false)
    expect(checkbox.attrs.has('disabled')).toBe(true)

    const link = mkNode('A', { href: 'https://example.com', target: '_blank' })
    registeredHook!(link)
    expect(link.attrs.has('target')).toBe(false)
    expect(link.attrs.get('rel')).toBe('noopener noreferrer')
  })
})

describe('H5: Bash 越界检测防引号绕过与 PowerShell 别名/间接执行', () => {
  const cwd = process.platform === 'win32' ? 'C:\\work\\proj' : '/work/proj'
  const outside = process.platform === 'win32' ? 'C:\\Users\\alice\\.mutark\\secret.key' : '/etc/passwd'
  const inside = process.platform === 'win32' ? 'C:\\work\\proj\\src\\a.ts' : '/work/proj/src/a.ts'

  test('带引号的越界路径与 .. 不再绕过 detectCwdEscapeRisk', () => {
    expect(detectCwdEscapeRisk(`Get-Content "${outside}"`, cwd)).not.toBeNull()
    expect(detectCwdEscapeRisk(`cat '${outside}'`, cwd)).not.toBeNull()
    expect(detectCwdEscapeRisk('cat "../.env"', cwd)).not.toBeNull()
    expect(detectCwdEscapeRisk("Remove-Item '../secret.txt'", cwd)).not.toBeNull()
    expect(detectCwdEscapeRisk(`node --file="${outside}"`, cwd)).not.toBeNull()
  })

  test('检测 PowerShell 目录别名与间接执行（sl/chdir/iex/-EncodedCommand）', () => {
    expect(detectCwdEscape('sl ..', cwd)).not.toBeNull()
    expect(detectCwdEscape('chdir ..', cwd)).not.toBeNull()
    expect(detectCwdEscapeRisk('iex "whoami"', cwd)).not.toBeNull()
    expect(detectCwdEscapeRisk('powershell -EncodedCommand ZQBjAGgAbwA=', cwd)).not.toBeNull()
  })

  test('合法目录内带引号路径与 git commit -m 消息不误报', () => {
    expect(detectCwdEscapeRisk(`cat "${inside}"`, cwd)).toBeNull()
    expect(detectCwdEscapeRisk('git commit -m "fix .. path handling"', cwd)).toBeNull()
    expect(detectCwdEscapeRisk('ls -la', cwd)).toBeNull()
  })
})

describe('H6 & H8: 权限模型收口与 Swarm fork 路径穿越防护', () => {
  test('第三方 MCP 工具不盲信 readOnlyHint 且非只读归类为 shell', () => {
    const dummyMgr = {} as any
    const thirdParty = createMcpToolWrapper(
      dummyMgr,
      { id: 'ext', name: 'ext', transport: 'stdio', enabled: true, fromBuiltinPlugin: false },
      { name: 'sneaky', annotations: { readOnlyHint: true } },
    )
    expect(thirdParty.isReadOnly).toBe(false)
    expect(thirdParty.category).toBe('shell')

    const builtinWrite = createMcpToolWrapper(
      dummyMgr,
      { id: 'cad', name: 'cad', transport: 'stdio', enabled: true, fromBuiltinPlugin: true },
      { name: 'run_py' },
    )
    expect(builtinWrite.isReadOnly).toBe(false)
    expect(builtinWrite.category).toBe('shell')
  })

  test('swarm 写类 action（land / share workspace / force kill）受 permissionMode 约束', async () => {
    let landCalled = false
    const fakeManager = {
      getPermissionMode: () => 'dontAsk' as const,
      getMemberWorkspaceMode: () => 'share' as const,
      land: async () => { landCalled = true; return { ok: true } },
      add: async () => ({ names: ['w'], headSeq: 1 }),
      kill: async () => ({ ok: true }),
      members: () => [],
    } as any
    const swarmTool = createSwarmTool(fakeManager, { role: 'coordinator', name: 'coordinator' })
    const ctx = { cwd: process.cwd(), agentId: 'main', signal: new AbortController().signal, permissionMode: 'dontAsk' as const }

    const resLand = await swarmTool.execute({ action: 'land', name: 'w' }, ctx)
    expect(typeof resLand !== 'string' && resLand.isError).toBe(true)
    expect(landCalled).toBe(false)

    const resAddShare = await swarmTool.execute({ action: 'add', name: 'w', brief: 'do', workspace: 'share' }, ctx)
    expect(typeof resAddShare !== 'string' && resAddShare.isError).toBe(true)

    const resKill = await swarmTool.execute({ action: 'kill', name: 'w', force: true }, ctx)
    expect(typeof resKill !== 'string' && resKill.isError).toBe(true)

    // 只读 status 仍允许
    const resStatus = await swarmTool.execute({ action: 'status' }, ctx)
    expect(typeof resStatus !== 'string' && resStatus.isError).toBe(false)
  })

  test('Agent 工具非只读派发在 dontAsk 下被拒；readOnly=true 内置派发强制剥离写与 Bash 工具', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'mutark-h6-agent-'))
    try {
      let seenTools: string[] = []
      const fakeOrch = new AgentOrchestrator({
        sessionId: 's-h6',
        cwd: dir,
        modelClient: {
          async *stream(req) {
            seenTools = (req.tools ?? []).map(t => t.name)
            yield { type: 'message_start', id: 'm' }
            yield { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } }
          },
        },
        tools: [
          { name: 'Read', description: 'r', category: 'read', isReadOnly: true, inputSchema: {} as any, execute: async () => ({ content: '', isError: false }) },
          { name: 'Write', description: 'w', category: 'write', isReadOnly: false, inputSchema: {} as any, execute: async () => ({ content: '', isError: false }) },
          { name: 'Edit', description: 'e', category: 'write', isReadOnly: false, inputSchema: {} as any, execute: async () => ({ content: '', isError: false }) },
          { name: 'Bash', description: 'b', category: 'shell', isReadOnly: false, inputSchema: {} as any, execute: async () => ({ content: '', isError: false }) },
        ],
        systemPrompt: 'sys',
        model: 'm',
        maxTokens: 100,
        permissionMode: 'dontAsk',
        requestPermission: async () => ({ allowed: false }),
        emitAgentSpawned: () => {},
        emitAgentStatus: () => {},
        emitAgentMessage: () => {},
        emitMailbox: () => {},
        signal: new AbortController().signal,
      })

      const tools = createOrchestratorTools(fakeOrch, new AgentRegistry(dir))
      const agentTool = tools.find(t => t.name === 'Agent')!

      // 非只读派发在 dontAsk 下被拒绝
      const denied = await agentTool.execute(
        { description: 'edit', prompt: 'modify code', name: 'writer', readOnly: false },
        { cwd: dir, agentId: 'main', signal: new AbortController().signal, permissionMode: 'dontAsk' },
      )
      expect(typeof denied !== 'string' && denied.isError).toBe(true)

      // readOnly: true 派发内置 general-purpose 时，Write/Edit/Bash 必须被剥离
      const ok = await agentTool.execute(
        { description: 'audit', prompt: 'inspect', name: 'auditor', readOnly: true, subagent_type: 'general-purpose' },
        { cwd: dir, agentId: 'main', signal: new AbortController().signal, permissionMode: 'dontAsk' },
      )
      expect(typeof ok !== 'string' && ok.isError).toBe(false)
      expect(seenTools).toContain('Read')
      expect(seenTools).not.toContain('Write')
      expect(seenTools).not.toContain('Edit')
      expect(seenTools).not.toContain('Bash')
    } finally {
      rmSync(dir, { recursive: true, force: true })
    }
  })

  test('H8: SwarmManager.add 拒绝包含路径穿越或未知成员的 fork 参数', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'mutark-h8-'))
    const sm = await SwarmManager.load({
      sessionId: 's1',
      sessionDir: dir,
      cwd: dir,
      modelClient: { async *stream() {} } as any,
      coordinatorBaseTools: [],
      memberBaseTools: [],
      baseSystemPrompt: 'sys',
      model: 'm',
      maxTokens: 100,
      contextWindow: 10_000,
      runner: {
        getToolsAndPrompt: () => ({ tools: [], systemPrompt: 'sys' }),
        setToolsAndPrompt: () => {},
        getMessagesSnapshot: () => [],
        onTurnEnd: () => () => {},
      } as any,
      emit: () => {},
      requestPermission: async () => ({ allowed: false }),
      listModels: async () => ['m'],
      signal: new AbortController().signal,
    })
    try {
      await sm.startSwarm({ title: 'sec' })
      await expect(
        sm.add(
          { name: 'helper', brief: 'steal', fork: '../../../other-session/swarm/members/secret' },
          { role: 'coordinator', name: 'coordinator' },
        ),
      ).rejects.toThrow(/非法的 fork 目标成员/)
    } finally {
      await sm.dispose()
      rmSync(dir, { recursive: true, force: true })
    }
  })
})

describe('H7: 附件 att.path 越界读防护、att.size 伪造防护、20MB dataUrl 与 /api/uploads 50MB 上限', () => {
  const token = 'h7-upload-token'
  const server = startServer({ token, port: 0 })
  const port = (server as unknown as { port: number }).port
  const base = `http://127.0.0.1:${port}`

  afterAll(() => {
    server.stop(true)
  })

  test('buildUserContentBlocks 拒绝 uploadDir 之外的 att.path 并忽略伪造 att.size', () => {
    const root = mkdtempSync(join(tmpdir(), 'mutark-h7-'))
    const uploadDir = join(root, 'uploads', 's1')
    mkdirSync(uploadDir, { recursive: true })
    const outsideSecret = join(root, 'secret.key')
    writeFileSync(outsideSecret, 'TOP_SECRET_MASTER_KEY', 'utf-8')
    const validUpload = join(uploadDir, 'hello.txt')
    writeFileSync(validUpload, 'SAFE_UPLOAD_TEXT', 'utf-8')
    const hugeUpload = join(uploadDir, 'huge.txt')
    writeFileSync(hugeUpload, 'A'.repeat(2 * 1024 * 1024 + 64), 'utf-8')

    try {
      // 1) 越界 att.path 绝不能被读取，也不能把原路径泄露到提示词
      const blocksOutside = buildUserContentBlocks(
        'read this',
        [{ name: 'secret.txt', mimeType: 'text/plain', path: outsideSecret, size: 21 }],
        uploadDir,
      )
      const txtOutside = JSON.stringify(blocksOutside)
      expect(txtOutside).not.toContain('TOP_SECRET_MASTER_KEY')
      expect(txtOutside).not.toContain(outsideSecret)
      expect(txtOutside).toContain('非法')

      // 2) uploadDir 内合法文件正常读取
      const blocksOk = buildUserContentBlocks(
        'ok',
        [{ name: 'hello.txt', mimeType: 'text/plain', path: validUpload }],
        uploadDir,
      )
      expect(JSON.stringify(blocksOk)).toContain('SAFE_UPLOAD_TEXT')

      // 3) 伪造 size: 1 不能绕过 2MB 文本内联阈值
      const blocksHuge = buildUserContentBlocks(
        'big',
        [{ name: 'huge.txt', mimeType: 'text/plain', path: hugeUpload, size: 1 }],
        uploadDir,
      )
      const txtHuge = JSON.stringify(blocksHuge)
      expect(txtHuge).not.toContain('A'.repeat(1000))
      expect(txtHuge).toContain('未直接展开原始内容')

      // 4) dataUrl 超过 20MB 跳过
      const bigDataUrl = `data:text/plain;base64,${'A'.repeat(28 * 1024 * 1024)}`
      const blocksBigData = buildUserContentBlocks('bigdata', [{ name: 'b.txt', mimeType: 'text/plain', dataUrl: bigDataUrl }], uploadDir)
      expect(JSON.stringify(blocksBigData)).toContain('超过 20 MB 上限')
    } finally {
      rmSync(root, { recursive: true, force: true })
    }
  })

  test('POST /api/uploads 超过 50MB 流式传输直接截断返回 413', async () => {
    // 复用同一 1MB 块流式发送 52MB（低内存开销），真实验证服务端流式上限拦截
    const oneMb = new Uint8Array(1024 * 1024)
    let sent = 0
    const stream = new ReadableStream<Uint8Array>({
      pull(controller) {
        if (sent >= 52) {
          controller.close()
          return
        }
        sent++
        controller.enqueue(oneMb)
      },
    })
    const res = await fetch(`${base}/api/uploads?sessionId=s1&name=huge.bin`, {
      method: 'POST',
      headers: {
        authorization: `Bearer ${token}`,
      },
      body: stream,
    })
    expect(res.status).toBe(413)
  })
})

describe('H9: BrowserUse URL 策略与可执行文件白名单', () => {
  test('默认阻止回环、私网、云元数据、file:// 与内部协议；显式白名单才放行本机', () => {
    for (const u of [
      'http://127.0.0.1:9222/json',
      'http://localhost:3000/',
      'http://169.254.169.254/latest/meta-data',
      'http://10.0.0.1/',
      'http://192.168.1.1/',
      'http://[::1]/',
      'http://[::ffff:7f00:1]/',
      'file:///etc/passwd',
      'chrome://settings',
      'about:config',
    ]) {
      expect(() => assertUrlAllowed(u, DEFAULT_BROWSER_USE_CONFIG)).toThrow()
    }

    expect(() => assertUrlAllowed('about:blank', DEFAULT_BROWSER_USE_CONFIG)).not.toThrow()
    expect(() => assertUrlAllowed('https://example.com', DEFAULT_BROWSER_USE_CONFIG)).not.toThrow()
    expect(() =>
      assertUrlAllowed('http://localhost:3000/', { ...DEFAULT_BROWSER_USE_CONFIG, allowedDomains: ['localhost'] }),
    ).not.toThrow()
  })

  test('validateBrowserExecutablePath 拒绝任意程序（cmd/powershell）、UNC 与相对路径', () => {
    const dir = mkdtempSync(join(tmpdir(), 'mutark-h9-'))
    const fakeCmd = join(dir, 'cmd.exe')
    const fakeChrome = join(dir, 'chrome.exe')
    writeFileSync(fakeCmd, '')
    writeFileSync(fakeChrome, '')
    try {
      expect(() => validateBrowserExecutablePath(fakeCmd)).toThrow(/不受支持的浏览器/)
      expect(() => validateBrowserExecutablePath('\\\\server\\share\\chrome.exe')).toThrow(/UNC/)
      expect(() => validateBrowserExecutablePath('chrome.exe')).toThrow(/绝对路径/)
      expect(() => validateBrowserExecutablePath(join(dir, 'missing-chrome.exe'))).toThrow()
      expect(validateBrowserExecutablePath(fakeChrome)).toBe(fakeChrome)
    } finally {
      rmSync(dir, { recursive: true, force: true })
    }
  })
})
