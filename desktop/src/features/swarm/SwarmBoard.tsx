/**
 * SwarmBoard —— Antigravity 风格共享留言板
 *
 * - 顶部频道胶囊 + 成员/类型过滤 + 搜索 + 自动跟随
 * - 系统控制事件折叠为精致单行时间线徽章（[kill]/[model]/[land]/[channel]）
 * - 正文支持 Markdown 渲染、点击 #序号 高亮跳转、点击 @成员 打开右侧实时详情抽屉
 */

import { useEffect, useMemo, useRef, useState } from 'react'
import { fetchSwarmMessages } from '../../api/client'
import type {
  SwarmBoardPost,
  SwarmChannel,
  SwarmFilters,
  SwarmMemberView,
} from '../../stores/swarmStore'
import { MarkdownContent } from '../chat/MarkdownContent'
import { memberAccent, memberInitial } from './swarmColors'
import { formatClock, recipientsOf } from './swarmBoardFormat'

function SwarmPostContent({
  text,
  onSeqClick,
  onMentionClick,
}: {
  text: string
  onSeqClick: (seq: number) => void
  onMentionClick: (name: string) => void
}) {
  const ref = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    const root = ref.current
    if (!root) return
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT)
    const targets: Text[] = []
    let node: Node | null = walker.nextNode()
    while (node) {
      const el = node.parentElement
      const inProtected = el?.closest('pre, code, a, button, .md-code-block')
      if (!inProtected && node.textContent && /(#\d+|@[A-Za-z][A-Za-z0-9_-]{0,23})/.test(node.textContent)) {
        targets.push(node as Text)
      }
      node = walker.nextNode()
    }
    for (const textNode of targets) {
      const source = textNode.textContent ?? ''
      const frag = document.createDocumentFragment()
      let last = 0
      for (const m of source.matchAll(/#\d+|@[A-Za-z][A-Za-z0-9_-]{0,23}/g)) {
        const idx = m.index ?? 0
        if (idx > last) frag.appendChild(document.createTextNode(source.slice(last, idx)))
        const token = m[0]
        const span = document.createElement('span')
        if (token.startsWith('#')) {
          span.className = 'sw-seq-ref'
          span.dataset.seq = token.slice(1)
          span.textContent = token
        } else {
          span.className = 'sw-mention-ref'
          span.dataset.mention = token.slice(1).toLowerCase()
          span.textContent = token
        }
        frag.appendChild(span)
        last = idx + token.length
      }
      if (last < source.length) frag.appendChild(document.createTextNode(source.slice(last)))
      textNode.replaceWith(frag)
    }
  }, [text])

  return (
    <div
      className="sw-post-md"
      ref={ref}
      onClick={e => {
        const el = e.target as HTMLElement
        const seqEl = el.closest('[data-seq]') as HTMLElement | null
        if (seqEl?.dataset.seq) {
          onSeqClick(Number(seqEl.dataset.seq))
          return
        }
        const mentionEl = el.closest('[data-mention]') as HTMLElement | null
        if (mentionEl?.dataset.mention && mentionEl.dataset.mention !== 'all') {
          onMentionClick(mentionEl.dataset.mention)
        }
      }}
    >
      <MarkdownContent content={text} />
    </div>
  )
}

export function SwarmBoard({
  sessionId,
  baseUrl,
  posts,
  members,
  channels,
  filters,
  coordinatorReadSeq,
  onFilter,
  onMerge,
  onSelectMember,
}: {
  sessionId: string
  baseUrl: string
  posts: SwarmBoardPost[]
  members: SwarmMemberView[]
  channels: SwarmChannel[]
  filters: SwarmFilters
  coordinatorReadSeq: number
  onFilter: (patch: Partial<SwarmFilters>) => void
  onMerge: (posts: SwarmBoardPost[]) => void
  onSelectMember: (name: string) => void
}) {
  const listRef = useRef<HTMLDivElement | null>(null)
  const [follow, setFollow] = useState(true)
  const [loadingEarlier, setLoadingEarlier] = useState(false)
  const [jumping, setJumping] = useState(false)

  const filtered = useMemo(() => {
    const q = filters.q.trim().toLowerCase()
    return posts.filter(p => {
      const ch = p.channel ?? 'main'
      if (filters.channel !== 'all' && ch !== filters.channel) return false
      if (filters.member !== 'all' && p.agent !== filters.member) return false
      const kind = p.kind ?? 'message'
      if (filters.kind !== 'all' && kind !== filters.kind) return false
      if (q && !p.text.toLowerCase().includes(q) && !p.agent.toLowerCase().includes(q)) return false
      return true
    })
  }, [posts, filters])

  const unreadSeq = useMemo(() => {
    const first = filtered.find(p => p.seq > coordinatorReadSeq && p.agent !== 'coordinator')
    return first?.seq ?? null
  }, [filtered, coordinatorReadSeq])

  const earliest = posts[0]?.seq ?? 0
  const canLoadEarlier = earliest > 1 && posts.length < (posts[posts.length - 1]?.seq ?? 0)

  useEffect(() => {
    if (!follow) return
    const el = listRef.current
    if (el) el.scrollTop = el.scrollHeight
  }, [filtered.length, follow])

  const scrollToSeq = async (seq: number, smooth = true) => {
    const el = document.getElementById(`swarm-post-${seq}`)
    if (el) {
      el.scrollIntoView({ block: 'center', behavior: smooth ? 'smooth' : 'auto' })
      el.classList.add('is-flash')
      window.setTimeout(() => el.classList.remove('is-flash'), 1000)
      return
    }
    setJumping(true)
    try {
      const res = await fetchSwarmMessages(baseUrl, sessionId, {
        since: Math.max(0, seq - 40),
        limit: 100,
      })
      onMerge(res.messages)
      window.setTimeout(() => {
        const e2 = document.getElementById(`swarm-post-${seq}`)
        if (e2) {
          e2.scrollIntoView({ block: 'center', behavior: 'auto' })
          e2.classList.add('is-flash')
          window.setTimeout(() => e2.classList.remove('is-flash'), 1000)
        }
      }, 80)
    } finally {
      setJumping(false)
    }
  }

  const loadEarlier = async () => {
    if (loadingEarlier || earliest <= 1) return
    setLoadingEarlier(true)
    try {
      const res = await fetchSwarmMessages(baseUrl, sessionId, { before: earliest, limit: 100 })
      onMerge(res.messages)
    } finally {
      setLoadingEarlier(false)
    }
  }

  const memberNames = useMemo(() => new Set(members.map(m => m.name)), [members])

  return (
    <div className="sw-board">
      <div className="sw-board-toolbar">
        <div className="sw-ch-pills">
          <button
            type="button"
            className={`sw-ch-pill ${filters.channel === 'all' ? 'active' : ''}`}
            onClick={() => onFilter({ channel: 'all' })}
          >
            全部
          </button>
          {channels.map(c => (
            <button
              key={c.name}
              type="button"
              className={`sw-ch-pill ${filters.channel === c.name ? 'active' : ''}`}
              onClick={() => onFilter({ channel: c.name })}
              title={c.topic || `#${c.name}`}
            >
              #{c.name}
            </button>
          ))}
        </div>

        <div className="sw-board-filters">
          <select value={filters.member} onChange={e => onFilter({ member: e.target.value })} title="按成员筛选">
            <option value="all">全部成员</option>
            <option value="coordinator">coordinator</option>
            {members.map(m => (
              <option key={m.name} value={m.name}>
                @{m.name}
              </option>
            ))}
          </select>
          <select value={filters.kind} onChange={e => onFilter({ kind: e.target.value })} title="按类型筛选">
            <option value="all">全部类型</option>
            <option value="message">协作消息</option>
            <option value="brief">任务 Brief</option>
            <option value="done">完成回报</option>
            <option value="system">系统事件</option>
          </select>
          <input
            className="sw-search"
            placeholder="搜索正文或成员…"
            value={filters.q}
            onChange={e => onFilter({ q: e.target.value })}
          />
          <label className="sw-toggle">
            <input type="checkbox" checked={follow} onChange={e => setFollow(e.target.checked)} />
            <span>跟随最新</span>
          </label>
          {jumping && <span className="sw-dim-note">定位中…</span>}
        </div>
      </div>

      <div
        className="sw-board-feed"
        ref={listRef}
        onScroll={e => {
          const el = e.currentTarget
          const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 28
          if (atBottom !== follow) setFollow(atBottom)
        }}
      >
        {canLoadEarlier && (
          <button type="button" className="sw-load-more" onClick={loadEarlier} disabled={loadingEarlier}>
            {loadingEarlier ? '加载中…' : '加载更早的留言'}
          </button>
        )}

        {filtered.length === 0 && <div className="sw-empty-panel">暂无匹配的留言记录</div>}

        {filtered.map(post => {
          const isSystem = post.kind === 'system' || Boolean(post.control)
          const recipients = recipientsOf(post, members)
          const color = memberAccent(post.agent)

          if (isSystem) {
            return (
              <div key={post.seq} id={`swarm-post-${post.seq}`} className="sw-sys-event">
                <span className="sw-sys-seq">#{post.seq}</span>
                <span className="sw-sys-text">{post.text}</span>
                <span className="sw-sys-time">{formatClock(post.time)}</span>
              </div>
            )
          }

          const clickableAgent = post.agent !== 'coordinator' && memberNames.has(post.agent)

          return (
            <div key={post.seq}>
              {unreadSeq === post.seq && (
                <div className="sw-unread-line">
                  <span>新消息</span>
                </div>
              )}
              <article id={`swarm-post-${post.seq}`} className={`sw-post kind-${post.kind ?? 'message'}`}>
                <div className="sw-post-gutter">
                  <button
                    type="button"
                    className={`sw-avatar ${clickableAgent ? 'clickable' : ''}`}
                    style={{ background: color }}
                    disabled={!clickableAgent}
                    onClick={() => clickableAgent && onSelectMember(post.agent)}
                    title={clickableAgent ? `查看 @${post.agent} 实时详情` : post.agent}
                  >
                    {memberInitial(post.agent)}
                  </button>
                </div>
                <div className="sw-post-body">
                  <header className="sw-post-head">
                    <button
                      type="button"
                      className={`sw-post-author ${clickableAgent ? 'clickable' : ''}`}
                      disabled={!clickableAgent}
                      onClick={() => clickableAgent && onSelectMember(post.agent)}
                    >
                      {post.agent === 'coordinator' ? 'coordinator' : `@${post.agent}`}
                    </button>
                    {post.channel && post.channel !== 'main' && <span className="sw-tag">#{post.channel}</span>}
                    {post.kind === 'brief' && <span className="sw-tag brief">brief</span>}
                    {post.kind === 'done' && <span className="sw-tag done">done</span>}
                    {recipients.length > 0 && (
                      <span className="sw-post-to">
                        → {recipients.map(r => (r.startsWith('#') ? r : `@${r}`)).join(' ')}
                      </span>
                    )}
                    <span className="sw-post-spacer" />
                    <span className="sw-post-seq">#{post.seq}</span>
                    <span className="sw-post-time">{formatClock(post.time)}</span>
                  </header>
                  <SwarmPostContent
                    text={post.text}
                    onSeqClick={seq => void scrollToSeq(seq)}
                    onMentionClick={name => {
                      if (memberNames.has(name)) onSelectMember(name)
                    }}
                  />
                </div>
              </article>
            </div>
          )
        })}
      </div>
    </div>
  )
}
