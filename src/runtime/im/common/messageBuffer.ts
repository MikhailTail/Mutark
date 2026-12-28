/**
 * 流式 Delta 节流聚合缓冲器（MessageBuffer）
 *
 * 将高频到达的 content_delta 按平台节流间隔合并后再触发 flush，
 * 避免打爆各 IM 平台的消息编辑/卡片更新频控。
 */

export class MessageBuffer {
  private pending = ''
  private timer: ReturnType<typeof setTimeout> | null = null
  private flushChain: Promise<void> = Promise.resolve()

  constructor(
    private readonly onFlush: (delta: string) => Promise<void>,
    private readonly intervalMs = 500,
    private readonly maxPendingChars = 2_000,
  ) {}

  append(delta: string): void {
    if (!delta) return
    this.pending += delta
    if (this.pending.length >= this.maxPendingChars) {
      this.scheduleImmediateFlush()
    } else if (!this.timer) {
      this.timer = setTimeout(() => {
        this.timer = null
        this.scheduleImmediateFlush()
      }, this.intervalMs)
    }
  }

  async flush(): Promise<void> {
    if (this.timer) {
      clearTimeout(this.timer)
      this.timer = null
    }
    this.scheduleImmediateFlush()
    await this.flushChain
  }

  clear(): void {
    if (this.timer) {
      clearTimeout(this.timer)
      this.timer = null
    }
    this.pending = ''
  }

  private scheduleImmediateFlush(): void {
    const chunk = this.pending
    if (!chunk) return
    this.pending = ''
    this.flushChain = this.flushChain
      .catch(() => {})
      .then(() => this.onFlush(chunk))
      .catch(err => {
        console.warn('[ImMessageBuffer] flush failed:', err instanceof Error ? err.message : err)
      })
  }
}
