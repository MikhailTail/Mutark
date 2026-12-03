/**
 * 团队阶段横幅 —— 顶部显示当前阶段 + 任务进度条
 *
 * 阶段切换时有入场动画；进入 completed 时播放完成庆祝（横幅变绿 + 对勾弹入）。
 */

import { useEffect, useRef, useState } from 'react'
import { getTeamPhase, getTeamProgress, PHASE_LABEL, PHASE_DESC, type TeamPhase } from './teamPhase'
import { useTeamAgents, useTeamTasks } from '../../stores/teamStore'
import { useSessionStore } from '../../stores/sessionStore'

const LEADER_BUSY = ['building_context', 'model_streaming', 'dispatching_tools', 'compacting', 'awaiting_permission']

const PHASE_COLOR: Record<TeamPhase, string> = {
  forming: '#6366f1',
  running: '#2563eb',
  completing: '#d97706',
  completed: '#16a34a',
}

export function TeamPhaseBanner() {
  const agents = useTeamAgents()
  const tasks = useTeamTasks()
  // 当前激活会话的运行状态：leader 仍在跑时不能算 completed
  const activeId = useSessionStore(s => s.activeId)
  const runStatus = useSessionStore(s => (s.activeId ? s.buckets[s.activeId]?.runStatus : undefined))
  const leaderBusy = !!runStatus && LEADER_BUSY.includes(runStatus)
  const phase = getTeamPhase(agents, tasks, leaderBusy)
  const progress = getTeamProgress(agents, tasks)

  // 阶段切换 → 触发一次入场动画
  const [animKey, setAnimKey] = useState(0)
  const prevPhase = useRef<TeamPhase | null>(null)
  const [justCompleted, setJustCompleted] = useState(false)

  useEffect(() => {
    if (prevPhase.current !== null && prevPhase.current !== phase) {
      setAnimKey(k => k + 1)
      if (phase === 'completed') {
        setJustCompleted(true)
        const t = setTimeout(() => setJustCompleted(false), 2600)
        return () => clearTimeout(t)
      }
    }
    prevPhase.current = phase
  }, [phase])

  // 没有子 agent 时不上显示横幅（避免空态噪��）
  const hasSubs = Object.values(agents).some(a => a.agentId !== 'main')
  if (!hasSubs) return null

  const color = PHASE_COLOR[phase]

  return (
    <div className={`team-phase-banner ${phase} ${justCompleted ? 'celebrate' : ''}`} key={animKey}>
      <div className="tpb-left">
        <span className="tpb-badge" style={{ background: color }}>
          {phase === 'completed' ? '✓ ' : ''}
          {PHASE_LABEL[phase]}
        </span>
        <span className="tpb-desc">{PHASE_DESC[phase]}</span>
      </div>
      <div className="tpb-right">
        <div className="tpb-progress">
          <div className="tpb-progress-fill" style={{ width: `${progress.percent}%`, background: color }} />
        </div>
        <span className="tpb-count">
          {progress.completed}/{progress.total || 0}
        </span>
      </div>
      {justCompleted && <div className="tpb-confetti" aria-hidden />}
    </div>
  )
}
