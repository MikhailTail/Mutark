/**
 * 团队阶段推导 —— 参考 cc-haha agentTeamsModel 的 WorkbenchPhase
 *
 * 阶段由团队状态推导（而非显式事件）：
 *   forming    —— 还没有任何任务（正在招募/组建）
 *   running    —— 有任务但未全部完成（派活+执行+反馈进行中）
 *   completing —— 全部任务完成，但成员仍在运行（收尾中）
 *   completed  —— 全部任务完成且成员都结束（完工）
 */

import type { AgentNode, BoardTask } from '../../stores/teamStore'

export type TeamPhase = 'forming' | 'running' | 'completing' | 'completed'

export interface TeamProgress {
  completed: number
  total: number
  percent: number
}

export function getTeamProgress(
  agents: Record<string, AgentNode>,
  tasks: Record<string, BoardTask>,
): TeamProgress {
  const list = Object.values(tasks)
  if (list.length > 0) {
    const total = list.length
    const completed = list.filter(t => t.status === 'done').length
    return { completed, total, percent: Math.round((completed / total) * 100) }
  }
  // 无任务：以子 agent 完成数作为进度
  const subs = Object.values(agents).filter(a => a.agentId !== 'main')
  const total = subs.length
  const completed = subs.filter(a => a.status === 'completed').length
  return { completed, total, percent: total === 0 ? 0 : Math.round((completed / total) * 100) }
}

/** 主对话运行中的状态集合 */
const LEADER_BUSY = ['building_context', 'model_streaming', 'dispatching_tools', 'compacting', 'awaiting_permission']

/**
 * @param leaderBusy 主对话（leader）是否仍在运行（runStatus 属于运行中）。
 *   即便所有子 agent 已完成，只要 leader 还在跑（例如收尾验证），也不能算 completed。
 */
export function getTeamPhase(
  agents: Record<string, AgentNode>,
  tasks: Record<string, BoardTask>,
  leaderBusy = false,
): TeamPhase {
  const taskList = Object.values(tasks)
  const subs = Object.values(agents).filter(a => a.agentId !== 'main')
  // 没有子 agent：尚未成队
  if (subs.length === 0) return 'forming'

  const subsSettled = subs.every(a => a.status === 'completed' || a.status === 'failed' || a.status === 'killed')

  // 有任务时：以任务完成度为准
  if (taskList.length > 0) {
    const allDone = taskList.every(t => t.status === 'done')
    if (allDone) {
      // 任务全完成，但 leader 仍在跑 → 收尾中（不能算 completed）
      return subsSettled && !leaderBusy ? 'completed' : 'completing'
    }
    return 'running'
  }

  // 无任务时：以子 agent + leader 状态为准
  if (subsSettled) return leaderBusy ? 'completing' : 'completed'
  const anyRunning = subs.some(a => a.status === 'running')
  return anyRunning || leaderBusy ? 'running' : 'forming'
}

export const PHASE_LABEL: Record<TeamPhase, string> = {
  forming: '组建中',
  running: '执行中',
  completing: '收尾中',
  completed: '已完成',
}

export const PHASE_DESC: Record<TeamPhase, string> = {
  forming: '正在招募成员、拆分任务',
  running: '成员并行执行，实时反馈中',
  completing: '任务已完成，成员收尾中',
  completed: '团队任务全部完成',
}
