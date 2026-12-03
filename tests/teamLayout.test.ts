import { describe, test, expect } from 'bun:test'
import {
  layoutAgents,
  computeTaskDepths,
  memberSkinName,
} from '../desktop/src/features/teams/teamLayout.ts'

describe('computeTaskDepths', () => {
  test('无依赖 = 0，单层依赖 = 1，多层 = 递增', () => {
    const tasks = {
      t1: { taskId: 't1', subject: 'a', status: 'done', blockedBy: [] },
      t2: { taskId: 't2', subject: 'b', status: 'in_progress', blockedBy: ['t1'] },
      t3: { taskId: 't3', subject: 'c', status: 'blocked', blockedBy: ['t2'] },
      t4: { taskId: 't4', subject: 'd', status: 'blocked', blockedBy: ['t2', 't3'] },
    }
    expect(computeTaskDepths(tasks)).toEqual({ t1: 0, t2: 1, t3: 2, t4: 3 })
  })

  test('无效依赖 id 视为 0；环不死循环', () => {
    const tasks = {
      a: { taskId: 'a', subject: 'a', status: 'blocked', blockedBy: ['ghost'] },
      b: { taskId: 'b', subject: 'b', status: 'blocked', blockedBy: ['c'] },
      c: { taskId: 'c', subject: 'c', status: 'blocked', blockedBy: ['b'] },
    }
    const d = computeTaskDepths(tasks)
    expect(d.a).toBe(1) // ghost 无效 → 0，a=1
    expect(typeof d.b).toBe('number') // 不抛异常
    expect(typeof d.c).toBe('number')
  })
})

describe('layoutAgents', () => {
  test('leader 居中 28%，子成员分两行', () => {
    const agents = {
      main: { agentId: 'main', name: 'main', agentType: 'leader', status: 'running' },
      a1: { agentId: 'a1', name: 'a1', agentType: 'sub', status: 'running', parentAgentId: 'main' },
      a2: { agentId: 'a2', name: 'a2', agentType: 'sub', status: 'running', parentAgentId: 'main' },
      b1: { agentId: 'b1', name: 'b1', agentType: 'sub', status: 'running', parentAgentId: 'a1' },
    }
    const pos = layoutAgents(agents)
    expect(pos.main).toEqual({ xPct: 50, yPct: 28 })
    expect(pos.a1!.yPct).toBe(56) // 有第三行时第二行上移
    expect(pos.b1!.yPct).toBe(82)
    // 两个第二行成员 X 不同
    expect(pos.a1!.xPct).not.toBe(pos.a2!.xPct)
  })

  test('单个子成员居中', () => {
    const agents = {
      main: { agentId: 'main', name: 'main', agentType: 'leader', status: 'running' },
      a1: { agentId: 'a1', name: 'a1', agentType: 'sub', status: 'running', parentAgentId: 'main' },
    }
    const pos = layoutAgents(agents)
    expect(pos.a1).toEqual({ xPct: 50, yPct: 60 })
  })
})

describe('memberSkinName', () => {
  test('角色关键词映射', () => {
    expect(memberSkinName({ role: 'frontend', agentId: 'x1' })).toBe('Grumm')
    expect(memberSkinName({ role: 'qa', agentId: 'x2' })).toBe('MHF_Alex')
    // leader（main）固定用 LEADER_SKIN = Notch，与成员区分
    expect(memberSkinName({ name: 'leader', agentId: 'x3' })).toBe('Notch')
    expect(memberSkinName({ agentId: 'main' })).toBe('Notch')
    expect(memberSkinName({ role: 'docs', agentId: 'x4' })).toBe('MHF_Herobrine')
  })
  test('未命中用 agentId 稳定哈希', () => {
    const a = memberSkinName({ agentId: 'agent-abc' })
    const b = memberSkinName({ agentId: 'agent-abc' })
    expect(a).toBe(b) // 稳定
  })
})
