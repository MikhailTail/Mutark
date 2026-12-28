/**
 * 终端主题与字体桥接（对标 cc-haha desktop/src/lib/terminalTheme.ts）
 *
 * xterm.js 绘制在 Canvas/DOM 内部，无法直接读取 CSS 变量；
 * 此模块从 <html data-theme> 计算后的 CSS Token 解析完整的 ITheme 16 色板，
 * 切换 Mutark 浅色 / 深色 / 跟随系统主题时立即热更新终端配色，无需重启 Shell。
 */

export interface TerminalPalette {
  background: string
  foreground: string
  cursor: string
  cursorAccent: string
  selectionBackground: string
  black: string
  red: string
  green: string
  yellow: string
  blue: string
  magenta: string
  cyan: string
  white: string
  brightBlack: string
  brightRed: string
  brightGreen: string
  brightYellow: string
  brightBlue: string
  brightMagenta: string
  brightCyan: string
  brightWhite: string
}

const FALLBACK_DARK: TerminalPalette = {
  background: '#151619',
  foreground: '#DFDFDF',
  cursor: '#DFDFDF',
  cursorAccent: '#151619',
  selectionBackground: 'rgba(124, 140, 255, 0.28)',
  black: '#181818',
  red: '#F67576',
  green: '#85DF7B',
  yellow: '#F2B84B',
  blue: '#6DCBF4',
  magenta: '#C18CFF',
  cyan: '#67D4D4',
  white: '#DFDFDF',
  brightBlack: '#969696',
  brightRed: '#FF8A8B',
  brightGreen: '#9CE893',
  brightYellow: '#FFD06B',
  brightBlue: '#8FD8FA',
  brightMagenta: '#D1A6FF',
  brightCyan: '#8AE3E3',
  brightWhite: '#FFFFFF',
}

const TOKEN_BY_SLOT: Record<keyof TerminalPalette, string> = {
  background: '--color-terminal-bg',
  foreground: '--color-terminal-fg',
  cursor: '--color-terminal-cursor',
  cursorAccent: '--color-terminal-bg',
  selectionBackground: '--color-terminal-selection',
  black: '--color-terminal-ansi-black',
  red: '--color-terminal-ansi-red',
  green: '--color-terminal-ansi-green',
  yellow: '--color-terminal-ansi-yellow',
  blue: '--color-terminal-ansi-blue',
  magenta: '--color-terminal-ansi-magenta',
  cyan: '--color-terminal-ansi-cyan',
  white: '--color-terminal-ansi-white',
  brightBlack: '--color-terminal-ansi-bright-black',
  brightRed: '--color-terminal-ansi-bright-red',
  brightGreen: '--color-terminal-ansi-bright-green',
  brightYellow: '--color-terminal-ansi-bright-yellow',
  brightBlue: '--color-terminal-ansi-bright-blue',
  brightMagenta: '--color-terminal-ansi-bright-magenta',
  brightCyan: '--color-terminal-ansi-bright-cyan',
  brightWhite: '--color-terminal-ansi-bright-white',
}

export const DEFAULT_TERMINAL_FONT_SIZE = 13
export const MIN_TERMINAL_FONT_SIZE = 8
export const MAX_TERMINAL_FONT_SIZE = 32

export function normalizeTerminalFontSize(value: unknown): number {
  return typeof value === 'number' && Number.isFinite(value)
    ? Math.round(Math.min(MAX_TERMINAL_FONT_SIZE, Math.max(MIN_TERMINAL_FONT_SIZE, value)))
    : DEFAULT_TERMINAL_FONT_SIZE
}

export function readTerminalPalette(root?: HTMLElement): TerminalPalette {
  const el = root ?? (typeof document === 'undefined' ? null : document.documentElement)
  if (!el || typeof getComputedStyle !== 'function') return { ...FALLBACK_DARK }
  const computed = getComputedStyle(el)
  const palette = { ...FALLBACK_DARK }
  for (const [slot, token] of Object.entries(TOKEN_BY_SLOT) as Array<[keyof TerminalPalette, string]>) {
    const val = computed.getPropertyValue(token).trim()
    if (val) palette[slot] = val
  }
  return palette
}

export function readTerminalFontFamily(fontFamily = '', root?: HTMLElement): string {
  const el = root ?? (typeof document === 'undefined' ? null : document.documentElement)
  const fallback = "'JetBrains Mono', 'SF Mono', Consolas, monospace"
  const cssMono = el && typeof getComputedStyle === 'function'
    ? getComputedStyle(el).getPropertyValue('--font-mono').trim()
    : ''
  const defaults = cssMono && !cssMono.includes('var(') ? cssMono : fallback
  const custom = fontFamily.trim()
  return custom ? `${JSON.stringify(custom)}, ${defaults}` : defaults
}
