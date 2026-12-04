/**
 * 极简 YAML frontmatter 解析（不引第三方库）
 *
 * 只处理 SKILL.md 常见子集：
 *   - `---\n key: value \n---` 包裹
 *   - `key: value`（值含冒号/引号按原样）
 *   - 数组：`key:` 后跟缩进的 `- item`，或 `key: [a, b]`
 *   - 块标量：`key: |` / `key: >` 后跟缩进文本
 */

export interface ParsedSkill {
  frontmatter: Record<string, unknown>
  /** 去掉 frontmatter 后的正文 */
  body: string
}

/** 拆分 frontmatter 与正文 */
export function splitFrontmatter(raw: string): { fmText: string | null; body: string } {
  // 允许文件开头有 BOM / 空行
  const text = raw.replace(/^\uFEFF/, '')
  const m = /^---\r?\n([\s\S]*?)\r?\n---\r?\n?([\s\S]*)$/.exec(text)
  if (!m) return { fmText: null, body: text }
  return { fmText: m[1]!, body: m[2] ?? '' }
}

/** 解析 frontmatter 文本为对象 */
export function parseFrontmatterText(fmText: string): Record<string, unknown> {
  const out: Record<string, unknown> = {}
  const lines = fmText.split(/\r?\n/)
  let i = 0
  while (i < lines.length) {
    const line = lines[i]!
    i++
    const t = line.trim()
    if (!t || t.startsWith('#')) continue
    const kv = /^([A-Za-z0-9_-]+)\s*:\s*(.*)$/.exec(t)
    if (!kv) continue
    const key = kv[1]!
    let value = kv[2] ?? ''

    // 块标量 | 或 >
    if (value === '|' || value === '>' || value === '|-') {
      const folded = value.startsWith('>')
      const block: string[] = []
      while (i < lines.length && (/^\s+/.test(lines[i]!) || lines[i]!.trim() === '')) {
        block.push(lines[i]!.replace(/^\s{0,4}/, ''))
        i++
      }
      out[key] = folded ? block.join(' ').trim() : block.join('\n').replace(/\n+$/, '')
      continue
    }

    // 行内数组 [a, b]
    if (/^\[.*\]$/.test(value)) {
      out[key] = value
        .slice(1, -1)
        .split(',')
        .map(s => unquote(s.trim()))
        .filter(Boolean)
      continue
    }

    // 空的 key → 可能是数组块
    if (value === '') {
      const arr: string[] = []
      while (i < lines.length && /^\s*-\s+/.test(lines[i]!)) {
        arr.push(unquote(lines[i]!.replace(/^\s*-\s+/, '').trim()))
        i++
      }
      if (arr.length > 0) {
        out[key] = arr
        continue
      }
      out[key] = ''
      continue
    }

    out[key] = unquote(stripInlineComment(value).trim())
  }
  return out
}

function stripInlineComment(v: string): string {
  // 仅当 # 前有空格且不在引号内才当注释
  if (/^['"]/.test(v)) return v
  const idx = v.search(/\s#/)
  return idx >= 0 ? v.slice(0, idx) : v
}

function unquote(s: string): string {
  if ((s.startsWith('"') && s.endsWith('"')) || (s.startsWith("'") && s.endsWith("'"))) return s.slice(1, -1)
  return s
}

/** 解析整份 SKILL.md：返回 frontmatter 对象与正文 */
export function parseSkillFile(raw: string, fallbackName: string): ParsedSkill {
  const { fmText, body } = splitFrontmatter(raw)
  const frontmatter = fmText ? parseFrontmatterText(fmText) : {}
  if (!frontmatter.name) frontmatter.name = fallbackName
  if (!frontmatter.description) {
    // 缺省取正文首个非空行
    const firstLine = body
      .split(/\r?\n/)
      .map(l => l.trim())
      .find(Boolean)
    frontmatter.description = firstLine ?? ''
  }
  return { frontmatter, body }
}
