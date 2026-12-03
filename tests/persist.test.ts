import { describe, test, expect, beforeEach, afterEach } from 'bun:test'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { EventLog } from '../src/runtime/persist/jsonl.ts'
import { IndexDb } from '../src/runtime/persist/sqlite.ts'

let dir: string

beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), 'mutark-test-'))
})
afterEach(() => {
  rmSync(dir, { recursive: true, force: true })
})

describe('EventLog', () => {
  test('append 分配递增 seq，可从磁盘读回', async () => {
    const log = new EventLog(dir, 's1')
    await log.init()
    const e1 = await log.append('status', { status: 'idle' })
    const e2 = await log.append('status', { status: 'done' })
    expect(e1.seq).toBe(1)
    expect(e2.seq).toBe(2)

    const all = await log.readAll()
    expect(all.length).toBe(2)
    const since = await log.readSince(1)
    expect(since.length).toBe(1)
    expect(since[0]!.seq).toBe(2)
  })

  test('重新打开可恢复 lastSeq', async () => {
    const log1 = new EventLog(join(dir, 'a'), 's1')
    await log1.init()
    await log1.append('status', {})
    await log1.append('status', {})

    const log2 = new EventLog(join(dir, 'a'), 's1')
    await log2.init()
    const e3 = await log2.append('status', {})
    expect(e3.seq).toBe(3)
  })
})

describe('IndexDb', () => {
  test('session upsert 与查询', () => {
    const db = new IndexDb(join(dir, 'index.sqlite'))
    db.upsertSession({ id: 's1', cwd: '/tmp', title: 'hi', createdAt: 1, updatedAt: 1, lastSeq: 0 })
    db.updateSessionSeq('s1', 5)
    const row = db.getSession('s1')!
    expect(row.lastSeq).toBe(5)
    expect(db.listSessions().length).toBe(1)
    db.close()
  })

  test('task 依赖字段以 JSON 存储、按 session 查', () => {
    const db = new IndexDb(join(dir, 'index.sqlite'))
    db.upsertTask({
      taskId: 't1',
      sessionId: 's1',
      subject: 'task',
      description: null,
      status: 'ready',
      ownerId: null,
      blockedBy: JSON.stringify(['t0']),
      updatedAt: 1,
    })
    const tasks = db.listTasks('s1')
    expect(tasks.length).toBe(1)
    expect(JSON.parse(tasks[0]!.blockedBy)).toEqual(['t0'])
    db.close()
  })

  test('agent 与 plan 写入读回', () => {
    const db = new IndexDb(join(dir, 'index.sqlite'))
    db.upsertAgent({
      agentId: 'a1',
      sessionId: 's1',
      name: 'dev',
      role: 'backend',
      parentAgentId: null,
      teamName: 't',
      worktree: '/wt/a1',
      planId: 'p1',
      status: 'running',
      color: '#fff',
      agentType: 'general-purpose',
      updatedAt: 1,
    })
    expect(db.listAgents('s1').length).toBe(1)

    db.upsertPlan('p1', 's1', 't', 1, 'draft', '{"members":[]}')
    expect(db.getPlan('p1')!.planId).toBe('p1')
    expect(db.listPlans('s1').length).toBe(1)
    db.close()
  })
})
