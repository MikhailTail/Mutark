import { describe, test, expect, beforeEach, afterEach } from 'bun:test'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { AgentRegistry, resolveAgentModel } from '../src/runtime/agents/registry.ts'
import { BUILTIN_AGENTS, getBuiltinAgent } from '../src/runtime/agents/builtin.ts'
import { createOrchestratorTools } from '../src/runtime/orchestrator/orchestratorTools.ts'

let baseDir: string

beforeEach(() => {
  baseDir = mkdtempSync(join(tmpdir(), 'mutark-agents-'))
})
afterEach(() => {
  try {
    rmSync(baseDir, { recursive: true, force: true })
  } catch {
    /* ignore */
  }
})

/** 记录 spawnSubAgent 入参的假 orchestrator */
function fakeOrch() {
  const calls: any[] = []
  const orch: any = {
    hasPendingPlan: () => false,
    spawnSubAgent: async (config: any) => {
      calls.push(config)
      return 'ok'
    },
    sendMessage: () => ({ id: 'm1' }),
    taskboard: { create: () => ({ taskId: 't1', status: 'ready' }), list: () => [] },
    createPlan: () => ({ planId: 'p1' }),
    approvePlan: () => true,
  }
  return { orch, calls }
}

describe('内置 agents 定义', () => {
  test('6 个内置 agent，顺序与 cc-haha 一致', () => {
    expect(BUILTIN_AGENTS.map(a => a.agentType)).toEqual([
      'general-purpose',
      'statusline-setup',
      'Explore',
      'Plan',
      'claude-code-guide',
      'verification',
    ])
  })

  test('Explore/Plan/verification 有只读黑名单；guide 为 dontAsk；verification 后台', () => {
    for (const t of ['Explore', 'Plan', 'verification']) {
      const a = getBuiltinAgent(t)!
      expect(a.disallowedTools).toContain('Edit')
      expect(a.disallowedTools).toContain('Write')
      expect(a.readOnly).toBe(true)
    }
    expect(getBuiltinAgent('claude-code-guide')!.permissionMode).toBe('dontAsk')
    expect(getBuiltinAgent('verification')!.background).toBe(true)
  })

  test('提示词逐字来自 cc-haha（关键句）', () => {
    expect(getBuiltinAgent('Explore')!.systemPrompt).toContain('You are a file search specialist for Claude Code')
    expect(getBuiltinAgent('Plan')!.systemPrompt).toContain('### Critical Files for Implementation')
    expect(getBuiltinAgent('verification')!.systemPrompt).toContain('VERDICT: PASS')
    expect(getBuiltinAgent('statusline-setup')!.systemPrompt).toContain('statusLine command')
    expect(getBuiltinAgent('claude-code-guide')!.systemPrompt).toContain('Claude Agent SDK')
    expect(getBuiltinAgent('general-purpose')!.systemPrompt).toContain('Your strengths:')
  })
})

describe('AgentRegistry', () => {
  test('listAgents 返回 6 条，默认继承会话模型', () => {
    const list = new AgentRegistry(baseDir).listAgents()
    expect(list).toHaveLength(6)
    for (const a of list) {
      expect(a.model).toBe('inherit')
      expect(a.modelOverride).toBeNull()
    }
    const explore = list.find(a => a.agentType === 'Explore')!
    expect(explore.toolCount).toBe(13) // 15 - (Edit, Write, Agent, ExitPlanMode, NotebookEdit 中实际存在于全集的 2 个: Edit Write) → 13
  })

  test('模型覆盖持久化与清除', () => {
    const reg = new AgentRegistry(baseDir)
    expect(reg.setAgentModel('Explore', 'my-model')).toBe(true)
    expect(new AgentRegistry(baseDir).getModelOverride('Explore')).toBe('my-model')
    const item = new AgentRegistry(baseDir).listAgents().find(a => a.agentType === 'Explore')!
    expect(item.model).toBe('my-model')
    expect(item.modelOverride).toBe('my-model')
    reg.setAgentModel('Explore', null)
    expect(new AgentRegistry(baseDir).getModelOverride('Explore')).toBeUndefined()
    expect(reg.setAgentModel('nope', 'x')).toBe(false)
  })

  test('resolveAgentModel：调用参数 > 覆盖 > inherit', () => {
    const reg = new AgentRegistry(baseDir)
    reg.setAgentModel('Plan', 'override-model')
    expect(resolveAgentModel(reg, 'Plan', 'call-model')).toBe('call-model')
    expect(resolveAgentModel(reg, 'Plan')).toBe('override-model')
    expect(resolveAgentModel(reg, 'Explore')).toBeUndefined()
  })
})

describe('Agent 工具', () => {
  test('description 列出 6 个 agent 类型', () => {
    const { orch } = fakeOrch()
    const tools = createOrchestratorTools(orch, new AgentRegistry(baseDir))
    const agentTool = tools.find(t => t.name === 'Agent')!
    for (const a of BUILTIN_AGENTS) expect(agentTool.description).toContain(a.agentType)
  })

  test('spawn Explore：专属提示词 + 黑名单 + 继承模型', async () => {
    const { orch, calls } = fakeOrch()
    const tools = createOrchestratorTools(orch, new AgentRegistry(baseDir))
    const agentTool = tools.find(t => t.name === 'Agent')!
    await agentTool.execute({ name: 'e1', prompt: 'go', subagent_type: 'Explore', description: 'x' }, {} as any)
    const cfg = calls[0]
    expect(cfg.agentType).toBe('Explore')
    expect(cfg.systemPrompt).toContain('You are a file search specialist')
    expect(cfg.toolSpec.disallowedTools).toContain('Edit')
    expect(cfg.toolSpec.disallowedTools).toContain('Write')
    expect(cfg.model).toBeUndefined() // inherit
    expect(cfg.readOnly).toBe(true)
  })

  test('Agents 页模型覆盖生效；调用参数优先', async () => {
    const reg = new AgentRegistry(baseDir)
    reg.setAgentModel('Plan', 'override-model')
    const { orch, calls } = fakeOrch()
    const agentTool = createOrchestratorTools(orch, reg).find(t => t.name === 'Agent')!
    await agentTool.execute({ name: 'p1', prompt: 'go', subagent_type: 'Plan', description: 'x' }, {} as any)
    expect(calls[0].model).toBe('override-model')
    await agentTool.execute({ name: 'p2', prompt: 'go', subagent_type: 'Plan', model: 'call-model', description: 'x' } as any, {} as any)
    expect(calls[1].model).toBe('call-model')
  })

  test('未知 readOnly 类型保留旧白名单（兼容）', async () => {
    const { orch, calls } = fakeOrch()
    const agentTool = createOrchestratorTools(orch, new AgentRegistry(baseDir)).find(t => t.name === 'Agent')!
    await agentTool.execute({ name: 'u1', prompt: 'go', subagent_type: 'custom-x', readOnly: true, description: 'x' }, {} as any)
    expect(calls[0].toolSpec.tools).toEqual([
      'Read',
      'Glob',
      'Grep',
      'SendMessage',
      'ListPeers',
      'CheckMessages',
      'CompleteTask',
    ])
    expect(calls[0].systemPrompt).toBeUndefined()
  })
})
