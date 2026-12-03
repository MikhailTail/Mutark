import { describe, test, expect } from 'bun:test'
import {
  activeNodeNames,
  buildGraphFrames,
  graphNames,
  graphPositions,
} from '../desktop/src/features/swarm/swarmLayout.ts'
import {
  recipientsOf,
  shouldGroup,
  tokenizeBoardText,
} from '../desktop/src/features/swarm/swarmBoardFormat.ts'
import {
  attentionRank,
  groupWorkstreams,
  mergeAttention,
  sortAttention,
} from '../desktop/src/features/swarm/swarmView.ts'
import type { SwarmBoardPost, SwarmMemberView, SwarmViewFile } from '../desktop/src/stores/swarmStore.ts'

function member(name: string, over: Partial<SwarmMemberView> = {}): SwarmMemberView {
  return {
    name,
    role: 'worker',
    model: 'm',
    state: 'waiting',
    wakeMode: 'mentions',
    waitSince: 0,
    lastReadSeq: 0,
    lastPostSeq: null,
    unread: 0,
    channels: ['main'],
    ...over,
  }
}

function post(seq: number, agent: string, over: Partial<SwarmBoardPost> = {}): SwarmBoardPost {
  return { seq, agent, text: '', time: 1000 * seq, mentions: [], ...over }
}

describe('Swarm Graph 纯函数', () => {
  test('buildGraphFrames 累计 @ 边（组名/@all 展开）', () => {
    const members = [member('parser-1'), member('parser-2'), member('verifier')]
    const posts = [
      post(1, 'coordinator', { mentions: ['parser'] }),
      post(2, 'coordinator', { mentionsAll: true }),
      post(3, 'parser-1', { mentions: ['verifier'] }),
    ]
    const frames = buildGraphFrames(posts, members, true)
    expect(frames).toHaveLength(3)
    const last = [...frames[2]!.edges.values()]
    expect(last.some(e => e.from === 'coordinator' && e.to === 'parser-1' && e.count === 2)).toBe(true)
    expect(last.some(e => e.from === 'coordinator' && e.to === 'verifier')).toBe(true)
    expect(last.some(e => e.from === 'parser-1' && e.to === 'verifier')).toBe(true)
    // 不展开 @all 时没有全边
    const noAll = buildGraphFrames(posts, members, false)
    expect([...noAll[1]!.edges.values()].filter(e => e.from === 'coordinator')).toHaveLength(2)
  })

  test('graphPositions 与 hideInactive', () => {
    const names = graphNames([member('a'), member('b')])
    const pos = graphPositions(names, 900, 480)
    expect(pos.get('coordinator')).toEqual({ x: 450, y: 240 })
    expect(pos.get('a')).toBeTruthy()
    const all = activeNodeNames({ names, hideInactive: false, frame: null, liveEdges: [] })
    expect(all.size).toBe(3)
    const hidden = activeNodeNames({
      names,
      hideInactive: true,
      frame: null,
      liveEdges: [{ from: 'coordinator', to: 'a', count: 1 }],
    })
    expect([...hidden].sort()).toEqual(['a', 'coordinator'])
  })
})

describe('Board 文本格式化', () => {
  test('tokenize 识别 @提及 / @#频道 / #序号', () => {
    const segs = tokenizeBoardText('@parser 请看 #12，@#ui 也看下 a@b.com')
    expect(segs.some(s => s.kind === 'mention' && s.text === '@parser')).toBe(true)
    expect(segs.some(s => s.kind === 'mention' && s.text === '@#ui')).toBe(true)
    expect(segs.some(s => s.kind === 'seq' && s.seq === 12)).toBe(true)
    // 邮箱不切
    expect(segs.some(s => s.kind === 'mention' && s.text === '@b')).toBe(false)
  })

  test('recipientsOf 组名/@all/频道', () => {
    const members = [member('parser-1'), member('parser-2'), member('verifier', { channels: ['ui'] })]
    expect(recipientsOf(post(1, 'coordinator', { mentions: ['parser'] }), members).sort()).toEqual([
      'parser-1',
      'parser-2',
    ])
    expect(recipientsOf(post(2, 'coordinator', { mentionsAll: true }), members)).toContain('all')
    expect(recipientsOf(post(3, 'coordinator', { mentionsChannels: ['ui'] }), members)).toContain('#ui')
  })

  test('10 分钟内同人合并', () => {
    expect(shouldGroup(post(1, 'a'), post(2, 'a'))).toBe(true)
    expect(shouldGroup(post(1, 'a'), post(2, 'b'))).toBe(false)
    expect(shouldGroup(post(1, 'a', { time: 0 }), post(2, 'a', { time: 20 * 60_000 }))).toBe(false)
  })
})

describe('Overview 纯函数', () => {
  test('attention 排序与合并 system', () => {
    expect(attentionRank('decision')).toBeLessThan(attentionRank('failure'))
    const merged = mergeAttention(
      [{ id: 'v1', kind: 'fyi', severity: 'low', title: 'v', why: 'w', refs: [] }],
      [{ id: 's1', kind: 'quota', severity: 'high', title: 's', why: 'w', refs: [] }],
    )
    expect(merged.map(x => x.id)).toEqual(['s1', 'v1'])
    expect(
      sortAttention([
        { id: 'a', kind: 'fyi' },
        { id: 'b', kind: 'decision' },
      ]).map(x => x.id),
    ).toEqual(['b', 'a'])
  })

  test('threads 分组与无 threads 回退', () => {
    const view = {
      version: 1,
      as_of_seq: 1,
      updated_at: '',
      headline: '',
      workstreams: [
        { id: 'ws-1', title: 'A', owners: [], state: 'active', refs: [] },
        { id: 'ws-2', title: 'B', owners: [], state: 'done', refs: [] },
      ],
      threads: [{ id: 't-1', title: 'T', goal: 'g', workstreams: ['ws-2', 'ws-1'], attention: [] }],
    } as unknown as SwarmViewFile
    const groups = groupWorkstreams(view)
    expect(groups).toHaveLength(1)
    expect(groups[0]!.workstreamIds).toEqual(['ws-2', 'ws-1'])
    const fallback = groupWorkstreams({ ...view, threads: undefined } as unknown as SwarmViewFile)
    expect(fallback).toHaveLength(1)
    expect(fallback[0]!.workstreamIds.length).toBe(2)
  })
})
