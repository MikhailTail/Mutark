import { describe, test, expect } from 'bun:test'
import { _toOpenAiMessages as toOpenAiMessages, _convertMessage as convertMessage } from '../src/runtime/proxy/openaiClient.ts'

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
