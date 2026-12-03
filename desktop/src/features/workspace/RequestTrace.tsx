/** 模型请求追踪 —— 每轮模型请求的模型/耗时/状态/token */
import { useEffect, useState } from 'react'
import { fetchTrajectory, type TrajectoryRow } from '../../api/client'

export function RequestTrace({ baseUrl, sessionId, refreshKey }: { baseUrl: string; sessionId: string; refreshKey?: number }) {
  const [rows, setRows] = useState<TrajectoryRow[]>([])
  const [selected, setSelected] = useState<TrajectoryRow | null>(null)

  useEffect(() => {
    fetchTrajectory(baseUrl, sessionId)
      .then(d => setRows(d.rows.filter(r => r.kind === 'model_request')))
      .catch(() => setRows([]))
  }, [baseUrl, sessionId, refreshKey])

  if (rows.length === 0) return <div className="empty">暂无模型请求记录</div>

  return (
    <div className="req-trace">
      <div className="rt-list">
        {rows.map(r => (
          <button key={r.id} className={`rt-row ${r.isError ? 'err' : ''} ${selected?.id === r.id ? 'sel' : ''}`} onClick={() => setSelected(r)}>
            <span className={`rt-status rt-${r.isError ? 'err' : 'ok'}`}>{r.isError ? '✕' : '✓'}</span>
            <span className="rt-model">{r.model}</span>
            <span className="rt-dur">{r.durationMs}ms</span>
            {r.usage && <span className="rt-tokens">↑{r.usage.inputTokens} ↓{r.usage.outputTokens}</span>}
          </button>
        ))}
      </div>
      {selected && (
        <div className="rt-detail">
          <pre>{JSON.stringify(selected.detail, null, 2)}</pre>
        </div>
      )}
    </div>
  )
}
