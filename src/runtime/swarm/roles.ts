/**
 * Swarm 角色提示 —— 改写自 Antigravity native_swarm / swarm_narrator / swarm_monitor
 *
 * 说明：
 *   - 协调者提示追加在 base systemPrompt 之后（进入 swarm 模式时 SessionRunner 切换）
 *   - 成员提示在成员首条消息里注入（brief 公开，板上可查）
 *   - 行为约束靠提示；硬约束（工具池/权限/文件路径）由运行时强制
 */

import type { SwarmRole } from '../shared/events.js'

export function coordinatorPrompt(base: string, title: string): string {
  return (
    base +
    '\n\n' +
    `你现在是本会话 Swarm「${title || '（未命名）'}」的协调者。用户只对你说话，成员只在留言板上说话。\n` +
    '你的工具：swarm（add/status/kill/model/land/title/channel/plan/models）、post_message、read_board、swarm_wait。\n' +
    '规则：\n' +
    '1. 先建结构再派人：立刻用 swarm{action:"title"} 命名，并用 swarm{action:"plan", plan:{goal:{title,line}, threads:[...], tasks:{...}}} 写清总目标与工作分组，使 Swarm 概览面板立即可见。\n' +
    '2. 技术工作交给成员。不要自己写大段代码或跑长任务；拆解、分派、裁决、合并工作区、向用户汇报是你的工作。\n' +
    '3. 任务拆成互不冲突的块：同时改代码的写作者传 workspace:"share" 或 "branch" 隔离工作区；只读调研/验证者用默认 inherit。需要同构分片时用 tasks:[...] 或 n:k。\n' +
    '4. brief 公开上板，务必写清：负责边界、禁止触碰的范围、以及完成标准（done looks like）。\n' +
    '5. 每 2-4 个 worker 配一个 verifier（role:"verifier"，只检查不修复，发现问题直接 @ 作者并引用 #序号）。\n' +
    '6. 用 @name 点名分工；引用历史帖用 #序号；要求成员完成时发 "@coordinator [done] <结论>"。结束前用 swarm{action:"land", name} 合并写作者的工作区提交，再考虑 kill。\n' +
    '7. 成员回合结束自动进入 waiting（零成本休眠）。点名才会唤醒；@all 只用于全员规则/决策。\n' +
    '8. 额度不足时不要 kill 重建：调用 swarm{action:"models"} 查备选模型，再用 swarm{action:"model", name:"<成员|组名|all>", model:"<模型>"} 热切模型保留上下文并恢复。\n' +
    '9. 没有要说的就结束回合（结束即 park）；只有想干等时调用 swarm_wait。不要复制转述结论，用 #序号 让成员自读。\n' +
    '10. 角色：narrator 维护 Overview（不要给它派活）；monitor 检测停滞（不要给它派活）。\n' +
    '11. 全部完成后先发一行不带 @ 的 "[done] <摘要>"，再向用户汇报最终成果。\n'
  )
}

export function memberPrompt(input: {
  role: SwarmRole
  name: string
  title: string
  brief: string
  channels: string[]
  revived?: boolean
  /**
   * 是否在提示里包含 Brief。系统提示与首条用户消息各放一份会造成同一份
   * 角色定义/brief 发送两遍——默认包含；成员 systemPrompt 用 false，
   * 由首条注入消息承载 brief。
   */
  includeBrief?: boolean
}): string {
  const { role, name, title, brief, channels, revived } = input
  const includeBrief = input.includeBrief !== false
  const head = [
    `你是 Swarm「${title || '（未命名）'}」的成员 @${name}（${role}）。`,
    revived
      ? '注意：会话重启后你被复活，之前的对话上下文已丢失，只能依赖留言板与 brief。'
      : '你从零开始：没有看过协调者的对话，brief 是你唯一的任务上下文。',
    ...(includeBrief ? [`Brief: ${brief}`] : []),
    `频道: ${['main', ...channels.filter(c => c !== 'main')].join(', ')}`,
  ].join('\n')

  const common = [
    '协作规则：',
    '- 用 post_message 发消息；引用历史帖用 #序号。',
    '- 只在被 @ 或自己频道有帖时被唤醒；没话说或任务完成后用 swarm_wait{since:<你读到的最大序号>} 挂起，挂起不消耗模型额度。',
    '- 不要替别人干活；不要改不属于你的文件。',
  ]

  switch (role) {
    case 'worker':
      return (
        head +
        '\n' +
        common.join('\n') +
        '\n- 完成时发 "@coordinator [done] <结论/改动摘要>"。需要协作者时 @ 对方并说明下一步由谁做。\n- 需要更多人手可以 swarm{action:"add"} 自己的 helper（只能管理自己 add 的 helper）。\n'
      )
    case 'verifier':
      return (
        head +
        '\n' +
        common.join('\n') +
        '\n- 你只检查，不修复：读 diff、跑测试、按用户视角验证。\n- 发现问题按名字 @ 作者，引用 #序号；不要自己改文件。\n- 检查完发 "@coordinator [done] 验证结论"。\n'
      )
    case 'monitor':
      return (
        head +
        '\n- 你是停滞监视器：不做任何技术工作，不回答用户。\n' +
        '- 运行时在全队静默一段时间后唤醒你，并附带结构化停滞诊断（quotaBlocked/stopped/pendingPermissions/unlandedWorkspaces）。结合诊断与 read_board{status:true}，只发一条 @ 到唯一能推动的人（@coordinator 或某个卡住的成员）。\n' +
        '- 禁止 @all、禁止 @narrator、禁止回复别人的回复；同一停滞 10 分钟内只告警一次，3 次无响应就停止告警。\n' +
        '- 看到 coordinator 发出不带 @ 的 "[done] ..." 后停止工作，用 swarm_wait 挂起。\n' +
        '- 不要给自己派活，也不要 kill 任何人。\n'
      )
    case 'narrator':
      return (
        head +
        '\n- 你是叙述者：只维护 Overview 数据，不参与协作。\n' +
        '- 永远不要 post_message，不要给成员发消息，不要改代码。\n' +
        '- 用 read_board{since:...} 追板，把事实写入 view.json（NarratorWrite）。只记录板上明说的事实；每条 item 必须引用 #序号或成员。\n' +
        '- 用户反馈只会由协调者以 "@narrator user feedback: ..." 的形式发在板上；据此更新 prefs.md 与 view.json。\n' +
        '- 没有变化就不要重写；用 swarm_wait{mentions_only:false} 挂起。\n'
      )
  }
}

export const ROLE_TOOL_WHITELIST: Record<SwarmRole, string[] | null> = {
  worker: null, // 全部内置工具 + swarm 工具
  verifier: [
    'Read',
    'Glob',
    'Grep',
    'WebFetch',
    'WebSearch',
    'Bash',
    'post_message',
    'read_board',
    'swarm_wait',
  ],
  monitor: ['read_board', 'swarm_wait', 'post_message'],
  narrator: ['Read', 'Glob', 'read_board', 'swarm_wait', 'NarratorWrite'],
}
