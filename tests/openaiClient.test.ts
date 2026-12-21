import { describe, test, expect } from 'bun:test'
import {
  _toOpenAiMessages as toOpenAiMessages,
  _convertMessage as convertMessage,
  OpenAiCompatModelClient,
} from '../src/runtime/proxy/openaiClient.ts'

describe('OpenAI 兼容客户端：消息转换', () => {
  test('system + 用户文本', () => {
    const msgs = toOpenAiMessages({
      model: 'm', system: 'sys',
      messages: [{ role: 'user', content: [{ type: 'text', text: '你好' }] }],
      tools: [], maxTokens: 100,
    })
    expect(msgs[0]).toEqual({ role: 'system', content: 'sys' })
    expect(msgs[1]).toEqual({ role: 'user', content: '你好' })
  })

  test('assistant 的 tool_use → tool_calls', () => {
    const out = convertMessage({
      role: 'assistant',
      content: [
        { type: 'text', text: '调用中' },
        { type: 'tool_use', id: 'call_1', name: 'Read', input: { path: 'a.txt' } },
      ],
    })
    expect(out.length).toBe(1)
    expect((out[0] as any).role).toBe('assistant')
    expect((out[0] as any).content).toBe('调用中')
    expect((out[0] as any).tool_calls[0].id).toBe('call_1')
    expect(JSON.parse((out[0] as any).tool_calls[0].function.arguments)).toEqual({ path: 'a.txt' })
  })

  test('user 的 tool_result → role:tool 消息', () => {
    const out = convertMessage({
      role: 'user',
      content: [{ type: 'tool_result', tool_use_id: 'call_1', content: '文件内容' }],
    })
    expect(out).toEqual([{ role: 'tool', tool_call_id: 'call_1', content: '文件内容' }])
  })

  test('user 的图片块 → image_url（data URL）', () => {
    const out = convertMessage({
      role: 'user',
      content: [
        { type: 'text', text: '看这张图' },
        { type: 'image', source: { type: 'base64', media_type: 'image/png', data: 'iVBORw0KGgo=' } },
      ],
    })
    expect(out).toHaveLength(1)
    const msg = out[0] as any
    expect(msg.role).toBe('user')
    expect(Array.isArray(msg.content)).toBe(true)
    expect(msg.content[0]).toEqual({ type: 'text', text: '看这张图' })
    expect(msg.content[1]).toEqual({
      type: 'image_url',
      image_url: { url: 'data:image/png;base64,iVBORw0KGgo=' },
    })
  })
})

/** 把若干 SSE chunk 拼成 OpenAI 兼容流式响应体 */
function sseBody(chunks: unknown[]): string {
  return chunks.map(c => `data: ${JSON.stringify(c)}\n\n`).join('') + 'data: [DONE]\n\n'
}

/** 运行一次 OpenAiCompatModelClient.stream，收集 tool_use_start / tool_use_complete 的 name */
async function collectToolNames(chunks: unknown[]): Promise<Array<{ type: string; name: string }>> {
  const origFetch = globalThis.fetch
  globalThis.fetch = (async () => new Response(sseBody(chunks), { status: 200 })) as unknown as typeof fetch
  try {
    const client = new OpenAiCompatModelClient({ apiKey: 'k', baseURL: 'http://x/v1' })
    const names: Array<{ type: string; name: string }> = []
    for await (const ev of client.stream({
      model: 'm', system: '',
      messages: [{ role: 'user', content: [{ type: 'text', text: 'hi' }] }],
      tools: [{ name: 'Read', description: '', inputSchema: {} }], maxTokens: 100,
    })) {
      if (ev.type === 'tool_use_start' || ev.type === 'tool_use_complete') {
        names.push({ type: ev.type, name: ev.name })
      }
    }
    return names
  } finally {
    globalThis.fetch = origFetch
  }
}

describe('OpenAI 兼容客户端：流式 tool_calls 工具名累积', () => {
  test('单 chunk 完整工具名不重复拼接', async () => {
    // 回归：首个分片同时带着 name，曾因「初始化时赋名 + 后续又 +=」被写成 ReadRead
    const names = await collectToolNames([
      { choices: [{ delta: { tool_calls: [{ index: 0, id: 'c1', function: { name: 'Read' } }] } }] },
      { choices: [{ delta: { tool_calls: [{ index: 0, function: { arguments: '{"path":"a.txt"}' } }] } }] },
      { choices: [{ delta: {}, finish_reason: 'tool_calls' }] },
    ])
    expect(names).toEqual([
      { type: 'tool_use_start', name: 'Read' },
      { type: 'tool_use_complete', name: 'Read' },
    ])
  })

  test('工具名被拆成多个 chunk 时正确拼接（不得首片双写）', async () => {
    // 回归：首个分片 'Re' 曾被写成 'ReRe'，完整名为 'ReRead' 而非 'Read'
    const names = await collectToolNames([
      { choices: [{ delta: { tool_calls: [{ index: 0, id: 'c1', function: { name: 'Re' } }] } }] },
      { choices: [{ delta: { tool_calls: [{ index: 0, function: { name: 'ad' } }] } }] },
      { choices: [{ delta: { tool_calls: [{ index: 0, function: { arguments: '{}' } }] } }] },
      { choices: [{ delta: {}, finish_reason: 'tool_calls' }] },
    ])
    expect(names).toEqual([
      { type: 'tool_use_start', name: 'Re' },
      { type: 'tool_use_complete', name: 'Read' },
    ])
  })

  test('同一 tool_call 重复下发完整名字时只保留一份', async () => {
    const names = await collectToolNames([
      { choices: [{ delta: { tool_calls: [{ index: 0, id: 'c1', function: { name: 'Read' } }] } }] },
      { choices: [{ delta: { tool_calls: [{ index: 0, function: { name: 'Read' } }] } }] },
      { choices: [{ delta: { tool_calls: [{ index: 0, function: { arguments: '{}' } }] } }] },
      { choices: [{ delta: {}, finish_reason: 'tool_calls' }] },
    ])
    expect(names).toEqual([
      { type: 'tool_use_start', name: 'Read' },
      { type: 'tool_use_complete', name: 'Read' },
    ])
  })

  test('多工具调用各自独立累积工具名', async () => {
    const names = await collectToolNames([
      { choices: [{ delta: { tool_calls: [{ index: 0, id: 'c0', function: { name: 'Bash' } }] } }] },
      { choices: [{ delta: { tool_calls: [{ index: 1, id: 'c1', function: { name: 'Gl' } }] } }] },
      { choices: [{ delta: { tool_calls: [{ index: 1, function: { name: 'ob' } }] } }] },
      { choices: [{ delta: {}, finish_reason: 'tool_calls' }] },
    ])
    expect(names).toEqual([
      { type: 'tool_use_start', name: 'Bash' },
      { type: 'tool_use_start', name: 'Gl' },
      { type: 'tool_use_complete', name: 'Bash' },
      { type: 'tool_use_complete', name: 'Glob' },
    ])
  })
})
