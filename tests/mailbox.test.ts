import { describe, test, expect } from 'bun:test'
import { Mailbox } from '../src/runtime/orchestrator/mailbox.ts'

describe('Mailbox', () => {
  test('广播：每个收件人都能读到（不被第一个 claim 吃掉）', () => {
    const mb = new Mailbox()
    mb.send({ from: 'a', to: '*', summary: 'hi', body: 'hi', broadcastTargets: ['a', 'b', 'c'] })
    const b1 = mb.claimUnread('b')
    const c1 = mb.claimUnread('c')
    expect(b1.length).toBe(1)
    expect(c1.length).toBe(1) // 修复前 c 会拿到 0（共享对象已被 b 标记已读）
    expect(mb.claimUnread('b').length).toBe(0) // 再读为空
  })

  test('点对点：只有收件人能读到', () => {
    const mb = new Mailbox()
    mb.send({ from: 'a', to: 'b', summary: 'x', body: 'x' })
    expect(mb.claimUnread('b').length).toBe(1)
    expect(mb.claimUnread('c').length).toBe(0)
  })

  test('发给 main 的消息可被认领（leader 会 drain），history 保留', () => {
    const mb = new Mailbox()
    mb.send({ from: 'a', to: 'main', summary: '汇报', body: 'done' })
    // main 有收件箱，orchestrator 在 spawn 返回时 claimUnread('main') 取走
    expect(mb.claimUnread('main').length).toBe(1)
    expect(mb.getHistory().length).toBe(1)
  })
})
