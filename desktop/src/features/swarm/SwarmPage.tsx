/**
 * SwarmPage —— 严格对齐 Antigravity Swarm 4-Tab 极简工作台
 *
 * 结构（对齐用户提供的 4 张 Antigravity 截图）：
 *   - 顶行：← 对话 | Swarm 标题 | ● Live + 极简开发者 Raw `{}` / 暂停 / 退出操作
 *   - 导航栏：下划线式 4 页签（Overview / Board N / Members M / Graph）
 *   - 主内容区 + 右侧可停靠实时成员详情抽屉（点击任意蜜蜂即滑出，含流式工具输出/切模型/合并分支/唤醒/移除）
 *   - 底部协调者直达指令栏（随时调整方向或给 Overview 提建议）
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import '../../swarm-page.css'
import { fetchSwarmRaw, fetchSwarmSnapshot } from '../../api/client'
import {
  useSwarmBucket,
  useSwarmStore,
  type SwarmTab,
} from '../../stores/swarmStore'
import { IconArrowUp } from '../../components/icons'
import { mergeAttention } from './swarmView'
import { SwarmOverview } from './SwarmOverview'
import { SwarmBoard } from './SwarmBoard'
import { SwarmMembers } from './SwarmMembers'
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
  const activeMemberCount = useMemo(
    () => members.filter(m => m.state !== 'killed' && m.state !== 'stopped').length,
    [members],
  )
  const visiblePostCount = useMemo(
    () => bucket.messages.filter(p => !p.control && p.kind !== 'system').length,
    [bucket.messages],
  )
  const workstreams = bucket.view?.workstreams ?? []
  const tasksDone = workstreams.filter(w => w.state === 'done').length
  const tasksTotal = workstreams.length

  const viewAttention = bucket.view?.attention ?? []
  const attention = useMemo(
    () => mergeAttention(viewAttention, bucket.systemAttention),
    [viewAttention, bucket.systemAttention],
  )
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
      <div className="ag-swarm-page">
        <div className="sw-empty-center">正在加载 Swarm 工作台…</div>
      </div>
    )
  }

  if (bucket.mode === 'none') {
    return (
      <div className="ag-swarm-page">
        <div className="ag-header">
          <div className="ag-header-top">
            <button type="button" className="ag-back-btn" onClick={onBack}>
              ← 对话
            </button>
            <h1 className="ag-title">Swarm</h1>
          </div>
        </div>
        <div className="sw-empty-center">
          当前会话未处于 Swarm 模式。请在对话输入框中输入 <code>/swarm &lt;目标&gt;</code> 启动协作群。
        </div>
      </div>
    )
  }

  return (
    <div className="ag-swarm-page">
      {/* Antigravity 极简双行顶栏：标题 + ● Live + 下划线 4 页签 */}
      <header className="ag-header">
        <div className="ag-header-top">
          <button type="button" className="ag-back-btn" onClick={onBack} title="返回协调者对话">
            ← 对话
          </button>
          <h1 className="ag-title" title={bucket.title || 'Swarm'}>
            {bucket.title || 'Swarm'}
          </h1>
          <div className="ag-header-right">
            <span className="ag-live-badge">
              <span className="ag-live-dot" />
              Live
            </span>
            <button
              type="button"
              className={`ag-ghost-btn mono ${rawOpen ? 'active' : ''}`}
              onClick={() => setRawOpen(v => !v)}
              title="查看底层 JSON/JSONL 状态文件"
            >
              {'{}'}
            </button>
            <button
              type="button"
              className="ag-ghost-btn"
              onClick={() => send({ type: 'swarm_stop' })}
              title="暂停全部在途成员并使其待命"
            >
              暂停
            </button>
            <button
              type="button"
              className="ag-ghost-btn danger"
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
        </div>

        <nav className="ag-tabs" role="tablist" aria-label="Swarm 页面导航">
          {(
            [
              ['overview', 'Overview', undefined],
              ['board', 'Board', visiblePostCount || bucket.headSeq || undefined],
              ['members', 'Members', activeMemberCount + (bucket.coordinator ? 1 : 0)],
              ['graph', 'Graph', undefined],
            ] as Array<[SwarmTab, string, number | undefined]>
          ).map(([key, label, count]) => (
            <button
              key={key}
              type="button"
              role="tab"
              aria-selected={tab === key}
              className={`ag-tab ${tab === key ? 'active' : ''}`}
              onClick={() => setTab(key)}
            >
              <span>{label}</span>
              {count !== undefined && count > 0 && <span className="ag-tab-count">{count}</span>}
            </button>
          ))}
        </nav>
      </header>

      {error && <div className="sw-error-banner">快照同步失败：{error}</div>}
      {loading && !bucket.loaded && <div className="sw-error-banner">加载 Swarm 数据中…</div>}

      <div className="ag-workspace">
        <main className="ag-main">
          <div className="ag-main-scroll">
            <div className={`ag-container ${tab === 'graph' ? 'wide' : ''}`}>
              {tab === 'overview' && (
                <SwarmOverview
                  bucket={bucket}
                  attention={attention}
                  modelChoices={modelChoices}
                  onJumpSeq={jumpSeq}
                  onSelectMember={selectMember}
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
                  onSelectMember={selectMember}
                />
              )}
              {tab === 'members' && (
                <SwarmMembers
                  coordinator={bucket.coordinator}
                  members={members}
                  posts={bucket.messages}
                  liveByMember={bucket.liveByMember}
                  memberMessages={bucket.memberMessages}
                  selectedMember={selectedMember}
                  onSelectMember={selectMember}
                  onOpenCoordinator={onBack}
                />
              )}
              {tab === 'graph' && (
                <SwarmGraph
                  members={members}
                  coordinator={bucket.coordinator}
                  edges={bucket.edges}
                  posts={bucket.messages}
                  tasksDone={tasksDone}
                  tasksTotal={tasksTotal}
                  onSelectMember={selectMember}
                  onOpenCoordinator={onBack}
                />
              )}
            </div>
          </div>

          <footer className="ag-steer-bar">
            <div className="ag-steer-inner">
              <input
                className="ag-steer-input"
                value={steerInput}
                onChange={e => setSteerInput(e.target.value)}
                onKeyDown={e => {
                  if (e.key === 'Enter' && !e.shiftKey) {
                    e.preventDefault()
                    submitSteer()
                  }
                }}
                placeholder="向 Coordinator 发送指令、决策或反馈…（Enter 发送）"
              />
              <button
                type="button"
                className="ag-steer-send"
                disabled={!steerInput.trim()}
                onClick={submitSteer}
                title="发送给协调者"
                aria-label="发送给协调者"
              >
                <IconArrowUp size={15} />
              </button>
            </div>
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
