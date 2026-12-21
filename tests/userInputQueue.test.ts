import { afterEach, beforeEach, describe, expect, test } from 'bun:test'
import { mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { UserInputQueue } from '../src/runtime/loop/UserInputQueue.ts'

const first = { id: 'a', text: '第一条' }
const second = { id: 'b', text: '第二条' }
const third = { id: 'c', text: '第三条' }

test('按 ID 幂等，按顺序取出，已开始消费的输入不能再编辑、删除或引导', () => {
  const queue = new UserInputQueue()
  expect(queue.paused).toBe(false)
  expect(queue.take()).toBeUndefined()
  expect(queue.add(first)).toBe(true)
  queue.add(second)
  queue.add(third)
  expect(queue.update('b', '改过的第二条')).toBe(true)
  expect(queue.add(second)).toBe(false)
  expect(queue.snapshot()).toEqual([first, { id: 'b', text: '改过的第二条' }, third])
  expect(queue.takeById('b')).toEqual({ id: 'b', text: '改过的第二条' })
  expect(queue.takeById('b')).toBeUndefined()
  expect(queue.take()).toEqual(first)
  expect(queue.takeById('a')).toBeUndefined()
  expect(queue.update('a', '晚到的编辑')).toBe(false)
  expect(queue.remove('a')).toBe(false)
  expect(queue.take()).toEqual(third)
  expect(queue.take()).toBeUndefined()
})

test('拒绝空 ID 和纯空白消息，允许只发附件', () => {
  const queue = new UserInputQueue()
  expect(queue.add({ id: ' ', text: '内容' })).toBe(false)
  expect(queue.add({ id: 'a', text: ' \n ', attachments: [] })).toBe(false)
  expect(queue.add(first)).toBe(true)
  expect(queue.update('a', '\t')).toBe(false)
  const attachments = [{ dataUrl: 'data:text/plain;base64,YQ==' }]
  expect(queue.add({ id: 'b', text: '', attachments })).toBe(true)
  expect(queue.update('b', '补充说明')).toBe(true)
  expect(queue.update('b', '')).toBe(true)
  expect(queue.snapshot()).toEqual([first, { id: 'b', text: '', attachments }])
})

test('原始输入与快照的修改不会影响内部附件和技能', () => {
  const queue = new UserInputQueue()
  const input = { ...first, skill: { name: 'review' }, attachments: [{ dataUrl: 'data:text/plain;base64,YQ==' }] }
  const original = structuredClone(input)
  queue.add(input)
  input.skill.name = 'other'
  const snapshot = queue.snapshot()
  snapshot[0]!.attachments![0]!.dataUrl = 'changed'
  snapshot.pop()
  expect(queue.take()).toEqual(original)
})

test('轻量预览按队列顺序只返回显示文字、附件名与技能名', () => {
  const queue = new UserInputQueue()
  expect(queue.size).toBe(0)
  queue.add(first)
  queue.add({
    id: 'b', text: '模型正文', displayText: '/review b', skill: { name: 'review' },
    attachments: [{ name: 'b.txt', mimeType: 'text/plain', dataUrl: 'data:text/plain;base64,Yg==' }],
  })
  expect(queue.size).toBe(2)
  const preview = queue.preview()
  expect(preview).toEqual([first, {
    id: 'b', text: '/review b', skill: { name: 'review' }, attachments: [{ name: 'b.txt' }],
  }])
  preview[1]!.attachments![0]!.name = 'changed'
  preview[1]!.skill!.name = 'changed'
  const item = queue.takeById('b')!
  expect(item.skill?.name).toBe('review')
  expect(item.attachments?.[0]?.name).toBe('b.txt')
  expect(queue.size).toBe(1)
})

describe('用户输入队列同步持久化', () => {
  let dir: string
  let file: string
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'mutark-queue-'))
    file = join(dir, 'session', 'queue.json')
  })
  afterEach(() => rmSync(dir, { recursive: true, force: true }))

  test('暂停跨重启保留，期间可以增删改，恢复后按原顺序消费', () => {
    const queue = new UserInputQueue(file)
    const meta = { attachments: [{ name: 'a.txt', dataUrl: 'data:text/plain;base64,YQ==' }], skill: { name: 'review' } }
    queue.add({ ...first, ...meta, displayText: '/review a' })
    queue.add(second)
    queue.paused = true
    const paused = new UserInputQueue(file)
    expect(paused.paused).toBe(true)
    expect(paused.take()).toBeUndefined()
    expect(paused.takeById('b')).toBeUndefined()
    expect(paused.remove('b')).toBe(true)
    expect(paused.add(third)).toBe(true)
    expect(paused.update('a', '新的模型正文', '/review b')).toBe(true)
    const restored = new UserInputQueue(file)
    const edited = { id: 'a', text: '新的模型正文', displayText: '/review b', ...meta }
    expect(restored.snapshot()).toEqual([edited, third])
    restored.paused = false
    expect(restored.take()).toEqual(edited)
    const remaining = new UserInputQueue(file)
    expect(remaining.paused).toBe(false)
    expect(remaining.take()).toEqual(third)
  })

  test('重连补发不能复活已删除和已消费的 ID，不影响其他会话', () => {
    const queue = new UserInputQueue(file)
    queue.add(first)
    queue.add(second)
    queue.add(third)
    queue.remove('a')
    queue.takeById('c')
    const restored = new UserInputQueue(file)
    for (const item of [first, second, third]) expect(restored.add(item)).toBe(false)
    expect(restored.snapshot()).toEqual([second])
    expect(restored.take()).toEqual(second)
    expect(new UserInputQueue(file).add(second)).toBe(false)
    expect(new UserInputQueue(join(dir, 'other.json')).add(second)).toBe(true)
    expect(new UserInputQueue(file).snapshot()).toEqual([])
    expect(readFileSync(file, 'utf8')).not.toContain(second.text)
  })

  test('替换失败时内存不提交，临时文件清理后可重试', () => {
    const queue = new UserInputQueue(file)
    mkdirSync(file, { recursive: true })
    expect(() => queue.add(first)).toThrow()
    expect(queue.snapshot()).toEqual([])
    expect(readdirSync(join(dir, 'session'))).toEqual(['queue.json'])
    rmSync(file, { recursive: true })
    expect(queue.add(first)).toBe(true)
    expect(new UserInputQueue(file).snapshot()).toEqual([first])
  })

  test('损坏或重复 ID 的快照上报错误且保留原文件', () => {
    const path = join(dir, 'bad.json')
    for (const raw of ['{', '{}', JSON.stringify({ items: [first, first], retired: [], paused: false })]) {
      writeFileSync(path, raw)
      expect(() => new UserInputQueue(path)).toThrow()
      expect(readFileSync(path, 'utf8')).toBe(raw)
    }
  })
})
