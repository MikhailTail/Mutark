import { afterEach, describe, expect, test } from 'bun:test'
import { existsSync } from 'node:fs'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { z } from 'zod'
import { runAgentTurn } from '../src/runtime/loop/AgentStateMachine.js'
import { SessionManager } from '../src/runtime/server/SessionManager.js'
import { swarmMembersFile } from '../src/runtime/swarm/paths.js'
import type { ChatMessage, ModelClient, ModelRequest, ModelStreamEvent } from '../src/runtime/proxy/types.js'
import type { Tool } from '../src/runtime/tools/Tool.js'
import { createWsHandler } from '../desktop/src/api/wsDispatcher.ts'
import { useSessionStore } from '../desktop/src/stores/sessionStore.ts'
import { useSwarmStore } from '../desktop/src/stores/swarmStore.ts'

const temps: string[] = []
afterEach(() => {
  while (temps.length > 0) {
    const dir = temps.pop()!
    try {
      rmSync(dir, { recursive: true, force: true })
    } catch {
      /* ignore */
    }
  }
})

function makeTempDir(): string {
  const d = mkdtempSync(join(tmpdir(), 'mutark-hotswitch-'))
  temps.push(d)
  return d
}

describe('对话内模型热切换与防误触发 Swarm UI', () => {
  test('SessionManager.setModel 热更新 model/systemPrompt/持久化并广播 model_changed，且非 Swarm 会话绝不触发 Swarm 事件或落盘 members.json', async () => {
    const baseDir = makeTempDir()
    const cwd = makeTempDir()
    const prevFlag = process.env.MUTARK_SWARM
    const prevProbe = process.env.MUTARK_DISABLE_NET_PROBE
    process.env.MUTARK_SWARM = '1'
    process.env.MUTARK_DISABLE_NET_PROBE = '1'

    const mgr = new SessionManager(baseDir)
    try {
      const sid = await mgr.createSession({
        cwd,
        provider: {
          providerId: 'openai',
          apiFormat: 'openai-compat',
          apiKey: 'sk-old',
          baseURL: 'http://127.0.0.1:9',
          defaultModel: 'model-alpha',
        },
      })

      const seen: Array<{ type: string; payload: any }> = []
      const unsub = mgr.subscribe(sid, ev => {
        seen.push({ type: ev.type, payload: ev.payload })
      })

      const runnerBefore = mgr.getRunner(sid)!
      expect(runnerBefore.getToolsAndPrompt().systemPrompt).toContain('当前实际使用的模型：model-alpha')
      expect(mgr.getSwarm(sid)?.active).toBe(false)

      // 跨供应商热切换（含空 apiKey 的本地兼容端点）
      const ok = mgr.setModel(sid, 'model-beta', {
        providerId: 'ollama',
        apiFormat: 'openai-compat',
        apiKey: '',
        baseURL: 'http://127.0.0.1:11434/v1',
        defaultModel: 'model-beta',
      })
      expect(ok).toBe(true)

      // 1) systemPrompt 已立即同步新模型与新供应商
      const promptAfter = runnerBefore.getToolsAndPrompt().systemPrompt
      expect(promptAfter).toContain('当前实际使用的模型：model-beta')
      expect(promptAfter).toContain('供应商：ollama')
      expect(promptAfter).not.toContain('当前实际使用的模型：model-alpha')

      // 2) SQLite 会话元数据同步更新
      expect(mgr.getIndexDb().getSession(sid)?.model).toBe('model-beta')

      // 3) 广播 model_changed 给前端，且绝不触发任何 swarm_* 事件
      expect(seen.some(e => e.type === 'model_changed' && e.payload?.model === 'model-beta')).toBe(true)
      const swarmEvents = seen.filter(e => e.type.startsWith('swarm_') || e.type === 'board_post')
      expect(swarmEvents).toEqual([])
      expect(mgr.getSwarm(sid)?.active).toBe(false)

      // 4) 非 Swarm 会话绝不写 members.json（防止污染会话目录）
      await new Promise(r => setTimeout(r, 40))
      expect(existsSync(swarmMembersFile(join(baseDir, 'sessions', sid)))).toBe(false)

      unsub()
    } finally {
      await mgr.shutdown()
      if (prevFlag === undefined) delete process.env.MUTARK_SWARM
      else process.env.MUTARK_SWARM = prevFlag
      if (prevProbe === undefined) delete process.env.MUTARK_DISABLE_NET_PROBE
      else process.env.MUTARK_DISABLE_NET_PROBE = prevProbe
    }
  })

  test('AgentStateMachine 通过动态 getter 在同一回合内热切换 model / modelClient / systemPrompt 立即生效', async () => {
    const observed: Array<{ client: string; model: string; system: string }> = []
    let currentModel = 'model-v1'
    let currentSystem = 'SYS-V1'

    const makeClient = (tag: string, callTool: boolean): ModelClient => ({
      async *stream(req: ModelRequest): AsyncGenerator<ModelStreamEvent> {
        observed.push({ client: tag, model: req.model, system: req.system })
        yield { type: 'message_start', id: `m_${tag}` }
        if (callTool) {
          yield { type: 'tool_use_start', blockIndex: 0, id: 't1', name: 'SwitchNow' }
          yield { type: 'tool_use_complete', blockIndex: 0, id: 't1', name: 'SwitchNow', input: {} }
          yield { type: 'message_complete', stopReason: 'tool_use', usage: { inputTokens: 10, outputTokens: 5 } }
        } else {
          yield { type: 'content_start', blockIndex: 0, blockType: 'text' }
          yield { type: 'text_delta', blockIndex: 0, delta: 'switched ok' }
          yield { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 12, outputTokens: 4 } }
        }
      },
    })

    let activeClient: ModelClient = makeClient('client-A', true)
    const clientB = makeClient('client-B', false)

    const switchTool: Tool<Record<string, never>> = {
      name: 'SwitchNow',
      description: '模拟回合中途用户热切换模型',
      category: 'read',
      isReadOnly: true,
      inputSchema: z.object({}),
      displayName: () => 'SwitchNow',
      async execute() {
        currentModel = 'model-v2'
        currentSystem = 'SYS-V2'
        activeClient = clientB
        return { content: 'ok', isError: false }
      },
    }

    const messages: ChatMessage[] = [{ role: 'user', content: [{ type: 'text', text: 'hi' }] }]
    const outcome = await runAgentTurn({
      modelClient: activeClient,
      getModelClient: () => activeClient,
      allTools: [switchTool],
      toolSpec: {},
      isSubAgent: false,
      cwd: process.cwd(),
      agentId: 'main',
      systemPrompt: currentSystem,
      getSystemPrompt: () => currentSystem,
      model: currentModel,
      getModel: () => currentModel,
      maxTokens: 256,
      getMessages: () => messages,
      appendMessages: m => messages.push(...m),
      estimateTokens: () => 100,
      requestPermission: async () => ({ allowed: true }),
      emit: () => {},
      signal: new AbortController().signal,
    })

    expect(outcome.kind).toBe('done')
    expect(observed).toEqual([
      { client: 'client-A', model: 'model-v1', system: 'SYS-V1' },
      { client: 'client-B', model: 'model-v2', system: 'SYS-V2' },
    ])
  })

  test('wsDispatcher：单独的 coordinator swarm_member 不误触发 Swarm UI；model_changed 同步更新 tab 模型', () => {
    const sid = 'test-ws-guard'
    useSessionStore.getState().openSession(sid, '普通对话', 'claude-sonnet-4-5')
    useSwarmStore.getState().resetSession(sid)
    const handler = createWsHandler(sid)

    try {
      // 模拟历史被旧 bug 污染的单条 coordinator swarm_member 事件
      handler({
        kind: 'event',
        event: {
          seq: 1,
          ts: Date.now(),
          type: 'swarm_member',
          payload: { name: 'coordinator', role: 'coordinator', model: 'gpt-5', state: 'waiting' },
        },
      })
      expect(useSwarmStore.getState().buckets[sid]?.mode).not.toBe('swarm')

      // model_changed 实时同步 tab 模型显示
      handler({
        kind: 'event',
        event: {
          seq: 0,
          ts: Date.now(),
          type: 'model_changed',
          payload: { model: 'gpt-5', providerId: 'openai' },
        },
      })
      expect(useSessionStore.getState().tabs.find(t => t.sessionId === sid)?.model).toBe('gpt-5')
    } finally {
      handler.dispose()
      useSessionStore.getState().closeSession(sid)
      useSwarmStore.getState().removeSession(sid)
    }
  })
})
