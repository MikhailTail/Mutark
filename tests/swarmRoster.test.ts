import { describe, test, expect, beforeEach, afterEach } from 'bun:test'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { SwarmRoster, type SwarmMemberRecord } from '../src/runtime/swarm/roster.ts'

let dir: string
let file: string

beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), 'mutark-roster-'))
  file = join(dir, 'swarm', 'members.json')
})
afterEach(() => {
  rmSync(dir, { recursive: true, force: true })
})

function rec(name: string, over: Partial<SwarmMemberRecord> = {}): SwarmMemberRecord {
  return {
    name,
    role: 'worker',
    addedBy: 'coordinator',
    brief: `brief ${name}`,
    model: 'm',
    conversationId: `swarm:${name}`,
    state: 'waiting',
    wakeMode: 'mentions',
    waitSince: 1,
    lastReadSeq: 1,
    lastInjectedSeq: 1,
    lastNudgedSeq: 0,
    lastParkBlockedSeq: 0,
    killed: false,
    channels: ['main'],
    quotaBlocked: false,
    failures: 0,
    createdAt: 1,
    updatedAt: 1,
    ...over,
  }
}

describe('SwarmRoster', () => {
  test('保存/加载保留 brief 与游标', async () => {
    const roster = await SwarmRoster.load(file, { model: 'm' })
    roster.title = 'parser rewrite'
    roster.upsert(rec('parser', { lastReadSeq: 7 }))
    await roster.save()
    const loaded = await SwarmRoster.load(file, { model: 'x' })
    expect(loaded.title).toBe('parser rewrite')
    expect(loaded.get('parser')?.brief).toBe('brief parser')
    expect(loaded.get('parser')?.lastReadSeq).toBe(7)
    expect(loaded.names()).toEqual(['parser'])
  })

  test('expand 组名与频道订阅者', async () => {
    const roster = await SwarmRoster.load(file, { model: 'm' })
    roster.upsert(rec('parser-1', { channels: ['main', 'ui'] }))
    roster.upsert(rec('parser-2'))
    roster.upsert(rec('verifier', { role: 'verifier', channels: ['ui'] }))
    expect(roster.expand('parser').sort()).toEqual(['parser-1', 'parser-2'])
    expect(roster.channelSubscribers('ui').sort()).toEqual(['parser-1', 'verifier'])
    roster.update('parser-2', { killed: true })
    expect(roster.aliveNames()).not.toContain('parser-2')
    expect(roster.channelSubscribers('ui')).not.toContain('parser-2')
  })

  test('文件损坏时按空花名册处理', async () => {
    const fs = await import('node:fs')
    fs.mkdirSync(join(dir, 'swarm'), { recursive: true })
    fs.writeFileSync(file, '{broken')
    const roster = await SwarmRoster.load(file, { model: 'm' })
    expect(roster.names()).toEqual([])
  })
})
