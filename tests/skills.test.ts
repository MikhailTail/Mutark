import { describe, test, expect, beforeEach, afterEach } from 'bun:test'
import { mkdtempSync, rmSync, mkdirSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { parseSkillFile, parseFrontmatterText } from '../src/runtime/skills/frontmatter.ts'
import { loadAll, setEnabled, discoverDirs } from '../src/runtime/skills/registry.ts'
import { saveStoragePaths } from '../src/runtime/persist/storagePaths.ts'
import { parseSlash } from '../src/runtime/skills/command.ts'
import { expandSkillBody } from '../src/runtime/tools/skill.ts'

let home: string
let cwd: string
let baseDir: string

function writeSkill(root: string, name: string, content: string) {
  const dir = join(root, 'skills', name)
  mkdirSync(dir, { recursive: true })
  writeFileSync(join(dir, 'SKILL.md'), content, 'utf-8')
}

beforeEach(() => {
  home = mkdtempSync(join(tmpdir(), 'mutark-skill-home-'))
  cwd = mkdtempSync(join(tmpdir(), 'mutark-skill-cwd-'))
  baseDir = join(home, '.mutark')
  mkdirSync(baseDir, { recursive: true })
})
afterEach(() => {
  try { rmSync(home, { recursive: true, force: true }) } catch { /* ignore */ }
  try { rmSync(cwd, { recursive: true, force: true }) } catch { /* ignore */ }
})

describe('frontmatter 解析', () => {
  test('基础 key:value 与块标量', () => {
    const fm = parseFrontmatterText('name: hello\ndescription: 打招呼\nversion: 1.0.0')
    expect(fm.name).toBe('hello')
    expect(fm.description).toBe('打招呼')
    expect(fm.version).toBe('1.0.0')
  })
  test('数组 - item 与行内 []', () => {
    const fm = parseFrontmatterText('allowed-tools:\n  - Read\n  - Bash\npaths: [a/**, b/*.ts]')
    expect(fm['allowed-tools']).toEqual(['Read', 'Bash'])
    expect(fm.paths).toEqual(['a/**', 'b/*.ts'])
  })
  test('无 frontmatter 回退目录名，desc 取正文首行', () => {
    const p = parseSkillFile('# 标题\n正文', 'my-skill')
    expect(p.frontmatter.name).toBe('my-skill')
    expect(p.frontmatter.description).toBe('# 标题')
  })
})

describe('parseSlash', () => {
  test('识别 /name 与 /name args', () => {
    expect(parseSlash('/hello')).toEqual({ name: 'hello', args: '' })
    expect(parseSlash('/hello 张三 你好')).toEqual({ name: 'hello', args: '张三 你好' })
  })
  test('不误判 URL/路径/空格开头', () => {
    expect(parseSlash('http://x')).toBeNull()
    expect(parseSlash('a/b')).toBeNull()
    expect(parseSlash('/ hello')).toBeNull()
    expect(parseSlash('普通文本')).toBeNull()
  })
})

describe('expandSkillBody', () => {
  test('替换 $ARGUMENTS 与 $1', () => {
    expect(expandSkillBody('给 $ARGUMENTS 打招呼', '张三')).toBe('给 张三 打招呼')
    expect(expandSkillBody('$1 和 $2', 'A B')).toBe('A 和 B')
  })
  test('无占位符时末尾追加参数', () => {
    expect(expandSkillBody('正文', '参数')).toContain('参数')
  })
})

describe('registry 扫描与去重/启停', () => {
  test('默认与 ~/.claude/skills 隔离，显式开启后 mutark-user 优先去重', () => {
    writeSkill(join(home, '.mutark'), 'hello', '---\nname: hello\ndescription: mutark版\n---\n正文M')
    writeSkill(join(home, '.claude'), 'hello', '---\nname: hello\ndescription: claude版\n---\n正文C')
    writeSkill(join(home, '.claude'), 'other', '---\nname: other\ndescription: 其他\n---\nX')

    // 默认隔离：不会加载 ~/.claude/skills
    const isolated = loadAll({ cwd, homeDir: home, baseDir })
    expect(isolated.find(s => s.name === 'hello')!.description).toBe('mutark版')
    expect(isolated.find(s => s.name === 'other')).toBeUndefined()

    // 显式开启兼容扫描后，mutark-user 仍优先
    saveStoragePaths({ includeExternalSkills: true }, home)
    const list = loadAll({ cwd, homeDir: home, baseDir })
    const hello = list.find(s => s.name === 'hello')!
    expect(hello.description).toBe('mutark版')
    expect(hello.source).toBe('mutark-user')
    expect(hello.shadowedBy).toBe('claude-user')
    expect(list.find(s => s.name === 'other')!.source).toBe('claude-user')
  })

  test('支持自定义 skillsDir', () => {
    const customSkills = join(home, 'custom-mutark', 'skills')
    mkdirSync(join(customSkills, 'cad-tip'), { recursive: true })
    writeFileSync(join(customSkills, 'cad-tip', 'SKILL.md'), '---\nname: cad-tip\ndescription: 自定义目录\n---\n正文')
    saveStoragePaths({ skillsDir: customSkills }, home)
    const list = loadAll({ cwd, homeDir: home, baseDir })
    expect(list.find(s => s.name === 'cad-tip')?.description).toBe('自定义目录')
  })

  test('estTokens 约为字符数/4', () => {
    writeSkill(join(home, '.mutark'), 'tok', '---\nname: tok\n---\n' + 'a'.repeat(400))
    const rec = loadAll({ cwd, homeDir: home, baseDir }).find(s => s.name === 'tok')!
    expect(rec.estTokens).toBe(Math.ceil(400 / 4))
  })

  test('启停：禁用后 enabled=false，再启用恢复', () => {
    writeSkill(join(home, '.mutark'), 'toggle', '---\nname: toggle\n---\n正文')
    expect(loadAll({ cwd, homeDir: home, baseDir }).find(s => s.name === 'toggle')!.enabled).toBe(true)
    setEnabled(baseDir, 'toggle', false)
    expect(loadAll({ cwd, homeDir: home, baseDir }).find(s => s.name === 'toggle')!.enabled).toBe(false)
    setEnabled(baseDir, 'toggle', true)
    expect(loadAll({ cwd, homeDir: home, baseDir }).find(s => s.name === 'toggle')!.enabled).toBe(true)
  })

  test('项目级 .mutark/skills 被扫描', () => {
    writeSkill(join(cwd, '.mutark'), 'proj', '---\nname: proj\n---\nP')
    const list = loadAll({ cwd, homeDir: home, baseDir })
    expect(list.find(s => s.name === 'proj')!.source).toBe('mutark-project')
  })

  test('discoverDirs 去重且含 home 用户目录', () => {
    const dirs = discoverDirs({ cwd, homeDir: home })
    const norm = dirs.map(d => d.dir.replace(/\\/g, '/'))
    expect(norm).toContain(join(home, '.mutark', 'skills').replace(/\\/g, '/'))
    expect(new Set(norm).size).toBe(norm.length)
  })
})
