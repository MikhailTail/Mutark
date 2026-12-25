/**
 * SwarmOverview —— 基于 D:\swarm 的概览视图（目标 / 需关注告警 + 快捷切模型 / 工作线 / 里程碑 / 风险 / 截图时间线 / 协调者反馈）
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
import { ViewHtmlFrame } from './ViewHtmlFrame'

export function SwarmOverview({
  bucket,
  attention,
  modelChoices = [],
  onJumpSeq,
  onJumpMember,
  onOpenCoordinator,
  onFeedback,
  onSwitchModel,
  baseUrl,
  sessionId,
}: {
  bucket: SwarmBucket
  attention: SwarmAttention[]
  modelChoices?: string[]
  onJumpSeq: (seq: number) => void
  onJumpMember: (name: string) => void
  onOpenCoordinator: () => void
  onFeedback: (text: string) => void
  onSwitchModel?: (memberName: string, model: string) => void
  baseUrl: string
  sessionId: string
}) {
  const [feedback, setFeedback] = useState('')
  const [useHtml, setUseHtml] = useState(false)
  const view = bucket.view
  const plan = bucket.plan
  const goal = goalOf(view, plan)
  const workstreams = view?.workstreams ?? []
  const wsMap = new Map(workstreams.map(w => [w.id, w]))
  const groups = groupWorkstreams(view)

  if (bucket.mode !== 'swarm') {
    return (
      <div className="swarm-overview empty">
        <div className="swarm-empty-card">
          <h2>暂无 Swarm 数据</h2>
          <p>当前会话没有 swarm 记录。</p>
        </div>
      </div>
    )
  }

  const narratorLabel =
    bucket.narratorState === 'absent'
      ? '无叙述者'
      : bucket.narratorState === 'killed'
        ? '叙述者已停止'
        : bucket.narratorState === 'paused'
          ? '叙述者暂停（额度/错误）'
          : bucket.narratorState === 'working'
            ? '叙述者更新中'
            : '叙述者监视中'

  return (
    <div className="swarm-overview">
      <section className="swarm-goal">
        <div className="swarm-goal-main">
          <h2>{goal.title}</h2>
          <p>{headlineOf(view, plan)}</p>
        </div>
        <div className="swarm-goal-side">
          <span className={`swarm-narrator-state ${bucket.narratorState}`}>{narratorLabel}</span>
          {view && (
            <span className="swarm-goal-meta">
              读到 #{view.as_of_seq} · {bucket.viewStale ? '落后' : '最新'} · {view.updated_at?.slice(0, 19).replace('T', ' ')}
            </span>
          )}
          {bucket.hasViewHtml && (
            <button type="button" className="swarm-link" onClick={() => setUseHtml(v => !v)}>
              {useHtml ? '纯文本视图' : 'AI 自定义视图'}
            </button>
          )}
        </div>
      </section>

      {useHtml && bucket.hasViewHtml && (
        <ViewHtmlFrame
          baseUrl={baseUrl}
          sessionId={sessionId}
          view={view}
          members={bucket.members}
          coordinator={bucket.coordinator}
          headSeq={bucket.headSeq}
          onJumpSeq={onJumpSeq}
          onJumpMember={onJumpMember}
          onFeedback={onFeedback}
        />
      )}

      {!useHtml && (
        <>
          {bucket.systemAttention.length > 0 && (
            <section className="swarm-system-strip">
              {bucket.systemAttention.map(item => (
                <span key={item.id} className={`swarm-sys-item ${item.kind}`}>
                  {item.title}
                </span>
              ))}
            </section>
          )}

          {attention.length > 0 && (
            <section className="swarm-attention">
              <h3>需要关注</h3>
              <div className="swarm-attention-list">
                {attention.map(item => {
                  const quotaMember = item.kind === 'quota' ? item.refs.find(r => r.member)?.member : undefined
                  return (
                    <div key={item.id} className={`swarm-att-card ${item.kind} ${item.severity}`}>
                      <div className="swarm-att-head">
                        <span className={`swarm-att-kind ${item.kind}`}>{attentionBadge(item.kind)}</span>
                        <span className="swarm-att-title">{item.short?.title ?? item.title}</span>
                      </div>
                      <p className="swarm-att-why">{item.short?.line ?? item.why}</p>
                      <div className="swarm-att-refs">
                        {item.refs.map((ref, i) =>
                          ref.seq !== undefined ? (
                            <button key={i} type="button" className="swarm-ref" onClick={() => onJumpSeq(ref.seq!)}>
                              {refLabel(ref)}
                            </button>
                          ) : (
                            <button
                              key={i}
                              type="button"
                              className="swarm-ref"
                              onClick={() => ref.member && onJumpMember(ref.member)}
                            >
                              {refLabel(ref)}
                            </button>
                          ),
                        )}
                        {quotaMember && onSwitchModel && modelChoices.length > 0 && (
                          <select
                            className="swarm-inline-model"
                            defaultValue=""
                            aria-label={`为 @${quotaMember} 切换模型`}
                            onChange={e => {
                              if (e.target.value) onSwitchModel(quotaMember, e.target.value)
                            }}
                          >
                            <option value="" disabled>
                              切换模型恢复…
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

          <section className="swarm-threads">
            {groups.map(group => {
              const items = group.workstreamIds.map(id => wsMap.get(id)).filter(Boolean)
              if (items.length === 0) return null
              return (
                <div key={group.id} className="swarm-thread">
                  <div className="swarm-thread-head">
                    <span className="swarm-thread-title">{group.title}</span>
                    {group.now && <span className="swarm-thread-now">{group.now}</span>}
                  </div>
                  <div className="swarm-ws-list">
                    {items.map(ws => (
                      <div key={ws!.id} className={`swarm-ws ${ws!.state}`}>
                        <div className="swarm-ws-head">
                          <span className="swarm-ws-title">{ws!.short?.title ?? ws!.title}</span>
                          <span className={`swarm-ws-state ${ws!.state}`}>{workstreamStateLabel(ws!.state)}</span>
                        </div>
                        <div className="swarm-ws-meta">
                          {ws!.owners.map(o => (
                            <button key={o} type="button" className="swarm-chip clickable" onClick={() => onJumpMember(o)}>
                              @{o}
                            </button>
                          ))}
                          {ws!.progress && (
                            <span className="swarm-progress">
                              {ws!.progress.done}/{ws!.progress.total}
                            </span>
                          )}
                          {ws!.refs[0]?.seq !== undefined && (
                            <button type="button" className="swarm-ref" onClick={() => onJumpSeq(ws!.refs[0]!.seq!)}>
                              #{ws!.refs[0]!.seq}
                            </button>
                          )}
                        </div>
                        {ws!.note && <p className="swarm-ws-note">{ws!.note}</p>}
                      </div>
                    ))}
                  </div>
                </div>
              )
            })}
            {groups.length === 0 && <p className="swarm-hint">还没有工作分组。narrator 或协调者拆解任务后会自动生成。</p>}
          </section>

          {(view?.milestones?.length ?? 0) > 0 && (
            <section className="swarm-milestones">
              <h3>里程碑</h3>
              {view!.milestones!.map(m => (
                <div key={m.id} className="swarm-milestone">
                  <span>{m.text}</span>
                  {m.refs[0]?.seq !== undefined && (
                    <button type="button" className="swarm-ref" onClick={() => onJumpSeq(m.refs[0]!.seq!)}>
                      {refLabel(m.refs[0]!)}
                    </button>
                  )}
                </div>
              ))}
            </section>
          )}

          {(view?.risks?.length ?? 0) > 0 && (
            <section className="swarm-risks">
              <h3>风险</h3>
              {view!.risks!.map(r => (
                <div key={r.id} className="swarm-risk">
                  {r.text}
                </div>
              ))}
            </section>
          )}

          {view?.reel && view.reel.frames.length > 0 && (
            <section className="swarm-reel">
              <h3>截图时间线</h3>
              <div className="swarm-reel-strip">
                {view.reel.frames.map(frame => {
                  const url = swarmFrameUrl(baseUrl, sessionId, frame.path)
                  return (
                    <figure key={`${frame.seq}-${frame.path}`} className="swarm-reel-frame">
                      <img
                        src={url}
                        alt={frame.caption}
                        loading="lazy"
                        style={{ cursor: 'zoom-in' }}
                        onClick={() => openImageLightbox(url, frame.caption)}
                      />
                      <figcaption>
                        <button type="button" className="swarm-ref" onClick={() => onJumpSeq(frame.seq)}>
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

      <footer className="swarm-overview-footer">
        <div className="swarm-feedback">
          <input
            value={feedback}
            placeholder="想让概览或协作方向怎么调整？告诉协调者…"
            onChange={e => setFeedback(e.target.value)}
            onKeyDown={e => {
              if (e.key === 'Enter' && feedback.trim()) {
                onFeedback(feedback.trim())
                setFeedback('')
              }
            }}
          />
          <button
            type="button"
            className="swarm-btn"
            disabled={!feedback.trim()}
            onClick={() => {
              onFeedback(feedback.trim())
              setFeedback('')
            }}
          >
            发送反馈
          </button>
        </div>
        <div className="swarm-footer-actions">
          <button type="button" className="swarm-link" onClick={onOpenCoordinator}>
            打开协调者对话
          </button>
          {view?.feedback_ack && (
            <span className="swarm-ack">
              已应用反馈 @#{view.feedback_ack.through_seq}：{view.feedback_ack.text}
            </span>
          )}
        </div>
      </footer>
    </div>
  )
}
