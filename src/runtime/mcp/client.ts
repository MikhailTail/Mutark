/**
 * 轻量 MCP 探测客户端（零依赖 JSON-RPC 2.0）
 *
 * 支持对 stdio 与 http 两种传输方式执行真实 initialize + tools/list 握手，
 * 用于在设置页验证服务器连通性并展示其暴露的工具列表。
 */

import { spawn } from 'node:child_process'
import type { McpServerConfig } from './config.js'
import { needsWindowsShell } from './manager.js'
import { resolveNodeCommand, sanitizedChildEnv } from '../shared/childEnv.js'

export interface McpToolSummary {
  name: string
  description?: string
}

export interface McpProbeResult {
  ok: boolean
  serverName?: string
  serverVersion?: string
  tools: McpToolSummary[]
  error?: string
}

const INIT_PARAMS = {
  protocolVersion: '2024-11-05',
  capabilities: {},
  clientInfo: { name: 'mutark', version: '0.1.0' },
}

function parseJsonOrSse(text: string): Record<string, unknown> | null {
  const trimmed = text.trim()
  if (!trimmed) return null
  try {
    return JSON.parse(trimmed) as Record<string, unknown>
  } catch {
    // 兼容 Streamable HTTP 的 SSE 响应格式
    const lines = trimmed.split(/\r?\n/)
    for (let i = lines.length - 1; i >= 0; i--) {
      const line = lines[i]!.trim()
      if (!line.startsWith('data:')) continue
      const payload = line.slice(5).trim()
      if (!payload || payload === '[DONE]') continue
      try {
        return JSON.parse(payload) as Record<string, unknown>
      } catch {
        /* continue */
      }
    }
    return null
  }
}

async function probeHttp(server: McpServerConfig, timeoutMs = 10_000): Promise<McpProbeResult> {
  if (!server.url) return { ok: false, tools: [], error: '缺少 URL' }
  const headers: Record<string, string> = {
    'content-type': 'application/json',
    accept: 'application/json, text/event-stream',
    ...(server.headers ?? {}),
  }

  const initRes = await fetch(server.url, {
    method: 'POST',
    headers,
    body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'initialize', params: INIT_PARAMS }),
    signal: AbortSignal.timeout(timeoutMs),
  })
  if (!initRes.ok) {
    return { ok: false, tools: [], error: `HTTP ${initRes.status} ${initRes.statusText}` }
  }
  const sessionId = initRes.headers.get('mcp-session-id')
  const initJson = parseJsonOrSse(await initRes.text())
  if (!initJson || initJson.error) {
    const err = (initJson?.error as { message?: string } | undefined)?.message || 'initialize 响应无效'
    return { ok: false, tools: [], error: err }
  }
  const initResult = initJson.result as { serverInfo?: { name?: string; version?: string } } | undefined

  const reqHeaders = sessionId ? { ...headers, 'mcp-session-id': sessionId } : headers
  const listRes = await fetch(server.url, {
    method: 'POST',
    headers: reqHeaders,
    body: JSON.stringify({ jsonrpc: '2.0', id: 2, method: 'tools/list', params: {} }),
    signal: AbortSignal.timeout(timeoutMs),
  })
  if (!listRes.ok) {
    return {
      ok: true,
      serverName: initResult?.serverInfo?.name,
      serverVersion: initResult?.serverInfo?.version,
      tools: [],
    }
  }
  const listJson = parseJsonOrSse(await listRes.text())
  const rawTools = (listJson?.result as { tools?: Array<{ name?: string; description?: string }> } | undefined)?.tools ?? []
  return {
    ok: true,
    serverName: initResult?.serverInfo?.name,
    serverVersion: initResult?.serverInfo?.version,
    tools: rawTools.filter(t => typeof t.name === 'string').map(t => ({ name: t.name!, description: t.description })),
  }
}

async function probeStdio(server: McpServerConfig & { cwd?: string }, timeoutMs = 15_000): Promise<McpProbeResult> {
  if (!server.command) return { ok: false, tools: [], error: '缺少 command' }
  return new Promise(resolve => {
    const launch = resolveNodeCommand(server.command!, sanitizedChildEnv(server.env))
    const proc = spawn(launch.command, server.args ?? [], {
      cwd: server.cwd || undefined,
      env: launch.env,
      stdio: ['pipe', 'pipe', 'pipe'],
      windowsHide: true,
      shell: needsWindowsShell(launch.command),
    })

    let buf = ''
    let stderr = ''
    let serverName: string | undefined
    let serverVersion: string | undefined
    let done = false

    const finish = (res: McpProbeResult) => {
      if (done) return
      done = true
      clearTimeout(timer)
      try {
        proc.kill()
      } catch {
        /* ignore */
      }
      resolve(res)
    }

    const timer = setTimeout(() => {
      finish({ ok: false, tools: [], error: stderr.trim() || '连接超时（未收到 initialize/tools 响应）' })
    }, timeoutMs)

    proc.stderr.on('data', chunk => {
      stderr += String(chunk)
    })

    proc.stdout.on('data', chunk => {
      buf += String(chunk)
      const lines = buf.split(/\r?\n/)
      buf = lines.pop() ?? ''
      for (const line of lines) {
        const trimmed = line.trim()
        if (!trimmed) continue
        let msg: { id?: number; result?: Record<string, unknown>; error?: { message?: string } }
        try {
          msg = JSON.parse(trimmed)
        } catch {
          continue
        }
        if (msg.id === 1) {
          if (msg.error) {
            finish({ ok: false, tools: [], error: msg.error.message || 'initialize 失败' })
            return
          }
          const info = msg.result?.serverInfo as { name?: string; version?: string } | undefined
          serverName = info?.name
          serverVersion = info?.version
          proc.stdin.write(JSON.stringify({ jsonrpc: '2.0', method: 'notifications/initialized' }) + '\n')
          proc.stdin.write(JSON.stringify({ jsonrpc: '2.0', id: 2, method: 'tools/list', params: {} }) + '\n')
        } else if (msg.id === 2) {
          const rawTools = (msg.result?.tools as Array<{ name?: string; description?: string }> | undefined) ?? []
          finish({
            ok: true,
            serverName,
            serverVersion,
            tools: rawTools.filter(t => typeof t.name === 'string').map(t => ({ name: t.name!, description: t.description })),
          })
          return
        }
      }
    })

    proc.on('error', err => {
      finish({ ok: false, tools: [], error: err.message })
    })
    proc.on('close', code => {
      if (!done) finish({ ok: false, tools: [], error: stderr.trim() || `进程提前退出 (code ${code})` })
    })

    try {
      proc.stdin.write(JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'initialize', params: INIT_PARAMS }) + '\n')
    } catch (err) {
      finish({ ok: false, tools: [], error: (err as Error).message })
    }
  })
}

export async function probeMcpServer(server: McpServerConfig): Promise<McpProbeResult> {
  try {
    return server.transport === 'http' ? await probeHttp(server) : await probeStdio(server)
  } catch (err) {
    return { ok: false, tools: [], error: (err as Error).message }
  }
}
