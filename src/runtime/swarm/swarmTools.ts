/**
 * Swarm 工具 —— 协调者与成员共用
 *
 *   swarm        : add/title/status/models/model/kill/channel/plan
 *   post_message : 在共享留言板发帖
 *   read_board   : 增量读板 / 按序号读 / roster 状态
 *   swarm_wait   : 无新帖时 park（terminal，不消耗模型额度）
 *
 * 权限硬约束在 SwarmManager 内按 caller 身份校验；本文件只做 schema 与格式化。
 */

import { z } from 'zod'
import type { Tool } from '../tools/Tool.js'
import { decidePermission } from '../permissions/mode.js'
import type { BoardRecord } from './board.js'
import type { SwarmMemberPayload, SwarmRole } from '../shared/events.js'
import type { CallerIdentity, SwarmManager } from './SwarmManager.js'

function formatPosts(records: BoardRecord[]): string {
  if (records.length === 0) return '（没有消息）'
  return records
    .map(r => {
      const channel = r.channel && r.channel !== 'main' ? ` #${r.channel}` : ''
      return `#${r.seq} [${r.agent}]${channel} ${r.text}`
    })
    .join('\n')
}

function formatRoster(members: SwarmMemberPayload[]): string {
  return members
    .map(m => {
      const since = m.waitSince !== null ? ` since=#${m.waitSince}` : ''
      const unread = m.unread > 0 ? ` unread=${m.unread}` : ''
      const model = m.role === 'coordinator' ? '' : ` model=${m.model}`
      const quota = m.quotaBlocked ? ' quota-blocked' : ''
      return `${m.name}(${m.role}) ${m.state}${since}${unread}${model}${quota}`
    })
    .join('\n')
}

function identity(caller: CallerIdentity): CallerIdentity {
  return caller
}

const SwarmActionSchema = z.object({
  action: z.enum(['add', 'title', 'status', 'models', 'model', 'kill', 'channel', 'plan', 'land']),
  name: z.string().optional(),
  brief: z.string().optional(),
  tasks: z.array(z.string()).min(1).max(16).optional(),
  n: z.number().int().min(1).max(16).optional(),
  model: z.string().optional(),
  all: z.boolean().optional(),
  workspace: z.enum(['inherit', 'share', 'branch']).optional(),
  fork: z.string().optional(),
  title: z.string().optional(),
  op: z.enum(['create', 'archive', 'subscribe', 'unsubscribe', 'list']).optional(),
  channel: z.string().optional(),
  topic: z.string().optional(),
  plan: z.unknown().optional(),
  channels: z.array(z.string()).optional(),
  role: z.enum(['worker', 'verifier', 'monitor', 'narrator']).optional(),
  force: z.boolean().optional(),
  maxTurns: z.number().int().min(1).optional(),
})

type SwarmActionInput = z.infer<typeof SwarmActionSchema>

export function createSwarmTool(manager: SwarmManager, caller: CallerIdentity): Tool<SwarmActionInput> {
  return {
    name: 'swarm',
    description:
      '管理 swarm（仅在用户 /swarm 启动后使用）。action：add（派成员，brief 公开上板）、title、status、models、model（热切模型）、kill（永久）、channel（频道 create/archive/subscribe/unsubscribe/list）、plan（写 Overview 计划）。成员只能 add/kill/model 自己的 helper。',
    category: 'read',
    isReadOnly: true,
    isFence: true,
    inputSchema: SwarmActionSchema,
    displayName: i => `swarm: ${i.action}${i.name ? ` @${i.name}` : ''}`,
    async execute(input, ctx) {
      const me = identity(caller)
      // 含磁盘/git 写副作用的 action（land / 创建 share|branch worktree / 删除工作区或 force kill）
      // 不能借 isReadOnly:true 绕过权限模式，必须按当前 permissionMode 动态裁定与审批。
      const mutatesDiskOrGit =
        input.action === 'land' ||
        (input.action === 'add' && (input.workspace === 'share' || input.workspace === 'branch')) ||
        (input.action === 'kill' &&
          (input.force === true ||
            (typeof input.name === 'string' &&
              (() => {
                const wsMode = manager.getMemberWorkspaceMode(input.name)
                return wsMode === 'share' || wsMode === 'branch'
              })())))
      if (mutatesDiskOrGit) {
        const mode = ctx.permissionMode ?? manager.getPermissionMode()
        const decision = decidePermission(mode, {
          name: `swarm:${input.action}`,
          isReadOnly: false,
          category: 'shell',
        })
        if (decision.kind === 'deny') {
          return { content: decision.reason, isError: true }
        }
        if (decision.kind === 'ask') {
          if (!ctx.requestPermission) {
            return { content: `swarm ${input.action} 会修改仓库或工作区，需要用户审批`, isError: true }
          }
          const resp = await ctx.requestPermission({
            toolName: 'swarm',
            toolUseId: ctx.toolUseId,
            displayName: `swarm: ${input.action}${input.name ? ` @${input.name}` : ''}`,
            input: input as unknown as Record<string, unknown>,
            agentId: me.role === 'coordinator' ? 'main' : `swarm:${me.name}`,
          })
          if (!resp.allowed) {
            return { content: resp.denyMessage || `用户拒绝了 swarm ${input.action} 操作`, isError: true }
          }
        }
      }
      try {
        switch (input.action) {
          case 'add': {
            if (!input.name || !input.brief) return { content: 'add 需要 name 与 brief', isError: true }
            const res = await manager.add(
              {
                name: input.name,
                brief: input.brief,
                role: input.role,
                model: input.model,
                n: input.n,
                tasks: input.tasks,
                workspace: input.workspace,
                fork: input.fork,
                channels: input.channels,
                title: input.title,
                maxTurns: input.maxTurns,
              },
              me,
            )
            return {
              content: `已加入 ${res.names.map(n => '@' + n).join(', ')}（board head=#${res.headSeq}）。brief 已上板；成员会在后台开始首回合。`,
              isError: false,
            }
          }
          case 'title': {
            if (!input.title) return { content: 'title 需要 title', isError: true }
            const r = await manager.setTitle(input.title, me)
            return { content: r.ok ? `标题已改为「${input.title}」` : r.reason ?? '失败', isError: !r.ok }
          }
          case 'status': {
            return { content: formatRoster(manager.members()), isError: false }
          }
          case 'models': {
            const all = input.all ?? false
            const models = await manager.listModels(all)
            const hint = all
              ? '（完整模型目录；quota 失败后请用 action:model 切换）'
              : '（默认返回预设/已配置模型，传 all:true 查看完整目录；quota 失败后请用 action:model 切换）'
            return {
              content: models.join('\n') + '\n' + hint,
              isError: false,
            }
          }
          case 'model': {
            const target = input.name ?? (me.role === 'coordinator' ? 'coordinator' : me.name)
            if (!input.model) return { content: 'model 需要 model 名称', isError: true }
            const r = await manager.setModel(target, input.model, me)
            const who = r.switched?.length ? r.switched.map(n => `@${n}`).join(', ') : `@${target}`
            return {
              content: r.ok ? `${who} 已切换到 ${input.model}（下一回合生效，因额度暂停的成员已自动唤醒）` : r.reason ?? '失败',
              isError: !r.ok,
            }
          }
          case 'kill': {
            if (!input.name) return { content: 'kill 需要 name', isError: true }
            const r = await manager.kill(input.name, me, input.force ?? false)
            return { content: r.ok ? `已 kill @${input.name}（永久）` : r.reason ?? '失败', isError: !r.ok }
          }
          case 'land': {
            if (!input.name) return { content: 'land 需要 name', isError: true }
            const r = await manager.land(input.name, me)
            return {
              content: r.ok ? `已 land @${input.name}（${r.sha?.slice(0, 12)}）` : r.reason ?? '失败',
              isError: !r.ok,
            }
          }
          case 'channel': {
            if (!input.op) return { content: 'channel 需要 op', isError: true }
            const res = await manager.channelOp(
              { op: input.op, channel: input.channel, topic: input.topic, name: input.name },
              me,
            )
            return { content: JSON.stringify(res), isError: false }
          }
          case 'plan': {
            if (input.plan === undefined) return { content: 'plan 需要 plan 对象', isError: true }
            await manager.writePlan(input.plan, me)
            return { content: 'plan.json 已写入', isError: false }
          }
        }
      } catch (err) {
        return { content: (err as Error).message, isError: true }
      }
    },
  }
}

const PostMessageSchema = z.object({
  text: z.string().min(1),
  channel: z.string().optional(),
})

export function createPostMessageTool(
  manager: SwarmManager,
  caller: CallerIdentity,
): Tool<z.infer<typeof PostMessageSchema>> {
  return {
    name: 'post_message',
    description:
      '在 swarm 共享留言板上发帖（所有成员可读）。用 @name 点名唤醒某人；引用历史帖用 #序号。',
    category: 'read',
    isReadOnly: true,
    isFence: true,
    inputSchema: PostMessageSchema,
    displayName: i => `post_message (#${i.channel ?? 'main'})`,
    async execute(input) {
      try {
        const rec = await manager.post(caller.name, input.text, input.channel)
        return {
          content: `已发帖 #${rec.seq}（board head=#${rec.seq}）`,
          isError: false,
        }
      } catch (err) {
        return { content: (err as Error).message, isError: true }
      }
    },
  }
}

const ReadBoardSchema = z.object({
  channel: z.string().optional(),
  limit: z.number().int().min(1).max(200).optional(),
  seqs: z.array(z.number().int().positive()).optional(),
  since: z.number().int().min(0).optional(),
  status: z.boolean().optional(),
  q: z.string().optional(),
  member: z.string().optional(),
})

export function createReadBoardTool(
  manager: SwarmManager,
  caller: CallerIdentity,
): Tool<z.infer<typeof ReadBoardSchema>> {
  return {
    name: 'read_board',
    description:
      '读共享留言板（oldest first）。since 传你见过的最大序号做增量；seqs 精确读某些帖；status=true 返回花名册状态。频道：省略=你的可见视图，main=主频道，* = 全部。',
    category: 'read',
    isReadOnly: true,
    inputSchema: ReadBoardSchema,
    displayName: () => 'read_board',
    async execute(input) {
      try {
        const res = manager.readBoard(caller.name, {
          since: input.since,
          limit: input.limit ?? 20,
          channel: input.channel,
          seqs: input.seqs,
          status: input.status,
          q: input.q,
          member: input.member,
        })
        if (input.status) return { content: formatRoster(res as SwarmMemberPayload[]), isError: false }
        return { content: formatPosts(res as BoardRecord[]), isError: false }
      } catch (err) {
        return { content: (err as Error).message, isError: true }
      }
    },
  }
}

const SwarmWaitSchema = z.object({
  since: z.number().int().min(0),
  mentions_only: z.boolean().optional(),
})

export function createSwarmWaitTool(
  manager: SwarmManager,
  caller: CallerIdentity,
): Tool<z.infer<typeof SwarmWaitSchema>> {
  return {
    name: 'swarm_wait',
    description:
      '挂起等待板事件：since 传你读到的最大序号。无新帖时直接 park 结束本回合（不消耗模型额度），被 @ 或匹配帖唤醒；有新帖时返回消息。mentions_only 默认 true。',
    category: 'read',
    isReadOnly: true,
    isFence: true,
    isTerminal: true,
    inputSchema: SwarmWaitSchema,
    displayName: () => 'swarm_wait',
    async execute(input) {
      try {
        const res = await manager.wait(caller.name, {
          since: input.since,
          mentionsOnly: input.mentions_only ?? true,
        })
        if (res.terminal) {
          return {
            content: `PARKED: 已挂起等待（since=#${res.terminal.since}）。有匹配帖时会自动唤醒你。`,
            isError: false,
            terminal: { kind: 'wait', since: res.terminal.since },
          }
        }
        return {
          content: `新消息到达（read_board 前先看这里）：\n${formatPosts(res.posts)}`,
          isError: false,
        }
      } catch (err) {
        return { content: (err as Error).message, isError: true }
      }
    },
  }
}

const NarratorWriteSchema = z.object({
  target: z.enum(['view', 'html', 'prefs']),
  content: z.string(),
})

export function createNarratorWriteTool(
  manager: SwarmManager,
  name: string,
): Tool<z.infer<typeof NarratorWriteSchema>> {
  return {
    name: 'NarratorWrite',
    description:
      '叙述者专用：写入 Overview 文件。target=view（view.json，校验闭枚举/64KB/引用/file 路径）、html（≤48KB 自定义页）、prefs（偏好 md）。不合法会被拒绝并保留上一版。',
    // 受控路径内的写入：不弹用户审批（叙述者在后台运行，且路径/契约由运行时强制）
    category: 'read',
    isReadOnly: true,
    isFence: true,
    inputSchema: NarratorWriteSchema,
    displayName: i => `NarratorWrite ${i.target}`,
    async execute(input) {
      try {
        const res = await manager.writeNarratorFile(name, input.target, input.content, { name, role: 'narrator' })
        return { content: `已写入 ${input.target}: ${JSON.stringify(res)}`, isError: false }
      } catch (err) {
        return { content: (err as Error).message, isError: true }
      }
    },
  }
}

export function createSwarmCoordinatorTools(manager: SwarmManager): Tool<any>[] {
  const caller: CallerIdentity = { name: 'coordinator', role: 'coordinator' }
  return [
    createSwarmTool(manager, caller),
    createPostMessageTool(manager, caller),
    createReadBoardTool(manager, caller),
    createSwarmWaitTool(manager, caller),
  ]
}

export function createSwarmMemberTools(
  manager: SwarmManager,
  name: string,
  role: SwarmRole,
): Tool<any>[] {
  const caller: CallerIdentity = { name, role }
  const tools: Tool<any>[] = [
    createPostMessageTool(manager, caller),
    createReadBoardTool(manager, caller),
    createSwarmWaitTool(manager, caller),
  ]
  if (role === 'worker') tools.push(createSwarmTool(manager, caller))
  if (role === 'narrator') tools.push(createNarratorWriteTool(manager, name))
  return tools
}
