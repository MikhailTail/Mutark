/**
 * 成员间通信工具 —— 给子 agent 注入，让它能与其他成员/leader 互发消息
 *
 * 与 leader 的 SendMessage（from 固定 main）不同，这里的工具绑定调用者自身 agentId，
 * 发出的消息通过 mailbox 广播 → 画布上渲染为 from→to 的虚线动画。
 */

import { z } from 'zod'
import type { Tool } from '../tools/Tool.js'
import type { AgentOrchestrator } from './AgentOrchestrator'

export function createPeerTools(orch: AgentOrchestrator, selfId: string, selfName: string): Tool<any>[] {
  const ListPeersTool: Tool<{}> = {
    name: 'ListPeers',
    description: '列出团队所有成员（名字与 id），用于知道可以给谁发消息。',
    category: 'read',
    isReadOnly: true,
    inputSchema: z.object({}),
    async execute() {
      const peers = orch.listAgents()
      const lines = peers.map(p => `${p.name} (${p.agentId}) · ${p.status}`)
      return { content: lines.join('\n') || '（无其他成员）', isError: false }
    },
  }

  const SendPeerMessageTool: Tool<{ to: string; message: string }> = {
    name: 'SendMessage',
    description:
      '给团队其他成员或 main（leader）发送消息，用于交流信息、请求协助或汇报。to 填成员名字或 id，或 "*" 广播给全员。',
    category: 'read',
    isReadOnly: true,
    inputSchema: z.object({
      to: z.string(),
      message: z.string(),
    }),
    displayName: i => `发消息 → ${i.to}`,
    async execute(input) {
      const ok = orch.sendFromPeer(selfId, input.to, input.message)
      if (!ok) return { content: `未找到成员「${input.to}」`, isError: true }
      return { content: `已发送给 ${input.to}`, isError: false }
    },
  }

  // 子 agent 无法用 TaskUpdate，给一个"我完成了"的出口，避免为等他人回复而死循环
  const CompleteTaskTool: Tool<{}> = {
    name: 'CompleteTask',
    description:
      '完成你名下的任务后调用：把任务标记为完成并结束本轮。若需要其他成员的信息但迟迟收不到回复，不要反复催问——直接调用本工具结束，并在文本里说明还缺什么。',
    category: 'read',
    isReadOnly: true,
    inputSchema: z.object({}),
    async execute() {
      const r = orch.completeOwnTask(selfId)
      return r.taskId
        ? { content: `已将任务 #${r.taskId.slice(0, 4)} 标记为完成。请简要说明你的结论。`, isError: false }
        : { content: '你没有可标记的未完成任务。请直接给出结论。', isError: false }
    },
  }

  // 读取其他成员发给自己的消息（发送后应主动调用，而不是干等）
  const CheckMessagesTool: Tool<{}> = {
    name: 'CheckMessages',
    description:
      '读取其他成员发给你的消息（未读）。发消息询问后应调用本工具查看是否有回复；没有回复就继续推进或给出结论，不要空转。',
    category: 'read',
    isReadOnly: true,
    inputSchema: z.object({}),
    async execute() {
      const msgs = orch.readInbox(selfId)
      if (msgs.length === 0) return { content: '（暂无新消息）', isError: false }
      const text = msgs.map(m => `来自 ${m.from}: ${m.text}`).join('\n')
      return { content: text, isError: false }
    },
  }

  return [ListPeersTool, SendPeerMessageTool, CheckMessagesTool, CompleteTaskTool]
}
