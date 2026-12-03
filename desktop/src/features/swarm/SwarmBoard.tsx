/**
 * Board —— 共享留言板（seq / @提及 / #引用 / 未读分隔 / 过滤 / 分页）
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
import { hiveColorFor } from './HiveGraph'
import { formatClock, recipientsOf } from './swarmBoardFormat'

/**
 * 留言正文：用主对话一致的 Markdown 渲染（marked + DOMPurify），
 * 并保留 #序号 点击跳转与 @提及 高亮（渲染后对文本节点做轻量包装）。
 */
function SwarmPostContent({ text, onSeqClick }: { text: string; onSeqClick: (seq: number) => void }) {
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
          span.className = 'swarm-seq-ref'
          span.dataset.seq = token.slice(1)
          span.textContent = token
        } else {
          span.className = 'swarm-mention'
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
      className="swarm-post-md"
      ref={ref}
      onClick={e => {
        const seqEl = (e.target as HTMLElement).closest('[data-seq]') as HTMLElement | null
        if (seqEl?.dataset.seq) onSeqClick(Number(seqEl.dataset.seq))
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
}) {
  const listRef = useRef<HTMLDivElement | null>(null)
  const [follow, setFollow] = useState(true)
  const [loadingEarlier, setLoadingEarlier] = useState(false)
  const [jumping, setJumping] = useState(false)

  const filtered = useMemo(() => {
    return posts.filter(p => {
      const ch = p.channel ?? 'main'
      if (filters.channel !== 'all' && ch !== filters.channel) return false
      if (filters.member !== 'all' && p.agent !== filters.member) return false
      const kind = p.kind ?? 'message'
      if (filters.kind !== 'all' && kind !== filters.kind) return false
      if (filters.q && !p.text.toLowerCase().includes(filters.q.toLowerCase())) return false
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
      el.classList.add('flash')
      window.setTimeout(() => el.classList.remove('flash'), 900)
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
          e2.classList.add('flash')
          window.setTimeout(() => e2.classList.remove('flash'), 900)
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

  return (
    <div className="swarm-board">
      <div className="swarm-board-toolbar">
        <select value={filters.channel} onChange={e => onFilter({ channel: e.target.value })} title="频道">
          <option value="all">全部频道</option>
          {channels.map(c => (
            <option key={c.name} value={c.name}>
              #{c.name}
              {c.archived ? '（归档）' : ''}
            </option>
          ))}
        </select>
        <select value={filters.member} onChange={e => onFilter({ member: e.target.value })} title="成员">
          <option value="all">全部成员</option>
          <option value="coordinator">coordinator</option>
          {members.map(m => (
            <option key={m.name} value={m.name}>
              {m.name}
            </option>
          ))}
        </select>
        <select value={filters.kind} onChange={e => onFilter({ kind: e.target.value })} title="类型">
          <option value="all">全部类型</option>
          <option value="message">普通</option>
          <option value="brief">brief</option>
          <option value="done">完成</option>
          <option value="system">系统</option>
        </select>
        <input
          className="swarm-search"
          placeholder="搜索留言…"
          value={filters.q}
          onChange={e => onFilter({ q: e.target.value })}
        />
        <label className="swarm-follow">
          <input type="checkbox" checked={follow} onChange={e => setFollow(e.target.checked)} />
          跟随最新
        </label>
        {jumping && <span className="swarm-dim">跳转中…</span>}
      </div>

      <div
        className="swarm-board-feed"
        ref={listRef}
        onScroll={e => {
          const el = e.currentTarget
          const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 24
          if (atBottom !== follow) setFollow(atBottom)
        }}
      >
        {canLoadEarlier && (
          <button className="swarm-load-earlier" onClick={loadEarlier} disabled={loadingEarlier}>
            {loadingEarlier ? '加载中…' : '加载更早的留言'}
          </button>
        )}
        {filtered.length === 0 && <div className="swarm-empty-line">没有匹配的留言</div>}
        {filtered.map(post => {
          const recipients = recipientsOf(post, members)
          const isSystem = post.kind === 'system'
          const color = post.agent === 'coordinator' ? '#F6B73C' : hiveColorFor(post.agent)
          const initials = (post.agent === 'coordinator' ? 'C' : post.agent.slice(0, 1)).toUpperCase()
          return (
            <div key={post.seq}>
              {unreadSeq === post.seq && <div className="swarm-unread-divider">新消息</div>}
              <article id={`swarm-post-${post.seq}`} className={`swarm-post-card ${post.kind ?? 'message'} ${isSystem ? 'system' : ''}`}>
                <header className="swarm-post-card-head">
                  <span className="swarm-post-avatar" style={{ background: color }} title={post.agent}>
                    {initials}
                  </span>
                  <span className="swarm-post-agent">{post.agent}</span>
                  {post.channel && post.channel !== 'main' && <span className="swarm-chip">#{post.channel}</span>}
                  {post.kind === 'brief' && <span className="swarm-chip">brief</span>}
                  {recipients.length > 0 && (
                    <span className="swarm-post-recipients">→ {recipients.map(r => `@${r}`).join(' ')}</span>
                  )}
                  <span className="swarm-post-time">{formatClock(post.time)}</span>
                </header>
                <SwarmPostContent text={post.text} onSeqClick={seq => void scrollToSeq(seq)} />
              </article>
            </div>
          )
        })}
      </div>
    </div>
  )
}
