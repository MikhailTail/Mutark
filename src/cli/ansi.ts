/**
 * CLI ANSI 样式与轻量终端 Markdown 渲染（零外部依赖，遵守 NO_COLOR / TTY 语义）
 */

export function supportsColor(stream: NodeJS.WriteStream = process.stdout): boolean {
  if (process.env.NO_COLOR !== undefined && process.env.NO_COLOR !== '') return false
  if (process.env.FORCE_COLOR && process.env.FORCE_COLOR !== '0') return true
  return Boolean(stream.isTTY)
}

function wrap(code: string, reset: string, text: string, enabled: boolean): string {
  return enabled ? `\x1b[${code}m${text}\x1b[${reset}m` : text
}

export function createAnsi(enabled = supportsColor()) {
  return {
    enabled,
    bold: (s: string) => wrap('1', '22', s, enabled),
    dim: (s: string) => wrap('2', '22', s, enabled),
    italic: (s: string) => wrap('3', '23', s, enabled),
    underline: (s: string) => wrap('4', '24', s, enabled),
    red: (s: string) => wrap('31', '39', s, enabled),
    green: (s: string) => wrap('32', '39', s, enabled),
    yellow: (s: string) => wrap('33', '39', s, enabled),
    blue: (s: string) => wrap('34', '39', s, enabled),
    magenta: (s: string) => wrap('35', '39', s, enabled),
    cyan: (s: string) => wrap('36', '39', s, enabled),
    gray: (s: string) => wrap('90', '39', s, enabled),
    bgDim: (s: string) => wrap('48;5;236', '49', s, enabled),
  }
}

export type Ansi = ReturnType<typeof createAnsi>

/** 截断工具结果预览，避免刷屏 */
export function summarizeToolPreview(text: string, maxLines = 4, maxChars = 320): string {
  const clean = text.replace(/\r\n/g, '\n').trim()
  if (!clean) return ''
  const lines = clean.split('\n')
  const head = lines.slice(0, maxLines).join('\n')
  const clipped = head.length > maxChars ? `${head.slice(0, maxChars)}…` : head
  const extraLines = lines.length - maxLines
  return extraLines > 0 ? `${clipped}\n…（其余 ${extraLines} 行已折叠）` : clipped
}

/** 简要展示工具调用核心参数 */
export function formatToolInputBrief(name: string, input: Record<string, unknown>): string {
  const pick = (...keys: string[]): string | undefined => {
    for (const k of keys) {
      const v = input[k]
      if (typeof v === 'string' && v.trim()) return v.trim()
    }
    return undefined
  }
  const primary =
    pick('command', 'file_path', 'path', 'pattern', 'query', 'url', 'skill', 'description') ?? ''
  if (primary) {
    const oneLine = primary.replace(/\s+/g, ' ')
    return oneLine.length > 90 ? `${oneLine.slice(0, 89)}…` : oneLine
  }
  const keys = Object.keys(input)
  if (keys.length === 0) return ''
  const raw = JSON.stringify(input)
  return raw.length > 90 ? `${raw.slice(0, 89)}…` : raw
}

const SPINNER_FRAMES = ['⠋', '⠙', '⠹', '⠸', '⠼', '⠴', '⠦', '⠧', '⠇', '⠏']

export class CliSpinner {
  private timer: ReturnType<typeof setInterval> | null = null
  private frame = 0
  private label = ''
  private active = false

  constructor(private stream: NodeJS.WriteStream = process.stderr, private ansi: Ansi = createAnsi(supportsColor(stream))) {}

  start(label: string): void {
    this.label = label
    if (!this.stream.isTTY) return
    if (this.active) {
      this.render()
      return
    }
    this.active = true
    this.render()
    this.timer = setInterval(() => {
      this.frame = (this.frame + 1) % SPINNER_FRAMES.length
      this.render()
    }, 90)
  }

  update(label: string): void {
    this.label = label
    if (this.active && this.stream.isTTY) this.render()
  }

  stop(finalLine?: string): void {
    if (this.timer) {
      clearInterval(this.timer)
      this.timer = null
    }
    if (this.active && this.stream.isTTY) {
      this.stream.write('\r\x1b[2K')
    }
    this.active = false
    if (finalLine) {
      this.stream.write(`${finalLine}\n`)
    }
  }

  private render(): void {
    const icon = this.ansi.cyan(SPINNER_FRAMES[this.frame]!)
    this.stream.write(`\r\x1b[2K${icon} ${this.ansi.dim(this.label)}`)
  }
}
