/**
 * McpAppFrame —— 在对话流内嵌渲染 MCP Apps（如 CAD 3D 视口 / PCB / 原理图 / 仿真波形）
 *
 * 通过 Runtime 的 /api/mcp/apps/* 端点复用同一个持久化 MCP 进程，
 * 避免独立子进程导致内存态 3D mesh chunk 丢失。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { getRuntimeBaseUrl, mcpCallAppTool, mcpGetAppToolMeta, mcpReadAppResource } from '../../api/client'
import { useSessionStore } from '../../stores/sessionStore'
import {
  MCP_APP_ATTACH_EVENT,
  MCP_APP_DEFAULT_HEIGHT,
  buildMcpAppHostContext,
  buildMcpAppInitializeResult,
  buildMcpAppToolResultNotificationParams,
  clampMcpAppHeight,
  extractHtmlFromResourceContents,
  extractMcpAppResourceUri,
  extractPromptTextFromMcpAppParams,
  injectMcpAppCsp,
  isAllowedMcpAppMessageOrigin,
  isJsonRpcMessage,
  isSafeExternalUrl,
  parseMcpToolName,
  type JsonRpcIncomingMessage,
  type McpAppAttachDetail,
  type McpToolResultMeta,
} from './mcpAppProtocol'
import './mcpApp.css'

interface ToolMetaCacheEntry {
  resourceUri?: string
  title?: string
}

const toolMetaCache = new Map<string, ToolMetaCacheEntry | null>()

function readRecord(value: unknown): Record<string, unknown> | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null
  return value as Record<string, unknown>
}

function postJsonRpc(target: Window | null | undefined, payload: Record<string, unknown>): void {
  if (!target) return
  target.postMessage({ jsonrpc: '2.0', ...payload }, '*')
}

function useResolvedMcpAppMeta(
  toolName: string,
  mcpMeta: McpToolResultMeta | undefined,
  baseUrl: string,
) {
  const parsed = useMemo(() => parseMcpToolName(toolName), [toolName])
  const inlineResourceUri = useMemo(() => extractMcpAppResourceUri(mcpMeta), [mcpMeta])
  const [fetched, setFetched] = useState<ToolMetaCacheEntry | null>(null)

  useEffect(() => {
    if (!parsed || inlineResourceUri) return
    const cacheKey = `${baseUrl}::${parsed.serverName}::${parsed.toolName}`
    if (toolMetaCache.has(cacheKey)) {
      setFetched(toolMetaCache.get(cacheKey) ?? null)
      return
    }
    let cancelled = false
    mcpGetAppToolMeta(baseUrl, { serverName: parsed.serverName, toolName: parsed.toolName })
      .then(res => {
        const entry = res.meta?.resourceUri
          ? { resourceUri: res.meta.resourceUri, title: res.meta.title }
          : null
        toolMetaCache.set(cacheKey, entry)
        if (!cancelled) setFetched(entry)
      })
      .catch(() => {
        // 瞬态网络/启动失败不永久写入负缓存，允许后续渲染自动重试
        if (!cancelled) setFetched(null)
      })
    return () => {
      cancelled = true
    }
  }, [parsed, inlineResourceUri, baseUrl])

  if (!parsed) return null
  const resourceUri = inlineResourceUri ?? fetched?.resourceUri
  if (!resourceUri) return null
  return {
    serverName: parsed.serverName,
    shortToolName: parsed.toolName,
    resourceUri,
    title: fetched?.title ?? parsed.toolName,
  }
}

export function McpAppFrame({
  toolName,
  input,
  result,
}: {
  toolName: string
  input: Record<string, unknown>
  result: {
    content: string
    isError: boolean
    mcpMeta?: McpToolResultMeta
  }
}) {
  const baseUrl = getRuntimeBaseUrl()
  const resolved = useResolvedMcpAppMeta(toolName, result.mcpMeta, baseUrl)
  const resolvedServerName = resolved?.serverName
  const resolvedResourceUri = resolved?.resourceUri

  const [html, setHtml] = useState<string | null>(null)
  const securedHtml = useMemo(() => (html ? injectMcpAppCsp(html) : null), [html])
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [reloadToken, setReloadToken] = useState(0)
  const [iframeHeight, setIframeHeight] = useState(MCP_APP_DEFAULT_HEIGHT)
  const [fullscreen, setFullscreen] = useState(false)
  const [collapsed, setCollapsed] = useState(false)
  const [attachToast, setAttachToast] = useState<string | null>(null)
  const attachTimerRef = useRef<number | null>(null)

  const iframeRef = useRef<HTMLIFrameElement | null>(null)
  const displayModeRef = useRef<'inline' | 'fullscreen'>('inline')
  const latestInputRef = useRef(input)
  const latestResultRef = useRef(result)
  const initializedRef = useRef(false)

  displayModeRef.current = fullscreen ? 'fullscreen' : 'inline'
  latestInputRef.current = input
  latestResultRef.current = result

  const loadResource = useCallback(async () => {
    if (!resolvedServerName || !resolvedResourceUri) return
    setLoading(true)
    setError(null)
    initializedRef.current = false
    try {
      const response = await mcpReadAppResource(baseUrl, {
        serverName: resolvedServerName,
        uri: resolvedResourceUri,
      })
      const extracted = extractHtmlFromResourceContents(response.contents)
      if (!extracted) {
        setError('MCP 服务器返回了空的 UI 资源。')
        setHtml(null)
      } else {
        setHtml(extracted)
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载 MCP App 资源失败。')
      setHtml(null)
    } finally {
      setLoading(false)
    }
  }, [baseUrl, resolvedServerName, resolvedResourceUri])

  useEffect(() => {
    if (!resolvedServerName || !resolvedResourceUri) return
    void loadResource()
  }, [resolvedServerName, resolvedResourceUri, reloadToken, loadResource])

  useEffect(() => {
    if (!resolvedServerName || !html) return
    const currentIframe = iframeRef.current

    const sendToolContext = () => {
      const target = iframeRef.current?.contentWindow
      if (!target) return
      postJsonRpc(target, {
        method: 'ui/notifications/tool-input',
        params: { arguments: latestInputRef.current ?? {} },
      })
      postJsonRpc(target, {
        method: 'ui/notifications/tool-result',
        params: buildMcpAppToolResultNotificationParams(latestResultRef.current),
      })
    }

    const handleMessage = (event: MessageEvent) => {
      const frameWindow = iframeRef.current?.contentWindow
      if (!frameWindow || event.source !== frameWindow) return
      // 仅接受沙箱 srcDoc 的不透明源 "null"，阻止 iframe 自导航到外部源后接管 JSON-RPC 通道
      if (!isAllowedMcpAppMessageOrigin(event.origin)) return
      if (!isJsonRpcMessage(event.data)) return

      const msg: JsonRpcIncomingMessage = event.data
      const method = msg.method
      const params = readRecord(msg.params) ?? {}
      const id = msg.id
      if (!method) return

      if (method === 'ui/initialize' && id !== undefined) {
        postJsonRpc(frameWindow, { id, result: buildMcpAppInitializeResult(displayModeRef.current) })
        return
      }
      if (method === 'ui/notifications/initialized') {
        initializedRef.current = true
        sendToolContext()
        return
      }
      if (method === 'ui/notifications/size-changed') {
        const nextHeight = clampMcpAppHeight(params.height)
        if (nextHeight !== null) setIframeHeight(nextHeight)
        return
      }
      if (method === 'tools/call' && id !== undefined) {
        const callName = typeof params.name === 'string' ? params.name : ''
        const callArgs = readRecord(params.arguments) ?? {}
        if (!callName) {
          postJsonRpc(frameWindow, { id, error: { code: -32602, message: 'Missing tool name' } })
          return
        }
        mcpCallAppTool(baseUrl, {
          serverName: resolvedServerName,
          name: callName,
          arguments: callArgs,
          sessionId: useSessionStore.getState().activeId ?? undefined,
        })
          .then(res => postJsonRpc(iframeRef.current?.contentWindow, { id, result: res }))
          .catch(err => postJsonRpc(iframeRef.current?.contentWindow, {
            id,
            error: { code: -32000, message: err instanceof Error ? err.message : 'Tool call failed' },
          }))
        return
      }
      if (method === 'resources/read' && id !== undefined) {
        const uri = typeof params.uri === 'string' ? params.uri : ''
        if (!uri) {
          postJsonRpc(frameWindow, { id, error: { code: -32602, message: 'Missing resource uri' } })
          return
        }
        mcpReadAppResource(baseUrl, { serverName: resolvedServerName, uri })
          .then(res => postJsonRpc(iframeRef.current?.contentWindow, { id, result: res }))
          .catch(err => postJsonRpc(iframeRef.current?.contentWindow, {
            id,
            error: { code: -32002, message: err instanceof Error ? err.message : 'Resource read failed' },
          }))
        return
      }
      if (method === 'ui/open-link' && id !== undefined) {
        const url = params.url
        if (isSafeExternalUrl(url)) {
          if (window.mutarkHost?.openExternal) {
            void window.mutarkHost.openExternal(url)
          } else {
            window.open(url, '_blank', 'noopener,noreferrer')
          }
          postJsonRpc(frameWindow, { id, result: {} })
        } else {
          postJsonRpc(frameWindow, { id, error: { code: -32602, message: 'Blocked unsafe URL scheme' } })
        }
        return
      }
      if (method === 'ui/request-display-mode' && id !== undefined) {
        const nextMode = params.mode === 'fullscreen' ? 'fullscreen' : 'inline'
        setFullscreen(nextMode === 'fullscreen')
        postJsonRpc(frameWindow, { id, result: { mode: nextMode } })
        return
      }
      if ((method === 'ui/message' || method === 'ui/update-model-context') && id !== undefined) {
        const text = extractPromptTextFromMcpAppParams(params)
        if (text) {
          const detail: McpAppAttachDetail = {
            text,
            mode: method === 'ui/message' ? 'message' : 'context',
            source: resolvedServerName,
          }
          window.dispatchEvent(new CustomEvent(MCP_APP_ATTACH_EVENT, { detail }))
          setAttachToast(method === 'ui/message' ? '已填入输入框' : '已附加到输入框')
          if (attachTimerRef.current !== null) window.clearTimeout(attachTimerRef.current)
          attachTimerRef.current = window.setTimeout(() => setAttachToast(null), 2200)
        }
        postJsonRpc(frameWindow, { id, result: {} })
        return
      }
      if (id !== undefined) {
        postJsonRpc(frameWindow, { id, error: { code: -32601, message: `Unsupported MCP App method: ${method}` } })
      }
    }

    window.addEventListener('message', handleMessage)
    const observer = new MutationObserver(() => {
      postJsonRpc(iframeRef.current?.contentWindow, {
        method: 'ui/notifications/host-context-changed',
        params: buildMcpAppHostContext(displayModeRef.current),
      })
    })
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] })

    return () => {
      window.removeEventListener('message', handleMessage)
      observer.disconnect()
      if (currentIframe?.contentWindow) {
        postJsonRpc(currentIframe.contentWindow, {
          id: `teardown-${Date.now()}`,
          method: 'ui/resource-teardown',
          params: {},
        })
      }
    }
  }, [baseUrl, resolvedServerName, html])

  useEffect(() => {
    if (!initializedRef.current) return
    postJsonRpc(iframeRef.current?.contentWindow, {
      method: 'ui/notifications/tool-result',
      params: buildMcpAppToolResultNotificationParams(result),
    })
  }, [result])

  useEffect(() => {
    if (!initializedRef.current) return
    postJsonRpc(iframeRef.current?.contentWindow, {
      method: 'ui/notifications/host-context-changed',
      params: buildMcpAppHostContext(fullscreen ? 'fullscreen' : 'inline'),
    })
  }, [fullscreen])

  useEffect(() => {
    if (!fullscreen) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setFullscreen(false)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [fullscreen])

  if (!resolved) return null

  const header = (
    <div className="mcp-app-header">
      <div className="mcp-app-title-group">
        <span className="mcp-app-title">{resolved.title}</span>
        <span className="mcp-app-badge">{resolved.serverName}</span>
        {attachToast && <span className="mcp-app-badge" style={{ color: 'var(--success, #16a34a)' }}>✓ {attachToast}</span>}
      </div>
      <div className="mcp-app-actions">
        <button type="button" className="mcp-app-btn" onClick={() => setReloadToken(v => v + 1)}>
          重新加载
        </button>
        <button type="button" className="mcp-app-btn" onClick={() => setFullscreen(v => !v)}>
          {fullscreen ? '退出全屏' : '全屏'}
        </button>
        <button
          type="button"
          className="mcp-app-btn mcp-app-close-btn"
          title={fullscreen ? '退出全屏（Esc）' : '收起视图'}
          aria-label={fullscreen ? '退出全屏' : '关闭视图'}
          onClick={() => {
            if (fullscreen) setFullscreen(false)
            else setCollapsed(true)
          }}
        >
          ×
        </button>
      </div>
    </div>
  )

  const renderBody = (height: number | string) => {
    if (loading) {
      return (
        <div className="mcp-app-state" style={{ height: typeof height === 'number' ? `${height}px` : height }}>
          正在加载交互视图…
        </div>
      )
    }
    if (error) {
      return (
        <div className="mcp-app-error">
          <strong>无法渲染 MCP App</strong>
          <span className="mcp-app-error-detail">{error}</span>
          <button type="button" className="mcp-app-btn" onClick={() => setReloadToken(v => v + 1)}>
            重试
          </button>
        </div>
      )
    }
    if (!securedHtml) return null
    return (
      <iframe
        ref={iframeRef}
        className="mcp-app-iframe"
        title={`MCP App: ${resolved.title}`}
        srcDoc={securedHtml}
        sandbox="allow-scripts allow-downloads"
        style={{ height: typeof height === 'number' ? `${height}px` : height }}
      />
    )
  }

  // 全屏/收起仅通过 CSS 类与隐藏切换，保持单一持久化 <iframe> 实例不卸载（保留 WebGL/CAD/交互状态）
  return (
    <>
      {!fullscreen && collapsed && (
        <button
          type="button"
          className="mcp-app-reopen"
          onClick={() => setCollapsed(false)}
          title={`展开 ${resolved.title}`}
        >
          <span>{resolved.title}</span>
          <span className="mcp-app-badge">{resolved.serverName}</span>
          <span className="mcp-app-reopen-hint">展开视图</span>
        </button>
      )}
      <div
        className={fullscreen ? 'mcp-app-modal-backdrop' : 'mcp-app-inline-host'}
        style={!fullscreen && collapsed ? { display: 'none' } : undefined}
        role={fullscreen ? 'dialog' : undefined}
        aria-modal={fullscreen ? true : undefined}
        aria-label={fullscreen ? resolved.title : undefined}
        onClick={fullscreen ? e => { if (e.target === e.currentTarget) setFullscreen(false) } : undefined}
      >
        <div
          className={fullscreen ? 'mcp-app-modal' : 'mcp-app-frame'}
          data-testid={fullscreen ? 'mcp-app-frame-fullscreen' : 'mcp-app-frame'}
        >
          {header}
          {renderBody(fullscreen ? '78vh' : iframeHeight)}
        </div>
      </div>
    </>
  )
}
