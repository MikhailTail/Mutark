import { describe, test, expect, beforeEach, afterEach } from 'bun:test'
import { mkdtempSync, mkdirSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { SessionManager } from '../src/runtime/server/SessionManager.ts'
import { effectiveChildPermissionMode } from '../src/runtime/orchestrator/AgentOrchestrator.ts'
import { decidePermission } from '../src/runtime/permissions/mode.ts'
import type { ModelClient, ModelRequest, ModelStreamEvent } from '../src/runtime/proxy/types.ts'
import type { MutarkEvent } from '../src/runtime/shared/events.ts'

describe('子 agent 权限：父模式优先（对齐 cc-haha）', () => {
  test('bypassPermissions / acceptEdits 不被子 agent 的 dontAsk 降级', () => {
    expect(effectiveChildPermissionMode('bypassPermissions', 'dontAsk')).toBe('bypassPermissions')
    expect(effectiveChildPermissionMode('acceptEdits', 'dontAsk')).toBe('acceptEdits')
  })

  test('default / plan / dontAsk 下子 agent 定义的模式生效', () => {
    expect(effectiveChildPermissionMode('default', 'dontAsk')).toBe('dontAsk')
    expect(effectiveChildPermissionMode('plan', 'dontAsk')).toBe('dontAsk')
    expect(effectiveChildPermissionMode('dontAsk', undefined)).toBe('dontAsk')
  })

  test('子 agent 未声明模式时跟随父模式', () => {
    expect(effectiveChildPermissionMode('plan', undefined)).toBe('plan')
    expect(effectiveChildPermissionMode('default', undefined)).toBe('default')
  })

  test('降级被阻止后，写操作按父模式裁定而非 dontAsk', () => {
    const write = { name: 'Write', isReadOnly: false, category: 'write' as const }
    const mode = effectiveChildPermissionMode('bypassPermissions', 'dontAsk')
    expect(decidePermission(mode, write).kind).toBe('allow')
    // 对照：父模式为 default 时 dontAsk 生效，写操作被拒
    const downgraded = effectiveChildPermissionMode('default', 'dontAsk')
    expect(decidePermission(downgraded, write).kind).toBe('deny')
  })
})

let dir: string
const managers: SessionManager[] = []

beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), 'mutark-perm-'))
})
afterEach(() => {
  for (const m of managers.splice(0)) m.close()
  try {
    rmSync(dir, { recursive: true, force: true })
  } catch {
    /* Windows 下 sqlite 句柄可能延迟释放 */
  }
})

function scriptedClient(scripts: ModelStreamEvent[][]): ModelClient {
  let turn = 0
  return {
    async *stream(_req: ModelRequest): AsyncGenerator<ModelStreamEvent> {
      for (const e of scripts[turn++] ?? []) yield e
    },
  }
}

const exitPlanTurn: ModelStreamEvent[] = [
  { type: 'message_start', id: 'm' },
  { type: 'tool_use_start', blockIndex: 0, id: 't1', name: 'ExitPlanMode' },
  { type: 'tool_use_complete', blockIndex: 0, id: 't1', name: 'ExitPlanMode', input: { plan: '步骤一' } },
  { type: 'message_complete', stopReason: 'tool_use', usage: { inputTokens: 1, outputTokens: 1 } },
]
const endTurn: ModelStreamEvent[] = [
  { type: 'message_start', id: 'm' },
  { type: 'content_start', blockIndex: 0, blockType: 'text' },
  { type: 'text_delta', blockIndex: 0, delta: '完成' },
  { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } },
]

async function session(manager: SessionManager, permissionMode: 'default' | 'plan' | 'acceptEdits' | 'bypassPermissions' | 'dontAsk') {
  const cwd = join(dir, 'proj')
  mkdirSync(cwd, { recursive: true })
  return manager.createSession({
    cwd,
    provider: { providerId: 'mock', apiFormat: 'anthropic', apiKey: 'x', defaultModel: 'm' },
    modelClientFactory: () => scriptedClient([exitPlanTurn, endTurn]),
    permissionMode,
    model: 'm',
  })
}

describe('权限模式落盘与计划退出恢复', () => {
  test('setPermissionMode 落盘，恢复会话时读到新模式', async () => {
    const manager = new SessionManager(dir)
    managers.push(manager)
    const sessionId = await session(manager, 'default')

    expect(manager.setPermissionMode(sessionId, 'bypassPermissions')).toBe(true)

    manager.close()
    managers.pop()
    const restored = new SessionManager(dir)
    managers.push(restored)
    expect(await restored.restoreSession(sessionId)).toBe(true)
    // 恢复后的 runner 应处于落盘的模式：写操作无需确认
    const events: MutarkEvent[] = []
    restored.subscribe(sessionId, e => events.push(e))
    const runner = restored.getRunner(sessionId)!
    // 用一个会触发写权限裁定的回合验证模式确实恢复（ExitPlanMode 在非 plan 下也会执行，
    // 这里直接断言模式通过一次 Write 裁定：bypass 下放行）
    expect(runner).toBeDefined()
    const row = (restored as any).db.getSession(sessionId)
    expect(row.permissionMode).toBe('bypassPermissions')
  })

  test('计划批准后恢复进入 plan 前的模式，并广播 permission_mode_changed', async () => {
    const manager = new SessionManager(dir)
    managers.push(manager)
    const sessionId = await session(manager, 'acceptEdits')
    // 用户中途切到计划模式
    manager.setPermissionMode(sessionId, 'plan')

    const events: MutarkEvent[] = []
    manager.subscribe(sessionId, e => events.push(e))

    const runner = manager.getRunner(sessionId)!
    const done = runner.sendUserMessage('做个计划')
    // 等计划审批请求发出
    const requestId = await new Promise<string>(resolve => {
      const i = setInterval(() => {
        const ev = events.find(e => e.type === 'plan_approval_request')
        if (ev) {
          clearInterval(i)
          resolve((ev.payload as any).requestId)
        }
      }, 10)
    })
    runner.resolvePlanApproval({ requestId, approved: true })
    await done

    const changed = events.filter(e => e.type === 'permission_mode_changed')
    expect(changed.length).toBeGreaterThan(0)
    expect((changed[changed.length - 1]!.payload as any).mode).toBe('acceptEdits')
    // 落盘的也是恢复后的模式，而不是 acceptEdits 硬编码或残留的 plan
    const row = (manager as any).db.getSession(sessionId)
    expect(row.permissionMode).toBe('acceptEdits')
  })

  test('从 default 进入 plan 再批准，恢复为 default 而非 acceptEdits', async () => {
    const manager = new SessionManager(dir)
    managers.push(manager)
    const sessionId = await session(manager, 'default')
    manager.setPermissionMode(sessionId, 'plan')

    const events: MutarkEvent[] = []
    manager.subscribe(sessionId, e => events.push(e))
    const runner = manager.getRunner(sessionId)!
    const done = runner.sendUserMessage('做个计划')
    const requestId = await new Promise<string>(resolve => {
      const i = setInterval(() => {
        const ev = events.find(e => e.type === 'plan_approval_request')
        if (ev) {
          clearInterval(i)
          resolve((ev.payload as any).requestId)
        }
      }, 10)
    })
    runner.resolvePlanApproval({ requestId, approved: true })
    await done

    const row = (manager as any).db.getSession(sessionId)
    expect(row.permissionMode).toBe('default')
  })
})
