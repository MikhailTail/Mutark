/** 轨迹视图 —— 会话按行展开，可搜索/按轮折叠/点行看详情 */
import { useEffect, useMemo, useRef, useState } from 'react'
import { fetchTrajectory, type TrajectoryData, type TrajectoryRow } from '../../api/client'
import { buildMinimap } from './minimapModel'
import { TrajectoryMinimap } from './TrajectoryMinimap'

const KIND_LABEL: Record<string, string> = {
  user: '用户',
  assistant: '助手',
  tool: '工具',
  model_request: '请求',
  status: '状态',
}
const KIND_DOT: Record<string, string> = {
  user: '#2563eb',
  assistant: '#16a34a',
  tool: '#d97706',
  model_request: '#7c3aed',
  status: '#9ca3af',
}

export function TrajectoryView({ baseUrl, sessionId, refreshKey }: { baseUrl: string; sessionId: string; refreshKey?: number }) {
  const [data, setData] = useState<TrajectoryData | null>(null)
  const [query, setQuery] = useState('')
  const [selected, setSelected] = useState<TrajectoryRow | null>(null)
  const listRef = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    fetchTrajectory(baseUrl, sessionId).then(setData).catch(() => setData(null))
  }, [baseUrl, sessionId, refreshKey])

  const rows = useMemo(() => {
    if (!data) return []
    const q = query.trim().toLowerCase()
    return q ? data.rows.filter(r => r.summary.toLowerCase().includes(q) || (r.toolName ?? '').toLowerCase().includes(q)) : data.rows
  }, [data, query])

  const summaryById = useMemo(() => new Map(rows.map(r => [r.id, r.summary])), [rows])

  // 泳道模型（对齐 cc-haha buildMinimap）
  const minimap = useMemo(
    () =>
      buildMinimap(
        rows.map(r => ({ id: r.id, kind: r.kind, durationMs: r.durationMs, isError: r.isError })),
        'sequence',
        {
          selectedId: selected?.id ?? null,
          isMatch: query.trim() ? r => (summaryById.get(r.id) ?? '').toLowerCase().includes(query.trim().toLowerCase()) : undefined,
        },
      ),
    [rows, selected?.id, query, summaryById],
  )

  if (!data) return <div className="empty">暂无轨迹数据</div>

  return (
    <div className="trajectory">
      <div className="tj-toolbar">
        <input className="tj-search" placeholder="搜索轨迹…" value={query} onChange={e => setQuery(e.target.value)} />
        <span className="tj-totals">
          轮次 {data.totals.turns} · 工具 {data.totals.toolCalls} · 请求 {data.totals.modelRequests} · ↑{fmt(data.totals.inputTokens)} ↓{fmt(data.totals.outputTokens)}
        </span>
      </div>
      <TrajectoryMinimap
        model={minimap}
        selectedId={selected?.id ?? null}
        summaryById={summaryById}
        onSelect={(rowId: string) => {
          const r = rows.find(x => x.id === rowId)
          if (r) setSelected(r)
        }}
      />
      <div className="tj-body">
        <div className="tj-list" ref={listRef}>
          {rows.length === 0 && <div className="empty">无匹配</div>}
          {rows.map(r => (
            <button
              key={r.id}
              className={`tj-row ${selected?.id === r.id ? 'sel' : ''} ${r.isError ? 'err' : ''}`}
              onClick={() => setSelected(r)}
            >
              <span className="tj-dot" style={{ background: KIND_DOT[r.kind] }} />
              <span className="tj-kind">{KIND_LABEL[r.kind]}</span>
              <span className="tj-sum">{r.summary}</span>
              {r.durationMs != null && <span className="tj-dur">{r.durationMs}ms</span>}
              <span className="tj-turn">#{r.turn}</span>
            </button>
          ))}
        </div>
        {selected && (
          <div className="tj-detail">
            <div className="tj-detail-head">
              <span>{KIND_LABEL[selected.kind]}</span>
              <button className="tj-close" onClick={() => setSelected(null)}>✕</button>
            </div>
            {selected.usage && (
              <div className="tj-detail-meta">
                输入 {fmt(selected.usage.inputTokens)} · 输出 {fmt(selected.usage.outputTokens)}
                {selected.usage.cacheReadTokens ? ` · 缓存读 ${fmt(selected.usage.cacheReadTokens)}` : ''}
              </div>
            )}
            <pre className="tj-detail-body">{JSON.stringify(selected.detail, null, 2)}</pre>
          </div>
        )}
      </div>
    </div>
  )
}

function matchesQuery(r: TrajectoryRow, query: string): boolean {
  const q = query.trim().toLowerCase()
  return r.summary.toLowerCase().includes(q) || (r.toolName ?? '').toLowerCase().includes(q)
}

function fmt(n: number): string {
  return n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n)
}
