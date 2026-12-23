/**
 * 轻量 5 字段 Cron 表达式解析器（零依赖，使用本地时区）
 *
 * 字段顺序：minute(0-59) hour(0-23) day-of-month(1-31) month(1-12) day-of-week(0-7, 0/7 均为周日)
 */

interface ParsedField {
  any: boolean
  values: Set<number>
}

function parseField(raw: string, min: number, max: number, normalizeSunday = false): ParsedField | null {
  const field = raw.trim()
  if (!field) return null
  const out = new Set<number>()

  const addVal = (v: number) => {
    let n = v
    if (normalizeSunday && n === 7) n = 0
    if (n >= min && n <= max) out.add(n)
    else if (normalizeSunday && v === 7) out.add(0)
  }

  if (field === '*') {
    for (let i = min; i <= max; i++) addVal(i)
    return { any: true, values: out }
  }

  for (const part of field.split(',')) {
    const seg = part.trim()
    if (!seg) return null
    const stepParts = seg.split('/')
    if (stepParts.length > 2) return null
    const rangeStr = stepParts[0]!
    const step = stepParts.length === 2 ? Number(stepParts[1]) : 1
    if (!Number.isInteger(step) || step <= 0) return null

    let start: number
    let end: number
    if (rangeStr === '*') {
      start = min
      end = max
    } else if (rangeStr.includes('-')) {
      const bounds = rangeStr.split('-')
      if (bounds.length !== 2) return null
      start = Number(bounds[0])
      end = Number(bounds[1])
      if (!Number.isInteger(start) || !Number.isInteger(end) || start > end) return null
      if (start < min || end > max) return null
    } else {
      const single = Number(rangeStr)
      if (!Number.isInteger(single) || single < min || single > max) return null
      start = single
      end = stepParts.length === 2 ? max : single
    }

    for (let v = start; v <= end; v += step) addVal(v)
  }

  if (out.size === 0) return null
  return { any: false, values: out }
}

interface ParsedCron {
  min: ParsedField
  hour: ParsedField
  dom: ParsedField
  month: ParsedField
  dow: ParsedField
}

function parseCronExpr(expr: string): ParsedCron | null {
  const parts = expr.trim().split(/\s+/)
  if (parts.length !== 5) return null
  const min = parseField(parts[0]!, 0, 59)
  const hour = parseField(parts[1]!, 0, 23)
  const dom = parseField(parts[2]!, 1, 31)
  const month = parseField(parts[3]!, 1, 12)
  const dow = parseField(parts[4]!, 0, 7, true)
  if (!min || !hour || !dom || !month || !dow) return null
  return { min, hour, dom, month, dow }
}

export function isValidCron(expr: string): boolean {
  return parseCronExpr(expr) !== null
}

/** 计算给定基准时间之后的下一次触发时间戳（毫秒，本地时区），最多向前搜索 366 天 */
export function computeNextRunAt(expr: string, fromMs: number = Date.now()): number | null {
  const parsed = parseCronExpr(expr)
  if (!parsed) return null

  const d = new Date(fromMs)
  d.setSeconds(0, 0)
  d.setMinutes(d.getMinutes() + 1)

  const limit = fromMs + 366 * 24 * 60 * 60 * 1000
  while (d.getTime() <= limit) {
    const mon = d.getMonth() + 1
    if (!parsed.month.values.has(mon)) {
      d.setMonth(d.getMonth() + 1, 1)
      d.setHours(0, 0, 0, 0)
      continue
    }

    const domOk = parsed.dom.values.has(d.getDate())
    const dowOk = parsed.dow.values.has(d.getDay())
    const dayMatches =
      parsed.dom.any || parsed.dow.any ? domOk && dowOk : domOk || dowOk
    if (!dayMatches) {
      d.setDate(d.getDate() + 1)
      d.setHours(0, 0, 0, 0)
      continue
    }

    if (!parsed.hour.values.has(d.getHours())) {
      d.setHours(d.getHours() + 1, 0, 0, 0)
      continue
    }

    if (!parsed.min.values.has(d.getMinutes())) {
      d.setMinutes(d.getMinutes() + 1, 0, 0)
      continue
    }

    return d.getTime()
  }
  return null
}
