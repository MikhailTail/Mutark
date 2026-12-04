/**
 * 斜杠命令解析（纯函数）
 *
 * 仅当整条用户输入形如 `/name` 或 `/name args`（name 由小写字母数字下划线连字符组成、
 * 可带一层冒号命名空间如 `plugin:skill`、且紧跟行首）才算命令；
 * `/ hello`、`a/b`、`http://x` 等都不算。
 */
export interface SlashCommand {
  name: string
  args: string
}

export function parseSlash(text: string): SlashCommand | null {
  const trimmed = text.trimStart()
  if (!trimmed.startsWith('/')) return null
  // 排除 // 或 /  空格开头（可能是路径/URL）；支持一层冒号命名空间
  const m = /^\/([a-z0-9][a-z0-9_-]*(?::[a-z0-9][a-z0-9_-]*)?)(?:\s+([\s\S]*))?$/i.exec(trimmed)
  if (!m) return null
  return { name: m[1]!, args: (m[2] ?? '').trim() }
}
