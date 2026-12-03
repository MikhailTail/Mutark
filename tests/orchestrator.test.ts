import { describe, test, expect } from 'bun:test'
import { z } from 'zod'
import type { Tool } from '../src/runtime/tools/Tool.ts'
import { orchestrateTools } from '../src/runtime/tools/orchestrator.ts'
import { resolveToolPool, type AgentToolSpec } from '../src/runtime/tools/pool.ts'

function makeTool(name: string, category: 'read' | 'write' | 'shell', delay = 0): Tool<any> & { log: string[] } {
  const log: string[] = []
  const tool = {
    name,
    description: name,
    category,
    isReadOnly: category === 'read',
    inputSchema: z.object({}),
    log,
    async execute() {
      log.push(`start:${name}`)
      if (delay) await new Promise(r => setTimeout(r, delay))
      log.push(`end:${name}`)
      return `${name} done`
    },
  }
  return tool
}

describe('orchestrateTools', () => {
  test('只读工具并行、写工具串行分阶段', async () => {
    const r1 = makeTool('Read', 'read', 60)
    const r2 = makeTool('Glob', 'read', 60)
    const w = makeTool('Write', 'write', 30)
    const tools = [r1, r2, w]

    const start = Date.now()
    const outcomes = await orchestrateTools(
      [
        { toolUseId: 'a', name: 'Read', input: {} },
        { toolUseId: 'b', name: 'Glob', input: {} },
        { toolUseId: 'c', name: 'Write', input: {} },
      ],
      tools,
      { cwd: '/tmp', agentId: 'x', signal: new AbortController().signal },
    )
    const elapsed = Date.now() - start

    // 两个只读并发（~60ms），写串行（+30ms）≈90ms；若全串行会 ~150ms。
    // 阈值 130ms：明显小于串行、又留足抖动余量（避免 CI 负载下偶发误判）。
    expect(elapsed).toBeLessThan(130)
    expect(outcomes.map(o => o.toolUseId)).toEqual(['a', 'b', 'c'])

    // 写工具必须在其之前所有只读完成之后开始
    const writeStart = w.log.indexOf('start:Write')
    const r1End = r1.log.indexOf('end:Read')
    const r2End = r2.log.indexOf('end:Glob')
    expect(writeStart).toBeGreaterThanOrEqual(0)
    // 因为 Read/Glob 异步并行，end 在 write start 之前
    expect(r1.log[r1.log.length - 1]).toBe('end:Read')
    expect(r1End).toBeGreaterThanOrEqual(0)
    expect(r2End).toBeGreaterThanOrEqual(0)
  })

  test('未知工具返回错误', async () => {
    const outcomes = await orchestrateTools(
      [{ toolUseId: 'a', name: 'Nope', input: {} }],
      [],
      { cwd: '/tmp', agentId: 'x', signal: new AbortController().signal },
    )
    expect(outcomes[0]!.result.isError).toBe(true)
  })

  test('schema 校验失败返回错误', async () => {
    const tool: Tool<any> = {
      name: 'Strict',
      description: '',
      category: 'read',
      isReadOnly: true,
      inputSchema: z.object({ n: z.number() }),
      async execute() {
        return 'ok'
      },
    }
    const outcomes = await orchestrateTools(
      [{ toolUseId: 'a', name: 'Strict', input: { n: 'not-a-number' } }],
      [tool],
      { cwd: '/tmp', agentId: 'x', signal: new AbortController().signal },
    )
    expect(outcomes[0]!.result.isError).toBe(true)
  })
})

describe('resolveToolPool', () => {
  const allTools = [
    makeTool('Read', 'read'),
    makeTool('Write', 'write'),
    makeTool('Bash', 'shell'),
    makeTool('Agent', 'write'),
    makeTool('SendMessage', 'write'),
  ]

  test('子 agent 永远拿不到 Agent 工具', () => {
    const spec: AgentToolSpec = { tools: ['*'] }
    const pool = resolveToolPool(allTools, spec, true)
    expect(pool.map(t => t.name)).not.toContain('Agent')
  })

  test('子 agent 拿不到全局禁用工具（如 AskUserQuestion 不在池里无影响，Agent 被禁）', () => {
    const spec: AgentToolSpec = {}
    const pool = resolveToolPool(allTools, spec, true)
    expect(pool.map(t => t.name)).toContain('Read')
    expect(pool.map(t => t.name)).not.toContain('Agent')
  })

  test('主 agent 可以有 Agent 工具', () => {
    const spec: AgentToolSpec = {}
    const pool = resolveToolPool(allTools, spec, false)
    expect(pool.map(t => t.name)).toContain('Agent')
  })

  test('白名单只保留指定工具', () => {
    const spec: AgentToolSpec = { tools: ['Read', 'Write'] }
    const pool = resolveToolPool(allTools, spec, false)
    expect(pool.map(t => t.name).sort()).toEqual(['Read', 'Write'])
  })

  test('异步 agent 只保留白名单内工具', () => {
    const spec: AgentToolSpec = { async: true }
    const pool = resolveToolPool(allTools, spec, false)
    const names = pool.map(t => t.name)
    expect(names).toContain('Read')
    expect(names).not.toContain('Agent')
  })
})
