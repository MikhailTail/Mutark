import { afterEach, beforeEach, describe, expect, test } from 'bun:test'
import { createHash } from 'node:crypto'
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { getPreset } from '../src/runtime/proxy/presets.js'
import { presetContextWindow } from '../src/runtime/proxy/contextWindow.js'
import { ImConfigStore } from '../src/runtime/im/configStore.js'
import { ImAdapterSupervisor } from '../src/runtime/im/supervisor.js'
import { handleImAdaptersHttp } from '../src/runtime/server/imAdaptersApi.js'
import { MuseMcpServer } from '../src/runtime/im/platforms/museMcpServer.js'
import { createMuseToolsHandlers, MUSE_MCP_TOOLS } from '../src/runtime/im/platforms/muse.js'
import { ImHttpClient } from '../src/runtime/im/common/httpClient.js'
import type { ImWsBridge, IncomingWsMessage } from '../src/runtime/im/common/wsBridge.js'

let tempDir = ''
let allowedDir = ''
let forbiddenDir = ''

beforeEach(() => {
  tempDir = mkdtempSync(join(tmpdir(), 'mutark-muse-test-'))
  allowedDir = join(tempDir, 'allowed-project')
  forbiddenDir = join(tempDir, 'forbidden-project')
  mkdirSync(allowedDir, { recursive: true })
  mkdirSync(forbiddenDir, { recursive: true })
})

afterEach(() => {
  if (tempDir && existsSync(tempDir)) rmSync(tempDir, { recursive: true, force: true })
})

describe('Meta Muse provider preset (api.meta.ai)', () => {
  test('registers meta-muse preset with 1M context window for Wonder / Spark / Ember', () => {
    const preset = getPreset('meta-muse')
    expect(preset).toBeDefined()
    expect(preset?.name).toBe('Meta Muse')
    expect(preset?.baseURL).toBe('https://api.meta.ai/v1')
    expect(preset?.apiFormat).toBe('openai-compat')
    expect(preset?.suggestedModels).toContain('muse-wonder-1.0')
    expect(preset?.suggestedModels).toContain('muse-spark-1.3')
    expect(preset?.suggestedModels).toContain('muse-ember-1.1')
    expect(presetContextWindow(preset, 'muse-wonder-1.0')).toBe(1_048_576)
    expect(presetContextWindow(preset, 'muse-spark-1.3')).toBe(1_048_576)
    expect(presetContextWindow(preset, 'muse-ember-1.1')).toBe(1_048_576)
  })
})

describe('MuseMcpServer Streamable HTTP + Bearer + OAuth 2.1 PKCE', () => {
  test('enforces Bearer / API Key auth, advertises RFC 9728 metadata, and serves MCP JSON-RPC', async () => {
    const staticToken = 'mutark_muse_static_secret_123456'
    const server = new MuseMcpServer({
      getAccessToken: () => staticToken,
      getPublicOrigin: () => 'https://muse-demo.trycloudflare.com',
      handlers: {
        tools: MUSE_MCP_TOOLS,
        async callTool(name) {
          return { text: `ok:${name}`, structuredContent: { tool: name }, summary: 'tested' }
        },
        async verifyPairingCode() {
          return { ok: false, reason: 'mismatch' }
        },
      },
    })

    // 未鉴权请求返回 401 + RFC 9728 WWW-Authenticate 发现头
    const unauth = await server.handleRequest(
      new Request('http://127.0.0.1:17464/mcp', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'ping' }),
      }),
    )
    expect(unauth.status).toBe(401)
    expect(unauth.headers.get('www-authenticate')).toContain(
      'https://muse-demo.trycloudflare.com/.well-known/oauth-protected-resource',
    )

    // initialize 握手（Bearer）
    const initRes = await server.handleRequest(
      new Request('http://127.0.0.1:17464/mcp', {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          authorization: `Bearer ${staticToken}`,
        },
        body: JSON.stringify({
          jsonrpc: '2.0',
          id: 1,
          method: 'initialize',
          params: { protocolVersion: '2025-03-26', clientInfo: { name: 'Meta Muse' } },
        }),
      }),
    )
    expect(initRes.status).toBe(200)
    const sessionId = initRes.headers.get('mcp-session-id')
    expect(sessionId).toBeTruthy()
    const initJson = (await initRes.json()) as { result: { protocolVersion: string; serverInfo: { name: string } } }
    expect(initJson.result.protocolVersion).toBe('2025-03-26')
    expect(initJson.result.serverInfo.name).toBe('mutark-muse-mcp')

    // notifications/initialized 返回 202
    const notifRes = await server.handleRequest(
      new Request('http://127.0.0.1:17464/mcp', {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          'x-api-key': staticToken,
          'mcp-session-id': sessionId!,
        },
        body: JSON.stringify({ jsonrpc: '2.0', method: 'notifications/initialized' }),
      }),
    )
    expect(notifRes.status).toBe(202)

    // tools/list 返回 10 个带风险分级注解的工具
    const listRes = await server.handleRequest(
      new Request('http://127.0.0.1:17464/mcp', {
        method: 'POST',
        headers: { 'content-type': 'application/json', 'x-api-key': staticToken },
        body: JSON.stringify({ jsonrpc: '2.0', id: 2, method: 'tools/list' }),
      }),
    )
    const listJson = (await listRes.json()) as {
      result: { tools: Array<{ name: string; annotations: { readOnlyHint: boolean; destructiveHint: boolean } }> }
    }
    expect(listJson.result.tools).toHaveLength(10)
    const getStatusTool = listJson.result.tools.find(t => t.name === 'mutark_get_status')
    const sendTool = listJson.result.tools.find(t => t.name === 'mutark_send_message')
    expect(getStatusTool?.annotations.readOnlyHint).toBe(true)
    expect(sendTool?.annotations.destructiveHint).toBe(true)

    // tools/call 并写入审计
    const callRes = await server.handleRequest(
      new Request('http://127.0.0.1:17464/mcp', {
        method: 'POST',
        headers: { 'content-type': 'application/json', authorization: `Bearer ${staticToken}` },
        body: JSON.stringify({
          jsonrpc: '2.0',
          id: 3,
          method: 'tools/call',
          params: { name: 'mutark_get_status', arguments: {} },
        }),
      }),
    )
    expect(callRes.status).toBe(200)
    const stats = server.getStats()
    expect(stats.activeMcpSessions).toBe(1)
    expect(stats.recentCalls).toHaveLength(1)
    expect(stats.recentCalls[0]?.tool).toBe('mutark_get_status')
    expect(stats.recentCalls[0]?.status).toBe('ok')

    // DELETE /mcp 释放会话
    const delRes = await server.handleRequest(
      new Request('http://127.0.0.1:17464/mcp', {
        method: 'DELETE',
        headers: { authorization: `Bearer ${staticToken}`, 'mcp-session-id': sessionId! },
      }),
    )
    expect(delRes.status).toBe(204)
    expect(server.getStats().activeMcpSessions).toBe(0)
  })

  test('completes full OAuth 2.1 DCR + PKCE (S256) flow gated by 6-digit pairing code and revokes cleanly', async () => {
    let pairingValid = 'AB12CD'
    const server = new MuseMcpServer({
      getAccessToken: () => 'static-unused',
      getPublicOrigin: () => 'https://muse.example.com',
      handlers: {
        tools: MUSE_MCP_TOOLS,
        async callTool() {
          return { text: 'ok' }
        },
        async verifyPairingCode(code) {
          if (code.toUpperCase() === pairingValid) {
            pairingValid = ''
            return { ok: true }
          }
          return { ok: false, reason: 'mismatch' }
        },
      },
    })

    // 1. Discovery
    const pr = (await (
      await server.handleRequest(new Request('http://127.0.0.1:17464/.well-known/oauth-protected-resource'))
    ).json()) as { resource: string; authorization_servers: string[] }
    expect(pr.resource).toBe('https://muse.example.com/mcp')
    expect(pr.authorization_servers).toEqual(['https://muse.example.com'])

    const asMeta = (await (
      await server.handleRequest(new Request('http://127.0.0.1:17464/.well-known/oauth-authorization-server'))
    ).json()) as { authorization_endpoint: string; token_endpoint: string; registration_endpoint: string }
    expect(asMeta.registration_endpoint).toBe('https://muse.example.com/oauth/register')

    // 2. Dynamic Client Registration (rejects http non-localhost, accepts https)
    const badReg = await server.handleRequest(
      new Request('http://127.0.0.1:17464/oauth/register', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ client_name: 'Bad', redirect_uris: ['http://evil.example/cb'] }),
      }),
    )
    expect(badReg.status).toBe(400)

    const regRes = await server.handleRequest(
      new Request('http://127.0.0.1:17464/oauth/register', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ client_name: 'Meta Muse', redirect_uris: ['https://muse.ai/oauth/callback'] }),
      }),
    )
    expect(regRes.status).toBe(201)
    const reg = (await regRes.json()) as { client_id: string }

    // 3. Authorize GET -> extract CSRF nonce
    const verifier = 'pkce-verifier-random-string-for-muse-test-1234567890'
    const challenge = createHash('sha256').update(verifier).digest('base64url')
    const authGet = await server.handleRequest(
      new Request(
        `http://127.0.0.1:17464/oauth/authorize?client_id=${encodeURIComponent(reg.client_id)}&redirect_uri=${encodeURIComponent('https://muse.ai/oauth/callback')}&response_type=code&code_challenge=${encodeURIComponent(challenge)}&code_challenge_method=S256&state=xyz`,
      ),
    )
    expect(authGet.status).toBe(200)
    const html = await authGet.text()
    const nonce = html.match(/name="nonce" value="([^"]+)"/)?.[1]
    expect(nonce).toBeTruthy()

    // 4. Wrong pairing code rejected
    const wrongPost = await server.handleRequest(
      new Request('http://127.0.0.1:17464/oauth/authorize', {
        method: 'POST',
        headers: { 'content-type': 'application/x-www-form-urlencoded' },
        body: new URLSearchParams({ nonce: nonce!, decision: 'approve', pairing_code: 'WRONG1' }).toString(),
      }),
    )
    expect(wrongPost.status).toBe(400)

    // 5. Correct 6-digit pairing code redirects with code
    const okPost = await server.handleRequest(
      new Request('http://127.0.0.1:17464/oauth/authorize', {
        method: 'POST',
        headers: { 'content-type': 'application/x-www-form-urlencoded' },
        body: new URLSearchParams({ nonce: nonce!, decision: 'approve', pairing_code: 'AB12CD' }).toString(),
      }),
    )
    expect(okPost.status).toBe(302)
    const redirUrl = new URL(okPost.headers.get('location')!)
    const code = redirUrl.searchParams.get('code')!
    expect(code).toBeTruthy()
    expect(redirUrl.searchParams.get('state')).toBe('xyz')

    // 6. Token exchange with valid PKCE
    const tokRes = await server.handleRequest(
      new Request('http://127.0.0.1:17464/oauth/token', {
        method: 'POST',
        headers: { 'content-type': 'application/x-www-form-urlencoded' },
        body: new URLSearchParams({
          grant_type: 'authorization_code',
          code,
          client_id: reg.client_id,
          redirect_uri: 'https://muse.ai/oauth/callback',
          code_verifier: verifier,
        }).toString(),
      }),
    )
    expect(tokRes.status).toBe(200)
    const tok = (await tokRes.json()) as { access_token: string; refresh_token: string }
    expect(tok.access_token).toBeTruthy()

    // 7. Issued OAuth access token works on /mcp
    const mcpRes = await server.handleRequest(
      new Request('http://127.0.0.1:17464/mcp', {
        method: 'POST',
        headers: { 'content-type': 'application/json', authorization: `Bearer ${tok.access_token}` },
        body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'ping' }),
      }),
    )
    expect(mcpRes.status).toBe(200)

    // 8. Refresh token rotates
    const refRes = await server.handleRequest(
      new Request('http://127.0.0.1:17464/oauth/token', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ grant_type: 'refresh_token', refresh_token: tok.refresh_token }),
      }),
    )
    expect(refRes.status).toBe(200)
    const rotated = (await refRes.json()) as { access_token: string }
    expect(rotated.access_token).not.toBe(tok.access_token)

    // 9. Revoke invalidates everything
    server.revokeAllSessions()
    const afterRevoke = await server.handleRequest(
      new Request('http://127.0.0.1:17464/mcp', {
        method: 'POST',
        headers: { 'content-type': 'application/json', authorization: `Bearer ${rotated.access_token}` },
        body: JSON.stringify({ jsonrpc: '2.0', id: 2, method: 'ping' }),
      }),
    )
    expect(afterRevoke.status).toBe(401)
  })
})

describe('Muse MCP tool handlers: workspace whitelist, approval safety, sync & async turns', () => {
  test('blocks disallowed workDir, gates remote approval by default, and handles turn completion / approval pause', async () => {
    const httpClient = new ImHttpClient('http://127.0.0.1:1', undefined, [allowedDir])
    let wsHandler: ((msg: IncomingWsMessage) => void) | null = null
    let permissionResponses = 0

    // Stub network methods on httpClient
    const fakeSessions = [{ id: 'sess-1', title: 'Demo', cwd: allowedDir, messageCount: 1 }]
    httpClient.listSessions = async () => fakeSessions
    httpClient.restoreSession = async () => true
    httpClient.createSession = async cwd => {
      const ok = httpClient.resolveAllowedProjectPath(cwd)
      if (!ok) throw new Error('blocked')
      return 'sess-new'
    }

    const fakeBridge = {
      getSessionId: () => 'sess-1',
      isConnected: () => Boolean(wsHandler),
      connect: async (_id: string, _sid: string, onMsg: (m: IncomingWsMessage) => void) => {
        wsHandler = onMsg
      },
      markActivity: () => {},
      sendUserMessage: (_id: string, text: string) => {
        queueMicrotask(() => {
          if (text === 'need-approval') {
            wsHandler?.({
              kind: 'event',
              event: {
                v: 1,
                sessionId: 'sess-1',
                seq: 1,
                ts: Date.now(),
                type: 'permission_request',
                payload: {
                  requestId: 'req-perm-1',
                  toolUseId: 'tu-1',
                  toolName: 'Bash',
                  displayName: 'Bash rm -rf tmp',
                  input: { command: 'rm -rf tmp' },
                },
              } as any,
            })
          } else {
            wsHandler?.({
              kind: 'event',
              event: {
                v: 1,
                sessionId: 'sess-1',
                seq: 2,
                ts: Date.now(),
                type: 'content_delta',
                payload: { blockIndex: 0, blockType: 'text', delta: '完成修复' },
              } as any,
            })
            wsHandler?.({
              kind: 'event',
              event: {
                v: 1,
                sessionId: 'sess-1',
                seq: 3,
                ts: Date.now(),
                type: 'status',
                payload: { status: 'done' },
              } as any,
            })
          }
        })
        return true
      },
      sendPermissionResponse: () => {
        permissionResponses += 1
        return true
      },
      sendAskUserResponse: () => true,
      sendPlanApprovalResponse: () => true,
      sendInterrupt: () => true,
    } as unknown as ImWsBridge

    // 1. 默认 allowRemoteApproval=false
    const handlersRestricted = createMuseToolsHandlers({
      httpClient,
      wsBridge: fakeBridge,
      defaultWorkDir: allowedDir,
      allowedProjectRoots: [allowedDir],
      allowRemoteApproval: false,
      syncWaitSec: 5,
      verifyPairingCode: async () => ({ ok: false, reason: 'none' }),
    })

    // 越界目录被拒
    const blockedDirRes = await handlersRestricted.callTool('mutark_create_session', { workDir: forbiddenDir })
    expect(blockedDirRes.denied).toBe(true)

    // 正常任务同步返回结果
    const doneRes = await handlersRestricted.callTool('mutark_send_message', {
      sessionId: 'sess-1',
      message: 'run check',
    })
    expect(doneRes.text).toContain('完成修复')
    expect((doneRes.structuredContent as { status: string }).status).toBe('completed')

    // 遇到权限弹窗立刻返回 waiting_approval
    const waitRes = await handlersRestricted.callTool('mutark_send_message', {
      sessionId: 'sess-1',
      message: 'need-approval',
    })
    expect((waitRes.structuredContent as { status: string }).status).toBe('waiting_approval')

    // 默认禁止远程审批
    const deniedApproval = await handlersRestricted.callTool('mutark_resolve_approval', {
      sessionId: 'sess-1',
      requestId: 'req-perm-1',
      approved: true,
    })
    expect(deniedApproval.denied).toBe(true)
    expect(permissionResponses).toBe(0)

    // 2. 显式开启 allowRemoteApproval=true 后允许审批
    const handlersAllowed = createMuseToolsHandlers({
      httpClient,
      wsBridge: fakeBridge,
      defaultWorkDir: allowedDir,
      allowedProjectRoots: [allowedDir],
      allowRemoteApproval: true,
      syncWaitSec: 5,
      verifyPairingCode: async () => ({ ok: false, reason: 'none' }),
    })
    const okApproval = await handlersAllowed.callTool('mutark_resolve_approval', {
      sessionId: 'sess-1',
      requestId: 'req-perm-1',
      approved: true,
    })
    expect(okApproval.denied).toBeUndefined()
    expect(okApproval.isError).toBe(false)
    expect(permissionResponses).toBe(1)
  })
})

describe('Muse IM control plane HTTP API & encrypted storage', () => {
  test('supports setup, masked storage, reveal, rotate, unbind, and rejects non-local access', async () => {
    const store = new ImConfigStore(tempDir)
    const supervisor = new ImAdapterSupervisor({
      configStore: store,
      getServerBaseUrl: () => '', // 不真实派生子进程
      authToken: '',
      isCompiledRuntime: false,
    })

    try {
      // 非本机访问一律 403
      const remoteBlocked = await handleImAdaptersHttp(
        new Request('http://127.0.0.1/api/adapters/muse/setup', { method: 'POST' }),
        new URL('http://127.0.0.1/api/adapters/muse/setup'),
        {},
        store,
        supervisor,
        'remote-gateway',
      )
      expect(remoteBlocked?.status).toBe(403)

      // 一键开启生成加密 Token
      const setupRes = await handleImAdaptersHttp(
        new Request('http://127.0.0.1/api/adapters/muse/setup', {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ tunnelMode: 'quick' }),
        }),
        new URL('http://127.0.0.1/api/adapters/muse/setup'),
        {},
        store,
        supervisor,
        'local-desktop',
      )
      expect(setupRes?.status).toBe(200)
      const setupBody = (await setupRes!.json()) as { accessToken: string; config: { muse?: { accessToken?: string } } }
      expect(setupBody.accessToken.startsWith('mutark_muse_')).toBe(true)
      expect(setupBody.config.muse?.accessToken?.startsWith('****')).toBe(true)

      // 磁盘文件不存明文 Token
      const diskRaw = readFileSync(join(tempDir, 'im-adapters.json'), 'utf8')
      expect(diskRaw).not.toContain(setupBody.accessToken)

      // 本机显式 reveal-token 返回原密钥
      const revealRes = await handleImAdaptersHttp(
        new Request('http://127.0.0.1/api/adapters/muse/reveal-token', { method: 'POST' }),
        new URL('http://127.0.0.1/api/adapters/muse/reveal-token'),
        {},
        store,
        supervisor,
        'local-desktop',
      )
      expect(revealRes?.status).toBe(200)
      const revealBody = (await revealRes!.json()) as { accessToken: string }
      expect(revealBody.accessToken).toBe(setupBody.accessToken)

      // 轮换密钥生成新 Token
      const rotateRes = await handleImAdaptersHttp(
        new Request('http://127.0.0.1/api/adapters/muse/rotate-token', { method: 'POST' }),
        new URL('http://127.0.0.1/api/adapters/muse/rotate-token'),
        {},
        store,
        supervisor,
        'local-desktop',
      )
      expect(rotateRes?.status).toBe(200)
      const rotateBody = (await rotateRes!.json()) as { accessToken: string }
      expect(rotateBody.accessToken).not.toBe(setupBody.accessToken)

      // 解绑清空密钥
      const unbindRes = await handleImAdaptersHttp(
        new Request('http://127.0.0.1/api/adapters/muse/unbind', { method: 'POST' }),
        new URL('http://127.0.0.1/api/adapters/muse/unbind'),
        {},
        store,
        supervisor,
        'local-desktop',
      )
      expect(unbindRes?.status).toBe(200)
      expect(store.readDecryptedSync().muse?.accessToken).toBeUndefined()
    } finally {
      supervisor.shutdown(true)
    }
  })
})
