/**
 * SwarmMemberDrawer —— 右侧可拖拽实时成员详情抽屉（对齐 Antigravity）
 *
 * 特点：
 * - 打开时通过 GET /api/swarm/:sid/member/:name 自动补全落盘对话历史，刷新不丢记录。
 * - 实时订阅 liveByMember，呈现思考字数、流式 Markdown 正文、在途 ToolCallRow 耗时与命令预览。
 * - 提供热切换模型（quota 一键解阻）、合并工作区（land）、唤醒（wake）与移除（kill）控制。
 */

import { useEffect, useMemo, useRef, useState } from 'react'
import { fetchSwarmMemberTranscript } from '../../api/client'
import { appConfirm } from '../../lib/appDialog'
import {
  useSwarmBucket,
  useSwarmMemberLive,
  useSwarmStore,
  type SwarmMemberView,
} from '../../stores/swarmStore'
import { agentChatItems } from '../../stores/teamStore'
import { ToolCallRow } from '../chat/ToolCallRow'
import { MarkdownContent } from '../chat/MarkdownContent'
import { formatAgentPhase } from '../chat/subagentPresentation'
import { memberStateLabel, roleLabel } from './swarmColors'
import { PixelBeeAvatar } from './PixelBee'
import { useDrawerResize } from './useDrawerResize'

export function SwarmMemberDrawer({
  sessionId,
  baseUrl,
  member,
  modelChoices,
  onClose,
  onAction,
}: {
  sessionId: string
  baseUrl: string
  member: SwarmMemberView
  modelChoices: string[]
  onClose: () => void
  onAction: (action: 'kill' | 'model' | 'land' | 'wake', opts?: { model?: string; force?: boolean }) => void
}) {
  const bucket = useSwarmBucket()
  const live = useSwarmMemberLive(member.name)
  const { width, onResizeStart } = useDrawerResize()
  const [loading, setLoading] = useState(false)
  const [modelValue, setModelValue] = useState(member.model)
  const scrollRef = useRef<HTMLDivElement | null>(null)
  const stickBottomRef = useRef(true)

  useEffect(() => {
    setModelValue(member.model)
  }, [member.name, member.model])

  // 打开或切换成员时从后端拉取完整历史（避免刷新页面后只看到增量空态）
  useEffect(() => {
    let cancelled = false
    setLoading(true)
    void fetchSwarmMemberTranscript(baseUrl, sessionId, member.name)
      .then(res => {
        if (cancelled) return
        if (res.messages.length > 0) {
          useSwarmStore.getState().setMemberMessages(sessionId, member.name, res.messages)
        }
      })
      .catch(() => {
        /* 历史文件尚未生成时保留当前内存记录 */
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [baseUrl, sessionId, member.name])

  const rawMessages = bucket.memberMessages[`swarm:${member.name}`] ?? []
  const working = member.state === 'working'
  const chatItems = useMemo(
    () => agentChatItems(rawMessages, working ? live : undefined),
    [rawMessages, working, live],
  )
  const phaseLabel = working
    ? formatAgentPhase('running', live)
    : memberStateLabel(member.state)

  useEffect(() => {
    stickBottomRef.current = true
  }, [member.name])

  useEffect(() => {
    const el = scrollRef.current
    if (!el || !stickBottomRef.current) return
    el.scrollTop = el.scrollHeight
  }, [chatItems.length, live?.streamingText, live?.streamingThinking, live?.updatedAt])

  const allModels = useMemo(() => {
    const set = new Set<string>(modelChoices)
    if (member.model) set.add(member.model)
    return [...set]
  }, [modelChoices, member.model])

  const hasIsolatedWorkspace =
    member.workspace?.mode === 'share' || member.workspace?.mode === 'branch'

  return (
    <>
      <div
        className="sw-drawer-resizer"
        onMouseDown={onResizeStart}
        title="拖动调整成员抽屉宽度"
      />
      <aside className="sw-member-drawer" style={{ width: `${width}px` }} aria-label={`成员 @${member.name} 实时详情`}>
        <header className="sw-drawer-head">
          <div className="sw-drawer-title-row">
            <PixelBeeAvatar
              name={member.name}
              size={26}
              working={working}
              sleeping={member.state === 'waiting'}
              dimmed={member.state === 'killed' || member.state === 'stopped'}
            />
            <strong className="sw-drawer-name">@{member.name}</strong>
            <span className="sw-tag role">{roleLabel(member.role)}</span>
            <span className={`sw-state-pill state-${member.state}`}>{phaseLabel}</span>
            {member.quotaBlocked && <span className="sw-tag danger">额度不足</span>}
            <button type="button" className="sw-icon-close" onClick={onClose} aria-label="关闭成员详情" title="关闭">
              ✕
            </button>
          </div>

          <div className="sw-drawer-submeta">
            <span>{member.wakeMode === 'any' ? '任意新帖唤醒' : '@ 提及唤醒'}</span>
            <span>已读 #{member.lastReadSeq}</span>
            {member.channels.length > 0 && <span>#{member.channels.join(' #')}</span>}
            {hasIsolatedWorkspace && (
              <span className="sw-mono-chip" title={member.workspace?.path}>
                {member.workspace?.mode}
                {member.workspace?.branch ? ` · ${member.workspace.branch}` : ''}
              </span>
            )}
          </div>

          {member.state !== 'killed' && (
            <div className="sw-drawer-controls">
              <label className="sw-model-picker" title="热切换该成员使用的模型（空闲时生效，quota 暂停将自动恢复）">
                <span>模型</span>
                <select
                  value={modelValue}
                  disabled={working}
                  onChange={e => {
                    const next = e.target.value
                    setModelValue(next)
                    if (next && next !== member.model) {
                      onAction('model', { model: next })
                    }
                  }}
                >
                  {allModels.map(m => (
                    <option key={m} value={m}>
                      {m}
                    </option>
                  ))}
                </select>
              </label>

              {hasIsolatedWorkspace && (
                <button
                  type="button"
                  className="sw-ctrl-btn"
                  disabled={working}
                  title="将该成员隔离工作区的提交合并回主工作区（land）"
                  onClick={() => onAction('land')}
                >
                  合并分支
                </button>
              )}

              {(member.state === 'stopped' || member.state === 'waiting') && (
                <button
                  type="button"
                  className="sw-ctrl-btn"
                  title="由协调者发帖唤醒该成员继续推进"
                  onClick={() => onAction('wake')}
                >
                  唤醒
                </button>
              )}

              <button
                type="button"
                className="sw-ctrl-btn danger"
                title="永久移除该成员并清理其隔离工作区"
                onClick={() => {
                  const msg = hasIsolatedWorkspace
                    ? `确认永久移除 @${member.name}？如该工作区有未合并提交，请先点击「合并分支」。`
                    : `确认永久移除 @${member.name}？（不可恢复）`
                  void appConfirm(msg, { title: '移除成员', confirmText: '移除', danger: true }).then(ok => {
                    if (ok) onAction('kill')
                  })
                }}
              >
                移除
              </button>
            </div>
          )}

          {member.reason && (
            <div className={`sw-drawer-notice ${member.quotaBlocked ? 'danger' : ''}`}>
              {member.reason}
            </div>
          )}
        </header>

        <div
          className="sw-drawer-body"
          ref={scrollRef}
          onScroll={e => {
            const el = e.currentTarget
            stickBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 64
          }}
        >
          {loading && chatItems.length === 0 && (
            <div className="sw-drawer-empty">正在加载成员会话记录…</div>
          )}
          {!loading && chatItems.length === 0 && !live?.streamingText && !live?.streamingThinking && (
            <div className="sw-drawer-empty">
              {working ? (
                <span className="sw-live-wait">
                  <span className="sw-dot state-working is-live" />
                  成员正在初始化上下文并执行…
                </span>
              ) : member.state === 'stopped' ? (
                '重启后成员内存上下文已清空；被 @ 或点击「唤醒」后将按 Brief 与留言板自动续接。'
              ) : (
                '该成员尚无对话记录'
              )}
            </div>
          )}

          {chatItems.map(it =>
            it.kind === 'tool_call' ? (
              <ToolCallRow key={it.id} item={it} live={working} />
            ) : it.kind === 'assistant_text' ? (
              <div key={it.id} className="msg msg-assistant_text">
                <MarkdownContent content={it.text ?? ''} />
              </div>
            ) : (
              <div key={it.id} className={`msg msg-${it.kind}`}>
                <div className="text">{it.text}</div>
              </div>
            ),
          )}

          {working && live && live.streamingThinking > 0 && !live.streamingText && (
            <div className="msg msg-thinking-streaming">💭 思考中…（{live.streamingThinking} 字）</div>
          )}

          {working && live?.streamingText && (
            <div className="msg msg-assistant_text streaming">
              <MarkdownContent content={live.streamingText} streaming />
              <span className="stream-caret" />
            </div>
          )}
        </div>
      </aside>
    </>
  )
}
