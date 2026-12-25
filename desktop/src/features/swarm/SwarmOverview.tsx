/**
 * SwarmOverview —— Antigravity 风格总览视图
 *
 * 即使尚未运行 narrator，后端也会基于 plan.json + 花名册 + 留言板实时合成 Overview，
 * 确保 /swarm 启动后第 1 秒起即可看到总目标、工作流进度、风险告警与里程碑。
 */

import { useState } from 'react'
import { swarmFrameUrl } from '../../api/client'
import { openImageLightbox } from '../../components/ImageLightbox'
import type { SwarmAttention, SwarmBucket } from '../../stores/swarmStore'
import {
  attentionBadge,
  goalOf,
  groupWorkstreams,
  headlineOf,
  refLabel,
  workstreamStateLabel,
} from './swarmView'
import { memberAccent } from './swarmColors'
import { ViewHtmlFrame } from './ViewHtmlFrame'

export function SwarmOverview({
  bucket,
  attention,
  modelChoices,
  onJumpSeq,
  onSelectMember,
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
  onFeedback: (text: string) => void
  onSwitchModel: (memberName: string, model: string) => void
  baseUrl: string
  sessionId: string
}) {
  const [useHtml, setUseHtml] = useState(false)
  const view = bucket.view
  const plan = bucket.plan
  const goal = goalOf(view, plan)
  const workstreams = view?.workstreams ?? []
  const wsMap = new Map(workstreams.map(w => [w.id, w]))
  const groups = groupWorkstreams(view)

  const doneCount = workstreams.filter(w => w.state === 'done').length
  const pct = workstreams.length > 0 ? Math.round((doneCount / workstreams.length) * 100) : 0

  const narratorLabel =
    bucket.viewSource === 'file'
      ? bucket.narratorState === 'working'
        ? '叙述者同步中'
        : bucket.viewStale
          ? '叙述者稍落后'
          : '叙述者已同步'
      : '实时合成概览'

  return (
    <div className="sw-overview">
      {/* 任务宣言与总进度条 */}
      <section className="sw-hero">
        <div className="sw-hero-top">
          <div className="sw-hero-main">
            <div className="sw-hero-eyebrow">
              <span>SWARM MISSION</span>
              {view?.phase && (
                <span className="sw-phase-tag">
                  阶段 {view.phase.index}/{view.phase.total} · {view.phase.label}
                </span>
              )}
              <span className={`sw-source-pill ${bucket.viewSource}`}>
                {narratorLabel}
                {view ? ` · #${view.as_of_seq}` : ''}
              </span>
            </div>
            <h2 className="sw-hero-title">{goal.title}</h2>
            <p className="sw-hero-sub">{headlineOf(view, plan)}</p>
          </div>
          <div className="sw-hero-side">
            {workstreams.length > 0 && (
              <div className="sw-hero-stat">
                <span className="sw-hero-stat-num">
                  {doneCount}
                  <em>/{workstreams.length}</em>
                </span>
                <span className="sw-hero-stat-label">工作流完成</span>
              </div>
            )}
            {bucket.hasViewHtml && (
              <button
                type="button"
                className={`sw-pill-btn ${useHtml ? 'active' : ''}`}
                onClick={() => setUseHtml(v => !v)}
              >
                {useHtml ? '返回标准概览' : 'AI 自定义画布'}
              </button>
            )}
          </div>
        </div>

        {workstreams.length > 0 && (
          <div className="sw-hero-progress">
            <div className="sw-hero-progress-fill" style={{ width: `${pct}%` }} />
          </div>
        )}
      </section>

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
          {/* 需关注告警条（决策 / 失败 / 待审 / 额度不足） */}
          {attention.length > 0 && (
            <section className="sw-block">
              <div className="sw-block-head">
                <h3>需要关注</h3>
                <span className="sw-block-count">{attention.length}</span>
              </div>
              <div className="sw-attention-grid">
                {attention.map(item => {
                  const quotaMember = item.kind === 'quota' ? item.refs.find(r => r.member)?.member : undefined
                  return (
                    <div key={item.id} className={`sw-att-card kind-${item.kind} sev-${item.severity}`}>
                      <div className="sw-att-top">
                        <span className={`sw-att-badge kind-${item.kind}`}>{attentionBadge(item.kind)}</span>
                        <strong className="sw-att-title">{item.short?.title ?? item.title}</strong>
                      </div>
                      <p className="sw-att-why">{item.short?.line ?? item.why}</p>
                      <div className="sw-att-foot">
                        <div className="sw-ref-row">
                          {item.refs.map((ref, i) =>
                            ref.seq !== undefined ? (
                              <button key={i} type="button" className="sw-ref-chip" onClick={() => onJumpSeq(ref.seq!)}>
                                {refLabel(ref)}
                              </button>
                            ) : (
                              <button
                                key={i}
                                type="button"
                                className="sw-ref-chip"
                                onClick={() => ref.member && onSelectMember(ref.member)}
                              >
                                {refLabel(ref)}
                              </button>
                            ),
                          )}
                        </div>
                        {quotaMember && modelChoices.length > 0 && (
                          <select
                            className="sw-inline-model"
                            defaultValue=""
                            aria-label={`为 @${quotaMember} 切换备选模型`}
                            onChange={e => {
                              if (e.target.value) onSwitchModel(quotaMember, e.target.value)
                            }}
                          >
                            <option value="" disabled>
                              快速切换模型…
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

          {/* 工作流分组卡片 */}
          <section className="sw-block">
            <div className="sw-block-head">
              <h3>工作流分组</h3>
              <span className="sw-block-count">{workstreams.length}</span>
            </div>
            {workstreams.length === 0 ? (
              <div className="sw-empty-panel">
                协调者正在拆解任务并分派成员。一旦写入计划或派出成员，这里将实时呈现并行工作流卡片。
              </div>
            ) : (
              <div className="sw-threads">
                {groups.map(group => {
                  const items = group.workstreamIds.map(id => wsMap.get(id)).filter(Boolean)
                  if (items.length === 0) return null
                  return (
                    <div key={group.id} className="sw-thread-group">
                      {(groups.length > 1 || group.goal || group.now) && (
                        <div className="sw-thread-head">
                          <span className="sw-thread-title">{group.title}</span>
                          {group.now && <span className="sw-thread-now">{group.now}</span>}
                        </div>
                      )}
                      <div className="sw-ws-grid">
                        {items.map(ws => {
                          const w = ws!
                          const wPct = w.progress ? Math.round((w.progress.done / w.progress.total) * 100) : null
                          return (
                            <article key={w.id} className={`sw-ws-card state-${w.state}`}>
                              <div className="sw-ws-head">
                                <span className={`sw-ws-dot state-${w.state}`} />
                                <strong className="sw-ws-title" title={w.title}>
                                  {w.short?.title ?? w.title}
                                </strong>
                                <span className={`sw-ws-badge state-${w.state}`}>
                                  {workstreamStateLabel(w.state)}
                                </span>
                              </div>
                              {w.note && <p className="sw-ws-note">{w.note}</p>}
                              {wPct !== null && (
                                <div className="sw-ws-progress">
                                  <div className="sw-ws-progress-bar">
                                    <div style={{ width: `${wPct}%` }} />
                                  </div>
                                  <span>
                                    {w.progress!.done}/{w.progress!.total}
                                  </span>
                                </div>
                              )}
                              <div className="sw-ws-foot">
                                <div className="sw-owner-chips">
                                  {w.owners.map(owner => (
                                    <button
                                      key={owner}
                                      type="button"
                                      className="sw-owner-chip"
                                      onClick={() => onSelectMember(owner)}
                                      title={`查看 @${owner} 实时详情`}
                                    >
                                      <span
                                        className="sw-owner-dot"
                                        style={{ background: memberAccent(owner) }}
                                      />
                                      @{owner}
                                    </button>
                                  ))}
                                </div>
                                {w.refs[0]?.seq !== undefined && (
                                  <button
                                    type="button"
                                    className="sw-ref-chip"
                                    onClick={() => onJumpSeq(w.refs[0]!.seq!)}
                                  >
                                    #{w.refs[0]!.seq}
                                  </button>
                                )}
                              </div>
                            </article>
                          )
                        })}
                      </div>
                    </div>
                  )
                })}
              </div>
            )}
          </section>

          {/* 截图时间线（Reel） */}
          {view?.reel && view.reel.frames.length > 0 && (
            <section className="sw-block">
              <div className="sw-block-head">
                <h3>进展截图时间线</h3>
                <span className="sw-block-count">{view.reel.frames.length}</span>
              </div>
              <div className="sw-reel-strip">
                {view.reel.frames.map(frame => {
                  const url = swarmFrameUrl(baseUrl, sessionId, frame.path)
                  return (
                    <figure key={`${frame.seq}-${frame.path}`} className="sw-reel-card">
                      <button
                        type="button"
                        className="sw-reel-img-btn"
                        onClick={() => openImageLightbox(url, frame.caption)}
                        title="点击放大查看"
                      >
                        <img src={url} alt={frame.caption} loading="lazy" />
                      </button>
                      <figcaption>
                        <button type="button" className="sw-ref-chip" onClick={() => onJumpSeq(frame.seq)}>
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

          {/* 里程碑与风险 */}
          {((view?.milestones?.length ?? 0) > 0 || (view?.risks?.length ?? 0) > 0) && (
            <section className="sw-dual-grid">
              {(view?.milestones?.length ?? 0) > 0 && (
                <div className="sw-block">
                  <div className="sw-block-head">
                    <h3>阶段里程碑</h3>
                    <span className="sw-block-count">{view!.milestones!.length}</span>
                  </div>
                  <ul className="sw-list">
                    {view!.milestones!.map(m => (
                      <li key={m.id} className="sw-list-item milestone">
                        <span className="sw-list-mark">✓</span>
                        <span className="sw-list-text">{m.text}</span>
                        {m.refs[0]?.seq !== undefined && (
                          <button type="button" className="sw-ref-chip" onClick={() => onJumpSeq(m.refs[0]!.seq!)}>
                            #{m.refs[0]!.seq}
                          </button>
                        )}
                      </li>
                    ))}
                  </ul>
                </div>
              )}

              {(view?.risks?.length ?? 0) > 0 && (
                <div className="sw-block">
                  <div className="sw-block-head">
                    <h3>待跟进风险</h3>
                    <span className="sw-block-count">{view!.risks!.length}</span>
                  </div>
                  <ul className="sw-list">
                    {view!.risks!.map(r => (
                      <li key={r.id} className="sw-list-item risk">
                        <span className="sw-list-mark">!</span>
                        <span className="sw-list-text">{r.text}</span>
                      </li>
                    ))}
                  </ul>
                </div>
              )}
            </section>
          )}
        </>
      )}

      {view?.feedback_ack && (
        <div className="sw-ack-line">
          已采纳反馈 @#{view.feedback_ack.through_seq}：{view.feedback_ack.text}
        </div>
      )}
    </div>
  )
}
