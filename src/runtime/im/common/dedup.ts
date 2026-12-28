/**
 * 入站消息幂等去重器（带 TTL 与 pendingInboundKeys 保护）
 *
 * 只有在消息真正成功送达后才永久记录到已处理集；
 * 若中途投递失败则释放 key，允许 IM 平台重试。
 */

export class MessageDedup {
  private readonly seen = new Map<string, number>()
  private readonly inFlight = new Set<string>()

  constructor(
    private readonly ttlMs = 10 * 60_000,
    private readonly maxSize = 2_000,
  ) {}

  /** 尝试抢占处理权；已处理或处理中返回 false */
  tryAcquire(key: string): boolean {
    this.gc()
    if (this.seen.has(key) || this.inFlight.has(key)) return false
    this.inFlight.add(key)
    return true
  }

  /** 投递成功后固化去重键 */
  commit(key: string): void {
    this.inFlight.delete(key)
    this.seen.set(key, Date.now())
    if (this.seen.size > this.maxSize) {
      const oldest = this.seen.keys().next().value
      if (oldest) this.seen.delete(oldest)
    }
  }

  /** 投递失败时释放键，允许重投 */
  release(key: string): void {
    this.inFlight.delete(key)
  }

  private gc(): void {
    const cutoff = Date.now() - this.ttlMs
    for (const [k, ts] of this.seen) {
      if (ts < cutoff) this.seen.delete(k)
    }
  }
}
