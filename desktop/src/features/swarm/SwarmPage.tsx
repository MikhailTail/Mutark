/**
 * SwarmPage —— Antigravity 原生风格 Swarm 协作工作台
 *
 * 布局结构：
 * - 顶部命令栏：返回对话、标题与实时指标、3 段式主导航（概览 / 留言板 / 拓扑图）、开发者 Raw 浮层开关、暂停/退出。
 * - 左侧常驻栏（236px）：协调者入口 + 成员花名册（实时阶段与遥测 Ticker）+ 频道列表。
 * - 中央主视图：概览 / 留言板 / 拓扑图 + 底部协调者指令/反馈直达栏。
 * - 右侧可停靠抽屉：点击任意成员即滑出实时对话、工具轨迹与模型/分支/唤醒控制。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import '../../swarm-page.css'
import { fetchSwarmRaw, fetchSwarmSnapshot } from '../../api/client'
import {
  useSwarmBucket,
  useSwarmStore,
  type SwarmTab,
} from '../../stores/swarmStore'
import { IconArrowUp, IconSwarm } from '../../components/icons'
import { formatAgentPhase, summarizeAgentLive } from '../chat/subagentPresentation'
import { mergeAttention } from './swarmView'
import { memberAccent, memberStateLabel, roleLabel } from './swarmColors'
import { SwarmOverview } from './SwarmOverview'
import { SwarmBoard } from './SwarmBoard'
import { SwarmGraph } from './SwarmGraph'
import { SwarmMemberDrawer } from './SwarmMemberDrawer'

export interface SwarmPageProps {
  sessionId: string
  baseUrl: string
  modelChoices?: string[]
  onBack: () => void
  send: (msg: Record<string, unknown>) => void
}

const RAW_FILES = ['board', 'members', 'view', 'plan', 'prefs'] as const
const STATE_RANK: Record<string, number> = { working: 0, waiting: 1, stopped: 2, killed: 3 }

function RawInspectorPopover({
  sessionId,
  baseUrl,
  onClose,
}: {
  sessionId: string
  baseUrl: string
  onClose: () => void
}) {
  const [file, setFile] = useState<string>('members')
  const [content, setContent] = useState('')
  const [loading, setLoading] = useState(false)

  useEffect(() => {
    let cancelled = false
    setLoading(true)
    void fetchSwarmRaw(baseUrl, sessionId, file)
      .then(t => {
        if (!cancelled) setContent(t || '（空）')
      })
      .catch(err => {
        if (!cancelled) setContent(`读取失败：${(err as Error).message}`)
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [baseUrl, sessionId, file])

  return (
    <div className="sw-raw-overlay" onClick={e => { if (e.target === e.currentTarget) onClose() }}>
      <div className="sw-raw-modal" role="dialog" aria-label="Swarm 原始状态文件">
        <header className="sw-raw-head">
          <div className="sw-raw-tabs">
            {RAW_FILES.map(f => (
              <button
                key={f}
                type="button"
                className={`sw-ch-pill ${file === f ? 'active' : ''}`}
                onClick={() => setFile(f)}
              >
                {f}
              </button>
            ))}
          </div>
          <button type="button" className="sw-icon-close" onClick={onClose} aria-label="关闭">
            ✕
          </button>
        </header>
        <pre className="sw-raw-pre">{loading ? '加载中…' : content}</pre>
      </div>
    </div>
  )
}

export function SwarmPage({ sessionId, baseUrl, modelChoices = [], onBack, send }: SwarmPageProps) {
  const bucket = useSwarmBucket()
  const [loading, setLoading] = useState(!bucket.loaded)
  const [error, setError] = useState<string | null>(null)
  const [selectedMember, setSelectedMember] = useState<string | null>(null)
  const [showKilled, setShowKilled] = useState(false)
  const [rawOpen, setRawOpen] = useState(false)
  const [steerInput, setSteerInput] = useState('')
  const loadedOnce = useRef(bucket.loaded)

  const load = useCallback(
    async (reset: boolean) => {
      try {
        setError(null)
        const snap = await fetchSwarmSnapshot(baseUrl, sessionId)
        useSwarmStore.getState().applySnapshot(sessionId, snap, { reset })
        loadedOnce.current = true
      } catch (err) {
        setError((err as Error).message)
      } finally {
        setLoading(false)
      }
    },
    [baseUrl, sessionId],
  )

  useEffect(() => {
    setLoading(true)
    void load(!loadedOnce.current)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId, baseUrl])

  useEffect(() => {
    if (bucket.viewVersion === 0) return
    void load(false)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [bucket.viewVersion])

  // Esc 优先关闭弹窗/抽屉，再返回对话
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return
      if (rawOpen) setRawOpen(false)
      else if (selectedMember) setSelectedMember(null)
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [rawOpen, selectedMember])

  const tab: SwarmTab = bucket.tab ?? 'overview'
  const setTab = (t: SwarmTab) => useSwarmStore.getState().setTab(sessionId, t)

  const members = useMemo(() => Object.values(bucket.members), [bucket.members])
  const sortedMembers = useMemo(
    () =>
      [...members]
        .filter(m => showKilled || m.state !== 'killed')
        .sort((a, b) => (STATE_RANK[a.state] ?? 9) - (STATE_RANK[b.state] ?? 9) || a.name.localeCompare(b.name)),
    [members, showKilled],
  )
  const killedCount = useMemo(() => members.filter(m => m.state === 'killed').length, [members])
  const counts = useMemo(() => {
    let working = 0
    let waiting = 0
    let stopped = 0
    for (const m of members) {
      if (m.state === 'working') working++
      else if (m.state === 'waiting') waiting++
      else if (m.state === 'stopped') stopped++
    }
    return { working, waiting, stopped }
  }, [members])

  const viewAttention = bucket.view?.attention ?? []
  const attention = useMemo(
    () => mergeAttention(viewAttention, bucket.systemAttention),
    [viewAttention, bucket.systemAttention],
  )
  const attentionBadge = attention.filter(a => a.kind !== 'fyi').length
  const selectedMemberObj = selectedMember ? bucket.members[selectedMember] ?? null : null

  const jumpSeq = (seq: number) => {
    setTab('board')
    window.setTimeout(() => {
      const el = document.getElementById(`swarm-post-${seq}`)
      if (el) {
        el.scrollIntoView({ block: 'center', behavior: 'smooth' })
        el.classList.add('is-flash')
        window.setTimeout(() => el.classList.remove('is-flash'), 1000)
      }
    }, 60)
  }

  const selectMember = (name: string) => {
    if (name === 'coordinator') {
      onBack()
      return
    }
    if (!bucket.members[name]) return
    setSelectedMember(prev => (prev === name ? null : name))
  }

  const submitSteer = () => {
    const t = steerInput.trim()
    if (!t) return
    send({ type: 'swarm_feedback', text: t })
    setSteerInput('')
  }

  if (!bucket.loaded || bucket.mode === 'unknown') {
    return (
      <div className="sw-page">
        <div className="sw-empty-center">正在加载 Swarm 协作台…</div>
      </div>
    )
  }

  if (bucket.mode === 'none') {
    return (
      <div className="sw-page">
        <header className="sw-topbar">
          <button type="button" className="sw-back-btn" onClick={onBack}>
            ← 对话
          </button>
          <span className="sw-title">Swarm</span>
        </header>
        <div className="sw-empty-center">
          当前会话未处于 Swarm 模式。请在对话输入框中输入 <code>/swarm &lt;目标&gt;</code> 启动协作群。
        </div>
      </div>
    )
  }

  return (
    <div className="sw-page">
      {/* 顶栏命令条 */}
      <header className="sw-topbar">
        <button type="button" className="sw-back-btn" onClick={onBack} title="返回协调者对话">
          ← 对话
        </button>

        <div className="sw-brand-block">
          <span className={`sw-brand-icon ${counts.working > 0 ? 'is-live' : ''}`}>
            <IconSwarm size={15} />
          </span>
          <h1 className="sw-title" title={bucket.title || 'Swarm'}>
            {bucket.title || 'Swarm'}
          </h1>
          <div className="sw-live-metrics">
            {counts.working > 0 && (
              <span className="sw-metric active">
                <i className="sw-dot state-working is-live" />
                {counts.working} 工作中
              </span>
            )}
            <span className="sw-metric">{counts.waiting} 待命</span>
            {counts.stopped > 0 && <span className="sw-metric warn">{counts.stopped} 暂停</span>}
            <span className="sw-metric mono">#{bucket.headSeq}</span>
          </div>
        </div>

        {/* 3 段式主导航 */}
        <nav className="sw-seg-nav" role="tablist" aria-label="Swarm 视图切换">
          {(
            [
              ['overview', '概览', attentionBadge > 0 ? attentionBadge : undefined],
              ['board', '留言板', bucket.headSeq > 0 ? bucket.headSeq : undefined],
              ['graph', '拓扑图', undefined],
            ] as Array<[SwarmTab, string, number | undefined]>
          ).map(([key, label, badge]) => (
            <button
              key={key}
              type="button"
              role="tab"
              aria-selected={tab === key}
              className={`sw-seg-btn ${tab === key ? 'active' : ''}`}
              onClick={() => setTab(key)}
            >
              <span>{label}</span>
              {badge !== undefined && (
                <span className={`sw-seg-badge ${key === 'overview' && attentionBadge > 0 ? 'alert' : ''}`}>
                  {badge}
                </span>
              )}
            </button>
          ))}
        </nav>

        <div className="sw-top-actions">
          <button
            type="button"
            className={`sw-ctrl-btn mono ${rawOpen ? 'active' : ''}`}
            onClick={() => setRawOpen(v => !v)}
            title="查看底层 Swarm JSON/JSONL 状态文件"
          >
            {'{}'}
          </button>
          <button
            type="button"
            className="sw-ctrl-btn"
            onClick={() => send({ type: 'swarm_stop' })}
            title="暂停全部在途成员并使其回到待命状态"
          >
            暂停全员
          </button>
          <button
            type="button"
            className="sw-ctrl-btn danger"
            onClick={() => {
              if (window.confirm('退出 Swarm 模式？留言板与花名册会保留，后续可再次用 /swarm 恢复。')) {
                send({ type: 'swarm_exit' })
                onBack()
              }
            }}
          >
            退出
          </button>
        </div>
      </header>

      {error && <div className="sw-error-banner">快照同步失败：{error}</div>}
      {loading && !bucket.loaded && <div className="sw-error-banner">加载 Swarm 数据中…</div>}

      {/* 三栏主体：左名册频道轨 + 中央工作区 + 右侧实时成员抽屉 */}
      <div className="sw-workspace">
        <aside className="sw-rail" aria-label="成员花名册与频道">
          <div className="sw-rail-section">
            <div className="sw-rail-head">
              <span>协调者</span>
            </div>
            {bucket.coordinator && (
              <button
                type="button"
                className="sw-roster-item coordinator"
                onClick={onBack}
                title="返回与协调者的主对话"
              >
                <span className={`sw-dot state-${bucket.coordinator.state} ${bucket.coordinator.state === 'working' ? 'is-live' : ''}`} />
                <div className="sw-roster-main">
                  <div className="sw-roster-row1">
                    <span className="sw-roster-name">coordinator</span>
                    <span className="sw-roster-role">主控</span>
                  </div>
                  <div className="sw-roster-row2">
                    <span>{memberStateLabel(bucket.coordinator.state)}</span>
                    {bucket.coordinator.unread > 0 && <span className="sw-unread-pill">{bucket.coordinator.unread} 未读</span>}
                  </div>
                </div>
              </button>
            )}
          </div>

          <div className="sw-rail-section sw-rail-members">
            <div className="sw-rail-head">
              <span>成员花名册</span>
              <span className="sw-rail-count">{members.filter(m => m.state !== 'killed').length}</span>
            </div>
            {sortedMembers.length === 0 ? (
              <div className="sw-rail-empty">等待协调者招募成员…</div>
            ) : (
              <div className="sw-roster-list">
                {sortedMembers.map(m => {
                  const working = m.state === 'working'
                  const live = working ? bucket.liveByMember[m.name] : undefined
                  const msgs = bucket.memberMessages[`swarm:${m.name}`] ?? []
                  const livePhase = working ? formatAgentPhase('running', live) : memberStateLabel(m.state)
                  const ticker = working
                    ? summarizeAgentLive(msgs, live, 'running', m.reason).text
                    : m.reason || (m.workspace?.branch ? `⎇ ${m.workspace.branch}` : m.model)
                  const active = selectedMember === m.name
                  return (
                    <button
                      key={m.name}
                      type="button"
                      className={`sw-roster-item state-${m.state} ${active ? 'selected' : ''}`}
                      onClick={() => selectMember(m.name)}
                      title={`点击查看 @${m.name} 实时详情`}
                    >
                      <span
                        className={`sw-dot state-${m.state} ${working ? 'is-live' : ''}`}
                        style={{ '--node-color': memberAccent(m.name) } as React.CSSProperties}
                      />
                      <div className="sw-roster-main">
                        <div className="sw-roster-row1">
                          <span className="sw-roster-name">@{m.name}</span>
                          <span className="sw-roster-role">{roleLabel(m.role)}</span>
                          {m.quotaBlocked && <span className="sw-tag danger">quota</span>}
                        </div>
                        <div className="sw-roster-row2">
                          <span className={`sw-roster-phase state-${m.state}`}>{livePhase}</span>
                          <span className="sw-roster-ticker">{ticker}</span>
                        </div>
                      </div>
                    </button>
                  )
                })}
              </div>
            )}
            {killedCount > 0 && (
              <label className="sw-rail-toggle">
                <input type="checkbox" checked={showKilled} onChange={e => setShowKilled(e.target.checked)} />
                <span>显示已移除（{killedCount}）</span>
              </label>
            )}
          </div>

          {bucket.channels.length > 0 && (
            <div className="sw-rail-section">
              <div className="sw-rail-head">
                <span>频道</span>
                <span className="sw-rail-count">{bucket.channels.length}</span>
              </div>
              <div className="sw-channel-list">
                {bucket.channels.map(c => (
                  <button
                    key={c.name}
                    type="button"
                    className={`sw-channel-item ${tab === 'board' && bucket.filters.channel === c.name ? 'active' : ''}`}
                    onClick={() => {
                      useSwarmStore.getState().setFilter(sessionId, { channel: c.name })
                      setTab('board')
                    }}
                    title={c.topic || `#${c.name}`}
                  >
                    <span>#{c.name}</span>
                    {c.archived && <span className="sw-tag">归档</span>}
                  </button>
                ))}
              </div>
            </div>
          )}
        </aside>

        {/* 中央工作区 + 底部协调者直达指令栏 */}
        <main className="sw-main">
          <div className="sw-main-body">
            {tab === 'overview' && (
              <SwarmOverview
                bucket={bucket}
                attention={attention}
                modelChoices={modelChoices}
                onJumpSeq={jumpSeq}
                onSelectMember={selectMember}
                onFeedback={text => send({ type: 'swarm_feedback', text })}
                onSwitchModel={(memberName, model) =>
                  send({ type: 'swarm_member_action', action: 'model', name: memberName, model })
                }
                baseUrl={baseUrl}
                sessionId={sessionId}
              />
            )}
            {tab === 'board' && (
              <SwarmBoard
                sessionId={sessionId}
                baseUrl={baseUrl}
                posts={bucket.messages}
                members={members}
                channels={bucket.channels}
                filters={bucket.filters}
                coordinatorReadSeq={bucket.coordinator?.lastReadSeq ?? 0}
                onFilter={patch => useSwarmStore.getState().setFilter(sessionId, patch)}
                onMerge={posts => useSwarmStore.getState().mergeMessages(sessionId, posts)}
                onSelectMember={selectMember}
              />
            )}
            {tab === 'graph' && (
              <SwarmGraph
                members={members}
                coordinator={bucket.coordinator}
                edges={bucket.edges}
                posts={bucket.messages}
                selectedMember={selectedMember}
                onSelectMember={selectMember}
                onOpenCoordinator={onBack}
              />
            )}
          </div>

          <footer className="sw-steer-bar">
            <input
              className="sw-steer-input"
              value={steerInput}
              onChange={e => setSteerInput(e.target.value)}
              onKeyDown={e => {
                if (e.key === 'Enter' && !e.shiftKey) {
                  e.preventDefault()
                  submitSteer()
                }
              }}
              placeholder="向协调者发送新指示、决策或概览调整建议…（Enter 发送）"
            />
            <button
              type="button"
              className="sw-steer-send"
              disabled={!steerInput.trim()}
              onClick={submitSteer}
              title="发送给协调者"
              aria-label="发送给协调者"
            >
              <IconArrowUp size={15} />
            </button>
          </footer>
        </main>

        {selectedMemberObj && (
          <SwarmMemberDrawer
            sessionId={sessionId}
            baseUrl={baseUrl}
            member={selectedMemberObj}
            modelChoices={modelChoices}
            onClose={() => setSelectedMember(null)}
            onAction={(action, opts) =>
              send({
                type: 'swarm_member_action',
                action,
                name: selectedMemberObj.name,
                ...(opts ?? {}),
              })
            }
          />
        )}
      </div>

      {rawOpen && (
        <RawInspectorPopover sessionId={sessionId} baseUrl={baseUrl} onClose={() => setRawOpen(false)} />
      )}
    </div>
  )
}
