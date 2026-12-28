import { afterAll, describe, expect, test } from 'bun:test'
import { parseWindowsProxyServer } from '../src/runtime/persist/runtimeSettings.js'
import { assertPublicHttpUrl, WebFetchTool, WebSearchTool } from '../src/runtime/tools/builtin.js'
import {
  decodeBingUrl,
  decodeDdgUrl,
  detectNativeSearchKind,
  fetchWithAnthropicNativeWebFetch,
  parseBingHtml,
  parseDdgHtml,
  searchWithActiveModel,
} from '../src/runtime/tools/webSearchProviders.js'
import type { ProviderConfig } from '../src/runtime/proxy/provider.js'

describe('Windows 系统代理解析与代理模式 SSRF 校验', () => {
  test('parseWindowsProxyServer 正确解析单地址与分协议 ProxyServer', () => {
    expect(parseWindowsProxyServer('127.0.0.1:7890')).toEqual({
      http: 'http://127.0.0.1:7890',
      https: 'http://127.0.0.1:7890',
      all: 'http://127.0.0.1:7890',
    })
    expect(parseWindowsProxyServer('http=127.0.0.1:7897;https=127.0.0.1:7898;socks=127.0.0.1:7899')).toEqual({
      http: 'http://127.0.0.1:7897',
      https: 'http://127.0.0.1:7898',
      all: 'socks5://127.0.0.1:7899',
    })
  })

  test('assertPublicHttpUrl 在 viaProxy=true 时放行公网域名但仍严格拦截内网/回环/元数据/本地主机', async () => {
    for (const bad of [
      'http://127.0.0.1/',
      'http://localhost:8080/',
      'http://sub.localhost/',
      'http://169.254.169.254/latest/meta-data',
      'http://10.0.0.1/',
      'http://[::ffff:127.0.0.1]/',
      'file:///etc/passwd',
    ]) {
      await expect(assertPublicHttpUrl(bad, { viaProxy: true })).rejects.toThrow()
    }
    const u = await assertPublicHttpUrl('https://nonexistent-proxy-resolved.invalid/docs', { viaProxy: true })
    expect(u.hostname).toBe('nonexistent-proxy-resolved.invalid')
  })
})

describe('原生模型搜索协议识别与免费搜索解析修复', () => {
  test('detectNativeSearchKind 准确识别各主流供应商（含使用 Anthropic 兼容端点的国产模型）', () => {
    const mk = (p: Partial<ProviderConfig>): ProviderConfig => ({
      providerId: 'custom',
      apiFormat: 'anthropic',
      apiKey: 'k',
      defaultModel: 'm',
      ...p,
    })
    expect(detectNativeSearchKind(mk({ providerId: 'anthropic', apiFormat: 'anthropic' }), 'claude-sonnet-4-5')).toBe('anthropic')
    expect(detectNativeSearchKind(mk({ providerId: 'zhipu', baseURL: 'https://open.bigmodel.cn/api/anthropic', apiFormat: 'anthropic' }), 'glm-5')).toBe('zhipu')
    expect(detectNativeSearchKind(mk({ providerId: 'kimi', baseURL: 'https://api.moonshot.cn/anthropic', apiFormat: 'anthropic' }), 'kimi-k2-turbo-preview')).toBe('kimi')
    expect(detectNativeSearchKind(mk({ providerId: 'deepseek', baseURL: 'https://api.deepseek.com/anthropic', apiFormat: 'anthropic' }), 'deepseek-chat')).toBe('deepseek')
    expect(detectNativeSearchKind(mk({ baseURL: 'https://dashscope.aliyuncs.com/compatible-mode/v1', apiFormat: 'openai-compat' }), 'qwen-plus')).toBe('qwen')
    expect(detectNativeSearchKind(mk({ baseURL: 'https://openrouter.ai/api/v1', apiFormat: 'openai-compat' }), 'openai/gpt-4o')).toBe('openrouter')
    expect(detectNativeSearchKind(mk({ baseURL: 'https://generativelanguage.googleapis.com/v1beta/openai', apiFormat: 'openai-compat' }), 'gemini-2.5-flash')).toBe('gemini')
    expect(detectNativeSearchKind(mk({ providerId: 'openai-compat', baseURL: 'https://api.openai.com/v1', apiFormat: 'openai-compat' }), 'gpt-5')).toBe('openai')
  })

  test('DuckDuckGo HTML 解码 uddg 真实 URL、支持任意属性顺序并识别反爬页', () => {
    expect(decodeDdgUrl('//duckduckgo.com/l/?uddg=https%3A%2F%2Fdocs.python.org%2F3%2F&amp;rut=abc')).toBe(
      'https://docs.python.org/3/',
    )
    const html = `
      <div class="result">
        <a href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fbun.sh%2Fdocs" class="result__a">Bun &amp; Docs</a>
        <div class="result__snippet">Fast JS runtime &amp; bundler</div>
      </div>
    `
    const hits = parseDdgHtml(html, 5)
    expect(hits).toEqual([
      { title: 'Bun & Docs', url: 'https://bun.sh/docs', snippet: 'Fast JS runtime & bundler' },
    ])
    expect(() => parseDdgHtml('<div class="anomaly-modal">Unfortunately, bots use DuckDuckGo too.</div>', 5)).toThrow(/反爬/)
  })

  test('Bing HTML 解析与 ck/a base64 重定向解码', () => {
    const encoded = 'a1' + Buffer.from('https://react.dev/learn', 'utf-8').toString('base64').replace(/=+$/, '')
    expect(decodeBingUrl(`https://www.bing.com/ck/a?u=${encoded}&ntb=1`)).toBe('https://react.dev/learn')
    const html = `
      <ol id="b_results">
        <li class="b_algo">
          <h2><a href="https://www.bing.com/ck/a?u=${encoded}">React 官方文档</a></h2>
          <p>The library for web and native user interfaces.</p>
        </li>
      </ol>
    `
    expect(parseBingHtml(html, 5)).toEqual([
      { title: 'React 官方文档', url: 'https://react.dev/learn', snippet: 'The library for web and native user interfaces.' },
    ])
  })
})

describe('端到端原生模型搜索与原生 WebFetch（本地 mock 上游服务）', () => {
  let receivedAnthropicToolType = ''
  let receivedResponsesToolType = ''
  let kimiRounds = 0

  const mockServer = Bun.serve({
    hostname: '127.0.0.1',
    port: 0,
    async fetch(req) {
      const url = new URL(req.url)
      const body = (await req.json().catch(() => ({}))) as Record<string, any>

      if (url.pathname === '/anthropic/v1/messages') {
        const tool = Array.isArray(body.tools) ? body.tools[0] : null
        receivedAnthropicToolType = String(tool?.type ?? '')
        if (receivedAnthropicToolType === 'web_fetch_20250910') {
          return Response.json({
            content: [
              {
                type: 'web_fetch_tool_result',
                content: {
                  type: 'web_fetch_result',
                  content: {
                    title: 'Native Fetched Doc',
                    source: { data: 'This page was extracted by Anthropic native web_fetch_20250910.' },
                  },
                },
              },
            ],
          })
        }
        return Response.json({
          content: [
            { type: 'server_tool_use', id: 'srv_1', name: 'web_search', input: { query: 'bun 1.3' } },
            {
              type: 'web_search_tool_result',
              tool_use_id: 'srv_1',
              content: [
                { type: 'web_search_result', title: 'Bun v1.3 Release', url: 'https://bun.sh/blog/bun-v1.3', page_age: '2 days ago' },
              ],
            },
            {
              type: 'text',
              text: 'Bun v1.3 发布了更快的打包器和完整 SQLite 增强。',
              citations: [
                {
                  type: 'web_search_result_location',
                  url: 'https://bun.sh/blog/bun-v1.3',
                  title: 'Bun v1.3 Release',
                  cited_text: 'Bun v1.3 brings faster bundling and built-in SQLite improvements.',
                },
              ],
            },
          ],
        })
      }

      if (url.pathname === '/openai/v1/responses') {
        receivedResponsesToolType = String(body.tools?.[0]?.type ?? '')
        return Response.json({
          output: [
            { type: 'web_search_call', status: 'completed' },
            {
              type: 'message',
              content: [
                {
                  type: 'output_text',
                  text: 'Electron 42 使用更新版 Chromium 引擎。',
                  annotations: [
                    { type: 'url_citation', title: 'Electron Releases', url: 'https://www.electronjs.org/releases' },
                  ],
                },
              ],
            },
          ],
        })
      }

      if (url.pathname === '/api/paas/v4/web_search') {
        return Response.json({
          search_result: [
            { title: '智谱开放平台', link: 'https://open.bigmodel.cn/dev/api', content: 'GLM 原生联网搜索结果', media: 'BigModel' },
          ],
        })
      }

      if (url.pathname === '/v1/chat/completions') {
        kimiRounds++
        if (kimiRounds === 1) {
          return Response.json({
            choices: [
              {
                finish_reason: 'tool_calls',
                message: {
                  role: 'assistant',
                  tool_calls: [{ id: 'call_ws', type: 'function', function: { name: '$web_search', arguments: '{"query":"moonshot"}' } }],
                },
              },
            ],
          })
        }
        return Response.json({
          choices: [
            {
              finish_reason: 'stop',
              message: {
                role: 'assistant',
                content: '参考 [Moonshot 文档](https://platform.moonshot.cn/docs)，Kimi 原生搜索已生效。',
              },
            },
          ],
        })
      }

      return new Response('not found', { status: 404 })
    },
  })

  afterAll(() => mockServer.stop(true))

  test('WebSearchTool 在 auto 模式下优先调用 Anthropic 原生 web_search_20250305（不降级 DuckDuckGo）', async () => {
    const res = await WebSearchTool.execute(
      { query: 'bun 1.3', maxResults: 5 },
      {
        cwd: process.cwd(),
        agentId: 'main',
        signal: new AbortController().signal,
        getSessionProvider: () => ({
          model: 'claude-sonnet-4-5',
          provider: {
            providerId: 'anthropic',
            apiFormat: 'anthropic',
            apiKey: 'sk-ant-test',
            baseURL: `http://127.0.0.1:${mockServer.port}/anthropic`,
            defaultModel: 'claude-sonnet-4-5',
          },
        }),
      },
    )
    expect(receivedAnthropicToolType).toBe('web_search_20250305')
    expect(typeof res !== 'string' && res.isError).toBe(false)
    const text = typeof res === 'string' ? res : res.content
    expect(text).toContain('Anthropic 原生搜索')
    expect(text).toContain('https://bun.sh/blog/bun-v1.3')
    expect(text).not.toContain('DuckDuckGo')
  })

  test('searchWithActiveModel 支持 OpenAI Responses API、智谱 GLM 与 Kimi 原生搜索', async () => {
    const sig = new AbortController().signal

    const oa = await searchWithActiveModel(
      'electron 42',
      5,
      {
        model: 'gpt-5',
        provider: {
          providerId: 'openai-compat',
          apiFormat: 'openai-compat',
          apiKey: 'sk-oa',
          baseURL: `http://127.0.0.1:${mockServer.port}/openai/v1`,
          defaultModel: 'gpt-5',
        },
      },
      sig,
    )
    expect(receivedResponsesToolType).toBe('web_search_preview')
    expect(oa.hits[0]?.url).toBe('https://www.electronjs.org/releases')

    const zp = await searchWithActiveModel(
      'glm',
      5,
      {
        model: 'glm-5',
        provider: {
          providerId: 'zhipu',
          apiFormat: 'anthropic',
          apiKey: 'sk-zp',
          baseURL: `http://127.0.0.1:${mockServer.port}/api/anthropic`,
          defaultModel: 'glm-5',
        },
      },
      sig,
    )
    expect(zp.providerLabel).toContain('智谱 GLM 原生搜索')
    expect(zp.hits[0]?.url).toBe('https://open.bigmodel.cn/dev/api')

    const km = await searchWithActiveModel(
      'moonshot',
      5,
      {
        model: 'kimi-k2-turbo-preview',
        provider: {
          providerId: 'kimi',
          apiFormat: 'anthropic',
          apiKey: 'sk-km',
          baseURL: `http://127.0.0.1:${mockServer.port}/anthropic`,
          defaultModel: 'kimi-k2-turbo-preview',
        },
      },
      sig,
    )
    expect(kimiRounds).toBe(2)
    expect(km.providerLabel).toContain('Kimi 原生搜索')
    expect(km.hits[0]?.url).toBe('https://platform.moonshot.cn/docs')
  })

  test('fetchWithAnthropicNativeWebFetch 解析 web_fetch_20250910；WebFetchTool 对内网地址绝不走外部兜底', async () => {
    const native = await fetchWithAnthropicNativeWebFetch(
      'https://example.com/article',
      {
        model: 'claude-sonnet-4-5',
        provider: {
          providerId: 'anthropic',
          apiFormat: 'anthropic',
          apiKey: 'sk-ant-test',
          baseURL: `http://127.0.0.1:${mockServer.port}/anthropic`,
          defaultModel: 'claude-sonnet-4-5',
        },
      },
      10_000,
      new AbortController().signal,
    )
    expect(native).toContain('Native Fetched Doc')
    expect(native).toContain('Anthropic native web_fetch_20250910')

    const blocked = await WebFetchTool.execute(
      { url: 'http://127.0.0.1:9999/secret' },
      { cwd: process.cwd(), agentId: 'main', signal: new AbortController().signal },
    )
    expect(typeof blocked !== 'string' && blocked.isError).toBe(true)
    expect(typeof blocked !== 'string' ? blocked.content : blocked).toContain('拒绝访问内网')
  })
})
