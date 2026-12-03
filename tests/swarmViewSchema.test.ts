import { describe, test, expect } from 'bun:test'
import {
  validateSwarmView,
  validateSwarmPlan,
  sortAttention,
  SWARM_VIEW_MAX_BYTES,
} from '../src/runtime/swarm/viewSchema.ts'

const ctx = { headSeq: 10, members: ['parser', 'verifier'] }

function view(over: Record<string, unknown> = {}): string {
  return JSON.stringify({
    version: 1,
    as_of_seq: 8,
    updated_at: '2026-12-01T00:00:00Z',
    headline: 'Parser rewrite underway',
    attention: [
      { id: 'att-a', kind: 'fyi', severity: 'low', title: 'fyi', why: 'x', refs: [{ seq: 3 }] },
      { id: 'att-b', kind: 'decision', severity: 'high', title: 'decide', why: 'y', refs: [{ member: 'parser' }] },
    ],
    workstreams: [
      { id: 'ws-1', title: 'Parser', owners: ['parser'], state: 'active', refs: [{ seq: 2 }] },
    ],
    threads: [{ id: 't-1', title: 'Parser', goal: 'fix parser', workstreams: ['ws-1'], attention: ['att-b'] }],
    ...over,
  })
}

describe('view.json / plan.json 校验', () => {
  test('合法 view 通过，并给出未核验引用', () => {
    const res = validateSwarmView(
      view({ attention: [{ id: 'att-a', kind: 'fyi', severity: 'low', title: 'x', why: 'y', refs: [{ seq: 99 }] }] }),
      ctx,
    )
    expect(res.ok).toBe(true)
    expect(res.unverified).toContain('att-a:#99')
  })

  test('闭枚举之外的 kind 被拒绝', () => {
    const res = validateSwarmView(
      view({ attention: [{ id: 'att-a', kind: 'nope', severity: 'low', title: 'x', why: 'y', refs: [{ seq: 1 }] }] }),
      ctx,
    )
    expect(res.ok).toBe(false)
  })

  test('超过 64KB 被拒绝', () => {
    const huge = view({ headline: 'x'.repeat(SWARM_VIEW_MAX_BYTES) })
    const res = validateSwarmView(huge, ctx)
    expect(res.ok).toBe(false)
    expect(res.error).toContain('65536')
  })

  test('reel 帧只接受图片扩展名', () => {
    const res = validateSwarmView(
      view({
        reel: {
          frames: [
            { path: '/tmp/a.png', seq: 1, caption: 'a' },
            { path: '/tmp/b.txt', seq: 2, caption: 'b' },
          ],
        },
      }),
      ctx,
    )
    expect(res.ok).toBe(true)
    expect(res.warnings.some(w => w.item === '/tmp/b.txt')).toBe(true)
  })

  test('attention 排序 decision 优先于 fyi', () => {
    const sorted = sortAttention([
      { id: '1', kind: 'fyi' },
      { id: '2', kind: 'decision' },
      { id: '3', kind: 'failure' },
    ])
    expect(sorted.map(x => x.id)).toEqual(['2', '3', '1'])
  })

  test('plan.json 校验', () => {
    const ok = validateSwarmPlan(
      JSON.stringify({
        version: 1,
        goal: { title: 'Ship parser', line: 'Two fixes left' },
        tasks: { parser: 'fix parser' },
        threads: [{ id: 't-1', title: 'Parser', goal: 'fix it', tasks: ['parser'] }],
      }),
    )
    expect(ok.ok).toBe(true)
    expect(validateSwarmPlan('{"goal":{}}').ok).toBe(false)
  })
})
