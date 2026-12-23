/**
 * Cron 表达式中文描述、校验与可视化配置互转（参考 cc-haha cronDescribe.ts）
 */

export type FrequencyKey =
  | 'everyNMinutes'
  | 'everyNHours'
  | 'daily'
  | 'weekdays'
  | 'specificDays'
  | 'monthly'
  | 'customCron'

export interface ParsedCron {
  frequency: FrequencyKey
  time: string
  minuteInterval: number
  hourInterval: number
  minuteOffset: number
  selectedDays: number[]
  monthDay: number
  customCron: string
}

const DOW_LABELS = ['周日', '周一', '周二', '周三', '周四', '周五', '周六']

function pad(n: number): string {
  return n.toString().padStart(2, '0')
}

function formatTime(hour: number, minute: number): string {
  return `${pad(hour)}:${pad(minute)}`
}

export function describeCronZh(cron: string): string {
  const fields = cron.trim().split(/\s+/)
  if (fields.length !== 5) return cron.trim() || '未设置'
  const [min, hour, dom, month, dow] = fields as [string, string, string, string, string]

  if (hour === '*' && dom === '*' && month === '*' && dow === '*') {
    const m = min.match(/^\*\/(\d+)$/)
    if (m) return Number(m[1]) === 1 ? '每分钟' : `每 ${m[1]} 分钟`
    if (min === '*') return '每分钟'
  }

  if (/^\d+$/.test(min) && dom === '*' && month === '*' && dow === '*') {
    const h = hour.match(/^\*\/(\d+)$/)
    if (h) {
      const mNum = Number(min)
      const hNum = Number(h[1])
      if (mNum === 0) return hNum === 1 ? '每小时' : `每 ${hNum} 小时`
      return `每 ${hNum} 小时（:${pad(mNum)}）`
    }
  }

  if (/^\d+$/.test(min) && /^\d+$/.test(hour) && dom === '*' && month === '*') {
    const t = formatTime(Number(hour), Number(min))
    if (dow === '*') return `每天 ${t}`
    if (dow === '1-5') return `工作日 ${t}`
    if (/^[\d,-]+$/.test(dow)) {
      const days: string[] = []
      for (const seg of dow.split(',')) {
        const range = seg.match(/^(\d+)-(\d+)$/)
        if (range) {
          for (let d = Number(range[1]); d <= Number(range[2]); d++) days.push(DOW_LABELS[d % 7]!)
        } else {
          days.push(DOW_LABELS[Number(seg) % 7]!)
        }
      }
      return `${days.join('、')} ${t}`
    }
  }

  if (/^\d+$/.test(min) && /^\d+$/.test(hour) && /^\d+$/.test(dom) && month === '*' && dow === '*') {
    return `每月 ${Number(dom)} 日 ${formatTime(Number(hour), Number(min))}`
  }

  return `Cron: ${cron.trim()}`
}

export function buildCronFromParsed(p: ParsedCron): string {
  const [hStr = '9', mStr = '0'] = p.time.split(':')
  const h = Math.max(0, Math.min(23, Number(hStr) || 0))
  const m = Math.max(0, Math.min(59, Number(mStr) || 0))
  switch (p.frequency) {
    case 'everyNMinutes':
      return `*/${Math.max(1, Math.min(59, p.minuteInterval || 15))} * * * *`
    case 'everyNHours':
      return `${Math.max(0, Math.min(59, p.minuteOffset || 0))} */${Math.max(1, Math.min(23, p.hourInterval || 1))} * * *`
    case 'daily':
      return `${m} ${h} * * *`
    case 'weekdays':
      return `${m} ${h} * * 1-5`
    case 'specificDays': {
      const days = p.selectedDays.length > 0 ? [...new Set(p.selectedDays)].sort((a, b) => a - b) : [1]
      return `${m} ${h} * * ${days.join(',')}`
    }
    case 'monthly':
      return `${m} ${h} ${Math.max(1, Math.min(31, p.monthDay || 1))} * *`
    case 'customCron':
    default:
      return p.customCron.trim()
  }
}

export function parseCronToForm(cron: string): ParsedCron {
  const base: ParsedCron = {
    frequency: 'daily',
    time: '09:00',
    minuteInterval: 30,
    hourInterval: 2,
    minuteOffset: 0,
    selectedDays: [1],
    monthDay: 1,
    customCron: cron,
  }
  const parts = cron.trim().split(/\s+/)
  if (parts.length !== 5) return { ...base, frequency: 'customCron' }
  const [min, hour, dom, month, dow] = parts as [string, string, string, string, string]

  if (/^\*\/\d+$/.test(min) && hour === '*' && dom === '*' && month === '*' && dow === '*') {
    return { ...base, frequency: 'everyNMinutes', minuteInterval: Number(min.slice(2)) }
  }
  if (/^\d+$/.test(min) && /^\*\/\d+$/.test(hour) && dom === '*' && month === '*' && dow === '*') {
    return { ...base, frequency: 'everyNHours', minuteOffset: Number(min), hourInterval: Number(hour.slice(2)) }
  }
  if (/^\d+$/.test(min) && /^\d+$/.test(hour)) {
    const time = formatTime(Number(hour), Number(min))
    if (dom === '*' && month === '*' && dow === '*') return { ...base, frequency: 'daily', time }
    if (dom === '*' && month === '*' && dow === '1-5') return { ...base, frequency: 'weekdays', time }
    if (dom === '*' && month === '*' && /^[\d,]+$/.test(dow)) {
      return { ...base, frequency: 'specificDays', time, selectedDays: dow.split(',').map(Number) }
    }
    if (/^\d+$/.test(dom) && month === '*' && dow === '*') {
      return { ...base, frequency: 'monthly', time, monthDay: Number(dom) }
    }
  }
  return { ...base, frequency: 'customCron' }
}

export function formatNextRunZh(ts?: number | null): string {
  if (!ts) return '已暂停'
  const d = new Date(ts)
  const now = new Date()
  const hhmm = `${pad(d.getHours())}:${pad(d.getMinutes())}`
  const isToday = d.toDateString() === now.toDateString()
  const tom = new Date(now)
  tom.setDate(tom.getDate() + 1)
  const isTomorrow = d.toDateString() === tom.toDateString()
  if (isToday) return `今天 ${hhmm}`
  if (isTomorrow) return `明天 ${hhmm}`
  return `${d.getMonth() + 1}月${d.getDate()}日 ${hhmm}`
}

export function formatDurationMs(ms?: number): string {
  if (ms == null) return ''
  if (ms < 1000) return `${ms}ms`
  const s = ms / 1000
  if (s < 60) return `${s.toFixed(1)}s`
  const m = Math.floor(s / 60)
  return `${m}m${Math.round(s % 60)}s`
}
