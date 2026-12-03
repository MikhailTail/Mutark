/**
 * SwarmRoster —— 花名册（对齐 Antigravity members.json）
 *
 * 持久化字段包含 brief，使重启后 stopped 成员可被 @ 复活
 * （用 brief + 板面历史重建新回合；模型上下文无法恢复）。
 */

import { readFile } from 'node:fs/promises'
import { atomicWrite } from './paths.js'
import type { SwarmMemberState, SwarmRole, SwarmWorkspaceInfo } from '../shared/events.js'
import { isMemberOfGroup } from './mentions.js'

export interface SwarmMemberRecord {
  name: string
  role: SwarmRole
  /** 由谁 add（coordinator 或某个 worker 的名字） */
  addedBy: string
  brief: string
  model: string
  /** 内部会话标识（'swarm:<name>'），用于权限/事件 */
  conversationId: string
  state: SwarmMemberState
  wakeMode: 'mentions' | 'any'
  waitSince: number | null
  lastReadSeq: number
  lastInjectedSeq: number
  lastNudgedSeq: number
  lastParkBlockedSeq: number
  killed: boolean
  channels: string[]
  workspace?: SwarmWorkspaceInfo
  quotaBlocked: boolean
  failures: number
  /** 该成员每回合最大轮数（对齐 cc-haha maxTurns；缺省不限制） */
  maxTurns?: number
  /** 最近一次停止/失败原因（UI 展示） */
  reason?: string
  createdAt: number
  updatedAt: number
  /** 重启后防复活风暴：只有 seq > baseline 的匹配帖才触发复活 */
  restoreBaselineSeq?: number
}

export interface SwarmCoordinatorRecord {
  model: string
  lastReadSeq: number
  state: SwarmMemberState
  updatedAt: number
}

export interface SwarmRosterFile {
  version: 1
  title: string
  restored?: boolean
  coordinator: SwarmCoordinatorRecord
  members: Record<string, SwarmMemberRecord>
  updatedAt: number
}

export class SwarmRoster {
  title = ''
  restored = false
  coordinator: SwarmCoordinatorRecord
  private members = new Map<string, SwarmMemberRecord>()
  /** 串行化落盘，避免并发 atomicWrite 在 Windows 上 rename 冲突 */
  private saveChain: Promise<void> = Promise.resolve()

  constructor(
    private readonly file: string,
    coordinator: SwarmCoordinatorRecord,
  ) {
    this.coordinator = coordinator
  }

  static async load(
    file: string,
    defaults: { model: string; ignoreRestore?: boolean },
  ): Promise<SwarmRoster> {
    let raw: string | null = null
    try {
      raw = await readFile(file, 'utf-8')
    } catch {
      raw = null
    }
    if (!raw) {
      const roster = new SwarmRoster(file, {
        model: defaults.model,
        lastReadSeq: 0,
        state: 'waiting',
        updatedAt: Date.now(),
      })
      return roster
    }
    let parsed: SwarmRosterFile
    try {
      parsed = JSON.parse(raw) as SwarmRosterFile
    } catch {
      const roster = new SwarmRoster(file, { model: defaults.model, lastReadSeq: 0, state: 'waiting', updatedAt: Date.now() })
      return roster
    }
    const roster = new SwarmRoster(file, {
      model: parsed.coordinator?.model || defaults.model,
      lastReadSeq: parsed.coordinator?.lastReadSeq ?? 0,
      state: parsed.coordinator?.state ?? 'waiting',
      updatedAt: parsed.coordinator?.updatedAt ?? Date.now(),
    })
    roster.title = parsed.title || ''
    roster.restored = Boolean(parsed.restored)
    for (const [name, rec] of Object.entries(parsed.members ?? {})) {
      if (!rec || typeof rec !== 'object') continue
      roster.members.set(name, {
        ...rec,
        name,
        role: rec.role ?? 'worker',
        addedBy: rec.addedBy ?? 'coordinator',
        brief: rec.brief ?? '',
        state: rec.state ?? 'stopped',
        wakeMode: rec.wakeMode ?? 'mentions',
        waitSince: rec.waitSince ?? null,
        lastReadSeq: rec.lastReadSeq ?? 0,
        lastInjectedSeq: rec.lastInjectedSeq ?? 0,
        lastNudgedSeq: rec.lastNudgedSeq ?? 0,
        lastParkBlockedSeq: rec.lastParkBlockedSeq ?? 0,
        killed: Boolean(rec.killed),
        channels: rec.channels?.length ? rec.channels : ['main'],
        quotaBlocked: Boolean(rec.quotaBlocked),
        failures: rec.failures ?? 0,
        createdAt: rec.createdAt ?? Date.now(),
        updatedAt: rec.updatedAt ?? Date.now(),
      })
    }
    return roster
  }

  get(name: string): SwarmMemberRecord | undefined {
    return this.members.get(name)
  }

  list(): SwarmMemberRecord[] {
    return [...this.members.values()].sort((a, b) => a.createdAt - b.createdAt)
  }

  names(): string[] {
    return this.list().map(m => m.name)
  }

  aliveNames(): string[] {
    return this.list().filter(m => !m.killed).map(m => m.name)
  }

  upsert(record: SwarmMemberRecord): SwarmMemberRecord {
    record.updatedAt = Date.now()
    this.members.set(record.name, record)
    return record
  }

  update(name: string, patch: Partial<SwarmMemberRecord>): SwarmMemberRecord | undefined {
    const rec = this.members.get(name)
    if (!rec) return undefined
    Object.assign(rec, patch, { updatedAt: Date.now() })
    return rec
  }

  remove(name: string): boolean {
    return this.members.delete(name)
  }

  /** 名字/编号组成员展开 */
  expand(name: string): string[] {
    const lower = name.toLowerCase()
    const out: string[] = []
    for (const rec of this.members.values()) {
      if (rec.name === lower || isMemberOfGroup(rec.name, lower)) out.push(rec.name)
    }
    return out
  }

  channelSubscribers(channel: string): string[] {
    const ch = channel.toLowerCase()
    return this.list()
      .filter(m => !m.killed && m.channels.includes(ch))
      .map(m => m.name)
  }

  setCoordinatorRead(seq: number): void {
    this.coordinator.lastReadSeq = Math.max(this.coordinator.lastReadSeq, seq)
    this.coordinator.updatedAt = Date.now()
  }

  async save(): Promise<void> {
    const run = async (): Promise<void> => {
      const file: SwarmRosterFile = {
        version: 1,
        title: this.title,
        restored: this.restored,
        coordinator: this.coordinator,
        members: Object.fromEntries(this.members),
        updatedAt: Date.now(),
      }
      await atomicWrite(this.file, JSON.stringify(file, null, 2) + '\n')
    }
    this.saveChain = this.saveChain.then(run, run)
    return this.saveChain
  }
}
