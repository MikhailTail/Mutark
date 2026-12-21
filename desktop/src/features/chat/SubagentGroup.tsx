import { useEffect, useId, useMemo, useRef, useState } from 'react'
import { IconChevron } from '../../components/icons'
import { useSessionStore, type ChatItem } from '../../stores/sessionStore'
import { agentChatItems, agentRunForItem, useActiveTeamBucket, type AgentRun } from '../../stores/teamStore'
import { AgentChatPanel } from '../teams/AgentChatPanel'
import { activityTiming, formatDuration } from './activityGroupModel'
import { splitPath, toolTarget, toolVerb } from './toolPresentation'
import { MarkdownContent } from './MarkdownContent'
import { ElapsedTime, ToolCallRow } from './ToolCallRow'
import './subagentGroup.css'

const labels = { running: '进行中', completed: '已完成', failed: '失败', killed: '已停止', unknown: '未完成' }
type State = keyof typeof labels

function stateOf(item: ChatItem, run: AgentRun, live: boolean): State {
  const { status } = run.agent
  // 即使子代理失败或被停止，Agent 工具也可能正常返回文本。
  if (status === 'failed' || status === 'killed') return status
  if (item.result?.cancelled || item.result?.outcome === 'cancelled') return 'killed'
  if (item.result?.isError) return 'failed'
  if (item.result || status === 'completed') return 'completed'
  return live ? 'running' : 'unknown'
}

function stepText(call: ChatItem, state: State) {
  const name = call.toolName ?? '工具'
  const input = call.input ?? {}
  let target = toolTarget(name, input)
  if (['Read', 'Edit', 'Write', 'MultiEdit'].includes(name)) target = splitPath(target).file
  if ((name === 'Bash' || name === 'PowerShell') && typeof input.description === 'string') target = input.description || target
  const status = call.result ? (call.result.isError ? '失败' : '完成') : state === 'running' ? '进行中' : '未完成'
  return [toolVerb(name), target, status].filter(Boolean).join(' · ')
}

function RunDialog({ run, title, result, onClose }: {
  run: AgentRun
  title: string
  result?: string
  onClose: () => void
}) {
  const ref = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const dialog = ref.current!
    const trigger = document.activeElement
    dialog.showModal()
    return () => {
      dialog.close()
      if (trigger instanceof HTMLElement && trigger.isConnected) trigger.focus({ preventScroll: true })
    }
  }, [])
  const heading = `${title} · ${result == null ? '运行记录' : '结果'}`
  return (
    <dialog ref={ref} className="subagent-dialog" aria-label={heading} onCancel={onClose}
      onClick={event => { if (event.target === event.currentTarget) onClose() }}>
      {result == null ? (
        <AgentChatPanel agentId={run.agent.agentId} run={run} onClose={onClose} />
      ) : (
        <div className="agent-chat">
          <div className="agent-chat-head">
            <strong className="agent-chat-name">{heading}</strong>
            <button type="button" className="agent-chat-close" aria-label="关闭" onClick={onClose}>×</button>
          </div>
          <div className="agent-chat-messages" tabIndex={0}><MarkdownContent content={result} /></div>
        </div>
      )}
    </dialog>
  )
}

type Row = { item: ChatItem; run: AgentRun; state: State }

function AgentRow({ row, pin }: { row: Row; pin: () => void }) {
  const { item, run, state } = row
  const [open, setOpen] = useState(false)
  const [dialog, setDialog] = useState<'result' | 'record'>()
  const detailsId = useId()
  const title = String(item.input?.description || run.agent.name)
  const timing = activityTiming([item])
  const calls = useMemo(() => agentChatItems(run.messages).filter(m => m.kind === 'tool_call'), [run.messages])
  const steps = open ? calls : calls.slice(-2)
  const failed = state === 'failed' || state === 'killed'
  const reason = failed ? run.agent.detail || item.result?.content || labels[state] : undefined
  // 父工具结果可能拼接其他成员的邮箱消息，优先使用本次回合的最终正文。
  const report = useMemo(() => {
    if (state !== 'completed') return reason
    for (let i = run.messages.length - 1; i >= 0; i--) {
      const m = run.messages[i]!
      if (m.kind === 'assistant_text' && m.text?.trim()) return m.text
    }
    return item.result?.content || '本次运行没有文本输出。'
  }, [state, reason, run.messages, item.result])

  return (
    <li className="subagent-row">
      <button type="button" className="subagent-row-head" aria-expanded={open} aria-controls={detailsId}
        onClick={() => { pin(); setOpen(!open) }}>
        <strong title={title}>{title}</strong>
        <span className="subagent-type">{run.agent.agentType}</span>
        <span className="subagent-status" data-state={state}>{labels[state]}</span>
        <IconChevron open={open} size={15} />
      </button>
      <div id={detailsId} className="subagent-content">
        <div className="subagent-steps">
          {open && <div className="subagent-prompt">{String(item.input?.prompt || title)}</div>}
          {steps.map(call => {
            const text = stepText(call, state)
            return <div className="subagent-step" key={call.id} title={text}>{text}</div>
          })}
          {reason && <div className="subagent-reason" title={reason}>{reason}</div>}
        </div>
        <div className="subagent-meta">
          <span>调用 {calls.length} 次</span>
          {timing.durationMs != null && <span>{formatDuration(timing.durationMs)}</span>}
          {state === 'running' && timing.startedAt != null && <ElapsedTime startedAt={timing.startedAt} />}
        </div>
        <div className="subagent-actions">
          <button type="button" disabled={!report} aria-haspopup="dialog"
            onClick={() => { pin(); setDialog('result') }}>查看结果</button>
          <button type="button" aria-haspopup="dialog" onClick={() => { pin(); setDialog('record') }}>打开运行记录</button>
        </div>
      </div>
      {dialog && <RunDialog run={run} title={title} result={dialog === 'result' ? report : undefined} onClose={() => setDialog(undefined)} />}
    </li>
  )
}

function Group({ rows }: { rows: Row[] }) {
  const [manual, setManual] = useState<boolean>()
  const listId = useId()
  const state = (['running', 'failed', 'killed', 'unknown', 'completed'] as const).find(s => rows.some(row => row.state === s))!
  const expanded = manual ?? state === 'running'
  return (
    <section className="subagent-group">
      <button type="button" className="subagent-group-head" aria-expanded={expanded}
        aria-controls={expanded ? listId : undefined} onClick={() => setManual(!expanded)}>
        <svg aria-hidden="true" width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round">
          <rect x="4" y="7" width="16" height="13" rx="4" />
          <path d="M12 7V3H9M9 12v3m6-3v3M2 12v3m20-3v3" />
        </svg>
        <span>派遣了 {rows.length} 个子代理</span>
        <span className="subagent-status" data-state={state}>{labels[state]}</span>
        <IconChevron open={expanded} size={15} />
      </button>
      {expanded && <ul id={listId} className="subagent-list">
        {rows.map(row => <AgentRow key={row.item.id} row={row} pin={() => setManual(true)} />)}
      </ul>}
    </section>
  )
}

/** 只按会话和父调用关联，缺失关联的历史行原位保留，不猜测同名成员。 */
export function SubagentGroup({ items, live }: { items: ChatItem[]; live: boolean }) {
  const bucket = useActiveTeamBucket()
  const sessionId = useSessionStore(s => s.activeId)
  const groups: Array<Row[] | ChatItem> = []
  const seen = new Set<string>()
  for (const item of items) {
    if (seen.has(item.id)) continue
    seen.add(item.id)
    const run = agentRunForItem(bucket, item)
    if (!run) {
      groups.push(item)
      continue
    }
    const row = { item, run, state: stateOf(item, run, live) }
    const last = groups.at(-1)
    if (Array.isArray(last)) last.push(row)
    else groups.push([row])
  }
  return <>{groups.map(block => Array.isArray(block)
    ? <Group key={`${sessionId}:${block[0]!.item.id}`} rows={block} />
    : <ToolCallRow key={block.id} item={block} live={live} />)}</>
}
