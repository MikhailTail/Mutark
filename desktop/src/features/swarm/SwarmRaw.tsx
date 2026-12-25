/**
 * SwarmRaw —— 基于 D:\swarm 的 board/members/view/plan/prefs 原始状态查看器
 */

import { useCallback, useEffect, useState } from 'react'
import { fetchSwarmRaw } from '../../api/client'

const FILES = [
  ['members', '花名册'],
  ['board', '留言板'],
  ['view', '概览'],
  ['plan', '计划'],
  ['prefs', '叙述者偏好'],
] as const

type FileKey = (typeof FILES)[number][0]

export function SwarmRaw({ sessionId, baseUrl }: { sessionId: string; baseUrl: string }) {
  const [file, setFile] = useState<FileKey>('members')
  const [text, setText] = useState('')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(
    async (key: FileKey) => {
      setLoading(true)
      setError(null)
      try {
        setText(await fetchSwarmRaw(baseUrl, sessionId, key))
      } catch (err) {
        setError((err as Error).message)
        setText('')
      } finally {
        setLoading(false)
      }
    },
    [baseUrl, sessionId],
  )

  useEffect(() => {
    void load(file)
  }, [file, load])

  return (
    <div className="swarm-raw">
      <div className="swarm-raw-tabs">
        {FILES.map(([key, label]) => (
          <button
            key={key}
            type="button"
            className={`swarm-raw-tab ${file === key ? 'active' : ''}`}
            onClick={() => setFile(key)}
          >
            {label}
          </button>
        ))}
        <button type="button" className="swarm-link" onClick={() => void load(file)}>
          刷新
        </button>
      </div>
      {error && <div className="swarm-error">{error}</div>}
      {loading ? <div className="swarm-dim" style={{ padding: '12px 16px' }}>加载中…</div> : <pre className="swarm-raw-pre">{text || '（空）'}</pre>}
    </div>
  )
}
