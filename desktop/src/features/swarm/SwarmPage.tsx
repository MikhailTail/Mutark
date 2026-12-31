/**
 * SwarmPage —— 基于 D:\swarm 的 5-Tab Swarm 协作主视图
 *
 * 页签：概览 / 留言板 / 成员 / 关系图 / 原始。
 * 保留 Mutark 的实时流式成员抽屉（切模型 / 合并分支 / 唤醒 / 移除）与严格 Subagent 解耦。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import '../../swarm-page.css'
import { fetchSwarmSnapshot } from '../../api/client'
import { useSwarmBucket, useSwarmStore, type SwarmTab } from '../../stores/swarmStore'
import { mergeAttention } from './swarmView'
import { appConfirm } from '../../lib/appDialog'
import { SwarmOverview } from './SwarmOverview'
import { SwarmBoard } from './SwarmBoard'
import { SwarmMembers } from './SwarmMembers'
import { SwarmRaw } from './SwarmRaw'
import { SwarmGraph } from './SwarmGraph'

export interface SwarmPageProps {
  sessionId: string
  baseUrl: string
  modelChoices?: string[]
  onBack: () => void
  send: (msg: Record<string, unknown>) => void
}

export function SwarmPage({ sessionId, baseUrl, modelChoices = [], onBack, send }: SwarmPageProps) {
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

  useEffect(() => {
    if (bucket.viewVersion === 0) return
    void load(false)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [bucket.viewVersion])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && selectedMember) setSelectedMember(null)
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [selectedMember])

  const tab: SwarmTab = bucket.tab ?? 'overview'
  const setTab = (t: SwarmTab) => useSwarmStore.getState().setTab(sessionId, t)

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
      if (el) {
        el.scrollIntoView({ block: 'center', behavior: 'smooth' })
        el.classList.add('flash')
        window.setTimeout(() => el.classList.remove('flash'), 900)
      }
    }, 60)
  }

  const jumpMember = (name: string) => {
    if (name === 'coordinator') {
      onBack()
      return
    }
    setTab('members')
    setSelectedMember(name)
  }

  if (!bucket.loaded || bucket.mode === 'unknown') {
    return (
      <div className="swarm-page">
        <div className="swarm-loading">加载中…</div>
      </div>
    )
  }

  if (bucket.mode === 'none') {
    return (
      <div className="swarm-page">
        <header className="swarm-header">
          <button type="button" className="swarm-back" onClick={onBack}>
            ← 对话
          </button>
          <div className="swarm-title-wrap">
            <span className="swarm-title">Swarm</span>
          </div>
        </header>
        <div className="swarm-overview empty">
          <div className="swarm-empty-card">
            <h2>当前会话未进入 Swarm 模式</h2>
            <p>
              在对话输入框中输入 <code>/swarm &lt;目标&gt;</code> 即可显式启动多 Agent 协作群；普通单会话并行子代理直接在对话区内查看。
            </p>
          </div>
        </div>
      </div>
    )
  }

  return (
    <div className="swarm-page">
      <header className="swarm-header">
        <button type="button" className="swarm-back" onClick={onBack} title="返回对话">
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
          <button type="button" className="swarm-btn" onClick={() => send({ type: 'swarm_stop' })}>
            停止 Swarm
          </button>
          <button
            type="button"
            className="swarm-btn ghost"
            onClick={() => {
              void appConfirm('退出 swarm 模式？板与花名册会保留，可再次用 /swarm 恢复。', { title: '退出 Swarm', confirmText: '退出' }).then(ok => {
                if (ok) {
                  send({ type: 'swarm_exit' })
                  onBack()
                }
              })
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
          ] as Array<[SwarmTab, string]>
        ).map(([key, label]) => (
          <button
            key={key}
            type="button"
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
            modelChoices={modelChoices}
            onJumpSeq={jumpSeq}
            onJumpMember={jumpMember}
            onOpenCoordinator={onBack}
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
            onSelectMember={jumpMember}
          />
        )}
        {tab === 'members' && (
          <SwarmMembers
            sessionId={sessionId}
            baseUrl={baseUrl}
            members={members}
            coordinator={bucket.coordinator}
            liveByMember={bucket.liveByMember}
            memberMessages={bucket.memberMessages}
            modelChoices={modelChoices}
            selected={selectedMember}
            onSelect={setSelectedMember}
            onOpenCoordinator={onBack}
            onMemberAction={(name, action, opts) =>
              send({
                type: 'swarm_member_action',
                action,
                name,
                ...(opts ?? {}),
              })
            }
          />
        )}
        {tab === 'graph' && (
          <SwarmGraph
            members={members}
            coordinator={bucket.coordinator}
            edges={bucket.edges}
            posts={bucket.messages}
            onSelectMember={jumpMember}
            onOpenCoordinator={onBack}
          />
        )}
        {tab === 'raw' && <SwarmRaw sessionId={sessionId} baseUrl={baseUrl} />}
      </div>
    </div>
  )
}
