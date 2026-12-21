import { describe, expect, test } from 'bun:test'
import type { ChatItem } from '../desktop/src/stores/sessionStore'
import { activityStatus, activityTiming, activityTitle, formatDuration, groupChatItems, toolStatus } from '../desktop/src/features/chat/activityGroupModel'

const tool = (id: string, toolName: string, extra: Partial<ChatItem> = {}): ChatItem => ({ id, kind: 'tool_call', toolName, input: {}, ...extra })

describe('activityGroupModel', () => {
  test('连续普通工具跨类别合并，Agent 单独分组，正文断组', () => {
    const items: ChatItem[] = [
      tool('r1', 'Read', { input: { path: 'a.ts' } }),
      tool('s1', 'Grep', { input: { pattern: 'x' } }),
      tool('t1', 'TodoWrite'),
      tool('a1', 'Agent'),
      { id: 'm', kind: 'assistant_text', text: 'done' },
      tool('r2', 'Read'),
    ]
    const groups = groupChatItems(items)
    expect(groups.map(item => item.kind)).toEqual(['activity', 'agents', 'assistant_text', 'activity'])
    expect(groups[0]).toMatchObject({ kind: 'activity', items: items.slice(0, 3) })
  })

  test('摘要按类别首次出现顺序去重文件', () => {
    const items = [
      tool('a', 'Edit', { input: { path: 'src/a.ts' } }),
      tool('b', 'Edit', { input: { path: 'src/a.ts' } }),
      tool('c', 'Grep', { input: { pattern: 'x' } }),
      tool('d', 'Grep', { input: { pattern: 'y' } }),
    ]
    expect(activityTitle(items)).toBe('编辑 1 个文件 · a.ts、搜索 2 次')
  })

  test('正文、系统提示和每条压缩记录均保留，连续 Agent 使用独立的稳定键', () => {
    const read = tool('read', 'Read')
    const agents = [tool('agent1', 'Agent'), tool('agent2', 'Agent')]
    const boundaries: ChatItem[] = [
      { id: 'u', kind: 'user' }, { id: 's', kind: 'system' }, { id: 'n', kind: 'notice' },
      { id: 'c1', kind: 'context_compacted' }, { id: 'c2', kind: 'context_compacted' },
    ]
    const groups = groupChatItems([read, ...agents, ...boundaries.flatMap(b => [b, tool(b.id + 'x', 'Write')])])
    expect(groups[0]).toMatchObject({ kind: 'activity', items: [read] })
    expect(groups[1]).toMatchObject({ kind: 'agents', items: agents })
    expect(groups[1]?.id).toBe(groupChatItems(agents.slice(0, 1))[0]?.id)
    boundaries.forEach((boundary, i) => {
      expect(groups[2 + 2 * i]).toBe(boundary)
      expect(groups[3 + 2 * i]?.kind).toBe('activity')
    })
    expect(groupChatItems([read, tool('cmd', 'Bash')])[0]?.id).toBe(groups[0]?.id)
  })

  test('同名文件按完整路径区分，任务合并，搜索按次统计', () => {
    const items = [
      tool('1', 'Read', { input: { path: 'src/a.ts' } }),
      tool('2', 'Glob'), tool('3', 'TaskCreate'),
      tool('4', 'Read', { input: { file_path: 'other/a.ts' } }),
      tool('5', 'Read', { input: { path: 'test/b.ts' } }),
      tool('6', 'TodoWrite'), tool('7', 'TaskUpdate'), tool('8', 'TaskList'),
    ]
    expect(activityTitle(items)).toBe('读取 3 个文件、搜索 1 次、管理任务')
    expect(activityTitle([
      tool('a', 'MultiEdit', { input: { file_path: 'src\\builtin.ts' } }),
      tool('b', 'Edit', { input: { path: 'src/builtin.ts' } }),
      tool('c', 'Write', { input: { path: 'src/builtin.ts' } }),
    ])).toBe('编辑 1 个文件 · builtin.ts、创建 1 个文件 · builtin.ts')
  })

  test('单条命令优先真实描述，多条按条统计', () => {
    const cmd = tool('cmd', 'Bash', { input: { description: ' 查看启动日志 ', command: 'bun run start' } })
    expect(activityTitle([cmd])).toBe('查看启动日志')
    expect(activityTitle([cmd, tool('ps', 'PowerShell')])).toBe('运行 2 条命令')
    expect(activityTitle([tool('b', 'Bash')])).toBe('运行 1 条命令')
  })

  test('终态优先于旧字段，拒绝、错误和中止均计入未成功项', () => {
    const outcomes: ReturnType<typeof toolStatus>[] = ['success', 'denied', 'cancelled', 'invalid', 'error']
    const calls = outcomes.map(outcome => tool(outcome, 'Edit', {
      result: { content: '', isError: false, outcome },
    }))
    expect(calls.map(toolStatus)).toEqual(outcomes)
    expect(activityStatus(calls).failed).toBe(4)
    expect(toolStatus(tool('old', 'Bash', { result: { content: '', isError: true, cancelled: true } }))).toBe('cancelled')
  })

  test('回放缺时不补当前时间，排队不计时，起点 0 有效', () => {
    const result = { content: '', isError: false }
    const done = tool('done', 'Read', { result, startedAt: 100, durationMs: 358 })
    const waiting = tool('q', 'Write')
    const running = tool('r', 'Bash', { startedAt: 0, preview: '启动中' })
    expect(activityTiming([tool('old', 'Read', { result })])).toEqual({})
    expect(activityTiming([waiting])).toEqual({})
    expect(activityTiming([waiting, done])).toEqual({ durationMs: 358 })
    expect(activityTiming([done, running])).toEqual({ startedAt: 0 })
    expect(activityStatus([waiting, done, running])).toEqual({ running: true, queued: true, failed: 0 })
    expect(activityTiming([tool('fast', 'Read', { result, durationMs: 0 })])).toEqual({ durationMs: 0 })
  })

  test('状态区分排队、运行和终态，耗时不累加并行项', () => {
    expect(toolStatus(tool('q', 'Read'))).toBe('queued')
    expect(toolStatus(tool('r', 'Read', { startedAt: 10 }))).toBe('running')
    const items = [
      tool('a', 'Read', { startedAt: 100, finishedAt: 500, result: { content: '', isError: false } }),
      tool('b', 'Grep', { startedAt: 200, finishedAt: 700, result: { content: '', isError: false } }),
    ]
    expect(activityTiming(items)).toEqual({ durationMs: 600 })
    expect(activityStatus(items)).toEqual({ failed: 0, running: false, queued: false })
  })

  test('时长格式符合摘要行', () => {
    expect(formatDuration(358)).toBe('358ms')
    expect(formatDuration(20_000)).toBe('20s')
    expect(formatDuration(132_000)).toBe('2m12s')
  })
})
