/**
 * Swarm 成员身份配色 —— 克制、高对比、适配浅色与深色主题
 */

const PALETTE = [
  '#5b6cf0', // indigo
  '#0e9fb5', // cyan
  '#1f9d55', // emerald
  '#8b5cf6', // violet
  '#d97706', // amber
  '#db2777', // rose
  '#2563eb', // blue
  '#0d9488', // teal
]

export function memberAccent(name: string): string {
  if (name === 'coordinator') return 'var(--accent)'
  let h = 0
  for (let i = 0; i < name.length; i++) {
    h = (h * 31 + name.charCodeAt(i)) | 0
  }
  return PALETTE[Math.abs(h) % PALETTE.length]!
}

export function memberInitial(name: string): string {
  if (name === 'coordinator') return 'C'
  return (name.trim().slice(0, 1) || '?').toUpperCase()
}

export function memberStateLabel(state: string): string {
  switch (state) {
    case 'working':
      return '工作中'
    case 'waiting':
      return '待命'
    case 'stopped':
      return '已暂停'
    case 'killed':
      return '已移除'
    default:
      return state || '待命'
  }
}

export function roleLabel(role: string): string {
  switch (role) {
    case 'coordinator':
      return '协调者'
    case 'worker':
      return '执行'
    case 'verifier':
      return '验证'
    case 'monitor':
      return '监视'
    case 'narrator':
      return '叙述'
    default:
      return role
  }
}
