import { describe, test, expect, beforeEach, afterEach } from 'bun:test'
import { mkdtempSync, mkdirSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { searchFiles } from '../src/runtime/server/fsApi.ts'
import { SessionManager } from '../src/runtime/server/SessionManager.ts'
import type { ModelClient, ModelStreamEvent } from '../src/runtime/proxy/types.ts'
import {
  buildMentionEntries,
  buildSlashEntries,
  detectMentionTrigger,
  detectSlashTrigger,
  replaceTriggerSpan,
} from '../desktop/src/features/chat/composerCommands'

let dir: string

beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), 'mutark-slash-mention-'))
  mkdirSync(join(dir, 'proj', 'src'), { recursive: true })
  mkdirSync(join(dir, 'proj', 'node_modules', 'pkg'), { recursive: true })
  mkdirSync(join(dir, 'proj', '.mutark', 'skills', 'code-review'), { recursive: true })
  writeFileSync(join(dir, 'proj', 'src', 'App.tsx'), 'export function App() { return "hello" }\n')
  writeFileSync(join(dir, 'proj', 'node_modules', 'pkg', 'index.js'), 'ignored')
  writeFileSync(
    join(dir, 'proj', '.mutark', 'skills', 'code-review', 'SKILL.md'),
    '---\nname: code-review\ndescription: 审查代码质量\n---\n请按安全、性能、可维护性三维度审查。\n',
  )
})

afterEach(() => {
  rmSync(dir, { recursive: true, force: true })
})

const mockClient: ModelClient = {
  async *stream(): AsyncGenerator<ModelStreamEvent> {
    yield { type: 'message_start', id: 'm' }
    yield { type: 'content_start', blockIndex: 0, blockType: 'text' }
    yield { type: 'text_delta', blockIndex: 0, delta: 'ok' }
    yield { type: 'message_complete', stopReason: 'end_turn', usage: { inputTokens: 1, outputTokens: 1 } }
  },
}

describe('/ 斜杠命令与 @ 引用（对齐 Antigravity）', () => {
  test('输入 / 在对话页与欢迎页均置顶展示内置 /swarm 与 /plan，并区分独立技能与插件技能', () => {
    const skills = [
      {
        name: 'code-review',
        description: '项目代码审查',
        source: 'mutark-project',
        userInvocable: true,
        disableModelInvocation: false,
        enabled: true,
        estTokens: 50,
      },
      {
        name: 'cad:ecad-check',
        description: 'PCB DRC 检查',
        source: 'plugin',
        pluginName: 'cad',
        userInvocable: true,
        disableModelInvocation: false,
        enabled: true,
        estTokens: 80,
      },
    ]

    const inWelcome = buildSlashEntries('', skills, { inActiveChat: false })
    expect(inWelcome[0]?.name).toBe('swarm')
    expect(inWelcome[0]?.category).toBe('builtin')
    expect(inWelcome.some(e => e.name === 'plan')).toBe(true)
    expect(inWelcome.some(e => e.name === 'compact')).toBe(false)

    const inChat = buildSlashEntries('', skills, { inActiveChat: true })
    expect(inChat.filter(e => e.category === 'builtin').map(e => e.name)).toEqual([
      'swarm',
      'plan',
      'compact',
      'clear',
      'agents',
    ])
    const projSkill = inChat.find(e => e.name === 'code-review')
    const plugSkill = inChat.find(e => e.name === 'cad:ecad-check')
    expect(projSkill?.badge).toBe('项目技能')
    expect(projSkill?.badgeTone).toBe('skill')
    expect(plugSkill?.badge).toBe('插件 · cad')
    expect(plugSkill?.badgeTone).toBe('plugin')

    expect(detectSlashTrigger('/sw', 3)?.query).toBe('sw')
    expect(detectSlashTrigger('hello /sw', 9)).toBeNull()
  })

  test('输入 @ 可在句子任意位置触发并忽略邮箱，支持技能、文件与子代理/Swarm 成员分类', () => {
    expect(detectMentionTrigger('test@example.com', 16)).toBeNull()
    const span = detectMentionTrigger('请重构 @src/App', 12)
    expect(span).toEqual({ query: 'src/App', start: 4, end: 12 })
    expect(replaceTriggerSpan('请重构 @src/App', span!, '@src/App.tsx ')).toEqual({
      value: '请重构 @src/App.tsx ',
      caret: 17,
    })

    const entries = buildMentionEntries({
      query: '',
      skills: [
        {
          name: 'cad:ecad-check',
          description: 'PCB 检查',
          source: 'plugin',
          pluginName: 'cad',
          userInvocable: true,
          disableModelInvocation: false,
          enabled: true,
          estTokens: 50,
        },
      ],
      files: [{ path: 'src/App.tsx', name: 'App.tsx', type: 'file' }],
    })
    expect(entries.some(e => e.kind === 'skill' && e.badge === '插件 · cad')).toBe(true)
    expect(entries.some(e => e.kind === 'file' && e.label === '@src/App.tsx')).toBe(true)
    expect(entries.some(e => e.kind === 'agent' && e.label === '@Explore')).toBe(true)
  })

  test('searchFiles 忽略 node_modules 并准确检索工作区文件', async () => {
    const hits = await searchFiles(join(dir, 'proj'), 'app', 10)
    expect(hits.some(h => h.path === 'src/App.tsx')).toBe(true)
    expect(hits.some(h => h.path.includes('node_modules'))).toBe(false)
  })

  test('SessionManager.expandInlineMentions 安全展开 @技能 与 @工作区文件，拒绝路径越界与邮箱', async () => {
    const mgr = new SessionManager(dir)
    try {
      const sid = await mgr.createSession({
        cwd: join(dir, 'proj'),
        provider: { providerId: 'test', apiFormat: 'anthropic', apiKey: 'k', defaultModel: 'm' },
        model: 'm',
        modelClientFactory: () => mockClient,
      })
      const expanded = await mgr.expandInlineMentions(
        sid,
        '请按 @code-review 审查 @src/App.tsx，忽略 @../../etc/passwd 和 user@example.com',
      )
      expect(expanded.skills).toEqual(['code-review'])
      expect(expanded.files).toEqual(['src/App.tsx'])
      expect(expanded.modelText).toContain('<referenced_skill name="code-review"')
      expect(expanded.modelText).toContain('安全、性能、可维护性')
      expect(expanded.modelText).toContain('<referenced_file path="src/App.tsx">')
      expect(expanded.modelText).toContain('export function App()')
      expect(expanded.modelText).not.toContain('etc/passwd">')
    } finally {
      await mgr.shutdown()
    }
  })
})
