import { describe, test, expect } from 'bun:test'
import { teamPlanRecordSchema } from '../src/runtime/orchestrator/teamPlan.ts'

describe('teamPlan schema', () => {
  test('accepts a minimal valid plan', () => {
    const r = teamPlanRecordSchema.safeParse({
      schemaVersion: 1,
      planId: 'p1',
      sessionId: 's1',
      teamName: 't1',
      incarnationId: 'i1',
      revision: 1,
      state: 'draft',
      workDir: '/tmp',
      leaderRuntime: { providerId: 'anthropic', modelId: 'claude' },
      members: [],
      tasks: [],
      createdAt: 1,
      updatedAt: 1,
    })
    if (!r.success) console.error(r.error.message)
    expect(r.success).toBe(true)
  })
})
