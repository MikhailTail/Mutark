/**
 * SubagentGroup —— 对话区原生并行子代理实时卡片（Antigravity 风格）
 *
 * 特点：
 * - 即使 agent_spawned 尚未回传（例如正在等待权限或创建 worktree），也立即以结构化卡片渲染「准备中」态，
 *   不再退化为裸 ToolCallRow。
 * - 实时展示阶段胶囊（准备中 / 思考中 / 生成中 / 执行工具 / 等待审批 / 已完成 / 失败 / 已停止）、
 *   单行实时遥测 Ticker（在途工具、命令实时预览、思考字数或流式片段）、进度条与耗时计时。
 * - 支持行内一键停止与点击打开右侧非阻塞实时抽屉（SubagentDrawer）。
 */

import { useId, useMemo, useState } from 'react'
import { IconChevron } from '../../components/icons'
import { useSessionStore, type ChatItem } from '../../stores/sessionStore'
import {
  agentChatItems,
  agentRunForItem,
  useActiveTeamBucket,
  type AgentLiveState,
  type AgentRun,
} from '../../stores/teamStore'
import { activityTiming, formatDuration } from './activityGroupModel'
import { ElapsedTime } from './ToolCallRow'
import { MarkdownContent } from './MarkdownContent'
import {
  formatAgentPhase,
  formatToolStep,
  SUBAGENT_STATE_LABELS,
  summarizeAgentLive,
  type SubagentDisplayState,
} from './subagentPresentation'
import './subagentGroup.css'

function stateOf(item: ChatItem, run: AgentRun | undefined, live: boolean): SubagentDisplayState {
  if (!run) {
    if (item.result?.cancelled || item.result?.outcome === 'cancelled') return 'killed'
    if (item.result?.isError) return 'failed'
    if (item.result) return 'completed'
    return live ? 'preparing' : 'unknown'
  }
  const { status } = run.agent
  // 即使子代理失败或被停止，Agent 工具也可能正常返回文本。
  if (status === 'failed' || status === 'killed') return status
  if (item.result?.cancelled || item.result?.outcome === 'cancelled') return 'killed'
  if (item.result?.isError) return 'failed'
  if (item.result || status === 'completed') return 'completed'
  if (status === 'pending') return live ? 'preparing' : 'unknown'
  return live ? 'running' : 'unknown'
}

interface SubagentRowData {
  item: ChatItem
  run?: AgentRun
  liveState?: AgentLiveState
  state: SubagentDisplayState
  title: string
  agentName: string
  agentType: string
  readOnly: boolean
  worktree?: string
  color?: string
}

function buildRow(item: ChatItem, run: AgentRun | undefined, liveByAgent: Record<string, AgentLiveState>, live: boolean): SubagentRowData {
  const input = item.input ?? {}
  const state = stateOf(item, run, live)
  const agentName = run?.agent.name || (typeof input.name === 'string' && input.name.trim()) || 'subagent'
  const title = (typeof input.description === 'string' && input.description.trim()) || agentName
  const agentType =
    run?.agent.agentType ||
    (typeof input.subagent_type === 'string' && input.subagent_type.trim()) ||
    'general-purpose'
  const readOnly = input.readOnly === true || input.read_only === true || agentType === 'Explore' || agentType === 'Plan'
  const liveState = run && (state === 'running' || state === 'preparing') ? liveByAgent[run.agent.agentId] : undefined
  return {
    item,
    run,
    liveState,
    state,
    title,
    agentName,
    agentType,
    readOnly,
    worktree: run?.agent.worktree,
    color: run?.agent.color,
  }
}

function SubagentRow({
  row,
  pin,
  selected,
  onInspectAgent,
  onStopAgent,
}: {
  row: SubagentRowData
  pin: () => void
  selected: boolean
  onInspectAgent?: (agentId: string) => void
  onStopAgent?: (agentId: string) => void
}) {
  const { item, run, liveState, state, title, agentName, agentType, readOnly, worktree, color } = row
  const [open, setOpen] = useState(false)
  const detailsId = useId()
  const timing = activityTiming([item])
  const agentId = run?.agent.agentId
  const calls = useMemo(
    () => (run ? agentChatItems(run.messages, liveState).filter(m => m.kind === 'tool_call') : []),
    [run, liveState],
  )
  const failed = state === 'failed' || state === 'killed'
  const active = state === 'running' || state === 'preparing'
  const phaseLabel = formatAgentPhase(state, liveState)
  const detailReason = failed ? run?.agent.detail || item.result?.content || SUBAGENT_STATE_LABELS[state] : undefined
  const ticker = useMemo(
    () =>
      run
        ? summarizeAgentLive(run.messages, liveState, state, detailReason)
        : state === 'preparing'
          ? { text: '正在初始化子代理工作环境…', kind: 'idle' as const }
          : {
              text: detailReason || (item.result?.content ? item.result.content.replace(/\s+/g, ' ').trim().slice(0, 100) : SUBAGENT_STATE_LABELS[state]),
              kind: 'detail' as const,
            },
    [run, liveState, state, detailReason, item.result],
  )

  const report = useMemo(() => {
    if (state !== 'completed') return detailReason
    if (run) {
      for (let i = run.messages.length - 1; i >= 0; i--) {
        const m = run.messages[i]!
        if (m.kind === 'assistant_text' && m.text?.trim()) return m.text
      }
    }
    return item.result?.content
  }, [state, detailReason, run, item.result])

  const accentStripe =
    state === 'completed'
      ? 'var(--green)'
      : failed
        ? 'var(--red)'
        : state === 'preparing'
          ? 'var(--yellow)'
          : color ?? 'var(--accent)'

  const canInspect = Boolean(agentId && onInspectAgent)

  return (
    <li
      className={`subagent-row ${selected ? 'is-selected' : ''} ${active ? 'is-active' : ''}`}
      data-state={state}
      style={{ '--agent-accent': accentStripe } as React.CSSProperties}
    >
      <div className="subagent-row-top">
        <button
          type="button"
          className="subagent-row-toggle"
          aria-expanded={open}
          aria-controls={detailsId}
          onClick={() => {
            pin()
            setOpen(v => !v)
          }}
        >
          <span className={`subagent-row-dot ${active ? 'is-live' : ''}`} aria-hidden="true" />
          <span className="subagent-row-title" title={title}>
            {title}
          </span>
          {agentName && agentName !== title && (
            <span className="subagent-chip subagent-chip-name" title={`@${agentName}`}>
              @{agentName}
            </span>
          )}
          <span className="subagent-chip subagent-chip-type">{agentType}</span>
          {worktree && (
            <span className="subagent-chip subagent-chip-wt" title={worktree}>
              worktree
            </span>
          )}
          {readOnly && <span className="subagent-chip subagent-chip-ro">只读</span>}
        </button>

        <div className="subagent-row-right">
          <span className="subagent-phase-pill" data-state={state}>
            {phaseLabel}
          </span>
          <span className="subagent-timing">
            {calls.length > 0 && <span>{calls.length} 步</span>}
            {timing.durationMs != null && <span>{formatDuration(timing.durationMs)}</span>}
            {active && timing.startedAt != null && <ElapsedTime startedAt={timing.startedAt} />}
          </span>
          {state === 'running' && agentId && onStopAgent && (
            <button
              type="button"
              className="subagent-btn-stop"
              title="停止该子代理"
              onClick={e => {
                e.stopPropagation()
                onStopAgent(agentId)
              }}
            >
              停止
            </button>
          )}
          {canInspect && (
            <button
              type="button"
              className={`subagent-btn-inspect ${selected ? 'active' : ''}`}
              title="在右侧实时抽屉中查看完整输出与工具轨迹"
              onClick={e => {
                e.stopPropagation()
                pin()
                onInspectAgent!(agentId!)
              }}
            >
              {selected ? '查看中' : '实时详情 ›'}
            </button>
          )}
          <button
            type="button"
            className="subagent-btn-chevron"
            aria-label={open ? '收起步骤' : '展开步骤'}
            aria-expanded={open}
            aria-controls={detailsId}
            onClick={() => {
              pin()
              setOpen(v => !v)
            }}
          >
            <IconChevron open={open} size={14} />
          </button>
        </div>
      </div>

      {/* 单行实时遥测 Ticker：点击直接打开右侧抽屉 */}
      <div
        className={`subagent-ticker kind-${ticker.kind} ${canInspect ? 'clickable' : ''}`}
        title={ticker.text}
        onClick={() => {
          if (canInspect) {
            pin()
            onInspectAgent!(agentId!)
          } else {
            pin()
            setOpen(v => !v)
          }
        }}
      >
        <span className="subagent-ticker-text">{ticker.text}</span>
      </div>

      {/* 展开区：完整提示词、工具步骤时间线与无抽屉时的结果摘要 */}
      {open && (
        <div id={detailsId} className="subagent-details">
          {typeof item.input?.prompt === 'string' && item.input.prompt.trim() && (
            <div className="subagent-prompt">
              <span className="subagent-detail-label">任务指令</span>
              <p>{item.input.prompt.trim()}</p>
            </div>
          )}

          {calls.length > 0 && (
            <div className="subagent-step-trail">
              {calls.map(call => {
                const st = formatToolStep(call, state)
                return (
                  <div className={`subagent-step-item tone-${st.tone}`} key={call.id}>
                    <span className="subagent-step-dot" aria-hidden="true" />
                    <span className="subagent-step-verb">{st.verb}</span>
                    {st.target && (
                      <span className="subagent-step-target" title={st.target}>
                        {st.target}
                      </span>
                    )}
                    <span className="subagent-step-status">{st.statusText}</span>
                  </div>
                )
              })}
            </div>
          )}

          {detailReason && <div className="subagent-reason">{detailReason}</div>}

          {!run && report && (
            <div className="subagent-inline-report">
              <span className="subagent-detail-label">返回结果</span>
              <MarkdownContent content={report} />
            </div>
          )}
        </div>
      )}
    </li>
  )
}

function Group({
  rows,
  selectedAgentId,
  onInspectAgent,
  onStopAgent,
}: {
  rows: SubagentRowData[]
  selectedAgentId?: string | null
  onInspectAgent?: (agentId: string) => void
  onStopAgent?: (agentId: string) => void
}) {
  const [manual, setManual] = useState<boolean>()
  const listId = useId()
  const runningCount = rows.filter(r => r.state === 'running' || r.state === 'preparing').length
  const completedCount = rows.filter(r => r.state === 'completed').length
  const failedCount = rows.filter(r => r.state === 'failed' || r.state === 'killed').length
  const groupState: SubagentDisplayState =
    runningCount > 0
      ? rows.some(r => r.state === 'running')
        ? 'running'
        : 'preparing'
      : failedCount > 0
        ? rows.some(r => r.state === 'failed')
          ? 'failed'
          : 'killed'
        : completedCount === rows.length
          ? 'completed'
          : 'unknown'
  const expanded = manual ?? true
  const pct = rows.length > 0 ? Math.round(((completedCount + failedCount) / rows.length) * 100) : 0
  const groupTiming = activityTiming(rows.map(r => r.item))

  const summaryParts: string[] = []
  if (runningCount > 0) summaryParts.push(`${runningCount} 进行中`)
  if (completedCount > 0) summaryParts.push(`${completedCount} 已完成`)
  if (failedCount > 0) summaryParts.push(`${failedCount} 异常/已停`)

  return (
    <section className="subagent-group" data-state={groupState}>
      <div className="subagent-deck">
        <button
          type="button"
          className="subagent-group-head"
          aria-expanded={expanded}
          aria-controls={expanded ? listId : undefined}
          onClick={() => setManual(!expanded)}
        >
          <span className={`subagent-deck-icon ${runningCount > 0 ? 'is-live' : ''}`} aria-hidden="true">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
              <rect x="3" y="4" width="7" height="7" rx="2" />
              <rect x="14" y="4" width="7" height="7" rx="2" />
              <rect x="3" y="14" width="7" height="7" rx="2" />
              <path d="M14 17.5h7M17.5 14v7" />
            </svg>
          </span>
          <span className="subagent-deck-title">
            {rows.length > 1 ? `并行子代理 · ${rows.length} 个` : '子代理任务'}
          </span>
          {summaryParts.length > 0 && (
            <span className="subagent-deck-summary">{summaryParts.join(' · ')}</span>
          )}
          <span className="subagent-deck-spacer" />
          <span className="subagent-deck-clock">
            {groupTiming.durationMs != null && formatDuration(groupTiming.durationMs)}
            {runningCount > 0 && groupTiming.startedAt != null && <ElapsedTime startedAt={groupTiming.startedAt} />}
          </span>
          <span className="subagent-status" data-state={groupState}>
            {runningCount > 0 ? `${completedCount}/${rows.length}` : SUBAGENT_STATE_LABELS[groupState]}
          </span>
          <IconChevron open={expanded} size={15} />
        </button>

        {/* 2px 顶部进度细轨 */}
        <div className="subagent-progress-rail" aria-hidden="true">
          <div
            className={`subagent-progress-fill ${runningCount > 0 && pct === 0 ? 'indeterminate' : ''}`}
            data-state={groupState}
            style={runningCount > 0 && pct === 0 ? undefined : { width: `${pct}%` }}
          />
        </div>

        {expanded && (
          <ul id={listId} className="subagent-list">
            {rows.map(row => (
              <SubagentRow
                key={row.item.id}
                row={row}
                pin={() => setManual(true)}
                selected={Boolean(selectedAgentId && row.run?.agent.agentId === selectedAgentId)}
                onInspectAgent={onInspectAgent}
                onStopAgent={onStopAgent}
              />
            ))}
          </ul>
        )}
      </div>
    </section>
  )
}

export function SubagentGroup({
  items,
  live,
  selectedAgentId,
  onInspectAgent,
  onStopAgent,
}: {
  items: ChatItem[]
  live: boolean
  selectedAgentId?: string | null
  onInspectAgent?: (agentId: string) => void
  onStopAgent?: (agentId: string) => void
}) {
  const bucket = useActiveTeamBucket()
  const sessionId = useSessionStore(s => s.activeId)
  const rows = useMemo(() => {
    const out: SubagentRowData[] = []
    const seen = new Set<string>()
    for (const item of items) {
      if (seen.has(item.id)) continue
      seen.add(item.id)
      const run = agentRunForItem(bucket, item)
      out.push(buildRow(item, run, bucket.liveByAgent, live))
    }
    return out
  }, [items, bucket, live])

  if (rows.length === 0) return null
  return (
    <Group
      key={`${sessionId}:${rows[0]!.item.id}`}
      rows={rows}
      selectedAgentId={selectedAgentId}
      onInspectAgent={onInspectAgent}
      onStopAgent={onStopAgent}
    />
  )
}
