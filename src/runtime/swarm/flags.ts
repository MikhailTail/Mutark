/**
 * Swarm feature flag
 *
 * P0-P5 开发期间默认关闭；P6 对齐完成后默认开启。
 * 回滚方式：MUTARK_SWARM=0 即完全回到 legacy 行为。
 */
export function swarmEnabled(): boolean {
  const v = process.env.MUTARK_SWARM
  if (v === undefined || v === '') return true // P6：默认开启；MUTARK_SWARM=0 可回滚
  return v !== '0' && v.toLowerCase() !== 'false' && v.toLowerCase() !== 'off'
}
