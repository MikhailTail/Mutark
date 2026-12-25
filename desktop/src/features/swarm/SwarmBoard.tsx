/**
 * SwarmBoard —— 严格对齐 Antigravity Board 留言板
 *
 * - 顶部单行极简搜索框 + 右侧漏斗筛选切换按钮（默认清爽不杂乱，点开可按频道/成员/类型过滤）
 * - 每条帖子采用 28×28 像素小蜜蜂头像 + 粗体 @author → @recipients + 右侧 #seq · 时间
 * - 正文内 @mention 与 #seq 高亮为深色胶囊，支持点击跳转与打开成员实时详情抽屉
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
import { PixelBeeAvatar } from './PixelBee'
import { recipientsOf } from './swarmBoardFormat'

function formatBoardDate(ts: number): string {
  const d = new Date(ts)
  const m = d.getMonth() + 1
  const day = d.getDate()
  const hh = String(d.getHours()).padStart(2, '0')
  const mm = String(d.getMinutes()).padStart(2, '0')
  return `${m}月${day}日 ${hh}:${mm}`
}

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
          span.className = 'ag-seq-pill'
          span.dataset.seq = token.slice(1)
          span.textContent = token
        } else {
          span.className = 'ag-mention-pill'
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
      className="ag-post-md"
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
  const [showFilters, setShowFilters] = useState(false)
  const [loadingEarlier, setLoadingEarlier] = useState(false)
  const [jumping, setJumping] = useState(false)

  const hasActiveFilter =
    filters.channel !== 'all' || filters.member !== 'all' || filters.kind !== 'all'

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
    <div className="ag-board">
      {/* 极简搜索条 + 漏斗筛选按钮（对齐 Antigravity Board） */}
      <div className="ag-search-row">
        <div className="ag-search-box">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
            <circle cx="11" cy="11" r="7" />
            <path d="M20 20l-3.5-3.5" />
          </svg>
          <input
            value={filters.q}
            onChange={e => onFilter({ q: e.target.value })}
            placeholder="Search"
            aria-label="搜索留言板"
          />
          {filters.q && (
            <button type="button" className="ag-clear-btn" onClick={() => onFilter({ q: '' })} aria-label="清空">
              ✕
            </button>
          )}
        </div>
        <button
          type="button"
          className={`ag-filter-icon-btn ${showFilters || hasActiveFilter ? 'active' : ''}`}
          onClick={() => setShowFilters(v => !v)}
          title="筛选频道、成员与类型"
          aria-label="筛选"
        >
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9">
            <path d="M4 6h16M7 12h10M10 18h4" strokeLinecap="round" />
          </svg>
        </button>
      </div>

      {(showFilters || hasActiveFilter) && (
        <div className="ag-filter-bar">
          <select value={filters.channel} onChange={e => onFilter({ channel: e.target.value })}>
            <option value="all">全部频道</option>
            {channels.map(c => (
              <option key={c.name} value={c.name}>
                #{c.name}
              </option>
            ))}
          </select>
          <select value={filters.member} onChange={e => onFilter({ member: e.target.value })}>
            <option value="all">全部成员</option>
            <option value="coordinator">@coordinator</option>
            {members.map(m => (
              <option key={m.name} value={m.name}>
                @{m.name}
              </option>
            ))}
          </select>
          <select value={filters.kind} onChange={e => onFilter({ kind: e.target.value })}>
            <option value="all">全部类型</option>
            <option value="message">协作消息</option>
            <option value="brief">任务 Brief</option>
            <option value="done">完成回报</option>
            <option value="system">系统事件</option>
          </select>
          <label className="ag-check">
            <input type="checkbox" checked={follow} onChange={e => setFollow(e.target.checked)} />
            <span>跟随最新</span>
          </label>
          {jumping && <span className="ag-muted">定位中…</span>}
        </div>
      )}

      <div
        className="ag-board-feed"
        ref={listRef}
        onScroll={e => {
          const el = e.currentTarget
          const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 28
          if (atBottom !== follow) setFollow(atBottom)
        }}
      >
        {canLoadEarlier && (
          <button type="button" className="ag-subtle-btn center" onClick={loadEarlier} disabled={loadingEarlier}>
            {loadingEarlier ? '加载中…' : '加载更早的留言'}
          </button>
        )}

        {filtered.length === 0 && <div className="ag-empty-row">暂无匹配的留言记录</div>}

        {filtered.map(post => {
          const isSystem = post.kind === 'system' || Boolean(post.control)
          const recipients = recipientsOf(post, members)

          if (isSystem) {
            return (
              <div key={post.seq} id={`swarm-post-${post.seq}`} className="ag-sys-line">
                <span>#{post.seq}</span>
                <span>{post.text}</span>
                <span>{formatBoardDate(post.time)}</span>
              </div>
            )
          }

          const clickableAgent = post.agent !== 'coordinator' && memberNames.has(post.agent)
          return (
            <div key={post.seq}>
              {unreadSeq === post.seq && (
                <div className="ag-unread-sep">
                  <span>新消息</span>
                </div>
              )}
              <article id={`swarm-post-${post.seq}`} className="ag-post-row">
                <button
                  type="button"
                  className="ag-post-avatar-btn"
                  disabled={!clickableAgent}
                  onClick={() => clickableAgent && onSelectMember(post.agent)}
                  title={clickableAgent ? `查看 @${post.agent} 实时详情` : '@coordinator'}
                >
                  <PixelBeeAvatar name={post.agent} size={30} />
                </button>
                <div className="ag-post-main">
                  <header className="ag-post-head">
                    <button
                      type="button"
                      className={`ag-post-author ${clickableAgent ? 'clickable' : ''}`}
                      disabled={!clickableAgent}
                      onClick={() => clickableAgent && onSelectMember(post.agent)}
                    >
                      @{post.agent}
                    </button>
                    {recipients.length > 0 && (
                      <span className="ag-post-to">
                        → {recipients.map(r => (r.startsWith('#') ? r : `@${r}`)).join(' ')}
                      </span>
                    )}
                    {post.channel && post.channel !== 'main' && (
                      <span className="ag-post-ch">#{post.channel}</span>
                    )}
                    <span className="ag-post-spacer" />
                    <span className="ag-post-meta">
                      #{post.seq} · {formatBoardDate(post.time)}
                    </span>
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
