import { describe, test, expect, beforeEach, afterEach } from 'bun:test'
import { mkdtempSync, rmSync, readFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { SwarmBoard } from '../src/runtime/swarm/board.ts'

let dir: string
let file: string

beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), 'mutark-board-'))
  file = join(dir, 'swarm', 'board.jsonl')
})
afterEach(() => {
  rmSync(dir, { recursive: true, force: true })
})

describe('SwarmBoard', () => {
  test('seq 从 1 单调递增，并发发帖不重复', async () => {
    const board = await SwarmBoard.open(file)
    const results = await Promise.all(
      Array.from({ length: 10 }, (_, i) => board.post({ agent: 'coordinator', text: `hello ${i}` })),
    )
    const seqs = results.map(r => r.seq).sort((a, b) => a - b)
    expect(seqs).toEqual([1, 2, 3, 4, 5, 6, 7, 8, 9, 10])
    expect(board.head).toBe(10)
    const lines = readFileSync(file, 'utf-8').trim().split('\n')
    expect(lines).toHaveLength(10)
  })

  test('重开 board.jsonl 后 head 与消息恢复', async () => {
    const board = await SwarmBoard.open(file)
    await board.post({ agent: 'a', text: 'one' })
    await board.post({ agent: 'b', text: 'two' })
    const board2 = await SwarmBoard.open(file)
    expect(board2.head).toBe(2)
    expect(board2.readAll().map(r => r.text)).toEqual(['one', 'two'])
  })

  test('since/limit/seqs/频道过滤', async () => {
    const board = await SwarmBoard.open(file)
    await board.post({ agent: 'a', text: 'main 1' })
    await board.post({ agent: 'a', text: 'chan 1', channel: 'ui' })
    await board.post({ agent: 'b', text: 'main 2' })
    expect(board.read({ since: 1 }).map(r => r.seq)).toEqual([2, 3])
    expect(board.read({ seqs: [3, 1] }).map(r => r.seq)).toEqual([1, 3])
    expect(board.read({ channel: 'ui' }).map(r => r.seq)).toEqual([2])
    expect(board.read({ limit: 1 }).map(r => r.seq)).toEqual([3])
  })

  test('频道控制消息 create/subscribe/archive 持久化', async () => {
    const board = await SwarmBoard.open(file)
    await board.post({
      agent: 'coordinator',
      text: 'create',
      kind: 'system',
      control: { op: 'create', channel: 'ui', topic: '界面' },
    })
    await board.post({
      agent: 'coordinator',
      text: 'subscribe',
      kind: 'system',
      control: { op: 'subscribe', channel: 'ui', members: ['parser'] },
    })
    expect(board.channel('ui')?.topic).toBe('界面')
    expect(board.channel('ui')?.subscribers).toEqual(['parser'])
    await board.post({
      agent: 'coordinator',
      text: 'archive',
      kind: 'system',
      control: { op: 'archive', channel: 'ui' },
    })
    const board2 = await SwarmBoard.open(file)
    expect(board2.channel('ui')?.archived).toBe(true)
    expect(board2.channel('ui')?.subscribers).toEqual(['parser'])
  })

  test('压测：1000 帖顺序写入、重开 head 正确、尾部分页快', async () => {
    const board = await SwarmBoard.open(file)
    const start = Date.now()
    for (let i = 0; i < 1000; i++) {
      await board.post({ agent: i % 2 === 0 ? 'coordinator' : 'parser', text: `msg ${i} @coordinator` })
    }
    expect(board.head).toBe(1000)
    expect(Date.now() - start).toBeLessThan(5000)
    const reopened = await SwarmBoard.open(file)
    expect(reopened.head).toBe(1000)
    const tail = reopened.read({ limit: 50 })
    expect(tail).toHaveLength(50)
    expect(tail[tail.length - 1]!.seq).toBe(1000)
    expect(tail[0]!.seq).toBe(951)
  })

  test('waitForPost 会被新帖唤醒；超时返回 null', async () => {
    const board = await SwarmBoard.open(file)
    const pending = board.waitForPost(0, r => r.text.includes('ping'), 2000)
    await board.post({ agent: 'a', text: 'noise' })
    await board.post({ agent: 'a', text: 'ping' })
    const hit = await pending
    expect(hit?.text).toBe('ping')
    const timeout = await board.waitForPost(999, () => true, 50)
    expect(timeout).toBeNull()
  })

  test('增量索引：lastPostSeq/lastPostTime/hasPostSince/queryTail/readTailMatching', async () => {
    const board = await SwarmBoard.open(file)
    await board.post({ agent: 'alice', text: 'p1', time: 100 })
    await board.post({ agent: 'bob', text: 'p2', time: 200, kind: 'brief' })
    await board.post({ agent: 'alice', text: 'p3', time: 300 })

    expect(board.lastPostSeq('alice')).toBe(3)
    expect(board.lastPostTime('alice')).toBe(300)
    expect(board.lastPostSeq('nobody')).toBeNull()
    expect(board.hasPostSince('alice', 2)).toBe(true)
    expect(board.hasPostSince('bob', 2)).toBe(false)

    const page = board.queryTail({ since: 1, before: 3, limit: 10 })
    expect(page.total).toBe(1)
    expect(page.items.map(r => r.seq)).toEqual([2])

    const nonBrief = board.readTailMatching(5, r => r.kind !== 'brief')
    expect(nonBrief.map(r => r.seq)).toEqual([1, 3])
  })
})
