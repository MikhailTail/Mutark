/**
 * SwarmPage —— 团队页主视图（对齐 Antigravity Swarm UI）
 *
 * 页签：Overview / Board / Members / Graph / Raw。
 * 无 swarm 的会话默认落在 Graph（内嵌 legacy 画布/任务泳道/计划卡）。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import '../../swarm-page.css'
import { fetchSwarmSnapshot } from '../../api/client'
import { useSwarmBucket, useSwarmStore, type SwarmBucket } from '../../stores/swarmStore'
import { mergeAttention } from './swarmView'
import { SwarmOverview } from './SwarmOverview'
import { SwarmBoard } from './SwarmBoard'
import { SwarmMembers } from './SwarmMembers'
import { SwarmRaw } from './SwarmRaw'
import { SwarmGraph } from './SwarmGraph'
import { LegacySwarmView } from './LegacySwarmView'

export interface SwarmPageProps {
  sessionId: string
  baseUrl: string
  onBack: () => void
  send: (msg: Record<string, unknown>) => void
  legacy: {
    leaderBusy: boolean
    selectedAgent: string | null
    onSelectAgent: (id: string | null) => void
    onSendAgent: (text: string) => void
    onStopAgent?: (agentId: string) => void
    onStopTask?: (taskId: string) => void
    onApprovePlan?: (planId: string) => void
    onRejectPlan?: (planId: string, feedback?: string) => void
  }
}

type Tab = NonNullable<SwarmBucket['tab']>

export function SwarmPage({ sessionId, baseUrl, onBack, send, legacy }: SwarmPageProps) {
  const bucket = useSwarmBucket()
  const [loading, setLoading] = useState(!bucket.loaded)
  const [error, setError] = useState<string | null>(null)
  const [selectedMember, setSelectedMember] = useState<string | null>(null)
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

  // view.json / 频道变化时重新拉全量快照
  useEffect(() => {
    if (bucket.viewVersion === 0) return
    void load(false)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [bucket.viewVersion])

  const tab: Tab = bucket.tab ?? (bucket.mode === 'swarm' ? 'overview' : 'graph')
  const setTab = (t: Tab) => useSwarmStore.getState().setTab(sessionId, t)

  const members = useMemo(() => Object.values(bucket.members), [bucket.members])
  const counts = useMemo(() => {
    const working = members.filter(m => m.state === 'working').length
    const waiting = members.filter(m => m.state === 'waiting').length
    const stopped = members.filter(m => m.state === 'stopped').length
    const killed = members.filter(m => m.state === 'killed').length
    return { working, waiting, stopped, killed }
  }, [members])

  const viewAttention = bucket.view?.attention ?? []
  const attention = useMemo(
    () => mergeAttention(viewAttention, bucket.systemAttention),
    [viewAttention, bucket.systemAttention],
  )
  const attentionBadge = attention.filter(a => a.kind !== 'fyi').length

  const lastPost = bucket.messages[bucket.messages.length - 1]
  const lastPostTime = lastPost ? new Date(lastPost.time).toLocaleTimeString() : '—'

  const jumpSeq = (seq: number) => {
    setTab('board')
    window.setTimeout(() => {
      const el = document.getElementById(`swarm-post-${seq}`)
      if (el) el.scrollIntoView({ block: 'center', behavior: 'smooth' })
    }, 60)
  }
  const jumpMember = (name: string) => {
    setTab('members')
    setSelectedMember(name)
  }

  // 加载中 / 无 swarm：不展示 Swarm 页签，回落原团队页，避免把画布硬塞进页签导致布局错乱
  if (!bucket.loaded || bucket.mode === 'unknown') {
    return (
      <div className="swarm-page">
        <div className="swarm-loading">加载中…</div>
      </div>
    )
  }
  if (bucket.mode === 'none') {
    return (
      <LegacySwarmView
        onBack={onBack}
        legacy={{
          leaderBusy: legacy.leaderBusy,
          selectedAgent: legacy.selectedAgent,
          onSelectAgent: legacy.onSelectAgent,
          onSendAgent: legacy.onSendAgent,
          onStopAgent: legacy.onStopAgent,
        }}
      />
    )
  }

  return (
    <div className="swarm-page">
      <header className="swarm-header">
        <button className="swarm-back" onClick={onBack} title="返回对话 (Esc)">
          ← 对话
        </button>
        <div className="swarm-title-wrap">
          <span className="swarm-title">{bucket.title || 'Swarm'}</span>
          <span className="swarm-live" title="实时">● live</span>
          {bucket.viewStale && <span className="swarm-stale">视图稍旧</span>}
        </div>
        <div className="swarm-meta">
          <span>进行中 {counts.working}</span>
          <span>等待 {counts.waiting}</span>
          {counts.stopped > 0 && <span>停止 {counts.stopped}</span>}
          {counts.killed > 0 && <span>已移除 {counts.killed}</span>}
          <span className="swarm-meta-dim">最后发帖 {lastPostTime}</span>
        </div>
        <div className="swarm-actions">
          <button className="swarm-btn" onClick={() => send({ type: 'swarm_stop' })}>
            停止 Swarm
          </button>
          <button
            className="swarm-btn ghost"
            onClick={() => {
              if (window.confirm('退出 swarm 模式？板与花名册会保留，可再次启动。')) send({ type: 'swarm_exit' })
            }}
          >
            退出
          </button>
        </div>
      </header>

      <nav className="swarm-tabs" role="tablist">
        {(
          [
            ['overview', '概览'],
            ['board', '留言板'],
            ['members', '成员'],
            ['graph', '关系图'],
            ['raw', '原始'],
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
            {key === 'overview' && attentionBadge > 0 && <span className="swarm-badge">{attentionBadge}</span>}
            {key === 'members' && members.length > 0 && <span className="swarm-badge dim">{members.length}</span>}
            {key === 'board' && bucket.headSeq > 0 && <span className="swarm-badge dim">{bucket.headSeq}</span>}
          </button>
        ))}
      </nav>

      {error && <div className="swarm-error">加载失败：{error}</div>}
      {loading && !bucket.loaded && <div className="swarm-loading">加载 Swarm 数据…</div>}

      <div className="swarm-body">
        {tab === 'overview' && (
          <SwarmOverview
            bucket={bucket}
            attention={attention}
            onJumpSeq={jumpSeq}
            onJumpMember={jumpMember}
            onOpenCoordinator={onBack}
            onFeedback={text => send({ type: 'swarm_feedback', text })}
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
          />
        )}
        {tab === 'members' && (
          <SwarmMembers
            members={members}
            coordinator={bucket.coordinator}
            memberMessages={bucket.memberMessages}
            selected={selectedMember}
            onSelect={setSelectedMember}
            onOpenCoordinator={onBack}
          />
        )}
        {tab === 'graph' && (
          <SwarmGraph members={members} coordinator={bucket.coordinator} edges={bucket.edges} posts={bucket.messages} />
        )}
        {tab === 'raw' && <SwarmRaw sessionId={sessionId} baseUrl={baseUrl} />}
      </div>
    </div>
  )
}
