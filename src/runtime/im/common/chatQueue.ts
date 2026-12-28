/**
 * 每聊天窗口（chatId）串行 FIFO 执行队列，防止同窗口并发消息乱序或竞态
 */

export class ChatQueue {
  private readonly chains = new Map<string, Promise<void>>()

  enqueue(chatId: string, task: () => Promise<void>): Promise<void> {
    const prev = this.chains.get(chatId) ?? Promise.resolve()
    const next = prev
      .catch(() => {})
      .then(task)
      .finally(() => {
        if (this.chains.get(chatId) === next) {
          this.chains.delete(chatId)
        }
      })
    this.chains.set(chatId, next)
    return next
  }
}
