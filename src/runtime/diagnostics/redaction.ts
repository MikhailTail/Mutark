/**
 * 诊断日志脱敏扫描器（对齐 cc-haha src/server/services/diagnosticRedaction.ts）
 *
 * 递归扫描 JSON / Node inspect / HTTP header / 环境变量形式文本中的凭据字段，
 * 确保写入磁盘、展示前端、复制 Issue 报告与导出诊断包时不泄露 API Key / Token / Cookie / 密码。
 */

const REDACTED = '[REDACTED]'

function isQuote(char: string | undefined): boolean {
  return char === '"' || char === "'" || char === '`'
}

export function isSensitiveDiagnosticKey(key: string): boolean {
  return /(?:appid|apikey|token|secret|password|authorization|cookie|oauth)$/i.test(
    key.replace(/[^a-z0-9]/gi, ''),
  )
}

function quotedEnd(text: string, start: number): number {
  const quote = text[start]
  for (let index = start + 1; index < text.length; index++) {
    if (text[index] === '\\') index++
    else if (text[index] === quote) return index + 1
  }
  return text.length
}

function decodeQuoted(text: string): string {
  if (text[0] === '"') {
    try {
      return JSON.parse(text) as string
    } catch {
      /* fallback */
    }
  }
  return text.slice(1, -1).replace(/\\([\\'"/bfnrt]|u[0-9a-f]{4})/gi, (_, escape: string) => {
    if (escape.startsWith('u')) return String.fromCharCode(Number.parseInt(escape.slice(1), 16))
    return ({ b: '\b', f: '\f', n: '\n', r: '\r', t: '\t' } as Record<string, string>)[escape] ?? escape
  })
}

function valueEnd(text: string, start: number): number {
  if (isQuote(text[start])) {
    let end = quotedEnd(text, start)
    let continuation: RegExpMatchArray | null
    while ((continuation = text.slice(end).match(/^\s*\+\s*(['"`])/))) {
      end = quotedEnd(text, end + continuation[0].length - 1)
    }
    return end
  }
  if (text[start] === '{' || text[start] === '[') {
    const stack: string[] = []
    for (let index = start; index < text.length; index++) {
      const char = text[index]
      if (isQuote(char)) index = quotedEnd(text, index) - 1
      else if (char === '{' || char === '[') stack.push(char)
      else if (char === '}' || char === ']') {
        stack.pop()
        if (!stack.length) return index + 1
      }
    }
    return text.length
  }
  return start + (text.slice(start).match(/^[^\s,;}&\]"']+/)?.[0].length ?? 0)
}

export function redactDiagnosticText(text: string, depth = 0): string {
  if (depth > 8) return REDACTED
  let result = ''
  let index = 0
  while (index < text.length) {
    const start = index
    const quoted =
      isQuote(text[index]) && !(text[index] === "'" && /[\p{L}\p{N}]/u.test(text[index - 1] ?? ''))
    const word = quoted ? undefined : text.slice(index).match(/^[a-z0-9_-]+/i)?.[0]
    if (!quoted && !word) {
      result += text[index++]
      continue
    }
    index = quoted ? quotedEnd(text, index) : index + word!.length
    const token = text.slice(start, index)
    const key = quoted ? decodeQuoted(token) : token
    const separator = text.slice(index).match(/^\s*[:=]\s*/)?.[0]
    if (separator && isSensitiveDiagnosticKey(key)) {
      index += separator.length
      const header = key.replace(/[^a-z]/gi, '').toLowerCase()
      const structured = /^(?:[\[{]|(?:null|true|false)(?=[ \t]*(?:[,}\]\r\n]|$)))/.test(text.slice(index))
      if (
        !quoted &&
        separator.includes(':') &&
        !isQuote(text[index]) &&
        !structured &&
        (header.endsWith('cookie') ||
          (header.endsWith('authorization') && !/^(?:Bearer|Basic)\s+/i.test(text.slice(index))))
      ) {
        const newline = text.slice(index).search(/[\r\n]/)
        index = newline < 0 ? text.length : index + newline
        result += token + separator + REDACTED
        continue
      }
      const scheme = text.slice(index).match(/^(?:Bearer|Basic)\s+/i)?.[0] ?? ''
      index += scheme.length
      const end = valueEnd(text, index)
      const quote = isQuote(text[index]) ? text[index] : quoted ? '"' : ''
      result += token + separator + scheme + quote + REDACTED + quote
      index = end
    } else if (quoted) {
      const decoded = decodeQuoted(token)
      const sanitized = redactDiagnosticText(decoded, depth + 1)
      result += sanitized === decoded ? token : JSON.stringify(sanitized)
    } else {
      result += token
    }
  }
  return result
    .replace(/\b(Bearer\s+)(?!\[REDACTED\])[^\s,;"'}\]]+/gi, '$1[REDACTED]')
    .replace(/\b(?:sk-ant-[A-Za-z0-9_-]{12,}|sk-proj-[A-Za-z0-9_-]{12,}|sk-[A-Za-z0-9]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{12,}|AIza[0-9A-Za-z_-]{20,}|(?:AKIA|ASIA)[A-Z0-9]{16})\b/g, REDACTED)
}

/** 检测常见密钥特征（供分享前二次校验） */
export function containsSecretPattern(text: string): boolean {
  return /\b(?:sk-ant-|sk-proj-|sk-[A-Za-z0-9]{20,}|gh[pousr]_|xox[baprs]-|AIza[0-9A-Za-z_-]{20,}|(?:AKIA|ASIA)[A-Z0-9]{16})\b/.test(
    text,
  )
}
