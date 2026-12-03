import { describe, test, expect, beforeEach, afterEach } from 'bun:test'
import { mkdtempSync, rmSync, mkdirSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { SessionManager } from '../src/runtime/server/SessionManager.ts'
import type {
  ChatMessage,
  ModelClient,
  ModelRequest,
  ModelStreamEvent,
} from '../src/runtime/proxy/types.ts'
import type { MutarkEvent } from '../src/runtime/shared/events.ts'

let baseDir: string
let cwd: string
let managers: SessionManager[] = []

beforeEach(() => {
  baseDir = mkdtempSync(join(tmpdir(), 'mutark-askimg-'))
  cwd = join(baseDir, 'proj')
  mkdirSync(cwd, { recursive: true })
  managers = []
})
afterEach(async () => {
  for (const m of managers) {
    try {
      await m.shutdown()
    } catch {
      /* ignore */
    }
  }
  rmSync(baseDir, { recursive: true, force: true })
})

async function waitFor(fn: () => boolean, timeoutMs = 4000): Promise<void> {
  const start = Date.now()
  while (Date.now() - start < timeoutMs) {
    if (fn()) return
    await Bun.sleep(10)
  }
  throw new Error('waitFor 超时')
}

const text = (t: string): ModelStreamEvent[] => [
  { type: 'message_start', id: 'm' },
  { type: 'content_start', blockIndex: 0, blockType: 'text' },
  { type: 'text_delta', blockIndex: 0, delta: t },
  { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } },
]

const askCall: ModelStreamEvent[] = [
  { type: 'message_start', id: 'm' },
  { type: 'tool_use_start', blockIndex: 0, id: 'ask1', name: 'AskUserQuestion' },
  {
    type: 'tool_use_complete',
    blockIndex: 0,
    id: 'ask1',
    name: 'AskUserQuestion',
    input: {
      questions: [
        {
          question: '选择交付方式',
          header: '交付',
          multiSelect: true,
          options: [
            { label: 'A', description: '方式 A' },
            { label: 'B', description: '方式 B' },
            { label: 'C', description: '方式 C' },
          ],
        },
      ],
    },
  },
  { type: 'message_complete', stopReason: 'tool_use', usage: { inputTokens: 1, outputTokens: 1 } },
]

describe('AskUserQuestion：多选 + 图片回答', () => {
  test('多选 answers 与图片块进入下一轮模型消息；非法附件被丢弃', async () => {
    const seen: ChatMessage[][] = []
    let turn = 0
    const client: ModelClient = {
      async *stream(req: ModelRequest): AsyncGenerator<ModelStreamEvent> {
        seen.push(structuredClone(req.messages))
        const idx = turn++
        for (const ev of idx === 0 ? askCall : text('收到，继续')) yield ev
      },
    }
    const manager = new SessionManager(baseDir)
    managers.push(manager)
    const id = await manager.createSession({
      cwd,
      provider: { providerId: 'test', apiFormat: 'anthropic', apiKey: 'x', defaultModel: 'test' },
      model: 'test',
      modelClientFactory: () => client,
    })
    const events: MutarkEvent[] = []
    manager.subscribe(id, e => events.push(e))
    const runner = manager.getRunner(id)!

    const pending = runner.sendUserMessage('请先问我')
    await waitFor(() => events.some(e => e.type === 'ask_user_request'))
    const req = events.find(e => e.type === 'ask_user_request') as MutarkEvent & {
      payload: { requestId: string; questions: Array<{ multiSelect?: boolean }> }
    }
    expect(req.payload.questions[0]?.multiSelect).toBe(true)

    runner.resolveAskUser({
      requestId: req.payload.requestId,
      answers: [{ question: '选择交付方式', answer: 'A；B' }],
      attachments: [
        { name: 'shot.png', mimeType: 'image/png', dataUrl: 'data:image/png;base64,iVBORw0KGgo=' },
        { name: 'bad.txt', mimeType: 'text/plain', dataUrl: 'data:text/plain;base64,aGk=' },
        { name: 'broken.png', mimeType: 'image/png', dataUrl: 'not-a-data-url' },
      ],
    })
    await pending

    // 第二轮请求应包含 tool_result（含图片提示）与独立图片 user 消息
    const second = seen[1]!
    const flat = second.flatMap(m => m.content)
    const toolResult = flat.find(b => b.type === 'tool_result') as { content: string } | undefined
    expect(toolResult?.content).toContain('A；B')
    expect(toolResult?.content).toContain('1 张图片')
    const imageBlocks = flat.filter((b): b is Extract<ChatMessage['content'][number], { type: 'image' }> => b.type === 'image')
    expect(imageBlocks).toHaveLength(1)
    expect(imageBlocks[0]!.source.media_type).toBe('image/png')
    expect(imageBlocks[0]!.source.data).toBe('iVBORw0KGgo=')

    const toolResults = events.filter(e => e.type === 'tool_result') as Array<MutarkEvent & { payload: { content: string } }>
    expect(toolResults.some(e => e.payload.content.includes('1 张图片'))).toBe(true)
  })
})
