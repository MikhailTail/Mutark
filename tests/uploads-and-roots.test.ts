import { describe, test, expect, beforeEach, afterEach } from 'bun:test'
import { mkdtempSync, rmSync, mkdirSync, writeFileSync, readFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { buildUserContentBlocks } from '../src/runtime/loop/SessionRunner.ts'
import { ReadTool } from '../src/runtime/tools/builtin.ts'
import type { ToolContext } from '../src/runtime/tools/Tool.ts'

let baseDir: string
let cwd: string
let outside: string

beforeEach(() => {
  baseDir = mkdtempSync(join(tmpdir(), 'mutark-roots-'))
  cwd = join(baseDir, 'proj')
  outside = join(baseDir, 'other')
  mkdirSync(cwd, { recursive: true })
  mkdirSync(outside, { recursive: true })
  writeFileSync(join(cwd, 'a.txt'), 'inside', 'utf-8')
  writeFileSync(join(outside, 'b.txt'), 'outside', 'utf-8')
})
afterEach(() => {
  try {
    rmSync(baseDir, { recursive: true, force: true })
  } catch {
    /* ignore */
  }
})

function ctx(extra?: string[]): ToolContext {
  return {
    cwd,
    allowedRoots: extra,
    agentId: 'main',
    signal: new AbortController().signal,
  }
}

const dataUrl = (mime: string, buf: Buffer) => `data:${mime};base64,${buf.toString('base64')}`

describe('buildUserContentBlocks —— 对话附件组装', () => {
  test('纯文本无附件 → 单个 text 块', () => {
    const blocks = buildUserContentBlocks('你好')
    expect(blocks).toHaveLength(1)
    expect(blocks[0]).toEqual({ type: 'text', text: '你好' })
  })

  test('图片 → image 块', () => {
    const blocks = buildUserContentBlocks('看图', [
      { name: 'p.png', mimeType: 'image/png', dataUrl: dataUrl('image/png', Buffer.from([1, 2, 3])) },
    ])
    expect(blocks[0]).toEqual({ type: 'text', text: '看图' })
    expect(blocks[1]).toMatchObject({ type: 'image', source: { type: 'base64', media_type: 'image/png' } })
  })

  test('PDF → document 块', () => {
    const blocks = buildUserContentBlocks('读文档', [
      { name: 'd.pdf', mimeType: 'application/pdf', dataUrl: dataUrl('application/pdf', Buffer.from('%PDF-1.4')) },
    ])
    expect(blocks.some(b => b.type === 'document')).toBe(true)
  })

  test('文本文件 → 解码后并入 text 块', () => {
    const blocks = buildUserContentBlocks('看代码', [
      { name: 'x.ts', mimeType: 'text/plain', dataUrl: dataUrl('text/plain', Buffer.from('const x = 1')) },
    ])
    const text = blocks.find(b => b.type === 'text') as any
    expect(text.text).toContain('const x = 1')
    expect(text.text).toContain('x.ts')
  })

  test('非法 data URL 被忽略；空输入兜底不为空', () => {
    const blocks = buildUserContentBlocks('', [{ name: 'bad', mimeType: 'image/png', dataUrl: 'not-a-data-url' }])
    expect(blocks.length).toBeGreaterThanOrEqual(1)
    expect(blocks[0]).toMatchObject({ type: 'text' })
  })
})

describe('工具沙箱 allowedRoots —— 默认仅 cwd，可配置放宽', () => {
  test('默认（无额外根）不能读取 cwd 之外', async () => {
    await expect(ReadTool.execute({ path: join(outside, 'b.txt') }, ctx())).rejects.toThrow(/越界/)
  })

  test('配置 alloedRoots 后可读取该根目录下的文件', async () => {
    const res = await ReadTool.execute({ path: join(outside, 'b.txt') }, ctx([outside]))
    const result = typeof res === 'string' ? { content: res, isError: false } : res
    expect(result).toMatchObject({ isError: false })
    expect(result.content).toContain('outside')
  })

  test('配置的根目录不影响其他越界路径的拦截', async () => {
    await expect(ReadTool.execute({ path: join(baseDir, 'proj', '..', '..', 'x') }, ctx([outside]))).rejects.toThrow(/越界/)
  })
})
