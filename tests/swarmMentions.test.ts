import { describe, test, expect } from 'bun:test'
import {
  parseMentions,
  expandName,
  isMemberOfGroup,
  isValidMemberName,
  isVisibleTo,
  postWakes,
} from '../src/runtime/swarm/mentions.ts'

describe('@提及解析（对齐 Antigravity）', () => {
  test('词首、大小写不敏感、多种分隔符', () => {
    const m = parseMentions('请 @Parser 看 #3，然后 @ALL 注意；@VERIFIER-2 复核')
    expect(m.names.sort()).toEqual(['parser', 'verifier-2'])
    expect(m.mentionedAll).toBe(true)
  })

  test('邮箱与黏连字符不触发', () => {
    const m = parseMentions('mail me a@b.com, foo@bar, @x_1!')
    expect(m.names).toEqual(['x_1'])
  })

  test('@#channel 单独解析', () => {
    const m = parseMentions('@#ui 看这里，@#main 不该用')
    expect(m.channels.sort()).toEqual(['main', 'ui'])
    expect(m.names).toEqual([])
  })

  test('组寻址：@parser 展开 parser-1..k；@parser-1 只中一个', () => {
    const names = ['parser-1', 'parser-2', 'verifier']
    expect(expandName('parser', names).sort()).toEqual(['parser-1', 'parser-2'])
    expect(expandName('parser-1', names)).toEqual(['parser-1'])
    expect(expandName('nobody', names)).toEqual([])
    expect(isMemberOfGroup('parser-12', 'parser')).toBe(true)
    expect(isMemberOfGroup('parserextra', 'parser')).toBe(false)
  })

  test('成员名合法性与保留字', () => {
    expect(isValidMemberName('parser')).toBe(true)
    expect(isValidMemberName('parser-1')).toBe(true)
    expect(isValidMemberName('All')).toBe(false)
    expect(isValidMemberName('coordinator')).toBe(false)
    expect(isValidMemberName('1abc')).toBe(false)
  })

  test('可见性：频道/提及/角色', () => {
    expect(isVisibleTo({ channel: 'main' }, { name: 'a', channels: [] })).toBe(true)
    expect(isVisibleTo({ channel: 'ui' }, { name: 'a', channels: ['ui'] })).toBe(true)
    expect(isVisibleTo({ channel: 'ui' }, { name: 'a', channels: [] })).toBe(false)
    expect(isVisibleTo({ channel: 'ui', mentions: ['a'] }, { name: 'a', channels: [] })).toBe(true)
    expect(isVisibleTo({ channel: 'ui' }, { name: 'n', channels: [], role: 'narrator' })).toBe(true)
  })

  test('唤醒条件：mentionsOnly 语义', () => {
    const roster = ['parser', 'verifier']
    const member = { name: 'parser', channels: ['main'] }
    expect(postWakes({ mentions: ['parser'] }, member, roster)).toBe(true)
    expect(postWakes({ mentionsAll: true }, member, roster)).toBe(true)
    expect(postWakes({ mentions: ['verifier'] }, member, roster)).toBe(false)
    expect(postWakes({ text: '无 @ 的帖子' } as never, member, roster)).toBe(false)
    expect(
      postWakes({ mentionsChannels: ['ui'] }, { name: 'parser', channels: ['ui'] }, roster),
    ).toBe(true)
  })
})
