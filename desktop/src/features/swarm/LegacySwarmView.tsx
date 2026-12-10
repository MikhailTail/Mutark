/**
 * LegacySwarmView —— 未启动 swarm 时的团队页（Antigravity 风格外壳）
 *
 * 保留经典同步团队的数据（main + 子 agent / 通信流 / 任务板 / 计划），
 * 但用 Swarm UI 的排版与关系图呈现，不再展示 Minecraft 画布。
 */

import { useMemo, useState } from 'react'
import { useTeamAgents, useTeamComms, useTeamTasks } from '../../stores/teamStore'
import { useActivePlans } from '../../stores/planStore'
import { AgentChatPanel } from '../teams/AgentChatPanel'
import { LegacyGraph } from './LegacyGraph'
import { useDrawerResize } from './useDrawerResize'

type Tab = 'overview' | 'members' | 'graph'

function statusLabel(status: string): string {
  if (status === 'running') return '进行中'
  if (status === 'completed') return '已完成'
  if (status === 'failed') return '失败'
  if (status === 'killed') return '已停止'
  if (status === 'pending') return '待启动'
  return status || '等待'
}

function stateClass(status: string): string {
  if (status === 'running') return 'working'
  if (status === 'failed') return 'stopped'
  if (status === 'killed') return 'killed'
  return 'waiting'
}

export function LegacySwarmView({
  onBack,
  legacy,
}: {
  onBack: () => void
  legacy: {
    leaderBusy: boolean
    selectedAgent: string | null
    onSelectAgent: (id: string | null) => void
    onSendAgent: (text: string) => void
    onStopAgent?: (agentId: string) => void
  }
}) {
  const agentsMap = useTeamAgents()
  const comms = useTeamComms()
  const tasks = useTeamTasks()
  const plans = useActivePlans()
  const [tab, setTab] = useState<Tab>('overview')
  const [selected, setSelected] = useState<string | null>(null)
  const { width: drawerWidth, onResizeStart } = useDrawerResize()

  const agents = useMemo(() => Object.values(agentsMap), [agentsMap])
  const main = agents.find(a => a.agentId === 'main')
  const members = agents.filter(a => a.agentId !== 'main')
  const taskList = Object.values(tasks)
  const plan = Object.values(plans)[0]
  const teamName =
    plan?.teamName ||
    agents.find(a => a.teamName)?.teamName ||
    '团队'
  const running = members.filter(a => a.status === 'running').length
  const doneTasks = taskList.filter(t => t.status === 'done').length
  const lastComms = useMemo(() => comms.slice(-8).reverse(), [comms])

  const rows = [main, ...members].filter(Boolean)

  return (
    <div className="swarm-page">
      <header className="swarm-header">
        <button className="swarm-back" onClick={onBack} title="返回对话 (Esc)">
          ← 对话
        </button>
        <div className="swarm-title-wrap">
          <span className="swarm-title">{teamName}</span>
          <span className="swarm-live" title="实时">● live</span>
        </div>
        <div className="swarm-meta">
          <span>进行中 {running}</span>
          <span>成员 {members.length}</span>
          {taskList.length > 0 && <span>任务 {doneTasks}/{taskList.length}</span>}
          {plan && <span className="swarm-meta-dim">计划 rev {plan.revision}</span>}
        </div>
      </header>

      <nav className="swarm-tabs" role="tablist">
        {(
          [
            ['overview', '概览'],
            ['members', '成员'],
            ['graph', '关系图'],
          ] as Array<[Tab, string]>
        ).map(([key, label]) => (
          <button
            key={key}
            role="tab"
            aria-selected={tab === key}
            className={`swarm-tab ${tab === key ? 'active' : ''}`}
            onClick={() => setTab(key)}
          >
            {label}
            {key === 'members' && members.length > 0 && <span className="swarm-badge dim">{members.length}</span>}
          </button>
        ))}
      </nav>

      <div className="swarm-body">
        {tab === 'overview' && (
          <div className="swarm-overview">
            <section className="swarm-goal">
              <div className="swarm-goal-main">
                <h2>经典团队</h2>
                <p>当前是同步团队（leader 派发子 agent）：任务泳道、成员对话与通信关系都保留在这套视图里。</p>
              </div>
            </section>

            <section className="swarm-threads">
              <div className="swarm-thread">
                <div className="swarm-thread-head">
                  <span className="swarm-thread-title">团队概览</span>
                </div>
                <div className="swarm-ws-list">
                  <div className="swarm-ws active">
                    <div className="swarm-ws-head">
                      <span className="swarm-ws-title">成员</span>
                      <span className="swarm-ws-state">{members.length} 个</span>
                    </div>
                    <p className="swarm-ws-note">
                      {members.length === 0
                        ? '尚未派发成员。'
                        : members.map(m => `@${m.name}`).join('  ')}
                    </p>
                  </div>
                  <div className={`swarm-ws ${taskList.length > 0 ? 'active' : ''}`}>
                    <div className="swarm-ws-head">
                      <span className="swarm-ws-title">任务</span>
                      <span className="swarm-ws-state">{doneTasks}/{taskList.length} 完成</span>
                    </div>
                    <p className="swarm-ws-note">
                      {taskList.length === 0
                        ? '暂无任务。'
                        : taskList.slice(0, 8).map(t => `${t.subject}（${t.status}）`).join('；')}
                    </p>
                  </div>
                  {plan && (
                    <div className="swarm-ws active">
                      <div className="swarm-ws-head">
                        <span className="swarm-ws-title">团队计划「{plan.teamName}」</span>
                        <span className="swarm-ws-state">
                          {plan.state === 'approved' ? '已批准' : plan.state}
                        </span>
                      </div>
                      <p className="swarm-ws-note">
                        {plan.members.map(m => m.name).join('、')} · {plan.tasks.length} 个任务
                      </p>
                    </div>
                  )}
                </div>
              </div>

              <div className="swarm-thread">
                <div className="swarm-thread-head">
                  <span className="swarm-thread-title">最近通信</span>
                  <span className="swarm-thread-now">{comms.length} 条</span>
                </div>
                <div className="swarm-ws-list">
                  {lastComms.length === 0 && <p className="swarm-hint">暂无通信记录。</p>}
                  {lastComms.map(c => (
                    <div key={c.messageId} className="swarm-ws">
                      <div className="swarm-ws-head">
                        <span className="swarm-ws-title">
                          {(c.from === 'main' ? 'main' : agentsMap[c.from]?.name ?? c.from)} →{' '}
                          {c.to === '*' ? 'all' : c.to === 'main' ? 'main' : agentsMap[c.to]?.name ?? c.to}
                        </span>
                        <span className="swarm-ws-state">{c.type}</span>
                      </div>
                      <p className="swarm-ws-note">{c.summary}</p>
                    </div>
                  ))}
                </div>
              </div>
            </section>
          </div>
        )}

        {tab === 'members' && (
          <div className="swarm-members-wrap">
            <div className="swarm-members">
              {rows.length === 0 && <p className="swarm-hint">还没有成员。</p>}
              {rows.map(a => (
                <button
                  key={a!.agentId}
                  className={`swarm-member-row ${stateClass(a!.status)} ${selected === a!.agentId ? 'selected' : ''}`}
                  onClick={() => {
                    // 同步通知外层 App：agent_reply 用的是 App 的 selectedAgent，
                    // 之前只更新本地 selected，导致发送到 null、消息丢失（看起来像“输入不了”）。
                    const next = selected === a!.agentId ? null : a!.agentId
                    setSelected(next)
                    legacy.onSelectAgent(next)
                  }}
                >
                  <span className={`swarm-dot ${stateClass(a!.status)}`} />
                  <div className="swarm-member-main">
                    <div className="swarm-member-line">
                      <span className="swarm-member-name">{a!.agentId === 'main' ? 'main（协调者）' : `@${a!.name}`}</span>
                      <span className="swarm-chip role">{a!.agentId === 'main' ? 'leader' : a!.agentType}</span>
                      {a!.worktree && <span className="swarm-chip">worktree</span>}
                    </div>
                    <div className="swarm-member-line dim">
                      <span>{statusLabel(a!.status)}</span>
                      {a!.role && <span>{a!.role}</span>}
                    </div>
                  </div>
                </button>
              ))}
            </div>
            {selected && (
              <>
                <div
                  className="swarm-drawer-resizer"
                  onMouseDown={onResizeStart}
                  title="拖动调整宽度（向左拉可加宽对话区）"
                />
                <aside className="swarm-member-drawer" style={{ ["--drawer-w" as string]: `${drawerWidth}px` }}>
                  <AgentChatPanel
                    agentId={selected}
                    onSend={text => legacy.onSendAgent(text)}
                    onClose={() => {
                      setSelected(null)
                      legacy.onSelectAgent(null)
                    }}
                    onStop={legacy.onStopAgent}
                  />
                </aside>
              </>
            )}
          </div>
        )}

        {tab === 'graph' && (
          <LegacyGraph
            agents={agents}
            comms={comms}
            onSelectAgent={id => {
              setTab('members')
              setSelected(id)
            }}
          />
        )}
      </div>
    </div>
  )
}
