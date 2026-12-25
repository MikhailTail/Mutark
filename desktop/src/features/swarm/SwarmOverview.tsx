/**
 * SwarmOverview —— 严格对齐 Antigravity Swarm Overview 设计
 *
 * 极简克制的四段式层次：
 *   1. 可折叠顶部任务汇总条（✓ N of M tasks done ⌄）
 *   2. Attention 告警条（仅存在 quota / failure / decision 时出现）
 *   3. Threads 工作流条（● 标题 · 状态   ──进度条── done/total ›，点击展开明细）
 *   4. The team 成员卡片（带 50×50 蜂巢像素蜜蜂头像 + 当前状态一句话，点击打开右侧实时抽屉）
 */

import { useState } from 'react'
import { swarmFrameUrl } from '../../api/client'
import { openImageLightbox } from '../../components/ImageLightbox'
import type { SwarmAttention, SwarmBucket } from '../../stores/swarmStore'
import { formatAgentPhase, summarizeAgentLive } from '../chat/subagentPresentation'
import {
  attentionBadge,
  groupWorkstreams,
  refLabel,
  workstreamStateLabel,
} from './swarmView'
import { PixelBeeAvatar } from './PixelBee'
import { ViewHtmlFrame } from './ViewHtmlFrame'

export function SwarmOverview({
  bucket,
  attention,
  modelChoices,
  onJumpSeq,
  onSelectMember,
  onOpenCoordinator,
  onFeedback,
  onSwitchModel,
  baseUrl,
  sessionId,
}: {
  bucket: SwarmBucket
  attention: SwarmAttention[]
  modelChoices: string[]
  onJumpSeq: (seq: number) => void
  onSelectMember: (name: string) => void
  onOpenCoordinator: () => void
  onFeedback: (text: string) => void
  onSwitchModel: (memberName: string, model: string) => void
  baseUrl: string
  sessionId: string
}) {
  const [tasksOpen, setTasksOpen] = useState(false)
  const [openThreads, setOpenThreads] = useState<Record<string, boolean>>({})
  const [useHtml, setUseHtml] = useState(false)

  const view = bucket.view
  const workstreams = view?.workstreams ?? []
  const wsMap = new Map(workstreams.map(w => [w.id, w]))
  const groups = groupWorkstreams(view)
  const members = Object.values(bucket.members).filter(m => m.state !== 'killed')

  const doneCount = workstreams.filter(w => w.state === 'done').length
  const totalCount = workstreams.length
  const allDone = totalCount > 0 && doneCount === totalCount

  const lastPostOf = (agent: string) => {
    for (let i = bucket.messages.length - 1; i >= 0; i--) {
      const m = bucket.messages[i]!
      if (m.agent === agent && !m.control && m.kind !== 'system') return m.text
    }
    return ''
  }

  return (
    <div className="ag-overview">
      {bucket.hasViewHtml && (
        <div className="ag-html-bar">
          <button type="button" className="ag-subtle-btn" onClick={() => setUseHtml(v => !v)}>
            {useHtml ? '返回标准概览' : '切换到 AI 自定义视图'}
          </button>
        </div>
      )}

      {useHtml && bucket.hasViewHtml ? (
        <ViewHtmlFrame
          baseUrl={baseUrl}
          sessionId={sessionId}
          view={view}
          members={bucket.members}
          coordinator={bucket.coordinator}
          headSeq={bucket.headSeq}
          onJumpSeq={onJumpSeq}
          onJumpMember={onSelectMember}
          onFeedback={onFeedback}
        />
      ) : (
        <>
          {/* 1. 顶部任务汇总折叠条（对齐 Antigravity "✓ 2 of 2 tasks done ⌄"） */}
          <div className={`ag-summary-card ${tasksOpen ? 'open' : ''}`}>
            <button
              type="button"
              className="ag-summary-head"
              onClick={() => setTasksOpen(v => !v)}
              aria-expanded={tasksOpen}
            >
              <span className={`ag-summary-icon ${allDone ? 'done' : 'active'}`}>
                {allDone ? '✓' : '◐'}
              </span>
              <span className="ag-summary-text">
                {totalCount > 0 ? (
                  <>
                    <strong>
                      {doneCount} / {totalCount}
                    </strong>{' '}
                    项任务已完成
                  </>
                ) : (
                  <span>{view?.headline || '协调者正在规划并拆解任务…'}</span>
                )}
              </span>
              {view?.phase && (
                <span className="ag-summary-phase">
                  阶段 {view.phase.index}/{view.phase.total} · {view.phase.label}
                </span>
              )}
              <span className={`ag-caret ${tasksOpen ? 'open' : ''}`}>⌄</span>
            </button>

            {tasksOpen && workstreams.length > 0 && (
              <div className="ag-summary-list">
                {workstreams.map(w => (
                  <div key={w.id} className="ag-summary-item">
                    <span className={`ag-ws-dot state-${w.state}`} />
                    <span className="ag-summary-item-title">{w.short?.title ?? w.title}</span>
                    <span className={`ag-ws-state-text state-${w.state}`}>
                      {workstreamStateLabel(w.state)}
                    </span>
                    {w.owners[0] && (
                      <button
                        type="button"
                        className="ag-inline-ref"
                        onClick={() => onSelectMember(w.owners[0]!)}
                      >
                        @{w.owners[0]}
                      </button>
                    )}
                  </div>
                ))}
              </div>
            )}
          </div>

          {/* 2. 需关注告警条（仅存在决策 / 失败 / 额度不足时显示） */}
          {attention.length > 0 && (
            <section className="ag-section">
              <h3 className="ag-section-title">需要关注</h3>
              <div className="ag-attention-list">
                {attention.map(item => {
                  const quotaMember = item.kind === 'quota' ? item.refs.find(r => r.member)?.member : undefined
                  return (
                    <div key={item.id} className={`ag-att-row kind-${item.kind}`}>
                      <span className={`ag-att-pill kind-${item.kind}`}>{attentionBadge(item.kind)}</span>
                      <div className="ag-att-body">
                        <div className="ag-att-title">{item.short?.title ?? item.title}</div>
                        <div className="ag-att-why">{item.short?.line ?? item.why}</div>
                      </div>
                      <div className="ag-att-right">
                        {item.refs.map((ref, i) =>
                          ref.seq !== undefined ? (
                            <button key={i} type="button" className="ag-inline-ref" onClick={() => onJumpSeq(ref.seq!)}>
                              {refLabel(ref)}
                            </button>
                          ) : (
                            <button
                              key={i}
                              type="button"
                              className="ag-inline-ref"
                              onClick={() => ref.member && onSelectMember(ref.member)}
                            >
                              {refLabel(ref)}
                            </button>
                          ),
                        )}
                        {quotaMember && modelChoices.length > 0 && (
                          <select
                            className="ag-model-select"
                            defaultValue=""
                            aria-label={`为 @${quotaMember} 切换模型`}
                            onChange={e => {
                              if (e.target.value) onSwitchModel(quotaMember, e.target.value)
                            }}
                          >
                            <option value="" disabled>
                              切换模型…
                            </option>
                            {modelChoices.map(m => (
                              <option key={m} value={m}>
                                {m}
                              </option>
                            ))}
                          </select>
                        )}
                      </div>
                    </div>
                  )
                })}
              </div>
            </section>
          )}

          {/* 3. Threads 工作线（对齐 Antigravity "● Tasks  Done     ─── 2/2 ›"） */}
          <section className="ag-section">
            <h3 className="ag-section-title">Threads</h3>
            {groups.length === 0 || workstreams.length === 0 ? (
              <div className="ag-empty-row">尚无工作线，协调者拆解任务后自动展示进度。</div>
            ) : (
              <div className="ag-thread-list">
                {groups.map(group => {
                  const items = group.workstreamIds.map(id => wsMap.get(id)).filter(Boolean)
                  if (items.length === 0) return null
                  const gDone = items.filter(w => w!.state === 'done').length
                  const gActive = items.some(w => w!.state === 'active')
                  const gBlocked = items.some(w => w!.state === 'blocked' || w!.state === 'failed')
                  const gState = gBlocked ? 'blocked' : gActive ? 'active' : gDone === items.length ? 'done' : 'queued'
                  const gLabel = gBlocked ? '阻塞' : gActive ? '进行中' : gDone === items.length ? 'Done' : '排队'
                  const pct = Math.round((gDone / items.length) * 100)
                  const isOpen = openThreads[group.id] ?? false

                  return (
                    <div key={group.id} className="ag-thread-card">
                      <button
                        type="button"
                        className="ag-thread-row"
                        onClick={() => setOpenThreads(prev => ({ ...prev, [group.id]: !isOpen }))}
                        aria-expanded={isOpen}
                      >
                        <span className={`ag-ws-dot state-${gState}`} />
                        <span className="ag-thread-name">{group.title === '工作' ? 'Tasks' : group.title}</span>
                        <span className="ag-thread-state">{gLabel}</span>
                        <span className="ag-thread-spacer" />
                        <span className="ag-thread-track">
                          <span className={`ag-thread-fill state-${gState}`} style={{ width: `${Math.max(pct, gActive ? 18 : 0)}%` }} />
                        </span>
                        <span className="ag-thread-ratio">
                          {gDone}/{items.length}
                        </span>
                        <span className={`ag-thread-arrow ${isOpen ? 'open' : ''}`}>›</span>
                      </button>

                      {isOpen && (
                        <div className="ag-thread-children">
                          {items.map(ws => {
                            const w = ws!
                            return (
                              <div key={w.id} className="ag-ws-row">
                                <span className={`ag-ws-dot state-${w.state}`} />
                                <div className="ag-ws-main">
                                  <div className="ag-ws-title-line">
                                    <span className="ag-ws-title">{w.short?.title ?? w.title}</span>
                                    <span className={`ag-ws-state-text state-${w.state}`}>
                                      {workstreamStateLabel(w.state)}
                                    </span>
                                  </div>
                                  {w.note && <div className="ag-ws-note">{w.note}</div>}
                                </div>
                                <div className="ag-ws-refs">
                                  {w.owners.map(o => (
                                    <button
                                      key={o}
                                      type="button"
                                      className="ag-inline-ref"
                                      onClick={() => onSelectMember(o)}
                                    >
                                      @{o}
                                    </button>
                                  ))}
                                  {w.refs[0]?.seq !== undefined && (
                                    <button
                                      type="button"
                                      className="ag-inline-ref"
                                      onClick={() => onJumpSeq(w.refs[0]!.seq!)}
                                    >
                                      #{w.refs[0]!.seq}
                                    </button>
                                  )}
                                </div>
                              </div>
                            )
                          })}
                        </div>
                      )}
                    </div>
                  )
                })}
              </div>
            )}
          </section>

          {/* 4. The team（对齐 Antigravity 像素蜜蜂团队卡片） */}
          <section className="ag-section">
            <h3 className="ag-section-title">The team</h3>
            <div className="ag-team-list">
              {bucket.coordinator && (
                <button
                  type="button"
                  className="ag-team-card"
                  onClick={onOpenCoordinator}
                  title="打开与协调者的主对话"
                >
                  <PixelBeeAvatar
                    name="coordinator"
                    size={52}
                    sleeping={bucket.coordinator.state !== 'working'}
                    working={bucket.coordinator.state === 'working'}
                  />
                  <div className="ag-team-info">
                    <div className="ag-team-name-row">
                      <strong>Coordinator</strong>
                      {bucket.coordinator.state === 'working' && (
                        <span className="ag-live-chip">工作中</span>
                      )}
                    </div>
                    <p className="ag-team-line">
                      {lastPostOf('coordinator') || view?.headline || '协调拆解任务并汇总最终成果…'}
                    </p>
                  </div>
                </button>
              )}

              {members.map(m => {
                const working = m.state === 'working'
                const live = working ? bucket.liveByMember[m.name] : undefined
                const msgs = bucket.memberMessages[`swarm:${m.name}`] ?? []
                const phase = working ? formatAgentPhase('running', live) : undefined
                const line = working
                  ? summarizeAgentLive(msgs, live, 'running', m.reason).text
                  : m.reason || lastPostOf(m.name) || `${m.role} · ${m.model}`
                return (
                  <button
                    key={m.name}
                    type="button"
                    className={`ag-team-card ${m.quotaBlocked ? 'is-alert' : ''}`}
                    onClick={() => onSelectMember(m.name)}
                    title={`点击查看 @${m.name} 实时详情`}
                  >
                    <PixelBeeAvatar
                      name={m.name}
                      size={52}
                      sleeping={m.state === 'waiting'}
                      working={working}
                      dimmed={m.state === 'stopped'}
                    />
                    <div className="ag-team-info">
                      <div className="ag-team-name-row">
                        <strong>@{m.name}</strong>
                        <span className="ag-team-role">{m.role}</span>
                        {phase && <span className="ag-live-chip">{phase}</span>}
                        {m.quotaBlocked && <span className="ag-alert-chip">额度不足</span>}
                      </div>
                      <p className="ag-team-line">{line}</p>
                    </div>
                  </button>
                )
              })}
            </div>
          </section>

          {/* 进展截图时间线（若 narrator 生成了 reel） */}
          {view?.reel && view.reel.frames.length > 0 && (
            <section className="ag-section">
              <h3 className="ag-section-title">Reel</h3>
              <div className="sw-reel-strip">
                {view.reel.frames.map(frame => {
                  const url = swarmFrameUrl(baseUrl, sessionId, frame.path)
                  return (
                    <figure key={`${frame.seq}-${frame.path}`} className="sw-reel-card">
                      <button
                        type="button"
                        className="sw-reel-img-btn"
                        onClick={() => openImageLightbox(url, frame.caption)}
                      >
                        <img src={url} alt={frame.caption} loading="lazy" />
                      </button>
                      <figcaption>
                        <button type="button" className="ag-inline-ref" onClick={() => onJumpSeq(frame.seq)}>
                          #{frame.seq}
                        </button>
                        <span>{frame.caption}</span>
                      </figcaption>
                    </figure>
                  )
                })}
              </div>
            </section>
          )}
        </>
      )}
    </div>
  )
}
