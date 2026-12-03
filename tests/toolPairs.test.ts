import { describe, test, expect } from 'bun:test'
import { sanitizeToolPairs } from '../src/runtime/loop/AgentStateMachine.ts'
import type { ChatMessage } from '../src/runtime/proxy/types.ts'

const asst = (blocks: ChatMessage['content']): ChatMessage => ({ role: 'assistant', content: blocks })
const user = (blocks: ChatMessage['content']): ChatMessage => ({ role: 'user', content: blocks })
const toolUse = (id: string) => ({ type: 'tool_use' as const, id, name: 'Read', input: {} })
const toolResult = (id: string) => ({ type: 'tool_result' as const, tool_use_id: id, content: 'ok' })

function everyToolUseAnswered(msgs: ChatMessage[]): boolean {
  for (let i = 0; i < msgs.length; i++) {
    const m = msgs[i]!
    if (m.role !== 'assistant') continue
    const uses = m.content.filter(b => b.type === 'tool_use')
    const next = msgs[i + 1]
    const answered = new Set<string>()
    if (next && next.role === 'user') for (const b of next.content) if (b.type === 'tool_result') answered.add(b.tool_use_id)
    for (const u of uses) if (!answered.has((u as { id: string }).id)) return false
  }
  return true
}

describe('sanitizeToolPairs —— 修复悬空 tool_use', () => {
  test('正常配对不受影响', () => {
    const msgs = [user([{ type: 'text', text: 'hi' }]), asst([toolUse('a')]), user([toolResult('a')])]
    const out = sanitizeToolPairs(msgs)
    expect(out).toHaveLength(3)
    expect(everyToolUseAnswered(out)).toBe(true)
  })

  test('末尾悬空 tool_use 补中断 result', () => {
    const msgs = [user([{ type: 'text', text: 'hi' }]), asst([toolUse('a')])]
    const out = sanitizeToolPairs(msgs)
    expect(everyToolUseAnswered(out)).toBe(true)
    const last = out[out.length - 1]!
    expect(last.content.some(b => b.type === 'tool_result' && b.tool_use_id === 'a')).toBe(true)
  })

  test('中间悬空 tool_use（后面还有 user 消息）也能修复', () => {
    const msgs = [
      user([{ type: 'text', text: 'hi' }]),
      asst([toolUse('a')]), // 悬空
      user([{ type: 'text', text: '继续' }]),
      asst([{ type: 'text', text: 'ok' }]),
    ]
    const out = sanitizeToolPairs(msgs)
    expect(everyToolUseAnswered(out)).toBe(true)
    // 原有的后续 user 文本仍保留
    const joined = out.filter(m => m.role === 'user').flatMap(m => m.content).filter(b => b.type === 'text').map(b => (b as { text: string }).text).join(' ')
    expect(joined).toContain('继续')
  })

  test('同一 assistant 多个 tool_use 部分缺失', () => {
    const msgs = [user([{ type: 'text', text: 'q' }]), asst([toolUse('a'), toolUse('b')]), user([toolResult('a')])]
    const out = sanitizeToolPairs(msgs)
    expect(everyToolUseAnswered(out)).toBe(true)
  })
})
