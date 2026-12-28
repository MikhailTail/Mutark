import { afterEach, describe, expect, test } from 'bun:test'
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { FileCheckpointStore } from '../src/runtime/persist/checkpoints.js'
import { EventLog } from '../src/runtime/persist/jsonl.js'
import { SessionManager } from '../src/runtime/server/SessionManager.js'
import type { ModelClient, ModelRequest, ModelStreamEvent } from '../src/runtime/proxy/types.js'

const tempDirs: string[] = []
function makeTempDir(prefix: string): string {
  const dir = mkdtempSync(join(tmpdir(), prefix))
  tempDirs.push(dir)
  return dir
}

afterEach(() => {
  while (tempDirs.length > 0) {
    const dir = tempDirs.pop()!
    try {
      rmSync(dir, { recursive: true, force: true })
    } catch {
      /* ignore */
    }
  }
})

describe('FileCheckpointStore', () => {
  test('restores modified files to pre-turn state, deletes newly created files, and preserves earlier turns', async () => {
    const sessionDir = makeTempDir('mutark-cp-session-')
    const workDir = makeTempDir('mutark-cp-work-')
    const store = new FileCheckpointStore(sessionDir)

    const existing = join(workDir, 'app.ts')
    const createdInTurn1 = join(workDir, 'new-feature.ts')
    writeFileSync(existing, 'v0', 'utf-8')

    // Turn 0 edits existing: v0 -> v1
    await store.recordBeforeWrite(0, existing)
    writeFileSync(existing, 'v1', 'utf-8')

    // Turn 1 edits existing twice (v1 -> v2 -> v3) and creates new-feature.ts
    await store.recordBeforeWrite(1, existing)
    writeFileSync(existing, 'v2', 'utf-8')
    await store.recordBeforeWrite(1, existing) // 第二次写入不应覆盖本轮首次快照 v1
    writeFileSync(existing, 'v3', 'utf-8')

    await store.recordBeforeWrite(1, createdInTurn1)
    writeFileSync(createdInTurn1, 'export const x = 1', 'utf-8')

    // Turn 2 modifies existing again: v3 -> v4
    await store.recordBeforeWrite(2, existing)
    writeFileSync(existing, 'v4', 'utf-8')

    const preview = await store.previewRevert(1)
    expect(preview).toEqual([
      { path: existing, action: 'restore', canRestore: true },
      { path: createdInTurn1, action: 'delete', canRestore: true },
    ])

    // 撤销到 Turn 1 之前 -> app.ts 应回到 v1，new-feature.ts 应被删除
    const res = await store.revertFromTurn(1, true)
    expect(res.errors).toEqual([])
    expect(res.restored).toEqual([existing])
    expect(res.deleted).toEqual([createdInTurn1])
    expect(readFileSync(existing, 'utf-8')).toBe('v1')
    expect(existsSync(createdInTurn1)).toBe(false)

    // Turn 1 及之后的检查点已被清理；Turn 0 仍保留
    expect(await store.previewRevert(1)).toEqual([])
    expect((await store.previewRevert(0)).length).toBe(1)
  })
})

describe('EventLog.rewrite and SessionManager.revertSession', () => {
  test('rewrites events atomically and reverts conversation + files cleanly to target user turn', async () => {
    const baseDir = makeTempDir('mutark-rev-base-')
    const workDir = makeTempDir('mutark-rev-work-')
    const fileA = join(workDir, 'note.txt')
    const fileB = join(workDir, 'added.txt')
    writeFileSync(fileA, 'initial', 'utf-8')

    let callNum = 0
    const mockClient: ModelClient = {
      async *stream(_req: ModelRequest): AsyncGenerator<ModelStreamEvent> {
        callNum += 1
        if (callNum === 1) {
          // Turn 0: Edit note.txt initial -> after-turn-0
          yield { type: 'message_start', id: 'm1' }
          yield { type: 'tool_use_start', blockIndex: 0, id: 't1', name: 'Edit' }
          yield {
            type: 'tool_use_complete',
            blockIndex: 0,
            id: 't1',
            name: 'Edit',
            input: { path: 'note.txt', oldString: 'initial', newString: 'after-turn-0' },
          }
          yield { type: 'message_complete', stopReason: 'tool_use', usage: { inputTokens: 10, outputTokens: 5 } }
        } else if (callNum === 2) {
          yield { type: 'message_start', id: 'm2' }
          yield { type: 'content_start', blockIndex: 0, blockType: 'text' }
          yield { type: 'text_delta', blockIndex: 0, delta: 'Turn 0 done.' }
          yield { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 10, outputTokens: 5 } }
        } else if (callNum === 3) {
          // Turn 1: Edit note.txt -> after-turn-1 and Write added.txt
          yield { type: 'message_start', id: 'm3' }
          yield { type: 'tool_use_start', blockIndex: 0, id: 't2', name: 'Edit' }
          yield {
            type: 'tool_use_complete',
            blockIndex: 0,
            id: 't2',
            name: 'Edit',
            input: { path: 'note.txt', oldString: 'after-turn-0', newString: 'after-turn-1' },
          }
          yield { type: 'tool_use_start', blockIndex: 1, id: 't3', name: 'Write' }
          yield {
            type: 'tool_use_complete',
            blockIndex: 1,
            id: 't3',
            name: 'Write',
            input: { path: 'added.txt', content: 'brand new file' },
          }
          yield { type: 'message_complete', stopReason: 'tool_use', usage: { inputTokens: 10, outputTokens: 5 } }
        } else {
          yield { type: 'message_start', id: 'm4' }
          yield { type: 'content_start', blockIndex: 0, blockType: 'text' }
          yield { type: 'text_delta', blockIndex: 0, delta: 'Turn 1 done.' }
          yield { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 10, outputTokens: 5 } }
        }
      },
    }

    const mgr = new SessionManager(baseDir)
    try {
      const sid = await mgr.createSession({
        cwd: workDir,
        permissionMode: 'bypassPermissions',
        provider: {
          providerId: 'mock',
          apiFormat: 'anthropic',
          apiKey: 'test-key',
          defaultModel: 'mock-model',
        },
        modelClientFactory: () => mockClient,
      })

      await mgr.submitUserMessage(sid, '第一轮：更新 note.txt')
      expect(readFileSync(fileA, 'utf-8')).toBe('after-turn-0')

      await mgr.submitUserMessage(sid, '第二轮：再次修改并新建 added.txt')
      expect(readFileSync(fileA, 'utf-8')).toBe('after-turn-1')
      expect(readFileSync(fileB, 'utf-8')).toBe('brand new file')

      // 预览撤销到第 2 条用户消息（userIndex = 1）
      const preview = await mgr.previewRevertSession(sid, 1)
      expect(preview.removedTurns).toBe(1)
      expect(preview.targetText).toBe('第二轮：再次修改并新建 added.txt')
      expect(preview.files.map(f => ({ path: f.path, action: f.action }))).toEqual([
        { path: fileA, action: 'restore' },
        { path: fileB, action: 'delete' },
      ])

      // 执行撤销到此处（同时恢复文件）
      const reverted = await mgr.revertSession(sid, 1, { restoreFiles: true })
      expect(reverted.restoredText).toBe('第二轮：再次修改并新建 added.txt')
      expect(reverted.filesResult.errors).toEqual([])
      expect(readFileSync(fileA, 'utf-8')).toBe('after-turn-0')
      expect(existsSync(fileB)).toBe(false)

      // 验证重写后的事件日志仅保留 Turn 0 且 seq 严格连续
      const remaining = await mgr.replaySince(sid, 0)
      const userMsgs = remaining.filter(e => e.type === 'user_message')
      expect(userMsgs.length).toBe(1)
      expect((userMsgs[0]!.payload as { text?: string }).text).toBe('第一轮：更新 note.txt')
      expect(remaining.map(e => e.seq)).toEqual(remaining.map((_, i) => i + 1))

      // 验证 EventLog.rewrite 直接空列表也能清零
      const emptyLog = new EventLog(makeTempDir('mutark-ev-'), 'empty-test')
      await emptyLog.init()
      await emptyLog.append('notice', { text: 'a' })
      expect(await emptyLog.rewrite([])).toBe(0)
      expect(await emptyLog.readAll()).toEqual([])
    } finally {
      await mgr.shutdown()
    }
  })
})
